"""
真机联调诊断（第七阶段，--diagnose）。

输出的都是“上号核对第六阶段待验项”需要的字段，纯函数拼接、不做 IO，方便离线
单测：

  · layer_source / y_band：小地图分层是否真的生效，还是回退到了屏幕带号；
  · 梯子识别与拓扑匹配：YOLO 看到的 Ladder 有没有落在拓扑梯子点附近；
  · override 监听状态：信号源/地址/是否接管/是否失联；
  · 录制热键是否捕获成功、已经录了多少点；
  · 驱动后端、帧率、HP/MP、帧签名差（校准 SCREEN_DIFF_THRESHOLD 用）；
  · 过图自动识图（第八阶段）：是否在过图判定中、候选地图与分数、当前拓扑来源。

注意：这里不会假装知道“监听端口”——HTTP/TCP 模式是客户端轮询/连接，没有本地
监听端口，所以打印的是目标地址；文件模式打印信号文件是否存在。
"""

from __future__ import annotations

import os

from . import config as cfg


def _fmt_point(point):
    if point is None:
        return "none"
    try:
        return f"({float(point[0]):.0f},{float(point[1]):.0f})"
    except Exception:                                            # noqa: BLE001
        return str(point)


def minimap_log_text(minimap):
    """小地图可信度文本：fresh/stale/age（[标定] 日志与诊断行共用）。"""
    minimap = minimap or {}
    age = minimap.get("age")
    return "fresh=%s stale=%s age=%s" % (
        bool(minimap.get("fresh")), bool(minimap.get("stale")),
        "n/a" if age is None else "%.1fs" % float(age))


def player_detect_text(dets, pick="none"):
    """感知分级文本（[状态] 与 HUD 共用）：players raw/kept 与选点结果。

    raw/kept 不等 → 置信度过滤问题；相等但 sel=drop → select_player 选点问题；
    sel=none → 本帧根本没有 Player 框（召回问题）；sel=carry → 沿用上一帧位置。
    """
    raw = int(getattr(dets, "player_raw", 0) or 0)
    kept = len(getattr(dets, "players", ()) or ())
    return "players raw/kept %d/%d sel=%s" % (raw, kept, pick or "none")


def _minimap_state(minimap):
    minimap = minimap or {}
    if minimap.get("valid"):
        text = "ok"
    elif minimap.get("error"):
        text = str(minimap["error"])
    else:
        text = "invalid"
    return "%s %s %s" % (text, _fmt_point(minimap.get("point")),
                         minimap_log_text(minimap))


def _ladder_match(ladders, topology):
    """返回 (总数, 匹配数, 拓扑梯子 x 列表)。"""
    edges = getattr(topology, "edges", ()) or ()
    xs = []
    for edge in edges:
        if getattr(edge, "action", "") == "ladder":
            x = getattr(edge, "x", None)
            if x is not None:
                xs.append(float(x))
    tolerance = float(cfg.LADDER_APPROACH_TOLERANCE)
    matched = 0
    for ladder in ladders or ():
        center = getattr(ladder, "center", None)
        if center is None:
            continue
        if any(abs(float(center[0]) - x) <= tolerance for x in xs):
            matched += 1
    return len(ladders or ()), matched, xs


def frame_age_text(dets, decision_ts=None):
    """固定格式打印一帧「采集→检测→决策」的年龄（毫秒）。

    格式固定为（CI/日志解析按这个正则）：
        帧龄 cap_det=..ms det_dec=..ms total=..ms id=.. same=0/1
    cap_det = 采集→检测完成；det_dec = 检测完成→决策；total = 采集→决策。
    所有时间都是 perf_counter 口径；缺元数据时打印 0.0，不猜。
    """
    cap_ts = float(getattr(dets, "capture_ts", 0.0) or 0.0)
    det_ts = float(getattr(dets, "detect_ts", 0.0) or 0.0)
    if decision_ts is None:
        now = det_ts or cap_ts
    else:
        now = float(decision_ts)
    cap_det = (max(0.0, det_ts - cap_ts) * 1000.0
               if (cap_ts and det_ts) else 0.0)
    det_dec = max(0.0, now - det_ts) * 1000.0 if det_ts else 0.0
    total = max(0.0, now - cap_ts) * 1000.0 if cap_ts else 0.0
    return ("帧龄 cap_det=%.1fms det_dec=%.1fms total=%.1fms id=%d same=%d" % (
        cap_det, det_dec, total,
        int(getattr(dets, "frame_id", 0) or 0),
        1 if getattr(dets, "same_frame", False) else 0))


