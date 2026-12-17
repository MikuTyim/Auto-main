"""统一按键后端：Interception 驱动注入（默认）→ SendInput 回退。

为什么再包一层：
  · pydirectinput / pyautogui 最终走 SendInput，部分 Unity 客户端会把它当成
    合成输入丢弃；Interception 在键盘驱动层注入，游戏看到的是一次真实按键。
  · 但 Interception 需要内核驱动 + 管理员安装 + 重启，缺失时不能静默降级，
    所以把“用哪个后端、为什么回退、驱动怎么装”集中在这里，启动预检和日志
    都从同一份结果取，避免各处各说一套。

对外只暴露 press / key_down / key_up / release_all 四个动作，键名仍是
config.KEY_* 那一套（"left" / "space" / "e" / "1" …），导航、战斗、宏和 UI
不需要知道底层换成了什么。
"""

from __future__ import annotations

import atexit
import ctypes
import logging
import os
import sys
import threading
import time
import weakref
from dataclasses import dataclass

from . import config as cfg

logger = logging.getLogger("auto-maple.input")

# Interception 键状态位（interception.h: enum InterceptionKeyState）
INTERCEPTION_KEY_DOWN = 0x00
INTERCEPTION_KEY_UP = 0x01
INTERCEPTION_KEY_E0 = 0x02

# 一个进程最多 10 个键盘设备（interception.h: INTERCEPTION_MAX_KEYBOARD）
_INTERCEPTION_MAX_KEYBOARD = 10

# 硬件 ID 是 UTF-16 宽字符串，实测可达 300+ 字节；缓冲区不足时
# interception_get_hardware_id 会返回 0，导致误判为“枚举不到设备”
_HARDWARE_ID_BUF_SIZE = 1024

# 这些键名来自配置/宏，允许几种常见写法，统一成 pydirectinput 也认识的名字
_ALIASES = {
    "arrowleft": "left",
    "leftarrow": "left",
    "arrowright": "right",
    "rightarrow": "right",
    "arrowup": "up",
    "uparrow": "up",
    "arrowdown": "down",
    "downarrow": "down",
    "spacebar": "space",
    "return": "enter",
    "escape": "esc",
    "control": "ctrl",
    "pageup": "pageup",
    "pgup": "pageup",
    "pagedown": "pagedown",
    "pgdn": "pagedown",
    "pgdown": "pagedown",
    "del": "delete",
    "ins": "insert",
}

