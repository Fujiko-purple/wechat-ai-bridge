/* ==========================================================================
   boot.js —— 启动：绑定/定时器/初始加载（原文件尾，必须最后加载）
   来源：原 admin/web/app.js 第 10808-10998 行（共 191 行），按原文件顺序原样切出。
   ⚠️ 唯一受控适配：资产版本自检由「读 script[src*=app.js]?v=」改为「首次 /api/asset_version 响应 = 基线」。
   加载顺序见 admin/web/index.html；经典 script（非 ES module / 无构建）。
   ⚠️ 文件头这条 'use strict' 是拆分为多文件后补的：原单文件的 directive 只作用于单个 script，
      拆开后每个文件各声明一次，才能保持与原来一致的严格模式（行为不变）。
   ========================================================================== */
'use strict';

/* ------------------------------------------------------------------ 启动 */

/* ------------------------------------------------------------------ 统一接线（2026-12-07）
   🔴 技术债 TD「154 处顶层立即执行语句散在 8 个文件」的落点：这里原来是 181 处散在各文件
      顶层的立即执行语句（仅 core/70-events.js 就 143 处）。病根不是代码多，而是
      **文件加载顺序即隐式依赖**：任何一处抛错，那个文件后面的绑定就静默不注册，
      页面表现为点了没反应却查不到报错来源。
   ⭐ 现在：每个文件只**声明** bindXxx()，由这里按 index.html 的 script 顺序统一调用，
      并且**每个调用独立 try/catch** —— 一处坏了只影响它自己，其余绑定照常生效，
      控制台还会明确指出是哪一组（以前是一整片静默）。
   ⚠️ 顺序 = index.html 的加载顺序，别按看着顺眼重排：某些组在绑定时会写初始值
      （例如把 #prKind 设成 reply），挪到别的组后面语义就变了。
   ⚠️ 每个 bindXxx() 都只该调**一次**（它们内部是 addEventListener / bindDelegated，
      重复调用会叠层：改名按钮点一下提交两次）。 */
function bootBind(label, fn) {
  if (typeof fn !== 'function') { console.error('启动绑定缺失：' + label + '（函数未定义，文件可能没加载）'); return; }
  try { fn(); } catch (e) { console.error('启动绑定失败：' + label, e); }
}
bootBind('core/20-api 确认框键盘', bindConfirmKeys);
bootBind('core/30-tab 左栏点击', bindNavClicks);
bootBind('core/40-modal Tab 陷阱', bindModalTabTrap);
bootBind('core/10-utils 秒表', startUptimeLoop);
bootBind('pages/20-kb 后退/前进', bindKbHistory);
bootBind('pages/22-members 成员页', bindMemberEvents);
bootBind('pages/25-messages 图片回退', bindMessagesEvents);
bootBind('pages/30-usage 图表浮层', bindUsageChart);
bootBind('pages/50-usage-detail 表情分块', bindUsageDetail);
bootBind('core/60-heartbeat 5 秒轮询', startStatusPoll);
/* core/70-events：按原文件顺序的 11 组 */
bootBind('70-events 首页', bindDashEvents);
bootBind('70-events 知识库', bindKbEvents);
bootBind('70-events 上下文列表', bindPromptsEvents);
bootBind('70-events 摘要卡', bindSummaryBgEvents);
bootBind('70-events 人设', bindPersonaEvents);
bootBind('70-events 杂项', bindMiscEvents);
bootBind('70-events 表情库', bindStickersEvents);
bootBind('70-events 表情弹窗', bindStickerModalEvents);
bootBind('70-events 模型设置', bindModelEvents);
bootBind('70-events 模型选择面板', bindAiPickerEvents);
bootBind('70-events 设置页', bindSettingsEvents);
bootBind('modals/10-context 上下文列表', initPromptsTab);
bootBind('pages/60-games 群内玩法', initGameTab);
bootBind('pages/70-accounts 账号', bindAccountEvents);
initTheme();   /* 主题先就位，再切 tab（避免切过去的瞬间才变色） */
initNavRail(); /* 左栏：量顶栏高度（给 sticky 用）+ 先画一次徽标（不用等第一轮轮询） */
initCmdk();    /* Ctrl+K 命令面板：热键 + 输入框 + 列表点击，**只绑这一次** */
initDashTab(); /* 首页的点击**只绑这一次**（事件委托）—— 首页每 5 秒重绘，绑卡片上会被换掉 */
initToTop();   /* A3：回顶部按钮（滚过一次滚轮才现身；只绑这一次） */
initStickHeads(); /* A1：四个长列表吸顶头（只在真的吸顶时上妆：极弱阴影 + 说明行收起） */
initLauncher();   /* 启动器：后端停止时的「启动机器人」遮罩 + 页头「重启后端」按钮（只绑这一次） */
switchTab(hashTab() || 'dash');
/* task-153：首屏的 #kb/<id> 深链也要认（刷新 / 直接粘贴 URL 都能落到那一条）。
   ⚠️ 必须在 switchTab 之后：它那句 location.hash = name 会把第二段写掉（同 #game/<子标签> 的坑，
      所以这里读的是 BOOT_HASH，不是此刻的 location.hash）。 */
