/* ==========================================================================
   pages/60-games.js —— 群内玩法（21点/总页开关/功能卡片/子标签/塔罗/按群看/全局控件）
   来源：原 admin/web/app.js 第 9053-10420 行（共 1368 行），按原文件顺序原样切出，逻辑零改动。
   加载顺序见 admin/web/index.html；经典 script（非 ES module / 无构建）。
   ⚠️ 文件头这条 'use strict' 是拆分为多文件后补的：原单文件的 directive 只作用于单个 script，
      拆开后每个文件各声明一次，才能保持与原来一致的严格模式（行为不变）。
   ========================================================================== */
'use strict';


var GAME = { stats: null, hist: {}, open: {}, at: 0, features: null, featFor: '', featGlobal: null,
             /* featErr：这一份功能开关**读取失败**的那句话（null = 没失败）。
                ⚠️ 没有它，失败就只能是「加载中…」—— 用户永远等不到结果也不知道该重试（审计 A24）。 */
             featErr: null,
             /* B（2026-10-03）：**按群**那份 features 视图 {群ID: 那一群的 /api/game/features 响应}。
                它跟 featGlobal（全局兜底）**不是一回事**，是两个口径的数据源：
                自相矛盾检测必须按群比，所以这一份不能省（见 gameGroupAlerts）。 */
             featPer: {},
             groups: null, sel: '', card: '', useOpen: false, busy: {}, pbusy: {} };
var BJ_SUIT = { S: '♠', H: '♥', D: '♦', C: '♣' };
var BJ_RESULT = { win: ['ok', '赢'], lose: ['bad', '输'], bust: ['bad', '爆牌'], push: ['off', '平局'] };

function bjCard(c) {
  c = String(c == null ? '' : c);
  return (BJ_SUIT[c.charAt(0)] || '?') + c.slice(1);
}
function bjCards(list) {
  var out = [];
  (list || []).forEach(function (c) { out.push(bjCard(c)); });
  return out.join(' ');
}
function bjResultBadge(r) {
  var m = BJ_RESULT[r];
  return '<span class="badge ' + (m ? m[0] : '') + '">' + esc(m ? m[1] : (r || '—')) + '</span>';
}
function bjStatusBadge(cur) {
  if (!cur) return '<span class="badge off">还没有牌局</span>';
  if (cur.status === 'playing') return '<span class="badge s">进行中 · 等 ' + esc(cur.turn || cur.player || '?') + '</span>';
  if (cur.status === 'over') return '<span class="badge">上一局已结束</span>';
  return '<span class="badge off">空局（可以重开）</span>';
}
/* 当前这一局：**一块紧凑面板里的 4 格**（玩家 / 庄家 / 轮到谁 / 结果）——
   原来是 4 张卡，白占半屏（用户点名「这几个卡片布局不好」）。
   局中只给庄家明牌（和 features/blackjack 的 v2 口径一致：只读视图绝不带暗牌），
   结束后后端才把整手给出来。 */
function gameCurPanelHtml(cur) {
  var playing = cur.status === 'playing';
  var st = playing ? ('轮到 ' + (cur.turn || cur.player || '?'))
    : (cur.status === 'over' ? '上一局已结束' : '空局');
  var hidden = cur.dealer_hidden ? (' ＋ 暗牌 ' + fmt(cur.dealer_hidden) + ' 张') : '';

  var cell = function (k, v, s, tip) {
    var t = tip ? ' title="' + esc(tip) + '"' : '';
    return '<div class="gc"><div class="k">' + k + '</div><div class="v"' + t + '>' + v + '</div>'
      + '<div class="s"' + t + '>' + s + '</div></div>';
  };
  var seatTip = '玩家：' + (cur.player || '—') + '　座位牌：' + (cur.seat_label || '（空手）');
  var dealerTip = '庄家' + (playing ? '明牌' : '牌') + '：' + (cur.dealer_label || '—')
    + (cur.dealer_hidden ? '　暗牌 ' + fmt(cur.dealer_hidden) + ' 张' : '')
    + '　' + (playing ? '局中不给暗牌（和群里给建议的口径一致）' : '已开牌');
  /* title = 这一格**两行**的完整原文：状态行（轮到 <名字>，名字长了会被切）+ 原来那句
     「日期 · 牌堆 N 张 / 已发 N 张」。可见行只留 HH:MM 和 已发 N/M。 */
  var whenTip = st + '　' + fmtTime(cur.ts) + ' · 牌堆 ' + fmt(cur.deck_len) + ' 张 / 已发 ' + fmt(cur.pos) + ' 张';

  var actTxt = '要牌 ' + fmt(cur.hits) + ' 次 · 出主意 ' + fmt(cur.adv) + ' 次';
  return '<div class="game-cur">'
    + cell('当前局 · 玩家', esc(cur.player || '—'), esc(cur.seat_label || '（空手）'), seatTip)
    + cell('庄家牌' + (playing ? '（只有明牌）' : ''), esc(cur.dealer_label || '—') + esc(hidden),
           playing ? '局中不给暗牌' : '已开牌', dealerTip)
    + cell('轮到谁', esc(st), esc(fmtTimeShort(cur.ts)) + ' · 已发 ' + fmt(cur.pos) + '/' + fmt(cur.deck_len),
           whenTip)
    + cell('结果', playing ? '—' : bjResultBadge(cur.result), actTxt,
           actTxt + ' · seq ' + fmt(cur.seq) + '（这局的第 ' + fmt(cur.seq) + ' 次动作）')
    + '</div>';
}
function gameTodayHtml(t) {
  t = t || {};
  var txt = (t.players || []).map(function (p) {
    return esc(p.speaker) + ' ' + fmt(p.games) + ' 局';
  }).join(' · ');
  var note = t.is_today ? '' : '（这份计数不是今天的；群里下次开局时会自动重置）';
  return '<div class="hint" style="margin:0 0 12px">今日开局（' + esc(t.date || '—') + '）：'
    + (txt || '今天还没人开局') + '　合计 ' + fmt(t.games) + ' 局'
    + (t.advice ? '　出主意 ' + fmt(t.advice) + ' 次' : '') + note + '</div>';
}
/* 战绩表：按人 —— 今日局数 / 本周 胜-负-平 / 局数 / 当前连胜 / 本周最长连胜。
   「累计」列来自 bj:w 的 all 字段：**有人有才加这一列**，否则整列都是「—」白占宽度
   （口径不变：有就显示、没有就不显示）。表头文案压短，给 1440 宽一屏看完留余量。 */
function gameRecordsHtml(recs, today) {
  today = today || {};
  var tmap = {};
  ((today.players) || []).forEach(function (p) { tmap[p.speaker] = p.games; });
  var hasToday = !!(today.is_today && (today.players || []).length);
  var hasAll = !!(recs || []).length && (recs || []).some(function (r) { return !!r.all; });
  var cols = 5 + (hasToday ? 1 : 0) + (hasAll ? 1 : 0);
  var html = '<div class="table-wrap"><table><thead><tr><th>玩家</th>'
    + (hasToday ? '<th>今日</th>' : '')
    + '<th>本周 胜/负/平</th><th>局数</th><th>当前连胜</th><th>本周最长</th>'
    + (hasAll ? '<th title="bj:w 里的累计字段 all：有就显示，没有就不显示">累计</th>' : '')
    + '</tr></thead><tbody>';
  if (!recs || !recs.length) {
    html += '<tr><td colspan="' + cols + '" class="empty">还没有战绩 —— 群里打满一局就记进 bj:w，这里就有人上榜了</td></tr>';
  } else {
    recs.forEach(function (r) {
      var w = r.week || {};
      var all = r.all;
      var allTxt = all
        ? (fmt(all.w) + ' 胜 ' + fmt(all.l) + ' 负 ' + fmt(all.p) + ' 平'
           + (all.best != null ? '（最长 ' + fmt(all.best) + '）' : ''))
        : '<span class="u-dim">—</span>';
      /* 「累计」列是这张表最宽的文本列（700 窄屏下整表刚好塞进 646px）—— 完整口径进 title：
         点=本周，这一列=**历史累计**，别让人猜。 */
      var allTip = all
        ? ('累计（bj:w 的 all）：' + fmt(all.w) + ' 胜 ' + fmt(all.l) + ' 负 ' + fmt(all.p) + ' 平'
           + (all.best != null ? '　最长连胜 ' + fmt(all.best) : '')
           + (all.streak != null ? '　当前连胜 ' + fmt(all.streak) : ''))
        : '这个人在 bj:w 里没有累计字段（all）—— 有就显示、没有就不显示';
      html += '<tr><td>' + esc(r.speaker) + '</td>'
        + (hasToday ? '<td>' + (tmap[r.speaker]
            ? (fmt(tmap[r.speaker]) + ' 局') : '<span class="u-dim">0 局</span>') + '</td>' : '')
        + '<td><span class="badge ok mini">' + fmt(w.w) + '</span>/<span class="badge bad mini">' + fmt(w.l)
        + '</span>/<span class="badge off mini">' + fmt(w.p) + '</span></td>'
        + '<td>' + fmt(r.games) + ' 局</td>'
        + '<td>' + ((w.streak || 0) > 0 ? '🔥 ' + fmt(w.streak) + ' 连胜' : '0') + '</td>'
        + '<td>' + fmt(w.best) + ' 连胜</td>'
        + (hasAll ? '<td title="' + esc(allTip) + '">' + allTxt + '</td>' : '')
        + '</tr>';
    });
  }
  return html + '</tbody></table></div>';
}
function bjDeckHtml(deck, pos) {
  var out = [];
  (deck || []).forEach(function (c, i) {
    out.push('<span style="' + (i < pos ? 'color:var(--fg);font-weight:600' : 'color:var(--dim)')
      + '">' + esc(bjCard(c)) + '</span>');
  });
  return out.join(' ');
}
/* 最近对局（最新在前）：点一行展开**整副发牌序**（bj:hist 的 d 字段，前 pos 张已经发出）。
   点数不单开一列 —— 后端给的 seat_label / dealer_label 已经带上「= N 点（爆）」，少两列更窄更紧凑。 */