# Set 1 扫描码（Interception 收发的是扫描码，不是 VK）。
# 值 = (code, 额外状态位)；方向键/编辑键必须带 E0，否则游戏收不到扩展键。
_SCAN_CODES = {
    "esc": (0x01, 0),
    "1": (0x02, 0), "2": (0x03, 0), "3": (0x04, 0), "4": (0x05, 0),
    "5": (0x06, 0), "6": (0x07, 0), "7": (0x08, 0), "8": (0x09, 0),
    "9": (0x0A, 0), "0": (0x0B, 0),
    "minus": (0x0C, 0), "equal": (0x0D, 0),
    "backspace": (0x0E, 0), "tab": (0x0F, 0),
    "q": (0x10, 0), "w": (0x11, 0), "e": (0x12, 0), "r": (0x13, 0),
    "t": (0x14, 0), "y": (0x15, 0), "u": (0x16, 0), "i": (0x17, 0),
    "o": (0x18, 0), "p": (0x19, 0),
    "leftbracket": (0x1A, 0), "rightbracket": (0x1B, 0),
    "enter": (0x1C, 0), "ctrl": (0x1D, 0),
    "a": (0x1E, 0), "s": (0x1F, 0), "d": (0x20, 0), "f": (0x21, 0),
    "g": (0x22, 0), "h": (0x23, 0), "j": (0x24, 0), "k": (0x25, 0),
    "l": (0x26, 0),
    "semicolon": (0x27, 0), "quote": (0x28, 0), "backquote": (0x29, 0),
    "shift": (0x2A, 0), "backslash": (0x2B, 0),
    "z": (0x2C, 0), "x": (0x2D, 0), "c": (0x2E, 0), "v": (0x2F, 0),
    "b": (0x30, 0), "n": (0x31, 0), "m": (0x32, 0),
    "comma": (0x33, 0), "period": (0x34, 0), "slash": (0x35, 0),
    "alt": (0x38, 0), "space": (0x39, 0), "capslock": (0x3A, 0),
    "f1": (0x3B, 0), "f2": (0x3C, 0), "f3": (0x3D, 0), "f4": (0x3E, 0),
    "f5": (0x3F, 0), "f6": (0x40, 0), "f7": (0x41, 0), "f8": (0x42, 0),
    "f9": (0x43, 0), "f10": (0x44, 0), "f11": (0x45, 0), "f12": (0x46, 0),
    "home": (0x47, INTERCEPTION_KEY_E0),
    "up": (0x48, INTERCEPTION_KEY_E0),
    "pageup": (0x49, INTERCEPTION_KEY_E0),
    "left": (0x4B, INTERCEPTION_KEY_E0),
    "right": (0x4D, INTERCEPTION_KEY_E0),
    "end": (0x4F, INTERCEPTION_KEY_E0),
    "down": (0x50, INTERCEPTION_KEY_E0),
    "pagedown": (0x51, INTERCEPTION_KEY_E0),
    "insert": (0x52, INTERCEPTION_KEY_E0),
    "delete": (0x53, INTERCEPTION_KEY_E0),
}

_THIS_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(_THIS_DIR)
VENDOR_DIR = os.path.join(PROJECT_ROOT, "vendor", "interception")
INSTALLER_PATH = os.path.join(
    VENDOR_DIR, "command line installer", "install-interception.exe")

# 活着的后端都登记下来：解释器退出（atexit）时兜底抬键，防止方向键卡住
_LIVE_BACKENDS = weakref.WeakSet()


class KeyBackendError(RuntimeError):
    """按键后端执行失败（送出失败/键名非法）。"""


class BackendUnavailable(KeyBackendError):
    """后端不可用（DLL 缺失、驱动未安装、位数不匹配等）。"""


def normalize_key(key):
    """把别名/大小写统一成内部规范名；非法输入直接报错，不静默发错键。"""
    if not isinstance(key, str) or not key.strip():
        raise KeyBackendError(f"非法按键名: {key!r}")
    name = key.strip().lower().replace(" ", "").replace("_", "")
    return _ALIASES.get(name, name)


def scan_code_for(key):
    """返回 (扫描码, 额外状态位)；Interception 只认扫描码。"""
    name = normalize_key(key)
    item = _SCAN_CODES.get(name)
    if item is None:
        raise KeyBackendError(
            f"不支持的按键 {key!r}（规范名 {name!r}）；"
            f"已支持 {len(_SCAN_CODES)} 个常用键，见 keyboard_backend._SCAN_CODES")
    return item


def pick_arch(is_64bit=None):
    """按 Python 位数选 DLL 子目录，避免 32 位 Python 加载 x64 DLL 报 193。"""
    if is_64bit is None:
        is_64bit = sys.maxsize > 2 ** 32
    return "x64" if is_64bit else "x86"


def resolve_dll_path(lib_dir=None, arch=None):
    """把配置里的相对目录（可能写的是反斜杠）解析成 interception.dll 绝对路径。"""
    raw = str(lib_dir if lib_dir is not None else cfg.INTERCEPTION_LIB_DIR)
    # 配置按 Windows 习惯写反斜杠，Linux 自检时也要能拼出路径
    raw = raw.replace("\\", os.sep).replace("/", os.sep)
    if not os.path.isabs(raw):
        raw = os.path.join(PROJECT_ROOT, raw)
    return os.path.join(raw, arch or pick_arch(), "interception.dll")


