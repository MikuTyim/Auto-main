# -*- coding: utf-8 -*-
"""按键后端自检：Interception 加载/回退、键名别名、扫描码与退出抬键。

对应团队约定里的三类检查（本仓库此前没有这三个脚本，这里合并成一条）：
  · verify_driver_precheck      → 驱动包位数/导出/预检输出
  · verify_key_name_alias       → 键名别名与扫描码
  · verify_key_failure_visible  → 按键失败不静默、退出必抬键

不加载真实驱动、不发送真实按键；Windows 真机部分只做预检输出打印。
跑法：python -m tools.verify_keyboard_backend
"""

from __future__ import annotations

import logging
import os
import struct
import sys
import types

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src import keyboard_backend as kb  # noqa: E402
from src.controller import GameController  # noqa: E402
from src.keyboard_backend import (  # noqa: E402
    BackendUnavailable, InterceptionBackend, KeyBackendError, NullBackend,
    SendInputBackend, create_backend, normalize_key, pick_arch,
    precheck_input, resolve_dll_path, scan_code_for,
)

# 自检故意触发大量“不可用/失败”分支，日志会淹没结果；失败可见性用状态断言
logging.getLogger("auto-maple").setLevel(logging.CRITICAL + 1)

PASS = 0
FAIL = 0

# 官方 1.0.1 DLL 必须导出的函数（我们只用到前 5 个，其余用于确认没拿错包）
REQUIRED_EXPORTS = {
    "interception_create_context",
    "interception_destroy_context",
    "interception_send",
    "interception_get_hardware_id",
    "interception_is_keyboard",
}
ALL_EXPORTS = REQUIRED_EXPORTS | {
    "interception_get_filter", "interception_get_precedence",
    "interception_is_invalid", "interception_is_mouse",
    "interception_receive", "interception_set_filter",
    "interception_set_precedence", "interception_wait",
    "interception_wait_with_timeout",
}


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  [OK]   {name}")
    else:
        FAIL += 1
        print(f"  [FAIL] {name}  {detail}")


# ── 纯 Python 读 PE：不依赖 pefile，Linux 上也能验证 DLL 身份 ──────────
def _pe_info(path):
    data = open(path, "rb").read()
    if data[:2] != b"MZ":
        raise ValueError("不是 PE 文件")
    pe = struct.unpack_from("<I", data, 0x3C)[0]
    if data[pe:pe + 4] != b"PE\0\0":
        raise ValueError("缺少 PE 签名")
    machine = struct.unpack_from("<H", data, pe + 4)[0]
    nsec = struct.unpack_from("<H", data, pe + 6)[0]
    size_opt = struct.unpack_from("<H", data, pe + 20)[0]
    opt = pe + 24
    magic = struct.unpack_from("<H", data, opt)[0]
    is64 = magic == 0x20B
    dirs = opt + (112 if is64 else 96)
    ndirs = struct.unpack_from("<I", data, dirs - 4)[0]
    exp_rva, exp_size = struct.unpack_from("<II", data, dirs)
    cert_rva, cert_size = (0, 0)
    if ndirs > 4:
        cert_rva, cert_size = struct.unpack_from("<II", data, dirs + 8 * 4)

    sections = []
    sec = opt + size_opt
    for i in range(nsec):
        off = sec + 40 * i
        vsize, vaddr, rsize, raddr = struct.unpack_from("<IIII", data, off + 8)
        sections.append((vaddr, max(vsize, rsize), raddr, rsize))

    def rva2off(rva):
        for vaddr, span, raddr, rsize in sections:
            if vaddr <= rva < vaddr + span:
                return raddr + (rva - vaddr)
        raise ValueError(f"RVA {rva:#x} 不在任何节内")

    export_off = rva2off(exp_rva)
    nnames = struct.unpack_from("<I", data, export_off + 24)[0]
    names_rva = struct.unpack_from("<I", data, export_off + 32)[0]
    names_off = rva2off(names_rva)
    names = set()
    for i in range(nnames):
        off = rva2off(struct.unpack_from("<I", data, names_off + 4 * i)[0])
        names.add(data[off:data.index(b"\0", off)].decode("ascii"))
    return {
        "machine": machine,
        "is64": is64,
        "exports": names,
        "signed": cert_size > 0,
    }


