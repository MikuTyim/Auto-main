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
from dataclasses import dataclass
from typing import Any, Iterable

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

    def summary(self) -> dict[str, Any]:
        """宏观图规模（节点/边数），供日志与自检。"""
        nodes = set(self._adj) | {
            edge.target_map for edges in self._adj.values()
            for edge in edges}
        return {
            "maps": len(nodes),
            "portal_edges": sum(len(v) for v in self._adj.values()),
        }


__all__ = ["WorldRoutePlanner", "WorldRouteStep", "portal_to_step",
           "CROSS_MAP_PORTAL_KIND", "PORTAL_TO_MAP_NULL"]
