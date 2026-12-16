#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""webui 控制后端（只用 Python 标准库）。

页面（webui/console.html / config_panel.html）原来只是离线原型：启停按钮
没有后端可调。这里补一个只监听 127.0.0.1 的本地 HTTP 服务：

    GET  /api/status   运行状态 + 最近 N 行日志
    POST /api/start    拉起 `python -m src.main`（可选 --dry-run / --no-window / --debug-save）
    POST /api/stop     先发 CTRL_BREAK_EVENT 走 main.py 的 SIGBREAK 抬键链路，
                       超时才强杀，并在日志里写明「强杀，可能未抬键」

第二步·控制台数据面（只加接口，不另起端口、不做 WebSocket/SSE）：

    GET  /api/telemetry         原样返回 logs/telemetry.json；缺失/半截时 503 + 空壳
    POST /api/command           原子写 logs/ui_command.json，主循环 ≤5Hz 轮询
    GET  /api/topology?name=    返回 MapTopology.as_dict()（含 executable 标记）
    GET  /api/nav_state         返回当前地图的 nav_state.json sidecar 快照
    GET  /api/maps              返回拓扑目录里可用地图（索引键 + 展示名）

页面每 250ms（4Hz）轮询 /api/telemetry；命令结果由主循环写回 telemetry 的
cmd_ack，页面无需长连接。

为什么不用 Flask/FastAPI：页面只需要三个接口，标准库 http.server 足够，
不新增第三方依赖（requirements.txt 不需要改），也不会把 Web 框架带进 Windows 打包。

安全边界：
  · 只绑定 127.0.0.1，不监听 0.0.0.0，外网/局域网不可达；
  · 请求体是参数白名单（dry_run / no_window / debug_save），不接受命令、路径、
    环境变量或任意 argv，客户端无法让它执行别的程序；
  · POST 校验 Origin：只接受同源（http://127.0.0.1:端口 / http://localhost:端口）。
    浏览器跨站请求会带别的 Origin，直接 403，避免任意网页偷偷拉起脚本；
  · 静态文件只服务 webui/ 目录下的白名单后缀，路径先 resolve 再校验父目录。

停止语义（对齐项目红线：方向键卡住会让角色暴走）：
  · 鼠标点「停止」→ 先 CTRL_BREAK_EVENT，让 main.py 的 _on_exit_signal 执行
    controller.release_all()；
  · 等进程自己退出（默认 15s），再从运行日志里找抬键成功/失败的标记，
    结果写进 /api/stop 响应，页面上直接显示；
  · 只有超时才强杀，并且同时写控制日志与运行日志「强杀，可能未抬键」，
    页面用红色提示，不允许静默。

平台差异：Windows 用 CTRL_BREAK_EVENT（需要 CREATE_NEW_PROCESS_GROUP）；
Linux/macOS 沙箱没有该信号，改用 SIGTERM（main.py 同样注册了 SIGTERM 抬键），
仅用于离线自检，真机行为以 Windows 为准。

用法：
    python tools/webui_control_server.py
    浏览器打开 http://127.0.0.1:24910/
    python tools/webui_control_server.py --open        # bind 成功后自动开浏览器

端口被占用时按 /api/status 的 service 字段分三档提示：已有一个本后端在跑
（直接打开它那一页并退出 0）、端口被别的程序占用（提示 --port 换端口，
退出码 2，不开页）、以及正常启动。

