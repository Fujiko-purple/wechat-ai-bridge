/* ==========================================================================
   pages/27-logs.js —— 运行日志（SSE）
   来源：原 admin/web/app.js 第 3333-3473 行（共 141 行），按原文件顺序原样切出，逻辑零改动。
   加载顺序见 admin/web/index.html；经典 script（非 ES module / 无构建）。
   ⚠️ 文件头这条 'use strict' 是拆分为多文件后补的：原单文件的 directive 只作用于单个 script，
      拆开后每个文件各声明一次，才能保持与原来一致的严格模式（行为不变）。
   ========================================================================== */
'use strict';


var LVL_NUM = { DEBUG: 10, INFO: 20, WARNING: 30, WARN: 30, ERROR: 40, CRITICAL: 50 };
var LOG_REP_MAX = 24;              /* 同一条日志最多合并多少行，再长就换个新行（数字别无限涨） */

var LOG_GROUP_GAP_SEC = 30;
var LOG_BLOCK_MAX = 1200;          /* DOM 里最多留多少个块（组/日期/横线），超了从头丢 */
var LOG_SEARCH_TIMER = null;
var LOG_CLEAR_TIMER = null;

/* 来源（logger 名）中文对照 —— 下拉与行内 tag 的 title 共用这一张表，只此一份。
   2026-12-06（用户：「下拉栏怎么都是英文 看不出都指代什么」）：下拉里显示「英文名 · 中文」，
   选中后旁边再用一句话说明它是「哪一段」。没登记的名字**原样显示**（不猜、不编）。 */
var LOG_SRC_LABELS = {
  'bot': '机器主循环',
  'bot.runtime': '切号运行时',
  'bot.config': '配置加载',
  'bot.config.preview': '配置预检',
  'bot.account_runtime': '账号运行时',
  'bot.launcher': '启动器',
  'bot.readonly': '只读模式',
  'brain': '大模型调用',
  'brain.settings': '模型设置',
  'kb_plan': '检索规划',
  'kb_embed': '知识向量',
  'kb_rerank': '检索重排',
  'embed': '消息向量',
  'sender': '微信发送',
  'local_reader': '本地消息监听',
  'catchup': '停机补拉',
  'group_names': '群名同步',
  'webapp': '管理台',
  'webapp.status': '管理台状态',
  'forge_kb': '炼库',
  'retrieve': '检索执行',
  'retrieval': '检索执行',
  'retrieval.legacy_adapter': '检索兼容层',
  'store': '数据库',
  'stickers': '表情包',
  'fun': '群玩法',
  'learn': '学习抽取',
  'features': '特性开关',
  'tools_extra': '工具调用',
  'tools.backends': '工具后端',
  'tools.registry': '工具注册表',
  'access.reader': '微信读取',
  'access.reader.weflow': 'WeFlow 读取',
  'access.sender': '发送通道',
  'access.switch': '切号',
  'accounts.private': '私聊账号',
  'accounts.stickers': '账号表情',
  'sentence_transformers.SentenceTransformer': '向量模型(SDK)',
  'weflow': 'WeFlow',
  'httpx': 'HTTP 客户端',
  'httpcore': 'HTTP 内核',
  'quote_fill': '引用补全',
  'memory': '记忆',
};
/* 一句话说明（只给最容易看不懂的那几个；空着就不显示，别硬编） */
var LOG_SRC_NOTES = {
  'bot': '收消息、判触发、排队发送都在这',
  'brain': '每次调模型都在这：请求参数、首字节、整段耗时、token',
  'kb_plan': '这一轮要不要检索、用哪个模型来规划',
  'sender': '真正把消息发进微信的那一步（hook 发送结果）',
  'local_reader': '读本机微信数据库（群消息从哪来的）',
  'catchup': '重启后补上停机期间漏掉的消息',
  'group_names': '群名同步（每 5 分钟一次）',
  'embed': '本地向量模型：把消息编码进检索库',
  'forge_kb': '炼库：知识库自动收录',
  'tools_extra': '工具调用（天气 / 排行榜这类）',
  'webapp': '管理台自己的动作（打开页面、改设置）',
  'bot.config': '启动时的配置加载与账号覆盖',
  'access.reader': '微信通道读消息',
  'access.sender': '微信通道发消息',
  'store': '数据库读写',
};
function logSrcLabel(name) { return LOG_SRC_LABELS[name] || ''; }
/* 下拉选项文字：英文名打头（排障时能跟代码对上），后面跟中文 */
function logSrcText(name) {
  var l = logSrcLabel(name);
  return l ? name + ' · ' + l : name;
}
/* 选中某个来源后，旁边那句人话（全部来源/没登记 -> 空 or 提示未登记） */
function logSrcHintText(name) {
  if (!name) { return ''; }
  var l = logSrcLabel(name);
  var n = LOG_SRC_NOTES[name] || '';
  if (!l) { return '未登记中文名的 logger（代码里的名字就是它）'; }
  return n ? (l + ' — ' + n) : l;
}
/* 指标药丸：后端 extra={"metrics": {键: 值}} 归一后到这里，顺序保持打日志时给的顺序 */
function logChipsHtml(m) {
  if (!m) { return ''; }
  var keys = Object.keys(m);
  var out = '';
  for (var i = 0; i < keys.length; i++) {
    if (m[keys[i]] == null || m[keys[i]] === '') { continue; }
    out += '<span class="log-chip"><i>' + esc(keys[i]) + '</i><b>' + esc(m[keys[i]]) + '</b></span>';
  }
  return out;
}

