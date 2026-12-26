/* ==========================================================================
   core/70-events.js —— 全局事件绑定（顶栏/知识库/人设/表情/模型/摘要/塔罗等所有 addEventListener）
   来源：原 admin/web/app.js 第 6727-7211 行（共 485 行），按原文件顺序原样切出。
   ⚠️ 唯一受控适配：initPromptsTab() 调用点移到定义所在文件（modals/10-context.js）末尾 ——
      经典 script 的 function 提升**不跨文件**，不移会 ReferenceError 并静默中断本文件后续绑定。
   加载顺序见 admin/web/index.html；经典 script（非 ES module / 无构建）。
   ⚠️ 文件头这条 'use strict' 是拆分为多文件后补的：原单文件的 directive 只作用于单个 script，
      拆开后每个文件各声明一次，才能保持与原来一致的严格模式（行为不变）。
   ========================================================================== */
'use strict';

/* ------------------------------------------------------------------ 事件绑定 */

/* ==========================================================================
   2026-12-07（技术债 TD「154 处顶层立即执行散在 8 个文件」· 子任务 bind-events）
   本文件原来有 154 处**顶层立即执行语句**（全部是 addEventListener 绑定 + 几个
   `if ($('#x'))` 在线守卫 + 2 个查询结果 var）：谁也没法单独 try/catch，任何一处抛错
   都会静默中断本文件后面的全部绑定 —— 页面表现是「点了没反应」，且没有报错来源。

   ⭐ 现在：本文件 **顶层可执行语句 = 0**，只剩 11 个具名绑定函数 + 2 个原有工具函数；
      由 js/boot.js 按固定次序逐个调用，并各自 try/catch（一个组挂了不影响别的组）。
   ⚠️ 函数**顺序 = 原文件顺序**（11 组按 L13 -> L559 连续切段，没有重排），
      所以 boot.js 里的调用次序必须与本文件里函数的声明次序一致。
   ⚠️ 每组函数体内的代码是**原样搬迁**（同选择器 / 同事件名 / 同语句顺序），
      只多了 2 个空格缩进；原来的中文注释（决策证据）一条没删。
   ⚠️ 本文件**没有** setInterval / 初始 loadXxx；唯一曾是「一次性初始化」的 initPromptsTab()
      早在拆分时就挪到 modals/10-context.js 末尾（见下方 bindStickerModalEvents 组内原 L355-L358 注释）。
   ========================================================================== */

/* ==========================================================================
   bindDashEvents() · 首页　　本组来自原 L13（1 处顶层语句）
   首页「刷新」按钮（force：绕缓存 + 首页数据源一起重拉）。纯绑定。
   ========================================================================== */
function bindDashEvents() {
  $('#dashRefresh').addEventListener('click', function () { refreshAction(this, loadDash(true), '首页已刷新'); });   /* force：绕缓存 + 首页数据源一起重拉 */
}

/* ==========================================================================
   bindKbEvents() · 知识库　　本组来自原 L14-L85（24 处顶层语句）
   知识库：搜索（回车 / search 事件 / 边打边本地筛）、子类卡片三颗按钮、三个筛选（纯本地零请求）、
   「重置筛选」、全选与批量启停删、新建与编辑弹窗、弹窗遮罩点击。
   ⚠️ 本组末尾还有一条 **全局 Esc**（document keydown -> closeTopModal，只关栈顶一层）；
      它与 20-api.js 里 cfModal 的**捕获阶段**监听共存 —— 那边会先跑并 stopPropagation。
   ========================================================================== */
