/* ==========================================================================
   pages/21-persona.js —— 人设页（人设/记忆标准/各提示词编辑器）
   来源：原 admin/web/app.js 第 2976-3212 行（共 237 行），按原文件顺序原样切出，逻辑零改动。
   加载顺序见 admin/web/index.html；经典 script（非 ES module / 无构建）。
   ⚠️ 文件头这条 'use strict' 是拆分为多文件后补的：原单文件的 directive 只作用于单个 script，
      拆开后每个文件各声明一次，才能保持与原来一致的严格模式（行为不变）。
   ========================================================================== */
'use strict';

/* ------------------------------------------------------------------ 人设 */
/* 🔴 2026-12-05（阶段 1.3）：「重新载入」从「重载全部 8 张卡」改成「只重载当前这一张」。
   旧行为：点一下 -> loadPersona() 把 8 个编辑框**全部**从后端回填 ——
   你在「检索规划」卡里改了 500 字还没保存，切到「它是谁」点一下重新载入，那 500 字就没了。
   ⭐ 现在：① 只重载当前可见的那张卡；② 当前卡自己有未保存改动时先问一句（真会丢东西）。
   ⚠️ 别的卡有未保存改动**不受影响**（一个字节都不碰）—— 这就是「只重载当前卡」的意义。 */
var PERSONA_CARD_LOADERS = {
  who: function () { return get('/api/persona').then(function (d) {
           $('#personaText').value = d.text || '';
           $('#personaMeta').textContent = (d.length || 0) + ' 字符';
         }); },
  crit: loadMemoryCriteria,
  kbp: loadKbplanSys,
  toolplan: loadToolPlan,
  tail: loadTailReminder,
  stickert: loadStickerTags,
  digestp: loadDigestPrompt,
  summary: loadSummaryCard
};
/* 每张卡的 meta 节点 —— 「未保存」判定和「读取失败」落点都用这一份映射。 */
var PERSONA_CARD_META = { who: '#personaMeta', crit: '#memCritMeta', kbp: '#kbpSysMeta',
                          toolplan: '#toolPlanMeta', tail: '#tailMeta', stickert: '#stickerTagsMeta',
                          digestp: '#digestPromptMeta', summary: '#sumBgPromptMeta' };
/* 当前卡有没有未保存的改动（各卡的 meta 里带「（未保存）」就是有）。 */
function personaCardDirty(name) {
  var el = $(PERSONA_CARD_META[name] || '');
  return !!(el && /未保存/.test(el.textContent || ''));
}
function personaCurrentCard() {
  var box = $$('#personaDetail [data-pcard]').filter(function (b) { return !b.hidden; })[0];
  return box ? box.getAttribute('data-pcard') : 'who';
}
function personaReloadCurrentCard() {
  var name = personaCurrentCard();
  var load = PERSONA_CARD_LOADERS[name];
  if (!load) { return Promise.resolve(); }
  var go = function () {
    return Promise.resolve(load()).then(function () {
      toast('已重新载入这一张（其它卡没动）', 'ok');
    }).catch(function (e) { toast('重新载入失败：' + e.message, 'bad'); });
  };
  if (!personaCardDirty(name)) { return go(); }
  /* 当前卡自己就有未保存改动 -> 真的会丢，先问。 */
  return confirmDialog({
    title: '重新载入会丢掉这一张的未保存改动',
    body: '你在这一张里改的内容还没保存，重新载入会用后端的版本覆盖它。<br>其它卡片不受影响。',
    okText: '放弃改动并重载', danger: true
  }).then(function (yes) { return yes ? go() : null; });
}
/* ============================================================================
   按需加载：每张卡第一次显示时才拉数据（loaded 标记防重复拉）。
   ----------------------------------------------------------------------------
   ⚠️ 换卡时**不清** loaded —— 用户来回切不应该反复打接口。
   ⚠️ 写操作（保存 / 恢复默认）之后要清掉那张卡的标记，下次显示才重新拉。
   ============================================================================ */