function lvlClass(level) {
  if (level === 'WARNING') return 'WARN';
  return level || 'INFO';
}
function highlight(text, q) {
  var out = esc(text);
  if (!q) return out;
  var idx = out.toLowerCase().indexOf(q.toLowerCase());
  if (idx < 0) return out;
  var parts = [];
  var rest = out, low = out.toLowerCase(), needle = q.toLowerCase();
  while (true) {
    var i = low.indexOf(needle);
    if (i < 0) { parts.push(rest); break; }
    parts.push(rest.slice(0, i), '<mark>', rest.slice(i, i + needle.length), '</mark>');
    rest = rest.slice(i + needle.length);
    low = low.slice(i + needle.length);
  }
  return parts.join('');
}
/* 纯分隔线（启动横幅的 =========）：长度 ≥ 8 且整行只有一个符号 */
function logIsRule(msg) {
  var s = String(msg == null ? '' : msg).trim();
  return s.length >= 8 && /^[=─━—-]+$/.test(s);
}
/* 比较/去重用：压掉所有空白，避免「同一句 + 不同缩进」被当成两条 */
function logNormMsg(msg) {
  return String(msg == null ? '' : msg).replace(/\s+/g, ' ').trim();
}
function logDay(it) {
  return String((it && it.time) || '').slice(0, 10);
}
/* 日期条文案：当天写「今天 · 2026-12-06」（找今天的日志是第一需求），其余写完整日期 */
function logDateText(d) {
  var now = new Date();
  var today = now.getFullYear() + '-' + pad2(now.getMonth() + 1) + '-' + pad2(now.getDate());
  return d === today ? '今天 · ' + d : d;
}
function logKey(it) {
  return String((it && it.logger) || '') + '|' + lvlClass(it && it.level);
}
/* 过滤：级别（含以上） + 来源 + 关键字。关键字后端也认（SSE 带 q），这里再本地兜一遍，
   保证「页面已加载的历史」和「新推来的」用同一把尺子。 */
