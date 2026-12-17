"""跨地图传送门宏观图与换图规划（WorldRoutePlanner）。

职责边界（只做「地图级宏观图」，不做图内走位）：
  · 节点 = ``map_id``，边 = ``type == 2`` 的**可见跨图传送门**；
  · 只筛选 ``type == 2``，排除 ``type == 0`` 出生点、``type == 1`` 脚本/隐藏门，
    以及 ``toMap in (None, 999999999)`` 的占位门；
  · Dijkstra 求「最少跳数」序列，返回每一步的门坐标，供上层做图内导航。

数据来源：``map_data/maps/<mapId>.json`` 的 ``portals`` 数组，字段
``{portalName, type, x, y, toMap, toName}``（世界坐标，可负）。本模块只读
这些字段，不 import torch/OCR，不依赖屏幕拓扑——屏幕坐标接线在阶段 C
（世界坐标反演）落地后再把「门的世界坐标」转成「图内走位目标」。

接口预留（当前引擎尚未接线；方法签名保持稳定，后续接引擎不动这里）：
  · :meth:`next_step(current_map, target_map)` —— 只取「下一步」，便于引擎
    逐帧消费，而不是一次性把整条路线交给执行器。

依赖：仅标准库，便于离线单测。
"""
from __future__ import annotations

import heapq
import json
import math
import os
from dataclasses import dataclass, replace
from typing import Any, Iterable

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _resolve_maps_dir(path=None) -> str:
    raw = str(path if path is not None else "map_data/maps").strip()
    if not raw:
        return ""
    return raw if os.path.isabs(raw) else os.path.join(_ROOT, raw)

#: 可见跨图传送门（普通可见门 type==2；type==1 隐藏/脚本、type==0 出生点排除）
CROSS_MAP_PORTAL_KIND = 2
#: ``toMap`` 的占位值：不指向任何真实地图，不能当跨图出口
PORTAL_TO_MAP_NULL = 999999999


def _as_int(value, default=None):
    if value is None or value == "":
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _as_float(value, default=0.0):
    if value is None or value == "":
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


@dataclass(frozen=True)
class WorldRouteStep:
    """宏观路线中的一步：从 ``source_map`` 走到某扇门，切到 ``target_map``。"""

    source_map: int
    target_map: int
    portal_name: str
    portal_x: float
    portal_y: float
    #: 门所在的源地图平台 id（供上层做图内导航；解算不到时为 None）
    source_platform_id: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_map": self.source_map,
            "target_map": self.target_map,
            "portal_name": self.portal_name,
            "portal_x": round(float(self.portal_x), 1),
            "portal_y": round(float(self.portal_y), 1),
            "source_platform_id": self.source_platform_id,
        }


@dataclass(frozen=True)
class _MacroEdge:
    """宏观图内部边（带门坐标）。"""

    target_map: int
    step: WorldRouteStep


def portal_to_step(source_map, portal, source_platform_id=None) -> WorldRouteStep | None:
    """把一扇传送门（dict 或对象）转成宏观图边；不是可见跨图门返回 None。"""
    try:
        kind = _as_int(getattr(portal, "type", None)
                       if not isinstance(portal, dict) else portal.get("type"))
        target_map = (getattr(portal, "toMap", None)
                      if not isinstance(portal, dict) else portal.get("toMap"))
        name = (getattr(portal, "portalName", "")
                if not isinstance(portal, dict) else portal.get("portalName"))
        x = (getattr(portal, "x", 0.0)
             if not isinstance(portal, dict) else portal.get("x"))
        y = (getattr(portal, "y", 0.0)
             if not isinstance(portal, dict) else portal.get("y"))
    except Exception:                                            # noqa: BLE001
        return None
    # 只收可见跨图门；占位 toMap（None/999999999）排除
    if kind != CROSS_MAP_PORTAL_KIND:
        return None
    target = _as_int(target_map)
    if target is None or target == PORTAL_TO_MAP_NULL:
        return None
    if target == int(source_map):
        return None
    return WorldRouteStep(
        source_map=int(source_map),
        target_map=target,
        portal_name=str(name or ""),
        portal_x=_as_float(x),
        portal_y=_as_float(y),
        source_platform_id=(int(source_platform_id)
                            if source_platform_id is not None else None),
    )


