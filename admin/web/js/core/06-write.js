/* ==========================================================================
   core/06-write.js —— 写操作统一收口（DATA_SOURCES / activeDataSources / afterWrite）
   来源：admin/web/js/pages/20-kb.js 第 637-734 行（2026-12-07 技术债 TD「事实上的 core
   藏在页面文件里」）：这 40+ 个写操作共用的收口逻辑原先物理上住在「知识库页」里，
   知识库页一坏，全站「保存后不刷新」；分工也与 docs/工程结构.md 不符。
   ⚠️ 函数名、语义、调用点**一个都没动**（全站 40+ 处 afterWrite(msg) 照旧）。
   ⚠️ 加载顺序：本文件在 core/10-utils.js 之前（见 index.html），但它只在**运行时**被调用，
      引用到的 toast/get/S/DATA_SOURCES 目标函数那时都已就绪。
   ========================================================================== */
'use strict';


var DATA_SOURCES = {
  status: function () { return refreshStatus(true); },     // 刚写完数据 -> 绕过缓存拿新数字
  settings: function () { return renderSettings(); },
  dash: function () { return loadDash(); },
  // 首页那几份 60 秒节流的数据（用量 / 服务商 / 玩法 / 每群消息 / 知识增量）：
  // 写操作之后要**立刻**看到新数字，所以 force=true 绕过节流。
  home: function () { return loadHomeAux(true); },

  featViews: function () {
    var a = loadHomeFeatures(true);
    var b = loadHomeFeaturesPer(true);
    return (a && a.then) ? a.then(function () { return b; }) : b;
  },
  kbBlocks: function () { return loadKbBlocks(); },
  kbDetail: function () { return loadKbDetail(); },
  members: function () { return loadMembers(); },
  messages: function () { return loadMessages(false); },
  persona: function () { return loadPersona(); },
  usage: function () { loadUsageDetail(true); return loadUsage(S.usageDays); },
  // ⚠️ 模型 tab 有两个块（服务商 / 故障转移），它们显示的是**同一个状态**（谁是 active）。
  //    任何一边改了 active，两边都得重新拉 —— 以前只刷前者，故障转移块的「主家」就一直是旧的。
  // 模型 tab 有**三块显示同一个 active 状态**：服务商卡片（当前标记）/ 模型表 / 故障转移块（主家）。
  // 所有改 active 的入口（设为当前 / 设为主家 / 编辑服务商 / 上移）都经 afterWrite 到这里，
  // 所以三块必须一起重渲染 —— 以前只刷了模型表和故障转移块，
  // 导致【设为主家】后服务商卡片的「当前」标记还是旧的。
  models: function () {
    var p = loadModels();
    if (p && p.then) {
      p = p.then(function () {
        try { renderAiProviders(); } catch (e) { console.error('renderAiProviders 抛错：', e); }
      });
    } else {
      try { renderAiProviders(); } catch (e) { console.error(e); }
    }
    try { loadFailover(); } catch (e) { console.error(e); }
    return p;
  },
  stickers: function () { return loadStickers(false); },
  game: function () { return loadGame(); },
  kblog: function () { return loadKbLog(true); },
  logs: function () { return loadLogs(); }
};
function activeDataSources() {
  var out = ['status'];                       // 计数器永远要新（顺序：先 status，renderSettings 依赖它）
  if (S.tab === 'dash') out.push('dash', 'home');
  /* 读**唯一状态源** KB_NAV.open，不去问 DOM 的 display —— 两个东西都是 kbSetView() 写的，
     这里再问一次 DOM 就等于又养一个源（正是本 bug 那类分歧的老家）。 */
  else if (S.tab === 'kb') out.push(KB_NAV.open ? 'kbDetail' : 'kbBlocks');
  else if (S.tab === 'members') out.push('members');
  else if (S.tab === 'messages') out.push('messages');
  else if (S.tab === 'persona') out.push('persona');
  else if (S.tab === 'usage') out.push('usage');
  else if (S.tab === 'models') out.push('models');
  else if (S.tab === 'stickers') out.push('stickers');
  else if (S.tab === 'game') out.push('game', 'featViews');   /* 开关改了 -> 首页/徽标那份也要立刻跟上 */
  else if (S.tab === 'kblog') out.push('kblog');
  else if (S.tab === 'settings') out.push('settings');
  else if (S.tab === 'logs') out.push('logs');
  return out;
}
function afterWrite(msg) {
  // 🔴 写操作之后**必须让所有缓存作废**，否则数据源会拿旧数据重渲染：
  //    用户点表情停用开关 -> PUT 成功 -> 这里刷新 -> loadStickers 命中缓存 ->

  //    这是一类问题（写后读缓存），所以机制上统一清，而不是逐个 loadXXX 去修。
  ST_CACHE = {};                                  // 表情（块级缓存）
  UD.all = [];                                    // 用量明细（500 条窗口）
  for (var _k in VIEW_AT) { delete VIEW_AT[_k]; } // 切 tab 的 TTL（下次进 tab 会重拉）
  if (typeof CF !== 'undefined') { /* 确认框状态与缓存无关，保留 */ }
  /* 🔴 2026-12-06：单个源失败**不再静默**吞掉。
     上一版这里是 p.catch(function(){})，失败后什么都没发生 -> 用户看到「已保存」但页面数字没变，
     以为没保存上，于是重复保存（audit-interactions P0-3）。现在收集失败并在最后提示。 */
  var _fails = [];
  activeDataSources().forEach(function (name) {
    var fn = DATA_SOURCES[name];
    if (!fn) return;
    try {
      var p = fn();
      if (p && p.catch) p.catch(function (e) { _fails.push(((e && e.message) || String(e || '')).slice(0, 120)); });
    } catch (e) { _fails.push(((e && e.message) || String(e || '')).slice(0, 120)); }
  });
  if (msg) toast(msg, 'ok');
  if (_fails.length) {
    setTimeout(function () {
      toast('已保存，但列表刷新失败：' + (_fails[0] || '未知错误') + '　（再点刷新即可）', 'bad');
    }, 0);
  }
}
