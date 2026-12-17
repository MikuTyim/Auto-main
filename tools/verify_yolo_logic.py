# -*- coding: utf-8 -*-
"""YOLO 玩家/怪物分离与战斗巡逻闭环自检（2026-12-09 / 2026-12-16）。

不需要启动游戏、不发送真实按键：
  · 用 fake boxes 验证 detector 把 Player 从 monster 列表中剔除；
  · 验证多个 Player 时按锚点/跟踪选“我”；
  · 验证同层优先、目标迟滞、异层高差过滤；
  · 验证控制器非阻塞移动/攻击/松开按键；
  · 新增：群攻阈值边界、Buff 冷却、拾取间隔、抖动上下界、
    无怪 1.5s 巡逻、Ladder 暴露、同目标超时拉黑与过期、安全下跳时序。
  · P0-2：Player 置信度分级（raw/kept/sel）与日志字段；
  · P0-3：小地图 ROI 内缩（剥标题栏）、静态 UI 拉黑、匹配半径与 prefer 有效期；
    tools/fixtures/minimap 六张真机调试图只校验“不锁徽标/点不恒定”这类结构性质，
    黄色 HSV 能否命中真角色点标明为 [PENDING] 待真机复核（不计通过）；
  · P0-4：层基准只在 fresh 且非 stale 时用小地图，日志带 fresh/stale/age；
  · P0-5：层基准改为按 age（≤ MINIMAP_TRUST_AGE_SEC）信任，节流帧不翻
    source；丢失恢复清平滑历史；画布存在性校验（no_canvas）；ROI/分辨率
    告警与 snapshot frame/roi；PLATFORM_LAYER_SOURCE=minimap 强制失效报
    minimap_required；reset() 换图清空；
  · P0-1：玩家丢失状态机（0.45s 沿用 / 低阈值 ROI 节流重试 / 2s 判 lost 后
    release_all + FSM suspend + 恢复钩子 / 未配置钩子周期 WARNING / 恢复回 combat）。

跑法：python -m tools.verify_yolo_logic
"""

from __future__ import annotations

import os
import random
import re
import sys
import types

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src import config as cfg  # noqa: E402
from src.calib_image import (  # noqa: E402
    build_arg_parser, calib_image, parse_calib_box,
)
from src.combat_fsm import BuffScheduler, CombatFSM  # noqa: E402
from src.controller import (  # noqa: E402
    GameController, hold_seconds, jitter_seconds,
)
from src.detector import (  # noqa: E402
    LEGACY_CLASS_NAMES, Detection, FrameDetections, YoloDetector,
    parse_data_yaml_names_text, read_classes_txt, read_data_yaml_names,
    resolve_class_ids, resolve_name_table, resolve_roles, reuse_detections,
    usable_names,
)
from src.hp_bar_detector import (  # noqa: E402
    MonsterHPBarDetector, hp_ratio_from_width, is_dying_ratio, monster_hp_roi,
)
from src.key_driver import (  # noqa: E402
    KeyDriver, NullDriver, create_driver, register_driver,
)
from src.controller import humanize_pm  # noqa: E402
from src.custom_config import (  # noqa: E402
    apply_custom_config, parse_simple_yaml,
)
from src.dash import DashSkill  # noqa: E402
from src.diagnose import (  # noqa: E402
    build_diagnose_lines, frame_age_text, minimap_log_text, player_detect_text,
)
from src.line_switch import ChannelAction  # noqa: E402
from src.login_guard import LoginGuard  # noqa: E402
from src.low_hp_guard import LowHPGuard  # noqa: E402
from src.override_bridge import (  # noqa: E402
    FileSignalSource, OverrideBridge, PipelineAdapter, SharedStateSource,
    parse_signal_text,
)
from src.topology_manager import (  # noqa: E402
    MapRecognition, MapSwitchWatcher, TopologyManager, fingerprint_path,
    fingerprint_similarity, load_fingerprints, minimap_fingerprint,
    save_fingerprint,
)
from src.topology_recorder import TopologyRecorder  # noqa: E402
from src.minimap_tracker import (  # noqa: E402
    LayerResolver, MinimapTracker, canvas_present, canvas_stats, find_self_dot,
    minimap_roi_points, minimap_roi_report, select_self_dot,
)
from src.map_topology import load_topology, parse_topology  # noqa: E402
from src.monitor import AnomalyMonitor, CrowdGuard, other_player_list  # noqa: E402
from src.monster_state import (  # noqa: E402
    MonsterTracker, count_platform_alive, platform_band,
)
from src.player_lost import PlayerLostTracker  # noqa: E402
from src.stuck_watchdog import StuckWatchdog  # noqa: E402
from src.utils import is_on_same_platform, select_nearest_monster  # noqa: E402

PASS = 0
FAIL = 0
SKIP = 0
PENDING = 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  [OK]   {name}")
    else:
        FAIL += 1
        print(f"  [FAIL] {name}  {detail}")


def skip(name, detail=""):
    """环境不满足的用例（Windows 专属依赖/驱动/真机截图）：不计通过也不算失败。"""
    global SKIP
    SKIP += 1
    print(f"  [SKIP] {name}  {detail}")


def pending(name, detail=""):
    """待真机复核项：既不算通过也不算失败，但汇总里单独计数，避免被当成绿。"""
    global PENDING
    PENDING += 1
    print(f"  [PENDING] {name}  {detail}")


def det(name, cx, cy, w=40, h=60, conf=0.9, cls=2):
    return Detection(cx - w / 2, cy - h / 2, cx + w / 2, cy + h / 2,
                     conf, cls, name)


class Box:
    def __init__(self, cls, conf, xy):
        self.cls = [cls]
        self.conf = [conf]
        self.xyxy = [np.asarray(xy, dtype=float)]


class FakeClock:
    """可手动推进的假时钟，用来卡 1.5s / 8s / 12s 这类边界。"""

    def __init__(self, t=0.0):
        self.t = float(t)

    def __call__(self):
        return self.t

    def set(self, t):
        self.t = float(t)


def make_controller(clock, stub_press=False):
    """造一个不发真实按键的控制器；事件统一记到返回的 list 里。"""
    c = GameController()
    c.clock = clock
    events = []
    c._key_down = lambda k: events.append(("down", k))
    c._key_up = lambda k: events.append(("up", k))
    if stub_press:
        c._press = lambda k: events.append(("press", k))
    return c, events


def presses(events, key):
    return sum(1 for kind, k in events if kind == "press" and k == key)


# ───────────────────────── 原有回归（15 项断言）─────────────────────────

def test_parse_excludes_player():
    print("\n【1】Player 不进入 monster 列表")
    d = YoloDetector.__new__(YoloDetector)
    d._name_by_id = {1: "Ladder", 2: "Mushroom", 4: "Player", 5: "Slime"}
    d.player_ids = {4}
    d.monster_ids = {2, 5}
    d.ladder_ids = {1}

    boxes = [Box(4, 0.9, [1, 2, 41, 62]),
             Box(2, 0.8, [100, 2, 140, 62]),
             Box(5, 0.7, [200, 2, 240, 62])]
    results = [types.SimpleNamespace(boxes=boxes)]
    frame = d._parse(results, 640, 480)
    check("players=1", len(frame.players) == 1, f"{frame.players}")
    check("monsters=2 且只有怪",
          len(frame.monsters) == 2 and all(m.name != "Player"
                                           for m in frame.monsters),
          f"{frame.monsters}")


def test_select_player():
    print("\n【2】多个 Player 选自己的角色")
    d = YoloDetector.__new__(YoloDetector)
    frame = FrameDetections(width=1000, height=600)
    own = det("Player", 500, 420, 60, 90, 0.8, 4)
    other = det("Player", 900, 120, 60, 90, 0.95, 4)
    frame.players = [other, own]
    p = d.select_player(frame)
    check("选中锚点附近的自己", p is own, f"{p}")
    # 跟踪：上一帧在 (500,420)，另一个 Player 更近锚点也不能抢
    d2 = YoloDetector.__new__(YoloDetector)
    frame2 = FrameDetections(width=1000, height=600)
    frame2.players = [det("Player", 510, 425, 60, 90, 0.6, 4),
                      det("Player", 500, 420, 60, 90, 0.9, 4)]
    p2 = d2.select_player(frame2, last_player=own)
    check("按上一帧位置连续跟踪", p2 is not None
          and abs(p2.center[0] - 500) < 1, f"{p2}")


def test_nearest_target():
    print("\n【3】最近目标/同层/迟滞")
    player = det("Player", 500, 400, 50, 80, 0.9, 4)
    near = det("Mushroom", 620, 400, 40, 60, 0.9, 2)
    far = det("Pig", 900, 400, 40, 60, 0.9, 3)
    above = det("Slime", 510, 250, 40, 60, 0.9, 5)
    t, dist = select_nearest_monster([far, near, above], player)
    check("选最近同层怪", t is near and dist is not None, f"{t}")
    check("异层不抢同层", t is not above, f"{t}")

    # 当前目标是 near；far 更远，不应切换
    t2, _ = select_nearest_monster([far, near], player, current_target=near)
    check("当前目标不被远处目标抢走", t2 is near, f"{t2}")

    # 异层高差过大 → 过滤
    player2 = det("Player", 500, 400, 50, 80, 0.9, 4)
    very_high = det("Snail", 500, 100, 40, 60, 0.9, 6)
    t3, _ = select_nearest_monster([very_high], player2)
    check("高差 > TARGET_MAX_VERTICAL 不选", t3 is None, f"{t3}")

    check("同层判断用脚底", is_on_same_platform(
        det("Player", 100, 100, 50, 80), det("Mushroom", 300, 100, 40, 60)))

    # 下方异层默认不选（防止跳下平台）
    below = det("Snail", 500, 520, 40, 60, 0.9, 6)
    t4, _ = select_nearest_monster([below], player)
    check("下方异层默认不选", t4 is None, f"{t4}")


def test_controller():
    print("\n【4】控制器非阻塞/攻击/释放")
    c = GameController()
    events = []
    c._key_down = lambda k: events.append(("down", k))
    c._key_up = lambda k: events.append(("up", k))
    c._press = lambda k: events.append(("press", k))
    player = det("Player", 500, 400, 50, 80, 0.9, 4)
    target = det("Mushroom", 800, 400, 40, 60, 0.9, 2)
    c.update_combat(player, target, 300)
    check("远处目标：按住右方向", c.held_dir == "right", f"{c.held_dir}")
    check("没有阻塞 sleep 后松键", ("up", "right") not in events, f"{events[-4:]}")
    target2 = det("Mushroom", 550, 400, 40, 60, 0.9, 2)
    c.update_combat(player, target2, 50)
    check("进入停止半径：松方向", c.held_dir is None, f"{c.held_dir}")
    check("攻击键已发送", any(e == ("press", cfg.KEY_ATTACK) for e in events),
          f"{events}")
    c.release_all()
    check("release_all 后无方向", c.held_dir is None, f"{c.held_dir}")


# ───────────────────────── 本阶段新增 ─────────────────────────

def test_group_attack():
    print("\n【5】群攻阈值边界（周边半径统计）")
    clock = FakeClock(0.0)
    c, events = make_controller(clock, stub_press=True)
    threshold = int(cfg.GROUP_ATTACK_MONSTER_COUNT)

    ok = c.try_attack(threshold - 1)
    got = [k for kind, k in events if kind == "press"][-1]
    check("周边怪数 = N-1 用单攻", ok and got == cfg.KEY_ATTACK, f"{got}")

    clock.set(10.0)
    ok = c.try_attack(threshold)
    got = [k for kind, k in events if kind == "press"][-1]
    check("周边怪数 = N 用群攻", ok and got == cfg.KEY_ATTACK_GROUP, f"{got}")

    # update_combat 也要把群攻阈值透传下去
    clock.set(20.0)
    c2, events2 = make_controller(clock, stub_press=True)
    player = det("Player", 500, 400, 50, 80, 0.9, 4)
    target = det("Mushroom", 600, 400, 40, 60, 0.9, 2)
    c2.update_combat(player, target, 100, monster_count=threshold)
    check("update_combat 够数发群攻键",
          presses(events2, cfg.KEY_ATTACK_GROUP) == 1, f"{events2}")

    # 运行时通过 cfg 覆盖键位（config_custom.yaml 外置键位依赖这条）应立即生效
    restore_key = _with_cfg(KEY_ATTACK="u")
    try:
        clock.set(30.0)
        c4, events4 = make_controller(clock, stub_press=True)
        c4.try_attack(0)
        check("运行时覆盖 cfg.KEY_ATTACK 即时生效",
              presses(events4, "u") == 1, f"{events4}")
    finally:
        restore_key()

    # “周边”只数半径内的怪，不是全屏怪数
    clock.set(100.0)
    c3, _ = make_controller(clock, stub_press=True)
    fsm = CombatFSM(c3, clock=clock, rng=random.Random(0))
    near = det("Mushroom", 500 + int(cfg.GROUP_ATTACK_RADIUS) - 5, 400)
    far = det("Mushroom", 1330, 400)
    fsm.update(player, [near, far], [], now=100.0, frame_width=1366)
    check("周边怪数按半径统计（全屏 2 只只算 1 只）",
          fsm.nearby_count == 1, f"{fsm.nearby_count}")


def test_buff_cooldown():
    print("\n【6】Buff 冷却（同一 Buff 不重复按）")
    specs = [{"key": "5", "cooldown": 10.0},
             {"key": "6", "cooldown": 20.0},
             {"key": "5", "cooldown": 1.0}]
    scheduler = BuffScheduler(specs)
    check("重复 Buff 键只保留一条", len(scheduler.specs) == 2,
          f"{scheduler.specs}")
    check("初始时全部到点", set(scheduler.due(0.0)) == {"5", "6"},
          f"{scheduler.due(0.0)}")
    scheduler.mark("5", 0.0)
    scheduler.mark("6", 0.0)
    check("冷却内不重复补", scheduler.due(9.9) == [], f"{scheduler.due(9.9)}")
    check("到点只补该补的那一个", scheduler.due(10.0) == ["5"],
          f"{scheduler.due(10.0)}")
    check("另一个 Buff 未到点不按", "6" not in scheduler.due(19.9),
          f"{scheduler.due(19.9)}")

    old = cfg.BUFF_SKILLS
    cfg.BUFF_SKILLS = [{"key": "5", "cooldown": 30.0}]
    try:
        clock = FakeClock(0.0)
        c, events = make_controller(clock, stub_press=True)
        c.last_jump_time = -10.0     # 假时钟从 0 起，避免“起跳窗口”挡住踩稳判定
        fsm = CombatFSM(c, clock=clock, rng=random.Random(0))
        player = det("Player", 500, 400, 50, 80, 0.9, 4)
        # 第五阶段起 Buff 只在“踩稳平台”时补：先给一帧让 steady 成立
        clock.set(-1.0)
        fsm.update(player, [], [], now=-1.0, frame_width=1366)
        for t in (0.0, 0.5, 1.0, 2.0):
            clock.set(t)
            fsm.update(player, [], [], now=t, frame_width=1366)
        check("状态机到点补 Buff 且不重复按",
              presses(events, "5") == 1, f"{events}")
        clock.set(30.0)
        fsm.update(player, [], [], now=30.0, frame_width=1366)
        check("冷却结束后会再补一次", presses(events, "5") == 2, f"{events}")
    finally:
        cfg.BUFF_SKILLS = old


def test_pickup():
    print("\n【7】拾取节奏（间隔 / 不打断攻击）")
    clock = FakeClock(0.0)
    c, events = make_controller(clock, stub_press=True)
    c.last_jump_time = -10.0         # 同上：假时钟 0 点不算“刚起跳”
    fsm = CombatFSM(c, clock=clock, rng=random.Random(0))
    player = det("Player", 500, 400, 50, 80, 0.9, 4)
    clock.set(-1.0)
    fsm.update(player, [], [], now=-1.0, frame_width=1366)
    clock.set(0.0)
    fsm.update(player, [], [], now=0.0, frame_width=1366)
    check("无目标时可以拾取", presses(events, cfg.KEY_PICKUP) == 1, f"{events}")
    clock.set(0.1)
    fsm.update(player, [], [], now=0.1, frame_width=1366)
    check("拾取间隔内不重复按", presses(events, cfg.KEY_PICKUP) == 1,
          f"{events}")
    clock.set(float(cfg.PICKUP_INTERVAL) + 0.01)
    fsm.update(player, [], [], now=float(cfg.PICKUP_INTERVAL) + 0.01,
               frame_width=1366)
    check("间隔到点再次拾取", presses(events, cfg.KEY_PICKUP) == 2, f"{events}")

    # 攻击冷却还在进行中的帧（间隔已到）→ 属于“攻击间隙”，可以拾取
    clock = FakeClock(0.0)
    c2, events2 = make_controller(clock, stub_press=True)
    c2.last_jump_time = -10.0
    fsm2 = CombatFSM(c2, clock=clock, rng=random.Random(0))
    mob = det("Mushroom", 600, 400, 40, 60, 0.9, 2)
    atk_t = float(cfg.PICKUP_INTERVAL) + 0.01
    clock.set(0.0)
    fsm2.update(player, [], [], now=0.0, frame_width=1366)   # 让 steady 成立
    clock.set(atk_t)
    fsm2.update(player, [mob], [], now=atk_t, frame_width=1366)
    check("攻击帧不插拾取",
          presses(events2, cfg.KEY_ATTACK) == 1
          and presses(events2, cfg.KEY_PICKUP) == 0, f"{events2}")
    gap_t = atk_t + 0.01
    clock.set(gap_t)
    fsm2.update(player, [mob], [], now=gap_t, frame_width=1366)
    check("攻击间隙允许拾取", presses(events2, cfg.KEY_PICKUP) == 1,
          f"{events2}")


def test_humanize_bounds():
    print("\n【8】拟人化抖动上下界（不是固定周期）")
    lo, hi = cfg.KEY_HOLD_SEC
    holds = [hold_seconds() for _ in range(200)]
    check("按键保持时间在下界之上", all(h >= float(lo) for h in holds),
          f"{min(holds)}")
    check("按键保持时间在上界之内", all(h <= float(hi) for h in holds),
          f"{max(holds)}")
    check("保持时间不是固定值", len({round(h, 6) for h in holds}) > 1)

    base = float(cfg.ATTACK_DELAY)
    spread = float(cfg.ATTACK_COOLDOWN_JITTER)
    delays = [jitter_seconds(base, spread) for _ in range(200)]
    check("攻击冷却不短于基础值", all(d >= base for d in delays), f"{min(delays)}")
    check("攻击冷却不超过基础值+抖动上限",
          all(d <= base + spread for d in delays), f"{max(delays)}")
    check("攻击冷却不是固定周期", len({round(d, 6) for d in delays}) > 1)

    old = cfg.JITTER_DISTRIBUTION
    cfg.JITTER_DISTRIBUTION = "normal"
    try:
        normal = [jitter_seconds(base, spread) for _ in range(200)]
        check("正态抖动同样截断在上下界",
              all(base <= d <= base + spread for d in normal),
              f"{min(normal)}~{max(normal)}")
    finally:
        cfg.JITTER_DISTRIBUTION = old

    # 实际按键为非阻塞：按下后不松，靠 tick() 到点释放
    clock = FakeClock(5.0)
    c = GameController()
    c.clock = clock
    events = []
    c._key_down = lambda k: events.append(("down", k))
    c._key_up = lambda k: events.append(("up", k))
    c._press("e")
    check("按下后不阻塞等待", ("up", "e") not in events and "e" in c._pending_up,
          f"{events}")
    deadline = c._pending_up["e"]
    check("保持时间在下界之上", deadline - 5.0 >= float(lo) - 1e-9,
          f"{deadline - 5.0}")
    check("保持时间在上界之内", deadline - 5.0 <= float(hi) + 1e-9,
          f"{deadline - 5.0}")
    clock.set(deadline - 1e-6)
    c.tick()
    check("未到点不松键", ("up", "e") not in events, f"{events}")
    clock.set(deadline)
    c.tick()
    check("到点由 tick 松键", events[-1] == ("up", "e"), f"{events}")

    # 攻击/跳跃冷却也带抖动
    clock = FakeClock(0.0)
    c2, _ = make_controller(clock, stub_press=True)
    c2.try_attack(0)
    gap = c2._attack_ready_at
    check("攻击冷却 = ATTACK_DELAY + 抖动",
          base <= gap <= base + spread, f"{gap}")
    check("冷却内不会重复攻击", c2.try_attack(0) is False)
    c2.try_jump(0.0)
    jump_gap = c2._jump_ready_at
    check("跳跃冷却 = JUMP_COOLDOWN + 抖动",
          float(cfg.JUMP_COOLDOWN) <= jump_gap
          <= float(cfg.JUMP_COOLDOWN) + float(cfg.JUMP_COOLDOWN_JITTER),
          f"{jump_gap}")


def test_patrol():
    print("\n【9】无怪 1.5s 触发巡逻 / 梯子尝试换层")
    clock = FakeClock(0.0)
    c, events = make_controller(clock, stub_press=True)
    fsm = CombatFSM(c, clock=clock, rng=random.Random(7))
    player = det("Player", 500, 400, 50, 80, 0.9, 4)

    fsm.update(player, [], [], now=0.0, frame_width=1366)
    check("无怪 0s 原地待机", c.held_dir is None, f"{c.held_dir}")
    clock.set(float(cfg.IDLE_PATROL_SEC) - 0.01)
    fsm.update(player, [], [], now=float(cfg.IDLE_PATROL_SEC) - 0.01,
               frame_width=1366)
    check("无怪 1.49s 仍未巡逻", c.held_dir is None, f"{c.held_dir}")
    clock.set(float(cfg.IDLE_PATROL_SEC) + 0.01)
    fsm.update(player, [], [], now=float(cfg.IDLE_PATROL_SEC) + 0.01,
               frame_width=1366)
    check("超过 1.5s 开始左右巡逻", c.held_dir in ("left", "right"),
          f"{c.held_dir}")
    check("巡逻确实按下方向键",
          any(kind == "down" and k in ("left", "right")
              for kind, k in events), f"{events}")

    # 梯子（第二步）：换层入口只认拓扑 ladder 边的 x，画面梯子框不参与决策
    old_prob = cfg.LADDER_TRY_PROB
    old_topo = cfg.MAP_TOPOLOGY
    cfg.LADDER_TRY_PROB = 1.0
    try:
        cfg.MAP_TOPOLOGY = {
            "platforms": [
                {"platform_id": 1, "y_band": 1004, "x_min": 100, "x_max": 1200},
                {"platform_id": 2, "y_band": 1001, "x_min": 100, "x_max": 1200},
            ],
            "edges": [{"from": 1, "to": 2, "type": "ladder", "x": 505}],
        }
        clock = FakeClock(0.0)
        c2, events2 = make_controller(clock, stub_press=True)
        fsm2 = CombatFSM(c2, clock=clock, rng=random.Random(0))
        # 不传任何梯子框：模型没有梯子类 / 梯子被遮挡都等价于 ladders 为空
        fsm2.update(player, [], [], now=0.0, frame_width=1366,
                    layer_band=1004, layer_source="minimap")
        clock.set(float(cfg.IDLE_PATROL_SEC) + 0.01)
        fsm2.update(player, [], [],
                    now=float(cfg.IDLE_PATROL_SEC) + 0.01, frame_width=1366,
                    layer_band=1004, layer_source="minimap")
        check("巡逻时按拓扑梯子 x 抓梯",
              presses(events2, cfg.KEY_LADDER_GRAB) == 1, f"{events2}")
        clock.set(float(cfg.IDLE_PATROL_SEC) + 1.0)
        fsm2.update(player, [], [],
                    now=float(cfg.IDLE_PATROL_SEC) + 1.0, frame_width=1366,
                    layer_band=1004, layer_source="minimap")
        check("抓梯冷却内不连按",
              presses(events2, cfg.KEY_LADDER_GRAB) == 1, f"{events2}")

        # 拓扑梯子在远处：先朝梯子走，不直接按抓梯
        cfg.MAP_TOPOLOGY = {
            "platforms": [
                {"platform_id": 1, "y_band": 1004, "x_min": 100, "x_max": 1200},
                {"platform_id": 2, "y_band": 1001, "x_min": 100, "x_max": 1200},
            ],
            "edges": [{"from": 1, "to": 2, "type": "ladder", "x": 900}],
        }
        clock = FakeClock(0.0)
        c3, events3 = make_controller(clock, stub_press=False)
        fsm3 = CombatFSM(c3, clock=clock, rng=random.Random(0))
        fsm3.update(player, [], [], now=0.0, frame_width=1366,
                    layer_band=1004, layer_source="minimap")
        clock.set(float(cfg.IDLE_PATROL_SEC) + 0.01)
        fsm3.update(player, [], [],
                    now=float(cfg.IDLE_PATROL_SEC) + 0.01, frame_width=1366,
                    layer_band=1004, layer_source="minimap")
        check("远处拓扑梯子先走向它", c3.held_dir == "right", f"{c3.held_dir}")
        check("没到梯子不抓梯",
              not any(kind == "down" and k == cfg.KEY_LADDER_GRAB
                      for kind, k in events3), f"{events3}")

        # 没有拓扑时只传画面梯子框：既不走过去也不抓梯（不猜梯子位置）
        cfg.MAP_TOPOLOGY = {}
        clock = FakeClock(0.0)
        c5, events5 = make_controller(clock, stub_press=True)
        fsm5 = CombatFSM(c5, clock=clock, rng=random.Random(0))
        box_ladder = det("Ladder", 900, 300, 30, 120, 0.8, 1)
        fsm5.update(player, [], [box_ladder], now=0.0, frame_width=1366)
        clock.set(float(cfg.IDLE_PATROL_SEC) + 0.01)
        fsm5.update(player, [], [box_ladder],
                    now=float(cfg.IDLE_PATROL_SEC) + 0.01, frame_width=1366)
        check("无拓扑时画面梯子框不触发抓梯",
              presses(events5, cfg.KEY_LADDER_GRAB) == 0
              and fsm5._ladder_target is None, f"{events5}")
    finally:
        cfg.LADDER_TRY_PROB = old_prob
        cfg.MAP_TOPOLOGY = old_topo

    # 贴左边缘巡逻要折返向右，避免一直撞墙
    clock = FakeClock(0.0)
    c4, _ = make_controller(clock, stub_press=True)
    fsm4 = CombatFSM(c4, clock=clock, rng=random.Random(1))
    edge_player = det("Player", 30, 400, 50, 80, 0.9, 4)
    fsm4.update(edge_player, [], [], now=0.0, frame_width=1000)
    fsm4.update(edge_player, [], [], now=float(cfg.IDLE_PATROL_SEC) + 0.01,
                frame_width=1000)
    check("贴左边缘折返向右", c4.held_dir == "right", f"{c4.held_dir}")


def test_ladder_exposure():
    print("\n【10】Ladder 单独暴露，不污染 players/monsters")
    d = YoloDetector.__new__(YoloDetector)
    d._name_by_id = {1: "Ladder", 2: "Mushroom", 4: "Player"}
    d.player_ids = {4}
    d.monster_ids = {2}
    d.ladder_ids = {1}
    boxes = [Box(1, 0.8, [300, 100, 330, 260]),
             Box(4, 0.9, [1, 2, 41, 62]),
             Box(2, 0.8, [100, 2, 140, 62])]
    frame = d._parse([types.SimpleNamespace(boxes=boxes)], 640, 480)
    check("ladders=1", len(frame.ladders) == 1, f"{frame.ladders}")
    check("梯子不进 monsters",
          len(frame.monsters) == 1
          and all(m.name != "Ladder" for m in frame.monsters),
          f"{frame.monsters}")
    check("梯子不影响 players 分离", len(frame.players) == 1, f"{frame.players}")
    check("按模型 names 解析 Ladder ID",
          resolve_class_ids({0: "Ground", 1: "Ladder", 2: "Mushroom",
                             4: "Player"}, ("Ladder",), (1,)) == {1})
    check("names 缺失时用 CLASS_LADDER 兜底",
          resolve_class_ids({}, ("Ladder",), (int(cfg.CLASS_LADDER),))
          == {int(cfg.CLASS_LADDER)})


def test_blacklist():
    print("\n【11】同目标超时拉黑 + 过期恢复")
    clock = FakeClock(0.0)
    c, events = make_controller(clock, stub_press=True)
    fsm = CombatFSM(c, clock=clock, rng=random.Random(0))
    player = det("Player", 500, 400, 50, 80, 0.9, 4)
    mob = det("Mushroom", 600, 400, 40, 60, 0.9, 2)

    t = 0.0
    limit = float(cfg.TARGET_LOCK_TIMEOUT)
    while t < limit - 0.2:
        clock.set(t)
        fsm.update(player, [mob], [], now=t, frame_width=1366)
        t += 0.1
    check("锁定未超时不拉黑", len(fsm.blacklist) == 0, f"{len(fsm.blacklist)}")
    check("超时前一直是同一目标", fsm.target is not None)

    clock.set(limit + 0.1)
    fsm.update(player, [mob], [], now=limit + 0.1, frame_width=1366)
    check("超过锁定上限拉黑目标", len(fsm.blacklist) == 1,
          f"{len(fsm.blacklist)}")
    check("拉黑当帧执行跳跃脱困",
          presses(events, cfg.KEY_JUMP) >= 1, f"{events}")

    clock.set(limit + 0.2)
    fsm.update(player, [mob], [], now=limit + 0.2, frame_width=1366)
    check("黑名单内的怪不再被锁定", fsm.target is None, f"{fsm.target}")

    future = limit + float(cfg.TARGET_BLACKLIST_SEC) + 1.0
    clock.set(future)
    fsm.update(player, [mob], [], now=future, frame_width=1366)
    check("黑名单过期后自动恢复",
          len(fsm.blacklist) == 0 and fsm.target is not None,
          f"{len(fsm.blacklist)} / {fsm.target}")


def test_down_jump():
    print("\n【12】安全下跳时序 / 退避")
    clock = FakeClock(0.0)
    c = GameController()
    c.clock = clock
    events = []
    c._key_down = lambda k: events.append(("down", k))
    c._key_up = lambda k: events.append(("up", k))

    ok = c.start_down_jump(0.0)
    check("下跳开始先按下 down",
          ok and events[0] == ("down", cfg.KEY_DOWN), f"{events}")
    hold = float(cfg.DOWN_JUMP_HOLD_SEC)
    total = max(hold + 0.05, float(cfg.DOWN_JUMP_TOTAL_SEC))

    clock.set(hold / 2.0)
    status = c.update_down_jump()
    check("先按住下、还没跳",
          status == "holding"
          and not any(k == cfg.KEY_JUMP for _, k in events), f"{status} {events}")

    clock.set(hold)
    status = c.update_down_jump()
    check("按住够久才点跳",
          status == "jumping" and ("down", cfg.KEY_JUMP) in events,
          f"{status} {events}")

    clock.set(total - 0.01)
    status = c.update_down_jump()
    check("总时长没到不松下键",
          ("up", cfg.KEY_DOWN) not in events, f"{status} {events}")

    clock.set(total + 0.001)
    status = c.update_down_jump()
    check("到总时长松手下键", status == "done"
          and events[-1] == ("up", cfg.KEY_DOWN), f"{status} {events}")
    check("冷却内不能连发第二次下跳", c.start_down_jump() is False)

    # 超时路径：不完成时序就松键 + 退避
    clock.set(total + float(cfg.DOWN_JUMP_COOLDOWN) + 5.0)
    ok = c.start_down_jump()
    check("冷却结束可以再次下跳", ok and c.down_jump_active(), f"{ok}")
    timeout_at = clock.t + float(cfg.DOWN_JUMP_TIMEOUT) + 0.01
    clock.set(timeout_at)
    status = c.update_down_jump()
    check("超时会松开下键", status == "timeout"
          and events[-1] == ("up", cfg.KEY_DOWN), f"{status} {events}")
    check("超时后退避期内不可重发", c.start_down_jump() is False)

    # 状态机：ALLOW_BELOW_LAYER_TARGET=True 时对下方目标走安全下跳
    old = cfg.ALLOW_BELOW_LAYER_TARGET
    cfg.ALLOW_BELOW_LAYER_TARGET = True
    try:
        clock2 = FakeClock(0.0)
        c2, events2 = make_controller(clock2, stub_press=False)
        fsm = CombatFSM(c2, clock=clock2, rng=random.Random(0))
        player = det("Player", 500, 400, 50, 80, 0.9, 4)
        below = det("Snail", 500, 520, 40, 60, 0.9, 6)
        fsm.update(player, [below], [], now=0.0, frame_width=1366)
        check("允许下方目标时选中并开始下跳",
              fsm.target is below and fsm.state == "downjump"
              and any(k == cfg.KEY_DOWN for _, k in events2),
              f"{fsm.state} {events2}")
        clock2.set(hold)
        fsm.update(player, [below], [], now=hold, frame_width=1366)
        check("状态机按时间补跳",
              any(k == cfg.KEY_JUMP for _, k in events2), f"{events2}")
    finally:
        cfg.ALLOW_BELOW_LAYER_TARGET = old


def test_crowd_guard():
    print("\n【13】路人/抢图保护")
    other = det("Player", 800, 400, 60, 90, 0.9, 4)
    notes = []
    guard = CrowdGuard(notifier=lambda n=1: notes.append(n))
    trigger = float(cfg.CROWD_TRIGGER_SEC)

    check("没路人时不触发", guard.update(0.0, []) is False)
    guard.update(0.0, [other])
    check("刚出现未到阈值不触发",
          guard.update(trigger - 0.01, [other]) is False)
    guard.update(trigger + 0.01, [other])
    check("持续超过阈值触发保护", guard.active and guard.just_triggered)
    check("触发时响铃提醒", len(notes) == 1, f"{notes}")
    guard.update(trigger + 0.02, [other])
    check("响铃有最小间隔", len(notes) == 1, f"{notes}")

    clear = float(cfg.CROWD_CLEAR_SEC)
    guard.update(trigger + 0.1, [])
    check("路人刚离开不立即解除", guard.active)
    guard.update(trigger + clear - 0.1, [])
    check("未到解除时长仍保护", guard.active)
    guard.update(trigger + clear + 0.1, [])
    check("消失够久才解除", (not guard.active) and guard.just_cleared)

    # 短暂漏检不算离开：0.3s 漏检后仍在同一次计时里
    guard2 = CrowdGuard(notifier=lambda n=1: None)
    guard2.update(0.0, [other])
    guard2.update(0.3, [])
    guard2.update(0.6, [other])
    guard2.update(8.0, [other])
    check("短漏检不重置计时", guard2.active)

    # 真正离开超过宽限 → 重新计时
    guard3 = CrowdGuard(notifier=lambda n=1: None)
    guard3.update(0.0, [other])
    guard3.update(1.0, [])
    guard3.update(2.0, [other])
    guard3.update(9.0, [other])
    check("离开超过宽限会重新计时", guard3.active is False)

    own = det("Player", 500, 400, 50, 80, 0.9, 4)
    left = det("Player", 200, 400, 60, 90, 0.9, 4)
    right = det("Player", 800, 400, 60, 90, 0.9, 4)
    check("路人偏左→向右避让",
          guard.avoid_direction(own, [left], 1000) == "right")
    check("路人偏右→向左避让",
          guard.avoid_direction(own, [right], 1000) == "left")
    same = det("Player", 500, 420, 60, 90, 0.9, 4)
    check("同一水平位置按画面空间选方向",
          guard.avoid_direction(own, [same], 1000) == "left")

    guard4 = CrowdGuard(notifier=lambda n=1: None)
    guard4.update(0.0, [other])
    guard4.update(trigger + 0.01, [other])
    check("pause 动作要求暂停", guard4.pause_requested)

    old_action = cfg.CROWD_ACTION
    cfg.CROWD_ACTION = "alert"
    try:
        guard5 = CrowdGuard(notifier=lambda n=1: None)
        guard5.update(0.0, [other])
        guard5.update(trigger + 0.01, [other])
        check("alert 动作只提醒不暂停",
              guard5.active and not guard5.pause_requested)
    finally:
        cfg.CROWD_ACTION = old_action

    old_enabled = cfg.CROWD_GUARD_ENABLED
    cfg.CROWD_GUARD_ENABLED = False
    try:
        guard6 = CrowdGuard(notifier=lambda n=1: None)
        guard6.update(0.0, [other])
        guard6.update(100.0, [other])
        check("关闭开关后不触发", guard6.active is False)
    finally:
        cfg.CROWD_GUARD_ENABLED = old_enabled


