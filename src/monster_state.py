"""
怪物目标结构化与平台统计（第三阶段）。

仓库没有 DPF/世界坐标：
  · 喂给 CombatFSM 的目标结构体就是 detector.Detection，本模块把 CV 血条结果
    合并进去（track_id / platform_id / has_hp_bar / hp_ratio / is_dying）；
  · platform_id 用屏幕空间平台带 floor(脚底Y / PLATFORM_BAND_PX) 近似，
    “本平台”另用 |脚底Y差| ≤ PLATFORM_Y_TOLERANCE + x 区间判定；
  · 没有路径缓存，clear_path_cache() 是显式空实现（只计数），供以后接拓扑寻路。

未显血约定：has_hp_bar=False 时 hp_ratio 记 1.0（需求口径），但 has_hp_bar 明确
为 False，且“打不动”判定只对 has_hp_bar=True 的目标生效，不会把未显血当满血。
检测失败（error 非空）时 hp_ratio 保持 None，不冒充满血。
"""

from __future__ import annotations

import math
from collections import deque

from . import config as cfg


def _center(obj):
    if obj is None:
        return None
    if hasattr(obj, "center"):
        return obj.center
    try:
        return (float(obj[0]), float(obj[1]))
    except Exception:                                            # noqa: BLE001
        return None


def _feet(obj):
    if obj is None:
        return None
    if hasattr(obj, "bottom_center"):
        return obj.bottom_center
    return _center(obj)


def platform_band(feet_y):
    """屏幕空间平台带号：用于“原平台避让”的稳定 key。"""
    step = max(1.0, float(cfg.PLATFORM_BAND_PX))
    return int(math.floor(float(feet_y) / step))


def platform_x_bounds(player, frame_width=0):
    """本平台的 x 区间：0=整屏宽；>0=以角色为中心 ±PLATFORM_X_HALF_WIDTH。"""
    px = _center(player)
    half = float(cfg.PLATFORM_X_HALF_WIDTH)
    if px is None or half <= 0.0:
        return (float("-inf"), float("inf"))
    return (px[0] - half, px[0] + half)


def count_platform_alive(targets, player, frame_width=0):
    """统计“本平台活怪”：同层脚底 Y + x 区间内，剔除将死目标。"""
    pf = _feet(player)
    if pf is None:
        return 0
    tolerance = float(cfg.PLATFORM_Y_TOLERANCE)
    left, right = platform_x_bounds(player, frame_width)
    count = 0
    for target in targets or ():
        if getattr(target, "is_dying", False):
            continue
        tf = _feet(target)
        if tf is None:
            continue
        if abs(tf[1] - pf[1]) > tolerance:
            continue
        if not (left <= tf[0] <= right):
            continue
        count += 1
    return count


