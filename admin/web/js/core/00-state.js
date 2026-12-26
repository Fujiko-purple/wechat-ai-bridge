/* 微信群 AI 机器人 · 管理台 前端（原生 JS，零构建、无 CDN）
   13 个 tab（阶段 5：左栏分公共 / 账号两区，见 index.html 的 data-tab 与 TAB_SCOPE）*/
'use strict';

var $ = function (sel) { return document.querySelector(sel); };

function $$(sel) { return Array.prototype.slice.call(document.querySelectorAll(sel)); }

var S = {
  tab: 'dash',
  status: null,
  botName: '机器人',
  nameAliases: [],
  triggerName: '机器人',   /* @ 触发名（config.bot.name；示例文案用，不跟显示名变） */
  groups: [],
  gnVer: null,          /* 群名版本（任务 C）：/api/status.group_names_version 变了就重拉群列表 */
  gnBusy: false,        /* 重拉防重入（loadGroups 里会 afterWrite，别叠成请求风暴） */
  categories: [],
  kb: [],
  kbSel: {},          // 二级视图里勾了哪些条目（批量操作用）
  kbBulkNotes: {},    // 批量文案由后端给（单一来源，别前端自己编）
  members: [],
  kbCat: '',
  kbTag: '',
  kbQuery: '',
  /* B（2026-10-03）知识库二级页的"子类卡片"：plan/prefix 由每次 loadKbDetail 现算，
     val/flat 是用户的当前选择（val = 只看某一部作品；flat = 明确要"看全部"）。 */
  kbGroupPlan: null,
  kbGroupPrefix: '',
  kbGroupVal: '',
  kbGroupFlat: false,
  editing: null,
  msgGroup: '',
  msgOffset: 0,
  msgItems: [],
  /* 2026-12-07（技术债 TD「顶层立即执行」）：默认值原来以 `if (S.msgHasMore === undefined)`
     的形式住在 pages/25-messages.js 的顶层 —— 一次性初始化搬回状态字面量。
     ⚠️ 它是「还有没有更早」的唯一状态源，按钮 disabled 由它统一写。 */
  msgHasMore: true,
  logs: [],
  logLevel: '',
  logQuery: '',
  logLive: true,
  logFollow: true,          // 2026-10-18：默认自动滚屏（原来 undefined=falsy → 页面停在顶部看不到最新日志）
  /* 🔴 2026-12-05（阶段 1.4）：logScroll 删掉 —— 它是「自动滚屏」按钮写的那个字段，
     而渲染读的是 logFollow，两个源导致按钮点了没反应。现在只留 logFollow。 */
  logEs: null,
  /* 2026-12-06（运行日志结构化重做）：新增两个状态源 ——
     logLogger  = 顶部「来源」下拉选中的 logger 名（空 = 全部）；
     logCapacity = 服务端环形缓冲上限（/api/logs 回一次就记住，只用于统计文案）；
     _logCursor = 增量追加时「当前打开的组 / 最后一行」的 DOM 指针（见 27-logs.js::appendLogs）。 */
  logLogger: '',
  logCapacity: 2000,
  _logCursor: null,
  usageDays: 14,
  usage: null,
  ai: null,
  aiEffort: '',
  aiDirty: false,
  aiEdit: '',         // 正在编辑/查看哪家服务商
  aiCatalog: [],      // 服务商拉回来的完整清单（只预览，勾选后才进表格）
  aiPicked: {},       // 弹窗里勾了哪些
  aiPickQuery: '',
  aiSelected: {},     // 表格里勾了哪些行（批量操作）

  loaded: {},

};
