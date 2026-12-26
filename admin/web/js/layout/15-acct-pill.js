/* ==========================================================================
   layout/15-acct-pill.js —— 账号胶囊 + 浮层（阶段 3）
   加载顺序：70-accounts.js **之前**（它要用 ACCT / acctStateMeta / acctSwitchTo）。
   ⚠️ 经典 script、无构建。
   ========================================================================== */
'use strict';


var ACCT_POP = { open: false, bound: false };

function acctPillEl() { return $('#acctPill'); }
function acctPopEl() { return $('#acctPop'); }

/* 胶囊本体：名字 + 状态点 + 状态文字（值没变不碰 DOM）。 */
function acctPaintPill() {
  var pill = acctPillEl();
  if (!pill) { return; }
  var id = acctSelectedId();
  var cur = acctFind(id);
  var live = acctReadonlyMeta();
  var name = acctCurrentName();
  var stateTxt = '', stateCls = 'off';
  /* 2026-12-06：切换请求在飞的时候，胶囊本身要说话（原来只是变灰，看起来像"点了没反应"）。 */
  if (ACCT.busy) {
    stateTxt = '切换中…'; stateCls = 'warn';
  } else if (live && live.readonly) {
    stateTxt = live.txt; stateCls = 'warn';
  } else if (cur) {
    var m = acctStateMeta(cur.state);
    stateTxt = m.txt; stateCls = m.cls;
  } else if (!ACCT.items.length) {
    stateTxt = '加载中…'; stateCls = 'off';
  } else {
    stateTxt = '未选择'; stateCls = 'off';
  }
  var nameEl = $('#acctPillName'), stEl = $('#acctPillState'), dotEl = $('#acctPillDot');
  if (nameEl) { patchText(nameEl, name); }
  if (stEl) { patchText(stEl, stateTxt); stEl.className = 'acct-pill-state is-' + stateCls; }
  if (dotEl) { dotEl.className = 'acct-pill-dot is-' + stateCls; }
  /* data-current 给测试与读屏用（胶囊是当前账号的唯一可见锚点）。 */
  if (pill.getAttribute('data-current') !== id) { pill.setAttribute('data-current', id); }
  pill.disabled = !!ACCT.busy;
  /* 胶囊的 title 只留一句话（详细原因在浮层里，不靠悬停）。 */
  pill.title = '当前账号：' + name + (stateTxt ? ('（' + stateTxt + '）') : '') + ' · 点开切换';
}

/* 浮层里一行：能不能切、点了会怎样。 */
function acctRowHtml(a, currentId) {
  var isCur = String(a.id) === String(currentId);
  var m = acctStateMeta(a.state);
  var canSwitch = a.state === 'ready' || a.state === 'degraded';
  var why = '';
  if (a.state === 'locked') { why = '只读：能读历史 / 检索，不能发消息。'; }
  else if (a.state === 'disabled') { why = '已停用：这个号在 accounts.json 里被关掉了。'; }
  else if (!canSwitch) { why = '状态待确认：先让机器人探测到登录再切。'; }
  return '<li class="acct-row' + (isCur ? ' is-cur' : '') + (canSwitch ? '' : ' is-blocked') + '"'
    + ' data-acct="' + esc(a.id) + '"' + (canSwitch ? ' role="button" tabindex="0"' : ' aria-disabled="true"')
    + ' aria-current="' + (isCur ? 'true' : 'false') + '">'
    + '<span class="acct-row-dot is-' + m.cls + '" aria-hidden="true"></span>'
    + '<span class="acct-row-main">'
    + '<span class="acct-row-name">' + esc(a.display_name || a.id) + '</span>'
    + (a.subject_id ? ('<span class="acct-row-wxid">' + esc(a.subject_id) + '</span>') : '')
    + '</span>'
    + '<span class="acct-row-state is-' + m.cls + '">' + esc(m.txt) + '</span>'
    + (isCur ? '<span class="acct-row-cur" aria-hidden="true">✓</span>' : '')
    + (why ? ('<div class="acct-row-why">' + esc(why) + '</div>') : '')
    + '</li>';
}