class WorldRoutePlanner:
    """跨地图传送门宏观图 + 最少跳数寻路。

    用法::

        planner = WorldRoutePlanner()
        planner.register_portals(100000000, map_json["portals"])
        planner.register_portals(100000001, another_json["portals"])
        route = planner.find_route(100000000, 100000001)
        if route:
            step = planner.next_step(100000000, 100000001)
    """

    def __init__(self, *, hop_cost: float = 1.0) -> None:
        self.hop_cost = max(1e-6, float(hop_cost))
        #: source_map_id -> list[_MacroEdge]
        self._adj: dict[int, list[_MacroEdge]] = {}
        #: source_map_id -> 已登记的可见跨图门数（调试用）
        self._portal_counts: dict[int, int] = {}

    # ------------------------------------------------------------------
    # 构图
    # ------------------------------------------------------------------
    def register_portals(self, source_map, portals: Iterable[Any],
                         *, source_platform_id=None) -> int:
        """把一张图的 ``portals`` 数组登记进宏观图，返回登记的跨图门数量。"""
        count = 0
        for portal in portals or ():
            step = portal_to_step(source_map, portal, source_platform_id)
            if step is None:
                continue
            self._adj.setdefault(int(source_map), []).append(
                _MacroEdge(target_map=step.target_map, step=step))
            count += 1
        self._portal_counts[int(source_map)] = count
        return count

    def add_portal(self, source_map, portal,
                   *, source_platform_id=None) -> bool:
        """手工登记一扇门（不依赖整张图的 portals 时用）。"""
        step = portal_to_step(int(source_map), portal, source_platform_id)
        if step is None:
            return False
        self._adj.setdefault(int(source_map), []).append(
            _MacroEdge(target_map=step.target_map, step=step))
        return True

    # ------------------------------------------------------------------
    # 寻路
    # ------------------------------------------------------------------
    def find_route(self, start_map, target_map) -> list[WorldRouteStep] | None:
        """Dijkstra 求 ``start_map -> target_map`` 的最少跳数序列。

        同图或不可达时返回 ``[]`` / ``None``。
        """
        start, target = int(start_map), int(target_map)
        if start == target:
            return []
        if start not in self._adj:
            return None
        best: dict[int, float] = {start: 0.0}
        came: dict[int, tuple[int, WorldRouteStep]] = {}
        heap: list[tuple[float, int]] = [(0.0, start)]
        while heap:
            cost, cur = heapq.heappop(heap)
            if cur == target:
                break
            if cost > best.get(cur, float("inf")):
                continue
            for edge in self._adj.get(cur, ()):
                nxt = edge.target_map
                new_cost = cost + self.hop_cost
                if new_cost < best.get(nxt, float("inf")):
                    best[nxt] = new_cost
                    came[nxt] = (cur, edge.step)
                    heapq.heappush(heap, (new_cost, nxt))
        if target not in came:
            return None
        steps: list[WorldRouteStep] = []
        cur = target
        guard = 0
        while cur != start and guard < 10000:
            prev, step = came[cur]
            steps.append(step)
            cur = prev
            guard += 1
        steps.reverse()
        return steps

    def next_step(self, start_map, target_map) -> WorldRouteStep | None:
        """只取「下一步」：便于引擎逐帧消费。"""
        route = self.find_route(start_map, target_map)
        return route[0] if route else None

    # ------------------------------------------------------------------
    # 查询
    # ------------------------------------------------------------------
    def neighbors(self, source_map) -> list[int]:
        """某张图可达的邻接地图 id 列表（去重、保持登记顺序）。"""
        seen: list[int] = []
        for edge in self._adj.get(int(source_map), ()):
            if edge.target_map not in seen:
                seen.append(edge.target_map)
        return seen

    def outgoing_steps(self, source_map) -> list[WorldRouteStep]:
        """某张图所有可见跨图门（按登记顺序）；懒加载引擎逐节点展开用。"""
        return [edge.step for edge in self._adj.get(int(source_map), ())]

    def portal_count(self, source_map) -> int:
        return int(self._portal_counts.get(int(source_map), 0))

    def edge_count(self) -> int:
        return sum(len(v) for v in self._adj.values())

    def summary(self) -> dict[str, Any]:
        """宏观图规模（节点/边数），供日志与自检。"""
        nodes = set(self._adj) | {
            edge.target_map for edges in self._adj.values()
            for edge in edges}
        return {
            "maps": len(nodes),
            "portal_edges": sum(len(v) for v in self._adj.values()),
        }


