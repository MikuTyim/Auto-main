"""刷新点（Spawn）驱动的平台怪物数量预测。

为什么需要它
------------
YOLO/MOT 只能看到当前屏幕：换台决策里「其他平台有多少怪」如果只按当帧
轨迹统计，离屏平台永远显示 0 → 「本平台打空、别的平台有怪就换台」几乎不会
触发。地图 JSON 的 ``mobs`` 是客户端 WZ 的 life 节点，每个刷新点都有固定的
``x / y / footholdId / mobTime``。把刷新点按 footholdId 归到平台后，就能知道
每个平台的：

* **刷新容量**（可再生的刷新点数量）；
* **重生周期**（``mobTime``，0/空值用 ``default_respawn_s`` 近似）；

再结合「最后一次看到几只、什么时候看到的」，对离屏平台的当前怪物数做
估计，作为跨平台换台的观测补充。

模型约定
--------
* 每个平台维护一个 ``(alive, seen, last_update)`` 估计。
* 平台当前可见（当帧有 fresh 怪，或角色正站在该平台上）时，``alive``
  直接校准为观测值 —— **视觉永远优先于模型**。
* 平台不可见时，缺失名额按 ``1 - exp(-dt / tau)`` 逐步补满，``tau`` 取该
  平台刷新点的平均重生时间；``mobTime > 0`` 用它，否则用
  ``default_respawn_s``。离屏期间刚被杀掉的怪不会瞬间满血复活。
* 从未被观察过的平台：``alive = capacity * unseen_fill``（默认 1.0 满容量
  先验；设 0 则完全保守）。
* ``mobTime < 0``（一次性刷新点）不参与再生容量计算。
* ``hidden`` 刷新点默认整体忽略（客户端的隐藏怪通常不出现在画面里）。

注意：这是**预测**，不是服务端真相。其他玩家抢怪、部分怪物刷新间隔被
服务端改写、地图事件没触发等情况都会让预测偏乐观，上层应配合「到达后
校验、不足则冷却目标平台」使用。

数据来源：``map_data/maps/<mapId>.json`` 的 ``footholds``（平台聚类）与
``mobs``（刷新点）。本模块只读这两块，不依赖屏幕拓扑——世界坐标转屏幕
坐标的接线在阶段 C 落地后再把平台目标点接到图内导航。
"""
from __future__ import annotations

import json
import math
import os
from dataclasses import dataclass
from typing import Any, Iterable, Mapping

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _resolve_maps_dir(path=None) -> str:
    raw = str(path if path is not None else "map_data/maps").strip()
    if not raw:
        return ""
    return raw if os.path.isabs(raw) else os.path.join(_ROOT, raw)


def _as_float(value, default=None):
    if value is None or value == "":
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _as_int(value, default=None):
    if value is None or value == "":
        return default
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


@dataclass
class SpawnModelParams:
    """刷新点模型参数（配置 ``json_map.nav.spawn_model``）。"""

    #: 总开关；关闭时行为与旧版一致（只按屏幕统计）
    enabled: bool = False
    #: mobTime 为 0/空、或 use_mob_time=False 时使用的默认重生秒数
    default_respawn_s: float = 7.0
    #: True = mobTime > 0 时按 WZ 的秒数；False = 全部用 default_respawn_s
    use_mob_time: bool = True
    #: 重生周期整体缩放（实测校准用，1.0 = 原值）
    respawn_scale: float = 1.0
    #: 从未观察过的平台按 capacity * 该值估计（0=保守，1=满容量先验）
    unseen_fill: float = 1.0
    #: 是否把 hidden=True 的刷新点也计入
    include_hidden: bool = False

    @classmethod
    def from_cfg(cls, raw: Any) -> "SpawnModelParams":
        raw = raw if isinstance(raw, dict) else {}

        def _num(key, default):
            value = raw.get(key, default)
            if value is None or value == "":
                return float(default)
            try:
                return float(value)
            except (TypeError, ValueError):
                return float(default)

        def _bool(key, default):
            value = raw.get(key, default)
            if isinstance(value, str):
                return value.strip().lower() in (
                    "1", "true", "yes", "on", "y")
            return bool(value)

        return cls(
            enabled=_bool("enabled", False),
            default_respawn_s=max(0.1, _num("default_respawn_s", 7.0)),
            use_mob_time=_bool("use_mob_time", True),
            respawn_scale=max(0.05, _num("respawn_scale", 1.0)),
            unseen_fill=min(1.0, max(0.0, _num("unseen_fill", 1.0))),
            include_hidden=_bool("include_hidden", False))


