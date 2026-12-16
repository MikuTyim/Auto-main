#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""规划层（第一步）离线自检：可执行边 / 失败惩罚 / 禁用边 / Dijkstra / sidecar。

覆盖：
  · EXECUTABLE_ACTIONS 与 combat_fsm._execute_step 的分支一致，rope/fall/
    climb_down 能解析、能序列化、但绝不进 plan()；
  · 非 executable 边坐标写歪只告警不致命（不会让整张图导航失效）；
  · Dijkstra：边代价 = 1 + 惩罚，同一对平台多条同动作边按 walk_x 区分实例；
  · 惩罚阶梯 2^n-1（1/3/7）与 NAV_EDGE_PENALTY_CAP 封顶、清空接口；
  · 禁用边按 (action, from, to) 拉黑并跳过规划；
  · sidecar：默认拓扑 JSON 同目录 nav_state.json、按地图名分组、先写 .tmp
    再 os.replace 原子替换、半截/缺失文件容错、规划时热重载；
  · TopologyManager 扫描不再把 nav_state.json 当地图；
  · as_step() 的 from/key 向后兼容字段。

跑法：python -m tools.verify_nav_planning
退出码：0=全部通过；1=有失败。
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src import config as cfg  # noqa: E402
from src.map_topology import (  # noqa: E402
    DEFAULT_NAV_STATE_FILENAME, EDGE_ACTIONS, EXECUTABLE_ACTIONS,
    KNOWN_ACTIONS, MapTopology, NavStateFile, TopoEdge, load_topology,
    nav_state_path, parse_topology,
)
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


def _write_map(directory, name, data):
    path = os.path.join(str(directory), f"{name}.json")
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False)
    return path


def test_config_defaults():
    print("\n【1】新增配置键默认值（≤6 个，全部登记在拓扑分节内）")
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
    extra = [name for name in dir(cfg)
             if name.startswith("NAV_") and name not in (
                 "NAV_EDGE_PENALTY_ENABLED", "NAV_EDGE_PENALTY_CAP",
                 "NAV_STATE_ENABLED", "NAV_STATE_FILENAME",
                 "NAV_STATE_RELOAD_SEC")]
    check("规划层新增键不超过 6 个", len(extra) == 0, extra)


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


def main():
    print("=" * 60)
    print("规划层自检（第一步：可执行边 / 惩罚 / 禁用边 / Dijkstra）")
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
    finally:
        shutil.rmtree(directory, ignore_errors=True)
    print("-" * 60)
    print(f"通过 {PASS}，失败 {FAIL}（共 {PASS + FAIL} 项检查）")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
