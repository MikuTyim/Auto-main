"""
工具模块：目标选择与同层判断。

2026-12-09 优化：
  · 用检测框**底边（脚底）**判断同层，比框中心稳定；
  · 优先同层，其次允许高差在 TARGET_MAX_VERTICAL 内的怪（交给控制器跳跃）；
  · 增加“当前目标迟滞”，避免两只怪距离接近时左右来回切换；
  · 怪物列表永远只来自 detector 的 monsters，Player 不会被当成目标。
"""

from __future__ import annotations

import math

from .config import (
    ALLOW_ABOVE_LAYER_TARGET, ALLOW_BELOW_LAYER_TARGET, CLASS_MONSTER,
    SAME_PLATFORM_THRESHOLD, TARGET_MAX_VERTICAL, TARGET_SWITCH_MARGIN,
)


def _center(obj):
    if obj is None:
        return None
    if hasattr(obj, "center"):
        return obj.center
    try:
        return (float(obj[0]), float(obj[1]))
    except Exception:
        return None


def _feet(obj):
    if obj is None:
        return None
    if hasattr(obj, "bottom_center"):
        return obj.bottom_center
    return _center(obj)


def is_on_same_platform(player_pos, monster_pos):
    """玩家和怪是否在同一层（按脚底 y 差判断）。"""
    p = _feet(player_pos)
    m = _feet(monster_pos)
    if not p or not m:
        return False
    return abs(p[1] - m[1]) < float(SAME_PLATFORM_THRESHOLD)


def target_score(player, monster):
    """越小越优先：同层按实际距离，异层加垂直惩罚。"""
    p = _feet(player)
    m = _feet(monster)
    if not p or not m:
        return float("inf")
    dx = abs(m[0] - p[0])
    dy = abs(m[1] - p[1])
    same = dy < float(SAME_PLATFORM_THRESHOLD)
    if not same:
        if dy > float(TARGET_MAX_VERTICAL):
            return float("inf")
        # 目标在下方：默认不选（走过去/跳下去会掉平台）
        if m[1] > p[1] and not ALLOW_BELOW_LAYER_TARGET:
            return float("inf")
        # 目标在上方：可交给控制器跳跃
        if m[1] < p[1] and not ALLOW_ABOVE_LAYER_TARGET:
            return float("inf")
    return dx + dy * (0.6 if same else 2.2) + (0 if same else 100.0)


def _same_target(a, b):
    if a is None or b is None:
        return False
    try:
        ca, cb = _center(a), _center(b)
        return math.hypot(ca[0] - cb[0], ca[1] - cb[1]) <= 45.0
    except Exception:
        return False


def select_nearest_monster(monsters, player, current_target=None):
    """从 monsters 中选最近目标。

    Args:
        monsters: list[Detection]（detector 已保证不含玩家）
        player: Detection 或 (x, y)
        current_target: 上一帧目标 Detection；用于迟滞，减少抖动

    Returns:
        (target Detection|None, distance|None)
    """
    if not monsters or player is None:
        return None, None
    scored = []
    for m in monsters:
        s = target_score(player, m)
        if math.isfinite(s):
            scored.append((s, m))
    if not scored:
        return None, None
    scored.sort(key=lambda x: x[0])
    best_score, best = scored[0]

    # 当前目标仍可用，且不比最佳目标差太多 → 保持，避免左右抖
    if current_target is not None:
        for s, m in scored:
            if _same_target(m, current_target):
                if s <= best_score + float(TARGET_SWITCH_MARGIN):
                    best_score, best = s, m
                break

    p = _feet(player)
    m = _feet(best)
    dist = math.hypot(m[0] - p[0], m[1] - p[1]) if p and m else None
    return best, dist


def get_nearest_monster(results, player_center):
    """兼容旧接口：返回 (最近怪物中心, 距离)。

    新代码请直接用 select_nearest_monster；这里仅保证旧调用不炸。
    """
    try:
        from .detector import FrameDetections
    except Exception:                                            # noqa: BLE001
        FrameDetections = ()                                     # type: ignore
    monsters = []
    if FrameDetections and isinstance(results, FrameDetections):
        monsters = list(results.monsters)
    elif results:
        # 旧 YOLO results：按 CLASS_MONSTER 兜底解析
        try:
            for box in results[0].boxes:
                if int(box.cls[0]) in CLASS_MONSTER:
                    from .detector import Detection
                    x1, y1, x2, y2 = [float(v) for v in box.xyxy[0].tolist()]
                    monsters.append(Detection(x1, y1, x2, y2,
                                              float(box.conf[0]),
                                              int(box.cls[0]), "monster"))
        except Exception:
            monsters = []
    target, dist = select_nearest_monster(monsters, player_center)
    return (target.center if target else None), dist


def distance(p1, p2):
    """计算两点之间的欧氏距离。"""
    return math.hypot(p1[0] - p2[0], p1[1] - p2[1])