@dataclass(frozen=True)
class SpawnPoint:
    """地图 JSON 的一个怪物刷新点（已归到平台）。"""

    index: int
    mob_id: int
    x: float
    y: float
    foothold_id: int | None
    platform_id: int
    #: 该刷新点的重生秒数；None = 不会重生（mobTime<0）
    respawn_s: float | None
    #: WZ 原始 mobTime（None=空值；<=0=0/默认/-1=一次性）
    mob_time: float | None
    hidden: bool = False


@dataclass
class PlatformSpawnState:
    """一个平台的运行时估计状态（由观测/时间推进维护）。"""

    alive: float = 0.0
    seen: bool = False
    last_update: float = 0.0
    last_observe: float = 0.0
    observed: int = 0


# ---------------------------------------------------------------------------
# 平台聚类：把原始 foothold 聚成宏观平台（与 map_data/maps 的 foothold 一致）
# ---------------------------------------------------------------------------
def _read_footholds(footholds: Any) -> dict[int, dict[str, Any]]:
    """解析原始 foothold：只保留可站立线段（|dx| >= 2），返回 id -> 段。"""
    standable: dict[int, dict[str, Any]] = {}
    rows = list(footholds.values()) if isinstance(footholds, dict) \
        else list(footholds or ())
    for item in rows:
        if not isinstance(item, dict):
            continue
        pid = _as_int(item.get("id"))
        if pid is None:
            continue
        x1 = _as_float(item.get("x1"))
        x2 = _as_float(item.get("x2"))
        y1 = _as_float(item.get("y1"))
        y2 = _as_float(item.get("y2"))
        if None in (x1, x2, y1, y2) or abs(x2 - x1) < 2.0:
            continue
        standable[pid] = {
            "id": pid, "x1": min(x1, x2), "x2": max(x1, x2),
            "y1": min(y1, y2), "y2": max(y1, y2),
            "next": item.get("next"), "prev": item.get("prev"),
        }
    return standable


def _chain_footholds(segments: dict[int, dict], max_step_y: float
                     ) -> list[list[dict]]:
    """按 next/prev 把首尾相连的段串成链条（y 落差超限即断开）。"""
    visited: set[int] = set()
    chains: list[list[dict]] = []
    for pid in sorted(segments):
        if pid in visited:
            continue
        # 回溯到链头
        head = pid
        guard = 0
        while guard < 10000:
            seg = segments.get(head)
            if not seg:
                break
            prev = _as_int(seg.get("prev"))
            if prev is None or prev not in segments or prev in visited:
                break
            head = prev
            guard += 1
        chain: list[dict] = []
        cur = head
        guard = 0
        while cur in segments and cur not in visited and guard < 10000:
            seg = segments[cur]
            if chain and abs(seg["y1"] - chain[-1]["y2"]) > max_step_y:
                break
            chain.append(seg)
            visited.add(cur)
            nxt = _as_int(seg.get("next"))
            if nxt is None or nxt not in segments:
                break
            cur = nxt
            guard += 1
        if chain:
            chains.append(chain)
    return chains


