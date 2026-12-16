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

from . import config as cfg
from .config import (
    ATTACK_DELAY, ATTACK_RADIUS, ATTACK_STOP_RADIUS, DEBUG_MODE,
    HEAL_COOLDOWN, HP_THRESHOLD, JUMP_COOLDOWN, JUMP_DY_THRESHOLD,
    JUMP_HORIZONTAL_MAX, KEY_ATTACK, KEY_HEAL, KEY_JUMP, KEY_LEFT, KEY_MP,
    KEY_RIGHT, MOVE_DEADZONE, MP_THRESHOLD, POTION_MIN_VALID,
)
from .input_arbiter import InputArbiter
from .keyboard_backend import create_backend
from .key_driver import NullDriver

logger = logging.getLogger("auto-maple.controller")


class _DriverBackend:
    """把七阶段的 KeyDriver（key_down/key_up）适配成 keyboard_backend 后端。

    生产路径不用它：默认后端由 keyboard_backend.create_backend() 决定
    （Interception 驱动注入优先）。只有自检/扩展通过 GameController(driver=...)
    注入自定义驱动时才需要这层适配，保证控制器始终只认一套后端接口。
    """

    def __init__(self, driver):
        self._driver = driver
        self.name = getattr(driver, "name", "none")
        self.reason = f"外部注入驱动 {self.name}"
        self._pressed = set()

    def key_down(self, key):
        self._driver.key_down(key)
        self._pressed.add(key)

    def key_up(self, key):
        # 即使不在按下集合里也要抬：宁可多发一次 UP，也不能漏抬
        self._driver.key_up(key)
        self._pressed.discard(key)

    def release_all(self):
        errors = []
        for key in list(self._pressed):
            try:
                self._driver.key_up(key)
                self._pressed.discard(key)
            except Exception as e:                               # noqa: BLE001
                errors.append(f"{key}: {e}")
        if errors:
            raise RuntimeError("释放按键失败: " + "；".join(errors))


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


def humanize_pm(base, ratio=None):
    """对称抖动：返回值 ∈ [base*(1-ratio), base*(1+ratio)]。

    与 jitter_seconds 的区别：这是“可上可下”的拟人化抖动，用于巡逻折返停顿、
    施法前摇等不影响安全下限的时序；攻击/跳跃这种有硬性下限的冷却仍用
    jitter_seconds（只往上加），避免越打越快。
    """
    base = max(0.0, float(base))
    if ratio is None:
        ratio = cfg.HUMANIZE_PM_RATIO
    ratio = min(max(float(ratio), 0.0), 1.0)
    if not cfg.HUMANIZE_ENABLED or ratio <= 0.0 or base <= 0.0:
        return base
    return random.uniform(base * (1.0 - ratio), base * (1.0 + ratio))


