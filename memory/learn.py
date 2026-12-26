# -*- coding: utf-8 -*-


from __future__ import annotations

import json
import logging
import re
import time
from pathlib import Path
from legacy_paths import CONFIG_PATH, DATA_DIR, DEFAULTS_DIR
from typing import Any, Optional

log = logging.getLogger("learn")

__all__ = ["CATEGORY", "KINDS", "MAX_LINES", "MAX_CONTENT_LEN",
           "save_memory_tool", "execute", "stats", "is_sandbox", "kb_scope",
           "set_memory_criteria", "reset_factory_criteria", "memory_criteria",
           "is_low_value"]

# ---------------------------------------------------------------- 常量

CATEGORY = "群友补充"          # 默认桶：路由不中就写这里（加路由前的行为 ✓）
WORK_CATEGORY = "群友作品"
ROUTE_EXCLUDE = (CATEGORY, "群成员", "系统档案", "大事记", "群成员动态", "话题")   # 不参与自动路由的分类 ✗（写进成员名册/档案/动态的不该被自动路由）


KIND_FACT = "人物事实"
KIND_MEME = "群梗"
KIND_EVENT = "群事件"
KIND_WORK = "群友作品"          # 🔴 2026-10-06：作品/小说类（模型想填它但旧白名单只认三类 ✗）
KINDS = (KIND_FACT, KIND_MEME, KIND_EVENT, KIND_WORK)

# 可以淘汰的类别（LRU，最旧的先走）。人物事实**不在**这里 —— 永不淘汰。
_EVICTABLE = (KIND_MEME, KIND_EVENT)

MAX_LINES = 20                 # 每个 subject 的 content 最多 20 行
MAX_CONTENT_LEN = 60           # 单条 content 上限（超出 -> 截断 + 省略号，见 execute 文档）

# ---------------- 同一 title 下的去重策略（task-48 修的漏洞）----------------
# 之前同一个 title 只做**精确**比对，所以同一个梗换个说法就能再追加一条：

#

#     真重复：0.5652 / 0.6136 / 0.7250
#     不同的事：火锅vs奶茶 0.609、火锅vs烧烤 0.667、去深圳vs去广州 0.714、生日5日vs8日 0.875
# 两个区间**直接重叠** —— 单看阈值，必然要么漏、要么误合并。
#

#     真重复 = 整句被重新措辞 -> 改动**散落**在很多处（blocks 6 / 10 / 11）
#     不同的内容 = 只换了几个槽位（谁/何时/做什么）-> 改动**集中在少数几处**（blocks 1~3）
SAME_SUBJECT_FUZZY_THRESHOLD = 0.55   # 相似度下限
# 「纠正」判据（**同一个判据同时用于同 subject 和跨 subject 两条路径**）：
#   改动处数 <= 3 **且** 改动字数 <= 6 -> 判为"只换了个槽位/纠正"，**不合并**

#   火锅/日料     blocks=1 changed=2   -> 纠正（该留；曾经被跨 subject 规则误杀）
#   夜宵面/烧烤   blocks=1 changed=2   -> 纠正（该留）
#   模甲/模乙     blocks=3 changed=9   -> **重复**（现有测试里的真重复；只用 blocks<=3 会漏判）
#   拔罐三条      blocks>=6 changed>=17 -> 重复
_CORRECTION_MAX_BLOCKS = 3            # 改动处数上限
_CORRECTION_MAX_CHARS = 6             # 改动字数上限
# ⚠️ 只对 [群梗]/[群事件] 生效，**[人物事实] 不做同一 title 的模糊去重**：
#    「他生日是3月5日」vs「他生日是3月8日」相似度 0.875、「组员戊下周去深圳」vs「去广州」0.714，
#    这些都是**纠正**，吃掉一条就是灾难（和「事实永不淘汰」同一个道理）。

SAME_SUBJECT_FUZZY_KINDS = (KIND_MEME, KIND_EVENT)

MAX_MEME_LINES = 5             # 同一个 title 下 [群梗] 最多几行（超了换掉最旧的，不无限追加）
SUBJECT_MAX_LEN = 24

# ---------------- subject 归一（task-52 ①，借参照项目的「写之前先找实体」）----------------
# 根因（状态文档踩坑 #32）：**模型不知道记忆里已经有「上道」了** —— 它只被告知了群成员
# 名单，没被告知已存的梗名，所以每次都开一个新主题，同一个梗被记成 3 条。
# 参照项目（Odysseia）的杀招是「稳定外部 ID（discord_id）+ 覆盖式写入」。我们**没有 ID**
# （subject 是模型自由填的文本），所以借它的**顺序**：写之前先在同一 category 内反查已有 title。
#
# 合并判据（**偏保守**：漏合只是多一条、可以事后合并；误合会让人找不到条目，是灾难）：
#   a. 归一化后完全相等
#   b. 去掉尾部「噪音词」后相等（「上道梗」/「上道事件」-> 「上道」）
#   c. 相似度 >= 0.90 **且** 不是 _is_correction（高阈值 + 复用现有纠正保护）
# 反例（必须**不合并**）：同一个名字 + 亲属后缀（"某某" vs "某某媳妇"）——
#   亲属词不是噪音词、相似度也够不到 0.90，两条判据都拦得住。测试里锁着这一条。
_SUBJECT_NOISE_TAIL = ("这个梗", "的梗", "梗", "事件", "相关", "的事", "故事",
                       "来历", "出处", "那事")
_SUBJECT_SAME_THRESHOLD = 0.90

GROUP_SUBJECT = "群"           # 关于整个群的事，subject 填「群」
SOURCE = "learned"

_LINE_RE = re.compile(r"^\[(?P<kind>[^\]]+)\]\s*(?P<text>.*)$")

# ---------------- 日期戳 + 「原值可回溯」（task-102：save_memory 从「只增不改」改成「可修改」）----------------
# 为什么：群里人的现实生活会变（「在找工作」->「已入职」），只增不改会让**旧记录一直压着新事实**。