def test_anomaly_monitor():
    print("\n【14】死亡/卡死/采集异常监控")
    sig = tuple([10] * 144)
    invalid_sec = float(cfg.HP_MP_INVALID_SEC)
    notes = []
    mon = AnomalyMonitor(notifier=lambda n=1: notes.append(n))

    check("正常帧无告警", mon.update(0.0, 1.0, 1.0, sig) == [])
    mon.update(0.0, 0.0, 0.0, sig)
    ev = mon.update(invalid_sec - 0.1, 0.0, 0.0, sig)
    check("HP/MP 无效未到时长不报警", ev == [] and not mon.bars_invalid)
    ev = mon.update(invalid_sec + 0.1, 0.0, 0.0, sig)
    check("连续无效超过时长报警",
          len(ev) == 1 and mon.bars_invalid, f"{ev}")
    check("异常时要求暂停并给出原因",
          mon.paused and "HP/MP" in mon.reason_text())
    check("同一异常不重复报", mon.update(4.0, 0.0, 0.0, sig) == [])
    ev = mon.update(4.1, 0.5, 0.6, sig)
    check("读数恢复后自动解除",
          ev == [] and not mon.bars_invalid, f"{ev}")
    check("异常事件触发过响铃", notes == [2], f"{notes}")

    stuck_sec = float(cfg.SCREEN_STUCK_SEC)
    sig_b = tuple([200] * 144)
    mon2 = AnomalyMonitor(notifier=lambda n=1: None)
    mon2.update(0.0, 1.0, 1.0, sig)
    ev = mon2.update(stuck_sec - 0.2, 1.0, 1.0, sig)
    check("画面未到时长不报警", ev == [])
    ev = mon2.update(stuck_sec + 0.1, 1.0, 1.0, sig)
    check("同画面过久报警", len(ev) == 1 and mon2.screen_stuck, f"{ev}")
    ev = mon2.update(stuck_sec + 0.2, 1.0, 1.0, sig_b)
    check("画面变化后自动解除", ev == [] and not mon2.screen_stuck, f"{ev}")
    check("签名平均绝对差计算正确",
          AnomalyMonitor.signature_diff(sig, sig_b) == 190.0)
    check("签名长度不一致视为完全不同",
          AnomalyMonitor.signature_diff((1,), (1, 2)) == float("inf"))

    alert_n = int(cfg.CAPTURE_FAIL_ALERT_COUNT)
    stop_n = int(cfg.CAPTURE_FAIL_STOP_COUNT)
    mon3 = AnomalyMonitor(notifier=lambda n=1: None)
    for _ in range(alert_n - 1):
        mon3.update(0.0, capture_ok=False)
    check("截图失败未到阈值不报警", not mon3.capture_lost)
    ev = mon3.update(0.0, capture_ok=False)
    check("连续截图失败报警", len(ev) == 1 and mon3.capture_lost, f"{ev}")
    for _ in range(stop_n - alert_n):
        mon3.update(0.0, capture_ok=False)
    check("截图长时间失败要求停止", mon3.capture_should_stop())

    infer_n = int(cfg.INFER_ERROR_ALERT_COUNT)
    mon4 = AnomalyMonitor(notifier=lambda n=1: None)
    for _ in range(infer_n - 1):
        mon4.update(0.0, 1.0, 1.0, sig, infer_ok=False)
    check("推理未连续到阈值不报警", not mon4.infer_broken)
    ev = mon4.update(0.0, 1.0, 1.0, sig, infer_ok=False)
    check("推理连续失败报警", len(ev) == 1 and mon4.infer_broken, f"{ev}")
    mon4.update(0.1, 1.0, 1.0, sig, infer_ok=True)
    check("推理恢复后自动解除", not mon4.infer_broken)

    old_enabled = cfg.ANOMALY_ENABLED
    cfg.ANOMALY_ENABLED = False
    try:
        mon5 = AnomalyMonitor(notifier=lambda n=1: None)
        ev = mon5.update(0.0, 0.0, 0.0, sig, capture_ok=False, infer_ok=False)
        check("关闭开关后不报警", ev == [] and not mon5.paused)
    finally:
        cfg.ANOMALY_ENABLED = old_enabled


def test_key_driver():
    print("\n【15】输入后端回退与自定义驱动")

    class RecDriver(KeyDriver):
        name = "unit-test"

        def __init__(self):
            self.events = []
            self.fail_up = False

        def key_down(self, key):
            self.events.append(("down", key))

        def key_up(self, key):
            if self.fail_up:
                raise RuntimeError("boom")
            self.events.append(("up", key))

    rec = RecDriver()
    register_driver("unit-test", lambda: rec)
    check("自定义驱动可注册", create_driver("unit-test") is rec)
    auto = create_driver("auto")
    check("auto 总能拿到可用驱动",
          auto.name in ("interception", "sendinput", "pydirectinput",
                        "pyautogui", "none"), auto.name)
    check("未知驱动名不抛异常", isinstance(create_driver("not-exists"), KeyDriver))
    try:
        KeyDriver().key_down("x")
        base_ok = False
    except NotImplementedError:
        base_ok = True
    check("KeyDriver 是抽象接口", base_ok)

    clock = FakeClock(10.0)
    c = GameController(driver=rec)
    c.clock = clock
    c._press("e")
    check("控制器走自定义驱动按键", ("down", "e") in rec.events, f"{rec.events}")
    deadline = c._pending_up["e"]
    clock.set(deadline)
    c.tick()
    check("tick 到点通过驱动松键", rec.events[-1] == ("up", "e"),
          f"{rec.events}")

    rec.events.clear()
    c.held_dir = "left"
    ok = c.release_all()
    check("release_all 成功返回 True", ok is True)
    check("release_all 兜底抬左右键",
          ("up", "left") in rec.events and ("up", "right") in rec.events,
          f"{rec.events}")
    check("release_all 后无方向", c.held_dir is None)

    rec.fail_up = True
    ok = c.release_all()
    check("驱动抬键失败时返回 False", ok is False and c.held_dir is None)


def test_auto_heal_validity():
    print("\n【16】危血补药与 bars_valid")
    clock = FakeClock(0.0)
    c, events = make_controller(clock, stub_press=True)

    c.auto_heal(0.004, 0.9, last_heal_time=-1.0, bars_valid=True)
    check("读数可信时极低血量也补", presses(events, cfg.KEY_HEAL) == 1,
          f"{events}")
    events.clear()
    c.auto_heal(0.0, 0.0, last_heal_time=-1.0, bars_valid=True)
    check("读数为 0 不当作真没血", presses(events, cfg.KEY_HEAL) == 0)
    events.clear()
    c.auto_heal(0.1, 0.1, last_heal_time=-1.0, bars_valid=False)
    check("读数不可信时完全不补药", events == [], f"{events}")
    events.clear()
    c.auto_heal(0.004, 0.9, last_heal_time=-1.0)
    check("旧行为仍被 POTION_MIN_VALID 挡住",
          presses(events, cfg.KEY_HEAL) == 0)


def test_fsm_suspend():
    print("\n【17】异常暂停冻结状态机")
    clock = FakeClock(0.0)
    c, _ = make_controller(clock, stub_press=True)
    fsm = CombatFSM(c, clock=clock, rng=random.Random(0))
    player = det("Player", 500, 400, 50, 80, 0.9, 4)
    mob = det("Mushroom", 600, 400, 40, 60, 0.9, 2)

    fsm.update(player, [mob], [], now=0.0, frame_width=1366)
    check("暂停前有锁定目标", fsm.target is not None)
    action = fsm.suspend(0.1, "测试暂停")
    check("暂停后松方向并清目标", c.held_dir is None and fsm.target is None)
    check("暂停状态与原因可见", fsm.state == "paused" and "测试暂停" in action,
          f"{fsm.state} {action}")

    fsm.update(player, [], [], now=0.2, frame_width=1366)
    check("恢复后先待机不立刻巡逻", c.held_dir is None, f"{c.held_dir}")
    fsm.update(player, [], [],
               now=0.1 + float(cfg.IDLE_PATROL_SEC) + 0.1, frame_width=1366)
    check("恢复后巡逻计时重新开始", c.held_dir in ("left", "right"),
          f"{c.held_dir}")


def mob_at(cx, feet=430, w=40, h=60, name="Mushroom"):
    """按脚底 y 造一个怪物框，方便平台/同层相关用例。"""
    return Detection(cx - w / 2, feet - h, cx + w / 2, feet,
                     0.9, 2, name)


def test_monster_hp_logic():
    print("\n【18】怪物血条 ROI / 比例计算")
    box = Detection(100, 100, 140, 160, 0.9, 2, "Mushroom")
    roi = monster_hp_roi(box, 640, 480)
    check("ROI 在框顶上方按偏移/高度/扩宽裁剪",
          roi == (90, 74, 150, 82), f"{roi}")
    check("ROI 越出画面顶部返回 None",
          monster_hp_roi(Detection(100, 5, 140, 60, 0.9, 2, "Mushroom"),
                         640, 480) is None)
    check("比例 = 着色宽 / 血条满宽",
          hp_ratio_from_width(30, 60) == 0.5)
    check("比例上限夹到 1.0", hp_ratio_from_width(90, 60) == 1.0)
    check("非法满宽返回 None", hp_ratio_from_width(10, 0) is None)
    check("将死阈值边界",
          is_dying_ratio(0.03) and not is_dying_ratio(0.031)
          and not is_dying_ratio(None))

    outcome = MonsterHPBarDetector().detect(None, box)
    check("无图像/无 cv2 时 valid=False 且比例 None",
          outcome["valid"] is False and outcome["hp_ratio"] is None
          and outcome["error"] in ("no_cv2", "disabled"), f"{outcome}")
    batch = MonsterHPBarDetector().detect_batch(None, [box, box])
    check("批量检测与怪物列表对齐", len(batch) == 2)


def test_monster_tracker():
    print("\n【19】结构化目标：平滑 / 将死 / 平台统计")
    tracker = MonsterTracker()
    mob = mob_at(600, feet=430)
    sample = {"has_hp_bar": True, "hp_ratio": 0.80,
              "valid": True, "error": ""}

    tracker.update([mob], now=0.0, hp_samples=[sample])
    check("写回 track_id/显血/比例",
          mob.track_id > 0 and mob.has_hp_bar and abs(mob.hp_ratio - 0.8) < 1e-6,
          f"{mob.track_id} {mob.hp_ratio}")
    tracker.update([mob], now=0.07,
                   hp_samples=[dict(sample, hp_ratio=0.20)])
    check("单帧遮挡被平滑掉", mob.hp_ratio >= 0.5, f"{mob.hp_ratio}")
    tracker.update([mob], now=0.14,
                   hp_samples=[dict(sample, hp_ratio=0.79)])
    check("中位数平滑取回正常值",
          abs(mob.hp_ratio - 0.79) < 1e-6, f"{mob.hp_ratio}")

    track_id = mob.track_id
    moved = mob_at(605, feet=430)
    tracker.update([moved], now=0.21, hp_samples=[dict(sample, hp_ratio=0.79)])
    check("跨帧同一只怪 track_id 稳定", moved.track_id == track_id,
          f"{moved.track_id} vs {track_id}")

    tracker.update([mob], now=0.3, hp_samples=[
        {"has_hp_bar": False, "hp_ratio": None, "valid": False, "error": ""}])
    check("未显血记约定 1.0 但标记未显血",
          mob.hp_ratio == 1.0 and mob.has_hp_bar is False)
    tracker.update([mob], now=0.4, hp_samples=[
        {"has_hp_bar": False, "hp_ratio": None, "valid": False,
         "error": "bad_roi"}])
    check("检测失败时比例为 None（不冒充满血）", mob.hp_ratio is None)

    low = {"has_hp_bar": True, "hp_ratio": 0.02, "valid": True, "error": ""}
    for t in (1.0, 1.1, 1.2, 1.3):
        tracker.update([mob], now=t, hp_samples=[low])
    check("血条比例低判将死", mob.is_dying)
    check("platform_id 按屏幕带计算",
          mob.platform_id == platform_band(430))
    tracker.update([mob], now=1.4, hp_samples=[
        {"has_hp_bar": False, "hp_ratio": None, "valid": False, "error": ""}])
    check("刚归零消失仍判将死", mob.is_dying)
    tracker.update([mob], now=2.5, hp_samples=[
        {"has_hp_bar": False, "hp_ratio": None, "valid": False, "error": ""}])
    check("超过消失窗口不再判将死", not mob.is_dying)

    player = Detection(475, 360, 525, 440, 0.9, 4, "Player")
    same = mob_at(600, feet=430)
    lower = mob_at(600, feet=620)
    dying_same = mob_at(600, feet=430)
    dying_same.is_dying = True
    check("只统计本平台活怪",
          count_platform_alive([same, lower, dying_same], player, 1366) == 1)

    old_half = cfg.PLATFORM_X_HALF_WIDTH
    cfg.PLATFORM_X_HALF_WIDTH = 100
    try:
        far = mob_at(900, feet=430)
        near = mob_at(550, feet=430)
        check("x 区间外不算本平台",
              count_platform_alive([far], player, 1366) == 0)
        check("x 区间内算本平台",
              count_platform_alive([near], player, 1366) == 1)
    finally:
        cfg.PLATFORM_X_HALF_WIDTH = old_half


def test_platform_switch():
    print("\n【20】满怪防抖换台 / 空中不切台 / 防乒乓")
    clock = FakeClock(0.0)
    c, _ = make_controller(clock, stub_press=True)
    fsm = CombatFSM(c, clock=clock, rng=random.Random(0))
    player = Detection(475, 360, 525, 440, 0.9, 4, "Player")
    mobs = [mob_at(x) for x in (420, 480, 540, 600)]

    fsm.update(player, mobs, [], now=0.0, frame_width=1366)
    check("本平台活怪计数正确", fsm.platform_alive == 4, f"{fsm.platform_alive}")
    fsm.update(player, mobs, [], now=0.7, frame_width=1366)
    fsm.update(player, mobs, [], now=1.3, frame_width=1366)
    fsm.update(player, mobs, [], now=1.54, frame_width=1366)
    check("满怪未满防抖时长不切台", fsm.state != "switch", fsm.state)
    fsm.update(player, mobs, [], now=1.56, frame_width=1366)
    check("满怪持续 0.25s 触发换台", fsm.state == "switch", fsm.state)
    check("换台调用清空路径缓存占位", fsm.path_cache_clears == 1,
          f"{fsm.path_cache_clears}")
    band_old = platform_band(440)
    check("原平台记录避让冷却", fsm.platform_avoided(band_old, 1.56))

    # 换到新平台（脚底 560）：结束换台，但全局冷却内不许乒乓
    player2 = Detection(475, 480, 525, 560, 0.9, 4, "Player")
    mobs2 = [mob_at(x, feet=550) for x in (420, 480, 540, 600)]
    fsm.update(player2, mobs2, [], now=2.0, frame_width=1366)
    check("已换层结束换台动作", fsm.state != "switch", fsm.state)
    fsm.update(player2, mobs2, [], now=3.0, frame_width=1366)
    check("新平台满怪但冷却内不乒乓",
          fsm.state != "switch" and fsm.path_cache_clears == 1, fsm.state)

    fsm.update(player, mobs, [], now=20.0, frame_width=1366)
    check("避让冷却内回原平台不切台", fsm.state != "switch", fsm.state)
    fsm.update(player, mobs, [], now=21.0, frame_width=1366)
    fsm.update(player, mobs, [], now=21.6, frame_width=1366)
    fsm.update(player, mobs, [], now=21.9, frame_width=1366)
    check("冷却结束后可再次换台", fsm.state == "switch", fsm.state)

    # 空中/跳跃：脚底持续升降时禁止切台
    clock2 = FakeClock(0.0)
    c2, _ = make_controller(clock2, stub_press=True)
    fsm2 = CombatFSM(c2, clock=clock2, rng=random.Random(0))
    for t, feet in ((0.0, 440), (0.3, 452), (0.6, 440), (0.9, 452),
                    (1.2, 440), (1.5, 452), (1.8, 440)):
        airborne = Detection(475, feet - 80, 525, feet, 0.9, 4, "Player")
        fsm2.update(airborne, mobs, [], now=t, frame_width=1366)
    check("脚底持续升降时不切台", fsm2.state != "switch", fsm2.state)

    clock3 = FakeClock(10.0)
    c3, _ = make_controller(clock3, stub_press=True)
    fsm3 = CombatFSM(c3, clock=clock3, rng=random.Random(0))
    fsm3.update(player, mobs, [], now=10.0, frame_width=1366)
    c3.last_jump_time = 10.65          # 刚起跳：0.05s 前
    fsm3.update(player, mobs, [], now=10.7, frame_width=1366)
    check("跳跃后稳定前不切台",
          not fsm3.steady and fsm3.state != "switch")

    # CrowdGuard/异常暂停时 allow_switch=False：不切台
    clock4 = FakeClock(0.0)
    c4, _ = make_controller(clock4, stub_press=True)
    fsm4 = CombatFSM(c4, clock=clock4, rng=random.Random(0))
    for t in (0.0, 0.7, 1.3, 1.6):
        fsm4.update(player, mobs, [], now=t, frame_width=1366,
                    allow_switch=False)
    check("暂停/异常态禁止换台", fsm4.state != "switch", fsm4.state)
    fsm4.update(player, mobs, [], now=1.9, frame_width=1366,
                allow_switch=True)
    check("解除暂停后按防抖重新计时", fsm4.state != "switch")
    fsm4.update(player, mobs, [], now=2.2, frame_width=1366,
                allow_switch=True)
    check("解除暂停后正常换台", fsm4.state == "switch", fsm4.state)


def test_no_damage_blacklist():
    print("\n【21】打不动拉黑 / 将死过滤")
    clock = FakeClock(0.0)
    c, _ = make_controller(clock, stub_press=True)
    fsm = CombatFSM(c, clock=clock, rng=random.Random(0))
    player = Detection(475, 360, 525, 440, 0.9, 4, "Player")

    mob = mob_at(600)
    mob.has_hp_bar = True
    mob.hp_ratio = 0.8
    for t in (0.0, 1.0, 2.4):
        fsm.update(player, [mob], [], now=t, frame_width=1366)
    check("未到 2.5s 不拉黑", len(fsm.blacklist) == 0)
    fsm.update(player, [mob], [], now=2.6, frame_width=1366)
    check("2.5s 血条完全没降 → 拉黑",
          len(fsm.blacklist) == 1 and fsm.state == "no_damage",
          f"{len(fsm.blacklist)} {fsm.state}")
    check("拉黑后当帧丢弃目标", fsm.target is None)

    clock2 = FakeClock(0.0)
    c2, _ = make_controller(clock2, stub_press=True)
    fsm2 = CombatFSM(c2, clock=clock2, rng=random.Random(0))
    mob2 = mob_at(600)
    mob2.has_hp_bar = True
    mob2.hp_ratio = 0.8
    fsm2.update(player, [mob2], [], now=0.0, frame_width=1366)
    mob2.hp_ratio = 0.5
    fsm2.update(player, [mob2], [], now=1.5, frame_width=1366)
    mob2.hp_ratio = 0.4
    fsm2.update(player, [mob2], [], now=2.6, frame_width=1366)
    check("血条在下降就不拉黑", len(fsm2.blacklist) == 0,
          f"{len(fsm2.blacklist)}")

    clock3 = FakeClock(0.0)
    c3, _ = make_controller(clock3, stub_press=True)
    fsm3 = CombatFSM(c3, clock=clock3, rng=random.Random(0))
    mob3 = mob_at(600)      # 未显血：has_hp_bar=False, hp_ratio=None
    for t in (0.0, 1.5, 3.0):
        fsm3.update(player, [mob3], [], now=t, frame_width=1366)
    check("未显血目标不做打不动判定", len(fsm3.blacklist) == 0)

    clock4 = FakeClock(0.0)
    c4, _ = make_controller(clock4, stub_press=True)
    fsm4 = CombatFSM(c4, clock=clock4, rng=random.Random(0))
    dead = mob_at(600)
    dead.is_dying = True
    fsm4.update(player, [dead], [], now=0.0, frame_width=1366)
    check("将死怪不被选为目标", fsm4.target is None, f"{fsm4.target}")
    check("将死怪不计入周边/平台怪数",
          fsm4.nearby_count == 0 and fsm4.platform_alive == 0)


def test_minimap_geometry():
    print("\n【22】小地图 ROI（外框 + 内缩）/ 标记定位")
    outer = minimap_roi_points((480, 640), inset=(0.0, 0.0, 0.0, 0.0))
    roi = minimap_roi_points((480, 640))
    check("非法帧尺寸返回 None", minimap_roi_points((0, 640)) is None)
    # 1366×768 真机帧的固定锚点：内缩后 ROI 必须落在面板内且剥掉标题栏
    full = minimap_roi_points((768, 1366))
    check("1366×768 内缩 ROI 像素值", full == (9, 63, 147, 187), f"{full}")
    check("内缩后仍在面板外框内",
          outer[0] <= roi[0] and outer[1] <= roi[1]
          and roi[2] <= outer[2] and roi[3] <= outer[3], f"{roi} vs {outer}")
    check("上边界剥掉标题栏", roi[1] > outer[1], f"{roi} vs {outer}")
    check("「★新地图」徽标（102..122, 6..17）不在 ROI 内",
          full[1] > 17 and full[0] <= 102 and full[2] >= 122,
          f"{full}")

    # 合成掩码：4 像素黄点 + 1 像素噪点；面积过滤应只留黄点
    mask = [[0] * 12 for _ in range(10)]
    for y in (4, 5):
        for x in (6, 7):
            mask[y][x] = 1
    mask[1][1] = 1
    dot = find_self_dot(mask, min_area=2, max_area=50)
    check("连通域中心 = 黄点重心", dot == (6.5, 4.5), f"{dot}")
    check("面积过小噪点被过滤",
          find_self_dot(mask, min_area=2, max_area=50) == (6.5, 4.5))

    mask2 = [[0] * 12 for _ in range(10)]
    for y in (2, 3):
        for x in (2, 3):
            mask2[y][x] = 1
    for y in (7, 8):
        for x in (9, 10):
            mask2[y][x] = 1
    check("多黄点时优先离上一帧最近的",
          find_self_dot(mask2, min_area=2, max_area=50,
                        prefer=(2.0, 2.0)) == (2.5, 2.5))
    fallback = find_self_dot(mask2, min_area=2, max_area=50,
                             prefer=(50.0, 50.0), match_radius=5.0)
    check("超出匹配半径时按面积回退",
          fallback in ((2.5, 2.5), (9.5, 7.5)), f"{fallback}")

    old_enabled = cfg.MINIMAP_ENABLED
    cfg.MINIMAP_ENABLED = False
    try:
        snap = MinimapTracker().update(None, now=0.0)
        check("关闭小地图时 valid=False",
              snap["valid"] is False and snap["error"] == "disabled", f"{snap}")
    finally:
        cfg.MINIMAP_ENABLED = old_enabled
    snap = MinimapTracker().update(None, now=1.0)
    check("无 cv2/无图像时不崩且 valid=False",
          snap["valid"] is False
          and snap["error"] in ("no_cv2", "no_image"), f"{snap}")


