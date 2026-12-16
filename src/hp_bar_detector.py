"""HP 血条读数器（只做检测，不做喝药/战斗决策）。

为什么单独成模块：
  ui_detector.UIDetector.detect_hp_bar 用“彩色像素数 / ROI 总像素数”估血量，
  ROI 里只要有外框留白或被挡住就会系统性偏低；而且它永远返回一个数字
  （读不到时返回 1.0），上层无法区分“满血”和“没读到”。
  本模块不改 ui_detector，作为更严格的读数器并存，只回答一个问题：
  “这一帧 HP 条的实际填充比例是多少，这个读数有多可信”。

  MP 条检测逻辑与 HP 完全同构，只是色相不同：给 cfg["hue_ranges"] 传蓝色区间
  （例如 ((100, 130),)）即可复用，所以本模块没有为 MP 再抄一份代码。

接入点（交给拓野接线，本模块不动 controller.py / main.py / UI）：
  main.AutoMapleStory.run 目前是
      self.hp_percent, self.mp_percent = self.ui_detector.detect_both(img)
  改成：
      reading = detect_hp_bar(img)              # 默认 ROI = config.HP_BAR_REGION
      if reading.valid:
          self.hp_percent = reading.ratio       # 0~1
      else:
          # 读不到时不要写 0/1，保持上一次有效值，并把 reading.reason 记日志；
          # controller.auto_heal 只认比例，是否喝药仍由它决定。
  默认 ROI 与旧实现同源（config.HP_BAR_REGION + BAR_BASE_SIZE），
  所以接线后读数可以直接和旧值对比（建议先只打日志、不替换决策）。

分辨率：ROI 以 1366x768 为基准按帧宽高比例换算（复用 UIDetector.scale_region），
不把 1920x1080 的条当成 105x14 的固定像素。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Optional, Tuple

import cv2
import numpy as np

from . import config as cfg
from .config import BAR_BASE_SIZE, HP_BAR_REGION
from .ui_detector import UIDetector


@dataclass(frozen=True)
class BarReading:
    """一次血条读数。valid=False 时 ratio 必为 None（不猜比例）。"""

    ratio: Optional[float] = None
    confidence: float = 0.0
    valid: bool = False
    bbox: Optional[Tuple[int, int, int, int]] = None   # 帧内绝对坐标 (x1,y1,x2,y2)，右下开区间
    method: str = "none"
    reason: str = "unset"

    def as_dict(self) -> Dict[str, Any]:
        """给上层打日志用（不参与检测逻辑）。"""
        return {
            "ratio": None if self.ratio is None else round(self.ratio, 3),
            "confidence": round(self.confidence, 3),
            "valid": self.valid,
            "bbox": self.bbox,
            "method": self.method,
            "reason": self.reason,
        }


# ── 阈值：默认值都按 1366x768 下 105x14 的条标定，换分辨率不影响（ROI 会缩放）──
# 这些值没有真机日志前都算“待校准”，调之前先存一帧截图用 build_fill_mask() 看掩码。
DEFAULT_CFG: Dict[str, Any] = {
    "base_size": BAR_BASE_SIZE,          # ROI 坐标的基准分辨率
    "roi": HP_BAR_REGION,                # 默认复用 config 的 HP 条区域
    "relative_roi": False,               # 显式 roi 默认按绝对像素解释
    # HP 条是红色，渐变会往橙/偏粉走；四个区间覆盖常见国服配色
    "hue_ranges": ((0, 12), (168, 180), (13, 25), (150, 167)),
    "min_sat": 90,                       # 低饱和=灰白外框/文字，不能算血
    "min_val": 70,                       # 太暗的红（阴影/空槽底）不算血
    "band_row_frac": 0.35,               # 行内红像素达到该行峰值的比例 → 属于条体
    "fill_col_frac": 0.45,               # 列内纵向红色占比 → 这一列“有血”
    "min_fill_run": 2,                   # 连续有血列少于此数视为噪点
    "empty_col_frac": 0.60,
    "dark_v_max": 105,                   # 空槽/暗底判定：亮度与饱和度上限
    "dark_s_max": 95,
    "light_v_min": 130,                  # 外框/亮色留白判定：亮度下限
    "light_s_max": 90,
    "max_inset_frac": 0.15,              # 每端最多收缩多少（防止误吃被遮挡的条端）
    "min_track_w": 24,                   # 缩放后 ROI 宽度下限
    "min_band_h": 3,                     # 条体高度下限
    "min_band_frac": 0.45,               # 条体高度占 ROI 高度的合理比例
    "empty_dark_frac": 0.55,             # 空血条：暗槽像素占比下限
    "min_structure_std": 5.0,            # ROI 亮度标准差下限（纯黑/纯色帧视为没条）
    "occlusion_cover": 0.85,             # 填充段内被挖空的比例 → 判定为遮挡
    "agree_tol": 0.10,                   # 列法与像素法允许的差异
    "min_confidence": 0.45,              # 低于此值直接 valid=False
}


# ── 配置/ROI ────────────────────────────────────────────────────────
def _merge_cfg(cfg: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    merged = dict(DEFAULT_CFG)
    if cfg:
        merged.update({k: v for k, v in dict(cfg).items() if k in DEFAULT_CFG})
        # 允许把 hue_ranges 写成单个区间 (lo, hi)，接线时不容易写错
        hr = merged.get("hue_ranges")
        if hr and isinstance(hr[0], (int, float)):
            merged["hue_ranges"] = (tuple(hr),)
    return merged


def _roi_values(spec) -> Optional[Tuple[float, float, float, float]]:
    """dict / 四元组 → (x, y, w, h) 原始数值（不取整，供相对比例换算用）。"""
    try:
        if isinstance(spec, dict):
            return (float(spec["x"]), float(spec["y"]),
                    float(spec["width"]), float(spec["height"]))
        x, y, w, h = spec
        return (float(x), float(y), float(w), float(h))
    except (KeyError, TypeError, ValueError):
        return None


def _roi_tuple(spec) -> Optional[Tuple[int, int, int, int]]:
    """dict / 四元组 → 绝对像素 (x, y, w, h)；不认识就返回 None。"""
    vals = _roi_values(spec)
    if vals is None:
        return None
    return tuple(int(round(v)) for v in vals)


def _region_dict(spec) -> Dict[str, Any]:
    """给 UIDetector.scale_region 用的 %x/%y/width/height 形式。"""
    if isinstance(spec, dict):
        return {"x": spec["x"], "y": spec["y"],
                "width": spec["width"], "height": spec["height"]}
    x, y, w, h = spec
    return {"x": x, "y": y, "width": w, "height": h}


def _looks_relative(x: float, y: float, w: float, h: float) -> bool:
    """全为小数且右下角仍在 (1,1) 内 → 判定为相对比例 ROI。"""
    return (0.0 <= x and 0.0 <= y and w > 0 and h > 0
            and (x + w) <= 1.0 and (y + h) <= 1.0)


def _relative_to_pixels(vals, frame_w: int, frame_h: int) -> Optional[Tuple[int, int, int, int]]:
    rx, ry, rw, rh = vals
    if rw <= 0 or rh <= 0 or rw > 1.0 or rh > 1.0:
        return None
    return (int(round(rx * frame_w)), int(round(ry * frame_h)),
            max(1, int(round(rw * frame_w))), max(1, int(round(rh * frame_h))))


def _resolve_roi(frame_w: int, frame_h: int, roi, cfg, frame) -> Optional[Tuple[int, int, int, int]]:
    """把 ROI 统一换算成当前帧绝对像素。

    roi=None  → 用 cfg["roi"]（默认 config.HP_BAR_REGION），按基准分辨率缩放；
    roi=dict  → 带 relative 或四个值都 ≤1 时按帧比例换算，否则为绝对像素；
    roi=tuple → 同上（四元组无法携带 relative 标志，用全 ≤1 的小数表示比例）。
    """
    if roi is None:
        spec = cfg.get("roi") or HP_BAR_REGION
        vals = _roi_values(spec)
        if vals is None:
            return None
        if _looks_relative(*vals):
            return _relative_to_pixels(vals, frame_w, frame_h)
        base_w, base_h = cfg["base_size"]
        if (int(base_w), int(base_h)) != (int(frame_w), int(frame_h)):
            # 复用 ui_detector 的缩放，保证新旧两条链路的 ROI 完全一致
            scaled = UIDetector.scale_region(_region_dict(spec), frame)
            return (int(scaled["x"]), int(scaled["y"]),
                    int(scaled["width"]), int(scaled["height"]))
        return _roi_tuple(spec)

    vals = _roi_values(roi)
    if vals is None:
        return None
    relative = bool(cfg.get("relative_roi", False))
    if isinstance(roi, dict) and "relative" in roi:
        relative = bool(roi["relative"])
    elif not relative and _looks_relative(*vals):
        relative = True

    if relative:
        return _relative_to_pixels(vals, frame_w, frame_h)
    return tuple(int(round(v)) for v in vals)


def _as_bgr(frame):
    """统一成 3 通道 BGR；不认识/空帧返回 None。"""
    if frame is None or not hasattr(frame, "shape") or getattr(frame, "size", 0) == 0:
        return None
    if frame.ndim != 3:
        return None
    channels = frame.shape[2]
    if channels == 4:
        return cv2.cvtColor(frame, cv2.COLOR_BGRA2BGR)
    if channels != 3:
        return None
    return frame


def _locate(frame, roi, cfg):
    """ROI 解析 + 裁剪，返回 ((roi_img, (x, y, w, h)), reason)。"""
    frame_h, frame_w = frame.shape[:2]
    rect = _resolve_roi(frame_w, frame_h, roi, cfg, frame)
    if rect is None:
        return None, "bad_roi"
    x, y, w, h = rect
    if w <= 0 or h <= 0:
        return None, "bad_roi"
    # 只容忍取整带来的 2px 溢出；真溢出说明 ROI 已经不在画面里，读数没有意义
    if x < -2 or y < -2 or (x + w) > frame_w + 2 or (y + h) > frame_h + 2:
        return None, "roi_out_of_frame"
    x0 = max(0, min(x, frame_w - 1))
    y0 = max(0, min(y, frame_h - 1))
    x1 = max(x0 + 1, min(x + w, frame_w))
    y1 = max(y0 + 1, min(y + h, frame_h))
    return (frame[y0:y1, x0:x1], (x0, y0, x1 - x0, y1 - y0)), ""


# ── 掩码 ────────────────────────────────────────────────────────────
def _fill_mask(roi_bgr, cfg) -> Tuple[np.ndarray, np.ndarray]:
    """ROI 内的“血色”掩码。HSV 色相 + 饱和度/亮度下限，闭运算补掉渐变的细缝。"""
    hsv = cv2.cvtColor(roi_bgr, cv2.COLOR_BGR2HSV)
    sat = int(cfg["min_sat"])
    val = int(cfg["min_val"])
    mask = np.zeros(hsv.shape[:2], dtype=np.uint8)
    for lo, hi in cfg["hue_ranges"]:
        mask |= cv2.inRange(hsv,
                            np.array([int(lo), sat, val], dtype=np.uint8),
                            np.array([int(hi), 255, 255], dtype=np.uint8))
    if mask.any():
        mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((3, 3), np.uint8))
    return mask, hsv


def build_fill_mask(frame_bgr, roi=None, cfg=None):
    """调试用：返回 (mask, (x, y, w, h))，mask 与 ROI 同尺寸、0/255。

    真机调阈值时先存一帧截图，把 mask 画出来看血/框/底各落在哪，
    再决定改 hue_ranges / min_sat / min_val，不要凭感觉调。
    """
    conf = _merge_cfg(cfg)
    frame = _as_bgr(frame_bgr)
    if frame is None:
        return None, None
    located, _ = _locate(frame, roi, conf)
    if located is None:
        return None, None
    roi_img, rect = located
    mask, _ = _fill_mask(roi_img, conf)
    return mask, rect


# ── 工具 ────────────────────────────────────────────────────────────
def _drop_short_runs(flags: np.ndarray, min_len: int) -> np.ndarray:
    """去掉长度 < min_len 的连续 True 段（抗 1px 红点噪点）。"""
    if min_len <= 1 or not flags.any():
        return flags
    out = flags.copy()
    idx = np.flatnonzero(flags)
    start = prev = int(idx[0])
    for cur in idx[1:]:
        cur = int(cur)
        if cur != prev + 1:
            if prev - start + 1 < min_len:
                out[start:prev + 1] = False
            start = cur
        prev = cur
    if prev - start + 1 < min_len:
        out[start:prev + 1] = False
    return out


def _inner_bounds(hsv: np.ndarray, band: Tuple[int, int], cfg) -> Tuple[int, int]:
    """收缩到条体真正的内容区（去掉外框和亮色留白）。

    为什么需要：config 的 HP_BAR_REGION 是人工圈的，通常比条宽 1~3px；
    直接拿 ROI 宽度当分母时满血只能读到 0.97 左右，半血偏小。
    这里只在两端确实是“亮且不饱和”的细边/留白时才收缩，且每端最多
    收缩 max_inset_frac，避免把被遮挡的条端当成留白（高估会导致该喝药不喝）。
    """
    sub = hsv[band[0]:band[1] + 1, :, :]
    val = sub[:, :, 2].astype(np.float32).mean(axis=0)
    sat = sub[:, :, 1].astype(np.float32).mean(axis=0)
    light = (val >= float(cfg["light_v_min"])) & (sat <= float(cfg["light_s_max"]))
    width = int(val.size)
    limit = int(max(1, round(float(cfg["max_inset_frac"]) * width)))
    left = 0
    while left < limit and light[left]:
        left += 1
    right = width - 1
    while right > width - 1 - limit and light[right]:
        right -= 1
    if right - left + 1 < 6:
        return 0, width - 1
    return left, right


def _invalid(reason: str, method: str = "none", confidence: float = 0.0) -> BarReading:
    return BarReading(ratio=None, confidence=float(confidence), valid=False,
                      bbox=None, method=method, reason=reason)


# ── 主入口 ──────────────────────────────────────────────────────────
def detect_hp_bar(frame_bgr, roi=None, cfg=None) -> BarReading:
    """检测 HP 条填充比例，只在 ROI 内扫描。

    Args:
        frame_bgr: 截帧（BGR 或 BGRA，numpy）。
        roi: None=用 config.HP_BAR_REGION（按 1366x768 缩放）；
             dict {"x","y","width","height"[,"relative"]} 或四元组 (x,y,w,h)；
             绝对像素或相对帧比例（0~1）。
        cfg: 覆盖 DEFAULT_CFG 的少量键（hue_ranges/min_sat/... 见 DEFAULT_CFG）。

    Returns:
        BarReading。valid=False 时 ratio 为 None，上层据此不喝药。
    """
    conf = _merge_cfg(cfg)
    frame = _as_bgr(frame_bgr)
    if frame is None:
        return _invalid("empty_frame")

    located, reason = _locate(frame, roi, conf)
    if located is None:
        return _invalid(reason)
    roi_img, (rx, ry, rw, rh) = located
    if rw < int(conf["min_track_w"]) or rh < int(conf["min_band_h"]):
        return _invalid("roi_too_small")

    mask, hsv = _fill_mask(roi_img, conf)

    # 1) 条体上下边界：优先用红像素的行分布；没有红（空血）则用暗槽行
    row_pix = mask.sum(axis=1) / 255.0
    peak = float(row_pix.max()) if row_pix.size else 0.0
    band = None
    if peak >= 1.0:
        rows = np.flatnonzero(row_pix >= max(1.0, float(conf["band_row_frac"]) * peak))
        if rows.size:
            band = (int(rows[0]), int(rows[-1]))
    dark = ((hsv[:, :, 2] <= int(conf["dark_v_max"]))
            & (hsv[:, :, 1] <= int(conf["dark_s_max"])))
    if band is None:
        rows = np.flatnonzero(dark.mean(axis=1) >= 0.5)
        band = (int(rows[0]), int(rows[-1])) if rows.size else (0, rh - 1)
    band_h = band[1] - band[0] + 1
    if band_h < int(conf["min_band_h"]):
        return _invalid("band_too_thin")

    # 2) 水平内容区（去外框/亮留白），之后的列分析只在这里面做
    left, right = _inner_bounds(hsv, band, conf)
    track_w = right - left + 1
    if track_w < 4:
        return _invalid("roi_too_small")

    sub = mask[band[0]:band[1] + 1, left:right + 1]
    col_cov = sub.sum(axis=0) / 255.0 / float(band_h)
    filled = col_cov >= float(conf["fill_col_frac"])
    filled = _drop_short_runs(filled, int(conf["min_fill_run"]))

    # 3) 空血：没有任何“有血”的列 → 只有在确认这是条槽时才给 0.0
    if not filled.any():
        dark_frac = float(dark[band[0]:band[1] + 1, left:right + 1].mean())
        structure = float(hsv[:, :, 2].std())     # 整块 ROI 的结构强度（外框/文字/渐变）
        if dark_frac < float(conf["empty_dark_frac"]):
            return _invalid("no_fill_signal")     # ROI 里既没血也不像空槽：多半 ROI 错了
        if structure < float(conf["min_structure_std"]):
            return _invalid("no_structure")       # 纯黑/纯色帧（窗口最小化/黑屏）
        score = min(0.75, 0.35 + 0.28 * dark_frac
                    + (0.05 if structure >= 12.0 else 0.0))
        if score < float(conf["min_confidence"]):
            return _invalid("low_confidence", "empty_track", score)
        bbox = (rx + left, ry + band[0], rx + right + 1, ry + band[1] + 1)
        return BarReading(ratio=0.0, confidence=score, valid=True, bbox=bbox,
                          method="empty_track", reason="empty_track")

    # 4) 有血：以“最右有血列”定比例。条从左往右填，所以中间被挡（挖空）
    #    不影响右边界；左端被挡时比例依然对，只是置信度降。
    idx = np.flatnonzero(filled)
    fill_left, fill_right = int(idx[0]), int(idx[-1])
    filled_cnt = int(filled.sum())
    span = fill_right - fill_left + 1
    coverage = filled_cnt / float(span)

    ratio_col = (fill_right + 1) / float(track_w)
    ratio_px = (float(sub.sum()) / 255.0) / float(track_w * band_h)
    ratio = float(min(1.0, max(0.0, ratio_col)))

    occluded = coverage < float(conf["occlusion_cover"])
    left_ok = fill_left <= max(1, int(round(0.06 * track_w)))
    edge_gap = fill_right + 2
    if edge_gap < track_w:
        edge_sharp = bool(col_cov[fill_right] >= 0.6 and col_cov[edge_gap] < 0.30)
    else:
        edge_sharp = True                        # 顶到右缘=满血，边界天然确定
    agree = abs(ratio_col - ratio_px) <= float(conf["agree_tol"])
    uniform = float(np.median(col_cov[fill_left:fill_right + 1])) >= 0.7
    tall = band_h >= float(conf["min_band_frac"]) * rh

    score = (0.40
             + 0.12 * float(left_ok)
             + 0.12 * float(edge_sharp)
             + 0.16 * float(agree)
             + 0.08 * float(uniform)
             + 0.10 * float(tall)
             - 0.20 * float(occluded))
    score = float(min(0.95, max(0.0, score)))

    parts = []
    if occluded:
        parts.append("occluded")
    if not left_ok:
        parts.append("left_end_hidden")
    if not edge_sharp:
        parts.append("soft_edge")
    if not agree:
        parts.append("px_mismatch")
    reason = "ok" if not parts else "ok:" + "+".join(parts)

    bbox = (rx + left + fill_left, ry + band[0],
            rx + left + fill_right + 1, ry + band[1] + 1)
    if score < float(conf["min_confidence"]):
        return _invalid("low_confidence:" + reason, "column", score)
    return BarReading(ratio=ratio, confidence=score, valid=True, bbox=bbox,
                      method="column", reason=reason)


# ═══════════════════════════════════════════════════════════════════
# 以下为七阶段线（第三阶段）的“怪物血条局部 ROI 检测”实现，与上面
# main 线的整条 HP/MP UI 读数器（BarReading / detect_hp_bar）并存。
# 两套实现职责不同、API 不重叠：
#   · 上方：读屏幕底部玩家自己的 HP/MP 条（整条 UI 区域，按基准分辨率缩放）；
#   · 下方：只对 YOLO 怪物框正上方裁一条窄 ROI，判断该怪是否显血与残血比例。
# 共用同一份 config（MONSTER_HP_* / MONSTER_HP_DYING_RATIO 等）。
# ═══════════════════════════════════════════════════════════════════

def monster_hp_roi(box, frame_width, frame_height,
                   offset_y=None, height=None, expand_x=None):
    """按怪物框算血条 ROI；返回 (x1, y1, x2, y2) 或 None。

    box 支持 Detection 或 (x1, y1, x2, y2)；ROI 底边在框顶上方 offset_y 处，
    ROI 高度 height，左右各扩 expand_x。所有坐标按画面裁边。
    """
    if box is None:
        return None
    if hasattr(box, "x1"):
        bx1, by1, bx2 = float(box.x1), float(box.y1), float(box.x2)
    else:
        try:
            bx1, by1, bx2 = float(box[0]), float(box[1]), float(box[2])
        except Exception:                                        # noqa: BLE001
            return None
    offset = float(cfg.MONSTER_HP_OFFSET_Y if offset_y is None else offset_y)
    h = float(cfg.MONSTER_HP_HEIGHT if height is None else height)
    ex = float(cfg.MONSTER_HP_EXPAND_X if expand_x is None else expand_x)
    if frame_width and frame_height:
        x1 = max(0, int(round(bx1 - ex)))
        x2 = min(int(frame_width), int(round(bx2 + ex)))
        y2 = max(0, int(round(by1 - offset)))
        y1 = max(0, int(round(y2 - h)))
    else:
        x1, x2 = int(round(bx1 - ex)), int(round(bx2 + ex))
        y2 = int(round(by1 - offset))
        y1 = int(round(y2 - h))
    if x2 <= x1 or y2 <= y1:
        return None
    return x1, y1, x2, y2


def hp_ratio_from_width(colored_width, track_width):
    """剩余比例 = 着色宽度 / 血条满宽，夹在 0~1；宽度非法返回 None。"""
    try:
        track = float(track_width)
        colored = float(colored_width)
    except Exception:                                            # noqa: BLE001
        return None
    if track <= 0.0 or colored < 0.0:
        return None
    return max(0.0, min(1.0, colored / track))


def is_dying_ratio(hp_ratio, threshold=None):
    """比例 ≤ 阈值即判将死；None（未测出）不猜。"""
    if hp_ratio is None:
        return False
    limit = float(cfg.MONSTER_HP_DYING_RATIO if threshold is None
                  else threshold)
    return float(hp_ratio) <= limit


class MonsterHPBarDetector:
    """对每个怪物框做局部血条检测（七阶段线）。"""

    def __init__(self):
        self.enabled = bool(cfg.MONSTER_HP_ENABLED)

    def detect(self, img, box):
        """返回 {has_hp_bar, hp_ratio, valid, error}。"""
        if not cfg.MONSTER_HP_ENABLED:
            return {"has_hp_bar": False, "hp_ratio": None,
                    "valid": False, "error": "disabled"}
        if img is None or cv2 is None or np is None:
            return {"has_hp_bar": False, "hp_ratio": None,
                    "valid": False, "error": "no_cv2"}
        try:
            frame_h, frame_w = img.shape[:2]
        except Exception:                                        # noqa: BLE001
            return {"has_hp_bar": False, "hp_ratio": None,
                    "valid": False, "error": "invalid_image"}
        roi_box = monster_hp_roi(box, frame_w, frame_h)
        if roi_box is None:
            return {"has_hp_bar": False, "hp_ratio": None,
                    "valid": False, "error": "bad_roi"}
        x1, y1, x2, y2 = roi_box
        roi = img[y1:y2, x1:x2]
        if roi is None or getattr(roi, "size", 0) == 0:
            return {"has_hp_bar": False, "hp_ratio": None,
                    "valid": False, "error": "bad_roi"}
        try:
            hsv = cv2.cvtColor(roi, cv2.COLOR_BGR2HSV)
            low = np.array(cfg.MONSTER_HP_HSV_LOW, dtype=np.uint8)
            high = np.array(cfg.MONSTER_HP_HSV_HIGH, dtype=np.uint8)
            mask = cv2.inRange(hsv, low, high)
            low2 = np.array(cfg.MONSTER_HP_HSV_LOW2, dtype=np.uint8)
            high2 = np.array(cfg.MONSTER_HP_HSV_HIGH2, dtype=np.uint8)
            mask2 = cv2.inRange(hsv, low2, high2)
            mask = cv2.bitwise_or(mask, mask2)
            contours = cv2.findContours(
                mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
            contours = contours[0] if len(contours) == 2 else contours[1]
        except Exception as e:                                   # noqa: BLE001
            return {"has_hp_bar": False, "hp_ratio": None,
                    "valid": False, "error": f"{type(e).__name__}: {e}"}

        best_width = 0
        for contour in contours or ():
            try:
                _x, _y, bw, bh = cv2.boundingRect(contour)
                if bw <= 0 or bh <= 0:
                    continue
                if bh < int(cfg.MONSTER_HP_MIN_HEIGHT):
                    continue
                if bh > int(cfg.MONSTER_HP_MAX_HEIGHT):
                    continue
                if (float(bw) / float(bh)) < float(cfg.MONSTER_HP_MIN_ASPECT):
                    continue
                if cv2.contourArea(contour) < float(cfg.MONSTER_HP_MIN_AREA):
                    continue
            except Exception:                                    # noqa: BLE001
                continue
            if bw > best_width:
                best_width = bw
        if best_width <= 0:
            # 这一帧没看到血条（可能没显血，也可能刚好被遮挡）：不是错误
            return {"has_hp_bar": False, "hp_ratio": None,
                    "valid": False, "error": ""}
        track_width = max(1.0, float(roi.shape[1])
                          * float(cfg.MONSTER_HP_WIDTH_SCALE))
        ratio = hp_ratio_from_width(best_width, track_width)
        return {"has_hp_bar": True, "hp_ratio": ratio,
                "valid": ratio is not None, "error": ""}

    def detect_batch(self, img, monsters):
        """对一帧里的怪物逐个检测，返回与 monsters 顺序对齐的列表。"""
        if not cfg.MONSTER_HP_ENABLED:
            return [{"has_hp_bar": False, "hp_ratio": None,
                     "valid": False, "error": "disabled"}
                    for _ in (monsters or ())]
        if img is None or cv2 is None or np is None:
            return [{"has_hp_bar": False, "hp_ratio": None,
                     "valid": False, "error": "no_cv2"}
                    for _ in (monsters or ())]
        return [self.detect(img, monster) for monster in (monsters or ())]
