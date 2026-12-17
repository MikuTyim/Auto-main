#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Web UI 配置面板的 Playwright 离线交互自检。

覆盖：
  · file:// 离线加载，断言不发起任何非 file:// 请求（含控制后端轮询）；
  · 314 张字段卡 / 36 个分组 / 6 个只读字段 / 36 个属性色卡；
  · 开关、数字、区间、区域、Buff 列表等控件；
  · 可编辑 / 已修改 / 启动时读取 / 需重启 / 有风险 / 只读筛选与搜索；
  · 默认值与当前值、单项/全部重置、越界校验禁止导出；
  · YAML 片段与逐项 Diff、localStorage 草稿恢复；
  · 底部状态栏的字段数、可编辑数、已改动、校验错误、导出可用性同步。

跑法：
    python -m tools.verify_webui_panel
    python -m tools.verify_webui_panel --artifacts ci-logs/webui-panel \
        --summary ci-logs/webui-panel-summary.md

失败时截图写入 --artifacts 目录，退出码非 0；没有 Playwright 或 Chromium 时
明确报错并退出 2，不会把“跳过”当成通过。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import traceback
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_HTML = ROOT / "webui" / "config_panel.html"
DEFAULT_ARTIFACTS = ROOT / "ci-logs" / "webui-panel"
VIEWPORT = {"width": 1600, "height": 1000}
# 与 tools/gen_config_webui.py 生成物保持同步：字段总数 / 可编辑数（非 locked 且非 readonly）
# / 启动时读取数（apply.mode=hot）/ 需重启数（apply.mode=restart）。
# 通用类别映射新增的 4 个类名键（PLAYER/OTHER_PLAYER/IGNORED/MONSTER_CLASS_NAMES）
# 是只读列表展示，字段数 271→275、hot 188→196、restart 79→74。
# 规划层新增 5 个 NAV_* 键（失败惩罚/禁用边 sidecar），字段数 275→280、
# 可编辑 247→252、hot 196→201。
# 第一步闭环新增 7 个键（步骤执行器/走廊修正 + 4 个 POSE_*），字段数 280→287、
# 可编辑 252→259、hot 201→208（全部按调用时读取归类）。
# 主循环定位滤波新增 8 个 POSE_FILTER_* 键（开关/Q/门限/外推/平滑/急停两参数/
# 瞬移阈值），字段数 287→295、可编辑 259→267、restart 74→82。
# 2026-12-17 方案 A 键位外置：controller 的 KEY_ATTACK/KEY_HEAL/KEY_JUMP/
# KEY_LEFT/KEY_MP/KEY_RIGHT 改为运行时 cfg.KEY_* 读取（原为 import 绑定），
# 6 个字段由 restart 转 hot：hot 208→214、restart 82→76，字段/可编辑不变。
# 位置感知寻路新增 6 个 NAV_* 键 + 小地图原图判图新增 6 个 MAP_* 键（均按调用时
# 读取归类为 hot）：字段数 295→307、可编辑 267→279、hot 214→226、restart 76 不变。
# 阶段 B 运行时接线再新增 7 个 NAV_* 键（平台拓扑分组按 restart 归类）：
# 字段数 307→314、可编辑 279→286、hot 226 不变、restart 76→83。
EXPECTED_FIELDS = 314
EXPECTED_EDITABLE = 286
EXPECTED_HOT = 226
EXPECTED_RESTART = 83


def _safe_name(name: str, limit: int = 60) -> str:
    return re.sub(r"[\\/:*?\"<>|\s]+", "_", name).strip("_")[:limit] or "check"


def _fmt(value: Any, limit: int = 400) -> str:
    if isinstance(value, (list, tuple, dict)):
        try:
            text = json.dumps(value, ensure_ascii=False, default=str)
        except Exception:                                        # noqa: BLE001
            text = repr(value)
    else:
        text = str(value)
    text = text.replace("\n", "\\n")
    return text if len(text) <= limit else text[:limit] + "…"


