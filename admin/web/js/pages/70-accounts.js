/* ==========================================================================
   pages/70-accounts.js —— 多账号切换 + 只读模式（页头账号下拉/徽标）
   来源：原 admin/web/app.js 第 10421-10807 行（共 387 行），按原文件顺序原样切出，逻辑零改动。
   加载顺序见 admin/web/index.html；经典 script（非 ES module / 无构建）。
   ⚠️ 文件头这条 'use strict' 是拆分为多文件后补的：原单文件的 directive 只作用于单个 script，
      拆开后每个文件各声明一次，才能保持与原来一致的严格模式（行为不变）。
   ========================================================================== */
'use strict';

/* ================================================================== 多账号切换（2026-10-17 第 2 步；阶段 5 改为不刷新）
   位置：页头 .hdr-right（不新增 data-tab：旧测试把 tab 数量断言为 13）。
   列表：GET /api/accounts（后端每次现算，不缓存）。
         state 徽标：ready=绿（可收发）/ locked=灰（只读：能看历史，发不出去）。
   切换：POST /api/account/switch。
         · hot_switched:true -> 真热切已生效：**不 reload**，只重取 /api/accounts + /api/status
           + 当前账号区 tab；公共区不发新请求（设计 §8.1 / §8.6）。
         · need_restart:true -> 旧软重启路径：仍把提示带过 reload（进程需重启才生效）。
   失败：后端一次调用就返回（SwitchRejected=400 / SwitchUnconfirmed=500 / 没有 stop=501），
         前端**不自动重试**，只把原因显示出来，页面保持原样、不刷新。 */
var ACCT = { items: [], selected: null, busy: false };

function acctStateMeta(state) {
  if (state === 'ready') { return { txt: '可收发', cls: 'ok', color: 'var(--ok-fg)' }; }
  if (state === 'locked') { return { txt: '只读', cls: 'off', color: 'var(--dim)' }; }
  if (state === 'disabled') { return { txt: '已停用', cls: 'bad', color: 'var(--bad)' }; }
  if (state === 'degraded') { return { txt: '部分可用', cls: 'warn', color: 'var(--warn)' }; }
  return { txt: '待确认', cls: 'off', color: 'var(--dim)' };
}

/* ---------------- 只读模式（BOT_USE_SELECTED=1）----------------
   后台 /api/status 的 login_state / readonly / readonly_reason / account 是**唯一判据**
   （app/readonly.py 现算；前端不再自己拼第二份状态）。
   徽标复用页头 #acctDot / #acctBadge：只读 = 黄色 + 「只读（未登录）」，
   提示文案说明原因与恢复方式；不新增 data-tab（仍是 13 个）。 */
var ACCT_REASON_TEXT = {
  no_accounts: 'accounts.json 里没有任何账号，进程无法绑定发信账号',
  not_logged_in: '未探测到微信登录',
  no_matching_account: '微信当前登录的号不在 accounts.json 里',
  account_missing: '启动时绑定的账号已不在 accounts.json 里',
  account_mismatch: '微信当前登录的是另一个账号（与进程绑定的不一致）',
  account_not_ready: '账号数据源不可用或已停用（state 不是 ready）',
  status_error: '读取账号状态失败（按只读处理）',
  guard_error: '启动守卫异常（按只读处理）'
};