def platforms_from_footholds(footholds: Any, *,
                             max_step_y: float = 12.0,
                             merge_dy: float = 12.0,
                             merge_gap: float = 20.0) -> list[dict[str, Any]]:
    """把原始 foothold 聚成宏观平台，返回 ``[{id,x1,x2,y,foothold_ids}]``。

    规则与 map_data 转换工具一致：可站立段按 next/prev 串链，同层（ΔY≤merge_dy）
    且水平投影重叠/缝隙≤merge_gap 的链合并成一个平台；原始线段 id 保留在
    ``foothold_ids`` 里供刷新点归平台用。坐标保留符号（世界坐标可为负）。
    """
    segments = _read_footholds(footholds)
    chains = _chain_footholds(segments, max_step_y=max_step_y)
    meta = []
    for chain in chains:
        x1 = min(c["x1"] for c in chain)
        x2 = max(c["x2"] for c in chain)
        ys = [v for c in chain for v in (c["y1"], c["y2"])]
        meta.append({
            "x1": x1, "x2": x2, "y": (min(ys) + max(ys)) / 2.0,
            "ids": sorted(c["id"] for c in chain),
        })

    # 同层合并（并查集，可传递）
    n = len(meta)
    parent = list(range(n))

    def find(a):
        while parent[a] != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    for i in range(n):
        for j in range(i + 1, n):
            if abs(meta[i]["y"] - meta[j]["y"]) > merge_dy:
                continue
            gap = max(0.0, max(meta[i]["x1"], meta[j]["x1"])
                      - min(meta[i]["x2"], meta[j]["x2"]))
            if gap > merge_gap:
                continue
            union(i, j)

    groups: dict[int, list[int]] = {}
    for idx in range(n):
        groups.setdefault(find(idx), []).append(idx)
    platforms: list[dict[str, Any]] = []
    for indices in groups.values():
        members = [meta[i] for i in indices]
        ids = sorted(i for m in members for i in m["ids"])
        platforms.append({
            "id": ids[0],
            "x1": min(m["x1"] for m in members),
            "x2": max(m["x2"] for m in members),
            "y": sum(m["y"] for m in members) / len(members),
            "foothold_ids": ids,
        })
    platforms.sort(key=lambda p: (p["y"], p["x1"], p["id"]))
    return platforms


