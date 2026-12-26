/* ==========================================================================
   core/10-utils.js —— 基础：API 通道 api/get/send + 文本/时间/数字/群工具 + toast
   来源：原 admin/web/app.js 第 59-206 行（共 148 行），按原文件顺序原样切出，逻辑零改动。
   加载顺序见 admin/web/index.html；经典 script（非 ES module / 无构建）。
   ⚠️ 文件头这条 'use strict' 是拆分为多文件后补的：原单文件的 directive 只作用于单个 script，
      拆开后每个文件各声明一次，才能保持与原来一致的严格模式（行为不变）。
   ========================================================================== */
'use strict';

/* ------------------------------------------------------------------ 基础 */
/* 统一请求默认超时（毫秒）。2026-12-06 之前**一个都没有** —— 后端卡住（代理 read=None）时，
   页面就永久停在骨架屏 / 「加载中…」，用户既看不到原因也没有取消路径（审计 D-06）。
   长任务（导入表情、模型测试、知识库构建）在调用点显式传 opts.timeout，或传 0 = 不限时。 */
var API_TIMEOUT_MS = 30000;
/* 后端错误体 -> 一句人话。顺序很重要（审计 D-11）：
   ① detail（FastAPI 的 HTTPException 原文）；② message（后端给人看的整句，如「机器人未运行…」）；
   ③ error（机器码 backend_down —— 只有在没有前两者时才拿它顶，绝不优先）。 */
function apiErrMsg(data, status) {
  if (!data) { return 'HTTP ' + status; }
  var d = data.detail, m = data.message, e = data.error;
  if (Array.isArray(d) && d.length) {          /* FastAPI 422：数组第一条的 msg 才是人话 */
    var f = d[0] || {};
    var loc = f.loc ? (Array.isArray(f.loc) ? f.loc.filter(function (x) { return x !== 'body'; }).join('.') : String(f.loc)) : '';
    return (loc ? loc + '：' : '') + (f.msg || '参数不合法');
  }
  if (typeof d === 'string' && d) { return d; }
  if (d && typeof d === 'object') {         /* 对象式 detail（如切号失败 {reason,message}）：
                                               以前这里会整块 JSON.stringify 甩给用户 */
    var dm = '';
    try { dm = (typeof d.message === 'string' && d.message) ? d.message : ''; } catch (e2) { dm = ''; }
    var dr = '';
    try { dr = (typeof d.reason === 'string' && d.reason) ? d.reason : ''; } catch (e3) { dr = ''; }
    if (dm) { return dr ? (dm + '（' + dr + '）') : dm; }
    if (dr) { return dr; }
    try { return JSON.stringify(d); } catch (e4) { /* 循环引用之类：退回 HTTP 码 */ }
  }
  if (typeof m === 'string' && m) { return m; }
  if (typeof e === 'string' && e) { return e; }
  return 'HTTP ' + status;
}

