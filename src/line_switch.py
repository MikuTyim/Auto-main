"""
换线 / 回城的最小可用动作序列（第七阶段）。

Auto-main 原先没有任何换线/回城实现，游戏里的菜单层级、换线确认框、回城
卷轴快捷键都只能靠真机核对。所以这里不写死键序，而是把它做成**可配的安全
序列**：

  cfg.CHANNEL_SWITCH_STEPS / cfg.TOWN_RETURN_STEPS
    每步：{"name": "...",          # 日志用
           "keys": ["KEY_MENU"],   # 这里写配置键名，运行时取 cfg 的值
           "wait": 0.8,            # 该步最短等待（秒）
           "expect": "map"|"none"} # 是否必须检测到过图

安全约定：
  · cfg.CHANNEL_ACTION_ENABLED=False（默认）时 start() 直接返回 False，一个键都不按；
  · 任何一步解析到空键位（比如 KEY_CHANNEL_SELECT 没填）→ 整条序列立刻中止，
    不会“按一半停在那里”；
  · 等待全部非阻塞（update 驱动），不在主循环里 sleep；
  · 过图等待有 MAP_CHANGE_TIMEOUT，整条序列有 CHANNEL_SEQUENCE_TIMEOUT，
    失败后由调用方退避，不会连发。

过图判定：拿“按完该步时的帧签名”做基准，后续帧的签名差 >= MAP_CHANGE_MIN_DIFF
即认为进图；随后再等 MAP_STABLE_SEC 让画面稳定。
"""

from __future__ import annotations

from . import config as cfg


def signature_diff(a, b):
    """两个签名序列的平均绝对差；任一为空返回 None。"""
    if a is None or b is None:
        return None
    try:
        total = 0.0
        count = 0
        for left, right in zip(a, b):
            total += abs(float(left) - float(right))
            count += 1
        if count == 0:
            return None
        return total / count
    except Exception:                                            # noqa: BLE001
        return None


class ChannelAction:
    """换线/回城序列状态机；由主循环每帧 update() 推进。"""

    def __init__(self, controller, steps=None, name="channel"):
        self.controller = controller
        self.name = str(name)
        self.steps = list(steps or [])
        self.active = False
        self.state = "idle"
        self.action_text = ""
        self.last_error = ""
        self._index = 0
        self._phase = "idle"
        self._deadline = 0.0
        self._step_started = 0.0
        self._seq_started = 0.0
        self._baseline = None
        self._map_seen = True

    # ── 配置 ────────────────────────────────────────────────────────
    def configure(self, steps, name=None):
        self.steps = list(steps or [])
        if name:
            self.name = str(name)
        return self

    def describe(self):
        names = [str(step.get("name") or f"step{i}")
                 for i, step in enumerate(self.steps)]
        return f"{self.name}[{len(self.steps)}步] " + " -> ".join(names)

    @property
    def step_index(self):
        """当前步骤序号（1 起）；未激活时返回 0，供事件日志使用。"""
        return int(self._index) + 1 if self.active else 0

    # ── 启动 / 中止 ─────────────────────────────────────────────────
    def start(self, now, signature=None):
        if not bool(cfg.CHANNEL_ACTION_ENABLED):
            self.state = "disabled"
            return False
        if self.active:
            return False
        if not self.steps:
            self.state = "no_steps"
            self.last_error = "没有配置动作步骤"
            return False
        self.active = True
        self.last_error = ""
        self._index = 0
        self._seq_started = float(now)
        self._enter_step(float(now), signature)
        return self.active

    def abort(self, reason=""):
        self.active = False
        self.state = "aborted"
        self.last_error = str(reason)
        self.action_text = f"中止: {reason}"
        self.controller.release_all()
        self.controller.set_direction(None)

    # ── 单步 ────────────────────────────────────────────────────────
    def _enter_step(self, now, signature):
        step = self.steps[self._index]
        keys = list(step.get("keys") or [])
        resolved = []
        for key_name in keys:
            key = getattr(cfg, str(key_name), key_name)
            key = str(key or "").strip()
            if not key:
                self.abort(f"步骤「{step.get('name', self._index)}」"
                           f"键位未配置: {key_name}")
                return
            resolved.append(key)
        for key in resolved:
            # press_key 只按下、到点由 controller.tick() 松开，不阻塞主循环
            self.controller.press_key(key)
        self._phase = "wait"
        self._step_started = now
        self._baseline = signature
        self._map_seen = str(step.get("expect", "none")).lower() != "map"
        self._deadline = now + max(0.0, float(step.get("wait", 0.0)))
        self.state = f"step{self._index}"
        self.action_text = (f"{self.name}「{step.get('name', self._index)}」"
                            f" keys={resolved}")

    def update(self, now, signature=None, diff=None):
        """推进序列；返回 idle/running/done/timeout/aborted。"""
        if not self.active:
            return self.state
        now = float(now)
        if (now - self._seq_started) > float(cfg.CHANNEL_SEQUENCE_TIMEOUT):
            self.abort("换线/回城序列总超时")
            return "timeout"
        step = self.steps[self._index]

        if not self._map_seen:
            measured = diff if diff is not None else signature_diff(
                self._baseline, signature)
            if measured is not None and measured >= float(
                    cfg.MAP_CHANGE_MIN_DIFF):
                self._map_seen = True
                # 检测到过图后，再额外等一段稳定时间
                self._deadline = now + float(cfg.MAP_STABLE_SEC)
            elif (now - self._step_started) > float(cfg.MAP_CHANGE_TIMEOUT):
                self.abort(f"步骤「{step.get('name', self._index)}」等过图超时")
                return "timeout"
            else:
                # 过图没确认前，即使最短等待到了也不能往下走
                self.action_text = (f"{self.name}"
                                    f"「{step.get('name', self._index)}」等过图")
                return "running"

        if now < self._deadline:
            self.action_text = (f"{self.name}「{step.get('name', self._index)}」"
                                f"等待 {self._deadline - now:.1f}s"
                                + ("" if self._map_seen else "（等过图）"))
            return "running"

        self._index += 1
        if self._index >= len(self.steps):
            self.active = False
            self.state = "done"
            self.action_text = f"{self.name}完成"
            self.controller.set_direction(None)
            return "done"
        self._enter_step(now, signature)
        if not self.active:
            return "aborted"
        return "running"
