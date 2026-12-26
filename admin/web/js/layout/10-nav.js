/* ==========================================================================
   layout/10-nav.js —— 左栏导航徽标 + 左栏分组折叠 + 左栏尺寸（initNavRail/syncHeaderHeight）
   来源：原 admin/web/app.js 第 419-672 行（共 254 行），按原文件顺序原样切出，逻辑零改动。
   加载顺序见 admin/web/index.html；经典 script（非 ES module / 无构建）。
   ⚠️ 文件头这条 'use strict' 是拆分为多文件后补的：原单文件的 directive 只作用于单个 script，
      拆开后每个文件各声明一次，才能保持与原来一致的严格模式（行为不变）。
   ========================================================================== */
'use strict';

/* ==================================================================== 左栏导航徽标（2026-10-02 第十轮）
   13 个 tab 分 2 区写在 index.html 里（公共 10 / 账号 3），这里不改结构：
   13 个按钮的 id / class / data-tab 与改组前完全一致（hash 深链、懒加载、TTL、回归全认它们，
   switchTab() 一个字都没改）。

   "不用点开就知道"：每项右侧挂一个活徽标，数据全部来自**本来就在转的那几路**。

   🔴 四条纪律（打折扣就踩回本项目的高频 bug）：
     1. **不存第二份状态**：渲染只读 S.status（5 秒轮询）/ DASH.kbAdd / DASH.msgs /
        GAME.featGlobal —— 这四个本来就是首页在用的源，这里一个字都不另存。
     2. **不新开定时器**：刷新挂在 refreshStatus() 的成功分支里（它本来每 5 秒跑一次），
        另加一个 resize 监听（只量顶栏高度，不是轮询）。
     3. **不放大轮询**：需要额外接口的两项（收录日志新增数 / 群内玩法局数）复用
        loadHomeFeatures()/loadHomeKbLog()/loadHomeMsgs()，它们自带 POLL_HOME_MS(60 秒)
        节流，首页和左栏**共用同一次请求** —— 绝不塞进 5 秒轮询。
     4. **绝不重绘 #mainNav**：只改单个 .nav-badge 节点的 textContent / class，
        而且值没变就不碰 DOM（不闪、不吞点击 —— 本项目踩过）。
   三态口径（和首页同一套）：'' 中性灰 / is-warn 橙（健康不足·待办）/ is-bad 红（出错）/
        is-muted 灰（"静了"，不是故障）。**只有异常才上色**。
   优先级：错误 > 待办 > 数量（一级项只显示**一个**值）。 */
var NAV_SEEN = {};          /* key -> 上一次写进 DOM 的 "文本|三态"，一模一样就不碰 DOM */
function navNum(n) { return Number(n) >= 10000 ? fmtShort(n) : fmt(n); }

/* 最新一条群消息的时间（秒）：读 DASH.msgs（唯一来源），读不到 = 0。 */
function navLatestMsgTs() {
  var best = 0;
  Object.keys(DASH.msgs || {}).forEach(function (gid) {
    var rows = DASH.msgs[gid];
    if (!Array.isArray(rows) || !rows.length) { return; }
    var ts = Number(rows[0].ts || 0) || 0;
    if (ts > best) { best = ts; }
  });
  return best;
}
/* 有没有哪个群的最近消息是"读不到"（loadHomeMsgs 里失败会存 {error}）。 */
function navMsgsUnreadable() {
  return Object.keys(DASH.msgs || {}).some(function (gid) {
    var v = DASH.msgs[gid];
    return !!v && !Array.isArray(v);
  });
}
/* 徽标文案：只剩「把 ts 换成秒」这一件事 —— 分档逻辑在 core/10-utils.js::fmtAgo()
   （weeks:false = 徽标那格窄，只用「天」，不进位到「周」）。 */
function navAgoText(ts) {
  var sec = Math.max(0, Math.floor(Date.now() / 1000) - Number(ts || 0));
  return fmtAgo(sec, { weeks: false });
}
/* 徽标状态机：**纯函数**，只读现有状态对象、不碰 DOM —— 浏览器里可以直接喂假数据验
   "只在异常时上色"这条规则，不用等真的出故障（回归就是这么验的）。 */
