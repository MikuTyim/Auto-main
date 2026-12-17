#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""第二步·控制台数据面自检（纯离线，不需要 Windows / 游戏 / 浏览器）。

覆盖：
  · telemetry：契约字段齐全、坏字段归一化、4Hz 节流、`.tmp` 原子写；
  · 读端容错：文件缺失 / 空文件 / 半截 JSON / 非对象都返回原因，不抛异常；
  · 数据优先级：CombatFSM.snapshot_state() 优先，未合入时 getattr 兜底；
  · 命令：白名单/参数校验、原子写、seq 幂等、过期丢弃、stop 未接线要报错；
  · 航点：[x, band] 与旧整数写法、范围/数量上限、apply_command 接线；
  · HTTP：/api/telemetry（200 原样 / 503 空壳）、/api/command、
    /api/topology（as_dict 含 executable）、/api/nav_state、/api/maps；
  · 页面：console.html 含 250ms 轮询与 4Hz 提示；右侧编辑面板（切图下拉、
    跟随 OCR 开关与状态、航点增删改/保存、惩罚表/清空、禁用边开关与不可执行灰显）；
    顶部待命只显示不发命令；GET / 返回控制台。

跑法：python -m tools.verify_webui_console
最后一行固定包含「通过 N，失败 N（共 N 项检查）」。
"""

from __future__ import annotations

import http.client
import json
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src import telemetry as tm  # noqa: E402
from src import ui_command as uc  # noqa: E402
from src.map_topology import (  # noqa: E402
    MapTopology, PlatformNode, TopoEdge,
)
from tools.webui_control_server import ControlServer  # noqa: E402

PASS = 0
FAIL = 0
TMP = Path(tempfile.mkdtemp(prefix="auto-main-console-"))


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  [OK]   {name}")
    else:
        FAIL += 1
        print(f"  [FAIL] {name}  {detail}")


class FakeClock:
    def __init__(self, t=1000.0):
        self.t = float(t)

    def __call__(self):
        return self.t

    def advance(self, seconds):
        self.t += float(seconds)


class FakeFSM:
    def __init__(self, state="patrol"):
        self.state = state
        self._path = [{"action": "ladder", "to": 2}]
        self._path_goal = 2
        self._path_done = 2
        self.suspended = []
        self.resumed = []
        self.topology = make_topology()

    def suspend(self, now=None, reason="暂停"):
        self.suspended.append((now, reason))
        self.state = "paused"

    def exit_override(self, now=None):
        self.resumed.append(now)
        self.state = "idle"


class SnapshotFSM(FakeFSM):
    def __init__(self):
        super().__init__(state="combat")
        self.calls = 0

    def snapshot_state(self):
        self.calls += 1
        return {
            "state": "paused",
            "path": {"goal": 9, "steps": 3, "index": 1},
            "edge_state": {"penalties": [{"key": "jump:1>2@10", "count": 2}],
                           "disabled": ["drop:2>3"]},
            "route": {"enabled": True, "waypoints": 4, "index": 2},
        }


def make_topology():
    nodes = [PlatformNode(1, 1001, 10.0, 300.0),
             PlatformNode(2, 1004, 20.0, 280.0)]
    edges = [TopoEdge(1, 2, "ladder", x=150.0),
             TopoEdge(2, 1, "rope", x=160.0),
             TopoEdge(1, 2, "drop", x_min=120.0, x_max=180.0)]
    return MapTopology(platforms=nodes, edges=edges, source="test")


class StubSupervisor:
    def __init__(self, running=True):
        self.running = running
        self.notes = []

    def status(self):
        return {"ok": True, "running": self.running, "service": "stub"}

    def _note(self, text):
        self.notes.append(text)

    def start(self, payload=None):
        self.running = True
        return {"ok": True, "started": True}

    def stop(self):
        self.running = False
        return {"ok": True, "was_running": True}


# ───────────────────────── 1. 遥测 schema ─────────────────────────
def test_schema():
    print("\n【1】telemetry 契约字段与归一化")
    base = tm.empty_payload(ts=123.0)
    check("顶层字段齐全", set(base) == {
        "ts", "map", "state", "minimap", "player", "path",
        "edge_state", "route", "ocr", "cmd_ack"}, sorted(base))
    check("ocr 字段齐全", set(base["ocr"]) == {
        "enabled", "available", "last_text", "error"}, sorted(base["ocr"]))
    check("minimap 字段齐全", set(base["minimap"]) == {
        "band", "source", "valid", "x", "y", "cost_ms",
        "latency_ms", "age"}, sorted(base["minimap"]))
    check("player 字段齐全", set(base["player"]) == {
        "x", "y", "vx", "vy", "band", "source"}, sorted(base["player"]))

    bad = tm.normalize_payload({
        "ts": float("nan"), "state": "???",
        "minimap": {"x": float("inf"), "y": "12.5", "cost_ms": -3,
                    "age": 0.25, "valid": 1, "band": "1001"},
        "player": {"point": [1, 2], "vx": "bad"},
        "path": {"goal": "7", "steps": -1, "index": 2.9},
        "edge_state": {"penalties": [
            {"key": ["ladder", 1, 2, 100.4], "count": "3"},
            {"key": None, "count": 2}, "junk"],
            "disabled": [{"action": "drop", "from": 2, "to": 3},
                         ("jump", 1, 3)]},
        "route": {"enabled": 1, "waypoints": [1, 2, 3], "index": 1},
        "ocr": {"enabled": 1, "available": 0, "last_text": 123,
                "error": None},
        "cmd_ack": {"seq": "5", "ok": 0, "error": 3},
    })
    check("ts 非法回退有限值", isinstance(bad["ts"], float)
          and bad["ts"] == bad["ts"])
    check("未知 state 回退 standby", bad["state"] == "standby", bad["state"])
    check("minimap 非法 x 变 None", bad["minimap"]["x"] is None)
    check("minimap y 字符串转数字", bad["minimap"]["y"] == 12.5)
    check("cost_ms 负数归零", bad["minimap"]["cost_ms"] == 0.0)
    check("latency 由 age 换算", bad["minimap"]["latency_ms"] == 250.0,
          bad["minimap"]["latency_ms"])
    check("player 支持 point 兜底", (bad["player"]["x"], bad["player"]["y"])
          == (1.0, 2.0), bad["player"])
    check("path steps 不为负", bad["path"]["steps"] == 0)
    check("path goal 字符串转整数", bad["path"]["goal"] == 7)
    check("惩罚 key 元组转文本", bad["edge_state"]["penalties"][0]["key"]
          == "ladder:1>2@100", bad["edge_state"]["penalties"])
    check("惩罚坏条目被丢弃", len(bad["edge_state"]["penalties"]) == 1)
    check("禁用边 dict 转文本", bad["edge_state"]["disabled"][0]
          == "drop:2>3", bad["edge_state"]["disabled"])
    check("禁用边 tuple 转文本", "jump:1>3" in bad["edge_state"]["disabled"])
    check("route waypoints 列表转数量", bad["route"]["waypoints"] == 3)
    check("cmd_ack seq 转整数", bad["cmd_ack"]["seq"] == 5)
    check("cmd_ack ok 转布尔", bad["cmd_ack"]["ok"] is False)
    check("cmd_ack error 转文本", bad["cmd_ack"]["error"] == "3")
    check("ocr 字段归一化", bad["ocr"] == {
        "enabled": True, "available": False, "last_text": "123",
        "error": ""}, bad["ocr"])


def test_build_payload():
    print("\n【2】build_payload 数据优先级")
    fsm = FakeFSM()
    topo = fsm.topology
    topo.edge_penalties[("ladder", 1, 2, 150)] = 3
    topo.disabled_edges.add(("drop", 2, 3))
    payload = tm.build_payload(
        fsm=fsm, topology=topo, running=True,
        minimap={"valid": True, "point": (12, 34), "age": 0.2,
                 "band_key": 1001, "source": "minimap"},
        minimap_cost_ms=4.5, player=None, layer_band=1001,
        layer_source="minimap", map_name="地图A", map_id="A",
        route={"enabled": True, "waypoints": [1, 2], "index": 1})
    check("FSM 兜底 state=patrol→running", payload["state"] == "running",
          payload["state"])
    check("FSM 路径 steps 从 _path 兜底", payload["path"]["steps"] == 1)
    check("FSM 路径 goal", payload["path"]["goal"] == 2)
    check("FSM 路径 index 从 _path_done 兜底", payload["path"]["index"] == 2,
          payload["path"])
    fake = FakeFSM()
    fake.path_index = 99          # 旧字段必须完全不再被读取
    check("path_view 不读已不存在的 path_index",
          tm.path_view(fake)["index"] == 2, tm.path_view(fake))
    check("惩罚从拓扑读取", payload["edge_state"]["penalties"][0]["count"] == 3,
          payload["edge_state"])
    check("禁用边从拓扑读取", "drop:2>3" in payload["edge_state"]["disabled"])
    check("路线从命令状态兜底", payload["route"]["waypoints"] == 2)
    check("地图 id/name 落盘", payload["map"] == {"id": "A", "name": "地图A"},
          payload["map"])
    check("小地图耗时来自主循环", payload["minimap"]["cost_ms"] == 4.5)
    check("玩家点用 ROI 坐标", (payload["player"]["x"],
                                payload["player"]["y"]) == (12.0, 34.0))

    snap = SnapshotFSM()
    payload = tm.build_payload(fsm=snap, running=True, map_name="B")
    check("snapshot_state() 被调用", snap.calls == 1)
    check("snapshot 的 state 优先", payload["state"] == "paused",
          payload["state"])
    check("snapshot 的 path 优先", payload["path"]["goal"] == 9)
    check("snapshot 的 edge_state 优先",
          payload["edge_state"]["disabled"] == ["drop:2>3"])
    check("snapshot 的 route 优先", payload["route"]["waypoints"] == 4)

    estop = tm.build_payload(fsm=FakeFSM(), running=False)
    check("running=False → estop", estop["state"] == "estop", estop["state"])
    standby = tm.build_payload(fsm=FakeFSM(state="idle"), running=True)
    check("idle → standby", standby["state"] == "standby", standby["state"])


# ───────────────────────── 3. 原子写 / 读端容错 ─────────────────────────
def test_atomic_and_read():
    print("\n【3】4Hz 原子写与读端容错")
    path = TMP / "telemetry" / "telemetry.json"
    clock = FakeClock()
    writer = tm.TelemetryWriter(path, clock=clock)
    payload = tm.empty_payload(ts=1.0)
    check("首次写成功", writer.write(payload) is True)
    check("0.1s 内节流不写", writer.write(payload) is False)
    clock.advance(0.26)
    check("超过 0.25s 再写", writer.write(payload) is True)
    check("tmp 文件已清理", not path.with_suffix(".json.tmp").exists())
    raw, data, error = tm.read_telemetry(path)
    check("落盘是可解析 JSON", error is None and isinstance(data, dict))
    check("落盘是完整契约", set(data) == set(tm.empty_payload()), sorted(data))
    check("force 忽略节流", writer.write(payload, force=True) is True)

    missing = TMP / "nope" / "telemetry.json"
    raw, data, error = tm.read_telemetry(missing)
    check("缺失文件返回 missing", raw is None and data is None
          and error == "missing", error)
    partial = TMP / "partial.json"
    partial.write_text('{"ts": 1.0, "map":', encoding="utf-8")
    raw, data, error = tm.read_telemetry(partial)
    check("半截 JSON 返回 partial", data is None and error == "partial", error)
    empty = TMP / "empty.json"
    empty.write_text("", encoding="utf-8")
    raw, data, error = tm.read_telemetry(empty)
    check("空文件返回 empty", data is None and error == "empty", error)
    not_obj = TMP / "list.json"
    not_obj.write_text("[1,2]", encoding="utf-8")
    raw, data, error = tm.read_telemetry(not_obj)
    check("非对象返回 not_object", data is None and error == "not_object",
          error)


# ───────────────────────── 4. 命令校验 / 幂等 ─────────────────────────
def test_commands():
    print("\n【4】命令白名单、原子写与 seq 幂等")
    path = TMP / "cmd" / "ui_command.json"
    cmd = uc.write_command(path, {"seq": 1, "ts": time.time(),
                                  "cmd": "pause", "args": {}})
    check("pause 合法并落盘", cmd["cmd"] == "pause" and path.exists())
    check("命令文件无 .tmp 残留",
          not Path(str(path) + ".tmp").exists())
    data, error = uc.read_command(path)
    check("读回命令", error is None and data["seq"] == 1)

    failures = [
        ({"seq": -1, "cmd": "pause"}, "seq 负数"),
        ({"seq": True, "cmd": "pause"}, "seq 布尔"),
        ({"seq": 1, "cmd": "reboot"}, "未知命令"),
        ({"seq": 1, "cmd": "pause", "evil": 1}, "未知字段"),
        ({"seq": 1, "cmd": "switch_map", "args": {}}, "切图缺 name"),
        ({"seq": 1, "cmd": "set_disabled",
          "args": {"action": "ladder", "from": 1, "to": 2,
                   "disabled": "no"}}, "禁用参数非布尔"),
        ({"seq": 1, "cmd": "set_route", "args": {"waypoints": "x"}}, "路点非数组"),
    ]
    for payload, label in failures:
        try:
            uc.normalize_command(payload)
            check(f"{label} 被拒", False, "未抛 ValueError")
        except ValueError:
            check(f"{label} 被拒", True)

    clock = FakeClock(2000.0)
    poller = uc.CommandPoller(path, clock=clock)
    uc.write_command(path, {"seq": 2, "ts": 2000.0, "cmd": "pause"})
    first = poller.poll(2000.0)
    check("新 seq 被消费", first and first["seq"] == 2)
    check("同一 seq 不重复", poller.poll(2000.0) is None)
    uc.write_command(path, {"seq": 3, "ts": 1900.0, "cmd": "pause"})
    check("过期命令被丢弃", poller.poll(2000.0) is None)
    uc.write_command(path, {"seq": 4, "ts": 2000.0, "cmd": "resume"})
    check("更高 seq 重新生效", (poller.poll(2000.0) or {}).get("seq") == 4)


# ───────────────────────── 4b. 航点格式与边界 ─────────────────────────
def test_waypoints():
    print("\n【4b】set_route 航点格式（[x, band] / 旧整数）与边界")
    cmd = uc.normalize_command({
        "seq": 1, "cmd": "set_route",
        "args": {"enabled": True,
                 "waypoints": [[100, 1004], [200, None], 300]}})
    check("[x, band] 与旧整数写法都归一化",
          cmd["args"]["waypoints"] == [[100.0, 1004], [200.0, None],
                                       [300.0, None]], cmd["args"])
    check("enabled 原样保留", cmd["args"]["enabled"] is True)
    single = uc.normalize_command({"seq": 2, "cmd": "set_route",
                                   "args": {"waypoints": [[50]]}})
    check("[x] 单元素按不限层", single["args"]["waypoints"] == [[50.0, None]],
          single["args"])
    coerce = uc.normalize_command({"seq": 3, "cmd": "set_route",
                                   "args": {"waypoints": [[100.5, "7"]]}})
    check("x 收小数、band 收数字字符串",
          coerce["args"]["waypoints"] == [[100.5, 7]], coerce["args"])
    check("缺省 enabled=True", coerce["args"]["enabled"] is True)
    neg = uc.normalize_command({"seq": 4, "cmd": "set_route",
                                "args": {"waypoints": [], "index": -3}})
    check("index 负数归零", neg["args"]["index"] == 0, neg["args"])

    bad = [
        ({"waypoints": [[-1, None]]}, "x 为负"),
        ({"waypoints": [[100000, None]]}, "x 超上限"),
        ({"waypoints": [[10, -1]]}, "band 为负"),
        ({"waypoints": [[10, 100001]]}, "band 超上限"),
        ({"waypoints": [[10, 1.5]]}, "band 非整数"),
        ({"waypoints": [[10, True]]}, "band 是布尔"),
        ({"waypoints": [[True, None]]}, "x 是布尔"),
        ({"waypoints": [["abc", None]]}, "x 非数字"),
        ({"waypoints": [[1, 2, 3]]}, "三元素"),
        ({"waypoints": [[]]}, "空数组元素"),
        ({"waypoints": [[1, None]] * (uc.ROUTE_MAX_WAYPOINTS + 1)}, "数量超上限"),
    ]
    for args, label in bad:
        try:
            uc.normalize_command({"seq": 5, "cmd": "set_route", "args": args})
            check(f"航点{label}被拒", False, "未抛 ValueError")
        except ValueError:
            check(f"航点{label}被拒", True)

    limit = uc.normalize_command({
        "seq": 6, "cmd": "set_route",
        "args": {"waypoints": [[1, None]] * uc.ROUTE_MAX_WAYPOINTS}})
    check("恰好上限数量可用",
          len(limit["args"]["waypoints"]) == uc.ROUTE_MAX_WAYPOINTS)

    ocr_cmd = uc.normalize_command({
        "seq": 7, "cmd": "set_ocr_follow", "args": {"enabled": True}})
    check("set_ocr_follow 归一化 enabled",
          ocr_cmd["args"] == {"enabled": True}, ocr_cmd["args"])
    for bad_ocr in ({}, {"enabled": "yes"}, {"enabled": 1}):
        try:
            uc.normalize_command({"seq": 8, "cmd": "set_ocr_follow",
                                  "args": bad_ocr})
            check(f"set_ocr_follow 非法 {bad_ocr!r} 被拒", False, "未抛错")
        except ValueError:
            check(f"set_ocr_follow 非法 {bad_ocr!r} 被拒", True)


def test_route_wiring():
    print("\n【4c】set_route 接线：FSM 只有 apply_command 入口")
    from src.combat_fsm import CombatFSM
    check("CombatFSM 没有 set_route 方法（只能走 apply_command）",
          not hasattr(CombatFSM, "set_route"))
    check("CombatFSM 有 apply_command", callable(
        getattr(CombatFSM, "apply_command", None)))

    class ApplyOnlyFSM:
        def __init__(self):
            self.calls = []

        def apply_command(self, cmd, args):
            self.calls.append((cmd, args))
            return {"ok": True, "error": None}

    fsm = ApplyOnlyFSM()
    check("apply_route 回退 apply_command",
          uc.apply_route(fsm, [[150, None]], index=0, enabled=False)
          == (True, None)
          and fsm.calls == [("set_route",
                             {"waypoints": [[150, None]], "enabled": False})],
          fsm.calls)

    class FailingFSM:
        def apply_command(self, _cmd, _args):
            return {"ok": False, "error": "航点只在内存生效"}

    check("apply_route 透传失败原因",
          uc.apply_route(FailingFSM(), [[1, None]])[0] is False
          and "内存生效" in uc.apply_route(FailingFSM(), [[1, None]])[1])

    class SetterFSM:
        def __init__(self):
            self.got = None

        def set_route(self, waypoints, index=0, enabled=True):
            self.got = (waypoints, index, enabled)

        def apply_command(self, *_a, **_k):
            raise AssertionError("有 set_route 时不该走 apply_command")

    setter_fsm = SetterFSM()
    check("有 set_route 时优先直调",
          uc.apply_route(setter_fsm, [[1, 2]], index=3, enabled=True)
          == (True, None) and setter_fsm.got == ([[1, 2]], 3, True),
          setter_fsm.got)
    check("两个入口都没有时返回 (None, None)",
          uc.apply_route(uc.CommandRouter(fsm=FakeFSM()).fsm, []) == (None, None))

    router = uc.CommandRouter(fsm=ApplyOnlyFSM())
    ack = router.apply({"seq": 30, "ts": time.time(), "cmd": "set_route",
                        "args": {"waypoints": [[10, None]]}})
    check("路由缺省路径也回退 apply_command",
          ack["ok"] is True and router.fsm.calls, ack)

    # main.py 依赖 cv2/win32，Linux 沙箱无法 import；改读源码确认接线已换到
    # apply_route（分发逻辑在同包的 ui_command 里，可直接单测）。
    source = (ROOT / "src" / "main.py").read_text(encoding="utf-8")
    start = source.index("def _ui_set_route")
    body = source[start:source.index("def _poll_ui_command", start)]
    check("main._ui_set_route 调用 apply_route",
          "apply_route(self.fsm" in body, body[:200])
    check("main._ui_set_route 把 FSM 的 ok/error 带回 ack",
          "ok, error = apply_route" in body and "return ok, error" in body)


def test_router():
    print("\n【5】命令路由与 ack")
    fsm = FakeFSM()
    topo = fsm.topology
    calls = {"stop": 0, "ocr": []}
    router = uc.CommandRouter(
        fsm=fsm, topology=topo,
        stop=lambda _args: calls.__setitem__("stop", calls["stop"] + 1),
        set_route=None,
        set_ocr_follow=lambda args: (
            calls["ocr"].append(args) or (True, None)))

    ack = router.apply({"seq": 10, "ts": time.time(),
                        "cmd": "pause", "args": {}}, now=1.0)
    check("pause ack ok", ack["ok"] is True and ack["seq"] == 10, ack)
    check("pause 调用了 fsm.suspend", len(fsm.suspended) == 1)
    again = router.apply({"seq": 10, "ts": time.time(),
                          "cmd": "pause", "args": {}}, now=1.0)
    check("重复 seq 标记 duplicate", again.get("duplicate") is True, again)
    check("重复 seq 不再执行", len(fsm.suspended) == 1)

    ack = router.apply({"seq": 11, "ts": time.time(),
                        "cmd": "set_disabled",
                        "args": {"action": "ladder", "from": 1, "to": 2,
                                 "disabled": True}})
    check("set_disabled ack ok", ack["ok"] is True, ack)
    check("禁用边写入拓扑", ("ladder", 1, 2) in topo.disabled_edges)
    router.apply({"seq": 12, "ts": time.time(), "cmd": "set_disabled",
                  "args": {"action": "ladder", "from": 1, "to": 2,
                           "disabled": False}})
    check("解禁边写入拓扑", ("ladder", 1, 2) not in topo.disabled_edges)

    topo.edge_penalties[("ladder", 1, 2, 150)] = 5
    ack = router.apply({"seq": 13, "ts": time.time(),
                        "cmd": "clear_penalties", "args": {}})
    check("clear_penalties ack ok", ack["ok"] is True, ack)
    check("惩罚被清空", not topo.edge_penalties)

    ack = router.apply({"seq": 14, "ts": time.time(), "cmd": "set_route",
                        "args": {"waypoints": [1, 2, 3], "index": 1}})
    check("set_route 无 FSM 接口时落主循环状态", ack["ok"] is True
          and router.route_state()["waypoints"] == 3, ack)

    ack = router.apply({"seq": 15, "ts": time.time(), "cmd": "stop", "args": {}})
    check("stop 走注入的停机链路", ack["ok"] is True and calls["stop"] == 1, ack)
    ack = router.apply({"seq": 15, "ts": time.time(), "cmd": "stop", "args": {}})
    check("stop 重复 seq 不重复调用", calls["stop"] == 1, calls)

    ack = router.apply({"seq": 16, "ts": time.time(), "cmd": "set_ocr_follow",
                        "args": {"enabled": True}})
    check("set_ocr_follow 走注入处理器",
          ack["ok"] is True and calls["ocr"] == [{"enabled": True}],
          calls["ocr"])

    bare = uc.CommandRouter(fsm=FakeFSM())
    ack = bare.apply({"seq": 1, "ts": time.time(), "cmd": "stop", "args": {}})
    check("未接线 stop 明确失败", ack["ok"] is False and "停机" in ack["error"],
          ack)
    ack = bare.apply({"seq": 2, "ts": time.time(), "cmd": "set_ocr_follow",
                      "args": {"enabled": False}})
    check("未接线 set_ocr_follow 明确失败",
          ack["ok"] is False and "OCR" in ack["error"], ack)


# ───────────────────────── 6. HTTP 数据面 ─────────────────────────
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


def test_http():
    print("\n【6】HTTP：telemetry / command / topology / nav_state")
    topo_dir = TMP / "topologies"
    topo_dir.mkdir(parents=True, exist_ok=True)
    topo_path = topo_dir / "demo.json"
    topo_path.write_text(json.dumps({
        "map_name": "demo",
        "platforms": [
            {"platform_id": 1, "y_band": 1001, "x_min": 10, "x_max": 300},
            {"platform_id": 2, "y_band": 1004, "x_min": 20, "x_max": 280},
        ],
        "edges": [
            {"from": 1, "to": 2, "type": "ladder", "x": 150},
            {"from": 2, "to": 1, "type": "rope", "x": 160},
        ],
    }), encoding="utf-8")
    (topo_dir / "nav_state.json").write_text(json.dumps({
        "version": 1,
        "maps": {"demo": {"disabled_edges": [
            {"action": "ladder", "from": 1, "to": 2}]}},
    }), encoding="utf-8")
    # /api/maps 的样本：一张带展示名的可用图、一张示例图、一个坏 JSON
    (topo_dir / "forest.json").write_text(json.dumps({
        "map_name": "森林",
        "platforms": [
            {"platform_id": 1, "y_band": 1001, "x_min": 0, "x_max": 900},
        ],
        "edges": [],
    }), encoding="utf-8")
    (topo_dir / "sample.json").write_text(json.dumps({
        "map_name": "示例", "sample": True,
        "platforms": [
            {"platform_id": 1, "y_band": 0, "x_min": 0, "x_max": 100},
        ],
    }), encoding="utf-8")
    (topo_dir / "broken.json").write_text('{"platforms": [', encoding="utf-8")

    telemetry_path = TMP / "http" / "telemetry.json"
    command_path = TMP / "http" / "ui_command.json"
    supervisor = StubSupervisor()
    server = ControlServer(("127.0.0.1", 0), supervisor,
                           telemetry_path=telemetry_path,
                           command_path=command_path,
                           topology_dir=topo_dir)
    port = server.server_port
    thread = threading.Thread(target=server.serve_forever,
                              kwargs={"poll_interval": 0.02}, daemon=True)
    thread.start()
    try:
        status, raw, _ = http_request(port, "GET", "/api/telemetry")
        body = json.loads(raw.decode("utf-8"))
        check("缺失遥测 503", status == 503, status)
        check("503 是完整空壳", set(body) >= set(tm.empty_payload())
              and body["ok"] is False, sorted(body))
        check("空壳 state=standby", body["state"] == "standby", body["state"])

        writer = tm.TelemetryWriter(telemetry_path)
        payload = tm.build_payload(
            running=True, map_name="demo", map_id="demo",
            minimap={"valid": True, "point": (5, 6), "age": 0.1,
                     "band_key": 1001, "source": "minimap"},
            minimap_cost_ms=1.25, layer_band=1001,
            layer_source="minimap", topology=make_topology())
        writer.write(payload, force=True)
        raw_file = telemetry_path.read_bytes()
        status, raw, headers = http_request(port, "GET", "/api/telemetry")
        check("遥测 200", status == 200, status)
        check("文件原样返回", raw == raw_file)
        check("Content-Type 是 JSON",
              headers.get("Content-Type", "").startswith("application/json"))
        data = json.loads(raw.decode("utf-8"))
        check("遥测含 map/minimap/player",
              data["map"]["name"] == "demo" and data["minimap"]["cost_ms"] == 1.25
              and data["player"]["x"] == 5.0, data["map"])

        status, raw, _ = http_request(
            port, "POST", "/api/command",
            {"seq": 21, "ts": time.time(), "cmd": "pause", "args": {}})
        body = json.loads(raw.decode("utf-8"))
        check("POST /api/command 200", status == 200 and body["ok"], body)
        check("命令文件已原子写", command_path.exists())
        saved = json.loads(command_path.read_text(encoding="utf-8"))
        check("命令内容归一化", saved["cmd"] == "pause" and saved["seq"] == 21,
              saved)

        status, raw, _ = http_request(
            port, "POST", "/api/command",
            {"seq": 22, "ts": time.time(), "cmd": "reboot"})
        body = json.loads(raw.decode("utf-8"))
        check("未知命令 400", status == 400 and body["error"] == "bad_command",
              f"{status} {body}")

        status, raw, _ = http_request(
            port, "POST", "/api/command",
            {"seq": 23, "ts": time.time(), "cmd": "pause"},
            {"Origin": "http://evil.example"})
        body = json.loads(raw.decode("utf-8"))
        check("跨站命令 403", status == 403
              and body["error"] == "forbidden_origin", f"{status} {body}")

        status, raw, _ = http_request(port, "GET", "/api/topology?name=demo")
        body = json.loads(raw.decode("utf-8"))
        check("拓扑 200", status == 200 and body["ok"], status)
        edges = body["topology"]["edges"]
        check("拓扑边带 executable", all("executable" in e for e in edges),
              edges)
        check("rope 边 executable=False",
              any(e["type"] == "rope" and e["executable"] is False
                  for e in edges), edges)
        check("ladder 边 executable=True",
              any(e["type"] == "ladder" and e["executable"] is True
                  for e in edges), edges)
        check("画布坐标空间是 minimap", body["space"]["mode"] == "minimap"
              and body["space"]["y_offset"] == 1000, body["space"])
        check("x 轴是窗口像素、ROI 比例另存",
              body["space"]["width"] == 1366
              and body["space"]["roi_width"] > 0
              and body["space"]["bands"] == [1001, 1004], body["space"])

        status, raw, _ = http_request(port, "GET", "/api/topology")
        check("缺 name 400", status == 400, status)
        status, raw, _ = http_request(
            port, "GET", "/api/topology?name=..%2F..%2Fetc%2Fpasswd")
        check("非法拓扑名 404", status == 404, status)

        status, raw, _ = http_request(port, "GET", "/api/nav_state?name=demo")
        body = json.loads(raw.decode("utf-8"))
        check("nav_state 200", status == 200 and body["ok"], status)
        check("nav_state 返回禁用边",
              body["disabled"] == [{"action": "ladder", "from": 1, "to": 2}],
              body["disabled"])
        check("nav_state 容错无错误", body["errors"] == [], body["errors"])

        status, raw, _ = http_request(port, "GET", "/api/maps")
        body = json.loads(raw.decode("utf-8"))
        labels = {item["name"]: item["label"] for item in body.get("maps", [])}
        check("/api/maps 200", status == 200 and body["ok"] is True, status)
        check("只回可用地图（排除 sample / 坏 JSON）",
              sorted(labels) == ["demo", "forest"] and body["count"] == 2,
              labels)
        check("展示名取 map_name（缺失时退回索引键）",
              labels.get("forest") == "森林" and labels.get("demo") == "demo",
              labels)
        check("不可用拓扑写进 errors",
              any("sample" in e for e in body["errors"])
              and any("读取失败" in e for e in body["errors"]),
              body["errors"])
        check("dir 指向拓扑目录",
              str(body["dir"]).endswith("topologies"), body["dir"])

        status, raw, _ = http_request(port, "GET", "/")
        text = raw.decode("utf-8", errors="replace")
        check("GET / 是控制台", status == 200 and "AUTO-MAIN 控制台" in text,
              status)
        check("控制台含拓扑编辑器入口按钮",
              'href="/editor"' in text and "拓扑编辑器" in text)
        check("页面 4Hz 轮询常量", "POLL_MS = 250" in text)
        check("页面含四态按钮", all(x in text for x in
                                   ("恢复运行", "待命", "暂停", "急停")))
        check("页面引用 SVG 拓扑画布", 'id="topoSvg"' in text)
        check("待命按钮置灰并注明自动进入",
              'id="standbyBtn" disabled' in text
              and "无目标时系统自动进入待命" in text)
        check("待命不再重复发 pause", text.count('data-cmd="pause"') == 1,
              text.count('data-cmd="pause"'))
        check("切图下拉读 /api/maps",
              'id="mapSelect"' in text and '"/api/maps"' in text
              and 'switch_map", {name' in text)
        check("跟随 OCR 开关可操作并接线命令",
              'id="ocrFollow"' in text and "disabledPanel" not in text
              and "未实现" not in text
              and 'sendCommand("set_ocr_follow"' in text)
        check("航点编辑：增删改 + 保存走命令文件",
              all(x in text for x in ('id="wpAdd"', 'id="wpList"',
                                      'id="routeSave"', "collectWaypoints",
                                      'sendCommand("set_route"')))
        check("航点显示当前 index", 'id="routeIndex"' in text)
        check("惩罚表显示四元组并支持清空",
              'id="penaltyList"' in text and "walk_x" in text
              and 'sendCommand("clear_penalties"' in text)
        check("禁用边按拓扑边列表渲染",
              'id="disabledList"' in text and "renderEdgeToggles" in text
              and "topology.edges" in text)
        check("禁用边开关发 set_disabled",
              'sendCommand("set_disabled"' in text)
        check("不可执行边开关禁用且灰显",
              "box.disabled = !executable" in text and "不可执行" in text)
        check("命令 seq 单调（避免同毫秒撞号丢命令）",
              "lastSeq + 1" in text)
        check("航点脏标记防止刷新覆盖编辑",
              "routeDirty" in text and "maybeLoadRoute" in text)
        status, raw, _ = http_request(port, "GET", "/config")
        text = raw.decode("utf-8", errors="replace")
        check("GET /config 仍是配置面板", status == 200 and "AUTO-MAIN" in text,
              status)
        check("配置面板含返回控制台与拓扑编辑器入口",
              'href="/console"' in text and 'href="/editor"' in text)
        status, raw, _ = http_request(port, "GET", "/webui/../src/config.py")
        check("路径穿越仍被拒", status == 404, status)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


def main():
    print("=" * 62)
    print("第二步·控制台数据面自检（telemetry / command / HTTP / 页面）")
    print("=" * 62)
    test_schema()
    test_build_payload()
    test_atomic_and_read()
    test_commands()
    test_waypoints()
    test_route_wiring()
    test_router()
    test_http()
    print("-" * 62)
    total = PASS + FAIL
    print(f"通过 {PASS}，失败 {FAIL}（共 {total} 项检查）")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
