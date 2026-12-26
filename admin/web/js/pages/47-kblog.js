/* ==========================================================================
   pages/47-kblog.js —— 收录日志 + 收录日志详情
   来源：原 admin/web/app.js 第 5533-5721 行（共 189 行），按原文件顺序原样切出，逻辑零改动。
   加载顺序见 admin/web/index.html；经典 script（非 ES module / 无构建）。
   ⚠️ 文件头这条 'use strict' 是拆分为多文件后补的：原单文件的 directive 只作用于单个 script，
      拆开后每个文件各声明一次，才能保持与原来一致的严格模式（行为不变）。
   ========================================================================== */
'use strict';

/* ------------------------------------------------------------------ 收录日志（task-26）
   用户要的是"一双眼睛"：机器人背着他往知识库里写了什么。
   所以 actor='bot' 的行**必须一眼看出来**（左边彩色边 + 🤖 + 单独一张统计卡）。 */
var KL = { items: [], page: 1, size: 200, total: 0 };
var ACTOR_LABEL = { bot: '机器人自己学的', web: '网页操作', build_kb: '脚本·导入聊天记录',
                    digest: '脚本·成员摘要', memes: '脚本·抽象梗整理', unknown: '未知来源' };
var ACTION_LABEL = { add: '新增', update: '修改', delete: '删除', enable: '启用', disable: '停用' };

