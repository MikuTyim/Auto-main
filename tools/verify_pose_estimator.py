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
  · 源码无 numpy/cv2/拓扑/输入/FSM 依赖。

跑法：python -m tools.verify_pose_estimator
"""

from __future__ import annotations

import ast
import dataclasses
import inspect
import math
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

NUMPY_BEFORE = "numpy" in sys.modules

from src import config as cfg  # noqa: E402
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
    print("\n" + "=" * 62)
    # 与其余 verify_*.py 同格式：ci.yml 用 `通过 N，失败 M` 正则统计批次。
    print(f"通过 {PASS}，失败 {FAIL}")
    print("=" * 62)
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