# 新变化没记，旧记录还在，两条信息互相矛盾。
#
# 行格式（**只保留最近一次旧值，不累积** -> 行长度有界）：
#     [人物事实] （09-25）活动已恢复（原 09-11：活动延期）
#                ↑ 日期戳        ↑ 新值    ↑ 旧值（下次更新时被替换掉，不会越滚越长）
_STAMP_RE = re.compile(r"^[（(]\s*(\d{2}-\d{2})\s*[）)]\s*")
_ORIG_RE = re.compile(r"[（(]\s*原\s*(\d{2}-\d{2})?\s*[：:]\s*(.*?)\s*[）)]\s*$", re.S)


#    我第一版加了「新内容跟要改的那条相似度 < 0.25 就拒绝」，理由是防模型把对的改成错的。

#        「调整活动计划」-> 「已恢复活动」   相似度 **0.00**
#        「他养了一只叫旺财的狗」->「换头像了」 相似度 0.06（这个**该**拒，但没法区分）
#    中文短句里，真正要记的变化几乎都落在 0.0~0.1 —— 任何阈值 > 0 都会把目标场景全部拒掉。
#    -> **改用「不阻止 + 可回溯」**：旧值进括号（能看能改回来）+ 日志留痕。
#       反正 update 只替换**同 subject 同类别**的一行，影响面是有界的。


def _today() -> str:
    """今天的日期戳（MM-DD）。"""
    import time as _t
    return _t.strftime("%m-%d")


def _line_core(line: str) -> str:
    """去掉 [类别] 前缀 + 日期戳 + 「（原 …）」尾巴，只留正文。

    查重/比较一律用它 —— 否则同一条内容换个日期戳就被当成新内容了。
    """
    s = re.sub(r"^\s*\[[^\]]{1,8}\]\s*", "", str(line or ""))
    s = _ORIG_RE.sub("", s)
    s = _STAMP_RE.sub("", s)
    return s.strip()


def _stamp_of(line: str) -> str:
    """取这一行的日期戳（没有就空串）。"""
    m = _STAMP_RE.match(re.sub(r"^\s*\[[^\]]{1,8}\]\s*", "", str(line or "")))
    return m.group(1) if m else ""

# 「这个 subject 不认识」的提醒，同一 subject 只打一次（见 execute）
_warned_subjects: set = set()

# 屏蔽词：色情 / 辱骂 / 隐私（手机号、身份证、住址）。照类脑娘 _BLOCKED_PATTERNS 的思路。
# ⚠️ 顺序有讲究：**更具体的模式必须排在前面**。
#    身份证号（18 位数字）里必然含一段形如 1[3-9]+9位 的子串，
#    手机号规则放前面会把身份证误报成「手机号」—— 拦是拦住了，但理由说错了，
#    模型看到「包含手机号」会去改内容重试，而它本来是身份证，改不掉。
_BLOCKED = (
    (re.compile(r"文爱|色情|涩情|搞黄|ghs|裸聊|约炮|黄图|发情", re.I), "色情/低俗内容"),
    (re.compile(r"傻逼|煞笔|沙比|操你|草你|肏|妈的|妈逼|死妈|nmsl|cnm|滚你|贱人|畜生", re.I), "辱骂内容"),
    (re.compile(r"\d{17}[\dXx]|(?<!\d)\d{15}(?!\d)"), "身份证号"),
    (re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)"), "手机号"),
    (re.compile(r"家庭住址|具体住址|门牌号|住在.{0,6}(小区|号楼|单元|街道|村)|收货地址"), "住址等隐私"),
)

# ---------------------------------------------------------------- 低价值内容闸（2026-10-29）

# 模型判断不可靠，所以执行前再做一道**廉价、可解释**的校验（不调模型、不查库）：
#   空 / 纯标点 / 纯表情 / 占位符（无、null 这类模型偷懒词）/ 纯寒暄 -> 直接拒收。
# ⚠️ 只挡"明显没有信息量"的，**不做语义判断** —— 宁可按老样子写一条，也不误杀真事实
#    （「上道」只有 2 个字、是群梗，必须能过）。
_CASUAL_ONLY = frozenset({
    "你好", "您好", "大家好", "在吗", "在不在", "嗨", "hi", "hello", "早", "早安", "早上好",
    "晚安", "晚上好", "午安", "谢谢", "谢了", "多谢", "辛苦了", "辛苦", "收到", "好的", "好耶",
    "嗯", "嗯嗯", "哦", "哦哦", "啊", "哈", "哈哈", "哈哈哈", "笑死", "笑死我了", "666", "牛",
    "牛的", "厉害", "棒", "可以", "没问题", "没事", "再见", "拜拜", "byebye", "88", "对", "对的",
    "是", "是的", "不是", "行", "行的", "okk", "ok", "？？", "?", "？？？", "...",
})
_PLACEHOLDER_ONLY = frozenset({
    "无", "没有", "空", "暂无", "无内容", "none", "null", "nil", "n/a", "na", "undefined",
    "-", "—", "——", "…", "...",
})
_HAS_TEXT_RE = re.compile(r"[0-9A-Za-z一-鿿]")
_PUNCT = "。！？!?，,、；;：:.~～…—－-·「」『』（）()[]【】<>《》\"'‘’“” 	"


def is_low_value(text: str) -> str:
    """这条内容像不像"值得记的事实"？返回拒绝原因（**空串 = 通过**）。

    稳定短码（记录/测试都认）：empty / no_text / placeholder / casual_chat / too_short。
    """
    t = " ".join(str(text or "").split())
    if not t:
        return "empty"
    core = t.strip(_PUNCT)
    if not core:
        return "no_text"
    if not _HAS_TEXT_RE.search(core):
        return "no_text"
    if core.lower() in _PLACEHOLDER_ONLY:
        return "placeholder"
    if core in _CASUAL_ONLY:
        return "casual_chat"
    if len(core) < 2:
        return "too_short"
    if len(set(core)) == 1 and len(core) >= 3:
        return "no_text"                     # 哈哈哈 / 。。。 / ................
    return ""


