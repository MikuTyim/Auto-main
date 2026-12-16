#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""导航轨迹离线回放与 A/B 报告（第一步·离线支路）。

做什么：
  · 读一张拓扑 JSON 和一份 nav_trace JSONL，用 FakeClock 按 trace 时间推进；
  · 强制复用真实实现，不在本脚本里复制寻路/执行逻辑：
      MapTopology.plan() / PoseEstimator / MotionControl / StepExecutor；
    trace 里的 obs 喂给 PoseEstimator，step start/ok/timeout 驱动 StepExecutor，
    到达/超时以 trace 里的回执为准（回放的是真机现场，不是理想运动模型）；
  · 每段路径输出动作、起止、耗时、到达/超时、零惩罚与当前 Dijkstra 的规划
    结果、惩罚快照；
  · 汇总 A/B：零惩罚（边权恒 1，等价 BFS 的最少边数）vs 当前 Dijkstra
    （边权 = 1 + 失败惩罚）；两者都跳过 disabled 边；
  · 生成 proposal.json：按超时/到达统计，建议“禁用”或“加惩罚”的边实例 key。

用法：
  python -m tools.sim_nav --topology tools/fixtures/nav/topology_demo.json \
      --trace tools/fixtures/nav/trace_demo.jsonl --proposal proposal.json

  --disable action:from:to   额外拉黑一条边（可重复；仅本次回放内存态）
  --report report.json       把完整报告写成 JSON
  --json                     直接把完整报告打到 stdout

结果可重复：不使用随机数、不读当前时间、不改 trace 顺序；JSON 一律
sort_keys=True，proposal 按边 key 排序。
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src import config as cfg  # noqa: E402
from src.map_topology import (  # noqa: E402
    edge_disabled_key, edge_instance_key, load_topology,
)
from src.motion_control import MotionControl  # noqa: E402
from src.pose_estimator import PoseEstimator, PoseObservation  # noqa: E402
from src.step_executor import StepExecutor  # noqa: E402

SCHEMA_REPORT = "sim_nav.v1"
SCHEMA_PROPOSAL = "sim_nav.proposal.v1"


# ── 基础工具 ────────────────────────────────────────────────────────
class FakeClock:
    """可手动推进的时钟；所有真实组件共用同一个实例。"""

    def __init__(self, t=0.0):
        self.t = float(t)

    def __call__(self):
        return self.t

    def set(self, t):
        self.t = float(t)


