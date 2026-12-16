"""
小地图主角标记定位与平台层基准（第四阶段 / P0-3 / P0-4 / P0-5）。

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

P0-5 修复（层基准可信度 / 画布校验 / 强制模式，2026-12-16）：
  · 可信判据从 fresh 改成 age：band() 用“最近一次真实检出”的时间戳
    last_band_at 与层 key last_band_key，只要 age ≤ MINIMAP_TRUST_AGE_SEC
    就继续返回小地图层。节流帧（10Hz 检测 + 60fps 主循环）本来 fresh=False，
    旧逻辑会在约 5/6 的帧回退屏幕带号，layer_band 每秒翻转近 10 次，
    防掉台 x_bounds 大部分帧为 None（P0）；
  · stale 语义统一：只表示“本周期检测失败，但在 MINIMAP_LOST_TOLERANCE_SEC
    内沿用最后位置”，是否参与分层完全由 age 上限决定，不再自相矛盾；
  · 从丢失恢复时清空平滑历史，避免旧点混进中位数把层 key 卡在旧层（P1）；
  · 画布存在性校验：ROI 平均亮度或暗像素占比过低判 no_canvas，避免小地图被
    关/过图动画/弹窗时，把世界画面里的黄色物块当主角点还报 ok（P1）；
  · 首帧分辨率不符或 ROI 被钳制时 WARNING 一次，snapshot() 带 frame/roi（P1）；
  · PLATFORM_LAYER_SOURCE="minimap" 真正生效：失效时 band()=(None,"minimap")
    且 snapshot 报 valid=False/error="minimap_required"，不再静默回退（P1）；
  · reset() 供换图/换线清空历史与黑名单（P1，本阶段只提供方法，接线在第二步）。

设计边界：
  · 只读小地图 ROI 里的主角标记，不做任何导航/世界坐标换算；
  · 检测失败返回 valid=False，层基准自动回退到屏幕 floor(Y/90)；
  · “怪物是否本层”仍由 monster_state.count_platform_alive 判断，本模块只提供
    “角色当前在第几层”这个基准。

HSV 区间、ROI 比例/内缩、层带宽、画布阈值都需真机标定，见 config.MINIMAP_* 注释。
"""

from __future__ import annotations

import logging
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

logger = logging.getLogger("auto-maple.minimap")


def minimap_roi_points(frame_shape, roi=None, inset=None):
    """把“面板外框 + 内缩”的比例换成像素 (x1, y1, x2, y2)；取不到有效区域返回 None。

    frame_shape 只要求能取到 [0]/[1]（numpy shape 或 (h, w) 元组都行）。
    roi/inset 的四个比例分别是外框 (x, y, w, h) 与内缩 (左, 上, 右, 下)，
    内缩按外框自身宽高计算，所以和分辨率无关。
    """
    report = minimap_roi_report(frame_shape, roi, inset)
    return None if report is None else report["roi"]


