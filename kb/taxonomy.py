# -*- coding: utf-8 -*-

from __future__ import annotations

import re

__all__ = [
    'PREFIXES', 'TYPE_VALUES', 'DOMAIN_VALUES', 'VALUE_MAX',
    'split_tags', 'pairs', 'make', 'tag_problem', 'normalize', 'explain', 'build',
    'set_work', 'set_author',
]

#: 前缀白名单 —— **顺序就是输出顺序**（也是前端 chips 的显示顺序）
PREFIXES = ('作品', '作者', '角色', '类型', '域')

#: 类型 的允许值（受控）：这条知识是什么形态
TYPE_VALUES = frozenset({
    '小说', '诗词', '文章', '散文', '段子',
    '原文',
    '设定', '世界观', '地理', '势力', '境界', '剧情', '战力', '进度',
    '人物', '档案', '梗', '名场面', '外号', '黑料', '历史', '赛制', '战队', '解说',
    '台词', '术语', '模板', '二创', '定型文', '事件', '动态', '其它',
})

#: 域 的允许值（受控）：属于哪个文化领域
DOMAIN_VALUES = frozenset({
    'KPL', '抽象文化', '番剧', '二次元', 'cs圈', '网络通用', '群内梗', '电竞',
})

#: 值长度上限（字）。超过的多半是正文片段，不是标签。
VALUE_MAX = 24

#: 值里禁止出现的字符（和前端 KB_TAG_SPLIT 对齐：那边按这些字符拆标签）
_BAD_CHARS = set(',，、;；|｜/\\\n\r\t ')
_SPLIT_RE = re.compile(r'[,，、;；|｜\s]+')
_PREFIX_SEP = ('：', ':')


def split_tags(raw) -> list:
    """把 tags 字符串拆成原始 token（不做映射、不做校验）—— 和前端拆分口径一致。"""
    out = []
    for tok in _SPLIT_RE.split(str(raw or '')):
        tok = tok.strip()
        if tok:
            out.append(tok)
    return out


def _split_prefixed(token: str):
    """'类型:台词' -> ('类型', '台词')；没有前缀 -> (None, token)。

    ⚠️ 只在**第一个**冒号处拆：值里可能还有冒号（如「来源:cs圈:细节」这种脏数据）。
    """
    for sep in _PREFIX_SEP:
        i = token.find(sep)
        if i > 0 and i < len(token) - 1:
            return token[:i].strip(), token[i + 1:].strip()
    return None, token.strip()


def _clean_value(value: str) -> str:
    """值的形态清洗：去书名号/引号/括号注释/首尾标点（**不改语义**，只削装饰）。"""
    v = str(value or '').strip()
    for ch in '《》「」『』\'"':
        v = v.replace(ch, '')
    v = re.sub(r'[（(][^（()）]*[)）]$', '', v).strip()   # 「咒术回战（番剧）」-> 咒术回战
    v = v.strip(' ·,，、。:：;；-—~～')
    return v


def make(prefix: str, value: str) -> str:
    """拼一个标签；值不合法就返回空串（调用方要丢掉它，别写进库）。"""
    p = str(prefix or '').strip()
    v = _clean_value(value)
    if p not in PREFIXES or not v or len(v) > VALUE_MAX:
        return ''
    if any(ch in _BAD_CHARS for ch in v):
        return ''
    if p == '类型' and v not in TYPE_VALUES:
        return ''
    if p == '域' and v not in DOMAIN_VALUES:
        return ''
    return p + ':' + v


def tag_problem(tag: str) -> str:
    """为什么这个标签不合格（空串 = 合格）。测试与迁移报告都用它。"""
    t = str(tag or '').strip()
    if not t:
        return '空'
    p, v = _split_prefixed(t)
    if p is None:
        return '没有前缀'
    if p not in PREFIXES:
        return '前缀不在白名单：%s' % p
    if not v:
        return '值为空'
    if len(v) > VALUE_MAX:
        return '值过长（%d 字）' % len(v)
    if any(ch in _BAD_CHARS for ch in v):
        return '值里有禁止字符'
    if p == '类型' and v not in TYPE_VALUES:
        return '类型值不受控：%s' % v
    if p == '域' and v not in DOMAIN_VALUES:
        return '域值不受控：%s' % v
    return ''


def pairs(raw) -> list:
    """tags -> [(前缀, 值), ...]，只保留**合格**的；不合格的丢掉（迁移时报告）。"""
    out = []
    for tok in split_tags(raw):
        if tag_problem(tok):
            continue
        p, v = _split_prefixed(tok)
        out.append((p, v))
    return out


def _is_noise(value: str, category: str, title: str) -> bool:
    """值是不是「分类名/标题」这类冗余噪声 —— 这是 307 个标签里最大的一坨。"""
    v = value.strip()
    if not v:
        return True
    cat = str(category or '').strip()
    if cat and v == cat:
        return True
    ttl = _clean_value(title)
    if not ttl:
        return False
    if v == ttl:
        return True
    # ⚠️ 只对**长标题**做「包含」判定：短标题（如「木遥」）会把真正的角色标签误杀。
    if len(v) >= 6 and (v in ttl or ttl in v):
        return True
    return False


