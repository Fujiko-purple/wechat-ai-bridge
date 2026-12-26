/* ==========================================================================
   pages/48-failover.js —— 故障转移链
   来源：原 admin/web/app.js 第 5722-6076 行（共 355 行），按原文件顺序原样切出，逻辑零改动。
   加载顺序见 admin/web/index.html；经典 script（非 ES module / 无构建）。
   ⚠️ 文件头这条 'use strict' 是拆分为多文件后补的：原单文件的 directive 只作用于单个 script，
      拆开后每个文件各声明一次，才能保持与原来一致的严格模式（行为不变）。
   ========================================================================== */
'use strict';

/* ------- 故障转移（task-56）：主家挂了按这个链往下切（直接花钱，必须能看见/能改） ------- */
function foModelOf(prov, mid) {
  var ms = (prov && prov.models) || [];
  for (var i = 0; i < ms.length; i++) { if (ms[i].id === mid) { return ms[i]; } }
  return null;
}
function loadFailover(opts) {
  opts = opts || {};
  return get('/api/ai/failover').then(function (d) {
    // 🔴 task-111 根因修复：**内存里的 chain 属于用户**，服务端视图不许覆盖它。
    //    以前无条件 S.fo = d，而 loadFailover 会在【设为主家】【+ 获取可用模型】之后被调用，

    //    只有两种情况采纳服务端的 chain：
    //      ① 首次进入（内存里还没有 chain）
    //      ② opts.takeChain（刚保存成功，服务端 == 我们刚提交的）
    //    其余字段（providers / today_count / last / explicit）照常刷新 —— 比如刚拉到的新模型要能显示。
    var localChain = (S.fo && S.fo.chain) || null;
    if (!opts.takeChain && localChain && localChain.length) {
      d = Object.assign({}, d, { chain: localChain });
    }
    S.fo = d;
    try {
      renderFailover();
    } catch (e) {                       // 渲染抛错也要看得见，不能停在「加载中…」
      console.error('renderFailover 抛错：', e);
      patchHtml($('#foBody'), '<div class="empty">故障转移块渲染失败：' + esc(e && e.message || e)
        + '<br><span class="hint">（其它功能不受影响，把这句话发给开发者即可）</span></div>')
;
    }
  }).catch(function (e) {
    console.error('loadFailover 失败：', e);
    patchHtml($('#foBody'), '<div class="empty">读不到故障转移配置：' + esc(e.message) + '</div>');
  });
}
/* 🔴 2026-10-11：故障转移每行的时长 —— 用户**显式配过**的值（空 = 没配，走回退）。
   数据源是 providers[].models[].ttfb_timeout（模型级），这就是 brain._ttfb_of 最优先那一级。 */
function foTtfbUser(c) {
  /* 🔴 2026-10-11：**链项级最优先** —— 用户在这一行填的值存在 failover.chain[i].ttfb_timeout。
     以前只看 providers 里的模型级，而同一个模型在链里出现多次时模型级只有一个值
     （互相覆盖），于是"我写 50s 保存后又变成了 15s"。 */
  try {
    if (c && c.ttfb_timeout) { return c.ttfb_timeout; }
    var ps = (S.ai || {}).providers || [];
    for (var i = 0; i < ps.length; i++) {
      if (ps[i].id !== c.provider) { continue; }
      var ms = ps[i].models || [];
      for (var j = 0; j < ms.length; j++) {
        if (ms[j].id === c.model) { return ms[j].ttfb_timeout || ''; }
      }
    }
  } catch (e) {}
  return '';
}
/* 实际会用的秒数：模型级 > 服务商级 > 全局 ai.ttfb_timeout（默认 15）—— 与后端 _ttfb_of 同口径。
   放在 placeholder 里，用户一眼就知道「留空到底是多少」，不用猜。 */
