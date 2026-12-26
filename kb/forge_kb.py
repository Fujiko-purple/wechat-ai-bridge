# -*- coding: utf-8 -*-

from __future__ import annotations

import asyncio
import logging
import os
import re
import time
from legacy_paths import CONFIG_PATH

try:                                        # 包内相对（tests 走 from kb import forge_kb）
    from . import taxonomy
except ImportError:                         # 顶层直跑（老脚本 from forge_kb import ...）
    import taxonomy                          # type: ignore[no-redef]

log = logging.getLogger("forge_kb")

CAT = "群友作品"
GID = ""
# 🔴 审计（本轮中4）：这**只是兜底**——落库截断上限正常跟 config.yaml 的
#    forge_kb.max_chars 走（_max_content()）。原来是硬编码 4000，配置写 8000，

MAX_CONTENT = 4000

NOISE = {
    "评价一下", "评价", "这个", "那个", "逐句解析", "解析", "帮我", "看看", "看下", "谢谢",
    "在吗", "在不在", "你好", "哈哈", "测试", "试试", "一下", "给我", "写个", "来一个",
    "小助手", "作者甲", "怎么回事", "什么水平", "如何", "怎么样", "你说呢", "点评",
    # 🔴 task-150：他自己贴诗时会先写「内容如下：」这种引导语（不是篇名）-> 当噪声处理，

    "内容如下", "如下", "内容", "原文如下",
}
_URL_RE = re.compile(r"^\s*(https?://|www\.)\S+\s*$", re.I)
_XML_RE = re.compile(r"^\s*(<\?xml|<msg>|<appmsg|<sysmsg|<emoji)", re.I)
_TASKS: set = set()
_CFG_CACHE: dict = {"mtime": -1.0, "cfg": {}}

# ---------------------------------------------------------------- 💓 心跳（可观测性）
# 🔴 为什么加（2026-10-01）：forge 上线以来**一次都没成功过**却没人发现 —— 根因是
#    「**没触发**」和「**已经死了**」在数据上长得一模一样：跳过只打 log.debug，
#    而生产日志是 INFO 级 -> 你一行都看不到。用户问「自动炼库正常吗」时只能靠翻代码。
#
# ⭐ 做法：**纯内存**的窗口计数器。攒够 _HEARTBEAT_N 条消息、或过了 _HEARTBEAT_SEC 秒，
#    才吐**一条** INFO，长这样：
#      💓 炼库心跳：本轮扫 37 条 · 跳过 37 条（太短(12<250)×35、XML/卡片/转发×2）· 炼成 0 条
#
# ⚠️ 三条硬约束（改这里时别破坏）：
#    ① **零 DB 写入** —— schedule() 是**每条消息**都调的，往 kv 写会放大到热路径；
#       所以只记内存。（「真炼成了几条」仍由 kv 的 forge:stat:ok/err 记账，那是给网页看的）
#    ② **绝不抛** —— 心跳自己挂了也**不许**影响炼库（下面每处都整段 try）
#    ③ 不造第二套真相源 —— 这里只报「本轮扫了多少/跳了多少/为什么跳」，**不重复记成败**
_HEARTBEAT_N = 50            # 攒够这么多条就报一次
_HEARTBEAT_SEC = 300.0       # 或者过这么久也报一次（哪个先到算哪个）
_hb = {"scanned": 0, "skipped": 0, "why": {}, "hits": 0, "fails": 0, "t0": 0.0, "last_hit": "",
       "last_line": "", "last_line_ts": 0.0}     # 最后吐出的那行心跳（管理台要显示原文）
_BOOT_TS = time.time()      # 进程启动时刻 —— 管理台靠它区分「刚起来还没消息」和「根本没上线」