def _finite(value):
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def _int_or_none(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _tuple_key(raw):
    """把 trace/nav_state 的 key 统一成 (action, from, to, walk_x)。"""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except Exception:                                        # noqa: BLE001
            return None
    if not isinstance(raw, (list, tuple)) or len(raw) < 4:
        return None
    try:
        action = str(raw[0] or "").strip().lower()
        from_id = int(raw[1])
        to_id = int(raw[2])
        walk_x = float(raw[3])
    except (TypeError, ValueError):
        return None
    if not action or not math.isfinite(walk_x):
        return None
    return (action, from_id, to_id, walk_x)


def _key_list(key):
    if key is None:
        return None
    return [str(key[0]), int(key[1]), int(key[2]), float(key[3])]


def _key_label(key):
    if key is None:
        return "?"
    return f"{key[0]}:{int(key[1])}->{int(key[2])}@{float(key[3]):g}"


def _round(value, digits=3):
    value = _finite(value)
    return None if value is None else round(value, digits)


# ── trace 读取 ──────────────────────────────────────────────────────
def read_trace(path):
    """读 JSONL；空行跳过，坏行跳过，返回按文件顺序排列的 dict 列表。"""
    if not path:
        return []
    records = []
    with open(str(path), "r", encoding="utf-8-sig") as fh:
        for line in fh:
            text = line.strip()
            if not text:
                continue
            try:
                item = json.loads(text)
            except Exception:                                    # noqa: BLE001
                continue
            if isinstance(item, dict):
                records.append(item)
    return records


# ── 假控制器 / 执行器 host（只承接真实组件的调用）──────────────────
class FakeController:
    """实现 StepExecutor/MotionControl 会用到的最小按键面，按键记进 events。"""

    def __init__(self, clock):
        self.clock = clock
        self.events = []
        self.held_dir = None
        self.last_jump_time = 0.0
        self.last_attack_time = 0.0
        self._down_started = None

    def set_direction(self, direction):
        self.held_dir = direction
        self.events.append(("dir", direction))

    def press_ladder(self):
        self.events.append(("ladder", None))

    def try_jump(self, now=0.0):
        self.last_jump_time = float(now)
        self.events.append(("jump", None))
        return True

    def down_jump_active(self):
        if self._down_started is None:
            return False
        # 与真实 controller 一样，下跳时序走完自动失效；回放不 sleep，
        # 所以按 FakeClock 判断，避免一次 start 之后永远“进行中”。
        return (float(self.clock()) - self._down_started
                < float(cfg.DOWN_JUMP_TOTAL_SEC))

    def start_down_jump(self, now=0.0):
        if self.down_jump_active():
            return False
        self._down_started = float(now)
        self.events.append(("downjump", None))
        return True

    def update_down_jump(self, now):
        self._down_started = None

    def release_all(self):
        self.set_direction(None)

    def reset_transients(self, now=0.0):
        self._down_started = None

    def attack_ready_in(self, now):
        return 999.0


class _StepHost:
    """StepExecutor 需要的 host 字段；_dash_hint 恒为空（回放不接位移技）。"""

    def __init__(self):
        self.reset()

    def reset(self):
        self._step_until = 0.0
        self._grabbed_step = False
        self._await_until = 0.0
        self._ladder_settle_until = float("-inf")
        self._patrol_dir = None

    def _dash_hint(self, now, player_x, target_x, direction):
        return ""


# ── 规划 A/B ────────────────────────────────────────────────────────
def plan_variants(topology, start_id, goal_id):
    """同一拓扑、同一禁用边集合，只切惩罚开关做两次真实 plan()。

    zero    = NAV_EDGE_PENALTY_ENABLED=False，边权恒 1，等价 BFS 最少边数；
    current = NAV_EDGE_PENALTY_ENABLED=True，边权 1+历史失败惩罚。
    开关在 finally 里还原，调用方/CLI 的配置不会被永久改掉。
    """
    result = {
        "start": None if start_id is None else int(start_id),
        "goal": None if goal_id is None else int(goal_id),
        "zero": [],
        "current": [],
    }
    if start_id is None or goal_id is None:
        return result
    old = bool(getattr(cfg, "NAV_EDGE_PENALTY_ENABLED", False))
    try:
        cfg.NAV_EDGE_PENALTY_ENABLED = False
        result["zero"] = topology.plan(start_id, goal_id)
        cfg.NAV_EDGE_PENALTY_ENABLED = True
        result["current"] = topology.plan(start_id, goal_id)
    finally:
        cfg.NAV_EDGE_PENALTY_ENABLED = old
    return result


def _plan_view(steps):
    return [{
        "action": str(step.get("action") or ""),
        "from": _int_or_none(step.get("from")),
        "to": _int_or_none(step.get("to")),
        "x": _round(step.get("x")),
    } for step in steps or ()]


def penalty_snapshot(topology):
    """惩罚表快照：{"ladder:1->3@650": 3}，按 key 排序保证可复现。"""
    items = []
    for key, value in (topology.edge_penalties or {}).items():
        items.append((_key_label(key), int(value)))
    items.sort(key=lambda item: item[0])
    return {label: value for label, value in items}


# ── 回放 ────────────────────────────────────────────────────────────
def _step_from_record(record, fallback_from):
    key = _tuple_key(record.get("key"))
    action = str(record.get("action") or "").strip().lower()
    to_id = _int_or_none(record.get("to"))
    if key is None:
        key = (action, fallback_from, to_id, 0.0)
    if not key[0]:
        key = (action, key[1], key[2], key[3])
    # StepExecutor 只读 action/x/to/key；x_min/x_max 只是保持与 as_step() 同构。
    return {
        "action": key[0],
        "x": float(key[3]),
        "x_min": 0.0,
        "x_max": 0.0,
        "to": key[2],
        "from": key[1],
        "key": key,
    }


def _obs_from_record(record):
    t = _finite(record.get("t"))
    x = _finite(record.get("x"))
    y = _finite(record.get("y"))
    source = str(record.get("source") or "")
    valid = bool(record.get("valid", x is not None and y is not None))
    return {
        "t": 0.0 if t is None else t,
        "x": x,
        "y": y,
        "band": _int_or_none(record.get("band")),
        "source": source,
        "valid": valid,
    }


def _node_id_for_obs(topology, obs):
    if not topology.active:
        return None
    node = topology.node_for(obs.get("band"), obs.get("y"), x=obs.get("x"))
    return None if node is None else int(node.platform_id)


def _finalize_segment(segment, now, result, topology):
    segment["end"] = float(now)
    segment["result"] = str(result)
    segment["penalty_after"] = penalty_snapshot(topology)
    segment["duration"] = _round(max(0.0, segment["end"] - segment["start"]))
    return {
        "index": int(segment["index"]),
        "action": str(segment["step"].get("action") or ""),
        "from": _int_or_none(segment["step"].get("from")),
        "to": _int_or_none(segment["step"].get("to")),
        "key": _key_list(segment["step"].get("key")),
        "start": _round(segment["start"]),
        "end": _round(segment["end"]),
        "duration": segment["duration"],
        "result": segment["result"],
        "plan_zero": {
            "edges": len(segment["plans"]["zero"]),
            "path": _plan_view(segment["plans"]["zero"]),
        },
        "plan_current": {
            "edges": len(segment["plans"]["current"]),
            "path": _plan_view(segment["plans"]["current"]),
        },
        "penalty_at_start": segment["penalty_at_start"],
        "penalty_after": segment["penalty_after"],
        "exec": {
            "frames": int(segment["frames"]),
            "first_action": segment["first_action"],
            "last_action": segment["last_action"],
            "controller_events": int(segment["controller_events"]),
        },
    }


def simulate(topology, records, *, topology_path="", trace_path=""):
    """按 trace 顺序回放；返回可直接 JSON 序列化的完整报告。

    回放会按 trace 的超时/到达回写惩罚表（这是 current Dijkstra 的输入），
    结束后把惩罚表还原成传入时的状态：同一份拓扑对象重复回放结果一致。
    """
    saved_penalties = dict(topology.edge_penalties or {})
    clock = FakeClock(0.0)
    controller = FakeController(clock)
    motion = MotionControl(controller, clock=clock)
    executor = StepExecutor(motion, clock=clock)
    pose = PoseEstimator(clock=clock, enabled=False)
    host = _StepHost()

    segments = []
    events = []
    counts = {"records": len(records or []), "obs": 0, "step": 0, "event": 0}
    current = None
    last_obs = {"t": None, "x": None, "y": None, "band": None,
                "source": "", "valid": False}
    last_px = None
    last_t = 0.0
    orphan_phases = 0

    def finish(now, result):
        nonlocal current
        if current is None:
            return
        # 统一在收尾时结算按键数：新段顶掉旧段、trace 结束、正常回执都走这里。
        current["controller_events"] = (
            len(controller.events) - current["events_at_start"])
        segments.append(_finalize_segment(current, now, result, topology))
        current = None

    for record in records or ():
        kind = str(record.get("kind") or "").strip().lower()
        t = _finite(record.get("t"))
        if t is None:
            t = last_t
        clock.set(t)
        last_t = t

        if kind == "obs":
            counts["obs"] += 1
            obs = _obs_from_record(record)
            obs["t"] = t
            state = pose.correct(PoseObservation(
                t=t, x=obs["x"], y=obs["y"], source=obs["source"],
                sigma=1.5, kind="detect"))
            pose.predict(t)
            last_obs = dict(obs)
            px = None
            if obs["valid"] and _finite(state.x) is not None:
                px = float(state.x)
            last_px = px
            if current is not None:
                text = executor.execute(
                    t, current["step"], px, host)
                current["frames"] += 1
                if current["first_action"] is None:
                    current["first_action"] = text
                current["last_action"] = text

        elif kind == "step":
            counts["step"] += 1
            phase = str(record.get("phase") or "").strip().lower()
            if phase == "start":
                if current is not None:
                    finish(t, "unterminated")
                fallback_from = _node_id_for_obs(topology, last_obs)
                step = _step_from_record(record, fallback_from)
                plans = plan_variants(topology, step.get("from"),
                                      step.get("to"))
                host.reset()
                current = {
                    "index": len(segments) + 1,
                    "step": step,
                    "start": t,
                    "plans": plans,
                    # 惩罚快照必须在执行这一段之前取：此时才是规划看到的代价表。
                    "penalty_at_start": penalty_snapshot(topology),
                    "frames": 0,
                    "first_action": None,
                    "last_action": None,
                    "events_at_start": len(controller.events),
                    "controller_events": 0,
                    "penalty_after": {},
                }
                text = executor.execute(t, step, last_px, host)
                current["frames"] = 1
                current["first_action"] = text
                current["last_action"] = text
            elif phase in ("ok", "timeout"):
                if current is None:
                    # 缺 start 的孤立回执（trace 被截断/人工拼接）不猜语义。
                    orphan_phases += 1
                    continue
                step = current["step"]
                if phase == "ok":
                    topology.relieve_step(step)
                    executor.note_arrived(step, t)
                    result = "arrived"
                else:
                    topology.penalize_step(step)
                    executor.note_failed(step, t, "step_timeout")
                    result = "timeout"
                finish(t, result)

        elif kind == "event":
            counts["event"] += 1
            name = str(record.get("name") or "").strip().lower()
            if name:
                events.append({"t": _round(t), "name": name})

    if current is not None:
        finish(last_t, "unterminated")

    report = _build_report(topology, segments, events, counts,
                           orphan_phases, topology_path, trace_path)
    # 模拟不改调用方状态：惩罚表恢复到进来时的样子，同一对象可重复回放。
    topology.edge_penalties.clear()
    topology.edge_penalties.update(saved_penalties)
    return report


def _build_report(topology, segments, events, counts, orphan_phases,
                  topology_path, trace_path):
    summary = {
        "segments": len(segments),
        "arrived": sum(1 for s in segments if s["result"] == "arrived"),
        "timeout": sum(1 for s in segments if s["result"] == "timeout"),
        "unterminated": sum(1 for s in segments
                            if s["result"] == "unterminated"),
        "unreachable": 0,
    }
    for seg in segments:
        if (seg["from"] is not None and seg["to"] is not None
                and seg["from"] != seg["to"]
                and not seg["plan_zero"]["edges"]
                and not seg["plan_current"]["edges"]):
            summary["unreachable"] += 1

    ab = {
        "zero_mode": "penalty_off_edge_count",
        "current_mode": "penalty_on_dijkstra",
        "compared": 0,
        "identical": 0,
        "differ": 0,
        "total_zero_edges": 0,
        "total_current_edges": 0,
        "zero_not_longer": True,
    }
    for seg in segments:
        if seg["from"] is None or seg["to"] is None:
            continue
        ab["compared"] += 1
        zero = seg["plan_zero"]
        cur = seg["plan_current"]
        ab["total_zero_edges"] += int(zero["edges"])
        ab["total_current_edges"] += int(cur["edges"])
        if zero["path"] == cur["path"]:
            ab["identical"] += 1
        else:
            ab["differ"] += 1
        if int(zero["edges"]) > int(cur["edges"]):
            ab["zero_not_longer"] = False
    ab["consistent"] = bool(ab["zero_not_longer"])

    proposal = build_proposal(segments, topology, topology_path)
    return {
        "schema": SCHEMA_REPORT,
        "topology": {
            "source": str(topology_path or topology.source or ""),
            "platforms": len(topology.platforms),
            "edges": len(topology.edges),
            "active": bool(topology.active),
            "errors": list(topology.errors),
            "disabled_edges": [
                [str(a), int(f), int(t)]
                for a, f, t in sorted(topology.disabled_edges)
            ],
        },
        "trace": {
            "source": str(trace_path or ""),
            "records": int(counts.get("records", 0)),
            "obs": int(counts.get("obs", 0)),
            "step": int(counts.get("step", 0)),
            "event": int(counts.get("event", 0)),
            "orphan_phases": int(orphan_phases),
        },
        "config": {
            "penalty_flag_at_end": bool(
                getattr(cfg, "NAV_EDGE_PENALTY_ENABLED", False)),
            "penalty_cap": int(getattr(cfg, "NAV_EDGE_PENALTY_CAP", 7)),
            "pose_estimator_enabled": False,
        },
        "segments": segments,
        "events": events,
        "summary": summary,
        "ab": ab,
        "proposal": proposal,
    }


# ── proposal.json ───────────────────────────────────────────────────
def build_proposal(segments, topology, topology_path=""):
    """按边实例统计超时/到达，给出禁用或加惩罚建议。"""
    known = {edge.instance_key() for edge in topology.edges}
    stats = {}
    for seg in segments or ():
        key = _tuple_key(seg.get("key"))
        if key is None:
            continue
        item = stats.setdefault(
            key, {"failures": 0, "successes": 0, "unterminated": 0})
        if seg.get("result") == "timeout":
            item["failures"] += 1
        elif seg.get("result") == "arrived":
            item["successes"] += 1
        else:
            item["unterminated"] += 1

    suggestions = []
    for key in sorted(stats, key=lambda k: (_key_label(k), k)):
        item = stats[key]
        if item["failures"] <= 0:
            continue
        instance = edge_instance_key(*key)
        is_known = instance in known
        disabled = edge_disabled_key(key[0], key[1], key[2]) in (
            topology.disabled_edges or set())
        if is_known and item["failures"] >= 2 and item["successes"] == 0:
            suggest = "disable"
            reason = (f"{item['failures']} 次超时且 0 次到达："
                      f"建议拉黑整条边，让规划走绕行")
        elif is_known:
            suggest = "penalize"
            reason = (f"{item['failures']} 次超时、{item['successes']} 次到达："
                      f"保留边但让 Dijkstra 按失败惩罚加价")
        else:
            suggest = "penalize"
            reason = "轨迹里出现但拓扑无对应边实例：先人工核对坐标再决定"
        suggestions.append({
            "key": _key_list(key),
            "action": str(key[0]),
            "from": int(key[1]),
            "to": int(key[2]),
            "walk_x": float(key[3]),
            "failures": int(item["failures"]),
            "successes": int(item["successes"]),
            "unterminated": int(item["unterminated"]),
            "known_edge": bool(is_known),
            "already_disabled": bool(disabled),
            "suggest": suggest,
            "reason": reason,
        })
    return {
        "schema": SCHEMA_PROPOSAL,
        "topology_source": str(topology_path or topology.source or ""),
        "suggestions": suggestions,
    }


# ── 拓扑准备 / 输出 ─────────────────────────────────────────────────
def parse_disable(spec):
    """把 action:from:to 解析成三元组；格式错误抛 ValueError。"""
    text = str(spec or "").strip().replace("->", ":")
    parts = [p for p in text.split(":") if p != ""]
    if len(parts) != 3:
        raise ValueError(f"禁用边格式应为 action:from:to，实际 {spec!r}")
    return str(parts[0]).lower(), int(parts[1]), int(parts[2])


def prepare_topology(path, disabled=()):
    """加载拓扑并冻结 sidecar，保证一次回放内禁用边不变。"""
    topology = load_topology(path=path)
    # attach_nav_state 已经在 load 时读过一次；回放中途不能再热重载，
    # 否则外部编辑 nav_state.json 会让同一份 trace 跑出不同结果。
    topology._nav_file = None
    for spec in disabled or ():
        action, from_id, to_id = parse_disable(spec)
        topology.disable_edge(action, from_id, to_id, persist=False)
    return topology


def _compact_penalty(snapshot, limit=3):
    items = list((snapshot or {}).items())
    if not items:
        return "{}"
    text = ", ".join(f"{k}={v}" for k, v in items[:limit])
    if len(items) > limit:
        text += f", ...(+{len(items) - limit})"
    return "{" + text + "}"


def format_text(report):
    topo = report["topology"]
    trace = report["trace"]
    ab = report["ab"]
    summary = report["summary"]
    lines = []
    lines.append(f"拓扑：{topo['source']}")
    lines.append(f"  平台 {topo['platforms']} / 边 {topo['edges']} / "
                 f"禁用 {len(topo['disabled_edges'])} / "
                 f"active={topo['active']}")
    if topo["errors"]:
        lines.append("  拓扑告警：" + "；".join(topo["errors"][:3]))
    lines.append(f"trace：{trace['source']}")
    lines.append(f"  记录 {trace['records']}（obs {trace['obs']} / "
                 f"step {trace['step']} / event {trace['event']}；"
                 f"孤立回执 {trace['orphan_phases']}）")
    lines.append("")
    lines.append("段#  动作    起止       耗时    结果        零惩罚  当前  惩罚快照")
    for seg in report["segments"]:
        action = f"{seg['action']:<6}"
        span = f"{seg['from']}->{seg['to']}"
        lines.append(
            f"{seg['index']:>3}  {action} {span:<8} "
            f"{seg['duration'] if seg['duration'] is not None else 0:>6.2f}s  "
            f"{seg['result']:<10}  {seg['plan_zero']['edges']:>4}  "
            f"{seg['plan_current']['edges']:>4}  "
            f"{_compact_penalty(seg['penalty_after'])}")
    lines.append("")
    lines.append(
        f"A/B：比较 {ab['compared']} 段，一致 {ab['identical']}，"
        f"不同 {ab['differ']}；零惩罚总边数 {ab['total_zero_edges']} / "
        f"当前 {ab['total_current_edges']}；一致={ab['consistent']}")
    lines.append(
        f"汇总：到达 {summary['arrived']} / 超时 {summary['timeout']} / "
        f"未完成 {summary['unterminated']} / 不可达 {summary['unreachable']}")
    suggestions = report["proposal"]["suggestions"]
    if suggestions:
        lines.append("建议：")
        for item in suggestions:
            lines.append(
                f"  {item['suggest']:<8} {_key_label(tuple(item['key']))}  "
                f"失败 {item['failures']} / 到达 {item['successes']}")
    else:
        lines.append("建议：无（没有出现超时边实例）")
    return "\n".join(lines)


def write_json(path, payload):
    directory = os.path.dirname(os.path.abspath(str(path)))
    if directory:
        os.makedirs(directory, exist_ok=True)
    with open(str(path), "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2, sort_keys=True)
        fh.write("\n")
    return str(path)


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="导航轨迹离线回放与 A/B 报告（不启动游戏）")
    parser.add_argument("--topology", required=True,
                        help="拓扑 JSON 路径（map_topology schema）")
    parser.add_argument("--trace", required=True,
                        help="nav_trace JSONL 路径（可为空文件）")
    parser.add_argument("--proposal", default="proposal.json",
                        help="proposal.json 输出路径（默认 ./proposal.json）")
    parser.add_argument("--report", default="",
                        help="完整 JSON 报告输出路径（可选）")
    parser.add_argument("--disable", action="append", default=[],
                        metavar="ACTION:FROM:TO",
                        help="额外拉黑一条边，可重复（仅本次回放内存态）")
    parser.add_argument("--json", action="store_true",
                        help="stdout 输出完整 JSON 而不是文本表")
    args = parser.parse_args(argv)

    try:
        topology = prepare_topology(args.topology, args.disable)
        records = read_trace(args.trace)
    except (OSError, ValueError) as e:
        print(f"sim_nav: {e}", file=sys.stderr)
        return 2

    report = simulate(topology, records, topology_path=args.topology,
                      trace_path=args.trace)
    proposal_path = write_json(args.proposal, report["proposal"])
    if args.report:
        write_json(args.report, report)

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True))
    else:
        print(format_text(report))
        print(f"proposal：{os.path.abspath(proposal_path)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
