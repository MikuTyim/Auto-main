"""地图名 OCR：读取小地图标题栏的地图名，供过图后兜底识别地图。

为什么单独成模块：
  · RapidOCR 是可选依赖，只在真正启用「跟随 OCR」时才导入/初始化，未安装时
    明确返回错误而不是拖垮主循环；
  · OCR 只在过图稳定后调用（低频），ROI 只裁小地图标题区并放大，避免整帧 OCR
    拖慢主循环；
  · 回调契约保持 ``callable(frame) -> str|None``，与 topology_manager 预留的
    ``map_name_ocr_stub`` 完全兼容，测试可注入假引擎离线验证。
"""

from __future__ import annotations

import importlib.util
import math

DEFAULT_MIN_SCORE = 0.45
DEFAULT_SCALE = 2
DEFAULT_PADDING = 4
# 地图名区域相对 MINIMAP_ROI 的比例：左边留出小地图图标/边框，取上方标题栏。
# 里层只保留中间的街道名/地图名文字区域，避免把“小地图”标题按钮一起识别。
TITLE_ROI_FRAC = (0.24, 0.10, 0.76, 0.24)


def ocr_available():
    """检查 rapidocr-onnxruntime 是否可导入（不触发实际加载）。"""
    try:
        return importlib.util.find_spec("rapidocr_onnxruntime") is not None
    except Exception:                                            # noqa: BLE001
        return False


def _minimap_roi_default():
    try:
        from . import config as cfg
        return getattr(cfg, "MINIMAP_ROI", (0.003, 0.003, 0.108, 0.245))
    except Exception:                                            # noqa: BLE001
        return (0.003, 0.003, 0.108, 0.245)


def title_roi_pixels(frame_shape, minimap_roi=None):
    """把 MINIMAP_ROI 内的地图名标题区换算成像素框 (x0, y0, x1, y1)。

    frame_shape 支持 (h, w) 或 (h, w, c)；minimap_roi 为归一化 (x, y, w, h)。
    非法/越界输入返回 None，调用方按“识别未命中”处理。
    """
    try:
        h, w = int(frame_shape[0]), int(frame_shape[1])
    except (TypeError, ValueError, IndexError):
        return None
    if h <= 0 or w <= 0:
        return None
    roi = minimap_roi if minimap_roi is not None else _minimap_roi_default()
    try:
        mx, my, mw, mh = [float(v) for v in roi]
    except (TypeError, ValueError):
        return None
    if not all(math.isfinite(v) for v in (mx, my, mw, mh)):
        return None
    if mw <= 0 or mh <= 0:
        return None
    fx, fy, fw, fh = TITLE_ROI_FRAC
    mm_left = max(0, min(w - 1, int(round(mx * w))))
    mm_top = max(0, min(h - 1, int(round(my * h))))
    mm_right = max(mm_left + 1, min(w, int(round((mx + mw) * w))))
    mm_bottom = max(mm_top + 1, min(h, int(round((my + mh) * h))))
    x0 = (mx + mw * fx) * w
    y0 = (my + mh * fy) * h
    x1 = (mx + mw * (fx + fw)) * w
    y1 = (my + mh * (fy + fh)) * h
    left = max(mm_left, min(mm_right - 1, int(round(x0))))
    top = max(mm_top, min(mm_bottom - 1, int(round(y0))))
    right = max(left + 1, min(mm_right, int(round(x1))))
    bottom = max(top + 1, min(mm_bottom, int(round(y1))))
    if right - left < 2 or bottom - top < 2:
        return None
    return left, top, right, bottom


def _to_bgr(frame):
    """把常见帧格式转成 RapidOCR 可用的 uint8 BGR 数组。"""
    import numpy as np

    if hasattr(frame, "convert"):
        # PIL Image 是 RGB，转成 BGR 再交给 RapidOCR
        arr = np.asarray(frame.convert("RGB"))
        if arr.ndim == 2:
            arr = np.repeat(arr[:, :, None], 3, axis=2)
        elif arr.shape[2] >= 3:
            arr = arr[:, :, :3][:, :, ::-1]
        return np.ascontiguousarray(arr, dtype=np.uint8)
    arr = np.asarray(frame)
    if arr.ndim == 2:
        arr = np.repeat(arr[:, :, None], 3, axis=2)
    elif arr.ndim == 3 and arr.shape[2] == 4:
        arr = arr[:, :, :3]
    elif arr.ndim != 3 or arr.shape[2] != 3:
        return None
    if arr.dtype != np.uint8:
        arr = np.clip(arr, 0, 255).astype(np.uint8)
    return np.ascontiguousarray(arr)