def _hb_tick(ok: bool, why: str = "") -> None:
    """记一条扫描结果，到点就吐心跳。**绝不抛**（被 schedule 的 try 罩着也要自己兜住）。"""
    try:
        _hb["scanned"] += 1
        if ok:
            pass
        else:
            _hb["skipped"] += 1

            #    （太短(12<250) / 太短(13<250)…）会把 top3 摊薄到只解释 58%~78%，
            #    50 条里显示成「太短(1<250)×1、太短(2<250)×1、太短(3<250)×1」，等于没解释。
            k = re.sub(r"\d+", "N", str(why or "未说明"))[:24]
            _hb["why"][k] = _hb["why"].get(k, 0) + 1
        heartbeat()
    except BaseException:                                      # noqa: BLE001
        # ⚠️ 这里**故意吞 BaseException**（连 KeyboardInterrupt 一起）—— 独立验证指出：
        #    _hb_tick 在 schedule() 的 try **里面**、且在 create_task **之前**，
        #    一旦它逃逸，schedule 会被上层 except 吃掉并 return -> **这条消息永远不被炼**
        #    （正好是心跳想治的那个病）。指标函数不值得冒这个险。
        pass


def heartbeat(force: bool = False) -> str:
    """到点就吐一条 INFO 并清窗口；返回那行（没到点返回空串）。**绝不抛**。"""
    try:
        now = time.time()
        if not _hb["t0"]:
            _hb["t0"] = now
        if _hb["scanned"] == 0 and not force:
            return ""                       # 一条都没扫过就别刷屏（群里没人说话时不该每分钟来一行）
        due = (force
               or _hb["scanned"] >= _HEARTBEAT_N
               or (now - _hb["t0"]) >= _HEARTBEAT_SEC)
        if not due:
            return ""
        top = sorted(_hb["why"].items(), key=lambda x: -x[1])[:3]
        why_s = "、".join("%s×%d" % (k, v) for k, v in top) or "无"
        extra = (" · 上次炼成：" + _hb["last_hit"]) if _hb["last_hit"] else ""

        #    「扫 50 条 · 跳过 40 条 · 炼成 0 条」，**一个失败字都没有** ——
        #    那跟它想治的「没触发 vs 已死长得一样」是同一个病。
        fail_s = (" · ⚠️失败 %d 条" % _hb["fails"]) if _hb.get("fails") else ""
        line = ("💓 炼库心跳：本轮扫 %d 条 · 跳过 %d 条（%s）· 炼成 %d 条%s%s"
                % (_hb["scanned"], _hb["skipped"], why_s, _hb["hits"], fail_s, extra))
        # ⚠️ 先记「吐了什么」再 log：管理台要显示原文（下面 _hb.update 只清窗口，不动这两个键）
        _hb["last_line"] = line
        _hb["last_line_ts"] = now
        log.info(line)
        _hb.update({"scanned": 0, "skipped": 0, "why": {}, "hits": 0, "fails": 0, "t0": now})
        return line
    except BaseException:                                      # noqa: BLE001
        return ""                  # 同上：指标函数绝不允许逃逸


def startup_line(cfg=None, store=None) -> str:

    try:
        # 🔴 2026-10-01（日志审计发现）：kv 里**根本没有** forge:stat:* 这两个键 —— 于是管理台的
        #    「累计炼成 0 条」有两种解释：① 真没炼过 ② 压根没记账（同一个 0，两件事）。
        #    ⭐ 启动时把键补成 0（**只在缺键时写一次**，不是热路径），让「0」只剩一种解释。
        if store is not None:
            try:
                for _k in ("ok", "err"):
                    if store.kv_get("forge:stat:" + _k) is None:
                        store.kv_set("forge:stat:" + _k, "0")
            except BaseException:                                  # noqa: BLE001
                pass
        acc = ""
        if store is not None:                    # 累计成败是 kv 账（forge 自己写的），有 store 才读得到
            try:
                acc = " · " + stat_line(store)
            except BaseException:                                  # noqa: BLE001
                acc = ""
        if enabled(cfg):
            line = ("💓 炼库心跳已就绪：攒 %d 条 或 %.0f 分钟吐一行 INFO%s"
                    % (_HEARTBEAT_N, _HEARTBEAT_SEC / 60.0, acc))
        else:
            line = ("💓 炼库心跳：forge_kb.enabled=false —— 机器人一条都不炼"
                    "（心跳也不会吐）%s" % acc)
        log.info(line)
        return line
    except BaseException:                                          # noqa: BLE001
        return ""