# ---------------------------------------------------------------------------
# 刷新点模型
# ---------------------------------------------------------------------------
class PlatformSpawnModel:
    """平台 → 刷新点清单 + 运行时的平台怪数预测。

    构造时一次性解析 ``platforms`` 与 ``mobs``；运行期每帧调用
    :meth:`update` 喂入「各平台当帧观测到的 fresh 怪数」。
    查询方法（:meth:`expected` / :meth:`expected_counts`）不会修改状态。
    """

    def __init__(self, platforms: Iterable[dict[str, Any]],
                 mobs: Iterable[dict[str, Any]],
                 params: SpawnModelParams | None = None):
        self.params = params or SpawnModelParams()
        self.platforms = list(platforms or ())
        self.mobs = list(mobs or ())
        #: 平台 id -> 全部刷新点（含一次性的，方便调试/目标点计算）
        self._spawns: dict[int, tuple[SpawnPoint, ...]] = {}
        #: 平台 id -> 可再生刷新点容量（mobTime<0 / hidden 不计）
        self._capacity: dict[int, int] = {}
        #: 平台 id -> 平均重生秒数（无可再生刷新点时 0）
        self._tau: dict[int, float] = {}
        #: 平台 id -> 刷新点平均 X（目标点）
        self._target_x: dict[int, float] = {}
        #: 平台 id -> 运行时状态（只有 capacity>0 的平台才有）
        self._states: dict[int, PlatformSpawnState] = {}
        #: 观测修订号：观测计数变化时 +1（上层用来失效换台估值缓存）
        self._revision = 0
        self._build()

    # ---------- 构建 ----------
    def _build(self) -> None:
        fh_to_pid: dict[int, int] = {}
        for platform in self.platforms:
            pid = int(platform["id"])
            for fid in platform.get("foothold_ids") or ():
                try:
                    fh_to_pid[int(fid)] = pid
                except (TypeError, ValueError):
                    continue

        grouped: dict[int, list[SpawnPoint]] = {}
        for pos, row in enumerate(self.mobs):
            if not isinstance(row, dict):
                continue
            hidden = bool(row.get("hidden"))
            if hidden and not self.params.include_hidden:
                continue
            x = _as_float(row.get("x"))
            y = _as_float(row.get("y"))
            if x is None or y is None:
                continue
            fh = _as_int(row.get("footholdId"))
            pid = fh_to_pid.get(fh) if fh is not None else None
            if pid is None:
                continue
            mt = _as_float(row.get("mobTime"))
            if mt is not None and mt < 0:
                respawn_s: float | None = None
            else:
                base = (mt if (self.params.use_mob_time
                               and mt is not None and mt > 0)
                        else self.params.default_respawn_s)
                respawn_s = max(0.1, float(base)
                                * float(self.params.respawn_scale))
            index = _as_int(row.get("index"), pos)
            mob_id = _as_int(row.get("id"), 0)
            grouped.setdefault(int(pid), []).append(SpawnPoint(
                index=int(index), mob_id=int(mob_id), x=float(x),
                y=float(y), foothold_id=fh, platform_id=int(pid),
                respawn_s=respawn_s, mob_time=mt, hidden=hidden))

        for pid, spawns in grouped.items():
            spawns.sort(key=lambda s: (s.index, s.x, s.y))
            respawnable = [s for s in spawns if s.respawn_s is not None]
            capacity = len(respawnable)
            self._spawns[pid] = tuple(spawns)
            self._capacity[pid] = capacity
            if respawnable:
                tau = sum(float(s.respawn_s) for s in respawnable) / capacity
                self._tau[pid] = max(0.1, tau)
                xs = [s.x for s in respawnable]
            else:
                self._tau[pid] = 0.0
                xs = [s.x for s in spawns]
            if xs:
                platform = next((p for p in self.platforms
                                 if int(p["id"]) == pid), None)
                tx = sum(xs) / len(xs)
                if platform is not None:
                    tx = max(float(platform["x1"]),
                             min(float(platform["x2"]), tx))
                self._target_x[pid] = float(tx)
            if capacity > 0:
                self._states[pid] = PlatformSpawnState()

    # ---------- 静态查询 ----------
    @property
    def enabled(self) -> bool:
        return bool(self.params.enabled)

    @property
    def revision(self) -> int:
        return int(self._revision)

    def platform_ids(self) -> list[int]:
        return sorted(self._states)

    def platform_count(self) -> int:
        return len(self._states)

    def spawn_count(self) -> int:
        return sum(len(v) for v in self._spawns.values())

    def capacity_total(self) -> int:
        return int(sum(self._capacity.values()))

    def capacity(self, pid: int) -> int:
        return int(self._capacity.get(int(pid), 0))

    def respawn_s(self, pid: int) -> float:
        return float(self._tau.get(int(pid), 0.0))

    def spawn_points(self, pid: int) -> tuple[SpawnPoint, ...]:
        return self._spawns.get(int(pid), ())

    def target_x(self, pid: int) -> float | None:
        value = self._target_x.get(int(pid))
        return float(value) if value is not None else None

    def is_seen(self, pid: int) -> bool:
        state = self._states.get(int(pid))
        return bool(state and state.seen)

    # ---------- 运行时更新 ----------
    def update(self, now: float, observed_counts: Mapping[int, Any]) -> None:
        """喂入本帧观测。

        Args:
            now: 当前时间戳（与上层同源）。
            observed_counts: ``{platform_id: fresh 怪数}``。**只应包含本帧
                确实被观察到的平台**：看到怪的平台传实际数量；角色当前
                站着的平台即使在射程/画面内没看到怪，也传 0（表示"这里
                现在确实空了"）。未列出的平台视为本帧不可见，按时间推测。
        """
        observed: dict[int, int] = {}
        for raw_pid, raw_count in (observed_counts or {}).items():
            try:
                pid = int(raw_pid)
                count = max(0, int(raw_count))
            except (TypeError, ValueError):
                continue
            if pid in self._states:
                observed[pid] = count

        for pid, state in self._states.items():
            if pid not in observed:
                self._advance(pid, state, now)
        for pid, count in observed.items():
            state = self._states[pid]
            if (not state.seen) or int(state.observed) != int(count):
                self._revision += 1
            state.seen = True
            state.alive = float(min(count, self._capacity[pid]))
            state.observed = int(count)
            state.last_update = float(now)
            state.last_observe = float(now)

    def _advance(self, pid: int, state: PlatformSpawnState, now: float) -> None:
        capacity = self._capacity.get(pid, 0)
        if capacity <= 0:
            return
        now_f = float(now)
        dt = now_f - float(state.last_update)
        if dt <= 0.0:
            if now_f < float(state.last_update):
                state.last_update = now_f  # 时钟回拨：只重置基准，不倒退
            return
        if not state.seen:
            state.alive = float(capacity) * float(self.params.unseen_fill)
        else:
            tau = self._tau.get(pid, 0.0)
            if tau > 0.0:
                alive = float(state.alive)
                missing = float(capacity) - alive
                if missing > 0.0:
                    alive += missing * (1.0 - math.exp(-dt / tau))
                state.alive = max(0.0, min(float(capacity), alive))
        state.last_update = now_f

    # ---------- 预测 ----------
    def expected(self, pid: int, at: float | None = None) -> float:
        """平台在时刻 ``at``（默认与上次 update 同刻）的估计怪物数。"""
        pid_i = int(pid)
        state = self._states.get(pid_i)
        if state is None:
            return 0.0
        capacity = self._capacity.get(pid_i, 0)
        if capacity <= 0:
            return 0.0
        if not state.seen:
            return min(float(capacity),
                       float(capacity) * float(self.params.unseen_fill))
        base = min(float(capacity), max(0.0, float(state.alive)))
        if at is not None:
            dt = float(at) - float(state.last_update)
            tau = self._tau.get(pid_i, 0.0)
            if dt > 0.0 and tau > 0.0:
                base += (float(capacity) - base) * (1.0 - math.exp(-dt / tau))
        return max(0.0, min(float(capacity), base))

    def expected_counts(self, now: float | None = None) -> dict[int, float]:
        return {pid: float(self.expected(pid, now))
                for pid in self.platform_ids()}

    def forecast(self, pid: int, at: float) -> float:
        """别名：预测平台在某时刻的怪物数（用于路径耗时后的到达估计）。"""
        return float(self.expected(pid, at))

    def reset(self) -> None:
        self._states = {pid: PlatformSpawnState()
                        for pid in self._states}
        self._revision += 1

    def summary(self, now: float | None = None) -> dict[str, Any]:
        expected = self.expected_counts(now)
        return {
            "enabled": self.enabled,
            "platforms": self.platform_count(),
            "spawn_points": self.spawn_count(),
            "seen_platforms": sum(
                1 for s in self._states.values() if s.seen),
            "predicted_total": round(sum(expected.values()), 2),
            "capacity_total": self.capacity_total(),
        }


