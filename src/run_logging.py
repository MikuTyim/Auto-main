"""统一运行日志（main 启动第一行调用）。

为什么要独立成模块：
  · 旧实现按启动时间给文件命名（auto_maple_YYYYMMDD_HHMMSS.log），每跑一次就
    多一个文件，webui / 人工只看“最后一次”时经常翻错；
  · 事件日志（EVENT key=value）和 [状态] 心跳的量级差两个数量级，混在一个文件
    里会把真正要看的换图/换线/脱困记录冲到 95% 之外；
  · 写盘放到后台线程，退出路径（抬键失败）也要能落盘，不能因为队列没刷完丢尾巴。

通道：
  · logs/run_YYYYMMDD.log  按天切、保留 14 天，channel=live  —— 人工看 / webui 判定
  · logs/run.log           按大小 10MB × 5 滚动，channel=audit —— 打包交接时随包带走
  · logs/heartbeat.log     [状态] 心跳，单独文件，不进事件日志
两个主通道都是 UTF-8 + errors="backslashreplace"（日志里出现坏字节不能把写入
线程打崩）；每个文件首行写 channel=live/audit/…，事后不会分不清是哪一路。

只允许在 "auto-maple" 上挂 handler，且 propagate=False：第三方库（ultralytics）
自己往 root 记日志，不能因为这里挂了 handler 被重复写一遍。
"""

from __future__ import annotations

import atexit
import logging
import logging.handlers
import os
import queue
import re
import threading
import time
import uuid
from datetime import datetime, timedelta

LOGGER_NAME = "auto-maple"
HEARTBEAT_NAME = "auto-maple.heartbeat"
EVENT_NAME = "auto-maple.event"

DAILY_PREFIX = "run"
DAILY_KEEP_DAYS = 14
ROLLING_NAME = "run.log"
ROLLING_MAX_BYTES = 10 * 1024 * 1024
ROLLING_BACKUPS = 5
HEARTBEAT_FILE = "heartbeat.log"
HEARTBEAT_MAX_BYTES = 5 * 1024 * 1024
HEARTBEAT_BACKUPS = 2

_LOG_FORMAT = "%(asctime)s %(levelname)s %(message)s"
_DATE_FORMAT = "%H:%M:%S"
_DAILY_RE = re.compile(r"^%s_(\d{8})\.log$" % re.escape(DAILY_PREFIX))

# 事件字段固定顺序：新增字段只能加在 msg 之前或在 msg 后追加，
# 不允许打乱顺序，否则既有日志解析（webui / 外部脚本）会错位。
CORE_FIELDS = (
    "ts", "lvl", "sid", "seq", "pid", "event", "phase", "from", "to",
    "src", "score", "margin", "fp", "diff", "stable_ms", "dur_ms",
    "result", "err", "release_ok", "backend", "dry", "fsm", "fps",
    "infer_ms", "err_cnt", "msg",
)

_state = {
    "logger": None,
    "handlers": [],
    "listener": None,
    "paths": {},
}


def _level_value(level):
    if isinstance(level, int):
        return int(level)
    return getattr(logging, str(level or "INFO").upper(), logging.INFO)


def _date_key(ts):
    return time.strftime("%Y%m%d", time.localtime(float(ts)))


def _write_header(stream, channel):
    """每个日志文件第一行标注通道；新文件才写，追加写不会重复。"""
    stamp = time.strftime("%Y-%m-%dT%H:%M:%S")
    stream.write(
        f"# channel={channel} created={stamp} pid={os.getpid()} "
        f"logger={LOGGER_NAME}\n")
    stream.flush()


class _HeaderFileHandler(logging.FileHandler):
    """普通文件 handler + 首行通道标注（UTF-8 / backslashreplace）。"""

    channel = "live"

    def __init__(self, filename, channel="live"):
        self.channel = str(channel)
        super().__init__(os.path.abspath(filename), mode="a",
                         encoding="utf-8", errors="backslashreplace",
                         delay=False)

    def _open(self):
        existed = (os.path.isfile(self.baseFilename)
                   and os.path.getsize(self.baseFilename) > 0)
        stream = super()._open()
        if not existed:
            _write_header(stream, self.channel)
        return stream


