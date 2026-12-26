/* ==========================================================================
   pages/49-summary.js —— 群聊摘要（编辑）
   来源：原 admin/web/app.js 第 6077-6173 行（共 97 行），按原文件顺序原样切出，逻辑零改动。
   加载顺序见 admin/web/index.html；经典 script（非 ES module / 无构建）。
   ⚠️ 文件头这条 'use strict' 是拆分为多文件后补的：原单文件的 directive 只作用于单个 script，
      拆开后每个文件各声明一次，才能保持与原来一致的严格模式（行为不变）。
   ========================================================================== */
'use strict';

/* ------------------------------------------------------------------ 群聊摘要（task-146）
   用户问：「这个 summary 我可以看见它 summary 的内容吗？」
   契约（a-store 定）：GET /api/summary -> {items:[{group, group_name, chars, updated_at, has_summary, text}], groups, count, available}
   · has_summary=false -> 显示「还没有摘要（对话攒够长才会生成）」（不用猜是"没有"还是"真空"）
   · updated_at=0 -> 显示「未知」（别显示 1970）
   · ⚠️ 后端还没上线 -> **整块隐藏**（不占版面、不放空框）—— 和 task-138 那套一个思路 ✓ */
function summaryWhen(ts) {
  if (!ts) { return '未知'; }
  try { return klWhen(ts); } catch (e) { return '未知'; }
}
/* 2026-12-06（用户：「也不是两个群都独立出来 反而可以做成仪表盘那种切换群聊的方式」）：
   摘要不再"一个群一张可编辑卡"，而是**一行一个群**（名字 + 字数 + 更新时间）。
   点这一行 = 切到那个群（整页跟着换，见 56-prompts.js::promptGroupSet）。
   ⚠️ 编辑入口不在这里 —— 按用户要求搬到了「最近一次压缩 → 当前摘要全文」里面。 */
/* 摘要区的两处点击（委托一次，规范 §11.22）：
   ① 点某个群那一行 -> 整页切到那个群（记录列表 + 摘要 + 最近一次压缩 一起换）；
   ② 点「编辑这份摘要」-> 打开编辑弹窗（**全页唯一的摘要编辑入口**）。 */
/* 人设页「后台摘要卡」的列表仍然用这张卡（上下文页已经不再有摘要卡，见下方 loadSummary 注释）。
   ⚠️ 别删：21-persona.js::loadSummaryCard 直接调它；删了人设页那块就静默变空。 */
function summaryCard(it) {
  var name = it.group_name || it.group || '(未知群)';
  var gid = it.group || '';
  var has = (it.has_summary !== false) && !!(it.text || '').trim();
  var editBtn = '<button class="sec mini u-ml-auto" data-sumedit="' + esc(gid) + '">编辑</button>';
  if (!has) {
    return '<div class="sum-row"><b>' + esc(name) + '</b>'
      + '<span class="hint u-m0">还没有摘要（对话攒够长才会生成）</span>' + editBtn + '</div>';
  }
  return '<div class="sum-row sum-card"><details style="flex:1;min-width:0"><summary><b>' + esc(name) + '</b>'
    + '<span class="hint u-m0">' + fmt(it.chars || (it.text || '').length) + ' 字 · 更新 '
    + esc(summaryWhen(it.updated_at)) + '</span></summary>'
    + '<div class="sum-text">' + esc(it.text || '') + '</div></details>' + editBtn + '</div>';
}
function bindSummaryClicks() {
  var host = $('#prSummary');
  if (!host || host._sbound) { return; }
  host._sbound = true;
  host.addEventListener('click', function (ev) {
    var t = ev.target;
    if (!t || !t.closest) { return; }
    var pick = t.closest('[data-sumsel]');
    if (pick) { promptGroupSet(pick.getAttribute('data-sumsel') || ''); return; }
    var edit = t.closest('[data-sumedit]');
    if (edit) { openSummaryEdit(edit.getAttribute('data-sumedit') || ''); }
  });
}