def _pad_crop(img, padding):
    """给标题区加一圈浅色留白；过紧的裁切会让 OCR 漏检小字。"""
    import numpy as np

    pad = max(0, int(padding))
    if pad <= 0:
        return img
    try:
        import cv2
        return cv2.copyMakeBorder(img, pad, pad, pad, pad,
                                  cv2.BORDER_CONSTANT, value=(255, 255, 255))
    except Exception:                                            # noqa: BLE001
        return np.pad(img, ((pad, pad), (pad, pad), (0, 0)),
                      mode="constant", constant_values=255)


def _resize_for_ocr(img, scale):
    import numpy as np

    if scale <= 1:
        return img
    try:
        import cv2
        h, w = img.shape[:2]
        return cv2.resize(img, (max(1, int(round(w * scale))),
                                max(1, int(round(h * scale)))),
                          interpolation=cv2.INTER_CUBIC)
    except Exception:                                            # noqa: BLE001
        return np.repeat(np.repeat(img, scale, axis=0), scale, axis=1)


def _parse_rapidocr_result(out):
    """兼容 RapidOCR 不同返回形态，抽出 [(y, x, text, score), ...]。"""
    result = out
    if isinstance(out, tuple):
        result = out[0] if out else None
    if not result:
        return []
    rows = []
    for item in result:
        if not isinstance(item, (list, tuple)) or len(item) < 3:
            continue
        box, raw_text, raw_score = item[0], item[1], item[2]
        text = str(raw_text or "").strip()
        if not text:
            continue
        try:
            score = float(raw_score)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(score):
            continue
        y = x = 0.0
        try:
            y, x = float(box[0][1]), float(box[0][0])
        except (TypeError, ValueError, IndexError, KeyError):
            pass
        rows.append((y, x, text, score))
    rows.sort(key=lambda row: (row[0], row[1]))
    return rows


class MapNameOCR:
    """地图名 OCR 引擎包装：懒加载、可注入假引擎用于离线测试。"""

    def __init__(self, engine=None, min_score=DEFAULT_MIN_SCORE,
                 scale=DEFAULT_SCALE, minimap_roi=None,
                 padding=DEFAULT_PADDING):
        self._engine = engine
        self.min_score = float(min_score)
        self.scale = max(1, int(scale))
        self.padding = max(0, int(padding))
        self._minimap_roi = minimap_roi
        self.last_text = ""
        self.last_error = ""
        self.calls = 0

    @staticmethod
    def available():
        return ocr_available()

    @property
    def error(self):
        return self.last_error

    def ensure_engine(self):
        """按需初始化 RapidOCR；返回 (ok, error_text)。"""
        if self._engine is not None:
            return True, None
        if not ocr_available():
            self.last_error = (
                "未安装 rapidocr-onnxruntime（pip install rapidocr-onnxruntime）")
            return False, self.last_error
        try:
            from rapidocr_onnxruntime import RapidOCR
            self._engine = RapidOCR()
        except Exception as exc:                                 # noqa: BLE001
            self.last_error = f"OCR 引擎初始化失败: {exc}"
            return False, self.last_error
        self.last_error = ""
        return True, None

    def recognize(self, frame):
        """识别地图名区域，返回按行拼接的文本；未识别/不可用返回 None。"""
        self.last_text = ""
        if frame is None:
            return None
        ok, _err = self.ensure_engine()
        if not ok:
            return None
        try:
            arr = _to_bgr(frame)
            if arr is None:
                self.last_error = "帧格式不支持 OCR（需要 BGR/RGB/灰度图）"
                return None
            h, w = arr.shape[:2]
            roi = title_roi_pixels((h, w), self._minimap_roi)
            if roi is None:
                self.last_error = "地图名 ROI 无效（检查 MINIMAP_ROI）"
                return None
            x0, y0, x1, y1 = roi
            crop = _pad_crop(arr[y0:y1, x0:x1], self.padding)
            crop = _resize_for_ocr(crop, self.scale)
            out = self._engine(crop)
            self.calls += 1
            rows = _parse_rapidocr_result(out)
            texts = [text for _y, _x, text, score in rows
                     if score >= self.min_score]
            if not texts:
                self.last_error = ""
                return None
            self.last_text = "\n".join(texts)
            self.last_error = ""
            return self.last_text
        except Exception as exc:                                 # noqa: BLE001
            self.last_error = f"OCR 识别失败: {exc}"
            return None


__all__ = ["DEFAULT_MIN_SCORE", "MapNameOCR", "ocr_available",
           "title_roi_pixels"]
