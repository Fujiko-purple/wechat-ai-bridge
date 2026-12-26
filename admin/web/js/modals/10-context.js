/* ==========================================================================
   modals/10-context.js —— 上下文弹窗：入口 / 取数缓存 / 事件绑定 / 兜底
   2026-12-06（技术债二期 · 单一实现 · 方案 A）：这个弹窗原来**同时加载两套完整实现** ——
     · 旧版 = 本文件里那 1135 行渲染器（.pr-* / .prompt-* 类名）
     · 新版 = js/modals/context/10-v2.js（.ctxv2-* 类名）
   旧版靠 window.CtxUIv2 里的一个开关函数把渲染让给新版，而那个开关只在「window 上一个全局布尔 === false」
   或「地址栏带旧版查询参数」时返回 false —— 这两个条件**从未被用过**，于是旧版 47 个渲染函数
   （合计 1135 行）是**纯死代码**：新版对它们的引用数为 0。
   ⭐ 现在只留 v2 一套。本文件从此只有四件事：
     ① 入口：openRequestContext（最近消息 / 收录日志）/ openPromptDetail（上下文列表）
     ② 取数缓存：PR_REQ_CACHE / PR_DETAIL_CACHE（秒开 + 工具轮中途快照不缓存）
     ③ 事件绑定：initPromptsTab()（页面级 + 通用，一次绑一次）
     ④ 兜底：v2 渲染抛错时把**后端原文**贴出来（可审计，不是第二套 UI）
   ⚠️ 这些符号**别的文件在用**，删了会 ReferenceError（每个符号上方都写了谁在用）：
     PR_HILITE_MS、prGroupDisplay、openPromptDetail、prefetchPromptRequest、openRequestContext、
     fetchPromptRequest + PR_REQ_CACHE / PR_DETAIL_CACHE / PR_REQ_TTL / prRoundCacheable /
     prRoundCacheGet、initPromptsTab、closePromptModal。
   ========================================================================== */
'use strict';

/* ---------- 钉住的头（#prModalTitle / #prModalSub / #prModalMeta / #prModalFoot）----------
   v2 渲染成功后自己会重写这四行；这里留着是给「弹窗先开、数据后到」的骨架用。 */
function prSetHead(title, sub, meta, foot) {
  if ($('#prModalTitle')) { $('#prModalTitle').textContent = title || '上下文详情'; }
  if ($('#prModalSub')) { $('#prModalSub').textContent = sub || ''; }
  if ($('#prModalMeta')) { $('#prModalMeta').textContent = meta || ''; }
  if ($('#prModalFoot')) { $('#prModalFoot').textContent = foot || ''; }
}

function prGroupDisplay(gid) {
  gid = String(gid || '');
  if (!gid) { return '(无群)'; }
  var g = groupById(gid);
  return g ? groupLabel(g) : gid;
}

function prCoordLine(rec) {
  var day = String((rec && rec.date) || '');
  var hm = String((rec && rec.time) || '').split(' ')[1] || '';
  var bits = [String((day + ' ' + hm).trim() || '—')];
  bits.push(prGroupDisplay((rec && rec.group) || ''));
  bits.push(String((rec && rec.speaker) || '—'));
  bits.push(((rec && rec.provider) || '—') + ' / ' + ((rec && rec.model) || '—'));
  return bits.join(' · ');
}
/* 用量：入 N / 出 N · N 条消息 · N 字 · N s（骨架头用；v2 会换成整轮聚合） */
function prUsageLine(rec) {
  var out = [];
  if (rec && rec.usage) {
    out.push('入 ' + fmt(rec.usage.prompt || 0) + ' tok / 出 ' + fmt(rec.usage.completion || 0) + ' tok');
  }
  if (rec && rec.msgs_count != null) { out.push(fmt(rec.msgs_count) + ' 条消息'); }
  out.push(fmt((rec && rec.chars) || 0) + ' 字');
  if (rec && rec.elapsed != null) { out.push(String(rec.elapsed) + ' s'); }
  return out.join(' · ');
}
/* 🔴 深链 #kb/<id> 落位后高亮多久（毫秒）。
   ⚠️ 这个常量**不属于上下文弹窗**：js/pages/20-kb.js 的 kbOpenDeep() 在用（PR_HILITE_MS）。
      2026-12-06 收敛时按原样留在这里，别跟着旧渲染器一起删。 */