var BJ_HIST_COLS = 7;         // 时间/玩家/结果/座位牌/庄家/已发·牌堆/牌序（展开行的 colspan 跟着它走）
function gameHistHtml(g) {
  var h = GAME.hist[g.group_id];
  var html = '<h2 style="margin:12px 0 8px">最近对局 <em>最多留 ' + fmt(g.hist_limit || 20)
    + ' 局</em><span class="hint" style="margin:0 0 0 10px;text-transform:none;letter-spacing:0">'
    + '点一行展开整副发牌序</span></h2>';

  if (!h) {
    if (!Number(g.hist_count || 0)) {
      return html + '<div class="empty">还没有对局记录（bj:hist 是空的）</div>';
    }
    return html + '<div class="empty">加载中…</div>';
  }
  if (h.error) {
    return html + '<div class="empty">对局记录读取失败：' + esc(h.error)
      + '<br><span class="hint u-mt1 u-mb0">（只是这一块读不到，群列表 / 开关 / 战绩都还在）</span></div>';
  }
  var items = h.items || [];
  if (!items.length) { return html + '<div class="empty">还没有对局记录（bj:hist 是空的）</div>'; }
  html += '<div class="table-wrap"><table><thead><tr><th>时间</th><th>玩家</th><th>结果</th>'
    + '<th>座位牌</th><th>庄家</th><th>已发/牌堆</th><th style="width:72px">牌序</th></tr></thead><tbody>';
  items.forEach(function (it, i) {
    var key = g.group_id + '#' + i;
    var open = !!GAME.open[key];
    var seat = it.seat_label || bjCards(it.seat);
    var dealer = it.dealer_label || (bjCards(it.dealer) + '（' + fmt(it.dealer_total) + '）');
    var rm = BJ_RESULT[it.result];

    var rowTip = fmtTime(it.ts) + '　' + (it.player || '—') + ' · ' + (rm ? rm[1] : (it.result || '—'))
      + '　座位牌 ' + seat + '　庄家 ' + dealer
      + '　牌堆 ' + fmt(it.deck_len) + ' 张、已发 ' + fmt(it.pos) + ' 张'
      + '　—　点开看这一局的整副发牌序';
    html += '<tr data-game-row="' + esc(key) + '" class="u-pointer" title="' + esc(rowTip) + '">'
      + '<td title="' + esc(fmtTime(it.ts)) + '">' + esc(fmtTimeShort(it.ts)) + '</td>'
      + '<td>' + esc(it.player || '—') + '</td>'
      + '<td>' + bjResultBadge(it.result) + '</td>'
      + '<td class="mono">' + esc(seat) + '</td>'
      + '<td class="mono">' + esc(dealer) + '</td>'
      + '<td>' + fmt(it.pos) + ' / ' + fmt(it.deck_len) + '</td>'
      + '<td>' + (open ? '收起' : '展开') + '</td></tr>';
    if (open) {
      html += '<tr data-game-detail="' + esc(key) + '"><td colspan="' + BJ_HIST_COLS + '" style="text-align:left">'
        + '<div class="hint u-m0 u-mb2">这一局的整副牌序（按发牌顺序，前 '
        + fmt(it.pos) + ' 张已经发出）</div>'
        + '<div class="mono" style="white-space:normal;line-height:1.9;background:var(--panel);'
        + 'border:1px solid var(--line);border-radius:8px;padding:8px">'
        + bjDeckHtml(it.deck, it.pos) + '</div></td></tr>';
    }
  });
  return html + '</tbody></table></div>';
}
/* ------------------------------------------------------------------ 「群内玩法」总页的开关 / 计数块
   数据全来自后端（/api/game/stats 的 features + /api/game/groups）：features（4 个功能开关 +
   今日 / 近 7 天计数）、groups（按群开关 + 新群默认）。前端只负责画 —— DOM 不是状态源。 */
/* 功能开关这一排**唯一的显示状态源**（DOM 不是状态源）：
   · 选中了群 -> GAME.features（它一定是**对着这个群**拉的那份；GAME.featFor 钉住归属，
     迟到的响应不许串群）；还在拉 -> null（画「加载中」，**绝不把上一个群的开关画成这个群的**）；
   · 一个群都没有 -> GAME.featGlobal（全局兜底那份，来自 /api/game/features 或 /api/game/stats）。 */
function gameFeatView() {
  if (GAME.sel) { return (GAME.featFor === GAME.sel) ? GAME.features : null; }
  return (GAME.featFor === '') ? (GAME.features || GAME.featGlobal) : GAME.featGlobal;
}
function gameSwitchList() {
  var l = (gameFeatView() || {}).switches;
  return (l && l.length) ? l : [
    { key: 'blackjack', label: '21点' }, { key: 'tarot', label: '塔罗 + 运势' },
    { key: 'checkin', label: '签到' }, { key: 'dice', label: '掷骰子' }
  ];
}
/* 4 个功能开关：**一行小药丸**（图标 + 名字 + 开关）—— 原来是 4 张大卡，白占一屏。
   详情（desc / 只关了一半的子命令）进 title：信息没丢，只是不再摊开占纵向空间。 */
var GAME_FEAT_ICON = { blackjack: '🃏', tarot: '🔮', checkin: '✅', dice: '🎲' };
/* 一颗药丸 = 图标 + 名字 + 开关。dis=true = **这个群整体关着**（群总开关是关的）：
   画成禁用态 + input disabled —— 点了也不该发请求，更不该"看着亮了"（后端还有群闸兜底）。 */
function gameSwitchItem(s, dis) {
  var ico = GAME_FEAT_ICON[s.key] || '🎮';
  var why = s.partial ? ('　⚠ 只关了一半：' + (s.off_keys || []).join('、')) : '';
  var state = dis ? '这个群整体关着（先打开左边的群开关）' : (s.on ? '已开启' : '已关闭');
  var from = (s.source === 'global') ? '　（这个群没单独设过 -> 跟随全局兜底）' : '　（这个群单独设过）';
  return '<span class="game-feat' + (s.on && !dis ? '' : ' off') + (s.partial ? ' warn' : '')
    + (dis ? ' dis' : '') + '" data-game-switch-card="' + esc(s.key) + '"'
    + ' title="' + esc(s.label + '：' + state + from + '　' + (s.desc || '') + why) + '">'
    + '<span class="fi" aria-hidden="true">' + ico + '</span>'
    + '<span class="fn">' + esc(s.label) + '</span>'
    + '<label class="switch" title="' + esc(dis ? '这个群整体关着，先在左边打开'
      : (s.on ? '点击关闭这个功能（只影响这个群）' : '点击开启这个功能（只影响这个群）')) + '">'
    + '<input type="checkbox" data-game-switch="' + esc(s.key) + '"' + (s.on ? ' checked' : '')
    + (dis ? ' disabled' : '')
    + ' aria-label="' + esc(s.label) + '"><span class="slider"></span></label></span>';
}

function gameFeatWho() {
  var hit = null;
  gameSortedGroups().forEach(function (g) { if (g.group_id === GAME.sel) { hit = g; } });
  return hit ? (hit.label || hit.group_id) : '';
}
function renderGameFeatures() {
  var f = gameFeatView();
  var who = gameFeatWho();
  var dis = !!(f && f.group_on === false);      // 群总开关是关 -> 这排画成禁用态 + 给一行说明
  var scope = $('#gameFeatScope');
  if (scope) {
    scope.textContent = '功能开关 · 正在看：' + (who || '（全局兜底）');
    scope.title = '这一排是**当前选中那个群**的功能开关（存 kv 的 feat:per 一个键）：'
      + '群总开关开 且 这个功能开 -> 群里才响应；任一关 -> 落回普通 AI。'
      + '没写过的群 / 功能回落全局兜底（config.yaml 的 features.disabled / features.per 与 data/features.json）。';
  }
  var em = $('#gameFeatState');
  /* 只有**还没有数据**时才把失败的句子画出来（有上一份数据时先照旧显示，别把能用的界面换成红字）。 */
  var err = f ? null : GAME.featErr;
  if (em) {
    var list0 = gameSwitchList();
    if (err) {
      /* 审计 A24：失败必须有一句话 —— 原来这里只能写「加载中…」，永久的加载中 = 用户不知道发生了什么。 */
      em.textContent = '这个群的功能开关读取失败：' + err;
    } else if (!f) {
      em.textContent = '加载中…';
    } else if (f.master === false) {
      em.textContent = '总开关 features.enabled=false —— 全部玩法都不生效';
    } else if (dis) {
      em.textContent = '这个群整体关着，先在左边打开（左边群列表那一行右边的开关）';
    } else {
      var on = list0.filter(function (s) { return s.on; }).length;
      em.textContent = on + ' / ' + list0.length + ' 个开启　·　只影响「' + (who || '这个群') + '」';
    }
  }
  var box = $('#gameSwitches');
  if (!box) { return; }
  if (!f) {
    /* 审计 A24：永久「加载中…」是死局 —— 失败时给一句原因 + **一个重试按钮**（容器委托见 initGameTab）。 */
    patchHtml(box, '<span class="hint u-m0">' + (err
      ? ('这个群的功能开关读取失败（' + esc(err) + '）—— <button type="button" class="sec mini" data-game-featretry="1">点这里重试</button>')
      : '加载中…') + '</span>');
    return;
  }
  var html = '';
  gameSwitchList().forEach(function (s) { html += gameSwitchItem(s, dis); });
  patchHtml(box, html);
}
/* 使用次数这一行**跟随左边选中的群**（用户点名的毛病：它原来写"全群合计"，和功能开关的按群
   口径自相矛盾）。数据源和功能开关是**同一份**响应（/api/game/features 里就带 usage：带
   group_id 的那次回的是这个群的计数）—— 所以这里**不另存状态**，gameFeatView().usage 就是它；
   切群 / 迟到响应防串群的逻辑跟着那份走，不会出现"两个源"。
   一个群都没选中（配置里没有群）时才落到全局那份 —— 那时它确实是全群合计。 */
function gameUsageView() {
  var f = gameFeatView();
  return (f && f.usage) || null;
}
function gameUsageWho() {
  return GAME.sel ? (gameFeatWho() || GAME.sel) : '';
}
/* 一行小字：每个功能今日次数 + 今日合计 + 近 7 天合计；逐日表按需展开（GAME.useOpen）。
   数字是**选中那个群**的（不是全群合计）—— 标题在 #gameUsageScope 里写清「正在看：X群」。 */
function gameUsageLineHtml(u) {
  var list = gameSwitchList();
  var today = u.today || {};
  var tAll = 0;
  list.forEach(function (s) { tAll += Number(today[s.key] || 0); });
  var parts = list.map(function (s) {
    return '<span class="gk" title="' + esc(s.label) + '：今日命中次数">' + esc(s.label)
      + ' <b>' + fmt(today[s.key] || 0) + '</b></span>';
  });
  var open = !!GAME.useOpen;
  return parts.join('<span class="sep">·</span>')
    + '<span class="sep">｜</span><span class="gk">今日合计 <b>' + fmt(tAll) + '</b> 次</span>'
    + '<span class="sep">｜</span><span class="gk">近 ' + fmt(u.week_days || 7) + ' 天 <b>'
    + fmt(u.week_total) + '</b> 次</span>'
    + '<button class="sec mini" data-game-use-toggle="1" aria-expanded="' + (open ? 'true' : 'false')
    + '">' + (open ? '收起逐日 ▲' : '展开逐日 ▼') + '</button>';
}

