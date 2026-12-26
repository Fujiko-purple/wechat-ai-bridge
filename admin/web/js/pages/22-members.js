/* ==========================================================================
   pages/22-members.js —— 群成员
   来源：原 admin/web/app.js 第 3213-3245 行（共 33 行），按原文件顺序原样切出，逻辑零改动。
   加载顺序见 admin/web/index.html；经典 script（非 ES module / 无构建）。
   ⚠️ 文件头这条 'use strict' 是拆分为多文件后补的：原单文件的 directive 只作用于单个 script，
      拆开后每个文件各声明一次，才能保持与原来一致的严格模式（行为不变）。
   ========================================================================== */
'use strict';

/* ------------------------------------------------------------------ 群成员 */
/* 审计 D-13：切群 / 连点刷新时，迟到的旧群响应会把 A 群的成员画到 B 群页面上
   （和消息页 D-02 同一个病）。ticket('members') 每次 load 作废之前所有在途请求，
   响应再校验 group_id —— 不是这次请求的群就不画。 */
function loadMembers() {
  var gid = $('#memberGroup').value || mainGroupId();
  var tk = ticket('members');
  return get('/api/kb?category=' + encodeURIComponent('群成员') + (gid ? '&group_id=' + encodeURIComponent(gid) : '')).then(function (data) {
    if (!ticketOk('members', tk)) { return; }        /* 已被更新的一次请求顶掉 */
    /* 响应带 group_id 时必须是这次请求的那个群，否则宁可不画（绝不画错群） */
    if (gid && data && data.group_id != null && String(data.group_id) !== String(gid)) { return; }
    var items = data.items || [];
    S.members = items;          // 弹窗编辑要用真实数据，不能只拿 id 去 S.kb 里找
    renderMembers();
  }).catch(function (e) {
    if (!ticketOk('members', tk)) { return; }
    patchHtml($('#memberCards'), '<div class="empty">' + esc(e.message) + '</div>');
  });
}
/* 编辑按钮的容器委托已收进文件尾的 bindMemberEvents 函数（技术债 TD「154 处顶层立即执行」）：
   容器只绑一次、处理函数随重绘替换 —— 语义不变，只是改成由 boot.js 调用。 */


function memberMatch(it, q) {
  if (!q) { return true; }
  var hay = [it && it.title, it && it.content, it && it.tags].join(' ').toLowerCase();
  return hay.indexOf(q) >= 0;
}
function renderMembers() {
  var host = $('#memberCards');
  if (!host) { return; }
  var all = S.members || [];
  if (!all.length) {
    patchHtml(host, '<div class="empty">知识库里还没有「群成员」条目，点「+ 加成员」建一个</div>');
    return;
  }
  var q = String(S.memQuery || '').trim().toLowerCase();
  var items = all.filter(function (it) { return memberMatch(it, q); });
  if (!items.length) {
    /* 空态要给出口：清空搜索的那颗按钮就在提示里（不用让用户自己去找到输入框按退格）。 */
    patchHtml(host, '<div class="empty">没有匹配「' + esc(q) + '」的成员（这一群共 '
      + all.length + ' 人）<div style="margin-top:8px">'
      + '<button class="sec mini" data-memclear="1">清空搜索</button></div></div>');
    return;
  }
  patchHtml(host, items.map(function (it) {
    var tags = (it.tags || '').split(/[,，]/).filter(function (t) { return t.trim(); })
      .map(function (t) { return '<span class="badge mini">' + esc(t.trim()) + '</span>'; }).join(' ');
    return '<div class="mcard">'
      + '<h3><span>' + esc(it.title) + '</span>' + (it.enabled ? '' : '<span class="badge off mini">已停用</span>') + '</h3>'
      + '<p>' + esc(it.content) + '</p>'
      + '<div style="margin-top:10px;display:flex;align-items:center;gap:6px;flex-wrap:wrap">' + tags
      + '<button class="sec mini u-ml-auto" data-medit="' + esc(it.id) + '">编辑</button></div>'
      + '</div>';
  }).join(''));
}
/* ==========================================================================
   事件绑定（技术债 TD「154 处顶层立即执行散在 8 个文件」· 本文件 3 处）
   原来这 3 处绑定在**脚本求值时就执行**：加载顺序 = 隐式依赖。现在收进具名函数，
   由 boot.js 在固定次序里调用 —— **本文件不调用自己**，调用点只有 boot.js 的启动段。
   ⚠️ 函数体里的语句与原来的顶层块逐字一致（只做了 +2 缩进）、顺序不变；原注释全部保留。
   ========================================================================== */
function bindMemberEvents() {
  /* ---------------- 本组来自原 L29-L37：编辑按钮的容器委托（1 处）---------------- */
  /* 编辑按钮改成**容器委托**（审计 A01）：列表重绘只替换闭包，监听不会一层层叠上去。
     容器只绑一次，放在文件尾（重绘不会新增监听）。 */
  bindDelegated($('#memberCards'), 'click', '[data-medit]', function (ev, b) {
    var id = b.getAttribute('data-medit');
    // ⚠️ 群成员列表不在 S.kb 里（那是知识库详情页的数据），所以必须用 S.members 找 ——
    // 以前只兜底了个空对象，导致点「编辑」弹出来的是**空白表单**（删除确认也是「删除「」？」）。
    /* opts.label：标题写「编辑群成员」而不是「编辑知识」（审计 E-06） */
    openKbModal(findKb(id) || findMember(id), { label: '群成员' });
  });

  /* ---------------- 本组来自原 L77-L83：搜索框 input 监听（1 处）---------------- */
  /* 搜索框 / 清空按钮：**一次绑定**（列表重绘只换卡片，不换这个输入框）。 */
  if ($('#memberSearch')) {
    $('#memberSearch').addEventListener('input', function () {
      S.memQuery = this.value;
      renderMembers();
    });
  }
  /* ---------------- 本组来自原 L84-L89：清空搜索按钮的容器委托（1 处）---------------- */
  bindDelegated($('#memberCards'), 'click', '[data-memclear]', function () {
    S.memQuery = '';
    var box = $('#memberSearch');
    if (box) { box.value = ''; try { box.focus(); } catch (e) { /* 拿不到焦点不影响清空 */ } }
    renderMembers();
  });
}
