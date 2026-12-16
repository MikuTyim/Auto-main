# -*- coding: utf-8 -*-
"""采集小地图指纹（第八阶段：过图自动识图的数据侧入口）。

自动识图靠“小地图指纹”认地图，指纹库是拓扑目录下与地图同名的
``<地图名>.fp.json``。没有指纹，自动识图就等于空转（只会安全跳过），
所以必须先跑一次本工具采集。

用法（两种取帧方式，任选其一）：
  # 1) 实时：先让游戏窗口停在目标地图，再执行
  python -m tools.collect_map_fingerprint --name forest
  # 2) 离线：对一张已经存好的截图取指纹（推荐，便于复核）
  python -m tools.collect_map_fingerprint --name forest --image shot.png

常用参数：
  --topology-dir  拓扑目录（默认 config.MAP_TOPOLOGY_DIR）
  --fp-dir        指纹目录（默认 config.MAP_FP_DIR，空=与拓扑同目录）
  --roi x,y,w,h   小地图 ROI（相对比例；默认 config.MINIMAP_ROI）
  --size w,h      指纹尺寸（默认 config.MAP_FP_SIZE）
  --list          只列出“拓扑 / 指纹”覆盖情况，不采集
  --dry-run       只算指纹并打印，不写文件
  --allow-missing-topology  允许给没有拓扑 JSON 的地图采指纹（默认拒绝）

同一张图建议采 2~3 次（站不同位置、镜头左右各一次）对比分数：
  python -m tools.collect_map_fingerprint --name forest --image a.png --dry-run
采集完可以用 tools/verify_yolo_logic 的用例思路自检，或直接 --diagnose 看
``[诊断] map switch`` 一行的 candidates 分数是否稳定在 MAP_FP_MIN_SCORE 以上。
"""

from __future__ import annotations

import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src import config as cfg  # noqa: E402
from src.topology_manager import (  # noqa: E402
    TopologyManager, fingerprint_similarity, minimap_fingerprint,
    save_fingerprint,
)


def parse_pair(text, name):
    """解析 "0,0,0.22,0.26" / "16,12" 这类逗号分隔的数字；空值返回 None。"""
    text = str(text or "").strip()
    if not text:
        return None
    parts = [p.strip() for p in text.replace("x", ",").split(",") if p.strip()]
    try:
        values = tuple(float(p) for p in parts)
    except Exception:                                            # noqa: BLE001
        raise SystemExit(f"❌ {name} 需要逗号分隔的数字，例如 0,0,0.22,0.26")
    return values


def frames_from_image(path):
    """离线截图：cv2 读图；缺 cv2 时直接说明原因（不引新依赖）。"""
    try:
        import cv2
    except Exception:                                            # noqa: BLE001
        raise SystemExit("❌ 缺少 cv2，无法读取 --image；"
                         "请在装有 requirements 的环境执行")
    img = cv2.imread(path)
    if img is None:
        raise SystemExit(f"❌ 读不到图片: {path}")
    return img


def frame_from_window():
    """实时截图：仅 Windows 真机可用（win32gui + mss）。"""
    try:
        from src.window_manager import (
            ScreenCapture, find_game_window, get_window_rect,
        )
    except Exception as e:                                       # noqa: BLE001
        raise SystemExit(f"❌ 实时截图不可用（{e}）；"
                         "请改用 --image 提供截图")
    hwnd = find_game_window()
    if not hwnd:
        raise SystemExit(f"❌ 找不到游戏窗口: {cfg.WINDOW_TITLE!r}")
    rect = get_window_rect(hwnd)
    img = ScreenCapture().capture(rect)
    if img is None:
        raise SystemExit("❌ 实时截图失败（窗口最小化/被遮挡？）")
    return img


def print_overview(manager):
    print(f"拓扑目录: {manager.directory}")
    print(f"指纹目录: {manager.fingerprint_dir}")
    names = manager.names
    print(f"拓扑 {len(names)} 张 / 指纹 {len(manager.fingerprints)} 个")
    for name in names:
        mark = "✅" if name in manager.fingerprints else "❌ 缺指纹"
        print(f"  - {name}: {mark}")
    extra = [n for n in manager.fingerprints if n not in manager.index]
    if extra:
        print(f"  ! 有指纹但没有拓扑 JSON（自动识图会跳过）: {', '.join(extra)}")
    for line in manager.fp_errors:
        print(f"  ! {line}")


