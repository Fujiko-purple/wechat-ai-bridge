/* ==========================================================================
   pages/56-prompts.js —— 上下文页（task-107：列表/筛选/深链入口）；原「启动」注释块随本段保留
   来源：原 admin/web/app.js 第 7277-7539 行（共 263 行），按原文件顺序原样切出，逻辑零改动。
   加载顺序见 admin/web/index.html；经典 script（非 ES module / 无构建）。
   ⚠️ 文件头这条 'use strict' 是拆分为多文件后补的：原单文件的 directive 只作用于单个 script，
      拆开后每个文件各声明一次，才能保持与原来一致的严格模式（行为不变）。
   ========================================================================== */
'use strict';

/* ------------------------------------------------------------------ 启动 */


var PR = { date: '', datePinned: false, today: '', latest: '', dateNote: '',
           /* 2026-12-06：**页面级群切换**（'' = 全部群）。记录列表 / 群聊摘要 / 最近一次压缩 共用它。 */
           group: '', groups: [],
           dates: [], datesSig: '', renderedDate: '', tickAt: 0,
           items: [], total: 0, page: 1, size: 200 };
/* 「新日期要能自己冒出来」的重扫节流（跑在 5 秒那条心跳上 -> 1 分钟最多 2 次请求）。
   ⚠️ 别调成 0（那就是 5 秒一次，白白打接口）；也别做成"5 秒拉一次全天记录"。 */
var PR_TICK_MS = 30000;


function prToday(serverToday) {
  var s = String(serverToday || '');
  if (/^[0-9]{4}-[0-9]{2}-[0-9]{2}$/.test(s)) { return s; }
  var d = new Date();
  return d.getFullYear() + '-' + pad2(d.getMonth() + 1) + '-' + pad2(d.getDate());
}

/* 该显示哪一天：pin 住且那天还在 -> 用户的选择；否则**今天**；今天没数据 -> 最近有数据的一天。
   顺带把该说的那句话写进 PR.dateNote（今天没数据时才是非空）。 */
function prResolveDate(dates, latest, serverToday) {
  var have = {}, days = [];
  dates.forEach(function (x) { have[x.date] = true; days.push(x.date); });
  PR.today = prToday(serverToday || PR.today);
  PR.latest = latest || (days.length ? days[0] : '');
  PR.dateNote = '';
  if (!days.length) { return ''; }
  if (PR.datePinned && PR.date && have[PR.date]) { return PR.date; }  /* 用户自己选的，尊重 */
  PR.datePinned = false;
  if (have[PR.today]) { return PR.today; }
  PR.dateNote = '今天（' + PR.today + '）还没有记录，先显示最近有记录的一天（'
    + (have[PR.latest] ? PR.latest : days[0]) + '）';
  return have[PR.latest] ? PR.latest : days[0];
}

/* 下拉里的选项（今天要**标出来** —— 用户一眼就知道自己在看的是不是今天） */
function prDateOptionsHtml() {
  return PR.dates.map(function (x) {
    return '<option value="' + esc(x.date) + '">' + esc(x.date)
      + (x.date === PR.today ? ' · 今天' : '')
      + '（' + fmt(Math.round((x.bytes || 0) / 1024)) + ' KB）</option>';
  }).join('');
}