function acctReadonlyMeta() {
  var s = S.status || {};
  /* 只有走过 BOT_USE_SELECTED 守卫的进程才认 /api/status 的只读字段。
     默认模式（readonly_guard=false）继续用 /api/accounts 的旧渲染 —— 默认界面不变。 */
  if (!s.readonly_guard) { return null; }
  if (typeof s.readonly === 'undefined') { return null; }
  var reason = String(s.readonly_reason || '');
  var loginState = String(s.login_state || '');
  if (!s.readonly) {
    return { readonly: false, reason: '', loginState: loginState, txt: '', hint: '' };
  }
  var txt = '只读（不可发）';
  if (loginState === 'not_logged_in' || reason === 'not_logged_in') { txt = '只读（未登录）'; }
  else if (reason === 'no_accounts') { txt = '只读（无账号）'; }
  else if (reason === 'account_mismatch') { txt = '只读（账号不匹配）'; }
  else if (reason === 'no_matching_account') { txt = '只读（未匹配账号）'; }
  else if (reason === 'account_not_ready') { txt = '只读（账号不可用）'; }
  return { readonly: true, reason: reason, loginState: loginState,
           txt: txt, hint: ACCT_REASON_TEXT[reason] || ('只读：' + (reason || '账号不可用')) };
}

/* 只画徽标 + 提示（下拉的选项由 renderAccounts 负责）。两处都调它，避免两套文案。 */
function acctPaintBadge() {
  if (typeof ACCT === 'undefined' || !ACCT) { return; }
  var badge = $('#acctBadge'), dot = $('#acctDot'), sel = $('#acctSel');
  if (!badge || !dot) { return; }
  var live = acctReadonlyMeta();
  var s = S.status || {};
  var guard = !!s.readonly_guard;
  var cur = acctFind(acctCurrentId());
  var meta, tip;
  if (live && live.readonly) {
    meta = { txt: live.txt, cls: 'warn', color: 'var(--warn)' };
    tip = '只读模式：' + live.hint
        + '\n进程账号：' + (s.account || '（无）')
        + (s.login_account ? ('（登录：' + s.login_account + '）') : '')
        + '\n能读历史 / 检索 / 网页，不能发消息。'
        + '\n恢复到进程绑定账号后自动恢复发送；换号请用页头下拉（热切可用时立即生效）。';
  } else if (!ACCT.items.length) {
    /* /api/accounts 还没回来（或真的没有账号）：只读时仍要显示黄色徽标 */
    if (!(live && live.readonly)) { badge.hidden = true; dot.style.background = 'var(--dim)'; return; }
    meta = { txt: live.txt, cls: 'warn', color: 'var(--warn)' };
    tip = '只读模式：' + live.hint;
  } else if (cur) {
    meta = acctStateMeta(cur.state);
    tip = (cur.display_name || cur.id) + '：' + meta.txt
        + (cur.subject_id ? ('\nwxid: ' + cur.subject_id) : '')
        + (cur.error_code ? ('\n状态码: ' + cur.error_code) : '')
        + (guard ? ('\n进程账号：' + (s.account || '（未知）')) : '');
  } else {
    meta = { txt: '未选择', cls: 'off', color: 'var(--dim)' };
    tip = '还没有选择账号';
  }
  badge.hidden = false;
  badge.textContent = meta.txt;
  badge.className = 'badge mini ' + meta.cls;
  dot.style.background = meta.color;
  tip += '\n切换优先热切（立即生效、页面不刷新）；热切不可用时退回软重启，需要重启进程。';
  if (sel) { sel.title = tip; }
  var box = $('#acctSwitch'); if (box) { box.title = tip; }
}


function renderAcctStatus() {
  acctPaintBadge(); acctPaintScope();
  if (typeof acctPaintPill === 'function') { acctPaintPill(); }
}

function acctErrText(err) {
  /* api() 遇到对象形式的 detail 会 JSON.stringify —— 这里把后端那句 reason 挖出来 */
  var msg = String((err && err.message) || err || '');
  try {
    var o = JSON.parse(msg);
    if (o && (o.reason || o.message)) { return String(o.reason || o.message); }
  } catch (e) { /* 不是 JSON：原样用 */ }
  return msg || '切换失败';
}

function acctFind(id) {
  for (var i = 0; i < ACCT.items.length; i++) { if (ACCT.items[i].id === id) { return ACCT.items[i]; } }
  return null;
}


