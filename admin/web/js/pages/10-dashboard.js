/* ==========================================================================
   pages/10-dashboard.js —— 状态/首页（仪表盘）+ 启动器遮罩 + 首页数据源与点击 + 顶部提醒条
   来源：原 admin/web/app.js 第 788-1891 行（共 1104 行），按原文件顺序原样切出，逻辑零改动。
   加载顺序见 admin/web/index.html；经典 script（非 ES module / 无构建）。
   ⚠️ 文件头这条 'use strict' 是拆分为多文件后补的：原单文件的 directive 只作用于单个 script，
      拆开后每个文件各声明一次，才能保持与原来一致的严格模式（行为不变）。
   ========================================================================== */
'use strict';

/* ------------------------------------------------------------------ 状态 / 首页（仪表盘）
   首页是**三层**：① 要你管（状态条 + 异常汇总）-> ② 今天 -> ③ 档案。
   🔴 三条硬约束（顾问点名，改之前先读）：
      1. **轮询分层**：status 5 秒（POLL_STATUS_MS）；forge 15 秒（POLL_FORGE_MS，loadForge 内节流）；
         首页其余数据源 60 秒（POLL_HOME_MS）**且只在首页可见时**才刷 —— 不许把请求数 ×6。
      2. **不造第二状态源**：能复用的状态对象一律复用（S.status / S.fo / S.forge / GAME.featGlobal /
         S.groups）；只有首页真要、别处没有的（今日用量、每群最近消息、知识增量、表情张数）
         才放进 DASH，而且**只此一份**：渲染只读它，写操作统一走 afterWrite()。
      3. **绝不重绘 #mainNav**：首页每秒都可能重绘，所有点击都走 #page-dash 上的**一次**事件委托
         （绑在卡片上 = 重绘后新节点没监听 = 点了没反应，本项目踩过）。
   ⚠️ 三态 class：'' 中性 / is-warn 橙 / is-bad 红 / is-muted 灰（"静了"，不是故障）。
      —— 只有**异常**才上色，正常数字一律中性（这是这次改版的核心判断）。 */
var DASH = {
  usage: null,     /* /api/usage?days=1：今日 tokens + 今日成功/失败拆分（首页唯一一份） */
  msgs: {},        /* 每群最近 2 条：{群ID: [{ts,speaker,content}...]} | {error} —— 首页唯一读者 */
  kbAdd: null,
  ov: null,        /* /api/dash/overview：今天到底怎么样（KPI+耗时+花费+活跃，首页唯一一份） */     /* 近 24 小时新增的知识条数（/api/kb/log?days=1&action=add 的 total） */
  stickers: null,  /* {total,enabled} 表情张数：首屏拉一次（张数基本不变，不值得轮询） */
  html: {},        /* 上一版 HTML：一模一样就不碰 DOM（保住焦点、不闪） */
  auxT: 0,         /* 上一轮首页数据源的时刻（POLL_HOME_MS 节流） */
  sel: '',         /* 「群里在说什么」**选中哪个群**（唯一状态源；和「群内玩法」页的 GAME.sel 各存各的） */
  selPinned: false /* 上面那个是**用户自己选的**（含上次刷新前存下的），而不是系统按默认规则挑的 */
};
/* 「群里在说什么」选中的群要能**活过刷新**（用户要求：切一级 tab / 刷新 / 从别页跳回来都保留）。
   ⚠️ 这只是把 DASH.sel 带到下一次加载，**不是第二份状态源**：渲染永远只读 DASH.sel，
      这里只在启动时读回来一次（见 dashSelected）。 */
var DASH_SEL_KEY = 'wxbot.dash.grp';
/* 「静了」的判据：最后一个群 N 小时没动静 -> 灰字提示（**不是故障**，别画成红/橙）。 */
var DASH_SILENT_SEC = 6 * 3600;

function refreshStatus(force) {

  //    「正在加载状态与群列表…」再填回来 —— 5 秒一次的"先消失再出现"就是那个闪。
  //    ⭐ 只有**真的没内容**（首屏）或用户手动刷新时才显示占位文字。
  var meta = $('#meta');
  if (force || !meta.textContent.replace(/\s/g, '')) patchHtml(meta, '正在加载状态与群列表…');
  // force=true -> ?fresh=1 绕过后端 5 秒缓存（用户点刷新、写操作之后必须看到新数字）
  return get('/api/status' + (force ? '?fresh=1' : '')).then(function (s) {
    S.status = s;
    /* 后端恢复：如果之前显示了「后端未运行」遮罩，先收起来（不让它盖住内容） */
    if (LAUNCHER.overlay && !LAUNCHER.starting && !LAUNCHER.stopping) backendDownHide();
    /* 🔴 任务 C：群名/别名版本变了 -> 用 ?fresh=1 重拉群列表（/api/groups 有 10 秒缓存）。
       后端已经把 /api/status 里的 label 实时重算（群改名后状态页/首页立刻是新名），
       这里补的是群下拉 /「群」页表格 / 所有依赖 S.groups 的视图（它们读的是 /api/groups）。
       防重入：loadGroups 会 afterWrite()，别和 5 秒轮询叠成请求风暴。 */
    var _gnv = s.group_names_version;
    if (typeof _gnv !== 'undefined' && _gnv !== null) {
      if (S.gnVer !== null && String(_gnv) !== String(S.gnVer)) {
        S.gnVer = _gnv;
        if (!S.gnBusy) {
          S.gnBusy = true;
          try { loadGroups(true); } catch (e) { console.error('群名变化后重拉群列表失败：', e); }
          setTimeout(function () { S.gnBusy = false; }, 1500);
        }
      } else {
        S.gnVer = _gnv;
      }
    }
    /* 页头账号徽标跟着**现算**的只读态走（只读时不显示"可收发"） */
    renderAcctStatus();
    S.botName = s.bot_name || '机器人';
    /* 触发名（@ 的那个名字）来自 config，不由显示名决定；示例文案用它，避免改名后教错命令 */
    S.triggerName = s.bot_trigger_name || s.bot_name || '机器人';
    // 2026-10-17：表情库块名跟随当前账号（原来是写死的「小助手自设」，换号后看着像别人的库）
    if (typeof ST_BLOCK_LABEL !== 'undefined') { ST_BLOCK_LABEL.whale = (s.bot_name || '本号') + '自设'; }
    S.nameAliases = s.name_aliases || [];
    $('#statusDot').classList.remove('err');
    // ⚠️ **论构只建一次**，之后每次轮询只改文本 —— 整块 innerHTML 重写每次都会重绘，
    //    而且会把服务器那份「已运行 X」盖回去，跟本地每秒走字打架（看起来就是抖一下）。
    if (!$('#metaName')) {
      patchHtml(meta, '<b id="metaName"></b> 运行中 · PID <span id="metaPid"></span>'
        + '<br>已运行 <span id="metaUptime"></span>')
;
    }
    $('#metaName').textContent = s.bot_name || '机器人';
    $('#metaPid').textContent = s.pid;
    $('#hdrSub').textContent = '管理台';
    /* 页面入口可能由启动器反代（8789 -> 8799）：显示**浏览器地址**而不是 bot 内部端口 */
    $('#footUrl').textContent = window.location.origin;
    setUptime(s);                      /* ⏱️ 运行时长：本地每秒走字（见 durClock 那段注释） */
    renderBanner(s.watchdog || {});
    /* 左栏活徽标跟着每一次状态刷新走（**不新开定时器**）：只改单个徽标节点的文字/三态。 */
    renderNavBadges();
    syncHeaderHeight();     /* 顶栏高度可能刚变（见 syncHeaderHeight 的注释）—— 吸顶头靠它对齐 */
    return s;
  }).catch(function (e) {
    $('#statusDot').classList.add('err');
    patchHtml($('#meta'), '<b class="u-bad">连不上后端</b><br>' + esc(e.message)
      + '<br><span class="u-fs-xs">启动器仍在常驻：点屏幕中间的「启动机器人」即可恢复</span>')
;
    backendDownCheck(e);
    throw e;
  });
}

/* ------------------------------------------------------------------ 启动器：后端停止时直接启动/重启
   launcher 常驻页面端口（8789），/api/launcher/* 由它自己处理，其它请求反代到 bot。
   用户关掉/停止了 bot 之后，页面仍然能打开 —— 这里给一个「启动机器人」大按钮，
   **不用关页面、不用重开快捷方式**。

   三条纪律：
     1. 不为它新开 /api/status 轮询：沿用页面现有的 5 秒轮询，失败分支才进这里。
     2. 遮罩不是第二份"后端状态"：只读 /api/launcher/status 的返回值，不缓存结论。
     3. 只有用户点「启动/重启」后才 location.reload()；切号软重启的那几秒只显示
        「正在重启」，恢复了就悄悄收起，不打断当前 tab。 */
var LAUNCHER = {
  overlay: false,     /* 遮罩是否显示 */
  starting: false,    /* 用户点了启动/重启，等端口就绪后 reload */
  stopping: false,    /* 用户点了停止，等 bot 退出（这期间遮罩别收） */
  busy: false,        /* 正在发 POST，防连点 */
  timer: null,
  last: null,
  _reloading: false
};

function launcherStateText(st) {
  return ({ idle: '空闲（等启动命令）', starting: '正在启动', running: '运行中',
            stopping: '正在停止', backoff: '崩溃退避中', gave_up: '已放弃自动重启',
            exiting: '启动器正在退出' })[st] || st || '未知';
}

function launcherSetBusy(busy, label) {
  var start = $('#bdStart'), restart = $('#bdRestart');
  if (start) {
    start.disabled = !!busy;
    start.textContent = busy ? (label || '处理中…') : '▶ 启动机器人';
  }
  if (restart) {
    restart.disabled = !!busy;
    restart.textContent = busy ? '请稍候…' : '⟳ 重启后端';
  }
}

