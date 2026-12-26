# -*- coding: utf-8 -*-
"""上下文预算：单条长消息不应在 300 字就被省略。"""
from __future__ import annotations

import sys
from pathlib import Path

BASE = Path(__file__).resolve().parents[2]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

from retrieval.legacy import retrieve  # noqa: E402


def main():
    text = "长" * 1000
    rendered = retrieve._one_line(text, keep_full=False, full=False)
    assert "系统为省空间省略" not in rendered, "1000 字消息不应被 300 字上限截断"
    assert len(rendered) == 1000, (len(rendered), retrieve._ONE_LINE_MAX)
    print("[OK] 1000 字单条消息不再被省略")
    print("[OK] 共 1 项检查通过")


if __name__ == "__main__":
    main()
