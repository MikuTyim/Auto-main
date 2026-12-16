"""
换台步骤执行器（第一步闭环）：非阻塞离散状态机 + 输入执行 + 回执。

状态机只认一段路径（plan() 产出的 as_step() dict）：
  · walk —— 还没走到连接点 x，按方向键接近；
  · act  —— 已进入容差，正在执行动作（按抓梯 / 起跳 / 下跳）；
  · wait —— 动作已发出，等换层判据（由 CombatFSM 的换台推进负责 pop 路径）；
  · idle —— 没有在执行的步骤。

为什么不是“再写一遍 _execute_step”：
  · 旧实现把走位、按键、计时混在一个方法里，失败/成功没有统一出口；
    这里把“阶段”和“回执”显式化，成功 pop、单段超时、整段超时都能拿到
    同一份 StepReceipt，再由 CombatFSM 回写惩罚表；
  · 阶段推进全部按外部传入的 now 计时，不 sleep，主循环节奏不变。

与旧路径的等价约束（红线）：
  · 动作文本、按键顺序、时间戳写入点必须与 combat_fsm._execute_step 完全
    一致——两条路径共用同一批计时字段（host 的 _step_until/_grabbed_step/
    _await_until/_ladder_settle_until/_patrol_dir），不另存一份；
  · NAV_STEP_EXECUTOR_ENABLED=False 时本模块不参与任何决策；
  · NAV_CORRIDOR_ENABLED=False 时走廊判定整段跳过，不读时钟、不改方向。

host（CombatFSM）需要提供的字段/方法（duck-typing，避免循环 import）：
  _step_until, _grabbed_step, _await_until, _ladder_settle_until,
  _patrol_dir, _dash_hint(now, player_x, target_x, direction) -> str
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field

from . import config as cfg

PHASE_IDLE = "idle"
PHASE_WALK = "walk"
PHASE_ACT = "act"
PHASE_WAIT = "wait"


@dataclass
class StepReceipt:
    """一段路径的完成回执：成功 pop / 单段超时 / 整段超时都产出这一份。"""

    step: dict = field(default_factory=dict)
    ok: bool = False
    reason: str = ""
    at: float = 0.0
    elapsed: float = 0.0
    phase: str = PHASE_IDLE
    recoveries: int = 0
    value: int = 0            # 回写后的惩罚值（由 CombatFSM 填）

    def as_dict(self):
        return {
            "step": dict(self.step or {}),
            "ok": bool(self.ok),
            "reason": self.reason,
            "at": float(self.at),
            "elapsed": float(self.elapsed),
            "phase": self.phase,
            "recoveries": int(self.recoveries),
            "value": int(self.value),
        }


class StepExecutor:
    """把一段 step 拆成 walk/act/wait 的非阻塞状态机。"""

    def __init__(self, motion, clock=None):
        self.motion = motion
        self.clock = clock or time.time
        self.reset()

    # ── 生命周期 ────────────────────────────────────────────────────
    def reset(self):
        self.phase = PHASE_IDLE
        self.step_key = None
        self.action = ""
        self.entered_at = 0.0
        self.recoveries = 0
        self.last_receipt = None
        self._corridor_entry_x = None
        self._corridor_target_x = None
        self._corridor_last_x = None
        self._corridor_last_move_at = 0.0
        self._corridor_corrections = 0

    def snapshot(self):
        return {
            "phase": self.phase,
            "step_key": self.step_key,
            "action": self.action,
            "entered_at": float(self.entered_at),
            "recoveries": int(self.recoveries),
            "corrections": int(self._corridor_corrections),
        }

    # ── 主入口 ──────────────────────────────────────────────────────
    def execute(self, now, step, px, host):
        """执行一段路径，返回与旧 _execute_step 逐字一致的动作文本。"""
        if px is None:
            return "换台：玩家坐标缺失"
        px = float(px)
        action = str(step.get("action") or "")
        walk_x = float(step.get("x") or 0.0)
        tolerance = float(cfg.LADDER_APPROACH_TOLERANCE)
        self._enter_step(now, step, action)

        if action == "ladder":
            if host._grabbed_step:
                self.motion.hold()
                self.phase = PHASE_WAIT
                return "换台：已抓梯，等待换层"
            if abs(px - walk_x) <= tolerance:
                self.motion.hold()
                host._grabbed_step = True
                host._ladder_settle_until = now + float(
                    cfg.PLATFORM_LADDER_SETTLE_SEC)
                self.motion.grab_ladder()
                self.phase = PHASE_WAIT
                return f"换台：到梯子 x={walk_x:.0f}，按抓梯"
            return self._walk(now, px, walk_x, action, host)

        if action == "drop":
            if abs(px - walk_x) > tolerance:
                return self._walk(now, px, walk_x, action, host)
            self.motion.hold()
            self.phase = PHASE_ACT
            if self.motion.down_jump_active():
                return "换台：下跳时序进行中"
            if self.motion.start_down_jump(now):
                host._await_until = now + float(
                    cfg.DOWN_JUMP_TOTAL_SEC) + 0.4
                self.phase = PHASE_WAIT
                return "换台：下跳区到位，执行安全下跳"
            return "换台：下跳冷却中，等待"

        if action == "jump":
            if abs(px - walk_x) > tolerance:
                return self._walk(now, px, walk_x, action, host)
            self.motion.hold()
            self.phase = PHASE_ACT
            if now < host._await_until:
                self.phase = PHASE_WAIT
                return "换台：起跳后等待换层"
            if self.motion.jump(now):
                host._await_until = now + float(cfg.JUMP_COOLDOWN)
                self.phase = PHASE_WAIT
                return "换台：跳跃点起跳"
            return "换台：跳跃冷却中，等待"

        self.phase = PHASE_ACT
        return f"换台：未知动作 {action}"

    # ── 阶段与小工具 ────────────────────────────────────────────────
    def _enter_step(self, now, step, action):
        key = step.get("key")
        if key is None:
            key = (action, step.get("from"), step.get("to"), step.get("x"))
        if key != self.step_key:
            # 新的一段路径：走廊基准与恢复计数都要重新起算，不能把上一段的
            # 偏移/卡住经验套到新的连接点上。
            self.step_key = key
            self.action = action
            self.entered_at = float(now)
            self.recoveries = 0
            self._corridor_entry_x = None
            self._corridor_target_x = None
            self._corridor_last_x = None
            self._corridor_last_move_at = float(now)
            self._corridor_corrections = 0
            self.phase = PHASE_WALK

    def _walk(self, now, px, target_x, action, host):
        """与 combat_fsm._walk_toward 逐字段一致：计时→方向→位移技→文本。"""
        if host._step_until <= 0.0:
            host._step_until = now + float(cfg.TOPOLOGY_STEP_TIMEOUT)
        direction = self.motion.direction_toward(px, target_x)
        host._patrol_dir = direction
        # 第八阶段：前往拓扑连接点（梯子 x / 下跳区 / 跳跃点）的长距离段可用位移技
        hint = host._dash_hint(now, px, target_x, direction)
        text = (f"换台：走向{action}点 x={target_x:.0f}"
                f"（差 {abs(target_x - px):.0f}px）")
        suffix = self._corridor(now, px, target_x)
        if hint:
            text += f" | {hint}"
        return text + suffix

    def _corridor(self, now, px, target_x):
        """走廊修正 + 长时间无位移小跳；关闭时立刻返回空串（零行为差异）。"""
        if not bool(getattr(cfg, "NAV_CORRIDOR_ENABLED", False)):
            return ""
        if self._corridor_entry_x is None:
            self._corridor_entry_x = px
            self._corridor_target_x = target_x
            self._corridor_last_x = px
            self._corridor_last_move_at = now
            return ""
        margin = float(getattr(cfg, "NAV_CORRIDOR_MARGIN_PX", 60) or 0.0)
        lo = min(self._corridor_entry_x, target_x) - margin
        hi = max(self._corridor_entry_x, target_x) + margin
        parts = []
        if px < lo or px > hi:
            # 偏出走廊：方向已由 direction_toward 重新下发，这里只记账，
            # 避免和方向键抢语义（连续 set_direction 是幂等的）。
            self._corridor_corrections += 1
            parts.append("走廊修正")
        if abs(px - self._corridor_last_x) >= 1.0:
            self._corridor_last_x = px
            self._corridor_last_move_at = now
        else:
            # 走不动多半是顶墙/踩边：按单段超时的 1/4 作为恢复节拍，小跳一下
            window = max(0.4, float(cfg.TOPOLOGY_STEP_TIMEOUT) * 0.25)
            if now - self._corridor_last_move_at >= window:
                self._corridor_last_move_at = now
                if self.motion.jump(now):
                    self.recoveries += 1
                    parts.append("走廊恢复")
        return "".join(f" | {part}" for part in parts)

    # ── 回执 ────────────────────────────────────────────────────────
    def note_arrived(self, step, now):
        """换层判据命中、路径 pop 成功：产出一条 ok 回执并回到 idle。"""
        receipt = StepReceipt(step=dict(step or {}), ok=True, reason="arrived",
                              at=float(now),
                              elapsed=max(0.0, float(now) - self.entered_at),
                              phase=self.phase, recoveries=self.recoveries)
        self._finish(receipt)
        return receipt

    def note_failed(self, step, now, reason="failed"):
        """单段超时 / 整段换台超时：产出失败回执，交给上层加惩罚。"""
        receipt = StepReceipt(step=dict(step or {}), ok=False, reason=str(reason),
                              at=float(now),
                              elapsed=max(0.0, float(now) - self.entered_at),
                              phase=self.phase, recoveries=self.recoveries)
        self._finish(receipt)
        return receipt

    def _finish(self, receipt):
        self.last_receipt = receipt
        self.phase = PHASE_IDLE
        self.step_key = None
        self._corridor_entry_x = None
        self._corridor_target_x = None


__all__ = ["StepExecutor", "StepReceipt",
           "PHASE_IDLE", "PHASE_WALK", "PHASE_ACT", "PHASE_WAIT"]
