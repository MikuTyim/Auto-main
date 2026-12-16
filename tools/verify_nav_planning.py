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
    POSE_* 全关时 band() 与 LayerResolver 逐字段等价。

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
                 "NAV_CORRIDOR_ENABLED", "NAV_CORRIDOR_MARGIN_PX")]
    check("规划层新增键不超过 7 个", len(extra) == 0, extra)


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


def main():
    print("=" * 60)
    print("规划层自检（第一步：可执行边 / 惩罚 / 禁用边 / Dijkstra / 闭环）")
    directory = tempfile.mkdtemp(prefix="verify_nav_planning_")
    try:
        test_config_defaults()
        test_executable_whitelist()
        test_plan_filters_non_executable()
        test_dijkstra_cost()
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
    finally:
        shutil.rmtree(directory, ignore_errors=True)
    print("-" * 60)
    print(f"通过 {PASS}，失败 {FAIL}（共 {PASS + FAIL} 项检查）")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
