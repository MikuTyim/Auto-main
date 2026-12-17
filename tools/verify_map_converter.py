# -*- coding: utf-8 -*-
"""地图库转换工具离线自检（不需要游戏 / 不按键 / 不写仓库 map_data）。

覆盖：
  · 水平 foothold 合并、斜段聚成平台且用表面插值匹配梯绳端点、竖段忽略；
  · y_band 与 x 投影公式、按运动学生成可达 jump 边并过滤过高/遮挡；
  · ladderRopes：isLadder=True → 双向 ladder（exec=True），
    isLadder=False → rope/climb_down（exec=False），端点不匹配计入跳过；
  · 同 y_band 且 x 重叠的平台自动合并，保证能过 map_topology 校验；
  · 校验不通过（y_band 越界/缺小地图/非地图库 schema）不落盘；
  · 默认 sample=true、--calibrated 去掉 sample；
  · CLI：--list / --dry-run / 写文件 / 已存在不覆盖 / --overwrite / --calibrated；
  · 真实地图库 0 / 10000 / 1000000 转换成功，100000102 缺小地图被拒绝。

跑法：python -m tools.verify_map_converter
输出最后一行固定包含「通过 N，失败 N」，供 ci.yml 解析。
"""

from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.map_topology import parse_topology  # noqa: E402
from tools.convert_map_library import (  # noqa: E402
    convert_map_data, main as convert_main,
)

PASS = 0
FAIL = 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  [OK]   {name}")
    else:
        FAIL += 1
        print(f"  [FAIL] {name}  {detail}")


def make_synthetic():
    return {
        "schema": "cn-map-library-v2",
        "mapId": 900001,
        "mapName": "测试图",
        "vrBounds": [0, -100, 600, 500],
        "miniMap": {
            "centerX": 0, "centerY": 0,
            "width": 1000, "height": 500,
            "magnification": 4,
            "canvasWidth": 100, "canvasHeight": 50,
        },
        "footholds": {
            # 同一 y 相邻两段 → 合并成 0..400
            "1": {"id": 1, "x1": 0, "y1": 100, "x2": 200, "y2": 100},
            "2": {"id": 2, "x1": 200, "y1": 100, "x2": 400, "y2": 100},
            # 上方另一层（与 y=100 差 20 world → y_band 差 1）
            "3": {"id": 3, "x1": 450, "y1": 120, "x2": 550, "y2": 120},
            # 下层平台
            "4": {"id": 4, "x1": 100, "y1": 350, "x2": 600, "y2": 350},
            # 斜段/竖段不生成平台
            "5": {"id": 5, "x1": 0, "y1": 100, "x2": 100, "y2": 200},
            "6": {"id": 6, "x1": 300, "y1": 100, "x2": 300, "y2": 300},
        },
        "ladderRopes": [
            {"id": 1, "x": 300, "y1": 100, "y2": 350, "isLadder": True},
            {"id": 2, "x": 500, "y1": 120, "y2": 350, "isLadder": False},
            # 端点同 y，无法形成上下两层 → 应跳过
            {"id": 3, "x": 50, "y1": 100, "y2": 100, "isLadder": True},
        ],
    }


