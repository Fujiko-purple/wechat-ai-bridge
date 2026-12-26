/* ==========================================================================
   core/20-api.js —— 统一确认弹窗 confirmDialog（DOM/弹窗辅助；api/get/send 因原文件顺序在 10-utils.js）
   来源：原 admin/web/app.js 第 207-252 行（共 46 行），按原文件顺序原样切出，逻辑零改动。
   加载顺序见 admin/web/index.html；经典 script（非 ES module / 无构建）。
   ⚠️ 文件头这条 'use strict' 是拆分为多文件后补的：原单文件的 directive 只作用于单个 script，
      拆开后每个文件各声明一次，才能保持与原来一致的严格模式（行为不变）。
   ========================================================================== */
'use strict';

/* ------------------------------------------------------------------ 统一确认弹窗
   替代 window.confirm（原生弹窗样式不搭、还会阻塞、读屏也不友好）。
   规范：role=alertdialog、默认焦点给【取消】（破坏性别让人顺手回车）、
        Esc=取消 / Enter=确定 / Tab 不跑出弹窗 / 关掉后焦点回到触发按钮。 */
var CF = { resolver: null, lastFocus: null };

/* 🔴 2026-12-05（阶段 1.2）防重入：弹窗开着的时候再来一次 confirmDialog()，
   旧代码会**直接把 CF.resolver 覆盖掉** —— 第一个 Promise 永远不 resolve（调用方卡死），
   而且两个调用方都以为自己在等同一个弹窗。
   ⭐ 修法：已经开着就**返回 false**（调用方 `if (!(await confirmDialog(...))) return;` 直接退出），
      绝不覆盖 resolver。⚠️ 别改成「排队」：排队会让第二次点击在用户没看见的情况下稍后执行。 */
function confirmDialog(opts) {
  opts = opts || {};
  if (confirmOpen()) {
    console.warn('confirmDialog 已在显示中，忽略重复调用：' + (opts.title || '确认操作'));
    return Promise.resolve(false);
  }
  return new Promise(function (resolve) {
    CF.resolver = resolve;
    CF.lastFocus = document.activeElement;
    $('#cfTitle').textContent = opts.title || '确认操作';
    // body 允许 <br> 分段（我们自己拼的，用户内容都过了 esc()）
    patchHtml($('#cfBody'), opts.body || '');
    var ok = $('#cfOk');
    ok.textContent = opts.okText || '确定';
    ok.className = opts.danger ? 'danger' : '';
    $('#cfCancel').textContent = opts.cancelText || '取消';
    openModal('cfModal');
    setTimeout(function () { $('#cfCancel').focus(); }, 30);   // 默认焦点：取消
  });
}
function confirmOpen() { return $('#cfModal').classList.contains('show'); }
function closeConfirm(result) {
  var r = CF.resolver;
  CF.resolver = null;
  closeModal('cfModal');
  var back = CF.lastFocus;
  CF.lastFocus = null;
  if (back && back.focus) { try { back.focus(); } catch (e) { /* 元素可能已经不在了 */ } }
  if (r) r(!!result);
}
function confirmKeydown(e) {
  if (!confirmOpen()) return;
  if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); closeConfirm(false); return; }
  /* 🔴 2026-12-05（阶段 1.1）Enter 只在焦点真的落在【确定】上才算确定。
     旧代码不管焦点在哪（默认焦点是**取消**）按 Enter 就 closeConfirm(true) ——
     用户「想取消」结果把破坏性操作给执行了。
     ⚠️ 焦点在取消上按 Enter = 取消（按钮自己的 click 语义）；焦点不在任何按钮上（比如刚打开、
        焦点还在背景里的触发按钮）按 Enter = **什么都不做**，绝不能当成确定。 */
  if (e.key === 'Enter') {
    var act = document.activeElement;
    var okBtn = $('#cfOk'), cancelBtn = $('#cfCancel');
    if (act === okBtn) { e.preventDefault(); e.stopPropagation(); closeConfirm(true); return; }
    if (act === cancelBtn) { e.preventDefault(); e.stopPropagation(); closeConfirm(false); return; }
    /* 焦点在弹窗内别的元素上（× 关闭按钮等）-> 交给浏览器默认行为，不替用户做决定 */
    if (act && $('#cfModal').contains(act)) { e.stopPropagation(); return; }
    /* 焦点还在弹窗外 -> 挡掉，别让背景里那个触发按钮被 Enter 顺带点一次 */
    e.preventDefault(); e.stopPropagation(); return;
  }
  if (e.key === 'Tab') {                       // focus trap：Tab 只能在弹窗里转
    var items = $$('#cfModal button').filter(function (b) { return !b.disabled; });
    if (!items.length) return;
    var first = items[0], last = items[items.length - 1];
    if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
    else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
  }
}
/* 2026-12-07（技术债 TD）：注册从加载时搬到 boot.js 的 bindConfirmKeys()。
   捕获阶段语义不变：先于其它 Esc 处理。 */
function bindConfirmKeys() { document.addEventListener('keydown', confirmKeydown, true); }
