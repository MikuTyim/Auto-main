# -*- coding: utf-8 -*-
"""YOLO 玩家/怪物分离与战斗巡逻闭环自检（2026-12-09 / 2026-12-16）。

不需要启动游戏、不发送真实按键：
  · 用 fake boxes 验证 detector 把 Player 从 monster 列表中剔除；
  · 验证多个 Player 时按锚点/跟踪选“我”；
  · 验证同层优先、目标迟滞、异层高差过滤；
  · 验证控制器非阻塞移动/攻击/松开按键；
  · 新增：群攻阈值边界、Buff 冷却、拾取间隔、抖动上下界、
    无怪 1.5s 巡逻、Ladder 暴露、同目标超时拉黑与过期、安全下跳时序。

跑法：python -m tools.verify_yolo_logic
"""

from __future__ import annotations

import os
import random
import sys
import types

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src import config as cfg  # noqa: E402
from src.combat_fsm import BuffScheduler, CombatFSM  # noqa: E402
from src.controller import (  # noqa: E402
    GameController, hold_seconds, jitter_seconds,
)
from src.detector import (  # noqa: E402
    Detection, FrameDetections, YoloDetector, resolve_class_ids,
)
from src.utils import is_on_same_platform, select_nearest_monster  # noqa: E402

PASS = 0
FAIL = 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  [OK]   {name}")
    else:
        FAIL += 1
        print(f"  [FAIL] {name}  {detail}")


def det(name, cx, cy, w=40, h=60, conf=0.9, cls=2):
    return Detection(cx - w / 2, cy - h / 2, cx + w / 2, cy + h / 2,
                     conf, cls, name)


class Box:
    def __init__(self, cls, conf, xy):
        self.cls = [cls]
        self.conf = [conf]
        self.xyxy = [np.asarray(xy, dtype=float)]


class FakeClock:
    """可手动推进的假时钟，用来卡 1.5s / 8s / 12s 这类边界。"""

    def __init__(self, t=0.0):
        self.t = float(t)

    def __call__(self):
        return self.t

    def set(self, t):
        self.t = float(t)


def make_controller(clock, stub_press=False):
    """造一个不发真实按键的控制器；事件统一记到返回的 list 里。"""
    c = GameController()
    c.clock = clock
    events = []
    c._key_down = lambda k: events.append(("down", k))
    c._key_up = lambda k: events.append(("up", k))
    if stub_press:
        c._press = lambda k: events.append(("press", k))
    return c, events


def presses(events, key):
    return sum(1 for kind, k in events if kind == "press" and k == key)


# ───────────────────────── 原有回归（15 项断言）─────────────────────────

def test_parse_excludes_player():
    print("\n【1】Player 不进入 monster 列表")
    d = YoloDetector.__new__(YoloDetector)
    d._name_by_id = {1: "Ladder", 2: "Mushroom", 4: "Player", 5: "Slime"}
    d.player_ids = {4}
    d.monster_ids = {2, 5}
    d.ladder_ids = {1}

    boxes = [Box(4, 0.9, [1, 2, 41, 62]),
             Box(2, 0.8, [100, 2, 140, 62]),
             Box(5, 0.7, [200, 2, 240, 62])]
    results = [types.SimpleNamespace(boxes=boxes)]
    frame = d._parse(results, 640, 480)
    check("players=1", len(frame.players) == 1, f"{frame.players}")
    check("monsters=2 且只有怪",
          len(frame.monsters) == 2 and all(m.name != "Player"
                                           for m in frame.monsters),
          f"{frame.monsters}")


