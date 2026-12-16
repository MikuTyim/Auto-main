"""
异常监控与路人保护（第二阶段）。

设计取舍：
  · 只做纯逻辑（不截图、不推理、不按键），方便离线自检用假时钟测边界；
  · main 负责把“其他 Player 列表 / HP/MP 读数 / 画面签名 / 采集与推理是否正常”喂进来，
    再根据这里的结论决定暂停打怪、避让、响铃或安全退出；
  · 事件只在“状态刚变化”时报一次，避免每帧刷屏。

对外：
  CrowdGuard.update(now, others)            → 是否处于路人保护
  CrowdGuard.avoid_direction(own, others, width) → 避让方向
  other_player_list(frame, own)             → 路人数量的唯一取数口径
  AnomalyMonitor.update(...)                → 本次新产生的告警文本列表
  AnomalyMonitor.paused / reason_text()     → 是否需要抬键暂停

第二步（2026-12-16）：路人取数不再依赖“players 里除自己之外还有几个”。
模型把路人单独成类（OTHER_PLAYER_CLASS_NAMES）时 players 里只有主角，旧口径
永远是 0、路人保护形同虚设；现在优先用 frame.other_players，为空才退回旧口径。
"""

from __future__ import annotations

import math

from . import config as cfg

try:                                                             # Windows 声音提醒
    import winsound
except Exception:                                                # noqa: BLE001
    winsound = None

# 自己和“同一个框的另一份检测”判定半径：与 tools/verify 里的同目标去重一致
SELF_DEDUPE_PX = 45.0


def other_player_list(frame, own=None):
    """从一帧检测里取“其他玩家”列表（CrowdGuard 的唯一入口）。

    优先 frame.other_players：detector 已按类名把路人分出，里面不可能有自己。
    为空时退回旧语义“players 里去掉自己”，保证只训练了单一 Player 类的模型
    仍然能挡住抢图；自己漏检时按位置排除，避免把自己当路人。
    """
    if frame is None:
        return []
    others = list(getattr(frame, "other_players", ()) or ())
    if others:
        return others
    players = list(getattr(frame, "players", ()) or ())
    if not players:
        return []
    own_center = getattr(own, "center", None)
    result = []
    for player in players:
        if player is own:
            continue
        center = getattr(player, "center", None)
        if (own_center is not None and center is not None
                and math.hypot(center[0] - own_center[0],
                               center[1] - own_center[1]) <= SELF_DEDUPE_PX):
            continue
        result.append(player)
    return result


def beep(times=1, freq=880, duration_ms=180):
    """声音提醒；没有 winsound（非 Windows/无音频）时退回终端响铃。"""
    times = max(1, int(times))
    if winsound is not None:
        for _ in range(times):
            try:
                winsound.Beep(int(freq), int(duration_ms))
            except Exception:                                    # noqa: BLE001
                break
        return True
    try:
        print("\a", end="", flush=True)
    except Exception:                                            # noqa: BLE001
        pass
    return False


