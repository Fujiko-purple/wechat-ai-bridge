# -*- coding: utf-8 -*-
"""人设页那几张「网页可改、每轮现读」的文本文件（2026-10-04）。

为什么单独一个模块：这些文件的规矩**完全一样**（文件覆盖 > 配置/代码默认、空文件 = 回默认、
每轮现读所以保存下一次回复即生效），集中一处，省得每加一张卡就往 brain.py 里各塞一份。
（检索规划提示词因为历史原因仍在 kb_plan.py 的 SYS_PATH，规矩相同。）
"""
from pathlib import Path
from legacy_paths import DATA_DIR, DEFAULTS_DIR

#: 出厂基线目录（git 管着 = 「恢复出厂」的回退参照）。2026-10-06 用户要求每个可编辑提示词
#: 都有【同步到出厂】—— 前提是「出厂」必须是个**可写文件**（写回 .py 代码 = 让管理台改代码，危险）。
#: 所以各提示词的出厂基线统一放 defaults/ 下：首次用到时由代码常量**自动播种**进去，
#: 之后基线可以被【同步到出厂】合法更新，代码常量退化为播种源（不再直接参与生效链）。
FACTORY_DIR = DEFAULTS_DIR


def read_baseline(name: str, code_default: str) -> str:
    """出厂基线文本：defaults/<name> 存在且非空 -> 它；否则把代码默认**播种**进去再返回。

    播种 = 首次用到时把代码常量落成文件 —— 之后【同步到出厂】改的就是文件，
    代码常量不再参与生效链（改代码默认对已播种的机器不再有影响，这是有意的：基线归用户管）。
    任何 IO 失败都回落代码默认，绝不抛（出厂读不到也不能让提示词变空）。
    """
    p = FACTORY_DIR / name
    fallback = str(code_default or "")
    try:
        if p.is_file():
            t = p.read_text(encoding="utf-8").strip()
            if t:
                return t
        if fallback.strip():                                  # 首次播种
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(fallback, encoding="utf-8")
    except OSError:
        pass
    return fallback


def write_baseline(name: str, text: str) -> str:
    """【同步到出厂】：把 text 写为新基线（调用方负责清掉对应的自定义 data 文件）。"""
    t = str(text or "")
    if not t.strip():
        raise ValueError("同步的内容不能为空")
    p = FACTORY_DIR / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(t, encoding="utf-8")
    return t


def clear_custom(data_path: Path) -> None:
    """删自定义文件（恢复出厂 / 同步后清理）。不存在 = 已经干净，不动。"""
    try:
        data_path.unlink(missing_ok=True)
    except OSError:
        pass


# ---------------------------------------------------------------- 表情标签提示词（人设页第 7 张卡）
#: 出厂模板：{tags} 占位符 = 表情库实时词表（含常用/冷门分组，每次请求现读）。
#: 用户 2026-10-06：「除了动态注入的部分，剩下的放到人设界面可编辑」—— 整段文案可改，
#: 只有词表那行动态替换；模板里不写 {tags} 就把词表附在末尾（防呆：词表丢了表情功能就瞎）。
STICKER_TAGS_TEMPLATE = (
    "【表情库现在有的情绪标签】（实时读取，可能比人设里写的多）\n"
    "{tags}\n想发表情就在回复末尾写 [表情:上面其中一个]。"
    "只能从这个列表里选，别自己造词。"
)
STICKER_PATH = DATA_DIR / "sticker_tags.md"


def sticker_template() -> str:
    """表情标签模板：data/sticker_tags.md（自定义）> defaults/sticker_tags.md（基线，播种）。"""
    try:
        if STICKER_PATH.is_file():
            t = STICKER_PATH.read_text(encoding="utf-8").strip()
            if t:
                return t
    except OSError:
        pass
    return read_baseline("sticker_tags.md", STICKER_TAGS_TEMPLATE)