function gameUsageDaysHtml(u) {
  var rows = (u && u.daily) || [];
  var list = gameSwitchList();
  var cols = list.length + 2;               // 日期 + 每个功能一列 + 合计
  var html = '<div class="table-wrap" style="margin:2px 0 10px"><table><thead><tr><th>日期</th>';
  list.forEach(function (s) { html += '<th>' + esc(s.label) + '</th>'; });
  html += '<th>合计</th></tr></thead><tbody>';
  if (!rows.length) {
    html += '<tr><td colspan="' + cols + '" class="empty">这 30 天还没有人玩过</td></tr>';
  } else {
    rows.forEach(function (d) {
      html += '<tr><td class="mono">' + esc(d.date) + '</td>';
      list.forEach(function (s) {
        var n = (d.counts || {})[s.key] || 0;
        html += '<td>' + (n ? '<span class="badge s">' + fmt(n) + '</span>'
                            : '<span class="u-dim">0</span>') + '</td>';
      });
      html += '<td>' + fmt(d.total) + '</td></tr>';
    });
  }
  return html + '</tbody></table></div>';
}
function renderGameUsage() {
  var u = gameUsageView();
  var who = gameUsageWho();
  var dateEm = $('#gameUsageDate');
  if (dateEm) { dateEm.textContent = u ? ('今天 ' + (u.date || '')) : ''; }
  var scope = $('#gameUsageScope');
  if (scope) {
    scope.textContent = '使用次数 · 正在看：' + (who || '（全群合计）');
    scope.title = '这一行是**当前选中那个群**的使用次数：机器人在群里真的命中一个玩法就 +1'
      + '（被开关关掉的不计）。计数只存 kv 的 feat:use 一个键、只留最近 30 天'
      + '（老的 feat:use:<群ID>:<日期> 只读兼容、不再写、也不双写）；'
      + '「展开逐日」只列有玩的那天。没选中任何群时才显示全群合计。';
  }
  var box = $('#gameUsage');
  if (box) {
    patchHtml(box, (u ? gameUsageLineHtml(u)
      : '<span class="hint u-m0">暂时读不到使用计数</span>'))
;
  }
  var daysBox = $('#gameUsageDays');
  if (daysBox) { patchHtml(daysBox, ((u && GAME.useOpen) ? gameUsageDaysHtml(u) : '')); }
}
/* 右明细里这个群的逐日角标：同样**只列有玩的那天**（u.daily）—— 不然窗口拉到 30 天后
   这里会挂 30 个「0 次」的灰角标。一天都没玩 -> 一行说明。 */
function gameGroupUsageHtml(g) {
  var u = g.usage || {};
  var list = gameSwitchList();
  var txt = list.map(function (s) {
    return esc(s.label) + ' 今日 ' + fmt((u.today || {})[s.key] || 0) + ' 次'
      + ' / 近 ' + fmt(u.week_days || 7) + ' 天 ' + fmt((u.week || {})[s.key] || 0) + ' 次';
  }).join(' · ');
  var days = (u.daily || []).map(function (d) {
    return '<span class="badge s mini" title="' + esc(d.date) + ' 合计 ' + fmt(d.total) + ' 次">'
      + esc(String(d.date).slice(5)) + ' · ' + fmt(d.total) + ' 次</span>';
  }).join(' ');
  return '<h2 style="margin:0 0 10px">使用次数 <em>这个群 · 跨功能 · 今日 / 近 '
    + fmt(u.week_days || 7) + ' 天（逐日只列有玩的那天）</em></h2>'
    + '<div class="hint" style="margin:0 0 10px">' + txt + '</div>'
    + '<div style="display:flex;gap:6px;flex-wrap:wrap">'
    + (days || '<span class="hint u-m0">这 30 天还没有人玩过</span>') + '</div>';
}

/* 顺序 = 页面上的顺序（固定的四段）；cid = 那张卡在 DOM 里的容器 id（**写死**，别拼字符串 ——
   回归要扫得到它）。 */
var GAME_CARDS = [
  { id: 'blackjack', cid: 'gameCardBlackjack', name: '21点', icon: '🃏', fc: '--f-bj', key: 'blackjack', sub: 'blackjack' },
  { id: 'tarot', cid: 'gameCardTarot', name: '塔罗', icon: '🔮', fc: '--f-tarot', key: 'tarot', sub: 'tarot:tarot' },
  { id: 'fortune', cid: 'gameCardFortune', name: '运势', icon: '✨', fc: '--f-fortune', key: 'tarot', sub: 'tarot:fortune' },
  { id: 'checkin', cid: 'gameCardCheckin', name: '签到', icon: '✅', fc: '--f-checkin', key: 'checkin', sub: 'tarot:checkin' },
  { id: 'dice', cid: 'gameCardDice', name: '掷骰子', icon: '🎲', fc: '--f-dice', key: 'dice', sub: 'dice' }
];
function gameCard(id) {
  var hit = null;
  GAME_CARDS.forEach(function (c) { if (c.id === id) { hit = c; } });
  return hit;
}
/* 这张卡对应的功能现在开着没有：null = 还没拉到（画「读取中」，绝不猜成「关」）。 */
function gameCardOn(c) {
  var f = gameFeatView();
  if (!f) { return null; }
  var s = null;
  gameSwitchList().forEach(function (x) { if (x.key === c.key) { s = x; } });
  if (!s) { return null; }
  return (s.off_keys || []).indexOf(c.sub) < 0;
}
/* 标题栏右侧那条状态：正常态中性 / 已开启绿；**异常态一律语义色**（识别色必须让位）。 */
function gameCardState(c, n) {
  var f = gameFeatView();
  var on = gameCardOn(c);
  if (!f || on === null) { return { cls: '', txt: '读取中…' }; }
  if (f.master === false) { return { cls: 'bad', txt: '总开关已关（全部玩法不生效）' }; }
  if (f.group_on === false) { return { cls: 'warn', txt: '本群整体关着' }; }
  if (on) { return { cls: 'on', txt: '已开启' }; }
  return n ? { cls: 'warn', txt: '已关 · 今天还有人用' } : { cls: 'off', txt: '本群未开' };
}
/* 一张功能卡：--fc（识别色）由这张卡自己带，三处引用见 index.html 的 .fcard 那几条规则。
   num = 标题栏的**关键数字**（今天这个功能被用了几次）—— 异常态时数字也跟着让位。 */
function gameCardHtml(c, num, unit, body) {
  var n = Number(num || 0);
  var st = gameCardState(c, n);
  var abn = (st.cls === 'warn' || st.cls === 'bad');
  return '<section class="fcard" id="' + c.cid + '" data-feat="' + esc(c.id) + '" style="--fc:var('
    + c.fc + ')">'
    + '<div class="fcard-h"><span class="fdot" aria-hidden="true"></span>'
    + '<span class="fico" aria-hidden="true">' + c.icon + '</span>'
    + '<span class="fname">' + esc(c.name) + '</span>'
    + '<span class="fnum' + (abn ? ' ' + st.cls : '') + '" title="今天这个功能被用了几次'
    + '（被开关关掉的不计）">今天 <b>' + fmt(n) + '</b> ' + unit + '</span>'
    + '<span class="fstat ' + st.cls + '">' + esc(st.txt) + '</span></div>'
    + '<div class="fcard-b">' + body + '</div></section>';
}

var GAME_UNITS = { blackjack: '局', tarot: '人', fortune: '人', checkin: '人', dice: '次' };
function gameSubtabList() {
  var out = [];
  GAME_CARDS.forEach(function (c) {
    out.push({ id: c.id, name: c.name, fc: c.fc, unit: GAME_UNITS[c.id] || '' });
  });
  out.push({ id: 'usage', name: '使用次数', fc: '', unit: '次' });   // 跨功能：中性，不给识别色
  return out;
}
function gameSubtabIds() {
  return gameSubtabList().map(function (t) { return t.id; });
}
/* 一张卡「今天」的关键数字 —— 与卡片标题栏**同一个口径**（子标签上那个数字就是它）。
   ⚠️ 「使用次数」= 4 个功能桶今日之和（和顶部那一行「今日合计」同一个算法）。 */
function gameCardToday(g, id) {
  g = g || {};
  if (id === 'blackjack') { return Number((g.today || {}).games || 0); }
  if (id === 'tarot') { return gameFunItems(g, 'tarot').length; }
  if (id === 'fortune') { return gameFunItems(g, 'fortune').length; }
  if (id === 'checkin') { return Number((g.checkin || {}).checked_today || 0); }
  if (id === 'dice') { return Number(((g.usage || {}).today || {}).dice || 0); }
  if (id === 'usage') {
    var today = (g.usage || {}).today || {};
    var n = 0;
    gameSwitchList().forEach(function (s) { n += Number(today[s.key] || 0); });
    return n;
  }
  return 0;
}
/* 默认选中哪张卡（用户点名的三条）：① 有进行中的局 -> 21点；② 否则「今天有数据」的第一张；
   ③ 都没有 -> 21点。⚠️「使用次数」排在最后：5 个功能今天全是 0、而计数还有数时才轮到它。
   ⚠️ 这个规则**只在「一次都没选过」时跑一遍**（GAME.card 还是空的时候）——
      选过之后切群 / 刷新都保留用户选的那张（见 gameCardTab）。 */
function gameCardDefault(g) {
  if (g && g.current && g.current.status === 'playing') { return 'blackjack'; }
  var hit = '';
  gameSubtabList().forEach(function (t) {
    if (!hit && gameCardToday(g, t.id) > 0) { hit = t.id; }
  });
  return hit || 'blackjack';
}
/* 现在画哪张卡：GAME.card 合法就留着（**切群不丢、刷新也不丢**）；没选过才按默认规则定一张，
   并**先写回状态**再渲染（DOM 不是状态源）。 */
function gameCardTab(g) {
  if (gameSubtabIds().indexOf(GAME.card) < 0) { GAME.card = gameCardDefault(g); }
  return GAME.card;
}
function gameSubtabHtml(g, t, cur) {
  var on = (cur === t.id);
  var num = (t.id === 'usage')
    ? ('今日 ' + fmt(gameCardToday(g, t.id)) + ' 次')
    : ('今天 ' + fmt(gameCardToday(g, t.id)) + ' ' + t.unit);
  return '<button type="button" class="game-subtab' + (on ? ' active' : '') + (t.fc ? '' : ' neutral')
    + '" data-subtab="' + esc(t.id) + '" aria-pressed="' + (on ? 'true' : 'false')
    + '" title="' + esc('只看「' + t.name + '」这一块（' + num + '）') + '"'
    + (t.fc ? (' style="--fc:var(' + t.fc + ')"') : '')
    + '><span class="gsdot" aria-hidden="true"></span>'
    + '<span class="gsname">' + esc(t.name) + '</span>'
    + '<span class="gsnum">' + num + '</span></button>';
}
/* 一排子标签（群头正下方）：识别色圆点 + 功能名 + 今天的关键数字。
   ⚠️ 右明细每次重绘，所以点击走**事件委托**（绑在 #gameGroupDetail 上，见 initGameTab）。 */
