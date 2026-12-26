# -*- coding: utf-8 -*-
"""handle() 的编排（chat/turn_pipeline.py）。

从 app/bot.py 原样搬出；模块级依赖通过 TurnRuntime 显式传入，
判断顺序、await 位置、日志和副作用保持不变。
"""
from __future__ import annotations

from chat.protocol_clean import clean_model_reply, strip_embedded_protocol


async def handle_turn(rt, raw_msg: dict, gid_hint: str = "", *, force: bool = False) -> None:
    msg = rt.normalize(await rt.quote_fill.filled(raw_msg, rt.wf))   # SSE 副本缺引用信息 -> 回 WeFlow 补全

    # 归属哪个群：SSE 带 sessionId，REST 由调用方告知
    gid = msg.get("sessionId") or gid_hint
    st = rt.get_states().get(gid)
    if st is None:
        return          # 不在配置里的群，一律不管
    # 消息里若顺带带了群名（有的通道会带 room_name/session_name）-> 顺手更新，改名后立刻跟随
    _real_group_name = rt.GROUP_NAMES.note_message(raw_msg, gid)
    if _real_group_name:
        rt.log.info(f"[{st.label}] 🏷️ 收到消息时同步群名：{_real_group_name}（{gid}）")

    ts = msg.get("ts") or 0
    via = msg.get("via") or ""
    # 🔴 task-89：uid = 内容指纹（群+秒+说话人+内容哈希）—— SSE 和轮询算出**同一个** uid， 现成的 seen 去重才真正生效（以前 sse: 和 live: 两套编号，永远对不上 -> 回两遍）。

    uid = rt.msg_fingerprint(gid, ts, rt.display_name(msg.get("sender") or "", st.names),
                          msg.get("content") or "")
    msg["uid"] = uid
    # 🔴 task-99：**启动前的老消息一律跳过 —— 不分通道**。 原来这里只挡 SSE（via == "sse"），轮询那一路没有保护 -> 重启后轮询把窗口里的旧消息

    #    ⚠️ 留一个宽限 _START_GRACE：别把"启动瞬间刚发出来的消息"误杀（时钟误差 / 启动耗时）。
    _start_ts = rt.get_start_ts()
    if ts and _start_ts and ts < _start_ts - rt._START_GRACE and not rt.catchup.replaying():
        if not getattr(st, "_pre_start_logged", False):
            st._pre_start_logged = True                     # 每个群只 INFO 一次，其余进 debug
            rt.log.info(f"[{st.label}] ⏭️ 跳过启动前的旧消息（{via or '未知通道'} · 比启动早 "
                     f"{_start_ts - ts:.0f} 秒）：{(msg.get('content') or '')[:24]}")
        else:
            rt.log.debug(f"[{st.label}] 跳过启动前的旧消息（{msg.get('chan_uid')}）")
        # ⚠️ 顺手把**轮询游标**往前推（这些消息我们确定不处理了）：

        #    不会每 2 秒把同一批旧消息再扫一遍。
        if via == "live":
            try:
                _lid = int(str(msg.get("chan_uid") or "").split(":")[1])
            except (IndexError, ValueError):
                _lid = 0
            if _lid > int(st.last_id or 0):
                rt.catchup.note(st, _lid, msg)
        return

    # ⚠️ 去重必须在**任何 await 之前**完成（check + append 之间不能有 await），
    #    否则 SSE 和轮询同时到达时两个协程都会通过检查 -> 又回两遍。
    upgrading = False               # 是不是"第二份带了新触发信息"的补判
    if uid in st.seen and force:
        # 🔴 task-114：**冷却期排队补回**走这条路 —— 这条消息之前已经处理过一次
        #    （入过库、uid 也进过 seen），现在只是把"因为冷却没回成"的那次补上：
        #    跳过去重判断直接往下走，但**不再入库**（下面 remember 那处也跳过）。
        rt.log.debug(f"[{st.label}] 补回排队消息（跳过 seen 去重）：{uid}")
    elif uid in st.seen:
        # 🔴 task-98：同一条消息的**第二份**。两个通道信息量不同：SSE 那份没有 rawContent
        #    （看不出引用），轮询那份才有。如果这一份带了上次没能看到的触发信息

        if rt.looks_triggering(msg, raw_msg) and not st.triggered.get(uid):
            upgrading = True
            rt.log.info(f"[{st.label}] 🔁 同一条消息第二次到达（{msg.get('chan_uid')}），"
                     f"这次带了触发信息 -> 补一次判断（不会重复入库）")
        else:
            if via == "sse":
                # 🔁 这不是错误：SSE 与轮询各送一次、指纹相同 -> 只处理第一次。**它在证明去重是好的**（只回一遍）。
                rt.log.info(f"[{st.label}] 🔁 这句 SSE / 轮询各到了一次，去重生效、只回一遍（{msg.get('chan_uid')}）："
                         f"{(msg.get('content') or '')[:20]}")
            else:
                rt.log.debug(f"[{st.label}] 重复消息已忽略（{msg.get('chan_uid')}）")
            return
    else:
        st.seen.append(uid)

    # 轮询游标：只有 REST 那一路才有 localId（SSE 没有，所以不参与游标）
    # ⚠️ 补判那一趟**跳过游标**：它本来就是已经见过的消息，游标不该再挡它
    if via == "live" and not upgrading and not force:
        try:
            lid = int(str(msg.get("chan_uid") or "").split(":")[1])
        except (IndexError, ValueError):
            lid = 0
        if lid and lid <= st.last_id:
            return
        if lid:
            rt.catchup.note(st, lid, msg)

    # ---- 1) 先入库（按 st.gid，天然按群隔离）+ 登记图片索引（task-51）----
    # ⚠️ 补判那一趟**不再入库**：第一份已经存过了（uid 相同，再存也是同一条）
    # 🔴 task-114：冷却补回那一趟同理 —— 它本来就是从库里那条消息来的
    if not upgrading and not force:
        rt.remember(st, msg, raw_msg)

        #    写库在任务里、走 to_thread；它**绝不抛**，炼库炸了回复照走）。
        #    ⚠️ 只传 forge_kb 那一段配置（本模块不必知道 config 的整体形状）。
        #    ⚠️ 第一个参数是 **store**（不是 st=GroupState）—— 审计抓到过：传 st 会让 forge 每次
        #       抛 AttributeError（没有 kv_get），而「异常隔离」把它藏住了 -> 上线以来 100% 没炼成。
        #    ⚠️ 仍然**只传 forge_kb 那一段配置**（改成整份 CFG 会掉进 yaml 解析分支，

        rt.forge_kb.schedule(rt.store, msg, raw_msg, cfg=(rt.CFG.get("forge_kb") or {}))

    if rt.selfmsg.is_own(msg, gid):
        return

    content = (msg.get("content") or "").strip()

    # ---- 2) 判断触发 ----
    question = None
    _question_placeholder = False   # 2026-10-18：@ 没打字的占位文案，等取图结果再定
    trigger = ""
    image_raw = None

    if msg.get("textlike") and content:
        question = rt.wf.parse_mention(rt._appmsg_text(content), rt.NAMES)  # 引用消息 content 是 XML，先抽正文
        if question is not None:
            trigger = "@"
        elif rt.get_self_wxid() and raw_msg:
            quoted = rt.wf.quoted_sender(raw_msg)
            if quoted and quoted == rt.get_self_wxid():
                question = rt._appmsg_text(content)
                trigger = "引用"
            elif quoted:
                # 🔴 task-98：引用的不是自己 —— 以前这里是**静默跳过**，用户完全看不出为什么没回。
                #    留一行 info（引用消息本身不多，不会刷屏），以后用户自己就能判断。
                rt.log.info(f"[{st.label}] 📎 引用的是别人"
                         f"（{rt.display_name(quoted, st.names) or quoted}）-> 本条不触发")

    elif (rt.get_self_wxid() and raw_msg and not content
          and rt.wf.quoted_sender(raw_msg) == rt.get_self_wxid()):
        # 🔴 task-98：**引用了它但没带文字**（典型：引用它的表情/图片）—— 以前这种情况
        #    什么都不做（question 一直是 None -> 静默返回）。用户看到的就是"我引用了它，
        #    它不理我"。这里给一个明确的占位问题，让它照常回应。
        question = "（对方引用了我发的内容，但没打字）"
        trigger = "引用（无文字）"

    elif rt.is_image(msg) and raw_msg:
        quoted = rt.wf.quoted_sender(raw_msg)
        if rt.get_self_wxid() and quoted and quoted == rt.get_self_wxid():
            question = "（对方发了一张图，想让你看看）"
            trigger = "引用图片"
            image_raw = raw_msg
        else:
            rt.note_recent_image(st, raw_msg, rt.display_name(msg.get("sender") or "", st.names))
            rt.log.info(f"[{st.label}] 收到图片，先记下（等有人 @ 它时再一起用）")
            return

    if question is None or rt.catchup.hold(st, uid, ts, trigger=trigger):
        # 补拉：普通消息只记不回；@/引用且没有 reply_done 的必须补回一次。
        return

    # 🔴 task-98：标记"这条已经触发过" —— 第三份再到时不会再回一遍（去重 + 补判都要看它）
    st.triggered[uid] = True
    if len(st.triggered) > 1000:                   # 有界：超了就丢最早的一批
        for k in list(st.triggered)[:200]:
            st.triggered.pop(k, None)

    sender_raw = msg.get("sender") or ""
    speaker = rt.display_name(sender_raw, st.names) or sender_raw
    rt.log.info(f"[{st.label}] 收到 {trigger}  来自[{speaker}]：{question!r}")

    if not question:
        # 2026-10-18：文案等**取图结果**出来再定（图可能取得到）——
        # 之前这里直接写「拿不到图片」，结果图取到了、文案还在说看不到，自相矛盾。
        _question_placeholder = True
        question = "（对方 @ 了你但没打字）"

    # ---- 取图（按优先级）----
    # ① 这条消息**引用了**一张图 -> 用被引用的那张（最精准，用户要的就是"看这张"）
    # ② 内存里最近那张图（问题里提到看图 / 发图人就是提问人）
    # ③ 回 WeFlow 找最近那张（重启后内存会空）
    # 🔴 引用消息里的**文字**要带给模型（原来只有"引用了图片"才处理，文字被丢了）
    #    有引文时**不再去抓"最近那张图"** —— 用户在说那段话，不是在说图。
    # ✅ 用户自己打的那部分（引用原文还没拼进来）—— 判断"有没有在问图"只看它：

    _typed_question = question
    _qtext = rt.quoted_context(raw_msg, st.names) if raw_msg else ""
    if _qtext:
        question = f"{_qtext}{chr(10)}{question}"
        rt.log.info(f"📎 带上了引用内容：{_qtext[:60]}")

    # 统一成**列表**（可能一次带多张：用户连着发好几张时都要带上）
    if image_raw is not None and not isinstance(image_raw, list):
        image_raw = [image_raw]
    # ① 引用了**图片** -> 把被引用那张捞出来（最精准）
    _quoted_ids: set = set()
    if not image_raw and raw_msg:
        _q = await rt.quoted_image(st, raw_msg)
        if _q:
            image_raw = [_q]
            if rt._msg_id(_q):
                _quoted_ids.add(rt._msg_id(_q))

    # ②/③ 剩下的交给「图片跟着消息走」这套规则（task-59：只认**提问人自己**发的图）
    _no_img_wanted = bool(_qtext)   # 引用文字 -> 不自动带图；要看图请引用图/直接发图
    _kw = dict(asker=speaker, asker_wxid=sender_raw)

    _img_since = float(getattr(st, "last_sent_ts", 0.0) or 0.0)
    # 表情包默认不自动带；用户明确问“这个表情/表情包”，或直接 @ 但没打字时才允许。
    _allow_stickers = bool(_question_placeholder or rt._cue_hit(_typed_question))
    _picked, _why = rt.pick_images_for_turn(st, question, quote_text=_qtext,
                                         explicit=image_raw, cue_text=_typed_question,
                                         since=_img_since, allow_stickers=_allow_stickers, **_kw)
    if not _picked and not _no_img_wanted and trigger in ("@", "引用", "引用图片")             and rt.IMG_MODE == "message" and rt.IMG_BACKFILL and not image_raw:
        # 内存里没有（多半是刚重启）-> 回 WeFlow 找一遍提问人自己发的图，再选一次
        await rt.images_from_weflow_history(st, since=_img_since,
                                            allow_stickers=_allow_stickers, **_kw)
        _picked, _why = rt.pick_images_for_turn(st, question, quote_text=_qtext, explicit=None,
                                             cue_text=_typed_question, since=_img_since,
                                             allow_stickers=_allow_stickers, **_kw)
    image_raw = _picked
    # ---- 图是谁发的（task-74）----
    # ⚠️ 引用图那条路径（quoted_image）绕过了 pick_images_for_turn，_why 里没有来源信息，
    #    所以这里**统一**从 raw 消息本身推来源（引用那张由 _quoted_ids 标出来）。
    _img_note = rt.describe_image_sources(image_raw, st.names, asker=speaker,
                                       asker_wxid=sender_raw, quoted_ids=_quoted_ids)
    if _img_note:
        rt.log.info(f"🖼️ {_img_note}")
    if image_raw:
        rt.log.info(f"🖼️ 选中 {len(image_raw)} 张图（{_why}）")
    elif _qtext:
        rt.log.info(f"🖼️ 不带图（{_why}）")

    # 退回开关：img.mode=guess 时用老的猜测式（万一新逻辑有问题能一键回退）
    if rt.IMG_MODE == "guess" and not image_raw and not _qtext:
        image_raw = rt.recent_image_if_asked(st, question, asker=speaker) or []
        if not image_raw:
            image_raw = await rt.recent_image_from_weflow(
                st, question, asker=speaker, asker_wxid=sender_raw) or []

    # 2026-10-19 第二阶段：本轮闸门拆到 _gate_turn（行为逐字不变）
    if await rt._gate_turn(st, speaker, msg, raw_msg, question, trigger):
        return

    # ---- 3a) 娱乐命令：塔罗 / 运势 / 签到 ----
    #   2026-10-02 整体搬到 features/tarot/（走的还是下面 3a2 那条接缝，行为不变）。
    #   ⚠️ fun_hint 的初始化必须留着：接缝命中时会用 Reply(hint=...) 填它，最后的 AI 回复要用。
    fun_hint = ""

    # ---- 3a2) features 接缝：自包含的群内功能（小游戏等）—— 2026-10-01 ----
    #   🔴 这里是**新功能的唯一入口**（不要再往 handle 里塞逻辑）：
    #      feature 只能拿到注入的依赖（见 features/contract.py），禁止 import bot，
    #      所以它能脱离机器人单测、也能**整块删掉**而不影响机器人（回归：test_features_seam.py）。
    #   ⚠️ 全程吞异常 + warning：新功能绝不允许把回复链路弄挂。
    try:
        import games.host as _fh  # 懒加载：删掉 features/ 目录机器人照样启动
        _rep = await _fh.run(rt.store, st, speaker, question, rt.brain,
                             send=rt._send, send_image=rt.sender.send_image,
                             cfg=rt.CFG, logger=rt.log, on_image=rt.selfmsg.image_sent(rt.store, st))
    except Exception as _e:                  # noqa: BLE001
        rt.log.warning(f"features 接缝异常（忽略，不影响回复）：{type(_e).__name__}: {_e}")
        _rep = None
    if _rep is not None:
        # ⚠️ Reply.image（塔罗牌面）已在 features/host.run() 里**先发掉**了（先图后文）——这里只管文字。
        if getattr(_rep, "hint", ""):
            fun_hint = _rep.hint            # 交给 AI 生成话术（跟 fun 的"场景说明"同一条路）
        else:
            await rt._send(st, speaker, getattr(_rep, "text", ""), question, uid,
                           question_ts=msg.get("ts"))
            return

    # ---- 3b) 命令：@小助手 总结最近100条 ----
    cmd = rt.parse_command(question)
    if cmd and cmd[0] == "summarize":
        n = (cmd[1] or {}).get("n", 100)
        rt.log.info(f"[{st.label}] 📝 执行总结命令：最近 {n} 条")
        try:
            summary = await rt.run_summarize(rt.store, st.gid, n, rt.brain)
        except Exception as e:
            rt.log.error(f"总结失败: {e}", exc_info=True)
            summary = ""
        if not summary:
            rt.log.warning("总结结果为空，不回")
            return
        await rt._send(st, speaker, summary, question, uid, question_ts=msg.get("ts"))
        return

    # ---- 4) 取图（可能多张）----
    # 2026-10-19 第二阶段：取图/说明校准/占位文案收尾拆到 _fetch_turn_images（行为逐字不变）
    images, question, _img_note = await rt._fetch_turn_images(
        st, msg, raw_msg, speaker, sender_raw, _quoted_ids, _qtext,
        image_raw, _img_note, question, _question_placeholder,
        typed_question=_typed_question)
    # 🔴 2026-10-06：视觉描述已**整体删除** ✗（主模型直接收真图 ✓）—— 下面只保留 request_id 的创建时机理由。

    #    原来在下面生成前才建，而视觉任务在上面就起来了 -> 它继承到的 contextvar 是空的。
    #    （contextvar 按 asyncio 任务隔离，任务在创建时**拷贝**当前上下文 -> 必须先建再起任务。）
    rt.prompt_log.set_request_id(rt.prompt_log.new_request_id())
    # 🔴 2026-10-07：同轮把**真水位**（st.history 条数，28~48 循环）也挂进 contextvar ——
    #    记录带 window，列表显示「水位 41/48」（prompt 的 msgs 数恒 ≈ keep+系统段，不是水位）。
    try:
        rt.prompt_log.set_window(len(st.history))
    except Exception:                                # noqa: BLE001
        pass


    # 2026-10-19 第二阶段：检索块拆到 _build_turn_context（行为逐字不变）
    context = await rt._build_turn_context(st, speaker, sender_raw, question)

    # ---- 6) 生成 ----
    # 只在这一步拼「图是谁发的 + 图里是什么」；上面用过的 question（检索/命令/记忆）保持干净
    _reply_question = rt.build_reply_question(question, _img_note)   # 视觉描述已删：说明只保留「谁发的几张」元信息
    # 🔴 task-112：给这一轮请求一个 request_id —— 主回复 + 工具循环第二轮 + 每次重试换家共用它；
    #    下面 _send() 把机器人这条回复写库时也带上，网页才能"点这条回复看它当时的完整上下文"。
    #    ⚠️ contextvar 是**按 asyncio 任务隔离**的，两个群并发也不会串。
    # （request_id 已在上面创建 —— 检索/主回复/写库共用同一个 id，见那里的注释。）
    # 🔴 task-154：**每轮重读一次摘要** —— 用户手改后不必重启就生效。
    #    ⚠️ 内存那份只在启动(1930)/压缩后更新 -> 光改库，下一轮 prompt 里还是旧的。
    #    ⚠️⚠️ 三条红线：① 放在 **try 外面**（若放里面，kv 出错会被"生成失败"那个 except 吃掉
    #       -> 整个回复失败 + 发道歉，极难查）；② **整体 try/except 全包**（失败只用 warning，
    #       继续用内存里的旧摘要，绝不影响回复）；③ **变了才赋值**（正常轮次零副作用）。
    # 🔴 性能审计【中1】：这两个 kv_get 原来是**在协程里同步调**的 —— 而 store.kv_get 要拿


    #    最坏 1275ms，正好对上 index_interval=120s 的周期）。
    #    ⭐ 丢进线程就不占事件循环（和同文件别处查库的做法一致）。
    try:
        _s = (await rt.asyncio.to_thread(rt.store.kv_get, f"conv_summary:{st.gid}")) or ""
        if _s != st.summary:
            st.summary = _s
            try:
                _segs = rt.json.loads(
                    (await rt.asyncio.to_thread(rt.store.kv_get, f"conv_summary_segs:{st.gid}")) or "[]")
                st.summary_segs = (_segs if isinstance(_segs, list) and _segs
                                   else ([_s] if _s.strip() else []))
            except Exception:                              # noqa: BLE001
                st.summary_segs = [_s] if _s.strip() else []
            rt.log.info(f"[{st.label}] 📝 摘要被改过（{len(_s)} 字）-> 本轮已用新的")
    except Exception as e:                                 # noqa: BLE001
        rt.log.warning(f"重读摘要失败（继续用内存里那份）：{e}")
    try:
        # 历史 / 检索上下文里可能残留旧版模型吐出的 emit_answer 协议；
        # 先清掉，避免模型把协议格式当成 few-shot 继续模仿。
        _history = [dict(m, content=clean_model_reply(m.get("content")))
                    for m in st.history]
        _context = strip_embedded_protocol(context)
        reply = await rt.brain.reply(
            _reply_question, speaker,
            history=_history,
            context=_context,
            images=images or None,
            group_id=st.gid,
            summary=st.summary,
            hint=fun_hint,
            question_ts=msg.get("ts"),
        )
    except Exception as e:
        rt.log.error(f"生成失败: {e}", exc_info=True)
        # ⚠️ 失败后**不能静默** —— 你 @ 了它没回应，看起来就跟"随机装死"一样。

        #    但也不能每次都道歉刷屏（端点挂了会连发），所以加 60 秒冷却。
        now = rt.time.time()
        if now - rt._last_fail_notice > 60:
            rt._last_fail_notice = now
            await rt._send(st, speaker, "……我这边卡了一下，再说一遍？", question,
                           question_ts=msg.get("ts"),
                           history_question=_typed_question)
            # 🔴 2026-11-24（用户）：兜底话**也要写 reply_done**。这条分支原来故意不写，

            #    只发了这句兜底，重启补拉时被当成「没回过的 @」，33 分钟后当新消息答了一遍。
            #    兜底话本身就是「我已经应过声了」，再补答就是旧话重提。
            try:
                rt.catchup.mark_replied(rt.store, st.gid, uid)
            except Exception:                        # noqa: BLE001 - 标记失败不许影响主流程
                pass
        rt.prompt_log.clear_request_id()
        return

    # 最后一道：模型可能把原生 tool-call 协议直接当正文吐出来（emit_answer / function_call）。
    _raw_reply = reply
    reply = clean_model_reply(reply)
    if reply != _raw_reply:
        rt.log.warning(f"[{st.label}] 🧹 已清理模型回复（协议泄漏/重复尾段，{len(_raw_reply)} -> {len(reply)} 字）")
    if not reply:
        rt.prompt_log.clear_request_id()
        return

    #   标记只在**最终整段文本**里扫（不扫流式增量：半截标记会误判）；出现多次也只开一局。
    _bj_deal = ""
    try:
        from games import blackjack as _bj
        if _bj.BJ_MARK in reply:
            reply = reply.replace(_bj.BJ_MARK, "").strip()
            _ctx = rt._features_ctx(rt.store, st, speaker, rt.brain)
            if _ctx is not None:
                _bj_deal = str(getattr(await _bj.ai_start(_ctx), "text", "") or "")
    except Exception as _e:                  # noqa: BLE001
        rt.log.warning(f"AI 兜底开局失败（忽略，不影响回复）：{type(_e).__name__}: {_e}")
    await rt._send(st, speaker, reply, question, uid,
                   question_ts=msg.get("ts"),
                   history_question=_typed_question)          # AI 的话先发（标记已删掉）
    if _bj_deal:
        await rt._send(st, speaker, _bj_deal, question, uid,
                       question_ts=msg.get("ts"),
                       history_question=_typed_question)   # 再开局播报（一条，走现有 _send）
    rt.prompt_log.clear_request_id()
