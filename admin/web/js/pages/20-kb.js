/* ==========================================================================
   pages/20-kb.js —— 知识库（一级按轴/二级条目/深链/写操作收口/子类卡片）
   来源：原 admin/web/app.js 第 1892-2975 行（共 1084 行），按原文件顺序原样切出，逻辑零改动。
   加载顺序见 admin/web/index.html；经典 script（非 ES module / 无构建）。
   ⚠️ 文件头这条 'use strict' 是拆分为多文件后补的：原单文件的 directive 只作用于单个 script，
      拆开后每个文件各声明一次，才能保持与原来一致的严格模式（行为不变）。
   ========================================================================== */
'use strict';

/* --------------------- 知识库：一级 = 按「轴」分节的小卡片 --------------------- */
function loadKbBlocks() {
  S.kbCat = '';
  S.kbQuery = '';
  $('#kbSearch').value = '';
  /* 🔴 D-07：这里**不再**无条件 kbSetView(false)。
     以前每进一次知识库 tab（或写操作后刷新一级页数据）都会把二级页状态清掉，
     于是「切走 >60 秒再切回来」会被踢回一级页（KB_NAV.open 是唯一状态源，却被缓存刷新重置）。
     ⭐ 现在只有 kbLeaveDetail() 允许关二级页；switchTab('kb') 用 kbIsDetailOpen() 分流。 */
  /* preview=0：小卡片只显示 分类名 + 条数 + chips（不再有预览段落），别白拉 3×14 条正文头 */
  return get('/api/kb/blocks?preview=0').then(function (d) {
    renderKbBlocks(d);
  }).catch(function (e) {
    patchHtml($('#kbStats'), '');
    kbAxisReset();                       /* 读不到就别留着上一次的卡片 */
    kbBlocksMsg(e.message);
  });
}
/* 💓 炼库心跳（2026-10-01）：把 forge 那行 INFO 搬到网页上 —— 「没触发」和「已经死了」要一眼分得开。
   ⚠️ 不在前端存第二份状态：每次现读 /api/forge，DOM 只负责显示（本项目最高频的前端 bug 就是状态两个源）。*/
function loadForge() {
  var now = Date.now();
  if (S._forgeT && now - S._forgeT < POLL_FORGE_MS) return Promise.resolve();  /* 15 秒节流（别白打） */
  S._forgeT = now;
  return get('/api/forge').then(renderForge).catch(function (e) {
    var dot = $('#kbForgeDot'), txt = $('#kbForgeText');
    if (dot) { dot.className = 'badge off mini'; dot.textContent = '炼库'; }
    if (txt) txt.textContent = '炼库心跳：读不到（' + e.message + '）';
  });
}
/* 「多久前」——**人类可读的粒度**（2026-10-02 用户点名：不许再出现「静了 · 152.2 小时前」）：
     <60 秒「刚刚」-> <60 分「N 分钟前」-> <24 小时「N 小时前」-> <7 天「N 天前」-> 否则「N 周前」。
   ⚠️ 一律**向下取整**（59 分钟就该说「59 分钟前」，别四舍五入成「1 小时前」；
      「刚刚」也不是「0 秒前」——那是机器话）。
   ⚠️ 「静了」的**阈值**不在这个函数里（见 DASH_SILENT_SEC，仍然 6 小时，一个字没动）——
      这里只改**显示格式**，不参与"算不算静"的判断。 */
/* 保留这个名字（全站 10+ 处 _ago(sec) 调用点一个字都不用改）：
   实现已收口到 core/10-utils.js::fmtAgo()，这里是那只显示「周」的薄壳。 */
function _ago(sec) { return fmtAgo(sec, { weeks: true }); }
function renderForge(d) {
  /* 🔴 首页 ⑦ 也要这份心跳：**存一份到 S.forge**，两个视图读同一份 —— 不是第二状态源
     （知识库页的角标和首页的角标显示的是同一个快照，永远一致）。 */
  S.forge = d || {};

  if (S.tab === 'dash') { try { renderHome(); } catch (e) { /* 首页坏不影响知识库角标 */ } }
  var dot = $('#kbForgeDot'), txt = $('#kbForgeText');
  if (!dot || !txt) return;
  var h = (d || {}).heartbeat || {};
  var st = (d || {}).stat || {};
  var acc = '';
  if (st.ok != null || st.err != null) {
    acc = ' · 累计炼成 ' + (st.ok || 0) + ' 条' + (st.err ? ' · 失败 ' + st.err + ' 条' : '');
  }
  if (!h.window_n) {                                  /* 快照读不到（后端异常）：灰 */
    dot.className = 'badge off mini'; dot.textContent = '炼库';
    txt.textContent = '炼库心跳：读不到状态' + ((d || {}).heartbeat_error ? '（' + d.heartbeat_error + '）' : '');
    return;
  }
  if (h.enabled === false) {
    dot.className = 'badge off mini'; dot.textContent = '已关';
    /* 2026-12-06：面向用户的一行；「config.yaml / forge_kb.enabled」这类实现细节挪进 title。 */
    txt.textContent = '炼库已关闭 · 群友发长文不再进知识库' + acc;
    txt.title = '关闭开关：config.yaml 的 forge_kb.enabled=false';
    return;
  }
  var why = Object.keys(h.why || {}).sort(function (a, b) { return h.why[b] - h.why[a]; }).slice(0, 3)
    .map(function (k) { return k + '×' + h.why[k]; }).join('、') || '无';
  var tail = '';
  if (h.fails > 0) {                                  /* 有失败 -> 红（心跳行里也带失败数） */
    dot.className = 'badge bad mini'; dot.textContent = '有失败';
    tail = ' · ⚠️失败 ' + h.fails + ' 条';
  } else if (!h.since) {                              /* 刚重启、群里还没说话：橙 */
    dot.className = 'badge warn mini'; dot.textContent = '待触发';
    txt.textContent = '炼库心跳已就绪（每 ' + h.window_n + ' 条或 ' + Math.round(h.window_sec / 60)
      + ' 分钟吐一行）—— 重启后还没扫到消息，群里来一条就会记一笔' + acc;
    return;
  } else {
    dot.className = 'badge ok mini'; dot.textContent = '活着';
  }
  /* 一行话已经够长了：把窗口/跳过原因的细节收进 title，正文只留「扫了多少、炼成多少」。 */
  txt.textContent = '炼库在跑 · 本窗口炼成 ' + h.hits + ' 条' + tail
    + (h.last_hit ? ' · 上次 ' + h.last_hit : '') + acc;
  txt.title = '本窗口扫 ' + h.scanned + ' 条 · 跳过 ' + h.skipped + ' 条（' + why + '）'
    + (h.last_line_ts ? ' · 上次吐行 ' + _ago((h.now || 0) - h.last_line_ts) : '')
    + ' · 每 ' + h.window_n + ' 条或 ' + Math.round((h.window_sec || 0) / 60) + ' 分钟吐一行';
}

/* 来源徽章：AI 挖的（橙，需要审）/ 群主确认的（绿）/ 其它 */
function sourceChips(sources) {
  return (sources || []).map(function (s) {
    var cls = s.source === 'extracted' ? 'badge warn' : (s.source === 'owner' ? 'badge ok' : 'badge');
    return '<span class="' + cls + ' mini">' + esc(SOURCE_LABEL[s.source] || s.source) + ' ' + s.count + '</span>';
  }).join(' ');
}
function scopeChips(scopes) {
  return (scopes || []).map(function (s) {
    var cls = s.group_id === '' ? 'badge' : (s.sandbox ? 'badge warn' : 'badge s');
    return '<span class="' + cls + '">' + esc(s.label) + ' ' + s.count + ' 条</span>';
  }).join(' ');
}