def snapshot() -> dict:
    """给管理台看的**内存快照**（2026-10-01）。**绝不抛**。

    ⚠️ 三条约束（改这里时别破坏）：
       ① **零 DB 写入** —— schedule() 是每条消息都调的热路径，这里绝不能落盘；
       ② **不造第二份真相** —— 窗口计数**只有**这份模块内存；管理台和机器人**同一个进程**，
          直接读即可，所以连 kv 都不用写（网页只是转发，不缓存）；
       ③ 读状态不该把接口弄挂 —— 整段兜 BaseException。
    """
    try:
        now = time.time()
        t0 = _hb["t0"] or 0.0
        return {
            "enabled": enabled(None),
            "scanned": _hb["scanned"], "skipped": _hb["skipped"],
            "hits": _hb["hits"], "fails": _hb.get("fails", 0),
            "why": dict(_hb["why"]),
            "window_n": _HEARTBEAT_N, "window_sec": _HEARTBEAT_SEC,
            "since": t0,                                  # 本窗口从哪一刻开始（0 = 重启后还没扫到消息）
            "since_ago": (now - t0) if t0 else None,
            "due_in": max(0.0, _HEARTBEAT_SEC - (now - t0)) if t0 else None,
            "last_line": _hb.get("last_line", ""),
            "last_line_ts": _hb.get("last_line_ts", 0.0),
            "last_hit": _hb.get("last_hit", ""),
            "boot_ts": _BOOT_TS, "now": now,
        }
    except BaseException:                                          # noqa: BLE001
        return {}


def _sect(cfg) -> dict:
    # 兼容两种传法：① 只传「forge_kb 那一段」 ② 传整份 config（里面有 forge_kb 键）
    #   ⭐ 推荐 ①（调用点一眼看出传的是哪段；本模块不必知道 config 的整体形状）
    if isinstance(cfg, dict):
        if any(k in cfg for k in ("enabled", "min_chars", "max_chars")):
            return dict(cfg)
        if isinstance(cfg.get("forge_kb"), dict):
            return dict(cfg["forge_kb"])
    try:
        p = str(CONFIG_PATH)
        mt = os.path.getmtime(p)
        if _CFG_CACHE["mtime"] != mt:
            import yaml
            with open(p, encoding="utf-8") as fh:
                _CFG_CACHE["cfg"] = ((yaml.safe_load(fh) or {}).get("forge_kb") or {})
            _CFG_CACHE["mtime"] = mt
        return dict(_CFG_CACHE["cfg"] or {})
    except Exception as e:                                     # noqa: BLE001
        log.warning("读 forge_kb 配置失败（用默认 true）：%s", e)
        return {}


def enabled(cfg=None) -> bool:
    return bool(_sect(cfg).get("enabled", True))


def _limits(cfg=None) -> tuple:
    c = _sect(cfg)
    try:
        lo = int(c.get("min_chars", 250))
    except (TypeError, ValueError):
        lo = 250
    try:
        hi = int(c.get("max_chars", MAX_CONTENT))    # 🔴 2026-10-06：与 _max_content 的兜底同源（原来 8000 vs 4000 两个值 ✗）
    except (TypeError, ValueError):
        hi = 8000
    return lo, hi


def _max_content(cfg=None) -> int:
    """落库正文的截断上限：**跟 config 的 forge_kb.max_chars 走**，没配才回落到 4000。

    🔴 审计（本轮中4）：配置允许 8000、代码硬截 4000 —— 6089 字的作品落库只剩 4000，
    而 eligible() 还说"合格"，"能炼"和"落库"自相矛盾。现在两条用同一条线。
    """
    c = _sect(cfg)
    try:
        hi = int(c.get("max_chars"))
    except (TypeError, ValueError):
        return MAX_CONTENT
    return hi if hi > 0 else MAX_CONTENT


def _clip(text: str, cap: int) -> str:
    """超上限才截断，而且**必须记日志**（静默丢内容是最坏的：用户以为贴全了）。"""
    if cap > 0 and len(text) > cap:
        log.warning("🧱 炼库正文超上限，已截断：%d -> %d 字（丢 %d 字；"
                    "想放宽就改 config.yaml 的 forge_kb.max_chars）",
                    len(text), cap, len(text) - cap)
        return text[:cap]
    return text