function launcherRender(st) {
  LAUNCHER.last = st || {};
  if (!st || typeof st.running === 'undefined') {
    throw new Error('启动器状态不可读');
  }
  var stt = st.state || 'unknown';
  var running = !!st.running;
  var ready = !!st.bot_port_ready;
  var title = $('#bdTitle'), msg = $('#bdMsg'), line = $('#bdState');

  /* 机器人回来了：用户点过启动/重启 -> reload；软重启（切号）-> 只收遮罩、继续轮询 */
  if (running && ready) {
    if (LAUNCHER.stopping) {
      /* 用户点了停止，但 bot 还没退出（端口还活着）：别把"正在停止"遮罩收掉 */
      if (title) title.textContent = '正在停止机器人…';
      if (msg) msg.textContent = '机器人正在优雅退出，启动器会保持常驻；停好后可以直接点「启动机器人」。';
      if (line) line.textContent = '等待 bot 退出（PID ' + st.pid + '）…';
      launcherSetBusy(LAUNCHER.busy);
      return;
    }
    LAUNCHER.stopping = false;
    if (LAUNCHER.starting) {
      if (line) line.textContent = '机器人已就绪（PID ' + st.pid + '），正在刷新页面…';
      if (!LAUNCHER._reloading) {
        LAUNCHER._reloading = true;
        setTimeout(function () { location.reload(); }, 500);
      }
      return;
    }
    if (LAUNCHER.overlay) {
      backendDownHide();
      refreshStatus(true).catch(function () {});
    }
    return;
  }

  if (running && !ready && (stt === 'running' || stt === 'starting')) {
    if (title) title.textContent = '后端正在启动…';
    if (msg) msg.textContent = '启动器已经拉起机器人，正在等管理端口就绪（首次启动可能要十几秒）。';
  } else if (stt === 'stopping' || LAUNCHER.stopping) {
    if (title) title.textContent = '正在停止机器人…';
    if (msg) msg.textContent = '启动器会停掉机器人但保持常驻，页面不会断开；停好后可以直接点「启动机器人」。';
  } else if (stt === 'starting' || stt === 'backoff') {
    if (title) title.textContent = '后端正在自动重启…';
    if (msg) msg.textContent = '启动器仍在运行，页面不会断开。就绪后会自动恢复。';
  } else if (stt === 'gave_up') {
    if (title) title.textContent = '后端未运行（上次启动失败）';
    if (msg) msg.textContent = '启动器已放弃自动重启（连续失败 ' + (st.crash_count || 0)
      + ' 次）。可以点下面按钮手动重试，或查看 logs/launcher.log / bot.stderr.log。';
  } else {
    LAUNCHER.stopping = false;
    if (title) title.textContent = '后端未运行';
    if (msg) msg.textContent = '机器人进程已停止；启动器仍在运行（页面能打开就说明它在）。'
      + '点下面按钮重新启动，不用关页面、不用重开快捷方式。';
  }

  var bits = ['启动器：' + launcherStateText(stt)];
  if (st.bot_port) bits.push('bot 端口 ' + st.bot_port + (ready ? ' 已就绪' : ' 未就绪'));
  if (st.pid) bits.push('PID ' + st.pid);
  if (st.auto_restart_in_sec != null) bits.push(st.auto_restart_in_sec + ' 秒后自动重试');
  if (st.crash_count) bits.push('连续失败 ' + st.crash_count + '/' + (st.max_restarts || 5));
  if (line) line.textContent = bits.join(' · ');
  launcherSetBusy(LAUNCHER.busy);
}

function backendDownShow(title, msg) {
  var mask = $('#backendDown');
  if (!mask) return;
  if ($('#bdTitle') && title) $('#bdTitle').textContent = title;
  if ($('#bdMsg') && msg) $('#bdMsg').textContent = msg;
  mask.hidden = false;
  LAUNCHER.overlay = true;
  document.body.classList.add('bd-open');
  launcherPollStart();
}

function backendDownHide() {
  var mask = $('#backendDown');
  if (mask) mask.hidden = true;
  LAUNCHER.overlay = false;
  LAUNCHER.stopping = false;
  document.body.classList.remove('bd-open');
  launcherPollStop();
}

function launcherPollStop() {
  if (LAUNCHER.timer) { clearInterval(LAUNCHER.timer); LAUNCHER.timer = null; }
}

function launcherPollOnce() {
  return api('/api/launcher/status').then(function (st) {
    launcherRender(st);
    return st;
  }).catch(function (e) {
    if (LAUNCHER.overlay) {
      if ($('#bdTitle')) $('#bdTitle').textContent = '启动器未响应';
      if ($('#bdMsg')) $('#bdMsg').textContent =
        '页面能打开，但读不到启动器状态；启动器可能正在退出。请双击「启动-v3.bat」重新启动。';
      if ($('#bdState')) $('#bdState').textContent = String((e && e.message) || e);
    }
    launcherSetBusy(false);
    throw e;
  });
}

function launcherPollStart() {
  if (LAUNCHER.timer) return;
  launcherPollOnce().catch(function () {});
  LAUNCHER.timer = setInterval(function () {
    if (!LAUNCHER.overlay) { launcherPollStop(); return; }
    launcherPollOnce().catch(function () {});
  }, 1200);
}

function launcherAction(action) {
  if (LAUNCHER.busy) return;
  var isRestart = action === 'restart';
  LAUNCHER.busy = true;
  LAUNCHER.starting = true;      /* start / restart 都等端口就绪后 reload */
  LAUNCHER.stopping = false;
  backendDownShow(isRestart ? '正在重启后端…' : '正在启动机器人…',
    '已把命令交给启动器，正在等机器人端口就绪（首次启动可能要十几秒）。');
  launcherSetBusy(true, isRestart ? '正在重启…' : '正在启动…');
  api('/api/launcher/' + action, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}'
  }).then(function () {
    LAUNCHER.busy = false;
    launcherSetBusy(false);
    return launcherPollOnce();
  }).catch(function (e) {
    LAUNCHER.busy = false;
    LAUNCHER.starting = false;
    launcherSetBusy(false);
    toast((isRestart ? '重启' : '启动') + '失败：' + e.message, 'bad');
  });
}

function backendDownCheck(err) {
  if (LAUNCHER.starting || LAUNCHER.stopping) {
    backendDownShow();
    return;
  }
  if (!LAUNCHER.overlay) {
    backendDownShow('后端未运行',
      '连不上机器人后端（' + ((err && err.message) || 'Failed to fetch')
      + '）。启动器仍在运行，可以直接启动。');
  }
}

function initLauncher() {
  if ($('#bdStart')) $('#bdStart').addEventListener('click', function () { launcherAction('start'); });
  if ($('#bdRestart')) $('#bdRestart').addEventListener('click', function () { launcherAction('restart'); });
  if ($('#launcherRestartBtn')) $('#launcherRestartBtn').addEventListener('click', function () {
    confirmDialog({
      title: '重启后端机器人？',
      body: '启动器会停掉当前机器人进程再重新拉起（约十几秒），页面全程不会断开。'
        + '<br><br>正在处理的群消息可能中断，确定现在重启吗？',
      okText: '重启后端'
    }).then(function (ok) {
      if (!ok) return;
      launcherAction('restart');
    });
  });
}

/* ---------------- 首页：一律读现有的状态对象（不复制数字） ---------------- */
/* 今日失败（成功/失败拆开的那份）：**没拉到就返回 null** ——
   别把"还不知道"画成"0 次失败"（那就是撒谎）。 */
function dashFailToday() {
  var u = DASH.usage;
  if (!u || !u.today) { return null; }
  return (u.split || {}).fail || null;
}
function dashFailRate(fail) {
  var sp = (DASH.usage || {}).split || {};
  var all = Number((sp.all || {}).requests) || Number(((DASH.usage || {}).today || {}).requests) || 0;
  return all > 0 ? (Number(fail.requests || 0) / all) : 0;
}
/* 今天玩了几次：读**玩法页那份全局兜底**（GAME.featGlobal，唯一状态源），只数 4 个开关 key。 */
function dashGameToday() {
  var t = ((GAME.featGlobal || {}).usage || {}).today || {};
  var keys = ((GAME.featGlobal || {}).switches || []).map(function (s) { return s.key; });
  if (!keys.length) { keys = ['blackjack', 'tarot', 'checkin', 'dice']; }
  var out = { total: 0, byKey: {} };
  keys.forEach(function (k) {
    var n = Number(t[k] || 0);
    out.byKey[k] = n;
    out.total += n;
  });
  return out;
}


function gameFeatPer() {
  return (typeof GAME === 'undefined') ? {} : (GAME.featPer || {});
}
function gameGroupAlerts(groups, per) {
  var out = [];
  per = per || {};
  (groups || []).forEach(function (g) {
    var gid = g && g.group_id;
    var v = (gid && per[gid]) || null;
    /* 这一群还没拉到（或拉失败）-> 跳过：**不知道就不报**（宁可少报，也不许误报 —— 这次就是误报）。 */
    if (!v || !v.switches || !v.usage) { return; }
    var label = v.group_label || ((g && (g.label || g.name)) || gid);
    var today = v.usage.today || {};
    v.switches.forEach(function (sw) {
      var n = Number(today[sw.key] || 0);
      if (!sw.on && !sw.partial && n > 0) {
        /* ① 真矛盾：**这个群**这个功能关着，**这个群**今天却用过 N 次 -> 红。 */
        out.push({ sev: 'bad', key: sw.key,
                   text: '「' + label + '」的「' + (sw.label || sw.key) + '」关着，今天却用过 ' + fmt(n) + ' 次',
                   note: '同一个群的开关和使用次数打架：要么给这个群打开，要么这是误命中'
                         + '　点开「群内玩法」看这个群', jump: 'game' });
      }
    });
    /* ✂️ 2026-12-07：原来这里还会报「这个群有 N 个功能开着、最近 7 天一次没用，要不要关掉」。
       它不是故障、也不是矛盾，是一条常挂着的建议 —— 每天都在就是噪音（用户要求删掉）。
       每个功能今天用了多少次、开关状态，「玩法」块和「群内玩法」页都写着。 */
  });
  return out;
}
/* 上一版 HTML 一致就不碰 DOM：焦点不会被轮询吃掉，也不会 5 秒闪一下。 */
function dashSetHtml(id, html) {
  var el = $('#' + id);
  if (!el) { return null; }
  if (DASH.html[id] === html) { return el; }
  DASH.html[id] = html;
  patchHtml(el, html);
  return el;
}
/* 一格今日数字（整格可点）。state: '' | warn | bad | muted */
function dashTile(k, v, s, jump, ctx, state, title) {
  return '<div class="dh-tile' + (state ? ' is-' + state : '') + '" data-jump="' + esc(jump || '')
    + '"' + (ctx ? (' data-jump-ctx="' + esc(ctx) + '"') : '') + ' role="button" tabindex="0"'
    + ' title="' + esc(title || '') + '"><div class="dh-k">' + esc(k) + '</div>'
    + '<div class="dh-v">' + esc(v) + '</div><div class="dh-s">' + esc(s) + '</div>'
    + '<span class="dh-arrow">›</span></div>';
}