function loadPrompts(reset, resetDate) {
  if (reset) { PR.page = 1; PR.items = []; }
  /* 🔴 task-142②：**只有【刷新】/【重置】才取消 pin**（= 回到今天）。
     切 tab / 翻页 / 换筛选走的是 resetDate=false —— 别把用户刚选好的那天抢走。 */
  if (resetDate) { PR.datePinned = false; }
  /* 🔴 2026-12-06（审计 D-16）：**请求令牌**。翻页 / 换日期 / 换类型 / prTick 四路会并发，
     以前第 121 行的 concat 没有任何守卫 —— 迟到的旧响应会把「上一页」追加到「新筛选」后面。
     同一 key 每调一次 ticket() 就作废之前所有在途请求（见 core/10-utils.js）。 */
  var tk = ticket('prompts');
  /* task-153：把"这一份列表正在拉"记进状态（PR.busy）—— 探针/回归从此能判断"画完了没有"，
     不用再睡固定秒数（D8 那条间歇 flake 的两个竞态之一就是它）。
     顺手把空列表的「加载中…」补上：以前只有 index.html 里那句写死的首屏占位，
     一旦重拉（刷新 / 换筛选 / 切日期）就没人再画它 —— 探针量到的是"上一份还在"的中间态。 */
  PR.busy = true;
  if (reset && $('#prList') && !$('#prList .kl-row')) {
    patchHtml($('#prList'), '<div class="sk-stack">'
    + '<div class="sk sk-line sk-w-60"></div><div class="sk sk-line"></div>'
    + '<div class="sk sk-line sk-w-80"></div><div class="sk sk-line"></div>'
    + '<div class="sk sk-line sk-w-40"></div></div>');
  }
  return loadPromptDates(!!resetDate).then(function () {
    var p = new URLSearchParams();
    if (PR.date) p.set('date', PR.date);
    var g = PR.group || '';
    // 🔴 task-118③：默认只看主回复（摘要太多会把回复淹没）；用户切换后按他选的来
    var k = $('#prKind') ? $('#prKind').value : 'reply';
    if (g) p.set('group', g);
    if (k) p.set('kind', k);
    p.set('limit', String(PR.size));
    p.set('offset', String((PR.page - 1) * PR.size));
    /* 🔴 2026-12-06（审计 D-01）：这里**不许**再顺手 loadSummary()。
       那一个调用会拖出 /api/summary + /api/summary_window + /api/retrieval_window，
       而 49-summary.js 的 loadSummary 内部还要各跑两轮「逐日扫描」——一次筛选 = 25 个请求的主因。
       摘要块现在由 prEnsureSummary() 独立拉，**整个会话只拉一次**（见文件末尾）。 */
  return get('/api/prompts?' + p.toString()).then(function (d) {
      /* 令牌校验：这个响应已经被更新的请求顶掉了 -> 丢弃（不画、不 concat、不动计数） */
      if (!ticketOk('prompts', tk)) { return; }
      if (d.available === false) {
        patchHtml($('#prList'), '<div class="empty">' + esc(d.note || '暂时读不到记录') + '</div>');
        prMetaPaint('');
        return;
      }
      PR.date = d.date || PR.date;
      PR.renderedDate = PR.date;   /* 列表现在画的是"哪一天"—— prTick 靠它判断要不要重取 */
      fillPromptGroups(d.groups || []);
      if ($('#prDate') && $('#prDate').value !== PR.date) $('#prDate').value = PR.date;
      PR.items = reset ? (d.items || []) : PR.items.concat(d.items || []);
      PR.total = d.total || 0;
      PR.window = d.window || { trigger: 48, keep: 28 };   // 🔴 压缩水位（33/48 的那个 48）
      renderPromptList(d.note);
      // 🔴 task-118③：告诉用户"另外还有摘要/动态/探测 N 条"—— 摘要**不删**，只是默认不挤在前面
      var bk = d.by_kind || {};
      var extra = [];
      ['kbplan', 'toolplan', 'memory_judge', 'summary', 'digest', 'probe', 'summarize'].forEach(function (kk) {
        if (bk[kk]) extra.push(promptKindLabel(kk) + ' ' + fmt(bk[kk]) + ' 条');
      });
      // 🟡 视觉审计：磁盘路径挤在这一行里 -> 窄屏折成 3 行、路径还被切断。
      //    用户不需要在行内看路径 -> 移到 title（悬停可见），行内只留统计。

      prMetaPaint('共 ' + fmt(PR.total) + ' 条，已显示 ' + fmt(PR.items.length) + ' 条'
        + (extra.length ? ' · 另有 ' + extra.join(' / ') + '（切「全部类型」看）' : '')
        /* task-142①：今天还没记录、退回了最近有记录的一天 -> 明说一句，别让人以为又没刷新 */
        + (PR.dateNote ? ' · ' + esc(PR.dateNote) : '')
        + (d.dropped ? ' <span class="badge bad mini" title="记录队列满时丢的是最旧的（绝不阻塞回复）—— 这些轮次的上下文查不到了">⚠ 已丢 ' + fmt(d.dropped) + ' 条记录</span>' : '')
        /* 审计 A16：日期目录扫失败时那句提示要**留在这里**（重画列表不能把它冲掉） */
        + (PR.datesErr ? ' · <span class="u-bad">' + esc(PR.datesErr) + '</span>' : ''),
        d.dir);
      var more = $('#prMore');
      if (more) more.style.display = (PR.items.length < PR.total) ? '' : 'none';
    });
  }).catch(function (e) {
    if (!ticketOk('prompts', tk)) { return; }      // 旧请求的失败也一样丢掉，别拿它盖新列表
    patchHtml($('#prList'), '<div class="empty">' + esc(e.message) + '</div>');
  }).then(function (v) {
    /* 成功 / 失败都算"拉完了"（见上面 PR.busy 那段）；但**只有最新那一份**才许清标志 */
    if (ticketOk('prompts', tk)) { PR.busy = false; }
    return v;
  });
}