def test_select_player():
    print("\n【2】多个 Player 选自己的角色")
    d = YoloDetector.__new__(YoloDetector)
    frame = FrameDetections(width=1000, height=600)
    own = det("Player", 500, 420, 60, 90, 0.8, 4)
    other = det("Player", 900, 120, 60, 90, 0.95, 4)
    frame.players = [other, own]
    p = d.select_player(frame)
    check("选中锚点附近的自己", p is own, f"{p}")
    # 跟踪：上一帧在 (500,420)，另一个 Player 更近锚点也不能抢
    d2 = YoloDetector.__new__(YoloDetector)
    frame2 = FrameDetections(width=1000, height=600)
    frame2.players = [det("Player", 510, 425, 60, 90, 0.6, 4),
                      det("Player", 500, 420, 60, 90, 0.9, 4)]
    p2 = d2.select_player(frame2, last_player=own)
    check("按上一帧位置连续跟踪", p2 is not None
          and abs(p2.center[0] - 500) < 1, f"{p2}")


def test_nearest_target():
    print("\n【3】最近目标/同层/迟滞")
    player = det("Player", 500, 400, 50, 80, 0.9, 4)
    near = det("Mushroom", 620, 400, 40, 60, 0.9, 2)
    far = det("Pig", 900, 400, 40, 60, 0.9, 3)
    above = det("Slime", 510, 250, 40, 60, 0.9, 5)
    t, dist = select_nearest_monster([far, near, above], player)
    check("选最近同层怪", t is near and dist is not None, f"{t}")
    check("异层不抢同层", t is not above, f"{t}")

    # 当前目标是 near；far 更远，不应切换
    t2, _ = select_nearest_monster([far, near], player, current_target=near)
    check("当前目标不被远处目标抢走", t2 is near, f"{t2}")

    # 异层高差过大 → 过滤
    player2 = det("Player", 500, 400, 50, 80, 0.9, 4)
    very_high = det("Snail", 500, 100, 40, 60, 0.9, 6)
    t3, _ = select_nearest_monster([very_high], player2)
    check("高差 > TARGET_MAX_VERTICAL 不选", t3 is None, f"{t3}")

    check("同层判断用脚底", is_on_same_platform(
        det("Player", 100, 100, 50, 80), det("Mushroom", 300, 100, 40, 60)))

    # 下方异层默认不选（防止跳下平台）
    below = det("Snail", 500, 520, 40, 60, 0.9, 6)
    t4, _ = select_nearest_monster([below], player)
    check("下方异层默认不选", t4 is None, f"{t4}")


def test_controller():
    print("\n【4】控制器非阻塞/攻击/释放")
    c = GameController()
    events = []
    c._key_down = lambda k: events.append(("down", k))
    c._key_up = lambda k: events.append(("up", k))
    c._press = lambda k: events.append(("press", k))
    player = det("Player", 500, 400, 50, 80, 0.9, 4)
    target = det("Mushroom", 800, 400, 40, 60, 0.9, 2)
    c.update_combat(player, target, 300)
    check("远处目标：按住右方向", c.held_dir == "right", f"{c.held_dir}")
    check("没有阻塞 sleep 后松键", ("up", "right") not in events, f"{events[-4:]}")
    target2 = det("Mushroom", 550, 400, 40, 60, 0.9, 2)
    c.update_combat(player, target2, 50)
    check("进入停止半径：松方向", c.held_dir is None, f"{c.held_dir}")
    check("攻击键已发送", any(e == ("press", "e") for e in events), f"{events}")
    c.release_all()
    check("release_all 后无方向", c.held_dir is None, f"{c.held_dir}")


# ───────────────────────── 本阶段新增 ─────────────────────────