/* ---------------- ② 异常汇总：把各处的异常并成一份 ---------------- */
/* 纯函数：**只读现有状态对象**，不改任何状态 —— 便于回归断言（tests/test_dash_home.py）。
   每条 = {sev:'warn'|'bad', text, note, jump, ctx}；跳转由 dashJump 执行。 */
function dashAnomalies() {
  var s = S.status || {}, out = [];
  var health = s.health || [];
  health.forEach(function (h) {
    if (h.ok === false) {
      out.push({ sev: 'bad', text: '连不上：' + (h.name || '服务'),
                 note: (h.target || '') + (h.ms == null ? '' : (' · ' + h.ms + ' ms'))
                       + '　点开看每个服务', jump: 'health' });
    }
  });
  var tot = Number(s.health_total || 0), ok = Number(s.health_ok || 0);
  if (tot > ok && !health.some(function (h) { return h.ok === false; })) {
    out.push({ sev: 'warn', text: '服务 ' + ok + '/' + tot + ' 可连',
               note: '有服务探测不到（可能是没配，不一定是故障）', jump: 'health' });
  }
  /* ✂️ 2026-12-07（用户：「上面这两条是不是可以删除」）：**今日失败不再进异常条**。
     失败已经占了「今日四格」里的一格（有失败就变红），再在上面重复一条 = 同一件事说两遍；
     而且失败 1 次（0.4%）就横一条橙条，天天都在，久了就没人看了。异常条只留**真故障**。 */

  gameGroupAlerts(s.groups || [], gameFeatPer()).forEach(function (a) { out.push(a); });
  /* 主家不稳（今天自动切换过服务商） */
  var cnt = Number((S.fo || {}).today_count || 0);
  if (cnt > 0) {
    out.push({ sev: 'warn', text: '主家不稳：今天自动切换过 ' + fmt(cnt) + ' 次',
               note: '点开「模型」看主家 / 备用链', jump: 'models' });
  }
  /* 炼库：累计失败 >0，或窗口内 0 触发（重启后还没扫到消息） */
  var hb = (S.forge || {}).heartbeat || {}, st = (S.forge || {}).stat || {};
  if (Number(st.err || 0) > 0) {
    out.push({ sev: 'warn', text: '炼库有 ' + fmt(st.err) + ' 条失败',
               note: '点开「知识库」看炼库心跳'
                     + (Number(st.ok || 0) ? ('（累计炼成 ' + fmt(st.ok) + ' 条）') : ''),
               jump: 'kb' });
  } else if (hb.window_n && hb.enabled !== false && !hb.since) {
    out.push({ sev: 'warn', text: '炼库窗口内 0 触发',
               note: '重启后还没扫到消息（不一定是坏了）　点开「知识库」看心跳', jump: 'kb' });
  }
  return out;
}
/* 🔴 没有异常时**整块不渲染**（hidden + 清空 = 不占位）。
   顾问点名：常显一个空条 = 用户每次都要读一个"今天没事"的块，等于噪音。 */
function renderDashAlerts(items) {
  var box = $('#dashAlerts');
  if (!box) { return; }
  var n = (items || []).length;
  box.hidden = !n;                 /* ← 这一行就是"无异常不渲染"的开关（回归盯着它） */
  if (!n) { patchHtml(box, ''); return; }
  patchHtml(box, (items.map(function (it) {
    return '<div class="dh-alert is-' + esc(it.sev || 'warn') + '" data-jump="' + esc(it.jump || '')
      + '"' + (it.ctx ? (' data-jump-ctx="' + esc(it.ctx) + '"') : '')
      + ' role="button" tabindex="0" title="' + esc((it.note || '') + '　点这条直接跳过去') + '">'
      + '<span class="dh-at">' + esc(it.text) + '</span>'
      + (it.note ? ('<span class="dh-as">' + esc(it.note) + '</span>') : '')
      + '<span class="dh-arrow">›</span></div>';
  }).join('')))


;
}

/* ---------------- 首页各块（一块坏只影响一块） ---------------- */
function renderHomeBar(s) {
  var model = $('#dhModel');
  if (model) { model.textContent = s.model || '—'; }
  var tot = Number(s.health_total || 0), ok = Number(s.health_ok || 0);
  var v = $('#dhHealthV');
  if (v) { v.textContent = tot ? (ok + '/' + tot) : '—'; }
  var bad = (s.health || []).some(function (h) { return h.ok === false; });
  /* 状态条左边那条也吃三态：服务全连得上 = 深海青（它自己的身份色）；
     有服务探测不到 = 橙；连不上 = 红。**异常才上色**，正常时别乱闪。 */
  var bar = $('#dhBar');
  if (bar) { bar.className = 'dh-bar' + (bad ? ' is-bad' : (tot > ok ? ' is-warn' : '')); }
  var item = $('#dhHealth');
  if (item) {
    item.className = 'dh-item dh-tap' + (bad ? ' is-bad' : (tot > ok ? ' is-warn' : ''));
    item.title = (bad ? '有服务连不上' : (tot > ok ? '有服务探测不到' : '全部服务都连得上'))
      + '　点开看延迟（' + ok + '/' + tot + '）';
  }
}
/* ---------------- ③「今天」这一带：数字从**一个**聚合接口来 ----------------
   🔴 2026-12-07（仪表盘重做）：旧版 5 格数字里有 4 格是"量"（token / 回复 / 失败 / 局数 / 知识），
      没有一格是"质"——看不出慢不慢、贵不贵、钱花在哪、今天谁在说话、跟昨天比是涨还是跌。
      现在这一带（以及下面三块）**全部读 /api/dash/overview 这一份**（DASH.ov，60 秒节流，
      和 5 秒状态轮询无关），前端不再各处伸手拼数字。
   ⚠️ 铁律：读不到就是**读不到**（"—" / "读不到"），绝不画成 0 —— 读不到 ≠ 0。
   ⚠️ 三态照旧：只有真异常才上色（失败率 > 10% 红、> 0 橙）；「变慢/变贵」不是故障，不上色。 */
/* 用量 kind 的中文名 —— 与 llm/aux_chain.py::AUX_META 对齐（同一个东西不许有两个名字）。 */
var DASH_KIND_LABEL = { reply: '主回复', toolplan: '工具规划', kbplan: '检索规划',
                        summary: '滚动摘要', digest: '群成员动态', memory: '记忆判断' };
function dashKindLabel(k) { return DASH_KIND_LABEL[k] || k || '—'; }
/* token 的人话：>=1 万给 1 位小数。fmtShort 在 10 万以上只留整数「12 万」——
   而首页要看「每条回复 11.5 万」这种精度（差一万就是一倍的误读）。 */
function dashWan(n) {
  n = Number(n);
  if (n == null || !isFinite(n)) { return '—'; }
  if (n >= 1e8) { return (n / 1e8).toFixed(2) + '亿'; }
  if (n >= 1e4) { return (n / 1e4).toFixed(1) + '万'; }
  return fmt(n);
}
/* 毫秒 -> 「50 秒 / 3 分 15 秒」：复用全局 dur()；0 或读不到一律「—」（别写「0 秒」） */
function dashMs(ms) {
  var n = Number(ms);
  return (!ms || !isFinite(n) || n <= 0) ? '—' : dur(Math.round(n / 1000));
}
/* 和**昨天同一时刻**比（不是和昨天全天比：白天看页面时，昨天全天还没走完）。
   只有两边都有数才给增长率 —— 缺一边就不编。 */
