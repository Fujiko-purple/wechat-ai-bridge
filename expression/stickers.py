# -*- coding: utf-8 -*-


import json
import logging
import os
import random
import re
import tempfile
import threading
from pathlib import Path

log = logging.getLogger("stickers")

# 模型在回复末尾写的标记： [表情:嘲讽] / [表情：嘲讽]
MARKER_RE = re.compile(r"[\[【]\s*表情\s*[:：]\s*([^\]】]{1,12}?)\s*[\]】]")
#: 标记后面遗留的表情文件名（32 位 md5 + 扩展名）—— 见 split() 的注释
_STRAY_FILE_RE = re.compile(r"[0-9a-fA-F]{16,}\.(?:webp|png|jpe?g|gif)\b")

# 这些是模型可以选的情绪（跟 build_stickers.py 的 TAGS 一致）
# 「冷门标签」的判据（2026-10-02，表情包重复专题）：可发张数 <= 这个数的标签，
#   在给模型的标签说明（tag_sheet）里**单独列出来**并提示换着用。

#   不是挑不随机，是候选太少。
COLD_TAG_MAX = 3
# 标签级记忆：只用来**观测**“同一个标签连着用”，不用来替换模型选的标签
#   （替换 = 发一张和情绪无关的图；见 tag_sheet 的注释）。
TAG_MEMORY = 3

KNOWN_TAGS = ["开心", "大笑", "得意", "无语", "嫌弃", "嘲讽", "生气", "委屈", "震惊",
              "疑问", "害羞", "卖萌", "加油", "安慰", "拒绝", "打招呼", "吃瓜", "其他"]


_IMG_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp"}


def migrate_group_images(folder: str | Path) -> int:

    p = Path(folder)
    moved = 0
    try:
        target = p / "group"
        target.mkdir(parents=True, exist_ok=True)
        for f in sorted(p.iterdir()):
            if not f.is_file() or f.suffix.lower() not in _IMG_EXTS:
                continue
            dst = target / f.name
            if dst.exists():
                continue
            f.replace(dst)                                   # 同盘 rename，原子
            moved += 1
        if moved:
            log.info("🖼 群友表情已归档：%d 张图 stickers/ -> stickers/group/", moved)
    except OSError as e:
        log.warning("群友表情归档失败（图片留在原处，下次启动重试）：%s", e)
    return moved