def _load_interception_dll(path):
    """加载 DLL；失败时给出可执行的排查信息，而不是一句 ImportError。"""
    if sys.platform != "win32":
        raise BackendUnavailable(
            f"Interception 仅支持 Windows（当前 {sys.platform}），只能真机验证")
    if not path or not os.path.isfile(path):
        raise BackendUnavailable(f"找不到 interception.dll: {path}")
    try:
        return ctypes.WinDLL(path)
    except OSError as exc:                                       # noqa: BLE001
        raise BackendUnavailable(
            f"interception.dll 加载失败（{pick_arch()}，路径 {path}）：{exc}；"
            f"检查 Python 位数是否与 DLL 一致、文件是否被杀软隔离") from exc


class _KeyBackend:
    """后端公共部分：记录按下集合，保证 release_all 有的放矢。"""

    name = "none"

    def __init__(self):
        self.reason = ""
        self.last_error = ""
        self._pressed = set()
        self._lock = threading.RLock()
        self._closed = False

    @property
    def available(self):
        return False

    def describe(self):
        return f"{self.name}（{self.reason or '正常'}）"

    def key_down(self, key):
        raise BackendUnavailable(self.reason or "按键后端不可用")

    def key_up(self, key):
        raise BackendUnavailable(self.reason or "按键后端不可用")

    def press(self, key):
        # 与 pydirectinput.press 的默认按住时长保持一致
        self.key_down(key)
        time.sleep(0.02)
        self.key_up(key)

    def release_all(self):
        """把记录在案的按键逐个抬起；失败要抛出来，不能假装成功。"""
        errors = []
        with self._lock:
            keys = list(self._pressed)
        for key in keys:
            # 重试 3 次：方向键卡住会让角色一直跑，退出路径不能只试一次
            for attempt in range(3):
                try:
                    self.key_up(key)
                    break
                except Exception as exc:                         # noqa: BLE001
                    if attempt == 2:
                        errors.append(f"{key}: {exc}")
                    else:
                        time.sleep(0.005)
        if errors:
            raise KeyBackendError("释放按键失败: " + "；".join(errors))

    def close(self):
        self._closed = True


class NullBackend(_KeyBackend):
    """没有任何可用后端：动作直接报错，调用方必须把错误显示出来。"""

    name = "none"

    def __init__(self, reason):
        super().__init__()
        self.reason = f"没有可用的按键后端：{reason or '未知原因'}"