# ---------------------------------------------------------------- 配置（sandbox 判定）

_CFG_PATH = CONFIG_PATH
_cfg_cache: dict[str, Any] = {"mtime": None, "sandbox": {}, "labels": {}}


def _load_groups() -> tuple[dict[str, bool], dict[str, str]]:
    """从 config.yaml 读 bot.groups -> ({群ID: sandbox}, {群ID: 标签})，带 mtime 缓存"""
    try:
        mtime = _CFG_PATH.stat().st_mtime
    except OSError:
        return _cfg_cache["sandbox"], _cfg_cache["labels"]
    if _cfg_cache["mtime"] == mtime:
        return _cfg_cache["sandbox"], _cfg_cache["labels"]

    sandbox: dict[str, bool] = {}
    labels: dict[str, str] = {}
    try:
        import yaml
        cfg = yaml.safe_load(_CFG_PATH.read_text(encoding="utf-8")) or {}
        for g in ((cfg.get("bot") or {}).get("groups") or []):
            gid = str(g.get("id") or "").strip()
            if not gid:
                continue
            sandbox[gid] = bool(g.get("sandbox"))
            labels[gid] = str(g.get("label") or "")
    except Exception as e:                                  # pragma: no cover
        log.warning(f"读 config.yaml 的 bot.groups 失败（全部按实验群保守处理）：{e}")
    _cfg_cache.update({"mtime": mtime, "sandbox": sandbox, "labels": labels})
    return sandbox, labels


def is_sandbox(group_id: str) -> bool:

    sandbox, _ = _load_groups()
    gid = str(group_id or "").strip()
    if not gid:
        return False
    return sandbox.get(gid, True)


def kb_scope(group_id: str) -> str:

    gid = str(group_id or "").strip()
    if not gid or is_sandbox(gid):
        return gid if gid else ""
    return ""


# ---------------------------------------------------------------- 工具 schema

# ================================================================ 「该记标准」（task-138）
# 🔴 用户要求（2026-09-26）：【该记】/【不该记】/【频率】/【subject 怎么填】要在**网页上能改**，
#    不用改代码、不用重启。做法**照抄「人设」那套**：
#      · 出厂默认 = defaults/memory_criteria.md（就是原来硬编码的那几段，**一字没改**）
#      · 运行时 = kv['memory_criteria']（webapp 的 PUT 写它）
#      · 空/读不到 -> 回落出厂文件；文件也没了 -> 回落内置常量（绝不让 save_memory 整个挂掉）
#    ⚠️ **行为完全不变**：description = intro + "\n" + criteria，和搬家前**逐字相同**
#       （tests/test_memory_criteria.py 用基线文件逐字比对钉住）。
# 🔴 2026-10-03 修（task-138 隐藏 bug）：**TTL 到期后必须重读 kv**。
#    以前缓存一过期就直接读出厂文件 —— 面板改的只生效 3 秒，之后模型读的**一直是文件**，
#    用户看到的现象就是「在网页上改了没用」。现在的顺序（和「人设」那套一致）：
#        缓存(3 秒) > kv['memory_criteria']（运行时）> 出厂文件 > 内置兜底
#    ⚠️ kv **只在拿到读口时才读**（webapp 启动播种时注入 store.kv_get，见 bind_kv_get）：
#       没注入的调用方（测试 / 离线脚本）行为与搬家前完全一样，也**永远不会去碰生产库**。
_MEMORY_CRITERIA_INTRO = (
    "把一个值得长期记住的信息存进长期记忆。你记住的东西以后会被自动想起来。"
    "⚠️ 若保存结果提示 duplicate /「已经记过了」/ 被拒收：那只说明这条不用入库，不是出错 ——"
    "别重试本工具、也不要因此不说话，照常回应当前这句话。"
    "记忆只收未来仍会有用的稳定信息；翻聊天记录就能找回的日常流水、一次性事件、临时愿望不记。"
    "小说 / 群友作品相关的内容 -> kind 填「群友作品」，subject 里带上作品名（如「云帆纪行」）。"
    "subject 是短而稳定的实体/方面键（人名/作品名/「成员·方面」，≤10 字）；"
    "别把整句话当 subject，也别用一个成员名承载所有日常行为 ✗ 细节写到 content 里。\n"
)
_MEMORY_CRITERIA_KV = "memory_criteria"      # kv 键（网页 PUT / 启动播种写的都是它）
_CRITERIA_FILE = DEFAULTS_DIR / "memory_criteria.md"
# 🔴 2026-10-06：自定义从 kv 迁到文件（用户要求「自定义全落 data/ 下，方便统一管理」；
#    群成员动态提示词同日同改）。出厂基线可被管理台【同步到出厂】更新。
_CRITERIA_DATA = DATA_DIR / "memory_criteria.txt"
_CRITERIA_TTL = 3.0          # 缓存秒数：**3 秒最多读一次库**；webapp 改完还会主动刷新（同进程）
_CRITERIA_MAX = 8000         # 只用于前端给「太长了」提示，**不硬截断**（用户想写多少都行）

# 内置兜底：出厂文件也读不到时用（内容 = 出厂文件那几段，防止"文件被删 -> 工具描述变空"）
_BUILTIN_CRITERIA = (
    "【该记】有人明确说出关于某群成员的新事实（真名、外号、身份、关系、职业、习惯）；"
    "群里新出现的梗或黑话（含含义）；值得纪念的群事件；"
    "**群友的原创作品**（自己写的诗词 / 画 / 文 / 代码等）—— 记**谁写了什么、"
    "什么主题、群里怎么评价**。\n"
    "【频率】每次回复最多调用一次。大多数回复**不需要**调用。"
)

_cache: dict = {"text": "", "ts": 0.0, "src": ""}