var PR_HILITE_MS = 3500;

/* ============================ 兜底（可审计，不是第二套 UI）============================
   方案 A 只留 v2 一套渲染。但「渲染器自己炸了」永远可能发生（数据形状变了 / v2 脚本没加载上），
   那种时候**不许白屏、不许只留一句「出错了」** —— 用户要能看见后端到底返回了什么，
   我们才可能照着它修。所以这里只做一件事：失败原因 + 后端原文 JSON 的前 4000 字。
   ⚠️ 纪律：这不是第二套 UI —— 没有布局、没有交互、没有分栏，只有 <pre> 原文。
      任何「顺手把它画好看点」的改动都是在复活第二套实现，一律拒绝。 */
function prRenderFailed(d, err, rid) {
  var msg = (err && err.message) ? String(err.message) : String(err || '未知错误');
  var raw = '';
  try {
    raw = JSON.stringify(d, null, 2) || '';
  } catch (e) {
    raw = '（这份数据没法序列化成 JSON：' + String((e && e.message) || e) + '）';
  }
  if (window.console && console.warn) { console.warn('[ctx] 渲染失败，落到可审计兜底：', err); }
  prSetHead('上下文渲染失败', rid || '', '', '记录：' + (rid || '—'));
  patchHtml($('#prModalBody'),
    '<div class="hint" style="color:var(--bad,#e66)">这一轮的上下文渲染失败：' + esc(msg) + '</div>'
    + '<pre style="white-space:pre-wrap;word-break:break-word;margin:8px 0 0;padding:10px 12px;'
    + 'background:var(--panel2);border:1px solid var(--line);border-radius:8px;'
    + 'font-size:var(--fs-xs);line-height:1.6">' + esc(raw.slice(0, 4000)) + '</pre>');
  try { openModal('prModal'); } catch (e2) { /* 骨架不在：什么都不做 */ }
}


function prRecordAsRequest(rec, date, line) {
  if (!rec || typeof rec !== 'object') { return null; }
  var hasMsgs = (rec.msgs instanceof Array) && rec.msgs.length > 0;
  var hasText = !!String(rec.reply || '').trim();
  var hasStruct = !!(rec.kb_plan || rec.kb_hits || rec.kb_inject || rec.trace
    || rec.retrieval_trace || rec.tool_plan || rec.memory_judge || rec.memory_close);
  if (!hasMsgs && !hasText && !hasStruct) { return null; }
  var rid = String(rec.request_id || '').trim();
  if (!rid) {
    var _d = String(rec.date || date || '').trim();
    var _l = String(rec.line != null ? rec.line : (line != null ? line : '')).trim();
    rid = (_d && _l) ? (_d + '#' + _l) : ('legacy#' + (_d || _l || 'record'));
  }
  var out = {
    items: [rec],
    request_id: rid,
    kinds: [String(rec.kind || '')],
    legacy_single: true      /* 只影响 v2 的单条老记录分支（见 10-v2.js build() 那 10 行） */
  };
  if (rec.speaker) { out.message = { speaker: rec.speaker }; }
  return out;
}

