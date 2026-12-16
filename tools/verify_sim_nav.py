#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""离线支路自检：nav_trace schema / sim_nav 回放 / A-B / proposal。

覆盖：
  · nav_trace：未设 NAV_TRACE_PATH 时零写入；三种 kind 的字段与顺序；
    未知事件/非法 phase 忽略；写失败只告警一次且不抛异常；
  · sim_nav 空 trace：不崩、段为空、proposal 为空；
  · 回放：真实 StepExecutor/MotionControl/PoseEstimator 跑完 demo trace，
    逐段动作/耗时/到达/超时/惩罚快照正确；
  · 不可达：plan 两种模式都返回 0 段，报告 summary.unreachable=1；
  · 禁用边：注入后零惩罚与当前规划都绕行，不再出现被拉黑的 1->3；
  · 惩罚生效：同一对平台直连被罚到 3 后，current 改走两段绕行；
  · A/B：零惩罚路径边数不大于 current，且与“边数最短”的期望一致；
  · proposal：超时两次且从未到达的已知边建议 disable，失败过但成功过的
    边建议 penalize；
  · 结果可重复：同一拓扑对象连续回放两次，报告 JSON 完全一致；
  · CLI：python -m tools.sim_nav 能输出 JSON 并写出 proposal.json。

跑法：python -m tools.verify_sim_nav
退出码：0=全部通过；1=有失败。
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src import nav_trace  # noqa: E402
from tools import sim_nav  # noqa: E402

PASS = 0
FAIL = 0
FIXTURES = ROOT / "tools" / "fixtures" / "nav"
DEMO_TOPOLOGY = FIXTURES / "topology_demo.json"
DEMO_TRACE = FIXTURES / "trace_demo.jsonl"
EMPTY_TRACE = FIXTURES / "trace_empty.jsonl"
UNREACHABLE_TRACE = FIXTURES / "trace_unreachable.jsonl"


