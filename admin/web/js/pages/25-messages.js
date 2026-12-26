/* ==========================================================================
   pages/25-messages.js —— 最近消息（含消息 XML/kind 渲染辅助）
   来源：原 admin/web/app.js 第 3246-3332 行（共 87 行），按原文件顺序原样切出，逻辑零改动。
   加载顺序见 admin/web/index.html；经典 script（非 ES module / 无构建）。
   ⚠️ 文件头这条 'use strict' 是拆分为多文件后补的：原单文件的 directive 只作用于单个 script，
      拆开后每个文件各声明一次，才能保持与原来一致的严格模式（行为不变）。
   ========================================================================== */
'use strict';

/* ------------------------------------------------------------------ 最近消息 */

var MSG_KINDS = {
  text:   { icon: '',  name: '文本' },
  image:  { icon: '🖼', name: '图片' },
  emoji:  { icon: '😀', name: '表情' },
  voice:  { icon: '🎤', name: '语音' },
  video:  { icon: '🎬', name: '视频' },
  file:   { icon: '📄', name: '文件' },
  link:   { icon: '🔗', name: '链接' },
  card:   { icon: '🧩', name: '卡片' },
  quote:  { icon: '❝', name: '引用' },
  system: { icon: '⚙', name: '系统' },
  other:  { icon: '•', name: '其他' }
};
function msgKindMeta(kind) {
  return MSG_KINDS[kind] || MSG_KINDS.other;
}
function msgText(m) {
  if (!m) { return ''; }
  return (m.text !== undefined && m.text !== null) ? String(m.text) : String(m.content || '');
}
/* 只给「原始内容和展示文本不一样」的消息出「查看原文」：
   纯文本 raw === text，没必要多一行；XML 媒体消息 raw 是整段 XML，折叠起来。 */
function msgRawHtml(m) {
  var raw = (m && m.content_raw !== undefined) ? m.content_raw : (m && m.content);
  if (raw === undefined || raw === null) { return ''; }
  raw = String(raw);
  if (!raw || raw === msgText(m)) { return ''; }
  if (!m || !m.kind || m.kind === 'text') { return ''; }
  /* 审计 B-L12：原始 XML / 长文本会撑成一大块 —— 统一挂 clip-box 类
     （截断盒样式由 CSS 负责，这里绝不写内联 max-height）。 */
  return '<details class="msg-raw"><summary>查看原文</summary><pre class="clip-box">' + esc(raw) + '</pre></details>';
}

function msgImgHtml(m) {
  var ref = String((m && m.media_ref) || '');
  if (!ref) { return ''; }
  var src = '/api/media?ref=' + encodeURIComponent(ref);
  /* 2026-12-07：点图**在当前页放大**（弹窗里看，Esc/×/点背景关闭），不再 target=_blank 跳走。
     用 <button> 而不是 <a>：它只是打开一个浮层，不是导航 —— 读屏与键盘语义才对。 */
  return '<span class="msg-img-box">'
    + '<button type="button" class="msg-img-link" data-img="' + esc(src) + '"'
    + ' data-img-title="图片消息 · ' + esc(String(ref).slice(0, 8)) + '…"'
    + ' title="点开在当前页放大（Esc 关闭）">'
    + '<img class="msg-img" src="' + esc(src) + '" alt="图片消息" loading="lazy" decoding="async">'
    + '</button>'
    + '<span class="msg-img-err">这张图本机缓存里没有（可以展开「查看原文」看原始 XML）</span>'
    + '</span>';
}
function msgBodyHtml(m) {
  var kind = (m && m.kind) || 'text';
  var meta = msgKindMeta(kind);
  var tip = msgText(m) || '（空）';
  var badge = kind === 'text' ? ''
    : '<span class="msg-kind k-' + esc(kind) + '" title="' + esc(meta.name) + '">'
      + meta.icon + '</span>';
  var img = (kind === 'image') ? msgImgHtml(m) : '';
  return '<div class="body msg-body k-' + esc(kind) + '">' + badge
    + img
    + '<span class="msg-text' + (img ? ' msg-text-with-img' : '') + '">' + esc(tip) + '</span>'
    + msgRawHtml(m) + '</div>';
}
/* 打开图片查看器（当前页放大）。
   ⚠️ 仍然走统一弹窗（openModal）：背景滚动锁、Esc 只关栈顶、焦点归还、栈计数全部白送；
      别自己写一套 fixed 覆盖层 —— 那套逻辑我们已经有了。 */
