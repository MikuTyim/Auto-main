"""
控制器模块：模拟键盘操作，控制角色移动和攻击。

2026-12-09 优化重点：
  · 改为**非阻塞**移动：方向键按住，由主循环持续决策；不再每次 sleep 0.5s；
  · 进入 ATTACK_STOP_RADIUS 自动松键，减少贴脸抖动和来回过冲；
  · 攻击、跳跃、补药都有独立冷却；
  · 目标在可跳高差内时自动起跳接近；
  · 退出/异常统一释放所有按键，避免角色一直跑。

2026-12-16 挂机核心第一阶段：
  · 按键改为“按下 → 记下松键时刻 → tick() 到点松开”，保持时间带随机抖动；
    这样拟人化不需要在关键路径里sleep；
  · 攻击/跳跃冷却在基础值上叠加随机抖动（均匀或正态，可配）；
  · 群攻/单攻按周边怪数选键；新增 Buff/拾取/抓梯按键；
  · 新增“按住下 → 点跳 → 保持总时长 → 松开”的安全下跳时序，带冷却与超时退避。
"""

from __future__ import annotations

import logging
import math
import random
import time

try:                                                             # DirectInput 优先
    import pydirectinput as _input
    _INPUT_BACKEND = "pydirectinput"
except Exception:                                                # noqa: BLE001
    try:
        import pyautogui as _input
        _INPUT_BACKEND = "pyautogui"
    except Exception:                                            # noqa: BLE001
        _input = None
        _INPUT_BACKEND = "none"

from . import config as cfg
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


def hold_seconds():
    """一次按键的保持时长（秒），在 KEY_HOLD_SEC 范围内随机。"""
    lo, hi = cfg.KEY_HOLD_SEC
    lo, hi = float(lo), float(hi)
    if hi < lo:
        lo, hi = hi, lo
    return random.uniform(lo, hi)


def jitter_seconds(base, spread):
    """返回 base + 抖动；抖动 ∈ [0, spread]。

    只往上加、不往下减，保证实际冷却不会短于配置的基础值（不会越打越快）。
    正态分布也截断到 [0, spread]，避免长尾把冷却拉得过长。
    """
    base = float(base)
    spread = float(spread)
    if not cfg.HUMANIZE_ENABLED or spread <= 0.0:
        return base
    if str(cfg.JITTER_DISTRIBUTION).lower() == "normal":
        value = random.gauss(spread / 2.0, spread / 4.0)
        value = min(max(value, 0.0), spread)
    else:
        value = random.uniform(0.0, spread)
    return base + value


