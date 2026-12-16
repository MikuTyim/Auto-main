"""
小地图平台拓扑（第五阶段）。

为什么要有拓扑：小地图只能告诉“我在第几层”，不能告诉“怎么去下一层”。
本模块把人工标定的平台节点与连通边读进来，给 CombatFSM 提供最短路径，
让它先走到梯子 x 再爬、或走到下跳区再下跳，失败时能清空重算。

数据来源（二选一，都为空则自动降级为第四阶段的纯分层模式）：
  · config.MAP_TOPOLOGY      内联 dict，适合临时调参；
  · config.MAP_TOPOLOGY_PATH 独立 JSON 文件，见 map_data/topology_example.json。

JSON schema：
  {
    "map_name": "Henesys",                       // 可选，仅用于日志
    "platforms": [                               // 平台节点，至少 1 个
      {
        "platform_id": 1,                        // 必填，整数，唯一
        "y_band": 1004,                          // 必填，整数；必须等于运行时 layer key
        "x_min": 200,                            // 必填，平台左边界（画面像素）
        "x_max": 1160                            // 必填，且必须 > x_min
      }
    ],
    "edges": [                                   // 有向边：from -> to
      {"from": 1, "to": 2, "type": "ladder", "x": 640},
      // type=ladder 必填 x（梯子/绳子的水平坐标，按该 x 走过去抓）
      {"from": 2, "to": 1, "type": "drop", "x_min": 300, "x_max": 420},
      // type=drop 必填 x_min/x_max（下跳区间，走到区间中点后按住下+跳）
      {"from": 1, "to": 3, "type": "jump", "x": 700}
      // type=jump 必填 x（跳跃点；走到附近后起跳）
    ]
  }

y_band 怎么填：
  · 用小地图分层（PLATFORM_LAYER_SOURCE=auto/minimap）时，填标定日志/HUD 里
    HUD 显示的 layer 值（形如 1004，已含 MINIMAP_LAYER_KEY_OFFSET）；
  · 用屏幕分层（PLATFORM_LAYER_SOURCE=screen）时，填 floor(脚底Y / PLATFORM_BAND_PX)。

保护：任何字段缺失/类型错误/重复 id/未知边类型/指向不存在平台的边都只会被丢弃
并记进 errors，不会抛异常；读文件失败同样降级为空拓扑，不影响主循环。
"""

from __future__ import annotations

import json
import os
from collections import deque
from dataclasses import dataclass

from . import config as cfg
from .monster_state import platform_band

EDGE_ACTIONS = ("ladder", "drop", "jump")


@dataclass(frozen=True)
class PlatformNode:
    platform_id: int
    y_band: int
    x_min: float
    x_max: float

    @property
    def center_x(self):
        return (self.x_min + self.x_max) / 2.0

    def contains_x(self, x, margin=0.0):
        return (self.x_min + margin) <= float(x) <= (self.x_max - margin)


@dataclass(frozen=True)
class TopoEdge:
    from_id: int
    to_id: int
    action: str
    x: float = 0.0
    x_min: float = 0.0
    x_max: float = 0.0

    @property
    def walk_x(self):
        """走到哪里再执行动作：下跳取区间中点，其余取点坐标。"""
        if self.action == "drop":
            return (self.x_min + self.x_max) / 2.0
        return self.x

    def as_step(self):
        return {
            "action": self.action,
            "x": self.walk_x,
            "x_min": self.x_min,
            "x_max": self.x_max,
            "to": self.to_id,
        }


class MapTopology:
    """平台节点 + 有向连通边；空拓扑 active=False，调用方应回退纯分层模式。"""

    def __init__(self, platforms=None, edges=None, errors=None, source=""):
        self.platforms = list(platforms or ())
        self.edges = list(edges or ())
        self.errors = list(errors or ())
        self.source = str(source or "")
        self._by_id = {n.platform_id: n for n in self.platforms}

    @property
    def active(self):
        return bool(self.platforms)

    def error_text(self):
        if not self.errors:
            return ""
        return "; ".join(self.errors[:3])

    # ── 查询 ────────────────────────────────────────────────────────
    def node_for(self, layer_band, feet_y=None):
        """按运行时 layer key 找节点；找不到再用屏幕带号兜底。"""
        if layer_band is not None:
            try:
                band = int(layer_band)
            except Exception:                                    # noqa: BLE001
                band = None
            if band is not None:
                for node in self.platforms:
                    if node.y_band == band:
                        return node
        if feet_y is not None:
            band = platform_band(feet_y)
            for node in self.platforms:
                if node.y_band == band:
                    return node
        return None

    def get(self, platform_id):
        return self._by_id.get(int(platform_id))

    def neighbors(self, platform_id):
        pid = int(platform_id)
        return [e for e in self.edges if e.from_id == pid]

    def choose_goal(self, current_id, avoid_until=None, now=0.0, exclude=None):
        """挑下一个目标平台：不在避让/冷却里，按层差最近优先。"""
        current = self.get(current_id) if current_id is not None else None
        best, best_score = None, None
        for node in self.platforms:
            if current is not None and node.platform_id == current.platform_id:
                continue
            if avoid_until and avoid_until.get(node.y_band, 0.0) > now:
                continue
            if exclude and exclude.get(node.platform_id, 0.0) > now:
                continue
            if current is None:
                score = (0, node.platform_id)
            else:
                score = (abs(node.y_band - current.y_band), node.platform_id)
            if best_score is None or score < best_score:
                best, best_score = node, score
        return best

    def plan(self, start_id, goal_id):
        """BFS 最短路径；返回 [{action, x, x_min, x_max, to}, ...]，不可达返回 []。"""
        if not self.active or start_id is None or goal_id is None:
            return []
        start, goal = int(start_id), int(goal_id)
        if start == goal:
            return []
        prev = {start: None}
        queue = deque([start])
        while queue:
            pid = queue.popleft()
            for edge in self.neighbors(pid):
                if edge.to_id in prev:
                    continue
                prev[edge.to_id] = (pid, edge)
                if edge.to_id == goal:
                    return _steps_from(prev, goal)
                queue.append(edge.to_id)
        return []