class DailyFileHandler(_HeaderFileHandler):
    """按天分文件：logs/run_YYYYMMDD.log，保留 keep_days 天。

    不用 TimedRotatingFileHandler 是因为它生成的备份名是 run.log.日期；
    这里的文件名本身带日期，跨天时直接换文件，并按日期清理超期文件。
    """

    def __init__(self, directory, prefix=DAILY_PREFIX,
                 keep_days=DAILY_KEEP_DAYS, channel="live"):
        self.directory = os.path.abspath(str(directory))
        self.prefix = str(prefix)
        self.keep_days = int(keep_days)
        os.makedirs(self.directory, exist_ok=True)
        self._date = _date_key(time.time())
        super().__init__(self._path_for(self._date), channel=channel)
        self._prune()

    def _path_for(self, date_key):
        return os.path.join(self.directory, f"{self.prefix}_{date_key}.log")

    def emit(self, record):
        key = _date_key(getattr(record, "created", time.time()))
        if key != self._date:
            # 已持有 handler 锁（Handler.handle 里 acquire），这里直接换文件
            self._rotate_to(key)
        super().emit(record)

    def _rotate_to(self, date_key):
        self._date = str(date_key)
        path = self._path_for(self._date)
        if getattr(self, "stream", None) is not None:
            try:
                self.stream.flush()
                self.stream.close()
            except Exception:                                    # noqa: BLE001
                pass
            self.stream = None
        self.baseFilename = os.path.abspath(path)
        self._prune()

    def _prune(self):
        keep = max(1, int(self.keep_days))
        threshold = (datetime.now() - timedelta(days=keep - 1)).strftime("%Y%m%d")
        try:
            names = os.listdir(self.directory)
        except OSError:
            return
        for name in names:
            match = _DAILY_RE.match(name)
            if not match or match.group(1) >= threshold:
                continue
            try:
                os.remove(os.path.join(self.directory, name))
            except OSError:
                # 清理失败不影响写日志（文件可能被杀软/编辑器占用）
                pass


class RollingFileHandler(logging.handlers.RotatingFileHandler):
    """按大小滚动 + 首行通道标注。"""

    def __init__(self, filename, channel="audit",
                 max_bytes=ROLLING_MAX_BYTES, backup_count=ROLLING_BACKUPS):
        self.channel = str(channel)
        super().__init__(os.path.abspath(filename), mode="a",
                         maxBytes=int(max_bytes), backupCount=int(backup_count),
                         encoding="utf-8", errors="backslashreplace",
                         delay=False)

    def _open(self):
        existed = (os.path.isfile(self.baseFilename)
                   and os.path.getsize(self.baseFilename) > 0)
        stream = super()._open()
        if not existed:
            _write_header(stream, self.channel)
        return stream


def setup_logging(log_dir=None, level=None, force=False):
    """建立双通道 + 心跳分流；重复调用不会重复挂 handler。

    返回 dict(logger/handlers/paths/listener)，自检直接检查 handler 构造；
    生产路径忽略返回值。force=True 会先拆掉旧配置（自检与重新初始化用）。
    """
    global _state
    logger = logging.getLogger(LOGGER_NAME)
    if _state["logger"] is not None and not force:
        return _state
    if force:
        shutdown_logging()

    directory = os.path.abspath(str(log_dir or "logs"))
    os.makedirs(directory, exist_ok=True)
    fmt = logging.Formatter(_LOG_FORMAT, datefmt=_DATE_FORMAT)

    console = logging.StreamHandler()
    console.setFormatter(fmt)

    daily = DailyFileHandler(directory, channel="live")
    daily.setFormatter(fmt)

    rolling = RollingFileHandler(
        os.path.join(directory, ROLLING_NAME), channel="audit")
    rolling.setFormatter(fmt)

    q = queue.Queue(-1)
    queue_handler = logging.handlers.QueueHandler(q)
    listener = logging.handlers.QueueListener(
        q, console, daily, rolling, respect_handler_level=True)
    listener.start()

    logger.handlers.clear()
    logger.addHandler(queue_handler)
    logger.setLevel(_level_value(level))
    # 只在 auto-maple 挂 handler：子 logger（auto-maple.input 等）照常往上冒泡，
    # 但 root 不会再写一遍，避免重复行。
    logger.propagate = False

    heartbeat_logger = logging.getLogger(HEARTBEAT_NAME)
    heartbeat_logger.handlers.clear()
    heartbeat_file = RollingFileHandler(
        os.path.join(directory, HEARTBEAT_FILE), channel="heartbeat",
        max_bytes=HEARTBEAT_MAX_BYTES, backup_count=HEARTBEAT_BACKUPS)
    heartbeat_file.setFormatter(
        logging.Formatter("%(asctime)s %(message)s", datefmt=_DATE_FORMAT))
    heartbeat_logger.addHandler(heartbeat_file)
    heartbeat_logger.setLevel(logging.DEBUG)
    heartbeat_logger.propagate = False

    _state = {
        "logger": logger,
        "handlers": [console, daily, rolling, heartbeat_file],
        "listener": listener,
        "paths": {
            "dir": directory,
            "daily": daily.baseFilename,
            "rolling": rolling.baseFilename,
            "heartbeat": heartbeat_file.baseFilename,
        },
        "queue_handler": queue_handler,
        "heartbeat_handler": heartbeat_file,
    }
    return _state