function navBadgeState() {
  var s = S.status || {};
  var out = {};
  /* 仪表盘 = 服务 n/m：有连不上的 -> 红；只是探测不到 -> 橙；全好 -> 灰。 */
  var tot = Number(s.health_total || 0), ok = Number(s.health_ok || 0);
  var hbad = (s.health || []).some(function (h) { return h && h.ok === false; });
  out.dash = { text: tot ? (ok + '/' + tot) : '', cls: hbad ? 'is-bad' : (tot > ok ? 'is-warn' : ''),
               title: tot ? ('服务健康：' + ok + '/' + tot + ' 连得上'
                             + (hbad ? '（有服务连不上）' : (tot > ok ? '（有服务探测不到）' : '')))
                          : '服务健康还没读到' };
  /* 知识库 = 条数（status 现成的，不额外请求）。0 条 = 待办（还没收录东西）-> 橙。 */
  var kb = (s.kb_total == null) ? null : Number(s.kb_total);
  out.kb = { text: kb == null ? '' : navNum(kb), cls: (kb === 0) ? 'is-warn' : '',
             title: kb == null ? '知识库条数还没读到'
                               : ('知识库 ' + fmt(kb) + ' 条 · 启用 ' + fmt(s.kb_enabled)) };
  /* 收录日志 = 近 24 小时新增（DASH.kbAdd；来源是 60 秒那条独立请求）。 */
  var add = (DASH.kbAdd == null) ? null : Number(DASH.kbAdd);
  out.kblog = { text: add == null ? '' : ('+' + navNum(add)), cls: '',
                title: add == null ? '收录日志还在拉' : ('近 24 小时新增 ' + fmt(add) + ' 条') };
  /* 最近消息 = 最新一条群消息多久以前；超过 6 小时 = "静了"（灰，**不是故障**）；读不到 = 红。 */
  var ts = navLatestMsgTs();
  if (navMsgsUnreadable()) {
    out.messages = { text: '读不到', cls: 'is-bad', title: '最近消息读不到（接口报错）' };
  } else if (!ts) {
    out.messages = { text: '', cls: '', title: '' };
  } else {
    var age = Math.max(0, Math.floor(Date.now() / 1000) - ts);
    out.messages = { text: navAgoText(ts), cls: age > DASH_SILENT_SEC ? 'is-muted' : '',
                     title: '最近一条群消息：' + fmtTime(ts) + '（' + navAgoText(ts) + '）' };
  }
  /* 用量统计 = 今日 token；**今天有失败就改成显示失败**（优先级：错误 > 数量）。 */
  var u = s.usage_today || {};
  var tok = (u.total_tokens != null) ? Number(u.total_tokens) : null;
  var fail = dashFailToday();
  var frate = fail ? dashFailRate(fail) : 0;
  if (fail && Number(fail.requests || 0) > 0) {
    out.usage = { text: '失败 ' + navNum(fail.requests), cls: frate > 0.1 ? 'is-bad' : 'is-warn',
                  title: '今天有 ' + fmt(fail.requests) + ' 次调用没拿到回复（失败率 '
                         + (frate * 100).toFixed(1) + '%）　点开看「用量统计」' };
  } else {
    out.usage = { text: tok == null ? '' : fmtShort(tok), cls: '',
                  title: tok == null ? '今天还没有调用记录' : ('今日 ' + fmt(tok) + ' tokens') };
  }
  /* 群内玩法 = 今天玩了几局（GAME.featGlobal，**和玩法页是同一份**）；
     "开关关着、今天却用过" = 自相矛盾 -> 红（和首页异常条同一条规矩）。 */
  /* ⚠️ GAME 是文件**后面**才赋值的（var 提升但此刻还是 undefined）——启动那一次
     renderNavBadges() 跑在它前面。用 typeof 兜住，别让徽标把首屏搞出红字。 */
  var fg = (typeof GAME === 'undefined') ? null : (GAME.featGlobal || null);
  var g = fg ? dashGameToday() : { total: 0, byKey: {} };

  var contra = gameGroupAlerts(((S.status || {}).groups || []), gameFeatPer())
    .some(function (a) { return a.sev === 'bad'; });
  out.game = { text: fg ? (g.total + ' 局') : '', cls: contra ? 'is-bad' : '',
               title: fg ? ('今天全群合计 ' + fmt(g.total) + ' 局'
                            + (contra ? '（有群把功能关着却用过）' : '')) : '玩法数据还没拉到' };
  return out;
}
/* 组头汇总（一级项只显示一个值，优先级 错误 > 待办 > 数量）：
   有红 -> 红计数；只有橙 -> 橙计数；都正常 -> **不显示**（不占位、不制造噪音 ——
   和首页异常条"没有异常整块不渲染"同一个口径；组里几项本来就是固定的 3/4/3/3，不是信息）。 */