var PERSONA_LOADED = {};
function personaLoadCard(name, force) {
  if (!force && PERSONA_LOADED[name]) { return Promise.resolve(); }
  var load = PERSONA_CARD_LOADERS[name];
  if (!load) { return Promise.resolve(); }
  PERSONA_LOADED[name] = true;
  return Promise.resolve(load()).catch(function (e) {
    PERSONA_LOADED[name] = false;          /* 失败了下次还能重试 */
    /* A23：读不到不能只 console.error —— 把原因写进这张卡自己的 meta（右上角有「重新载入」），
       否则用户看到的是空白编辑器 + 永远「—」，以为页面坏了。 */
    var meta = $(PERSONA_CARD_META[name] || '');
    failInline(meta, '读取失败：' + personaErrMsg(e) + '（点右上角重新载入）');
    console.error('人设卡 ' + name + ' 加载失败：', e);
  });
}
/* 写操作之后清掉那张卡的标记（下次显示重新拉最新值）。 */
function personaInvalidateCard(name) { PERSONA_LOADED[name] = false; }
function loadPersona(force) {


  personaLoadCard(personaCurrentCard(), force);
  /* 🔴 2026-10-06（用户：提示词旁边直接调「用哪家跑」）：检索规划 / 群成员动态两卡内嵌
     辅助任务选择器（唯一入口；autosave 即时保存）。S.ai 未加载时先拉一遍。 */
  (function () {
    var go = function () {
      try {
        renderAux('#auxRowsPlan', ['plan'], { autosave: true });
        renderAux('#auxRowsDigest', ['digest'], { autosave: true });
        renderAux('#auxRowsToolPlan', ['toolplan'], { autosave: true });
        renderAux('#auxRowsMemory', ['memory'], { autosave: true });
        renderAux('#auxRowsSummary', ['summary'], { autosave: true });
        renderSearchSettings();
      } catch (e) { console.error('人设页辅助选择器渲染失败：', e); }
    };
    if (S.ai && S.ai.aux) { go(); return; }
    loadModels().then(go).catch(function (e) {
      console.error('模型列表加载失败（辅助选择器保持空）：', e);
      var host = $('#auxRowsMemory');
      if (host) { patchHtml(host, '<div class="empty">辅助模型列表读不到：' + esc((e && e.message) || '') + '</div>'); }
    });
  })();
  loadTailReminder();            // 末尾【行为提醒】（人设页第四张卡，一起加载）
  /* 2026-10-31（task-19）：工具目录不再是独立框/独立请求 —— 工具说明已并入 #toolPlanText 提示词；
     运行时 tools schema 仍由 R2 自动挂载。/api/tool_desc 保留后端兼容，但本页不再加载。 */
  /* 🔴 A02：这里**删掉**了原来那句无条件的 get('/api/persona') 回填。
     它和 personaLoadCard('who') 是同一个请求，而且**不看 dirty**：
     用户在「它是谁」里改了还没保存 -> 切到别的卡 -> 切走 tab -> 再切回来，
     这一句会把刚写的正文静默覆盖成后端旧版（用户以为白打了）。
     ⭐ 现在「谁负责加载这张卡」只有 personaLoadCard() 一个出口（切卡/切 tab 都按需拉当前那张）。 */
  return Promise.resolve();
}
/* ===========================================================================
   保存类动作的统一写法（2026-12-06 · audit-interactions §3.1「disabled 后无恢复路径」）
   ---------------------------------------------------------------------------
   🔴 旧写法（每张卡各写一遍，共 8 个 saveX + 2 个 syncX）：
        btn.disabled = true;
        send(...).then(成功).catch(只 toast).then(function () { btn.disabled = false; });
      三个问题：
        ① 按钮只变灰、文案不变 —— 用户不知道是在等，还是已经坏了；
        ② 恢复动作挂在链尾 .then 上，链上一旦抛错就**永久置灰**、只能刷新页面
           （audit P0-1「测试连接」就是这么坏的，这里是同款模式风险）；
        ③ 失败文案直接拼 e.message —— FastAPI 的 422 会把一串 JSON 甩给用户看。
   ⭐ 现在统一走 personaWrite()：
        · busy(btn,'保存中…') 一次给齐「转圈 + 换文案 + 禁用」，返回 done()（可重复调用）；
        · 成功：就地更新 meta + afterWrite(msg)（afterWrite 内部就发 toast(msg,'ok')，同时刷新当前数据源）；
        · 失败：toast('保存失败：' + 人话原因, 'bad')（bad 档不自动消失，必须手动关）；
        · done() 装在 then 的**双回调**上 —— 成功 / 失败 / 抛错都恢复按钮。
   ⚠️ 请求路径、请求体、afterWrite 的语义一个都没动（只换「怎么反馈」这一层）。
   =========================================================================== */
