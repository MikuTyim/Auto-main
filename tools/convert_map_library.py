# -*- coding: utf-8 -*-
"""地图库（cn-map-library-v2）→ 平台拓扑（map_topology schema）转换工具。

阶段 1 的离线数据入口：把 map_data/maps/<mapId>.json 里的
``footholds`` / ``ladderRopes`` / ``miniMap`` 元数据换算成 map_topology.py
可直接解析的拓扑 JSON，输出到 map_data/topologies/<mapId>.json。

转换规则（全部只读原始地图库，不修改源文件）：
  · 平台：只取水平 foothold（y1==y2），同一 y 上相邻/重叠的段按
    --merge-gap 合并成一条平台；斜段/竖段不参与平台生成（计入统计）；
  · y_band：按小地图画布坐标投影到运行时层 key
    ``layer_offset + floor(canvas_y / band_px)``，
    其中 ``canvas_y = (world_y + centerY) * canvasHeight / height``；
    画布超高时需用 --minimap-y-scale 标定后再转，否则校验会拒绝落盘；
    也可加 --fit-minimap-y 按运行时小地图 ROI 可见高度自动收缩（只缩不放）；
  · x：默认把地图横向范围线性铺满 --screen-width（1366）得到屏幕像素 x，
    也可用 --x-scale/--x-offset 指定真机标定后的映射；
  · 梯绳：ladderRopes.isLadder=True → ladder（双向，可执行）；
    isLadder=False → 上行 rope + 下行 climb_down（只表达拓扑，不可执行）；
    边上的 ``exec`` 字段显式标出是否进入规划；
  · 校验：输出前调用 map_topology.parse_topology 严格校验，active=False
    或存在任何 errors 都判失败、不写文件；
  · 安全标记：默认写 ``sample: true``（预检/自动识图不会把未标定坐标当
    可挂机拓扑用）；真机确认 x / y_band 后加 --calibrated 重新输出去掉
    sample，才允许上线使用；目标文件已存在时默认不覆盖（--overwrite）。

用法：
  python -m tools.convert_map_library --list
  python -m tools.convert_map_library --map-id 0 --dry-run
  python -m tools.convert_map_library --map-id 0
  python -m tools.convert_map_library --all --dry-run
  python -m tools.convert_map_library --map-id 0 --calibrated --overwrite
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src import config as cfg  # noqa: E402
from src.map_topology import (  # noqa: E402
    EXECUTABLE_ACTIONS, KNOWN_ACTIONS, parse_topology,
)

SCHEMA_NAME = "cn-map-library-v2"
DEFAULT_LIBRARY_DIR = "map_data/maps"
DEFAULT_OUT_DIR = cfg.MAP_TOPOLOGY_DIR
DEFAULT_SCREEN_WIDTH = float(cfg.MAP_TOPOLOGY_REF_SIZE[0])
DEFAULT_BAND_PX = float(cfg.MINIMAP_LAYER_BAND_PX)
DEFAULT_LAYER_OFFSET = int(cfg.MINIMAP_LAYER_KEY_OFFSET)
# 梯绳端点与平台的水平/垂直接近容差（世界坐标 px，真机标定后可调）
DEFAULT_LADDER_X_TOL = 8.0
DEFAULT_LADDER_Y_TOL = 80.0
# 同一 y 的相邻水平 foothold 段合并间隙（世界坐标 px）
DEFAULT_MERGE_GAP = 1.0
# 投影后宽度小于此值（屏幕 px）的碎平台直接丢弃，避免校验时 x_max<=x_min
MIN_PLATFORM_WIDTH_PX = 0.5


def _num(value, default=None):
    """把 JSON 值安全转成有限 float；失败返回 default。"""
    try:
        result = float(value)
    except (TypeError, ValueError):
        return default
    return result if math.isfinite(result) else default


def _foothold_values(raw):
    """兼容 dict（<id>: {...}）与 list 两种 footholds 容器，只返回 dict 项。"""
    if isinstance(raw, dict):
        return [item for item in raw.values() if isinstance(item, dict)]
    if isinstance(raw, list):
        return [item for item in raw if isinstance(item, dict)]
    return []


def _horizontal_world_platforms(data, merge_gap):
    """把水平 foothold 段按 y 分组并合并为世界坐标平台段。

    返回 (platforms, stats)；platforms 每项：
    {"x_min", "x_max", "y"}（世界坐标 px）。
    """
    stats = {
        "footholds_total": 0,
        "horizontal_segments": 0,
        "sloped_or_vertical_ignored": 0,
        "world_platforms": 0,
    }
    by_y = {}
    for item in _foothold_values(data.get("footholds")):
        stats["footholds_total"] += 1
        x1 = _num(item.get("x1"))
        y1 = _num(item.get("y1"))
        x2 = _num(item.get("x2"))
        y2 = _num(item.get("y2"))
        if None in (x1, y1, x2, y2):
            stats["sloped_or_vertical_ignored"] += 1
            continue
        if abs(y1 - y2) > 1e-6 or abs(x2 - x1) <= 1e-6:
            stats["sloped_or_vertical_ignored"] += 1
            continue
        stats["horizontal_segments"] += 1
        lo, hi = (x1, x2) if x1 < x2 else (x2, x1)
        by_y.setdefault(round((y1 + y2) / 2.0, 6), []).append((lo, hi))

    platforms = []
    for y in sorted(by_y):
        merged = []
        for lo, hi in sorted(by_y[y]):
            if merged and lo <= merged[-1][1] + float(merge_gap):
                merged[-1][1] = max(merged[-1][1], hi)
            else:
                merged.append([lo, hi])
        for lo, hi in merged:
            platforms.append({"x_min": float(lo), "x_max": float(hi),
                              "y": float(y)})
    stats["world_platforms"] = len(platforms)
    return platforms, stats


def _valid_minimap(minimap):
    """小地图元数据是否足以完成世界坐标投影。"""
    if not isinstance(minimap, dict):
        return False, "缺少 miniMap 元数据"
    width = _num(minimap.get("width"), 0.0) or 0.0
    height = _num(minimap.get("height"), 0.0) or 0.0
    canvas_w = _num(minimap.get("canvasWidth"), 0.0) or 0.0
    canvas_h = _num(minimap.get("canvasHeight"), 0.0) or 0.0
    if width <= 0 or height <= 0 or canvas_w <= 0 or canvas_h <= 0:
        return False, "小地图尺寸无效（width/height/canvasWidth/canvasHeight）"
    return True, ""


def _world_y_to_band(world_y, minimap, *, band_px, layer_offset,
                     y_scale, y_offset):
    """世界 y → 运行时 minimap 层 key；返回 (band, clamped)。"""
    center_y = _num(minimap.get("centerY"), 0.0) or 0.0
    height = float(minimap.get("height"))
    canvas_h = float(minimap.get("canvasHeight"))
    canvas_y = (float(world_y) + center_y) * canvas_h / height
    clamped = False
    if canvas_y < 0.0:
        canvas_y, clamped = 0.0, True
    elif canvas_y > canvas_h:
        canvas_y, clamped = canvas_h, True
    roi_y = canvas_y * float(y_scale) + float(y_offset)
    band = int(layer_offset) + int(math.floor(roi_y / float(band_px)))
    return band, clamped


def _fail(reason, stats=None, skippable=False):
    return {"ok": False, "reason": str(reason), "data": None,
            "stats": stats or {}, "skippable": bool(skippable)}


def _visible_roi_height():
    """运行时小地图 ROI 扣掉 MINIMAP_ROI_INSET 后的可见高度（1366×768 基准）。"""
    try:
        ref_h = float(cfg.MAP_TOPOLOGY_REF_SIZE[1])
        roi = tuple(float(v) for v in (cfg.MINIMAP_ROI or ()))
        inset = tuple(float(v) for v in (cfg.MINIMAP_ROI_INSET or ()))
        roi_h = (roi[3] if len(roi) >= 4 else 0.245) * ref_h
        top = inset[1] if len(inset) >= 4 else 0.32
        bottom = inset[3] if len(inset) >= 4 else 0.02
        return max(1.0, roi_h * max(0.0, 1.0 - top - bottom))
    except Exception:                                            # noqa: BLE001
        return max(1.0, 0.245 * 768.0 * 0.66)


def convert_map_data(data, *, source_name="", screen_width=DEFAULT_SCREEN_WIDTH,
                     x_scale=0.0, x_offset=0.0, minimap_y_scale=1.0,
                     minimap_y_offset=0.0, band_px=DEFAULT_BAND_PX,
                     layer_offset=DEFAULT_LAYER_OFFSET,
                     ladder_y_tol=DEFAULT_LADDER_Y_TOL,
                     ladder_x_tol=DEFAULT_LADDER_X_TOL,
                     merge_gap=DEFAULT_MERGE_GAP, calibrated=False,
                     fit_minimap_y=False):
    """把一份 cn-map-library-v2 地图数据转换为拓扑 dict。

    纯函数、不写盘；返回：
      {"ok": bool, "reason": str, "data": dict|None, "stats": dict}
    其中 data 已通过 map_topology.parse_topology 严格校验（active 且无 errors）。
    """
    if not isinstance(data, dict):
        return _fail("地图数据根节点不是 JSON 对象")
    schema = str(data.get("schema") or "")
    if schema != SCHEMA_NAME:
        return _fail(f"不是 {SCHEMA_NAME} 地图库（schema={schema!r}）")
    if screen_width <= 0:
        return _fail("screen_width 必须 > 0")
    if x_scale < 0:
        return _fail("x_scale 必须 >= 0（0=自动铺满 screen_width）")
    if band_px <= 0:
        return _fail("band_px 必须 > 0")
    if minimap_y_scale <= 0:
        return _fail("minimap_y_scale 必须 > 0")

    minimap = data.get("miniMap")
    valid_mm, mm_reason = _valid_minimap(minimap)
    if not valid_mm:
        return _fail(mm_reason, skippable=True)

    world_platforms, stats = _horizontal_world_platforms(data, merge_gap)
    if not world_platforms:
        return _fail("没有可用的水平 foothold 平台", stats, skippable=True)

    # 画布高度超过运行时小地图可见高度时，按可见高度等比收缩到 ROI：
    # 只缩不放（正常高度画布保持 1.0），避免 y_band 超出分层坐标系被整图拒载。
    effective_y_scale = float(minimap_y_scale)
    if fit_minimap_y and effective_y_scale == 1.0 and minimap_y_offset == 0.0:
        canvas_h = _num(minimap.get("canvasHeight"), 0.0) or 0.0
        visible_h = _visible_roi_height()
        if canvas_h > visible_h:
            effective_y_scale = visible_h / canvas_h

    # 横向投影：默认把 foothold 世界 x 范围线性铺满 screen_width。
    wx_min = min(p["x_min"] for p in world_platforms)
    wx_max = max(p["x_max"] for p in world_platforms)
    span = wx_max - wx_min
    if x_scale == 0.0:
        if span <= 0:
            return _fail("地图横向跨度非法，无法自动投影", stats)
        scale = float(screen_width) / span
        offset = -wx_min * scale
        x_mode = "auto_fit"
    else:
        scale = float(x_scale)
        offset = float(x_offset)
        x_mode = "explicit"

    projected = []
    dropped_narrow = 0
    clamped_y = 0
    for index, plat in enumerate(world_platforms):
        sx1 = plat["x_min"] * scale + offset
        sx2 = plat["x_max"] * scale + offset
        if sx2 < sx1:
            sx1, sx2 = sx2, sx1
        lo = min(max(sx1, 0.0), float(screen_width))
        hi = min(max(sx2, 0.0), float(screen_width))
        if hi - lo < MIN_PLATFORM_WIDTH_PX:
            dropped_narrow += 1
            continue
        band, was_clamped = _world_y_to_band(
            plat["y"], minimap, band_px=band_px, layer_offset=layer_offset,
            y_scale=effective_y_scale, y_offset=minimap_y_offset)
        if was_clamped:
            clamped_y += 1
        projected.append({
            "y_band": int(band),
            "x_min": float(lo),
            "x_max": float(hi),
            "members": [index],
        })
    stats["dropped_narrow"] = dropped_narrow
    stats["clamped_y"] = clamped_y

    # 同一 y_band 且 x 区间重叠/相接的平台：map_topology 会判为“无法按 x 消歧”，
    # 这里直接合并成一个平台（大概率是同一层带里被量化到一起的相邻台阶）。
    by_band = {}
    for plat in projected:
        by_band.setdefault(plat["y_band"], []).append(plat)
    merged_same_band = 0
    merged = []
    for band in sorted(by_band):
        items = sorted(by_band[band], key=lambda p: (p["x_min"], p["x_max"]))
        current = None
        for plat in items:
            if current is not None and plat["x_min"] <= current["x_max"] + 1e-6:
                current["x_max"] = max(current["x_max"], plat["x_max"])
                current["members"].extend(plat["members"])
                merged_same_band += 1
            else:
                current = {"y_band": band, "x_min": plat["x_min"],
                           "x_max": plat["x_max"],
                           "members": list(plat["members"])}
                merged.append(current)
    stats["merged_same_band"] = merged_same_band

    platforms = []
    world_to_platform = {}
    for item in sorted(merged, key=lambda p: (p["y_band"], p["x_min"], p["x_max"])):
        x_min = round(float(item["x_min"]), 1)
        x_max = round(float(item["x_max"]), 1)
        if x_max <= x_min:
            dropped_narrow += 1
            continue
        platform = {
            "platform_id": len(platforms) + 1,
            "y_band": int(item["y_band"]),
            "x_min": x_min,
            "x_max": x_max,
        }
        platforms.append(platform)
        for member in item["members"]:
            world_to_platform[member] = platform
    stats["dropped_narrow"] = dropped_narrow
    stats["platforms"] = len(platforms)
    if not platforms:
        return _fail("转换后没有可用平台（坐标全部落在有效范围外？）", stats)

    # 梯绳 → 有向边：先在世界坐标里把端点匹配到最近的水平平台，
    # 再用最终（合并后）的 platform_id 连边。
    ladder_edges = 0
    rope_edges = 0
    skipped = Counter()
    raw_ropes = data.get("ladderRopes")
    ropes = raw_ropes if isinstance(raw_ropes, list) else []
    edges = []
    seen_edges = set()
    for rope in ropes:
        if not isinstance(rope, dict):
            skipped["invalid_item"] += 1
            continue
        x = _num(rope.get("x"))
        y1 = _num(rope.get("y1"))
        y2 = _num(rope.get("y2"))
        if None in (x, y1, y2):
            skipped["invalid_coords"] += 1
            continue
        y_top = min(y1, y2)
        y_bottom = max(y1, y2)
        candidates = [
            (idx, wp) for idx, wp in enumerate(world_platforms)
            if wp["x_min"] - float(ladder_x_tol)
            <= x <= wp["x_max"] + float(ladder_x_tol)
        ]
        if not candidates:
            skipped["no_platform_at_x"] += 1
            continue
        top_idx, top_wp = min(candidates,
                              key=lambda item: abs(item[1]["y"] - y_top))
        bot_idx, bot_wp = min(candidates,
                              key=lambda item: abs(item[1]["y"] - y_bottom))
        if (abs(top_wp["y"] - y_top) > float(ladder_y_tol)
                or abs(bot_wp["y"] - y_bottom) > float(ladder_y_tol)):
            skipped["endpoint_too_far"] += 1
            continue
        if bot_wp["y"] <= top_wp["y"]:
            skipped["invalid_vertical_order"] += 1
            continue
        top_plat = world_to_platform.get(top_idx)
        bot_plat = world_to_platform.get(bot_idx)
        if top_plat is None or bot_plat is None:
            skipped["platform_dropped"] += 1
            continue
        if top_plat["platform_id"] == bot_plat["platform_id"]:
            skipped["same_platform"] += 1
            continue

        edge_x = x * scale + offset
        is_ladder = bool(rope.get("isLadder", True))
        if is_ladder:
            pairs = ((bot_plat, top_plat, "ladder"),
                     (top_plat, bot_plat, "ladder"))
        else:
            pairs = ((bot_plat, top_plat, "rope"),
                     (top_plat, bot_plat, "climb_down"))
        for from_plat, to_plat, action in pairs:
            if action not in KNOWN_ACTIONS:
                continue
            # 落点必须在 from 平台 x 区间内，否则可执行边会让整张拓扑校验失败；
            # 世界坐标本身就带几个 px 容差，这里夹到平台边界上。
            lx = min(max(edge_x, from_plat["x_min"]), from_plat["x_max"])
            lx = round(float(lx), 1)
            key = (from_plat["platform_id"], to_plat["platform_id"],
                   action, lx)
            if key in seen_edges:
                continue
            seen_edges.add(key)
            edges.append({
                "from": from_plat["platform_id"],
                "to": to_plat["platform_id"],
                "type": action,
                "x": lx,
                "exec": action in EXECUTABLE_ACTIONS,
            })
            if is_ladder:
                ladder_edges += 1
            else:
                rope_edges += 1

    edges.sort(key=lambda e: (e["from"], e["to"], e["type"], e["x"]))
    stats["edges"] = len(edges)
    stats["ladder_edges"] = ladder_edges
    stats["rope_edges"] = rope_edges
    stats["ladder_ropes_total"] = len(ropes)
    stats["skipped_ladders"] = dict(sorted(skipped.items()))

    map_name = str(data.get("mapName") or "").strip()
    map_id = data.get("mapId")
    out = {
        "_comment": ("由 tools/convert_map_library.py 从地图库离线转换；"
                     "默认 sample=true 仅作候选，真机标定 x / y_band 后"
                     "用 --calibrated 重新输出并去掉 sample 才可上线。"),
        "map_name": map_name or str(map_id or source_name or "converted"),
        "platforms": platforms,
        "edges": edges,
        "conversion": {
            "tool": "tools/convert_map_library.py",
            "source_schema": SCHEMA_NAME,
            "map_id": map_id,
            "map_name": map_name,
            "calibrated": bool(calibrated),
            "projection": {
                "x_mode": x_mode,
                "x_scale": round(scale, 6),
                "x_offset": round(offset, 3),
                "screen_width": float(screen_width),
                "minimap_y_scale": float(effective_y_scale),
                "minimap_y_offset": float(minimap_y_offset),
                "band_px": float(band_px),
                "layer_offset": int(layer_offset),
                "ladder_x_tol": float(ladder_x_tol),
                "ladder_y_tol": float(ladder_y_tol),
                "merge_gap": float(merge_gap),
            },
            "stats": {
                "footholds_total": stats["footholds_total"],
                "horizontal_segments": stats["horizontal_segments"],
                "world_platforms": stats["world_platforms"],
                "platforms": stats["platforms"],
                "edges": stats["edges"],
                "ladder_edges": stats["ladder_edges"],
                "rope_edges": stats["rope_edges"],
                "ladder_ropes_total": stats["ladder_ropes_total"],
                "skipped_ladders": stats["skipped_ladders"],
            },
        },
    }
    if not calibrated:
        out["sample"] = True

    # 严格校验：解析器可能丢弃坏平台/坏边并写入 errors；任何 errors 都不落盘。
    parsed = parse_topology(out, source=source_name or "convert_map_library")
    if not parsed.active:
        reason = parsed.error_text() or "拓扑未激活（platforms 为空或被校验拒绝）"
        reason = f"校验失败：{reason}"
        if "y_band" in reason:
            reason += "；可用 --minimap-y-scale / --minimap-y-offset 做层坐标标定后重试"
        return _fail(reason, stats)
    if parsed.errors:
        reason = "校验失败：" + "; ".join(parsed.errors[:5])
        if "y_band" in reason:
            reason += "；可用 --minimap-y-scale / --minimap-y-offset 做层坐标标定后重试"
        return _fail(reason, stats)
    return {"ok": True, "reason": "", "data": out, "stats": stats}


def _library_files(directory):
    root = Path(directory)
    if not root.is_dir():
        return []
    return sorted(
        path for path in root.glob("*.json")
        if not path.name.lower().endswith(".fp.json")
    )


def _load_json(path):
    with open(path, "r", encoding="utf-8") as handle:
        return json.load(handle)


def _print_list(directory):
    files = _library_files(directory)
    if not files:
        print(f"没有找到地图库 JSON: {directory}")
        return 1
    print(f"地图库目录: {directory}（{len(files)} 张）")
    for path in files:
        try:
            data = _load_json(path)
        except Exception as exc:                                 # noqa: BLE001
            print(f"  {path.stem}\t[读取失败] {exc}")
            continue
        valid, _ = _valid_minimap(data.get("miniMap") if isinstance(data, dict)
                                  else None)
        name = str(data.get("mapName") or "-") if isinstance(data, dict) else "-"
        print(f"  {path.stem}\t{name}\t{'小地图可用' if valid else '缺小地图'}")
    return 0


def build_arg_parser():
    parser = argparse.ArgumentParser(
        prog="convert_map_library",
        description="把地图库 JSON 转换为 map_topology 平台拓扑（离线、不按键）")
    parser.add_argument("--library-dir", default=DEFAULT_LIBRARY_DIR,
                        metavar="DIR",
                        help=f"地图库目录（默认 {DEFAULT_LIBRARY_DIR}）")
    parser.add_argument("--out-dir", default=DEFAULT_OUT_DIR, metavar="DIR",
                        help=f"输出拓扑目录（默认 {DEFAULT_OUT_DIR}）")
    parser.add_argument("--map-id", action="append", default=[],
                        metavar="ID[,ID...]",
                        help="要转换的地图 ID/文件名 stem，可重复或逗号分隔")
    parser.add_argument("--all", action="store_true",
                        help="转换地图库目录下全部地图（数量大，建议先 --dry-run）")
    parser.add_argument("--list", action="store_true",
                        help="只列出地图库与 miniMap 可用性，不转换")
    parser.add_argument("--dry-run", action="store_true",
                        help="只转换并校验，打印统计，不写文件")
    parser.add_argument("--overwrite", action="store_true",
                        help="允许覆盖已存在的目标拓扑文件")
    parser.add_argument("--calibrated", action="store_true",
                        help="坐标已真机标定：输出不带 sample=true（默认带）")
    parser.add_argument("--screen-width", type=float, default=DEFAULT_SCREEN_WIDTH,
                        metavar="PX",
                        help=f"拓扑坐标系屏幕宽度（默认 {DEFAULT_SCREEN_WIDTH:g}）")
    parser.add_argument("--x-scale", type=float, default=0.0, metavar="F",
                        help="世界 x → 屏幕 x 的缩放；0=自动铺满 screen_w")
    parser.add_argument("--x-offset", type=float, default=0.0, metavar="F",
                        help="世界 x → 屏幕 x 的偏移（仅 x-scale 非 0 时生效）")
    parser.add_argument("--minimap-y-scale", type=float, default=1.0,
                        metavar="F",
                        help="小地图 canvas_y → ROI y 的缩放（默认 1.0，真机标定）")
    parser.add_argument("--minimap-y-offset", type=float, default=0.0,
                        metavar="F",
                        help="小地图 canvas_y → ROI y 的偏移（默认 0.0）")
    parser.add_argument("--fit-minimap-y", action="store_true",
                        help="画布高过运行时小地图可见 ROI 时自动等比收缩到 ROI 高度")
    parser.add_argument("--band-px", type=float, default=DEFAULT_BAND_PX,
                        metavar="PX",
                        help=f"小地图每层像素（默认 {DEFAULT_BAND_PX:g}）")
    parser.add_argument("--layer-offset", type=int,
                        default=DEFAULT_LAYER_OFFSET, metavar="N",
                        help=f"层 key 偏移（默认 {DEFAULT_LAYER_OFFSET}）")
    parser.add_argument("--ladder-x-tol", type=float,
                        default=DEFAULT_LADDER_X_TOL, metavar="PX",
                        help=f"梯绳 x 与平台的水平容差（默认 {DEFAULT_LADDER_X_TOL:g}）")
    parser.add_argument("--ladder-y-tol", type=float,
                        default=DEFAULT_LADDER_Y_TOL, metavar="PX",
                        help=f"梯绳端点与平台的垂直容差（默认 {DEFAULT_LADDER_Y_TOL:g}）")
    parser.add_argument("--merge-gap", type=float, default=DEFAULT_MERGE_GAP,
                        metavar="PX",
                        help=f"同 y 水平 foothold 合并间隙（默认 {DEFAULT_MERGE_GAP:g}）")
    return parser


def _split_ids(values):
    out = []
    for item in values or ():
        for part in str(item).replace("，", ",").split(","):
            part = part.strip()
            if part and part not in out:
                out.append(part)
    return out


def main(argv=None):
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    if args.list:
        return _print_list(args.library_dir)

    map_ids = _split_ids(args.map_id)
    if args.all and map_ids:
        parser.error("--all 与 --map-id 只能二选一")
    if not args.all and not map_ids:
        parser.error("请用 --map-id 指定地图，或用 --all 转换全部（--list 查看列表）")

    files = _library_files(args.library_dir)
    if not files:
        print(f"没有找到地图库 JSON: {args.library_dir}", file=sys.stderr)
        return 1
    by_stem = {path.stem: path for path in files}

    if args.all:
        selected = [(path.stem, path) for path in files]
    else:
        selected = []
        missing_failed = 0
        for map_id in map_ids:
            path = by_stem.get(map_id)
            if path is None:
                print(f"[FAIL] {map_id}: 地图库目录里没有 {map_id}.json")
                missing_failed += 1
            else:
                selected.append((map_id, path))
        if missing_failed and not selected:
            return 1

    converted = 0
    skipped = 0
    skipped_existing = 0
    failed = 0
    out_dir = Path(args.out_dir)
    for stem, path in selected:
        try:
            data = _load_json(path)
        except Exception as exc:                                 # noqa: BLE001
            print(f"[FAIL] {stem}: 读取失败 {exc}")
            failed += 1
            continue
        result = convert_map_data(
            data,
            source_name=str(path),
            screen_width=float(args.screen_width),
            x_scale=float(args.x_scale),
            x_offset=float(args.x_offset),
            minimap_y_scale=float(args.minimap_y_scale),
            minimap_y_offset=float(args.minimap_y_offset),
            band_px=float(args.band_px),
            layer_offset=int(args.layer_offset),
            ladder_y_tol=float(args.ladder_y_tol),
            ladder_x_tol=float(args.ladder_x_tol),
            merge_gap=float(args.merge_gap),
            calibrated=bool(args.calibrated),
            fit_minimap_y=bool(args.fit_minimap_y),
        )
        stats = result.get("stats") or {}
        if not result["ok"]:
            if result.get("skippable"):
                print(f"[SKIP] {stem}: {result['reason']}")
                skipped += 1
            else:
                print(f"[FAIL] {stem}: {result['reason']}")
                failed += 1
            continue
        target = out_dir / f"{stem}.json"
        summary = (
            f"platforms={stats.get('platforms', 0)} "
            f"edges={stats.get('edges', 0)} "
            f"(ladder={stats.get('ladder_edges', 0)}, "
            f"rope={stats.get('rope_edges', 0)}) "
            f"skipped_ladders={sum((stats.get('skipped_ladders') or {}).values())} "
            f"sample={'false' if args.calibrated else 'true'}"
        )
        if args.dry_run:
            print(f"[DRY-RUN] {stem}: {summary}（未写文件）")
            converted += 1
            continue
        if target.exists() and not args.overwrite:
            print(f"[SKIP] {stem}: 已存在 {target}（使用 --overwrite 覆盖）")
            skipped_existing += 1
            continue
        try:
            out_dir.mkdir(parents=True, exist_ok=True)
            tmp = target.with_name(target.name + ".tmp")
            tmp.write_text(
                json.dumps(result["data"], ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8")
            os.replace(tmp, target)
        except Exception as exc:                                 # noqa: BLE001
            print(f"[FAIL] {stem}: 写入失败 {exc}")
            failed += 1
            continue
        print(f"[OK] {stem}: {summary} -> {target}")
        converted += 1

    print(f"完成：转换 {converted}，跳过 {skipped + skipped_existing}，失败 {failed}")
    if failed > 0:
        return 1
    if not args.all and converted == 0 and skipped > 0:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