class InterceptionBackend(_KeyBackend):
    """通过 interception.dll 在驱动层注入按键。"""

    name = "interception"

    class KeyStroke(ctypes.Structure):
        # interception.h: InterceptionKeyStroke（2+2+4=8 字节，x86/x64 一致）
        _fields_ = [
            ("code", ctypes.c_ushort),
            ("state", ctypes.c_ushort),
            ("information", ctypes.c_uint),
        ]

    def __init__(self, dll_path=None, dll=None):
        super().__init__()
        self.dll_path = dll_path or ""
        self._dll = dll
        self._context = None
        self._device = None

    @property
    def available(self):
        return self._context is not None and self._device is not None

    def load(self):
        if self.available:
            return self
        if self._dll is None:
            self._dll = _load_interception_dll(self.dll_path)
        self._bind()
        context = self._dll.interception_create_context()
        if not context:
            raise BackendUnavailable(
                "Interception 驱动未安装或未加载（interception_create_context 返回 NULL）；"
                f"请以管理员运行 {INSTALLER_PATH} /install 并重启")
        self._context = context
        try:
            self._device = self._find_keyboard(context)
        except Exception:
            self._destroy()
            raise
        if self._device is None:
            self._destroy()
            raise BackendUnavailable("Interception 已连接，但枚举不到可用键盘设备")
        self.reason = f"{pick_arch()} 驱动已加载，键盘设备 #{self._device}"
        logger.info("⌨️ Interception 就绪：%s，DLL=%s", self.reason, self.dll_path)
        return self

    def _bind(self):
        dll = self._dll
        dll.interception_create_context.restype = ctypes.c_void_p
        dll.interception_create_context.argtypes = []
        dll.interception_destroy_context.restype = None
        dll.interception_destroy_context.argtypes = [ctypes.c_void_p]
        dll.interception_send.restype = ctypes.c_int
        dll.interception_send.argtypes = [
            ctypes.c_void_p, ctypes.c_int,
            ctypes.POINTER(self.KeyStroke), ctypes.c_uint]
        dll.interception_get_hardware_id.restype = ctypes.c_uint
        dll.interception_get_hardware_id.argtypes = [
            ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint]
        dll.interception_is_keyboard.restype = ctypes.c_int
        dll.interception_is_keyboard.argtypes = [ctypes.c_int]

    def _find_keyboard(self, context):
        # 键盘设备号固定是 1..10；用硬件 ID 长度判断设备是否真实存在，
        # 只按 is_keyboard 会把不存在的号也当成可用。
        buf = ctypes.create_string_buffer(_HARDWARE_ID_BUF_SIZE)
        for device in range(1, _INTERCEPTION_MAX_KEYBOARD + 1):
            if not self._dll.interception_is_keyboard(device):
                continue
            size = self._dll.interception_get_hardware_id(
                context, device, buf, len(buf))
            if size:
                return device
        return None

    def _send(self, key, state):
        code, flags = scan_code_for(key)
        if self._context is None:
            raise BackendUnavailable("Interception 上下文已销毁")
        stroke = self.KeyStroke(code, flags | state, 0)
        sent = self._dll.interception_send(
            self._context, self._device, ctypes.byref(stroke), 1)
        if sent != 1:
            raise KeyBackendError(f"interception_send({key}) 返回 {sent}")
        return True

    def key_down(self, key):
        name = normalize_key(key)
        with self._lock:
            self._send(name, INTERCEPTION_KEY_DOWN)
            self._pressed.add(name)

    def key_up(self, key):
        name = normalize_key(key)
        with self._lock:
            # 即使不在按下集合里也要发抬起：宁可多发一次 UP，也不能漏抬
            self._send(name, INTERCEPTION_KEY_UP)
            self._pressed.discard(name)

    def _destroy(self):
        if self._context:
            try:
                self._dll.interception_destroy_context(self._context)
            except Exception as exc:                             # noqa: BLE001
                logger.warning("interception_destroy_context 失败: %s", exc)
            finally:
                self._context = None
                self._device = None

    def close(self):
        try:
            self.release_all()
        except Exception as exc:                                 # noqa: BLE001
            logger.critical("⌨️ Interception 退出抬键失败: %s", exc)
        self._destroy()
        super().close()


class SendInputBackend(_KeyBackend):
    """SendInput 回退：沿用项目原来的 pydirectinput → pyautogui 顺序。"""

    name = "sendinput"

    def __init__(self, impl=None, impl_name=""):
        super().__init__()
        self._impl = impl
        self._impl_name = impl_name

    @property
    def available(self):
        return self._impl is not None

    def load(self):
        if self._impl is not None:
            return self
        for module_name in ("pydirectinput", "pyautogui"):
            try:
                module = __import__(module_name)
            except Exception as exc:                             # noqa: BLE001
                logger.debug("SendInput 回退：%s 不可用（%s）", module_name, exc)
                continue
            self._impl = module
            self._impl_name = module_name
            self.reason = f"{module_name}（SendInput 路径）"
            logger.info("⌨️ SendInput 回退就绪：%s", module_name)
            return self
        raise BackendUnavailable(
            "pydirectinput 与 pyautogui 均不可用；执行 pip install -r requirements.txt")

    def key_down(self, key):
        if self._impl is None:
            raise BackendUnavailable(self.reason or "SendInput 后端不可用")
        name = normalize_key(key)
        try:
            self._impl.keyDown(name)
        except Exception as exc:                                 # noqa: BLE001
            raise KeyBackendError(f"{self._impl_name}.keyDown({name}) 失败: {exc}") from exc
        with self._lock:
            self._pressed.add(name)

    def key_up(self, key):
        if self._impl is None:
            raise BackendUnavailable(self.reason or "SendInput 后端不可用")
        name = normalize_key(key)
        try:
            self._impl.keyUp(name)
        except Exception as exc:                                 # noqa: BLE001
            raise KeyBackendError(f"{self._impl_name}.keyUp({name}) 失败: {exc}") from exc
        with self._lock:
            self._pressed.discard(name)