function bindKbEvents() {
  $('#kbSearch').addEventListener('keydown', function (e) {
    if (e.key !== 'Enter') { return; }
    e.preventDefault();     /* 挡掉 type=search 的隐式提交（否则下面那条 search 监听会再来一次） */
    doKbSearch();
  });
  $('#kbSearch').addEventListener('search', doKbSearch);
  // 边打边过滤：**本地**匹配标题/标签/片段，零请求（要全文检索就按回车走后端）
  $('#kbSearch').addEventListener('input', function () {
    S.kbQuick = $('#kbSearch').value.trim();
    if (S.kbAll) { applyKbFilter(); }
  });
  $('#kbBack').addEventListener('click', kbBackClick);   // A2：按钮 = 还原滚动位置 + 消费历史条目
  /* B：子类卡片那三颗按钮（本地切换，零请求 —— 和筛选同一条路）。 */
  $('#kbGroupAll').addEventListener('click', kbGroupFlat);
  $('#kbGroupCardsBtn').addEventListener('click', kbGroupBack);
  $('#kbGroupFlatBtn').addEventListener('click', kbGroupFlat);

  $('#kbSource').addEventListener('change', applyKbFilter);
  $('#kbEnabled').addEventListener('change', applyKbFilter);
  $('#kbSort').addEventListener('change', applyKbFilter);

  // 根因不是没绑定也不是逻辑坏，而是「生效了但看不出来」（筛选本来就是空的 / 列表行数没变）。
  // 顺带回答用户的疑问：「重置」= 把筛选清空回到全量；「刷新」= 保持筛选重拉数据。
  $('#kbFilterReset').addEventListener('click', function () {
    $('#kbSource').value = ''; $('#kbEnabled').value = ''; $('#kbSort').value = '';
    S.kbTag = '';                      // 「大块」也是一种筛选，重置时一起清掉
    S.kbQuick = '';
    S.kbQuery = '';
    /* B：子类筛选也是筛选 —— 重置 = 回到这个分类本来的样子（能分组就回卡片页）。 */
    S.kbGroupVal = '';
    S.kbGroupFlat = false;
    $('#kbSearch').value = '';
    var p = loadKbDetail();
    function done() { toast('已重置筛选：本类 ' + ((S.kb || []).length) + ' 条', 'ok'); }
    if (p && p.then) { p.then(done, done); } else { done(); }
  });
  $('#kbSelAll').addEventListener('change', function () {
    var on = $('#kbSelAll').checked;
    // 只作用于**当前筛选出来的**这些行（不是全库）
    $$('#kbRows [data-kbsel]').forEach(function (c) {
      c.checked = on;
      var id = c.getAttribute('data-kbsel');
      if (on) S.kbSel[id] = 1; else delete S.kbSel[id];
    });
    updateKbBulkBar();
  });
  $('#kbBulkNone').addEventListener('click', clearKbSelection);
  $('#kbBulkOn').addEventListener('click', function () { bulkKb('enable'); });
  $('#kbBulkOff').addEventListener('click', function () { bulkKb('disable'); });
  $('#kbBulkDel').addEventListener('click', function () { bulkKb('delete'); });
  $('#kbNew').addEventListener('click', function () { openKbModal(null); });
  $('#memberNew').addEventListener('click', function () {
    openKbModal(null);
    $('#f-category').value = '群成员';
    $('#f-title').focus();
  });
  $('#kbSave').addEventListener('click', saveKb);
  $('#kbDelete').addEventListener('click', deleteKb);
  $('#kbCancel').addEventListener('click', closeKbModal);
  $('#kbCancel2').addEventListener('click', closeKbModal);
  $('#kbModal').addEventListener('click', function (e) { if (e.target === $('#kbModal')) closeKbModal(); });
  document.addEventListener('keydown', function (e) {
    if (e.key === 'Escape') {
      /* 🔴 2026-12-05（阶段 8.6）Esc **只关最上面一层**：
         旧代码在这里把 7 个弹窗**挨个关一遍** —— 嵌套弹窗时按一次 Esc 关掉两层（外层也跟着没了），
         用户想关里面的结果连外面也关了。
         ⭐ 现在走 closeTopModal()（它一直都在、却从未被调用）：只关栈顶那一个，
          外层原样留着、背景滚动锁也不解（栈里还有别人）。
         ⚠️ 确认框（cfModal）有自己的捕获阶段监听（20-api.js），会先跑并 stopPropagation —— 不受影响。 */
      if (typeof closeTopModal === 'function') { closeTopModal(); }
    }
  });
}

/* ==========================================================================
   bindPromptsEvents() · 提示词卡　　本组来自原 L86-L122（18 处顶层语句）
   提示词类卡片：人设正文 / 记忆标准 / 检索规划 / 摘要提示词 / 表情标签模板 的
   「保存」「恢复出厂默认」「同步到出厂」；外加「工具规划 / 记忆收尾」两张新卡。
   ⚠️ 工具规划那几张用 `if ($('#x'))` 在线守卫 —— 卡不在 DOM 里就跳过，别把它当无条件绑定。
   ========================================================================== */
function bindPromptsEvents() {
  $('#personaSave').addEventListener('click', savePersona);
  $('#memCritSave').addEventListener('click', function () { saveMemoryCriteria(false); });
  $('#memCritReset').addEventListener('click', function () { saveMemoryCriteria(true); });
    $('#kbpSysSave').addEventListener('click', function () { saveKbplanSys(false); });
    $('#kbpSysReset').addEventListener('click', function () { saveKbplanSys(true); });
  $('#digestPromptSave').addEventListener('click', function () { saveDigestPrompt(false); });
  $('#digestPromptReset').addEventListener('click', function () { saveDigestPrompt(true); });
  $('#digestPromptSync').addEventListener('click', function () { syncDigestPrompt(); });
  $('#stickerTagsSave').addEventListener('click', function () { saveStickerTags(false); });
  $('#stickerTagsReset').addEventListener('click', function () { saveStickerTags(true); });
  $('#stickerTagsSync').addEventListener('click', function () {
    syncPromptToFactory('/api/sticker_tags/sync', $('#stickerTagsText'), $('#stickerTagsSync'), $('#stickerTagsMeta'), '表情标签模板');
  });
  $('#personaSync').addEventListener('click', function () {
    syncPromptToFactory('/api/persona/sync', $('#personaText'), $('#personaSync'), $('#personaMeta'), '人设正文');
  });
  /* 【同步到出厂】全站铺开（2026-10-06 用户：「他们不应该接一个功能接口吗」—— 统一 helper） */
  $('#memCritSync').addEventListener('click', function () {
    syncPromptToFactory('/api/memory_criteria/sync', $('#memCritText'), $('#memCritSync'), $('#memCritMeta'), '记忆标准');
  });
  $('#kbpSysSync').addEventListener('click', function () {
    syncPromptToFactory('/api/kbplan_sys/sync', $('#kbpSysText'), $('#kbpSysSync'), $('#kbpSysMeta'), '检索规划提示词');
  });
  /* 2026-10-29：三段调用两张新卡（工具规划 / 记忆收尾）——
     同一套提示词契约：保存 / 恢复出厂默认 / 同步到出厂；只存不接线（线上行为不变）。 */
  if ($('#toolPlanSave')) { $('#toolPlanSave').addEventListener('click', function () { saveToolPlan(false); }); }
  if ($('#toolPlanReset')) { $('#toolPlanReset').addEventListener('click', function () { saveToolPlan(true); }); }
  if ($('#toolPlanSync')) {
    $('#toolPlanSync').addEventListener('click', function () {
      syncPromptToFactory('/api/tool_plan_sys/sync', $('#toolPlanText'), $('#toolPlanSync'), $('#toolPlanMeta'), '工具规划提示词');
    });
  }
  if ($('#toolPlanText')) {
    $('#toolPlanText').addEventListener('input', function () {
      $('#toolPlanMeta').textContent = $('#toolPlanText').value.length + ' 字符（未保存）';
    });
  }
}