function openPromptDetail(date, line) {
  /* 🔴 2026-10-06 秒弹改造：① 弹窗**先开**（头部用列表已知信息先填，正文骨架）
     ② detail / 整轮都带缓存（第二次点击 0ms）③ 卡片 hover 已预取整轮 —— 见 PR_REQ_CACHE。 */
  var item = null;
  (PR.items || []).forEach(function (x) {
    if (String(x.line) === String(line) && PR.date === date) { item = x; }
  });
  prSetHead('上下文详情 · ' + promptKindLabel(item && item.kind || ''),
    (item ? (prGroupDisplay(item.group) + ' · ' + (item.speaker || '') + ' · '
      + fmt(item.chars || 0) + ' 字 / ' + fmt(item.msgs_count || 0) + ' 条') : ''),
    '', '记录：' + date + ' 第 ' + line + ' 行');
  patchHtml($('#prModalBody'), '<div class="empty">正在加载这条记录…</div>');
  openModal('prModal');
  var draw1 = function (rec) {
    /* 有 request_id：交给整轮视图（同一套 v2），停在点的那种调用上。
       （一轮可能有多次调用：检索规划 / 工具规划 / 主回复 / 记忆判断 —— 那是整轮才看得见的东西。） */
    if (rec && rec.request_id) { return openRequestContext(rec.request_id, rec.kind); }
    /* 老记录（没有 request_id）：合成请求形状后**仍然走 v2**，不许回退旧渲染。 */
    var synth = prRecordAsRequest(rec, date, line);
    if (!synth) {
      prRenderFailed(rec, new Error('这条记录没有可渲染的字段（msgs / reply / 检索明细 全空）'),
        date + ' 第 ' + line + ' 行');
      return null;
    }
    prSetHead('上下文详情 · ' + promptKindLabel(rec.kind), prCoordLine(rec), prUsageLine(rec),
      '记录：' + (rec.date || date) + ' 第 ' + (rec.line != null ? rec.line : line) + ' 行');
    try {
      window.CtxUIv2.render(synth, synth.request_id, rec.kind);
    } catch (e) {
      prRenderFailed(synth, e, synth.request_id);
    }
    return null;
  };
  var key = date + ':' + line;
  var hit = PR_DETAIL_CACHE[key];
  if (hit && !hit.then) { return Promise.resolve(draw1(hit)); }             // ★ 缓存命中：同步秒开
  var p = hit || get('/api/prompts/detail?date=' + encodeURIComponent(date)
                      + '&line=' + encodeURIComponent(line));
  if (!hit) {
    PR_DETAIL_CACHE[key] = p;
    p.catch(function () { delete PR_DETAIL_CACHE[key]; });   // 失败清缓存（下次可重试）
  }
  return p.then(draw1).catch(function (e) {
    patchHtml($('#prModalBody'), '<div class="empty">读不到这条记录：' + esc(e.message) + '</div>');
  });
}


var PR_REQ_CACHE = {};
var PR_DETAIL_CACHE = {};

var PR_REQ_TTL = 20000;
function prRoundCacheable(d) {
  var items = (d && d.items) || [];
  for (var i = items.length - 1; i >= 0; i--) {
    if (items[i] && items[i].kind === 'reply') {
      return !!String(items[i].reply || '').trim();
    }
  }
  return true;                     /* 没有 reply（纯规划轮）-> 正常，可缓存 */
}
function prRoundCacheGet(rid) {
  var h = PR_REQ_CACHE[rid];
  if (!h || h.then || !h.ts) { return null; }
  if ((Date.now() - h.ts) > PR_REQ_TTL) { delete PR_REQ_CACHE[rid]; return null; }
  return h.d;
}
function fetchPromptRequest(rid) {
  var hit = prRoundCacheGet(rid);
  if (hit) { return Promise.resolve(hit); }
  var p = get('/api/prompts/request?request_id=' + encodeURIComponent(rid))
    .then(function (d) {
      if (prRoundCacheable(d)) { PR_REQ_CACHE[rid] = { ts: Date.now(), d: d }; }
      else { delete PR_REQ_CACHE[rid]; }        /* 工具轮中途的快照：不缓存 */
      return d;
    })
    .catch(function (e) { delete PR_REQ_CACHE[rid]; throw e; });
  PR_REQ_CACHE[rid] = p;                        /* pending 去重（并发只发一次） */
  return p;
}
function prefetchPromptRequest(rid) {
  /* ⚠️ js/pages/56-prompts.js 的卡片 hover 在用它（预取）。失败故意静默 ——
     真正的入口 openRequestContext() 会再拉一次并把人话写进弹窗（那里不吞）。
     预取失败在这里报错等于用户还没点就看到一条红字。这是「静默 catch」唯一允许出现的地方。 */
  if (rid) { fetchPromptRequest(rid).catch(function () {}); }
}

