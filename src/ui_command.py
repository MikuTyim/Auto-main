"""
webui → 主循环的命令文件（第二步）：前端原子写 `logs/ui_command.json`，
主循环以 ≤5Hz 轮询，按 seq 幂等执行，结果写回 telemetry 的 cmd_ack。

为什么是文件而不是 HTTP 直连主循环：
  · 主循环不能起 http 服务（会把游戏线程暴露给浏览器，也会引入端口占用问题），
    webui 控制后端已经在本机回环上，让它在 POST 时原子落一个命令文件最省事；
  · 主循环只轮询磁盘，不阻塞抓帧；文件缺失/半截/JSON 坏都直接跳过并告警一次；
  · seq 单调：重复 POST、读端重读同一份文件都不会把 pause/stop 执行两次；
  · ts 超过 COMMAND_MAX_AGE_SEC 的命令直接丢弃，避免“脚本没启动时点的暂停”
    在几分钟后启动时突然生效。

命令只做白名单里的固定几件事，参数也只接受固定字段；任何越界都写进 ack.error，
不抛异常到主循环。
"""

from __future__ import annotations

import logging
import math
import time
from pathlib import Path

from .telemetry import LOG_DIR, atomic_write_json, read_telemetry

logger = logging.getLogger("auto-maple.ui_command")

COMMAND_FILENAME = "ui_command.json"
COMMAND_PATH = LOG_DIR / COMMAND_FILENAME
# 主循环轮询周期：≤5Hz（0.2s）足够让按钮反馈看起来即时，又不拖慢抓帧。
COMMAND_POLL_PERIOD_SEC = 0.2
# 命令有效期：脚本没启动时点的按钮不应该在很久以后突然执行。
COMMAND_MAX_AGE_SEC = 5.0

CMD_PAUSE = "pause"
CMD_RESUME = "resume"
CMD_STOP = "stop"
CMD_SWITCH_MAP = "switch_map"
CMD_SET_DISABLED = "set_disabled"
CMD_CLEAR_PENALTIES = "clear_penalties"
CMD_SET_ROUTE = "set_route"
CMD_SET_OCR_FOLLOW = "set_ocr_follow"
COMMANDS = (CMD_PAUSE, CMD_RESUME, CMD_STOP, CMD_SWITCH_MAP,
            CMD_SET_DISABLED, CMD_CLEAR_PENALTIES, CMD_SET_ROUTE,
            CMD_SET_OCR_FOLLOW)

_ALLOWED_KEYS = ("seq", "ts", "cmd", "args")

# 航点边界：x 是游戏窗口像素（1366×768 基准，留一倍余量兼容 4K 截图），
# band 是平台层键（屏幕模式为 floor(脚底Y/90)，小地图模式为 1000+层），
# 数量上限防止误贴一大段文本把 sidecar 和 FSM 内存撑爆。
ROUTE_MAX_WAYPOINTS = 64
ROUTE_X_MIN = 0.0
ROUTE_X_MAX = 8192.0
ROUTE_BAND_MIN = 0
ROUTE_BAND_MAX = 100000


def _finite(value):
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def _int(value):
    if isinstance(value, bool):
        raise ValueError("布尔值不是整数")
    try:
        return int(value)
    except (TypeError, ValueError):
        raise ValueError(f"不是整数：{value!r}")


def _bool(value, name):
    if not isinstance(value, bool):
        raise ValueError(f"{name} 必须是布尔值")
    return value


