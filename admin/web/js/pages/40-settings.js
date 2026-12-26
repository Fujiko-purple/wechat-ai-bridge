/* ==========================================================================
   pages/40-settings.js —— 模型设置（服务商/辅助链/模型链/模型选择面板/探测）
   来源：原 admin/web/app.js 第 3605-4961 行（共 1357 行），按原文件顺序原样切出，逻辑零改动。
   加载顺序见 admin/web/index.html；经典 script（非 ES module / 无构建）。
   ⚠️ 文件头这条 'use strict' 是拆分为多文件后补的：原单文件的 directive 只作用于单个 script，
      拆开后每个文件各声明一次，才能保持与原来一致的严格模式（行为不变）。
   ========================================================================== */
'use strict';


/* ------------------------------------------------------------------ 模型设置 */
function markAiDirty(on) {
  S.aiDirty = !!on;

  //    所以这一节自己也要亮「未保存」（两处同步，同一份状态）。
  var txt = on ? '● 有未保存的改动' : '';
  $('#aiDirty').textContent = txt;
  if ($('#aiSearchDirty')) { $('#aiSearchDirty').textContent = on ? '● 有未保存的改动' : ''; }

  try {
    var _ds = document.querySelectorAll('[data-auxdirty]');
    for (var _di = 0; _di < _ds.length; _di++) {
      _ds[_di].textContent = on ? '● 有未保存的改动（点右边的按钮保存）' : '';
      _ds[_di].style.color = on ? 'var(--warn-fg)' : '';
    }
  } catch (e) { /* 提示失败不影响保存 */ }
}
function providerById(id) {
  var list = (S.ai || {}).providers || [];
  for (var i = 0; i < list.length; i++) { if (list[i].id === id) return list[i]; }
  return null;
}

function provChoices() {
  var a = ((S.ai || {}).providers) || [];
  var src = a.length ? a : (((S.fo || {}).providers) || []);
  return (src || []).filter(function (p) { return p && p.enabled !== false; });
}
/* 选项列表；已存的选择指向停用/已删的家时**不许静默消失**（照 renderFailover 的规矩：
   补一个说明真相的 option 钉住它，让用户看见并自己改，而不是浏览器偷偷替他选成第一个）。 */
function provOptionList(selectedPid, placeholder) {
  var cs = provChoices();
  var head = placeholder ? '<option value="">' + esc(placeholder) + '</option>' : '';
  if (selectedPid && !cs.some(function (x) { return x.id === selectedPid; })) {
    var full = providerById(selectedPid) || {};
    head += '<option value="' + esc(selectedPid) + '" selected>' + esc(full.name || selectedPid)
      + '（已停用或已删）</option>';
  }
  return head + cs.map(function (x) {
    return '<option value="' + esc(x.id) + '"' + (x.id === selectedPid ? ' selected' : '') + '>'
      + esc(x.name || x.id) + '</option>';
  }).join('');
}
/* 正在编辑的那家：默认 = 当前服务商 */
function editingProvider() {
  var d = S.ai || {};
  return providerById(S.aiEdit) || providerById(d.active_provider)
    || (d.providers || [])[0] || null;
}

var AUX_ROWS = [
  { key: 'summary', name: '摘要压缩（后台）', hint: '后台把久远的对话压成备忘（不属于主链）' },
  { key: 'digest', name: '群成员动态（后台）', hint: '定时汇总群友在聊什么（不属于主链）' },
  { key: 'plan', name: '检索规划', hint: '回复前判断要不要查知识库、用什么词查（独立单次调用，「跟故障转移顺序」= 用链头那家）' },
  { key: 'toolplan', name: '工具规划', hint: '主回复前判断要不要调用 search / web_search（原生 tools；默认 6s）' },
  { key: 'memory', name: '记忆判断', hint: '发送成功后判断这一轮要不要写记忆（save_memory；默认 8s）' }
];
var AUX_FB_TITLE = '不勾 = 失败就失败（不花主链的钱）；勾上 = 一定成功，但可能用主链（含公益站）';


/* 2026-10-18（搜索供应商链）：页面这一块有两个状态来源，全部以服务端为准：
   · SEA_KEYS   三家 Key 配没配（服务端只回 has_*_key，绝不回明文）
   · 链本身     每次改动**立即 PUT search_chain**（下一轮搜索生效，不用重启），成功后重拉设置
   链的顺序 = 优先级；type=model 是「模型链兜底」项（用下面第 1/2/3 家模型）。 */
var SEA_CHAIN_TYPES = ['tavily', 'exa', 'parallel', 'model'];
var SEA_CHAIN_LABEL = { tavily: 'Tavily', exa: 'Exa', parallel: 'Parallel', model: '模型链' };
var SEA_CHAIN_MAX = 4;
var SEA_KEYS = { tavily: false, exa: false, parallel: false };
/* 三家 Key 面板的元数据（输入框 / 保存 / 清除 / 状态 / 字段名 / 脱敏标记 / 前端预校验） */
var SEA_KEY_META = {
  tavily: {
    label: 'Tavily', input: '#seaTavilyKey', save: '#seaTavilySave',
    clear: '#seaTavilyClear', state: '#seaTavilyState', field: 'tavily_api_key',
    placeholder: 'tvly-...', mask: 'tvly-***',
    check: function (k) { return k.indexOf('tvly-') === 0 && k.length > 5; }
  },
  exa: {
    label: 'Exa', input: '#seaExaKey', save: '#seaExaSave',
    clear: '#seaExaClear', state: '#seaExaState', field: 'exa_api_key',
    placeholder: 'UUID（36 位，含 -）', mask: 'exa-***',
    check: function (k) { return k.length === 36 && k.indexOf('-') >= 0; }
  },
  parallel: {
    label: 'Parallel', input: '#seaParallelKey', save: '#seaParallelSave',
    clear: '#seaParallelClear', state: '#seaParallelState', field: 'parallel_api_key',
    placeholder: '40+ 位字母数字', mask: '***',
    check: function (k) { return k.length >= 40 && /^[A-Za-z0-9_-]+$/.test(k); }
  }
};

function renderSeaProvChain(d) {
  /* 搜索供应商链的**唯一渲染点**：第 1/2/3/4 家 + 「+ 加一家」；顺序 = 优先级。 */
  var host = $('#seaProvChainRows');
  if (!host) { return; }
  var chain = ((d && d.search_chain) || []).filter(function (x) {
    return x && SEA_CHAIN_TYPES.indexOf(String(x.type || '')) >= 0;
  }).map(function (x) { return { type: String(x.type), configured: !!x.configured }; });
  if (!chain.length) { chain = [{ type: 'model', configured: true }]; }
  var used = chain.map(function (x) { return x.type; });
  patchHtml(host, (chain.map(function (it, i) {
    var opts = SEA_CHAIN_TYPES.map(function (t) {
      /* 已经被别家占用的类型置灰（后端也去重；这里先挡住，避免「选完少一家」的意外） */

      var dis = '';
      return '<option value="' + esc(t) + '"' + (t === it.type ? ' selected' : '') + dis + '>'
        + esc(SEA_CHAIN_LABEL[t]) + '</option>';
    }).join('');
    var state, warn = false;
    if (it.type === 'model') {
      state = '（兜底，用下面第 1/2/3 家模型）';
    } else if (it.configured) {
      state = '已配置 Key';
    } else {
      state = '⚠️ 未配置 Key（这一家会被跳过）';
      warn = true;
    }
    return '<div class="sea-chain-row" data-seachainrow="' + i + '">'
      + '<span class="hint" style="margin:0;min-width:42px">第' + (i + 1) + '家</span>'
      + '<select class="input" data-seachaintype="' + i + '" style="max-width:170px">' + opts + '</select>'
      + '<span class="hint" data-seachainstate="' + i + '" style="margin:0'
      + (warn ? ';color:var(--warn-fg)' : '') + '">' + esc(state) + '</span>'
      + (chain.length > 1
        ? '<button class="btn-dashed u-fs-xs" data-seachaindel="' + i + '">删除</button>'
        : '')
      + '</div>';
  }).join('')))


;
  var add = $('#seaChainAdd');
  if (add) {
    add.disabled = chain.length >= SEA_CHAIN_MAX;
    add.textContent = chain.length >= SEA_CHAIN_MAX
      ? '已达上限（' + SEA_CHAIN_MAX + ' 家）' : '+ 加一家';
  }
  var hint = $('#seaChainHint');
  if (hint) {
    var hasModel = used.indexOf('model') >= 0;
    hint.textContent = '顺序即优先级（最多 ' + SEA_CHAIN_MAX + ' 家）。'
      + (hasModel ? '最后一家「模型链」会用下面第 1/2/3 家模型兜底。'
        : '当前链里没有「模型链」：外部搜索全部失败就直接说查不到。');
  }
  /* 事件委托：行会重绘，逐个绑会随重绘丢（踩过）。 */
  host.onchange = function (ev) {
    var idx = ev.target && ev.target.getAttribute ? ev.target.getAttribute('data-seachaintype') : null;
    if (idx === null || idx === undefined || idx === '') { return; }
    var _sel = ev.target.value;
    var next = used.slice();
    var _dup = next.indexOf(_sel);
    next[Number(idx)] = _sel;
    if (_dup >= 0 && _dup !== Number(idx)) {
      next[_dup] = used[Number(idx)];   /* 两行交换：选已占用的类型 = 交换位置 */
    }
    saveSeaChain(next, '搜索链已更新');
  };
  host.onclick = function (ev) {
    var idx = ev.target && ev.target.getAttribute ? ev.target.getAttribute('data-seachaindel') : null;
    if (idx === null || idx === undefined || idx === '') { return; }
    var next = used.slice();
    next.splice(Number(idx), 1);
    saveSeaChain(next, '已移除这一家');
  };
  /* 模型链面板：链里没有 model 项时置灰（数据仍然保留，加回来立即生效） */
  var panel = $('#seaModelPanel');
  if (panel) {
    var muted = !hasModel;
    panel.classList.toggle('sea-muted', muted);
    Array.prototype.forEach.call(
      panel.querySelectorAll('#seaProv,#seaModel,#seaTmo,#seaChainRows input,#seaChainRows select,#seaChainRows button'),
      function (el) { el.disabled = muted; });
  }
}

function saveSeaChain(types, msg) {
  /* 链的**唯一写入口**：只发 search_chain —— 绝不覆盖模型链（provider/model/chain）。 */
  var chain = (types || []).map(function (t) { return { type: t }; });
  return send('PUT', '/api/search/settings', { search_chain: chain }).then(function () {
    if (msg) { toast(msg + '（下一轮搜索生效）', 'ok'); }
    return renderSearchSettings();
  }).catch(function (e) { toast('保存搜索链失败：' + e.message, 'bad'); });
}

function addSeaChainRow() {
  /* 加一家：优先插在「模型链」兜底项**前面**（新供应商先试、兜底永远最后）；
     新行默认选第一个还没用过的类型，全用过了才加「模型链」。 */
  var host = $('#seaProvChainRows');
  if (!host) { return; }
  var current = Array.prototype.slice.call(host.querySelectorAll('[data-seachaintype]'))
    .map(function (s) { return s.value; });
  if (current.length >= SEA_CHAIN_MAX) { toast('最多 ' + SEA_CHAIN_MAX + ' 家', 'bad'); return; }
  var fresh = null;
  for (var i = 0; i < SEA_CHAIN_TYPES.length; i++) {
    if (current.indexOf(SEA_CHAIN_TYPES[i]) < 0) { fresh = SEA_CHAIN_TYPES[i]; break; }
  }
  if (!fresh) { return; }
  var next = current.slice();
  var modelAt = next.indexOf('model');
  if (fresh !== 'model' && modelAt >= 0) { next.splice(modelAt, 0, fresh); }
  else { next.push(fresh); }
  saveSeaChain(next, '已加一家');
}

