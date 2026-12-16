#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""webui 控制后端离线自检（不需要 Windows / 不需要游戏 / 不按键）。

用假的子进程对象验证状态机与 HTTP 层：
  · 未启动时 stop 返回成功，不误杀；重复 start 不会再起第二个进程；
  · 优雅停止：发 CTRL_BREAK_EVENT/SIGTERM、等进程退出、从日志确认抬键；
  · 超时强杀：日志里必须出现「强杀，可能未抬键」，结果 released=False；
  · 日志尾部只读最后 N 行，日志巨大也不会读到内存爆；
  · 非法参数（未知键/类型错/越界/NaN）一律 400，且不会 spawn；
  · HTTP：/api/start、/api/stop、/api/status、静态页、跨站 Origin 拒绝、路径穿越拒绝。

跑法：python -m tools.verify_webui_control
真实 CTRL_BREAK_EVENT 是否触发 SIGBREAK、控制台行为、游戏内是否残留按键，
只能在 Windows 真机确认，本脚本不覆盖。
"""

from __future__ import annotations

import contextlib
import http.client
import io
import json
import os
import shutil
import socket
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools.webui_control_server import (  # noqa: E402
    ActionError, ControlServer, PROBE_NONE, PROBE_OTHER, PROBE_OURS,
    ProcessSupervisor, SERVICE_NAME, _default_spawn,
    build_argv, classify_release, install_console_close_handler,
    normalize_options, probe_existing, read_tail,
)
from tools.webui_control_server import main as control_main  # noqa: E402

PASS = 0
FAIL = 0
TMP_ROOT = Path(tempfile.mkdtemp(prefix="auto-main-webui-"))


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  [OK]   {name}")
    else:
        FAIL += 1
        print(f"  [FAIL] {name}  {detail}")


class FakeProc:
    """够用的子进程替身：poll/kill/returncode，不真的起进程。"""

    def __init__(self, pid=4321):
        self.pid = pid
        self.returncode = None
        self.killed = False

    def poll(self):
        return self.returncode

    def kill(self):
        self.killed = True
        self.returncode = -9


class FakeSpawner:
    """记录 spawn 调用；可在拉起时预写一份运行日志。"""

    def __init__(self, log_text="", fail=None):
        self.calls = []
        self.procs = []
        self.log_text = log_text
        self.fail = fail

    def __call__(self, argv, log_path):
        if self.fail is not None:
            raise self.fail
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text(self.log_text, encoding="utf-8")
        proc = FakeProc(pid=4000 + len(self.procs))
        self.calls.append((list(argv), Path(log_path)))
        self.procs.append(proc)
        return proc


class FakeClock:
    def __init__(self, t=0.0):
        self.t = float(t)

    def __call__(self):
        return self.t

    def sleep(self, seconds):
        self.t += float(seconds)


def make_supervisor(spawner, graceful=None, hard_kill=None, stop_timeout=5.0):
    clock = FakeClock()
    log_dir = Path(tempfile.mkdtemp(prefix="logs-", dir=str(TMP_ROOT)))

    def default_graceful(pid):
        # 默认模拟「进程收到信号后正常退出」
        for proc in spawner.procs:
            if proc.pid == pid and proc.returncode is None:
                proc.returncode = 0
        return None

    def default_kill(proc):
        proc.kill()

    sup = ProcessSupervisor(
        root=TMP_ROOT, log_dir=log_dir, spawn=spawner,
        graceful=graceful or default_graceful,
        hard_kill=hard_kill or default_kill,
        clock=clock, sleep=clock.sleep, stop_timeout=stop_timeout)
    return sup


def expect_action_error(name, fn, code=None):
    try:
        fn()
    except ActionError as exc:
        check(name, code is None or exc.code == code,
              f"code={exc.code} 期望 {code}")
        return exc
    check(name, False, "没有抛 ActionError")
    return None


# ───────────────────────── 1. 参数白名单 ─────────────────────────
def test_options():
    print("\n【1】启动参数白名单")
    ok = normalize_options({})
    check("空参数默认全关",
          ok == {"dry_run": False, "no_window": False, "debug_save": None},
          f"{ok}")
    ok = normalize_options({"dry_run": True, "no_window": True,
                            "debug_save": 5})
    check("合法参数归一化",
          ok["dry_run"] and ok["no_window"] and ok["debug_save"] == 5.0,
          f"{ok}")
    expect_action_error("未知参数被拒",
                        lambda: normalize_options({"command": "calc"}))
    expect_action_error("任意路径参数被拒",
                        lambda: normalize_options({"cwd": "C:/"}))
    expect_action_error("dry_run 非布尔被拒",
                        lambda: normalize_options({"dry_run": "yes"}))
    expect_action_error("debug_save 字符串被拒",
                        lambda: normalize_options({"debug_save": "10"}))
    expect_action_error("debug_save 布尔被拒",
                        lambda: normalize_options({"debug_save": True}))
    expect_action_error("debug_save 负数被拒",
                        lambda: normalize_options({"debug_save": -1}))
    expect_action_error("debug_save 越界被拒",
                        lambda: normalize_options({"debug_save": 3601}))
    expect_action_error("debug_save NaN 被拒",
                        lambda: normalize_options({"debug_save": float("nan")}))
    expect_action_error("请求体不是对象被拒",
                        lambda: normalize_options([1, 2, 3]))

    argv = build_argv(normalize_options(
        {"dry_run": True, "no_window": True, "debug_save": 2.5}))
    check("argv 固定入口 + 白名单开关",
          argv[1:4] == ["-m", "src.main", "--dry-run"]
          and "--no-window" in argv
          and argv[-2:] == ["--debug-save", "2.5"], f"{argv}")
    check("未开开关时只有入口",
          build_argv(normalize_options({}))[1:] == ["-m", "src.main"],
          f'{build_argv(normalize_options({}))}')


# ───────────────────────── 2. 未启动 / 重复启动 ─────────────────────────
def test_idle_and_double_start():
    print("\n【2】未启动 stop 与重复 start")
    spawner = FakeSpawner()
    sup = make_supervisor(spawner)

    result = sup.stop()
    check("未启动 stop 成功", result["ok"] and not result["was_running"],
          f"{result}")
    check("未启动 stop 不 spawn", not spawner.calls)

    result = sup.start({"dry_run": True})
    check("start 返回 pid", result["started"] and result["pid"] == 4000,
          f"{result}")
    check("start 只 spawn 一次", len(spawner.calls) == 1,
          f"{len(spawner.calls)}")

    err = expect_action_error("重复 start 被拒", lambda: sup.start({}),
                              "already_running")
    check("重复 start 不新增进程", len(spawner.calls) == 1,
          f"{len(spawner.calls)}")
    check("重复 start 提示 pid", bool(err and str(err.message)),
          f"{getattr(err, 'message', '')}")

    status = sup.status()
    check("status running/pid", status["running"] and status["pid"] == 4000,
          f"{status}")
    check("status 启动时间与时长",
          bool(status["started_at"]) and status["uptime_sec"] is not None,
          f"{status['started_at']} / {status['uptime_sec']}")
    check("status argv 是 -m src.main",
          status["argv"][1:3] == ["-m", "src.main"], f"{status['argv']}")


# ───────────────────────── 3. 优雅停止 ─────────────────────────
def test_graceful_stop():
    print("\n【3】优雅停止与抬键证据")
    spawner = FakeSpawner(
        log_text="12:00:00 INFO 启动\n"
                 "12:00:05 INFO 收到信号 21，安全抬键后退出\n"
                 "12:00:05 INFO ✅ 已退出；左右/下键已兜底抬起，共处理 30 帧\n")
    calls = []

    def graceful(pid):
        calls.append(pid)
        spawner.procs[0].returncode = 0
        return None

    sup = make_supervisor(spawner, graceful=graceful)
    sup.start({})
    result = sup.stop()

    check("只发一次优雅信号", calls == [4000], f"{calls}")
    check("method 是平台优雅信号",
          result["method"] == sup.graceful_name, f"{result['method']}")
    check("退出码 0", result["exit_code"] == 0, f"{result['exit_code']}")
    check("日志确认抬键成功", result["released"] is True, f"{result}")
    check("无 warning", "warning" not in result, f"{result}")
    check("强杀没有被调用", not spawner.procs[0].killed)

    status = sup.status()
    check("stop 后 status=stopped",
          not status["running"] and status["exit_code"] == 0, f"{status}")
    check("stop 后 last_stop 记录",
          bool(status["last_stop"])
          and status["last_stop"]["released"] is True, f"{status}")

    again = sup.stop()
    check("重复 stop 返回成功且未运行",
          again["ok"] and not again["was_running"], f"{again}")


def test_graceful_release_failure():
    print("\n【4】优雅退出但日志显示抬键失败")
    spawner = FakeSpawner(
        log_text="12:00:05 ERROR ⚠️ 已退出，但抬键失败：请手动确认角色没有继续移动/\n"
                 "没有按着下键（共 30 帧）\n")

    def graceful(pid):
        spawner.procs[0].returncode = 1
        return None

    sup = make_supervisor(spawner, graceful=graceful)
    sup.start({})
    result = sup.stop()
    check("released=False", result["released"] is False, f"{result}")
    check("给出 warning", "warning" in result and "手动确认" in result["warning"],
          f"{result.get('warning')}")


# ───────────────────────── 5. 超时强杀 ─────────────────────────
def test_hard_kill_after_timeout():
    print("\n【5】优雅停止超时后强杀")
    spawner = FakeSpawner(log_text="12:00:00 INFO 启动\n")
    calls = []

    def graceful(pid):
        calls.append(pid)
        return None      # 模拟进程收到信号但没退出

    sup = make_supervisor(spawner, graceful=graceful, stop_timeout=1.0)
    sup.start({})
    result = sup.stop()

    proc = spawner.procs[0]
    check("先发优雅信号", calls == [4000], f"{calls}")
    check("超时后才强杀", proc.killed and proc.returncode == -9,
          f"killed={proc.killed} code={proc.returncode}")
    check("method=hard_kill", result["method"] == "hard_kill",
          f"{result['method']}")
    check("released=False", result["released"] is False, f"{result}")
    check("响应带强杀 warning",
          "强杀" in (result.get("warning") or ""), f"{result}")

    tail = "\n".join(result["log_tail"])
    check("运行日志写明「强杀，可能未抬键」",
          "强杀，可能未抬键" in tail, f"{tail[-200:]}")
    control = (sup.control_log).read_text(encoding="utf-8")
    check("控制日志也记录强杀", "强杀" in control and "可能未抬键" in control,
          control[-200:])


# ───────────────────────── 6. 日志尾部 ─────────────────────────
def test_log_tail():
    print("\n【6】日志尾部读取")
    spawner = FakeSpawner(
        log_text="".join(f"line-{i:03d}\n" for i in range(300)))
    sup = make_supervisor(spawner)
    sup.start({})
    status = sup.status()
    tail = status["log_tail"]
    check("默认只保留 200 行", len(tail) == 200, f"{len(tail)}")
    check("尾部最后一行正确", tail[-1] == "line-299", f"{tail[-1]}")
    check("头部被裁掉", tail[0] == "line-100", f"{tail[0]}")

    big = TMP_ROOT / "big.log"
    big.write_text("x" * 200 + "\n" + "y" * 100 + "\n" + "tail\n",
                   encoding="utf-8")
    lines = read_tail(big, limit=10, max_bytes=64)
    check("超过字节上限仍能读尾行", lines and lines[-1] == "tail", f"{lines}")
    check("不存在的日志返回空", read_tail(TMP_ROOT / "nope.log") == [])

    check("抬键成功标记识别",
          classify_release(["✅ 已退出；左右/下键已兜底抬起"]) is True)
    check("抬键失败标记优先",
          classify_release(["✅ 已退出；左右/下键已兜底抬起",
                            "⚠️ 已退出，但抬键失败"]) is False)
    check("无标记时返回 None", classify_release(["nothing"]) is None)


# ───────────────────────── 7. spawn 失败 ─────────────────────────
def test_spawn_failure():
    print("\n【7】spawn 失败要显式报错")
    spawner = FakeSpawner(fail=OSError("模拟没有权限"))
    sup = make_supervisor(spawner)
    err = expect_action_error("spawn 失败抛 spawn_failed",
                              lambda: sup.start({}), "spawn_failed")
    check("错误信息包含原因", bool(err and "模拟没有权限" in err.message),
          f"{getattr(err, 'message', '')}")
    status = sup.status()
    check("spawn 失败后仍是 stopped", not status["running"], f"{status}")
    control = sup.control_log.read_text(encoding="utf-8")
    check("控制日志记录启动失败", "启动失败" in control, control[-200:])


# ───────────────────────── 8. HTTP 层 ─────────────────────────
def http_request(port, method, path, body=None, headers=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        payload = None
        hdrs = dict(headers or {})
        if body is not None:
            payload = json.dumps(body).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")
        conn.request(method, path, body=payload, headers=hdrs)
        resp = conn.getresponse()
        raw = resp.read()
        return resp.status, raw, dict(resp.getheaders())
    finally:
        conn.close()


def test_http_layer():
    print("\n【8】HTTP 路由 / 跨站拒绝 / 静态文件")
    spawner = FakeSpawner(
        log_text="12:00:05 INFO ✅ 已退出；左右/下键已兜底抬起，共处理 3 帧\n")

    def graceful(pid):
        spawner.procs[0].returncode = 0
        return None

    clock = FakeClock()
    sup = ProcessSupervisor(
        root=TMP_ROOT,
        log_dir=Path(tempfile.mkdtemp(prefix="http-logs-", dir=str(TMP_ROOT))),
        spawn=spawner, graceful=graceful,
        hard_kill=lambda proc: proc.kill(),
        clock=clock, sleep=clock.sleep, stop_timeout=2.0)
    server = ControlServer(("127.0.0.1", 0), sup)
    port = server.server_port
    thread = threading.Thread(target=server.serve_forever,
                              kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        status, raw, _ = http_request(port, "GET", "/api/status")
        data = json.loads(raw.decode("utf-8"))
        check("GET /api/status 200", status == 200 and data["ok"], f"{status} {data}")
        check("初始 stopped", data["running"] is False, f"{data}")
        check("返回优雅信号名",
              data["graceful_signal"] in ("CTRL_BREAK_EVENT", "SIGTERM"),
              f"{data['graceful_signal']}")

        status, raw, _ = http_request(
            port, "POST", "/api/start", {"dry_run": True, "debug_save": 0})
        data = json.loads(raw.decode("utf-8"))
        check("POST /api/start 200", status == 200 and data["started"],
              f"{status} {data}")
        check("--dry-run 与 --debug-save 进入 argv",
              "--dry-run" in data["argv"]
              and data["argv"][-2:] == ["--debug-save", "0"], f"{data['argv']}")

        status, raw, _ = http_request(port, "POST", "/api/start", {})
        data = json.loads(raw.decode("utf-8"))
        check("重复 start 409", status == 409 and data["error"] == "already_running",
              f"{status} {data}")
        check("HTTP 重复 start 没有第二个进程", len(spawner.calls) == 1,
              f"{len(spawner.calls)}")

        status, raw, _ = http_request(
            port, "POST", "/api/start", {"evil": 1})
        data = json.loads(raw.decode("utf-8"))
        check("未知参数 400", status == 400 and data["error"] == "bad_request",
              f"{status} {data}")

        status, raw, _ = http_request(
            port, "POST", "/api/start", {},
            {"Origin": "http://evil.example"})
        data = json.loads(raw.decode("utf-8"))
        check("跨站 Origin 403", status == 403
              and data["error"] == "forbidden_origin", f"{status} {data}")

        status, raw, _ = http_request(port, "POST", "/api/stop")
        data = json.loads(raw.decode("utf-8"))
        check("POST /api/stop 200", status == 200 and data["was_running"],
              f"{status} {data}")
        check("HTTP stop 同样有抬键证据", data["released"] is True, f"{data}")

        status, raw, _ = http_request(port, "GET", "/api/status")
        data = json.loads(raw.decode("utf-8"))
        check("stop 后 HTTP status=stopped",
              status == 200 and not data["running"], f"{data}")

        status, raw, headers = http_request(port, "GET", "/")
        text = raw.decode("utf-8", errors="replace")
        check("GET / 返回配置面板", status == 200 and "AUTO-MAIN" in text
              and headers.get("Content-Type", "").startswith("text/html"),
              f"{status} {headers.get('Content-Type')}")

        status, raw, _ = http_request(port, "GET", "/webui/../src/config.py")
        check("路径穿越被拒", status == 404, f"{status}")

        status, raw, _ = http_request(port, "POST", "/api/exec")
        data = json.loads(raw.decode("utf-8"))
        check("未定义动作 404", status == 404 and data["error"] == "not_found",
              f"{status} {data}")
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


def test_real_sigterm_stop():
    print("\n【9】真实子进程：优雅信号 + 日志确认（仅 POSIX）")
    if os.name == "nt":
        print("  [SKIP] Windows 请用真机确认 CTRL_BREAK_EVENT 是否触发 SIGBREAK")
        return
    script = TMP_ROOT / "fake_bot.py"
    script.write_text(
        "import signal, sys, time\n"
        "def _stop(signum, frame):\n"
        "    print('收到信号 %s，安全抬键后退出' % signum, flush=True)\n"
        "    print('✅ 已退出；左右/下键已兜底抬起，共处理 5 帧', flush=True)\n"
        "    sys.exit(0)\n"
        "signal.signal(signal.SIGTERM, _stop)\n"
        "print('fake bot ready', flush=True)\n"
        "while True:\n"
        "    time.sleep(0.1)\n", encoding="utf-8")

    def spawn(_argv, log_path):
        # 用真实子进程替换 src.main，只验证「信号 → 自行退出 → 日志抬键证据」
        return _default_spawn([sys.executable, str(script)], log_path)

    sup = ProcessSupervisor(
        root=TMP_ROOT,
        log_dir=Path(tempfile.mkdtemp(prefix="real-logs-", dir=str(TMP_ROOT))),
        spawn=spawn, stop_timeout=10.0)
    sup.start({})
    deadline = time.time() + 5.0
    ready = False
    while time.time() < deadline:
        if any("fake bot ready" in line for line in sup.status()["log_tail"]):
            ready = True
            break
        time.sleep(0.05)
    check("真实子进程已就绪", ready, f'{sup.status()["log_tail"]}')

    result = sup.stop()
    check("真实 SIGTERM 停止", result["method"] == "SIGTERM",
          f'{result["method"]}')
    check("子进程自行退出（exit=0）", result["exit_code"] == 0,
          f'{result["exit_code"]}')
    check("真实日志确认抬键", result["released"] is True, f'{result}')
    check("没有走到强杀", "强杀" not in "\n".join(result["log_tail"]),
          f'{result["log_tail"][-3:]}')


class _ForeignHandler(BaseHTTPRequestHandler):
    """假扮「端口被别的程序占用」：200 + 合法 JSON，但没有 service 字段。"""

    def do_GET(self):
        body = b'{"ok": true, "app": "not-ours"}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        pass


def start_foreign_server():
    """起一个不是控制后端的本地 HTTP 服务，返回 (server, port, thread)。"""
    server = ThreadingHTTPServer(("127.0.0.1", 0), _ForeignHandler)
    thread = threading.Thread(target=server.serve_forever,
                              kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    return server, server.server_port, thread


def start_control_server(supervisor):
    """起真正的控制后端，返回 (server, port, thread)。"""
    server = ControlServer(("127.0.0.1", 0), supervisor)
    thread = threading.Thread(target=server.serve_forever,
                              kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    return server, server.server_port, thread


def stop_server(server, thread):
    server.shutdown()
    server.server_close()
    thread.join(timeout=3)


def free_port():
    """拿一个当前没人监听的端口：bind 后立刻释放，探测应为 none。"""
    sock = socket.socket()
    try:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]
    finally:
        sock.close()


def test_service_and_probe():
    print("\n【10】/api/status 的 service 字段与 probe_existing 三档")
    spawner = FakeSpawner()
    sup = make_supervisor(spawner)
    server, port, thread = start_control_server(sup)
    try:
        status, raw, _ = http_request(port, "GET", "/api/status")
        data = json.loads(raw.decode("utf-8"))
        check("/api/status 带 service 字段",
              status == 200 and data.get("service") == SERVICE_NAME, f"{data}")
        check("probe 认得自己的后端（ours）",
              probe_existing("127.0.0.1", port) == PROBE_OURS,
              f"{probe_existing('127.0.0.1', port)}")
    finally:
        stop_server(server, thread)

    dead_port = free_port()
    check("后端关闭后 probe 返回 none（没人监听）",
          probe_existing("127.0.0.1", dead_port) == PROBE_NONE,
          f"{probe_existing('127.0.0.1', dead_port)}")

    foreign, foreign_port, foreign_thread = start_foreign_server()
    try:
        check("别的程序占着端口时 probe 返回 other",
              probe_existing("127.0.0.1", foreign_port) == PROBE_OTHER,
              f"{probe_existing('127.0.0.1', foreign_port)}")
    finally:
        stop_server(foreign, foreign_thread)


class _OpenRecorder:
    """假 opener：记录 URL，并顺手确认这一刻端口真的在监听。"""

    def __init__(self):
        self.urls = []
        self.failed = None

    def __call__(self, url):
        self.urls.append(url)
        try:
            host, port_text = url.split("//", 1)[1].rstrip("/").split(":")
            with socket.create_connection((host, int(port_text)), timeout=2):
                pass
        except Exception as exc:                                  # noqa: BLE001
            self.failed = exc
        return True


def test_open_flag():
    print("\n【11】--open 只在 bind 成功后打开浏览器")
    opener = _OpenRecorder()
    rc = control_main(["--port", "0", "--open"], opener=opener, serve=False)
    check("--open 启动成功返回 0", rc == 0, f"{rc}")
    check("--open 只调用一次 opener", len(opener.urls) == 1, f"{opener.urls}")
    url = opener.urls[0] if opener.urls else ""
    check("打开的是本机回环地址且以 / 结尾",
          url.startswith("http://127.0.0.1:") and url.endswith("/"), f"{url}")
    check("URL 端口是真实 bind 的端口（不是 0）", ":0/" not in url, f"{url}")
    check("调用 opener 时端口已在监听（bind 之后才开页）",
          opener.failed is None, f"{opener.failed}")

    quiet = _OpenRecorder()
    rc = control_main(["--port", "0"], opener=quiet, serve=False)
    check("默认不带 --open 不弹页", rc == 0 and not quiet.urls, f"{rc} {quiet.urls}")

    # 端口被别的程序占用：退出码 2，且不能先弹一个打不开的页
    foreign, foreign_port, foreign_thread = start_foreign_server()
    blocked = _OpenRecorder()
    stderr = io.StringIO()
    try:
        with contextlib.redirect_stderr(stderr):
            rc = control_main(["--port", str(foreign_port), "--open"],
                              opener=blocked, serve=False)
    finally:
        stop_server(foreign, foreign_thread)
    message = stderr.getvalue()
    check("被其他程序占用时退出码 2", rc == 2, f"{rc}")
    check("被其他程序占用时不开浏览器", not blocked.urls, f"{blocked.urls}")
    check("被其他程序占用时提示换端口",
          "其他程序" in message and "--port" in message
          and str(foreign_port + 1) in message,
          message)

    # 端口上是自己的旧实例：不是失败，直接打开那一页并退出 0
    sup = make_supervisor(FakeSpawner())
    server, port, thread = start_control_server(sup)
    existing = _OpenRecorder()
    stderr = io.StringIO()
    try:
        with contextlib.redirect_stderr(stderr):
            rc = control_main(["--port", str(port), "--open"],
                              opener=existing, serve=False)
    finally:
        stop_server(server, thread)
    message = stderr.getvalue()
    check("已有本后端时退出码 0（不算失败）", rc == 0, f"{rc}")
    check("已有本后端时打开的就是它那一页",
          existing.urls == [f"http://127.0.0.1:{port}/"], f"{existing.urls}")
    check("已有本后端时给出可用 URL",
          "已有控制后端在运行" in message and f"127.0.0.1:{port}" in message,
          message)


def test_console_close_path():
    print("\n【12】控制台关闭路径：只发信号、限时、不强杀")
    spawner = FakeSpawner(log_text="12:00:00 INFO 启动\n")
    signals = []

    def graceful(pid):
        signals.append(pid)
        spawner.procs[0].returncode = 0
        return None

    sup = make_supervisor(spawner, graceful=graceful)
    check("未运行时关窗路径立即返回", sup.stop_for_console_close() is None)
    sup.start({})
    code = sup.stop_for_console_close(budget=4.0)
    check("关窗时只发一次优雅信号", signals == [4000], f"{signals}")
    check("关窗时子进程自行退出", code == 0, f"{code}")
    check("关窗路径不强杀", not spawner.procs[0].killed)
    control = sup.control_log.read_text(encoding="utf-8")
    check("控制日志记录关窗停机", "控制台关闭" in control, control[-200:])

    spawner2 = FakeSpawner(log_text="12:00:00 INFO 启动\n")
    sup2 = make_supervisor(spawner2, graceful=lambda pid: None)
    sup2.start({})
    code = sup2.stop_for_console_close(budget=4.0)
    check("关窗超时返回 None（不阻塞关窗）", code is None, f"{code}")
    check("关窗超时也不强杀", not spawner2.procs[0].killed)
    control2 = sup2.control_log.read_text(encoding="utf-8")
    check("关窗超时日志写明可能未抬键", "可能未抬键" in control2, control2[-300:])

    if os.name != "nt":
        check("非 Windows 不注册控制台关闭钩子",
              install_console_close_handler(sup) is None)


def main():
    print("=" * 62)
    print("webui 控制后端离线自检（假子进程，不启动游戏）")
    print("=" * 62)
    try:
        test_options()
        test_idle_and_double_start()
        test_graceful_stop()
        test_graceful_release_failure()
        test_hard_kill_after_timeout()
        test_log_tail()
        test_spawn_failure()
        test_http_layer()
        test_real_sigterm_stop()
        test_service_and_probe()
        test_open_flag()
        test_console_close_path()
    finally:
        shutil.rmtree(TMP_ROOT, ignore_errors=True)
    print("\n" + "=" * 62)
    print(f"通过 {PASS}，失败 {FAIL}")
    print("Windows 真机仍需确认：CTRL_BREAK_EVENT 是否触发 SIGBREAK、"
          "控制台窗口行为、强杀后游戏内按键是否残留。")
    print("=" * 62)
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