/* 把 api() 抛出来的错误翻成一句人话。
   api() 在 detail 是对象/数组时会先 JSON.stringify 再塞进 message（FastAPI 422 就是这样），
   直接显示是 {"detail":[{"loc":…}]} —— 用户看不懂，等于没提示。 */
function personaErrMsg(e) {
  var raw = String((e && e.message) || e || '').trim();
  if (!raw) { return '未知错误'; }
  if (raw.charAt(0) === '{' || raw.charAt(0) === '[') {
    try {
      var pick = function (x) {
        if (x == null) { return ''; }
        if (typeof x === 'string') { return x; }
        if (Array.isArray(x)) { return x.map(pick).filter(Boolean).join('；'); }
        if (typeof x === 'object') { return pick(x.msg || x.message || x.detail || x.error); }
        return String(x);
      };
      var msg = pick(JSON.parse(raw));
      if (msg) { return msg; }
    } catch (_e) { /* 不是合法 JSON，按原文显示 */ }
  }
  if (/failed to fetch|networkerror|load failed/i.test(raw)) {
    return '网络不通（后端可能没起来或正在重启）';
  }
  return raw.length > 200 ? (raw.slice(0, 200) + '…') : raw;
}
/* 一次写操作的统一外壳：btn 必须在；在途时再点无效（防重复提交 = 连点只发一次请求）。
   work 返回 Promise，成功/失败都会恢复按钮，所以「成功 toast 出来时按钮已经能再点」。 */
function personaWrite(btn, busyLabel, work, failPrefix) {
  if (!btn || btn.disabled) { return; }
  var done = busy(btn, busyLabel || '保存中…');
  Promise.resolve().then(work).catch(function (e) {
    toast((failPrefix || '保存失败：') + personaErrMsg(e), 'bad');
  }).then(done, done);
}
/* task-138：记忆标准（save_memory 该记什么）—— GET/PUT /api/memory_criteria
   · 出厂文件 + 数据库 + 前端可编辑（和人设同一套思路）
   · 清空后保存 -> 后端回落出厂默认（前端照常显示返回的 text）
   · ⚠️ 后端可能还没上线：404 时**明说"后端还没这个接口"**，别让用户以为页面坏了 */
function loadMemoryCriteria() {
  var box = $('#memCritText');
  if (!box) { return Promise.resolve(); }
  return get('/api/memory_criteria').then(function (d) {
    box.value = d.text || '';
    $('#memCritMeta').textContent = (d.length || 0) + ' 字符';
  }).catch(function (e) {
    var msg = String((e && e.message) || e);
    // ⚠️ 后端的 404 在这里会以「Not Found」的形式冒出来（不含数字 404）—— 两种都认，
    //    否则用户看到的是「读取失败：Not Found」，会以为是页面坏了。
    var missing = (msg.indexOf('404') >= 0) || /not found/i.test(msg);
    $('#memCritMeta').textContent = missing
      ? '后端还没上线这个接口（等它更新后刷新即可）' : ('读取失败：' + msg);
  });
}
function saveMemoryCriteria(forceEmpty) {
  var box = $('#memCritText');
  var btn = $('#memCritSave');
  if (!box) { return; }
  personaWrite(btn, '保存中…', async function () {
    if (forceEmpty) { box.value = ''; }             // 「恢复出厂默认」= 清空后保存
    var r = await send('PUT', '/api/memory_criteria', { text: box.value });
    if (r && typeof r.text === 'string') { box.value = r.text; }   // 后端回落时把出厂文本显示回来
    var meta = $('#memCritMeta');
    if (meta) { meta.textContent = ((r && r.length) || box.value.length) + ' 字符'; }
    personaInvalidateCard('crit');
    afterWrite(forceEmpty ? '记忆标准已恢复出厂默认' : '记忆标准已保存（下次回复即生效）');
  });
}
/* 2026-10-04：检索规划提示词（kb_plan）—— 照记忆标准同一套（GET/PUT /api/kbplan_sys）。
   差别：出厂默认在**代码里**（kb_plan._SYS），所以 GET 返回**生效中的**全文；
   「恢复默认」= 清空保存 -> 后端回落并把默认全文显示回来。 */
