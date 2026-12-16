"""
局部运动控制（第一步闭环）：只负责“方向 / 跳跃 / 抓梯”三个动作原语。

为什么单独一层：
  · 换台步骤里真正按键的只有三件事：按住左右、点跳、按抓梯；把它们从
    combat_fsm 里抽出来后，step_executor 只关心“现在该处于哪个阶段”，
    不必再直接摸 controller 的键位细节；
  · 这一层不判超时、不读写路径、不决定目标 x，所以两条执行路径（旧
    _execute_step / 新 step_executor）可以用同一套按键语义做 A/B 对比；
  · 默认配置（NAV_STEP_EXECUTOR_ENABLED=False）下本模块不会被实例化到
    决策链路上，但构造函数足够轻，常驻也不增加任何按键。

边界：
  · 只调用 GameController 的既有方法（set_direction / press_ladder /
    try_jump / start_down_jump / down_jump_active），不新增键位、不改冷却；
  · 时间只吃外部传入的 now，方便离线自检用假时钟。
"""

from __future__ import annotations

import time

# 方向只有左右两档；set_direction(None) 是松键，不在这里暴露成第三个方向。
DIRECTIONS = ("left", "right")


class MotionControl:
    """方向/跳跃/抓梯的最小封装；每个方法都直接落到 controller 上。"""

    def __init__(self, controller, clock=None):
        self.controller = controller
        self.clock = clock or time.time
        self.last_direction = None

    # ── 方向 ────────────────────────────────────────────────────────
    def hold(self):
        """松开方向键（与 controller.set_direction(None) 等价）。"""
        self.controller.set_direction(None)
        self.last_direction = None

    def walk(self, direction):
        """按住一个方向；非法方向按松键处理，绝不把 None 当字符串按下去。"""
        if direction not in DIRECTIONS:
            self.hold()
            return None
        self.controller.set_direction(direction)
        self.last_direction = direction
        return direction

    def direction_toward(self, player_x, target_x):
        """朝 target_x 的方向；调用即按键，返回实际按下的方向。

        与旧 _walk_toward 完全同口径：target_x > player_x 向右，否则向左
        （相等时向左，保证“到了但不满足容差”的边界帧行为一致）。
        """
        direction = "right" if float(target_x) > float(player_x) else "left"
        return self.walk(direction)

    # ── 跳跃 / 抓梯 ─────────────────────────────────────────────────
    def jump(self, now):
        """点跳；冷却中返回 False，由上层决定是否继续等。"""
        return bool(self.controller.try_jump(now))

    def grab_ladder(self):
        """按抓梯键；时序与冷却仍由 controller 统一管理。"""
        self.controller.press_ladder()

    def down_jump_active(self):
        return bool(self.controller.down_jump_active())

    def start_down_jump(self, now):
        """开始“按住下 + 点跳”时序；退避中返回 False。"""
        return bool(self.controller.start_down_jump(now))


__all__ = ["MotionControl", "DIRECTIONS"]