var _bootKbId = kbIdFromHash(BOOT_HASH);
if (_bootKbId) { kbOpenDeep(_bootKbId); }

refreshStatus().catch(function () {});
loadGroups();
loadAccounts();   /* 多账号：页头切换器（GET /api/accounts 现算，不缓存）—— 与状态/群列表并行 */
setTimeout(function () {
  if (!S.groupsLoaded && !S.groupsFailed) {
    patchHtml($('#meta'), '<b class="u-warn">加载超时，点刷新重试</b>'
      + '<br>群列表还没回来（后端可能卡住了）')
;
  }
}, 8000);
window.addEventListener('hashchange', function () {      // 支持浏览器后退/前进
  /* task-153：hash 可能是两段（#kb/<id>）—— **先取第二段再切 tab**：
     switchTab 里那句 location.hash = name 会把第二段写掉（同 #game/<子标签> 的坑）。
     去重那道判断是防"自己写 hash 又触发一次"（同一次跳转别跑两遍流程）。 */
  var kbId = kbIdFromHash();
  var n = hashTab();
  if (n && n !== S.tab) switchTab(n);                     // n !== S.tab 防死循环
  if (kbId && S.tab === 'kb' && !(KB_DEEP.id === kbId && Date.now() - KB_DEEP.at < 2500)) {
    kbOpenDeep(kbId);
  }
});
beat();
setInterval(beat, 3000);                                     /* 心跳：3 秒 */
/* 表情张数：只给首页 ⑧ 档案那一行用，张数基本不变 -> **首屏拉一次**（延迟 1.5 秒，
   别跟首屏那几个请求抢）。失败就少一个数，不影响别的块。 */
setTimeout(function () { try { loadHomeStickers(); } catch (e) { /* 无所谓 */ } }, 1500);

/* 🔴 2026-10-04：前端改了但页面没重新加载 -> 用户看到的还是旧界面（今天为此来回三次）。
   之后每 60 秒、每次切回标签页都问一次服务端；版本变了就在右下角弹「有新版本 · 点这里刷新」，点一下重载。
   🔴 2026-10-19（前端拆成多文件后的适配，Lead 定）：不再从 <script src=...?v=> 上反查版本
   （拆分后没有单一 app.js，且启动器直出 index.html 时本来也没有 ?v=）——
   改成「第一次 /api/asset_version 成功响应里的 v 作为基线，之后每次轮询与基线比较」。 */
(function () {
  var baseV = '';                  /* 第一次成功拿到的版本号 = 基线；空 = 还没拿到 */
  function versionOf(j) {
    return (j && j.v) ? String(j.v) : '';
  }
  var bar = null;
  function show() {
    if (bar) { return; }
    bar = document.createElement('div');
    bar.id = 'verBar';
    /* 2026-12-06（审计 L17 / fix-css 报告）：原来写死 z-index:99999 + right/bottom:16px ——
       它压住右下角「回顶部」，还越过全屏阻断遮罩（bd-mask 1000 也拦不住 99999）。
       ⭐ 现在全走令牌：位置用 --float-*（与 toast / to-top / acct-notice 同一组锚点，
       底边再抬 48px 避开 toast），层级用 --z-toast（400）—— 通知级，但不越权盖全屏遮罩。 */
    bar.style.cssText = 'position:fixed;right:var(--float-right,20px);bottom:calc(var(--float-bottom,20px) + 96px);'
      + 'z-index:var(--z-toast,400);background:var(--btn-primary-bg,var(--brand));color:var(--on-brand,#fff);'
      + 'padding:8px 14px;border-radius:var(--r-md,8px);font-size:var(--fs-sm,13px);cursor:pointer;'
      + 'box-shadow:var(--shadow-md,0 4px 14px rgba(0,0,0,.3))';
    bar.textContent = '管理台有新版本 · 点这里刷新';
    bar.onclick = function () { location.reload(); };
    document.body.appendChild(bar);
  }
  function check() {
    /* 2026-12-06（审计 D-12）：裸 fetch 改走 api() —— 统一超时 + 统一错误语义。
       cache:'no-store' 保留（这一条就是来「绕过缓存」的）。 */
    api('/api/asset_version', { cache: 'no-store', timeout: 10000 })
      .then(function (j) {
        var v = versionOf(j);
        if (!v) { return; }
        if (!baseV) { baseV = v; return; }     /* 首次 = 基线，不提示 */
        if (v !== baseV) { show(); }
      })
      .catch(function () {});
  }
  setInterval(check, 60000);
  document.addEventListener('visibilitychange', function () {
    if (document.hidden) { return; }
    check();
    // 2026-10-18：浏览器后台会节流/挂起 EventSource → 回前台时日志可能停在旧位置。
    // 切回日志页/页面重新可见时主动重拉一次（loadLogs 里会重建 SSE 连接）。
    if (S.tab === 'logs') {
      try {
        if (S.logEs) { S.logEs.close(); S.logEs = null; }   // 强制重建，避免 CLOSED 死连接
        loadLogs();
      } catch (e) { /* 日志页没初始化也不影响状态检查 */ }
    }
  });
  setTimeout(check, 3000);
})();