function dashDelta(cur, prev) {
  if (cur == null || prev == null) { return null; }
  var c = Number(cur), p = Number(prev);
  if (!isFinite(c) || !isFinite(p) || p <= 0) { return null; }
  var d = (c - p) / p;
  if (Math.abs(d) < 0.005) { return { txt: '与昨天同期持平', dir: 0 }; }
  return { txt: (d > 0 ? '↑ ' : '↓ ') + Math.abs(Math.round(d * 100)) + '% 比昨天同期',
           dir: d > 0 ? 1 : -1 };
}
/* 迷你趋势条：值全给（缺的当 0，但只在"确实没数"时才会走到这里），最后一根 = 今天（满格不透明）。 */
function dashSpark(vals, title) {
  var arr = (vals || []).map(function (v) { return Number(v) || 0; });
  if (!arr.length) { return ''; }
  var max = 0;
  arr.forEach(function (v) { max = Math.max(max, v); });
  if (!max) { max = 1; }
  return '<span class="dh-spark" title="' + esc(title || '') + '">' + arr.map(function (v, i) {
    return '<i style="height:' + Math.max(6, Math.round(v / max * 100)) + '%"'
      + (i === arr.length - 1 ? ' class="is-now"' : '') + '></i>';
  }).join('') + '</span>';
}
/* 占比横条：parts = [{pct, tone}]，tone 1..5 是固定色阶（同一份数据永远同一个位置上色）。 */
/* parts = [{pct, c}]：c 是类名后缀（c1..c5 顺序色阶 / cat1..cat5 分类色板） */
function dashMeter(parts) {
  var html = (parts || []).filter(function (p) { return p && Number(p.pct) > 0; })
    .map(function (p) {
      return '<i class="dh-' + esc(p.c || 'c1') + '" style="flex:'
        + Math.max(0.5, Math.round(Number(p.pct) * 10) / 10) + '"></i>';
    }).join('');
  return '<span class="dh-meter">' + html + '</span>';
}
/* 近 24 小时柱状：高度按**回复条数**（没有回复的小时留一条 2px 的底，绝不画成"消失"）。 */
function dashBars(rows) {
  var arr = rows || [];
  var max = 0;
  arr.forEach(function (r) { max = Math.max(max, Number(r.replies) || 0); });
  if (!max) { max = 1; }
  return '<div class="dh-bars" role="img" aria-label="近 24 小时每小时回复条数">'
    + arr.map(function (r, i) {
      var v = Number(r.replies) || 0;
      var h = v ? Math.max(8, Math.round(v / max * 100)) : 2;
      return '<i' + (i === arr.length - 1 ? ' class="is-now"' : '')
        + ' style="height:' + h + '%" title="'
        + esc((r.hh || '') + ' · ' + fmt(r.replies || 0) + ' 条回复 · '
              + fmt(r.calls || 0) + ' 次调用 · ' + fmt(r.tokens || 0) + ' tokens')
        + '"></i>';
    }).join('') + '</div>';
}
function renderHomeToday(s) {
  var box = $('#dhToday');
  if (!box) { return; }
  var ov = DASH.ov || {}, t = ov.today || null, p = ov.prev || null, act = ov.activity || null;
  var u = DASH.usage || {}, ut = u.today || {}, L = ov.latency || {};
  var tiles = [];

  /* ① 今日回复：机器人自己在群里发了多少**条**（status.today_replies / activity.own）。
        副行写「背后生成了几次 + 中位耗时」—— 条数和次数不是一回事，含糊写会让人对不上账。 */
  var own = (act && act.own != null) ? Number(act.own)
          : (s.today_replies == null ? null : Number(s.today_replies));
  var rc = (t && t.reply_calls != null) ? Number(t.reply_calls) : null;
  var dReply = dashDelta(rc, p && p.reply_calls);
  var sub1 = [];
  if (rc != null) { sub1.push(fmt(rc) + ' 次生成'); }
  if (L.p50_ms != null) { sub1.push('中位 ' + dashMs(L.p50_ms)); }
  if (!sub1.length) { sub1.push(s.today_replies_note || '机器人自己发的条数'); }
  tiles.push(dashTile('今日回复', own == null ? '—' : fmt(own),
    (dReply ? (dReply.txt + ' · ') : '') + sub1.join(' · '),
    'messages', '', '',
    '今天机器人在群里发了 ' + (own == null ? '?' : fmt(own)) + ' 条；后台生成了 '
      + (rc == null ? '?' : fmt(rc)) + ' 次　点开看最近消息'));

  /* ② 今日花费：token 总量（**失败也计费**，所以不用"成功用量"）+ 每条回复多少 token + 输入占比 */
  var tok = (t && t.total_tokens != null) ? Number(t.total_tokens)
          : (ut.total_tokens != null ? Number(ut.total_tokens) : null);
  var cpr = (t && t.cost_per_reply != null) ? Number(t.cost_per_reply) : null;
  var dTok = dashDelta(tok, p && p.total_tokens);
  var inPct = (t && Number(t.total_tokens))
    ? Math.round(Number(t.prompt_tokens || 0) / Number(t.total_tokens) * 100) : null;
  var sub2 = [];
  if (cpr != null) { sub2.push('每条 ' + dashWan(cpr)); }
  if (inPct != null) { sub2.push('输入占 ' + inPct + '%'); }
  tiles.push(dashTile('今日花费', tok == null ? '—' : fmtShort(tok),
    (dTok ? (dTok.txt + ' · ') : '') + (sub2.join(' · ') || 'tokens · 明细在「用量统计」'),
    'usage', '', '',
    (tok == null ? '还没读到今天的用量' : ('今天用掉 ' + fmt(tok) + ' tokens（失败的调用也计入）'))
      + (cpr == null ? '' : ('　平均每条回复 ' + fmt(cpr) + ' tokens'))
      + (inPct == null ? '' : ('，其中输入占 ' + inPct + '%（上下文越大越贵）'))));


  var msgN = (act && act.messages != null) ? Number(act.messages) : null;
  var otherN = (act && act.other != null) ? Number(act.other) : null;
  var ownN = (act && act.own != null) ? Number(act.own) : null;
  var sub3 = (otherN != null && ownN != null)
    ? ('群友 ' + fmt(otherN) + ' · 机器人 ' + fmt(ownN))
    : (act ? '读不到收发拆分' : '还在读');
  tiles.push(dashTile('今日群消息', msgN == null ? '—' : fmt(msgN), sub3, 'messages', '', '',
    (msgN == null ? '还在读今天的消息数' : ('今天群里一共 ' + fmt(msgN) + ' 条（含机器人自己的）'))));

  /* ④ 今日失败：>0 橙；失败率 > 10% 红。读不到写「?」+「还没读到」，不许和"真 0"长得一样。 */
  var failN = (t && t.fail_requests != null) ? Number(t.fail_requests)
            : (dashFailToday() ? Number((dashFailToday() || {}).requests || 0) : null);
  var reqAll = (t && t.requests != null) ? Number(t.requests) : null;
  var frate = (failN != null && reqAll) ? (failN / reqAll) : null;
  var fTok = (t && t.fail_total_tokens != null) ? Number(t.fail_total_tokens) : null;
  var unk4 = (t && t.unknown_requests != null) ? Number(t.unknown_requests) : null;
  var sub4;
  if (failN == null) { sub4 = '还没读到（不是 0）'; }
  else if (!failN) { sub4 = '今天没有失败的调用'; }
  else {
    var bits4 = [];
    if (frate != null) { bits4.push('失败率 ' + (frate * 100).toFixed(1) + '%'); }
    /* 失败的调用也可能真花了钱：token 读不到时说「N 次花费未知」，
       别写「花掉 0」—— 那是撒谎。 */
    if (unk4) { bits4.push(fmt(unk4) + ' 次花费未知'); }
    else if (fTok) { bits4.push('花掉 ' + fmtShort(fTok)); }
    sub4 = bits4.join(' · ');
  }
  tiles.push(dashTile('今日失败', failN == null ? '?' : fmt(failN), sub4, 'usage', 'fail',
    /* 用户（2026-12-07）：「今日失败换成红色会不会更好」—— 就红。
       失败就是异常（而且失败也计费）；失败率高低写在副行里，不再用颜色分档。 */
    (failN ? 'bad' : ''),
    '今天没拿到回复的调用次数（失败的调用也计费）　点开「用量统计」只看失败'));

  dashSetHtml('dhToday', tiles.join(''));
}


function renderHomeSpeed() {
  var ov = DASH.ov || {}, L = ov.latency || null;
  var head = '<div class="dh-h"><span class="dh-ht">回复耗时</span><span class="dh-hv">'
    + (L && L.n ? ('近 24 小时 · ' + fmt(L.n) + ' 次成功的回复') : '近 24 小时')
    + '</span></div>';
  if (!L || !L.n) {
    dashSetHtml('dhSpeed', head + '<div class="dh-wait">'
      + ((ov && ov.available === false) ? '耗时读不到（后端要重启一次）'
                                        : '最近 24 小时还没有成功的回复')
      + '</div>');
    return;
  }
  var figs = '<div class="dh-figs">'
    + '<div class="dh-fig"><b>' + dashMs(L.p50_ms) + '</b><span>中位 · 一半的回复比这快</span></div>'
    + '<div class="dh-fig"><b>' + dashMs(L.p90_ms) + '</b><span>p90 · 10 次里有 1 次比这慢</span></div>'
    /* 平均 > 中位 = 有「长尾」：几条慢的把平均拉高了，它们就是下面那三条 */
    + '<div class="dh-fig"><b>' + dashMs(L.avg_ms) + '</b><span>平均 · 被几条慢的拉高</span></div>'
    + '</div>';
  var buckets = L.buckets || [];
  var meter = dashMeter(buckets.map(function (b, i) { return { pct: b.pct, c: 'c' + (i + 1) }; }));
  var legend = '<div class="dh-blegend">' + buckets.map(function (b, i) {
    var pct = (b.pct == null) ? '—' : (Number(b.pct).toFixed(0) + '%');
    return '<span class="dh-bk"><i class="dh-c' + (i + 1) + '"></i>'
      + esc(b.label || b.key) + ' <b>' + esc(pct) + '</b></span>';
  }).join('') + '</div>';
  var slowest = L.slowest || [];
  var slowH = slowest.length
    ? ('<div class="dh-sub">最慢的 ' + slowest.length + ' 条（点开去「用量统计」看那次调用）</div>'
       + slowest.map(function (x) {
         return '<div class="dh-row dh-tap2" data-jump="usage" role="button" tabindex="0" title="'
           + esc(fmtTime(x.ts) + ' · ' + (x.model || '—') + ' · ' + dashMs(x.ms)) + '">'
           + '<span class="dh-rt">' + esc(fmtTimeShort(x.ts) + ' · ' + (x.model || '—')) + '</span>'
           + '<span class="dh-rv">' + esc(dashMs(x.ms)) + ' <span class="dh-arrow">›</span></span></div>';
       }).join(''))
    : '';
  dashSetHtml('dhSpeed', head + figs + meter + legend + slowH);
}

/* ---------------- ⑨「用量构成」：按用途 / 按模型 / 每条回复的趋势 ----------------
   ⚠️ 刻意**不做金额**（各家单价不一样，算出来是编）—— 只给 token，用户自己知道单价。 */
