"""
小地图平台拓扑（第五阶段）。

为什么要有拓扑：小地图只能告诉“我在第几层”，不能告诉“怎么去下一层”。
本模块把人工标定的平台节点与连通边读进来，给 CombatFSM 提供最短路径，
让它先走到梯子 x 再爬、或走到下跳区再下跳，失败时能清空重算。

数据来源（二选一，都为空则自动降级为第四阶段的纯分层模式）：
  · config.MAP_TOPOLOGY      内联 dict，适合临时调参；
  · config.MAP_TOPOLOGY_PATH 独立 JSON 文件，见 map_data/topology_example.json。

可执行边（规划层第一步）：
  · 只有 EXECUTABLE_ACTIONS 里的动作才会被 plan() 走：它必须与
    combat_fsm._execute_step 的真实分支一一对应（ladder=走到 x 按抓梯、
    drop=按住下点跳、jump=点跳）；
  · fall / climb_down / rope 目前没有真实键位与时序，只作为拓扑表达保留，
    解析、校验、as_dict() 画布数据都带上 executable=False，绝不丢弃——
    丢掉它们会让“这张图其实有绳子”的信息在编辑/审计时彻底消失；
  · 规划时这类边直接跳过，所以不会出现“走到绳子位置按抓梯键”的空转。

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
      {"from": 1, "to": 3, "type": "jump", "x": 700},
      // type=jump 必填 x（跳跃点；走到附近后起跳）
      {"from": 3, "to": 4, "type": "rope", "x": 520}
      // type=rope/climb_down/fall 能解析、能画、但不参与规划（见上）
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
  · 非 executable 边的落点问题只记 errors 不阻断（它本来就不参与规划，坐标
    写歪最多是画布数据显示难看，不该让整张图导航失效）；
  · 坐标系不一致会让整张拓扑 active=False，并在 errors 里写「拓扑在该分层模式
    下不可用」——按错的 y_band/x 走位比不导航更危险。

规划（第一步：Dijkstra + 失败惩罚 + 禁用边）：
  · plan() 用 Dijkstra 而不是 BFS：边代价 = 1 + 该边实例的失败惩罚，
    所以“走得通但失败过”的边会被自动让位给多一段的绕行；
  · 失败惩罚只在内存里（edge_penalties），换图/换线必须清空——旧图的失败经验
    套到新图只会把好好的路让开。key 是 (action, from, to, round(walk_x))：
    同一对平台之间可以有多条同动作边（两把相邻的梯子），不能合并；
  · 惩罚阶梯 2^n-1（1/3/7…）并以 NAV_EDGE_PENALTY_CAP 封顶；
  · 禁用边按 (action, from, to) 拉黑，规划直接跳过；持久化在拓扑 JSON 同目录的
    nav_state.json（不写回地图 JSON），先写 .tmp 再 os.replace 原子替换，
    文件缺失/半截内容只降级为空表并记 state_errors，不影响主循环；
  · sidecar 按地图名分组（maps.<地图名>.disabled_edges）：同一目录里多张图的
    platform_id 都从 1 开始，平铺会互相污染。
  · 同一分组里的 maps.<地图名>.route 是巡逻航点（第二步控制台用）：
    {"enabled": bool, "waypoints": [[x, band], ...]}，与禁用边共用一份 sidecar
    与同一套原子写，但两块内容互不覆盖——写禁用边不能把航点冲掉（反之亦然）。

示例文件：map_data/topology_example.json 与 map_data/topologies/example_map.json
带 "sample": true，只能当模板复制，TopologyManager.load / preflight 会拒绝把
它当成可挂机拓扑。

保护：任何字段缺失/类型错误/重复 id/未知边类型/指向不存在平台的边都只会被丢弃
并记进 errors，不会抛异常；读文件失败同样降级为空拓扑，不影响主循环。
"""

from __future__ import annotations

import heapq
import json
import math
import os
import time
from dataclasses import dataclass

from . import config as cfg
from .monster_state import platform_band

# 可执行动作：必须与 combat_fsm._execute_step 的真实分支逐一对应。
# ladder → 走到 x 按抓梯键；drop → 按住下+点跳；jump → 走到 x 点跳。
EXECUTABLE_ACTIONS = ("ladder", "drop", "jump")
# 可解析动作：可执行动作 + 目前没有键位的拓扑表达动作（fall/climb_down/rope）。
KNOWN_ACTIONS = EXECUTABLE_ACTIONS + ("fall", "climb_down", "rope")
# 向后兼容：旧代码把 EDGE_ACTIONS 当“能解析的动作集合”用。
EDGE_ACTIONS = KNOWN_ACTIONS

NAV_STATE_VERSION = 1
DEFAULT_NAV_STATE_FILENAME = "nav_state.json"
# sidecar 首次 poll 的哨兵：与“文件不存在（None）”区分，保证 attach 后立刻读一次。
_UNPOLLED = object()
# 位置感知寻路里平台内 X 的合并精度（像素）：避免浮点噪声把状态数放大。
_X_PRECISION = 2


def edge_instance_key(action, from_id, to_id, walk_x):
    """边实例 key：(action, from, to, round(walk_x))。

    为什么带 walk_x：同一对平台之间常有多条同动作边（两把并排的梯子），
    只按 (action,from,to) 会把两条边的失败经验并成一条，惩罚也就落错地方。
    """
    return (str(action), int(from_id), int(to_id), int(round(float(walk_x))))


def edge_disabled_key(action, from_id, to_id):
    """禁用边 key：(action, from, to)；不看 x，方便人工在 sidecar 里拉黑整条边。"""
    return (str(action), int(from_id), int(to_id))


