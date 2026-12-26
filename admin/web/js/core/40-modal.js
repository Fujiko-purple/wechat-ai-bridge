/* ==========================================================================
   core/40-modal.js —— 全站弹窗机制（栈 / 背景滚动锁 / 焦点进出 / Tab 陷阱 / 改了没保存守卫）
   来源：admin/web/js/modals/10-context.js 第 622-827 行（2026-12-07 技术债 TD「事实上的
   core 藏在页面/弹窗文件里」）：openModal / closeModal 是所有 12 个弹窗的公共机制，
   却住在「上下文详情弹窗」里 —— 那个文件一坏，全站弹窗一起失效（含背景滚动锁与焦点归还）。
   ⚠️ 函数名、DOM 契约、调用点**一个都没动**；改的只是文件位置。
   ⚠️ 加载顺序：在 core/30-tab.js 之后、任何 modals/ 之前（见 index.html）。
   ⚠️ 脏数据守卫依赖 core/10-utils.js 的 onWriteOk（本文件在它之后加载，注册一次即可）。
   ========================================================================== */
'use strict';


var _modalStack = [];
/* 🔴 2026-12-05（阶段 8.5）弹窗统一焦点管理：
   ① 打开时把焦点**移进**弹窗（原来只有确认框这么做，其余 13 个弹窗焦点还留在背景里，
      键盘用户按 Tab 会跑到背景去）；
   ② Tab **陷阱**在弹窗里转（不跑出去）；
   ③ 关掉后焦点**归还**给触发它的那个按钮。
   ⚠️ 统一放在 openModal / closeModal 里 -> 14 个弹窗一次全有，不用逐个改。 */
var _MODAL_FOCUS = {};   /* id -> 打开前的 activeElement */

var _MODAL_SCROLL = {};   /* id -> 打开前的 window.scrollY */
function _restorePageScroll(y) {
  if (typeof y !== 'number') { return; }
  if (Math.abs((window.scrollY || 0) - y) < 1) { return; }
  try { window.scrollTo(0, y); } catch (e) { /* 老浏览器忽略 */ }
}

var _MODAL_DIRTY = {};    /* 弹窗 id -> 1：开着的这段时间里用户动过里面的表单控件 */
var _MODAL_ASKING = {};   /* 弹窗 id -> 1：正在问“确定关掉？”（别叠第二个确认框） */
function _modalDirtyTracked(t) {
  if (!t || !t.tagName) { return false; }
  var tag = t.tagName;
  if (tag !== 'INPUT' && tag !== 'TEXTAREA' && tag !== 'SELECT') { return false; }
  if (tag === 'INPUT') {
    var ty = String(t.type || '').toLowerCase();
    if (ty === 'hidden' || ty === 'file' || ty === 'button' || ty === 'submit' || ty === 'reset') { return false; }
    if (ty === 'search') { return false; }                     /* 搜索框 = 过滤视图，不是数据 */
    if (t.classList && t.classList.contains('cmdk-input')) { return false; }   /* 命令面板 */
  }
  if (t.hasAttribute && t.hasAttribute('data-nodirty')) { return false; }

  if (t.hasAttribute && t.hasAttribute('data-pick')) { return false; }
  return true;
}
function _modalDirtyMark(el, ev) {
  if (_modalDirtyTracked(ev && ev.target)) { _MODAL_DIRTY[el.id] = 1; }
}
function _modalDirtyArm(el) {
  if (!el || el.__dirtyArmed) { return; }
  el.__dirtyArmed = 1;
  el.addEventListener('input', function (ev) { _modalDirtyMark(el, ev); }, true);
  el.addEventListener('change', function (ev) { _modalDirtyMark(el, ev); }, true);
}
/* 脏 -> 开一个确认框；返回 true = 这次关闭先别关（等用户在确认框里选）。 */
function _modalDirtyAsk(el) {
  var id = String(el.id || '');
  if (!id || !_MODAL_DIRTY[id]) { return false; }
  if (_MODAL_ASKING[id]) { return true; }        /* 已经在问：这次关闭直接忽略，绝不叠第二个框 */
  _MODAL_ASKING[id] = 1;
  confirmDialog({
    title: '关掉这个弹窗？',
    body: '这一改动还没保存，确定关掉？',
    okText: '关掉',
    danger: true
  }).then(function (yes) {
    delete _MODAL_ASKING[id];
    if (!yes) { return; }                        /* 取消 -> 弹窗保持打开，用户接着改 */
    delete _MODAL_DIRTY[id];
    closeModal(id, true);                        /* force：这一次不再问 */
  }, function () { delete _MODAL_ASKING[id]; });
  return true;
}

