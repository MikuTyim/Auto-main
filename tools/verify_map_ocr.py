# -*- coding: utf-8 -*-
"""地图名 OCR 与拓扑别名解析离线自检（不依赖 RapidOCR / 游戏窗口）。

覆盖：
  · 地图名 ROI 换算与边界；
  · MapNameOCR 结果解析（RapidOCR 返回结构、置信度过滤、异常兜底）；
  · OCR 文本按拓扑索引键 / map_name / 同级地图库 mapName 解析到拓扑；
  · TopologyManager.recognize 的 ocr_enabled 运行时开关与回调接线。

跑法：python -m tools.verify_map_ocr
"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import numpy as np  # noqa: E402

from src import config as cfg  # noqa: E402
from src import map_ocr  # noqa: E402
from src.map_ocr import MapNameOCR, title_roi_pixels  # noqa: E402
from src.topology_manager import TopologyManager  # noqa: E402

PASS = 0
FAIL = 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  [OK]   {name}")
    else:
        FAIL += 1
        print(f"  [FAIL] {name}  {detail}")


class FakeEngine:
    def __init__(self, result, raises=None):
        self.result = result
        self.raises = raises
        self.shapes = []

    def __call__(self, img):
        self.shapes.append(getattr(img, "shape", None))
        if self.raises is not None:
            raise self.raises
        return self.result, [0.01]


def test_roi():
    print("\n【1】地图名 ROI 换算")
    box = title_roi_pixels((768, 1366), cfg.MINIMAP_ROI)
    check("1366×768 ROI 是合法像素框",
          box is not None and len(box) == 4 and box[0] < box[2]
          and box[1] < box[3], box)
    if box:
        x0, y0, x1, y1 = box
        mx, my, mw, mh = cfg.MINIMAP_ROI
        max_x = round((mx + mw) * 1366)
        max_y = round((my + mh) * 768)
        check("ROI 落在小地图面板内",
              0 <= x0 < x1 <= max_x and 0 <= y0 < y1 <= max_y, box)
        check("ROI 覆盖标题栏文字区域",
              x0 <= 50 and y0 <= 28 and x1 >= 140 and y1 >= 56, box)
    check("非法帧尺寸返回 None", title_roi_pixels(None) is None
          and title_roi_pixels((0, 100)) is None)
    check("非法 ROI 返回 None",
          title_roi_pixels((768, 1366), (0, 0, 0, 1)) is None
          and title_roi_pixels((768, 1366), ("a", 0, 1, 1)) is None)


def test_engine_adapter():
    print("\n【2】OCR 结果解析与置信度过滤")
    frame = np.zeros((768, 1366, 3), dtype=np.uint8)
    entries = [
        [[[0, 30], [80, 30], [80, 45], [0, 45]], "东部岩山", "0.88"],
        [[[0, 5], [70, 5], [70, 20], [0, 20]], "金银岛", "0.92"],
        [[[0, 50], [60, 50], [60, 62], [0, 62]], "噪声", "0.20"],
    ]
    engine = FakeEngine(entries)
    ocr = MapNameOCR(engine=engine, min_score=0.5, scale=2)
    text = ocr.recognize(frame)
    check("按 y 坐标排序并按行拼接", text == "金银岛\n东部岩山", text)
    check("低置信度条目被过滤", "噪声" not in (text or ""), text)
    check("引擎只收到放大的标题区 ROI",
          engine.shapes and engine.shapes[0][0] > 0
          and engine.shapes[0][1] > 0, engine.shapes)

    only_low = FakeEngine([
        [[[0, 0], [10, 0], [10, 10], [0, 10]], "低分", "0.10"]])
    low_ocr = MapNameOCR(engine=only_low, min_score=0.5)
    check("全部低于阈值返回 None", low_ocr.recognize(frame) is None)
    check("未命中后 last_text 为空", low_ocr.last_text == "")

    direct = MapNameOCR(engine=FakeEngine([
        [[[0, 0], [10, 0], [10, 10], [0, 10]], "直接列表", "0.9"]]))
    check("兼容引擎直接返回条目列表", direct.recognize(frame) == "直接列表")

    boom = MapNameOCR(engine=FakeEngine(None, raises=RuntimeError("boom")))
    check("引擎异常返回 None 并记录错误",
          boom.recognize(frame) is None and "boom" in boom.error, boom.error)
    check("None 帧不调用引擎",
          MapNameOCR(engine=FakeEngine(entries)).recognize(None) is None)

    old_available = map_ocr.ocr_available
    try:
        map_ocr.ocr_available = lambda: False
        missing = MapNameOCR(engine=None)
        ok, err = missing.ensure_engine()
        check("未安装依赖时明确失败",
              ok is False and "rapidocr" in (err or ""), err)
        check("缺少依赖时 recognize 返回 None",
              missing.recognize(frame) is None and "rapidocr" in missing.error)
    finally:
        map_ocr.ocr_available = old_available


def _write_topo(path, payload):
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def test_alias_resolution():
    print("\n【3】OCR 文本解析拓扑索引（map_name / 地图库 mapName）")
    root = Path(tempfile.mkdtemp(prefix="auto-main-ocr-"))
    topo_dir = root / "topologies"
    maps_dir = root / "maps"
    topo_dir.mkdir(parents=True)
    maps_dir.mkdir(parents=True)

    def base(platforms_x=100):
        return {
            "platforms": [{"platform_id": 1, "y_band": 1000,
                           "x_min": 0, "x_max": platforms_x}],
            "edges": [],
        }

    payload = base()
    payload["map_name"] = "东部岩山"
    _write_topo(topo_dir / "id_alpha.json", payload)
    _write_topo(topo_dir / "forest.json", {"map_name": "森林", **base()})
    _write_topo(topo_dir / "101030404.json", base())
    _write_topo(maps_dir / "101030404.json", {
        "mapId": 101030404, "mapName": "蘑菇村",
    })
    manager = TopologyManager(topo_dir)
    check("索引扫描到 3 张拓扑", sorted(manager.names)
          == ["101030404", "forest", "id_alpha"], manager.names)

    check("逐行匹配拓扑 map_name",
          manager.resolve_ocr_text("金银岛\n东部岩山") == "id_alpha")
    check("整句包含 map_name 也能匹配",
          manager.resolve_ocr_text("金银岛 东部岩山") == "id_alpha")
    check("索引键可直接匹配", manager.resolve_ocr_text("forest") == "forest")
    check("同级地图库 mapName 映射到 mapId 拓扑",
          manager.resolve_ocr_text("蘑菇村") == "101030404")
    check("未知地图返回空串", manager.resolve_ocr_text("不存在的地图") == "")
    check("空文本返回空串", manager.resolve_ocr_text("  ") == "")

    frame = np.zeros((768, 1366, 3), dtype=np.uint8)
    old = cfg.MAP_OCR_ENABLED
    try:
        cfg.MAP_OCR_ENABLED = False
        rec = manager.recognize(
            frame, ocr=lambda _f: "金银岛\n东部岩山", ocr_enabled=True)
        check("ocr_enabled=True 覆盖配置并走 OCR 命中",
              rec.name == "id_alpha" and rec.source == "ocr", rec)
        rec_off = manager.recognize(
            frame, ocr=lambda _f: "金银岛\n东部岩山", ocr_enabled=False)
        check("ocr_enabled=False 时不调用 OCR 回调",
              rec_off.name == "" and rec_off.source == "none", rec_off)
        cfg.MAP_OCR_ENABLED = True
        rec_cfg = manager.recognize(frame, ocr=lambda _f: "蘑菇村")
        check("未传 ocr_enabled 时沿用 cfg.MAP_OCR_ENABLED",
              rec_cfg.name == "101030404" and rec_cfg.source == "ocr",
              rec_cfg)
        rec_ghost = manager.recognize(frame, ocr=lambda _f: "幽灵地图",
                                      ocr_enabled=True)
        check("OCR 文本不在索引时不加载",
              rec_ghost.name == "" and "不在拓扑索引" in rec_ghost.reason,
              rec_ghost)
    finally:
        cfg.MAP_OCR_ENABLED = old


def main():
    print("=" * 62)
    print("地图名 OCR / 拓扑别名解析离线自检")
    print("=" * 62)
    test_roi()
    test_engine_adapter()
    test_alias_resolution()
    print("-" * 62)
    total = PASS + FAIL
    print(f"通过 {PASS}，失败 {FAIL}（共 {total} 项检查）")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