function klActClass(a) {
  return a === 'add' ? 'add' : (a === 'update' ? 'update' : (a === 'delete' ? 'delete' : 'toggle'));
}
function klDayLabel(ts) {
  var d = new Date(ts * 1000), now = new Date();
  var today = new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime();
  var day = new Date(d.getFullYear(), d.getMonth(), d.getDate()).getTime();
  var diff = Math.round((today - day) / 86400000);
  var md = ('0' + (d.getMonth() + 1)).slice(-2) + '-' + ('0' + d.getDate()).slice(-2);
  if (diff === 0) return '今天 ' + md;
  if (diff === 1) return '昨天 ' + md;
  return md;
}
function klTime(ts) {
  var d = new Date(ts * 1000);
  return ('0' + d.getHours()).slice(-2) + ':' + ('0' + d.getMinutes()).slice(-2);
}
function loadKbLog(reset) {
  if (reset) { KL.page = 1; KL.items = []; }
  /* 🔴 2026-12-06（审计 D-15）：翻页竞态。连点【加载更多】、或一边翻页一边改筛选时，
     两个请求会先后回来 —— 以前是**谁后到谁 concat**，于是同一页重复出现、或者中间那页被跳过。
     ⭐ 两道闸：① ticket 令牌（只有最新那次的响应能写 UI，旧的整份丢掉）；
                ② offset 用**已显示的条数**算（不是 (page-1)*size）—— 连点时两次的 offset 相同，
                   被令牌丢掉的那份也就不丢数据。page 仍然维护（= 已显示页数），只作展示口径。 */
  var tk = ticket('kblog');
  var offset = reset ? 0 : KL.items.length;
  var p = new URLSearchParams();
  if ($('#klDays').value) p.set('days', $('#klDays').value);
  if ($('#klAction').value) p.set('action', $('#klAction').value);
  if ($('#klActor').value) p.set('actor', $('#klActor').value);
  if ($('#klSource').value) p.set('source', $('#klSource').value);
  p.set('limit', String(KL.size));
  p.set('offset', String(offset));
  return get('/api/kb/log?' + p.toString()).then(function (d) {
    if (!ticketOk('kblog', tk)) { return; }        /* 迟到的旧响应：整份丢掉，绝不碰 UI */
    if (d.available === false) {
      patchHtml($('#klStats'), '');
      patchHtml($('#klTimeline'), '<div class="empty">' + esc(d.note || '日志暂时不可用') + '</div>');
      $('#klMeta').textContent = '';
      return;
    }
    KL.items = reset ? (d.items || []) : KL.items.concat(d.items || []);
    KL.total = d.total || 0;
    KL.page = Math.floor(KL.items.length / KL.size) + 1;   /* 派生值：已显示到第几页 */
    renderKbLogStats(d.stats);
    renderKbLogTimeline();
    $('#klMeta').textContent = '共 ' + fmt(KL.total) + ' 条记录，已显示 ' + fmt(KL.items.length) + ' 条';
  }).catch(function (e) {
    if (!ticketOk('kblog', tk)) { return; }        /* 旧请求失败也别把新列表擦掉 */
    patchHtml($('#klTimeline'), '<div class="empty">' + esc(e.message) + '</div>');
  });
}
function renderKbLogStats(st) {
  st = st || {};
  patchHtml($('#klStats'),
    '<div class="card"><div class="k">今天新增</div><div class="v">' + fmt(st.add || 0)
      + '</div><div class="s">今天进知识库的条目</div></div>'
    + '<div class="card"><div class="k">今天修改</div><div class="v">' + fmt(st.update || 0)
      + '</div><div class="s">另有启用/停用 ' + fmt((st.enable || 0) + (st.disable || 0)) + ' 次</div></div>'
    + '<div class="card' + (st.delete ? ' bad' : '') + '"><div class="k">今天删除</div><div class="v">' + fmt(st.delete || 0)
      + '</div><div class="s">删掉的都留了标题快照</div></div>'
    + '<div class="card u-pointer" id="klBotCard" title="点这里只看机器人自己学的那部分">'
      + '<div class="k">机器人自动学的</div><div class="v">' + fmt(st.bot_total || 0)
      + '</div><div class="s">今天 ' + fmt(st.bot || 0) + ' 条 · 点卡片复核</div></div>');
  /* 🔴 2026-12-06（审计 A01）：这张卡每次重绘都换节点（patchHtml 内容不变时甚至不换）——
     原来每次渲染都 addEventListener 一次，重复渲染后点一下会连发好几次请求。
     ⭐ 容器只绑一次（容器 #klStats 是 index.html 里的静态节点），处理函数随渲染更新。 */
  bindDelegated($('#klStats'), 'click', '#klBotCard', function (ev, card) {
    $('#klActor').value = 'bot';
    $('#klDays').value = '0';
    loadKbLog(true);
  });
}
function renderKbLogTimeline() {
  if (!KL.items.length) {
    patchHtml($('#klTimeline'), ('<div class="empty">'
      + ($('#klActor').value === 'bot' ? '机器人还没自己学过东西（它只在聊天里出现"值得记"的事实时才记）'
                                       : '机器人还没往知识库里记过东西')
      + '</div>'))


;
    $('#klMore').style.display = 'none';
    return;
  }
  var html = '', lastDay = '';
  KL.items.forEach(function (it) {
    var day = klDayLabel(it.ts);
    if (day !== lastDay) {
      var n = KL.items.filter(function (x) { return klDayLabel(x.ts) === day; }).length;
      html += '<div class="kl-day">' + esc(day) + '<span class="badge mini">' + n + ' 条</span></div>';
      lastDay = day;
    }
    var isBot = it.actor === 'bot';
    var isDel = it.action === 'delete';
    html += '<div class="kl-row' + (isBot ? ' bot' : '') + '" data-klid="' + esc(it.id) + '" title="点开看这条记了什么">'
      + '<span class="t">' + klTime(it.ts) + '</span>'
      + '<span class="kl-act ' + klActClass(it.action) + '">' + esc(ACTION_LABEL[it.action] || it.action) + '</span>'
      + '<span class="ttl' + (isDel ? ' del' : '') + '">' + esc(it.title || '（无标题）') + '</span>'
      + '<span class="cat">' + esc(it.category || '') + '</span>'
      + '<span class="who">' + (isBot ? '🤖 ' : '') + esc(ACTOR_LABEL[it.actor] || it.actor || '未知')
      + (it.source ? ' · ' + esc(it.source) : '')
      /* 🔴 2026-10-05（用户要可追溯）：这条知识是**哪一次调用**写的 -> 一点开就是那次调用的完整上下文。
         老记录没有 request_id（那时还没记）-> 不显示按钮，不装能跳。 */
      + (it.request_id ? ' <button type="button" class="sec mini" data-klctx="' + esc(it.request_id)
                         + '" title="看写这条知识的那次调用' + (it.model ? ('（' + esc(it.model) + '）') : '')
                         + '">上下文</button>' : '')
      + '</span>'
      + '</div>';
    if (isBot) { /* 机器人学的行已经用 .bot 左边框 + 🤖 标出来了 */ }
  });
  patchHtml($('#klTimeline'), html);
  /* 🔴 2026-12-06（审计 A01）：原来每渲染一次就给每一行 addEventListener 一次；
     重复渲染后点一条日志会连开好几个详情弹窗（并且每次请求叠加）。
     ⭐ 改成容器委托（#klTimeline 是静态节点）：监听永远只有一条，处理函数随渲染替换。 */
  bindDelegated($('#klTimeline'), 'click', '[data-klid]', function (ev, el) {
    openKbLogDetail(el.getAttribute('data-klid'));
  });
  var more = KL.items.length < KL.total;
  $('#klMore').style.display = more ? '' : 'none';
  $('#klMore').textContent = '加载更多（还有 ' + fmt(KL.total - KL.items.length) + ' 条）';
}


function klWhen(ts) {
  var d = new Date(ts * 1000);
  function p(n) { return ('0' + n).slice(-2); }
  return d.getFullYear() + '-' + p(d.getMonth() + 1) + '-' + p(d.getDate()) + ' '
    + p(d.getHours()) + ':' + p(d.getMinutes()) + ':' + p(d.getSeconds());
}
/* 2026-10-31：详情接口现在只读 kb_log/当前正文（约几十 ms），再加一层短缓存，
   和上下文卡片一样，重复打开不再闪「加载中」。 */
