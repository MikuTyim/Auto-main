#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""拓扑编辑器离线自检（不启动游戏 / 不按键 / 不需要 Windows）。

覆盖：
  · 校验：端点不存在、重复 id、层带越界、x 方向、未知动作、落点越界、自环；
    非 executable 边的坐标问题只告警（画得出来但灰显）；
  · 保存：真实 parse_topology 校验通过才原子写，失败不落盘、不留 .tmp；
  · 保护：example_map / nav_state 保留名、sample=true 模板、路径穿越白名单；
  · 路线：同层按 x、跨层 plan()、不可达平台跳过、输出确定可复现；
  · sidecar：maps.<map>.route 结构与禁用边/其它地图分组互不覆盖；
  · HTTP：/editor、GET /api/topology?map=&raw=1、三个 POST 接口、
    Origin 校验、请求体上限（拓扑接口放宽到 256KB，其它仍是 4KB）。

跑法：python -m tools.verify_topology_editor
"""

from __future__ import annotations

import http.client
import json
import shutil
import socket
import sys
import tempfile
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tools.webui_control_server import (  # noqa: E402
    ActionError, ControlServer, MAX_BODY_BYTES, MAX_TOPOLOGY_BODY_BYTES,
    MAX_EDITOR_PLATFORMS, editor_route, save_editor_topology,
    validate_editor_topology,
)

PASS = 0
FAIL = 0
TMP = Path(tempfile.mkdtemp(prefix="auto-main-editor-"))


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  [OK]   {name}")
    else:
        FAIL += 1
        print(f"  [FAIL] {name}  {detail}")


def expect_error(name, fn, code=None):
    try:
        fn()
    except ActionError as exc:
        check(name, code is None or exc.code == code,
              f"code={exc.code} 期望 {code}")
        return exc
    check(name, False, "没有抛 ActionError")
    return None


def base_payload(name="demo"):
    """6 平台：P5/P4 故意不可达，用来验证跳过规则。"""
    return {
        "name": name,
        "map_name": "演示图",
        "platforms": [
            {"platform_id": 1, "y_band": 1001, "x_min": 100, "x_max": 500},
            {"platform_id": 2, "y_band": 1004, "x_min": 600, "x_max": 900},
            {"platform_id": 3, "y_band": 1007, "x_min": 100, "x_max": 500},
            {"platform_id": 5, "y_band": 1004, "x_min": 100, "x_max": 500},
            {"platform_id": 6, "y_band": 1007, "x_min": 600, "x_max": 900},
            {"platform_id": 4, "y_band": 1010, "x_min": 100, "x_max": 500},
        ],
        "edges": [
            {"from": 1, "to": 2, "type": "ladder", "x": 300},
            {"from": 2, "to": 3, "type": "drop", "x_min": 650, "x_max": 850},
            {"from": 1, "to": 2, "type": "rope", "x": 200},
        ],
    }


# ───────────────────────── 1. 校验 ─────────────────────────
def test_validation(directory):
    print("\n【1】parse_topology 校验与错误定位")
    ok = validate_editor_topology(directory, base_payload())
    check("合法拓扑通过", ok["ok"] is True and not ok["errors"], ok)
    check("平台/边计数一致", ok["platforms"] == 6 and ok["edges"] == 3, ok)
    check("可执行边数量正确", ok["executable_edges"] == 2, ok)
    check("样本 sample 固定 false",
          ok["topology"].get("sample") is not True, ok["topology"])

    def broken(mutator):
        payload = base_payload("bad")
        mutator(payload)
        return validate_editor_topology(directory, payload)

    result = broken(lambda p: p["edges"].append(
        {"from": 1, "to": 99, "type": "ladder", "x": 300}))
    check("端点不存在被拒", result["ok"] is False
          and any("指向不存在的平台" in e for e in result["errors"]),
          result["errors"])

    result = broken(lambda p: p["platforms"].append(
        {"platform_id": 1, "y_band": 1013, "x_min": 10, "x_max": 50}))
    check("重复 platform_id 被拒", result["ok"] is False
          and any("重复" in e for e in result["errors"]), result["errors"])

    result = broken(lambda p: p["platforms"][0].update({"y_band": 99999}))
    check("y_band 越界被拒", result["ok"] is False
          and any("y_band" in e for e in result["errors"]), result["errors"])

    result = broken(lambda p: p["platforms"][0].update(
        {"x_min": 500, "x_max": 100}))
    check("x_max<=x_min 被拒", result["ok"] is False
          and any("x_max<=x_min" in e for e in result["errors"]),
          result["errors"])

    result = broken(lambda p: p["edges"].append(
        {"from": 1, "to": 2, "type": "teleport", "x": 300}))
    check("未知动作被拒", result["ok"] is False
          and any("未知类型" in e for e in result["errors"]), result["errors"])

    result = broken(lambda p: p["edges"].append(
        {"from": 1, "to": 2, "type": "jump", "x": 999}))
    check("可执行边落点越出平台被拒", result["ok"] is False
          and any("落点" in e for e in result["errors"]), result["errors"])

    result = broken(lambda p: p["edges"].append(
        {"from": 1, "to": 1, "type": "ladder", "x": 300}))
    check("自环被拒", result["ok"] is False
          and any("自环" in e for e in result["errors"]), result["errors"])

    result = broken(lambda p: p["edges"].append(
        {"from": 1, "to": 2, "type": "fall", "x": 9000}))
    check("不可执行边坐标问题只告警",
          result["ok"] is True and result["warnings"]
          and any("仅告警" in w for w in result["warnings"]), result)

    expect_error("sample=true 被拒",
                 lambda: validate_editor_topology(
                     directory, dict(base_payload(), sample=True)),
                 "sample_not_allowed")

    expect_error("未知字段被拒",
                 lambda: validate_editor_topology(
                     directory, dict(base_payload(), evil=1)),
                 "bad_request")

    result = validate_editor_topology(directory, {"name": "empty",
                                                  "platforms": []})
    check("空拓扑被拒", result["ok"] is False
          and any("至少需要一个平台" in e for e in result["errors"]),
          result["errors"])

    expect_error("map_name 过长被拒",
                 lambda: validate_editor_topology(
                     directory, dict(base_payload(), map_name="x" * 81)),
                 "bad_request")

    check("平台数量上限常量可用", MAX_EDITOR_PLATFORMS >= 50)


# ───────────────────────── 2. 保存与保护 ─────────────────────────
def test_save(directory):
    print("\n【2】原子保存、覆盖保护与路径穿越")
    payload = base_payload("saved")
    result = save_editor_topology(directory, payload)
    target = directory / "saved.json"
    check("保存成功并返回相对路径",
          result["saved"] is True and str(result["path"]).endswith("saved.json"),
          result)
    check("文件已创建", target.is_file())
    check("没有 .tmp 残留", not Path(str(target) + ".tmp").exists())
    saved = json.loads(target.read_text(encoding="utf-8"))
    check("落盘 sample=false", saved.get("sample") is False, saved.get("sample"))
    check("落盘 platforms/edges 数量一致",
          len(saved["platforms"]) == 6 and len(saved["edges"]) == 3, saved)
    check("落盘保留 map_name", saved.get("map_name") == "演示图", saved)

    before = target.read_bytes()
    bad = base_payload("saved")
    bad["edges"].append({"from": 1, "to": 99, "type": "ladder", "x": 300})
    expect_error("非法拓扑保存被拒",
                 lambda: save_editor_topology(directory, bad),
                 "invalid_topology")
    check("被拒时原文件逐字节不变", target.read_bytes() == before)

    # example_map：即使文件不存在也不允许创建
    expect_error("example_map 禁止覆盖",
                 lambda: save_editor_topology(directory, base_payload(
                     "example_map")), "protected_name")
    check("没有创建 example_map.json",
          not (directory / "example_map.json").exists())

    # 已有的 sample 模板：内容必须是原始的，不能被改
    template = directory / "template.json"
    template.write_text(json.dumps({"sample": True, "platforms": []}),
                        encoding="utf-8")
    original = template.read_bytes()
    expect_error("已有 sample=true 模板禁止覆盖",
                 lambda: save_editor_topology(directory, base_payload("template")),
                 "protected_sample")
    check("模板内容逐字节不变", template.read_bytes() == original)

    traversal = ["../evil", "a/b", "..", "a.b", "a\\b", "%2e%2e", "",
                 "x" * 65, "nav_state"]
    for name in traversal:
        expect_error(f"路径/保留名被拒：{name!r}",
                     lambda n=name: save_editor_topology(
                         directory, base_payload(n)))
    check("目录外没有生成 evil.json",
          not (TMP / "evil.json").exists()
          and not (directory.parent / "evil.json").exists())

    # 合法中文名可用
    result = save_editor_topology(directory, base_payload("射手村"))
    check("中文地图名可保存", result["saved"] is True
          and (directory / "射手村.json").is_file(), result)


# ───────────────────────── 3. 路线生成 ─────────────────────────
def test_route(directory):
    print("\n【3】路线生成确定性与不可达跳过")
    save_editor_topology(directory, base_payload("route_map"))
    first = editor_route(directory, {"name": "route_map"})
    second = editor_route(directory, {"name": "route_map"})
    check("路线接口成功且未落盘",
          first["ok"] is True and first["saved"] is False, first)
    check("同层按 x、跨层可达后按层推进",
          first["waypoints"] == [[300.0, 1001], [750.0, 1004],
                                 [300.0, 1007], [750.0, 1007]],
          first["waypoints"])
    check("不可达平台被跳过并列出",
          [item["platform_id"] for item in first["skipped"]] == [5, 4],
          first["skipped"])
    check("跳过原因可直接展示",
          all(item.get("reason") for item in first["skipped"]),
          first["skipped"])
    check("跨层转换记录 plan() 动作",
          [(t["from"], t["to"], t["steps"][0]["action"])
           for t in first["transitions"]]
          == [(1, 2, "ladder"), (2, 3, "drop")], first["transitions"])
    check("两次生成结果逐字段一致", first == second)

    # 先写一份带禁用边和别的地图分组的 sidecar，写入航点不能冲掉它们
    sidecar = directory / "nav_state.json"
    sidecar.write_text(json.dumps({
        "version": 1,
        "maps": {
            "other": {"disabled_edges": [["jump", 7, 8]]},
            "route_map": {"disabled_edges": [
                {"action": "ladder", "from": 1, "to": 2}]},
        },
    }), encoding="utf-8")
    result = editor_route(directory, {"name": "route_map", "save": True,
                                      "enabled": True})
    check("save=true 写入 sidecar", result["saved"] is True
          and result["path"].endswith("nav_state.json"), result)
    check("没有 nav_state.json.tmp 残留",
          not Path(str(sidecar) + ".tmp").exists())
    data = json.loads(sidecar.read_text(encoding="utf-8"))
    route = data["maps"]["route_map"]["route"]
    check("maps.<map>.route 结构",
          route["enabled"] is True and route["waypoints"] == first["waypoints"],
          route)
    check("禁用边块保留",
          data["maps"]["route_map"]["disabled_edges"]
          == [{"action": "ladder", "from": 1, "to": 2}],
          data["maps"]["route_map"])
    check("其它地图分组保留",
          data["maps"]["other"]["disabled_edges"] == [["jump", 7, 8]],
          data["maps"])

    expect_error("负数航点被拒",
                 lambda: editor_route(directory, {
                     "name": "route_map", "save": True,
                     "waypoints": [[-1, 1001]]}),
                 "bad_route")

    expect_error("航点 x 越界被拒",
                 lambda: editor_route(directory, {
                     "name": "route_map", "waypoints": [[99999, 1001]]}),
                 "bad_route")
    expect_error("enabled 非布尔被拒",
                 lambda: editor_route(directory, {
                     "name": "route_map", "enabled": "yes"}),
                 "bad_request")
    expect_error("save 非布尔被拒",
                 lambda: editor_route(directory, {
                     "name": "route_map", "save": 1}),
                 "bad_request")
    expect_error("不存在的拓扑生成路线 404",
                 lambda: editor_route(directory, {"name": "missing"}),
                 "not_found")

    sample = directory / "sample_route.json"
    sample.write_text(json.dumps({"sample": True, "platforms": [
        {"platform_id": 1, "y_band": 1001, "x_min": 0, "x_max": 100}]}),
        encoding="utf-8")
    expect_error("sample 拓扑不能生成路线",
                 lambda: editor_route(directory, {"name": "sample_route"}),
                 "protected_sample")


# ───────────────────────── 4. HTTP ─────────────────────────
class StubSupervisor:
    def __init__(self):
        self.notes = []

    def status(self):
        return {"ok": True, "running": False, "service": "stub"}

    def _note(self, text):
        self.notes.append(text)

    def start(self, payload=None):
        return {"ok": True, "started": True}

    def stop(self):
        return {"ok": True, "was_running": False}


def http_request(port, method, path, body=None, headers=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=8)
    try:
        payload = None
        hdrs = dict(headers or {})
        if body is not None:
            payload = json.dumps(body).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")
        conn.request(method, path, body=payload, headers=hdrs)
        resp = conn.getresponse()
        return resp.status, resp.read(), dict(resp.getheaders())
    finally:
        conn.close()


def raw_request(port, payload):
    sock = socket.create_connection(("127.0.0.1", port), timeout=5)
    try:
        sock.sendall(payload)
        chunks = []
        while True:
            chunk = sock.recv(4096)
            if not chunk:
                break
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        sock.close()


def test_http():
    print("\n【4】HTTP 接口与页面")
    topo_dir = TMP / "http-topologies"
    topo_dir.mkdir(parents=True, exist_ok=True)
    server = ControlServer(("127.0.0.1", 0), StubSupervisor(),
                           telemetry_path=TMP / "http" / "telemetry.json",
                           command_path=TMP / "http" / "ui_command.json",
                           topology_dir=topo_dir)
    port = server.server_port
    thread = threading.Thread(target=server.serve_forever,
                              kwargs={"poll_interval": 0.02}, daemon=True)
    thread.start()
    try:
        status, raw, headers = http_request(port, "GET", "/editor?map=demo")
        text = raw.decode("utf-8", errors="replace")
        check("GET /editor 200 且是 HTML",
              status == 200 and "拓扑编辑器" in text
              and headers.get("Content-Type", "").startswith("text/html"),
              f"{status} {headers.get('Content-Type')}")
        check("编辑器含画布与关键控件",
              all(x in text for x in ('id="topoSvg"', 'id="addPlatform"',
                                      'id="addEdge"', 'id="saveBtn"',
                                      'id="generateRoute"',
                                      'id="writeRoute"')),
              "缺少控件")
        check("编辑器说明不可执行边灰显",
              "不可执行" in text and "示例模板只读" in text)
        check("编辑器调用三个新接口",
              all(x in text for x in ("/api/topology/validate",
                                      "/api/topology/save",
                                      "/api/topology/route")))
        check("编辑器含返回配置面板与控制台入口",
              'href="/config"' in text and 'href="/console"' in text)

        status, raw, _ = http_request(port, "GET", "/")
        text = raw.decode("utf-8", errors="replace")
        check("控制台有进入编辑器的链接",
              status == 200 and 'href="/editor"' in text, status)

        payload = base_payload("http_map")
        status, raw, _ = http_request(port, "POST", "/api/topology/save", payload)
        body = json.loads(raw.decode("utf-8"))
        check("POST save 200 并落盘",
              status == 200 and body.get("saved") is True
              and (topo_dir / "http_map.json").is_file(), f"{status} {body}")

        status, raw, _ = http_request(
            port, "GET", "/api/topology?map=http_map&raw=1")
        body = json.loads(raw.decode("utf-8"))
        check("GET /api/topology?map=&raw=1 可用",
              status == 200 and body["name"] == "http_map"
              and body["sample"] is False
              and len(body["topology"]["platforms"]) == 6, f"{status} {body}")

        status, raw, _ = http_request(
            port, "GET", "/api/topology?name=..%2F..%2Fetc%2Fpasswd")
        check("raw 加载同样拒绝路径穿越", status == 404, status)

        status, raw, _ = http_request(
            port, "POST", "/api/topology/validate", base_payload("check"))
        body = json.loads(raw.decode("utf-8"))
        check("POST validate 合法 200 ok",
              status == 200 and body["ok"] is True, f"{status} {body}")

        bad = base_payload("check")
        bad["edges"].append({"from": 1, "to": 99, "type": "ladder", "x": 300})
        status, raw, _ = http_request(
            port, "POST", "/api/topology/validate", bad)
        body = json.loads(raw.decode("utf-8"))
        check("POST validate 非法返回 ok=false + errors",
              status == 200 and body["ok"] is False
              and any("指向不存在的平台" in e for e in body["errors"]),
              f"{status} {body}")

        status, raw, _ = http_request(
            port, "POST", "/api/topology/save", bad)
        body = json.loads(raw.decode("utf-8"))
        check("POST save 非法 400 且带 errors",
              status == 400 and body["error"] == "invalid_topology"
              and body["errors"], f"{status} {body}")

        status, raw, _ = http_request(
            port, "POST", "/api/topology/save", base_payload("example_map"))
        body = json.loads(raw.decode("utf-8"))
        check("HTTP 拒绝 example_map", status == 403
              and body["error"] == "protected_name", f"{status} {body}")

        status, raw, _ = http_request(
            port, "POST", "/api/topology/save",
            base_payload("http_map"), {"Origin": "http://evil.example"})
        body = json.loads(raw.decode("utf-8"))
        check("新接口同样拒绝跨站 Origin", status == 403
              and body["error"] == "forbidden_origin", f"{status} {body}")

        status, raw, _ = http_request(
            port, "POST", "/api/topology/route",
            {"name": "http_map", "save": True, "enabled": True})
        body = json.loads(raw.decode("utf-8"))
        check("POST route save 200", status == 200 and body["saved"] is True,
              f"{status} {body}")
        sidecar = json.loads(
            (topo_dir / "nav_state.json").read_text(encoding="utf-8"))
        check("HTTP 写入 maps.http_map.route",
              sidecar["maps"]["http_map"]["route"]["enabled"] is True,
              sidecar)

        status, raw, _ = http_request(
            port, "GET", "/api/nav_state?name=http_map")
        body = json.loads(raw.decode("utf-8"))
        check("nav_state 快照能看到新航点",
              status == 200 and body["raw"]["maps"]["http_map"]["route"]
              ["enabled"] is True, f"{status} {body.get('raw')}")

        status, raw, _ = http_request(
            port, "POST", "/api/topology/route", {"name": "../evil"})
        body = json.loads(raw.decode("utf-8"))
        check("route 也拒绝路径穿越", status == 400
              and body["error"] == "bad_name", f"{status} {body}")

        # 拓扑接口请求体上限放宽到 256KB，但超过仍要 413。
        big = base_payload("big")
        big["edges"] = big["edges"] * 80       # JSON > 4KB，仍合法
        check("放大后的请求体超过普通 4KB 上限",
              len(json.dumps(big).encode("utf-8")) > MAX_BODY_BYTES)
        status, raw, _ = http_request(
            port, "POST", "/api/topology/validate", big)
        body = json.loads(raw.decode("utf-8"))
        check("拓扑接口接受 >4KB 的合法请求体",
              status == 200 and body["ok"] is True, f"{status} {body}")

        response = raw_request(
            port,
            b"POST /api/topology/save HTTP/1.1\r\n"
            b"Host: 127.0.0.1\r\nContent-Type: application/json\r\n"
            + f"Content-Length: {MAX_TOPOLOGY_BODY_BYTES + 1}\r\n\r\n".encode()
            + b"{}")
        check("超过 256KB 的请求体被 413 拒绝",
              b"413" in response.split(b"\r\n", 1)[0], response[:120])

        status, raw, _ = http_request(port, "POST", "/api/nope", {})
        body = json.loads(raw.decode("utf-8"))
        check("未知 POST 接口仍是 404", status == 404
              and body["error"] == "not_found", f"{status} {body}")
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


def main():
    print("=" * 62)
    print("拓扑编辑器自检（校验 / 保存 / 路线 / HTTP，纯离线）")
    print("=" * 62)
    topo_dir = TMP / "topologies"
    topo_dir.mkdir(parents=True, exist_ok=True)
    try:
        test_validation(topo_dir)
        test_save(topo_dir)
        test_route(topo_dir)
        test_http()
    finally:
        shutil.rmtree(TMP, ignore_errors=True)
    print("-" * 62)
    total = PASS + FAIL
    print(f"通过 {PASS}，失败 {FAIL}（共 {total} 项检查）")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
