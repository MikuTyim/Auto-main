# -*- coding: utf-8 -*-
"""姿态估计接线自检（第一步：PoseEstimator 真正接进主循环）。

本仓库的 main.py 依赖 cv2/pywin32/winmm，Linux 沙箱无法 import，所以这里用
“从 main.py 抽出模块级纯函数再执行”的方式验证接线本体，不复制生产逻辑：
  · _TopologyPoseView：拓扑 platforms()/ladders() 只读视图（duck-typing）；
  · _pose_enabled / _build_pose_estimator：总开关与四个 POSE_* 开关映射；
  · _pose_observation：snapshot(valid/fresh/point/frame) → PoseObservation；
  · controller.tap_hook：方向短按在松键时上报，不改任何按键时序；
  · 关闭态：不构造估计器、不订阅输入、band() 与 LayerResolver 逐字段等价；
  · 打开态：观测真正进 correct()、tap 真正进 apply_input() 并影响速度先验。

跑法：python -m tools.verify_pose_wiring
"""

from __future__ import annotations

import ast
import os
import sys
import types

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src import config as cfg  # noqa: E402
from src import custom_config  # noqa: E402
from src.combat_fsm import CombatFSM  # noqa: E402
from src.controller import GameController  # noqa: E402
from src.map_topology import MapTopology, PlatformNode, TopoEdge  # noqa: E402
from src.minimap_tracker import LayerResolver  # noqa: E402
from src.pose_estimator import (  # noqa: E402
    PoseEstimator, PoseObservation,
)

PASS = 0
FAIL = 0
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MAIN_PATH = os.path.join(ROOT, "src", "main.py")
POSE_KEYS = ("POSE_ESTIMATOR_ENABLED", "POSE_SNAP_ENABLED",
             "POSE_IMPULSE_ENABLED", "POSE_VISION_ENABLED")
STEP_KEYS = ("NAV_STEP_EXECUTOR_ENABLED", "NAV_CORRIDOR_ENABLED")
NEW_SPEC_KEYS = POSE_KEYS + STEP_KEYS + ("NAV_CORRIDOR_MARGIN_PX",)


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  [OK]   {name}")
    else:
        FAIL += 1
        print(f"  [FAIL] {name}  {detail}")


class FakeClock:
    def __init__(self, t=0.0):
        self.t = float(t)

    def __call__(self):
        return self.t

    def set(self, t):
        self.t = float(t)


class FakeDriver:
    """只记按键顺序，不发任何真实事件。"""

    def __init__(self):
        self.name = "fake"
        self.log = []

    def key_down(self, key):
        self.log.append(("down", key))

    def key_up(self, key):
        self.log.append(("up", key))


class FakeController:
    """CombatFSM.band() 只需要 clock 与几个空实现。"""

    def __init__(self, clock):
        self.clock = clock
        self.held_dir = None
        self._down_jump = False

    def set_direction(self, direction):
        self.held_dir = direction

    def down_jump_active(self):
        return self._down_jump

    def update_down_jump(self, now):
        self._down_jump = False

    def start_down_jump(self, now=0.0):
        return False

    def try_jump(self, now=0.0):
        return False

    def release_all(self):
        return True

    def reset_transients(self, now=0.0):
        pass


