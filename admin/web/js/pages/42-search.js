/* ==========================================================================
   pages/42-search.js —— 联网搜索设置
   来源：原 admin/web/app.js 第 4962-5162 行（共 201 行），按原文件顺序原样切出，逻辑零改动。
   加载顺序见 admin/web/index.html；经典 script（非 ES module / 无构建）。
   ⚠️ 文件头这条 'use strict' 是拆分为多文件后补的：原单文件的 directive 只作用于单个 script，
      拆开后每个文件各声明一次，才能保持与原来一致的严格模式（行为不变）。
   ========================================================================== */
'use strict';

/* ---------------------------- 联网搜索设置 ---------------------------- */
function searchOptionById(id) {
  var list = ((S.ai || {}).search || {}).options || [];
  for (var i = 0; i < list.length; i++) { if (list[i].id === id) return list[i]; }
  return null;
}
/* 选中「已知不支持搜索」的服务商时给一行黄字提醒。
   判据来自探测缓存（服务商维度：有没有过任意一次成功），**不硬编码哪家不行**。 */
function updateSearchWarn() {
  var el = $('#aiSearchWarn');
  if (!el) return;
  var o = searchOptionById($('#aiSearchProvider').value);
  if (o && o.supported === false) {
    el.style.display = '';
    el.textContent = '⚠️ 「' + o.name + '」已知不支持搜索'
      + (o.tested_at_text ? ('（' + o.tested_at_text + ' 实测）') : '')
      + '。选了它搜索会失败，但不会编造 —— 建议改选「自动」或支持搜索的服务商。';
  } else {
    el.style.display = 'none';
    el.textContent = '';
  }
}
function renderAiSearch(d) {
  d = d || S.ai || {};
  var s = d.search || {};
  S.aiSearch = s;
  var sel = $('#aiSearchProvider');
  var prev = sel.value;
  var opts = ['<option value="">自动（优先用主服务商的搜索）</option>'];

  var sopts = (s.options || []).filter(function (o) {
    var p = providerById(o.id);
    return !p || p.enabled !== false;
  });
  if (s.provider && !sopts.some(function (o) { return o.id === s.provider; })) {
    var _full = providerById(s.provider) || {};
    opts.push('<option value="' + esc(s.provider) + '">' + esc(_full.name || s.provider) + '（已停用或已删）</option>');
  }
  sopts.forEach(function (o) {
    // supported === false -> 探测过且全失败，标出来；没探过（null）不表态
    var label = o.name + '（' + (o.base_url || '') + '）' + (o.supported === false ? ' (不支持搜索)' : '');
    opts.push('<option value="' + esc(o.id) + '">' + esc(label) + '</option>');
  });
  patchHtml(sel, opts.join(''));
  // 只覆盖"用户没在编辑"的控件（焦点判断）：既不打断输入，也能让服务端的新值落地
  var af = document.activeElement;
  var want = (S.aiDirty && prev) ? prev : (s.provider || '');
  if (af !== sel) sel.value = want;
  if (sel.selectedIndex < 0) sel.value = '';        // 选项消失了就回到「自动」
  if (af !== $('#aiSearchEnabled')) $('#aiSearchEnabled').checked = !!s.enabled;
  if (af !== $('#aiSearchModel')) { $('#aiSearchModel').value = s.model || ''; $('#aiSearchModel')._cur = s.model || ''; }
  renderSearchModels();                 // task-145③：模型下拉跟着服务商联动
  $('#aiSearchHint').textContent = s.provider ? '固定使用指定服务商' : '自动';
  $('#aiSearchEff').textContent = s.effective_hint || '';
  $('#aiSearchCost').textContent = s.cost_hint || '';
  updateSearchWarn();
}
/* task-145③：搜索模型 = 「下拉 + 可自定义」（和辅助任务那套联动一致）。
   · 选了某家 -> 列它家的 models[]
   · 选「自动」-> 一项「自动（现在会用：<后端解析出来的模型>）」+ 值就是空串（= 继续自动，不钉死模型）
   · 老数据里手输的模型不在列表里 -> 自动切到「自定义…」并填回输入框（**不丢用户原来的设置**） */