function gameSubtabsHtml(g, cur) {
  return '<div class="game-subtabs" role="group" aria-label="看哪个功能（一次只显示一张卡）">'
    + gameSubtabList().map(function (t) { return gameSubtabHtml(g, t, cur); }).join('')
    + '</div>';
}
/* 每张卡的正文 —— **第七轮那五段正文一字未动**（这一轮只改「一次画几块」，不改卡里画什么）。 */
function gameCardBody(g, id) {
  if (id === 'blackjack') {
    var cur = g.current;
    var bj = cur ? gameCurPanelHtml(cur)
      : (g.has_data
         ? '<div class="game-guide">这个群<b>现在没有进行中的局</b> —— 群里发 '
           + '<b>@' + esc(S.triggerName || '机器人') + ' 来局21点</b> 可以开一局新的。下面还有它的历史战绩和最近对局。</div>'
         : '<div class="game-guide">这群还没人玩过 —— 群里发 <b>@' + esc(S.triggerName || '机器人') + ' 来局21点</b> 就能开一局'
           + '（塔罗 / 运势 / 签到 / 掷骰子各有各的一块，看上面那排子标签）。'
           + '开完这里就有手牌、战绩和整副牌序。</div>');
    return bj + gameTodayHtml(g.today) + gameRecordsHtml(g.records, g.today) + gameHistHtml(g);
  }
  if (id === 'tarot') { return gameTarotHtml(g); }
  if (id === 'fortune') { return gameFortuneHtml(g); }
  if (id === 'checkin') { return gameCheckinHtml(g); }
  if (id === 'dice') { return gameDiceHtml(g); }
  return '';
}
/* 子标签的选择**带在 URL 上**（#game/<子标签>）：刷新 / 后退回来还在同一张卡。
   三层口径：① 首屏从 BOOT_HASH 拿（switchTab 会把第二段写掉，见上面 BOOT_HASH 那段）；
   ② 页面内改选择用 history.replaceState 写回 URL —— **不新增历史条目**
      （不然点 6 次子标签，浏览器后退就要按 6 次，把一级 tab 的后退语义毁掉）；
   ③ hashchange（后退 / 前进 / 手改 URL）时以 hash 为准写回状态。
   ⚠️ 只在「群内玩法」这一页写 URL：别的 tab 的 hash 一个字节都不动。 */
function gameHashKnown(id) {
  return !!id && gameSubtabIds().indexOf(id) >= 0;
}
function gameSyncHash() {
  if (S.tab !== 'game' || !GAME.card) { return; }
  var want = '#game/' + GAME.card;
  if (location.hash === want) { return; }
  try { history.replaceState(null, '', want); }
  catch (e) { location.hash = 'game/' + GAME.card; }     // 极端环境（老浏览器 / file://）兜底
}
/* hash -> 状态（只认认识的子标签；改了才算数）。raw 不传 = 读当前 location.hash。 */
function gameApplyHash(raw) {
  var m = /^#game\/([a-z0-9_]+)/.exec(raw === undefined ? (location.hash || '') : (raw || ''));
  var id = m ? m[1] : '';
  if (!gameHashKnown(id) || id === GAME.card) { return false; }
  GAME.card = id;
  return true;
}
/* 点子标签：**先写状态（GAME.card）**，再重绘 + 把选择写进 URL —— DOM 不是状态源。 */
function gamePickCard(id) {
  if (!gameHashKnown(id) || id === GAME.card) { return; }
  GAME.card = id;
  renderGameGroupDetail();
}
/* 塔罗 / 运势 是**同一份**后端数据（fun: 的 items 带 kind）—— 按 kind 拆给两张卡。 */
function gameFunItems(g, kind) {
  return (((g.tarot || {}).items) || []).filter(function (it) {
    return String(it.kind || '') === kind;
  });
}
/* ------------------------------------------------------------------ 塔罗：今天抽到的牌 + 牌库（2026-10-04）
   用户问「是不是没有显示可以查看图片的」—— 塔罗现在**会发真牌图**（正位原图 / 逆位是构建期
   预生成的 180° 版，见 assets/tarot/ 的 44 张 jpg + features/tarot/assets.py），
   但管理台以前一个字节都看不到。这里补两块**只读**展示：
     ① 今天抽到的牌：谁 / 什么时候 / 抽到哪张 / 正位还是逆位 + 牌面缩略图；
     ② 牌库：22 张大阿卡纳平铺，点一张 -> **正位 ｜ 逆位并排** + 牌义（关键词 + 一句话）。
   🔴 这是**固定资产展示**，不是「表情库」那套可运营素材：没有启用 / 停用 / 删除 / 导入，
      整块只读，一个接口都不写（这一页唯一的写操作还是 bj:g 那个【清空当前局】）。
   🔴 图片路由（2026-10-04 已落地）：routers/game.py 开了白名单路由 GET /tarot/<file>
      （只认 assets/tarot/ 下 ^[a-z0-9_]+(_reversed)?\.jpg$，不含路径分隔符 -> 天然防目录穿越），
      所以 TAROT_IMG_OK = true，浏览器直接取图。
      ⚠️ 曾经的坑：web/tarot/ 那份 44 文件重复拷贝靠静态挂载兜底，已删（三源并存必然漂）。 */
var TAROT_IMG_OK = true;
var TAROT_IMG_BASE = '/tarot/';

var TAROT_TABLE = [
  ['愚者', 'The Fool', ['开始', '冒险', '自由'], '全新的开始，别怕，跳下去再说。', ['鲁莽', '没准备好'], '勇气可嘉但没做准备，先看清脚下。'],
  ['魔术师', 'The Magician', ['行动力', '资源', '创造'], '你手上的牌够用了，动手就能成。', ['空谈', '拖延'], '想法一堆没落地，先做一件算一件。'],
  ['女祭司', 'The High Priestess', ['直觉', '秘密', '观察'], '别急着表态，你心里其实知道答案。', ['忽视直觉', '自欺'], '直觉在报警，你却硬要装没听见。'],
  ['皇后', 'The Empress', ['丰盛', '滋养', '享受'], '这段时间不缺东西，放松点。', ['过度付出', '停滞'], '照顾别人之前，先照顾自己。'],
  ['皇帝', 'The Emperor', ['秩序', '掌控', '规则'], '立规矩、定计划，稳住就赢。', ['固执', '死板'], '抓得太紧反而失控，松一手。'],
  ['教皇', 'The Hierophant', ['传统', '请教', '规矩'], '按老办法来，或者找个懂的人问问。', ['教条', '唱反调'], '规矩不一定对，但先想清楚再反。'],
  ['恋人', 'The Lovers', ['默契', '选择', '关系'], '有人跟你合得来，或者该做个选择了。', ['分歧', '犹豫'], '两边都想要，最后两边都留不住。'],
  ['战车', 'The Chariot', ['前进', '意志', '胜利'], '冲就完了，方向别乱。', ['失控', '内耗'], '用力过猛容易翻车，先稳住方向盘。'],
  ['力量', 'Strength', ['耐心', '温柔', '克制'], '不用硬刚，慢慢磨反而赢。', ['逞强', '自我怀疑'], '别硬撑，承认累不丢人。'],
  ['隐士', 'The Hermit', ['独处', '自省', '沉淀'], '一个人待会儿，答案在里面。', ['封闭', '逃避'], '躲太久了，该出来见见人。'],
  ['命运之轮', 'Wheel of Fortune', ['转机', '时机', '变化'], '风向在变，这次可能转好了。', ['卡壳', '重复踩坑'], '同样的坑又踩一次，该换个走法。'],
  ['正义', 'Justice', ['公平', '因果', '权衡'], '该讲道理讲道理，账总要算。', ['偏袒', '逃避'], '别绕了，该认的认。'],
  ['倒吊人', 'The Hanged Man', ['停滞', '换个角度', '等待'], '卡住不一定是坏事，换个方向看。', ['白等', '钻牛角尖'], '等太久了，再等也等不来。'],
  ['死神', 'Death', ['结束', '断舍离', '转变'], '有件事该结束了，结束才有新的。', ['拖延', '放不下'], '早该翻篇的事，还攥着不放。'],
  ['节制', 'Temperance', ['平衡', '调和', '慢慢来'], '别极端，中间那条路最稳。', ['失衡', '过头'], '忽冷忽热，节奏得调回来。'],
  ['恶魔', 'The Devil', ['诱惑', '执念', '上瘾'], '有东西在绑着你，多半是你自己绑的。', ['挣脱', '看清'], '你已经看清了，可以走了。'],
  ['塔', 'The Tower', ['突变', '崩塌', '真相'], '要出事了，但塌完才好重建。', ['侥幸', '延迟爆发'], '问题压着没炸，别当没事。'],
  ['星星', 'The Star', ['希望', '疗愈', '灵感'], '慢慢会好的，先给自己喘口气。', ['失望', '没信心'], '别急着否定自己，光还在。'],
  ['月亮', 'The Moon', ['迷惘', '不安', '看不清'], '现在看不清很正常，别急着下结论。', ['迷雾散去', '真相'], '想不通的事快有答案了。'],
  ['太阳', 'The Sun', ['顺利', '开心', '被看见'], '好事来了，大方高兴。', ['暂时阴云', '过度乐观'], '还行，但别高兴太早。'],
  ['审判', 'Judgement', ['觉醒', '复盘', '召唤'], '该复盘了，你会想明白一件事。', ['逃避', '自我怀疑'], '别躲着不面对，躲不过的。'],
  ['世界', 'The World', ['完成', '圆满', '收尾'], '一个阶段要收尾了，做得不错。', ['差一步', '未竟'], '就差最后一把，别松。']
];
function tarotDeckList() {
  return TAROT_TABLE.map(function (r, i) {
    return { id: i, name: r[0], en: r[1], up: { kw: r[2], mn: r[3] }, rev: { kw: r[4], mn: r[5] } };
  });
}
function tarotCardById(id) {
  var want = String(id == null ? '' : id), hit = null;
  tarotDeckList().forEach(function (c) { if (String(c.id) === want) { hit = c; } });
  return hit;
}
/* 英文名 -> 文件名，与 features/tarot/assets.py::slug 同口径
   （re.sub(r"[^a-z0-9]+", "_", en.lower()).strip("_")）。 */
function tarotSlug(en) {
  return String(en || '').toLowerCase().replace(/[^a-z0-9]+/g, '_').replace(/^_+|_+$/g, '');
}
/* 文件名口径 = assets.py 的 <slug>.jpg / <slug>_reversed.jpg。
   🔴 防目录穿越：slug 只由**这张牌表**（我们自己的常量）推出，字符集被上面那行正则收成
      [a-z0-9_] —— 永远不含 / 与 .. ，也不接任何用户输入。后端那侧同样只许按白名单文件名取文件。 */
function tarotImgUrl(c, face) {
  return TAROT_IMG_BASE + tarotSlug(c.en) + (face === 'rev' ? '_reversed' : '') + '.jpg';
}
function tarotFaceLabel(face) { return face === 'rev' ? '逆位' : '正位'; }
function tarotNoRouteTip() {
  return '牌面图还没有可访问的路由：管理台只挂了 web/ 一个静态目录，assets/tarot/ 下的 44 张 jpg '
    + '现在取不到（实测 404）。需要后端补一条只认 assets/tarot/ 白名单文件的静态路由。';
}
/* 牌面图（三种用法共用）：face = 弹窗大图 / thumb = 表格缩略图 / tile = 牌库格子。
   🔴 路由没就绪（TAROT_IMG_OK=false）时**绝不引用它** —— 一个 <img src> 就会在控制台留一条
      404 error（「控制台 0 error」是硬断言）。此时给一块安静的虚线占位，不装成有图。 */