/* 重扫日期目录（**每次调用都真的重新拉** —— 后端不缓存，别在这儿再加一层）
   + 重算"该显示哪一天"（prResolveDate）。
   force=true（【刷新】/【重置】）：下拉也重建一次（连 KB 数一起刷新）。
   force=false（回合轮询 prTick）：只有**日期集合真的变了**才重建下拉 ——
     别人正拉下日期选择框时别把整块 DOM 换掉（本项目铁律：改列表渲染不能整块重绘）。 */
function loadPromptDates(force) {
  /* 令牌：prTick（30 秒）和 loadPrompts（每次筛选）会并发扫目录 —— 迟到的旧扫描
     不许改写 PR.date / 下拉（否则会出现"下拉写今天、列表还是昨天"）。 */
  var dtk = ticket('promptDates');
  return get('/api/prompts/dates').then(function (d) {
    if (!ticketOk('promptDates', dtk)) { return; }
    PR.dates = (d && d.items) || [];
    var sig = PR.dates.map(function (x) { return x.date; }).join(',');
    var changed = sig !== PR.datesSig;
    PR.datesSig = sig;
    var sel = $('#prDate');
    var want = prResolveDate(PR.dates, (d && d.latest) || '', (d && d.today) || '');
    if (!sel) { return; }
    if (!PR.dates.length) {
      patchHtml(sel, '<option value="">（还没有记录）</option>');
      PR.date = '';
      return;
    }
    if (changed || force) { patchHtml(sel, prDateOptionsHtml()); }
    PR.date = want || PR.dates[0].date;
    if (sel.value !== PR.date) { sel.value = PR.date; }
    PR.datesErr = '';        /* 这一次读成功了 -> 把上一次的失败提示清掉 */
  }).catch(function (e) {
    /* 🔴 2026-12-06（审计 A16）：目录扫描失败**不许再静默**。
       以前这里是空 catch：列表可能刷新了、日期下拉却停在旧集合，用户以为"刷新过了"。
       现在：保留旧选项，但在 #prMeta 明写一句（列表重画时会带着它一起出现）。 */
    if (!ticketOk('promptDates', dtk)) { return; }
    PR.datesErr = '日期列表读取失败，点刷新重试';
    var m = $('#prMeta');
    if (m) { patchHtml(m, '<span class="u-bad">' + esc(PR.datesErr) + '</span>：'
      + esc((e && e.message) || e || '未知错误')); }
  });
}

