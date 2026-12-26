/* ==========================================================================
   pages/50-usage-detail.js —— 用量明细（含筛选/按块聚合/表情块）
   来源：原 admin/web/app.js 第 6174-6488 行（共 315 行），按原文件顺序原样切出，逻辑零改动。
   加载顺序见 admin/web/index.html；经典 script（非 ES module / 无构建）。
   ⚠️ 文件头这条 'use strict' 是拆分为多文件后补的：原单文件的 directive 只作用于单个 script，
      拆开后每个文件各声明一次，才能保持与原来一致的严格模式（行为不变）。
   ========================================================================== */
'use strict';

/* ------------------------------------------------------------------ 用量明细（task-67）
   用户要的是「哪一次用了哪家、烧了多少 token」。数据来自 a-store 的 usage 表
   （provider 列是后加的 -> **老记录是空串，显示「—」**，不是 None/空白）。 */
// 用量明细：**一次拉一窗（500 条）放内存**，之后筛选/翻页都在本地做（0 请求）。

var UD = { page: 1, size: 50, total: 0, all: [], data: null, window: 500 };
/* 2026-11-30：这次调用用了多久（毫秒）。0/空 = 老记录没记过 -> 显示「—」。
   失败行也有值（超时等到死那种要看得见）。 */
function udMs(ms) {
  var n = Number(ms) || 0;
  if (n <= 0) { return ""; }
  if (n < 1000) { return Math.round(n) + " ms"; }
  if (n < 60000) { return (n / 1000).toFixed(1) + " s"; }
  return Math.floor(n / 60000) + " 分 " + Math.round((n % 60000) / 1000) + " 秒";
}
function udTime(ts) {
  var d = new Date((ts || 0) * 1000);
  function p(n) { return ('0' + n).slice(-2); }
  return d.getFullYear() + '-' + p(d.getMonth() + 1) + '-' + p(d.getDate()) + ' '
    + p(d.getHours()) + ':' + p(d.getMinutes()) + ':' + p(d.getSeconds());
}
function loadUsageDetail(reset, force) {
  if (reset) { UD.page = 1; }
  // 内存里有就直接本地筛（0 请求）；force = 手动刷新/写操作后
  if (!force && UD.all.length) { applyUsageFilter(false); return Promise.resolve(); }
  var q = new URLSearchParams();
  q.set('limit', String(UD.window));       // ⚠️ 一次拉一窗，别每改一个筛选就重发
  q.set('offset', '0');

  //    「刷新」点了之后**根本没发请求**（toast 显示了、数据是缓存里的）。force 时加时间戳破缓存。
  if (force) { q.set('_', String(Date.now())); }
  return get('/api/usage/detail?' + q.toString()).then(function (d) {
    if (!d.available) {
      patchHtml($('#udRows'), '<tr><td colspan="10" class="empty">' + esc(d.hint || '明细不可用') + '</td></tr>');
      $('#udMeta').textContent = '';
      $('#udMore').style.display = 'none';
      return;
    }
    UD.all = d.items || [];
    UD.data = d;
    fillUsageFacets(d);
    applyUsageFilter(reset);
  }).catch(function (e) {
    patchHtml($('#udRows'), '<tr><td colspan="10" class="empty">' + esc(e.message) + '</td></tr>');
  });
}
/* 本地筛选 + 本地翻页（厂家/模型/用途/结果）—— **零请求** */
function applyUsageFilter(reset) {
  if (reset) { UD.page = 1; }
  var p = $('#udProvider').value, m = $('#udModel').value;
  var k = $('#udKind').value, ok = $('#udOk').value;
  var rows = UD.all.slice();
  if (p) { rows = rows.filter(function (r) { return (r.provider || '') === p; }); }
  if (m) { rows = rows.filter(function (r) { return (r.model || '') === m; }); }
  if (k) { rows = rows.filter(function (r) { return (r.kind || '') === k; }); }
  if (ok === 'true') { rows = rows.filter(function (r) { return r.ok !== false; }); }
  else if (ok === 'false') { rows = rows.filter(function (r) { return r.ok === false; }); }
  var shown = rows.slice(0, UD.page * UD.size);
  UD.total = rows.length;
  renderUsageDetail({
    items: shown, total: rows.length,
    by_provider: (UD.data || {}).by_provider || [],
    by_model: (UD.data || {}).by_model || [],
    windowed: UD.all.length
  });
}
function fillUsageFacets(d) {
  var pv = $('#udProvider'), keepP = pv.value;
  patchHtml(pv, ('<option value="">全部厂家</option>' + (d.providers || []).map(function (p) {
    return '<option value="' + (p === '（未记录）' ? '' : esc(p)) + '">'
      + esc(p === '（未记录）' ? '— 未记录（老数据）' : p) + '</option>';
  }).join('')))


;
  pv.value = keepP;
  var mv = $('#udModel'), keepM = mv.value;
  patchHtml(mv, '<option value="">全部模型</option>' + (d.models || []).map(function (m) {
    return '<option value="' + esc(m) + '">' + esc(m || '（空）') + '</option>';
  }).join(''))

;
  mv.value = keepM;
  var kv = $('#udKind'), keepK = kv.value;

  var _seen = {}, kinds = [];
  function _addKind(k) {
    k = String(k || '').trim();
    if (!k || k === 'vision' || _seen[k]) { return; }
    _seen[k] = 1; kinds.push(k);
  }
  ((S.usage || {}).by_kind || []).forEach(function (k) { _addKind(k && k.kind); });
  (UD.all || []).forEach(function (r) { _addKind(r && r.kind); });
  var _order = { kbplan: 1, toolplan: 2, reply: 3, memory_close: 4, memory_judge: 4,
                 summary: 5, digest: 6, search: 7, search_probe: 8, summarize: 9, probe: 10 };
  kinds.sort(function (a, b) { return (_order[a] || 99) - (_order[b] || 99); });
  if (kinds.length) {
    patchHtml(kv, '<option value="">全部用途</option>' + kinds.map(function (k) {
      var _lbl = llmKindLabel(k) + '（' + k + '）';
      return '<option value="' + esc(k) + '" title="' + esc(llmKindDesc(k)) + '">' + esc(_lbl) + '</option>';
    }).join(''))


;
    kv.value = keepK;
  }
}
function renderUsageDetail(d) {
  var items = d.items || [];
  if (!items.length) {
    patchHtml($('#udRows'), '<tr><td colspan="10" class="empty">没有符合条件的用量记录</td></tr>');
  } else {
    patchHtml($('#udRows'), (items.map(function (r) {
      // task-70：区分成功/失败（后端已把 ok/error 规范化）。老记录没有这俩字段 ->
      // 按成功算（老代码只在成功时记账），不会把历史数据误标成失败。
      var isFail = r.ok === false;
      // tokens_known=false = 这次没拿到 resp（超时/连不上），**用量未知** ——
      // 显示「未知」而不是 0：0 会让人以为"没花钱"，其实是"不知道花了多少"。
      var tokUnknown = r.tokens_known === false;
      var tok = function (v) {
        return tokUnknown
          ? '<span class="ud-unknown" title="这次没拿到 resp（超时/连不上），用了多少 token 无从得知">未知</span>'
          : fmt(v);
      };
      // ⚠️ 用户的困惑：「明明额度花了，为什么说失败？」——
      //    这是两件事：**钱花了**（token 已消耗）vs **没拿到回复**（结果就是失败）。

      var statusCell = isFail
        ? '<span class="badge bad mini">✗ 失败</span>'
          + '<div class="ud-note">没拿到回复 · token 已消耗</div>'
          + (r.error ? '<div class="ud-err" title="' + esc(r.error) + '">' + esc(r.error) + '</div>' : '')
        : '<span class="badge ok mini">✓ 成功</span>';
      // ⚠️ 老记录 provider 为空 -> 显示「—」（不是空白、不是 None）
      // 🔴 2026-10-04：老格式的 provider 会带「｜模型」尾巴（钉住单家那条路），而**模型列已经单独有值**
      //    -> 两列摆一起看着"厂家和模型对不上"。厂家列只取「｜」之前那段，全量放 title 里悬停可见。
      var provFull = String(r.provider || '');
      var provTxt = provFull.split('｜')[0];
      var prov = provTxt
        ? '<span title="' + esc(provFull) + '">' + esc(provTxt) + '</span>'
        : '<span class="badge mini" title="这条是加 provider 字段之前记录的">—</span>';
      /* 🔴 2026-10-05（用户）：**点这一行**就看到那次调用的内容（不跳页面、不是只有小按钮）——
         有 request_id 的行才可点（老记录没记 id -> 保持普通行，不装能点）。 */
      var _ctx = r.request_id || '';
      return '<tr class="' + (isFail ? 'ud-fail' : '') + (_ctx ? ' ud-ctx' : '') + '"'
        + (_ctx ? (' data-ctx="' + esc(_ctx) + '" title="点这行看这次调用的完整上下文（' + esc(r.kind || '') + '）"') : '') + '>'
        + '<td style="font-variant-numeric:tabular-nums">' + esc(udTime(r.ts)) + '</td>'
        + '<td>' + statusCell + '</td>'
        + '<td>' + prov + '</td>'
        + '<td class="mono u-fs-xs">' + esc(r.model || '—') + '</td>'
        + '<td class="u-right">' + tok(r.prompt_tokens) + '</td>'
        + '<td class="u-right">' + tok(r.completion_tokens) + '</td>'
        + '<td class="u-right"><b>' + tok(r.total_tokens) + '</b></td>'
        + '<td style="text-align:right;font-variant-numeric:tabular-nums">'
        + (udMs(r.elapsed_ms)
          ? '<span title="这次调用从发出到收完用了多久（失败也算）">' + esc(udMs(r.elapsed_ms)) + '</span>'
          : '<span class="badge mini" title="这条是加耗时字段之前记录的（老数据没记过）">—</span>')
        + '</td>'
        + '<td>' + (r.kind
          ? '<span class="badge mini" title="' + esc(llmKindDesc(r.kind)) + '">' + esc(llmKindLabel(r.kind)) + '</span>'
            + ' <span class="mono u-muted">' + esc(r.kind) + '</span>'
          : '—') + '</td>'
        + '<td>' + rangeBadge(r.group_id) + '</td>'
        + '</tr>';
    }).join('')))


;
  }
  var shown = items.length;
  var more = shown < UD.total;
  $('#udMore').style.display = more ? '' : 'none';
  $('#udMore').textContent = '加载更多（还有 ' + fmt(UD.total - shown) + ' 条）';
  /* 审计 D-23：这个标题以前被写两次（textContent 一次、下一行 innerHTML += 又一次）——
     patchHtml 之外的第二次写入会打乱记账，也容易被别的渲染插在中间（拼出半句）。
     ⭐ 现在：先把整句拼完，**只写一次** textContent（不解析 HTML，名字里的 <>& 也安全）。 */
  var meta = '（共 ' + fmt(UD.total) + ' 条，已显示 ' + fmt(shown) + ' 条）';
  var bp = d.by_provider || [];
  if (bp.length) {
    // 这是**区间**的按厂家汇总（不随下面的筛选变），所以标清楚是"区间"
    meta += ' · 区间按厂家：' + bp.slice(0, 4).map(function (x) {
      var name = x.provider && x.provider !== 'unknown' ? x.provider : '未记录';
      return name + ' ' + fmt(x.total_tokens);
    }).join(' / ');
  }
  $('#udMeta').textContent = meta;
}