function openRequestContext(rid, preferKind, pre, backLogId) {
  /* 2026-10-31：从收录日志进来时，把日志 id 带进上下文弹窗；
     底部「返回收录日志」可回到那张新增卡片，而不是只能关掉重开。 */
  window.__kbBackLog = backLogId || null;
  var _back = document.getElementById('prBackKb');
  if (_back) { _back.hidden = !backLogId; }
  /* task-112：从【最近消息】里某条机器人回复点进来 —— 看这一轮的**所有**调用。
     主回复 + 工具循环第二轮 + 每次重试换家（同一 request_id）。
     🔴 2026-12-06（方案 A · 单一实现）：渲染只有 v2 一套 —— 不再有开关、不再有旧版回退；
        真出异常就落到可审计兜底（把后端原文贴出来），那是「审计证据」，不是第二套 UI。 */
  var draw = function (d) {
    if (!((d && d.items) || []).length) {
      /* 空轮：先说清「为什么没有」，别让 v2 的「只有后台事件」把人误导。 */
      prSetHead('这一轮的上下文', rid, '', '记录：' + rid);
      patchHtml($('#prModalBody'),
        '<div class="empty">没找到这一轮的记录 —— 可能是 7 天前的（已被清理），或者当时没开记录开关</div>');
      openModal('prModal');
      return d;
    }
    try {
      window.CtxUIv2.render(d, rid, preferKind);
    } catch (e) {
      prRenderFailed(d, e, rid);
    }
    return d;
  };
  var cached = (pre && pre.items && prRoundCacheable(pre)) ? pre : prRoundCacheGet(rid);   /* 🔴 预取数据同样要过闸：工具轮中途的 pre 也不能直接用 */
  if (cached && !cached.then) { return Promise.resolve(draw(cached)); }   // ★ 缓存命中：同步秒开
  prSetHead('这一轮的上下文', '正在加载 ' + rid + ' …', '', '记录：' + rid);
  patchHtml($('#prModalBody'), '<div class="empty">正在加载这一轮的记录…</div>');
  openModal('prModal');
  return fetchPromptRequest(rid).then(draw).catch(function (e) {
    patchHtml($('#prModalBody'), '<div class="empty">读不到这一轮的上下文：' + esc(e.message) + '</div>');
  });
}