def set_memory_criteria(text: str, src: str = "file") -> None:
    """webapp（与机器人**同进程**）改完之后调这个 -> **立刻生效**，不用等 TTL。"""
    _cache.update({"text": str(text or ""), "ts": time.time(), "src": src})


def reset_factory_criteria(text: str) -> None:

    t = str(text or "")
    if not t.strip():
        raise ValueError("同步的内容不能为空")
    _CRITERIA_FILE.parent.mkdir(parents=True, exist_ok=True)
    _CRITERIA_FILE.write_text(t, encoding="utf-8")
    try:
        _CRITERIA_DATA.unlink(missing_ok=True)
    except OSError:
        pass


def memory_criteria() -> str:
    """当前生效的「该记标准」：缓存(3 秒) > data 自定义 > 出厂基线 > 内置兜底。失败一律回落，绝不抛。

    🔴 2026-10-06 起**不走 kv**（用户要求「自定义全落 data/ 下的文件，方便统一管理」）。
    """
    now = time.time()
    # ⚠️ **空文本不算有效缓存** —— 用户把内容清空（PUT 空串）时必须回落到出厂基线，

    if _cache["src"] and _cache["text"].strip() and (now - _cache["ts"]) < _CRITERIA_TTL:
        return _cache["text"]
    # ① 运行时：data/memory_criteria.txt（网页面板改的就是它）。每轮现读，保存下一次回复即生效。
    try:
        if _CRITERIA_DATA.is_file():
            txt = _CRITERIA_DATA.read_text(encoding="utf-8").rstrip("\r\n")
            if txt.strip():
                _cache.update({"text": txt, "ts": now, "src": "file"})
                return txt
    except OSError as e:                                     # noqa: BLE001
        log.warning("读 %s 失败（回落出厂基线）：%s", _CRITERIA_DATA.name, e)
    # ② 出厂基线；③ 基线也没了 -> 内置兜底（绝不让 save_memory 整个挂掉）
    try:
        if _CRITERIA_FILE.is_file():
            txt = _CRITERIA_FILE.read_text(encoding="utf-8").rstrip("\r\n")
            if txt.strip():
                _cache.update({"text": txt, "ts": now, "src": "baseline"})
                return txt
    except OSError as e:                                     # noqa: BLE001
        log.warning("读 memory_criteria.md 失败（回落内置默认）：%s", e)
    _cache.update({"text": _BUILTIN_CRITERIA, "ts": now, "src": "builtin"})
    return _BUILTIN_CRITERIA


def save_memory_tool() -> dict:
    """返回 OpenAI tools 数组里的那一个元素（直接塞进 create(tools=[...])）。

    Lead 的接线方式：
        tools=[save_memory_tool()]
        resp = await client.chat.completions.create(..., tools=tools, tool_choice="auto")
        if resp.choices[0].finish_reason == "tool_calls":
            for tc in resp.choices[0].message.tool_calls:
                if tc.function.name == "save_memory":
                    result = await execute(store, group_id, speaker, tc.function.arguments)
                    # 把 result 作为 role="tool" 的内容喂回去，再要一次最终回复
    """
    return {
        "type": "function",
        "function": {
            "name": "save_memory",


            #    预估影响：现在 knowledge 约 +3 条/天 -> 档位 1 后约 **4~6 条/天**（创作不是天天有），
            #             一个月约 150 条（全库现 800 条）。

            #    ⚠️ **只加这一类**：闲聊 / 推断 / 随口一提 / 已知无变化 / 负面 / 隐私，**一条都没放宽**。
            # 🔴 task-138：文字已搬到 defaults/memory_criteria.md（网页可改）。
            #    这里只负责**拼**：intro + "\n" + 用户当前的标准 —— 与搬家前**逐字相同**。
            "description": (_MEMORY_CRITERIA_INTRO + "\n" + memory_criteria()),
            "parameters": {
                "type": "object",
                "properties": {
                    "subject": {
                        "type": "string",
                        "description": (
                            "关于谁/关于什么：某个人=他的显示名或外号；"
                            "群梗/黑话=**梗名本身**（如「上道」，别填「群」）；"
                            "群事件=能起短名就用短名，实在没有才填「群」；"
                            "群友作品=「作品名·最小实体」（如「云帆纪行·示例人物38」「云帆纪行·境界体系」），"
                            "**别只填作品名** —— 那会让整部作品的角色/设定/章节挤成一条、越滚越长。"
                        ),
                    },
                    "kind": {
                        "type": "string",
                        "enum": list(KINDS),
                        "description": (
                            "记忆类别：人物事实=关于某人的稳定事实（真名/外号/身份/关系/职业）；群友作品=群友的原创作品 / 自己书里的设定（subject = 「作品名·最小实体」，别只填作品名）；"
                            "群梗=群里的梗或黑话；群事件=值得纪念的群事件。"
                        ),
                    },
                    "content": {
                        "type": "string",
                        "description": "一句话说清这条记忆，不超过 60 字。不要写「据说/可能」这类猜测语气。",
                    },
                    "action": {
                        "type": "string",
                        "enum": ["add", "update"],
                        "description": (
                            "add（默认）= 新增一条；"
                            "update = **把同 subject 下已经记过的那一条改掉** —— "
                            "**只在新信息和旧条目冲突/过时时用**（人/事会变：在找工作->已入职、"
                            "活动延期->活动已恢复）。拿不准就用 add。"
                        ),
                    },
                },
                "required": ["subject", "kind", "content"],
                "additionalProperties": False,
            },
        },
    }


# ---------------------------------------------------------------- 内部工具

def _result(success: bool, action: str, message: str, title: str = "") -> dict:
    return {"success": bool(success), "action": action, "message": message, "title": title}