def _merge_targets(store) -> set:
    """所有"人工合并后保留"的条目 id（kv 里 forge:uid:* 的值是 merged:<id>）。"""
    out: set = set()
    try:
        rows = store._conn.execute(
            "SELECT key, value FROM kv WHERE key LIKE 'forge:uid:%'").fetchall()
        for _k, v in rows:
            s = str(v or "")
            if s.startswith("merged:"):
                try:
                    out.add(int(s.split(":", 1)[1] or 0))
                except (TypeError, ValueError):
                    pass
    except Exception as e:                                     # noqa: BLE001
        log.debug("读合并哨兵失败（忽略）：%s", e)
    return out


def extract_title(content: str) -> str:
    """篇名规则（替换原来 2 条硬编码）：3 级兜底。"""
    text = (content or "").replace("\u2005", " ").strip()
    lines = [x.strip() for x in text.splitlines() if x.strip()]
    if not lines:
        return "无题"
    head = lines[0].lstrip("@小助手 ").replace("@小助手", "").strip()
    head = head.lstrip("：:，,。.、 ")
    # ⚠️ 只在**首行**里取词（不能连第二行一起取：第二行就是正文了，

    cands = [w for w in re.split(r"[\s，,。.、：:；;！!？?～~\-—「」【】()（）]+", head) if w]

    def _noise(w: str) -> bool:
        # ⚠️ 用「包含」判定：「逐句解析评价一下」这种整串不等于词表里的任一项 -> 含就算
        return (not w) or any(n in w for n in NOISE)

    good = [w for w in cands if not _noise(w) and 2 <= len(w) <= 8 and not w.isdigit()
            and not _URL_RE.match(w) and not re.match(r"^[\W_]+$", w)]
    _has_at = "@小助手" in (lines[0] if lines else "")
    _has_noise = any(_noise(w) for w in cands)
    if _has_at or _has_noise:
        # ⭐ 路 A（带 @小助手 或带指令词）：**保持原规则一行不改** —— 作者甲那 5 条真作品靠的就是它
        #    （「@小助手 这个 与二君书」-> 与二君书 · 「@小助手 …写的东西 昌化游」-> 昌化游）
        if good:
            _last_noise = max([i for i, w in enumerate(cands) if _noise(w)] or [-1])
            _after = [w for i, w in enumerate(cands) if i > _last_noise and w in good]
            return (_after[0] if _after else good[-1])[:40]
        if len(lines) > 1:
            nxt = lines[1].lstrip("@小助手 ").strip()[:40]
            if nxt and nxt not in NOISE:
                return nxt
        return (head or "无题")[:40]
    # ⚠️ **触发条件（Lead 定，先记着不做）**：如果「路 A 的篇名取错」再攒到 **>=3 条**，
    #    才考虑让路 A 也看下一行（并**重跑全部回归**：路 A 那 5 条真作品必须仍一字不变）。
    #    依据：现在只有 1 条（「这有一篇帮网友写的以诚信为主题的文章」-> 应是《安君》），
    #    而它含「诚信」能检索到、不算太差 —— 为 1 条动路 A 不划算；攒到 3 条说明缺口是真的。
    #    （另两条「主歌2」「副歌3」也不动：那是他分 3 次贴《梦与恋歌》的段落，
    #      正确标注要跨条关联 = 过度设计；现在可读。）
    # ⭐ 路 B（**不带 @**：他自己直接贴的帖子 —— 首行往往就是正文第一句，真篇名常在下一行）
    #    ⚠️ 与路 A **完全分开**：修 B 绝不能把 A 那 5 条对的改错（Lead 特别叮嘱）。
    _PUNCT = "，。？！；：、,."
    if len(lines) > 1:
        nxt = lines[1].strip().lstrip("@小助手 ").strip()
        if 2 <= len(nxt) <= 8 and not any(p in nxt for p in _PUNCT) and not _noise(nxt):
            return nxt[:40]                      # 「九九遥思韶山故人」/「安君」这种真篇名
    head2 = head.rstrip("：:")
    for _lead in ("内容如下：", "内容如下:", "如下："):
        if head2.startswith(_lead):
            head2 = head2[len(_lead):].strip()
    if 2 <= len(head2) <= 30 and "。" not in head2[1:]:
        return head2[:40]                        # 首行本身就是标题（例「那时，尚未俢得全圣之姿…」）
    return (head2 or head or "无题")[:12]