def _waypoint(item, index):
    """单条航点 → [x, band]；旧版纯整数写法按 [x, None] 兼容。

    落盘那一侧（combat_fsm.normalize_route）认的就是 [x, band]，控制台如果只
    收整数，带层限定的航点就会被整条丢弃或写成错层，这里在入口先按同一口径
    规整，并顺手把明显越界的值挡在写文件之前。
    """
    label = f"set_route.args.waypoints[{index}]"
    if isinstance(item, (list, tuple)):
        if not item or len(item) > 2:
            raise ValueError(f"{label} 必须是 [x, band] 或 [x]")
        raw_x = item[0]
        band = item[1] if len(item) > 1 else None
    else:
        raw_x, band = item, None
    if isinstance(raw_x, bool):
        raise ValueError(f"{label} x 必须是数字")
    x = _finite(raw_x)
    if x is None:
        raise ValueError(f"{label} x 必须是有限数字")
    if not (ROUTE_X_MIN <= x <= ROUTE_X_MAX):
        raise ValueError(f"{label} x 超出范围 {ROUTE_X_MIN:g}~{ROUTE_X_MAX:g}")
    if band is None or band == "":
        band_value = None
    else:
        if isinstance(band, bool):
            raise ValueError(f"{label} band 必须是整数或 null")
        if isinstance(band, float) and not band.is_integer():
            raise ValueError(f"{label} band 必须是整数或 null")
        band_value = _int(band)
        if not (ROUTE_BAND_MIN <= band_value <= ROUTE_BAND_MAX):
            raise ValueError(f"{label} band 超出范围 "
                             f"{ROUTE_BAND_MIN}~{ROUTE_BAND_MAX}")
    return [x, band_value]


def normalize_command(payload):
    """校验并补全命令；非法输入抛 ValueError（由 HTTP 层转 400）。"""
    if not isinstance(payload, dict):
        raise ValueError("命令必须是 JSON 对象")
    unknown = sorted(set(payload) - set(_ALLOWED_KEYS))
    if unknown:
        raise ValueError("不支持的命令字段：%s" % ", ".join(unknown))

    seq = _int(payload.get("seq"))
    if seq < 0:
        raise ValueError("seq 必须是非负整数")
    cmd = str(payload.get("cmd") or "").strip().lower()
    if cmd not in COMMANDS:
        raise ValueError("未知命令 %r（只接受 %s）"
                         % (cmd, " / ".join(COMMANDS)))
    raw_ts = payload.get("ts")
    ts = time.time() if raw_ts is None else _finite(raw_ts)
    if ts is None:
        raise ValueError("ts 必须是有限数字")

    args = payload.get("args")
    if args is None:
        args = {}
    if not isinstance(args, dict):
        raise ValueError("args 必须是 JSON 对象")

    if cmd == CMD_SWITCH_MAP:
        name = str(args.get("name") or "").strip()
        if not name:
            raise ValueError("switch_map 缺少 args.name")
        args = {"name": name}
    elif cmd == CMD_SET_DISABLED:
        action = str(args.get("action") or "").strip().lower()
        if not action:
            raise ValueError("set_disabled 缺少 args.action")
        args = {
            "action": action,
            "from": _int(args.get("from")),
            "to": _int(args.get("to")),
            "disabled": (True if "disabled" not in args
                         else _bool(args.get("disabled"), "disabled")),
        }
    elif cmd == CMD_CLEAR_PENALTIES:
        args = {}
    elif cmd == CMD_SET_OCR_FOLLOW:
        args = {"enabled": _bool(args.get("enabled"), "enabled")}
    elif cmd == CMD_SET_ROUTE:
        waypoints = args.get("waypoints")
        if waypoints is None:
            waypoints = []
        if not isinstance(waypoints, (list, tuple)):
            raise ValueError("set_route.args.waypoints 必须是数组")
        if len(waypoints) > ROUTE_MAX_WAYPOINTS:
            raise ValueError("set_route.args.waypoints 最多 %d 个（收到 %d）"
                             % (ROUTE_MAX_WAYPOINTS, len(waypoints)))
        clean = [_waypoint(item, i) for i, item in enumerate(waypoints)]
        args = {
            "enabled": (True if "enabled" not in args
                        else _bool(args.get("enabled"), "enabled")),
            "waypoints": clean,
            "index": max(0, _int(args.get("index", 0) or 0)),
        }
    else:
        args = {}

    return {"seq": seq, "ts": float(ts), "cmd": cmd, "args": args}


def write_command(path, payload):
    """原子写命令文件；返回归一化后的命令，失败抛 OSError。"""
    command = normalize_command(payload)
    atomic_write_json(path, command)
    return command


