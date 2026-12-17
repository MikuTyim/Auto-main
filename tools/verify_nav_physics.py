# -*- coding: utf-8 -*-
"""阶段 C 自检：物理运动学 / 斜坡表面 / 遮挡校验 / raw_lines 拓扑保留。

覆盖：
  · src/nav_physics.py：跳跃抛物线、自然下落、安全区间、landing_valid；
  · PlatformNode.raw_lines 与 surface_y_at（斜坡线性插值/夹取/兜底）；
  · vertical_ray_blocked（下跳遮挡）与 trajectory_intercepted（跳跃遮挡）；
  · parse_topology 保留 raw_lines / 世界坐标 / foothold_ids，as_dict 可回灌；
  · MapTopology 屏幕 x ↔ 世界 x 与 surface_y_at_screen；
  · 转换工具：输出 raw_lines/世界坐标，生成 drop 边并过滤中间平台遮挡。

跑法：python -m tools.verify_nav_physics
退出码：0=全部通过；1=有失败。
"""

from __future__ import annotations

import math
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.map_topology import (  # noqa: E402
    PlatformNode, parse_topology,
)
from src.nav_physics import (  # noqa: E402
    PhysicsParams, air_time_to_y, jump_apex_height, jump_landing_x,
    landing_valid, natural_fall_time, platform_contains, platform_surface_y,
    safe_interval, trajectory_intercepted, vertical_ray_blocked,
)
from tools.convert_map_library import convert_map_data  # noqa: E402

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


def _synthetic_map(footholds, mobs=None):
    return {
        "schema": "cn-map-library-v2",
        "mapId": 910001,
        "mapName": "物理测试图",
        "miniMap": {
            "centerX": 0, "centerY": 0,
            "width": 1000, "height": 500,
            "canvasWidth": 100, "canvasHeight": 50,
        },
        "footholds": footholds,
        "ladderRopes": [],
        "mobs": mobs or [],
    }


def test_kinematics():
    print("\n【1】nav_physics：基础运动学与安全区间")
    params = PhysicsParams()
    check("默认最高跳跃高度约 77px",
          abs(params.jump_apex_height - 555.0 ** 2 / 4000.0) < 1e-6
          and abs(jump_apex_height(-555.0, 2000.0) - 77.00625) < 1e-4,
          params.jump_apex_height)
    check("同高跳跃下降支时间 = 2|v0|/g",
          abs(air_time_to_y(0.0, -555.0, 2000.0) - 0.555) < 1e-9)
    check("目标高出 100px 超过包络 → 返回 None",
          air_time_to_y(-100.0, -555.0, 2000.0) is None)
    check("同高向右下落点 = vx · min(cap, t) = 62.5",
          abs(jump_landing_x(100.0, 300.0, 300.0, "right", params)
              - 162.5) < 1e-9)
    check("向左落点对称",
          abs(jump_landing_x(100.0, 300.0, 300.0, "left", params)
              - 37.5) < 1e-9)
    check("自然下落：短距离自由落体",
          abs(natural_fall_time(1.0, 2000.0, 670.0)
              - math.sqrt(2.0 / 2000.0)) < 1e-9)
    drop = 1000.0
    vt, g = 670.0, 2000.0
    t_term = vt / g
    y_term = 0.5 * g * t_term * t_term
    check("自然下落：长距离先加速后终端匀速",
          abs(natural_fall_time(drop, g, vt)
              - (t_term + (drop - y_term) / vt)) < 1e-9)
    plat = {"id": 1, "x1": 0.0, "x2": 100.0, "y": 100.0}
    check("safe_interval 两端内缩 10",
          safe_interval(plat, 10.0) == (10.0, 90.0))
    check("窄平台安全区间退化为中点",
          safe_interval({"x1": 0.0, "x2": 10.0}, 10.0) == (5.0, 5.0))
    check("landing_valid 边界容差 1px",
          landing_valid(plat, 91.0, margin=10.0)
          and not landing_valid(plat, 92.0, margin=10.0)
          and not landing_valid(plat, 120.0, margin=10.0))