function acctRenderPop() {
  var pop = acctPopEl();
  if (!pop) { return; }
  var cur = acctSelectedId();
  var live = acctReadonlyMeta();
  var html = '<div class="acct-pop-hd">切换账号</div>';
  if (live && live.readonly) {
    html += '<div class="acct-pop-ro">' + esc(live.txt) + '：' + esc(live.hint)
      + '<br>能读历史 / 检索 / 网页，不能发消息。恢复登录后自动恢复。</div>';
  }
  if (!ACCT.items.length) {
    html += '<div class="acct-pop-empty">' + (ACCT.err ? ('读不到账号列表：' + esc(ACCT.err)) : '正在读取账号列表…') + '</div>';
  } else {
    html += '<ul class="acct-rows">' + ACCT.items.map(function (a) {
      return acctRowHtml(a, cur);
    }).join('') + '</ul>';
  }
  html += '<div class="acct-pop-ft">'
    + '<button class="sec mini" type="button" data-acct-rename="1">改显示名</button>'
    + '<span class="acct-pop-hint">热切立即生效 · 页面不刷新</span>'
    + '</div>';
  patchHtml(pop, html);
  /* 浮层位置：贴着胶囊**向上**展开（bottom 锚定），左对齐左栏。 */
  var pill = acctPillEl();
  if (!pill) { return; }
  var r = pill.getBoundingClientRect();
  pop.style.left = Math.max(8, Math.round(r.left)) + 'px';
  pop.style.bottom = Math.max(8, Math.round(window.innerHeight - r.top + 8)) + 'px';
  pop.style.minWidth = Math.max(232, Math.round(r.width)) + 'px';
}

function acctOpenPop() {
  var pop = acctPopEl(), pill = acctPillEl();
  if (!pop || !pill) { return; }
  ACCT_POP.open = true;
  pop.hidden = false;
  pop.classList.add('show');
  pill.setAttribute('aria-expanded', 'true');
  acctRenderPop();
}

function acctClosePop() {
  var pop = acctPopEl(), pill = acctPillEl();
  if (!pop || !pill) { return; }
  ACCT_POP.open = false;
  pop.classList.remove('show');
  pop.hidden = true;
  pill.setAttribute('aria-expanded', 'false');
}

function acctTogglePop() {
  if (ACCT_POP.open) { acctClosePop(); } else { acctOpenPop(); }
}

/* 点一行：能切的走切换；不能切的**原地展开原因**（不切换、不弹红字）。 */
function acctPickRow(id) {
  var a = acctFind(id);
  if (!a) { return; }
  var cur = acctSelectedId();
  if (String(a.id) === String(cur)) { acctClosePop(); return; }
  var canSwitch = a.state === 'ready' || a.state === 'degraded';
  if (!canSwitch) {
    /* 只读 / 已停用 / 待确认：不切换，把原因就地展开给人看。 */
    var row = acctPopEl() ? acctPopEl().querySelector('[data-acct="' + id + '"]') : null;
    if (row) { row.classList.toggle('is-expanded'); }
    toast('「' + (a.display_name || a.id) + '」现在' + acctStateMeta(a.state).txt
          + '，不能切换 —— 原因已展开在那一行', 'warn');
    return;
  }
  acctClosePop();
  /* ⚠️ 真正的切换函数是 70-accounts.js 里的 switchAccount（别写错名字）。 */
  switchAccount(id);
}

function acctBindPill() {
  if (ACCT_POP.bound) { return; }
  var pill = acctPillEl(), pop = acctPopEl();
  if (!pill || !pop) { return; }
  ACCT_POP.bound = true;
  pill.addEventListener('click', function (e) { e.stopPropagation(); acctTogglePop(); });
  pop.addEventListener('click', function (e) {
    var rename = e.target && e.target.closest ? e.target.closest('[data-acct-rename]') : null;
    if (rename) { acctClosePop(); if (typeof acctOpenRename === 'function') { acctOpenRename(); } return; }
    var row = e.target && e.target.closest ? e.target.closest('[data-acct]') : null;
    if (row) { e.stopPropagation(); acctPickRow(row.getAttribute('data-acct')); }
  });
  pop.addEventListener('keydown', function (e) {
    if (e.key !== 'Enter' && e.key !== ' ' && e.key !== 'Spacebar') { return; }
    var row = e.target && e.target.closest ? e.target.closest('[data-acct]') : null;
    if (row) { e.preventDefault(); acctPickRow(row.getAttribute('data-acct')); }
  });
  /* 点外面 / Esc 关掉（Esc 只关浮层，不动别的）。 */
  document.addEventListener('click', function (e) {
    if (!ACCT_POP.open) { return; }
    if (pop.contains(e.target) || pill.contains(e.target)) { return; }
    acctClosePop();
  });
  document.addEventListener('keydown', function (e) {
    if (ACCT_POP.open && e.key === 'Escape') { e.stopPropagation(); acctClosePop(); }
  }, true);
  window.addEventListener('resize', function () { if (ACCT_POP.open) { acctRenderPop(); } });
  window.addEventListener('scroll', function () { if (ACCT_POP.open) { acctRenderPop(); } }, { passive: true });
}

function initAcctPill() {
  acctBindPill();
  acctPaintPill();
}