def classify(content: str) -> str:
    c = content or ""
    if re.search(r"\.(docx|doc|pdf|txt|md)\b", c[:200], re.I):
        return "文件"
    if "诚信" in c[:120] or "议论文" in c[:120]:
        return "文章"
    if len(c) <= 1600 and len([x for x in c.splitlines() if x.strip()]) >= 6:
        return "诗词"
    return "小说"


def build_tags(title: str, kind: str, author: str = "") -> str:

    return taxonomy.build(kind=kind, author=author)


#    ⚠️ 上一版只认开头是 <?xml，结果一条 <msg><appmsg appid=... 的**转发卡片**（1128 字）
#       被当作品炼了 -> 标题变成 appid= 那种垃圾。
#: 无歧义的"这是卡片/系统消息"标记：出现在**任何位置**都算
_CARD_MARKERS = ("[链接]", "[文件]", "[小程序]", "[聊天记录]", "appid=",
                 "<msg>", "<appmsg", "<sysmsg", "<title>")
#: 有歧义的词：小说正文里也会出现（「川拍了拍天授的肩」「分享了他的发现」）——

#:    现在只在**两种情况**下才算卡片：① 短消息（<120 字，微信系统提示就这形态）；
#:    ② 出现在**行首**（「转发：…」/「拍了拍我」这种整行模板）。
_CARD_WORDS = ("转发", "分享", "拍了拍", "邀请你", "撤回了一条")
_CARD_LINE_RE = re.compile(r"(?m)^\s*[「\"\'“]?\s*(?:转发|分享|拍了拍|邀请你|撤回了一条)")
#: 短消息的判定线（微信系统提示/转发摘要都很短）
_CARD_SHORT = 120


# 🔴 task-150 闸门4（Lead 逐条扫出 3 条误判后加的）：**敏感 / 非原创**
#    a. 隐私/流水：⚠️ 判据要「多重命中」才拦（否则会误杀提到"钱/银行"的作品）
_FIN_WORDS = ("工商银行", "建设银行", "农业银行", "银行", "尾号", "余额", "收入(", "支出",
              "转账", "验证码", "身份证", "卡号", "工资", "到账", "信用")
#    b. 像「说明文档/评论」的开头（启发式 —— 加之前先用作者甲 5 条真作品验过）
_DOC_HEADS = ("名称:", "名称：", "这份文本", "这份内容", "以下是", "总结：", "摘要：",
              "分析：", "如下：", "本文", "该文本")


def _is_sensitive_or_doc(c: str) -> tuple:
    """闸门4：金融流水 / 人设文档 / AI 评论 —— 命中即排除（宁可漏，别把隐私炼进库）。

    为什么：Lead 逐条扫全量发现 3 条非作品能过前三道闸门，最严重的是**一条银行流水**
    （尾号/余额/工资）—— 一旦炼进库 -> 长期留存 + 检索命中就注入 prompt -> 机器人可能在群里复述。
    """
    head = c[:200]
    fin = sum(1 for w in _FIN_WORDS if w in c)
    if fin >= 2 and "元" in c:
        return False, "疑似银行流水/隐私(fin=%d)" % fin
    for h in _DOC_HEADS:
        if head.lstrip().startswith(h) or (chr(10) + h) in head:
            return False, "像说明文档/评论(开头 %s)" % h
    return True, ""

