"""
战斗/巡逻状态机（挂机核心第一阶段，不接小地图/拓扑）。

职责边界：
  · 只做“看检测结果 → 决定按键”的决策，不截图、不推理、不阻塞睡眠；
  · 玩家由 main 的 _update_player/select_player 负责，这里只消费 monsters/ladders；
  · 所有按键都走 GameController，冷却/抖动/保持时长也由控制器统一实现；
  · 所有时限都吃外部传入的 now（默认 time.time），方便离线自检用假时钟测边界。

本模块解决的问题：
  · 视野内长时间无怪时左右巡逻，并按概率尝试爬梯换层（Ladder 由 detector 单独暴露）；
  · 同一只怪打太久 / 想走却走不动 → 临时拉黑该坐标 + 跳跃脱困，黑名单到期自动恢复；
  · ALLOW_BELOW_LAYER_TARGET=True 时，对下方目标走“按住下 + 点跳”的安全下跳时序；
  · Buff 按各自冷却补放、拾取只在无目标或攻击间隙触发、群攻阈值按周边半径统计。
"""

from __future__ import annotations

import math
import random
import time
from dataclasses import dataclass

from . import config as cfg
from .utils import select_nearest_monster


def _center(obj):
    if obj is None:
        return None
    if hasattr(obj, "center"):
        return obj.center
    try:
        return (float(obj[0]), float(obj[1]))
    except Exception:                                            # noqa: BLE001
        return None


def _feet(obj):
    if obj is None:
        return None
    if hasattr(obj, "bottom_center"):
        return obj.bottom_center
    return _center(obj)


def _dist(a, b):
    if a is None or b is None:
        return float("inf")
    return math.hypot(a[0] - b[0], a[1] - b[1])


@dataclass
class BlackEntry:
    """黑名单条目：记住被拉黑时的坐标，到期自动失效。"""
    x: float
    y: float
    expire_at: float
    name: str = ""


class TargetBlacklist:
    """临时目标黑名单（带过期时间，绝不永久拉黑）。"""

    def __init__(self, ttl=None, radius=None):
        self.ttl = float(cfg.TARGET_BLACKLIST_SEC if ttl is None else ttl)
        self.radius = float(cfg.TARGET_BLACKLIST_RADIUS
                            if radius is None else radius)
        self.entries = []

    def purge(self, now):
        self.entries = [e for e in self.entries if e.expire_at > now]
        return len(self.entries)

    def add(self, target, now):
        """按检测框中心拉黑；同一位置重复拉黑只保留最晚到期的那条。"""
        c = _center(target)
        if c is None:
            return None
        self.purge(now)
        for e in self.entries:
            if _dist((e.x, e.y), c) <= self.radius:
                e.expire_at = max(e.expire_at, now + self.ttl)
                return e
        entry = BlackEntry(c[0], c[1], now + self.ttl,
                           str(getattr(target, "name", "")))
        self.entries.append(entry)
        return entry

    def blocked(self, target, now):
        """目标是否落在某个未过期黑名单条目附近。"""
        self.purge(now)
        c = _center(target)
        if c is None:
            return False
        return any(_dist((e.x, e.y), c) <= self.radius for e in self.entries)

    def __len__(self):
        return len(self.entries)


class BuffScheduler:
    """Buff 冷却表：每个键独立冷却，同一 Buff 在冷却内不会被重复按。"""

    def __init__(self, specs=None):
        specs = cfg.BUFF_SKILLS if specs is None else specs
        self.specs = []
        seen = set()
        for item in specs or ():
            try:
                key = str(item.get("key") or "").strip()
                cooldown = max(0.0, float(item.get("cooldown", 0.0)))
            except Exception:                                    # noqa: BLE001
                continue
            if not key or key in seen:
                continue          # 重复键只保留第一条，避免同一 Buff 连按两次
            seen.add(key)
            self.specs.append((key, cooldown))
        self._last = {}

    def due(self, now):
        return [key for key, cooldown in self.specs
                if (now - self._last.get(key, float("-inf"))) >= cooldown]

    def mark(self, key, now):
        self._last[key] = float(now)

    def remaining(self, key, now):
        for k, cooldown in self.specs:
            if k == key:
                last = self._last.get(k)
                if last is None:
                    return 0.0
                return max(0.0, cooldown - (now - last))
        return 0.0