/* 选中某个群时：这一块只显示**这个群**的摘要全文（只读）；改它去下面的「当前摘要全文」 */

var SUM = { items: [] };                 // task-152②：编辑弹窗要预填"当前这份"，所以缓存住
function summaryOf(gid) {
  for (var i = 0; i < SUM.items.length; i++) { if ((SUM.items[i].group || '') === gid) { return SUM.items[i]; } }
  return null;
}
function openSummaryEdit(gid) {
  var it = summaryOf(gid) || {};
  SUM.edit = gid;
  $('#sumModalTitle').textContent = '编辑群聊摘要 · ' + (it.group_name || gid || '默认群');
  $('#sumText').value = it.text || '';
  $('#sumErr').textContent = '';
  $('#sumCount').textContent = ($('#sumText').value.length) + ' 字';
  openModal('sumModal');
  setTimeout(function () { $('#sumText').focus(); }, 40);
}
function saveSummaryEdit() {
  var txt = $('#sumText').value;
  var it = summaryOf(SUM.edit) || {};
  var hadText = !!((it.text || '').trim());
  var doPut = function () {
    /* 审计 A22：不再裸 disabled —— asAction 管在途锁（双击只有一次 PUT）+ 转圈换文案 + 一定恢复。 */
    var act = asAction($('#sumSave'), '保存中…');
    if (!act) { return; }
    send('PUT', '/api/summary', { group: SUM.edit || '', text: txt }).then(function (r) {
      act.end();
      closeModal('sumModal');
      afterWrite('摘要已保存（' + fmt((r && r.chars) || txt.length) + ' 字）—— 下次压缩会基于你这份继续合并');
      /* 2026-12-06：两处都要刷 —— 摘要区（字数/全文）和「最近一次压缩 → 当前摘要全文」 */
      try { loadSummaryEvent('#sumEventBox'); } catch (e) { /* 事件块坏了不挡保存反馈 */ }
      return loadSummary();                 // ⭐ 立刻刷新那一块（新字数 / 新内容）
    }).catch(function (e) {
      act.end();
      var msg = String((e && e.message) || e);
      // ⚠️ 太长（400）-> **把后端的话原样显示出来**（别静默）
      $('#sumErr').textContent = msg;
    });
  };
  // ⭐ 清空要二次确认：手滑删光 -> 摘要没了 -> 机器人会忘掉之前记的（不易察觉）
  if (!txt.trim() && hadText) {
    confirmDialog({
      title: '确定清空这份摘要？',
      body: '清空后<b>机器人会忘掉之前记的那些旧事</b>（它下次压缩时就从空的开始）。<br>这一步不容易撤销，确定吗？',
      okText: '清空', danger: true
    }).then(function (ok) { if (ok) { doPut(); } });
    return;
  }
  doPut();
}

/* ------------------------------------------------------------------ 摘要压缩 = 独立「后台事件」（2026-10-30 方案 A）
   契约 §7：摘要不属于 R1~R4；记录 kind=summary；详情显示当前摘要、上一轮摘要、
   压缩消息范围、前后字数、模型、耗时；在上下文页/人设页都作为**独立事件**展示。
   数据只读：/api/prompts?kind=summary + /api/prompts/detail（老后端没接口就明说没有）。 */