/* 🔴 2026-10-05：用量明细 / 收录日志里那颗【上下文】按钮的点击处理。
   ⚠️ 用**捕获阶段**委托：这两种行本身也有点击（打开详情弹窗），捕获阶段先跑到，
      处理完 stopPropagation -> 不会顺带把详情弹窗也打开（两件事别打架）。 */
document.addEventListener('click', function (ev) {
  var t = ev.target;
  var b = (t && t.closest) ? t.closest('tr[data-ctx],[data-klctx]') : null;
  if (!b) { return; }
  ev.preventDefault();
  ev.stopPropagation();
  openRequestContext(b.getAttribute('data-ctx') || b.getAttribute('data-klctx'));
}, true);
/* 2026-12-06（审计 A18）：这一段「工具目录说明」（loadToolDesc / saveToolDesc / syncToolDesc
   + document 级 [data-td-*] 委托）已经**没有宿主元素**了 —— index.html 里 #toolDescBox、
   [data-td-save]、[data-td-reset]、#toolDescMeta 全部 grep 0 命中，谁也点不到，整段删掉。
   顺带说明：它里面的「恢复默认」是全站唯一一处**无二次确认**的破坏性写操作（直接 PUT 清空），
   留在这只会在将来被误接回界面。若以后要恢复这个功能，按 A18 的建议重写：
   confirmDialog(danger) + busy() + afterWrite()。后端 /api/tool_desc 契约不动。 */


/* 2026-10-06：人设页主从布局（参照群内玩法 ✓ 按实际情况裁剪）—— 左菜单选段 ✓ 右侧只显示选中的编辑器 ✓。
   所有旧 id（personaText/memCritText/toolDescBox/kbpSysText/tailText 与各按钮）原样保留 ✓ 后端契约零改动 ✓。 */
(function () {
  function showPcard(name) {
    /* 2026-12-06：右栏自己滚了 —— 换一段时要把滚动位置复位，
       否则从「工具规划」滚到底再点「记忆标准」，会落在新内容的中段。 */
    var _det = document.getElementById('personaDetail');
    if (_det) { _det.scrollTop = 0; }
    $$('#personaDetail [data-pcard]').forEach(function (b) { b.hidden = (b.getAttribute('data-pcard') !== name); });
    $$('#personaMenu .pm-item').forEach(function (m) { m.classList.toggle('is-on', m.getAttribute('data-pshow') === name); });
    /* 🔴 2026-12-05（阶段 7 人设）换卡时按需拉那一张（loaded 标记防重复）。 */
    if (typeof personaLoadCard === 'function') { personaLoadCard(name); }
  }
  document.addEventListener('click', function (ev) {
    var t = ev.target && ev.target.closest ? ev.target.closest('#personaMenu .pm-item') : null;
    if (t) { showPcard(t.getAttribute('data-pshow')); }
  });
  /* 切到人设页时：若没有任何可见段 -> 默认显示第一段（「它是谁」✓） */
  setInterval(function () {
    var page = document.getElementById('page-persona');
    if (!page || page.hidden) { return; }
    var any = $$('#personaDetail [data-pcard]').some(function (b) { return !b.hidden; });
    if (!any) {
      var first = document.querySelector('#personaMenu .pm-item');
      if (first) { showPcard(first.getAttribute('data-pshow')); }
    }
  }, 800);
})();