var _WRITE_OK_HOOKS = [];
function onWriteOk(fn) {
  if (typeof fn === 'function') { _WRITE_OK_HOOKS.push(fn); }
}
function _fireWriteOk(path, method) {
  for (var i = 0; i < _WRITE_OK_HOOKS.length; i++) {
    try { _WRITE_OK_HOOKS[i](String(path || ''), String(method || 'POST').toUpperCase()); } catch (e) { /* 订阅者出错不许影响请求 */ }
  }
}
function api(path, opts) {
  opts = opts || {};
  var ms = (opts.timeout == null) ? API_TIMEOUT_MS : Number(opts.timeout);
  var o = {}, k;
  for (k in opts) { if (Object.prototype.hasOwnProperty.call(opts, k) && k !== 'timeout') { o[k] = opts[k]; } }
  var timer = null, ctrl = null;
  if (!o.signal && ms > 0 && typeof AbortController === 'function') {
    ctrl = new AbortController();
    o.signal = ctrl.signal;
    timer = setTimeout(function () { try { ctrl.abort(); } catch (e) { /* 已结束 */ } }, ms);
  }
  function clear() { if (timer) { clearTimeout(timer); timer = null; } }
  return fetch(path, o).then(function (res) {
    return res.text().then(function (txt) {
      var data = null;
      try { data = JSON.parse(txt); } catch (e) { data = null; }
      if (!res.ok) { throw new Error(apiErrMsg(data, res.status)); }
      return data;
    });
  }).then(function (v) {
    clear();
    if (String(o.method || 'GET').toUpperCase() !== 'GET') { _fireWriteOk(path, o.method); }
    return v;
  }, function (err) {
    clear();
    if (err && (err.name === 'AbortError' || /abort/i.test(String(err.message || '')))) {
      var unit = ms >= 1000 ? (Math.round(ms / 100) / 10) + ' 秒' : Math.round(ms) + ' 毫秒';
      throw new Error('请求超时（' + unit + '）：' + path + ' —— 后端可能卡住了，稍后重试');
    }
    throw err;
  });
}
function get(p, opts) { return api(p, opts); }

function send(method, p, body, opts) {
  var o = { method: method, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body || {}) }, k;
  if (opts) {
    for (k in opts) { if (Object.prototype.hasOwnProperty.call(opts, k)) { o[k] = opts[k]; } }
  }
  return api(p, o);
}
function esc(s) {
  return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) {
    return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
  });
}
function fmt(n) {
  if (n == null) return '—';
  return Number(n).toLocaleString('en-US');
}
function fmtShort(n) {
  n = Number(n) || 0;
  if (n >= 1e8) return (n / 1e8).toFixed(1) + '亿';
  if (n >= 1e4) return (n / 1e4).toFixed(n >= 1e5 ? 0 : 1) + '万';
  if (n >= 1000) return (n / 1000).toFixed(n >= 10000 ? 0 : 1) + 'k';
  return String(Math.round(n));
}
function pad2(n) { return String(n).length < 2 ? '0' + n : String(n); }
function fmtTime(ts) {
  if (!ts) return '—';
  var d = new Date(ts * 1000);
  return d.getFullYear() + '-' + pad2(d.getMonth() + 1) + '-' + pad2(d.getDate())
    + ' ' + pad2(d.getHours()) + ':' + pad2(d.getMinutes());
}

function fmtTimeShort(ts) {
  if (!ts) return '—';
  var d = new Date(ts * 1000), now = new Date();
  var hm = pad2(d.getHours()) + ':' + pad2(d.getMinutes());
  var sameYear = d.getFullYear() === now.getFullYear();
  if (sameYear && d.getMonth() === now.getMonth() && d.getDate() === now.getDate()) { return hm; }
  var md = pad2(d.getMonth() + 1) + '-' + pad2(d.getDate());
  return sameYear ? (md + ' ' + hm) : (d.getFullYear() + '-' + md + ' ' + hm);
}
function fmtClock(ts) {
  var d = new Date(ts * 1000);
  return pad2(d.getHours()) + ':' + pad2(d.getMinutes()) + ':' + pad2(d.getSeconds());
}
/* 「多久前」的**唯一实现**（2026-12-07 技术债 TD「格式化/时间函数 11 份」）。
   🔴 原来有两份几乎一样、口径却不同的实现：
      · pages/20-kb.js::_ago(sec)        —— 7 天后进位到「N 周前」；
      · layout/10-nav.js::navAgoText(ts) —— 一直用「N 天前」，还各自再算一次 now。
   现在两份都只是这里的薄壳（名字保留 = 全站调用点零改动），差异用一个**显式选项**表达，
   不再是两个源。⚠️ 一律向下取整（59 分钟就说「59 分钟前」）；「刚刚」不写「0 秒前」。
   opt.weeks === false：只用「天」、不进位到「周」—— 左栏徽标那格很窄，
   「8 天前」比「1 周前」更能说明「这个群真的很久没说话了」；这是产品口径，不是实现分歧。 */