var KB_AXES = {
  culture: ['群里的梗', '大事记', '话题', '群成员动态', '群友补充'],
  original: ['云帆纪行', '群友作品'],
  world: ['KPL资料', '抽象文化', '游戏黑话', '王者英雄', '其他游戏', '番剧'],
  system: ['群成员', '玩法']
};
function kbAxisOf(cat) {
  for (var k in KB_AXES) {
    if (KB_AXES[k].indexOf(cat) >= 0) return k;
  }
  return 'other';                       /* 兜底：没映射过的分类（含以后新增的）都落这儿 */
}
/* 一级页的状态行（加载中 / 空库 / 读不到）—— ⚠️ 别拿它去覆盖 #kbBlocks，那会把轴骨架一起抹掉 */
function kbBlocksMsg(txt) {
  var el = $('#kbBlocksMsg');
  if (!el) return;
  el.textContent = txt || '';
  el.style.display = txt ? '' : 'none';
}
/* 空区整区不渲染：连卡片带标题条一起清掉（未归类也走这条 —— 没有空区） */
function kbAxisReset() {
  $$('#kbBlocks .kb-axis').forEach(function (sec) {
    sec.hidden = true;
    var box = sec.querySelector('.kb-axc');
    if (box) patchHtml(box, '');
  });
}
/* 顶部总量带：**原来那三张卡一个字段都没动**（总条目 + 各范围），
   只把「启用 / 停用」两个数补上 —— 同一份 payload 里就有（每块的 enabled 求和，不新增接口）。 */

function renderKbLayerHint(d) {
  var el = $('#kbLayerHint');
  if (!el) return;
  var sc = (d && d.account_scope) || {};
  /* 2026-12-06 v2：原来是一整段长句（三件事揉在一起，一屏最抢眼的一块）。
     现在拆成「一排范围徽标 + 一行灰字说明」——先看条数，需要时才读说明。 */
  var chips = [];
  var notes = [];
  if (sc.scoped && sc.account_id) {
    var names = (sc.groups || []).map(function (g) { return g.label || g.id; });
    notes.push('当前账号 <b>' + esc(sc.display_name || sc.account_id) + '</b> 只看得到已加入的群：'
      + (names.length ? esc(names.join(' / ')) : '（没有配置群）'));
  }
  var glob = null;
  (d.scopes || []).forEach(function (s) { if (!s.group_id) glob = s; });
  chips.push('<span class="badge">全局 ' + (glob ? fmt(glob.count) : '—') + '</span>');
  (d.scopes || []).forEach(function (s) {
    if (!s.group_id) return;
    var cls = s.sandbox ? 'badge warn' : 'badge s';
    chips.push('<span class="' + cls + '">' + esc(s.label) + (s.sandbox ? ' · 沙箱' : '') + ' '
      + fmt(s.count) + '</span>');
  });
  patchHtml(el, chips.join('') + (notes.length ? '<span class="kb-layer-note">' + notes.join('') + '</span>' : ''));
}

function renderKbStats(d) {
  var en = 0;
  (d.blocks || []).forEach(function (b) { en += Number(b.enabled || 0); });
  var off = Math.max(0, Number(d.total || 0) - en);
  patchHtml($('#kbStats'),
    '<div class="card"><div class="k">知识总条目</div><div class="v">' + fmt(d.total)
      + '</div><div class="s">' + d.category_count + ' 个分类</div></div>'
    + '<div class="card"><div class="k">启用</div><div class="v">' + fmt(en)
      + '</div><div class="s">机器人检索得到</div></div>'
    + '<div class="card"><div class="k">停用</div><div class="v">' + fmt(off)
      + '</div><div class="s">不会被检索（可再启用）</div></div>'
    + (d.scopes || []).map(function (s) {
      /* 2026-12-06 v2：范围卡不再按类型上色（原来沙箱紫 / 群蓝），数字一律中性。 */
      var cls = '';
      return '<div class="card ' + cls + '"><div class="k">' + esc(s.label) + (s.sandbox ? '（沙箱）' : '')
        + '</div><div class="v">' + fmt(s.count) + '</div><div class="s">'
        + (s.group_id ? (s.sandbox ? '只有这个群读得到' : '群专属 + 全局') : '所有账号 / 群共享')
        + '</div></div>';
    }).join(''));
}
/* 小卡片 = 现有分类卡的精简版：分类名 + 条数 + 范围/来源 chips。
   ⚠️ 还是 data-cat + 同一个 enterCategory()：点它进二级列表，行为跟以前一模一样。 */
function kbMiniCard(b) {
  return '<div class="kb-mini" data-cat="' + esc(b.category) + '"'
    + ' title="' + esc(b.category) + '：点开看这一类的全部条目">'
    + '<div class="kb-mini-top"><span class="kb-mini-name">' + esc(b.category) + '</span>'
    + '<span class="kb-mini-num">' + fmt(b.count) + '<i>条</i></span></div>'
    + '<div class="kb-mini-chips">' + scopeChips(b.scopes) + sourceChips(b.sources) + '</div>'
    + '</div>';
}
function renderKbBlocks(d) {
  S.categories = (d.blocks || []).map(function (b) { return b.category; });
  patchHtml($('#categoryList'), S.categories.map(function (c) {
    return '<option value="' + esc(c) + '"></option>';
  }).join(''))

;
  renderKbLayerHint(d);
  renderKbStats(d);
  var blocks = d.blocks || [];
  if (!blocks.length) {
    kbAxisReset();
    kbBlocksMsg('知识库还是空的，点右上角「+ 新增」加一条');
    return;
  }
  kbBlocksMsg('');
  /* 现场按数据分组（DOM 不是状态源）：轴只是显示口径，分组永远以 /api/kb/blocks 为准。
     ⚠️ 分不进任何一个轴的分类**不丢**，进 'other'。 */
  var by = {};
  blocks.forEach(function (b) {
    var k = kbAxisOf(b.category);
    (by[k] || (by[k] = [])).push(b);
  });
  $$('#kbBlocks .kb-axis').forEach(function (sec) {
    var key = sec.getAttribute('data-kb-axis');
    var list = by[key] || [];
    var box = sec.querySelector('.kb-axc');
    if (!box) return;                             /* 骨架缺了宁可少画，也别整页抛错 */
    sec.hidden = !list.length;                    /* 空区整区不渲染（未归类也是这条） */
    if (!list.length) { patchHtml(box, ''); return; }
    var n = 0;
    list.forEach(function (b) { n += Number(b.count || 0); });
    var meta = sec.querySelector('.kb-axn');
    if (meta) meta.textContent = list.length + ' 类 · ' + fmt(n) + ' 条';
    patchHtml(box, list.map(kbMiniCard).join(''));
  });
  /* A01 同类：一级页卡片也委托到稳定的 #kbBlocks（重绘只换卡片 innerHTML，容器不变）。 */
  bindDelegated($('#kbBlocks'), 'click', '[data-cat]', function (ev, el) {
    enterCategory(el.getAttribute('data-cat'));
  });
}

/* 来源标签：让用户一眼看出"哪些是 AI 挖的（需要审）" */
var SOURCE_LABEL = { extracted: 'AI 挖的', owner: '群主确认', digest: '个人摘要',
                     manual: '手工加的', unknown: '未知' };
function sourceBadge(src) {
  var s = src || 'unknown';
  var cls = s === 'extracted' ? 'warn' : (s === 'owner' ? 'ok' : '');
  return '<span class="badge ' + cls + ' mini" title="' + esc(s) + '">'
    + esc(SOURCE_LABEL[s] || s) + '</span>';
}


function kbSetView(open, title) {
  KB_NAV.open = !!open;
  var d = $('#kbDetailView'), b = $('#kbBlocksView');
  if (d) { d.style.display = KB_NAV.open ? '' : 'none'; }
  if (b) { b.style.display = KB_NAV.open ? 'none' : ''; }
  if (KB_NAV.open && title !== undefined) { $('#kbCatTitle').textContent = title || '全部条目'; }
  /* 2026-12-06 v3：二级页时把**页面级页头**藏掉 —— 否则两个 sticky 头会叠在同一个 top:0 上
     （页头「知识库管理」+ 二级页头「返回 + 分类名」）。二级页头自己带标题与返回，够用。 */
  var pageEl = $('#page-kb');
  if (pageEl) { pageEl.classList.toggle('is-detail', KB_NAV.open); }

  kbMovePageActions(KB_NAV.open);
  scheduleStickHeads();         /* A1：这条头刚从 display:none 里出来（或反过来），吸顶态要重判 */
}
/* 页头那块动作（搜索 / 新增）在两级之间搬家 —— 只改父节点，不克隆、不改监听。 */
function kbMovePageActions(open) {
  var acts = $('#kbPageActions'), bar = $('#kbHeadBar');
  var head = document.querySelector('#page-kb > .page-head');
  if (!acts || !bar || !head) { return; }
  if (open) {
    if (acts.parentNode !== bar) { bar.appendChild(acts); }
  } else if (acts.parentNode !== head) {
    head.appendChild(acts);
  }
}
function showKbDetail(title) {
  kbEnterDetail();              /* A2：进二级页之前先记住一级页滚到哪儿（+ 压一条历史条目） */
  kbSetView(true, title);
}
/* D-07：给 switchTab('kb') 用的**只读**出口 —— 切回知识库时该走「一级页」还是「二级页」。
   ⚠️ 只读 KB_NAV.open（唯一状态源），不去问 DOM 的 display；也不在这里改任何状态。 */
