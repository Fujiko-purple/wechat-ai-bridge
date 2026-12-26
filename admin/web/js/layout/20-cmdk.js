/* ==========================================================================
   layout/20-cmdk.js —— Ctrl+K 命令面板
   来源：原 admin/web/app.js 第 673-787 行（共 115 行），按原文件顺序原样切出，逻辑零改动。
   加载顺序见 admin/web/index.html；经典 script（非 ES module / 无构建）。
   ⚠️ 文件头这条 'use strict' 是拆分为多文件后补的：原单文件的 directive 只作用于单个 script，
      拆开后每个文件各声明一次，才能保持与原来一致的严格模式（行为不变）。
   ========================================================================== */
'use strict';

/* ==================================================================== Ctrl+K 命令面板
   原生 JS（不引库、**不用 role=tab 语义** —— 这是命令面板，不是页签）：
   输入即筛，↑↓ 选、回车执行、Esc 关闭。
   · 13 个页面**从 #mainNav 现读**（标签只有一个来源：左栏；以后加页面这里自动跟上）；
   · 关键词表钉在下面（页面名 + 拼音首字母 + 英文别名，打一半就中）。 */
var CMDK = { open: false, sel: 0, items: [] };
var CMDK_KW = {
  dash: '仪表盘 首页 总览 dash home 状态',
  logs: '运行日志 日志 logs log 终端',
  usage: '用量统计 用量 花费 token usage cost',
  kb: '知识库 条目 知识 kb knowledge',
  kblog: '收录日志 新增 学习 kblog changelog',
  prompts: '上下文 提示词 调用 prompts context',
  persona: '人设 性格 persona 角色',
  messages: '最近消息 聊天 群聊 messages chat',
  members: '群成员 成员 画像 members',
  game: '群内玩法 21点 塔罗 运势 签到 骰子 game play',
  models: '模型 服务商 故障转移 models provider',
  stickers: '表情 表情包 stickers emoji',
  settings: '设置 主题 停机 settings theme config'
};
var CMDK_ACTIONS = [
  { name: '刷新状态与群列表', kind: '动作', kw: '刷新 状态 refresh shuaxin status',
    run: function () { refreshStatus(true).then(function () { toast('状态已刷新', 'ok'); }, function () {}); } },
  { name: '切换夜间 / 日间主题', kind: '动作', kw: '主题 夜间 深色 日间 theme dark light',
    run: function () { toggleTheme(); } },
  { name: '去知识库并定位到搜索框', kind: '动作', kw: '搜索 知识库 search kb so',
    run: function () { switchTab('kb'); var el = $('#kbSearch'); if (el) { el.focus(); } } }
];
function cmdkPages() {
  return $$('#mainNav .main-nav-btn').map(function (b) {
    var tab = b.getAttribute('data-tab');
    var lb = b.querySelector('.nav-label');
    return { name: lb ? String(lb.textContent).trim() : tab, kind: '页面', tab: tab,
             kw: (CMDK_KW[tab] || '') + ' ' + tab,
             run: function () { switchTab(tab); } };
  });
}
function cmdkAll() { return cmdkPages().concat(CMDK_ACTIONS); }
function cmdkMatch(q) {
  var all = cmdkAll();
  q = String(q || '').trim().toLowerCase();
  if (!q) { return all; }
  var toks = q.split(/\s+/);
  return all.filter(function (it) {
    var hay = (it.name + ' ' + it.kw).toLowerCase();
    return toks.every(function (t) { return hay.indexOf(t) >= 0; });
  });
}
function cmdkRender() {
  var list = $('#cmdkList');
  if (!list) { return; }
  CMDK.items = cmdkMatch($('#cmdkInput') ? $('#cmdkInput').value : '');
  if (CMDK.sel >= CMDK.items.length) { CMDK.sel = 0; }
  if (!CMDK.items.length) { patchHtml(list, '<div class="cmdk-empty">没找到 —— 试试「知识库」「主题」「刷新」</div>'); return; }
  patchHtml(list, (CMDK.items.map(function (it, i) {
    return '<button class="cmdk-item' + (i === CMDK.sel ? ' on' : '') + '" type="button" data-cmdk-i="' + i + '">'
      + '<span>' + esc(it.name) + '</span><span class="cmdk-kind">' + esc(it.kind) + '</span></button>';
  }).join('')))


;
  var on = list.querySelector('.cmdk-item.on');
  if (on && on.scrollIntoView) { on.scrollIntoView({ block: 'nearest' }); }
}
function cmdkOpen() {
  CMDK.open = true; CMDK.sel = 0;
  var inp = $('#cmdkInput');
  if (inp) { inp.value = ''; }
  cmdkRender();
  openModal('cmdkMask');
  if (inp) { try { inp.focus(); } catch (e) { /* 焦点拿不到也照样能用鼠标点 */ } }
}
function cmdkClose() { CMDK.open = false; closeModal('cmdkMask'); }
function cmdkMove(d) {
  if (!CMDK.items.length) { return; }
  CMDK.sel = (CMDK.sel + d + CMDK.items.length) % CMDK.items.length;
  cmdkRender();
}
function cmdkRun(i) {
  var it = CMDK.items[i];
  if (!it) { return; }
  cmdkClose();
  try { it.run(); } catch (e) { console.error('命令面板执行失败：', e); }
}
function initCmdk() {
  if ($('#cmdkBtn')) { $('#cmdkBtn').addEventListener('click', cmdkOpen); }
  if ($('#cmdkInput')) {
    $('#cmdkInput').addEventListener('input', function () { CMDK.sel = 0; cmdkRender(); });
    $('#cmdkInput').addEventListener('keydown', function (e) {
      if (e.key === 'ArrowDown') { e.preventDefault(); cmdkMove(1); }
      else if (e.key === 'ArrowUp') { e.preventDefault(); cmdkMove(-1); }
      else if (e.key === 'Enter') { e.preventDefault(); cmdkRun(CMDK.sel); }
      else if (e.key === 'Escape') { e.preventDefault(); cmdkClose(); }
    });
  }
  /* 列表每次重绘 -> 点击走**事件委托**（绑在卡片上会被下一次重绘吞掉）。 */
  if ($('#cmdkList')) {
    $('#cmdkList').addEventListener('click', function (e) {
      var it = e.target && e.target.closest ? e.target.closest('[data-cmdk-i]') : null;
      if (it) { cmdkRun(Number(it.getAttribute('data-cmdk-i'))); }
    });
  }
  if ($('#cmdkMask')) {
    $('#cmdkMask').addEventListener('click', function (e) { if (e.target === $('#cmdkMask')) { cmdkClose(); } });
  }
  /* Ctrl+K（Mac 上 Cmd+K）：捕获阶段先于别处；preventDefault 是因为按规矩 Ctrl+K 会被浏览器抢去地址栏。 */
  document.addEventListener('keydown', function (e) {
    if ((e.ctrlKey || e.metaKey) && !e.shiftKey && !e.altKey
        && (e.key === 'k' || e.key === 'K')) {
      e.preventDefault();
      if (CMDK.open) { cmdkClose(); } else { cmdkOpen(); }
      return;
    }
    if (CMDK.open && e.key === 'Escape') { e.preventDefault(); cmdkClose(); }
  }, true);
}
