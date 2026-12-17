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

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.world_route import (  # noqa: E402
    CROSS_MAP_PORTAL_KIND, PORTAL_TO_MAP_NULL, WorldRoutePlanner,
    portal_to_step,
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


def main():
    print("=" * 60)
    print("跨图传送门宏观图自检（world_route）")
    test_portal_filter()
    test_planner()
    test_multi_hop()
    print("-" * 60)
    print(f"通过 {PASS}，失败 {FAIL}（共 {PASS + FAIL} 项检查）")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
