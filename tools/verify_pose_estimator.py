# -*- coding: utf-8 -*-
"""姿态估计器离线自检（不需要游戏、不按键、不 import numpy）。

覆盖定稿方案 §14.1 契约里可离线验证的每一类语义：
  · 契约形状：dataclass 字段/默认值、构造签名、方法签名；
  · predict/correct 收敛（匀速 10Hz 输入后速度误差 < 5%、sx 下降）；
  · 3σ 新息门控丢野值 + 连续 4 帧后按观测重置；
  · 无观测 coast 退化（0.5s 内 valid/coasting=True，超过即 False，位置冻结）；
  · 短按冲量：只吃 tap ≤0.12s、方向符号、窗口内有观测丢弃、gain=0 关闭；
  · 平台/绳梯吸附：只吸接近且 x 在平台区间内的候选、爬梯/落地窗内禁用；
  · enabled=False 时 snapshot 与直通观测逐字段一致；
  · band() 与 LayerResolver.band 同签名同语义（screen/minimap/auto 三种模式）；
  · vision=False 与 player=None 逐字段等价（YOLO 弱观测位置权重 0）；
  · 源码无 numpy/cv2/拓扑/输入/FSM 依赖；
  · 定位滞后对比：合成匀速/急停/瞬移重生轨迹，比对 5 帧中位数与估计器的
    滞后、超调、停稳检出帧数；断言急停不超调、重生 2 帧内收敛、lost 后
    不残留速度、grace 内预测 / 超时回退、NaN 回退中位数并 WARNING；
  · 接线与配置契约：main 已用抓帧单调时钟接入，POSE_FILTER_* 默认值
    与 _SPEC 类型/范围校验生效。

跑法：python -m tools.verify_pose_estimator
"""

from __future__ import annotations

import ast
import dataclasses
import inspect
import logging
import math
import os
import sys
from collections import deque

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

NUMPY_BEFORE = "numpy" in sys.modules

from src import config as cfg  # noqa: E402
from src.custom_config import _check_value  # noqa: E402
from src.pose_bridge import PoseBridge  # noqa: E402
from src.pose_estimator import (  # noqa: E402
    InputEvent, PoseEstimator, PoseObservation, PoseState,
)

PASS = 0
FAIL = 0
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MODULE_PATH = os.path.join(ROOT, "src", "pose_estimator.py")


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  [OK]   {name}")
    else:
        FAIL += 1
        print(f"  [FAIL] {name}  {detail}")


def close(a, b, tol=1e-6):
    try:
        return abs(float(a) - float(b)) <= tol
    except (TypeError, ValueError):
        return False


def state_map(state):
    return {f.name: getattr(state, f.name) for f in dataclasses.fields(PoseState)}


def feed_uniform(est, frames=31, start_x=20.0, vx=30.0, y=40.0, dt=0.1):
    """10Hz 匀速输入，附带 ±0.2px 的确定性抖动（模拟黄点量化误差）。"""
    last = None
    for k in range(frames):
        t = k * dt
        x = start_x + vx * t + ((k % 5) - 2) * 0.2
        last = est.correct(PoseObservation(
            t=t, x=x, y=y, source="minimap", sigma=1.5, kind="detect"))
    return last


class FakeTopology:
    """最小只读协议：platforms()/ladders() 返回契约里的四元组。"""

    def __init__(self, platforms=(), ladders=(), boom=False):
        self._platforms = list(platforms)
        self._ladders = list(ladders)
        self._boom = boom

    def platforms(self):
        if self._boom:
            raise RuntimeError("topology broken")
        return list(self._platforms)

    def ladders(self):
        if self._boom:
            raise RuntimeError("topology broken")
        return list(self._ladders)


# ── 1. 契约形状 ────────────────────────────────────────────────────
def check_contract():
    print("\n[1] 契约形状")
    obs_fields = [f.name for f in dataclasses.fields(PoseObservation)]
    check("PoseObservation 字段顺序",
          obs_fields == ["t", "x", "y", "source", "sigma", "kind"],
          str(obs_fields))
    obs_defaults = {f.name: f.default for f in dataclasses.fields(PoseObservation)}
    check("PoseObservation sigma 默认 1.5", close(obs_defaults.get("sigma"), 1.5))
    check("PoseObservation kind 默认 detect", obs_defaults.get("kind") == "detect")
    check("PoseObservation frozen",
          PoseObservation.__dataclass_params__.frozen)

    state_fields = [f.name for f in dataclasses.fields(PoseState)]
    check("PoseState 字段顺序", state_fields == [
        "t", "x", "y", "vx", "vy", "sx", "sy",
        "valid", "coasting", "age", "source", "obs_count",
        "band_key", "snapped"], str(state_fields))

    sig = inspect.signature(PoseEstimator.__init__)
    params = [p for name, p in sig.parameters.items() if name != "self"]
    names = [p.name for p in params]
    check("构造参数顺序", names == [
        "topology", "clock", "enabled", "q", "gate_sigma",
        "coast_max_sec", "snap", "impulse_gain", "vision"], str(names))
    check("构造参数全部 keyword-only",
          all(p.kind is inspect.Parameter.KEYWORD_ONLY for p in params))
    defaults = {p.name: p.default for p in params}
    check("构造默认值",
          defaults["topology"] is None and defaults["enabled"] is False
          and close(defaults["q"], 8.0) and close(defaults["gate_sigma"], 3.0)
          and close(defaults["coast_max_sec"], 0.5)
          and defaults["snap"] is False
          and close(defaults["impulse_gain"], 0.0)
          and defaults["vision"] is False,
          str(defaults))
    check("clock 默认可调用", callable(defaults["clock"]))

    method_specs = {
        "reset": ["self", "reason"],
        "predict": ["self", "t"],
        "correct": ["self", "obs"],
        "apply_input": ["self", "events"],
        "notify": ["self", "event", "t"],
        "band": ["self", "feet_y"],
        "snapshot": ["self"],
    }
    for name, expected in method_specs.items():
        fn = getattr(PoseEstimator, name, None)
        got = list(inspect.signature(fn).parameters) if fn else []
        check(f"{name}() 签名", got == expected, str(got))
    check("reset reason 默认空串",
          inspect.signature(PoseEstimator.reset).parameters["reason"].default == "")

    ev_fields = [f.name for f in dataclasses.fields(InputEvent)]
    check("InputEvent 最小字段", ev_fields == ["kind", "key", "t0", "t1"],
          str(ev_fields))