def test_group_attack():
    print("\n【5】群攻阈值边界（周边半径统计）")
    clock = FakeClock(0.0)
    c, events = make_controller(clock, stub_press=True)
    threshold = int(cfg.GROUP_ATTACK_MONSTER_COUNT)

    ok = c.try_attack(threshold - 1)
    got = [k for kind, k in events if kind == "press"][-1]
    check("周边怪数 = N-1 用单攻", ok and got == cfg.KEY_ATTACK, f"{got}")

    clock.set(10.0)
    ok = c.try_attack(threshold)
    got = [k for kind, k in events if kind == "press"][-1]
    check("周边怪数 = N 用群攻", ok and got == cfg.KEY_ATTACK_GROUP, f"{got}")

    # update_combat 也要把群攻阈值透传下去
    clock.set(20.0)
    c2, events2 = make_controller(clock, stub_press=True)
    player = det("Player", 500, 400, 50, 80, 0.9, 4)
    target = det("Mushroom", 600, 400, 40, 60, 0.9, 2)
    c2.update_combat(player, target, 100, monster_count=threshold)
    check("update_combat 够数发群攻键",
          presses(events2, cfg.KEY_ATTACK_GROUP) == 1, f"{events2}")

    # “周边”只数半径内的怪，不是全屏怪数
    clock.set(100.0)
    c3, _ = make_controller(clock, stub_press=True)
    fsm = CombatFSM(c3, clock=clock, rng=random.Random(0))
    near = det("Mushroom", 500 + int(cfg.GROUP_ATTACK_RADIUS) - 5, 400)
    far = det("Mushroom", 1330, 400)
    fsm.update(player, [near, far], [], now=100.0, frame_width=1366)
    check("周边怪数按半径统计（全屏 2 只只算 1 只）",
          fsm.nearby_count == 1, f"{fsm.nearby_count}")


def test_buff_cooldown():
    print("\n【6】Buff 冷却（同一 Buff 不重复按）")
    specs = [{"key": "5", "cooldown": 10.0},
             {"key": "6", "cooldown": 20.0},
             {"key": "5", "cooldown": 1.0}]
    scheduler = BuffScheduler(specs)
    check("重复 Buff 键只保留一条", len(scheduler.specs) == 2,
          f"{scheduler.specs}")
    check("初始时全部到点", set(scheduler.due(0.0)) == {"5", "6"},
          f"{scheduler.due(0.0)}")
    scheduler.mark("5", 0.0)
    scheduler.mark("6", 0.0)
    check("冷却内不重复补", scheduler.due(9.9) == [], f"{scheduler.due(9.9)}")
    check("到点只补该补的那一个", scheduler.due(10.0) == ["5"],
          f"{scheduler.due(10.0)}")
    check("另一个 Buff 未到点不按", "6" not in scheduler.due(19.9),
          f"{scheduler.due(19.9)}")

    old = cfg.BUFF_SKILLS
    cfg.BUFF_SKILLS = [{"key": "5", "cooldown": 30.0}]
    try:
        clock = FakeClock(0.0)
        c, events = make_controller(clock, stub_press=True)
        fsm = CombatFSM(c, clock=clock, rng=random.Random(0))
        player = det("Player", 500, 400, 50, 80, 0.9, 4)
        for t in (0.0, 0.5, 1.0, 2.0):
            clock.set(t)
            fsm.update(player, [], [], now=t, frame_width=1366)
        check("状态机到点补 Buff 且不重复按",
              presses(events, "5") == 1, f"{events}")
        clock.set(30.0)
        fsm.update(player, [], [], now=30.0, frame_width=1366)
        check("冷却结束后会再补一次", presses(events, "5") == 2, f"{events}")
    finally:
        cfg.BUFF_SKILLS = old