function fmtAgo(sec, opt) {
  if (sec == null) return '—';
  var n = Number(sec);
  if (!isFinite(n)) return '—';
  n = Math.max(0, n);
  var weeks = !(opt && opt.weeks === false);
  if (n < 60) return '刚刚';
  if (n < 3600) return Math.floor(n / 60) + ' 分钟前';
  if (n < 86400) return Math.floor(n / 3600) + ' 小时前';
  if (n < 7 * 86400) return Math.floor(n / 86400) + ' 天前';
  if (!weeks) return Math.floor(n / 86400) + ' 天前';
  return Math.floor(n / (7 * 86400)) + ' 周前';
}
function dur(sec) {
  sec = Math.max(0, Math.floor(Number(sec) || 0));
  if (sec < 60) return sec + ' 秒';
  if (sec < 3600) return Math.floor(sec / 60) + ' 分 ' + (sec % 60) + ' 秒';
  if (sec < 86400) return Math.floor(sec / 3600) + ' 小时 ' + Math.floor((sec % 3600) / 60) + ' 分';
  return Math.floor(sec / 86400) + ' 天 ' + Math.floor((sec % 86400) / 3600) + ' 小时';
}

var _upTick = { sec: 0, at: 0, on: false };
function durClock(sec) {
  sec = Math.max(0, Math.floor(Number(sec) || 0));
  var d = Math.floor(sec / 86400), h = Math.floor((sec % 86400) / 3600);
  var m = Math.floor((sec % 3600) / 60), s = sec % 60;
  if (sec < 60) return s + ' 秒';
  if (sec < 3600) return m + ' 分 ' + s + ' 秒';
  if (sec < 86400) return h + ' 小时 ' + m + ' 分 ' + s + ' 秒';
  return d + ' 天 ' + h + ' 小时 ' + m + ' 分 ' + s + ' 秒';
}
function setUptime(s) {
  _upTick.on = !!s.running;            /* 停了的机器人不该继续走字 */
  _upTick.base = s.started_at ? Number(s.started_at) * 1000 : 0;   /* ⭐ 进程启动的绝对时刻 */
  _upTick.sec = Number(s.uptime_sec || 0);
  _upTick.at = Date.now();
  paintUptime();
}
function paintUptime() {
  if (!_upTick.on) return;

  var sec = _upTick.base
    ? (Date.now() - _upTick.base) / 1000
    : _upTick.sec + (Date.now() - _upTick.at) / 1000;
  var t = durClock(sec);
  var el = $('#c-uptime'); if (el) el.textContent = t;
  var m = $('#metaUptime'); if (m) m.textContent = t;
}

function _uptimeLoop() {
  paintUptime();
  setTimeout(_uptimeLoop, 1000 - (Date.now() % 1000) + 20);
}
/* 2026-12-07（技术债 TD「顶层立即执行语句」）：这一行原来在文件加载时就跑，现在由 boot.js
   统一调用 startUptimeLoop()。行为不变：它自己 setTimeout 对齐整秒边界再递归。 */
function startUptimeLoop() { _uptimeLoop(); }
function groupById(id) {
  for (var i = 0; i < S.groups.length; i++) {
    if (String(S.groups[i].group_id) === String(id)) return S.groups[i];
  }
  return null;
}
function groupLabel(g) { return g ? (g.label || shortId(g.group_id)) : ''; }