def explain(token, *, category: str = '', title: str = ''):
    """一个老标签 -> (受控标签 或 '', 丢弃原因)。

    迁移报告要能逐条说清「为什么这个标签没了」，否则清洗就是黑箱（用户最恨的就是这个）。
    """
    from kb import tag_legacy

    tok = str(token or '').strip()
    if not tok:
        return '', '空'
    p, v = _split_prefixed(tok)
    if p in PREFIXES:                      # 已经是受控标签（forge 新写的就在这条路上）
        v = tag_legacy.map_value_alias(p, v)  # 值也要受控改名：类型:角色 -> 类型:人物
        v = _clean_value(v)
        if _is_noise(v, category, title):
            return '', '与分类/标题重复'
        tag = make(p, v)
        return (tag, '') if tag else ('', '值不被词表接受')
    if p is None:
        if tag_legacy._CHAPTER_RE.match(tok):
            return '', '章节号（title 里已有）'
        mapped = tag_legacy.map_bare(tok, category=category, title=title)
        if not mapped:
            if tok in tag_legacy.CATEGORY_NAMES:
                return '', '分类名重复（分类已经表达了）'
            if tok in tag_legacy.DROP:
                return '', '明确丢弃（内容特征词）'
            return '', '未知词（未建立映射）'
        p, v = _split_prefixed(mapped)
        if p is None:
            return '', '映射结果没有前缀'
    else:
        alias = tag_legacy.map_prefixed(p, v, category=category, title=title)
        if alias is None:
            return '', '明确丢弃（值就是条目名）'
        p, v = _split_prefixed(alias)
        if p is None:
            return '', '前缀别名结果没有前缀'
    v = _clean_value(v)
    if _is_noise(v, category, title):
        return '', '与分类/标题重复'
    tag = make(p, v)
    if not tag:
        return '', '值不被词表接受：%s' % (tag_problem('%s:%s' % (p, v)) or '超出维度范围')
    return tag, ''


def normalize(raw, *, category: str = '', title: str = '', extra=()) -> str:
    """一行的 tags 字符串 -> 受控词表字符串（迁移与 forge 都走这里）。

    步骤：拆 token -> 老标签映射(kb.tag_legacy) -> 形态清洗 -> 去噪声 -> 去重 -> 排序。
    期望（迁移报告里就是这么比的）：输入是 307 个自由标签里的任意组合，
    输出只剩 PREFIXES 五个维度的 `<前缀>:<值>`。
    """
    from kb import tag_legacy                     # 延迟导入：老标签表只给迁移/兼容用

    hits = []
    for tok in list(split_tags(raw)) + [str(x) for x in extra]:
        if not tok:
            continue
        tag, _why = explain(tok, category=category, title=title)
        if tag:
            hits.append(tag)
    # 去重 + 按 PREFIXES 顺序稳定排序（同前缀内按值字典序，保证可复现）
    uniq = list(dict.fromkeys(hits))
    order = {p: i for i, p in enumerate(PREFIXES)}

    def _key(t):
        p, v = _split_prefixed(t)
        return (order.get(p, 99), v)

    return ','.join(sorted(uniq, key=_key))


def build(*, kind: str = '', author: str = '', work: str = '', domain: str = '',
          extra=()) -> str:

    out = []
    k = _clean_value(kind)
    if k:
        if k == '文章':
            out.append(make('类型', '文章'))
        elif k in TYPE_VALUES:
            out.append(make('类型', k))
        else:
            out.append(make('类型', '其它'))
    if author:
        out.append(make('作者', author))
    if work:
        out.append(make('作品', work))
    if domain:
        out.append(make('域', domain))
    for x in extra:
        p, v = _split_prefixed(str(x))
        if p is not None:
            out.append(make(p, v))
    return ','.join([t for t in dict.fromkeys(out) if t])


def set_work(tags: str, work: str) -> str:
    """在已有受控标签串上补/换 作品:（迁移里给「云帆纪行」分类的行补齐维度用）。"""
    keep = [t for t in pairs(tags) if t[0] != '作品']
    norm = [make(p, v) for p, v in keep]
    if work:
        w = make('作品', work)
        if w:
            norm.append(w)
    norm = [t for t in dict.fromkeys(norm) if t]
    order = {p: i for i, p in enumerate(PREFIXES)}
    norm.sort(key=lambda t: (order.get(_split_prefixed(t)[0], 99), _split_prefixed(t)[1]))
    return ','.join(norm)


def set_author(tags: str, author: str) -> str:
    """同上，补/换 作者:。"""
    keep = [t for t in pairs(tags) if t[0] != '作者']
    norm = [make(p, v) for p, v in keep]
    if author:
        a = make('作者', author)
        if a:
            norm.append(a)
    norm = [t for t in dict.fromkeys(norm) if t]
    order = {p: i for i, p in enumerate(PREFIXES)}
    norm.sort(key=lambda t: (order.get(_split_prefixed(t)[0], 99), _split_prefixed(t)[1]))
    return ','.join(norm)