function acctSelectedId() {
  if (typeof ACCT === 'undefined' || !ACCT) { return ''; }
  var s = S.status || {};
  return String(ACCT.selected || s.account || '');
}

function acctCurrentId() {
  if (typeof ACCT === 'undefined' || !ACCT) { return ''; }
  var s = S.status || {};
  if (s.readonly_guard && s.account) { return String(s.account); }
  return acctSelectedId();
}

function acctCurrentName() {
  var id = acctSelectedId();
  var cur = acctFind(id);
  if (cur) { return cur.display_name || cur.id; }
  return id || '—';
}


function acctPaintScope() {
  if (typeof ACCT === 'undefined' || !ACCT) { return; }
  var id = acctSelectedId();
  var name = acctCurrentName();
  $$('#navAcctName, [data-acct-name]').forEach(function (el) { el.textContent = name; });
  var cur = acctFind(id);
  var meta = cur ? acctStateMeta(cur.state) : null;
  var st = $('#navAcctState');
  if (st) {
    st.textContent = meta ? (' · ' + meta.txt) : (ACCT.items.length ? '' : ' · 未选择');
    st.className = 'nav-gstate' + (meta ? ' is-' + meta.cls : '');
    st.title = meta ? meta.txt : '';
  }
  var box = document.querySelector('#mainNav [data-navgroup="account"]');
  if (box) {
    box.setAttribute('aria-label', '账号区：当前账号 ' + name
      + (meta ? ('，' + meta.txt) : '') + '，仅本账号私有');
  }
}

/* 切号结果条（页面顶部，role=status）。成功 / 失败都走这里；不依赖 reload。 */
var ACCT_NOTICE_TIMER = null;
function acctNotice(msg, kind) {
  var el = $('#acctNotice');
  if (!el) { toast(msg, kind); return; }
  el.textContent = String(msg || '');
  el.hidden = false;
  el.className = 'acct-notice show' + (kind ? ' ' + kind : '');
  if (ACCT_NOTICE_TIMER) { clearTimeout(ACCT_NOTICE_TIMER); }
  ACCT_NOTICE_TIMER = setTimeout(function () {
    el.className = 'acct-notice';
    ACCT_NOTICE_TIMER = setTimeout(function () {
      if (el.className === 'acct-notice') { el.hidden = true; }
    }, 220);
  }, 6500);
}

/* 🔴 2026-12-05（阶段 1.5）切号后哪些页要重拉 —— 按**后端是否按账号过滤**定，不是按「公共/账号区」定。
   旧代码：公共区一律不重拉。
   但后端这几个公共接口都走 _group_scope / 账号键过滤：
     /api/status（群列表 + 计数）、/api/groups、/api/kb、/api/kb/log、/api/game/*、
     /api/summary、/api/prompts（群下拉）、/api/messages（按账号键）、/api/group_members
   -> 切号后不重拉，页面上还是**旧账号的群和数字**（用户以为没切成功）。
   ⭐ 现在分三类：
     ① 账号区 3 个 tab：照旧重拉（数据本来就是这个号的）；
     ② 按账号过滤的公共页：清掉 VIEW_AT 缓存 + 重拉当前这一页；
     ③ 不按账号过滤的公共页（用量统计 / 运行日志 / 设置）：一个请求都不发、DOM 原样保留
        —— 保住「切号不刷新公共区」那条保护意图。
   ⚠️ 只重拉**当前可见的那一页**（别的页等用户切过去时按 TTL 自然重拉），
      否则切一次号会并发打十几个接口。 */
var ACCT_SCOPED_PUBLIC = {
  dash: function () { loadGroups(true); return loadDash(true); },

  kb: function () {
    if (typeof kbIsDetailOpen === 'function' && kbIsDetailOpen()) { loadKbDetail(); }
    else { loadKbBlocks(); }
    return loadForge();
  },
  kblog: function () { return loadKbLog(true); },
  prompts: function () { return loadPrompts(true, true); },
  messages: function () { return loadMessages(false); },
  members: function () { return loadMembers(); },
  game: function () { return loadGame(); }
};
/* 不按账号过滤的公共页：切号时**一个请求都不发**（用量 / 日志 / 设置）。 */
var ACCT_UNSCOPED_PUBLIC = { usage: 1, logs: 1, settings: 1 };