def _parse_arguments(arguments) -> dict:
    """arguments 可能是 JSON 字符串（OpenAI 原样给的）或已解析的 dict。"""
    if isinstance(arguments, dict):
        return arguments
    if arguments is None:
        return {}
    if isinstance(arguments, (bytes, bytearray)):
        arguments = arguments.decode("utf-8", "replace")
    if isinstance(arguments, str):
        text = arguments.strip()
        if not text:
            return {}
        try:
            got = json.loads(text)
        except json.JSONDecodeError as e:
            raise ValueError(f"arguments 不是合法 JSON：{e}") from e
        if isinstance(got, dict):
            return got
        # 有些模型会用 {"arguments": {...}} 包一层
        if isinstance(got, list) and got and isinstance(got[0], dict):
            return got[0]
        raise ValueError("arguments 解析出来不是对象")
    raise ValueError(f"arguments 类型不支持：{type(arguments).__name__}")


def _blocked_reason(text: str) -> Optional[str]:
    for pat, label in _BLOCKED:
        if pat.search(text):
            return label
    return None


def _known_subjects(store, group_id: str) -> set[str]:
    """已知的群成员名字（知识库「群成员」分类的 title + 最近发言的人）。

    只用于打 warning，**不用于拦截** —— 群成员名单会变，硬拦会把新人也挡在外面。
    """
    names: set[str] = {GROUP_SUBJECT, "我", "自己"}
    if store is None:
        return names
    for scope in ("", group_id):
        try:
            for row in (store.kb_list(group_id=scope, category="群成员") or []):
                t = str(row.get("title") or "").strip()
                if t:
                    names.add(t)
        except Exception:
            pass
    if group_id:
        try:
            for m in (store.recent(group_id, 60) or []):
                for key in ("speaker", "sender"):
                    t = str(m.get(key) or "").strip()
                    if t:
                        names.add(t)
        except Exception:
            pass
    return names


def _live_cats(store):
    """动态分类清单（store.kb_categories()）；store 缺失/是桩/报错 -> None（退回静态白名单，绝不影响写入 ✓）。"""
    try:
        return store.kb_categories() if store else None
    except Exception:                                    # noqa: BLE001
        return None


def _route_category(store, kb_group: str, kind: str, subject: str, categories=None) -> str:

    s = str(subject or "")
    live = [c for c in (categories or []) if c and c not in ROUTE_EXCLUDE]


    for pool in ((WORK_CATEGORY, "云帆纪行", "群里的梗"), live):   # 静态白名单 + 动态清单
        for cat in pool:
            if cat and cat in s:
                return cat
    if kind == KIND_WORK:
        return WORK_CATEGORY
    if store is not None and s and WORK_CATEGORY not in s:
        fn = getattr(store, "kb_search", None)
        if callable(fn):
            try:
                for h in (fn(s, limit=5, group_id=kb_group) or []):
                    title = str((h or {}).get("title") or "")
                    c2 = str((h or {}).get("category") or "")
                    # ⚠️ 必须**同一个实体**才跟随（归一后 title 相等）—— 否则无关命中会把分类带偏 ✗
                    if c2 and c2 not in ROUTE_EXCLUDE and _norm_subject(title) == _norm_subject(s):
                        return c2
            except Exception:                                  # noqa: BLE001
                pass
    return CATEGORY


def _find_row(store, kb_group: str, subject: str, category: str = CATEGORY) -> Optional[dict]:

    if store is None:
        return None
    for row in (store.kb_list(group_id=kb_group, category=category,
                              enabled_only=False) or []):
        if str(row.get("group_id") or "") == kb_group and \
                str(row.get("title") or "").strip() == subject:
            return row
    return None


def _norm_subject(s: str) -> str:
    """subject 比较用的归一化：去空白（含全角空格）和常见标点。"""
    t = re.sub(r"[\s\u3000]+", "", str(s or ""))
    return t.strip("。！？!?，,、；;：:·・「」『』（）()[]【】<>《》\"'‘’“”")


def _strip_subject_noise(s: str) -> str:
    """去掉尾部的「噪音词」。「上道梗」-> 「上道」；「上道」原样返回。

    ⚠️ 只在剩下的部分 >= 2 个字时才剥（避免把「事件」本身剥成空串）。
    """
    for suf in _SUBJECT_NOISE_TAIL:
        if len(s) > len(suf) and s.endswith(suf) and len(s) - len(suf) >= 2:
            return s[: -len(suf)]
    return s


def _same_subject(a: str, b: str) -> bool:
    """两个 subject 是不是**同一个实体**（保守判据，见常量区的注释）。

    三条判据按代价从低到高：相等 -> 去噪音词后相等 -> 高阈值相似度 + 纠正保护。
    """
    import difflib

    x, y = _norm_subject(a), _norm_subject(b)
    if not x or not y:
        return False
    if x == y:
        return True
    # 只从**一侧**剥噪音词，剥完必须**正好等于另一侧**。

    #    看着该相等，但「归一测试梗」自己也会被剥掉尾巴 —— 于是永远比不出相等。
    if _strip_subject_noise(y) == x or _strip_subject_noise(x) == y:
        return True
    ratio = difflib.SequenceMatcher(None, x, y).ratio()
    # 高阈值 + 纠正保护：只差一两个字的**不同实体**（改了个槽位）不合并
    return ratio >= _SUBJECT_SAME_THRESHOLD and not _is_correction(x, y)


def _normalize_subject(store, kb_group: str, subject: str, category: str = CATEGORY) -> str:

    if store is None or not subject:
        return subject
    fn = getattr(store, "kb_search", None)
    if not callable(fn):
        return subject
    cands: list[str] = []
    try:
        # kb_search 按**全库**相关度取前 N，所以拿到之后必须再按 category + 作用域过滤

        for h in (fn(subject, limit=20, group_id=kb_group) or []):
            if not isinstance(h, dict):
                continue
            if str(h.get("category") or "") != category:
                continue
            if str(h.get("group_id") or "") != kb_group:
                continue
            t = str(h.get("title") or "").strip()
            if t and t not in cands:
                cands.append(t)
    except Exception as e:  # noqa: BLE001
        log.debug("subject 归一：kb_search 失败（继续走分类兜底）：%s", e)
    try:
        # 兜底：kb_search 的前 20 可能被**别的分类**的同词条目挤满（它搜的是全库），

        for row in (store.kb_list(group_id=kb_group, category=category,
                                  enabled_only=False) or []):
            if str(row.get("group_id") or "") != kb_group:
                continue
            t = str(row.get("title") or "").strip()
            if t and t not in cands:
                cands.append(t)
    except Exception as e:  # noqa: BLE001
        log.debug("subject 归一：分类扫描失败：%s", e)
    for t in cands:
        if t == subject:
            continue
        if _same_subject(t, subject):
            log.info(f"subject 归一：{subject!r} -> {t!r}（复用已有标题，不再新建）")
            return t
    return subject