# ---------------------------------------------------------------------------
# 世界坐标平台 → 屏幕拓扑平台映射 + 运行时服务（阶段 B 接线）
# ---------------------------------------------------------------------------
def _platform_attr(platform, name, default=None):
    if isinstance(platform, dict):
        return platform.get(name, default)
    return getattr(platform, name, default)


def map_platforms_to_topology(platforms, topology, projection, minimap):
    """把世界坐标 spawn 平台映射到屏幕拓扑 platform_id。

    返回 ``{world_platform_id: topology_platform_id}``。依赖拓扑 JSON 的
    ``conversion.projection``（x_scale/x_offset/band_px/layer_offset/
    minimap_y_scale/y_offset）与地图库 ``miniMap``（centerY/height/
    canvasHeight）；缺投影/小地图信息时返回 {}，调用方退回世界坐标模式。
    """
    if not platforms or topology is None:
        return {}
    topo_platforms = list(getattr(topology, "platforms", None) or ())
    if not topo_platforms or not isinstance(projection, dict):
        return {}
    try:
        scale = float(projection.get("x_scale"))
        offset = float(projection.get("x_offset", 0.0))
    except (TypeError, ValueError):
        return {}
    if not math.isfinite(scale) or abs(scale) < 1e-12:
        return {}
    mini = minimap if isinstance(minimap, dict) else {}
    y_ok = False
    try:
        height = float(mini["height"])
        canvas_h = float(mini["canvasHeight"])
        center_y = float(mini.get("centerY") or 0.0)
        band_px = float(projection.get("band_px") or 3.0)
        layer_offset = int(projection.get("layer_offset") or 1000)
        y_scale = float(projection.get("minimap_y_scale", 1.0))
        y_offset = float(projection.get("minimap_y_offset", 0.0))
        y_ok = height > 0 and canvas_h > 0 and band_px > 0
    except (KeyError, TypeError, ValueError):
        height = canvas_h = band_px = 0.0
        center_y = y_offset = 0.0
        layer_offset = 1000
        y_scale = 1.0

    mapping: dict[int, int] = {}
    for plat in platforms:
        try:
            pid = int(plat["id"])
            wx1 = float(plat["x1"])
            wx2 = float(plat["x2"])
            wy = float(plat.get("y", 0.0))
        except (KeyError, TypeError, ValueError):
            continue
        if wx2 < wx1:
            wx1, wx2 = wx2, wx1
        sx1, sx2 = wx1 * scale + offset, wx2 * scale + offset
        band = None
        if y_ok:
            canvas_y = (wy + center_y) * canvas_h / height
            canvas_y = max(0.0, min(canvas_h, canvas_y))
            band = int(layer_offset) + int(
                math.floor((canvas_y * y_scale + y_offset) / band_px))
        best_pid, best_score = None, 0.0
        for node in topo_platforms:
            nx1 = float(_platform_attr(node, "x_min", 0.0))
            nx2 = float(_platform_attr(node, "x_max", 0.0))
            overlap = min(sx2, nx2) - max(sx1, nx1)
            if overlap <= 0.0:
                continue
            denom = max(1e-6, min(sx2 - sx1, nx2 - nx1))
            score = (overlap / denom)
            if band is not None:
                node_band = _platform_attr(node, "y_band", None)
                diff = abs(int(node_band) - int(band)) \
                    if node_band is not None else 4
                score /= (1.0 + float(diff))
            if score > best_score:
                best_score = score
                best_pid = int(_platform_attr(node, "platform_id"))
        if best_pid is not None:
            mapping[pid] = best_pid
    return mapping