function kbIsDetailOpen() { return !!KB_NAV.open; }

function kbEnterDetail() {
  if (KB_NAV.open) { return; }
  KB_NAV.listY = scrollHostY();          /* D-08：滚的是右区 <main>，不是 window */
  if (KB_NAV.pushed) { return; }
  try { history.pushState({ wxkb: 'detail' }, '', location.href); KB_NAV.pushed = true; }
  catch (e) { KB_NAV.pushed = false; }   /* file:// / 老浏览器：没有历史条目也能用，只是后退不回一级页 */
}
function kbLeaveDetail() {
  if (!KB_NAV.open) { return false; }
  var y = KB_NAV.listY;
  kbSetView(false);            /* 状态 + DOM 一次写完 —— 不留"关了一半"的中间态 */
  var p = loadKbBlocks();
  restoreScrollTo(y);
  if (p && p.then) { p.then(function () { restoreScrollTo(y); }); }   /* 重画完再纠正一次 */
  return true;
}

function kbBackClick() {
  if (!kbLeaveDetail()) { return; }     /* 不在二级页：什么都不做（别白重拉一次） */
  if (!KB_NAV.pushed) { return; }       /* 那条条目已经不在正后方（切过 tab）—— 别乱按后退键 */
  KB_NAV.pushed = false;
  try { history.back(); } catch (e) { /* 没条目也无所谓：一级页已经渲染好了 */ }
}

function bindKbHistory() {
  window.addEventListener('popstate', function () {
    if (!KB_NAV.pushed) { return; }
    KB_NAV.pushed = false;        /* 不管退到哪儿，那条条目都被消费掉了 */
    if (S.tab !== 'kb') { return; }   /* 人不在知识库页：交给 hashchange 去切 tab，别偷偷关掉二级页 */
    kbLeaveDetail();              /* 不在二级页时它自己提前返回（no-op） */
  });
}
function enterCategory(cat) {
  S.kbCat = cat;
  S.kbQuery = '';
  S.kbQuick = '';
  S.kbTag = '';                    // 换分类时清掉「大块」筛选（不同分类的块完全不一样）
  /* B：换分类 = 从「卡片视图」重新开始（上一类的作品值不该留到这一类的筛选里）。 */
  S.kbGroupVal = '';
  S.kbGroupFlat = false;
  S.kbGroupPlan = null;
  S.kbGroupPrefix = '';
  $('#kbSearch').value = '';
  showKbDetail(cat);
  return loadKbDetail();
}

/* --------------------------- #kb/<id> 深链（task-153 · 2026-10-03）---------------------------
   🔴 **「去知识库看这条」的唯一跳转出口**（task-155 补：两条入口收敛到这一个函数）：
     ① 收录日志详情弹窗底部那颗（老代码曾是自己内联的一套 —— 落在大类、不选子分组、还弹编辑窗）；
     ② 上下文详情「② 检索明细」的条目预览底部那颗。
   从任一条点进来 -> 跳到知识库、**先替用户选中这条所在的子分组**、滚到那一行、**高亮 3.5 秒**。
   ⚠️ 只高亮，**不自动弹编辑窗**（用户要"看清楚了再改"）—— 行内那个现成的【编辑】按钮照旧。
   ⚠️ hash 有两段：第一段才是 tab（hashTab 只取第一段），#kb/<id> 与 #game/<子标签> 互不干扰。 */
var KB_DEEP = { id: '', at: 0, timer: null };
function kbIdFromHash(raw) {
  var m = /^#kb\/([A-Za-z0-9_-]+)$/.exec(
    String(raw === undefined ? (location.hash || '') : (raw || '')).trim());
  return m ? m[1] : '';
}
function kbFindRow(id) {
  var rows = $$('#kbRows [data-edit-row]');
  for (var i = 0; i < rows.length; i++) {
    if (String(rows[i].getAttribute('data-edit-row')) === String(id)) { return rows[i]; }
  }
  return null;
}
function kbGone(id) {
  toast('这条已经不在了（#' + id + '）—— 可能刚被删掉，或者被挪到别的分类了', 'bad');
}
function kbFocusRow(id) {
  var row = kbFindRow(id);
  if (!row) { kbGone(id); return false; }

  if (_scrollFixTimer) { clearInterval(_scrollFixTimer); _scrollFixTimer = null; }
  /* D-08：用 scrollIntoView（滚的是最近的滚动祖先 <main>）；吸顶头的高度由 CSS
     #kbRows tr{scroll-margin-top:…} 让出来，不再写死 -120（写死会随吸顶头高度变化而错位）。 */
  if (row.scrollIntoView) { row.scrollIntoView({ block: 'start' }); }
  $$('#kbRows tr.kb-row-hit').forEach(function (r) { r.classList.remove('kb-row-hit'); });
  row.classList.add('kb-row-hit');
  if (KB_DEEP.timer) { clearTimeout(KB_DEEP.timer); }
  KB_DEEP.timer = setTimeout(function () {
    KB_DEEP.timer = null;
    if (row && row.classList) { row.classList.remove('kb-row-hit'); }
  }, PR_HILITE_MS);
  return true;
}
/* 落位流程（顺序不能错）：
   ① 先清筛选（S.kbCat / kbQuery / kbTag / kbQuick + 来源与状态那两个下拉）——
      要跳的那条可能正被筛掉，不清就会误报"不在了"；
   ② loadKbBlocks() 回一级页，**等它 promise 完成**再往下（同步滚会被后面的重绘顶掉）；
   ③ 条目不在当前分类 -> 先 GET /api/kb/<id> 拿 category -> enterCategory(cat) -> loadKbDetail()；
   ④ 拿到行之后才滚 + 高亮；id 已删/停用 -> 原生 toast 说一声（绝不 alert）。 */
