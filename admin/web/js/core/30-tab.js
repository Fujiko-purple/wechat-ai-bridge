/* ==========================================================================
   core/30-tab.js —— 切 tab 缓存策略 + 长列表滚动还原 + 顶部 tab hash 路由 switchTab
   来源：原 admin/web/app.js 第 253-418 行（共 166 行），按原文件顺序原样切出，逻辑零改动。
   加载顺序见 admin/web/index.html；经典 script（非 ES module / 无构建）。
   ⚠️ 文件头这条 'use strict' 是拆分为多文件后补的：原单文件的 directive 只作用于单个 script，
      拆开后每个文件各声明一次，才能保持与原来一致的严格模式（行为不变）。
   ========================================================================== */
'use strict';


/* 切 tab 回顶（只在这里调用）。
   ⚠️ 渲染是异步的：点下去的一瞬间数据还没到、页面高度≈0，滚了也可能被后面的重排顶回去，
   所以**短时间内持续纠正**几次；一旦用户自己滚了/按了键就立刻停手（不跟用户抢滚动条）。
   ⚠️ 不碰"日志终端内部滚到底"和"点【只看这些失败调用】跳过去"这两处已有的滚动行为
   —— 那是元素**内部**的 scrollTop，跟 window 滚动互不影响。 */
var _scrollFixTimer = null;
/* 2026-12-05（返工·app-shell 改造）：滚动容器从 window 换成右区 <main>。
   外壳（html/body/.shell）现在锁死一屏高且 overflow:hidden —— 整个窗口永远不滚，
   滚的是右区自己。所以不能再写 window.scrollTo / window.scrollY（写了也无效）。
   统一走这三个函数拿容器；main 不在时退回 window（兼容老结构/单测）。 */
function scrollHost() {
  return document.querySelector('.shell > main') || document.scrollingElement || document.body;
}
function scrollHostY() {
  var h = scrollHost();
  return (h === document.scrollingElement || h === document.body)
    ? (window.scrollY || 0) : (h.scrollTop || 0);
}
function scrollHostTo(y) {
  var h = scrollHost();
  if (h === document.scrollingElement || h === document.body) { window.scrollTo(0, y); }
  else { h.scrollTop = y; }
}
function resetScrollOnTabSwitch() {
  stopRestoreScroll();          /* A2：和"还原到某个位置"是互斥的两件事，别互相拉扯 */
  if (_scrollFixTimer) { clearInterval(_scrollFixTimer); _scrollFixTimer = null; }
  scrollHostTo(0);

  var done = false;
  function stop() {
    done = true;
    if (_scrollFixTimer) { clearInterval(_scrollFixTimer); _scrollFixTimer = null; }
  }
  if (typeof window.requestAnimationFrame === 'function') {
    _scrollFixTimer = window.requestAnimationFrame(function () {
      _scrollFixTimer = null;
      if (!done && scrollHostY() > 2) { scrollHostTo(0); }
      done = true;
    });
  }
  ['wheel', 'touchmove', 'keydown'].forEach(function (ev) {
    window.addEventListener(ev, function once() {
      stop();
      window.removeEventListener(ev, once);
    }, { once: true, passive: true });
  });
}


var _restoreFixTimer = null;
function stopRestoreScroll() {
  if (_restoreFixTimer) { clearInterval(_restoreFixTimer); _restoreFixTimer = null; }
}
function restoreScrollTo(y) {
  /* 先掐掉"切 tab 回顶"那个纠正器：两个定时器同时写 scrollY = 谁后跑谁赢，画面会抖。 */
  if (_scrollFixTimer) { clearInterval(_scrollFixTimer); _scrollFixTimer = null; }
  stopRestoreScroll();
  var want = Math.max(0, Number(y) || 0);
  scrollHostTo(want);
  var tries = 0;
  _restoreFixTimer = setInterval(function () {
    tries += 1;
    if (Math.abs(scrollHostY() - want) > 2) { scrollHostTo(want); }
    if (tries >= 8) { stopRestoreScroll(); }        // ≈1.2 秒
  }, 150);
  ['wheel', 'touchmove', 'keydown', 'mousedown'].forEach(function (ev) {
    window.addEventListener(ev, function once() {
      stopRestoreScroll();
      window.removeEventListener(ev, once);
    }, { once: true, passive: true });
  });
}
/* 知识库二级页的导航状态（一级页滚到哪儿 / 二级页开着没有 / 压出来的那条历史条目还在不在正后方）。
   ⚠️ 这是**页面导航状态**，不是被显示的数据本身 —— DOM 仍然只是投影。
   🔴 KB_NAV.open 是「一级 / 二级」的**唯一**状态源：只有 kbSetView() 写它、也只有 kbSetView()
      写那两个 display（2026-10-03 修「切 tab 回来点返回分类没反应」—— 病根就是这里曾经有两个源）。 */