# ---------------------------------------------------------------------------
# 世界坐标 → 屏幕拓扑映射（复用转换工具写进 topology.conversion 的投影参数）
# ---------------------------------------------------------------------------
def _world_x_to_screen(world_x, projection):
    try:
        scale = float(projection.get("x_scale"))
        offset = float(projection.get("x_offset", 0.0))
    except (TypeError, ValueError, AttributeError):
        return None
    if not math.isfinite(scale) or abs(scale) < 1e-12:
        return None
    return float(world_x) * scale + offset


def _world_y_to_band(world_y, minimap, projection):
    """世界 y → 运行时 minimap 层 key；缺 minimap/投影字段返回 None。"""
    try:
        height = float(minimap["height"])
        canvas_h = float(minimap["canvasHeight"])
        center_y = float(minimap.get("centerY") or 0.0)
        band_px = float(projection.get("band_px") or 3.0)
        layer_offset = int(projection.get("layer_offset") or 1000)
        y_scale = float(projection.get("minimap_y_scale", 1.0))
        y_offset = float(projection.get("minimap_y_offset", 0.0))
    except (KeyError, TypeError, ValueError, AttributeError):
        return None
    if height <= 0 or canvas_h <= 0 or band_px <= 0:
        return None
    canvas_y = (float(world_y) + center_y) * canvas_h / height
    canvas_y = max(0.0, min(canvas_h, canvas_y))
    roi_y = canvas_y * y_scale + y_offset
    return int(layer_offset) + int(math.floor(roi_y / band_px))


def resolve_portal_platform(topology, map_record, portal_x, portal_y):
    """把传送门世界坐标解析成当前屏幕拓扑的 platform_id；解析不到返回 None。

    依赖拓扑 JSON 的 ``conversion.projection``（转换工具写入）与地图库
    ``miniMap`` 元数据；旧拓扑没有投影信息时安全返回 None（阶段 C 前的过渡）。
    """
    if topology is None or not getattr(topology, "platforms", None):
        return None
    conv = getattr(topology, "conversion", None)
    projection = (conv.get("projection")
                  if isinstance(conv, dict) else None)
    if not isinstance(projection, dict):
        return None
    sx = _world_x_to_screen(portal_x, projection)
    if sx is None:
        return None
    minimap = (map_record or {}).get("miniMap") if isinstance(map_record, dict) \
        else None
    band = _world_y_to_band(portal_y, minimap or {}, projection)
    if band is not None:
        node = topology.node_for(band, None, x=sx)
        if node is not None:
            return int(node.platform_id)
    # 兜底：层带量化可能有偏差，按包含 x 的平台里挑层带最近的一个
    candidates = []
    try:
        for node in topology.platforms:
            if not node.contains_x(sx):
                continue
            diff = (abs(int(node.y_band) - int(band))
                    if band is not None else 0)
            candidates.append((diff, int(node.platform_id)))
    except Exception:                                            # noqa: BLE001
        return None
    if not candidates:
        return None
    candidates.sort()
    return candidates[0][1]