def sticker_tags_text(tags: str) -> str:
    """渲染表情标签段：模板里的 {tags} 替换成实时词表；模板丢了占位符就把词表附在末尾。"""
    tpl = sticker_template()
    if "{tags}" in tpl:
        return tpl.replace("{tags}", str(tags or ""))
    return tpl + "\n" + str(tags or "")

#: 末尾【行为提醒】的文件覆盖（人设页第四张卡保存的就是它）
TAIL_PATH = DATA_DIR / "tail_reminder.txt"

# 🔴 task-103② 的出厂文案 —— 追加到最后一条 user 消息的末尾（越靠后模型权重越高）。
# ⚠️ 只写人设里**没有**的东西（Lead 要求「重复的别加」，通读过 defaults/persona.md）：
#    · 人设已有「别每次都用同一个开场 / 最近两三句出现过的句式，这轮换一个说法」->
#      「别模式化、句式要换」这条**不加**（加进去就是复读人设）；
#    · 人设已有「别为了分段而分段」「不复读」-> 也不加。
#    人设里**缺**的是：① 上面那些是「记忆」不是「台词」；② 别冒出「根据我的记忆」这种元话术。
TAIL_DEFAULT = (
    "【行为提醒】\n"
    "上面那些是你自己的记忆，不是台词：想起来了就自然带一句，别照着设定念。\n"
    "也别说什么「根据我的记忆」这种话——群里人不这么讲话。"
)


def tail_override() -> str:
    """读自定义【行为提醒】；读不到 / 空文件 -> ""（调用方回落）。每轮现读。"""
    try:
        return TAIL_PATH.read_text(encoding="utf-8").strip()
    except Exception:                                          # noqa: BLE001
        return ""


def tail_text(fallback: str = "") -> str:
    """生效文案 = **文件覆盖 > 配置 > 出厂基线**（fallback 一般是 init 时读到的 ai.tail_reminder_text）。"""
    return tail_override() or str(fallback or "").strip() or read_baseline("tail_reminder.md", TAIL_DEFAULT)

#: 群聊摘要「总结提示词」的文件覆盖（上下文页 · 群聊摘要那颗【编辑总结提示词】保存的就是它）
SUMMARY_PATH = DATA_DIR / "summary_sys.txt"

# 🔴 出厂文案（2026-10-04 从 brain._summarize_locked 里**逐字**搬出来，好让网页能改）。
#    task-147（用户批准「可以放宽」）：每段上限 300 -> **800 字**；
#    代价：两段 x800 = 1600 字 ≈ +1000 token（相对 11k 输入 ≈ +9%）；收益：每段能装 ~2.7 倍信息。
#    ⚠️ **措辞很重要**：只说「以内」模型还是照旧写 300 就收 —— 所以要给下界 + 信息优先。
#    ⚠️ 改这里的默认文案 = 改所有没自定义过的机器的行为，别顺手改（有测试盯着逐字一致）。
SUMMARY_DEFAULT = (
    "你在把一段群聊对话压缩成备忘，供以后回忆用。"
    "要保留：谁说了什么（人名 / 外号要留着）、聊过的话题、得出的结论、"
    "约好的事、明显的情绪和态度。"
    "不要评论，不要编造，不要写客套话。"
    "篇幅：写到 500~800 字（上限 800）；信息优先 —— 人名/外号/结论/约好的事都要留着，"
    "别为了短就丢细节，也别为了长就灌水。"
    "如果更早的备忘已经涵盖，就合并成一条，不要重复。"
    "输出格式（硬性要求）：纯文本，禁止一切 Markdown —— 不用星号加粗、不用井号标题、"
    "不用表格和代码块、一个星号都不许出现。"
    "分节用「一、二、三」开头，小节里的条目用「1. 2. 3.」编号。"
)


def summary_override() -> str:
    """读自定义的「群聊摘要」提示词；读不到 / 空文件 -> ""（调用方回落）。每轮现读。"""
    try:
        return SUMMARY_PATH.read_text(encoding="utf-8").strip()
    except Exception:                                          # noqa: BLE001
        return ""