function renderHomeCost() {
  var ov = DASH.ov || {}, t = ov.today || null, u = DASH.usage || {};
  var days = ov.days || 7;
  var kindRows = (ov.by_kind && ov.by_kind.length) ? ov.by_kind.slice()
                : (u.by_kind || []).slice();
  var modelRows = ov.by_model || [];
  var daily = ov.daily || [];
  /* by_kind 老接口没有 pct -> 这里按总量自己算（同一个口径，不另造一个数）。 */
  var total = 0;
  kindRows.forEach(function (k) { total += Number(k.total_tokens || 0); });
  kindRows.forEach(function (k) {
    k.pct = (k.pct != null) ? Number(k.pct)
          : (total ? Math.round(Number(k.total_tokens || 0) / total * 1000) / 10 : null);
  });
  var head = '<div class="dh-h"><span class="dh-ht">用量构成</span><span class="dh-hv">'
    + (t && t.total_tokens != null
        ? ('今天 ' + fmtShort(t.total_tokens) + ' tokens · 失败也计入')
        : '今天还没读到用量')
    + '</span></div>';
  if (!kindRows.length) {
    dashSetHtml('dhCost', head + '<div class="dh-wait">用量读不到（后端要重启一次）</div>');
    return;
  }
  var meter = dashMeter(kindRows.slice(0, 5).map(function (k, i) {
    return { pct: k.pct, c: 'cat' + (i + 1) };   /* 用途是类别：五种色相，不是同一色的深浅 */
  }));
  var kRows = kindRows.slice(0, 5).map(function (k, i) {
    return '<div class="dh-row"><span class="dh-rt"><i class="dh-dot dh-cat' + (i + 1) + '"></i>'
      + esc(dashKindLabel(k.kind)) + '</span><span class="dh-rv">'
      + esc(fmtShort(k.total_tokens) + ' · ' + (k.pct == null ? '—' : (k.pct + '%')))
      + '</span></div>';
  }).join('');
  var mRows = modelRows.slice(0, 4).map(function (m) {
    return '<div class="dh-row"><span class="dh-rt">' + esc(m.model || '—') + '</span>'
      + '<span class="dh-rv">' + esc(fmt(m.requests || 0) + ' 次 · ' + fmtShort(m.total_tokens))
      + (Number(m.fail_requests || 0) ? (' · <b>失败 ' + esc(fmt(m.fail_requests)) + '</b>') : '')
      + '</span></div>';
  }).join('');
  /* 每条回复的 token 成本：**一天里所有 token ÷ 当天的回复次数**（含检索/规划/摘要，失败也计入）。
     它在涨 = 上下文在变胖（历史 / 知识 / 摘要越堆越多），是最该被提前看到的那条曲线。 */
  var cpr = daily.map(function (d) { return d.cost_per_reply; });
  var hasCpr = cpr.some(function (v) { return v != null && Number(v) > 0; });
  var trend = '';
  if (hasCpr && daily.length > 1) {
    var first = null, last = null;
    for (var i = 0; i < daily.length; i++) {
      if (daily[i].cost_per_reply != null && Number(daily[i].cost_per_reply) > 0) {
        if (first == null) { first = daily[i]; }
        last = daily[i];
      }
    }
    var dCp = (first && last && first !== last)
      ? dashDelta(last.cost_per_reply, first.cost_per_reply) : null;
    /* 这里只写「近 N 天」：日期是窗口第一天算出来的（不是写死的），但写成
       「2026-12-01 起 7 天」读起来像一个固定日期，用户会以为硬编码了。 */
    trend = '<div class="dh-sub">每条回复要烧多少 token（近 ' + daily.length + ' 天）：<b>'
      + (first ? dashWan(first.cost_per_reply) : '—') + '</b> → <b>'
      + (last ? dashWan(last.cost_per_reply) : '—') + '</b>'
      + (dCp ? ('　' + esc(dCp.txt.replace('比昨天同期', '比第一天'))) : '')
      + dashSpark(cpr, '每天的总 token ÷ 当天回复次数') + '</div>';
  }
  dashSetHtml('dhCost', head + meter + kRows
    + (mRows ? ('<div class="dh-sub">谁在答（今天）</div>' + mRows) : '')
    + trend);
}

/* ---------------- ⑩「活跃分布」：分时 + 每个群 ----------------
   ⚠️ 和「群里最近消息」不重复：这块只给**量**（几条 / 最后动静），那块给**内容**（最近 2 条原文）。 */
function renderHomeActivity() {
  var ov = DASH.ov || {}, act = ov.activity || null, hours = ov.hourly || [];
  var head = '<div class="dh-h"><span class="dh-ht">活跃分布</span><span class="dh-hv">'
    + (act ? ('今天 ' + fmt(act.messages || 0) + ' 条消息 · 机器人 ' + fmt(act.own || 0)
              + ' 条 · 都在下面这些群里') : '还在读')
    + '</span></div>';
  var bars = hours.length
    ? (dashBars(hours) + '<div class="dh-axis"><span>24 小时前</span><span>12 小时前</span>'
       + '<span>现在</span></div>')
    : '<div class="dh-wait">分时读不到（后端要重启一次）</div>';
  var now = Date.now() / 1000;
  var grows = ((act && act.groups) || []).map(function (g) {
    var last = Number(g.last_ts || 0);
    var silent = last > 0 && (now - last > DASH_SILENT_SEC);
    var when = last ? _ago(now - last) : '还没有消息';
    return '<div class="dh-row dh-tap2' + (silent ? ' is-muted' : '')
      + '" data-jump="messages" data-jump-ctx="' + esc(g.group_id || '') + '" role="button" tabindex="0"'
      + ' title="' + esc('点开看「' + (g.label || g.group_id) + '」的最近消息') + '">'
      + '<span class="dh-rt">' + esc(g.label || g.group_id || '—') + '</span>'
      + '<span class="dh-rv">消息 ' + esc(fmt(g.messages || 0)) + ' · 机器人 '
      + esc(fmt(g.own || 0)) + ' · ' + esc(when) + ' <span class="dh-arrow">›</span></span></div>';
  }).join('');
  dashSetHtml('dhActivity', head + bars + (grows ? ('<div class="dh-sub">每个群</div>' + grows) : ''));
}


function dashSelSaved() {
  try { return localStorage.getItem(DASH_SEL_KEY) || ''; } catch (e) { return ''; }
}
function dashSelRemember(gid) {
  try {
    if (gid) { localStorage.setItem(DASH_SEL_KEY, gid); }
    else { localStorage.removeItem(DASH_SEL_KEY); }
  } catch (e) { /* 无痕模式 / 禁用存储：记不住就记不住，页面照常能用 */ }
}
/* 这个群最近一条消息的时间（秒）；没有 / 读不到 = 0。 */
function dashGroupLastTs(gid) {
  var rows = DASH.msgs[gid];
  if (!Array.isArray(rows) || !rows.length) { return 0; }
  return Number(rows[0].ts || 0) || 0;
}
/* 群列表按「最后一条消息的时间」倒序 —— **最近有消息的排最前**（默认规则的兜底就是取第一个）。
   没有消息的（ts=0）保持原顺序（稳定排序：别让它们在 60 秒一轮的刷新里乱跳）。 */
function dashGroupsByFresh(s) {
  return (s.groups || []).map(function (g, i) { return { g: g, i: i, ts: dashGroupLastTs(g.group_id) }; })
    .sort(function (a, b) { return (b.ts - a.ts) || (a.i - b.i); })
    .map(function (x) { return x.g; });
}

function dashGroupsMainFirst(s) {
  var main = null, rest = [];
  (s.groups || []).forEach(function (g) {
    if (g.is_main && !main) { main = g; } else { rest.push(g); }
  });
  return main ? [main].concat(rest) : rest;
}
/* 用户**没自己选过**（也没有上次存下的选择）时，默认打开哪个群：
   ① 有数据的**主群**（is_main）—— 主群是主战场，第一顺位就是它；
   ② 主群不存在 / 主群还没有消息 -> 退回「最近有消息的那个群」（按最后一条消息时间倒序取第一个）；
   ③ 消息都还没到（首屏 /api/messages 没回来，所有 ts=0 也算"主群还没数据"）-> 群列表第一个。
   ⚠️ ③ 只是**还没拿到数据时的落脚点**：dashSelected 每一轮都重算默认，消息一到就归一化到主群。
   ⚠️ 主群"没数据"= 它的最近一条消息读不到（dashGroupLastTs=0）—— 这时才退回最近有消息的群。 */
function dashDefaultGroup(s) {
  var list = (s.groups || []);
  var first = dashGroupsMainFirst(s)[0];
  if (first && first.is_main && dashGroupLastTs(first.group_id) > 0) { return first; }
  return dashGroupsByFresh(s)[0] || list[0] || null;
}
/* 现在选中哪个群（**先把结果写回 DASH.sel 再渲染** —— DOM 不是状态源）：
   ① 用户自己选过的那个（含上次刷新前存下的）只要还在群列表里就留着 —— 切 tab / 刷新 / 跳回来都不丢；
   ② 没选过（或选中的群被从 config.yaml 删了）-> **默认规则见 dashDefaultGroup**：
      主群（is_main）有数据就是它，否则退回「最近有消息的那个群」。
   ⚠️ ② 会随消息一起归一化：/api/messages 还没回来时主群还没数据，先落群列表第一个，
      等消息到了再挪到主群（主群真没消息时才落"最近有消息"的那个）。
      用户一旦点过胶囊（selPinned）就**不再自动挪** —— 别把他在看的群换掉。 */
function dashSelected(s) {
  var list = (s.groups || []);
  if (!DASH.selPinned) {
    var saved = dashSelSaved();
    if (saved) { DASH.sel = saved; DASH.selPinned = true; }
  }

  if (DASH.selPinned) {
    if (list.some(function (g) { return g.group_id === DASH.sel; })) { return DASH.sel; }
    /* ⚠️ 只在"确实拿到了群列表、但选中的群不在里面"时才作废存的那份 ——
       首屏 /api/status 还没回来时群列表是空的，那**不算群被删**（否则一刷新就把用户的选择抹掉）。 */
    if (list.length) { dashSelRemember(''); }
    DASH.selPinned = false;
  }
  if (!list.length) { DASH.sel = ''; return ''; }
  DASH.sel = dashDefaultGroup(s).group_id;
  return DASH.sel;
}
/* 点一颗群胶囊：**先写状态（DASH.sel）+ 记下，再重绘** —— DOM 不是状态源。 */
function dashPickGroup(gid) {
  var list = ((S.status || {}).groups) || [];
  if (!gid || !list.some(function (g) { return g.group_id === gid; })) { return; }
  DASH.selPinned = true;
  DASH.sel = gid;
  dashSelRemember(gid);
  renderHomeGroups(S.status || {});
}
/* 一排群胶囊：一颗一个群（群名 +（有消息时）该群最近一条「多久前」）。选中的那颗高亮。
   ⚠️ 沿用首页现成的 .dh-pill 那套（不新造控件）：选中 = .is-on，没选中 = .off（虚线 + 灰字）。
   ⚠️ 群名可能很长：CSS 给了 max-width + ellipsis，全文进 title（1440 / 700 都不许撑破）。 */