# ── 2. reset / 初值 ─────────────────────────────────────────────────
def check_reset():
    print("\n[2] reset 与初值")
    est = PoseEstimator(enabled=True, clock=lambda: 7.0)
    st = est.reset("map_change")
    check("reset 返回时刻取 clock()", close(st.t, 7.0), str(st.t))
    check("reset 无位置", close(st.x, 0.0) and close(st.y, 0.0))
    check("reset 无效", st.valid is False and st.coasting is False)
    check("reset 计数清零", st.obs_count == 0)
    check("reset 层 key 为空", st.band_key is None and st.snapped is False)
    check("reset 来源为空", st.source == "")
    pred = est.predict(9.0)
    check("无观测 predict 仍无效", pred.valid is False and pred.coasting is False)
    key, source = est.band(181)
    check("无观测 band 回退屏幕", key == 2 and source == "screen",
          f"{key},{source}")


# ── 3. 收敛 ────────────────────────────────────────────────────────
def check_convergence():
    print("\n[3] predict/correct 收敛")
    first_est = PoseEstimator(enabled=True, clock=lambda: 0.0)
    first = first_est.correct(PoseObservation(t=0.0, x=20.0, y=40.0,
                                              source="minimap", sigma=1.5))
    check("首帧 sx=观测 sigma", close(first.sx, 1.5), str(first.sx))
    est = PoseEstimator(enabled=True, clock=lambda: 0.0)
    last = feed_uniform(est, frames=31)
    check("速度收敛到 30±5%", abs(last.vx - 30.0) <= 1.5, str(last.vx))
    check("vy 收敛到 0±1.5", abs(last.vy) <= 1.5, str(last.vy))
    check("位置误差 < 2px", abs(last.x - (20.0 + 30.0 * 3.0)) <= 2.0, str(last.x))
    check("sx 收敛下降", last.sx < first.sx and last.sx <= 1.2, str(last.sx))
    check("观测计数", last.obs_count == 31, str(last.obs_count))
    check("收敛后 valid 且非 coasting",
          last.valid is True and last.coasting is False)
    check("source=minimap", last.source == "minimap")

    # 垂直匀速：F 的 y 行必须乘 vy（写成 vx 时 vy 永远不被修正、coast 不外推）。
    vert = PoseEstimator(enabled=True, clock=lambda: 0.0)
    last_v = None
    for k in range(31):
        t = k * 0.1
        last_v = vert.correct(PoseObservation(
            t=t, x=50.0, y=20.0 + 30.0 * t, source="minimap"))
    check("垂直速度收敛到 30±5%", abs(last_v.vy - 30.0) <= 1.5, str(last_v.vy))
    check("垂直位置误差 < 2px",
          abs(last_v.y - (20.0 + 30.0 * 3.0)) <= 2.0, str(last_v.y))
    check("垂直运动不污染 vx", abs(last_v.vx) <= 1.5, str(last_v.vx))
    coast_y = vert.predict(3.3)
    check("coast 按 vy 纵向续推 ≈9px",
          abs(coast_y.y - (110.0 + 9.0)) <= 1.5, str(coast_y.y))

    # 关闭态不滤波：同样的输入速度必须恒为 0。
    off = PoseEstimator(enabled=False, clock=lambda: 0.0)
    off_last = feed_uniform(off, frames=31)
    check("关闭态不估速度", close(off_last.vx, 0.0) and close(off_last.vy, 0.0))
    check("关闭态 x 直通最后一帧",
          close(off_last.x, 20.0 + 30.0 * 3.0 + ((30 % 5) - 2) * 0.2),
          str(off_last.x))


# ── 4. 3σ 门控 ─────────────────────────────────────────────────────
def check_gate():
    print("\n[4] 3σ 门控与连续野值重置")
    est = PoseEstimator(enabled=True, gate_sigma=3.0, clock=lambda: 0.0)
    last = feed_uniform(est, frames=31)
    pred_x = last.x + last.vx * 0.1
    st = est.correct(PoseObservation(t=3.1, x=pred_x + 60.0, y=40.0,
                                     source="minimap"))
    check("单帧野值被拒（x 不跟跳）", abs(st.x - pred_x) <= 5.0, str(st.x))
    check("单帧野值不增加 obs_count", st.obs_count == 31, str(st.obs_count))

    # 连续野值：第 4 帧判真实瞬移，按观测重置（速度清零）。
    last_x = st.x
    for i in range(3):
        last_x = pred_x + 60.0 + 20.0 * i
        st = est.correct(PoseObservation(
            t=3.2 + 0.1 * i, x=last_x, y=40.0, source="minimap"))
    check("连续 4 帧野值后接受并重置", abs(st.x - last_x) <= 1e-6, str(st.x))
    check("重置后速度清零", close(st.vx, 0.0) and close(st.vy, 0.0))
    check("重置后 obs_count 增加", st.obs_count == 32, str(st.obs_count))


