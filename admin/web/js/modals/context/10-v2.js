/* ctx-v2.js —— 上下文弹窗新视图（2026-10-20）
   设计：顶部调用链（检索规划 → 主回复N）→ 耗时/失败 → 左侧当前轮条目 → 右侧大详情。
   数据：/api/prompts/request 原样记录；不改后端、不执行用户内容。
   2026-12-06（单一实现 · 方案 A）：开关与旧版回退已删除 —— window.CtxUIv2 只暴露 {render, build}。 */
(function () {
  'use strict';
  if (window.CtxUIv2) return;
  var esc = window.esc || function (s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) {
      return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c];
    });
  };
  var fmt = window.fmt || function (n) { return String(n == null ? 0 : n); };
  var $ = window.$ || function (s, r) { return (r || document).querySelector(s); };
  var state = { call: 0, tab: 'ctx', insp: null, fullTab: 'pretty', timing: false };

  function roleOf(m) { return (m && m.role) || 'user'; }
  /* system 条目不是给人看正文的：按内容识别它注入了什么，
     例如「人设 + 表情包 + 群聊背景 + 团队画像」。 */
  function systemKinds(m) {
    var t = msgText(m);
    if (roleOf(m) !== 'system') return '';
    var defs = [
      ['名称: 小助手', '小助手人设'],
      ['【表情库', '表情包'],
      ['【第一部分', '群聊背景'],
      ['【第二部分', '细检索'],
      ['【这段对话之前', '对话备忘'],
      ['【群成员动态', '群成员动态'],
      ['【人物画像', '人物画像'],
      ['【时间锚点', '时间锚点'],
      ['【本轮前置工具检索结果', '前置工具检索'],
      ['【工具结果', '工具调用结果'],
      ['【图片说明', '图片说明'],
      ['【长期记忆', '长期记忆'],
      ['【知识库', '知识库'],
      ['【检索', '检索']
    ];
    var hits = [];
    defs.forEach(function (d) {
      var at = t.indexOf(d[0]);
      if (at >= 0) hits.push({at: at, label: d[1]});
    });
    if (!hits.length && /^名称\s*[:：]/.test(t)) hits.push({at: 0, label: '小助手人设'});
    hits.sort(function (a, b) { return a.at - b.at; });
    var labels = [];
    hits.forEach(function (h) {
      if (labels.indexOf(h.label) < 0) labels.push(h.label);
    });
    if (labels.indexOf('群聊背景') >= 0 || labels.indexOf('细检索') >= 0) {
      labels.unshift('原始检索');
    }
    return labels.length ? labels.join(' + ') : '系统提示';
  }
  function msgText(m) {
    if (!m) return '';
    var c = m.content;
    if (typeof c === 'string') return c;
    if (Array.isArray(c)) return c.map(function (x) {
      return (x && (x.text || x.content)) || '';
    }).join('\n');
    return c == null ? '' : JSON.stringify(c);
  }
  function tsOf(m) {
    var n = Number(m && (m.ts || m.timestamp || m.time));
    return n > 0 ? n : 0;
  }
  function fmtTs(ts) {
    if (!ts) return '';
    var d = new Date(ts * 1000);
    function p(n) { return n < 10 ? '0' + n : String(n); }
    return p(d.getMonth() + 1) + '-' + p(d.getDate()) + ' '
      + p(d.getHours()) + ':' + p(d.getMinutes()) + ':' + p(d.getSeconds());
  }
  function fmtGap(ts, prev) {
    if (!ts || !prev) return '';
    var s = Math.round(ts - prev);
    if (s < 0) s = 0;
    if (s < 60) return '+' + s + 's';
    if (s < 3600) return '+' + Math.floor(s / 60) + 'm' + (s % 60 ? (s % 60) + 's' : '');
    return '+' + Math.floor(s / 3600) + 'h' + Math.floor((s % 3600) / 60) + 'm';
  }
  function toolCallsText(m) {
    var tc = (m && m.tool_calls) || [];
    return tc.map(function (x) {
      var f = (x && x.function) || {};
      return '[tool_calls: ' + (f.name || '?') + '] ' + (f.arguments || '');
    }).join('\n');
  }
  function secsOf(rec) { return Number(rec && rec.elapsed) || 0; }
  function usageOf(rec) {
    var u = (rec && rec.usage) || {};
    return {p: Number(u.prompt) || 0, c: Number(u.completion) || 0};
  }
  /* 2026-10-30（方案 A）：一轮 = 固定四个模型阶段 R1~R4，外加 R2 之后的「工具执行」（不是模型轮次）。
     记录 kind：kbplan / toolplan / reply / memory_close|memory_judge；摘要等后台记录不进这条链。
     这里只做「按阶段归类 + 空输出标注」，不改后端数据结构；老记录缺 R2/R4 -> 如实标「未记录」。 */
  var _kindLabel = (typeof window.llmKindLabel === 'function')
    ? window.llmKindLabel : function (k) { return String(k || ''); };
  var _kindDesc = (typeof window.llmKindDesc === 'function')
    ? window.llmKindDesc : function () { return ''; };
  function isR4Kind(k) { return k === 'memory_close' || k === 'memory_judge'; }
  function emptyNoteHtml(text) {
    return '<p class="ctxv2-empty-note">∅ ' + esc(text) + '</p>';
  }
  /* 2026-10-31（task-25）：原始上下文检索 trace（kind=context_retrieval）。
     这是 system 预取的**消息检索**，不是模型 tool call，也不计入四次模型调用；
     字段由 task-24 后端写入 trace，前端全部做缺失容错（老记录没有就明说未记录）。 */
  function _traceList(v) {
    return Array.isArray(v) ? v : [];
  }
  function _traceInjection(v) {
    if (!v) { return []; }
    if (Array.isArray(v)) {
      return v.map(function (x) {
        if (x && typeof x === 'object') {
          return {section: String(x.section || x.name || x.part || '注入段'),
                  chars: Number(x.chars || x.length || 0) || 0};
        }
        return {section: String(x || '注入段'), chars: 0};
      });
    }
    if (typeof v === 'object') {
      if (v.sections && typeof v.sections === 'object') {
        var labels = {recent: '群聊背景', hits: '相关历史命中', kb: '知识库'};
        return Object.keys(v.sections).map(function (k) {
          return {section: labels[k] || k, chars: Number(v.sections[k]) || 0};
        });
      }
      if (v.section != null || v.chars != null) {
        return [{section: String(v.section || v.name || '注入段'),
                 chars: Number(v.chars || v.length || 0) || 0}];
      }
      return Object.keys(v).map(function (k) {
        return {section: k, chars: Number(v[k]) || 0};
      });
    }
    return [];
  }
  function _traceItems(v) {
    return _traceList(v).map(function (x, i) {
      x = (x && typeof x === 'object') ? x : {text: String(x || '')};
      return {
        rank: x.rank != null ? x.rank : (i + 1),
        uid: String(x.uid || x.id || x.entry_id || ''),
        ts: Number(x.ts || x.timestamp || 0) || 0,
        speaker: String(x.speaker || x.sender || ''),
        snippet: String(x.snippet || x.text || x.content || '').slice(0, 180),
        score: x.score,
        sources: x.sources != null ? x.sources : (x.source || ''),
        reason: (function () {
          var r = String(x.reason || x.drop_reason || '');
          if (r === 'budget') { return '预算丢弃'; }
          if (r === 'irrelevant') { return '无关'; }
          return r;
        })()
      };
    });
  }
  function _traceCandidates(t, key) {
    var c = (t.candidates && typeof t.candidates === 'object') ? t.candidates : {};
    return _traceItems(t[key] || c[key]);
  }
  function _traceFlag(t, key, items) {
    if (t[key] === true || t[key] === false) { return t[key]; }
    if (t[key + '_enabled'] === true || t[key + '_enabled'] === false) { return t[key + '_enabled']; }
    if (Array.isArray(t[key])) { return t[key].length > 0; }
    if (items && items.length) { return true; }
    return null;
  }
  function _traceFlagText(v) {
    return v === true ? '开' : (v === false ? '关' : '未记录');
  }
  function _traceItemRows(items, kind, group) {
    var role = kind === 'dropped' ? '丢弃' : (kind === 'recent' ? '最近' : '命中');
    return _traceList(items).map(function (x, rowIndex) {
      var bits = [];
      if (x.score != null && x.score !== '') { bits.push('score ' + Number(x.score).toFixed(2)); }
      if (x.sources) {
        bits.push(Array.isArray(x.sources) ? x.sources.join(' / ') : String(x.sources));
      }
      if (x.reason) { bits.push('原因 ' + x.reason); }
      var title = (x.uid || '—') + (x.speaker ? (' · ' + x.speaker) : '')
        + ' · ' + (x.snippet || '（无 snippet）');
      return '<div class="ctxv2-row ctxv2-trace-row" data-retrieval-row="' + esc(String(group || 'selected')) + ':' + rowIndex + '">'
        + '<span class="no">#' + esc(x.rank != null ? x.rank : '?') + '</span>'
        + '<span class="ctxv2-role ' + (kind === 'dropped' ? 'tool' : (kind === 'recent' ? 'user' : 'tool')) + '">' + role + '</span>'
        + '<span class="tm">' + (x.ts ? esc(fmtTs(x.ts)) : '—') + '</span>'
        + '<span class="tt" title="' + esc(title) + '">' + esc(title) + '</span>'
        + '<span class="ch">' + esc(bits.join(' · ')) + '</span></div>';
    }).join('');
  }
  function _traceOf(rec) {
    var t = (rec && (rec.trace || rec.retrieval_trace)) || {};
    var selected = _traceItems(t.selected || t.selected_items || t.hits || t.items);
    var recent = _traceItems(t.recent || t.recent_messages || t.recent_msgs);
    var dropped = _traceItems(t.dropped || t.dropped_items);
    var gram = _traceCandidates(t, 'gram');
    var vector = _traceCandidates(t, 'vector');
    var exact = _traceCandidates(t, 'exact');
    var _injRaw = t.injection || t.injections || t.inject;
    var _injection = _traceInjection(_injRaw);
    var _injTotal = (_injRaw && typeof _injRaw === 'object' && _injRaw.chars != null)
      ? Number(_injRaw.chars) : _injection.reduce(function (a, x) { return a + (Number(x.chars) || 0); }, 0);
    var _recentByUid = {};
    recent.forEach(function (x) { if (x.uid) { _recentByUid[x.uid] = x; } });
    selected.forEach(function (x) {
      var r = _recentByUid[x.uid];
      if (r && !x.ts) { x.ts = r.ts; }
      if (r && !x.speaker) { x.speaker = r.speaker; }
    });
    return {
      rec: rec || {},
      query: String(t.query || rec.query || t.q || '').trim(),
      scope: String(t.scope || ''),
      stage: String(t.stage || ''),
      strategy: String(t.strategy || ''),
      invokedBy: String(t.invoked_by || t.invokedBy || ''),
      recentN: t.recent_n != null ? Number(t.recent_n) : recent.length,
      hitN: t.hit_n != null ? Number(t.hit_n) : selected.length,
      hitMax: t.hit_max_chars != null ? Number(t.hit_max_chars) : null,
      recent: recent, selected: selected, dropped: dropped,
      injection: _injection,
      injectionTotal: _injTotal,
      gram: gram, vector: vector, exact: exact,
      gramOn: _traceFlag(t, 'gram', gram),
      vectorOn: _traceFlag(t, 'vector', vector),
      exactOn: _traceFlag(t, 'exact', exact),
      degraded: !!(t.degraded != null ? t.degraded : rec.degraded),
      errorCode: String(t.error_code || rec.error_code || ''),
      errorDetail: String(t.error || rec.error || '').slice(0, 200)
    };
  }
  function retrievalPanel(c) {
    /* 原始检索现在是主链上的独立节点；左侧显示明细，点行在右侧看详情。
       它与 R1~R4 共用同一套 state.call / state.insp / paint 交互，不再单独
       维护一个“大块原始检索”区域。 */
    var r = c.retrieval || {};
    var out = '<div class="ctxv2-trace ctxv2-trace-panel">'
      + '<div class="ctxv2-trace-h"><span class="ctxv2-dot s-trace"></span>'
      + '<span class="ctxv2-badge">系统预取 · 不是 AI tool call</span></div>';
    if (r.missing) {
      return out + '<p class="ctxv2-trace-empty">未记录原始检索（旧记录 / 本轮未写 trace）</p></div>';
    }
    if (r.query) {
      out += '<div class="ctxv2-trace-q">query：' + esc(r.query) + '</div>';
    }
    out += '<div class="ctxv2-trace-stats">'
      + '<span>最近 <b>' + fmt(r.recentN) + '</b></span>'
      + '<span>命中 <b>' + fmt(r.hitN) + '</b></span>'
      + '<span>vector <b>' + _traceFlagText(r.vectorOn) + '</b></span>'
      + '<span>gram <b>' + _traceFlagText(r.gramOn) + '</b></span>'
      + '<span>exact <b>' + _traceFlagText(r.exactOn) + '</b></span>'
      + (r.hitMax != null ? '<span>snippet ≤ ' + fmt(r.hitMax) + ' 字</span>' : '')
      + (r.scope ? '<span>scope ' + esc(r.scope) + '</span>' : '')
      + (r.stage ? '<span>stage ' + esc(r.stage === 'context_retrieval' ? '上下文预取' : r.stage) + '</span>' : '')
      + (r.strategy ? '<span>strategy ' + esc(r.strategy) + '</span>' : '')
      + '</div>';
    if (r.errorCode || r.degraded) {
      out += '<p class="ctxv2-trace-warn">' + (r.degraded ? '检索降级' : '检索错误')
        + (r.errorCode ? (' · ' + esc(r.errorCode)) : '')
        + (r.errorDetail ? (' · ' + esc(r.errorDetail)) : '') + '</p>';
    }
    if (!r.selected.length) {
      out += '<p class="ctxv2-trace-empty">0 命中（合法）—— 本轮没有可注入的消息。</p>';
    } else {
      out += '<div class="ctxv2-grp">选中并注入 · ' + fmt(r.selected.length) + ' 条</div>'
        + '<div class="ctxv2-rows">' + _traceItemRows(r.selected, 'selected', 'selected') + '</div>';
    }
    var _selUids = {};
    r.selected.forEach(function (x) { if (x.uid) { _selUids[x.uid] = 1; } });
    var _recentOnly = r.recent.filter(function (x) { return !x.uid || !_selUids[x.uid]; });
    if (_recentOnly.length) {
      out += '<div class="ctxv2-grp">最近消息（未入选） · ' + fmt(_recentOnly.length) + ' 条</div>'
        + '<div class="ctxv2-rows">' + _traceItemRows(_recentOnly, 'recent', 'recent') + '</div>';
    }
    if (r.dropped.length) {
      out += '<div class="ctxv2-grp">丢弃 / 无关 · ' + fmt(r.dropped.length) + ' 条</div>'
        + '<div class="ctxv2-rows">' + _traceItemRows(r.dropped, 'dropped', 'dropped') + '</div>';
    }
    if (r.injection.length) {
      out += '<div class="ctxv2-grp">注入段</div><div class="ctxv2-trace-inj">'
        + r.injection.map(function (x) {
            return '<span>' + esc(x.section) + ' <b>' + fmt(x.chars) + '</b> 字</span>';
          }).join('')
        + (r.injectionTotal != null ? '<span>合计 <b>' + fmt(r.injectionTotal) + '</b> 字</span>' : '')
        + '</div>';
    }
    out += '</div>';
    return out;
  }
  function retrievalDetail(c, insp, m) {
    var r = c.retrieval || {};
    var group = String(insp.group || 'selected');
    var list = group === 'recent' ? (r.recent || []) : (group === 'dropped' ? (r.dropped || []) : (r.selected || []));
    var x = list[insp.index] || {};
    var tab = insp.tab === 'json' ? 'json' : 'pretty';
    var pretty = 'uid：' + (x.uid || '—')
      + '\n时间：' + (x.ts ? fmtTs(x.ts) : '—')
      + '\n说话人：' + (x.speaker || '—')
      + (x.score != null ? ('\nscore：' + Number(x.score).toFixed(2)) : '')
      + '\n来源：' + (Array.isArray(x.sources) ? x.sources.join(' / ') : (x.sources || '—'))
      + (x.reason ? ('\n原因：' + x.reason) : '')
      + '\n内容：' + (x.snippet || '（无 snippet）');
    var body = tab === 'json'
      ? '<pre class="ctxv2-pre">' + esc(JSON.stringify(x, null, 2)) + '</pre>'
      : '<pre class="ctxv2-pre">' + esc(pretty) + '</pre>';
    return '<div class="ctxv2-injmeta"><b>原始检索 · ' + esc(group === 'recent' ? '最近消息' : (group === 'dropped' ? '丢弃' : '选中命中'))
      + ' #' + esc((x.rank != null ? x.rank : (insp.index + 1))) + '</b></div>'
      + '<div class="ctxv2-tabs">'
      + [['pretty', '详情'], ['json', 'JSON']].map(function (t) {
          return '<button data-insp-tab="' + t[0] + '"' + (t[0] === tab ? ' class="on"' : '') + '>' + t[1] + '</button>';
        }).join('') + '</div>' + body
      + '<button class="ctxv2-kb" data-context-jump="' + esc(c.idx) + '">在上下文中查看</button>';
  }
  function build(d) {
    var items = (d && d.items) || [];
    var byKind = {r1: [], r2: [], r3: [], r4: [], bg: [], retrieval: []};
    items.forEach(function (r) {
      if (!r) { return; }
      var k = String(r.kind || '');
      if (k === 'kbplan') { byKind.r1.push(r); }
      else if (k === 'toolplan') { byKind.r2.push(r); }
      else if (k === 'reply') { byKind.r3.push(r); }
      else if (isR4Kind(k)) { byKind.r4.push(r); }
      else if (k === 'context_retrieval') { byKind.retrieval.push(r); }
      else { byKind.bg.push(r); }
    });
    var plan = byKind.r1[0] || null;
    var tplan = byKind.r2[0] || null;
    var mem = byKind.r4[0] || null;
    var calls = [];
    function push(type, rec, stageKey, stageLabel, name) {
      var c = {type: type, rec: rec || {}, stageKey: stageKey || '', stageLabel: stageLabel || '',
               name: name || '', title: name || '', idx: calls.length};
      calls.push(c);
      return c;
    }
    /* 原始检索也是独立卡片/节点，不是主链模型调用；放在链首。 */
    byKind.retrieval.forEach(function (r, i) {
      var rc = push('retrieval', r, 'retrieval', '原始检索', '原始检索');
      rc.retrieval = _traceOf(r);
      rc.retrievalIndex = i;
      rc.u = {p: 0, c: 0};
      rc.msgs = [];
      rc.elapsed = 0;
      rc.stateText = '命中 ' + fmt(rc.retrieval.hitN) + ' / 最近 ' + fmt(rc.retrieval.recentN);
      rc.empty = !rc.retrieval.selected.length;
    });
    if (plan) { push('r1', plan, 'retrieval', '检索规划', '检索规划'); }
    /* 2026-10-31（task-18）：工具规划 + 工具执行属于同一轮 R2，合并成一张卡/一个节点；
       执行信息仍完整保留（planned / tool_events / 成败 / 耗时），不假装没有执行。
       执行不是模型调用，所以不增加「模型调用」计数；摘要只单独标「1 次工具执行」。 */
    var toolEvents = [];
    byKind.r3.forEach(function (r) {
      (r.tool_events || []).forEach(function (ev) { if (ev) { toolEvents.push(ev); } });
    });
    var tplanInfo = (tplan && (tplan.tool_plan || tplan.plan)) || {};
    var planned = tplanInfo.calls || [];
    var r2call = null;
    if (tplan) {
      r2call = push('r2', tplan, 'toolplan', '工具规划与执行', '工具规划与执行');
      r2call.planned = planned;
      r2call.events = toolEvents;
      r2call.mode = String(tplanInfo.mode || '');
      r2call.planStatus = String(tplanInfo.status || '');
      r2call.hasExec = true;
      r2call.execEmpty = !planned.length && !toolEvents.length;
    }
    var replyN = 0;
    byKind.r3.forEach(function (r) {
      var c = push('r3', r, 'reply', '主回复', '主回复');
      c.n = ++replyN;
      c.title = (byKind.r3.length > 1 && c.n < byKind.r3.length)
        ? ('主回复（工具轮 ' + c.n + '）') : '主回复';
    });
    if (mem) {
      var _oldMemR4 = String(mem.kind || '') === 'memory_close';
      push('r4', mem, _oldMemR4 ? 'old' : 'memory',
        _oldMemR4 ? '记忆收尾（旧）' : '记忆判断',
        _oldMemR4 ? '记忆收尾（旧）' : '记忆判断');
    }
    /* 2026-10-30（审计 B6）：后台记录（summary/digest/probe…）**不进主链**，也不计入「N 次模型调用」；
       只在链下方列一行「后台事件」，它们是独立 request_id / 独立任务。 */
    var backgrounds = byKind.bg.map(function (r) {
      return {kind: String(r.kind || ''), label: _kindLabel(r.kind), rec: r,
              chars: Number(r.chars) || 0, elapsed: secsOf(r), ok: r.ok !== false,
              ts: Number(r.ts || 0)};
    });

    if (d && d.legacy_single && !calls.length && byKind.bg.length) {
      byKind.bg.forEach(function (r) {
        push('bg', r, 'bg', _kindLabel(r.kind), _kindLabel(r.kind));
      });
      backgrounds = [];
    }
    /* task-25：原始上下文检索独立展示，不是模型调用、不进后台事件计数 */
    var retrievals = byKind.retrieval.map(function (r) { return _traceOf(r); });
    if (!calls.length && !byKind.bg.length && items.length) {
      var c0 = push('r3', items[0], 'reply', '主回复', '主回复');
      c0.fallback = true;
    }
    calls.forEach(function (c) {
      c.u = usageOf(c.rec);
      c.msgs = c.rec.msgs || [];
      c.chars = Number(c.rec.chars) || c.msgs.reduce(function (a, m) { return a + msgText(m).length; }, 0);
      c.elapsed = secsOf(c.rec);
      c.attempts = c.rec.attempts || (c.rec.attempt ? [{provider:c.rec.provider, model:c.rec.model, ok:c.rec.ok !== false, ms:c.elapsed, error:c.rec.error}] : []);
      c.replyText = String(c.rec.reply || '');
      c.toolCalls = [];
      var _lastUser = -1;
      (c.msgs || []).forEach(function (m, mi) { if (m && m.role === 'user') { _lastUser = mi; } });
      var _start = _lastUser >= 0 ? _lastUser + 1 : 0;
      for (var mi = _start; mi < (c.msgs || []).length; mi++) {
        var tcs = (c.msgs[mi] && c.msgs[mi].tool_calls) || [];
        for (var ti = 0; ti < tcs.length; ti++) {
          var tc = tcs[ti] || {};
          var fn = tc.function || {};
          c.toolCalls.push({id: tc.id || '', name: fn.name || '工具', args: fn.arguments || '', event: null});
        }
      }
      c.isToolRound = c.toolCalls.length > 0 && !c.replyText.trim();
      c.empty = false;
      c.stateText = '';
      if (c.type === 'retrieval') {
        c.u = {p: 0, c: 0};
        c.elapsed = 0;
        c.stateText = '命中 ' + fmt(c.retrieval.hitN) + ' / 最近 ' + fmt(c.retrieval.recentN)
          + (c.retrieval.dropped.length ? (' / 丢弃 ' + fmt(c.retrieval.dropped.length)) : '');
        c.empty = !c.retrieval.selected.length;
      } else if (c.type === 'r1') {
        var kp = c.rec.kb_plan || {};
        var qs = (kp.queries || []).filter(function (q) { return String(q || '').trim(); });
        c.empty = (kp.need === false) || (!qs.length && !kp.error);
        c.stateText = kp.error ? ('规划失败 · ' + String(kp.error).slice(0, 60))
          : ((kp.need === false || !qs.length) ? '不用检索' : (qs.length + ' 条检索语句'));
      } else if (c.type === 'r2') {
        var tp = c.rec.tool_plan || c.rec.plan || {};
        var _code = String(tp.error_code || '');
        c.planned = c.planned || tp.calls || [];
        c.events = c.events || [];
        c.emptyPlan = !c.planned.length;
        /* 2026-10-30（审计 A2）：empty_output 是**合法空输出**（契约 §8/§9.4），不是规划失败。
           只有其它 error_code（timeout/invalid_json/...）才标失败。 */
        c.planError = !!_code && _code !== 'empty_output';
        c.empty = c.emptyPlan && !c.planError;
        var _okN = c.events.filter(function (x) { return x && x.ok !== false; }).length;
        var _badN = c.events.length - _okN;
        c.stateText = c.planError ? ('规划失败 · ' + _code)
          : (c.emptyPlan ? '未调用工具'
            /* 🔴 2026-12-06（用户：「一眼看过去知道在干什么」）：卡片头这行原来是
               「计划 1 / 执行 1 / 成功 1」——三个数字三个术语，看不出结论。改成结论本身。 */
            : (!c.events.length ? ('计划 ' + fmt(c.planned.length) + ' 次，没执行')
              : (fmt(_okN) + ' 次工具' + (_badN ? (' · ' + fmt(_badN) + ' 次失败') : ' · 全部成功'))));
      } else if (c.type === 'bg') {
        /* 后台记录（只有单条老记录会走到这里）：有上下文就说条数，没上下文就明说，不装成空输出。 */
        c.empty = !c.msgs.length && !String(c.rec.reply || '').trim();
        c.stateText = c.empty ? '这条后台记录没有保存上下文 / 输出' : (fmt(c.msgs.length) + ' 条消息');
      } else if (c.type === 'r3') {
        if (!c.replyText.trim()) {
          if (c.rec.ok === false) {
            c.failed = true;
            c.stateText = '失败 · ' + String(c.rec.error || 'error').slice(0, 60);
          } else {
            c.empty = true;
            c.stateText = c.toolCalls.length ? '工具调用轮 · 无正文' : '空输出';
          }
        }
      } else if (c.type === 'r4') {
        /* 2026-10-30（审计 A1）：生产写 memory_judge；memory_close 只做旧记录兼容。
           失败/拒收绝不能被当成「合法空输出」—— 先判 error/skipped/rejected，再判空。 */
        var _oldMem = String(c.rec.kind || '') === 'memory_close';
        var mc = c.rec.memory_judge || c.rec.memory_close || {};
        var evs = c.rec.tool_events || [];
        var rejected = Array.isArray(mc.rejected) ? mc.rejected : [];
        var callsN = (mc.calls != null) ? Number(mc.calls || 0) : evs.length;
        var writes = (mc.written != null) ? Number(mc.written || 0)
          : evs.filter(function (x) { return x && x.name === 'save_memory' && x.ok !== false; }).length;
        var err = String(mc.error || '');
        var status = String(mc.status || '');
        var memError = status === 'error' || (!!err && err !== 'empty_output');
        var skipped = status === 'skipped' || !!mc.skipped;
        var legalEmpty = !memError && !skipped && !rejected.length && writes === 0 &&
          (status === 'empty' || err === 'empty_output' || callsN === 0);
        c.mem = mc;
        c.memEvents = evs;
        c.memOld = _oldMem;
        c.memRejected = rejected;
        c.memError = memError;
        c.memSkipped = skipped;
        c.writes = writes;
        c.callsN = callsN;
        c.empty = legalEmpty;
        c.stateText = memError ? ('失败 · ' + (err || status || 'error').slice(0, 60))
          : (skipped ? ('跳过 · ' + String(mc.skipped || status).slice(0, 60))
            : (rejected.length ? ('拒收 ' + rejected.length + ' / 写入 ' + writes)
              : (legalEmpty ? '未写记忆'
                : ('工具 ' + callsN + ' / 写入 ' + writes))));
      }
    });
    calls.forEach(function (c, ci) {
      c.toolResults = {};
      c.toolCalls.forEach(function (tc) {
        for (var j = ci; j < calls.length; j++) {
          var found = null;
          (calls[j].msgs || []).forEach(function (m) {
            if (!found && m && m.role === 'tool' && String(m.tool_call_id || '') === String(tc.id || '')) { found = m; }
          });
          if (found) { c.toolResults[tc.id] = String(found.content || ''); break; }
        }
      });
      c.toolCalls.forEach(function (tc, ti) {
        for (var j = ci; j < calls.length; j++) {
          var evs = (calls[j].rec && calls[j].rec.tool_events) || [];
          var ev = evs[ti];
          if (ev) { tc.event = ev; break; }
        }
      });
    });
    var total = {calls:calls.length, msgs:0, chars:0, p:0, c:0, secs:0};
    calls.forEach(function (c) {
      if (c.type === 'retrieval') { return; }  /* 系统预取不计模型调用/token/耗时 */
      total.msgs += c.msgs.length; total.chars += c.chars;
      total.p += c.u.p; total.c += c.u.c; total.secs += c.elapsed;
    });
    var firstReply = calls.filter(function (c) { return c.type === 'r3'; })[0] || {};
    var rec0 = (firstReply.rec || (calls[0] || {}).rec) || {};
    var modelCalls = calls.filter(function (c) { return c.type !== 'exec' && c.type !== 'retrieval'; }).length;
    /* 2026-10-30（审计 A3）：默认配置 ai.tool_plan=off 时**本来就没有 R2/R4** ——
       不能把每一轮都标成「未记录 / 发送失败 / 老记录」。只在记录里**确有方案 A 证据**时
       才提示缺失，而且措辞保持中性（不代表失败）。 */
    var kinds = (d && d.kinds) || items.map(function (r) { return String((r || {}).kind || ''); });
    var planAEvidence = kinds.indexOf('toolplan') >= 0 || kinds.indexOf('memory_judge') >= 0
      || kinds.indexOf('memory_close') >= 0
      || items.some(function (r) {
        return !!(r && (r.tool_plan || r.memory_judge || r.memory_close));
      });
    var _memoryOff = String((d && d.memory_worker) || '').toLowerCase() === 'off';
    return {items:items, calls:calls, plan:plan, tplan:tplan, mem:mem, modelCalls:modelCalls,
      hasExec: !!(tplan && toolEvents.length),
      execCount: toolEvents.length,
      total:total, rid:(d.request_id || ''), message:d.message,
      backgrounds: backgrounds, bgCount: backgrounds.length,
      retrievals: retrievals,
      planAEvidence: planAEvidence,
      missingR2: false,
      missingR4: !!planAEvidence && !mem && !_memoryOff,
      kbHits: rec0.kb_hits || [], kbInject: rec0.kb_inject || {},
      kbPlan: rec0.kb_plan || (plan && plan.kb_plan) || {},
      kbDropped: parseInt(rec0.kb_dropped || 0, 10) || 0,
      kbDroppedIds: rec0.kb_dropped_ids || [],
      kbDroppedItems: rec0.kb_dropped_items || [],
      kbBudget: parseInt(rec0.kb_budget || 28000, 10) || 28000};
  }
  function nativeToolRaw(c) {
    /* R2 用原生 tool_calls 时 rec.reply 为空；不能把「没有文本」误报成「没有输出」。 */
    return JSON.stringify({
      tool_plan: c.planned || [],
      tool_events: c.events || []
    }, null, 2);
  }


  /* 🔴 2026-12-06（用户两次点名）：
     ①「只有调用结果阶段，没有展示调用阶段 —— 应该有模型输出了什么内容，再有调用结果」；
     ②「原来那样不够清晰直观」「不要搞这种截断，有多少内容就完整展示出来」。
     所以一个工具 = **一块两步卡片**（左栏只做索引，全文在右栏「记录」里完整铺开）：

       #1  联网搜索 · Tavily        ✓ 成功   5.7 秒
           ① 模型发出   {"query": "滚木 是什么梗 意思"}
           ② 工具返回   全文 2,647 字 · 点开看 →
     ⚠️ 左栏不铺正文：列表一长就没法扫；「完整」由右栏保证（后端存全文，见 llm/tool_exec.py）。 */
  function toolWord(name) {
    var n = String(name || '');
    if (n === 'web_search') { return '联网搜索'; }
    if (n === 'search') { return '知识库检索'; }
    return n || '工具';
  }
  function msText(ms) {
    if (ms == null) { return '耗时未记录'; }
    var v = Number(ms) || 0;
    return v >= 1000 ? (v / 1000).toFixed(1) + ' 秒' : (Math.round(v) + ' 毫秒');
  }
  function argJson(args) {
    if (!args || typeof args !== 'object') { return ''; }
    try { return JSON.stringify(args); } catch (e) { return String(args); }
  }
  /* 老记录救回全文：事件里当年只存了前 2000 字，但同一轮主回复请求的 system 证据里是**完整**的
     （【本轮前置工具检索结果】→【工具结果 · web_search】+ 全文）。能捞就捞，捞不到用事件里的。 */
  function toolFullText(m, ev, fallback) {
    var want = String((ev && ev.name) || '');
    var cur = String(fallback || '');
    var need = Number((ev && (ev.raw_chars || ev.result_chars)) || 0);
    if (!want || (need && cur.length >= need)) { return cur; }
    var head = '【工具结果 · ' + want + '】';
    var calls = (m && m.calls) || [];
    for (var i = 0; i < calls.length; i++) {
      var msgs = (calls[i] && calls[i].msgs) || [];
      for (var j = 0; j < msgs.length; j++) {
        var c = msgs[j] && msgs[j].content;
        var txt = (typeof c === 'string') ? c : '';
        if (!txt) { continue; }
        var at = txt.indexOf(head);
        if (at < 0) { continue; }
        var body = txt.slice(at + head.length);
        var nxt = body.indexOf('【工具结果 · ');
        if (nxt >= 0) { body = body.slice(0, nxt); }
        body = body.replace(/^\s+/, '').replace(/\s+$/, '');
        if (body) { return body; }
      }
    }
    return cur;
  }
  function toolRunHtml(c) {
    var planned = c.planned || [], events = c.events || [];
    var n = Math.max(planned.length, events.length);
    var okN = 0, badN = 0, totalMs = 0;
    events.forEach(function (x) {
      if (!x) { return; }
      if (x.ok === false) { badN++; } else { okN++; }
      if (x.ms != null) { totalMs += Number(x.ms) || 0; }
    });
    var skipN = Math.max(0, planned.length - events.length);
    var shadow = String(c.mode || '') === 'shadow';
    var head;
    if (!n) {
      head = '<div class="ctxv2-stats"><b>这轮没用工具</b>'
        + '<span>模型判断不需要查资料，直接回复</span></div>';
    } else {
      head = '<div class="ctxv2-stats"><b>这轮用了 ' + fmt(n) + ' 次工具</b>'
        + (okN ? '<span>' + fmt(okN) + ' 次成功</span>' : '')
        + (badN ? '<span class="bad">' + fmt(badN) + ' 次失败</span>' : '')
        + (skipN ? '<span class="bad">' + fmt(skipN) + ' 次没执行</span>' : '')
        + (totalMs ? '<span>共 ' + msText(totalMs) + '</span>' : '')
        + '</div>';
    }
    var hint = '';
    if (n && shadow && !events.length) {
      hint = 'shadow 模式：只让模型说「想查什么」，没有真的去查（主回复照常）。';
    } else if (n) {
      hint = '每个工具都分两步：先看模型发出了什么，再看工具拿回了什么（点开右栏看完整全文）。';
    }
    var steps = '';
    for (var i = 0; i < n; i++) {
      var p = planned[i] || {}, ev = events[i] || null;
      var name = (ev && ev.name) || p.name || '工具';
      var args = (ev && ev.args != null) ? ev.args : p.args;
      var ajson = argJson(args);
      var prov = ev ? providerLabel(ev) : '';
      var bad = !!ev && ev.ok === false;
      var stCls = !ev ? '' : (bad ? ' bad' : ' ok');
      var st = !ev ? '· 没执行' : (bad ? '✕ 失败' : '✓ 成功');
      var back;
      if (!ev) {
        back = shadow ? '只规划、不执行' : '没执行，没有结果';
      } else if (bad) {
        back = '失败：' + String(ev.error || ev.code || '未知原因').slice(0, 80);
      } else {
        back = '全文 ' + fmt(ev.raw_chars || ev.result_chars || 0) + ' 字 · 点开看 →';
      }
      steps += '<div class="ctxv2-step" data-execrow="' + i + '"'
        + ' title="点开右侧「记录」看这次调用的完整参数与完整结果（不截断）">'
        + '<div class="hd"><span class="no">#' + (i + 1) + '</span>'
        + '<b>' + esc(toolWord(name)) + '</b>'
        + (prov ? '<em>· ' + esc(prov) + '</em>' : '')
        + '<span class="st' + stCls + '">' + esc(st) + '</span>'
        + (ev && ev.ms != null ? '<span class="ms">' + esc(msText(ev.ms)) + '</span>' : '')
        + '</div>'
        + '<div class="ln"><span class="k">① 模型发出</span>'
        + (ajson ? '<code>' + esc(ajson) + '</code>' : '<span class="v">（没有参数）</span>')
        + '</div>'
        + '<div class="ln"><span class="k">② 工具返回</span>'
        + '<span class="v">' + esc(back) + '</span></div>'
        + '</div>';
    }
    var out = head + (hint ? ('<p class="ctxv2-note">' + esc(hint) + '</p>') : '') + steps;
    var raw = String(c.rec.reply || '').trim();
    if (raw || n) {
      out += '<div class="ctxv2-row" data-rawout="r2"'
        + ' title="点开右侧看模型这次真正吐出来的内容（不是工具结果）">'
        + '<span class="no">原始</span>'
        + '<span class="ctxv2-role">' + (raw ? '文本' : '工具调用') + '</span>'
        + '<span class="tt">模型这次的实际输出（它决定要不要用工具）</span>'
        + '<span class="ch">' + (raw ? (fmt(raw.length) + ' 字') : '看右栏') + '</span></div>';
    }
    return out;
  }
  /* 记忆事件本身只存了 title/字数；正文在 KB 收录日志里。
     按本轮 request_id 回查，右栏才能回答“它到底记了什么”。 */
  function kbLogForRequest(rid) {
    rid = String(rid || '');
    if (!rid) { return Promise.resolve([]); }
    state.kbLog = state.kbLog || {};
    state.kbLogPending = state.kbLogPending || {};
    if (state.kbLog[rid]) { return Promise.resolve(state.kbLog[rid]); }
    if (state.kbLogPending[rid]) { return state.kbLogPending[rid]; }
    var p = get('/api/kb/log?request_id=' + encodeURIComponent(rid) + '&limit=50')
      .then(function (d) {
        state.kbLog[rid] = (d && d.items) || [];
        return state.kbLog[rid];
      })
      .catch(function () {
        state.kbLog[rid] = [];
        return [];
      })
      .then(function (rows) {
        delete state.kbLogPending[rid];
        return rows;
      });
    state.kbLogPending[rid] = p;
    return p;
  }
  function kbLogHtml(rid) {
    var rows = state.kbLog && state.kbLog[String(rid || '')];
    if (!rows) {
      kbLogForRequest(rid).then(function () { if (state.repaint) { state.repaint(); } });
      return '<div class="empty">加载收录日志…</div>';
    }
    if (!rows.length) {
      return '<div class="empty">这条事件没有对应的知识库收录日志（可能是拒绝/未写入）。</div>';
    }
    return rows.map(function (lg) {
      var action = String(lg.action || '');
      var body = '';
      if (action === 'update' && lg.before != null && lg.after != null) {
        body = '<div class="ctxv2-kbdiff"><div><div class="hint">改前</div><pre class="ctxv2-pre">'
          + esc(lg.before) + '</pre></div><div><div class="hint">改后</div><pre class="ctxv2-pre">'
          + esc(lg.after) + '</pre></div></div>';
      } else {
        body = '<pre class="ctxv2-pre">' + esc(lg.after || lg.before || '（没有留档正文）') + '</pre>';
      }
      return '<div class="ctxv2-injmeta"><b>收录日志 · ' + esc(action || '—') + '</b>'
        + ' · ' + esc(lg.title || '（无标题）')
        + (lg.category ? (' · ' + esc(lg.category)) : '') + '</div>' + body;
    }).join('');
  }
  /* R4 记忆判断：读生产字段 memory_judge（兼容旧 memory_close）；失败/拒收/跳过分开显示。 */
  function memoryHtml(c) {
    var mc = c.mem || {};
    var evs = c.memEvents || [];
    var rejected = c.memRejected || (mc.rejected || []);
    var _title = c.memOld ? '记忆收尾（旧）' : '记忆判断';
    var out = '<div class="ctxv2-stats"><b>' + esc(_title) + '</b>'
      + (c.memError ? '<span class="bad">失败 · ' + esc(String(mc.error || mc.status || 'error').slice(0, 40)) + '</span>'
        : (rejected.length ? '<span>拒收 ' + fmt(rejected.length) + '</span>'
          : (!c.empty ? '<span>写入 ' + fmt(c.writes || 0) + '</span>' : '')))
      + '</div>';
    if (c.memError) {
      out += '<p class="ctxv2-brief bad">记忆判断失败；已发送回复不受影响。</p>';
    } else if (rejected.length) {
      out += '<p class="ctxv2-brief">有 ' + rejected.length + ' 条被拒收。</p>';
    }
    if (evs.length) {
      out += '<div class="ctxv2-rows">' + evs.map(function (ev, i) {
        return '<div class="ctxv2-row" data-memrow="' + i + '" title="点开看这条记忆的完整记录"><span class="no">#' + (i + 1) + '</span>'
          + '<span class="ctxv2-role tool">' + esc(ev.name || 'save_memory') + '</span>'
          + '<span class="tt">' + esc(ev.ok === false ? '失败' : '成功')
          + (ev.title ? (' · ' + esc(ev.title)) : '') + '</span>'
          + '<span class="ch">' + (ev.ms != null ? (Number(ev.ms).toFixed(0) + 'ms · ') : '')
          + '结果 ' + fmt(ev.result_chars || 0) + ' 字'
          + (ev.error ? (' · ' + esc(String(ev.error).slice(0, 60))) : '') + '</span></div>';
      }).join('') + '</div>';
    }
    if (rejected.length) {
      out += '<p class="ctxv2-brief bad">' + esc(rejected.map(function (x) {
        var _reason = x.reason === 'invalid_args'
          ? '参数不是合法 JSON（模型工具调用不完整）' : (x.reason || '');
        return (x.name || 'save_memory') + '：' + _reason;
      }).join(' / ')) + '</p>';
    }
    var _raw = String(c.rec.reply || '').trim();
    if (_raw) {
      out += '<div class="ctxv2-row" data-rawout="r4" title="点开在右侧看原始输出"><span class="no">输出</span>'
        + '<span class="ctxv2-role">原始</span><span class="tt">模型原始输出</span><span class="ch">' + fmt(_raw.length) + ' 字</span></div>';
    }
    return out;
  }
  function callMeta(c) {
    var model = c.rec.model || '';
    var provider = c.rec.provider || '';
    /* R2 的服务商是“规划模型”的服务商，不是 web_search 的搜索服务商；
       搜索服务商在下面的工具执行明细里单独显示，避免两件事混在一行。 */
    var label = c.type === 'r2' ? '规划模型服务商'
      : (c.type === 'r1' ? '检索规划服务商' : '主回复服务商');
    return '<span>' + label + ' ' + esc(provider || '—') + '</span>'
      + '<span>模型 ' + esc(model || '—') + '</span>'
      + '<span>' + fmt(c.u.p) + ' 入 / ' + fmt(c.u.c) + ' 出</span>'
      + '<span>' + (c.elapsed ? c.elapsed.toFixed(1) + 's' : '—') + '</span>';
  }
  function attemptsHtml(m) {
    var rows = [];
    m.calls.forEach(function (c) {
      (c.attempts || []).forEach(function (a, i) {
        var ok = a && a.ok !== false;
        rows.push('<div class="ctxv2-at"><span class="st ' + (ok?'ok':'fail') + '">' + (ok?'成功':'失败') + '</span>'
          + '<b>' + esc(c.title) + '</b>' + (i ? ' · 第 ' + (i+1) + ' 次' : '')
          + ' · ' + esc((a && a.provider) || c.rec.provider || '') + ' / ' + esc((a && a.model) || c.rec.model || '')
          + '<span class="ms">' + ((a && a.ms != null) ? Number(a.ms).toFixed(2) + 's' : '—') + '</span>'
          + (a && a.error ? '<span class="err">' + esc(String(a.error).slice(0,120)) + '</span>' : '')
          + '</div>');
      });
    });
    if (!rows.length) rows.push('<div class="ctxv2-at"><span class="st">—</span>没有 attempt 明细（老记录）</div>');
    return '<div class="ctxv2-attempts">' + rows.join('') + '</div>';
  }
  function timingHtml(m) {
    var max = Math.max.apply(null, m.calls.map(function(c){return c.elapsed;}).concat([1]));
    return '<div class="ctxv2-timing"><div class="hd u-pointer" data-timing-toggle="1">'
      + '<b>⏱ 本轮耗时与失败 / 换家</b>'
      + '<span class="badge">总 ' + m.total.secs.toFixed(1) + 's</span>'
      + '<span class="ctxv2-timing-toggle">' + (state.timing ? '收起 ▴' : '展开明细 ▾') + '</span></div>'
      + '<div class="bd"' + (state.timing ? '' : ' hidden') + '>'
      + m.calls.map(function(c){
          var w = Math.max(2, Math.round(c.elapsed / max * 100));
          return '<div class="tr"><span>' + esc(c.title) + '</span><div class="bar"><i style="width:' + w + '%"></i></div><em>' + c.elapsed.toFixed(1) + 's</em></div>';
        }).join('')
      + attemptsHtml(m) + '</div></div>';
  }
  function rowsHtml(msgs) {
    var prev = 0;
    return '<div class="ctxv2-rows">' + msgs.map(function (msg, i) {
      var role = roleOf(msg);
      var ts = tsOf(msg);
      var gap = fmtGap(ts, prev);
      if (ts) prev = ts;
      var _kind = role === 'system' ? systemKinds(msg) : '';
      var _preview = _kind || msgText(msg).replace(/\s+/g,' ').slice(0,90) || toolCallsText(msg).slice(0,90) || '（空）';
      return '<div class="ctxv2-row" data-msg="' + i + '" title="' + esc(fmtTs(ts) || '无时间戳') + '"><span class="no">#' + (i+1) + '</span>'
        + '<span class="ctxv2-role ' + esc(role) + '">' + esc(role) + '</span>'
        + '<span class="tm">' + esc(fmtTs(ts) || '—') + (gap ? '<i>' + esc(gap) + '</i>' : '') + '</span>'
        + '<span class="tt' + (_kind ? ' syskind' : '') + '">' + esc(_preview) + '</span>'
        + '<span class="ch">' + fmt(msgText(msg).length) + ' 字</span></div>';
    }).join('') + '</div>';
  }
  function sysNoteHtml(line) {
    var t = String(line || '').replace(/\s+$/, '');
    if (!(/^【系统注[:：]/.test(t) || /^（注：还有\s*\d+\s*条相关知识/.test(t))) return '';
    var note = t.replace(/^【系统注[:：]\s*/, '').replace(/^（注：/, '').replace(/）$/, '');
    return '<span class="ctxv2-sysnote"><span class="tag">系统省略</span><span class="txt">'
      + note + '</span></span>';
  }
  function mdPretty(text) {
    var s = esc(String(text || ''));
    s = s.replace(/\*\*(.+?)\*\*/g, '<b>$1</b>');
    return '<div class="ctxv2-pretty">' + s.split('\n').map(function (line) {
      var t = line.replace(/\s+$/, '');
      if (!t) return '<div class="blank"></div>';
      var _sn = sysNoteHtml(t);
      if (_sn) return _sn;
      if (/^\s*[-*]\s+/.test(t)) return '<div class="li">• ' + t.replace(/^\s*[-*]\s+/, '') + '</div>';
      if (/^\s*#{1,4}\s+/.test(t)) return '<div class="hh">' + t.replace(/^\s*#{1,4}\s+/, '') + '</div>';
      return '<div>' + t + '</div>';
    }).join('') + '</div>';
  }
  function hitMeta(it, rank) {
    var bits = [fmt(it.chars || 0) + ' 字'];
    if (rank != null) bits.push('排名 ' + rank);
    if (it.cos != null) bits.push('余弦 ' + Number(it.cos).toFixed(2));
    else if (it.exact) bits.push('字面锁定');
    if (it.where) bits.push(it.where + (it.score != null ? (' · ' + it.score + ' 分') : ''));
    if (it.note) bits.push(String(it.note));
    if (it.truncated) bits.push('✂ 已截断');
    return bits.join(' · ');
  }
  function hitRow(it, rank) {
    var id = it.id == null ? '' : String(it.id);
    return '<div class="ctxv2-inj" data-inj="' + esc(id) + '"><span class="hid">#' + esc(id || '?') + '</span>'
      + '<span class="tt"><b>' + esc(it.category || it.cat || '知识库') + '</b> · ' + esc(it.title || '') + '</span>'
      + '<span class="ch">' + esc(hitMeta(it, rank)) + '</span>'
      + '<button class="ctxv2-kb" data-kb="' + esc(id) + '">去知识库改</button></div>';
  }
  function findInj(m, id) {
    var all = [];
    var inj = m.kbInject || {};
    ['profiles','digests'].forEach(function (k) { (inj[k]||[]).forEach(function (x) { all.push(x); }); });
    (m.kbHits||[]).forEach(function (x) { all.push(x); });
    ((m.kbPlan||{}).coarse||[]).forEach(function (x) { all.push(x); });
    ((m.kbPlan||{}).filtered_items||[]).forEach(function (x) { all.push(x); });
    (m.kbDroppedItems||[]).forEach(function (x) { all.push(x); });
    return all.filter(function (x) { return String(x.id) === String(id); })[0];
  }
  function injectHtml(m) {
    var inj = m.kbInject || {};
    var prof = inj.profiles || [], dig = inj.digests || [];
    var hits = m.kbHits || [];
    var injChars = prof.concat(dig).reduce(function(s,x){ return s + (parseInt(x.chars,10)||0); }, 0);
    var hitChars = hits.reduce(function(s,x){ return s + (parseInt(x.chars,10)||0); }, 0);
    var stats = '<div class="ctxv2-stats"><b>检索注入统计</b>'
      + '<span>画像 ' + prof.length + ' 条</span><span>动态 ' + dig.length + ' 条</span>'
      + '<span>知识库命中 ' + hits.length + ' 条</span>'
      + '<span>注入合计 <b>' + fmt(injChars + hitChars) + '</b> 字</span>'
      + '<span>预算上限 ' + fmt(m.kbBudget) + ' 字</span>'
      + (m.kbDropped ? '<span class="bad">预算丢弃 ' + fmt(m.kbDropped) + ' 条</span>' : '')
      + '</div>';
    var out = stats;
    if (!prof.length && !dig.length && !hits.length) out += '<p class="ctxv2-note">本轮没有检索注入 / 画像动态。</p>';
    if (prof.length) out += '<div class="ctxv2-grp">人物画像 · 这一轮注入了谁 <span>照旧注入 · 不依赖检索</span></div>' + prof.map(function(x){return hitRow(x);}).join('');
    if (dig.length) out += '<div class="ctxv2-grp">群成员动态 · 这些人最近在干嘛 <span>照旧注入 · 不依赖检索</span></div>' + dig.map(function(x){return hitRow(x);}).join('');
    if (hits.length) out += '<div class="ctxv2-grp">知识库命中 <span>点条目预览 / 去知识库改</span></div>' + hits.map(function(x,i){return hitRow(x, x.rank || i+1);}).join('');
    if (m.kbDropped) {
      var ditems = m.kbDroppedItems || [];
      out += '<details class="ctxv2-drop"><summary>预算丢弃 ' + fmt(m.kbDropped) + ' 条 ▸ 展开</summary>'
        + (ditems.length ? ditems.map(function(x){return hitRow(x);}).join('')
          : (m.kbDroppedIds.length ? '<div class="ctxv2-note">#' + m.kbDroppedIds.join(' · #') + '</div>' : '<div class="ctxv2-note">只记了数量，没记是哪几条</div>'))
        + '</details>';
    }
    var fi = (m.kbPlan || {}).filtered_items || [];
    if (fi.length) {
      out += '<details class="ctxv2-drop"><summary>分数下限 ' + ((m.kbPlan.min_cos != null) ? Number(m.kbPlan.min_cos).toFixed(2) : '阈值')
        + ' 砍掉 ' + fmt(fi.length) + ' 条 ▸ 展开</summary>'
        + '<p class="ctxv2-note">余弦低于阈值且不是精确锁定 → 没进 prompt；点开可看内容 / 去知识库。</p>'
        + fi.map(function(x,i){ return hitRow(x, i+1); }).join('') + '</details>';
    }
    return out;
  }
  function planHitsHtml(m) {
    var plan = m.kbPlan || {};
    var co = plan.coarse || [];
    var fi = plan.filtered_items || [];
    var chars = co.reduce(function(s,x){ return s + (parseInt(x.chars,10)||0); }, 0);
    var out = '<div class="ctxv2-stats"><b>粗检索</b><span>' + co.length + ' 条候选</span>'
      + '<span>合计 ' + fmt(chars) + ' 字</span>'
      + (plan.coarse_error ? '<span class="bad">粗检索失败</span>' : '')
      + (fi.length ? '<span>分数下限砍掉 ' + fi.length + ' 条</span>' : '') + '</div>'
      + '<p class="ctxv2-note">本地关键词匹配（无模型 / 无向量）· 候选全文给规划器，<b>不注入主模型</b>。</p>';
    out += co.length ? co.map(function(x,i){ return hitRow(x, i+1); }).join('')
      : '<p class="ctxv2-note">这次没有粗检索候选（老记录，或本地没匹配到）。</p>';
    if (fi.length) {
      out += '<details class="ctxv2-drop"><summary>分数下限 ' + ((plan.min_cos != null) ? Number(plan.min_cos).toFixed(2) : '阈值')
        + ' 砍掉 ' + fi.length + ' 条 ▸ 展开</summary>'
        + fi.map(function(x,i){ return hitRow(x, i+1); }).join('') + '</details>';
    }
    return out;
  }
  function planOutHtml(m) {
    var plan = m.kbPlan || {};
    var qs = (plan.queries || []).filter(function (q) { return String(q || '').trim(); });
    var hard = plan.hard || [];
    var need = (plan.need === true) ? 'need=true' : (plan.need === false ? 'need=false' : '无结论');
    var raw = String(plan.raw || '');
    var out = '<div class="ctxv2-stats"><b>检索语句输出</b><span>' + need + '</span>'
      + '<span>' + qs.length + ' 条检索语句</span>'
      + (hard.length ? '<span>硬命中 ' + hard.length + ' 条</span>' : '')
      + (plan.error ? '<span class="bad">规划器失败</span>' : '') + '</div>';
    out += '<div class="ctxv2-inj" data-planout="all"><span class="hid">输出</span>'
      + '<span class="tt"><b>模型输出 · 检索语句</b> · ' + esc(need)
      + (qs.length ? (' · ' + qs.length + ' 条语句') : ' · 无检索语句') + '</span>'
      + '<span class="ch">' + fmt(raw.length) + ' 字</span></div>';
    if (plan.error) out += '<p class="ctxv2-note bad">规划器失败：' + esc(String(plan.error).slice(0, 200)) + '</p>';
    return out;
  }
  function providerLabel(ev) {
    ev = ev || {};
    var raw = String(ev.provider || '').trim();
    var map = {tavily: 'Tavily', exa: 'Exa', parallel: 'Parallel', model: '模型链'};
    var label = map[raw.toLowerCase()] || raw;
    if (ev.search_model) {
      label = (label ? (label + ' · ') : '') + String(ev.search_model);
    }
    return label;
  }
  function toolArgs(tc) {
    var a = String(tc.args || '');
    try { return JSON.stringify(JSON.parse(a), null, 2); } catch (e) { return a; }
  }
  function toolResult(tc, c) {
    var raw = c.toolResults[tc.id] || '';
    if (!raw) return '';
    var o = null, end = -1;
    try { o = JSON.parse(raw); } catch (e) {
      end = raw.lastIndexOf('}');
      if (end > 0) { try { o = JSON.parse(raw.slice(0, end + 1)); } catch (e2) { o = null; } }
    }
    if (o && typeof o === 'object' && o.text != null) {
      var extra = end > 0 ? raw.slice(end + 1).trim() : '';
      return String(o.text) + (extra ? ('\n\n' + extra) : '');
    }
    if (o && typeof o === 'object') return JSON.stringify(o, null, 2);
    return raw;
  }
  function toolListHtml(c) {
    if (!c.toolCalls || !c.toolCalls.length) return '<p class="ctxv2-note">这一轮没有工具调用。</p>';
    var rows = [];
    c.toolCalls.forEach(function (tc, i) {
      var ev = tc.event || (c.events && c.events[i]) || {};
      var _prov = providerLabel(ev);
      var status = ev.ms != null
        ? ((ev.ok === false ? '失败' : '成功') + ' · ' + Number(ev.ms).toFixed(0) + 'ms')
        : '耗时未记录';
      if (_prov) status += ' · 搜索商 ' + _prov;
      var args = String(tc.args || '');
      var res = toolResult(tc, c);
      rows.push('<div class="ctxv2-row" data-tool="call:' + i + '"><span class="no">#' + (i*2+1) + '</span>'
        + '<span class="ctxv2-role tool">调用</span>'
        + '<span class="tt">' + esc(tc.name) + ' · ' + esc(args.replace(/\s+/g,' ').slice(0, 90) || '（无参数）') + '</span>'
        + '<span class="ch">' + fmt(args.length) + ' 字</span></div>');
      rows.push('<div class="ctxv2-row" data-tool="result:' + i + '"><span class="no">#' + (i*2+2) + '</span>'
        + '<span class="ctxv2-role toolret">返回</span>'
        + '<span class="tt">' + esc(tc.name) + ' · ' + esc(status) + ' · ' + esc((res || '（无结果记录）').replace(/\s+/g,' ').slice(0, 70)) + '</span>'
        + '<span class="ch">' + fmt((res || '').length) + ' 字</span></div>');
    });
    return '<p class="ctxv2-note">工具调用按「调用 / 返回」两条列出；点条目在右侧看完整内容。</p>'
      + '<div class="ctxv2-rows">' + rows.join('') + '</div>';
  }
  function toolDetail(c, insp) {
    var key = String(insp.key || '');
    var m = /^(call|result):(\d+)$/.exec(key) || [];
    var idx = parseInt(m[2] || '0', 10);
    var tc = (c.toolCalls || [])[idx];
    if (!tc) return null;
    var isResult = m[1] === 'result';
    var ev = tc.event || (c.events && c.events[idx]) || {};
    var prov = providerLabel(ev);
    var status = ev.ms != null ? ((ev.ok === false ? '失败' : '成功') + ' · ' + Number(ev.ms).toFixed(0) + 'ms') : '耗时未记录';
    var result = toolResult(tc, c);
    var parsedArgs = null;
    try { parsedArgs = JSON.parse(String(tc.args || '')); } catch (e) { parsedArgs = null; }
    var provLine = (tc.name === 'web_search')
      ? ('\n搜索服务商：' + (prov || '未记录（这条记录生成于新版本前）'))
      : '';
    var pretty = isResult
      ? ('工具：' + tc.name + provLine + '\n状态：' + status + '\n\n' + (result || '（结果没有记录）'))
      : ('工具：' + tc.name + provLine + '\n调用 ID：' + (tc.id || '') + '\n状态：' + status
         + '\n\n调用参数：\n' + (parsedArgs != null ? JSON.stringify(parsedArgs, null, 2) : String(tc.args || '')));
    var jsonObj;
    if (isResult) {
      var parsedRes = null;
      try { parsedRes = JSON.parse(c.toolResults[tc.id] || ''); } catch (e) { parsedRes = null; }
      jsonObj = parsedRes != null ? parsedRes : {result: result};
      if (prov) jsonObj = Object.assign({provider: prov}, jsonObj);
    } else {
      jsonObj = parsedArgs != null ? parsedArgs : {arguments: String(tc.args || '')};
    }
    return {tc: tc, isResult: isResult, pretty: pretty, jsonObj: jsonObj, status: status, provider: prov};
  }
  function toolEventHtml(c) {
    var ev = (c.events && c.events.length ? c.events : c.rec.tool_events) || [];
    if (!ev.length) return '';
    return '<div class="ctxv2-tev"><b>工具耗时</b>' + ev.map(function(x, i){
      var _p = providerLabel(x);
      return '<span data-tevrow="' + i + '" title="点开看这条工具事件的完整记录">' + esc(x.name) + (_p ? (' · ' + esc(_p)) : '')
        + ' · ' + (x.ms != null ? Number(x.ms).toFixed(0) + 'ms' : '未记录')
        + ' · ' + (x.ok ? '成功' : '失败') + '</span>';
    }).join('') + '</div>';
  }
  function splitSharedPrefix(msgs) {
    /* R2/R4 的共享前缀是一整条 user 消息；拆成「群聊背景 / 压缩备忘 / 细检索 / 当前问题」，
       避免 2 条大消息把摘要和细检索藏在同一行里，看起来像没带。 */
    if (!msgs || msgs.length !== 2 || !msgs[1] || msgs[1].role !== 'user') { return msgs; }
    var c = String(msgs[1].content || '');
    var marks = [
      ['【第一部分 · 群里最近的聊天（按时间顺序）】', '群聊背景'],
      ['【这段对话之前聊过的内容（已压缩成备忘）】', '压缩备忘'],
      ['【完整上下文对话内容】', '检索上下文'],
      ['【细检索 / 知识库注入】', '细检索 / 知识库'],
      ['【当前用户问题】', '当前用户问题']
    ];
    var hits = [];
    marks.forEach(function (mk) {
      var at = c.indexOf(mk[0]);
      if (at >= 0) hits.push({ at: at, tag: mk[0], label: mk[1] });
    });
    if (!hits.length) { return msgs; }
    hits.sort(function (a, b) { return a.at - b.at; });
    var out = [msgs[0]];
    hits.forEach(function (h, i) {
      var end = i + 1 < hits.length ? hits[i + 1].at : c.length;
      var body = c.slice(h.at, end).trim();
      if (body) out.push({ role: 'system', content: '《' + h.label + '》\n' + body });
    });
    return out;
  }
  function fullMessages(m, kind, tab) {
    var msgs;
    if (kind === 'plan') msgs = (m.plan ? m.plan.msgs : []);
    else {
      var idx = parseInt(kind, 10);
      var call = m.calls.filter(function(c){ return c.idx === idx; })[0] || m.calls[0] || {};
      msgs = call.msgs || [];
      msgs = splitSharedPrefix(msgs);
    }
    if (tab === 'full') {
      var _fr = kind === 'plan' ? (m.plan || {}) : ((m.calls.filter(function(c){return c.idx === parseInt(kind,10);})[0] || {}).rec || {});
      var _ft = String(_fr.full_context || '').trim();
      var _ftHtml = _ft ? esc(_ft).split('\n').map(function (line) {
        var t = line.replace(/\s+$/, '');
        return sysNoteHtml(t) || line;
      }).join('\n') : '';
      return {title:'本轮检索上下文 · 未截断原文',
        body: _ft ? '<pre class="ctxv2-pre">' + _ftHtml + '</pre>'
          : '<p class="ctxv2-brief">这条记录没有保存完整检索原文。</p>'};
    }
    var body = '';
    if (tab === 'pretty') {
      var _prev = 0;
      body = msgs.map(function(msg,i){
        var role = roleOf(msg), txt = msgText(msg) || toolCallsText(msg);
        var _sysKind = role === 'system' ? systemKinds(msg) : '';
        var _dispRole = (role === 'system' && _sysKind) ? 'system · ' + _sysKind : role;
        var ts = tsOf(msg), gap = fmtGap(ts, _prev); if (ts) _prev = ts;
        return '<div class="ctxv2-fullmsg" data-full-msg="' + i + '"><span class="no">#' + (i+1) + '</span><span class="ctxv2-role ' + esc(role) + '">' + esc(_dispRole) + '</span>'
          + '<span class="tm">' + esc(fmtTs(ts) || '—') + (gap ? ' <i>' + esc(gap) + '</i>' : '') + '</span>'
          + '<pre>' + esc(txt) + '</pre></div>';
      }).join('');
    } else if (tab === 'raw') {
      var _prevRaw = 0;
      var _rawLines = msgs.map(function(msg,i){
        var ts = tsOf(msg), gap = fmtGap(ts, _prevRaw); if (ts) _prevRaw = ts;
        var _rawKind = roleOf(msg) === 'system' ? systemKinds(msg) : '';
        return '===== #' + (i+1) + ' · ' + roleOf(msg) + (_rawKind ? ' · ' + _rawKind : '')
          + (ts ? (' · ' + fmtTs(ts) + (gap ? ' (' + gap + ')' : '')) : '') + ' =====\n'
          + (msgText(msg) || toolCallsText(msg));
      });
      if (kind !== 'plan' && m.message && m.message.ts) {
        _rawLines.push('===== 本轮输出时间 · ' + fmtTs(m.message.ts) + ' =====');
      }
      body = '<pre class="ctxv2-pre">' + esc(_rawLines.join('\n\n')) + '</pre>';
    } else if (tab === 'req') {
      var _rec = kind === 'plan' ? (m.plan || {}) : ((m.calls.filter(function(c){return c.idx === parseInt(kind,10);})[0] || {}).rec || {});
      body = '<pre class="ctxv2-pre">' + esc(JSON.stringify({request:_rec.request || null, messages:msgs}, null, 2)) + '</pre>'
        + (!_rec.request ? '<p class="ctxv2-note">这条老记录没有保存请求元信息（request）；新记录会有 model / temperature / tools schema。</p>' : '');
    } else {
      body = '<pre class="ctxv2-pre">' + esc(JSON.stringify(msgs, null, 2)) + '</pre>';
    }
    return {title:'本轮完整请求上下文 · ' + msgs.length + ' 条', body:body};
  }
  function render(d, rid, preferKind) {
    state.call = 0; state.tab = 'ctx'; state.insp = null; state.timing = false;
    state.repaint = paint;   /* kbLogHtml 加载完收录日志后重绘右栏 */
    var m = build(d);
    /* 原始检索排在链首，但默认仍打开第一张模型调用卡，不让系统预取抢焦点。 */
    var _firstModel = -1;
    m.calls.forEach(function (x, i) { if (_firstModel < 0 && x.type !== 'retrieval') { _firstModel = i; } });
    if (_firstModel >= 0) { state.call = _firstModel; }
    /* 从列表/用量/收录日志点进来时，停在用户点的那一轮；不再永远回 R1。 */
    if (preferKind) {
      var _want = String(preferKind);
      var _kinds = {kbplan:'r1', toolplan:'r2', reply:'r3', memory_judge:'r4', memory_close:'r4'};
      var _type = _kinds[_want] || '';
      if (_type) {
        for (var _i = 0; _i < m.calls.length; _i++) {
          if (m.calls[_i].type === _type) { state.call = _i; break; }
        }
      }
    }
    var modal = $('#prModal');
    if (modal) modal.classList.add('ctx-v2');
    if ($('#prModalTitle')) $('#prModalTitle').textContent = '这一轮的上下文 · '
      + m.modelCalls + ' 次模型调用' + (m.hasExec ? (' + ' + m.execCount + ' 次工具执行') : '');
    if ($('#prModalSub')) $('#prModalSub').textContent = rid + (m.message ? (' · 群消息来自 ' + (m.message.speaker || '')) : '');
    if ($('#prModalMeta')) $('#prModalMeta').textContent = fmt(m.total.p) + ' 入 / ' + fmt(m.total.c) + ' 出 tok · '
      + m.total.msgs + ' 条消息 · ' + fmt(m.total.chars) + ' 字 · ' + m.total.secs.toFixed(1) + 's';
    if ($('#prModalFoot')) $('#prModalFoot').textContent = '记录：' + rid;
    var body = $('#prModalBody');
    if (!body) return;
    if (!m.calls.length) {
      /* 极端：只有后台事件（summary/probe…），没有 R1~R4 —— 不给空链/不崩 */
      patchHtml(body, ('<div class="ctxv2-empty">这条请求只有后台事件 / 原始检索，没有主链模型调用。'
        + (m.bgCount ? '（' + esc(m.backgrounds.map(function (x) { return x.label; }).join(' / ')) + '）' : '')
        + '</div>'))

;
      return;
    }

    function callOfIndex(i) { return m.calls[i] || m.calls[0]; }
    function paint() {
      /* 重绘整个弹窗时保留滚动位置：否则点左栏条目会跳回顶部。 */
      var _scrollHost = body.closest('.modal-bd');
      var _hostTop = _scrollHost ? _scrollHost.scrollTop : 0;
      var _oldCard = body.querySelector('.ctxv2-card-b');
      var _cardTop = _oldCard ? _oldCard.scrollTop : 0;
      var _oldInsp = body.querySelector('.ctxv2-insp-b');
      var _inspTop = _oldInsp ? _oldInsp.scrollTop : 0;
      var c = callOfIndex(state.call);
      var tabs;
      if (c.type === 'retrieval') {
        tabs = [['ctx','检索明细'],['json','原始 JSON']];
      } else if (c.type === 'r1') {
        tabs = [['ctx','实际上下文'],['hits','粗检索'],['out','检索语句输出']];
      } else if (c.type === 'r2') {
        tabs = [['ctx','实际上下文'],['plan','规划与执行'],['out','模型原始输出']];
      } else if (c.type === 'r4') {
        tabs = [['ctx','实际上下文'],['mem','记忆判断'],['out','模型原始输出']];
      } else if (c.type === 'bg') {
        tabs = [['ctx','实际上下文'],['out','模型输出']];
      } else if (c.isToolRound) {
        tabs = [['ctx','实际上下文'],['inject','检索注入'],['tool','工具调用']];
      } else {
        tabs = [['ctx','实际上下文'],['inject','检索注入'],['out','模型输出']];
      }
      /* 有未截断副本时多给一个“完整检索原文”页；这不是整个模型请求，
         只是 retrieval 上下文（一/二部分）的未截断副本。完整请求看 ctx / 请求 JSON。 */
      if (c.rec && c.rec.full_context) tabs.push(['full', '完整检索原文']);
      var left = '';
      if (state.tab === 'full' && c.rec && c.rec.full_context) {
        var _leftFull = esc(String(c.rec.full_context)).split('\n').map(function (line) {
          var t = line.replace(/\s+$/, '');
          return sysNoteHtml(t) || line;
        }).join('\n');
        left = '<p class="ctxv2-note">这是检索上下文（第一部分/第二部分）的未截断副本，不是整个模型请求；完整请求看「实际上下文」或「请求 JSON」。</p>'
          + '<pre class="ctxv2-pre">' + _leftFull + '</pre>';
      }
      else if (state.tab === 'ctx' && c.type === 'retrieval') left = retrievalPanel(c);
      else if (state.tab === 'json' && c.type === 'retrieval') {
        left = '<pre class="ctxv2-pre">' + esc(JSON.stringify(c.retrieval || {}, null, 2)) + '</pre>';
      }
      else if (state.tab === 'ctx') left = rowsHtml(c.msgs);
      else if (state.tab === 'inject') left = injectHtml(m);
      else if (state.tab === 'hits') left = planHitsHtml(m);
     else if (state.tab === 'plan' && c.type === 'r2') {
        left = toolRunHtml(c);      /* 🔴 2026-12-06：三块碎信息合成一条人话清单 */
      } else if (state.tab === 'mem') left = memoryHtml(c);
      else if (state.tab === 'tool') left = toolListHtml(c);
      else if (c.type === 'r1' && state.tab === 'out') left = planOutHtml(m);
      else if (state.tab === 'out') {
        if (c.type === 'r2' && (c.planned || []).length) {
          left = '<pre class="ctxv2-pre">' + esc(nativeToolRaw(c)) + '</pre>';
        } else {
          left = c.replyText.trim()
            ? '<div class="ctxv2-out">' + esc(c.replyText) + '</div>'
            : '<p class="ctxv2-brief">没有输出</p>';
        }
      }
      var insp = state.insp;
      var right = '<div class="ctxv2-empty">👈 点左侧条目 / 完整请求<br>这里看完整消息；「完整检索原文」只包含检索上下文</div>';
      if (insp && insp.kind === 'full') {
        var f = fullMessages(m, insp.call, insp.tab);
        var _tabs = [['pretty','美化'],['raw','原文'],['json','JSON']];
        var _selCall = insp.call === 'plan' ? null : m.calls.filter(function(c){return c.idx===parseInt(insp.call,10);})[0];
        var _selRec = insp.call === 'plan' ? (m.plan||{}) : ((_selCall||{}).rec||{});
        if (_selRec && _selRec.full_context) _tabs.unshift(['full','完整检索原文']);
        if (_selRec && _selRec.request) _tabs.push(['req','请求 JSON']);
        right = '<div class="ctxv2-tabs">' + _tabs.map(function(t){
          return '<button data-fulltab="' + t[0] + '"' + (t[0] === insp.tab ? ' class="on"' : '') + '>' + t[1] + '</button>';
        }).join('') + '</div><div class="ctxv2-full">' + f.body + '</div>';
      } else if (insp && insp.kind === 'retrieval-row') {
        right = retrievalDetail(c, insp, m);
      } else if (insp && insp.kind === 'planrow') {
        var pr = (c.planned || [])[insp.index] || {};
        var prTab = insp.tab === 'json' ? 'json' : 'pretty';
        var prBody = prTab === 'json'
          ? '<pre class="ctxv2-pre">' + esc(JSON.stringify(pr, null, 2)) + '</pre>'
          : '<div class="ctxv2-out">' + esc(JSON.stringify(pr.args != null ? pr.args : pr, null, 2)) + '</div>';
        right = '<div class="ctxv2-injmeta"><b>工具计划 · ' + esc(pr.name || '?') + '</b> · ' + esc(prTab === 'json' ? 'JSON' : '参数') + '</div>'
          + '<div class="ctxv2-tabs">' + [['pretty','参数'],['json','JSON']].map(function(t){
              return '<button data-insp-tab="' + t[0] + '"' + (t[0] === prTab ? ' class="on"' : '') + '>' + t[1] + '</button>';
            }).join('') + '</div>' + prBody;
      } else if (insp && insp.kind === 'execrow') {
        var er = (c.events || [])[insp.index] || {};
        var erPlan = (c.planned || [])[insp.index] || {};
        var erArgs = er.args != null ? er.args : erPlan.args;
        /* 🔴 2026-12-06（用户：「不要截断，有多少内容就完整展示」）：
           新记录：事件里直接存**全文**（llm/tool_exec.py 的 raw_text，无上限）；
           老记录：事件当年只存了前 2000 字 —— 从同一轮「主回复」请求的证据里把全文捞回来。 */
        var erFull = toolFullText(m, er, er.text);
        var erText = String(erFull || '');
        var erTotal = Number(er.raw_chars || er.result_chars || 0) || erText.length;
        var erTab = insp.tab === 'json' ? 'json' : 'pretty';
        /* 只有「全文捞不回来」这种极老记录才留一句说明（正常记录一个字都不提截断） */
        var erCut = (erTotal > 0 && erText.length > 0 && erText.length < erTotal)
          ? ('\n（这条老记录存于修复前，只留了前 ' + fmt(erText.length) + ' 字）')
          : '';
        var erName = er.name || erPlan.name || '';
        var erState = !er.name ? '没执行（只有计划）' : (er.ok === false ? '失败' : '成功');
        var erPretty = '工具：' + (erName || '?') + '\n状态：' + erState
          + (er.ms != null ? (' · ' + Number(er.ms).toFixed(0) + 'ms') : ' · 耗时未记录')
          + (erArgs != null ? ('\n\n调用参数：\n' + JSON.stringify(erArgs, null, 2)) : '')
          + '\n\n工具结果' + (erTotal ? ('（' + fmt(erTotal) + ' 字）') : '') + '：\n'
          + (erText || '（结果没有记录）') + erCut
          + (er.error ? ('\n\n错误：' + er.error) : '');
        var erJson = Object.assign({}, er);
        if (erArgs != null) { erJson.args = erArgs; }
        if (erText) { erJson.text = erText; }
        var erBody = erTab === 'json'
          ? '<pre class="ctxv2-pre">' + esc(JSON.stringify(erJson, null, 2)) + '</pre>'
          : '<pre class="ctxv2-pre">' + esc(erPretty) + '</pre>';
        right = '<div class="ctxv2-injmeta"><b>工具执行 · ' + esc(erName || '?') + '</b> · '
          + esc(erTab === 'json' ? 'JSON' : '记录')
          + (erTotal ? (' · 结果 ' + fmt(erTotal) + ' 字') : '') + '</div>'
          + '<div class="ctxv2-tabs">' + [['pretty','记录'],['json','JSON']].map(function(t){
              return '<button data-insp-tab="' + t[0] + '"' + (t[0] === erTab ? ' class="on"' : '') + '>' + t[1] + '</button>';
            }).join('') + '</div>' + erBody;
      } else if (insp && insp.kind === 'msg') {
        var msg = c.msgs[insp.index] || {};
        var mt = insp.tab || 'pretty';
        var mtext = msgText(msg) || toolCallsText(msg);
        if (mt === 'raw') mt = 'pretty';
        var mbody = mt === 'pretty' ? mdPretty(mtext)
          : '<pre class="ctxv2-pre">' + esc(JSON.stringify(msg, null, 2)) + '</pre>';
        var _mts = tsOf(msg), _mgap = fmtGap(_mts, insp.index > 0 ? tsOf(c.msgs[insp.index-1]) : 0);
        right = '<div class="ctxv2-injmeta"><span class="ctxv2-role ' + esc(roleOf(msg)) + '">' + esc(roleOf(msg)) + '</span>'
          + ' · ' + fmt(mtext.length) + ' 字'
          + (_mts ? (' · ' + esc(fmtTs(_mts)) + (_mgap ? ' · ' + esc(_mgap) : '')) : ' · 无时间戳') + '</div>'
          + '<div class="ctxv2-tabs">' + [['pretty','美化'],['json','JSON']].map(function(t){
              return '<button data-insp-tab="' + t[0] + '"' + (t[0] === mt ? ' class="on"' : '') + '>' + t[1] + '</button>';
            }).join('') + '</div>' + mbody;
      } else if (insp && insp.kind === 'inj') {
        var ij = insp.item || {};
        var itxt = String(ij.text || '');
        var jt = insp.tab || 'pretty';
        if (jt === 'raw') jt = 'pretty';
        var jbody = jt === 'pretty' ? (itxt ? mdPretty(itxt) : '<div class="ctxv2-note">加载中…</div>')
          : '<pre class="ctxv2-pre">' + esc(JSON.stringify(ij, null, 2)) + '</pre>';
        right = '<div class="ctxv2-injmeta">#' + esc(ij.id) + ' · ' + esc(ij.category || ij.cat || '') + ' · ' + esc(ij.title || '')
          + (ij.cos != null ? ' · 余弦 ' + Number(ij.cos).toFixed(2) : (ij.exact ? ' · 字面锁定' : ''))
          + (ij.rank != null ? ' · 排名 ' + ij.rank : '') + '</div>'
          + '<div class="ctxv2-tabs">' + [['pretty','美化'],['json','JSON']].map(function(t){
              return '<button data-insp-tab="' + t[0] + '"' + (t[0] === jt ? ' class="on"' : '') + '>' + t[1] + '</button>';
            }).join('') + '</div>' + jbody
          + '<button class="ctxv2-kb" data-kb="' + esc(ij.id) + '">去知识库改</button>';
      } else if (insp && insp.kind === 'tool') {
        var td = toolDetail(c, insp);
        if (td) {
          var tt = insp.tab === 'json' ? 'json' : 'pretty';
          var tbody = tt === 'json'
            ? '<pre class="ctxv2-pre">' + esc(JSON.stringify(td.jsonObj, null, 2)) + '</pre>'
            : mdPretty(td.pretty);
          right = '<div class="ctxv2-injmeta"><b>' + esc(td.isResult ? '工具返回' : '工具调用') + ' · ' + esc(td.tc.name) + '</b>'
            + (td.provider ? (' · 搜索商 ' + esc(td.provider)) : '')
            + ' · ' + esc(td.status) + (td.tc.id ? (' · ' + esc(td.tc.id)) : '') + '</div>'
            + '<div class="ctxv2-tabs">' + [['pretty','美化'],['json','JSON']].map(function(t){
                return '<button data-insp-tab="' + t[0] + '"' + (t[0] === tt ? ' class="on"' : '') + '>' + t[1] + '</button>';
              }).join('') + '</div>' + tbody;
        }
      } else if (insp && insp.kind === 'memrow') {
        var mev = (c.memEvents || [])[insp.index] || {};
        var mt = insp.tab === 'json' ? 'json' : 'pretty';
        var mpretty = '工具：' + (mev.name || 'save_memory')
          + '\n状态：' + (mev.ok === false ? '失败' : '成功')
          + (mev.title ? ('\n标题：' + mev.title) : '')
          + (mev.ms != null ? ('\n耗时：' + Number(mev.ms).toFixed(0) + 'ms') : '')
          + '\n参数 ' + fmt(mev.args_chars || 0) + ' 字 · 结果 ' + fmt(mev.result_chars || 0) + ' 字'
          + (mev.error ? ('\n错误：' + mev.error) : '');
        var mjson = Object.assign({}, mev);
        var mk = state.kbLog && state.kbLog[String(c.rec.request_id || '')];
        if (mk) { mjson.kb_log = mk; }
        var mbody2 = mt === 'json'
          ? '<pre class="ctxv2-pre">' + esc(JSON.stringify(mjson, null, 2)) + '</pre>'
          : '<pre class="ctxv2-pre">' + esc(mpretty) + '</pre>';
        right = '<div class="ctxv2-injmeta"><b>记忆工具 · ' + esc(mev.name || 'save_memory') + '</b>'
          + ' · ' + esc(mev.ok === false ? '失败' : '成功') + '</div>'
          + '<div class="ctxv2-tabs">' + [['pretty','记录'],['json','JSON']].map(function(t){
              return '<button data-insp-tab="' + t[0] + '"' + (t[0] === mt ? ' class="on"' : '') + '>' + t[1] + '</button>';
            }).join('') + '</div>' + mbody2
          + (mt === 'pretty' ? ('<div class="u-mt3"><b>实际写入 / 收录日志</b></div>' + kbLogHtml(c.rec.request_id)) : '');
      } else if (insp && insp.kind === 'tevrow') {
        var tev = (c.rec.tool_events || [])[insp.index] || {};
        var tt2 = insp.tab === 'json' ? 'json' : 'pretty';
        var tpretty = '工具：' + (tev.name || '?')
          + '\n状态：' + (tev.ok === false ? '失败' : '成功')
          + (tev.title ? ('\n标题：' + tev.title) : '')
          + (tev.ms != null ? ('\n耗时：' + Number(tev.ms).toFixed(0) + 'ms') : '')
          + '\n参数 ' + fmt(tev.args_chars || 0) + ' 字 · 结果 ' + fmt(tev.result_chars || 0) + ' 字'
          + (tev.args != null ? ('\n\n调用参数：\n' + JSON.stringify(tev.args, null, 2)) : '')
          + (tev.text ? ('\n\n工具结果：\n' + tev.text) : '')
          + (tev.error ? ('\n错误：' + tev.error) : '');
        var tjson = Object.assign({}, tev);
        var tk = state.kbLog && state.kbLog[String(c.rec.request_id || '')];
        if (tk) { tjson.kb_log = tk; }
        var tbody2 = tt2 === 'json'
          ? '<pre class="ctxv2-pre">' + esc(JSON.stringify(tjson, null, 2)) + '</pre>'
          : '<pre class="ctxv2-pre">' + esc(tpretty) + '</pre>';
        right = '<div class="ctxv2-injmeta"><b>工具事件 · ' + esc(tev.name || '?') + '</b>'
          + ' · ' + esc(tev.ok === false ? '失败' : '成功') + '</div>'
          + '<div class="ctxv2-tabs">' + [['pretty','记录'],['json','JSON']].map(function(t){
              return '<button data-insp-tab="' + t[0] + '"' + (t[0] === tt2 ? ' class="on"' : '') + '>' + t[1] + '</button>';
            }).join('') + '</div>' + tbody2
          + (tt2 === 'pretty' ? ('<div class="u-mt3"><b>实际写入 / 收录日志</b></div>' + kbLogHtml(c.rec.request_id)) : '');
      } else if (insp && insp.kind === 'rawout') {
        var _rawtxt = String(c.rec.reply || '');
        var _native = c.type === 'r2' && !_rawtxt.trim() && ((c.planned || []).length || (c.events || []).length);
        if (_native) { _rawtxt = nativeToolRaw(c); }
        right = '<div class="ctxv2-injmeta"><b>' + (_native ? '模型工具调用' : '模型原始输出') + '</b>'
          + (_native ? (' · ' + fmt((c.planned || []).length) + ' 个工具调用') : (' · ' + fmt(_rawtxt.length) + ' 字')) + '</div>'
          + '<pre class="ctxv2-pre">' + esc(_rawtxt || '（没有记录原始输出）') + '</pre>';
      } else if (insp && insp.kind === 'planout') {
        var plan = m.kbPlan || {};
        var key = insp.key || 'judge';
        var qs = (plan.queries || []).filter(function(q){ return String(q||'').trim(); });
        var pt = insp.tab || 'pretty';
        var pretty = '', rawText = '', jsonObj = plan;
        if (key.indexOf('q:') === 0) {
          var qi = parseInt(key.slice(2), 10) || 0;
          var q = qs[qi] || '';
          pretty = '检索语句 ' + (qi+1) + '：' + q;
          rawText = q;
          jsonObj = {need: plan.need, query: q, index: qi + 1};
        } else if (key === 'hard') {
          pretty = '硬命中：' + ((plan.hard || []).join(' / ') || '（无）');
          rawText = JSON.stringify(plan.hard || [], null, 2);
          jsonObj = {need: plan.need, hard: plan.hard || []};
        } else if (key === 'raw') {
          pretty = String(plan.raw || '（本次没有原始返回）');
          rawText = pretty;
          jsonObj = plan;
        } else {
          pretty = '判断：' + String(plan.need) + '\n检索语句：' + (qs.length ? qs.join('\n') : '（无）')
            + (plan.hard && plan.hard.length ? ('\n硬命中：' + plan.hard.join(' / ')) : '');
          rawText = String(plan.raw || '');
          jsonObj = plan;
        }
        if (pt === 'raw') pt = 'pretty';
        var pbody = pt === 'pretty' ? mdPretty(pretty)
          : '<pre class="ctxv2-pre">' + esc(JSON.stringify(jsonObj, null, 2)) + '</pre>';
        right = '<div class="ctxv2-tabs">' + [['pretty','美化'],['json','JSON']].map(function(t){
          return '<button data-insp-tab="' + t[0] + '"' + (t[0] === pt ? ' class="on"' : '') + '>' + t[1] + '</button>';
        }).join('') + '</div>' + pbody;
      }
      /* tabs 必须在滚动容器外：它和左侧卡片 tabs 一样是固定顶栏，不能跟着正文滚。 */
      var _rightTabs = '';
      var _rightBody = right;
      var _tm = /<div class="ctxv2-tabs">[\s\S]*?<\/div>/.exec(right);
      if (_tm) { _rightTabs = _tm[0]; _rightBody = right.replace(_tm[0], ''); }
      var chain = m.calls.map(function(x){
        var _cm = (x.type === 'exec' || x.type === 'retrieval')
          ? esc(x.stateText || '')
          : (fmt(x.u.p) + ' 入 / ' + fmt(x.u.c) + ' 出 · ' + x.elapsed.toFixed(1) + 's'
             + ((x.empty || x.memError || x.planError || x.memSkipped
                 || x.type === 'r2' || x.type === 'bg'
                 || (x.memRejected && x.memRejected.length)) ? ' · ' + x.stateText : ''));
        return '<button class="ctxv2-node' + (x.idx === state.call ? ' on' : '') + (x.empty ? ' is-empty' : '')
          + (x.type === 'exec' ? ' is-exec' : '') + '" data-call="' + x.idx + '" data-stage="' + esc(x.stageKey) + '" title="' + esc(x.stateText || x.name || '') + '">'
          + '<span class="ct">' + esc(x.title) + '</span><span class="cm">' + _cm + '</span></button>';
      }).join('<span class="ctxv2-arrow">→</span>');
      /* A3：只在记录确有方案 A 证据（toolplan / memory_judge）时才提示 R4 缺失，且措辞中性；
         默认 off 的存量轮次不再被误标成「发送失败 / 老记录」。R2 缺失无法区分「没开」与「没记录」，不提示。 */
      var chainNotes = [];
      if (m.missingR4) {
        chainNotes.push('记忆判断未记录（本轮可能未执行 / 被跳过 / 未开启；不代表失败）');
      }
      var chainNoteHtml = chainNotes.length
        ? '<div class="ctxv2-chain-note">' + chainNotes.map(function (x) { return esc(x); }).join(' · ') + '</div>' : '';
      /* B6：后台记录不进链；单独一行，不计入「N 次模型调用」 */
      var bgHtml = m.bgCount
        ? '<div class="ctxv2-bg"><b>后台事件</b>（不占主链）：'
          + m.backgrounds.map(function (x) {
            return '<span class="ctxv2-badge">' + esc(x.label) + '</span>';
          }).join(' ') + '</div>'
        : '';
      var roleLabel = c.type === 'bg' ? '后台记录 · 不是主链调用'
        : c.type === 'r1' ? '先判断要不要查知识库'
        : c.type === 'retrieval' ? '系统预取 · 不是模型调用'
        : c.type === 'r2' ? '规划 + 执行（同一轮）'
        : c.type === 'exec' ? '工具执行层 · 不占模型轮次'
        : c.type === 'r4' ? (c.memOld ? '旧记忆收尾' : '判断要不要写记忆')
        : (c.isToolRound ? '工具调用轮' : '写最终回复');
      var metaHtml = c.type === 'exec' ? '<span class="ctxv2-meta">执行层 · 不消耗模型 token</span>'
        : c.type === 'retrieval' ? '<span class="ctxv2-meta">系统预取 · 不消耗模型 token</span>'
        : '<span class="ctxv2-meta">' + callMeta(c) + '</span>';
      var stateClass = c.empty ? ' is-empty' : ((c.memError || c.failed || c.planError) ? ' is-error' : '');
      var stateHtml = c.stateText
        ? '<span class="ctxv2-state' + stateClass + '">' + esc(c.stateText) + '</span>' : '';
      patchHtml(body, ('<div class="ctxv2-sum"><b>' + m.modelCalls + '</b><span>次模型调用</span>'
        + (m.hasExec ? '<b>' + m.execCount + '</b><span>次工具执行</span>' : '')
        + (m.bgCount ? '<b>' + m.bgCount + '</b><span>条后台事件</span>' : '')
        + '<b>' + m.total.msgs + '</b><span>条消息</span>'
        + '<b>' + fmt(m.total.p) + '</b><span>入 tok</span><b>' + fmt(m.total.c) + '</b><span>出 tok</span><b>' + m.total.secs.toFixed(1) + 's</b><span>总耗时</span></div>'
        + '<div class="ctxv2-chain">' + chain
        + chainNoteHtml + '</div>'
        + '<div class="ctxv2-chain-foot">发送成功后才会做记忆判断（失败则不执行）</div>'
        + bgHtml
        + timingHtml(m)
        + '<div class="ctxv2-grid' + (insp ? '' : ' no-insp') + '"><div><div class="ctxv2-card"><div class="ctxv2-card-h">'
        + '<span class="ctxv2-dot s-' + esc(c.stageKey) + '"></span>'
        + '<b>' + esc(c.title) + '</b>'
        + '<span class="ctxv2-badge">' + esc(roleLabel) + '</span>'
        + ((c.memError || c.failed || c.planError) ? '<span class="ctxv2-badge bad">失败</span>' : '')
        + stateHtml + metaHtml + '</div>'
        + '<div class="ctxv2-tabs">' + tabs.map(function(t){ return '<button data-tab="' + t[0] + '"' + (t[0]===state.tab?' class="on"':'') + '>' + t[1] + '</button>'; }).join('')
        /* 🔴 2026-12-06（用户第二次点名）：这颗入口**不许**再贴在滚动区里做吸顶条 ——
           条目会从它后面穿过去，正是他反复要求去掉的那种「横幅挂着、内容从底下穿」的破相。
           ⭐ 正确位置是**卡片头**（和 tabs 同一行、右对齐）：它和 tabs 一样在滚动容器外，
              滚动时永远看得见，也永远不会有任何东西从它后面过。 */
        + (state.tab === 'ctx' && c.msgs.length
            ? '<button class="ctxv2-fullbtn" data-full="' + c.idx + '" title="在右侧看这一轮完整的请求上下文（' + c.msgs.length + ' 条）">📄 完整请求上下文 · ' + c.msgs.length + ' 条 →</button>' : '')
        + '</div>'
        /* 工具耗时那行只有**别的卡片**还需要 —— r2 已经把它并进清单，不再重复一遍 */
        + '<div class="ctxv2-card-b">' + left + (c.type === 'r2' ? '' : toolEventHtml(c)) + '</div></div></div>'
        + '<aside class="ctxv2-inspector"><div class="ctxv2-card-h"><b>' + (insp && insp.kind==='full' ? '本轮完整请求上下文' : '详情') + '</b></div>'
        + _rightTabs + '<div class="ctxv2-insp-b">' + _rightBody + '</div></aside></div>'))


;
      var _newCard = body.querySelector('.ctxv2-card-b');
      var _newInsp = body.querySelector('.ctxv2-insp-b');
      if (_newCard && _cardTop) _newCard.scrollTop = _cardTop;
      if (_newInsp && _inspTop) _newInsp.scrollTop = _inspTop;
      if (_scrollHost) _scrollHost.scrollTop = _hostTop;
    }
    body.onclick = function (ev) {
      var t = ev.target;
      var timingEl = t.closest('[data-timing-toggle]');
      if (timingEl) { state.timing = !state.timing; paint(); return; }
      var callEl = t.closest('[data-call]');
      if (callEl) { state.call = parseInt(callEl.getAttribute('data-call'),10)||0; state.tab='ctx'; state.insp=null; paint(); return; }
      var tabEl = t.closest('[data-tab]');
      if (tabEl) { state.tab = tabEl.getAttribute('data-tab'); state.insp=null; paint(); return; }
      var fullEl = t.closest('[data-full]');
      if (fullEl) {
        var _fcall = m.calls.filter(function(c){return c.idx === parseInt(fullEl.getAttribute('data-full'),10);})[0] || {};
        state.insp = {kind:'full', call:fullEl.getAttribute('data-full'),
          tab: ((_fcall.rec || {}).full_context ? 'full' : 'pretty')};
        paint(); return;
      }
      var ft = t.closest('[data-fulltab]');
      if (ft && state.insp) { state.insp.tab = ft.getAttribute('data-fulltab'); paint(); return; }
      var ctxJumpEl = t.closest('[data-context-jump]');
      if (ctxJumpEl) {
        var _replyIdx = -1;
        m.calls.forEach(function (x) { if (_replyIdx < 0 && x.type === 'r3') { _replyIdx = x.idx; } });
        if (_replyIdx >= 0) {
          state.call = _replyIdx;
          state.tab = 'ctx';
          state.insp = {kind:'full', call:String(_replyIdx), tab:'pretty'};
          paint();
          setTimeout(function () {
            var rows = body.querySelectorAll('.ctxv2-fullmsg');
            for (var i = 0; i < rows.length; i++) {
              if (rows[i].textContent.indexOf('【第二部分') >= 0) {
                rows[i].classList.add('ctxv2-context-hit');
                rows[i].scrollIntoView({block:'center'});
                break;
              }
            }
          }, 50);
        }
        return;
      }
      var retRowEl = t.closest('[data-retrieval-row]');
      if (retRowEl) {
        var _rr = String(retRowEl.getAttribute('data-retrieval-row') || 'selected:0').split(':');
        state.insp = {kind:'retrieval-row', group:_rr[0] || 'selected', index:parseInt(_rr[1],10)||0, tab:'pretty'};
        paint(); return;
      }
      var planRowEl = t.closest('[data-planrow]');
      if (planRowEl) { state.insp = {kind:'planrow', index:parseInt(planRowEl.getAttribute('data-planrow'),10)||0, tab:'pretty'}; paint(); return; }
      var execRowEl = t.closest('[data-execrow]');
      if (execRowEl) { state.insp = {kind:'execrow', index:parseInt(execRowEl.getAttribute('data-execrow'),10)||0, tab:'pretty'}; paint(); return; }
      var memRowEl = t.closest('[data-memrow]');
      if (memRowEl) { state.insp = {kind:'memrow', index:parseInt(memRowEl.getAttribute('data-memrow'),10)||0, tab:'pretty'}; paint(); return; }
      var tevRowEl = t.closest('[data-tevrow]');
      if (tevRowEl) { state.insp = {kind:'tevrow', index:parseInt(tevRowEl.getAttribute('data-tevrow'),10)||0, tab:'pretty'}; paint(); return; }
      var toolEl = t.closest('[data-tool]');
      if (toolEl) { state.insp = {kind:'tool', key:toolEl.getAttribute('data-tool'), call:state.call, tab:'pretty'}; paint(); return; }
      var rawOutEl = t.closest('[data-rawout]');
      if (rawOutEl) { state.insp = {kind:'rawout', tab:'pretty'}; paint(); return; }
      var po = t.closest('[data-planout]');
      if (po) { state.insp = {kind:'planout', key:po.getAttribute('data-planout'), tab:'pretty'}; paint(); return; }
      var row = t.closest('[data-msg]');
      if (row) { state.insp = {kind:'msg', index:parseInt(row.getAttribute('data-msg'),10)||0, tab:'pretty'}; paint(); return; }
      var itab = t.closest('[data-insp-tab]');
      if (itab && state.insp) { state.insp.tab = itab.getAttribute('data-insp-tab'); paint(); return; }
      var kb = t.closest('[data-kb]');
      if (kb) {
        ev.stopPropagation();
        var id = kb.getAttribute('data-kb');
        try { closePromptModal(); } catch (e) {}
        setTimeout(function(){ try { if (window.kbOpenDeep) window.kbOpenDeep(id); } catch (e) {} }, 60);
        return;
      }
      var inj = t.closest('[data-inj]');
      if (inj) {
        var id2 = inj.getAttribute('data-inj');
        var it = findInj(m, id2);
        if (!it) return;
        state.insp = {kind:'inj', id:id2, item:it, tab:'pretty'};
        paint();
        if (!it.text) {
          /* 🔴 2026-12-06（审计 D-12）：这里原来有一条**裸 fetch** 退路（window.get 不在时才走）——
             没有超时、没有统一错误语义（后端返回非 JSON 就在 r.json() 抛，用户只看到「读不到」）。
             现在统一走 core 的 api()：30 秒超时 + 后端人话错误（这是几毫秒的读，不用加大 timeout）。 */
          var _p = api('/api/kb/' + encodeURIComponent(id2));
          _p.then(function(d){
            var it2 = (d && d.item) || null;
            if (!it2 || !state.insp || state.insp.kind !== 'inj' || String(state.insp.id) !== String(id2)) return;
            it.text = String(it2.content || '');
            it.title = it2.title || it.title;
            it.category = it2.category || it.category;
            it.chars = it.chars || (it.text ? it.text.length : 0);
            paint();
          }).catch(function(){
            if (!state.insp || state.insp.kind !== 'inj' || String(state.insp.id) !== String(id2)) return;
            it.text = '（这条知识条目已不存在，可能已被删除；无法从知识库取回正文）';
            paint();
          });
        }
        return;
      }
    };
    paint();
    if (window.openModal) openModal('prModal');
    return m;
  }
  window.CtxUIv2 = {render:render, build:build};
})();