def _looks_original(c: str) -> tuple:

    body = c
    lines0 = body.splitlines()
    if lines0 and "@小助手" in lines0[0]:
        body = body[len(lines0[0]):]              # 去掉开头那句 @小助手 …
    lines = [x for x in body.splitlines() if x.strip()]
    if len(lines) < 6:
        return False, "行数太少(%d<6)" % len(lines)
    indented = sum(1 for x in lines if x[:1] == "\u3000" or x.startswith("  "))
    longlines = sum(1 for x in lines if len(x.strip()) >= 30)
    if indented >= 2 or longlines >= 3:
        return True, ""
    return False, "不像作品排版(缩进行 %d / 长行 %d)" % (indented, longlines)

def eligible(msg: dict, cfg=None) -> tuple:
    """能不能炼（纯规则，不碰库）。返回 (bool, 原因)。"""
    lo, hi = _limits(cfg)
    if msg.get("is_own"):
        return False, "自己的消息"
    # 🔴 2026-12-09：炼库可以**按群**限定（cfg.forge_kb.group_ids，空 = 原来的全群行为）。

    try:
        _gids = [str(x).strip() for x in ((cfg or {}).get("group_ids") or []) if str(x).strip()]
    except Exception:                                    # noqa: BLE001
        _gids = []
    if _gids:
        _gid = str(msg.get("sessionId") or msg.get("group_id") or "")
        if _gid not in _gids:
            return False, "不在允许炼库的群"
    c = (msg.get("content") or "").strip()
    if len(c) < lo:
        return False, "太短(%d<%d)" % (len(c), lo)
    if len(c) > hi:
        return False, "太长(%d>%d)" % (len(c), hi)
    # 🔴 闸门1：XML/卡片/转发。
    #    · 无歧义标记（[链接]/<msg>/appid=…）出现在前 400 字就算；
    #    · 「转发/分享/拍了拍…」这类词只在**短消息**或**行首**才算 ——

    if _XML_RE.match(c) or any(w in c[:400] for w in _CARD_MARKERS):
        return False, "XML/卡片/转发"
    if len(c) < _CARD_SHORT and any(w in c for w in _CARD_WORDS):
        return False, "XML/卡片/转发"
    if _CARD_LINE_RE.search(c[:400]):
        return False, "XML/卡片/转发"
    if _URL_RE.match(c):
        return False, "纯链接"
    if c.startswith("[") and c.endswith("]") and len(c) < 40:
        return False, "占位符"
    if re.match(r"^\s*\[(引用|链接|图片|表情)", c) and len(c) < 120:
        return False, "纯引用/媒体"
    # 🔴 闸门2：**正向**原创特征（宁可漏，别炼垃圾）
    ok2, why2 = _looks_original(c)
    if not ok2:
        return False, why2
    # 🔴 闸门4：敏感/文档类（银行流水 · 人设文档 · AI 评论）
    return _is_sensitive_or_doc(c)


def _content_fp(content: str) -> str:

    import hashlib
    c = (content or "").strip()
    lines = c.splitlines()
    if lines and "@小助手" in lines[0]:
        c = c[len(lines[0]):]
    norm = re.sub(r"\s+", "", c.replace(chr(0x3000), ""))
    return hashlib.sha1(norm.encode("utf-8")).hexdigest()[:16]

def _bump(store, key: str) -> None:
    """🔴 审计教训：**异常隔离 + 不可观测 = 静默失效**。
    成功/失败都记 kv 计数（比日志靠谱：日志 38MB/天且不轮转，warning 会被淹）。
    """
    try:
        with store._lock:
            cur = int(store.kv_get("forge:stat:" + key) or 0)
            store.kv_set("forge:stat:" + key, str(cur + 1))
    except Exception:                                          # noqa: BLE001
        pass


def stat_line(store) -> str:
    """启动日志用：一眼看出炼库到底跑没跑。"""
    try:
        return "炼库：已处理 %s 条 / 失败 %s 条" % (store.kv_get("forge:stat:ok") or 0,
                                                store.kv_get("forge:stat:err") or 0)
    except Exception:                                          # noqa: BLE001
        return "炼库：计数读不到"


def _uid_key(uid: str) -> str:
    return "forge:uid:" + str(uid or "")


