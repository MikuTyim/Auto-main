"""
战斗/巡逻状态机（挂机核心第一阶段，不接小地图/拓扑）。

职责边界：
  · 只做“看检测结果 → 决定按键”的决策，不截图、不推理、不阻塞睡眠；
  · 玩家由 main 的 _update_player/select_player 负责，这里只消费 monsters（ladders 形参仅为兼容 main 透传，第二步起不参与决策）；
  · 所有按键都走 GameController，冷却/抖动/保持时长也由控制器统一实现；
  · 所有时限都吃外部传入的 now（默认 time.time），方便离线自检用假时钟测边界。

本模块解决的问题：
  · 视野内长时间无怪时左右巡逻；换层入口只走拓扑 ladder 边的 x 坐标 + 抓梯键，
    frame.ladders（YOLO 梯子框）只用于可视化，不再参与决策；
  · 同一只怪打太久 / 想走却走不动 → 临时拉黑该坐标 + 跳跃脱困，黑名单到期自动恢复；
  · ALLOW_BELOW_LAYER_TARGET=True 时，对下方目标走“按住下 + 点跳”的安全下跳时序；
  · Buff 按各自冷却补放、拾取只在无目标或攻击间隙触发、群攻阈值按周边半径统计。
"""

from __future__ import annotations

import logging
import math
import os
import random
import time
from dataclasses import dataclass

from . import config as cfg
from . import nav_trace
from .controller import humanize_pm
from .dash import DashSkill
from .map_topology import NavStateFile, load_topology, normalize_route
from .monster_state import count_platform_alive, platform_band
from .motion_control import MotionControl
from .step_executor import StepExecutor
from .stuck_watchdog import StuckWatchdog
from .utils import select_nearest_monster

logger = logging.getLogger("auto-maple.fsm")