/* ==========================================================================
   bindSummaryBgEvents() · 后台摘要压缩卡　　本组来自原 L123-L188（12 处顶层语句）
   后台「摘要压缩」卡：提示词保存 / 恢复 / 「未保存」标记 / 跳到上下文页 / 压缩水位保存 /
   群聊背景条数保存 / 群摘要列表委托 / 总结提示词同步；「尾巴提醒」保存与同步；测试查询回车即测。
   ========================================================================== */
function bindSummaryBgEvents() {
  /* 2026-10-30（方案 A · 09 §11）：后台「摘要压缩」卡 —— 编辑提示词 / 去上下文页 / 保存水位 / 编辑某群摘要。
     ⚠️ 删除「记忆收尾提示词」卡后，第 4 次记忆判断只读「记忆标准」（唯一规则源）。 */
  if ($('#sumBgPromptSave')) {
    $('#sumBgPromptSave').addEventListener('click', function () { saveSummaryBgPrompt(false); });
  }
  if ($('#sumBgPromptReset')) {
    $('#sumBgPromptReset').addEventListener('click', function () { saveSummaryBgPrompt(true); });
  }
  if ($('#sumBgPromptText')) {
    $('#sumBgPromptText').addEventListener('input', function () {
      var m = $('#sumBgPromptMeta');
      if (m) { m.textContent = '未保存 · ' + fmt($('#sumBgPromptText').value.length) + ' 字'; }
    });
  }
  if ($('#sumBgGoPage')) {
    $('#sumBgGoPage').addEventListener('click', function () {
      if (typeof switchTab === 'function') { switchTab('prompts'); }
      setTimeout(function () {
        var el = document.getElementById('prSummary');
        if (el && el.scrollIntoView) { el.scrollIntoView({ block: 'start' }); }
      }, 120);
    });
  }
  /* 🔴 审计 A13：这两个保存（压缩水位 / 检索窗口）原来**各有两套实现** ——
     人设页后台卡这份有在途去重 + busy（转圈），上下文页那份是裸调用（连点两次 = 两次 PUT，
     按钮看不出在等）。现在两处都调同一个 saveWindowPair()，行为不可能再漂。 */
  if ($('#sumBgWinSave')) {
    $('#sumBgWinSave').addEventListener('click', function () {
      saveWindowPair('summary', $('#sumBgWinSave'), $('#sumBgWinHint'),
        Number($('#sumBgTrig').value), Number($('#sumBgKeep').value));
    });
  }
  /* 2026-12-02（用户要求）：群聊背景条数可调 —— 机器人每轮现读 kv，改完下一轮生效 */
  if ($('#sumBgRetSave')) {
    $('#sumBgRetSave').addEventListener('click', function () {
      saveWindowPair('retrieval', $('#sumBgRetSave'), $('#sumBgRetHint'),
        Number($('#sumBgRecent').value), Number($('#sumBgHit').value));
    });
  }
  if ($('#sumBgList')) {
    $('#sumBgList').addEventListener('click', function (ev) {
      var b = ev.target && ev.target.closest ? ev.target.closest('[data-sumedit]') : null;
      if (b) { openSummaryEdit(b.getAttribute('data-sumedit')); }
    });
  }
  $('#tailSync').addEventListener('click', function () {
    syncPromptToFactory('/api/tail_reminder/sync', $('#tailText'), $('#tailSync'), $('#tailMeta'), '【行为提醒】');
  });
  /* 2026-12-07（技术债 TD「摘要提示词双编辑器（死弹窗）」）：整块搬回**活的**摘要卡 ——
     人设页 -> 🧾 摘要压缩 -> 总结提示词 那一张。原来「同步到出厂」只挂在 #sumSysModal 上，
     而打开那个弹窗的入口 #sumSysEdit 早在 ab228f8 就被删了 —— 也就是说这个功能**根本点不到**。
     ⚠️ 后端 /api/summary_sys 与 /api/summary_sys/sync 一个字没动；读/写/同步现在只有一个源。 */
  if ($('#sumBgPromptSync')) {
    $('#sumBgPromptSync').addEventListener('click', function () {
      syncPromptToFactory('/api/summary_sys/sync', $('#sumBgPromptText'),
        $('#sumBgPromptSync'), $('#sumBgPromptMeta'), '总结提示词');
    });
  }
  if ($('#tailSave')) { $('#tailSave').addEventListener('click', function () { saveTailReminder(false); }); }
    if ($('#tailReset')) { $('#tailReset').addEventListener('click', function () { saveTailReminder(true); }); }
  /* 🔴 2026-10-06：测试查询内容**回车即测**（用户要的就是「输进去、点一下、看搜到啥」） */
  if ($('#aiSearchQuery')) {
    $('#aiSearchQuery').addEventListener('keydown', function (e) {
      if (e.key === 'Enter') { e.preventDefault(); testAiSearch(); }
    });
  }
}

/* ==========================================================================
   bindPersonaEvents() · 人设页输入框　　本组来自原 L189-L200（4 处顶层语句）
   人设页三个输入框（记忆标准 / 摘要提示词 / 人设正文）的「N 字符（未保存）」标记，
   以及只重载当前一张卡的 personaReload（旧的是 8 张全回填，会冲掉别的卡的未保存改动）。
   ========================================================================== */