function logMatches(it) {
  if (S.logLevel && (LVL_NUM[it.level] || 0) < (LVL_NUM[S.logLevel] || 0)) return false;
  if (S.logLogger && String(it.logger || '') !== S.logLogger) return false;
  if (S.logQuery && String(it.text || '').toLowerCase().indexOf(S.logQuery.toLowerCase()) < 0) return false;
  return true;
}
function logRowHtml(it, showMeta, n) {
  var lvl = lvlClass(it.level);
  var raw = it.msg == null ? '' : String(it.msg);
  var body = raw === '' ? '（空消息）' : raw;
  var count = n || 1;
  var meta = showMeta
    ? '<span class="log-lvl lvl-' + esc(lvl) + '">' + esc(lvl) + '</span>'
      + '<span class="log-tag" title="' + esc(logSrcText(it.logger || '')) + '">' + esc(it.logger || '-') + '</span>'
    : '<span class="log-lvl"></span><span class="log-tag"></span>';
  var rep = count > 1 ? '×' + count : '';
  /* 指标超过 3 个就换一行放（.is-multi）：5 个药丸挤在右侧会把正文压成两行短句，
     本轮汇总那种一行 5 个数更该在正文下面单独排一条。 */
  var nkeys = (it.metrics && typeof it.metrics === 'object') ? Object.keys(it.metrics).length : 0;
  return '<div class="log-row lvlrow-' + esc(lvl) + (nkeys > 3 ? ' is-multi' : '')
    + '" data-seq="' + esc(it.seq) + '" data-n="' + count + '">'
    + '<span class="log-ts" title="' + esc(it.time || '') + '">' + esc(fmtClock(it.ts)) + '</span>'
    + meta
    + '<div class="log-cell"><span class="log-msg">' + highlight(body, S.logQuery) + '</span>'
    + '<span class="log-rep" title="同一条日志重复 ' + count + ' 次，最后一次 ' + esc(it.time || '') + '"'
    + (count > 1 ? '>' + rep : ' hidden>') + '</span></div>'
    + '<div class="log-metrics">' + logChipsHtml(it.metrics) + '</div>'
    + '<button class="log-row-copy" type="button" title="复制这一行">⧉</button>'
    + '</div>';
}
/* 全量渲染：先攒块（日期 / 横线 / 组），再拼字符串 —— 一次性 innerHTML，比逐行 append 快得多 */
function logBuildBody(rows) {
  var blocks = [];
  var group = null, day = null;
  function closeGroup() { if (group) { blocks.push(group); group = null; } }
  for (var i = 0; i < rows.length; i++) {
    var it = rows[i];
    var d = logDay(it);
    if (d && d !== day) { closeGroup(); blocks.push({ t: 'date', d: d }); day = d; group = null; }
    if (logIsRule(it.msg)) { closeGroup(); blocks.push({ t: 'rule' }); continue; }
    var k = logKey(it);
    var nm = logNormMsg(it.msg);
    var stale = group && group.rows.length && (Number(it.ts) - Number(group.lastTs) > LOG_GROUP_GAP_SEC);
    if (!group || group.k !== k || stale) { closeGroup(); group = { t: 'group', k: k, rows: [], lastTs: it.ts }; }
    var last = group.rows.length ? group.rows[group.rows.length - 1] : null;
    var same = last && last.m === nm && (Number(it.ts) - Number(last.t) <= LOG_GROUP_GAP_SEC);
    if (same && last.n < LOG_REP_MAX) {
      last.n += 1; last.seq = it.seq; last.time = it.time; last.t = it.ts;
    } else {
      group.rows.push({ it: it, m: nm, n: 1, seq: it.seq, time: it.time, t: it.ts, showMeta: group.rows.length === 0 });
    }
    group.lastTs = it.ts;
  }
  closeGroup();
  var html = '';
  var tail = { day: day, key: null, isGroup: false, lastMsg: '', lastTs: 0 };
  for (var b = 0; b < blocks.length; b++) {
    var blk = blocks[b];
    if (blk.t === 'date') { html += '<div class="log-date"><span>' + esc(logDateText(blk.d)) + '</span></div>'; continue; }
    if (blk.t === 'rule') { html += '<div class="log-rule"></div>'; continue; }
    html += '<div class="log-group" data-k="' + esc(blk.k) + '">';
    for (var r = 0; r < blk.rows.length; r++) {
      var row = blk.rows[r];
      html += logRowHtml(row.it, row.showMeta, row.n);
    }
    html += '</div>';
    tail.key = blk.k; tail.isGroup = true; tail.lastTs = blk.lastTs;
    tail.lastMsg = blk.rows[blk.rows.length - 1].m;
  }
  return { html: html, tail: tail };
}
/* 日志自动跟随（用户诉求：往上滑看历史时，别被新日志拽到底）
   规则（跟 Slack / VSCode 终端一致）：
     · 在底部附近（<20px）-> **跟随**，新日志来了滚到底
     · 用户往上滚离开底部 -> **自动停止跟随**，位置不动（能安心翻历史）
     · 滚回底部 -> **自动恢复跟随**
     · 标题栏按钮：显式开/关；用户之后自己滚一下就回到自动判断（规则简单可预期）
   ⚠️ 坑 1：程序自己滚到底也会触发 scroll 事件 -> 滚动前置 _selfScroll 标记，处理器看到就跳过
   ⚠️ 坑 2：只有 S.logFollow 为真时才滚，绝不无条件把人拉到底 */
