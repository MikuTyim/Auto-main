"""
控制器模块：模拟键盘操作，控制角色移动和攻击。

2026-12-09 优化重点：
  · 改为**非阻塞**移动：方向键按住，由主循环持续决策；不再每次 sleep 0.5s；
  · 进入 ATTACK_STOP_RADIUS 自动松键，减少贴脸抖动和来回过冲；
  · 攻击、跳跃、补药都有独立冷却；
  · 目标在可跳高差内时自动起跳接近；
  · 退出/异常统一释放所有按键，避免角色一直跑。
"""

from __future__ import annotations

import logging
import math
import random
import time

from .config import (
    ATTACK_DELAY, ATTACK_RADIUS, ATTACK_STOP_RADIUS, DEBUG_MODE,
    HEAL_COOLDOWN, HP_THRESHOLD, JUMP_COOLDOWN, JUMP_DY_THRESHOLD,
    JUMP_HORIZONTAL_MAX, KEY_ATTACK, KEY_HEAL, KEY_JUMP, KEY_LEFT, KEY_MP,
    KEY_RIGHT, MOVE_DEADZONE, MP_THRESHOLD, POTION_MIN_VALID,
)
from .keyboard_backend import create_backend

logger = logging.getLogger("auto-maple.controller")


def _log(msg):
    if DEBUG_MODE:
        print(msg)