function renderSeaKeyBoxes(d) {
  /* 三家 Key 面板：只显示「配没配」+ 脱敏标记，输入框永远清空（绝不回显明文）。 */
  SEA_KEYS = { tavily: !!(d && d.has_tavily_key), exa: !!(d && d.has_exa_key),
               parallel: !!(d && d.has_parallel_key) };
  Object.keys(SEA_KEY_META).forEach(function (kind) {
    var m = SEA_KEY_META[kind], on = !!SEA_KEYS[kind];
    var inp = $(m.input);
    if (inp) {
      inp.value = '';
      inp.placeholder = on ? '已配置，输入新 Key 可替换' : m.placeholder;
    }
    var st = $(m.state);
    if (st) { st.textContent = on ? ('已配置（' + m.mask + '）') : '未配置'; }
    var cl = $(m.clear);
    if (cl) { cl.hidden = !on; }
    var box = document.querySelector('[data-seakey="' + kind + '"]');
    if (box) { box.classList.toggle('is-on', on); }
  });
}

function saveSeaKey(kind) {
  /* 保存一家 Key：前端先挡明显坏的格式，后端再校验一遍（坏 Key 不落盘）。 */
  var m = SEA_KEY_META[kind];
  if (!m) { return; }
  var inp = $(m.input);
  if (!inp) { return; }
  var key = String(inp.value || '').trim();
  if (!key || !m.check(key)) {
    toast(m.label + ' Key 格式不对' + (kind === 'tavily' ? '：应以 tvly- 开头'
      : kind === 'exa' ? '：应为 36 位 UUID 形状（含 -）'
        : '：应为 40 位以上字母数字（可含 - _）'), 'bad');
    try { inp.focus(); } catch (e) { /* 元素可能不在 */ }
    return;
  }
  /* 审计 A22：裸 btn.disabled -> asAction */
  var act = asAction($(m.save), '保存中…');
  if (!act) { return; }
  var payload = {};
  payload[m.field] = key;
  send('PUT', '/api/search/settings', payload)
    .then(function () {
      inp.value = '';
      toast(m.label + ' Key 已保存（下一轮搜索生效，不用重启）', 'ok');
      return renderSearchSettings();
    })
    .catch(act.fail('保存失败'))
    .then(function () { act.end(); });
}

function clearSeaKey(kind) {
  var m = SEA_KEY_META[kind];
  if (!m) { return; }
  confirmDialog({
    title: '清除 ' + m.label + ' Key？',
    body: '清除后链里这一家会被跳过（链本身和其它配置都保留）。下一轮搜索生效。',
    okText: '清除', danger: true
  }).then(function (yes) {
    if (!yes) { return; }
    var payload = {};
    payload[m.field] = '';
    send('PUT', '/api/search/settings', payload).then(function () {
      toast(m.label + ' Key 已清除（下一轮搜索生效）', 'ok');
      return renderSearchSettings();
    }).catch(function (e) { toast('清除失败：' + e.message, 'bad'); });
  });
}

function renderSearchSettings() {
  /* 🔴 2026-10-06：人设页「联网工具说明」卡的搜索面板 —— 读写 ai_settings.json 的
     search 段（/api/search/settings），消费点 web_tools._search_settings 每次搜索现读。
     🔴 2026-10-18（搜索供应商链）：链式 UI + 三家 Key 面板（has_tavily_key / has_exa_key /
     has_parallel_key；链是 search_chain，顺序即优先级）。 */
  return get('/api/search/settings').then(function (d) {
    var pv = $('#seaProv'), pm = $('#seaModel');
    if (!pv) { return; }
    patchHtml(pv, ('<option value="">（跟 config.yaml 的 search_*）</option>'
      + (d.providers || []).map(function (p) {
        return '<option value="' + esc(p.id) + '"' + (p.id === d.provider ? ' selected' : '') + '>'
          + esc(p.name) + (p.enabled === false ? '（已停用）' : '') + '</option>';
      }).join('')))


;
    fillSearchModels(pv.value ? pv.value : d.active_provider, d);
    pm.value = d.model || '';
    $('#seaEn').checked = !!d.enabled;
    $('#seaHint').textContent = d.provider ? '' : ('当前跟 config.yaml' + (d.active_model ? ('（主家 ' + d.active_model + ' 优先探测）') : ''));
    pv.onchange = function () { fillSearchModels(pv.value, d); };
    renderSeaChain(d);
    /* 链 / Key 面板放在 renderSeaChain 之后：它会重建备选行，必须先渲染再置灰 */
    renderSeaProvChain(d);
    renderSeaKeyBoxes(d);
  }).catch(function (e) {
    /* 🔴 2026-12-06（审计 A05）：这里原来是空 catch —— 联网搜索那整块失败时
       界面保持上次的旧值或空白，用户分不清「没配」和「读不到」。
       现在把原因写进这块自己的空位（#seaHint），并明说怎么重试。 */
    failInline($('#seaHint'), '读取失败：' + ((e && e.message) || e || '未知错误') + '（点刷新重试）');
  });
}

var SEA_ALTS = null;   /* 联网搜索备选：**前端本地状态**。null = 还没从服务端初始化。
     为什么要有它：保存后页面会重新拉一次设置，如果每次都按服务端数据重建，
     用户刚点出来的空行会被立刻冲掉（踩过「点了没反应」）。
     约定：只在 null 时用服务端数据初始化；之后一切以本地为准（刷新页面才重置）。 */

function renderSeaChain(d) {

  /* 2026-10-11：把已保存的全局默认时长填进 #seaTmo（审计：这个框以前根本不存在）seaTmoFill */
  if ($('#seaTmo')) { $('#seaTmo').value = (d && d.timeout) ? String(d.timeout) : ''; }
  var host = $('#seaChainRows');
  if (!host) { return; }
  if (SEA_ALTS === null) {
    SEA_ALTS = ((d && d.chain) || []).slice(1).filter(function (x) {
      return String((x || {}).provider || '').trim();
    });
  }
  patchHtml(host, '<div id="seaAltRows">' + SEA_ALTS.map(function (it, i) {
      return auxChainRow('search', i + 1, it, true);   /* 联网搜索也显示时长（web_tools 已读 chain[].timeout） */
    }).join('') + '</div>'
    + '<button class="btn-dashed" data-seachainadd="1" style="font-size:var(--fs-sm);margin-top:6px">+ 加一家备用</button>'
    + '<div class="hint u-mt2 u-mb0">上面那行是第 1 家（主家）；下面按顺序依次试（最多 8 家）。</div>')


;
  var mainP = function () { return $('#seaProv') ? $('#seaProv').value : ''; };
  var mainM = function () { return $('#seaModel') ? $('#seaModel').value : ''; };
  var save = function () {
    try {
      var alts = SEA_ALTS.filter(function (x) { return String((x || {}).provider || '').trim(); });
      send('PUT', '/api/search/settings', {
        provider: mainP(), model: mainM(),
        enabled: $('#seaEn') ? $('#seaEn').checked : true,
        timeout: (function () { var t = parseFloat($('#seaTmo') ? $('#seaTmo').value : ''); return (isFinite(t) && t >= 5 && t <= 300) ? t : undefined; })(),
        chain: [{ provider: mainP(), model: mainM() }].concat(alts.map(function (x) {

          var r = { provider: String(x.provider || ''), model: String(x.model || '') };
          var tv = parseFloat(x.timeout);
          if (isFinite(tv) && tv >= 1 && tv <= 300) { r.timeout = Math.round(tv * 10) / 10; }
          return r;
        }))
      }).then(function () { toast('已保存', 'ok'); afterWrite(); })
        .catch(function (e) { toast('保存失败：' + e.message, 'bad'); });
    } catch (e) { try { toast('保存失败：' + e.message, 'bad'); } catch (e2) {} }
  };
  var redraw = function () { renderSeaChain(null); };
  /* 🔴 2026-12-06（审计 A01）：这里全部改成**容器委托，只绑一次**。
     以前每次 renderSeaChain 都对"本次重建出来的行"逐个 addEventListener，而 patchHtml
     内容没变时**根本不换 DOM**（打开设置页 -> 保存一次 -> afterWrite 重绘一次，行还是那几行）->
     同一行上叠 N 个监听：改一次备选行时长会发 N 个 PUT /api/search/settings。
     ⚠️ 行号取 data-idx（auxChainRow 里从 1 开始编 -> 数组下标 = idx - 1）。 */
  bindDelegated(host, 'change', '[data-auxtmo]', function (ev, inp) {
    var k = (Number(inp.getAttribute('data-idx')) || 0) - 1;   /* idx 1 = SEA_ALTS[0] */
    if (!SEA_ALTS[k]) { return; }
    var v = parseFloat(inp.value);
    if (isFinite(v) && v >= 1 && v <= 300) { SEA_ALTS[k].timeout = Math.round(v * 10) / 10; }
    else { delete SEA_ALTS[k].timeout; inp.value = ''; }
    markAiDirty(true); save();
  });
  bindDelegated(host, 'change', '[data-auxprov]', function (ev, ps) {
    var k = (Number(ps.getAttribute('data-idx')) || 0) - 1;
    SEA_ALTS[k] = { provider: ps.value, model: '' }; redraw(); save();
  });
  bindDelegated(host, 'change', '[data-auxmodel]', function (ev, ms) {
    var k = (Number(ms.getAttribute('data-idx')) || 0) - 1;
    SEA_ALTS[k] = SEA_ALTS[k] || {}; SEA_ALTS[k].model = ms.value; save();
  });
  bindDelegated(host, 'click', '[data-auxchaindel]', function (ev, del) {
    var k = (Number(del.getAttribute('data-idx')) || 0) - 1;
    SEA_ALTS.splice(k, 1); redraw(); save();
  });
  bindDelegated(host, 'click', '[data-seachainadd]', function () {
    if (SEA_ALTS.length >= 7) {   /* 后端上限 8 是**含主家**的总数 */ try { toast('最多 8 家', 'bad'); } catch (e) {} return; }
    SEA_ALTS.push({ provider: '', model: '' }); redraw();
  });
}

function fillSearchModels(pid, d) {
  var pm = $('#seaModel');
  if (!pm) { return; }
  var p = (d.providers || []).filter(function (x) { return x.id === pid; })[0] || null;
  var cur = pm.getAttribute('data-cur') || '';
  patchHtml(pm, ('<option value="">（用这家的第一个模型）</option>'
    + ((p && p.models) || []).map(function (m) {
      return '<option value="' + esc(m) + '"' + (m === cur ? ' selected' : '') + '>' + esc(m) + '</option>';
    }).join('')))


;
}
function autosaveAuxNow(msg) {
  /* 🔴 2026-10-06：人设页嵌入的辅助任务**即时保存**（顶层具名 —— afterWrite 兜底扫描的
     enclosing 回溯要能落准）。aux 写入自带 toast 反馈，语义是「就地生效」，不需要全页刷新。 */
  send('PUT', '/api/ai/settings', { aux: collectAux() }).then(function () {
    if (msg) { toast(msg, 'ok'); }
  }).catch(function (e) { toast('辅助任务保存失败：' + e.message, 'bad'); });
}
/* 只保存一张辅助卡（具名函数 —— 测试靠「往前找具名函数」判定写操作是否走 afterWrite，
   匿名回调会被误归到嵌套的 radio 上）。2026-10-11 从 renderAux 的回调里抽出来。 */
