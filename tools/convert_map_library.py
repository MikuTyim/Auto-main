# -*- coding: utf-8 -*-
"""地图库（cn-map-library-v2）→ 平台拓扑（map_topology schema）转换工具。

阶段 1 的离线数据入口：把 map_data/maps/<mapId>.json 里的
``footholds`` / ``ladderRopes`` / ``miniMap`` 元数据换算成 map_topology.py
可直接解析的拓扑 JSON，输出到 map_data/topologies/<mapId>.json。

转换规则（全部只读原始地图库，不修改源文件）：
  · 平台：按 foothold 的 prev/next 把连续地形链聚成平台，水平段与斜段都保留
    （斜坡不做水平平均，单平台内保存 raw_lines 世界坐标线段供
    PlatformNode.surface_y_at 与物理建边做表面高度插值）；竖墙忽略。
    同一 y_band 且 x 相邻/重叠的平台按 --merge-gap 合并；输出额外保留
    world_x_min/world_x_max/world_y/y_min/y_max/foothold_ids；
  · y_band：按小地图画布坐标投影到运行时层 key
    ``layer_offset + floor(canvas_y / band_px)``，
    其中 ``canvas_y = (world_y + centerY) * canvasHeight / height``；
    画布超高时需用 --minimap-y-scale 标定后再转，否则校验会拒绝落盘；
    也可加 --fit-minimap-y 按运行时小地图 ROI 可见高度自动收缩（只缩不放）；
  · x：默认把地图横向范围线性铺满 --screen-width（1366）得到屏幕像素 x，
    也可用 --x-scale/--x-offset 指定真机标定后的映射；
  · 梯绳：ladderRopes.isLadder=True → ladder（双向，可执行）；
    isLadder=False → 上行 rope + 下行 climb_down（只表达拓扑，不可执行）；
    端点优先匹配斜段在梯绳 x 处的真实表面高度；
  · 物理边（阶段 C）：统一用 src/nav_physics.py 的抛物线/下落运动学在
    世界坐标下建边（斜坡表面走 raw_lines 插值）：
    jump（exec=True，jump_up/jump_side/jump_drop，轨迹遮挡校验）与
    drop（exec=True，DOWN_JUMP 语义，共同区间收缩安全边距 + 竖直射线遮挡）；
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
from src.nav_physics import (  # noqa: E402
    PhysicsParams, air_time_to_y, landing_valid, platform_contains,
    platform_surface_y, safe_interval, trajectory_intercepted,
    vertical_ray_blocked,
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

# 跳跃边生成参数（取自项目设计文档 §4.2 的运动学基准）
DEFAULT_JUMP_VX = 125.0            # 水平速度 px/s
DEFAULT_JUMP_VY0 = -555.0          # 起跳竖直初速度 px/s（向上为负）
DEFAULT_JUMP_GRAVITY = 2000.0      # 重力 px/s²
DEFAULT_JUMP_MAX_AIR_SEC = 0.5     # 空中水平推进最多按 0.5s 计
DEFAULT_JUMP_MAX_DOWN = 320.0      # 向下跳跃最大高差世界 px
DEFAULT_JUMP_MARGIN = 10.0         # 起跳/落点离平台边缘的安全边距（屏幕 px）
DEFAULT_JUMP_OVERLAP_TOL = 2.0     # 允许平台边界轻微相接的容差（屏幕 px）
# 下跳（DOWN_JUMP → 可执行 drop 边）参数（世界坐标 px，取自设计文档 §4.1）
DEFAULT_DOWN_JUMP_MIN_DY = 35.0
DEFAULT_DOWN_JUMP_MIN_OVERLAP = 50.0
DEFAULT_DOWN_JUMP_TRIGGER_MARGIN = 10.0
DEFAULT_FALL_TERMINAL = 670.0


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


def _surface_ys(surfaces, world_x, x_tol):
    """返回平台在指定世界 x 处的所有表面高度（斜坡用线性插值）。"""
    ys = []
    for seg in surfaces or ():
        sx1 = seg["x1"]
        sy1 = seg["y1"]
        sx2 = seg["x2"]
        sy2 = seg["y2"]
        lo, hi = (sx1, sx2) if sx1 <= sx2 else (sx2, sx1)
        if world_x < lo - x_tol or world_x > hi + x_tol:
            continue
        dx = sx2 - sx1
        if abs(dx) <= 1e-9:
            continue
        t = (world_x - sx1) / dx
        t = max(0.0, min(1.0, t))
        ys.append(sy1 + t * (sy2 - sy1))
    return ys


def _foothold_platforms(data, *, band_px, layer_offset, y_scale, y_offset,
                        merge_gap):
    """把 foothold 按 prev/next 连续地形链聚成世界坐标平台（含斜段）。

    每个平台保留原始线段列表 surfaces，供梯绳端点与跳跃计算做表面高度插值；
    同一 y_band 且 x 间隙不超过 merge_gap 的平台继续合并。返回 (platforms, stats)。
    """
    stats = {
        "footholds_total": 0,
        "horizontal_segments": 0,
        "sloped_segments": 0,
        "vertical_ignored": 0,
        "invalid_ignored": 0,
        "sloped_or_vertical_ignored": 0,
        "world_platforms": 0,
        "merged_same_band": 0,
    }
    ordered = []
    by_id = {}
    for index, item in enumerate(_foothold_values(data.get("footholds"))):
        stats["footholds_total"] += 1
        x1 = _num(item.get("x1"))
        y1 = _num(item.get("y1"))
        x2 = _num(item.get("x2"))
        y2 = _num(item.get("y2"))
        if None in (x1, y1, x2, y2):
            stats["invalid_ignored"] += 1
            continue
        raw_id = item.get("id", index)
        key = str(raw_id)
        rec = {
            "key": key, "x1": x1, "y1": y1, "x2": x2, "y2": y2,
            "prev": item.get("prev"), "next": item.get("next"),
        }
        ordered.append(rec)
        by_id.setdefault(key, rec)

    standable = {}
    for rec in ordered:
        if abs(rec["x2"] - rec["x1"]) <= 1e-6:
            stats["vertical_ignored"] += 1
            continue
        if abs(rec["y2"] - rec["y1"]) <= 1e-6:
            stats["horizontal_segments"] += 1
        else:
            stats["sloped_segments"] += 1
        standable[rec["key"]] = rec

    # 只沿可站立段建链：竖墙不把不同高度的地面串成一个“巨型斜坡平台”。
    adjacency = {key: set() for key in standable}
    for key, rec in standable.items():
        for link in (rec["prev"], rec["next"]):
            if link in (None, "", 0, "0"):
                continue
            other = str(link)
            if other in standable and other != key:
                adjacency[key].add(other)
                adjacency[other].add(key)

    components = []
    seen = set()
    for rec in ordered:
        key = rec["key"]
        if key not in standable or key in seen:
            continue
        stack = [key]
        seen.add(key)
        comp = []
        while stack:
            current = stack.pop()
            seg = standable[current]
            comp.append(seg)
            for neighbor in adjacency.get(current, ()):
                if neighbor not in seen:
                    seen.add(neighbor)
                    stack.append(neighbor)
        components.append(comp)

    world_platforms = []
    for comp in components:
        xs = []
        ys = []
        total_len = 0.0
        weighted_y = 0.0
        surfaces = []
        for seg in comp:
            xs.extend((seg["x1"], seg["x2"]))
            ys.extend((seg["y1"], seg["y2"]))
            length = abs(seg["x2"] - seg["x1"])
            mid_y = (seg["y1"] + seg["y2"]) / 2.0
            weighted_y += mid_y * length
            total_len += length
            surfaces.append({
                "x1": seg["x1"], "y1": seg["y1"],
                "x2": seg["x2"], "y2": seg["y2"],
            })
        mean_y = weighted_y / total_len if total_len > 0 else sum(ys) / len(ys)
        world_platforms.append({
            "x_min": float(min(xs)),
            "x_max": float(max(xs)),
            "y": float(mean_y),
            "y_min": float(min(ys)),
            "y_max": float(max(ys)),
            "weight": float(max(total_len, 1e-6)),
            "surfaces": surfaces,
            "foothold_ids": [int(seg["key"]) for seg in comp
                             if str(seg["key"]).lstrip("-").isdigit()],
        })

    # 按 y_band 合并相邻/重叠平台（保留全部原始线段）
    by_band = {}
    for plat in world_platforms:
        band, _ = _world_y_to_band(
            plat["y"], data.get("miniMap"), band_px=band_px,
            layer_offset=layer_offset, y_scale=y_scale, y_offset=y_offset)
        plat["band"] = band
        by_band.setdefault(band, []).append(plat)

    merged = []
    merged_same_band = 0
    for band in sorted(by_band):
        items = sorted(by_band[band], key=lambda p: (p["x_min"], p["x_max"]))
        current = None
        for plat in items:
            if (current is not None
                    and plat["x_min"] <= current["x_max"] + float(merge_gap)):
                merged_same_band += 1
                current["x_max"] = max(current["x_max"], plat["x_max"])
                current["y_min"] = min(current["y_min"], plat["y_min"])
                current["y_max"] = max(current["y_max"], plat["y_max"])
                weight = current["weight"] + plat["weight"]
                current["y"] = ((current["y"] * current["weight"]
                                 + plat["y"] * plat["weight"]) / weight)
                current["weight"] = weight
                current["surfaces"].extend(plat["surfaces"])
                current["foothold_ids"].extend(plat["foothold_ids"])
            else:
                current = {
                    "x_min": plat["x_min"], "x_max": plat["x_max"],
                    "y": plat["y"], "y_min": plat["y_min"],
                    "y_max": plat["y_max"], "weight": plat["weight"],
                    "surfaces": list(plat["surfaces"]),
                    "foothold_ids": list(plat["foothold_ids"]),
                    "band": band,
                }
                merged.append(current)
    stats["world_platforms"] = len(merged)
    stats["merged_same_band"] = merged_same_band
    stats["sloped_or_vertical_ignored"] = stats["vertical_ignored"]
    return merged, stats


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


def _safe_interval(x_min, x_max, margin):
    """平台内扣除边缘安全距离后的可站立/可落点区间。"""
    width = max(0.0, float(x_max) - float(x_min))
    inset = min(float(margin), width * 0.2)
    if width <= 2.0 * inset:
        inset = width * 0.45
    return float(x_min) + inset, float(x_max) - inset


def _physics_nodes(platforms, meta_by_pid):
    """把拓扑平台（屏幕 x）和 meta（世界坐标/原始线段）合成物理节点。

    物理计算统一使用世界坐标：x1/x2/y/raw_lines 都是地图库世界坐标；
    screen_x1/screen_x2 仅用于把算出的起跳点/触发点换回屏幕拓扑 x。
    """
    nodes = []
    for plat in platforms:
        pid = int(plat["platform_id"])
        meta = meta_by_pid.get(pid) or {}
        raw_lines = []
        for seg in meta.get("raw_lines") or meta.get("surfaces") or ():
            try:
                raw_lines.append((float(seg["x1"]), float(seg["y1"]),
                                  float(seg["x2"]), float(seg["y2"])))
            except (KeyError, TypeError, ValueError):
                continue
        nodes.append({
            "id": pid,
            "x1": float(meta.get("world_x_min", plat["x_min"])),
            "x2": float(meta.get("world_x_max", plat["x_max"])),
            "y": float(meta.get("world_y", 0.0)),
            "raw_lines": tuple(raw_lines),
            "screen_x1": float(plat["x_min"]),
            "screen_x2": float(plat["x_max"]),
        })
    return nodes


def _jump_edges(platforms, meta_by_pid, *, screen_width, vx, vy0, gravity,
                max_air_sec, max_down, margin, overlap_tol,
                x_scale=1.0, x_offset=0.0):
    """按物理运动学生成平台间 jump 边（exec=True）。

    x/y 坐标统一在世界坐标系中计算（斜坡表面用 raw_lines 插值），最后把
    起跳点世界 x 投影回拓扑屏幕 x。起跳/落点均在安全边距内、落点在目标
    平台真实表面、且轨迹未被中间平台截获时才建边。
    """
    edges = []
    skipped = Counter()
    scale = float(x_scale) if float(x_scale) > 1e-9 else 1.0
    offset = float(x_offset)
    physics = PhysicsParams.from_values(
        gravity=gravity, jump_vy0=vy0, jump_vx=vx,
        jump_max_air_s=max_air_sec, jump_edge_margin=margin)
    max_travel = physics.jump_vx * physics.jump_max_air_s
    max_up = physics.jump_apex_height
    margin_w = float(margin) / scale
    overlap_tol_w = float(overlap_tol) / scale
    nodes = _physics_nodes(platforms, meta_by_pid)
    ordered = sorted(nodes, key=lambda n: (n["x1"], n["x2"], n["id"]))

    def try_jump(src, dst):
        dy_base = dst["y"] - src["y"]
        if dy_base < -(max_up + 12.0):
            skipped["too_high"] += 1
            return None
        if dy_base > float(max_down):
            skipped["too_far_down"] += 1
            return None
        overlap = min(src["x2"], dst["x2"]) - max(src["x1"], dst["x1"])
        gap = max(0.0, -overlap)
        if gap > max_travel + overlap_tol_w + 1e-6:
            return None
        src_safe = safe_interval(src, margin_w)
        dst_safe = safe_interval(dst, margin_w)
        if gap > 1e-6:
            directions = ["right" if (dst["x1"] + dst["x2"])
                          >= (src["x1"] + src["x2"]) else "left"]
        else:
            directions = ["none", "right", "left"]
        best = None
        for direction in directions:
            sign = 0.0 if direction == "none" \
                else (1.0 if direction == "right" else -1.0)
            if direction == "none":
                lo = max(src_safe[0], dst_safe[0])
                hi = min(src_safe[1], dst_safe[1])
                if lo > hi + 1e-6:
                    skipped["no_launch_window"] += 1
                    continue
                launches = [(lo + hi) / 2.0]
            else:
                air0 = air_time_to_y(dst["y"] - src["y"],
                                     physics.jump_vy0, physics.gravity)
                if air0 is None:
                    skipped["unreachable"] += 1
                    continue
                travel0 = physics.jump_vx * min(
                    physics.jump_max_air_s, air0)
                dst_center = (dst["x1"] + dst["x2"]) / 2.0
                launches = [
                    dst_safe[0] - sign * travel0,
                    dst_safe[1] - sign * travel0,
                    dst_center - sign * travel0,
                ]
            for raw_launch in launches:
                launch = min(src_safe[1], max(src_safe[0], raw_launch))
                if not platform_contains(src, launch, 0.5):
                    continue
                launch_y = platform_surface_y(src, launch)
                # 斜坡落点：迭代用目标平台真实表面高度求落点，直到稳定
                air = air_time_to_y(dst["y"] - src["y"],
                                    physics.jump_vy0, physics.gravity)
                travel = physics.jump_vx * min(
                    physics.jump_max_air_s, air) if (sign and air) else 0.0
                landing = launch + sign * travel
                landing_y = platform_surface_y(dst, landing)
                for _ in range(3):
                    air = air_time_to_y(landing_y - launch_y,
                                        physics.jump_vy0, physics.gravity)
                    if air is None or air <= 0.0:
                        break
                    travel_new = physics.jump_vx * min(
                        physics.jump_max_air_s, air) if sign else 0.0
                    landing_new = launch + sign * travel_new
                    landing_y_new = platform_surface_y(dst, landing_new)
                    landing = landing_new
                    if abs(landing_y_new - landing_y) < 1e-6:
                        landing_y = landing_y_new
                        break
                    landing_y = landing_y_new
                if air is None or air <= 0.0:
                    skipped["unreachable"] += 1
                    continue
                if not landing_valid(dst, landing, margin=margin_w):
                    skipped["landing_outside"] += 1
                    continue
                air = air_time_to_y(landing_y - launch_y,
                                    physics.jump_vy0, physics.gravity)
                if air is None or air <= 0.0:
                    skipped["unreachable"] += 1
                    continue
                # 用最终表面高度再算一次落点，斜坡上保持一致
                travel = physics.jump_vx * min(
                    physics.jump_max_air_s, air) if sign else 0.0
                landing = launch + sign * travel
                landing_y = platform_surface_y(dst, landing)
                if not landing_valid(dst, landing, margin=margin_w):
                    skipped["landing_outside"] += 1
                    continue
                if trajectory_intercepted(
                        launch, launch_y, landing_y,
                        direction if direction != "none" else "none",
                        physics, nodes, exclude_ids=(src["id"], dst["id"]),
                        x_margin=max(1.0, 6.0 / scale),
                        y_margin=max(1.0, 4.0 / scale)):
                    skipped["blocked"] += 1
                    continue
                sx = round(launch * scale + offset, 1)
                sx = min(src["screen_x2"], max(src["screen_x1"], sx))
                width_src = max(1e-6, src_safe[1] - src_safe[0])
                width_dst = max(1e-6, dst_safe[1] - dst_safe[0])
                margin_launch = min(launch - src_safe[0],
                                    src_safe[1] - launch)
                margin_land = min(landing - dst_safe[0],
                                  dst_safe[1] - landing)
                score = min(1.0, 0.55
                            + 0.25 * min(1.0,
                                         max(0.0, margin_land)
                                         / (width_dst * 0.5))
                            + 0.20 * min(1.0,
                                         max(0.0, margin_launch)
                                         / (width_src * 0.5)))
                dy_actual = landing_y - launch_y
                if dy_actual < -8.0:
                    kind = "jump_up"
                elif dy_actual > 20.0:
                    kind = "jump_drop"
                else:
                    kind = "jump_side"
                candidate = (float(score), {
                    "from": src["id"], "to": dst["id"],
                    "type": "jump", "x": float(sx), "exec": True,
                    "kind": kind,
                })
                if best is None or candidate[0] > best[0]:
                    best = candidate
        return None if best is None else best[1]

    for index, left in enumerate(ordered):
        for right in ordered[index + 1:]:
            gap = max(0.0, max(left["x1"], right["x1"])
                      - min(left["x2"], right["x2"]))
            if gap > max_travel + overlap_tol_w + 1.0:
                continue
            edge = try_jump(left, right)
            if edge is not None:
                edges.append(edge)
            edge = try_jump(right, left)
            if edge is not None:
                edges.append(edge)
    return edges, skipped


def _drop_edges(platforms, meta_by_pid, *, x_scale=1.0, x_offset=0.0,
                min_dy=DEFAULT_DOWN_JUMP_MIN_DY,
                max_dy=DEFAULT_JUMP_MAX_DOWN,
                min_overlap=DEFAULT_DOWN_JUMP_MIN_OVERLAP,
                trigger_margin=DEFAULT_DOWN_JUMP_TRIGGER_MARGIN):
    """按物理下跳条件生成 drop 边（exec=True，对应 FSM 的按住下+跳）。

    上下平台共同区间收缩安全边距取触发 x，用斜坡真实表面计算落差；同一
    竖直通道内若有中间平台会先接住角色，``vertical_ray_blocked`` 直接过滤。
    输出拓扑要求的 drop 区间 [x_min, x_max]（中点由 FSM 走过去执行下跳）。
    """
    edges = []
    skipped = Counter()
    scale = float(x_scale) if float(x_scale) > 1e-9 else 1.0
    offset = float(x_offset)
    nodes = _physics_nodes(platforms, meta_by_pid)
    for upper in nodes:
        for lower in nodes:
            if upper["id"] == lower["id"]:
                continue
            drop_base = lower["y"] - upper["y"]
            if not (float(min_dy) <= drop_base <= float(max_dy)):
                continue
            lo = max(upper["x1"], lower["x1"])
            hi = min(upper["x2"], lower["x2"])
            if hi - lo < float(min_overlap):
                skipped["too_narrow"] += 1
                continue
            safe_lo = lo + float(trigger_margin)
            safe_hi = hi - float(trigger_margin)
            if safe_hi <= safe_lo:
                skipped["too_narrow"] += 1
                continue
            lower_center = (lower["x1"] + lower["x2"]) / 2.0
            trigger_x = min(safe_hi, max(safe_lo, lower_center))
            src_y = platform_surface_y(upper, trigger_x)
            dst_y = platform_surface_y(lower, trigger_x)
            drop = dst_y - src_y
            if not (float(min_dy) <= drop <= float(max_dy)):
                continue
            if vertical_ray_blocked(
                    trigger_x, src_y, dst_y, nodes,
                    exclude_ids=(upper["id"], lower["id"]),
                    x_margin=max(1.0, 4.0 / scale),
                    y_margin=max(1.0, 6.0 / scale)):
                skipped["blocked"] += 1
                continue
            sx = trigger_x * scale + offset
            width = max(0.5, upper["screen_x2"] - upper["screen_x1"])
            half = min(20.0, max(0.4, width * 0.2))
            x_min = max(upper["screen_x1"], sx - half)
            x_max = min(upper["screen_x2"], sx + half)
            if x_max - x_min < 0.2:
                # 极窄平台退化为整段平台区间；仍保证 x_min < x_max
                x_min = upper["screen_x1"]
                x_max = upper["screen_x2"]
            x_min = round(float(x_min), 1)
            x_max = round(float(x_max), 1)
            if x_max <= x_min:
                skipped["invalid_interval"] += 1
                continue
            if not (upper["screen_x1"] - 1e-6 <= (x_min + x_max) / 2.0
                    <= upper["screen_x2"] + 1e-6):
                skipped["invalid_interval"] += 1
                continue
            edges.append({
                "from": upper["id"], "to": lower["id"],
                "type": "drop", "x_min": x_min, "x_max": x_max,
                "x": round((x_min + x_max) / 2.0, 1),
                "exec": True, "kind": "down_jump",
            })
    return edges, skipped


def convert_map_data(data, *, source_name="", screen_width=DEFAULT_SCREEN_WIDTH,
                     x_scale=0.0, x_offset=0.0, minimap_y_scale=1.0,
                     minimap_y_offset=0.0, band_px=DEFAULT_BAND_PX,
                     layer_offset=DEFAULT_LAYER_OFFSET,
                     ladder_y_tol=DEFAULT_LADDER_Y_TOL,
                     ladder_x_tol=DEFAULT_LADDER_X_TOL,
                     merge_gap=DEFAULT_MERGE_GAP, calibrated=False,
                     fit_minimap_y=False,
                     jump_vx=DEFAULT_JUMP_VX,
                     jump_vy0=DEFAULT_JUMP_VY0,
                     jump_gravity=DEFAULT_JUMP_GRAVITY,
                     jump_max_air_sec=DEFAULT_JUMP_MAX_AIR_SEC,
                     jump_max_down=DEFAULT_JUMP_MAX_DOWN,
                     jump_margin=DEFAULT_JUMP_MARGIN,
                     jump_overlap_tol=DEFAULT_JUMP_OVERLAP_TOL,
                     down_jump_min_dy=DEFAULT_DOWN_JUMP_MIN_DY,
                     down_jump_min_overlap=DEFAULT_DOWN_JUMP_MIN_OVERLAP,
                     down_jump_trigger_margin=DEFAULT_DOWN_JUMP_TRIGGER_MARGIN):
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
    if jump_vx <= 0 or jump_gravity <= 0 or jump_max_air_sec <= 0:
        return _fail("jump_vx / jump_gravity / jump_max_air_sec 必须 > 0")

    minimap = data.get("miniMap")
    valid_mm, mm_reason = _valid_minimap(minimap)
    if not valid_mm:
        return _fail(mm_reason, skippable=True)

    # 画布高度超过运行时小地图可见高度时，按可见高度等比收缩到 ROI：
    # 只缩不放（正常高度画布保持 1.0），避免 y_band 超出分层坐标系被整图拒载。
    effective_y_scale = float(minimap_y_scale)
    if fit_minimap_y and effective_y_scale == 1.0 and minimap_y_offset == 0.0:
        canvas_h = _num(minimap.get("canvasHeight"), 0.0) or 0.0
        visible_h = _visible_roi_height()
        if canvas_h > visible_h:
            effective_y_scale = visible_h / canvas_h

    world_platforms, stats = _foothold_platforms(
        data, band_px=band_px, layer_offset=layer_offset,
        y_scale=effective_y_scale, y_offset=minimap_y_offset,
        merge_gap=merge_gap)
    if not world_platforms:
        return _fail("没有可站立的 foothold 平台", stats, skippable=True)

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
    for plat in world_platforms:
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
            "surfaces": list(plat["surfaces"]),
            "foothold_ids": list(plat.get("foothold_ids") or ()),
            "world_x_min": float(plat["x_min"]),
            "world_x_max": float(plat["x_max"]),
            "world_y": float(plat["y"]),
            "world_y_min": float(plat["y_min"]),
            "world_y_max": float(plat["y_max"]),
            "weight": max(1e-6, float(plat["x_max"] - plat["x_min"])),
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
                current["surfaces"].extend(plat["surfaces"])
                current["foothold_ids"].extend(plat["foothold_ids"])
                current["world_x_min"] = min(current["world_x_min"],
                                             plat["world_x_min"])
                current["world_x_max"] = max(current["world_x_max"],
                                             plat["world_x_max"])
                current["world_y_min"] = min(current["world_y_min"],
                                             plat["world_y_min"])
                current["world_y_max"] = max(current["world_y_max"],
                                             plat["world_y_max"])
                weight = current["weight"] + plat["weight"]
                current["world_y"] = (
                    current["world_y"] * current["weight"]
                    + plat["world_y"] * plat["weight"]) / weight
                current["weight"] = weight
                merged_same_band += 1
            else:
                current = {
                    "y_band": band, "x_min": plat["x_min"],
                    "x_max": plat["x_max"],
                    "surfaces": list(plat["surfaces"]),
                    "foothold_ids": list(plat["foothold_ids"]),
                    "world_x_min": plat["world_x_min"],
                    "world_x_max": plat["world_x_max"],
                    "world_y": plat["world_y"],
                    "world_y_min": plat["world_y_min"],
                    "world_y_max": plat["world_y_max"],
                    "weight": plat["weight"],
                }
                merged.append(current)
    stats["merged_same_band"] = stats.get("merged_same_band", 0) + merged_same_band

    platforms = []
    meta_by_pid = {}
    for item in sorted(merged, key=lambda p: (p["y_band"], p["x_min"], p["x_max"])):
        x_min = round(float(item["x_min"]), 1)
        x_max = round(float(item["x_max"]), 1)
        if x_max <= x_min:
            dropped_narrow += 1
            continue
        pid = len(platforms) + 1
        raw_lines = [
            [float(s["x1"]), float(s["y1"]),
             float(s["x2"]), float(s["y2"])]
            for s in item["surfaces"]
        ]
        foothold_ids = sorted({int(v) for v in item.get("foothold_ids") or ()})
        platform = {
            "platform_id": pid,
            "y_band": int(item["y_band"]),
            "x_min": x_min,
            "x_max": x_max,
            # 阶段 C：原始 foothold 世界坐标与斜坡线段（surface_y_at 用）
            "raw_lines": raw_lines,
            "world_x_min": round(float(item["world_x_min"]), 3),
            "world_x_max": round(float(item["world_x_max"]), 3),
            "world_y": round(float(item["world_y"]), 3),
            "world_y_min": round(float(item["world_y_min"]), 3),
            "world_y_max": round(float(item["world_y_max"]), 3),
            "foothold_ids": foothold_ids,
        }
        platforms.append(platform)
        meta_by_pid[pid] = {
            "surfaces": item["surfaces"],
            "raw_lines": raw_lines,
            "foothold_ids": foothold_ids,
            "world_x_min": float(item["world_x_min"]),
            "world_x_max": float(item["world_x_max"]),
            "world_y": float(item["world_y"]),
            "world_y_min": float(item["world_y_min"]),
            "world_y_max": float(item["world_y_max"]),
        }
    platform_by_id = {p["platform_id"]: p for p in platforms}
    stats["dropped_narrow"] = dropped_narrow
    stats["platforms"] = len(platforms)
    if not platforms:
        return _fail("转换后没有可用平台（坐标全部落在有效范围外？）", stats)

    # 梯绳 → 有向边：端点匹配平台表面在梯绳 x 处的真实高度（斜段插值），
    # 再用最终 platform_id 连边。
    ladder_edges = 0
    rope_edges = 0
    skipped = Counter()
    raw_ropes = data.get("ladderRopes")
    ropes = raw_ropes if isinstance(raw_ropes, list) else []
    edges = []
    seen_edges = set()

    def endpoint_match(pid, target_y):
        meta = meta_by_pid[pid]
        ys = _surface_ys(meta["surfaces"], x, float(ladder_x_tol))
        if not ys:
            ys = [meta["world_y"]]
        matched = min(ys, key=lambda value: abs(value - target_y))
        return abs(matched - target_y), matched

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
            pid for pid, meta in meta_by_pid.items()
            if meta["world_x_min"] - float(ladder_x_tol)
            <= x <= meta["world_x_max"] + float(ladder_x_tol)
        ]
        if not candidates:
            skipped["no_platform_at_x"] += 1
            continue
        top_pid = min(candidates,
                      key=lambda pid: endpoint_match(pid, y_top)[0])
        bot_pid = min(candidates,
                      key=lambda pid: endpoint_match(pid, y_bottom)[0])
        top_dist, top_surface_y = endpoint_match(top_pid, y_top)
        bot_dist, bot_surface_y = endpoint_match(bot_pid, y_bottom)
        if (top_dist > float(ladder_y_tol)
                or bot_dist > float(ladder_y_tol)):
            skipped["endpoint_too_far"] += 1
            continue
        if bot_surface_y <= top_surface_y:
            skipped["invalid_vertical_order"] += 1
            continue
        if top_pid == bot_pid:
            skipped["same_platform"] += 1
            continue
        top_plat = platform_by_id[top_pid]
        bot_plat = platform_by_id[bot_pid]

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

    # 跳跃边：按物理运动学（世界坐标 + 斜坡表面）在平台间生成可执行 jump 边。
    jump_edges = 0
    jump_skipped = Counter()
    if len(platforms) >= 2:
        jump_list, jump_skipped = _jump_edges(
            platforms, meta_by_pid, screen_width=float(screen_width),
            vx=float(jump_vx), vy0=float(jump_vy0),
            gravity=float(jump_gravity),
            max_air_sec=float(jump_max_air_sec),
            max_down=float(jump_max_down), margin=float(jump_margin),
            overlap_tol=float(jump_overlap_tol),
            x_scale=scale, x_offset=offset)
        for edge in jump_list:
            key = (edge["from"], edge["to"], edge["type"], edge["x"])
            if key in seen_edges:
                continue
            seen_edges.add(key)
            edges.append(edge)
            jump_edges += 1

    # 下跳边：上下平台共同区间 + 竖直射线遮挡校验，生成可执行 drop 边。
    drop_edges = 0
    drop_skipped = Counter()
    if len(platforms) >= 2:
        drop_list, drop_skipped = _drop_edges(
            platforms, meta_by_pid, x_scale=scale, x_offset=offset,
            min_dy=float(down_jump_min_dy),
            max_dy=float(jump_max_down),
            min_overlap=float(down_jump_min_overlap),
            trigger_margin=float(down_jump_trigger_margin))
        for edge in drop_list:
            mid = (edge["x_min"] + edge["x_max"]) / 2.0
            key = (edge["from"], edge["to"], edge["type"], round(mid, 1))
            if key in seen_edges:
                continue
            seen_edges.add(key)
            edges.append(edge)
            drop_edges += 1

    def _edge_sort_key(edge):
        x = edge.get("x")
        if x is None:
            x = (float(edge.get("x_min", 0.0))
                 + float(edge.get("x_max", 0.0))) / 2.0
        return (edge["from"], edge["to"], edge["type"], float(x))

    edges.sort(key=_edge_sort_key)
    stats["edges"] = len(edges)
    stats["ladder_edges"] = ladder_edges
    stats["rope_edges"] = rope_edges
    stats["jump_edges"] = jump_edges
    stats["drop_edges"] = drop_edges
    stats["ladder_ropes_total"] = len(ropes)
    stats["skipped_ladders"] = dict(sorted(skipped.items()))
    stats["skipped_jumps"] = dict(sorted(jump_skipped.items()))
    stats["skipped_drops"] = dict(sorted(drop_skipped.items()))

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
                "jump_vx": float(jump_vx),
                "jump_vy0": float(jump_vy0),
                "jump_gravity": float(jump_gravity),
                "jump_max_air_sec": float(jump_max_air_sec),
                "jump_max_down": float(jump_max_down),
                "jump_margin": float(jump_margin),
                "down_jump_min_dy": float(down_jump_min_dy),
                "down_jump_min_overlap": float(down_jump_min_overlap),
                "down_jump_trigger_margin": float(down_jump_trigger_margin),
            },
            "stats": {
                "footholds_total": stats["footholds_total"],
                "horizontal_segments": stats["horizontal_segments"],
                "sloped_segments": stats["sloped_segments"],
                "vertical_ignored": stats["vertical_ignored"],
                "world_platforms": stats["world_platforms"],
                "platforms": stats["platforms"],
                "edges": stats["edges"],
                "ladder_edges": stats["ladder_edges"],
                "rope_edges": stats["rope_edges"],
                "jump_edges": stats["jump_edges"],
                "drop_edges": stats["drop_edges"],
                "ladder_ropes_total": stats["ladder_ropes_total"],
                "skipped_ladders": stats["skipped_ladders"],
                "skipped_jumps": stats["skipped_jumps"],
                "skipped_drops": stats["skipped_drops"],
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
            f"rope={stats.get('rope_edges', 0)}, "
            f"jump={stats.get('jump_edges', 0)}, "
            f"drop={stats.get('drop_edges', 0)}) "
            f"slopes={stats.get('sloped_segments', 0)} "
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