class MapRouteRuntime:
    """运行时跨图寻路服务：按需加载 map_data/maps，只在展开节点时读盘。

    与 :class:`WorldRoutePlanner` 的分工：Planner 是纯内存图算法；Runtime 负责
    文件懒加载、路线缓存、当前地图跟踪，以及把宏观门坐标落到图内拓扑平台。
    """

    def __init__(self, maps_dir=None, *, hop_cost: float = 1.0) -> None:
        self.maps_dir = _resolve_maps_dir(maps_dir)
        self.planner = WorldRoutePlanner(hop_cost=hop_cost)
        self.current_map: int | None = None
        self._records: dict[int, dict | None] = {}
        self._loaded: set[int] = set()
        self._route_cache: dict[tuple[int, int], list[WorldRouteStep] | None] = {}
        self.errors: list[str] = []

    # ---------- 懒加载 ----------
    def get_map_record(self, map_id) -> dict | None:
        """读并缓存 ``map_data/maps/<mapId>.json``；缺失/坏 JSON 返回 None。"""
        key = _as_int(map_id)
        if key is None:
            return None
        if key in self._records:
            return self._records[key]
        path = os.path.join(self.maps_dir, f"{key}.json")
        record = None
        try:
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data, dict):
                record = data
            else:
                self.errors.append(f"{key}.json 不是 JSON 对象")
        except FileNotFoundError:
            pass
        except Exception as e:                                   # noqa: BLE001
            self.errors.append(f"读取地图库 {key}.json 失败: {e}")
        self._records[key] = record
        return record

    def ensure_map(self, map_id) -> bool:
        """确保一张图的 portals 已登记到宏观图。"""
        key = _as_int(map_id)
        if key is None:
            return False
        if key in self._loaded:
            return True
        self._loaded.add(key)
        record = self.get_map_record(key)
        if record is None:
            return False
        self.planner.register_portals(key, record.get("portals") or ())
        return True

    def set_current_map(self, map_id) -> int:
        key = _as_int(map_id)
        self.current_map = key
        if key is not None:
            self.ensure_map(key)
        return key or 0

    # ---------- 寻路 ----------
    def find_route(self, start_map, target_map) -> list[WorldRouteStep] | None:
        """懒加载 Dijkstra 最少跳数路线；同图 []、不可达/缺图 None。"""
        start = _as_int(start_map)
        target = _as_int(target_map)
        if start is None or target is None:
            return None
        if start == target:
            return []
        cache_key = (start, target)
        if cache_key in self._route_cache:
            cached = self._route_cache[cache_key]
            return list(cached) if cached is not None else None
        best: dict[int, float] = {start: 0.0}
        came: dict[int, tuple[int, WorldRouteStep]] = {}
        heap: list[tuple[float, int]] = [(0.0, start)]
        done: set[int] = set()
        hop = self.planner.hop_cost
        while heap:
            cost, cur = heapq.heappop(heap)
            if cur in done:
                continue
            done.add(cur)
            if cur == target:
                break
            if cost > best.get(cur, float("inf")):
                continue
            self.ensure_map(cur)
            for step in self.planner.outgoing_steps(cur):
                nxt = step.target_map
                if nxt in done:
                    continue
                new_cost = cost + hop
                if new_cost < best.get(nxt, float("inf")):
                    best[nxt] = new_cost
                    came[nxt] = (cur, step)
                    heapq.heappush(heap, (new_cost, nxt))
        if target not in came:
            self._route_cache[cache_key] = None
            return None
        steps: list[WorldRouteStep] = []
        cur = target
        guard = 0
        while cur != start and guard < 10000:
            prev, step = came[cur]
            steps.append(step)
            cur = prev
            guard += 1
        steps.reverse()
        self._route_cache[cache_key] = steps
        return list(steps)

    def next_step(self, start_map, target_map) -> WorldRouteStep | None:
        route = self.find_route(start_map, target_map)
        return route[0] if route else None

    # ---------- 拓扑映射 ----------
    def resolve_step_platform(self, topology, step):
        """给宏观路线第一步补 source_platform_id（解析不到时原样返回）。"""
        if step is None or topology is None:
            return step
        if step.source_platform_id is not None:
            return step
        record = self.get_map_record(step.source_map)
        pid = resolve_portal_platform(topology, record,
                                      step.portal_x, step.portal_y)
        if pid is None:
            return step
        return replace(step, source_platform_id=int(pid))

    def plan_to(self, topology, target_map, start_map=None):
        """面向引擎的入口：从当前图出发，返回补好平台 id 的下一步（或 None）。"""
        start = _as_int(start_map)
        if start is None and topology is not None:
            conv = getattr(topology, "conversion", None)
            if isinstance(conv, dict):
                start = _as_int(conv.get("map_id"))
        if start is None:
            start = self.current_map
        if start is None:
            return None
        step = self.next_step(start, target_map)
        return self.resolve_step_platform(topology, step)

    def summary(self) -> dict[str, Any]:
        return {
            "enabled": True,
            "maps_dir": self.maps_dir,
            "current_map": self.current_map,
            "loaded_maps": len(self._loaded),
            "portal_edges": self.planner.edge_count(),
            "cached_routes": len(self._route_cache),
            "errors": len(self.errors),
        }

    def reset(self) -> None:
        self.planner = WorldRoutePlanner(hop_cost=self.planner.hop_cost)
        self._records.clear()
        self._loaded.clear()
        self._route_cache.clear()
        self.errors.clear()


__all__ = ["WorldRoutePlanner", "WorldRouteStep", "MapRouteRuntime",
           "portal_to_step", "resolve_portal_platform",
           "CROSS_MAP_PORTAL_KIND", "PORTAL_TO_MAP_NULL"]
