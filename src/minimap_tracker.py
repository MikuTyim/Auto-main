"""
小地图黄点定位与平台层基准（第四阶段）。

为什么需要小地图：
  · 屏幕绝对 Y 会随镜头跟随滚屏而变化，主角脚底 Y 在跨屏时漂移；
  · 爬梯期间屏幕里角色的 Y 变化不明显（镜头跟着角色走），floor(Y/90) 会把
    上下两层判成同一层，导致“换台完成”迟迟识别不出来；
  · 小地图是固定 UI，主角黄点在其中的 my 与层号基本一一对应，更适合做分层。

设计边界：
  · 只读小地图 ROI 里的黄点，不做任何导航/世界坐标换算；
  · 检测失败返回 valid=False，层基准自动回退到原来的屏幕 floor(Y/90)，
    未配置/关掉小地图也能按第三阶段的方式工作；
  · “怪物是否本层”仍由 monster_state.count_platform_alive 用人物相对高度差
    + x 区间判断，本模块只提供“角色当前在第几层”这个基准。

HSV 区间、ROI 比例、层带宽都需真机标定，见 config.MINIMAP_* 注释。
"""

from __future__ import annotations

import math
from collections import deque

from . import config as cfg
from .monster_state import platform_band

try:
    import cv2
except Exception:                                                # noqa: BLE001
    cv2 = None

try:
    import numpy as np
except Exception:                                                # noqa: BLE001
    np = None


def minimap_roi_points(frame_shape, roi=None):
    """把相对比例 ROI 换成像素 (x1, y1, x2, y2)；取不到有效区域返回 None。

    frame_shape 只要求能取到 [0]/[1]（numpy shape 或 (h, w) 元组都行）。
    """
    try:
        height, width = int(frame_shape[0]), int(frame_shape[1])
    except Exception:                                            # noqa: BLE001
        return None
    if width <= 0 or height <= 0:
        return None
    rx, ry, rw, rh = roi if roi is not None else cfg.MINIMAP_ROI
    try:
        x1 = int(round(float(rx) * width))
        y1 = int(round(float(ry) * height))
        x2 = int(round((float(rx) + float(rw)) * width))
        y2 = int(round((float(ry) + float(rh)) * height))
    except Exception:                                            # noqa: BLE001
        return None
    x1 = max(0, min(x1, width - 1))
    y1 = max(0, min(y1, height - 1))
    x2 = max(x1 + 1, min(x2, width))
    y2 = max(y1 + 1, min(y2, height))
    if x2 - x1 < 2 or y2 - y1 < 2:
        return None
    return (x1, y1, x2, y2)


def _mask_size(mask):
    try:
        height = len(mask)
        width = len(mask[0]) if height else 0
    except Exception:                                            # noqa: BLE001
        return 0, 0
    return int(height), int(width)


def find_self_dot(mask, min_area=None, max_area=None, prefer=None,
                  match_radius=None):
    """在二值掩码里找主角黄点，返回 (cx, cy)（ROI 内坐标）或 None。

    为什么不用“所有黄色像素取重心”：同屏可能有队友/NPC/伤害数字的黄点，
    取重心会被拉偏。这里做 4 邻域连通域，按面积过滤后：
      1) 有上一帧位置 prefer 时，优先选离它最近且不超出 match_radius 的连通域；
      2) 否则选面积最大的连通域。
    mask 支持 numpy.ndarray 或 list[list[int]]：只用 len/index/真值判断，
    这样 Linux 无 numpy/cv2 也能用合成图跑同一套算法。
    """
    min_area = float(cfg.MINIMAP_MIN_AREA if min_area is None else min_area)
    max_area = float(cfg.MINIMAP_MAX_AREA if max_area is None else max_area)
    radius = float(cfg.MINIMAP_MATCH_RADIUS
                   if match_radius is None else match_radius)
    height, width = _mask_size(mask)
    if height <= 0 or width <= 0:
        return None

    seen = bytearray(width * height)
    candidates = []                       # (cx, cy, area)
    for y in range(height):
        row = mask[y]
        for x in range(width):
            index = y * width + x
            if seen[index] or not row[x]:
                continue
            stack = [(x, y)]
            seen[index] = 1
            area = 0
            sum_x = 0.0
            sum_y = 0.0
            while stack:
                cx, cy = stack.pop()
                area += 1
                sum_x += cx
                sum_y += cy
                if cx > 0 and not seen[cy * width + cx - 1] \
                        and mask[cy][cx - 1]:
                    seen[cy * width + cx - 1] = 1
                    stack.append((cx - 1, cy))
                if cx + 1 < width and not seen[cy * width + cx + 1] \
                        and mask[cy][cx + 1]:
                    seen[cy * width + cx + 1] = 1
                    stack.append((cx + 1, cy))
                if cy > 0 and not seen[(cy - 1) * width + cx] \
                        and mask[cy - 1][cx]:
                    seen[(cy - 1) * width + cx] = 1
                    stack.append((cx, cy - 1))
                if cy + 1 < height and not seen[(cy + 1) * width + cx] \
                        and mask[cy + 1][cx]:
                    seen[(cy + 1) * width + cx] = 1
                    stack.append((cx, cy + 1))
            if area < min_area or area > max_area:
                continue
            candidates.append((sum_x / area, sum_y / area, area))

    if not candidates:
        return None
    if prefer is not None:
        try:
            near = [c for c in candidates
                    if math.hypot(c[0] - float(prefer[0]),
                                  c[1] - float(prefer[1])) <= radius]
        except Exception:                                        # noqa: BLE001
            near = []
        if near:
            return min(near, key=lambda c: math.hypot(
                c[0] - float(prefer[0]), c[1] - float(prefer[1])))[:2]
    best = max(candidates, key=lambda c: c[2])
    return (best[0], best[1])