# ── 5. coast 退化 ──────────────────────────────────────────────────
def check_coast():
    print("\n[5] 无观测 coast 退化")
    est = PoseEstimator(enabled=True, coast_max_sec=0.5, clock=lambda: 0.0)
    for k in range(11):
        t = k * 0.1
        est.correct(PoseObservation(t=t, x=20.0 + 10.0 * t, y=40.0,
                                    source="minimap"))
    st = est.predict(1.3)
    check("0.3s 无观测仍 valid", st.valid is True)
    check("0.3s 标记 coasting", st.coasting is True)
    check("age≈0.3", close(st.age, 0.3, 1e-6), str(st.age))
    st = est.predict(1.6)
    check("0.6s 后 valid=False", st.valid is False)
    check("0.6s 后 coasting=False", st.coasting is False)
    check("age≈0.6 持续递增", close(st.age, 0.6, 1e-6), str(st.age))
    check("失效后速度清零", close(st.vx, 0.0) and close(st.vy, 0.0))
    frozen_x = st.x
    st = est.predict(3.0)
    check("失效后位置冻结不外推", close(st.x, frozen_x, 1e-9), str(st.x))
    check("age 继续递增", st.age >= 2.0 - 1e-9, str(st.age))
    check("失效后 band_key 置空", st.band_key is None)


# ── 6. 短按冲量 ────────────────────────────────────────────────────
def _tap_base(gain):
    est = PoseEstimator(enabled=True, impulse_gain=gain, clock=lambda: 0.0)
    for k in range(6):
        est.correct(PoseObservation(t=k * 0.1, x=50.0, y=40.0,
                                    source="minimap"))
    return est


def check_tap():
    print("\n[6] 短按冲量")
    est = _tap_base(0.0)
    est.apply_input([InputEvent("tap", "right", 0.6, 0.65)])
    st = est.predict(0.7)
    check("gain=0 完全关闭（不登记）", est._pending_taps == [])
    check("gain=0 速度不变", close(st.vx, 0.0), str(st.vx))

    est = _tap_base(400.0)
    est.apply_input([{"kind": "tap", "key": "right", "t0": 0.6, "t1": 0.65}])
    st = est.predict(0.7)
    check("右 tap 产生 +20px/s", close(st.vx, 20.0, 1e-6), str(st.vx))

    est = _tap_base(400.0)
    est.apply_input([InputEvent("tap", "left", 0.6, 0.65)])
    st = est.predict(0.7)
    check("左 tap 产生 -20px/s", close(st.vx, -20.0, 1e-6), str(st.vx))

    est = _tap_base(400.0)
    est.apply_input([InputEvent("tap", "right", 0.6, 0.80)])
    st = est.predict(0.9)
    check("按住 >0.12s 不算冲量", close(st.vx, 0.0), str(st.vx))

    est = _tap_base(400.0)
    est.apply_input([InputEvent("tap", "right", 0.6, 0.65)])
    st = est.correct(PoseObservation(t=0.62, x=50.0, y=40.0,
                                     source="minimap"))
    check("窗口内有观测 → 丢弃先验", close(st.vx, 0.0), str(st.vx))
    st = est.predict(0.7)
    check("窗口内观测后冲量不再生效", close(st.vx, 0.0), str(st.vx))
    check("丢弃计数", est._tap_discarded == 1, str(est._tap_discarded))

    est = _tap_base(400.0)
    est.correct(PoseObservation(t=0.62, x=50.0, y=40.0, source="minimap"))
    est.apply_input([InputEvent("tap", "right", 0.6, 0.65)])
    st = est.predict(0.7)
    check("事件晚于观测送达也丢弃", close(st.vx, 0.0), str(st.vx))


