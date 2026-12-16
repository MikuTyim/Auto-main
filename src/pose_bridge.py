"""
姿态估计桥（PoseBridge）：把主循环的小地图单帧点 / 玩家丢失状态 / 时间戳
翻译成 PoseEstimator 的调用，并在不可信时回退到 5 帧中位数。

为什么单列一个模块：
  · src/main.py 依赖 pywintypes/cv2，Linux 离线自检无法 import；把接线策略
    （lost 重置 / 急停 / 瞬移 / NaN 回退）抽出来后可以直接离线验证；
  · 这里只依赖 stdlib + config + pose_estimator，不 import minimap_tracker /
    topology / controller / combat_fsm / main，不碰按键与停机链路；
  · POSE_FILTER_ENABLED=False 时 update() 原样返回中位数，且不调用估计器
    的任何滤波接口（关闭态零行为差异）。

边界策略：
  · 玩家丢失（player_lost.state=="lost"）→ reset()，清速度，绝不用旧速度外推；
  · 本帧无真实检出但仍在 coast_max_sec 内 → 用 predict() 的位置；
  · 相邻两次真实检出几乎不动而估计器仍有速度 → 判真停，reset() 清速度，
    避免急停后继续按旧速度前冲（超调）；
  · 相邻两次真实检出位移超过 JUMP_PX → 判瞬移/重生，reset() 后立即按观测
    初始化，1 帧内收敛；
  · 输出 NaN / 非有限 / 越界 → 回退中位数并打 WARNING（限频 2s）。
"""

from __future__ import annotations

import logging
import math
import time

from . import config as cfg
from .pose_estimator import PoseEstimator, PoseObservation

# ROI 像素的合理上限：远大于任何真实小地图尺寸，只用来兜住 NaN/发散。
_POS_LIMIT = 1e4
# 发散 WARNING 限频：主循环 60fps，坏状态不能每帧刷屏。
_WARN_INTERVAL_SEC = 2.0


def _finite(value):
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def _pair(value):
    """把 (x, y) 规整成两个有限 float；取不到/非有限返回 None。"""
    if value is None:
        return None
    try:
        x, y = float(value[0]), float(value[1])
    except (TypeError, ValueError, IndexError, KeyError):
        return None
    if not (math.isfinite(x) and math.isfinite(y)):
        return None
    return x, y


class PoseBridge:
    """PoseEstimator 的接线适配层；输出 (point, valid) 供主循环直接使用。"""

    def __init__(self, *, topology=None, clock=time.perf_counter,
                 enabled=None, estimator=None):
        self.enabled = bool(cfg.POSE_FILTER_ENABLED
                            if enabled is None else enabled)
        self.obs_sigma = max(0.05, float(cfg.POSE_FILTER_OBS_SIGMA))
        self.stop_eps_px = max(0.0, float(cfg.POSE_FILTER_STOP_EPS_PX))
        self.stop_min_v = max(0.0, float(cfg.POSE_FILTER_STOP_MIN_V))
        self.jump_px = max(0.0, float(cfg.POSE_FILTER_JUMP_PX))
        self.logger = logging.getLogger("auto-maple")
        self.estimator = estimator if estimator is not None else PoseEstimator(
            topology=topology, clock=clock, enabled=self.enabled,
            q=cfg.POSE_FILTER_Q,
            gate_sigma=cfg.POSE_FILTER_GATE_SIGMA,
            coast_max_sec=cfg.POSE_FILTER_COAST_MAX_SEC,
            # 吸附沿用 FSM 已登记的 POSE_SNAP_ENABLED，避免两套开关打架。
            snap=cfg.POSE_SNAP_ENABLED,
            impulse_gain=0.0, vision=False)
        self.valid = False
        self._last_obs = None
        self._lost = False
        self._last_warn = float("-inf")

    # ── 生命周期 ────────────────────────────────────────────────────
    def reset(self, reason=""):
        """换图/换线/丢失恢复：清位置、速度与上次观测（避免旧速度外推）。"""
        self.estimator.reset(reason)
        self._last_obs = None
        self._lost = False
        self.valid = False

    def snapshot(self):
        data = dict(self.estimator.snapshot())
        data["enabled"] = self.enabled
        data["bridge_valid"] = self.valid
        return data

    # ── 每帧更新 ────────────────────────────────────────────────────
    def update(self, t, *, median=None, raw=None, fresh=False, lost=False):
        """喂一帧；返回 (point, valid)。

        median : 小地图 5 帧中位数点（关闭态与所有回退路径都返回它）
        raw    : 本帧真实检出的单帧点（fresh=True 时才进位置更新）
        lost   : player_lost 是否已判 lost
        """
        if not self.enabled:
            return median, median is not None
        t = _finite(t)
        if t is None:
            return median, median is not None
        if lost:
            if not self._lost:
                self.estimator.reset("player_lost")
                self._last_obs = None
            self._lost = True
            self.valid = False
            return median, median is not None
        self._lost = False

        state = self.estimator.predict(t)
        obs = _pair(raw) if fresh else None
        if obs is not None:
            self._before_obs(state, obs, t)
            self._last_obs = obs
            state = self.estimator.correct(PoseObservation(
                t=t, x=obs[0], y=obs[1], source="minimap",
                sigma=self.obs_sigma, kind="detect"))

        if not self._sane(state):
            self._warn_diverged(state)
            self.estimator.reset("diverged")
            self._last_obs = None
            self.valid = False
            return median, median is not None
        if not state.valid:
            # coast 超时 / 还没有任何观测：回退中位数，绝不拿预测当观测。
            self.valid = False
            return median, median is not None
        self.valid = True
        return (state.x, state.y), True

    # ── 内部 ────────────────────────────────────────────────────────
    def _before_obs(self, state, obs, t):
        """观测进滤波前的两类硬切换：真停清速度、瞬移/重生重置。"""
        if self._last_obs is None:
            return
        dist = math.hypot(obs[0] - self._last_obs[0], obs[1] - self._last_obs[1])
        if self.jump_px > 0.0 and dist >= self.jump_px:
            self.estimator.reset("jump")
            self.estimator.predict(t)
            return
        if (dist <= self.stop_eps_px
                and math.hypot(state.vx, state.vy) >= self.stop_min_v):
            self.estimator.reset("stop")
            self.estimator.predict(t)

    @staticmethod
    def _sane(state):
        values = (state.x, state.y, state.vx, state.vy, state.sx, state.sy)
        if any(_finite(v) is None for v in values):
            return False
        return abs(state.x) <= _POS_LIMIT and abs(state.y) <= _POS_LIMIT

    def _warn_diverged(self, state):
        now = time.perf_counter()
        if now - self._last_warn < _WARN_INTERVAL_SEC:
            return
        self._last_warn = now
        self.logger.warning(
            "🧭 姿态估计输出异常（x=%r y=%r vx=%r vy=%r），"
            "已重置并回退 5 帧中位数", state.x, state.y, state.vx, state.vy)