def _merge_platforms_for_topology(spawn_platforms, mapping):
    """按映射把世界平台合并成以拓扑 platform_id 为主键的平台条目。"""
    grouped: dict[int, dict[str, Any]] = {}
    for plat in spawn_platforms:
        try:
            tpid = mapping.get(int(plat["id"]))
        except (KeyError, TypeError, ValueError):
            continue
        if tpid is None:
            continue
        rec = grouped.setdefault(int(tpid), {
            "id": int(tpid), "x1": float("inf"), "x2": float("-inf"),
            "ys": [], "foothold_ids": set(),
        })
        rec["x1"] = min(rec["x1"], float(plat.get("x1", 0.0)))
        rec["x2"] = max(rec["x2"], float(plat.get("x2", 0.0)))
        rec["ys"].append(float(plat.get("y", 0.0)))
        rec["foothold_ids"].update(
            int(fid) for fid in (plat.get("foothold_ids") or ())
            if _as_int(fid) is not None)
    merged = []
    for tpid in sorted(grouped):
        rec = grouped[tpid]
        merged.append({
            "id": tpid, "x1": rec["x1"], "x2": rec["x2"],
            "y": sum(rec["ys"]) / max(1, len(rec["ys"])),
            "foothold_ids": sorted(rec["foothold_ids"]),
        })
    return merged