# ── 7. 平台/绳梯吸附 ───────────────────────────────────────────────
def check_snap():
    print("\n[7] 平台/绳梯吸附")
    topo = FakeTopology(platforms=[(1, 1005, 0.0, 100.0)])
    est = PoseEstimator(topology=topo, enabled=True, snap=True,
                        clock=lambda: 0.0)
    st = est.correct(PoseObservation(t=1.0, x=50.0, y=15.9,
                                     source="minimap"))
    check("平台 Y 吸到层中心线 16.5", close(st.y, 16.5), str(st.y))
    check("平台 X 不被吸到中点", close(st.x, 50.0), str(st.x))
    check("snapped=True", st.snapped is True)
    check("吸附后 band_key=平台 y_band", st.band_key == 1005, str(st.band_key))
    check("吸附轴 sy 收敛 0.5", close(st.sy, 0.5), str(st.sy))

    # x 不在平台区间：不吸（防止张冠李戴）。
    est = PoseEstimator(topology=topo, enabled=True, snap=True,
                        clock=lambda: 0.0)
    st = est.correct(PoseObservation(t=1.0, x=150.0, y=15.9,
                                     source="minimap"))
    check("平台外 x 不吸附", st.snapped is False and close(st.y, 15.9),
          f"{st.snapped},{st.y}")

    # 绳梯：x 吸到梯子 x，y 夹在端点内。
    topo = FakeTopology(ladders=[(7, 60.0, 10.0, 50.0)])
    est = PoseEstimator(topology=topo, enabled=True, snap=True,
                        clock=lambda: 0.0)
    st = est.correct(PoseObservation(t=1.0, x=62.5, y=30.0,
                                     source="minimap"))
    check("绳梯 x 吸附到 60", close(st.x, 60.0), str(st.x))
    check("绳梯 y 保持 30", close(st.y, 30.0), str(st.y))
    check("绳梯 snapped=True", st.snapped is True)
    check("绳梯 sx/sy 收敛 0.5", close(st.sx, 0.5) and close(st.sy, 0.5),
          f"{st.sx},{st.sy}")

    # 爬梯期间禁止平台吸附（梯子中段不属于任何平台中心线）。
    est = PoseEstimator(topology=FakeTopology(
        platforms=[(1, 1005, 0.0, 100.0)]), enabled=True, snap=True,
        clock=lambda: 0.0)
    est.notify("climb_start", 0.9)
    st = est.correct(PoseObservation(t=1.0, x=50.0, y=15.9,
                                     source="minimap"))
    check("爬梯中不吸平台", st.snapped is False and close(st.y, 15.9),
          f"{st.snapped},{st.y}")
    est.notify("climb_end", 1.1)

    # 落地窗口内冻结平台吸附。
    est = PoseEstimator(topology=topo, enabled=True, snap=True,
                        clock=lambda: 0.0)
    est.notify("landed", 0.9)
    st = est.correct(PoseObservation(t=1.0, x=50.0, y=15.9,
                                     source="minimap"))
    check("落地窗内不吸平台", st.snapped is False, str(st.y))

    # 拓扑 provider 抛异常：退化为不吸附，不能把主循环带崩。
    est = PoseEstimator(topology=FakeTopology(boom=True), enabled=True,
                        snap=True, clock=lambda: 0.0)
    st = est.correct(PoseObservation(t=1.0, x=50.0, y=15.9,
                                     source="minimap"))
    check("拓扑异常时安全退化", st.snapped is False and close(st.y, 15.9))

    # 关闭态即使 snap=True 也不吸附。
    est = PoseEstimator(topology=FakeTopology(
        platforms=[(1, 1005, 0.0, 100.0)]), enabled=False, snap=True,
        clock=lambda: 0.0)
    st = est.correct(PoseObservation(t=1.0, x=50.0, y=15.9,
                                     source="minimap"))
    check("关闭态不吸附", st.snapped is False and close(st.y, 15.9))


# ── 8. 关闭态逐字段等价 ────────────────────────────────────────────
def check_disabled():
    print("\n[8] enabled=False 直通等价")
    est = PoseEstimator(enabled=False, clock=lambda: 0.0)
    obs = PoseObservation(t=5.0, x=12.0, y=21.0, source="minimap",
                          sigma=2.0, kind="detect")
    st = est.correct(obs)
    snap = est.snapshot()
    expected = {
        "t": 5.0, "x": 12.0, "y": 21.0, "vx": 0.0, "vy": 0.0,
        "sx": 2.0, "sy": 2.0, "valid": True, "coasting": False,
        "age": 0.0, "source": "minimap", "obs_count": 1,
        "band_key": 1007, "snapped": False,
    }
    check("snapshot 字段集合与 PoseState 一致",
          set(snap) == {f.name for f in dataclasses.fields(PoseState)},
          str(sorted(snap)))
    check("snapshot 与直通观测逐字段一致", snap == expected, str(snap))
    check("correct 返回值与 snapshot 一致", state_map(st) == snap)
    pred = est.predict(9.0)
    check("关闭态 predict 不改状态", state_map(pred) == snap, str(state_map(pred)))

    # 无位置观测：valid=False，但不能编位置。
    st = est.correct(PoseObservation(t=6.0, x=None, y=None, source="screen"))
    check("关闭态空观测 valid=False", st.valid is False)
    check("关闭态空观测保留最后位置", close(st.x, 12.0) and close(st.y, 21.0))
    check("关闭态空观测 source=screen", st.source == "screen")


# ── 9. band() 兼容 ─────────────────────────────────────────────────
def check_band():
    print("\n[9] band() 与 LayerResolver 兼容")
    old_mode = cfg.PLATFORM_LAYER_SOURCE
    try:
        cfg.PLATFORM_LAYER_SOURCE = "screen"
        est = PoseEstimator(enabled=True, clock=lambda: 0.0)
        check("screen 模式带号", est.band(181) == (2, "screen"), str(est.band(181)))
        est.correct(PoseObservation(t=1.0, x=50.0, y=15.9, source="minimap"))
        check("screen 模式无视小地图", est.band(181) == (2, "screen"))
        check("feet_y=None", est.band(None) == (None, "screen"))

        cfg.PLATFORM_LAYER_SOURCE = "auto"
        est = PoseEstimator(enabled=True, clock=lambda: 0.0)
        check("auto 无观测回退屏幕", est.band(181) == (2, "screen"))
        est.correct(PoseObservation(t=1.0, x=50.0, y=15.9, source="minimap"))
        check("auto 新鲜检出用 1005", est.band(181) == (1005, "minimap"),
              str(est.band(181)))
        est.predict(1.3)
        check("auto 超过信任窗回退屏幕", est.band(181) == (2, "screen"),
              str(est.band(181)))

        cfg.PLATFORM_LAYER_SOURCE = "minimap"
        est = PoseEstimator(enabled=True, clock=lambda: 0.0)
        check("minimap 强制且无检出 → (None,minimap)",
              est.band(181) == (None, "minimap"), str(est.band(181)))
        est.correct(PoseObservation(t=1.0, x=50.0, y=15.9, source="minimap"))
        check("minimap 强制且新鲜 → 1005",
              est.band(181) == (1005, "minimap"), str(est.band(181)))
        est.predict(1.3)
        check("minimap 强制失效 → (None,minimap)",
              est.band(181) == (None, "minimap"), str(est.band(181)))
    finally:
        cfg.PLATFORM_LAYER_SOURCE = old_mode

    check("band 返回 source 只有两种",
          all(est.band(v)[1] in ("minimap", "screen")
              for v in (0, 90, 181, None)))