def shutdown_logging():
    """停掉写盘线程并关闭文件 handler；可重复调用。

    QueueListener.stop() 会先把队列里已有的记录派发完再退出，所以“抬键失败”
    这类收尾行不会因为进程马上退出而丢。
    """
    global _state
    state = _state
    listener = state.get("listener")
    if listener is not None:
        try:
            listener.stop()
        except Exception:                                        # noqa: BLE001
            pass
    logger = state.get("logger")
    if logger is not None:
        logger.handlers.clear()
    heartbeat_logger = logging.getLogger(HEARTBEAT_NAME)
    heartbeat_logger.handlers.clear()
    for handler in state.get("handlers") or []:
        try:
            handler.flush()
        except Exception:                                        # noqa: BLE001
            pass
        try:
            handler.close()
        except Exception:                                        # noqa: BLE001
            pass
    _state = {"logger": None, "handlers": [], "listener": None, "paths": {}}


def get_logger(name=None):
    return logging.getLogger(name or LOGGER_NAME)


def heartbeat(message, *args):
    """[状态] 心跳：只进 logs/heartbeat.log，不占事件日志体积。"""
    logging.getLogger(HEARTBEAT_NAME).debug(message, *args)


# ── 事件日志（单行 key=value，固定字段顺序）─────────────────────────
def _now_iso():
    return datetime.now().astimezone().isoformat(timespec="milliseconds")


def _event_value(key, value):
    if value is None:
        return "-"
    if isinstance(value, bool):
        return "1" if value else "0"
    if key in ("score", "margin", "diff", "fps", "infer_ms"):
        try:
            return f"{float(value):.2f}"
        except (TypeError, ValueError):
            pass
    if key in ("stable_ms", "dur_ms"):
        try:
            return f"{float(value):.1f}"
        except (TypeError, ValueError):
            pass
    text = str(value)
    text = (text.replace("\r", " ").replace("\n", "\\n")
            .replace('"', '\\"'))
    if key == "msg" or text == "" or any(ch.isspace() for ch in text):
        # msg 一律加引号：里面常带空格/中文，单行解析靠引号定界
        return f'"{text}"'
    return text


def format_event(sid, seq, fields, pid=None, ts=None):
    """把一条事件格式化成单行 key=value；核心字段顺序固定，msg 收尾。"""
    data = dict(fields or {})
    if "from_" in data:
        data["from"] = data.pop("from_")
    values = {
        "ts": ts or _now_iso(),
        "lvl": "EVENT",
        "sid": sid,
        "seq": seq,
        "pid": os.getpid() if pid is None else pid,
    }
    parts = []
    for key in CORE_FIELDS:
        if key in values:
            value = values[key]
        elif key == "msg":
            value = data.get("msg")
        else:
            value = data.get(key)
        parts.append(f"{key}={_event_value(key, value)}")
    # 事件专属字段（kind/step/hp/no_move_s/...）：核心顺序之后、msg 之前，
    # 按字母序输出，保证同一事件每次格式一致。
    extras = sorted(key for key in data if key not in CORE_FIELDS)
    extra_parts = [f"{key}={_event_value(key, data[key])}" for key in extras]
    # msg 必须是最后一个字段
    msg_part = parts.pop()
    return " ".join(parts + extra_parts + [msg_part])


class EventLogger:
    """一次运行一个 sid；seq 单调递增；dur_ms 用 monotonic 计算。"""

    def __init__(self, sid=None, logger=None, clock=None):
        self.sid = str(sid or uuid.uuid4().hex[:8])
        self._logger = logger or logging.getLogger(EVENT_NAME)
        self._clock = clock or time.monotonic
        self._seq = 0
        self._lock = threading.Lock()

    def mark(self):
        return self._clock()

    def elapsed_ms(self, token):
        try:
            return max(0.0, (float(self._clock()) - float(token)) * 1000.0)
        except (TypeError, ValueError):
            return 0.0

    def next_seq(self):
        with self._lock:
            self._seq += 1
            return self._seq

    def event(self, name, **fields):
        fields = dict(fields)
        fields["event"] = str(name)
        line = format_event(self.sid, self.next_seq(), fields)
        self._logger.info("%s", line)
        return line


# 进程级单例：sid 每次运行随机，seq 全进程单调
EVENTS = EventLogger()


def event(name, **fields):
    return EVENTS.event(name, **fields)


def mark():
    return EVENTS.mark()


def elapsed_ms(token):
    return EVENTS.elapsed_ms(token)


# 解释器退出兜底：正常路径由 main 的 finally 调用；这里只保证异常退出也能刷盘
atexit.register(shutdown_logging)