function acctReloadCurrentTab() {
  var name = S.tab;
  VIEW_AT[name] = 0;

  if (name === 'persona') { loadPersona(true); return true; }
  if (name === 'models') {
    S.fo = null;
    loadFailover();
    try { loadModels(); } catch (e) { console.error('切号后 loadModels 抛错：', e); }
    return true;
  }
  if (name === 'stickers') {
    ST_CACHE = {};
    loadStickers(false, true);
    return true;
  }
  /* 按账号过滤的公共页：清缓存 + 重拉（数据是**新账号**的） */
  if (ACCT_SCOPED_PUBLIC[name]) {
    try { ACCT_SCOPED_PUBLIC[name](); } catch (e) { console.error('切号后重拉 ' + name + ' 失败：', e); }
    return true;
  }
  if (ACCT_UNSCOPED_PUBLIC[name]) { return false; }
  return false;
}

/* 热切成功：不 reload，按「账号列表 + 状态 + 当前账号区 tab」局部刷新。
   失败不会回滚已经生效的热切（后端契约：一次调用就是最终结果），只提示刷新失败。 */
function acctApplyHotSwitch(r, target) {
  var id = String((r && r.account) || (target && target.id) || '');
  var name = (target && (target.display_name || target.id)) || id || '—';
  ACCT.busy = false;
  ACCT.selected = id;
  if (S.status && id) { S.status.account = id; }
  acctPaintScope();                 /* 先让标题跟上，不等网络 */
  acctPaintBadge();
  var sel = $('#acctSel');
  if (sel) { sel.disabled = false; if (id) { sel.value = id; } }
  var reloaded = acctReloadCurrentTab();
  acctNotice('已切换到「' + name + '」'
    + (reloaded ? ' · 本页已按新账号重新加载'
                 : ' · 这一页不按账号区分，未重新加载'), 'ok');
  return Promise.all([loadAccounts(), refreshStatus(true)]).catch(function (e) {
    acctNotice('已切换到「' + name + '」，但刷新账号列表 / 状态失败：' + acctErrText(e), 'bad');
  });
}

function renderAccounts(d) {
  ACCT.items = (d && d.accounts) || [];
  ACCT.selected = (d && d.selected) || '';
  var sel = $('#acctSel');
  if (!sel) { return; }
  if (!ACCT.items.length) {
    patchHtml(sel, '<option value="">（没有账号）</option>');
    sel.disabled = true;
    acctPaintBadge();     /* 只读（未登录）时仍要显示黄色徽标，不能直接 hidden */
    acctPaintScope();     /* 没有账号也要把左栏 / 页面标签落到「—」 */
    return;
  }
  var cur = acctFind(ACCT.selected);
  var html = '';
  if (!cur) {
    /* 没有 selected / selected 指向已不存在的号：给个空选项，别假装选中第一个 */
    html += '<option value="">' + (ACCT.selected ? '（选中的账号已不存在）' : '（未选择）') + '</option>';
  }
  html += ACCT.items.map(function (a) {
    var m = acctStateMeta(a.state);
    return '<option value="' + esc(a.id) + '">' + esc(a.display_name || a.id) + ' · ' + m.txt + '</option>';
  }).join('');
  patchHtml(sel, html);
  sel.disabled = false;
  sel.value = cur ? cur.id : '';
  acctPaintBadge();       /* 徽标文案/颜色只在这一处画（同时认 /api/status 的只读态） */
  acctPaintScope();
}

