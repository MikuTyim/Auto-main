#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""规划层（第一步）离线自检：可执行边 / 失败惩罚 / 禁用边 / Dijkstra / sidecar。

覆盖：
  · EXECUTABLE_ACTIONS 与 combat_fsm._execute_step 的分支一致，rope/fall/
    climb_down 能解析、能序列化、但绝不进 plan()；
  · 非 executable 边坐标写歪只告警不致命（不会让整张图导航失效）；
  · Dijkstra：边代价 = 1 + 惩罚，同一对平台多条同动作边按 walk_x 区分实例；
  · 惩罚阶梯 2^n-1（1/3/7）与 NAV_EDGE_PENALTY_CAP 封顶、清空接口；
  · 禁用边按 (action, from, to) 拉黑并跳过规划；总开关关闭时明确“未持久化”；
  · sidecar：默认拓扑 JSON 同目录 nav_state.json、按地图名分组、先写 .tmp
    再 os.replace 原子替换、半截/缺失文件容错、规划时热重载；
  · TopologyManager 扫描不再把 nav_state.json 当地图；
  · as_step() 的 from/key 向后兼容字段；
  · 第一步闭环：choose_goal 按 score 依次试可达候选、全部出边被禁用时
    fail-open 告警并回退巡逻、步骤回执（失败加价/成功减 1/最低 0）、
    换图清空惩罚、步骤执行器新旧路径 A/B 逐帧等价、走廊开关关闭零差异、
    POSE_* 全关时 band() 与 LayerResolver 逐字段等价；
  · 第二步控制台接口：snapshot_state() 的字段形状与 standby/running/paused/
    estop 口径、命令幂等、暂停期间只抬键不脱困、switch_map 清惩罚/航点进度/
    pose/band、route 航点读写 sidecar 与巡逻回传 index、禁用边热更立即影响
    plan()、clear_penalties 清表。