function bindPersonaEvents() {
  $('#memCritText').addEventListener('input', function () {
    $('#memCritMeta').textContent = $('#memCritText').value.length + ' 字符（未保存）';   // 屋里的规矩：改了标未保存
  });
  $('#digestPromptText').addEventListener('input', function () {
    $('#digestPromptMeta').textContent = $('#digestPromptText').value.length + ' 字符（未保存）';
  });
  /* 🔴 2026-12-05（阶段 1.3）：改成只重载当前这张卡（旧的是 loadPersona = 8 张全回填，
     会冲掉其它卡的未保存改动）。实现见 21-persona.js::personaReloadCurrentCard。 */
  $('#personaReload').addEventListener('click', personaReloadCurrentCard);
  $('#personaText').addEventListener('input', function () {
    $('#personaMeta').textContent = $('#personaText').value.length + ' 字符（未保存）';
  });
}

/* ==========================================================================
   bindMiscEvents() · 成员/消息/日志/用量区间　　本组来自原 L201-L240（15 处顶层语句）
   成员：刷新、分组下拉；消息：分组 / 条数 / 刷新 / 更多；
   日志：刷新、实时监听开关、自动滚屏、复制、清屏、搜索、级别按钮；用量区间按钮。
   ========================================================================== */
function bindMiscEvents() {
  $('#membersRefresh').addEventListener('click', function () { refreshAction(this, loadMembers(), '成员已刷新'); });
  $('#memberGroup').addEventListener('change', loadMembers);
  $('#f-group').addEventListener('change', updateGroupHint);
  $('#msgGroup').addEventListener('change', function () { loadMessages(false); });
  $('#msgLimit').addEventListener('change', function () { loadMessages(false); });
  $('#msgRefresh').addEventListener('click', function () { refreshAction(this, Promise.all([loadGroups(true), loadMessages(false)]), '消息已刷新'); });
  $('#msgMore').addEventListener('click', function () { loadMessages(true); });
  $('#logRefresh').addEventListener('click', function () { refreshAction(this, loadLogs(), '日志已刷新'); });
  $('#logLive').addEventListener('click', function () {
    S.logLive = !S.logLive;
    syncLogToggles();                    /* 文字/aria/高亮统一由 27-logs.js 同步 */
    if (S.logLive) { loadLogs(); } else if (S.logEs) { S.logEs.close(); S.logEs = null; setLogStatus('已暂停'); }
  });
  $('#logScroll').addEventListener('click', function () {

    S.logFollow = !S.logFollow;
    syncLogToggles();
    if (S.logFollow) { logFollowBottom($('#logTerminalBody')); }
  });
  $('#logCopy').addEventListener('click', copyLogs);
  $('#logExport').addEventListener('click', exportLogs);
  /* 清空是「两次点击」：第一次只把按钮切成「确认清空」态（见 27-logs.js::logClearClick） */
  $('#logClear').addEventListener('click', function () { logClearClick(this); });
  $('#logSearch').addEventListener('input', onLogSearchInput);
  $('#logSearch').addEventListener('keydown', function (ev) {
    if (ev.key === 'Escape') { ev.preventDefault(); clearLogSearch(); }
  });
  $('#logSearchX').addEventListener('click', clearLogSearch);
  $('#logLogger').addEventListener('change', function () { setLogLogger(this.value); });
  $$('#logLevels .range-btn').forEach(function (b) {
    b.addEventListener('click', function () { setLogLevel(b.getAttribute('data-lvl') || ''); });
  });
  $$('#usageRange .range-btn').forEach(function (b) {
    b.addEventListener('click', function () { loadUsage(Number(b.getAttribute('data-days'))); });
  });
}

/* ==========================================================================
   bindStickersEvents() · 表情主区 + 用量明细 + 故障转移 + 收录日志　　本组来自原 L241-L353（24 处顶层语句）
   表情主区：刷新 / 建空库（needs_bootstrap）/ 从共享库导入 / 清空重建 /
   四个本地筛选 / 翻页 / 批量启用停用；
   用量明细：三个筛选 + 状态筛选 / 重置 / 刷新 / 更多；
   故障转移：保存 / 加一行；收录日志：刷新 / 四个筛选 / 重置 / 更多 / 详情弹窗。
   ========================================================================== */
