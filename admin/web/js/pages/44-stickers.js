/* ==========================================================================
   pages/44-stickers.js —— 表情库（列表/筛选/卡片）
   来源：原 admin/web/app.js 第 5163-5354 行（共 192 行），按原文件顺序原样切出，逻辑零改动。
   加载顺序见 admin/web/index.html；经典 script（非 ES module / 无构建）。
   ⚠️ 文件头这条 'use strict' 是拆分为多文件后补的：原单文件的 directive 只作用于单个 script，
      拆开后每个文件各声明一次，才能保持与原来一致的严格模式（行为不变）。
   ========================================================================== */
'use strict';

/* ------------------------------------------------------------------ 表情库 */
var ST = { items: [], page: 1, size: 60, editing: null, picked: [], vocab: [], builtin: [], blocks: null };
// 当前看哪一块：**只有两块**（用户要求去掉「全部」—— 一次不加载 514 张图）。
// 默认「小助手自设」：它是当前生效的那块，进页面就该看到它。
var ST_SRC = { block: 'whale' };


/* 🔴 2026-12-06（审计 D-24）：加 **60 秒 TTL**。以前命中就永远不重拉 —— 自己发过的次数、
   新导入的图不会自己出现，除非正好有一次写操作（afterWrite 清缓存）。
   TTL 口径与 core/30-tab.js 的 VIEW_TTL_MS 一致（都是 60 秒）。
   ⚠️ 缓存条目形状 = { at: 毫秒, d: 服务端原始回包 }。**别把它改回裸数据**：
      afterWrite() / 切号 / 建空库那几处都在写 `ST_CACHE = {}`（只清空、不读形状），
      只有这里的两个读口（stCacheData / stCacheFresh）知道形状。 */
var ST_CACHE = {};
var ST_CACHE_TTL_MS = 60000;
/* 本地筛/渲染用：**过期也照样返回上一份**（切标签这类纯本地操作不该因为缓存过期就空一格）。 */
function stCacheData(key) {
  var h = ST_CACHE[key || 'all'];
  return (h && h.d) ? h.d : null;
}
/* 发请求前用：过期/没有 -> null（= 该重拉）。 */
function stCacheFresh(key) {
  var h = ST_CACHE[key || 'all'];
  if (!h || !h.d) { return null; }
  if (Date.now() - (h.at || 0) > ST_CACHE_TTL_MS) { return null; }
  return h.d;
}
function stCachePut(key, d) { ST_CACHE[key || 'all'] = { at: Date.now(), d: d }; }
function loadStickers(reset, force) {
  if (reset) { ST.page = 1; }
  var key = ST_SRC.block || 'all';
  var _hit = force ? null : stCacheFresh(key);
  if (_hit) {
    applyStickerData(_hit);               // 缓存命中（未过期）：直接重渲染，不发请求
    return Promise.resolve();
  }
  var params = new URLSearchParams();
  if (ST_SRC.block) { params.set('source', ST_SRC.block); }   // 分块（task-73）
  params.set('sort', $('#stSort').value || 'count');
  return get('/api/stickers?' + params.toString()).then(function (d) {
    stCachePut(key, d);
    applyStickerData(d);
  }).catch(function (e) {
    patchHtml($('#stGrid'), '<div class="empty">' + esc(e.message) + '</div>');
    stWriteMeta('<span class="u-bad">读取失败</span>');
  });
}
function applyStickerData(d) {
  {
    ST.items = d.items || [];
    ST.vocab = d.vocabulary || [];       // 内置 + 自定义（后端会给全）
    ST.builtin = d.builtin_tags || [];   // 内置的排前面，自定义的用虚线边框区分
    ST.blocks = d.blocks || [];
    renderStickerScope(d);               // 真实归属（私有层 / 共享回落 / 旧按号）
    renderStickerBlocks(d);              // 分块切换按钮 + 「哪块在生效」
    renderStickerStats(d);
    renderStickerFilters(d);
    applyStickerLocalFilter();           // 本地筛（标签/状态/排序）后渲染
  }
}

