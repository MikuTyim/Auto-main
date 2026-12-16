"""
外部高优接管桥（第六阶段）。

背景：测谎/人工接管时，必须立刻松开所有按键并停止一切挂机决策（不能再灌
Buff、捡物、巡逻或打怪），否则会和玩家抢键盘；接管结束后要清掉路径与瞬态
计时，避免带着旧目标继续跑。

信号来源（config.OVERRIDE_SOURCE）：
  · none   关闭（默认），完全不接管；
  · file   本地文件信号：内容是 JSON（{"in_minigame": true}）或纯文本
           （1/0、true/false、on/off、minigame/playing 都认）；
  · shared 共享目录里的状态文件：协议与 file 相同，按 mtime 缓存；
  · http   轻量 HTTP：GET 一个返回 JSON 的地址，读取字段 in_minigame；
  · tcp    轻量 TCP：连上去读一段 JSON，字段同上。
读不到/解析失败返回 None（未知），不会当成“已退出”。

外部信号示例（可直接运行）：
  python -m tools.example_override_signal --mode file --path override_signal.json \
         --state on --hold 8
  # HTTP 轮询源：
  python -m tools.example_override_signal --mode http --port 8765
  curl http://127.0.0.1:8765/                  # {"in_minigame": true}
  # 共享状态文件（原子写，避免读到半个 JSON）：
  python -m tools.example_override_signal --mode shared --path override_state.json \
         --state on --hold 8

关于 UnifiedMonitor / UGP1：
  本仓库没有这套管道，所以这里**不假装已对接**。PipelineAdapter 只提供接口：
  外部进程拿到 in_minigame 后调用 set_state(True/False)，poll() 就会像文件源
  一样工作；需要真正接入时，在外部把状态推进来即可，不用改 Auto-main 主循环。

超时保护：已在接管中但信号连续失联超过 OVERRIDE_TIMEOUT_SEC（默认 90s）时
标记 stale；OVERRIDE_STALE_ACTION="pause" 保持安全暂停（默认），="resume" 则
当作接管结束、恢复挂机。两种情况都会告警，防止永久卡死。
"""

from __future__ import annotations

import json
import os

from . import config as cfg

_TRUE_TEXT = {"1", "true", "on", "yes", "minigame", "playing", "active"}
_FALSE_TEXT = {"0", "false", "off", "no", "idle", "done", "inactive"}


def parse_signal_text(text):
    """把信号文本解析成 True/False/None。

    None 表示“无法判断”，调用方应保持原状态而不是当成退出。
    """
    raw = str(text or "").strip()
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except Exception:                                            # noqa: BLE001
        data = None
    if isinstance(data, dict):
        for key in ("in_minigame", "override", "active"):
            if key not in data:
                continue
            value = data[key]
            if isinstance(value, bool):
                return value
            if isinstance(value, (int, float)):
                return bool(value)
            if isinstance(value, str):
                text_value = value.strip().lower()
                if text_value in _TRUE_TEXT:
                    return True
                if text_value in _FALSE_TEXT:
                    return False
            return None
        return None
    if isinstance(data, bool):
        return data
    lowered = raw.lower()
    if lowered in _TRUE_TEXT:
        return True
    if lowered in _FALSE_TEXT:
        return False
    return None


class OverrideSource:
    """接管信号源基类：poll() 返回 True/False/None。"""

    name = "base"

    def poll(self, now):
        raise NotImplementedError


class FileSignalSource(OverrideSource):
    """读本地文件；文件不存在/内容无法判断都返回 None（未知）。"""

    name = "file"

    def __init__(self, path=None):
        self.path = str(path or cfg.OVERRIDE_FILE_PATH)

    def poll(self, now):
        try:
            if not self.path or not os.path.isfile(self.path):
                return None
            with open(self.path, "r", encoding="utf-8") as fh:
                return parse_signal_text(fh.read(4096))
        except Exception:                                        # noqa: BLE001
            return None


class HttpSignalSource(OverrideSource):
    """GET 一个 JSON 地址，读 in_minigame；超时/异常返回 None。"""

    name = "http"

    def __init__(self, url=None, timeout=None):
        self.url = str(url or cfg.OVERRIDE_HTTP_URL)
        self.timeout = float(cfg.OVERRIDE_HTTP_TIMEOUT
                             if timeout is None else timeout)

    def poll(self, now):
        if not self.url:
            return None
        try:
            import urllib.request
            with urllib.request.urlopen(self.url, timeout=self.timeout) as resp:
                return parse_signal_text(resp.read(4096).decode("utf-8", "ignore"))
        except Exception:                                        # noqa: BLE001
            return None