function bindStickersEvents() {
  $('#stRefresh').addEventListener('click', function () { refreshAction(this, loadStickers(true), '表情已刷新'); });
  // 建空库失败时的重试（只在 scope.needs_bootstrap=true 时可见；不再复制共享库）
  $('#stInitScope').addEventListener('click', function () {
    var act = asAction(this, '正在创建…');       /* 转圈 + 换文案 + 一定恢复（审计 A22） */
    if (!act) { return; }
    send('POST', '/api/stickers/bootstrap', {}).then(function (d) {
      ST_CACHE = {};                     // 归属变了 -> 丢掉旧缓存，重新拉
      act.ok('本号空表情库已创建（0 张）');
      return loadStickers(true, true);
    }).catch(act.fail('创建空库失败'));
  });
  // 2026-10-17：显式「从共享库导入」——复制到本号，幂等/合并，不覆盖本号已有条目
  $('#stImportShared').addEventListener('click', function () {
    var btn = this;
    confirmDialog({
      title: '从共享库导入表情',
      body: '会把旧项目共享 stickers/ 里的图片和索引<b>复制</b>到本号专属目录。<br>'
        + '已存在的文件跳过；本号已有的索引条目保留（按 md5 合并）。<br>'
        + '不会修改共享库，也不会删除本号现有表情。',
      okText: '开始导入'
    }).then(function (ok) {
      if (!ok) return;
      var act = asAction(btn, '导入中…');
      if (!act) { return; }
      send('POST', '/api/stickers/import-shared', {}).then(function (d) {
        ST_CACHE = {};                   // 库内容变了 -> 丢掉缓存，强制重拉
        act.ok('已从共享库导入 ' + fmt(d.imported) + ' 个文件（跳过 ' + fmt(d.skipped) + '）');
        return loadStickers(true, true);
      }).catch(act.fail('导入失败'));
    });
  });
  // 2026-10-17：危险操作「清空重建」——二次确认（confirm=RESET）后清空本号库
  $('#stResetLib').addEventListener('click', function () {
    var btn = this;
    confirmDialog({
      title: '清空并重建本号表情库？',
      danger: true,
      body: '会<b>删除本号目录</b>里的图片、索引和选择文件，然后重建为<b>空库</b>（保留目录本身）。<br>'
        + '不可撤销；共享库和旧项目<b>不会被删除</b>。<br><br>'
        + '确认清空请点下面红色的「清空重建」。',
      okText: '清空重建'
    }).then(function (ok) {
      if (!ok) return;
      var act = asAction(btn, '清空中…');
      if (!act) { return; }
      send('POST', '/api/stickers/reset', { confirm: 'RESET' }).then(function (d) {
        ST_CACHE = {};
        act.ok('已清空重建为空库（移除 ' + fmt(d.removed) + ' 项）');
        return loadStickers(true, true);
      }).catch(function (e) {
        toast('清空失败：' + e.message, 'bad');
      }).then(function () { btn.disabled = false; });
    });
  });

  $('#stTag').addEventListener('change', function () { ST.page = 1; applyStickerLocalFilter(); });
  $('#stEnabled').addEventListener('change', function () { ST.page = 1; applyStickerLocalFilter(); });
  $('#stKind').addEventListener('change', function () { ST.page = 1; applyStickerLocalFilter(); });   // task-136①：本地筛
  $('#stSort').addEventListener('change', function () { ST.page = 1; applyStickerLocalFilter(); });
  $('#stMore').addEventListener('click', function () { ST.page += 1; renderStickerGrid(); });
  $('#stEnableAll').addEventListener('click', function () { bulkStickers('enable-all'); });
  $('#stDisableAll').addEventListener('click', function () { bulkStickers('disable-all'); });
  // ⚠️ 四个筛选 + 翻页**全改成本地**（数据已在 UD.all 里；以前每改一个就重发一次）
  ['#udProvider', '#udModel', '#udKind', '#udOk'].forEach(function (sel) {
    $(sel).addEventListener('change', function () { applyUsageFilter(true); });
  });
  $('#udReset').addEventListener('click', function () {
    $('#udProvider').value = ''; $('#udModel').value = ''; $('#udKind').value = '';
    $('#udOk').value = '';
    applyUsageFilter(true);            // 本地筛，立即出结果
    toast('已重置筛选：明细 ' + (UD.total || 0) + ' 条', 'ok');   // task-120：给反馈
  });
  // task-120：用量统计原来**没有刷新按钮**（其它 8 个 tab 都有）。语义与它们一致：保持当前筛选重新拉数据。
  $('#udRefresh').addEventListener('click', function () {
    /* 🔴 审计 A20：原来先弹「正在刷新用量数据…」（还是成功样式），再弹「用量已刷新」——
       同一次操作两条反馈、第一条还误导。现在只保留**结果**那一条（在途期间按钮自己转圈）。 */
    var act = asAction($('#udRefresh'), '刷新中…');
    if (!act) { return; }
    var p = loadUsage(S.usageDays);            // 汇总/趋势
    var q = loadUsageDetail(false, true);      // 明细（force：绕过内存窗口，真的重新请求）
    if (q && q.then) { q.then(function () { act.ok('用量已刷新'); }, act.fail('刷新用量失败')); }
    else { act.end(); }
    return p;
  });
  $('#udMore').addEventListener('click', function () { UD.page += 1; applyUsageFilter(false); });
  $('#foSave').addEventListener('click', saveFailover);
  $('#foAdd').addEventListener('click', function () {
    var d = S.fo || {};
    var provs = (d.providers || []).filter(function (p) { return (p.models || []).length; });
    if (!provs.length) { toast('没有可用的服务商', 'bad'); return; }
    var used = {};
    (d.chain || []).forEach(function (c) { used[c.provider] = 1; });
    var p = provs.filter(function (x) { return !used[x.id]; })[0] || provs[0];
    S.fo.chain.push({ provider: p.id, model: (p.models[0] || {}).id, name: p.name });
    renderFailover();
  });
  $('#klRefresh').addEventListener('click', function () { refreshAction(this, loadKbLog(true), '收录日志已刷新'); });
  ['#klAction', '#klActor', '#klSource', '#klDays'].forEach(function (sel) {
    $(sel).addEventListener('change', function () { loadKbLog(true); });
  });
  $('#klReset').addEventListener('click', function () {
    $('#klAction').value = ''; $('#klActor').value = ''; $('#klSource').value = '';
    $('#klDays').value = '1';
    var p = loadKbLog(true);
    function done() { toast('已重置筛选：最近 1 天 ' + ((KL.items || []).length) + ' 条', 'ok'); }
    if (p && p.then) { p.then(done, done); } else { done(); }   // task-120：给反馈
  });
  $('#klMore').addEventListener('click', function () { KL.page += 1; loadKbLog(false); });
  $('#klModalClose').addEventListener('click', closeKbLogDetail);
  $('#klModalCancel').addEventListener('click', closeKbLogDetail);
  $('#klModal').addEventListener('click', function (e) {
    if (e.target === $('#klModal')) { closeKbLogDetail(); }
  });
}

/* ==========================================================================
   bindStickerModalEvents() · 表情导入与表情弹窗　　本组来自原 L354-L392（14 处顶层语句）
   表情导入入口与拖拽区（dragenter/dragover/dragleave/drop）、全局确认框、
   表情编辑弹窗（保存 / 删除 / 取消 / 关闭 / 点遮罩）。
   ⚠️ 本组开头那条注释（原 L355-L358）是 initPromptsTab() 调用点迁移的决策证据 —— 保留原文。
   ========================================================================== */