def compare_with_library(manager, probe):
    """打印与现有指纹库的相似度，方便判断阈值是否合适。"""
    if not manager.fingerprints:
        return
    scores = []
    for name in sorted(manager.fingerprints):
        score = fingerprint_similarity(probe, manager.fingerprints[name])
        if score is not None:
            scores.append((name, score))
    scores.sort(key=lambda item: item[1], reverse=True)
    if not scores:
        print("  （指纹库尺寸与当前配置不一致，无法比较；建议用同一 --size 重采）")
        return
    text = ", ".join(f"{name}:{score:.2f}" for name, score in scores[:5])
    print(f"  与现有指纹的比较: {text}")
    print(f"  阈值 MAP_FP_MIN_SCORE={float(cfg.MAP_FP_MIN_SCORE):.2f}"
          f" / MAP_FP_MARGIN={float(cfg.MAP_FP_MARGIN):.2f}")


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="collect_map_fingerprint",
        description="采集小地图指纹（<地图名>.fp.json），供过图自动识图使用")
    parser.add_argument("--name", default="", metavar="NAME",
                        help="地图名：必须与拓扑 JSON 的文件名 stem 一致")
    parser.add_argument("--image", default="", metavar="PATH",
                        help="离线截图路径；不填则实时截取游戏窗口（仅 Windows）")
    parser.add_argument("--topology-dir", default="", metavar="DIR",
                        help="拓扑目录（默认 config.MAP_TOPOLOGY_DIR）")
    parser.add_argument("--fp-dir", default="", metavar="DIR",
                        help="指纹目录（默认 config.MAP_FP_DIR，空=与拓扑同目录）")
    parser.add_argument("--roi", default="", metavar="x,y,w,h",
                        help="小地图 ROI 相对比例（默认 config.MINIMAP_ROI）")
    parser.add_argument("--size", default="", metavar="w,h",
                        help="指纹尺寸（默认 config.MAP_FP_SIZE）")
    parser.add_argument("--list", action="store_true",
                        help="只列出拓扑/指纹覆盖情况")
    parser.add_argument("--dry-run", action="store_true",
                        help="只计算并打印指纹，不写文件")
    parser.add_argument("--allow-missing-topology", action="store_true",
                        help="允许给没有拓扑 JSON 的地图采指纹")
    args = parser.parse_args(argv)

    roi = parse_pair(args.roi, "--roi")
    size = parse_pair(args.size, "--size")
    manager = TopologyManager(
        directory=args.topology_dir or None,
        fingerprint_dir=args.fp_dir or None)
    if args.list:
        print_overview(manager)
        return 0

    name = str(args.name or "").strip()
    if not name:
        parser.error("必须用 --name 指定地图名（与拓扑 JSON 文件名 stem 一致）")
    if name not in manager.index and not args.allow_missing_topology:
        print(f"❌ 拓扑目录 {manager.directory} 里没有 {name}.json；"
              f"先放拓扑或加 --allow-missing-topology")
        return 2

    frame = (frames_from_image(args.image) if args.image
             else frame_from_window())
    probe = minimap_fingerprint(frame, roi=roi, size=size)
    if probe is None:
        print("❌ 小地图 ROI 不可用：检查 MINIMAP_ROI 是否落在小地图上")
        return 2
    print(f"🖼 指纹尺寸={probe['size']} 灰度块={len(probe['gray'])} "
          f"哈希位={len(probe['hash'])}")
    compare_with_library(manager, probe)
    if args.dry_run:
        print("🧪 dry-run：未写文件")
        return 0
    ok, info = save_fingerprint(manager.fingerprint_dir, name, frame,
                                roi=roi, size=size)
    if not ok:
        print(f"❌ 采集失败: {info}")
        return 2
    manager.scan_fingerprints()
    print(f"✅ 已写入 {info}")
    print_overview(manager)
    return 0


if __name__ == "__main__":
    sys.exit(main())