function parseSummaryRecord(rec) {
  rec = rec || {};
  var msgs = rec.msgs || [];
  var userMsg = '';
  for (var i = msgs.length - 1; i >= 0; i--) {
    if ((msgs[i] || {}).role === 'user') { userMsg = String(msgs[i].content || ''); break; }
  }
  var prev = String(rec.summary_before || rec.prev_summary || '');
  var incoming = String(rec.summary_input || '');
  var MK = '【需要一起压缩的新对话】';
  if (!incoming) {
    var at = userMsg.indexOf(MK);
    if (at >= 0) {
      incoming = userMsg.slice(at + MK.length).replace(/^\s*\n?/, '');
      if (!prev) {
        var pm = userMsg.match(/【更早的备忘】\s*\n?([\s\S]*?)\n\s*【需要一起压缩的新对话】/);
        if (pm) { prev = String(pm[1] || '').trim(); }
      }
    } else {
      incoming = userMsg;
    }
  }
  var lines = incoming.split('\n').filter(function (ln) {
    return /^(我|对方|用户|助手|模型)：/.test(String(ln || '').trim());
  });
  var current = String(rec.summary_after || rec.reply || '');
  return {
    group: String(rec.group || ''),
    current: current,
    prev: prev,
    incoming: incoming,
    rangeMsgs: Number(rec.range_msgs || lines.length || 0),
    rangeChars: Number(rec.range_chars || incoming.length || 0),
    charsBefore: Number(rec.chars_before || prev.length || 0),
    charsAfter: Number(rec.chars_after || current.length || 0),
    model: String(rec.model || ''),
    provider: String(rec.provider || ''),
    elapsed: rec.elapsed,
    ts: rec.ts || 0,
    ok: rec.ok !== false,
    error: String(rec.error || ''),
    usage: rec.usage || {}
  };
}
function summaryEventHtml(ev, win, day, editable) {
  ev = ev || {};
  win = win || {};
  var when = ev.ts ? summaryWhen(ev.ts) : '未知';
  if (day) {
    /* 日期已经单独显示（最近日期），这里只留时间，避免「2026-10-29 · 2026-10-30 01:15」重复 */
    when = when.replace(/^\d{4}-\d{2}-\d{2}\s*[·]?\s*/, '');
  }
  var head = '<div class="sum-event-h"><b>最近一次压缩</b>'
    + '<span class="badge mini">后台事件</span>'
    + '<span class="badge ' + (ev.ok ? 'ok' : 'bad') + ' mini">' + (ev.ok ? '成功' : '失败') + '</span>'
    + '<span class="hint u-m0 u-ml-auto">'
    + (day ? esc(day) + ' · ' : '') + esc(when) + '</span></div>';
  var kv = '<div class="sum-event-kv">'
    + '<span>当前摘要（压缩后）</span><span>' + fmt(ev.charsAfter) + ' 字'
      + (ev.current ? (' · ' + esc(ev.current.replace(/\s+/g, ' ').slice(0, 80))) : '（空）') + '</span>'
    + '<span>上一轮摘要（压缩前）</span><span>' + fmt(ev.charsBefore) + ' 字'
      + (ev.prev ? '' : '（没有上一轮）') + '</span>'
    + '<span>压缩范围</span><span>' + fmt(ev.rangeMsgs) + ' 条消息 · ' + fmt(ev.rangeChars) + ' 字</span>'
    + '<span>压缩水位</span><span>' + fmt(win.trigger || 0) + ' 条（' + fmt(Math.round((win.trigger || 0) / 2)) + ' 轮）满即压缩 / 保留 ' + fmt(win.keep || 0) + ' 条（' + fmt(Math.round((win.keep || 0) / 2)) + ' 轮）</span>'
    + '<span>模型</span><span>' + esc(ev.provider ? (ev.provider + ' / ') : '') + esc(ev.model || '—') + '</span>'
    + '<span>耗时</span><span>' + (ev.elapsed != null ? Number(ev.elapsed).toFixed(2) + ' s' : '—') + '</span>'
    + (ev.error ? ('<span>错误</span><span class="bad">' + esc(ev.error.slice(0, 160)) + '</span>') : '')
    + '</div>';
  /* 2026-12-06（用户：「把编辑功能移动到最近一次压缩里面的 当前摘要全文 里面」）：
     编辑入口就放在这里 —— 全页**只此一个**（群摘要那边只读，带一句提示指过来）。 */
  var detail = '<details class="ctxv2-drop"><summary>当前摘要全文 ▸ 展开</summary>'
    + (ev.group && editable
        ? ('<div class="sum-edit-row"><button type="button" class="sec mini" data-sumedit="'
           + esc(ev.group) + '">编辑这份摘要</button>'
           + '<span class="hint u-m0">改完保存 → 下一轮回复起用新的（清空会二次确认）</span></div>')
        : '')
    + '<pre class="ctxv2-pre">' + esc(ev.current || '（空）') + '</pre></details>';
  if (ev.prev) {
    detail += '<details class="ctxv2-drop"><summary>上一轮摘要（压缩前）▸ 展开</summary>'
      + '<pre class="ctxv2-pre">' + esc(ev.prev) + '</pre></details>';
  }
  if (ev.incoming) {
    detail += '<details class="ctxv2-drop"><summary>这次被压缩的对话（' + fmt(ev.rangeChars) + ' 字）▸ 展开</summary>'
      + '<pre class="ctxv2-pre">' + esc(ev.incoming.slice(0, 4000)) + '</pre></details>';
  }
  return head + kv + detail;
}
/* 2026-10-30（审计 B7）：找**最近一条** summary，不只看当天/最新一天 —— 逐日往前找（最多 14 天）。
   /api/prompts 的默认 date 是「最近有记录的一天」，但那天可能只有 reply、没有 summary。 */