async def forge_one(store, msg: dict, cfg=None) -> dict:
    """真正写库（幂等）：uid 有映射 -> 更新同一条；没有 -> 新建并记映射。"""
    uid = str(msg.get("uid") or "")
    content = (msg.get("content") or "").strip()
    title = extract_title(content)
    kind = classify(content)
    tags = build_tags(title, kind, author=msg.get("speaker") or "")
    row_title = ("《%s》（%s）" % (title, kind)) if kind in ("诗词", "文章") else title
    when = time.strftime("%Y-%m-%d %H:%M",
                         time.localtime(int(msg.get("ts") or time.time())))
    head = ("%s｜作者：%s｜%s 贴在群里（%d 字）\n【类型】%s\n\n———— 原文 ————\n"
            % (row_title, msg.get("speaker") or "群友", when, len(content), kind))
    # 🔴 审计（本轮中4）：截断上限跟 config 走（原来是硬编码 MAX_CONTENT=4000）
    cap = _max_content(cfg)

    def _run() -> dict:
        _fp = _content_fp(content)       # 指纹要**提前**算：合并哨兵那条路也要记（见下）
        kid = str(store.kv_get(_uid_key(uid)) or "") if uid else ""
        # ⭐ **uid 才是身份，title 只是显示名**（今天那条教训：按 title 去重 -> 改个名就多一条）
        #    -> 有映射就**原地 UPDATE**（title/content/tags 一起改），绝不新增。
        # 🔴 task-152：**人工合并过的条目**（如《梦与恋歌》3 段并成 1 条）-> 永远跳过。
        #    kv 里记的是 "merged:<保留的 id>"；⚠️ 只对 merged: 前缀生效，不影响正常 uid 映射。
        # 🔴 审计（本轮中5）：哨兵只认 uid —— **换个人/换通道重贴同一份内容**（uid 不同）

        #    所以这里把**本次内容的指纹**也记到被合并进的那条上：下次同内容一律 skip。
        if kid.startswith("merged:"):
            try:
                _mid = int(kid.split(":", 1)[1] or 0)
            except (TypeError, ValueError):
                _mid = 0
            if _mid:
                store.kv_set("forge:fp:" + _fp, str(_mid))
            log.info("🧱 %.14s 已人工合并进 #%s，跳过（不再重建；已补记内容指纹）",
                     uid, kid.split(":", 1)[1])
            return {"action": "skip", "id": _mid, "title": row_title, "tags": tags}
        if kid:
            with store._lock:
                store._conn.execute(
                    "UPDATE knowledge SET title=?, content=?, tags=?, source='manual' WHERE id=?",
                    (row_title, _clip(head + content, cap), tags, int(kid)))
                store._conn.commit()
            store.kv_set("forge:fp:" + _fp, kid)   # 更新路径也记指纹（换 uid 重贴 -> skip）
            return {"action": "update", "id": int(kid), "title": row_title, "tags": tags}
        # 🔴 task-150 内容指纹去重（**只做在 forge 里**）：同内容换个人发/换通道来 -> 跳过。
        #    ⚠️ 触发条件（写进代码）：**将来别的类也出现重复（>=2 组）-> 再考虑升到 kb_upsert**
        #       （现在不升：影响面大 + 会误拦"同内容不同条目"这种正常情况 ——
        #        例：「木遥」条与「人物志」条都提木遥，那不是重复）。
        _old = str(store.kv_get("forge:fp:" + _fp) or "")
        if _old:
            log.info("🧱 已有同内容（#%s），跳过 —— 本次来自 %r（转发/多通道都算）",
                     _old, msg.get("speaker") or "?")
            return {"action": "skip", "id": int(_old or 0), "title": row_title,
                    "tags": tags}
        # 没有映射：先按 title 认一次（兼容历史数据），仍然没有 -> 新建 + 记映射
        r = store._conn.execute(
            "SELECT id FROM knowledge WHERE group_id=? AND category=? AND title=?",
            (GID, CAT, row_title)).fetchone()
        if r:
            kid = str(r[0])
            # 🔴 审计（本轮中5）：title 撞上的如果是**人工合并保留的那条**，绝不能拿新正文
            #    覆盖它（那会把 Lead 合并的成果冲掉）—— 按重复处理，并补记指纹。
            if int(kid or 0) in _merge_targets(store):
                log.info("🧱 title 撞上人工合并的 #%s -> 按重复跳过（不覆盖）", kid)
                store.kv_set("forge:fp:" + _fp, kid)
                return {"action": "skip", "id": int(kid), "title": row_title, "tags": tags}
            if uid:
                store.kv_set(_uid_key(uid), kid)
            with store._lock:
                store._conn.execute(
                    "UPDATE knowledge SET content=?, tags=?, source='manual' WHERE id=?",
                    (_clip(head + content, cap), tags, int(kid)))
                store._conn.commit()
            store.kv_set("forge:fp:" + _fp, kid)
            return {"action": "update", "id": int(kid), "title": row_title, "tags": tags}
        store.kb_upsert(CAT, row_title, _clip(head + content, cap), group_id=GID,
                        tags=tags, source="manual", actor="forge-auto")
        r = store._conn.execute(
            "SELECT id FROM knowledge WHERE group_id=? AND category=? AND title=?",
            (GID, CAT, row_title)).fetchone()
        nid = str(r[0]) if r else ""
        if uid and nid:
            store.kv_set(_uid_key(uid), nid)
        if nid:
            store.kv_set("forge:fp:" + _fp, str(nid))      # 指纹也记下（同内容下次跳过）
        return {"action": "insert", "id": int(nid or 0), "title": row_title, "tags": tags}

    res = await asyncio.to_thread(_run)
    if uid:
        try:
            store.kv_set("forge:watermark:%s" % (msg.get("group_id") or ""),
                         str(int(msg.get("ts") or 0)))
        except Exception:                                      # noqa: BLE001
            pass
    if res.get("action") != "skip":
        _bump(store, "ok")
        try:                                                   # 💓 心跳：记「上次炼成」
            _hb["hits"] += 1

            #    「《《与二君书》（诗词）》」）。小说类不带，所以之前没暴露。
            _hb["last_hit"] = "%s %s" % (time.strftime("%m-%d %H:%M"),
                                         str(res.get("title") or "")[:24])
        except Exception:                                      # noqa: BLE001
            pass
    log.info("🧱 炼库 %s #%s %s（累计 ok=%s err=%s）", res["action"], res["id"], res["title"],
             store.kv_get("forge:stat:ok") or 0, store.kv_get("forge:stat:err") or 0)
    return res