class GameController:
    """游戏控制器。"""

    def __init__(self):
        self.clock = time.time        # 可替换成假时钟，方便离线自检
        self.last_attack_time = 0.0
        self.last_jump_time = 0.0
        self.last_heal_time = 0.0
        self.last_mp_time = 0.0
        self.last_down_jump_time = 0.0
        self.held_dir = None          # 'left' / 'right' / None
        self.last_hp_percent = 1.0
        self.last_mp_percent = 1.0
        # 默认 Interception，不可用时自动回退 SendInput；原因留在 backend_reason
        self.keyboard = create_backend()
        self.backend = self.keyboard.name
        self.backend_reason = self.keyboard.reason
        self._last_key_error = ""
        self._last_action = "等待中"
        # 非阻塞按键：key -> 该松开的时刻；由 tick() 统一收尾
        self._pending_up = {}
        self._attack_ready_at = 0.0
        self._jump_ready_at = 0.0
        self._downjump = None         # 下跳时序状态；None 表示不在下跳
        self._downjump_ready_at = 0.0

    def _now(self):
        return float(self.clock())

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
        """按一下：立即按下，tick() 到点松开（保持时间带抖动）。

        不再调用阻塞的 _input.press / sleep，主循环不会因为按键而停顿。
        """
        hold = hold_seconds()
        self._pending_up.pop(key, None)
        self._key_down(key)
        self._pending_up[key] = self._now() + hold

    def tick(self, now=None):
        """主循环每帧调用：松开所有到点的按键。"""
        now = self._now() if now is None else float(now)
        for key, deadline in list(self._pending_up.items()):
            if now >= deadline:
                self._pending_up.pop(key, None)
                self._key_up(key)

    def _hold(self, key):
        """持续按住：清掉这个键可能残留的“到点松开”计划。"""
        self._pending_up.pop(key, None)
        self._key_down(key)

    def _let_go(self, key):
        self._pending_up.pop(key, None)
        self._key_up(key)

    def set_direction(self, direction):
        """按住/松开一个方向键；同一方向不重复发送。"""
        if direction == self.held_dir:
            return
        if self.held_dir == "left":
            self._let_go(KEY_LEFT)
        elif self.held_dir == "right":
            self._let_go(KEY_RIGHT)
        self.held_dir = direction
        if direction == "left":
            self._hold(KEY_LEFT)
        elif direction == "right":
            self._hold(KEY_RIGHT)

    def release_all(self):
        """退出/异常时兜底：绝不能把方向键留在按下状态。"""
        for key in list(self._pending_up):
            self._pending_up.pop(key, None)
            self._key_up(key)
        self._cancel_down_jump()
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
        self._press(KEY_RIGHT if dx > 0 else KEY_LEFT)

    # ── 攻击 / 跳跃（带拟人化冷却）──────────────────────────────────
    def attack_ready_in(self, now=None):
        """距离下一次允许攻击还有多少秒（0 表示现在就能打）。"""
        now = self._now() if now is None else float(now)
        return max(0.0, self._attack_ready_at - now)

    def try_attack(self, monster_count=0, now=None):
        """冷却就绪时发一次攻击；周边怪数够就用群攻键。返回是否真的按下。"""
        now = self._now() if now is None else float(now)
        if now < self._attack_ready_at:
            return False
        group = int(monster_count) >= int(cfg.GROUP_ATTACK_MONSTER_COUNT)
        key = cfg.KEY_ATTACK_GROUP if group else KEY_ATTACK
        self._press(key)
        self.last_attack_time = now
        self._attack_ready_at = now + jitter_seconds(
            ATTACK_DELAY, cfg.ATTACK_COOLDOWN_JITTER)
        return True

    def try_jump(self, now=None):
        """冷却就绪时跳一次。返回是否真的按下。"""
        now = self._now() if now is None else float(now)
        if now < self._jump_ready_at:
            return False
        self._press(KEY_JUMP)
        self.last_jump_time = now
        self._jump_ready_at = now + jitter_seconds(
            JUMP_COOLDOWN, cfg.JUMP_COOLDOWN_JITTER)
        return True

    # ── 新的战斗决策 ────────────────────────────────────────────────
    def update_combat(self, player, target, dist=None, monster_count=0):
        """每帧调用：返回本次动作文本（move/attack/jump/idle）。"""
        if player is None or target is None:
            self.set_direction(None)
            self._last_action = "待机（无目标）"
            return self._last_action

        now = self._now()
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
            and now >= self._jump_ready_at
        )
        if can_jump and self.try_jump(now):
            self._last_action = f"跳跃接近上方目标 (高差 {dy:+.0f}px)"
            _log(f"🦘 {self._last_action}")
            return self._last_action

        # 3) 攻击：进入攻击半径且冷却结束（周边怪多就换群攻键）
        if dist <= ATTACK_RADIUS:
            self.ensure_facing_target((px, py), (tx, ty))
            if self.try_attack(monster_count, now):
                group = int(monster_count) >= int(cfg.GROUP_ATTACK_MONSTER_COUNT)
                tag = f"群攻/{monster_count}只" if group else "单攻"
                self._last_action = f"{tag} (距离 {dist:.0f}px)"
                _log(f"⚔️ {self._last_action}")
                return self._last_action

        if dist > ATTACK_RADIUS:
            self._last_action = f"移动接近 (距离 {dist:.0f}px)"
        elif dist > ATTACK_STOP_RADIUS:
            self._last_action = f"调整站位 (距离 {dist:.0f}px)"
        else:
            self._last_action = f"{tag_text(monster_count)}等攻击冷却 (距离 {dist:.0f}px)"
        return self._last_action

    def attack_monster(self, player_pos, target_pos, dist):
        """兼容旧接口：发出一次攻击（不控制移动）。"""
        now = self._now()
        if dist is not None and dist <= ATTACK_RADIUS \
                and (now - self.last_attack_time) > ATTACK_DELAY:
            self.ensure_facing_target(player_pos, target_pos)
            return self.try_attack(0, now)
        return False

    def jump(self):
        self._press(KEY_JUMP)

    # ── 其它技能键 ──────────────────────────────────────────────────
    def press_buff(self, key):
        """补 Buff：到点由状态机调用，同一 Buff 不会在冷却内重复按。"""
        if not key:
            return False
        self._press(str(key))
        return True

    def press_pickup(self):
        self._press(cfg.KEY_PICKUP)

    def press_ladder(self):
        """抓梯：默认用“上”方向键，具体键位见 config.KEY_LADDER_GRAB。"""
        self._press(cfg.KEY_LADDER_GRAB)

    # ── 安全下跳（按住下 → 点跳 → 保持总时长 → 松开）──────────────
    def down_jump_active(self):
        return self._downjump is not None

    def start_down_jump(self, now=None):
        """开始一次安全下跳。冷却中/正在下跳时返回 False，绝不连发。"""
        now = self._now() if now is None else float(now)
        if self._downjump is not None or now < self._downjump_ready_at:
            return False
        # 必须先松开左右：按住方向时“下+跳”会被游戏判定成斜跳/普通跳
        self.set_direction(None)
        self._key_down(cfg.KEY_DOWN)
        self._downjump = {"t0": now, "jumped_at": None}
        self.last_down_jump_time = now
        # 先占住冷却位，防止同一帧被重复 start
        self._downjump_ready_at = now + float(cfg.DOWN_JUMP_COOLDOWN) \
            + jitter_seconds(0.0, cfg.JUMP_COOLDOWN_JITTER)
        return True

    def update_down_jump(self, now=None):
        """推进下跳时序；返回 idle/holding/jumping/done/timeout。"""
        state = self._downjump
        if state is None:
            return "idle"
        now = self._now() if now is None else float(now)
        elapsed = now - state["t0"]

        # 超时保护：宁可松键退避，也不能一直按着“下”
        if elapsed > float(cfg.DOWN_JUMP_TIMEOUT):
            self._cancel_down_jump()
            self._downjump_ready_at = now + float(cfg.DOWN_JUMP_BACKOFF)
            _log("⚠️ 安全下跳超时，已松开下键并退避")
            return "timeout"

        if state["jumped_at"] is None:
            if elapsed >= float(cfg.DOWN_JUMP_HOLD_SEC):
                self._press(KEY_JUMP)
                state["jumped_at"] = now
                self._jump_ready_at = now + jitter_seconds(
                    JUMP_COOLDOWN, cfg.JUMP_COOLDOWN_JITTER)
                return "jumping"
            return "holding"

        total = max(float(cfg.DOWN_JUMP_HOLD_SEC) + 0.05,
                    float(cfg.DOWN_JUMP_TOTAL_SEC))
        if elapsed >= total:
            self._key_up(cfg.KEY_DOWN)
            self._downjump = None
            self._downjump_ready_at = now + jitter_seconds(
                cfg.DOWN_JUMP_COOLDOWN, cfg.JUMP_COOLDOWN_JITTER)
            return "done"
        return "jumping"

    def _cancel_down_jump(self):
        if self._downjump is not None:
            self._downjump = None
            self._key_up(cfg.KEY_DOWN)

    # ── 补药 ────────────────────────────────────────────────────────
    def heal(self):
        self._press(KEY_HEAL)
        _log(f"💊 补血中 (HP: {self.last_hp_percent * 100:.1f}%)")

    def mp_recovery(self):
        self._press(KEY_MP)
        _log(f"💊 补蓝中 (MP: {self.last_mp_percent * 100:.1f}%)")

    def auto_heal(self, hp_percent, mp_percent, last_heal_time=None):
        """自动补血/补蓝，返回新的上次补药时间。"""
        now = self._now()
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


def tag_text(monster_count):
    """攻击冷却提示里的“单攻/群攻”标签，和 try_attack 的选键保持一致。"""
    return "群攻" if int(monster_count) >= int(
        cfg.GROUP_ATTACK_MONSTER_COUNT) else "单攻"