var KB_NAV = { open: false, pushed: false, listY: 0 };

/* 🔴 轮询分层（2026-10-02 首页改版，顾问点名的一条硬约束 —— 别把它改回"全都 5 秒"）：
     · POLL_STATUS_MS 5 秒：/api/status（后端有 5 秒缓存，状态条 + 今日带随它走）
     · POLL_FORGE_MS 15 秒：炼库心跳（loadForge 内部节流；知识库页也共用它）
     · POLL_HOME_MS 60 秒：首页其余数据源（今日用量 / 服务商 / 玩法 / 每群消息 / 知识增量），
       而且**只在首页可见时**才刷（见 setInterval 那段）—— 首页不许把请求数 ×6。 */
var POLL_STATUS_MS = 5000;
var POLL_FORGE_MS = 15000;
var POLL_HOME_MS = 60000;
var VIEW_TTL_MS = POLL_HOME_MS;      /* 切 tab 的缓存 TTL 与首页数据源同一个口径 */
var VIEW_AT = {};
function viewShouldLoad(key, force) {
  var now = Date.now();
  if (force) { VIEW_AT[key] = now; return true; }
  if (now - (VIEW_AT[key] || 0) < VIEW_TTL_MS) { return false; }
  VIEW_AT[key] = now;
  return true;
}
function viewMarkLoaded(key) { VIEW_AT[key] = Date.now(); }

/* ------------------------------------------------------------------ 顶部 tab（hash 路由：刷新/后退都停在当前页）
   ⚠️ hash 现在有两种写法：#<tab>，以及「群内玩法」页的 **#game/<子标签>**（2026-10-02 第八轮
      「只显示一张卡」——子标签的选择也带在 URL 上，见 gameSyncHash 那一段）。
      **第一段才是 tab 名**：不切开的话 #game/tarot 会被当成非法 hash，一刷新就掉回仪表盘。 */
var TABS = ['dash', 'kb', 'kblog', 'prompts', 'persona', 'members', 'messages', 'logs', 'usage', 'models', 'stickers', 'game', 'settings'];
/* 阶段 5（设计 §8.2）：13 个 tab 的公共 / 账号归属 —— 只此一份，左栏标题、页面标签、
   切号刷新都用它。账号区只有 persona / models / stickers（10 公共 + 3 账号 = 13）。 */
var TAB_SCOPE = {
  dash: 'public', logs: 'public', usage: 'public', kb: 'public', kblog: 'public',
  prompts: 'public', messages: 'public', members: 'public', game: 'public', settings: 'public',
  persona: 'account', models: 'account', stickers: 'account'
};
function tabInAccountZone(name) { return TAB_SCOPE[name] === 'account'; }
function hashTab() {
  var n = (location.hash || '').replace('#', '').split('/')[0];
  return TABS.indexOf(n) >= 0 ? n : '';
}
/* 首屏 URL 上的**完整** hash（含 #game/<子标签> 的第二段）。
   🔴 必须在 switchTab() 第一次执行**之前**抓下来：它里面那句 `location.hash = name` 只认 tab 名，
      会把第二段写掉 ——「刷新回来还在同一张卡」只能从这里拿（入口在 initGameTab 里）。 */