function renderSearchModels() {
  var s = S.aiSearch || {};
  var sel = $('#aiSearchModelSel'), box = $('#aiSearchModel');
  if (!sel || !box) { return; }
  var pid = $('#aiSearchProvider') ? $('#aiSearchProvider').value : '';
  var prev = box._cur;                                  // 上一次渲染时那个值（用户可能改了）
  var cur = (S.aiDirty && prev != null) ? prev : (s.model || '');
  var prov = searchOptionById(pid);
  var models = (prov && prov.models) || [];
  var opts = [];
  if (!pid) {
    // ⭐ 「自动」时要**显示自动会用哪个**（后端给了 auto_main_provider / auto_main_model）
    var _auto = s.auto_main_provider && s.auto_main_model
      ? (s.auto_main_provider + ' / ' + s.auto_main_model)
      : (s.model || '由服务商决定');
    opts.push('<option value="">自动（现在会用：' + esc(_auto) + '）</option>');
  } else {
    models.forEach(function (m) { opts.push('<option value="' + esc(m) + '">' + esc(m) + '</option>'); });
  }
  opts.push('<option value="__custom__">自定义…（手输模型名）</option>');
  patchHtml(sel, opts.join(''));
  // ⚠️ 「自动」时后端给的 s.model 就是**它解析出来的那个模型**（用户并没有"钉死"某个模型）
  //    -> 所以一律按「自动」显示（选项里带上"现在会用：X"），不要落成「自定义…」

  var known = !pid || models.indexOf(cur) >= 0;
  if (known) { sel.value = cur || ''; }
  else if (cur) { sel.value = '__custom__'; }
  else { sel.value = pid ? (models[0] || '__custom__') : ''; }
  var custom = (sel.value === '__custom__');
  box.style.display = custom ? '' : 'none';
  box.value = custom ? (cur || '') : (sel.value || '');
  box._cur = box.value;
}
function saveAiSearchInto(body) {
  body.search = {
    enabled: $('#aiSearchEnabled').checked,
    provider: $('#aiSearchProvider').value || '',
    model: $('#aiSearchModel').value || ''
  };
  return body;
}
/* 🔴 2026-10-06（用户要求）：这个按钮测的是**这个输入框里的查询内容** ——
   输什么就按什么搜，用户才知道「它是不是搜对了」。留空 = 后端用内置的时效性问题（PROBE_QUERY）。
   ⚠️ 「搜索助手提示词」编辑框已从界面移除（他本来要的就是这个测试框）；后端那段提示词照旧生效。 */
function testAiSearch() {
  var btn = $('#aiSearchTest');
  var out = $('#aiSearchResult');
  var pid = $('#aiSearchProvider').value || ((S.ai || {}).active_provider || '');
  var model = $('#aiSearchModel').value || '';
  if (pid === '' ) { pid = (S.ai || {}).active_provider || ''; }   // 自动 = 先测主服务商
  var query = ($('#aiSearchQuery') ? $('#aiSearchQuery').value : '').trim();   // 空 = 用内置问题
  /* 审计 A22：裸 btn.disabled -> busy()（转圈 + 换文案；成功/失败/抛错都一定恢复） */
  var done = busy(btn, '测试中…');
  out.textContent = '正在真发一次最小搜索请求（会花掉少量 token）…\n'
    + '搜索内容：' + (query ? ('「' + query + '」') : '（留空 -> 用内置的时效性问题）');
  /* ⚠️ 这里会**真发一次联网搜索**（含服务商往返）：显式放宽到 60 秒，
     别让 api() 的 30 秒默认超时把它误判成"测试失败"。 */
  api('/api/ai/search/test', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ provider: pid, model: model, query: query }),
    timeout: 60000
  })
    .then(function (r) {
      // 🔴 task-144：用户把这一行读成了「保存失败」——所以必须**点明它是测试结果**，
      //    并且**明说不影响保存**（那正是他困惑的点）。
      var msg = String(r.message || '');
      var used = String(r.query || query || '');      // 后端回**实际发出去的那句**（留空时是内置问题）
      var qline = used ? ('\n搜索内容：「' + used + '」') : '';
      if (r.ok) {
        out.textContent = '✅ 测试通过：' + msg + qline
          + (r.snippet ? ('\n搜索结果：「' + r.snippet + '」') : '');
      } else {
        out.textContent = '⚠️ 测试失败：' + msg + qline
          + '\n（这只是「搜索能力测试」的结果 —— 不影响保存，搜索设置照样能存进去；'
          + '但搜索功能用不了）';
        if (msg.indexOf('不支持') >= 0) {
          out.textContent += '\n👉 建议把上面的【搜索服务商】改回「自动」（或换一家支持搜索的）后再点保存。';
        }
      }
      out.style.color = r.ok ? 'var(--ok)' : 'var(--warn)';
      // ⚠️ task-144：探测会写服务端的探测缓存 -> 按规矩要走 afterWrite（统一收口，论构守卫也要求）。
      //    它不会再清掉「● 有未保存的改动」了 —— 因为刷新已经改成"只有保存成功才清"（见上面 renderAi）。
      afterWrite(r.message);
    })
    .catch(function (e) {
      out.textContent = '⚠️ 测试失败（网络 / 接口错误）：' + e.message
        + '\n（这只是「搜索能力测试」的结果 —— 不影响保存）';
      out.style.color = 'var(--warn)';
    })
    .then(done, done);
}
/* 🔴 2026-10-06（用户要求）：界面上的「搜索助手提示词」编辑框已**整块移除** ——
   用户要的是它旁边那个**测试查询内容**输入框（输什么就搜什么）。
   ⚠️ 后端一律保留：GET/PUT /api/search_sys + data/search_sys.txt 覆盖照旧生效（只是界面不出现）。
   所以这里不再有 loadSearchSys / saveSearchSys / searchSysMetaPaint；别再按旧名字找它们。 */