function openMsgImage(src, title) {
  var img = $('#imgViewerImg'), link = $('#imgViewerOpen'), t = $('#imgViewerTitle');
  if (!img) { if (src) { window.open(src, '_blank', 'noopener'); } return; }   /* DOM 丢了才退回新标签 */
  img.src = src;
  if (link) { link.setAttribute('href', src); }
  if (t) { t.textContent = title || '图片'; }
  openModal('imgViewer');
}
/* 图片加载失败的回退：error 不冒泡 -> 必须在捕获阶段接。由 boot.js 的 bootBind 调一次。 */
function bindMessagesEvents() {
  var host = $('#msgList');
  if (!host || host.__msgImgBound) { return; }
  host.__msgImgBound = 1;
  host.addEventListener('error', function (ev) {
    var t = ev.target;
    if (!t || t.tagName !== 'IMG' || !t.classList.contains('msg-img')) { return; }
    var box = t.closest ? t.closest('.msg-img-box') : null;
    if (box) { box.classList.add('is-bad'); }
  }, true);
  /* 点图 -> 当前页放大（列表每次重绘只换卡片，容器不变，所以委托一次就够） */
  bindDelegated(host, 'click', '[data-img]', function (ev, b) {
    ev.preventDefault();
    openMsgImage(b.getAttribute('data-img'), b.getAttribute('data-img-title'));
  });
  /* 关闭三件套：× / 点图片外的暗底 / （Esc 由全局 closeTopModal 负责） */
  if ($('#imgViewerClose')) {
    $('#imgViewerClose').addEventListener('click', function () { closeModal('imgViewer'); });
  }
  if ($('#imgViewer')) {
    $('#imgViewer').addEventListener('click', function (ev) {
      /* 点**图片本身**不关（方便看细节）；点暗底 / 工具条以外的任何地方都关。
         工具条自己的按钮各有关闭逻辑，这里不抢。 */
      if (ev.target && ev.target.id === 'imgViewerImg') { return; }
      if (ev.target && ev.target.closest && ev.target.closest('.lightbox-bar')) { return; }
      closeModal('imgViewer');
    });
  }
}

/* 2026-12-07（技术债 TD）：S.msgHasMore 的默认值已挪进 core/00-state.js 的对象字面量
   （一次性初始化不该以"顶层立即执行"的形式散在页面文件里）。 */
function loadMessages(append) {
  /* 同一次 tick 连点「加载更多」：第二次直接忽略（不排队、不发请求） */
  if (append && S._msgLoading) { return Promise.resolve(); }
  var gid = $('#msgGroup').value || S.msgGroup;
  S.msgGroup = gid;
  var limit = Number($('#msgLimit').value) || 50;
  var off = append ? S.msgOffset : 0;          /* ⭐ 请求时快照，别用回调里的实时值 */
  var tk = ticket('messages');                 /* 作废之前所有在途请求 */
  S._msgLoading = true;
  var more = $('#msgMore');
  var act = (append && more) ? asAction(more, '加载中…') : null;   /* 在途锁 + 转圈 */
  var params = new URLSearchParams({ group_id: gid, limit: String(limit), offset: String(off) });
  return get('/api/messages?' + params.toString()).then(function (data) {
    if (!ticketOk('messages', tk)) { return; }        /* 迟到的旧响应：一个字节都不碰 DOM */
    S._msgLoading = false;
    /* 响应里的 group_id 必须是当前群 —— 防止把 A 群消息画到 B 群 */
    if (S.msgGroup && data && data.group_id != null && String(data.group_id) !== String(S.msgGroup)) { return; }
    var items = data.items || [];
    /* 首次打开、下拉还没选中群时，以服务端认的群为准（之后「加载更早」才对得上同一群） */
    if (!S.msgGroup && data && data.group_id) { S.msgGroup = String(data.group_id); }
    S.msgItems = append ? S.msgItems.concat(items) : items;
    S.msgOffset = off + items.length;                  /* 只有成功且令牌有效才推进 */
    S.msgHasMore = !!data.has_more;
    $('#msgMeta').textContent = '群 ' + shortId(data.group_id || S.msgGroup)
      + ' · 库里共 ' + (data.total == null ? '?' : fmt(data.total)) + ' 条'
      + ' · 已显示最近 ' + S.msgItems.length + ' 条'
      + (data.has_more ? '（还能往前翻）' : '（到头了）');
    if (!S.msgItems.length) {
      patchHtml($('#msgList'), '<div class="empty">这个群还没有入库的消息</div>');
      return;
    }
    patchHtml($('#msgList'), (S.msgItems.map(function (m) {
      // 🔴 task-112：机器人自己的回复 + 有 request_id -> 给「看上下文」入口
      //    （老消息没有 request_id：不显示入口，避免点了没反应）
      var ctx = (m.is_own && m.request_id)
        ? '<button class="sec mini msg-ctx" data-rid="' + esc(m.request_id) + '">看上下文</button>'
        : '';
      return '<div class="msg' + (m.is_own ? ' own' : '') + '">'
        + '<div class="who" title="' + esc(m.sender) + '">' + esc(m.speaker)
        + (m.is_own ? '（' + esc(S.botName) + '）' : '') + '</div>'
        // task-116：按钮挪到**右侧「时间」那一列**（时间下面、右对齐）——
        // 上一版把它放在名字和正文之间，视觉上像"多占了一列"（用户说位置不好）。
        // 约束照旧：**绝不塞回 .who**（120px + overflow:hidden 会裁掉它）。
        + msgBodyHtml(m)
        + '<div class="when">' + fmtTime(m.ts)
        + (ctx ? '<div class="ctxcell">' + ctx + '</div>' : '')
        + '</div></div>';
    }).join('')));
  }).catch(function (e) {
    if (!ticketOk('messages', tk)) { return; }         /* 旧请求的失败也别报（已经换群了） */
    S._msgLoading = false;
    patchHtml($('#msgList'), '<div class="empty">' + esc(e.message) + '</div>');
    $('#msgMeta').textContent = '读取失败：' + e.message;
  }).then(function () {
    /* 顺序要紧：先让 asAction 恢复按钮（它会把 disabled 还原成抓取时的值），
       再按 S.msgHasMore 写真正的可用性。 */
    if (act) { act.end(); }
    if (more) { more.disabled = !S.msgHasMore; }
  });
}
