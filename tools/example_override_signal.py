"""
外部接管信号模拟器（第七阶段联调示例，纯标准库、可直接运行）。

用途：不接 UnifiedMonitor/UGP1 本尊，也能验证 Auto-main 的 override_bridge：
信号到来 → 立即抬键并冻结挂机；信号消失 → 平滑恢复。

三种来源（协议都是 override_bridge.parse_signal_text 能读的 JSON）：

1) 本地文件（OVERRIDE_SOURCE="file"）：
     python -m tools.example_override_signal --mode file \
            --path override_signal.json --state on --hold 8

2) HTTP 轮询（OVERRIDE_SOURCE="http"，OVERRIDE_HTTP_URL="http://127.0.0.1:8765/"）：
     python -m tools.example_override_signal --mode http --port 8765
     curl http://127.0.0.1:8765/          # {"in_minigame": true}

3) 共享状态文件（OVERRIDE_SOURCE="shared"，按 mtime 缓存）：
     python -m tools.example_override_signal --mode shared \
            --path /trae/shared/<...>/override_state.json --state on --hold 8

注意：--hold 到点后会写回 false；HTTP 模式由外部请求触发，进程一直提供服务。
"""

from __future__ import annotations

import argparse
import json
import os
import time


def state_payload(value):
    return json.dumps({"in_minigame": bool(value)}, ensure_ascii=False)


def write_state(path, value):
    """原子写：先写临时文件再 replace，避免读取方读到半个 JSON。"""
    directory = os.path.dirname(os.path.abspath(path))
    if directory:
        os.makedirs(directory, exist_ok=True)
    tmp = os.path.join(directory or ".", ".override_state.tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(state_payload(value))
    os.replace(tmp, path)


def run_file(args):
    write_state(args.path, args.state == "on")
    print(f"[example] 已写入 {args.path}: in_minigame={args.state == 'on'}")
    if args.hold > 0:
        print(f"[example] 保持 {args.hold:.1f}s 后写回 false ...")
        time.sleep(args.hold)
        write_state(args.path, False)
        print(f"[example] 已写回 {args.path}: in_minigame=False")


def run_http(args):
    from http.server import BaseHTTPRequestHandler, HTTPServer

    value = args.state == "on"

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):                                        # noqa: N802
            body = state_payload(value).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):                               # noqa: D401
            return

    server = HTTPServer(("127.0.0.1", int(args.port)), Handler)
    print(f"[example] HTTP 服务 http://127.0.0.1:{args.port}/ "
          f"-> in_minigame={value}（Ctrl+C 结束）")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


def main():
    parser = argparse.ArgumentParser(description="override 信号模拟器")
    parser.add_argument("--mode", default="file",
                        choices=("file", "shared", "http"))
    parser.add_argument("--path", default="override_signal.json")
    parser.add_argument("--state", default="on", choices=("on", "off"))
    parser.add_argument("--hold", type=float, default=8.0,
                        help="file/shared 模式下保持多少秒后写回 false（0=不写回）")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    if args.mode == "http":
        run_http(args)
    else:
        run_file(args)


if __name__ == "__main__":
    main()