def _split_lines(content: str) -> list[str]:
    return [ln.strip() for ln in str(content or "").splitlines() if ln.strip()]


def _kind_of(line: str) -> str:
    m = _LINE_RE.match(line)
    return m.group("kind").strip() if m else ""


def _norm_line(line: str) -> str:
    """比较用的归一化：去掉 [类别] 前缀 + **日期戳 + （原 …）**，再去掉首尾标点差异。

    ⚠️ task-102 起必须剥日期戳：否则「（09-25）XXX」和「（09-26）XXX」会被当成两条。
    """
    return re.sub(r"\s+", "", _line_core(line)).strip("。！？!?，,、；;：:")


def _similar_line_exists(store, kb_group: str, line: str, kind: str, subject: str,
                         threshold: float = 0.75, category: str = CATEGORY) -> Optional[tuple]:

    import difflib

    if store is None or not line:
        return None
    want = _norm_line(line)
    if len(want) < 8:          # 太短的不比（「对8」这种短词容易误判）
        return None
    try:
        rows = store.kb_list(group_id=kb_group, category=category, enabled_only=False) or []
    except Exception:
        return None
    best = None
    for row in rows:
        if str(row.get("group_id") or "") != kb_group:
            continue
        row_subject = str(row.get("title") or "").strip()
        if row_subject == subject:      # ← 同一个 subject 内不查（要允许追加/纠正）
            continue
        for ln in _split_lines(row.get("content")):
            if kind and _kind_of(ln) != kind:
                continue
            have = _norm_line(ln)
            if len(have) < 8:
                continue
            ratio = difflib.SequenceMatcher(None, want, have).ratio()
            if ratio < threshold:
                continue
            if _is_correction(want, have):
                # 只换了几个字 -> 是另一件事（或纠正），不是重复，别吃
                log.debug(f"跨 subject 相似度 {ratio:.2f} 但只是局部改动，判为不同内容，保留：{ln[:24]}")
                continue
            if best is None or ratio > best[0]:
                best = (ratio, row_subject or "(空)", ln)
    return (best[1], best[2]) if best else None


def _edit_shape(a: str, b: str) -> tuple[int, int]:
    """两段文本差**几处**、总共改了多少字。

    用来区分「换种说法」和「换了内容」：
        拔罐三条重复：blocks 6 / 10 / 11     <- 整句重新措辞，改动散落
        火锅vs奶茶/烧烤、深圳vs广州、生日5vs8：blocks 1~3   <- 只换几个槽位
    """
    import difflib

    blocks = changed = 0
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, a, b).get_opcodes():
        if tag == "equal":
            continue
        blocks += 1
        changed += max(i2 - i1, j2 - j1)
    return blocks, changed


def _is_correction(a: str, b: str) -> bool:
    """这两行是不是「只换了几个槽位」（=纠正 / 另一件事），而不是「换种说法说同一件事」？

    是纠正就必须**两条都留** —— 吃掉一条等于把用户后来纠正过的信息又改回错的。
    （人物事实靠这条兜底；梗/事件靠它避免把两件相似的事合并。）
    """
    blocks, changed = _edit_shape(a, b)
    return blocks <= _CORRECTION_MAX_BLOCKS and changed <= _CORRECTION_MAX_CHARS


def _similar_in_same_subject(lines: list, line: str, kind: str,
                             threshold: float = SAME_SUBJECT_FUZZY_THRESHOLD
                             ) -> Optional[tuple]:

    import difflib

    if not line or kind not in SAME_SUBJECT_FUZZY_KINDS:
        return None
    want = _norm_line(line)
    if len(want) < 8:          # 太短的不比（「对8」这种短词容易误判）
        return None
    best = None
    for ln in lines:
        if _kind_of(ln) != kind:          # 只跟**同类别**的行比
            continue
        have = _norm_line(ln)
        if len(have) < 8 or have == want:
            continue
        ratio = difflib.SequenceMatcher(None, want, have).ratio()
        if ratio < threshold:
            continue
        if _is_correction(want, have):
            # 只换了几个字 -> 更像「换了内容/纠正」而不是「换了说法」，两条都留
            log.debug(f"相似度 {ratio:.2f} 但只是局部改动，判为不同内容，保留：{ln[:24]}")
            continue
        if best is None or ratio > best[0]:
            best = (ratio, ln)
    return best


def _find_line_anywhere(store, kb_group: str, line: str, category: str = CATEGORY) -> str:

    if store is None or not line:
        return ""
    want = _norm_line(line)
    if not want:
        return ""
    try:
        rows = store.kb_list(group_id=kb_group, category=category, enabled_only=False) or []
    except Exception:
        return ""
    for row in rows:
        if str(row.get("group_id") or "") != kb_group:
            continue
        for ln in _split_lines(row.get("content")):
            if _norm_line(ln) == want:
                return str(row.get("title") or "").strip() or "(空)"
    return ""


def _render(kind: str, text: str, stamp: str = "") -> str:
    """渲染一行。**带日期戳**（task-102）—— 这样下次 update 能知道「旧值是什么时候的」。"""
    return f"[{kind}] （{stamp or _today()}）{text}"


