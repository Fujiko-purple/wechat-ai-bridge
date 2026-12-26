/* ==========================================================================
   pages/55-toolreg.js —— 阶段6 公共工具与能力 + 设置页渲染/看门狗
   来源：原 admin/web/app.js 第 6489-6638 行（共 150 行），按原文件顺序原样切出，逻辑零改动。
   加载顺序见 admin/web/index.html；经典 script（非 ES module / 无构建）。
   ⚠️ 文件头这条 'use strict' 是拆分为多文件后补的：原单文件的 directive 只作用于单个 script，
      拆开后每个文件各声明一次，才能保持与原来一致的严格模式（行为不变）。
   ========================================================================== */
'use strict';

/* ================================================================== 阶段 6：公共工具与能力
   数据来自 GET /api/tools 的 registry 分组（后端 app.tool_registry 的只读视图）。
   ⚠️ 不写死任何工具名：新工具在后端登记一次，下一次读取就出现。
   ⚠️ 公共区纪律（阶段 5）：切号时**不重新请求、不重绘**本块；要更新就点【刷新工具列表】。
   ⚠️ 只在进入设置页时读一次（TOOLREG.loaded 缓存），不塞进 5 秒心跳，不放大轮询。 */
var TOOLREG = { loaded: false, loading: false, data: null, promise: null };
function toolRegShortFp(fp) {
  fp = String(fp || '');
  return fp ? (fp.slice(0, 12) + '…') : '—';
}
function toolRegCard(t, llmNames) {
  t = t || {};
  var isAcct = t.scope === 'account';
  var alsoModel = !!(llmNames && llmNames[t.name]);
  var props = (t.parameters && t.parameters.properties) || {};
  var nparams = Object.keys(props).length;
  var wiredText = t.executable ? '可执行' : (t.wired ? '已接线' : '待接线');
  var wiredCls = (t.executable || t.wired) ? 'ok' : 'off';
  var reason = t.available_reason ? ('（' + t.available_reason + '）') : '';
  var avail = t.available ? '' : ('<span style="color:var(--warn-fg)"> · 当前不可用' + esc(reason) + '</span>');
  return '<div class="toolreg-card" data-tool-name="' + esc(t.name) + '"'
    + ' data-tool-scope="' + esc(t.scope) + '">'
    + '<div class="toolreg-hd"><b class="mono">' + esc(t.name) + '</b>'
    + '<span class="toolreg-tag ' + (isAcct ? 'acct' : 'pub') + '">' + (isAcct ? '账号' : '公共') + '</span>'
    + (alsoModel ? '<span class="toolreg-tag llm" title="同一工具也会作为 R2 模型工具发送">模型工具</span>' : '')
    + '<span class="badge ' + wiredCls + ' mini" title="可执行 = 作用域可用且执行后端已接线">'
    + wiredText + '</span></div>'
    + '<div class="toolreg-desc">' + esc(t.description) + '</div>'
    + '<div class="toolreg-meta">来源 ' + esc(t.source || t.category || '—')
    + ' · 参数 ' + fmt(nparams) + ' 个 · 副作用 ' + esc(t.effect) + avail + '</div>'
    + '</div>';
}
/* 模型工具（LLM tools）是**另一类** —— 随 R2 请求以 tools 字段发给模型
   （search / web_search / save_memory）；search 同时属于公共 registry，卡片双标签说明。
   数据来自 /api/tools 的 items（老后端没有 items -> 明说没有，不空窗）。 */