function navGroupBadges(state) {
  var out = {};
  $$('#mainNav .nav-group').forEach(function (box) {
    var bad = 0, warn = 0;
    Array.prototype.slice.call(box.querySelectorAll('.main-nav-btn')).forEach(function (b) {
      var st = state[b.getAttribute('data-tab')] || {};
      if (st.cls === 'is-bad') { bad += 1; } else if (st.cls === 'is-warn') { warn += 1; }
    });
    out[box.getAttribute('data-navgroup')] =
      bad ? { text: String(bad), cls: 'is-bad', title: bad + ' 项出错（点开那一组看看）' }
          : (warn ? { text: String(warn), cls: 'is-warn', title: warn + ' 项待办（点开那一组看看）' }
                  : { text: '', cls: '', title: '' });
  });
  return out;
}
function navPaint(el, st, key, base) {
  var sig = st.text + '|' + st.cls;
  if (NAV_SEEN[key] === sig) { return; }          /* 没变就不碰 DOM */
  NAV_SEEN[key] = sig;
  el.textContent = st.text;
  el.className = base + (st.cls ? ' ' + st.cls : '');
  el.hidden = !st.text;
  el.title = st.title || '';
}
/* 把状态机画到 DOM 上：整块只做"逐节点改文字/class"，**绝不重绘 #mainNav**。 */
function renderNavBadges() {
  try {
    var st = navBadgeState(), gs = navGroupBadges(st);
    $$('#mainNav [data-badge]').forEach(function (el) {
      var k = el.getAttribute('data-badge');
      navPaint(el, st[k] || { text: '', cls: '', title: '' }, 'b:' + k, 'nav-badge');
    });
    $$('#mainNav [data-gbadge]').forEach(function (el) {
      var k = el.getAttribute('data-gbadge');
      navPaint(el, gs[k] || { text: '', cls: '', title: '' }, 'g:' + k, 'nav-gbadge');
    });
  } catch (e) { console.error('左栏徽标渲染失败：', e); }   /* 徽标坏了不许拖垮状态轮询 */
}
/* 左栏要的那两项"额外接口"：复用首页的 60 秒节流加载器（**同一次请求、同一份状态**）。
   在 5 秒的状态轮询里驱动，节流由加载器内部把关 -> 请求数不会被放大。 */
var NAV_AUX_MS = 300000;                 /* 左栏徽标：最多 5 分钟一次（原来每 5 秒一拍就要跑一趟，再改成 2 分钟） */
var NAV_AUX_AT = 0;
function navAuxLoad(force) {
  /* 🔴 2026-12-07（技术债 TD「徽标计数应并进 /api/status」的**降级落地**）：
     这三个加载器服务的是"最近消息 N 分钟前 / 知识增量 +N / 玩法 N 局"三个徽标，
     而它们同时是首页的数据源。真正根治要后端为每群算 last_ts —— 但消息读取有
     「公共池优先 / 旧库回退」两条路径（routers/messages.py:36-63），为一个徽标复制一遍
     不值得。所以这里做三件**零后端风险**的事：
       ① 间隔 2 分钟 -> 5 分钟（徽标本来只显示「N 分钟前」这种粗粒度，5 分钟够用）；
       ② 后台标签页一拍都不打（document.hidden）；
       ③ 真机上三个群也就 5 个请求 / 5 分钟 ≈ 1 个 / 分钟，和 5 秒一次的状态轮询（12/分钟）相比可忽略。
     ⚠️ 别把它改回"每拍都跑"：那正是当初 2 群 4 请求/分钟的病根。 */
  if (document.hidden) { return; }
  /* 🔴 审计 D-10：这三个加载器会在**任何 tab** 上周期性地打首页数据源，
     其中 loadHomeMsgs 是「每群一条 /api/messages?limit=2」，只为左栏一个徽标 ——
     2 个群就是 4 个请求/分钟，全站在替徽标打工。
     ⭐ 现在：门户自己再套一层 2 分钟节流（加载器内部那层 60 秒节流照旧），
        并且徽标只在「本来就要刷首页」的那几拍才更新。真要更彻底得让 /api/status 直接带出
        这两个计数（后端改动，已记入 docs/技术债）。 */
  var now = Date.now();
  if (!force && now - NAV_AUX_AT < NAV_AUX_MS) { return; }
  NAV_AUX_AT = now;
  try {
    loadHomeFeatures(force);
    loadHomeKbLog(force);
    loadHomeMsgs(force);
  } catch (e) { /* 拉不到就少一个数，绝不影响主流程 */ }
}
/* ------------------------------------------------------------------ 左栏分组：**不可折叠**（2026-12-06）
   用户：「侧边栏有个点击收缩某些内容的功能 我觉得没有必要 可以去掉」。
   这里原来有一整套「点组头折叠」的实现（五个 navFold× 函数 + localStorage 记偏好 +
   组头的 click / keydown 委托），外加 CSS 的 .is-collapsed 与箭头旋转 —— 全部删掉。
   组头现在只是标题，点了什么都不该发生。别再以任何形式加回来（测试钉着「点不动」）。 */


