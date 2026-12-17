#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""小地图原图判图（map_fingerprint）+ 提取工具（extract_minimap_pngs）离线自检。

不依赖真实客户端/真实小地图 PNG：用合成小地图验证
  · minimap_image：Alpha 合成黑底 / 地形直方图 / 相似度；
  · map_fingerprint：masked-NCC、条带模板匹配、Top-K 粗筛、判图决策、
    标记清理、后台 worker、缺失原图的明确降级原因；
  · topology_manager：MAP_IMAGE_MATCH_ENABLED 开关与 source="image" 接线；
  · extract_minimap_pngs：asset 切片表解析、裁切、兜底、缺失清单、目录解析。

跑法：python -m tools.verify_map_image_match
退出码：0=全部通过；1=有失败。
"""
from __future__ import annotations

import json
import os
import struct
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import cv2  # noqa: E402
import numpy as np  # noqa: E402
from PIL import Image  # noqa: E402

from src import config as cfg  # noqa: E402
from src.map_fingerprint import (  # noqa: E402
    MapFingerprintIndex, MapFingerprintWorker, _masked_ncc,
    match_gray_in_roi,
)
from src.minimap_image import (  # noqa: E402
    feature_similarity, load_minimap_bgr, load_minimap_gray, terrain_feature,
)
from src.topology_manager import TopologyManager  # noqa: E402
from tools import extract_minimap_pngs as ext  # noqa: E402

PASS = 0
FAIL = 0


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


# ---------------------------------------------------------------------------
# 合成小地图
# ---------------------------------------------------------------------------
def _synthetic_map(seed: int, w: int = 220, h: int = 160):
    """黑底 + 随机彩色平台/竖线；不同 seed 地形不同。"""
    rng = np.random.RandomState(seed)
    img = np.zeros((h, w, 3), dtype=np.uint8)   # BGR
    for _ in range(9):
        color = tuple(int(v) for v in rng.randint(90, 255, 3))
        y = int(rng.randint(8, h - 8))
        x1 = int(rng.randint(0, w - 80))
        x2 = int(rng.randint(x1 + 50, w))
        cv2.line(img, (x1, y), (x2, y), color, 2)
    for _ in range(6):
        color = tuple(int(v) for v in rng.randint(90, 255, 3))
        x = int(rng.randint(8, w - 8))
        y1 = int(rng.randint(0, h // 2))
        y2 = int(rng.randint(y1 + 30, h))
        cv2.line(img, (x, y1), (x, y2), color, 2)
    return img


def _save_png(bgr, path: Path, with_alpha: bool = False):
    if with_alpha:
        rgba = np.dstack([cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB),
                          np.full(bgr.shape[:2], 255, dtype=np.uint8)])
        Image.fromarray(rgba, mode="RGBA").save(path, "PNG")
    else:
        Image.fromarray(cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)).save(path,
                                                                   "PNG")


def _make_library(base: Path):
    maps_dir = base / "maps"
    minimaps_dir = base / "minimaps"
    maps_dir.mkdir(parents=True, exist_ok=True)
    minimaps_dir.mkdir(parents=True, exist_ok=True)
    images = {}
    for map_id, seed, name in ((1001, 11, "图甲"), (1002, 22, "图乙"),
                               (1003, 33, "图丙")):
        bgr = _synthetic_map(seed)
        images[map_id] = bgr
        _save_png(bgr, minimaps_dir / f"{map_id}.png")
        (maps_dir / f"{map_id}.json").write_text(json.dumps({
            "mapId": map_id, "mapName": name, "streetName": "",
            "miniMap": {"canvasWidth": 220, "canvasHeight": 160},
        }, ensure_ascii=False), encoding="utf-8")
    return maps_dir, minimaps_dir, images


# ---------------------------------------------------------------------------
# 1. minimap_image
# ---------------------------------------------------------------------------
def test_minimap_image(tmp: Path):
    print("\n【1】minimap_image：Alpha 合成 / 地形直方图")
    bgr = _synthetic_map(7)
    path = tmp / "alpha.png"
    _save_png(bgr, path, with_alpha=True)
    loaded = load_minimap_bgr(str(path))
    check("load_minimap_bgr 可读 RGBA 并转 BGR",
          loaded is not None and loaded.shape == bgr.shape, 
          None if loaded is None else loaded.shape)
    check("读不存在路径返回 None",
          load_minimap_bgr(str(tmp / "nope.png")) is None)
    gray = load_minimap_gray(str(path))
    check("load_minimap_gray 尺寸一致",
          gray is not None and gray.shape[:2] == bgr.shape[:2])
    f1 = terrain_feature(bgr)
    f2 = terrain_feature(bgr)
    f_other = terrain_feature(_synthetic_map(99))
    check("terrain_feature 非空且 L1 归一化",
          f1 is not None and abs(float(f1.sum()) - 1.0) < 1e-4,
          None if f1 is None else float(f1.sum()))
    check("同图相似度=1",
          abs(feature_similarity(f1, f2) - 1.0) < 1e-5,
          feature_similarity(f1, f2))
    check("异图相似度明显更低",
          feature_similarity(f1, f_other) < 0.99,
          feature_similarity(f1, f_other))
    check("全黑图没有地形特征", terrain_feature(
        np.zeros((50, 50, 3), np.uint8)) is None)


# ---------------------------------------------------------------------------
# 2. masked-NCC 与条带匹配
# ---------------------------------------------------------------------------
def test_matching(tmp: Path):
    print("\n【2】masked-NCC / 条带匹配")
    bgr = _synthetic_map(11)
    gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
    mask = (gray > 12).astype(np.uint8) * 255
    check("自身 masked NCC ≈ 1",
          abs(_masked_ncc(gray, gray, mask) - 1.0) < 1e-6,
          _masked_ncc(gray, gray, mask))
    check("空白掩模返回 -1",
          _masked_ncc(gray, gray, np.zeros_like(gray)) == -1.0)
    score, pos = match_gray_in_roi(gray, gray)
    check("同图整块匹配 score≈1 且位置=(0,0)",
          score > 0.99 and pos == (0, 0), (score, pos))
    other = cv2.cvtColor(_synthetic_map(22), cv2.COLOR_BGR2GRAY)
    score_other, _pos = match_gray_in_roi(other, gray)
    check("异图匹配分显著低于同图",
          score_other < 0.85, score_other)
    # 更快路径（半分辨率）
    fast_score, fast_pos = match_gray_in_roi(gray, gray, fast=True)
    check("fast 粗检可用且给合理分数", fast_score > 0.5, fast_score)


# ---------------------------------------------------------------------------
# 3. MapFingerprintIndex 判图决策
# ---------------------------------------------------------------------------
def test_index(tmp: Path):
    print("\n【3】MapFingerprintIndex：粗筛 / 命中 / 降级 / OCR 先验")
    maps_dir, minimaps_dir, images = _make_library(tmp / "lib")
    index = MapFingerprintIndex(maps_dir=str(maps_dir),
                                minimaps_dir=str(minimaps_dir))
    check("索引加载 3 张小地图",
          len(index.entries) == 3, index.snapshot())

    probe = images[1001]
    res = index.identify(probe, top_k=3, min_score=0.78, margin=0.08)
    check("正确识别图甲（map_id=1001，source=image）",
          res.map_id == 1001 and res.source == "image" and res.score > 0.9,
          res.to_dict())
    check("候选列表首位是 1001",
          res.candidates and res.candidates[0].map_id == 1001,
          [h.to_dict() for h in res.candidates])

    # 图上压一个黄色标记（模拟玩家落点/怪物），应仍能识别
    marked = probe.copy()
    cv2.circle(marked, (120, 80), 5, (0, 255, 255), -1)
    res_mark = index.identify(marked, top_k=3, min_score=0.78, margin=0.08)
    check("带黄色标记仍识别为 1001",
          res_mark.map_id == 1001, res_mark.to_dict())

    # 空白画面 → 不可信
    blank = np.zeros((160, 220, 3), dtype=np.uint8)
    res_blank = index.identify(blank, top_k=3)
    check("空白画面返回未命中且有可读原因",
          res_blank.map_id is None and res_blank.reason,
          res_blank.to_dict())

    # OCR 先验命中：ocr_map_id 与图像一致 → ocr+image
    res_ocr = index.identify(images[1002], ocr_map_id=1002, top_k=3)
    check("OCR 先验与图像一致 → source=ocr+image",
          res_ocr.map_id == 1002 and res_ocr.source == "ocr+image",
          res_ocr.to_dict())

    # current_map_id：画面与当前图一致时按 current 接受（分略低于门限也收）
    res_cur = index.identify(images[1001], current_map_id=1001, top_k=3,
                             min_score=0.78, margin=0.08)
    check("当前图吻合可接受（image/current 都对）",
          res_cur.map_id == 1001
          and res_cur.source in ("image", "current"), res_cur.to_dict())

    # 空索引 / 缺目录降级
    empty_dir = tmp / "no_png"
    empty_dir.mkdir(exist_ok=True)
    empty = MapFingerprintIndex(maps_dir=str(maps_dir),
                                minimaps_dir=str(empty_dir))
    res_empty = empty.identify(probe)
    check("缺小地图 PNG 时降级且有可读原因",
          not empty.entries and res_empty.map_id is None
          and "小地图原图" in res_empty.reason, res_empty.reason)

    # 后台 worker
    worker = MapFingerprintWorker(index, interval_s=0.2, min_score=0.78,
                                  margin=0.08, top_k=3)
    worker.start()
    try:
        check("worker.submit 接受任务",
              worker.submit(images[1003], force=True) is True)
        got = None
        deadline = time.time() + 5.0
        while time.time() < deadline:
            got = worker.latest(max_age_s=10.0)
            if got is not None:
                break
            time.sleep(0.05)
        check("worker 后台返回正确 map_id=1003",
              got is not None and got.map_id == 1003,
              got.to_dict() if got else None)
        worker.clear()
        check("worker.clear 丢弃旧结果", worker.latest() is None)
    finally:
        worker.stop()
    check("worker 已停止", not worker.snapshot()["running"],
          worker.snapshot())


# ---------------------------------------------------------------------------
# 4. TopologyManager 接线
# ---------------------------------------------------------------------------
def test_topology_integration(tmp: Path):
    print("\n【4】TopologyManager：MAP_IMAGE_MATCH_ENABLED 接线")
    base = tmp / "integ"
    maps_dir, minimaps_dir, images = _make_library(base)
    topo_dir = base / "topologies"
    topo_dir.mkdir(parents=True, exist_ok=True)
    fp_dir = base / "fingerprints"
    fp_dir.mkdir(parents=True, exist_ok=True)
    (topo_dir / "1001.json").write_text(json.dumps({
        "map_name": "图甲",
        "platforms": [
            {"platform_id": 1, "y_band": 1001, "x_min": 0, "x_max": 1300},
            {"platform_id": 2, "y_band": 1004, "x_min": 0, "x_max": 1300},
        ],
        "edges": [{"from": 1, "to": 2, "type": "jump", "x": 500}],
    }, ensure_ascii=False), encoding="utf-8")
    manager = TopologyManager(directory=str(topo_dir),
                              fingerprint_dir=str(fp_dir),
                              maps_dir=str(maps_dir),
                              minimaps_dir=str(minimaps_dir))
    check("拓扑加载成功", "1001" in manager.index, manager.errors)

    old_enabled = cfg.MAP_IMAGE_MATCH_ENABLED
    old_inset = cfg.MINIMAP_ROI_INSET
    cfg.MAP_IMAGE_MATCH_ENABLED = False
    try:
        rec_off = manager.recognize(images[1001], roi=(0, 0, 1, 1))
        check("默认关闭时不走图像通道（source != image）",
              rec_off.source != "image", rec_off)
        cfg.MAP_IMAGE_MATCH_ENABLED = True
        cfg.MINIMAP_ROI_INSET = (0.0, 0.0, 0.0, 0.0)
        rec_on = manager.recognize(images[1001], roi=(0, 0, 1, 1))
        check("开启后图像判图命中并映射到拓扑名 1001",
              rec_on.name == "1001" and rec_on.source == "image",
              rec_on)
    finally:
        cfg.MAP_IMAGE_MATCH_ENABLED = old_enabled
        cfg.MINIMAP_ROI_INSET = old_inset


# ---------------------------------------------------------------------------
# 5. 提取工具
# ---------------------------------------------------------------------------
def _asset_bytes(name, path, sprites):
    buf = bytearray(28)

    def put_str(text):
        data = text.encode("utf-8")
        buf.extend(struct.pack("<i", len(data)))
        buf.extend(data)
        buf.extend(b"\x00" * ((-len(data)) % 4))

    put_str(name)
    put_str(path)
    buf.extend(struct.pack("<i", 1))          # page_count
    buf.extend(struct.pack("<i", 32))         # page entry 44 字节
    buf.extend(b"\x00" * 40)
    buf.extend(struct.pack("<i", len(sprites)))  # sprite_count
    for sname, vals in sprites:
        put_str(sname)
        buf.extend(struct.pack("<i6f", *vals))
    return bytes(buf)


def test_extraction_tools(tmp: Path):
    print("\n【5】提取工具：asset 解析 / 裁切 / 清单 / 目录解析")
    # 页 100x80 RGBA；切片 rect x=10,y=20,w=30,h=15（Unity 左下原点）
    page = Image.new("RGBA", (100, 80), (0, 0, 0, 0))
    for yy in range(45, 60):
        for xx in range(10, 40):
            page.putpixel((xx, yy), (255, 0, 0, 255))
    raw = _asset_bytes("mapset", "Map/Map/Map1/1001", [
        ("icon", (0, 0.0, 0.0, 5.0, 5.0, 0.0, 0.0)),
        ("miniMap/canvas", (0, 10.0, 20.0, 30.0, 15.0, 0.0, 0.0)),
    ])
    name, path, page_count, sprites = ext.parse_asset_sprites(raw)
    check("parse_asset_sprites 解析字段正确",
          name == "mapset" and path == "Map/Map/Map1/1001"
          and page_count == 1 and len(sprites) == 2,
          (name, path, page_count, len(sprites)))
    crop = ext.crop_asset_sprite(page, sprites[1][1])
    check("crop_asset_sprite 尺寸与坐标正确",
          crop.size == (30, 15) and crop.getpixel((0, 0)) == (255, 0, 0, 255),
          (crop.size, crop.getpixel((0, 0))))

    img, how = ext.extract_minimap(raw, page)
    check("extract_minimap 优先取 miniMap/canvas",
          img.size == (30, 15) and "miniMap/canvas" in how, how)

    # 无 asset 时按 Alpha 包围盒 + canvas 尺寸兜底
    img2, how2 = ext.extract_minimap(None, page, canvas_size=(30, 15))
    check("asset 缺失时 Alpha 兜底裁切",
          img2.size == (30, 15) and "Alpha" in how2, how2)
    try:
        ext.crop_asset_sprite(page, (0, 90.0, 0.0, 30.0, 15.0, 0.0, 0.0))
        check("越界切片应抛 ValueError", False)
    except ValueError:
        check("越界切片应抛 ValueError", True)

    # 缺失清单
    maps_dir = tmp / "xmaps"
    out_dir = tmp / "xminimaps"
    maps_dir.mkdir(parents=True, exist_ok=True)
    out_dir.mkdir(parents=True, exist_ok=True)
    for mid in (2001, 2002, 2003):
        (maps_dir / f"{mid}.json").write_text(json.dumps({"mapId": mid}),
                                              encoding="utf-8")
    _save_png(_synthetic_map(5), out_dir / "2002.png")
    check("map_library_ids 读出全部 mapId",
          ext.map_library_ids(maps_dir) == ["2001", "2002", "2003"],
          ext.map_library_ids(maps_dir))
    check("missing_minimap_ids 只列缺 PNG 的",
          ext.missing_minimap_ids(maps_dir, out_dir) == ["2001", "2003"],
          ext.missing_minimap_ids(maps_dir, out_dir))
    check("existing_minimap_ids 列出已有",
          ext.existing_minimap_ids(out_dir) == ["2002"],
          ext.existing_minimap_ids(out_dir))
    check("--list-missing 退出码 0",
          ext.main(["--list-missing", "--maps-dir", str(maps_dir),
                    "--out", str(out_dir)]) == 0)

    # 目录解析：直接在 aa/w、嵌套 StreamingAssets/aa/w
    direct = tmp / "direct"
    direct.mkdir(parents=True, exist_ok=True)
    (direct / "a.bundle").write_bytes(b"")
    check("resolve_bundle_dir 识别本身含 .bundle 的目录",
          ext.resolve_bundle_dir(str(direct))[0] == str(direct),
          ext.resolve_bundle_dir(str(direct)))
    client = tmp / "client"
    nested = client / "StreamingAssets" / "aa" / "w"
    nested.mkdir(parents=True, exist_ok=True)
    (nested / "spritesheet_x.bundle").write_bytes(b"")
    resolved, _why = ext.resolve_bundle_dir(str(client))
    check("resolve_bundle_dir 按常见布局定位 aa/w",
          resolved is not None and Path(resolved) == nested, resolved)
    check("无 --client 时 CLI 返回 2", ext.main([]) == 2)
    stat = ext.do_extract(str(tmp / "nonexistent"), out_dir=str(out_dir),
                          maps_dir=str(maps_dir), log=lambda *_: None)
    check("客户端目录不存在时优雅失败（不抛异常）",
          stat.get("fail") == 1 and stat.get("error"), stat)
    check("dry-run 不解包",
          ext.do_extract(str(direct), out_dir=str(out_dir),
                         maps_dir=str(maps_dir), ids=["2001"],
                         dry_run=True, log=lambda *_: None)
          .get("dry_run") is True)


def main():
    print("=" * 60)
    print("小地图原图判图 + 提取工具自检")
    with tempfile.TemporaryDirectory(prefix="ms_mapimg_") as td:
        tmp = Path(td)
        test_minimap_image(tmp)
        test_matching(tmp)
        test_index(tmp)
        test_topology_integration(tmp)
        test_extraction_tools(tmp)
    print("-" * 60)
    print(f"通过 {PASS}，失败 {FAIL}（共 {PASS + FAIL} 项检查）")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