class CrowdGuard:
    """路人/抢图保护：其他 Player 持续出现就暂停、避让或提醒。"""

    def __init__(self, notifier=None):
        self.notifier = notifier or beep
        self.action = str(cfg.CROWD_ACTION).strip().lower()
        self.active = False
        self.triggered_at = None
        self.just_triggered = False
        self.just_cleared = False
        self._first_seen = None
        self._last_seen = None
        self._clear_since = None
        self._last_beep = float("-inf")
        # 第六阶段：长时间被抢图升级（连续触发次数/持续时长）
        self.trigger_count = 0
        self.escalated = False
        self.just_escalated = False
        # 预留钩子：换线 / 回城。仓库没有这两个流程，接入时由外部注册回调。
        self.channel_switch_hook = None
        self.return_town_hook = None

    @property
    def pause_requested(self):
        """pause/avoid 需要暂停打怪；alert 只提醒不打折继续。"""
        return self.active and self.action in ("pause", "avoid")

    def update(self, now, others, override=False):
        now = float(now)
        self.just_triggered = False
        self.just_cleared = False
        self.just_escalated = False
        if not cfg.CROWD_GUARD_ENABLED:
            self._reset()
            return False
        if override:
            # 外部接管期间不算“被抢图”，也不主动移动；恢复后继续原计时
            return self.active

        present = len(others or ()) >= int(cfg.CROWD_MIN_PLAYERS)
        if present:
            self._clear_since = None
            if self._first_seen is None:
                self._first_seen = now
            self._last_seen = now
        elif (self._last_seen is not None
              and (now - self._last_seen) > float(cfg.CROWD_PRESENCE_GRACE_SEC)):
            # 短暂漏检不算“离开”，避免 YOLO 抖一下就重置计时
            self._first_seen = None
            self._last_seen = None

        if not self.active:
            if (self._first_seen is not None
                    and (now - self._first_seen) >= float(cfg.CROWD_TRIGGER_SEC)):
                self.active = True
                self.triggered_at = now
                self.just_triggered = True
                self.trigger_count += 1
                self._notify(now, force=True)
        else:
            if present:
                self._clear_since = None
            else:
                if self._clear_since is None:
                    self._clear_since = now
                if (now - self._clear_since) >= float(cfg.CROWD_CLEAR_SEC):
                    self.active = False
                    self.just_cleared = True
                    self._reset()
            if self.active:
                self._notify(now)
                self._check_escalation(now)
        return self.active

    def _check_escalation(self, now):
        """长时间/连续被抢图 → 升级告警（换线/回城由外部钩子决定）。"""
        if self.escalated or self.triggered_at is None:
            return
        long_enough = (now - self.triggered_at) >= float(
            cfg.CROWD_ESCALATE_AFTER_SEC)
        many_times = self.trigger_count >= int(cfg.CROWD_ESCALATE_TRIGGERS)
        if not (long_enough or many_times):
            return
        self.escalated = True
        self.just_escalated = True
        self._notify(now, force=True, times=3)
        # 预留换线/回城钩子：仓库没有换线/回城流程，这里只调用外部注册的回调
        for hook in (self.channel_switch_hook, self.return_town_hook):
            if hook is None:
                continue
            try:
                hook(now, self)
            except Exception:                                    # noqa: BLE001
                pass

    def avoid_direction(self, own, others, frame_width=0):
        """朝远离最近路人的方向走；同一水平位置时按画面空间选。"""
        if own is None or not others:
            return None
        ox, oy = own.center
        other = min(others, key=lambda p: abs(p.center[0] - ox)
                    + abs(p.center[1] - oy))
        dx = ox - other.center[0]
        if abs(dx) < float(cfg.CROWD_AVOID_MIN_DX):
            if frame_width and ox >= float(frame_width) / 2.0:
                return "left"
            return "right"
        return "right" if dx > 0 else "left"

    def status_text(self):
        if not self.active:
            return "crowd off"
        return f"crowd {self.action}"

    def _notify(self, now, force=False, times=1):
        if not cfg.CROWD_BEEP_ENABLED:
            return
        if not force and (now - self._last_beep) < float(cfg.CROWD_BEEP_INTERVAL):
            return
        self._last_beep = now
        for _ in range(max(1, int(times))):
            try:
                self.notifier(1)
            except Exception:                                    # noqa: BLE001
                pass

    def _reset(self):
        self.active = False
        self.triggered_at = None
        self._first_seen = None
        self._last_seen = None
        self._clear_since = None
        # trigger_count 故意不在这里清零：它统计“连续多次被抢图”，
        # 每次短暂离开都清零就永远升不了级；确认安全后由外部/重启复位。
        self.escalated = False