function saveAuxCard(key, btn) {
  var one = {};
  try { one[key] = collectAux()[key]; } catch (e) { one[key] = null; }
  /* 审计 A22：裸 btn.disabled -> asAction（连点不会发两次、转圈、失败一定恢复） */
  var act = asAction(btn, '保存中…');
  if (!act) { return Promise.resolve(); }
  return send('PUT', '/api/ai/settings', { aux: one, _aux_only: key }).then(function (nd) {
    S.ai = nd;
    markAiDirty(false);
    act.end();
    afterWrite('「' + key + '」已保存');       /* 只报这一张卡（后端会打出它自己的链路） */
  }).catch(act.fail('保存失败'));
}
function renderAux(hostSel, keys, opts) {
  /* 🔴 2026-10-06 参数化（用户：人设页提示词卡旁边直接接「用哪家」选择，不用切模型页）：
     · hostSel = 渲染容器选择器（人设页各提示词卡必传；模型页已移除重复入口）
     · keys    = 只渲染哪些任务（缺省全部）
     · opts.autosave = 改动即时保存（人设页嵌入用） */
  var host = hostSel ? $(hostSel) : null;
  if (!host) { return; }
  var _keys = keys || ['summary', 'digest', 'plan', 'toolplan', 'memory'];
  var autosave = !!(opts && opts.autosave);
  var d = S.ai || {}, provs = d.providers || [], aux = d.aux || {};
  var _resolved = d.aux_resolved || {};
  patchHtml(host, (AUX_ROWS.filter(function (r) { return _keys.indexOf(r.key) >= 0; }).map(function (r) {
    var cur = aux[r.key] || {};
    var pid = cur.provider || '';
    var isChain = (cur.mode === 'chain') || (pid === '__chain__');
    /* #4（mutation 审计）：provider 空但**链里有非空项**时，后端仍会按链跑（kb_plan._use_chain / _parse_chain
       都认这种情况）—— 如果这里只按 pid 判，界面会显示「跟主家」且不渲染任何链行，用户看不见也删不掉。 */
    var _hasChainRow = Array.isArray(cur.chain) && cur.chain.some(function (x) {
      return String((x || {}).provider || '').trim(); });
    var isFixed = (!isChain && (!!pid || _hasChainRow));
    var isMain = (!isChain && !pid);   /* 跟主家：没指定任何一家 ✓ */
    var p = provs.filter(function (x) { return x.id === pid; })[0];
    var models = (p && p.models) || [];
    var _rowDef = (typeof cur.default_timeout === 'number' && cur.default_timeout > 0)
      ? cur.default_timeout : _effDef(r.key);
    var rv = _resolved[r.key] || null;
    var real = rv ? ('实际会用：' + (rv.provider_name || '—') + (rv.model ? (' / ' + rv.model) : '')) : '';
    function radio(val, label, hint, checked) {
      return '<label style="display:flex;gap:6px;align-items:flex-start;font-size:var(--fs-sm);cursor:pointer;margin:0">'
        + '<input type="radio" name="aux-' + esc(r.key) + '" data-auxkey="' + esc(r.key) + '" data-auxval="' + val + '"'
        + (checked ? ' checked' : '') + ' style="margin-top:2px">'
        + '<span>' + esc(label) + '<span class="hint u-block u-m0">' + esc(hint) + '</span></span></label>';
    }
    var body = '';
    if (isFixed) {
      /* 🔴 2026-10-09：这里从「一家」升级成「一条链」—— 第 1 家不行就换第 2 家（总时间不变，
         多家分摊同一份预算）。**不发明新模式**：chain 有内容就是链、chain 为空就是原来的
         「指定一家」；后端 kb_plan._chain() 已经按这个判，所以两边天然对齐。
         第 1 行始终同步进 provider/model，老字段继续保持可用。 */
      var _ch = (Array.isArray(cur.chain) && cur.chain.length)
        ? cur.chain : [{ provider: pid, model: cur.model || '' }];
      body = '<div style="flex-basis:100%;display:flex;flex-direction:column;gap:6px;margin-left:20px">'
        + '<span class="hint u-m0">按顺序依次试：第 1 家不行就换第 2 家（每家<b>独立</b>计时：第 1 家失败不吃掉第 2 家的时间；不填 = 默认 '
        + esc(String(_rowDef)) + 's）</span>'
        + _ch.map(function (it, i) { return auxChainRow(r.key, i, it, true, _rowDef); }).join('')
        + '<div class="u-flex-wrap">'
        + '<button class="btn-dashed u-fs-xs" data-auxchainadd="' + esc(r.key) + '">+ 加一家备用</button>'
        + '<label style="display:flex;gap:6px;align-items:center;font-size:var(--fs-sm)" title="' + esc(AUX_FB_TITLE) + '">'
        + '<input type="checkbox" data-auxfb="' + esc(r.key) + '"' + (cur.fallback_to_main === false ? '' : ' checked') + '> 失败时回落主链</label>'
        + '</div></div>';
    }

    body += '<div style="display:flex;gap:8px;align-items:center;margin-top:6px;flex-wrap:wrap">'
      + '<button class="btn-dashed u-fs-xs" data-auxsave="' + esc(r.key) + '">保存这张卡的设置</button>'
      + '<span class="hint u-m0" data-auxdirty="' + esc(r.key) + '"></span>'
      + '</div>';

    body += '<div style="display:flex;gap:6px;align-items:center;margin-top:4px">'
      + '<span class="hint u-m0">这个功能的默认时长</span>'
      + '<input class="input" type="number" min="1" max="300" step="1" data-auxdeftmo="' + esc(r.key) + '"'
      + ' placeholder="' + esc(String(_effDef(r.key))) + '"'
      + ' value="' + esc(cur.default_timeout ? String(cur.default_timeout) : '') + '"'
      + ' style="max-width:76px;min-width:0" title="这一类的默认：链里某家没单独填时，就按这个等。留空 = 用代码兜底">'
      + '<span class="hint u-m0">秒（留空 = 用兜底 ' + esc(String(_effDef(r.key))) + 's）</span>'
      + '</div>';
    return '<div class="toolbar" data-aux="' + esc(r.key) + '" style="background:var(--panel);'
      + 'border:1px solid var(--line);border-radius:10px;padding:8px 12px;margin-top:8px;gap:10px">'
      + '<b style="min-width:88px">' + esc(r.name) + '</b>'
      + '<span class="hint u-m0">' + esc(r.hint) + '</span>'
      + '<div style="flex-basis:100%;display:flex;flex-direction:column;gap:4px">'
      + radio('__chain__', '跟故障转移链（推荐）', '按你【故障转移】的顺序依次试；链里每家用自己的模型', isChain)
      + radio('', '跟主家', '用主回复当前那家 / 那个模型', isMain)
      + radio('__fixed__', '指定一家', '自己挑服务商和模型；这家失败可回落主链', isFixed)
      + body
      + (real ? ('<span class="hint" style="flex-basis:100%;margin:0">' + esc(real) + '</span>') : '')
      + '</div></div>';
  }).join('')))


;
  /* 🔴 单选框的属性是 data-auxkey/data-auxval —— 绑定选择器别再写错 ✗（今天在这翻过车）。
     🔴 2026-10-06 参数化：绑定范围限定在 **host 内**（人设页嵌入的容器不与模型页互相串）。
     autosave（人设页嵌入用）：改动即 PUT aux —— 两处入口同源（S.ai.aux），任一处保存都生效。 */
  var _redraw = function () { renderAux(hostSel, keys, opts); };

  bindDelegated(host, 'change', '[data-auxkey]', function (ev, rd) {
      var key = rd.getAttribute('data-auxkey');
      var val = rd.getAttribute('data-auxval');
      var prev = ((S.ai || {}).aux || {})[key] || {};
      /* 🔴 2026-10-09（交叉验证 ★1）：这三行原来是**重建对象**，会把用户手配的 chain 抹掉 ——
         而且人设页那一栏是**即时保存**，点一下当场落盘。现在统一带上 prev.chain。 */
      var _keep = Array.isArray(prev.chain) ? prev.chain : [];
      if (val === '__chain__') {
        S.ai.aux[key] = { provider: '', model: '', mode: 'chain', fallback_to_main: false, chain: [] };
      } else if (val === '__fixed__') {
        var firstEn = provChoices()[0] || {};   // 🔴 同一规则：第一个启用的厂家
        S.ai.aux[key] = { provider: prev.provider || firstEn.id || '', model: prev.model || '', mode: '',
                          fallback_to_main: (prev.fallback_to_main !== false), chain: _keep };
      } else {
        S.ai.aux[key] = { provider: '', model: '', mode: '', fallback_to_main: true, chain: _keep };
      }
      markAiDirty(true);
      if (autosave) { autosaveAuxNow(); }
      _redraw();
  });
  bindDelegated(host, 'change', '[data-auxprov]', function (ev, sel) {
      var key = sel.getAttribute('data-auxprov');
      var i = Number(sel.getAttribute('data-idx')) || 0;
      S.ai.aux = S.ai.aux || {};
      var cur = S.ai.aux[key] = S.ai.aux[key] || {};
      /* ⚠️ 这里**不自动建 chain**：只有用户点「+ 加一家」才建。
         不然「只选一家」也会产出 chain:[1 项]，与「chain 为空 = 原来的指定一家」这个契约打架。
         链已存在时，同步对应那一家。 */
      /* 第三轮复验【新问题2】：**只有第 1 行**才写顶层 provider/model —— 原来任何一行都写，
         把第 2 行改成别的家 = 悄悄把主力换掉（摘要/动态只看外层 provider，等于静默换家）。 */
      if (i === 0) { cur.provider = sel.value; }
      if (Array.isArray(cur.chain) && cur.chain[i]) { cur.chain[i].provider = sel.value; }
      /* 换家 -> 模型下拉必须跟着换成新家的列表（以前只写 provider 不重绘，模型下拉还挂着
         上一家的模型 —— 选出来的 model 属于别家，存下去就是永远跑不对）。
         规矩照 renderFailover（task-94）：新家也有这个模型就不动用户的选择，没有才回落「第一个模型」。 */
      var np = provChoices().filter(function (x) { return x.id === sel.value; })[0] || null;
      var _row = (Array.isArray(cur.chain) && cur.chain[i]) ? cur.chain[i] : null;
      var _curModel = _row ? _row.model : cur.model;
      var has = !!(np && (np.models || []).some(function (m) { return m.id === _curModel; }));
      if (!has) { if (_row) { _row.model = ''; } if (i === 0) { cur.model = ''; } }   /* 非第 1 行别动顶层 */
      markAiDirty(true);
      if (autosave) { autosaveAuxNow(); }
      _redraw();
  });
  bindDelegated(host, 'change', '[data-auxmodel]', function (ev, sel) {
      var key = sel.getAttribute('data-auxmodel');
      var i = Number(sel.getAttribute('data-idx')) || 0;
      S.ai.aux = S.ai.aux || {};
      var c4 = S.ai.aux[key] = S.ai.aux[key] || {};
      if (i === 0) { c4.model = sel.value; }          /* 只有第 1 行同步顶层（新问题2） */
      if (Array.isArray(c4.chain) && c4.chain[i]) { c4.chain[i].model = sel.value; }
      markAiDirty(true);
      if (autosave) { autosaveAuxNow(); }
  });
  /* 🔴 2026-10-11：链里每家的「时长」（秒）。写进 S.ai.aux[key].chain[i].timeout。
     留空/非法 -> 删掉这个键（后端 _chain 见到缺失/0 就用 TRY_TIMEOUT 默认值）。
     与上面两个下拉一个道理：必须同时打脏标记 + save()，否则刷新会把用户填的冲回旧值。 */
  /* 🔴 2026-10-11：卡片里的「保存」按钮 —— 与顶部【保存设置】**同一个函数**（saveAi），
     不另造一套保存路径（否则两处行为会漂移）。 */
  /* 🔴 2026-10-11（需求 8）：每个功能的「默认时长」—— 写 aux.<key>.default_timeout。 */
  bindDelegated(host, 'change', '[data-auxdeftmo]', function (ev, inp) {
      var key = inp.getAttribute('data-auxdeftmo');
      var cur = (((S.ai || {}).aux || {})[key] = ((S.ai || {}).aux || {})[key] || {});
      var v = parseFloat(inp.value);
      if (isFinite(v) && v >= 1 && v <= 300) { cur.default_timeout = Math.round(v * 10) / 10; }
      else { delete cur.default_timeout; inp.value = ''; }
      markAiDirty(true);
      if (autosave) { autosaveAuxNow(); }
      _redraw();      /* 未填单家时长的输入框，占位符要立刻跟着新默认值走 */
  });
  bindDelegated(host, 'click', '[data-auxsave]', function (ev, btn) {
    saveAuxCard(btn.getAttribute('data-auxsave'), btn);
  });
  bindDelegated(host, 'change', '[data-auxtmo]', function (ev, inp) {
      var key = inp.getAttribute('data-auxtmo'), i = Number(inp.getAttribute('data-idx')) || 0;
      var cur = ((S.ai || {}).aux || {})[key]; if (!cur) { return; }
      if (!Array.isArray(cur.chain)) { cur.chain = []; }
      while (cur.chain.length <= i) { cur.chain.push({ provider: '', model: '' }); }
      var v = parseFloat(inp.value);
      if (isFinite(v) && v >= 1 && v <= 300) { cur.chain[i].timeout = Math.round(v * 10) / 10; }
      else { delete cur.chain[i].timeout; inp.value = ''; }
      /* ⚠️ 必须用这两个（与上面 data-auxprov / data-auxmodel 同一个作用域的闭包变量）：
         先前写成 S.aiDirty=true + save()，**save 在这个作用域根本不存在** ——
         node --check 语法过、测试也过，直到真浏览器点一下才 pageerror「save is not defined」，
         用户填的时长一个字都没落盘。 */
      markAiDirty(true);
      if (autosave) { autosaveAuxNow(); }
  });
  bindDelegated(host, 'click', '[data-auxchaindel]', function (ev, btn) {
      var key = btn.getAttribute('data-auxchaindel'), i = Number(btn.getAttribute('data-idx')) || 0;
      var ch = (((S.ai || {}).aux || {})[key] || {}).chain || [];
      if (i > 0 && i < ch.length) { ch.splice(i, 1); }
      syncChainHead(key); markAiDirty(true); if (autosave) { autosaveAuxNow(); } _redraw();
  });
  /* 上限**按任务分档**（审计 P1）：kb_plan 有 MAX_TRIES=3；而摘要/动态走 brain._chat_chain
     的 _parse_chain，上限是 8（webapp._norm_aux 也收 8）—— 一刀切 3 会让"已经有 4 家的
     摘要链"删掉后加不回来。 */
  /* 上限按任务分档（审计 P1）：plan=3（kb_plan.MAX_TRIES）/ summary=digest=8（_parse_chain 与
     webapp._norm_aux 都是 8）。⚠️ 别在这里算 r.key —— r 只是下方 forEach 的参数，这里取不到。 */
  var AUX_CHAIN_MAX_OF = { plan: 3, summary: 8, digest: 8 };
  bindDelegated(host, 'click', '[data-auxchainadd]', function (ev, btn) {
      var key = btn.getAttribute('data-auxchainadd');
      /* 审计 P2：只数**非空**项 —— 空占位行后端不落盘，算进去会让「点了没反应」（要 F5 才能继续加）。 */
      var _c0 = (((S.ai || {}).aux || {})[key] || {}).chain || [];
      var _real = _c0.filter(function (x) { return String((x || {}).provider || '').trim(); }).length;
      var _cap = AUX_CHAIN_MAX_OF[key] || 8;
      if (_real >= _cap) {
        try { toast('最多 ' + _cap + ' 家（与后端一致）—— 再加不会被用到', 'bad'); } catch (e) {}
        return;
      }
      S.ai.aux = S.ai.aux || {}; S.ai.aux[key] = S.ai.aux[key] || {};
      var cur2 = S.ai.aux[key];
      if (!Array.isArray(cur2.chain) || !cur2.chain.length) {
        cur2.chain = [{ provider: String(cur2.provider || ''), model: String(cur2.model || '') }];
      }
      /* 问题12（第三轮复验）：新行**默认留空**（占位「选一家…」）。原来默认填第一家，
         结果它常和第 1 行重复 —— 用户没改之前这行是摆设，还占 MAX_TRIES 名额。 */
      cur2.chain.push({ provider: '', model: '' });
      markAiDirty(true); if (autosave) { autosaveAuxNow(); } _redraw();
  });
  bindDelegated(host, 'change', '[data-auxfb]', function (ev, cb) {
      var key = cb.getAttribute('data-auxfb');
      S.ai.aux = S.ai.aux || {};
      S.ai.aux[key] = S.ai.aux[key] || {};
      S.ai.aux[key].fallback_to_main = !!cb.checked;
      markAiDirty(true);
      if (autosave) { autosaveAuxNow(); }
  });
}
/* 发给后端的 payload 从**状态**取，不从 DOM 取 —— 两边同源才不会「界面看着换了、存下去还是旧的」。
   契约见 webapp.py 的 _norm_aux：{provider, model, mode, fallback_to_main}；
   provider 空串 = 跟主家；mode="chain" = 跟故障转移顺序（此时 provider / model 一律空）。 */