def test_pickup():
    print("\n【7】拾取节奏（间隔 / 不打断攻击）")
    clock = FakeClock(0.0)
    c, events = make_controller(clock, stub_press=True)
    fsm = CombatFSM(c, clock=clock, rng=random.Random(0))
    player = det("Player", 500, 400, 50, 80, 0.9, 4)

    fsm.update(player, [], [], now=0.0, frame_width=1366)
    check("无目标时可以拾取", presses(events, cfg.KEY_PICKUP) == 1, f"{events}")
    clock.set(0.1)
    fsm.update(player, [], [], now=0.1, frame_width=1366)
    check("拾取间隔内不重复按", presses(events, cfg.KEY_PICKUP) == 1,
          f"{events}")
    clock.set(float(cfg.PICKUP_INTERVAL) + 0.01)
    fsm.update(player, [], [], now=float(cfg.PICKUP_INTERVAL) + 0.01,
               frame_width=1366)
    check("间隔到点再次拾取", presses(events, cfg.KEY_PICKUP) == 2, f"{events}")

    # 攻击冷却还在进行中的帧（间隔已到）→ 属于“攻击间隙”，可以拾取
    clock = FakeClock(0.0)
    c2, events2 = make_controller(clock, stub_press=True)
    fsm2 = CombatFSM(c2, clock=clock, rng=random.Random(0))
    mob = det("Mushroom", 600, 400, 40, 60, 0.9, 2)
    atk_t = float(cfg.PICKUP_INTERVAL) + 0.01
    clock.set(atk_t)
    fsm2.update(player, [mob], [], now=atk_t, frame_width=1366)
    check("攻击帧不插拾取",
          presses(events2, cfg.KEY_ATTACK) == 1
          and presses(events2, cfg.KEY_PICKUP) == 0, f"{events2}")
    gap_t = atk_t + 0.01
    clock.set(gap_t)
    fsm2.update(player, [mob], [], now=gap_t, frame_width=1366)
    check("攻击间隙允许拾取", presses(events2, cfg.KEY_PICKUP) == 1,
          f"{events2}")


def test_humanize_bounds():
    print("\n【8】拟人化抖动上下界（不是固定周期）")
    lo, hi = cfg.KEY_HOLD_SEC
    holds = [hold_seconds() for _ in range(200)]
    check("按键保持时间在下界之上", all(h >= float(lo) for h in holds),
          f"{min(holds)}")
    check("按键保持时间在上界之内", all(h <= float(hi) for h in holds),
          f"{max(holds)}")
    check("保持时间不是固定值", len({round(h, 6) for h in holds}) > 1)

    base = float(cfg.ATTACK_DELAY)
    spread = float(cfg.ATTACK_COOLDOWN_JITTER)
    delays = [jitter_seconds(base, spread) for _ in range(200)]
    check("攻击冷却不短于基础值", all(d >= base for d in delays), f"{min(delays)}")
    check("攻击冷却不超过基础值+抖动上限",
          all(d <= base + spread for d in delays), f"{max(delays)}")
    check("攻击冷却不是固定周期", len({round(d, 6) for d in delays}) > 1)

    old = cfg.JITTER_DISTRIBUTION
    cfg.JITTER_DISTRIBUTION = "normal"
    try:
        normal = [jitter_seconds(base, spread) for _ in range(200)]
        check("正态抖动同样截断在上下界",
              all(base <= d <= base + spread for d in normal),
              f"{min(normal)}~{max(normal)}")
    finally:
        cfg.JITTER_DISTRIBUTION = old

    # 实际按键为非阻塞：按下后不松，靠 tick() 到点释放
    clock = FakeClock(5.0)
    c = GameController()
    c.clock = clock
    events = []
    c._key_down = lambda k: events.append(("down", k))
    c._key_up = lambda k: events.append(("up", k))
    c._press("e")
    check("按下后不阻塞等待", ("up", "e") not in events and "e" in c._pending_up,
          f"{events}")
    deadline = c._pending_up["e"]
    check("保持时间在下界之上", deadline - 5.0 >= float(lo) - 1e-9,
          f"{deadline - 5.0}")
    check("保持时间在上界之内", deadline - 5.0 <= float(hi) + 1e-9,
          f"{deadline - 5.0}")
    clock.set(deadline - 1e-6)
    c.tick()
    check("未到点不松键", ("up", "e") not in events, f"{events}")
    clock.set(deadline)
    c.tick()
    check("到点由 tick 松键", events[-1] == ("up", "e"), f"{events}")

    # 攻击/跳跃冷却也带抖动
    clock = FakeClock(0.0)
    c2, _ = make_controller(clock, stub_press=True)
    c2.try_attack(0)
    gap = c2._attack_ready_at
    check("攻击冷却 = ATTACK_DELAY + 抖动",
          base <= gap <= base + spread, f"{gap}")
    check("冷却内不会重复攻击", c2.try_attack(0) is False)
    c2.try_jump(0.0)
    jump_gap = c2._jump_ready_at
    check("跳跃冷却 = JUMP_COOLDOWN + 抖动",
          float(cfg.JUMP_COOLDOWN) <= jump_gap
          <= float(cfg.JUMP_COOLDOWN) + float(cfg.JUMP_COOLDOWN_JITTER),
          f"{jump_gap}")