function kbOpenDeep(id) {
  id = String(id || '');
  if (!id) { return Promise.resolve(false); }
  KB_DEEP.id = id; KB_DEEP.at = Date.now();
  closePromptModal();                       /* 从详情弹窗点进来：先把弹窗关掉再跳 */
  if (S.tab !== 'kb') { switchTab('kb'); }  /* ⚠️ switchTab 会把 hash 写成 '#kb'（第二段被写掉）—— 下面补回来 */
  var want = '#kb/' + id;
  if (location.hash !== want) {
    try { history.replaceState(null, '', want); } catch (e) { /* 老环境：地址栏不写也不影响功能 */ }
  }
  S.kbCat = ''; S.kbQuery = ''; S.kbTag = ''; S.kbQuick = '';
  if ($('#kbSearch')) { $('#kbSearch').value = ''; }
  if ($('#kbSource')) { $('#kbSource').value = ''; }
  if ($('#kbEnabled')) { $('#kbEnabled').value = ''; }
  /* D-26：深链是**多步异步**（一级页 -> 单条 -> 分类 -> 可能还有子分组）。
     中间用户又点了另一条深链 / 自己走开了，旧链条不许再动页面 —— 每步前用令牌确认
     "这次深链还是最新的那条"，否则直接中止（不是报错，别弹"这条不在了"）。 */
  var tk = ticket('kbdeep');
  function alive() {
    return ticketOk('kbdeep', tk) && KB_DEEP.id === id
      && (Date.now() - KB_DEEP.at) < 2500;
  }
  return loadKbBlocks().then(function () {
    if (!alive()) { return null; }
    return get('/api/kb/' + encodeURIComponent(id));
  }).then(function (d) {
    if (!d || !alive()) { return false; }
    var it = (d && d.item) || null;
    if (!it) { throw new Error('gone'); }
    return enterCategory(it.category || '').then(function () {
      if (!alive()) { return false; }
      /* B（2026-10-03）：这个分类如果先出"子类卡片页"，深链就得**先替用户点进那一组**，
         否则要跳转的那一行根本没渲染（卡片页上没有 #kbRows 的行）—— 深链会误报"这条已经不在了"。
         组值取的是**原前缀**下那条自己的值（和卡片点击同一个口径）。 */
      if (S.kbGroupPlan && S.kbGroupPrefix) {
        var gv = kbTagValueOf(it, S.kbGroupPrefix);
        var gn = kbGroupCountOf(S.kbAll, S.kbGroupPrefix, gv);

        S.kbGroupVal = (gv && gn >= 2) ? gv : '';
        S.kbGroupFlat = !gv;           /* ①：没标签 = 直接平铺，别让它空手而归（老契约） */
        if (gv && gn < 2) {            /* ②：一条不成组 —— 也平铺，但得说清为什么 */
          S.kbGroupFlat = true;
          toast('这条的「' + S.kbGroupPrefix + ' / ' + gv + '」在本类里只有 ' + gn
            + ' 条，没跳进那一组 —— 直接看全部，已经帮你标出这一条');
        }
        applyKbFilter();
      }
      kbFocusRow(id);
      return true;
    });
  }).catch(function () {
    if (!alive()) { return false; }        /* 已被新一次深链顶掉：静默中止 */
    kbGone(id);
    return false;
  });
}
/* 「大块」筛选（task-45）：把**当前筛选范围**里的 tags 渲染成一排按钮。
   · 小分类不显示（本类的标签少于 2 个，或条目太少）—— 别浪费空间
   · 再点一次已选中的块 = 回到全部
   · 跟来源/状态/快速过滤是**叠加**关系（全在内存里筛，零请求） */
var KB_TAG_MIN = 12;               // 条目少于这么多就不显示这排按钮


function kbTagCounts(rows) {
  var n = {}, order = [];
  (rows || []).forEach(function (r) {
    kbTagsOf(r).forEach(function (t) {
      if (n[t] === undefined) { n[t] = 0; order.push(t); }
      n[t] += 1;
    });
  });
  return order.map(function (t) { return { tag: t, count: n[t] }; })
    .sort(function (a, b) {
      return (b.count - a.count) || (a.tag < b.tag ? -1 : (a.tag > b.tag ? 1 : 0));
    });
}
function renderKbTags(data) {
  var bar = $('#kbTagBar');
  if (!bar) { return; }
  data = data || {};
  /* B（2026-10-03）：作品卡片视图里没有"条目列表"，这排「大块」筛选也一起收起来（它跟着条目走）。
     还原也走这里 —— 退出卡片视图时 renderKbView 会再调一次本函数，**只有一个地方管它**。 */
  if (kbGroupShows()) { bar.style.display = 'none'; patchHtml(bar, ''); return; }
  /* 露不露由**本分类**有没有足够多的标签决定（data.tags 是分类口径），**不**由当前结果决定 ——
     否则筛到只剩几条时这排按钮会整条消失，用户连「全部」这个出口都点不到。 */
  if (!data.category || (data.tags || []).length < 2 || (data.tag_total || 0) < KB_TAG_MIN) {
    bar.style.display = 'none';
    patchHtml(bar, '');
    return;
  }
  // ⚠️ 读 **S.kbTag（当前状态）**，不读 data.tag —— 那是上次请求时的快照。

  var cur = S.kbTag || '';
  var tags = kbTagCounts(S.kb || []);
  /* 选中的那个标签在**当前结果**里一条都没有（比如先选了块再换来源）——也要把它露出来：
     不然"筛选还开着、按钮却看不见"，用户连清掉它的入口都没有（又是两个源的病）。 */
  if (cur && !tags.some(function (x) { return x.tag === cur; })) { tags.push({ tag: cur, count: 0 }); }
  var scopeN = (S.kbScopeN == null) ? (S.kb || []).length : S.kbScopeN;
  var ON = 'background:var(--accent);color:#fff;border-color:transparent;font-weight:600';
  function btn(label, val, on) {
    return '<button class="sec mini" data-tag="' + esc(val) + '"'
      + (on ? (' style="' + ON + '"') : '') + '>' + esc(label) + '</button>';
  }
  var html = [btn('全部 ' + fmt(scopeN), '', !cur)];
  tags.forEach(function (t) { html.push(btn(t.tag + ' ' + fmt(t.count), t.tag, cur === t.tag)); });
  patchHtml(bar, html.join(''));
  bar.style.display = '';
  /* A01 同类：标签云每次筛选都会重画，监听必须委托在稳定的 #kbTagBar 上 ——
     否则叠到 2 层之后一次点击会把 S.kbTag 连翻两次（看起来"点了没反应"）。 */
  bindDelegated(bar, 'click', 'button[data-tag]', function (ev, b) {
    var v = b.getAttribute('data-tag') || '';
    S.kbTag = (S.kbTag === v) ? '' : v;        // 再点一次 = 回到全部
    applyKbFilter();                           // ⚠️ 本地筛选，不发请求（它内部顺带重画这排按钮）
  });
}

function loadKbDetail() {
  var params = new URLSearchParams();
  if (S.kbCat) params.set('category', S.kbCat);
  if (S.kbQuery) params.set('q', S.kbQuery);      // 只有**显式搜索**才走后端（它有 2-gram 打分）
  params.set('fields', 'summary');                // 列表不要正文
  return get('/api/kb?' + params.toString()).then(function (data) {
    S.kbAll = data.items || [];                   // 内存里的一份，本地筛选用
    S.kbData = data;
    S.kbBulkNotes = data.bulk_notes || {};        // 确认框直接用后端的文案
    /* B（2026-10-03）：拉回来就**现算**一次"这个分类能不能按子类分组"（纯函数，见 kbGroupPlan）。
       ⚠️ 算的是 S.kbAll（本类全量），不是筛完的 S.kb —— 卡片上的条数得是本类里的真条数。 */
    S.kbGroupPlan = kbGroupPlan(S.kbAll, S.kbCat);
    S.kbGroupPrefix = S.kbGroupPlan ? S.kbGroupPlan.prefix : '';
    if (!S.kbGroupPlan) { S.kbGroupVal = ''; S.kbGroupFlat = false; }
    fillKbSourceFilter(data.sources, $('#kbSource').value);
    /* ⚠️ 这里**不**单独 renderKbTags(data)：标签云现在按当前筛选范围算，
       必须等 applyKbFilter() 把 S.kb / S.kbScopeN 算出来 —— 它内部经由
       renderKbView() -> renderKbTags() 重画（**唯一**的重画口，别在别处补一次）。 */
    applyKbFilter();                              // 本地筛选 + 渲染（不发请求）
  }).catch(function (e) {
    patchHtml($('#kbRows'), '<tr><td colspan="9" class="empty">' + esc(e.message) + '</td></tr>');
    kbMetaTxt('读取失败');
  });
}
/* **本地筛选**：来源 / 状态 / 大块 / 快速搜索 / 排序 —— 全在内存里做，零请求。
   数据只在三种情况重拉：换分类、显式搜索、写操作之后（afterWrite）。 */
