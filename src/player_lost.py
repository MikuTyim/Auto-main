"""
玩家丢失状态机（P0-1）。

把“玩家丢失”从一条日志事件升级为一等状态：

  · ≤ PLAYER_GRACE_SEC（默认 0.45s）：沿用上一帧位置，单帧漏检不停手；
  · grace ~ PLAYER_LOST_SEC（默认 2s）：用低阈值 PLAYER_RETRY_CONF（≤0.12）
    在最后位置周边 ROI 局部重试，按 PLAYER_RETRY_INTERVAL_SEC 节流，绝不每帧都跑；
  · > PLAYER_LOST_SEC：判 lost，回调 on_lost（main 负责 controller.release_all()
    + FSM suspend）+ 触发恢复钩子；未配置钩子（或钩子抛异常）时按
    PLAYER_LOST_WARN_INTERVAL_SEC 周期打 WARNING，保证不静默；
  · 玩家重新出现：状态回到 ok，同一个丢失周期内只抬键/触发钩子一次。

时间全部吃外部传入的 now（main 用 time.time()，离线自检用假时钟），模块内不
sleep、不碰按键，方便离线验收。
"""

from __future__ import annotations

import logging
import time

from . import config as cfg

logger = logging.getLogger("auto-maple")

PICK_OK = "ok"
PICK_CARRY = "carry"
PICK_RETRY = "retry"
PICK_RETRY_HIT = "retry_ok"
PICK_LOST = "lost"
PICK_NONE = "none"
PICK_SAME = "same"      # 沿用帧：位置可用，但不是新观测，不刷新 last_seen


