"""
掉线/回登录界面守护（第八阶段，默认关闭）。

为什么需要：
  · 掉线后游戏会退回登录/选角界面，此时画面还在、截图还有，但角色已经不在
    游戏里；原来的挂机逻辑会继续“对着登录界面巡逻打怪”，既浪费按键也不安全；
  · AnomalyMonitor 的“画面 20s 无变化”只能事后报警，抓不到“画面在动但不是
    游戏”的情况，所以这里单独做一块“是不是掉回登录界面”的判定。

判定方式（三选一，优先顺序：外部回调 → 模板匹配 → 颜色特征）：
  · callback(frame)：外部注入的判定函数，返回 bool 或 (bool, 原因)；
  · 模板匹配：LOGIN_GUARD_TEMPLATE_PATH 指定的图 + LOGIN_GUARD_TEMPLATE_THRESHOLD；
  · 颜色特征：LOGIN_GUARD_ROI 内命中 LOGIN_GUARD_HSV_LOW~HIGH 的像素占比
    达到 LOGIN_GUARD_MIN_RATIO。
三样都没配好（或缺 cv2）时 enabled=False，主循环整块跳过，不产生任何调用。

防误判：
  · 连续 LOGIN_GUARD_CONFIRM_FRAMES 帧命中才算“掉线”；
  · 连续 LOGIN_GUARD_CLEAR_FRAMES 帧未命中才算“回到游戏”；
  · 恢复时复位基准（计数清零），旧帧的历史不会让下一次立刻又判成掉线。

本模块只做判定，不发按键；抬键/暂停/退出由 main.py 按 LOGIN_GUARD_ACTION 执行。
"""

from __future__ import annotations

import os

from . import config as cfg

try:                                                             # 离线自检可缺 cv2
    import cv2
    import numpy as np
except Exception:                                                # noqa: BLE001
    cv2 = None
    np = None