function applyKbFilter() {
  var d = S.kbData || {};
  var src = $('#kbSource').value, en = $('#kbEnabled').value, sort = $('#kbSort').value;
  var rows = (S.kbAll || []).slice();
  if (src) {
    rows = rows.filter(function (r) { return (r.source || 'unknown') === src; });
  }
  if (en === 'true') { rows = rows.filter(function (r) { return r.enabled; }); }
  else if (en === 'false') { rows = rows.filter(function (r) { return !r.enabled; }); }
  /* B（2026-10-03）：点了某张子类卡片 -> 只留这个值下的条目（**和别的筛选叠加**，都还在内存里做）。
     ⚠️ 用**原前缀原值**匹配（显示名"作品"只影响文案），否则以后改映射就把筛选改了。 */
  if (S.kbGroupVal && S.kbGroupPrefix) {
    rows = rows.filter(function (r) { return kbTagValueOf(r, S.kbGroupPrefix) === S.kbGroupVal; });
  }
  if (S.kbQuick) {
    var needle = S.kbQuick.toLowerCase();
    rows = rows.filter(function (r) {
      return ((r.title || '') + ' ' + (r.tags || '') + ' ' + (r.snippet || '')).toLowerCase()
        .indexOf(needle) >= 0;
    });
  }
  /* A（task-155）：量一次**加「大块」标签之前**的条数 = 当前**范围**。
     标签云那排「全部 N」用的就是它（= 清掉标签之后还能看到几条）—— 和后端 tag_total 同一个口径
     （带 tag 时 tag_total 仍是范围总数，按钮不跳）。⚠️ 必须在下面 if (S.kbTag) **之前**量。 */
  S.kbScopeN = rows.length;
  if (S.kbTag) {
    rows = rows.filter(function (r) {
      return kbTagsOf(r).indexOf(S.kbTag) >= 0;
    });
  }
  if (sort === 'title') { rows.sort(function (a, b) { return (a.title || '').localeCompare(b.title || ''); }); }
  else if (sort === 'category') { rows.sort(function (a, b) { return (a.category || '').localeCompare(b.category || ''); }); }
  else if (sort === 'created') { rows.sort(function (a, b) { return (b.created_at || 0) - (a.created_at || 0); }); }
  else if (sort === 'updated') { rows.sort(function (a, b) { return (b.updated_at || 0) - (a.updated_at || 0); }); }
  S.kb = rows;
  $('#kbCatCount').textContent = rows.length + ' 条';
  kbMetaTxt((S.kbGroupVal ? ('只看「' + S.kbGroupPrefix + ' / ' + S.kbGroupVal + '」 · ') : '')
    + (S.kbQuery ? '搜索「' + S.kbQuery + '」 · ' : '')
    + (S.kbQuick ? '快速过滤「' + S.kbQuick + '」 · ' : '')
    + (S.kbTag ? ('情绪「' + S.kbTag + '」 · ') : '')
    + (src ? ('来源 ' + (SOURCE_LABEL[src] || src) + ' · ') : '')
    + (en ? ('只看' + (en === 'true' ? '启用' : '停用') + ' · ') : '')
    + '范围：' + (d.scope === 'all' ? '全局 + 所有群'
      : (d.scope === 'global' ? '只看全局' : '该群 + 全局'))
    // ⚠️ 文案必须说清是哪两个数：以前只写「这一类共 409 条」，用户会以为筛选后还是 409
    + (rows.length !== (S.kbAll || []).length
        ? (' · 本类共 ' + (S.kbAll || []).length + ' 条，当前筛出 ' + rows.length + ' 条') : '')
    + ' · 本地筛选，不发请求');
  renderKbTable();
  renderKbView();          /* B：卡片视图 / 条目列表 / 面包屑三者的显隐（每次都现算） */
}
/* 二级页说明行的文本节点（A 段把标题+说明合成了一列：#kbCatCount 那颗徽章和说明文字
   现在是**兄弟**，所以只写这一个 span —— 写 #kbMeta 会把条数徽章一起抹掉）。 */
function kbMetaTxt(t) {
  var el = $('#kbMetaTxt');
  if (el) { el.textContent = t; }
}
/* KB 的 tags 是字符串（"得意,嘲讽"），本地筛选用得上 */
function kbTagsOf(r) {
  var raw = String(r && r.tags || '').split(/[,，、;；]/).map(function (t) { return t.trim(); })
    .filter(Boolean);
  /* 🔴 2026-10-06：过滤「伪标签」—— 早期记忆把整句细节写成了标题、而标题也被当标签用 ✗
     于是筛选行混进「自小是个孤儿」「与他交手过的人都苦不堪言，他出手时…」这种句子 ✗
     判据：> 12 字或含句读 -> 不进筛选行（**条目本身一个字不动** ✓）。*/
  return raw.filter(function (t) { return t && t.length <= 12 && !/[，。！？；、…]/.test(t); });
}
function fillKbSourceFilter(sources, keep) {
  var cur = keep || $('#kbSource').value;
  patchHtml($('#kbSource'), '<option value="">全部来源</option>' + (sources || []).map(function (s) {
    var label = SOURCE_LABEL[s.source] || s.source;
    return '<option value="' + esc(s.source) + '">' + esc(label) + '（' + s.count + '）</option>';
  }).join(''))


;
  $('#kbSource').value = cur && $('#kbSource').querySelector('option[value="' + cur + '"]') ? cur : '';
}
var _KBSEARCH_AT = { q: '', t: 0 };
function doKbSearch() {
  var q = $('#kbSearch').value.trim();

  var now = Date.now();
  if (q === _KBSEARCH_AT.q && now - _KBSEARCH_AT.t < 250) { return; }
  _KBSEARCH_AT.q = q; _KBSEARCH_AT.t = now;
  S.kbQuery = q;            // 显式搜索 -> 走后端（它有 2-gram 打分）
  S.kbQuick = '';           // 本地快速过滤让位给服务端结果
  /* B：搜索**跨作品**（用户点名的一条）—— 清掉"只看某部作品"，结果是全类里命中的那些。 */
  S.kbGroupVal = '';
  S.kbGroupFlat = false;
  if (!q && !S.kbCat) return loadKbBlocks();
  showKbDetail(q ? ('搜索结果：' + q) : S.kbCat);
  $('#kbCatCount').textContent = '';
  return loadKbDetail();
}
/* 「新鲜度」徽章：会过时的数据（群成员动态）必须让人一眼看出生成时间。
   所有条目都显示更新时间；超过 30 天标黄 + ⚠（鼠标悬停看精确时间）。 */
function ageBadge(ts) {
  var t = Number(ts || 0);
  if (!t) return '<span style="color:var(--dim);font-size:var(--fs-sm)">—</span>';
  var days = (Date.now() / 1000 - t) / 86400;
  var txt = days < 1 ? '今天' : (days < 2 ? '昨天' : Math.floor(days) + ' 天前');
  var d = new Date(t * 1000);
  function p(n) { return (n < 10 ? '0' : '') + n; }
  var full = d.getFullYear() + '-' + p(d.getMonth() + 1) + '-' + p(d.getDate())
    + ' ' + p(d.getHours()) + ':' + p(d.getMinutes());
  var stale = days >= 30;
  return '<span title="' + esc(full) + '" style="font-size:var(--fs-sm);color:'
    + (stale ? 'var(--warn)' : 'var(--dim)') + '">' + esc(txt) + (stale ? ' ⚠' : '') + '</span>';
}
/* A08：重绘不再无脑清空勾选 —— 只删「当前列表里已经不存在的 id」。
   ⚠️ 如果确实是筛选把选中的行全筛掉了，明确说一句（否则用户只看到勾选"凭空消失"）。 */
function kbPruneSelection() {
  var prev = S.kbSel || {};
  var live = {}, next = {}, dropped = 0;
  (S.kb || []).forEach(function (it) { live[String(it.id)] = 1; });
  Object.keys(prev).forEach(function (id) {
    if (live[id]) { next[id] = prev[id]; } else { dropped += 1; }
  });
  S.kbSel = next;
  if (dropped && !Object.keys(next).length) { toast('筛选变了，已清空勾选', 'warn'); }
}
/* A09：点行补正文（几百毫秒）期间，行里得**立刻**有反馈。
   把动作列临时换成 .spinner 原子；结束/失败原样还原（事件全在容器上委托，重写 innerHTML 不丢监听）。 */
var KB_LOADING = {};
var KB_TOGGLING = {};        /* A07：按 id 的在途锁（disabled 之外的第二道保险） */
function kbRowLoading(id, on) {
  var row = kbFindRow(id);
  if (!row) { return; }
  row.classList.toggle('is-loading', !!on);
  var cell = row.lastElementChild;
  if (!cell) { return; }
  if (on) {
    if (row.__kbCellHtml == null) { row.__kbCellHtml = cell.innerHTML; }
    cell.innerHTML = '<span class="spinner" aria-hidden="true"></span>';
    row.setAttribute('aria-busy', 'true');
  } else {
    if (row.__kbCellHtml != null) { cell.innerHTML = row.__kbCellHtml; row.__kbCellHtml = null; }
    row.removeAttribute('aria-busy');
  }
}
function openKbRowEdit(id) {
  // 用户拖着鼠标**选中文字**（想复制）时不该弹窗
  var sel = window.getSelection ? String(window.getSelection()) : '';
  if (sel && sel.trim()) { return; }
  var item = findKb(id);
  if (!item) { return; }
  openKbModal(item);
}
/* A01：行内交互全部委托到 #kbRows（patchHtml 只换 tbody 的 innerHTML，容器节点不变）。
   bindDelegated 重复调用只替换处理函数 = 监听数量恒定，一次点击只发一次请求。 */