function loadKbplanSys() {
  var box = $('#kbpSysText');
  if (!box) { return Promise.resolve(); }
  return get('/api/kbplan_sys').then(function (d) {
    box.value = d.text || '';
    $('#kbpSysMeta').textContent = (d.length || 0) + ' 字符' + (d.custom ? '（自定义）' : '（代码默认）');
  }).catch(function (e) {
    var msg = String((e && e.message) || e);
    var missing = (msg.indexOf('404') >= 0) || /not found/i.test(msg);
    $('#kbpSysMeta').textContent = missing
      ? '后端还没上线这个接口（等它更新后刷新即可）' : ('读取失败：' + msg);
  });
}
function saveKbplanSys(forceEmpty) {
  var box = $('#kbpSysText');
  var btn = $('#kbpSysSave');
  if (!box) { return; }
  personaWrite(btn, '保存中…', async function () {
    if (forceEmpty) { box.value = ''; }
    var r = await send('PUT', '/api/kbplan_sys', { text: box.value });
    if (r && typeof r.text === 'string') { box.value = r.text; }
    var meta = $('#kbpSysMeta');
    if (meta) { meta.textContent = ((r && r.length) || box.value.length) + ' 字符'
      + (r && r.custom ? '（自定义）' : '（代码默认）'); }
    personaInvalidateCard('kbp');
    afterWrite(forceEmpty ? '检索规划提示词已恢复默认' : '检索规划提示词已保存（下次回复即生效）');
  });
}
/* 2026-10-29：工具规划提示词（方案 A 第 2 次）—— 照检索规划那张卡同一套（GET/PUT /api/tool_plan_sys）。
   同一个 prompt registry：data/tool_plan_sys.txt（自定义）> prompts/defaults/tool_plan_sys.md（出厂基线）；
   清空保存 = 删覆盖回出厂。已接第 2 次（默认 off；wired 按 ai.tool_plan 动态显示）。 */
function loadToolPlan() {
  var box = $('#toolPlanText');
  if (!box) { return Promise.resolve(); }
  return get('/api/tool_plan_sys').then(function (d) {
    box.value = d.text || '';
    $('#toolPlanMeta').textContent = (d.length || 0) + ' 字符'
      + (d.custom ? '（自定义）' : '（出厂默认）')
      + (d.wired === false ? ' · 当前 off（不调用）' : ' · 已接入');
  }).catch(function (e) {
    var msg = String((e && e.message) || e);
    var missing = (msg.indexOf('404') >= 0) || /not found/i.test(msg);
    $('#toolPlanMeta').textContent = missing
      ? '后端还没上线这个接口（等它更新后刷新即可）' : ('读取失败：' + msg);
  });
}
function saveToolPlan(forceEmpty) {
  var box = $('#toolPlanText');
  var btn = $('#toolPlanSave');
  if (!box) { return; }
  personaWrite(btn, '保存中…', async function () {
    if (forceEmpty) { box.value = ''; }             // 「恢复出厂默认」= 清空后保存
    var r = await send('PUT', '/api/tool_plan_sys', { text: box.value });
    if (r && typeof r.text === 'string') { box.value = r.text; }
    /* 🔴 旧代码这里少了一个分号 + 多插了一行 personaInvalidateCard：
       `textContent = (…长度…)` 被自动分号补齐，后面那两段 `+ '（自定义）'…` 成了
       一条**没人要的表达式语句** —— 所以 meta 永远只剩「N 字符」，卡片/测试里要看的
       「（自定义）/（出厂默认）· 已接入」那一半从来没显示出来。现在按原意拼全。 */
    var meta = $('#toolPlanMeta');
    if (meta) { meta.textContent = ((r && r.length) || box.value.length) + ' 字符'
      + (r && r.custom ? '（自定义）' : '（出厂默认）')
      + (r && r.wired === false ? ' · 当前 off（不调用）' : ' · 已接入'); }
    personaInvalidateCard('toolplan');
    afterWrite(forceEmpty ? '工具规划提示词已恢复出厂默认' : '工具规划提示词已保存（下一轮生效）');
  });
}
/* 2026-10-06：群成员动态提示词（member_digest）—— 照记忆标准同一套（GET/PUT /api/digest_prompt）。
   出厂默认在 defaults/digest_prompt.md，改的存 kv；PUT 后端同进程刷运行时覆盖，
   **下一轮定时刷新就按新词跑**（不用重启）；「恢复出厂默认」= 清空保存 -> 后端回落出厂文件。
   保存成功后重新 GET 一次把生效文本回填（恢复出厂时框里要变回出厂全文）。 */