function applyStickerLocalFilter() {
  /* ⚠️ 缓存条目现在是 {at, d}，**必须走 stCacheData** 取回服务端原始回包
     （直接读 ST_CACHE[...] 会拿到 {at,d} -> items 全是 undefined -> 网格空、"显示 — / — 个"）。 */
  var d = (stCacheData(ST_SRC.block || 'all') || {});
  var tag = $('#stTag').value, en = $('#stEnabled').value, sort = $('#stSort').value || 'count';
  var rows = (d.items || []).slice();
  if (tag) { rows = rows.filter(function (r) { return (r.tags || []).indexOf(tag) >= 0; }); }
  // task-136①：按动/静图筛（本地，零请求）。⚠️ 「动图」判定 = 后缀 .gif

  var kind = $('#stKind') ? $('#stKind').value : '';
  if (kind === 'gif') { rows = rows.filter(function (r) { return stickerExt(r) === 'gif'; }); }
  else if (kind === 'static') { rows = rows.filter(function (r) { return stickerExt(r) !== 'gif'; }); }
  if (en === 'true') { rows = rows.filter(function (r) { return r.enabled; }); }
  else if (en === 'false') { rows = rows.filter(function (r) { return !r.enabled; }); }
  if (sort === 'md5') {
    rows.sort(function (a, b) { return a.md5 < b.md5 ? -1 : 1; });
  } else if (sort === 'tags') {
    rows.sort(function (a, b) {
      var x = (a.tags || [])[0] || 'zzz', y = (b.tags || [])[0] || 'zzz';
      return x === y ? (a.md5 < b.md5 ? -1 : 1) : (x < y ? -1 : 1);
    });
  } else {


    var field = (ST_SRC.block === 'whale') ? 'sent_count' : 'count';
    var asc;
    if (sort === 'count_asc') { asc = true; }
    else if (sort === 'count_desc') { asc = false; }
    else { asc = (ST_SRC.block === 'whale'); }      // 默认方向：自设升序(0次在前)、群友降序
    rows.sort(function (a, b) {
      var x = Number(a[field]) || 0, y = Number(b[field]) || 0;
      if (x === y) { return a.md5 < b.md5 ? -1 : 1; }   // 同分按 md5，顺序稳定不乱跳
      return asc ? (x - y) : (y - x);
    });
  }
  ST.filtered = rows;
  // task-136：本地筛选后**元信息也要跟着变** —— 否则筛出 4 张、那行还写「显示 199 / 199 个」（数字自相矛盾）
  // 🔴 2026-12-06（审计 D-23）：#stMeta **只有这一个写入者**（原来 renderStickerStats 也 patchHtml 一遍，

  var filtering = !!(tag || kind || en);
  var all = (d.items || []).length;
  stWriteMeta((d.note ? (esc(d.note) + ' · ') : '')
    + (filtering ? ('筛选出 ' + fmt(rows.length) + ' / ' + fmt(all) + ' 个（这一类共 ' + fmt(all) + ' 张）')
                 /* 🔴 2026-12-06（审计 E-03）：这里原来用服务端 d.count（全部命中数），
                    而网格只渲染 ST.page*ST.size 张 —— 标题写「显示 176 / 176 个」、网格只有 60 张、
                    旁边按钮却写「还有 116 个」，三个数字互相矛盾。改成**当前真的渲染了几张**。 */
                 : ('显示 ' + fmt(rows.length) + ' / ' + fmt(d.total) + ' 个'))
    + (d.tag_filter ? (' · 情绪「' + esc(d.tag_filter) + '」') : ''));
  renderStickerGrid();
}
/* #stMeta 的唯一写入口（D-23）。⚠️ 用 patchHtml 而不是 textContent：
   内容没变就不碰 DOM（原来 textContent 每次都写，等于每拍都把那一行的文本换掉）。 */
function stWriteMeta(innerHtml) {
  patchHtml($('#stMeta'), innerHtml == null ? '' : String(innerHtml));
}
function renderStickerStats(d) {
  var scope = ' · ' + (ST_BLOCK_LABEL[ST_SRC.block] || ST_SRC.block);
  patchHtml($('#stStats'),
    '<div class="card accent"><div class="k">表情总数' + esc(scope) + '</div><div class="v">' + fmt(d.total)
      + '</div><div class="s">盘上有图 ' + fmt(d.with_image) + ' 张'
      + (d.grand_total != null && d.grand_total !== d.total ? '（全部 ' + fmt(d.grand_total) + ' 张）' : '')
      + '</div></div>'
    + '<div class="card accent2"><div class="k">启用中</div><div class="v">' + fmt(d.enabled_count)
      + '</div><div class="s">停用的机器人不会用</div></div>'
    + moodCard(d));
  applyStickerSortForBlock(d);
  /* ⚠️ #stMeta 已删：唯一写入者是 applyStickerLocalFilter（见上面的 stWriteMeta） */
}
function renderStickerFilters(d) {
  var cur = $('#stTag').value;
  var agg = {};
  (d.tags || []).forEach(function (t) { agg[t.tag] = t.stickers; });
  patchHtml($('#stTag'), ('<option value="">全部情绪</option>' + (d.vocabulary || []).map(function (t) {
    return '<option value="' + esc(t) + '">' + esc(t) + (agg[t] ? ('（' + agg[t] + '）') : '') + '</option>';
  }).join('')))

;
  if (cur) $('#stTag').value = cur;
}

function stickerExt(s) {
  var m = /\.([a-z0-9]+)\s*$/i.exec(String((s && s.file) || ''));
  return m ? m[1].toLowerCase() : '';
}
function stickerFmtBadge(s) {
  var ext = stickerExt(s);
  if (!ext) { return ''; }
  var isGif = (ext === 'gif');
  return '<span class="st-fmt' + (isGif ? ' gif' : '') + '" title="'
    + (isGif ? '动图（GIF，会动）' : '静态图（' + ext.toUpperCase() + '）') + '">'
    + (isGif ? 'GIF 动图' : ext.toUpperCase()) + '</span>';
}