class MonsterTracker:
    """维护跨帧 track_id、血条平滑、is_dying、platform_id。"""

    def __init__(self):
        self._tracks = {}          # tid -> dict
        self._next_id = 1
        # 仓库没有 pathway/路径缓存：显式空实现，只累计次数方便审计
        self.path_cache_clears = 0

    def clear_path_cache(self, reason=""):
        """清空路径缓存占位：当前不存任何路径，仅计数（见模块说明）。"""
        self.path_cache_clears += 1

    def update(self, monsters, player=None, frame_width=0, now=0.0,
               hp_samples=None, obs_ts=None):
        """把血条样本合并进 Detection 并返回同一批对象（保持身份不变）。

        hp_samples 与 monsters 顺序对齐；缺省时视为“没测”（保持上一帧状态）。
        obs_ts 是这批检测的采集时刻：沿用帧（推理节流复用）必须传旧帧时刻，
        否则同一份观测会被反复记成“刚刚看到”，轨迹/血条窗口都会失真。
        """
        monsters = list(monsters or ())
        samples = list(hp_samples or ())
        now = float(now)
        seen_at = now if obs_ts is None else float(obs_ts)
        used = set()
        for index, monster in enumerate(monsters):
            track_id = self._match_track(monster, used)
            used.add(track_id)
            track = self._tracks[track_id]
            track["center"] = _center(monster)
            track["last_seen"] = seen_at
            sample = samples[index] if index < len(samples) else None
            self._merge_hp(track, sample, seen_at)
            self._apply_fields(monster, track, track_id, now)
        self._prune(now)
        return monsters

    # ── 内部 ────────────────────────────────────────────────────────
    def _match_track(self, monster, used):
        center = _center(monster)
        best_id, best_dist = None, float("inf")
        max_dist = float(cfg.MONSTER_TRACK_DIST)
        for track_id, track in self._tracks.items():
            if track_id in used:
                continue
            dist = _distance(center, track.get("center"))
            if dist <= max_dist and dist < best_dist:
                best_id, best_dist = track_id, dist
        if best_id is not None:
            return best_id
        track_id = self._next_id
        self._next_id += 1
        self._tracks[track_id] = {
            "center": center,
            "last_seen": 0.0,
            "history": deque(maxlen=max(1, int(cfg.MONSTER_HP_SMOOTH_FRAMES))),
            "has_bar": False,
            "invalid": False,
            "last_ratio": None,
            "last_valid_at": None,
            "low_at": None,
        }
        return track_id

    def _merge_hp(self, track, sample, now):
        if sample is None:
            # 没有新样本：沿用上一帧的显血/比例状态
            return
        error = str(sample.get("error") or "")
        has_bar = bool(sample.get("has_hp_bar"))
        valid = bool(sample.get("valid")) and sample.get("hp_ratio") is not None
        if valid:
            ratio = max(0.0, min(1.0, float(sample.get("hp_ratio"))))
            track["history"].append(ratio)
            track["last_ratio"] = ratio
            track["last_valid_at"] = now
            track["has_bar"] = True
            track["invalid"] = False
            if ratio <= float(cfg.MONSTER_HP_DYING_RATIO):
                track["low_at"] = now
            return
        if error:
            # 解码/ROI 失败：保留最后一次可信比例，但标记不可用
            track["invalid"] = True
            return
        # 这一帧没看到血条（未显血或被完全遮挡）
        track["has_bar"] = False
        track["invalid"] = False

    def _apply_fields(self, monster, track, track_id, now):
        smoothed = self._smoothed(track)
        dying = self._is_dying(track, smoothed, now)
        try:
            monster.track_id = track_id
            monster.has_hp_bar = bool(track["has_bar"])
            if track["invalid"]:
                monster.hp_ratio = None
            elif track["has_bar"]:
                monster.hp_ratio = smoothed
            else:
                monster.hp_ratio = 1.0      # 未显血约定值（非测量）
            monster.is_dying = bool(dying)
            feet = _feet(monster)
            if feet is not None:
                monster.platform_id = platform_band(feet[1])
        except Exception:                                        # noqa: BLE001
            pass

    @staticmethod
    def _smoothed(track):
        history = track.get("history")
        if not history:
            return None
        values = sorted(history)
        return values[len(values) // 2]      # 中位数：单帧遮挡不会把比例拉偏

    @staticmethod
    def _is_dying(track, smoothed, now):
        limit = float(cfg.MONSTER_HP_DYING_RATIO)
        if track["has_bar"] and smoothed is not None and smoothed <= limit:
            return True
        # 刚归零消失：低血后血条消失，短窗口内仍当将死，避免又去追尸
        low_at = track.get("low_at")
        lost_window = float(cfg.MONSTER_HP_LOST_DYING_SEC)
        if (not track["has_bar"] and low_at is not None
                and (now - low_at) <= lost_window):
            return True
        return False

    def _prune(self, now):
        ttl = float(cfg.MONSTER_TRACK_TTL)
        expired = [track_id for track_id, track in self._tracks.items()
                   if (now - float(track.get("last_seen", 0.0))) > ttl]
        for track_id in expired:
            self._tracks.pop(track_id, None)


def _distance(a, b):
    if a is None or b is None:
        return float("inf")
    return math.hypot(a[0] - b[0], a[1] - b[1])