var LOG_NEAR_BOTTOM_PX = 20;
function logFollowBottom(body) {
  if (!body || !S.logFollow) { return; }
  S._logSelfScroll = true;                 /* 这次是程序滚的，scroll 处理器别当成用户操作 */
  body.scrollTop = body.scrollHeight;
}
function bindLogScrollWatch(body) {
  if (!body || body._watchBound) { return; }
  body._watchBound = true;
  body.addEventListener('scroll', function () {
    if (S._logSelfScroll) { S._logSelfScroll = false; return; }
    var gap = body.scrollHeight - body.scrollTop - body.clientHeight;
    S.logFollow = gap < LOG_NEAR_BOTTOM_PX;      /* 用户自己滚 -> 以位置为准（自动模式） */
    syncLogToggles();
  }, { passive: true });
}
/* 行内交互：点正文展开/收起；点「复制」只复制这一行 */
function logCopyRow(row) {
  if (!row) return;
  var seq = parseInt(row.getAttribute('data-seq'), 10) || 0;
  var hit = null;
  for (var i = 0; i < S.logs.length; i++) { if (S.logs[i].seq === seq) { hit = S.logs[i]; break; } }
  var text = hit ? hit.text : String(row.textContent || '').trim();
  var n = parseInt(row.getAttribute('data-n'), 10) || 1;
  if (n > 1) { text += '\n…（同一条重复 ' + n + ' 次）'; }
  if (navigator.clipboard) {
    navigator.clipboard.writeText(text).then(function () { toast('已复制这一行', 'ok'); },
      function () { toast('复制失败（浏览器拦截）', 'bad'); });
  } else { toast('浏览器不支持复制', 'bad'); }
}
function bindLogRowEvents(body) {
  if (!body || body._rowBound) { return; }
  body._rowBound = true;
  body.addEventListener('click', function (ev) {
    var tgt = ev.target;
    if (!tgt || !tgt.closest) { return; }
    var copyBtn = tgt.closest('.log-row-copy');
    if (copyBtn) { logCopyRow(copyBtn.closest('.log-row')); return; }
    var line = tgt.closest('.log-row');
    if (line) { line.classList.toggle('is-open'); }
  });
}
/* 标题栏按钮的三种状态（实时 / 跟随 / 清空的「确认」态）统一在这里同步，别各写一份 */
function syncLogToggles() {
  var lv = $('#logLive');
  if (lv) {
    lv.textContent = S.logLive ? '实时' : '已暂停';
    lv.setAttribute('aria-pressed', S.logLive ? 'true' : 'false');
    lv.classList.toggle('is-on', !!S.logLive);
  }
  var sc = $('#logScroll');
  if (sc) {
    sc.textContent = S.logFollow ? '跟随' : '定格';
    sc.setAttribute('aria-pressed', S.logFollow ? 'true' : 'false');
    sc.classList.toggle('is-on', !!S.logFollow);
  }
}
/* 统计行：显示 / 缓冲 / 上限 + 「只看问题/只看错误」上的实时计数 */
function updateLogStats(shown) {
  var total = S.logs.length;
  var cap = S.logCapacity || 2000;
  var badge = $('#logStatsBadge');
  if (badge) { badge.textContent = '显示 ' + (shown == null ? total : shown) + ' 行 · 缓冲 ' + total + ' / ' + cap; }
  var warn = 0, err = 0;
  for (var i = 0; i < total; i++) {
    var n = LVL_NUM[S.logs[i].level] || 0;
    if (n >= 30) { warn++; }
    if (n >= 40) { err++; }
  }
  var wn = $('#logWarnNum'), en = $('#logErrNum');
  if (wn) { wn.textContent = String(warn); wn.hidden = warn === 0; }
  if (en) { en.textContent = String(err); en.hidden = err === 0; }
}
/* 「来源」下拉：选项从缓冲里的 logger 名现算；选的来源消失了就退回「全部」 */
function syncLogLoggers() {
  var sel = $('#logLogger');
  if (!sel) { return; }
  var seen = {};
  for (var i = 0; i < S.logs.length; i++) { seen[String(S.logs[i].logger || '')] = 1; }
  var names = Object.keys(seen).filter(function (x) { return x !== ''; }).sort();
  var sig = names.join('|');
  if (sel.getAttribute('data-sig') === sig) { return; }
  var want = S.logLogger || '';
  var html = '<option value="">全部来源</option>';
  for (var j = 0; j < names.length; j++) {
    html += '<option value="' + esc(names[j]) + '">' + esc(logSrcText(names[j])) + '</option>';
  }
  patchHtml(sel, html);
  sel.value = want;
  if (sel.value !== want) { S.logLogger = ''; sel.value = ''; }
  sel.setAttribute('data-sig', sig);
}
function renderLogs() {
  var body = $('#logTerminalBody');
  if (!body) { return; }
  bindLogScrollWatch(body);
  bindLogRowEvents(body);
  var rows = S.logs.filter(logMatches);
  updateLogStats(rows.length);
  if (!rows.length) {
    patchHtml(body, '<div class="log-empty">' + (S.logs.length
      ? '没有符合过滤条件的日志（缓冲里共 ' + S.logs.length + ' 条）'
      : '还没有日志。机器人一有动静这里就会滚起来。') + '</div>');
    S._logCursor = null;
    return;
  }
  var built = logBuildBody(rows);
  patchHtml(body, built.html);
  var cur = { day: built.tail.day, key: built.tail.key, group: null, lastRow: null,
              lastMsg: built.tail.lastMsg, lastTs: built.tail.lastTs };
  if (built.tail.isGroup) {
    cur.group = body.lastElementChild;
    cur.lastRow = cur.group ? cur.group.lastElementChild : null;
  }
  S._logCursor = cur;
  logFollowBottom(body);
}
/* 增量追加：只在「同一组 / 同一条重复」时改最后一个节点，否则插新块 */
function logBumpRow(el, it) {
  var n = (parseInt(el.getAttribute('data-n'), 10) || 1) + 1;
  el.setAttribute('data-n', String(n));
  el.setAttribute('data-seq', String(it.seq));
  var rep = el.querySelector('.log-rep');
  if (rep) {
    rep.textContent = '×' + n;
    rep.hidden = false;
    rep.setAttribute('title', '同一条日志重复 ' + n + ' 次，最后一次 ' + (it.time || ''));
  }
}
function appendLogs(items) {
  var body = $('#logTerminalBody');
  if (!body) { return; }
  bindLogScrollWatch(body);
  bindLogRowEvents(body);
  for (var i = 0; i < items.length; i++) { S.logs.push(items[i]); }
  if (S.logs.length > 2000) { S.logs = S.logs.slice(S.logs.length - 2000); }
  syncLogLoggers();
  if (!body.querySelector('.log-group') || !S._logCursor) { renderLogs(); return; }
  var cur = S._logCursor;
  for (var j = 0; j < items.length; j++) {
    var it = items[j];
    if (!logMatches(it)) { continue; }
    var d = logDay(it);
    if (d && d !== cur.day) {
      body.insertAdjacentHTML('beforeend', '<div class="log-date"><span>' + esc(logDateText(d)) + '</span></div>');
      cur.day = d; cur.key = null; cur.group = null; cur.lastRow = null; cur.lastMsg = '';
    }
    if (logIsRule(it.msg)) {
      body.insertAdjacentHTML('beforeend', '<div class="log-rule"></div>');
      cur.key = null; cur.group = null; cur.lastRow = null; cur.lastMsg = '';
      continue;
    }
    var k = logKey(it);
    var nm = logNormMsg(it.msg);
    var cnt = cur.lastRow ? (parseInt(cur.lastRow.getAttribute('data-n'), 10) || 1) : 0;
    var stale = cur.lastTs ? (Number(it.ts) - Number(cur.lastTs) > LOG_GROUP_GAP_SEC) : false;
    if (!stale && cur.group && cur.key === k && cur.lastRow && cur.lastMsg === nm && cnt < LOG_REP_MAX) {
      logBumpRow(cur.lastRow, it);
      cur.lastMsg = nm;
      cur.lastTs = it.ts;
      continue;
    }
    if (!cur.group || cur.key !== k || stale || !body.contains(cur.group)) {
      body.insertAdjacentHTML('beforeend', '<div class="log-group" data-k="' + esc(k) + '"></div>');
      cur.group = body.lastElementChild;
      cur.key = k;
      cur.lastMsg = '';
      cur.lastRow = null;
      cur.group.insertAdjacentHTML('beforeend', logRowHtml(it, true, 1));
    } else {
      cur.group.insertAdjacentHTML('beforeend', logRowHtml(it, false, 1));
    }
    cur.lastRow = cur.group.lastElementChild;
    cur.lastMsg = nm;
    cur.lastTs = it.ts;
  }
  while (body.children.length > LOG_BLOCK_MAX) { body.removeChild(body.firstChild); }
  if (cur.group && !body.contains(cur.group)) { cur.group = null; cur.key = null; cur.lastRow = null; }
  updateLogStats(body.querySelectorAll('.log-row').length);
  logFollowBottom(body);
}
/* 🔴 2026-12-06：原来「换级别」会带着 level= 重拉一次，于是缓冲里只剩过滤后的那几条 ——
   切到「只看问题」再切回「全部」，历史就没了（还要手点刷新），而那 2000 条本来就在服务端。
   ⭐ 现在：**一次拉全量、筛选全在本地**。级别/来源/关键字都只是 renderLogs 的过滤条件，
      不重拉、不重连；SSE 也始终订全量（带宽差不了多少，换来的是「切来切去历史不丢」）。 */