def test_patrol():
    print("\n【9】无怪 1.5s 触发巡逻 / 梯子尝试换层")
    clock = FakeClock(0.0)
    c, events = make_controller(clock, stub_press=True)
    fsm = CombatFSM(c, clock=clock, rng=random.Random(7))
    player = det("Player", 500, 400, 50, 80, 0.9, 4)

    fsm.update(player, [], [], now=0.0, frame_width=1366)
    check("无怪 0s 原地待机", c.held_dir is None, f"{c.held_dir}")
    clock.set(float(cfg.IDLE_PATROL_SEC) - 0.01)
    fsm.update(player, [], [], now=float(cfg.IDLE_PATROL_SEC) - 0.01,
               frame_width=1366)
    check("无怪 1.49s 仍未巡逻", c.held_dir is None, f"{c.held_dir}")
    clock.set(float(cfg.IDLE_PATROL_SEC) + 0.01)
    fsm.update(player, [], [], now=float(cfg.IDLE_PATROL_SEC) + 0.01,
               frame_width=1366)
    check("超过 1.5s 开始左右巡逻", c.held_dir in ("left", "right"),
          f"{c.held_dir}")
    check("巡逻确实按下方向键",
          any(kind == "down" and k in ("left", "right")
              for kind, k in events), f"{events}")

    # 梯子：概率拉满，玩家与梯子同 x → 按抓梯键，且冷却内不连按
    old_prob = cfg.LADDER_TRY_PROB
    cfg.LADDER_TRY_PROB = 1.0
    try:
        clock = FakeClock(0.0)
        c2, events2 = make_controller(clock, stub_press=True)
        fsm2 = CombatFSM(c2, clock=clock, rng=random.Random(0))
        ladder = det("Ladder", 505, 300, 30, 120, 0.8, 1)
        fsm2.update(player, [], [ladder], now=0.0, frame_width=1366)
        clock.set(float(cfg.IDLE_PATROL_SEC) + 0.01)
        fsm2.update(player, [], [ladder],
                   now=float(cfg.IDLE_PATROL_SEC) + 0.01, frame_width=1366)
        check("巡逻时按抓梯键", presses(events2, cfg.KEY_LADDER_GRAB) == 1,
              f"{events2}")
        clock.set(float(cfg.IDLE_PATROL_SEC) + 1.0)
        fsm2.update(player, [], [ladder],
                   now=float(cfg.IDLE_PATROL_SEC) + 1.0, frame_width=1366)
        check("抓梯冷却内不连按",
              presses(events2, cfg.KEY_LADDER_GRAB) == 1, f"{events2}")
    finally:
        cfg.LADDER_TRY_PROB = old_prob

    # 梯子在远处：先朝梯子走，不直接按抓梯
    clock = FakeClock(0.0)
    c3, events3 = make_controller(clock, stub_press=False)
    fsm3 = CombatFSM(c3, clock=clock, rng=random.Random(0))
    far_ladder = det("Ladder", 900, 300, 30, 120, 0.8, 1)
    old_prob = cfg.LADDER_TRY_PROB
    cfg.LADDER_TRY_PROB = 1.0
    try:
        fsm3.update(player, [], [far_ladder], now=0.0, frame_width=1366)
        clock.set(float(cfg.IDLE_PATROL_SEC) + 0.01)
        fsm3.update(player, [], [far_ladder],
                   now=float(cfg.IDLE_PATROL_SEC) + 0.01, frame_width=1366)
    finally:
        cfg.LADDER_TRY_PROB = old_prob
    check("远处梯子先走向它", c3.held_dir == "right", f"{c3.held_dir}")
    check("没到梯子不抓梯",
          not any(kind == "down" and k == cfg.KEY_LADDER_GRAB
                  for kind, k in events3), f"{events3}")

    # 贴左边缘巡逻要折返向右，避免一直撞墙
    clock = FakeClock(0.0)
    c4, _ = make_controller(clock, stub_press=True)
    fsm4 = CombatFSM(c4, clock=clock, rng=random.Random(1))
    edge_player = det("Player", 30, 400, 50, 80, 0.9, 4)
    fsm4.update(edge_player, [], [], now=0.0, frame_width=1000)
    fsm4.update(edge_player, [], [], now=float(cfg.IDLE_PATROL_SEC) + 0.01,
                frame_width=1000)
    check("贴左边缘折返向右", c4.held_dir == "right", f"{c4.held_dir}")