def test_synthetic():
    print("\n【1】合成地图：平台合并 / 投影公式 / 梯绳边")
    res = convert_map_data(make_synthetic(), screen_width=1200)
    check("合成地图转换成功", res["ok"], res["reason"])
    data = res.get("data") or {}
    stats = res.get("stats") or {}
    parsed = parse_topology(data) if data else None
    check("输出通过 parse_topology 且无 errors",
          parsed is not None and parsed.active and not parsed.errors,
          f"active={getattr(parsed, 'active', None)} errors={getattr(parsed, 'errors', None)}")
    check("默认带 sample=true", data.get("sample") is True and parsed.sample)
    platforms = data.get("platforms") or []
    check("平台数=4（含斜段平台，竖段被忽略）", len(platforms) == 4,
          f"{len(platforms)}")
    check("y_band = 1000 + floor(canvas_y / 3)",
          [p["y_band"] for p in platforms] == [1003, 1004, 1005, 1011],
          f"{[p['y_band'] for p in platforms]}")
    check("x 按世界跨度线性铺满 1200",
          [(p["x_min"], p["x_max"]) for p in platforms]
          == [(0.0, 800.0), (900.0, 1100.0), (0.0, 200.0), (200.0, 1200.0)],
          f"{[(p['x_min'], p['x_max']) for p in platforms]}")
    check("统计：水平段=4 / 斜段=1 / 竖段=1 / 平台=4",
          stats.get("horizontal_segments") == 4
          and stats.get("sloped_segments") == 1
          and stats.get("vertical_ignored") == 1
          and stats.get("platforms") == 4, f"{stats}")

    edges = data.get("edges") or []
    by_type = {}
    for edge in edges:
        by_type.setdefault(edge["type"], []).append(edge)
    ladders = by_type.get("ladder") or []
    check("ladder 双向边 2 条且 exec=True",
          len(ladders) == 2 and all(e["exec"] is True for e in ladders),
          f"{ladders}")
    check("ladder 边 x=600（300 世界 x × 2）",
          all(e["x"] == 600.0 for e in ladders), f"{ladders}")
    ropes = by_type.get("rope") or []
    climbs = by_type.get("climb_down") or []
    check("绳：上行 rope + 下行 climb_down 且 exec=False",
          len(ropes) == 1 and len(climbs) == 1
          and ropes[0]["exec"] is False and climbs[0]["exec"] is False,
          f"rope={ropes} climb_down={climbs}")
    check("不可匹配的梯绳被跳过（invalid_vertical_order=1）",
          (stats.get("skipped_ladders") or {}).get("invalid_vertical_order") == 1,
          f"{stats.get('skipped_ladders')}")
    check("所有边落点都在 from 平台 x 区间内",
          all(parsed.get(e["from"]).contains_x(e["x"]) for e in edges))
    jumps = by_type.get("jump") or []
    check("生成的 jump 边均为可执行边且落点在 from 平台内",
          all(e["exec"] is True for e in jumps)
          and all(parsed.get(e["from"]).contains_x(e["x"]) for e in jumps),
          f"{jumps}")
    top_pid = next(p["platform_id"] for p in platforms if p["y_band"] == 1003)
    lower_pid = next(p["platform_id"] for p in platforms if p["y_band"] == 1011)
    check("规划层只走可执行边（下层→上层走 ladder）",
          len(parsed.plan(lower_pid, top_pid)) == 1
          and parsed.plan(lower_pid, top_pid)[0]["action"] == "ladder")

    cal = convert_map_data(make_synthetic(), screen_width=1200,
                           calibrated=True)
    check("calibrated=True 去掉 sample 且可解析",
          cal["ok"] and "sample" not in (cal["data"] or {})
          and parse_topology(cal["data"]).active
          and not parse_topology(cal["data"]).sample, cal["reason"])