var ST_BLOCK_LABEL = { whale: '本号自设', group: '群友表情' };

// 2026-10-17：块名跟随当前账号（写死「小助手自设」在换号后像别人的库）
function stWhaleLabel() {
  try { return ((S && S.botName) || '本号') + '自设'; } catch (e) { return '本号自设'; }
}
function renderStickerBlocks(d) {
  var cur = ST_SRC.block || '';
  var blocks = {};
  (d.blocks || []).forEach(function (b) { blocks[b.source] = b; });
  if (ST_SRC.block !== 'whale' && ST_SRC.block !== 'group') { ST_SRC.block = 'whale'; }
  var list = [
    { id: 'whale', label: '🤖 ' + stWhaleLabel(), n: (blocks.whale || {}).total || 0 },
    { id: 'group', label: '👥 ' + ST_BLOCK_LABEL.group, n: (blocks.group || {}).total || 0 }
  ];
  patchHtml($('#stBlocks'), (list.map(function (x) {
    return '<button class="range-btn' + (cur === x.id ? ' active' : '') + '" data-stblock="' + x.id + '">'
      + x.label + (x.n == null ? '' : '（' + fmt(x.n) + '）') + '</button>';
  }).join('')))


;

  var act = d.active_block === 'group' ? 'group' : 'whale';
  var otherKey = act === 'whale' ? 'group' : 'whale';
  var otherN = (blocks[otherKey] || {}).total || 0;
  patchHtml($('#stActiveHint'), ('机器人当前<b>只发 ' + esc(ST_BLOCK_LABEL[act]) + '</b>'
    + (otherN ? '（另有 ' + fmt(otherN) + ' 张' + esc(ST_BLOCK_LABEL[otherKey]) + '，<b>不参与发送</b>）' : '')
    + (d.prefer_whale === false ? ' ⚠️ prefer_whale=false（配置改过）' : '')))

;
}