/* 2026-12-06（用户：「切换的慢 需要等待加载」+「切换快了…最近一次压缩/上一轮/被压缩对话都丢失掉」）：
   ① 慢：原来是 /dates + 逐日扫 kind=summary + /detail 三段（最多 14 次请求）；
      现在服务端一次扫完：GET /api/prompts/summary_latest?group=… 直接回整条记录（1 次请求）。
   ② 丢：切群时两路并发（loadSummary 里一次 + promptGroupSet 又调一次）互相覆盖，
      而且没有令牌 —— 旧群的响应会盖到新群上。现在：单入口 + ticket 令牌 + 按群缓存，
      切回来先用缓存渲染（0 等待），15 秒内不重复请求、过期则先画旧值再后台刷新。 */
var SUM_EVENT_TTL_MS = 90000;
SUM.eventCache = SUM.eventCache || {};

/* 没有压缩记录时的兜底：用 /api/summary 缓存里这个群的当前摘要（照样能编辑） */
function summaryFallbackHtml(gid) {
  var one = null;
  for (var i = 0; i < (SUM.items || []).length; i++) {
    if ((SUM.items[i].group || '') === gid) { one = SUM.items[i]; break; }
  }
  var txt = one ? String(one.text || '') : '';
  var has = !!txt.trim();
  return '<div class="sum-event-h"><b>最近一次压缩</b><span class="badge mini">后台事件</span></div>'
    + '<div class="hint u-m0">' + (has
        ? '这个群还没有压缩记录 —— 下面是现有的当前摘要。'
        : '这个群还没有摘要（对话攒够水位才会生成；也可以直接手写一份）。') + '</div>'
    + (gid
        ? ('<details class="ctxv2-drop"><summary>当前摘要全文 ▸ 展开</summary>'
           + '<div class="sum-edit-row"><button type="button" class="sec mini" data-sumedit="'
           + esc(gid) + '">编辑这份摘要</button>'
           + '<span class="hint u-m0">改完保存 → 下一轮回复起用新的（清空会二次确认）</span></div>'
           + '<pre class="ctxv2-pre">' + esc(has ? txt : '（空）') + '</pre></details>')
        : '');
}

