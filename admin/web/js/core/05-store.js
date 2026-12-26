/* ==========================================================================
   core/05-store.js —— 稳定渲染的三件套：patchHtml / patchText / userIsBusy
   加载顺序：00-state.js 之后、10-utils.js 之前（要用 $ / $$）。
   ⚠️ 经典 script、无构建；这里只有纯函数，不碰业务状态。
   ========================================================================== */
'use strict';


/* 上一次写进每个元素的内容（WeakMap：不泄漏、不需要清）。 */
var _PATCH_HTML = typeof WeakMap === 'function' ? new WeakMap() : null;
var _PATCH_TEXT = typeof WeakMap === 'function' ? new WeakMap() : null;
var _PATCH_FALLBACK = {};
var _patchSeq = 0;

function _patchKey(el, kind) {
  if (!el) { return ''; }
  if (!el.__patchId) { el.__patchId = 'p' + (++_patchSeq); }
  return kind + el.__patchId;
}

/* 内容一样就**不碰 DOM**；不一样才写。返回 true = 真的写了。
   ⚠️ 判据是「上一次写进去的字符串 === 这一次要写的字符串」，不是比较 DOM 树 ——
      这样：① 不会因为浏览器把属性顺序规范化了就误判「变了」；
            ② 也不会因为 DOM 被别处改过而误判「没变」（我们只对自己写过的负责）。 */
function patchHtml(el, html) {
  if (!el) { return false; }
  html = html == null ? '' : String(html);
  var last = _PATCH_HTML ? _PATCH_HTML.get(el) : _PATCH_FALLBACK[_patchKey(el, 'h')];
  if (last === html) { return false; }         /* 一模一样 -> 一个字节都不碰 */
  if (_PATCH_HTML) { _PATCH_HTML.set(el, html); } else { _PATCH_FALLBACK[_patchKey(el, 'h')] = html; }
  el.innerHTML = html;
  return true;
}

function patchText(el, text) {
  if (!el) { return false; }
  text = text == null ? '' : String(text);
  var last = _PATCH_TEXT ? _PATCH_TEXT.get(el) : _PATCH_FALLBACK[_patchKey(el, 't')];
  if (last === text) { return false; }
  if (_PATCH_TEXT) { _PATCH_TEXT.set(el, text); } else { _PATCH_FALLBACK[_patchKey(el, 't')] = text; }
  el.textContent = text;
  return true;
}

/* 便捷版：按 id 找元素再 patch（绝大多数调用点是 `$(id).innerHTML = html`）。 */
function patchHtmlById(id, html) {
  return patchHtml($('#' + id), html);
}

/* ============================================================================
   userIsBusy —— 用户正在交互吗？
   ----------------------------------------------------------------------------
   三条判据（任一成立就算 busy）：
     ① 焦点在**可编辑**元素里（textarea / input / select / contenteditable）；
     ② 正在**选文字**（有非空选区）；
     ③ 鼠标正**悬停**在内容区里（用户在看、在读、在瞄准按钮）。
   ⭐ busy 时轮询渲染**跳过这一拍**（下一拍再画）—— 用户的输入、选区、焦点就不会被换掉。
   ⚠️ 不是「永远不画」：只在 busy 的这几拍里推迟，所以数据最多晚 5 秒，不会卡死。
   ⚠️ 别把「activeElement 不是 body」就当 busy —— 按钮点完焦点留在那里，
      那会让页面永远不刷新。要认「可编辑」这个语义。 */
function userIsBusy() {
  var act = document.activeElement;
  if (act && act !== document.body) {
    var tag = (act.tagName || '').toUpperCase();
    if (tag === 'TEXTAREA' || tag === 'INPUT' || tag === 'SELECT') { return true; }
    if (act.isContentEditable) { return true; }
  }
  try {
    var sel = window.getSelection ? window.getSelection() : null;
    if (sel && !sel.isCollapsed && String(sel.toString() || '').trim()) { return true; }
  } catch (e) { /* 老浏览器没有 getSelection -> 当不 busy */ }
  if (_hoverInMain) { return true; }
  return false;
}

/* 悬停状态：只在 #main 范围内跟踪（顶栏 / 左栏的悬停不该挡住内容区刷新）。 */
var _hoverInMain = false;
(function () {
  if (typeof document === 'undefined') { return; }
  var bound = false;
  var bind = function () {
    if (bound) { return; }
    var main = document.querySelector('main');
    if (!main) { return; }
    bound = true;
    main.addEventListener('mouseenter', function () { _hoverInMain = true; }, { passive: true });
    main.addEventListener('mouseleave', function () { _hoverInMain = false; }, { passive: true });
  };
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', bind);
  } else {
    bind();
  }
})();

/* 轮询渲染的统一入口：busy 就**跳过这一拍**（返回 false），否则执行 fn。
   ⚠️ fn 里该用 patchHtml 的还是要用 —— busy 只是「别在用户操作时动手」，
      不 busy 时照样不该重写没变的内容。 */
function renderIfIdle(fn) {
  if (userIsBusy()) { return false; }
  try { fn(); } catch (e) { console.error('轮询渲染失败：', e); }
  return true;
}