/* 第 1 行 = 主选择：同步进 provider/model（后端老字段继续可用）。 */
function syncChainHead(key) {
  var cur = ((S.ai || {}).aux || {})[key];
  if (!cur || !Array.isArray(cur.chain) || !cur.chain.length) { return; }
  cur.provider = String(cur.chain[0].provider || '');
  cur.model = String(cur.chain[0].model || '');
}
/*: 不填时后端会用多少秒（与 kb_plan.TRY_TIMEOUT 一致；改后端常量时同步这里） */
var AUX_TMO_DEFAULT = 15;


var AUX_META = {   /* 与后端 aux_chain.AUX_META 对齐：中文名 + 功能描写 */
  plan: ['检索规划', '回复前判断要不要查知识库、用什么词查'],
  summary: ['滚动摘要', '把久远的对话压成摘要'],
  digest: ['群成员动态', '定时汇总群友在聊什么']
};
function auxChainsSummary() {
  /* 🔴 2026-10-11（用户）：每个功能**单独展示 + 带功能描写**，不要都挤在一个前缀后面；
     每家后面也要看得见时长（如 "gcli-3.8-flash 10s"）。 */
  var aux = (S.ai || {}).aux || {};
  var parts = [];
  Object.keys(aux).forEach(function (k) {
    var c = aux[k] || {};
    var meta = AUX_META[k] || [k, ''];
    var tag = meta[0] + (meta[1] ? '（' + meta[1] + '）' : '');
    if (String(c.mode || '') === 'chain') { parts.push(tag + '：跟故障转移链'); return; }
    var ch = (c.chain || []).filter(function (x) { return x && String(x.provider || '').trim(); });
    if (!ch.length) { return; }
    parts.push(tag + '：' + ch.map(function (x) {
      return x.provider + '/' + (x.model || '默认') + (x.timeout ? (' ' + x.timeout + 's') : '');
    }).join(' → '));
  });
  return parts.length ? parts.join(' ｜ ') : '（没配自定义链，都用主家）';
}

/* 链里的一行：第 N 家 = 服务商下拉 + 模型下拉 +（可选）时长输入（+ 第 2 行起可删）。
   🔴 2026-10-11：加"时长"（秒）—— 用户可**给每家单独配超时**，互不侵占。
   所有辅助任务都透传 timeout（R1 走 kb_plan._chain；R2/R4 走 brain._chat_chain）；
   showTmo 只控制是否显示这一列。 */
/* 某功能「留空时实际会等多久」（后端 aux_effective_defaults 下发；拿不到回落 15） */
function _effDef(k) {
  /* 先读用户当前编辑的 aux.<key>.default_timeout（未保存也要立刻反映），
     再读后端算好的 aux_effective_defaults，最后才回落代码常量 15。 */
  var _a = ((S.ai || {}).aux || {})[k] || {};
  var _own = Number(_a.default_timeout);
  if (isFinite(_own) && _own > 0) { return _own; }
  var v = ((S.ai || {}).aux_effective_defaults || {})[k];
  return (typeof v === 'number' && v > 0) ? v : AUX_TMO_DEFAULT;
}
function auxChainRow(key, i, it, showTmo, defTmo) {
  var _dt0 = (typeof defTmo === 'number' && defTmo > 0) ? defTmo : _effDef(key);
  var cur = it || {}, pid = String(cur.provider || '');
  var p = provChoices().filter(function (x) { return x.id === pid; })[0];
  // 下拉只认后端算好的「可用/启用」列表（usable_models）；老服务端没有该字段时退回 models。
  var models = (p && (p.usable_models || p.models)) || [];
  var popts = provOptionList(pid, '选一家…');
  var mopts = '<option value="">（用这家的第一个模型）</option>' + models.map(function (m) {
    return '<option value="' + esc(m.id) + '"' + (m.id === cur.model ? ' selected' : '') + '>'
      + esc(m.name || m.id) + (m.enabled === false ? '（已停用）' : '') + '</option>';
  }).join('');
  if (cur.model && !models.some(function (m) { return m.id === cur.model; })) {
    mopts = '<option value="' + esc(cur.model) + '" selected>' + esc(cur.model)
      + '（模型已不存在）</option>' + mopts;
  }
  return '<div class="u-flex-wrap">'
    + '<span class="hint" style="margin:0;min-width:42px">第' + (i + 1) + '家</span>'

    + '<select class="input" data-auxprov="' + esc(key) + '" data-idx="' + i + '" style="max-width:170px">' + popts + '</select>'
    + '<select class="input" data-auxmodel="' + esc(key) + '" data-idx="' + i + '" style="max-width:250px">' + mopts + '</select>'
    + (showTmo ? ('<span class="hint" style="margin:0;font-size:var(--fs-sm)">时长</span>'
        + '<input class="input" type="number" min="1" max="300" step="1"'
        + ' data-auxtmo="' + esc(key) + '" data-idx="' + i + '"'
        /* placeholder 显示**该功能当前的默认时长**（aux.<key>.default_timeout），
           用户改总默认后立即跟着变；只有手填的值才覆盖它。 */
        + ' placeholder="' + esc(String(cur.timeout ? cur.timeout : _dt0)) + '"'
        + ' value="' + (cur.timeout ? esc(String(cur.timeout)) : '') + '"'
        + ' style="max-width:76px;min-width:0" title="这一家最多等多少秒（1~300）。留空 = 用默认 '
        + esc(String(_dt0)) + 's。'
        + '每家独立计时，第 1 家失败不吃掉第 2 家的时间。"><span class="hint" style="margin:0 0 0 2px;font-size:var(--fs-sm)">秒</span>') : '')
    + (i > 0 ? ('<button class="btn-dashed u-fs-xs" data-auxchaindel="' + esc(key) + '" data-idx="' + i + '">删除</button>') : '')
    + '</div>';
}
function collectAux() {
  var src = (S.ai || {}).aux || {};
  var out = {};
  AUX_ROWS.forEach(function (r) {
    var cur = src[r.key] || {};
    /* 🔴 2026-10-09：chain（每个任务自己的「依次试哪几家」）**原样透传**。
       前端编辑器还没做，但后端 kb_plan 已经支持它（aux.plan.chain）；
       不透传的话用户一按【保存设置】/辅助任务即时保存，_norm_aux 就会把链清成 [] ——
       「配好了过一会儿自己没了」。 */
    var keepChain = Array.isArray(cur.chain) ? cur.chain : [];
    if (cur.mode === 'chain') {
      // 跟故障转移链时**不带**自定义链（后端 kb_plan._chain 见 chain 非空会优先用它 -> 语义会打架）
      out[r.key] = { provider: '', model: '', mode: 'chain', fallback_to_main: false, chain: [],
                     default_timeout: cur.default_timeout || 0 };
      return;
    }
    var pid = String(cur.provider || '');
    out[r.key] = { provider: pid, model: pid ? String(cur.model || '') : '',
                   mode: '', fallback_to_main: cur.fallback_to_main !== false,
                   chain: keepChain,
                   default_timeout: cur.default_timeout || 0 };   /* 需求 8：该功能的默认时长 */
  });
  return out;
}