class GameController:
    """游戏控制器。

    默认后端由 keyboard_backend.create_backend() 决定：Interception 驱动注入优先，
    不可用时自动回退 SendInput（原因留在 backend_reason，不做静默降级）。
    dry_run=True 时整条链路不发真实按键（截图/推理/决策照跑）。
    driver 仅用于自检/扩展注入自定义 KeyDriver，会被适配成同一套后端接口。
    """

    def __init__(self, driver=None, dry_run=False):
        self.clock = time.time        # 可替换成假时钟，方便离线自检
        if driver is not None:
            self.keyboard = _DriverBackend(driver)
        elif dry_run:
            self.keyboard = _DriverBackend(NullDriver())
        else:
            self.keyboard = create_backend()
        self.last_attack_time = 0.0
        self.last_jump_time = 0.0
        self.last_heal_time = 0.0
        self.last_mp_time = 0.0
        self.last_down_jump_time = 0.0
        self.held_dir = None          # 'left' / 'right' / None
        self.last_hp_percent = 1.0
        self.last_mp_percent = 1.0
        self.backend = self.keyboard.name
        self.backend_reason = getattr(self.keyboard, "reason", "")
        self._last_key_error = ""
        self._last_action = "等待中"
        # 按键单出口：所有 down/up 都经仲裁器编号、定序、成对下发
        self._force_release = False
        self._tap_hold = None
        self.arbiter = InputArbiter(lambda: self.keyboard,
                                    clock=lambda: self._now())
        self.arbiter.on_tap = self._on_tap_emitted
        # 非阻塞按键：key -> 该松开的时刻；由 tick() 统一收尾
        self._pending_up = {}
        # 短按事件上报钩子：None=不上报（默认，零事件、按键时序完全不变）。
        # 只多一次松键后的回调，不介入 release_all / 异常抬键链路。
        self.tap_hook = None
        self._pending_taps = {}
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

    def _on_tap_emitted(self, key, deadline):
        """短按真正下发时按“下发时刻 + 保持时长”重排抬键时刻。

        批量模式下 down 可能被延后（前面有短按对未收尾），按提交时刻算会让
        保持时长被吃掉甚至出现“先抬后按”，所以截止时间以真正下发为准。
        """
        self._pending_up[key] = deadline
        if key in self._pending_taps:
            return
        hint = self._tap_hold
        hold = hint[1] if (hint is not None and hint[0] == key) else 0.0
        # 延后下发的短按也要上报：t0 取下发时刻，t1 取截止时刻
        self._note_tap(key, deadline - hold, deadline)

    def _key_down(self, key):
        """返回是否真的发出；失败只记日志，不把主循环打崩。"""
        hint = self._tap_hold
        hold = hint[1] if (hint is not None and hint[0] == key) else None
        try:
            self.arbiter.key_down(key, hold=hold)
            return True
        except Exception as e:                                   # noqa: BLE001
            self._report_key_error("keyDown", key, e)
            return False

    def _key_up(self, key):
        try:
            # release_all 期间走 force：未按下也补发 UP，保持既有兜底语义
            self.arbiter.key_up(key, force=self._force_release)
            return True
        except Exception as e:                                   # noqa: BLE001
            self._report_key_error("keyUp", key, e)
            return False

    def _press(self, key):
        """按一下：立即按下，tick() 到点松开（保持时间带抖动）。

        不再调用阻塞的按键库 press / sleep，主循环不会因为按键而停顿。
        """
        hold = hold_seconds()
        self._pending_up.pop(key, None)
        was_pressed = key in self.arbiter.pressed
        self._tap_hold = (key, hold)
        try:
            self._key_down(key)
        finally:
            self._tap_hold = None
        # 批量模式下这一条可能被延后（前面有短按对未收尾）：延后期间不能先算
        # 截止时间，否则 tick 会先把它取消掉。真正下发时由 on_tap 回调补上。
        if (not self.arbiter.batch_open
                or (key in self.arbiter.pressed and not was_pressed)):
            now = self._now()
            self._pending_up[key] = now + hold
            self._note_tap(key, now, now + hold)

    def tick(self, now=None):
        """主循环每帧调用：松开所有到点的按键。"""
        now = self._now() if now is None else float(now)
        # 短按对兜底收尾（up 丢了也不会让其他键被永久延后）
        self.arbiter.release_due(now)
        for key, deadline in list(self._pending_up.items()):
            if now >= deadline:
                self._pending_up.pop(key, None)
                self._key_up(key)
                self._emit_tap(key, now)

    @staticmethod
    def _tap_direction(key):
        """方向键 → 'left'/'right'；其它键返回空串（攻击/跳跃不是冲量）。"""
        if key == KEY_LEFT:
            return "left"
        if key == KEY_RIGHT:
            return "right"
        return ""

    def _note_tap(self, key, t0, t1):
        """登记一次待上报的方向短按；没挂钩子就直接返回（关闭态零事件、零开销）。"""
        direction = self._tap_direction(key)
        if self.tap_hook is None or not direction:
            return
        self._pending_taps[key] = {"kind": "tap", "direction": direction,
                                   "t0": float(t0), "t1": float(t1)}

    def _emit_tap(self, key, t1):
        """松键后上报 tap；t1 用真实松键时刻，钩子异常绝不影响按键链路。"""
        event = self._pending_taps.pop(key, None)
        if event is None or self.tap_hook is None:
            return
        event["t1"] = float(t1)
        try:
            self.tap_hook(dict(event))
        except Exception:                                        # noqa: BLE001
            # 上报只是姿态估计的弱先验，不能因为它失败而打断松键/主循环。
            pass

    # ── 帧边界（主循环用）──────────────────────────────────────────
    def begin_input_frame(self, frame_id=None):
        """开帧：本帧各子系统的按键指令先入队，不再谁先调谁先发。"""
        self.arbiter.begin_frame(frame_id)

    def flush_input(self):
        """下发本帧排队的按键（方向键 → 跳跃/技能 → 其他）。"""
        self.arbiter.flush()

    def end_input_frame(self):
        """收帧：保底再下发一次，并关闭本帧批次。"""
        self.arbiter.end_frame()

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
        """退出/异常时兜底抬键：不再依赖 held_dir，直接补发抬键并返回是否成功。

        即使内部状态已经错乱（例如上一步 keyUp 抛异常），只要驱动可用，
        这里都会对左右/下/待松键再抬一次，确保角色不会一直跑；最后再让后端
        按“自己记录过的按下集合”补抬一次（Interception 的 _pressed 集合）。
        """
        ok = True
        # 兜底抬键期间允许“未按下也发 UP”（force），语义与旧的补发抬键一致
        self._force_release = True
        try:
            for key in list(self._pending_up):
                self._pending_up.pop(key, None)
                if self._key_up(key) is False:
                    ok = False
            if self._downjump is not None:
                self._downjump = None
                if self._key_up(cfg.KEY_DOWN) is False:
                    ok = False
            for key in (KEY_LEFT, KEY_RIGHT):
                if self._key_up(key) is False:
                    ok = False
            self.held_dir = None
            try:
                self.keyboard.release_all()
            except Exception as e:                               # noqa: BLE001
                # 这里不能吞：方向键卡住会让角色一直跑，必须让人看到
                ok = False
                logger.critical("⌨️ 释放全部按键失败（%s）: %s", self.backend, e)
        finally:
            self._force_release = False
            # 后端已按自己的按下集合补抬过；仲裁器的集合必须清空，异常路径也一样
            self.arbiter.forget_all()
            logger.debug("⌨️ release_all 完成：seq=%d，按下集合已清空",
                         self.arbiter.seq)
        if ok:
            self._last_action = "已停止（按键已释放）"
        else:
            self._last_action = "已停止，但按键释放失败（见日志）"
        return ok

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

    def press_key(self, key):
        """按一下任意键（换线/回城序列用），保持时间仍走 tick() 收尾。"""
        if not key:
            return
        self._press(key)

    def try_attack(self, monster_count=0, now=None):
        """冷却就绪时发一次攻击；周边怪数够就用群攻键。返回是否真的按下。"""
        now = self._now() if now is None else float(now)
        if now < self._attack_ready_at:
            return False
        group = int(monster_count) >= int(cfg.GROUP_ATTACK_MONSTER_COUNT)
        key = cfg.KEY_ATTACK_GROUP if group else KEY_ATTACK
        self._press(key)
        self.last_attack_time = now
        # 攻击间隔拟人化：对称抖动，但 ATTACK_DELAY 是不可跌破的安全下限
        delay = humanize_pm(ATTACK_DELAY, cfg.ATTACK_INTERVAL_JITTER_RATIO)
        self._attack_ready_at = now + max(float(ATTACK_DELAY), delay)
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
    def update_combat(self, player, target, dist=None, monster_count=0,
                      bounds=None):
        """每帧调用：返回本次动作文本（move/attack/jump/idle）。

        bounds=(left, right) 是平台安全 x 区间（第五阶段防掉台）：朝外走时
        直接刹车（松方向键），但不停攻击——避免追怪一路追下平台。
        """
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

        # 1.5) 平台边界刹车：只拦“继续朝外走”，不拦攻击
        if bounds is not None and self.held_dir is not None:
            left, right = float(bounds[0]), float(bounds[1])
            if (self.held_dir == "right" and px >= right) \
                    or (self.held_dir == "left" and px <= left):
                self.set_direction(None)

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
        # 按住“下”的时长做拟人化抖动，但只允许变短（不拖长组合键总时长），
        # 这样下跳总时长仍是安全上限，不会因为抖动摇到超时保护。
        hold = humanize_pm(cfg.DOWN_JUMP_HOLD_SEC,
                           cfg.DOWN_JUMP_HOLD_JITTER_RATIO)
        hold = min(float(cfg.DOWN_JUMP_HOLD_SEC), max(0.02, hold))
        self._downjump = {"t0": now, "jumped_at": None, "hold": hold}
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
            self._downjump = None
            self._key_up(cfg.KEY_DOWN)
            self._downjump_ready_at = now + float(cfg.DOWN_JUMP_BACKOFF)
            _log("⚠️ 安全下跳超时，已松开下键并退避")
            return "timeout"

        if state["jumped_at"] is None:
            hold = float(state.get("hold", cfg.DOWN_JUMP_HOLD_SEC))
            if elapsed >= hold:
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

    def reset_transients(self, now=None):
        """清空攻击/跳跃/下跳的瞬态计时并抬键。

        外部接管结束或异常恢复时调用：不让“上次攻击还差 0.1s”“下跳序列还在
        半路”这种旧节拍带进下一次挂机。
        """
        now = self._now() if now is None else float(now)
        self.release_all()
        self.held_dir = None
        self.last_attack_time = 0.0
        self._attack_ready_at = now
        self.last_jump_time = 0.0
        self._jump_ready_at = now
        self._downjump = None
        self._downjump_ready_at = now
        self._last_action = "接管结束"

    # ── 补药 ────────────────────────────────────────────────────────
    def heal(self):
        self._press(KEY_HEAL)
        _log(f"💊 补血中 (HP: {self.last_hp_percent * 100:.1f}%)")

    def mp_recovery(self):
        self._press(KEY_MP)
        _log(f"💊 补蓝中 (MP: {self.last_mp_percent * 100:.1f}%)")

    def auto_heal(self, hp_percent, mp_percent, last_heal_time=None,
                  bars_valid=None):
        """自动补血/补蓝，返回新的上次补药时间。

        bars_valid:
          None  → 旧行为：读数 <= POTION_MIN_VALID 视为 UI 无效，不补；
          True  → 读数可信：只要不是 0 就按阈值补（修“真实危血被 POTION_MIN_VALID 挡住”）；
          False → 读数不可信（异常监控已判定无效）：完全不按，避免狂点。
        """
        now = self._now()
        self.last_hp_percent = float(hp_percent)
        self.last_mp_percent = float(mp_percent)
        if last_heal_time is None:
            last_heal_time = self.last_heal_time
        if (now - last_heal_time) < HEAL_COOLDOWN:
            return last_heal_time
        if bars_valid is None:
            hp_readable = hp_percent > float(POTION_MIN_VALID)
            mp_readable = mp_percent > float(POTION_MIN_VALID)
        elif bars_valid:
            # 0 往往是血条区域没对准/已死亡；>0 的极低读数才是真的危血
            hp_readable = hp_percent > 0.0
            mp_readable = mp_percent > 0.0
        else:
            hp_readable = mp_readable = False
        healed = False
        if hp_readable and hp_percent < HP_THRESHOLD:
            self.heal()
            healed = True
        if mp_readable and mp_percent < MP_THRESHOLD:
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