function bindStickerModalEvents() {

  /* 🔴 2026-10-19（拆分成多文件后的适配）：这一行原来是 initPromptsTab(); ——
     原单文件靠**函数声明提升**能跨到后面「上下文详情弹窗」段里的定义；拆成经典 script 后
     提升不跨文件（本文件先于 modals/10-context.js 加载）-> 调用已挪到 modals/10-context.js 文件末尾。
     语义不变：仍然只绑一次入口监听，只是绑定时机从本文件挪到「定义所在文件加载完」那一刻。 */
  $('#stImportBtn').addEventListener('click', function () { $('#stFile').click(); });
  $('#stFile').addEventListener('change', function () {
    importStickers($('#stFile').files);
    $('#stFile').value = '';                 // 同一个文件能重复选
  });
  /* 🔴 2026-12-07（用户：「这个拖图片直接导入的地方…挤压下面表情包的位置」）：
     拖拽区从「一条通栏横幅」改成**整页可拖** —— 默认界面零占位，拖着文件进页面才盖
     一层虚线提示层（#stDropOverlay），松手即导入。
     · dragenter/dragleave 用计数器：拖过子元素会连发 dragleave，不复位的话提示层会闪；
     · 只认 Files（拖文字/链接不触发）—— 否则在页面里选一段字拖拽也会弹提示；
     · 提示层 pointer-events:none，出现时仍然可以正常点页面。 */
  var stPage = $('#page-stickers'), stOverlay = $('#stDropOverlay'), stDepth = 0;
  function stHasFiles(e) {
    var t = e && e.dataTransfer && e.dataTransfer.types;
    return !!(t && Array.prototype.indexOf.call(t, 'Files') >= 0);
  }
  function stDragHint(on) { if (stOverlay) { stOverlay.hidden = !on; } }
  if (stPage) {
    stPage.addEventListener('dragenter', function (e) {
      if (!stHasFiles(e)) { return; }
      e.preventDefault(); stDepth += 1; stDragHint(true);
    });
    stPage.addEventListener('dragover', function (e) {
      if (!stHasFiles(e)) { return; }
      e.preventDefault();
      if (e.dataTransfer) { e.dataTransfer.dropEffect = 'copy'; }
      stDragHint(true);
    });
    stPage.addEventListener('dragleave', function (e) {
      if (!stHasFiles(e)) { return; }
      stDepth = Math.max(0, stDepth - 1);
      if (!stDepth) { stDragHint(false); }
    });
    stPage.addEventListener('drop', function (e) {
      if (!stHasFiles(e)) { return; }
      e.preventDefault(); stDepth = 0; stDragHint(false);
      if (e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files.length) {
        importStickers(e.dataTransfer.files);
      }
    });
    /* 拖到窗口外面松手（不会触发 drop）：relatedTarget 为空 = 离开了文档，把提示收掉，
       否则计数器停在 >0，提示层会挂在屏幕上不走。 */
    document.addEventListener('dragleave', function (e) {
      if (e.relatedTarget) { return; }
      stDepth = 0; stDragHint(false);
    });
  }  $('#cfOk').addEventListener('click', function () { closeConfirm(true); });
  $('#cfCancel').addEventListener('click', function () { closeConfirm(false); });
  $('#cfClose').addEventListener('click', function () { closeConfirm(false); });
  $('#cfModal').addEventListener('click', function (e) {
    if (e.target === $('#cfModal')) closeConfirm(false);      // 点遮罩 = 取消
  });
  $('#stModalSave').addEventListener('click', saveSticker);
  $('#stModalDelete').addEventListener('click', function () {
    if (ST.editing) deleteSticker(ST.editing.md5);
  });
  $('#stModalCancel').addEventListener('click', closeStickerModal);
  $('#stModalClose').addEventListener('click', closeStickerModal);
  $('#stModal').addEventListener('click', function (e) {
    if (e.target === $('#stModal')) closeStickerModal();
  });
}

/* ==========================================================================
   bindModelEvents() · 供应商/模型 + 摘要编辑 + 搜索链　　本组来自原 L393-L403 + L428-L502（24 处顶层语句）
   AI 供应商/模型区（取模型、探测能力、加服务商、加自定义）；
   上下文页的两个窗口保存（复用文件末尾的 saveWindowPair）；
   搜索供应商链与三家 Key（改一个字段就即时 PUT，互不覆盖）；
   群聊摘要编辑弹窗、供应商编辑弹窗、AI 选择器搜索框。
   ⚠️ 原 L404-L427 的 `function saveWindowPair` 已**提到文件末尾**（函数声明，不是可执行语句）。
   ⚠️ 顺序敏感：本组绑定期会**求值全局 SEA_KEY_META**（`Object.keys(SEA_KEY_META)`），
      所以它必须在定义 SEA_KEY_META 的那个文件之后被调用。
   ========================================================================== */