function tarotFaceHtml(c, face, mode) {
  if (!TAROT_IMG_OK) { return '<span class="tarot-ph t-' + mode + '" aria-hidden="true"></span>'; }
  var big = (mode === 'face');
  return '<img class="tarot-img t-' + mode + '" src="' + esc(tarotImgUrl(c, face)) + '"'
    + ' alt="' + esc(c.name + ' · ' + tarotFaceLabel(face) + '牌面') + '"'
    + ' width="' + (big ? 132 : 30) + '" height="' + (big ? 221 : 50) + '" loading="lazy">';
}
/* 一个牌库格子：编号 + 中文名 + 英文名（英文名长了交给 CSS 的 ellipsis，全文在 title）。 */
function tarotTileHtml(c) {
  return '<button type="button" class="tarot-tile" data-tarot-card="' + fmt(c.id) + '"'
    + ' title="' + esc(c.id + ' · ' + c.name + '（' + c.en + '）· 点开看正位 / 逆位并排 + 牌义') + '">'
    + tarotFaceHtml(c, 'up', 'tile')
    + '<span class="tnum">' + fmt(c.id) + '</span>'
    + '<span class="tcn">' + esc(c.name) + '</span>'
    + '<span class="ten" title="' + esc(c.en) + '">' + esc(c.en) + '</span>'
    + '</button>';
}
function tarotDeckHtml() {
  return '<h2 style="margin:14px 0 8px">牌库 <em>22 张大阿卡纳 · 只读</em>'
    + '<span class="hint" style="margin:0 0 0 10px;text-transform:none;letter-spacing:0">'
    + '点一张：正位 ｜ 逆位并排 + 牌义</span></h2>'
    + '<div class="tarot-grid">' + tarotDeckList().map(tarotTileHtml).join('') + '</div>'
    + '<div class="hint" style="margin:8px 0 0">'
    + (TAROT_IMG_OK ? '牌面图：正位发原图、逆位发预生成的 180° 版（assets/tarot/ 共 44 张 jpg）。'
                    : esc(tarotNoRouteTip()))
    + '</div>';
}
/* 这一块的数据缺口说明：**缺什么、怎么补**都写清楚（用户问的就是"为什么看不到图"）。 */
function tarotNoteHtml(t) {
  /* 只在**真的没有牌面明细**时才提示缺什么 —— 2026-10-04：牌面已落盘，老文案会造成
     「一边显示牌名 + 缩略图、一边说没有落盘」的自相矛盾（用户可见）。 */
  var note = (t && t.note) || '';
  var needCard = !(t && t.has_card);
  return '<div class="hint" style="margin:8px 0 0">' + (note ? (esc(note) + '　') : '')
    + (needCard
      ? ('要看到「抽到哪张 + 正逆位 + 牌面缩略图」，后端得把牌面一起落盘'
         + '（同一个 kv 键写成 JSON：date / name / en / reversed）—— 落盘后这一块自动出牌名与图，前端不用再改。')
      : '')
    + (TAROT_IMG_OK ? '' : ' 牌面图另需一条静态路由（见下）。') + '</div>';
}
/* ① 今天抽到的牌：**具体明细**（谁 / 抽到哪张 / 正逆位 / 牌面 / 什么时候）。
   数据 = /api/game/stats 里这个群的 tarot.items（按 kind='tarot' 过滤；运势那张卡看 fortune）。
   🔴 数据口径（2026-10-04 更新）：抽完 kv 覆写成 JSON（{date,name,en,reversed}）-> it.card 有值，
      页面出「牌名 + 正逆位 + 缩略图」；老值（纯日期）card=null，那两列如实写「未存档」，**绝不编**。
      -> kv 里**没有时刻**，所以「什么时候」只能给到天（单元格 title 里写明）。 */
function tarotTodayHtml(g) {
  var items = gameFunItems(g, 'tarot');
  var t = g.tarot || {};
  var head = '<h2 class="u-m0 u-mb2">今天抽到的牌 <em>' + esc(g.label || g.group_id)
    + (t.date ? (' · ' + esc(t.date)) : '') + '</em>'
    + '<span class="badge ' + (items.length ? 'ok' : 'off') + ' mini">'
    + (items.length ? (fmt(items.length) + ' 条明细') : '暂无明细') + '</span></h2>';
  if (!items.length) {
    return head + '<div class="empty">今天还没人抽塔罗（群里发「@' + esc(S.triggerName || '机器人') + ' 抽张塔罗」就能抽）</div>'
      + tarotNoteHtml(t);
  }
  var html = head + '<div class="table-wrap"><table><thead><tr><th>谁</th><th>抽到哪张</th>'
    + '<th>正 / 逆位</th><th>牌面</th><th>什么时候</th></tr></thead><tbody>';
  items.forEach(function (it) {
    var c = it.card;
    /* 🔴 2026-10-04 用户：这一列**只留中文**（英文名从表格里去掉，挪进 title —— 信息不丢，版面干净）。 */
    var name = c ? ('<b title="' + esc(c.name + (c.en ? (' · ' + c.en) : '')) + '">' + esc(c.name) + '</b>')
      : '<span class="u-dim" title="kv 里只存了日期，牌面没有落盘">未存档</span>';
    var face = c ? ('<span class="badge ' + (c.reversed ? 'warn' : 'ok') + ' mini">'
                    + (c.reversed ? '逆位' : '正位') + '</span>')
      : '<span class="u-dim" title="kv 里只存了日期，正逆位没有落盘">—</span>';
    var pic = c ? tarotFaceHtml(c, c.reversed ? 'rev' : 'up', 'thumb')
      : '<span class="tarot-noimg" title="牌面没有落盘，取不到图（见下面的说明）">无图</span>';
    html += '<tr><td>' + esc(it.speaker) + '</td><td>' + name + '</td><td>' + face + '</td><td class="tc-img">' + pic
      + '</td><td class="mono" title="kv 只存到天（fun:tarot:群ID:人 = YYYY-MM-DD），没有时刻">'
      + esc(it.date || '') + '</td></tr>';
  });
  return html + '</tbody></table></div>' + tarotNoteHtml(t);
}
/* 塔罗卡 = ① 今天抽到的牌（明细） + ② 牌库（22 张）。
   ⚠️ 明细表必须是这个卡里**第一张表**（回归按 .fcard table tbody tr 取第一行读"谁"）。 */
function gameTarotHtml(g) {
  return tarotTodayHtml(g) + tarotDeckHtml();
}
/* 弹窗里的一栏：正位 / 逆位各一栏（图 + 关键词 + 牌义）。 */
function tarotFacePanelHtml(c, face) {
  var f = (face === 'rev') ? c.rev : c.up;
  var kws = (f.kw || []).map(function (k) { return '<span>' + esc(k) + '</span>'; }).join('');
  return '<div class="tarot-face" data-face="' + face + '">'
    + '<h4>' + esc(tarotFaceLabel(face)) + '<em class="tfen">'
    + esc(c.en + (face === 'rev' ? ' · Reversed' : '')) + '</em></h4>'
    + '<div class="tarot-fimg">' + tarotFaceHtml(c, face, 'face') + '</div>'
    + '<div class="kw">' + kws + '</div>'
    + '<div class="mn">' + esc(f.mn) + '</div>'
    + '</div>';
}
/* 点一张牌：**正位 ｜ 逆位并排**（用户最容易困惑的就是这一对）+ 牌义。只读，不写任何接口。 */
function tarotCardOpen(id) {
  var c = tarotCardById(id);
  if (!c) { return; }
  var title = $('#tarotModalTitle'), body = $('#tarotModalBody'), hint = $('#tarotModalHint');
  if (title) {
    patchHtml(title, '第 ' + fmt(c.id) + ' 张 · ' + esc(c.name)
      + ' <span style="font-weight:400;color:var(--dim)">' + esc(c.en) + '</span>')
;
  }
  if (body) {
    patchHtml(body, '<div class="tarot-faces">' + tarotFacePanelHtml(c, 'up')
      + tarotFacePanelHtml(c, 'rev') + '</div>'
      + '<div class="hint u-m0">塔罗的牌义<b>分正位和逆位两套</b>：群里抽到逆位时发的是'
      + '预生成的 180° 版牌面、解读用逆位那一套 —— 所以这里两张排在一起给你对着看。'
      + '牌义与 features/tarot/cards.py 一字不差（只读镜像，改牌义要两边一起改）。</div>')


;
  }
  if (hint) {
    hint.textContent = TAROT_IMG_OK ? '牌面：assets/tarot/（固定资产，只读展示）' : tarotNoRouteTip();
  }
  openModal('tarotModal');
}
function tarotCardClose() {
  if ($('#tarotModal')) { closeModal('tarotModal'); }
}
/* 运势卡：今天谁看了运势（运势不落牌面 —— 后端只存日期，页面不许编）。 */
function gameFortuneHtml(g) {
  var items = gameFunItems(g, 'fortune');
  if (!items.length) {
    return '<div class="empty">今天还没人看运势（群里发「@' + esc(S.triggerName || '机器人') + ' 今日运势」）</div>';
  }
  var html = '<div class="table-wrap"><table><thead><tr><th>谁</th><th>看了什么</th>'
    + '<th>日期</th></tr></thead><tbody>';
  items.forEach(function (it) {
    html += '<tr><td>' + esc(it.speaker) + '</td><td>' + esc(it.kind_label || it.kind)
      + '</td><td class="mono">' + esc(it.date || '') + '</td></tr>';
  });
  return html + '</tbody></table></div>';
}
/* 签到卡：连续天数排行（今天签了几个人的数字在标题栏的关键数字上）。 */
function gameCheckinHtml(g) {
  var c = g.checkin || {};
  var items = c.items || [];
  if (!items.length) { return '<div class="empty">还没有人签过到（群里发「@' + esc(S.triggerName || '机器人') + ' 签到」）</div>'; }
  var html = '<div class="hint u-m0 u-mb2">连续天数排行 · 共 ' + fmt(items.length)
    + ' 人签过</div><div class="table-wrap"><table><thead><tr><th>#</th><th>谁</th><th>连续天数</th>'
    + '<th>今天签了吗</th><th>上次签到</th></tr></thead><tbody>';
  items.forEach(function (it) {
    var ago = it.checked_today ? '<span class="badge ok">今天签了</span>'
      : '<span class="badge off">' + (it.days_ago >= 0 ? fmt(it.days_ago) + ' 天前' : '—') + '</span>';
    html += '<tr><td>' + fmt(it.rank) + '</td><td>' + esc(it.speaker) + '</td>'
      + '<td>' + (it.streak ? '🔥 ' + fmt(it.streak) + ' 天' : '0 天') + '</td>'
      + '<td>' + ago + '</td><td class="mono">' + esc(it.last || '—') + '</td></tr>';
  });
  return html + '</tbody></table></div>';
}
/* 掷骰子卡：信息最少（骰子不落盘 —— 没有牌面 / 排行），所以是**最小一块**，只给次数与说法。 */
function gameDiceHtml(g) {
  var u = g.usage || {};
  return '<div class="hint u-m0 u-mb2">d20 / 3d6 之类的骰子（纯本地随机，不花 AI）：'
    + '群里发「@' + esc(S.triggerName || '机器人') + ' 骰个 d20」就出结果。骰子不落盘，所以这里只有次数，没有牌面 / 排行。</div>'
    + '<div class="fnum2">今天 <b>' + fmt((u.today || {}).dice || 0) + '</b> 次　·　近 '
    + fmt(u.week_days || 7) + ' 天 <b>' + fmt((u.week || {}).dice || 0) + '</b> 次</div>';
}