# ── 10. 视觉弱观测等价 ─────────────────────────────────────────────
def check_vision():
    print("\n[10] vision=False 与 player=None 等价")
    for vision in (False, True):
        est = PoseEstimator(enabled=True, vision=vision, clock=lambda: 0.0)
        for k in range(6):
            est.correct(PoseObservation(t=k * 0.1, x=50.0 + k, y=40.0,
                                        source="minimap"))
        before = state_map(est._state)
        est.correct(PoseObservation(t=0.55, x=900.0, y=200.0,
                                    source="screen", kind="yolo"))
        after = state_map(est._state)
        check(f"vision={vision} YOLO 不改任何 PoseState 字段",
              before == after, str(after))
        if vision:
            check("vision=True 更新身份一致性", est.identity_ok is True)
            est.correct(PoseObservation(t=0.65, x=900.0, y=210.0,
                                        source="screen", kind="yolo"))
            check("vision=True 更新相机位移",
                  close(est.camera_vy, 100.0, 1e-6), str(est.camera_vy))
        else:
            check("vision=False 不写身份一致性", est.identity_ok is None)
            check("vision=False 不写相机位移", est.camera_vy is None)

    # source=screen 的位置观测在开启态也不得改位置（只认 minimap），但时间要推进。
    est = PoseEstimator(enabled=True, clock=lambda: 0.0)
    est.correct(PoseObservation(t=0.0, x=50.0, y=40.0, source="minimap"))
    before = state_map(est._state)
    est.correct(PoseObservation(t=0.1, x=999.0, y=999.0, source="screen",
                                kind="detect"))
    after = state_map(est._state)
    check("screen 观测不进位置更新",
          all(close(after[k], before[k]) for k in ("x", "y", "vx", "vy")),
          str(after))
    check("screen 观测仍推进 age", after["age"] >= 0.1 - 1e-9, str(after["age"]))
    check("screen 观测推进内部时钟",
          close(est._now, 0.1) and est.band(181)[1] == "minimap",
          f"{est._now},{est.band(181)}")
    # 断掉小地图后必须随时间回退，不能永远停在最后一次检出的信任窗里。
    est.correct(PoseObservation(t=5.0, x=None, y=None, source="screen"))
    check("长时间无小地图后 band 回退屏幕", est.band(181) == (2, "screen"),
          str(est.band(181)))
    check("长时间无观测后 valid=False", est._state.valid is False)


# ── 11. 静态依赖 ───────────────────────────────────────────────────
def check_static():
    print("\n[11] 静态依赖与 numpy 隔离")
    with open(MODULE_PATH, "r", encoding="utf-8") as fh:
        source = fh.read()
    tree = ast.parse(source)
    imports = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imports.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0 and node.module:
                imports.add(node.module.split(".")[0])
    forbidden = {"numpy", "cv2", "map_topology", "topology_manager",
                 "controller", "combat_fsm", "keyboard_backend", "main",
                 "input", "minimap_tracker", "detector"}
    check("不 import 禁依赖", not (imports & forbidden),
          str(sorted(imports & forbidden)))
    check("只依赖 stdlib + config",
          imports <= {"__future__", "math", "time", "collections",
                      "dataclasses", "config"},
          str(sorted(imports)))
    check("源码无 np. 别名", "np." not in source)
    check("import 本模块未引入 numpy",
          ("numpy" in sys.modules) == NUMPY_BEFORE)


# ── 12. 定位滞后：中位数 vs 估计器 ─────────────────────────────────
class _LogCapture(logging.Handler):
    def __init__(self):
        super().__init__()
        self.messages = []

    def emit(self, record):
        self.messages.append(record.getMessage())


def _median_step(history, sample):
    """与 MinimapTracker._median 同算法：deque(maxlen=平滑帧数) 取中位。"""
    history.append(sample)
    xs = sorted(p[0] for p in history)
    ys = sorted(p[1] for p in history)
    mid = len(xs) // 2
    return (xs[mid], ys[mid])


def _simulate_track(trajectory, *, use_estimator, duration, seed=0,
                    lost_window=None, gap_after=None):
    """60fps 主循环 + 10Hz 检出；返回 (rows, bridge)。

    rows 每项 = (t, truth_x, out_x, out_vx, fresh, valid)
    """
    detect_dt = float(cfg.MINIMAP_INTERVAL_SEC)
    bridge = PoseBridge(clock=lambda: 0.0) if use_estimator else None
    history = deque(maxlen=max(1, int(cfg.MINIMAP_SMOOTH_FRAMES)))
    rng = __import__("random").Random(seed)
    held = None
    next_det = 0.0
    t = 0.0
    rows = []
    while t <= duration + 1e-9:
        truth = float(trajectory(t))
        fresh = t >= next_det - 1e-9
        if gap_after is not None and t >= gap_after:
            fresh = False
        lost = bool(lost_window and lost_window[0] <= t < lost_window[1])
        raw = None
        if fresh:
            raw = (truth + rng.uniform(-0.2, 0.2),
                   40.0 + rng.uniform(-0.2, 0.2))
            held = _median_step(history, raw)
            next_det += detect_dt
        if bridge is not None:
            out, valid = bridge.update(
                t, median=held, raw=raw, fresh=fresh, lost=lost)
            vx = bridge.estimator.snapshot()["vx"]
        else:
            out, valid, vx = held, held is not None, 0.0
        rows.append((t, truth, None if out is None else out[0], vx,
                     fresh, valid))
        t += 1.0 / 60.0
    return rows, bridge