function rangeBadge(id) {
  if (!id) return '<span class="badge">全局（所有群共享）</span>';
  var g = groupById(id);
  if (!g) return '<span class="badge off">' + esc(shortId(id)) + '</span>';
  return '<span class="badge ' + (g.sandbox ? 'warn' : 's') + '">' + esc(groupLabel(g))
    + (g.sandbox ? ' · 沙箱' : '') + '</span>';
}
function mainGroupId() {
  for (var i = 0; i < S.groups.length; i++) { if (S.groups[i].is_main) return S.groups[i].group_id; }
  return '';
}
function shortId(id) {
  id = String(id == null ? '' : id);
  if (!id) return '（通用）';
  return id.length > 24 ? id.slice(0, 15) + '…' + id.slice(-6) : id;
}
/* ------------------------------------------------------------------ 调用用途（方案 A · 四次调用）
   2026-10-30：三段调用方案 A 把一轮拆成四次模型调用 + 后台任务。记录里的 kind 是**协议名**，
   页面统一用这张表显示中文名/说明/阶段 —— 只此一份，别再各页各写一套（旧版就有三套漂移）。
   ⚠️ 兼容：memory_close 是旧名，memory_judge 是方案 A 的新名；两个都认（老记录照样看得懂）。
   ⚠️ 没登记的新 kind 一律回落原始协议名，不隐藏、不猜。 */
var LLM_KIND_META = {
  /* 用户可见文案只用业务名：检索规划 / 工具规划 / 主回复 / 记忆判断 / 后台任务。
     ⚠️ 不再出现 R1~R4 或「第 N 次」——那些只是内部实现顺序，用户不该看到。 */
  kbplan: { stage: '检索规划', tag: '', label: '检索规划', desc: '先判断要不要查知识库、用什么词查' },
  toolplan: { stage: '工具规划', tag: '', label: '工具规划', desc: '判断要不要调用 search / web_search' },
  reply: { stage: '主回复', tag: '', label: '主回复', desc: '把检索/工具证据 + 人设写成最终回复' },
  context_retrieval: { stage: '检索', tag: '系统', label: '原始检索', desc: '主模型之前的系统消息检索（不是 AI tool call）' },
  memory_judge: { stage: '记忆判断', tag: '', label: '记忆判断', desc: '发送成功后判断这一轮是否写记忆（save_memory）' },
  /* 旧 memory worker 的记录：已停用、只留兼容读取，不算新主链调用（09 §11.5） */
  memory_close: { stage: '旧', tag: '旧', label: '记忆收尾（旧）', desc: '旧记忆收尾（已停用，仅兼容读取；不计入主链）' },
  summary: { stage: '后台任务', tag: '后台', label: '摘要压缩（后台）', desc: '后台滚动压缩，不属于主链调用' },
  digest: { stage: '后台任务', tag: '后台', label: '群成员动态（后台）', desc: '定时汇总群友近期动态' },
  search: { stage: '', tag: '', label: '联网搜索', desc: 'web_search 内部的搜索调用' },
  search_probe: { stage: '', tag: '', label: '搜索测试', desc: '手动测试联网搜索（不计入回复链路）' },
  summarize: { stage: '', tag: '', label: '对话总结', desc: '手动总结一段对话' },
  probe: { stage: '', tag: '', label: '能力探测', desc: '模型能力探测' },
  vision: { stage: '', tag: '', label: '图片说明', desc: '已删除的历史能力（只有老记录）' }
};
function llmKindMeta(k) {
  return LLM_KIND_META[String(k || '').trim()] || null;
}
function llmKindLabel(k) {
  var m = llmKindMeta(k);
  return m ? m.label : (String(k || '') || '未分类');
}
function llmKindDesc(k) {
  var m = llmKindMeta(k);
  return m ? m.desc : '（未登记的调用类型，显示原始名字）';
}
function llmKindStage(k) {
  var m = llmKindMeta(k);
  return m ? m.stage : '';
}
function llmKindTitle(k) {
  return String(k || '') + ' · ' + llmKindLabel(k) + ' —— ' + llmKindDesc(k);
}