/* #prMeta 的**唯一写入口**（审计 D-23 同一类：一个节点只许一个写入者）。
   · inner = 行内 HTML；dir = /api/prompts 回的记录目录（折进 title，不占行内宽度）。 */
function prMetaPaint(inner, dir) {
  var el = $('#prMeta');
  if (!el) { return; }
  patchHtml(el, inner == null ? '' : String(inner));
  el.title = dir ? ('记录目录：' + dir + '（只读，本地文件）') : '';
}

/* 摘要块（右侧「滚动摘要」+ 最近一次压缩）**独立**加载：
   🔴 审计 D-01：以前挂在 loadPrompts 里，于是"切一次类型"就要多打十几个接口。
   现在只在整个会话里拉一次；进这个 tab 的任意入口（左栏点击 / 直接带 #prompts 刷新 /
   浏览器后退）都会在 ≤5 秒内由 prTick 或下面那个委托补一次。 */
var PR_SUM_LOADED = false;
function prEnsureSummary() {
  if (PR_SUM_LOADED) { return; }
  if (!document.getElementById('prSummary')) { return; }
  PR_SUM_LOADED = true;
  try { ensurePromptGroups(); } catch (e) { /* 群列表拿不到不影响摘要 */ }
  if (typeof loadSummary === 'function') {
    try { loadSummary(); } catch (e) { console.error('摘要块加载失败：', e); }
  }
  if (typeof loadSummaryEvent === 'function') {
    try { loadSummaryEvent('#sumEventBox'); } catch (e) { /* 事件块坏了不挡别的 */ }
  }
  /* 预热：把**其它群**的"最近一次压缩"在后台先拉一遍（服务端有进程内缓存），
     这样第一次切过去也不用等扫描。失败静默 —— 只是预热。 */
  setTimeout(function () {
    (PR.groups || []).forEach(function (g) {
      if (!g || g === PR.group) { return; }
      fetch('/api/prompts/summary_latest?group=' + encodeURIComponent(g), { cache: 'no-store' })
        .catch(function () {});
    });
  }, 900);
}

/* 🔴 task-142③：开着这个 tab 时，**新出现的那一天**要能自己冒出来（不刷页、也不用先点刷新）。
   只做一件事：重扫日期目录 + 重算默认日期（30 秒节流，见 PR_TICK_MS）。
   🔴 只有"要显示的那一天真的变了"才重新取数 —— 否则会出现「下拉写着今天、列表还是昨天」，
      又是状态两个源。同一天里新追加的记录**不**在这里自动刷（免得把用户正翻的
      【加载更多】/正在读的列表顶掉）—— 那是【刷新】的语义。 */
function prTick() {
  var now = Date.now();
  /* 摘要块：任意入口进到这个 tab 后，最迟一拍（5 秒）内把那一块补上（只拉一次） */
  prEnsureSummary();
  if (now - (PR.tickAt || 0) < PR_TICK_MS) { return; }
  PR.tickAt = now;
  return loadPromptDates(false).then(function () {
    if (PR.date === PR.renderedDate) { return; }   /* 显示的那天没变 -> 列表一个字节都不动 */
    return loadPrompts(true, false);               /* ⚠️ 必须 reset：不然会把今天的追加到昨天后面 */
  }).catch(function () {});
}

/* ---------------------------------------------------------------- 页面级群切换（2026-12-06）
   用户：「上下文里面加个切换群聊的功能 切换后里面的上下文 压缩摘要 等等都会切换到另一个群聊去」。
   ⭐ 一行胶囊 = 这一页的"看哪个群"：记录列表、群聊摘要、最近一次压缩 全部跟着它走。
   ⚠️ 原来工具栏里那个「按群筛选上下文」下拉只过滤列表、摘要仍是全群 —— 就是用户说的
      「单独切换压缩摘要的那一行」，已删。状态只有一个源：PR.group。 */
