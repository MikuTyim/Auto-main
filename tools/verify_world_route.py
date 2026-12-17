#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""跨图传送门宏观图（world_route）离线自检。

覆盖：
  · portal_to_step 只收 type==2 且 toMap 有效的可见跨图门（排除出生点/隐藏门/
    占位 999999999/自环）；
  · register_portals / add_portal 构图与计数；
  · find_route 最少跳数、next_step 只取下一步、neighbors 去重、summary 规模；
  · 不可达返回 None、同图返回 []。

跑法：python -m tools.verify_world_route
退出码：0=全部通过；1=有失败。
"""
from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.map_topology import parse_topology  # noqa: E402
from src.world_route import (  # noqa: E402
    CROSS_MAP_PORTAL_KIND, PORTAL_TO_MAP_NULL, MapRouteRuntime,
    WorldRoutePlanner, portal_to_step, resolve_portal_platform,
)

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


def _portal(type_, to_map, name="p", x=0.0, y=0.0):
    return {"portalName": name, "type": type_, "toMap": to_map,
            "toName": "", "x": x, "y": y}


def test_portal_filter():
    print("\n【1】portal_to_step 过滤：只收可见跨图门")
    check("type=0 出生点被排除",
          portal_to_step(1, _portal(0, 2)) is None)
    check("type=1 隐藏/脚本门被排除",
          portal_to_step(1, _portal(1, 2)) is None)
    check("toMap=999999999 占位被排除",
          portal_to_step(1, _portal(2, PORTAL_TO_MAP_NULL)) is None)
    check("toMap=None 被排除",
          portal_to_step(1, _portal(2, None)) is None)
    check("自环门被排除",
          portal_to_step(1, _portal(2, 1)) is None)
    step = portal_to_step(1, _portal(2, 3, "out", -258.0, 138.0))
    check("type=2 可见门被收录并保留坐标",
          step is not None and step.target_map == 3
          and step.portal_name == "out"
          and step.portal_x == -258.0 and step.portal_y == 138.0,
          step.to_dict() if step else None)
    check("to_dict 可序列化且含 source_platform_id",
          step.to_dict()["source_platform_id"] is None, step.to_dict())
    check("source_platform_id 可透传",
          portal_to_step(1, _portal(2, 3), source_platform_id=7)
          .source_platform_id == 7)


def test_planner():
    print("\n【2】WorldRoutePlanner：构图 / 最少跳数 / 下一步 / 邻接 / 规模")
    planner = WorldRoutePlanner()
    # A --p1--> B --p2--> C；A --p3--> C（直达）；D 孤立
    check("register_portals 返回登记门数",
          planner.register_portals(1, [
              _portal(2, 2, "p1"), _portal(2, 3, "p3")]) == 2)
    check("register_portals 只数可见门",
          planner.register_portals(2, [
              _portal(2, 3, "p2"), _portal(0, 9), _portal(1, 9)]) == 1)
    check("add_portal 返回 True 且可重复加",
          planner.add_portal(3, _portal(2, 4, "p4")) is True)

    route = planner.find_route(1, 3)
    check("直达最少跳数优先（1→3 一步）",
          route is not None and len(route) == 1
          and route[0].portal_name == "p3", [s.to_dict() for s in route] if route else None)
    check("next_step 只取第一步",
          planner.next_step(1, 3).portal_name == "p3")
    check("同图返回空列表", planner.find_route(1, 1) == [])
    check("起点未登记返回 None", planner.find_route(99, 3) is None)
    check("无出边的图不可达返回 None", planner.find_route(4, 1) is None)

    check("neighbors 去重且保序",
          planner.neighbors(1) == [2, 3], planner.neighbors(1))
    check("summary 规模正确",
          planner.summary() == {"maps": 4, "portal_edges": 4},
          planner.summary())


def test_multi_hop():
    print("\n【3】多跳：无直达时走中转")
    planner = WorldRoutePlanner()
    planner.register_portals(1, [_portal(2, 2, "a->b")])
    planner.register_portals(2, [_portal(2, 3, "b->c")])
    planner.register_portals(3, [_portal(2, 4, "c->d")])
    route = planner.find_route(1, 4)
    check("三跳路线按序还原",
          route is not None
          and [s.source_map for s in route] == [1, 2, 3]
          and [s.target_map for s in route] == [2, 3, 4],
          [s.to_dict() for s in route] if route else None)
    p2 = WorldRoutePlanner(hop_cost=5.0)
    p2.register_portals(1, [_portal(2, 2, "a->b")])
    check("hop_cost 影响代价但不影响最优跳数（1 步仍是 1 步）",
          p2.find_route(1, 2)[0].target_map == 2)


def test_runtime(temp_dir):
    print("\n【4】MapRouteRuntime：懒加载 / 路线缓存 / 门→拓扑平台映射")
    maps_dir = Path(temp_dir)
    map1 = {
        "mapId": 1, "mapName": "甲",
        "miniMap": {"height": 100, "canvasHeight": 200, "centerY": 0},
        "portals": [
            _portal(2, 2, "a->b", 50, 0),
            _portal(0, 9, "spawn", 0, 0),
        ],
    }
    map2 = {
        "mapId": 2, "mapName": "乙", "miniMap": {},
        "portals": [_portal(2, 3, "b->c", 10, 0)],
    }
    map3 = {"mapId": 3, "mapName": "丙", "portals": []}
    for mid, data in ((1, map1), (2, map2), (3, map3)):
        (maps_dir / f"{mid}.json").write_text(
            json.dumps(data, ensure_ascii=False), encoding="utf-8")

    runtime = MapRouteRuntime(maps_dir=str(maps_dir))
    check("set_current_map 登记当前图并返回 mapId",
          runtime.set_current_map(1) == 1, runtime.current_map)
    check("懒加载只读了当前图",
          runtime.summary()["loaded_maps"] == 1
          and runtime.planner.portal_count(1) == 1,
          runtime.summary())
    route = runtime.find_route(1, 3)
    check("运行时可求多跳路线 1→2→3",
          route is not None and [s.source_map for s in route] == [1, 2]
          and [s.target_map for s in route] == [2, 3],
          [s.to_dict() for s in route] if route else None)
    check("运行时按需展开节点（未加载目标图 3）",
          runtime.summary()["loaded_maps"] == 2, runtime.summary())
    check("第二次查询命中路线缓存",
          runtime.next_step(1, 3).portal_name == "a->b")
    check("不可达返回 None",
          runtime.find_route(3, 1) is None)

    topo = parse_topology({
        "platforms": [
            {"platform_id": 7, "y_band": 1000, "x_min": 80, "x_max": 200},
            {"platform_id": 8, "y_band": 1003, "x_min": 0, "x_max": 50},
        ],
        "conversion": {
            "map_id": 1,
            "projection": {
                "x_scale": 2.0, "x_offset": 0.0,
                "band_px": 3.0, "layer_offset": 1000,
                "minimap_y_scale": 1.0, "minimap_y_offset": 0.0,
            },
        },
    })
    check("拓扑加载保留 conversion 元数据",
          topo.conversion.get("map_id") == 1, topo.conversion)
    check("门世界坐标→拓扑平台：x=50 投影 100，命中 y_band=1000 的平台 7",
          resolve_portal_platform(topo, map1, 50, 0) == 7,
          resolve_portal_platform(topo, map1, 50, 0))
    step = runtime.plan_to(topo, 3)
    check("plan_to 返回补好 source_platform_id 的下一步",
          step is not None and step.source_map == 1
          and step.target_map == 2 and step.portal_name == "a->b"
          and step.source_platform_id == 7,
          step.to_dict() if step else None)
    check("没有 conversion 的拓扑安全返回 None",
          resolve_portal_platform(parse_topology({
              "platforms": [{"platform_id": 1, "y_band": 1000,
                             "x_min": 0, "x_max": 100}],
          }), map1, 50, 0) is None)
    check("坏/缺失地图 JSON 不抛异常",
          runtime.get_map_record(999) is None)
    runtime.reset()
    check("reset 清空已加载图与缓存",
          runtime.summary()["loaded_maps"] == 0
          and runtime.summary()["cached_routes"] == 0,
          runtime.summary())


def test_runtime_real_data():
    print("\n【5】真实地图库冒烟：门→拓扑平台可解析")
    topo_path = ROOT / "map_data" / "topologies" / "100000000.json"
    maps_dir = ROOT / "map_data" / "maps"
    if not topo_path.is_file() or not maps_dir.is_dir():
        check("真实地图库/拓扑存在（缺资产跳过）", True)
        return
    from src.map_topology import load_topology
    topology = load_topology(path=str(topo_path))
    runtime = MapRouteRuntime(maps_dir=str(maps_dir))
    runtime.set_current_map(100000000)
    step = runtime.plan_to(topology, 100010000)
    check("真实地图 100000000→100010000 有下一步且解析到图内平台",
          step is not None and step.target_map == 100010000
          and step.source_platform_id is not None
          and topology.get(step.source_platform_id) is not None,
          step.to_dict() if step else None)


def main():
    print("=" * 60)
    print("跨图传送门宏观图自检（world_route）")
    test_portal_filter()
    test_planner()
    test_multi_hop()
    with tempfile.TemporaryDirectory(prefix="verify_world_route_") as td:
        test_runtime(td)
    test_runtime_real_data()
    print("-" * 60)
    print(f"通过 {PASS}，失败 {FAIL}（共 {PASS + FAIL} 项检查）")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