function loadDigestPrompt() {
  var box = $('#digestPromptText');
  if (!box) { return Promise.resolve(); }
  return get('/api/digest_prompt').then(function (d) {
    box.value = d.text || '';
    $('#digestPromptMeta').textContent = (d.length || 0) + ' 字符' + (d.custom ? '（自定义）' : '（出厂默认）');
  }).catch(function (e) {
    var msg = String((e && e.message) || e);
    var missing = (msg.indexOf('404') >= 0) || /not found/i.test(msg);
    $('#digestPromptMeta').textContent = missing
      ? '后端还没上线这个接口（等它更新后刷新即可）' : ('读取失败：' + msg);
  });
}
function saveDigestPrompt(forceEmpty) {
  var box = $('#digestPromptText');
  var btn = $('#digestPromptSave');
  if (!box) { return; }
  personaWrite(btn, '保存中…', async function () {
    if (forceEmpty) { box.value = ''; }             // 「恢复出厂默认」= 清空后保存
    var r = await send('PUT', '/api/digest_prompt', { text: box.value });
    if (r && typeof r.text === 'string') { box.value = r.text; }   // 恢复出厂时把出厂全文显示回来
    var meta = $('#digestPromptMeta');
    if (meta) { meta.textContent = ((r && r.length) || box.value.length) + ' 字符'
      + (r && r.custom ? '（自定义）' : '（出厂默认）'); }
    personaInvalidateCard('digestp');
    afterWrite(forceEmpty ? '群成员动态提示词已恢复出厂默认' : '群成员动态提示词已保存（下一轮自动刷新生效）');
  });
}
/* 2026-10-30（方案 A · 09 §11）：后台「摘要压缩」卡 —— 水位 / 当前摘要 / 最近一次压缩事件。
   数据只读：GET /api/summary（每群当前摘要）、/api/summary_window（水位）；
   最近一次压缩事件由 49-summary.js 的 loadSummaryEvent() 渲染（读 prompt_log 的 kind=summary）。
   ⚠️ 这里不复制存储：提示词仍走 /api/summary_sys；摘要卡内直接编辑，不再弹 #sumSysModal。 */