function renderPromptGroupChips() {
  var host = $('#prGroupChips');
  if (!host) { return; }
  /* 2026-12-06 v3（用户：「为啥会有全部群和另一个群 仪表盘里面明明是两个群切换 也没有所谓的
     全部群这种东西」）：去掉「全部群」—— 永远有一个群被选中（默认第一个），和仪表盘一致。 */
  var list = (PR.groups || []).filter(Boolean);
  var cur = PR.group || '';
  if (list.indexOf(cur) < 0) { PR.group = PR.defaultGroup || list[0] || ''; cur = PR.group; }
  var html = '';
  list.forEach(function (g) {
    html += '<button type="button" class="pr-gchip' + (g === cur ? ' is-on' : '')
      + '" data-prgroup="' + esc(g) + '">' + esc(prGroupDisplay(g)) + '</button>';
  });
  patchHtml(host, html);
  bindPromptGroupChips();
}
/* 委托一次绑在容器上（patchHtml 内容相同就不重写 DOM，见规范 §11.22 —— 绝不能每次绑） */
function bindPromptGroupChips() {
  var host = $('#prGroupChips');
  if (!host || host._gbound) { return; }
  host._gbound = true;
  host.addEventListener('click', function (ev) {
    var t = ev.target;
    if (!t || !t.closest) { return; }
    var b = t.closest('[data-prgroup]');
    if (!b) { return; }
    promptGroupSet(b.getAttribute('data-prgroup') || '');
  });
}
/* 切群 = 整页跟着换：重新画胶囊 -> 列表(回到第 1 页) -> 摘要区 -> 最近一次压缩 */
function promptGroupSet(gid) {
  PR.group = gid || '';
  renderPromptGroupChips();
  /* 2026-12-06：这里**只调 loadSummary**（它内部会刷新「最近一次压缩」）。
     以前这里又直接调了一次 loadSummaryEvent -> 两路并发互相覆盖，切快了就会丢内容。 */
  /* 三件事并行：列表 / 当前摘要（快）/ 最近一次压缩（慢，自己先画"正在读取"）。
     2026-12-06：以前事件块串在 loadSummary 后面，切群要先等一次 /api/summary 才动。 */
  var jobs = [loadPrompts(true)];
  try { if (typeof loadSummary === 'function') { jobs.push(loadSummary()); } } catch (e) { /* 摘要块坏了不挡列表 */ }
  try { if (typeof loadSummaryEvent === 'function') { jobs.push(loadSummaryEvent('#sumEventBox')); } } catch (e) { /* 同上 */ }
  return Promise.all(jobs);
}
/* 2026-12-06 v3：胶囊要显示**所有配置的群**（和仪表盘一致），不能只显示"当天有记录"的那一个。
   S.groups 是仪表盘那份（含 label / is_main）；没有就拉一次 /api/groups；都失败才退回本次列表。 */
var PR_GROUPS_ASKED = false;
function fillPromptGroups(groups) {
  var ids = [];
  if (typeof S !== 'undefined' && S.groups && S.groups.length) {
    S.groups.forEach(function (g) { if (g && g.group_id) { ids.push(g.group_id); } });
  }
  (groups || []).forEach(function (g) { if (g && ids.indexOf(g) < 0) { ids.push(g); } });
  if (!ids.length) { return; }
  PR.groups = ids;
  var main = (typeof S !== 'undefined' && S.groups) ? S.groups.filter(function (g) { return g && g.is_main; })[0] : null;
  PR.defaultGroup = main ? main.group_id : ids[0];
  renderPromptGroupChips();
}
function ensurePromptGroups() {
  if (PR_GROUPS_ASKED) { return; }
  PR_GROUPS_ASKED = true;
  if (typeof S !== 'undefined' && S.groups && S.groups.length) { fillPromptGroups([]); return; }
  get('/api/groups').then(function (d) {
    var items = (d && d.items) || [];
    if (!items.length) { return; }
    if (typeof S !== 'undefined' && (!S.groups || !S.groups.length)) { S.groups = items; }
    fillPromptGroups([]);
  }).catch(function () { /* 拿不到就退回 /api/prompts 的 groups */ });
}