function loadSummaryEvent(hostSel) {
  var host = $(hostSel || '#sumEventBox');
  if (!host) { return Promise.resolve(); }
  var editable = hostSel !== '#sumBgEvent';
  var gid = (typeof PR !== 'undefined' && PR.group) ? PR.group : '';
  var key = (hostSel || '#sumEventBox') + '|' + gid;
  var tk = ticket('sumEvent:' + key);
  var hit = SUM.eventCache[key];
  var fresh = hit ? (Date.now() - hit.ts) : 1e9;
  if (hit && fresh < SUM_EVENT_TTL_MS) {
    /* 切回来：先把缓存画上（0 等待），很新就不再请求 */
    patchHtml(host, hit.html);
    bindSummaryClicks();
    if (fresh < 15000) { return Promise.resolve(); }
  } else {
    patchHtml(host, '<div class="sum-event-h"><b>最近一次压缩</b><span class="badge mini">后台事件</span></div>'
      + '<div class="hint u-m0">正在读取…</div>');
  }
  return Promise.all([
    get('/api/prompts/summary_latest?group=' + encodeURIComponent(gid)).catch(function () { return {}; }),
    get('/api/summary_window').catch(function () { return {}; })
  ]).then(function (r) {
    /* 令牌：用户已经切到别的群了 -> 这份响应作废（这就是"切快了丢信息"的根因） */
    if (!ticketOk('sumEvent:' + key, tk)) { return; }
    var latest = r[0] || {};
    var win = r[1] || {};
    var rec = latest.item;
    var html = rec
      ? summaryEventHtml(parseSummaryRecord(rec), win, latest.date || '', editable)
      : summaryFallbackHtml(gid);
    patchHtml(host, html);
    bindSummaryClicks();
    SUM.eventCache[key] = { html: html, ts: Date.now() };
  }).catch(function (e) {
    var msg = String((e && e.message) || e);
    if (!ticketOk('sumEvent:' + key, tk)) { return; }
    patchHtml(host, ('<div class="sum-event-h"><b>最近一次压缩</b><span class="badge mini">后台事件</span></div>'
      + '<div class="hint u-m0">' + (/404|not found/i.test(msg)
        ? '后端还没上线压缩记录接口（等它更新后刷新即可）'
        : ('读取失败：' + esc(msg))) + '</div>'));
  });
}
/* 读取成功后把“读取失败”那句擦掉（只擦失败提示，绝不擦掉“已保存：…”那种正向反馈）。 */
function sumHintClearErr(sel) {
  var h = $(sel);
  if (h && /读取失败/.test(String(h.textContent || ''))) { h.textContent = ''; h.className = 'hint u-m0'; }
}
/* 2026-12-06 v3（用户：「把这个单独可编辑的卡片去掉 可编辑功能直接放在下面的当前摘要全文部分」）：
   上下文页不再有「群摘要卡」—— 这里只做两件事：
     ① 把 /api/summary 缓进 SUM.items（事件块没有压缩记录时用它兜底显示"当前摘要"）；
     ② 刷新这个群的「最近一次压缩」（当前摘要全文 + 编辑入口都在里面）。
   ⚠️ 压缩水位 / 群聊背景 输入框只在人设页（#sumBg*），这里不再读也不再写。 */
function loadSummary() {
  return get('/api/summary').then(function (d) {
    SUM.items = (d && d.items) || [];
    var gid = (typeof PR !== 'undefined' && PR.group) ? PR.group : '';
    var one = null;
    for (var i = 0; i < SUM.items.length; i++) {
      if ((SUM.items[i].group || '') === gid) { one = SUM.items[i]; break; }
    }
    var hint = $('#sumHint');
    if (hint) {
      hint.textContent = one
        ? ('当前摘要 ' + fmt(one.chars || (one.text || '').length) + ' 字 · 更新 ' + summaryWhen(one.updated_at))
        : '';
    }
    var host = $('#prSummary');
    if (host) { host.style.display = ''; }
    /* 2026-12-06：这里**不再**顺手调 loadSummaryEvent —— 两件事并行才对：
       /api/summary 只负责「当前摘要 N 字」和兜底文案，事件块由调用方并行拉（它更慢）。
       串起来会让切群先等 /api/summary 再开始拉事件，白白多等一拍。 */
  }).catch(function (e) {
    var msg = String((e && e.message) || e);
    var host = $('#prSummary');
    if (/404|not found/i.test(msg)) { if (host) { host.style.display = 'none'; } return; }
    if (host) { host.style.display = ''; }
    var hint = $('#sumHint');
    if (hint) { hint.textContent = '读取失败：' + msg; }
  });
}
