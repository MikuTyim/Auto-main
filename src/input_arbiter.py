"""按键单出口仲裁：所有 keydown/keyup 在这里编号、排序、成对下发。

为什么要这一层（而不是各处直接调后端）：
  · 主循环、CombatFSM、Dash、换线序列、补药是**多个子系统**，同一帧都可能发
    按键。各自直发后端时，谁先谁后取决于调用顺序，日志里也看不出谁按的；
  · 短按（down→保持→up）跨帧存在，另一个子系统的 down 很容易插进这一对之间，
    游戏侧看到的是“按了一半的键”，排查时无法复现；
  · 出异常时后端的按下集合可能残留，方向键留按下会让角色一直跑。

约定（与主循环的帧边界配合）：
  · begin_frame() → 本帧子系统提交指令（只入队，不下发）
    end_frame()/flush() → 按“方向键 → 跳跃/技能 → 其他”稳定排序后依次下发；
  · 每条真正下发的事件都带全局单调 seq，日志/诊断只看这一个出口；
  · 短按对（tap）打开期间，**其他键的 down 一律延后**到这一对收尾之后，
    因此不会出现跨键插入；短按的 up 到点（或超时兜底）收尾；
  · 同一帧内同一键的重复 down/tap 合并为一次；同帧先 up 再来的 down 视为
    “抬起后补发”，直接丢弃；
  · 未按下就 up（非 force）丢弃；release_all 的兜底 up 走 force=True，
    保持“宁可多抬一次也不漏抬”的既有语义；
  · 后端抛异常时先清空按下集合并尽力抬键，再把异常抛给 controller 记录。

本模块不 import controller / main，只依赖 stdlib + config + keyboard_backend 的
纯函数，方便离线自检直接构造假后端做压力测试。
"""

from __future__ import annotations

import logging
import time
from collections import deque
from dataclasses import dataclass

from . import config as cfg
from .keyboard_backend import normalize_key

logger = logging.getLogger("auto-maple.input")

# 同帧执行顺序：数值越小越先下发（方向键 → 跳跃/技能 → 其他）
PRIORITY_DIRECTION = 0
PRIORITY_SKILL = 1
PRIORITY_OTHER = 2

# 短按对兜底收尾的宽限：正常路径由 controller.tick 到点抬键，
# 这里只防“up 丢了”导致其他键被永久延后。
TAP_CLOSE_GRACE_SEC = 0.25


def _cfg_key(name, default=""):
    value = getattr(cfg, name, default)
    return str(value or "").strip()


def direction_keys():
    """方向键集合（含抓梯键，默认就是 up）。"""
    keys = {_cfg_key("KEY_LEFT", "left"), _cfg_key("KEY_RIGHT", "right"),
            _cfg_key("KEY_UP", "up"), _cfg_key("KEY_DOWN", "down"),
            _cfg_key("KEY_LADDER_GRAB", "up")}
    keys.discard("")
    return {normalize_key(k) for k in keys}


def skill_keys():
    """跳跃/技能键：优先级排在方向键之后、其他键之前。"""
    keys = {_cfg_key("KEY_JUMP", "space"), _cfg_key("KEY_ATTACK", "e"),
            _cfg_key("KEY_ATTACK_GROUP", "r"), _cfg_key("KEY_DASH", "")}
    keys.discard("")
    return {normalize_key(k) for k in keys}


def key_priority(key):
    """按键所属优先级：方向键 0 / 跳跃技能 1 / 其他 2。"""
    try:
        name = normalize_key(key)
    except Exception:                                            # noqa: BLE001
        name = str(key or "").strip().lower()
    if name in direction_keys():
        return PRIORITY_DIRECTION
    if name in skill_keys():
        return PRIORITY_SKILL
    return PRIORITY_OTHER


@dataclass
class KeyEvent:
    """一次真正下发到后端的事件（seq 全局单调）。"""

    seq: int
    kind: str            # "down" / "up"
    key: str
    frame: int
    batch: int
    force: bool = False
    reason: str = ""
    tap: bool = False    # down 属于短按对（自检据此检查跨键插入）


@dataclass
class _Op:
    """等待下发的指令（一帧内多条按优先级 + 提交顺序排序）。"""

    kind: str            # "down" / "up" / "tap"
    key: str
    order: int
    hold: float = 0.0
    force: bool = False
    reason: str = ""