def check(name, cond, actual=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  [OK]   {name}")
        return True
    FAIL += 1
    print(f"  [FAIL] {name}")
    if actual != "":
        print(f"         实际: {actual}")
    return False


class _CountHandler(logging.Handler):
    def __init__(self):
        super().__init__()
        self.records = []

    def emit(self, record):
        self.records.append(record)


def _demo_topology(disabled=()):
    return sim_nav.prepare_topology(str(DEMO_TOPOLOGY), disabled)


def _replay(trace=DEMO_TRACE, topology=None, disabled=()):
    topo = topology if topology is not None else _demo_topology(disabled)
    records = sim_nav.read_trace(str(trace))
    return sim_nav.simulate(topo, records, topology_path=str(DEMO_TOPOLOGY),
                            trace_path=str(trace)), topo


def _restore_env(old):
    if old is None:
        os.environ.pop(nav_trace.ENV_PATH, None)
    else:
        os.environ[nav_trace.ENV_PATH] = old
    nav_trace.reset()


def test_nav_trace_schema(tmpdir):
    print("\n【1】nav_trace：默认关闭 / 三种 schema / 非法值忽略")
    old = os.environ.get(nav_trace.ENV_PATH)
    os.environ.pop(nav_trace.ENV_PATH, None)
    nav_trace.reset()
    try:
        check("未设置 NAV_TRACE_PATH 时关闭", nav_trace.enabled() is False)
        check("关闭时 observe 是 no-op 且返回 False",
              nav_trace.observe(0.0, 1.0, 2.0, 0, "screen", True) is False)
        check("关闭时不会创建 trace 文件",
              not any(Path(tmpdir).glob("*.jsonl")))

        path = Path(tmpdir) / "nav.jsonl"
        os.environ[nav_trace.ENV_PATH] = str(path)
        nav_trace.reset()
        check("设置 NAV_TRACE_PATH 后启用", nav_trace.enabled() is True)
        check("obs 写入成功",
              nav_trace.observe(1.25, 10.0, 20.0, 1001, "minimap", True))
        check("step 写入成功",
              nav_trace.step(1.5, "ladder", 2,
                             ("ladder", 1, 2, 640.4), "start"))
        check("event 写入成功", nav_trace.event(1.75, "climb_start"))
        check("未知事件名被忽略",
              nav_trace.event(1.8, "dance") is False)
        check("非法 phase 被忽略",
              nav_trace.step(1.9, "ladder", 2,
                             ("ladder", 1, 2, 640), "finish") is False)
        nav_trace.close()

        lines = [json.loads(line) for line in
                 path.read_text(encoding="utf-8").splitlines() if line.strip()]
        check("关闭时非法值不落盘：只写 3 行", len(lines) == 3, len(lines))
        check("obs 字段与 schema 完全一致",
              set(lines[0]) == {"kind", "t", "x", "y", "band",
                                "source", "valid"}, lines[0])
        check("step 字段与 schema 完全一致",
              set(lines[1]) == {"kind", "t", "action", "to",
                                "key", "phase"}, lines[1])
        check("event 字段与 schema 完全一致",
              set(lines[2]) == {"kind", "t", "name"}, lines[2])
        check("step.key 是 4 元数组且 walk_x 四舍五入",
              lines[1]["key"] == ["ladder", 1, 2, 640], lines[1])
        check("obs.valid/source/band 原样写入",
              lines[0]["valid"] is True and lines[0]["source"] == "minimap"
              and lines[0]["band"] == 1001, lines[0])
    finally:
        _restore_env(old)

    print("\n【2】nav_trace：写入失败只告警一次、不抛异常")
    old = os.environ.get(nav_trace.ENV_PATH)
    bad_dir = Path(tmpdir) / "not_a_file"
    bad_dir.mkdir()
    handler = _CountHandler()
    logger = logging.getLogger("auto-maple.nav_trace")
    logger.addHandler(handler)
    os.environ[nav_trace.ENV_PATH] = str(bad_dir)
    nav_trace.reset()
    try:
        results = [nav_trace.observe(float(i), 0.0, 0.0, 0, "screen", True)
                   for i in range(3)]
        check("路径不可写时不抛异常且后续静默",
              results == [False, False, False], results)
        check("写入失败只告警一次", len(handler.records) == 1,
              [r.getMessage() for r in handler.records])
    finally:
        logger.removeHandler(handler)
        _restore_env(old)


def test_empty_trace():
    print("\n【3】空 trace：回放不崩、报告为空")
    report, _topo = _replay(EMPTY_TRACE)
    check("空 trace 的 records=0", report["trace"]["records"] == 0,
          report["trace"])
    check("空 trace 没有段", report["segments"] == [], report["segments"])
    check("空 trace 汇总全 0",
          report["summary"] == {"segments": 0, "arrived": 0, "timeout": 0,
                                "unterminated": 0, "unreachable": 0},
          report["summary"])
    check("空 trace 的 proposal 为空",
          report["proposal"]["suggestions"] == [],
          report["proposal"])


def test_demo_replay():
    print("\n【4】demo 回放：动作/耗时/到达/超时/惩罚快照")
    report, _topo = _replay()
    segs = report["segments"]
    check("demo 共 5 段", len(segs) == 5, len(segs))
    check("到达/超时序列正确",
          [s["result"] for s in segs] ==
          ["timeout", "timeout", "arrived", "arrived", "arrived"],
          [s["result"] for s in segs])
    check("耗时按 trace 时间戳计算",
          [s["duration"] for s in segs] == [0.8, 0.8, 0.8, 0.6, 0.6],
          [s["duration"] for s in segs])
    check("段动作与起止平台正确",
          [(s["action"], s["from"], s["to"]) for s in segs] ==
          [("ladder", 1, 3), ("ladder", 1, 3), ("ladder", 1, 3),
           ("ladder", 1, 2), ("ladder", 2, 3)],
          [(s["action"], s["from"], s["to"]) for s in segs])
    check("第一次超时后惩罚快照=1",
          segs[0]["penalty_after"] == {"ladder:1->3@650": 1},
          segs[0]["penalty_after"])
    check("第二次超时后惩罚快照=3（2^n-1）",
          segs[1]["penalty_after"] == {"ladder:1->3@650": 3},
          segs[1]["penalty_after"])
    check("到达后惩罚减 1（3→2）",
          segs[2]["penalty_after"] == {"ladder:1->3@650": 2},
          segs[2]["penalty_after"])
    check("第三段规划时惩罚已是 3",
          segs[2]["penalty_at_start"] == {"ladder:1->3@650": 3},
          segs[2]["penalty_at_start"])
    check("零惩罚直连 1 段，当前 Dijkstra 绕行 2 段",
          segs[2]["plan_zero"]["edges"] == 1
          and segs[2]["plan_current"]["edges"] == 2,
          (segs[2]["plan_zero"], segs[2]["plan_current"]))
    check("current 绕行路径为 1->2->3",
          [(p["action"], p["from"], p["to"])
           for p in segs[2]["plan_current"]["path"]] ==
          [("ladder", 1, 2), ("ladder", 2, 3)],
          segs[2]["plan_current"]["path"])
    check("每段都实际跑了真实 StepExecutor",
          all(s["exec"]["frames"] > 0 for s in segs),
          [s["exec"]["frames"] for s in segs])
    check("执行动作文本来自 step_executor",
          all("换台" in (s["exec"]["last_action"] or "") for s in segs),
          [s["exec"]["last_action"] for s in segs])
    check("到达段按接近容差按过抓梯键",
          segs[2]["exec"]["controller_events"] >= 1,
          segs[2]["exec"])

    sugs = report["proposal"]["suggestions"]
    check("proposal 只针对超时边实例",
          len(sugs) == 1 and sugs[0]["key"] == ["ladder", 1, 3, 650], sugs)
    check("proposal 统计失败 2 / 到达 1",
          sugs and sugs[0]["failures"] == 2 and sugs[0]["successes"] == 1,
          sugs)
    check("失败过但成功过的已知边建议 penalize",
          sugs and sugs[0]["suggest"] == "penalize", sugs)


def test_ab_report():
    print("\n【5】A/B：零惩罚（BFS 等价）vs 当前 Dijkstra")
    report, _topo = _replay()
    ab = report["ab"]
    check("A/B 比较全部 5 段", ab["compared"] == 5, ab)
    check("4 段一致、1 段因惩罚改道", ab["identical"] == 4 and
          ab["differ"] == 1, ab)
    check("零惩罚总边数 5 / 当前 6",
          ab["total_zero_edges"] == 5 and ab["total_current_edges"] == 6, ab)
    check("零惩罚路径边数恒不大于当前", ab["zero_not_longer"] is True, ab)
    zeros = [s["plan_zero"]["edges"] for s in report["segments"]]
    check("零惩罚每段都是最少边数（本夹具均为 1）",
          zeros == [1, 1, 1, 1, 1], zeros)


def test_unreachable():
    print("\n【6】不可达：两种规划都为空，报告标 unreachable")
    report, _topo = _replay(UNREACHABLE_TRACE)
    seg = report["segments"][0]
    check("段仍按 trace 记为超时", seg["result"] == "timeout", seg)
    check("零惩罚规划为空", seg["plan_zero"]["edges"] == 0, seg)
    check("当前规划为空", seg["plan_current"]["edges"] == 0, seg)
    check("summary.unreachable=1", report["summary"]["unreachable"] == 1,
          report["summary"])
    check("不可达段也进入 proposal（未知边实例待人工核对）",
          report["proposal"]["suggestions"][0]["known_edge"] is False,
          report["proposal"])


def test_disabled_edges():
    print("\n【7】禁用边：两种规划都绕行，不出现被拉黑的边")
    topo = _demo_topology()
    topo.disable_edge("ladder", 1, 3, persist=False)
    report, _ = _replay(topology=topo)
    used = []
    for seg in report["segments"]:
        for mode in ("plan_zero", "plan_current"):
            used.extend([(p["action"], p["from"], p["to"])
                         for p in seg[mode]["path"]])
    check("被禁用的 ladder 1->3 不再出现在任何规划里",
          ("ladder", 1, 3) not in used, used)
    check("零惩罚改走 1->2->3",
          report["segments"][0]["plan_zero"]["edges"] == 2,
          report["segments"][0]["plan_zero"])
    check("当前规划同样绕行 2 段",
          report["segments"][0]["plan_current"]["edges"] == 2,
          report["segments"][0]["plan_current"])
    check("报告记录 disabled_edges",
          report["topology"]["disabled_edges"] == [["ladder", 1, 3]],
          report["topology"]["disabled_edges"])


def test_penalty_effect():
    print("\n【8】惩罚生效：直连被罚到 3 后 current 改走绕行")
    topo = _demo_topology()
    first = sim_nav.plan_variants(topo, 1, 3)
    check("无惩罚时零惩罚/当前都是直连 1 段",
          len(first["zero"]) == 1 and len(first["current"]) == 1,
          (first["zero"], first["current"]))
    step = first["zero"][0]
    check("直接惩罚同一段两次",
          topo.penalize_step(step) == 1 and topo.penalize_step(step) == 3,
          topo.edge_penalties)
    second = sim_nav.plan_variants(topo, 1, 3)
    check("零惩罚仍是 1 段（BFS 等价）", len(second["zero"]) == 1,
          second["zero"])
    check("当前 Dijkstra 改为两段绕行", len(second["current"]) == 2,
          second["current"])
    check("绕行路径不含被罚边",
          all(p["to"] != 3 or p["action"] != "ladder"
              for p in second["current"][:1]),
          second["current"])
    topo.clear_edge_penalties()
    check("清空后恢复直连",
          len(sim_nav.plan_variants(topo, 1, 3)["current"]) == 1)


def test_proposal_disable():
    print("\n【9】proposal：零到达的反复超时边建议 disable")
    topo = _demo_topology()
    segments = [
        {"key": ["ladder", 1, 2, 400], "result": "timeout"},
        {"key": ["ladder", 1, 2, 400], "result": "timeout"},
    ]
    proposal = sim_nav.build_proposal(segments, topo)
    item = proposal["suggestions"][0]
    check("已知边、2 次超时、0 到达 → disable",
          item["known_edge"] is True and item["suggest"] == "disable",
          item)
    check("建议里保留边实例 key 与计数",
          item["key"] == ["ladder", 1, 2, 400]
          and item["failures"] == 2 and item["successes"] == 0, item)


def test_repeatable():
    print("\n【10】结果可重复：同一拓扑对象连续回放两次报告一致")
    topo = _demo_topology()
    first, _ = _replay(topology=topo)
    second, _ = _replay(topology=topo)
    check("两次报告 JSON 完全一致",
          json.dumps(first, ensure_ascii=False, sort_keys=True) ==
          json.dumps(second, ensure_ascii=False, sort_keys=True))
    check("回放不污染调用方惩罚表", topo.edge_penalties == {},
          topo.edge_penalties)


def test_cli(tmpdir):
    print("\n【11】CLI：--json + proposal.json")
    proposal_path = Path(tmpdir) / "proposal.json"
    cmd = [sys.executable, "-m", "tools.sim_nav",
           "--topology", str(DEMO_TOPOLOGY),
           "--trace", str(DEMO_TRACE),
           "--proposal", str(proposal_path),
           "--json"]
    proc = subprocess.run(cmd, cwd=str(ROOT), capture_output=True,
                          text=True, timeout=60)
    check("CLI 退出码 0", proc.returncode == 0, proc.stderr[-500:])
    try:
        report = json.loads(proc.stdout)
    except Exception as e:                                       # noqa: BLE001
        report = {}
        check("CLI stdout 是合法 JSON", False, e)
    else:
        check("CLI stdout 是合法 JSON", True)
    check("CLI 报告 schema 正确",
          report.get("schema") == sim_nav.SCHEMA_REPORT, report.get("schema"))
    check("CLI 写出 proposal.json", proposal_path.is_file(),
          proposal_path)
    if proposal_path.is_file():
        payload = json.loads(proposal_path.read_text(encoding="utf-8"))
        check("proposal.json schema 正确",
              payload.get("schema") == sim_nav.SCHEMA_PROPOSAL,
              payload.get("schema"))


def main():
    print("=" * 60)
    print("离线支路自检（nav_trace 录制 / sim_nav 回放 / A-B / proposal）")
    directory = tempfile.mkdtemp(prefix="verify_sim_nav_")
    try:
        test_nav_trace_schema(directory)
        test_empty_trace()
        test_demo_replay()
        test_ab_report()
        test_unreachable()
        test_disabled_edges()
        test_penalty_effect()
        test_proposal_disable()
        test_repeatable()
        test_cli(directory)
    finally:
        import shutil
        shutil.rmtree(directory, ignore_errors=True)
    print("-" * 60)
    print(f"通过 {PASS}，失败 {FAIL}（共 {PASS + FAIL} 项检查）")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