def test_slope_and_occlusion():
    print("\n【2】斜坡表面与轨迹/射线遮挡")
    slope = {
        "id": 1, "x1": 0.0, "x2": 400.0, "y": 150.0,
        "raw_lines": ((0.0, 100.0, 400.0, 200.0),),
    }
    check("surface_y_at 线性插值：x=0→100, x=100→125, x=400→200",
          abs(platform_surface_y(slope, 0.0) - 100.0) < 1e-9
          and abs(platform_surface_y(slope, 100.0) - 125.0) < 1e-9
          and abs(platform_surface_y(slope, 400.0) - 200.0) < 1e-9)
    check("超出平台范围退回基准高度 y=150",
          abs(platform_surface_y(slope, -50.0) - 150.0) < 1e-9
          and abs(platform_surface_y(slope, 500.0) - 150.0) < 1e-9)
    node = PlatformNode(1, 1000, 0.0, 400.0,
                        raw_lines=((0.0, 100.0, 400.0, 200.0),),
                        world_x_min=0.0, world_x_max=400.0,
                        world_y=150.0)
    check("PlatformNode.surface_y_at 按世界 x 插值",
          abs(node.surface_y_at(100.0) - 125.0) < 1e-9)
    check("PlatformNode.surface_y_at_clamped 先夹取到边界",
          abs(node.surface_y_at_clamped(-100.0) - 100.0) < 1e-9
          and abs(node.surface_y_at_clamped(999.0) - 200.0) < 1e-9)

    middle = {"id": 2, "x1": 120.0, "x2": 160.0, "y": 200.0}
    check("vertical_ray_blocked 命中中间平台",
          vertical_ray_blocked(140.0, 100.0, 300.0, [middle],
                               x_margin=4.0))
    check("vertical_ray_blocked 竖直通道被斜坡表面拦住（x=100 表面 125）",
          vertical_ray_blocked(100.0, 50.0, 250.0, [slope],
                               exclude_ids=(), x_margin=4.0))
    check("vertical_ray_blocked 排除源/目标平台后不误拦",
          not vertical_ray_blocked(100.0, 50.0, 250.0, [slope],
                                   exclude_ids=(1,)))
    check("vertical_ray_blocked x 在平台外不拦",
          not vertical_ray_blocked(300.0, 100.0, 300.0, [middle],
                                   x_margin=4.0))
    physics = PhysicsParams()
    check("trajectory_intercepted 向右跳跃被中间平台截获",
          trajectory_intercepted(90.0, 100.0, 300.0, "right", physics,
                                 [middle], x_margin=6.0, y_margin=4.0))
    check("trajectory_intercepted 竖直下落被中间平台截获（方向 none）",
          trajectory_intercepted(140.0, 100.0, 300.0, "none", physics,
                                 [middle], x_margin=6.0, y_margin=4.0))
    check("trajectory_intercepted 排除目标平台后不误判",
          not trajectory_intercepted(90.0, 100.0, 300.0, "right", physics,
                                     [middle], exclude_ids=(2,)))
    # 斜坡中间平台：x=150 处表面 y=200，轨迹穿过时仍应判定遮挡
    slope_mid = {
        "id": 3, "x1": 120.0, "x2": 200.0, "y": 200.0,
        "raw_lines": ((120.0, 240.0, 200.0, 160.0),),
    }
    check("trajectory_intercepted 用斜坡表面复核遮挡",
          trajectory_intercepted(150.0, 100.0, 300.0, "none", physics,
                                 [slope_mid], x_margin=6.0, y_margin=4.0))
    check("platform_contains 支持字典/margin",
          platform_contains(middle, 160.0, 0.0)
          and not platform_contains(middle, 161.0, 0.0))