class Checker:
    def __init__(self, page, artifacts: Path):
        self.page = page
        self.artifacts = artifacts
        self.passed = 0
        self.failed = 0
        self.results: list[dict[str, Any]] = []
        self.screenshots: list[str] = []

    def check(self, name: str, cond: Any, actual: Any = "", expected: Any = "") -> bool:
        ok = bool(cond)
        record = {
            "name": name,
            "ok": ok,
            "actual": _fmt(actual) if not ok else "",
            "expected": _fmt(expected) if not ok else "",
        }
        self.results.append(record)
        if ok:
            self.passed += 1
            print(f"  [OK]   {name}")
            return True
        self.failed += 1
        print(f"  [FAIL] {name}")
        if expected != "":
            print(f"         期望: {_fmt(expected)}")
        print(f"         实际: {_fmt(actual)}")
        self._screenshot(name)
        return False

    def _screenshot(self, name: str) -> None:
        try:
            self.artifacts.mkdir(parents=True, exist_ok=True)
            path = self.artifacts / f"fail-{self.failed:02d}-{_safe_name(name)}.png"
            self.page.screenshot(path=str(path), full_page=True)
            self.screenshots.append(str(path))
            print(f"         截图: {path}")
        except Exception as exc:                                 # noqa: BLE001
            print(f"         截图失败: {exc}")

    def save_results(self, duration: float, fatal: str | None = None) -> None:
        self.artifacts.mkdir(parents=True, exist_ok=True)
        payload = {
            "html": str(DEFAULT_HTML),
            "total": self.passed + self.failed,
            "passed": self.passed,
            "failed": self.failed,
            "duration_sec": round(duration, 3),
            "fatal": fatal,
            "checks": self.results,
            "screenshots": self.screenshots,
        }
        (self.artifacts / "results.json").write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    def write_summary(self, path: Path, duration: float) -> None:
        total = self.passed + self.failed
        status = "通过" if self.failed == 0 else "失败"
        lines = [
            "## Web UI 面板交互自检（Playwright + Chromium）",
            "",
            "| 指标 | 数值 |",
            "| --- | ---: |",
            f"| 通过 | {self.passed} |",
            f"| 失败 | {self.failed} |",
            f"| 合计 | {total} |",
            f"| 耗时 | {duration:.1f}s |",
            f"| 结论 | **{status}** |",
        ]
        if self.failed:
            lines += [
                "",
                "### 失败用例",
                "",
                "| 用例 | 实际值 |",
                "| --- | --- |",
            ]
            for item in self.results:
                if not item["ok"]:
                    lines.append(f"| {item['name']} | `{item['actual']}` |")
            if self.screenshots:
                lines += ["", "失败截图已随 artifact 上传。"]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _launch(pw):
    kwargs = {
        "headless": True,
        "args": ["--disable-dev-shm-usage"],
    }
    # 本地调试可复用系统 Chrome；CI 默认使用 playwright install chromium 的浏览器。
    executable = os.environ.get("WEBUI_CHROMIUM_EXECUTABLE")
    if executable:
        kwargs["executable_path"] = executable
    return pw.chromium.launch(**kwargs)