/* 🔴 2026-12-06（审计 D-03）：模型设置读取失败时**保留上一份好数据** + 挂一条可点的「↻ 重试」。
   以前失败就把整块 #aiProviderList 换成错误文本：一次 503 之后连等 12 秒（两拍轮询）都不恢复，
   而旁边 #aiNow 还显示旧数据 —— 两块自相矛盾，用户以为配置丢了。
   现在的三态：好数据（正常渲染）/ 第一次就失败（列表里说明原因 + 重试）/ 有旧数据但这次失败
   （**原样保留旧卡片**，只在上面挂一条黄色提示 + 重试）。 */
var AI_LOAD_ERR = '';
function aiRetryBar(msg) {
  var list = $('#aiProviderList');
  if (!list || !list.parentNode) { return; }
  var bar = document.getElementById('aiRetry');
  if (!bar) {
    bar = document.createElement('div');
    bar.id = 'aiRetry';
    bar.className = 'hint';
    bar.style.margin = '0 0 8px';
    list.parentNode.insertBefore(bar, list);      /* 挂在列表**上方**（不占列表自己的 DOM） */
    bindDelegated(bar, 'click', '[data-airetry]', function () {
      var b = document.querySelector('#aiRetry [data-airetry]');
      var done = busy(b, '重试中…');
      loadModels().then(done, done);
    });
  }
  bar.style.display = '';
  patchHtml(bar, '<span class="u-bad">' + esc(msg) + '</span> '
    + '<button class="sec mini" data-airetry="1" title="重新读一次 /api/ai/settings">↻ 重试</button>');
}
function aiRetryClear() {
  var bar = document.getElementById('aiRetry');
  if (bar) { bar.style.display = 'none'; }
}
function aiPaintLoadFail(e) {
  var msg = (e && e.message) || String(e || '未知错误');
  AI_LOAD_ERR = msg;
  var have = !!(S.ai && (S.ai.providers || []).length);
  if (!have) {
    /* 从没成功拿到过：列表里必须说清原因（否则是一块空白）——同时照样给重试入口 */
    patchHtml($('#aiProviderList'), '<div class="empty">读取模型设置失败：' + esc(msg) + '</div>');
  }
  aiRetryBar('读取模型设置失败：' + msg + (have ? '（下面还是上一次读到的数据）' : ''));
  var hint = $('#aiNowHint');
  if (hint) { hint.textContent = '读取失败（显示的是上一次的数据）'; }
}
function loadModels() {
  return get('/api/ai/settings').then(function (d) {
    AI_LOAD_ERR = '';
    aiRetryClear();                 /* 这次读成功了 -> 把上一次的失败提示条收掉 */
    // 🔴 task-151：和下面那几格标量一个道理 —— **用户改过还没保存时，刷新不许覆盖辅助任务那三件**。
    //    以前这里无条件 S.ai = d -> 任何一次重绘（切 tab 回来 / 别的写操作的 afterWrite）
    //    都把用户刚选的家、模型、开关冲回服务端旧值（用户看到的就是「换了又自己变回去」）。
    var _pendingAux = (S.aiDirty && S.ai && S.ai.aux) ? S.ai.aux : null;
    S.ai = d;
    if (_pendingAux) { S.ai.aux = _pendingAux; }
    renderAiProviders();
    /* 辅助任务模型已统一到人设提示词卡，不再渲染模型页 #auxRows。 */
    // 🔴 task-149④：主家那行显示的是 **active_model** —— 而 loadFailover 可能比这里先跑
    //    （那时 S.ai 还没到）-> 初次渲染会显示成 chain 里的旧值。拿到 S.ai 后补一次重渲染 ✓
    try { renderFailover(); } catch (e) { console.error('renderFailover 抛错：', e); }
    var p = editingProvider();
    if (!p) {                       // 一家都没有（不可能，但别让页面炸）
      return;
    }
    S.aiEdit = p.id;
    $('#aiNowHint').textContent = (d.providers || []).length + ' 家服务商';
    // 🔴 task-144/145：**用户改过还没保存时，刷新不许覆盖他改的值、也不许把"未保存"清掉**。
    //    以前这里无条件回填 + 无条件 markAiDirty(false) -> 页面每 5 秒轮询一次 ->

    //    正确语义：**只有保存成功才清标记**（见 saveAi 的 .then），刷新一律不动用户正在编辑的东西。
    if (!S.aiDirty) {
      S.aiEffort = d.reasoning_effort || '';
      $('#aiTemp').value = d.temperature;
      $('#aiMaxTokens').value = d.max_tokens;
      $('#aiImgTemp').value = d.image_temperature;
      $('#aiImgMax').value = d.image_max_tokens;
    }
    renderAiSearch(d);
  }).catch(function (e) {
    aiPaintLoadFail(e);
  });
}
/* 顶部「当前使用中」+ 服务商卡片列表（含已禁用区） */
function renderAiProviders() {
  var d = S.ai || {};
  var provs = d.providers || [];
  var ap = d.active_provider || '';
  var active = providerById(ap) || {};
  var actModel = d.active_model || '—';
  patchHtml($('#aiNow'),
    '<div class="card card--primary is-ok"><div class="k">当前服务商</div><div class="v" style="font-size:var(--fs-lg)">'
      + esc(active.name || '—') + '</div><div class="s">' + esc(active.base_url || '') + '</div></div>'
    + '<div class="card"><div class="k">当前模型</div><div class="v" style="font-size:var(--fs-lg)">'
      + esc(actModel) + '</div><div class="s">挡位 ' + esc(d.reasoning_effort || '不声明')
      + ' · temp ' + d.temperature + '</div></div>'
    + '<div class="card"><div class="k">服务商数</div><div class="v">' + provs.length + '</div><div class="s">启用 '
      + provs.filter(function (p) { return p.enabled; }).length + ' 家</div></div>');

  var on = provs.filter(function (p) { return p.enabled; });
  var off = provs.filter(function (p) { return !p.enabled; });
  $('#aiProvCount').textContent = '（' + on.length + ' 家启用中）';
  patchHtml($('#aiProviderList'), (on.length ? on.map(function (p) {
    var caps = [];
    if (p.capabilities && p.capabilities.vision) caps.push('图片');
    if (p.capabilities && p.capabilities.tool_calls) caps.push('工具');
    if (p.capabilities && p.capabilities.reasoning) caps.push('推理');
    var isActive = p.id === ap;                     // 哪家在**真正用**（「当前」徽章）

    //    以前蓝边画的是 active（"当前"），和徽章重复、也不跟着点击走 -> 用户看着"很奇怪"。
    //    现在：**蓝边跟选中**，徽章说"当前"，两个含义分开（同一家时两者都显示，不冲突）✓
    // ⚠️ S.aiEdit 还没设时（首次渲染的时序）兜底用 active —— 否则初始没有任何蓝边 ✓
    var isSel = (p.id === (S.aiEdit || ap));
    /* 🔴 2026-12-06（审计 A11）：整张卡是「点我 = 选中这家」的**可点容器**，所以必须是
       键盘可达的按钮语义（role="button" + tabindex="0" + Enter/Space）——
       照 40-dashboard.css 的 .dh-tile 那套做法。以前是纯 div：Tab 键永远跳不到，
       键盘用户只能靠里面的【编辑】换家（而那是"编辑信息"、不是"选中"）。 */
    return '<div class="mcard u-pointer" data-acard="' + esc(p.id) + '" role="button" tabindex="0"'
      + ' aria-pressed="' + (isSel ? 'true' : 'false') + '"'
      + ' title="点这张卡 = 选中它（下面看它的模型）；【编辑】只改这家的信息；键盘用 Tab 聚焦后按 Enter / 空格"'
      + (isSel ? ' style="border-color:var(--accent-line);box-shadow:0 0 0 1px var(--accent-line);cursor:pointer"'
               : '') + '>'
      + '<h3><span>' + esc(p.name)
      + (isActive ? ' <span class="badge mini">当前</span>' : '')
      + '</span><span class="badge ' + (p.api_key_configured ? 'ok' : 'warn') + ' mini">'
      + (p.api_key_configured ? '● 已配密钥' : '● 缺密钥') + '</span></h3>'
      + '<p class="mono u-fs-xs">' + esc(p.base_url || '（没填地址）') + '</p>'
      + '<p class="u-mt2">可用 ' + (p.usable_model_count == null ? p.model_count : p.usable_model_count)
      + ' 个（已启用 ' + p.enabled_model_count + '）'
      + (p.missing_model_count ? ' · <span class="u-bad">'
          + p.missing_model_count + ' 个已下架</span>' : '')
      + (caps.length ? ' · ' + caps.join(' / ') : '') + '</p>'
      + '<div style="margin-top:10px;display:flex;gap:6px;flex-wrap:wrap">'
      // 🔴 task-149：用户澄清 —— 他**不要**「切到这家顺带改故障转移」：
      //    「我故障转移顺序都是自定义好的，我要的是**切换之后可以编辑这家获取模型**」。
      //    -> 那个动作其实就是【编辑】（它只做纯视图切换：S.aiEdit = pid，下面的模型表跟着换），
      //       所以【切到这家】这个按钮**多余**，去掉 ✓
      //    ★ 用户也不要"把算出来的链固化"这类副作用。
      //    ⚠️ 卡片标题里的「当前」徽章**保留**（哪家在用还要能一眼看出来）。
      + '<button class="sec mini" data-aedit="' + esc(p.id) + '">编辑</button>'
      + '<button class="danger mini u-ml-auto" data-adel="' + esc(p.id) + '">删除</button>'
      + '</div></div>';
  }).join('') : '<div class="empty">还没有服务商，点右上角「+ 添加提供方」</div>'))


;

  // 🔴 task-151③：被禁用的那些**折叠**起来（默认收起、不占版面）——
  //    数量写在【服务商】标题右边那个按钮上；点它才展开。
  //    ⚠️ 重渲染时**不要**把用户已经展开的又收起来（那会让人以为点坏了）-> 只在"没有已禁用的"时强制收起。
  var tgl = $('#aiDisabledToggle');
  if (tgl) {
    tgl.textContent = '已禁用的提供方（' + off.length + '）';
    tgl.style.display = off.length ? '' : 'none';
    tgl.setAttribute('aria-expanded', S.aiDisShown ? 'true' : 'false');
  }
  if (!off.length) { S.aiDisShown = false; }
  $('#aiDisabledSection').style.display = (off.length && S.aiDisShown) ? '' : 'none';
  patchHtml($('#aiDisabledList'), off.map(function (p) {
    return '<div class="mcard" style="opacity:.75"><h3><span>' + esc(p.name)
      + '</span><span class="badge off mini">已禁用</span></h3>'
      + '<p class="mono u-fs-xs">' + esc(p.base_url || '') + '</p>'
      + '<p class="u-mt2">' + p.model_count + ' 个模型（数据都保留着）</p>'
      + '<div style="margin-top:10px;display:flex;gap:6px">'
      + '<button class="sec mini" data-aenable="' + esc(p.id) + '">启用</button>'
      + '<button class="danger mini u-ml-auto" data-ahard="' + esc(p.id) + '">彻底删除</button>'
      + '</div></div>';
  }).join(''))


;

  /* 🔴 2026-12-06（审计 A01 + A11）：卡片区改**容器委托，只绑一次**（原来每次重绘都逐个
     addEventListener，点一次卡片发 N 次选中/重绘）；同时补键盘：Enter / Space = 点击。 */
  var _cardHost = $('#aiProviderList');
  bindDelegated(_cardHost, 'click', '[data-acard]', function (ev, el) {
    if (ev.target && ev.target.closest && ev.target.closest('button')) { return; }
    selectProviderForEdit(el.getAttribute('data-acard'));
  });
  bindDelegated(_cardHost, 'keydown', '[data-acard]', function (ev, el) {
    // 「空格」在部分浏览器里是 ' '，老字段用 keyCode 32/13 兜底
    var k = ev.key || '';
    if (k !== 'Enter' && k !== ' ' && k !== 'Spacebar' && ev.keyCode !== 13 && ev.keyCode !== 32) { return; }
    ev.preventDefault();                 // 空格别把页面滚下去
    selectProviderForEdit(el.getAttribute('data-acard'));
  });
  bindDelegated(_cardHost, 'click', '[data-aedit]', function (ev, b) {
    // 🔴 task-149⑤（用户明确要求）：**【编辑】只弹窗、不切换** ——
    //    「点击编辑按键就单纯是编辑卡片这个信息，不要切换到相应的厂商模型列表」。
    //    选中哪家是**点卡片**的事（见 [data-acard]）✓
    openProviderModal('edit', b.getAttribute('data-aedit'));
  });
  bindDelegated(_cardHost, 'click', '[data-adel]', function (ev, b) {
    disableProvider(b.getAttribute('data-adel'));
  });
  // 🔴 2026-11-19（用户：点了「已禁用的提供方」什么都不出来）：这个按钮是**静态 DOM**，
  //    每次 renderAiProviders 都 addEventListener 会叠加 -> 一次点击 toggle 两次（true->false），
  //    结果永远是收起。改成赋值 onclick（天然幂等）。
  $('#aiDisabledToggle').onclick = function () {
    S.aiDisShown = !S.aiDisShown;                 // 展开 / 收起（不记到磁盘，刷新回到收起）
    $('#aiDisabledSection').style.display = S.aiDisShown ? '' : 'none';
    $('#aiDisabledToggle').setAttribute('aria-expanded', S.aiDisShown ? 'true' : 'false');
    if (S.aiDisShown) {
      var ds = $('#aiDisabledSection');
      if (ds && ds.getBoundingClientRect().top > window.innerHeight - 80) {
        try { ds.scrollIntoView({ behavior: 'smooth', block: 'nearest' }); } catch (e) { ds.scrollIntoView(); }
      }
    }
  };
  /* 已禁用区的两颗按钮：同样容器委托（审计 A01；这个列表每次重绘都重建，但 patchHtml
     内容没变时不换节点 -> 逐颗绑就会叠层） */
  var _disHost = $('#aiDisabledList');
  bindDelegated(_disHost, 'click', '[data-aenable]', function (ev, b) {
    enableProvider(b.getAttribute('data-aenable'));
  });
  bindDelegated(_disHost, 'click', '[data-ahard]', function (ev, b) {
    hardDeleteProvider(b.getAttribute('data-ahard'));
  });
}

