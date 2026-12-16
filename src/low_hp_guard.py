"""
无药 / 持续低血兜底（第八阶段，默认关闭）。

背景：controller.auto_heal 只负责“低于阈值就按一次红药”。当背包没药、键位不对、
喝药被卡住或怪太猛时，它会一直按药但血量就是上不去，角色迟早会死；这里补的是
“按了也没用”这一层判断。

怎么判：
  · 只在 bars_valid=True（异常监控认为血条读数可信）且 HP>0 时统计，绝不把无效
    读数当成低血——与现有监控的语义保持一致；
  · 每次“补过药且仍低于 LOW_HP_SAFE_THRESHOLD”记一次触发，只统计
    LOW_HP_FAIL_WINDOW_SEC 窗口内的次数；
  · 窗口内次数达到 LOW_HP_FAIL_MAX_TRIGGERS → 兜底一次。

兜底动作（LOW_HP_FALLBACK_ACTION）：
  · town：交回 main 走既有 TOWN_RETURN_STEPS（ChannelAction，非阻塞安全序列，
          一步一确认、可过图校验），本模块不自己发任何按键；
  · stop：交回 main 直接安全停机告警。

不循环重试：一旦兜底过一次就 latch 住，之后的 update() 不再产出动作；
回城序列起不来/失败时由 main 调 note_failure() 记录原因并停手，同样不再重试，
必须人工确认后重启或显式 reset()。
"""

from __future__ import annotations

from . import config as cfg


class LowHPGuard:
    """低血兜底判定；只出结论，不动按键。"""

    def __init__(self):
        self.triggers = []            # 窗口内“补药后仍低血”的时刻
        self.latched = False          # 已兜底过：不再重复触发
        self.failed = False           # 回城失败/按配置停机
        self.started_at = None        # 兜底动作开始时刻
        self.escalations = 0
        self.last_reason = ""
        self.last_error = ""

    # ── 配置状态 ────────────────────────────────────────────────────
    @property
    def enabled(self):
        return bool(cfg.LOW_HP_FALLBACK_ENABLED)

    def reset(self):
        self.triggers = []
        self.latched = False
        self.failed = False
        self.started_at = None
        self.last_reason = ""
        self.last_error = ""

    def window_count(self, now):
        """窗口内的触发次数（顺手把过期记录清掉）。"""
        window = float(cfg.LOW_HP_FAIL_WINDOW_SEC)
        now = float(now)
        self.triggers = [t for t in self.triggers if (now - float(t)) <= window]
        return len(self.triggers)

    def status_text(self):
        if self.failed:
            return "低血兜底失败（已停手）"
        if self.latched:
            return "低血兜底已触发"
        return f"低血兜底待命({len(self.triggers)})"

    # ── 主入口 ──────────────────────────────────────────────────────
    def update(self, now, hp=None, bars_valid=True, healed=False):
        """每帧调一次；返回 {"action","just_escalated","reason","triggers"}。

        healed：这一帧是否真的按过药（由 main 用 auto_heal 返回的时间变化判断）。
        bars_valid=False 时按现有监控语义“读数不可信”，不统计也不触发。
        """
        now = float(now)
        result = {"action": None, "just_escalated": False, "reason": "",
                  "triggers": 0}
        if not self.enabled:
            return result
        if self.latched:
            result["triggers"] = len(self.triggers)
            return result
        if not bars_valid or hp is None or float(hp) <= 0.0:
            # 无效读数不当低血：只清理窗口，不计触发
            result["triggers"] = self.window_count(now)
            return result

        hp = float(hp)
        threshold = float(cfg.LOW_HP_SAFE_THRESHOLD)
        if hp >= threshold:
            if self.triggers:
                self.triggers = []
                self.last_reason = ""
            return result

        if healed:
            self.triggers.append(now)
        count = self.window_count(now)
        result["triggers"] = count
        need = max(1, int(cfg.LOW_HP_FAIL_MAX_TRIGGERS))
        if count < need:
            self.last_reason = (f"补药 {count}/{need} 次仍低于 "
                                f"{threshold * 100:.0f}%")
            return result

        action = str(cfg.LOW_HP_FALLBACK_ACTION or "town").strip().lower()
        if action not in ("town", "stop"):
            action = "town"           # 配错值按最保守的回城处理，不静默停机
        self.latched = True
        self.started_at = now
        self.escalations += 1
        self.last_reason = (f"HP {hp * 100:.0f}% 在 "
                            f"{float(cfg.LOW_HP_FAIL_WINDOW_SEC):.0f}s 内"
                            f"补药 {count} 次仍低于 {threshold * 100:.0f}%")
        result.update({"action": action, "just_escalated": True,
                       "reason": self.last_reason})
        return result

    # ── 兜底结果回写 ────────────────────────────────────────────────
    def note_started(self, now):
        """回城序列已成功启动。"""
        self.started_at = float(now)

    def note_failure(self, reason=""):
        """回城起不来/失败：保持停手，latch 不放，绝不自动重试。"""
        self.failed = True
        self.latched = True
        self.last_error = str(reason or "兜底动作失败")
        self.last_reason = self.last_error
