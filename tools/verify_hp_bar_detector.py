# -*- coding: utf-8 -*-
"""HP 血条读数器离线自检（不需要游戏、不按键、不需要 Windows）。

用合成图覆盖：满血/空血/半血、红条渐变、外框与亮色留白、部分遮挡、
1920x1080 分辨率缩放、相对 ROI、ROI 外干扰、以及各种“读不到”的无效帧。

跑法：python -m tools.verify_hp_bar_detector
"""

from __future__ import annotations

import os
import sys

import cv2
import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.config import BAR_BASE_SIZE, HP_BAR_REGION  # noqa: E402
from src.hp_bar_detector import (  # noqa: E402
    BarReading, build_fill_mask, detect_hp_bar,
)
from src.ui_detector import UIDetector  # noqa: E402

PASS = 0
FAIL = 0

FILL = (20, 20, 210)          # 典型 HP 红
TRACK = (34, 34, 34)          # 空槽
BORDER = (170, 170, 170)      # 灰白外框
PANEL = (150, 150, 150)       # 亮色 UI 面板（用来模拟 ROI 留白）
BG = (70, 70, 70)


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  [OK]   {name}")
    else:
        FAIL += 1
        print(f"  [FAIL] {name}  {detail}")


def make_bar(size=(1366, 768), region=None, ratio=1.0, *, pad=0, gradient=False,
             fill=FILL, track=TRACK, border=BORDER, background=BG,
             occlusion=None, occl_color=(120, 120, 120)):
    """画一条合成血条，返回 (frame, roi, expected_ratio)。

    region 是“条外框（含 1px 边框）”的矩形；pad 把 ROI 撑大，模拟人工圈区域留白。
    expected_ratio 用条内宽做分母（= 检测器应给的读数）。
    """
    fw, fh = size
    frame = np.full((fh, fw, 3), background, dtype=np.uint8)
    if region is None:
        region = region_rect(HP_BAR_REGION)
    x, y, w, h = (int(v) for v in region)

    cv2.rectangle(frame, (x, y), (x + w - 1, y + h - 1), track, -1)      # 空槽
    cv2.rectangle(frame, (x, y), (x + w - 1, y + h - 1), border, 1)      # 外框

    inner_w, inner_h = w - 2, h - 2
    fill_w = int(round(max(0.0, min(1.0, ratio)) * inner_w))
    if fill_w > 0:
        if gradient:
            # 红→橙渐变（H 0→21），模拟国服血条的高光/渐变
            for i in range(fill_w):
                t = i / max(1, fill_w - 1)
                color = (0, int(round(90 * t)), int(round(200 + 55 * t)))
                cv2.line(frame, (x + 1 + i, y + 1), (x + 1 + i, y + h - 2), color, 1)
        else:
            cv2.rectangle(frame, (x + 1, y + 1),
                          (x + 1 + fill_w - 1, y + h - 2), fill, -1)

    if occlusion:
        s, e = occlusion
        ox0 = x + 1 + int(round(s * inner_w))
        ox1 = x + 1 + int(round(e * inner_w)) - 1
        if ox1 >= ox0:
            cv2.rectangle(frame, (ox0, y), (ox1, y + h - 1), occl_color, -1)

    roi = (x - pad, y - pad, w + 2 * pad, h + 2 * pad)
    expected = fill_w / float(inner_w) if inner_w > 0 else 0.0
    return frame, roi, expected


def region_rect(region):
    return (region["x"], region["y"], region["width"], region["height"])


def near(a, b, tol):
    return a is not None and abs(a - b) <= tol


def test_basic_ratios():
    print("\n【1】满血 / 半血 / 空血 / 四分之三")
    frame, _, exp = make_bar(ratio=1.0)
    r = detect_hp_bar(frame)
    check("满血 ratio≈1.0", r.valid and near(r.ratio, 1.0, 0.02), f"{r.as_dict()}")
    check("满血 confidence 高", r.confidence >= 0.75, f"{r.confidence}")
    check("满血 bbox 非空且宽度合理",
          r.bbox is not None and r.bbox[2] - r.bbox[0] >= 100, f"{r.bbox}")

    frame, _, exp = make_bar(ratio=0.5)
    r = detect_hp_bar(frame)
    check("半血 ratio≈0.5", r.valid and near(r.ratio, exp, 0.02), f"{r.as_dict()} exp={exp:.3f}")

    frame, _, exp = make_bar(ratio=0.75)
    r = detect_hp_bar(frame)
    check("3/4 血 ratio≈0.75", r.valid and near(r.ratio, exp, 0.02), f"{r.as_dict()} exp={exp:.3f}")

    frame, _, exp = make_bar(ratio=0.0)
    r = detect_hp_bar(frame)
    check("空血 valid 且 ratio==0.0", r.valid and r.ratio == 0.0, f"{r.as_dict()}")
    check("空血方法为 empty_track", r.method == "empty_track", f"{r.method}")
    check("空血 bbox 覆盖条体", r.bbox is not None and r.bbox[2] - r.bbox[0] >= 100, f"{r.bbox}")