跑法：python -m tools.verify_nav_planning
退出码：0=全部通过；1=有失败。
"""

from __future__ import annotations

import json
import os
import random
import shutil
import sys
import tempfile
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src import config as cfg  # noqa: E402
from src.combat_fsm import CombatFSM  # noqa: E402
from src.map_topology import (  # noqa: E402
    DEFAULT_NAV_STATE_FILENAME, EDGE_ACTIONS, EXECUTABLE_ACTIONS,
    KNOWN_ACTIONS, MapTopology, NavStateFile, TopoEdge, load_topology,
    nav_state_path, parse_topology,
)
from src.minimap_tracker import LayerResolver  # noqa: E402
from src.pose_estimator import PoseEstimator  # noqa: E402
from src.topology_manager import TopologyManager  # noqa: E402

PASS = 0
FAIL = 0


def check(name, cond, actual=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  [OK]   {name}")
        return True
    FAIL += 1
    print(f"  [FAIL] {name}")
    if actual != "":
        print(f"         实际: {actual}")
    return False


def _platforms():
    return [
        {"platform_id": 1, "y_band": 1001, "x_min": 100, "x_max": 1200},
        {"platform_id": 2, "y_band": 1004, "x_min": 50, "x_max": 1300},
        {"platform_id": 3, "y_band": 1007, "x_min": 200, "x_max": 1100},
    ]


def _route(topo, start, goal):
    return [(step["action"], step["from"], step["to"])
            for step in topo.plan(start, goal)]


# ── 第一步闭环：FSM 侧自检的小工具（不达真实按键，全部离线）────────────
class FakeClock:
    def __init__(self, t=0.0):
        self.t = float(t)

    def __call__(self):
        return self.t

    def set(self, t):
        self.t = float(t)


class FakeController:
    """只实现 CombatFSM 会用到的方法，按键按顺序记进 events 供 A/B 对比。"""

    def __init__(self, clock):
        self.clock = clock
        self.events = []
        self.held_dir = None
        self.last_jump_time = -100.0
        self.last_attack_time = 0.0
        self._down_jump = False

    def set_direction(self, direction):
        self.held_dir = direction
        self.events.append(("dir", direction))

    def press_ladder(self):
        self.events.append(("ladder", None))

    def try_jump(self, now=0.0):
        self.last_jump_time = float(now)
        self.events.append(("jump", None))
        return True

    def down_jump_active(self):
        return self._down_jump

    def start_down_jump(self, now=0.0):
        self._down_jump = True
        self.events.append(("downjump", None))
        return True

    def update_down_jump(self, now):
        self._down_jump = False

    def release_all(self):
        self.set_direction(None)

    def reset_transients(self, now=0.0):
        self._down_jump = False

    def press_buff(self, key):
        self.events.append(("buff", key))

    def press_pickup(self):
        self.events.append(("pickup", None))

    def attack_ready_in(self, now):
        return 999.0

    def update_combat(self, *args, **kwargs):
        return ""


def _player(x, y=400.0):
    return types.SimpleNamespace(center=(float(x), float(y)),
                                 bottom_center=(float(x), float(y)))


def _make_fsm(topology=None, t=0.0):
    clock = FakeClock(t)
    ctrl = FakeController(clock)
    fsm = CombatFSM(ctrl, clock=clock, rng=random.Random(0))
    if topology is not None:
        fsm.topology = topology
    return fsm, ctrl, clock


def _switch_topology():
    """1(层0) --ladder x=500--> 2(层1)，用于换台推进 A/B。"""
    return parse_topology({"platforms": [
        {"platform_id": 1, "y_band": 0, "x_min": 0, "x_max": 1300},
        {"platform_id": 2, "y_band": 1, "x_min": 0, "x_max": 1300},
    ], "edges": [
        {"from": 1, "to": 2, "type": "ladder", "x": 500},
    ]})


def _arm_switch(fsm, topo, now=0.0):
    """把 FSM 摆到“换台进行中 + 已有一段 ladder 路径”的现场。"""
    fsm.topology = topo
    fsm.layer_band = 0
    fsm.layer_source = "screen"
    fsm._switch_until = now + 10.0
    fsm._switch_from_layer = 0
    fsm._switch_from_layer_source = "screen"
    fsm._switch_from_feet_y = 400.0
    fsm._path = topo.plan(1, 2)
    fsm._path_goal = 2
    return fsm._path[0]


def _switch_transcript(enabled):
    """同一脚本分别跑新旧路径，返回 (动作文本, 方向序列, 按键事件)。"""
    old = cfg.NAV_STEP_EXECUTOR_ENABLED
    cfg.NAV_STEP_EXECUTOR_ENABLED = enabled
    try:
        fsm, ctrl, clock = _make_fsm(_switch_topology())
        _arm_switch(fsm, fsm.topology)
        texts, dirs = [], []
        for index, x in enumerate([100, 220, 340, 460, 500, 500, 500, 500]):
            clock.set(index * 0.2)
            # 第 6 帧脚底 Y 跨带：换层判据命中，路径 pop（含成功回执）
            y = 400.0 if index < 6 else 600.0
            player = _player(x, y)
            if fsm._switch_active(clock(), player):
                texts.append(fsm._switch_step(clock(), player, [], 1366))
            else:
                texts.append("到达")
            dirs.append(ctrl.held_dir)
        return texts, dirs, list(ctrl.events)
    finally:
        cfg.NAV_STEP_EXECUTOR_ENABLED = old


def _write_map(directory, name, data):
    path = os.path.join(str(directory), f"{name}.json")
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False)
    return path


def test_config_defaults():
    print("\n【1】新增配置键默认值（第一步闭环共 7 个，全部默认关）")
    check("NAV_EDGE_PENALTY_ENABLED 默认关",
          cfg.NAV_EDGE_PENALTY_ENABLED is False, cfg.NAV_EDGE_PENALTY_ENABLED)
    check("NAV_EDGE_PENALTY_CAP 默认 7",
          int(cfg.NAV_EDGE_PENALTY_CAP) == 7, cfg.NAV_EDGE_PENALTY_CAP)
    check("NAV_STATE_ENABLED 默认关",
          cfg.NAV_STATE_ENABLED is False, cfg.NAV_STATE_ENABLED)
    check("NAV_STATE_FILENAME 默认 nav_state.json",
          cfg.NAV_STATE_FILENAME == "nav_state.json", cfg.NAV_STATE_FILENAME)
    check("NAV_STATE_RELOAD_SEC 默认 1.0",
          abs(float(cfg.NAV_STATE_RELOAD_SEC) - 1.0) < 1e-9,
          cfg.NAV_STATE_RELOAD_SEC)
    check("NAV_STEP_EXECUTOR_ENABLED 默认关",
          cfg.NAV_STEP_EXECUTOR_ENABLED is False,
          cfg.NAV_STEP_EXECUTOR_ENABLED)
    check("NAV_CORRIDOR_ENABLED 默认关",
          cfg.NAV_CORRIDOR_ENABLED is False, cfg.NAV_CORRIDOR_ENABLED)
    check("NAV_CORRIDOR_MARGIN_PX 默认 60",
          int(cfg.NAV_CORRIDOR_MARGIN_PX) == 60, cfg.NAV_CORRIDOR_MARGIN_PX)
    check("NAV_POSITION_AWARE_ENABLED 默认关",
          cfg.NAV_POSITION_AWARE_ENABLED is False,
          cfg.NAV_POSITION_AWARE_ENABLED)
    check("NAV_WALK_SPEED_PX 默认 180",
          int(cfg.NAV_WALK_SPEED_PX) == 180, cfg.NAV_WALK_SPEED_PX)
    check("NAV_LADDER_COST_SEC 默认 1.5",
          abs(float(cfg.NAV_LADDER_COST_SEC) - 1.5) < 1e-9,
          cfg.NAV_LADDER_COST_SEC)
    check("NAV_DROP_COST_SEC 默认 0.45",
          abs(float(cfg.NAV_DROP_COST_SEC) - 0.45) < 1e-9,
          cfg.NAV_DROP_COST_SEC)
    check("NAV_JUMP_COST_SEC 默认 0.6",
          abs(float(cfg.NAV_JUMP_COST_SEC) - 0.6) < 1e-9,
          cfg.NAV_JUMP_COST_SEC)
    check("NAV_EDGE_PENALTY_SECONDS 默认 1.0",
          abs(float(cfg.NAV_EDGE_PENALTY_SECONDS) - 1.0) < 1e-9,
          cfg.NAV_EDGE_PENALTY_SECONDS)
    check("阶段 B 运行时开关默认关",
          cfg.NAV_WORLD_ROUTE_ENABLED is False
          and cfg.NAV_SPAWN_MODEL_ENABLED is False,
          (cfg.NAV_WORLD_ROUTE_ENABLED, cfg.NAV_SPAWN_MODEL_ENABLED))
    check("刷新点模型默认参数正确",
          abs(float(cfg.NAV_SPAWN_DEFAULT_RESPAWN_SEC) - 7.0) < 1e-9
          and cfg.NAV_SPAWN_USE_MOB_TIME is True
          and abs(float(cfg.NAV_SPAWN_RESPAWN_SCALE) - 1.0) < 1e-9
          and abs(float(cfg.NAV_SPAWN_UNSEEN_FILL) - 1.0) < 1e-9
          and cfg.NAV_SPAWN_INCLUDE_HIDDEN is False,
          (cfg.NAV_SPAWN_DEFAULT_RESPAWN_SEC, cfg.NAV_SPAWN_USE_MOB_TIME,
           cfg.NAV_SPAWN_RESPAWN_SCALE, cfg.NAV_SPAWN_UNSEEN_FILL,
           cfg.NAV_SPAWN_INCLUDE_HIDDEN))
    check("POSE_* 四个开关默认全关",
          all(getattr(cfg, name) is False for name in (
              "POSE_ESTIMATOR_ENABLED", "POSE_SNAP_ENABLED",
              "POSE_IMPULSE_ENABLED", "POSE_VISION_ENABLED")),
          [getattr(cfg, name) for name in (
              "POSE_ESTIMATOR_ENABLED", "POSE_SNAP_ENABLED",
              "POSE_IMPULSE_ENABLED", "POSE_VISION_ENABLED")])
    extra = [name for name in dir(cfg)
             if name.startswith("NAV_") and name not in (
                 "NAV_EDGE_PENALTY_ENABLED", "NAV_EDGE_PENALTY_CAP",
                 "NAV_STATE_ENABLED", "NAV_STATE_FILENAME",
                 "NAV_STATE_RELOAD_SEC", "NAV_STEP_EXECUTOR_ENABLED",
                 "NAV_CORRIDOR_ENABLED", "NAV_CORRIDOR_MARGIN_PX",
                 "NAV_POSITION_AWARE_ENABLED", "NAV_WALK_SPEED_PX",
                 "NAV_LADDER_COST_SEC", "NAV_DROP_COST_SEC",
                 "NAV_JUMP_COST_SEC", "NAV_EDGE_PENALTY_SECONDS",
                 "NAV_WORLD_ROUTE_ENABLED", "NAV_SPAWN_MODEL_ENABLED",
                 "NAV_SPAWN_DEFAULT_RESPAWN_SEC", "NAV_SPAWN_USE_MOB_TIME",
                 "NAV_SPAWN_RESPAWN_SCALE", "NAV_SPAWN_UNSEEN_FILL",
                 "NAV_SPAWN_INCLUDE_HIDDEN")]
    check("规划层 NAV_* 键集合与预期一致", len(extra) == 0, extra)


def test_executable_whitelist():
    print("\n【2】可执行白名单：与 step 执行分支一致，非可执行边保留不丢弃")
    check("可执行动作 = ladder/drop/jump",
          EXECUTABLE_ACTIONS == ("ladder", "drop", "jump"),
          EXECUTABLE_ACTIONS)
    check("fall/climb_down/rope 可解析但不可执行",
          all(a in KNOWN_ACTIONS and a not in EXECUTABLE_ACTIONS
              for a in ("fall", "climb_down", "rope")), KNOWN_ACTIONS)
    check("EDGE_ACTIONS 向后兼容为可解析集合",
          EDGE_ACTIONS == KNOWN_ACTIONS, EDGE_ACTIONS)

    topo = parse_topology({
        "platforms": _platforms(),
        "edges": [
            {"from": 1, "to": 2, "type": "ladder", "x": 640},
            {"from": 2, "to": 1, "type": "drop", "x_min": 300, "x_max": 420},
            {"from": 3, "to": 1, "type": "jump", "x": 700},
            {"from": 3, "to": 2, "type": "rope", "x": 520},
            {"from": 2, "to": 3, "type": "climb_down", "x": 480},
            {"from": 1, "to": 3, "type": "fall", "x": 260},
            {"from": 1, "to": 2, "type": "bogus", "x": 100},
        ],
    }, "test")
    actions = [edge.action for edge in topo.edges]
    check("rope/climb_down/fall 都保留在解析结果",
          all(a in actions for a in ("rope", "climb_down", "fall")), actions)
    check("未知类型仍丢弃并记错",
          actions.count("bogus") == 0 and any("bogus" in e for e in topo.errors),
          topo.errors)
    exec_map = {edge.action: edge.executable for edge in topo.edges
                if edge.action != "bogus"}
    check("可执行标记只给 ladder/drop/jump",
          exec_map.get("ladder") and exec_map.get("drop")
          and exec_map.get("jump") and not exec_map.get("rope")
          and not exec_map.get("climb_down") and not exec_map.get("fall"),
          exec_map)
    check("显式 executable=True 也压不过白名单（rope 仍 False）",
          TopoEdge(1, 2, "rope", x=100.0, executable=True).executable is False)

    canvas = topo.as_dict()
    rope_items = [e for e in canvas["edges"] if e["type"] == "rope"]
    check("画布数据保留非可执行边并带 executable=false",
          rope_items and rope_items[0]["executable"] is False, canvas["edges"])
    rebuilt = parse_topology(canvas, "roundtrip")
    check("as_dict 可回灌：平台数与边数一致",
          len(rebuilt.platforms) == len(topo.platforms)
          and len(rebuilt.edges) == len(topo.edges),
          f"{len(rebuilt.platforms)}/{len(rebuilt.edges)}")
    check("回灌后可执行标记不漂移",
          [e.executable for e in rebuilt.edges] == [e.executable for e in topo.edges],
          [(e.action, e.executable) for e in rebuilt.edges])


def test_plan_filters_non_executable():
    print("\n【3】plan() 只走 executable 边；不可执行边不会被误执行")
    rope_only = parse_topology({
        "platforms": _platforms(),
        "edges": [{"from": 1, "to": 2, "type": "rope", "x": 640}],
    })
    check("唯一通路是 rope 时返回不可达", rope_only.plan(1, 2) == [],
          rope_only.plan(1, 2))

    detour = parse_topology({
        "platforms": _platforms(),
        "edges": [
            {"from": 1, "to": 2, "type": "rope", "x": 300},
            {"from": 1, "to": 3, "type": "ladder", "x": 640},
            {"from": 3, "to": 2, "type": "jump", "x": 700},
        ],
    })
    check("有可执行绕行时不走 rope",
          _route(detour, 1, 2) == [("ladder", 1, 3), ("jump", 3, 2)],
          _route(detour, 1, 2))

    step = detour.plan(1, 2)[0]
    check("as_step 带 from 与 key（惩罚表键）",
          step.get("from") == 1
          and step.get("key") == ("ladder", 1, 3, 640), step)
    check("as_step 保留旧字段（action/x/x_min/x_max/to）",
          all(k in step for k in ("action", "x", "x_min", "x_max", "to")), step)
    check("旧调用方 .get 读 step 不抛异常",
          step.get("action") == "ladder" and abs(step.get("x") - 640.0) < 1e-9)

    warn = parse_topology({
        "platforms": _platforms(),
        "edges": [{"from": 1, "to": 2, "type": "rope", "x": 9999}],
    })
    check("非可执行边坐标写歪只告警、不判整图不可用",
          warn.active and any("非 executable" in e for e in warn.errors),
          f"{warn.active} {warn.errors}")
    fatal = parse_topology({
        "platforms": _platforms(),
        "edges": [{"from": 1, "to": 2, "type": "ladder", "x": 9999}],
    })
    check("可执行边坐标写歪仍然 fail-closed", not fatal.active,
          f"{fatal.active} {fatal.errors}")


def test_dijkstra_cost():
    print("\n【4】Dijkstra：代价 = 1 + 惩罚，绕行可取代失败直连")
    edges = [
        {"from": 1, "to": 3, "type": "ladder", "x": 640},
        {"from": 1, "to": 2, "type": "ladder", "x": 640},
        {"from": 2, "to": 3, "type": "jump", "x": 900},
    ]
    topo = parse_topology({"platforms": _platforms(), "edges": edges})
    direct = topo.plan(1, 3)
    check("无惩罚时直连（1 段）优先", len(direct) == 1 and direct[0]["to"] == 3,
          direct)
    check("边代价默认 1", topo.edge_cost(
        next(e for e in topo.edges if e.to_id == 3)) == 1.0)

    topo.penalize_step(direct[0])
    old = cfg.NAV_EDGE_PENALTY_ENABLED
    cfg.NAV_EDGE_PENALTY_ENABLED = True
    try:
        direct2 = topo.plan(1, 3)
        check("惩罚 1 时直连代价 2，仍可胜出（绕行也是 2）",
              len(direct2) == 1, direct2)
        topo.penalize_step(direct[0])
        check("惩罚 3 时直连代价 4 > 绕行 2，改走两段",
              _route(topo, 1, 3) == [("ladder", 1, 2), ("jump", 2, 3)],
              _route(topo, 1, 3))
    finally:
        cfg.NAV_EDGE_PENALTY_ENABLED = old

    cfg.NAV_EDGE_PENALTY_ENABLED = False
    try:
        check("关闭惩罚开关后回到直连",
              len(topo.plan(1, 3)) == 1, topo.plan(1, 3))
    finally:
        cfg.NAV_EDGE_PENALTY_ENABLED = old

    gone = parse_topology({"platforms": _platforms(), "edges": edges[:1]})
    check("不可达返回空", gone.plan(3, 1) == [], gone.plan(3, 1))
    check("同平台不需要换台", gone.plan(1, 1) == [], gone.plan(1, 1))
    check("policy/heuristic 形参兼容（不影响结果）",
          gone.plan(1, 3, None, 0) == gone.plan(1, 3)
          and len(gone.plan(1, 3, "prefer_ladder", 5)) == 1)

    tie = parse_topology({"platforms": _platforms(), "edges": [
        {"from": 1, "to": 2, "type": "ladder", "x": 300},
        {"from": 1, "to": 2, "type": "jump", "x": 300},
    ]})
    runs = {tuple(_route(tie, 1, 2)) for _ in range(5)}
    check("同代价时选路稳定可复现", len(runs) == 1, runs)


def test_position_aware_cost():
    print("\n【4b】位置感知寻路 + 真实时间代价（默认关，开启才生效）")
    topo = parse_topology({"platforms": [
        {"platform_id": 1, "y_band": 1001, "x_min": 0, "x_max": 1300},
        {"platform_id": 2, "y_band": 1004, "x_min": 0, "x_max": 1300},
    ], "edges": [
        {"from": 1, "to": 2, "type": "ladder", "x": 100},
        {"from": 1, "to": 2, "type": "ladder", "x": 1100},
    ]})
    ladder100 = next(e for e in topo.edges if abs(e.walk_x - 100.0) < 1e-9)
    check("edge_time_cost：ladder 动作代价按秒（默认 1.5s）",
          abs(topo.edge_time_cost(ladder100) - 1.5) < 1e-9,
          topo.edge_time_cost(ladder100))

    old = cfg.NAV_POSITION_AWARE_ENABLED
    cfg.NAV_POSITION_AWARE_ENABLED = True
    try:
        near = topo.plan(1, 2, start_x=1000.0)
        check("位置感知：玩家在 x=1000 选更近的 x=1100 梯子（少走 800px）",
              len(near) == 1 and abs(near[0]["x"] - 1100.0) < 1e-9, near)
        far = topo.plan(1, 2, start_x=50.0)
        check("位置感知：玩家在 x=50 选更近的 x=100 梯子",
              len(far) == 1 and abs(far[0]["x"] - 100.0) < 1e-9, far)
    finally:
        cfg.NAV_POSITION_AWARE_ENABLED = old

    # 默认关闭时仍走平台级 Dijkstra（选边顺序稳定，不按走位距离）
    check("开关关闭时回到旧行为（不因 start_x 改变选边）",
          topo.plan(1, 2, start_x=1000.0) == topo.plan(1, 2, start_x=50.0))

    # 失败惩罚折算进秒：惩罚 1 级 → +NAV_EDGE_PENALTY_SECONDS（默认 1.0）
    topo.penalize_step(topo.plan(1, 2)[0])
    old_pen = cfg.NAV_EDGE_PENALTY_ENABLED
    cfg.NAV_EDGE_PENALTY_ENABLED = True
    try:
        penalized = topo.edge_time_cost(ladder100)
        check("惩罚 1 级折算 1 秒（1.5 + 1.0）",
              abs(penalized - 2.5) < 1e-9, penalized)
    finally:
        cfg.NAV_EDGE_PENALTY_ENABLED = old_pen


def test_penalty_ladder():
    print("\n【5】失败惩罚阶梯 2^n-1 / 实例 key / 清空")
    topo = parse_topology({"platforms": _platforms(), "edges": [
        {"from": 1, "to": 2, "type": "ladder", "x": 300},
        {"from": 1, "to": 2, "type": "ladder", "x": 800},
    ]})
    step = {"action": "ladder", "from": 1, "to": 2, "x": 300.0}
    ladder = []
    for _ in range(5):
        ladder.append(topo.penalize_step(step))
    check("阶梯 1/3/7 后封顶 7", ladder == [1, 3, 7, 7, 7], ladder)
    check("惩罚表 key 含 round(walk_x)",
          ("ladder", 1, 2, 300) in topo.edge_penalties
          and len(topo.edge_penalties) == 1, topo.edge_penalties)

    other = {"action": "ladder", "from": 1, "to": 2, "x": 800.0}
    check("同一 (action,from,to) 的另一条边不受影响",
          ("ladder", 1, 2, 800) not in topo.edge_penalties)
    check("同动作同起止的两条边不去重",
          len([e for e in topo.edges if e.action == "ladder"]) == 2,
          len(topo.edges))
    topo.penalize_step(other)
    check("另一条边可独立累计惩罚",
          len(topo.edge_penalties) == 2 and
          topo.edge_penalties[("ladder", 1, 2, 800)] == 1,
          topo.edge_penalties)
    check("清空返回条数且表为空",
          topo.clear_edge_penalties() == 2 and topo.edge_penalties == {},
          topo.edge_penalties)

    old = cfg.NAV_EDGE_PENALTY_CAP
    cfg.NAV_EDGE_PENALTY_CAP = 3
    try:
        seq = [topo.penalize_step(step) for _ in range(4)]
        check("自定上限 3：1/3/3/3", seq == [1, 3, 3, 3], seq)
    finally:
        cfg.NAV_EDGE_PENALTY_CAP = old

    topo.clear_edge_penalties()
    # 成功回执：惩罚减 1（最低 0），减到 0 后 key 从表里移除
    topo.edge_penalties[("ladder", 1, 2, 300)] = 3
    seq = [topo.relieve_step(step) for _ in range(4)]
    check("成功回执 3→2→1→0→0（最低 0）", seq == [2, 1, 0, 0], seq)
    check("减到 0 后惩罚 key 被移除",
          ("ladder", 1, 2, 300) not in topo.edge_penalties,
          topo.edge_penalties)
    check("无惩罚时成功回执仍是 0", topo.relieve_step(step) == 0)
    bad = topo.relieve_step({"action": "ladder", "to": 2, "x": 300})
    check("成功回执字段不全只记错不抛异常", bad == 0, bad)

    topo.clear_edge_penalties()
    try:
        bad = topo.penalize_step({"action": "ladder", "to": 2, "x": 300})
        check("字段不全的 step 只记错不抛异常",
              bad == 0 and topo.state_errors, topo.state_errors)
    except Exception as e:                                       # noqa: BLE001
        check("字段不全的 step 只记错不抛异常", False, e)


def test_disabled_edges():
    print("\n【6】禁用边：按 (action,from,to) 拉黑并跳过规划")
    topo = parse_topology({"platforms": _platforms(), "edges": [
        {"from": 1, "to": 2, "type": "ladder", "x": 300},
        {"from": 1, "to": 2, "type": "ladder", "x": 800},
        {"from": 2, "to": 1, "type": "drop", "x_min": 300, "x_max": 420},
    ]})
    ok, _msg = topo.disable_edge("ladder", 1, 2, persist=False)
    check("禁用成功（仅内存）", ok and topo.disabled_edges == {("ladder", 1, 2)},
          topo.disabled_edges)
    check("按 (action,from,to) 一次拉黑同动作的所有实例",
          topo.plan(1, 2) == [], topo.plan(1, 2))
    check("反向边不受影响", len(topo.plan(2, 1)) == 1, topo.plan(2, 1))
    topo.enable_edge("ladder", 1, 2, persist=False)
    check("解除后恢复规划", len(topo.plan(1, 2)) == 1, topo.plan(1, 2))

    topo.disable_edge("rope", 1, 2, persist=False)
    check("禁用一条不存在的边不会影响可执行通路",
          len(topo.plan(1, 2)) == 1, topo.plan(1, 2))

    # 总开关关闭：内存已拉黑，但必须返回 ok=False + “未持久化”，
    # 不能让调用方以为重启后仍然生效。
    old_enabled = cfg.NAV_STATE_ENABLED
    cfg.NAV_STATE_ENABLED = False
    try:
        ok, msg = topo.disable_edge("ladder", 1, 2)
        check("总开关关闭时 disable_edge 明确返回未持久化",
              ok is False and "未持久化" in msg, (ok, msg))
        ok2, msg2 = topo.enable_edge("ladder", 1, 2)
        check("总开关关闭时 enable_edge 明确返回未持久化",
              ok2 is False and "未持久化" in msg2, (ok2, msg2))
    finally:
        cfg.NAV_STATE_ENABLED = old_enabled


def test_sidecar(directory):
    """sidecar 默认关闭：自检里显式开启后再验读写/热重载。"""
    old_enabled = cfg.NAV_STATE_ENABLED
    cfg.NAV_STATE_ENABLED = True
    try:
        _test_sidecar(directory)
    finally:
        cfg.NAV_STATE_ENABLED = old_enabled


def _test_sidecar(directory):
    print("\n【7】sidecar：同目录 nav_state.json / 原子写 / 容错 / 热重载")
    data = {"platforms": _platforms(), "edges": [
        {"from": 1, "to": 2, "type": "ladder", "x": 640},
        {"from": 2, "to": 1, "type": "drop", "x_min": 300, "x_max": 420},
    ]}
    map_path = _write_map(directory, "demo", data)
    other_path = _write_map(directory, "other", data)
    sidecar = nav_state_path(map_path)
    check("sidecar 默认在拓扑 JSON 同目录且名为 nav_state.json",
          os.path.dirname(sidecar) == os.path.dirname(map_path)
          and os.path.basename(sidecar) == DEFAULT_NAV_STATE_FILENAME,
          sidecar)
    check("文件名带路径时被拍平成同目录",
          nav_state_path(map_path, "/tmp/evil.json") == os.path.join(
              os.path.dirname(map_path), "evil.json"),
          nav_state_path(map_path, "/tmp/evil.json"))

    before = open(map_path, "rb").read()
    topo = load_topology(path=map_path)
    ok, _msg = topo.disable_edge("ladder", 1, 2)
    check("禁用边写入 sidecar", ok and os.path.exists(sidecar), sidecar)
    check("原子写不残留 .tmp", not os.path.exists(sidecar + ".tmp"))
    check("地图 JSON 未被改写", open(map_path, "rb").read() == before)
    with open(sidecar, "r", encoding="utf-8") as fh:
        payload = json.load(fh)
    check("按地图名分组存 disabled_edges",
          payload.get("maps", {}).get("demo", {})
          .get("disabled_edges") == [{"action": "ladder", "from": 1, "to": 2}],
          payload)
    check("文件中没有其它地图的条目", "other" not in payload.get("maps", {}),
          payload.get("maps"))

    again = load_topology(path=map_path)
    check("重载后禁用边生效（plan 返回不可达）",
          again.disabled_edges == {("ladder", 1, 2)}
          and again.plan(1, 2) == [], (again.disabled_edges, again.plan(1, 2)))
    other = load_topology(path=other_path)
    check("同目录另一张图不受污染", other.disabled_edges == set()
          and len(other.plan(1, 2)) == 1, other.disabled_edges)

    # 热重载：把 wheel 外的人工修改在下次 plan() 时读进来
    old = cfg.NAV_STATE_RELOAD_SEC
    cfg.NAV_STATE_RELOAD_SEC = 0.0
    try:
        NavStateFile(map_path).write(set())
        check("热重载间隔 0：外部清空后 plan 立即恢复",
              len(again.plan(1, 2)) == 1, again.plan(1, 2))
        NavStateFile(map_path).write({("ladder", 1, 2)})
        check("热重载恢复禁用：plan 再次不可达",
              again.plan(1, 2) == [], again.plan(1, 2))
    finally:
        cfg.NAV_STATE_RELOAD_SEC = old

    # 半截文件：不抛、不判死图、禁用边降级为空
    with open(sidecar, "w", encoding="utf-8") as fh:
        fh.write('{"version": 1, "maps": {"demo": {"disabled_edges": [')
    broken = load_topology(path=map_path)
    check("半截 JSON 容错：拓扑仍可用且禁用边为空",
          broken.active and broken.disabled_edges == set(),
          (broken.active, broken.disabled_edges))
    check("半截 JSON 记进 state_errors",
          any("nav_state.json" in e for e in broken.state_errors),
          broken.state_errors)

    os.remove(sidecar)
    missing = load_topology(path=map_path)
    check("sidecar 缺失时静默降级为空表",
          missing.active and missing.disabled_edges == set()
          and not missing.state_errors, missing.state_errors)

    old_enabled = cfg.NAV_STATE_ENABLED
    NavStateFile(map_path).write({("ladder", 1, 2)})
    cfg.NAV_STATE_ENABLED = False
    try:
        off = load_topology(path=map_path)
        check("NAV_STATE_ENABLED=False 时不读 sidecar",
              off.disabled_edges == set() and len(off.plan(1, 2)) == 1,
              off.disabled_edges)
        with open(sidecar, "r", encoding="utf-8") as fh:
            frozen = fh.read()
        off.disable_edge("ladder", 1, 2)
        check("NAV_STATE_ENABLED=False 时不写 sidecar",
              open(sidecar, "r", encoding="utf-8").read() == frozen)
    finally:
        cfg.NAV_STATE_ENABLED = old_enabled

    manager = TopologyManager(directory=directory)
    check("TopologyManager 扫描不把 nav_state.json 当地图",
          manager.names == ["demo", "other"], manager.names)
    check("TopologyManager.nav_state_path 与 map_topology 一致",
          manager.nav_state_path("demo") == sidecar,
          manager.nav_state_path("demo"))
    loaded = manager.load("demo")
    check("TopologyManager.load 自动挂 sidecar",
          loaded is not None and loaded.disabled_edges == {("ladder", 1, 2)},
          loaded and loaded.disabled_edges)


def test_legacy_compat():
    print("\n【8】向后兼容：旧构造方式与空拓扑")
    edge = TopoEdge(1, 2, "ladder", 640.0)
    check("位置参数构造仍可用且默认 executable",
          edge.executable is True and edge.as_step()["from"] == 1)
    empty = MapTopology()
    check("空拓扑 plan 返回空且不抛", empty.plan(1, 2) == [])
    check("空拓扑 as_dict 结构完整",
          empty.as_dict() == {"platforms": [], "edges": []}, empty.as_dict())


def test_choose_goal_reachable():
    print("\n【9】choose_goal：按 score 依次试候选，取第一个 plan() 非空的")
    # 1(1000) 最近的 2(1001) 只有 rope（不可执行），3(1003) 有可执行 ladder
    topo = parse_topology({"platforms": [
        {"platform_id": 1, "y_band": 1000, "x_min": 0, "x_max": 1300},
        {"platform_id": 2, "y_band": 1001, "x_min": 0, "x_max": 1300},
        {"platform_id": 3, "y_band": 1003, "x_min": 0, "x_max": 1300},
    ], "edges": [
        {"from": 1, "to": 2, "type": "rope", "x": 300},
        {"from": 1, "to": 3, "type": "ladder", "x": 400},
    ]})
    check("不传 planner 时保持旧行为（取 score 最小）",
          topo.choose_goal(1).platform_id == 2,
          topo.choose_goal(1).platform_id)
    check("最近的 2 实际不可达",
          topo.plan(1, 2) == [], topo.plan(1, 2))
    goal = topo.choose_goal(
        1, planner=lambda n: bool(topo.plan(1, n.platform_id)))
    check("传 planner 后跳到第一个可达候选 3",
          goal is not None and goal.platform_id == 3,
          None if goal is None else goal.platform_id)

    # FSM 的 _plan_path 必须用同一口径：最近平台不可达也能规划出绕行目标
    fsm, _ctrl, _clock = _make_fsm(topo)
    fsm.layer_band = 1000
    ok = fsm._plan_path(0.0, _player(500))
    check("FSM._plan_path 选到可达目标并落路径",
          ok and fsm._path_goal == 3 and len(fsm._path) == 1,
          (ok, fsm._path_goal, fsm._path))


def test_failopen_when_all_edges_disabled():
    print("\n【10】全部出边被禁用：fail-open 回退巡逻且只告警一次")
    topo = _switch_topology()
    topo.disable_edge("ladder", 1, 2, persist=False)
    fsm, _ctrl, _clock = _make_fsm(topo)
    fsm.layer_band = 0
    check("禁用后 plan 为空", topo.plan(1, 2) == [], topo.plan(1, 2))
    check("_plan_path 返回 False（不静默硬闯）",
          fsm._plan_path(0.0, _player(500)) is False)
    check("fail-open 告警只记一次",
          len(fsm._failopen_warned) == 1, fsm._failopen_warned)
    fsm._plan_path(0.2, _player(500))
    check("再次规划不重复告警",
          len(fsm._failopen_warned) == 1, fsm._failopen_warned)
    text = fsm._switch_step(0.4, _player(500), [], 1366)
    check("回退巡逻（待机/巡逻），不返回换台动作",
          ("待机" in text or "巡逻" in text) and "换台" not in text, text)


def test_step_receipts():
    print("\n【11】步骤回执：失败加价 / 成功减 1（最低 0）/ 换图清空")
    old = cfg.NAV_STEP_EXECUTOR_ENABLED
    cfg.NAV_STEP_EXECUTOR_ENABLED = True
    try:
        # 失败：单段路径超时 → 惩罚 1
        topo = _switch_topology()
        fsm, _ctrl, clock = _make_fsm(topo)
        step = _arm_switch(fsm, topo)
        fsm._on_step_timeout(clock(), _player(500, 400))
        check("单段超时回执给该边加惩罚 1",
              topo.edge_penalties.get(step["key"]) == 1, topo.edge_penalties)
        check("回执内容可读（失败原因）",
              fsm.last_receipt and fsm.last_receipt["ok"] is False
              and fsm.last_receipt["reason"] == "step_timeout", fsm.last_receipt)

        # 失败：整段换台超时 → 当前段加惩罚
        topo2 = _switch_topology()
        fsm2, _c2, clock2 = _make_fsm(topo2)
        step2 = _arm_switch(fsm2, topo2)
        fsm2._switch_until = 5.0
        check("整段超时按当前段记失败",
              fsm2._switch_active(6.0, _player(500, 400)) is False
              and topo2.edge_penalties.get(step2["key"]) == 1,
              topo2.edge_penalties)

        # 成功：换层判据命中 → 惩罚减 1；再成功一次减到 0 并移除 key
        topo3 = _switch_topology()
        fsm3, _c3, clock3 = _make_fsm(topo3)
        step3 = _arm_switch(fsm3, topo3)
        topo3.penalize_step(step3)
        topo3.penalize_step(step3)          # 1 → 3
        check("准备条件：惩罚为 3",
              topo3.edge_penalties[step3["key"]] == 3, topo3.edge_penalties)
        fsm3._switch_active(clock3() + 0.1, _player(500, 600))
        check("到达回执把惩罚减 1（3→2）",
              topo3.edge_penalties[step3["key"]] == 2, topo3.edge_penalties)
        check("成功回执 ok=True",
              fsm3.last_receipt and fsm3.last_receipt["ok"] is True,
              fsm3.last_receipt)

        topo4 = _switch_topology()
        fsm4, _c4, clock4 = _make_fsm(topo4)
        step4 = _arm_switch(fsm4, topo4)
        topo4.edge_penalties[step4["key"]] = 1
        fsm4._switch_active(clock4() + 0.1, _player(500, 600))
        check("1→0 后 key 被移除（最低 0，不出现负数）",
              step4["key"] not in topo4.edge_penalties
              and topo4.relieve_step(step4) == 0, topo4.edge_penalties)

        # 换图/换线：clear_edge_penalties 必须清空，避免旧图经验污染新图
        topo5 = _switch_topology()
        fsm5, _c5, _clock5 = _make_fsm(topo5)
        step5 = _arm_switch(fsm5, topo5)
        topo5.penalize_step(step5)
        fsm5.reset_after_map_change(0.0, topology=topo5)
        check("换图后失败惩罚被清空", topo5.edge_penalties == {},
              topo5.edge_penalties)
    finally:
        cfg.NAV_STEP_EXECUTOR_ENABLED = old

    # 开关关闭：旧路径不产生回执，也不写惩罚表
    cfg.NAV_STEP_EXECUTOR_ENABLED = False
    try:
        topo = _switch_topology()
        fsm, _ctrl, clock = _make_fsm(topo)
        step = _arm_switch(fsm, topo)
        fsm._on_step_timeout(clock(), _player(500, 400))
        check("执行器开关关闭时不写惩罚表",
              topo.edge_penalties == {} and fsm.last_receipt is None,
              (topo.edge_penalties, fsm.last_receipt))
    finally:
        cfg.NAV_STEP_EXECUTOR_ENABLED = old


def test_executor_ab_equivalence():
    print("\n【12】A/B 等价：NAV_STEP_EXECUTOR_ENABLED 关/开逐帧一致")
    old_a = _switch_transcript(False)
    old_b = _switch_transcript(True)
    check("动作文本逐帧一致（含换层到达帧）",
          old_a[0] == old_b[0], (old_a[0], old_b[0]))
    check("方向键序列逐帧一致", old_a[1] == old_b[1], (old_a[1], old_b[1]))
    check("按键事件序列一致（方向/抓梯/跳跃顺序）",
          old_a[2] == old_b[2], (old_a[2], old_b[2]))

    # 换层判据确实命中了（否则上面的等价是空跑）
    check("脚本里确实包含换层到达帧", "到达" in old_a[0], old_a[0])


def test_corridor_switch():
    print("\n【13】走廊开关：关闭时零差异，打开才纠正/恢复")
    old_e = cfg.NAV_STEP_EXECUTOR_ENABLED
    old_c = cfg.NAV_CORRIDOR_ENABLED
    cfg.NAV_STEP_EXECUTOR_ENABLED = True
    step = {"action": "ladder", "x": 900.0, "x_min": 0.0, "x_max": 0.0,
            "to": 2, "from": 1, "key": ("ladder", 1, 2, 900)}
    try:
        cfg.NAV_CORRIDOR_ENABLED = False
        fsm, ctrl, clock = _make_fsm(_switch_topology())
        first = fsm._execute_step(0.0, _player(100), step)
        clock.set(2.0)
        second = fsm._execute_step(2.0, _player(100), step)
        check("关闭时动作文本无走廊后缀",
              "走廊" not in first and "走廊" not in second, (first, second))
        check("关闭时不额外跳跃", ("jump", None) not in ctrl.events, ctrl.events)

        cfg.NAV_CORRIDOR_ENABLED = True
        fsm2, ctrl2, clock2 = _make_fsm(_switch_topology())
        fsm2._execute_step(0.0, _player(100), step)
        clock2.set(2.0)
        text = fsm2._execute_step(2.0, _player(100), step)
        check("打开后长时间无位移触发走廊恢复",
              "走廊恢复" in text and ("jump", None) in ctrl2.events,
              (text, ctrl2.events))
        check("恢复计数落在执行器快照里",
              fsm2._step_executor.snapshot()["recoveries"] >= 1,
              fsm2._step_executor.snapshot())
    finally:
        cfg.NAV_STEP_EXECUTOR_ENABLED = old_e
        cfg.NAV_CORRIDOR_ENABLED = old_c


def test_pose_band_equivalence():
    print("\n【14】POSE_* 全关时 band() 与 LayerResolver 逐字段等价")
    old = {name: getattr(cfg, name) for name in (
        "POSE_ESTIMATOR_ENABLED", "POSE_SNAP_ENABLED",
        "POSE_IMPULSE_ENABLED", "POSE_VISION_ENABLED")}
    for name in old:
        setattr(cfg, name, False)
    try:
        clock = FakeClock(0.0)
        pose = PoseEstimator(clock=clock)
        resolver = LayerResolver()
        fsm = CombatFSM(FakeController(clock), clock=clock,
                        pose=pose, resolver=resolver)
        feet_list = (None, 0.0, 25.0, 89.9, 90.0, 180.5, 400.0)
        pairs = [(fsm.band(feet), resolver.band(feet)) for feet in feet_list]
        check("默认关：每个 feet_y 的 (band, source) 都与 LayerResolver 相同",
              all(left == right for left, right in pairs), pairs)
        check("关闭时估计器保持未启用", pose.enabled is False, pose.enabled)

        for name in old:
            setattr(cfg, name, True)
        fsm.band(90.0)          # 触发一次开关同步
        check("打开后 4 个开关同步到估计器",
              pose.enabled is True and pose.snap is True
              and pose.vision is True and pose.impulse_gain == 1.0,
              (pose.enabled, pose.snap, pose.vision, pose.impulse_gain))
        check("无观测时估计器 band 仍回退屏幕带号",
              pose.band(90.0) == resolver.band(90.0),
              (pose.band(90.0), resolver.band(90.0)))
    finally:
        for name, value in old.items():
            setattr(cfg, name, value)


# ── 第二步：控制台只读快照 / 命令入口 / 航点 ─────────────────────────
def _snapshot_keys():
    return {"state", "map", "path", "route", "edge_state", "pose"}


def _write_nav_state(directory, payload):
    """直接手写 sidecar（模拟上一轮运行留下的导航状态）。"""
    path = os.path.join(str(directory), DEFAULT_NAV_STATE_FILENAME)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False)
    return path


def _read_json(path):
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


def _two_step_topology():
    """1(层0) → 2(层1) → 3(层2)，用于验证快照 path.index 逐段前进。"""
    return parse_topology({"platforms": [
        {"platform_id": 1, "y_band": 0, "x_min": 0, "x_max": 1300},
        {"platform_id": 2, "y_band": 1, "x_min": 0, "x_max": 1300},
        {"platform_id": 3, "y_band": 2, "x_min": 0, "x_max": 1300},
    ], "edges": [
        {"from": 1, "to": 2, "type": "ladder", "x": 500},
        {"from": 2, "to": 3, "type": "ladder", "x": 500},
    ]}, "two")


def test_console_snapshot(directory):
    print("\n【15】snapshot_state：契约形状 / standby→running / pose / path.index")
    fsm, _ctrl, _clock = _make_fsm()
    snap = fsm.snapshot_state()
    check("顶层键与契约逐字一致", set(snap) == _snapshot_keys(), sorted(snap))
    check("没跑过主循环 → standby", snap["state"] == "standby", snap["state"])
    check("map 为 {id:None,name:None}",
          snap["map"] == {"id": None, "name": None}, snap["map"])
    check("path 空表形状",
          snap["path"] == {"goal": None, "steps": [], "index": 0}, snap["path"])
    check("route 关闭/空表/index 0",
          snap["route"] == {"enabled": False, "waypoints": [], "index": 0},
          snap["route"])
    check("edge_state 两个空列表",
          snap["edge_state"] == {"penalties": [], "disabled": []},
          snap["edge_state"])
    check("无玩家时 pose 为 None", snap["pose"] is None)
    check("快照可 JSON 序列化", json.dumps(snap, ensure_ascii=False) is not None)

    fsm.update(_player(600), [], now=0.0, frame_width=1366)
    snap = fsm.snapshot_state()
    check("跑过一帧且有玩家 → running", snap["state"] == "running",
          snap["state"])
    check("pose 四字段齐全",
          set(snap["pose"]) == {"x", "y", "band", "source"},
          sorted(snap["pose"]))
    check("pose 数值来自本帧玩家",
          abs(snap["pose"]["x"] - 600.0) < 1e-9
          and abs(snap["pose"]["y"] - 400.0) < 1e-9, snap["pose"])
    fsm.update(None, [], now=0.2, frame_width=1366)
    snap = fsm.snapshot_state()
    check("看不到玩家 → standby 且 pose 归 None",
          snap["state"] == "standby" and snap["pose"] is None,
          (snap["state"], snap["pose"]))

    # 地图标识：id 取拓扑文件名（索引键），name 取 JSON 里的 map_name
    path = _write_map(directory, "alpha", {
        "map_name": "甲图", "platforms": _platforms(),
        "edges": [{"from": 1, "to": 2, "type": "ladder", "x": 640}],
    })
    fsm.topology = load_topology(path=path)
    snap = fsm.snapshot_state()
    check("map.id = 拓扑文件名 stem", snap["map"]["id"] == "alpha", snap["map"])
    check("map.name = JSON map_name", snap["map"]["name"] == "甲图", snap["map"])

    # path：两段路径走完第一段后 index=1、剩余 1 段
    topo = _two_step_topology()
    fsm2, ctrl2, _clock2 = _make_fsm(topo)
    fsm2._switch_until = 10.0
    fsm2._switch_from_layer = 0
    fsm2._switch_from_feet_y = 400.0
    fsm2.layer_band = 0
    fsm2.layer_source = "screen"
    fsm2._path = topo.plan(1, 3)
    fsm2._path_goal = 3
    snap = fsm2.snapshot_state()
    check("path 记录目标与剩余段数",
          snap["path"]["goal"] == 3 and len(snap["path"]["steps"]) == 2,
          snap["path"])
    check("step.key 转成 list（控制台可直接序列化）",
          isinstance(snap["path"]["steps"][0]["key"], list),
          snap["path"]["steps"])
    fsm2.layer_band = 1
    ctrl2.events.clear()
    fsm2._switch_active(0.5, _player(500, 600))
    snap = fsm2.snapshot_state()
    check("走完一段后 index=1 且只剩 1 段",
          snap["path"]["index"] == 1 and len(snap["path"]["steps"]) == 1,
          snap["path"])


def test_console_pause_resume(directory):
    print("\n【16】pause / resume：复用 suspend、命令幂等、暂停期不脱困、estop 只读")
    fsm, ctrl, clock = _make_fsm(_switch_topology())
    fsm.update(_player(600), [], now=0.0, frame_width=1366)
    result = fsm.apply_command("pause", {})
    check("pause 返回 {ok:True,error:None}",
          result == {"ok": True, "error": None}, result)
    check("快照立刻变 paused", fsm.snapshot_state()["state"] == "paused")
    check("内部状态与快照一致（suspend 的 paused）", fsm.state == "paused",
          fsm.state)
    check("重复 pause 幂等",
          fsm.apply_command("pause", {})["ok"] is True
          and fsm.snapshot_state()["state"] == "paused")

    ctrl.events.clear()
    texts = []
    for index in range(12):
        now = 1.0 + index * 0.5
        clock.set(now)
        texts.append(fsm.update(_player(600), [], now=now, frame_width=1366,
                                minimap_point=(20, 20), minimap_valid=True))
    check("暂停期间只发抬键事件（无方向/抓梯/跳跃）",
          all(event[0] == "dir" and event[1] is None for event in ctrl.events),
          ctrl.events)
    check("暂停期间不被看门狗改成脱困/安全暂停",
          fsm.state == "paused"
          and fsm.snapshot_state()["state"] == "paused", fsm.state)
    check("动作文本写明暂停中", all("暂停" in text for text in texts), texts[-1])

    result = fsm.apply_command("resume", {})
    check("resume 返回 {ok:True,error:None}",
          result == {"ok": True, "error": None}, result)
    check("恢复后快照回到 running",
          fsm.snapshot_state()["state"] == "running",
          fsm.snapshot_state()["state"])
    check("恢复后内部状态回 idle（不是 override）", fsm.state == "idle",
          fsm.state)
    clock.set(10.0)
    text = fsm.update(_player(600), [], now=10.0, frame_width=1366)
    check("恢复后能正常决策（不再抬键暂停）", "暂停" not in text, text)
    check("重复 resume 幂等", fsm.apply_command("resume", {})["ok"] is True)

    # estop：只读，来自注入的停机状态源，且优先级最高
    fsm.bind_estop_source(lambda: {"stopped": True})
    check("停机源生效 → estop", fsm.snapshot_state()["state"] == "estop",
          fsm.snapshot_state()["state"])
    fsm.apply_command("pause", {})
    check("estop 优先于 paused", fsm.snapshot_state()["state"] == "estop")
    fsm.bind_estop_source(lambda: False)
    check("停机解除后回到 paused", fsm.snapshot_state()["state"] == "paused",
          fsm.snapshot_state()["state"])
    fsm.apply_command("resume", {})
    check("停机源不可读时按未停机处理",
          fsm.bind_estop_source(None) is fsm
          and fsm.snapshot_state()["state"] == "running",
          fsm.snapshot_state()["state"])
    check("stop 不在命令接口里（必须走 security 停机链路）",
          fsm.apply_command("stop", {})["ok"] is False
          and "未知命令" in fsm.apply_command("stop", {})["error"],
          fsm.apply_command("stop", {}))


def test_console_switch_map(directory):
    print("\n【17】switch_map：复用切图入口，清惩罚/航点进度/pose/band")
    old_enabled = cfg.NAV_STATE_ENABLED
    cfg.NAV_STATE_ENABLED = True
    try:
        _write_map(directory, "alpha_map", {
            "map_name": "甲图", "platforms": _platforms(),
            "edges": [{"from": 1, "to": 2, "type": "ladder", "x": 640}],
        })
        _write_map(directory, "beta_map", {
            "map_name": "乙图", "platforms": _platforms(),
            "edges": [{"from": 1, "to": 2, "type": "ladder", "x": 700}],
        })
        _write_nav_state(directory, {"version": 1, "maps": {
            "beta_map": {"route": {"enabled": True,
                                   "waypoints": [[300, None], [900, 1004]]}},
        }})
        manager = TopologyManager(directory=directory)
        fsm, _ctrl, _clock = _make_fsm()
        fsm.topology_manager = manager
        alpha = manager.load("alpha_map")
        check("准备：拓扑管理器索引到两张图",
              {"alpha_map", "beta_map"}.issubset(set(manager.names)),
              manager.names)
        check("准备：能载入起始图", alpha is not None and manager.current == "alpha_map",
              manager.current)
        fsm.topology = alpha
        alpha.penalize_step({"action": "ladder", "from": 1, "to": 2, "x": 640})
        fsm.route = {"enabled": True, "waypoints": [[100.0, None]], "index": 1}
        fsm.layer_band = 1004
        fsm.layer_source = "minimap"
        fsm._pose = {"x": 1.0, "y": 2.0, "band": 1004, "source": "minimap"}
        fsm._path = alpha.plan(1, 2)
        fsm._path_goal = 2
        fsm._path_done = 1

        result = fsm.apply_command("switch_map", {"name": "beta_map"})
        check("switch_map 成功返回 ok", result == {"ok": True, "error": None},
              result)
        check("管理器当前图切到新图", manager.current == "beta_map",
              manager.current)
        check("FSM 拓扑换成新图",
              str(fsm.topology.source).endswith("beta_map.json"),
              fsm.topology.source)
        check("旧拓扑惩罚被清空", alpha.edge_penalties == {},
              alpha.edge_penalties)
        check("新拓扑惩罚为空", fsm.topology.edge_penalties == {},
              fsm.topology.edge_penalties)
        snap = fsm.snapshot_state()
        check("快照 map 指向新图",
              snap["map"] == {"id": "beta_map", "name": "乙图"}, snap["map"])
        check("路径清空且 index 归零",
              snap["path"] == {"goal": None, "steps": [], "index": 0},
              snap["path"])
        check("route 从新图 sidecar 重读且 index=0",
              snap["route"]["enabled"] is True and snap["route"]["index"] == 0
              and snap["route"]["waypoints"] == [[300.0, None], [900.0, 1004]],
              snap["route"])
        check("pose/band 被复位",
              snap["pose"] is None and fsm.layer_band is None
              and fsm.layer_source == "screen",
              (snap["pose"], fsm.layer_band, fsm.layer_source))

        bad = fsm.apply_command("switch_map", {"name": "not_exists"})
        check("未知地图 → ok=False 且说明原因",
              bad["ok"] is False and bad["error"], bad)
        missing = fsm.apply_command("switch_map", {})
        check("缺 name → ok=False",
              missing["ok"] is False and "name" in missing["error"], missing)
    finally:
        cfg.NAV_STATE_ENABLED = old_enabled


def test_spawn_predictions_goal():
    print("\n【18.5】阶段 B 接线：刷新点预测参与 choose_goal 换台目标排序")
    topo = parse_topology({
        "platforms": [
            {"platform_id": 1, "y_band": 0, "x_min": 0, "x_max": 1300},
            {"platform_id": 2, "y_band": 1, "x_min": 0, "x_max": 600},
            {"platform_id": 3, "y_band": 1, "x_min": 700, "x_max": 1300},
        ],
        "edges": [
            {"from": 1, "to": 2, "type": "ladder", "x": 300},
            {"from": 1, "to": 3, "type": "ladder", "x": 1000},
        ],
    })
    check("不传 score_fn 仍按 (层差, id) 选 2",
          topo.choose_goal(1).platform_id == 2,
          topo.choose_goal(1).platform_id)
    predictions = {2: 0.0, 3: 3.0}

    def score_fn(node):
        predicted = float(predictions.get(node.platform_id, 0.0))
        return (0 if predicted > 0.05 else 1, -predicted)

    goal = topo.choose_goal(1, score_fn=score_fn)
    check("score_fn：预测有怪的 3 优先于 2",
          goal is not None and goal.platform_id == 3,
          None if goal is None else goal.platform_id)

    fsm, ctrl, clock = _make_fsm(topo)
    fsm.layer_band = 0
    fsm.layer_source = "screen"
    fsm.spawn_predictions = {2: 0.0, 3: 3.0}
    ok = fsm._plan_path(0.0, _player(100))
    check("FSM._plan_path 吃 spawn_predictions 选 3",
          ok and fsm._path_goal == 3,
          (ok, fsm._path_goal))
    fsm.spawn_predictions = {}
    ok_empty = fsm._plan_path(0.0, _player(100))
    check("预测为空时行为回到原排序（选 2）",
          ok_empty and fsm._path_goal == 2,
          (ok_empty, fsm._path_goal))
    fsm.spawn_predictions = {3: 3.0}
    fsm.reset_after_map_change(1.0, topo)
    check("换图复位会清空 spawn_predictions",
          fsm.spawn_predictions == {}, fsm.spawn_predictions)

    # 优先级细则：有怪(>0.05) > 层差 > 预测怪数
    topo2 = parse_topology({
        "platforms": [
            {"platform_id": 1, "y_band": 0, "x_min": 0, "x_max": 1300},
            {"platform_id": 2, "y_band": 1, "x_min": 0, "x_max": 600},
            {"platform_id": 3, "y_band": 1, "x_min": 700, "x_max": 1300},
            {"platform_id": 4, "y_band": 2, "x_min": 0, "x_max": 600},
        ],
        "edges": [
            {"from": 1, "to": 2, "type": "ladder", "x": 300},
            {"from": 1, "to": 3, "type": "ladder", "x": 1000},
            {"from": 1, "to": 4, "type": "ladder", "x": 100},
        ],
    })
    fsm2, _ctrl2, _clock2 = _make_fsm(topo2)
    fsm2.layer_band = 0
    fsm2.layer_source = "screen"

    fsm2.spawn_predictions = {2: 0.01, 3: 2.0, 4: 5.0}
    ok = fsm2._plan_path(0.0, _player(100))
    check("同为有怪候选时层差近优先（3 胜过预测更多的 4）",
          ok and fsm2._path_goal == 3, (ok, fsm2._path_goal))

    fsm2.spawn_predictions = {2: 0.0, 3: 0.0, 4: 0.2}
    ok = fsm2._plan_path(0.0, _player(100))
    check("有怪候选优先于无怪候选（4 胜过更近的 2）",
          ok and fsm2._path_goal == 4, (ok, fsm2._path_goal))

    fsm2.spawn_predictions = {2: 0.0, 3: 0.0, 4: 0.049}
    ok = fsm2._plan_path(0.0, _player(100))
    check("0.05 阈值边界：0.049 不算有怪，仍按层差选更近的 2",
          ok and fsm2._path_goal == 2, (ok, fsm2._path_goal))

    fsm2.spawn_predictions = {2: 1.0, 3: 2.0, 4: 0.0}
    ok = fsm2._plan_path(0.0, _player(100))
    check("同层差下预测怪数多着优先（3 胜过 2）",
          ok and fsm2._path_goal == 3, (ok, fsm2._path_goal))



def test_route_patrol(directory):
    print("\n【18】route 巡逻：sidecar 读取 / 航点走位 / index 回传 / 换层复用换台")
    old_enabled = cfg.NAV_STATE_ENABLED
    # 航点不依赖“禁用边持久化”总开关：总开关关着也要能读写 route
    cfg.NAV_STATE_ENABLED = False
    try:
        map_path = _write_map(directory, "route_map", {
            "map_name": "巡逻图", "platforms": [
                {"platform_id": 1, "y_band": 0, "x_min": 0, "x_max": 1300},
                {"platform_id": 2, "y_band": 1, "x_min": 0, "x_max": 1300},
            ], "edges": [{"from": 1, "to": 2, "type": "ladder", "x": 640}],
        })
        _write_nav_state(directory, {"version": 1, "maps": {
            "route_map": {"route": {"enabled": True,
                                    "waypoints": [[300, 0], [900, 0]]}},
        }})
        fsm, ctrl, clock = _make_fsm()
        fsm.topology = load_topology(path=map_path)
        fsm._sync_route_from_sidecar()
        check("sidecar 航点读进内存",
              fsm.route["enabled"] is True
              and fsm.route["waypoints"] == [[300.0, 0], [900.0, 0]],
              fsm.route)
        check("快照 route.index 从 0 开始",
              fsm.snapshot_state()["route"]["index"] == 0)

        fsm.update(_player(600), [], now=0.0, frame_width=1366, layer_band=0)
        clock.set(2.0)
        text = fsm.update(_player(100), [], now=2.0, frame_width=1366,
                          layer_band=0)
        check("无怪且航点开启 → 朝第一个航点走",
              "航点 1/2" in text and "x=300" in text and ctrl.held_dir == "right",
              (text, ctrl.held_dir))
        check("走航点时按住方向键", ctrl.held_dir == "right", ctrl.held_dir)

        clock.set(2.2)
        text = fsm.update(_player(300), [], now=2.2, frame_width=1366,
                          layer_band=0)
        check("到达航点 → 抬键并提示下一个",
              "到达" in text and ctrl.held_dir is None, (text, ctrl.held_dir))
        check("快照 route.index 前进到 1",
              fsm.snapshot_state()["route"]["index"] == 1,
              fsm.snapshot_state()["route"])

        clock.set(2.4)
        text = fsm.update(_player(750), [], now=2.4, frame_width=1366,
                          layer_band=0)
        check("第二个航点继续走向右",
              "航点 2/2" in text and "x=900" in text and ctrl.held_dir == "right",
              (text, ctrl.held_dir))

        clock.set(2.6)
        text = fsm.update(_player(900), [], now=2.6, frame_width=1366,
                          layer_band=0)
        check("最后一个航点到达后 index 回环到 0",
              "到达" in text and fsm.snapshot_state()["route"]["index"] == 0,
              (text, fsm.snapshot_state()["route"]))

        # 航点标在别的层：复用换台路径，而不是一直往墙上走
        fsm.route = {"enabled": True, "waypoints": [[640.0, 1]], "index": 0}
        clock.set(3.0)
        text = fsm.update(_player(600), [], now=3.0, frame_width=1366,
                          layer_band=0)
        check("跨层航点启动换台路径",
              "换台" in text and fsm.snapshot_state()["path"]["goal"] == 2,
              (text, fsm.snapshot_state()["path"]))
        # 收尾：把换台现场清掉，避免影响下面的关闭验证
        fsm._switch_until = 0.0
        fsm._reset_path()

        result = fsm.apply_command("set_route", {"enabled": False})
        check("set_route 可关闭航点并落盘", result["ok"] is True, result)
        clock.set(4.0)
        text = fsm.update(_player(100), [], now=4.0, frame_width=1366,
                          layer_band=0)
        check("关闭后不再出现航点动作", "航点" not in text, text)
    finally:
        cfg.NAV_STATE_ENABLED = old_enabled


def test_console_disabled_hot(directory):
    print("\n【19】set_disabled / clear_penalties：内存热更立即影响规划")
    old_enabled = cfg.NAV_STATE_ENABLED
    cfg.NAV_STATE_ENABLED = True
    try:
        map_path = _write_map(directory, "edge_map", {
            "map_name": "禁边图", "platforms": _platforms(),
            "edges": [
                {"from": 1, "to": 2, "type": "ladder", "x": 640},
                {"from": 1, "to": 2, "type": "jump", "x": 700},
            ],
        })
        fsm, _ctrl, _clock = _make_fsm()
        fsm.topology = load_topology(path=map_path)
        check("准备：两条边都能规划",
              len(fsm.topology.plan(1, 2)) == 1, fsm.topology.plan(1, 2))

        result = fsm.apply_command("set_disabled", {
            "action": "ladder", "from": 1, "to": 2, "disabled": True})
        check("禁用成功并已持久化",
              result == {"ok": True, "error": None}, result)
        check("下一次 plan() 立即改走 jump",
              [step["action"] for step in fsm.topology.plan(1, 2)] == ["jump"],
              fsm.topology.plan(1, 2))
        snap = fsm.snapshot_state()
        check("快照 disabled 回传 [action,from,to]",
              snap["edge_state"]["disabled"] == [["ladder", 1, 2]],
              snap["edge_state"])
        payload = _read_json(nav_state_path(map_path))
        check("禁用边写入 sidecar",
              payload["maps"]["edge_map"]["disabled_edges"]
              == [{"action": "ladder", "from": 1, "to": 2}], payload)
        check("重复禁用幂等",
              fsm.apply_command("set_disabled", {
                  "action": "ladder", "from": 1, "to": 2,
                  "disabled": True})["ok"] is True)

        result = fsm.apply_command("set_disabled", {
            "action": "ladder", "from": 1, "to": 2, "disabled": False})
        check("恢复后 ladder 重新进规划",
              result["ok"] is True
              and any(step["action"] == "ladder"
                      for step in fsm.topology.plan(1, 2)),
              fsm.topology.plan(1, 2))
        check("快照 disabled 变空",
              fsm.snapshot_state()["edge_state"]["disabled"] == [],
              fsm.snapshot_state()["edge_state"])

        fsm.topology.penalize_step(fsm.topology.plan(1, 2)[0])
        penalties = fsm.snapshot_state()["edge_state"]["penalties"]
        check("快照 penalties 形状为 {key:[a,from,to,x],count}",
              len(penalties) == 1 and len(penalties[0]["key"]) == 4
              and penalties[0]["count"] == 1, penalties)
        result = fsm.apply_command("clear_penalties", {})
        check("clear_penalties 清空惩罚表",
              result == {"ok": True, "error": None}
              and fsm.snapshot_state()["edge_state"]["penalties"] == [], result)

        bad = fsm.apply_command("set_disabled", {"action": "ladder"})
        check("缺 from/to → ok=False", bad["ok"] is False and bad["error"], bad)
        check("未知命令 → ok=False",
              fsm.apply_command("nope", {})["ok"] is False)
    finally:
        cfg.NAV_STATE_ENABLED = old_enabled

    old_enabled = cfg.NAV_STATE_ENABLED
    cfg.NAV_STATE_ENABLED = False
    try:
        inline = _switch_topology()
        fsm2, _ctrl2, _clock2 = _make_fsm(inline)
        result = fsm2.apply_command("set_disabled", {
            "action": "ladder", "from": 1, "to": 2, "disabled": True})
        check("内联拓扑：内存立即生效但明确报未持久化",
              result["ok"] is False and "未持久化" in result["error"]
              and inline.plan(1, 2) == [], result)
    finally:
        cfg.NAV_STATE_ENABLED = old_enabled


def test_console_set_route(directory):
    print("\n【20】set_route：原子写 sidecar / 保留禁用边 / 命令幂等")
    old_enabled = cfg.NAV_STATE_ENABLED
    cfg.NAV_STATE_ENABLED = True
    try:
        map_path = _write_map(directory, "route_write", {
            "map_name": "航点图", "platforms": _platforms(),
            "edges": [{"from": 1, "to": 2, "type": "ladder", "x": 640}],
        })
        NavStateFile(map_path).write({("ladder", 1, 2)})   # 先有禁用边
        fsm, _ctrl, _clock = _make_fsm()
        fsm.topology = load_topology(path=map_path)
        check("准备：禁用边已绑定",
              fsm.topology.disabled_edges == {("ladder", 1, 2)},
              fsm.topology.disabled_edges)

        result = fsm.apply_command("set_route", {
            "enabled": True, "waypoints": [[100, None], [200, 1004]]})
        check("set_route 成功",
              result == {"ok": True, "error": None}, result)
        block = _read_json(nav_state_path(map_path))["maps"]["route_write"]
        check("route 落盘形状正确",
              block["route"] == {"enabled": True,
                                 "waypoints": [[100.0, None], [200.0, 1004]]},
              block)
        check("写航点不会清掉禁用边",
              block["disabled_edges"] == [{"action": "ladder", "from": 1,
                                           "to": 2}], block)
        check("快照 route 与落盘一致",
              fsm.snapshot_state()["route"]["waypoints"]
              == [[100.0, None], [200.0, 1004]],
              fsm.snapshot_state()["route"])

        fsm.route["index"] = 1
        result = fsm.apply_command("set_route", {
            "enabled": True, "waypoints": [[100, None], [200, 1004]]})
        check("同参数重复设置幂等（进度不被重置）",
              result["ok"] is True
              and fsm.snapshot_state()["route"]["index"] == 1,
              fsm.snapshot_state()["route"])

        result = fsm.apply_command("set_route", {"waypoints": [[400, None]]})
        check("改航点后 index 归零",
              result["ok"] is True
              and fsm.snapshot_state()["route"]["index"] == 0,
              fsm.snapshot_state()["route"])
        check("只传 waypoints 时保留原 enabled",
              fsm.snapshot_state()["route"]["enabled"] is True)

        bad = fsm.apply_command("set_route", {"waypoints": [[1, 2], "x"]})
        check("坏航点 → ok=False 且说明原因",
              bad["ok"] is False and bad["error"], bad)
        empty = fsm.apply_command("set_route", {})
        check("缺参数 → ok=False", empty["ok"] is False, empty)

        inline_fsm, _c, _cl = _make_fsm(_switch_topology())
        result = inline_fsm.apply_command("set_route", {
            "enabled": True, "waypoints": [[300, None]]})
        check("内联拓扑无法落盘但内存生效",
              result["ok"] is False and "nav_state.json" in result["error"]
              and inline_fsm.route["enabled"] is True, result)
    finally:
        cfg.NAV_STATE_ENABLED = old_enabled


def main():
    print("=" * 60)
    print("规划层自检（第一步：可执行边 / 惩罚 / 禁用边 / Dijkstra / 闭环）")
    directory = tempfile.mkdtemp(prefix="verify_nav_planning_")
    try:
        test_config_defaults()
        test_executable_whitelist()
        test_plan_filters_non_executable()
        test_dijkstra_cost()
        test_position_aware_cost()
        test_penalty_ladder()
        test_disabled_edges()
        test_sidecar(directory)
        test_legacy_compat()
        test_choose_goal_reachable()
        test_failopen_when_all_edges_disabled()
        test_step_receipts()
        test_executor_ab_equivalence()
        test_corridor_switch()
        test_pose_band_equivalence()
        test_console_snapshot(directory)
        test_console_pause_resume(directory)
        test_console_switch_map(directory)
        test_spawn_predictions_goal()
        test_route_patrol(directory)
        test_console_disabled_hot(directory)
        test_console_set_route(directory)
    finally:
        shutil.rmtree(directory, ignore_errors=True)
    print("-" * 60)
    print(f"通过 {PASS}，失败 {FAIL}（共 {PASS + FAIL} 项检查）")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