function setGameSwitch(key, on) {
  if (!key || GAME.busy[key]) { return; }
  var gid = GAME.sel;
  if (!gid) { toast('先选一个群：这排开关是跟着群走的', 'bad'); renderGameFeatures(); return; }
  var f = gameFeatView();
  if (f && f.group_on === false) {
    toast('这个群整体关着，先在左边打开', 'bad');
    renderGameFeatures();          // 把勾拉回状态里的值
    return;
  }
  var item = null;
  gameSwitchList().forEach(function (s) { if (s.key === key) { item = s; } });
  var label = item ? item.label : key;
  var who = gameFeatWho() || gid;
  GAME.busy[key] = 1;
  send('POST', '/api/game/features', { group_id: gid, key: key, on: !!on }).then(function (res) {
    delete GAME.busy[key];
    if (res && res.switches) { GAME.features = res; GAME.featFor = gid; }
    afterWrite(on ? ('已为「' + who + '」开启「' + label + '」')
                  : ('已为「' + who + '」关闭「' + label + '」—— 群里那句命令会落回 AI'));
  }).catch(function (e) {
    delete GAME.busy[key];
    toast('开关没改成功：' + e.message, 'bad');
    renderGameFeatures();
  });
}
/* 拉**选中那个群**的功能开关（kv 的 feat:per）—— 「功能开关跟随群」的数据入口。
   🔴 迟到的响应不许串群：回来时选中的群已经不是它了 -> 整份丢掉（GAME.featFor 钉住归属）。 */
function loadGameFeatures(gid) {
  var url = '/api/game/features' + (gid ? ('?group_id=' + encodeURIComponent(gid)) : '');
  return get(url).then(function (d) {
    if (!d || (gid && GAME.sel !== gid)) { return; }     // 作废：别把别的群的开关画到这一排上
    GAME.featErr = null;                                /* 读到了 -> 清掉上一次的失败提示 */
    GAME.features = d;
    GAME.featFor = gid || '';
    renderGameFeatures();
    renderGameUsage();
    renderGameGroupDetail();   // 功能**卡片**标题栏的状态也读这份（同一状态源 -> 一起重画）
  }, function (e) {
    /* 🔴 2026-12-06（审计 A24）：**失败也要说出来**。原来这里是 `function () { return; }` ——
       GAME.features 永远是 null，于是 renderGameFeatures 一直画「加载中…」，转到天荒地老；
       用户既不知道是失败了，也没有重试入口（只能刷整页）。
       ⚠️ 只在**归属对得上**的时候才记：切群途中回来的失败不许画到别的群那一排上。 */
    if (gid && GAME.sel !== gid) { return; }
    if ((gid || '') !== (GAME.featFor || '')) { return; }
    GAME.featErr = (e && e.message) || String(e || '') || '后端没响应';
    renderGameFeatures();
  });
}
/* 页面一加载就 ping 一次开关接口：后端会在依赖层把 data/features.json 里的开关合并进配置
   （机器人重启后，靠这一次调用把上次关掉的功能带回来）。失败静默 —— 不影响页面别的部分。
   ⚠️ 这里**不带 group_id** = 拉的是**全局兜底**那一份（GAME.featGlobal）；选中群的那份由
      loadGameFeatures(gid) 拉 —— 功能开关跟着群走，入口就是它。 */
function warmGameSwitches() {
  get('/api/game/features').then(function (d) {
    if (d && d.switches) { GAME.featGlobal = d; }
    if (!GAME.sel && GAME.featFor === '') { GAME.features = GAME.featGlobal; }
    renderGameFeatures();
    renderGameUsage();
    renderGameGroupDetail();   // 同上：卡片标题栏的开关状态跟着这份一起重画
  }).catch(function (e) {
    /* 审计 A24（同一个病）：这次拉的是**全局兜底**那份。一个群都没选中时它也失败 ->
       这排就会永远停在「加载中…」。有选中群时由 loadGameFeatures 自己报，不在这里抢着说。 */
    if (GAME.sel) { return; }
    GAME.featErr = (e && e.message) || '后端没响应';
    renderGameFeatures();
  });
}
/* ------------------------------------------------------------------ 按群看（左列表 + 右明细）
   🔴 GAME.sel = 当前选中哪个群（**唯一状态源**）；GAME.groups = 按群开关接口的返回。
      排序口径：① 有进行中的局 ② 有数据 ③ 其它（同类按群名）。
   ⚠️ 左右两块都是**整块重绘**：里面没有行内编辑 / 输入框，重绘不会吞掉用户正在做的事
      （「点开看牌序」的展开状态在 GAME.open 里，重绘后照样是展开的）。 */
function gameSortedGroups() {
  var list = (((GAME.stats || {}).groups) || []).slice();

  if (GAME.orderFrozen && GAME.order && GAME.order.length) {
    /* 已经冻结过顺序：按记住的顺序输出（新增的群追加在末尾，消失的群自动跳过）。 */
    var byId = {};
    list.forEach(function (g) { byId[g.group_id] = g; });
    var out = [];
    GAME.order.forEach(function (gid) { if (byId[gid]) { out.push(byId[gid]); delete byId[gid]; } });
    list.forEach(function (g) { if (byId[g.group_id]) { out.push(g); } });
    return gameMainFirst(out);
  }
  function rank(g) {
    if (g.current && g.current.status === 'playing') { return 0; }
    return g.has_data ? 1 : 2;
  }
  list.sort(function (a, b) {
    var d = rank(a) - rank(b);
    if (d) { return d; }
    return String(a.label || a.group_id).localeCompare(String(b.label || b.group_id), 'zh');
  });

  var main = null, rest = [];
  list.forEach(function (g) {
    if (g.is_main && !main) { main = g; } else { rest.push(g); }
  });
  if (main) { rest.unshift(main); }
  /* 记住这次定下来的顺序（主群已在第一位）。 */
  GAME.order = rest.map(function (g) { return g.group_id; });
  GAME.orderFrozen = true;
  return rest;
}
/* 主群置顶（抽出来给「冻结顺序」那条路径复用）。 */
function gameMainFirst(list) {
  var main = null, rest = [];
  list.forEach(function (g) {
    if (g.is_main && !main) { main = g; } else { rest.push(g); }
  });
  if (main) { rest.unshift(main); }
  return rest;
}
/* 选中哪个群：合法就留着；不合法（第一次进来 / 群被删了）就落到排序后的第一个 —— 写回 GAME.sel。 */
function gameSelected() {
  var list = gameSortedGroups();
  if (!list.length) { GAME.sel = ''; return null; }
  var hit = null;
  list.forEach(function (g) { if (g.group_id === GAME.sel) { hit = g; } });
  if (!hit) { GAME.sel = list[0].group_id; hit = list[0]; }
  return hit;
}
function gameGroupBadges(g) {
  var out = [];
  if (g.current && g.current.status === 'playing') {
    out.push('<span class="badge s">进行中 ' + fmt(1) + ' 局</span>');
  }
  if (g.today && g.today.is_today && g.today.games) {
    out.push('<span class="badge ok">今日 ' + fmt(g.today.games) + ' 局</span>');
  }
  if (!out.length) {
    out.push('<span class="badge off">' + (g.has_data ? '今天还没开局' : '还没有牌局') + '</span>');
  }
  return out.join(' ');
}
/* 一个群在当前「按群策略」里是不是开着（状态源 = GAME.groups，接口返回的那份）。
   GAME.groups 有三种状态：null = 还没拉到；false = 接口当前不可用（后端进程是旧代码）；对象 = 正常。
   ⚠️ 返回 null 表示「不知道」—— 那种情况画一个**禁用的开关**，别瞎猜成「关」。 */
function gameGroupOn(gid) {
  var d = GAME.groups;
  if (!d || !d.groups) { return null; }
  var hit = null;
  d.groups.forEach(function (g) { if (g.group_id === gid) { hit = !!g.on; } });
  return hit;
}
/* 一行 = 群名 + 徽标 + **右侧的按群开关**（用户点名要的：开关直接放左边群卡片的右边）。
   ⚠️ 行是 div[role=button] 不是 <button>：button 里嵌 <label class=switch> 是非法嵌套，
      浏览器会把点击事件搞乱（点开关变成点整行）。 */
function gameGroupRowHtml(g) {
  var on = g.group_id === GAME.sel;
  var sw = gameGroupOn(g.group_id);
  var tip = sw === null
    ? (GAME.groups === false
       ? '这个开关现在读不到（后端进程还是旧代码，要重启一次才有 /api/game/groups）'
       : '这个群还没出现在按群配置里 —— 刷新一下（接口每次都会把它带上）')
    : (sw ? '点击：这个群不能再玩（群里那句命令落回 AI）' : '点击：这个群可以玩');
  /* 群名是主信息（不能缩写成别的说法），列表格子只有 170~286px —— 交给 CSS 的 ellipsis
     截，全文 + 群 ID 放 title（悬停看得到）。⚠️ 前提是 .game-grow 的网格列是 minmax(0,1fr)：
     写成 1fr 时 min-content 会把行撑宽、左边整个列表横向滚，ellipsis 反而永远不生效。 */
  var name = g.label || g.group_id;
  return '<div class="game-grow' + (on ? ' active' : '') + '" data-game-pick="' + esc(g.group_id) + '"'
    + ' role="button" tabindex="0"' + (on ? ' aria-current="true"' : '') + '>'
    + '<span class="gmain"><span class="gn" title="' + esc(name + (g.is_main ? '（主群）' : '')
    + '　' + g.group_id) + '">' + esc(name)
    + (g.is_main ? ' · 主群' : '') + '</span>'
    + '<span class="gb">' + gameGroupBadges(g) + '</span></span>'
    + '<label class="switch" title="' + esc(tip) + '">'
    + '<input type="checkbox" data-game-gon="' + esc(g.group_id) + '"' + (sw ? ' checked' : '')
    + (sw === null ? ' disabled' : '')
    + ' aria-label="' + esc((g.label || g.group_id) + '：可以玩') + '"><span class="slider"></span></label>'
    + '</div>';
}
function renderGameGroupList() {
  var box = $('#gameGroupList');
  if (!box) { return; }
  var list = gameSortedGroups();
  if (!list.length) { patchHtml(box, '<div class="empty">配置里还没有群</div>'); return; }
  patchHtml(box, list.map(gameGroupRowHtml).join(''));
}

