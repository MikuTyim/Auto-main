# -*- coding: utf-8 -*-
"""YOLO 玩家/怪物分离与最近目标逻辑自检（2026-12-09）。

不需要启动游戏、不发送真实按键：
  · 用 fake boxes 验证 detector 把 Player 从 monster 列表中剔除；
  · 验证多个 Player 时按锚点/跟踪选“我”；
  · 验证同层优先、目标迟滞、异层高差过滤；
  · 验证控制器非阻塞移动/攻击/松开按键。

跑法：python -m tools.verify_yolo_logic
"""

from __future__ import annotations

import os
import sys
import types

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.controller import GameController  # noqa: E402
from src.detector import Detection, FrameDetections, YoloDetector  # noqa: E402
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


def test_parse_excludes_player():
    print("\n【1】Player 不进入 monster 列表")
    d = YoloDetector.__new__(YoloDetector)
    d._name_by_id = {2: "Mushroom", 4: "Player", 5: "Slime"}
    d.player_ids = {4}
    d.monster_ids = {2, 5}

    class Box:
        def __init__(self, cls, conf, xy):
            self.cls = [cls]
            self.conf = [conf]
            self.xyxy = [np.asarray(xy, dtype=float)]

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


def main():
    test_parse_excludes_player()
    test_select_player()
    test_nearest_target()
    test_controller()
    print("-" * 60)
    print(f"通过 {PASS}，失败 {FAIL}")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
