# -*- coding: utf-8 -*-
"""动作的物理可达性计算（阶段 C）。

从 MSBot-CN `navigation/physics.py` 移植并适配本项目的拓扑数据结构：
  · 跳跃抛物线：初速 v_y0 + 重力 g，求到目标高度的时间与水平落点；
  · 自然下落：重力 + 终端速度，估算下落时间；
  · 轨迹遮挡：中间平台会截获跳跃/下落轨迹，必须在建边时过滤；
  · 平台表面：优先使用 ``surface_y_at_clamped`` / ``raw_lines`` 对斜坡
    做线性插值，拿不到时退回平台基准高度 ``y``。

坐标系约定与地图库一致：Y 轴向下为正（目标比源更低时 dy>0）。
本模块是纯函数、无 OpenCV / 无输入依赖，供离线建边与测试共用。
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Iterable, Sequence

#: 平台判定容差（像素）：落在平台表面这么多像素内算“踩到”。
LAND_TOL_PX = 6.0


@dataclass(frozen=True)
class PhysicsParams:
    """动作物理参数（默认值与地图转换工具的运动学基准一致）。"""

    gravity: float = 2000.0
    jump_vy0: float = -555.0
    jump_vx: float = 125.0
    jump_max_air_s: float = 0.5
    fall_terminal: float = 670.0
    #: 起跳/落地安全边距（文档 §8.2：绝不能在平台最边缘起跳）
    jump_edge_margin: float = 10.0

    @classmethod
    def from_values(cls, *, gravity=2000.0, jump_vy0=-555.0, jump_vx=125.0,
                    jump_max_air_s=0.5, fall_terminal=670.0,
                    jump_edge_margin=10.0) -> "PhysicsParams":
        """用转换工具/配置里的标量构造参数，做基本边界收敛。"""
        g = max(100.0, float(gravity))
        vy0 = float(jump_vy0)
        if vy0 >= 0:
            vy0 = -abs(vy0) if vy0 != 0 else -555.0
        return cls(
            gravity=g,
            jump_vy0=vy0,
            jump_vx=max(1.0, float(jump_vx)),
            jump_max_air_s=max(0.05, float(jump_max_air_s)),
            fall_terminal=max(50.0, float(fall_terminal)),
            jump_edge_margin=max(0.0, float(jump_edge_margin)))

    @property
    def jump_apex_height(self) -> float:
        """最高跳跃高度（像素，正数）；默认约 77px。"""
        return jump_apex_height(self.jump_vy0, self.gravity)


# ---------------------------------------------------------------------------
# 基础运动学
# ---------------------------------------------------------------------------
def jump_apex_height(vy0: float, gravity: float) -> float:
    return float(vy0) * float(vy0) / (2.0 * max(1e-6, float(gravity)))


def air_time_to_y(dy: float, vy0: float, gravity: float,
                  descending: bool = True) -> float | None:
    """从起跳到经过高度差 ``dy``（Y 向下为正）所需时间。

    ``disc = vy0² + 2g·dy``；``disc < 0`` 说明这个高度永远达不到（目标太高）。
    默认取下降支（落点），``descending=False`` 取上升支（用于轨迹穿过判断）。
    """
    g = max(1e-6, float(gravity))
    v = float(vy0)
    disc = v * v + 2.0 * g * float(dy)
    if disc < 0.0:
        return None
    root = math.sqrt(disc)
    return (-v + root) / g if descending else (-v - root) / g


def jump_landing_x(launch_x: float, source_y: float, target_y: float,
                   direction: str, physics: PhysicsParams) -> float | None:
    """跳跃落点 X；到不了目标高度时返回 ``None``。

    水平推进时间受 ``jump_max_air_s`` 封顶，不能按整个下落时间无限推。
    """
    dy = float(target_y) - float(source_y)
    air = air_time_to_y(dy, physics.jump_vy0, physics.gravity)
    if air is None:
        return None
    travel = physics.jump_vx * min(physics.jump_max_air_s, air)
    sign = 1.0 if str(direction).lower() == "right" else -1.0
    return float(launch_x) + sign * travel


def natural_fall_time(drop_y: float, gravity: float = 2000.0,
                      terminal: float = 670.0) -> float:
    """自然下落（走落平台）时间：先自由落体，到终端速度后匀速。"""
    drop = max(0.0, float(drop_y))
    g = max(1e-6, float(gravity))
    vt = max(1.0, float(terminal))
    terminal_t = vt / g
    terminal_y = 0.5 * g * terminal_t * terminal_t
    if drop <= terminal_y:
        return math.sqrt(2.0 * drop / g)
    return terminal_t + (drop - terminal_y) / vt


def fall_x_at_y(launch_x: float, source_y: float, target_y: float,
                physics: PhysicsParams) -> float:
    """没有水平输入时，掉落到 ``target_y`` 时的 X（就是起跳点 X）。"""
    return float(launch_x)


# ---------------------------------------------------------------------------
# 平台几何工具（duck typing：兼容 PlatformNode / dict / 自定义对象）
# ---------------------------------------------------------------------------
def _pget(platform: Any, name: str, default: Any = None) -> Any:
    if isinstance(platform, dict):
        return platform.get(name, default)
    return getattr(platform, name, default)


def _platform_base_y(platform: Any) -> float:
    for key in ("y", "world_y"):
        value = _pget(platform, key, None)
        if value is not None:
            try:
                return float(value)
            except (TypeError, ValueError):
                continue
    return 0.0


def _raw_line_values(platform: Any) -> list[tuple[float, float, float, float]]:
    raw = _pget(platform, "raw_lines", None)
    if not raw:
        return []
    lines: list[tuple[float, float, float, float]] = []
    for item in raw:
        try:
            if isinstance(item, dict):
                values = (item["x1"], item["y1"], item["x2"], item["y2"])
            else:
                values = (item[0], item[1], item[2], item[3])
            x1, y1, x2, y2 = (float(v) for v in values)
        except (KeyError, IndexError, TypeError, ValueError):
            continue
        if not all(math.isfinite(v) for v in (x1, y1, x2, y2)):
            continue
        lines.append((x1, y1, x2, y2))
    return lines


def platform_surface_y(platform: Any, x: float) -> float:
    """平台在 X 处的真实表面高度（斜坡按 raw_lines 线性插值）。

    优先调用平台自身的 ``surface_y_at_clamped``；没有时用 ``raw_lines``
    插值并按平台基准高度选出最贴近的一条；没有 raw_lines 时退回基准高度。
    """
    fn = _pget(platform, "surface_y_at_clamped", None)
    if callable(fn):
        try:
            return float(fn(x))
        except (TypeError, ValueError):
            pass
    x = float(x)
    base = _platform_base_y(platform)
    lines = _raw_line_values(platform)
    candidates = []
    for x1, y1, x2, y2 in lines:
        dx = x2 - x1
        if abs(dx) < 1e-9:
            continue
        if min(x1, x2) <= x <= max(x1, x2):
            ratio = (x - x1) / dx
            candidates.append(y1 + ratio * (y2 - y1))
    if candidates:
        return min(candidates, key=lambda value: abs(value - base))
    # 没有线段命中：若平台有自身 surface_y_at（不夹取版本）也可尝试
    fn_raw = _pget(platform, "surface_y_at", None)
    if callable(fn_raw) and lines:
        try:
            return float(fn_raw(x))
        except (TypeError, ValueError):
            pass
    return base


def _platform_x_bounds(platform: Any) -> tuple[float, float]:
    x1 = _pget(platform, "x1", None)
    x2 = _pget(platform, "x2", None)
    if x1 is None or x2 is None:
        x1 = _pget(platform, "x_min", 0.0)
        x2 = _pget(platform, "x_max", 0.0)
    lo, hi = float(x1), float(x2)
    return (lo, hi) if lo <= hi else (hi, lo)


def platform_contains(platform: Any, x: float, margin: float = 0.0) -> bool:
    fn = _pget(platform, "contains_x", None)
    if callable(fn):
        try:
            return bool(fn(x, margin))
        except (TypeError, ValueError):
            try:
                return bool(fn(x))
            except (TypeError, ValueError):
                return False
    lo, hi = _platform_x_bounds(platform)
    return lo - margin <= float(x) <= hi + margin


def _platform_id(platform: Any) -> int | None:
    value = _pget(platform, "id", None)
    if value is None:
        value = _pget(platform, "platform_id", None)
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _excluded(platform: Any, exclude_ids: Iterable[int]) -> bool:
    pid = _platform_id(platform)
    return pid is not None and pid in exclude_ids


def vertical_ray_blocked(x: float, y_from: float, y_to: float,
                         platforms: Sequence[Any],
                         exclude_ids: Iterable[int] = (),
                         x_margin: float = 4.0,
                         y_margin: float = 6.0) -> bool:
    """竖直下落通道是否被中间平台挡住（下跳/走落的遮挡校验）。

    只看严格位于 ``(y_from, y_to)`` 之间、且 X 落在平台范围内的平台；
    端点平台用 ``exclude_ids`` 排除。表面高度按 X 处的斜坡插值求值。
    """
    low, high = min(y_from, y_to), max(y_from, y_to)
    exclude = set(int(v) for v in exclude_ids)
    for platform in platforms:
        if _excluded(platform, exclude):
            continue
        if not platform_contains(platform, x, x_margin):
            continue
        surface = platform_surface_y(platform, x)
        if low + y_margin < surface < high - y_margin:
            return True
    return False


def trajectory_intercepted(launch_x: float, source_y: float, target_y: float,
                           direction: str, physics: PhysicsParams,
                           platforms: Sequence[Any],
                           exclude_ids: Iterable[int] = (),
                           x_margin: float = 6.0,
                           y_margin: float = 6.0) -> bool:
    """跳跃/跑跳轨迹是否被中间平台截获。

    对每个中间平台，按平台基准高度求轨迹到达其高度的时间与 X，再用
    ``platform_surface_y(platform, x_at)`` 复核斜坡表面是否确实在垂直区间内；
    若 X 落在平台水平范围内则角色会提前踩上 → 该边不成立。
    ``direction`` 用 ``"none"`` 表示纯竖直跳跃（X 全程不变）。
    """
    dir_text = str(direction).lower()
    if dir_text not in ("left", "right"):
        dir_text = "none"
    exclude = set(int(v) for v in exclude_ids)
    low, high = min(source_y, target_y), max(source_y, target_y)
    for platform in platforms:
        if _excluded(platform, exclude):
            continue
        base_surface = _platform_base_y(platform)
        if dir_text == "none":
            x_at = float(launch_x)
            surface = platform_surface_y(platform, x_at)
            if not (low + y_margin < surface < high - y_margin):
                continue
            if platform_contains(platform, x_at, x_margin):
                return True
            continue
        # 先用基准高度求轨迹到达时的 X，再按斜坡表面高度复核一次
        air = air_time_to_y(base_surface - float(source_y),
                            physics.jump_vy0, physics.gravity)
        if air is None:
            continue
        travel = physics.jump_vx * min(physics.jump_max_air_s, air)
        sign = 1.0 if dir_text == "right" else -1.0
        x_at = float(launch_x) + sign * travel
        surface = platform_surface_y(platform, x_at)
        if not (low + y_margin < surface < high - y_margin):
            continue
        air2 = air_time_to_y(surface - float(source_y),
                             physics.jump_vy0, physics.gravity)
        if air2 is not None:
            travel2 = physics.jump_vx * min(physics.jump_max_air_s, air2)
            x_at = float(launch_x) + sign * travel2
        if platform_contains(platform, x_at, x_margin):
            return True
    return False


# ---------------------------------------------------------------------------
# 落点/起跳点选择
# ---------------------------------------------------------------------------
def safe_interval(platform: Any, margin: float) -> tuple[float, float]:
    """平台可安全站立/起跳的 X 区间（两端各收 ``margin``）。

    窄平台两端收完可能反向，此时退化为中点起跳。
    """
    x1, x2 = _platform_x_bounds(platform)
    lo, hi = x1 + margin, x2 - margin
    if lo >= hi:
        mid = (x1 + x2) / 2.0
        return (mid, mid)
    return (lo, hi)


def clamp_to_interval(value: float, interval: tuple[float, float]) -> float:
    lo, hi = min(interval), max(interval)
    return min(hi, max(lo, float(value)))


def nearest_safe_x(platform: Any, x: float, margin: float) -> float:
    """离 ``x`` 最近、又满足安全边距的落点 X（窄平台自动取中点）。"""
    lo, hi = safe_interval(platform, margin)
    return min(hi, max(lo, float(x)))


def exit_x(platform: Any, direction: str, offset: float = 2.0) -> float:
    """走落平台的越界点：平台左右边缘再往外 ``offset``。"""
    x1, x2 = _platform_x_bounds(platform)
    return x2 + offset if str(direction).lower() == "right" else x1 - offset


def landing_valid(platform: Any, x: float, margin: float = 8.0) -> bool:
    """落点是否在平台安全区间内（防止直接越过窄平台）。"""
    lo, hi = safe_interval(platform, margin)
    return lo - 1.0 <= float(x) <= hi + 1.0


__all__ = [
    "LAND_TOL_PX", "PhysicsParams", "jump_apex_height", "air_time_to_y",
    "jump_landing_x", "natural_fall_time", "fall_x_at_y",
    "platform_surface_y", "platform_contains", "vertical_ray_blocked",
    "trajectory_intercepted", "safe_interval", "clamp_to_interval",
    "nearest_safe_x", "exit_x", "landing_valid",
]
