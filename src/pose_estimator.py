"""
姿态估计：4 状态 Kalman + 短按冲量 + 平台/绳梯吸附 + 视觉弱观测预留。

为什么单列一个模块：
  · MinimapTracker 只回答“这一帧检测到哪个点”，5 帧中位数在 10Hz 下最坏滞后
    约 0.4~0.5s，且没有速度/不确定度，上层分不清“站着没动”和“没看见”；
  · 拓扑、输入、combat_fsm 都不能被滤波器反向依赖：topology_manager 已经
    `from .minimap_tracker import minimap_roi_points`，这里倒过来 import 拓扑会
    成环，所以 topology 只走 duck-typing 只读协议；
  · 4x4 协方差手写比引 numpy/scipy 更可控：离线沙箱没有 numpy 也能跑自检，
    真机断点里每个数都能直接读，且不会引入分配抖动。

与现有模块的边界（红线）：
  · band() 的签名/返回语义与 src/minimap_tracker.py 的 LayerResolver.band 一致：
    mode 仍读 config.PLATFORM_LAYER_SOURCE，返回 (band_key, source)；
  · 层 key 只由“真实小地图检出”产生，预测/外推/吸附都不参与 band()。3px 就是
    一层，滤波 0.5px 的滞后都能翻层，绝不能让预测值改换层判定；
  · 本模块不 import map_topology / controller / combat_fsm / main / input，
    topology 只读 platforms()/ladders()，缺失或抛异常时自动退化；
  · enabled=False 时完全是直通观测，不跑 KF、不预测、不吸附。

坐标系：
  · PoseObservation/PoseState 的 x/y 是“小地图 ROI 像素”，不是世界坐标；
  · source="screen" 的脚底 Y 只用于 band() 兜底，绝不能当位置观测；
  · 相机位移（YOLO 弱观测）只更新内部诊断量，位置权重恒为 0。

时钟：
  · 所有时间都吃外部传入的 t（与 FSM 同一时钟）；clock 只在 reset() 和
    未显式给 t 的 band 信任判据里用，方便离线自检换假时钟。
"""

from __future__ import annotations

import math
import time
from collections import deque
from dataclasses import dataclass, replace

from . import config as cfg

# 首次观测时速度的先验标准差（px/s）。给小了前几帧跟不上，给大了速度噪声大；
# 200 对应“1s 内可能走满半个小地图”，真机上速度远小于它，几帧就能收敛。
_INIT_VEL_SIGMA = 200.0
# 标准差下限，避免数值上出现 0 后除零或让上层误以为“绝对精确”。
_MIN_SIGMA = 0.05
# 吸附后允许报告的位置标准差：吸附是拓扑给了强先验，但保留一点不确定性，
# 防止上层把 snapped 当成“绝对真值”去做边界判断。
_SNAP_SIGMA = 0.5
# 绳梯吸附：水平离梯子多近才吸（px）；纵向允许超出梯子端点多少（px）。
_SNAP_LADDER_X_PX = 6.0
_SNAP_LADDER_Y_PAD_PX = 2.0
# 短按冲量：只吃不超过 0.12s 的 tap（与 controller.KEY_HOLD_SEC 0.045~0.085 对齐，
# 留一点抖动余量；持续按住 set_direction 不是冲量）。
_IMPULSE_MAX_HOLD = 0.12
# 连续多少次被 3σ 门控拒绝后判“人真的瞬移了/标定漂了”，按观测重置滤波器。
_GATE_REINIT_STREAK = 4
# 爬梯时过程噪声放大倍数：黄点纵向快速移动，Q 太小会让滤波追不上。
_Q_CLIMB = 3.0
# 落地/起跳瞬间过程噪声放大倍数与持续时长。
_Q_LAND = 5.0
_LAND_BOOST_SEC = 0.3
# 落地瞬间冻结平台吸附的时长：旧点还在拖拽，吸错层比不吸更危险。
_SNAP_BLOCK_SEC = 0.3
# 观测时间戳窗口去重用的环形缓冲长度（只需覆盖最近几秒的 tap 窗口）。
_OBS_HISTORY = 64


