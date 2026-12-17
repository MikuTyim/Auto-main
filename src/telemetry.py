"""
运行遥测数据面（第二步）：把主循环里的实时状态压成一份 4Hz 的 JSON 快照，
供 webui 控制后端用 `GET /api/telemetry` 原样读出。

为什么是文件而不是 WebSocket/SSE：
  · 主循环与 webui 后端是两个进程，写文件 + 原子替换是最小的跨进程契约，
    不需要把 http 服务塞进主循环，也不会因为浏览器断开影响挂机；
  · 4Hz（TELEMETRY_PERIOD_SEC=0.25）对页面足够，对主循环只是一次
    json.dump；再快只会白烧 CPU，再慢按钮反馈会明显延迟；
  · `.tmp` + `os.replace` 保证读端永远看不到半截 JSON；读端仍按“缺失/半截
    都返回空壳”处理，避免控制后端因为主循环没启动就 500。

数据优先级：
  · 顶层状态/路径/边/路线优先取 `CombatFSM.snapshot_state()`（寻径并行实现
    中，合入后自动生效）；没有该方法时用 getattr 兜底，不 import combat_fsm；
  · 小地图/玩家由主循环直接传入（计时段在 main 里，tracker 本身没有耗时字段）。

本模块只依赖标准库，Linux 离线自检可以直接 import。
"""

from __future__ import annotations

import json
import logging
import math
import os
import threading
import time
from pathlib import Path

logger = logging.getLogger("auto-maple.telemetry")

# 固定路径/频率常量：配置键预算已满，不再新增可调项。
ROOT = Path(__file__).resolve().parents[1]
LOG_DIR = ROOT / "logs"
TELEMETRY_FILENAME = "telemetry.json"
TELEMETRY_PATH = LOG_DIR / TELEMETRY_FILENAME
TELEMETRY_PERIOD_SEC = 0.25

STATE_RUNNING = "running"
STATE_STANDBY = "standby"
STATE_PAUSED = "paused"
STATE_ESTOP = "estop"
STATES = (STATE_RUNNING, STATE_STANDBY, STATE_PAUSED, STATE_ESTOP)

# FSM 里这些状态意味着“已抬键冻结”；映射成 paused 而不是 running。
_PAUSED_FSM_STATES = ("paused", "stuck_pause", "stuck_escape", "override")
# 没有玩家/无怪待机：进程在跑，但没有实际动作，页面显示“待命”。
_STANDBY_FSM_STATES = ("idle", "no_player")


def _finite(value):
    """转成有限 float；None/NaN/inf/非数字一律 None。"""
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def _int_or_none(value):
    """整数化；bool 是 int 子类，必须显式挡掉。"""
    if isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _text(value):
    return "" if value is None else str(value)


def _point(value):
    """(x, y) → 两个有限 float；坏值返回 (None, None)。"""
    if value is None:
        return None, None
    try:
        x, y = float(value[0]), float(value[1])
    except (TypeError, ValueError, IndexError, KeyError):
        return None, None
    if not (math.isfinite(x) and math.isfinite(y)):
        return None, None
    return x, y


def empty_payload(ts=None):
    """契约里的完整空壳；API 503 与缺字段兜底都用它。"""
    return {
        "ts": time.time() if ts is None else float(ts),
        "map": {"id": None, "name": ""},
        "state": STATE_STANDBY,
        "minimap": {"band": None, "source": "screen", "valid": False,
                    "x": None, "y": None, "cost_ms": 0.0,
                    "latency_ms": 0.0, "age": None},
        "player": {"x": None, "y": None, "vx": 0.0, "vy": 0.0,
                   "band": None, "source": "screen"},
        "path": {"goal": None, "steps": 0, "index": 0},
        "edge_state": {"penalties": [], "disabled": []},
        "route": {"enabled": False, "waypoints": 0, "index": 0},
        "ocr": {"enabled": False, "available": False,
                "last_text": "", "error": ""},
        "cmd_ack": {"seq": None, "ok": None, "error": None},
    }


def _section(value):
    """只接受 dict；其它类型当空表。"""
    return value if isinstance(value, dict) else {}