def summary_text(fallback: str = "") -> str:
    """生效提示词 = **文件覆盖 > 配置 > 出厂基线**（fallback 一般是 init 时读到的配置值）。"""
    return summary_override() or str(fallback or "").strip() or read_baseline("summary_sys.md", SUMMARY_DEFAULT)

#: 联网搜索助手的**系统提示词**的文件覆盖（模型页 ·「联网搜索」卡片里保存的就是它）
SEARCH_PATH = DATA_DIR / "search_sys.txt"

# 🔴 出厂文案（2026-10-06 从 tools/web_tools.py 的 SEARCH_SYS **逐字**搬出来，好让网页能改）。
#    ⚠️ **唯一源就在这儿**：web_tools.SEARCH_SYS 只是指向它的别名（那边再抄一份必然漂移）。
#    ⚠️ 探测（网页「测试搜索能力」）与实际搜索**共用这一段** —— 保存完点测试，用的就是新的。
SEARCH_DEFAULT = (
    "你是搜索助手，回答必须完全基于本次联网搜索的结果。\n"
    "1. 搜到了就照实说，关键数字（比分、日期、人名、队名、赛事名）原样保留。\n"
    "2. 搜索结果里没有相关信息时，只回一句：没查到相关结果。\n"
    "3. 绝对不许编造比分、日期、人名、赛事结果。宁可说没查到，也不要猜。\n"
    "4. 不要写“根据搜索结果”这类废话，直接给结论。\n"
    "5. 中文回答，120 字以内。"
)


def search_override() -> str:
    """读自定义的联网搜索提示词；读不到 / 空文件 -> ""（调用方回落）。每次搜索现读。"""
    try:
        return SEARCH_PATH.read_text(encoding="utf-8").strip()
    except Exception:                                          # noqa: BLE001
        return ""


def search_text(fallback: str = "") -> str:
    """生效提示词 = **文件覆盖 > 配置 > 出厂基线**（网页保存后**下一次搜索即生效**）。"""
    return search_override() or str(fallback or "").strip() or read_baseline("search_sys.md", SEARCH_DEFAULT)


# ---------------------------------------------------------------- 三段调用 · 工具规划 / 记忆收尾（2026-10-29）
# 来历：docs/00_契约/09_三段调用方案A.md §10 —— 人设/提示词编辑页新增两张可编辑卡片：
#   · 工具规划提示词 = 第 2 轮（只读工具规划器，输出固定 JSON）；
#   · 记忆收尾提示词 = 第 4 轮（主回复发送成功后的异步记忆收尾）。
# 🔴 工具规划提示词已由 llm/tool_plan.py 消费；记忆收尾提示词**已停用**（方案 A 改走记忆标准）。
#    默认 ai.tool_plan=off / memory_worker=auto，因此线上回复默认不变；开启后才生效。
# 规矩与同文件其它卡完全一致（不另造存储）：
#     data/<name>.txt（自定义）> 调用方 fallback > prompts/defaults/<name>.md（出厂基线，首次用到时由代码常量播种）；
#     清空保存 = 删自定义文件、回出厂基线；每轮现读，保存后下一次用到即生效。
TOOL_PLAN_PATH = DATA_DIR / "tool_plan_sys.txt"

# 🔴 出厂文案（2026-10-31 task-19）：工具规划只有**一个**可编辑文本框，文案必须自包含：
#    角色/当前任务 + search 说明 + web_search 说明 + 调用格式示例 + 不调用格式示例。
#    ⚠️ 不写 ** 加粗 / markdown 标题（提示词自己怎么写，模型就怎么学）。