function syncHeaderHeight() {
  var hd = document.querySelector('header');
  if (hd) { document.documentElement.style.setProperty('--hdr-h', Math.round(hd.offsetHeight) + 'px'); }
}


var NAV_RAIL_KEY = 'wxbot.navRail';
function navRailApply(compact, persist) {
  var root = document.documentElement;
  if (compact) { root.classList.add('nav-compact'); }
  else { root.classList.remove('nav-compact'); }
  if (persist) {
    try { localStorage.setItem(NAV_RAIL_KEY, compact ? '1' : '0'); } catch (e) { /* 无痕模式：记不住就记不住 */ }
  }
  var b = $('#navRailToggle');
  if (b) {
    var t = compact ? '展开侧边栏（显示文字）' : '收起侧边栏（只留图标）';
    b.title = t;
    b.setAttribute('aria-label', t);
    b.setAttribute('aria-pressed', compact ? 'true' : 'false');
    b.textContent = compact ? '»' : '«';
  }
  syncHeaderHeight();          /* 宽度变了，顶栏可能重排版 -> 重量一次给吸顶头用 */
}
/* 收起/展开的**过程**（2026-12-07 用户：「还是和原来一样很僵硬 / 还会跳一下」）：
   不用「淡出 -> 翻转 -> 淡回」那套（中途会露出半截文字，反而更乱）；
   改成**纯 CSS 连续形变**：宽度 / 内边距 / 标签宽度 / 分组标题高度 / 徽标 / 账号胶囊
   全部有 transition，从 232 到 64 是一帧一帧长过去的，中间不存在「布局翻转」那一下。
   ⚠️ 所以这里**不写 setTimeout**：切换只是加/去一个 class。 */
function navRailToggle() {
  navRailApply(!document.documentElement.classList.contains('nav-compact'), true);
}
function bindNavRailToggle() {
  var b = $('#navRailToggle');
  if (!b) { return; }
  b.addEventListener('click', function (e) {
    navRailToggle();

    if (e && e.detail > 0) { b.blur(); }
  });
  /* 首屏的 class 已由 <head> 脚本定好，这里只把按钮的样子对齐（不重复写 localStorage） */
  navRailApply(document.documentElement.classList.contains('nav-compact'), false);
}

function initNavRail() {
  var hd = document.querySelector('header');
  var sync = function () { syncHeaderHeight(); };
  sync();
  window.addEventListener('resize', sync);
  /* 老浏览器没有 ResizeObserver -> 退回"跟着 5 秒状态轮询再量一次"（见 refreshStatus 成功分支）。 */
  if (hd && typeof window.ResizeObserver === 'function') {
    try { new ResizeObserver(sync).observe(hd); } catch (e) { /* 观察失败就靠 resize + 轮询兜底 */ }
  }
  renderNavBadges();
  bindNavRailToggle();   /* 侧栏收起：只绑一次（按钮在 HTML 里，不重绘）*/
}
