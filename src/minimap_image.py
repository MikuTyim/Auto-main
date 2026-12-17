# -*- coding: utf-8 -*-
"""小地图原图的读取与轻量特征（运行时只读 PNG，不依赖 UnityPy）。

标准地图库把每张图的 ``miniMap/canvas`` 存成 ``map_data/minimaps/<mapId>.png``
（由 ``tools/extract_minimap_pngs.py`` 从本地客户端只读提取）。这里统一两件事：

1. :func:`load_minimap_bgr`：透明区按**黑底**合成后转 BGR —— 和游戏里小地图
   面板的底色一致（地图背景纯黑、平台彩色）；
2. :func:`terrain_feature`：只统计「彩色地形」像素的 HSV 直方图，用来在
   换图时快速预筛候选地图（全量模板匹配太慢，先粗筛到十几张）。
"""
from __future__ import annotations

import os

try:
    import cv2
    import numpy as np
except Exception:                                                # noqa: BLE001
    cv2 = None
    np = None

#: 彩色地形判定：饱和度和亮度都要够；地图背景/UI 灰框会被排除
_TERRAIN_SAT_MIN = 55
_TERRAIN_VAL_MIN = 45


def cv2_available() -> bool:
    return cv2 is not None and np is not None


def load_minimap_bgr(path: str):
    """读小地图 PNG -> BGR（Alpha 合成到黑底）；失败返回 None。"""
    if not cv2_available():
        return None
    if not path or not os.path.isfile(path):
        return None
    try:
        image = cv2.imread(path, cv2.IMREAD_UNCHANGED)
    except Exception:                                            # noqa: BLE001
        return None
    if image is None or getattr(image, "size", 0) == 0:
        return None
    if image.ndim == 3 and image.shape[2] == 4:
        rgb = image[:, :, :3].astype(np.float32)
        alpha = image[:, :, 3:4].astype(np.float32) / 255.0
        image = (rgb * alpha).astype(np.uint8)
    if image.ndim == 3:
        return np.ascontiguousarray(image[:, :, :3])
    return cv2.cvtColor(image, cv2.COLOR_GRAY2BGR)


def load_minimap_gray(path: str):
    """读小地图 PNG -> 灰度（Alpha 合成到黑底）；失败返回 None。"""
    image = load_minimap_bgr(path)
    if image is None:
        return None
    return cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)


def terrain_feature(image_bgr, bins_h: int = 24, bins_v: int = 8):
    """彩色地形像素的 (Hue, Value) 联合直方图（L1 归一化）。

    输入是 BGR 小地图裁剪/原图。灰度图请先 ``cv2.cvtColor(g, GRAY2BGR)``。
    """
    if not cv2_available():
        return None
    if image_bgr is None or getattr(image_bgr, "size", 0) == 0:
        return None
    if image_bgr.ndim == 2:
        image_bgr = cv2.cvtColor(image_bgr, cv2.COLOR_GRAY2BGR)
    hsv = cv2.cvtColor(image_bgr, cv2.COLOR_BGR2HSV)
    mask = ((hsv[:, :, 1] >= _TERRAIN_SAT_MIN)
            & (hsv[:, :, 2] >= _TERRAIN_VAL_MIN))
    if int(mask.sum()) < 30:
        return None
    hist = cv2.calcHist([hsv], [0, 2], mask.astype(np.uint8),
                        [bins_h, bins_v], [0, 180, 0, 256])
    vec = hist.reshape(-1).astype(np.float32)
    total = float(vec.sum())
    if total <= 0:
        return None
    return vec / total


def feature_similarity(a, b) -> float:
    """两个 L1 归一化直方图的相似度（0~1，越接近 1 越像）。"""
    if a is None or b is None or a.size != b.size:
        return 0.0
    return float(np.minimum(a, b).sum())


def png_canvas_size(gray) -> tuple[int, int]:
    if gray is None or getattr(gray, "size", 0) == 0:
        return (0, 0)
    return (int(gray.shape[1]), int(gray.shape[0]))


__all__ = ["cv2_available", "feature_similarity", "load_minimap_bgr",
           "load_minimap_gray", "png_canvas_size", "terrain_feature"]
