/* ==========================================================================
   layout/30-scroll-ui.js —— A3 回顶部 + A1 吸顶头（滚动类全局 UI）
   来源：原 admin/web/app.js 第 6651-6726 行（共 76 行），按原文件顺序原样切出，逻辑零改动。
   加载顺序见 admin/web/index.html；经典 script（非 ES module / 无构建）。
   ⚠️ 文件头这条 'use strict' 是拆分为多文件后补的：原单文件的 directive 只作用于单个 script，
      拆开后每个文件各声明一次，才能保持与原来一致的严格模式（行为不变）。
   ========================================================================== */
'use strict';


var TOTOP = { on: false };
function refreshToTop() {
  var el = $('#toTop');
  if (!el) { return; }
  /* 2026-12-05（返工·app-shell）：滚动容器是右区 <main>，不是 window。
     2026-12-06（审计 L18）：「滚过一屏才出现」原来拿 window.innerHeight（整窗高 720）当一屏，
     可实际可视高只有滚动容器自己（main ≈664）—— 于是要滚 1.08~1.27 屏按钮才现身。
     ⭐ 阈值改成滚动容器自己的 clientHeight。 */
  var host = (typeof scrollHost === 'function') ? scrollHost() : null;
  var oneScreen = (host && host !== document.scrollingElement && host !== document.body)
    ? host.clientHeight : window.innerHeight;
  var on = (typeof scrollHostY === 'function' ? scrollHostY() : (window.scrollY || 0)) > oneScreen;
  if (on === TOTOP.on) { return; }
  TOTOP.on = on;
  el.classList.toggle('show', on);
}
function initToTop() {
  var el = $('#toTop');
  if (!el) { return; }
  var host = (typeof scrollHost === 'function') ? scrollHost() : window;
  host.addEventListener('scroll', refreshToTop, { passive: true });
  window.addEventListener('resize', refreshToTop);
  el.addEventListener('click', function () {
    /* 系统开了"减少动态效果"就不做平滑滚动（尊重系统设置，也顺手绕开老浏览器不认 options）。 */
    var rm = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
    if (host === window) {
      try { window.scrollTo({ top: 0, behavior: rm ? 'auto' : 'smooth' }); }
      catch (e) { window.scrollTo(0, 0); }
    } else {
      try { host.scrollTo({ top: 0, behavior: rm ? 'auto' : 'smooth' }); }
      catch (e) { host.scrollTop = 0; }
    }
    refreshToTop();
  });
  refreshToTop();
}


var STICK = { heads: [], raf: 0 };
function stickDocTop(el) {
  var y = 0, n = el;
  while (n) { y += n.offsetTop || 0; n = n.offsetParent; }
  return y;
}
function stickHdrH() {
  var v = parseFloat(getComputedStyle(document.documentElement).getPropertyValue('--hdr-h'));
  return isNaN(v) ? 64 : v;
}
function refreshStickHeads() {
  /* 2026-12-05（返工·app-shell）：外壳不滚了，吸顶头的判据要改成「相对 main 的位置」。
     原来比的是 window.scrollY > 自然位置 - 顶栏高；现在 main 自己滚，
     直接比「元素顶边 <= main 顶边」即可（main 的顶边就是视口里那个固定位置）。 */
  var host = (typeof scrollHost === 'function') ? scrollHost() : null;
  var hostTop = host && host !== document.scrollingElement && host !== document.body
    ? host.getBoundingClientRect().top : 0;
  var y = host && host !== document.scrollingElement && host !== document.body
    ? (host.scrollTop || 0) : (window.scrollY || 0);
  var hdr = stickHdrH();
  STICK.heads.forEach(function (el) {
    var on;
    if (hostTop) {
      on = !!el.offsetParent && el.getBoundingClientRect().top <= hostTop + 1;
    } else {
      on = !!el.offsetParent && y > (stickDocTop(el) - hdr) - 1;
    }
    if (on === el._stuck) { return; }
    el._stuck = on;
    el.classList.toggle('is-stuck', on);
  });
}
function scheduleStickHeads() {
  if (STICK.raf) { return; }
  STICK.raf = window.requestAnimationFrame(function () {
    STICK.raf = 0;
    refreshStickHeads();
  });
}
function initStickHeads() {
  STICK.heads = $$('.stick-head');
  if (!STICK.heads.length) { return; }
  var host = (typeof scrollHost === 'function') ? scrollHost() : window;
  host.addEventListener('scroll', scheduleStickHeads, { passive: true });
  window.addEventListener('resize', scheduleStickHeads);
  refreshStickHeads();
}