/* 改显示名（任务 B）：唯一事实源 = accounts.json 的 display_name。
   为什么要有这个入口：以前只能改 config.bot.name（重启才生效），accounts.json 的
   display_name 没有任何入口；改了也不会联动页头 / 表情库块名 / 人设页标题。
   改完三件事：① loadAccounts()（下拉 / 左栏「当前账号」/ 人设页标题 data-acct-name）
              ② refreshStatus(true)（页头机器人名 + S.botName -> 表情库块名 ST_BLOCK_LABEL）
              ③ afterWrite()（当前页面按新名字重渲染） */
function acctRenameOpen() {
  var cur = acctFind(acctSelectedId());
  if (!cur) {
    toast('账号列表还没加载，暂时改不了名字', 'bad');
    return;
  }
  var inp = $('#acctRenameInput');
  if (!inp) { return; }
  inp.value = cur.display_name || cur.id;
  var hint = $('#acctRenameHint');
  if (hint) {
    hint.textContent = '账号 id：' + cur.id
      + '（改名只改显示名；数据目录 data/accounts/' + cur.id + '/ 不变）';
  }
  openModal('acctRenameModal');
  setTimeout(function () { try { inp.focus(); inp.select(); } catch (e) { /* 忽略 */ } }, 30);
}

function acctRenameSubmit() {
  var cur = acctFind(acctSelectedId());
  var inp = $('#acctRenameInput');
  if (!cur || !inp) { return; }
  var name = String(inp.value || '').trim();
  if (!name) { toast('显示名不能为空', 'bad'); try { inp.focus(); } catch (e) {} return; }
  /* 审计 A22：不再裸 btn.disabled —— asAction 管在途锁（双击 = 两次 POST = 两次写盘）+ 转圈换文案 + 一定恢复。
     返回值 null = 已有请求在途，这次点击直接忽略。 */
  var act = asAction($('#acctRenameOk'), '保存中…');
  if (!act) { return; }
  var before = cur.display_name || cur.id;
  send('POST', '/api/account/rename', { account: cur.id, display_name: name })
    .then(function (r) {
      var now = (r && r.display_name) || name;
      act.end();
      closeModal('acctRenameModal');
      return Promise.all([loadAccounts(), refreshStatus(true)]).then(function () {
        try { if (typeof afterWrite === 'function') { afterWrite(); } } catch (e) { /* 重渲染失败不影响改名 */ }
        /* 🔴 2026-12-06（审计 A20）：改名是**页面级状态变化**，反馈只走顶部 acctNotice 一条。
           以前这里还同时 toast 一句「已改名：A -> B」—— 同一件事两条提示、两处消息抢注意力。 */
        acctNotice('账号显示名已改为「' + now + '」——页头 / 账号下拉 / 表情库块名 / 人设页标题已同步', 'ok');
      });
    })
    .catch(function (err) {
      act.end();
      toast('改名失败：' + acctErrText(err), 'bad');
    });
}

/* 🔴 2026-12-05（阶段 3）：改显示名的入口从顶栏那个 ✏️ 搬进账号浮层。
   顶栏那个按钮还在（不破坏旧锚点），但视觉上已经不属于账号切换那件事了。
   ⚠️ 技术债 TD「154 处顶层立即执行」：原来紧跟在这段注释后面的 6 个
      if ($('#acctRename*')) 绑定已**原样**收进文件尾的 bindAccountEvents 函数（顺序不变），
      由 boot.js 统一调用；本文件不再在求值时就绑监听。
   ⚠️ acctOpenRename 必须留在**顶层**：loadAccounts() 里用 typeof acctOpenRename === 'function'
      判它（收进函数体会变成 'undefined'，语义就变了）。 */
function acctOpenRename() { acctRenameOpen(); }

