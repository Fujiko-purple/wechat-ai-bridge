# -*- coding: utf-8 -*-
"""llm/tool_protocol.py 的文本协议解析测试。"""
import logging
import os
import sys

BASE = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

from llm.tool_protocol import extract_text_tools, parse_memory_marker

OK, BAD = [], []


def check(cond, name):
    (OK if cond else BAD).append(name)


class Logger:
    def __init__(self):
        self.warnings = []

    def warning(self, msg, *args):
        self.warnings.append((msg, args))


def main():
    clean, calls = extract_text_tools('前文\n[tool] {"name":"kb","args":{"q":"x"}}\n后文')
    check(clean == "前文\n\n后文", "tool 标记被剥掉并压空行")
    check(calls == [{"name": "kb", "args": {"q": "x"}}], "tool 调用被解析")

    clean, calls = extract_text_tools('无标记')
    check(clean == "无标记" and calls == [], "无标记原样返回")

    logger = Logger()
    clean, calls = extract_text_tools('坏\n[tool] {bad json}', logger)
    check(clean == "坏" and calls == [], "坏 JSON 丢弃")
    check(bool(logger.warnings), "坏 JSON 写 warning")

    payload = '{"title":"x","content":"y"}'
    clean, got = parse_memory_marker('答\n[记住] ' + payload + '\n')
    check(clean == "答", "记住标记被剥掉")
    check(got == payload, "记住 payload 解析")

    clean, got = parse_memory_marker('无标记')
    check(clean == "无标记" and got is None, "无记住标记原样返回")

    logger = Logger()
    clean, got = parse_memory_marker('答\n[记住] {bad}\n', logger)
    check(clean == "答" and got is None, "坏记住 JSON 剥标记不执行")
    check(bool(logger.warnings), "坏记住 JSON 写 warning")

    if BAD:
        print("[FAIL] %d/%d 项失败" % (len(BAD), len(OK) + len(BAD)))
        for n in BAD:
            print("  -", n)
        return 1
    print("[OK] 共 %d 项检查通过" % len(OK))
    return 0


if __name__ == "__main__":
    sys.exit(main())