@dataclass(frozen=True)
class PoseObservation:
    """一帧姿态观测；x/y 为小地图 ROI 像素，None 表示本帧没有位置观测。"""

    t: float                 # 观测时刻（秒，与 FSM 同一时钟）
    x: float | None          # 小地图 ROI 像素；None = 本帧无位置观测
    y: float | None
    source: str              # "minimap" | "screen"；只有 minimap 进位置更新
    sigma: float = 1.5       # 观测标准差 px
    kind: str = "detect"     # detect | feet | yolo | event


@dataclass
class PoseState:
    """对外只暴露位置/速度/不确定度，不暴露 4x4 协方差，避免上层拿 P 做业务。"""

    t: float
    x: float
    y: float
    vx: float
    vy: float
    sx: float                # sqrt(P[0][0])
    sy: float                # sqrt(P[1][1])
    valid: bool
    coasting: bool
    age: float
    source: str
    obs_count: int
    band_key: int | None     # 吸附后的层 key（仅用于拓扑查表）
    snapped: bool


@dataclass(frozen=True)
class InputEvent:
    """最小输入事件；由 controller/main 适配后喂给 apply_input()。

    只认 kind="tap"（短按）。持续按住 set_direction 属于 hold，不是冲量；
    爬梯/跳跃等事件走 notify()，不要混进这里。
    """

    kind: str
    key: str = ""
    t0: float = 0.0
    t1: float = 0.0


def _finite(value):
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def _pick(item, names, default=None):
    """从 dict / 对象里按多个候选字段名取一个值；取不到返回 default。"""
    if isinstance(item, dict):
        for name in names:
            if name in item:
                return item[name]
        return default
    for name in names:
        if hasattr(item, name):
            return getattr(item, name)
    return default


def _direction_sign(key):
    """把按键/方向映射成 ±1；认不出来就 0（不生成先验，绝不猜）。"""
    text = str(key or "").strip().lower()
    if text in ("left", "a", "arrowleft", "左", "-1", "-"):
        return -1.0
    if text in ("right", "d", "arrowright", "右", "+1", "+"):
        return 1.0
    return 0.0


def _mat4_mul(a, b):
    """4x4 矩阵乘法；纯 Python 手写，避免为了 64 次乘加引 numpy。"""
    out = [[0.0] * 4 for _ in range(4)]
    for i in range(4):
        ai = a[i]
        oi = out[i]
        for k in range(4):
            aik = ai[k]
            if aik == 0.0:
                continue
            bk = b[k]
            for j in range(4):
                oi[j] += aik * bk[j]
    return out