def test_minimap_layer_resolver():
    print("\n【23】分层基准：小地图优先 / 失效回退 / 丢失容错")
    resolver = LayerResolver()
    band, source = resolver.band(440.0)
    check("小地图无效时回退屏幕带号",
          source == "screen" and band == platform_band(440.0),
          f"{band} {source}")

    mm = resolver.minimap
    mm.valid = True
    mm.fresh = True
    mm.stale = False
    mm.point = (20.0, 20.0)
    band, source = resolver.band(440.0)
    expect = (int(cfg.MINIMAP_LAYER_KEY_OFFSET)
              + int(20 // float(cfg.MINIMAP_LAYER_BAND_PX)))
    check("小地图有效时按 my 分层",
          source == "minimap" and band == expect, f"{band} {expect}")
    check("小地图层 key 与屏幕带号不撞车",
          band >= int(cfg.MINIMAP_LAYER_KEY_OFFSET))

    old_source = cfg.PLATFORM_LAYER_SOURCE
    cfg.PLATFORM_LAYER_SOURCE = "screen"
    try:
        band, source = resolver.band(440.0)
        check("强制 screen 时忽略小地图",
              source == "screen" and band == platform_band(440.0))
    finally:
        cfg.PLATFORM_LAYER_SOURCE = old_source

    old_interval = cfg.MINIMAP_INTERVAL_SEC
    cfg.MINIMAP_INTERVAL_SEC = 0.0
    try:
        tracker = MinimapTracker()
        tracker.valid = True
        tracker.point = (10.0, 30.0)
        tracker.last_valid_at = 100.0
        snap = tracker.update(None, now=100.5)
        check("短暂丢失沿用最后位置（丢失容错）",
              snap["valid"] and snap["stale"]
              and snap["point"] == (10.0, 30.0), f"{snap}")
        snap = tracker.update(None, now=102.0)
        check("超过容错窗口判定失效并回退",
              snap["valid"] is False and snap["point"] is None, f"{snap}")
    finally:
        cfg.MINIMAP_INTERVAL_SEC = old_interval


def test_layer_freshness():
    print("\n【23b】P0-4 层基准只信 fresh 且非 stale 的小地图点")
    resolver = LayerResolver()
    mm = resolver.minimap
    mm.valid, mm.point = True, (20.0, 20.0)
    mm.fresh, mm.stale = True, False
    band, source = resolver.band(440.0)
    check("fresh 且非 stale 才用 minimap", source == "minimap", f"{source}")

    mm.stale = True
    band, source = resolver.band(440.0)
    check("stale=True 时 source 不得为 minimap",
          source == "screen" and band == platform_band(440.0),
          f"{band} {source}")

    mm.stale, mm.fresh = False, False
    band, source = resolver.band(440.0)
    check("fresh=False 时 source 不得为 minimap",
          source == "screen" and band == platform_band(440.0),
          f"{band} {source}")

    snap = resolver.snapshot()
    check("snapshot 带 fresh/stale/age 字段",
          all(k in snap for k in ("fresh", "stale", "age")), f"{snap}")
    text = minimap_log_text({"fresh": False, "stale": True, "age": 0.4})
    check("标定日志出现 fresh=False 与 age",
          "fresh=False" in text and "stale=True" in text
          and "age=0.4s" in text, text)

    old_interval = cfg.MINIMAP_INTERVAL_SEC
    cfg.MINIMAP_INTERVAL_SEC = 0.0
    try:
        tracker = MinimapTracker()
        tracker.valid, tracker.point = True, (10.0, 30.0)
        tracker.last_valid_at = 100.0
        snap = tracker.update(None, now=100.5)
        check("沿用旧点时 fresh=False 且 age>0",
              snap["stale"] and snap["fresh"] is False
              and snap["age"] is not None and snap["age"] >= 0.4,
              f"{snap}")
        resolver2 = LayerResolver()
        resolver2.minimap.valid = True
        resolver2.minimap.point = (10.0, 30.0)
        resolver2.minimap.stale = True
        check("stale 点不参与分层", resolver2.band(440.0)[1] == "screen")
    finally:
        cfg.MINIMAP_INTERVAL_SEC = old_interval


def test_percept_grading():
    print("\n【23c】P0-2 Player 置信度分级：raw / kept / 选点丢弃")
    d = YoloDetector.__new__(YoloDetector)
    d._name_by_id = {1: "Ladder", 2: "Mushroom", 4: "Player"}
    d.player_ids = {4}
    d.monster_ids = {2}
    d.ladder_ids = {1}

    boxes = [Box(4, 0.20, [400, 300, 460, 390]),
             Box(2, 0.50, [600, 300, 640, 360]),
             Box(1, 0.60, [700, 200, 720, 400])]
    frame = d._parse([types.SimpleNamespace(boxes=boxes)], 1366, 768)
    check("Player@0.20 → raw=1 kept=0",
          frame.player_raw == 1 and frame.player_kept == 0,
          f"raw={frame.player_raw} kept={frame.player_kept}")
    check("被置信度过滤的框不进 players",
          len(frame.players) == 0 and frame.player_dropped == 1,
          f"{frame.players}")
    check("Mob@0.5 / Ladder@0.6 仍按类别保留",
          len(frame.monsters) == 1 and len(frame.ladders) == 1,
          f"mobs={len(frame.monsters)} ladders={len(frame.ladders)}")
    text = player_detect_text(frame, "conf")
    check("日志字段齐全（players raw/kept sel）",
          "players raw/kept 1/0" in text and "sel=conf" in text, text)

    # 有框但被 select_player 丢弃：raw==kept，dist 超过锚点半径
    far = d._parse([types.SimpleNamespace(
        boxes=[Box(4, 0.90, [10, 10, 70, 100])])], 1366, 768)
    check("有框但离锚点太远 → 选点返回 None",
          far.player_raw == far.player_kept == 1
          and d.select_player(far) is None,
          f"raw={far.player_raw} kept={far.player_kept}")
    check("选点丢弃时日志能区分过滤问题",
          "sel=drop" in player_detect_text(far, "drop"))


class _FakeLog:
    """收集日志的假 logger，用来断言“未配置钩子不能静默”。"""

    def __init__(self):
        self.warnings = []
        self.infos = []
        self.errors = []

    def warning(self, msg, *args):
        self.warnings.append(msg % args if args else msg)

    def info(self, msg, *args):
        self.infos.append(msg % args if args else msg)

    def error(self, msg, *args):
        self.errors.append(msg % args if args else msg)

    def exception(self, msg, *args):
        self.errors.append(msg % args if args else msg)


def test_player_lost_state_machine():
    print("\n【23f】P0-1 玩家丢失状态机：grace / 局部重试 / lost / 恢复")
    clock = FakeClock(0.0)
    c, _ = make_controller(clock)
    fsm = CombatFSM(c, clock=clock, rng=random.Random(0))
    player = det("Player", 500, 400, 50, 80, 0.9, 4)
    mob = det("Mushroom", 600, 400, 40, 60, 0.9, 2)

    releases = []
    hooks = []
    retries = []
    flags = {"released": False}

    def on_lost(now):
        # 与 main 一致：release_all（不是单发 keyUp）+ FSM suspend
        c.release_all = lambda: (releases.append(now), True)[1]
        c.release_all()
        fsm.suspend(now, "玩家丢失暂停")
        flags["released"] = True

    def retry_detect(roi, conf):
        retries.append((roi, conf))
        return FrameDetections(width=1366, height=768)

    tracker = PlayerLostTracker(
        clock=clock, on_lost=on_lost,
        recover_hook=lambda now: hooks.append(now),
        select_player=lambda frame, last: (frame.players[0]
                                           if frame.players else None))

    def step(t, has_player):
        clock.set(t)
        dets = FrameDetections(
            players=[player] if has_player else [],
            width=1366, height=768,
            player_raw=1 if has_player else 0,
            player_kept=1 if has_player else 0)
        p, pick = tracker.update(dets, t, retry_detect=retry_detect)
        if tracker.state == "lost":
            if not flags["released"]:
                c.release_all()
                flags["released"] = True
            fsm.suspend(t, "玩家丢失暂停")
        else:
            flags["released"] = False
            fsm.update(p, [mob], [], now=t, frame_width=1366)
        return p, pick

    p, pick = step(0.0, True)
    check("t=0 正常选到玩家并进入 combat",
          pick == "ok" and p is player and fsm.state == "combat",
          f"{pick} {fsm.state}")

    p, pick = step(0.4, False)
    check("t=0.4s 仍沿用上一帧位置（carry）",
          p is not None and p.center == player.center and pick == "carry",
          f"{pick} {None if p is None else p.center}")
    check("t=0.4s 状态不是 no_player",
          tracker.state == "grace" and fsm.state != "no_player",
          f"{tracker.state} {fsm.state}")
    check("grace 内不发起局部重试", len(retries) == 0, f"{len(retries)}")

    p, pick = step(0.5, False)
    check("t=0.5s 恰好触发 1 次低阈值重试",
          len(retries) == 1 and pick == "retry", f"{len(retries)} {pick}")
    roi, conf = retries[0]
    check("重试阈值 conf ≤ 0.12", conf <= 0.12, f"{conf}")
    cx, cy = roi[0] + roi[2] / 2.0, roi[1] + roi[3] / 2.0
    check("重试 ROI 以最后位置为中心",
          abs(cx - player.center[0]) <= 2 and abs(cy - player.center[1]) <= 2,
          f"roi={roi} center=({cx:.0f},{cy:.0f})")

    step(0.6, False)
    check("同一 0.5s 窗口内不重复重试（节流生效）",
          len(retries) == 1, f"{len(retries)}")
    step(1.0, False)
    check("跨过节流间隔后再次重试", len(retries) == 2, f"{len(retries)}")

    p, pick = step(2.5, False)
    check("t=2.5s 判 lost 且不再返回玩家位置",
          pick == "lost" and p is None and tracker.state == "lost",
          f"{pick} {tracker.state}")
    check("lost 时 controller.release_all 恰好 1 次",
          len(releases) == 1, f"{len(releases)}")
    check("lost 时恢复钩子恰好 1 次", len(hooks) == 1, f"{len(hooks)}")
    check("lost 时 FSM 进入 suspend", fsm.state == "paused", fsm.state)

    step(2.6, False)
    check("持续丢失不重复触发 release_all / 钩子",
          len(releases) == 1 and len(hooks) == 1,
          f"{len(releases)}/{len(hooks)}")

    p, pick = step(3.0, True)
    check("玩家恢复后状态回到 combat",
          pick == "ok" and p is player and fsm.state == "combat",
          f"{pick} {fsm.state}")
    check("恢复后不重复触发 release_all",
          len(releases) == 1 and len(hooks) == 1,
          f"{len(releases)}/{len(hooks)}")

    p, pick = step(3.2, False)
    check("恢复后再次短暂漏检只回退到 grace，不立刻 lost",
          pick == "carry" and tracker.state == "grace"
          and fsm.state != "paused",
          f"{pick} {tracker.state} {fsm.state}")


def test_player_lost_warning_without_hook():
    print("\n【23g】P0-1 未配置恢复钩子：周期 WARNING，不能静默")
    log = _FakeLog()
    player = det("Player", 500, 400, 50, 80, 0.9, 4)

    tracker = PlayerLostTracker(
        clock=FakeClock(0.0), log=log, on_lost=None, recover_hook=None,
        select_player=lambda frame, last: (frame.players[0]
                                           if frame.players else None))

    def step(t, has_player):
        dets = FrameDetections(
            players=[player] if has_player else [],
            width=1366, height=768)
        return tracker.update(dets, t)

    step(0.0, True)
    step(2.5, False)
    check("判 lost 时立刻有 WARNING（不静默）",
          len(log.warnings) >= 1, f"{log.warnings}")
    first = len(log.warnings)
    step(3.0, False)
    check("未到 5s 间隔不重复刷 WARNING",
          len(log.warnings) == first, f"{len(log.warnings)}")
    step(7.5, False)
    check("超过 5s 后再次 WARNING",
          len(log.warnings) > first, f"{len(log.warnings)}")


def test_player_lost_detector_roi():
    print("\n【23h】P0-1 局部重试推理：ROI 裁剪 + 坐标回映射 + 低阈值")
    d = YoloDetector.__new__(YoloDetector)
    d._name_by_id = {4: "Player"}
    d.player_ids = {4}
    d.monster_ids = set()
    d.ladder_ids = set()
    d.class_filter = [4]
    d.last_frame = FrameDetections()
    calls = []

    class FakeModel:
        def __call__(self, img, **kwargs):
            calls.append((img.shape, kwargs))
            return [types.SimpleNamespace(
                boxes=[Box(4, 0.12, [10, 10, 30, 50])])]

    d.model = FakeModel()
    img = np.zeros((768, 1366, 3), dtype=np.uint8)
    frame = d.detect(img, roi=(329, 304, 342, 192), conf=0.12,
                     player_conf=0.12)
    check("ROI 只送裁剪后的子图", calls and calls[0][0] == (192, 342, 3),
          f"{calls[0][0] if calls else None}")
    check("低阈值 0.12 传给模型", calls and calls[0][1]["conf"] <= 0.12,
          f"{calls[0][1].get('conf') if calls else None}")
    check("Player@0.12 在局部重试里被保留", len(frame.players) == 1,
          f"{len(frame.players)}")
    check("框坐标映射回整帧",
          len(frame.players) == 1
          and abs(frame.players[0].center[0] - 349) <= 0.01
          and abs(frame.players[0].center[1] - 334) <= 0.01,
          f"{frame.players[0].center if frame.players else None}")
    check("整帧宽高恢复（下游无需感知 ROI）",
          frame.width == 1366 and frame.height == 768,
          f"{frame.width}x{frame.height}")

    calls.clear()
    normal = d.detect(img)
    check("常规帧仍按 0.30 过滤 Player",
          normal.player_raw == 1 and normal.player_kept == 0,
          f"raw={normal.player_raw} kept={normal.player_kept}")


def test_minimap_static_ui():
    print("\n【23d】P0-3 连续 K 帧不动的候选点判为 UI 并拉黑")
    old_frames = cfg.MINIMAP_STATIC_UI_FRAMES
    cfg.MINIMAP_STATIC_UI_FRAMES = 3
    try:
        badge = (114.0, 12.0, 40)
        tracker = MinimapTracker()
        now = 0.0
        for i in range(3):
            tracker._update_static_ui(
                [badge, (60.0 + 10.0 * i, 90.0, 20)], now)
            now += 0.1
        blocked = tracker.blacklist_points(now)
        check("静止徽标被拉黑",
              any(abs(p[0] - 114) < 2 and abs(p[1] - 12) < 2 for p in blocked),
              f"{blocked}")
        dot = select_self_dot([badge, (95.0, 90.0, 20)], blacklist=blocked)
        check("选点跳过黑名单里的 UI", dot == (95.0, 90.0), f"{dot}")

    finally:
        cfg.MINIMAP_STATIC_UI_FRAMES = old_frames

    # 下面两条用默认 K：站桩不动 / 慢速移动都不该把自己拉黑
    still = MinimapTracker()
    for i in range(6):
        still._update_static_ui([(80.0, 97.0, 10)], i * 0.1)
    check("整幅静止（角色站桩）不拉黑自己",
          still.blacklist_points(1.0) == [],
          f"{still.blacklist_points(1.0)}")

    walk = MinimapTracker()
    for i in range(12):
        walk._update_static_ui([(20.0 + float(i), 90.0, 10)], i * 0.1)
    check("小地图上 1px/帧 慢走的主角不被拉黑",
          walk.blacklist_points(2.0) == [],
          f"{walk.blacklist_points(2.0)}")

    check("MINIMAP_MATCH_RADIUS 收窄到 20",
          int(cfg.MINIMAP_MATCH_RADIUS) == 20, f"{cfg.MINIMAP_MATCH_RADIUS}")
    cands = [(10.0, 10.0, 30), (10.0, 25.0, 10)]
    check("20px 内就近优先", select_self_dot(cands, prefer=(10.0, 45.0))
          == (10.0, 25.0))
    check("超出匹配半径按面积回退",
          select_self_dot(cands, prefer=(10.0, 45.0), match_radius=19.0)
          == (10.0, 10.0))

    tracker = MinimapTracker()
    tracker.raw = (10.0, 10.0)
    tracker.last_valid_at = 100.0
    check("0.5s 内 prefer 有效", tracker._prefer(100.3) == (10.0, 10.0))
    check("超过 0.5s prefer 失效", tracker._prefer(100.6) is None)


MINIMAP_FIXTURE_DIR = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "fixtures", "minimap")
# 六帧真机调试图（截自 debug_20261216_1514xx_*.png 的左上角小地图区域）。
# 期望值刻意不写死坐标：ROI 已经剥掉标题栏，这里只断言“不会锁在徽标/标题栏、
# 六帧点不恒定”这类结构性质；颜色标定是否命中真角色点单独标 [PENDING]。
MINIMAP_FIXTURE_NAMES = (
    "f1_20261216_151423.png",
    "f2_20261216_151425.png",
    "f3_20261216_151427.png",
    "f4_20261216_151429.png",
    "f5_20261216_151431.png",
    "f6_20261216_151433.png",
)
# 「★新地图」橙色徽标（整帧像素 x1, x2, y1, y2）
MINIMAP_FIXTURE_BADGE = (102, 122, 6, 17)


def _in_badge(point):
    x1, x2, y1, y2 = MINIMAP_FIXTURE_BADGE
    return x1 <= point[0] <= x2 and y1 <= point[1] <= y2


def _load_fixture_frame(cv2, name):
    """调试图只存了左上角（小地图所在）区域，这里还原成 1366×768 整帧。"""
    path = os.path.join(MINIMAP_FIXTURE_DIR, name)
    crop = cv2.imread(path, cv2.IMREAD_COLOR)
    if crop is None:
        return None
    frame = np.zeros((768, 1366, 3), dtype=np.uint8)
    frame[:crop.shape[0], :crop.shape[1]] = crop
    return frame


def test_minimap_fixtures():
    print("\n【23e】P0-3 真机六帧 fixture：不锁标题栏徽标 / 点不恒定")
    try:
        import cv2
    except Exception:                                            # noqa: BLE001
        pending("真机六帧 fixture 校验",
                "当前环境没有 cv2，未能跑")
        return
    if not os.path.isdir(MINIMAP_FIXTURE_DIR):
        pending("真机六帧 fixture 校验",
                f"缺少 fixture 目录 {MINIMAP_FIXTURE_DIR}")
        return

    roi = minimap_roi_points((768, 1366))
    check("ROI 已剥掉标题栏（上边界 > 徽标下沿）",
          roi[1] > MINIMAP_FIXTURE_BADGE[3], f"{roi}")

    points = []
    for name in MINIMAP_FIXTURE_NAMES:
        frame = _load_fixture_frame(cv2, name)
        if frame is None:
            check(f"读取 fixture {name}", False, "cv2.imread 返回 None")
            points.append(None)
            continue
        result = MinimapTracker().detect(frame, now=0.0)
        point = result["point"]
        # 换成整帧坐标，便于和徽标/标题栏比对
        img = None if point is None else (roi[0] + point[0], roi[1] + point[1])
        points.append(img)
        check(f"{name} 不把徽标当角色点",
              img is None or not _in_badge(img), f"{img}")

    got = [p for p in points if p is not None]
    check("六帧都没有落在徽标区域",
          all(not _in_badge(p) for p in got), f"{got}")
    check("检出点都在 ROI 内（y 不小于 ROI 上沿）",
          all(p[1] >= roi[1] for p in got), f"{roi} {got}")

    if len(got) < 2:
        pending("六帧点不恒定",
                f"仅 {len(got)} 帧有候选点，无法判断（点={points}）")
    else:
        distinct = {(round(p[0]), round(p[1])) for p in got}
        check("六帧点不恒定（不是锁在某个 UI 点）",
              len(distinct) > 1, f"{sorted(distinct)}")

    # 颜色标定的有效性不在离线 fixture 上下结论：只如实报出观察到的现象
    top_band = [p for p in got if (p[1] - roi[1]) < 25]
    repeats = {}
    for point in got:
        key = (round(point[0], 1), round(point[1], 1))
        repeats[key] = repeats.get(key, 0) + 1
    stuck = [k for k, n in repeats.items() if n >= 3]
    notes = []
    if not got:
        notes.append("六帧都没有候选点（dot_not_found）")
    if top_band:
        notes.append(f"{len(top_band)}/{len(got)} 帧落在 ROI 顶部 25px"
                     f"（HUD 文本/标题残留）：{sorted(set(top_band))}")
    if stuck:
        notes.append(f"{len(stuck)} 个坐标在 ≥3 帧重复出现（疑似静态地形/图标）：{stuck}")
    if notes:
        pending("黄色 HSV 在六帧真机图上是否命中真角色点",
                "；".join(notes) + "。需关掉 DEBUG_HUD 或换无叠加截图复核")

    # 连续喂六帧：状态机层面不能出现沿用旧点（stale）或把自己拉黑
    old_interval = cfg.MINIMAP_INTERVAL_SEC
    cfg.MINIMAP_INTERVAL_SEC = 0.0
    try:
        tracker = MinimapTracker()
        stale = 0
        for index, name in enumerate(MINIMAP_FIXTURE_NAMES, 1):
            frame = _load_fixture_frame(cv2, name)
            snap = tracker.update(frame, now=index * 0.5)
            stale += 1 if snap["stale"] else 0
        check("连续六帧未进入 stale 沿用旧点", stale == 0, f"stale={stale}")
        check("六帧离线跑不出静态 UI 误拉黑",
              tracker.blacklist_points(tracker._now) == [],
              f"{tracker.blacklist_points(tracker._now)}")
    finally:
        cfg.MINIMAP_INTERVAL_SEC = old_interval


def test_minimap_band_trust():
    print("\n【23i】P0-5 层基准按 age 信任：节流不翻 source / 超窗才失效 / 恢复清历史")
    restore = _with_cfg(MINIMAP_INTERVAL_SEC=0.1, MINIMAP_TRUST_AGE_SEC=0.25,
                        MINIMAP_LOST_TOLERANCE_SEC=1.0,
                        MINIMAP_SMOOTH_FRAMES=5, PLATFORM_LAYER_SOURCE="auto")
    try:
        expect_key = (int(cfg.MINIMAP_LAYER_KEY_OFFSET)
                      + int(60 // float(cfg.MINIMAP_LAYER_BAND_PX)))
        resolver = LayerResolver()
        resolver.minimap.detect = lambda img, now=None: {
            "valid": True, "point": (30.0, 60.0), "error": ""}
        sources, bands = [], []
        for index in range(31):                       # 0.5s @60fps
            resolver.update(None, now=index / 60.0)
            band, source = resolver.band(440.0)
            sources.append(source)
            bands.append(band)
        check("节流帧连续 0.5s source 恒为 minimap（P0）",
              set(sources) == {"minimap"}, f"{sorted(set(sources))}")
        check("节流帧连续 0.5s layer_band 不翻转（P0）",
              len(set(bands)) == 1, f"{sorted(set(bands))}")
        check("节流期间 band 仍是最新小地图层 key",
              bands[0] == expect_key and bands[-1] == expect_key,
              f"{bands[0]} {expect_key}")
        resolver.update(None, now=resolver.minimap._last_detect + 0.02)  # 被节流
        band, source = resolver.band(440.0)
        check("节流帧 fresh=False 也不再翻 source（旧 P0 根因）",
              resolver.minimap.fresh is False and source == "minimap"
              and band == expect_key, f"{resolver.snapshot()}")

        # age 窗口：窗内继续用小地图，超窗才回退
        cfg.MINIMAP_INTERVAL_SEC = 0.0
        state = {"ok": True}

        def fake_detect(img, now=None):
            if state["ok"]:
                return {"valid": True, "point": (30.0, 60.0), "error": ""}
            return {"valid": False, "point": None, "error": "dot_not_found"}

        aged = LayerResolver()
        aged.minimap.detect = fake_detect
        aged.update(None, now=10.0)
        state["ok"] = False
        snap = aged.update(None, now=10.2)
        check("age=0.2 在信任窗内 → 继续用小地图",
              aged.band(440.0) == (expect_key, "minimap"), f"{snap}")
        check("窗内沿用旧点只标 stale（不再被当成不可信）",
              snap["valid"] is True and snap["stale"] is True
              and snap["fresh"] is False, f"{snap}")
        snap = aged.update(None, now=10.3)
        check("age=0.3 超信任窗 → 回退屏幕带号",
              aged.band(440.0) == (platform_band(440.0), "screen"),
              f"{aged.band(440.0)}")
        check("超信任窗但未超丢失容错 → valid 仍 True、stale 仍 True",
              snap["valid"] is True and snap["stale"] is True, f"{snap}")
        snap = aged.update(None, now=11.5)
        check("超过 MINIMAP_LOST_TOLERANCE_SEC 才 valid=False",
              snap["valid"] is False and snap["point"] is None, f"{snap}")

        # 丢失恢复必须清历史：否则新点会和旧点混中位数，层 key 卡在旧层
        plan = {0.0: (10.0, 10.0), 0.1: (10.0, 10.0), 0.2: (10.0, 10.0),
                0.3: None, 0.4: (100.0, 40.0)}

        def stepped_detect(img, now=None):
            point = plan.get(round(float(now), 3))
            if point is None:
                return {"valid": False, "point": None, "error": "dot_not_found"}
            return {"valid": True, "point": point, "error": ""}

        recovered = MinimapTracker()
        recovered.detect = stepped_detect
        for tick in (0.0, 0.1, 0.2, 0.3, 0.4):
            recovered.update(None, now=tick)
        check("丢失恢复后历史已清空，point 直接取新值",
              recovered.point == (100.0, 40.0) and len(recovered._history) == 1,
              f"{recovered.point} {len(recovered._history)}")
        check("恢复帧 layer key 跟随新点，不混旧点",
              recovered.last_band_key
              == int(cfg.MINIMAP_LAYER_KEY_OFFSET)
              + int(40 // float(cfg.MINIMAP_LAYER_BAND_PX)),
              f"{recovered.last_band_key}")

        # 中位数平滑：滞后（单帧新值不改变输出）与满窗挤出最旧值
        med = MinimapTracker()
        med._history.extend([(10.0, 50.0), (10.0, 50.0), (10.0, 50.0),
                             (10.0, 50.0), (10.0, 20.0)])
        check("单帧新值不改变中位数（平滑滞后）",
              med._median() == (10.0, 50.0), f"{med._median()}")
        med2 = MinimapTracker()
        med2._history.extend([(10.0, 10.0), (10.0, 20.0), (10.0, 30.0),
                              (10.0, 40.0), (10.0, 50.0)])
        check("五帧窗口取中间值", med2._median() == (10.0, 30.0),
              f"{med2._median()}")
        med2._history.append((10.0, 60.0))
        check("满窗后新值挤出最旧值（窗口内中位数）",
              med2._median() == (10.0, 40.0), f"{med2._median()}")
        check("平滑窗口容量 = MINIMAP_SMOOTH_FRAMES",
              len(med2._history) == 5, f"{len(med2._history)}")
    finally:
        restore()


def _canvas_sample(light, dark, width=20, height=20):
    """构造 BGR 像素样例：dark 占第 0 行/列（约 10%），其余为 light。"""
    rows = []
    for y in range(height):
        row = []
        for x in range(width):
            row.append(list(dark if (x == 0 or y == 0) else light))
        rows.append(row)
    return rows


def test_minimap_canvas_guard():
    print("\n【23j】P1：画布存在性校验（no_canvas）/ ROI 与分辨率可观测")
    normal = _canvas_sample((200, 200, 200), (20, 20, 20))
    stats = canvas_stats(normal)
    check("正常浅色小地图画布统计可算", stats is not None, f"{stats}")
    check("正常浅色小地图平均亮度达标",
          stats is not None and stats[0] > float(cfg.MINIMAP_CANVAS_MIN_MEAN),
          f"{stats}")
    check("正常浅色小地图暗像素占比达标",
          stats is not None
          and stats[1] >= float(cfg.MINIMAP_CANVAS_DARK_RATIO), f"{stats}")
    check("正常浅色小地图不被画布校验误杀",
          canvas_present(normal) is True)

    # 世界画面样例：亮且几乎没有暗像素（小地图被关后 ROI 里就是这种画面）
    world = [[[80 + (x * 5) % 120, 90 + (y * 7) % 100, 70 + (x + y) % 100]
              for x in range(20)] for y in range(20)]
    world_stats = canvas_stats(world)
    check("世界画面样例暗像素占比极低",
          world_stats is not None
          and world_stats[1] < float(cfg.MINIMAP_CANVAS_DARK_RATIO),
          f"{world_stats}")
    check("世界画面样例被画布校验拒绝", canvas_present(world) is False)
    check("几乎全黑画面被画布校验拒绝",
          canvas_present(_canvas_sample((5, 5, 5), (5, 5, 5))) is False)

    # ROI/分辨率可观测：越界报告 + 告警只打一次
    import src.minimap_tracker as mm_mod
    records = []

    class _RecLogger:
        def warning(self, msg, *args):
            records.append(msg % args if args else msg)

        def info(self, *args, **kwargs):
            pass

    old_logger = mm_mod.logger
    mm_mod.logger = _RecLogger()
    try:
        clamped = minimap_roi_report((200, 320), roi=(0.8, 0.8, 0.5, 0.5))
        check("越界 ROI 被报告为 clamped",
              clamped is not None and clamped["clamped"] is True, f"{clamped}")
        check("越界 ROI 报告保留 raw 与 frame",
              clamped is not None and clamped["raw"] != clamped["roi"]
              and clamped["frame"] == (320, 200), f"{clamped}")
        tracker = MinimapTracker()
        tracker._warn_geometry(clamped)
        tracker._warn_geometry(clamped)
        tracker._warn_geometry(minimap_roi_report((200, 320)))
        tracker._warn_geometry(minimap_roi_report((200, 320)))
        check("ROI 钳制 WARNING 只打一次",
              sum(1 for text in records if "钳制" in text) == 1, f"{records}")
        check("分辨率不符 WARNING 只打一次",
              sum(1 for text in records if "分辨率不符" in text) == 1, f"{records}")
        check("WARNING 文案带 frame/roi 供定位",
              any("frame=320x200" in text for text in records), f"{records}")
        snap = MinimapTracker().snapshot()
        check("snapshot 带 frame/roi_clamped 诊断字段",
              "frame" in snap and "roi_clamped" in snap, f"{sorted(snap)}")

        try:
            import cv2  # noqa: F401
        except Exception:                                        # noqa: BLE001
            skip("画布校验端到端（合成 1366×768 整帧）", "当前环境没有 cv2")
        else:
            bright = np.full((768, 1366, 3), 120, dtype=np.uint8)
            bright[:, :, 0] = 150
            snap = MinimapTracker().update(bright, now=0.0)
            check("世界画面整帧判 no_canvas（不再报 ok）",
                  snap["valid"] is False and snap["error"] == "no_canvas",
                  f"{snap}")
            check("no_canvas 帧仍带画布统计供标定",
                  snap.get("canvas") is not None, f"{snap}")

            canvas = np.full((768, 1366, 3), 50, dtype=np.uint8)
            canvas[63 + 20:63 + 24, 9 + 20:9 + 24] = (0, 255, 255)
            snap = MinimapTracker().update(canvas, now=0.0)
            check("正常暗色画布 + 黄点仍能检出（未被误杀）",
                  snap["valid"] is True and snap["point"] is not None,
                  f"{snap}")

            small = np.full((200, 320, 3), 50, dtype=np.uint8)
            snap = MinimapTracker().update(small, now=0.0)
            check("首帧尺寸写入 snapshot（frame=WxH）",
                  snap["frame"] == (320, 200), f"{snap.get('frame')}")
    finally:
        mm_mod.logger = old_logger


def test_minimap_forced_and_reset():
    print("\n【23k】P1：minimap 强制模式失效可见 / reset() 清干净")
    restore = _with_cfg(PLATFORM_LAYER_SOURCE="minimap",
                        MINIMAP_INTERVAL_SEC=0.1,
                        MINIMAP_TRUST_AGE_SEC=0.25)
    try:
        resolver = LayerResolver()
        band, source = resolver.band(440.0)
        check("强制 minimap 且不可用时不给屏幕带号",
              band is None and source == "minimap", f"{band} {source}")
        snap = resolver.snapshot()
        check("强制 minimap 失效报 valid=False/error=minimap_required",
              snap["valid"] is False and snap["error"] == "minimap_required",
              f"{snap}")
        check("强制 minimap 失效时 source 仍标 minimap（不静默回退）",
              snap["source"] == "minimap", f"{snap}")
        updated = resolver.update(None, now=1.0)
        check("update 快照同样报 minimap_required",
              updated["valid"] is False
              and updated["error"] == "minimap_required", f"{updated}")

        resolver.minimap.valid = True
        resolver.minimap.point = (30.0, 60.0)
        resolver.minimap.fresh = True
        resolver.minimap.stale = False
        expect_key = (int(cfg.MINIMAP_LAYER_KEY_OFFSET)
                      + int(60 // float(cfg.MINIMAP_LAYER_BAND_PX)))
        band, source = resolver.band(440.0)
        check("强制 minimap 且可用时照常用小地图",
              source == "minimap" and band == expect_key, f"{band} {source}")
        check("强制 minimap 可用后快照不再报 minimap_required",
              resolver.snapshot()["error"] != "minimap_required",
              f"{resolver.snapshot()}")

        cfg.PLATFORM_LAYER_SOURCE = "auto"
        check("auto 模式失效仍回退屏幕带号（保持原行为）",
              LayerResolver().band(440.0) == (platform_band(440.0), "screen"))
        cfg.PLATFORM_LAYER_SOURCE = "screen"
        forced_screen = LayerResolver()
        forced_screen.minimap.valid = True
        forced_screen.minimap.point = (30.0, 60.0)
        forced_screen.minimap.fresh = True
        forced_screen.minimap.stale = False
        check("screen 模式强制忽略小地图",
              forced_screen.band(440.0) == (platform_band(440.0), "screen"))
    finally:
        restore()

    tracker = MinimapTracker()
    tracker.point = (10.0, 20.0)
    tracker.raw = (10.0, 20.0)
    tracker.valid = True
    tracker.fresh = True
    tracker.stale = True
    tracker.last_valid_at = 5.0
    tracker.last_band_at = 5.0
    tracker.last_band_key = int(cfg.MINIMAP_LAYER_KEY_OFFSET) + 6
    tracker.ui_blacklist = [(1.0, 2.0, 99.0)]
    tracker._track = [{"x": 1.0, "y": 2.0, "ax": 1.0, "ay": 2.0, "hits": 3}]
    tracker._history.extend([(1.0, 2.0), (3.0, 4.0)])
    tracker._last_detect = 5.0
    snap = tracker.reset()
    check("reset 清 raw/point/last_valid_at/last_band*",
          tracker.raw is None and tracker.point is None
          and tracker.last_valid_at is None and tracker.last_band_at is None
          and tracker.last_band_key is None, f"{snap}")
    check("reset 清平滑历史 / UI 黑名单 / 候选轨迹",
          len(tracker._history) == 0 and tracker.ui_blacklist == []
          and tracker._track == [], f"{snap}")
    check("reset 清节流计时（下一帧必须重新检测）",
          tracker._last_detect == float("-inf"))
    check("reset 后 valid=False 且不能再分层",
          snap["valid"] is False and snap["error"] == "reset"
          and tracker.layer_key() is None, f"{snap}")

    restore_auto = _with_cfg(PLATFORM_LAYER_SOURCE="auto")
    try:
        resolver2 = LayerResolver()
        resolver2.minimap.valid = True
        resolver2.minimap.point = (30.0, 60.0)
        resolver2.minimap.fresh = True
        resolver2.minimap.stale = False
        check("reset 前 auto 模式在用小地图",
              resolver2.band(440.0)[1] == "minimap")
        resolver2.reset()
        check("LayerResolver.reset 后 auto 模式回退屏幕",
              resolver2.band(440.0) == (platform_band(440.0), "screen"),
              f"{resolver2.band(440.0)}")
    finally:
        restore_auto()


def test_minimap_switch_layer():
    print("\n【24】滚屏不打断换台 / 小地图层变化才结束")
    clock = FakeClock(0.0)
    c, _ = make_controller(clock, stub_press=True)
    fsm = CombatFSM(c, clock=clock, rng=random.Random(0))
    player = Detection(475, 360, 525, 440, 0.9, 4, "Player")
    mobs = [mob_at(x) for x in (420, 480, 540, 600)]
    layer = int(cfg.MINIMAP_LAYER_KEY_OFFSET) + 4
    for t in (0.0, 0.7, 1.3, 1.54, 1.56):
        fsm.update(player, mobs, [], now=t, frame_width=1366,
                   layer_band=layer, layer_source="minimap")
    check("小地图层下满怪仍触发换台", fsm.state == "switch", fsm.state)
    check("避让 key 用小地图层而不是屏幕带",
          fsm.platform_avoided(layer, 1.56)
          and not fsm.platform_avoided(platform_band(440), 1.56))

    # 换台途中镜头滚屏：脚底 Y 大幅变化，但小地图层没变 → 不能算换台完成
    scrolled = Detection(475, 640, 525, 720, 0.9, 4, "Player")
    fsm.update(scrolled, mobs, [], now=1.7, frame_width=1366,
               layer_band=layer, layer_source="minimap")
    check("滚屏导致脚底 Y 变化不算换台完成", fsm.state == "switch", fsm.state)

    fsm.update(scrolled, mobs, [], now=1.8, frame_width=1366,
               layer_band=layer + 2, layer_source="minimap")
    check("小地图层变化后结束换台", fsm.state != "switch", fsm.state)

    # 对照：没有小地图（屏幕模式）时，同样的脚底 Y 跳变会被当成换层完成
    clock2 = FakeClock(0.0)
    c2, _ = make_controller(clock2, stub_press=True)
    fsm2 = CombatFSM(c2, clock=clock2, rng=random.Random(0))
    for t in (0.0, 0.7, 1.3, 1.54, 1.56):
        fsm2.update(player, mobs, [], now=t, frame_width=1366)
    check("屏幕模式同样触发换台", fsm2.state == "switch", fsm2.state)
    fsm2.update(scrolled, mobs, [], now=1.7, frame_width=1366)
    check("屏幕模式脚底 Y 变化即结束换台（滚屏误判来源）",
          fsm2.state != "switch", fsm2.state)


def test_dry_run_driver():
    print("\n【25】--dry-run 强制空驱动")
    calls = []

    class ProbeDriver(KeyDriver):
        name = "probe"

        def key_down(self, key):
            calls.append(("down", key))

        def key_up(self, key):
            calls.append(("up", key))

    register_driver("probe", ProbeDriver)
    normal = create_driver("probe")
    normal.key_down("e")
    check("非 dry-run 使用注册驱动", calls == [("down", "e")], f"{calls}")

    dry = create_driver("probe", dry_run=True)
    check("dry-run 强制 NullDriver",
          isinstance(dry, NullDriver) and dry.name == "none")
    dry.key_down("e")
    dry.key_up("e")
    check("dry-run 不再调用真实驱动", calls == [("down", "e")], f"{calls}")

    controller = GameController(driver=dry)
    controller.set_direction("left")
    controller.tick(999.0)
    check("空驱动后端标记为 none", controller.backend == "none")
    check("空驱动下抬键返回成功（不抛异常）", controller.release_all() is True)


def test_topology_parse_and_plan():
    print("\n【26】平台拓扑：解析 / 最短路 / 非法数据保护")
    data = {
        "platforms": [
            {"platform_id": 1, "y_band": 1001, "x_min": 100, "x_max": 1200},
            {"platform_id": 2, "y_band": 1004, "x_min": 50, "x_max": 1300},
            {"platform_id": 3, "y_band": 1007, "x_min": 200, "x_max": 1100},
        ],
        "edges": [
            {"from": 1, "to": 2, "type": "ladder", "x": 640},
            {"from": 2, "to": 3, "type": "drop", "x_min": 900, "x_max": 1020},
            {"from": 1, "to": 3, "type": "bogus", "x": 300},
            {"from": 2, "to": 9, "type": "ladder", "x": 700},
            {"from": 2, "to": 1, "type": "ladder"},
            {"from": 3, "to": 1, "type": "drop", "x_min": 500, "x_max": 400},
        ],
    }
    topo = parse_topology(data, "test")
    check("合法节点/边保留", topo.active and len(topo.platforms) == 3
          and len(topo.edges) == 2,
          f"{len(topo.platforms)}/{len(topo.edges)}")
    check("非法边被丢弃并记录原因", len(topo.errors) == 4, f"{topo.errors}")
    check("node_for 按 layer key 命中", topo.node_for(1004).platform_id == 2)
    check("node_for 屏幕带兜底",
          topo.node_for(9999, feet_y=1004 * 90 + 5).platform_id == 2)

    steps = topo.plan(1, 3)
    check("最短路先爬梯再下跳",
          [s["action"] for s in steps] == ["ladder", "drop"], f"{steps}")
    check("下跳步骤取区间中点",
          abs(steps[1]["x"] - 960.0) < 1e-6, f"{steps}")
    check("不可达返回空", topo.plan(3, 1) == [])
    check("同平台不需要换台", topo.plan(1, 1) == [])

    goal = topo.choose_goal(2, avoid_until={}, now=0.0)
    check("目标平台不会选自己", goal.platform_id in (1, 3), f"{goal}")
    check("受阻平台被排除",
          topo.choose_goal(2, exclude={1: 999.0}, now=0.0).platform_id == 3)

    check("空数据降级为非激活", not parse_topology({}).active)
    bad = load_topology(path="/nonexistent/topo_12345.json")
    check("读文件失败不抛异常且降级", not bad.active and bad.errors)
    example = load_topology(path="map_data/topology_example.json")
    check("随仓库的示例 JSON 可加载",
          example.active and example.get(1) is not None,
          f"{example.errors}")


def test_topology_switch():
    print("\n【27】拓扑换台：规划 → 走梯子 → 抓梯 → 层变化完成")
    old = cfg.MAP_TOPOLOGY
    cfg.MAP_TOPOLOGY = {
        "platforms": [
            {"platform_id": 1, "y_band": 1001, "x_min": 100, "x_max": 1200},
            {"platform_id": 2, "y_band": 1004, "x_min": 60, "x_max": 1300},
        ],
        "edges": [
            {"from": 2, "to": 1, "type": "ladder", "x": 900},
            {"from": 1, "to": 2, "type": "ladder", "x": 900},
        ],
    }
    try:
        clock = FakeClock(0.0)
        c, events = make_controller(clock, stub_press=True)
        c.last_jump_time = -10.0
        fsm = CombatFSM(c, clock=clock, rng=random.Random(0))
        player = det("Player", 400, 400, 50, 80, 0.9, 4)
        mobs = [mob_at(x) for x in (300, 360, 420, 480)]
        for t in (0.0, 0.7, 1.0):
            fsm.update(player, mobs, [], now=t, frame_width=1366,
                       layer_band=1004, layer_source="minimap")
        check("满怪触发拓扑换台", fsm.state == "switch", fsm.state)
        check("规划到目标平台 1", fsm._path_goal == 1 and bool(fsm._path),
              f"{fsm._path_goal} {fsm._path}")
        check("第一段是走到梯子 x=900",
              fsm._path[0]["action"] == "ladder"
              and abs(fsm._path[0]["x"] - 900.0) < 1e-6, f"{fsm._path}")
        check("朝梯子方向走", c.held_dir == "right", f"{c.held_dir}")

        near = det("Player", 900, 400, 50, 80, 0.9, 4)
        fsm.update(near, mobs, [], now=1.2, frame_width=1366,
                   layer_band=1004, layer_source="minimap")
        check("到梯子 x 附近按抓梯",
              presses(events, cfg.KEY_LADDER_GRAB) == 1, f"{events}")
        fsm.update(near, mobs, [], now=1.4, frame_width=1366,
                   layer_band=1004, layer_source="minimap")
        check("抓梯后等待换层不重复按",
              presses(events, cfg.KEY_LADDER_GRAB) == 1)
        fsm.update(near, mobs, [], now=1.6, frame_width=1366,
                   layer_band=1001, layer_source="minimap")
        check("小地图层变化后结束换台", fsm.state != "switch", fsm.state)
        check("完成后路径缓存清空",
              fsm._path == [] and fsm._path_goal is None)
    finally:
        cfg.MAP_TOPOLOGY = old


def test_platform_bounds_guard():
    print("\n【28】平台边界防掉台（巡逻折返 / 追怪刹车 / 避让折返）")
    old = cfg.MAP_TOPOLOGY
    cfg.MAP_TOPOLOGY = {
        "platforms": [
            {"platform_id": 1, "y_band": 1004, "x_min": 300, "x_max": 1000},
        ],
        "edges": [],
    }
    try:
        clock = FakeClock(0.0)
        c, events = make_controller(clock, stub_press=True)
        c.last_jump_time = -10.0
        fsm = CombatFSM(c, clock=clock, rng=random.Random(0))
        right_edge = det("Player", 960, 400, 50, 80, 0.9, 4)
        fsm.update(right_edge, [], [], now=0.0, frame_width=1366,
                   layer_band=1004, layer_source="minimap")
        check("安全区间按边距收缩", fsm.x_bounds == (340.0, 960.0),
              f"{fsm.x_bounds}")
        check("贴右边界时避让折返",
              fsm.safe_direction(right_edge, "right") == "left")
        check("贴左边界时避让折返",
              fsm.safe_direction(det("Player", 340, 400, 50, 80, 0.9, 4),
                                 "left") == "right")
        check("离边界时保持原方向",
              fsm.safe_direction(det("Player", 700, 400, 50, 80, 0.9, 4),
                                 "right") == "right")

        fsm._idle_since = 0.0
        fsm._patrol_dir = "right"
        fsm._patrol_until = 99.0
        fsm._patrol(2.0, right_edge, [], 1366)
        check("巡逻到右边界折返", fsm._patrol_dir == "left", fsm._patrol_dir)

        target = det("Mushroom", 1200, 400, 40, 60, 0.9, 2)
        fsm.update(right_edge, [target], [], now=0.6, frame_width=1366,
                   layer_band=1004, layer_source="minimap")
        check("追怪到平台边界刹车", c.held_dir is None, f"{c.held_dir}")

        fsm2 = CombatFSM(c, clock=clock, rng=random.Random(1))
        fsm2.update(right_edge, [], [], now=0.7, frame_width=1366)
        check("屏幕分层时不启用边界保护", fsm2.x_bounds is None)
    finally:
        cfg.MAP_TOPOLOGY = old


def test_stuck_watchdog():
    print("\n【29】卡死看门狗：无位移 / 爬梯失败 / 连续脱困暂停")
    wd = StuckWatchdog()
    check("首帧只建锚点", wd.update(0.0, (10.0, 20.0))["stuck"] is False)
    check("静止 5s 内不触发", wd.update(5.0, (10.0, 22.0))["stuck"] is False)
    hit = wd.update(5.6, (10.0, 22.0))
    check("静止超过阈值触发脱困",
          hit["stuck"] and hit["severity"] == "soft", f"{hit}")
    check("有明显位移后重置",
          wd.update(6.0, (40.0, 22.0))["stuck"] is False)

    wd2 = StuckWatchdog()
    limit = int(cfg.STUCK_LADDER_FAIL_LIMIT)
    check("爬梯失败未到上限不触发",
          wd2.update(1.0, (0.0, 0.0), ladder_failures=limit - 1)["stuck"]
          is False)
    check("爬梯连续失败触发脱困",
          wd2.update(1.1, (0.0, 0.0), ladder_failures=limit)["stuck"])

    clock = FakeClock(0.0)
    c, events = make_controller(clock, stub_press=True)
    c.last_jump_time = -10.0
    fsm = CombatFSM(c, clock=clock, rng=random.Random(0))
    player = det("Player", 500, 400, 50, 80, 0.9, 4)
    point = (10.0, 20.0)
    for t in (0.0, 5.6):
        fsm.update(player, [], [], now=t, frame_width=1366,
                   minimap_point=point, minimap_valid=True)
    check("小地图无位移触发状态机脱困",
          fsm.state == "stuck_escape", fsm.state)
    check("脱困先抬键并清空路径缓存",
          any(e[0] == "up" for e in events) and fsm.path_cache_clears >= 1,
          f"{events}")
    fsm.update(player, [], [], now=17.0, frame_width=1366,
               minimap_point=point, minimap_valid=True)
    fsm.update(player, [], [], now=22.6, frame_width=1366,
               minimap_point=point, minimap_valid=True)
    fsm.update(player, [], [], now=28.4, frame_width=1366,
               minimap_point=point, minimap_valid=True)
    fsm.update(player, [], [], now=34.0, frame_width=1366,
               minimap_point=point, minimap_valid=True)
    check("连续脱困无效转安全暂停", fsm.state == "stuck_pause", fsm.state)
    fsm.update(player, [], [], now=34.6, frame_width=1366,
               minimap_point=point, minimap_valid=True)
    check("安全暂停期间不出手",
          fsm.state == "stuck_pause" and c.held_dir is None, f"{c.held_dir}")


def test_items_blocked_while_busy():
    print("\n【30】爬梯/换台期间不补 Buff、不拾取")
    old_buffs = cfg.BUFF_SKILLS
    old_prob = cfg.LADDER_TRY_PROB
    cfg.BUFF_SKILLS = [{"key": "7", "cooldown": 1.0}]
    cfg.LADDER_TRY_PROB = 1.0
    try:
        clock = FakeClock(0.0)
        c, events = make_controller(clock, stub_press=True)
        c.last_jump_time = -10.0
        fsm = CombatFSM(c, clock=clock, rng=random.Random(0))
        player = det("Player", 500, 400, 50, 80, 0.9, 4)
        fsm.update(player, [], [], now=-1.0, frame_width=1366)
        fsm.update(player, [], [], now=0.0, frame_width=1366)
        check("踩稳平台时会补 Buff", presses(events, "7") == 1, f"{events}")

        # 第二步：爬梯接近只由拓扑 ladder 边驱动，画面里传不传梯子框都一样
        fsm.topology = parse_topology({
            "platforms": [
                {"platform_id": 1, "y_band": 1004, "x_min": 100, "x_max": 1200},
                {"platform_id": 2, "y_band": 1001, "x_min": 100, "x_max": 1200},
            ],
            "edges": [{"from": 1, "to": 2, "type": "ladder", "x": 900}],
        })
        fsm._ladder_retry_at = 0.0
        fsm._idle_since = 0.0
        buffs_before = presses(events, "7")
        picks_before = presses(events, cfg.KEY_PICKUP)
        fsm.update(player, [], [], now=2.0, frame_width=1366,
                   layer_band=1004, layer_source="minimap")
        check("爬梯接近中不补 Buff", presses(events, "7") == buffs_before,
              f"{events}")
        check("爬梯接近中不拾取",
              presses(events, cfg.KEY_PICKUP) == picks_before, f"{events}")

        # 换台期间同样屏蔽：满怪 + 小地图层触发 switch
        clock2 = FakeClock(0.0)
        c2, events2 = make_controller(clock2, stub_press=True)
        c2.last_jump_time = -10.0
        fsm2 = CombatFSM(c2, clock=clock2, rng=random.Random(0))
        mobs = [mob_at(x) for x in (420, 480, 540, 600)]
        fsm2.update(player, mobs, [], now=0.0, frame_width=1366,
                    layer_band=1004, layer_source="minimap")
        fsm2.update(player, mobs, [], now=0.7, frame_width=1366,
                    layer_band=1004, layer_source="minimap")
        fsm2.update(player, mobs, [], now=1.0, frame_width=1366,
                    layer_band=1004, layer_source="minimap")
        check("满怪进入换台", fsm2.state == "switch", fsm2.state)
        buffs_before = presses(events2, "7")
        picks_before = presses(events2, cfg.KEY_PICKUP)
        fsm2.update(player, mobs, [], now=1.2, frame_width=1366,
                    layer_band=1004, layer_source="minimap")
        check("换台期间不补 Buff", presses(events2, "7") == buffs_before,
              f"{events2}")
        check("换台期间不拾取",
              presses(events2, cfg.KEY_PICKUP) == picks_before, f"{events2}")
    finally:
        cfg.BUFF_SKILLS = old_buffs
        cfg.LADDER_TRY_PROB = old_prob


def test_calib_image():
    print("\n【31】--calib-image 参数解析 / 路径校验 / 缺依赖提示")
    args = build_arg_parser().parse_args(
        ["--calib-image", "a.png", "--calib-box", "10,20,30,40", "--dry-run"])
    check("命令行参数解析",
          args.calib_image == "a.png" and args.dry_run
          and args.calib_box == "10,20,30,40")
    check("怪物框解析",
          parse_calib_box("10,20,30,40") == (10.0, 20.0, 30.0, 40.0))
    check("非法怪物框返回 None",
          parse_calib_box("10,20") is None
          and parse_calib_box("40,20,10,30") is None)

    empty = calib_image("")
    check("空路径明确报缺失",
          empty["status"] == "missing_file" and "路径" in empty["message"],
          f"{empty}")
    gone = calib_image("/tmp/__not_here_12345__.png")
    check("不存在路径明确报缺失",
          gone["status"] == "missing_file" and "不存在" in gone["message"],
          f"{gone}")

    import src.calib_image as calib_mod
    expected = "no_cv2" if calib_mod.cv2 is None else "read_failed"
    result = calib_image(__file__)      # 存在但不是图片
    check("缺 cv2/非图片时给出明确提示",
          result["status"] == expected and bool(result["message"]),
          f"{result['status']} {result['message']}")


def test_override_signal():
    print("\n【32】接管信号解析 / 进出接管 / 失联超时")
    check("JSON 布尔信号", parse_signal_text('{"in_minigame": true}') is True)
    check("JSON 假值信号", parse_signal_text('{"in_minigame": false}') is False)
    check("纯文本信号",
          parse_signal_text("minigame") is True
          and parse_signal_text("0") is False)
    check("无法判断返回 None", parse_signal_text("garbage") is None)

    adapter = PipelineAdapter()
    check("管道适配器默认未知", adapter.poll(0.0) is None)
    adapter.set_state(True)
    check("管道适配器可推入 in_minigame", adapter.poll(0.0) is True)

    import json as _json
    import tempfile
    path = os.path.join(tempfile.gettempdir(), "auto_override_signal.json")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(_json.dumps({"in_minigame": True}))
    source = FileSignalSource(path)
    check("文件源读取接管信号", source.poll(0.0) is True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("0")
    check("文件源读取退出信号", source.poll(0.0) is False)
    os.remove(path)
    check("文件不存在视为未知", source.poll(0.0) is None)

    class FakeSource:
        name = "fake"

        def __init__(self):
            self.value = None

        def poll(self, now):
            return self.value

    fake = FakeSource()
    bridge = OverrideBridge(fake)
    check("无信号不接管", bridge.update(0.0)["active"] is False)
    fake.value = True
    state = bridge.update(0.1)
    check("进入接管触发一次事件",
          state["active"] and state["just_entered"], f"{state}")
    state = bridge.update(0.2)
    check("持续接管不重复触发进入",
          state["active"] and not state["just_entered"])

    fake.value = None
    state = bridge.update(10.0)
    check("短暂失联仍保持接管", state["active"] and not state["stale"])
    state = bridge.update(10.0 + float(cfg.OVERRIDE_TIMEOUT_SEC) + 1.0)
    check("失联超时告警并保持安全暂停",
          state["stale"] and state["active"] and state["just_stale"],
          f"{state}")
    fake.value = False
    state = bridge.update(300.0)
    check("信号恢复退出后正常退出接管",
          (not state["active"]) and state["just_exited"], f"{state}")

    old_action = cfg.OVERRIDE_STALE_ACTION
    cfg.OVERRIDE_STALE_ACTION = "resume"
    try:
        fake2 = FakeSource()
        bridge2 = OverrideBridge(fake2)
        fake2.value = True
        bridge2.update(0.0)
        fake2.value = None
        bridge2.update(1.0)
        state = bridge2.update(1.0 + float(cfg.OVERRIDE_TIMEOUT_SEC) + 1.0)
        check("失联策略=resume 时自动恢复",
              state["just_exited"] and not state["active"], f"{state}")
    finally:
        cfg.OVERRIDE_STALE_ACTION = old_action


def test_override_integration():
    print("\n【33】接管期间抬键/冻结计时，退出后恢复")
    old_topo = cfg.MAP_TOPOLOGY
    cfg.MAP_TOPOLOGY = {
        "platforms": [
            {"platform_id": 1, "y_band": 1001, "x_min": 100, "x_max": 1200},
            {"platform_id": 2, "y_band": 1004, "x_min": 60, "x_max": 1300},
        ],
        "edges": [{"from": 2, "to": 1, "type": "ladder", "x": 900}],
    }
    try:
        _run_override_integration()
    finally:
        cfg.MAP_TOPOLOGY = old_topo


def _run_override_integration():
    clock = FakeClock(0.0)
    c, events = make_controller(clock, stub_press=True)
    c.last_jump_time = -10.0
    fsm = CombatFSM(c, clock=clock, rng=random.Random(0))
    player = det("Player", 500, 400, 50, 80, 0.9, 4)
    mobs = [mob_at(x) for x in (420, 480, 540, 600)]
    for t in (0.0, 0.7, 1.0):
        fsm.update(player, mobs, [], now=t, frame_width=1366,
                   layer_band=1004, layer_source="minimap")
    check("先进入换台以产生路径", fsm.state == "switch" and bool(fsm._path),
          f"{fsm.state} {fsm._path}")

    fsm.enter_override(1.2)
    check("进入接管立刻抬键",
          any(e[0] == "up" for e in events) and c.held_dir is None)
    check("进入接管清空路径", fsm._path == [] and fsm.state == "override")

    frozen = [fsm.watchdog.update(t, (10.0, 20.0), enabled=False)["stuck"]
              for t in (5.0, 12.0, 20.0)]
    check("接管期间不触发卡死判定", not any(frozen), f"{frozen}")

    monitor = AnomalyMonitor(notifier=lambda *a, **k: None)
    for t in (0.0, 5.0, 30.0):
        monitor.update(t, hp=0.0, mp=0.0, signature=(0.0,) * 144,
                       override=True)
    check("接管期间冻结 HP/MP 与画面静止计时",
          (not monitor.bars_invalid) and (not monitor.screen_stuck),
          f"{monitor.bars_invalid} {monitor.screen_stuck}")
    monitor2 = AnomalyMonitor(notifier=lambda *a, **k: None)
    monitor2.update(0.0, hp=0.0, mp=0.0, signature=(0.0,) * 144)
    monitor2.update(4.0, hp=0.0, mp=0.0, signature=(0.0,) * 144)
    check("对照：不接管时会判 HP/MP 无效", monitor2.bars_invalid)

    clock.set(40.0)
    fsm.exit_override(40.0)
    check("退出接管清空路径并重置看门狗",
          fsm._path == [] and fsm.watchdog.anchor is None
          and c.held_dir is None)
    monitor.reset_baselines()
    check("退出后重置画面基准",
          monitor._sig_anchor is None and monitor._same_since is None)
    action = fsm.update(player, mobs, [], now=40.5, frame_width=1366,
                        layer_band=1004, layer_source="minimap")
    check("退出后可平滑恢复决策",
          bool(action) and fsm.state in ("combat", "patrol", "switch",
                                         "landing"),
          f"{fsm.state} {action}")


def test_topology_recorder():
    print("\n【34】半自动录制：点位合并 / 自动连边 / 合法导出")
    import json as _json
    import tempfile
    rec = TopologyRecorder("unit")
    check("未观察前标记被拒绝", rec.mark("ladder")["ok"] is False)
    rec.observe(1001, 200)
    rec.observe(1001, 900)
    rec.observe(1001, 500)
    check("同层 x 范围自动合并",
          rec.platform_x[1001] == [200.0, 900.0], f"{rec.platform_x}")
    rec.mark("ladder")
    rec.observe(1004, 640)
    rec.observe(1004, 300)
    check("层变化后自动连边",
          len(rec.edges) == 1 and rec.edges[0]["from"] == 1001
          and rec.edges[0]["to"] == 1004
          and rec.edges[0]["type"] == "ladder"
          and abs(rec.edges[0]["x"] - 500.0) < 1e-6, f"{rec.edges}")
    rec.mark("drop")
    rec.observe(1007, 800)
    check("下跳边带区间",
          rec.edges[-1]["type"] == "drop"
          and rec.edges[-1]["x_min"] < rec.edges[-1]["x_max"],
          f"{rec.edges[-1]}")
    check("未知指令不崩溃",
          "未知" in rec.handle_command("xyz")["message"])
    check("quit 请求停止", rec.handle_command("quit")["stop"] is True)

    out = os.path.join(tempfile.gettempdir(), "auto_topology_record.json")
    exported = rec.export(out)
    check("导出成功", exported["ok"], exported["message"])
    with open(out, "r", encoding="utf-8") as fh:
        data = _json.load(fh)
    topo = parse_topology(data)
    check("导出 JSON 可被拓扑模块加载",
          topo.active and len(topo.platforms) == 3 and len(topo.edges) >= 2,
          f"{topo.errors}")
    os.remove(out)
    empty = TopologyRecorder().export(out)
    check("没录到平台时报错", not empty["ok"])


def test_humanize_bounds():
    print("\n【35】拟人化抖动：明确上下界")
    ratio = float(cfg.HUMANIZE_PM_RATIO)
    values = [humanize_pm(1.0, ratio) for _ in range(400)]
    check("对称抖动不越界",
          all(1.0 * (1 - ratio) - 1e-9 <= v <= 1.0 * (1 + ratio) + 1e-9
              for v in values))
    check("抖动确实有上下变化",
          max(values) > 1.0 and min(values) < 1.0)
    check("ratio=0 时返回原值", humanize_pm(2.5, 0.0) == 2.5)

    clock = FakeClock(0.0)
    c, _ = make_controller(clock, stub_press=True)
    gaps = []
    for _ in range(50):
        c._attack_ready_at = 0.0
        c.try_attack(now=0.0)
        gaps.append(c._attack_ready_at)
    upper = float(cfg.ATTACK_DELAY) * (1.0 + float(
        cfg.ATTACK_INTERVAL_JITTER_RATIO)) + 1e-9
    check("攻击间隔在硬下限与抖动上限之间",
          all(float(cfg.ATTACK_DELAY) - 1e-9 <= g <= upper for g in gaps),
          f"{min(gaps)}~{max(gaps)}")

    holds = []
    for _ in range(20):
        controller = GameController(driver=NullDriver())
        controller.clock = FakeClock(0.0)
        controller._key_down = lambda k: None
        controller._key_up = lambda k: None
        controller.start_down_jump(0.0)
        holds.append(controller._downjump["hold"])
    floor = float(cfg.DOWN_JUMP_HOLD_SEC) * (1.0 - ratio) - 1e-9
    check("下跳按住时长抖动在区间内且不超过基础值",
          all(floor <= h <= float(cfg.DOWN_JUMP_HOLD_SEC) for h in holds),
          f"{min(holds)}~{max(holds)}")

    clock3 = FakeClock(0.0)
    c3, _ = make_controller(clock3, stub_press=True)
    c3.last_jump_time = -10.0
    fsm = CombatFSM(c3, clock=clock3, rng=random.Random(3))
    player = det("Player", 500, 400, 50, 80, 0.9, 4)
    fsm.update(player, [], [], now=0.0, frame_width=1366)
    fsm._idle_since = -10.0
    fsm.update(player, [], [], now=0.1, frame_width=1366)
    check("开始巡逻", fsm._patrol_dir in ("left", "right"))
    fsm._patrol_until = 0.2
    fsm.update(player, [], [], now=0.2, frame_width=1366)
    pause = fsm._patrol_pause_until - 0.2
    base_pause = float(cfg.PATROL_TURN_PAUSE_SEC)
    check("折返停顿在抖动区间内",
          base_pause * (1 - ratio) - 1e-9 <= pause
          <= base_pause * (1 + ratio) + 1e-9, f"{pause}")

    old_buffs = cfg.BUFF_SKILLS
    old_windup = cfg.BUFF_WINDUP_SEC
    cfg.BUFF_SKILLS = [{"key": "8", "cooldown": 5.0}]
    cfg.BUFF_WINDUP_SEC = 0.2
    try:
        clock4 = FakeClock(0.0)
        c4, events4 = make_controller(clock4, stub_press=True)
        c4.last_jump_time = -10.0
        fsm4 = CombatFSM(c4, clock=clock4, rng=random.Random(0))
        fsm4.update(player, [], [], now=-1.0, frame_width=1366)
        fsm4.update(player, [], [], now=0.0, frame_width=1366)
        check("前摇期间先不按 Buff", presses(events4, "8") == 0)
        plan = fsm4._buff_plan
        check("前摇时长在抖动区间内",
              plan is not None and 0.2 * (1 - ratio) - 1e-9
              <= plan[1] <= 0.2 * (1 + ratio) + 1e-9, f"{plan}")
        fsm4.update(player, [], [], now=plan[1] + 1e-6, frame_width=1366)
        check("前摇到点才按 Buff", presses(events4, "8") == 1, f"{events4}")
    finally:
        cfg.BUFF_SKILLS = old_buffs
        cfg.BUFF_WINDUP_SEC = old_windup

    old_pickup = cfg.PICKUP_WINDUP_SEC
    cfg.PICKUP_WINDUP_SEC = 0.2
    try:
        clock5 = FakeClock(0.0)
        c5, events5 = make_controller(clock5, stub_press=True)
        c5.last_jump_time = -10.0
        fsm5 = CombatFSM(c5, clock=clock5, rng=random.Random(0))
        fsm5.update(player, [], [], now=-1.0, frame_width=1366)
        fsm5.update(player, [], [], now=0.0, frame_width=1366)
        check("拾取前摇期间先不按", presses(events5, cfg.KEY_PICKUP) == 0)
        check("拾取前摇在抖动区间内",
              fsm5._pickup_plan is not None
              and 0.2 * (1 - ratio) - 1e-9 <= fsm5._pickup_plan
              <= 0.2 * (1 + ratio) + 1e-9, f"{fsm5._pickup_plan}")
        fsm5.update(player, [], [], now=fsm5._pickup_plan + 1e-6,
                    frame_width=1366)
        check("拾取前摇到点才按",
              presses(events5, cfg.KEY_PICKUP) == 1, f"{events5}")
    finally:
        cfg.PICKUP_WINDUP_SEC = old_pickup


def test_crowd_escalation():
    print("\n【36】抢图升级：连续触发 / 回城钩子")
    other = det("Player", 800, 400, 60, 90, 0.9, 4)
    notes = []
    guard = CrowdGuard(notifier=lambda n=1: notes.append(n))
    old_triggers = cfg.CROWD_ESCALATE_TRIGGERS
    old_after = cfg.CROWD_ESCALATE_AFTER_SEC
    cfg.CROWD_ESCALATE_TRIGGERS = 2
    cfg.CROWD_ESCALATE_AFTER_SEC = 999.0
    try:
        calls = []
        guard.return_town_hook = lambda now, g: calls.append("town")
        trigger = float(cfg.CROWD_TRIGGER_SEC)
        guard.update(0.0, [other])
        guard.update(trigger + 0.01, [other])
        guard.update(trigger + 0.02, [])
        guard.update(trigger + 0.02 + float(cfg.CROWD_CLEAR_SEC) + 0.01, [])
        check("第一次抢图已解除", not guard.active and guard.trigger_count == 1,
              f"{guard.active} {guard.trigger_count}")

        t = 100.0
        guard.update(t, [other])
        guard.update(t + trigger + 0.01, [other])
        guard.update(t + trigger + 0.02, [other])
        check("连续第二次触发升级告警",
              guard.escalated and guard.just_escalated,
              f"{guard.escalated} {guard.trigger_count}")
        check("升级会强告警并调用回城钩子",
              calls == ["town"] and len(notes) >= 4, f"{calls} {notes}")
    finally:
        cfg.CROWD_ESCALATE_TRIGGERS = old_triggers
        cfg.CROWD_ESCALATE_AFTER_SEC = old_after


def test_channel_sequence():
    print("\n【37】换线/回城安全序列 / 换图后重置")
    old_enabled = cfg.CHANNEL_ACTION_ENABLED
    old_map = (cfg.MAP_CHANGE_MIN_DIFF, cfg.MAP_STABLE_SEC,
               cfg.MAP_CHANGE_TIMEOUT, cfg.CHANNEL_SEQUENCE_TIMEOUT)
    old_keys = (cfg.KEY_MENU, cfg.KEY_CHANNEL_SELECT, cfg.KEY_CONFIRM,
                cfg.KEY_TOWN_SCROLL)
    cfg.KEY_MENU, cfg.KEY_CHANNEL_SELECT = "esc", "f2"
    cfg.KEY_CONFIRM, cfg.KEY_TOWN_SCROLL = "enter", "f3"
    cfg.MAP_CHANGE_MIN_DIFF, cfg.MAP_STABLE_SEC = 6.0, 3.0
    cfg.MAP_CHANGE_TIMEOUT, cfg.CHANNEL_SEQUENCE_TIMEOUT = 12.0, 40.0
    try:
        cfg.CHANNEL_ACTION_ENABLED = False
        clock = FakeClock(0.0)
        c, events = make_controller(clock, stub_press=True)
        action = ChannelAction(c, cfg.CHANNEL_SWITCH_STEPS, "channel")
        check("开关关闭时不开始",
              action.start(0.0) is False and action.state == "disabled")
        check("开关关闭时一个键都不按", not events, f"{events}")

        cfg.CHANNEL_ACTION_ENABLED = True
        steps = [
            {"name": "菜单", "keys": ["KEY_MENU"], "wait": 0.5,
             "expect": "none"},
            {"name": "换线", "keys": ["KEY_CHANNEL_SELECT", "KEY_CONFIRM"],
             "wait": 1.0, "expect": "map"},
        ]
        clock = FakeClock(0.0)
        c, events = make_controller(clock, stub_press=True)
        action = ChannelAction(c, steps, "channel")
        check("启用后可开始且按第一步键",
              action.start(0.0, signature=(0.0,) * 144)
              and presses(events, "esc") == 1, f"{events}")
        check("第一步没走完不按后续键", presses(events, "f2") == 0)
        clock.set(0.6)
        status = action.update(0.6, signature=(0.0,) * 144)
        check("等待结束进入第二步",
              status == "running" and presses(events, "f2") == 1,
              f"{status} {events}")
        order = [k for kind, k in events
                 if kind == "press" and k in ("f2", "enter")]
        check("步骤内按键顺序：选择→确认", order == ["f2", "enter"], f"{order}")
        clock.set(2.0)
        status = action.update(2.0, signature=(0.0,) * 144)
        check("没检测到过图就停在原地",
              status == "running" and presses(events, "enter") == 1,
              f"{status}")
        clock.set(3.0)
        status = action.update(3.0, signature=(50.0,) * 144)
        check("检测到过图后进入稳定等待", status == "running", f"{status}")
        status = action.update(9.01, signature=(50.0,) * 144)
        check("稳定等待结束整条序列完成",
              status == "done" and not action.active, f"{status}")

        clock2 = FakeClock(0.0)
        c2, _ = make_controller(clock2, stub_press=True)
        action2 = ChannelAction(
            c2, [{"name": "等图", "keys": [], "wait": 0.1, "expect": "map"}],
            "town")
        action2.start(0.0, signature=(0.0,) * 144)
        status = action2.update(13.0, signature=(0.0,) * 144)
        check("等过图超时会中止",
              status == "timeout" and "过图" in action2.last_error,
              f"{status} {action2.last_error}")

        cfg.KEY_TOWN_SCROLL = ""
        clock3 = FakeClock(0.0)
        c3, events3 = make_controller(clock3, stub_press=True)
        action3 = ChannelAction(c3, cfg.TOWN_RETURN_STEPS, "town")
        check("键位未配置时整条中止且不按键",
              action3.start(0.0) is False
              and not any(kind == "press" for kind, _ in events3)
              and "未配置" in action3.last_error,
              f"{action3.last_error} {events3}")

        clock4 = FakeClock(0.0)
        c4, _ = make_controller(clock4, stub_press=True)
        fsm = CombatFSM(c4, clock=clock4, rng=random.Random(0))
        fsm._path = [{"action": "ladder", "x": 800.0, "x_min": 0.0,
                      "x_max": 0.0, "to": 2}]
        fsm.state = "switch"
        fsm.watchdog.update(0.0, (10.0, 20.0), enabled=True)
        fsm.reset_after_map_change(10.0)
        check("换图后清空路径并回到待机",
              fsm._path == [] and fsm.state == "idle", f"{fsm.state}")
        check("换图后看门狗复位", fsm.watchdog.anchor is None)
    finally:
        cfg.CHANNEL_ACTION_ENABLED = old_enabled
        (cfg.MAP_CHANGE_MIN_DIFF, cfg.MAP_STABLE_SEC,
         cfg.MAP_CHANGE_TIMEOUT, cfg.CHANNEL_SEQUENCE_TIMEOUT) = old_map
        (cfg.KEY_MENU, cfg.KEY_CHANNEL_SELECT, cfg.KEY_CONFIRM,
         cfg.KEY_TOWN_SCROLL) = old_keys


def test_override_shared():
    print("\n【38】共享状态源 / 外部信号示例脚本")
    import subprocess
    import tempfile
    path = os.path.join(tempfile.gettempdir(), "auto_shared_override.json")
    if os.path.exists(path):
        os.remove(path)
    source = SharedStateSource(path)
    check("共享文件不存在=未知", source.poll(0.0) is None)

    script = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                          "example_override_signal.py")
    run_on = subprocess.run(
        [sys.executable, script, "--mode", "shared", "--path", path,
         "--state", "on", "--hold", "0"],
        capture_output=True, text=True, timeout=60)
    check("示例脚本可写出接管信号", run_on.returncode == 0, run_on.stderr)
    check("共享源读到接管", source.poll(0.0) is True)

    bridge = OverrideBridge(SharedStateSource(path))
    state = bridge.update(0.0)
    check("信号到来即触发接管", state["active"] and state["just_entered"],
          f"{state}")

    run_off = subprocess.run(
        [sys.executable, script, "--mode", "shared", "--path", path,
         "--state", "off", "--hold", "0"],
        capture_output=True, text=True, timeout=60)
    check("示例脚本可写回退出信号", run_off.returncode == 0, run_off.stderr)
    state = bridge.update(1.0)
    check("信号结束平滑退出接管",
          (not state["active"]) and state["just_exited"], f"{state}")
    os.remove(path)


def test_custom_config():
    print("\n【39】YAML 合并 / 回退 / 非法值校验")
    import tempfile
    text = ("ATTACK_DELAY: 0.5\n"
            "GROUP_ATTACK_MONSTER_COUNT: 6\n"
            "CHANNEL_ACTION_ENABLED: true\n"
            "UNKNOWN_KEY: 1\n")
    data, errors = parse_simple_yaml(text)
    check("内置解析可读平铺键",
          not errors and data["ATTACK_DELAY"] == 0.5
          and data["CHANNEL_ACTION_ENABLED"] is True, f"{data} {errors}")

    path = os.path.join(tempfile.gettempdir(), "auto_custom.yaml")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)
    old = (cfg.ATTACK_DELAY, cfg.GROUP_ATTACK_MONSTER_COUNT,
           cfg.CHANNEL_ACTION_ENABLED)
    try:
        report = apply_custom_config(path)
        check("合法值被应用",
              cfg.ATTACK_DELAY == 0.5
              and cfg.GROUP_ATTACK_MONSTER_COUNT == 6
              and cfg.CHANNEL_ACTION_ENABLED is True, report["errors"])
        check("未知键给出提示",
              any("UNKNOWN_KEY" in w for w in report["warnings"]),
              f"{report['warnings']}")

        with open(path, "w", encoding="utf-8") as fh:
            fh.write("GROUP_ATTACK_MONSTER_COUNT: 999\nATTACK_DELAY: \"fast\"\n")
        report2 = apply_custom_config(path)
        check("越界值明确指出键名",
              any("GROUP_ATTACK_MONSTER_COUNT" in e
                  for e in report2["errors"]), f"{report2['errors']}")
        check("类型错误明确指出键名",
              any("ATTACK_DELAY" in e for e in report2["errors"]),
              f"{report2['errors']}")
        check("非法值不生效",
              cfg.GROUP_ATTACK_MONSTER_COUNT == 6 and cfg.ATTACK_DELAY == 0.5)

        report3 = apply_custom_config(path, strict=True)
        check("严格模式整份不应用",
              report3["applied"] == [] and bool(report3["errors"]))

        report4 = apply_custom_config("/nonexistent/auto_custom.yaml")
        check("文件缺失时回退默认值",
              not report4["errors"] and report4["applied"] == []
              and bool(report4["warnings"]))

        report5 = apply_custom_config(data={"CHANNEL_SWITCH_STEPS": [
            {"name": "x", "keys": ["KEY_MENU"], "wait": 0.5,
             "expect": "weird"}]})
        check("步骤 expect 非法会报键名",
              any("CHANNEL_SWITCH_STEPS" in e for e in report5["errors"]),
              f"{report5['errors']}")
        good_steps = [{"name": "菜单", "keys": ["KEY_MENU"], "wait": 0.5,
                       "expect": "none"}]
        report6 = apply_custom_config(
            data={"CHANNEL_SWITCH_STEPS": good_steps})
        check("合法步骤被规范化应用",
              report6["applied"] == ["CHANNEL_SWITCH_STEPS"]
              and cfg.CHANNEL_SWITCH_STEPS[0]["expect"] == "none",
              f"{report6}")
    finally:
        (cfg.ATTACK_DELAY, cfg.GROUP_ATTACK_MONSTER_COUNT,
         cfg.CHANNEL_ACTION_ENABLED) = old
        if os.path.exists(path):
            os.remove(path)


def test_topology_manager():
    print("\n【40】多图拓扑索引 / 热重载 / 寻路重置")
    import json as _json
    import tempfile
    directory = tempfile.mkdtemp(prefix="auto_topo_")
    with open(os.path.join(directory, "one.json"), "w", encoding="utf-8") as fh:
        _json.dump({"platforms": [
            {"platform_id": 1, "y_band": 1001, "x_min": 0, "x_max": 900},
            {"platform_id": 2, "y_band": 1004, "x_min": 0, "x_max": 1200}],
            "edges": [{"from": 1, "to": 2, "type": "ladder", "x": 800}]}, fh)
    with open(os.path.join(directory, "two.json"), "w", encoding="utf-8") as fh:
        _json.dump({"platforms": [
            {"platform_id": 1, "y_band": 1004, "x_min": 100, "x_max": 500}]}, fh)
    with open(os.path.join(directory, "broken.json"), "w",
              encoding="utf-8") as fh:
        fh.write("{not json")

    manager = TopologyManager(directory)
    check("扫描到全部 JSON 索引",
          set(manager.names) == {"one", "two", "broken"}, f"{manager.names}")
    topo = manager.load("one")
    check("加载指定地图拓扑",
          topo is not None and len(topo.platforms) == 2, f"{topo}")
    check("坏 JSON 加载失败但不抛异常", manager.load("broken") is None)
    nxt = manager.next_name()
    check("可以轮换到下一张图", nxt in manager.names and nxt != "one", nxt)

    clock = FakeClock(0.0)
    c, _ = make_controller(clock, stub_press=True)
    fsm = CombatFSM(c, clock=clock, rng=random.Random(0))
    fsm._path = [{"action": "ladder", "x": 800.0, "x_min": 0.0,
                  "x_max": 0.0, "to": 2}]
    fsm.state = "switch"
    fsm.reset_after_map_change(0.0, topo)
    check("热重载后清空路径并换用新拓扑",
          fsm._path == [] and fsm.state == "idle" and fsm.topology is topo)
    check("热重载后看门狗复位", fsm.watchdog.anchor is None)

    empty = TopologyManager(os.path.join(directory, "missing"))
    check("目录不存在时安全降级",
          empty.names == [] and empty.reload()[0] is None)


def test_diagnose_output():
    print("\n【41】--diagnose 输出字段")
    topo = parse_topology({
        "platforms": [
            {"platform_id": 1, "y_band": 1001, "x_min": 0, "x_max": 1000},
            {"platform_id": 2, "y_band": 1004, "x_min": 0, "x_max": 1200}],
        "edges": [{"from": 1, "to": 2, "type": "ladder", "x": 900}]})
    ladders = [det("Ladder", 905, 300, 30, 120, 0.8, 1),
               det("Ladder", 300, 300, 30, 120, 0.8, 1)]
    lines = build_diagnose_lines(
        layer_source="minimap", layer_band=1004,
        minimap={"valid": True, "point": (12, 34)},
        ladders=ladders, topology=topo, topology_name="demo",
        override={"source": "tcp", "enabled": True, "active": False,
                  "stale": False, "error": "", "target": "127.0.0.1:8765"},
        record={"hotkey": True, "samples": 10, "platforms": 1, "edges": 0,
                "pending": 1, "exported": ""},
        extra={"driver": "null", "fps": 12.5, "hp": 0.5, "mp": 0.8,
               "fsm_state": "patrol", "platform_alive": 2, "diff": 0.4})
    text = "\n".join(lines)
    check("诊断含分层来源与层号",
          "source=minimap" in text and "band=1004" in text, text)
    check("诊断含小地图坐标", "(12,34)" in text, text)
    check("诊断含梯子拓扑匹配", "matched=1/2" in text, text)
    check("诊断含接管来源与目标",
          "override source=tcp" in text and "127.0.0.1:8765" in text, text)
    check("诊断含录制热键与样本数",
          "hotkeys=on" in text and "samples=10" in text, text)
    check("诊断含驱动与帧签名差",
          "driver=null" in text and "diff=0.40" in text, text)


# ───────────────── 第八阶段：三项挂机实战增强（默认关闭）─────────────────

def _with_cfg(**values):
    """临时改配置，返回还原函数；自检只改需要的键，跑完必须还原。"""
    old = {key: getattr(cfg, key) for key in values}
    for key, value in values.items():
        setattr(cfg, key, value)

    def restore():
        for key, value in old.items():
            setattr(cfg, key, value)

    return restore


def _fresh_controller(c):
    """假时钟控制器：把“上一次跳跃/攻击”推到很久以前，避免假时间 0 点被误判抢键。"""
    c.last_jump_time = -100.0
    c.last_attack_time = -100.0
    return c


def test_dash_skill():
    print("\n【42】位移赶路技：触发 / 冷却 / 刹车 / 边界 / 暂停与爬梯")

    restore = _with_cfg(
        DASH_ENABLED=False, KEY_DASH="q", DASH_COOLDOWN_SEC=1.6,
        DASH_MIN_DISTANCE=220.0, DASH_BRAKE_DISTANCE=140.0,
        DASH_ALLOW_DOUBLE=False, DASH_MAX_CONSECUTIVE=3,
        DASH_CHAIN_RESET_SEC=4.0, DASH_KEY_GAP_SEC=0.1)
    try:
        clock = FakeClock(0.0)
        c, events = make_controller(clock, stub_press=True)
        _fresh_controller(c)
        dash = DashSkill(c, clock=clock)
        check("默认关闭时不启用", dash.enabled is False)
        check("关闭态 step 返回空串且不按键",
              dash.step(0.0, 900.0, "right", 100.0) == "" and events == [],
              f"{events}")
        check("关闭态不累计使用次数",
              dash.uses == 0 and dash.presses == 0 and dash.consecutive == 0)

        cfg.DASH_ENABLED = True
        check("开关+键位齐备才启用", dash.enabled is True)

        clock2 = FakeClock(0.0)
        c2, ev2 = make_controller(clock2, stub_press=True)
        _fresh_controller(c2)
        d2 = DashSkill(c2, clock=clock2)
        check("剩余距离不足不起手",
              d2.step(0.0, 120.0, "right", 100.0) == "" and presses(ev2, "q") == 0)
        hit = d2.step(0.1, 900.0, "right", 100.0)
        check("长距离赶路起手", "位移技" in hit and presses(ev2, "q") == 1,
              f"{hit} {ev2}")
        check("冷却内不重复按",
              d2.step(0.6, 900.0, "right", 100.0) == ""
              and presses(ev2, "q") == 1, f"{ev2}")
        check("冷却结束可再次起手",
              "位移技" in d2.step(2.0, 900.0, "right", 100.0)
              and presses(ev2, "q") == 2, f"{ev2}")
        check("连续使用上限挡住第三下之前不会超发",
              "位移技" in d2.step(3.8, 900.0, "right", 100.0)
              and presses(ev2, "q") == 3, f"{ev2}")
        check("连续使用达到上限后不再按",
              d2.step(6.0, 900.0, "right", 100.0) == ""
              and presses(ev2, "q") == 3
              and "上限" in d2.last_reason, f"{d2.last_reason}")
        check("停顿超过复位时间后重新可用",
              "位移技" in d2.step(8.5, 900.0, "right", 100.0)
              and presses(ev2, "q") == 4, f"{ev2}")

        # 刹车距离
        clock3 = FakeClock(0.0)
        c3, ev3 = make_controller(clock3, stub_press=True)
        _fresh_controller(c3)
        d3 = DashSkill(c3, clock=clock3)
        check("进入刹车距离停用",
              d3.step(0.0, 100.0, "right", 600.0) == ""
              and "刹车" in d3.last_reason, f"{d3.last_reason}")

        # 平台边界（复用 PLATFORM_EDGE_MARGIN）
        margin = float(cfg.PLATFORM_EDGE_MARGIN)
        check("贴平台边界停用",
              d3.step(0.1, 600.0, "right", 1000.0 - margin / 2.0,
                      bounds=(100.0, 1000.0)) == ""
              and "边界" in d3.last_reason, f"{d3.last_reason}")
        check("目标在平台安全区间外停用",
              d3.step(0.2, 900.0, "right", 300.0, bounds=(100.0, 1000.0)) == ""
              and "安全区间" in d3.last_reason, f"{d3.last_reason}")
        check("平台内长距离仍可起手",
              "位移技" in d3.step(0.3, 500.0, "right", 300.0,
                                  bounds=(100.0, 1000.0)))

        # 暂停 / 爬梯 / 下跳期间禁用
        clock4 = FakeClock(0.0)
        c4, ev4 = make_controller(clock4, stub_press=True)
        _fresh_controller(c4)
        d4 = DashSkill(c4, clock=clock4)
        check("外部 blocked 时停用",
              d4.step(0.0, 900.0, "right", 100.0, blocked="爬梯期间") == ""
              and presses(ev4, "q") == 0 and "爬梯" in d4.last_reason,
              f"{d4.last_reason}")
        c4.start_down_jump(0.0)
        check("下跳时序中不自作主张",
              d4.step(0.2, 900.0, "right", 100.0) == "", f"{ev4}")

        # 二段跳
        restore2 = _with_cfg(DASH_ALLOW_DOUBLE=True, DASH_DOUBLE_GAP_SEC=0.18)
        try:
            clock5 = FakeClock(0.0)
            c5, ev5 = make_controller(clock5, stub_press=True)
            _fresh_controller(c5)
            d5 = DashSkill(c5, clock=clock5)
            d5.step(0.0, 900.0, "right", 100.0)
            text = d5.step(0.2, 900.0, "right", 100.0)
            check("允许二段跳时补第二下",
                  "二段" in text and presses(ev5, "q") == 2, f"{text} {ev5}")
        finally:
            restore2()

        # 战斗状态机接入：巡逻 / 走向拓扑连接点
        def patrol_action(enabled):
            restore3 = _with_cfg(DASH_ENABLED=enabled, KEY_DASH="q",
                                 LADDER_TRY_PROB=0.0)
            try:
                clk = FakeClock(0.0)
                ctl, ev = make_controller(clk, stub_press=True)
                _fresh_controller(ctl)
                fsm = CombatFSM(ctl, clock=clk, rng=random.Random(3))
                player = det("Player", 700, 400, 50, 80, 0.9, 4)
                fsm.update(player, [], [], now=0.0, frame_width=1366)
                act = fsm.update(player, [], [], now=1.6, frame_width=1366)
                return act, ev
            finally:
                restore3()

        act_off, ev_off = patrol_action(False)
        act_on, ev_on = patrol_action(True)
        check("关闭态巡逻动作文本不含位移片段",
              "位移技" not in act_off and presses(ev_off, "q") == 0
              and act_off.startswith("巡逻（无怪 "), act_off)
        check("开启态巡逻会起手位移技",
              "位移技" in act_on and presses(ev_on, "q") == 1, f"{act_on} {ev_on}")
        check("关闭态文本=开启态去掉位移片段（零行为差异）",
              act_off == act_on.replace(" | 位移技", ""),
              f"{act_off!r} vs {act_on!r}")

        old_topo = cfg.MAP_TOPOLOGY
        cfg.MAP_TOPOLOGY = {
            "platforms": [
                {"platform_id": 1, "y_band": 1001, "x_min": 100, "x_max": 1200},
                {"platform_id": 2, "y_band": 1004, "x_min": 60, "x_max": 1300}],
            "edges": [
                {"from": 2, "to": 1, "type": "ladder", "x": 900},
                {"from": 1, "to": 2, "type": "ladder", "x": 900}],
        }
        try:
            def switch_walk(enabled):
                restore4 = _with_cfg(DASH_ENABLED=enabled, KEY_DASH="q")
                try:
                    clk = FakeClock(0.0)
                    ctl, ev = make_controller(clk, stub_press=True)
                    _fresh_controller(ctl)
                    fsm = CombatFSM(ctl, clock=clk, rng=random.Random(0))
                    player = det("Player", 200, 400, 50, 80, 0.9, 4)
                    mobs = [mob_at(x) for x in (300, 360, 420, 480)]
                    act = ""
                    for t in (0.0, 0.7, 1.0):
                        act = fsm.update(player, mobs, [], now=t,
                                         frame_width=1366,
                                         layer_band=1004,
                                         layer_source="minimap")
                    return act, ev, fsm
                finally:
                    restore4()

            off_act, off_ev, off_fsm = switch_walk(False)
            on_act, on_ev, on_fsm = switch_walk(True)
            check("关闭态去连接点不按位移键",
                  presses(off_ev, "q") == 0 and "位移技" not in off_act,
                  f"{off_act} {off_ev}")
            check("开启态前往梯子可起手位移技",
                  presses(on_ev, "q") == 1 and "位移技" in on_act,
                  f"{on_act} {on_ev}")
            check("前往连接点文本同样只差位移片段",
                  off_act == on_act.replace(" | 位移技", ""),
                  f"{off_act!r} vs {on_act!r}")
            check("爬梯期间位移技被挡",
                  on_fsm._dash_hint(1.2, 200.0, 900.0, "right") == ""
                  or presses(on_ev, "q") == 1, f"{on_fsm.state}")
            on_fsm._grabbed_step = True
            on_fsm.dash.reset()
            check("已抓梯后不再起手",
                  on_fsm._dash_hint(9.0, 200.0, 900.0, "right") == "")
            on_fsm._grabbed_step = False
            on_fsm.suspend(9.5)
            check("暂停期间位移技被挡",
                  on_fsm._dash_hint(10.0, 200.0, 900.0, "right") == "")
        finally:
            cfg.MAP_TOPOLOGY = old_topo
    finally:
        restore()


def test_login_guard():
    print("\n【43】掉线/登录界面守护：连续帧确认 / pause|exit / 恢复复位")
    import src.login_guard as lg_mod

    calls = {"n": 0}

    def fake(frame):
        calls["n"] += 1
        return (True, "测试命中") if frame else False

    restore = _with_cfg(
        LOGIN_GUARD_ENABLED=False, LOGIN_GUARD_ROI=None,
        LOGIN_GUARD_TEMPLATE_PATH="", LOGIN_GUARD_ACTION="pause",
        LOGIN_GUARD_CONFIRM_FRAMES=5, LOGIN_GUARD_CLEAR_FRAMES=3,
        LOGIN_GUARD_MIN_RATIO=0.55)
    try:
        guard = LoginGuard(callback=fake)
        check("默认关闭时 enabled=False", guard.enabled is False)
        out = guard.update(0.0, True)
        check("默认关闭不判定也不报命中",
              out["hit"] is False and out["just_hit"] is False)
        check("默认关闭时判定回调一次都不调用", calls["n"] == 0, f"{calls}")

        cfg.LOGIN_GUARD_ENABLED = True
        check("开关打开且注入回调后启用", guard.enabled is True)
        for i in range(4):
            out = guard.update(float(i), True)
        check("不足确认帧数不判掉线",
              out["hit"] is False and out["just_hit"] is False)
        out = guard.update(4.0, True)
        check("连续 5 帧命中才确认", out["hit"] and out["just_hit"], f"{out}")
        check("默认策略为 pause 且带命中原因",
              out["action"] == "pause" and bool(out["reason"]), f"{out}")
        out = guard.update(5.0, True)
        check("just_hit 只报一次", out["just_hit"] is False and out["hit"])

        for i in range(3):
            out = guard.update(6.0 + i, False)
        check("连续未命中帧数到齐才恢复",
              out["just_cleared"] is True and out["hit"] is False)
        out = guard.update(9.0, True)
        check("恢复后复位基准：单帧命中不补触发",
              out["hit"] is False and out["just_hit"] is False, f"{out}")

        cfg.LOGIN_GUARD_ACTION = "exit"
        exit_guard = LoginGuard(callback=fake)
        for i in range(5):
            out = exit_guard.update(10.0 + i, True)
        check("LOGIN_GUARD_ACTION=exit 透传给主循环",
              out["just_hit"] is True and out["action"] == "exit", f"{out}")

        cfg.LOGIN_GUARD_ROI = None
        silent = LoginGuard()
        check("未配置 ROI 也没有回调时静默禁用", silent.enabled is False)

        cfg.LOGIN_GUARD_ROI = (0.0, 0.0, 0.5, 0.5)
        color_guard = LoginGuard()
        if lg_mod.cv2 is None or lg_mod.np is None:
            dark = None
            check("缺 cv2 时颜色模式静默禁用", color_guard.enabled is False)
            check("缺 cv2 时不抛异常",
                  color_guard.update(0.0, dark)["hit"] is False)
            check("缺 cv2 时保持未命中计数", color_guard.frames_checked == 0)
        else:
            light = np.zeros((200, 400, 3), dtype=np.uint8)
            light[:, :] = (255, 255, 255)          # 亮白底：命中 V 高、S 低的区间
            check("颜色特征模式可启用", color_guard.enabled is True)
            for i in range(5):
                out = color_guard.update(float(i), light)
            check("颜色占比达标并连续确认",
                  out["hit"] and out["just_hit"] and out["ratio"] >= 0.55,
                  f"{out}")
            dark = np.zeros((200, 400, 3), dtype=np.uint8)
            for i in range(3):
                out = color_guard.update(5.0 + i, dark)
            check("深色画面判为已回游戏",
                  out["just_cleared"] is True and out["hit"] is False, f"{out}")
    finally:
        restore()


def test_low_hp_fallback():
    print("\n【44】无药/持续低血兜底：阈值 / 次数窗口 / 回城与停机 / 不重试")
    restore = _with_cfg(
        LOW_HP_FALLBACK_ENABLED=False, LOW_HP_SAFE_THRESHOLD=0.3,
        LOW_HP_FAIL_WINDOW_SEC=8.0, LOW_HP_FAIL_MAX_TRIGGERS=3,
        LOW_HP_FALLBACK_ACTION="town")
    try:
        guard = LowHPGuard()
        out = guard.update(0.0, hp=0.1, healed=True)
        check("默认关闭不产出动作",
              out["action"] is None and out["just_escalated"] is False)
        check("默认关闭不改内部计数",
              guard.triggers == [] and guard.latched is False)

        cfg.LOW_HP_FALLBACK_ENABLED = True
        out = guard.update(0.0, hp=0.1, bars_valid=False, healed=True)
        check("bars_valid=False 不当低血", out["triggers"] == 0
              and out["action"] is None)
        out = guard.update(0.1, hp=0.8, healed=True)
        check("血量够时不计数", out["triggers"] == 0)
        out = guard.update(0.2, hp=0.1, healed=False)
        check("这一帧没补药不计数", out["triggers"] == 0)

        out = guard.update(1.0, hp=0.12, healed=True)
        check("补药无效第一次只计数",
              out["triggers"] == 1 and out["action"] is None)
        guard.update(2.0, hp=0.10, healed=True)
        out = guard.update(3.0, hp=0.08, healed=True)
        check("窗口内达到次数触发回城分支",
              out["just_escalated"] and out["action"] == "town", f"{out}")
        out = guard.update(4.0, hp=0.05, healed=True)
        check("latch 后不重复触发",
              out["action"] is None and out["just_escalated"] is False)
        guard.note_failure("回城序列无法开始")
        check("回城失败后停手且状态可见",
              guard.failed and "失败" in guard.status_text())

        stop_guard = LowHPGuard()
        cfg.LOW_HP_FALLBACK_ACTION = "stop"
        for t in (1.0, 2.0, 3.0):
            out = stop_guard.update(t, hp=0.1, healed=True)
        check("LOW_HP_FALLBACK_ACTION=stop 走停机分支",
              out["just_escalated"] and out["action"] == "stop", f"{out}")

        win_guard = LowHPGuard()
        cfg.LOW_HP_FAIL_WINDOW_SEC = 4.0
        win_guard.update(1.0, hp=0.1, healed=True)
        win_guard.update(6.0, hp=0.1, healed=True)
        out = win_guard.update(11.0, hp=0.1, healed=True)
        check("窗口滑出后不累计成兜底",
              out["just_escalated"] is False and out["triggers"] == 1, f"{out}")

        recover = LowHPGuard()
        recover.update(1.0, hp=0.1, healed=True)
        recover.update(2.0, hp=0.9, healed=True)
        out = recover.update(3.0, hp=0.1, healed=True)
        check("血量回升后计数清零",
              out["triggers"] == 1 and out["just_escalated"] is False, f"{out}")

        reset_guard = LowHPGuard()
        for t in (1.0, 2.0, 3.0):
            reset_guard.update(t, hp=0.1, healed=True)
        reset_guard.note_failure("x")
        reset_guard.reset()
        out = reset_guard.update(9.0, hp=0.1, healed=True)
        check("显式 reset 后可以重新统计",
              out["triggers"] == 1 and reset_guard.failed is False)
    finally:
        restore()


def test_phase8_disabled_baseline():
    print("\n【45】三项开关默认关闭 / 关闭态零行为差异 / 接线可见")
    check("DASH_ENABLED 默认关闭", cfg.DASH_ENABLED is False)
    check("LOGIN_GUARD_ENABLED 默认关闭", cfg.LOGIN_GUARD_ENABLED is False)
    check("LOW_HP_FALLBACK_ENABLED 默认关闭", cfg.LOW_HP_FALLBACK_ENABLED is False)
    check("位移技键位默认留空（须真机核对）", str(cfg.KEY_DASH or "") == "")
    check("登录界面 ROI 默认未配置", cfg.LOGIN_GUARD_ROI is None)
    check("低血兜底默认走回城序列", str(cfg.LOW_HP_FALLBACK_ACTION) == "town")
    check("登录守护默认策略为暂停", str(cfg.LOGIN_GUARD_ACTION) == "pause")

    # 即使把键位配好，三个开关都关时也不许出现任何新按键/新动作文本
    restore = _with_cfg(DASH_ENABLED=False, KEY_DASH="q",
                        LOGIN_GUARD_ENABLED=False, LOW_HP_FALLBACK_ENABLED=False,
                        LADDER_TRY_PROB=0.0)
    try:
        clock = FakeClock(0.0)
        c, events = make_controller(clock, stub_press=True)
        _fresh_controller(c)
        fsm = CombatFSM(c, clock=clock, rng=random.Random(5))
        player = det("Player", 200, 400, 50, 80, 0.9, 4)
        mob = det("Pig", 420, 400, 40, 60, 0.9, 3)
        texts = []
        for t, mobs in ((0.0, []), (1.6, []), (3.2, []), (3.4, [mob])):
            texts.append(fsm.update(player, mobs, [], now=t, frame_width=1366))
        check("关闭态巡逻动作文本不变",
              texts[1].startswith("巡逻（无怪 ")
              and "位移技" not in texts[1], texts[1])
        check("关闭态不按位移键", presses(events, "q") == 0, f"{events}")
        check("关闭态位移模块不计数",
              fsm.dash.uses == 0 and fsm.dash.presses == 0)

        login = LoginGuard()
        low = LowHPGuard()
        check("关闭态登录守护不介入",
              login.enabled is False and login.update(0.0, None)["hit"] is False)
        check("关闭态低血兜底不介入",
              low.enabled is False
              and low.update(0.0, hp=0.05, healed=True)["action"] is None)
    finally:
        restore()

    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    with open(os.path.join(root, "src", "main.py"), encoding="utf-8") as fh:
        main_src = fh.read()
    with open(os.path.join(root, "src", "combat_fsm.py"), encoding="utf-8") as fh:
        fsm_src = fh.read()
    check("main 接入登录守护且受开关保护",
          "LoginGuard()" in main_src and "self.login_guard.enabled" in main_src
          and "_login_guard_step" in main_src)
    check("main 接入低血兜底且受开关保护",
          "LowHPGuard()" in main_src and "self.low_hp.enabled" in main_src
          and "_low_hp_step" in main_src)
    check("低血兜底复用既有回城安全序列",
          '_start_channel("town")' in main_src
          and "TOWN_RETURN_STEPS" in main_src)
    check("状态机只加最小钩子（定义 1 处 + 调用 3 处）",
          fsm_src.count("_dash_hint(") == 4, f"{fsm_src.count('_dash_hint(')}")
    check("状态机引用新模块而不重写自身结构",
          "from .dash import DashSkill" in fsm_src
          and fsm_src.count("def update(") == 1)


# ───────────────────── 第八阶段：过图自动识图热切 ─────────────────────

def make_minimap_frame(width=200, height=150, pattern=0, shift=0, glow=None):
    """合成帧：只在左上 1/2 区域画“小地图布局”，其余压成深灰。

    pattern 换三种结构完全不同的布局（棋盘/横条/稀疏竖条），用来代表不同的地图；
    glow 是主角黄点（验证块中位数不会被小亮点带偏），shift 模拟位置轻微抖动。
    返回 list[list[[B,G,R]]]，与 numpy 数组一样可按 frame[y][x] 取像素。
    """
    layout = int(pattern) % 3
    rows = []
    for y in range(height):
        row = []
        for x in range(width):
            value = 20
            if x < width // 2 and y < height // 2:
                if layout == 0:
                    level = (((x + shift) // 12) + (y // 12)) % 2
                elif layout == 1:
                    level = (y // 10) % 2
                else:
                    level = 1 if ((x + shift) // 13) % 2 else 0
                value = 35 if level == 0 else 220
            row.append([value, value, value])
        rows.append(row)
    if glow is not None:
        gx, gy = glow
        for gy2 in range(gy - 2, gy + 3):
            for gx2 in range(gx - 2, gx + 3):
                rows[gy2][gx2] = [40, 240, 250]      # 黄点（BGR）
    return rows


def _write_two_topologies(directory):
    """写两张合法拓扑 + 一张坏 JSON，供多图索引/识图用例共用。"""
    import json as _json
    with open(os.path.join(directory, "one.json"), "w", encoding="utf-8") as fh:
        _json.dump({"platforms": [
            {"platform_id": 1, "y_band": 1001, "x_min": 0, "x_max": 900},
            {"platform_id": 2, "y_band": 1004, "x_min": 0, "x_max": 1200}],
            "edges": [{"from": 1, "to": 2, "type": "ladder", "x": 800}]}, fh)
    with open(os.path.join(directory, "two.json"), "w", encoding="utf-8") as fh:
        _json.dump({"platforms": [
            {"platform_id": 1, "y_band": 1004, "x_min": 100, "x_max": 500}]}, fh)


def test_map_fingerprint():
    print("\n【42】小地图指纹：采集/打分/指纹库/OCR 回调")
    import tempfile
    old = (cfg.MAP_FP_SIZE, cfg.MINIMAP_ROI, cfg.MAP_FP_MIN_SCORE,
           cfg.MAP_FP_MARGIN, cfg.MAP_OCR_ENABLED)
    cfg.MAP_FP_SIZE, cfg.MINIMAP_ROI = (8, 6), (0.0, 0.0, 0.5, 0.5)
    cfg.MAP_FP_MIN_SCORE, cfg.MAP_FP_MARGIN, cfg.MAP_OCR_ENABLED = 0.85, 0.03, False
    directory = tempfile.mkdtemp(prefix="auto_fp_")
    try:
        frame_a = make_minimap_frame(pattern=0, glow=(40, 40))
        frame_a2 = make_minimap_frame(pattern=0, glow=(70, 55))   # 黄点换位置
        frame_b = make_minimap_frame(pattern=1)
        frame_x = make_minimap_frame(pattern=2)                   # 明显不同的图

        fp_a = minimap_fingerprint(frame_a)
        check("指纹尺寸按 MAP_FP_SIZE + dHash 位串",
              fp_a is not None and fp_a["size"] == [8, 6]
              and len(fp_a["hash"]) == 6 * 7
              and len(fp_a["gray"]) == 8 * 6, f"{fp_a and fp_a['size']}")
        check("黄点换位置不影响指纹（块中位数）",
              fingerprint_similarity(fp_a, minimap_fingerprint(frame_a2)) >= 0.95,
              f"{fingerprint_similarity(fp_a, minimap_fingerprint(frame_a2))}")
        check("不同地图指纹分数明显偏低",
              fingerprint_similarity(fp_a, minimap_fingerprint(frame_b))
              < cfg.MAP_FP_MIN_SCORE,
              f"{fingerprint_similarity(fp_a, minimap_fingerprint(frame_b))}")
        check("尺寸不一致的指纹返回 None（不瞎比）",
              fingerprint_similarity(fp_a, {"size": [4, 4], "hash": [1],
                                            "gray": [1.0]}) is None)
        check("帧为空/ROI 不可用时返回 None",
              minimap_fingerprint(None) is None
              and minimap_fingerprint([[0, 0]], roi=(0.0, 0.0, 0.0, 0.0)) is None)

        _write_two_topologies(directory)
        ok, info = save_fingerprint(directory, "one", frame_a)
        check("采集入口写出 <name>.fp.json",
              ok and info.endswith("one.fp.json") and os.path.isfile(info),
              f"{info}")
        save_fingerprint(directory, "two", frame_b)
        with open(fingerprint_path(directory, "badfp"), "w",
                  encoding="utf-8") as fh:
            fh.write("{oops")
        library, errors = load_fingerprints(directory)
        check("损坏指纹被跳过且记错误",
              set(library) == {"one", "two"} and bool(errors), f"{errors}")

        manager = TopologyManager(directory)
        check("拓扑与指纹一起被索引",
              set(manager.names) == {"one", "two"}
              and set(manager.fingerprints) == {"one", "two"},
              f"{manager.names}/{manager.fingerprints}")
        hit = manager.recognize(frame_a)
        check("指纹命中返回对应地图名",
              hit.name == "one" and hit.source == "minimap"
              and hit.score >= cfg.MAP_FP_MIN_SCORE, f"{hit.as_dict()}")
        check("候选按分数降序且可打印",
              hit.candidates[0][0] == "one"
              and hit.candidate_text().startswith("[one:"),
              hit.candidate_text())

        miss = manager.recognize(frame_x)
        check("低置信不返回地图并给出原因",
              miss.name == "" and "置信度不足" in miss.reason,
              f"{miss.as_dict()}")
        check("低置信仍保留候选与分数供日志/HUD",
              bool(miss.candidates) and miss.candidate_text(), miss.candidate_text())

        # 两张图指纹完全相同时不许猜（MAP_FP_MARGIN）
        save_fingerprint(directory, "two", frame_a)
        manager.scan()
        tie = manager.recognize(frame_a)
        check("候选打平（分差 < MAP_FP_MARGIN）不切图",
              tie.name == "" and "打平" in tie.reason, f"{tie.as_dict()}")
        save_fingerprint(directory, "two", frame_b)
        manager.scan()

        # 指纹库为空：安全失效
        empty_dir = tempfile.mkdtemp(prefix="auto_fp_empty_")
        _write_two_topologies(empty_dir)
        empty = TopologyManager(empty_dir)
        empty_hit = empty.recognize(frame_a)
        check("指纹库为空时安全降级（不报错、不建议地图）",
              empty_hit.name == "" and "指纹库为空" in empty_hit.reason,
              f"{empty_hit.as_dict()}")
        missing = TopologyManager(os.path.join(empty_dir, "missing"))
        check("目录不存在也安全降级",
              missing.names == [] and missing.fingerprints == {}
              and missing.recognize(frame_a).name == "")

        # OCR 回调：默认关闭 → 不调用；打开并注入 → 可用
        called = []

        def fake_ocr(_frame):
            called.append(1)
            return "two"

        off = manager.recognize(frame_x, ocr=fake_ocr)
        check("OCR 默认关闭：不调用回调也不切图",
              not called and off.name == "", f"{off.as_dict()}")
        cfg.MAP_OCR_ENABLED = True
        on = manager.recognize(frame_x, ocr=fake_ocr)
        check("注入 OCR 回调后作为兜底识别来源",
              called and on.name == "two" and on.source == "ocr",
              f"{on.as_dict()}")
        ghost = manager.recognize(frame_x, ocr=lambda _f: "ghost_map")
        check("OCR 结果不在拓扑索引时不加载",
              ghost.name == "" and "不在拓扑索引" in ghost.reason,
              f"{ghost.as_dict()}")
        no_cb = manager.recognize(frame_x)
        check("启用 OCR 但未注入回调时走返回 None 的占位实现",
              no_cb.name == "" and "未注入" in no_cb.reason,
              f"{no_cb.as_dict()}")
    finally:
        (cfg.MAP_FP_SIZE, cfg.MINIMAP_ROI, cfg.MAP_FP_MIN_SCORE,
         cfg.MAP_FP_MARGIN, cfg.MAP_OCR_ENABLED) = old


def test_map_switch_watcher():
    print("\n【43】过图判定：突变 → 稳定 MAP_STABLE_SEC → 触发")
    a = tuple([10] * 144)
    b = tuple([200] * 144)
    watcher = MapSwitchWatcher(min_diff=6.0, stable_diff=1.2, stable_sec=3.0,
                               settle_max_sec=20.0)
    event = {"trigger": False}
    for t in range(0, 5):
        event = watcher.update(float(t), a)
    check("没有突变时不触发", not event["trigger"] and watcher.state == "idle")
    event = watcher.update(5.0, b)
    check("签名差 ≥ MAP_CHANGE_MIN_DIFF 记为过图",
          event["just_changed"] and watcher.changed, f"{event}")
    event = watcher.update(6.0, b)
    event = watcher.update(7.5, b)
    check("稳定不足 MAP_STABLE_SEC 不触发",
          not event["trigger"] and event["stable_for"] < 3.0, f"{event}")
    event = watcher.update(8.2, b)
    check("稳定满 MAP_STABLE_SEC 才触发识图",
          event["trigger"] and watcher.trigger_count == 1, f"{event}")
    check("触发后回到 idle 并重置基准",
          watcher.state == "idle" and not watcher.changed)
    event = watcher.update(9.0, b)
    check("同一段过图只触发一次", not event["trigger"])

    # 过图后画面一直在动（读图动画）：不触发，超时放弃
    moving = MapSwitchWatcher(min_diff=6.0, stable_diff=1.2, stable_sec=3.0,
                              settle_max_sec=4.0)
    moving.update(0.0, a)
    moving.update(0.5, a)
    moving.update(1.0, b)
    flipped = tuple([10] * 72 + [200] * 72)
    abandoned = False
    for i in range(20):
        event = moving.update(1.5 + i * 0.5, b if i % 2 else flipped)
        if event["trigger"]:
            break
        abandoned = abandoned or event["abandoned"]
    check("画面持续变化时不触发识图",
          not event["trigger"] and moving.trigger_count == 0) 
    check("过图后长期不稳定会放弃本次判定",
          abandoned or event["abandoned"], f"{event}")

    # 爬梯/暂停/接管：一律不判定
    for reason in ("爬梯/换台途中", "路人保护暂停", "外部接管", "异常暂停"):
        guard = MapSwitchWatcher(min_diff=6.0, stable_diff=1.2, stable_sec=3.0)
        guard.update(0.0, a)
        guard.update(1.0, b)
        blocked = guard.update(2.0, b, blocked=reason)
        for i in range(6):
            blocked = guard.update(3.0 + i * 0.5, b, blocked=reason)
        check(f"{reason} 中不触发识图",
              not blocked["trigger"] and guard.state == "idle"
              and guard.blocked_reason == reason, f"{blocked}")
    unlocked = MapSwitchWatcher(min_diff=6.0, stable_diff=1.2, stable_sec=3.0)
    unlocked.update(0.0, a)
    unlocked.update(1.0, b)
    unlocked.update(1.5, b, blocked="爬梯/换台途中")
    event = {"trigger": False}
    for i in range(8):
        event = unlocked.update(2.0 + i * 0.5, b)
    check("解除阻断后不会补触发上一段过图", not event["trigger"], f"{event}")

    # 过图动画回弹：动一阵又回到突变前的画面 → 不算换图
    revert = MapSwitchWatcher(min_diff=6.0, stable_diff=1.2, stable_sec=3.0)
    revert.update(0.0, a)
    revert.update(1.0, tuple([18] * 144))
    value = 18.0
    t = 1.5
    reverted = False
    for _ in range(14):
        value -= 1.0            # 每帧只差 1.0：低于稳定阈值，但总量回到突变前
        event = revert.update(t, tuple([value] * 144))
        reverted = reverted or event["reverted"]
        t += 0.5
    check("画面回弹到突变前不误判过图",
          not event["trigger"] and (reverted or event["reverted"]),
          f"{event}")

    nothing = MapSwitchWatcher()
    check("无签名帧不推进也不抛异常",
          nothing.update(0.0, None)["state"] == "idle")


def test_map_switch_integration():
    print("\n【44】切图清缓存 / F5-F6 仍可用 / diagnose 字段")
    import tempfile
    old = (cfg.MAP_FP_SIZE, cfg.MINIMAP_ROI)
    cfg.MAP_FP_SIZE, cfg.MINIMAP_ROI = (8, 6), (0.0, 0.0, 0.5, 0.5)
    directory = tempfile.mkdtemp(prefix="auto_switch_")
    try:
        _write_two_topologies(directory)
        save_fingerprint(directory, "one", make_minimap_frame(pattern=0))
        manager = TopologyManager(directory)
        topo_one = manager.load("one")
        topo_two = manager.load("two")

        clock = FakeClock(0.0)
        c, _ = make_controller(clock, stub_press=True)
        fsm = CombatFSM(c, clock=clock, rng=random.Random(0))
        fsm._path = [{"action": "ladder", "x": 800.0, "x_min": 0.0,
                      "x_max": 0.0, "to": 2}]
        fsm._avoid_until = {1001: 99.0}
        fsm._blocked_goals = {2: 99.0}
        fsm.state = "switch"
        fsm.reset_after_map_change(0.0, topo_two)
        check("自动切图后清空寻路路径", fsm._path == [], f"{fsm._path}")
        check("自动切图后清空平台避让与受阻缓存",
              fsm._avoid_until == {} and fsm._blocked_goals == {},
              f"{fsm._avoid_until}/{fsm._blocked_goals}")
        check("自动切图后看门狗复位", fsm.watchdog.anchor is None)
        check("自动切图后换用新拓扑", fsm.topology is topo_two)

        fsm._switch_until = 5.0
        check("换台中 busy_climbing=True（识图让路）", fsm.busy_climbing)
        fsm._switch_until = 0.0
        check("常规战斗/巡逻 busy_climbing=False", not fsm.busy_climbing)

        manager.current = "one"
        topo, message = manager.reload()
        check("F5 重载在当前拓扑仍可用",
              topo is not None and manager.current == "one", message)
        before = manager.current
        topo2, message2 = manager.switch_next()
        check("F6 切下一张仍可用",
              topo2 is not None and manager.current != before, message2)
        check("识图失败/空指纹库不影响手动切换",
              topo_one is not None and TopologyManager(
                  os.path.join(directory, "missing")).reload()[0] is None)

        lines = build_diagnose_lines(
            layer_source="minimap", layer_band=1004,
            topology=topo_two, topology_name="two",
            map_switch={"enabled": True, "state": "stabilizing",
                        "changed": True, "stable_for": 1.5,
                        "name": "one", "score": 0.93, "source": "minimap",
                        "candidates": [("one", 0.93), ("two", 0.51)],
                        "fingerprints": 1, "maps": 2, "blocked": "",
                        "reason": ""})
        text = "\n".join(lines)
        check("诊断含过图判定中与状态",
              "过图判定中=yes" in text and "state=stabilizing" in text, text)
        check("诊断含候选地图与匹配分数",
              "one:0.93" in text and "two:0.51" in text, text)
        check("诊断含当前拓扑来源", "src=minimap" in text, text)
        check("诊断含指纹库覆盖", "fp=1/2" in text, text)
        default_text = "\n".join(build_diagnose_lines())
        check("未提供识图信息时诊断行仍输出且默认关闭",
              "map switch enabled=False" in default_text, default_text)
    finally:
        cfg.MAP_FP_SIZE, cfg.MINIMAP_ROI = old


def _import_main_for_test():
    """导入 src.main；Linux 沙箱缺 pywin32/mss 时补最小模块桩。

    桩只提供模块名与 pywintypes.error，窗口/截图/按键函数都没有实现；测试只
    调用纯逻辑方法（_apply_topology/_reload_topology/_map_switch_step/热键
    回调），不会触达真实窗口。Windows 上真实依赖存在，本函数不装桩。
    """
    stubs = []
    for name in ("pywintypes", "win32gui", "win32con", "mss"):
        try:
            __import__(name)
            continue
        except Exception:                                        # noqa: BLE001
            pass
        module = types.ModuleType(name)
        if name == "pywintypes":
            module.error = type("error", (Exception,), {})
        sys.modules[name] = module
        stubs.append(name)
    try:
        from src import main as main_mod
        return main_mod, ""
    except Exception as exc:                                     # noqa: BLE001
        for name in stubs:
            sys.modules.pop(name, None)
        return None, f"{type(exc).__name__}: {exc}"


def _make_main_stub(main_mod, fsm, controller, manager):
    """造一个“只够主循环跑”的 AutoMapleStory 实例。

    故意不建 map_watcher：复现 P0 现场（属性只在某个初始化分支里创建，
    主循环却每帧无条件访问）。其余属性按 __init__ 的形态补齐。
    """
    app = main_mod.AutoMapleStory.__new__(main_mod.AutoMapleStory)
    app.dry_run = True
    app.recorder = None
    app.override = types.SimpleNamespace(active=False)
    app.channel_action = types.SimpleNamespace(active=False)
    app.anomaly = types.SimpleNamespace(paused=False)
    app.crowd_guard = types.SimpleNamespace(pause_requested=False)
    app._crowd_escalated = False
    app.fsm = fsm
    app.controller = controller
    app.topology_manager = manager
    app.topology_source = "manual"
    app.topology_score = None
    app.map_recognition = MapRecognition()
    app.map_ocr = None
    app._last_map_switch_at = float("-inf")
    app._map_switch_note = ""
    app._map_blocked_reason = ""
    app._map_blocked_at = 0.0
    app.last_signature = None
    return app


def _drive_map_switch_frames(app, sig_a, sig_b, base=0.0):
    """稳定 → 突变 → 再稳定满 MAP_STABLE_SEC；没短路的话这里必然触发识图。"""
    tips = [(base + 0.0, sig_a), (base + 0.5, sig_a), (base + 1.0, sig_a),
            (base + 1.5, sig_b)]
    tips += [(base + 2.0 + i * 0.5, sig_b) for i in range(7)]
    last = None
    for tick, sig in tips:
        last = app._map_switch_step(tick, sig, None)
    return last


def test_map_switch_no_topology():
    print("\n【45】纯分层模式（无拓扑）主循环不炸（P0 回归）")
    import tempfile
    main_mod, import_error = _import_main_for_test()
    if main_mod is None:
        check("可导入 src.main（pywin32/mss 齐全）", False, import_error)
        return
    old = (cfg.MAP_TOPOLOGY, cfg.MAP_TOPOLOGY_PATH,
           cfg.MAP_AUTO_SWITCH_ENABLED, cfg.MAP_FP_SIZE, cfg.MINIMAP_ROI)
    cfg.MAP_TOPOLOGY, cfg.MAP_TOPOLOGY_PATH = {}, ""
    cfg.MAP_AUTO_SWITCH_ENABLED = True
    cfg.MAP_FP_SIZE, cfg.MINIMAP_ROI = (8, 6), (0.0, 0.0, 0.5, 0.5)
    empty_dir = tempfile.mkdtemp(prefix="auto_notopo_")
    switch_dir = tempfile.mkdtemp(prefix="auto_p0_topo_")
    try:
        sig_a = tuple([10] * 144)
        sig_b = tuple([200] * 144)

        clock = FakeClock(0.0)
        controller, _events = make_controller(clock, stub_press=True)
        fsm = CombatFSM(controller, clock=clock, rng=random.Random(0))
        check("纯分层模式：状态机没有生效拓扑",
              not fsm.topology.active and fsm.topology.platforms == [])

        app = _make_main_stub(main_mod, fsm, controller,
                              TopologyManager(empty_dir))
        check("复现 P0 现场：实例上确实没有 map_watcher",
              not hasattr(app, "map_watcher"))
        calls = []
        app._auto_recognize_map = lambda *a, **k: calls.append(1)
        error = ""
        try:
            last = _drive_map_switch_frames(app, sig_a, sig_b)
        except Exception as e:                                   # noqa: BLE001
            last, error = None, f"{type(e).__name__}: {e}"
        check("无拓扑时驱动 11 帧不抛异常", not error, error)
        check("无拓扑时 _map_switch_step 直接短路返回 None", last is None,
              f"{last}")
        check("无拓扑时不进入识图逻辑", calls == [], f"{calls}")
        check("无拓扑时不会顺手创建过图判定器",
              not hasattr(app, "map_watcher"))
        check("无拓扑时 HUD 行可正常生成",
              app._map_hud_text().startswith("map -"), app._map_hud_text())

        # 有拓扑 + 指纹：同一条驱动路径必须仍然能触发识图（功能没被关死）
        _write_two_topologies(switch_dir)
        save_fingerprint(switch_dir, "one", make_minimap_frame(pattern=0))
        manager = TopologyManager(switch_dir)
        fsm2 = CombatFSM(controller, clock=clock, rng=random.Random(0))
        app2 = _make_main_stub(main_mod, fsm2, controller, manager)
        calls2 = []
        app2._auto_recognize_map = lambda *a, **k: calls2.append(1)
        _drive_map_switch_frames(app2, sig_a, sig_b)
        check("有拓扑时过图稳定后仍会进识图", calls2 == [1], f"{calls2}")
        check("有拓扑时过图判定器状态回到 idle",
              app2.map_watcher.state == "idle" and app2.map_watcher.trigger_count == 1)

        # 关闭开关：与“加这个功能之前”完全一致
        cfg.MAP_AUTO_SWITCH_ENABLED = False
        app3 = _make_main_stub(main_mod, fsm2, controller, manager)
        calls3 = []
        app3._auto_recognize_map = lambda *a, **k: calls3.append(1)
        _drive_map_switch_frames(app3, sig_a, sig_b)
        check("开关关闭时不进识图逻辑", calls3 == [], f"{calls3}")
        check("开关关闭时也不创建判定器", not hasattr(app3, "map_watcher"))
    finally:
        (cfg.MAP_TOPOLOGY, cfg.MAP_TOPOLOGY_PATH,
         cfg.MAP_AUTO_SWITCH_ENABLED, cfg.MAP_FP_SIZE, cfg.MINIMAP_ROI) = old


def test_foreign_map_json_rejected():
    print("\n【46】外部地图 JSON（MSBot 风格）不会被误当拓扑")
    import json as _json
    import tempfile
    directory = tempfile.mkdtemp(prefix="auto_foreign_")
    names = ("0", "10000", "1000000", "100000000", "100000001")
    for name in names:
        with open(os.path.join(directory, f"{name}.json"), "w",
                  encoding="utf-8") as fh:
            _json.dump({"name": name, "town": False,
                        "portals": [{"x": 1, "y": 2, "name": "in"}],
                        "footholds": [{"x1": 0, "y1": 100, "x2": 500, "y2": 100}],
                        "ladders": []}, fh)
    with open(os.path.join(directory, "broken.json"), "w",
              encoding="utf-8") as fh:
        fh.write("{not json")

    manager = TopologyManager(directory)
    check("外部 JSON 仍会被索引成候选名（当前行为）",
          set(names) <= set(manager.names), f"{manager.names[:6]}")
    loaded = [manager.load(name) for name in names]
    check("load() 对这类文件全部返回 None（不会误加载）",
          all(topo is None for topo in loaded), f"{loaded}")
    check("失败原因写进 errors，且提示不是拓扑文件",
          len(manager.errors) >= len(names)
          and all("platforms" in err or "失败" in err
                  for err in manager.errors[-len(names):]),
          f"{manager.errors[-2:]}")
    topo, message = manager.switch_next()
    check("F6 轮换到外部 JSON 时不抛异常并给出失败原因",
          topo is None and "失败" in message, message)
    check("失败后 current 不会被改成外部地图名", manager.current == "",
          manager.current)
    check("外部 JSON 不会被当成指纹库", manager.fingerprints == {})


def test_apply_topology_signature():
    print("\n【47】P0：_apply_topology 真实签名 / F5-F6 与自动识图共用一条路径")
    import tempfile
    main_mod, import_error = _import_main_for_test()
    if main_mod is None:
        check("可导入 src.main 走真实 _apply_topology", False, import_error)
        return
    directory = tempfile.mkdtemp(prefix="auto_p0_apply_")
    _write_two_topologies(directory)
    save_fingerprint(directory, "one", make_minimap_frame(pattern=0))
    manager = TopologyManager(directory)
    clock = FakeClock(50.0)
    controller, _events = make_controller(clock, stub_press=True)
    fsm = CombatFSM(controller, clock=clock, rng=random.Random(0))
    app = _make_main_stub(main_mod, fsm, controller, manager)
    app.anomaly = types.SimpleNamespace(
        paused=False, reset_baselines=lambda *a, **k: None)

    # 1) 默认签名（两参数）不能再 NameError：source/score 都有默认值
    topo = manager.load("one")
    error = ""
    try:
        app._apply_topology(topo, "手动两参数")
    except Exception as exc:                                     # noqa: BLE001
        error = f"{type(exc).__name__}: {exc}"
    check("_apply_topology(topo, message) 两参数可调用", not error, error)
    check("两参数调用后来源记为 manual", app.topology_source == "manual",
          app.topology_source)
    check("两参数调用后 score 为 None", app.topology_score is None,
          repr(app.topology_score))
    check("两参数调用后寻路拓扑已生效",
          fsm.topology.active and len(fsm.topology.platforms) == 2,
          f"{fsm.topology.platforms}")

    # 2) 自动识图的 source/score 三个关键字参数必须被接住（原 TypeError 现场）
    error = ""
    try:
        app._apply_topology(topo, "自动识图", source="minimap", score=0.93)
    except Exception as exc:                                     # noqa: BLE001
        error = f"{type(exc).__name__}: {exc}"
    check("_apply_topology(source=, score=) 可调用", not error, error)
    check("自动识图来源被记录", app.topology_source == "minimap",
          app.topology_source)
    check("自动识图分数被记录",
          app.topology_score is not None
          and abs(app.topology_score - 0.93) < 1e-6,
          repr(app.topology_score))

    # 3) _reload_topology 走真实实现（不是 lambda 替换）
    manager2 = TopologyManager(directory)
    app2 = _make_main_stub(main_mod, fsm, controller, manager2)
    app2.anomaly = types.SimpleNamespace(
        paused=False, reset_baselines=lambda *a, **k: None)
    error = ""
    try:
        ok = app2._reload_topology()
    except Exception as exc:                                     # noqa: BLE001
        ok, error = False, f"{type(exc).__name__}: {exc}"
    check("_reload_topology 真实路径不抛 TypeError/NameError", not error, error)
    check("_reload_topology 成功并记为 manual",
          bool(ok) and app2.topology_source == "manual",
          f"ok={ok} src={app2.topology_source}")
    check("_reload_topology 真的重置了寻路拓扑",
          fsm.topology.active and manager2.current in ("one", "two"),
          f"current={manager2.current}")

    # 4) _cycle_topology 真实路径
    before_cycle = manager2.current
    error = ""
    try:
        ok = app2._cycle_topology()
    except Exception as exc:                                     # noqa: BLE001
        ok, error = False, f"{type(exc).__name__}: {exc}"
    check("_cycle_topology 真实路径不抛异常", not error, error)
    check("_cycle_topology 切换到另一张图并记为 manual",
          bool(ok) and app2.topology_source == "manual"
          and manager2.current not in ("", before_cycle)
          and manager2.current in ("one", "two"),
          f"{before_cycle} -> {manager2.current}")

    # 5) 自动识图端到端：recognize → load → _apply_topology(source/score)
    manager3 = TopologyManager(directory)
    app3 = _make_main_stub(main_mod, fsm, controller, manager3)
    app3.anomaly = types.SimpleNamespace(
        paused=False, reset_baselines=lambda *a, **k: None)
    error = ""
    try:
        switched = app3._auto_recognize_map(100.0,
                                            make_minimap_frame(pattern=0))
    except Exception as exc:                                     # noqa: BLE001
        switched, error = False, f"{type(exc).__name__}: {exc}"
    check("自动识图真实路径不抛 TypeError（原 P0 现场）", not error, error)
    check("自动识图命中后热切拓扑", bool(switched) and manager3.current == "one",
          f"switched={switched} current={manager3.current}")
    check("自动识图来源/分数进入实例状态",
          app3.topology_source == "minimap"
          and (app3.topology_score or 0) > 0.9,
          f"{app3.topology_source}/{app3.topology_score}")
    check("自动切图后记录冷却时间", app3._last_map_switch_at == 100.0,
          repr(app3._last_map_switch_at))


def test_hotkey_failure_visible():
    print("\n【48】F5/F6 失败必须可见（不能被 except: pass 吞掉）")
    import logging
    main_mod, import_error = _import_main_for_test()
    if main_mod is None:
        check("可导入 src.main 走真实热键回调", False, import_error)
        return

    class _Key:
        f5 = "f5"
        f6 = "f6"
        f12 = "f12"

    captured = {}

    class _Listener:
        def __init__(self, on_press=None):
            captured["cb"] = on_press
            self.daemon = False

        def start(self):
            captured["started"] = True

        def stop(self):
            pass

    fake_pynput = types.ModuleType("pynput")
    fake_keyboard = types.ModuleType("pynput.keyboard")
    fake_keyboard.Key = _Key
    fake_keyboard.Listener = _Listener
    fake_pynput.keyboard = fake_keyboard
    saved = {name: sys.modules.get(name)
             for name in ("pynput", "pynput.keyboard")}
    sys.modules["pynput"] = fake_pynput
    sys.modules["pynput.keyboard"] = fake_keyboard

    records = []

    class _Capture(logging.Handler):
        def emit(self, record):
            records.append(record.getMessage())

    logger = logging.getLogger("auto-maple")
    old_level = logger.level
    handler = _Capture()
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    try:
        app = main_mod.AutoMapleStory.__new__(main_mod.AutoMapleStory)
        app.running = True
        app.controller = types.SimpleNamespace(release_all=lambda: True)
        app.topology_manager = types.SimpleNamespace(
            reload=lambda: (_ for _ in ()).throw(RuntimeError("boom-f5")),
            switch_next=lambda: (_ for _ in ()).throw(RuntimeError("boom-f6")))
        app._install_stop_hotkey()
        check("热键监听已启动（F5/F6 回调存在）",
              captured.get("started") and callable(captured.get("cb")))
        callback = captured.get("cb")
        error = ""
        try:
            callback(_Key.f5)
        except Exception as exc:                                 # noqa: BLE001
            error = f"{type(exc).__name__}: {exc}"
        check("F5 失败不把监听线程打崩", not error, error)
        check("F5 失败写日志而不是静默",
              any("热键处理失败" in line and "boom-f5" in line
                  for line in records), f"{records[-3:]}")
        records.clear()
        callback(_Key.f6)
        check("F6 失败同样写日志",
              any("热键处理失败" in line and "boom-f6" in line
                  for line in records), f"{records[-3:]}")
        callback(_Key.f12)
        check("F12 停止仍有效（热键回调没被整体改坏）",
              app.running is False)
    finally:
        logger.removeHandler(handler)
        logger.setLevel(old_level)
        for name, module in saved.items():
            if module is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = module


def test_event_format():
    print("\n【49】事件日志：单行 key=value / 固定字段顺序 / seq 与 dur_ms")
    import logging
    import re
    from src.run_logging import CORE_FIELDS, EventLogger

    class _Capture(logging.Handler):
        def __init__(self):
            super().__init__()
            self.lines = []

        def emit(self, record):
            self.lines.append(record.getMessage())

    capture = _Capture()
    logger = logging.getLogger("auto-maple.test-event")
    logger.handlers.clear()
    logger.addHandler(capture)
    logger.setLevel(logging.INFO)
    logger.propagate = False
    clock = FakeClock(1.0)
    events = EventLogger(sid="abcd1234", logger=logger, clock=clock)

    line = events.event(
        "map_switch", phase="enter", from_="one", to="two", src="minimap",
        score=0.93, margin=0.12, fp=1, diff=35.2, stable_ms=3000,
        dur_ms=1200, result="ok", msg="hello world")
    keys = re.findall(r"(\w+)=", line)
    check("事件字段顺序与固定清单一致", keys == list(CORE_FIELDS),
          f"{keys}")
    check("事件是单行（msg 里的内容不会换行）", "\n" not in line, line)
    check("ts 是 ISO 时间戳", line.startswith("ts=")
          and "T" in line.split()[0], line[:40])
    check("lvl=EVENT / sid 固定 / seq 从 1 开始",
          " lvl=EVENT " in line and " sid=abcd1234 " in line
          and " seq=1 " in line, line[:120])
    check("from/to 用关键字别名输出",
          " from=one " in line and " to=two " in line, line)
    check("msg 是最后一个字段且带引号", line.endswith('msg="hello world"'),
          line[-40:])
    clock.set(1.25)
    check("dur_ms 用 monotonic 计算",
          abs(events.elapsed_ms(1.0) - 250.0) < 1.0,
          f"{events.elapsed_ms(1.0)}")
    second = events.event("session", result="ok", msg="")
    check("seq 单调递增", " seq=2 " in second, second[:120])
    extra = events.event(
        "stuck_escape", no_move_s=1.2, move_px=3.0, climb_fails=3,
        escape_count=2, action="reverse_move", msg="卡死")
    check("事件专属字段（no_move_s/action 等）都输出",
          all(key in extra for key in (
              "no_move_s=1.2", "move_px=3.0", "climb_fails=3",
              "escape_count=2", "action=reverse_move")), extra)
    check("专属字段之后 msg 仍是最后一项", extra.endswith('msg="卡死"'), extra)


def test_run_logging_channels():
    print("\n【50】运行日志：双通道/异步/心跳分流/不重复/抬键文案保留")
    import glob
    import logging
    import logging.handlers
    import tempfile
    from src import run_logging
    from tools.webui_control_server import classify_release

    directory = tempfile.mkdtemp(prefix="auto_log_")
    session = run_logging.setup_logging(directory, "INFO", force=True)
    logger = session["logger"]
    try:
        check("日志器 propagate=False（不重复写 root）",
              logger.propagate is False)
        check("只在 auto-maple 挂一个 QueueHandler",
              len(logger.handlers) == 1
              and isinstance(logger.handlers[0],
                             logging.handlers.QueueHandler))
        handlers = session["handlers"]
        daily = next(h for h in handlers
                     if isinstance(h, run_logging.DailyFileHandler))
        rolling = next(h for h in handlers
                       if isinstance(h, run_logging.RollingFileHandler))
        check("按天文件保留 14 天", daily.keep_days == 14, daily.keep_days)
        check("run.log 按 10MB×5 滚动",
              rolling.maxBytes == 10 * 1024 * 1024
              and rolling.backupCount == 5,
              f"{rolling.maxBytes}/{rolling.backupCount}")
        check("文件 UTF-8 + backslashreplace",
              daily.encoding.lower() == "utf-8"
              and daily.errors == "backslashreplace"
              and rolling.errors == "backslashreplace",
              f"{daily.encoding}/{daily.errors}/{rolling.errors}")
        check("异步写盘线程已启动",
              session["listener"] is not None
              and session["listener"]._thread.is_alive())

        again = run_logging.setup_logging(directory, "INFO")
        check("重复 setup 不会重复挂 handler",
              again is session and len(logger.handlers) == 1)
        check("重复 setup 不会产生第三个运行日志文件",
              len(glob.glob(os.path.join(directory, "run_*.log"))) == 1,
              glob.glob(os.path.join(directory, "run_*.log")))

        logger.info("✅ 已退出；左右/下键已兜底抬起，共处理 3 帧")
        logger.error("⚠️ 已退出，但抬键失败：请手动确认角色没有继续移动/"
                     "没有按着下键（共 3 帧）")
        run_logging.heartbeat("[状态] 心跳测试 fps=30.0 推理=40.0ms")
    finally:
        run_logging.shutdown_logging()

    daily_path = session["paths"]["daily"]
    rolling_path = session["paths"]["rolling"]
    heartbeat_path = session["paths"]["heartbeat"]
    check("按天文件已落盘", os.path.isfile(daily_path), daily_path)
    check("run.log 已落盘", os.path.isfile(rolling_path), rolling_path)
    check("心跳心跳文件已落盘", os.path.isfile(heartbeat_path), heartbeat_path)
    daily_lines = open(daily_path, encoding="utf-8").read().splitlines()
    rolling_lines = open(rolling_path, encoding="utf-8").read().splitlines()
    heartbeat_lines = open(heartbeat_path,
                           encoding="utf-8").read().splitlines()
    check("按天文件首行 channel=live",
          daily_lines[0].startswith("# channel=live"), daily_lines[:1])
    check("run.log 首行 channel=audit",
          rolling_lines[0].startswith("# channel=audit"), rolling_lines[:1])
    check("心跳文件首行标注自己的通道",
          heartbeat_lines[0].startswith("# channel=heartbeat"),
          heartbeat_lines[:1])
    daily_text = "\n".join(daily_lines)
    check("收尾中文文案原样进文件（webui 靠它判 released）",
          "已退出；左右/下键已兜底抬起" in daily_text
          and "已退出，但抬键失败" in daily_text)
    check("心跳不占事件日志",
          "[状态] 心跳测试" in "\n".join(heartbeat_lines)
          and "[状态] 心跳测试" not in daily_text)
    check("webui classify_release 仍能判定失败（失败优先）",
          classify_release(daily_lines[-20:]) is False)

    # 只有成功标记的日志：新格式行不能把 classify_release 带偏
    directory2 = tempfile.mkdtemp(prefix="auto_log_ok_")
    session2 = run_logging.setup_logging(directory2, "INFO", force=True)
    try:
        session2["logger"].info(
            "✅ 已退出；左右/下键已兜底抬起，共处理 5 帧")
    finally:
        run_logging.shutdown_logging()
    ok_lines = open(session2["paths"]["daily"],
                    encoding="utf-8").read().splitlines()
    check("webui classify_release 对新日志仍能识别成功",
          classify_release(ok_lines) is True, ok_lines[-3:])


def test_preflight_static():
    print("\n【51】启动自检 static：模型/拓扑/窗口/DPI/后端/配置/依赖矩阵")
    import json
    import tempfile
    from src import preflight

    class _Pre:
        def __init__(self, mode="auto", ready=True, detail=""):
            self.mode = mode
            self.ready = ready
            self.detail = detail

    root = tempfile.mkdtemp(prefix="auto_pre_")
    model = os.path.join(root, "best.pt")
    with open(model, "wb") as fh:
        fh.write(b"fake-model")
    topo_dir = os.path.join(root, "topos")
    os.makedirs(topo_dir)
    _write_two_topologies(topo_dir)
    good = dict(root=root, model_path=model, topology_dir=topo_dir,
                window_rect={"width": 1366, "height": 768}, dpi=96,
                input_precheck=_Pre(), config_report={"errors": [],
                                                      "warnings": []},
                query_env=False)
    report = preflight.static(**good)
    check("全部满足时自检 OK", report.status == "OK", report.lines())

    missing = dict(good, model_path=os.path.join(root, "missing.pt"))
    check("模型缺失 → FAIL",
          preflight.static(**missing).status == "FAIL")
    empty = os.path.join(root, "empty.pt")
    open(empty, "wb").close()
    check("模型为空文件 → FAIL",
          preflight.static(**dict(good, model_path=empty)).has_fail)

    bad_dir = os.path.join(root, "bad_topo")
    os.makedirs(bad_dir)
    with open(os.path.join(bad_dir, "broken.json"), "w",
              encoding="utf-8") as fh:
        fh.write("{not json")
    with open(os.path.join(bad_dir, "foreign.json"), "w",
              encoding="utf-8") as fh:
        json.dump({"name": "0", "footholds": [{"x1": 0, "y1": 1}]}, fh)
    bad_report = preflight.static(**dict(good, topology_dir=bad_dir))
    check("损坏/外部 JSON 逐个 load 后 → FAIL",
          bad_report.has_fail
          and any("broken.json" in line for line in bad_report.fail_lines()),
          bad_report.fail_lines())

    fp_dir = os.path.join(root, "fp_only_broken")
    os.makedirs(fp_dir)
    _write_two_topologies(fp_dir)
    with open(os.path.join(fp_dir, "one.fp.json"), "w",
              encoding="utf-8") as fh:
        fh.write("{broken fp")
    check("*.fp.json 指纹文件不参与拓扑校验",
          preflight.static(**dict(good, topology_dir=fp_dir)).status == "OK")

    size_report = preflight.static(
        **dict(good, window_rect={"width": 1920, "height": 1080}))
    check("客户区不是 1366×768 → FAIL",
          size_report.has_fail
          and any("客户区尺寸" in line for line in size_report.fail_lines()))
    dpi_report = preflight.static(**dict(good, dpi=120))
    check("DPI 不是 96 → FAIL",
          dpi_report.has_fail
          and any("系统 DPI" in line for line in dpi_report.fail_lines()))
    unknown_env = preflight.static(
        **dict(good, window_rect=None, dpi=None, query_env=False))
    check("读不到窗口/DPI 时只告警（非 Windows 不误杀）",
          not unknown_env.has_fail and unknown_env.has_warn,
          unknown_env.lines())
    strict_report = preflight.static(
        **dict(good, window_rect=None, dpi=None, query_env=False, strict=True))
    check("strict=True 时 WARN 升级为 FAIL",
          strict_report.status == "FAIL", strict_report.lines())

    fallback = preflight.static(
        **dict(good, input_precheck=_Pre("auto", False, "驱动未安装")))
    check("非 dry-run 将回退 SendInput → FAIL",
          fallback.has_fail
          and any("按键后端" in line for line in fallback.fail_lines()))
    check("dry-run 不因后端未就绪而 FAIL",
          preflight.static(**dict(
              good, dry_run=True,
              input_precheck=_Pre("auto", False))).status == "OK")
    check("显式 sendinput 不算回退",
          preflight.static(**dict(
              good, input_precheck=_Pre("sendinput", False))).status == "OK")
    cfg_report = preflight.static(
        **dict(good, config_report={"errors": ["BAD_KEY 超出范围"],
                                    "warnings": []}))
    check("消费 apply_custom_config 的 errors → FAIL",
          cfg_report.has_fail
          and any("BAD_KEY" in line for line in cfg_report.fail_lines()))
    check("没有配置报告 → WARN（不另写一套校验）",
          preflight.static(**dict(good, config_report=None)).has_warn)

    # 依赖矩阵（只测纯判定函数，不改其它全局配置）
    keys = ("LOW_HP_FALLBACK_ENABLED", "LOW_HP_FALLBACK_ACTION",
            "CHANNEL_ACTION_ENABLED", "KEY_CHANNEL_SELECT", "KEY_TOWN_SCROLL",
            "LOGIN_GUARD_ENABLED", "LOGIN_GUARD_ROI",
            "LOGIN_GUARD_TEMPLATE_PATH", "DASH_ENABLED", "KEY_DASH")
    snapshot = {key: getattr(cfg, key) for key in keys}

    def reset_cfg():
        for key, value in snapshot.items():
            setattr(cfg, key, value)

    def dep_report():
        rep = preflight.Report()
        preflight._check_dependencies(rep)
        return rep

    try:
        reset_cfg()
        base = dep_report()
        check("默认全关：键位占位为空不告警",
              not base.has_fail
              and any("键位:换线/回城" in line and line.startswith("OK")
                      for line in base.lines()), base.lines())

        reset_cfg()
        cfg.LOW_HP_FALLBACK_ENABLED = True
        cfg.LOW_HP_FALLBACK_ACTION = "town"
        cfg.CHANNEL_ACTION_ENABLED = False
        rep = dep_report()
        check("低血兜底=town 但换线关闭 → FAIL",
              rep.has_fail
              and any("依赖:低血兜底" in line for line in rep.fail_lines()))

        reset_cfg()
        cfg.LOGIN_GUARD_ENABLED = True
        cfg.LOGIN_GUARD_ROI = None
        cfg.LOGIN_GUARD_TEMPLATE_PATH = ""
        rep = dep_report()
        check("登录守护开启但 ROI/模板都空 → FAIL",
              rep.has_fail
              and any("依赖:登录守护" in line for line in rep.fail_lines()))

        reset_cfg()
        cfg.CHANNEL_ACTION_ENABLED = True
        cfg.KEY_CHANNEL_SELECT = ""
        rep = dep_report()
        check("换线开启但 KEY_CHANNEL_SELECT 为空 → FAIL",
              rep.has_fail
              and any("键位:换线" in line for line in rep.fail_lines()))

        reset_cfg()
        cfg.CHANNEL_ACTION_ENABLED = True
        cfg.KEY_CHANNEL_SELECT = "x"
        cfg.KEY_TOWN_SCROLL = ""
        cfg.LOW_HP_FALLBACK_ENABLED = True
        cfg.LOW_HP_FALLBACK_ACTION = "town"
        rep = dep_report()
        check("回城键位为空且低血兜底要回城 → FAIL",
              rep.has_fail
              and any("键位:回城" in line for line in rep.fail_lines()))

        reset_cfg()
        cfg.CHANNEL_ACTION_ENABLED = True
        cfg.KEY_CHANNEL_SELECT = "x"
        cfg.KEY_TOWN_SCROLL = "y"
        rep = dep_report()
        check("换线/回城键位都填好 → 依赖项全 OK", not rep.has_fail,
              rep.lines())
    finally:
        reset_cfg()


def test_preflight_after_model():
    print("\n【52】启动自检 after_model：类别/兜底 ID/预热，strict 与 skip 语义")

    class _Det:
        def __init__(self, names=None, player_ids=None, monster_ids=None,
                     ladder_ids=None, warm_ms=45.0):
            self.names = {"0": "Player", "1": "Mushroom", "2": "Ladder"} \
                if names is None else names
            self.player_ids = {0} if player_ids is None else player_ids
            self.monster_ids = {1} if monster_ids is None else monster_ids
            self.ladder_ids = {2} if ladder_ids is None else ladder_ids
            self.warm_ms = warm_ms
            self.warm_calls = 0

        def warmup(self):
            self.warm_calls += 1
            return self.warm_ms

    det = _Det()
    report = preflight_after_model_call(det)
    check("类别解析非空 + 预热正常 → OK",
          report.status == "OK" and det.warm_calls == 1, report.lines())
    check("预热耗时回传给调用方", report.warm_ms == 45.0,
          repr(report.warm_ms))

    bad = _Det(player_ids=set())
    report = preflight_after_model_call(bad)
    check("Player 类别解析为空 → FAIL", report.has_fail, report.lines())

    fallback = _Det(names={}, player_ids={4}, monster_ids={2},
                    ladder_ids=set())
    report = preflight_after_model_call(fallback)
    check("使用兜底 ID → WARN", report.has_warn and not report.has_fail,
          report.lines())

    slow = _Det(warm_ms=700.0)
    report = preflight_after_model_call(slow)
    check("预热 >500ms → WARN", report.has_warn, report.lines())
    report = preflight_after_model_call(slow, strict=True)
    check("strict=True 时预热超时升级为 FAIL", report.has_fail, report.lines())
    failed_warm = _Det(warm_ms=-1.0)
    report = preflight_after_model_call(failed_warm)
    check("预热失败（负值）→ WARN", report.has_warn, report.lines())

    # skip：main 用 outcome() 决定是否拒绝启动，这里有 FAIL 但允许继续
    hard = _Det(player_ids=set())
    report = preflight_after_model_call(hard)
    gate = preflight_outcome(report)
    check("有 FAIL 时默认拒绝启动", gate["blocked"] is True)
    gate = preflight_outcome(report, skip=True)
    check("--skip-preflight 时不再拒绝且保留 FAIL 原文",
          gate["blocked"] is False and gate["fail_lines"])


def preflight_after_model_call(detector, strict=False):
    """统一口径：测试与 main 都检查 cfg.PREFLIGHT_STRICT，这里显式传值。"""
    from src import preflight
    return preflight.after_model(detector, strict=strict)


def preflight_outcome(report, skip=False):
    from src import preflight
    return preflight.outcome(report, skip=skip)


def test_skip_preflight_flag():
    print("\n【53】--skip-preflight 参数存在且 event 字段可承载跳过记录")
    args = build_arg_parser().parse_args(["--skip-preflight"])
    check("命令行接受 --skip-preflight", bool(args.skip_preflight))
    default = build_arg_parser().parse_args([])
    check("默认不跳过自检", default.skip_preflight is False)
    from src.run_logging import format_event
    line = format_event("abcd1234", 9, {
        "event": "preflight_skipped", "result": "skip",
        "err": "FAIL 模型文件：不存在", "msg": "--skip-preflight"})
    check("preflight_skipped 事件单行可解析",
          "event=preflight_skipped" in line and "\n" not in line, line)
    check("preflight_skipped 字段顺序不变",
          line.index("lvl=EVENT") < line.index("seq=9")
          < line.index("event=preflight_skipped")
          < line.index('msg="--skip-preflight"'), line)


def test_channel_start_rejects_concurrent_sequence():
    print("\n【54】换线执行中触发回城：不改写步骤 / src 仍为 channel / 返回 False")
    import logging
    main_mod, import_error = _import_main_for_test()
    if main_mod is None:
        check("可导入 src.main 验证并发序列拒绝", False, import_error)
        return
    old = (cfg.CHANNEL_ACTION_ENABLED, cfg.KEY_CHANNEL_SELECT,
           cfg.CHANNEL_SWITCH_STEPS, cfg.TOWN_RETURN_STEPS, cfg.KEY_TOWN_SCROLL)
    logs = []

    class _Capture(logging.Handler):
        def emit(self, record):
            logs.append(record.getMessage())

    logger = logging.getLogger("auto-maple")
    old_level = logger.level
    handler = _Capture()
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    try:
        cfg.CHANNEL_ACTION_ENABLED = True
        cfg.KEY_CHANNEL_SELECT = "x"
        cfg.KEY_TOWN_SCROLL = "y"
        cfg.CHANNEL_SWITCH_STEPS = [
            {"name": "换线-菜单", "keys": ["KEY_MENU"], "wait": 0.5,
             "expect": "none"},
            {"name": "换线-确认", "keys": ["KEY_CONFIRM"], "wait": 0.5,
             "expect": "none"},
        ]
        cfg.TOWN_RETURN_STEPS = [
            {"name": "回城-卷轴", "keys": ["KEY_TOWN_SCROLL"], "wait": 0.5,
             "expect": "none"},
        ]
        clock = FakeClock(10.0)
        controller, _events = make_controller(clock, stub_press=True)
        app = main_mod.AutoMapleStory.__new__(main_mod.AutoMapleStory)
        app.channel_action = ChannelAction(
            controller, cfg.CHANNEL_SWITCH_STEPS, "channel")
        app.last_signature = tuple([1] * 144)
        app._channel_started_at = 0.0
        app._channel_step_at = 0.0
        app._channel_event_key = None

        started = app._start_channel("channel")
        check("换线序列成功启动",
              bool(started) and app.channel_action.active,
              f"{started} {app.channel_action.state}")
        before_steps = list(app.channel_action.steps)

        rejected = app._start_channel("town")
        check("执行中触发回城直接拒绝并返回 False", rejected is False,
              repr(rejected))
        check("正在执行的换线步骤序列未被改写",
              app.channel_action.steps == before_steps
              and app.channel_action.steps == cfg.CHANNEL_SWITCH_STEPS
              and app.channel_action.steps != cfg.TOWN_RETURN_STEPS,
              f"{app.channel_action.steps}")
        check("序列 src/name 全程仍是 channel",
              app.channel_action.name == "channel",
              app.channel_action.name)
        check("原换线序列仍在第一步继续执行",
              app.channel_action.active
              and app.channel_action.state == "step0",
              f"{app.channel_action.active}/{app.channel_action.state}")
        check("拒绝时写 WARN 日志（不静默）",
              any("忽略回城请求" in line and "正在执行" in line
                  and "不改写步骤" in line for line in logs),
              f"{logs[-3:]}")

        app.channel_action.abort("测试结束")
        restarted = app._start_channel("town")
        check("原序列结束后回城可以正常启动",
              bool(restarted) and app.channel_action.name == "town"
              and app.channel_action.steps == cfg.TOWN_RETURN_STEPS,
              f"{restarted} {app.channel_action.name}")
    finally:
        (cfg.CHANNEL_ACTION_ENABLED, cfg.KEY_CHANNEL_SELECT,
         cfg.CHANNEL_SWITCH_STEPS, cfg.TOWN_RETURN_STEPS,
         cfg.KEY_TOWN_SCROLL) = old
        logger.removeHandler(handler)
        logger.setLevel(old_level)


# ───────────────── 第二步：拓扑 / FSM / 看门狗 P0+P1 ─────────────────

def _step_fsm(topo, band=1001, path=None, goal=None):
    """造一个“换台进行中”的 FSM：路径/层基准/超时手动摆好，只测执行。"""
    clock = FakeClock(0.0)
    c, events = make_controller(clock, stub_press=True)
    _fresh_controller(c)
    fsm = CombatFSM(c, clock=clock, rng=random.Random(0))
    fsm.topology = topo
    fsm.state = "switch"
    fsm._path = list(path or [])
    fsm._path_goal = goal
    fsm._switch_until = 99.0
    fsm._switch_from_layer = band
    fsm._switch_from_feet_y = 400.0
    fsm._switch_from_layer_source = "minimap"
    return fsm, c, events, clock


def _multi_topo():
    return parse_topology({
        "platforms": [
            {"platform_id": 1, "y_band": 1001, "x_min": 100, "x_max": 1200},
            {"platform_id": 2, "y_band": 1004, "x_min": 50, "x_max": 1300},
            {"platform_id": 3, "y_band": 1007, "x_min": 200, "x_max": 1100}],
        "edges": [
            {"from": 1, "to": 2, "type": "ladder", "x": 900},
            {"from": 2, "to": 3, "type": "drop", "x_min": 900, "x_max": 1020},
            {"from": 3, "to": 2, "type": "jump", "x": 980}]})


def test_watchdog_combat_gate():
    print("\n【55】看门狗战斗门禁：站桩不判卡死 / 无目标静止仍判 / 巡逻方向脱困")
    player = det("Player", 500, 400, 50, 80, 0.9, 4)
    point = (10.0, 20.0)

    clock = FakeClock(0.0)
    c, _events = make_controller(clock, stub_press=True)
    _fresh_controller(c)
    fsm = CombatFSM(c, clock=clock, rng=random.Random(0))
    for t in (0.0, 1.0, 3.0, 5.6):
        fsm.update(player, [mob_at(520)], [], now=t, frame_width=1366,
                   minimap_point=point, minimap_valid=True)
    check("有目标站桩超过 STUCK_NO_MOVE_SEC 不判卡死",
          not fsm.state.startswith("stuck") and fsm.watchdog.escapes == [],
          f"{fsm.state} {fsm.watchdog.escapes}")
    check("站桩期间没有触发脱困", fsm.last_stuck is None, fsm.last_stuck)

    clock2 = FakeClock(0.0)
    c2, _e2 = make_controller(clock2, stub_press=True)
    _fresh_controller(c2)
    fsm2 = CombatFSM(c2, clock=clock2, rng=random.Random(0))
    for t in (0.0, 5.6):
        fsm2.update(player, [], [], now=t, frame_width=1366,
                    minimap_point=point, minimap_valid=True)
    check("无目标静止仍判卡死（语义不放宽）",
          fsm2.state == "stuck_escape", fsm2.state)

    clock3 = FakeClock(0.0)
    c3, _e3 = make_controller(clock3, stub_press=True)
    _fresh_controller(c3)
    fsm3 = CombatFSM(c3, clock=clock3, rng=random.Random(0))
    fsm3._patrol_dir = "right"
    c3.held_dir = None
    fsm3._on_stuck(1.0, {"reason": "测试", "severity": "soft"})
    check("held_dir 为空时按巡逻方向反向微移",
          c3.held_dir == "left", f"{c3.held_dir}")

    check("看门狗 engaged=True 时只对齐锚点",
          StuckWatchdog().update(0.0, point, engaged=True)["stuck"] is False)
    # 红线：engaged 只压“无位移”这一条，爬梯/换台失败必须照旧报卡死
    check("engaged=True 不抑制爬梯连续失败",
          StuckWatchdog().update(
              0.0, point, engaged=True,
              ladder_failures=int(cfg.STUCK_LADDER_FAIL_LIMIT))["stuck"] is True)

    # 门禁本身的边界：近目标（已在停止半径内）= 站桩；远目标 = 想走走不动
    near = det("Player", 500, 400, 50, 80, 0.9, 4)
    clock4 = FakeClock(100.0)
    c4, _e4 = make_controller(clock4, stub_press=True)
    _fresh_controller(c4)
    fsm4 = CombatFSM(c4, clock=clock4, rng=random.Random(0))
    fsm4.update(near, [mob_at(520)], [], now=100.0, frame_width=1366,
                minimap_point=point, minimap_valid=True)
    check("目标在停止半径内 → engaged=True", fsm4._in_combat_window(100.0),
          fsm4.target_dist)

    clock5 = FakeClock(100.0)
    c5, _e5 = make_controller(clock5, stub_press=True)
    _fresh_controller(c5)
    fsm5 = CombatFSM(c5, clock=clock5, rng=random.Random(0))
    fsm5.update(near, [mob_at(1200, feet=430)], [], now=100.0,
                frame_width=1366, minimap_point=point, minimap_valid=True)
    check("目标拉远 → engaged=False（不被“有目标”豁免）",
          fsm5._in_combat_window(100.0) is False, fsm5.target_dist)

    # 目标一直在但走不过去：小地图不动超过阈值仍要判卡死
    clock6 = FakeClock(0.0)
    c6, _e6 = make_controller(clock6, stub_press=True)
    _fresh_controller(c6)
    fsm6 = CombatFSM(c6, clock=clock6, rng=random.Random(0))
    far = mob_at(1200, feet=430)
    for t in (0.0, 2.0, 4.0, 6.0):
        fsm6.update(near, [far], [], now=t, frame_width=1366,
                    minimap_point=point, minimap_valid=True)
    check("有目标但走不动仍判卡死", fsm6.state == "stuck_escape"
          and fsm6.watchdog.escapes, f"{fsm6.state} {fsm6.watchdog.escapes}")


def test_topology_frame_validation():
    print("\n【56】拓扑坐标校验 / 示例拒载 / reload 不兜底 / layer_hit")
    old = cfg.PLATFORM_LAYER_SOURCE
    cfg.PLATFORM_LAYER_SOURCE = "screen"
    try:
        bad_band = parse_topology({"platforms": [
            {"platform_id": 1, "y_band": 1004, "x_min": 0, "x_max": 500}]})
        check("screen 模式下填小地图 y_band → 明确报错且不激活",
              not bad_band.active
              and any("拓扑在该分层模式下不可用" in e
                      for e in bad_band.errors), bad_band.errors)

        dup = parse_topology({"platforms": [
            {"platform_id": 1, "y_band": 3, "x_min": 0, "x_max": 500},
            {"platform_id": 2, "y_band": 3, "x_min": 200, "x_max": 800}]})
        check("同 y_band 且 x 重叠 → 无法消歧，不激活",
              not dup.active and any("重复" in e for e in dup.errors),
              dup.errors)

        edge_bad = parse_topology({
            "platforms": [
                {"platform_id": 1, "y_band": 3, "x_min": 0, "x_max": 500},
                {"platform_id": 2, "y_band": 5, "x_min": 600, "x_max": 900}],
            "edges": [{"from": 1, "to": 2, "type": "ladder", "x": 800}]})
        check("edge.x 越出 from 平台 → 明确报错且不激活",
              not edge_bad.active
              and any("x_min~x_max" in e for e in edge_bad.errors),
              edge_bad.errors)

        self_loop = parse_topology({
            "platforms": [
                {"platform_id": 1, "y_band": 3, "x_min": 0, "x_max": 500}],
            "edges": [{"from": 1, "to": 1, "type": "ladder", "x": 100}]})
        check("自环被丢弃并记录，但单平台仍可用",
              self_loop.active and len(self_loop.edges) == 0
              and any("自环" in e for e in self_loop.errors),
              self_loop.errors)
    finally:
        cfg.PLATFORM_LAYER_SOURCE = old

    demo = parse_topology({
        "platforms": [
            {"platform_id": 1, "y_band": 1001, "x_min": 0, "x_max": 1000},
            {"platform_id": 2, "y_band": 1004, "x_min": 0, "x_max": 1200}],
        "edges": [{"from": 1, "to": 2, "type": "ladder", "x": 900}]})
    hit_text = "\n".join(build_diagnose_lines(
        layer_source="minimap", layer_band=1004, topology=demo,
        extra={"feet_y": "400", "x": 500}))
    check("诊断行含 layer_hit 平台 id", "layer_hit=2" in hit_text, hit_text)
    miss_text = "\n".join(build_diagnose_lines(
        layer_source="minimap", layer_band=1088, topology=demo,
        extra={"feet_y": "400", "x": 500}))
    check("y_band 填错时 layer_hit=none", "layer_hit=none" in miss_text,
          miss_text)

    import shutil
    import tempfile
    from src import preflight
    sample_dir = tempfile.mkdtemp(prefix="auto_sample_")
    shutil.copyfile("map_data/topologies/example_map.json",
                    os.path.join(sample_dir, "example_map.json"))
    manager = TopologyManager(sample_dir)
    check("示例拓扑被 load() 拒绝",
          manager.load("example_map") is None and manager.current == ""
          and any("示例" in e for e in manager.errors), manager.errors[-2:])
    check("示例目录 reload() 不再兜底 names[0]",
          manager.reload()[0] is None, manager.reload()[1])

    report = preflight.Report()
    preflight._check_topology(report, sample_dir)
    check("preflight 把示例标成 WARN（不可用于挂机，不误报可用）",
          not report.has_fail
          and any("示例" in line for line in report.warn_lines()),
          report.lines())

    real_dir = tempfile.mkdtemp(prefix="auto_reload_")
    shutil.copyfile("map_data/topologies/example_map.json",
                    os.path.join(real_dir, "example_map.json"))
    with open(os.path.join(real_dir, "real.json"), "w",
              encoding="utf-8") as fh:
        fh.write('{"platforms": [{"platform_id": 1, "y_band": 1001, '
                 '"x_min": 0, "x_max": 900}]}')
    manager2 = TopologyManager(real_dir)
    check("可加载真实拓扑", manager2.load("real") is not None,
          manager2.errors[-2:])
    # 首次加载（previous 为空）兜底时也只能选中合法拓扑：示例在前也会被跳过
    manager3 = TopologyManager(real_dir)
    first_topo, first_msg = manager3.reload()
    check("首次加载只挑合法拓扑（跳过示例）",
          first_topo is not None and manager3.current == "real"
          and "首次加载 real" in first_msg, first_msg)
    os.remove(os.path.join(real_dir, "real.json"))
    topo_after, message2 = manager2.reload()
    check("原拓扑消失后 reload 不兜底其它文件",
          topo_after is None and "未自动" in message2, message2)


def test_node_for_x_disambiguation():
    print("\n【57】同 y_band 双平台：按 x 选边界 / 选不出降级不做保护")
    topo = parse_topology({"platforms": [
        {"platform_id": 1, "y_band": 1004, "x_min": 0, "x_max": 300},
        {"platform_id": 2, "y_band": 1004, "x_min": 700, "x_max": 1300}]})
    check("双平台同层仍视为合法拓扑", topo.active and not topo.errors,
          topo.errors)
    check("x=100 命中平台 1", topo.node_for(1004, x=100).platform_id == 1)
    check("x=1000 命中平台 2", topo.node_for(1004, x=1000).platform_id == 2)
    check("x 落在两段之间无法消歧 → None",
          topo.node_for(1004, x=500) is None)

    clock = FakeClock(0.0)
    c, _ = make_controller(clock, stub_press=True)
    _fresh_controller(c)
    fsm = CombatFSM(c, clock=clock, rng=random.Random(0))
    fsm.topology = topo
    fsm.update(det("Player", 1000, 400, 50, 80, 0.9, 4), [], [], now=0.0,
               frame_width=1366, layer_band=1004, layer_source="minimap")
    check("x=1000 用平台 2 的边界（不是平台 1 的 40~260）",
          fsm.x_bounds == (740.0, 1260.0), fsm.x_bounds)
    fsm.update(det("Player", 500, 400, 50, 80, 0.9, 4), [], [], now=0.1,
               frame_width=1366, layer_band=1004, layer_source="minimap")
    check("选不出平台时降级不做边界保护", fsm.x_bounds is None, fsm.x_bounds)


def test_switch_step_execution():
    print("\n【58】换台段执行：ladder → drop（按住下+点跳）→ jump / 多段 pop / 超时重规划")
    topo = _multi_topo()
    player = det("Player", 900, 400, 50, 80, 0.9, 4)

    steps = topo.plan(1, 3)
    check("1→3 最短路是爬梯再下跳",
          [s["action"] for s in steps] == ["ladder", "drop"], steps)
    fsm, c, events, _clock = _step_fsm(topo, band=1001, path=steps, goal=3)
    fsm.update(player, [], [], now=0.1, frame_width=1366,
               layer_band=1001, layer_source="minimap")
    check("到梯子 x 按抓梯", presses(events, cfg.KEY_LADDER_GRAB) == 1, events)
    fsm.update(player, [], [], now=0.2, frame_width=1366,
               layer_band=1005, layer_source="minimap")
    check("层 key 抖动（1005≠目标段 1004）不 pop 段",
          len(fsm._path) == 2 and fsm.state == "switch", fsm._path)
    fsm.update(player, [], [], now=0.3, frame_width=1366,
               layer_band=1004, layer_source="minimap")
    check("到达本段目标层后 pop(0) 只剩下一段",
          [s["action"] for s in fsm._path] == ["drop"], fsm._path)

    near = det("Player", 960, 400, 50, 80, 0.9, 4)
    action = fsm.update(near, [], [], now=0.4, frame_width=1366,
                        layer_band=1004, layer_source="minimap")
    check("下跳区执行「按住下」", c.down_jump_active()
          and ("down", cfg.KEY_DOWN) in events, f"{action} {events}")
    fsm.update(near, [], [], now=0.4 + float(cfg.DOWN_JUMP_HOLD_SEC) + 0.02,
               frame_width=1366, layer_band=1004, layer_source="minimap")
    check("按住到时后点跳", presses(events, cfg.KEY_JUMP) == 1, events)
    fsm.update(near, [], [], now=1.0, frame_width=1366,
               layer_band=1007, layer_source="minimap")
    check("下跳换层后完成换台并松掉下键",
          fsm.state != "switch" and fsm._path == []
          and ("up", cfg.KEY_DOWN) in events,
          f"{fsm.state} {events[-4:]}")

    jump_steps = topo.plan(3, 2)
    fsm2, c2, ev2, _c2 = _step_fsm(topo, band=1007, path=jump_steps, goal=2)
    jump_point = det("Player", 980, 400, 50, 80, 0.9, 4)
    fsm2.update(jump_point, [], [], now=0.1, frame_width=1366,
                layer_band=1007, layer_source="minimap")
    check("跳跃点起跳", presses(ev2, cfg.KEY_JUMP) == 1, ev2)
    fsm2.update(jump_point, [], [], now=0.2, frame_width=1366,
                layer_band=1007, layer_source="minimap")
    check("起跳后等待换层，不连按跳跃", presses(ev2, cfg.KEY_JUMP) == 1, ev2)
    fsm2.update(jump_point, [], [], now=0.4, frame_width=1366,
                layer_band=1004, layer_source="minimap")
    check("跳跃换层后结束换台",
          fsm2.state != "switch" and fsm2._path == [], fsm2.state)

    # 同 y_band、x 不相交的两段路（校验期合法的用法）之间的换位：层 key 全程不变，
    # 到达判据只能靠 x，否则第一帧就把没走的段 pop 掉。
    same_band = parse_topology({"platforms": [
        {"platform_id": 1, "y_band": 1004, "x_min": 0, "x_max": 300},
        {"platform_id": 2, "y_band": 1004, "x_min": 700, "x_max": 1300}],
        "edges": [{"from": 1, "to": 2, "type": "jump", "x": 280}]})
    fsm5, _c5, _ev5, _clk5 = _step_fsm(
        same_band, band=1004, path=same_band.plan(1, 2), goal=2)
    fsm5.update(det("Player", 150, 400, 50, 80, 0.9, 4), [], [], now=0.1,
                frame_width=1366, layer_band=1004, layer_source="minimap")
    check("同 y_band 换位：没进目标平台 x 区间不算到",
          fsm5.state == "switch" and len(fsm5._path) == 1, fsm5._path)
    fsm5.update(det("Player", 900, 400, 50, 80, 0.9, 4), [], [], now=0.2,
                frame_width=1366, layer_band=1004, layer_source="minimap")
    check("同 y_band 换位：走进目标平台后完成",
          fsm5.state != "switch" and fsm5._path == [], fsm5.state)

    climb_topo = parse_topology({
        "platforms": [
            {"platform_id": 1, "y_band": 1001, "x_min": 100, "x_max": 1200},
            {"platform_id": 3, "y_band": 1007, "x_min": 200, "x_max": 1100}],
        "edges": [{"from": 1, "to": 3, "type": "ladder", "x": 640}]})
    fsm3, _c3, _e3, _c3 = _step_fsm(
        climb_topo, band=1001, path=climb_topo.plan(1, 3), goal=3)
    fsm3.update(det("Player", 640, 400, 50, 80, 0.9, 4), [], [], now=0.1,
                frame_width=1366, layer_band=1001, layer_source="minimap")
    fsm3.update(det("Player", 640, 400, 50, 80, 0.9, 4), [], [], now=0.3,
                frame_width=1366, layer_band=1003, layer_source="minimap")
    check("跨两层梯子中途层 key 抖动不误判完成",
          fsm3.state == "switch" and len(fsm3._path) == 1, fsm3._path)
    fsm3.update(det("Player", 640, 300, 50, 80, 0.9, 4), [], [], now=0.5,
                frame_width=1366, layer_band=1007, layer_source="minimap")
    check("跨两层梯子到目标层才完成",
          fsm3.state != "switch" and fsm3._path == [], fsm3.state)

    replan_topo = parse_topology({
        "platforms": [
            {"platform_id": 1, "y_band": 1001, "x_min": 100, "x_max": 1200},
            {"platform_id": 2, "y_band": 1004, "x_min": 50, "x_max": 1300},
            {"platform_id": 3, "y_band": 1007, "x_min": 200, "x_max": 1100}],
        "edges": [
            {"from": 1, "to": 2, "type": "ladder", "x": 900},
            {"from": 1, "to": 3, "type": "jump", "x": 300}]})
    fsm4, _c4, _e4, _c4 = _step_fsm(
        replan_topo, band=1001, path=replan_topo.plan(1, 2), goal=2)
    fsm4._step_until = 0.05
    fsm4.update(det("Player", 400, 400, 50, 80, 0.9, 4), [], [], now=0.1,
                frame_width=1366, layer_band=1001, layer_source="minimap")
    check("单段超时把受阻平台写进 _blocked_goals",
          2 in fsm4._blocked_goals, fsm4._blocked_goals)
    check("受阻后重规划到另一个目标平台",
          fsm4._path_goal == 3 and fsm4._path
          and fsm4._path[0]["action"] == "jump",
          f"{fsm4._path_goal} {fsm4._path}")
    check("受阻计数单独递增", fsm4.path_cache_breaks["blocked"] == 1,
          fsm4.path_cache_breaks)


def test_switch_reset_and_pause_bounds():
    print("\n【59】换图复位 resolver/冷却 / 暂停边界刷新 / 路径计数分类")
    topo = _multi_topo()

    class _Resolver:
        def __init__(self):
            self.calls = 0

        def reset(self):
            self.calls += 1

    clock = FakeClock(0.0)
    c, _events = make_controller(clock, stub_press=True)
    _fresh_controller(c)
    fsm = CombatFSM(c, clock=clock, rng=random.Random(0))
    fsm.topology = topo
    fsm._switch_cooldown_until = 99.0
    fsm._replan_at = 88.0
    resolver = _Resolver()
    fsm.reset_after_map_change(0.0, topo, resolver=resolver)
    check("换图复位调用 resolver.reset()", resolver.calls == 1, resolver.calls)
    check("换图清空换台冷却与重规划时刻",
          fsm._switch_cooldown_until == 0.0 and fsm._replan_at == 0.0,
          f"{fsm._switch_cooldown_until}/{fsm._replan_at}")

    player = det("Player", 500, 400, 50, 80, 0.9, 4)
    counter_fsm = CombatFSM(c, clock=clock, rng=random.Random(0))
    counter_fsm.topology = topo
    counter_fsm.reset_after_map_change(1.0, topo)      # plan +1
    counter_fsm._path = [{"action": "ladder", "x": 900.0, "x_min": 0.0,
                          "x_max": 0.0, "to": 2}]
    counter_fsm._path_goal = 2
    counter_fsm._on_step_timeout(2.0, player)          # blocked +1
    counter_fsm._switch_until = 2.0
    counter_fsm._switch_active(3.0, player)            # timeout +1
    counter_fsm._on_stuck(4.0, {"severity": "soft", "reason": "测试"})  # stuck +1
    check("四类路径清空计数各自递增",
          counter_fsm.path_cache_breaks == {"plan": 1, "blocked": 1,
                                            "timeout": 1, "stuck": 1},
          counter_fsm.path_cache_breaks)
    check("总计数等于四类之和", counter_fsm.path_cache_clears == 4,
          counter_fsm.path_cache_clears)

    main_mod, error = _import_main_for_test()
    if main_mod is None:
        check("可导入 src.main 验证暂停边界刷新", False, error)
        return
    # 主程序那一层：换图入口必须把 LayerResolver 真传下去（不是只测 FSM 接口）
    app_r = _make_main_stub(main_mod, fsm, c, TopologyManager("."))
    app_resolver = _Resolver()
    app_r.layer = app_resolver
    app_r._reset_after_map_change(0.0, topo)
    check("主程序换图入口调用 layer.reset()", app_resolver.calls == 1,
          app_resolver.calls)
    edge_topo = parse_topology({"platforms": [
        {"platform_id": 1, "y_band": 1004, "x_min": 300, "x_max": 1000}]})
    fsm5 = CombatFSM(c, clock=clock, rng=random.Random(0))
    fsm5.topology = edge_topo
    fsm5.layer_band = 1004
    fsm5.layer_source = "minimap"
    fsm5.x_bounds = (0.0, 100.0)        # 上一个平台留下的旧边界
    app = _make_main_stub(main_mod, fsm5, c, TopologyManager("."))
    app._pause_keys_released = False
    app.anomaly = types.SimpleNamespace(paused=False)
    app.crowd_guard = types.SimpleNamespace(
        action="avoid", pause_requested=True,
        avoid_direction=lambda player, others, width: "right")
    app._pause_step(0.0, det("Player", 960, 400, 50, 80, 0.9, 4), [], 1366)
    check("暂停时按当前平台刷新边界",
          fsm5.x_bounds == (340.0, 960.0), fsm5.x_bounds)
    check("暂停避让用新边界折返", c.held_dir == "left", c.held_dir)

    app2 = _make_main_stub(main_mod, fsm5, c,
                           TopologyManager("."))
    app2._pause_keys_released = False
    app2.anomaly = types.SimpleNamespace(paused=False)
    app2.crowd_guard = types.SimpleNamespace(
        action="avoid", pause_requested=True,
        avoid_direction=lambda player, others, width: "left")
    fsm5.layer_band = 1088             # 拓扑里没有该层 → 不做保护
    app2._pause_step(0.0, det("Player", 100, 400, 50, 80, 0.9, 4), [], 1366)
    check("暂停时节点未命中则不做边界保护", fsm5.x_bounds is None,
          fsm5.x_bounds)
    check("没有边界保护时保持原避让方向", c.held_dir == "left", c.held_dir)


# ──────────── 通用类别映射（第一步）：换训练集不改代码就能跑 ────────────

def _write_text(path, text, encoding="utf-8"):
    with open(path, "w", encoding=encoding) as handle:
        handle.write(text)


class _DetectorLogSink:
    """收集 auto-maple.detector 的日志，断言“说清来源 / 兜底 WARN / 无 ERROR”。"""

    def __init__(self):
        import logging
        self.logging = logging
        self.records = []
        self.logger = logging.getLogger("auto-maple.detector")
        sink = self

        class _Handler(logging.Handler):
            def emit(self, record):
                sink.records.append(record)

        self.handler = _Handler()

    def __enter__(self):
        self.old_level = self.logger.level
        self.old_propagate = self.logger.propagate
        self.logger.addHandler(self.handler)
        self.logger.setLevel(self.logging.INFO)
        # 不向外传播：其它用例会捕获 auto-maple 根 logger，别互相污染
        self.logger.propagate = False
        return self

    def __exit__(self, *exc):
        self.logger.removeHandler(self.handler)
        self.logger.setLevel(self.old_level)
        self.logger.propagate = self.old_propagate
        return False

    def texts(self):
        return [record.getMessage() for record in self.records]

    def errors(self):
        return [record.getMessage() for record in self.records
                if record.levelno >= self.logging.ERROR]

    def warnings(self):
        return [record.getMessage() for record in self.records
                if record.levelno >= self.logging.WARNING]


def _fake_detector(names=None, boxes=None, model_path="models/fake.pt"):
    """离线 YoloDetector：注入只带 names + 一次推理结果的假模型。

    走的是和真实加载同一条 __init__（名字表/角色解析/日志），只是不加载权重。
    """
    class _FakeYOLO:
        def __init__(self):
            self.names = dict(names or {})
            self.boxes = list(boxes or [])

        def __call__(self, img, **kwargs):
            return [types.SimpleNamespace(boxes=list(self.boxes))]

    return YoloDetector(model_path, model=_FakeYOLO())


def _blank_frame(width=640, height=480):
    return np.zeros((height, width, 3), dtype=np.uint8)


def test_class_mapping_chinese_model():
    print("\n【60】通用类别映射：中文三类模型（无 Ground/Ladder、无英文 8 类）")
    boxes = [Box(0, 0.90, [10, 10, 50, 90]),
             Box(1, 0.85, [100, 10, 140, 90]),
             Box(2, 0.80, [200, 10, 240, 90])]
    restore = _with_cfg(PLAYER_CLASS_NAMES=["Player"], OTHER_PLAYER_CLASS_NAMES=[],
                        IGNORED_CLASS_NAMES=[], MONSTER_CLASS_NAMES="*")
    try:
        with _DetectorLogSink() as sink:
            d = _fake_detector({0: "主角色", 1: "绿水灵", 2: "蓝蘑菇"}, boxes)
            check("主角解析出 1 个（配置类名或内置别名认出「主角色」）",
                  sorted(d.player_ids) == [0], sorted(d.player_ids))
            check("怪物解析出 2 个",
                  sorted(d.monster_ids) == [1, 2], sorted(d.monster_ids))
            check("梯子为空（模型没有 Ladder 类，属正常状态）",
                  d.ladder_ids == set(), sorted(d.ladder_ids))
            check("名字来源=模型元数据",
                  d.class_name_source == "model", d.class_name_source)
            check("主角依据允许 config/alias（兼容配置中文名与内置别名）",
                  d.player_name_source in ("config", "alias"),
                  d.player_name_source)
            check("通配模式标记为 True", d.wildcard_monsters is True)
            frame = d.detect(_blank_frame())
            check("detect 不抛异常且无 error", frame.error == "", frame.error)
            check("players=1 / monsters=2 / ladders=0",
                  len(frame.players) == 1 and len(frame.monsters) == 2
                  and not frame.ladders,
                  f"{len(frame.players)}/{len(frame.monsters)}"
                  f"/{len(frame.ladders)}")
            check("Detection.class_name 带出中文类名",
                  frame.players[0].class_name == "主角色",
                  frame.players[0].class_name)
            check("没有 ERROR 级日志", not sink.errors(), sink.errors()[:3])
            check("加载日志写清来源与类别数",
                  any("来源=模型元数据（3 类）" in text for text in sink.texts()),
                  sink.texts()[:3])
            check("没有梯子类只打提示，不报错",
                  any("没有梯子类" in text for text in sink.texts())
                  and not sink.errors(), sink.texts()[:3])
    finally:
        restore()


def test_class_mapping_two_sides():
    print("\n【61】一个模型把左右朝向拆成两类：都并进 players")
    boxes = [Box(0, 0.90, [10, 10, 50, 90]),
             Box(1, 0.85, [60, 10, 100, 90]),
             Box(2, 0.80, [200, 10, 240, 90])]
    restore = _with_cfg(PLAYER_CLASS_NAMES=["Player_L", "Player_R"],
                        OTHER_PLAYER_CLASS_NAMES=[], IGNORED_CLASS_NAMES=[],
                        MONSTER_CLASS_NAMES="*")
    try:
        d = _fake_detector({0: "Player_L", 1: "Player_R", 2: "Slime"}, boxes)
        check("两个朝向类都进主角集合",
              sorted(d.player_ids) == [0, 1], sorted(d.player_ids))
        check("怪物集合只剩非主角类",
              sorted(d.monster_ids) == [2], sorted(d.monster_ids))
        frame = d.detect(_blank_frame())
        check("frame.players 合并成 2 个", len(frame.players) == 2,
              len(frame.players))
        check("player_raw/kept 按合并后计数",
              frame.player_raw == 2 and frame.player_kept == 2,
              f"raw={frame.player_raw} kept={frame.player_kept}")
        player = d.select_player(frame)
        check("select_player 仍能在合并列表里选出本体", player is not None,
              f"{player}")
    finally:
        restore()


def test_class_mapping_wildcard():
    print("\n【62】怪物通配：除主角/路人/忽略/梯子外全部算怪")
    names = {0: "Player", 1: "Guest", 2: "宠物", 3: "掉落",
             4: "绿水灵", 5: "Ladder"}
    boxes = [Box(index, 0.90, [10 + 60 * index, 10, 50 + 60 * index, 90])
             for index in range(6)]
    restore = _with_cfg(PLAYER_CLASS_NAMES=["Player"],
                        OTHER_PLAYER_CLASS_NAMES=["Guest"],
                        IGNORED_CLASS_NAMES=["宠物", "掉落"],
                        MONSTER_CLASS_NAMES="*")
    try:
        d = _fake_detector(names, boxes)
        check("主角={0}", d.player_ids == {0}, sorted(d.player_ids))
        check("路人单独成组", d.other_player_ids == {1},
              sorted(d.other_player_ids))
        check("忽略类不参与任何分组", sorted(d.ignored_ids) == [2, 3],
              sorted(d.ignored_ids))
        check("梯子仍是梯子（不被通配成怪）", d.ladder_ids == {5},
              sorted(d.ladder_ids))
        check("怪物=除四组之外的全部", sorted(d.monster_ids) == [4],
              sorted(d.monster_ids))
        check("推理过滤不含忽略类、含梯子",
              d.class_filter == [0, 1, 4, 5], d.class_filter)
        frame = d.detect(_blank_frame())
        check("frame.other_players 单独输出", len(frame.other_players) == 1,
              len(frame.other_players))
        check("忽略类连 detections 都不进", len(frame.detections) == 4,
              [det.cls_id for det in frame.detections])
        check("怪物/梯子/主角计数正确",
              len(frame.monsters) == 1 and len(frame.ladders) == 1
              and len(frame.players) == 1,
              f"{len(frame.players)}/{len(frame.monsters)}"
              f"/{len(frame.ladders)}")
    finally:
        restore()


def test_class_mapping_explicit_list():
    print("\n【63】指定列表模式：只取列表内的怪；None 等价于通配")
    boxes = [Box(0, 0.90, [10, 10, 50, 90]),
             Box(1, 0.85, [100, 10, 140, 90]),
             Box(2, 0.80, [200, 10, 240, 90])]
    names = {0: "主角色", 1: "绿水灵", 2: "蓝蘑菇"}
    restore = _with_cfg(PLAYER_CLASS_NAMES=["主角色"],
                        OTHER_PLAYER_CLASS_NAMES=[],
                        IGNORED_CLASS_NAMES=[],
                        MONSTER_CLASS_NAMES=["绿水灵"])
    try:
        d = _fake_detector(names, boxes)
        check("主角由配置显式命中", d.player_ids == {0}
              and d.player_name_source == "config",
              f"{sorted(d.player_ids)}/{d.player_name_source}")
        check("未列出的怪不进 monsters", sorted(d.monster_ids) == [1],
              sorted(d.monster_ids))
        frame = d.detect(_blank_frame())
        check("推理结果只有列表内的怪", len(frame.monsters) == 1
              and frame.monsters[0].cls_id == 1,
              [m.cls_id for m in frame.monsters])
    finally:
        restore()

    restore = _with_cfg(PLAYER_CLASS_NAMES=["Player"],
                        OTHER_PLAYER_CLASS_NAMES=[],
                        IGNORED_CLASS_NAMES=[],
                        MONSTER_CLASS_NAMES=None)
    try:
        d = _fake_detector({0: "Player", 1: "甲", 2: "乙"})
        check("None 与 \"*\" 等价（通配）", d.wildcard_monsters is True
              and sorted(d.monster_ids) == [1, 2],
              f"{d.wildcard_monsters}/{sorted(d.monster_ids)}")
    finally:
        restore()


def test_class_name_source_priority():
    print("\n【64】类名来源优先级：配置 > 模型 names > classes.txt > data.yaml > 旧兜底")
    import tempfile

    # 1) 配置显式列表最优先：模型里同时有 Player 和 主角色，取配置写的那个
    roles = resolve_roles({0: "Player", 1: "主角色", 2: "小怪"},
                          player_names=["主角色"], other_player_names=[],
                          ignored_names=[], monster_names="*",
                          ladder_names=("Ladder",))
    check("配置显式列表压过模型 names 的原生 Player",
          roles["player_ids"] == {1} and roles["player_source"] == "config",
          f"{sorted(roles['player_ids'])}/{roles['player_source']}")

    restore = _with_cfg(PLAYER_CLASS_NAMES=["Player"],
                        OTHER_PLAYER_CLASS_NAMES=[],
                        IGNORED_CLASS_NAMES=[], MONSTER_CLASS_NAMES="*")
    try:
        # 2) 模型元数据优先于 classes.txt
        with tempfile.TemporaryDirectory() as tmp:
            _write_text(os.path.join(tmp, "classes.txt"), "甲\n乙\n")
            model_path = os.path.join(tmp, "best.pt")
            d = _fake_detector({0: "Player", 1: "Mob"}, model_path=model_path)
            check("模型 names 有效时不读 classes.txt",
                  d.class_name_source == "model"
                  and d.names == {0: "Player", 1: "Mob"},
                  f"{d.class_name_source}/{d.names}")

        # 3) 模型只有 class0.. 占位名 → classes.txt 优先于 data.yaml
        with tempfile.TemporaryDirectory() as tmp:
            _write_text(os.path.join(tmp, "classes.txt"), "Player\n甲\n")
            _write_text(os.path.join(tmp, "data.yaml"),
                        "names: [某某, 另一只]\n")
            d = _fake_detector({0: "class0", 1: "class1"},
                               model_path=os.path.join(tmp, "best.pt"))
            check("class0.. 占位名视为无名字（不当成真类名）",
                  d.class_name_source == "classes.txt", d.class_name_source)
            check("classes.txt 优先于 data.yaml",
                  d.names == {0: "Player", 1: "甲"}, d.names)

        # 4) 没有 classes.txt 时才用 data.yaml
        with tempfile.TemporaryDirectory() as tmp:
            _write_text(os.path.join(tmp, "data.yaml"),
                        "names:\n  0: Player\n  1: 绿水灵\n")
            d = _fake_detector({}, model_path=os.path.join(tmp, "best.pt"))
            check("只有 data.yaml 时用它兜底",
                  d.class_name_source == "data.yaml"
                  and d.names == {0: "Player", 1: "绿水灵"},
                  f"{d.class_name_source}/{d.names}")

        # 5) 什么都没有 → 旧 8 类兜底 ID
        with _DetectorLogSink() as sink:
            d = _fake_detector(
                {}, model_path=os.path.join(tempfile.gettempdir(),
                                            "auto-main-no-model", "best.pt"))
            check("来源标记为旧 8 类兜底",
                  d.class_name_source == "legacy", d.class_name_source)
            check("兜底主角=CLASS_PLAYER",
                  d.player_ids == {int(cfg.CLASS_PLAYER)}, sorted(d.player_ids))
            check("兜底怪物=CLASS_MONSTER",
                  d.monster_ids == {int(x) for x in cfg.CLASS_MONSTER},
                  sorted(d.monster_ids))
            check("兜底梯子=CLASS_LADDER",
                  d.ladder_ids == {int(cfg.CLASS_LADDER)}, sorted(d.ladder_ids))
            check("兜底时打 WARN 说明改哪",
                  any("旧 8 类" in text for text in sink.warnings()),
                  sink.warnings()[:2])
        check("占位名过滤函数本身有效（class0..class3 全丢）",
              usable_names({"0": "class0", "1": "class1", "2": "class2",
                            "3": "class3"}) == {}, usable_names(
                                {"0": "class0", "1": "class1"}))
    finally:
        restore()


def test_class_name_files_utf8():
    print("\n【65】UTF-8 中文类名 / data.yaml 的 list 与 dict 两种写法")
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        txt = os.path.join(tmp, "classes.txt")
        _write_text(txt, "主角\n绿水灵\n蓝蘑菇\n")
        check("classes.txt 中文按行号解析",
              read_classes_txt(txt) == {0: "主角", 1: "绿水灵", 2: "蓝蘑菇"},
              read_classes_txt(txt))
        _write_text(txt, "主角\n\n绿水灵\n", encoding="utf-8-sig")
        check("BOM 与空行不让后面的 ID 前移",
              read_classes_txt(txt) == {0: "主角", 2: "绿水灵"},
              read_classes_txt(txt))

        yaml_path = os.path.join(tmp, "data.yaml")
        _write_text(yaml_path, "path: .\ntrain: images\nnames: [主角色, 绿水灵]\n")
        check("data.yaml 列表写法",
              read_data_yaml_names(yaml_path) == {0: "主角色", 1: "绿水灵"},
              read_data_yaml_names(yaml_path))
        _write_text(yaml_path,
                    "names:\n  0: 主角色\n  1: 绿水灵\n  2: 蓝蘑菇\n")
        check("data.yaml 映射写法",
              read_data_yaml_names(yaml_path)
              == {0: "主角色", 1: "绿水灵", 2: "蓝蘑菇"},
              read_data_yaml_names(yaml_path))

        # 没装 PyYAML 时走最小解析：直接测文本入口，避免依赖环境
        check("最小解析支持 `- 类名` 列表",
              parse_data_yaml_names_text("names:\n  - 主角色\n  - 绿水灵\n")
              == {0: "主角色", 1: "绿水灵"},
              parse_data_yaml_names_text("names:\n  - 主角色\n  - 绿水灵\n"))
        check("最小解析支持 `0: 类名` 映射",
              parse_data_yaml_names_text("names:\n  0: 主角色\n  1: 绿水灵\n")
              == {0: "主角色", 1: "绿水灵"},
              parse_data_yaml_names_text("names:\n  0: 主角色\n  1: 绿水灵\n"))
        check("最小解析遇到同级键立即停止",
              parse_data_yaml_names_text("names:\n  0: 甲\npath: .\n")
              == {0: "甲"},
              parse_data_yaml_names_text("names:\n  0: 甲\npath: .\n"))

        # 端到端：中文 data.yaml 驱动整套解析（先删掉 classes.txt，避免抢优先级）
        os.remove(txt)
        restore = _with_cfg(PLAYER_CLASS_NAMES=["主角色"],
                            OTHER_PLAYER_CLASS_NAMES=[],
                            IGNORED_CLASS_NAMES=[], MONSTER_CLASS_NAMES="*")
        try:
            d = _fake_detector({}, model_path=os.path.join(tmp, "best.pt"))
            check("中文 data.yaml 端到端解析出主角",
                  d.class_name_source == "data.yaml"
                  and d.player_ids == {0}
                  and sorted(d.monster_ids) == [1, 2],
                  f"{d.class_name_source}/{sorted(d.player_ids)}"
                  f"/{sorted(d.monster_ids)}")
        finally:
            restore()


def test_class_mapping_preflight():
    print("\n【66】兜底 WARN / preflight 新语义（主角+怪物必需，梯子可空）")
    from src import preflight

    restore = _with_cfg(PLAYER_CLASS_NAMES=["Player"],
                        OTHER_PLAYER_CLASS_NAMES=[],
                        IGNORED_CLASS_NAMES=[], MONSTER_CLASS_NAMES="*")
    try:
        with _DetectorLogSink():
            legacy = _fake_detector(
                {}, model_path=os.path.join("/tmp", "auto-main-no-model-2",
                                            "best.pt"))
        report = preflight.after_model(legacy, warmup=False, strict=False)
        check("兜底态只 WARN 不 FAIL",
              report.has_warn and not report.has_fail, report.lines())
        check("兜底提示里写清来源",
              any("旧 8 类" in line for line in report.warn_lines()),
              report.warn_lines())

        no_player = _fake_detector({0: "甲", 1: "乙"})
        report = preflight.after_model(no_player, warmup=False, strict=False)
        check("解析不出主角 → FAIL",
              report.has_fail
              and any("主角" in line for line in report.fail_lines()),
              report.lines())
        check("主角缺失的提示给出 PLAYER_CLASS_NAMES 修法",
              any("PLAYER_CLASS_NAMES" in line for line in report.fail_lines()),
              report.fail_lines())

        restore2 = _with_cfg(PLAYER_CLASS_NAMES=["甲"],
                             MONSTER_CLASS_NAMES=["不存在的怪"])
        try:
            no_monster = _fake_detector({0: "甲", 1: "乙"})
            report = preflight.after_model(no_monster, warmup=False,
                                           strict=False)
            check("解析不出怪物 → FAIL",
                  report.has_fail
                  and any("怪物" in line for line in report.fail_lines()),
                  report.lines())
        finally:
            restore2()

        restore3 = _with_cfg(PLAYER_CLASS_NAMES=["主角色"],
                             MONSTER_CLASS_NAMES="*")
        try:
            no_ladder = _fake_detector({0: "主角色", 1: "绿水灵"})
            report = preflight.after_model(no_ladder, warmup=False,
                                           strict=False)
            check("没有梯子类只是 WARN，不拦住启动",
                  report.has_warn and not report.has_fail, report.lines())
            check("梯子提示说明这是正常状态",
                  any("正常状态" in line for line in report.warn_lines()),
                  report.warn_lines())
            check("类别来源按新语义展示（模型元数据 + 类别数）",
                  any("模型元数据（2 类）" in line for line in report.lines()),
                  report.lines())
        finally:
            restore3()
    finally:
        restore()


def test_custom_config_class_names():
    print("\n【68】外置 YAML：类名键支持 \"*\" / 列表 / 逗号分隔，非法类型报错")
    from src.custom_config import apply_custom_config

    restore = _with_cfg(PLAYER_CLASS_NAMES=["Player"],
                        OTHER_PLAYER_CLASS_NAMES=[],
                        IGNORED_CLASS_NAMES=[], MONSTER_CLASS_NAMES="*")
    try:
        report = apply_custom_config(data={
            "MONSTER_CLASS_NAMES": ["绿水灵", "蓝蘑菇"],
            "PLAYER_CLASS_NAMES": "主角色, 主角_L",
            "IGNORED_CLASS_NAMES": ["宠物"],
        }, strict=False)
        check("YAML 列表写法被接受且无错误",
              not report["errors"]
              and cfg.MONSTER_CLASS_NAMES == ["绿水灵", "蓝蘑菇"],
              report["errors"] or cfg.MONSTER_CLASS_NAMES)
        check("逗号分隔字符串拆成列表",
              cfg.PLAYER_CLASS_NAMES == ["主角色", "主角_L"],
              cfg.PLAYER_CLASS_NAMES)
        check("忽略类同样支持列表", cfg.IGNORED_CLASS_NAMES == ["宠物"],
              cfg.IGNORED_CLASS_NAMES)

        report = apply_custom_config(data={"MONSTER_CLASS_NAMES": "*"},
                                     strict=False)
        check("通配字符串原样保留",
              not report["errors"] and cfg.MONSTER_CLASS_NAMES == "*",
              report["errors"] or cfg.MONSTER_CLASS_NAMES)

        report = apply_custom_config(data={"MONSTER_CLASS_NAMES": 3},
                                     strict=False)
        check("非法类型给中文错误提示",
              bool(report["errors"]) and "类名列表" in report["errors"][0],
              report["errors"])
        check("非法值不落地（仍是上一次的 \"*\"）",
              cfg.MONSTER_CLASS_NAMES == "*", cfg.MONSTER_CLASS_NAMES)
    finally:
        restore()


def test_detector_single_backend_path():
    print("\n【67】pt / onnx 统一走 YOLO(path)：不写后缀分支")
    import inspect

    from src import detector as detector_module

    source = inspect.getsource(detector_module)
    check("没有按 .pt/.onnx 后缀分支",
          'endswith(".pt")' not in source
          and "endswith('.pt')" not in source
          and 'endswith(".onnx")' not in source
          and "endswith('.onnx')" not in source)
    check("构造统一走 YOLO(model_path)", "YOLO(model_path)" in source)
    check("旧 8 类只作为兜底显示表保留",
          LEGACY_CLASS_NAMES[4] == "Player" and LEGACY_CLASS_NAMES[1] == "Ladder")
    check("模型 names 为空时 resolve_name_table 退回 legacy",
          resolve_name_table({}, "models/best.pt") == ({}, "legacy"),
          resolve_name_table({}, "models/best.pt"))


# ─────────── 第二步：拆掉 Ground / Ladder 的 YOLO 依赖（2026-12-16）───────────

def _chinese_three_class_boxes():
    """640×480 画面：主角色在锚点附近，两只怪同层并排在右侧。"""
    return [Box(0, 0.92, [290, 380, 340, 460]),
            Box(1, 0.85, [420, 380, 460, 440]),
            Box(2, 0.84, [520, 380, 560, 440])]


def test_end_to_end_chinese_model():
    print("\n【69】端到端：中文三类模型（无 Ground/Ladder）识别→血条→本层计数→换台→巡逻")
    restore = _with_cfg(PLAYER_CLASS_NAMES=["主角色"],
                        OTHER_PLAYER_CLASS_NAMES=[],
                        IGNORED_CLASS_NAMES=[], MONSTER_CLASS_NAMES="*",
                        MONSTER_HP_ENABLED=True)
    try:
        with _DetectorLogSink() as sink:
            d = _fake_detector({0: "主角色", 1: "绿水灵", 2: "蓝蘑菇"},
                               _chinese_three_class_boxes())
            frame = d.detect(_blank_frame())
            errors = sink.errors()
        check("模型没有 Ground/Ladder 类也能正常加载",
              d.class_name_source == "model" and d.ladder_ids == set(),
              f"{d.class_name_source}/{sorted(d.ladder_ids)}")
        check("识别出 1 主角 + 2 怪、frame.ladders 为空",
              len(frame.players) == 1 and len(frame.monsters) == 2
              and frame.ladders == [],
              f"{len(frame.players)}/{len(frame.monsters)}/"
              f"{len(frame.ladders)}")
        player = d.select_player(frame)
        check("仍能选出本体", player is not None, f"{player}")

        samples = MonsterHPBarDetector().detect_batch(
            _blank_frame(), frame.monsters)
        check("血条检测按 monster_ids 的结果逐个出样本（不看类名）",
              len(samples) == 2 and all("has_hp_bar" in s for s in samples),
              samples)
        targets = MonsterTracker().update(frame.monsters, player,
                                          frame.width, 0.0, samples)
        check("本层计数=2（脚底 Y + x 区间，无需地面框）",
              count_platform_alive(targets, player, frame.width) == 2,
              count_platform_alive(targets, player, frame.width))
        check("整条链路没有 ERROR 日志", not errors, errors[:2])

        clock = FakeClock(0.0)
        c, events = make_controller(clock, stub_press=True)
        _fresh_controller(c)
        fsm = CombatFSM(c, clock=clock, rng=random.Random(0))
        fsm.topology = parse_topology({
            "platforms": [
                {"platform_id": 1, "y_band": 1004, "x_min": 100, "x_max": 1200},
                {"platform_id": 2, "y_band": 1001, "x_min": 100, "x_max": 1200},
            ],
            "edges": [{"from": 1, "to": 2, "type": "drop",
                       "x_min": 700, "x_max": 800}],
        })
        mobs = [mob_at(x, feet=430) for x in (380, 440, 500, 560)]
        for t in (0.0, 0.7, 1.0):
            clock.set(t)
            fsm.update(player, mobs, frame.ladders, now=t,
                       frame_width=frame.width, layer_band=1004,
                       layer_source="minimap")
        check("满怪按拓扑 drop 边规划换台（模型无梯子类也成立）",
              fsm.state == "switch" and bool(fsm._path)
              and fsm._path[0]["action"] == "drop", f"{fsm._path}")
        clock.set(1.2)
        fsm.update(player, mobs, frame.ladders, now=1.2,
                   frame_width=frame.width, layer_band=1004,
                   layer_source="minimap")
        check("换台过程中不会去按抓梯键",
              presses(events, cfg.KEY_LADDER_GRAB) == 0, f"{events}")

        clock2 = FakeClock(0.0)
        c2, _events2 = make_controller(clock2, stub_press=True)
        _fresh_controller(c2)
        fsm2 = CombatFSM(c2, clock=clock2, rng=random.Random(2))
        fsm2.topology = parse_topology({})
        fsm2.update(player, [], frame.ladders, now=0.0,
                    frame_width=frame.width)
        clock2.set(float(cfg.IDLE_PATROL_SEC) + 0.01)
        fsm2.update(player, [], frame.ladders,
                    now=float(cfg.IDLE_PATROL_SEC) + 0.01,
                    frame_width=frame.width)
        check("无怪后照常巡逻，frame.ladders 为空不报错",
              fsm2.state in ("patrol", "patrol_turn")
              and c2.held_dir in ("left", "right"),
              f"{fsm2.state}/{c2.held_dir}")
    finally:
        restore()


def test_switch_without_topology_pure_patrol():
    print("\n【70】无拓扑 + 无梯子类：换台请求降级纯巡逻，不抛异常、不猜梯子位置")
    restore = _with_cfg(PLAYER_CLASS_NAMES=["主角色"],
                        OTHER_PLAYER_CLASS_NAMES=[],
                        IGNORED_CLASS_NAMES=[], MONSTER_CLASS_NAMES="*",
                        MAP_TOPOLOGY={})
    try:
        with _DetectorLogSink():
            d = _fake_detector({0: "主角色", 1: "绿水灵"})
        check("模型里没有梯子类", d.ladder_ids == set(), sorted(d.ladder_ids))

        player = det("Player", 500, 400, 50, 80, 0.9, 4)
        mobs = [mob_at(x) for x in (420, 480, 540, 600)]
        clock = FakeClock(0.0)
        c, events = make_controller(clock, stub_press=True)
        _fresh_controller(c)
        fsm = CombatFSM(c, clock=clock, rng=random.Random(0))
        fsm.topology = parse_topology({})
        error = ""
        try:
            for t in (0.0, 0.7, 1.0, 1.2, 1.5):
                clock.set(t)
                fsm.update(player, mobs, [], now=t, frame_width=1366,
                           layer_band=1004, layer_source="minimap")
        except Exception as e:                                   # noqa: BLE001
            error = f"{type(e).__name__}: {e}"
        check("无拓扑时换台不抛异常", error == "", error)
        check("降级成纯巡逻（仍在换台状态，但已在走位）",
              fsm.state == "switch" and c.held_dir in ("left", "right"),
              f"{fsm.state}/{c.held_dir}")
        check("不抓梯、不记忆梯子目标",
              presses(events, cfg.KEY_LADDER_GRAB) == 0
              and fsm._ladder_target is None, f"{events}")
        check("路径缓存保持空（没猜出假路径）", fsm._path == [], f"{fsm._path}")
    finally:
        restore()


def test_legacy_wildcard_excludes_ground():
    print("\n【71】legacy 8 类 + 通配：id 0（旧 Ground）不进怪物，提示只打一次")
    import tempfile

    boxes = [Box(0, 0.95, [0, 400, 639, 479]),      # 旧 Ground 地面框
             Box(4, 0.90, [290, 380, 340, 460]),    # 旧 Player
             Box(2, 0.85, [420, 380, 460, 440])]    # 旧 Mushroom
    restore = _with_cfg(PLAYER_CLASS_NAMES=["Player"],
                        OTHER_PLAYER_CLASS_NAMES=[],
                        IGNORED_CLASS_NAMES=[], MONSTER_CLASS_NAMES="*",
                        CLASS_PLAYER=4, CLASS_MONSTER=[2, 3, 5, 6, 7],
                        CLASS_LADDER=1)
    try:
        with _DetectorLogSink() as sink:
            d = _fake_detector({}, model_path=os.path.join(
                tempfile.gettempdir(), "auto-main-legacy-ground", "best.pt"),
                boxes=boxes)
            frame = d.detect(_blank_frame())
            texts = sink.texts()
        check("来源=legacy 且怪物通配",
              d.class_name_source == "legacy" and d.wildcard_monsters is True,
              f"{d.class_name_source}/{d.wildcard_monsters}")
        check("id 0 被排除出怪物集合",
              0 not in d.monster_ids and d.excluded_monster_ids == {0},
              f"{sorted(d.monster_ids)}/{sorted(d.excluded_monster_ids)}")
        check("推理过滤里也没有地面类",
              d.class_filter is not None and 0 not in d.class_filter,
              d.class_filter)
        check("地面框既不进 monsters 也不进 detections",
              all(m.cls_id != 0 for m in frame.monsters)
              and all(x.cls_id != 0 for x in frame.detections),
              [x.cls_id for x in frame.detections])
        check("真实怪照常进 monsters",
              [m.cls_id for m in frame.monsters] == [2],
              [m.cls_id for m in frame.monsters])
        check("自保提示只打一次",
              sum(1 for text in texts if "旧 Ground" in text) == 1, texts)
    finally:
        restore()


def test_ground_boxes_ignored_everywhere():
    print("\n【74】地面框不参与选怪/本层计数/平台边界（无 Ground 类也照跑）")
    import tempfile

    boxes = [Box(0, 0.95, [0, 400, 639, 479]),      # 旧 Ground 地面框
             Box(4, 0.90, [290, 380, 340, 460]),
             Box(2, 0.85, [420, 380, 460, 440])]
    restore = _with_cfg(PLAYER_CLASS_NAMES=["Player"],
                        OTHER_PLAYER_CLASS_NAMES=[],
                        IGNORED_CLASS_NAMES=[], MONSTER_CLASS_NAMES="*")
    try:
        with _DetectorLogSink():
            d = _fake_detector({}, model_path=os.path.join(
                tempfile.gettempdir(), "auto-main-ground-ignore",
                "best.pt"), boxes=boxes)
            frame = d.detect(_blank_frame())
        player = d.select_player(frame)
        check("本体仍能选出", player is not None, f"{player}")
        targets = MonsterTracker().update(frame.monsters, player,
                                          frame.width, 0.0)
        check("候选目标里没有地面框",
              len(targets) == 1 and getattr(targets[0], "cls_id", -1) == 2,
              [getattr(m, "cls_id", -1) for m in targets])
        check("选怪结果就是那只真怪",
              select_nearest_monster(targets, player)[0] is targets[0],
              f"{select_nearest_monster(targets, player)[0]}")
        check("本层计数只算真怪",
              count_platform_alive(targets, player, frame.width) == 1,
              count_platform_alive(targets, player, frame.width))

        # 平台边界只来自拓扑 x_min/x_max + 边距（小地图层驱动），与地面框无关
        clock = FakeClock(0.0)
        c, _events = make_controller(clock, stub_press=True)
        _fresh_controller(c)
        fsm = CombatFSM(c, clock=clock, rng=random.Random(0))
        fsm.topology = parse_topology({
            "platforms": [{"platform_id": 1, "y_band": 1004,
                           "x_min": 300, "x_max": 1000}],
            "edges": [],
        })
        fsm.update(player, targets, frame.ladders, now=0.0,
                   frame_width=frame.width, layer_band=1004,
                   layer_source="minimap")
        check("平台安全区间按拓扑收缩（与地面框无关）",
              fsm.x_bounds == (340.0, 960.0), f"{fsm.x_bounds}")
        check("状态机的本层怪数=1", fsm.platform_alive == 1,
              f"{fsm.platform_alive}")
    finally:
        restore()


def test_crowd_guard_other_players_paths():
    print("\n【72】CrowdGuard：other_players 有值/无值两条路径")
    own = det("Player", 300, 400, 50, 80, 0.9, 4)
    guest = det("Guest", 500, 400, 50, 80, 0.9, 1)
    other = det("Player", 800, 400, 50, 80, 0.9, 4)
    near_dup = det("Player", 310, 405, 50, 80, 0.6, 4)

    frame_new = FrameDetections(players=[own], other_players=[guest])
    frame_old = FrameDetections(players=[own, other])
    check("路人组非空时直接用 other_players",
          other_player_list(frame_new, own) == [guest],
          f"{other_player_list(frame_new, own)}")
    check("路人组为空时退回 players 减自己",
          other_player_list(frame_old, own) == [other],
          f"{other_player_list(frame_old, own)}")
    check("只有自己时退回 0 个",
          other_player_list(FrameDetections(players=[own]), own) == [])
    check("同一位置的第二份自己框不算路人",
          other_player_list(FrameDetections(players=[own, near_dup, other]),
                            own) == [other],
          f"{other_player_list(FrameDetections(players=[own, near_dup, other]), own)}")
    check("空帧/空列表安全",
          other_player_list(None, own) == []
          and other_player_list(FrameDetections(), None) == [])

    restore = _with_cfg(CROWD_GUARD_ENABLED=True, CROWD_MIN_PLAYERS=1,
                        CROWD_TRIGGER_SEC=1.0, CROWD_PRESENCE_GRACE_SEC=0.6,
                        CROWD_CLEAR_SEC=3.0, CROWD_BEEP_ENABLED=False)
    try:
        g1 = CrowdGuard(notifier=lambda n=1: None)
        active = False
        for t in (0.0, 0.5, 1.1):
            active = g1.update(t, other_player_list(frame_new, own))
        check("路人组路径能触发保护", active is True and g1.active is True)

        g2 = CrowdGuard(notifier=lambda n=1: None)
        for t in (0.0, 0.5, 1.1):
            g2.update(t, other_player_list(frame_old, own))
        check("旧语义路径同样能触发保护", g2.active is True)

        g3 = CrowdGuard(notifier=lambda n=1: None)
        for t in (0.0, 0.5, 1.1):
            g3.update(t, other_player_list(FrameDetections(players=[own]), own))
        check("只有自己时永远不触发", g3.active is False)
    finally:
        restore()


def test_topology_ladder_without_ladder_class():
    print("\n【73】有拓扑 + 梯子类缺失：仍按拓扑 x 走到位并抓梯")
    with _DetectorLogSink():
        d = _fake_detector({0: "主角色", 1: "绿水灵", 2: "蓝蘑菇"},
                           [Box(0, 0.92, [290, 380, 340, 460])])
    frame = d.detect(_blank_frame())
    check("梯子类缺失且 frame.ladders 为空",
          d.ladder_ids == set() and frame.ladders == [],
          f"{sorted(d.ladder_ids)}/{frame.ladders}")

    restore = _with_cfg(MAP_TOPOLOGY={})
    old_prob = cfg.LADDER_TRY_PROB
    cfg.LADDER_TRY_PROB = 1.0
    try:
        clock = FakeClock(0.0)
        c, events = make_controller(clock, stub_press=True)
        _fresh_controller(c)
        fsm = CombatFSM(c, clock=clock, rng=random.Random(0))
        fsm.topology = parse_topology({
            "platforms": [
                {"platform_id": 1, "y_band": 1004, "x_min": 100, "x_max": 1200},
                {"platform_id": 2, "y_band": 1001, "x_min": 100, "x_max": 1200},
            ],
            "edges": [{"from": 1, "to": 2, "type": "ladder", "x": 800}],
        })
        player = det("Player", 500, 400, 50, 80, 0.9, 4)
        fsm.update(player, [], frame.ladders, now=0.0, frame_width=1366,
                   layer_band=1004, layer_source="minimap")
        clock.set(float(cfg.IDLE_PATROL_SEC) + 0.01)
        fsm.update(player, [], frame.ladders,
                   now=float(cfg.IDLE_PATROL_SEC) + 0.01, frame_width=1366,
                   layer_band=1004, layer_source="minimap")
        check("朝拓扑梯子 x=800 走", c.held_dir == "right", f"{c.held_dir}")

        near = det("Player", 795, 400, 50, 80, 0.9, 4)
        clock.set(float(cfg.IDLE_PATROL_SEC) + 1.5)
        fsm.update(near, [], frame.ladders,
                   now=float(cfg.IDLE_PATROL_SEC) + 1.5, frame_width=1366,
                   layer_band=1004, layer_source="minimap")
        check("走到 x 附近按抓梯键",
              presses(events, cfg.KEY_LADDER_GRAB) == 1, f"{events}")
        check("抓梯期间不报错且状态正常",
              fsm.state in ("patrol", "idle", "patrol_turn"), fsm.state)
    finally:
        cfg.LADDER_TRY_PROB = old_prob
        restore()


# ─────────────── 抓帧时间戳贯穿 / 沿用帧不当新观测 ───────────────

def test_frame_timestamps():
    print("\n【75】抓帧时间戳贯穿 / 沿用帧不当新观测")
    main_mod, import_error = _import_main_for_test()
    if main_mod is None:
        check("可导入 src.main（pywin32/mss 齐全）", False, import_error)
        return
    rect = {"left": 0, "top": 0, "width": 4, "height": 3}
    frames = [np.zeros((3, 4, 3), dtype=np.uint8) for _ in range(3)]
    feed = iter(frames)
    cap = main_mod.ScreenCapture(grabber=lambda _r: next(feed))
    metas = []
    for ts in (10.0, 10.033, 10.071):
        img, meta = cap.capture_frame(rect, ts=ts)
        metas.append(meta)
    check("抓帧成功返回图像与元数据",
          all(m.ok for m in metas) and all(m.frame_id for m in metas))
    ids = [m.frame_id for m in metas]
    check("帧号严格递增且不重复",
          ids == [1, 2, 3] and len(set(ids)) == 3, ids)
    stamps = [m.captured_at for m in metas]
    check("采集时刻单调递增",
          all(b > a for a, b in zip(stamps, stamps[1:])), stamps)
    check("元数据记录墙钟与尺寸",
          all(m.captured_wall > 0 and (m.width, m.height) == (4, 3)
              for m in metas), (metas[-1].captured_wall, metas[-1].width))

    fail_cap = main_mod.ScreenCapture(grabber=lambda _r: None)
    img, meta = fail_cap.capture_frame(rect, ts=9.0)
    check("抓帧失败：返回 None 且原因可见",
          img is None and meta.ok is False and "empty" in meta.reason,
          (img, meta.reason))
    small_cap = main_mod.ScreenCapture(
        grabber=lambda _r: np.zeros((2, 2, 3), dtype=np.uint8))
    img, meta = small_cap.capture_frame(rect, ts=9.5)
    check("尺寸不一致要标记 size_mismatch",
          img is not None and meta.reason == "size_mismatch", meta.reason)
    check("失败帧同样占用帧号（保证不重复）", meta.frame_id == 1, meta.frame_id)

    frame = FrameDetections(width=4, height=3, capture_ts=1.0,
                            capture_wall=50.0, frame_id=7)
    reused = reuse_detections(frame)
    check("沿用帧复制并标 same_frame",
          reused.same_frame is True and frame.same_frame is False)
    check("沿用帧保留原帧号/采集时刻",
          reused.frame_id == 7 and reused.capture_ts == 1.0, reused.frame_id)
    check("复用次数累加", reuse_detections(reused).reuse_count == 2)

    text = frame_age_text(
        FrameDetections(capture_ts=100.0, detect_ts=100.04, frame_id=3), 100.05)
    check("帧龄格式固定（采集→检测→决策）",
          re.fullmatch(r"帧龄 cap_det=40\.0ms det_dec=10\.0ms "
                       r"total=50\.0ms id=3 same=0", text) is not None, text)
    reused_text = frame_age_text(reused, 2.0)
    check("沿用帧年龄带 same=1 且 id 不变",
          "same=1" in reused_text and "id=7" in reused_text, reused_text)

    d = YoloDetector.__new__(YoloDetector)
    d.model = lambda _img, **_kwargs: []
    d.class_filter = None
    d.last_frame = FrameDetections()
    blank = np.zeros((6, 8, 3), dtype=np.uint8)
    f1 = d.detect(blank, capture_ts=10.0, frame_id=1, capture_wall=100.0)
    f2 = d.detect(blank, capture_ts=10.033, frame_id=2, capture_wall=100.033)
    check("检测结果携带采集时刻/帧号/墙钟",
          f1.capture_ts == 10.0 and f1.frame_id == 1
          and f1.capture_wall == 100.0, f1.capture_ts)
    check("帧号不重复且检测完成时刻不早于采集",
          f2.frame_id == 2 and f2.same_frame is False
          and f2.detect_ts >= f2.capture_ts, f2.detect_ts)

    clock = FakeClock(0.0)
    tracker = PlayerLostTracker(clock=clock, grace_sec=0.45, lost_sec=2.0,
                                retry_interval_sec=10.0, warn_interval_sec=10.0)
    tracker.select_player = lambda frame, _last=None: (
        frame.players[0] if frame.players else None)
    dets = FrameDetections(width=1000, height=600, capture_wall=0.0)
    dets.players = [det("Player", 500, 400, 50, 80, 0.9, 4)]
    player, pick = tracker.update(dets, 0.0)
    check("真实帧记为新观测",
          player is not None and pick == "ok" and tracker.last_seen == 0.0,
          (pick, tracker.last_seen))

    same = reuse_detections(dets)
    states = []
    for step in range(1, 12):
        clock.set(step * 0.1)
        player, pick = tracker.update(same, clock.t,
                                      obs_ts=same.capture_wall)
        states.append((pick, tracker.state))
    check("沿用帧不刷新最后观测时刻", tracker.last_seen == 0.0,
          tracker.last_seen)
    check("沿用帧仍给位置但状态按时变老",
          states[0][0] == "same" and states[-1][1] in ("retry", "lost"),
          states[-1])
    clock.set(2.5)
    tracker.update(same, clock.t, obs_ts=same.capture_wall)
    check("沿用帧超过 lost 阈值最终判 lost", tracker.state == "lost",
          tracker.state)


def main():
    test_parse_excludes_player()
    test_select_player()
    test_nearest_target()
    test_controller()
    test_group_attack()
    test_buff_cooldown()
    test_pickup()
    test_humanize_bounds()
    test_patrol()
    test_ladder_exposure()
    test_blacklist()
    test_down_jump()
    test_crowd_guard()
    test_anomaly_monitor()
    test_key_driver()
    test_auto_heal_validity()
    test_fsm_suspend()
    test_monster_hp_logic()
    test_monster_tracker()
    test_platform_switch()
    test_no_damage_blacklist()
    test_minimap_geometry()
    test_minimap_layer_resolver()
    test_layer_freshness()
    test_percept_grading()
    test_player_lost_state_machine()
    test_player_lost_warning_without_hook()
    test_player_lost_detector_roi()
    test_minimap_static_ui()
    test_minimap_fixtures()
    test_minimap_band_trust()
    test_minimap_canvas_guard()
    test_minimap_forced_and_reset()
    test_minimap_switch_layer()
    test_dry_run_driver()
    test_topology_parse_and_plan()
    test_topology_switch()
    test_platform_bounds_guard()
    test_stuck_watchdog()
    test_items_blocked_while_busy()
    test_calib_image()
    test_override_signal()
    test_override_integration()
    test_topology_recorder()
    test_humanize_bounds()
    test_crowd_escalation()
    test_channel_sequence()
    test_override_shared()
    test_custom_config()
    test_topology_manager()
    test_diagnose_output()
    test_dash_skill()
    test_login_guard()
    test_low_hp_fallback()
    test_phase8_disabled_baseline()
    test_map_fingerprint()
    test_map_switch_watcher()
    test_map_switch_integration()
    test_map_switch_no_topology()
    test_foreign_map_json_rejected()
    test_frame_timestamps()
    test_apply_topology_signature()
    test_hotkey_failure_visible()
    test_event_format()
    test_run_logging_channels()
    test_preflight_static()
    test_preflight_after_model()
    test_skip_preflight_flag()
    test_channel_start_rejects_concurrent_sequence()
    test_watchdog_combat_gate()
    test_topology_frame_validation()
    test_node_for_x_disambiguation()
    test_switch_step_execution()
    test_switch_reset_and_pause_bounds()
    test_class_mapping_chinese_model()
    test_class_mapping_two_sides()
    test_class_mapping_wildcard()
    test_class_mapping_explicit_list()
    test_class_name_source_priority()
    test_class_name_files_utf8()
    test_class_mapping_preflight()
    test_detector_single_backend_path()
    test_custom_config_class_names()
    test_end_to_end_chinese_model()
    test_switch_without_topology_pure_patrol()
    test_legacy_wildcard_excludes_ground()
    test_crowd_guard_other_players_paths()
    test_topology_ladder_without_ladder_class()
    test_ground_boxes_ignored_everywhere()
    print("-" * 60)
    print(f"通过 {PASS}，失败 {FAIL}，跳过 {SKIP}，待验证 {PENDING}")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