def test_topology_raw_lines():
    print("\n【3】parse_topology：raw_lines / 世界坐标 / as_dict / 坐标换算")
    data = {
        "platforms": [
            {"platform_id": 1, "y_band": 1000, "x_min": 0.0, "x_max": 400.0,
             "raw_lines": [[0, 100, 200, 200], [200, 200, 400, 100]],
             "world_x_min": 0.0, "world_x_max": 400.0, "world_y": 150.0,
             "world_y_min": 100.0, "world_y_max": 200.0,
             "foothold_ids": [4, 3, 3]},
            {"platform_id": 2, "y_band": 1005, "x_min": 0.0, "x_max": 400.0,
             "raw_lines": [{"x1": 0, "y1": 300, "x2": 400, "y2": 300},
                           {"x1": 0, "y1": "bad"}],
             "world_y": 300.0},
        ],
        "edges": [{"from": 1, "to": 2, "type": "drop",
                   "x_min": 100.0, "x_max": 200.0}],
        "conversion": {
            "map_id": 910001,
            "projection": {"x_scale": 2.0, "x_offset": 10.0, "band_px": 10.0,
                           "layer_offset": 1000},
        },
    }
    topo = parse_topology(data)
    check("解析成功且无 errors", topo.active and not topo.errors, topo.errors)
    node = topo.get(1)
    check("raw_lines 规整为四元组",
          node.raw_lines == ((0.0, 100.0, 200.0, 200.0),
                             (200.0, 200.0, 400.0, 100.0)),
          node.raw_lines)
    check("foothold_ids 去重排序", node.foothold_ids == (3, 4),
          node.foothold_ids)
    check("折线斜坡表面插值：x=100→150, x=300→150",
          abs(node.surface_y_at(100.0) - 150.0) < 1e-9
          and abs(node.surface_y_at(300.0) - 150.0) < 1e-9,
          (node.surface_y_at(100.0), node.surface_y_at(300.0)))
    check("world_bounds 优先世界边界",
          node.world_bounds() == (0.0, 400.0), node.world_bounds())
    check("另一平台 dict 线段可解析且坏线段忽略",
          topo.get(2).raw_lines == ((0.0, 300.0, 400.0, 300.0),)
          and abs(topo.get(2).surface_y_at(123.0) - 300.0) < 1e-9,
          topo.get(2).raw_lines)
    check("世界 x → 屏幕 x：100×2+10=210；反向 210→100",
          abs(topo.world_to_screen_x(100.0) - 210.0) < 1e-9
          and abs(topo.screen_to_world_x(210.0) - 100.0) < 1e-9)
    check("surface_y_at_screen：屏幕 210 → 世界 100 → 表面 150",
          abs(topo.surface_y_at_screen(1, 210.0) - 150.0) < 1e-9)
    check("缺 conversion 的拓扑换算返回 None",
          parse_topology({"platforms": [
              {"platform_id": 1, "y_band": 1000,
               "x_min": 0, "x_max": 100}]}).world_to_screen_x(10) is None)

    canvas = topo.as_dict()
    p1 = next(item for item in canvas["platforms"] if item["platform_id"] == 1)
    check("as_dict 输出 raw_lines / 世界坐标 / foothold_ids / conversion",
          len(p1.get("raw_lines") or []) == 2
          and p1.get("world_y") == 150.0
          and p1.get("foothold_ids") == [3, 4]
          and canvas.get("conversion", {}).get("map_id") == 910001,
          p1)
    rebuilt = parse_topology(canvas)
    check("as_dict 回灌后表面插值不变",
          abs(rebuilt.get(1).surface_y_at(100.0) - 150.0) < 1e-9
          and rebuilt.get(1).raw_lines == node.raw_lines)
    legacy = parse_topology({"platforms": [
        {"platform_id": 1, "y_band": 1000, "x_min": 0, "x_max": 100}]})
    check("旧拓扑无 raw_lines：has_surface=False 且表面兜底 0",
          legacy.get(1).has_surface is False
          and legacy.get(1).surface_y_at(10) == 0.0)


