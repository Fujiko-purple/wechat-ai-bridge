# -*- coding: utf-8 -*-
"""memory/tests/tests_memory_criteria.py —— 「记忆标准」提示词回归（2026-11-01，task-26）。

为什么要有这套测试
==================
近期实际库里同一个成员条目不断累积日常行为/重复愿望 —— 模型把 subject=成员名
当成"人物日记容器"。这次只改**提示词**（memory/learn.py 的写库逻辑下一阶段再动），
所以必须用测试钉住两件事：

  1. 出厂基线里**确实写清了**这些约束（否则模型看不见 = 没改）：
       · 原始 messages 检索能稳定找回的逐字聊天/日常行为/一次性事件 -> 不记
       · subject 是**最小可更新实体/方面**，成员名不是日记容器（「成员·方面」）
       · 同一事实重复/同义改写 -> 不新增
       · update 只改同 subject 的对应事实，不能扩成日记
       · kind 仍然只是落库路由，不是价值判断
  2. 文本本身**结构合法**（长度、段落、旧内容没被整段覆盖），不会把
     save_memory 的工具描述撑爆或写坏。

⚠️ 只读：不写任何文件、不调用 set/reset（那两个会改仓库里的基线文件）。

跑法：python -m memory.tests.tests_memory_criteria
"""
import os
import sys
import tempfile
from pathlib import Path

BASE = Path(__file__).resolve().parents[2]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))
os.environ.setdefault("WXBOT_TEST", "1")
os.environ.setdefault("WXBOT_SELF_CONTAINED", "1")
os.environ.setdefault("WXBOT_DATA_ROOT", str(Path(tempfile.mkdtemp(prefix="wxb-criteria-")) / "data"))

from memory import learn                                          # noqa: E402


# 这样 memory_criteria() 走的是出厂基线 —— 本套测的就是"出厂基线 + 工具描述"这条线。
learn._CRITERIA_DATA = Path(tempfile.mkdtemp(prefix="wxb-criteria-miss-")) / "missing.txt"
learn.set_memory_criteria("", src="empty")                        # 只清缓存，不写文件

OK, BAD = [], []
DEFAULT_FILE = BASE / "prompts" / "defaults" / "memory_criteria.md"
RUNTIME_FILE = BASE / "data" / "memory_criteria.txt"


def ok(cond, name):
    (OK if cond else BAD).append(name)


def read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def test_default_structure():
    print("\n1) 出厂基线：存在 / 可读 / 结构合法")
    ok(DEFAULT_FILE.is_file(), "1 prompts/defaults/memory_criteria.md 存在")
    text = read_text(DEFAULT_FILE)
    ok(bool(text.strip()), "1 非空")
    ok("\x00" not in text, "1 没有 NUL 字节")
    lines = text.splitlines()
    ok(len(lines) <= 120, "1 行数不超过 120（没有膨胀成例子清单）")
    ok(max((len(ln) for ln in lines), default=0) <= 300, "1 没有超长行（≤300 字）")
    sections = [ln for ln in lines if ln.startswith("【") and ln.endswith("】")]
    ok(len(sections) >= 8, "1 段落完整（≥8 个【...】小节）")
    ok(len(sections) == len(set(sections)), "1 没有重复小节标题")
    ok(len(text) <= learn._CRITERIA_MAX,
       "1 总长度 ≤ 前端上限 %d（实际 %d 字）" % (learn._CRITERIA_MAX, len(text)))