function dashGroupPillsHtml(s, cur) {
  var html = '<div class="dh-pills dh-gpick" role="group" aria-label="选一个群，只看它最近说了什么">';
  /* 🔴 **主群永远第一顺位**（dashGroupsMainFirst）—— 它排最前，其余群顺序不动。 */
  dashGroupsMainFirst(s).forEach(function (g) {
    var on = (g.group_id === cur);
    var ts = dashGroupLastTs(g.group_id);
    var when = ts ? _ago(Date.now() / 1000 - ts) : '';
    html += '<button type="button" class="dh-pill dh-gtab' + (on ? ' is-on' : ' off')
      + '" data-dash-grp="' + esc(g.group_id) + '" aria-pressed="' + (on ? 'true' : 'false')
      + '" title="' + esc('只看「' + (g.label || g.group_id) + '」的最近 2 条'
                          + (when ? ('　最近一条 ' + when) : '　还没有消息'))
      + '"><span class="dh-gn">' + esc(g.label || shortId(g.group_id)) + '</span>'
      + (g.sandbox ? '<span class="badge warn mini">沙箱</span>' : '')
      + (when ? ('<b>' + esc(when) + '</b>') : '') + '</button>';
  });
  return html + '</div>';
}
/* 选中的那个群：一行群头（**整行可点** -> 跳「最近消息」页看这个群）+ 它的最近 2 条。 */
function dashGroupRowHtml(g) {
  var rows = DASH.msgs[g.group_id];
  var arr = Array.isArray(rows) ? rows : [];
  var err = (rows && !Array.isArray(rows) && rows.error) ? rows.error : '';
  var last = arr.length ? Number(arr[0].ts || 0) : 0;
  var silent = last > 0 && ((Date.now() / 1000 - last) > DASH_SILENT_SEC);
  var when = last ? _ago(Date.now() / 1000 - last) : '';
  /* 群静了 = **灰**（is-muted），不是故障 —— 别画成红/橙，那会让人以为机器人坏了。 */
  var html = '<div class="dh-row' + (silent ? ' is-muted' : '') + '" data-jump="messages" data-jump-ctx="'
    + esc(g.group_id)
    + '" role="button" tabindex="0" title="点开看「' + esc(g.label || g.group_id) + '」的最近消息">'
    + '<span class="dh-rt">' + esc(g.label || shortId(g.group_id))
    + (g.sandbox ? ' <span class="badge warn mini">沙箱</span>' : '') + '</span>'
    + '<span class="dh-rv">'
    + (err ? '<span class="dh-mute">读不到（' + esc(err) + '）</span>'
           : (rows == null ? '<span class="dh-mute">加载中…</span>'
              : (last ? (silent ? ('<span class="dh-mute">静了 · ' + esc(when) + '</span>') : esc(when))
                      : '<span class="dh-mute">还没有消息</span>')))
    + ' <span class="dh-arrow">›</span></span></div>';
  if (arr.length) {
    arr.slice(0, 2).forEach(function (m) {
      var line = (m.speaker || m.sender || '') + '：' + msgText(m);
      html += '<div class="dh-msg" title="' + esc(line) + '">' + esc(line) + '</div>';
    });
  }
  return html;
}
function renderHomeGroups(s) {
  var list = s.groups || [];
  var cur = dashSelected(s);        /* ⚠️ 先归一化选择（可能要写回 DASH.sel），再渲染 */
  var html = '<div class="dh-h"><span class="dh-ht">群里最近消息</span>'
    + '<span class="dh-hv">' + (list.length > 1
        ? ('共 ' + fmt(list.length) + ' 个群 · 只画选中的那个 · 最近 2 条') : '最近 2 条')
    + '</span></div>';
  if (!list.length) {
    dashSetHtml('dhGroups', html + '<div class="dh-wait">config.yaml 里还没有群</div>');
    return;
  }
  html += dashGroupPillsHtml(s, cur);
  /* 🔴 **只画选中的那个群**：其余群不进 DOM（这次改动本身）。 */
  var sel = list.filter(function (g) { return g.group_id === cur; })[0];
  if (sel) { html += dashGroupRowHtml(sel); }
  dashSetHtml('dhGroups', html);
}
function renderHomePlay() {
  var f = GAME.featGlobal;
  var list = ((f || {}).switches || []);
  var useToday = ((f || {}).usage || {}).today || {};
  var icon = GAME_FEAT_ICON || {};

  var badKeys = {};
  gameGroupAlerts(((S.status || {}).groups || []), gameFeatPer()).forEach(function (a) {
    if (a.sev === 'bad' && a.key) { badKeys[a.key] = 1; }
  });
  var total = 0;
  var pills = list.map(function (sw) {
    var n = Number(useToday[sw.key] || 0);
    total += n;
    var bad = !!badKeys[sw.key];      /* 真矛盾 = 某个群关着、那个群今天用过（不是拿全局兜底比全群合计） */
    return '<span class="dh-pill' + (sw.on ? '' : ' off') + (bad ? ' is-bad' : '') + '" title="'
      + esc((sw.label || sw.key) + '：' + (sw.on ? '全局兜底已开启' : (sw.partial ? '全局兜底只关了一半' : '全局兜底已关闭'))
            + '（某个群可以单独改）　今天用过 ' + n + ' 次（全群合计）'
            + (bad ? '　⚠ 有群关着这个功能却用过 = 配置和现实打架' : '')
            + '　点开「群内玩法」逐群开关') + '">' + esc(icon[sw.key] || '')
      + ' ' + esc(sw.label || sw.key) + ' <b>' + fmt(n) + '</b></span>';
  }).join('');
  var on = list.filter(function (sw) { return sw.on; }).length;
  var html = '<div class="dh-h"><span class="dh-ht">玩法</span><span class="dh-hv">'
    + (f ? ('今天用过 <b>' + fmt(total) + '</b> 次 · 全局兜底 ' + on + '/' + list.length + ' 个开着'
            + '（各群可单独改）')
         : '开关读取中…') + '</span></div>'
    + (list.length ? ('<div class="dh-pills">' + pills + '</div>')
                   : '<div class="dh-wait">读不到玩法开关（后端要重启一次）</div>')
    + '<div class="dh-row dh-tap2" data-jump="game" role="button" tabindex="0"'
    + ' title="点开「群内玩法」可以逐群开关 / 看最近对局">'
    + '<span class="dh-rt">哪个群在玩 / 最近对局</span>'
    + '<span class="dh-rv">点开群内玩法 <span class="dh-arrow">›</span></span></div>';
  dashSetHtml('dhPlay', html);
}
function renderHomeProviders() {
  var d = S.fo || {}, chain = d.chain || [];
  var main = chain.length ? chain[0] : null;
  var backups = Math.max(0, chain.length - 1);
  var cnt = Number(d.today_count || 0);
  var html = '<div class="dh-h"><span class="dh-ht">服务商</span><span class="dh-hv">'
    + (main ? ('主家 <b>' + esc(main.name || main.provider || '?') + '</b> -> 备用 '
               + fmt(backups) + ' 家')
            : '读取中…') + '</span></div>'
    + '<div class="dh-pills"><span class="dh-pill' + (cnt > 0 ? ' is-warn' : ' off') + '" title="'
    + esc(cnt > 0 ? ('今天自动切换过 ' + cnt + ' 次（主家不稳，点开看主家 / 备用链）')
                  : '今天还没自动切换过（主家一直活着）') + '">'
    + (cnt > 0 ? ('⚠ 今天切换过 ' + fmt(cnt) + ' 次 · 主家不稳') : '今天没切换过')
    + '</span></div>'
    + '<div class="dh-row dh-tap2" data-jump="models" role="button" tabindex="0"'
    + ' title="点开「模型」看主家 / 备用链、改顺序">'
    + '<span class="dh-rt">故障转移链</span><span class="dh-rv">'
    + (main ? esc((main.name || main.provider || '?') + ' -> ' + (main.model || '?')) : '—')
    + ' <span class="dh-arrow">›</span></span></div>';
  dashSetHtml('dhProviders', html);
}
function renderHomeKb(s) {
  var hb = (S.forge || {}).heartbeat || {}, st = (S.forge || {}).stat || {};
  var hbState = '', hbText = '读不到炼库心跳';
  if (hb.window_n) {
    if (hb.enabled === false) { hbText = '炼库已关闭（forge_kb.enabled=false）'; }
    else if (Number(hb.fails || 0) > 0) { hbState = 'is-bad'; hbText = '炼库有失败 ' + fmt(hb.fails) + ' 条'; }
    else if (!hb.since) { hbState = 'is-warn'; hbText = '窗口内 0 触发（重启后还没扫到消息）'; }
    else {
      hbText = '活着 · ' + _ago(hb.last_line_ts ? ((hb.now || 0) - hb.last_line_ts) : hb.since_ago)
        + '扫过 ' + fmt(hb.scanned) + ' 条 · 炼成 ' + fmt(hb.hits) + ' 条';
    }
  }
  var html = '<div class="dh-h"><span class="dh-ht">知识库</span><span class="dh-hv">共 <b>'
    + fmt(s.kb_total == null ? 0 : s.kb_total) + '</b> 条 · 启用 <b>'
    + fmt(s.kb_enabled == null ? 0 : s.kb_enabled) + '</b></span></div>'
    + '<div class="dh-pills"><span class="dh-pill' + (hbState ? (' ' + hbState) : '') + '" title="'
    + esc('炼库心跳（forge_kb）：每 ' + (hb.window_n || '?') + ' 条或 '
          + (hb.window_sec ? Math.round(hb.window_sec / 60) : '?') + ' 分钟吐一行 INFO。累计炼成 '
          + (st.ok || 0) + ' 条' + (st.err ? ('、失败 ' + st.err + ' 条') : '')) + '">'
    + esc(hbText) + '</span>'
    + (DASH.kbAdd == null ? '' : ('<span class="dh-pill off">近 24 小时 +' + fmt(DASH.kbAdd) + '</span>'))
    + '</div>'
    + '<div class="dh-row dh-tap2" data-jump="kb" role="button" tabindex="0"'
    + ' title="点开「知识库」看分类 / 条目（心跳那条也在那一页）">'
    + '<span class="dh-rt">知识库管理</span>'
    + '<span class="dh-rv">点开知识库 <span class="dh-arrow">›</span></span></div>';
  dashSetHtml('dhKb', html);
}
function renderHomeArchive(s) {
  var u = s.usage || {};
  var st = DASH.stickers;
  var html = '档案（累计，不再占大卡）：Token <b>'
    + (s.usage_available ? fmt(u.total_tokens) : '—') + '</b> · 消息 <b>'
    + (s.messages_total == null ? '—' : fmt(s.messages_total)) + '</b> 条 · 表情 <b>'
    + (st ? fmt(st.total) : '—') + '</b> 张'
    + (st && st.enabled != null ? ('（启用 ' + fmt(st.enabled) + '）') : '')
    + '　·　明细都在「用量统计」页';
  dashSetHtml('dhArchive', html);
}
/* 首页整块渲染：**一块坏只影响一块**（教训见「群内玩法」页那三处 fetch：
   某块抛错让后面所有块永远停在「加载中…」）。 */
function renderHome() {
  var s = S.status || {};
  [renderHomeBar, renderHomeToday, renderHomeSpeed, renderHomeCost, renderHomeActivity,
   renderHomeGroups, renderHomePlay,
   renderHomeProviders, renderHomeKb, renderHomeArchive].forEach(function (fn) {
    try { fn(s); } catch (e) { console.error('首页块渲染失败（' + fn.name + '）：', e); }
  });
  try { renderDashAlerts(dashAnomalies()); }
  catch (e) { console.error('首页异常条渲染失败：', e); }
}