def normalize_payload(payload):
    """唯一 schema 入口：坏字段一律压回默认值，绝不让页面拿到半截结构。

    读端容错靠这里：文件缺失/半截时用 empty_payload() 顶上去；正常路径则在
    写盘前做一次，保证字段集合与循环类型稳定。
    """
    src = _section(payload)
    base = empty_payload()

    ts = _finite(src.get("ts"))
    if ts is not None:
        base["ts"] = ts

    raw_map = _section(src.get("map"))
    map_id = raw_map.get("id")
    if isinstance(map_id, bool) or not isinstance(
            map_id, (str, int, float, type(None))):
        map_id = None
    base["map"] = {"id": map_id, "name": _text(raw_map.get("name"))}

    state = str(src.get("state") or "").strip().lower()
    base["state"] = state if state in STATES else STATE_STANDBY

    raw_mm = _section(src.get("minimap"))
    mm_point = _point(raw_mm.get("point"))
    mm_x = _finite(raw_mm.get("x"))
    mm_y = _finite(raw_mm.get("y"))
    if mm_x is None and mm_point[0] is not None:
        mm_x = mm_point[0]
    if mm_y is None and mm_point[1] is not None:
        mm_y = mm_point[1]
    mm_age = _finite(raw_mm.get("age"))
    mm_latency = _finite(raw_mm.get("latency_ms"))
    if mm_latency is None and mm_age is not None:
        # 读端只拿到 age 时补出观测延迟，避免旧版本/半截数据里 latency 恒 0。
        mm_latency = max(0.0, mm_age * 1000.0)
    base["minimap"] = {
        "band": _int_or_none(raw_mm.get("band")),
        "source": str(raw_mm.get("source") or "screen"),
        "valid": bool(raw_mm.get("valid")),
        "x": mm_x,
        "y": mm_y,
        "cost_ms": max(0.0, _finite(raw_mm.get("cost_ms")) or 0.0),
        "latency_ms": max(0.0, mm_latency or 0.0),
        "age": mm_age,
    }

    raw_player = _section(src.get("player"))
    px, py = _point(raw_player.get("point"))
    base["player"] = {
        "x": _finite(raw_player.get("x")) if _finite(
            raw_player.get("x")) is not None else px,
        "y": _finite(raw_player.get("y")) if _finite(
            raw_player.get("y")) is not None else py,
        "vx": _finite(raw_player.get("vx")) or 0.0,
        "vy": _finite(raw_player.get("vy")) or 0.0,
        "band": _int_or_none(raw_player.get("band")),
        "source": str(raw_player.get("source") or "screen"),
    }

    raw_path = _section(src.get("path"))
    steps = _int_or_none(raw_path.get("steps"))
    index = _int_or_none(raw_path.get("index"))
    base["path"] = {
        "goal": _int_or_none(raw_path.get("goal")),
        "steps": max(0, steps or 0),
        "index": max(0, index or 0),
    }

    raw_edges = _section(src.get("edge_state"))
    penalties = []
    for item in raw_edges.get("penalties") or ():
        row = _section(item)
        key = row.get("key")
        if isinstance(key, (list, tuple)):
            key = _penalty_key_text(tuple(key))
        elif key is not None:
            key = str(key)
        count = _int_or_none(row.get("count"))
        if key is None or count is None:
            continue
        penalties.append({"key": key, "count": max(0, count)})
    disabled = []
    for item in raw_edges.get("disabled") or ():
        if isinstance(item, dict):
            action = str(item.get("action") or "").strip().lower()
            from_id = _int_or_none(item.get("from"))
            to_id = _int_or_none(item.get("to"))
            if action and from_id is not None and to_id is not None:
                disabled.append(_disabled_key_text(
                    (action, from_id, to_id)))
        elif isinstance(item, (list, tuple)) and len(item) >= 3:
            try:
                disabled.append(_disabled_key_text(
                    (str(item[0]).lower(), int(item[1]), int(item[2]))))
            except (TypeError, ValueError):
                continue
        elif item is not None:
            disabled.append(str(item))
    base["edge_state"] = {"penalties": penalties, "disabled": disabled}

    raw_route = _section(src.get("route"))
    waypoints = raw_route.get("waypoints")
    if isinstance(waypoints, (list, tuple)):
        waypoints = len(waypoints)
    base["route"] = {
        "enabled": bool(raw_route.get("enabled")),
        "waypoints": max(0, _int_or_none(waypoints) or 0),
        "index": max(0, _int_or_none(raw_route.get("index")) or 0),
    }

    raw_ocr = _section(src.get("ocr"))
    base["ocr"] = {
        "enabled": bool(raw_ocr.get("enabled")),
        "available": bool(raw_ocr.get("available")),
        "last_text": _text(raw_ocr.get("last_text")),
        "error": _text(raw_ocr.get("error")),
    }

    raw_ack = _section(src.get("cmd_ack"))
    ok = raw_ack.get("ok")
    base["cmd_ack"] = {
        "seq": _int_or_none(raw_ack.get("seq")),
        "ok": None if ok is None else bool(ok),
        "error": None if raw_ack.get("error") is None
        else str(raw_ack.get("error")),
    }
    return base