function promptKindLabel(k) {
  /* 2026-10-30（方案 A）：统一走 core/10-utils.js 的 LLM_KIND_META —— 补 toolplan / memory_close /
     memory_judge（旧名），别的页面不再各维护一张表。 */
  return k ? llmKindLabel(k) : '—';
}

function renderPromptList(note) {
  if (!PR.items.length) {
    patchHtml($('#prList'), '<div class="empty">' + esc(note || '这一天没有记录') + '</div>');
    return;
  }
  /* 🔴 2026-10-06 重排（用户：「这块 UI 设计不够好，探讨一个更好的排布，包括回复的卡片」）：
     旧版复用收录日志的 .kl-* —— 时间戳竖排挤在左窄列、卡片不满宽、
     标题/元信息/正文/footer 平铺无层级。新版 .pr-card：
     头行 = 时间 + 类型徽章 + 模型徽章 + 工具徽章 +（右）耗时；
     中 = 回复摘录（2 行截断，悬停看全）；脚行 = 群·人·记录id +（右）查看完整上下文 →。
     时间只显示时分秒（日期由筛选器给定，悬停看全）；点击行为不变（开详情弹窗）。 */
  patchHtml($('#prList'), (PR.items.map(function (x) {
    var _steps = (x.tool_steps == null ? null : Number(x.tool_steps));
    var tools = '';
    if (x.kind === 'reply' && _steps != null) {
      /* tool_steps 由后端同时统计 role=tool 与 tool_events（R2 工具结果注入 R3）。 */
      tools = _steps > 0
        ? '<span class="pr-tag" title="同一轮 R2 工具执行成功步数（含 search / web_search），共 ' + _steps + ' 步">🔧 ' + _steps + ' 步</span>'
        : '<span class="pr-tag" style="color:var(--dim-light);background:var(--panel2);font-weight:400" title="这一轮没有工具执行事件">无工具</span>';
    }
    var fail = x.ok ? '' : '<span class="pr-tag" style="background:var(--bad-bg);color:var(--bad-fg)">失败</span>';
    var t = String(x.time || '');
    var hhmmss = t.length >= 8 ? t.slice(-8) : t;
    var bodyTxt = String((x.reply_head || x.error_head || '')).trim();
    var _win = PR.window || { trigger: 48, keep: 28 };
    var _wN = Number(x.window != null && x.window !== '' ? x.window : (x.msgs_count || 0)) || 0;
    var _tk = Number(_win.trigger) || 0, _kp = Number(_win.keep) || 0;
    /* 2026-12-02（用户：卡片既显示条数也显示轮数）：1 轮 = 问 + 答 = 2 条 */
    var meta = esc(prGroupDisplay(x.group)) + (x.speaker ? ' · ' + esc(x.speaker) : '')
      + ' · ' + fmt(x.chars || 0) + ' 字'
      + ' · 水位 ' + fmt(_wN) + ' 条 / ' + fmt(Math.round(_wN / 2)) + ' 轮'
      + '（满 ' + fmt(_tk) + ' 条 = ' + fmt(Math.round(_tk / 2)) + ' 轮压缩、留 ' + fmt(_kp) + ' 条 = ' + fmt(Math.round(_kp / 2)) + ' 轮）'
      + (x.elapsed != null ? ' · ' + esc(String(x.elapsed)) + 's' : '');
    return '<div class="pr-card' + (x.ok ? '' : ' is-fail') + '" data-date="' + esc(PR.date) + '" data-line="' + x.line + '">'
      + '<div class="pr-head">'
      +   '<span class="pr-time" title="' + esc(PR.date + ' ' + t) + '">' + esc(hhmmss) + '</span>'
      +   '<span class="pr-tag k-' + esc(x.kind || '') + '">' + esc(promptKindLabel(x.kind)) + '</span>'
      +   '<span class="pr-model">' + esc(x.model || '—') + '</span>'
      +   (x.kind === 'reply' && x.plan_model
            ? '<span class="pr-tag k-kbplan" title="同轮的检索规划调用用的模型">规划 · ' + esc(x.plan_model) + '</span>' : '')
      +   tools + fail
      +   '<span class="pr-meta">' + meta + '</span>'
      + '</div>'
      + '<div class="pr-body" title="' + esc(bodyTxt) + '">' + esc(bodyTxt) + '</div>'
      + '<div class="pr-foot">'
      +   '<span>' + esc(prGroupDisplay(x.group))
      +     (x.request_id ? ' · <span class="mono" title="同一次请求的所有调用共用这个 id">' + esc(x.request_id) + '</span>' : '')
      +   '</span>'
      +   '<span class="pr-go">查看完整上下文 →</span>'
      + '</div>'
      + '</div>';
  }).join('')))


;

  var host = $('#prList');
  bindDelegated(host, 'click', '.pr-card', function (ev, row) {
    openPromptDetail(row.getAttribute('data-date'), parseInt(row.getAttribute('data-line'), 10));
  });
  /* 「秒弹」那一环：鼠标一进这张卡就预取整轮数据（悬停到点击之间几百 ms，多数时候已经就位）。
     ⚠️ mouseenter 不冒泡，委托只能用 mouseover；同一张卡只预取一次（row.__pf 标记）。 */
  bindDelegated(host, 'mouseover', '.pr-card', function (ev, row) {
    if (row.__pf) { return; }
    row.__pf = 1;
    var ln = row.getAttribute('data-line');
    (PR.items || []).forEach(function (x) {
      if (String(x.line) === String(ln) && x.request_id) { prefetchPromptRequest(x.request_id); }
    });
  });
}

