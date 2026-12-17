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

import math
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.spawn_model import (  # noqa: E402
    PlatformSpawnModel, SpawnModelParams, platforms_from_footholds,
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


def main():
    print("=" * 60)
    print("刷新点模型自检（spawn_model）")
    test_platforms_from_footholds()
    test_capacity_and_tau()
    test_prediction()
    test_reset_and_summary()
    print("-" * 60)
    print(f"通过 {PASS}，失败 {FAIL}（共 {PASS + FAIL} 项检查）")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
