/* ==========================================================================
   pages/45-stickers-import.js —— 导入自己的表情（上传/编辑/批量）
   来源：原 admin/web/app.js 第 5355-5532 行（共 178 行），按原文件顺序原样切出，逻辑零改动。
   加载顺序见 admin/web/index.html；经典 script（非 ES module / 无构建）。
   ⚠️ 文件头这条 'use strict' 是拆分为多文件后补的：原单文件的 directive 只作用于单个 script，
      拆开后每个文件各声明一次，才能保持与原来一致的严格模式（行为不变）。
   ========================================================================== */
'use strict';

/* --------------------------- 导入自己的表情（task-24 B） --------------------------- */
/* 🔴 2026-12-06（审计 A21 + D-12）：一次上传的整个流程重写。
   修的是四件事：
     ① **并发锁** ST_IMPORTING：以前没有在途标记，连点【导入表情】/ 再拖一次
        可以同时跑两批上传，两批的回包互相盖掉提示（用户只看到后一批的数字）。
     ② **真进度**：「第 i / N 张」——按文件**逐个**发（后端本来就按 md5 去重，
        一张一张传才可能知道现在传到第几张、哪一张失败）。
     ③ **失败保留已成功清单**：单张失败不中断整批，最后把成功/跳过/失败分开说；
        不再用 resetStDropZone() 把提示**直接盖掉**（那正是"导入完不知道成了几张"的来源）。
     ④ **走 api() 而不是裸 fetch**：统一 30 秒默认超时 + 后端错误取 detail/message/error 的人话；
        上传是长任务，显式放宽到 180 秒。⚠️ **不要**手写 Content-Type，让浏览器带 boundary。 */