function foTtfbEff(c) {
  /* 实际会用的秒数 = 链项级 > 模型级 > 服务商级 > 全局 ai.ttfb_timeout（默认 15）。
     与后端 aux_chain.ttfb_of 同口径。放在 placeholder 里，用户一眼看到"留空是多少"。 */
  try {
    if (c && c.ttfb_timeout) { return c.ttfb_timeout; }
    var ps = (S.ai || {}).providers || [];
    for (var i = 0; i < ps.length; i++) {
      if (ps[i].id !== c.provider) { continue; }
      var ms = ps[i].models || [];
      for (var j = 0; j < ms.length; j++) {
        if (ms[j].id === c.model && ms[j].ttfb_timeout) { return ms[j].ttfb_timeout; }
      }
      if (ps[i].ttfb_timeout) { return ps[i].ttfb_timeout; }
    }
    return (S.ai || {}).ttfb_timeout || (S.ai || {}).ttfb_timeout_effective || 15;
  } catch (e) { return 15; }
}
/* 全局兜底秒数（config.yaml 的 ai.ttfb_timeout，后端回给前端；拿不到就 15） */
function foTtfbGlobal() {
  var v = (S.ai || {}).ttfb_timeout_effective;
  if (!(typeof v === 'number' && v > 0)) { v = (S.ai || {}).ttfb_timeout; }
  return (typeof v === 'number' && v > 0) ? v : 15;
}
/* 拖拽中的来源行下标（-1 = 没在拖）。必须是模块级：委托的处理函数每次渲染都会换成新闭包，
   闭包里的局部变量存不住“拖动中途”这个状态。 */