function kbBindRowEvents() {
  var rows = $('#kbRows');
  if (!rows) { return; }
  bindDelegated(rows, 'click', '[data-edit-row]', function (ev, tr) {
    var t = ev.target;
    if (t && t.closest) {
      var ed = t.closest('[data-edit]');
      if (ed) { openKbRowEdit(ed.getAttribute('data-edit')); return; }    /* 行内【编辑】= 只编辑 */
      if (t.closest('[data-toggle], [data-kbsel], .switch')) { return; } /* 开关/勾选：只做它自己的事 */
    }
    openKbRowEdit(tr.getAttribute('data-edit-row'));
  });
  bindDelegated(rows, 'keydown', '[data-edit-row]', function (ev, tr) {
    if (ev.key !== 'Enter' && ev.key !== ' ' && ev.key !== 'Spacebar') { return; }
    var t = ev.target;
    if (t && (t.tagName === 'INPUT' || t.tagName === 'BUTTON' || t.tagName === 'A')) { return; }
    ev.preventDefault();                 /* 行是 div[role=button]：空格默认会滚页面，得挡掉 */
    openKbRowEdit(tr.getAttribute('data-edit-row'));
  });
  bindDelegated(rows, 'change', '[data-toggle]', function (ev, el) {
    toggleKb(el.getAttribute('data-toggle'), el.checked, el);
  });
  bindDelegated(rows, 'change', '[data-kbsel]', function (ev, el) {
    var id = el.getAttribute('data-kbsel');
    if (el.checked) { S.kbSel[id] = 1; } else { delete S.kbSel[id]; }
    updateKbBulkBar();
  });
}
function renderKbTable() {
  kbPruneSelection();                               /* A08：保留仍然存在的勾选（只删不存在的） */
  updateKbBulkBar();
  if (!S.kb.length) {
    patchHtml($('#kbRows'), ('<tr><td colspan="9" class="empty">没有符合条件的条目'
      + (($('#kbSource').value || $('#kbEnabled').value) ? '（试试右上角「重置筛选」）' : '') + '</td></tr>'))
;
    return;
  }
  patchHtml($('#kbRows'), (S.kb.map(function (it) {

    // 键盘也能用：Tab 聚焦到行、Enter/Space 打开。
    return '<tr class="kb-row-click" data-edit-row="' + esc(it.id) + '" tabindex="0" role="button"'
      + ' title="点这一行直接编辑"' + (it.enabled ? '' : ' style="opacity:.55"') + '>'
      + '<td style="text-align:center"><input type="checkbox" data-kbsel="' + esc(it.id) + '"></td>'
      + '<td><div style="font-weight:600">' + esc(it.title)
      + (it.content_len ? '<span class="hint" style="margin-left:6px;font-weight:400">· ' + it.content_len + ' 字</span>' : '')
      + '</div>'
      + '<div class="kb-content" title="点这一行直接编辑">'
      + esc(it.content !== undefined ? it.content : (it.snippet || it.summary || ''))
      + '</div></td>'
      + '<td>' + rangeBadge(it.group_id) + '</td>'
      + '<td>' + (it.category ? '<span class="badge">' + esc(it.category) + '</span>' : '—') + '</td>'
      + '<td>' + sourceBadge(it.source) + '</td>'

    + '<td class="kb-tagcell" title="' + esc(it.tags || '') + '">'
    + '<span class="kb-tagtxt">' + esc(it.tags || '—') + '</span></td>'
      + '<td>' + ageBadge(it.updated_at) + '</td>'
      + '<td><label class="switch"><input type="checkbox" data-toggle="' + esc(it.id) + '"' + (it.enabled ? ' checked' : '') + '><span class="slider"></span></label></td>'
      + '<td class="u-right"><button class="sec mini" data-edit="' + esc(it.id) + '">编辑</button></td>'
      + '</tr>';
  }).join('')))


;
  /* A08：重绘后把还选着的行重新勾上（DOM 只是投影，状态在 S.kbSel）。 */
  $$('#kbRows [data-kbsel]').forEach(function (c) {
    if (S.kbSel[c.getAttribute('data-kbsel')]) { c.checked = true; }
  });
  /* A01：容器只绑一次，之后每次重绘只把处理函数换成最新闭包（不再叠监听）。 */
  kbBindRowEvents();
  updateKbBulkBar();
}


var KB_PREFIX_LABEL = { '番剧': '作品', '来源': '来源', '类型': '类型' };
var KB_TAG_SPLIT = /[/,，、;；|｜\s]+/;
function kbPrefixLabel(p) { return KB_PREFIX_LABEL[p] || p; }
/* 一条知识的 tags -> [[前缀, 值], ...]（没有 <前缀>:<值> 形式的段落直接跳过） */
function kbTagPairs(tags) {
  var out = [];
  String(tags == null ? '' : tags).split(KB_TAG_SPLIT).forEach(function (raw) {
    var t = raw.trim();
    if (!t) { return; }
    var i = t.indexOf(':');
    if (i < 0) { i = t.indexOf('：'); }
    if (i <= 0 || i >= t.length - 1) { return; }
    var p = t.slice(0, i).trim();
    var v = t.slice(i + 1).trim();
    if (p && v) { out.push([p, v]); }
  });
  return out;
}
/* 这条在某个前缀下的值（同一条在一个前缀下可能有多个值：按**第一个**算 —— 卡片点进去用的同一口径） */
function kbTagValueOf(item, prefix) {
  var pairs = kbTagPairs(item && item.tags);
  for (var i = 0; i < pairs.length; i++) {
    if (pairs[i][0] === prefix) { return pairs[i][1]; }
  }
  return '';
}
/* 某（前缀, 值）在**给的那份列表**里有多少条 —— 纯函数（不碰 DOM、不发请求）。
   「去知识库看这条」要判断"这条所在的子分组够不够成组"用它（门 = ≥2 条，同一条里该前缀只算一次）。
   ⚠️ 口径必须和卡片页一致：卡片上的条数是**本类全量**（S.kbAll）里数出来的，不是筛完那份。 */
function kbGroupCountOf(items, prefix, value) {
  if (!prefix || !value) { return 0; }
  var n = 0;
  (items || []).forEach(function (r) {
    if (kbTagValueOf(r, prefix) === value) { n += 1; }
  });
  return n;
}
/* **纯函数**（不碰 DOM、不发请求 —— 回归可以直接喂假数据）：
   返回 null = 保持平铺；否则 { prefix, label, values:[{v,n}], total }。
   category 只用来做"同名前缀优先"这一点微调（番剧分类 -> 番剧: 这个轴）。 */
