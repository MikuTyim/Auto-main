"""
离线单图标定（第五阶段）。

用途：拿一张真实游戏截图，离线跑一次「小地图黄点 + 怪物血条」检测并把
ROI/阈值/结果画在图上导出，方便对着调 config 里的：
  MINIMAP_ROI / MINIMAP_SELF_HSV_* / MONSTER_HP_*。

命令行：
  python -m src.main --calib-image shots/map.png
  python -m src.main --calib-image shots/map.png --calib-box 640,320,700,420

沙箱/无 cv2 环境只会返回明确的 "no_cv2" 提示；真实导图需在 Windows 实机确认。
本模块不在导入时依赖 cv2/numpy，方便离线跑参数解析与路径校验。
"""

from __future__ import annotations

import argparse
import os
import time

from . import config as cfg
from .hp_bar_detector import MonsterHPBarDetector, monster_hp_roi
from .minimap_tracker import MinimapTracker, minimap_roi_points

try:
    import cv2
except Exception:                                                # noqa: BLE001
    cv2 = None

try:
    import numpy as np
except Exception:                                                # noqa: BLE001
    np = None


def build_arg_parser():
    """统一的命令行解析；main 与离线自检共用，避免两处参数名不一致。"""
    parser = argparse.ArgumentParser(
        prog="auto-maple",
        description="Auto-MapleStory：YOLO 视觉挂机（截图 + 推理 + 决策）")
    parser.add_argument(
        "--dry-run", action="store_true",
        help="空输入驱动：完整跑截图/推理/血条/监控/决策，但不发送真实按键")
    parser.add_argument(
        "--no-window", action="store_true",
        help="不显示预览窗口（仍截图、推理、决策）")
    parser.add_argument(
        "--debug-save", type=float, default=None, metavar="SEC",
        help="每隔 SEC 秒把带 HUD 的调试图存到 DEBUG_SAVE_DIR（0=关闭）")
    parser.add_argument(
        "--calib-image", default="", metavar="PATH",
        help="离线标定：对静态图跑小地图黄点 + 怪物血条检测并导出结果图")
    parser.add_argument(
        "--calib-box", default="", metavar="x1,y1,x2,y2",
        help="配合 --calib-image：手工指定一个怪物框（像素），不填则用画面中心区域")
    parser.add_argument(
        "--record-topology", default="", metavar="OUT_JSON",
        help="半自动录制平台拓扑：强制 dry-run，手动跑图并用 F1/F2/F3 标记，"
             "退出时导出到 OUT_JSON")
    parser.add_argument(
        "--diagnose", action="store_true",
        help="真机联调诊断：强制 dry-run，周期打印分层/梯子匹配/接管/热键状态")
    parser.add_argument(
        "--custom-config", default="", metavar="YAML",
        help="外置参数文件（默认 config_custom.yaml；不存在则用 config.py）")
    parser.add_argument(
        "--skip-preflight", action="store_true",
        help="跳过启动前自检（仍会逐条打印 FAIL 原文并写 preflight_skipped 事件）")
    return parser


def parse_calib_box(text):
    """把 "x1,y1,x2,y2" 解析成 (x1,y1,x2,y2)；格式不对返回 None。"""
    if not text:
        return None
    try:
        parts = [float(v) for v in str(text).replace("，", ",").split(",")]
    except Exception:                                            # noqa: BLE001
        return None
    if len(parts) != 4:
        return None
    x1, y1, x2, y2 = parts
    if x2 <= x1 or y2 <= y1:
        return None
    return (x1, y1, x2, y2)


def _box_or_default(box, shape):
    if box is not None:
        return box
    height, width = int(shape[0]), int(shape[1])
    rx1, ry1, rx2, ry2 = cfg.CALIB_DEFAULT_BOX
    return (rx1 * width, ry1 * height, rx2 * width, ry2 * height)