关窗语义：直接关控制台时，本进程会把 CTRL_BREAK_EVENT 转给已拉起的子进程
并最多等 4 秒让它抬键退出；超时就不再阻塞关窗。所以「关窗」不是可靠的停止
手段——真要停脚本请用页面「停止」按钮或游戏内的 F12，并确认日志里有抬键标记。
"""

from __future__ import annotations

import argparse
import errno
import http.client
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
import traceback
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parents[1]
WEBUI_DIR = ROOT / "webui"
DEFAULT_LOG_DIR = ROOT / "logs" / "webui"

# 数据面文件与 src/telemetry.py / src/ui_command.py 共用同一套常量，
# 避免控制后端和主循环各写一个路径（真机上 cwd 不同会直接读不到）。
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src import config as cfg                                    # noqa: E402
from src import telemetry as telemetry_mod                       # noqa: E402
from src import ui_command as ui_command_mod                     # noqa: E402
from src.map_topology import nav_state_path                      # noqa: E402

TELEMETRY_PATH = telemetry_mod.TELEMETRY_PATH
COMMAND_PATH = ui_command_mod.COMMAND_PATH

HOST = "127.0.0.1"
DEFAULT_PORT = 24910

# 端口认领标记：/api/status 带这个字段，探测方才能区分「自己的旧实例」和
# 「别的程序占了同一端口」。改这个字符串等于换了身份，别随手动。
SERVICE_NAME = "auto-main-webui-control"

# 探测已有实例的超时；双击启动时不能在这里卡住，1.5s 足够本地回环应答
PROBE_TIMEOUT = 1.5
# /api/status 的响应只有几 KB；读这么多还没完就不是我们的后端
PROBE_MAX_BYTES = 64 * 1024
PROBE_NONE = "none"
PROBE_OURS = "ours"
PROBE_OTHER = "other"

# Windows 控制台关闭事件（CTRL_CLOSE_EVENT）与预算：系统只给约 5 秒，
# 留 1 秒给日志落盘与进程回收
CTRL_CLOSE_EVENT = 2
CONSOLE_CLOSE_BUDGET = 4.0

# 页面与后端约定的日志尾部行数；多读一些给「抬键是否成功」判定用
TAIL_LINES = 200
TAIL_MAX_BYTES = 64 * 1024

DEFAULT_STOP_TIMEOUT = 15.0     # 优雅停止等待上限（秒）
HARD_KILL_WAIT = 5.0            # 强杀后等回收的上限（秒）
POLL_INTERVAL = 0.2             # 轮询子进程是否退出的间隔

MAX_BODY_BYTES = 4096           # 请求体上限：参数就三个，不需要更大

# 允许的启动参数：新增参数必须同时改这里、build_argv 与页面
ALLOWED_OPTIONS = ("dry_run", "no_window", "debug_save")
DEBUG_SAVE_MAX = 3600.0

# 判定「抬键是否成功」的日志标记，来自 src/main.py 与 src/controller.py
RELEASED_OK_MARKERS = (
    "已退出；左右/下键已兜底抬起",
    "已停止（按键已释放）",
)
RELEASED_BAD_MARKERS = (
    "已退出，但抬键失败",
    "抬键失败",
    "释放按键失败",
    "强杀，可能未抬键",
)

STATIC_SUFFIXES = (".html", ".json", ".css", ".js", ".svg", ".png", ".ico")
CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
}


class ActionError(Exception):
    """带 HTTP 状态与机器可读 code 的动作错误，交给 Handler 直接回 JSON。"""

    def __init__(self, message, code="bad_request", http_status=400):
        super().__init__(message)
        self.message = message
        self.code = code
        self.http_status = http_status


def _format_number(value):
    """把 3.0 这类整数形式的浮点写成 3，避免命令行参数出现无意义的 .0。"""
    if float(value).is_integer():
        return str(int(value))
    return f"{float(value):g}"


def normalize_options(payload):
    """校验并归一化启动参数；只接受固定键，非法输入一律 400。

    返回 {"dry_run": bool, "no_window": bool, "debug_save": float|None}。
    """
    if payload is None:
        payload = {}
    if not isinstance(payload, dict):
        raise ActionError("请求体必须是 JSON 对象")

    unknown = sorted(set(payload) - set(ALLOWED_OPTIONS))
    if unknown:
        raise ActionError(
            "不支持的启动参数：%s（只接受 %s）" %
            (", ".join(unknown), " / ".join(ALLOWED_OPTIONS)))

    options = {"dry_run": False, "no_window": False, "debug_save": None}
    for name in ("dry_run", "no_window"):
        value = payload.get(name, False)
        if not isinstance(value, bool):
            raise ActionError(f"{name} 必须是布尔值")
        options[name] = value

    if "debug_save" in payload and payload["debug_save"] is not None:
        value = payload["debug_save"]
        # bool 是 int 的子类，必须显式挡掉，避免 true 被当成 1 秒
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ActionError("debug_save 必须是数字（秒）")
        value = float(value)
        if value != value or value in (float("inf"), float("-inf")):
            raise ActionError("debug_save 必须是有限数字")
        if value < 0 or value > DEBUG_SAVE_MAX:
            raise ActionError(f"debug_save 必须在 0~{DEBUG_SAVE_MAX:g} 秒之间")
        options["debug_save"] = value
    return options


def build_argv(options):
    """拼出固定模块入口；命令行只由白名单参数组成。"""
    argv = [sys.executable, "-m", "src.main"]
    if options.get("dry_run"):
        argv.append("--dry-run")
    if options.get("no_window"):
        argv.append("--no-window")
    if options.get("debug_save") is not None:
        argv.extend(["--debug-save", _format_number(options["debug_save"])])
    return argv


def classify_release(lines):
    """从日志尾部判定抬键结果：True=有成功证据，False=有失败证据，None=看不出来。"""
    text = "\n".join(lines or [])
    for marker in RELEASED_BAD_MARKERS:
        if marker in text:
            return False
    for marker in RELEASED_OK_MARKERS:
        if marker in text:
            return True
    return None


def read_tail(path, limit=TAIL_LINES, max_bytes=TAIL_MAX_BYTES):
    """读文件尾部若干行；只读最后 max_bytes，日志再长也不会把内存吃满。"""
    if path is None:
        return []
    path = Path(path)
    if not path.is_file():
        return []
    try:
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - max_bytes))
            data = fh.read()
    except OSError:
        return []
    text = data.decode("utf-8", errors="replace")
    lines = text.splitlines()
    if size > max_bytes and lines:
        lines = lines[1:]      # 首行大概率被截断，丢掉避免误导
    return lines[-limit:]


# ── 第二步·数据面：拓扑 / sidecar / 页面坐标换算 ─────────────────────
def default_topology_dir():
    """拓扑目录固定取 cfg.MAP_TOPOLOGY_DIR；相对路径按仓库根目录解析。"""
    path = Path(str(getattr(cfg, "MAP_TOPOLOGY_DIR", "") or ""))
    return path if path.is_absolute() else (ROOT / path)


def _topology_manager(directory=None):
    """按请求构造只读索引；目录很小，不缓存免得新增地图后必须重启后端。"""
    from src.topology_manager import TopologyManager
    return TopologyManager(directory=str(directory or default_topology_dir()))


def topology_space(topology):
    """画布坐标空间。

    拓扑的 x 是窗口像素（0~1366），y_band 才是层键；页面统一用窗口像素做
    x 轴（见 方案 §6.6：禁止把 ROI 像素直接当画布 x），y 轴按平台 y_band
    排序后等距铺开。小地图来源的角色点 x 需要按 ROI 宽度比例缩放到窗口宽度，
    所以这里同时返回 roi_width / roi_height 与 bands 列表。
    """
    ref_w, ref_h = (1366.0, 768.0)
    try:
        raw = cfg.MAP_TOPOLOGY_REF_SIZE
        ref_w, ref_h = float(raw[0]), float(raw[1])
    except Exception:                                            # noqa: BLE001
        pass
    ref_w = ref_w if ref_w > 0 else 1366.0
    ref_h = ref_h if ref_h > 0 else 768.0

    bands = []
    for node in getattr(topology, "platforms", ()) or ():
        try:
            bands.append(int(node.y_band))
        except Exception:                                        # noqa: BLE001
            continue
    bands = sorted(set(bands))
    mode = str(getattr(cfg, "PLATFORM_LAYER_SOURCE", "auto") or "auto").lower()
    offset = int(getattr(cfg, "MINIMAP_LAYER_KEY_OFFSET", 1000))
    if mode not in ("screen", "minimap"):
        mode = "minimap" if any(b >= offset for b in bands) else "screen"

    try:
        roi = tuple(float(v) for v in (cfg.MINIMAP_ROI or ()))
        roi_w = max(1.0, roi[2] * ref_w) if len(roi) >= 4 else ref_w
        roi_h = max(1.0, roi[3] * ref_h) if len(roi) >= 4 else ref_h
    except Exception:                                            # noqa: BLE001
        roi_w, roi_h = ref_w, ref_h

    return {
        "mode": mode,
        # x 轴始终是窗口像素；小地图角色点由页面按 roi_width 比例换算。
        "width": ref_w,
        "height": ref_h,
        "roi_width": roi_w,
        "roi_height": roi_h,
        "bands": bands,
        "band_px": max(0.01, float(getattr(
            cfg, "MINIMAP_LAYER_BAND_PX", 3.0) if mode == "minimap"
            else getattr(cfg, "PLATFORM_BAND_PX", 90.0))),
        "y_offset": offset if mode == "minimap" else 0,
    }


def _rel(path):
    """仓库内路径转相对路径；失败就原样返回。"""
    if path is None:
        return None
    try:
        return str(Path(path).resolve().relative_to(ROOT))
    except (OSError, ValueError):
        return str(path)


def usable_maps(directory=None):
    """拓扑目录里真正能用于挂机的地图：索引键 + JSON 里的展示名。

    「可用」与 TopologyManager.load() 同一口径：没有 platforms（别的项目的
    JSON）、sample=true（坐标是编的示例）都不算；但这里只读文件、不改动
    管理器的 current/errors，免得刷新一下下拉框就把正在跑的地图状态搅乱。
    展示名取 map_name，缺失时退回索引键，页面显示的是玩家认得的名字。
    """
    manager = _topology_manager(directory)
    maps, errors = [], []
    for name in manager.names:
        path = manager.index.get(name) or ""
        try:
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            errors.append(f"{name}: 读取失败（{exc}）")
            continue
        if not isinstance(data, dict) or not data.get("platforms"):
            errors.append(f"{name}: 没有 platforms 字段")
            continue
        if data.get("sample"):
            errors.append(f"{name}: 示例拓扑（sample=true），不可挂机")
            continue
        label = str(data.get("map_name") or "").strip() or name
        maps.append({"name": name, "label": label, "path": _rel(path)})
    return {"ok": True, "dir": _rel(manager.directory),
            "count": len(maps), "maps": maps, "errors": errors}


def telemetry_map_name(path=TELEMETRY_PATH):
    """从最近一帧遥测里取地图名；文件缺失/半截时返回空串。"""
    _raw, data, _error = telemetry_mod.read_telemetry(path)
    if not isinstance(data, dict):
        return ""
    return str((data.get("map") or {}).get("name") or "")


def nav_state_snapshot(directory=None, name=None, telemetry_path=TELEMETRY_PATH):
    """读当前地图的 nav_state.json：只读、容错，缺失也返回 ok 的空快照。"""
    manager = _topology_manager(directory)
    key = str(name or telemetry_map_name(telemetry_path) or "").strip()
    if not key:
        key = (manager.names or [""])[0]
    if not key:
        return {"ok": True, "map": "", "path": None, "disabled": [],
                "errors": ["拓扑目录为空"]}
    topo_file = manager.index.get(key)
    if topo_file is None:
        raise ActionError(f"拓扑目录里没有 {key!r}", "not_found", 404)
    path = nav_state_path(topo_file, getattr(cfg, "NAV_STATE_FILENAME", None))
    disabled, errors = [], []
    try:
        with open(path, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
    except FileNotFoundError:
        raw = {}
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raw = {}
        errors.append(f"读取 sidecar 失败：{exc}")
    if not isinstance(raw, dict):
        errors.append("sidecar 不是 JSON 对象，已忽略")
        raw = {}
    maps = raw.get("maps")
    block = maps.get(key) if isinstance(maps, dict) else raw
    entries = (block or {}).get("disabled_edges") if isinstance(
        block, dict) else None
    for item in entries or ():
        try:
            if isinstance(item, dict):
                disabled.append({"action": str(item["action"]).lower(),
                                 "from": int(item["from"]),
                                 "to": int(item["to"])})
            else:
                disabled.append({"action": str(item[0]).lower(),
                                 "from": int(item[1]), "to": int(item[2])})
        except Exception:                                        # noqa: BLE001
            errors.append(f"禁用边条目格式不对：{item!r}")
    return {"ok": True, "map": key, "path": _rel(path),
            "disabled": disabled, "errors": errors,
            "raw": raw if isinstance(raw, dict) else {}}


def _default_spawn(argv, log_path):
    """默认拉进程：独立进程组 + 输出重定向到日志文件。

    CREATE_NEW_PROCESS_GROUP 是 CTRL_BREAK_EVENT 的前提：只有属于独立进程组，
    os.kill(pid, CTRL_BREAK_EVENT) 才会把 SIGBREAK 送到这个子进程，而不是
    把控制后端自己也一起打断。Linux 沙箱没有该标志，直接忽略。
    """
    log_path.parent.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    env["PYTHONUNBUFFERED"] = "1"        # 日志即时落盘，页面轮询才看得到
    env["PYTHONIOENCODING"] = "utf-8"    # 中文日志在 Windows 控制台/文件里不乱码
    kwargs = {
        "cwd": str(ROOT),
        "stdin": subprocess.DEVNULL,
        "stdout": None,
        "stderr": subprocess.STDOUT,
        "env": env,
        "close_fds": True,
    }
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    with open(log_path, "ab") as log:
        kwargs["stdout"] = log
        return subprocess.Popen(argv, **kwargs)


def _default_graceful(pid):
    """优先走 main.py 注册过的抬键信号；返回实际使用的信号名。"""
    if os.name == "nt":
        os.kill(pid, signal.CTRL_BREAK_EVENT)
        return "CTRL_BREAK_EVENT"
    os.kill(pid, signal.SIGTERM)
    return "SIGTERM"


def _default_hard_kill(proc):
    proc.kill()


def _port_in_use(exc):
    """Windows 的 WSAEADDRINUSE 在 errno 上可能是 10048，两个字段都看。"""
    return (getattr(exc, "errno", None) in (errno.EADDRINUSE, 10048)
            or getattr(exc, "winerror", None) == 10048)


def probe_existing(host, port, timeout=PROBE_TIMEOUT):
    """探测端口上是谁：none=没人监听 / ours=本控制后端 / other=别的程序。

    只判断「连得上」是不够的：24910 这类端口可能被别的本地服务先占了，
    连得上不等于就是我们的后端。所以用 /api/status 里的 service 字段认领，
    三种结论分别决定「直接开页」「提示换端口」「正常启动」。
    整个探测（连 + 读）共用 timeout 预算，超时即判 other，绝不挂在对方页面上。
    """
    conn = http.client.HTTPConnection(host, int(port), timeout=timeout)
    deadline = time.monotonic() + timeout
    try:
        conn.request("GET", "/api/status")
        resp = conn.getresponse()
        if resp.status != 200:
            return PROBE_OTHER
        # 端口上可能是任意程序，甚至故意一字一字挤数据：socket 超时只管单次
        # 收发，慢慢滴能让 read() 拖很久。这里按总预算读，读完还没结束就判 other，
        # 保证双击启动不会挂在别人的页面上。
        chunks = []
        total = 0
        while total < PROBE_MAX_BYTES:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return PROBE_OTHER
            if conn.sock is not None:
                conn.sock.settimeout(remaining)
            chunk = resp.read1(min(8192, PROBE_MAX_BYTES - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        raw = b"".join(chunks)
        try:
            data = json.loads(raw.decode("utf-8", errors="replace"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return PROBE_OTHER
        if isinstance(data, dict) and data.get("service") == SERVICE_NAME:
            return PROBE_OURS
        return PROBE_OTHER
    except ConnectionRefusedError:
        return PROBE_NONE
    except socket.gaierror:
        # 地址解析失败说明本机回环都不通，按「没人监听」处理，
        # 后面 bind 会给出真正的错误
        return PROBE_NONE
    except OSError:
        # 连得上但读不到 /api/status（超时、对端不是 HTTP）→ 端口上有别的东西。
        # 这里不能返回 none：否则会继续 bind，再报一个误导性的「占用」信息。
        return PROBE_OTHER
    finally:
        conn.close()


class ProcessSupervisor:
    """管理唯一一个 `python -m src.main` 子进程，可注入假实现做离线自检。"""

    def __init__(self, root=ROOT, log_dir=DEFAULT_LOG_DIR, spawn=None,
                 graceful=None, hard_kill=None, clock=time.monotonic,
                 sleep=time.sleep, stop_timeout=DEFAULT_STOP_TIMEOUT,
                 hard_kill_wait=HARD_KILL_WAIT):
        self.root = Path(root)
        self.log_dir = Path(log_dir)
        self._spawn = spawn or _default_spawn
        self._graceful = graceful or _default_graceful
        self._hard_kill = hard_kill or _default_hard_kill
        self._clock = clock
        self._sleep = sleep
        self._stop_timeout = float(stop_timeout)
        self._hard_kill_wait = float(hard_kill_wait)

        self._lock = threading.RLock()
        self._stop_lock = threading.Lock()
        self._log_lock = threading.Lock()
        self._proc = None
        self._pid = None
        self._argv = []
        self._run_log = None
        self._started_wall = None
        self._started_mono = None
        self._exit_code = None
        self._release_state = None
        self._last_stop = None
        self._stop_in_progress = False
        # 控制台关闭回调对象：必须由本对象持引用，否则注册完就被 GC
        self._console_handler = None
        self.control_log = self.log_dir / "control.log"

    # ── 对外状态 ────────────────────────────────────────────────────
    @property
    def graceful_name(self):
        """优雅停止实际用的信号名，写进日志方便真机核对。"""
        return "CTRL_BREAK_EVENT" if os.name == "nt" else "SIGTERM"

    def status(self):
        with self._lock:
            self._reap_locked()
            running = self._is_running_locked()
            now_mono = self._clock()
            uptime = (round(now_mono - self._started_mono, 1)
                      if running and self._started_mono is not None else None)
            return {
                "ok": True,
                "service": SERVICE_NAME,
                "running": running,
                "pid": self._pid if running else None,
                "started_at": self._started_wall,
                "uptime_sec": uptime,
                "exit_code": self._exit_code,
                "released": self._release_state,
                "stop_in_progress": self._stop_in_progress,
                "argv": list(self._argv) if self._argv else [],
                "log_path": self._rel(self._run_log),
                "control_log_path": self._rel(self.control_log),
                "log_tail": read_tail(self._run_log),
                "last_stop": self._last_stop,
                "graceful_signal": self.graceful_name,
                "platform": os.name,
            }

    # ── 启动 ────────────────────────────────────────────────────────
    def start(self, payload=None):
        options = normalize_options(payload)
        with self._lock:
            self._reap_locked()
            if self._is_running_locked():
                raise ActionError(
                    f"脚本已在运行（pid={self._pid}），不会重复启动",
                    "already_running", 409)
            if self._stop_in_progress:
                raise ActionError("停止流程还没结束，请稍后再启动", "busy", 409)

            argv = build_argv(options)
            log_path = self._new_log_path()
            try:
                proc = self._spawn(argv, log_path)
            except OSError as exc:
                self._note(f"启动失败：{exc}")
                raise ActionError(f"启动失败：{exc}", "spawn_failed", 500)

            self._proc = proc
            self._pid = int(getattr(proc, "pid", 0) or 0)
            self._argv = argv
            self._run_log = log_path
            self._started_wall = time.strftime("%Y-%m-%d %H:%M:%S")
            self._started_mono = self._clock()
            self._exit_code = None
            self._release_state = None
            self._last_stop = None
            self._note(f"启动 pid={self._pid} argv={' '.join(argv)}")
            return {
                "ok": True,
                "started": True,
                "pid": self._pid,
                "argv": argv,
                "started_at": self._started_wall,
                "log_path": self._rel(log_path),
                "message": f"已启动（pid={self._pid}）",
            }

    # ── 停止 ────────────────────────────────────────────────────────
    def stop(self):
        if not self._stop_lock.acquire(blocking=False):
            raise ActionError("停止流程正在进行，请稍候", "busy", 409)
        try:
            with self._lock:
                self._reap_locked()
                if not self._is_running_locked():
                    result = {
                        "ok": True,
                        "was_running": False,
                        "method": None,
                        "exit_code": self._exit_code,
                        "released": self._release_state,
                        "message": "脚本未在运行，无需停止",
                        "log_tail": read_tail(self._run_log),
                    }
                    self._note("停止请求：脚本未在运行")
                    return result
                proc = self._proc
                pid = self._pid
                self._stop_in_progress = True

            method = None
            sent = False
            try:
                method = self._graceful(pid) or self.graceful_name
                sent = True
            except ProcessLookupError:
                # 进程刚好自己退了，按已结束处理，直接进入回收
                sent = True
                method = "already_exited"
            except OSError as exc:
                self._note(f"发送优雅停止信号失败（pid={pid}）：{exc}")
                method = None

            code = None
            if sent:
                code = self._wait_exit(proc, self._stop_timeout)

            if code is None:
                reason = ("优雅停止信号发送失败" if not sent
                          else f"优雅停止超时（{self._stop_timeout:g}s）")
                self._note(f"{reason}，强杀 pid={pid}：可能未抬键")
                self._append_run_log(
                    f"!!! 强杀，可能未抬键：{reason}，pid={pid}。"
                    "请立即确认角色没有继续移动/按着下键。")
                try:
                    self._hard_kill(proc)
                except OSError as exc:
                    self._note(f"强杀失败：{exc}")
                code = self._wait_exit(proc, self._hard_kill_wait)
                method = "hard_kill"

            with self._lock:
                if code is None:
                    # 极端情况：强杀后仍拿不到退出码，如实报告，不假装成功
                    tail = read_tail(self._run_log)
                    released = False
                    message = "已发出强杀，但进程仍未退出；请手动检查任务管理器与游戏内按键"
                    self._note(message)
                else:
                    self._finish_run_locked(code)
                    # 状态轮询可能已经先回收并算过一次抬键结果；以停止完成时的
                    # 日志尾部为准重新判定，避免最后一行还没落盘导致误报「未确认」
                    self._release_state = classify_release(read_tail(self._run_log))
                    tail = read_tail(self._run_log)
                    released = self._release_state
                    message = self._stop_message(method, released, code)
                    self._note(
                        f"停止完成 pid={pid} method={method} code={code} "
                        f"抬键={'成功' if released is True else ('失败' if released is False else '未确认')}")
                result = {
                    "ok": True,
                    "was_running": True,
                    "method": method,
                    "exit_code": code,
                    "released": released,
                    "message": message,
                    "log_tail": tail,
                    "log_path": self._rel(self._run_log),
                }
                if method == "hard_kill" or released is not True:
                    result["warning"] = message
                self._last_stop = {
                    "method": method,
                    "exit_code": code,
                    "released": released,
                    "at": time.strftime("%Y-%m-%d %H:%M:%S"),
                    "message": message,
                }
                self._stop_in_progress = False
                return result
        finally:
            with self._lock:
                self._stop_in_progress = False
            self._stop_lock.release()

    def stop_for_console_close(self, budget=CONSOLE_CLOSE_BUDGET):
        """控制台被关掉时的最快停机：只发一次优雅信号 + 限时等待。

        与 stop() 的区别：不抢 _stop_lock、不强杀、不等 15s。关控制台时系统
        只给约 5 秒，超时会 TerminateProcess 整棵进程树；把 4 秒留给子进程
        抬键，超时也必须立刻返回——阻塞关窗只会让抬键更没机会。
        返回退出码；没在运行/发不出信号/超时都返回 None（调用方不阻塞）。
        """
        with self._lock:
            self._reap_locked()
            if not self._is_running_locked():
                return None
            if self._stop_in_progress:
                # 页面「停止」已经在发信号了：关窗链路不能再发第二次，
                # 否则「一次 CTRL_BREAK」的红线会被并发打破
                self._note(f"控制台关闭：停止流程已在进行（pid={self._pid}），不重复发信号")
                return None
            proc = self._proc
            pid = self._pid
        try:
            method = self._graceful(pid) or self.graceful_name
        except ProcessLookupError:
            self._note(f"控制台关闭：pid={pid} 已经自行退出")
            return None
        except Exception as exc:                                  # noqa: BLE001
            self._note(f"控制台关闭：发送停止信号失败（pid={pid}）：{exc}")
            return None

        self._note(f"控制台关闭：已向 pid={pid} 发送 {method}，等待抬键退出")
        code = self._wait_exit(proc, budget)
        if code is None:
            message = (f"控制台关闭：{budget:g}s 内子进程未退出，不阻塞关窗；"
                       "可能未抬键，请下次启动前确认角色没有继续移动")
            self._note(message)
            self._append_run_log(f"!!! {message}")
            return None
        with self._lock:
            self._finish_run_locked(code)
        self._note(f"控制台关闭：pid={pid} 已退出 code={code} "
                   f"抬键标记={self._release_state}")
        return code

    # ── 内部工具 ────────────────────────────────────────────────────
    def _stop_message(self, method, released, code):
        if method == "hard_kill":
            return ("优雅停止超时，已强杀（exit=%s）：可能未抬键，"
                    "请立刻确认角色没有继续移动/按着下键" % code)
        if released is True:
            return f"已优雅停止（{method}，exit={code}），日志确认按键已抬起"
        if released is False:
            return (f"进程已退出（{method}，exit={code}），但日志显示抬键失败："
                    "请手动确认角色没有继续移动/按着下键")
        return (f"进程已退出（{method}，exit={code}），日志里没有抬键成功标记："
                "请人工确认角色没有继续移动/按着下键")

    def _new_log_path(self):
        self.log_dir.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%d_%H%M%S")
        path = self.log_dir / f"run_{stamp}.log"
        seq = 1
        while path.exists():
            seq += 1
            path = self.log_dir / f"run_{stamp}_{seq}.log"
        return path

    def _append_run_log(self, text):
        path = self._run_log
        if path is None:
            return
        try:
            with self._log_lock:
                with open(path, "a", encoding="utf-8") as fh:
                    fh.write(f"\n[{time.strftime('%Y-%m-%d %H:%M:%S')}] "
                             f"[webui-control] {text}\n")
        except OSError:
            pass

    def _note(self, text):
        """控制后端自己的流水账；启动失败、强杀等都必须留下痕迹。"""
        try:
            self.log_dir.mkdir(parents=True, exist_ok=True)
            with self._log_lock:
                with open(self.control_log, "a", encoding="utf-8") as fh:
                    fh.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {text}\n")
        except OSError:
            pass

    def _rel(self, path):
        if path is None:
            return None
        path = Path(path)
        try:
            return str(path.relative_to(self.root))
        except ValueError:
            return str(path)

    def _is_running_locked(self):
        return self._proc is not None and self._exit_code is None

    def _reap_locked(self):
        """子进程自己退出（崩溃/正常结束/F12）时也要把状态与抬键结果记下来。"""
        if self._proc is None or self._exit_code is not None:
            return
        code = self._proc.poll()
        if code is None:
            return
        self._finish_run_locked(code)
        self._note(
            f"脚本自行退出 pid={self._pid} code={code} 抬键标记={self._release_state}")

    def _finish_run_locked(self, code):
        if self._exit_code is not None:
            return
        self._exit_code = int(code) if code is not None else None
        self._release_state = classify_release(read_tail(self._run_log))

    def _wait_exit(self, proc, timeout):
        """轮询等待退出；假时钟注入时不需要真的睡满 timeout。"""
        deadline = self._clock() + max(0.0, float(timeout))
        while True:
            code = proc.poll()
            if code is not None:
                return int(code)
            if self._clock() >= deadline:
                return None
            self._sleep(POLL_INTERVAL)


class ControlServer(ThreadingHTTPServer):
    daemon_threads = True
    # Windows：不开 SO_REUSEADDR，第二个实例会明确 bind 失败，不会悄悄抢端口；
    # POSIX：必须开，否则重启时旧连接处于 TIME_WAIT 会误报「端口占用」。
    allow_reuse_address = os.name != "nt"

    def __init__(self, address, supervisor, telemetry_path=None,
                 command_path=None, topology_dir=None):
        self.supervisor = supervisor
        # 自检可注入临时路径/目录；生产默认与主循环共用同一套常量。
        self.telemetry_path = Path(telemetry_path or TELEMETRY_PATH)
        self.command_path = Path(command_path or COMMAND_PATH)
        self.topology_dir = (Path(topology_dir) if topology_dir is not None
                             else None)
        super().__init__(address, ControlHandler)


class ControlHandler(BaseHTTPRequestHandler):
    server_version = "AutoMainControl/1.0"
    sys_version = ""
    protocol_version = "HTTP/1.1"

    # ── 路由 ────────────────────────────────────────────────────────
    def do_GET(self):
        path = urlparse(self.path).path
        try:
            if path == "/api/status":
                self._send_json(200, self.server.supervisor.status())
                return
            if path == "/api/telemetry":
                self._serve_telemetry()
                return
            if path == "/api/topology":
                self._serve_topology()
                return
            if path == "/api/maps":
                # 手动切图下拉：只回可用地图，展示名用 JSON 里的 map_name。
                self._send_json(200, usable_maps(self.server.topology_dir))
                return
            if path == "/api/nav_state":
                name = (parse_qs(urlparse(self.path).query).get("name")
                        or [""])[0]
                self._send_json(200, nav_state_snapshot(
                    self.server.topology_dir, name=name,
                    telemetry_path=self.server.telemetry_path))
                return
            if path == "/favicon.ico":
                self._send_bytes(204, b"", "image/x-icon")
                return
            if path in ("/", "/console", "/console/"):
                # 第二步起控制台是主视图；配置面板仍保留在 /config。
                self._serve_static("/console.html")
                return
            if path in ("/config", "/config/"):
                self._serve_static("/config_panel.html")
                return
            self._serve_static(path)
        except ActionError as exc:
            self._send_json(exc.http_status,
                            {"ok": False, "error": exc.code, "message": exc.message})
        except Exception as exc:                                  # noqa: BLE001
            self._server_error(exc)

    def do_POST(self):
        path = urlparse(self.path).path
        try:
            if path not in ("/api/start", "/api/stop", "/api/command"):
                raise ActionError(
                    "未知接口：只提供 /api/start、/api/stop 与 /api/command",
                    "not_found", 404)
            if not self._origin_allowed():
                raise ActionError("拒绝跨站请求（Origin 不是本机控制页）",
                                  "forbidden_origin", 403)
            payload = self._read_json_body()
            if path == "/api/start":
                result = self.server.supervisor.start(payload)
            elif path == "/api/stop":
                result = self.server.supervisor.stop()
            else:
                result = self._write_command(payload)
            self._send_json(200, result)
        except ActionError as exc:
            self._send_json(exc.http_status,
                            {"ok": False, "error": exc.code, "message": exc.message})
        except Exception as exc:                                  # noqa: BLE001
            self._server_error(exc)

    # ── 第二步·数据面 ───────────────────────────────────────────────
    def _serve_telemetry(self):
        """正常时原样发文件字节（不重新序列化）；缺失/半截回 503 + 空壳。"""
        raw, data, error = telemetry_mod.read_telemetry(
            self.server.telemetry_path)
        if data is None:
            shell = telemetry_mod.empty_payload()
            shell["ok"] = False
            shell["error"] = error or "unavailable"
            shell["log_path"] = _rel(self.server.telemetry_path)
            self._send_json(503, shell)
            return
        self._send_bytes(200, raw, "application/json; charset=utf-8")

    def _serve_topology(self):
        query = parse_qs(urlparse(self.path).query)
        name = str((query.get("name") or [""])[0] or "").strip()
        if not name:
            raise ActionError("缺少查询参数 name", "bad_request", 400)
        manager = _topology_manager(self.server.topology_dir)
        # 只认索引里的名字：不允许通过 ?name=../../etc/passwd 读任意文件。
        if name not in manager.index:
            raise ActionError(f"拓扑目录里没有 {name!r}", "not_found", 404)
        topo = manager.load(name)
        if topo is None:
            detail = "；".join(list(manager.errors)[-3:]) or "加载失败"
            raise ActionError(f"{name}: {detail}", "load_failed", 404)
        self._send_json(200, {
            "ok": True,
            "name": name,
            "active": bool(getattr(topo, "active", False)),
            "errors": list(getattr(topo, "errors", ()) or ()),
            "space": topology_space(topo),
            "topology": topo.as_dict(),
        })

    def _write_command(self, payload):
        if not isinstance(payload, dict):
            raise ActionError("命令必须是 JSON 对象", "bad_request", 400)
        try:
            command = ui_command_mod.write_command(
                self.server.command_path, payload)
        except ValueError as exc:
            raise ActionError(str(exc), "bad_command", 400)
        except OSError as exc:
            raise ActionError(f"写命令文件失败：{exc}", "write_failed", 500)
        running = bool(self.server.supervisor.status().get("running"))
        return {
            "ok": True,
            "seq": command["seq"],
            "cmd": command["cmd"],
            "path": _rel(self.server.command_path),
            "running": running,
            "message": ("命令已排队，主循环 ≤5Hz 轮询后写回 cmd_ack"
                        if running else
                        "脚本未在运行：命令文件已写入，但 %ss 内无主循环消费会作废"
                        % f"{ui_command_mod.COMMAND_MAX_AGE_SEC:g}"),
        }

    # ── 请求处理 ────────────────────────────────────────────────────
    def _read_json_body(self):
        raw_len = self.headers.get("Content-Length")
        if raw_len is None:
            return {}
        try:
            length = int(raw_len)
        except ValueError:
            raise ActionError("Content-Length 非法")
        if length < 0 or length > MAX_BODY_BYTES:
            # 不读超大请求体，直接断开，避免 keep-alive 把剩余字节当成下一个请求
            self.close_connection = True
            raise ActionError("请求体过大")
        if length == 0:
            return {}
        raw = self.rfile.read(length)
        try:
            return json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise ActionError("请求体不是合法 JSON")

    def _origin_allowed(self):
        origin = self.headers.get("Origin")
        if not origin:
            return True        # curl / 本地脚本；浏览器跨站请求一定带 Origin
        # 只认本机控制页。不要按 Host 兜底：DNS rebinding 会让恶意域名解析到
        # 127.0.0.1 并伪造 Host，从而绕过同源判断。
        return origin in {
            f"http://127.0.0.1:{self.server.server_port}",
            f"http://localhost:{self.server.server_port}",
        }

    def _serve_static(self, url_path):
        target = self._resolve_static(url_path)
        if target is None:
            raise ActionError("文件不存在", "not_found", 404)
        try:
            data = target.read_bytes()
        except OSError as exc:
            raise ActionError(f"读取文件失败：{exc}", "read_failed", 500)
        self._send_bytes(200, data, CONTENT_TYPES.get(target.suffix,
                                                      "application/octet-stream"))

    def _resolve_static(self, url_path):
        rel = url_path.lstrip("/")
        if rel.startswith("webui/"):
            rel = rel[len("webui/"):]
        if not rel:
            rel = "config_panel.html"
        candidate = (WEBUI_DIR / rel).resolve()
        if WEBUI_DIR.resolve() not in candidate.parents:
            return None
        if candidate.suffix.lower() not in STATIC_SUFFIXES:
            return None
        return candidate if candidate.is_file() else None

    def _send_json(self, status, payload):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send_bytes(status, body, "application/json; charset=utf-8")

    def _send_bytes(self, status, body, content_type):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _server_error(self, exc):
        self.server.supervisor._note(f"接口异常 {self.path}: {exc}\n"
                                     f"{traceback.format_exc(limit=3)}")
        try:
            self._send_json(500, {"ok": False, "error": "internal_error",
                                  "message": f"控制后端内部错误：{exc}"})
        except Exception:                                         # noqa: BLE001
            pass

    def log_message(self, fmt, *args):
        self.server.supervisor._note(f"HTTP {self.address_string()} {fmt % args}")


def install_console_close_handler(supervisor, budget=CONSOLE_CLOSE_BUDGET):
    """Windows 控制台被关闭（点 X）时把停止意图转给子进程。

    没有这个钩子时：关控制台 → Windows 直接杀掉控制后端，已拉起的 src.main
    子进程收不到任何信号，方向键可能一直按着。注册失败也只是少一层兜底，
    绝不能让控制后端起不来，所以整段 try/except 包住，非 Windows 直接跳过。
    返回值必须被调用方持有（回调对象被 GC 后系统会回调到已释放内存）。
    """
    if os.name != "nt":
        return None
    try:
        import ctypes

        kernel32 = ctypes.windll.kernel32
        # BOOL WINAPI HandlerRoutine(DWORD dwCtrlType)
        handler_type = ctypes.WINFUNCTYPE(ctypes.c_int, ctypes.c_uint)

        def _on_ctrl(ctrl_type):
            if int(ctrl_type) != CTRL_CLOSE_EVENT:
                # 其余事件交回默认处理：Ctrl+C 仍走 KeyboardInterrupt，
                # 不在这里抢它，避免改变现有退出语义
                return 0
            try:
                supervisor.stop_for_console_close(budget)
            except Exception:                                     # noqa: BLE001
                pass        # 关窗链路里抛异常只会让窗口关不掉，必须吞掉
            return 1

        callback = handler_type(_on_ctrl)
        if not kernel32.SetConsoleCtrlHandler(callback, True):
            return None
        supervisor._console_handler = callback    # 防 GC
        supervisor._note("已注册控制台关闭处理：CTRL_CLOSE_EVENT → 子进程抬键")
        return callback
    except Exception:                                             # noqa: BLE001
        return None


def _open_page(url, opener=None):
    """打开控制页；失败只提示，不影响后端本身的运行。"""
    try:
        if (opener or webbrowser.open)(url) is False:
            print(f"浏览器没有接受打开请求，请手动访问 {url}", file=sys.stderr)
    except Exception as exc:                                      # noqa: BLE001
        print(f"自动打开浏览器失败：{exc}\n  请手动访问 {url}", file=sys.stderr)


def main(argv=None, opener=None, serve=True):
    """起控制后端。

    opener / serve 只给离线自检注入用：opener 默认 webbrowser.open，
    serve=False 时 bind 成功即返回（不进入阻塞循环，方便断言「bind 后才开页」）。
    """
    parser = argparse.ArgumentParser(
        prog="webui_control_server",
        description="Auto-main webui 本地控制后端（只监听 127.0.0.1）")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT,
                        help=f"监听端口，默认 {DEFAULT_PORT}")
    parser.add_argument("--stop-timeout", type=float,
                        default=DEFAULT_STOP_TIMEOUT,
                        help="优雅停止等待秒数，超时才强杀")
    parser.add_argument("--open", action="store_true",
                        help="bind 成功后自动在默认浏览器打开控制页（默认关闭）")
    args = parser.parse_args(argv)

    supervisor = ProcessSupervisor(stop_timeout=args.stop_timeout)
    try:
        server = ControlServer((HOST, args.port), supervisor)
    except OSError as exc:
        if _port_in_use(exc):
            state = probe_existing(HOST, args.port)
            if state == PROBE_OURS:
                url = f"http://{HOST}:{args.port}/"
                print(f"已有控制后端在运行：{url}\n"
                      "  · 不重复启动，直接用上面这一页即可；\n"
                      f"  · 想再起一个实例请换端口：--port {args.port + 1}",
                      file=sys.stderr)
                # 端口上是自己的后端：这不是失败，双击场景下直接开页并退出 0
                if args.open:
                    _open_page(url, opener)
                return 0
            elif state == PROBE_OTHER:
                print(f"端口 {args.port} 被其他程序占用，"
                      f"请用 --port 换端口（如 {args.port + 1}）", file=sys.stderr)
            else:
                print(f"端口 {args.port} 绑定失败（探测未发现监听，可能刚被释放）："
                      f"{exc}", file=sys.stderr)
        else:
            print(f"控制后端启动失败：{exc}", file=sys.stderr)
        return 2

    # 注册在 bind 成功之后：端口被占用时不该动控制台事件表
    console_handler = install_console_close_handler(supervisor)   # noqa: F841

    # 只打印一眼能看懂的入口；默认不自动打开浏览器，避免服务器环境弹窗
    url = f"http://{HOST}:{int(server.server_port)}/"
    print(f"Auto-main 控制后端已启动：{url}")
    print(f"  · 运行日志目录：{supervisor.log_dir}")
    print(f"  · 优雅停止上限：{args.stop_timeout:g}s，超时才强杀")
    print("  · Ctrl+C 只关闭控制后端，不会停止已拉起的脚本进程")

    # --open 必须放在 bind 成功之后：先弹页再 bind 失败会留下一个错误页/空白页
    if args.open:
        _open_page(url, opener)

    if not serve:
        server.server_close()
        return 0
    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        print("\n收到 Ctrl+C，关闭控制后端（脚本进程保持不变，请用页面停止或 F12）")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