function toolRegLlmCard(t) {
  t = t || {};
  var params = (t.params || []);
  var names = params.map(function (p) { return (p && p.name) || ''; }).filter(Boolean);
  return '<div class="toolreg-card toolreg-card-llm" data-tool-name="' + esc(t.name) + '" data-tool-kind="llm">'
    + '<div class="toolreg-hd"><b class="mono">' + esc(t.name) + '</b>'
    + '<span class="toolreg-tag llm">模型工具</span>'
    + (t.round ? '<span class="toolreg-tag llm" title="使用的模型调用阶段">'
        + esc(t.round === 'R2' ? '工具规划' : (t.round === 'R4' ? '记忆判断' : t.round)) + '</span>' : '')
    + (t.also_public ? '<span class="toolreg-tag pub" title="同一工具也是公共 registry 能力">公共</span>' : '')
    + '<span class="badge mini" title="随主请求的 tools 字段发送">LLM tools</span></div>'
    + '<div class="toolreg-desc">' + esc(t.description || '') + '</div>'
    + '<div class="toolreg-meta">参数 ' + fmt(params.length) + ' 个'
    + (names.length ? ('：' + esc(names.join(' / '))) : '')
    + ' · 来源 ' + esc(t.where || '—') + '</div>'
    + '</div>';
}
function renderToolRegistry(d) {
  var list = $('#toolRegList');
  if (!list) { return; }
  var reg = (d && d.registry) || {};
  var groups = reg.groups || (d && d.tools) || { public: [], account: [] };
  var pubAll = groups.public || [];
  var accAll = groups.account || [];
  var counts = reg.counts || {};
  var llm = (d && d.items) || [];
  var llmNames = {};
  llm.forEach(function (x) { if (x && x.name) { llmNames[x.name] = true; } });
  /* 分类维度说明：公共/账号是作用域；模型工具是模型暴露方式。
     search 同时属于两者，只在模型工具区展示一次，避免同一卡片出现两遍。 */
  var pub = pubAll.filter(function (x) { return !llmNames[(x || {}).name]; });
  var acc = accAll.filter(function (x) { return !llmNames[(x || {}).name]; });
  var acct = (d && d.tool_account) || reg.account_id || '';
  var html = '';
  html += '<div class="toolreg-sub">模型工具（LLM tools）· 随请求发送 · ' + fmt(llm.length) + ' 个</div>';
  html += llm.length
    ? ('<div class="toolreg-grid toolreg-grid-llm">' + llm.map(toolRegLlmCard).join('') + '</div>')
    : '<div class="empty">这个后端没返回模型工具列表（老版本）</div>';
  html += '<div class="toolreg-sub">注册表公共能力 · 不直接挂模型 · ' + fmt(pub.length) + ' 个'
    + (pub.length !== pubAll.length ? '（另 ' + fmt(pubAll.length - pub.length) + ' 个模型工具见上）' : '') + '</div>';
  html += pub.length
    ? ('<div class="toolreg-grid">' + pub.map(function (x) { return toolRegCard(x); }).join('') + '</div>')
    : '<div class="empty">注册表里没有其它公共能力</div>';
  html += '<div class="toolreg-sub">注册表账号能力 · 仅当前账号 · ' + fmt(acc.length) + ' 个'
    + (acct ? '' : ' · 当前没有账号上下文（不可见）') + '</div>';
  html += acc.length
    ? ('<div class="toolreg-grid">' + acc.map(toolRegCard).join('') + '</div>')
    : '<div class="empty">没有账号能力</div>';
  patchHtml(list, html);
  list.setAttribute('data-loaded', '1');
  var meta = $('#toolRegMeta');
  if (meta) {
    /* 2026-12-06：摘要只留用户看得懂的四项；「注册表指纹 / 含 N 个模型工具」这类实现细节进 title。
       ⚠️ 测试钉了「公共 4」和「账号 2」这两个短语（tests_frontend_zone:473），别改措辞。 */
    meta.textContent = '模型工具 ' + fmt(llm.length)
      + ' · 公共 ' + fmt(pubAll.length)
      + ' · 账号 ' + fmt(accAll.length)
      + ' · 当前账号 ' + (acct || '—')
      + ' · 已接线 ' + (counts.executable == null ? '—' : fmt(counts.executable));
    meta.title = '公共里含 ' + fmt(pubAll.length - pub.length) + ' 个模型工具'
      + ' · 注册表指纹 ' + toolRegShortFp(reg.fingerprint);
  }
}
function loadToolRegistry(force) {
  var list = $('#toolRegList');
  if (!list) { return Promise.resolve(null); }
  if (TOOLREG.loading && TOOLREG.promise) { return TOOLREG.promise; }
  if (TOOLREG.loaded && !force) { return Promise.resolve(TOOLREG.data); }
  TOOLREG.loading = true;
  list.setAttribute('data-loaded', 'loading');
  TOOLREG.promise = get('/api/tools').then(function (d) {
    TOOLREG.data = d;
    TOOLREG.loaded = true;
    renderToolRegistry(d);
    return d;
  }).catch(function (e) {
    TOOLREG.loaded = false;
    list.setAttribute('data-loaded', 'err');
    patchHtml(list, '<div class="empty">读取工具注册表失败：' + esc((e && e.message) || e)
      + '<br><span class="hint u-mt2 u-mb0">（只是这一块读不到，其它设置不受影响）</span></div>')
;
    var meta = $('#toolRegMeta');
    if (meta) { meta.textContent = '读取失败'; }
    return null;
  }).then(function (x) {
    TOOLREG.loading = false;
    return x;
  });
  return TOOLREG.promise;
}
function renderSettings() {
  if (!S.status) { refreshStatus().then(renderSettings).catch(function () {}); return; }
  /* 2026-12-06：图片跟随窗口的当前值（读一次 kv；失败不挡这一页的其它渲染） */
  try { loadImgWindow(); } catch (e) { /* 读不到就显示上一次的值 */ }
  var s = S.status, wd = s.watchdog || {};
  $('#wdTimeout').textContent = wd.timeout == null ? 15 : wd.timeout;
  $('#wdGrace').textContent = wd.grace == null ? 10 : wd.grace;
  /* 2026-12-06：面上一句「看门狗：已启动 · 空闲 X 秒」；心跳次数这类备查数字进 title。 */
  var st = '看门狗：' + (wd.armed ? '已启动' : '待页面加载后启动')
    + ' · 空闲 ' + (wd.idle_sec == null ? '—' : wd.idle_sec + ' 秒');
  if (wd.pending) st += ' · ⚠️ 待关机中（还剩 ' + (wd.grace_left_sec == null ? '?' : wd.grace_left_sec) + ' 秒）';
  $('#wdState').textContent = st;
  $('#wdState').title = '最近心跳 ' + (wd.beats || 0) + ' 次' + (wd.pending ? ' · 待关机中' : '');
  var rows = [
    ['本页面地址', window.location.origin],
    ['进程 PID', String(s.pid)],
    ['启动时间', fmtTime(s.started_at) + '（已运行 ' + (s.uptime_text || dur(s.uptime_sec)) + '）'],
    ['机器人名字', s.bot_name || '—'],
    ['@ 触发别名', (s.name_aliases || []).join(' / ') || '—'],
    ['管理的群', (s.groups || []).map(function (x) { return x.label + (x.sandbox ? '(沙箱)' : '') + ' ' + x.group_id; }).join('　') || '—'],
    ['当前模型', s.model || '—'],
    ['模型接口', s.ai_base_url || '—'],
    ['发送模式', s.sender_mode || '—'],
    ['知识库', (s.kb_total == null ? '—' : s.kb_total + ' 条') + '（启用 ' + (s.kb_enabled == null ? '—' : s.kb_enabled) + '）'],
    ['人设长度', (s.persona_len == null ? '—' : s.persona_len + ' 字符')],
    ['日志缓冲', (s.logs ? s.logs.count + ' / ' + s.logs.capacity + ' 条' : '—')],
    ['数据来源', '机器人本地保存的记录'],
    ['用量统计', s.usage_available ? '已启用' : '未启用（等 store 的 usage_* 落地）']
  ];
  patchHtml($('#setRows'), rows.map(function (r) {
    return '<tr><td class="u-dim">' + esc(r[0]) + '</td><td class="mono">' + esc(r[1]) + '</td></tr>';
  }).join(''))

;
}
/* 🔴 2026-12-06：那个「自动停止开关」的保存函数（POST /api/control/autostop）已整体删除 ——
   那个接口早被产品废掉（关页面一律不停），前端还留着入口，于是点一次就写一条死请求、
   刷两条 WARN。要停机器人只有「立即停止」/ 启动器 stop 两个出口。 */