def _fail(reason):
    return {"valid": False, "point": None, "error": str(reason)}


class MinimapTracker:
    """小地图黄点：单帧检测 + 多帧平滑 + 短暂丢失容错。

    对外状态：
      valid   : 当前是否有一个可用的黄点（含丢失容错窗口内沿用的旧点）
      fresh   : 本帧是否真的检测到（valid 但 fresh=False 说明是沿用的）
      stale   : 是否处于“沿用旧点”的容错状态
      point   : 平滑后的 (mx, my)，小地图 ROI 内坐标
      error   : 最近一次失败原因（"disabled"/"no_cv2"/"bad_roi"/"dot_not_found"）
    """

    def __init__(self, roi=None):
        self.roi = roi
        self.point = None
        self.raw = None
        self.valid = False
        self.fresh = False
        self.stale = False
        self.error = "init"
        self.last_valid_at = None
        self.last_roi = None
        self._history = deque(maxlen=max(1, int(cfg.MINIMAP_SMOOTH_FRAMES)))
        self._last_detect = float("-inf")

    # ── 单帧检测（不改变内部平滑状态）──────────────────────────────
    def detect(self, img):
        if not cfg.MINIMAP_ENABLED:
            return _fail("disabled")
        if cv2 is None or np is None:
            return _fail("no_cv2")
        if img is None or getattr(img, "size", 0) == 0:
            return _fail("no_image")
        roi = minimap_roi_points(getattr(img, "shape", ()), self.roi)
        if roi is None:
            return _fail("bad_roi")
        x1, y1, x2, y2 = roi
        try:
            crop = img[y1:y2, x1:x2]
            hsv = cv2.cvtColor(crop, cv2.COLOR_BGR2HSV)
            mask = cv2.inRange(
                hsv, np.array(cfg.MINIMAP_SELF_HSV_LOW, dtype=np.uint8),
                np.array(cfg.MINIMAP_SELF_HSV_HIGH, dtype=np.uint8))
        except Exception as e:                                   # noqa: BLE001
            return _fail(f"mask_error:{e}")
        try:
            point = find_self_dot(mask, prefer=self.raw)
        except Exception as e:                                   # noqa: BLE001
            return _fail(f"dot_error:{e}")
        if point is None:
            return _fail("dot_not_found")
        return {"valid": True, "point": point, "error": ""}

    # ── 每帧更新（带节流、平滑、丢失容错）──────────────────────────
    def update(self, img, now):
        now = float(now)
        self.fresh = False
        if not cfg.MINIMAP_ENABLED:
            self._clear()
            self.error = "disabled"
            return self.snapshot()
        interval = float(cfg.MINIMAP_INTERVAL_SEC)
        if (now - self._last_detect) < interval:
            return self.snapshot()
        self._last_detect = now

        result = self.detect(img)
        self.last_roi = minimap_roi_points(
            getattr(img, "shape", ()) if img is not None else (), self.roi)
        if result["valid"]:
            self.raw = result["point"]
            self._history.append(self.raw)
            self.point = self._median()
            self.last_valid_at = now
            self.valid = True
            self.stale = False
            self.fresh = True
            self.error = ""
            return self.snapshot()

        self.error = result["error"]
        lost = (self.last_valid_at is not None
                and (now - self.last_valid_at)
                <= float(cfg.MINIMAP_LOST_TOLERANCE_SEC))
        if lost and self.point is not None:
            # 短暂丢失（躲技能/UI 闪烁）沿用最后位置，避免分层基准每帧跳变
            self.valid = True
            self.stale = True
        else:
            self._clear()
            self.error = result["error"] or "lost"
        return self.snapshot()

    def layer_key(self):
        """把 my 换算成整数层 key（加偏移，避免和屏幕带号撞车）。"""
        if not self.valid or self.point is None:
            return None
        step = max(1.0, float(cfg.MINIMAP_LAYER_BAND_PX))
        band = int(math.floor(float(self.point[1]) / step))
        return int(cfg.MINIMAP_LAYER_KEY_OFFSET) + band

    def snapshot(self):
        return {
            "valid": self.valid,
            "fresh": self.fresh,
            "stale": self.stale,
            "point": self.point,
            "error": self.error,
            "layer_key": self.layer_key(),
            "roi": self.last_roi,
        }

    # ── 内部 ────────────────────────────────────────────────────────
    def _median(self):
        if not self._history:
            return None
        xs = sorted(p[0] for p in self._history)
        ys = sorted(p[1] for p in self._history)
        mid = len(self._history) // 2
        return (xs[mid], ys[mid])

    def _clear(self):
        self.point = None
        self.raw = None
        self.valid = False
        self.stale = False
        self._history.clear()


class LayerResolver:
    """平台层基准：优先小地图 my，未配置/无效时回退屏幕 floor(脚底Y/带高)。

    band() 返回 (band_key, source)；source ∈ {"minimap", "screen"}，供
    combat_fsm 判断“换台完成”时区分两套坐标，避免小地图中途失效导致误判。
    """

    def __init__(self, roi=None):
        self.minimap = MinimapTracker(roi)
        self.last_roi = None

    def update(self, img, now):
        snapshot = self.minimap.update(img, now)
        self.last_roi = snapshot.get("roi")
        return snapshot

    def band(self, feet_y):
        mode = str(cfg.PLATFORM_LAYER_SOURCE or "auto").strip().lower()
        if mode != "screen" and self.minimap.valid:
            key = self.minimap.layer_key()
            if key is not None:
                return key, "minimap"
        if feet_y is None:
            return None, "screen"
        return platform_band(feet_y), "screen"

    def snapshot(self):
        data = self.minimap.snapshot()
        data["source"] = "minimap" if data.get("valid") else "screen"
        return data