def test_gradient_and_dark_red():
    print("\n【2】红条渐变 / 暗红条")
    frame, _, exp = make_bar(ratio=0.6, gradient=True)
    r = detect_hp_bar(frame)
    check("渐变条 ratio≈0.6", r.valid and near(r.ratio, exp, 0.03), f"{r.as_dict()} exp={exp:.3f}")

    frame, _, exp = make_bar(ratio=0.5, fill=(10, 10, 120))
    r = detect_hp_bar(frame)
    check("暗红条仍可读", r.valid and near(r.ratio, exp, 0.03), f"{r.as_dict()} exp={exp:.3f}")


def test_border_and_padding():
    print("\n【3】外框与亮色留白（ROI 比条大）")
    # 条挪到画面中部，留白才不会被帧底裁掉（默认 HP 条贴底，pad 向下会越界）
    upper = {"x": HP_BAR_REGION["x"], "y": 580,
             "width": HP_BAR_REGION["width"], "height": HP_BAR_REGION["height"]}
    for pad in (4, 10):
        frame, roi, exp = make_bar(ratio=0.42, region=region_rect(upper), pad=pad,
                                   background=PANEL)
        r = detect_hp_bar(frame, roi=roi)
        check(f"pad={pad} 时比例不受留白影响",
              r.valid and near(r.ratio, exp, 0.03), f"{r.as_dict()} exp={exp:.3f}")

    # 满血 + 留白：不能因为留白读成 0.9x
    frame, roi, exp = make_bar(ratio=1.0, region=region_rect(upper), pad=6,
                               background=PANEL)
    r = detect_hp_bar(frame, roi=roi)
    check("满血 + 留白 仍≈1.0", r.valid and near(r.ratio, 1.0, 0.02),
          f"{r.as_dict()} exp={exp:.3f}")


def test_occlusion():
    print("\n【4】部分遮挡")
    frame, _, exp = make_bar(ratio=0.8, occlusion=(0.30, 0.60))
    r = detect_hp_bar(frame)
    check("中段遮挡：比例仍按右边界", r.valid and near(r.ratio, exp, 0.04),
          f"{r.as_dict()} exp={exp:.3f}")
    check("中段遮挡：reason 标记 occluded", "occluded" in r.reason, f"{r.reason}")

    clean, _, _ = make_bar(ratio=0.8)
    rc = detect_hp_bar(clean)
    check("遮挡后置信度低于无遮挡", r.confidence < rc.confidence,
          f"{r.confidence:.3f} vs {rc.confidence:.3f}")

    frame, _, exp = make_bar(ratio=0.55, occlusion=(0.0, 0.15))
    r = detect_hp_bar(frame)
    check("左端遮挡：比例仍可信", r.valid and near(r.ratio, exp, 0.04),
          f"{r.as_dict()} exp={exp:.3f}")
    check("左端遮挡：置信度下降但可用", 0.45 <= r.confidence < 0.9, f"{r.confidence:.3f}")

    # 遮挡过半：低置信 → 必须 valid=False 且不给比例
    frame, _, _ = make_bar(ratio=0.9, occlusion=(0.10, 0.75))
    r = detect_hp_bar(frame)
    check("遮挡过半：要么无效要么明显降置信",
          (not r.valid and r.ratio is None) or r.confidence < 0.6, f"{r.as_dict()}")


def test_scaling():
    print("\n【5】分辨率缩放（1920x1080 基准 1366x768）")
    frame = np.full((1080, 1920, 3), BG, dtype=np.uint8)
    region = UIDetector.scale_region(HP_BAR_REGION, frame)
    rect = (region["x"], region["y"], region["width"], region["height"])
    frame, _, exp = make_bar(size=(1920, 1080), region=rect, ratio=0.66)
    r = detect_hp_bar(frame)
    check("1920x1080 默认 ROI 自动缩放", r.valid and near(r.ratio, exp, 0.03),
          f"{r.as_dict()} exp={exp:.3f} rect={rect}")
    check("1920x1080 bbox 落在条内",
          r.bbox is not None and rect[0] <= r.bbox[0] and r.bbox[2] <= rect[0] + rect[2],
          f"{r.bbox} rect={rect}")

    rel = {"x": rect[0] / 1920.0, "y": rect[1] / 1080.0,
           "width": rect[2] / 1920.0, "height": rect[3] / 1080.0, "relative": True}
    rr = detect_hp_bar(frame, roi=rel)
    check("相对比例 ROI 与绝对像素一致",
          rr.valid and near(rr.ratio, r.ratio, 0.01), f"{rr.as_dict()} vs {r.as_dict()}")


def test_roi_isolation():
    print("\n【6】只扫 ROI（ROI 外红色不干扰）")
    frame, roi, exp = make_bar(ratio=0.5)
    cv2.rectangle(frame, (20, 20), (400, 300), (0, 0, 255), -1)   # ROI 外一整块红
    r = detect_hp_bar(frame, roi=roi)
    check("ROI 外红色不影响读数", r.valid and near(r.ratio, exp, 0.02),
          f"{r.as_dict()} exp={exp:.3f}")

    mask, rect = build_fill_mask(frame, roi=roi)
    check("build_fill_mask 返回 ROI 尺寸掩码",
          mask is not None and mask.shape == (rect[3], rect[2]), f"{None if mask is None else mask.shape}")