def nav_state_path(topology_path, filename=None):
    """sidecar 路径：固定放在拓扑 JSON 同目录，只取文件名的 basename。

    为什么强制同目录：地图 JSON 常按目录分发（map_data/topologies/*.json），
    同目录才方便整包拷走；filename 里带路径（绝对/相对）一律拍平成文件名，
    避免误写到工作目录或用户目录。
    """
    name = str(filename if filename is not None
               else getattr(cfg, "NAV_STATE_FILENAME",
                            DEFAULT_NAV_STATE_FILENAME) or "").strip()
    name = os.path.basename(name) or DEFAULT_NAV_STATE_FILENAME
    directory = os.path.dirname(os.path.abspath(str(topology_path)))
    return os.path.join(directory, name)


def _disabled_entries(block, errors, where):
    """把一段 disabled_edges 数据规整成 [(action, from, to)]，坏条目只记录不抛。"""
    raw = block.get("disabled_edges") if isinstance(block, dict) else None
    out = []
    for index, item in enumerate(raw or ()):
        try:
            if isinstance(item, dict):
                action = str(item["action"]).strip().lower()
                from_id, to_id = int(item["from"]), int(item["to"])
            else:
                action = str(item[0]).strip().lower()
                from_id, to_id = int(item[1]), int(item[2])
        except Exception as e:                                   # noqa: BLE001
            errors.append(f"{where} disabled_edges[{index}] 字段非法: {e}")
            continue
        if not action:
            errors.append(f"{where} disabled_edges[{index}] 缺少 action，已忽略")
            continue
        out.append((action, from_id, to_id))
    return out


def normalize_route(data, errors=None):
    """把 sidecar/控制台命令里的 route 块规整成 {"enabled", "waypoints"}。

    航点格式 [x, band]：x 必填（画面像素），band 可空（None=不限定层）。
    坏航点只丢这一条并记 errors，绝不抛异常——nav_state.json 是人工也会改的
    文件，半截数据不能把整段巡逻打断；返回值一定是可直接快照的纯数据，
    不含 tuple/自定义对象，控制台拿去序列化不会踩类型。
    """
    out = {"enabled": False, "waypoints": []}
    if not isinstance(data, dict):
        if errors is not None and data:
            errors.append("route 不是 JSON 对象，已忽略")
        return out
    out["enabled"] = bool(data.get("enabled"))
    raw = data.get("waypoints")
    if raw is None:
        return out
    if not isinstance(raw, (list, tuple)):
        if errors is not None:
            errors.append("route.waypoints 不是列表，已忽略")
        return out
    for index, item in enumerate(raw):
        try:
            if isinstance(item, dict):
                x = float(item["x"])
                band = item.get("band")
            else:
                x = float(item[0])
                band = item[1] if len(item) > 1 else None
        except Exception as e:                                   # noqa: BLE001
            if errors is not None:
                errors.append(f"route.waypoints[{index}] 字段非法: {e}")
            continue
        if not math.isfinite(x):
            if errors is not None:
                errors.append(f"route.waypoints[{index}] x 不是有限数，已忽略")
            continue
        if band is None:
            band_value = None
        else:
            try:
                band_value = int(band)
            except Exception as e:                               # noqa: BLE001
                if errors is not None:
                    errors.append(f"route.waypoints[{index}] band 非法: {e}")
                continue
        out["waypoints"].append([x, band_value])
    return out


