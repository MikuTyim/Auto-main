# -*- coding: utf-8 -*-
"""换图判图：**小地图原图 masked-NCC 匹配 + 可选地图名 OCR** 双通道锁定 mapId。

## 为什么要图像通道

小地图原图（``map_data/minimaps/<mapId>.png``，由客户端 ``Map/Map/<id>.asset``
的 ``miniMap/canvas`` 切片 1:1 裁出）与游戏里的小地图是**同一像素源**
（实测裁剪位置差 0~1px）。所以：

1. 粗筛：彩色地形像素的 Hue×Value 直方图（``terrain_feature``）取 Top-K；
2. 精匹配：从原图取若干水平条带，在窗口 ROI 上做**带 Alpha/墨迹掩模**的
   ``matchTemplate``，再对命中位置算掩模归一化相关（masked NCC）；最后用
   「整块可见区 ∩ 原图」再复核一次，避免单条 24px 带被风格相近的图撞上；
3. 两者都不可信时返回 ``None`` 并给出**可读的失败原因**（不静默卡死）。

## 约束

- **绝不写盘**：本模块不碰配置/YAML/别名文件；
- 不 import UnityPy（那是离线提取工具 ``tools/extract_minimap_pngs.py`` 的事）；
- 主循环调用 ``identify`` 的代价约 30~120ms（Top-K=12），**必须放在后台线程
  或低频触发**，不能每帧跑（见 ``MapFingerprintWorker``）；
- 没有 ``map_data/minimaps`` 时安全降级：entries 为空、``identify`` 返回
  「本地地图库没有小地图原图」的明确原因，不影响原有指纹/OCR 通道。
"""
from __future__ import annotations

import glob
import json
import os
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from . import config as cfg
from .minimap_image import (
    cv2_available, feature_similarity, load_minimap_bgr, terrain_feature,
)

try:
    import cv2
    import numpy as np
except Exception:                                                # noqa: BLE001
    cv2 = None
    np = None

#: 小地图条带高度（px）。太小没特征、太大容易跨出可见窗口。
_BAND_H = 24
#: 条带在整张原图上最多取多少个（步长自适应）
_BAND_MAX = 16

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _resolve_dir(path: str | None, default_rel: str) -> str:
    raw = str(path if path is not None else default_rel or "").strip()
    if not raw:
        return ""
    if os.path.isabs(raw):
        return raw
    return os.path.join(_ROOT, raw)


def default_maps_dir() -> str:
    return _resolve_dir(None, "map_data/maps")


def default_minimaps_dir() -> str:
    raw = getattr(cfg, "MAP_MINIMAPS_DIR", "") or "map_data/minimaps"
    return _resolve_dir(raw, "map_data/minimaps")


@dataclass
class MapImageHit:
    map_id: int
    map_name: str
    score: float                       #: 掩模归一化相关（0~1）
    placement: tuple[int, int] = (0, 0)  #: 原图左上角在 ROI 内的位置
    feature: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "map_id": int(self.map_id),
            "map_name": self.map_name,
            "score": round(float(self.score), 3),
            "placement": [int(self.placement[0]), int(self.placement[1])],
            "feature": round(float(self.feature), 3),
        }


@dataclass
class IdentifyResult:
    map_id: int | None = None
    score: float = 0.0
    source: str = ""                   #: image / ocr / image+ocr / ocr+image / current / none
    reason: str = ""
    candidates: list[MapImageHit] = field(default_factory=list)
    ocr_candidate: int | None = None
    elapsed_ms: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "map_id": self.map_id, "score": round(float(self.score), 3),
            "source": self.source, "reason": self.reason,
            "ocr_candidate": self.ocr_candidate,
            "elapsed_ms": round(float(self.elapsed_ms), 1),
            "candidates": [hit.to_dict() for hit in self.candidates[:6]],
        }