def _steady_error(rows, lo, hi):
    errs = [abs(out - truth) for (t, truth, out, _vx, _f, _ok) in rows
            if lo <= t <= hi and out is not None]
    if not errs:
        return 0.0, 0.0
    return sum(errs) / len(errs), max(errs)


def _stop_metrics(rows, stop_at, tol=2.0, v_tol=2.0):
    """返回 (可观测后超调 px, 停稳检出帧数, 单样本预测前冲 px)。

    急停时刻本身没有观测：从 stop_at 到下一次检出之间只能按旧速度预测，
    这段前冲 = 一个检出周期，是 10Hz 传感器的物理下限；真正要断言的是
    “看到急停后不再继续超调”（统计第一个急停后检出及其之后）。
    """
    detect_after = [r for r in rows
                    if r[0] > stop_at + 1e-9 and r[4] and r[2] is not None]
    if not detect_after:
        return 99.0, 99, 99.0
    first_at = detect_after[0][0]
    over = max(r[2] - r[1] for r in rows
               if r[0] >= first_at - 1e-9 and r[2] is not None)
    pre_over = max(r[2] - r[1] for r in rows
                   if stop_at <= r[0] <= first_at and r[2] is not None)
    for index, row in enumerate(detect_after, 1):
        if abs(row[2] - row[1]) <= tol and abs(row[3]) <= v_tol:
            return over, index, pre_over
    return over, 99, pre_over


def _teleport_error(rows, jump_at, frames=2):
    detect_after = [r for r in rows
                    if r[0] >= jump_at - 1e-9 and r[4] and r[2] is not None]
    errs = [abs(r[2] - r[1]) for r in detect_after[:frames]]
    return max(errs) if errs else 99.0