def run(args) -> int:
    try:
        from playwright.sync_api import Error as PlaywrightError
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("[FAIL] 未安装 playwright。CI 请先执行：python -m pip install playwright", file=sys.stderr)
        return 2

    html = args.html.resolve()
    if not html.exists():
        print(f"[FAIL] 找不到面板文件：{html}", file=sys.stderr)
        return 2

    start = time.monotonic()
    checker: Checker | None = None
    fatal: str | None = None
    request_urls: list[str] = []

    try:
        with sync_playwright() as pw:
            try:
                browser = _launch(pw)
            except PlaywrightError as exc:
                print(f"[FAIL] Chromium 启动失败：{exc}", file=sys.stderr)
                return 2

            context = browser.new_context(viewport=VIEWPORT, offline=True)
            context.on("request", lambda req: request_urls.append(req.url))
            page = context.new_page()
            page.set_default_timeout(10000)
            checker = Checker(page, args.artifacts)

            try:
                page.goto(html.as_uri(), wait_until="load")
                page.wait_for_selector(".field")
                # 控制后端轮询间隔是 2s；等一个周期，确保离线时没有任何延迟请求。
                page.wait_for_timeout(2300)

                # ── 结构与离线 ─────────────────────────────────────
                fields = page.locator(".field").count()
                checker.check(f"渲染 {EXPECTED_FIELDS} 个字段卡片", fields == EXPECTED_FIELDS,
                              fields, EXPECTED_FIELDS)

                groups = page.locator(".group").count()
                navs = page.locator("[data-nav]").count()
                # 目录头的分组计数与图例文案必须跟数据/语义一致，不能再留“15 GROUPS”“可热更新”这类假标签。
                nav_sub = page.locator("#dexGroupCount").inner_text().strip()
                legend = page.locator(".legend").inner_text()
                checker.check("36 个分组与导航", groups == 36 and navs == 36,
                              f"group={groups} nav={navs}", "group=36 nav=36")
                checker.check("目录计数与图例文案同步",
                              nav_sub == "36 GROUPS" and "可热更新" not in legend,
                              f"sub={nav_sub!r} legend_has_hot={'可热更新' in legend}",
                              "sub='36 GROUPS' 且图例无「可热更新」")

                locked = page.locator(".badge.lock").count()
                checker.check("6 个只读字段带锁标记", locked == 6, locked, 6)

                unnamed = page.evaluate(
                    "[...document.querySelectorAll('.fname')].filter(e=>!e.textContent.trim()).length")
                checker.check("所有字段都有中文名", unnamed == 0, unnamed, 0)

                type_tags = page.locator(".navItem .typeTag").count()
                type_kinds = page.evaluate(
                    "new Set([...document.querySelectorAll('.navItem .typeTag')].map(e=>e.textContent)).size")
                checker.check("36 个分组都有属性色卡", type_tags == 36 and type_kinds >= 14,
                              f"tags={type_tags} kinds={type_kinds}", "tags=36 kinds>=14")

                chrome = page.evaluate(
                    "!!(document.querySelector('.app-window') && document.querySelector('.topbar') "
                    "&& document.querySelector('.statusbar'))")
                checker.check("应用窗口三件套齐全", chrome, chrome, True)

                ball = page.locator(".brandBall").count()
                checker.check("标题栏精灵球为内联 SVG", ball == 1, ball, 1)

                external = page.locator("script[src],link[href],img[src]").count()
                checker.check("无外部图片/脚本/CDN 引用", external == 0, external, 0)

                non_file = [url for url in request_urls if not url.startswith("file:")]
                checker.check("离线加载不发起任何非 file:// 请求", not non_file,
                              non_file[:5], "[]")

                sb_total = page.locator("#sbTotal").inner_text().strip()
                sb_editable = page.locator("#sbEditable").inner_text().strip()
                sb_modified = page.locator("#sbModified").inner_text().strip()
                sb_errors = page.locator("#sbErrors").inner_text().strip()
                sb_export = page.locator("#sbExport").inner_text().strip()
                checker.check(
                    "状态栏初始汇总正确",
                    (sb_total, sb_editable, sb_modified, sb_errors)
                    == (str(EXPECTED_FIELDS), str(EXPECTED_EDITABLE), "0", "0")
                    and "可用" in sb_export,
                    f"{sb_total}/{sb_editable}/{sb_modified}/{sb_errors}/{sb_export}",
                    f"{EXPECTED_FIELDS}/{EXPECTED_EDITABLE}/0/0/可用",
                )

                box = page.locator(".statusbar").bounding_box()
                visible = bool(box) and 0 <= box["y"] and box["y"] + box["height"] <= VIEWPORT["height"] + 1
                checker.check("首屏状态栏在视口内", visible, box, "状态栏完整可见")

                # ── 改值 / 默认值 / 状态栏 ─────────────────────────
                field = "#f-ATTACK_RADIUS"
                page.fill(f'{field} input[data-part="v"]', "300")
                modified = page.evaluate(
                    f"document.querySelector('{field}').classList.contains('modified')")
                badge_display = page.eval_on_selector(
                    f"{field} .badge.modified", "el => getComputedStyle(el).display")
                checker.check("改值后标记已修改", modified and badge_display != "none",
                              f"modified={modified} badge={badge_display}", "modified=True badge!=none")

                default_text = page.locator(f"{field} .fdef b").inner_text().strip()
                current_text = page.locator(f"{field} .fcur b").inner_text().strip()
                checker.check("同时显示默认值与当前值",
                              default_text == "250" and current_text == "300",
                              f"{default_text} -> {current_text}", "250 -> 300")

                sb_modified = page.locator("#sbModified").inner_text().strip()
                sb_export = page.locator("#sbExport").inner_text().strip()
                checker.check("状态栏实时更新已改动",
                              sb_modified == "1" and "可用" in sb_export and "1 项改动" in sb_export,
                              f"{sb_modified} / {sb_export}", "1 / 可用 · 1 项改动")

                yaml_text = page.evaluate("buildYaml()")
                checker.check("导出 YAML 含改动", "ATTACK_RADIUS: 300" in yaml_text,
                              yaml_text[:300], "包含 ATTACK_RADIUS: 300")

                page.eval_on_selector(
                    field, "el => el.scrollIntoView({block:'center', behavior:'instant'})")
                page.wait_for_timeout(100)
                box = page.locator(".statusbar").bounding_box()
                visible = bool(box) and box["y"] + box["height"] <= VIEWPORT["height"] + 1
                checker.check("滚动内容时状态栏仍可见", visible, box, "状态栏完整可见")

                # ── 单项重置 ───────────────────────────────────────
                page.click(f'{field} [data-act="reset"]')
                reset_cur = page.locator(f"{field} .fcur b").inner_text().strip()
                reset_modified = page.evaluate(
                    f"document.querySelector('{field}').classList.contains('modified')")
                sb_modified = page.locator("#sbModified").inner_text().strip()
                yaml_text = page.evaluate("buildYaml()")
                checker.check("单项重置恢复默认",
                              reset_cur == "250" and not reset_modified and sb_modified == "0",
                              f"{reset_cur} modified={reset_modified} sb={sb_modified}",
                              "250 modified=False sb=0")
                checker.check("重置后导出不含该键", "ATTACK_RADIUS:" not in yaml_text,
                              yaml_text[:200], "不包含 ATTACK_RADIUS:")

                # ── 开关 / 区间 / 区域 / Buff ───────────────────────
                page.eval_on_selector(
                    "#f-ALLOW_BELOW_LAYER_TARGET input[type=checkbox]",
                    "el => { el.checked = true; el.dispatchEvent(new Event('change', {bubbles: true})); }",
                )
                switch_label = page.locator("#f-ALLOW_BELOW_LAYER_TARGET .switchLabel").inner_text().strip()
                yaml_text = page.evaluate("buildYaml()")
                checker.check("精灵球开关可修改并导出",
                              switch_label == "开启" and "ALLOW_BELOW_LAYER_TARGET: true" in yaml_text,
                              f"{switch_label} / {yaml_text[:120]}", "开启 / true")

                page.fill('#f-KEY_HOLD_SEC input[data-part="lo"]', "0.06")
                yaml_text = page.evaluate("buildYaml()")
                checker.check("双数值区间导出数组",
                              "KEY_HOLD_SEC: [0.06, 0.085]" in yaml_text,
                              next((ln for ln in yaml_text.splitlines() if ln.startswith("KEY_HOLD_SEC")), ""),
                              "KEY_HOLD_SEC: [0.06, 0.085]")

                page.fill('#f-HP_BAR_REGION input[data-part="x"]', "504")
                region_cur = page.locator("#f-HP_BAR_REGION .fcur b").inner_text().strip()
                yaml_text = page.evaluate("buildYaml()")
                checker.check("四元区域可修改并导出",
                              "x 504" in region_cur and "HP_BAR_REGION:\n  x: 504" in yaml_text,
                              f"{region_cur} / {yaml_text[:160]}", "x 504 / yaml x: 504")

                buff_rows_before = page.locator("#f-BUFF_SKILLS .buffRow").count()
                page.click('#f-BUFF_SKILLS [data-act="addBuff"]')
                buff_rows_after = page.locator("#f-BUFF_SKILLS .buffRow").count()
                yaml_text = page.evaluate("buildYaml()")
                checker.check("Buff 列表可新增并导出",
                              buff_rows_after == buff_rows_before + 1
                              and "BUFF_SKILLS:\n  - key:" in yaml_text,
                              f"{buff_rows_before}->{buff_rows_after} / {yaml_text[:120]}",
                              "行数 +1 且导出 block list")

                diff_text = page.evaluate("buildDiff()")
                checker.check("复杂值 Diff 可读",
                              "[object Object]" not in diff_text and "BUFF_SKILLS: [" in diff_text,
                              diff_text[:300], "包含 BUFF_SKILLS: [")

                page.click('#f-BUFF_SKILLS [data-act="delBuff"]')
                buff_rows_now = page.locator("#f-BUFF_SKILLS .buffRow").count()
                checker.check("Buff 行可删除", buff_rows_now == buff_rows_before,
                              f"{buff_rows_before}->{buff_rows_now}", buff_rows_before)

                # ── 越界校验 / 状态栏导出状态 ───────────────────────
                page.fill('#f-IMGSZ input[data-part="v"]', "99999")
                invalid = page.evaluate(
                    "document.querySelector('#f-IMGSZ').classList.contains('invalid')")
                err_text = page.locator("#f-IMGSZ .ferr").inner_text().strip()
                checker.check("越界值显示校验错误",
                              invalid and "不能大于" in err_text, f"{invalid} / {err_text}",
                              "invalid=True 且提示不能大于")

                sb_errors = page.locator("#sbErrors").inner_text().strip()
                sb_export = page.locator("#sbExport").inner_text().strip()
                sb_class = page.eval_on_selector("#sbExport", "el => el.className")
                checker.check("状态栏显示错误数且导出不可用",
                              sb_errors == "1" and "不可用" in sb_export and sb_class == "bad",
                              f"{sb_errors} / {sb_export} / {sb_class}", "1 / 不可用 / bad")

                export_disabled = page.is_disabled("#btnExport")
                checker.check("校验失败时禁用导出按钮", export_disabled, export_disabled, True)

                page.fill('#f-IMGSZ input[data-part="v"]', "640")
                sb_errors = page.locator("#sbErrors").inner_text().strip()
                sb_export = page.locator("#sbExport").inner_text().strip()
                export_disabled = page.is_disabled("#btnExport")
                checker.check("修正后恢复可导出",
                              not export_disabled and sb_errors == "0" and "可用" in sb_export,
                              f"{export_disabled} / {sb_errors} / {sb_export}", "False / 0 / 可用")

                # ── 搜索 / 筛选 ─────────────────────────────────────
                page.fill("#search", "梯子")
                shown = page.locator(".field").count()
                empty_hidden = page.eval_on_selector(
                    "#emptySearch", "el => el.classList.contains('hidden')")
                hint = page.locator("#filterHint").inner_text().strip()
                checker.check("搜索「梯子」命中字段", shown > 0 and empty_hidden,
                              f"shown={shown} empty_hidden={empty_hidden} {hint}", "shown>0")
                page.fill("#search", "")

                page.click('[data-chip="editable"]')
                editable_shown = page.locator(".field").count()
                page.click('[data-chip="locked"]')
                locked_shown = page.locator(".field").count()
                page.click('[data-chip="hot"]')
                hot_shown = page.locator(".field").count()
                page.click('[data-chip="restart"]')
                restart_shown = page.locator(".field").count()
                page.click('[data-chip="risk"]')
                risk_shown = page.locator(".field").count()
                page.click('[data-chip="all"]')
                checker.check(f"可编辑筛选 {EXPECTED_EDITABLE} 项",
                              editable_shown == EXPECTED_EDITABLE,
                              editable_shown, EXPECTED_EDITABLE)
                checker.check("只读筛选 6 项", locked_shown == 6, locked_shown, 6)
                checker.check(f"启动时读取筛选 {EXPECTED_HOT} 项",
                              hot_shown == EXPECTED_HOT, hot_shown, EXPECTED_HOT)
                checker.check(f"需重启筛选 {EXPECTED_RESTART} 项",
                              restart_shown == EXPECTED_RESTART,
                              restart_shown, EXPECTED_RESTART)
                checker.check("有风险筛选大于 0 项", risk_shown > 0, risk_shown, ">0")

                # ── 导出弹窗 / Diff ─────────────────────────────────
                page.click("#btnExport")
                modal_open = page.eval_on_selector(
                    "#modal", "el => el.classList.contains('open')")
                modal_len = len(page.locator("#modalBody").inner_text().strip())
                checker.check("导出弹窗打开且有内容", modal_open and modal_len > 40,
                              f"open={modal_open} len={modal_len}", "open=True len>40")

                page.click('[data-tab="diff"]')
                diff_text = page.locator("#modalBody").inner_text()
                checker.check("Diff 标签显示逐项差异",
                              "- KEY_HOLD_SEC:" in diff_text and "+ KEY_HOLD_SEC:" in diff_text,
                              diff_text[:300], "包含 KEY_HOLD_SEC 的 -/+ 行")
                page.click("#btnClose")

                # ── 全部重置 / 草稿恢复 ─────────────────────────────
                page.evaluate("window.confirm = () => true")
                page.click('[data-act="resetAll"]')
                reset_modified = page.locator(".field.modified").count()
                sb_modified = page.locator("#sbModified").inner_text().strip()
                yaml_text = page.evaluate("buildYaml()")
                checker.check("全部重置清空改动与状态栏",
                              reset_modified == 0 and sb_modified == "0"
                              and "KEY_HOLD_SEC:" not in yaml_text,
                              f"{reset_modified} / {sb_modified} / {yaml_text[:120]}",
                              "0 / 0 / 无 KEY_HOLD_SEC")

                page.fill('#f-MAX_FPS input[data-part="v"]', "120")
                page.reload(wait_until="load")
                page.wait_for_selector(".field")
                restored_val = page.input_value('#f-MAX_FPS input[data-part="v"]')
                restored_modified = page.evaluate(
                    "document.querySelector('#f-MAX_FPS').classList.contains('modified')")
                sb_modified = page.locator("#sbModified").inner_text().strip()
                checker.check("刷新后恢复本地草稿",
                              restored_val == "120" and restored_modified and sb_modified == "1",
                              f"{restored_val} modified={restored_modified} sb={sb_modified}",
                              "120 modified=True sb=1")

            except Exception as exc:                             # noqa: BLE001
                fatal = f"{type(exc).__name__}: {exc}"
                traceback.print_exc()
                checker.check("脚本执行未抛异常", False, fatal, "无异常")
                checker._screenshot("fatal")

            duration = time.monotonic() - start
            checker.save_results(duration, fatal)
            if args.summary:
                checker.write_summary(args.summary, duration)

            if checker.failed:
                print(f"\n通过 {checker.passed}，失败 {checker.failed}，"
                      f"跳过 0，待验证 0（{duration:.1f}s）")
                print(f"失败详情见 {args.artifacts / 'results.json'}")
                return 1
            print(f"\n通过 {checker.passed}，失败 {checker.failed}，"
                  f"跳过 0，待验证 0（{duration:.1f}s）")
            return 0

    except Exception as exc:                                     # noqa: BLE001
        traceback.print_exc()
        print(f"[FAIL] 自检异常退出：{type(exc).__name__}: {exc}", file=sys.stderr)
        if checker is not None:
            checker.save_results(time.monotonic() - start, str(exc))
        return 2


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Web UI 配置面板离线交互自检")
    parser.add_argument("--html", type=Path, default=DEFAULT_HTML,
                        help="面板 HTML 路径（默认 webui/config_panel.html）")
    parser.add_argument("--artifacts", type=Path, default=DEFAULT_ARTIFACTS,
                        help="失败截图/results.json 输出目录")
    parser.add_argument("--summary", type=Path, default=None,
                        help="Markdown 汇总文件（CI 写入 step summary 用）")
    return run(parser.parse_args(argv))


if __name__ == "__main__":
    sys.exit(main())