def _render_update(kind: str, new_text: str, old_stamp: str, old_core: str) -> str:
    """更新后的行：**（今天）新值（原 旧日期：旧值）**。

    ⚠️ old_core 必须是**已剥掉上一轮「（原 …）」的正文** —— 这样连续更新时旧括号被替换，
       行不会越滚越长（这是「不累积」的关键）。
    """
    return f"[{kind}] （{_today()}）{new_text}（原 {old_stamp or '…'}：{old_core}）"


def _tags_of(lines: list[str]) -> str:
    seen: list[str] = []
    for ln in lines:
        k = _kind_of(ln)
        if k and k not in seen:
            seen.append(k)
    return ",".join(seen)


def _truncate(text: str) -> tuple[str, bool]:
    """超长截断。返回 (文本, 是否截断过)。

    选择「截断」而不是「拒绝」：记忆是有价值的信息，60 字超一点就整条丢掉太浪费；
    截断时补一个省略号，读到的人知道它被切过（不装成完整句子）。
    ⚠️ 屏蔽词校验在截断**之前**做 —— 否则把手机号截断成 11 位数字的前半截反而可能绕过检测。
    """
    if len(text) <= MAX_CONTENT_LEN:
        return text, False
    return text[: MAX_CONTENT_LEN - 1] + "…", True


def _do_update(store, kb_group: str, subject: str, kind: str, content: str,
               lines: list, title: str, request_id: str = "", model: str = "",
               source_text: str = "",
               category: str = CATEGORY) -> Optional[dict]:

    import difflib

    cands = [ln for ln in lines if _kind_of(ln) == kind]
    if not cands:
        return None                      # 没有同类旧条目 -> 交给新增路径

    new_core = _line_core(_render(kind, content))
    # 要改哪一条：同类别里**最像**的那条（多条同类时别改错行）

    #    理由见常量区那段注释（「调整活动计划」-> 「已恢复活动」相似度 0.00）。
    best = max(cands, key=lambda ln: difflib.SequenceMatcher(
        None, new_core, _line_core(ln)).ratio())
    old_core = _line_core(best)

    if old_core == new_core:
        return _result(True, "duplicate", f"内容和原来一样，不用更新：{best}", title)

    old_stamp = _stamp_of(best)
    new_line = _render_update(kind, content, old_stamp, old_core)
    lines[lines.index(best)] = new_line          # ★ 替换，不 append -> 不累积
    try:
        store.kb_upsert(category, subject, "\n".join(lines), group_id=kb_group, actor="bot",
                        tags=_tags_of(lines), source=SOURCE,
                        request_id=request_id, model=model, source_text=source_text)
    except Exception as e:
        log.error(f"更新记忆失败：{e}", exc_info=True)
        return _result(False, "rejected", f"更新失败：{e}", title)
    log.info(f"🔄 更新记忆：{old_core[:30]} -> {content[:30]}（subject={subject!r}）")
    scope_note = "全局" if kb_group == "" else f"仅 {kb_group}"
    return _result(True, "updated", f"已更新：{new_line}｜作用域：{scope_note}", title)


# ---------------------------------------------------------------- 执行