var KL_DETAIL_CACHE = {};
function getKbLogDetail(id) {
  var hit = KL_DETAIL_CACHE[id];
  if (hit && (Date.now() - hit.ts) < 30000) { return Promise.resolve(hit.d); }
  return get('/api/kb/log/' + encodeURIComponent(id)).then(function (d) {
    KL_DETAIL_CACHE[id] = { ts: Date.now(), d: d };
    return d;
  });
}
function openKbLogDetail(id) {
  $('#klModalTitle').textContent = '日志详情';
  patchHtml($('#klModalBody'), '<div class="sk-stack">'
    + '<div class="sk sk-title sk-w-40"></div><div class="sk sk-line"></div>'
    + '<div class="sk sk-line sk-w-80"></div><div class="sk sk-line sk-w-60"></div></div>');
  $('#klGotoKb').style.display = 'none';
  openModal('klModal');
  getKbLogDetail(id).then(function (d) {
    var lg = d.log || {};
    var isBot = lg.actor === 'bot';
    $('#klModalTitle').textContent = (ACTION_LABEL[lg.action] || lg.action) + ' · ' + (lg.title || '（无标题）');
    var meta = [
      ['动作', '<span class="kl-act ' + klActClass(lg.action) + '">' + esc(ACTION_LABEL[lg.action] || lg.action) + '</span>'],
      ['时间', esc(klWhen(lg.ts))],
      ['操作者', (isBot ? '🤖 ' : '') + esc(ACTOR_LABEL[lg.actor] || lg.actor || '未知')],
      ['标题', esc(lg.title || '（无标题）')],
      ['分类', esc(lg.category || '—')],
      ['范围', rangeBadge(lg.group_id)],
      ['来源', esc(lg.source || '—')],
      ['模型', esc(lg.model || '—')],
      ['日志说明', esc(lg.detail || '—')]
    ];
    if (lg.request_id) { meta.push(['调用', '<span class="mono">' + esc(lg.request_id) + '</span>']); }
    var html = '';
    if (isBot) {
      html += '<div class="kl-botbanner">🤖 <b>这条是机器人自己学的</b> —— '
        + '它可能把玩笑、反话当成事实记下来，<b>建议你核对一下</b>。'
        + '不对就去「知识库」里删掉或改掉。</div>';
    }
    html += '<div class="kl-meta">' + meta.map(function (kv) {
      return '<div><span class="k">' + kv[0] + '</span><span class="v">' + kv[1] + '</span></div>';
    }).join('') + '</div>';
    if (lg.request_id) {
      html += '<div class="hint u-m0 u-mb2">这条记录对应的检索 / 工具 / 主回复 / 记忆判断都在完整上下文里。</div>'
        + '<div style="margin:0 0 12px"><button class="sec" id="klOpenCtx">查看本轮完整上下文</button></div>';
    }
    if (d.content_state === 'missing') {
      html += '<div class="kl-body missing">这条的历史记录没有留档正文 —— '
        + '快照功能是后来才加的，当时只记了标题、分类和来源。<br>'
        + '（从现在起，删除的条目会连正文一起留档）</div>';
    } else {
      html += '<div class="hint u-m0">' + esc(d.note || '') + '</div>';
      if (lg.action === 'update' && d.before != null && d.after != null) {
        // 2026-11-14（用户）：改前/改后要标字数，一眼看出是变长还是被压缩
        var _nBefore = String(d.before == null ? '' : d.before).length;
        var _nAfter = String(d.after == null ? '' : d.after).length;
        var _delta = _nAfter - _nBefore;
        var _deltaTxt = _delta === 0 ? '持平' : (_delta > 0 ? '+' + _delta : String(_delta));
        html += '<div class="kl-diff"><div><div class="hint">改前（' + _nBefore + ' 字）</div>'
          + '<pre class="kl-body">' + esc(d.before) + '</pre></div>'
          + '<div><div class="hint">改后（' + _nAfter + ' 字，' + _deltaTxt + '）</div>'
          + '<pre class="kl-body">' + esc(d.after) + '</pre></div></div>';
      } else {
        html += '<pre class="kl-body">' + esc(d.content || '（这条没有正文）') + '</pre>';
      }
    }
    patchHtml($('#klModalBody'), html);
    var ctxBtn = $('#klOpenCtx');
    if (ctxBtn) {
      ctxBtn.onclick = function () {
        // 保留收录日志弹窗在下面；上下文弹窗里的「返回收录日志」可回到这张卡。
        if (typeof openRequestContext === 'function') {
          openRequestContext(lg.request_id, '', null, lg.id);
        }
      };
    }
    var go = $('#klGotoKb');
    go.style.display = d.still_exists ? '' : 'none';

    go.onclick = function () {
      closeKbLogDetail();
      kbOpenDeep(lg.entry_id);
    };
  }).catch(function (e) {
    patchHtml($('#klModalBody'), '<div class="empty">' + esc(e.message) + '</div>');
  });
}
function closeKbLogDetail() { closeModal('klModal'); }