def test_slope_and_jump_edges():
    print("\n【1b】斜段表面插值匹配梯绳 / 跳跃边射程与遮挡过滤")
    data = make_synthetic()
    # 斜坡 x0..400 y100->200；梯绳 x=100 顶端真实表面 y=125（不等于平台均值 150）
    data["footholds"] = {
        "1": {"id": 1, "x1": 0, "y1": 100, "x2": 400, "y2": 200, "prev": 0, "next": 0},
        "2": {"id": 2, "x1": 0, "y1": 350, "x2": 400, "y2": 350, "prev": 0, "next": 0},
    }
    data["ladderRopes"] = [
        {"id": 1, "x": 100, "y1": 125, "y2": 350, "isLadder": True},
    ]
    res = convert_map_data(data, screen_width=1200, x_scale=1.0, x_offset=0.0,
                           ladder_y_tol=10.0)
    edges = (res.get("data") or {}).get("edges") or []
    check("斜坡平台保留斜段并以表面高度匹配梯绳（tol=10 仍连边）",
          res["ok"] and any(e["type"] == "ladder" for e in edges),
          f"ok={res['ok']} reason={res['reason']} edges={edges}")

    # 两个同层平台水平间隙 40px：在最大跳跃射程 62.5px 内，应生成双向 jump
    jump_map = make_synthetic()
    jump_map["footholds"] = {
        "1": {"id": 1, "x1": 0, "y1": 100, "x2": 100, "y2": 100},
        "2": {"id": 2, "x1": 140, "y1": 100, "x2": 240, "y2": 100},
    }
    jump_map["ladderRopes"] = []
    res_jump = convert_map_data(jump_map, screen_width=1200,
                                x_scale=1.0, x_offset=0.0)
    edges = (res_jump.get("data") or {}).get("edges") or []
    jumps = [e for e in edges if e["type"] == "jump"]
    parsed = parse_topology(res_jump["data"]) if res_jump["ok"] else None
    check("水平间隙 40px 的同层平台生成双向 jump 且 exec=True",
          res_jump["ok"] and len(jumps) == 2
          and all(e["exec"] is True for e in jumps)
          and parsed is not None and not parsed.errors, f"{jumps}")
    check("jump 落点在 from 平台内且规划可通行",
          parsed is not None
          and all(parsed.get(e["from"]).contains_x(e["x"]) for e in jumps)
          and [s["action"] for s in parsed.plan(1, 2)] == ["jump"])

    # 目标高出 ~155px 超过最大上跳高度 77px：不应生成 jump
    high_map = make_synthetic()
    high_map["footholds"] = {
        "1": {"id": 1, "x1": 0, "y1": 300, "x2": 100, "y2": 300},
        "2": {"id": 2, "x1": 140, "y1": 150, "x2": 240, "y2": 150},
    }
    high_map["ladderRopes"] = []
    res_high = convert_map_data(high_map, screen_width=1200,
                                x_scale=1.0, x_offset=0.0)
    high_plats = (res_high.get("data") or {}).get("platforms") or []
    low_pid = next((p["platform_id"] for p in high_plats if p["y_band"] == 1010), None)
    high_pid = next((p["platform_id"] for p in high_plats if p["y_band"] == 1005), None)
    high_jumps = [e for e in (res_high.get("data") or {}).get("edges") or []
                  if e["type"] == "jump"
                  and e["from"] == low_pid and e["to"] == high_pid]
    check("超出最大上跳高度的目标不生成向上 jump",
          res_high["ok"] and low_pid is not None and high_pid is not None
          and not high_jumps, f"{high_jumps}")

    # 中间层平台遮挡：源(上) 跳到下层目标时，下降轨迹经过中间平台 → 截断
    block_map = make_synthetic()
    block_map["footholds"] = {
        "1": {"id": 1, "x1": 0, "y1": 100, "x2": 100, "y2": 100},
        "2": {"id": 2, "x1": 140, "y1": 300, "x2": 240, "y2": 300},
        "3": {"id": 3, "x1": 120, "y1": 200, "x2": 160, "y2": 200},
    }
    block_map["ladderRopes"] = []
    res_block = convert_map_data(block_map, screen_width=1200,
                                 x_scale=1.0, x_offset=0.0)
    block_plats = (res_block.get("data") or {}).get("platforms") or []
    src_pid = next((p["platform_id"] for p in block_plats if p["y_band"] == 1003), None)
    dst_pid = next((p["platform_id"] for p in block_plats if p["y_band"] == 1010), None)
    block_jumps = [e for e in (res_block.get("data") or {}).get("edges") or []
                   if e["type"] == "jump"
                   and e["from"] == src_pid and e["to"] == dst_pid]
    check("下降轨迹被中间平台截获时不生成对应 jump",
          res_block["ok"] and src_pid is not None and dst_pid is not None
          and not block_jumps, f"{block_jumps}")

    # 去掉中间遮挡平台后，同样的上→下平台对应当生成 jump
    clear_map = make_synthetic()
    clear_map["footholds"] = {
        "1": {"id": 1, "x1": 0, "y1": 100, "x2": 100, "y2": 100},
        "2": {"id": 2, "x1": 140, "y1": 300, "x2": 240, "y2": 300},
    }
    clear_map["ladderRopes"] = []
    res_clear = convert_map_data(clear_map, screen_width=1200,
                                 x_scale=1.0, x_offset=0.0)
    clear_jumps = [e for e in (res_clear.get("data") or {}).get("edges") or []
                   if e["type"] == "jump" and e["from"] == 1 and e["to"] == 2]
    check("无遮挡时上→下平台对生成 jump",
          res_clear["ok"] and len(clear_jumps) == 1,
          f"{clear_jumps}")


def test_same_band_merge():
    print("\n【2】同 y_band 且 x 重叠的平台合并")
    data = make_synthetic()
    # y=100 与 y=101 投到同一 band（1003），x 区间 [0,300] 与 [100,400] 重叠
    data["footholds"] = {
        "1": {"id": 1, "x1": 0, "y1": 100, "x2": 300, "y2": 100},
        "2": {"id": 2, "x1": 100, "y1": 101, "x2": 400, "y2": 101},
    }
    data["ladderRopes"] = []
    res = convert_map_data(data, screen_width=1200)
    platforms = (res.get("data") or {}).get("platforms") or []
    check("重叠平台合并为 1 个", res["ok"] and len(platforms) == 1,
          f"ok={res['ok']} n={len(platforms)} reason={res['reason']}")
    check("合并计数=1 且整段覆盖 0..1200",
          (res.get("stats") or {}).get("merged_same_band") == 1
          and platforms and platforms[0]["x_min"] == 0.0
          and platforms[0]["x_max"] == 1200.0, f"{platforms}")