function loadSummaryBgPrompt() {
  var box = $('#sumBgPromptText');
  if (!box) { return Promise.resolve(); }
  return get('/api/summary_sys').then(function (d) {
    box.value = d.text || '';
    summaryBgPromptMeta(d);
    return d;
  }).catch(function (e) { toast('读总结提示词失败：' + e.message, 'bad'); });
}
function summaryBgPromptMeta(d) {
  d = d || {};
  var meta = $('#sumBgPromptMeta');
  if (meta) {
    meta.textContent = '当前：' + (d.source === 'file' ? '自定义' : '代码默认')
      + ' · ' + fmt(d.length || 0) + ' 字';
  }
}
function saveSummaryBgPrompt(reset) {
  var box = $('#sumBgPromptText');
  var btn = $('#sumBgPromptSave');
  if (!box || !btn) { return; }
  /* 🔴 2026-12-05（阶段 1.13）：全前端最后一处原生 confirm() 换成 confirmDialog ——
     原生弹窗样式不搭、会阻塞主线程、读屏也不友好（项目里其它 20+ 处早就换完了）。
     ⚠️ 这里是**唯一**一处原生弹窗：换掉之后全站 0 个，`tests_*` 里的「0 处原生弹窗」断言才成立。 */
  var go = function () {
    personaWrite(btn, '保存中…', async function () {
      if (reset) { box.value = ''; }
      var r = await send('PUT', '/api/summary_sys', { text: box.value });
      if (r && typeof r.text === 'string') { box.value = r.text; }
      summaryBgPromptMeta(r);
      afterWrite(reset ? '总结提示词已恢复代码默认（下次压缩生效）'
                       : ('总结提示词已保存（' + fmt((r && r.length) || box.value.length) + ' 字，下次压缩生效）'));
    });
  };
  if (!reset) { go(); return; }
  /* 两个回调都给：取消是正常路径（什么都不做），弹窗自身出错也要让用户看见，
     不能留一条「没有 catch 的 then」。 */
  Promise.resolve(confirmDialog({
    title: '清空并恢复代码默认总结提示词？',
    body: '当前自定义内容会被清空，保存后回落到代码默认。<br>下次压缩就会按默认词跑。',
    okText: '恢复默认', danger: true
  })).then(function (yes) { if (yes) { go(); } }, function (e) {
    toast('恢复默认没执行：' + personaErrMsg(e), 'bad');
  });
}
/* 2026-12-02（用户：卡片既显示条数也显示轮数）：
   history 里一问一答各占 1 条 -> 1 轮 = 2 条，所以轮数恒为条数的一半。 */
function sumWinRounds(trig, keep) {
  var t = Number(trig) || 0, k = Number(keep) || 0;
  var txt = '＝ 满 ' + Math.round(t / 2) + ' 轮压缩、留 ' + Math.round(k / 2)
    + ' 轮（1 轮 = 问 + 答 = 2 条）';
  /* 两处水位输入（上下文页 / 人设页后台卡）同源，一起更新 */
  ['#sumBgWinRound', '#sumWinRound'].forEach(function (sel) {
    var el = $(sel);
    if (el) { el.textContent = txt; }
  });
}
function loadSummaryCard() {
  var host = $('#sumBgList');
  if (!host) { return Promise.resolve(); }
  loadSummaryBgPrompt();
  return get('/api/summary').then(function (d) {
    var items = (d && d.items) || [];
    if (typeof SUM !== 'undefined') { SUM.items = items; }
    var has = items.filter(function (x) {
      return x.has_summary !== false && String(x.text || '').trim();
    }).length;
    var meta = $('#sumBgMeta');
    if (meta) { meta.textContent = items.length
      ? (items.length + ' 个群 · ' + has + ' 个有摘要')
      : '还没有摘要（对话攒够长才会生成）'; }
    patchHtml(host, (items.length
      ? items.map(function (it) {
          try { return summaryCard(it); } catch (e) { return ''; }
        }).join('')
      : '<div class="empty">还没有摘要（对话攒够长才会生成）</div>'))


;
    return get('/api/summary_window').then(function (w) {
      var t = $('#sumBgTrig'), k = $('#sumBgKeep');
      if (t && document.activeElement !== t) { t.value = w.trigger; }
      if (k && document.activeElement !== k) { k.value = w.keep; }
      sumWinRounds(w.trigger, w.keep);
      /* 2026-12-02（用户要求）：群聊背景条数也做成前端可调（后端每轮现读） */
      return get('/api/retrieval_window').then(function (rw) {
        var r = $('#sumBgRecent'), h = $('#sumBgHit');
        if (r && document.activeElement !== r) { r.value = rw.recent_n; }
        if (h && document.activeElement !== h) { h.value = rw.hit_n; }
      }).catch(function (e) {
        /* 2026-12-06：读取失败不再静默 —— 就地写清楚，用户知道"这块没读到"而不是空白。 */
        var h = $('#sumBgRetHint');
        if (h) { h.textContent = '读取失败：' + ((e && e.message) || '后端没响应'); }
      });
    }).catch(function (e) {
      var h = $('#sumBgWinHint');
      if (h) { h.textContent = '读取失败：' + ((e && e.message) || '后端没响应'); }
    });
  }).catch(function (e) {
    var msg = String((e && e.message) || e);
    if (/404|not found/i.test(msg)) {
      patchHtml(host, '<div class="empty">后端还没上线摘要接口（等它更新后刷新即可）</div>');
      return;
    }
    patchHtml(host, '<div class="empty">读取失败：' + esc(msg) + '</div>');
  }).then(function () {
    /* 最近一次压缩 = 独立后台事件（不在 R1~R4 时间线里） */
    if (typeof loadSummaryEvent === 'function') {
      try { return loadSummaryEvent('#sumBgEvent'); } catch (e) { /* 不影响主卡 */ }
    }
    return null;
  });
}