class CombatFSM:
    """战斗/巡逻闭环。update() 每帧调用一次，返回给 UI 显示的动作文本。"""

    def __init__(self, controller, clock=None, rng=None):
        self.controller = controller
        self.clock = clock or time.time
        if clock is not None:
            # 状态机与控制器必须用同一个时钟，否则冷却判断会错位
            controller.clock = clock
        self.rng = rng or random.Random()
        self.blacklist = TargetBlacklist()
        self.buffs = BuffScheduler()

        self.state = "idle"           # idle/patrol/combat/escape/downjump/no_player
        self.target = None
        self.target_dist = None
        self.nearby_count = 0
        self.last_action = "等待中"

        self._idle_since = None       # 视野内开始无怪的时刻
        self._patrol_dir = None
        self._patrol_until = 0.0
        self._ladder_target = None
        self._ladder_until = 0.0
        self._ladder_retry_at = 0.0

        self._lock_target = None      # 当前锁定目标的坐标参照
        self._lock_since = 0.0
        self._stuck_pos = None
        self._stuck_since = 0.0

        self._last_pickup = float("-inf")

    # ── 对外主入口 ──────────────────────────────────────────────────
    def update(self, player, monsters, ladders=(), now=None, frame_width=0):
        now = self.clock() if now is None else float(now)
        monsters = list(monsters or ())
        ladders = list(ladders or ())
        self.blacklist.purge(now)
        self.nearby_count = self._count_nearby(player, monsters)

        # 下跳时序不依赖是否还有目标：只要还在进行就先按时间推进，
        # 否则目标一消失，“下”键就会一直按着不放。
        if self.controller.down_jump_active():
            self.controller.update_down_jump(now)

        buff_text = self._cast_due_buffs(now)

        if player is None:
            self.controller.set_direction(None)
            self._reset_lock()
            self._reset_patrol()
            self._idle_since = None
            self.state = "no_player"
            self.target = None
            self.target_dist = None
            return self._say("未检测到玩家（已释放方向键）")

        target, dist = self._select_target(player, monsters, now)
        self.target = target
        self.target_dist = dist

        if target is None:
            self._reset_lock()
            if self.controller.down_jump_active():
                # 下跳还没收尾：站着等时序走完，别边走边下跳
                self.controller.set_direction(None)
                self.state = "downjump"
                return self._say("安全下跳收尾中（无目标）")
            action = self._patrol(now, player, ladders, frame_width)
            attacked = False
        else:
            self._idle_since = None
            self._patrol_dir = None
            self._ladder_target = None
            prev_attack = self.controller.last_attack_time
            action = self._combat(now, player, target, dist)
            attacked = self.controller.last_attack_time != prev_attack

        action = self._maybe_pickup(now, target, attacked, action)
        if buff_text:
            action = f"{action} | {buff_text}"
        return self._say(action)

    # ── 目标选择 ────────────────────────────────────────────────────
    def _select_target(self, player, monsters, now):
        pool = [m for m in monsters if not self.blacklist.blocked(m, now)]
        target, dist = select_nearest_monster(pool, player, self.target)
        if target is None and cfg.ALLOW_BELOW_LAYER_TARGET:
            target, dist = self._pick_below(player, pool)
        return target, dist

    def _pick_below(self, player, monsters):
        """ALLOW_BELOW_LAYER_TARGET=True 时补选“下方的怪”。

        utils.target_score 在导入时就绑定了常量，这里单独挑，避免为改配置
        去重写已经稳定的目标选择逻辑。
        """
        pf = _feet(player)
        if pf is None:
            return None, None
        best, best_score = None, float("inf")
        for m in monsters:
            mf = _feet(m)
            if mf is None:
                continue
            dy = mf[1] - pf[1]
            if dy <= float(cfg.SAME_PLATFORM_THRESHOLD):
                continue
            if dy > float(cfg.TARGET_MAX_VERTICAL):
                continue
            score = abs(mf[0] - pf[0]) + dy * 1.5
            if score < best_score:
                best, best_score = m, score
        if best is None:
            return None, None
        return best, _dist(_center(player), _center(best))

    def _count_nearby(self, player, monsters):
        """群攻阈值用：只数玩家周边半径内的怪，不用全屏怪数。"""
        pc = _center(player)
        if pc is None:
            return 0
        radius = float(cfg.GROUP_ATTACK_RADIUS)
        return sum(1 for m in monsters
                   if _dist(pc, _center(m)) <= radius)

    # ── 战斗 / 卡死脱困 ─────────────────────────────────────────────
    def _combat(self, now, player, target, dist):
        controller = self.controller
        if self._lock_expired(now, player, target, dist):
            entry = self.blacklist.add(target, now)
            controller.set_direction(None)
            jumped = controller.try_jump(now)
            self._reset_lock()
            # 拉黑后别原地发呆：立刻进入无怪巡逻计时
            self._idle_since = now
            self.state = "escape"
            blocked = f"{entry.name}" if entry is not None else "目标"
            return (f"拉黑 {blocked} 并跳跃脱困"
                    f"{'' if jumped else '（跳跃冷却中）'}")

        dy = _feet(target)[1] - _feet(player)[1]
        if (dy > float(cfg.SAME_PLATFORM_THRESHOLD)
                and dy <= float(cfg.TARGET_MAX_VERTICAL)):
            if cfg.ALLOW_BELOW_LAYER_TARGET:
                return self._below_layer_step(now)

        self.state = "combat"
        return controller.update_combat(
            player, target, dist, monster_count=self.nearby_count)

    def _below_layer_step(self, now):
        controller = self.controller
        if controller.down_jump_active():
            controller.set_direction(None)
            self.state = "downjump"
            return "安全下跳中"
        if controller.start_down_jump(now):
            self.state = "downjump"
            return "安全下跳：按住下 + 点跳"
        # 冷却/退避中：站着等，绝不连发第二次
        controller.set_direction(None)
        self.state = "downjump_wait"
        return "下跳冷却/退避中，等待"

    def _lock_expired(self, now, player, target, dist):
        """同一目标锁定过久，或想走却走不动 → 需要拉黑脱困。"""
        tc = _center(target)
        lc = _center(self._lock_target)
        if lc is None or _dist(tc, lc) > float(cfg.TARGET_BLACKLIST_RADIUS):
            self._lock_target = target
            self._lock_since = now
        locked = (now - self._lock_since) >= float(cfg.TARGET_LOCK_TIMEOUT)
        stuck = self._update_stuck(now, player, dist)
        return locked or stuck

    def _update_stuck(self, now, player, dist):
        """只有“想移动（目标在停止半径外）但位移很小”才算卡死。"""
        if dist is None or dist <= float(cfg.ATTACK_STOP_RADIUS):
            self._stuck_pos = None
            return False
        pc = _center(player)
        if pc is None:
            self._stuck_pos = None
            return False
        if self._stuck_pos is None or _dist(pc, self._stuck_pos) > float(
                cfg.TARGET_STUCK_MOVE_PX):
            self._stuck_pos = pc
            self._stuck_since = now
            return False
        return (now - self._stuck_since) >= float(cfg.TARGET_STUCK_TIMEOUT)

    def _reset_lock(self):
        self._lock_target = None
        self._lock_since = 0.0
        self._stuck_pos = None
        self._stuck_since = 0.0

    # ── 无怪巡逻 ────────────────────────────────────────────────────
    def _patrol(self, now, player, ladders, frame_width):
        controller = self.controller
        if self._idle_since is None:
            self._idle_since = now
        idle = now - self._idle_since
        if idle < float(cfg.IDLE_PATROL_SEC):
            controller.set_direction(None)
            self.state = "idle"
            return f"待机（视野无怪 {idle:.1f}s）"

        ladder_action = self._ladder_step(now, player, ladders)
        if ladder_action:
            return ladder_action

        if self._patrol_dir is None or now >= self._patrol_until:
            self._patrol_dir = self.rng.choice(("left", "right"))
            lo, hi = cfg.PATROL_SWITCH_SEC
            self._patrol_until = now + self.rng.uniform(float(lo), float(hi))

        # 贴边就折返，避免一直往墙里走
        margin = float(cfg.PATROL_EDGE_MARGIN)
        px = _center(player)[0]
        if frame_width and px <= margin:
            self._patrol_dir = "right"
        elif frame_width and px >= float(frame_width) - margin:
            self._patrol_dir = "left"

        controller.set_direction(self._patrol_dir)
        self.state = "patrol"
        return f"巡逻（无怪 {idle:.1f}s，向{self._patrol_dir}）"

    def _ladder_step(self, now, player, ladders):
        """无怪巡逻时按概率尝试爬梯换层；同一时间只追一个梯子。"""
        controller = self.controller

        # 正在接近某把梯子：继续走，超时才放弃（梯子短暂漏检也仍按记忆位置走）
        if self._ladder_target is not None:
            if now > self._ladder_until:
                self._ladder_target = None
                return ""

        if self._ladder_target is None:
            if not ladders or now < self._ladder_retry_at:
                return ""
            if self.rng.random() > float(cfg.LADDER_TRY_PROB):
                return ""
            px, py = _center(player)
            self._ladder_target = min(
                ladders, key=lambda l: _dist(_center(l), (px, py)))
            self._ladder_until = now + float(cfg.LADDER_APPROACH_TIMEOUT)

        lc = _center(self._ladder_target)
        px = _center(player)[0]
        if abs(lc[0] - px) <= float(cfg.LADDER_APPROACH_TOLERANCE):
            self._ladder_retry_at = now + float(cfg.LADDER_COOLDOWN)
            self._ladder_target = None
            controller.press_ladder()
            return "抓梯尝试换层"
        self._patrol_dir = "right" if lc[0] > px else "left"
        self._patrol_until = now + float(cfg.PATROL_SWITCH_SEC[0])
        controller.set_direction(self._patrol_dir)
        return f"走向梯子（{abs(lc[0] - px):.0f}px）"

    def _reset_patrol(self):
        self._patrol_dir = None
        self._patrol_until = 0.0
        self._ladder_target = None
        self._ladder_until = 0.0

    # ── Buff / 拾取 ─────────────────────────────────────────────────
    def _cast_due_buffs(self, now):
        if self.controller.down_jump_active():
            return ""
        # 每帧最多补一个 Buff：两个技能同一帧按下容易互相顶掉
        due = self.buffs.due(now)
        if not due:
            return ""
        key = due[0]
        self.controller.press_buff(key)
        self.buffs.mark(key, now)
        return f"Buff {key}"

    def _maybe_pickup(self, now, target, attacked, action):
        """拾取只在无目标或攻击间隙触发，且不打断刚发出的攻击。"""
        if attacked or self.controller.down_jump_active():
            return action
        if (now - self._last_pickup) < float(cfg.PICKUP_INTERVAL):
            return action
        if target is not None and self.controller.attack_ready_in(now) < float(
                cfg.PICKUP_ATTACK_GAP):
            return action
        self.controller.press_pickup()
        self._last_pickup = now
        return f"{action} | 拾取"

    # ── 小工具 ──────────────────────────────────────────────────────
    def _say(self, action):
        self.last_action = action
        return action