def _steps_from(prev, goal):
    steps = []
    cursor = goal
    while True:
        item = prev.get(cursor)
        if item is None:
            break
        parent, edge = item
        steps.append(edge.as_step())
        cursor = parent
    steps.reverse()
    return steps


def parse_topology(data, source=""):
    """把 dict 解析成 MapTopology；坏条目丢弃并记 errors，绝不抛异常。"""
    errors = []
    platforms = []
    seen_ids = set()
    raw_platforms = data.get("platforms") if isinstance(data, dict) else None
    for index, item in enumerate(raw_platforms or ()):
        try:
            pid = int(item["platform_id"])
            band = int(item["y_band"])
            x_min = float(item["x_min"])
            x_max = float(item["x_max"])
        except Exception as e:                                   # noqa: BLE001
            errors.append(f"platforms[{index}] 字段缺失/类型错误: {e}")
            continue
        if x_max <= x_min:
            errors.append(f"platforms[{index}] x_max<=x_min，已丢弃")
            continue
        if pid in seen_ids:
            errors.append(f"platforms[{index}] platform_id={pid} 重复，已丢弃")
            continue
        seen_ids.add(pid)
        platforms.append(PlatformNode(pid, band, x_min, x_max))

    edges = []
    raw_edges = data.get("edges") if isinstance(data, dict) else None
    for index, item in enumerate(raw_edges or ()):
        try:
            from_id = int(item["from"])
            to_id = int(item["to"])
        except Exception as e:                                   # noqa: BLE001
            errors.append(f"edges[{index}] from/to 缺失: {e}")
            continue
        action = str(item.get("type") or "").strip().lower()
        if action not in EDGE_ACTIONS:
            errors.append(f"edges[{index}] 未知类型 {action!r}，已丢弃")
            continue
        if from_id not in seen_ids or to_id not in seen_ids:
            errors.append(f"edges[{index}] 指向不存在的平台，已丢弃")
            continue
        try:
            if action == "drop":
                x_min = float(item["x_min"])
                x_max = float(item["x_max"])
                if x_max <= x_min:
                    raise ValueError("x_max<=x_min")
                edges.append(TopoEdge(from_id, to_id, action,
                                      x=(x_min + x_max) / 2.0,
                                      x_min=x_min, x_max=x_max))
            else:
                edges.append(TopoEdge(from_id, to_id, action,
                                      x=float(item["x"])))
        except Exception as e:                                   # noqa: BLE001
            errors.append(f"edges[{index}] 坐标缺失/非法: {e}")
    return MapTopology(platforms, edges, errors, source)


def load_topology(path=None, data=None):
    """按“内联 dict 优先、其次 JSON 文件、都没有则空拓扑”的顺序加载。"""
    inline = cfg.MAP_TOPOLOGY if data is None else data
    if inline:
        return parse_topology(inline, source="config.MAP_TOPOLOGY")
    target = cfg.MAP_TOPOLOGY_PATH if path is None else path
    if not target:
        return MapTopology()
    path_text = str(target)
    if not os.path.isabs(path_text):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        path_text = os.path.join(root, path_text)
    try:
        with open(path_text, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
    except Exception as e:                                       # noqa: BLE001
        return MapTopology(errors=[f"读取拓扑 {path_text} 失败: {e}"],
                           source=path_text)
    try:
        return parse_topology(raw, source=path_text)
    except Exception as e:                                       # noqa: BLE001
        return MapTopology(errors=[f"解析拓扑失败: {e}"], source=path_text)