function renderStickerScope(d) {
  var el = $('#stScope');
  if (!el) return;
  var imp = $('#stImportShared'), rst = $('#stResetLib'), boot = $('#stInitScope');
  var s = (d && d.scope) || {};
  var src = String(s.source || '');
  var who = s.display_name || s.account_id || '';
  var n = (s.image_files != null) ? fmt(s.image_files) : '—';
  var h = '';
  if (!s.scoped) {
    h = '表情库归属：<b>共享表情库</b>'
      + '（当前没有账号上下文；不会写本号目录）';
  } else if (s.private) {

    // 自动导入本号私有层，这里的归属必须写清「已从旧库导入 N 张」，不能只说「本号专属」。
    var legacyNote = s.legacy_imported
      ? '（已从旧库导入 ' + fmt(s.legacy_imported_files != null ? s.legacy_imported_files : (s.imported_files != null ? s.imported_files : s.image_files)) + ' 张）'
      : '';
    h = '表情库归属：<b>本号专属' + legacyNote + '</b>（' + esc(who || s.account_id) + '）'
      + ' · <span class="mono">' + esc(s.path || '') + '</span>'
      + ' · 库里 <b>' + n + '</b> 张';
    if (s.empty) {
      h += ' · <b>当前是空库</b>（需要共享库内容就点「从共享库导入」）';
    }
    if (s.bootstrap_at) {
      if (s.legacy_imported) {
        // 新语义：首次访问自动从旧项目共享库导入（source=legacy）
        h += '<br>已从旧项目共享库导入一次（自动） · ' + esc(s.bootstrap_at);
      } else if (Number(s.bootstrap_files) > 0) {
        // 旧版建库记录：当时确实从共享库复制过（如实显示，不篡改历史）
        h += '<br>建库记录：从共享库复制 ' + fmt(s.bootstrap_files) + ' 个文件 · '
          + esc(s.bootstrap_at);
      } else {
        h += '<br>空库创建于 ' + esc(s.bootstrap_at);
      }
    }
    if (s.imported_at) {
      h += '<br>' + (s.legacy_imported ? '首次继承导入' : '上次从共享库导入')
        + '：<b>' + fmt(s.imported_files) + '</b> 个文件'
        + (s.imported_entries != null ? '（新增 ' + fmt(s.imported_entries) + ' 条索引）' : '')
        + ' · ' + esc(s.imported_at);
    }
    if (s.reset_at) {
      h += '<br>上次清空重建：' + esc(s.reset_at)
        + (s.reset_removed != null ? '（移除 ' + fmt(s.reset_removed) + ' 项）' : '');
    }
    if (s.error) {
      h += '<br><span class="u-warn">上次操作失败：' + esc(s.error) + '</span>';
    }
  } else if (src === 'legacy_account') {
    h = '表情库归属：<b>本号旧目录（迁移期）</b>（' + esc(who || s.account_id) + '）'
      + ' · <span class="mono">' + esc(s.path || '') + '</span>'
      + '<br>这是旧项目里的按号目录（只读来源）；要迁到本号私有层，请点「从共享库导入」'
      + '（复制共享库）或「清空重建」（重建为空库）。';
  } else if (src === 'external') {
    h = '表情库归属：<b>自定义目录</b>（web.stickers_dir）'
      + ' · <span class="mono">' + esc(s.path || '') + '</span>'
      + '<br>自定义目录不走本号私有库，导入/清空按钮已隐藏（避免改错目录）。';
  } else {
    h = '⚠️ 表情库归属：<b>读的是旧项目共享库（建议导入）</b>'
      + ' · <span class="mono">' + esc(s.path || '') + '</span>'
      + '<br>当前正在读旧项目共享目录（未复制到本号，增删会动到共享库）。'
      + '点「从共享库导入」把图片和索引复制到本号目录后，就能独立增删。';
    if (s.error) {
      h += '<br><span class="u-warn">上次操作失败：' + esc(s.error) + '</span>';
    }
  }
  patchHtml(el, h);
  // 2026-10-17 修：innerHTML 会清掉 #stScope 里的按钮（按钮原本在容器内），
  // 之后对已脱离 DOM 的元素设 display 无效 → 按钮永远不显示。
  // 这里把捕获到的原按钮重新挂回容器，再按 scope 决定显隐。
  if (imp) el.appendChild(imp);
  if (rst) el.appendChild(rst);
  if (boot) el.appendChild(boot);
  if (imp) imp.style.display = s.can_import_shared ? '' : 'none';
  if (rst) rst.style.display = s.can_reset ? '' : 'none';
  if (boot) boot.style.display = s.needs_bootstrap ? '' : 'none';
}