def _register(backend):
    _LIVE_BACKENDS.add(backend)
    return backend


def _release_all_at_exit():
    # 解释器正常退出时再兜一次底；失败只记日志，不能再抛异常打断退出
    for backend in list(_LIVE_BACKENDS):
        try:
            backend.release_all()
        except Exception as exc:                                 # noqa: BLE001
            logger.critical("⌨️ 退出时释放按键失败（%s）: %s", backend.name, exc)


atexit.register(_release_all_at_exit)


def create_backend(mode=None, lib_dir=None, dll_path=None,
                   interception_factory=None, sendinput_factory=None):
    """按配置选后端；任何不可用都回退并留下原因，绝不静默。

    interception_factory / sendinput_factory 只给自检注入假实现用，
    生产路径保持默认。
    """
    mode = str(mode if mode is not None else cfg.INPUT_BACKEND).strip().lower()
    if mode not in ("auto", "interception", "sendinput"):
        logger.warning("未知 INPUT_BACKEND=%r，按 auto 处理", mode)
        mode = "auto"

    errors = []
    if mode in ("auto", "interception"):
        build = interception_factory or (
            lambda: InterceptionBackend(
                dll_path=dll_path or resolve_dll_path(lib_dir)).load())
        try:
            return _register(build())
        except Exception as exc:                                 # noqa: BLE001
            errors.append(f"Interception: {exc}")
            logger.warning("⌨️ Interception 不可用：%s", exc)
            if mode == "interception":
                # 显式指定仍要能跑：回退但必须让人在日志里看见
                logger.error("⌨️ INPUT_BACKEND=interception 但当前不可用，已回退 SendInput")

    if mode in ("auto", "interception", "sendinput"):
        build = sendinput_factory or (lambda: SendInputBackend().load())
        try:
            backend = _register(build())
            if errors:
                backend.reason = f"{'；'.join(errors)} → 已回退 {backend.reason}"
            return backend
        except Exception as exc:                                 # noqa: BLE001
            errors.append(f"SendInput: {exc}")
            logger.error("⌨️ SendInput 回退也不可用：%s", exc)

    backend = NullBackend("；".join(errors))
    logger.error("⌨️ 没有可用的按键后端，角色不会移动：%s", backend.reason)
    return _register(backend)


@dataclass
class InputPrecheck:
    """启动预检结果：给人看，也给日志/UI 用，不在预检里抛异常。"""

    mode: str
    arch: str
    python_bits: int
    dll_path: str
    dll_exists: bool
    driver_ok: bool
    keyboard_devices: int
    is_admin: bool
    installer_exists: bool
    detail: str

    @property
    def ready(self):
        return self.driver_ok and self.keyboard_devices > 0

    def lines(self):
        """返回逐行中文说明，main/UI 直接打印即可。"""
        if self.mode == "sendinput":
            backend_note = "SendInput（已强制，不尝试 Interception）"
        else:
            backend_note = "Interception 优先，不可用回退 SendInput"
        out = [
            f"按键后端配置: {self.mode}（{backend_note}）",
            f"位数: Python {self.python_bits} 位 → DLL {self.arch}",
            f"DLL: {self.dll_path}（{'存在' if self.dll_exists else '缺失'}）",
        ]
        if self.ready:
            out.append(f"驱动: 已加载，可用键盘设备 {self.keyboard_devices} 个")
        else:
            out.append(f"驱动: 不可用 —— {self.detail}")
            if self.installer_exists:
                out.append(
                    "安装: 以管理员身份执行 "
                    f"\"{INSTALLER_PATH}\" /install，安装完必须重启系统")
            else:
                out.append(
                    "安装: 未随仓库找到 install-interception.exe，"
                    "请从 Interception 1.0.1 发布包获取")
        out.append(
            f"管理员权限: {'是' if self.is_admin else '否'}"
            "（只有安装/卸载驱动需要；日常运行按键不要求管理员）")
        if sys.platform != "win32":
            out.append("提示: 当前不是 Windows，本项只能做离线/语法自检，驱动需真机验证")
        return out