def _map_switch_line(map_switch):
    """第八阶段：过图自动识图的状态行。

    输出“是否在过图判定中 / 已识别到什么 / 候选与分数 / 指纹库覆盖”，
    上号时按这一行就能判断 MAP_STABLE_SEC、MAP_FP_MIN_SCORE 是否合适。
    """
    info = map_switch or {}
    candidates = info.get("candidates") or []
    text = ",".join(f"{name}:{float(score):.2f}"
                    for name, score in candidates[:3])
    return ("[诊断] map switch enabled=%s state=%s 过图判定中=%s stable=%.1fs "
            "recognized=%s score=%.2f src=%s fp=%s/%s blocked=%s "
            "candidates=[%s] reason=%s" % (
                bool(info.get("enabled", False)),
                info.get("state", "idle"),
                "yes" if info.get("changed") else "no",
                float(info.get("stable_for", 0.0) or 0.0),
                info.get("name", "") or "none",
                float(info.get("score", 0.0) or 0.0),
                info.get("source", "manual") or "manual",
                info.get("fingerprints", 0), info.get("maps", 0),
                info.get("blocked", "") or "none",
                text, info.get("reason", "") or "none"))


def _layer_hit(topology, layer_band, feet_y, x):
    """layer key 命中的平台 id；没拓扑/没命中返回 "none"。

    单独打印是为了让“y_band 填错”一眼可见：band 有值但 hit=none 说明运行时
    layer key 与拓扑节点对不上，此时防掉台/换台都不会真正生效。
    """
    if topology is None or not getattr(topology, "active", False):
        return "none"
    try:
        fy = None if feet_y in (None, "", "none") else float(feet_y)
    except (TypeError, ValueError):
        fy = None
    try:
        px = None if x is None else float(x)
    except (TypeError, ValueError):
        px = None
    node = topology.node_for(layer_band, fy, x=px)
    return "none" if node is None else str(node.platform_id)


def build_diagnose_lines(layer_source="screen", layer_band=None, minimap=None,
                         ladders=(), topology=None, topology_name="",
                         override=None, record=None, extra=None,
                         map_switch=None, frame=None, decision_ts=None):
    """拼诊断日志；所有参数都可缺失，函数本身不抛异常。"""
    extra = extra or {}
    lines = []
    lines.append("[诊断] layer source=%s band=%s layer_hit=%s | minimap %s | "
                 "feet_y=%s" % (
                     layer_source, layer_band,
                     _layer_hit(topology, layer_band, extra.get("feet_y"),
                                extra.get("x")),
                     _minimap_state(minimap),
                     extra.get("feet_y", "none")))

    total, matched, xs = _ladder_match(ladders, topology)
    lines.append("[诊断] ladders=%d matched=%d/%d topology_x=%s tol=%.0f" % (
        total, matched, total,
        "[" + ",".join(f"{x:.0f}" for x in xs) + "]" if xs else "[]",
        float(cfg.LADDER_APPROACH_TOLERANCE)))

    lines.append("[诊断] topology name=%s nodes=%d edges=%d active=%s errors=%d" % (
        topology_name or getattr(topology, "source", "") or "none",
        len(getattr(topology, "platforms", ()) or ()),
        len(getattr(topology, "edges", ()) or ()),
        bool(getattr(topology, "active", False)),
        len(getattr(topology, "errors", ()) or ())))

    override = override or {}
    target = str(override.get("target", "") or "")
    if target and override.get("source") == "file":
        target = f"{target} exists={os.path.isfile(target)}"
    lines.append("[诊断] override source=%s enabled=%s active=%s stale=%s "
                 "target=%s error=%s" % (
                     override.get("source", "none"),
                     bool(override.get("enabled", False)),
                     bool(override.get("active", False)),
                     bool(override.get("stale", False)),
                     target or "none",
                     override.get("error", "") or "none"))

    record = record or {}
    lines.append("[诊断] record hotkeys=%s samples=%s platforms=%s edges=%s "
                 "pending=%s exported=%s" % (
                     "on" if record.get("hotkey") else "off",
                     record.get("samples", 0), record.get("platforms", 0),
                     record.get("edges", 0), record.get("pending", 0),
                     record.get("exported", "") or "none"))

    lines.append("[诊断] driver=%s fps=%.1f hp=%.1f mp=%.1f fsm=%s "
                 "platform_alive=%s diff=%s crowd=%s anomaly=%s" % (
                     extra.get("driver", "none"),
                     float(extra.get("fps", 0.0) or 0.0),
                     float(extra.get("hp", 0.0) or 0.0) * 100.0,
                     float(extra.get("mp", 0.0) or 0.0) * 100.0,
                     extra.get("fsm_state", "idle"),
                     extra.get("platform_alive", 0),
                     ("%.2f" % extra["diff"]
                      if extra.get("diff") is not None else "none"),
                     extra.get("crowd", "off"),
                     extra.get("anomaly", "ok")))
    lines.append(_map_switch_line(map_switch))
    if frame is not None:
        lines.append("[诊断] " + frame_age_text(frame, decision_ts))
    return lines