/* ------------------------------------------------------------------ 上下文页入口钩子
   🔴 2026-12-06（审计 D-01）：摘要块从 loadPrompts 里摘出去以后，这里补两个入口，
     保证"点进来 / 后退回来 / 直接粘贴 #prompts 刷新"都能看到摘要（只拉一次）：
       ① 左栏点「上下文」-> 立刻拉（不用等下一拍心跳）；
       ② hashchange（浏览器后退/前进、手改 hash）-> 切完 tab 再拉。
     ⚠️ 不碰 core/30-tab.js 的 switchTab（那是别的写域）。用 setTimeout(0) 保证
        在 switchTab 把 S.tab 设好之后才判断，别在旧 tab 上误触发。
     ⚠️ 直接带 #prompts 打开的那种由 prTick（每拍 5 秒）兜底，最迟 5 秒内补上。 */
(function () {
  if (typeof document === 'undefined') { return; }
  function prHook() {
    var nav = document.getElementById('mainNav');
    if (nav) {
      bindDelegated(nav, 'click', '[data-tab="prompts"]', function () {
        setTimeout(function () { if (S.tab === 'prompts') { prEnsureSummary(); } }, 0);
      });
    }
    window.addEventListener('hashchange', function () {
      setTimeout(function () { if (S.tab === 'prompts') { prEnsureSummary(); } }, 0);
    });
    /* 首屏就直接落在上下文页（?t=...#prompts 刷新）：boot.js 的 switchTab 在 DOMContentLoaded
       之前就跑完了，那时 hash 没变所以不会有 hashchange —— 这里补一次。 */
    if (S.tab === 'prompts') { prEnsureSummary(); }
  }
  if (document.readyState === 'loading') { document.addEventListener('DOMContentLoaded', prHook); }
  else { prHook(); }
})();