# ── 假 DLL：只实现我们绑定的 5 个函数，记录每次送出的键 ────────────────
class FakeDll:
    def __init__(self, create_ok=True, send_ok=True, keyboard=(1,), hardware=True):
        self.strokes = []
        self.destroyed = 0
        self._send_ok = send_ok
        self._keyboard = set(keyboard)
        self._hardware = hardware
        self.interception_create_context = lambda: 0x1000 if create_ok else None

        def destroy(ctx):
            self.destroyed += 1

        def send(ctx, device, stroke_ptr, count):
            if not self._send_ok:
                return 0
            stroke = stroke_ptr._obj
            self.strokes.append((stroke.code, stroke.state, device))
            return count

        def hardware_id(ctx, device, buf, size):
            return 64 if self._hardware else 0

        # 必须是普通函数对象：ctypes 绑定会往上面写 restype/argtypes，
        # 绑定方法（bound method）不允许设置属性
        self.interception_destroy_context = destroy
        self.interception_send = send
        self.interception_get_hardware_id = hardware_id
        self.interception_is_keyboard = lambda dev: 1 if dev in self._keyboard else 0
        self.interception_is_mouse = lambda dev: 0


class FakeInput:
    """模拟 pydirectinput 的 keyDown/keyUp。"""

    def __init__(self, broken=False):
        self.events = []
        self.broken = broken

    def keyDown(self, key):
        if self.broken:
            raise OSError("模拟 SendInput 失败")
        self.events.append(("down", key))

    def keyUp(self, key):
        if self.broken:
            raise OSError("模拟 SendInput 失败")
        self.events.append(("up", key))


def test_key_names():
    print("\n【1】键名别名 / 扫描码（verify_key_name_alias）")
    cases = {
        "left": "left", "ArrowLeft": "left", "leftarrow": "left",
        "right": "right", "RIGHT": "right",
        "space": "space", "SpaceBar": "space", "space_bar": "space",
        "return": "enter", "escape": "esc", "control": "ctrl",
        "pgup": "pageup", "PageDown": "pagedown",
    }
    for raw, want in cases.items():
        check(f"{raw!r} -> {want}", normalize_key(raw) == want, normalize_key(raw))

    check("left 是扩展键 E0", scan_code_for("left") == (0x4B, 0x02),
          str(scan_code_for("left")))
    check("right 是扩展键 E0", scan_code_for("right") == (0x4D, 0x02),
          str(scan_code_for("right")))
    check("space 扫描码 0x39", scan_code_for("space") == (0x39, 0), "")
    check("e 扫描码 0x12", scan_code_for("e") == (0x12, 0), "")
    check("1 扫描码 0x02", scan_code_for("1") == (0x02, 0), "")
    check("2 扫描码 0x03", scan_code_for("2") == (0x03, 0), "")

    try:
        scan_code_for("不存在的键")
        check("未知键必须报错", False, "没有抛异常")
    except KeyBackendError as exc:
        check("未知键必须报错", "不支持" in str(exc), str(exc))