function loadLogs() {
  return get('/api/logs?limit=200').then(function (d) {
    S.logs = d.items || [];
    S.logCapacity = d.capacity || 2000;
    S._logCursor = null;
    syncLogLoggers();
    syncLogSrcHint();
    renderLogs();
    startLogStream();
  }).catch(function (e) {
    patchHtml($('#logTerminalBody'), '<div class="log-empty">读取日志失败：' + esc(e.message) + '</div>');
  });
}
function startLogStream() {
  /* 2026-10-18：EventSource 进入 CLOSED（readyState=2）后浏览器**不会自动重连**，
     原来 `if (S.logEs) return` 会永远挡住重建 -> 日志永久停更。这里允许替换已关闭的连接。 */
  syncLogToggles();
  if (S.logEs && S.logEs.readyState !== 2) { return; }
  if (S.logEs) { try { S.logEs.close(); } catch (e) { /* ignore */ } S.logEs = null; }
  if (!S.logLive) { setLogStatus('已暂停'); return; }
  if (!window.EventSource) { setLogStatus('你的浏览器不支持实时日志，换 Chrome / Edge 试试'); return; }
  var es = new EventSource('/api/logs/stream');
  S.logEs = es;
  LOG_ES_WANT = true;                 /* 这次是「想要连」的；离开日志页会把它翻回 false */
  es.onopen = function () { setLogStatus('已连接 · 实时'); };
  es.onmessage = function (ev) {
    try {
      var data = JSON.parse(ev.data);
      if (data && data.items) { appendLogs(data.items); }
    } catch (e) { /* 忽略坏包 */ }
  };
  es.onerror = function () {
    setLogStatus('重连中…');
    if (es.readyState === 2) {          /* CLOSED：浏览器不再自动重连 -> 手动重建 */
      try { es.close(); } catch (e) { /* ignore */ }
      if (S.logEs === es) { S.logEs = null; }
      /* ⚠️ 除 S.logLive 外还要看 LOG_ES_WANT：离开日志页那一刻可能正卡在 2 秒重连窗口里，
         只判 logLive 会在后台把连接重新建立起来（D-05 就白修了）。 */
      setTimeout(function () { if (S.logLive && LOG_ES_WANT) { startLogStream(); } }, 2000);
    }
  };
}
function setLogStatus(text) {
  var st = $('#logTerminalStatus');
  if (st) { st.textContent = text; }
}
/* 审计 D-05：离开日志页必须真的关掉 SSE —— 旧代码只在「暂停 / 换级别」时 close，
   switchTab 出去后连接一直活着：后台持续收流、往隐藏的终端里写 HTML（白烧 CPU/内存）。
   ⭐ switchTab 离开 logs 时调用本函数（根代理接线）。LOG_ES_WANT=false 同时拦住 onerror 的重连。 */