/* ---------------- 首页数据源（60 秒 + 只在首页可见时才刷） ---------------- */
/* 🔴 2026-10-02（第十轮，左栏活徽标）：下面三条**各自自带 60 秒节流**。
   它们现在有两个调用方 —— 首页（loadHomeAux）和左栏徽标（navAuxLoad）：
   节流放在**函数内部**，两个调用方共用同一个窗口 -> 同一份数据 60 秒内只请求一次，
   谁先谁后都不会翻倍（测试 test_dash_home.py 的 D7 就是钉"请求数不许被放大"的）。
   force=true（点刷新 / 写操作后的 afterWrite）绕过节流。 */
var HOME_SRC_AT = { msgs: 0, feat: 0, per: 0, kblog: 0, ov: 0 };
function homeSrcDue(key, force) {
  var now = Date.now();
  if (force) { HOME_SRC_AT[key] = now; return true; }
  if (now - (HOME_SRC_AT[key] || 0) < POLL_HOME_MS) { return false; }
  HOME_SRC_AT[key] = now;
  return true;
}
/* 每群的最近 2 条：一个群一个请求（接口只支持单群）—— 群不多，够用。 */
function loadHomeMsgs(force) {
  var gs = (S.status || {}).groups || [];
  /* ⚠️ 一个群都不知道的那次**不算数**（不占 60 秒窗口）—— 否则启动时那次空跑会把窗口吃掉，
     首页「群里在说什么」和左栏徽标一起停 60 秒（loadHomeAux 里那条同样的坑，见它的注释）。 */
  if (!gs.length) { return Promise.resolve(); }
  if (!homeSrcDue('msgs', force)) { return Promise.resolve(); }
  return Promise.all(gs.map(function (g) {
    return get('/api/messages?group_id=' + encodeURIComponent(g.group_id) + '&limit=2')
      .then(function (d) { DASH.msgs[g.group_id] = (d && d.items) || []; },
            function (e) { DASH.msgs[g.group_id] = { error: (e && e.message) || '读不到' }; });
  }));
}
/* 玩法开关的**全局兜底**那份：写进 GAME.featGlobal（玩法页也在读它，**同一个状态源**）。 */
function loadHomeFeatures(force) {
  if (!homeSrcDue('feat', force)) { return Promise.resolve(); }
  return get('/api/game/features').then(function (d) {
    if (d && d.switches) { GAME.featGlobal = d; }
    if (!GAME.sel && GAME.featFor === '') { GAME.features = GAME.featGlobal; }
  }, function () { /* 单块失败：保留上一份，不把整页拖下水 */ });
}
/* B（2026-10-03）：**逐群**那份 —— 「该群的开关 vs 该群的次数」只能这么拿。
   预算：一个群一个请求，跟在全局那份后面、**共用 60 秒那一拍**（force = 点刷新 / 写操作之后）；
   绝不进 5 秒轮询，也绝不新开定时器（这是"不放大轮询"那条纪律的落点）。
   某一群失败 -> 保留上一份（没有就干脆没有）-> gameGroupAlerts 会跳过它，绝不用"读不到"去报警。 */
function loadHomeFeaturesPer(force) {
  var gs = (S.status || {}).groups || [];
  if (!gs.length) { return Promise.resolve(); }     /* 群列表还没到：这次不算数（别把 60 秒窗口吃掉） */
  if (!homeSrcDue('per', force)) { return Promise.resolve(); }
  return Promise.all(gs.map(function (g) {
    var gid = g.group_id;
    if (!gid) { return null; }
    return get('/api/game/features?group_id=' + encodeURIComponent(gid)).then(function (d) {
      if (d && d.switches) { GAME.featPer[gid] = d; }
    }, function () { /* 单群失败：保留上一份 */ });
  }));
}
/* 知识增量：近 24 小时 action=add 的条数（只取 total，不拉列表） */
function loadHomeKbLog(force) {
  if (!homeSrcDue('kblog', force)) { return Promise.resolve(); }
  return get('/api/kb/log?days=1&action=add&limit=1').then(function (d) {
    DASH.kbAdd = (d && typeof d.total === 'number') ? d.total : null;
  }, function () { /* 同上 */ });
}
/* ---------------- 首页"今天"的聚合数据源（60 秒节流，不进 5 秒轮询） ----------------
   /api/dash/overview 一次给齐：今日 / 昨日同期 KPI、回复耗时分布、近 24 小时分时、
   近 N 天每条回复成本、按用途 / 按模型、每个群今天说了多少。
   ⚠️ 和 loadHomeMsgs / loadHomeFeatures 一个规矩：节流塞在**函数内部**（首页和左栏徽标
      谁先谁后都共用同一个 60 秒窗口），绝不新开定时器、绝不放大请求数。 */
function loadHomeOverview(force) {
  if (!homeSrcDue('ov', force)) { return Promise.resolve(); }
  return get('/api/dash/overview?days=7').then(function (d) {
    /* available=false（后端还是旧版）也存下来：渲染时据此说「读不到」，而不是画 0。 */
    if (d && typeof d === 'object') { DASH.ov = d; }
  }, function () { /* 读不到：保留上一份，别把别的块拖下水 */ });
}

/* 首页那几份"只有首页要"的数据：**统一 60 秒节流**（POLL_HOME_MS），
   force=true（点刷新 / 写操作后）才绕过。绝不跟 5 秒的状态轮询一起打。 */
function loadHomeAux(force) {
  var now = Date.now();

  var haveStatus = !!(S.status && ((S.status.groups || []).length));
  if (!force && haveStatus && now - (DASH.auxT || 0) < POLL_HOME_MS) { return Promise.resolve(); }
  DASH.auxT = haveStatus ? now : 0;
  var jobs = [
    get('/api/usage?days=1').then(function (d) { DASH.usage = d; }, function () {}),
    loadHomeOverview(force),      /* 今天到底怎么样：KPI / 耗时 / 花费 / 活跃（60 秒节流） */
    loadFailover(),            /* 复用模型页的数据源：S.fo 是唯一状态源（这里不另存一份） */
    loadHomeFeatures(force),
    loadHomeFeaturesPer(force),      /* B：按群那份（自相矛盾检测必须同群比） */
    loadHomeMsgs(force),
    loadHomeKbLog(force)
  ];
  return Promise.all(jobs).then(renderHome, renderHome);
}
/* 表情张数：**首屏拉一次就够**（张数基本不变）—— 不进 60 秒轮询。 */
function loadHomeStickers() {
  if (DASH.stickers) { return Promise.resolve(); }
  return get('/api/stickers').then(function (d) {
    DASH.stickers = { total: Number(d.grand_total != null ? d.grand_total : d.total || 0),
                      enabled: Number(d.enabled_count || 0) };
    renderHomeArchive(S.status || {});
  }, function () { /* 读不到就少一个数，别影响别的块 */ });
}

/* ---------------- 首页点击：带上下文跳详情 ---------------- */
/* 🔴 只在这里绑一次（initDashTab），全部走事件委托 —— 首页每 5 秒重绘，绑在卡片上会被换掉。 */
function dashJump(target, ctx) {
  if (target === 'health') {                     /* 服务健康就在本页（折叠着） */
    var more = $('#dhMore');
    if (more) { more.open = true; }
    var hr = $('#healthRows');
    if (hr && hr.scrollIntoView) { hr.scrollIntoView({ block: 'center' }); }
    return;
  }
  if (target === 'usage') {
    if (ctx === 'fail') { $('#udOk').value = 'false'; }   /* 带着"只看失败"的上下文跳过去 */
    switchTab('usage');
    if (ctx === 'fail') {
      loadUsageDetail(true, true);                        /* 明细强制重拉（否则可能是旧筛选的结果） */
      var box = $('#usageDetailBox');
      if (box && box.scrollIntoView) { box.scrollIntoView({ block: 'start' }); }
    }
    return;
  }
  if (target === 'game') { switchTab('game'); return; }
  if (target === 'kb') {
    switchTab('kb');
    var bar = $('#kbForgeBar');
    if (bar && bar.scrollIntoView) { bar.scrollIntoView({ block: 'center' }); }
    return;
  }
  if (target === 'models') {
    switchTab('models');
    var fo = $('#foBody');
    if (fo && fo.scrollIntoView) { fo.scrollIntoView({ block: 'center' }); }
    return;
  }
  if (target === 'messages') {
    if (ctx) { S.msgGroup = ctx; if ($('#msgGroup')) { $('#msgGroup').value = ctx; } }
    switchTab('messages');
    if (ctx) { loadMessages(false); }   /* 切 tab 的 60 秒 TTL 会留着上一个群的列表 -> 强制看这个群 */
    return;
  }
}
function initDashTab() {
  var page = $('#page-dash');
  if (!page) { return; }
  function pick(e) {
    return (e.target && e.target.closest) ? e.target.closest('[data-jump]') : null;
  }
  function go(t) { dashJump(t.getAttribute('data-jump'), t.getAttribute('data-jump-ctx') || ''); }
  /* 群胶囊的选中（【群里在说什么】块头那一排）——**先判它**：
     它是 <button>，点它只换"看哪个群"，绝不能落到 dashJump（那会顺带跳走整个页面）。 */
  function pickGrp(e) {
    return (e.target && e.target.closest) ? e.target.closest('[data-dash-grp]') : null;
  }
  page.addEventListener('click', function (e) {
    var gp = pickGrp(e);
    if (gp) { e.preventDefault(); dashPickGroup(gp.getAttribute('data-dash-grp')); return; }
    var t = pick(e);
    if (t) { go(t); }
  });
  page.addEventListener('keydown', function (e) {
    if (e.key !== 'Enter' && e.key !== ' ' && e.key !== 'Spacebar') { return; }
    var t = pick(e);
    if (!t || t.tagName === 'BUTTON' || t.tagName === 'A' || t.tagName === 'INPUT') { return; }
    e.preventDefault();                  /* 行是 div[role=button]：空格默认会滚页面，得挡掉 */
    go(t);
  });
}

/* D-04：第二参可选 = 调用方**刚拿到**的状态对象（5 秒状态轮询那条链）。
   传了就不再自己 refreshStatus() —— 以前轮询已经打了一次 /api/status，这里又打一次，
   首页停着不动也是 2 次/拍；现在每拍只有 1 次。不传参时行为与旧版完全一致。 */