function stickerCard(s) {
  // ⚠️ img 必须给 width/height（否则 300 张图陆续加载会把布局顶得一直跳）；
  //    loading=lazy 让屏外的图别急着下；CSS 里 aspect-ratio:1/1 保证卡片一样高。
  var isGif = stickerExt(s) === 'gif';
  var img = s.has_image
    ? '<img src="' + esc(s.url) + '" width="300" height="300" loading="lazy" decoding="async"'
      + (isGif ? ' data-gifreplay="1" title="点一下重播动画（GIF 只播一次）" class="u-pointer"' : '')
      + ' alt="' + esc(s.desc || ('表情 ' + s.md5.slice(0, 6))) + '">'
    : '<div class="empty" style="aspect-ratio:1/1;display:flex;align-items:center;justify-content:center">图不在盘上</div>';
  return '<div class="st-card">' + stickerSrcBadge(s) + stickerFmtBadge(s) + img
    // ⚠️ 两个字段含义不同，不能混用：count = 群里大家一起发的次数；
    //    sent_count = **小助手自己**发过几次（发出成功才计，agent-c-tools 写的字段）
    + '<div class="st-count">' + (s.source === 'whale'
        ? (Number(s.sent_count) > 0 ? (stWhaleLabel() + '发过 ' + fmt(s.sent_count) + ' 次') : '还没发过')
        : ('群里发过 ' + fmt(s.count) + ' 次')) + '</div>'
    + '<div class="st-tags" data-stedit="' + esc(s.md5) + '" title="点这里改标签 / 描述">'
    + (s.tags.length ? s.tags.map(function (t) {
        return '<span class="badge s mini">' + esc(t) + '</span>';
      }).join('') : '<span class="badge warn mini">没标签</span>')
    + '</div>'
    + '<div class="st-desc">' + esc(s.desc || '（没有描述）') + '</div>'
    + '<div class="st-foot">'
    + '<label class="switch" title="启用/停用"><input type="checkbox" data-sten="' + esc(s.md5) + '"'
      + (s.enabled ? ' checked' : '') + '><span class="slider"></span></label>'
    + '<button class="mini" data-stedit2="' + esc(s.md5) + '" title="改标签和描述">编辑</button>'
    + '<button class="danger mini" data-stdel="' + esc(s.md5) + '" title="删除这张表情">删除</button>'
    + '</div></div>';
}
function renderStickerGrid() {
  if (!(ST.filtered || ST.items).length) {
    patchHtml($('#stGrid'), '<div class="empty">没有符合条件的表情</div>');
    $('#stMore').style.display = 'none';
    return;
  }
  var rows = ST.filtered || ST.items;          // 本地筛过的（没筛就是全部）
  var show = rows.slice(0, ST.page * ST.size);
  patchHtml($('#stGrid'), show.map(stickerCard).join(''));
  var left = rows.length - show.length;
  $('#stMore').style.display = left > 0 ? '' : 'none';
  $('#stMore').textContent = '加载更多（还有 ' + left + ' 个）';

  var grid = $('#stGrid');
  // task-136②：点动图 -> 重新加载一次（从头再播一遍）
  bindDelegated(grid, 'click', 'img[data-gifreplay]', function (ev, im) {
    ev.stopPropagation();                         // 别触发整行的其它点击
    var base = String(im.getAttribute('src') || '').split('?')[0];
    im.setAttribute('src', base + '?replay=' + Date.now());
  });
  bindDelegated(grid, 'click', '[data-stedit], [data-stedit2]', function (ev, el) {
    openStickerModal(el.getAttribute('data-stedit') || el.getAttribute('data-stedit2'));
  });
  bindDelegated(grid, 'click', '[data-stdel]', function (ev, el) {
    deleteSticker(el.getAttribute('data-stdel'));
  });
  bindDelegated(grid, 'change', '[data-sten]', function (ev, el) {
    var md5 = el.getAttribute('data-sten');
    /* 请求期间锁住这颗开关 —— 连点会发两次 PUT，且失败时的回滚会和用户的第二次点击打架。
       ⚠️ 这里保留裸 disabled（不是 btn，不能用 busy()/asAction：那会把 input 的 innerHTML 换掉）。 */
    el.disabled = true;
    send('PUT', '/api/stickers/' + encodeURIComponent(md5), { enabled: el.checked }).then(function () {
      afterWrite(el.checked ? '已启用这个表情' : '已停用这个表情（机器人不会再用它）');
    }).catch(function (e) {
      toast('操作失败：' + e.message, 'bad');
      loadStickers(false, true);
    }).then(function () { el.disabled = false; }, function () { el.disabled = false; });
  });
}