function bindModelEvents() {
  $('#aiFetch').addEventListener('click', function () { fetchAiModels(false); });
  var _pcBtn = $('#aiProbeCaps');
  if (_pcBtn) _pcBtn.addEventListener('click', probeAiCaps);
  $('#aiAddProvider').addEventListener('click', function () { openProviderModal('add'); });
  $('#aiAddCustom').addEventListener('click', function () { openProviderModal('custom'); });
  /* task-152②：编辑群聊摘要 —— 列表是重渲染的，所以用**事件委托**绑在容器上 */
    /* 🔴 审计 A13：**唯一实现** —— 人设页后台卡与上下文页的两个保存都走这里。
       · 在途去重 + busy（转圈 / 换文案 / 无论如何都恢复）
       · 失败写回该面板自己的 hint 行 + toast（不只 toast，也不只 hint）
       · 成功后把**另一份界面**的输入框一起同步（不在编辑中才写），两处数字永远一致
       参数：kind='summary'|'retrieval'；btn/hint 是发起那一侧的按钮与提示行；v1/v2 是它的两个输入值。 */
  /* ⬆ 上面这段（原 L399-L403）是 saveWindowPair 的说明书；它的**函数体**（原 L404-L427）已整块移到本文件末尾。 */
    /* 2026-12-06 v3（用户：「把这个单独可编辑的卡片去掉」）：上下文页的「群聊摘要」卡整块删了 ——
       压缩水位 / 群聊背景 的输入框和人设页那张卡重复，现在只留在人设 → 摘要压缩；
       这里不再绑 #sumWinSave / #sumRetSave（元素已经不存在，绑了会 null 报错）。 */
    /* 2026-10-18（搜索供应商链）：链 + 三家 Key（人设页 · 联网工具说明卡）
       · 链改动 = 立即 PUT search_chain（saveSeaChain，只发链，不覆盖模型链）；
       · Key 改动 = 立即 PUT <provider>_api_key（同样只发这一个字段）。 */
    var _seaAdd = $('#seaChainAdd');
    if (_seaAdd) { _seaAdd.addEventListener('click', addSeaChainRow); }
    Object.keys(SEA_KEY_META).forEach(function (kind) {
      var m = SEA_KEY_META[kind];
      var sb = $(m.save);
      if (sb) { sb.addEventListener('click', function () { saveSeaKey(kind); }); }
      var cb = $(m.clear);
      if (cb) { cb.addEventListener('click', function () { clearSeaKey(kind); }); }
      var inp = $(m.input);
      if (inp) {
        inp.addEventListener('keydown', function (e) {
          if (e.key === 'Enter') { e.preventDefault(); saveSeaKey(kind); }
        });
      }
    });
    $('#seaSave').addEventListener('click', function () {
      /* 这个按钮只管「启用开关 + 模型链」；搜索链有自己的即时保存，互不覆盖。 */
      var payload = {
        enabled: $('#seaEn').checked,
        provider: $('#seaProv').value,
        model: $('#seaModel').value,
        chain: [{ provider: $('#seaProv').value, model: $('#seaModel').value }]
          .concat(SEA_ALTS || [])
      };
      send('PUT', '/api/search/settings', payload).then(function (r) {
        toast('联网搜索配置已保存：' + (r.provider ? ('指定 ' + r.provider + ' / ' + (r.model || '第一个模型')) : '跟 config.yaml') + '（下一轮搜索生效）', 'ok');
      }).catch(function (e) { toast('保存失败：' + e.message, 'bad'); });
    });
  /* 2026-12-06 v3：上下文页摘要区只剩「最近一次压缩」一块，折叠按钮与摘要列表都没了；
     编辑按钮的点击由 49-summary.js::bindSummaryClicks 统一委托在 #prSummary 上。 */
  $('#sumText').addEventListener('input', function () {
    $('#sumCount').textContent = $('#sumText').value.length + ' 字';
  });
  $('#sumSave').addEventListener('click', saveSummaryEdit);
  $('#sumModalCancel').addEventListener('click', function () { closeModal('sumModal'); });
  $('#sumModalClose').addEventListener('click', function () { closeModal('sumModal'); });
  $('#sumModal').addEventListener('click', function (e) {
    if (e.target === $('#sumModal')) { closeModal('sumModal'); }
  });
  $('#aiProvModalSave').addEventListener('click', submitProviderModal);
  $('#aiProvModalCancel').addEventListener('click', closeProviderModal);
  $('#aiProvModalClose').addEventListener('click', closeProviderModal);
  $('#aiProvModal').addEventListener('click', function (e) {
    if (e.target === $('#aiProvModal')) closeProviderModal();
  });
  ['#pm-name', '#pm-base'].forEach(function (sel) {
    $(sel).addEventListener('input', function () { clearProviderErrors(); });
  });
  $('#aiPickSearch').addEventListener('input', function () {
    S.aiPickQuery = $('#aiPickSearch').value.trim();
    renderAiPicker();
  });
}

/* ==========================================================================
   bindAiPickerEvents() · AI 选择器 + AI 设置卡　　本组来自原 L503-L507 + L511-L547（13 处顶层语句）
   AI 选择器：全选/全不选（双向面板语义）、加入、刷新、取消/关闭/点遮罩；
   AI 设置卡：两个「测试」按钮、保存、搜索模型选择、aiSearch* 与温度/图片上限等「改了就标脏」的监听。
   ⚠️ 原 L508-L510 的 `function applyPickAll` 已**提到文件末尾**（函数声明，不是可执行语句）。
   ========================================================================== */