/* 🔴 2026-12-06（审计 A04）：四个数字框**原来没有任何前端校验**。
   Number('') = 0，于是「把 max_tokens 清空 -> 点保存」这一步会把 0 发上去；
   后端是**夹紧**而不是拒绝（admin/routers/ai.py 的 _as_int(..., lo=1)），
   最后落盘 max_tokens = 1 —— 模型从此只能输出 1 个 token，而 toast 还写「已保存」。
   这里在**发送前**拦下来：不合格 -> 字段旁红字 + .bad 边框 + 聚焦第一个错的，**不发请求**。
   ⚠️ 错误提示节点是 **JS 现建**的（span[data-aierr] 插在该输入框的父节点里），
      不改 index.html/CSS：.bad 与 .u-bad 两个类站内已有（服务商弹窗的字段校验就在用）。 */
function aiNumFieldError(input, msg) {
  if (!input) { return; }
  var id = input.id || 'x';
  var box = document.querySelector('[data-aierr="' + id + '"]');
  if (!box) {
    box = document.createElement('span');
    box.className = 'hint u-bad u-m0';
    box.setAttribute('data-aierr', id);
    box.style.display = 'none';
    if (input.parentNode) { input.parentNode.appendChild(box); }
  }
  if (!box) { return; }
  box.textContent = msg || '';
  box.style.display = msg ? '' : 'none';
  input.classList.toggle('bad', !!msg);
}
/* 校验 + 取值：合格返回 {temperature, max_tokens, image_temperature, image_max_tokens}，
   不合格返回 null（已就地标红 + 聚焦 + toast 说明）。 */