def _penalty_key_text(key):
    """惩罚表 key → "action:from>to@walk_x"（页面直接显示，不用解析元组）。"""
    try:
        action, from_id, to_id, walk_x = key[0], key[1], key[2], key[3]
        return f"{action}:{int(from_id)}>{int(to_id)}@{int(round(float(walk_x)))}"
    except (TypeError, ValueError, IndexError):
        return str(key)


def _disabled_key_text(key):
    try:
        action, from_id, to_id = key[0], key[1], key[2]
        return f"{action}:{int(from_id)}>{int(to_id)}"
    except (TypeError, ValueError, IndexError):
        return str(key)


def fsm_snapshot(fsm):
    """优先用 CombatFSM.snapshot_state()；未合入/异常时返回空表走 getattr 兜底。"""
    getter = getattr(fsm, "snapshot_state", None)
    if not callable(getter):
        return {}
    try:
        data = getter()
    except Exception as e:                                       # noqa: BLE001
        logger.debug("CombatFSM.snapshot_state() 失败，改用字段兜底: %s", e)
        return {}
    return data if isinstance(data, dict) else {}


def minimap_view(state, cost_ms=None):
    """小地图快照 → 契约字段；latency_ms 用 tracker 的 age（秒）×1000。"""
    data = _section(state)
    x, y = _point(data.get("point"))
    if x is None:
        x = _finite(data.get("x"))
    if y is None:
        y = _finite(data.get("y"))
    age = _finite(data.get("age"))
    band = data.get("band_key")
    if band is None:
        band = data.get("band")
    return {
        "band": _int_or_none(band),
        "source": str(data.get("source") or "screen"),
        "valid": bool(data.get("valid")),
        "x": x,
        "y": y,
        "cost_ms": max(0.0, _finite(cost_ms) or 0.0),
        "latency_ms": 0.0 if age is None else max(0.0, age * 1000.0),
        "age": age,
    }


def player_view(player, minimap=None, band=None, source="screen",
                velocity=None, pose=None):
    """玩家点：小地图来源用 ROI 像素，屏幕来源用脚底/中心像素。

    这样页面上的角色点与拓扑画布共用同一套坐标：拓扑是 ROI 坐标时小地图点
    直接落上去；拓扑是屏幕坐标时用检测框的脚底 y（与平台带号同口径）。
    """
    x = y = None
    if str(source or "screen") == "minimap":
        x, y = _point(_section(minimap).get("point"))
    if x is None and player is not None:
        feet = getattr(player, "bottom_center", None)
        if feet is None:
            feet = getattr(player, "center", None)
        if feet is None:
            x, y = _point(player)
        else:
            x, y = _point(feet)
    vx = vy = 0.0
    if isinstance(velocity, (list, tuple)) and len(velocity) >= 2:
        vx = _finite(velocity[0]) or 0.0
        vy = _finite(velocity[1]) or 0.0
    pose_data = _section(pose)
    if pose_data:
        vx = _finite(pose_data.get("vx")) or vx
        vy = _finite(pose_data.get("vy")) or vy
    return {"x": x, "y": y, "vx": vx, "vy": vy,
            "band": _int_or_none(band), "source": str(source or "screen")}