class StickerBook:
    def __init__(self, folder: str | Path = "stickers", cooldown: int = 5,
                 prefer_whale: bool = True):

        self.dir = Path(folder)
        self.index_path = self.dir / "index.json"
        self.whale_path = self.dir / "whale.json"        # 小助手自设
        self.whale_dir = self.dir / "whale"              # 自设的图片目录
        self.group_dir = self.dir / "group"
        self.prefer_whale = prefer_whale
        try:
            migrate_group_images(self.dir)
        except Exception as e:                           # noqa: BLE001
            log.warning(f"群友表情归档失败（不影响回复）:{e}")
        self.cooldown = cooldown          # **同一张图 5 次内不重复**（2026-10-02：3 -> 5）
        self._items: list[dict] = []
        self._mtime = -1.0
        self._whale_mtime = -1.0
        self._recent: list[str] = []
        self._recent_tags: list[str] = []   # 最近几次发的**标签**（只观测，见 TAG_MEMORY）
        # sent_count 的读改写要串行（pick/bump 可能在多个协程里跑）
        self._lock = threading.Lock()

    # ---------- 加载（热加载：改完索引立刻生效） ----------
    def _read_one(self, path, base, source):
        """读一份索引，过滤不合法/不存在的条目，给每条打 source 和所在目录。"""
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return []
        except Exception as e:
            log.warning(f"读表情索引失败 {path.name}：{e}")
            return []
        out = []
        for it in data if isinstance(data, list) else []:
            if not isinstance(it, dict):
                continue
            f = str(it.get("file") or "")
            # 防目录穿越：只允许纯文件名
            if not f or "/" in f or chr(92) in f or ".." in f:
                continue
            if it.get("enabled") is False:      # 网页上可以停用单个表情
                continue
            if not (base / f).exists():
                continue
            it = dict(it)
            it["source"] = source
            it["_base"] = str(base)
            out.append(it)
        return out

    def items(self):

        try:
            m1 = self.index_path.stat().st_mtime
        except OSError:
            m1 = -1.0
        try:
            m2 = self.whale_path.stat().st_mtime
        except OSError:
            m2 = -1.0
        if (m1, m2) == (self._mtime, self._whale_mtime) and self._items:
            return self._items
        whale = self._read_one(self.whale_path, self.whale_dir, "whale") if m2 >= 0 else []
        group = self._read_one(self.index_path, self.group_dir, "group") if m1 >= 0 else []
        self._items = whale + group
        self._mtime, self._whale_mtime = m1, m2
        return self._items

    def pick_pool(self) -> list[dict]:

        items = self.items()
        if self.prefer_whale:
            whale = [it for it in items if it.get("source") == "whale"]
            if whale:
                return whale
        return items

    def available_tags(self) -> list[str]:
        """**能发的**情绪（用来告诉模型它能发什么）——统计范围 = pick_pool()。

        ⚠️ **不能只返回 KNOWN_TAGS** —— 用户可以在网页上加自定义标签（比如「阴阳怪气」），
        旧写法会被这个固定词表过滤掉，导致自定义标签加了也白加（机器人不知道有它）。
        现在的规则：内置词表里**用到的**排在前面（顺序稳定），其余自定义的按出现次数排在后面。
        """
        cnt: dict[str, int] = {}
        for it in self.pick_pool():
            for t in (it.get("tags") or []):
                t = (t or "").strip()
                if t:
                    cnt[t] = cnt.get(t, 0) + 1
        known = [t for t in KNOWN_TAGS if t in cnt]
        extra = sorted((t for t in cnt if t not in KNOWN_TAGS),
                       key=lambda t: (-cnt[t], t))
        return known + extra

    def tag_pool_counts(self) -> dict:
        """每个情绪标签**能发的**张数（统计范围 = pick_pool()，和 pick() 一致）。"""
        cnt: dict[str, int] = {}
        for it in self.pick_pool():
            for t in (it.get("tags") or []):
                t = (t or "").strip()
                if t:
                    cnt[t] = cnt.get(t, 0) + 1
        return cnt

    def tag_sheet(self) -> str:

        tags = self.available_tags()
        if not tags:
            return ""
        return "可以发的情绪标签：" + " / ".join(tags)

    # ---------- 挑一张 ----------
    def pick(self, tag: str):

        pool = self.pick_pool()
        if not pool:
            return None
        tag = (tag or "").strip()
        matched = [it for it in pool if tag and tag in (it.get("tags") or [])]
        if tag and not matched:
            # 🔴 **明确**回落，而不是假装"按情绪挑的"：正常情况模型只会在
            #    available_tags()（= 这个池子）里选，跑到这儿说明它自己造了个词，
            #    或者用户刚把某个情绪的图全停用了 —— 留一行日志，别静默发错图。
            log.info("🎭 情绪「%s」在可发的表情里没有对应图（池子 %d 张）-> 回落随机一张",
                     tag, len(pool))
        pool = matched or pool

        # ---- 排序：**两份数据语义不同，分开处理**（task-82）----
        #   · whale（小助手自设）：新增字段 sent_count = **它自己发过几次**。
        #     用户要的是"表情多样性、次数少的也要兼顾"，所以按它**升序** —— 冷门优先。

        #     **保持原逻辑**（降序 = 群里常用的优先，有道理）。两份的 count 互不混用。
        #
        # ⚠️ 老写法的毛病：所有条目都用 count 排序，自设的 count 全是 0 -> 排序等于没排，
        #    再加上 head 只取前 1/3 —— 「嘲讽」28 张时**只在前 9 张里循环**，剩 19 张永远轮不到。
        is_whale = any(it.get("source") == "whale" for it in pool)
        if is_whale:
            # 冷门优先 + 保留随机：先按 sent_count 升序（同分用随机打散，
            # 免得永远偏向 json 里靠前那几张），再在前 N 里随机挑一张。
            # ⚠️ 不做"纯最少优先" —— 那会变成机械轮转，每次都是同一张。
            pool = sorted(pool, key=lambda it: ((it.get("sent_count") or 0), random.random()))
            n = max(3, min(20, (len(pool) + 1) // 2))     # 一半，但最多 20 张
            head = pool[:n]
        else:
            pool.sort(key=lambda it: -(it.get("count") or 0))
            head = pool[: max(3, len(pool) // 3)]
        fresh = [it for it in head if it.get("file") not in self._recent] or head
        chosen = random.choice(fresh)
        self._recent_tags.append(tag)
        if len(self._recent_tags) > TAG_MEMORY:
            self._recent_tags.pop(0)
        if tag and len(self._recent_tags) >= TAG_MEMORY and len(set(self._recent_tags)) == 1:
            log.info("🎭 连续 %d 次都发同一个情绪「%s」（这一类只有 %d 张启用）—— "
                     "标签说明已提示换着用；想更彻底就去网页启用几张同情绪的图",
                     TAG_MEMORY, tag, len(pool))
        self._recent.append(chosen["file"])
        if len(self._recent) > self.cooldown:
            self._recent.pop(0)
        # 两块的图不在同一层目录
        return Path(chosen.get("_base") or self.dir) / chosen["file"]

    # ---------- 记账：小助手自己发过几次（task-82） ----------
    def bump(self, file: str) -> int:

        name = str(file or "").strip()
        if not name:
            return -1
        with self._lock:
            try:
                data = json.loads(self.whale_path.read_text(encoding="utf-8"))
            except FileNotFoundError:
                return -1
            except Exception as e:                               # noqa: BLE001
                log.warning(f"记账失败：读不到 {self.whale_path.name}（{e}）")
                return -1
            if not isinstance(data, list):
                return -1
            new_val = -1
            for it in data:
                if isinstance(it, dict) and str(it.get("file") or "") == name:
                    new_val = int(it.get("sent_count") or 0) + 1
                    it["sent_count"] = new_val
                    break
            if new_val < 0:
                return -1
            try:
                txt = json.dumps(data, ensure_ascii=False, indent=1)
                fd, tmp = tempfile.mkstemp(dir=str(self.whale_path.parent),
                                           prefix=".whale-", suffix=".tmp")
                try:
                    with os.fdopen(fd, "w", encoding="utf-8") as f:
                        f.write(txt)
                    os.replace(tmp, self.whale_path)             # 原子替换
                except Exception:
                    try:
                        os.unlink(tmp)
                    except OSError:
                        pass
                    raise
            except Exception as e:                               # noqa: BLE001
                log.warning(f"记账落盘失败（计数只在内存里丢了，不影响发图）：{e}")
                return new_val

            #    ~1ms 粒度，同一 tick 内写盘前后 mtime **逐位相等**，items() 会继续返回**写之前**的

            #    所以落盘后必须**主动作废内存快照**。
            self._items = []
            self._mtime = self._whale_mtime = None
            return new_val

    # ---------- 从回复里摘出标记 ----------
    @staticmethod
    def split(text: str) -> tuple[str, str]:
        """把 [表情:xxx] 摘出来。返回 (去掉标记的文本, 情绪标签 或 '')"""
        if not text:
            return "", ""
        tags = MARKER_RE.findall(text)
        clean = MARKER_RE.sub("", text)
        # 2026-11-10：模型会照抄历史里「[表情:X] <md5>.webp」的形态，标记被摘掉后

        # 这里把紧跟标记的裸文件名一起清掉；行内其它内容不动。
        clean = _STRAY_FILE_RE.sub("", clean).strip()
        clean = re.sub(r"\n{3,}", "\n\n", clean).strip()
        return clean, (tags[-1].strip() if tags else "")

    def stats(self) -> dict:
        items = self.items()
        whale = sum(1 for it in items if it.get("source") == "whale")
        return {"count": len(items), "tags": self.available_tags(),
                "whale": whale, "group": len(items) - whale,
                "prefer_whale": self.prefer_whale}