function loadAccounts() {
  if (!$('#acctSwitch') && !$('#acctPill')) { return Promise.resolve(); }
  return get('/api/accounts').then(function (d) {
      renderAccounts(d);
      ACCT.err = '';
      if (typeof acctPaintPill === 'function') { acctPaintPill(); }
      if (typeof acctOpenRename === 'function') { /* 浮层已开就重画 */ }
      if (typeof ACCT_POP !== 'undefined' && ACCT_POP.open) { acctRenderPop(); }
      return d;
    })
    .catch(function (e) {
      ACCT.err = acctErrText(e);
      var sel = $('#acctSel');
      if (sel) { patchHtml(sel, '<option value="">账号列表读不到</option>'); sel.disabled = true; }
      var badge = $('#acctBadge'); if (badge) { badge.hidden = true; }
      acctPaintScope();
      if (typeof acctPaintPill === 'function') { acctPaintPill(); }
    });
}

function switchAccount(id) {
  if (!id || ACCT.busy || id === ACCT.selected) { return; }
  var target = acctFind(id);
  if (!target) { return; }
  /* 🔴 2026-12-05（阶段 3.3）只读 / 已停用 / 待确认的号：点了**不切换**，
     也不弹「确认切换？」再失败一次 —— 直接告诉用户为什么不能切。
     旧行为：点一个只读号 -> 确认框 -> 切换失败 -> 顶部一条红字，用户不知道自己错在哪。 */
  var st = target.state;
  if (st !== 'ready' && st !== 'degraded') {
    var why = st === 'locked' ? '这个号现在是只读（能读历史 / 检索，发不出去）——'
      + '先让微信登录上这个号，再回来切。'
      : (st === 'disabled' ? '这个号在 accounts.json 里被停用了 —— 先启用它再切。'
         : '这个号的状态还没确认（机器人还没探测到登录）—— 稍后再试。');
    toast('「' + (target.display_name || target.id) + '」不能切换：' + why, 'warn');
    if (typeof ACCT_POP !== 'undefined' && ACCT_POP.open) { acctRenderPop(); }
    return;
  }
  var m = acctStateMeta(target.state);
  confirmDialog({
    title: '切换到「' + (target.display_name || target.id) + '」？',
    body: '当前状态：<b>' + esc(m.txt) + '</b>。<br>切换会先尝试热切（停旧号 -> 建新号 -> 恢复），'
        + '成功后<b>立即生效、页面不刷新</b>；若本进程还没就绪，会退回软重启并提示需要重启机器人进程。'
        + '<br>' + (target.can_send ? '该号可收发消息。'
                                   : '该号只读：能看历史，但发不出去（未登录或已停用）。'),
    okText: '切换',
    danger: true
  }).then(function (yes) {
    if (!yes) { loadAccounts(); return; }
    ACCT.busy = true;
    var sel = $('#acctSel'); if (sel) { sel.disabled = true; }
    if (typeof acctPaintPill === 'function') { acctPaintPill(); }   /* 胶囊立刻显示「切换中…」*/
    send('POST', '/api/account/switch', { account: id }).then(function (r) {
      if (r && r.hot_switched === true) {
        /* 阶段 5：真热切已生效 -> 不 location.reload，局部刷新账号相关数据 */
        acctApplyHotSwitch(r, target);
        return;
      }

      try {
        sessionStorage.setItem('wxbot.acct.switched',
          '已切换到「' + (target.display_name || target.id) + '」（generation ' + r.generation
          + '）—— 本进程还没热切就绪，请重启机器人进程让新账号生效');
      } catch (e) { /* 隐私模式：无所谓 */ }
      location.reload();
    }).catch(function (err) {
      /* 后端一次就返回最终结果（不重试）；失败展示原因、不刷新页面、恢复下拉 */
      ACCT.busy = false;
      var sel2 = $('#acctSel'); if (sel2) { sel2.disabled = false; }
      if (typeof acctPaintPill === 'function') { acctPaintPill(); }
      var reason = acctErrText(err);
      /* 🔴 2026-12-06（审计 A20）：切号失败只留**顶部那一条**。以前这里同时再 toast 一遍
         「切换失败：…」—— 同一句话两条提示（且 toast 的 bad 不会自动消失，会一直挂着）。
         acctNotice 是页面级状态条：会写明“页面未刷新、仍是哪个号”，比 toast 信息更全。 */
      acctNotice('切换失败：' + reason + '（页面未刷新，仍是「' + acctCurrentName() + '」）', 'bad');
      loadAccounts();
    });
  });
}