function gameHeaderShowBj() {
  return (GAME.card || '') === 'blackjack';
}
function gameHeaderBjHtml(g) {
  var cur = g.current;
  var wk = (g.week && g.week.week)
    ? ('战绩周 ' + esc(g.week.week) + (g.week.is_current ? '' : '（不是本周，下一局会自动重置）'))
    : '还没有本周战绩';
  return bjStatusBadge(cur)
    + '<span class="hint u-m0 u-ml-auto">' + wk + ' · 共 ' + fmt(g.hist_count)
    + ' 局（最多留 ' + fmt(g.hist_limit || 20) + '）</span>'
    + (cur ? '<button class="danger mini" data-game-reset="' + esc(g.group_id) + '" data-game-label="'
             + esc(g.label || g.group_id) + '">清空当前局</button>' : '');
}
function gameGroupHeaderHtml(g) {
  return '<div class="g-dhead">'
    + '<h3 class="u-m0">' + esc(g.label || g.group_id)
    + (g.is_main ? ' <span class="badge mini">主群</span>' : '') + '</h3>'
    + (gameHeaderShowBj() ? gameHeaderBjHtml(g) : '')
    + '</div>';
}
function gameGroupDetailHtml(g) {

  var id = gameCardTab(g);        // 先写状态（GAME.card 归一化 + 默认规则），再渲染
  var html = gameGroupHeaderHtml(g) + gameSubtabsHtml(g, id);
  if (id === 'usage') {
    /* 「使用次数」**横跨所有功能**，所以它不是功能卡、**不上任何识别色** —— 单独一块（虚线框）。 */
    return html + '<div class="game-xuse">' + gameGroupUsageHtml(g) + '</div>';
  }
  return html + gameCardHtml(gameCard(id), gameCardToday(g, id), GAME_UNITS[id] || '', gameCardBody(g, id));
}
function renderGameGroupDetail() {
  var list = gameSortedGroups();
  var g = gameSelected();                       // 顺手把 GAME.sel 归一化（数据变了 -> 选中的群可能没了）
  var hint = $('#gameSelHint');
  if (hint) {
    hint.textContent = list.length
      ? ('正在看：' + (g ? (g.label || g.group_id) : '') + ' · 共 ' + fmt(list.length) + ' 个群') : '';
  }
  var box = $('#gameGroupDetail');
  if (!box) { return; }
  if (!g) { patchHtml(box, '<div class="empty">配置里还没有群</div>'); return; }
  patchHtml(box, gameGroupDetailHtml(g));
  gameSyncHash();     // 选中的子标签也带在 URL 上（刷新 / 后退回来还在同一张卡）
}
/* ------------------------------------------------------------------ 按群开关的那两个**全局**控件
   「以后新加的群默认」+ 口径（白名单 / 黑名单）—— 原来是一大张「哪些群可以玩」的长卡（每个群一行），
   现在每群的开关并进了左边的群列表，这里只剩顶部一行小控件。
   🔴 头部骨架写在 index.html 里（静态），这里只把状态**同步**进去：
      ① 不整块重绘 —— 重绘会把用户刚点下去的那个开关换成新节点，吞掉点击；
      ② 状态只读 GAME.groups（接口返回），DOM 不是状态源（POST 失败时靠这里把勾拉回来）。 */
var GAME_MODE_FALLBACK = [{ key: 'allowlist', label: '白名单', desc: '只有「可以玩」的群能玩' },
                          { key: 'denylist', label: '黑名单', desc: '除「不能玩」的群之外都能玩' }];
function renderGameGroupPolicy() {
  var em = $('#gameGroupState');
  var box = $('#gameGroupPolicy');
  var mh = $('#gameGroupModeHint');
  /* GAME.groups 有三种状态：null = 还没拉到；false = 这个接口当前不可用（后端进程还是旧代码，
     重启后才有 /api/game/groups）；对象 = 正常。别把「读不到」画成「配置里没有群」。 */
  var dead = GAME.groups === false;
  var d = GAME.groups || {};
  var list = d.groups || [];
  if (box) { box.classList.toggle('off', dead); }
  if (em) {
    em.textContent = dead ? '按群开关读不到（后端要重启一次）'
      : (!GAME.groups ? '加载中…'
         : (list.length
            ? (fmt(d.on) + '/' + fmt(d.total) + ' 个群可以玩'
               + (d.from_kv ? '' : '（还是默认值，改一次才写进 kv）'))
            : ''));
  }
  var nd = box ? box.querySelector('input[data-game-nd]') : null;
  if (nd) {
    nd.checked = !!d.new_default && !dead;      // 状态 -> 显示（失败 / 读不到时都被这里拉回来）
    nd.disabled = dead;
  }
  var modes = (d.modes && d.modes.length) ? d.modes : (dead ? GAME_MODE_FALLBACK : []);
  var mb = $('#gameModes');
  if (mb) {
    patchHtml(mb, (modes.map(function (m) {
      return '<button class="range-btn' + (m.key === d.mode ? ' active' : '') + '" data-game-mode="'
        + esc(m.key) + '" title="' + esc(m.desc) + '"' + (dead ? ' disabled' : '')
        + '>' + esc(m.label) + '</button>';
    }).join('')))


;
  }
  if (mh) {
    var hit = null;
    modes.forEach(function (x) { if (x.key === d.mode) { hit = x; } });
    mh.title = dead
      ? '读不到按群开关（后端进程还是旧代码，重启后才有 /api/game/groups）。'
        + '重启之前，群里照旧按「总开关 + 功能开关」走。'
      : ((hit ? ('当前口径 —— ' + hit.label + '：' + hit.desc + '。') : '')
         + '「以后新加的群默认」现在是 ' + (d.new_default ? '开' : '关') + '。'
         + '按群配置只存在 kv 的 feat:groups 一个键里（不写 config.yaml、也没有写死的名单），'
         + '关掉的群玩法命令直接落回普通 AI 回复；改完最多 5 秒在群里生效，不用重启。');
  }
}
/* 🔴 按群开关的写操作：POST 之后走 afterWrite（清缓存 + 重拉本 tab 的数据源）。
   ⚠️ 失败时按 GAME.groups 重画 —— 复选框不能停在用户点的那一格（DOM 不是状态源）。 */
function gameGroupLabel(gid) {
  var label = gid;
  (((GAME.groups || {}).groups) || []).forEach(function (g) { if (g.group_id === gid) { label = g.label || gid; } });
  return label;
}
function setGameGroupOn(gid, on) {
  if (!gid || GAME.pbusy[gid]) { return; }
  var label = gameGroupLabel(gid);
  GAME.pbusy[gid] = 1;
  send('POST', '/api/game/groups', { group_id: gid, on: !!on }).then(function (res) {
    delete GAME.pbusy[gid];
    if (res && res.groups) { GAME.groups = res; }
    afterWrite(on ? ('「' + label + '」可以玩了') : ('「' + label + '」不能再玩（群里那句命令落回 AI）'));
  }).catch(function (e) {
    delete GAME.pbusy[gid];
    toast('按群开关没改成功：' + e.message, 'bad');
    renderGameGroupList();          // 开关在左列表里 —— 失败就按状态重画（别停在用户点的那一格）
    renderGameGroupPolicy();
  });
}
function setGameNewDefault(on) {
  if (GAME.pbusy.__nd__) { return; }
  GAME.pbusy.__nd__ = 1;
  send('POST', '/api/game/groups', { new_default: !!on }).then(function (res) {
    delete GAME.pbusy.__nd__;
    if (res && res.groups) { GAME.groups = res; }
    afterWrite(on ? '以后新加的群默认可以玩' : '以后新加的群默认先关着（想开就在这里点一下）');
  }).catch(function (e) {
    delete GAME.pbusy.__nd__;
    toast('「以后新加的群默认」没改成功：' + e.message, 'bad');
    renderGameGroupPolicy();        // 头部是静态骨架，这里只把勾同步回状态里的那个值
  });
}
function setGameMode(mode) {
  if (!mode || GAME.pbusy.__mode__) { return; }
  GAME.pbusy.__mode__ = 1;
  send('POST', '/api/game/groups', { mode: mode }).then(function (res) {
    delete GAME.pbusy.__mode__;
    if (res && res.groups) { GAME.groups = res; }
    afterWrite('口径已切换（最多 5 秒在群里生效）');
  }).catch(function (e) {
    delete GAME.pbusy.__mode__;
    toast('口径没切成功：' + e.message, 'bad');
    renderGameGroupPolicy();
  });
}
function gamePick(gid) {
  if (!gid || gid === GAME.sel) { return; }
  GAME.sel = gid;                               // 先写状态，再重绘（DOM 不是状态源）
  /* 🔴 功能开关**也跟着群走**：先把上一个群那份清掉、把归属（GAME.featFor）换成新群，
     重绘时这排画「加载中」—— 绝不让上一个群的开关停在这一排上（这就是"状态两个源"的坑）。 */
  GAME.features = null;
  GAME.featErr = null;                          // 上个群的“读取失败”绝不许跟到这个群（审计 A24）
  GAME.featFor = gid;
  renderGame();
  loadGameFeatures(gid);                        // 拉这个群的开关（回来自己重绘）
  var g = null;
  gameSortedGroups().forEach(function (x) { if (x.group_id === gid) { g = x; } });
  if (g && (g.hist_count || 0) > 0 && !GAME.hist[gid]) {
    loadGameHist(gid).then(renderGameGroupDetail);   // 最近对局按需拉（只拉选中的那个群）
  }
}
function renderGame() {
  var d = GAME.stats || {};
  var t = d.totals || {};
  /* 顶部几块都从同一份 stats 画 —— 别在别处再存一份状态。
     ⚠️ stats 里的 features 是**全局兜底**视角（不带 group_id）：它只能进 GAME.featGlobal，
        **绝不覆盖 GAME.features** —— 否则每 20 秒轮询一次就把"选中群的那份"冲掉了，
        功能开关跟着群走这件事会静默失效（状态两个源）。 */
  if (d.features) {
    GAME.featGlobal = d.features;
    if (!GAME.sel && GAME.featFor === '') { GAME.features = d.features; }
  }

  function safe(name, fn, boxSel) {
    try { fn(); } catch (e) {
      console.error('群内玩法 · ' + name + ' 渲染失败：', e);
      var box = boxSel ? $(boxSel) : null;
      if (box) {
        patchHtml(box, '<div class="empty">' + esc(name) + '渲染失败：'
          + esc((e && e.message) || e) + '<br><span class="hint u-mt1 u-mb0">'
          + '（只这一块坏了，别的块照常）</span></div>')

;
      }
    }
  }
  safe('功能开关', renderGameFeatures, '#gameSwitches');
  safe('使用次数', renderGameUsage, '#gameUsage');
  safe('按群设置', renderGameGroupPolicy, '#gameGroupState');
  /* 顶部 KPI：**一行小数字**（原来是 4 张大卡 —— 用户点名「布局不好、信息密度低」）。
     数字照旧从同一份 stats 画；解释性文案（「每个群只留最近 20 局」那几句）挪进 title。 */
  function kpi(el, num, label, tip) {
    if (!el) { return; }
    patchHtml(el, esc(label) + ' <b>' + esc(num) + '</b>');
    el.title = tip;
  }
  safe('顶部数字', function () {
    kpi($('#g-rounds'), fmt(t.rounds) + ' 局', '总局数',
        '每个群只留最近 ' + fmt(d.hist_limit || 20) + ' 局');
    kpi($('#g-week'), fmt(t.week_rounds) + ' 局', '本周',
        t.week_rounds ? '本周已结算的局（按人合计）' : '本周还没有结算的局');
    kpi($('#g-active'), fmt(t.active) + ' 局', '进行中',
        t.active ? '正在等群友要牌 / 停牌' : '现在没有进行中的局');
    kpi($('#g-groups'), fmt(t.groups_with_data) + '/' + fmt(t.groups), '群有数据',
        t.players ? ('累计玩家 ' + fmt(t.players) + ' 人') : '还没有人玩过');
    var upd = $('#gameUpdated');
    if (upd) { upd.textContent = '更新于 ' + fmtClock(Date.now() / 1000); }
  }, '#gameKpi');
  safe('选中归一化', function () { gameSelected(); });   // 归一化选中，左列表高亮才跟右边一致
  safe('群列表', renderGameGroupList, '#gameGroupList');
  safe('群明细', renderGameGroupDetail, '#gameGroupDetail');
}
function loadGameHist(gid) {
  var lim = ((GAME.stats || {}).hist_limit) || 20;
  /* ⚠️ 失败要**留着原因**（h.error）：以前把失败也写成 {items: []}，页面上和"这个群没打过牌"
     长得一模一样 —— 用户会以为历史丢了。现在那一块自己显示失败原因。 */
  return get('/api/game/history?group_id=' + encodeURIComponent(gid) + '&limit=' + lim)
    .then(function (h) { GAME.hist[gid] = h || { items: [] }; },
          function (e) { GAME.hist[gid] = { items: [], error: (e && e.message) || '读不到' }; });
}
/* 拉一次总览 + 按群开关 + **选中那个群**的最近对局（都是本地 kv 读，群不多）；
   结果在本地渲染 —— 切 tab 回来不会重拉（60 秒 TTL），点刷新 / 写操作后重拉。 */