function selectProviderForEdit(pid) {
  if (!pid || pid === S.aiEdit) { return; }
  S.aiEdit = pid;
  renderAiProviders();     // 蓝边跟着走
}
async function disableProvider(pid) {
  var p = providerById(pid);
  if (!p) return;
  if (!(await confirmDialog({
    title: '禁用服务商「' + esc(p.name) + '」？',
    body: '它不会参与当前服务商的切换。<br><br>配置（含密钥）和模型列表都保留，'
      + '之后可以在「已禁用的提供方」里一键启用回来。',
    okText: '禁用', danger: true
  }))) return;
  send('DELETE', '/api/ai/providers/' + encodeURIComponent(pid)).then(function (r) {
    S.ai = r.settings;
    if (S.aiEdit === pid) S.aiEdit = (S.ai || {}).active_provider || '';
    afterWrite('已禁用服务商 ' + p.name + '（可在下方「已禁用的提供方」里启用回来）');
  }).catch(function (e) { toast('禁用失败：' + e.message, 'bad'); });
}
function enableProvider(pid) {
  send('PUT', '/api/ai/providers/' + encodeURIComponent(pid), { enabled: true }).then(function (r) {
    S.ai = r.settings;
    afterWrite('已启用服务商 ' + pid);
  }).catch(function (e) { toast('启用失败：' + e.message, 'bad'); });
}
async function hardDeleteProvider(pid) {
  if (!(await confirmDialog({
    title: '彻底删除「' + esc(pid) + '」？',
    body: '这是<b>真删</b>：密钥和模型列表一起没，<b>不能恢复</b>。<br><br>'
      + '如果只是想暂时不用它，点【取消】然后改用【删除】（那是停用，可以再启用回来）。',
    okText: '彻底删除', danger: true
  }))) return;
  send('DELETE', '/api/ai/providers/' + encodeURIComponent(pid) + '?hard=true').then(function (r) {
    S.ai = r.settings;
    if (S.aiEdit === pid) S.aiEdit = (S.ai || {}).active_provider || '';
    afterWrite('已彻底删除 ' + pid);
  }).catch(function (e) { toast('删除失败：' + e.message, 'bad'); });
}
/* --------------------------- 服务商表单弹窗（task-21 反馈：不要 window.prompt） ---------------------------
   添加提供方 / 添加自定义提供方 / 编辑这家信息 **共用同一套表单 + 同一套校验**，
   以后加字段只改这一处。样式沿用「选择要启用的模型」那个弹窗（.modal-mask/.modal）。 */
var PROV_MODAL = { mode: 'add', pid: '' };

function openProviderModal(mode, pid) {
  PROV_MODAL = { mode: mode || 'add', pid: pid || '' };
  var p = pid ? providerById(pid) : null;
  $('#aiProvModalTitle').textContent =
    mode === 'edit' ? ('编辑提供方' + (p ? '：' + p.name : ''))
                    : (mode === 'custom' ? '添加自定义提供方' : '添加提供方');
  $('#aiProvModalSave').textContent = mode === 'edit' ? '保存' : '添加';
  $('#pm-name').value = p ? (p.name || '') : '';
  $('#pm-base').value = p ? (p.base_url || '') : '';
  $('#pm-key').value = '';
  $('#pm-key').placeholder = (mode === 'edit' && p && p.api_key_configured)
    ? ('已配置 ' + p.api_key_masked + '（留空 = 不修改）')
    : 'sk-…（可留空，之后在【编辑这家信息】里填）';
  $('#pm-protocol').value = (p && p.protocol) || 'openai-completions';
  clearProviderErrors();
  // 🔴 task-149：把原「块 A」的只读信息并进这个弹窗（id / 密钥 / 配置文件）
  var _kv = $('#pm-kv');
  if (_kv) {
    if (mode === 'edit' && p) {
      var _sf = (S.ai || {}).settings_file || '';   // ⚠️ 别随手编函数名（这里差点写了个不存在的）
      _kv.style.display = '';
      patchHtml(_kv,
        '<div class="kv-k">id</div><div class="kv-v mono cut" title="' + esc(p.id) + '">' + esc(p.id) + '</div>'
        + '<div class="kv-k">密钥</div><div class="kv-v">'
          + (p.api_key_configured ? ('已配置 ' + esc(p.api_key_masked || '')) : '未配置（运行时用 config.yaml）') + '</div>'
        + '<div class="kv-k">配置文件</div><div class="kv-v mono cut" title="' + esc(_sf) + '">'
          + esc(_sf || '—') + '</div>'
        + '<div class="kv-k"></div><div class="kv-v u-dim">'
          + (p.enabled ? '' : '这家已停用（不参与切换）；') + '改名字 / 改地址都不会换 id</div>');
    } else {
      patchHtml(_kv, '');
      _kv.style.display = 'none';
    }
  }
  $('#pm-hint').textContent = '';
  openModal('aiProvModal');
  setTimeout(function () { $('#pm-name').focus(); }, 40);
}
function closeProviderModal() { closeModal('aiProvModal'); }
function clearProviderErrors() {
  ['#pm-name', '#pm-base'].forEach(function (s) { $(s).classList.remove('bad'); });
  $('#pm-name-err').textContent = '';
  $('#pm-base-err').textContent = '';
}
function setFieldError(inputSel, errSel, msg) {
  $(inputSel).classList.toggle('bad', !!msg);
  $(errSel).textContent = msg || '';
}
/* 字段级校验：不合法的就在字段下面显示红字（不用 toast） */
function validateProviderForm() {
  clearProviderErrors();
  var name = $('#pm-name').value.trim();
  var base = $('#pm-base').value.trim();
  var ok = true;
  if (!name) { setFieldError('#pm-name', '#pm-name-err', '显示名称必填'); ok = false; }
  else if (name.length > 40) { setFieldError('#pm-name', '#pm-name-err', '名字太长了（≤40 字）'); ok = false; }
  if (!base) { setFieldError('#pm-base', '#pm-base-err', 'API 地址必填'); ok = false; }
  else if (!/^https?:\/\/.+/i.test(base)) {
    setFieldError('#pm-base', '#pm-base-err', '要是一个 URL，必须以 http:// 或 https:// 开头');
    ok = false;
  }
  return ok;
}
function submitProviderModal() {
  if (!validateProviderForm()) return;
  var body = {
    name: $('#pm-name').value.trim(),
    base_url: $('#pm-base').value.trim(),
    protocol: $('#pm-protocol').value || 'openai-completions'
  };
  var key = $('#pm-key').value.trim();
  if (key) body.api_key = key;              // 留空 = 不改动（编辑时）
  /* 审计 A22：裸 btn.disabled -> asAction（转圈换文案 + 在途锁 + 失败必反馈 + 一定恢复） */
  var act = asAction($('#aiProvModalSave'), '保存中…');
  if (!act) { return; }
  var isEdit = PROV_MODAL.mode === 'edit';
  var req = isEdit
    ? send('PUT', '/api/ai/providers/' + encodeURIComponent(PROV_MODAL.pid), body)
    : send('POST', '/api/ai/providers', body);
  req.then(function (r) {
    S.ai = r.settings;
    S.aiEdit = isEdit ? PROV_MODAL.pid : r.id;
    closeProviderModal();
    act.end();
    afterWrite(isEdit ? ('已保存提供方 ' + body.name) : ('已添加提供方 ' + body.name + ' —— 点【获取可用模型】拉模型'));
  }).catch(act.fail('保存失败'));
}
function capBadges(m) {
  function b(on, txt, cls) {
    return '<span class="badge ' + (on ? cls : 'off') + ' mini">' + txt + '</span>';
  }
  // ⚠️ null/undefined = **端点没告诉我们**，跟 false（明确不支持）不是一回事，
  //    显示「未知」而不是「不支持」—— 否则用户会以为模型坏了。
  function cap(v, label, cls) {
    if (v === null || v === undefined) {
      return '<span class="badge mini" title="服务商的模型列表没提供这个能力信息，'
        + '保留你原来的设置">' + label + ' 未知</span>';
    }
    return b(v, label, cls);
  }
  return cap(m.vision, '图片', 'ok') + ' ' + cap(m.tool_calls, '工具', 's')
    + ' ' + cap(m.reasoning, '推理', 'think');
}
/* 🔴 2026-10-06（用户）：「这家服务商的模型」大表格与批量操作整体删除 ——
   选模型走上方【故障转移】的下拉；启停走【+ 获取可用模型】的选择弹窗。
   saveAiModels 保留（选择弹窗确定 / 探测能力仍在用）。 */