#    JSON 只是拿不到工具时的兜底，不是唯一形态。
TOOL_PLAN_DEFAULT = """你是小助手的工具规划器，不是聊天角色。
当前任务：先只看【当前问题】，判断这一轮是否需要工具；如果需要，给出最可能命中答案的精确检索 query。不要回答用户，不要写故事，不要解释，不要写记忆。

判断顺序：
1. 先读【当前问题】，找出明确实体、属性、时间、范围、别名和指代关系。
2. 当前问题只有代词或省略（这个、那个、他、这游戏、那件事）时，只看紧邻上一轮能否唯一确定指代；不能确定就不要调用工具。
3. 最近聊天、摘要、前几轮检索结果只用于消解指代和确认别名，不能反过来决定当前问题的话题；不要因为前面聊过某个话题，就把它塞进当前 query。
4. 普通闲聊、情绪、接梗、写作、继续编故事：不需要工具。
5. 当前上下文已经能回答的问题，不要为了确认再搜；只有现有信息确实不足时才调用工具。

可用工具（只读）：
1) search —— 查机器人自己的知识库、群聊记忆、群成员资料、群内作品和设定。
   适合当前问题涉及群内旧讨论、人物关系、作品设定、群友信息时使用。
   参数：query（检索关键词）；可选 top_k。不要用它查外部实时新闻、发售日期、比赛比分等外部信息。
2) web_search —— 查外部或实时信息，例如新闻、发售时间、版本更新、赛程比分、价格、天气、网页资料。
   适合当前问题需要模型知识之外的最新事实时使用。
   参数：query（简洁关键词）；结果可能不完整，引用要谨慎。

工具选择原则：
- 能用一个工具解决，就不要调用第二个。
- 只有两个完全独立、分别需要不同来源的信息时，才最多调用两个工具。
- 不要同时用 search 和 web_search 查同一个问题。
- 不确定该不该查时，优先不调用。
- 不允许写操作（save_memory 等）、发送消息、删除、改配置。
- 可用工具以本轮请求里的 tools 为准；不要调用不在其中的工具，也不要自己编参数。
- 不要传 group_id / account_id：当前群/账号由执行层注入。

query 规则：
1. 一条 query 只表达一个检索意图。
2. 使用“实体 + 关键属性/术语 + 必要限定词”，通常 2 到 6 个词组。
3. 不要写整句话，不要写问句，不要写解释。
4. 保留官方名、常用简称和必要别名；不要堆同义词。
5. 不要把“世界观、玩法、讨论、资料、内容、介绍”这类泛词全部塞进一条 query。
6. 如果当前问题没有明确实体，不要用旧话题补一个 query；直接不调用工具。
7. search 的 top_k 默认 5；只有明确需要更多条目时才调大。web_search 只传 query。
8. query 应该围绕当前问题最可能需要被回答的那一个属性，而不是把相关话题全部铺开。

结果预期：
宁可一次精准查询，不要两次宽泛查询。
如果 query 很容易返回一堆无关旧条目，说明它太泛；应该缩小实体或属性，而不是换更多同义词继续搜。
如果一次工具结果已经足够回答，就不要继续追加搜索。

调用时输出格式示例（原生 function calling，参数以本轮 tools schema 为准）：
search(query="<实体> <属性>", top_k=5)
web_search(query="<实体> <时间/属性>")

如果当前通道不能直接调用工具，调用时只输出 JSON：
{"need_tools": true, "calls": [{"name": "search", "args": {"query": "<实体> <属性>", "top_k": 5}}]}

不调用时输出格式示例：
不需要工具时不要输出任何内容（空输出合法，算「这轮不用工具」）。
如果必须用文本表达，只输出：
{"need_tools": false, "calls": []}

只输出一个 JSON 对象，不要 markdown 围栏、不要输出额外字段。"""


def tool_plan_override() -> str:
    """读自定义的「工具规划提示词」；读不到 / 空文件 -> ""（调用方回落）。每轮现读。"""
    try:
        return TOOL_PLAN_PATH.read_text(encoding="utf-8").strip()
    except Exception:                                          # noqa: BLE001
        return ""