function validateAiNumbers() {
  var specs = [
    { key: 'temperature', sel: '#aiTemp', label: 'temperature', min: 0, max: 2 },
    /* 🔴 2026-12-06（用户）：0 / 留空 = 自动 —— 厂商声明多少就用多少，厂商没声明就不发这个参数 */
    { key: 'max_tokens', sel: '#aiMaxTokens', label: 'max_tokens', min: 0, max: 2000000, int: true, auto: true },
    { key: 'image_temperature', sel: '#aiImgTemp', label: '看图 temperature', min: 0, max: 2 },
    { key: 'image_max_tokens', sel: '#aiImgMax', label: '看图 max_tokens', min: 1, max: 32000, int: true }
  ];
  var vals = {}, errs = [], firstBad = null;
  specs.forEach(function (s) {
    var el = $(s.sel);
    if (!el) { return; }
    var raw = String(el.value == null ? '' : el.value).trim();
    var v = Number(raw);
    var msg = '';
    if (!raw) {
      /* 🔴 2026-12-06（用户）：max_tokens 留空 = 自动（厂商给多少用多少）。
         以前这里一律「不能为空」，逼着填一个数 -> 等于本地替厂商拍上限。 */
      if (s.auto) { aiNumFieldError(el, ''); vals[s.key] = 0; return; }
      msg = '不能为空（' + s.label + ' 必填）';
    }
    else if (!isFinite(v)) { msg = '必须是数字'; }
    else if (v < s.min || v > s.max) { msg = '范围是 ' + s.min + ' ~ ' + s.max; }
    else if (s.int && Math.round(v) !== v) { msg = '必须是整数'; }
    aiNumFieldError(el, msg);
    if (msg) {
      errs.push(s.label + ' ' + msg);
      if (!firstBad) { firstBad = el; }
    } else {
      vals[s.key] = v;
    }
  });
  if (firstBad) {
    try { firstBad.focus(); if (firstBad.select) { firstBad.select(); } } catch (e) { /* 元素可能已不在 */ }
    toast('这几个数字没填对，还没保存：' + errs.join('；'), 'bad');
    return null;
  }
  return vals;
}

/* 顶部【保存设置】：只管全局标量（挡位 / 采样）。
   服务商的名称/地址/密钥在【编辑这家信息】弹窗里保存（同一套表单+校验）。 */
function saveAi() {
  var d = S.ai || {};
  var prov = editingProvider();
  // 服务商的名称/地址/密钥由【编辑这家信息】那个弹窗负责；这里只存全局标量（挡位/采样）
  var nums = validateAiNumbers();          /* A04：不合格 -> 就地标红 + 聚焦，**一个字节都不发** */
  if (!nums) { return; }
  /* 审计 A22：裸 btn.disabled -> asAction（在途锁 + 转圈换文案 + 失败必反馈 + 一定恢复） */
  var act = asAction($('#aiSave'), '保存中…');
  if (!act) { return; }
  var gbody = {
    reasoning_effort: S.aiEffort || '',
    temperature: nums.temperature,
    max_tokens: nums.max_tokens,
    image_temperature: nums.image_temperature,
    image_max_tokens: nums.image_max_tokens
  };
  saveAiSearchInto(gbody);          // 联网搜索设置跟着【保存设置】一起提交
  gbody.aux = collectAux();         // task-142：辅助任务用哪家（空 provider = 跟主家）
  send('PUT', '/api/ai/settings', gbody).then(function (nd) {
    S.ai = nd;
    markAiDirty(false);              // ✅ task-144/145：**保存成功**才清「有未保存的改动」（刷新不清）
    // ⚠️ 后端还没支持 aux 时（task-143 还没落盘）-> **明说**，别让用户以为保存成功了却什么也没发生。
    // ⭐ 但不能只看 PUT 的回包：**回包不带 aux ≠ 后端不支持**（可能只是它没回这个字段）。
    //    所以回包里没有就**再 GET 一次确认**，以落盘结果为准（否则后端修好后这里会一直误报）。
    var _h = $('#auxHint');
    if (_h) {
      var _ok = !!(nd && nd.aux);
      if (!_ok) {
        get('/api/ai/settings').then(function (d2) {
          S.ai = d2;
          var nowOk = !!(d2 && d2.aux);
          _h.textContent = nowOk ? '' : '后端还没支持这两个设置（等后端更新后再保存）';
          _h.style.color = nowOk ? '' : 'var(--warn)';
        }).catch(function (e2) {
          /* 只是"确认 aux 存没存上"的复核请求失败 —— 不能静默（否则这一行永远停在旧文案） */
          _h.textContent = '没法确认辅助任务设置是否落盘：' + ((e2 && e2.message) || '未知错误');
          _h.style.color = 'var(--warn)';
        });
      } else {
        _h.textContent = '';
        _h.style.color = '';
      }
    }
    act.end();
    afterWrite('已保存 AI 设置（服务商 / 挡位 / 辅助任务链）：当前服务商 ' + (prov ? prov.name : '—') + ' · 模型 '
      + (nd.active_model || '—') + ' · 挡位 ' + (nd.reasoning_effort || '不声明')
      + '（机器人下一次调用生效）' + ' · 🔗 ' + auxChainsSummary());
  }).catch(act.fail('保存失败'));
}
