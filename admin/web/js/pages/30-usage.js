/* ==========================================================================
   pages/30-usage.js —— 用量统计（含 SVG 图表）
   来源：原 admin/web/app.js 第 3474-3604 行（共 131 行），按原文件顺序原样切出，逻辑零改动。
   加载顺序见 admin/web/index.html；经典 script（非 ES module / 无构建）。
   ⚠️ 文件头这条 'use strict' 是拆分为多文件后补的：原单文件的 directive 只作用于单个 script，
      拆开后每个文件各声明一次，才能保持与原来一致的严格模式（行为不变）。
   ========================================================================== */
'use strict';

/* ------------------------------------------------------------------ 用量统计 */
function niceMax(v) {
  if (v <= 0) return 1;
  var pow = Math.pow(10, Math.floor(Math.log(v) / Math.LN10));
  var m = v / pow;
  var step = m <= 1 ? 1 : m <= 2 ? 2 : m <= 2.5 ? 2.5 : m <= 5 ? 5 : 10;
  return step * pow;
}
/* 「每天这一组柱」的浮层内容。2026-12-07：替换掉原来的 SVG 原生 <title> —— 那个要等约 1 秒、
   样式不可控（深色主题里还是浅色灰底）、手机上根本不出现、也不能联动高亮。 */