class PlayerLostTracker:
    """三段时间轴 + lost 动作每个丢失周期只触发一次的玩家跟踪器。"""

    def __init__(self, clock=None, select_player=None, on_lost=None,
                 on_recover=None, recover_hook=None, log=None,
                 grace_sec=None, lost_sec=None, retry_conf=None,
                 retry_interval_sec=None, retry_roi_w=None,
                 retry_roi_h=None, warn_interval_sec=None):
        self.clock = clock or time.time
        self.select_player = select_player
        self.on_lost = on_lost
        self.on_recover = on_recover
        self.recover_hook = recover_hook
        self.log = log or logger

        self.grace_sec = float(
            cfg.PLAYER_GRACE_SEC if grace_sec is None else grace_sec)
        self.lost_sec = float(
            cfg.PLAYER_LOST_SEC if lost_sec is None else lost_sec)
        self.retry_conf = float(
            cfg.PLAYER_RETRY_CONF if retry_conf is None else retry_conf)
        self.retry_interval_sec = float(
            cfg.PLAYER_RETRY_INTERVAL_SEC if retry_interval_sec is None
            else retry_interval_sec)
        self.retry_roi_w = float(
            cfg.PLAYER_RETRY_ROI_W if retry_roi_w is None else retry_roi_w)
        self.retry_roi_h = float(
            cfg.PLAYER_RETRY_ROI_H if retry_roi_h is None else retry_roi_h)
        self.warn_interval_sec = float(
            cfg.PLAYER_LOST_WARN_INTERVAL_SEC if warn_interval_sec is None
            else warn_interval_sec)

        self.last_detection = None
        self.last_pos = None
        self.last_seen = None
        # main 对外暴露的 player_lost_since 即此字段（None=当前没丢）
        self.lost_since = None
        self.state = "no_player"      # ok/grace/retry/lost/no_player
        self.retry_count = 0
        self.last_retry_roi = None
        self.last_retry_conf = None
        self.hook_calls = 0
        self.warn_count = 0

        self._frame_w = 0
        self._frame_h = 0
        self._last_retry_at = float("-inf")
        self._last_warn_at = float("-inf")
        self._lost_fired = False
        self._hook_ok = False

    # ── 对外主入口 ──────────────────────────────────────────────────
    def update(self, frame, now, retry_detect=None, obs_ts=None):
        """喂一帧检测结果，返回 (player, pick)。

        retry_detect(roi, conf) 由 main 注入（内部走 detector 的 ROI/低阈值
        推理）；为 None 时只做 grace 与 lost 判定，不发起局部重试。

        obs_ts：这帧检测结果的**采集时刻**（墙钟）。主循环推理节流时会沿用
        上一帧 FrameDetections（same_frame=True），此时必须传旧帧的采集时刻，
        否则沿用帧会被反复当成新观测，玩家丢了也永远进不了 grace/lost。
        """
        now = float(now)
        obs_ts = now if obs_ts is None else float(obs_ts)
        same_frame = bool(getattr(frame, "same_frame", False))
        self._remember_size(frame)
        player = self._pick(frame, now)
        if player is not None and not same_frame:
            self._mark_found(player, obs_ts)
            return player, PICK_OK

        if self.last_detection is None or self.last_seen is None:
            self.state = "no_player"
            if same_frame:
                return player, (PICK_SAME if player is not None
                                else PICK_NONE)
            return None, self._fallback_pick(frame)

        age = max(0.0, now - self.last_seen)
        if age <= self.grace_sec:
            self.state = "grace"
            if same_frame:
                return player or self.last_detection, PICK_SAME
            return self.last_detection, PICK_CARRY

        if age <= self.lost_sec:
            self.state = "retry"
            if (retry_detect is not None
                    and (now - self._last_retry_at) >= self.retry_interval_sec):
                hit = self._retry(frame, now, retry_detect)
                if hit is not None:
                    self._mark_found(hit, now)
                    return self.last_detection, PICK_RETRY_HIT
            return self.last_detection, PICK_RETRY

        # 超过 lost_sec：判 lost；release_all/FSM suspend/钩子每个丢失周期只做一次
        if self.lost_since is None:
            self.lost_since = now
        self.state = "lost"
        if not self._lost_fired:
            self._fire_lost(now, age)
        elif (not self._hook_ok
              and (now - self._last_warn_at) >= self.warn_interval_sec):
            self._warn_still_lost(now, age)
        return None, PICK_LOST

    # ── 局部重试 ────────────────────────────────────────────────────
    def build_roi(self, frame=None):
        """以最后位置为中心、按比例取 ROI；返回 (x, y, w, h)，尺寸未知时为 None。"""
        width = int(getattr(frame, "width", 0) or 0) or self._frame_w
        height = int(getattr(frame, "height", 0) or 0) or self._frame_h
        if width <= 0 or height <= 0 or self.last_pos is None:
            return None
        rw = max(16, min(width, int(round(width * self.retry_roi_w))))
        rh = max(16, min(height, int(round(height * self.retry_roi_h))))
        x = int(round(float(self.last_pos[0]) - rw / 2.0))
        y = int(round(float(self.last_pos[1]) - rh / 2.0))
        x = max(0, min(x, width - rw))
        y = max(0, min(y, height - rh))
        return (x, y, rw, rh)

    def _retry(self, frame, now, retry_detect):
        roi = self.build_roi(frame)
        self._last_retry_at = now
        self.retry_count += 1
        self.last_retry_roi = roi
        self.last_retry_conf = self.retry_conf
        if roi is None:
            return None
        try:
            result = retry_detect(roi, self.retry_conf)
        except Exception as e:                                   # noqa: BLE001
            self.log.warning("👤 玩家局部重试异常（%.1fs 后再试）: %s",
                             self.retry_interval_sec, e)
            return None
        player = self._pick(result, now)
        if player is not None:
            self.log.info("👤 低阈值局部重试找回玩家 conf=%.2f roi=%s",
                          self.retry_conf, roi)
        return player

    # ── lost / recover ─────────────────────────────────────────────
    def _fire_lost(self, now, age):
        self._lost_fired = True
        self._hook_ok = False
        self._last_warn_at = now
        self.warn_count += 1
        pos = ("(%.0f,%.0f)" % self.last_pos) if self.last_pos else "none"
        self.log.warning(
            "👤 玩家丢失 %.1fs（>%.1fs），最后位置=%s：release_all + FSM suspend",
            age, self.lost_sec, pos)
        if self.on_lost is not None:
            try:
                self.on_lost(now)
            except Exception:                                    # noqa: BLE001
                self.log.exception("👤 玩家丢失处理回调异常（继续保持暂停）")
        if self.recover_hook is not None:
            try:
                self.recover_hook(now)
                self.hook_calls += 1
                self._hook_ok = True
            except Exception as e:                               # noqa: BLE001
                self.log.error("👤 玩家丢失恢复钩子执行失败: %s", e)
        if not self._hook_ok:
            self.log.warning(
                "👤 未配置可用恢复钩子（PLAYER_LOST_RECOVER_HOOK=%r），"
                "每 %.0fs 提示一次，等待玩家重新出现",
                str(cfg.PLAYER_LOST_RECOVER_HOOK), self.warn_interval_sec)

    def _warn_still_lost(self, now, age):
        self._last_warn_at = now
        self.warn_count += 1
        self.log.warning(
            "👤 玩家仍丢失 %.1fs：已抬键暂停，未配置恢复钩子，等待人工/客户端恢复",
            age)

    def _mark_found(self, player, seen_at):
        """记一次**真实观测**：last_seen 用采集时刻，不用处理时刻。"""
        recovered = self._lost_fired
        self.last_detection = player
        self.last_pos = player.center
        self.last_seen = seen_at
        self.lost_since = None
        self.state = "ok"
        self._lost_fired = False
        self._hook_ok = False
        self._last_warn_at = float("-inf")
        self._last_retry_at = float("-inf")
        if recovered:
            self.log.info("✅ 玩家重新出现，丢失状态解除")
            if self.on_recover is not None:
                try:
                    self.on_recover(seen_at)
                except Exception:                                # noqa: BLE001
                    self.log.exception("👤 玩家恢复回调异常（不影响主循环）")

    # ── 内部工具 ────────────────────────────────────────────────────
    def _pick(self, frame, now):
        if frame is None:
            return None
        players = getattr(frame, "players", ()) or ()
        if not players:
            return None
        use_last = None
        # 1s 内仍把上一帧位置作为跟踪参照，避免丢失瞬间跳到画面锚点
        if (self.last_detection is not None and self.last_seen is not None
                and (now - self.last_seen) < 1.0):
            use_last = self.last_detection
        if self.select_player is not None:
            return self.select_player(frame, use_last)
        return players[0]

    @staticmethod
    def _fallback_pick(frame):
        kept = len(getattr(frame, "players", ()) or ())
        raw = int(getattr(frame, "player_raw", kept) or 0)
        if kept > 0:
            return "drop"        # 有框但被 select_player 丢弃
        if raw > 0:
            return "conf"        # 有框但被 PLAYER_CONF_THRESHOLD 过滤
        return PICK_NONE         # 本帧没有 Player 框（召回问题）

    def _remember_size(self, frame):
        width = int(getattr(frame, "width", 0) or 0)
        height = int(getattr(frame, "height", 0) or 0)
        if width > 0 and height > 0:
            self._frame_w, self._frame_h = width, height

    def lost_age(self, now):
        """当前丢失已持续时长（未丢失返回 0）。"""
        if self.lost_since is None:
            return 0.0
        return max(0.0, float(now) - float(self.lost_since))
