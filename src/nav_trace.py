"""
导航轨迹录制（离线支路第一步）：默认关闭，关闭时所有写入口都是 no-op。

为什么单独成模块：
  · 回放/A-B 需要的是“运行时真正看到的坐标、真正下发的每段路径、真正收到的
    到达/超时回执”，而不是事后从动作文本里猜；把这些记录点集中到一层，
    combat_fsm 只需要在关键决策点调四个函数；
  · 默认必须零开销：没有 NAV_TRACE_PATH 时连 JSON 序列化都不做，更不会创建
    文件；真机挂机不因为“忘了关录制”多写盘；
  · 写盘失败只能是告警，绝不能把主循环带崩——磁盘满/路径被占/权限不足都
    只告警一次，之后静默跳过本条轨迹，按键与寻路继续。

启用：
  环境变量 NAV_TRACE_PATH=/path/to/nav.jsonl
  （本任务不做 --trace-nav 命令行接线；main/UI 不在改动范围内）

JSONL schema（每行一个 JSON 对象，字段顺序固定）：
  obs   {"kind":"obs","t":float,"x":float|null,"y":float|null,
         "band":int|null,"source":str,"valid":bool}
        t 秒；x=玩家中心 x，y=脚底 y（与 FSM 消费的 player 同口径）；
        band=layer_band，source=layer_source；valid=false 表示该帧没有可用玩家。
  step  {"kind":"step","t":float,"action":str,"to":int|null,
         "key":[action,from,to,round(walk_x)]|null,
         "phase":"start"|"ok"|"timeout"}
        start=开始执行这一段；ok=换层判据命中/到达；timeout=单段或整段超时。
  event {"kind":"event","t":float,"name":"climb_start"|"climb_end"|"landed"|
         "jump_off"}
        只用于给回放对时；未知事件名直接忽略，避免把自由文本写进 schema。

边界：
  · 追加写（append），一行一次 flush，进程被强杀也最多丢最后半行；
  · 线程锁只保护单行写入，不改变 FSM 的单线程假设；
  · close()/reset() 只影响本模块，不触碰游戏按键或日志系统。
"""

from __future__ import annotations

import atexit
import json
import logging
import math
import os
import threading

logger = logging.getLogger("auto-maple.nav_trace")

ENV_PATH = "NAV_TRACE_PATH"

KIND_OBS = "obs"
KIND_STEP = "step"
KIND_EVENT = "event"

STEP_PHASES = ("start", "ok", "timeout")
EVENT_NAMES = ("climb_start", "climb_end", "landed", "jump_off")

# 进程级单例：默认 None；_INITIALIZED 用来保证“没有环境变量”时只读一次 env。
_TRACER = None
_INITIALIZED = False