def check_latency_vs_median():
    print("\n[12] 定位滞后：5 帧中位数 vs 姿态估计器")
    vx = 30.0
    uniform = lambda t: 20.0 + vx * t
    stop_at = 3.0
    stopped = lambda t: 20.0 + vx * min(t, stop_at)

    med_rows, _ = _simulate_track(uniform, use_estimator=False, duration=3.0)
    est_rows, _ = _simulate_track(uniform, use_estimator=True, duration=3.0)
    med_avg, med_max = _steady_error(med_rows, 1.0, 2.9)
    est_avg, est_max = _steady_error(est_rows, 1.0, 2.9)
    print(f"  匀速 {vx:.0f}px/s：中位数 滞后 均值={med_avg:.2f}px"
          f"({med_avg / vx:.2f}s) 最大={med_max:.2f}px({med_max / vx:.2f}s)；"
          f"估计器 均值={est_avg:.2f}px({est_avg / vx:.3f}s) "
          f"最大={est_max:.2f}px({est_max / vx:.3f}s)")
    check("估计器滞后 < 中位数的一半", est_avg < med_avg * 0.5,
          f"{est_avg:.3f} vs {med_avg:.3f}")
    check("估计器匀速滞后 < 0.02s", est_max / vx < 0.02,
          f"{est_max / vx:.4f}s")
    check("中位数滞后 >= 0.18s（问题可复现）", med_avg / vx >= 0.18,
          f"{med_avg / vx:.3f}s")

    med_stop, _ = _simulate_track(stopped, use_estimator=False,
                                  duration=4.2)
    est_stop, _ = _simulate_track(stopped, use_estimator=True,
                                  duration=4.2)
    med_over, med_settle, med_pre = _stop_metrics(med_stop, stop_at)
    est_over, est_settle, est_pre = _stop_metrics(est_stop, stop_at)
    print(f"  急停：中位数 超调={med_over:.2f}px 停稳={med_settle} 检出帧；"
          f"估计器 超调={est_over:.2f}px 停稳={est_settle} 检出帧"
          f"（单样本预测前冲={est_pre:.2f}px，10Hz 物理下限）")
    check("急停不超调（观测到之后 ≤1px）", est_over <= 1.0,
          f"{est_over:.3f}px")
    check("急停前冲不超过一个检出周期", est_pre <= vx * 0.1 + 1.0,
          f"{est_pre:.3f}px")
    check("急停停稳 ≤2 个检出帧", est_settle <= 2, f"{est_settle} 帧")
    check("急停停稳不慢于中位数", est_settle <= med_settle,
          f"{est_settle} vs {med_settle}")

    # 瞬移/重生：位置跳变 70px（超过 JUMP_PX），要求 2 个检出帧内收敛。
    jump_at = 2.0
    jump_x = 70.0
    respawn = lambda t: 20.0 + vx * t + (jump_x if t >= jump_at else 0.0)
    med_tp, _ = _simulate_track(respawn, use_estimator=False, duration=3.0)
    est_tp, _ = _simulate_track(respawn, use_estimator=True,
                                duration=3.0)
    est_err = _teleport_error(est_tp, jump_at)
    med_err = _teleport_error(med_tp, jump_at)
    print(f"  瞬移重生：估计器 2 帧内最大误差={est_err:.2f}px；"
          f"中位数={med_err:.2f}px")
    check("重生后 2 个检出帧内收敛（≤2px）", est_err <= 2.0,
          f"{est_err:.3f}px")
    check("重生后估计器比中位数先收敛", est_err < med_err,
          f"{est_err:.3f} vs {med_err:.3f}")
    jump_rows = [r for r in est_tp
                 if r[0] > jump_at + 1e-9 and r[4]]
    check("重生重置后速度清零（不带着旧速度外推）",
          bool(jump_rows) and abs(jump_rows[0][3]) <= 1.0,
          str(jump_rows[0][3] if jump_rows else None))

    # lost：判 lost 后必须清速度，且不再按旧速度外推。
    lost_at = 2.0
    lost_rows, lost_bridge = _simulate_track(
        uniform, use_estimator=True, duration=2.8,
        lost_window=(lost_at, 99.0))
    snap = lost_bridge.estimator.snapshot()
    print(f"  lost：vx={snap['vx']:.3f}px/s vy={snap['vy']:.3f}px/s "
          f"valid={snap['valid']}")
    check("lost 后速度清零", close(snap["vx"], 0.0) and close(snap["vy"], 0.0),
          f"{snap['vx']},{snap['vy']}")
    check("lost 后不按旧速度外推（内部位置冻结）",
          close(snap["x"], 0.0) and close(snap["y"], 0.0),
          f"{snap['x']},{snap['y']}")
    tail = [r for r in lost_rows if r[0] >= lost_at + 0.3 and r[2] is not None]
    med_lost_rows, _ = _simulate_track(uniform, use_estimator=False,
                                       duration=2.8)
    med_tail = {round(r[0], 6): r[2] for r in med_lost_rows
                if r[0] >= lost_at + 0.3 and r[2] is not None}
    same_as_median = all(
        abs(r[2] - med_tail.get(round(r[0], 6), 1e9)) <= 1e-9 for r in tail)
    check("lost 后输出回退中位数（不继续外推）",
          bool(tail) and same_as_median,
          str([round(r[2], 2) for r in tail[:4]]))

    # grace：检出缺失但在 COAST_MAX 内用预测，超过回退中位数。
    gap_at = 2.0
    gap_rows, gap_bridge = _simulate_track(
        uniform, use_estimator=True, duration=2.9, gap_after=gap_at)
    in_grace = [r for r in gap_rows
                if gap_at + 0.2 <= r[0] <= gap_at + 0.35]
    after_coast = [r for r in gap_rows
                   if r[0] >= gap_at + float(cfg.POSE_FILTER_COAST_MAX_SEC)
                   + 0.1]
    grace_err = max((abs(r[2] - r[1]) for r in in_grace if r[2] is not None),
                    default=99.0)
    print(f"  grace：0.2~0.35s 无检出最大误差={grace_err:.2f}px；"
          f"超过外推上限 valid={after_coast[-1][5] if after_coast else None}")
    check("grace 内按估计器预测（误差≤2px）",
          bool(in_grace) and grace_err <= 2.0, f"{grace_err:.3f}px")
    check("超过 coast 上限后估计器失效并回退中位数",
          gap_bridge.estimator.snapshot()["valid"] is False,
          str(gap_bridge.estimator.snapshot()["valid"]))
    med_gap_rows, _ = _simulate_track(uniform, use_estimator=False,
                                      duration=2.9, gap_after=gap_at)
    med_gap = {round(r[0], 6): r[2] for r in med_gap_rows
               if r[0] >= gap_at + float(cfg.POSE_FILTER_COAST_MAX_SEC)
               + 0.1 and r[2] is not None}
    back_to_median = all(
        abs(r[2] - med_gap.get(round(r[0], 6), 1e9)) <= 1e-9
        for r in after_coast if r[2] is not None)
    check("超过 coast 上限后输出等于中位数", back_to_median,
          str([round(r[2], 2) for r in after_coast[:3]]))
    grace_v = max((abs(r[3]) for r in in_grace), default=0.0)
    check("grace 窗口内速度仍在（外推有依据）", grace_v >= 5.0,
          f"{grace_v:.2f}px/s")

    # NaN/发散：回退中位数 + WARNING + 重置。
    nan_bridge = PoseBridge(clock=lambda: 0.0)
    for k in range(6):
        nan_bridge.update(k * 0.1, median=(50.0, 40.0),
                          raw=(50.0 + k, 40.0), fresh=True)
    nan_bridge.estimator.correct = lambda obs: PoseState(
        t=obs.t, x=float("nan"), y=float("nan"), vx=0.0, vy=0.0,
        sx=1.0, sy=1.0, valid=True, coasting=False, age=0.0,
        source="minimap", obs_count=1, band_key=None, snapped=False)
    capture = _LogCapture()
    logger = logging.getLogger("auto-maple")
    old_level = logger.level
    logger.addHandler(capture)
    logger.setLevel(logging.WARNING)
    try:
        point, valid = nan_bridge.update(1.0, median=(12.0, 13.0),
                                         raw=(99.0, 40.0), fresh=True)
    finally:
        logger.removeHandler(capture)
        logger.setLevel(old_level)
    print(f"  NaN：输出={point} 有效={valid} WARNING数="
          f"{sum('姿态估计输出异常' in m for m in capture.messages)}")
    check("NaN 时回退中位数", point == (12.0, 13.0) and valid is True,
          f"{point},{valid}")
    check("NaN 时打 WARNING", any("姿态估计输出异常" in m
                                  for m in capture.messages),
          str(capture.messages[:2]))
    check("NaN 后估计器已重置",
          nan_bridge.estimator.snapshot()["obs_count"] == 0,
          str(nan_bridge.estimator.snapshot()["obs_count"]))

    # 关闭态：原样返回中位数，且完全不动估计器。
    off_bridge = PoseBridge(enabled=False, clock=lambda: 0.0)
    before = off_bridge.estimator.snapshot()["obs_count"]
    point, valid = off_bridge.update(1.0, median=(7.0, 8.0),
                                     raw=(9.0, 9.0), fresh=True)
    check("关闭态原样返回中位数",
          point == (7.0, 8.0) and valid is True, f"{point},{valid}")
    check("关闭态不调用估计器",
          off_bridge.estimator.snapshot()["obs_count"] == before,
          str(off_bridge.estimator.snapshot()["obs_count"]))


