# -*- coding: utf-8 -*-
"""阶段 B 运行时接线单元测试：MapRouteRuntime / SpawnModelRuntime / 主循环接线。

覆盖：
  · MapRouteRuntime：当前图登记、路线缓存隔离（改返回列表不污染缓存）、
    多跳 lazy 展开、plan_to 起点优先级、source_platform_id 幂等解析、
    坏 JSON/缺失图容错、reset 清空；
  · SpawnModelRuntime：多世界平台合并到同一拓扑平台（容量累加）、
    换图重建清空旧观测、观测值裁剪/非法输入忽略、world 模式降级、
    clear/缺失图/非法 mapId 容错；
  · 主循环 AutoMapleStory 的 _current_map_id / _prepare_nav_runtimes /
    _update_spawn_runtime / plan_world_route（仅在缺 Windows 依赖时打桩导入）。

跑法：python -m tools.verify_nav_runtime_wiring
退出码：0=全部通过；1=有失败。
"""

from __future__ import annotations

import importlib
import json
import sys
import tempfile
import types
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.map_topology import parse_topology  # noqa: E402
from src.spawn_model import (  # noqa: E402
    SpawnModelParams, SpawnModelRuntime,
)
from src.world_route import (  # noqa: E402
    MapRouteRuntime, WorldRouteStep,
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


# ── 测试数据 ─────────────────────────────────────────────────────────────
PROJECTION = {
    "x_scale": 1.0, "x_offset": 50.0, "band_px": 3.0,
    "layer_offset": 1000, "minimap_y_scale": 1.0,
    "minimap_y_offset": 0.0,
}


def _portal(type_, to_map, name="p", x=0.0, y=0.0):
    return {"portalName": name, "type": type_, "toMap": to_map,
            "toName": "", "x": x, "y": y}


def _footholds():
    return {
        "1": {"id": 1, "x1": 0, "y1": 0, "x2": 100, "y2": 0,
              "next": 2, "prev": 0},
        "2": {"id": 2, "x1": 100, "y1": 0, "x2": 200, "y2": 0,
              "next": 0, "prev": 1},
        "3": {"id": 3, "x1": 0, "y1": 100, "x2": 100, "y2": 100,
              "next": 4, "prev": 0},
        "4": {"id": 4, "x1": 100, "y1": 100, "x2": 200, "y2": 100,
              "next": 0, "prev": 3},
    }


def _mob(index, x, y, fh, mob_time=10):
    return {"index": index, "id": 1, "x": x, "y": y,
            "footholdId": fh, "mobTime": mob_time, "hidden": False}


def _write_maps(directory: Path):
    minimap = {"height": 200, "canvasHeight": 100, "centerY": 100}
    map_9001 = {
        "mapId": 9001, "mapName": "合成图一",
        "footholds": _footholds(),
        "mobs": [
            _mob(0, 10, 0, 1), _mob(1, 20, 0, 2),
            _mob(2, 10, 100, 3), _mob(3, 20, 100, 4),
        ],
        "minimap": minimap,
        "miniMap": minimap,
        "portals": [
            _portal(2, 9002, "to_b", 50, 0),
            _portal(0, 0, "spawn", 0, 0),
        ],
    }
    map_9002 = {
        "mapId": 9002, "mapName": "合成图二",
        "footholds": _footholds(), "mobs": [],
        "miniMap": minimap,
        "portals": [_portal(2, 9003, "to_c", 60, 0)],
    }
    map_9003 = {
        "mapId": 9003, "mapName": "合成图三",
        "footholds": _footholds(), "mobs": [],
        "miniMap": minimap, "portals": [],
    }
    for mid, data in ((9001, map_9001), (9002, map_9002), (9003, map_9003)):
        (directory / f"{mid}.json").write_text(
            json.dumps(data, ensure_ascii=False), encoding="utf-8")

    # 多世界平台 → 同一拓扑平台：y=0 与 y=20 两个平台，band_px=100 同落 1000 层
    merge_fh = {
        "1": {"id": 1, "x1": 0, "y1": 0, "x2": 100, "y2": 0,
              "next": 0, "prev": 0},
        "2": {"id": 2, "x1": 100, "y1": 20, "x2": 200, "y2": 20,
              "next": 0, "prev": 0},
    }
    map_9004 = {
        "mapId": 9004, "mapName": "合并图",
        "footholds": merge_fh,
        "mobs": [
            _mob(0, 10, 0, 1), _mob(1, 20, 0, 1),
            _mob(2, 10, 20, 2), _mob(3, 20, 20, 2), _mob(4, 30, 20, 2),
        ],
        "miniMap": minimap,
        "portals": [],
    }
    (directory / "9004.json").write_text(
        json.dumps(map_9004, ensure_ascii=False), encoding="utf-8")
    (directory / "9010.json").write_text("{not valid json", encoding="utf-8")
    return minimap


def _topology_9001():
    return parse_topology({
        "platforms": [
            {"platform_id": 5, "y_band": 1016, "x_min": 40, "x_max": 260},
            {"platform_id": 9, "y_band": 1033, "x_min": 40, "x_max": 260},
        ],
        "conversion": {"map_id": 9001, "projection": dict(PROJECTION)},
    })


def _topology_9004(minimap):
    projection = {
        "x_scale": 1.0, "x_offset": 0.0, "band_px": 100.0,
        "layer_offset": 1000, "minimap_y_scale": 1.0,
        "minimap_y_offset": 0.0,
    }
    return parse_topology({
        "platforms": [
            {"platform_id": 5, "y_band": 1000, "x_min": 0, "x_max": 400},
        ],
        "conversion": {"map_id": 9004, "projection": projection},
    })


# ── 【1】MapRouteRuntime ────────────────────────────────────────────────
def test_world_route_runtime(directory: Path):
    print("\n【1】MapRouteRuntime：缓存 / lazy 展开 / 起点优先级 / 容错")
    rt = MapRouteRuntime(maps_dir=str(directory))
    topo = _topology_9001()

    check("非法 mapId 安全返回 0 且 current=None",
          rt.set_current_map("abc") == 0 and rt.current_map is None,
          (rt.current_map,))
    check("合法 mapId 登记当前图并懒加载",
          rt.set_current_map(9001) == 9001
          and rt.summary()["loaded_maps"] == 1
          and rt.planner.portal_count(9001) == 1,
          rt.summary())

    route = rt.find_route(9001, 9003)
    check("多跳路线 9001→9002→9003",
          route is not None and [s.target_map for s in route] == [9002, 9003],
          [s.to_dict() for s in route] if route else None)
    check("多跳只展开到中间图（目标图不读盘）",
          rt.summary()["loaded_maps"] == 2, rt.summary())
    route.pop()
    again = rt.find_route(9001, 9003)
    check("返回列表是缓存副本（外部修改不污染缓存）",
          again is not None and len(again) == 2,
          None if again is None else len(again))
    first = rt.next_step(9001, 9003)
    check("next_step 取第一跳", first is not None and first.target_map == 9002)

    step = rt.plan_to(topo, 9003)
    check("plan_to 首选拓扑 conversion.map_id 作为起点并解析平台",
          step is not None and step.source_map == 9001
          and step.target_map == 9002 and step.source_platform_id == 5,
          step.to_dict() if step else None)
    rt.set_current_map(9002)
    step_conv = rt.plan_to(topo, 9003)
    check("拓扑 map_id 优先于 current_map",
          step_conv is not None and step_conv.source_map == 9001
          and step_conv.target_map == 9002,
          step_conv.to_dict() if step_conv else None)
    step_explicit = rt.plan_to(topo, 9003, start_map=9002)
    check("显式 start_map 优先于拓扑 map_id",
          step_explicit is not None and step_explicit.source_map == 9002
          and step_explicit.target_map == 9003,
          step_explicit.to_dict() if step_explicit else None)
    step_none_topo = rt.plan_to(None, 9003)
    check("无拓扑时用 current_map 且 platform_id 保持 None",
          step_none_topo is not None
          and step_none_topo.source_map == 9002
          and step_none_topo.target_map == 9003
          and step_none_topo.source_platform_id is None,
          step_none_topo.to_dict() if step_none_topo else None)
    check("同图路线为空 → plan_to 返回 None",
          rt.plan_to(topo, 9002, start_map=9002) is None)
    check("不可达目标返回 None",
          rt.plan_to(topo, 999999) is None)

    raw = WorldRouteStep(source_map=9001, target_map=9002,
                         portal_name="x", portal_x=50.0, portal_y=0.0,
                         source_platform_id=99)
    check("已带 source_platform_id 的步骤原样返回",
          rt.resolve_step_platform(topo, raw) is raw)
    check("topology 为 None 时步骤原样返回",
          rt.resolve_step_platform(None, first) is first)
    unresolved = WorldRouteStep(source_map=9001, target_map=9002,
                                portal_name="x", portal_x=999.0,
                                portal_y=2.0)
    check("门坐标落不到拓扑平台时保持 source_platform_id=None",
          rt.resolve_step_platform(topo, unresolved).source_platform_id
          is None)

    before = len(rt.errors)
    bad1 = rt.get_map_record(9010)
    bad2 = rt.get_map_record(9010)
    check("坏 JSON 返回 None 且只记一次错误",
          bad1 is None and bad2 is None and len(rt.errors) == before + 1,
          rt.errors)
    check("缺失地图 JSON 返回 None 不抛异常",
          rt.get_map_record(9999) is None)

    rt.reset()
    check("reset 清空懒加载/路线缓存/错误",
          rt.summary()["loaded_maps"] == 0
          and rt.summary()["cached_routes"] == 0
          and rt.errors == [],
          rt.summary())
    check("reset 后可重新寻路",
          rt.find_route(9001, 9002) is not None)


# ── 【2】SpawnModelRuntime ───────────────────────────────────────────────
def test_spawn_runtime(directory: Path, minimap):
    print("\n【2】SpawnModelRuntime：合并平台 / 换图重建 / 观测裁剪 / 降级")
    topo9001 = _topology_9001()
    topo9004 = _topology_9004(minimap)
    runtime = SpawnModelRuntime(maps_dir=str(directory),
                                params=SpawnModelParams(enabled=True))

    check("未加载时无模型、预测为空、summary 形状稳定",
          runtime.has_model is False
          and runtime.predicted_topology_counts() == {}
          and runtime.predicted_total() == 0.0
          and runtime.summary()["mode"] == ""
          and runtime.summary()["map_id"] is None,
          runtime.summary())

    summary = runtime.load_map(9004, topo9004)
    check("两个世界平台合并到同一拓扑平台（容量累加 2+3=5）",
          summary is not None and summary["mode"] == "topology"
          and summary["platforms"] == 1 and summary["capacity_total"] == 5
          and summary["spawn_points"] == 5
          and summary["mapped_platforms"] == 2
          and set(runtime.platform_mapping.keys()) == {1, 2}
          and set(runtime.platform_mapping.values()) == {5},
          (summary, runtime.platform_mapping))
    check("合并平台未观察时按容量先验 5 只",
          abs(runtime.predicted_topology_counts(0.0).get(5, -1) - 5.0) < 1e-9,
          runtime.predicted_topology_counts(0.0))
    runtime.update(0.0, {5: 99})
    check("观测值按容量裁剪（99→5）",
          abs(runtime.predicted_topology_counts(0.0).get(5, -1) - 5.0) < 1e-9,
          runtime.predicted_topology_counts(0.0))
    runtime.update(1.0, {5: -3})
    check("负观测裁剪为 0",
          abs(runtime.predicted_topology_counts(1.0).get(5, -1) - 0.0) < 1e-9,
          runtime.predicted_topology_counts(1.0))
    runtime.update(2.0, {"5": "bad", 99: 3})
    pred_after_bad = runtime.predicted_topology_counts(2.0).get(5, -1)
    check("非法观测值/未知平台被忽略且不影响其他平台",
          0.0 < pred_after_bad < 5.0 and set(
              runtime.predicted_topology_counts(2.0).keys()) == {5},
          runtime.predicted_topology_counts(2.0))
    check("target_x 可按拓扑平台 id 返回世界目标点",
          runtime.target_x(5) is not None, runtime.target_x(5))

    summary2 = runtime.load_map(9001, topo9001)
    check("换图重建模型并清空旧观测（seen_platforms=0）",
          summary2 is not None and summary2["map_id"] == 9001
          and summary2["mode"] == "topology"
          and summary2["seen_platforms"] == 0
          and summary2["platforms"] == 2
          and runtime.map_id == 9001,
          summary2)
    check("新图平台按拓扑 id 输出预测",
          set(runtime.predicted_topology_counts(0.0).keys()) == {5, 9},
          runtime.predicted_topology_counts(0.0))

    runtime.clear()
    check("clear 重置 map_id/model/mode/mapping 与预测",
          runtime.has_model is False and runtime.map_id is None
          and runtime.platform_mode == "" and runtime.platform_mapping == {}
          and runtime.predicted_topology_counts() == {}
          and runtime.target_x(5) is None)

    errors_before = len(runtime.errors)
    check("非法 mapId 返回 None 并记录错误",
          runtime.load_map("abc", topo9001) is None
          and runtime.load_map(None, topo9001) is None
          and len(runtime.errors) == errors_before + 2,
          runtime.errors)
    runtime.load_map(9001, topo9001)
    check("缺失地图 JSON 返回 None 且清空旧模型",
          runtime.load_map(9999, topo9001) is None
          and runtime.has_model is False,
          runtime.errors)

    world = SpawnModelRuntime(maps_dir=str(directory),
                              params=SpawnModelParams(enabled=True))
    world_summary = world.load_map(9004, None)
    check("无拓扑时退回 world 模式",
          world_summary is not None and world_summary["mode"] == "world"
          and world_summary["platforms"] == 2
          and world_summary["mapped_platforms"] == 0,
          world_summary)
    check("world 模式不输出拓扑预测/target_x",
          world.predicted_topology_counts(0.0) == {}
          and world.target_x(1) is None)
    total_before = world.predicted_total(0.0)
    world.update(0.0, {1: 0})
    check("world 模式忽略拓扑观测",
          abs(world.predicted_total(0.0) - total_before) < 1e-9,
          (total_before, world.predicted_total(0.0)))


# ── 【3】主循环运行时接线 ───────────────────────────────────────────────
def _import_main():
    """Linux 上缺 pywintypes/win32gui/mss 时打桩导入 src.main。"""
    for name in ("pywintypes", "win32gui", "win32con", "win32api",
                 "win32ui", "mss"):
        if name in sys.modules:
            continue
        try:
            importlib.import_module(name)
        except Exception:                                        # noqa: BLE001
            mod = types.ModuleType(name)
            if name == "pywintypes":
                mod.error = Exception
            else:
                mod.__getattr__ = lambda attr: (lambda *a, **k: None)
            sys.modules[name] = mod
    import src.main as main_mod
    return main_mod


def _fake_main(cls, **attrs):
    obj = object.__new__(cls)
    for key, value in attrs.items():
        setattr(obj, key, value)
    return obj


def test_main_wiring(directory: Path):
    print("\n【3】主循环 AutoMapleStory：运行时接线方法")
    main_mod = _import_main()
    cls = main_mod.AutoMapleStory
    topo9001 = _topology_9001()

    # _current_map_id：索引键 > conversion.map_id > 文件名
    fake = _fake_main(
        cls,
        topology_manager=SimpleNamespace(current="9001"),
        fsm=SimpleNamespace(topology=topo9001))
    check("_current_map_id 优先拓扑索引键",
          cls._current_map_id(fake) == 9001, cls._current_map_id(fake))
    fake.topology_manager = SimpleNamespace(current="alpha_map")
    check("非数字索引回退 conversion.map_id",
          cls._current_map_id(fake) == 9001, cls._current_map_id(fake))
    fake.fsm.topology = SimpleNamespace(
        conversion={"map_id": "oops"}, source="/tmp/9004.json")
    check("conversion 无效回退文件名中的数字",
          cls._current_map_id(fake) == 9004, cls._current_map_id(fake))
    fake.fsm.topology = SimpleNamespace(conversion={}, source="map_name.json")
    check("都取不到数字时返回 None",
          cls._current_map_id(fake) is None, cls._current_map_id(fake))

    # _prepare_nav_runtimes：启动/换图加载模型 + 登记当前图 + 清预测
    runtime = SpawnModelRuntime(maps_dir=str(directory),
                                params=SpawnModelParams(enabled=True))
    world_route = MapRouteRuntime(maps_dir=str(directory))
    fake = _fake_main(
        cls,
        topology_manager=SimpleNamespace(current="9001"),
        spawn_model=runtime, world_route=world_route,
        fsm=SimpleNamespace(topology=topo9001, spawn_predictions={5: 3.0}))
    cls._prepare_nav_runtimes(fake, topo9001)
    summary = runtime.summary()
    check("_prepare_nav_runtimes 加载拓扑模式刷新点模型",
          runtime.has_model and summary["map_id"] == 9001
          and summary["mode"] == "topology",
          summary)
    check("_prepare_nav_runtimes 登记当前图并收录可见跨图门",
          world_route.current_map == 9001
          and world_route.planner.portal_count(9001) == 1,
          world_route.summary())
    check("_prepare_nav_runtimes 清空 FSM 旧预测",
          fake.fsm.spawn_predictions == {}, fake.fsm.spawn_predictions)

    no_id_topo = parse_topology({
        "platforms": [{"platform_id": 1, "y_band": 1001,
                       "x_min": 0, "x_max": 100}],
    })
    no_id_runtime = SpawnModelRuntime(maps_dir=str(directory),
                                      params=SpawnModelParams(enabled=True))
    no_id_route = MapRouteRuntime(maps_dir=str(directory))
    fake2 = _fake_main(
        cls,
        topology_manager=SimpleNamespace(current=""),
        spawn_model=no_id_runtime, world_route=no_id_route,
        fsm=SimpleNamespace(topology=no_id_topo, spawn_predictions={1: 1.0}))
    cls._prepare_nav_runtimes(fake2, no_id_topo)
    check("无数字 mapId：不加载模型、不登记门、仍清空旧预测",
          no_id_runtime.has_model is False
          and no_id_route.current_map is None
          and fake2.fsm.spawn_predictions == {},
          (no_id_runtime.summary(), no_id_route.summary()))

    # _update_spawn_runtime：观测喂给模型，预测写回 FSM
    runtime = SpawnModelRuntime(maps_dir=str(directory),
                                params=SpawnModelParams(enabled=True))
    runtime.load_map(9001, topo9001)
    player = SimpleNamespace(center=(150, 100), bottom_center=(150, 200))
    fake3 = _fake_main(
        cls,
        spawn_model=runtime,
        fsm=SimpleNamespace(topology=topo9001, spawn_predictions={}),
        layer_band=1016, monster_targets=[])
    cls._update_spawn_runtime(fake3, 5.0, player, 1366)
    preds = fake3.fsm.spawn_predictions
    check("当前平台观测（0 只）写入模型并清空该平台预测",
          abs(preds.get(5, -1)) < 1e-9, preds)
    check("离屏平台保持容量先验",
          abs(preds.get(9, -1) - 2.0) < 1e-9, preds)
    check("观测后模型记录已见平台",
          runtime.summary(5.0)["seen_platforms"] == 1,
          runtime.summary(5.0))

    cls._update_spawn_runtime(fake3, 6.0, None, 1366)
    check("player=None 时不崩且预测仍可用",
          set(fake3.fsm.spawn_predictions.keys()) == {5, 9},
          fake3.fsm.spawn_predictions)

    fake4 = _fake_main(
        cls,
        spawn_model=runtime,
        fsm=SimpleNamespace(topology=SimpleNamespace(active=False),
                            spawn_predictions={}),
        layer_band=1016, monster_targets=[])
    cls._update_spawn_runtime(fake4, 7.0, player, 1366)
    check("拓扑未激活时不喂观测但刷新预测",
          set(fake4.fsm.spawn_predictions.keys()) == {5, 9},
          fake4.fsm.spawn_predictions)

    fake5 = _fake_main(
        cls,
        spawn_model=None,
        fsm=SimpleNamespace(spawn_predictions={1: 2.0}))
    cls._update_spawn_runtime(fake5, 8.0, player, 1366)
    check("未启用运行时清掉残留预测",
          fake5.fsm.spawn_predictions == {}, fake5.fsm.spawn_predictions)
    cleared = SpawnModelRuntime(maps_dir=str(directory))
    fake6 = _fake_main(
        cls,
        spawn_model=cleared,
        fsm=SimpleNamespace(spawn_predictions={1: 2.0}))
    cls._update_spawn_runtime(fake6, 8.0, player, 1366)
    check("模型未加载时清掉残留预测",
          fake6.fsm.spawn_predictions == {}, fake6.fsm.spawn_predictions)

    # plan_world_route：返回补好 source_platform_id 的下一步 dict
    world_route = MapRouteRuntime(maps_dir=str(directory))
    world_route.set_current_map(9001)
    fake7 = _fake_main(cls, world_route=world_route,
                       fsm=SimpleNamespace(topology=topo9001))
    result = cls.plan_world_route(fake7, 9003)
    check("plan_world_route 返回第一跳 dict 且带 source_platform_id",
          isinstance(result, dict) and result.get("source_map") == 9001
          and result.get("target_map") == 9002
          and result.get("source_platform_id") == 5,
          result)
    check("plan_world_route 不可达返回 None",
          cls.plan_world_route(fake7, 999999) is None)
    fake8 = _fake_main(cls, world_route=None,
                       fsm=SimpleNamespace(topology=topo9001))
    check("plan_world_route 未启用返回 None",
          cls.plan_world_route(fake8, 9002) is None)


def main():
    print("=" * 60)
    print("阶段 B 运行时接线单元测试（nav_runtime_wiring）")
    with tempfile.TemporaryDirectory(prefix="verify_nav_wiring_") as td:
        directory = Path(td)
        minimap = _write_maps(directory)
        test_world_route_runtime(directory)
        test_spawn_runtime(directory, minimap)
        test_main_wiring(directory)
    print("-" * 60)
    print(f"通过 {PASS}，失败 {FAIL}（共 {PASS + FAIL} 项检查）")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