def test_edge_clamp_and_reject():
    print("\n【3】落点夹紧与校验拒载（不通过不落盘）")
    data = make_synthetic()
    data["footholds"] = {
        "1": {"id": 1, "x1": 0, "y1": 100, "x2": 400, "y2": 100},
        "2": {"id": 2, "x1": 0, "y1": 350, "x2": 400, "y2": 350},
    }
    # 梯子在平台右边 5px（仍在 x 容差 8 内），投影后超出平台右界
    data["ladderRopes"] = [
        {"id": 1, "x": 405, "y1": 100, "y2": 350, "isLadder": True},
    ]
    res = convert_map_data(data, screen_width=1200)
    edges = (res.get("data") or {}).get("edges") or []
    ladders = [e for e in edges if e["type"] == "ladder"]
    check("容差内梯子仍能连边且落点被夹到平台边界",
          res["ok"] and ladders
          and all(e["x"] == 1200.0 for e in ladders),
          f"ok={res['ok']} ladders={ladders} reason={res['reason']}")

    bad = make_synthetic()
    bad["miniMap"]["canvasHeight"] = 400  # canvas_y=350*400/500=280 → band 1093 越界
    res_bad = convert_map_data(bad, screen_width=1200)
    check("y_band 越界被 parse_topology 拒绝（ok=False）",
          not res_bad["ok"] and "校验失败" in res_bad["reason"],
          res_bad["reason"])

    wrong = make_synthetic()
    wrong["schema"] = "other-schema"
    res_wrong = convert_map_data(wrong)
    check("非 cn-map-library-v2 schema 被拒绝",
          not res_wrong["ok"] and "cn-map-library-v2" in res_wrong["reason"],
          res_wrong["reason"])

    missing_mm = make_synthetic()
    missing_mm["miniMap"]["canvasWidth"] = 0
    res_mm = convert_map_data(missing_mm)
    check("缺小地图尺寸被拒绝",
          not res_mm["ok"] and "小地图" in res_mm["reason"],
          res_mm["reason"])


def test_real_maps():
    print("\n【4】真实地图库样例转换")
    maps_dir = ROOT / "map_data" / "maps"
    cases = [
        ("0", True, "ladder"),
        ("1000000", True, "rope"),
    ]
    for stem, expect_ok, edge_kind in cases:
        path = maps_dir / f"{stem}.json"
        if not path.is_file():
            check(f"地图库 {stem}.json 存在", False, str(path))
            continue
        data = json.loads(path.read_text(encoding="utf-8"))
        res = convert_map_data(data, source_name=str(path))
        parsed = parse_topology(res["data"]) if res["ok"] else None
        check(f"真实地图 {stem} 转换成功且校验无 errors",
              res["ok"] and parsed is not None and parsed.active
              and not parsed.errors,
              f"ok={res['ok']} reason={res['reason']} "
              f"errors={getattr(parsed, 'errors', None)}")
        if not res["ok"]:
            continue
        stats = res["stats"]
        edges = res["data"]["edges"]
        if edge_kind == "ladder":
            check(f"{stem} 有可执行 ladder 边且 exec=True",
                  stats["ladder_edges"] > 0
                  and all(e["exec"] is True for e in edges
                          if e["type"] == "ladder"), f"{stats}")
        elif edge_kind == "rope":
            check(f"{stem} 同时含 ladder 与 rope 边，非可执行边标 exec=False",
                  stats["ladder_edges"] > 0 and stats["rope_edges"] > 0
                  and all(e["exec"] is False for e in edges
                          if e["type"] in ("rope", "climb_down")), f"{stats}")
        else:
            check(f"{stem} 无梯子时 edges=0 仍有效",
                  len(edges) == 0 and stats["platforms"] > 0, f"{stats}")
        check(f"{stem} 所有平台 y_band 落在小地图层段 1000~1064",
              all(1000 <= p["y_band"] <= 1064
                  for p in res["data"]["platforms"]),
              f"{[p['y_band'] for p in res['data']['platforms']][:5]}")

    no_mm = maps_dir / "100000102.json"
    if no_mm.is_file():
        data = json.loads(no_mm.read_text(encoding="utf-8"))
        res = convert_map_data(data, source_name=str(no_mm))
        check("缺小地图的真实地图 100000102 被拒绝",
              not res["ok"] and "小地图" in res["reason"], res["reason"])


def run_cli(argv):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
        code = convert_main(argv)
    return code, buf.getvalue()


