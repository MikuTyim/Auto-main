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

校验（P0-2）：
  · y_band 必须落在当前分层坐标系的区间内（screen 是 0~ceil(高/带高)，minimap
    是 offset~offset+ceil(小地图高/带高)，auto 取并集），见 _layer_band_ranges；
  · 同一 y_band 允许多个平台（同一层带的左右两段路），但 x 区间重叠时无法用 x
    消歧，按错误处理；
  · edge 的走位落点（ladder/jump 的 x、drop 的区间中点）必须落在 from 平台的
    x_min~x_max 与窗口宽度内；from==to 的自环直接丢弃；
  · 坐标系不一致会让整张拓扑 active=False，并在 errors 里写「拓扑在该分层模式
    下不可用」——按错的 y_band/x 走位比不导航更危险。

示例文件：map_data/topology_example.json 与 map_data/topologies/example_map.json
带 "sample": true，只能当模板复制，TopologyManager.load / preflight 会拒绝把
它当成可挂机拓扑。

保护：任何字段缺失/类型错误/重复 id/未知边类型/指向不存在平台的边都只会被丢弃
并记进 errors，不会抛异常；读文件失败同样降级为空拓扑，不影响主循环。
"""

from __future__ import annotations

import json
import math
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

    def __init__(self, platforms=None, edges=None, errors=None, source="",
                 sample=False):
        self.platforms = list(platforms or ())
        self.edges = list(edges or ())
        self.errors = list(errors or ())
        self.source = str(source or "")
        # 示例/模板拓扑（JSON 里 "sample": true）：能解析、能当文档看，但绝不能
        # 被 F5/F6 或自动识图激活去挂机——示例坐标全是编的，按它走只会掉台。
        self.sample = bool(sample)
        self._by_id = {n.platform_id: n for n in self.platforms}

    @property
    def active(self):
        return bool(self.platforms)

    def error_text(self):
        if not self.errors:
            return ""
        return "; ".join(self.errors[:3])

    # ── 查询 ────────────────────────────────────────────────────────
    def node_for(self, layer_band, feet_y=None, x=None):
        """按运行时 layer key 找节点；找不到再用屏幕带号兜底。

        同一 y_band 可能有多个平台（上下台阶在同一层带里、左右两段互不相连），
        这时必须用当前 x 消歧：只认 contains_x(x) 的那一个。拿不准时返回
        None，让调用方降级“不做边界保护”，绝不随便挑一个去刹车。
        """
        if layer_band is not None:
            try:
                band = int(layer_band)
            except Exception:                                    # noqa: BLE001
                band = None
            if band is not None:
                hit = self._match_band(band, x)
                if hit is not None or x is not None:
                    return hit
        if feet_y is not None:
            band = platform_band(feet_y)
            return self._match_band(band, x)
        return None

    def _match_band(self, band, x):
        matches = [n for n in self.platforms if n.y_band == band]
        if not matches:
            return None
        if len(matches) == 1:
            return matches[0]
        if x is None:
            return None
        inside = [n for n in matches if n.contains_x(x)]
        return inside[0] if len(inside) == 1 else None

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


def _layer_band_ranges():
    """当前分层模式下允许的 y_band 区间列表与模式名。

    为什么按模式分：小地图层 key = MINIMAP_LAYER_KEY_OFFSET + round(my/BAND_PX)，
    量级 1000+；屏幕带号 = floor(脚底Y/PLATFORM_BAND_PX)，量级 0~9。把屏幕带号
    填进小地图拓扑（或反过来）时，运行时永远 node_for 不到，防掉台/换台全部
    静默失效——所以加载时就要挡住。auto 两种都可能，取并集。
    """
    try:
        ref_w, ref_h = cfg.MAP_TOPOLOGY_REF_SIZE
        ref_w, ref_h = float(ref_w), float(ref_h)
    except Exception:                                            # noqa: BLE001
        ref_w, ref_h = 1366.0, 768.0
    ref_w = ref_w if ref_w > 0 else 1366.0
    ref_h = ref_h if ref_h > 0 else 768.0
    try:
        screen_px = max(1.0, float(cfg.PLATFORM_BAND_PX))
    except Exception:                                            # noqa: BLE001
        screen_px = 90.0
    ranges = [(0, int(math.ceil(ref_h / screen_px)) + 1)]
    try:
        offset = int(cfg.MINIMAP_LAYER_KEY_OFFSET)
        roi = tuple(float(v) for v in (cfg.MINIMAP_ROI or ()))
        roi_h = max(0.0, roi[3]) * ref_h if len(roi) >= 4 else 0.0
        mm_px = max(0.5, float(cfg.MINIMAP_LAYER_BAND_PX))
    except Exception:                                            # noqa: BLE001
        offset, roi_h, mm_px = 1000, ref_h * 0.245, 3.0
    span = int(math.ceil(roi_h / mm_px)) + 1 if roi_h > 0 else 64
    ranges.append((offset, offset + max(1, span)))
    mode = str(getattr(cfg, "PLATFORM_LAYER_SOURCE", "auto") or "auto").lower()
    if mode == "screen":
        return [ranges[0]], "screen", ref_w
    if mode == "minimap":
        return [ranges[1]], "minimap", ref_w
    return ranges, "auto", ref_w


def _validate_frame(platforms, edges, errors):
    """校验“坐标系一致性”：不通过时整张拓扑不可用（返回 True）。

    只挡会让运行时静默走错的错：y_band 不在当前分层坐标系、同 band 平台 x 区间
    重叠（node_for 无法用 x 消歧）、edge.x 不在 from 平台的 x 区间/窗口内。
    y_band 相同但 x 区间不重叠是合法用法（同一层带上的左右两段路），不报错。
    """
    ranges, mode, ref_w = _layer_band_ranges()
    fatal = False
    by_id = {n.platform_id: n for n in platforms}
    seen_bands = {}
    for node in platforms:
        inside = any(low <= node.y_band <= high for low, high in ranges)
        if not inside:
            around = "、".join(f"{low}~{high}" for low, high in ranges)
            errors.append(
                f"platforms[{node.platform_id}] y_band={node.y_band} 不在"
                f"{mode} 分层坐标系（{around}）内，拓扑在该分层模式下不可用")
            fatal = True
        for other in seen_bands.get(node.y_band, ()):
            overlap = min(node.x_max, other.x_max) > max(node.x_min, other.x_min)
            if overlap:
                errors.append(
                    f"platforms[{other.platform_id}] 与 platforms[{node.platform_id}]"
                    f" 的 y_band={node.y_band} 重复且 x 区间重叠，无法按 x 消歧，"
                    f"拓扑在该分层模式下不可用")
                fatal = True
        seen_bands.setdefault(node.y_band, []).append(node)

    for index, edge in enumerate(edges):
        node = by_id.get(edge.from_id)
        if node is None:
            continue
        # 走位落点：ladder/jump 是 x，drop 是区间中点（walk_x）。下跳区两侧可以
        # 略微超出平台（贴着边缘起跳是正常打法），所以只校验真正站上去的位置。
        if not node.contains_x(edge.walk_x):
            errors.append(
                f"edges[{index}] {edge.from_id}->{edge.to_id} 的落点 x="
                f"{edge.walk_x:.0f} 不在 from 平台 x_min~x_max"
                f"（{node.x_min:.0f}~{node.x_max:.0f}）内，"
                f"拓扑在该分层模式下不可用")
            fatal = True
        if edge.walk_x < 0 or edge.walk_x > ref_w:
            errors.append(
                f"edges[{index}] {edge.from_id}->{edge.to_id} 的 x 超出窗口宽度"
                f"（0~{ref_w:.0f}），拓扑在该分层模式下不可用")
            fatal = True
    return fatal


def parse_topology(data, source=""):
    """把 dict 解析成 MapTopology；坏条目丢弃并记 errors，绝不抛异常。

    注意分级：字段写坏/指向不存在平台只丢这一条；坐标系不一致（见
    _validate_frame）会让整张拓扑不可用并 active=False——因为按错的 y_band/x
    去走位比不导航更危险（会直接走掉平台）。
    """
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
        if from_id == to_id:
            errors.append(f"edges[{index}] {from_id}->{to_id} 是自环，已丢弃")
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

    sample = bool(isinstance(data, dict) and data.get("sample"))
    if _validate_frame(platforms, edges, errors):
        return MapTopology(errors=errors, source=source, sample=sample)
    return MapTopology(platforms, edges, errors, source, sample=sample)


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