def test_package():
    print("\n【2】驱动包完整性 / 位数 / 导出（verify_driver_precheck）")
    check("x64 选择", pick_arch(True) == "x64", pick_arch(True))
    check("x86 选择", pick_arch(False) == "x86", pick_arch(False))

    x64 = resolve_dll_path(arch="x64")
    x86 = resolve_dll_path(arch="x86")
    check("x64 DLL 存在", os.path.isfile(x64), x64)
    check("x86 DLL 存在", os.path.isfile(x86), x86)
    check("默认路径按当前 Python 位数", resolve_dll_path() == (
        x64 if pick_arch() == "x64" else x86), resolve_dll_path())

    info64 = _pe_info(x64)
    info86 = _pe_info(x86)
    check("x64 DLL 是 AMD64 PE32+", info64["machine"] == 0x8664 and info64["is64"], "")
    check("x86 DLL 是 i386 PE32", info86["machine"] == 0x14C and not info86["is64"], "")
    check("x64 导出完整", ALL_EXPORTS <= info64["exports"],
          str(sorted(REQUIRED_EXPORTS - info64["exports"])))
    check("x86 导出完整", ALL_EXPORTS <= info86["exports"],
          str(sorted(REQUIRED_EXPORTS - info86["exports"])))
    # 记录事实而不是断言失败：官方 1.0.1 包本身没有 Authenticode 签名
    print(f"  [INFO] x64 签名表: {'有' if info64['signed'] else '无（官方包即如此）'}")
    check("安装器随包", os.path.isfile(kb.INSTALLER_PATH), kb.INSTALLER_PATH)

    pre = precheck_input()
    lines = pre.lines()
    check("预检不抛异常且有输出", isinstance(lines, list) and len(lines) >= 3, str(lines))
    check("预检写明管理员要求", any("管理员" in line for line in lines), str(lines))
    check("预检写明 DLL 路径", any(x64.replace("\\", "/") in l.replace("\\", "/")
                                   or "interception.dll" in l for l in lines), str(lines))
    if sys.platform != "win32":
        check("非 Windows 明确说明只能真机验证",
              any("真机" in line or "非 Windows" in line for line in lines), str(lines))


def test_interception_backend():
    print("\n【3】Interception 后端行为（假 DLL）")
    fake = FakeDll()
    backend = InterceptionBackend(dll_path=resolve_dll_path(), dll=fake).load()
    check("load 后可用", backend.available, backend.reason)
    check("选中键盘设备 #1", backend._device == 1, str(backend._device))

    backend.key_down("left")
    check("left 按下: 0x4B + E0", fake.strokes[-1][:2] == (0x4B, 0x02),
          str(fake.strokes[-1]))
    backend.key_up("left")
    check("left 抬起: 0x4B + E0 + UP", fake.strokes[-1][:2] == (0x4B, 0x03),
          str(fake.strokes[-1]))

    fake.strokes.clear()
    backend.press("space")
    check("press = down+up", [s[:2] for s in fake.strokes] == [(0x39, 0), (0x39, 1)],
          str(fake.strokes))

    backend.key_down("right")
    backend.key_down("e")
    fake.strokes.clear()
    backend.release_all()
    lifted = {(s[0], s[1]) for s in fake.strokes}
    check("release_all 抬起全部按下键", lifted == {(0x4D, 0x03), (0x12, 0x01)},
          str(lifted))
    check("release_all 清空按下集合", not backend._pressed, str(backend._pressed))
    backend.close()
    check("close 销毁上下文", fake.destroyed == 1, str(fake.destroyed))

    # 驱动未安装：create_context 返回 NULL
    try:
        InterceptionBackend(dll_path="x", dll=FakeDll(create_ok=False)).load()
        check("驱动缺失要抛 BackendUnavailable", False, "没有抛异常")
    except BackendUnavailable as exc:
        check("驱动缺失要抛 BackendUnavailable", "驱动" in str(exc), str(exc))

    # 枚举不到键盘
    try:
        InterceptionBackend(dll_path="x", dll=FakeDll(keyboard=())).load()
        check("无键盘设备要报错", False, "没有抛异常")
    except BackendUnavailable as exc:
        check("无键盘设备要报错", "键盘" in str(exc), str(exc))

    # 送出失败必须冒泡
    broken = FakeDll(send_ok=False)
    b2 = InterceptionBackend(dll_path="x", dll=broken).load()
    try:
        b2.key_down("e")
        check("interception_send 失败要报错", False, "没有抛异常")
    except KeyBackendError as exc:
        check("interception_send 失败要报错", "返回 0" in str(exc), str(exc))