class InputArbiter:
    """按键单出口：排队、编号、定序、成对、异常兜底。"""

    def __init__(self, backend, clock=time.perf_counter, max_events=512):
        # backend 可以是后端对象，也可以是返回后端对象的函数：controller 允许
        # 运行时替换 self.keyboard（自检/扩展），取用时再解析就不会拿旧对象。
        self._backend = backend if callable(backend) else (lambda: backend)
        self.clock = clock
        self.seq = 0
        self.batch = 0
        self.frame = 0
        self.dedup_count = 0        # 同帧重复 down/tap 被合并的次数
        self.dropped_up = 0         # 未按下就 up（非 force）被丢弃的次数
        self.reissue_dropped = 0    # 抬起后同帧补发被丢弃的次数
        self.deferred_count = 0     # 短按对未收尾而延后的 down/tap 次数
        self.cancelled_count = 0    # 被同键 up 取消的排队指令数
        self.error_count = 0
        self.events = deque(maxlen=max_events)
        self.on_tap = None          # 可选回调 (key, deadline)：短按真正下发时通知
        self._queue = []
        self._pressed = {}          # key -> {"seq": int, "deadline": float|None}
        self._open_tap = None       # 正在保持中的短按键
        self._open_tap_deadline = 0.0
        self._batch_open = False
        self._batch_up = set()
        self._batch_down = set()
        self._order = 0

    # ── 只读状态 ────────────────────────────────────────────────────
    @property
    def pressed(self):
        return set(self._pressed)

    @property
    def batch_open(self):
        return self._batch_open

    def stats(self):
        """一行可打印的键序状态（主循环状态行用，不含密钥内容）。"""
        return {
            "seq": int(self.seq),
            "batch": int(self.batch),
            "queued": len(self._queue),
            "pressed": sorted(self._pressed),
            "open_tap": self._open_tap,
            "dedup": int(self.dedup_count),
            "deferred": int(self.deferred_count),
            "dropped_up": int(self.dropped_up),
            "errors": int(self.error_count),
        }

    def stats_text(self):
        st = self.stats()
        pressed = ",".join(st["pressed"]) or "-"
        return ("键序 seq=%d batch=%d queue=%d pressed=%s dedup=%d defer=%d "
                "drop_up=%d err=%d" % (
                    st["seq"], st["batch"], st["queued"], pressed,
                    st["dedup"], st["deferred"], st["dropped_up"],
                    st["errors"]))

    # ── 帧边界 ──────────────────────────────────────────────────────
    def begin_frame(self, frame_id=None):
        """进入新的一帧：上一帧残留（被延后的指令）先按旧序落地。"""
        self._flush()
        self.batch += 1
        self.frame = int(frame_id if frame_id is not None else self.batch)
        self._batch_open = True
        self._batch_up = set()
        self._batch_down = set()
        self._order = 0

    def end_frame(self):
        """帧结束：按下发顺序把本帧所有指令一次性发完。"""
        self._flush()
        self._batch_open = False

    def flush(self):
        """显式落地（不等帧结束；主循环在决策后调用一次）。"""
        self._flush()

    def release_due(self, now=None):
        """短按对到点兜底收尾；返回被兜底抬起的键列表。"""
        if self._open_tap is None:
            return []
        now = float(self.clock() if now is None else now)
        if now < self._open_tap_deadline + TAP_CLOSE_GRACE_SEC:
            return []
        key = self._open_tap
        self._open_tap = None
        self._open_tap_deadline = 0.0
        if key in self._pressed:
            self._emit("up", key, force=True, reason="tap_timeout")
            return [key]
        return []

    def forget_all(self):
        """清空排队与按下集合（release_all 后调用：后端已按自己的集合补抬）。"""
        self._queue.clear()
        self._open_tap = None
        self._open_tap_deadline = 0.0
        self._pressed.clear()
        self._batch_up.clear()
        self._batch_down.clear()

    def abort(self, reason=""):
        """异常路径：清空按下集合，并尽力把已按下的键抬起来。"""
        self.error_count += 1
        self._queue.clear()
        self._open_tap = None
        self._open_tap_deadline = 0.0
        keys = sorted(self._pressed)
        # 先清集合：即使下面的抬键全部失败，“已按下集合为空”也必须成立
        self._pressed.clear()
        self._batch_up.clear()
        self._batch_down.clear()
        backend = self._backend()
        try:
            backend.release_all()
        except Exception as exc:                                 # noqa: BLE001
            logger.critical("⌨️ 异常后释放按键失败（%s）: %s", backend.name, exc)
        if keys:
            logger.critical("⌨️ 按键异常，已清空按下集合并补抬: %s（%s）",
                            ",".join(keys), reason or "unknown")

    # ── 指令入口（供 controller 调用）────────────────────────────────
    def key_down(self, key, hold=None, reason=""):
        """按下；hold 非 None 表示短按（down 后到点由 tick 抬起）。"""
        name = normalize_key(key)
        kind = "tap" if hold is not None else "down"
        self._submit(_Op(kind, name, self._next_order(),
                         hold=max(0.0, float(hold or 0.0)), reason=reason))

    def key_up(self, key, force=False, reason=""):
        """抬起；force=True 是 release_all 的兜底抬键（未按下也发）。"""
        name = normalize_key(key)
        self._cancel_queued(name)
        self._submit(_Op("up", name, self._next_order(),
                         force=bool(force), reason=reason))

    def press(self, key, hold=0.05, reason=""):
        """短按一次（等价 key_down(hold=...)）。"""
        self.key_down(key, hold=hold, reason=reason)

    # ── 内部：提交与下发 ─────────────────────────────────────────────
    def _next_order(self):
        self._order += 1
        return self._order

    def _submit(self, op):
        if self._batch_open:
            self._queue.append(op)
            return
        # 非主循环路径（自检 / 宏脚本）没有帧边界：一条指令自成一批立即下发
        self._queue.append(op)
        self._flush()

    def _cancel_queued(self, key):
        """同键 up 到来时取消尚未下发的 down/tap，避免“抬起后又补发”。"""
        if not self._queue:
            return
        keep = []
        for op in self._queue:
            if op.key == key and op.kind in ("down", "tap"):
                self.cancelled_count += 1
                continue
            keep.append(op)
        self._queue = keep

    def _flush(self, now=None):
        if not self._queue:
            return
        now = float(self.clock() if now is None else now)
        self._expire_open_tap(now)
        ops = sorted(self._queue,
                     key=lambda op: (key_priority(op.key), op.order))
        self._queue = []
        deferred = []
        for op in ops:
            if op.kind == "up":
                self._do_up(op)
                continue
            if op.key in self._batch_up:
                # 同一帧里先抬后按 = 抬起后补发，丢弃（优先级高于延后）
                self.reissue_dropped += 1
                continue
            if op.key in self._pressed:
                # 同一帧重复按下：合并（tap 也只算一次）
                self.dedup_count += 1
                continue
            if self._open_tap is not None:
                # 短按对未收尾：任何其他键的 down 都不许插进去
                deferred.append(op)
                self.deferred_count += 1
                continue
            self._do_down(op, now)
        self._queue.extend(deferred)

    def _expire_open_tap(self, now):
        if self._open_tap is None:
            return
        if now < self._open_tap_deadline + TAP_CLOSE_GRACE_SEC:
            return
        key = self._open_tap
        self._open_tap = None
        self._open_tap_deadline = 0.0
        if key in self._pressed:
            self._emit("up", key, force=True, reason="tap_timeout")

    def _do_down(self, op, now):
        event = self._emit("down", op.key, reason=op.reason)
        self._batch_down.add(op.key)
        if op.kind == "tap":
            event.tap = True
            deadline = now + op.hold
            self._open_tap = op.key
            self._open_tap_deadline = deadline
            self._pressed[op.key]["deadline"] = deadline
            if self.on_tap is not None:
                try:
                    self.on_tap(op.key, deadline)
                except Exception as exc:                         # noqa: BLE001
                    logger.warning("⌨️ 短按回调异常（不影响按键）: %s", exc)

    def _do_up(self, op):
        if op.key not in self._pressed:
            if not op.force:
                self.dropped_up += 1
                return
            # force：未按下也要发（release_all 的兜底语义）
            self._emit("up", op.key, force=True, reason=op.reason)
            self._batch_up.add(op.key)
            return
        self._emit("up", op.key, force=op.force, reason=op.reason)
        self._batch_up.add(op.key)

    def _emit(self, kind, key, force=False, reason=""):
        backend = self._backend()
        self.seq += 1
        seq = self.seq
        try:
            if kind == "down":
                backend.key_down(key)
            else:
                backend.key_up(key)
        except Exception:
            self.abort("%s(%s) 失败" % (kind, key))
            raise
        if kind == "down":
            self._pressed.setdefault(key, {"seq": seq, "deadline": None})
        else:
            self._pressed.pop(key, None)
            if self._open_tap == key:
                self._open_tap = None
                self._open_tap_deadline = 0.0
        self.events.append(KeyEvent(
            seq=seq, kind=kind, key=key, frame=self.frame,
            batch=self.batch, force=force, reason=reason))
        logger.debug("⌨️ #%d %s %s frame=%d batch=%d%s", seq, kind, key,
                     self.frame, self.batch, ("（%s）" % reason) if reason else "")
        return self.events[-1]
