#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""配置面板语义一致性自检（纯离线，不需要浏览器）。

覆盖：
  · 键集合与 src/config.py 完全相等、无重复、共 314 个，且语义表无漏项；
  · 控件都在模板白名单内；
  · number / range / size 的上下界与默认值自洽；
  · select / key 的默认值在 options 内（空键位 allowEmpty 例外）；
  · 已登记 _SPEC 的键：UI 范围是 _SPEC 的子集，且新补条目不许取等覆盖；
  · 7 处评审确认的冲突保持 UI 原值，不按 _SPEC 放大；
  · 关系约束（攻击/下跳/截图失败/HP-MP ROI）；
  · 6 个 CLASS_* 全部 locked 且不导出；
  · 内存 build 与已提交 webui/config_schema.json 深比较（忽略 generatedAt）；
  · 36 个 GROUPS 声明都有字段，且没有解析出“未登记分组”；
  · 生成物 config_panel.html 存在、无外链引用。

跑法：
    python -m tools.verify_config_webui

输出最后一行固定包含「通过 N，失败 N」，供 CI 解析。
"""

from __future__ import annotations

import ast
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tools import gen_config_webui as gen  # noqa: E402

CONFIG_PATH = ROOT / "src" / "config.py"
SPEC_PATH = ROOT / "src" / "custom_config.py"
SCHEMA_PATH = ROOT / "webui" / "config_schema.json"
HTML_PATH = ROOT / "webui" / "config_panel.html"

EXPECTED_FIELDS = 314
EXPECTED_GROUPS = 36
EXPECTED_SPEC_FIELDS = 96
EXPECTED_UNKNOWN = 93

# 评审确认的 7 处冲突：_SPEC 是运行时校验上限，UI 保持更保守/历史值，
# 不按 _SPEC 放大。这里记录 UI 必须保持的原值，验收时逐条比对。
KNOWN_SPEC_CONFLICTS = {
    "ATTACK_DELAY": (0.05, 5),
    "GROUP_ATTACK_RADIUS": (0, 1000),
    "PICKUP_INTERVAL": (0.2, 10),
    "IDLE_PATROL_SEC": (0, 30),
    "TARGET_LOCK_TIMEOUT": (0, 120),
    "GROUP_ATTACK_MONSTER_COUNT": (1, 20),
    "PICKUP_ATTACK_GAP": (0, 2),
}


class Checker:
    def __init__(self):
        self.passed = 0
        self.failed = 0

    def check(self, name, cond, actual="", expected=""):
        if cond:
            self.passed += 1
            print(f"  [OK]   {name}")
            return True
        self.failed += 1
        print(f"  [FAIL] {name}")
        if expected != "":
            print(f"         期望: {expected}")
        if actual != "":
            print(f"         实际: {actual}")
        return False


def load_spec():
    tree = ast.parse(SPEC_PATH.read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Assign) and getattr(node.targets[0], "id", "") == "_SPEC":
            return ast.literal_eval(node.value)
    raise RuntimeError("src/custom_config.py 缺少 _SPEC")


def _scalar_in(value, low, high):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    if low is not None and value < low:
        return False
    if high is not None and value > high:
        return False
    return True


def main() -> int:
    c = Checker()
    entries = gen.parse_config()
    names = [e["key"] for e in entries]
    schema = gen.build_schema(stamp=False)
    fields = schema["fields"]
    field_map = {f["key"]: f for f in fields}
    spec = load_spec()

    # ── 1. 键集合 ───────────────────────────────────────────────
    c.check(f"config.py 解析出 {EXPECTED_FIELDS} 个键", len(names) == EXPECTED_FIELDS,
            len(names), EXPECTED_FIELDS)
    c.check("config.py 键名无重复", len(names) == len(set(names)),
            f"{len(names)} vs {len(set(names))}", "相等")
    c.check(f"schema 字段数等于 {EXPECTED_FIELDS}", len(fields) == EXPECTED_FIELDS,
            len(fields), EXPECTED_FIELDS)
    c.check("schema 键集合与 config.py 完全相等",
            set(field_map) == set(names),
            sorted(set(names) - set(field_map))[:5], "[]")
    missing = [n for n in names if n not in gen.FIELDS]
    c.check(f"语义表 0 缺失（{EXPECTED_FIELDS}/{EXPECTED_FIELDS}）", not missing, missing[:5], "[]")

    # ── 2. 控件白名单 ───────────────────────────────────────────
    bad_control = [(f["key"], f["control"]) for f in fields
                   if f["control"] not in gen.CONTROL_WHITELIST]
    c.check("所有控件都在模板白名单内", not bad_control, bad_control[:5], "[]")

    # ── 3. 数值范围与默认值 ─────────────────────────────────────
    bad_range, bad_default = [], []
    for f in fields:
        control, default = f["control"], f["default"]
        low, high = f["min"], f["max"]
        if control == "number":
            if low is not None and high is not None and low >= high:
                bad_range.append((f["key"], low, high))
            if not _scalar_in(default, low, high):
                bad_default.append((f["key"], default, low, high))
        elif control in ("range", "size"):
            if low is not None and high is not None and low >= high:
                bad_range.append((f["key"], low, high))
            if not (isinstance(default, (list, tuple)) and len(default) == 2):
                bad_default.append((f["key"], default, "两元素", ""))
                continue
            a, b = default
            if control == "size" and (a <= 0 or b <= 0):
                bad_default.append((f["key"], default, ">0", ""))
            if low is not None and (a < low or b < low):
                bad_default.append((f["key"], default, low, high))
            if high is not None and (a > high or b > high):
                bad_default.append((f["key"], default, low, high))
            if control == "range" and a > b:
                bad_default.append((f["key"], default, "lo<=hi", ""))
    c.check("number/range/size 的 min<max", not bad_range, bad_range[:5], "[]")
    c.check("number/range/size 的默认值在区间内", not bad_default,
            bad_default[:5], "[]")

    # ── 4. 下拉默认值与空键位 ───────────────────────────────────
    bad_option = []
    for f in fields:
        if f["control"] not in ("select", "key"):
            continue
        options = f["options"] or []
        if f["default"] in options:
            continue
        if f["allowEmpty"] and f["default"] == "":
            continue
        bad_option.append((f["key"], f["default"], options[:6]))
    c.check("select/key 默认值都在 options 内", not bad_option,
            bad_option[:5], "[]")

    empty_keys = ["KEY_CHANNEL_SELECT", "KEY_TOWN_SCROLL", "KEY_DASH"]
    c.check("空字符串键位已放行",
            all(field_map[k]["allowEmpty"] and field_map[k]["default"] == ""
                and field_map[k]["control"] == "key" for k in empty_keys),
            [(k, field_map[k]["allowEmpty"], field_map[k]["default"]) for k in empty_keys],
            "allowEmpty=True 且 default=''")

    # ── 5. _SPEC 子集校验 ───────────────────────────────────────
    subset_bad, choice_bad, equal_bad = [], [], []
    for key, item in spec.items():
        f = field_map.get(key)
        if f is None:
            continue
        kind = item[0]
        if kind == "choice":
            options = f["options"] or []
            if set(options) != set(item[1]):
                choice_bad.append((key, options, list(item[1])))
            continue
        if key in KNOWN_SPEC_CONFLICTS:
            continue
        if kind in ("int", "float"):
            low, high = item[1], item[2]
            if f["min"] is not None and f["min"] < low:
                subset_bad.append((key, f["min"], low))
            if f["max"] is not None and f["max"] > high:
                subset_bad.append((key, f["max"], high))
            if f["source"] == "spec":
                if f["min"] is None or f["max"] is None:
                    subset_bad.append((key, f["min"], f["max"]))
                elif (f["min"], f["max"]) == (low, high):
                    equal_bad.append((key, f["min"], f["max"]))
        elif kind == "list":
            low, high = item[1], item[2]
            if f["min"] is not None and f["min"] < low:
                subset_bad.append((key, f["min"], low))
            if f["max"] is not None and f["max"] > high:
                subset_bad.append((key, f["max"], high))
    c.check("_SPEC 数值键的 UI 范围是子集", not subset_bad, subset_bad[:5], "[]")
    c.check("_SPEC choice 的 options 与 _SPEC 一致",
            not choice_bad, choice_bad[:5], "[]")
    c.check("新补 spec 条目没有取等覆盖 _SPEC", not equal_bad,
            equal_bad[:5], "[]")

    # ── 6. 7 处已知冲突保持 UI 原值 ────────────────────────────
    conflict_bad = []
    for key, (low, high) in KNOWN_SPEC_CONFLICTS.items():
        f = field_map.get(key)
        if not f or (f["min"], f["max"]) != (low, high):
            conflict_bad.append((key, f and (f["min"], f["max"]), (low, high)))
    c.check("7 处已知冲突保持 UI 原值", not conflict_bad,
            conflict_bad, "[]")

    # ── 7. 关系约束 ────────────────────────────────────────────
    dr = field_map["ATTACK_STOP_RADIUS"]["default"]
    ar = field_map["ATTACK_RADIUS"]["default"]
    c.check("ATTACK_STOP_RADIUS < ATTACK_RADIUS", dr < ar,
            f"{dr} < {ar}", "True")
    hold = field_map["DOWN_JUMP_HOLD_SEC"]["default"]
    total = field_map["DOWN_JUMP_TOTAL_SEC"]["default"]
    timeout = field_map["DOWN_JUMP_TIMEOUT"]["default"]
    c.check("DOWN_JUMP_HOLD_SEC ≤ TOTAL < TIMEOUT",
            hold <= total < timeout, f"{hold} / {total} / {timeout}", "True")
    stop = field_map["CAPTURE_FAIL_STOP_COUNT"]["default"]
    alert = field_map["CAPTURE_FAIL_ALERT_COUNT"]["default"]
    c.check("CAPTURE_FAIL_STOP_COUNT > CAPTURE_FAIL_ALERT_COUNT", stop > alert,
            f"{stop} > {alert}", "True")

    base_w, base_h = field_map["BAR_BASE_SIZE"]["default"]
    roi_bad = []
    for key in ("HP_BAR_REGION", "MP_BAR_REGION"):
        roi = field_map[key]["default"]
        x, y = roi["x"], roi["y"]
        w, h = roi["width"], roi["height"]
        if x < 0 or y < 0 or w <= 0 or h <= 0 \
                or x + w > base_w or y + h > base_h:
            roi_bad.append((key, roi, (base_w, base_h)))
    c.check("HP/MP ROI 在 BAR_BASE_SIZE 内", not roi_bad, roi_bad, "[]")

    # ── 8. CLASS_* 只读且不导出 ─────────────────────────────────
    class_keys = [k for k in names if k.startswith("CLASS_")]
    locked_keys = [f["key"] for f in fields if f["locked"]]
    c.check("CLASS_* 共 6 个", len(class_keys) == 6, class_keys, 6)
    c.check("6 个 CLASS_* 全部 locked 且 readonly",
            all(field_map[k]["locked"] and field_map[k]["control"] == "readonly"
                for k in class_keys),
            [(k, field_map[k]["locked"]) for k in class_keys], "True")
    c.check("locked 字段恰好是 6 个 CLASS_*",
            sorted(locked_keys) == sorted(class_keys), locked_keys, sorted(class_keys))
    c.check("lockedCount 汇总为 6", schema["lockedCount"] == 6,
            schema["lockedCount"], 6)
    template = (ROOT / "webui" / "panel_template.html").read_text(encoding="utf-8")
    c.check("模板导出逻辑排除 locked/readonly 字段",
            'fields.filter(f => !f.locked && f.control !== "readonly" && isDirty(f.key))'
            in template,
            "未找到 changedFields 的 locked/readonly 过滤", "存在")

    # ── 9. 语义补全分布 ─────────────────────────────────────────
    c.check(f"机械补全 {EXPECTED_SPEC_FIELDS} 条（source=spec）",
            schema["sourceCounts"]["spec"] == EXPECTED_SPEC_FIELDS,
            schema["sourceCounts"]["spec"], EXPECTED_SPEC_FIELDS)
    c.check(f"risk=unknown {EXPECTED_UNKNOWN} 条",
            schema["riskUnknownCount"] == EXPECTED_UNKNOWN,
            schema["riskUnknownCount"], EXPECTED_UNKNOWN)
    unknown_without_note = [f["key"] for f in fields
                            if (f.get("risk") or {}).get("level") == "unknown"
                            and not str(f.get("rangeNote") or "").strip()]
    c.check("risk=unknown 的字段都填了 rangeNote",
            not unknown_without_note, unknown_without_note[:5], "[]")

    # 步骤表里的 getattr(cfg, key_name) 是间接引用，不能被误判成“代码未引用”。
    indirect_keys = ["KEY_MENU", "KEY_CONFIRM",
                     "KEY_CHANNEL_SELECT", "KEY_TOWN_SCROLL"]
    c.check("步骤表间接引用的键位不再误判未使用",
            all(field_map[k]["apply"]["mode"] != "unused"
                and field_map[k]["refCount"] > 0 for k in indirect_keys),
            [(k, field_map[k]["apply"]["mode"], field_map[k]["refCount"])
             for k in indirect_keys], "非 unused 且 refCount>0")

    # FIELDS 漏登记时必须降级成 auto 语义，而不是 SystemExit。
    saved = gen.FIELDS.pop("DEVICE")
    try:
        auto_field = next(f for f in gen.build_schema()["fields"]
                          if f["key"] == "DEVICE")
        c.check("FIELDS 缺失时降级 auto 语义",
                auto_field["source"] == "auto"
                and auto_field["label"] == "DEVICE"
                and auto_field["min"] is None and auto_field["max"] is None
                and (auto_field["risk"] or {}).get("level") == "unknown"
                and auto_field["rangeNote"] == "未登记，待补。",
                auto_field["source"], "auto")
    finally:
        gen.FIELDS["DEVICE"] = saved

    # ── 10. 分组 ────────────────────────────────────────────────
    lines = CONFIG_PATH.read_text(encoding="utf-8").splitlines()
    headers = []
    for lineno, text in enumerate(lines, start=1):
        m = gen.SECTION_RE.match(text)
        if m:
            headers.append((lineno, m.group(1).strip()))
    empty_sections = []
    for idx, (lineno, title) in enumerate(headers):
        limit = headers[idx + 1][0] if idx + 1 < len(headers) else 10 ** 9
        if not any(lineno < e["line"] < limit for e in entries):
            empty_sections.append(title)
    c.check("39 个分节标题识别出 36 个非空分组（含 3 个空节）",
            len(headers) == 39 and len(empty_sections) == 3
            and len(headers) - len(empty_sections) == EXPECTED_GROUPS,
            f"headers={len(headers)} empty={len(empty_sections)} {empty_sections}",
            "headers=39 empty=3")

    groups = schema["groups"]
    c.check(f"{EXPECTED_GROUPS} 个非空分组", len(groups) == EXPECTED_GROUPS,
            len(groups), EXPECTED_GROUPS)
    c.check("每个 GROUPS 声明都有字段",
            all(g["keys"] for g in groups),
            [g["raw"] for g in groups if not g["keys"]], "[]")
    c.check("没有解析出未登记分组",
            all(e["group"] in gen.GROUP_MAP for e in entries),
            [e["group"] for e in entries if e["group"] not in gen.GROUP_MAP][:3], "[]")
    c.check(f"分组字段数之和为 {EXPECTED_FIELDS}",
            sum(g["fieldCount"] for g in groups) == EXPECTED_FIELDS,
            sum(g["fieldCount"] for g in groups), EXPECTED_FIELDS)

    # ── 11. 已提交产物与内存 build 一致 ──────────────────────────
    if not SCHEMA_PATH.exists():
        c.check("已提交 webui/config_schema.json 存在", False, "缺失", "存在")
    else:
        disk = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
        disk_cmp = dict(disk)
        mem_cmp = dict(schema)
        disk_cmp.pop("generatedAt", None)
        mem_cmp.pop("generatedAt", None)
        c.check("已提交 JSON 与内存 build 深比较一致（忽略 generatedAt）",
                disk_cmp == mem_cmp,
                "存在差异，请重新运行 python -m tools.gen_config_webui", "相等")
        c.check("未显式 --stamp 时 generatedAt 为空",
                disk.get("generatedAt", "") == "", disk.get("generatedAt", ""), '""')

    # ── 12. HTML 产物 ──────────────────────────────────────────
    if not HTML_PATH.exists():
        c.check("webui/config_panel.html 存在", False, "缺失", "存在")
    else:
        html = HTML_PATH.read_text(encoding="utf-8")
        external = re.findall(r'(?:src|href)\s*=\s*["\']https?://', html, re.I)
        c.check("面板 HTML 无外链引用", not external, external[:3], "[]")
        c.check("面板 HTML 含返回控制台与拓扑编辑器入口",
                'href="/console"' in html and 'href="/editor"' in html,
                "缺少 /console 或 /editor 导航", "存在")
        c.check(f"面板 HTML 内嵌 {EXPECTED_FIELDS} 个字段的 schema",
                f'"fieldCount":{EXPECTED_FIELDS}' in html,
                f"未找到 fieldCount:{EXPECTED_FIELDS}", "存在")

    total = c.passed + c.failed
    print("-" * 60)
    print(f"通过 {c.passed}，失败 {c.failed}（共 {total} 项检查）")
    return 0 if c.failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