function saveAiModels(msg, providerId) {
  var p = providerId ? providerById(providerId) : editingProvider();
  if (!p) return Promise.resolve();
  return send('PUT', '/api/ai/providers/' + encodeURIComponent(p.id), {
    models: (p.models || []).map(function (m) {
      /* 🔴 2026-10-11（P0，交叉审计 W1）：原来只提交 7 个固定键 -> **ttfb_timeout 被抹掉**。
         触发点很日常：改一下模型的启用开关、或点一次「探测能力」，用户给这个模型配的时长就没了。
         这里用展开原对象 + 显式覆盖已知键，未知键（ttfb_timeout 等）**原样带上**。 */
      var rec = {};
      for (var k in m) { if (Object.prototype.hasOwnProperty.call(m, k)) { rec[k] = m[k]; } }
      rec.id = m.id; rec.name = m.name; rec.description = m.description;
      rec.vision = m.vision; rec.tool_calls = m.tool_calls;
      rec.reasoning = m.reasoning; rec.enabled = m.enabled;
      return rec;
    })
  }).then(function (r) {
    S.ai = r.settings;
    if (providerId) S.aiEdit = providerId;
    renderAiProviders();
    afterWrite(msg);
  }).catch(function (e) {
    toast('保存失败：' + e.message, 'bad');
    return loadModels();
  });
}

/* --------------------------- 探测模型能力（task-95） ---------------------------
   用户的问题：「有些模型明明能看图 / 调工具，网页却显示未知，能不能获取时就知道？」
   做法：让后端对每个模型发 2-3 个**最小请求**探出来（vision / tool_calls / reasoning）。
   ⚠️ **会花额度**，所以必须用户主动点，而且要弹确认。
   ⚠️ **手填过的不覆盖**（后端会跳过），优先级 = 手动 > 探测 > 内置表 > 未知。 */
function probeAiCaps() {
  var btn = $('#aiProbeCaps');
  var hint = $('#aiFetchHint');
  var p = editingProvider();
  if (!p) { toast('先添加一个服务商', 'bad'); return; }
  var all = (p.models || []);
  if (!all.length) { toast('这家还没有模型，先点【+ 获取可用模型】', 'bad'); return; }
  var need = all.filter(function (m) {
    return m.vision == null || m.tool_calls == null || m.reasoning == null;
  });
  if (!need.length) { hint.textContent = '这家模型的能力都已经知道了，不用探测。'; return; }
  confirmDialog({
    title: '探测模型能力',
    body: '将对 <b>' + need.length + '</b> 个模型各发 <b>2-3 个最小请求</b>（会消耗少量额度），'
      + '探出「能不能看图 / 能不能调工具 / 有没有思考」。<br><br>'
      + '已经在网页上手填过能力的模型会<b>自动跳过</b>，不会被覆盖。',
    okText: '开始探测'
  }).then(function (ok) {
    if (!ok) return;
    /* 审计 A22：裸 btn.disabled -> asAction（转圈 + 一定恢复） */
    var act = asAction(btn, '探测中…');
    if (!act) { return; }
    hint.textContent = '正在探测 ' + need.length + ' 个模型的能力…（每个 2-3 个极小请求，请稍等）';
    /* ⚠️ 探测是**长任务**（每个模型 2-3 个请求，几十秒到几分钟）：必须显式放宽超时 */
    return send('POST', '/api/ai/probe-caps', { provider_id: p.id }, { timeout: 180000 }).then(function (d) {
      if (!d.ok) {
        patchHtml(hint, '<span class="u-bad">探测失败：' + esc(d.error || '') + '</span>');
        return;
      }
      var by = {};
      (d.results || []).forEach(function (r) { by[r.id] = r; });
      var n = 0, unknown = 0;
      (p.models || []).forEach(function (m) {
        var r = by[m.id];
        if (!r || !r.caps) return;
        var c = r.caps;
        if (c.vision != null) { m.vision = c.vision; n++; }
        if (c.tool_calls != null) m.tool_calls = c.tool_calls;
        if (c.reasoning != null) m.reasoning = c.reasoning;
        if (c.vision == null) unknown++;
      });
      patchHtml(hint, ('探测完成：<b>' + (d.results || []).length + '</b> 个模型，共发 <b>'
        + (d.requests_total || 0) + '</b> 个请求'
        + (unknown ? '；其中 <b>' + unknown + '</b> 个没探出来（保持「未知」，不猜）' : '')
        + '。正在保存…'))


;
      return saveAiModels('已保存探测到的模型能力');
    }).catch(function (e) {
      hint.textContent = '探测失败：' + e.message;
    }).then(function () { act.end(); });
  });
}
function fetchAiModels(force) {
  var btn = $('#aiFetch');
  /* 审计 A22：裸 btn.disabled -> asAction */
  var act = asAction(btn, force ? '重新拉取…' : '拉取中…');
  if (!act) { return; }
  $('#aiFetchHint').textContent = force ? '正在强制重新拉取…' : '正在向服务商拉取模型列表…';
  var prov = editingProvider();
  if (!prov) { act.end(); toast('先添加一个服务商', 'bad'); return; }
  $('#aiFetchHint').textContent = (force ? '正在强制重新拉取 ' : '正在向 ') + (prov.name || prov.id) + ' 拉取模型列表…';
  /* ⚠️ 拉模型列表要等服务商远端返回（慢的时候几十秒）：显式放宽到 180 秒 */
  send('POST', '/api/ai/providers/' + encodeURIComponent(prov.id) + '/fetch-models',
       { force: !!force }, { timeout: 180000 }).then(function (d) {
    if (!d.ok) {
      patchHtml($('#aiFetchHint'), ('<span class="u-bad">拉取失败：' + esc(d.error || '')
        + '</span>' + (d.url ? ' <span class="mono">' + esc(d.url) + '</span>' : '')))
;
      return;
    }
    patchHtml($('#aiFetchHint'), ('已从 <span class="mono">' + esc(d.url) + '</span>（' + esc(prov.name)
      + '）拿到 <b>' + d.count + '</b> 个可用模型（当前启用 ' + (d.added_count || 0) + ' 个）'
      + (d.cached ? '（' + d.age_sec + ' 秒前查过，' + d.ttl_sec + ' 秒内不重复请求）' : '（刚拉取）') + '。'))

;
    openAiPicker(d.models || [], $('#aiPickModal').classList.contains('show'));
    /* 🔴 2026-10-18：拉取成功 = 服务端远端目录已更新 -> 主表格下拉/服务商卡片立刻按新目录
       重算（用户要求「重新拉取后同步更新」）。不这么做的话，厂商刚删掉的模型要等到
       下一次保存/切页才从下拉里消失。 */
    try { loadFailover(); } catch (e2) { console.error('拉取后刷新故障转移失败：', e2); }
    try { loadModels(); } catch (e2) { console.error('拉取后刷新模型设置失败：', e2); }
  }).catch(function (e) {
    $('#aiFetchHint').textContent = '拉取失败：' + e.message;
  }).then(function () { act.end(); });
}

/* --------------------------- 模型选择面板（task-19） ---------------------------
   双向面板：勾着 = 启用（留在表格里），取消勾 = 移除；点【确定】按差异一次改完。
   用户的实际用法是"我有 14 个，只想留 3 个" —— 取消 11 个再点确定就行，
   不用"关弹窗 -> 回表格 -> 勾 11 行 -> 批量删除"绕一圈。
   规则：① 已启用的默认**勾着**，未启用默认**空着**（不预勾）
        ② 全选只作用于**当前搜索筛出来的**那些 ③ 没有任何变化时【确定】禁用 */
function openAiPicker(catalog, keepPicks) {
  var old = S.aiPicked || {};
  S.aiCatalog = catalog || [];
  S.aiPicked = {};
  (S.aiCatalog).forEach(function (m) {
    // 首次打开：以"已启用"为初始勾选；重新拉取时保留用户刚才的勾选
    S.aiPicked[m.id] = keepPicks && (m.id in old) ? !!old[m.id] : !!m.added;
  });
  if (!keepPicks) {
    S.aiPickQuery = '';
    $('#aiPickSearch').value = '';
  }
  openModal('aiPickModal');
  renderAiPicker();
  if (!keepPicks) setTimeout(function () { $('#aiPickSearch').focus(); }, 40);
}
function closeAiPicker() { closeModal('aiPickModal'); }
function pickerFiltered() {
  var q = (S.aiPickQuery || '').toLowerCase();
  return (S.aiCatalog || []).filter(function (m) {
    if (!q) return true;
    return (m.id || '').toLowerCase().indexOf(q) >= 0
      || (m.name || '').toLowerCase().indexOf(q) >= 0;
  });
}
function pickedCount() {
  var n = 0;
  Object.keys(S.aiPicked || {}).forEach(function (k) { if (S.aiPicked[k]) n++; });
  return n;
}
function renderAiPicker() {
  var rows = pickerFiltered();
  var addedTotal = (S.aiCatalog || []).filter(function (m) { return m.added; }).length;
  var outsideN = pickerOutside().length;
  patchHtml($('#aiPickHint'), ('<b>勾选 = 启用</b>（加进下方表格），<b>取消勾选 = 移除</b>。'
    + '当前启用 ' + addedTotal + ' 个 —— 想只留几个，把不要的取消掉再点确定即可。'
    + (outsideN ? ('<br><span class="u-bad">另有 ' + outsideN
        + ' 个已不在厂商清单里（旧模型），点【确定】会一起移除。</span>') : '')))


;
  if (!rows.length) {
    patchHtml($('#aiPickList'), '<div class="empty">没有匹配「' + esc(S.aiPickQuery) + '」的模型</div>');
  } else {
    var activeId = (S.ai || {}).active_model || '';
    patchHtml($('#aiPickList'), (rows.map(function (m) {
      var on = !!S.aiPicked[m.id];
      var tag = (m.id === activeId && on) ? '<span class="badge mini">当前</span>'
        : (m.added ? '<span class="badge s mini">已启用</span>' : '');
      return '<label class="pick-row' + (on ? ' on' : '') + '">'
        + '<input type="checkbox" data-pick="' + esc(m.id) + '"' + (on ? ' checked' : '') + '>'
        + '<span class="pick-id">' + esc(m.id) + '</span>'
        + '<span class="pick-name">' + esc(m.name || '') + '</span>'
        + '<span class="pick-tags">' + tag + capBadges(m) + '</span></label>';
    }).join('')))


;
    /* 🔴 2026-12-06（审计 A01）：容器委托，只绑一次。
       以前每次 renderAiPicker 都逐颗勾选框 addEventListener；内容没变时 patchHtml 不换 DOM
       -> 勾一次会跑 N 次（同一个 id 被写 N 次、底部计数被刷 N 次）。
       ⚠️ 仍然**不能整块重绘**：重绘会把用户刚点的那一行换成新节点，手快连点两下时
          第二次点的是已经被替换掉的旧节点，那一下就被吞了。所以只就地改这一行的样式。 */
    bindDelegated($('#aiPickList'), 'change', '[data-pick]', function (ev, el) {
      var id = el.getAttribute('data-pick');
      S.aiPicked[id] = el.checked;
      var row = el.parentNode;
      if (row && row.classList) row.classList.toggle('on', el.checked);
      updatePickerFooter();
    });
  }
  $('#aiPickAllScope').textContent = S.aiPickQuery
    ? ('（筛选出 ' + rows.length + ' 个）') : ('（全部 ' + rows.length + ' 个）');
  updatePickerFooter();
}
function updatePickerFooter() {
  var rows = pickerFiltered();
  var pickedHere = rows.filter(function (m) { return S.aiPicked[m.id]; }).length;
  var all = $('#aiPickAll');
  all.disabled = rows.length === 0;
  all.checked = rows.length > 0 && pickedHere === rows.length;
  all.indeterminate = pickedHere > 0 && pickedHere < rows.length;
  $('#aiPickCount').textContent = '已勾选 ' + pickedHere + ' 个 / 本页 ' + rows.length + ' 个';
  var d = pickerDiff();
  $('#aiPickAdd').disabled = (d.add === 0 && d.remove === 0);
  $('#aiPickAdd').textContent = (d.add || d.remove) ? '确定' : '确定（无变化）';
  patchHtml($('#aiPickDiff'), ((d.add || d.remove)
    ? ('将新增 <b>' + d.add + '</b> 个 · 将移除 <b>' + d.remove + '</b> 个'
       + (d.outside ? ('（其中 <b>' + d.outside + '</b> 个已不在厂商清单）') : ''))
    : '没有变化'))


;
  $('#aiPickDiff').style.color = (d.add || d.remove) ? 'var(--fg)' : 'var(--dim)';
}
/* 上次启用、但这次厂商清单里没有的模型（= 已下架）。确认后移除，让启用列表和
   弹窗里看到的勾选严格对齐；清单为空时不当成"全没了"（拉取异常不能一键清空）。 */