function initPromptsTab() {
  /* 2026-12-06（单一实现）剪枝：只服务旧渲染的绑定全删了 ——
     resize -> 右栏定位 / body 上「切换调用 + 开关右栏」的委托 / 分区导航点击 /
     正文 scroll -> 钉住条阴影同步 / 正文 click 的四类折叠委托（[data-pclamp] /
     [data-prold]/[data-prdrop] / [data-prall]）/#prModal 的 MutationObserver（只为关右栏）/ 旧条目预览弹窗的 5 个绑定。
     v2 的弹窗内交互是**它自己在 #prModalBody 上挂 onclick**（10-v2.js render() 末尾），
     所以这里只留页面级 + 通用绑定，别再往这里加弹窗内部的委托。 */

  /* 2026-12-06（审计 E-05）：原来点刷新只发请求、界面毫无动静 —— 统一走 refreshAction。 */
  if ($('#prRefresh')) $('#prRefresh').addEventListener('click', function () {
    refreshAction(this, loadPrompts(true, true), '上下文已刷新');
  });
  if ($('#prDate')) $('#prDate').addEventListener('change', function () {
    /* 用户**手动**选了哪天 -> pin 住（切 tab 回来 / 回合轮询都不会被「今天」抢走） */
    PR.date = $('#prDate').value; PR.datePinned = true; loadPrompts(true);
  });
  /* 2026-12-06：群筛选从工具栏下拉换成了页面顶部那排胶囊（见 56-prompts.js::promptGroupSet），
     下拉已经不在了 —— 不要再往 #prGroup 上绑。 */
  if ($('#prKind')) $('#prKind').addEventListener('change', function () { loadPrompts(true); });
  // 默认就是「只看主回复」（task-118③）
  if ($('#prKind')) $('#prKind').value = 'reply';
  if ($('#prReset')) $('#prReset').addEventListener('click', function () {
    /* 重置 = 全部群 + 只看主回复 + 今天：群切换也要回到「全部群」（否则列表重置了、摘要还停在某个群） */
    PR.group = '';
    if (typeof renderPromptGroupChips === 'function') { renderPromptGroupChips(); }
    if (typeof loadSummary === 'function') { try { loadSummary(); } catch (e) { /* 摘要块坏了不挡重置 */ } }
    if ($('#prKind')) $('#prKind').value = 'reply';   // 重置 = 回到默认视图
    /* task-142：日期也是筛选的一部分 —— 「默认视图」就是**今天**，不然会一边说「已重置」
       一边还停在旧日期（又是两个源）。 */
    var p = loadPrompts(true, true);
    function done() { toast('已重置筛选：回到默认视图', 'ok'); }   // task-120：给反馈
    if (p && p.then) { p.then(done, done); } else { done(); }
  });
  if ($('#prMore')) $('#prMore').addEventListener('click', function () {
    PR.page += 1; loadPrompts(false);
  });
  if ($('#prModalClose')) $('#prModalClose').addEventListener('click', closePromptModal);
  if ($('#prModalCancel')) $('#prModalCancel').addEventListener('click', closePromptModal);
  if ($('#prBackKb')) $('#prBackKb').addEventListener('click', function () {
    var id = window.__kbBackLog;
    closePromptModal();
    if (id && typeof openKbLogDetail === 'function') { openKbLogDetail(id); }
  });
  if ($('#prModal')) $('#prModal').addEventListener('click', function (e) {
    if (e.target === $('#prModal')) closePromptModal();
  });
  // 🔴 task-112：【最近消息】里机器人回复旁的「看上下文」—— 列表每次重绘，所以用**事件委托**
  var mlist = $('#msgList');
  if (mlist) mlist.addEventListener('click', function (e) {
    var btn = e.target && e.target.closest ? e.target.closest('.msg-ctx') : null;
    if (btn) openRequestContext(btn.getAttribute('data-rid'));
  });
}

function closePromptModal() {
  if ($('#prModal')) closeModal('prModal');
}

/* 🔴 2026-12-06（审计 D-04 / D-09）：这一段「5 秒状态轮询」已经**搬走**了（原来就挂在这个弹窗文件的末尾）。
   两个病根：
     · 每拍 refreshStatus() 一次、里面 loadDash() 又自己 refreshStatus() 一次 -> 成对打两次 /api/status；
     · 没有 document.hidden 判断 —— 页面挂在后台标签页时照样每 5 秒打一轮。
   ⭐ 现在只有 core/60-heartbeat.js 的 statusPollTick() 一处：document.hidden 不打、每拍**只发一次**
      /api/status，拿到的快照直接喂 loadDash(false, s)。
   ⚠️ 别在这里加回来：两处 interval = 请求翻倍 + 两个渲染节奏互相打架。 */

/* 🔴 2026-10-19（拆分成多文件后的适配）：initPromptsTab() 的调用点原来在这里。
   2026-12-07（技术债 TD「顶层立即执行」）：**调用点已搬进 boot.js 的 bootBind()**
   （本文件顶层现在只剩函数声明 —— 与全站其它文件同一条纪律）。
   ⚠️ 别再在这里写 initPromptsTab();：它内部是 addEventListener，调两次就绑两次。 */