def path_view(fsm):
    """换台路径：FSM 的 _path 是剩余步骤，goal 是目标平台。

    已走完段数只存在 `_path_done`（snapshot 里的 path.index 同源）；旧写法
    读的 `path_index` 在 CombatFSM 上并不存在，兜底路径永远显示 0。
    """
    path = list(getattr(fsm, "_path", ()) or ())
    return {
        "goal": _int_or_none(getattr(fsm, "_path_goal", None)),
        "steps": len(path),
        "index": max(0, _int_or_none(getattr(fsm, "_path_done", 0)) or 0),
    }


def edge_state_view(topology):
    """失败惩罚 + 禁用边；拓扑缺失/字段异常都当空表。"""
    penalties = []
    raw = getattr(topology, "edge_penalties", None)
    if isinstance(raw, dict):
        for key, count in raw.items():
            n = _int_or_none(count)
            if n is None:
                continue
            penalties.append({"key": _penalty_key_text(key), "count": n})
    disabled = []
    raw_disabled = getattr(topology, "disabled_edges", None)
    if raw_disabled:
        for key in raw_disabled:
            disabled.append(_disabled_key_text(key))
    return {"penalties": penalties, "disabled": disabled}


def route_state(fsm=None, extra=None):
    """路线快照：优先 FSM（寻径并行实现），否则用主循环保存的命令状态。"""
    for name in ("route_state", "ui_route_state"):
        getter = getattr(fsm, name, None)
        if callable(getter):
            try:
                data = getter()
                if isinstance(data, dict):
                    return data
            except Exception:                                    # noqa: BLE001
                pass
    data = _section(extra)
    waypoints = data.get("waypoints")
    if isinstance(waypoints, (list, tuple)):
        waypoints = len(waypoints)
    return {"enabled": bool(data.get("enabled")),
            "waypoints": max(0, _int_or_none(waypoints) or 0),
            "index": max(0, _int_or_none(data.get("index")) or 0)}


def state_view(fsm=None, running=True, paused=False, explicit=None):
    """映射成页面四态：running / standby / paused / estop。"""
    if explicit:
        text = str(explicit).strip().lower()
        if text in STATES:
            return text
    if not running:
        return STATE_ESTOP
    raw = str(getattr(fsm, "state", "") or "").strip().lower()
    if paused or raw in _PAUSED_FSM_STATES:
        return STATE_PAUSED
    if raw in _STANDBY_FSM_STATES:
        return STATE_STANDBY
    return STATE_RUNNING