function loadDash(force, statusOrNull) {
  var useStatus = !!(statusOrNull && typeof statusOrNull === 'object');
  var pre = useStatus ? Promise.resolve(statusOrNull) : refreshStatus(force);
  return pre.then(function (s) {
    if (useStatus) { S.status = s; }    /* 唯一状态源照旧是 S.status（轮询已经写过，这里只是保险） */
    renderHome();
    var gb = $('#groupBadges');
    if (gb) {
      patchHtml(gb, ((s.groups || []).map(function (x) {
        return '<span class="badge ' + (x.sandbox ? 'warn' : 's') + '">' + esc(x.label)
          + (x.sandbox ? ' · 沙箱' : '') + (x.is_main ? ' · 主群' : '') + '</span>';
      }).join('')))


;
    }
    var hr = $('#healthRows');
    if (hr) {
      patchHtml(hr, ((s.health || []).map(function (h) {
        var badge = h.ok === true ? '<span class="badge ok">正常</span>'
          : (h.ok === false ? '<span class="badge bad">连不上</span>'
                            : '<span class="badge off">未配置</span>');
        return '<tr><td>' + esc(h.name) + '</td><td class="mono">' + esc(h.target || '—')
          + '</td><td>' + (h.ms == null ? '—' : h.ms + ' ms') + '</td><td>' + badge + '</td></tr>';
      }).join('') || '<tr><td colspan="4" class="empty">没有可检测的服务</td></tr>'))


;
    }
    return loadHomeAux(force);           /* 60 秒节流在里面，5 秒轮询不会额外打请求 */
  }).catch(function (e) {
    var hr = $('#healthRows');
    if (hr) {
      patchHtml(hr, '<tr><td colspan="4" class="empty">状态读取失败：' + esc(e.message)
        + '</td></tr>')
;
    }
  });
}


/* 群列表 / 「重试」的点击：**委托一次**绑在 #groupRows（静态 tbody）上。
   🔴 2026-12-06：原来每渲染一次就给每颗按钮 addEventListener —— 而 patchHtml 在内容没变时
      根本不重写 DOM（旧的节点与监听都留着），列表每刷新一次就多一层：点一下「看消息」会
      switchTab N 次。跟顶部横幅是同一个坑（见 renderBanner 上的注释 / 规范 §11.22）。 */
function bindGroupRowsOnce() {
  var box = $('#groupRows');
  if (!box || box._rowsBound) { return; }
  box._rowsBound = true;
  box.addEventListener('click', function (ev) {
    var t = ev.target;
    if (!t || !t.closest) { return; }
    if (t.closest('#groupsRetry')) { loadGroups(true); return; }   // 重试也绕缓存
    var b = t.closest('[data-msgs]');
    if (!b) { return; }
    S.msgGroup = b.getAttribute('data-msgs');
    $('#msgGroup').value = S.msgGroup;
    switchTab('messages');
  });
}
function loadGroups(force) {
  S.groupsLoading = true;
  S.groupsFailed = false;
  // force=true -> ?fresh=1（用户点【刷新】时绕过后端 10 秒缓存）
  return get('/api/groups' + (force ? '?fresh=1' : '')).then(function (g) {
    S.groups = g.items || [];
    S.groupsLoading = false;
    S.groupsLoaded = true;
    fillGroupSelects();
    $('#groupCount').textContent = '(' + S.groups.length + ')';
    patchHtml($('#groupRows'), (S.groups.length ? S.groups.map(function (x) {
      return '<tr><td>' + esc(groupLabel(x)) + ' '
        + (x.sandbox ? '<span class="badge warn mini">沙箱</span>' : '<span class="badge s mini">正式</span>')
        + (x.is_main ? ' <span class="badge mini">主群</span>' : '')
        + '</td><td class="mono u-fs-xs">' + esc(x.group_id)
        + '</td><td>' + (x.messages == null ? '—' : fmt(x.messages))
        + '</td><td class="u-right"><button class="sec mini" data-msgs="' + esc(x.group_id) + '">看消息</button></td></tr>';
    }).join('') : '<tr><td colspan="4" class="empty">config.yaml 的 bot.groups 是空的</td></tr>'))


;
    bindGroupRowsOnce();          /* 同一处委托：别看一次表就重绑一次（见函数注释） */
    // ⚠️ 群列表到了 -> 让依赖群名的视图重渲染一次。
    //    以前是"数据没到就渲染、之后不再重渲染"，所以用量明细的「群」列会一直显示原始 id。
    try { afterWrite(); } catch (e2) { console.error('群列表到达后的重渲染失败：', e2); }
    if (S.tab === 'messages') { loadMessages(false); }
  }).catch(function (e) {
    S.groupsLoading = false;
    S.groupsFailed = true;
    fillGroupSelects();          // 下拉里出现「（加载失败，点刷新重试）」，**不留空框**
    $('#groupCount').textContent = '';
    patchHtml($('#groupRows'), '<tr><td colspan="4" class="empty">群列表加载失败：' + esc(e.message)
      + ' <button class="sec mini" id="groupsRetry">重试</button></td></tr>')
;
    bindGroupRowsOnce();          /* 失败态里那颗「重试」也走同一个委托 */
  });
}

function groupOption(g, forFilter) {
  var label = groupLabel(g) + (g.sandbox ? ' · 沙箱' : '');
  var tail = '';
  if (g.messages != null) tail = '（' + g.messages + ' 条）';
  else if (forFilter && !g.sandbox) tail = '';
  return '<option value="' + esc(g.group_id) + '">' + esc(label) + tail + '</option>';
}
function fillGroupSelects() {
  // ⚠️ 群列表还没到（加载中）或加载失败 -> 下拉里给一句人话，**绝不留空框**

  if (!S.groups.length) {
    var tip = S.groupsFailed ? '（加载失败，点刷新重试）'
      : (S.groupsLoading ? '（正在加载群列表…）' : '（没有群）');
    [['#msgGroup', false], ['#memberGroup', false]].forEach(function (pair) {
      var el = $(pair[0]);
      if (el) { patchHtml(el, '<option value="">' + tip + '</option>'); }
    });
    var fg = $('#f-group');
    if (fg) {
      patchHtml(fg, '<option value="">全局（所有群共享）</option>'
        + '<option value="">' + tip + '</option>')
;
    }
    return;
  }
  var main = null;
  for (var i = 0; i < S.groups.length; i++) { if (S.groups[i].is_main) { main = S.groups[i]; break; } }
  var keepF = $('#f-group').value;
  var keepM = $('#msgGroup').value;
  var keepMem = $('#memberGroup').value;

  // 新增/编辑弹窗：'' = 全局
  patchHtml($('#f-group'), ('<option value="">全局（所有群共享）</option>'
    + S.groups.map(function (g) {
      return '<option value="' + esc(g.group_id) + '">'
        + esc(groupLabel(g) + (g.sandbox ? ' · 沙箱（正式群读不到）' : '')) + '</option>';
    }).join('')))


;
  // 消息 / 群成员：只有群
  var onlyGroups = S.groups.map(function (g) { return groupOption(g, false); }).join('');
  patchHtml($('#msgGroup'), onlyGroups);
  patchHtml($('#memberGroup'), onlyGroups);

  if (keepF) $('#f-group').value = keepF;
  $('#msgGroup').value = keepM || (main ? main.group_id : '');
  $('#memberGroup').value = keepMem || (main ? main.group_id : '');
  S.msgGroup = $('#msgGroup').value;
  updateGroupHint();
}
function updateGroupHint() {
  var g = groupById($('#f-group').value);
  var el = $('#f-group-hint');
  if (!el) return;
  if (!g) { el.textContent = '全局条目：当前账号的所有群都能检索到。'; el.style.color = 'var(--dim)'; return; }
  if (g.sandbox) {
    patchHtml(el, '⚠️ <b>' + esc(groupLabel(g)) + '</b> 是沙箱群：这条只有它能检索到，<b>正式群读不到</b>（用户在实验群的测试产物请务必选这里）。');
    el.style.color = 'var(--warn)';
  } else {
    patchHtml(el, '这条只归 <b>' + esc(groupLabel(g)) + '</b> 使用；想让当前账号的所有群都读得到，请选「全局」。');
    el.style.color = 'var(--dim)';
  }
}

/* ------------------------------------------------------------------ 顶部提醒条（只在设置页显示）
   🔴 2026-12-06（用户：「这个改为：关闭页面即停止好像有点问题」+ 运行日志里刷了 200 条 WARN）：
     根因是**监听叠层** —— 这个函数每次调用都 patchHtml 一遍、再给里面的按钮 addEventListener，
     而 patchHtml 在「HTML 一模一样」时**一个字节都不碰 DOM**（core/05-store.js），旧节点和它的
     监听全都还在。心跳 3 秒一拍、每拍都会走到这里 -> 监听越叠越多：点一下「改为：关闭页面即停止」
     等于几十次 POST，每次再写两条 WARN（这就是那 200 条 WARN 的来源）。
   ⭐ 现在：横幅里不再有按钮（见下面那条），渲染只换 HTML、不绑任何事件；
      群列表那颗「看消息」仍用一次性委托（bindGroupRowsOnce）——同类坑的标准解法。
   ⚠️ 规矩（写进设计规范 §11.22）：凡是 patchHtml 渲染出来的区域，事件一律委托绑定，
      绝不许在渲染函数里对内部节点 addEventListener。
   另外：「关页面即停」那套早被产品废掉（后端恒不停），横幅只剩「后台运行」这一句状态说明。
   🔴 2026-12-06（用户：「为啥会有两个停止机器人 是不是多余了」）：横幅里那颗「立即停止机器人」
      跟下面「机器人控制」里的「立即停止」是同一个动作的两颗按钮 —— 已经删掉横幅那颗。
      ⭐ 规矩：**同一个破坏性动作，整页只留一个入口**；横幅只做状态说明，不放操作。
      也正因为横幅里不再有按钮，这里不需要任何事件绑定（连委托都省了）。 */
function renderBanner() {
  var el = $('#banner');
  // 用户要求：这条横幅「就设置那里有就可以了」，其它 tab 一律不显示
  if (S.tab !== 'settings') {
    el.style.display = 'none';
    patchHtml(el, '');
    return;
  }
  el.className = 'banner info';
  patchHtml(el, '<div>✅ <b>机器人会在后台持续运行</b>：关闭本页面不影响它。要停请用下面「机器人控制」里的「立即停止」。</div>');
  el.style.display = 'flex';
}