def test_ladder_exposure():
    print("\n【10】Ladder 单独暴露，不污染 players/monsters")
    d = YoloDetector.__new__(YoloDetector)
    d._name_by_id = {1: "Ladder", 2: "Mushroom", 4: "Player"}
    d.player_ids = {4}
    d.monster_ids = {2}
    d.ladder_ids = {1}
    boxes = [Box(1, 0.8, [300, 100, 330, 260]),
             Box(4, 0.9, [1, 2, 41, 62]),
             Box(2, 0.8, [100, 2, 140, 62])]
    frame = d._parse([types.SimpleNamespace(boxes=boxes)], 640, 480)
    check("ladders=1", len(frame.ladders) == 1, f"{frame.ladders}")
    check("梯子不进 monsters",
          len(frame.monsters) == 1
          and all(m.name != "Ladder" for m in frame.monsters),
          f"{frame.monsters}")
    check("梯子不影响 players 分离", len(frame.players) == 1, f"{frame.players}")
    check("按模型 names 解析 Ladder ID",
          resolve_class_ids({0: "Ground", 1: "Ladder", 2: "Mushroom",
                             4: "Player"}, ("Ladder",), (1,)) == {1})
    check("names 缺失时用 CLASS_LADDER 兜底",
          resolve_class_ids({}, ("Ladder",), (int(cfg.CLASS_LADDER),))
          == {int(cfg.CLASS_LADDER)})


def test_blacklist():
    print("\n【11】同目标超时拉黑 + 过期恢复")
    clock = FakeClock(0.0)
    c, events = make_controller(clock, stub_press=True)
    fsm = CombatFSM(c, clock=clock, rng=random.Random(0))
    player = det("Player", 500, 400, 50, 80, 0.9, 4)
    mob = det("Mushroom", 600, 400, 40, 60, 0.9, 2)

    t = 0.0
    limit = float(cfg.TARGET_LOCK_TIMEOUT)
    while t < limit - 0.2:
        clock.set(t)
        fsm.update(player, [mob], [], now=t, frame_width=1366)
        t += 0.1
    check("锁定未超时不拉黑", len(fsm.blacklist) == 0, f"{len(fsm.blacklist)}")
    check("超时前一直是同一目标", fsm.target is not None)

    clock.set(limit + 0.1)
    fsm.update(player, [mob], [], now=limit + 0.1, frame_width=1366)
    check("超过锁定上限拉黑目标", len(fsm.blacklist) == 1,
          f"{len(fsm.blacklist)}")
    check("拉黑当帧执行跳跃脱困",
          presses(events, cfg.KEY_JUMP) >= 1, f"{events}")

    clock.set(limit + 0.2)
    fsm.update(player, [mob], [], now=limit + 0.2, frame_width=1366)
    check("黑名单内的怪不再被锁定", fsm.target is None, f"{fsm.target}")

    future = limit + float(cfg.TARGET_BLACKLIST_SEC) + 1.0
    clock.set(future)
    fsm.update(player, [mob], [], now=future, frame_width=1366)
    check("黑名单过期后自动恢复",
          len(fsm.blacklist) == 0 and fsm.target is not None,
          f"{len(fsm.blacklist)} / {fsm.target}")