class LoginGuard:
    """登录界面/掉线判定；update() 每帧调一次，主循环只在 enabled 时才调用。"""

    def __init__(self, roi=None, template_path=None, hsv_low=None, hsv_high=None,
                 min_ratio=None, confirm_frames=None, clear_frames=None,
                 action=None, callback=None):
        self.roi = cfg.LOGIN_GUARD_ROI if roi is None else roi
        self.template_path = (str(cfg.LOGIN_GUARD_TEMPLATE_PATH or "")
                              if template_path is None else str(template_path))
        self.hsv_low = cfg.LOGIN_GUARD_HSV_LOW if hsv_low is None else hsv_low
        self.hsv_high = cfg.LOGIN_GUARD_HSV_HIGH if hsv_high is None else hsv_high
        self.min_ratio = (float(cfg.LOGIN_GUARD_MIN_RATIO)
                          if min_ratio is None else float(min_ratio))
        self.confirm_frames = (int(cfg.LOGIN_GUARD_CONFIRM_FRAMES)
                               if confirm_frames is None else int(confirm_frames))
        self.clear_frames = (int(cfg.LOGIN_GUARD_CLEAR_FRAMES)
                             if clear_frames is None else int(clear_frames))
        self.action = (str(cfg.LOGIN_GUARD_ACTION or "pause")
                       if action is None else str(action))
        self.callback = callback

        self.active = False           # 已确认处于登录/掉线状态
        self.just_hit = False
        self.just_cleared = False
        self.reason = ""
        self.last_error = ""
        self.last_ratio = None        # 颜色特征实测占比，供真机标定
        self.hits = 0                 # 连续命中帧数
        self.misses = 0               # 连续未命中帧数
        self.hit_count = 0            # 累计确认次数（诊断用）
        self.frames_checked = 0

    # ── 配置状态 ────────────────────────────────────────────────────
    @property
    def enabled(self):
        """总开关 + 至少一种检测方式可用；否则静默禁用，主循环整块跳过。"""
        if not bool(cfg.LOGIN_GUARD_ENABLED):
            return False
        return self._detector_ready()

    def _detector_ready(self):
        if self.callback is not None:
            return True
        if not self.roi:
            return False
        if self.template_path:
            return cv2 is not None and np is not None \
                and os.path.isfile(self.template_path)
        return cv2 is not None and np is not None

    def describe(self):
        if self.callback is not None:
            mode = "外部回调"
        elif self.template_path:
            mode = f"模板({self.template_path})"
        elif self.roi:
            mode = f"颜色 ROI={tuple(self.roi)}"
        else:
            mode = "未配置"
        return f"{mode} 确认={self.confirm_frames}帧 恢复={self.clear_frames}帧"

    def reset(self):
        """复位基准：确认/恢复计数与命中原因都清掉，不会“补触发”。"""
        self.active = False
        self.just_hit = False
        self.just_cleared = False
        self.reason = ""
        self.hits = 0
        self.misses = 0

    # ── 主入口 ──────────────────────────────────────────────────────
    def update(self, now, frame=None):
        """返回 {"hit","just_hit","just_cleared","action","reason","ratio"}。"""
        now = float(now)
        self.just_hit = False
        self.just_cleared = False
        if not self.enabled:
            return self._result()
        self.frames_checked += 1
        hit, reason = self._detect(frame)
        if hit:
            self.misses = 0
            self.hits += 1
            self.reason = reason
            if (not self.active) and self.hits >= max(1, self.confirm_frames):
                self.active = True
                self.just_hit = True
                self.hit_count += 1
            return self._result()
        self.hits = 0
        if not self.active:
            return self._result()
        self.misses += 1
        if self.misses >= max(1, self.clear_frames):
            self.active = False
            self.just_cleared = True
            self.hits = 0
            self.misses = 0
            self.reason = ""
        return self._result()

    def _result(self):
        return {"hit": bool(self.active), "just_hit": bool(self.just_hit),
                "just_cleared": bool(self.just_cleared),
                "action": str(self.action or "pause").lower(),
                "reason": self.reason, "ratio": self.last_ratio}

    # ── 判定 ────────────────────────────────────────────────────────
    def _detect(self, frame):
        if self.callback is not None:
            try:
                out = self.callback(frame)
            except Exception as e:                               # noqa: BLE001
                self.last_error = f"判定回调异常: {e}"
                return False, ""
            if isinstance(out, (tuple, list)):
                hit = bool(out[0]) if out else False
                reason = str(out[1]) if len(out) > 1 else ""
                return hit, reason
            return bool(out), ""
        if cv2 is None or np is None:
            return False, ""
        roi = self._crop(frame)
        if roi is None:
            return False, "ROI 越界/空图"
        if self.template_path:
            return self._match_template(roi)
        return self._match_color(roi)

    def _crop(self, frame):
        if frame is None or getattr(frame, "size", 0) == 0:
            return None
        try:
            h, w = frame.shape[:2]
            rx, ry, rw, rh = [float(v) for v in self.roi]
            x0 = max(0, min(w - 1, int(round(rx * w))))
            y0 = max(0, min(h - 1, int(round(ry * h))))
            x1 = max(x0 + 1, min(w, int(round((rx + rw) * w))))
            y1 = max(y0 + 1, min(h, int(round((ry + rh) * h))))
            patch = frame[y0:y1, x0:x1]
            if getattr(patch, "size", 0) == 0:
                return None
            return patch
        except Exception:                                        # noqa: BLE001
            return None

    def _match_template(self, roi):
        try:
            template = cv2.imread(self.template_path)
            if template is None:
                self.last_error = f"模板读取失败: {self.template_path}"
                return False, ""
            if (template.shape[0] > roi.shape[0]
                    or template.shape[1] > roi.shape[1]):
                self.last_error = "模板比 ROI 大，无法匹配"
                return False, ""
            result = cv2.matchTemplate(roi, template, cv2.TM_CCOEFF_NORMED)
            score = float(result.max()) if getattr(result, "size", 0) else 0.0
            self.last_ratio = score
            threshold = float(cfg.LOGIN_GUARD_TEMPLATE_THRESHOLD)
            return score >= threshold, (f"模板相似度 {score:.2f}" if score >= threshold
                                        else "")
        except Exception as e:                                   # noqa: BLE001
            self.last_error = f"模板匹配异常: {e}"
            return False, ""

    def _match_color(self, roi):
        try:
            hsv = cv2.cvtColor(roi, cv2.COLOR_BGR2HSV)
            mask = cv2.inRange(hsv, np.array(self.hsv_low, dtype=np.uint8),
                               np.array(self.hsv_high, dtype=np.uint8))
            total = max(1, int(roi.shape[0]) * int(roi.shape[1]))
            ratio = float(cv2.countNonZero(mask)) / float(total)
            self.last_ratio = ratio
            hit = ratio >= self.min_ratio
            return hit, (f"登录界面颜色占比 {ratio:.2f} ≥ {self.min_ratio:.2f}"
                         if hit else "")
        except Exception as e:                                   # noqa: BLE001
            self.last_error = f"颜色判定异常: {e}"
            return False, ""