class TcpSignalSource(OverrideSource):
    """连 TCP 读一段 JSON；连接失败/超时返回 None。"""

    name = "tcp"

    def __init__(self, host=None, port=None, timeout=None):
        self.host = str(host or cfg.OVERRIDE_TCP_HOST)
        self.port = int(cfg.OVERRIDE_TCP_PORT if port is None else port)
        self.timeout = float(cfg.OVERRIDE_HTTP_TIMEOUT
                             if timeout is None else timeout)

    def poll(self, now):
        try:
            import socket
            with socket.create_connection((self.host, self.port),
                                          timeout=self.timeout) as sock:
                return parse_signal_text(sock.recv(4096).decode("utf-8", "ignore"))
        except Exception:                                        # noqa: BLE001
            return None


class PipelineAdapter(OverrideSource):
    """预留：UnifiedMonitor / UGP1 的 in_minigame 推送适配器。

    本仓库没有这套管道，因此这里不做任何网络/进程连接：外部监控进程解析出
    in_minigame 后调用 set_state(True/False)；没有推送时 poll() 返回 None，
    与“信号未知”语义一致。这样以后接入只需要外部调用一次 set_state，不必改
    主循环或 CombatFSM。
    """

    name = "pipeline"

    def __init__(self):
        self._state = None

    def set_state(self, in_minigame):
        self._state = None if in_minigame is None else bool(in_minigame)

    def poll(self, now):
        return self._state


class SharedStateSource(OverrideSource):
    """共享状态文件：JSON 协议与 file 源一致，按 mtime 缓存避免每帧重读。

    典型用法：外部监控进程/另一个脚本把 {"in_minigame": true} 原子写进共享
    目录里的状态文件（先写临时文件再 os.replace），Auto-main 轮询读取。文件
    被删除或内容无法判断时返回 None（未知），不会误判成“退出接管”。
    """

    name = "shared"

    def __init__(self, path=None):
        self.path = str(path or cfg.OVERRIDE_SHARED_STATE_PATH)
        self._mtime = None
        self._state = None

    def poll(self, now):
        try:
            if not self.path or not os.path.isfile(self.path):
                self._mtime = None
                self._state = None
                return None
            mtime = os.path.getmtime(self.path)
            if mtime != self._mtime:
                with open(self.path, "r", encoding="utf-8") as fh:
                    self._state = parse_signal_text(fh.read(4096))
                self._mtime = mtime
            return self._state
        except Exception:                                        # noqa: BLE001
            return None


def build_source(mode=None):
    """按配置创建信号源；none/未知模式返回 None（= 永不接管）。"""
    mode = str(cfg.OVERRIDE_SOURCE if mode is None else mode).strip().lower()
    if mode == "file":
        return FileSignalSource()
    if mode == "shared":
        return SharedStateSource()
    if mode == "http":
        return HttpSignalSource()
    if mode == "tcp":
        return TcpSignalSource()
    if mode == "pipeline":
        return PipelineAdapter()
    return None


class OverrideBridge:
    """把信号源状态整理成“进入/退出/失联”事件，供主循环执行暂停/恢复。"""

    def __init__(self, source=None):
        self.source = source
        self.active = False
        self.stale = False
        self.just_entered = False
        self.just_exited = False
        self.just_stale = False
        self.last_error = ""
        self._lost_since = None
        self._last_state = None

    # ── 状态 ────────────────────────────────────────────────────────
    def update(self, now):
        now = float(now)
        self.just_entered = False
        self.just_exited = False
        self.just_stale = False

        state = None
        if self.source is not None and cfg.OVERRIDE_ENABLED:
            try:
                state = self.source.poll(now)
            except Exception as e:                               # noqa: BLE001
                state = None
                self.last_error = f"{type(e).__name__}: {e}"
        if self.source is None or not cfg.OVERRIDE_ENABLED:
            state = None

        if state is None:
            if self.active:
                if self._lost_since is None:
                    self._lost_since = now
                lost = now - self._lost_since
                if (lost >= float(cfg.OVERRIDE_TIMEOUT_SEC)
                        and not self.stale):
                    self.stale = True
                    self.just_stale = True
                    if str(cfg.OVERRIDE_STALE_ACTION).lower() == "resume":
                        self.active = False
                        self.just_exited = True
                        self._lost_since = None
            return self.snapshot()

        self._lost_since = None
        if state and not self.active:
            self.active = True
            self.stale = False
            self.just_entered = True
        elif not state and self.active:
            self.active = False
            self.stale = False
            self.just_exited = True
        self._last_state = bool(state)
        return self.snapshot()

    def snapshot(self):
        return {
            "active": bool(self.active),
            "stale": bool(self.stale),
            "just_entered": bool(self.just_entered),
            "just_exited": bool(self.just_exited),
            "just_stale": bool(self.just_stale),
            "error": self.last_error,
        }