function usageChartTipHtml(d) {
  return '<div class="ct-date">' + esc(d.date) + '</div>'
    + '<div class="ct-row"><span><i class="ct-sw ct-in"></i>输入</span><b>' + fmt(d.prompt) + '</b></div>'
    + '<div class="ct-row"><span><i class="ct-sw ct-out"></i>输出</span><b>' + fmt(d.completion) + '</b></div>'
    + '<div class="ct-row"><span>合计</span><b>' + fmt(d.total) + '</b></div>'
    + '<div class="ct-row"><span>请求</span><b>' + fmt(d.req) + ' 次</b></div>';
}
/* 把浮层摆到光标附近；靠近边缘时翻到另一侧（绝不溢出卡片）。 */
function usageChartTipPlace(host, tip, px, py) {
  var hr = host.getBoundingClientRect();
  tip.hidden = false;
  var tw = tip.offsetWidth || 160, th = tip.offsetHeight || 90;
  var left = px + 14;
  if (left + tw > hr.width - 4) { left = px - tw - 14; }
  if (left < 4) { left = 4; }
  var top = py - th - 12;
  if (top < 4) { top = py + 18; }
  if (top + th > hr.height - 2) { top = Math.max(4, hr.height - th - 2); }
  tip.style.left = Math.round(left) + 'px';
  tip.style.top = Math.round(top) + 'px';
}
/* 悬停/点击/聚焦某一天：高亮这一组，其余整体变淡（一眼看出两根柱是一组）。 */
function usageChartTipShow(host, dayEl, px, py) {
  var tip = host.querySelector('.chart-tip');
  if (!tip || !dayEl) { return; }
  var d = {
    date: dayEl.getAttribute('data-d') || '',
    prompt: Number(dayEl.getAttribute('data-in')) || 0,
    completion: Number(dayEl.getAttribute('data-out')) || 0,
    total: Number(dayEl.getAttribute('data-total')) || 0,
    req: Number(dayEl.getAttribute('data-req')) || 0
  };
  tip.innerHTML = usageChartTipHtml(d);
  var days = $$('#usageChart .chart-day');
  days.forEach(function (g) { g.classList.toggle('is-hot', g === dayEl); });
  host.classList.add('has-hot');
  usageChartTipPlace(host, tip, px, py);
}
function usageChartTipHide(host) {
  var tip = host.querySelector('.chart-tip');
  if (tip) { tip.hidden = true; }
  host.classList.remove('has-hot');
  $$('#usageChart .chart-day').forEach(function (g) { g.classList.remove('is-hot'); });
}
/* 图表交互只绑**一次**（容器不换，只换里面的 SVG）；由 boot.js 的 bootBind 调用。 */
function bindUsageChart() {
  var host = $('#usageChart');
  if (!host || host.__tipBound) { return; }
  host.__tipBound = 1;
  host.addEventListener('pointermove', function (ev) {
    var g = ev.target && ev.target.closest ? ev.target.closest('.chart-day') : null;
    if (!g) { usageChartTipHide(host); return; }
    var hr = host.getBoundingClientRect();
    usageChartTipShow(host, g, ev.clientX - hr.left, ev.clientY - hr.top);
  });
  host.addEventListener('pointerdown', function (ev) {
    /* 触屏没有 hover：点一下柱子也出；点空白收起。 */
    var g = ev.target && ev.target.closest ? ev.target.closest('.chart-day') : null;
    if (!g) { usageChartTipHide(host); return; }
    var hr = host.getBoundingClientRect();
    usageChartTipShow(host, g, ev.clientX - hr.left, ev.clientY - hr.top);
  });
  host.addEventListener('pointerleave', function () { usageChartTipHide(host); });
  /* 键盘：Tab 到某一天也能看到数字（浮层锚在那一组柱的顶上）。 */
  host.addEventListener('focusin', function (ev) {
    var g = ev.target && ev.target.closest ? ev.target.closest('.chart-day') : null;
    if (!g) { return; }
    var hr = host.getBoundingClientRect(), gr = g.getBoundingClientRect();
    usageChartTipShow(host, g, gr.left - hr.left + gr.width / 2, gr.top - hr.top + Math.min(40, gr.height));
  });
  host.addEventListener('focusout', function () { usageChartTipHide(host); });
}
function renderUsageChart(daily) {
  var el = $('#usageChart');
  if (!daily || !daily.length) {
    patchHtml(el, '<div class="empty">这个区间还没有用量记录</div>');
    return;
  }

  var W = Math.max(1, Math.round(el.clientWidth || 900));
  var H = Math.round(Math.min(380, Math.max(200, W * 0.32)));
  var L = 62, R = 16, T = 16, B = 42;
  var iw = W - L - R, ih = H - T - B;
  var maxVal = 1;
  daily.forEach(function (d) {
    maxVal = Math.max(maxVal, d.prompt_tokens || 0, d.completion_tokens || 0);
  });
  var top = niceMax(maxVal);
  var step = iw / daily.length;
  var bw = Math.max(2, Math.min(18, step * 0.32));
  var svg = '<svg viewBox="0 0 ' + W + ' ' + H + '" width="100%" height="' + H
    + '" preserveAspectRatio="xMidYMid meet" style="display:block" role="img" aria-label="每日 token 用量">';
  for (var i = 0; i <= 4; i++) {
    var y = T + ih - (ih * i / 4);
    svg += '<line x1="' + L + '" y1="' + y + '" x2="' + (W - R) + '" y2="' + y + '" class="chart-grid" stroke-width="1"></line>';
    svg += '<text x="' + (L - 8) + '" y="' + (y + 4) + '" text-anchor="end" font-size="11" class="chart-tick">'
      + esc(fmtShort(top * i / 4)) + '</text>';
  }
  var every = Math.ceil(daily.length / 14);
  daily.forEach(function (d, idx) {
    var cx = L + step * idx + step / 2;
    var h1 = ih * (d.prompt_tokens || 0) / top;
    var h2 = ih * (d.completion_tokens || 0) / top;
    /* 🔴 2026-12-07：一天 = 一个 <g class="chart-day">（两根柱 + 一整列透明命中区）。
       原来每根柱里塞 <title> 走浏览器原生 tooltip —— 延迟约 1 秒、样式不可控、触屏没有、
       也没法「高亮这一组、其余变淡」。现在数据挂在 data-* 上，浮层由 bindUsageChart 画。 */
    svg += '<g class="chart-day" tabindex="0" data-day="' + idx + '"'
      + ' data-d="' + esc(String(d.date || '')) + '"'
      + ' data-in="' + (d.prompt_tokens || 0) + '"'
      + ' data-out="' + (d.completion_tokens || 0) + '"'
      + ' data-total="' + (d.total_tokens || 0) + '"'
      + ' data-req="' + (d.requests || 0) + '"'
      + ' aria-label="' + esc(String(d.date || '') + '：输入 ' + fmt(d.prompt_tokens || 0)
        + '、输出 ' + fmt(d.completion_tokens || 0) + '、合计 ' + fmt(d.total_tokens || 0)
        + ' tokens、' + fmt(d.requests || 0) + ' 次请求') + '">';
    svg += '<rect class="chart-hit" x="' + (cx - step / 2) + '" y="' + T + '" width="' + step
      + '" height="' + ih + '" fill="transparent"></rect>';
    svg += '<rect x="' + (cx - bw - 1) + '" y="' + (T + ih - h1) + '" width="' + bw + '" height="' + h1
      + '" rx="2" class="chart-bar-in"></rect>';
    svg += '<rect x="' + (cx + 1) + '" y="' + (T + ih - h2) + '" width="' + bw + '" height="' + h2
      + '" rx="2" class="chart-bar-out"></rect>';
    svg += '</g>';
    if (idx % every === 0 || idx === daily.length - 1) {
      svg += '<text x="' + cx + '" y="' + (T + ih + 18) + '" text-anchor="middle" font-size="11" class="chart-tick">'
        + esc(String(d.date).slice(5)) + '</text>';
    }
  });
  svg += '</svg>';
  /* 外层 .chart-wrap 做浮层的定位基准（position:relative）；浮层跟着 SVG 一起重画。 */
  patchHtml(el, '<div class="chart-wrap">' + svg + '<div class="chart-tip" hidden></div></div>');
}
function loadUsage(days) {
  /* 审计 D-14：区间按钮连点 = 连发 N 个请求，谁后回来谁覆盖 —— 中间还会把
     S.usageDays / 高亮先改掉，数字却还是旧区间的（按钮说 7 天、KPI 是 14 天）。
     ⭐ 修法：在途锁（连点只发一次）+ ticket('usage')（旧响应作废）+
        S.usageDays 与高亮只在**响应成功**时和数字一起写；请求期间所有区间按钮禁用。 */
  if (S._usageBusy) { return Promise.resolve(); }
  var want = Number(days);
  if (isNaN(want)) { want = 14; }
  var btns = $$('#usageRange .range-btn'), btn = null, others = [];
  btns.forEach(function (b) {
    if (btn === null && Number(b.getAttribute('data-days')) === want) { btn = b; }
    else { others.push(b); }
  });
  var act = btn ? asAction(btn, '加载中…') : null;
  if (btn && !act) { return Promise.resolve(); }     /* 已有请求在途：这次点击忽略 */
  S._usageBusy = true;
  var tk = ticket('usage');
  others.forEach(function (b) { b.disabled = true; });      /* 换区间时别的按钮也不许点 */
  var ended = false;
  function endAll() {
    if (ended) { return; }
    ended = true;
    others.forEach(function (b) { b.disabled = false; });
    if (act) { act.end(); }
    S._usageBusy = false;
  }
  // task-120：同样要防启发式缓存（刷新按钮点完必须真的请求）
  return get('/api/usage?days=' + want + '&_=' + Date.now()).then(function (d) {
    if (!ticketOk('usage', tk)) { return; }          /* 迟到的旧响应：不碰 UI */
    /* ⭐ 只有在拿到新数据、且令牌仍有效时，才把「当前区间」写进状态 + 高亮 */
    S.usageDays = want;
    $$('#usageRange .range-btn').forEach(function (b) {
      b.classList.toggle('active', Number(b.getAttribute('data-days')) === want);
    });
    S.usage = d;
    if (!d.available) {
      patchHtml($('#usageChart'), '<div class="empty">用量统计未启用：' + esc(d.hint || '') + '</div>');
      ['u-tt', 'u-pt', 'u-ct', 'u-req'].forEach(function (id) { $('#' + id).textContent = '—'; });
      if ($('#uFailLine')) { $('#uFailLine').textContent = ''; }
      patchHtml($('#kindRows'), '<tr><td colspan="4" class="empty">用量统计未启用</td></tr>');
      $('#usageMeta').textContent = d.hint || '不可用';
      return;
    }
    var t = d.total || {};
    var all = d.all_time || {};
    $('#u-tt').textContent = fmt(t.total_tokens);
    $('#u-tt-s').textContent = '累计 ' + fmt(all.total_tokens);
    $('#u-pt').textContent = fmt(t.prompt_tokens);
    $('#u-pt-s').textContent = '累计 ' + fmt(all.prompt_tokens);
    $('#u-ct').textContent = fmt(t.completion_tokens);
    $('#u-ct-s').textContent = '累计 ' + fmt(all.completion_tokens);
    if (t.reasoning_tokens) { $('#u-ct-s').textContent += ' · 思考 ' + fmt(t.reasoning_tokens); }
    if (t.cached_tokens) { $('#u-pt-s').textContent += ' · 缓存命中 ' + fmt(t.cached_tokens); }
    $('#u-req').textContent = fmt(t.requests);
    $('#u-req-s').textContent = '累计 ' + fmt(all.requests) + ' 次';
    $('#usageRangeLabel').textContent = d.label || '';
    $('#usageMeta').textContent = '区间：' + d.label + ' · 请求 ' + fmt(t.requests)
      + ' 次 · 合计 ' + fmt(t.total_tokens) + ' tokens';
    // 失败的花费单独说一句（task-70）：用户被"有输入输出 = 成功"误导过
    var sp = d.split || {};
    var f = sp.fail || {};
    var line = $('#uFailLine');
    if (line) {
      if (f.requests) {
        var unk = f.unknown_requests || 0;
        patchHtml(line, ('⚠️ 这个区间里有 <b>' + fmt(f.requests) + '</b> 次<b>没成功</b>的调用，'
          + '花掉 <b>' + fmt(f.total_tokens) + '</b> tokens（钱花了但没回复）'
          + (unk ? '；其中 <b>' + fmt(unk) + '</b> 次<b>用量未知</b>（超时/连不上，拿不到 resp）' : '')

          + ' · <button type="button" class="link" id="uFailGo">只看这些失败调用 →</button>'))


;
        var go = $('#uFailGo');
        if (go) {
          go.onclick = function () {
            $('#udOk').value = 'false';
            loadUsageDetail(true);
            var box = $('#usageDetailBox');
            if (box) { box.scrollIntoView({ block: 'start' }); }
          };
        }
      } else {
        patchHtml(line, '✅ 这个区间没有失败的调用');
      }
    }
    renderUsageChart(d.daily);
    /* 🔴 2026-10-05：视觉描述功能已整体删除 —— 历史 vision 行不再进汇总（原始记录仍在 jsonl ✓）。 */
    var kinds = (d.by_kind || []).filter(function (k) { return k.kind !== 'vision'; });
    $('#usageKindCount').textContent = kinds.length ? '(' + kinds.length + ')' : '';
    if (!kinds.length) {
      patchHtml($('#kindRows'), '<tr><td colspan="4" class="empty">这个区间还没有记录</td></tr>');
    } else {
      var maxTok = 1;
      kinds.forEach(function (k) { maxTok = Math.max(maxTok, k.total_tokens || 0); });
      /* 2026-10-30（方案 A）：用途名/阶段/说明统一走 core/10-utils.js 的 LLM_KIND_META。
         toolplan / memory_judge 会自动出现；旧的 memory_close 单独标「记忆收尾（旧）」并置灰
         （已停用、只兼容读取，不计入新四次调用）；没登记的新 kind 回退原始协议名。
         老数据没有这些 kind -> 这里只画数据库给的那几行，行为不变。 */
      patchHtml($('#kindRows'), (kinds.map(function (k) {
        var pct = Math.max(2, Math.round((k.total_tokens || 0) * 100 / maxTok));
        var _old = String(k.kind || '') === 'memory_close';
        return '<tr' + (_old ? ' style="opacity:.6"' : '') + ' title="' + esc(llmKindDesc(k.kind)) + '"><td><span class="badge s">' + esc(llmKindLabel(k.kind)) + '</span>'
          + ' <span class="mono u-dim">' + esc(k.kind) + '</span>'
          + '<div class="hint" style="margin:2px 0 0">' + esc(llmKindDesc(k.kind)) + '</div></td>'
          + '<td>' + fmt(k.requests) + '</td><td>' + fmt(k.total_tokens)
          // 🟡 视觉审计：原来百分比跟在进度条后面，进度条一长就把百分比**挤出单元格右边界**
          //    （100% 直接压在表格边上）。现在：进度条放在 flex:1 的轨道里、百分比单独一列固定宽度右对齐。
          + '</td><td><div class="bar-cell"><span class="bar-wrap">'
          + '<span class="bar-fill" style="width:' + pct + '%"></span></span>'
          + '<span class="bar-pct">' + pct + '%</span></div></td></tr>';
      }).join('')))


;
    }
  }).catch(function (e) {
    if (!ticketOk('usage', tk)) { return; }
    $('#usageMeta').textContent = '读取失败：' + e.message;
    patchHtml($('#usageChart'), '<div class="empty">' + esc(e.message) + '</div>');
  }).then(endAll, endAll);
}