class GameController:
    """游戏控制器。"""

    def __init__(self):
        self.last_attack_time = 0.0
        self.last_jump_time = 0.0
        self.last_heal_time = 0.0
        self.last_mp_time = 0.0
        self.held_dir = None          # 'left' / 'right' / None
        self.last_hp_percent = 1.0
        self.last_mp_percent = 1.0
        # 默认 Interception，不可用时自动回退 SendInput；原因留在 backend_reason
        self.keyboard = create_backend()
        self.backend = self.keyboard.name
        self.backend_reason = self.keyboard.reason
        self._last_key_error = ""
        self._last_action = "等待中"

    # ── 底层按键 ─────────────────────────────────────────────────────
    def _report_key_error(self, action, key, exc):
        """按键失败必须可见：日志 + 界面状态，重复报错只打一次。"""
        msg = f"{action}({key}) 失败[{self.backend}]: {exc}"
        if msg != self._last_key_error:
            self._last_key_error = msg
            logger.warning("⌨️ %s", msg)
        self._last_action = f"按键失败（{self.backend}）"

    def _key_down(self, key):
        try:
            self.keyboard.key_down(key)
        except Exception as e:                                   # noqa: BLE001
            self._report_key_error("keyDown", key, e)

    def _key_up(self, key):
        try:
            self.keyboard.key_up(key)
        except Exception as e:                                   # noqa: BLE001
            self._report_key_error("keyUp", key, e)

    def _press(self, key):
        try:
            self.keyboard.press(key)
        except Exception as e:                                   # noqa: BLE001
            self._report_key_error("press", key, e)

    def set_direction(self, direction):
        """按住/松开一个方向键；同一方向不重复发送。"""
        if direction == self.held_dir:
            return
        if self.held_dir == "left":
            self._key_up(KEY_LEFT)
        elif self.held_dir == "right":
            self._key_up(KEY_RIGHT)
        self.held_dir = direction
        if direction == "left":
            self._key_down(KEY_LEFT)
        elif direction == "right":
            self._key_down(KEY_RIGHT)

    def release_all(self):
        """退出/异常时兜底：绝不能把方向键留在按下状态。"""
        self.set_direction(None)
        try:
            self.keyboard.release_all()
            self._last_action = "已停止（按键已释放）"
        except Exception as e:                                   # noqa: BLE001
            # 这里不能吞：方向键卡住会让角色一直跑，必须让人看到
            self._last_action = "已停止，但按键释放失败（见日志）"
            logger.critical("⌨️ 释放全部按键失败（%s）: %s", self.backend, e)

    # ── 兼容旧接口（非阻塞版）───────────────────────────────────────
    def move_toward_target(self, player_pos, target_pos):
        dx = target_pos[0] - player_pos[0]
        if abs(dx) <= MOVE_DEADZONE:
            self.set_direction(None)
        elif dx > 0:
            self.set_direction("right")
        else:
            self.set_direction("left")

    def ensure_facing_target(self, player_pos, target_pos):
        if not player_pos or not target_pos:
            return
        dx = target_pos[0] - player_pos[0]
        if abs(dx) <= MOVE_DEADZONE:
            return
        want = "right" if dx > 0 else "left"
        # 已经按住同方向时不能 tap：keyUp 会把持续移动也一起松掉
        if self.held_dir == want:
            return
        self.set_direction(None)
        key = KEY_RIGHT if dx > 0 else KEY_LEFT
        self._key_down(key)
        time.sleep(0.02)
        self._key_up(key)

    # ── 新的战斗决策 ────────────────────────────────────────────────
    def update_combat(self, player, target, dist=None):
        """每帧调用：返回本次动作文本（move/attack/jump/idle）。"""
        if player is None or target is None:
            self.set_direction(None)
            self._last_action = "待机（无目标）"
            return self._last_action

        now = time.time()
        px, py = player.center
        tx, ty = target.center
        p_feet = player.bottom_center[1]
        t_feet = target.bottom_center[1]
        dx = tx - px
        dy = t_feet - p_feet
        if dist is None:
            dist = math.hypot(tx - px, ty - py)

        # 1) 方向：进入停止半径或死区就松键，否则朝目标按住
        if dist <= ATTACK_STOP_RADIUS or abs(dx) <= MOVE_DEADZONE:
            self.set_direction(None)
        elif dx > 0:
            self.set_direction("right")
        else:
            self.set_direction("left")

        # 2) 目标在可跳高差内 → 起跳（水平不能离太远）
        # 只对“目标在上方”起跳；目标在下方时跳会直接掉下平台
        can_jump = (
            dy <= -JUMP_DY_THRESHOLD
            and abs(dx) <= JUMP_HORIZONTAL_MAX
            and (now - self.last_jump_time) >= JUMP_COOLDOWN
        )
        if can_jump:
            self._press(KEY_JUMP)
            self.last_jump_time = now
            self._last_action = f"跳跃接近上方目标 (高差 {dy:+.0f}px)"
            _log(f"🦘 {self._last_action}")
            return self._last_action

        # 3) 攻击：进入攻击半径且冷却结束
        if dist <= ATTACK_RADIUS and (now - self.last_attack_time) >= ATTACK_DELAY:
            self.ensure_facing_target((px, py), (tx, ty))
            self._press(KEY_ATTACK)
            self.last_attack_time = now
            self._last_action = f"攻击 (距离 {dist:.0f}px)"
            _log(f"⚔️ {self._last_action}")
            return self._last_action

        if dist > ATTACK_RADIUS:
            self._last_action = f"移动接近 (距离 {dist:.0f}px)"
        elif dist > ATTACK_STOP_RADIUS:
            self._last_action = f"调整站位 (距离 {dist:.0f}px)"
        else:
            self._last_action = f"等攻击冷却 (距离 {dist:.0f}px)"
        return self._last_action

    def attack_monster(self, player_pos, target_pos, dist):
        """兼容旧接口：发出一次攻击（不控制移动）。"""
        now = time.time()
        if dist is not None and dist <= ATTACK_RADIUS \
                and (now - self.last_attack_time) > ATTACK_DELAY:
            self.ensure_facing_target(player_pos, target_pos)
            self._press(KEY_ATTACK)
            self.last_attack_time = now
            return True
        return False

    def jump(self):
        self._press(KEY_JUMP)

    # ── 补药 ────────────────────────────────────────────────────────
    def heal(self):
        self._press(KEY_HEAL)
        _log(f"💊 补血中 (HP: {self.last_hp_percent * 100:.1f}%)")

    def mp_recovery(self):
        self._press(KEY_MP)
        _log(f"💊 补蓝中 (MP: {self.last_mp_percent * 100:.1f}%)")

    def auto_heal(self, hp_percent, mp_percent, last_heal_time=None):
        """自动补血/补蓝，返回新的上次补药时间。"""
        now = time.time()
        self.last_hp_percent = float(hp_percent)
        self.last_mp_percent = float(mp_percent)
        if last_heal_time is None:
            last_heal_time = self.last_heal_time
        if (now - last_heal_time) < HEAL_COOLDOWN:
            return last_heal_time
        healed = False
        # 0.0 往往是血条区域没对准/角色死亡，不是“没血”，不能每 0.3s 狂按补药
        if hp_percent > float(POTION_MIN_VALID) and hp_percent < HP_THRESHOLD:
            self.heal()
            healed = True
        if mp_percent > float(POTION_MIN_VALID) and mp_percent < MP_THRESHOLD:
            self.mp_recovery()
            healed = True
        if healed:
            self.last_heal_time = now + random.uniform(0.0, 0.03)
            return self.last_heal_time
        return last_heal_time