var LOG_ES_WANT = false;
function logsStreamStop() {
  LOG_ES_WANT = false;
  if (S.logEs) {
    try { S.logEs.close(); } catch (e) { /* 已关闭 */ }
    S.logEs = null;
  }
  setLogStatus('已断开（离开本页后不再实时）');
}
function setLogLevel(lvl) {
  S.logLevel = lvl || '';
  $$('#logLevels .range-btn').forEach(function (b) {
    b.classList.toggle('active', (b.getAttribute('data-lvl') || '') === S.logLevel);
  });
  renderLogs();          /* 只换过滤条件：不重拉、不重连（见 loadLogs 上的注释） */
}
/* 选中的来源旁边那句人话：让「brain / kb_plan / sender」这些英文名能对上「哪一段」 */
function syncLogSrcHint() {
  var el = $('#logSrcHint');
  if (!el) { return; }
  var txt = logSrcHintText(S.logLogger);
  el.textContent = txt || '';
  el.hidden = !txt;
  el.title = txt || '';
}
function setLogLogger(name) {
  S.logLogger = name || '';
  syncLogSrcHint();
  renderLogs();
}
function onLogSearchInput() {
  var inp = $('#logSearch');
  var x = $('#logSearchX');
  if (inp && x) { x.hidden = !inp.value; }
  if (LOG_SEARCH_TIMER) { clearTimeout(LOG_SEARCH_TIMER); }
  /* 2000 行重渲染一次约 10ms，键入时防抖 160ms 就够顺了 */
  LOG_SEARCH_TIMER = setTimeout(function () {
    LOG_SEARCH_TIMER = null;
    var el = $('#logSearch');
    S.logQuery = el ? el.value.trim() : '';
    renderLogs();
  }, 160);
}
function clearLogSearch() {
  var inp = $('#logSearch');
  if (inp) { inp.value = ''; }
  S.logQuery = '';
  var x = $('#logSearchX');
  if (x) { x.hidden = true; }
  renderLogs();
  if (inp) { inp.focus(); }
}
function copyLogs() {
  var text = S.logs.filter(logMatches).map(function (i) { return i.text; }).join('\n');
  if (!text) { toast('没有可复制的日志', 'bad'); return; }
  if (navigator.clipboard) {
    navigator.clipboard.writeText(text).then(function () { toast('已复制 ' + text.split('\n').length + ' 行', 'ok'); },
      function () { toast('复制失败（浏览器拦截）', 'bad'); });
  } else { toast('浏览器不支持复制', 'bad'); }
}
function exportLogs() {
  var rows = S.logs.filter(logMatches);
  if (!rows.length) { toast('没有可导出的日志', 'bad'); return; }
  var lines = rows.map(function (i) { return i.text; });
  var stamp = new Date().toISOString().slice(0, 19).replace(/[:T]/g, '');
  try {
    var blob = new Blob([lines.join('\r\n')], { type: 'text/plain;charset=utf-8' });
    var url = URL.createObjectURL(blob);
    var a = document.createElement('a');
    a.href = url;
    a.download = 'bot-console-' + stamp + '.log';
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    setTimeout(function () { URL.revokeObjectURL(url); }, 1000);
    toast('已导出 ' + lines.length + ' 行', 'ok');
  } catch (e) { toast('导出失败：' + e.message, 'bad'); }
}
/* 清空改成**两次点击**：一次点击先变「确认清空」，3 秒内再点才真清（不弹窗、可撤销） */
function logClearClick(btn) {
  var b = btn || $('#logClear');
  if (!b) { return; }
  if (LOG_CLEAR_TIMER) {
    clearTimeout(LOG_CLEAR_TIMER);
    LOG_CLEAR_TIMER = null;
    b.textContent = '清空';
    b.classList.remove('is-armed');
    S.logs = [];
    S._logCursor = null;
    patchHtml($('#logTerminalBody'), '<div class="log-empty">已清空当前视图（服务端缓冲不受影响，新日志照常追加）</div>');
    updateLogStats(0);
    toast('已清空当前视图', 'ok');
    return;
  }
  b.textContent = '确认清空';
  b.classList.add('is-armed');
  LOG_CLEAR_TIMER = setTimeout(function () {
    LOG_CLEAR_TIMER = null;
    if (b) { b.textContent = '清空'; b.classList.remove('is-armed'); }
  }, 3000);
}