def calib_image(image_path, box=None, out_dir=None):
    """对静态图跑一次标定并导出结果图。

    返回 dict(status, message, output, minimap, hp)：
      status ∈ {"missing_file","no_cv2","no_numpy","read_failed","ok"}
      minimap/hp 为各检测器的原始结果，便于日志里直接看数值。
    """
    path = str(image_path or "").strip()
    if not path:
        return {"status": "missing_file", "message": "未提供图片路径",
                "output": "", "minimap": None, "hp": None}
    if not os.path.isfile(path):
        return {"status": "missing_file",
                "message": f"图片不存在或不是文件: {path}",
                "output": "", "minimap": None, "hp": None}
    if cv2 is None:
        return {"status": "no_cv2",
                "message": ("离线标定需要 OpenCV(cv2)，当前环境没有安装；"
                            "请在 Windows 实机的项目环境里运行 --calib-image"),
                "output": "", "minimap": None, "hp": None}
    if np is None:
        return {"status": "no_numpy",
                "message": "离线标定需要 numpy，当前环境不可用",
                "output": "", "minimap": None, "hp": None}

    img = cv2.imread(path, cv2.IMREAD_COLOR)
    if img is None:
        return {"status": "read_failed",
                "message": f"图片读取失败（格式不支持或文件损坏）: {path}",
                "output": "", "minimap": None, "hp": None}

    tracker = MinimapTracker()
    minimap = tracker.detect(img)
    hp_box = _box_or_default(box, img.shape[:2])
    hp = MonsterHPBarDetector().detect(img, hp_box)
    hp_roi = monster_hp_roi(hp_box, img.shape[1], img.shape[0])
    hp["roi"] = hp_roi

    annotated = img.copy()
    roi = minimap_roi_points(img.shape[:2])
    if roi is not None:
        cv2.rectangle(annotated, (roi[0], roi[1]), (roi[2], roi[3]),
                      (0, 255, 255), 1)
    if minimap.get("valid") and roi is not None:
        px, py = minimap["point"]
        cv2.circle(annotated,
                   (int(roi[0] + px), int(roi[1] + py)), 4, (0, 255, 255), 2)

    x1, y1, x2, y2 = [int(round(v)) for v in hp_box]
    cv2.rectangle(annotated, (x1, y1), (x2, y2), (0, 255, 0), 2)
    hp_roi = hp.get("roi")
    if hp_roi:
        cv2.rectangle(annotated, (hp_roi[0], hp_roi[1]),
                      (hp_roi[2], hp_roi[3]), (0, 255, 255), 1)

    map_text = (f"minimap valid={minimap.get('valid')} "
                f"point={minimap.get('point')} err={minimap.get('error') or '-'}")
    hp_text = (f"hp valid={hp.get('valid')} bar={hp.get('has_hp_bar')} "
               f"ratio={hp.get('hp_ratio')} err={hp.get('error') or '-'}")
    roi_text = (f"MINIMAP_ROI={cfg.MINIMAP_ROI} inset={cfg.MINIMAP_ROI_INSET}"
                f" HSV={cfg.MINIMAP_SELF_HSV_LOW}"
                f"~{cfg.MINIMAP_SELF_HSV_HIGH}")
    hp_cfg = (f"MONSTER_HP off={cfg.MONSTER_HP_OFFSET_Y} h={cfg.MONSTER_HP_HEIGHT}"
              f" ex={cfg.MONSTER_HP_EXPAND_X}")
    for i, text in enumerate((map_text, hp_text, roi_text, hp_cfg)):
        cv2.putText(annotated, text, (8, 22 + 20 * i),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.5, (0, 255, 0), 1)

    target_dir = out_dir or cfg.DEBUG_SAVE_DIR
    try:
        os.makedirs(target_dir, exist_ok=True)
        stem = os.path.splitext(os.path.basename(path))[0]
        output = os.path.join(
            target_dir, f"calib_{stem}_{time.strftime('%Y%m%d_%H%M%S')}.png")
        cv2.imwrite(output, annotated)
    except Exception as e:                                       # noqa: BLE001
        return {"status": "write_failed", "message": f"导出结果图失败: {e}",
                "output": "", "minimap": minimap, "hp": hp}

    return {
        "status": "ok",
        "message": f"已导出标定图: {output}；{map_text}；{hp_text}",
        "output": output,
        "minimap": minimap,
        "hp": hp,
    }
