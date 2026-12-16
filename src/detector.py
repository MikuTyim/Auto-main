"""
检测器模块：封装 YOLO 模型，输出结构化的玩家/怪物检测结果。

关键改动（2026-12-09）：
  · 类别按模型自带的 names 解析，不再盲目信任硬编码 ID；
  · Player 与 Monster 分开输出，怪物列表永远不含玩家；
  · Ladder 单独输出到 frame.ladders（巡逻换层用），不混进 monsters；
  · 多 Player 时按“画面锚点 + 上一帧位置”选出自己的角色，避免把路人当本体；
  · 输出框底边（脚底）坐标，供同层判断使用；
  · 推理异常只记日志并返回空结果，不把主循环打崩。
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass, field
from typing import Optional

import numpy as np
from ultralytics import YOLO

from .config import (
    CLASS_LADDER, CLASS_LADDER_NAME, CLASS_MONSTER, CLASS_MONSTER_NAMES,
    CLASS_PLAYER, CLASS_PLAYER_NAME, CONF_THRESHOLD, DEVICE, IMGSZ,
    IOU_THRESHOLD, MAX_DET, MONSTER_CONF_THRESHOLD, PLAYER_ANCHOR_RADIUS,
    PLAYER_ANCHOR_X, PLAYER_ANCHOR_Y, PLAYER_CONF_THRESHOLD,
    PLAYER_TRACK_MAX_DIST, USE_HALF,
)


def resolve_class_ids(names, wanted, fallback=()):
    """按模型 names 解析类别 ID；names 里没有时才用兜底 ID。

    抽成独立函数是为了能离线单测（不需要真的加载模型）。
    """
    wanted = {str(x).strip().lower() for x in wanted}
    try:
        ids = {int(k) for k, v in (names or {}).items()
               if str(v).strip().lower() in wanted}
    except Exception:                                            # noqa: BLE001
        ids = set()
    return ids or {int(x) for x in fallback}


@dataclass
class Detection:
    x1: float
    y1: float
    x2: float
    y2: float
    conf: float
    cls_id: int
    name: str
    # 第三阶段：由 monster_state / hp_bar_detector 填充的结构化字段。
    # 默认值保证 detector._parse 与旧调用不需要改。
    track_id: int = 0             # 跨帧稳定 id（0=尚未分配）
    platform_id: int = 0          # 屏幕空间平台带号（见 config.PLATFORM_BAND_PX）
    has_hp_bar: bool = False      # 本帧是否检测到怪物血条
    hp_ratio: Optional[float] = None  # 剩余比例；None=没测出来（不是满血）
    is_dying: bool = False        # 残血将死（选择/统计时剔除）

    @property
    def width(self):
        return max(0.0, self.x2 - self.x1)

    @property
    def height(self):
        return max(0.0, self.y2 - self.y1)

    @property
    def area(self):
        return self.width * self.height

    @property
    def center(self):
        return ((self.x1 + self.x2) / 2.0, (self.y1 + self.y2) / 2.0)

    @property
    def pos(self):
        """结构化目标里的 pos 字段（等价 center）。"""
        return self.center

    @property
    def bottom_center(self):
        """脚底中心：比框中心更适合判断是否在同一平台。"""
        return ((self.x1 + self.x2) / 2.0, self.y2)

    def iou(self, other):
        ix1 = max(self.x1, other.x1)
        iy1 = max(self.y1, other.y1)
        ix2 = min(self.x2, other.x2)
        iy2 = min(self.y2, other.y2)
        iw = max(0.0, ix2 - ix1)
        ih = max(0.0, iy2 - iy1)
        inter = iw * ih
        union = self.area + other.area - inter
        return inter / union if union > 0 else 0.0


@dataclass
class FrameDetections:
    detections: list = field(default_factory=list)
    players: list = field(default_factory=list)
    monsters: list = field(default_factory=list)
    ladders: list = field(default_factory=list)
    width: int = 0
    height: int = 0
    inference_ms: float = 0.0
    error: str = ""
    # P0-2 感知分级：原始阈值以上（player_raw）与过 PLAYER_CONF_THRESHOLD 后
    # 保留（player_kept）。两者不等说明是“置信度过滤”问题；相等但
    # select_player 仍返回 None 才是“选点/锚点”问题。
    player_raw: int = 0
    player_kept: int = 0

    def __bool__(self):
        return bool(self.detections or self.players or self.monsters
                    or self.ladders)

    def player(self):
        return self.players[0] if self.players else None

    @property
    def player_dropped(self):
        """被 PLAYER_CONF_THRESHOLD 丢掉的 Player 框数量。"""
        return max(0, int(self.player_raw) - int(self.player_kept))


class YoloDetector:
    """YOLO 目标检测器。"""

    def __init__(self, model_path):
        self.model = YOLO(model_path)
        self.names = dict(getattr(self.model, "names", {}) or {})
        self._name_by_id = {int(k): str(v) for k, v in self.names.items()}
        self._id_by_name = {str(v).strip().lower(): int(k)
                            for k, v in self.names.items()}
        self.player_ids = resolve_class_ids(
            self.names, (CLASS_PLAYER_NAME,), (CLASS_PLAYER,))
        self.monster_ids = resolve_class_ids(
            self.names, CLASS_MONSTER_NAMES, CLASS_MONSTER)
        # 梯子单独解析：玩家/怪物优先级更高，避免 names 缺失时兜底 ID 撞车
        self.ladder_ids = resolve_class_ids(
            self.names, (CLASS_LADDER_NAME,), (CLASS_LADDER,))
        self.ladder_ids -= (self.player_ids | self.monster_ids)
        self.class_filter = sorted(
            self.player_ids | self.monster_ids | self.ladder_ids)
        self.last_frame = FrameDetections()

    # ── 预热 ────────────────────────────────────────────────────────
    def warmup(self):
        """用空白图跑一次，避免第一帧把模型初始化/编译时间算进实时循环。"""
        try:
            dummy = np.zeros((int(IMGSZ), int(IMGSZ), 3), dtype=np.uint8)
            t0 = time.perf_counter()
            self.model(dummy, conf=0.9, imgsz=int(IMGSZ), verbose=False,
                       classes=self.class_filter, max_det=1)
            return (time.perf_counter() - t0) * 1000.0
        except Exception:                                        # noqa: BLE001
            return -1.0

    # ── 对外的主入口 ─────────────────────────────────────────────────
    def detect(self, img, roi=None, conf=None, player_conf=None):
        """返回 FrameDetections（不是原始 results）。

        roi=(x, y, w, h) 时只在该区域推理并把框坐标映射回整帧，供玩家丢失后的
        局部重试使用；conf 可临时调低推理阈值，player_conf 控制 Player 保留阈值
        （默认 PLAYER_CONF_THRESHOLD，局部重试传 ≤0.12）。
        """
        t0 = time.perf_counter()
        if img is None or getattr(img, "size", 0) == 0:
            return FrameDetections(error="empty image")
        work = img
        offset = (0, 0)
        if roi is not None:
            roi_box = self._clip_roi(roi, img.shape[1], img.shape[0])
            if roi_box is None:
                return FrameDetections(
                    width=img.shape[1], height=img.shape[0],
                    error="invalid roi %r" % (roi,))
            x, y, w, h = roi_box
            work = img[y:y + h, x:x + w]
            offset = (x, y)
        base_conf = min(float(CONF_THRESHOLD),
                        float(PLAYER_CONF_THRESHOLD),
                        float(MONSTER_CONF_THRESHOLD))
        if conf is not None:
            base_conf = min(base_conf, float(conf))
        kwargs = {
            "conf": base_conf,
            "iou": float(IOU_THRESHOLD),
            "imgsz": int(IMGSZ),
            "max_det": int(MAX_DET),
            "verbose": False,
            "classes": self.class_filter,
        }
        if DEVICE:
            kwargs["device"] = DEVICE
        if USE_HALF:
            kwargs["half"] = True
        try:
            results = self.model(work, **kwargs)
        except Exception as e:                                  # noqa: BLE001
            self.last_frame = FrameDetections(
                width=img.shape[1], height=img.shape[0],
                inference_ms=(time.perf_counter() - t0) * 1000.0,
                error=f"{type(e).__name__}: {e}")
            return self.last_frame

        frame = self._parse(results, work.shape[1], work.shape[0],
                            player_threshold=player_conf)
        if offset != (0, 0):
            # 局部 ROI 推理：框坐标加回偏移，宽高恢复为整帧，下游无需感知 ROI
            ox, oy = offset
            for det in frame.detections:
                det.x1 += ox
                det.x2 += ox
                det.y1 += oy
                det.y2 += oy
        frame.width, frame.height = img.shape[1], img.shape[0]
        frame.inference_ms = (time.perf_counter() - t0) * 1000.0
        self.last_frame = frame
        return frame

    @staticmethod
    def _clip_roi(roi, width, height):
        """把 ROI 裁到画面内；非法/空区域返回 None。"""
        try:
            x, y, w, h = [int(round(float(v))) for v in roi]
        except Exception:                                        # noqa: BLE001
            return None
        x = max(0, min(x, max(0, width - 1)))
        y = max(0, min(y, max(0, height - 1)))
        w = min(w, width - x)
        h = min(h, height - y)
        if w <= 0 or h <= 0:
            return None
        return (x, y, w, h)

    def _parse(self, results, width, height, player_threshold=None):
        dets, players, monsters, ladders = [], [], [], []
        player_min = float(PLAYER_CONF_THRESHOLD if player_threshold is None
                           else player_threshold)
        player_raw = 0
        try:
            boxes = results[0].boxes if results else None
        except Exception:
            boxes = None
        if boxes is None:
            return FrameDetections(width=width, height=height)
        for box in boxes:
            try:
                cls_id = int(box.cls[0])
                conf = float(box.conf[0])
                x1, y1, x2, y2 = [float(v) for v in box.xyxy[0].tolist()]
            except Exception:
                continue
            name = self._name_by_id.get(cls_id, str(cls_id))
            det = Detection(x1, y1, x2, y2, conf, cls_id, name)
            dets.append(det)
            if cls_id in self.player_ids:
                # 原始阈值以上先记一笔，再看是否过玩家阈值：
                # raw 与 kept 分开统计，日志才能分辨“召回不足”还是“过滤太狠”
                player_raw += 1
                if conf >= player_min:
                    players.append(det)
            elif cls_id in self.monster_ids:
                if conf >= float(MONSTER_CONF_THRESHOLD):
                    monsters.append(det)
            elif cls_id in self.ladder_ids:
                # 梯子只是“可交互地形”，绝不进 monsters，否则会被当攻击目标
                if conf >= float(CONF_THRESHOLD):
                    ladders.append(det)
        return FrameDetections(detections=dets, players=players,
                               monsters=monsters, ladders=ladders,
                               width=width, height=height,
                               player_raw=player_raw,
                               player_kept=len(players))

    # ── 玩家选择（自己的角色）──────────────────────────────────────
    def select_player(self, frame, last_player=None):
        """从所有 Player 里选“我”。

        优先级：
          1. 上一帧本体附近（PLAYER_TRACK_MAX_DIST 内）→ 连续跟踪；
          2. 画面锚点附近（自己的角色通常在中下方）→ 最接近锚点的；
          3. 都没有则返回 None（宁可不打，也不要把路人当自己）。
        """
        if not frame or not frame.players:
            return None
        w = max(1, int(frame.width))
        h = max(1, int(frame.height))
        ax, ay = float(PLAYER_ANCHOR_X) * w, float(PLAYER_ANCHOR_Y) * h
        last_c = last_player.center if last_player is not None else None

        def _pick(pool, ref, max_dist):
            best, best_score = None, float("inf")
            for p in pool:
                cx, cy = p.center
                d = math.hypot(cx - ref[0], cy - ref[1])
                if d > float(max_dist):
                    continue
                score = d / max(1.0, float(max_dist)) - 0.05 * float(p.conf)
                if score < best_score:
                    best, best_score = p, score
            return best

        # 1) 先按上一帧位置连续跟踪（自己的角色通常不会瞬移）
        if last_c is not None:
            p = _pick(frame.players, last_c, PLAYER_TRACK_MAX_DIST)
            if p is not None:
                return p
        # 2) 跟踪丢失（跳跃/瞬移/遮挡）→ 回退到画面锚点，而不是直接放弃
        return _pick(frame.players, (ax, ay), PLAYER_ANCHOR_RADIUS)

    # ── 兼容旧调用 ──────────────────────────────────────────────────
    def find_player(self, results):
        if isinstance(results, FrameDetections):
            p = self.select_player(results)
            return p.center if p else None
        if not results:
            return None
        frame = self._parse(results, 1, 1)
        p = self.select_player(frame)
        return p.center if p else None

    def find_monsters(self, results):
        if isinstance(results, FrameDetections):
            return [m.center for m in results.monsters]
        if not results:
            return []
        frame = self._parse(results, 1, 1)
        return [m.center for m in frame.monsters]