# ── 13. 接线与配置契约 ──────────────────────────────────────────────
def check_wiring_and_config():
    print("\n[13] 接线与配置契约")
    bridge_path = os.path.join(ROOT, "src", "pose_bridge.py")
    with open(bridge_path, "r", encoding="utf-8") as fh:
        source = fh.read()
    tree = ast.parse(source)
    imports = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imports.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0 and node.module:
                imports.add(node.module.split(".")[0])
    forbidden = {"numpy", "cv2", "main", "minimap_tracker", "combat_fsm",
                 "controller", "keyboard_backend", "topology_manager",
                 "map_topology", "detector", "input"}
    check("桥不 import 禁依赖", not (imports & forbidden),
          str(sorted(imports & forbidden)))
    check("桥只依赖 stdlib + config + pose_estimator",
          imports <= {"__future__", "logging", "math", "time",
                      "config", "pose_estimator"},
          str(sorted(imports)))

    main_path = os.path.join(ROOT, "src", "main.py")
    with open(main_path, "r", encoding="utf-8") as fh:
        main_source = fh.read()
    check("main 已导入 PoseBridge",
          "from .pose_bridge import PoseBridge" in main_source)
    check("main 已用估计器替换中位数点",
          "self._apply_pose_estimator(now)" in main_source)
    check("时间基准用抓帧单调时钟",
          "now = time.perf_counter()" in main_source
          and "clock=time.perf_counter" in main_source)

    defaults = {
        "POSE_FILTER_ENABLED": True,
        "POSE_FILTER_Q": 8.0,
        "POSE_FILTER_GATE_SIGMA": 3.0,
        "POSE_FILTER_COAST_MAX_SEC": 0.5,
        "POSE_FILTER_OBS_SIGMA": 1.5,
        "POSE_SNAP_ENABLED": False,
        "POSE_FILTER_STOP_EPS_PX": 1.0,
        "POSE_FILTER_STOP_MIN_V": 5.0,
        "POSE_FILTER_JUMP_PX": 40.0,
    }
    check("配置默认值齐全且符合设计",
          all(hasattr(cfg, k) and getattr(cfg, k) == v
              for k, v in defaults.items()),
          str({k: getattr(cfg, k, None) for k in defaults}))

    ok, val, _ = _check_value("POSE_FILTER_ENABLED", False,
                              cfg.POSE_FILTER_ENABLED)
    check("开关接受 bool", ok and val is False)
    ok, _, _ = _check_value("POSE_FILTER_ENABLED", "yes",
                            cfg.POSE_FILTER_ENABLED)
    check("开关拒绝非 bool", not ok)
    ok, _, _ = _check_value("POSE_FILTER_Q", -1.0,
                            cfg.POSE_FILTER_Q)
    check("Q 拒绝越界负数", not ok)
    ok, val, _ = _check_value("POSE_FILTER_Q", 1000.0,
                              cfg.POSE_FILTER_Q)
    check("Q 接受区间内数值", ok and close(val, 1000.0))
    ok, _, _ = _check_value("POSE_FILTER_JUMP_PX", 501.0,
                            cfg.POSE_FILTER_JUMP_PX)
    check("瞬移阈值拒绝越界", not ok)
    ok, _, _ = _check_value("POSE_FILTER_OBS_SIGMA", 0.0,
                            cfg.POSE_FILTER_OBS_SIGMA)
    check("观测 sigma 拒绝 0", not ok)


# ────────────────── 抓帧时间戳贯穿（P0-2）──────────────────

def check_capture_timestamps():
    """pose 用抓帧处的单调时钟；沿用帧不算新观测、不重置 age。"""
    print("\n[抓帧时间戳] pose 用采集时刻 / 沿用帧不算新观测")
    bridge = PoseBridge(clock=lambda: 0.0)
    point, valid = bridge.update(10.0, median=(100.0, 200.0),
                                 raw=(100.0, 200.0), fresh=True)
    snap = bridge.snapshot()
    check("pose 以传入的采集时刻为基准", close(snap["t"], 10.0), snap["t"])
    check("真实观测有效", bool(valid) and point is not None, (point, valid))
    obs_count = snap["obs_count"]

    bridge.update(10.2, median=(100.0, 200.0), raw=(100.0, 200.0),
                  fresh=False)
    snap2 = bridge.snapshot()
    check("沿用帧（fresh=False）不增加观测计数",
          snap2["obs_count"] == obs_count, snap2["obs_count"])
    check("沿用帧让 age 随时间增长而不是归零",
          snap2["age"] > 0.15, snap2["age"])

    bridge.update(10.4, median=(110.0, 200.0), raw=(110.0, 200.0),
                  fresh=True)
    snap3 = bridge.snapshot()
    check("观测时刻单调推进",
          snap3["t"] > snap2["t"] and snap3["obs_count"] == obs_count + 1,
          (snap2["t"], snap3["t"], snap3["obs_count"]))


def main():
    print("=" * 62)
    print("pose_estimator 离线自检（stdlib only）")
    print("=" * 62)
    check_contract()
    check_reset()
    check_convergence()
    check_gate()
    check_coast()
    check_tap()
    check_snap()
    check_disabled()
    check_band()
    check_vision()
    check_static()
    check_latency_vs_median()
    check_wiring_and_config()
    check_capture_timestamps()
    print("\n" + "=" * 62)
    # 与其余 verify_*.py 同格式：ci.yml 用 `通过 N，失败 M` 正则统计批次。
    print(f"通过 {PASS}，失败 {FAIL}")
    print("=" * 62)
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