async def execute(store, group_id: str, speaker: str, arguments,
                  request_id: str = "", model: str = "",
                  source_text: str = "") -> dict:      # 2026-10-05：可追溯

    title = ""
    try:
        args = _parse_arguments(arguments)
    except ValueError as e:
        return _result(False, "rejected", f"参数解析失败：{e}")

    subject = str(args.get("subject") or "").strip()
    kind = str(args.get("kind") or "").strip()
    content = str(args.get("content") or "").strip()
    # task-102：action = add（默认，向后兼容）/ update（把冲突或过时的那条改掉）
    action = str(args.get("action") or "add").strip().lower()
    if action not in ("add", "update"):
        action = "add"
    title = subject[:SUBJECT_MAX_LEN] if subject else ""

    if not subject:
        return _result(False, "rejected", "缺少 subject：不知道这条记忆是关于谁的")
    if len(subject) > SUBJECT_MAX_LEN:
        return _result(False, "rejected",
                       f"subject 太长（{len(subject)}>{SUBJECT_MAX_LEN}）：请填群成员名或外号", title)
    if kind not in KINDS:
        return _result(False, "rejected",
                       f"kind 必须是 {'/'.join(KINDS)} 之一，收到 {kind!r}", title)
    if not content:
        return _result(False, "rejected", "缺少 content：不知道要记什么", title)

    # 🔴 2026-10-29：空/占位/纯寒暄直接拒收（正常闲聊不该往库里写「哈哈哈」「无」）
    low = is_low_value(content)
    if low:
        log.info(f"拒绝记录（{low}）：subject={subject!r} content={content[:30]!r}")
        return _result(False, "rejected",
                       f"这条不像值得长期记的事实（{low}），不记：{content[:20]}", title)

    bad = _blocked_reason(content)
    if bad:
        log.info(f"拒绝记录（{bad}）：subject={subject!r} content={content[:30]!r}")
        return _result(False, "rejected", f"这条包含{bad}，不予记录", title)

    content, cut = _truncate(content)
    line = _render(kind, content)

    if store is None:
        return _result(False, "rejected", "没有 store，记忆存不下来", title)

    kb_group = kb_scope(group_id)          # 先算作用域，warning 里要带上它去重

    # 否则模型换个说法写同一个梗还会刷一条「未知 subject」的假 warning。
    category = _route_category(store, kb_group, kind, subject, categories=_live_cats(store))
    subject = _normalize_subject(store, kb_group, subject, category)
    title = subject[:SUBJECT_MAX_LEN]

    known = _known_subjects(store, group_id)
    if subject not in known:
        # 同一个 subject 只提醒一次（进程内）：每次回复都刷同一条 warning 会把日志淹掉，
        # 淹掉之后真出问题就没人看得见了。首次仍然如实 warning。
        key = (kb_group, subject)
        if key not in _warned_subjects:
            _warned_subjects.add(key)
            log.warning(f"subject {subject!r} 不在已知群成员里（可能是外号/新人/写错），"
                        f"仍然写入 —— 群成员名单会变，不能硬拦")

    row = _find_row(store, kb_group, subject, category)
    lines = _split_lines(row.get("content")) if row else []

    want_norm = _norm_line(line)
    for _ln in lines:
        if _norm_line(_ln) == want_norm:
            return _result(True, "duplicate", f"已经记过了：{_ln}", title)

    # task-102：update = 把同 subject 同类别里**最像**的那条改掉（不是新增）
    if action == "update":
        upd = _do_update(store, kb_group, subject, kind, content, lines, title, request_id, model,
                         source_text=source_text, category=category)
        if upd is not None:
            return upd
        # 没有同类旧条目 -> 退化成新增（在 notes 里说明）
        log.info(f"update 请求但没有可改的同类旧条目，改成新增：{subject!r} / {kind}")

    # 跨 subject 查重：同一个梗可能在别的 subject 下已经记过了

    other = _find_line_anywhere(store, kb_group, line, category=category)
    if other and other != subject:
        log.info(f"跨 subject 去重：{subject!r} 下的「{line}」已存在于 {other!r}，跳过")
        return _result(True, "duplicate", f"已经记过了（在「{other}」下）：{line}", title)

    # 模糊查重：措辞不同但说的是同一件事。

    #    「上道出自25年挑杯AG对hero，一诺戈娅四杀…」
    #    「上道：出自25年挑杯AG对Hero，一诺戈娅四杀被堵泉水…」
    #    文字不同，精确比对拦不住，所以按相似度再查一遍（同类别内比）。
    near = _similar_line_exists(store, kb_group, line, kind, subject, category=category)
    if near:
        keep_subject, keep_line = near
        log.info(f"🔁 已有类似记录，跳过：{content[:24]}（跟 {keep_subject!r} 下的已有内容太像）")
        return _result(True, "duplicate",
                       f"这条跟「{keep_subject}」里已有的几乎一样，没重复记：{keep_line}", title)

    # 同一个 title 下的模糊去重（task-48 修的漏洞）：
    # 之前这里只做**精确**比对，所以同一个梗换个说法就能再追加一条 ——

    near_same = _similar_in_same_subject(lines, line, kind)
    if near_same:
        ratio, keep_line = near_same
        log.info(f"🔁 已有类似记录，跳过：{content[:24]}"
                 f"（同一 title 下已有「{keep_line[:24]}」，相似度 {ratio:.2f}）")
        return _result(True, "duplicate",
                       f"这个已经记过了（跟已有的一条相似度 {ratio:.0%}）：{keep_line}", title)

    # 同一个 title 下 [群梗] 行数上限：到顶就换掉**最旧的那条梗**，不无限追加
    capped = ""
    if kind == KIND_MEME:
        meme_idx = [i for i, ln in enumerate(lines) if _kind_of(ln) == KIND_MEME]
        if len(meme_idx) >= MAX_MEME_LINES:
            capped = lines.pop(meme_idx[0])
            log.info(f"{subject} 的 [群梗] 已到上限（{MAX_MEME_LINES} 行），"
                     f"换掉最旧一条：{capped[:30]}")

    evicted = ""
    if len(lines) >= MAX_LINES:
        victims = [i for i, ln in enumerate(lines) if _kind_of(ln) in _EVICTABLE]
        if not victims:
            facts = sum(1 for ln in lines if _kind_of(ln) == KIND_FACT)
            msg = (f"{subject} 的记忆已经满 {MAX_LINES} 行，而且全是[人物事实]，"
                   f"事实永不淘汰 —— 这条没能记下来（{facts} 条事实原样保留）")
            log.warning(msg)
            return _result(False, "rejected", msg, title)
        evicted = lines.pop(victims[0])          # 最旧的 [群梗]/[群事件] 先走
        log.info(f"{subject} 记忆已满，淘汰最旧一条：{evicted}")

    lines.append(line)
    payload = "\n".join(lines)
    tags = _tags_of(lines)

    try:
        store.kb_upsert(category, subject, payload, group_id=kb_group, actor="bot",
                        tags=tags, source=SOURCE,
                        request_id=request_id, model=model, source_text=source_text)
    except Exception as e:
        log.error(f"写入记忆失败：{e}", exc_info=True)
        return _result(False, "rejected", f"写入失败：{e}", title)

    scope_note = "全局" if kb_group == "" else f"仅 {kb_group}"
    notes = []
    if capped:
        notes.append(f"已换掉最旧的群梗：{capped}")
    if evicted:
        notes.append(f"已淘汰最旧的：{evicted}")
    if cut:
        notes.append("原文超过 60 字，已截断")
    extra = ("（" + "；".join(notes) + "）") if notes else ""
    return _result(True, "added",
                   f"记下了：{line}{extra}｜作用域：{scope_note}", title)


# ---------------------------------------------------------------- 统计

def stats(store, group_id: str = "") -> dict:
    """{"subjects","facts","notes"} —— subjects=几条 knowledge；facts=[人物事实] 条数；
    notes=总行数（**所有 learned 分类** ✓ 路由后不止默认桶）；group_id 同 store.kb_list（""=全局）。"""
    out = {"subjects": 0, "facts": 0, "notes": 0}
    if store is None:
        return out
    try:
        # 🔴 2026-10-06：跨所有 learned 分类（路由后不止默认桶 ✓）
        _cats = set(store.kb_categories([group_id] if group_id else None) or []) | {CATEGORY}
        rows = [r for _c in sorted(_cats)
                for r in (store.kb_list(group_id=group_id, category=_c, enabled_only=False) or [])
                if str(r.get("source") or "") == SOURCE]
    except Exception as e:
        log.warning(f"stats 读知识库失败：{e}")
        return out
    facts = notes = 0
    for r in rows:
        for ln in _split_lines(r.get("content")):
            notes += 1
            if _kind_of(ln) == KIND_FACT:
                facts += 1
    return {"subjects": len(rows), "facts": facts, "notes": notes}
