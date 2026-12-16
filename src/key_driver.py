"""
输入后端适配层（第二阶段）。

把“按键”从具体库上解耦：
  · auto：交给 keyboard_backend（Interception 驱动注入优先 → SendInput 回退）；
  · 自定义：register_driver("mine", factory) 后把 config.INPUT_DRIVER 改成 "mine"，
    或直接 GameController(driver=MyDriver())，不需要改仓库其它代码；
  · 驱动只负责 key_down/key_up，“什么时候按、按多久”仍由 GameController 决定。

自定义驱动只需实现两个方法：
    class MyDriver(KeyDriver):
        name = "mine"
        def key_down(self, key): ...
        def key_up(self, key): ...
"""

from __future__ import annotations

from .keyboard_backend import create_backend

try:                                                             # DirectInput 优先
    import pydirectinput as _pydirectinput
except Exception:                                                # noqa: BLE001
    _pydirectinput = None

try:
    import pyautogui as _pyautogui
except Exception:                                                # noqa: BLE001
    _pyautogui = None


class KeyDriver:
    """按键驱动基类；子类只需实现 key_down/key_up。"""

    name = "base"

    def key_down(self, key):
        raise NotImplementedError

    def key_up(self, key):
        raise NotImplementedError


class _ModuleDriver(KeyDriver):
    """把 pydirectinput / pyautogui 这类模块适配成统一接口。"""

    def __init__(self, module, name):
        self._module = module
        self.name = name

    def key_down(self, key):
        self._module.keyDown(key)

    def key_up(self, key):
        self._module.keyUp(key)


class NullDriver(KeyDriver):
    """没有可用输入库时的空实现：不报错也不真发键（离线自检/预览用）。"""

    name = "none"

    def key_down(self, key):
        return None

    def key_up(self, key):
        return None


class _BackendDriver(KeyDriver):
    """把 keyboard_backend 后端适配成 KeyDriver。

    auto/interception/sendinput 都先走键盘后端：Interception 驱动注入优先，
    缺失时由 keyboard_backend 自己回退 SendInput 并留下原因。这样 key_driver
    只是“按键抽象”，不再自己决定用 pydirectinput 还是 Interception。
    """

    def __init__(self, backend):
        self.backend = backend
        self.name = backend.name
        self.reason = getattr(backend, "reason", "")

    def key_down(self, key):
        self.backend.key_down(key)

    def key_up(self, key):
        self.backend.key_up(key)

    def release_all(self):
        self.backend.release_all()


_DRIVER_FACTORIES = {
    "pydirectinput": lambda: (_ModuleDriver(_pydirectinput, "pydirectinput")
                              if _pydirectinput is not None else None),
    "pyautogui": lambda: (_ModuleDriver(_pyautogui, "pyautogui")
                          if _pyautogui is not None else None),
}


def register_driver(name, factory):
    """注册自定义驱动工厂；factory 返回 KeyDriver 实例或 None（表示不可用）。"""
    key = str(name or "").strip().lower()
    if not key or key in ("auto", "none"):
        raise ValueError(f"驱动名不可用: {name!r}")
    _DRIVER_FACTORIES[key] = factory


def create_driver(name="auto", dry_run=False):
    """按名字创建驱动；auto 走 keyboard_backend（Interception 优先）。

    dry_run=True 直接返回 NullDriver（--dry-run 预览用）：只跑截图/推理/决策，
    不向游戏发任何真实按键。
    """
    if dry_run:
        return NullDriver()
    requested = str(name or "auto").strip().lower()
    # 生产路径：交给 keyboard_backend 统一定后端，不允许这里静默只走 pydirectinput
    if requested in ("", "auto", "interception", "sendinput", "keyboard"):
        mode = None if requested in ("", "auto", "keyboard") else requested
        return _BackendDriver(create_backend(mode))
    order = [requested, "pydirectinput", "pyautogui"]
    for candidate in order:
        factory = _DRIVER_FACTORIES.get(candidate)
        if factory is None:
            continue
        try:
            driver = factory()
        except Exception:                                        # noqa: BLE001
            driver = None
        if driver is not None:
            return driver
    return NullDriver()