async function syncDigestPrompt() {
  var box = $('#digestPromptText');
  var btn = $('#digestPromptSync');
  if (!box || !btn || btn.disabled) { return; }
  var txt = box.value;
  if (!txt.trim()) { toast('同步的内容不能为空', 'bad'); return; }
  /* 确认框自己也可能抛错：走 try/catch 而不是一条裸 await（不留「没有 catch 的 then」）。 */
  var yes = false;
  try {
    yes = await confirmDialog({
      title: '把当前内容设为新出厂默认？',
      body: '以后点【恢复出厂默认】回到的就是<b>这份</b> —— 不管后面再改多少次、改多坏。<br>'
          + '（出厂文件在 git 里，真要反悔还能版本回退。）',
      okText: '设为新出厂', danger: true
    });
  } catch (e) {
    toast('同步没执行：' + personaErrMsg(e), 'bad');
    return;
  }
  if (!yes) { return; }            // 用户按「取消」/ Esc = 正常路径，什么也不做
  var done = busy(btn, '同步中…');
  try {
    /* ⏱️ 同步到出厂 = 写文件 + 清覆盖，本来就是慢操作；默认 30 秒超时会把以前能成的操作假超时掉。 */
    var r = await send('POST', '/api/digest_prompt/sync', { text: txt }, { timeout: 180000 });
    if (r && typeof r.text === 'string') { box.value = r.text; }
    var meta = $('#digestPromptMeta');
    if (meta) { meta.textContent = ((r && r.length) || box.value.length) + ' 字符（出厂默认）'; }
    afterWrite('已把当前内容设为新出厂基线（以后「恢复出厂默认」回到这份）');
  } catch (e) {
    toast('同步失败：' + personaErrMsg(e), 'bad');
  } finally {
    done();                        // 无论成败都恢复按钮（finally 不会被「成功路径抛错」跳过）
  }
}
/* 【同步到出厂】通用版（2026-10-06 用户设计，全站提示词同款）：
   当前编辑器内容 -> POST endpoint -> 写为新出厂基线 + 清自定义文件（后端做）。
   之后【恢复出厂默认/恢复默认】回到的就是这份 —— 改坏多少次都不怕。 */