/* ==========================================================================
   事件绑定（技术债 TD「154 处顶层立即执行散在 8 个文件」· 本文件 8 处）
   原来这些语句在**脚本求值时就执行**：加载顺序 = 隐式依赖，任何一处抛错都会静默少绑一批
   监听（页面「点了没反应」却找不到报错来源）。现在收进具名函数，由 boot.js 在固定次序里
   调用 —— **本文件不调用自己**，调用点只有 boot.js 的启动段。
   ⚠️ 函数体里的语句与原来的顶层块逐字一致（只做了 +2 缩进）、顺序不变；原注释全部保留。
   ========================================================================== */
function bindAccountEvents() {
  /* ---------------- 本组来自原 L362-L384：改名按钮 / 改名浮层（6 处绑定）---------------- */
  /* 🔴 2026-12-05（阶段 3）：改显示名的入口从顶栏那个 ✏️ 搬进账号浮层。
     顶栏那个按钮还在（不破坏旧锚点），但视觉上已经不属于账号切换那件事了。 */
  if ($('#acctRenameBtn')) {
    $('#acctRenameBtn').addEventListener('click', acctRenameOpen);
  }
  if ($('#acctRenameOk')) {
    $('#acctRenameOk').addEventListener('click', acctRenameSubmit);
  }
  if ($('#acctRenameCancel')) {
    $('#acctRenameCancel').addEventListener('click', function () { closeModal('acctRenameModal'); });
  }
  if ($('#acctRenameClose')) {
    $('#acctRenameClose').addEventListener('click', function () { closeModal('acctRenameModal'); });
  }
  if ($('#acctRenameModal')) {
    $('#acctRenameModal').addEventListener('click', function (e) {
      if (e.target === $('#acctRenameModal')) { closeModal('acctRenameModal'); }
    });
  }
  if ($('#acctRenameInput')) {
    $('#acctRenameInput').addEventListener('keydown', function (e) {
      if (e.key === 'Enter') { e.preventDefault(); acctRenameSubmit(); }
    });
  }

  /* ---------------- 本组来自原 L465-L472：#acctSel 下拉 + 胶囊/浮层初始化（1 处）----------------
     ⚠️ 外层 if ($('#acctSel')) 里还套了一个**一模一样**的 if ($('#acctSel')) —— 这是原文件
        里就有的冗余（内层判断恒真），本轮按原样搬过来、没有改（见报告「怪东西」）。
     整组按原缩进 +2 搬入，语句一字未改。 */
  if ($('#acctSel')) {
  /* 隐藏的 #acctSel 仍然绑定（读屏 / 旧测试的兼容锚点）；真正的交互走胶囊 + 浮层。 */
  if ($('#acctSel')) {
    $('#acctSel').addEventListener('change', function () { switchAccount(this.value); });
  }
  /* 胶囊 / 浮层初始化（脚本加载完就绑一次）。 */
  if (typeof initAcctPill === 'function') { initAcctPill(); }
  }

  /* ---------------- 本组来自原 L473-L479：切号软重启提示带过 reload（1 处）----------------
     进程没热切就绪时 switchAccount 把提示写进 sessionStorage 再 reload，这里读出来弹一次。 */
  try {
    var _acctDone = sessionStorage.getItem('wxbot.acct.switched');
    if (_acctDone) {
      sessionStorage.removeItem('wxbot.acct.switched');
      setTimeout(function () { toast(_acctDone, 'ok'); }, 700);
    }
  } catch (e) { /* 隐私模式：无所谓 */ }
}
