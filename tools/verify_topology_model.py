# -*- coding: utf-8 -*-
"""阶段 C 拓扑模型单元测试（PlatformNode / parse_topology / MapTopology）。

覆盖：
  · PlatformNode 旧构造兼容、world_bounds 优先级与反向夹取、line_points 兜底；
  · surface_y_at：线性插值、折线、重叠线段按 world_y 选近、竖直线段忽略、
    超出范围退回 world_y / 0、surface_y_at_clamped 两侧夹取；
  · parse_topology：raw_lines 列表/dict 容错、坏线段与非有限值忽略、
    world_* 非法值降级 None、foothold_ids 去重排序与坏值忽略；
  · as_dict：旧拓扑不输出多余字段、新字段类型正确、回灌后字段与表面不变；
  · MapTopology：projection_meta、世界/屏幕 X 双向换算、异常投影返回 None、
    surface_y_at / surface_y_at_screen、conversion 拷贝隔离；
  · load_topology 从文件加载保留 raw_lines / conversion；
  · 真实拓扑数据完整性：全部可解析、无 errors、world_y 平台都有 raw_lines。

跑法：python -m tools.verify_topology_model
退出码：0=全部通过；1=有失败。
"""

from __future__ import annotations

import glob
import json
import math
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.map_topology import (  # noqa: E402
    MapTopology, PlatformNode, load_topology, parse_topology,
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


def _projects(ranges, value):
    return any(low <= value <= high for low, high in ranges)


# ---------------------------------------------------------------------------
# 1. PlatformNode 基础与旧构造兼容
# ---------------------------------------------------------------------------
def test_platform_basics():
    print("\n【1】PlatformNode：旧构造兼容 / 边界 / 世界边界 / line_points")
    legacy = PlatformNode(3, 1002, 100.0, 300.0)
    check("旧 4 参数构造后新字段默认空",
          legacy.raw_lines == () and legacy.world_x_min is None
          and legacy.world_x_max is None and legacy.world_y is None
          and legacy.world_y_min is None and legacy.world_y_max is None
          and legacy.foothold_ids == (),
          legacy)
    check("旧平台 has_surface=False / world_bounds=None",
          legacy.has_surface is False and legacy.world_bounds() is None)
    check("旧平台 clamp_world_x 原样转 float",
          legacy.clamp_world_x(123) == 123.0
          and isinstance(legacy.clamp_world_x(123), float))
    check("旧平台 line_points 为空列表", legacy.line_points() == [])
    check("center_x=(x_min+x_max)/2",
          legacy.center_x == 200.0 and PlatformNode(
              1, 1000, 0, 101).center_x == 50.5)
    check("contains_x 默认闭区间",
          legacy.contains_x(100.0) and legacy.contains_x(300.0)
          and not legacy.contains_x(99.9) and not legacy.contains_x(300.1))
    check("contains_x margin 两端同时收缩",
          legacy.contains_x(110.0, 10.0) and not legacy.contains_x(105.0, 10.0)
          and legacy.contains_x(290.0, 10.0)
          and not legacy.contains_x(295.0, 10.0))

    raw = PlatformNode(
        1, 1001, 0, 200,
        raw_lines=((0.0, 50.0, 100.0, 50.0),),
        world_y=50.0)
    check("world_y 存在即 has_surface=True",
          raw.has_surface is True)
    check("world_bounds 缺显式字段时从 raw_lines 取 min/max",
          raw.world_bounds() == (0.0, 100.0), raw.world_bounds())
    explicit = PlatformNode(
        1, 1001, 0, 200,
        raw_lines=((10.0, 0.0, 20.0, 0.0),),
        world_x_min=50.0, world_x_max=-10.0, world_y=0.0)
    check("world_bounds 显式字段优先且反向自动归一",
          explicit.world_bounds() == (-10.0, 50.0),
          explicit.world_bounds())
    check("clamp_world_x 按世界边界夹取",
          explicit.clamp_world_x(-99) == -10.0
          and explicit.clamp_world_x(999) == 50.0
          and explicit.clamp_world_x(20) == 20.0)
    check("line_points 有 raw_lines 时返回列表副本",
          raw.line_points() == [(0.0, 50.0, 100.0, 50.0)]
          and isinstance(raw.line_points(), list))
    synthetic = PlatformNode(
        1, 1001, 0, 200,
        world_x_min=0.0, world_x_max=80.0, world_y=25.0)
    check("无 raw_lines 时 line_points 用世界边界+world_y 合成水平线",
          synthetic.line_points() == [(0.0, 25.0, 80.0, 25.0)],
          synthetic.line_points())
    no_x = PlatformNode(1, 1001, 0, 200, world_y=25.0)
    check("缺世界 X 边界与世界 y 时 line_points 为空",
          no_x.line_points() == [])


# ---------------------------------------------------------------------------
# 2. surface_y_at 与夹取
# ---------------------------------------------------------------------------
def test_surface_edges():
    print("\n【2】surface_y_at：折线 / 重叠线段 / 竖直线段 / 兜底")
    node = PlatformNode(
        1, 1001, 0, 400,
        raw_lines=((0.0, 100.0, 200.0, 200.0),
                   (200.0, 200.0, 400.0, 100.0)),
        world_x_min=0.0, world_x_max=400.0, world_y=150.0)
    check("折线端点与中点插值正确",
          abs(node.surface_y_at(0.0) - 100.0) < 1e-9
          and abs(node.surface_y_at(100.0) - 150.0) < 1e-9
          and abs(node.surface_y_at(200.0) - 200.0) < 1e-9
          and abs(node.surface_y_at(300.0) - 150.0) < 1e-9
          and abs(node.surface_y_at(400.0) - 100.0) < 1e-9)
    check("x 超出所有线段时退回 world_y=150",
          abs(node.surface_y_at(-50.0) - 150.0) < 1e-9
          and abs(node.surface_y_at(500.0) - 150.0) < 1e-9)
    check("surface_y_at_clamped 左越界夹到 x=0（y=100）",
          abs(node.surface_y_at_clamped(-50.0) - 100.0) < 1e-9)
    check("surface_y_at_clamped 右越界夹到 x=400（y=100）",
          abs(node.surface_y_at_clamped(500.0) - 100.0) < 1e-9)
    check("接受整数/数字字符串世界 X",
          abs(node.surface_y_at(100) - 150.0) < 1e-9
          and abs(node.surface_y_at("300") - 150.0) < 1e-9)

    overlap = PlatformNode(
        1, 1001, 0, 200,
        raw_lines=((0.0, 100.0, 100.0, 100.0),
                   (0.0, 180.0, 100.0, 180.0)),
        world_y=95.0)
    check("同一 x 命中多条线段时取离 world_y 最近的一条",
          abs(overlap.surface_y_at(50.0) - 100.0) < 1e-9)
    near_low = PlatformNode(
        1, 1001, 0, 200,
        raw_lines=((0.0, 100.0, 100.0, 100.0),
                   (0.0, 180.0, 100.0, 180.0)),
        world_y=190.0)
    check("锚点 world_y 低于两条线时选低处那条（180）",
          abs(near_low.surface_y_at(50.0) - 180.0) < 1e-9)
    no_anchor = PlatformNode(
        1, 1001, 0, 200,
        raw_lines=((0.0, 100.0, 100.0, 100.0),
                   (0.0, 180.0, 100.0, 180.0)))
    check("无 world_y 锚点时取第一条命中线段",
          abs(no_anchor.surface_y_at(50.0) - 100.0) < 1e-9)

    vertical = PlatformNode(
        1, 1001, 0, 200,
        raw_lines=((50.0, 10.0, 50.0, 200.0),),
        world_y=77.0)
    check("竖直线段 dx=0 不参与插值，退回 world_y",
          abs(vertical.surface_y_at(50.0) - 77.0) < 1e-9)
    plain = PlatformNode(
        1, 1001, 0, 200, raw_lines=((50.0, 10.0, 50.0, 200.0),))
    check("竖直线段且无 world_y 时兜底 0",
          abs(plain.surface_y_at(50.0) - 0.0) < 1e-9)
    only_y = PlatformNode(1, 1001, 0, 200, world_y=321.5)
    check("无 raw_lines 但有 world_y 时直接返回 world_y",
          abs(only_y.surface_y_at(12.0) - 321.5) < 1e-9)
    check("无 raw_lines 且无 world_y 时兜底 0",
          abs(only_y.surface_y_at(12.0) - 321.5) < 1e-9
          and PlatformNode(1, 1001, 0, 200).surface_y_at(12.0) == 0.0)
    reversed_seg = PlatformNode(
        1, 1001, 0, 200,
        raw_lines=((200.0, 300.0, 0.0, 100.0),),
        world_x_min=0.0, world_x_max=200.0, world_y=200.0)
    check("线段端点反向声明时插值结果不变",
          abs(reversed_seg.surface_y_at(50.0) - 150.0) < 1e-9)
    check("仅 raw_lines 边界（无显式 world_x_min/max）时 clamped 也生效",
          abs(PlatformNode(
              1, 1001, 0, 200,
              raw_lines=((0.0, 50.0, 100.0, 100.0),),
              world_y=75.0).surface_y_at_clamped(-10.0) - 50.0) < 1e-9)


# ---------------------------------------------------------------------------
# 3. parse_topology 容错
# ---------------------------------------------------------------------------
def test_parse_tolerance():
    print("\n【3】parse_topology：raw_lines / 世界字段 / foothold_ids 容错")
    data = {
        "platforms": [
            {"platform_id": 1, "y_band": 1001, "x_min": 0, "x_max": 400,
             "raw_lines": [
                 [0, 100, 200, 200],
                 {"x1": 200, "y1": 200, "x2": 400, "y2": 100},
                 [0, 0, 10],                       # 长度不足
                 None,                             # 非序列
                 {"x1": 0, "y1": 0},               # dict 缺键
                 [0, "bad", 1, 2],                 # 非数值
                 [0, float("nan"), 1, 2],          # 非有限
                 [float("inf"), 0, 1, 2],          # 非有限
                 [50, 50, 50, 80],                 # 竖直线段保留
             ],
             "world_x_min": "0", "world_x_max": 400,
             "world_y": 150, "world_y_min": "bad",
             "world_y_max": float("inf"),
             "foothold_ids": [3, "4", 3, None, "x", 2.9]},
            {"platform_id": 2, "y_band": 1002, "x_min": 0, "x_max": 400,
             "raw_lines": "not-a-list",
             "world_y": float("nan"),
             "world_x_min": float("-inf"),
             "foothold_ids": "not-a-list"},
            {"platform_id": 3, "y_band": 1003, "x_min": 0, "x_max": 400,
             "raw_lines": [], "foothold_ids": [5]},
            # 坏平台：x_max <= x_min / 重复 id / 缺字段
            {"platform_id": 4, "y_band": 1004, "x_min": 100, "x_max": 100},
            {"platform_id": 1, "y_band": 1005, "x_min": 0, "x_max": 100},
            {"y_band": 1006, "x_min": 0, "x_max": 100},
        ],
        "edges": [],
    }
    topo = parse_topology(data)
    check("容错解析后可激活", topo.active)
    p1 = topo.get(1)
    check("raw_lines 保留合法列表/dict/竖直线段，坏项全部忽略",
          p1.raw_lines == ((0.0, 100.0, 200.0, 200.0),
                           (200.0, 200.0, 400.0, 100.0),
                           (50.0, 50.0, 50.0, 80.0)),
          p1.raw_lines)
    check("world 字段可解析字符串数值；非法/非有限降级 None",
          p1.world_x_min == 0.0 and p1.world_x_max == 400.0
          and p1.world_y == 150.0 and p1.world_y_min is None
          and p1.world_y_max is None,
          (p1.world_x_min, p1.world_x_max, p1.world_y,
           p1.world_y_min, p1.world_y_max))
    check("foothold_ids 去重排序并忽略坏值",
          p1.foothold_ids == (2, 3, 4), p1.foothold_ids)

    p2 = topo.get(2)
    check("raw_lines 非列表降级空；非有限 world 字段降级 None",
          p2 is not None and p2.raw_lines == ()
          and p2.world_y is None and p2.world_x_min is None
          and p2.foothold_ids == (),
          p2)
    p3 = topo.get(3)
    check("空 raw_lines 的 foothold_ids 仍保留",
          p3 is not None and p3.raw_lines == ()
          and p3.foothold_ids == (5,), p3)
    check("坏平台被丢弃：x_max<=x_min / 重复 id / 缺字段",
          topo.get(4) is None and len(topo.platforms) == 3,
          [n.platform_id for n in topo.platforms])
    check("丢弃坏平台时记录 errors",
          any("x_max<=x_min" in e for e in topo.errors)
          and any("重复" in e for e in topo.errors)
          and any("字段缺失/类型错误" in e for e in topo.errors),
          topo.errors)

    non_dict = parse_topology(None)
    check("非 dict 输入安全降级为空拓扑", not non_dict.active)
    legacy = parse_topology({"platforms": [
        {"platform_id": 1, "y_band": 1001, "x_min": 0, "x_max": 100}]})
    check("旧拓扑无新字段时 has_surface=False 且无 errors",
          legacy.active and not legacy.errors
          and legacy.get(1).has_surface is False)


# ---------------------------------------------------------------------------
# 4. as_dict / 回灌
# ---------------------------------------------------------------------------
def test_as_dict_roundtrip():
    print("\n【4】as_dict：旧结构兼容 / 新字段序列化 / 回灌等价")
    legacy = parse_topology({"platforms": [
        {"platform_id": 1, "y_band": 1001, "x_min": 0, "x_max": 100}],
        "edges": [{"from": 1, "to": 1, "type": "ladder", "x": 50}]})
    # 自环被丢弃，仅保留平台
    legacy_dict = legacy.as_dict()
    p_item = legacy_dict["platforms"][0]
    check("旧平台 as_dict 不输出 raw_lines / world / foothold_ids",
          "raw_lines" not in p_item and "world_y" not in p_item
          and "foothold_ids" not in p_item
          and "world_x_min" not in p_item,
          p_item)
    check("空 conversion / 无 map_name 的旧拓扑不输出 conversion",
          "conversion" not in legacy_dict and "map_name" not in legacy_dict)
    check("空 MapTopology.as_dict 结构稳定",
          MapTopology().as_dict() == {"platforms": [], "edges": []},
          MapTopology().as_dict())

    conversion = {
        "map_id": 910001,
        "projection": {"x_scale": 2.0, "x_offset": 10.0, "band_px": 10.0,
                       "layer_offset": 1000},
        "calibrated": True,
    }
    source = {
        "map_name": "序列化测试",
        "platforms": [
            {"platform_id": 1, "y_band": 1001, "x_min": 10, "x_max": 810,
             "raw_lines": [[0, 100, 400, 100]],
             "world_x_min": 0, "world_x_max": 400, "world_y": 100,
             "world_y_min": 100, "world_y_max": 100,
             "foothold_ids": [7, 8]},
        ],
        "edges": [
            {"from": 1, "to": 2, "type": "drop",
             "x_min": 100, "x_max": 200},
            {"from": 1, "to": 2, "type": "rope", "x": 300},
        ],
        "conversion": conversion,
    }
    # 补一个平台让 drop 边合法
    source["platforms"].append(
        {"platform_id": 2, "y_band": 1002, "x_min": 10, "x_max": 810})
    topo = parse_topology(source)
    check("带 conversion 的拓扑解析无 fatal 错误",
          topo.active and not topo.errors, topo.errors)
    canvas = topo.as_dict()
    item = canvas["platforms"][0]
    check("as_dict 输出新字段且类型正确",
          item["raw_lines"] == [[0.0, 100.0, 400.0, 100.0]]
          and item["world_x_min"] == 0.0 and item["world_x_max"] == 400.0
          and item["world_y"] == 100.0 and item["world_y_min"] == 100.0
          and item["world_y_max"] == 100.0
          and item["foothold_ids"] == [7, 8], item)
    check("as_dict 保留 map_name / conversion 与 sample 缺省",
          canvas.get("map_name") == "序列化测试"
          and canvas.get("conversion") == conversion
          and "sample" not in canvas and "sample" in
          parse_topology({**source, "sample": True}).as_dict())
    rebuilt = parse_topology(canvas)
    r = rebuilt.get(1)
    check("回灌后字段与原始节点逐项等价",
          rebuilt.active and not rebuilt.errors
          and r.raw_lines == topo.get(1).raw_lines
          and r.world_x_min == topo.get(1).world_x_min
          and r.world_x_max == topo.get(1).world_x_max
          and r.world_y == topo.get(1).world_y
          and r.world_y_min == topo.get(1).world_y_min
          and r.world_y_max == topo.get(1).world_y_max
          and r.foothold_ids == topo.get(1).foothold_ids
          and rebuilt.conversion == topo.conversion,
          (r, topo.get(1)))
    check("回灌后表面查询结果不变",
          abs(rebuilt.surface_y_at(1, 123.0) - topo.surface_y_at(1, 123.0))
          < 1e-9)
    check("as_dict 输出为纯 JSON 类型，可直接序列化",
          isinstance(json.dumps(canvas, ensure_ascii=False), str))
    # 非 executable 边仍被保留
    rope_edges = [e for e in canvas["edges"] if e["type"] == "rope"]
    check("非 executable 边 as_dict 保留并标 executable=False",
          len(rope_edges) == 1 and rope_edges[0]["executable"] is False,
          rope_edges)


# ---------------------------------------------------------------------------
# 5. MapTopology 坐标换算与表面查询
# ---------------------------------------------------------------------------
def test_topology_coordinates_and_surface():
    print("\n【5】MapTopology：投影换算 / 表面查询 / conversion 隔离")
    conversion = {
        "map_id": 1,
        "projection": {"x_scale": 2.0, "x_offset": 10.0},
    }
    topo = MapTopology(
        platforms=[
            PlatformNode(1, 1001, 10.0, 810.0,
                         raw_lines=((0.0, 100.0, 400.0, 200.0),),
                         world_x_min=0.0, world_x_max=400.0, world_y=150.0),
            PlatformNode(2, 1002, 10.0, 810.0),
        ],
        conversion=conversion)
    conversion["extra"] = "mutated"
    check("构造时复制 conversion，外部修改不影响拓扑",
          "extra" not in topo.conversion,
          topo.conversion)
    check("projection_meta 返回 projection dict",
          topo.projection_meta() == {"x_scale": 2.0, "x_offset": 10.0})
    check("world_to_screen_x：0→10，100→210，-5→0",
          topo.world_to_screen_x(0.0) == 10.0
          and topo.world_to_screen_x(100.0) == 210.0
          and topo.world_to_screen_x(-5.0) == 0.0)
    check("screen_to_world_x：10→0，210→100，-10→-10",
          topo.screen_to_world_x(10.0) == 0.0
          and topo.screen_to_world_x(210.0) == 100.0
          and topo.screen_to_world_x(-10.0) == -10.0)
    check("世界/屏幕换算互为逆运算",
          abs(topo.screen_to_world_x(
              topo.world_to_screen_x(321.25)) - 321.25) < 1e-9)
    check("surface_y_at 合法平台：世界 100→125（斜坡 100→200）",
          abs(topo.surface_y_at(1, 100.0) - 125.0) < 1e-9
          and abs(topo.surface_y_at(1, 200.0) - 150.0) < 1e-9)
    check("surface_y_at 不存在平台返回 None",
          topo.surface_y_at(99, 100.0) is None)
    check("surface_y_at_screen 屏幕 210→世界 100→125",
          abs(topo.surface_y_at_screen(1, 210.0) - 125.0) < 1e-9)
    check("surface_y_at_screen 不存在平台返回 None",
          topo.surface_y_at_screen(99, 210.0) is None)
    check("无表面数据平台 surface_y_at 返回 0 兜底",
          topo.surface_y_at(2, 100.0) == 0.0)

    bad_scale_zero = MapTopology(conversion={"projection": {
        "x_scale": 0, "x_offset": 10}})
    check("x_scale=0 时双向换算返回 None",
          bad_scale_zero.world_to_screen_x(1) is None
          and bad_scale_zero.screen_to_world_x(1) is None)
    bad_scale_nan = MapTopology(conversion={"projection": {
        "x_scale": float("nan"), "x_offset": 0}})
    check("x_scale 非有限时返回 None",
          bad_scale_nan.world_to_screen_x(1) is None
          and bad_scale_nan.screen_to_world_x(1) is None)
    bad_projection = MapTopology(conversion={"projection": {
        "x_scale": "abc", "x_offset": "def"}})
    check("投影字段非数值时双向换算返回 None",
          bad_projection.world_to_screen_x(1) is None
          and bad_projection.screen_to_world_x(1) is None)
    check("缺 x_scale 键返回 None",
          MapTopology(conversion={"projection": {"x_offset": 0}}
                      ).world_to_screen_x(1) is None)
    check("projection 非 dict 时 projection_meta=None 且换算 None",
          MapTopology(conversion={"projection": "bad"}
                      ).projection_meta() is None
          and MapTopology(conversion={"projection": "bad"}
                          ).world_to_screen_x(1) is None)
    check("缺 conversion 时所有坐标/屏幕表面查询返回 None",
          MapTopology(platforms=[PlatformNode(
              1, 1001, 0, 100, world_y=5.0)]).surface_y_at_screen(1, 10)
          is None)
    check("offset 缺省按 0 处理",
          MapTopology(conversion={"projection": {"x_scale": 3.0}}
                      ).world_to_screen_x(2.0) == 6.0)


# ---------------------------------------------------------------------------
# 6. load_topology 文件加载
# ---------------------------------------------------------------------------
def test_load_topology_file():
    print("\n【6】load_topology：文件加载保留 Stage C 字段")
    payload = {
        "map_name": "文件加载测试",
        "platforms": [
            {"platform_id": 1, "y_band": 1001, "x_min": 10, "x_max": 810,
             "raw_lines": [[0, 100, 400, 200]],
             "world_x_min": 0, "world_x_max": 400, "world_y": 150,
             "world_y_min": 100, "world_y_max": 200,
             "foothold_ids": [11]},
        ],
        "edges": [],
        "conversion": {"map_id": 910002, "projection": {
            "x_scale": 2.0, "x_offset": 10.0}},
    }
    with tempfile.TemporaryDirectory(prefix="verify_topology_model_") as td:
        path = Path(td) / "910002.json"
        path.write_text(json.dumps(payload, ensure_ascii=False),
                        encoding="utf-8")
        topo = load_topology(str(path))
        node = topo.get(1)
        check("文件加载后 active 且无 errors",
              topo.active and not topo.errors, topo.errors)
        check("文件加载保留 raw_lines / 世界字段 / foothold_ids",
              node is not None
              and node.raw_lines == ((0.0, 100.0, 400.0, 200.0),)
              and node.world_y == 150.0 and node.foothold_ids == (11,),
              node)
        check("文件加载保留 conversion 并支持表面换算",
              topo.conversion.get("map_id") == 910002
              and abs(topo.surface_y_at_screen(1, 210.0) - 125.0) < 1e-9)
        check("map_name / source 正确记录",
              topo.map_name == "文件加载测试"
              and topo.source == str(path), (topo.map_name, topo.source))
        missing = load_topology(str(Path(td) / "missing.json"))
        check("文件缺失安全降级为空拓扑并记录 errors",
              not missing.active and any("读取拓扑" in e
                                        for e in missing.errors))


# ---------------------------------------------------------------------------
# 7. 真实拓扑数据完整性
# ---------------------------------------------------------------------------
def test_real_topology_integrity():
    print("\n【7】真实拓扑数据：全部可解析且 Stage C 字段完整")
    files = sorted(glob.glob(str(ROOT / "map_data" / "topologies" / "*.json")))
    check("仓库存在拓扑数据文件", len(files) > 0, len(files))
    bad = []
    total_platforms = 0
    with_raw = 0
    for path in files:
        try:
            raw = json.loads(Path(path).read_text(encoding="utf-8"))
            topo = parse_topology(raw, source=path)
        except Exception as e:                                   # noqa: BLE001
            bad.append((Path(path).name, repr(e)))
            continue
        if topo.errors or not topo.active:
            bad.append((Path(path).name, topo.errors[:2]))
            continue
        for node in topo.platforms:
            total_platforms += 1
            if node.raw_lines:
                with_raw += 1
            if node.world_y is not None and not node.raw_lines:
                bad.append((Path(path).name,
                            f"平台 {node.platform_id} 有 world_y 但无 raw_lines"))
            if node.raw_lines and node.world_bounds() is None:
                bad.append((Path(path).name,
                            f"平台 {node.platform_id} raw_lines 无世界边界"))
    check(f"全部 {len(files)} 个拓扑文件解析成功且无 errors",
          not bad, bad[:3])
    check("真实拓扑带 raw_lines 的平台占绝大多数（>99%）",
          with_raw > 0 and with_raw / max(1, total_platforms) > 0.99,
          (with_raw, total_platforms))
    sample_path = ROOT / "map_data" / "topologies" / "103000201.json"
    if sample_path.exists():
        raw = json.loads(sample_path.read_text(encoding="utf-8"))
        topo = parse_topology(raw)
        found = False
        for node in topo.platforms:
            lines = [seg for seg in node.raw_lines if abs(seg[2] - seg[0]) > 1e-9]
            for x1, y1, x2, y2 in lines:
                mid_x = (x1 + x2) / 2.0
                # 只挑该 x 上唯一命中线段的样本，避免重叠线段按 world_y 选近
                hits = [
                    (a1, b1, a2, b2) for a1, b1, a2, b2 in lines
                    if min(a1, a2) <= mid_x <= max(a1, a2)
                ]
                if len(hits) != 1:
                    continue
                expected = (y1 + y2) / 2.0
                check("真实地图 103000201 斜坡中点表面高度与线性插值一致",
                      abs(node.surface_y_at(mid_x) - expected) < 1e-6,
                      (mid_x, node.surface_y_at(mid_x), expected))
                found = True
                break
            if found:
                break
        if not found:
            check("真实地图 103000201 存在可验证的唯一线段斜坡", False)


def main():
    print("=" * 60)
    print("拓扑模型单元测试（verify_topology_model）")
    test_platform_basics()
    test_surface_edges()
    test_parse_tolerance()
    test_as_dict_roundtrip()
    test_topology_coordinates_and_surface()
    test_load_topology_file()
    test_real_topology_integrity()
    print("-" * 60)
    print(f"通过 {PASS}，失败 {FAIL}（共 {PASS + FAIL} 项检查）")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
