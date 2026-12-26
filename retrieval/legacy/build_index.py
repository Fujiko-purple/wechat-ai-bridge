# -*- coding: utf-8 -*-
r"""建 / 更新向量索引（增量、可中断、可重跑）。

用法：
    python build_index.py --stats
    python build_index.py --kind message  --group demo@chatroom
    python build_index.py --kind message  --group demo@chatroom --rebuild
    python build_index.py --kind knowledge
    python build_index.py --kind message                 # 所有群

设计要点：
  · **增量**：只编码还没有该模型向量的内容（store.index_candidates 一条 SQL 算差集），
    新消息只补新的，不重跑全量；换模型后 model 对不上，自然就是全量重建。
  · **分批写入**（默认 500 条一次），随时 Ctrl+C 都不会丢已写入的部分，重跑接着来。
  · 打印进度 + 速度 + 预计剩余时间。
  · message  的编码文本 = speaker + '：' + content（说话人也是语义）
    knowledge 的编码文本 = category + title + content 的前 retrieve.kb_embed_chars 字
                            （默认 900；**拼法和长度的唯一出处是 kb_embed.py** ——
                              增量编码 loop_index 走同一个 store.index_candidates，两条路天然一致）

⚠️ 这个脚本会**写** memory 库（默认 wechat-ai-bot/data/bot.db）。
   正式跑之前建议先 --stats 看一眼要编多少条。
"""

from __future__ import annotations

import argparse
import logging
import sys
import time
from pathlib import Path


import retrieval.legacy.embed as embed_mod  # noqa: E402
import storage.store as store_mod  # noqa: E402

DEFAULT_BATCH = 500


def _fmt_secs(s: float) -> str:
    s = max(0.0, float(s))
    if s < 60:
        return "%.0f 秒" % s
    if s < 3600:
        return "%.1f 分钟" % (s / 60)
    return "%.1f 小时" % (s / 3600)