# 控制台命令白名单：stop 不在这里——停机必须走 security 停机链路（main），
# 控制台接口只负责“暂停/恢复/切图/禁用边/清惩罚/航点”，绝不新造退出路径。
COMMAND_NAMES = ("pause", "resume", "switch_map", "set_disabled",
                 "clear_penalties", "set_route")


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

    def add(self, target, now, ttl=None):
        """按检测框中心拉黑；同一位置重复拉黑只保留最晚到期的那条。"""
        c = _center(target)
        if c is None:
            return None
        life = self.ttl if ttl is None else float(ttl)
        self.purge(now)
        for e in self.entries:
            if _dist((e.x, e.y), c) <= self.radius:
                e.expire_at = max(e.expire_at, now + life)
                return e
        entry = BlackEntry(c[0], c[1], now + life,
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

    def __init__(self, controller, clock=None, rng=None, pose=None,
                 resolver=None):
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
        self._dmg_ref_ratio = None    # 打不动判定：锁定初期的血条比例
        self._dmg_ref_time = 0.0

        self._last_pickup = float("-inf")

        # 第三阶段：平台与换台
        self.platform_alive = 0
        # 路径缓存清空总次数；分类计数见 path_cache_breaks（正常规划/受阻/超时/卡死）
        self.path_cache_clears = 0
        self.path_cache_breaks = {"plan": 0, "blocked": 0, "timeout": 0,
                                  "stuck": 0}
        self._full_since = None       # 本平台满怪开始计时的时刻
        self._avoid_until = {}        # platform_id -> 避让到期时间
        self._switch_until = 0.0      # 本次换台动作的截止时间
        self._switch_from_feet_y = None
        self._switch_from_layer = None
        self._switch_from_layer_source = "screen"
        self._switch_cooldown_until = 0.0
        self._ladder_settle_until = float("-inf")
        self._steady_since = None
        self._prev_feet = None
        self.steady = False

        # 第四阶段：平台层基准（main 每帧喂入，优先小地图 my）
        self.layer_band = None
        self.layer_source = "screen"

        # 第五阶段：拓扑换台 / 防掉台 / 卡死自愈
        self.topology = load_topology()
        self.x_bounds = None          # 本平台安全 x 区间；None=不做边界保护
        self.watchdog = StuckWatchdog()
        # 第八阶段：位移赶路技（默认关闭；关闭时 _dash_hint 恒返回空串）
        self.dash = DashSkill(controller, clock=self.clock)
        self._path = []               # 当前换台路径（拓扑最短路的剩余步骤）
        self._path_goal = None
        self._step_until = 0.0        # 当前这一段路径的走位超时
        self._grabbed_step = False    # 这一段是否已经按过抓梯
        self._await_until = 0.0       # 跳跃/下跳后等待换层的截止
        self._blocked_goals = {}      # 受阻目标平台 -> 暂时避让到期
        self._replan_at = 0.0
        self._ladder_fail_count = 0   # 爬梯/换台累计失败次数（看门狗输入）
        # 阶段 B 接线：刷新点模型预测的 {拓扑 platform_id: 预计怪数}，由主循环
        # 每帧写入；为空时 choose_goal 走原 (层差, id) 排序，行为逐字段不变。
        self.spawn_predictions = {}
        # node_for 未命中的一次性告警已覆盖的 layer key（避免每帧刷屏）
        self._node_miss_warned = set()
        # 最近一次卡死脱困的现场（事件日志用；None=本次运行还没触发过）
        self.last_stuck = None
        self._landing_until = float("-inf")   # 换层落地缓冲截止
        self._patrol_pause_until = 0.0        # 巡逻折返停顿截止
        self._buff_plan = None                # Buff 前摇计划 (key, 到点时刻)
        self._pickup_plan = None              # 拾取前摇计划
        self._micro_until = 0.0       # 卡死脱困的反向微移截止
        # 安全暂停截止；用 -inf 而不是 0，假时钟从 0/负数起步时不会误判“暂停中”
        self._self_pause_until = float("-inf")

        # 第一步闭环：局部运动控制 + 非阻塞步骤执行器。
        # 默认（NAV_STEP_EXECUTOR_ENABLED=False）不参与决策，构造本身零按键。
        self._motion = MotionControl(controller, clock=self.clock)
        self._step_executor = StepExecutor(self._motion, clock=self.clock)
        self.last_receipt = None      # 最近一次步骤回执（成功/失败，事件日志用）
        self._failopen_warned = set()  # 出边全禁用 fail-open 告警去重（层+平台）
        # 轨迹录制（src/nav_trace）：没设 NAV_TRACE_PATH 时下面三个字段只占位，
        # 不会取值、不会写盘，主循环行为与输出完全不变。
        self._trace_step_key = None
        self._trace_climbing = False
        self._trace_last_band = None

        # 状态估计消费点：默认不注入（None），band() 仍走 LayerResolver。
        self.pose = pose              # PoseEstimator | None
        self._resolver = resolver     # LayerResolver | None（None 时按需创建）

        # ── 第二步：控制台只读快照 / 命令入口 ────────────────────────
        # 全部默认“不生效”：不暂停、不认识停机源、不设航点，主循环行为与
        # 接入控制台之前逐帧等价。控制台通过 snapshot_state()/apply_command()
        # 这两条路径读写本对象，不改 main/UI，也不新造退出路径。
        self._command_paused = False  # 控制台暂停（与 suspend 的冻结语义复用）
        self._estop_source = None     # 只读停机状态来源（security/main 注入）
        self._ticking = False         # update() 是否被主循环调用过（快照 running）
        self._pose = None             # 最近一帧玩家姿态（快照 pose；无玩家为 None）
        self._path_done = 0           # 当前路径已走完的段数（快照 path.index）
        # 巡逻航点：map 不在这里，切图时由 _sync_route_from_sidecar 重读
        self.route = {"enabled": False, "waypoints": [], "index": 0}
        # 可选注入：主循环/控制台持有的 TopologyManager；注入后 switch_map 复用
        # 它的索引与当前图，未注入时按 cfg.MAP_TOPOLOGY_DIR 临时扫描。
        self.topology_manager = None
        self._map_name = ""           # 最近一次显式切图的地图名（快照 map.id）
        self._sync_route_from_sidecar()

    # ── 对外主入口 ──────────────────────────────────────────────────
    def update(self, player, monsters, ladders=(), now=None, frame_width=0,
               allow_switch=True, layer_band=None, layer_source="screen",
               minimap_point=None, minimap_valid=False, stuck_enabled=True):
        now = self.clock() if now is None else float(now)
        self._ticking = True
        monsters = list(monsters or ())
        # ladders 仍按原签名接收（main 直接透传 frame.ladders），但第二步起不参与
        # 任何决策：换层只认拓扑 ladder 边的 x。模型没有梯子类时这里恒为空，
        # 属于正常状态，不能因此少走巡逻/换台分支。
        ladders = list(ladders or ())
        self.layer_band = None if layer_band is None else int(layer_band)
        self.layer_source = str(layer_source or "screen")
        self._trace_frame(now, player)
        self.blacklist.purge(now)
        self._prune_platform_avoid(now)
        self.nearby_count = self._count_nearby(player, monsters)

        # 下跳时序不依赖是否还有目标：只要还在进行就先按时间推进，
        # 否则目标一消失，“下”键就会一直按着不放。
        if self.controller.down_jump_active():
            self.controller.update_down_jump(now)

        # 卡死脱困的反向微移到点就松键（非阻塞，不 sleep）
        if self._micro_until and now >= self._micro_until:
            self._micro_until = 0.0
            if self.state == "stuck_escape":
                self.controller.set_direction(None)

        # 控制台暂停：复用 _self_pause_until 的“只抬键、不推进任何决策”语义。
        # 必须放在看门狗之前——暂停期间不判卡死、不进反向脱困，也不补 Buff/
        # 拾取，否则一个暂停指令会变成一串按键动作。
        if self._command_paused:
            self.controller.release_all()
            self.target = None
            self.target_dist = None
            self.state = "paused"
            return self._say("控制台暂停中（已抬键，等待 resume）")

        # 连续脱困失败后的安全暂停：只抬键，不推进任何战斗/巡逻
        if now < self._self_pause_until:
            self.controller.release_all()
            self.target = None
            self.target_dist = None
            self.state = "stuck_pause"
            return self._say(f"卡死自愈无效，安全暂停至 "
                             f"{self._self_pause_until - now:.0f}s 后")
        self._self_pause_until = float("-inf")

        if player is None:
            self.controller.set_direction(None)
            self._reset_lock()
            self._reset_patrol()
            self._idle_since = None
            self._full_since = None
            self.state = "no_player"
            self.target = None
            self.target_dist = None
            self._pose = None         # 快照里不能给控制台一个过期的坐标
            return self._say("未检测到玩家（已释放方向键）")

        # 平台统计与踩稳判定每帧都算：换台触发依赖它们
        self.platform_alive = count_platform_alive(monsters, player, frame_width)
        self.steady = self._update_steady(now, player)
        self._update_bounds(player)
        self._capture_pose(player)

        # 看门狗：小地图几乎无位移 / 爬梯连续失败 → 抬键 + 轻量脱困 + 重算路径。
        # 有目标且在停止半径内（或刚出过手）时，小地图黄点不动是“站桩输出”的
        # 正常现象，不能记成卡死——否则每 5.5s 就会反向微移一次、最后安全暂停。
        stuck = self.watchdog.update(
            now, minimap_point if minimap_valid else None,
            enabled=stuck_enabled, ladder_failures=self._ladder_fail_count,
            engaged=self._in_combat_window(now))
        if stuck["stuck"]:
            return self._on_stuck(now, stuck)

        # Buff 只在“没有在换台/爬梯”的正常路径上补，暂停/换台期间不抢键
        buff_text = ""

        # 换台进行中：只走巡逻/爬梯，不打怪（复用第一阶段动作，不新造导航）
        if self._switch_active(now, player):
            action = self._switch_step(now, player, ladders, frame_width)
            self.target = None
            self.target_dist = None
            return self._finish(now, action, None, False, buff_text)

        if self._should_start_switch(now, player, allow_switch):
            self._start_switch(now, player)
            action = self._switch_step(now, player, ladders, frame_width)
            self.target = None
            self.target_dist = None
            return self._finish(now, action, None, False, buff_text)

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
            if self._lock_expired(now, player, target, dist):
                # 同目标超时/卡死：拉黑 + 跳跃脱困（第二阶段行为）
                entry = self.blacklist.add(target, now)
                self.controller.set_direction(None)
                jumped = self.controller.try_jump(now)
                self._reset_lock()
                self._idle_since = now
                self.state = "escape"
                self.target = None
                self.target_dist = None
                blocked = entry.name if entry is not None else "目标"
                action = (f"拉黑 {blocked} 并跳跃脱困"
                          f"{'' if jumped else '（跳跃冷却中）'}")
                attacked = False
            else:
                self._track_damage(now, target)
                if self._no_damage_expired(now, target):
                    # 打不动：短暂拉黑，强制换目标；平台满怪则直接换台
                    entry = self.blacklist.add(
                        target, now,
                        ttl=float(cfg.TARGET_NO_DAMAGE_BLACKLIST_SEC))
                    self.controller.set_direction(None)
                    self._reset_lock()
                    self._idle_since = now
                    self.state = "no_damage"
                    self.target = None
                    self.target_dist = None
                    name = entry.name if entry is not None else "目标"
                    action = (f"拉黑 {name}"
                              f"（{float(cfg.TARGET_NO_DAMAGE_SEC):.1f}s 未掉血），换目标")
                    attacked = False
                else:
                    prev_attack = self.controller.last_attack_time
                    action = self._combat(now, player, target, dist)
                    attacked = self.controller.last_attack_time != prev_attack

        # 决策完成后再判 Buff：此时 _ladder_target/state 已更新，爬梯帧不会抢键
        buff_text = self._cast_due_buffs(now)
        return self._finish(now, action, target, attacked, buff_text)

    def _finish(self, now, action, target, attacked, buff_text):
        """统一处理拾取/Buff 文本/动作记录。"""
        action = self._maybe_pickup(now, target, attacked, action)
        if buff_text:
            action = f"{action} | {buff_text}"
        return self._say(action)

    def _in_combat_window(self, now):
        """当前是否在“站桩输出”：有目标且已进入停止半径，或刚出过手。

        只看上一帧的 target/target_dist 与控制器攻击时间戳，不额外保存状态：
        看门狗在选目标之前就要跑（不然目标消失的第一帧还会按旧目标豁免）。
        """
        if (self.target is not None and self.target_dist is not None
                and self.target_dist <= float(cfg.ATTACK_STOP_RADIUS)):
            return True
        last = getattr(self.controller, "last_attack_time", None)
        if last is None:
            return False
        try:
            return (float(now) - float(last)) <= float(
                cfg.STUCK_ENGAGED_ATTACK_SEC)
        except Exception:                                        # noqa: BLE001
            return False

    # ── 外部暂停（异常/路人保护）──────────────────────────────────────
    def suspend(self, now=None, reason="暂停", clear_direction=True):
        """立刻松方向并冻结战斗决策，不推进巡逻/拉黑计时。

        黑名单与 Buff 冷却按真实时间走，这里不清空；恢复后 FSM 从“无怪待机”
        重新计时，避免暂停结束瞬间就去巡逻。
        clear_direction=False 供“避让模式”用：暂停同时仍要按住一个方向走。
        """
        now = self.clock() if now is None else float(now)
        if self.controller.down_jump_active():
            self.controller.update_down_jump(now)
        if clear_direction:
            self.controller.set_direction(None)
        self._reset_lock()
        self._reset_patrol()
        self._idle_since = now
        self._full_since = None
        self._switch_until = 0.0
        self._switch_from_feet_y = None
        self._switch_from_layer = None
        self._landing_until = float("-inf")
        self._buff_plan = None
        self._pickup_plan = None
        self.state = "paused"
        self.target = None
        self.target_dist = None
        self.dash.reset()             # 不让上次没补完的二段跳在恢复瞬间发出来
        return self._say(reason)

    def resume(self, now=None, reason="恢复挂机"):
        """suspend() 的逆操作：清瞬态计时后从“无怪待机”重新开始。

        清理项与 exit_override 完全同口径（看门狗/路径/锁定/前摇/脱困），
        但状态落回 idle 而不是 override——控制台恢复不是外部接管，不能把
        接管态写进 state，否则 HUD 与后续判断都会以为还在人工接管。
        """
        now = self.clock() if now is None else float(now)
        self._clear_path_cache("恢复挂机")
        self._reset_lock()
        self._reset_patrol()
        self._full_since = None
        self._landing_until = float("-inf")
        self._buff_plan = None
        self._pickup_plan = None
        self._micro_until = 0.0
        self._self_pause_until = float("-inf")
        self._ladder_fail_count = 0
        self._ladder_settle_until = float("-inf")
        self.watchdog.reset()
        self.controller.reset_transients(now)
        self._idle_since = now
        self.state = "idle"
        self.target = None
        self.target_dist = None
        return self._say(reason)

    # ── 外部高优接管（第六阶段）──────────────────────────────────────
    def enter_override(self, now=None, reason="外部高优接管"):
        """进入接管：立刻抬键、清路径、冻结所有挂机决策。

        外部（测谎/人工）接管期间主循环根本不会再调用 update()，所以这里只做
        “把状态清干净 + 抬键”，不给后续帧留下任何旧目标/旧路径。
        """
        now = self.clock() if now is None else float(now)
        self.controller.release_all()
        self.controller.set_direction(None)
        self._clear_path_cache("外部高优接管")
        self._reset_lock()
        self._reset_patrol()
        self._full_since = None
        self._switch_until = 0.0
        self._switch_from_feet_y = None
        self._switch_from_layer = None
        self._landing_until = float("-inf")
        self._buff_plan = None
        self._pickup_plan = None
        self._micro_until = 0.0
        self._idle_since = now
        self.watchdog.reset()
        self.dash.reset()             # 接管期间不许残留位移技节拍
        self.state = "override"
        self.target = None
        self.target_dist = None
        return self._say(reason)

    def exit_override(self, now=None):
        """退出接管：清瞬态计时 + 重置看门狗，然后从巡逻重新开始。"""
        now = self.clock() if now is None else float(now)
        self._clear_path_cache("接管结束")
        self._reset_lock()
        self._reset_patrol()
        self._full_since = None
        self._landing_until = float("-inf")
        self._buff_plan = None
        self._pickup_plan = None
        self._micro_until = 0.0
        self._self_pause_until = float("-inf")
        self._ladder_fail_count = 0
        self._ladder_settle_until = float("-inf")
        self.watchdog.reset()
        self.controller.reset_transients(now)
        self._idle_since = now
        self.state = "idle"
        self.target = None
        self.target_dist = None
        return self._say("接管结束，恢复挂机")

    def reset_after_map_change(self, now=None, topology=None, resolver=None):
        """换线/回城/换图后的统一重置：重载拓扑、清路径与瞬态计时。

        地图变了以后旧拓扑的 y_band/x 全都不再成立，必须清掉路径缓存并让
        巡逻从“无怪待机”重新计时；看门狗与卡画面基准也一起复位。
        resolver 传 LayerResolver 时同步 reset()（明瞳接口）：换图后旧的小地图
        检测态/层 key 全部作废，否则前 0.25s 会拿上一张图的层去选拓扑节点。
        """
        now = self.clock() if now is None else float(now)
        if topology is not None:
            self.topology = topology
        if resolver is not None:
            self._resolver = resolver
            try:
                resolver.reset()
            except Exception as e:                               # noqa: BLE001
                logger.warning("换图重置 LayerResolver 失败（继续复位 FSM）: %s", e)
        if getattr(self, "pose", None) is not None:
            try:
                self.pose.reset("换图/换线")
            except Exception as e:                               # noqa: BLE001
                logger.warning("换图重置 PoseEstimator 失败（继续复位 FSM）: %s", e)
        # 旧图的失败惩罚套到新图只会把好路让开：换图/换线必须清空（内存态）。
        try:
            self.topology.clear_edge_penalties()
        except Exception as e:                                   # noqa: BLE001
            logger.warning("换图清空失败惩罚失败（继续）: %s", e)
        self._clear_path_cache("换图后重载拓扑", kind="plan")
        self._reset_lock()
        self._reset_patrol()
        self._full_since = None
        self._switch_until = 0.0
        self._switch_from_feet_y = None
        self._switch_from_layer = None
        # 换台冷却/重规划时刻也必须清零：新图的平台 id/层 key 与旧图无关，
        # 留着上一张图的冷却会让新图第一个平台被无端挡 20s 不换台。
        self._switch_cooldown_until = 0.0
        self._replan_at = 0.0
        self._buff_plan = None
        self._pickup_plan = None
        self._micro_until = 0.0
        self._ladder_fail_count = 0
        self._ladder_settle_until = float("-inf")
        # 换图后平台 y_band/x 全变了，旧的平台避让与受阻目标缓存必须一起清掉，
        # 否则新图的平台会被上一张图的避让冷却无端挡住（自动切图后尤其明显）。
        self._avoid_until = {}
        self._blocked_goals = {}
        self._node_miss_warned = set()
        self._failopen_warned = set()
        self.watchdog.reset()
        self.controller.reset_transients(now)
        self._landing_until = now + humanize_pm(
            cfg.LADDER_LANDING_BUFFER_SEC)
        self.dash.reset()             # 换图后重新起算“连续使用”
        self._idle_since = now
        self.state = "idle"
        self.target = None
        self.target_dist = None
        self.spawn_predictions = {}
        # 快照用的航点进度：换图后旧索引毫无意义，必须归零。
        # 拓扑真的换了才从新图的 sidecar 重读航点；同图换线只回退进度，
        # 不能把控制台刚用 set_route 设好（但未落盘）的航点悄悄清掉。
        self.route["index"] = 0
        if topology is not None:
            self._map_name = ""
            self._sync_route_from_sidecar()
        return self._say("换图完成，已重置寻路与状态")

    # ── 控制台接口（第二步：只读快照 + 命令入口）──────────────────────
    def bind_estop_source(self, source):
        """注入只读停机状态来源（security 停机链路 / 主循环 running 标志）。

        只读：本方法只保存引用，snapshot_state() 取值时调用一次，不按键、
        不抛异常；取值失败按“未停机”处理（宁可显示 running，也不能因为
        读停机源出错把整个挂机状态误报成 estop）。
        """
        self._estop_source = source
        return self

    def _estop_active(self):
        """当前是否处于停机态；支持 callable / dict / 带状态属性的对象 / bool。"""
        source = self._estop_source
        if source is None:
            return False
        try:
            value = source() if callable(source) else source
        except Exception as e:                                   # noqa: BLE001
            logger.warning("停机状态来源取值失败（按未停机处理）: %s", e)
            return False
        if isinstance(value, bool):
            return value
        if isinstance(value, dict):
            for key in ("estop", "stopped", "stop"):
                if key in value:
                    return bool(value[key])
            return False
        for name in ("estop", "stopped", "is_stopped", "halted"):
            if hasattr(value, name):
                try:
                    return bool(getattr(value, name))
                except Exception:                                # noqa: BLE001
                    return False
        # 认不出的类型一律不算停机：只有显式停机信号才能盖过 running
        return False

    def _capture_pose(self, player):
        """记录本帧玩家姿态（快照 pose 用）；取不到中心/脚底就置 None。"""
        center = _center(player)
        feet = _feet(player)
        if center is None or feet is None:
            self._pose = None
            return
        band = self.layer_band
        if band is None:
            band = platform_band(feet[1])
        self._pose = {"x": float(center[0]), "y": float(feet[1]),
                      "band": None if band is None else int(band),
                      "source": str(self.layer_source or "screen")}

    def _runtime_state(self):
        """控制台状态字：estop > paused > running > standby。

        standby 只表示“现在没在动作”：主循环还没调用过 update（引擎没跑起来）
        或本帧没看到玩家；paused 是被显式暂停（控制台 suspend / 主循环异常
        暂停），两者对控制台的含义完全不同，不能合并。
        """
        if self._estop_active():
            return "estop"
        if self._command_paused or self.state == "paused":
            return "paused"
        if self._ticking and self.state != "no_player":
            return "running"
        return "standby"

    def _map_identity(self):
        """快照 map：id = 拓扑索引键（文件名 stem），name = JSON 里的 map_name。"""
        topology = self.topology
        mid = str(self._map_name or "").strip()
        if not mid:
            manager = self.topology_manager
            if manager is not None:
                mid = str(getattr(manager, "current", "") or "").strip()
        if not mid:
            source = str(getattr(topology, "source", "") or "")
            if source.lower().endswith(".json"):
                mid = os.path.splitext(os.path.basename(source))[0]
        name = str(getattr(topology, "map_name", "") or "").strip() or None
        return {"id": mid or None, "name": name}

    @staticmethod
    def _snapshot_step(step):
        """快照里的路径段：key 里的 tuple 转 list，控制台可直接 JSON 序列化。"""
        data = dict(step)
        key = data.get("key")
        if isinstance(key, tuple):
            data["key"] = list(key)
        return data

    def snapshot_state(self):
        """只读快照（控制台按契约消费）：不按键、不改状态、不写盘。

        字段形状即对外契约，新增字段只能往后加，不能改既有键的类型：
        state / map / path / route / edge_state / pose。
        """
        topology = self.topology
        return {
            "state": self._runtime_state(),
            "map": self._map_identity(),
            "path": {
                "goal": None if self._path_goal is None
                        else int(self._path_goal),
                "steps": [self._snapshot_step(step) for step in self._path],
                "index": int(self._path_done),
            },
            "route": {
                "enabled": bool(self.route.get("enabled")),
                "waypoints": [[wp[0], wp[1]]
                              for wp in self.route.get("waypoints") or ()],
                "index": int(self.route.get("index", 0)),
            },
            "edge_state": {
                "penalties": [
                    {"key": [key[0], int(key[1]), int(key[2]), int(key[3])],
                     "count": int(count)}
                    for key, count in sorted(
                        topology.edge_penalties.items())],
                "disabled": [[action, int(from_id), int(to_id)]
                             for action, from_id, to_id
                             in sorted(topology.disabled_edges)],
            },
            "pose": None if self._pose is None else dict(self._pose),
        }

    def apply_command(self, cmd, args=None):
        """控制台命令入口，返回 {"ok": bool, "error": str|None}。

        支持 pause / resume / switch_map / set_disabled / clear_penalties /
        set_route；stop 故意不在这里（停机必须由 main 走 security 链路）。
        ok=False 时 error 写清原因；其中“内存已生效但未持久化”的情况改动
        依然立即生效，与 MapTopology.disable_edge 的既有口径保持一致。
        同一命令重复执行是幂等的：不会重复挂暂停、不会把航点进度打回 0。
        """
        handler = {
            "pause": self._cmd_pause,
            "resume": self._cmd_resume,
            "switch_map": self._cmd_switch_map,
            "set_disabled": self._cmd_set_disabled,
            "clear_penalties": self._cmd_clear_penalties,
            "set_route": self._cmd_set_route,
        }.get(str(cmd or "").strip().lower())
        if handler is None:
            return {"ok": False,
                    "error": f"未知命令 {cmd!r}"
                             f"（支持 {'/'.join(COMMAND_NAMES)}）"}
        try:
            return handler(dict(args or {}))
        except Exception as e:                                   # noqa: BLE001
            logger.warning("🎛️ 控制台命令 %s 执行失败: %s", cmd, e)
            return {"ok": False, "error": f"{cmd} 执行失败: {e}"}

    def _cmd_pause(self, args):
        """暂停：复用 suspend（抬键 + 冻结计时），update() 里另有只读门禁。"""
        if not self._command_paused:
            self._command_paused = True
            self.suspend(self.clock(), "控制台暂停")
            logger.info("🎛️ 控制台暂停：已抬键并冻结决策")
        return {"ok": True, "error": None}

    def _cmd_resume(self, args):
        """恢复：只解除“控制台暂停”，不越权解除主循环的异常/路人暂停。"""
        if self._command_paused:
            self._command_paused = False
            self.resume(self.clock(), "控制台恢复")
            logger.info("🎛️ 控制台恢复：已清除暂停并重新计时")
        return {"ok": True, "error": None}

    def _load_topology_for_switch(self, name):
        """按地图名取拓扑：优先注入的 TopologyManager，其次按配置目录临时扫描。"""
        manager = self.topology_manager
        if manager is None:
            try:
                from .topology_manager import TopologyManager
                manager = TopologyManager()
            except Exception as e:                               # noqa: BLE001
                return None, f"拓扑管理器不可用: {e}"
        topo = manager.load(name)
        if topo is None:
            errors = list(getattr(manager, "errors", ()) or ())
            reason = errors[-1] if errors else "未知原因"
            return None, f"{name} 加载失败：{reason}"
        return topo, ""

    def _cmd_switch_map(self, args):
        """切图：复用现有切图/热重载入口 reset_after_map_change。

        切图后必须清惩罚、清航点进度、重置 pose/band：旧图的边惩罚/航点索引/
        层 key 套到新图只会把好路让开或按错的层走位。
        """
        name = str(args.get("name") or "").strip()
        if not name:
            return {"ok": False, "error": "switch_map 需要 name"}
        topo, error = self._load_topology_for_switch(name)
        if topo is None:
            return {"ok": False, "error": error}
        old = self.topology
        self.controller.release_all()
        self.reset_after_map_change(self.clock(), topology=topo)
        # 旧实例的惩罚表也要清：控制台/诊断可能还握着它的引用做对比
        if old is not topo:
            try:
                old.clear_edge_penalties()
            except Exception as e:                               # noqa: BLE001
                logger.warning("切图清空旧拓扑惩罚失败（继续）: %s", e)
        self._map_name = name
        self.layer_band = None
        self.layer_source = "screen"
        self._pose = None
        logger.info("🎛️ 控制台切图 → %s：已清惩罚/航点进度并复位姿态与层", name)
        return {"ok": True, "error": None}

    def _cmd_set_disabled(self, args):
        """热更新禁用边：改内存集合后下一次 plan() 立即绕开该边。"""
        action = str(args.get("action") or "").strip().lower()
        if not action:
            return {"ok": False, "error": "set_disabled 需要 action"}
        try:
            from_id = int(args.get("from"))
            to_id = int(args.get("to"))
        except Exception:                                        # noqa: BLE001
            return {"ok": False, "error": "set_disabled 需要整数 from/to"}
        disabled = bool(args.get("disabled", True))
        if disabled:
            ok, detail = self.topology.disable_edge(action, from_id, to_id)
        else:
            ok, detail = self.topology.enable_edge(action, from_id, to_id)
        logger.info("🎛️ 控制台%s边 %s %s->%s：%s",
                    "禁用" if disabled else "恢复", action, from_id, to_id,
                    detail)
        return {"ok": bool(ok), "error": None if ok else detail}

    def _cmd_clear_penalties(self, args):
        """清空失败惩罚表（换图/人工纠偏用）；惩罚本来就只在内存里。"""
        count = self.topology.clear_edge_penalties()
        logger.info("🎛️ 控制台清空失败惩罚：%d 条", count)
        return {"ok": True, "error": None}

    def _cmd_set_route(self, args):
        """设置巡逻航点：写内存 + 落盘 sidecar（maps.<map>.route）。"""
        if "waypoints" not in args and "enabled" not in args:
            return {"ok": False, "error": "set_route 需要 enabled 或 waypoints"}
        errors = []
        if "waypoints" in args:
            route = normalize_route({"enabled": True,
                                     "waypoints": args.get("waypoints")},
                                    errors)
            if errors:
                return {"ok": False, "error": "; ".join(errors[:3])}
            waypoints = route["waypoints"]
        else:
            waypoints = list(self.route.get("waypoints") or ())
        if "enabled" in args:
            enabled = bool(args.get("enabled"))
        else:
            enabled = bool(self.route.get("enabled"))
        if waypoints != self.route.get("waypoints"):
            # 航点集合变了，旧进度对应的已经是另一个点，必须回零
            self.route["index"] = 0
        self.route["enabled"] = enabled
        self.route["waypoints"] = waypoints
        ok, detail = self._persist_route()
        logger.info("🎛️ 控制台航点：enabled=%s 共 %d 个点%s",
                    enabled, len(waypoints), "" if ok else f"（{detail}）")
        return {"ok": bool(ok), "error": None if ok else detail}

    def _route_nav_file(self):
        """当前拓扑的 sidecar 读写口；拓扑不是磁盘 JSON 时返回 None。

        已绑定（NAV_STATE_ENABLED=True 时 attach_nav_state 过）就直接复用，
        否则按拓扑文件路径现建一个——航点是控制台显式设置的运行态数据，
        不该被“禁用边持久化”的总开关连坐禁掉。
        """
        store = getattr(self.topology, "_nav_file", None)
        if store is not None:
            return store
        source = str(getattr(self.topology, "source", "") or "")
        if not source.lower().endswith(".json") or not os.path.isfile(source):
            return None
        try:
            return NavStateFile(source)
        except Exception as e:                                   # noqa: BLE001
            logger.warning("航点 sidecar 初始化失败: %s", e)
            return None

    def _persist_route(self):
        """把内存航点写回 sidecar；没有可写路径时只报原因，内存照常生效。"""
        store = self._route_nav_file()
        if store is None:
            return False, ("当前拓扑没有 nav_state.json 路径（内联拓扑或文件不存在），"
                           "航点只在内存生效")
        return store.write_route(self.route.get("enabled"),
                                 self.route.get("waypoints") or ())

    def _sync_route_from_sidecar(self):
        """换图/启动时把 sidecar 里的 maps.<map>.route 读进内存。

        没有文件、没有 route 块、文件损坏一律降级为“关闭航点 + 空表”，
        并把原因记进拓扑的 state_errors（只告警，不影响主循环）。
        """
        errors = []
        store = self._route_nav_file()
        raw = {}
        if store is not None:
            try:
                raw = store.read_route()
            except Exception as e:                               # noqa: BLE001
                errors.append(f"读取航点失败: {e}")
            errors.extend(getattr(store, "last_errors", ()) or ())
        route = normalize_route(raw, errors)
        self.route = {"enabled": route["enabled"],
                      "waypoints": route["waypoints"], "index": 0}
        if errors:
            try:
                self.topology.state_errors.extend(errors)
            except Exception:                                    # noqa: BLE001
                pass
            logger.warning("🧭 航点 sidecar 读取有问题（已按空表处理）: %s",
                           "; ".join(errors[:3]))
        return self.route

    # ── 航点巡逻（无拓扑目标时的确定性走位）──────────────────────────
    def _route_step(self, now, player, frame_width):
        """按航点巡逻；返回空串表示“这次不走航点”，交给原巡逻/爬梯逻辑。"""
        waypoints = self.route.get("waypoints") or ()
        if not self.route.get("enabled") or not waypoints:
            return ""
        if self._switch_until > 0.0:
            # 航点换层/换台进行中：走位由拓扑路径决定，别和航点方向抢键
            return ""
        index = int(self.route.get("index", 0)) % len(waypoints)
        target_x, band = waypoints[index]
        # 航点标了另一层：先复用换台路径过去；走不过去才退回同层走 x
        if (band is not None and self.layer_band is not None
                and int(band) != int(self.layer_band)
                and self._start_route_switch(now, player, int(band))):
            return self._switch_step(now, player, (), frame_width)

        center = _center(player)
        if center is None:
            return ""
        px = center[0]
        target = float(target_x)
        if self.x_bounds is not None:
            # 航点写在平台边界外时按安全区间夹住：宁可提前算到达，也不走掉平台
            left, right = self.x_bounds
            target = min(max(target, left), right)
        if abs(target - px) <= float(cfg.LADDER_APPROACH_TOLERANCE):
            self.route["index"] = (index + 1) % len(waypoints)
            self.controller.set_direction(None)
            self.state = "route"
            return (f"巡逻航点 {index + 1}/{len(waypoints)} 到达"
                    f" x={target:.0f}，前往下一个")
        self._patrol_dir = "right" if target > px else "left"
        self.controller.set_direction(self._patrol_dir)
        self.state = "route"
        # 航点走位不加位移技：航点是确定性坐标，赶路技的二段跳会把落点打偏，
        # 也会让“到达/回传 index”的判定跟着按键节拍漂移。
        return (f"巡逻航点 {index + 1}/{len(waypoints)}：向{self._patrol_dir}"
                f"走 x={target:.0f}（差 {abs(target - px):.0f}px）")

    def _start_route_switch(self, now, player, band):
        """航点在别的层：按拓扑规划过去并复用换台执行器；不可达返回 False。"""
        if not self.topology.active:
            return False
        feet = _feet(player)
        center = _center(player)
        px = center[0] if center is not None else None
        node = self.topology.node_for(
            self.layer_band, feet[1] if feet is not None else None, x=px)
        if node is None:
            return False
        candidates = [n for n in self.topology.platforms
                      if n.y_band == int(band)
                      and n.platform_id != node.platform_id]
        if px is not None:
            candidates.sort(key=lambda n: abs(n.center_x - float(px)))
        for goal in candidates:
            steps = self.topology.plan(node.platform_id, goal.platform_id,
                                       start_x=px)
            if not steps:
                continue
            self._switch_until = now + float(cfg.PLATFORM_SWITCH_TIMEOUT)
            self._switch_from_feet_y = feet[1] if feet is not None else None
            self._switch_from_layer = self.layer_band
            self._switch_from_layer_source = self.layer_source
            self._clear_path_cache("巡逻航点换层")
            self._path = steps
            self._path_goal = goal.platform_id
            self._step_until = 0.0
            self._grabbed_step = False
            self._await_until = 0.0
            self._reset_lock()
            self.state = "switch"
            return True
        return False

    @property
    def busy_climbing(self):
        """爬梯/换台/下跳途中：自动识图与过图判定必须让路。

        爬梯时镜头跟着角色走、梯子上下还伴随大幅位移，帧签名天然抖得厉害，
        拿它判“过图”会误触发；这里复用已有的换台/抓梯/下跳状态，不新增状态位。
        """
        if self._ladder_target is not None or self._switch_until > 0.0:
            return True
        try:
            return bool(self.controller.down_jump_active())
        except Exception:                                        # noqa: BLE001
            return False

    # ── 目标选择 ────────────────────────────────────────────────────
    def _select_target(self, player, monsters, now):
        # 残血将死的怪不再选：打死也马上消失，追它会白费位移
        pool = [m for m in monsters
                if not getattr(m, "is_dying", False)
                and not self.blacklist.blocked(m, now)]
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
        """群攻阈值用：只数玩家周边半径内的活怪，不用全屏怪数。"""
        pc = _center(player)
        if pc is None:
            return 0
        radius = float(cfg.GROUP_ATTACK_RADIUS)
        return sum(1 for m in monsters
                   if not getattr(m, "is_dying", False)
                   and _dist(pc, _center(m)) <= radius)

    # ── 战斗 ────────────────────────────────────────────────────────
    def _combat(self, now, player, target, dist):
        controller = self.controller
        # 第六阶段：换层落地缓冲——刚爬完梯子先站稳，别立刻贴脸开打
        if now < self._landing_until:
            controller.set_direction(None)
            self.state = "landing"
            return "换层落地缓冲，准备接怪"
        dy = _feet(target)[1] - _feet(player)[1]
        if (dy > float(cfg.SAME_PLATFORM_THRESHOLD)
                and dy <= float(cfg.TARGET_MAX_VERTICAL)):
            if cfg.ALLOW_BELOW_LAYER_TARGET:
                return self._below_layer_step(now)

        self.state = "combat"
        return controller.update_combat(
            player, target, dist, monster_count=self.nearby_count,
            bounds=self.x_bounds)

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
        self._dmg_ref_ratio = None
        self._dmg_ref_time = 0.0

    # ── 打不动检测（需要真实显血）──────────────────────────────────
    def _track_damage(self, now, target):
        """记住“开始锁这只怪时的血条比例”，用于判断 2.5s 内是否掉血。"""
        ratio = getattr(target, "hp_ratio", None)
        if not getattr(target, "has_hp_bar", False) or ratio is None:
            # 未显血/读不出：不能判断有没有掉血，直接放弃该目标的本轮判定
            self._dmg_ref_ratio = None
            self._dmg_ref_time = 0.0
            return
        tc = _center(target)
        lc = _center(self._lock_target)
        if lc is None or _dist(tc, lc) > float(cfg.TARGET_BLACKLIST_RADIUS):
            self._dmg_ref_ratio = None
        if self._dmg_ref_ratio is None:
            self._dmg_ref_ratio = float(ratio)
            self._dmg_ref_time = now

    def _no_damage_expired(self, now, target):
        if self._dmg_ref_ratio is None:
            return False
        if (now - self._dmg_ref_time) < float(cfg.TARGET_NO_DAMAGE_SEC):
            return False
        ratio = getattr(target, "hp_ratio", None)
        if ratio is None:
            return False
        return (self._dmg_ref_ratio - float(ratio)) < float(
            cfg.TARGET_NO_DAMAGE_DROP)

    # ── 平台统计 / 换台 ──────────────────────────────────────────────
    def _update_steady(self, now, player):
        """判断角色是否踩稳平台：爬梯中、跳跃后、脚底明显升降都不算稳。"""
        feet = _feet(player)
        if feet is None:
            self._steady_since = None
            self._prev_feet = None
            return False
        airborne = now < self._ladder_settle_until
        if (now - float(self.controller.last_jump_time)) < float(
                cfg.PLATFORM_AIRBORNE_SETTLE_SEC):
            airborne = True
        moved = (self._prev_feet is not None
                 and abs(feet[1] - self._prev_feet[1])
                 > float(cfg.PLATFORM_STEADY_DELTA_PX))
        self._prev_feet = feet
        if airborne or moved:
            self._steady_since = None
            return False
        if self._steady_since is None:
            self._steady_since = now
        return (now - self._steady_since) >= float(
            cfg.PLATFORM_AIRBORNE_SETTLE_SEC)

    def _current_layer(self, feet):
        """当前层 key：main 给了小地图层就用它，否则回退屏幕带号（向后兼容）。"""
        if self.layer_band is not None:
            return self.layer_band
        if feet is None:
            return 0
        return platform_band(feet[1])

    # ── 状态估计消费点（第一步；默认全关，关闭时逐字段等价）──────────
    def band(self, feet_y):
        """层 key 的统一入口：PoseEstimator 开启时用它，否则仍走 LayerResolver。

        返回 (band_key, source)，语义与 LayerResolver.band 一致。pose=None 或
        POSE_ESTIMATOR_ENABLED=False 时完全不碰估计器——主循环目前仍从
        main 直接喂 layer_band，这里是给后续接线预留的唯一消费点。
        """
        pose = getattr(self, "pose", None)
        if pose is not None and bool(getattr(cfg, "POSE_ESTIMATOR_ENABLED", False)):
            self._sync_pose_flags()
            return pose.band(feet_y)
        resolver = self._layer_resolver()
        if resolver is not None:
            return resolver.band(feet_y)
        band = self.layer_band
        if band is None:
            band = None if feet_y is None else platform_band(feet_y)
        return band, "screen"

    def _layer_resolver(self):
        """按需创建/返回 LayerResolver；创建失败（缺依赖）时返回 None 走兜底。"""
        if self._resolver is not None:
            return self._resolver
        try:
            from .minimap_tracker import LayerResolver
            self._resolver = LayerResolver()
        except Exception as e:                                   # noqa: BLE001
            logger.warning("LayerResolver 不可用，band() 回退屏幕带号: %s", e)
            return None
        return self._resolver

    def _sync_pose_flags(self):
        """把 4 个 POSE_* 开关同步到注入的估计器（不注入就什么都不做）。"""
        pose = getattr(self, "pose", None)
        if pose is None:
            return
        values = {
            "enabled": bool(getattr(cfg, "POSE_ESTIMATOR_ENABLED", False)),
            "snap": bool(getattr(cfg, "POSE_SNAP_ENABLED", False)),
            "vision": bool(getattr(cfg, "POSE_VISION_ENABLED", False)),
            # 没有单独的“增益”配置键：开关即 1.0，关即 0（完全不做冲量）。
            "impulse_gain": 1.0 if bool(
                getattr(cfg, "POSE_IMPULSE_ENABLED", False)) else 0.0,
        }
        for name, value in values.items():
            if hasattr(pose, name):
                try:
                    setattr(pose, name, value)
                except Exception:                                # noqa: BLE001
                    pass

    def _should_start_switch(self, now, player, allow_switch):
        if not cfg.MOB_SWITCH_ENABLED or not allow_switch:
            self._full_since = None
            return False
        if self.platform_alive < int(cfg.MOB_SWITCH_THRESHOLD):
            self._full_since = None
            return False
        if now < self._switch_cooldown_until:
            # 刚换过台：先在新平台打一会，防止两平台来回乒乓
            self._full_since = None
            return False
        feet = _feet(player)
        if feet is None:
            self._full_since = None
            return False
        # 站在刚避让过的平台上不再触发，避免刚离开又回去
        if self._avoid_until.get(self._current_layer(feet), 0.0) > now:
            self._full_since = None
            return False
        if not getattr(self, "steady", False):
            self._full_since = None
            return False
        if self._full_since is None:
            self._full_since = now
        return (now - self._full_since) >= float(cfg.MOB_SWITCH_DEBOUNCE_SEC)

    def _start_switch(self, now, player):
        feet = _feet(player)
        band = self._current_layer(feet)
        self._avoid_until[band] = now + float(cfg.PLATFORM_AVOID_SEC)
        self._switch_cooldown_until = now + float(
            cfg.PLATFORM_SWITCH_COOLDOWN_SEC)
        self._switch_until = now + float(cfg.PLATFORM_SWITCH_TIMEOUT)
        self._switch_from_feet_y = feet[1] if feet is not None else None
        self._switch_from_layer = band
        self._switch_from_layer_source = self.layer_source
        self._clear_path_cache("本平台满怪换台")
        self._plan_path(now, player)
        self._reset_lock()
        self._idle_since = now - float(cfg.IDLE_PATROL_SEC)
        self._patrol_dir = None
        self._ladder_target = None
        self._full_since = None
        self.state = "switch"

    def _switch_active(self, now, player):
        if self._switch_until <= 0.0:
            return False
        feet = _feet(player)
        both_minimap = (self.layer_source == "minimap"
                        and self._switch_from_layer_source == "minimap")
        # 这一段要去的平台的 y_band；有拓扑时用它判“到了没”，而不是“层变了”。
        # 层 key 会抖（小地图平滑/跨两层梯子），按“变了”判会把没走完的段 pop 掉。
        expected_band = self._step_target_band()
        changed = False
        if both_minimap and expected_band is not None:
            if (self._switch_from_layer is not None
                    and int(expected_band) == int(self._switch_from_layer)):
                # 同层相邻平台之间换位（y_band 相同、x 不相交，校验期已保证不重叠）：
                # 层 key 从头到尾不变，按“层相等”判会在第一帧就把没走的段 pop 掉。
                # 这种段只能用“走进目标平台的 x 区间”当到达判据。
                node = self._step_target_node()
                center = _center(player)
                changed = (node is not None and self.layer_band is not None
                           and int(self.layer_band) == int(expected_band)
                           and center is not None and node.contains_x(center[0]))
            else:
                changed = (self.layer_band is not None
                           and int(self.layer_band) == int(expected_band))
        elif (both_minimap and self.layer_band is not None
                and self._switch_from_layer is not None
                and self.layer_band != self._switch_from_layer):
            # 没有拓扑/段上没有目标节点时退回旧判据（仍要求小地图层变化）
            changed = True
        elif (not both_minimap and feet is not None
                and self._switch_from_feet_y is not None
                and abs(feet[1] - self._switch_from_feet_y)
                >= float(cfg.PLATFORM_BAND_PX) * 0.75):
            # 屏幕 Y 兜底；小地图两边都有效时不走这条，避免滚屏误判
            changed = True
        if changed:
            self._ladder_fail_count = 0
            self._ladder_settle_until = float("-inf")
            if self._path:
                arrived = self._path.pop(0)
                self._path_done += 1      # 快照 path.index：已走完的段数
                self._trace_step_phase(now, arrived, "ok")
                # 回执闭环：这一段真的换层成功 → 惩罚减 1（最低 0）。
                self._apply_receipt(
                    self._step_executor.note_arrived(arrived, now))
            if self._path:
                # 还有下一段：刷新这一段的走位状态与整体超时
                self._step_until = 0.0
                self._grabbed_step = False
                self._await_until = 0.0
                self._switch_from_layer = self.layer_band
                self._switch_from_feet_y = feet[1] if feet is not None else None
                self._switch_until = now + float(cfg.PLATFORM_SWITCH_TIMEOUT)
                return True
            self._trace_landed(now)
            self._reset_path()          # 到达目标层：正常完成，不计“清空重算”
            # 爬梯换层后先站稳一下再接怪，避免刚上梯就贴脸开打
            self._landing_until = now + humanize_pm(
                cfg.LADDER_LANDING_BUFFER_SEC)
            self._switch_until = 0.0
            self._switch_from_feet_y = None
            self._switch_from_layer = None
            return False
        if now >= self._switch_until:
            # 换台超时：算一次失败，交给看门狗/下一次规划
            self._ladder_fail_count += 1
            if self._path:
                # 回执闭环：整段换台超时 → 当前这一段记一次失败惩罚。
                self._trace_step_phase(now, self._path[0], "timeout")
                self._apply_receipt(
                    self._step_executor.note_failed(
                        self._path[0], now, "switch_timeout"))
            self._trace_close_climb(now)
            self._clear_path_cache("换台超时", kind="timeout")
            self._switch_until = 0.0
            self._switch_from_feet_y = None
            self._switch_from_layer = None
            return False
        return True

    def _step_target_node(self):
        """当前这一段路径终点的平台节点；没有路径/拓扑查不到时返回 None。"""
        if not self._path:
            return None
        try:
            target_id = self._path[0].get("to")
        except Exception:                                        # noqa: BLE001
            return None
        if target_id is None:
            return None
        return self.topology.get(target_id)

    def _step_target_band(self):
        """当前这一段路径终点的 y_band；没有路径/拓扑查不到时返回 None。"""
        node = self._step_target_node()
        return None if node is None else int(node.y_band)

    # ── 拓扑换台（第五阶段）──────────────────────────────────────────
    def _plan_path(self, now, player):
        """按拓扑给本次换台规划最短路；无拓扑/不可达时留空，回退纯巡逻换位。

        候选目标按 choose_goal 的 (层差, platform_id) 顺序依次试，取第一个
        plan() 非空的——最近平台恰好不可达时不会直接放弃整次换台。
        """
        self._reset_path()
        if not self.topology.active:
            return False
        feet = _feet(player)
        center = _center(player)
        px = center[0] if center is not None else None
        node = self.topology.node_for(
            self.layer_band, feet[1] if feet is not None else None, x=px)
        if node is None:
            self._warn_node_miss(px)
            return False
        score_fn = None
        if self.spawn_predictions:
            predictions = self.spawn_predictions
            current_band = node.y_band

            def score_fn(cand):
                # 有预测怪的平台优先，其次层差近，再按预测怪数多、platform_id
                predicted = float(predictions.get(cand.platform_id, 0.0))
                has_monsters = 0 if predicted > 0.05 else 1
                return (has_monsters, abs(int(cand.y_band) - int(current_band)),
                        -predicted)

        goal = self.topology.choose_goal(
            node.platform_id, self._avoid_until, now, self._blocked_goals,
            planner=lambda cand: bool(
                self.topology.plan(node.platform_id, cand.platform_id,
                                   start_x=px)),
            score_fn=score_fn)
        if goal is None:
            # 不是“没有候选”，就是“所有候选都 plan 不出来”。若本节点所有
            # 可执行出边都被人工禁用，属于配置把路全堵死：必须明确告警并
            # fail-open 回退巡逻，不能静默地每帧白算一遍。
            self._warn_failopen(node)
            return False
        steps = self.topology.plan(node.platform_id, goal.platform_id,
                                   start_x=px)
        if not steps:
            return False
        self._path = steps
        self._path_goal = goal.platform_id
        self._step_until = 0.0
        return True

    def _warn_failopen(self, node):
        """全部出边被禁用的 fail-open 告警（每层+平台只报一次，避免刷屏）。"""
        try:
            edges = [edge for edge in self.topology.neighbors(node.platform_id)
                     if edge.executable]
        except Exception:                                        # noqa: BLE001
            return
        if not edges:
            return
        if not all(self.topology.edge_disabled(edge) for edge in edges):
            return
        key = (self.layer_band, node.platform_id)
        if key in self._failopen_warned:
            return
        self._failopen_warned.add(key)
        logger.warning(
            "🧭 平台 %s 的全部可执行出边都被禁用，本次换台 fail-open："
            "回退巡逻，请检查 nav_state.json 的 disabled_edges",
            node.platform_id)

    def _switch_step(self, now, player, ladders, frame_width):
        """有拓扑走拓扑路径；没有拓扑/不可达时保持第四阶段的巡逻+爬梯。"""
        if not self._path:
            if now >= self._replan_at:
                self._replan_at = now + float(cfg.TOPOLOGY_STEP_RETRY_SEC)
                self._plan_path(now, player)
            if not self._path:
                action = self._switch_fallback(
                    now, player, ladders, frame_width)
                self.state = "switch"
                return action
        if self._step_until > 0.0 and now > self._step_until:
            action = self._on_step_timeout(now, player)
        else:
            action = self._execute_step(now, player, self._path[0])
        self.state = "switch"
        return action

    def _execute_step(self, now, player, step):
        """执行一段路径：新执行器开启时走 step_executor，否则走原实现。

        两条分支的按键语义、动作文本与计时字段完全一致（verify_nav_planning
        用同一脚本分别跑两条路径做 A/B 逐帧对比）。
        """
        # 轨迹钩子：只在录制开启时读按键时间戳/下跳状态，关闭时零额外调用。
        tracing = nav_trace.enabled()
        before_jump = (getattr(self.controller, "last_jump_time", None)
                       if tracing else None)
        before_down = (bool(self.controller.down_jump_active())
                       if tracing else None)
        self._trace_step_start(now, step)
        if bool(getattr(cfg, "NAV_STEP_EXECUTOR_ENABLED", False)):
            pc = _center(player)
            action = self._step_executor.execute(
                now, step, None if pc is None else pc[0], self)
        else:
            action = self._execute_step_legacy(now, player, step)
        self._trace_after_execute(now, step, before_jump, before_down)
        return action

    def _execute_step_legacy(self, now, player, step):
        """执行一段路径：走到指定 x 后抓梯/下跳/起跳（改造前的唯一路径）。"""
        controller = self.controller
        pc = _center(player)
        if pc is None:
            return "换台：玩家坐标缺失"
        px = pc[0]
        action = str(step.get("action") or "")
        walk_x = float(step.get("x") or 0.0)
        tolerance = float(cfg.LADDER_APPROACH_TOLERANCE)

        if action == "ladder":
            if self._grabbed_step:
                controller.set_direction(None)
                return "换台：已抓梯，等待换层"
            if abs(px - walk_x) <= tolerance:
                controller.set_direction(None)
                self._grabbed_step = True
                self._ladder_settle_until = now + float(
                    cfg.PLATFORM_LADDER_SETTLE_SEC)
                controller.press_ladder()
                return f"换台：到梯子 x={walk_x:.0f}，按抓梯"
            return self._walk_toward(now, px, walk_x, action)

        if action == "drop":
            if abs(px - walk_x) > tolerance:
                return self._walk_toward(now, px, walk_x, action)
            controller.set_direction(None)
            if controller.down_jump_active():
                return "换台：下跳时序进行中"
            if controller.start_down_jump(now):
                self._await_until = now + float(
                    cfg.DOWN_JUMP_TOTAL_SEC) + 0.4
                return "换台：下跳区到位，执行安全下跳"
            return "换台：下跳冷却中，等待"

        if action == "jump":
            if abs(px - walk_x) > tolerance:
                return self._walk_toward(now, px, walk_x, action)
            controller.set_direction(None)
            if now < self._await_until:
                return "换台：起跳后等待换层"
            if controller.try_jump(now):
                self._await_until = now + float(cfg.JUMP_COOLDOWN)
                return "换台：跳跃点起跳"
            return "换台：跳跃冷却中，等待"

        return f"换台：未知动作 {action}"

    def _walk_toward(self, now, px, target_x, action):
        if self._step_until <= 0.0:
            self._step_until = now + float(cfg.TOPOLOGY_STEP_TIMEOUT)
        self._patrol_dir = "right" if target_x > px else "left"
        self.controller.set_direction(self._patrol_dir)
        # 第八阶段：前往拓扑连接点（梯子 x / 下跳区 / 跳跃点）的长距离段可用位移技
        hint = self._dash_hint(now, px, target_x, self._patrol_dir)
        return (f"换台：走向{action}点 x={target_x:.0f}"
                f"（差 {abs(target_x - px):.0f}px）"
                + (f" | {hint}" if hint else ""))

    def _on_step_timeout(self, now, player):
        """单段路径走不到：清空重算，并短暂避开刚才的目标平台。"""
        goal = self._path_goal
        self._ladder_fail_count += 1
        if self._path:
            # 回执闭环：这一段没走到 → 记一次失败惩罚（把下一次规划让开）。
            self._trace_step_phase(now, self._path[0], "timeout")
            self._apply_receipt(
                self._step_executor.note_failed(
                    self._path[0], now, "step_timeout"))
        self._trace_close_climb(now)
        self._clear_path_cache("换台路径受阻", kind="blocked")
        if goal is not None:
            self._blocked_goals[goal] = now + float(cfg.TOPOLOGY_STEP_RETRY_SEC)
        if self._plan_path(now, player):
            return (f"换台受阻，改去平台 {self._path_goal}"
                    f"（累计失败 {self._ladder_fail_count} 次）")
        return (f"换台受阻且无可达平台，回退巡逻"
                f"（累计失败 {self._ladder_fail_count} 次）")

    def _apply_receipt(self, receipt):
        """把 step_executor 的回执落到惩罚表：成功减 1、失败按阶梯加价。

        NAV_STEP_EXECUTOR_ENABLED=False 时整段跳过——旧路径不产生回执，也
        不写惩罚表，保证“关闭时逐字段等同现行为”。
        """
        if receipt is None or not bool(
                getattr(cfg, "NAV_STEP_EXECUTOR_ENABLED", False)):
            return None
        step = getattr(receipt, "step", None)
        if not isinstance(step, dict):
            return None
        try:
            if bool(getattr(receipt, "ok", False)):
                value = self.topology.relieve_step(step)
            else:
                value = self.topology.penalize_step(step)
        except Exception as e:                                   # noqa: BLE001
            logger.warning("步骤回执回写惩罚失败（继续）: %s", e)
            return None
        receipt.value = int(value)
        self.last_receipt = receipt.as_dict()
        logger.info("🧾 步骤回执 %s：%s（惩罚→%s）",
                    "成功" if receipt.ok else f"失败/{receipt.reason}",
                    step.get("key"), value)
        return value

    # ── 轨迹录制钩子（src/nav_trace；默认关闭时全部 no-op）─────────────
    @staticmethod
    def _step_key(step):
        """与 step_executor._enter_step 同口径：优先 key，缺失时按字段拼。"""
        key = step.get("key")
        if key is None:
            key = (step.get("action"), step.get("from"),
                   step.get("to"), step.get("x"))
        return key

    def _trace_frame(self, now, player):
        """每帧一条 obs；同时补发巡逻爬梯的 climb_end（没有换台路径时）。"""
        if not nav_trace.enabled():
            return
        band = self.layer_band
        if (self._trace_climbing and band is not None
                and self._trace_last_band is not None
                and int(band) != int(self._trace_last_band)):
            nav_trace.event(now, "climb_end")
            self._trace_climbing = False
            # 换台路径由 _switch_active 的完成分支发 landed；纯巡逻爬梯只能在
            # 这里补，否则轨迹里会永远停在 climb_start。
            if self._switch_until <= 0.0:
                nav_trace.event(now, "landed")
        self._trace_last_band = band

        center = _center(player)
        feet = _feet(player)
        x = None if center is None else center[0]
        y = None if feet is None else feet[1]
        valid = x is not None and y is not None
        nav_trace.observe(now, x, y, band, self.layer_source, valid=valid)

    def _trace_step_start(self, now, step):
        if not nav_trace.enabled():
            return
        key = self._step_key(step)
        if key == self._trace_step_key:
            return
        self._trace_step_key = key
        nav_trace.step(now, step.get("action"), step.get("to"), key, "start")

    def _trace_step_phase(self, now, step, phase):
        if not nav_trace.enabled():
            return
        nav_trace.step(now, step.get("action"), step.get("to"),
                       self._step_key(step), phase)
        if phase in ("ok", "timeout"):
            # 这一段已经收尾：清掉去重 key，同一对平台重试时要能再发一条
            # start，否则轨迹里只剩孤立回执，回放会漏段、proposal 少算失败。
            self._trace_step_key = None

    def _trace_after_execute(self, now, step, before_jump, before_down):
        """按键原语真的发出后再记事件：抓梯/起跳/下跳都以控制器状态为准。"""
        if not nav_trace.enabled():
            return
        if (str(step.get("action") or "") == "ladder"
                and self._grabbed_step and not self._trace_climbing):
            self._trace_climb_start(now)
        after_jump = getattr(self.controller, "last_jump_time", None)
        jumped = (before_jump is not None and after_jump is not None
                  and after_jump != before_jump)
        started_down = False
        if before_down is not None:
            started_down = (not before_down
                            and bool(self.controller.down_jump_active()))
        if jumped or started_down:
            nav_trace.event(now, "jump_off")

    def _trace_climb_start(self, now):
        if not nav_trace.enabled() or self._trace_climbing:
            return
        self._trace_climbing = True
        nav_trace.event(now, "climb_start")

    def _trace_close_climb(self, now):
        if not nav_trace.enabled() or not self._trace_climbing:
            return
        self._trace_climbing = False
        nav_trace.event(now, "climb_end")

    def _trace_landed(self, now):
        if not nav_trace.enabled():
            return
        self._trace_close_climb(now)
        nav_trace.event(now, "landed")

    def _switch_fallback(self, now, player, ladders, frame_width):
        """没有拓扑/不可达时的降级：只在本层来回巡逻，不按画面梯子框猜位置。

        旧实现会从 frame.ladders 里挑最近的梯子走过去抓：模型没有梯子类时永远
        挑不到，有梯子类时又可能挑到画面另一侧被遮挡的那把，把换台变成绕圈。
        现在换层入口统一由拓扑 ladder 边驱动（见 _plan_path / _execute_step），
        这里退化成纯巡逻，等下一次规划重试。
        """
        return self._patrol(now, player, ladders, frame_width)

    def _reset_path(self):
        self._path = []
        self._path_goal = None
        self._step_until = 0.0
        self._grabbed_step = False
        self._await_until = 0.0
        # 快照 path.index 只对“当前这条路径”有意义：重算/清空都要回零，
        # 否则旧路径的进度会挂到新路径上，控制台看到 3/2 这种数字。
        self._path_done = 0
        executor = getattr(self, "_step_executor", None)
        if executor is not None:
            executor.reset()

    def _update_bounds(self, player):
        """本平台安全 x 区间：只在“小地图有效 + 有拓扑”时生效（防掉台）。"""
        self.x_bounds = None
        if not cfg.PLATFORM_EDGE_GUARD_ENABLED:
            return
        if self.layer_source != "minimap" or not self.topology.active:
            return
        feet = _feet(player)
        center = _center(player)
        px = center[0] if center is not None else None
        node = self.topology.node_for(
            self.layer_band, feet[1] if feet is not None else None, x=px)
        if node is None:
            # 层 key 与拓扑对不上（最常见是 y_band 填错）时不做保护，但必须留痕：
            # 静默退化会让人以为“防掉台开着”，实际一路裸走。
            self._warn_node_miss(px, during="边界保护")
            return
        margin = float(cfg.PLATFORM_EDGE_MARGIN)
        if (node.x_max - node.x_min) - 2.0 * margin < float(
                cfg.PLATFORM_EDGE_MIN_WIDTH):
            margin = 0.0           # 平台太窄，留边距反而没法走
        self.x_bounds = (node.x_min + margin, node.x_max - margin)

    def refresh_bounds(self, player):
        """外部暂停/避让期间按当前平台刷新安全区间，返回新的 x_bounds。

        暂停时主循环不再每帧调 update()，x_bounds 会停在上一个平台的值；
        avoid 模式仍按方向键，用旧边界避让可能直接把角色推出平台。
        """
        self._update_bounds(player)
        return self.x_bounds

    def _warn_node_miss(self, px, during="寻路"):
        """node_for 未命中的一次性告警（每个 layer key + 用途只报一次）。"""
        band = self.layer_band
        key = (None if band is None else int(band), str(during))
        if key in self._node_miss_warned:
            return
        self._node_miss_warned.add(key)
        logger.warning(
            "🧭 拓扑节点未命中（%s）：layer=%s x=%s 在 %s 拓扑里找不到节点，"
            "已降级为不做该层保护；请核对 y_band 是否等于运行时 layer key"
            "（PLATFORM_LAYER_SOURCE=%s）",
            during, "none" if band is None else band,
            "none" if px is None else f"{float(px):.0f}",
            self.topology.source or "当前", cfg.PLATFORM_LAYER_SOURCE)

    def safe_direction(self, player, direction):
        """外部（CrowdGuard 避让）方向的安全校正：贴边就折返，防一路走掉平台。"""
        if not direction or self.x_bounds is None or player is None:
            return direction
        pc = _center(player)
        if pc is None:
            return direction
        left, right = self.x_bounds
        if direction == "right" and pc[0] >= right:
            return "left" if pc[0] > left else None
        if direction == "left" and pc[0] <= left:
            return "right" if pc[0] < right else None
        return direction

    # ── 位移赶路技（第八阶段；默认关闭，关闭时零行为差异）──────────────
    def _dash_blocked(self, now):
        """爬梯/换台执行/下跳/接管/暂停/脱困/落地缓冲期间一律不许按位移技。

        注意不拦 state=="switch"：换台状态里“走向梯子/下跳点”正是位移技的
        触发场景，真正爬梯/下跳由下面的抓梯、下跳时序、落地缓冲逐条挡住。
        """
        if self.state in ("paused", "stuck_pause", "stuck_escape", "override",
                          "downjump", "downjump_wait", "landing"):
            return "非赶路状态"
        if self._micro_until > now:
            return "脱困微移期间"
        if self._grabbed_step or now < self._ladder_settle_until:
            return "爬梯期间"
        if self.controller.down_jump_active():
            return "下跳时序中"
        if now < self._landing_until:
            return "落地缓冲中"
        return ""

    def _dash_hint(self, now, player_x, target_x, direction):
        """纯赶路分支上的一次位移技判断；返回要拼到动作文本后的片段。

        关闭时 _dash_hint 立刻返回空串，不读时钟、不改状态，动作文本与
        改动前逐字一致（verify【45】对比这条）。
        """
        if not self.dash.enabled or player_x is None or target_x is None:
            return ""
        blocked = self._dash_blocked(now)
        return self.dash.step(
            float(now), abs(float(target_x) - float(player_x)),
            direction=direction, player_x=float(player_x),
            bounds=self.x_bounds, blocked=blocked)

    def _dash_goal_x(self, player_x, frame_width):
        """巡逻方向上的可走终点：有平台安全区间用边界，否则用画面边距。"""
        if self.x_bounds is not None:
            left, right = self.x_bounds
        elif frame_width:
            margin = float(cfg.PATROL_EDGE_MARGIN)
            left, right = margin, float(frame_width) - margin
        else:
            return None
        return right if self._patrol_dir == "right" else left

    def _on_stuck(self, now, info):
        """看门狗触发：先抬键，再轻量脱困；连续无效则安全暂停。"""
        held = self.controller.held_dir
        patrol = self._patrol_dir
        self.controller.release_all()
        self._clear_path_cache("卡死自愈", kind="stuck")
        self._reset_lock()
        self._reset_patrol()
        self.target = None
        self.target_dist = None
        if info.get("severity") == "pause":
            self._self_pause_until = now + float(cfg.STUCK_PAUSE_SEC)
            self.state = "stuck_pause"
            info["action"] = "pause"
            self.last_stuck = dict(info)
            return self._say(
                f"卡死脱困连续无效（{info.get('reason', '')}），"
                f"安全暂停 {float(cfg.STUCK_PAUSE_SEC):.0f}s")
        if held is not None:
            reverse = "left" if held == "right" else "right"
        else:
            # 手里没按方向键（待机/刚抬键）：按脱困前的巡逻方向反着走。
            # 固定 "right" 会在只能往左走的平台边上一直顶着墙。
            base = patrol or self.rng.choice(("left", "right"))
            reverse = "left" if base == "right" else "right"
        self.controller.set_direction(reverse)
        self._micro_until = now + float(cfg.STUCK_ESCAPE_MOVE_SEC)
        jumped = self.controller.try_jump(now)
        self._ladder_fail_count = 0
        self._idle_since = now
        self.state = "stuck_escape"
        info["action"] = "reverse_move" + ("+jump" if jumped else "")
        self.last_stuck = dict(info)
        return self._say(
            f"卡死自愈：{info.get('reason', '')}，反向微移"
            f"{' + 小跳' if jumped else ''}，已重算路径")

    def _prune_platform_avoid(self, now):
        if not self._avoid_until:
            return
        expired = [band for band, until in self._avoid_until.items()
                   if until <= now]
        for band in expired:
            self._avoid_until.pop(band, None)

    def platform_avoided(self, band, now):
        """该平台是否仍在避让冷却内（HUD/自检用）。"""
        return self._avoid_until.get(int(band), 0.0) > float(now)

    def _clear_path_cache(self, reason="", kind="plan"):
        """清空路径缓存并计数：正常规划/受阻/超时/卡死四类分开统计。

        分开统计是为了排障时能一眼看出“绕圈”属于哪一类：正常换台重算、
        单段走不到（受阻）、整段换台超时、还是看门狗判卡死。
        """
        self.path_cache_clears += 1
        if kind not in self.path_cache_breaks:
            kind = "plan"
        self.path_cache_breaks[kind] += 1
        self._reset_path()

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

        # 控制台航点优先于随机巡逻/随机爬梯：设了航点就按航点走，
        # 否则“巡逻”和“航点”会互相拉扯，来回折返。
        route_action = self._route_step(now, player, frame_width)
        if route_action:
            return route_action

        ladder_action = self._ladder_step(now, player, ladders)
        if ladder_action:
            return ladder_action

        if self._patrol_dir is None or now >= self._patrol_until:
            flipped = self._patrol_dir is not None
            self._patrol_dir = self.rng.choice(("left", "right"))
            # 折返前停顿一小会儿（拟人化），首次选方向不停
            pause = (humanize_pm(cfg.PATROL_TURN_PAUSE_SEC)
                     if flipped else 0.0)
            self._patrol_pause_until = now + pause
            lo, hi = cfg.PATROL_SWITCH_SEC
            self._patrol_until = self._patrol_pause_until + self.rng.uniform(
                float(lo), float(hi))
        if now < self._patrol_pause_until:
            controller.set_direction(None)
            self.state = "patrol_turn"
            return "巡逻折返停顿"

        # 贴边就折返，避免一直往墙里走
        margin = float(cfg.PATROL_EDGE_MARGIN)
        px = _center(player)[0]
        if frame_width and px <= margin:
            self._patrol_dir = "right"
        elif frame_width and px >= float(frame_width) - margin:
            self._patrol_dir = "left"

        # 平台边界保护（第五阶段）：小地图有效且有拓扑时，到 x_min/x_max 前折返
        if self.x_bounds is not None:
            left, right = self.x_bounds
            if self._patrol_dir == "right" and px >= right:
                self._patrol_dir = "left"
            elif self._patrol_dir == "left" and px <= left:
                self._patrol_dir = "right"

        controller.set_direction(self._patrol_dir)
        self.state = "patrol"
        # 第八阶段：长距离巡逻才考虑位移技（关闭时 hint 恒为空串）
        hint = self._dash_hint(now, px, self._dash_goal_x(px, frame_width),
                               self._patrol_dir)
        return (f"巡逻（无怪 {idle:.1f}s，向{self._patrol_dir}）"
                + (f" | {hint}" if hint else ""))

    def _ladder_step(self, now, player, _ladders=()):
        """无怪巡逻时按概率尝试爬梯换层：只认拓扑 ladder 边的 x 坐标。

        _ladders 形参只为兼容旧调用（自检里直接调 _patrol 会传），内容一律不看：
        画面里的梯子框会漏检（模型没梯子类/被怪挡住/出屏），按它找“最近的梯子”
        只会在看不到梯子时把角色带到墙边。无拓扑即纯巡逻，不猜梯子位置。
        """
        controller = self.controller

        # 正在接近某把梯子：继续走，超时才放弃（梯子边是拓扑静态数据，不依赖检测）
        if self._ladder_target is not None:
            if now > self._ladder_until:
                self._ladder_target = None
                self._ladder_fail_count += 1   # 看门狗的“爬梯失败”来源之一
                self._ladder_retry_at = now + float(cfg.LADDER_COOLDOWN)
                return ""

        if self._ladder_target is None:
            if now < self._ladder_retry_at:
                return ""
            edge = self._pick_ladder_exit(player)
            if edge is None:
                return ""
            if self.rng.random() > float(cfg.LADDER_TRY_PROB):
                return ""
            self._ladder_target = edge
            self._ladder_until = now + float(cfg.LADDER_APPROACH_TIMEOUT)

        lx = float(self._ladder_target.walk_x)
        px = _center(player)[0]
        if abs(lx - px) <= float(cfg.LADDER_APPROACH_TOLERANCE):
            self._ladder_retry_at = now + float(cfg.LADDER_COOLDOWN)
            self._ladder_settle_until = now + float(
                cfg.PLATFORM_LADDER_SETTLE_SEC)
            self._ladder_target = None
            controller.press_ladder()
            self._trace_climb_start(now)
            return "抓梯尝试换层"
        self._patrol_dir = "right" if lx > px else "left"
        self._patrol_until = now + float(cfg.PATROL_SWITCH_SEC[0])
        controller.set_direction(self._patrol_dir)
        # 第八阶段：走向梯子（连接点）这段允许位移技，到梯子附近由刹车距离挡掉
        hint = self._dash_hint(now, px, lx, self._patrol_dir)
        return (f"走向梯子（{abs(lx - px):.0f}px）"
                + (f" | {hint}" if hint else ""))

    def _pick_ladder_exit(self, player):
        """当前平台上最近的拓扑梯子出口；无拓扑/本平台没有梯子边返回 None。"""
        if not self.topology.active:
            return None
        feet = _feet(player)
        center = _center(player)
        px = center[0] if center is not None else None
        node = self.topology.node_for(
            self.layer_band, feet[1] if feet is not None else None, x=px)
        if node is None:
            self._warn_node_miss(px, during="巡逻爬梯")
            return None
        exits = [edge for edge in self.topology.neighbors(node.platform_id)
                 if edge.action == "ladder"]
        if not exits:
            return None
        if px is None:
            return exits[0]
        return min(exits, key=lambda edge: abs(float(edge.walk_x) - float(px)))

    def _reset_patrol(self):
        self._patrol_dir = None
        self._patrol_until = 0.0
        self._patrol_pause_until = 0.0
        self._ladder_target = None
        self._ladder_until = 0.0

    # ── Buff / 拾取 ─────────────────────────────────────────────────
    def _items_allowed(self, now):
        """Buff/拾取门控（第五阶段）：踩稳、非爬梯/换台/暂停/脱困期间才允许。

        目的：不让 Buff/拾取键和移动/攻击/爬梯抢键——爬梯时按 Buff 会把角色
        从梯子上打下来，换台途中拾取也会打断走位。
        """
        if not cfg.ITEM_REQUIRE_STEADY:
            return True
        if self.state in ("paused", "stuck_pause", "stuck_escape"):
            return False
        if self._micro_until > now or self._switch_until > 0.0:
            return False
        if self._ladder_target is not None or now < self._ladder_settle_until:
            return False
        if now < self._landing_until:
            return False
        if self.controller.down_jump_active():
            return False
        return bool(self.steady)

    def _cast_due_buffs(self, now):
        if not self._items_allowed(now):
            self._buff_plan = None
            return ""
        if self._buff_plan is not None:
            key, at = self._buff_plan
            if now >= at:
                self.controller.press_buff(key)
                self.buffs.mark(key, now)
                self._buff_plan = None
                return f"Buff {key}"
            return ""
        # 每帧最多补一个 Buff：两个技能同一帧按下容易互相顶掉
        due = self.buffs.due(now)
        if not due:
            return ""
        key = due[0]
        windup = float(cfg.BUFF_WINDUP_SEC)
        if windup > 0.0:
            # 前摇：先“抬手”等一小会儿再按，时长带对称抖动
            self._buff_plan = (key, now + humanize_pm(windup))
            return ""
        self.controller.press_buff(key)
        self.buffs.mark(key, now)
        return f"Buff {key}"

    def _maybe_pickup(self, now, target, attacked, action):
        """拾取只在无目标或攻击间隙触发，且不打断刚发出的攻击。"""
        if attacked or not self._items_allowed(now):
            self._pickup_plan = None
            return action
        if self._pickup_plan is not None:
            if now >= self._pickup_plan:
                self.controller.press_pickup()
                self._last_pickup = now
                self._pickup_plan = None
                return f"{action} | 拾取"
            return action
        if (now - self._last_pickup) < float(cfg.PICKUP_INTERVAL):
            return action
        if target is not None and self.controller.attack_ready_in(now) < float(
                cfg.PICKUP_ATTACK_GAP):
            return action
        windup = float(cfg.PICKUP_WINDUP_SEC)
        if windup > 0.0:
            # 拾取前摇：与 Buff 一样带对称抖动，避免固定节拍
            self._pickup_plan = now + humanize_pm(windup)
            return action
        self.controller.press_pickup()
        self._last_pickup = now
        return f"{action} | 拾取"

    # ── 小工具 ──────────────────────────────────────────────────────
    def _say(self, action):
        self.last_action = action
        return action