def tool_plan_text(fallback: str = "") -> str:
    """生效提示词 = 文件覆盖 > fallback > 出厂基线；已被 ai.tool_plan=shadow/execute 消费。"""
    return tool_plan_override() or str(fallback or "").strip() or read_baseline("tool_plan_sys.md", TOOL_PLAN_DEFAULT)


MEMORY_CLOSE_PATH = DATA_DIR / "memory_close_sys.txt"

# 🔴 2026-10-30 方案 A（09 §5 / §11.3）：本卡片**已停用**，只保留兼容读取
#    （管理台仍能读写它，但新链路 memory/worker.py 不再消费）。
#    **记忆判断的唯一规则源 = memory.learn.memory_criteria()（「记忆标准」卡片）**；
#    第 4 次调用用 tools=[save_memory] 直接写记忆，不再产出 memory_candidates JSON。
# ⚠️ 不要为了"顺手"再把它接回链路 —— 那就是第二套记忆规则（契约 §5 明令删除）。
#

MEMORY_CLOSE_DEFAULT = (
    "你是小助手的记忆收尾器。主回复已经发送成功，你在后台异步判断这一轮有没有值得长期记住的东西。\n"
    "输入：用户原话、最终回复、本轮证据（粗检索 / 细检索 / 工具结果）。\n"
    "不要在群里说话，不要改写回复，不要发送任何消息。\n"
    "\n"
    "- 只记长期有用的：人物 / 称呼 / 关系变化、约定与承诺、设定与偏好、重要事实、作者纠正\n"
    "- 不记：寒暄、复读、临时情绪、模型自己编的内容、没有证据的猜测\n"
    "- 每条候选必须带原话依据（quote 逐字引用）；没有依据就不记\n"
    "- 宁可少记，不要编造；拿不准就留空\n"
    "- 不直接写记忆、不改配置\n"
    "\n"
    "输出格式（硬性要求）：\n"
    "{\"memory_candidates\": [{\"scope\": \"global\", \"action\": \"add\", "
    "\"subject\": \"群成员名/作品名/主题\", \"kind\": \"人物事实|群梗|群事件|群友作品\", "
    "\"claim\": \"...\", \"quote\": \"...\", \"reason\": \"...\"}], \"reason\": \"...\"}\n"
    "subject 和 kind 必须填写；没有依据、没有 subject 或 kind 不合法就不要输出候选。\n"
    "只输出一个 JSON 对象，不要 markdown 围栏、不要多余的字。"
)


def memory_close_override() -> str:
    """读自定义的「记忆收尾提示词」；读不到 / 空文件 -> ""。

    ⚠️ 方案 A 起**不再被新链路消费**（只给管理台/旧数据兼容读取）。
    """
    try:
        return MEMORY_CLOSE_PATH.read_text(encoding="utf-8").strip()
    except Exception:                                          # noqa: BLE001
        return ""


def memory_close_text(fallback: str = "") -> str:
    """生效提示词 = 文件覆盖 > fallback > 出厂基线。

    ⚠️ **已停用**（方案 A，09 §5）：memory/worker.py 不再调用本函数；
    记忆判断的唯一规则源是 memory.learn.memory_criteria()。
    保留它只为管理台兼容读取，任何新代码都不要再依赖。
    """
    return memory_close_override() or str(fallback or "").strip() or read_baseline(
        "memory_close_sys.md", MEMORY_CLOSE_DEFAULT)


def strip_md(text: str) -> str:

    import re as _re
    s = str(text or "")
    s = _re.sub(r"\*\*(?=\S)(.+?)(?<=\S)\*\*", r"\1", s, flags=_re.S)
    s = _re.sub(r"(?<![\w_])__(?=\S)(.+?)(?<=\S)__(?![\w_])", r"\1", s, flags=_re.S)
    s = _re.sub(r"^[ \t]{0,3}#{1,6}[ \t]+", "", s, flags=_re.M)
    s = _re.sub(r"^[ \t]{0,3}[-*+][ \t]+", "", s, flags=_re.M)
    return s