def print_stats(st, args) -> None:
    print("库文件        :", st.db_path)
    print("消息总数      :", st.count(), "（本群 %s）" % (st.count(args.group) if args.group else "-"))
    print("知识库条目    :", len(st.kb_list()), "（不含被停用的）")
    print("向量总数      :", st.emb_count())
    rows = st._conn.execute(
        "SELECT kind, model, group_id, COUNT(*), MIN(dim), MAX(dim) "
        "FROM embeddings GROUP BY kind, model, group_id ORDER BY kind, model, group_id"
    ).fetchall()
    if rows:
        print("按 kind/model/群 分布：")
        for k, mdl, gid, n, dmin, dmax in rows:
            dim = str(dmin) if dmin == dmax else "%s~%s(混!)" % (dmin, dmax)
            print("   %-10s %-26s %-28s %6d 条  dim=%s" % (k, mdl or "(空)", gid or "(全局)", n, dim))
    else:
        print("按 kind/model/群 分布：还没有任何向量")
    # 覆盖率：还差多少条没编码（model 用当前模型）
    try:
        cur = embed_mod.get_embedder(args.model_dir or None).model_name
    except Exception as e:   # noqa: BLE001
        print("（当前模型不可用，跳过覆盖率统计：%s）" % e)
        return
    for kind, gid in (("message", args.group or None), ("knowledge", None), ("block", None)):
        missing = len(st.index_candidates(kind=kind, group_id=gid, model=cur))
        print("待编码(%-9s %-28s): %d 条  [模型 %s]" % (kind, gid or "所有群", missing, cur))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="建/更新向量索引（增量、可中断）")
    ap.add_argument("--kind", default="message", choices=["message", "knowledge", "block"])
    ap.add_argument("--group", default="", help="群 ID；message 不传 = 所有群")
    ap.add_argument("--db", default="", help="库路径；默认 %s" % store_mod._DEFAULT_DB)
    ap.add_argument("--model-dir", default="", help="模型目录；默认 %s" % embed_mod.DEFAULT_MODEL_DIR)
    ap.add_argument("--rebuild", action="store_true", help="先清掉该 kind(+群) 的旧向量再建")
    ap.add_argument("--batch", type=int, default=DEFAULT_BATCH, help="每批编码/写入多少条")
    ap.add_argument("--limit", type=int, default=0, help="最多处理多少条（分片跑 / 试跑用）")
    ap.add_argument("--stats", action="store_true", help="只看统计，不建索引")
    args = ap.parse_args(argv)

    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")

    st = store_mod.Store(args.db or None)
    try:
        if args.stats:
            print_stats(st, args)
            return 0

        kind = args.kind
        group_id = args.group or ""
        if kind == "knowledge" and group_id:
            print("提示：knowledge 的向量不按群隔离（uid 用 kb:行id），--group 只影响消息；本次忽略")

        if kind == "block":
            # 对话块要先"封口"才有东西可编码：把已经结束（末尾消息距现在 >= 5 分钟）的块落库。
            # 幂等，反复跑不会重复建；末尾那段还热着，留到下次（这正是"毫秒级增量"的来源）。
            groups = [group_id] if group_id else st.message_groups()
            sealed = 0
            for g in groups:
                sealed += st.blocks_seal(g)
            print("对话块：新封口 %d 块（共 %d 块，群 %d 个）"
                  % (sealed, st.block_count(group_id or ""), len(groups)))

        # ---- 模型 ----
        if not embed_mod.available(args.model_dir or None):
            print("⛔ 向量模型不存在：%s" % embed_mod.resolve_model_dir(args.model_dir or None))
            print("   请先把 bge-small-zh-v1.5 放到该目录，或用 --model-dir 指定。")
            return 2
        emb = embed_mod.get_embedder(args.model_dir or None)
        model = emb.model_name
        print("模型  : %s  dim=%d" % (model, emb.dimension))

        if args.rebuild:
            n = st.emb_clear(kind=kind, group_id=group_id)
            print("已清除旧向量: %d 条（kind=%s%s）" % (n, kind, " group=" + group_id if group_id else ""))

        # ---- 差集：哪些还没编码 ----
        todo = st.index_candidates(kind=kind, group_id=group_id or None,
                                   model=model, limit=args.limit)
        total = len(todo)
        print("待编码: %d 条（模型 %s；已是最新就别再跑了）" % (total, model))
        if total == 0:
            print("✅ 已经是最新，什么都不用做")
            return 0

        batch = max(1, int(args.batch or DEFAULT_BATCH))
        done = 0
        t0 = time.perf_counter()
        interrupted = False
        try:
            for i in range(0, total, batch):
                chunk = todo[i:i + batch]
                vecs = emb.encode([c["text"] for c in chunk])
                rows = [{"uid": c["uid"], "group_id": c["group_id"], "kind": kind,
                         "vec": v, "dim": emb.dimension, "model": model}
                        for c, v in zip(chunk, vecs)]
                written = st.emb_put_many(rows)
                done += len(chunk)
                el = time.perf_counter() - t0
                speed = done / el if el > 0 else 0.0
                left = (total - done) / speed if speed > 0 else 0.0
                print("  %6d/%d  %5.1f%%  %5.1f 条/秒  已用 %s  预计还剩 %s"
                      % (done, total, done * 100.0 / total, speed, _fmt_secs(el), _fmt_secs(left)))
                if written != len(chunk):
                    print("     ⚠️ 本批实际写入 %d 条（跳过脏行？）" % written)
        except KeyboardInterrupt:
            interrupted = True
            print("\n⏸  收到 Ctrl+C：已写入的 %d 条都在库里，直接重跑本命令即可接着编。" % done)

        el = time.perf_counter() - t0
        print("完成: %d/%d 条，用时 %s（%.1f 条/秒）"
              % (done, total, _fmt_secs(el), (done / el) if el > 0 else 0.0))
        print("库里现有向量: %d 条（kind=%s）" % (st.emb_count(kind), kind))
        if interrupted:
            return 130
        return 0
    finally:
        st.close()


if __name__ == "__main__":
    sys.exit(main())