def _masked_ncc(patch, band, mask) -> float:
    """掩模归一化相关；墨迹太少/无方差时返回 -1。"""
    if patch is None or band is None or patch.shape != band.shape:
        return -1.0
    m = mask > 0
    a = patch[m].astype(np.float32)
    b = band[m].astype(np.float32)
    if a.size < 24:
        return -1.0
    a -= a.mean()
    b -= b.mean()
    denom = float(np.sqrt((a * a).sum() * (b * b).sum()))
    if denom <= 1e-6:
        return -1.0
    return float((a * b).sum() / denom)


def match_gray_in_roi(gray, roi_gray, min_ink: int = 18, fast: bool = False
                      ) -> tuple[float, tuple[int, int]]:
    """在窗口 ROI 里找小地图原图的最优位置，返回 ``(score, (x, y))``。

    ``score`` 是命中条带的掩模 NCC（未经整块复核时可能偏高）；``(x, y)`` 是
    原图左上角在 ROI 内的坐标（可能为负，缺口是被小地图面板裁掉的部分）。
    """
    if not cv2_available():
        return -1.0, (0, 0)
    if gray is None or roi_gray is None:
        return -1.0, (0, 0)
    gh, gw = gray.shape[:2]
    rh, rw = roi_gray.shape[:2]
    if gh < _BAND_H + 8 or gw < 24 or rh < 24 or rw < 24:
        return -1.0, (0, 0)
    if fast:
        # 全库粗检：半分辨率 + 少量条带 + 只取 1 个位置，不做整块复核。
        gray = cv2.resize(gray, (max(12, gw // 2), max(12, gh // 2)),
                          interpolation=cv2.INTER_AREA)
        roi_gray = cv2.resize(roi_gray, (max(12, rw // 2), max(12, rh // 2)),
                              interpolation=cv2.INTER_AREA)
        gh, gw = gray.shape[:2]
        rh, rw = roi_gray.shape[:2]
        if gh < 12 or gw < 12 or rh < 12 or rw < 12:
            return -1.0, (0, 0)
        band_h = min(max(8, _BAND_H // 2), gh, max(6, rh // 2))
        band_w = min(gw, rw)
        positions = sorted(set(
            [0, max(0, (gh - band_h) // 3), max(0, (gh - band_h) * 2 // 3),
             max(0, gh - band_h)])) if gh > band_h else [0]
        best_score, best_pos = -1.0, (0, 0)
        for by in positions:
            band = gray[by:by + band_h, 0:band_w]
            mask = band > 12
            if int(mask.sum()) < max(8, min_ink // 2):
                continue
            try:
                result = cv2.matchTemplate(
                    roi_gray, band, cv2.TM_CCORR_NORMED,
                    mask=mask.astype(np.uint8) * 255)
            except cv2.error:
                continue
            result = np.nan_to_num(result, nan=0.0, posinf=0.0, neginf=0.0)
            _, score, _, loc = cv2.minMaxLoc(result)
            patch = roi_gray[loc[1]:loc[1] + band_h, loc[0]:loc[0] + band_w]
            ncc = _masked_ncc(patch, band,
                              mask.astype(np.uint8) * 255)
            if ncc > best_score:
                best_score = float(ncc)
                best_pos = (int(loc[0]) * 2, int(loc[1]) * 2)
        return best_score, best_pos

    band_h = min(_BAND_H, gh, max(12, rh // 2))
    band_w = min(gw, rw)
    xs = [0]
    if gw > band_w:
        xs = [0, max(0, gw - band_w)]
    positions = sorted(set(
        [0, max(0, (gh - band_h) // 4), max(0, (gh - band_h) // 2),
         max(0, (gh - band_h) * 3 // 4), max(0, gh - band_h)]))
    if len(positions) > _BAND_MAX:
        positions = [positions[int(i)] for i in
                     np.linspace(0, len(positions) - 1, _BAND_MAX)]
    best_score = -1.0
    best_pos = (0, 0)
    # 同一个落点会被多条带/多位置重复命中；按「落点」聚合投票，避免单条带
    # 的周期性纹理把最佳位置带偏（自匹配时错误落点也能拿到 1.0）。
    placement_scores: dict[tuple[int, int], list[float]] = {}
    for by in positions:
        for bx in xs:
            band = gray[by:by + band_h, bx:bx + band_w]
            if band.size == 0:
                continue
            mask = band > 12
            if int(mask.sum()) < min_ink:
                continue
            mask_u8 = mask.astype(np.uint8) * 255
            try:
                result = cv2.matchTemplate(roi_gray, band,
                                           cv2.TM_CCORR_NORMED, mask=mask_u8)
            except cv2.error:
                continue
            result = np.nan_to_num(result, nan=0.0, posinf=0.0, neginf=0.0)
            flat = result.ravel()
            take = min(3, flat.size)
            if take <= 0:
                continue
            index = np.argpartition(flat, -take)[-take:]
            for pos in index:
                y, x = divmod(int(pos), result.shape[1])
                patch = roi_gray[y:y + band_h, x:x + band_w]
                score = _masked_ncc(patch, band, mask)
                if score <= 0:
                    continue
                px, py = int(x) - bx, int(y) - by
                placement_scores.setdefault((px, py), []).append(score)
    if not placement_scores:
        return -1.0, best_pos

    def _placement_key(item):
        (px, py), scores = item
        top = max(scores)
        support = sum(1 for s in scores if s >= top - 0.02)
        return (support, top, sum(scores), -abs(px) - abs(py))

    ranked = sorted(placement_scores.items(), key=_placement_key,
                    reverse=True)
    # 用「整块可见区 ∩ 原图」再做一次掩模 NCC：单条 24px 带很容易被同区域
    # 风格相近的地图撞上（实测错图也能到 0.94），整块比对能把它们压下去。
    # 对前几名落点各算一次整块分，取最高者，避免并排纹理时落点选偏。
    full_best = -1.0
    full_pos = (0, 0)
    for (png_x, png_y), scores in ranked[:5]:
        band_best = max(scores)
        # 内缩 8px：小地图窗口边缘常压着灰色边框/标题栏，整块比对会把这些
        # 非地图像素算进去，把正确地图的整块 NCC 拉到 0.66（实测）。
        vx0 = max(0, png_x) + 8
        vx1 = min(rw, png_x + gw) - 8
        vy0 = max(0, png_y) + 8
        vy1 = min(rh, png_y + gh) - 8
        full_score = -1.0
        # 可见覆盖率按「模板 ∩ ROI」算（不能按内缩 8px 后的比对区算，否则
        # 完整可见时也会被误判为只露出一半，正确地图的分数会被打折）。
        ux0, ux1 = max(0, png_x), min(rw, png_x + gw)
        uy0, uy1 = max(0, png_y), min(rh, png_y + gh)
        cover_area = float(gw * gh)
        coverage = (max(0, ux1 - ux0) * max(0, uy1 - uy0) / cover_area
                    if cover_area > 0 else 0.0)
        if vx1 - vx0 >= 16 and vy1 - vy0 >= 16 and coverage >= 0.5:
            patch = roi_gray[vy0:vy1, vx0:vx1]
            real = gray[vy0 - png_y:vy1 - png_y, vx0 - png_x:vx1 - png_x]
            ink = real > 12
            if int(ink.sum()) >= 40:
                full_score = _masked_ncc(
                    patch, real, ink.astype(np.uint8) * 255)
                # 只露出一小条模板也能在相似地图上撞出高分：按可见覆盖率
                # 打折（0.5→×0.8，1.0→×1.0），避免半截图压过整图。
                full_score *= (0.6 + 0.4 * min(1.0, coverage))
        score = band_best if full_score < 0 else min(band_best, full_score)
        if score > full_best:
            full_best = score
            full_pos = (int(png_x), int(png_y))
    if full_best < 0:
        (png_x, png_y), scores = ranked[0]
        return float(max(scores)), (int(png_x), int(png_y))
    best_pos = full_pos
    return float(full_best), best_pos


class MapFingerprintIndex:
    """本地地图库的图像特征索引（粗筛直方图 + 精匹配条带）。"""

    def __init__(self, maps_dir: str | None = None,
                 minimaps_dir: str | None = None,
                 logger: Callable[[str], None] | None = None,
                 max_maps: int | None = None):
        self.logger = logger or (lambda _m: None)
        self.maps_dir = _resolve_dir(maps_dir, "map_data/maps")
        self.minimaps_dir = (str(minimaps_dir) if minimaps_dir is not None
                             else default_minimaps_dir())
        self.entries: dict[int, dict[str, Any]] = {}
        self.load_errors: list[str] = []
        self._load(max_maps)

    # ---------- 构建 ----------
    def _iter_map_rows(self):
        """扫 ``map_data/maps/*.json``：产出 ``(map_id_str, row)``。"""
        if not self.maps_dir or not os.path.isdir(self.maps_dir):
            self.load_errors.append(
                f"地图库目录不存在：{self.maps_dir or '(空)'}")
            return
        for path in sorted(glob.glob(os.path.join(self.maps_dir, "*.json"))):
            stem = os.path.splitext(os.path.basename(path))[0]
            try:
                with open(path, "r", encoding="utf-8") as handle:
                    data = json.load(handle)
            except Exception as exc:                             # noqa: BLE001
                self.load_errors.append(f"{os.path.basename(path)}：{exc}")
                continue
            if not isinstance(data, dict):
                continue
            map_id = data.get("mapId")
            key = str(map_id if map_id is not None else stem)
            row = {
                "mapName": data.get("mapName") or "",
                "streetName": data.get("streetName") or "",
                "minimap": data.get("miniMap") or {},
            }
            yield key, row

    def _load(self, max_maps: int | None) -> None:
        t0 = time.time()
        if not cv2_available():
            self.load_errors.append(
                "OpenCV/numpy 不可用，无法建立小地图图像索引")
            return
        if not self.minimaps_dir or not os.path.isdir(self.minimaps_dir):
            self.load_errors.append(
                f"小地图原图目录不存在：{self.minimaps_dir or '(空)'}"
                f"（先运行 python -m tools.extract_minimap_pngs 从客户端提取）")
            return
        loaded = 0
        for key, row in self._iter_map_rows():
            try:
                map_id = int(key)
            except (TypeError, ValueError):
                continue
            png = os.path.join(self.minimaps_dir, f"{map_id}.png")
            if not os.path.isfile(png):
                continue
            bgr = load_minimap_bgr(png)
            if bgr is None:
                self.load_errors.append(f"小地图 PNG 读不出：{png}")
                continue
            gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
            feature = terrain_feature(bgr)
            self.entries[map_id] = {
                "name": str(row.get("mapName") or ""),
                "street": str(row.get("streetName") or ""),
                "png": png,
                "gray": gray,
                "feature": feature,
                "width": int(gray.shape[1]),
                "height": int(gray.shape[0]),
            }
            loaded += 1
            if max_maps and loaded >= max_maps:
                break
        self.logger(
            "[判图] 图像指纹索引：%d 张地图（有原图）%s，耗时 %.2fs%s"
            % (len(self.entries),
               "" if loaded else "（没有可用小地图 PNG）",
               time.time() - t0,
               ("；错误 %d 条" % len(self.load_errors))
               if self.load_errors else ""))
        for line in self.load_errors[:5]:
            self.logger("  ! " + line)

    # ---------- 查询 ----------
    def has_map(self, map_id: int) -> bool:
        return int(map_id) in self.entries

    def map_name(self, map_id: int) -> str:
        entry = self.entries.get(int(map_id))
        return entry["name"] if entry else ""

    def _prefilter(self, roi_bgr, top_k: int) -> list[int]:
        live = terrain_feature(roi_bgr)
        if live is None:
            return list(self.entries)[:top_k]
        scored = []
        for map_id, entry in self.entries.items():
            sim = feature_similarity(live, entry.get("feature"))
            if sim > 0:
                scored.append((sim, map_id))
        scored.sort(reverse=True)
        if not scored:
            return list(self.entries)[:max(1, top_k)]
        return [map_id for _sim, map_id in scored[:max(1, top_k)]]

    @staticmethod
    def _clean_probe(roi_bgr):
        """抹一次玩家/怪物/蓝圈等纯色标记（整次判图只做一次，别每个候选重做）。"""
        if roi_bgr is None or getattr(roi_bgr, "size", 0) == 0:
            return roi_bgr
        if not cv2_available():
            return roi_bgr
        try:
            hsv = cv2.cvtColor(roi_bgr, cv2.COLOR_BGR2HSV)
            marker = cv2.inRange(hsv, (20, 180, 180), (35, 255, 255))
            marker |= cv2.inRange(hsv, (0, 190, 190), (8, 255, 255))
            marker |= cv2.inRange(hsv, (170, 190, 190), (180, 255, 255))
            marker |= cv2.inRange(hsv, (100, 170, 170), (130, 255, 255))
            # 只抹小连通块（玩家/怪物/蓝圈等标记点）；平台本身也是黄/蓝/红
            # 饱和色，整片 inpaint 会把真实地形抹掉，反而拉低正确地图的分数。
            count, labels, stats, _cent = cv2.connectedComponentsWithStats(
                marker, 8)
            if count > 1:
                keep = np.zeros(count, dtype=np.uint8)
                for idx in range(1, count):
                    area = int(stats[idx, cv2.CC_STAT_AREA])
                    bw = int(stats[idx, cv2.CC_STAT_WIDTH])
                    bh = int(stats[idx, cv2.CC_STAT_HEIGHT])
                    if area <= 140 and bw <= 18 and bh <= 18:
                        keep[idx] = 255
                marker = keep[labels]
            if int(marker.sum()) and int(marker.sum()) < 0.2 * marker.size * 255:
                marker = cv2.dilate(marker, np.ones((3, 3), np.uint8))
                return cv2.inpaint(roi_bgr, marker, 2, cv2.INPAINT_TELEA)
        except Exception:                                        # noqa: BLE001
            pass
        return roi_bgr

    def score_map(self, map_id: int, roi_bgr, fast: bool = False,
                  clean: bool = True) -> tuple[float, tuple[int, int]]:
        entry = self.entries.get(int(map_id))
        if entry is None or roi_bgr is None or roi_bgr.size == 0:
            return -1.0, (0, 0)
        if clean:
            roi_bgr = self._clean_probe(roi_bgr)
        roi_gray = cv2.cvtColor(roi_bgr, cv2.COLOR_BGR2GRAY)
        return match_gray_in_roi(entry["gray"], roi_gray, fast=fast)

    def _score_candidates(self, candidates: list[int], probe_bgr,
                          fast: bool = False, clean: bool = False
                          ) -> list[MapImageHit]:
        hits: list[MapImageHit] = []
        for map_id in candidates:
            if map_id not in self.entries:
                continue
            score, placement = self.score_map(map_id, probe_bgr, fast=fast,
                                              clean=clean)
            entry = self.entries[map_id]
            hits.append(MapImageHit(
                map_id=int(map_id), map_name=entry["name"], score=score,
                placement=placement))
        hits.sort(key=lambda hit: hit.score, reverse=True)
        return hits

    def identify(self, roi_bgr,
                 ocr_text: str = "",
                 title_index: Any = None,
                 ocr_map_id: int | None = None,
                 current_map_id: int | None = None,
                 top_k: int = 12,
                 min_score: float = 0.78,
                 margin: float = 0.08,
                 canvas_bgr=None,
                 full_search: bool = False) -> IdentifyResult:
        """判图主入口。

        ``roi_bgr``：小地图窗口 ROI 或已检测到的可见画布（BGR）；
        ``ocr_map_id`` / ``ocr_text + title_index``：可选 OCR 候选先验；
        ``current_map_id``：当前图 mapId（图片吻合当前图时按 current 接受）；
        ``full_search``：OCR/粗筛未命中时把全库过一遍（约 1~3 秒，低频用）。
        """
        t0 = time.perf_counter()
        result = IdentifyResult()
        if roi_bgr is None or getattr(roi_bgr, "size", 0) == 0:
            result.reason = "没有小地图 ROI 画面（frame/crop 为空）"
            return result
        if not self.entries:
            reason = "本地地图库没有小地图原图（map_data/minimaps 为空）"
            if self.load_errors:
                reason += "：" + self.load_errors[0]
            result.reason = reason
            return result
        ocr_detail = None
        if ocr_map_id is not None:
            ocr_detail = {"map_id": int(ocr_map_id), "score": 1.0,
                          "kind": "caller"}
        elif ocr_text and title_index is not None:
            try:
                ocr_detail = title_index.lookup_detailed(ocr_text)
            except Exception:                                    # noqa: BLE001
                ocr_detail = None
        ocr_id = int(ocr_detail["map_id"]) if ocr_detail else None
        result.ocr_candidate = ocr_id

        probes = []
        if canvas_bgr is not None and getattr(canvas_bgr, "size", 0) \
                and canvas_bgr.shape[0] >= 24 and canvas_bgr.shape[1] >= 24:
            probes.append(canvas_bgr)
        probes.append(roi_bgr)
        try:
            rh, rw = roi_bgr.shape[:2]
            derived = [
                roi_bgr[rh // 2:, :],
                roi_bgr[int(rh * 0.4):, int(rw * 0.12):int(rw * 0.88)],
            ]
            for probe in derived:
                if probe is None or probe.size == 0 or probe.shape[0] < 24 \
                        or probe.shape[1] < 24:
                    continue
                if any(probe.shape == old.shape and np.array_equal(
                        probe, old) for old in probes):
                    continue
                probes.append(probe)
        except Exception:                                        # noqa: BLE001
            pass
        probes = probes[:4]

        all_hits: list[MapImageHit] = []
        for probe_index, probe in enumerate(probes):
            probe = self._clean_probe(probe)
            candidates: list[int] = []
            if ocr_id is not None:
                candidates.append(int(ocr_id))
            if current_map_id is not None:
                candidates.append(int(current_map_id))
            for map_id in self._prefilter(probe, top_k):
                if map_id not in candidates:
                    candidates.append(map_id)
            hits = self._score_candidates(candidates, probe, fast=False,
                                          clean=False)
            if full_search and probe_index == 0 \
                    and (not hits or hits[0].score < min_score):
                coarse = []
                for map_id in self.entries:
                    if map_id in candidates:
                        continue
                    score, placement = self.score_map(map_id, probe,
                                                      fast=True, clean=False)
                    if score > 0.45:
                        coarse.append((score, int(map_id), placement))
                coarse.sort(reverse=True)
                extra = [map_id for _score, map_id, _pl in coarse[:top_k]]
                if extra:
                    hits.extend(self._score_candidates(extra, probe,
                                                       fast=False, clean=False))
                    hits.sort(key=lambda hit: hit.score, reverse=True)
            probe_feature = terrain_feature(probe)
            for hit in hits:
                hit.feature = feature_similarity(
                    probe_feature, self.entries[hit.map_id].get("feature"))
            all_hits.extend(hits)
            all_hits.sort(key=lambda hit: hit.score, reverse=True)
            if all_hits and all_hits[0].score >= min_score:
                break
        dedup: dict[int, MapImageHit] = {}
        for hit in all_hits:
            old = dedup.get(hit.map_id)
            if old is None or hit.score > old.score:
                dedup[hit.map_id] = hit
        hits = sorted(dedup.values(), key=lambda hit: hit.score, reverse=True)
        result.candidates = hits
        best = hits[0] if hits else None
        second = hits[1].score if len(hits) > 1 else -1.0
        ocr_hit = next((hit for hit in hits if ocr_id is not None
                        and hit.map_id == int(ocr_id)), None)

        # ── 决策 ──────────────────────────────────────────────────────
        if ocr_hit is not None and ocr_hit.score >= min_score - 0.10:
            result.map_id = int(ocr_hit.map_id)
            result.score = float(ocr_hit.score)
            result.source = "ocr+image"
            result.reason = ("OCR「%s」命中 map_id=%d，且小地图图像吻合（%.2f）"
                             % (ocr_text or "?", ocr_hit.map_id,
                                ocr_hit.score))
            result.elapsed_ms = (time.perf_counter() - t0) * 1000.0
            return result
        if best is not None and best.score >= min_score \
                and (best.score - second >= margin
                     or (ocr_id is not None and best.map_id == int(ocr_id))):
            result.map_id = int(best.map_id)
            result.score = float(best.score)
            result.source = ("image+ocr" if ocr_id == best.map_id
                             else "image")
            result.reason = ("小地图图像最像 map_id=%d（%.2f；次高 %.2f%s）"
                             % (best.map_id, best.score, second,
                                "，全库检索" if full_search else ""))
            result.elapsed_ms = (time.perf_counter() - t0) * 1000.0
            return result
        if current_map_id is not None and best is not None \
                and best.map_id == int(current_map_id) \
                and best.score >= min_score - 0.15:
            result.map_id = int(current_map_id)
            result.score = float(best.score)
            result.source = "current"
            result.reason = ("小地图与当前地图 map_id=%d 吻合（%.2f）"
                             % (current_map_id, best.score))
            result.elapsed_ms = (time.perf_counter() - t0) * 1000.0
            return result
        if ocr_detail is not None and float(ocr_detail.get("score", 0)) >= 0.95 \
                and str(ocr_detail.get("kind")) in ("config", "alias", "exact",
                                                     "caller"):
            result.map_id = int(ocr_id)
            result.score = float(ocr_detail.get("score", 0))
            result.source = "ocr"
            result.reason = ("OCR「%s」强命中 map_id=%d（%s），但本地没有"
                             "可核验的小地图原图" %
                             (ocr_text or "?", ocr_id,
                              ocr_detail.get("kind")))
            result.elapsed_ms = (time.perf_counter() - t0) * 1000.0
            return result
        if best is None:
            result.reason = "没有可匹配的小地图候选（图像索引为空？）"
        else:
            result.reason = (
                "判图不可信：最像 map_id=%d（%.2f，门限 %.2f，次高 %.2f）；"
                "OCR 候选=%s%s"
                % (best.map_id, best.score, min_score, second,
                   ocr_id if ocr_id is not None else "无",
                   "，已做全库检索" if full_search else ""))
        result.elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return result

    def snapshot(self) -> dict[str, Any]:
        return {
            "maps_with_image": len(self.entries),
            "minimaps_dir": self.minimaps_dir,
            "load_errors": len(self.load_errors),
        }


class MapFingerprintWorker:
    """把 ``identify`` 放到后台线程跑：主循环只 submit / 取最新结果。

    判图一次 30~150ms（Top-K=12），不能每帧在主循环里同步跑；换图是低频
    事件，主线程只需要在「可疑」时投一帧，1~2 秒后取结果即可。
    """

    def __init__(self, index: MapFingerprintIndex, title_index: Any = None,
                 logger: Callable[[str], None] | None = None,
                 interval_s: float = 1.5, min_score: float = 0.72,
                 margin: float = 0.06, top_k: int = 12):
        self.index = index
        self.title_index = title_index
        self.logger = logger or (lambda _m: None)
        self.interval_s = max(0.2, float(interval_s))
        self.min_score = float(min_score)
        self.margin = float(margin)
        self.top_k = max(1, int(top_k))
        self._condition = threading.Condition()
        self._pending: dict[str, Any] | None = None
        self._latest: IdentifyResult | None = None
        self._latest_ts = 0.0
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_submit = 0.0
        self._results = 0
        self._errors = 0
        self._generation = 0
        self.last_error = ""

    def start(self) -> None:
        if self._thread is not None:
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, daemon=True,
                                        name="map-fingerprint")
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        with self._condition:
            self._condition.notify_all()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None

    def submit(self, roi_bgr, ocr_text: str = "",
               current_map_id: int | None = None,
               force: bool = False,
               canvas_bgr=None,
               full_search: bool = False) -> bool:
        """投一帧判图任务；节流（``interval_s``）内重复投递会被忽略。"""
        now = time.time()
        if not force and now - self._last_submit < self.interval_s:
            return False
        self._last_submit = now
        if roi_bgr is None or getattr(roi_bgr, "size", 0) == 0:
            return False
        with self._condition:
            self._pending = {
                "roi": roi_bgr.copy(),
                "canvas": (canvas_bgr.copy()
                           if canvas_bgr is not None
                           and getattr(canvas_bgr, "size", 0) else None),
                "ocr_text": str(ocr_text or ""),
                "current_map_id": (int(current_map_id)
                                   if current_map_id is not None else None),
                "full_search": bool(full_search),
                "generation": int(self._generation),
                "ts": now,
            }
            self._condition.notify()
        return True

    def latest(self, max_age_s: float = 8.0) -> IdentifyResult | None:
        with self._condition:
            result = self._latest
            ts = self._latest_ts
        if result is None:
            return None
        if max_age_s and time.time() - ts > float(max_age_s):
            return None
        return result

    def clear(self) -> None:
        """丢弃已产生但还没消费的结果（换图后必须调用，防止切回去）。"""
        with self._condition:
            self._generation += 1
            self._latest = None
            self._latest_ts = 0.0

    @property
    def results(self) -> int:
        return self._results

    @property
    def errors(self) -> int:
        return self._errors

    def snapshot(self) -> dict[str, Any]:
        latest = self._latest
        return {
            "running": bool(self._thread and self._thread.is_alive()),
            "results": int(self._results),
            "errors": int(self._errors),
            "last_error": self.last_error,
            "last": latest.to_dict() if latest is not None else None,
            "index": self.index.snapshot() if self.index is not None else {},
        }

    def _run(self) -> None:
        while not self._stop.is_set():
            with self._condition:
                while self._pending is None and not self._stop.is_set():
                    self._condition.wait(timeout=0.5)
                if self._stop.is_set():
                    return
                task = self._pending
                self._pending = None
            if task is None:
                continue
            try:
                result = self.index.identify(
                    task["roi"], ocr_text=task.get("ocr_text", ""),
                    title_index=self.title_index,
                    current_map_id=task.get("current_map_id"),
                    top_k=self.top_k, min_score=self.min_score,
                    margin=self.margin,
                    canvas_bgr=task.get("canvas"),
                    full_search=bool(task.get("full_search")))
                with self._condition:
                    if int(task.get("generation", -1)) == self._generation:
                        self._latest = result
                        self._latest_ts = time.time()
                self._results += 1
            except Exception as exc:                             # noqa: BLE001
                self._errors += 1
                self.last_error = "%s: %s" % (type(exc).__name__, exc)
                self.logger("[判图] 后台判图异常（本帧跳过）：%s"
                            % self.last_error)


__all__ = ["IdentifyResult", "MapFingerprintIndex", "MapFingerprintWorker",
           "MapImageHit", "default_maps_dir", "default_minimaps_dir",
           "match_gray_in_roi"]