class SpawnModelRuntime:
    """刷新点模型的运行时服务：换图加载、逐帧观测、给 FSM 提供预测值。

    * ``platform_mode="topology"``：投影可用时把世界平台按拓扑 platform_id
      合并，模型主键就是拓扑平台 id，可直接喂观测/读预测；
    * ``platform_mode="world"``：无投影/无拓扑时保持世界平台主键，此时
      :meth:`predicted_topology_counts` 返回空（不能与拓扑 id 混用）。
    """

    def __init__(self, maps_dir=None, params: SpawnModelParams | None = None):
        self.maps_dir = _resolve_maps_dir(maps_dir)
        self.params = params or SpawnModelParams(enabled=True)
        self.map_id: int | None = None
        self.model: PlatformSpawnModel | None = None
        self.platform_mode = ""
        self.platform_mapping: dict[int, int] = {}
        self.errors: list[str] = []

    @property
    def has_model(self) -> bool:
        return self.model is not None

    def clear(self) -> None:
        self.map_id = None
        self.model = None
        self.platform_mode = ""
        self.platform_mapping = {}

    def load_map(self, map_id, topology=None):
        """为一张地图构建运行时模型；成功返回 summary，失败返回 None。"""
        key = _as_int(map_id)
        if key is None:
            self.errors.append(f"非法 mapId: {map_id!r}")
            return None
        path = os.path.join(self.maps_dir, f"{key}.json")
        try:
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            if not isinstance(data, dict):
                raise ValueError("地图库 JSON 不是对象")
        except Exception as e:                                   # noqa: BLE001
            self.errors.append(f"读取地图库 {key}.json 失败: {e}")
            self.clear()
            return None
        spawn_platforms = platforms_from_footholds(data.get("footholds"))
        mapping: dict[int, int] = {}
        projection = None
        conv = getattr(topology, "conversion", None) if topology is not None \
            else None
        if isinstance(conv, dict):
            projection = conv.get("projection")
        if topology is not None and isinstance(projection, dict):
            mapping = map_platforms_to_topology(
                spawn_platforms, topology, projection,
                data.get("miniMap") or {})
        if topology is not None and mapping:
            platforms = _merge_platforms_for_topology(spawn_platforms, mapping)
            mode = "topology"
        else:
            platforms = spawn_platforms
            mode = "world"
        model = PlatformSpawnModel(platforms, data.get("mobs"),
                                   self.params)
        self.map_id = key
        self.model = model
        self.platform_mode = mode
        self.platform_mapping = mapping
        return self.summary()

    def update(self, now: float, observed_counts=None) -> None:
        """喂入本帧观测；只有拓扑模式才接受 ``{topology_pid: count}``。"""
        if self.model is None or self.platform_mode != "topology":
            return
        observed = {}
        for raw_pid, raw_count in (observed_counts or {}).items():
            try:
                observed[int(raw_pid)] = max(0, int(raw_count))
            except (TypeError, ValueError):
                continue
        self.model.update(float(now), observed)

    def predicted_topology_counts(self, now=None) -> dict[int, float]:
        """拓扑平台 id → 预测怪数；世界模式/未加载返回 {}。"""
        if self.model is None or self.platform_mode != "topology":
            return {}
        return {int(pid): float(value)
                for pid, value in self.model.expected_counts(now).items()}

    def predicted_total(self, now=None) -> float:
        if self.model is None:
            return 0.0
        return float(sum(self.model.expected_counts(now).values()))

    def target_x(self, topology_pid):
        """某拓扑平台对应的刷新点世界 X 重心（阶段 C 转屏幕目标用）。"""
        if self.model is None:
            return None
        if self.platform_mode == "world":
            return None
        return self.model.target_x(int(topology_pid))

    def summary(self, now=None) -> dict[str, Any]:
        model = self.model
        if model is None:
            return {"enabled": bool(self.params.enabled), "map_id": None,
                    "mode": "", "platforms": 0, "spawn_points": 0,
                    "capacity_total": 0, "seen_platforms": 0,
                    "predicted_total": 0.0}
        base = model.summary(now)
        base.update({
            "map_id": self.map_id,
            "mode": self.platform_mode,
            "mapped_platforms": len(self.platform_mapping),
            "errors": len(self.errors),
        })
        return base


__all__ = ["PlatformSpawnModel", "SpawnModelParams", "SpawnPoint",
           "PlatformSpawnState", "platforms_from_footholds",
           "map_platforms_to_topology", "SpawnModelRuntime"]