/* 通知栈（2026-12-06 移植参照面板口径）
   ================================================================
   旧实现是**单槽 + 单定时器 + 2.6 秒**：连发两条互相覆盖，失败提示 2.6 秒就消失，
   用户还没看清就没了 —— 这是"点了不知道成没成"的主要来源之一。
   ⭐ 现在：#toast 是**栈容器**（右下角，最多 4 条）：
      · 成功 / 普通：4 秒自动消失，可手动关
      · 警告：6 秒
      · 失败：**不自动消失**（必须手动关，或者下一次成功时一起收走）
   ⚠️ 仍保留 #toast 这个 id 与 .toast 类名（测试和代码里有引用），
      只是它现在是容器而不是单条气泡 —— textContent 依旧包含所有消息文本。 */
function toast(msg, kind) {
  var host = $('#toast');
  if (!host) { return; }
  var k = (kind === 'bad' || kind === 'err') ? 'bad'
        : (kind === 'ok' ? 'ok' : (kind === 'warn' ? 'warn' : ''));
  /* 2026-12-06（审计 E-12）：原来往 #toast 上加一个死类名 `toasts`（css/ 里没有任何对应规则） */

  var _k = String(msg == null ? '' : msg);
  for (var _i = 0; _i < host.children.length; _i++) {
    var _c = host.children[_i];
    if (_c._toastText === _k && !_c.classList.contains('is-out')) {
      if (typeof _c._toastKill === 'function' && k !== 'bad') {
        clearTimeout(_c._toastTimer);
        _c._toastTimer = setTimeout(_c._toastKill, k === 'warn' ? 6000 : 4000);
      }
      return;
    }
  }
  while (host.children.length >= 4) { host.removeChild(host.firstChild); }
  var item = document.createElement('div');
  item.className = 'toast-item' + (k ? ' is-' + k : '');
  var ico = document.createElement('span');
  ico.className = 'ti-ico';
  ico.setAttribute('aria-hidden', 'true');
  var txt = document.createElement('span');
  txt.className = 'ti-txt';
  txt.textContent = String(msg == null ? '' : msg);
  var x = document.createElement('button');
  x.type = 'button';
  x.className = 'ti-x';
  x.setAttribute('aria-label', '关闭提示');
  x.textContent = '×';
  item.appendChild(ico); item.appendChild(txt); item.appendChild(x);
  host.appendChild(item);
  var kill = function () {
    if (!item.parentNode) { return; }
    item.classList.add('is-out');
    setTimeout(function () { if (item.parentNode) { item.parentNode.removeChild(item); } }, 160);
  };
  x.addEventListener('click', kill);
  item._toastText = _k;              /* 去重键（同一个动作触发多次时只留一条） */
  item._toastKill = kill;
  if (k !== 'bad') {
    item._toastTimer = setTimeout(kill, k === 'warn' ? 6000 : 4000);
    /* 成功的时候把旧的失败条一起收走 —— 失败条本来要手动关，正常操作时会越堆越多 */
    if (k === 'ok' || !k) {
      Array.prototype.slice.call(host.children).forEach(function (c) {
        if (c !== item && c.classList.contains('is-bad')) { c.classList.add('is-out'); setTimeout(function () { if (c.parentNode) { c.parentNode.removeChild(c); } }, 160); }
      });
    }
  }
}
/* 按钮忙碌态：请求期间禁用 + 换文案 + 转圈，回来无论成败都恢复。
   用法：var done = busy(btn, '保存中…'); …; done();   （done() 可重复调用） */
function busy(btn, label) {
  if (!btn) { return function () {}; }
  var html = btn.innerHTML;
  var was = btn.disabled;
  btn.disabled = true;
  btn.classList.add('is-busy');
  if (label) {
    btn.innerHTML = '<span class="spinner" aria-hidden="true"></span><span>' + esc(label) + '</span>';
  } else {
    btn.innerHTML = '<span class="spinner" aria-hidden="true"></span><span>' + html + '</span>';
  }
  var back = false;
  return function () {
    if (back) { return; }
    back = true;
    btn.classList.remove('is-busy');
    btn.innerHTML = html;
    btn.disabled = was;
  };
}