var BOOT_HASH = String(location.hash || '');
function switchTab(name) {
  var prevTab = S.tab;                       /* 先记旧 tab：下面 S.tab 一改就没了，离场清理要用它 */
  S.tab = name;
  // 写进 URL：F5 刷新、Ctrl+Shift+R、前进/后退都能回到当前 tab

  /* 🔴 写 hash = 压一条新历史条目：知识库那条「同 URL 的二级页条目」被甩到后面去了，
     back() 不再等于「回一级页」—— 那个标记必须先失效，否则返回按钮会把人送进**别的 tab**。
     ⚠️ 下面那句写 hash 的写法**一个字都不能动**（tests/test_webapp_integration.py 与
        tests/test_game_subtabs.py 都把它当契约钉着）—— 所以失效单独一行放在它前面。 */
  if (KB_NAV.pushed && location.hash !== '#' + name) { KB_NAV.pushed = false; }
  if (location.hash !== '#' + name) location.hash = name;
  $$('#mainNav .main-nav-btn').forEach(function (b) {
    b.classList.toggle('active', b.getAttribute('data-tab') === name);
  });
  $$('.page').forEach(function (p) { p.classList.toggle('active', p.id === 'page-' + name); });

  document.body.setAttribute('data-current-tab', name);
  // ⚠️ 切 tab 一定要**回到顶部**：否则浏览器会按"旧位置 + 新内容高度"映射，

  //    注意：只在**切 tab**时回顶；同一个 tab 内的筛选/翻页不动滚动位置。
  resetScrollOnTabSwitch();
  /* A1：换页之后吸顶头的自然位置全变了 -> 吸顶态重新判一次（rAF 节流，不碰没变的 DOM）。 */
  scheduleStickHeads();
  // ⚠️ 每个 tab 首次进入才请求；TTL 内切回来**直接用已渲染的 DOM**（零请求零重绘）。


  if (prevTab !== name && prevTab === 'logs' && typeof logsStreamStop === 'function') {
    try { logsStreamStop(); } catch (e) { console.error('关闭日志流失败：', e); }
  }
  if (name === 'dash') { if (viewShouldLoad('dash')) loadDash(); }
  else if (name === 'kb') {
    /* 🔴 审计 D-07：二级页（某个分类的作品表）开着的时候切走 >60 秒再回来，
       以前会被 loadKbBlocks() 踢回一级页（KB_NAV.open 是唯一状态源，却被缓存刷新重置）。
       ⭐ 现在按状态分流：开着就恢复到二级页，一级页只在真正「返回分类」时用。 */
    if (viewShouldLoad('kb')) {
      if (typeof kbIsDetailOpen === 'function' && kbIsDetailOpen()) { loadKbDetail(); }
      else { loadKbBlocks(); }
    }
    loadForge();
  }
  else if (name === 'persona') { if (viewShouldLoad('persona')) loadPersona(); }
  else if (name === 'members') { if (viewShouldLoad('members')) loadMembers(); }
  else if (name === 'messages') { if (viewShouldLoad('messages')) loadMessages(false); }
  else if (name === 'logs') {
    if (viewShouldLoad('logs')) { loadLogs(); }
    /* 🔴 2026-12-06：TTL 内切回日志页原来**什么都不做** —— 但离场时 logsStreamStop() 已经把 SSE
       关了，于是「切走再切回来」页面就定格在离开那一屏（要手点「刷新」才活）。
       这里只把长连接拉起来；历史不重拉（TTL 内用已渲染的 DOM，跟其他页一致）。 */
    else if (S.logLive && typeof startLogStream === 'function') { try { startLogStream(); } catch (e) { console.error('恢复日志流失败：', e); } }
  }
  else if (name === 'prompts') { if (viewShouldLoad('prompts')) loadPrompts(true); prEnsureSummary(); }
  else if (name === 'usage') {
    if (viewShouldLoad('usage')) { loadUsage(S.usageDays); loadUsageDetail(true); }
  }
  else if (name === 'models') {
    // ⚠️ 两块**各自兜住异常** —— 以前是一个块抛错，后面那个块就永远停在「加载中…」

    /* 2026-12-06（审计 D-25）：原来 loadFailover() 无条件调，绕过 viewShouldLoad ——
       每点一次「模型服务」就白打一次 /api/ai/failover。两块都进 TTL 判断。 */
    if (viewShouldLoad('models')) {
      try { loadFailover(); } catch (e) { console.error('loadFailover 抛错：', e); }
      try { loadModels(); } catch (e) { console.error('loadModels 抛错：', e); }
    }
  }
  else if (name === 'stickers') { if (viewShouldLoad('stickers')) loadStickers(true); }
  else if (name === 'game') { if (viewShouldLoad('game')) loadGame(); }
  else if (name === 'kblog') { if (viewShouldLoad('kblog')) loadKbLog(true); }
  else if (name === 'settings') {
    if (viewShouldLoad('settings')) { renderSettings(); }
    /* 阶段 6：公共工具注册表（自己带 loaded 缓存；切号回到公共 tab 也不会重复请求）。 */
    loadToolRegistry();
  }
  /* A2：「回二级页时停在原来那一屏」现在只有 kbLeaveDetail() 一个出口负责（切 tab 不再偷偷
     关二级页 —— 缓存 DOM 原样保留，回来接着点「← 返回分类」就还是好使的），所以这里没有第二份
     "该不该还原"的状态。⚠️ restoreScrollTo 必须留在 resetScrollOnTabSwitch() **之后**才好使。 */
  if (S.status) renderBanner((S.status || {}).watchdog || {});
}
/* 2026-12-07（技术债 TD）：左栏 13 个按钮的点击从加载时搬到 boot.js 的 bindNavClicks()。
   ⚠️ 只绑这一次：switchTab 里只 toggle class，**不重绘 #mainNav**，所以不会叠层。 */
function bindNavClicks() {
  $$('#mainNav .main-nav-btn').forEach(function (b) {
    b.addEventListener('click', function () { switchTab(b.getAttribute('data-tab')); });
  });
}