def _finite(value):
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def _int_or_none(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _normalize_key(key):
    """把惩罚表 key 规整成 [action, from, to, round(walk_x)]；坏 key 写 null。"""
    if key is None:
        return None
    try:
        seq = list(key)
    except TypeError:
        return None
    if len(seq) < 4:
        return None
    action = str(seq[0] or "").strip().lower()
    from_id = _int_or_none(seq[1])
    to_id = _int_or_none(seq[2])
    walk_x = _finite(seq[3])
    if not action or from_id is None or to_id is None or walk_x is None:
        return None
    # 与 map_topology.edge_instance_key 同口径：walk_x 四舍五入到整数，
    # 否则下跳中点 360.0000001 和 360.0 会变成两个 key。
    return [action, from_id, to_id, int(round(walk_x))]


class NavTraceWriter:
    """单文件 JSONL 写入；任何异常都转成“告警一次 + 后续静默跳过”。"""

    def __init__(self, path):
        self.path = os.path.abspath(str(path))
        self.broken = False
        self._warned = False
        self._lock = threading.Lock()
        self._fh = None
        self._open()

    def _open(self):
        try:
            directory = os.path.dirname(self.path)
            if directory:
                os.makedirs(directory, exist_ok=True)
            # 行缓冲 + 每行 flush：真机异常退出时尾行尽量落盘；追加写避免一次
            # 崩溃重启就把上一段现场覆盖掉。
            self._fh = open(self.path, "a", encoding="utf-8", buffering=1)
        except Exception as e:                                   # noqa: BLE001
            self._fail(e)

    def _fail(self, exc):
        if not self._warned:
            # 只告警一次：磁盘满/路径被占时每帧 warning 会把日志刷爆。
            self._warned = True
            logger.warning("导航轨迹写入失败（后续静默跳过）: %s", exc)
        self.broken = True
        fh, self._fh = self._fh, None
        if fh is not None:
            try:
                fh.close()
            except Exception:                                    # noqa: BLE001
                pass

    def write(self, payload):
        if self.broken or self._fh is None:
            return False
        try:
            line = json.dumps(payload, ensure_ascii=False,
                              separators=(",", ":"))
            with self._lock:
                self._fh.write(line + "\n")
                self._fh.flush()
        except Exception as e:                                   # noqa: BLE001
            self._fail(e)
            return False
        return True

    def close(self):
        fh, self._fh = self._fh, None
        if fh is None:
            return
        try:
            fh.flush()
            fh.close()
        except Exception as e:                                   # noqa: BLE001
            self._fail(e)


def _ensure():
    """首次调用时读一次 NAV_TRACE_PATH；空值即永久关闭。"""
    global _TRACER, _INITIALIZED
    if _INITIALIZED:
        return
    _INITIALIZED = True
    raw = str(os.environ.get(ENV_PATH, "") or "").strip()
    if not raw:
        return
    try:
        _TRACER = NavTraceWriter(raw)
    except Exception as e:                                       # noqa: BLE001
        logger.warning("导航轨迹初始化失败（本次运行不录制）: %s", e)
        _TRACER = None


def _writer():
    _ensure()
    return _TRACER


def enabled():
    """当前是否配置了轨迹输出；未配置时调用方可以整段跳过取值/序列化。"""
    writer = _writer()
    return writer is not None and not writer.broken


def observe(t, x, y, band, source, valid=None):
    """记录一帧姿态观测；未启用/写入失败返回 False，绝不抛异常。"""
    writer = _writer()
    if writer is None or writer.broken:
        return False
    t = _finite(t)
    if t is None:
        return False
    x = _finite(x)
    y = _finite(y)
    if valid is None:
        valid = x is not None and y is not None
    return writer.write({
        "kind": KIND_OBS,
        "t": t,
        "x": x,
        "y": y,
        "band": _int_or_none(band),
        "source": str(source or ""),
        "valid": bool(valid),
    })


def step(t, action, to, key, phase):
    """记录一段路径的开始/到达/超时；phase 不在白名单时忽略。"""
    writer = _writer()
    if writer is None or writer.broken:
        return False
    t = _finite(t)
    phase = str(phase or "").strip().lower()
    if t is None or phase not in STEP_PHASES:
        return False
    return writer.write({
        "kind": KIND_STEP,
        "t": t,
        "action": str(action or ""),
        "to": _int_or_none(to),
        "key": _normalize_key(key),
        "phase": phase,
    })


def event(t, name):
    """记录阶段事件；只认 climb_start/climb_end/landed/jump_off。"""
    writer = _writer()
    if writer is None or writer.broken:
        return False
    t = _finite(t)
    name = str(name or "").strip().lower()
    if t is None or name not in EVENT_NAMES:
        return False
    return writer.write({"kind": KIND_EVENT, "t": t, "name": name})


def flush():
    writer = _writer()
    if writer is None:
        return False
    try:
        if writer._fh is not None:
            with writer._lock:
                writer._fh.flush()
    except Exception as e:                                       # noqa: BLE001
        writer._fail(e)
        return False
    return True


def close():
    """关闭当前 writer（自检/退出用）；下次 reset() 后才重新按 env 打开。"""
    global _TRACER, _INITIALIZED
    writer, _TRACER = _TRACER, None
    _INITIALIZED = True
    if writer is not None:
        writer.close()


def reset():
    """自检专用：忘掉单例并重新读环境变量。"""
    global _TRACER, _INITIALIZED
    writer, _TRACER = _TRACER, None
    _INITIALIZED = False
    if writer is not None:
        writer.close()


def trace_path():
    writer = _writer()
    return None if writer is None else writer.path


@atexit.register
def _close_at_exit():
    # 解释器退出兜底：正常路径由 close()/reset() 收尾，这里只防尾行丢失。
    global _TRACER
    writer = _TRACER
    if writer is not None:
        writer.close()


__all__ = [
    "ENV_PATH", "KIND_OBS", "KIND_STEP", "KIND_EVENT",
    "STEP_PHASES", "EVENT_NAMES", "NavTraceWriter",
    "enabled", "observe", "step", "event",
    "flush", "close", "reset", "trace_path",
]