function stickerSrcBadge(s) {
  var w = s.source === 'whale';
  return '<span class="st-src ' + (w ? 'whale' : 'group') + '" title="'
    + (w ? (stWhaleLabel() + '（图在 stickers/whale/）') : '群友表情（图在 stickers/）') + '">'
    + (w ? '自设' : '群友') + '</span>';
}


function moodCard(d) {
  var top = (d.tags || []).slice(0, 3);
  if (d.counts_meaningful === false) {
    var byCount = (d.tags || []).slice().sort(function (a, b) {
      return (b.stickers || 0) - (a.stickers || 0);
    }).slice(0, 3);
    return '<div class="card think"><div class="k">情绪分布（按张数）</div>'
      + '<div class="v" style="font-size:16px">'
      + (byCount.length ? byCount.map(function (t) { return esc(t.tag); }).join(' · ') : '—') + '</div>'
      + '<div class="s">' + (byCount.length
        ? byCount.map(function (t) { return fmt(t.stickers) + ' 张'; }).join(' / ')
        : '还没有标签数据')
      + '（这批还没被发过，所以看张数）</div></div>';
  }
  return '<div class="card think"><div class="k">最常用的情绪（按发送次数）</div>'
    + '<div class="v" style="font-size:16px">'
    + (top.length ? top.map(function (t) { return esc(t.tag); }).join(' · ') : '—') + '</div>'
    + '<div class="s">' + (top.length ? top.map(function (t) { return fmt(t.sends) + ' 次'; }).join(' / ')
                                  : '还没有标签数据') + '</div></div>';
}