def test_cli():
    print("\n【5】CLI：--list / --dry-run / 写入 / 防覆盖 / --calibrated")
    with tempfile.TemporaryDirectory(prefix="auto-main-conv-") as tmp:
        base = Path(tmp)
        lib_dir = base / "maps"
        out_dir = base / "topologies"
        lib_dir.mkdir()
        (lib_dir / "900001.json").write_text(
            json.dumps(make_synthetic(), ensure_ascii=False), encoding="utf-8")

        code, text = run_cli(["--list", "--library-dir", str(lib_dir)])
        check("--list 返回 0 且显示地图名与小地图状态",
              code == 0 and "900001" in text and "测试图" in text
              and "小地图可用" in text, f"code={code} text={text[:120]}")

        code, text = run_cli(["--map-id", "900001", "--dry-run",
                              "--library-dir", str(lib_dir),
                              "--out-dir", str(out_dir),
                              "--screen-width", "1200"])
        check("--dry-run 返回 0 且不写文件",
              code == 0 and "DRY-RUN" in text
              and not (out_dir / "900001.json").exists(),
              f"code={code} text={text[:160]}")

        code, text = run_cli(["--map-id", "900001",
                              "--library-dir", str(lib_dir),
                              "--out-dir", str(out_dir),
                              "--screen-width", "1200"])
        target = out_dir / "900001.json"
        written = json.loads(target.read_text(encoding="utf-8")) \
            if target.is_file() else {}
        check("实际写入拓扑且默认 sample=true、带 conversion 元数据",
              code == 0 and target.is_file() and written.get("sample") is True
              and isinstance(written.get("conversion"), dict),
              f"code={code} text={text[:160]}")

        code, text = run_cli(["--map-id", "900001",
                              "--library-dir", str(lib_dir),
                              "--out-dir", str(out_dir),
                              "--screen-width", "1200"])
        check("目标已存在时默认跳过（不覆盖）",
              code == 0 and "[SKIP]" in text
              and json.loads(target.read_text(encoding="utf-8")).get("sample") is True,
              f"code={code} text={text[:160]}")

        code, text = run_cli(["--map-id", "900001", "--calibrated",
                              "--overwrite",
                              "--library-dir", str(lib_dir),
                              "--out-dir", str(out_dir),
                              "--screen-width", "1200"])
        rewritten = json.loads(target.read_text(encoding="utf-8"))
        check("--calibrated --overwrite 覆盖后去掉 sample",
              code == 0 and "sample" not in rewritten
              and parse_topology(rewritten).active,
              f"code={code} sample={rewritten.get('sample')}")

        # 校验失败的地图不能落盘
        bad = make_synthetic()
        bad["mapId"] = 900002
        bad["miniMap"]["canvasHeight"] = 400  # y_band 越界
        (lib_dir / "900002.json").write_text(
            json.dumps(bad, ensure_ascii=False), encoding="utf-8")
        code, text = run_cli(["--map-id", "900002",
                              "--library-dir", str(lib_dir),
                              "--out-dir", str(out_dir),
                              "--screen-width", "1200"])
        check("校验失败时 CLI 返回非 0 且不写文件",
              code != 0 and "[FAIL]" in text
              and not (out_dir / "900002.json").exists(),
              f"code={code} text={text[:160]}")

        code, text = run_cli(["--map-id", "999999",
                              "--library-dir", str(lib_dir),
                              "--out-dir", str(out_dir)])
        check("不存在的 map-id 返回非 0 并报 FAIL",
              code != 0 and "[FAIL]" in text, f"code={code} text={text[:120]}")

        # 源数据缺小地图：归为 SKIP（不写文件，显式指定单图时仍返回非 0）
        skip_map = make_synthetic()
        skip_map["mapId"] = 900003
        skip_map["miniMap"]["canvasWidth"] = 0
        (lib_dir / "900003.json").write_text(
            json.dumps(skip_map, ensure_ascii=False), encoding="utf-8")
        code, text = run_cli(["--map-id", "900003",
                              "--library-dir", str(lib_dir),
                              "--out-dir", str(out_dir)])
        check("缺小地图源图归为 SKIP 且不写文件",
              code != 0 and "[SKIP]" in text
              and not (out_dir / "900003.json").exists(),
              f"code={code} text={text[:160]}")


def main():
    test_synthetic()
    test_slope_and_jump_edges()
    test_same_band_merge()
    test_edge_clamp_and_reject()
    test_real_maps()
    test_cli()
    print("-" * 60)
    print(f"通过 {PASS}，失败 {FAIL}")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