function loadGame() {
  return Promise.all([
    get('/api/game/stats?_=' + Date.now()),
    get('/api/game/groups?_=' + Date.now()).then(function (d) { return d; }, function () { return false; })
  ]).then(function (rs) {
    GAME.stats = rs[0] || {};
    GAME.groups = rs[1] || false;               // false = 这个接口当前不可用（后端进程要重启）
    GAME.at = Date.now();
    GAME.hist = {};                                  // 只留当前选中那个群的对局（省请求）
    var sel = gameSelected();
    /* 🔴 功能开关跟着**选中**的群走：先清掉上一份、把归属换成新选中群，再拉那一份。
       没有群 -> 归属留空，停在全局兜底那份（GAME.featGlobal）。 */
    GAME.features = null;
    GAME.featErr = null;                        // 重拉 -> 先清掉上一轮的失败态（审计 A24）
    GAME.featFor = sel ? sel.group_id : '';
    var jobs = [];
    if (sel) {
      jobs.push(loadGameFeatures(sel.group_id));
      if ((sel.hist_count || 0) > 0) { jobs.push(loadGameHist(sel.group_id)); }
    }
    return Promise.all(jobs);
  }).then(renderGame).catch(function (e) {
    var box = $('#gameGroupDetail');
    if (box) { patchHtml(box, '<div class="empty">读取群内玩法数据失败：' + esc(e.message) + '</div>'); }
    var list = $('#gameGroupList');
    if (list) { patchHtml(list, '<div class="empty">读取失败</div>'); }
    var upd = $('#gameUpdated');
    if (upd) { upd.textContent = '读取失败'; }
  });
}
function gameTick() {
  /* 只在「群内玩法」tab 可见时被顶部那个 5 秒轮询调用；这里 20 秒节流（牌局不需要 5 秒级刷新）。 */
  if (Date.now() - (GAME.at || 0) < 20000) { return; }
  loadGame();
}
/* 清空当前局：**必须二次确认**，而且弹窗里就写明只清 bj:g（用户最怕的是战绩被一起删掉）。 */
function resetGame(gid, label) {
  if (!gid) { return; }
  confirmDialog({
    title: '清空「' + (label || gid) + '」的当前牌局？',
    body: '只清空<b>当前这一局</b>的状态（kv 键 <b>bj:g</b>，用空值墓碑法 —— kv 没有删除接口）。<br>'
      + '<b>不会动</b>本周战绩 <b>bj:w</b>、最近对局 <b>bj:hist</b>、当天开局次数 <b>bj:d</b>。<br>'
      + '清空后这个群可以重新开局。',
    okText: '清空当前局', danger: true
  }).then(function (ok) {
    if (!ok) { return; }
    return send('POST', '/api/game/reset', { group_id: gid }).then(function (res) {
      /* 🔴 写操作统一收口：afterWrite() 清缓存 + 按 activeDataSources() 刷新
         （本 tab 已经登记进 DATA_SOURCES -> 它会顺带重拉群内玩法的数据；别自己再调 loadGame）。 */
      if (res && res.cleared) {
        afterWrite('已清空当前牌局（战绩 / 历史没动）');
      } else {
        toast('这个群当前没有牌局，什么都没改', 'bad');
        afterWrite();
      }
    }).catch(function (e) { toast('清空失败：' + e.message, 'bad'); });
  });
}
function gameToggleRow(key) {
  if (GAME.open[key]) { delete GAME.open[key]; } else { GAME.open[key] = 1; }
  renderGameGroupDetail();
}
function initGameTab() {
  var rf = $('#gameRefresh');
  if (rf) {
    rf.addEventListener('click', function () {
      loadGame().then(function () { toast('已刷新：' + fmtClock(Date.now() / 1000)); });
    });
  }
  /* 左列表（列表每次重绘 -> 一律事件委托）：
     ① 点行 = 选中该群（右边看它的明细）；
     ② 点行右侧的开关 = **只切开关**，绝不顺带选中 —— 先在 closest 里把开关那一支挡掉
        （点击目标可能是 label / input / .slider，三种都要挡住，事件冒泡不能漏）；
     ③ 键盘：行是 div[role=button]，回车 / 空格也能选中（焦点在开关上时不抢）。 */
  var gl = $('#gameGroupList');
  if (gl) {
    gl.addEventListener('click', function (e) {
      var t = e.target;
      if (!t || !t.closest) { return; }
      if (t.closest('label.switch, [data-game-gon]')) { return; }   // 🔴 开关自己处理，别冒泡成「选中」
      var b = t.closest('[data-game-pick]');
      if (b) { gamePick(b.getAttribute('data-game-pick')); }
    });
    gl.addEventListener('change', function (e) {
      var t = e.target;
      var gid = (t && t.getAttribute) ? t.getAttribute('data-game-gon') : '';
      if (gid) { setGameGroupOn(gid, !!t.checked); }
    });
    gl.addEventListener('keydown', function (e) {
      if (e.key !== 'Enter' && e.key !== ' ') { return; }
      var t = e.target;
      if (!t || !t.closest || t.closest('label.switch, [data-game-gon]')) { return; }
      var b = t.closest('[data-game-pick]');
      if (b) { e.preventDefault(); gamePick(b.getAttribute('data-game-pick')); }
    });
  }
  /* 右明细：**子标签**（点谁只看谁）+ 清空当前局 + 点开整副牌序（同样是委托） */
  var gd = $('#gameGroupDetail');
  if (gd) {
    gd.addEventListener('click', function (e) {
      var t = e.target;
      if (!t || !t.closest) { return; }
      var sb = t.closest('[data-subtab]');
      if (sb) { gamePickCard(sb.getAttribute('data-subtab')); return; }
      var rb = t.closest('[data-game-reset]');
      if (rb) {
        resetGame(rb.getAttribute('data-game-reset'), rb.getAttribute('data-game-label'));
        return;
      }
      /* 塔罗牌库：点一张 -> 正位 ｜ 逆位并排弹窗（只读；列表每次重绘 -> 同样走委托） */
      var tc = t.closest('[data-tarot-card]');
      if (tc) { tarotCardOpen(tc.getAttribute('data-tarot-card')); return; }
      var row = t.closest('[data-game-row]');
      if (row) { gameToggleRow(row.getAttribute('data-game-row')); }
    });
  }
  /* 塔罗牌面弹窗（只读）：× / 【关闭】/ 点遮罩都能关；ESC 走上面那条统一 Escape 处理。
     ⚠️ 必须走 openModal/closeModal（背景滚动锁 + 栈计数），别自己改 classList。 */
  if ($('#tarotModalClose')) { $('#tarotModalClose').addEventListener('click', tarotCardClose); }
  if ($('#tarotModalCancel')) { $('#tarotModalCancel').addEventListener('click', tarotCardClose); }
  if ($('#tarotModal')) {
    $('#tarotModal').addEventListener('click', function (e) {
      if (e.target === $('#tarotModal')) { tarotCardClose(); }
    });
  }
  /* 两个全局按群控件（「新群默认」+ 口径）：头部骨架是静态的，只在这里挂监听 */
  var gp = $('#gameGroupPolicy');
  if (gp) {
    gp.addEventListener('change', function (e) {
      var t = e.target;
      if (t && t.getAttribute && t.getAttribute('data-game-nd')) { setGameNewDefault(!!t.checked); }
    });
    gp.addEventListener('click', function (e) {
      var b = (e.target && e.target.closest) ? e.target.closest('[data-game-mode]') : null;
      if (b && !b.disabled) { setGameMode(b.getAttribute('data-game-mode')); }
    });
  }
  /* 使用次数：逐日表按需展开（展开没展开 = GAME.useOpen，DOM 不是状态源） */
  var ug = $('#gameUsage');
  if (ug) {
    ug.addEventListener('click', function (e) {
      var b = (e.target && e.target.closest) ? e.target.closest('[data-game-use-toggle]') : null;
      if (!b) { return; }
      GAME.useOpen = !GAME.useOpen;      // 先写状态，再重绘
      renderGameUsage();
    });
  }
  /* 功能开关：卡片每次重绘，所以用**事件委托**（change 会冒泡）。 */
  var sw = $('#gameSwitches');
  if (sw) {
    sw.addEventListener('change', function (e) {
      var t = e.target;
      var key = (t && t.getAttribute) ? t.getAttribute('data-game-switch') : '';
      if (key) { setGameSwitch(key, !!t.checked); }
    });
    /* 审计 A24：读取失败那句旁边那颗【点这里重试】。这排每次重绘都会换节点 -> 容器委托（只绑一次）。 */
    bindDelegated(sw, 'click', '[data-game-featretry]', function (ev, b) {
      GAME.featErr = null;
      GAME.features = null;                     // 回到“加载中…”，别让旧数据冒充新结果
      GAME.featFor = GAME.sel || '';
      renderGameFeatures();
      loadGameFeatures(GAME.sel || '');
    });
  }
  /* 首屏：URL 的第二段（#game/<子标签>）先写回状态 —— 刷新回来还在同一张卡。
     ⚠️ 用 BOOT_HASH 而不是 location.hash：switchTab 在文件前半段就把第二段写掉了（见 BOOT_HASH 那段）。 */
  if (gameApplyHash(BOOT_HASH)) { renderGameGroupDetail(); }
  /* 后退 / 前进 / 手改 URL：hash 是**输入**，写进 GAME.card 之后一切渲染只读状态。
     ⚠️ 另加这一条监听**不动**上面那条一级 tab 的（它的 n !== S.tab 防死循环照旧）。 */
  window.addEventListener('hashchange', function () {
    if (S.tab !== 'game') { return; }

    if (hashTab() !== 'game') { return; }
    if (gameApplyHash()) { renderGameGroupDetail(); return; }
    gameSyncHash();     // URL 是 #game 但掉了第二段（点了「群内玩法」这个导航）-> 用状态补回来
  });
  warmGameSwitches();
}
/* 2026-12-07（技术债 TD）：initGameTab() 的调用点搬进 boot.js（按加载顺序统一调用）。 */