def test_invalid_cases():
    print("\n【7】读不到时必须 valid=False 且不猜比例")
    cases = []

    gray = np.full((768, 1366, 3), (150, 150, 150), dtype=np.uint8)
    cases.append(("纯灰帧", detect_hp_bar(gray), "no_fill_signal"))

    black = np.zeros((768, 1366, 3), dtype=np.uint8)
    cases.append(("纯黑帧", detect_hp_bar(black), "no_structure"))

    cases.append(("None 帧", detect_hp_bar(None), "empty_frame"))
    cases.append(("空数组", detect_hp_bar(np.zeros((0, 0, 3), np.uint8)), "empty_frame"))
    cases.append(("单通道帧", detect_hp_bar(np.zeros((768, 1366), np.uint8)), "empty_frame"))

    small = np.full((120, 200, 3), BG, dtype=np.uint8)
    cases.append(("极小分辨率", detect_hp_bar(small), "roi_too_small"))

    frame, _, _ = make_bar(ratio=0.5)
    cases.append(("ROI 越界", detect_hp_bar(frame, roi=(1300, 700, 200, 40)), "roi_out_of_frame"))
    cases.append(("ROI 非法", detect_hp_bar(frame, roi={"a": 1}), "bad_roi"))
    cases.append(("相对 ROI 超 1",
                  detect_hp_bar(frame, roi={"x": 0.5, "y": 0.5, "width": 2.0, "height": 0.1}),
                  "bad_roi"))

    for name, r, want in cases:
        check(f"{name}: {want}", (not r.valid) and r.ratio is None and want in r.reason,
              f"{r.as_dict()}")

    # 阈值收紧后，正常图的低置信读数也要被拒
    frame, _, _ = make_bar(ratio=0.5)
    r = detect_hp_bar(frame, cfg={"min_confidence": 0.99})
    check("min_confidence 收紧后拒绝", (not r.valid) and r.ratio is None, f"{r.as_dict()}")


def test_monotonic():
    print("\n【8】比例单调与误差")
    worst = 0.0
    prev = -1.0
    ok = True
    detail = ""
    for step in range(1, 21):
        want = step / 20.0
        frame, _, exp = make_bar(ratio=want)
        r = detect_hp_bar(frame)
        if not r.valid or r.ratio is None or r.ratio < prev:
            ok = False
            detail = f"step={want} {r.as_dict()}"
            break
        worst = max(worst, abs(r.ratio - exp))
        prev = r.ratio
    check("0.05~1.0 全部有效且单调不减", ok, detail)
    check("最大误差 ≤0.03", worst <= 0.03, f"{worst:.4f}")


def test_interface():
    print("\n【9】接口契约")
    r = detect_hp_bar(np.full((768, 1366, 3), BG, np.uint8))
    check("BarReading 字段齐全",
          isinstance(r, BarReading) and all(
              hasattr(r, k) for k in
              ("ratio", "confidence", "valid", "bbox", "method", "reason")))
    check("无效时 ratio=None", r.ratio is None, f"{r.as_dict()}")
    check("confidence 落在 [0,1]", 0.0 <= r.confidence <= 1.0, f"{r.confidence}")

    frame, _, exp = make_bar(ratio=0.5)
    r = detect_hp_bar(frame)
    check("有效时 0<=ratio<=1", r.valid and 0.0 <= r.ratio <= 1.0, f"{r.as_dict()}")
    check("有效时 0<=confidence<=1", 0.0 <= r.confidence <= 1.0, f"{r.confidence}")
    check("as_dict 可序列化", isinstance(r.as_dict(), dict), f"{r.as_dict()}")

    roi = region_rect(HP_BAR_REGION)
    r2 = detect_hp_bar(frame, roi=roi)
    check("显式 ROI 与默认 ROI 一致", r2.valid and near(r2.ratio, r.ratio, 0.01),
          f"{r2.as_dict()} vs {r.as_dict()}")

    cfg_roi = detect_hp_bar(frame, cfg={"roi": HP_BAR_REGION})
    check("cfg['roi'] 生效", near(cfg_roi.ratio, r.ratio, 0.01), f"{cfg_roi.as_dict()}")

    bgra = cv2.cvtColor(frame, cv2.COLOR_BGR2BGRA)
    r3 = detect_hp_bar(bgra)
    check("BGRA 帧可读", r3.valid and near(r3.ratio, r.ratio, 0.01), f"{r3.as_dict()}")


def main():
    test_basic_ratios()
    test_gradient_and_dark_red()
    test_border_and_padding()
    test_occlusion()
    test_scaling()
    test_roi_isolation()
    test_invalid_cases()
    test_monotonic()
    test_interface()
    print("-" * 60)
    print(f"通过 {PASS}，失败 {FAIL}")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