var ST_IMPORTING = false;
function importStickers(fileList) {
  var files = Array.prototype.slice.call(fileList || []);
  if (!files.length) { return Promise.resolve(); }
  if (ST_IMPORTING) {
    toast('上一批还在导入，等它跑完再选（提示文字里会写进度）', 'warn');
    return Promise.resolve();
  }
  var btn = $('#stImportBtn');
  var act = asAction(btn, '导入中…');
  if (!act) { return Promise.resolve(); }        /* 按钮上已有在途请求 */
  ST_IMPORTING = true;
  var zone = $('#stDropZone');
  var fileInput = $('#stFile');

  var src = ST_SRC.block === 'group' ? 'group' : 'whale';
  var zoneName = src === 'group'
    ? '「群友表情」（只收藏）' : '「' + stWhaleLabel() + '」（机器人会发）';
  var total = files.length;
  var added = [], skipped = [], failed = [];
  if (fileInput) { fileInput.disabled = true; }
  function paint(text) { if (zone) { zone.hidden = false; zone.textContent = text; } }   /* 状态行：平时不占位 */
  function one(i) {
    if (i >= total) { return Promise.resolve(); }
    var f = files[i];
    paint('正在导入 第 ' + (i + 1) + ' / ' + total + ' 张到' + zoneName + '：' + (f.name || '未命名') + '…');
    var fd = new FormData();
    fd.append('files', f, f.name);
    fd.append('source', src);
    return api('/api/stickers/import', { method: 'POST', body: fd, timeout: 180000 })
      .then(function (d) {
        d = d || {};
        (d.items || []).forEach(function (x) { added.push(x); });
        (d.skipped_items || []).forEach(function (x) { skipped.push(x); });
        (d.failed_items || []).forEach(function (x) { failed.push(x); });
        /* 老后端/异常回包可能没有明细数组：用计数兜底，别把"新增了"说成 0 */
        var _known = (d.items || []).length + (d.skipped_items || []).length + (d.failed_items || []).length;
        if (!_known) {
          if (Number(d.added)) { added.push({ name: f.name }); }
        }
        return one(i + 1);
      }, function (e) {
        /* 单张失败（网络/HTTP/超时）不中断整批：记下来接着传下一张 */
        failed.push({ name: f.name, why: ((e && e.message) || '上传失败') });
        return one(i + 1);
      });
  }
  return one(0).then(function () {
    var bits = ['新增 ' + fmt(added.length) + ' 张'];
    if (skipped.length) { bits.push('跳过 ' + fmt(skipped.length) + ' 张（库里已有）'); }
    if (failed.length) { bits.push('失败 ' + fmt(failed.length) + ' 张'); }
    var detail = skipped.concat(failed).slice(0, 3)
      .map(function (x) { return (x.name || '未命名') + '：' + (x.why || ''); }).join('；');
    var summary = '导入完成：' + bits.join(' · ') + (detail ? ('（' + detail + '）') : '');
    /* 结果**留在拖放区**（不 reset —— 用户要能回头看到成了几张、哪几张失败了）。
       ⚠️ 只有全部失败才用红字，别把"部分成功"也染成错误。 */
    paint(summary + '　（再拖一批进来即可继续）');
    if (zone) {
      if (!added.length && failed.length) { zone.innerHTML = '<span class="u-bad">' + esc(summary) + '</span>'; }
    }
    if (added.length || skipped.length) { afterWrite(summary); }
    else { toast(summary, 'bad'); }
  }).catch(function (e) {
    /* 兜底：真的是流程本身炸了（不是单张失败）——也要把已经成功的那几张说清楚 */
    var done = added.length + skipped.length;
    paint('导入中断：已成功 ' + fmt(done) + ' 张（失败 ' + fmt(failed.length + 1) + ' 张）—— '
      + ((e && e.message) || '未知错误') + '。再拖一批进来会跳过已导入的（按内容去重）。');
    toast('导入中断：' + ((e && e.message) || '未知错误'), 'bad');
  }).then(function () {
    ST_IMPORTING = false;
    if (fileInput) { fileInput.disabled = false; }
    act.end();
  });
}
function resetStDropZone() {
  var zone = $('#stDropZone');
  if (!zone) { return; }
  patchHtml(zone, '');
  zone.hidden = true;
}
async function deleteSticker(md5) {
  var s = stickerByMd5(md5);
  if (!s) return;
  var ok = await confirmDialog({
    title: '删除这张表情？',
    body: '把这张从表情库里移走，机器人以后不会再发它。<br><br>'
      + '<b>图片不会真删</b>：会移到 <span class="mono">stickers/_deleted/</span>，'
      + '想找回来手工移回去就行。',
    okText: '删除', danger: true
  });
  if (!ok) return;
  send('DELETE', '/api/stickers/' + encodeURIComponent(md5)).then(function (r) {
    closeStickerModal();
    afterWrite('已删除（图片移到 ' + (r.moved_to || '_deleted/') + '，可手工恢复）');
  }).catch(function (e) { toast('删除失败：' + e.message, 'bad'); });
}
function stickerByMd5(md5) {
  return ST.items.filter(function (x) { return x.md5 === md5; })[0] || null;
}
function openStickerModal(md5) {
  var s = stickerByMd5(md5);
  if (!s) return;
  ST.editing = s;
  ST.picked = (s.tags || []).slice(0);
  $('#stModalTitle').textContent = '编辑表情 · 发了 ' + fmt(s.count) + ' 次';
  $('#stModalImg').src = s.url;
  patchHtml($('#stModalInfo'), ('md5 <span class="mono">' + esc(s.md5) + '</span><br>'
    + (s.has_image ? '图片：' + esc(s.file) : '<span class="u-warn">图片文件不在盘上</span>')))
;
  $('#stDesc').value = s.desc || '';
  $('#stModalHint').textContent = (s.tags || []).length ? '' : '这个表情还没有标签';
  renderStickerTagPicker();
  openModal('stModal');
  setTimeout(function () { $('#stDesc').focus(); }, 40);
}
function closeStickerModal() { closeModal('stModal'); }
function renderStickerTagPicker() {
  var vocab = ST.vocab.length ? ST.vocab : ['开心', '大笑', '得意', '无语', '嫌弃', '嘲讽', '生气',
    '委屈', '震惊', '疑问', '害羞', '卖萌', '加油', '安慰', '拒绝', '打招呼', '吃瓜', '其他'];
  // 已经选了、但不在词表里的（比如别人加过的自定义标签）也要显示出来
  ST.picked.forEach(function (t) { if (vocab.indexOf(t) < 0) vocab = vocab.concat([t]); });
  var builtin = ST.builtin.length ? ST.builtin : vocab;
  patchHtml($('#stTagPicker'), (vocab.map(function (t) {
    var on = ST.picked.indexOf(t) >= 0;
    var custom = builtin.indexOf(t) < 0;
    return '<label class="' + (on ? 'on' : '') + (custom ? ' custom' : '') + '"'
      + (custom ? ' title="自定义标签"' : '')
      + '><input type="checkbox" data-sttag="' + esc(t) + '"'
      + (on ? ' checked' : '') + ' class="u-hidden">' + esc(t) + '</label>';
  }).join('') + '<span class="tag-add" title="内置词表里没有的情绪，自己加一个">'

    + '<input class="input" id="stNewTag" maxlength="8" placeholder="+ 自定义标签（回车添加 ↵）" '
    + 'style="width:176px;padding:5px 12px;font-size:var(--fs-sm);border-radius:999px">'
    + '<button class="sec mini" id="stNewTagBtn" title="点这里 = 按回车" disabled>添加</button>'
    + '</span>'));
  /* 🔴 2026-12-06（审计 A01）：标签选择器**改容器委托，只绑一次**。
     这里每勾一个标签都会 renderStickerTagPicker() 重绘（同一块 DOM 可能一模一样 ->
     patchHtml 不换节点），原来是逐颗复选框 addEventListener -> 同一颗上叠 N 个 change：
     勾一次标签会去掉/加回好几次，还会把「自定义标签」输入框的监听一起叠起来（回车加一个出俩）。
     ⚠️ 输入框和【添加】按钮也一起委托：它们随这块 DOM 重绘，逐颗绑同样会叠。 */
  var _tpHost = $('#stTagPicker');
  bindDelegated(_tpHost, 'change', '[data-sttag]', function (ev, el) {
    var t = el.getAttribute('data-sttag');
    var i = ST.picked.indexOf(t);
    if (el.checked && i < 0) {
      if (ST.picked.length >= 6) { el.checked = false; toast('最多选 6 个标签', 'bad'); return; }
      ST.picked.push(t);
    } else if (!el.checked && i >= 0) {
      ST.picked.splice(i, 1);
    }
    renderStickerTagPicker();
  });
  function tryAdd() {
    var inp2 = $('#stNewTag');          /* ⚠️ 每次现取：重绘会把节点换掉 */
    if (!inp2) { return false; }
    var okAdd = addCustomTag(inp2.value);
    if (okAdd) { inp2.value = ''; }
    return okAdd;
  }
  bindDelegated(_tpHost, 'click', '#stNewTagBtn', function () { tryAdd(); });
  // 有内容时才让【添加】可点 + 输入框边框变色（不然用户不知道要干嘛）
  bindDelegated(_tpHost, 'input', '#stNewTag', function (ev, inp) {
    var has = inp.value.trim().length > 0;
    var addBtn = $('#stNewTagBtn');
    if (addBtn) { addBtn.disabled = !has; }
    inp.classList.toggle('ready', has);
  });
  bindDelegated(_tpHost, 'keydown', '#stNewTag', function (ev, inp) {
    if (ev.key !== 'Enter') { return; }
    // 🔴 **中文输入法的回车**不能当成"提交"：用拼音打「吃白饭」时，
    //    按回车是**确认候选词**，这一刻 ev.isComposing=true 且 input 里还是拼音/空 ——
    //    老代码会拿这个半成品去 addCustomTag -> 判空报错 -> 还把输入框清空，

    if (ev.isComposing || ev.keyCode === 229) { return; }
    ev.preventDefault();
    tryAdd();
  });
}
/* 自定义情绪标签：内置词表没有的（比如「阴阳怪气」）—— 允许加，1-8 字、去重、不超 6 个 */
function addCustomTag(raw) {
  var t = String(raw == null ? '' : raw).replace(/\s+/g, ' ').trim();
  if (!t) { toast('标签不能是空的', 'bad'); return false; }
  if (t.length > 8) { toast('标签最多 8 个字', 'bad'); return false; }
  if (ST.picked.indexOf(t) >= 0) { toast('「' + t + '」已经选上了', 'bad'); return false; }
  if (ST.picked.length >= 6) { toast('最多选 6 个标签', 'bad'); return false; }
  ST.picked.push(t);
  if (ST.vocab.indexOf(t) < 0) ST.vocab.push(t);       // 面板里立刻有；刷新后后端也会带上
  renderStickerTagPicker();
  var inp = $('#stNewTag');
  if (inp) inp.focus();
  toast('已加上自定义标签「' + t + '」——记得点【保存】', 'ok');
  return true;
}
function saveSticker() {
  var s = ST.editing;
  if (!s) return;
  /* 2026-12-06（审计 A22）：裸 btn.disabled -> asAction（在途锁 + 转圈换文案 + 失败必反馈 + 一定恢复） */
  var act = asAction($('#stModalSave'), '保存中…');
  if (!act) { return; }
  send('PUT', '/api/stickers/' + encodeURIComponent(s.md5), {
    tags: ST.picked, desc: $('#stDesc').value.trim()
  }).then(function () {
    var before = s.desc || '';
    closeStickerModal();
    var changed = [];
    if ($('#stDesc').value.trim() !== before) changed.push('描述');
    changed.push('标签（' + (ST.picked.length ? ST.picked.join('/') : '无') + '）');
    act.end();
    afterWrite('已保存：' + changed.join(' + ') + ' —— 机器人下次发表情就用新的');   // 会重拉列表 + 顶部计数
  }).catch(act.fail('保存失败'));
}
async function bulkStickers(action) {
  var label = action === 'enable-all' ? '全部启用' : '全部停用';
  if (!(await confirmDialog({
    title: label + '所有表情？',
    body: '会改 stickers/index.json 里每一条的 enabled 字段。<br><br>'
      + '<b>不会删图片文件</b>，随时可以再' + (action === 'enable-all' ? '停用' : '启用') + '回来。',
    okText: label, danger: action === 'disable-all'
  }))) return;
  /* ⚠️ 批量启停要**重写整份 index.json**（几百条）：显式放宽到 120 秒 */
  api('/api/stickers/bulk', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ action: action }),
    timeout: 120000
  }).then(function (r) {
    afterWrite(label + '完成：共 ' + r.total + ' 条，改了 ' + r.changed + ' 条');
    loadStickers(false);
  }).catch(function (e) { toast('批量操作失败：' + e.message, 'bad'); });
}