function _modalSavedClear(path) {
  /* ⚠️ 周期性的“写接口”不算保存：心跳每 3 秒一次 POST /api/heartbeat（它走 api()，本来就不经过 send），
     但为了以后有人把它改成 send 时不出现“3 秒后脏标记被静默清掉”这种鬼事，这里再挡一道。 */
  var p0 = String(path || '');
  if (/^\/api\/heartbeat/.test(p0) || /^\/api\/launcher\//.test(p0)) { return; }
  if (!_modalStack.length) { return; }
  delete _MODAL_DIRTY[_modalStack[_modalStack.length - 1]];
}

if (typeof onWriteOk === 'function') {
  onWriteOk(function (path) { _modalSavedClear(path); });
} else {
  /* 极端兜底（core 没加载好时不至于没有清理）：按老办法补一层 send。 */
  var _rawSend = window.send;
  window.send = function (method, path, body) {
    var p = _rawSend(method, path, body);
    p.then(function () { _modalSavedClear(path); }, function () { });
    return p;
  };
}

function openModal(id) {
  var el = typeof id === 'string' ? $('#' + id) : id;
  if (!el) { return; }
  if (_modalStack.indexOf(el.id) < 0) {
    _MODAL_FOCUS[el.id] = document.activeElement;
    _MODAL_SCROLL[el.id] = window.scrollY || 0;
    delete _MODAL_DIRTY[el.id];        /* 新开的一次：上一次留下的脏标记作废 */
  }
  if (_modalStack.indexOf(el.id) < 0) { _modalStack.push(el.id); }
  _modalDirtyArm(el);                  /* 第一次打开就把“改了没保存”的探针挂上 */
  el.classList.add('show');
  // ⚠️ 同时锁 html + body：只锁 body 时**键盘（PageDown/空格）仍能把背景滚走**。
  //    （注：overflow:hidden 挡的是**用户输入**滚动；JS 的 scrollBy 浏览器依然允许 —— 这是规范行为，
  //      所以回归里必须用**真滚轮/真按键**验证，别拿 scrollBy 当判据。）
  document.documentElement.classList.add('modal-open');
  document.body.classList.add('modal-open');
  _restorePageScroll(_MODAL_SCROLL[el.id]);
  /* 焦点移进弹窗：优先找弹窗里第一个可聚焦元素；找不到就聚焦弹窗自己。 */
  setTimeout(function () {
    if (!el.classList.contains('show')) { return; }
    var first = el.querySelector('input:not([disabled]):not([type=hidden]), textarea:not([disabled]),'
      + ' select:not([disabled]), button:not([disabled]), [tabindex]:not([tabindex="-1"])');
    if (first && first.focus) {
      /* preventScroll：只要焦点，不要它顺手把背景滚走（老浏览器不认这个参数 -> 退回普通 focus）。 */
      try { first.focus({ preventScroll: true }); } catch (e) {
        try { first.focus(); } catch (e2) { /* 拿不到焦点不影响用鼠标 */ }
      }
    } else {
      if (!el.hasAttribute('tabindex')) { el.setAttribute('tabindex', '-1'); }
      try { el.focus({ preventScroll: true }); } catch (e) {
        try { el.focus(); } catch (e2) { /* 同上 */ }
      }
    }
    _restorePageScroll(_MODAL_SCROLL[el.id]);
  }, 30);
}
function closeModal(id, force) {
  var el = typeof id === 'string' ? $('#' + id) : id;
  if (!el) { return; }
  /* 🔴 2026-12-06（审计 A06）：脏数据守卫就在这里 —— 所以 × / 点遮罩 / Esc 三条路一次全覆盖。
     force=true 是「已经在确认框里点过【关掉】」的重入，不再问第二遍。 */
  if (!force && _modalDirtyAsk(el)) { return; }
  delete _MODAL_DIRTY[el.id];
  el.classList.remove('show');
  var i = _modalStack.indexOf(el.id);
  if (i >= 0) { _modalStack.splice(i, 1); }
  if (!_modalStack.length) {
    document.documentElement.classList.remove('modal-open');
    document.body.classList.remove('modal-open');
  }
  /* 解锁会再分配一次滚动量 -> 关窗后同样写回打开前的位置。 */
  var keepY = _MODAL_SCROLL[el.id];
  delete _MODAL_SCROLL[el.id];
  _restorePageScroll(keepY);
  setTimeout(function () { _restorePageScroll(keepY); }, 0);
  /* 焦点归还给打开它的那个按钮（元素可能已经不在了 -> 兜住）。 */
  var back = _MODAL_FOCUS[el.id];
  delete _MODAL_FOCUS[el.id];
  if (back && back.focus && document.body.contains(back)) {
    try { back.focus({ preventScroll: true }); } catch (e) {
      try { back.focus(); } catch (e2) { /* 元素可能已经不可聚焦 */ }
    }
    _restorePageScroll(keepY);
  }
}
/* Tab 陷阱：弹窗开着时 Tab 只在**最上面那层**弹窗里转。 */
/* Tab 陷阱：弹窗开着时 Tab 只在**最上面那层**弹窗里转。2026-12-07（技术债 TD）：
   注册从加载时搬到 boot.js 的 bindModalTabTrap()；捕获阶段与判据一个字没动。 */
function bindModalTabTrap() {
  document.addEventListener('keydown', function (e) {
    if (e.key !== 'Tab' || !_modalStack.length) { return; }
    /* 确认框有自己的陷阱（20-api.js），别抢。 */
    var topId = _modalStack[_modalStack.length - 1];
    if (topId === 'cfModal') { return; }
    var top = $('#' + topId);
    if (!top) { return; }
    var items = Array.prototype.slice.call(top.querySelectorAll(
      'a[href], button:not([disabled]), input:not([disabled]):not([type=hidden]),'
      + ' textarea:not([disabled]), select:not([disabled]), [tabindex]:not([tabindex="-1"])')).filter(function (n) {
        return n.offsetParent !== null || n === document.activeElement;
      });
    if (!items.length) { return; }
    var first = items[0], last = items[items.length - 1];
    if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
    else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
  }, true);
}
function closeTopModal() {
  if (!_modalStack.length) { return false; }
  closeModal(_modalStack[_modalStack.length - 1]);
  return true;
}