var foDragFrom = -1;
function renderFailover() {
  var d = S.fo || {}, provs = d.providers || [];
  (d.chain || []).forEach(function (c) { if (!c) { return; } c.name = c.name || c.provider || '?'; });

  //    改了 active_model 之后提示对了、后端也存了，可**这行显示不变**（拿的是链里那条旧记录）。
  //    brain.py 的注释写明「active 用 active_model」-> chain[0].model 在运行时是**冗余**的。
  //    ⭐ 修法（单一来源）：主家那行的**服务商/模型都只认 active_provider / active_model**；
  //       改的时候也只改 active_model（**不写 chain[0]**，否则就是维护两个源，迟早再不一致）。
  //       ⚠️ 拖拽/上移仍然只操作 chain（那是"顺序"，不是"当前模型"）✓
  var actPid = (S.ai || {}).active_provider || '';
  var actModel = (S.ai || {}).active_model || '';
  var rows = (d.chain || []).map(function (c, i) {
    var pid = (i === 0 && actPid) ? actPid : c.provider;
    var selModel = (i === 0) ? actModel : c.model;
    var prov = provs.filter(function (p) { return p.id === pid; })[0] || { models: [] };
    if (i === 0) { c = Object.assign({}, c, { name: prov.name || pid, provider: pid, model: selModel }); }
    // 🔴 2026-10-18：下拉只放**已启用且厂商仍返回**的模型（后端 /api/ai/models 同一份口径）。
    //    当前值如果已经失效，**不能静默换成第一个** —— 补一条 selected 的说明 option并整行标红，
    //    让用户自己改选/移除；否则用户以为没事，运行时才 404。
    var validList = prov.models || [];
    var validIds = validList.map(function (m) { return m.id; });
    var isMissing = (i === 0) ? !!d.active_model_missing : !!c.model_missing;
    if (!isMissing && selModel && validIds.indexOf(selModel) < 0) { isMissing = true; }
    var missWhy = ((i === 0) ? d.active_model_missing_reason : c.missing_reason)
      || '模型已不存在（厂商列表里没有）';
    var opts = validList.map(function (m) {
      return '<option value="' + esc(m.id) + '"' + (m.id === selModel ? ' selected' : '') + '>'
        + esc(m.name || m.id) + (m.enabled ? '' : '（已停用）') + '</option>';
    }).join('');
    if (isMissing && selModel) {
      opts = '<option value="' + esc(selModel) + '" selected>' + esc(selModel)
        + '（模型已不存在）</option>' + opts;
    }
    var missBadge = isMissing
      ? ('<span class="fo-bad" data-fobad="1" title="' + esc(missWhy + '；请改选或移除这一行，否则运行时会 404')
         + '">模型已不存在</span>')
      : '';
    return '<div class="fo-row' + (i === 0 ? ' fo-main' : '') + (isMissing ? ' is-missing' : '')
      + '"' + (i === 0 ? '' : ' draggable="true"') + (isMissing ? ' data-missing="1"' : '')
      + ' data-forow2="' + i + '"><span class="fo-tag">' + (i === 0 ? '主家' : '备用 ' + i) + '</span>'
      + (i === 0
          ? '<b style="min-width:92px">' + esc(c.name || c.provider) + '</b>'
            // 🔴 task-149③：**解开**主家那行的模型下拉 —— 原来锁着（注释写"在下面那张表里改"），
            //    而那张表的【当前】列要去掉 -> 这里就成了**唯一**的"改当前模型"入口。
            //    语义：**只改 active_model，不改服务商、不动故障转移链** ✓
            + '<select class="input" data-fosel="' + i + '" data-foprov="' + esc(c.provider)
            + '" data-fomain="1" title="改当前模型（只改模型，不改服务商、不动下面的顺序）">'
            + opts + '</select>'
          : '<select class="input" data-foprovsel="' + i + '" style="max-width:150px">'
            + provOptionList(c.provider, '') + '</select>'   // 🔴 和 aux 同一个来源
            + '<select class="input" data-fosel="' + i + '" data-foprov="' + esc(c.provider) + '">'
            + opts + '</select>')
      + missBadge
      + ''
      /* 🔴 2026-10-11（用户要求）：**每个模型后面显示/可改它自己的时长**。
         语义 = 首字节超时（brain._ttfb_of 三级回退的最优先一级：模型级 > 服务商级 > 全局）。
         留空 = 不写这个键 -> 走后面两级，与加它之前一字不差。 */
      + '<input class="input" type="number" min="1" max="300" step="1" data-fotmo="' + i + '"'
      + ' data-foprov2="' + esc(c.provider) + '"'
      + ' placeholder="' + esc(foTtfbEff(c)) + '"'
      + ' value="' + esc(foTtfbUser(c)) + '"'
      + ' style="max-width:76px" title="首字节超时（秒）：这么久一个 chunk 都没来就换下一家。'
      + '留空 = 用默认（占位符显示的就是当前会用的秒数）">'
      + (i > 0 ? '<button class="sec mini" data-foup="' + i + '" title="和上一项交换位置（不改主家）">↑ 上移</button>'
                + '<button class="sec mini" data-fomake="' + i + '" title="把它设成主服务商（会真的切换）">设为主家</button>'
                + '<button class="sec mini" data-fodel="' + i + '">移除</button>'
                + '<span class="fo-grip" title="按住拖动可以插入到任意位置">⠿</span>' : '')
      + '</div>';
  }).join('');
  // failover:last 的字段由 brain.py 写：{ts,date,count_today,from,from_model,to,to_model,reason}
  // 以前这里字段名对不上 -> 界面显示成一个"?"（看着像坏了）；取不到就明说「没有记录」。
  var last = '';
  try {
    var j = d.last ? JSON.parse(d.last) : null;
    if (j && j.to) {
      last = '，上次切到 ' + j.to + (j.to_model ? (' / ' + j.to_model) : '')
        + (j.ts ? ('（' + klWhen(j.ts).slice(11, 16) + '）') : '');
    } else {
      last = '，上次切换：没有记录';
    }
  } catch (e) { last = '，上次切换：没有记录'; }

  var defRow = '<div class="fo-row" style="gap:8px;align-items:center">'
    + '<span class="fo-tag" style="background:var(--panel)">默认</span>'
    + '<span class="hint u-m0">主回复默认时长（新加的模型都用它）</span>'
    + '<input class="input" type="number" min="1" max="300" step="1" id="foDefTmo"'
    + ' placeholder="' + esc(String(foTtfbGlobal())) + '"'
    + ' value="' + esc((S.ai && S.ai.ttfb_timeout) ? String(S.ai.ttfb_timeout) : '') + '"'
    + ' style="max-width:76px;min-width:0" title="没单独配过的模型都用这个秒数。留空 = 用 config.yaml 的值">'
    + '<span class="hint u-m0">秒</span></div>';
  patchHtml($('#foBody'), defRow + (rows || '<div class="empty">没有可用的服务商</div>')
    + '<div class="hint" style="margin-top:10px">今天已经切换 <b>' + esc(String(d.today_count || '0'))
    + '</b> 次' + esc(last) + '。主服务商失败时按上面的顺序往下切。'
    + '<br>调整顺序：<b>直接拖动</b>某一行到目标位置，或点【↑ 上移】；想让某家当主服务商点【设为主家】。'
    + '改完记得点下面的【保存故障转移顺序】。</div>')


;
  $('#foHint').textContent = (d.explicit ? '（你设置的顺序）' : '（当前是按默认规则算的，改了才会写进配置）')
    + (S.foDirty ? ' · ⚠️ 有**还没保存**的顺序改动 —— 点下面【保存故障转移顺序】才会写进配置' : '');
  // 🔴 关键修复（task-94）：model 下拉的改动**必须写回 S.fo.chain**。
  //    以前这里是空的（只留了"不做贵模型提示"的注释）-> 用户选的模型**只存在于 DOM**，
  //    而【↑ 上移】/拖动/设为主家 之后都会 renderFailover() 按 S.fo.chain 重建 DOM

  //    现在 chain 是唯一状态源，任何重排都不会碰用户选的模型。
  // 🔴 2026-12-06（审计 A01）：以下这几段原来是 $$('#foBody …').forEach(addEventListener) ——
  //    每重绘一次就**再挂一遍**监听（patchHtml 内容没变时节点根本不会被换掉），
  //    于是「上移 / 设为主家 / 改模型 / 拖动 / 移除」点一次会发 N 个写请求（N = 重绘次数）。
  //    ⭐ 全部改成**容器委托**：#foBody 只注册一次，处理函数随每次渲染替换成最新闭包。
  var foBody = $('#foBody');
  // 🔴 task-149③：主家那行的模型下拉 -> **改当前模型**（只改模型；服务商/链都不动）
  bindDelegated(foBody, 'change', '[data-fosel]', function (ev, sel) {
    var i0 = Number(sel.getAttribute('data-fosel'));
    if (i0 === 0 || sel.hasAttribute('data-fomain')) {
      var pid = sel.getAttribute('data-foprov');
      var mid = sel.value;
      sel.disabled = true;                    // 防连点（成功后会被重渲染覆盖）
      send('PUT', '/api/ai/settings', { active_provider: pid, active_model: mid }).then(function (nd) {
        S.ai = nd;                            // active_model 就是新值 -> 下面两处重渲染都会显示它 ✓
        afterWrite('当前模型已改为 ' + mid + '（服务商和故障转移顺序都没动）');
        renderFailover();                     // ⭐ 主家那行立刻显示新值（不靠 chain 里的旧记录）
        return loadFailover({ takeChain: true });
      }).catch(function (e) {
        toast('改当前模型失败：' + e.message, 'bad');
        sel.disabled = false;
        return loadFailover({ takeChain: true });
      });
      return;
    }
    var c = ((S.fo || {}).chain || [])[i0];
    if (!c) { return; }
    c.model = sel.value;                    // 只改这一个字段，别的都不动
    delete c.model_missing; delete c.missing_reason;   // 用户已改选 -> 标红立刻消失
    S.foDirty = true;                       // 改了就要能被保存、也不能被服务端视图覆盖
    var row = sel.parentNode || null;
    if (row && row.classList) {
      row.classList.remove('is-missing');
      row.removeAttribute('data-missing');
      var bad = row.querySelector ? row.querySelector('[data-fobad]') : null;
      if (bad && bad.parentNode) { bad.parentNode.removeChild(bad); }
    }
  });
  bindDelegated(foBody, 'change', '[data-foprovsel]', function (ev, sel) {
    var i = Number(sel.getAttribute('data-foprovsel'));
    var provs2 = (S.fo || {}).providers || [];
    var p = provs2.filter(function (x) { return x.id === sel.value; })[0] || { models: [] };
    // 换厂商 -> 模型下拉跟着刷新。⚠️ **新家也有这个模型就别动用户选的**，
    //    只有确实没有时才落到这家第一个（这才是"用户主动换厂商"该有的语义）。
    var c = ((S.fo || {}).chain || [])[i];
    if (!c) { return; }
    var keep = c.model;
    var has = (p.models || []).some(function (m) { return m.id === keep; });
    c.provider = sel.value;
    if (!has) { c.model = ((p.models || [])[0] || {}).id || ''; }
    delete c.model_missing; delete c.missing_reason;
    S.foDirty = true;
    c.name = p.name || sel.value;
    renderFailover();
  });
  bindDelegated(foBody, 'click', '[data-foup]', function (ev, b) {
    var i = Number(b.getAttribute('data-foup')), ch = (S.fo || {}).chain || [];
    if (i < 1 || i >= ch.length) { return; }
    var t = ch[i - 1]; ch[i - 1] = ch[i]; ch[i] = t;   // 只和上一项交换，不动主家、不动其它字段
    S.foDirty = true;
    renderFailover();
  });
  // 【设为主家】= 明确的"换主服务商"入口（真的切 active，不是只改显示）
  bindDelegated(foBody, 'click', '[data-fomake]', function (ev, b) {
    makePrimary(((S.fo || {}).chain || [])[Number(b.getAttribute('data-fomake'))]);
  });
  // 拖拽排序（HTML5 原生拖拽，零依赖）：主家行不给 draggable，所以拖不动
  // ⚠️ dragFrom 放**模块级**：委托的处理函数每次渲染都会换，闭包里的变量不能用来记中途状态。
  bindDelegated(foBody, 'dragstart', '[data-forow2]', function (e, row) {
    foDragFrom = Number(row.getAttribute('data-forow2'));
    if (foDragFrom === 0) { e.preventDefault(); return; }     // 主家固定
    row.classList.add('dragging');
    if (e.dataTransfer) { e.dataTransfer.effectAllowed = 'move'; }
  });
  bindDelegated(foBody, 'dragend', '[data-forow2]', function (e, row) {
    row.classList.remove('dragging');
  });
  bindDelegated(foBody, 'dragover', '[data-forow2]', function (e, row) {
    if (foDragFrom < 1) { return; }
    e.preventDefault();
    row.classList.add('drop-target');
  });
  bindDelegated(foBody, 'dragleave', '[data-forow2]', function (e, row) {
    row.classList.remove('drop-target');
  });
  bindDelegated(foBody, 'drop', '[data-forow2]', function (e, row) {
    e.preventDefault();
    row.classList.remove('drop-target');
    var to = Number(row.getAttribute('data-forow2'));
    if (foDragFrom < 1 || to < 1 || foDragFrom === to) { return; }   // 不能插到主家前面
    var ch = (S.fo || {}).chain || [];
    var moved = ch.splice(foDragFrom, 1)[0];
    ch.splice(to, 0, moved);            // 只挪位置：对象本身（含 model）跟着走
    S.foDirty = true;
    renderFailover();      // 沿用"点保存才写盘"
  });
  bindDelegated(foBody, 'click', '[data-fodel]', function (ev, b) {
    var ch2 = (S.fo || {}).chain || [];
    ch2.splice(Number(b.getAttribute('data-fodel')), 1);
    S.foDirty = true;
    renderFailover();
  });
}
/* 把某个服务商设成主家 = 真的切 active provider（只改 UI 显示会更糟），
   换完 afterWrite 会把「服务商」块的「当前」标记一起刷新。
   task-111：设为主家 = **只把这一家挪到链首**，其余行相对顺序不动（服务端会把不在链里的 active 插到第 0 位）。 */