def apply_route(fsm, waypoints, index=0, enabled=True):
    """把航点写进 FSM：优先 set_route 方法，没有就回退 apply_command。

    CombatFSM 只有 apply_command("set_route", ...) 这一条入口；调用方若只认
    set_route，就会静默退化成“只记主循环状态”——回执显示成功，航点却没落盘
    sidecar，巡逻仍按旧路线走。两个入口都没有时返回 (None, None)，兜底语义
    （比如只记内存）交给调用方决定，别在这里假装成功。
    """
    setter = getattr(fsm, "set_route", None)
    if callable(setter):
        try:
            setter(waypoints, index=index, enabled=enabled)
        except TypeError:
            # 寻径并行实现的签名可能只收 waypoints；退回最小调用，别让
            # 路线命令因为关键字不匹配整个失败。
            setter(waypoints)
        return True, None
    command = getattr(fsm, "apply_command", None)
    if callable(command):
        result = command("set_route", {"waypoints": list(waypoints),
                                       "enabled": bool(enabled)}) or {}
        return bool(result.get("ok")), result.get("error")
    return None, None


def read_command(path):
    """容错读命令文件；返回 (dict|None, 错误文本)。复用遥测的读端实现。"""
    raw, data, error = read_telemetry(path)
    if data is None:
        return None, error
    return data, None


class CommandPoller:
    """按 seq 去重 + 过期丢弃；只返回“新且新鲜”的命令。"""

    def __init__(self, path=COMMAND_PATH, max_age=COMMAND_MAX_AGE_SEC,
                 clock=time.time):
        self.path = Path(path)
        self.max_age = max(0.0, float(max_age))
        self._clock = clock
        self.last_seq = -1

    def poll(self, now=None):
        data, error = read_command(self.path)
        if data is None:
            return None
        try:
            command = normalize_command(data)
        except ValueError as e:
            logger.warning("忽略非法 UI 命令：%s", e)
            return None
        if command["seq"] <= self.last_seq:
            return None
        # 过期命令也标记为已消费，避免每个轮询周期反复解析同一个文件。
        self.last_seq = command["seq"]
        now = self._clock() if now is None else float(now)
        if self.max_age > 0.0 and (now - command["ts"]) > self.max_age:
            logger.warning("忽略过期 UI 命令 seq=%s cmd=%s（%.1fs 前）",
                           command["seq"], command["cmd"], now - command["ts"])
            return None
        return command


def _outcome(value):
    """处理器返回 None/True/str/(ok,error)；统一成 (ok, error)。"""
    if value is None:
        return True, None
    if isinstance(value, tuple) and len(value) == 2:
        return bool(value[0]), (None if value[1] is None else str(value[1]))
    if isinstance(value, bool):
        return value, None
    if isinstance(value, str):
        return False, value
    return True, None


