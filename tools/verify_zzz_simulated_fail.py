# -*- coding: utf-8 -*-
"""【临时文件 · 仅用于验证 CI 失败路径，验证完即删】

故意制造一批失败，用来确认：
  · 单批非零退出不会中止整步，后续批次照常跑完；
  · step summary 里能看到本批与其余批次的真实计数；
  · artifact 里包含全部批次的日志。

不是真实用例，不进 main。
"""

from __future__ import annotations

import sys

FAIL = 0
PASS = 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  [OK]   {name}")
    else:
        FAIL += 1
        print(f"  [FAIL] {name}  {detail}")


def main():
    print("\n【ZZZ】CI 失败路径演示（模拟批次）")
    check("模拟通过项 1", True)
    check("模拟通过项 2", True)
    check("模拟失败项：故意不成立", False, "这一条本该失败，用于验证 CI 不会就此中止")
    print("-" * 60)
    print(f"通过 {PASS}，失败 {FAIL}")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