class PoseEstimator:
    """状态估计器；默认关闭，关闭时等价于“只把最新观测原样透传”。"""

    def __init__(self, *, topology=None, clock=time.time,
                 enabled=False, q=8.0, gate_sigma=3.0,
                 coast_max_sec=0.5, snap=False,
                 impulse_gain=0.0, vision=False) -> None:
        self.topology = topology
        self.clock = clock if callable(clock) else time.time
        self.enabled = bool(enabled)
        self.q = max(0.0, float(q))
        self.gate_sigma = max(0.0, float(gate_sigma))
        self.coast_max_sec = max(0.0, float(coast_max_sec))
        self.snap = bool(snap)
        self.impulse_gain = max(0.0, float(impulse_gain))
        self.vision = bool(vision)

        self._reset_reason = ""
        # 滤波内部量：X=[x,y,vx,vy]，P 为 4x4；只有 _build_state() 能读出去。
        self._x = [0.0, 0.0, 0.0, 0.0]
        self._P = [[0.0] * 4 for _ in range(4)]
        self._now = 0.0
        self._prop_t = 0.0          # 运动已经传播到哪个时刻（coast 上限会冻结它）
        self._has_obs = False
        self._last_obs_t = None
        self._last_detect_band_key = None
        self._state_key = None
        self._snapped = False
        self._obs_times = deque(maxlen=_OBS_HISTORY)
        self._pending_taps = []
        self._tap_applied = 0
        self._tap_discarded = 0
        self._reject_streak = 0
        self._climbing = False
        self._q_boost_until = float("-inf")
        self._snap_block_until = float("-inf")
        # 视觉弱观测只写这两个内部诊断量，位置权重恒为 0，不进 PoseState。
        self.identity_ok = None
        self.camera_vy = None
        self._last_yolo_t = None
        self._last_yolo_y = None
        self._state = self._blank_state(float(self.clock()))
        self.reset()

    # ── 生命周期 ────────────────────────────────────────────────────
    def _blank_state(self, t):
        return PoseState(
            t=float(t), x=0.0, y=0.0, vx=0.0, vy=0.0,
            sx=0.0, sy=0.0, valid=False, coasting=False, age=0.0,
            source="", obs_count=0, band_key=None, snapped=False,
        )

    def reset(self, reason: str = "") -> PoseState:
        """换图/换线/接管退出：清空位置、速度、协方差、tap 与事件窗口。"""
        t = float(self.clock())
        self._reset_reason = str(reason or "")
        self._x = [0.0, 0.0, 0.0, 0.0]
        self._P = [[0.0] * 4 for _ in range(4)]
        self._now = t
        self._prop_t = t
        self._has_obs = False
        self._last_obs_t = None
        self._last_detect_band_key = None
        self._state_key = None
        self._snapped = False
        self._obs_times.clear()
        self._pending_taps = []
        self._tap_applied = 0
        self._tap_discarded = 0
        self._reject_streak = 0
        self._climbing = False
        self._q_boost_until = float("-inf")
        self._snap_block_until = float("-inf")
        self.identity_ok = None
        self.camera_vy = None
        self._last_yolo_t = None
        self._last_yolo_y = None
        self._state = self._blank_state(t)
        return replace(self._state)

    # ── 预测 ────────────────────────────────────────────────────────
    def predict(self, t: float) -> PoseState:
        """按 dt 传播并放大协方差；超过 coast 上限只冻结位置、判 valid=False。"""
        t = _finite(t)
        if t is None:
            return replace(self._state)
        if not self.enabled:
            # 关闭态不预测：只推进诊断时钟，状态字段保持直通观测原样。
            self._now = max(self._now, t)
            return replace(self._state)
        if t < self._now:
            # 时间倒流（多线程/补帧）时不允许回滚，按当前时刻重发一次状态。
            t = self._now
        self._resolve_taps(t)

        dt = t - self._prop_t
        if dt > 0.0:
            cap = None
            if self._has_obs and self._last_obs_t is not None:
                cap = self._last_obs_t + self.coast_max_sec
            dt_use = dt
            if cap is not None and t > cap:
                # 外推硬上限：只传播到 cap，之后位置冻结，绝不“凭空续命”。
                dt_use = max(0.0, cap - self._prop_t)
            if dt_use > 0.0:
                self._propagate(dt_use, min(t, cap) if cap is not None else t)
                self._prop_t += dt_use
            if cap is not None and t > cap:
                self._x[2] = 0.0
                self._x[3] = 0.0

        self._now = t
        self._state = self._build_state(t)
        return replace(self._state)

    def _propagate(self, dt, t_for_q):
        x, y, vx, vy = self._x
        self._x[0] = x + vx * dt
        self._x[1] = y + vy * dt

        # F(dt)：恒定速度模型。
        f = [[1.0, 0.0, dt, 0.0],
             [0.0, 1.0, 0.0, dt],
             [0.0, 0.0, 1.0, 0.0],
             [0.0, 0.0, 0.0, 1.0]]
        p = _mat4_mul(_mat4_mul(f, self._P), [[f[j][i] for j in range(4)]
                                             for i in range(4)])

        # Q(dt) 白噪声加速度模型，与方案 §2.3 一致：
        # q * [[dt^4/4, 0, dt^3/2, 0], ...]，q 单位 px²/s³。
        q = self.q * self._q_multiplier(t_for_q)
        dt2 = dt * dt
        dt3 = dt2 * dt
        dt4 = dt2 * dt2
        p[0][0] += q * dt4 / 4.0
        p[0][2] += q * dt3 / 2.0
        p[1][1] += q * dt4 / 4.0
        p[1][3] += q * dt3 / 2.0
        p[2][0] += q * dt3 / 2.0
        p[2][2] += q * dt2
        p[3][1] += q * dt3 / 2.0
        p[3][3] += q * dt2
        self._P = self._symmetrize(p)

    def _q_multiplier(self, t):
        mult = 1.0
        if self._climbing:
            mult = max(mult, _Q_CLIMB)
        if t < self._q_boost_until:
            mult = max(mult, _Q_LAND)
        return mult

    @staticmethod
    def _symmetrize(p):
        out = [[0.0] * 4 for _ in range(4)]
        for i in range(4):
            for j in range(i, 4):
                value = 0.5 * (p[i][j] + p[j][i])
                out[i][j] = out[j][i] = value
        for i in range(4):
            # 数值下限：协方差永远不为负，也避免后面 S 求逆退化。
            if out[i][i] < 1e-9:
                out[i][i] = 1e-9
        return out

    # ── 观测更新 ────────────────────────────────────────────────────
    def correct(self, obs: PoseObservation) -> PoseState:
        """融合一帧观测；只有 minimap + x/y 非 None 才进位置更新。"""
        t = _finite(getattr(obs, "t", None))
        if t is None:
            return replace(self._state)
        source = str(getattr(obs, "source", "") or "")
        kind = str(getattr(obs, "kind", "detect") or "").lower()
        sigma = _finite(getattr(obs, "sigma", 1.5))
        sigma = max(_MIN_SIGMA, 1.5 if sigma is None else sigma)
        ox = _finite(getattr(obs, "x", None))
        oy = _finite(getattr(obs, "y", None))

        if not self.enabled:
            return self._passthrough(obs, t, source, ox, oy, sigma)
        if t < self._now:
            # 迟到帧（补帧/多线程）不允许把状态时刻拉回去，否则 age 会立刻变正。
            t = self._now

        if kind == "yolo":
            # 位置权重 0：只更新身份一致性与相机位移，PoseState 一个字段都不动。
            # vision=False 时整条分支等价于“player=None”，连内部量也不写。
            if self.vision:
                self._observe_yolo(t, ox, oy)
            return replace(self._state)

        if source != "minimap" or ox is None or oy is None:
            # 屏幕脚底 Y 随镜头滚，不能当位置观测；但帧还在推进，必须让
            # predict 走时间（否则 band() 的信任窗会永远停在最后一次检出）。
            self.predict(t)
            return replace(self._state)

        # 先按“这帧有检出”作废事件窗口内的冲量先验，再让 predict 传播。
        # 必须在 predict 之前，否则窗口内已到 t1 的 tap 会先把速度改了。
        self._discard_taps_around(t)
        self.predict(t)

        gap = None if self._last_obs_t is None else t - self._last_obs_t
        if (not self._has_obs) or (gap is not None and gap > self.coast_max_sec):
            # 长时间无观测后恢复：旧协方差已经没有意义，直接按新观测重置，
            # 不做门控（否则会连续拒掉真实位置，永远回不来）。
            self._init_filter(ox, oy, sigma)
        else:
            rejected = self._update(ox, oy, sigma)
            if rejected:
                self._reject_streak += 1
                if self._reject_streak >= _GATE_REINIT_STREAK:
                    # 连续多帧都被拒：不是野值而是真实瞬移/标定漂移，按观测重置。
                    self._init_filter(ox, oy, sigma)
                else:
                    self._state = self._build_state(t)
                    return replace(self._state)

        self._reject_streak = 0
        self._has_obs = True
        self._last_obs_t = t
        self._state.obs_count += 1
        self._obs_times.append(t)
        self._last_detect_band_key = self._band_key(oy)
        self._state_key = self._last_detect_band_key
        self._snapped = False
        snapped, key = self._apply_snap(t, self._last_detect_band_key)
        self._snapped = snapped
        self._state_key = key
        self._state = self._build_state(t)
        return replace(self._state)

    def _passthrough(self, obs, t, source, ox, oy, sigma):
        """关闭态：不做任何滤波，把观测逐字段抄进 PoseState。"""
        if ox is not None:
            self._x[0] = ox
        if oy is not None:
            self._x[1] = oy
        valid = ox is not None and oy is not None
        key = None
        if source == "minimap" and ox is not None and oy is not None:
            key = self._band_key(oy)
            self._last_obs_t = t
            self._last_detect_band_key = key
            self._has_obs = True
        if valid:
            self._state.obs_count += 1
        self._now = max(self._now, t)
        self._state = PoseState(
            t=t, x=self._x[0], y=self._x[1], vx=0.0, vy=0.0,
            sx=sigma, sy=sigma, valid=bool(valid), coasting=False,
            age=0.0, source=str(source or ""),
            obs_count=self._state.obs_count, band_key=key, snapped=False,
        )
        return replace(self._state)

    def _init_filter(self, ox, oy, sigma):
        s2 = sigma * sigma
        v2 = _INIT_VEL_SIGMA * _INIT_VEL_SIGMA
        self._x = [ox, oy, 0.0, 0.0]
        self._P = [[s2, 0.0, 0.0, 0.0],
                   [0.0, s2, 0.0, 0.0],
                   [0.0, 0.0, v2, 0.0],
                   [0.0, 0.0, 0.0, v2]]
        self._prop_t = self._now

    def _update(self, ox, oy, sigma):
        """标准 KF 更新；返回 True 表示被 3σ 新息门控拒绝。"""
        p = self._P
        r = sigma * sigma
        s00 = p[0][0] + r
        s01 = p[0][1]
        s10 = p[1][0]
        s11 = p[1][1] + r
        det = s00 * s11 - s01 * s10
        if det <= 1e-12:
            return True
        rx = ox - self._x[0]
        ry = oy - self._x[1]
        # 马氏距离平方：d² = r^T S^-1 r；2 维观测用 3σ 就是 d² > 9 判野值。
        d2 = (rx * (s11 * rx - s01 * ry)
              + ry * (-s10 * rx + s00 * ry)) / det
        gate = self.gate_sigma
        if gate > 0.0 and d2 > gate * gate:
            return True

        inv = 1.0 / det
        si00 = s11 * inv
        si01 = -s01 * inv
        si10 = -s10 * inv
        si11 = s00 * inv
        # P H^T（4x2）再乘 S^-1 得 4x2 增益。
        pht = [[p[0][0], p[0][1]],
               [p[1][0], p[1][1]],
               [p[2][0], p[2][1]],
               [p[3][0], p[3][1]]]
        gain = [[pht[i][0] * si00 + pht[i][1] * si10,
                 pht[i][0] * si01 + pht[i][1] * si11] for i in range(4)]

        for i in range(4):
            self._x[i] += gain[i][0] * rx + gain[i][1] * ry

        out = [[0.0] * 4 for _ in range(4)]
        for i in range(4):
            for j in range(4):
                out[i][j] = (p[i][j]
                             - gain[i][0] * p[0][j]
                             - gain[i][1] * p[1][j])
        self._P = self._symmetrize(out)
        return False

    # ── 短按冲量 ────────────────────────────────────────────────────
    def apply_input(self, events) -> None:
        """登记短按事件；只吃 tap 且 (t1-t0) ≤ 0.12s，gain=0 时完全关闭。"""
        if not self.enabled or self.impulse_gain <= 0.0:
            return
        for event in events or ():
            kind = str(_pick(event, ("kind", "type"), "") or "").lower()
            if kind != "tap":
                continue
            t0 = _finite(_pick(event, ("t0", "start", "press_at")))
            t1 = _finite(_pick(event, ("t1", "end", "release_at")))
            if t0 is None or t1 is None:
                continue
            hold = t1 - t0
            if hold < 0.0 or hold > _IMPULSE_MAX_HOLD + 1e-9:
                continue
            key = _pick(event, ("key", "name", "direction"), "")
            sign = _direction_sign(key)
            if sign == 0.0:
                # 数字 direction 也认：+1 右、-1 左；0/未知一律不生成先验。
                try:
                    numeric = float(key)
                except (TypeError, ValueError):
                    numeric = 0.0
                sign = 1.0 if numeric > 0 else (-1.0 if numeric < 0 else 0.0)
            if sign == 0.0:
                continue
            self._pending_taps.append({
                "t0": t0, "t1": t1, "sign": sign,
                # 事件可能在观测之后才送到：登记时就按已有观测判一次。
                "discarded": self._obs_in_window(t0, t1),
            })

    def _obs_in_window(self, t0, t1):
        lo, hi = min(t0, t1) - 1e-9, max(t0, t1) + 1e-9
        return any(lo <= ot <= hi for ot in self._obs_times)

    def _discard_taps_around(self, t):
        for tap in self._pending_taps:
            if tap["t0"] - 1e-9 <= t <= tap["t1"] + 1e-9:
                tap["discarded"] = True

    def _resolve_taps(self, t):
        keep = []
        for tap in self._pending_taps:
            if tap["t1"] > t:
                keep.append(tap)
                continue
            if tap["discarded"] or self._obs_in_window(tap["t0"], tap["t1"]):
                self._tap_discarded += 1
                continue
            dv = tap["sign"] * self.impulse_gain * (tap["t1"] - tap["t0"])
            if dv != 0.0:
                self._x[2] += dv
                # 冲量是弱先验，给一个与 Δv 同量级的方差，别让它压过真实观测。
                self._P[2][2] += dv * dv * 0.25
            self._tap_applied += 1
        self._pending_taps = keep

    # ── 事件 ────────────────────────────────────────────────────────
    def notify(self, event: str, t: float) -> None:
        """阶段事件：climb_start/climb_end/landed/jump_off；未知事件忽略。"""
        name = str(event or "").strip().lower()
        t = _finite(t)
        if t is None:
            return
        self._now = max(self._now, t)
        if name == "climb_start":
            self._climbing = True
        elif name == "climb_end":
            self._climbing = False
        elif name == "landed":
            # 落地瞬间旧速度反向，先清零再放大 Q；吸附冻结一小段，避免吸错层。
            self._x[3] = 0.0
            self._state.vy = 0.0
            self._q_boost_until = max(self._q_boost_until, t + _LAND_BOOST_SEC)
            self._snap_block_until = max(self._snap_block_until,
                                         t + _SNAP_BLOCK_SEC)
        elif name == "jump_off":
            # 起跳/下跳离地：同样放大 Q，但不假定纵向速度（跳跃有向上分量）。
            self._q_boost_until = max(self._q_boost_until, t + _LAND_BOOST_SEC)
            self._snap_block_until = max(self._snap_block_until, t + 0.2)

    # ── 吸附 ────────────────────────────────────────────────────────
    def _apply_snap(self, t, raw_key):
        """把接近的平台/绳梯位置吸到中心线；返回 (snapped, 查表用层 key)。

        · 平台只吸 Y、不吸 X（方案 §2.4：X 严禁吸到平台中点，否则会张冠李戴）；
        · 平台要求 x 落在 [x_min, x_max] 内，且层 key 与 y_band 至多相邻一档；
        · 绳梯优先：x 吸到梯子 x，y 夹在 [y_top, y_bot]；
        · band_key 可以用吸附后的平台 y_band 做查表兜底，但 band() 的原始层判定
          不使用它（见 band() 注释）。
        """
        if not self.snap or self.topology is None:
            return False, raw_key
        if t < self._snap_block_until:
            return False, raw_key

        x, y = self._x[0], self._x[1]
        snapped = False
        key = raw_key

        # 绳梯先判：站在梯子上时平台吸附会让 y 跳到层中心，反而把人吸离梯子。
        best_ladder = None
        for lid, lx, y_top, y_bot in self._ladders():
            lo, hi = min(y_top, y_bot) - _SNAP_LADDER_Y_PAD_PX, \
                max(y_top, y_bot) + _SNAP_LADDER_Y_PAD_PX
            if not (lo <= y <= hi):
                continue
            dx = abs(x - lx)
            if dx > _SNAP_LADDER_X_PX:
                continue
            if best_ladder is None or dx < best_ladder[0]:
                best_ladder = (dx, lx, min(y_top, y_bot), max(y_top, y_bot))
        if best_ladder is not None:
            _, lx, y_top, y_bot = best_ladder
            self._x[0] = lx
            self._x[1] = min(max(y, y_top), y_bot)
            self._P[0][0] = min(self._P[0][0], _SNAP_SIGMA * _SNAP_SIGMA)
            self._P[1][1] = min(self._P[1][1], _SNAP_SIGMA * _SNAP_SIGMA)
            return True, key

        if self._climbing:
            # 爬梯期间禁止平台吸附：梯子中段的 y 不属于任何平台中心线。
            return False, key

        layer_px = max(0.01, float(cfg.MINIMAP_LAYER_BAND_PX))
        offset = int(cfg.MINIMAP_LAYER_KEY_OFFSET)
        best = None
        for pid, y_band, x_min, x_max in self._platforms():
            if raw_key is None:
                break
            if not (min(x_min, x_max) <= x <= max(x_min, x_max)):
                continue
            if y_band >= offset:
                # 标准小地图层 key → 换算回 ROI 像素中心线。
                if abs(int(y_band) - int(raw_key)) > 1:
                    continue
                y_center = (int(y_band) - offset + 0.5) * layer_px
            else:
                # 非小图层坐标：把 y_band 当“已经换算好的像素中心线”用，
                # 只接受 1 层带以内的候选，避免跨层乱吸。
                y_center = float(y_band)
                if abs(y_center - y) > layer_px:
                    continue
            dist = abs(y_center - y)
            if best is None or dist < best[0]:
                best = (dist, int(y_band), y_center)

        if best is None:
            return False, key

        _, y_band, y_center = best
        self._x[1] = y_center
        self._P[1][1] = min(self._P[1][1], _SNAP_SIGMA * _SNAP_SIGMA)
        return True, y_band

    def _rows(self, name):
        """读 duck-typing 只读协议；缺失/抛异常一律当空表，绝不让滤波崩主循环。"""
        accessor = getattr(self.topology, name, None)
        if accessor is None:
            return []
        try:
            data = accessor() if callable(accessor) else accessor
        except Exception:                                        # noqa: BLE001
            return []
        if data is None:
            return []
        try:
            return list(data)
        except TypeError:
            return []

    def _platforms(self):
        out = []
        for item in self._rows("platforms"):
            try:
                if isinstance(item, (tuple, list)):
                    if len(item) < 4:
                        continue
                    pid, y_band, x_min, x_max = item[:4]
                else:
                    pid = _pick(item, ("id", "platform_id"))
                    y_band = _pick(item, ("y_band", "band"))
                    x_min = _pick(item, ("x_min", "left"))
                    x_max = _pick(item, ("x_max", "right"))
                pid = int(pid)
                y_band = int(y_band)
                x_min = float(x_min)
                x_max = float(x_max)
            except Exception:                                    # noqa: BLE001
                continue
            out.append((pid, y_band, x_min, x_max))
        return out

    def _ladders(self):
        out = []
        for item in self._rows("ladders"):
            try:
                if isinstance(item, (tuple, list)):
                    if len(item) < 4:
                        continue
                    lid, lx, y_top, y_bot = item[:4]
                else:
                    lid = _pick(item, ("id", "ladder_id"))
                    lx = _pick(item, ("x", "left"))
                    y_top = _pick(item, ("y_top", "top", "y1"))
                    y_bot = _pick(item, ("y_bot", "bottom", "y2"))
                lid = int(lid)
                lx = float(lx)
                y_top = float(y_top)
                y_bot = float(y_bot)
            except Exception:                                    # noqa: BLE001
                continue
            out.append((lid, lx, y_top, y_bot))
        return out

    # ── 层基准（与 LayerResolver.band 同签名同语义）────────────────
    def _minimap_trusted(self):
        if (not self._has_obs or self._last_obs_t is None
                or self._last_detect_band_key is None):
            return False
        age = max(0.0, self._now - self._last_obs_t)
        return age <= float(cfg.MINIMAP_TRUST_AGE_SEC)

    def band(self, feet_y: float | None) -> tuple[int | None, str]:
        """层 key 来源：优先真实小地图检出，否则回退屏幕 floor(Y/带高)。

        返回 (band_key, source)，source 只有 "minimap"/"screen"：
          · mode="screen"：直接屏幕带号；
          · mode="minimap"：小地图不可信时返回 (None, "minimap")，由上层暂停；
          · mode="auto"：小地图可信用层 key，否则屏幕带号；
          · feet_y=None 时屏幕带号为 None。
        """
        mode = str(getattr(cfg, "PLATFORM_LAYER_SOURCE", "auto") or "auto")
        mode = mode.strip().lower()
        if mode == "screen":
            return self._screen_band(feet_y)
        if self._minimap_trusted():
            return int(self._last_detect_band_key), "minimap"
        if mode == "minimap":
            return None, "minimap"
        return self._screen_band(feet_y)

    @staticmethod
    def _screen_band(feet_y):
        if feet_y is None:
            return None, "screen"
        feet_y = _finite(feet_y)
        if feet_y is None:
            return None, "screen"
        step = max(1.0, float(cfg.PLATFORM_BAND_PX))
        return int(math.floor(feet_y / step)), "screen"

    @staticmethod
    def _band_key(y):
        # 与 MinimapTracker._band_key 同口径（max(1.0,...)）：配置允许把带高调到
        # 0.5，若这里用更小的下限，同一 my 会和 LayerResolver 算出不同层 key。
        step = max(1.0, float(cfg.MINIMAP_LAYER_BAND_PX))
        return int(cfg.MINIMAP_LAYER_KEY_OFFSET) + int(math.floor(float(y) / step))

    # ── 输出 ────────────────────────────────────────────────────────
    def _build_state(self, t):
        age = 0.0
        valid = False
        if self._has_obs and self._last_obs_t is not None:
            age = max(0.0, t - self._last_obs_t)
            valid = age <= self.coast_max_sec + 1e-9
        if not valid:
            self._x[2] = 0.0
            self._x[3] = 0.0
        coasting = bool(valid and age > 1e-9)
        sx = math.sqrt(max(self._P[0][0], 0.0))
        sy = math.sqrt(max(self._P[1][1], 0.0))
        return PoseState(
            t=t, x=self._x[0], y=self._x[1],
            vx=self._x[2], vy=self._x[3],
            sx=sx, sy=sy, valid=valid, coasting=coasting, age=age,
            source="minimap" if self._has_obs else "",
            obs_count=self._state.obs_count,
            band_key=self._state_key if valid else None,
            snapped=bool(self._snapped and valid),
        )

    def _observe_yolo(self, t, ox, oy):
        """YOLO 弱观测：只更新身份一致性与相机位移，位置权重 0。"""
        self.identity_ok = True
        if oy is None:
            return
        if self._last_yolo_t is not None and t > self._last_yolo_t:
            dt = t - self._last_yolo_t
            if dt <= 1.0:
                # 一帧之差超过 1s 说明中间断流，速度差分没有意义。
                self.camera_vy = (oy - self._last_yolo_y) / dt
        self._last_yolo_t = t
        self._last_yolo_y = oy

    def snapshot(self) -> dict:
        """返回与 PoseState 逐字段对应的普通 dict（关闭态也是同一套字段）。"""
        s = self._state
        return {
            "t": s.t, "x": s.x, "y": s.y, "vx": s.vx, "vy": s.vy,
            "sx": s.sx, "sy": s.sy, "valid": s.valid,
            "coasting": s.coasting, "age": s.age, "source": s.source,
            "obs_count": s.obs_count, "band_key": s.band_key,
            "snapped": s.snapped,
        }
