"""
小地图主角标记定位与平台层基准（第四阶段 / P0-3 / P0-4）。

为什么需要小地图：
  · 屏幕绝对 Y 会随镜头跟随滚屏而变化，主角脚底 Y 在跨屏时漂移；
  · 爬梯期间屏幕里角色的 Y 变化不明显（镜头跟着角色走），floor(Y/90) 会把
    上下两层判成同一层，导致“换台完成”迟迟识别不出来；
  · 小地图是固定 UI，主角标记在其中的 my 与层号基本一一对应，更适合做分层。

P0-3 修复（小地图 ROI 与选点）：
  · ROI 先取面板外框，再按 MINIMAP_ROI_INSET 内缩，剥掉标题栏。标题栏里的
    「★新地图」橙色徽标（约 102..122, 6..17）与地图名是高饱和色，不内缩就会
    被当成角色点，六帧恒为同一个坐标（已复现：MAX_AREA 收紧时锁的就是徽标）；
  · 连续 MINIMAP_STATIC_UI_FRAMES 帧几乎不动的候选点判为 UI，进黑名单；
  · MINIMAP_MATCH_RADIUS 收窄到 20px，上一帧位置（prefer）只在
    MINIMAP_PREFER_TTL_SEC 内有效，避免长期锁死在旧点上。
  · 待验证：黄色 HSV 在仓库附带的六张真机调试图（含 HUD 叠加）上是否还能
    命中真角色点，见 tools/verify_yolo_logic.py【23e】的 [PENDING] 说明。

P0-4 修复（层基准可信度）：
  · LayerResolver.band() 只在 fresh 且非 stale 时才用 minimap 层；
    沿用旧点（stale）或本帧没检测到（fresh=False）一律回退屏幕带号；
  · snapshot() 带 age（距离上次真实检出的秒数），供标定日志打印。

设计边界：
  · 只读小地图 ROI 里的主角标记，不做任何导航/世界坐标换算；
  · 检测失败返回 valid=False，层基准自动回退到屏幕 floor(Y/90)；
  · “怪物是否本层”仍由 monster_state.count_platform_alive 判断，本模块只提供
    “角色当前在第几层”这个基准。

HSV 区间、ROI 比例/内缩、层带宽都需真机标定，见 config.MINIMAP_* 注释。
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


def minimap_roi_points(frame_shape, roi=None, inset=None):
    """把“面板外框 + 内缩”的比例换成像素 (x1, y1, x2, y2)；取不到有效区域返回 None。

    frame_shape 只要求能取到 [0]/[1]（numpy shape 或 (h, w) 元组都行）。
    roi/inset 的四个比例分别是外框 (x, y, w, h) 与内缩 (左, 上, 右, 下)，
    内缩按外框自身宽高计算，所以和分辨率无关。
    """
    try:
        height, width = int(frame_shape[0]), int(frame_shape[1])
    except Exception:                                            # noqa: BLE001
        return None
    if width <= 0 or height <= 0:
        return None
    rx, ry, rw, rh = roi if roi is not None else cfg.MINIMAP_ROI
    li, ti, ri, bi = cfg.MINIMAP_ROI_INSET if inset is None else inset
    try:
        rx = float(rx) + float(li) * float(rw)
        ry = float(ry) + float(ti) * float(rh)
        rw = float(rw) * max(0.0, 1.0 - float(li) - float(ri))
        rh = float(rh) * max(0.0, 1.0 - float(ti) - float(bi))
        x1 = int(round(rx * width))
        y1 = int(round(ry * height))
        x2 = int(round((rx + rw) * width))
        y2 = int(round((ry + rh) * height))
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


def find_self_candidates(mask, min_area=None, max_area=None):
    """返回掩码里所有面积合格的连通域 [(cx, cy, area), ...]。

    为什么不用“所有像素取重心”：同屏可能有队友/NPC/伤害数字的色块，取重心会被
    拉偏。mask 支持 numpy.ndarray 或 list[list[int]]：只用 len/index/真值判断，
    这样 Linux 无 numpy/cv2 也能用合成图跑同一套算法。
    """
    min_area = float(cfg.MINIMAP_MIN_AREA if min_area is None else min_area)
    max_area = float(cfg.MINIMAP_MAX_AREA if max_area is None else max_area)
    height, width = _mask_size(mask)
    if height <= 0 or width <= 0:
        return []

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
    return candidates


def select_self_dot(candidates, prefer=None, match_radius=None, blacklist=None,
                    blacklist_tol=None):
    """从候选点里选出主角点，返回 (cx, cy) 或 None。

    优先级：
      0) 先剔除黑名单里的点（连续多帧不动的 UI，见 MINIMAP_STATIC_UI_*）；
      1) 有上一帧位置 prefer 时，优先选离它最近且不超出 match_radius 的点；
      2) 否则选面积最大的连通域。
    """
    radius = float(cfg.MINIMAP_MATCH_RADIUS
                   if match_radius is None else match_radius)
    tol = float(cfg.MINIMAP_STATIC_UI_TOL_PX
                if blacklist_tol is None else blacklist_tol)
    pool = list(candidates or [])
    blocked = [(float(b[0]), float(b[1])) for b in (blacklist or ())]
    if blocked:
        pool = [c for c in pool
                if all(math.hypot(c[0] - b[0], c[1] - b[1]) > tol
                       for b in blocked)]
    if not pool:
        return None
    if prefer is not None:
        try:
            near = [c for c in pool
                    if math.hypot(c[0] - float(prefer[0]),
                                  c[1] - float(prefer[1])) <= radius]
        except Exception:                                        # noqa: BLE001
            near = []
        if near:
            return min(near, key=lambda c: math.hypot(
                c[0] - float(prefer[0]), c[1] - float(prefer[1])))[:2]
    best = max(pool, key=lambda c: c[2])
    return (best[0], best[1])


def find_self_dot(mask, min_area=None, max_area=None, prefer=None,
                  match_radius=None, blacklist=None):
    """在二值掩码里找主角标记，返回 (cx, cy)（ROI 内坐标）或 None。

    保留旧签名（黑名单可选），内部复用 find_self_candidates/select_self_dot。
    """
    return select_self_dot(
        find_self_candidates(mask, min_area, max_area),
        prefer=prefer, match_radius=match_radius, blacklist=blacklist)


def _fail(reason):
    return {"valid": False, "point": None, "error": str(reason)}


class MinimapTracker:
    """小地图主角标记：单帧检测 + 多帧平滑 + 短暂丢失容错 + 静态 UI 拉黑。

    对外状态：
      valid   : 当前是否有一个可用的标记点（含丢失容错窗口内沿用的旧点）
      fresh   : 本帧是否真的检测到（valid 但 fresh=False 说明是沿用的）
      stale   : 是否处于“沿用旧点”的容错状态
      age     : 距离上次真实检出过了多少秒（None=从未检出）
      point   : 平滑后的 (mx, my)，小地图 ROI 内坐标
      error   : 最近一次失败原因（"disabled"/"no_cv2"/"bad_roi"/"dot_not_found"）
    """

    def __init__(self, roi=None, inset=None):
        self.roi = roi
        self.inset = inset
        self.point = None
        self.raw = None
        self.valid = False
        self.fresh = False
        self.stale = False
        self.error = "init"
        self.last_valid_at = None
        self.last_roi = None
        self.candidates = []           # 最近一帧的候选点 [(cx, cy, area)]
        self.ui_blacklist = []         # 被判定为 UI 的候选点 [(x, y, 过期时刻)]
        self._track = []               # 跨帧候选轨迹 [{"x","y","ax","ay","hits"}]
        self._history = deque(maxlen=max(1, int(cfg.MINIMAP_SMOOTH_FRAMES)))
        self._last_detect = float("-inf")
        self._now = 0.0

    # ── 单帧检测（不改变内部平滑状态；会更新静态 UI 轨迹）─────────────
    def detect(self, img, now=None):
        """单帧检测；now 用于静态 UI 拉黑与 prefer 有效期判定。

        只改“候选轨迹/黑名单”这类检测态，不动 valid/point 等平滑状态。
        """
        now = float(self._now if now is None else now)
        self._now = now
        if not cfg.MINIMAP_ENABLED:
            return _fail("disabled")
        if cv2 is None or np is None:
            return _fail("no_cv2")
        if img is None or getattr(img, "size", 0) == 0:
            return _fail("no_image")
        roi = minimap_roi_points(getattr(img, "shape", ()),
                                 self.roi, self.inset)
        if roi is None:
            return _fail("bad_roi")
        self.last_roi = roi
        x1, y1, x2, y2 = roi
        try:
            crop = img[y1:y2, x1:x2]
            mask = self._mask(crop)
        except Exception as e:                                   # noqa: BLE001
            return _fail(f"mask_error:{e}")
        try:
            candidates = find_self_candidates(mask)
        except Exception as e:                                   # noqa: BLE001
            return _fail(f"dot_error:{e}")
        self.candidates = candidates
        self._update_static_ui(candidates, now)
        point = select_self_dot(candidates, prefer=self._prefer(now),
                                blacklist=self.blacklist_points(now))
        if point is None:
            return _fail("dot_not_found")
        return {"valid": True, "point": point, "error": ""}

    def _mask(self, crop):
        """主角标记掩码：主 HSV 区间 + 可选第二区间（用于 H 环绕，如红色）。"""
        hsv = cv2.cvtColor(crop, cv2.COLOR_BGR2HSV)
        mask = cv2.inRange(
            hsv, np.array(cfg.MINIMAP_SELF_HSV_LOW, dtype=np.uint8),
            np.array(cfg.MINIMAP_SELF_HSV_HIGH, dtype=np.uint8))
        low2 = getattr(cfg, "MINIMAP_SELF_HSV_LOW2", None)
        high2 = getattr(cfg, "MINIMAP_SELF_HSV_HIGH2", None)
        if low2 is not None and high2 is not None:
            mask = cv2.bitwise_or(mask, cv2.inRange(
                hsv, np.array(low2, dtype=np.uint8),
                np.array(high2, dtype=np.uint8)))
        return mask

    # ── 静态 UI 拉黑 ────────────────────────────────────────────────
    def _update_static_ui(self, candidates, now):
        """连续 K 帧几乎不动的候选点判为 UI 并拉黑。

        “不动”按累计漂移判断：候选点离首次出现的位置超过
        MINIMAP_STATIC_UI_TOL_PX 就重新计数，所以慢慢走的主角不会被误判。

        只有“本帧确实出现过候选位移”才拉黑：角色站桩不动时整幅小地图都静止，
        这时静止的是角色自己，拉黑会让层基准掉回屏幕 Y（P0-4 要避免的情况）。
        """
        tol = float(cfg.MINIMAP_STATIC_UI_TOL_PX)
        limit = max(2, int(cfg.MINIMAP_STATIC_UI_FRAMES))
        keep = []
        moved = False
        used = set()
        for cx, cy, _area in candidates:
            hit = None
            for index, item in enumerate(self._track):
                if index in used:
                    continue
                if math.hypot(item["x"] - cx, item["y"] - cy) <= tol:
                    hit = (index, item)
                    break
            if hit is None:
                keep.append({"x": cx, "y": cy, "ax": cx, "ay": cy, "hits": 1})
                continue
            index, item = hit
            used.add(index)
            if math.hypot(item["x"] - cx, item["y"] - cy) > 0.5:
                moved = True
            item["x"], item["y"] = cx, cy
            if math.hypot(cx - item["ax"], cy - item["ay"]) > tol:
                item["ax"], item["ay"] = cx, cy      # 走开了，重新计数
                item["hits"] = 1
            else:
                item["hits"] += 1
            keep.append(item)
        # 上一帧有、本帧没匹配上的候选（通常是主角走开了）也算画面在动
        if len(used) < len(self._track):
            moved = True
        if moved:
            for item in keep:
                if item["hits"] >= limit:
                    self._add_blacklist(item["x"], item["y"], now)
        self._track = keep

    def _add_blacklist(self, x, y, now):
        keep_until = float(now) + float(cfg.MINIMAP_UI_BLACKLIST_TTL_SEC)
        for index, item in enumerate(self.ui_blacklist):
            if math.hypot(item[0] - x, item[1] - y) <= float(
                    cfg.MINIMAP_STATIC_UI_TOL_PX):
                self.ui_blacklist[index] = (item[0], item[1], keep_until)
                return
        self.ui_blacklist.append((x, y, keep_until))

    def blacklist_points(self, now=None):
        """当前仍有效的 UI 黑名单坐标 [(x, y), ...]（顺手清掉过期项）。"""
        now = float(self._now if now is None else now)
        alive = [item for item in self.ui_blacklist if item[2] > now]
        self.ui_blacklist = alive
        return [(item[0], item[1]) for item in alive]

    def _prefer(self, now):
        """上一帧位置只在 MINIMAP_PREFER_TTL_SEC 内参与“就近优先”。"""
        if self.raw is None or self.last_valid_at is None:
            return None
        if (float(now) - float(self.last_valid_at)) > float(
                cfg.MINIMAP_PREFER_TTL_SEC):
            return None
        return self.raw

    # ── 每帧更新（带节流、平滑、丢失容错）──────────────────────────
    def update(self, img, now):
        now = float(now)
        self._now = now
        self.fresh = False
        if not cfg.MINIMAP_ENABLED:
            self._clear()
            self.error = "disabled"
            return self.snapshot()
        interval = float(cfg.MINIMAP_INTERVAL_SEC)
        if (now - self._last_detect) < interval:
            return self.snapshot()
        self._last_detect = now

        result = self.detect(img, now)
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

    def age(self):
        """距离上次真实检出多少秒；从未检出返回 None。"""
        if self.last_valid_at is None:
            return None
        return max(0.0, float(self._now) - float(self.last_valid_at))

    def snapshot(self):
        return {
            "valid": self.valid,
            "fresh": self.fresh,
            "stale": self.stale,
            "age": self.age(),
            "point": self.point,
            "error": self.error,
            "layer_key": self.layer_key(),
            "roi": self.last_roi,
            "candidates": len(self.candidates),
            "ui_blacklist": len(self.blacklist_points(self._now)),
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

    band() 返回 (band_key, source)；source ∈ {"minimap", "screen"}。
    P0-4：只有 fresh（本帧真检出）且非 stale（不是沿用旧点）才用 minimap，
    否则一律回退屏幕带号——沿用的旧点可能已经停在错误层上。
    """

    def __init__(self, roi=None, inset=None):
        self.minimap = MinimapTracker(roi, inset)
        self.last_roi = None

    def update(self, img, now):
        snapshot = self.minimap.update(img, now)
        self.last_roi = snapshot.get("roi")
        return snapshot

    def minimap_trusted(self):
        """本帧的小地图点是否可信到可以拿来做层基准。"""
        mm = self.minimap
        return bool(mm.valid and mm.fresh and not mm.stale)

    def band(self, feet_y):
        mode = str(cfg.PLATFORM_LAYER_SOURCE or "auto").strip().lower()
        if mode != "screen" and self.minimap_trusted():
            key = self.minimap.layer_key()
            if key is not None:
                return key, "minimap"
        if feet_y is None:
            return None, "screen"
        return platform_band(feet_y), "screen"

    def snapshot(self):
        data = self.minimap.snapshot()
        data["source"] = "minimap" if self.minimap_trusted() else "screen"
        return data