async function syncPromptToFactory(endpoint, box, btn, meta, label) {
  if (!box || !btn || btn.disabled) { return; }
  var txt = box.value;
  if (!txt.trim()) { toast('同步的内容不能为空', 'bad'); return; }
  /* 全站 7 颗【同步到出厂】共用这一个 helper（人设/记忆标准/检索规划/工具规划/群成员动态/
     表情标签/总结提示词）—— 改这里就是改全部，收尾统一交给 busy 的 done()。 */
  var yes = false;
  try {
    yes = await confirmDialog({
      title: '把当前内容设为新出厂默认？',
      body: '以后点【恢复出厂默认/恢复默认】回到的就是<b>这份</b> —— 不管后面再改多少次、改多坏。<br>'
          + '（出厂文件在 git 里，真要反悔还能版本回退。）',
      okText: '设为新出厂', danger: true
    });
  } catch (e) {
    toast('同步没执行：' + personaErrMsg(e), 'bad');
    return;
  }
  if (!yes) { return; }
  var done = busy(btn, '同步中…');
  try {
    /* ⏱️ 7 颗【同步到出厂】共用这里：显式放行长超时（默认 30 秒）。 */
    var r = await send('POST', endpoint, { text: txt }, { timeout: 180000 });
    if (r && typeof r.text === 'string') { box.value = r.text; }
    if (meta) { meta.textContent = ((r && r.length) || box.value.length) + ' 字符（出厂默认）'; }
    afterWrite(label + '已设为新出厂基线（以后「恢复出厂默认」回到这份）');
  } catch (e) {
    toast('同步失败：' + personaErrMsg(e), 'bad');
  } finally {
    done();
  }
}
/* 表情标签模板（2026-10-06）：静态文案可编辑，{tags} 占位符由表情库实时词表替换。 */
function loadStickerTags() {
  var box = $('#stickerTagsText');
  if (!box) { return Promise.resolve(); }
  return get('/api/sticker_tags').then(function (d) {
    box.value = d.text || '';
    $('#stickerTagsMeta').textContent = (d.length || 0) + ' 字符' + (d.custom ? '（自定义）' : '（出厂默认）');
  }).catch(function (e) {
    $('#stickerTagsMeta').textContent = '读取失败：' + e.message;
  });
}
function saveStickerTags(forceEmpty) {
  var box = $('#stickerTagsText');
  var btn = $('#stickerTagsSave');
  if (!box) { return; }
  personaWrite(btn, '保存中…', async function () {
    if (forceEmpty) { box.value = ''; }
    var r = await send('PUT', '/api/sticker_tags', { text: box.value });
    if (r && typeof r.text === 'string') { box.value = r.text; }
    var meta = $('#stickerTagsMeta');
    if (meta) { meta.textContent = ((r && r.length) || box.value.length) + ' 字符'
      + (r && r.custom ? '（自定义）' : '（出厂默认）'); }
    personaInvalidateCard('stickert');   // 下次切回这张卡拉服务端最新值（别再显示旧标）
    afterWrite(forceEmpty ? '表情标签模板已恢复出厂默认' : '表情标签模板已保存（下一次请求生效）');
  });
}

function loadTailReminder() {
  var box = $('#tailText');
  if (!box) { return Promise.resolve(); }
  return get('/api/tail_reminder').then(function (d) {
    box.value = d.text || '';
    var src = d.source === 'file' ? '（自定义）' : (d.source === 'config' ? '（来自 config）' : '（代码默认）');
    $('#tailMeta').textContent = (d.length || 0) + ' 字符' + src + (d.on === false ? ' · ⚠ 当前开关是关的（发了也不拼）' : '');
  }).catch(function (e) {
    var msg = String((e && e.message) || e);
    var missing = (msg.indexOf('404') >= 0) || /not found/i.test(msg);
    $('#tailMeta').textContent = missing ? '后端还没上线这个接口（等它更新后刷新即可）' : ('读取失败：' + msg);
  });
}
function saveTailReminder(forceEmpty) {
  var box = $('#tailText');
  var btn = $('#tailSave');
  if (!box) { return; }
  personaWrite(btn, '保存中…', async function () {
    if (forceEmpty) { box.value = ''; }
    var r = await send('PUT', '/api/tail_reminder', { text: box.value });
    if (r && typeof r.text === 'string') { box.value = r.text; }
    var meta = $('#tailMeta');
    if (meta) { meta.textContent = ((r && r.length) || box.value.length) + ' 字符'
      + (r && r.custom ? '（自定义）' : '（代码默认）'); }
    personaInvalidateCard('tail');      // 服务端 meta 还带「开关是关的」提醒，下次切回重新拉才准
    afterWrite(forceEmpty ? '【行为提醒】已恢复默认' : '【行为提醒】已保存（下次回复即生效）');
  });
}
function savePersona() {
  var btn = $('#personaSave');
  var box = $('#personaText');
  if (!box) { return; }
  personaWrite(btn, '保存中…', async function () {
    var r = await send('PUT', '/api/persona', { text: box.value });
    var meta = $('#personaMeta');
    if (meta) { meta.textContent = ((r && r.length) || box.value.length) + ' 字符'; }
    afterWrite('人设已保存（立即生效，机器人下一次回复就用新的）');
  });
}
