/* ==========================================================================
   core/80-theme.js —— 主题（明/暗）切换与同步
   来源：原 admin/web/app.js 第 7212-7276 行（共 65 行），按原文件顺序原样切出，逻辑零改动。
   加载顺序见 admin/web/index.html；经典 script（非 ES module / 无构建）。
   ⚠️ 文件头这条 'use strict' 是拆分为多文件后补的：原单文件的 directive 只作用于单个 script，
      拆开后每个文件各声明一次，才能保持与原来一致的严格模式（行为不变）。
   ========================================================================== */
'use strict';

/* ------------------------------------------------------------------ 主题（明 / 暗）
   三个来源，优先级：localStorage（用户手动拨过）> 系统 prefers-color-scheme。
   ⚠️ 首屏那一刻由 index.html 里的内联脚本先定好（否则深色用户会看到一闪的白屏），
      这里只负责「之后」的同步：拨开关 / 系统换主题 / 另一个标签页改了。
   ⚠️ 不要在 JS 里写死颜色 —— 颜色全在 style.css 的变量里，这里只切 data-theme。 */
var THEME_KEY = 'wxbot-theme';
function prefersDark() {
  return !!(window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches);
}
function savedTheme() {
  try {
    var v = localStorage.getItem(THEME_KEY);
    return (v === 'dark' || v === 'light') ? v : '';
  } catch (e) { return ''; }
}
function effectiveTheme() { return savedTheme() || (prefersDark() ? 'dark' : 'light'); }
function applyTheme(t) {
  var dark = (t === 'dark');
  document.documentElement.setAttribute('data-theme', dark ? 'dark' : 'light');
  var sw = $('#themeToggle');
  if (sw) sw.checked = dark;
  var q = $('#themeQuick');
  if (q) {
    q.innerHTML = dark ? '<svg class="ic ic-sm" aria-hidden="true"><use href="#i-sun"/></svg> 日间' : '<svg class="ic ic-sm" aria-hidden="true"><use href="#i-moon"/></svg> 夜间';
    q.setAttribute('aria-pressed', dark ? 'true' : 'false');
    q.title = dark ? '切回浅色主题' : '切换到夜间模式（深色主题）';
  }
  var st = $('#themeState');
  if (st) {
    st.textContent = '当前：' + (dark ? '深色' : '浅色')
      + (savedTheme() ? '（你选的，已记住）' : '（跟随系统）');
  }
  // 用量图表是手拼 SVG（颜色写在 class 上），换主题得重画一次才变色
  if (S.tab === 'usage' && S.usage && S.usage.available) renderUsageChart(S.usage.daily);
}
function setTheme(t, remember) {
  if (remember) { try { localStorage.setItem(THEME_KEY, t); } catch (e) {} }
  applyTheme(t);
}
function toggleTheme() { setTheme(effectiveTheme() === 'dark' ? 'light' : 'dark', true); }
function initTheme() {
  applyTheme(effectiveTheme());
  if ($('#themeToggle')) $('#themeToggle').addEventListener('change', function () {
    setTheme($('#themeToggle').checked ? 'dark' : 'light', true);
  });
  if ($('#themeQuick')) $('#themeQuick').addEventListener('click', toggleTheme);
  if ($('#themeAuto')) $('#themeAuto').addEventListener('click', function () {
    try { localStorage.removeItem(THEME_KEY); } catch (e) {}
    applyTheme(effectiveTheme());
    // 必须给反馈：系统此刻如果是浅色，页面看着「什么都没发生」
    toast('已改为跟随系统主题（当前' + (effectiveTheme() === 'dark' ? '深色' : '浅色') + '）', 'ok');
  });
  // 没手动选过时，系统换主题要跟着换（手动选过就以用户为准，不打扰）
  if (window.matchMedia) {
    var mq = window.matchMedia('(prefers-color-scheme: dark)');
    var onSys = function () { if (!savedTheme()) applyTheme(effectiveTheme()); };
    if (mq.addEventListener) mq.addEventListener('change', onSys);
    else if (mq.addListener) mq.addListener(onSys);
  }
  // 另一个标签页拨了开关 -> 这边同步（storage 事件只在「别的标签页」触发）
  window.addEventListener('storage', function (e) {
    if (e.key === THEME_KEY) applyTheme(effectiveTheme());
  });
}
