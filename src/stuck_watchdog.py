"""
卡死看门狗（第五阶段）。

为什么单独做：第四阶段只有“同目标打不动/拉黑”和“换台超时”，没有兜住
“人物站在那儿，小地图黄点 5~6 秒没动”这种情况（例如被地形卡住、抓梯失败、
换台路径走不通）。这里只做判定，不按键；按键/路径重算由 CombatFSM 执行。

判定输入：
  · point          小地图黄点 (mx, my)；None 表示本轮小地图不可用（直接放行）；
  · enabled        外部暂停（CrowdGuard / HP-MP 异常）时为 False，看门狗不动作；
  · ladder_failures 换台/抓梯累计失败次数（成功换层后由 FSM 清零）；
  · engaged        正在站桩输出（有目标且在停止半径内/刚出过手）：只对齐锚点，
                   不把“小地图没动”记成卡死（否则打怪 5.5s 就被反向微移）。

输出 dict：
  {"stuck": bool, "severity": None|"soft"|"pause", "reason": str}

  soft  → release_all + 一次反向微移/小跳 + 清路径缓存重算；
  pause → 连续多次脱困无效，按 config.STUCK_PAUSE_SEC 安全暂停并告警。
"""

from __future__ import annotations

import math

from . import config as cfg


class StuckWatchdog:
    """小地图位移 + 爬梯失败次数的卡死判定。"""

    def __init__(self):
        self.anchor = None
        self.anchor_at = 0.0
        self.escapes = []             # 脱困时刻，用于“连续多次无效”
        self.last_reason = ""

    def reset(self):
        self.anchor = None
        self.anchor_at = 0.0
        self.last_reason = ""

    def note_escape(self, now):
        now = float(now)
        window = float(cfg.STUCK_ESCAPE_WINDOW_SEC)
        self.escapes = [t for t in self.escapes if now - t <= window]
        self.escapes.append(now)
        self.anchor = None
        self.anchor_at = 0.0
        return len(self.escapes)

    def update(self, now, point, enabled=True, ladder_failures=0,
               engaged=False):
        """推进一帧判定。

        engaged=True 表示“正在站桩输出”（有目标且在停止半径内，或刚出过手）：
        此时小地图黄点不动是预期行为，只对齐锚点、不累计“无位移”，否则每
        5.5s 就会反向微移一次、连续三次后安全暂停（P0 实测现场）。
        """
        now = float(now)
        result = {"stuck": False, "severity": None, "reason": ""}
        if not cfg.STUCK_WATCHDOG_ENABLED or not enabled or point is None:
            # 暂停/小地图失效期间不判卡死，并把锚点对齐到当前，避免恢复瞬间误报
            self.anchor = None
            self.anchor_at = 0.0
            return result

        failures = int(ladder_failures)
        if failures >= int(cfg.STUCK_LADDER_FAIL_LIMIT):
            severity = self._severity(now)
            reason = f"爬梯/换台连续失败 {failures} 次"
            self.last_reason = reason
            self.note_escape(now)
            return {"stuck": True, "severity": severity, "reason": reason,
                    "no_move_s": (0.0 if self.anchor is None else
                                  round(max(0.0, now - self.anchor_at), 2)),
                    "move_px": None, "climb_fails": failures,
                    "escape_count": len(self.escapes)}

        if engaged:
            # 站桩输出：无位移不计，但锚点跟着走，目标一死立刻重新起算
            self.anchor = (float(point[0]), float(point[1]))
            self.anchor_at = now
            return result

        if self.anchor is None:
            self.anchor = (float(point[0]), float(point[1]))
            self.anchor_at = now
            return result

        moved = math.hypot(float(point[0]) - self.anchor[0],
                           float(point[1]) - self.anchor[1])
        if moved > float(cfg.STUCK_MIN_MOVE_PX):
            self.anchor = (float(point[0]), float(point[1]))
            self.anchor_at = now
            return result

        if (now - self.anchor_at) < float(cfg.STUCK_NO_MOVE_SEC):
            return result

        severity = self._severity(now)
        reason = f"小地图 {now - self.anchor_at:.1f}s 几乎无位移"
        self.last_reason = reason
        self.note_escape(now)
        return {"stuck": True, "severity": severity, "reason": reason,
                "no_move_s": round(max(0.0, now - self.anchor_at), 2),
                "move_px": round(moved, 2), "climb_fails": failures,
                "escape_count": len(self.escapes)}

    def _severity(self, now):
        window = float(cfg.STUCK_ESCAPE_WINDOW_SEC)
        recent = [t for t in self.escapes if now - t <= window]
        if len(recent) + 1 >= max(2, int(cfg.STUCK_ESCAPE_MAX)):
            return "pause"
        return "soft"