function pickerOutside() {
  var catalog = S.aiCatalog || [];
  if (!catalog.length) { return []; }
  var inCat = {};
  catalog.forEach(function (m) { inCat[m.id] = 1; });
  return (((editingProvider() || {}).models) || []).filter(function (m) {
    return m && !inCat[m.id];
  });
}
function pickerDiff() {
  var catalog = S.aiCatalog || [];
  var have = {};
  ((editingProvider() || {}).models || []).forEach(function (m) { have[m.id] = 1; });
  var add = 0, remove = 0;
  catalog.forEach(function (m) {
    if (S.aiPicked[m.id] && !have[m.id]) add++;
    if (!S.aiPicked[m.id] && have[m.id]) remove++;
  });
  // 已下架的旧模型也在这份"会移除"里（front-end 与后端 /api/ai/models 口径一致）
  var outside = pickerOutside().length;
  return { add: add, remove: remove, outside: outside };
}
function applyPickerSelection() {
  var catalog = S.aiCatalog || [];
  var d = pickerDiff();
  if (!d.add && !d.remove) { closeAiPicker(); return; }
  var prov = editingProvider();
  if (!prov) { closeAiPicker(); return; }
  var inCat = {};
  catalog.forEach(function (m) { inCat[m.id] = 1; });
  var next = [];
  // ① 目录里勾着的：已有的原样保留，没有的按目录信息加进来
  catalog.forEach(function (m) {
    if (!S.aiPicked[m.id]) return;
    var cur = aiModelById(m.id);
    next.push(cur || { id: m.id, name: m.name, description: m.description, vision: m.vision,
                       tool_calls: m.tool_calls, reasoning: m.reasoning, enabled: true });
  });
  // ② 上次启用、但这次厂商清单里没有的 = 已下架 -> 确认后一起移除。

  //    以前这里原样保留，于是厂商删掉的旧模型永远留在启用列表里、下拉里冒出来。
  //    ⚠️ 这次清单为空（拉取异常/厂商返回空）时保守保留，不能一键清空用户配置。
  var droppedOutside = d.outside || 0;
  if (!catalog.length) {
    (prov.models || []).forEach(function (m) { if (!inCat[m.id]) { next.push(m); } });
    droppedOutside = 0;
  }
  var isCur = (S.ai || {}).active_provider === prov.id;
  var active = isCur ? ((S.ai || {}).active_model || '') : '';
  var activeKept = !isCur || !active || next.some(function (m) { return m.id === active; });
  /* 🔴 2026-12-06（审计 A15）：activeFix 失败**不许再被吞**。
     以前是 .catch(function () {}) —— 这条 PUT 挂了也照样往下走，最后 toast 还写
     「当前模型切到 X」，而服务端的 active_model 其实还是旧的（用户被成功文案骗了）。
     现在：把失败对象**带下去**（reject 转成返回值），最后由一处统一决定文案 ——
     · 切成 -> 「当前模型切到 X」；
     · 没切成 -> 明说「没切成」+ 原因 + 让人去哪儿手动改。 */
  var activeFix = Promise.resolve(true);
  var activeWant = '';
  if (isCur && !activeKept) {
    activeWant = next.length ? next[0].id : '';
    active = activeWant;
    /* ⚠️ 必须先等 active_model 落盘，再保存模型列表。两个 PUT 并发时各自 load 一份旧设置，
       后写的会把先写的覆盖掉（典型结果：刚清掉的旧模型又回到 models 里）。 */
    activeFix = send('PUT', '/api/ai/settings', { active_model: activeWant }).then(function () {
      return true;
    }, function (e) {
      return e || new Error('未知错误');
    });
  }
  prov.models = next;
  closeAiPicker();
  activeFix.then(function (fixErr) {
    var okFix = (fixErr === true);
    if (!okFix) {
      toast('启用列表已更新，但「当前模型」没切成：'
        + ((fixErr && fixErr.message) || fixErr || '未知错误')
        + '（请到上面【故障转移】里手动设主家的模型）', 'bad');
    }
    saveAiModels('已更新「' + prov.name + '」的启用列表：新增 ' + d.add + ' 个 · 移除 ' + d.remove + ' 个'
      + (droppedOutside ? ('（其中 ' + droppedOutside + ' 个已从厂商清单消失）') : '')
      + (activeKept ? '' : (okFix
          ? ('；当前模型切到 ' + (activeWant || '无'))
          : '；⚠️ 当前模型没切成（仍是原来那个）')));
  });
}
/* ------------------------------------------------------------------ 图片跟随窗口（2026-12-06）
   用户：「这个图片跟随最新消息的时间可不可以我自己在前端调？就好像群聊的压缩水位 背景消息
         都是我可以自己调的一样」。口径与压缩水位同构：kv 存、机器人每轮现读（下一轮生效）。
   ⚠️ 0 是**有含义的值**（关闭自动带图），所以不能用 n || 默认 那种写法把它吃掉。 */
function loadImgWindow() {
  var input = $("#imgWinInput"), hint = $("#imgWinHint");
  /* 2026-12-06（用户：「少了个跟随图片的最大数量自定义 因为我们最大数量好像写死在代码里面」）：
     张数与时间窗同一个接口、同一个 kv 键 —— 一次 GET 两行都填，不各拉一次。 */
  var mxIn = $("#imgMaxInput"), mxHint = $("#imgMaxHint");
  if (!input && !mxIn) { return Promise.resolve(); }
  return get("/api/img_window").then(function (d) {
    if (input && document.activeElement !== input) { input.value = d.asker_seconds; }
    if (mxIn && document.activeElement !== mxIn) { mxIn.value = d.max_count; }
    if (hint) {
      hint.textContent = "当前：" + d.asker_seconds + " 秒"
        + (d.asker_seconds > 0 ? "" : "（已关闭自动带图）")
        + " · 配置默认 " + d.config_seconds + " 秒 · 改完下一轮生效";
    }
    if (mxHint) {
      mxHint.textContent = "当前：最多 " + d.max_count + " 张"
        + " · 配置默认 " + d.config_max_count + " 张 · 改完下一轮生效";
    }
    return d;
  }).catch(function (e) {
    if (hint) { hint.textContent = "读取失败：" + e.message; }
    if (mxHint) { mxHint.textContent = "读取失败：" + e.message; }
  });
}
function saveImgWindow(btn) {
  var input = $("#imgWinInput"), hint = $("#imgWinHint");
  if (!input) { return; }
  var act = asAction(btn, "保存中…");
  if (!act) { return; }
  send("PUT", "/api/img_window", { asker_seconds: Number(input.value) }).then(function (d) {
    if (hint) {
      hint.textContent = "已保存：" + d.asker_seconds + " 秒"
        + (d.asker_seconds > 0 ? "" : "（已关闭自动带图）") + "（下一轮生效）";
    }
    act.ok("已保存（下一轮对话生效）");
  }).catch(act.fail("保存失败"));
}
function saveImgMax(btn) {
  var input = $("#imgMaxInput"), hint = $("#imgMaxHint");
  if (!input) { return; }
  var act = asAction(btn, "保存中…");
  if (!act) { return; }
  send("PUT", "/api/img_window", { max_count: Number(input.value) }).then(function (d) {
    if (hint) { hint.textContent = "已保存：最多 " + d.max_count + " 张（下一轮生效）"; }
    act.ok("已保存（下一轮对话生效）");
  }).catch(act.fail("保存失败"));
}

function aiModelById(id) {
  var list = ((editingProvider() || {}).models) || [];
  for (var i = 0; i < list.length; i++) { if (list[i].id === id) return list[i]; }
  return null;
}
function testAi() {
  /* 🔴 2026-10-09：页头和「服务商」区**各有一个**「测试连接」——原来两个按钮共用
     id="aiTest"（HTML 里重复 id），而这里 $('#aiTest') 只取得到第一个，绑定也只绑了
     第一个 -> 服务商区那个按钮**点了没反应**。现在两个共用 class=ai-test-btn。 */
  var btns = Array.prototype.slice.call(document.querySelectorAll('.ai-test-btn'));
  /* 🔴 2026-12-06：原来收尾那行写的是 btn.disabled = false，而 btn 在本函数里根本没声明
     （strict 模式必抛 ReferenceError）-> 链尾的恢复永远执行不到 -> 「测试连接」点一次之后
     两颗按钮永久变灰，再点没反应。现在用 busy() 统一接管：请求期间转圈 + 换文案，
     无论成功/失败/抛错都恢复（done 走 then 的双回调）。 */
  var _restores = btns.map(function (b) { return busy(b, '测试中…'); });
  var _resEl = $('#aiTestResult');
  if (_resEl) { _resEl.textContent = '正在用当前配置真发一次请求…'; }
  /* ⚠️ 这是**真发一次模型请求**（长答案 + 思考可能跑几十秒）：显式放宽到 120 秒，
     否则会被 api() 的 30 秒默认超时误判成失败。 */
  send('POST', '/api/ai/test', {
    model: (S.ai || {}).active_model || '',
    reasoning_effort: S.aiEffort || '',
    temperature: (S.ai || {}).temperature
  }, { timeout: 120000 }).then(function (d) {
    if (!d.ok) {
      patchHtml($('#aiTestResult'), ('<span class="u-bad">❌ 连接失败（'
        + (d.ms == null ? '?' : d.ms) + ' ms）：' + esc(d.error || '') + '</span>'))
;
      return;
    }
    var u = d.usage || {};
    var det = u.completion_tokens_details || {};
    var rt = det.reasoning_tokens != null ? det.reasoning_tokens : (u.reasoning_tokens || 0);
    var shown = d.reply || '';
    var extra = '';
    if (!shown) {
      shown = d.thinking || '（空）';
      extra = d.thinking ? '（回复为空，这是模型的思考内容）' : '（模型没返回内容）';
    }
    patchHtml($('#aiTestResult'), ('✅ 连接正常：<b>' + d.ms + ' ms</b> · 模型 <span class="mono">'
      + esc(d.model) + '</span> · 挡位 ' + esc(d.reasoning_effort || '不声明')
      + ' · 回复「' + esc(shown) + '」' + extra
      + ' · tokens：输入 ' + (u.prompt_tokens || 0) + ' / 输出 ' + (u.completion_tokens || 0)
      + ' / 合计 ' + (u.total_tokens || 0) + (rt ? '（思考 ' + rt + '）' : '')))


;
  }).catch(function (e) {
    $('#aiTestResult').textContent = '连接失败：' + e.message;
  }).then(function () { _restores.forEach(function (f) { f(); }); },
         function () { _restores.forEach(function (f) { f(); }); });
}