function bindDelegated(host, type, selector, fn, capture) {
  if (!host) { return; }
  var reg = host.__deleg || (host.__deleg = {});
  var key = type + '|' + selector;
  if (reg[key]) { reg[key].fn = fn; return; }          /* 重绘：只把闭包换成最新的 */
  var rec = { fn: fn };
  reg[key] = rec;
  host.addEventListener(type, function (ev) {
    var t = ev.target;
    var el = (t && t.closest) ? t.closest(selector) : null;
    if (!el || !host.contains(el)) { return; }
    rec.fn(ev, el);
  }, capture === true);
}

/* 写操作统一封装：在途锁 + 忙碌态（转圈/换文案）+ 失败必有可见反馈 + 无论如何都恢复按钮。
   用法：
     var act = asAction(btn, '保存中…');
     if (!act) { return; }                              // 已有请求在途：这次点击直接忽略
     send('PUT', '/api/x', body).then(function () { act.ok('已保存'); }, act.fail('保存失败'));
   · act.ok(msg)  恢复按钮 + 可选成功 toast
   · act.fail(prefix) 返回一个 Error 处理函数：恢复按钮 + 失败 toast（带后端人话）
   · act.end()   只恢复按钮 */
function asAction(btn, label) {
  if (btn && btn.__busy) { return null; }
  var restore = busy(btn, label);
  if (btn) { btn.__busy = true; }
  var ended = false;
  function end() {
    if (ended) { return; }
    ended = true;
    if (btn) { btn.__busy = false; }
    restore();
  }
  return {
    ok: function (msg) { end(); if (msg) { toast(msg, 'ok'); } },
    fail: function (prefix) {
      return function (e) {
        end();
        toast((prefix || '操作失败') + '：' + ((e && e.message) || e || '未知错误'), 'bad');
      };
    },
    end: end
  };
}

/* 刷新按钮统一反馈（2026-12-06 审计 E-05）：点了必须看得见。
   原来 9 个刷新按钮里 7 个**完全静默** —— 首页点刷新会发 8 个请求，界面上一点动静都没有，
   用户只能说「点了没反应」。现在统一：转圈 + 换文案 + 结果 toast（成功 / 失败都说话）。
   用法：refreshAction(this, loadDash(true), '首页已刷新'); */
function refreshAction(btn, p, label) {
  var act = asAction(btn, '刷新中…');
  if (!act) { return p; }
  if (p && p.then) {
    p.then(function () { act.ok(label || '已刷新'); }, act.fail('刷新失败'));
  } else { act.end(); }
  return p;
}

/* 就地错误文案：静态块（卡片/面板）读取失败时，把原因写进它自己的空位，而不是只弹个 toast。
   传 el = 那个空位节点；没节点就退化成 toast。 */
function failInline(el, msg) {
  var s = String(msg == null ? '' : msg);
  if (el) {
    if (el.tagName === 'INPUT' || el.tagName === 'TEXTAREA') { el.value = s; }
    else { el.innerHTML = '<span class="u-bad">' + esc(s) + '</span>'; }
    return;
  }
  toast(s, 'bad');
}

/* 请求令牌：治「迟到的旧响应覆盖新 UI」（审计 D-02/D-13/D-14/D-15/D-16 同一类）。
   用法：
     var tk = ticket('messages');
     get(url).then(function (d) { if (!ticketOk('messages', tk)) { return; }   // 已被更新的请求顶掉
                                  render(d); });
   同一 key 每调用一次 ticket() 就作废之前所有在途请求。 */
var _TK = {};
function ticket(key) { _TK[key] = (_TK[key] || 0) + 1; return _TK[key]; }
function ticketOk(key, tk) { return _TK[key] === tk; }