function kbGroupPlan(items, category) {
  var list = items || [];
  if (list.length < 2) { return null; }
  var vals = {};      // 前缀 -> { 值: 条数 }
  var cov = {};       // 前缀 -> 覆盖到多少条（同一条里同一个前缀只算一次）
  var seen = 0;       // 带 <前缀>:<值> 标签的条目数
  list.forEach(function (it) {
    var pairs = kbTagPairs(it && it.tags);
    if (!pairs.length) { return; }
    seen++;
    var hit = {};                    // 这一条里"某前缀/某值算过了没"——同一条不许重复计数
    pairs.forEach(function (pr) {
      var p = pr[0], v = pr[1];
      if (!vals[p]) { vals[p] = {}; }
      if (!hit[p]) { hit[p] = {}; cov[p] = (cov[p] || 0) + 1; }   // 覆盖：同一条里同一个前缀只算一次
      if (!hit[p][v]) { hit[p][v] = 1; vals[p][v] = (vals[p][v] || 0) + 1; }
    });
  });
  // ② 门：有没有哪个前缀出现 ≥2 个不同的值
  var gate = Object.keys(vals).some(function (p) { return Object.keys(vals[p]).length >= 2; });
  if (!gate) { return null; }
  // ③ 轴
  var cat = String(category == null ? '' : category);
  var best = null;
  Object.keys(vals).forEach(function (p) {
    var vs = vals[p], keys = Object.keys(vs), mx = 0;
    keys.forEach(function (v) { if (vs[v] > mx) { mx = vs[v]; } });
    /* 碎片前缀不当轴：值很多（≥6）却**没有一个 ≥2 条**的分组 —— 那是"一个值一条"，
       点了等于 34 张一条的卡片（番剧梗:会赢的 / 你才是挑战者 … 就是这个形状）。
       ⚠️ 小分类不套这条（只有两三部作品的分类照样要出卡片 —— 用户点名要的就是它）。 */
    if (keys.length >= 6 && mx < 2) { return; }
    var ratio = (cov[p] || 0) / seen;
    if (ratio < 0.5) { return; }                  // 只零星几条挂了这个前缀 -> 不是这一类的子类轴
    var score = ratio + (cat && p === cat ? 0.15 : 0);
    var cand = { prefix: p, label: kbPrefixLabel(p), score: score, ratio: ratio, mx: mx, n: keys.length };
    var better = !best || cand.score > best.score + 1e-9
      || (Math.abs(cand.score - best.score) <= 1e-9
        && (cand.mx > best.mx
          || (cand.mx === best.mx
            && (cand.n > best.n || (cand.n === best.n && cand.prefix < best.prefix)))));
    if (better) { best = cand; }
  });
  if (!best) { return null; }
  var values = Object.keys(vals[best.prefix]).map(function (v) {
    return { v: v, n: vals[best.prefix][v] };
  }).sort(function (a, b) {
    return b.n - a.n || String(a.v).localeCompare(String(b.v));
  });
  return { prefix: best.prefix, label: best.label, values: values, total: seen };
}
/* 该不该显示卡片视图 —— **每次渲染现算**（不是一个布尔状态源）：
   只在"刚进分类、什么筛选都没加、也没点进某张卡"时出现。搜索/快速过滤/大块筛选都让位给条目列表。 */
function kbGroupShows() {
  return !!(S.kbGroupPlan && !S.kbGroupVal && !S.kbGroupFlat
    && !S.kbQuery && !S.kbQuick && !S.kbTag);
}
function renderKbGroups() {
  var box = $('#kbGroupView');
  if (!box) { return; }
  var plan = S.kbGroupPlan;
  var on = kbGroupShows();
  box.style.display = on ? '' : 'none';
  if (!on) { patchHtml($('#kbGroupCards'), ''); return; }
  $('#kbGroupTitle').textContent = '按「' + plan.label + '」分组';
  $('#kbGroupHint').textContent = plan.values.length === 1
    ? ('这个分类目前只有 1 个「' + plan.label + '」—— 以后再加会自动多出一张卡，点卡片看它的条目')
    : ('点一张卡片，只看它名下的条目（共 ' + plan.values.length + ' 个「' + plan.label + '」）');
  $('#kbGroupAll').textContent = '看全部 ' + fmt((S.kbAll || []).length) + ' 条（不分组）';
  patchHtml($('#kbGroupCards'), plan.values.map(function (x) {
    return '<button class="kb-gcard" type="button" data-kbg="' + esc(x.v) + '"'
      + ' title="' + esc(plan.prefix + ': ' + x.v) + '：只看这一组的条目">'
      + '<span class="kb-gcard-name">' + esc(x.v) + '</span>'
      + '<span class="kb-gcard-num"><b>' + fmt(x.n) + '</b>条</span></button>';
  }).join(''))


;
  /* A01：子类卡片也走容器委托 —— 每重绘一次不再叠一层监听（点一次只进一次组）。 */
  bindDelegated($('#kbGroupCards'), 'click', '[data-kbg]', function (ev, b) {
    kbGroupPick(b.getAttribute('data-kbg'));
  });
}
/* 条目列表顶上那条「当前：番剧 / 咒术回战（34 条）」+「看全部（不过滤）」（用户点名要的）。
   只在**真的加了子类筛选**（或明确选了"看全部"）时出现 —— 平铺视图不该多一条无用的条。 */
function renderKbCrumb() {
  var el = $('#kbGroupCrumb');
  if (!el) { return; }
  var plan = S.kbGroupPlan;
  var on = !!(plan && (S.kbGroupVal || S.kbGroupFlat));
  el.style.display = on ? 'flex' : 'none';
  if (!on) { return; }
  patchHtml($('#kbGroupCur'), (S.kbGroupVal
    ? ('当前：<b>' + esc(plan.prefix) + ' / ' + esc(S.kbGroupVal) + '</b>（' + fmt((S.kb || []).length) + ' 条）')
    : ('当前：<b>本类全部</b>（' + fmt((S.kb || []).length) + ' 条）')))

;
  $('#kbGroupCardsBtn').textContent = S.kbGroupVal ? ('← 换' + plan.label) : ('← 按「' + plan.label + '」分组');
  $('#kbGroupFlatBtn').style.display = S.kbGroupVal ? '' : 'none';
}
/* 三块（卡片页 / 条目列表 / 面包屑）的显隐 —— 只有这一个地方管，谁都别在别处手改 display。 */
function renderKbView() {
  var cards = kbGroupShows();
  renderKbGroups();
  renderKbCrumb();
  var hide = cards ? 'none' : '';
  ['#kbFilterBar', '#kbTableSec'].forEach(function (sel) {
    var el = $(sel);
    if (el) { el.style.display = hide; }
  });
  if (cards) {
    $('#kbTagBar').style.display = 'none';
    /* ⚠️ 收起来也要把上一次的按钮清掉：标签云现在按**当前结果**算（task-155），
       留着上一次那排 = 藏着一片过期的数据（隐藏着看不见，但 DOM 查询 / 键盘 tab 都能撞上它）。 */
    patchHtml($('#kbTagBar'), '');
    $('#kbBulkBar').style.display = 'none';
  } else {
    renderKbTags(S.kbData || {});     // 退出卡片视图：那排「大块」筛选按数据重新决定露不露
  }
}
/* 点一张卡片 = 只看这一组（本地筛，零请求）-> 回到条目列表的头上 */
function kbGroupPick(v) {
  S.kbGroupVal = v || '';
  S.kbGroupFlat = false;
  applyKbFilter();
  scrollHostTo(0);            /* D-08：滚动容器是右区 <main>，window.scrollTo 是空操作 */
  scheduleStickHeads();
}
/* 「看全部（不过滤）」：本类的全部条目（不按子类分） */
function kbGroupFlat() {
  S.kbGroupFlat = true;
  S.kbGroupVal = '';
  applyKbFilter();
}
/* 回到卡片页（「← 换作品」/「← 按「作品」」） */
function kbGroupBack() {
  S.kbGroupVal = '';
  S.kbGroupFlat = false;
  applyKbFilter();
}

function kbSelectedIds() { return Object.keys(S.kbSel || {}); }
function updateKbBulkBar() {
  var n = kbSelectedIds().length;
  $('#kbSelCount').textContent = String(n);
  $('#kbBulkBar').style.display = n ? 'flex' : 'none';
  var all = $('#kbSelAll');
  if (all) {
    var rows = $$('#kbRows [data-kbsel]');
    all.checked = rows.length > 0 && n === rows.length;
    all.indeterminate = n > 0 && n < rows.length;
  }
}
function clearKbSelection() {
  S.kbSel = {};
  $$('#kbRows [data-kbsel]').forEach(function (c) { c.checked = false; });
  updateKbBulkBar();
}
/* 批量操作：确认框**直接显示后端给的文案**（单一来源，避免两边不一致） */
async function bulkKb(action) {
  var ids = kbSelectedIds();
  if (!ids.length) return;
  var n = ids.length;
  var label = { delete: '删除', enable: '启用', disable: '停用' }[action] || action;
  var note = (S.kbBulkNotes || {})[action] || '';
  var ok = await confirmDialog({
    title: label + '选中的 ' + n + ' 条知识？',
    body: note ? ('后端说明：' + esc(note)) : '',
    okText: '批量' + label, danger: action === 'delete'
  });
  if (!ok) return;
  send('POST', '/api/kb/bulk', { action: action, ids: ids.map(Number) }).then(function (r) {
    var msg = '批量' + label + '：成功 ' + r.changed + ' 条' + (r.failed && r.failed.length
      ? ('，失败 ' + r.failed.length + ' 条') : '');
    if (action === 'delete' && note) msg += ' —— ' + note;
    afterWrite(msg);
  }).catch(function (e) { toast('批量操作失败：' + e.message, 'bad'); });
}
function findKb(id) {
  for (var i = 0; i < S.kb.length; i++) { if (String(S.kb[i].id) === String(id)) return S.kb[i]; }
  return null;
}
function findMember(id) {
  var list = S.members || [];
  for (var i = 0; i < list.length; i++) { if (String(list[i].id) === String(id)) return list[i]; }
  return null;
}
/* A07 / D-17：行内开关带在途锁 —— 请求期间 disabled，失败把选中状态拨回旧值并说清原因。
   checkbox 用不了 asAction 那套「换文案」，所以手写：disabled + KB_TOGGLING 双保险。 */