function bindAiPickerEvents() {

  /* ⬆ 上面这段（原 L503-L507）是 #aiPickAll 的语义说明；applyPickAll 的**函数体**（原 L508-L510）已整块移到本文件末尾。 */
  $('#aiPickAll').addEventListener('change', function () {
    applyPickAll($('#aiPickAll').checked);
    renderAiPicker();          // 先改数据再重绘（顺序不能反）
  });
  $('#aiPickAdd').addEventListener('click', applyPickerSelection);
  $('#aiPickRefresh').addEventListener('click', function () { fetchAiModels(true); });
  $('#aiPickCancel').addEventListener('click', closeAiPicker);
  $('#aiPickClose').addEventListener('click', closeAiPicker);
  $('#aiPickModal').addEventListener('click', function (e) {
    if (e.target === $('#aiPickModal')) closeAiPicker();
  });
  document.querySelectorAll('.ai-test-btn').forEach(function (b) { b.addEventListener('click', testAi); });   /* 两个按钮都要绑 */
  $('#aiSave').addEventListener('click', saveAi);
  $('#aiSearchTest').addEventListener('click', testAiSearch);
  $('#aiSearchSave').addEventListener('click', saveAi);   // task-144：和顶部那个是同一个动作
  $('#aiSearchModelSel').addEventListener('change', function () {
    var sel = $('#aiSearchModelSel'), box = $('#aiSearchModel');
    var custom = (sel.value === '__custom__');
    box.style.display = custom ? '' : 'none';
    box.value = custom ? '' : sel.value;
    box._cur = box.value;
    if (custom) { box.focus(); }
    markAiDirty(true);
  });
  ['aiSearchEnabled', 'aiSearchProvider', 'aiSearchModel', 'aiSearchModelSel'].forEach(function (id) {
    var el = document.getElementById(id);
    if (el) {
      el.addEventListener('change', function () {
        markAiDirty(true); updateSearchWarn();
        if (id === 'aiSearchProvider') { renderSearchModels(); }   // task-145③：换家 -> 模型列跟着换
      });
      el.addEventListener('input', function () { markAiDirty(true); });
    }
  });
  ['#aiTemp', '#aiMaxTokens', '#aiImgTemp', '#aiImgMax'].forEach(function (sel) {
    $(sel).addEventListener('input', function () { markAiDirty(true); });
  });
}

/* ==========================================================================
   bindSettingsEvents() · 设置页 + resize　　本组来自原 L548-L559（5 处顶层语句）
   设置页：自动停止开关、停止机器人、设置刷新（状态 + 工具注册表）、工具注册表刷新；
   窗口 resize 时重绘用量图（只在用量页且数据可用时）。
   ========================================================================== */
function bindSettingsEvents() {
  $('#stopBtn').addEventListener('click', stopBot);
  $('#setRefresh').addEventListener('click', function () {
    /* E-05：这条以前完全静默（两个请求都发，界面毫无反应）。 */
    refreshAction(this, Promise.all([refreshStatus(), loadToolRegistry(true)]).then(function () { renderSettings(); }), '设置已刷新');
  });
  if ($('#toolRegRefresh')) {
    $('#toolRegRefresh').addEventListener('click', function () { loadToolRegistry(true); });
  }
  /* 2026-12-06：图片跟随窗口（用户要求前端可调，跟压缩水位同一套：kv 存 / 每轮现读） */
  if ($('#imgWinSave')) {
    $('#imgWinSave').addEventListener('click', function () { saveImgWindow(this); });
  }
  if ($('#imgMaxSave')) {
    $('#imgMaxSave').addEventListener('click', function () { saveImgMax(this); });
  }
  window.addEventListener('resize', function () {
    if (S.tab === 'usage' && S.usage && S.usage.available) renderUsageChart(S.usage.daily);
  });
}

/* ==========================================================================
   本文件原有的两个工具函数 —— **函数声明，不是可执行语句**（零顶层副作用）。
   它们原来夹在绑定区中间（saveWindowPair 在 L404-L427、applyPickAll 在 L508-L510），
   因为「顶层只能剩函数声明与 var」而整块移到这里。
   ⚠️ 只挪了位置，一个字没改；它们只被上面那些绑定函数的**事件回调**在点击时才调用。
   ========================================================================== */

function saveWindowPair(kind, btn, hint, v1, v2) {
  if (!btn || btn.disabled) { return; }              /* 在途去重：连点只发一次 */
  var isSum = (kind === 'summary');
  var done = busy(btn, '保存中…');
  var body = isSum ? { trigger: v1, keep: v2 } : { recent_n: v1, hit_n: v2 };
  var url = isSum ? '/api/summary_window' : '/api/retrieval_window';
  send('PUT', url, body).then(function (r) {
    var a = isSum ? r.trigger : r.recent_n, b = isSum ? r.keep : r.hit_n;
    if (hint) { hint.textContent = (isSum ? ('已保存：' + a + ' / ' + b) : ('已保存：背景 ' + a + ' 条 / 命中 ' + b + ' 条')) + '（下一轮生效）'; }
    var pairs = isSum
      ? [['#sumTrig', a], ['#sumKeep', b], ['#sumBgTrig', a], ['#sumBgKeep', b]]
      : [['#sumRecent', a], ['#sumHit', b], ['#sumBgRecent', a], ['#sumBgHit', b]];
    pairs.forEach(function (pair) {
      var el = $(pair[0]);
      if (el && document.activeElement !== el) { el.value = pair[1]; }
    });
    if (isSum && typeof sumWinRounds === 'function') { sumWinRounds(a, b); }
    afterWrite(isSum ? ('压缩水位已更新：满 ' + a + ' 条压缩、保留 ' + b + ' 条（下一轮生效）')
                     : ('检索窗口已更新：群聊背景 ' + a + ' 条、相关命中 ' + b + ' 条（下一轮生效）'));
  }).catch(function (e) {
    if (hint) { hint.textContent = '保存失败：' + e.message; }
    toast('保存失败：' + e.message, 'bad');
  }).then(done, done);
}

function applyPickAll(on) {
  pickerFiltered().forEach(function (m) { S.aiPicked[m.id] = on; });
}

/* ==========================================================================
   📌 boot.js 接线清单（本文件不含任何自调用；调用点由 boot.js 负责，逐个 try/catch）
   次序必须与上面的声明次序一致（= 原文件顺序 L13 -> L559）：
     bindDashEvents()
     bindKbEvents()
     bindPromptsEvents()
     bindSummaryBgEvents()
     bindPersonaEvents()
     bindMiscEvents()
     bindStickersEvents()
     bindStickerModalEvents()
     bindModelEvents()
     bindAiPickerEvents()
     bindSettingsEvents()
   ⚠️ 依赖：$/$$ 与 DOM 必须已就绪；bindModelEvents 还要等 SEA_KEY_META 已定义。
   ========================================================================== */