async function stopBot() {
  if (!(await confirmDialog({
    title: '停止机器人？',
    body: '停止后微信里就不会再自动回复了。<br><br>'
      + '启动器会保持常驻：这个页面<b>不会断开</b>，停好后点「启动机器人」即可恢复，'
      + '不用关页面、也不用重开快捷方式。<br>'
      + '（<b>不会往群里发任何消息</b>）',
    okText: '停止机器人', danger: true
  }))) return;
  LAUNCHER.starting = false;
  LAUNCHER.stopping = true;
  backendDownShow('正在停止机器人…',
    '启动器会停掉机器人但保持常驻，页面不会断开；停好后点「启动机器人」即可恢复。');
  $('#statusDot').classList.add('err');
  patchHtml($('#meta'), '<b class="u-bad">机器人正在停止…</b><br>页面会保持打开');
  /* 页面由启动器提供时走 /api/launcher/stop（优雅停 bot、launcher 常驻）；
     直接开 bot 内部端口时退回 bot 自己的 /api/control/stop。 */
  api('/api/launcher/stop', {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}'
  }).catch(function () {
    return send('POST', '/api/control/stop', {});
  }).catch(function (e) {
    LAUNCHER.stopping = false;
    toast('停止失败：' + e.message, 'bad');
  });
}