function makePrimary(item) {
  if (!item || !item.provider) { return; }
  send('PUT', '/api/ai/settings', { active_provider: item.provider, active_model: item.model || '' })
    .then(function (nd) {
      S.ai = nd;
      S.aiEdit = item.provider;               // 下面的模型表也跟着切到新主家
      var ch = (S.fo && S.fo.chain) || [];
      var at = -1;
      for (var i = 0; i < ch.length; i++) { if (ch[i] && ch[i].provider === item.provider) { at = i; break; } }
      if (at > 0) { ch.unshift(ch.splice(at, 1)[0]); S.foDirty = true; }
      afterWrite('主家已切换为 ' + (item.name || item.provider)
        + ' / ' + (item.model || '（用它默认模型）'));
      loadFailover();                         // 只刷新 providers / 统计；chain 用内存里的
    })
    .catch(function (e) { toast('切换主家失败：' + e.message, 'bad'); loadFailover(); });
}


function saveFailover() {
  var chain = $$('#foBody [data-fosel]').map(function (s) {
    var _i = Number(s.getAttribute('data-fosel'));
    var _t = $('#foBody [data-fotmo="' + _i + '"]');
    var _v = _t ? parseFloat(_t.value) : NaN;
    var rec = { provider: s.getAttribute('data-foprov'), model: s.value };
    /* 🔴 2026-10-11：把这一行配的时长一起提交（后端落进 providers[].models[].ttfb_timeout）。
       非法/空 -> **不带这个键**（= 清掉模型级设置、走服务商级/全局回退）。 */
    if (isFinite(_v) && _v >= 1 && _v <= 300) { rec.ttfb_timeout = Math.round(_v * 10) / 10; }
    return rec;
  });
  /* 需求 8：主回复默认时长一起提交（顶层 ttfb_timeout） */
  var _dt = $('#foDefTmo') ? parseFloat($('#foDefTmo').value) : NaN;
  S.ai = S.ai || {};
  if (isFinite(_dt) && _dt >= 1 && _dt <= 300) { S.ai.ttfb_timeout = Math.round(_dt * 10) / 10; }
  else { delete S.ai.ttfb_timeout; }
  if (!chain.length) {
    confirmDialog({
      title: '⚠️ 这会清空故障转移顺序',
      body: '现在一条都没有。<br>保存后<b>机器人就只按默认规则走</b>（不再按你设的顺序）。<br>确定要清空吗？',
      okText: '清空并保存', danger: true
    }).then(function (ok) { if (ok) { _doSaveFailover(chain); } });
    return;
  }
  _doSaveFailover(chain);
}
function _doSaveFailover(chain) {
  var wasExplicit = !!(S.fo && S.fo.explicit);
  /* 审计 A22：按钮不再裸 disabled —— asAction 同时管在途锁（连点只有一次请求）+ 转圈换文案 + 一定恢复。 */
  var act = asAction($('#foSave'), '保存中…');
  if (!act) { return; }                        // 已有请求在途：这次点击直接忽略

  var chainErr = null, defErr = null, view = null;
  var pChain = send('PUT', '/api/ai/failover', { chain: chain }).then(
    function (r) { view = r; }, function (e) { chainErr = e; });
  var pDef = send('PUT', '/api/ai/settings', { ttfb_timeout: (S.ai && S.ai.ttfb_timeout) || 0 }).then(
    function () { }, function (e) { defErr = e; });   /* 留空也发：0 = 清掉 */
  return Promise.all([pChain, pDef]).then(function () {
    var defMsg = (defErr && defErr.message) || String(defErr || '未知错误');
    if (!chainErr) {
      S.fo = view.view;           // 保存成功 -> 服务端就是真相
      S.foDirty = false;          // 脏标记清掉（提示语也跟着消失）
      renderFailover();
    }
    act.end();                    // 先无条件恢复按钮，再给结论（结论用 toast 走各自的 kind）
    var chainTxt = chain.length
      ? chain.map(function (c) { return c.provider + '/' + c.model; }).join(' → ')
      : '（已清空，回到按默认规则算）';
    if (!chainErr && !defErr) {
      afterWrite('故障转移顺序已保存：' + chainTxt
        + (wasExplicit ? '' : ' · ⚠️ 这条顺序原来是根据默认规则算的，现在已固化为你设置的（以后不再自动跟着变）'));
      return;
    }
    if (!chainErr) {
      afterWrite();               // 链确实存了 -> 缓存照清、列表照刷，只是不给它一条“全成功”的文案
      toast('故障转移顺序已保存（' + chainTxt + '），但「主回复默认时长」没存上：' + defMsg
        + ' —— 把那个数字改一下、再点一次保存即可', 'warn');
      return;
    }
    toast('保存失败：' + ((chainErr && chainErr.message) || chainErr)
      + (defErr ? ('；另外「主回复默认时长」也没存上：' + defMsg) : ''), 'bad');
  });
}