def build_payload(*, running=True, fsm=None, topology=None, minimap=None,
                  minimap_cost_ms=None, player=None, layer_band=None,
                  layer_source="screen", map_name="", map_id=None,
                  route=None, ocr=None, paused=False, cmd_ack=None, ts=None,
                  velocity=None, snapshot=None):
    """主循环每帧可调用的组包入口；真正的 4Hz 节流在 TelemetryWriter 里。"""
    snap = snapshot if isinstance(snapshot, dict) else fsm_snapshot(fsm)
    base = empty_payload(ts)

    # 地图：snapshot_state() 有时会带更权威的识别结果，优先采用。
    map_block = _section(snap.get("map"))
    name = map_block.get("name")
    ident = map_block.get("id")
    base["map"] = {
        "id": ident if ident is not None else (
            map_id if map_id is not None else (map_name or None)),
        "name": _text(name if name not in (None, "") else map_name),
    }

    state = snap.get("state")
    base["state"] = state_view(
        fsm, running=running,
        paused=paused,
        explicit=state if state in STATES else None)
    if state not in STATES and snap:
        # snapshot_state() 可能直接给 running/standby/paused/estop 以外的新词，
        # 这里按 FSM 原状态兜底，避免页面出现未知状态。
        base["state"] = state_view(fsm, running=running, paused=paused)

    mm_block = _section(snap.get("minimap"))
    if mm_block:
        view = minimap_view(mm_block, minimap_cost_ms)
        # snapshot 没给耗时/延迟时保留本地计时
        for key in ("cost_ms", "latency_ms", "age", "point"):
            if key not in mm_block:
                view[key] = minimap_view(minimap, minimap_cost_ms)[key]
        base["minimap"] = view
    else:
        base["minimap"] = minimap_view(minimap, minimap_cost_ms)

    player_block = _section(snap.get("player"))
    if player_block:
        base["player"] = player_block
    else:
        base["player"] = player_view(
            player, minimap=minimap, band=layer_band,
            source=layer_source,
            velocity=velocity,
            pose=_section(minimap).get("pose"))

    path_block = _section(snap.get("path"))
    base["path"] = path_block or path_view(fsm)

    edge_block = _section(snap.get("edge_state"))
    base["edge_state"] = edge_block or edge_state_view(
        topology if topology is not None else getattr(fsm, "topology", None))

    route_block = _section(snap.get("route"))
    base["route"] = route_block or route_state(fsm, route)

    ocr_block = _section(ocr)
    if not ocr_block:
        ocr_block = _section(snap.get("ocr"))
    base["ocr"] = ocr_block

    # cmd_ack 只由主循环知道（snapshot_state 不参与命令执行），显式传入优先。
    ack_block = _section(cmd_ack)
    if not ack_block:
        ack_block = _section(snap.get("cmd_ack"))
    base["cmd_ack"] = ack_block
    return normalize_payload(base)


def atomic_write_json(path, payload):
    """`.tmp` + os.replace 原子写；fsync 保证断电/强杀后至少是完整旧文件。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = str(path) + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, separators=(",", ":"))
            fh.flush()
            os.fsync(fh.fileno())
        # Windows 上读端正开着目标文件时 os.replace 可能短暂报占用；重试几次，
        # 避免 command/telemetry 偶发写失败把页面卡在旧数据。
        last_error = None
        for _ in range(5):
            try:
                os.replace(tmp, path)
                return
            except OSError as exc:
                last_error = exc
                time.sleep(0.01)
        raise last_error
    except Exception:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass
        raise


class TelemetryWriter:
    """4Hz 原子写；写失败只告警一次并永久跳过，绝不影响主循环。"""

    def __init__(self, path=TELEMETRY_PATH, period=TELEMETRY_PERIOD_SEC,
                 clock=time.monotonic):
        self.path = Path(path)
        self.period = max(0.0, float(period))
        self._clock = clock
        self._lock = threading.Lock()
        self._last_write = None
        self._warned = False
        self.disabled = False
        self.last_payload = None

    def write(self, payload, force=False):
        """按 4Hz 节流写入；返回本次是否真的落盘。"""
        if self.disabled:
            return False
        with self._lock:
            now = self._clock()
            if (not force and self._last_write is not None
                    and (now - self._last_write) < self.period):
                return False
            data = normalize_payload(payload)
            try:
                atomic_write_json(self.path, data)
            except Exception as e:                               # noqa: BLE001
                if not self._warned:
                    self._warned = True
                    logger.warning("遥测写入失败（后续静默跳过）: %s", e)
                self.disabled = True
                return False
            self._last_write = now
            self.last_payload = data
            return True

    def close(self):
        """只清状态，不删文件：页面仍能读到最后一帧（主循环退出前会写 estop）。"""
        with self._lock:
            self._last_write = None


def read_telemetry(path=TELEMETRY_PATH):
    """读端容错：返回 (原始字节, 解析后的 dict, 错误文本)。

    文件不存在/为空/半截 JSON/不是对象都返回 (None, None, 原因)，
    调用方（webui）据此回 503 + 空壳，而不是 500 或抛异常。
    """
    path = Path(path)
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return None, None, "missing"
    except OSError as e:
        return None, None, f"read_failed: {e}"
    if not raw.strip():
        return None, None, "empty"
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None, None, "partial"
    if not isinstance(data, dict):
        return None, None, "not_object"
    return raw, data, None