function toggleKb(id, enabled, box) {
  id = String(id);
  if (KB_TOGGLING[id]) {
    if (box) { box.checked = !enabled; }   /* 第二次点击作废：UI 回到第一次请求的目标状态 */
    return;
  }
  KB_TOGGLING[id] = true;
  var was = !enabled;                      /* 旧状态 = 这次 change 之前的值 */
  if (box) { box.disabled = true; }
  send('PUT', '/api/kb/' + encodeURIComponent(id), { enabled: enabled }).then(function () {
    delete KB_TOGGLING[id];
    if (box) { box.disabled = false; }
    afterWrite(enabled ? '已启用（立即生效）' : '已停用（不再被检索）');
  }, function (e) {
    delete KB_TOGGLING[id];
    if (box) { box.disabled = false; box.checked = was; }   /* 回滚 UI，别让开关停在没生效的位置 */
    toast('操作失败：' + ((e && e.message) || e || '未知错误'), 'bad');
  });
}
/* opts（可选）：{ label: '群成员' } —— 弹窗标题的语义由**调用方**给。
   🔴 2026-12-06（审计 E-06）：群成员页「编辑/新增成员」复用了这个弹窗，标题却写死成
   「编辑知识 #1538」「新增知识」，里面还摆着一颗红色「删除」—— 数据没错，但用户会以为
   自己在删成员。现在调用方传 label，标题就写「编辑群成员 #1538」。 */
function openKbModal(item, opts) {
  // ⚠️ 列表现在是**摘要模式**（不带正文）—— 点开编辑时补拉一次单条完整内容。
  if (item && item.id && item.content === undefined) {
    var lid = String(item.id);
    if (KB_LOADING[lid]) { return; }          /* A09：同一条的补正文请求不重复发 */
    KB_LOADING[lid] = true;
    kbRowLoading(lid, true);                  /* A09：点击瞬间就给出转圈（不等 406ms 后才有反应） */
    var p = get('/api/kb/' + encodeURIComponent(item.id)).then(function (d) {
      var full = (d && d.item) || item;
      var i = (S.kbAll || []).findIndex(function (x) { return String(x.id) === String(item.id); });
      if (i >= 0) { S.kbAll[i] = Object.assign({}, S.kbAll[i], { content: full.content }); }
      openKbModal(Object.assign({}, item, { content: full.content }), opts);
    }).catch(function (e) { toast('读正文失败：' + ((e && e.message) || e || '未知错误'), 'bad'); });
    return p.then(function () {
      KB_LOADING[lid] = false;
      kbRowLoading(lid, false);               /* 成功=弹窗已经开了；失败=行恢复原样 */
    });
  }
  S.editing = item || null;
  var label = (opts && opts.label) || '知识';
  $('#kbModalTitle').textContent = item ? ('编辑' + label + ' #' + item.id) : ('新增' + label);
  /* 「删除」按钮的 title 也按语义写（原来是写死的「删除这条知识」） */
  var delBtn = $('#kbDelete');
  if (delBtn) { delBtn.title = item ? ('删除这条' + label) : ''; }
  $('#f-category').value = item ? item.category : (S.kbCat || '未分类');
  $('#f-title').value = item ? item.title : '';
  $('#f-content').value = item ? item.content : '';
  /* A10：上一次的字段红字别留到这一次 */
  kbFieldErrClear($('#f-title'));
  kbFieldErrClear($('#f-content'));
  $('#f-title').oninput = function () { kbFieldErrClear($('#f-title')); };
  $('#f-content').oninput = function () { kbFieldErrClear($('#f-content')); kbCountUpdate(); };
  kbCountUpdate();
  $('#f-tags').value = item ? item.tags : '';
  $('#f-group').value = item ? item.group_id : '';
  $('#f-enabled').checked = item ? !!item.enabled : true;
  $('#f-enabled-wrap').style.display = item ? 'flex' : 'none';
  $('#kbDelete').style.display = item ? 'inline-block' : 'none';
  openModal('kbModal');
  setTimeout(function () { $('#f-title').focus(); }, 30);
}
/* 2026-11-17（用户）：内容要标字数，边打字边更新 */
function kbCountUpdate() {
  var el = $('#f-content-count');
  var ta = $('#f-content');
  if (!el || !ta) { return; }
  el.textContent = '（' + String(ta.value || '').length + ' 字）';
}

function closeKbModal() { closeModal('kbModal'); }
/* A10：校验落点统一 —— 红字贴在字段下面（.u-bad + 现成的 .field-err 排版）+ .bad 边框。
   ⚠️ 动态插入，不动 index.html；输入框自己的输入事件负责把红字清掉。 */
function kbFieldErrClear(el) {
  if (!el || !el.parentNode) { return; }
  el.classList.remove('bad');
  var n = el.nextSibling;
  if (n && n.nodeType === 1 && n.classList.contains('kb-err')) { el.parentNode.removeChild(n); }
}
function kbFieldErr(el, msg) {
  if (!el) { return; }
  kbFieldErrClear(el);
  el.classList.add('bad');
  var span = document.createElement('span');
  span.className = 'u-bad field-err kb-err';
  span.textContent = msg;
  if (el.parentNode) { el.parentNode.insertBefore(span, el.nextSibling); }
}
function saveKb() {
  var tEl = $('#f-title'), cEl = $('#f-content');
  kbFieldErrClear(tEl);
  kbFieldErrClear(cEl);
  var payload = {
    category: $('#f-category').value.trim(),
    title: $('#f-title').value.trim(),
    content: $('#f-content').value.trim(),
    tags: $('#f-tags').value.trim(),
    group_id: $('#f-group').value
  };
  var firstBad = null;
  if (!payload.title) { kbFieldErr(tEl, '标题必填'); firstBad = firstBad || tEl; }
  if (!payload.content) { kbFieldErr(cEl, '内容必填'); firstBad = firstBad || cEl; }
  if (firstBad) {
    if (firstBad.focus) { firstBad.focus(); }
    toast('有必填项没填，已在字段旁标出', 'warn');   /* toast 只是补充，主反馈是字段红字 */
    return;
  }
  var btn = $('#kbSave');
  var act = asAction(btn, '保存中…');       /* A22：转圈 + 换文案 + 在途锁 + 一定恢复 */
  if (!act) { return; }
  var p;
  if (S.editing) {
    payload.enabled = $('#f-enabled').checked;
    p = send('PUT', '/api/kb/' + S.editing.id, payload);
  } else {
    p = send('POST', '/api/kb', payload);
  }
  p.then(function () {
    act.end();
    closeKbModal();
    afterWrite(S.editing ? '已保存（立即生效）' : '已新增（立即生效）');
  }, act.fail('保存失败'));
}
async function deleteKb() {
  if (!S.editing) return;
  if (!(await confirmDialog({
    title: '删除这条知识？',
    body: '确定删除「' + esc(S.editing.title) + '」？<br><br>删了机器人就查不到这条了。',
    okText: '删除', danger: true
  }))) return;
  send('DELETE', '/api/kb/' + S.editing.id).then(function () {
    closeKbModal();
    afterWrite('已删除');


    if (S.tab === 'members') loadMembers();
  }).catch(function (e) { toast('删除失败：' + e.message, 'bad'); });
}