def _done(t) -> None:
    _TASKS.discard(t)
    try:
        exc = t.exception()
    except Exception:                                          # noqa: BLE001
        exc = None
    if exc:
        log.warning("炼库任务异常（不影响回复）：%s: %s", type(exc).__name__, exc)
        _bump(getattr(t, "_forge_store", None), "err")   # ⭐ 失败也要能被看见（审计教训）
        try:                                                   # 💓 心跳：失败也进窗口计数
            _hb["fails"] = _hb.get("fails", 0) + 1
        except BaseException:                                  # noqa: BLE001
            pass


def schedule(store, msg: dict, raw_msg: dict | None = None, cfg=None) -> None:
    """⭐ bot.py 只调这一个（同步、微秒级、绝不抛）。"""
    try:
        if not enabled(cfg):
            return
        ok, why = eligible(msg, cfg)
        # 💓 心跳：记一笔（纯内存、零 DB 写入）。

        #     和外层同一个 try 里；万一它逃逸（函数被换掉/将来有人在它 try 之前加一行/
        #     BaseException），外层 except 会吃掉并 return -> **这条消息永远不被炼**，
        #     只留一行 warning。那正好是心跳想治的那个病，所以指标函数要**双保险**。
        try:
            _hb_tick(ok, why)
        except BaseException:                                  # noqa: BLE001
            pass
        if not ok:
            log.debug("炼库跳过（%s）：%s", why, str(msg.get("content"))[:30])
            return
        t = asyncio.create_task(forge_one(store, msg, cfg))
        t._forge_store = store        # ⭐ 给 done-callback 用（失败时好计数）
        _TASKS.add(t)
        t.add_done_callback(_done)
    except Exception as e:                                     # noqa: BLE001
        log.warning("炼库调度失败（不影响回复）：%s: %s", type(e).__name__, e)