def precheck_input(mode=None, lib_dir=None):
    """检测 DLL/驱动/管理员状态，用于启动日志；任何异常都转成 detail。"""
    mode = str(mode if mode is not None else cfg.INPUT_BACKEND).strip().lower() or "auto"
    arch = pick_arch()
    dll_path = resolve_dll_path(lib_dir, arch)
    dll_exists = os.path.isfile(dll_path)
    try:
        driver_ok, devices, detail = _probe_driver(dll_path)
    except Exception as exc:                                     # noqa: BLE001
        # 预检只负责报告，任何意外都要变成一行说明，不能把启动打崩
        driver_ok, devices, detail = False, 0, f"驱动探测异常: {exc}"
    is_admin = False
    if sys.platform == "win32":
        try:
            is_admin = bool(ctypes.windll.shell32.IsUserAnAdmin())
        except Exception:                                        # noqa: BLE001
            is_admin = False
    return InputPrecheck(
        mode=mode,
        arch=arch,
        python_bits=64 if sys.maxsize > 2 ** 32 else 32,
        dll_path=dll_path,
        dll_exists=dll_exists,
        driver_ok=driver_ok,
        keyboard_devices=devices,
        is_admin=is_admin,
        installer_exists=os.path.isfile(INSTALLER_PATH),
        detail=detail,
    )


def _probe_driver(dll_path):
    """返回 (驱动可用, 键盘设备数, 说明)；不安装、不修改系统。"""
    if sys.platform != "win32":
        return False, 0, "非 Windows 系统，无法探测 Interception 驱动"
    if not os.path.isfile(dll_path):
        return False, 0, f"找不到 {dll_path}"
    try:
        dll = ctypes.WinDLL(dll_path)
    except OSError as exc:                                       # noqa: BLE001
        return False, 0, f"DLL 加载失败（位数不匹配/被杀软拦截）: {exc}"
    try:
        dll.interception_create_context.restype = ctypes.c_void_p
        dll.interception_create_context.argtypes = []
        dll.interception_destroy_context.argtypes = [ctypes.c_void_p]
        dll.interception_destroy_context.restype = None
        dll.interception_get_hardware_id.restype = ctypes.c_uint
        dll.interception_get_hardware_id.argtypes = [
            ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint]
        dll.interception_is_keyboard.restype = ctypes.c_int
        dll.interception_is_keyboard.argtypes = [ctypes.c_int]
    except AttributeError as exc:
        return False, 0, f"DLL 缺少 Interception 1.0.1 导出函数: {exc}"

    context = dll.interception_create_context()
    if not context:
        return False, 0, "驱动未安装或未加载（create_context 返回 NULL），需要安装后重启"
    try:
        buf = ctypes.create_string_buffer(_HARDWARE_ID_BUF_SIZE)
        devices = 0
        for device in range(1, _INTERCEPTION_MAX_KEYBOARD + 1):
            if not dll.interception_is_keyboard(device):
                continue
            if dll.interception_get_hardware_id(context, device, buf, len(buf)):
                devices += 1
        if not devices:
            return False, 0, "驱动已加载但枚举不到键盘设备"
        return True, devices, ""
    finally:
        try:
            dll.interception_destroy_context(context)
        except Exception:                                        # noqa: BLE001
            pass