def test_down_jump():
    print("\n【12】安全下跳时序 / 退避")
    clock = FakeClock(0.0)
    c = GameController()
    c.clock = clock
    events = []
    c._key_down = lambda k: events.append(("down", k))
    c._key_up = lambda k: events.append(("up", k))

    ok = c.start_down_jump(0.0)
    check("下跳开始先按下 down",
          ok and events[0] == ("down", cfg.KEY_DOWN), f"{events}")
    hold = float(cfg.DOWN_JUMP_HOLD_SEC)
    total = max(hold + 0.05, float(cfg.DOWN_JUMP_TOTAL_SEC))

    clock.set(hold / 2.0)
    status = c.update_down_jump()
    check("先按住下、还没跳",
          status == "holding"
          and not any(k == cfg.KEY_JUMP for _, k in events), f"{status} {events}")

    clock.set(hold)
    status = c.update_down_jump()
    check("按住够久才点跳",
          status == "jumping" and ("down", cfg.KEY_JUMP) in events,
          f"{status} {events}")

    clock.set(total - 0.01)
    status = c.update_down_jump()
    check("总时长没到不松下键",
          ("up", cfg.KEY_DOWN) not in events, f"{status} {events}")

    clock.set(total + 0.001)
    status = c.update_down_jump()
    check("到总时长松手下键", status == "done"
          and events[-1] == ("up", cfg.KEY_DOWN), f"{status} {events}")
    check("冷却内不能连发第二次下跳", c.start_down_jump() is False)

    # 超时路径：不完成时序就松键 + 退避
    clock.set(total + float(cfg.DOWN_JUMP_COOLDOWN) + 5.0)
    ok = c.start_down_jump()
    check("冷却结束可以再次下跳", ok and c.down_jump_active(), f"{ok}")
    timeout_at = clock.t + float(cfg.DOWN_JUMP_TIMEOUT) + 0.01
    clock.set(timeout_at)
    status = c.update_down_jump()
    check("超时会松开下键", status == "timeout"
          and events[-1] == ("up", cfg.KEY_DOWN), f"{status} {events}")
    check("超时后退避期内不可重发", c.start_down_jump() is False)

    # 状态机：ALLOW_BELOW_LAYER_TARGET=True 时对下方目标走安全下跳
    old = cfg.ALLOW_BELOW_LAYER_TARGET
    cfg.ALLOW_BELOW_LAYER_TARGET = True
    try:
        clock2 = FakeClock(0.0)
        c2, events2 = make_controller(clock2, stub_press=False)
        fsm = CombatFSM(c2, clock=clock2, rng=random.Random(0))
        player = det("Player", 500, 400, 50, 80, 0.9, 4)
        below = det("Snail", 500, 520, 40, 60, 0.9, 6)
        fsm.update(player, [below], [], now=0.0, frame_width=1366)
        check("允许下方目标时选中并开始下跳",
              fsm.target is below and fsm.state == "downjump"
              and any(k == cfg.KEY_DOWN for _, k in events2),
              f"{fsm.state} {events2}")
        clock2.set(hold)
        fsm.update(player, [below], [], now=hold, frame_width=1366)
        check("状态机按时间补跳",
              any(k == cfg.KEY_JUMP for _, k in events2), f"{events2}")
    finally:
        cfg.ALLOW_BELOW_LAYER_TARGET = old


def main():
    test_parse_excludes_player()
    test_select_player()
    test_nearest_target()
    test_controller()
    test_group_attack()
    test_buff_cooldown()
    test_pickup()
    test_humanize_bounds()
    test_patrol()
    test_ladder_exposure()
    test_blacklist()
    test_down_jump()
    print("-" * 60)
    print(f"通过 {PASS}，失败 {FAIL}")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