def test_create_backend():
    print("\n【4】后端加载 / 回退（钉住默认后端）")
    impl = FakeInput()

    def boom():
        raise BackendUnavailable("模拟：驱动未安装")

    backend = create_backend("auto", interception_factory=boom,
                             sendinput_factory=lambda: SendInputBackend(impl, "fake"))
    check("auto: Interception 失败回退 SendInput", backend.name == "sendinput", backend.name)
    check("回退原因可见", "Interception" in backend.reason and "模拟" in backend.reason,
          backend.reason)

    backend.key_down("left")
    backend.key_up("left")
    check("回退后端真的发键", impl.events == [("down", "left"), ("up", "left")],
          str(impl.events))

    called = []

    def should_not_call():
        called.append(1)
        return InterceptionBackend(dll=types.SimpleNamespace()).load()

    backend2 = create_backend("sendinput", interception_factory=should_not_call,
                              sendinput_factory=lambda: SendInputBackend(FakeInput(), "fake"))
    check("sendinput 模式不碰 Interception", not called and backend2.name == "sendinput",
          str(called))

    backend3 = create_backend(
        "interception", interception_factory=boom,
        sendinput_factory=lambda: SendInputBackend(FakeInput(), "fake"))
    check("显式 interception 失败仍回退", backend3.name == "sendinput", backend3.name)

    def boom2():
        raise BackendUnavailable("模拟：pydirectinput 缺失")

    backend4 = create_backend("auto", interception_factory=boom, sendinput_factory=boom2)
    check("全不可用返回 NullBackend", isinstance(backend4, NullBackend), str(type(backend4)))
    check("NullBackend 不可用且原因非空",
          (not backend4.available) and bool(backend4.reason), backend4.reason)
    try:
        backend4.key_down("e")
        check("NullBackend 按键要报错", False, "没有抛异常")
    except BackendUnavailable as exc:
        check("NullBackend 按键要报错", "不可用" in str(exc) or "后端" in str(exc), str(exc))


def test_controller():
    print("\n【5】控制器接口不变 + 退出抬键（verify_key_failure_visible）")
    impl = FakeInput()
    c = GameController()
    c.keyboard = SendInputBackend(impl, "fake")
    c.backend = c.keyboard.name
    c.backend_reason = c.keyboard.reason

    c.set_direction("right")
    check("set_direction 按下右方向", impl.events[-1] == ("down", "right"), str(impl.events))
    c.set_direction(None)
    check("切方向会抬起旧方向", ("up", "right") in impl.events, str(impl.events))

    c.set_direction("left")
    impl.events.clear()
    c.release_all()
    check("release_all 抬起方向键", ("up", "left") in impl.events and c.held_dir is None,
          str(impl.events))
    check("release_all 有状态文案", "按键已释放" in c._last_action, c._last_action)

    class BrokenBackend(kb._KeyBackend):
        name = "broken"

        def key_down(self, key):
            raise KeyBackendError("模拟按键失败")

        def key_up(self, key):
            raise KeyBackendError("模拟抬键失败")

    c2 = GameController()
    c2.keyboard = BrokenBackend()
    c2.backend = "broken"
    c2.set_direction("left")
    check("按键失败写入状态并留日志信息",
          "模拟按键失败" in c2._last_key_error and "失败" in c2._last_action,
          c2._last_key_error)

    class BadRelease(kb._KeyBackend):
        name = "bad-release"

        def __init__(self):
            super().__init__()
            self._pressed.add("left")

        def key_up(self, key):
            raise KeyBackendError("模拟抬键失败")

    c3 = GameController()
    c3.keyboard = BadRelease()
    c3.backend = "bad-release"
    c3.release_all()
    check("释放失败不能被吞", "释放失败" in c3._last_action, c3._last_action)

    # 对外接口仍是 press/release/alias，导航/宏只认这几个名字
    for method in ("_press", "_key_down", "_key_up", "set_direction",
                   "release_all", "update_combat", "attack_monster", "jump",
                   "heal", "mp_recovery", "auto_heal"):
        check(f"控制器保留 {method}", hasattr(GameController, method), "")


def main():
    test_key_names()
    test_package()
    test_interception_backend()
    test_create_backend()
    test_controller()
    print("-" * 60)
    print(f"通过 {PASS}，失败 {FAIL}")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
