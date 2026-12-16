"""
半自动平台拓扑录制（第六阶段）。

为什么半自动：仓库没有世界坐标，只有小地图黄点 (mx,my) 与层 key。让人手动
跑图，程序自动收集“每层走过的 x 范围”，再让人在关键位置按一下键标记梯子/
下跳/跳跃点；下一次层变化时自动把标记连成 from -> to 的边，最后导出成
map_topology.py 能直接加载的 JSON。

用法（--record-topology out.json，强制 dry-run 不抢键）：
  · 手动控制角色在地图上走动（程序只在后台观察小地图）；
  · F1 标记“这里可以爬梯/爬绳”（梯子点，记录当前 x）；
  · F2 标记“这里可以下跳”（下跳区，以当前 x 为中心向两边各扩一个宽度）；
  · F3 标记“这里可以跳跃”（跳跃点）；
  · F4 导出并退出；也可以在控制台输入 ladder/drop/jump/save/quit。
  · 标记后继续走到下一层，程序会把“上一层 -> 当前层”自动连边。

导出的 JSON 与 map_data/topology_example.json 的 schema 完全一致；平台 id
按 y_band 从小到大编号，保证同一份录制结果可复现。
"""

from __future__ import annotations

import json
import os

from . import config as cfg
from .map_topology import parse_topology

COMMANDS = ("ladder", "drop", "jump", "save", "quit", "help")


class TopologyRecorder:
    """观察层与 x 范围、记录标记点，并导出拓扑 JSON。"""

    def __init__(self, map_name="recorded"):
        self.map_name = str(map_name or "recorded")
        self.platform_x = {}          # y_band -> [x_min, x_max]
        self.pending = []             # 待连边的标记（等层变化）
        self.edges = []               # {"from": band, "to": band, "type": ...}
        self.last_band = None
        self.last_x = None
        self.samples = 0

    # ── 每帧观察 ────────────────────────────────────────────────────
    def observe(self, layer_band, player_x):
        if layer_band is None or player_x is None:
            return
        band = int(layer_band)
        x = float(player_x)
        self.samples += 1
        if band in self.platform_x:
            lo, hi = self.platform_x[band]
            self.platform_x[band] = [min(lo, x), max(hi, x)]
        else:
            self.platform_x[band] = [x, x]
        if self.last_band is None:
            self.last_band = band
        elif band != self.last_band:
            # 层变了：把标记点连到新层（同一层内换位置不算换层）
            for item in list(self.pending):
                if item["from"] != band:
                    self._close(item, band)
            self.last_band = band
        self.last_band = band
        self.last_x = x

    def _close(self, item, to_band):
        if item["from"] == to_band:
            return
        edge = {"from": item["from"], "to": to_band, "type": item["type"]}
        if item["type"] == "drop":
            edge["x_min"] = item["x_min"]
            edge["x_max"] = item["x_max"]
        else:
            edge["x"] = item["x"]
        self.edges.append(edge)
        try:
            self.pending.remove(item)
        except ValueError:
            pass

    # ── 标记 ────────────────────────────────────────────────────────
    def mark(self, kind):
        kind = str(kind or "").strip().lower()
        if kind not in ("ladder", "drop", "jump"):
            return {"ok": False, "message": f"未知标记类型: {kind}"}
        if self.last_band is None or self.last_x is None:
            return {"ok": False,
                    "message": "还没读到小地图层/坐标，先让角色出现在画面里"}
        item = {"type": kind, "from": self.last_band, "x": self.last_x}
        if kind == "drop":
            half = float(cfg.RECORD_DROP_HALF_WIDTH)
            item["x_min"] = self.last_x - half
            item["x_max"] = self.last_x + half
        self.pending.append(item)
        return {"ok": True,
                "message": f"已标记 {kind} @ 层 {self.last_band} "
                           f"x={self.last_x:.0f}，走到下一层自动连边"}

    def handle_command(self, text):
        """处理控制台/热键指令；返回 {message, stop, exported}。"""
        command = str(text or "").strip().lower()
        if command in ("ladder", "drop", "jump"):
            result = self.mark(command)
            return {"message": result["message"], "stop": False, "exported": ""}
        if command in ("save", "quit", "export"):
            # 导出路径由调用方在退出时统一给出；这里只标记需要导出
            return {"message": "准备导出", "stop": command == "quit",
                    "exported": "", "save": True}
        if command == "help":
            return {"message": "ladder/drop/jump 标记，save 导出，quit 导出并退出",
                    "stop": False, "exported": ""}
        if command:
            return {"message": f"未知指令 {command!r}（help 查看）",
                    "stop": False, "exported": ""}
        return {"message": "", "stop": False, "exported": ""}

    # ── 导出 ────────────────────────────────────────────────────────
    def export(self, path):
        bands = sorted(self.platform_x.items())
        if not bands:
            return {"ok": False, "message": "没有录到任何平台（小地图层不可用？）",
                    "path": "", "data": None}
        ids = {band: index + 1 for index, (band, _) in enumerate(bands)}
        platforms = []
        for band, (lo, hi) in bands:
            if hi - lo < 1.0:
                lo, hi = lo - 20.0, hi + 20.0   # 只站过一个点：给个最小宽度
            platforms.append({
                "platform_id": ids[band],
                "y_band": int(band),
                "x_min": round(float(lo), 1),
                "x_max": round(float(hi), 1),
            })
        edges = []
        warnings = []
        for item in self.edges:
            from_id = ids.get(item["from"])
            to_id = ids.get(item["to"])
            if from_id is None or to_id is None or from_id == to_id:
                warnings.append(f"丢弃无法连边的标记: {item}")
                continue
            edge = {"from": from_id, "to": to_id, "type": item["type"]}
            if item["type"] == "drop":
                edge["x_min"] = round(float(item["x_min"]), 1)
                edge["x_max"] = round(float(item["x_max"]), 1)
            else:
                edge["x"] = round(float(item["x"]), 1)
            edges.append(edge)
        for item in self.pending:
            warnings.append(f"未等到层变化，标记未成边: {item}")

        data = {"map_name": self.map_name,
                "platforms": platforms,
                "edges": edges}
        parsed = parse_topology(data, source="recorder")
        if not parsed.active:
            return {"ok": False,
                    "message": f"导出数据未通过校验: {parsed.error_text()}",
                    "path": "", "data": data}
        if parsed.errors:
            warnings.extend(parsed.errors)

        target = str(path or "").strip()
        if not target:
            return {"ok": False, "message": "未指定输出路径",
                    "path": "", "data": data}
        try:
            directory = os.path.dirname(os.path.abspath(target))
            if directory:
                os.makedirs(directory, exist_ok=True)
            with open(target, "w", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False, indent=2)
        except Exception as e:                                   # noqa: BLE001
            return {"ok": False, "message": f"写入失败: {e}",
                    "path": "", "data": data}
        return {
            "ok": True,
            "message": (f"已导出 {len(platforms)} 个平台 / {len(edges)} 条边 -> "
                        f"{target}" + (f"（{len(warnings)} 条提醒）"
                                       if warnings else "")),
            "path": target,
            "data": data,
            "warnings": warnings,
        }