def test_converter_stage_c():
    print("\n【4】转换工具：保留 raw_lines + 斜坡插值 + 下跳遮挡过滤")
    slope_map = _synthetic_map({
        "1": {"id": 1, "x1": 0, "y1": 100, "x2": 400, "y2": 300},
        "2": {"id": 2, "x1": 0, "y1": 400, "x2": 400, "y2": 400},
    })
    res = convert_map_data(slope_map, screen_width=1200,
                           x_scale=1.0, x_offset=0.0)
    check("斜坡地图转换成功且无校验错误", res["ok"], res["reason"])
    data = res.get("data") or {}
    parsed = parse_topology(data) if data else None
    p1 = data["platforms"][0] if data.get("platforms") else {}
    check("平台保留 raw_lines 与世界坐标字段",
          p1.get("raw_lines") == [[0.0, 100.0, 400.0, 300.0]]
          and p1.get("world_x_min") == 0.0
          and p1.get("world_y") == 200.0
          and p1.get("foothold_ids") == [1],
          p1)
    check("解析后 surface_y_at(100)=150（斜坡不平滑成均值）",
          parsed is not None
          and abs(parsed.get(1).surface_y_at(100.0) - 150.0) < 1e-6,
          parsed.get(1).surface_y_at(100.0) if parsed else None)

    # 下跳边：上下平台重叠宽度 300 >= 50、落差 150 在 35~320 → drop 边
    drop_map = _synthetic_map({
        "1": {"id": 1, "x1": 0, "y1": 100, "x2": 300, "y2": 100},
        "2": {"id": 2, "x1": 0, "y1": 250, "x2": 300, "y2": 250},
    })
    res_drop = convert_map_data(drop_map, screen_width=1200,
                                x_scale=1.0, x_offset=0.0)
    drops = [e for e in (res_drop.get("data") or {}).get("edges") or []
             if e["type"] == "drop"]
    check("physical 下跳生成 drop 边且 exec=True",
          res_drop["ok"] and len(drops) >= 1
          and all(e.get("exec") is True for e in drops),
          (res_drop["reason"], drops))
    if drops:
        top_pid = min(e["from"] for e in drops)
        drop = drops[0]
        parsed_drop = parse_topology(res_drop["data"])
        node_from = parsed_drop.get(drop["from"])
        check("drop 区间中点落在 from 平台内且 x_min<x_max",
              drop["x_max"] > drop["x_min"]
              and node_from.contains_x((drop["x_min"] + drop["x_max"]) / 2.0),
              drop)
        check("drop 统计输出 drop_edges",
              (res_drop.get("stats") or {}).get("drop_edges") == len(drops),
              res_drop.get("stats"))
        check("上下平台也记录了 kind=down_jump",
              all(e.get("kind") == "down_jump" for e in drops), drops)

    # 中间平台挡在竖直通道：上层→下层 drop 被 vertical_ray_blocked 过滤
    blocked_map = _synthetic_map({
        "1": {"id": 1, "x1": 0, "y1": 100, "x2": 300, "y2": 100},
        "2": {"id": 2, "x1": 100, "y1": 175, "x2": 200, "y2": 175},
        "3": {"id": 3, "x1": 0, "y1": 250, "x2": 300, "y2": 250},
    })
    res_block = convert_map_data(blocked_map, screen_width=1200,
                                 x_scale=1.0, x_offset=0.0)
    check("带中间平台的遮挡地图转换成功且无校验错误",
          res_block["ok"], res_block["reason"])
    block_plats = (res_block.get("data") or {}).get("platforms") or []
    upper_pid = next((p["platform_id"] for p in block_plats
                      if p["y_band"] == 1003), None)
    lower_pid = next((p["platform_id"] for p in block_plats
                      if p["y_band"] == 1008), None)
    drops_block = [e for e in (res_block.get("data") or {}).get("edges") or []
                   if e["type"] == "drop"
                   and e["from"] == upper_pid and e["to"] == lower_pid]
    check("上层→下层 drop 被中间平台竖直射线拦截",
          upper_pid is not None and lower_pid is not None
          and not drops_block, drops_block)
    check("遮挡统计记录 blocked",
          ((res_block.get("stats") or {}).get("skipped_drops") or {})
          .get("blocked", 0) >= 1,
          (res_block.get("stats") or {}).get("skipped_drops"))


def main():
    print("=" * 60)
    print("阶段 C 物理/斜坡表面自检（nav_physics）")
    test_kinematics()
    test_slope_and_occlusion()
    test_topology_raw_lines()
    test_converter_stage_c()
    print("-" * 60)
    print(f"通过 {PASS}，失败 {FAIL}（共 {PASS + FAIL} 项检查）")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