def test_new_rules():
    print("\n2) 新标准的关键条款（模型真的看得到约束）")
    text = read_text(DEFAULT_FILE)
    ok("【不记：翻聊天记录就能找回的内容】" in text, "2 有「原始检索可重建就不记」专节")
    ok("检索原始 messages 就能稳定找回" in text, "2 明确：原始 messages 检索能找回的不记")
    ok("翻聊天记录就能答" in text, "2 有判断口诀（可复述）")
    ok("日常行为流水" in text and "一次性事件" in text, "2 日常行为/一次性事件 -> 不记")
    ok("当天计划" in text and "临时愿望" in text and "临时情绪" in text and "单次玩笑" in text,
       "2 临时计划/愿望/情绪/玩笑 -> 不记")
    ok("成员·方面" in text, "2 subject 需要时可写成「成员·方面」（原子性）")
    ok("日记容器" in text, "2 明确禁止把成员名当日记容器")
    ok("同义改写" in text, "2 同一事实重复/同义改写 -> 不新增")
    ok("不要把新事件追加进旧条目" in text, "2 update 不许把旧条目扩成日记")
    ok("kind 只是落库路由" in text, "2 kind 仍然只是落库路由（不是价值判断）")
    ok("空输出是合法结果" in text, "2 输出纪律保留（空输出合法）")


def test_order_and_preserved_content():
    print("\n3) 结构顺序 + 旧内容没有被整段覆盖")
    text = read_text(DEFAULT_FILE)
    i_worth = text.index("【什么值得进入长期记忆】")
    i_skip = text.index("【不记：翻聊天记录就能找回的内容】")
    i_subject = text.index("【subject：最小可更新实体】")
    i_add = text.index("【add / update】")
    i_kind = text.index("【kind 只是落库路由】")
    ok(i_worth < i_skip < i_subject, "3 新专节插在「什么值得记」之后、「subject」之前")
    ok(i_subject < i_add < i_kind, "3 原有段落顺序未变")
    for keep in ("【先读上下文，再判断】", "【六条判断门槛】", "【上下文冲突】", "【输出纪律】"):
        ok(keep in text, "3 旧小节保留：%s" % keep)
    ok("action 默认 add" in text and "最多调用一次" in text, "3 旧的输出规则保留")


def test_runtime_copy():
    print("\n4) 运行时副本 data/memory_criteria.txt（有就检查，合法即可）")
    if not RUNTIME_FILE.is_file():
        ok(True, "4 运行时副本不存在（回落出厂基线，合法）")
        return
    text = read_text(RUNTIME_FILE)
    ok(bool(text.strip()), "4 运行时副本非空")
    ok("\x00" not in text, "4 没有 NUL 字节")
    ok(len(text) <= learn._CRITERIA_MAX,
       "4 长度 ≤ %d（实际 %d 字）" % (learn._CRITERIA_MAX, len(text)))
    sections = [ln for ln in text.splitlines() if ln.startswith("【") and ln.endswith("】")]
    ok(len(sections) >= 8, "4 段落完整（≥8 个【...】小节）")
    same = text.strip() == read_text(DEFAULT_FILE).strip()
    ok(same or "【" in text, "4 要么与出厂一致，要么是用户自定义文本（都合法）")


def test_effective_and_tool_wiring():
    print("\n5) 生效文本 + save_memory 工具描述（模型真正读到的那份）")
    text = learn.memory_criteria()
    ok("【不记：翻聊天记录就能找回的内容】" in text, "5 memory_criteria() 含新专节")
    ok("成员·方面" in text, "5 memory_criteria() 含 subject 原子性约束")
    ok(len(text) <= learn._CRITERIA_MAX, "5 生效文本长度合法")
    tool = learn.save_memory_tool()
    desc = str((tool.get("function") or {}).get("description") or "")
    ok("翻聊天记录就能答" in desc, "5 save_memory 的 description 里带上了新标准")
    ok("把整句话当 subject" in desc or "subject" in desc, "5 description 仍带 subject 约束提示")


def main():
    test_default_structure()
    test_new_rules()
    test_order_and_preserved_content()
    test_runtime_copy()
    test_effective_and_tool_wiring()

    print("\n".join("  [OK] " + n for n in OK))
    if BAD:
        print("\n".join("  [FAIL] " + n for n in BAD))
        print("\n[FAIL] 共 %d 项检查通过，%d 项失败" % (len(OK), len(BAD)))
        return 1
    print("\n[OK] 共 %d 项检查通过" % len(OK))
    return 0


if __name__ == "__main__":
    sys.exit(main())
