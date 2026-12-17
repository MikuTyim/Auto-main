#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""刷新点模型（spawn_model）离线自检。

覆盖：
  · platforms_from_footholds：可站立段串链 + 同层合并，foothold 归平台；
  · 刷新点容量/重生周期：mobTime>0 用 WZ 秒、0/空用 default、<0 一次性、
    hidden 默认忽略；
  · update/expected：可见平台视觉校准优先、离屏按 1-exp(-dt/tau) 补满、
    未见过按 unseen_fill 先验、时钟回拨不倒退；
  · reset / summary / revision。

跑法：python -m tools.verify_spawn_model
退出码：0=全部通过；1=有失败。
"""
from __future__ import annotations

import json
import math
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.map_topology import parse_topology  # noqa: E402
from src.spawn_model import (  # noqa: E402
    PlatformSpawnModel, SpawnModelParams, SpawnModelRuntime,
    map_platforms_to_topology, platforms_from_footholds,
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


def _footholds():
    # 两个平台：平台 1（fh 1,2 在 y~0）、平台 2（fh 3,4 在 y~100）
    return {
        "1": {"id": 1, "x1": 0, "y1": 0, "x2": 100, "y2": 0, "next": 2, "prev": 0},
        "2": {"id": 2, "x1": 100, "y1": 0, "x2": 200, "y2": 0, "next": 0, "prev": 1},
        "3": {"id": 3, "x1": 0, "y1": 100, "x2": 100, "y2": 100, "next": 4, "prev": 0},
        "4": {"id": 4, "x1": 100, "y1": 100, "x2": 200, "y2": 100, "next": 0, "prev": 3},
    }


def _mob(index, x, y, fh, mob_time=0, hidden=False, mob_id=1):
    return {"index": index, "id": mob_id, "x": x, "y": y,
            "footholdId": fh, "mobTime": mob_time, "hidden": hidden}


def test_platforms_from_footholds():
    print("\n【1】platforms_from_footholds：串链 + 同层合并")
    platforms = platforms_from_footholds(_footholds())
    check("两个平台（y 相差 100）",
          len(platforms) == 2, platforms)
    check("平台 1 含 foothold 1,2",
          set(platforms[0]["foothold_ids"]) == {1, 2},
          platforms[0]["foothold_ids"])
    check("平台 2 含 foothold 3,4",
          set(platforms[1]["foothold_ids"]) == {3, 4},
          platforms[1]["foothold_ids"])
    check("x 区间正确",
          platforms[0]["x1"] == 0 and platforms[0]["x2"] == 200,
          platforms[0])


def test_capacity_and_tau():
    print("\n【2】刷新点容量与重生周期")
    platforms = platforms_from_footholds(_footholds())
    mobs = [
        _mob(0, 10, 0, 1, mob_time=10),     # 平台1：WZ 10s
        _mob(1, 20, 0, 2, mob_time=0),      # 平台1：default 7s
        _mob(2, 30, 0, 1, mob_time=-1),     # 平台1：一次性（不计容量）
        _mob(3, 40, 0, 2, mob_time=0, hidden=True),  # 平台1：隐藏默认忽略
        _mob(4, 10, 100, 3, mob_time=5),    # 平台2：WZ 5s
        _mob(5, 20, 100, 4, mob_time=5),    # 平台2：WZ 5s
    ]
    model = PlatformSpawnModel(platforms, mobs)
    check("平台1 容量 2（-1 一次性与 hidden 不计）",
          model.capacity(platforms[0]["id"]) == 2,
          model.capacity(platforms[0]["id"]))
    check("平台2 容量 2",
          model.capacity(platforms[1]["id"]) == 2,
          model.capacity(platforms[1]["id"]))
    check("平台1 tau = (10+7)/2 = 8.5",
          abs(model.respawn_s(platforms[0]["id"]) - 8.5) < 1e-9,
          model.respawn_s(platforms[0]["id"]))
    check("平台2 tau = 5",
          abs(model.respawn_s(platforms[1]["id"]) - 5.0) < 1e-9,
          model.respawn_s(platforms[1]["id"]))
    check("总容量 4", model.capacity_total() == 4, model.capacity_total())
    check("刷新点总数（含一次性、不含 hidden）",
          model.spawn_count() == 5, model.spawn_count())


def test_prediction():
    print("\n【3】预测：视觉校准优先 / 离屏指数补满 / 未见先验 / 回拨")
    platforms = platforms_from_footholds(_footholds())
    p1, p2 = platforms[0]["id"], platforms[1]["id"]
    mobs = [
        _mob(0, 10, 0, 1, mob_time=10), _mob(1, 20, 0, 2, mob_time=10),
        _mob(2, 10, 100, 3, mob_time=10), _mob(3, 20, 100, 4, mob_time=10),
    ]
    model = PlatformSpawnModel(platforms, mobs)
    check("未见过按 unseen_fill=1 满容量先验",
          abs(model.expected(p1) - 2.0) < 1e-9
          and abs(model.expected(p2) - 2.0) < 1e-9,
          (model.expected(p1), model.expected(p2)))

    model.update(0.0, {p1: 0})   # 站在 p1，看到 0 只
    check("可见平台视觉校准为 0", abs(model.expected(p1) - 0.0) < 1e-9)
    check("离屏平台 p2 仍是满容量先验",
          abs(model.expected(p2) - 2.0) < 1e-9, model.expected(p2))

    # p1 离屏 10s：按 tau=10 从 0 补满 missing=2 → 2*(1-exp(-1))
    model.update(10.0, {})
    want = 2.0 * (1.0 - math.exp(-1.0))
    check("离屏 10s 指数补满（1-exp(-dt/tau)）",
          abs(model.expected(p1) - want) < 1e-6,
          (model.expected(p1), want))

    # 再校准：p1 看到 1 只 → alive 立即变 1
    rev = model.revision
    model.update(12.0, {p1: 1})
    check("视觉校准覆盖预测", abs(model.expected(p1) - 1.0) < 1e-9)
    check("观测变化使 revision 自增", model.revision > rev, model.revision)

    # 时钟回拨：不倒退估计值
    before = model.expected(p1)
    model.update(8.0, {})
    check("时钟回拨不倒退", abs(model.expected(p1) - before) < 1e-9,
          (model.expected(p1), before))

    # forecast 是 expected 的别名
    check("forecast 与 expected 一致",
          abs(model.forecast(p2, 100.0) - model.expected(p2, 100.0)) < 1e-9)


def test_reset_and_summary():
    print("\n【4】reset / summary")
    platforms = platforms_from_footholds(_footholds())
    p1, p2 = platforms[0]["id"], platforms[1]["id"]
    mobs = [_mob(0, 10, 0, 1, mob_time=10), _mob(1, 20, 0, 2, mob_time=10),
            _mob(2, 10, 100, 3, mob_time=10)]
    model = PlatformSpawnModel(platforms, mobs)
    model.update(0.0, {p1: 1, p2: 1})
    snap = model.summary()
    check("summary 形状与字段",
          snap["platforms"] == 2 and snap["seen_platforms"] == 2
          and snap["capacity_total"] == 3, snap)
    model.reset()
    check("reset 后未见平台归零",
          model.is_seen(p1) is False and model.is_seen(p2) is False)
    check("params.from_cfg 默认关",
          SpawnModelParams.from_cfg({}).enabled is False)
    check("params.from_cfg 能覆盖 default_respawn_s",
          abs(SpawnModelParams.from_cfg(
              {"default_respawn_s": 3.0}).default_respawn_s - 3.0) < 1e-9)


def test_runtime(temp_dir):
    print("\n【5】SpawnModelRuntime：换图加载 / 拓扑平台映射 / 观测与预测")
    maps_dir = Path(temp_dir)
    mobs = [
        _mob(0, 10, 0, 1, mob_time=10), _mob(1, 20, 0, 2, mob_time=10),
        _mob(2, 10, 100, 3, mob_time=10), _mob(3, 20, 100, 4, mob_time=10),
    ]
    (maps_dir / "9001.json").write_text(json.dumps({
        "mapId": 9001, "mapName": "合成测试图",
        "footholds": _footholds(), "mobs": mobs,
        "miniMap": {"height": 200, "canvasHeight": 100, "centerY": 100},
    }, ensure_ascii=False), encoding="utf-8")
    projection = {
        "x_scale": 1.0, "x_offset": 50.0, "band_px": 3.0,
        "layer_offset": 1000, "minimap_y_scale": 1.0,
        "minimap_y_offset": 0.0,
    }
    topology = parse_topology({
        "platforms": [
            {"platform_id": 5, "y_band": 1016, "x_min": 40, "x_max": 260},
            {"platform_id": 9, "y_band": 1033, "x_min": 40, "x_max": 260},
        ],
        "conversion": {"map_id": 9001, "projection": projection},
    })
    spawn_platforms = platforms_from_footholds(_footholds())
    mapping = map_platforms_to_topology(
        spawn_platforms, topology, projection,
        {"height": 200, "canvasHeight": 100, "centerY": 100})
    check("世界平台映射到拓扑 platform_id",
          set(mapping.values()) == {5, 9} and len(mapping) == 2, mapping)
    check("缺投影时映射安全为空",
          map_platforms_to_topology(spawn_platforms, topology, None, {}) == {})

    runtime = SpawnModelRuntime(maps_dir=str(maps_dir),
                                params=SpawnModelParams(enabled=True))
    summary = runtime.load_map(9001, topology)
    check("load_map 走拓扑模式且主键=拓扑平台 id",
          summary is not None and summary["mode"] == "topology"
          and sorted(runtime.model.platform_ids()) == [5, 9]
          and summary["spawn_points"] == 4,
          summary)
    check("未观察平台按容量先验（4 只）",
          abs(runtime.predicted_total(0.0) - 4.0) < 1e-9,
          runtime.predicted_total(0.0))
    runtime.update(0.0, {5: 0})
    predicted = runtime.predicted_topology_counts(0.0)
    check("观测平台被视觉校准为 0，离屏平台保持 2",
          abs(predicted.get(5, -1) - 0.0) < 1e-9
          and abs(predicted.get(9, -1) - 2.0) < 1e-9,
          predicted)
    check("target_x 可按拓扑平台 id 查到世界目标点",
          runtime.target_x(5) is not None, runtime.target_x(5))
    runtime.update(10.0, {})
    check("离屏平台按时间预测补满（10s / tau=10）",
          abs(runtime.predicted_topology_counts(10.0).get(5, -1)
              - 2.0 * (1.0 - math.exp(-1.0))) < 1e-6,
          runtime.predicted_topology_counts(10.0))

    world_only = SpawnModelRuntime(maps_dir=str(maps_dir),
                                   params=SpawnModelParams(enabled=True))
    world_summary = world_only.load_map(9001, None)
    check("无拓扑时退回 world 模式且不输出拓扑预测",
          world_summary["mode"] == "world"
          and world_only.predicted_topology_counts(0.0) == {},
          world_summary)
    check("缺失地图 JSON 返回 None 并记录错误",
          runtime.load_map(9999, topology) is None and runtime.errors,
          runtime.errors[-1] if runtime.errors else None)


def main():
    print("=" * 60)
    print("刷新点模型自检（spawn_model）")
    test_platforms_from_footholds()
    test_capacity_and_tau()
    test_prediction()
    test_reset_and_summary()
    with tempfile.TemporaryDirectory(prefix="verify_spawn_model_") as td:
        test_runtime(td)
    print("-" * 60)
    print(f"通过 {PASS}，失败 {FAIL}（共 {PASS + FAIL} 项检查）")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