class CommandRouter:
    """把归一化命令分发给主循环提供的处理器，并维护最近一次 ack。

    处理器都是可选注入：没注入时按 FSM/拓扑的公开方法兜底；stop 必须由
    main 注入（它要走现有抬键/停机链路），否则命令会以 ok=False 明确失败，
    不会静默假装停掉。
    """

    def __init__(self, *, fsm=None, topology=None, clock=time.time,
                 pause=None, resume=None, stop=None, switch_map=None,
                 set_disabled=None, clear_penalties=None, set_route=None,
                 set_ocr_follow=None, logger=logger):
        self.fsm = fsm
        self._topology = topology
        self._clock = clock
        self._logger = logger
        self._handlers = {
            CMD_PAUSE: pause,
            CMD_RESUME: resume,
            CMD_STOP: stop,
            CMD_SWITCH_MAP: switch_map,
            CMD_SET_DISABLED: set_disabled,
            CMD_CLEAR_PENALTIES: clear_penalties,
            CMD_SET_ROUTE: set_route,
            CMD_SET_OCR_FOLLOW: set_ocr_follow,
        }
        self.last_seq = -1
        self.last_ack = {"seq": None, "ok": None, "error": None}
        self.route = {"enabled": False, "waypoints": [], "index": 0}

    # ── 状态 ────────────────────────────────────────────────────────
    def topology(self):
        topo = self._topology
        if callable(topo):
            try:
                return topo()
            except Exception:                                    # noqa: BLE001
                return None
        if topo is not None:
            return topo
        return getattr(self.fsm, "topology", None)

    def route_state(self):
        return {"enabled": bool(self.route.get("enabled")),
                "waypoints": len(self.route.get("waypoints") or ()),
                "index": int(self.route.get("index") or 0)}

    # ── 分发 ────────────────────────────────────────────────────────
    def apply(self, command, now=None):
        """执行一条已归一化命令；重复 seq 直接返回上次 ack，不重复执行。"""
        try:
            command = normalize_command(command)
        except ValueError as e:
            ack = {"seq": None, "ok": False, "error": str(e)}
            self.last_ack = ack
            return ack
        seq = command["seq"]
        if seq <= self.last_seq:
            return dict(self.last_ack, duplicate=True)
        self.last_seq = seq
        now = self._clock() if now is None else float(now)

        handler = self._handlers.get(command["cmd"])
        try:
            if handler is not None:
                outcome = handler(command["args"])
            else:
                outcome = self._default(command["cmd"], command["args"], now)
            ok, error = _outcome(outcome)
        except Exception as e:                                   # noqa: BLE001
            self._logger.error("UI 命令 %s(seq=%s) 执行失败: %s",
                               command["cmd"], seq, e)
            ok, error = False, str(e)
        ack = {"seq": seq, "ok": bool(ok), "error": error}
        self.last_ack = ack
        return ack

    # ── 缺省实现（不注入处理器时）──────────────────────────────────
    def _default(self, cmd, args, now):
        if cmd == CMD_PAUSE:
            suspend = getattr(self.fsm, "suspend", None)
            if not callable(suspend):
                return False, "没有可用的暂停入口（未注入 pause）"
            suspend(now, "UI 暂停")
            return True, None
        if cmd == CMD_RESUME:
            resume = getattr(self.fsm, "exit_override", None)
            if not callable(resume):
                return False, "没有可用的恢复入口（未注入 resume）"
            resume(now)
            return True, None
        if cmd == CMD_STOP:
            # stop 必须走 main 的抬键链路，这里绝不自己猜。
            return False, "未接线停机链路（main 必须注入 stop）"
        if cmd == CMD_SWITCH_MAP:
            return False, "未接线地图切换（main 必须注入 switch_map）"
        if cmd == CMD_SET_OCR_FOLLOW:
            return False, "未接线 OCR 跟随（main 必须注入 set_ocr_follow）"
        if cmd == CMD_SET_DISABLED:
            topo = self.topology()
            if topo is None:
                return False, "当前没有拓扑"
            action, from_id, to_id = args["action"], args["from"], args["to"]
            if args["disabled"]:
                ok, detail = topo.disable_edge(action, from_id, to_id)
            else:
                ok, detail = topo.enable_edge(action, from_id, to_id)
            # 未持久化（NAV_STATE_ENABLED=False / 没绑定 sidecar）时拓扑已在
            # 内存里生效，按钮应该显示成功；把“重启后失效”放进 ack.error 提示。
            return True, (None if ok else detail)
        if cmd == CMD_CLEAR_PENALTIES:
            topo = self.topology()
            if topo is None:
                return False, "当前没有拓扑"
            topo.clear_edge_penalties()
            return True, None
        if cmd == CMD_SET_ROUTE:
            ok, error = apply_route(self.fsm, args.get("waypoints") or (),
                                    index=args.get("index", 0),
                                    enabled=args.get("enabled", True))
            if ok is not None:
                return ok, error
            self.route = {
                "enabled": bool(args.get("enabled", True)),
                "waypoints": list(args.get("waypoints") or ()),
                "index": int(args.get("index", 0) or 0),
            }
            return True, None
        return False, f"未知命令 {cmd}"