class FakeTracker:
    """假小地图层：只按预设帧返回 snapshot / band，模拟 10Hz 检测节流。"""

    def __init__(self, frames):
        self.frames = list(frames)
        self.index = 0

    def update(self, _img, _now):
        frame = self.frames[min(self.index, len(self.frames) - 1)]
        self.index += 1
        return dict(frame)

    def band(self, feet_y):
        last = self.frames[min(self.index - 1, len(self.frames) - 1)]
        if last.get("valid") and last.get("point") is not None:
            return 1000 + int(last["point"][1] // 3), "minimap"
        return (None if feet_y is None else int(feet_y // 90)), "screen"


def load_main_helpers():
    """从 main.py 抽出 4 个模块级接线函数/类；找不到就返回 None 由用例报 FAIL。"""
    tree = ast.parse(open(MAIN_PATH, encoding="utf-8").read())
    wanted = {"_TopologyPoseView", "_pose_enabled",
              "_build_pose_estimator", "_pose_observation"}
    nodes = [n for n in tree.body
             if isinstance(n, (ast.ClassDef, ast.FunctionDef))
             and n.name in wanted]
    found = {n.name for n in nodes}
    if found != wanted:
        return None, sorted(wanted - found)
    module = ast.Module(body=nodes, type_ignores=[])
    ast.fix_missing_locations(module)
    ns = {"cfg": cfg, "PoseEstimator": PoseEstimator,
          "PoseObservation": PoseObservation, "__builtins__": __builtins__}
    exec(compile(module, MAIN_PATH, "exec"), ns)                 # noqa: S102
    return ns, []


def test_config_spec():
    print("\n【1】配置默认值与 _SPEC 新增 7 键")
    check("6 个新开关默认全关",
          all(getattr(cfg, key) is False for key in POSE_KEYS + STEP_KEYS),
          [(k, getattr(cfg, k)) for k in POSE_KEYS + STEP_KEYS])
    check("NAV_CORRIDOR_MARGIN_PX 默认 60 且落在 [0,400]",
          cfg.NAV_CORRIDOR_MARGIN_PX == 60, cfg.NAV_CORRIDOR_MARGIN_PX)
    spec = custom_config._SPEC
    check("_SPEC 已登记 7 个新键",
          all(key in spec for key in NEW_SPEC_KEYS),
          [k for k in NEW_SPEC_KEYS if k not in spec])
    check("6 个布尔键按 bool 校验",
          all(spec.get(k) == ("bool",) for k in POSE_KEYS + STEP_KEYS),
          [(k, spec.get(k)) for k in POSE_KEYS + STEP_KEYS])
    check("NAV_CORRIDOR_MARGIN_PX 是带上下限的整数",
          spec.get("NAV_CORRIDOR_MARGIN_PX") == ("int", 0, 400),
          spec.get("NAV_CORRIDOR_MARGIN_PX"))

    module = types.SimpleNamespace(**{k: getattr(cfg, k)
                                      for k in NEW_SPEC_KEYS})
    module.CUSTOM_CONFIG_STRICT = False
    report = custom_config.apply_custom_config(
        module=module, data={"POSE_ESTIMATOR_ENABLED": True,
                             "NAV_CORRIDOR_MARGIN_PX": 120})
    check("合法外置值被应用",
          module.POSE_ESTIMATOR_ENABLED is True
          and module.NAV_CORRIDOR_MARGIN_PX == 120
          and not report["errors"], report)
    bad = custom_config.apply_custom_config(
        module=module, data={"NAV_CORRIDOR_MARGIN_PX": 999})
    check("走廊放宽越界被拒且报键名",
          any("NAV_CORRIDOR_MARGIN_PX" in e for e in bad["errors"]),
          bad["errors"])
    bad_bool = custom_config.apply_custom_config(
        module=module, data={"POSE_SNAP_ENABLED": 1})
    check("布尔键收到 1 被拒（不允许 0/1 混写）",
          any("POSE_SNAP_ENABLED" in e for e in bad_bool["errors"]),
          bad_bool["errors"])


def test_topology_view(ns):
    print("\n【2】拓扑只读适配器 platforms()/ladders()")
    view_cls = ns.get("_TopologyPoseView")
    if view_cls is None:
        check("main.py 存在 _TopologyPoseView", False, "未找到")
        return
    topo = MapTopology(
        [PlatformNode(1, 1001, 120.0, 1180.0),
         PlatformNode(2, 1004, 60.0, 1240.0)],
        [TopoEdge(2, 1, "ladder", x=640.0),
         TopoEdge(1, 2, "ladder", x=640.0),      # 反向同梯子，应去重
         TopoEdge(1, 2, "rope"),                 # 缺 x（默认 0），应被跳过
         TopoEdge(2, 1, "drop", x_min=900.0, x_max=1020.0)])
    current = {"topo": topo}
    view = view_cls(lambda: current["topo"])
    check("platforms() 返回四元组",
          view.platforms() == [(1, 1001, 120.0, 1180.0),
                               (2, 1004, 60.0, 1240.0)],
          view.platforms())
    check("ladders() 由梯子边生成且正反向去重、缺 x 的边跳过",
          view.ladders() == [(1, 640.0, 4.5, 13.5)], view.ladders())

    current["topo"] = MapTopology([PlatformNode(9, 1007, 240.0, 1100.0)], [])
    check("换图后视图跟着新拓扑走（不缓存旧图）",
          view.platforms() == [(9, 1007, 240.0, 1100.0)], view.platforms())
    check("新图没有梯子边时 ladders() 为空", view.ladders() == [], view.ladders())

    current["topo"] = types.SimpleNamespace(platforms=[object()], edges=[object()])
    check("坏节点/坏边被跳过而不是抛异常",
          view.platforms() == [] and view.ladders() == [],
          (view.platforms(), view.ladders()))

    boom = view_cls(lambda: (_ for _ in ()).throw(RuntimeError("boom")))
    check("provider 抛异常时退化为空表",
          boom.platforms() == [] and boom.ladders() == [],
          (boom.platforms(), boom.ladders()))

    screen_topo = MapTopology([PlatformNode(1, 1, 0.0, 100.0),
                               PlatformNode(2, 4, 0.0, 100.0)],
                              [TopoEdge(1, 2, "ladder", x=50.0)])
    screen_view = view_cls(lambda: screen_topo)
    check("屏幕带号拓扑（y_band<offset）按像素原样透传",
          screen_view.ladders() == [(1, 50.0, 1.0, 4.0)],
          screen_view.ladders())


def test_pose_observation(ns):
    print("\n【3】snapshot → PoseObservation（valid/fresh/point/frame）")
    build = ns.get("_pose_observation")
    if build is None:
        check("main.py 存在 _pose_observation", False, "未找到")
        return
    fresh = {"valid": True, "fresh": True, "point": (12.0, 34.0),
             "frame": (1366, 768)}
    obs = build(fresh, 5.0)
    check("真实检出帧带位置且 source=minimap",
          (obs.t, obs.x, obs.y, obs.source) == (5.0, 12.0, 34.0, "minimap"),
          obs)
    check("真实检出帧 kind=detect", obs.kind == "detect", obs.kind)

    throttle = {"valid": True, "fresh": False, "point": (12.0, 34.0),
                "frame": (1366, 768)}
    obs = build(throttle, 5.1)
    check("节流/沿用帧只推进时间，不重复喂位置",
          obs.x is None and obs.y is None and obs.kind == "hold", obs)

    invalid = {"valid": False, "fresh": True, "point": (12.0, 34.0),
               "frame": (1366, 768)}
    obs = build(invalid, 5.2)
    check("valid=False 时不产生位置观测", obs.x is None and obs.y is None, obs)

    outside = {"valid": True, "fresh": True, "point": (2000.0, 34.0),
               "frame": (1366, 768)}
    obs = build(outside, 5.3)
    check("点落在 frame 外按无观测处理", obs.x is None, obs)

    no_frame = {"valid": True, "fresh": True, "point": (12.0, 34.0),
                "frame": None}
    obs = build(no_frame, 5.4)
    check("frame 缺失时仍接受真实检出", obs.x == 12.0, obs)
    obs = build(None, 5.5)
    check("空 snapshot 不崩且无位置", obs.x is None and obs.t == 5.5, obs)


def test_closed_equivalence(ns):
    print("\n【4】关闭态：不构造 / 不订阅 / band 等价 LayerResolver")
    enabled_fn = ns.get("_pose_enabled")
    if enabled_fn is None:
        check("main.py 存在 _pose_enabled", False, "未找到")
        return
    old = {key: getattr(cfg, key) for key in POSE_KEYS}
    old_mode = cfg.PLATFORM_LAYER_SOURCE
    try:
        for key in POSE_KEYS:
            setattr(cfg, key, False)
        check("默认关闭时 _pose_enabled() 为 False",
              enabled_fn() is False, enabled_fn())

        est = PoseEstimator(enabled=False)
        resolver = LayerResolver()
        for mode in ("auto", "screen", "minimap"):
            cfg.PLATFORM_LAYER_SOURCE = mode
            feet = (None, 0.0, 89.9, 90.0, 400.0)
            pairs = [(est.band(y), resolver.band(y)) for y in feet]
            check(f"关闭态 band() 与 LayerResolver 逐字段等价（{mode}）",
                  all(a == b for a, b in pairs), pairs)

        # 假 tracker 的“10Hz 帧序列”在关闭态必须逐字段透传，不做预测。
        tracker = FakeTracker([
            {"valid": True, "fresh": True, "point": (20.0, 40.0),
             "frame": (1366, 768)},
            {"valid": True, "fresh": False, "point": (20.0, 40.0),
             "frame": (1366, 768)},
        ])
        est2 = PoseEstimator(enabled=False)
        states = []
        for k in range(2):
            snap = tracker.update(None, k * 0.1)
            states.append(est2.correct(ns["_pose_observation"](snap, k * 0.1)))
        check("关闭态观测直通（x/y 原样、无速度、不 coasting）",
              [(s.x, s.y, s.vx, s.vy, s.coasting) for s in states]
              == [(20.0, 40.0, 0.0, 0.0, False),
                  (20.0, 40.0, 0.0, 0.0, False)],
              [(s.x, s.y, s.vx, s.vy, s.coasting) for s in states])
    finally:
        for key, value in old.items():
            setattr(cfg, key, value)
        cfg.PLATFORM_LAYER_SOURCE = old_mode


def test_open_consumption(ns):
    print("\n【5】打开态：观测与短按事件确实被消费")
    build_est = ns.get("_build_pose_estimator")
    if build_est is None:
        check("main.py 存在 _build_pose_estimator", False, "未找到")
        return
    old = {key: getattr(cfg, key) for key in POSE_KEYS}
    old_mode = cfg.PLATFORM_LAYER_SOURCE
    try:
        cfg.POSE_ESTIMATOR_ENABLED = True
        cfg.POSE_SNAP_ENABLED = True
        cfg.POSE_IMPULSE_ENABLED = True
        cfg.POSE_VISION_ENABLED = True
        est = build_est(lambda: None)
        check("四个开关按配置映射到估计器",
              est.enabled and est.snap and est.impulse_gain == 1.0
              and est.vision,
              (est.enabled, est.snap, est.impulse_gain, est.vision))
        check("适配器以 topology 注入",
              est.topology is not None
              and hasattr(est.topology, "platforms")
              and hasattr(est.topology, "ladders"),
              type(est.topology).__name__)

        cfg.POSE_SNAP_ENABLED = False
        cfg.POSE_IMPULSE_ENABLED = False
        cfg.POSE_VISION_ENABLED = False
        est2 = build_est(lambda: None)
        check("子开关关闭时 snap/impulse/vision 都是关",
              (est2.snap, est2.impulse_gain, est2.vision) == (False, 0.0, False),
              (est2.snap, est2.impulse_gain, est2.vision))

        # 观测被 correct() 消费 → 层 key 来自真实检出，并成为 fsm.band() 的结果
        cfg.PLATFORM_LAYER_SOURCE = "auto"
        clock = FakeClock(0.0)
        est3 = PoseEstimator(clock=clock, enabled=True)
        fsm = CombatFSM(FakeController(clock), clock=clock, pose=est3,
                        resolver=LayerResolver())
        snap = {"valid": True, "fresh": True, "point": (30.0, 12.0),
                "frame": (1366, 768)}
        state = est3.correct(ns["_pose_observation"](snap, 0.0))
        check("观测进入估计器（obs_count/valid/位置）",
              state.obs_count == 1 and state.valid
              and (state.x, state.y) == (30.0, 12.0),
              (state.obs_count, state.valid, state.x, state.y))
        check("打开后取层走 fsm.band() 且层 key 来自小地图检出",
              fsm.band(500.0) == (1004, "minimap"), fsm.band(500.0))

        # 短按事件被 apply_input 消费 → 无观测窗口内的 tap 变成速度先验
        drive = FakeDriver()
        ctrl = GameController(driver=drive)
        clk = FakeClock(0.2)
        ctrl.clock = clk
        imp = PoseEstimator(clock=lambda: 0.0, enabled=True,
                            impulse_gain=10.0)
        imp.correct(PoseObservation(t=0.0, x=10.0, y=10.0,
                                    source="minimap"))
        ctrl.tap_hook = lambda ev: imp.apply_input([ev])
        ctrl.ensure_facing_target((0, 0), (100, 0))
        deadline = ctrl._pending_up[cfg.KEY_RIGHT]
        clk.set(deadline)
        ctrl.tick()
        moved = imp.predict(0.3)
        check("方向短按在关闭观测窗口后变成速度先验",
              0.4 < moved.vx < 0.9, moved.vx)
        check("速度先验没有越权改按键（只多一次回调）",
              drive.log == [("down", cfg.KEY_RIGHT), ("up", cfg.KEY_RIGHT)],
              drive.log)
    finally:
        for key, value in old.items():
            setattr(cfg, key, value)
        cfg.PLATFORM_LAYER_SOURCE = old_mode


def test_tap_hook():
    print("\n【6】短按上报钩子：只上报 tap，不改变按键行为")
    drive = FakeDriver()
    ctrl = GameController(driver=drive)
    clk = FakeClock(1.0)
    ctrl.clock = clk
    ctrl.ensure_facing_target((0, 0), (100, 0))
    deadline = ctrl._pending_up[cfg.KEY_RIGHT]
    clk.set(deadline)
    ctrl.tick()
    check("未挂钩子时零事件（默认关闭态）", ctrl._pending_taps == {},
          ctrl._pending_taps)

    events = []
    ctrl2_driver = FakeDriver()
    ctrl2 = GameController(driver=ctrl2_driver)
    clk2 = FakeClock(2.0)
    ctrl2.clock = clk2
    ctrl2.tap_hook = events.append
    ctrl2.ensure_facing_target((0, 0), (100, 0))
    deadline2 = ctrl2._pending_up[cfg.KEY_RIGHT]
    clk2.set(deadline2)
    ctrl2.tick()
    check("方向短按上报 kind=tap/direction=right/t0<t1",
          len(events) == 1 and events[0]["kind"] == "tap"
          and events[0]["direction"] == "right"
          and events[0]["t0"] == 2.0 and events[0]["t1"] == deadline2,
          events)
    check("上报的保持时长落在 KEY_HOLD_SEC 内（≤0.12s）",
          0.0 < events[0]["t1"] - events[0]["t0"] <= 0.12, events)

    events.clear()
    ctrl2.set_direction("left")
    clk2.set(deadline2 + 1.0)
    ctrl2.tick()
    check("持续按住（非 tap）不上报", events == [], events)

    events.clear()
    ctrl2.try_attack(0, now=clk2())
    clk2.set(clk2() + 1.0)
    ctrl2.tick()
    check("攻击键（非方向）不上报", events == [], events)

    # 关闭态 vs 打开态：同一串动作的按键序列必须逐条相同
    def sequence(hook):
        drv = FakeDriver()
        obj = GameController(driver=drv)
        c = FakeClock(0.0)
        obj.clock = c
        obj.tap_hook = hook
        obj.ensure_facing_target((0, 0), (100, 0))
        bound = obj._pending_up[cfg.KEY_RIGHT]
        c.set(bound)
        obj.tick()
        obj.set_direction("left")
        c.set(bound + 1.0)
        obj.tick()
        obj.release_all()
        return drv.log

    closed = sequence(None)
    opened = sequence(lambda ev: None)
    check("钩子开关不改变任何按键的按下/松开顺序", closed == opened,
          (closed, opened))


def test_static_wiring():
    print("\n【7】main.py 接线静态检查（关闭分支必须保留 LayerResolver）")
    text = open(MAIN_PATH, encoding="utf-8").read()
    check("导入 PoseEstimator/PoseObservation",
          "from .pose_estimator import PoseEstimator, PoseObservation" in text,
          "未找到 import")
    check("只有总开关打开才构造估计器",
          "if _pose_enabled():" in text
          and "self.pose_est = _build_pose_estimator(" in text,
          "未找到构造分支")
    check("构造成功后注入 FSM 并订阅短按",
          "self.fsm.pose = self.pose_est" in text
          and "self.controller.tap_hook = self._on_pose_tap" in text,
          "未找到注入/订阅")
    check("每帧先 correct(观测) 再走 fsm.band(feet_y)",
          text.index("self.pose_est.correct(")
          < text.index("self.fsm.band(feet_y)"), "顺序不对")
    check("取层估计器只吃真实检出快照（不吃 PoseBridge 预测值）",
          "_pose_observation(minimap_raw, wall)" in text, "未找到原始快照来源")
    check("关闭分支仍调用 LayerResolver.band(feet_y)",
          "self.layer.band(feet_y)" in text, "未找到关闭分支")
    check("短按回调只做 apply_input，不碰按键",
          "self.pose_est.apply_input([dict(event)])" in text, "未找到消费点")
    ctrl_text = open(os.path.join(ROOT, "src", "controller.py"),
                     encoding="utf-8").read()
    check("上报在 key_up 之后、且 release_all 不感知 tap",
          ctrl_text.index("self._key_up(key)")
          < ctrl_text.index("self._emit_tap(key, now)")
          and "tap_hook" not in ctrl_text.split("def release_all", 1)[1]
          .split("def ", 1)[0], "释放链路被改动")


def main():
    print("=" * 60)
    print("姿态估计接线自检（第一步：开关/适配器/观测/短按/关闭等价）")
    ns, missing = load_main_helpers()
    if ns is None:
        check("main.py 可抽出接线函数", False, f"缺少 {missing}")
        ns = {}
    else:
        check("main.py 可抽出接线函数", True)
    test_config_spec()
    test_topology_view(ns)
    test_pose_observation(ns)
    test_closed_equivalence(ns)
    test_open_consumption(ns)
    test_tap_hook()
    test_static_wiring()
    print("-" * 60)
    print(f"通过 {PASS}，失败 {FAIL}（共 {PASS + FAIL} 项检查）")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
