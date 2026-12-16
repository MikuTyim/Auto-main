#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""start_webui.bat 静态自检（Linux 沙箱不能执行 bat，只能做静态检查）。

覆盖：
  · 文件存在、全部 CRLF（无裸 LF）、文件以 CRLF 结尾；
  · 纯 ASCII（含中文提示的行也必须只有 ASCII，中文靠 \\uXXXX 转义交给 Python 打印）；
  · 没有 chcp 65001，也没有硬编码 24910（端口必须由 --port 同源决定）；
  · 入口路径从 bat 里解析出来并真实存在；
  · goto / call 的每个标签都有定义，标签不重复，没有未使用的死标签；
  · 每个失败分支（失败标签块 / 字面非零退出码）里都有 pause；
  · 前台运行：有 --open、把 %* 透传、不把后端 start 到新窗口；
  · 失败分支用 set "RC=%ERRORLEVEL%" 原样带回退出码；
  · 文件头注释写明「关掉控制台不等于停脚本」。

跑法：python -m tools.verify_start_webui

输出最后一行固定包含「通过 N，失败 N」，供 ci.yml 解析。
双击行为、Ctrl+C 与关窗、--open 在真实默认浏览器里的表现、venv 解释器优先级，
只能在 Windows 真机确认，本脚本不覆盖。
"""

from __future__ import annotations

import codecs
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BAT_PATH = ROOT / "start_webui.bat"

PASS = 0
FAIL = 0

# 失败分支的标签名关键词：命中即要求块内有 pause
FAILURE_LABEL_RE = re.compile(r"(fail|error|missing|no_python)", re.IGNORECASE)
LABEL_RE = re.compile(r"^:([A-Za-z_][\w.-]*)\s*$")
GOTO_RE = re.compile(r"\bgoto\s+:?([A-Za-z_][\w.-]*)\s*$", re.IGNORECASE)
CALL_RE = re.compile(r"\bcall\s+:([A-Za-z_][\w.-]*)", re.IGNORECASE)
RC_LITERAL_RE = re.compile(r'^set\s+"RC=([^"%]+)"\s*$', re.IGNORECASE)


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  [OK]   {name}")
    else:
        FAIL += 1
        print(f"  [FAIL] {name}  {detail}")


def read_bat():
    """按字节读，保留行尾信息；解不出来就返回空串（后续检查全部 FAIL）。"""
    try:
        return BAT_PATH.read_bytes()
    except OSError as exc:
        print(f"  [FAIL] 读取 {BAT_PATH.name} 失败：{exc}")
        return b""


def split_lines(raw):
    """按 CRLF 切分；返回 (行列表, 裸 LF 行数)。"""
    if not raw:
        return [], 0
    text = raw.decode("ascii", errors="replace")
    bare_lf = len(re.findall(r"(?<!\r)\n", text))
    lines = text.split("\r\n")
    if lines and lines[-1] == "":
        lines.pop()
    return lines, bare_lf


def blocks_of(lines):
    """把 bat 切成 {标签: [标签块的行]}；标签块到下一个标签或文件尾为止。"""
    blocks = {}
    current = None
    for line in lines:
        stripped = line.strip()
        match = LABEL_RE.match(stripped)
        if match:
            current = match.group(1).lower()
            blocks[current] = []
            continue
        if current is not None:
            blocks[current].append(stripped)
    return blocks


def parse_escaped_chinese(lines):
    """取出 call :zh 参数里的 \\uXXXX 串，解成真正的中文文本列表。"""
    texts = []
    for line in lines:
        if not re.search(r"\bcall\s+:zh\b", line, re.IGNORECASE):
            continue
        for arg in re.findall(r'"([^"]*\\u[0-9a-fA-F]{4}[^"]*)"', line):
            try:
                texts.append(codecs.decode(arg, "unicode_escape"))
            except UnicodeDecodeError:
                texts.append("")
    return texts


def main():
    print("=" * 62)
    print("start_webui.bat 静态自检（Linux 沙箱不执行 bat）")
    print("=" * 62)

    raw = read_bat()
    check("start_webui.bat 存在于仓库根", bool(raw), f"{BAT_PATH}")
    if not raw:
        print(f"\n通过 {PASS}，失败 {FAIL}")
        return 1

    print("\n【1】编码与行尾")
    check("纯 ASCII（无 >0x7F 字节）", all(byte < 0x80 for byte in raw),
          "出现非 ASCII 字节；中文提示必须写成 \\uXXXX 由 Python 打印")
    check("文件以 CRLF 结尾", raw.endswith(b"\r\n"), f"{raw[-4:]!r}")
    lines, bare_lf = split_lines(raw)
    check("没有裸 LF（全部 CRLF）", bare_lf == 0, f"裸 LF {bare_lf} 行")
    check("没有 chcp（不改控制台代码页）",
          not any(re.match(r"^\s*chcp\b", line, re.IGNORECASE) for line in lines),
          "bat 里出现了 chcp")

    print("\n【2】端口同源")
    check("没有硬编码默认端口 24910",
          not re.search(r"\b24910\b", raw.decode("ascii", errors="replace")),
          "端口必须由后端 --port 决定，bat 不能写死")

    print("\n【3】工作目录与入口")
    check('用 pushd "%~dp0" 切到脚本目录（兼容 UNC）',
          any(line.strip().lower() == 'pushd "%~dp0"' for line in lines),
          "缺少 pushd \"%~dp0\"")
    check("没有 cd /d（UNC 下会失败）",
          not any(re.match(r"^\s*cd\s+/d\b", line, re.IGNORECASE) for line in lines),
          "出现了 cd /d")

    entry = None
    for line in lines:
        match = re.match(r'^set\s+"ENTRY=([^"]+)"', line.strip(), re.IGNORECASE)
        if match:
            entry = match.group(1)
            break
    check("声明了 ENTRY 入口变量", bool(entry), "没有 set \"ENTRY=...\"")
    if entry:
        entry_path = ROOT / entry.replace("\\", "/")
        check("ENTRY 指向的文件真实存在", entry_path.is_file(), f"{entry_path}")

    print("\n【4】标签与跳转")
    labels = [LABEL_RE.match(line.strip()).group(1).lower()
              for line in lines if LABEL_RE.match(line.strip())]
    check("标签不重复", len(labels) == len(set(labels)),
          f"{[name for name in labels if labels.count(name) > 1]}")
    targets = set()
    for line in lines:
        stripped = line.strip()
        goto = GOTO_RE.search(stripped)
        if goto:
            targets.add(goto.group(1).lower())
        for call in CALL_RE.findall(stripped):
            targets.add(call.lower())
    targets.discard("eof")      # goto :eof 是内置写法，不需要定义
    missing = sorted(target for target in targets if target not in set(labels))
    check("每个 goto / call 目标都有对应标签", not missing, f"未定义：{missing}")
    unused = sorted(set(labels) - targets)
    check("没有无人跳转的死标签", not unused, f"未被引用：{unused}")

    print("\n【5】失败分支必须 pause")
    blocks = blocks_of(lines)
    no_pause = []
    for name, body in blocks.items():
        has_pause = any(line.lower() == "pause" for line in body)
        if FAILURE_LABEL_RE.search(name) and not has_pause:
            no_pause.append(name)
        for line in body:
            literal = RC_LITERAL_RE.match(line)
            if literal and literal.group(1) != "0" and not has_pause:
                no_pause.append(f"{name}(RC={literal.group(1)})")
                break
    check("失败分支标签块内都有 pause", not no_pause, f"缺 pause：{no_pause}")

    rc_lines = [index for index, line in enumerate(lines)
                if line.strip().upper().startswith('SET "RC=%ERRORLEVEL%"')]
    check("用 set \"RC=%ERRORLEVEL%\" 原样捕获退出码", bool(rc_lines),
          "没有捕获后端退出码")
    guarded = False
    for index in rc_lines:
        window = [line.strip().lower() for line in lines[index:index + 4]]
        for line in window:
            goto = GOTO_RE.search(line)
            if not goto:
                continue
            body = blocks.get(goto.group(1).lower(), [])
            if any(item.lower() == "pause" for item in body):
                guarded = True
    check("非零退出码会走到带 pause 的分支", guarded,
          "后端非零退出时窗口会直接消失，用户看不到报错")
    check("用 endlocal & exit /b %RC% 带回退出码",
          any("endlocal" in line.lower() and "exit /b %rc%" in line.lower()
              for line in lines),
          "缺少 endlocal & exit /b %RC%")

    print("\n【6】前台运行与 --open")
    launch = [line.strip() for line in lines if '"%PYEXE%"' in line
              and "%ENTRY%" in line and "--open" in line]
    check("调用后端时带 --open", bool(launch), "启动行里没有 --open")
    check("把用户参数 %* 透传给后端", any("%*" in line for line in launch),
          "启动行里没有 %*")
    check("前台运行（不 start 到新窗口）",
          not any(re.match(r"^\s*start\b", line, re.IGNORECASE) for line in lines),
          "出现了 start，后端会被甩到新窗口，关窗与 Ctrl+C 都拿不到")
    check("启动行引用 ENTRY 变量而不是写死路径",
          any("%ENTRY%" in line for line in launch), "启动行没有 %ENTRY%")

    print("\n【7】中文提示与关窗说明")
    texts = parse_escaped_chinese(lines)
    check("存在 \\uXXXX 转义的中文提示", bool(texts), "没有找到 :zh 的中文参数")
    check("中文提示能解码且都是汉字",
          bool(texts) and all(any("\u4e00" <= char <= "\u9fff" for char in text)
                              for text in texts if text),
          f"{texts}")
    check("中文提示全部是 GBK 安全字符",
          all(all(_gbk_safe(char) for char in text) for text in texts if text),
          f"{[text for text in texts if text and not all(_gbk_safe(c) for c in text)]}")
    header = "\n".join(lines[:40]).lower()
    check("文件头说明关窗不等于停脚本",
          "closing this console" in header and "not" in header,
          "文件头缺少「关掉控制台不等于停脚本」的提醒")

    print("\n" + "=" * 62)
    print(f"通过 {PASS}，失败 {FAIL}")
    print("Windows 真机仍需确认：双击是否弹页、Ctrl+C 与关窗行为、"
          "--open 在默认浏览器的表现、venv 解释器优先级。")
    print("=" * 62)
    return 0 if FAIL == 0 else 1


def _gbk_safe(char):
    """GBK 控制台能打印的字符；转义文本里的换行不算字符错误。"""
    try:
        char.encode("gbk")
    except UnicodeEncodeError:
        return False
    return True


if __name__ == "__main__":
    sys.exit(main())