class AnomalyMonitor:
    """死亡/卡死/采集与推理异常监控。"""

    def __init__(self, notifier=None):
        self.notifier = notifier or beep
        self.bars_invalid = False
        self.screen_stuck = False
        self.capture_lost = False
        self.infer_broken = False
        self.last_events = []
        self.last_signature_diff = None   # 供实机标定 SCREEN_DIFF_THRESHOLD
        self._invalid_since = None
        self._sig_anchor = None
        self._same_since = None
        self._capture_fail = 0
        self._infer_fail = 0
        self._last_beep = float("-inf")

    # ── 对外状态 ────────────────────────────────────────────────────
    @property
    def paused(self):
        """需要抬键暂停：HP/MP 无效、画面卡死、截图丢失、推理连续失败。"""
        return (self.bars_invalid or self.screen_stuck
                or self.capture_lost or self.infer_broken)

    @property
    def capture_fail_count(self):
        return self._capture_fail

    @property
    def infer_fail_count(self):
        return self._infer_fail

    def capture_should_stop(self):
        return self._capture_fail >= int(cfg.CAPTURE_FAIL_STOP_COUNT)

    def reason_text(self):
        parts = []
        if self.bars_invalid:
            parts.append("HP/MP 连续无效")
        if self.screen_stuck:
            parts.append("画面长时间无变化")
        if self.capture_lost:
            parts.append("截图连续失败")
        if self.infer_broken:
            parts.append("推理连续异常")
        return "、".join(parts) if parts else "异常"

    # ── 每帧输入 ────────────────────────────────────────────────────
    def update(self, now, hp=None, mp=None, signature=None,
               capture_ok=True, infer_ok=True, override=False):
        """返回本次新产生的告警文本（只在状态刚变化时出现）。

        override=True（外部高优接管）：冻结“HP/MP 无效”和“画面静止”的累计
        计时，避免解测谎期间画面本来就不动，被误判成卡死/死亡。
        """
        now = float(now)
        events = []
        if not cfg.ANOMALY_ENABLED:
            self._reset()
            return events

        if not capture_ok:
            self.capture_lost = self._track_capture_fail(events)
            # 截图失败时其余读数没有意义，跳过本帧其它判断
            self.last_events = events
            if events:
                self._notify(now)
            return events

        self._capture_fail = 0
        if self.capture_lost:
            self.capture_lost = False

        self._track_infer(infer_ok, events)
        if override:
            # 冻结累计计时，但不抹掉接管前已经成立的告警状态
            self._invalid_since = None
            self._sig_anchor = None
            self._same_since = None
        else:
            self._track_bars(now, hp, mp, events)
            self._track_screen(now, signature, events)

        self.last_events = events
        if events:
            self._notify(now)
        return events

    def reset_baselines(self, now=None):
        """接管/异常恢复后重置静止与读数计时基准，避免拿旧锚点立刻误报。"""
        self._invalid_since = None
        self._sig_anchor = None
        self._same_since = None
        self.last_signature_diff = None

    # ── 各分项 ──────────────────────────────────────────────────────
    def _track_capture_fail(self, events):
        self._capture_fail += 1
        alert_at = int(cfg.CAPTURE_FAIL_ALERT_COUNT)
        if self._capture_fail == alert_at:
            events.append(
                f"截图连续失败 {self._capture_fail} 次（窗口最小化/被遮挡/句柄失效？）")
            return True
        return self.capture_lost

    def _track_infer(self, infer_ok, events):
        if infer_ok:
            self._infer_fail = 0
            self.infer_broken = False
            return
        self._infer_fail += 1
        if self._infer_fail == int(cfg.INFER_ERROR_ALERT_COUNT):
            self.infer_broken = True
            events.append(f"YOLO 连续推理失败 {self._infer_fail} 次")

    def _track_bars(self, now, hp, mp, events):
        if hp is None or mp is None:
            return
        threshold = float(cfg.HP_MP_INVALID_THRESHOLD)
        invalid = float(hp) <= threshold and float(mp) <= threshold
        if not invalid:
            self._invalid_since = None
            self.bars_invalid = False
            return
        if self._invalid_since is None:
            self._invalid_since = now
        if (not self.bars_invalid
                and (now - self._invalid_since) >= float(cfg.HP_MP_INVALID_SEC)):
            self.bars_invalid = True
            events.append(
                f"HP/MP 连续 {now - self._invalid_since:.1f}s 无效"
                f"（读数 {float(hp):.3f}/{float(mp):.3f}，疑似死亡或血条 UI 失效）")

    def _track_screen(self, now, signature, events):
        if signature is None:
            return
        if self._sig_anchor is None:
            self._sig_anchor = signature
            self._same_since = now
            self.screen_stuck = False
            self.last_signature_diff = None
            return
        diff = self.signature_diff(self._sig_anchor, signature)
        self.last_signature_diff = diff
        if diff > float(cfg.SCREEN_DIFF_THRESHOLD):
            # 和“上一次变化后的锚点”比，慢速漂移也会被识别成变化
            self._sig_anchor = signature
            self._same_since = now
            self.screen_stuck = False
            return
        if (not self.screen_stuck
                and (now - self._same_since) >= float(cfg.SCREEN_STUCK_SEC)):
            self.screen_stuck = True
            events.append(
                f"画面 {now - self._same_since:.0f}s 无变化（卡死/掉线/读图？）")

    @staticmethod
    def signature_diff(a, b):
        if not a or not b or len(a) != len(b):
            return float("inf")
        return sum(abs(float(x) - float(y)) for x, y in zip(a, b)) / len(a)

    # ── 小工具 ──────────────────────────────────────────────────────
    def _notify(self, now):
        if not cfg.ANOMALY_BEEP_ENABLED:
            return
        if (now - self._last_beep) < float(cfg.ANOMALY_BEEP_INTERVAL):
            return
        self._last_beep = now
        try:
            self.notifier(2)
        except Exception:                                        # noqa: BLE001
            pass

    def _reset(self):
        self.bars_invalid = False
        self.screen_stuck = False
        self.capture_lost = False
        self.infer_broken = False
        self._invalid_since = None
        self._sig_anchor = None
        self._same_since = None
        self._capture_fail = 0
        self._infer_fail = 0
        self.last_events = []