def minimap_roi_report(frame_shape, roi=None, inset=None):
    """同 minimap_roi_points，但额外报告原始换算结果与是否被钳制。

    返回 {"roi": (x1,y1,x2,y2), "raw": (x1,y1,x2,y2),
          "clamped": bool, "frame": (宽, 高)}；无效尺寸返回 None。
    “钳制”= 比例换算出的像素越界后被 [0, w/h] 夹住。真机上通常意味着窗口
    不是 1366×768 或 MINIMAP_ROI 标定偏了，必须 WARNING 而不是静默生效
    （旧实现只钳制不告警，会出现一个“合法但偏移”的小 ROI）。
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
    raw = (x1, y1, x2, y2)
    x1 = max(0, min(x1, width - 1))
    y1 = max(0, min(y1, height - 1))
    x2 = max(x1 + 1, min(x2, width))
    y2 = max(y1 + 1, min(y2, height))
    if x2 - x1 < 2 or y2 - y1 < 2:
        return None
    rect = (x1, y1, x2, y2)
    return {"roi": rect, "raw": raw, "clamped": rect != raw,
            "frame": (width, height)}


def canvas_stats(pixels, dark_level=None):
    """ROI 的平均灰度与“暗像素占比”；取不到像素返回 None。

    为什么不用 cv2：无 cv2 的离线环境要能跑同一套判据（同 find_self_candidates）。
    numpy 输入走整图向量化；list[list] 输入逐像素，灰度权重都是 BT.601 整数近似。
    pixels 允许 (h, w, 3) BGR / (h, w) 灰度 / 嵌套 list。
    """
    level = float(cfg.MINIMAP_CANVAS_DARK_LEVEL
                  if dark_level is None else dark_level)
    if pixels is None:
        return None
    try:
        if np is not None and isinstance(pixels, np.ndarray):
            if int(pixels.size) == 0:
                return None
            if pixels.ndim == 2:
                gray = pixels.astype(np.int32)
            else:
                # 整数近似 BT.601：0.114B+0.587G+0.299R，避免整图 float 分配
                blue = pixels[:, :, 0].astype(np.int32)
                green = pixels[:, :, 1].astype(np.int32)
                red = pixels[:, :, 2].astype(np.int32)
                gray = (blue * 29 + green * 150 + red * 77) >> 8
            total = int(gray.size)
            if total <= 0:
                return None
            return (float(gray.mean()),
                    float((gray < level).sum()) / float(total))

        height = len(pixels)
        if not height:
            return None
        width = len(pixels[0])
        if not width:
            return None
        total = 0
        dark = 0
        acc = 0.0
        for y in range(height):
            row = pixels[y]
            for x in range(width):
                px = row[x]
                if isinstance(px, (list, tuple)):
                    blue, green, red = float(px[0]), float(px[1]), float(px[2])
                else:
                    blue = green = red = float(px)
                gray = (29.0 * blue + 150.0 * green + 77.0 * red) / 256.0
                acc += gray
                total += 1
                if gray < level:
                    dark += 1
        if total <= 0:
            return None
        return (acc / total, float(dark) / float(total))
    except Exception:                                            # noqa: BLE001
        return None


def _canvas_ok(mean, dark, min_mean=None, dark_ratio=None):
    """画布双阈值判定（detect 与 canvas_present 共用，避免两处各写一遍）。"""
    floor_mean = float(cfg.MINIMAP_CANVAS_MIN_MEAN
                       if min_mean is None else min_mean)
    floor_dark = float(cfg.MINIMAP_CANVAS_DARK_RATIO
                       if dark_ratio is None else dark_ratio)
    return mean >= floor_mean and dark >= floor_dark


def canvas_present(pixels, min_mean=None, dark_ratio=None, dark_level=None):
    """ROI 里是否还有小地图画布（而不是被关掉后露出的世界画面/黑屏/白屏）。

    两个阈值都必须满足：平均亮度 ≥ MINIMAP_CANVAS_MIN_MEAN，且暗像素占比
    ≥ MINIMAP_CANVAS_DARK_RATIO。默认值刻意保守（只拒绝“几乎全黑”和
    “几乎没有暗像素”两类），因为国服小地图画布本身可能是浅色的，阈值调高
    会把正常小地图判死——真机标定见 config.MINIMAP_CANVAS_* 注释。
    取不到像素时返回 False：宁可这一帧不报 ok，也不把世界画面当画布。
    """
    stats = canvas_stats(pixels, dark_level)
    if stats is None:
        return False
    return _canvas_ok(stats[0], stats[1], min_mean, dark_ratio)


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

    对外状态（fresh/stale 只用于日志与诊断，不再决定层基准是否可信）：
      valid   : 当前是否有一个可用的标记点（含丢失容错窗口内沿用的旧点）
      fresh   : 本帧是否真的检测到（valid 但 fresh=False 说明是沿用的）
      stale   : 本周期检测失败，但在 MINIMAP_LOST_TOLERANCE_SEC 内沿用旧点
      age     : 距离上次真实检出过了多少秒（None=从未检出）
      point   : 平滑后的 (mx, my)，小地图 ROI 内坐标
      band_key/last_band_at : 最近一次真实检出算出的层 key 与其时间戳，
                LayerResolver 用 age ≤ MINIMAP_TRUST_AGE_SEC 判定是否继续采用
      error   : 最近一次失败原因（"disabled"/"no_cv2"/"bad_roi"/"no_canvas"/
                "dot_not_found"/"reset"）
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
        self.last_band_at = None       # 最近一次真实检出并算出层 key 的时刻
        self.last_band_key = None      # 与 last_band_at 配套的层 key
        self.last_roi = None
        self.last_frame_size = None    # 最近一帧 (宽, 高)，供诊断
        self.last_roi_clamped = False  # ROI 是否被钳制（分辨率/标定问题）
        self.canvas = None             # 最近一帧画布统计 (平均亮度, 暗像素占比)
        self.candidates = []           # 最近一帧的候选点 [(cx, cy, area)]
        self.ui_blacklist = []         # 被判定为 UI 的候选点 [(x, y, 过期时刻)]
        self._track = []               # 跨帧候选轨迹 [{"x","y","ax","ay","hits"}]
        self._history = deque(maxlen=max(1, int(cfg.MINIMAP_SMOOTH_FRAMES)))
        self._last_detect = float("-inf")
        self._now = 0.0
        self._had_loss = False         # 上次真实检测失败过 → 恢复时清历史
        self._warned_size = False      # 分辨率告警只打一次
        self._warned_clamp = False     # ROI 钳制告警只打一次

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
        report = minimap_roi_report(getattr(img, "shape", ()),
                                    self.roi, self.inset)
        if report is None:
            return _fail("bad_roi")
        self.last_roi = report["roi"]
        self.last_frame_size = report["frame"]
        self.last_roi_clamped = bool(report["clamped"])
        self._warn_geometry(report)
        x1, y1, x2, y2 = report["roi"]
        try:
            crop = img[y1:y2, x1:x2]
        except Exception as e:                                   # noqa: BLE001
            return _fail(f"crop_error:{e}")
        # 画布存在性校验放在掩码前：小地图被关/过图/弹窗时 ROI 里是世界画面，
        # 黄色物块会被 HSV 命中并当成主角点，必须先否定“这里有小地图”。
        stats = canvas_stats(crop)
        self.canvas = stats
        if stats is None or not _canvas_ok(stats[0], stats[1]):
            self.candidates = []
            return _fail("no_canvas")
        try:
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

    def _warn_geometry(self, report):
        """首帧分辨率不符 / ROI 被钳制各 WARNING 一次（不刷屏，但绝不静默）。"""
        frame = report["frame"]
        try:
            base = (int(cfg.BAR_BASE_SIZE[0]), int(cfg.BAR_BASE_SIZE[1]))
        except Exception:                                        # noqa: BLE001
            base = (1366, 768)
        if not self._warned_size and frame != base:
            logger.warning("小地图基准分辨率不符：frame=%dx%d 基准=%dx%d；"
                           "ROI 按比例换算后可能偏小/偏移，请确认游戏窗口化 "
                           "1366×768 且系统缩放 100%%", frame[0], frame[1],
                           base[0], base[1])
            self._warned_size = True
        if report["clamped"] and not self._warned_clamp:
            logger.warning("小地图 ROI 越界已被钳制：raw=%s → roi=%s frame=%dx%d；"
                           "MINIMAP_ROI/MINIMAP_ROI_INSET 需真机重新标定",
                           report["raw"], report["roi"], frame[0], frame[1])
            self._warned_clamp = True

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
            # 节流帧：只更新时钟，valid/stale/point/last_band_* 全部沿用。
            # 层基准的可信度由 band() 按 age 判定，这里绝不能把 fresh 之外的
            # 任何状态改坏，否则 60fps 下约 5/6 帧会翻回屏幕带号（P0）。
            return self.snapshot()
        self._last_detect = now

        result = self.detect(img, now)
        if result["valid"]:
            if self._had_loss:
                # 从丢失恢复：旧点已经过时，再混进中位数会让层 key 卡在旧层（P1）
                self._history.clear()
                self._had_loss = False
            self.raw = result["point"]
            self._history.append(self.raw)
            self.point = self._median()
            self.last_valid_at = now
            self.last_band_at = now
            self.last_band_key = self._band_key(self.point)
            self.valid = True
            self.stale = False
            self.fresh = True
            self.error = ""
            return self.snapshot()

        self._had_loss = True
        self.error = result["error"]
        lost = (self.last_valid_at is not None
                and (now - self.last_valid_at)
                <= float(cfg.MINIMAP_LOST_TOLERANCE_SEC))
        if lost and self.point is not None:
            # 丢失容错：沿用最后位置。stale=True 只用于日志/诊断；
            # 能不能继续做层基准由 band() 按 age ≤ MINIMAP_TRUST_AGE_SEC 判定，
            # 所以这里不再表达“旧点一律不可信”（旧注释与行为自相矛盾）。
            self.valid = True
            self.stale = True
        else:
            self._clear()
            self.error = result["error"] or "lost"
        return self.snapshot()

    def _band_key(self, point):
        """把 ROI 内 my 换算成整数层 key（加偏移，避免和屏幕带号撞车）。"""
        if point is None:
            return None
        step = max(1.0, float(cfg.MINIMAP_LAYER_BAND_PX))
        band = int(math.floor(float(point[1]) / step))
        return int(cfg.MINIMAP_LAYER_KEY_OFFSET) + band

    def layer_key(self):
        """当前平滑点的层 key；不可用时 None。"""
        if not self.valid or self.point is None:
            return None
        return self._band_key(self.point)

    def trusted_band_key(self):
        """最近一次真实检出的层 key（没有真实检出时退回当前 point 的 key）。

        节流帧与丢失容错帧都返回同一个 key：层基准不随“本帧是否检测”抖动。
        """
        if self.last_band_key is not None:
            return self.last_band_key
        return self.layer_key()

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
            "raw": self.raw,
            "error": self.error,
            "layer_key": self.layer_key(),
            "band_key": self.last_band_key,
            "roi": self.last_roi,
            "roi_clamped": bool(self.last_roi_clamped),
            "frame": self.last_frame_size,
            "canvas": self.canvas,
            "candidates": len(self.candidates),
            "ui_blacklist": len(self.blacklist_points(self._now)),
        }

    def reset(self):
        """换图/换线后清空全部检测态（第二步在换图时调用，本阶段只提供方法）。

        清 raw/_history/ui_blacklist/last_valid_at/last_band*/节流计时：清完必须
        重新真实检出才会重建层基准，避免把上一张图的点/黑名单带进新图。
        返回 reset 后的 snapshot（valid=False、error="reset"、age=None）。
        """
        self.point = None
        self.raw = None
        self.valid = False
        self.fresh = False
        self.stale = False
        self.error = "reset"
        self.last_valid_at = None
        self.last_band_at = None
        self.last_band_key = None
        self.last_roi = None
        self.last_roi_clamped = False
        self.canvas = None
        self.candidates = []
        self.ui_blacklist = []
        self._track = []
        self._history.clear()
        self._had_loss = False
        self._last_detect = float("-inf")
        self._now = 0.0
        return self.snapshot()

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
        self.last_band_key = None
        self._history.clear()


class LayerResolver:
    """平台层基准：优先小地图 my，未配置/失效时回退屏幕 floor(脚底Y/带高)。

    band() 返回 (band_key, source)：
      · source="minimap" 且 band_key 非 None：band_key 是
        MINIMAP_LAYER_KEY_OFFSET + 层号（>1000，与屏幕带号不撞车）；
      · source="screen"：band_key = floor(脚底Y / PLATFORM_BAND_PX)，
        feet_y 为 None 时 band_key 也是 None；
      · PLATFORM_LAYER_SOURCE="minimap"（强制）且小地图不可信时返回
        (None, "minimap")，snapshot() 同时报 valid=False/error="minimap_required"，
        由上层暂停/告警——不再静默回退屏幕带号。

    可信判据（P0-5）：最近一次真实检出的 age ≤ MINIMAP_TRUST_AGE_SEC，不看
    fresh。节流帧（MINIMAP_INTERVAL_SEC=0.1、主循环 60fps）本来 fresh=False，
    按 fresh 判定会让约 5/6 帧翻回屏幕带号。stale 只是“沿用旧点”的诊断标记。
    """

    def __init__(self, roi=None, inset=None):
        self.minimap = MinimapTracker(roi, inset)
        self.last_roi = None

    def mode(self):
        """当前配置的分层来源：minimap / screen / auto。"""
        return str(cfg.PLATFORM_LAYER_SOURCE or "auto").strip().lower()

    def update(self, img, now):
        snapshot = self.minimap.update(img, now)
        self.last_roi = snapshot.get("roi")
        return self._reported(snapshot)

    def reset(self):
        """换图/换线入口：清空小地图所有检测态，返回 reset 后的 snapshot。

        语义与 MinimapTracker.reset() 一致：调用后 band() 在 auto 模式下回退
        屏幕带号、在 minimap 强制模式下返回 (None,"minimap") 且报
        error="minimap_required"，直到下一次真实检出。
        """
        snapshot = self.minimap.reset()
        self.last_roi = snapshot.get("roi")
        return self._reported(snapshot)

    def minimap_trusted(self):
        """最近一次真实检出是否还在信任窗口内（不看 fresh，避免节流帧翻 source）。"""
        mm = self.minimap
        if not mm.valid or mm.point is None:
            return False
        age = mm.age()
        if age is None:
            # 没有时间基准（外部直接注入 valid+point 的离线单测/旧状态）时退回
            # 旧判据；生产路径只要检出成功就会写 last_valid_at，不会走到这里。
            return bool(mm.fresh and not mm.stale)
        return age <= float(cfg.MINIMAP_TRUST_AGE_SEC)

    def _screen(self, feet_y):
        if feet_y is None:
            return None, "screen"
        return platform_band(feet_y), "screen"

    def _reported(self, data):
        """把“强制小地图但不可信”写进快照，供 diagnose/上层暂停告警。"""
        data = dict(data)
        forced = self.mode() == "minimap"
        trusted = self.minimap_trusted()
        data["source"] = "minimap" if (forced or trusted) else "screen"
        if forced and not trusted:
            data["valid"] = False
            data["error"] = "minimap_required"
        return data

    def band(self, feet_y):
        mode = self.mode()
        if mode == "screen":
            return self._screen(feet_y)
        if self.minimap_trusted():
            key = self.minimap.trusted_band_key()
            if key is not None:
                return key, "minimap"
        if mode == "minimap":
            # 强制只用小地图：给 None 而不是屏幕带号，避免上层继续按屏幕分层
            return None, "minimap"
        return self._screen(feet_y)

    def snapshot(self):
        return self._reported(self.minimap.snapshot())