class NavStateFile:
    """一张地图的导航状态 sidecar（nav_state.json）读写。

    写：先写 `<path>.tmp` 再 os.replace——读方（热重载/人工查看）永远看不到
    半截 JSON；读：文件不存在、被截断、结构不对都只返回空表 + 错误文本，
    绝不抛异常、也绝不覆盖读取失败的文件（覆盖会丢掉人工刚改的内容）。
    """

    def __init__(self, topology_path, filename=None):
        self.topology_path = str(topology_path or "")
        self.path = nav_state_path(self.topology_path, filename)
        self.map_key = os.path.splitext(
            os.path.basename(self.topology_path))[0]
        self.last_errors = []
        self._stamp = _UNPOLLED

    # ── 读 ──────────────────────────────────────────────────────────
    def _stamp_of(self):
        try:
            st = os.stat(self.path)
        except OSError:
            return None
        return (int(st.st_mtime_ns), int(st.st_size))

    def poll(self):
        """文件没变返回 None；变了返回最新禁用边列表（可能为空表）。"""
        stamp = self._stamp_of()
        # _UNPOLLED 哨兵：首次调用即使文件不存在也要读一次，把“缺失”转成空表
        if self._stamp is not _UNPOLLED and stamp == self._stamp:
            return None
        self._stamp = stamp
        return self.read()

    def read(self):
        """返回禁用边列表；错误写进 last_errors（文件正常时为空）。"""
        self.last_errors = []
        try:
            with open(self.path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except FileNotFoundError:
            return []
        except Exception as e:                                   # noqa: BLE001
            self.last_errors.append(f"读取导航状态 {self.path} 失败: {e}")
            return []
        if not isinstance(data, dict):
            self.last_errors.append(f"导航状态 {self.path} 不是 JSON 对象，已忽略")
            return []
        maps = data.get("maps")
        if isinstance(maps, dict):
            block = maps.get(self.map_key)
            return _disabled_entries(block, self.last_errors,
                                     f"{self.map_key}")
        # 兼容手写的平铺格式：{"disabled_edges": [...]}
        return _disabled_entries(data, self.last_errors, self.map_key)

    def read_route(self):
        """读当前地图的 route 块；没有/损坏返回 {}（原因进 last_errors）。

        只认分组格式 maps.<地图名>.route：平铺格式没有“这张图的航点”语义，
        拿别的图/整份文件的 route 去巡逻会走到完全不相干的坐标。
        """
        self.last_errors = []
        try:
            with open(self.path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except FileNotFoundError:
            return {}
        except Exception as e:                                   # noqa: BLE001
            self.last_errors.append(f"读取导航状态 {self.path} 失败: {e}")
            return {}
        if not isinstance(data, dict):
            self.last_errors.append(f"导航状态 {self.path} 不是 JSON 对象，已忽略")
            return {}
        maps = data.get("maps")
        block = maps.get(self.map_key) if isinstance(maps, dict) else None
        route = block.get("route") if isinstance(block, dict) else None
        return route if isinstance(route, dict) else {}

    # ── 写 ──────────────────────────────────────────────────────────
    def _read_raw(self):
        try:
            with open(self.path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except FileNotFoundError:
            return {}
        except Exception:                                        # noqa: BLE001
            # 半截/损坏：当作空表重写，避免这份坏数据一直卡住持久化
            return {}
        return data if isinstance(data, dict) else {}

    def _write_payload(self, payload):
        """先写 .tmp 再 os.replace 的原子落盘（禁用边与航点共用）。"""
        try:
            directory = os.path.dirname(self.path)
            if directory:
                os.makedirs(directory, exist_ok=True)
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, ensure_ascii=False, indent=2)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self.path)       # 原子替换：读方看不到半截文件
            self._stamp = self._stamp_of()
        except Exception as e:                                   # noqa: BLE001
            try:
                if os.path.exists(self.path + ".tmp"):
                    os.remove(self.path + ".tmp")
            except OSError:
                pass
            return False, f"写导航状态 {self.path} 失败: {e}"
        return True, self.path

    def _payload_with(self, key, value):
        """读整份文件 → 只替换当前地图 block 里的一个键 → 返回待写 payload。

        保留文件里其它地图的分组与当前地图的其它键：同一拓扑目录通常有多张图，
        整份覆盖会把别的图刚拉黑的边/刚设的航点一起清掉。
        """
        maps = self._read_raw().get("maps")
        maps = dict(maps) if isinstance(maps, dict) else {}
        block = maps.get(self.map_key)
        block = dict(block) if isinstance(block, dict) else {}
        block[key] = value
        maps[self.map_key] = block
        return {
            "version": NAV_STATE_VERSION,
            "updated": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "maps": maps,
        }

    def write(self, entries):
        """原子写当前地图的禁用边；返回 (ok, 路径或原因)。

        只替换 disabled_edges 这一块，航点 route 与其它地图分组原样保留。
        """
        payload = self._payload_with("disabled_edges", [
            {"action": action, "from": int(from_id), "to": int(to_id)}
            for action, from_id, to_id in sorted(entries)
        ])
        return self._write_payload(payload)

    def write_route(self, enabled, waypoints):
        """原子写当前地图的巡逻航点；返回 (ok, 路径或原因)。

        waypoints 由 normalize_route 规整过，这里只做最后一层数值固化
        （x 转 float、band 转 int/None），保证落盘 JSON 里没有 tuple。
        """
        payload = self._payload_with("route", {
            "enabled": bool(enabled),
            "waypoints": [[float(x), None if band is None else int(band)]
                          for x, band in (waypoints or ())],
        })
        return self._write_payload(payload)


@dataclass(frozen=True)
class PlatformNode:
    platform_id: int
    y_band: int
    x_min: float
    x_max: float
    # ── 阶段 C：原始 foothold 世界坐标（地图库坐标系，Y 向下为正）──────────
    # raw_lines 是合并进该平台的原始 foothold 线段 (x1, y1, x2, y2) 世界坐标，
    # 斜坡在这里保留；surface_y_at(world_x) 用线性插值求真实表面高度。
    # 旧拓扑没有这些字段时全部为空，保持既有行为。
    raw_lines: tuple = ()
    world_x_min: float | None = None
    world_x_max: float | None = None
    world_y: float | None = None
    world_y_min: float | None = None
    world_y_max: float | None = None
    foothold_ids: tuple = ()

    @property
    def center_x(self):
        return (self.x_min + self.x_max) / 2.0

    def contains_x(self, x, margin=0.0):
        return (self.x_min + margin) <= float(x) <= (self.x_max - margin)

    @property
    def has_surface(self) -> bool:
        return bool(self.raw_lines) or self.world_y is not None

    def world_bounds(self):
        """平台的世界坐标 X 范围；没有世界坐标数据时返回 None。"""
        if self.world_x_min is not None and self.world_x_max is not None:
            lo, hi = float(self.world_x_min), float(self.world_x_max)
            return (lo, hi) if lo <= hi else (hi, lo)
        xs = []
        for x1, _y1, x2, _y2 in self.raw_lines:
            xs.extend((float(x1), float(x2)))
        if not xs:
            return None
        return (min(xs), max(xs))

    def clamp_world_x(self, x):
        bounds = self.world_bounds()
        if bounds is None:
            return float(x)
        return min(bounds[1], max(bounds[0], float(x)))

    def line_points(self):
        """原始线段列表；无原始数据时退回单条水平线（世界坐标未知则空）。"""
        if self.raw_lines:
            return list(self.raw_lines)
        if self.world_bounds() is not None and self.world_y is not None:
            lo, hi = self.world_bounds()
            return [(lo, float(self.world_y), hi, float(self.world_y))]
        return []

    def surface_y_at(self, world_x):
        """平台在指定世界 X 处的真实表面高度（斜坡按 raw_lines 插值）。

        在同一 X 命中多条线段时，用平台基准高度 world_y 选出最贴近的一条，
        避免重叠台阶串到别的斜段；不在任何线段上时退回 world_y（缺失则 0）。
        """
        x = float(world_x)
        candidates = []
        for x1, y1, x2, y2 in self.raw_lines:
            x1, y1, x2, y2 = float(x1), float(y1), float(x2), float(y2)
            dx = x2 - x1
            if abs(dx) < 1e-9:
                continue
            if min(x1, x2) <= x <= max(x1, x2):
                ratio = (x - x1) / dx
                candidates.append(y1 + ratio * (y2 - y1))
        if candidates:
            anchor = (float(self.world_y) if self.world_y is not None
                      else candidates[0])
            return min(candidates, key=lambda value: abs(value - anchor))
        if self.world_y is not None:
            return float(self.world_y)
        return 0.0

    def surface_y_at_clamped(self, world_x):
        """超出世界平台范围时先夹到端点再求表面高度。"""
        return self.surface_y_at(self.clamp_world_x(world_x))


@dataclass(frozen=True)
class TopoEdge:
    from_id: int
    to_id: int
    action: str
    x: float = 0.0
    x_min: float = 0.0
    x_max: float = 0.0
    # 显式传值时只作“建议”：动作白名单优先，rope 传 True 也会被压成 False。
    executable: bool | None = None

    def __post_init__(self):
        wanted = (self.action in EXECUTABLE_ACTIONS
                  if self.executable is None else bool(self.executable))
        object.__setattr__(
            self, "executable", wanted and self.action in EXECUTABLE_ACTIONS)

    @property
    def walk_x(self):
        """走到哪里再执行动作：下跳取区间中点，其余取点坐标。"""
        if self.action == "drop":
            return (self.x_min + self.x_max) / 2.0
        return self.x

    def instance_key(self):
        """失败惩罚表的 key；同一 (action,from,to) 的多条边靠 walk_x 区分。"""
        return edge_instance_key(self.action, self.from_id, self.to_id,
                                 self.walk_x)

    def as_step(self):
        """规划输出的一段路径。

        from / key 是新增字段：from 让失败回写不必再猜起点，key 直接就是
        惩罚表的键；旧调用方只读 action/x/to，多出的键不影响它们。
        """
        return {
            "action": self.action,
            "x": self.walk_x,
            "x_min": self.x_min,
            "x_max": self.x_max,
            "to": self.to_id,
            "from": self.from_id,
            "key": self.instance_key(),
        }

    def as_dict(self):
        """画布/审计用的序列化：非 executable 边也在这里，并带 executable 标记。"""
        data = {"from": self.from_id, "to": self.to_id, "type": self.action,
                "executable": bool(self.executable)}
        if self.action == "drop":
            data["x_min"] = self.x_min
            data["x_max"] = self.x_max
        else:
            data["x"] = self.x
        return data


class MapTopology:
    """平台节点 + 有向连通边；空拓扑 active=False，调用方应回退纯分层模式。"""

    def __init__(self, platforms=None, edges=None, errors=None, source="",
                 sample=False, map_name="", conversion=None):
        self.platforms = list(platforms or ())
        self.edges = list(edges or ())
        self.errors = list(errors or ())
        self.source = str(source or "")
        # JSON 里的 map_name 只用于显示（控制台快照的 map.name）；索引键仍是文件名。
        # 以前它在解析时被丢掉，快照只能拿到路径，人工核对“这是哪张图”很费劲。
        self.map_name = str(map_name or "").strip()
        # 转换工具写入的投影/坐标元数据（conversion.projection）：运行时把
        # map_data 的世界坐标门/刷新点映射回屏幕拓扑时要用；旧拓扑没有就是 {}。
        self.conversion = dict(conversion) if isinstance(conversion, dict) else {}
        # 示例/模板拓扑（JSON 里 "sample": true）：能解析、能当文档看，但绝不能
        # 被 F5/F6 或自动识图激活去挂机——示例坐标全是编的，按它走只会掉台。
        self.sample = bool(sample)
        self._by_id = {n.platform_id: n for n in self.platforms}
        # ── 规划层状态（内存态，换图换实例即清空）──────────────────
        # {(action, from, to, round(walk_x)): 惩罚值}，阶梯 2^n-1 到 cap 封顶
        self.edge_penalties = {}
        # {(action, from, to)}：人工/FSM 拉黑的边，规划直接跳过
        self.disabled_edges = set()
        # sidecar 读写异常（半截 JSON、写失败）：只用于日志，不影响导航
        self.state_errors = []
        self._nav_file = None
        self._state_polled_at = 0.0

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

    # ── 阶段 C：原始世界坐标 / 斜坡表面查询 ──────────────────────────
    def projection_meta(self):
        conv = self.conversion if isinstance(self.conversion, dict) else {}
        projection = conv.get("projection")
        return projection if isinstance(projection, dict) else None

    def world_to_screen_x(self, world_x):
        """世界 X → 屏幕拓扑 X；缺 conversion.projection 时返回 None。"""
        projection = self.projection_meta()
        try:
            scale = float(projection["x_scale"])
            offset = float(projection.get("x_offset", 0.0))
            value = float(world_x) * scale + offset
        except (KeyError, TypeError, ValueError):
            return None
        if not math.isfinite(value) or not math.isfinite(scale) \
                or abs(scale) < 1e-12:
            return None
        return value

    def screen_to_world_x(self, screen_x):
        """屏幕拓扑 X → 世界 X；缺 conversion.projection 时返回 None。"""
        projection = self.projection_meta()
        try:
            scale = float(projection["x_scale"])
            offset = float(projection.get("x_offset", 0.0))
            value = (float(screen_x) - offset) / scale
        except (KeyError, TypeError, ValueError, ZeroDivisionError):
            return None
        if not math.isfinite(value) or not math.isfinite(scale) \
                or abs(scale) < 1e-12:
            return None
        return value

    def surface_y_at(self, platform_id, world_x):
        """按世界 X 查平台真实表面高度；平台不存在返回 None。"""
        node = self.get(platform_id)
        if node is None:
            return None
        return node.surface_y_at(world_x)

    def surface_y_at_screen(self, platform_id, screen_x):
        """按屏幕拓扑 X 查平台真实表面高度；缺投影/平台返回 None。"""
        world_x = self.screen_to_world_x(screen_x)
        if world_x is None:
            return None
        return self.surface_y_at(platform_id, world_x)

    def choose_goal(self, current_id, avoid_until=None, now=0.0, exclude=None,
                    planner=None, score_fn=None):
        """挑下一个目标平台：按 (层差, platform_id) 排序后依次尝试。

        planner 是可选 callable(node)->bool：给了就按 score 依次试候选，返回
        第一个 planner 为真的——这样“最近的平台实际不可达”不会把整次换台
        卡死在 plan() 返回空上。不传时与旧行为完全一致（只取 score 最小者）。

        score_fn 是可选 callable(node)->可比较键：给了就用它替代默认的
        (层差) 作为排序主键（platform_id 仍作末位保证确定性），用于阶段 B
        刷新点模型预测值参与换台目标排序；不传时与旧行为完全一致。
        """
        current = self.get(current_id) if current_id is not None else None
        candidates = []
        for node in self.platforms:
            if current is not None and node.platform_id == current.platform_id:
                continue
            if avoid_until and avoid_until.get(node.y_band, 0.0) > now:
                continue
            if exclude and exclude.get(node.platform_id, 0.0) > now:
                continue
            if score_fn is not None:
                score = (score_fn(node), node.platform_id)
            elif current is None:
                score = (0, node.platform_id)
            else:
                score = (abs(node.y_band - current.y_band), node.platform_id)
            candidates.append((score, node))
        # score 里已经含 platform_id，排序结果唯一，同代价时也可复现。
        candidates.sort(key=lambda item: item[0])
        for _score, node in candidates:
            if planner is None or planner(node):
                return node
        return None

    # ── 失败惩罚 / 禁用边（规划层第一步）───────────────────────────
    def edge_disabled(self, edge):
        """该边是否被拉黑（按 action/from/to，不看 walk_x）。"""
        return edge_disabled_key(edge.action, edge.from_id,
                                 edge.to_id) in self.disabled_edges

    def edge_cost(self, edge):
        """规划代价 = 1 + 失败惩罚；关闭惩罚开关时恒为 1。"""
        penalty = 0
        if bool(getattr(cfg, "NAV_EDGE_PENALTY_ENABLED", False)):
            penalty = int(self.edge_penalties.get(edge.instance_key(), 0))
        return 1.0 + float(penalty)

    def _action_time(self, action):
        """单段动作的固定时间代价（秒）；未列动作兜底 1.0（不应命中可执行边）。"""
        if action == "ladder":
            return float(getattr(cfg, "NAV_LADDER_COST_SEC", 1.5))
        if action == "drop":
            return float(getattr(cfg, "NAV_DROP_COST_SEC", 0.45))
        if action == "jump":
            return float(getattr(cfg, "NAV_JUMP_COST_SEC", 0.6))
        return 1.0

    def edge_time_cost(self, edge):
        """真实时间代价（秒）= 动作本身 + 失败惩罚折算秒数（位置感知时用）。

        惩罚沿用 2^n-1 阶梯（0/1/3/7…），乘 NAV_EDGE_PENALTY_SECONDS 换算成秒；
        关闭 NAV_EDGE_PENALTY_ENABLED 时惩罚项为 0。走位距离不在这里算——它
        依赖“从当前落点 X 到触发点 X”的距离，由 _plan_position_aware 逐状态累加。
        """
        base = self._action_time(edge.action)
        penalty = 0.0
        if bool(getattr(cfg, "NAV_EDGE_PENALTY_ENABLED", False)):
            penalty = float(self.edge_penalties.get(edge.instance_key(), 0)) \
                * float(getattr(cfg, "NAV_EDGE_PENALTY_SECONDS", 1.0))
        return base + penalty

    def _clamp_x(self, pid, x):
        """把 X 夹进目标平台的 x 区间；平台不存在时原样返回。"""
        node = self.get(pid)
        if node is None:
            return float(x)
        return min(node.x_max, max(node.x_min, float(x)))

    @staticmethod
    def _pos_key(pid, x):
        """位置感知状态键：(平台, X)，X 按 _X_PRECISION 合并，避免状态数放大。"""
        return (int(pid), round(float(x), _X_PRECISION))

    def _penalty_cap(self, cap=None):
        raw = getattr(cfg, "NAV_EDGE_PENALTY_CAP", 7) if cap is None else cap
        try:
            return max(1, int(raw))
        except Exception:                                        # noqa: BLE001
            return 7

    def penalize_step(self, step, cap=None):
        """失败回写：直接喂 plan()/as_step() 的一段路径，返回新的惩罚值。

        为什么用 step 而不是 (action,from,to,x)：FSM 手里只有 step，
        再让它拆字段容易把下跳的中点 x 传成区间端点，惩罚就落到另一条边上。
        """
        try:
            key = edge_instance_key(step.get("action"), step.get("from"),
                                    step.get("to"), step.get("x"))
        except Exception as e:                                   # noqa: BLE001
            self.state_errors.append(f"失败回写字段不全: {e}")
            return 0
        return self._bump_penalty(key, cap)

    def _bump_penalty(self, key, cap=None):
        cap = self._penalty_cap(cap)
        # 2^n-1 阶梯：0→1→3→7→…，用 2p+1 递推等价于 2^n-1，超过 cap 就封顶
        nxt = min(2 * int(self.edge_penalties.get(key, 0)) + 1, cap)
        self.edge_penalties[key] = nxt
        return nxt

    def relieve_step(self, step, floor=0):
        """成功回执：把这段路径的失败惩罚减 1（最低 floor），返回新值。

        成功走通说明这条路是通的，继续背着旧失败加价会让规划长期绕远；
        减到 floor（默认 0）就把 key 从表里删掉，避免留一堆 0 值条目。
        key 优先用 as_step() 里的 key，缺失时按 (action,from,to,x) 重算。
        """
        try:
            key = step.get("key")
            if key is None:
                key = edge_instance_key(step.get("action"), step.get("from"),
                                        step.get("to"), step.get("x"))
        except Exception as e:                                   # noqa: BLE001
            self.state_errors.append(f"成功回执字段不全: {e}")
            return 0
        try:
            floor = max(0, int(floor))
        except Exception:                                        # noqa: BLE001
            floor = 0
        current = int(self.edge_penalties.get(key, 0))
        if current <= floor:
            self.edge_penalties.pop(key, None)
            return floor
        nxt = current - 1
        if nxt <= floor:
            self.edge_penalties.pop(key, None)
        else:
            self.edge_penalties[key] = nxt
        return nxt

    def clear_edge_penalties(self):
        """清空失败惩罚（换图/换线调用）；返回清掉的条数。"""
        count = len(self.edge_penalties)
        self.edge_penalties.clear()
        return count

    def apply_disabled_edges(self, entries):
        """整体替换禁用边集合；entries 支持 (action,from,to) 或同名字典。"""
        errors = []
        parsed = _disabled_entries(
            {"disabled_edges": list(entries or ())}, errors, "禁用边")
        self.disabled_edges = set(parsed)
        if errors:
            self.state_errors.extend(errors)
        return len(self.disabled_edges)

    def disable_edge(self, action, from_id, to_id, persist=True):
        """拉黑一条边；persist=True 时原子写 sidecar。返回 (ok, 说明)。

        总开关 NAV_STATE_ENABLED=False 或没有绑定 sidecar 路径时，内存里已经
        拉黑，但**没有持久化**——这时必须返回 ok=False 且在说明里写清原因，
        否则调用方会以为“重启后仍然禁用”，下次直接撞上走不通的连接点。
        """
        key = edge_disabled_key(action, from_id, to_id)
        self.disabled_edges.add(key)
        if not persist:
            return True, f"已禁用 {key}（仅内存）"
        if not bool(getattr(cfg, "NAV_STATE_ENABLED", False)):
            return False, (f"已禁用 {key}（未持久化：NAV_STATE_ENABLED=False，"
                           f"重启后失效）")
        store = self._nav_file
        if store is None:
            return False, (f"已禁用 {key}（未持久化：没有绑定 nav_state.json "
                           f"路径，重启后失效）")
        ok, detail = store.write(self.disabled_edges)
        if not ok:
            self.state_errors.append(detail)
        return ok, detail

    def enable_edge(self, action, from_id, to_id, persist=True):
        """解除拉黑；persist=True 时同步写 sidecar（同样区分“未持久化”）。"""
        key = edge_disabled_key(action, from_id, to_id)
        self.disabled_edges.discard(key)
        if not persist:
            return True, f"已解除 {key}（仅内存）"
        if not bool(getattr(cfg, "NAV_STATE_ENABLED", False)):
            return False, (f"已解除 {key}（未持久化：NAV_STATE_ENABLED=False，"
                           f"重启后恢复禁用）")
        store = self._nav_file
        if store is None:
            return False, (f"已解除 {key}（未持久化：没有绑定 nav_state.json "
                           f"路径，重启后恢复禁用）")
        ok, detail = store.write(self.disabled_edges)
        if not ok:
            self.state_errors.append(detail)
        return ok, detail

    # ── sidecar 绑定与热重载 ────────────────────────────────────────
    def attach_nav_state(self, topology_path, filename=None):
        """绑定 nav_state.json 并立刻读一次；失败只记录，不抛异常。"""
        if not bool(getattr(cfg, "NAV_STATE_ENABLED", False)):
            return self
        try:
            store = NavStateFile(topology_path, filename)
        except Exception as e:                                   # noqa: BLE001
            self.state_errors.append(f"导航状态初始化失败: {e}")
            return self
        self._nav_file = store
        self.apply_disabled_edges(store.read())
        if store.last_errors:
            self.state_errors.extend(store.last_errors)
        return self

    def _pump_nav_state(self):
        """按 NAV_STATE_RELOAD_SEC 节流检查 sidecar 变化（规划时顺带热重载）。

        为什么在 plan() 里做：主循环/FSM 不在本层可改范围内，规划是唯一
        “本层自己会周期性被调用”的位置；节流后最多每 N 秒 stat 一次文件。
        """
        store = self._nav_file
        if store is None:
            return
        try:
            interval = float(getattr(cfg, "NAV_STATE_RELOAD_SEC", 1.0))
        except Exception:                                        # noqa: BLE001
            interval = 1.0
        now = time.monotonic()
        if interval > 0 and (now - self._state_polled_at) < interval:
            return
        self._state_polled_at = now
        try:
            entries = store.poll()
        except Exception as e:                                   # noqa: BLE001
            self.state_errors.append(f"导航状态热重载失败: {e}")
            return
        if entries is None:
            return
        self.apply_disabled_edges(entries)
        self.state_errors.extend(store.last_errors)

    # ── 规划 ────────────────────────────────────────────────────────
    def plan(self, start_id, goal_id, policy=None, heuristic=0,
             start_x=None, goal_x=None):
        """Dijkstra 最短路径；返回 as_step() 列表，不可达返回 [].

        policy / heuristic 是给后续策略层留的形参，当前不参与计算（heuristic
        恒按 0 处理），调用方签名保持不变。只走 executable 边、跳过 disabled
        边——禁用整条通路时返回 []，让上层按“不可达”走保底逻辑，而不是硬闯。

        NAV_POSITION_AWARE_ENABLED=False 时走平台级 Dijkstra，边代价 =
        1 + 失败惩罚（与改造前逐字段一致）；True 时走位置感知 Dijkstra：
        状态含平台内落点 X，代价 = 走位秒 + 动作秒 + 惩罚秒。start_x / goal_x
        是角色/目标的平台内 X（不传则退化为平台中点，保持旧口径）。
        """
        self._pump_nav_state()
        if not self.active or start_id is None or goal_id is None:
            return []
        start, goal = int(start_id), int(goal_id)
        if start == goal:
            return []
        if bool(getattr(cfg, "NAV_POSITION_AWARE_ENABLED", False)):
            return self._plan_position_aware(start, goal, start_x, goal_x)
        return self._plan_legacy(start, goal)

    def _plan_legacy(self, start, goal):
        """平台级 Dijkstra：边代价 = 1 + 失败惩罚（位置感知关闭时的旧行为）。"""
        dist = {start: 0.0}
        prev = {}
        done = set()
        # (代价, 入堆序号, 平台)：序号保证同代价时也按插入顺序出堆，结果可复现
        heap = [(0.0, 0, start)]
        seq = 1
        while heap:
            cost, _order, pid = heapq.heappop(heap)
            if pid in done:
                continue
            done.add(pid)
            if pid == goal:
                break
            for edge in self.neighbors(pid):
                if not edge.executable or self.edge_disabled(edge):
                    continue
                if edge.to_id in done:
                    continue
                new_cost = cost + self.edge_cost(edge)
                old_cost = dist.get(edge.to_id)
                if old_cost is None or new_cost < old_cost - 1e-9:
                    dist[edge.to_id] = new_cost
                    prev[edge.to_id] = (pid, edge)
                    heapq.heappush(heap, (new_cost, seq, edge.to_id))
                    seq += 1
        if goal not in prev:
            return []
        return _steps_from(prev, goal)

    def _plan_position_aware(self, start, goal, start_x, goal_x):
        """位置感知 Dijkstra：状态 = (平台, 落点 X)，代价 = 真实秒。

        同一平台上有多个落点时，走位距离不同，必须把 X 带进状态——否则会把
        “从哪个位置走向下一段触发点”的距离漏算，低估整条路线的代价。落点 X
        由 edge.walk_x 夹到目标平台得到；goal_x 不传时到达目标平台任意 X 都算
        到（换台场景），传了才把“落地后走到目标 X”的距离计入总代价。
        """
        start_node = self.get(start)
        goal_node = self.get(goal)
        if start_node is None or goal_node is None:
            return []
        walk_speed = max(1.0, float(getattr(cfg, "NAV_WALK_SPEED_PX", 180.0)))
        sx = (self._clamp_x(start, start_x)
              if start_x is not None else start_node.center_x)
        gx = self._clamp_x(goal, goal_x) if goal_x is not None else None

        start_key = self._pos_key(start, sx)
        dist = {start_key: 0.0}
        prev = {}
        done = set()
        heap = [(0.0, 0, start, sx)]
        seq = 1
        best_goal = None            # (总代价, 目标状态键)
        while heap:
            cost, _order, pid, x = heapq.heappop(heap)
            key = self._pos_key(pid, x)
            if key in done:
                continue
            done.add(key)
            if pid == goal:
                approach = 0.0 if gx is None else abs(x - gx) / walk_speed
                total = cost + approach
                if best_goal is None or total < best_goal[0]:
                    best_goal = (total, key)
                continue
            for edge in self.neighbors(pid):
                if not edge.executable or self.edge_disabled(edge):
                    continue
                walk = abs(float(edge.walk_x) - float(x)) / walk_speed
                new_cost = cost + walk + self.edge_time_cost(edge)
                landing = self._clamp_x(edge.to_id, edge.walk_x)
                nkey = self._pos_key(edge.to_id, landing)
                if nkey in done:
                    continue
                old_cost = dist.get(nkey)
                if old_cost is None or new_cost < old_cost - 1e-9:
                    dist[nkey] = new_cost
                    prev[nkey] = (key, edge)
                    heapq.heappush(heap, (new_cost, seq, edge.to_id, landing))
                    seq += 1
        if best_goal is None:
            return []
        return _pos_steps_from(prev, start_key, best_goal[1])

    def as_dict(self):
        """画布/审计数据：平台 + 全部边（含非 executable，带标记），可回灌解析。"""
        platforms = []
        for node in self.platforms:
            item = {"platform_id": node.platform_id, "y_band": node.y_band,
                    "x_min": node.x_min, "x_max": node.x_max}
            if node.raw_lines:
                item["raw_lines"] = [[float(x1), float(y1),
                                      float(x2), float(y2)]
                                     for x1, y1, x2, y2 in node.raw_lines]
            for key in ("world_x_min", "world_x_max", "world_y",
                        "world_y_min", "world_y_max"):
                value = getattr(node, key)
                if value is not None:
                    item[key] = float(value)
            if node.foothold_ids:
                item["foothold_ids"] = [int(v) for v in node.foothold_ids]
            platforms.append(item)
        data = {"platforms": platforms,
                "edges": [edge.as_dict() for edge in self.edges]}
        if self.sample:
            data["sample"] = True
        # 只有真的填了才写回，空拓扑的 as_dict 保持原有结构（旧调用方直接比字典）
        if self.map_name:
            data["map_name"] = self.map_name
        if self.conversion:
            data["conversion"] = dict(self.conversion)
        return data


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


def _pos_steps_from(prev, start_key, goal_key):
    """位置感知寻路的前驱反推：prev 键是 (平台, X)，逐条收集边并倒序。"""
    steps = []
    cursor = goal_key
    guard = 0
    while cursor is not None and cursor != start_key and guard < 10000:
        item = prev.get(cursor)
        if item is None:
            break
        parent_key, edge = item
        steps.append(edge.as_step())
        cursor = parent_key
        guard += 1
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
        # 非 executable 边（rope/fall/climb_down）不参与规划，坐标写歪最多画布
        # 难看，按 warning 记 errors 但不 fatal——否则一条没实现的绳子就能把
        # 整张图的导航判死。
        if not node.contains_x(edge.walk_x):
            errors.append(
                f"edges[{index}] {edge.from_id}->{edge.to_id} 的落点 x="
                f"{edge.walk_x:.0f} 不在 from 平台 x_min~x_max"
                f"（{node.x_min:.0f}~{node.x_max:.0f}）内"
                + ("，拓扑在该分层模式下不可用" if edge.executable
                   else "（非 executable 边，仅告警）"))
            fatal = fatal or edge.executable
        if edge.walk_x < 0 or edge.walk_x > ref_w:
            errors.append(
                f"edges[{index}] {edge.from_id}->{edge.to_id} 的 x 超出窗口宽度"
                f"（0~{ref_w:.0f}）"
                + ("，拓扑在该分层模式下不可用" if edge.executable
                   else "（非 executable 边，仅告警）"))
            fatal = fatal or edge.executable
    return fatal


def _opt_float(value):
    """可选数值字段：非法/非有限返回 None（不把旧拓扑判坏）。"""
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None


def _parse_raw_lines(raw):
    """解析平台原始 foothold 线段（世界坐标）；坏线段忽略，不影响主拓扑。"""
    if not isinstance(raw, (list, tuple)):
        return ()
    lines = []
    for seg in raw:
        try:
            if isinstance(seg, dict):
                values = (seg["x1"], seg["y1"], seg["x2"], seg["y2"])
            else:
                values = (seg[0], seg[1], seg[2], seg[3])
            x1, y1, x2, y2 = (float(v) for v in values)
        except (KeyError, IndexError, TypeError, ValueError):
            continue
        if all(math.isfinite(v) for v in (x1, y1, x2, y2)):
            lines.append((x1, y1, x2, y2))
    return tuple(lines)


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
        raw_ids = item.get("foothold_ids")
        foothold_ids = []
        if isinstance(raw_ids, (list, tuple)):
            for value in raw_ids:
                try:
                    foothold_ids.append(int(value))
                except (TypeError, ValueError):
                    continue
        platforms.append(PlatformNode(
            pid, band, x_min, x_max,
            raw_lines=_parse_raw_lines(item.get("raw_lines")),
            world_x_min=_opt_float(item.get("world_x_min")),
            world_x_max=_opt_float(item.get("world_x_max")),
            world_y=_opt_float(item.get("world_y")),
            world_y_min=_opt_float(item.get("world_y_min")),
            world_y_max=_opt_float(item.get("world_y_max")),
            foothold_ids=tuple(sorted(set(foothold_ids)))))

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
    # map_name 只保留在内存里给日志/控制台看；索引键仍由文件名决定。
    map_name = str((data.get("map_name") if isinstance(data, dict) else "")
                   or "").strip()
    conversion = data.get("conversion") if isinstance(data, dict) else None
    if _validate_frame(platforms, edges, errors):
        return MapTopology(errors=errors, source=source, sample=sample,
                           map_name=map_name, conversion=conversion)
    return MapTopology(platforms, edges, errors, source, sample=sample,
                       map_name=map_name, conversion=conversion)


def load_topology(path=None, data=None):
    """按“内联 dict 优先、其次 JSON 文件、都没有则空拓扑”的顺序加载。

    走 JSON 文件时会顺带绑定同目录的 nav_state.json（禁用边 sidecar）；
    内联 dict 没有文件路径，不读写 sidecar，禁用边只能由调用方手动注入。
    """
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
        topo = parse_topology(raw, source=path_text)
    except Exception as e:                                       # noqa: BLE001
        return MapTopology(errors=[f"解析拓扑失败: {e}"], source=path_text)
    return topo.attach_nav_state(path_text)