function applyStickerSortForBlock(d) {
  var sel = $('#stSort');
  if (!sel) { return; }

  // ⚠️ 两个方向项也一起改文案，用户一眼能看出「正序/倒序」在这块是什么意思。
  var whale = ST_SRC.block === 'whale';
  function setOpt(v, text) {
    for (var i = 0; i < sel.options.length; i++) {
      if (sel.options[i].value === v) { sel.options[i].textContent = text; return; }
    }
  }
  setOpt('count', whale ? '按发送次数（默认：没用过的在前）' : '按次数（默认：发得多的在前）');
  setOpt('count_asc', whale ? '按发送次数 ↑（没用过的在前）' : '按群里次数 ↑（发得少的在前）');
  setOpt('count_desc', whale ? '按发送次数 ↓（发得多的在前）' : '按群里次数 ↓（发得多的在前）');
}

/* 表情分块按钮：从「每次重绘 addEventListener」改成**容器委托**（审计 A01）——
   renderStickerBlocks 每重绘一次就多叠一层监听，点一下会发 N 次 loadStickers。
   容器只绑这一次，重绘只替换处理函数。 */
/* 2026-12-07（技术债 TD）：注册从加载时搬到 boot.js 的 bindUsageDetail()。 */
function bindUsageDetail() {
  bindDelegated($('#stBlocks'), 'click', '[data-stblock]', function (ev, b) {
    ST_SRC.block = b.getAttribute('data-stblock');
    loadStickers(true);
  });
}
