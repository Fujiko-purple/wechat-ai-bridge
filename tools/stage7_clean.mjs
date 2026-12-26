#!/usr/bin/env node
// 阶段 7：原文 / 检索文本分离 + 清洗层 + 改动留痕（B 线）
// 原则：① content_raw 永远保留原文（只填空、永不覆盖）；② content_clean 供检索与抽取；③ 每处清洗改动写 kb_change_log
// 语义：清洗只去包装与规范化空白（不增删实词）→ 不标 dirty；dirty 只留给「人为改写 content_raw」。
// 可重跑：content_raw 已有值不动；content_clean 每次由 content_raw 重算；只有 before≠after 才追加留痕（重跑不重复写日志）。
// 用法：DB=... SRC=... LOGF=... node tools/stage7_clean.mjs
import { DatabaseSync } from 'node:sqlite';
import fs from 'node:fs';
import crypto from 'node:crypto';

const DB = process.env.DB, SRC = process.env.SRC, LOGF = process.env.LOGF || 'stage7_clean.log';
const CLEAN_VERSION = '清洗层v1';      // 写进 kb_change_log.why
const SRC_TAG = 'stage7_clean';        // 写进 kb_change_log.src
const log = (s) => { const l = new Date().toISOString().slice(11, 19) + ' ' + s + '\n'; try { fs.appendFileSync(LOGF, l); } catch (e) {} console.log(s); };

const db = new DatabaseSync(DB);
db.exec('PRAGMA busy_timeout=20000');
db.exec("ATTACH DATABASE '" + SRC + "' AS src");
const q = (s, ...p) => db.prepare(s).all(...p);
const one = (s, ...p) => db.prepare(s).get(...p);
const busy = (ms) => { Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, ms); };
function retry(fn, label) {   // 纪律②：短事务 + 遇 database is locked 重试
  let last;
  for (let i = 0; i < 12; i++) {
    try { return fn(); } catch (e) {
      last = e; const m = String((e && e.message) || e);
      if (!/locked|busy/i.test(m)) throw e;
      busy(200 * (i + 1));
    }
  }
  throw new Error(label + ' 重试 12 次仍失败: ' + ((last && last.message) || last));
}
function tx(fn, label) {
  return retry(() => {
    db.exec('BEGIN IMMEDIATE');
    try { const r = fn(); db.exec('COMMIT'); return r; }
    catch (e) { try { db.exec('ROLLBACK'); } catch (_) {} throw e; }
  }, label);
}

/* ============================ 清洗层规则 ============================ */
// —— 规则 0：通用空白规范化（两层共用）——
const UNI_SPACE = /[\u00A0\u1680\u2000-\u200A\u200B\u202F\u205F\u3000\uFEFF]/g;   // 全角空格(U+3000)/NBSP/零宽
function normSpace(raw) {
  return String(raw)
    .replace(/\r\n?/g, '\n')                       // 统一行尾
    .replace(UNI_SPACE, ' ').replace(/\t/g, ' ')   // 全半角空格统一
    .split('\n').map((l) => l.replace(/ {2,}/g, ' ').trim()).join('\n')  // 行内压空格 + 去行首尾空白
    .replace(/\n{3,}/g, '\n\n')                    // 多余空行 → 最多留 1 行
    .replace(/^\n+|\n+$/g, '');                    // 去首尾空行
}
// —— 知识正文包装（K1~K4）——
const SEP_BARE = /^[-\u2014\u2013\u2015\u2500_=*]{3,}$/;                       // ———— / --- / ====
const SEP_WRAP = /^[-\u2014\u2013\u2015\u2500]{2,}\s*\S[^\n]{0,40}\s*[-\u2014\u2013\u2015\u2500]{2,}$/; // ———— 原文 ————
const KW_LINE = /^\s*关键词\s*[：:]/;                                          // 关键词：a b c
const KW_CONT = /^[\u4e00-\u9fa5A-Za-z0-9·]{1,20}(?:\s+[\u4e00-\u9fa5A-Za-z0-9·]{1,20}){2,}$/;  // 关键词续行（纯空格分词、无标点）
const TYPE_LINE = /^\s*【\s*类型\s*】/;                                        // 【类型】小说
const META_HEAD = /^(作者|说明|时间|字数|类型)\s*[：:]/;
const WRAP_MARK = /(作者\s*[：:]|贴在群里（\s*\d+\s*字|（\s*\d+\s*字\s*）)/;   // 复合元信息行特征
const PURE_BRACKET = /^(?:\s*\[[^\[\]]{0,32}\]\s*)+$/;                         // 整条消息只有 [表情]/[图片]/[表情:xx] 占位

// 知识正文清洗：去包装行 + 规范化空白（不增删实词）
function cleanKnowledge(raw) {
  const lines = String(raw).split(/\r?\n/);
  const out = []; const hits = { sep: 0, wrap: 0, kw: 0, kwcont: 0, type: 0 };
  for (let i = 0; i < lines.length; i++) {
    const L = lines[i], T = L.trim();
    if (T === '') { out.push(L); continue; }
    if (SEP_BARE.test(T) || SEP_WRAP.test(T)) { hits.sep++; continue; }              // K2 分隔行（———— 原文 ———— / ---）
    if (L.includes('｜') && WRAP_MARK.test(L)) {                                     // K1 标题｜作者：X｜说明…（N 字）
      const head = (L.split('｜')[0] || '').trim();
      hits.wrap++;
      if (head === '' || META_HEAD.test(head)) continue;   // 首段本身是元信息 → 整行丢
      out.push(head); continue;                            // 首段是标题 → 保留标题、丢后面的包装段
    }
    if (KW_LINE.test(L)) {                                                           // K3 关键词行（+ 紧随的续行，≤3 行）
      hits.kw++;
      let n = 0;
      while (i + 1 < lines.length && n < 3 && KW_CONT.test(lines[i + 1].trim())) { i++; n++; hits.kwcont++; }
      continue;
    }
    if (TYPE_LINE.test(L)) { hits.type++; continue; }                                // K4 【类型】元信息行
    out.push(L);
  }
  return { text: normSpace(out.join('\n')), hits };
}
// 消息清洗：纯占位 → 空；其余只规范化空白
function cleanUtterance(raw) {
  const t = normSpace(raw);
  if (t === '') return { text: '', placeholder: false, hits: {} };
  if (PURE_BRACKET.test(t)) return { text: '', placeholder: true, hits: { ph: 1 } };
  return { text: t, placeholder: false, hits: {} };
}

/* ============================ ① 回填 content_raw ============================ */
const BATCH = 1000;
const META_JOIN = 'SELECT m.id AS id, k.content AS content FROM kb_meta m JOIN src.knowledge k ON k.id=m.id WHERE m.content_raw IS NULL ORDER BY m.id LIMIT ?';
const UTT_JOIN = 'SELECT u.id AS id, m.content AS content FROM kb_utterance u JOIN src.messages m ON m.rowid=u.id WHERE u.content_raw IS NULL ORDER BY u.id LIMIT ?';
function backfill(tbl, joinSql) {
  const rows = q(joinSql, BATCH);
  if (!rows.length) return 0;
  const st = db.prepare('UPDATE ' + tbl + ' SET content_raw=? WHERE id=? AND content_raw IS NULL');
  tx(() => { for (const r of rows) st.run(String(r.content), r.id); }, tbl + ' 回填 content_raw');
  return rows.length;
}
let metaFill = 0; for (;;) { const n = backfill('kb_meta', META_JOIN); metaFill += n; if (!n) break; }
log('① 回填 content_raw: kb_meta ' + metaFill + ' 条 ｜ 仍未回填 ' + one('SELECT COUNT(*) c FROM kb_meta WHERE content_raw IS NULL').c + ' 条（源库无对应行）');
let uttFill = 0; for (;;) { const n = backfill('kb_utterance', UTT_JOIN); uttFill += n; if (!n) break; }
log('① 回填 content_raw: kb_utterance ' + uttFill + ' 条 ｜ 仍未回填 ' + one('SELECT COUNT(*) c FROM kb_utterance WHERE content_raw IS NULL').c + ' 条');

/* ============================ ② 清洗 + 留痕 ============================ */
const insLog = db.prepare('INSERT INTO kb_change_log(at,actor,action,target,before,after,tbl,row_id,field,why,src) VALUES(?,?,?,?,?,?,?,?,?,?,?)');
// before/after 摘要：默认取前 200 字；若前 200 字相同（差异在后面），改为在首个差异处开窗，保证每条留痕都能看出改了什么
const flat = (s) => String(s == null ? '' : s).replace(/\s+/g, ' ').trim();
function summaryPair(raw, clean, n = 200) {
  const A0 = String(raw == null ? '' : raw), B0 = String(clean == null ? '' : clean);
  const A = flat(A0), B = flat(B0);
  if (A === B) {                        // 只有空白差异：转义成可见标记，否则摘要会看不出改动
    const esc = (s) => s.replace(/[\u00A0\u1680\u2000-\u200A\u200B\u202F\u205F\u3000\uFEFF]/g,
        (c) => '<U+' + c.codePointAt(0).toString(16).toUpperCase().padStart(4, '0') + '>')
      .replace(/\r/g, '<CR>').replace(/\n/g, '<LF>').replace(/\t/g, '<TAB>');
    let i = 0; while (i < A0.length && i < B0.length && A0[i] === B0[i]) i++;
    const from = Math.max(0, i - 30), pre = from > 0 ? '…' : '';
    return [pre + esc(A0.slice(from, from + n)), pre + esc(B0.slice(from, from + n))];
  }
  let ab = A.slice(0, n), bb = B.slice(0, n);
  if (ab === bb) {                      // 差异在前 n 字之后 → 首个差异处开窗
    let i = 0; while (i < A.length && i < B.length && A[i] === B[i]) i++;
    const from = Math.max(0, i - 40), pre = from > 0 ? '…' : '';
    ab = pre + A.slice(from, from + n); bb = pre + B.slice(from, from + n);
  }
  return [ab, bb];
}
const RULE_NAME = { sep: '分隔行', wrap: '包装行', kw: '关键词行', kwcont: '关键词续行', type: '类型行', ph: '纯占位清空' };

function runTable(tbl, cleaner, limit) {
  const stat = { scan: 0, changed: 0, logged: 0, placeholder: 0, hits: {} };
  let last = 0;
  for (;;) {
    const rows = q('SELECT id, content_raw, content_clean FROM ' + tbl + ' WHERE id > ? ORDER BY id LIMIT ?', last, limit);
    if (!rows.length) break;
    last = rows[rows.length - 1].id;
    const upd = db.prepare('UPDATE ' + tbl + ' SET content_clean=? WHERE id=?');
    const pend = [];
    for (const r of rows) {
      stat.scan++;
      if (r.content_raw == null) continue;                      // 源库无原文 → 不产 clean
      const res = cleaner(r.content_raw);
      if (res.placeholder) stat.placeholder++;
      for (const [k, v] of Object.entries(res.hits || {})) if (v) stat.hits[k] = (stat.hits[k] || 0) + v;
      const prev = r.content_clean;
      if (res.text === prev) continue;                          // 重跑：无变化，不写不记
      const changed = res.text !== r.content_raw;
      if (changed) stat.changed++;
      const logIt = (prev !== null || changed);                 // 首次跑只记「真的改过」的；规则变更导致回退也记
      let b = null, a = null, act = 'clean';
      if (logIt) {
        [b, a] = summaryPair(r.content_raw, res.text);
        const tags = Object.entries(res.hits || {}).filter(([, v]) => v > 0).map(([k]) => RULE_NAME[k] || k);
        act = 'clean:' + (tags.length ? tags.join('+') : '空白规范化');
        stat.logged++;
      }
      pend.push([r.id, res.text, b, a, act]);
    }
    tx(() => {
      for (const [id, text] of pend) upd.run(text, id);
      const t = Math.floor(Date.now() / 1000);
      for (const [id, , b, a, act] of pend) if (b !== null) insLog.run(t, SRC_TAG, act, tbl + '#' + id, b, a, tbl, id, 'content_clean', CLEAN_VERSION, SRC_TAG);
    }, tbl + ' 清洗批次');
  }
  return stat;
}
const mStat = runTable('kb_meta', cleanKnowledge, 2000);
log('② kb_meta 清洗: 扫描 ' + mStat.scan + ' ｜ clean 有变化 ' + mStat.changed + ' ｜ 留痕 ' + mStat.logged + ' ｜ 规则命中 ' + JSON.stringify(mStat.hits));
const uStat = runTable('kb_utterance', cleanUtterance, 5000);
log('② kb_utterance 清洗: 扫描 ' + uStat.scan + ' ｜ clean 有变化 ' + uStat.changed + '（纯占位清空 ' + uStat.placeholder + '）｜ 留痕 ' + uStat.logged);
log('② kb_change_log 累计 ' + one('SELECT COUNT(*) c FROM kb_change_log').c + ' 行 ｜ 其中 src=' + SRC_TAG + ' 的 ' + one('SELECT COUNT(*) c FROM kb_change_log WHERE src=?', SRC_TAG).c + ' 行');

/* ============================ ③ 自检（实测数字） ============================ */
log('③ 验收 1：三种包装在 content_clean 里应为 0 ----');
for (const p of ['｜作者：', '———— 原文 ————', '贴在群里（']) {
  log('   · 「' + p + '」 content_clean=' + one('SELECT COUNT(*) c FROM kb_meta WHERE content_clean LIKE ?', '%' + p + '%').c +
      ' ｜ content_raw=' + one('SELECT COUNT(*) c FROM kb_meta WHERE content_raw LIKE ?', '%' + p + '%').c + '（原文留存）');
}
let pureLeft = 0, emptyClean = 0, cleanTotal = 0;
for (const r of q('SELECT content_clean c FROM kb_utterance')) { cleanTotal++; const t = r.c == null ? '' : String(r.c); if (t === '') emptyClean++; else if (PURE_BRACKET.test(t)) pureLeft++; }
log('③ 验收 1b：消息层纯占位在 content_clean 应为 0 → 实测 ' + pureLeft + '（kb_utterance 共 ' + cleanTotal + ' 条，清洗后为空串 ' + emptyClean + ' 条）');
log('③ 验收 2：before/after 对照（原样 vs 清洗后）----');
const demos = [
  ['含「｜作者：」', one("SELECT id,content_raw,content_clean FROM kb_meta WHERE content_raw LIKE '%｜作者：%' ORDER BY id LIMIT 1")],
  ['含「贴在群里（」', one("SELECT id,content_raw,content_clean FROM kb_meta WHERE content_raw LIKE '%贴在群里（%' ORDER BY id LIMIT 1")],
  ['含「———— 原文 ————」', one("SELECT id,content_raw,content_clean FROM kb_meta WHERE content_raw LIKE '%———— 原文 ————%' ORDER BY id LIMIT 1")],
];
for (const [tag, r] of demos) {
  if (!r) { log('   【' + tag + '】无命中'); continue; }
  log('   【' + tag + '】kb_meta#' + r.id);
  log('     before: ' + JSON.stringify(String(r.content_raw).slice(0, 300)));
  log('     after : ' + JSON.stringify(String(r.content_clean).slice(0, 300)));
}
log('③ 验收 3：content_raw 与 src 原文逐字节一致 ----');
log('   · 全表比对不一致条数: kb_meta=' + one('SELECT COUNT(*) c FROM kb_meta m JOIN src.knowledge k ON k.id=m.id WHERE m.content_raw IS NOT k.content').c +
    ' ｜ kb_utterance=' + one('SELECT COUNT(*) c FROM kb_utterance u JOIN src.messages m ON m.rowid=u.id WHERE u.content_raw IS NOT m.content').c);
const sha = (s) => crypto.createHash('sha1').update(Buffer.from(String(s), 'utf8')).digest('hex').slice(0, 12);
let ok = 0, bad = 0;
const pick = (tbl, n) => { const ids = q('SELECT id FROM ' + tbl + ' ORDER BY id'); const step = Math.max(1, Math.floor(ids.length / n)); const out = []; for (let i = 0; i < ids.length && out.length < n; i += step) out.push(ids[i].id); return out; };
for (const id of pick('kb_meta', 10)) {
  const a = one('SELECT content_raw x FROM kb_meta WHERE id=?', id).x, b = one('SELECT content x FROM src.knowledge WHERE id=?', id).x;
  const same = Buffer.from(String(a), 'utf8').equals(Buffer.from(String(b), 'utf8')); same ? ok++ : bad++;
  log('   · kb_meta#' + id + ' bytes=' + Buffer.byteLength(String(a), 'utf8') + ' sha1=' + sha(a) + (same ? ' OK 逐字节一致' : ' FAIL 不一致'));
}
for (const id of pick('kb_utterance', 10)) {
  const a = one('SELECT content_raw x FROM kb_utterance WHERE id=?', id).x, b = one('SELECT content x FROM src.messages WHERE rowid=?', id).x;
  const same = Buffer.from(String(a), 'utf8').equals(Buffer.from(String(b), 'utf8')); same ? ok++ : bad++;
  log('   · kb_utterance#' + id + ' bytes=' + Buffer.byteLength(String(a), 'utf8') + ' sha1=' + sha(a) + (same ? ' OK 逐字节一致' : ' FAIL 不一致'));
}
log('   · 抽样 20 条：逐字节一致 ' + ok + ' ｜ 不一致 ' + bad);
log('③ 验收 4：kb_change_log 字段齐全 ----');
log('   · 总行数 ' + one('SELECT COUNT(*) c FROM kb_change_log').c + ' ｜ 本阶段 src=' + SRC_TAG + ' 的 ' + one('SELECT COUNT(*) c FROM kb_change_log WHERE src=?', SRC_TAG).c + ' 行');
log('   · 缺字段行数（tbl/row_id/field/before/after/why/src 任一为空）= ' + one("SELECT COUNT(*) c FROM kb_change_log WHERE tbl IS NULL OR row_id IS NULL OR field IS NULL OR before IS NULL OR after IS NULL OR why IS NULL OR src IS NULL").c +
    ' ｜ 表分布 ' + JSON.stringify(q('SELECT tbl,COUNT(*) n FROM kb_change_log GROUP BY tbl')));
log('   · 样例 ' + JSON.stringify(one('SELECT id,at,tbl,row_id,field,why,src,before,after FROM kb_change_log ORDER BY id LIMIT 1')));
log('③ 验收 5：清洗不标 dirty/edited ----');
log('   · kb_meta dirty<>0=' + one('SELECT COUNT(*) c FROM kb_meta WHERE dirty<>0').c + ' edited<>0=' + one('SELECT COUNT(*) c FROM kb_meta WHERE edited<>0').c +
    ' ｜ kb_utterance dirty<>0=' + one('SELECT COUNT(*) c FROM kb_utterance WHERE dirty<>0').c + ' edited<>0=' + one('SELECT COUNT(*) c FROM kb_utterance WHERE edited<>0').c);
log('   · content_clean 已填: kb_meta=' + one('SELECT COUNT(*) c FROM kb_meta WHERE content_clean IS NOT NULL').c + '/' + one('SELECT COUNT(*) c FROM kb_meta').c +
    ' ｜ kb_utterance=' + one('SELECT COUNT(*) c FROM kb_utterance WHERE content_clean IS NOT NULL').c + '/' + one('SELECT COUNT(*) c FROM kb_utterance').c);
log('③ 验收 6：语义不变量（只删包装行 + 只规范化空白，不改写任何实词）----');
// 6a 消息层：非空 clean 去掉所有空白后必须与 raw 逐字符相同（占位清空的行单独判）
const stripWS = (s) => String(s).replace(/\s+/g, '');
let u6 = 0, u6bad = 0, u6badSample = '';
for (const r of q("SELECT id,content_raw a,content_clean b FROM kb_utterance WHERE content_clean IS NOT NULL AND content_clean<>content_raw")) {
  u6++; const a = String(r.a), b = String(r.b);
  const okRow = b === '' ? PURE_BRACKET.test(normSpace(a)) : stripWS(a) === stripWS(b);
  if (!okRow) { u6bad++; if (!u6badSample) u6badSample = '#' + r.id; }
}
log('   · 消息层 改动行 ' + u6 + ' ｜ 违例 ' + u6bad + (u6badSample ? '（首个 ' + u6badSample + '）' : ''));
// 6b 知识层：clean 的每个非空行，必须能在「raw 行经 K1 只留标题段」后的序列里按序找到
const canonLine = (L) => { if (L.includes('｜') && WRAP_MARK.test(L)) { const h = (L.split('｜')[0] || '').trim(); return META_HEAD.test(h) ? '' : h; } return L; };
const linesOf = (s, canon) => String(s).split(/\r?\n/).map((L) => canon ? normSpace(canonLine(L)) : normSpace(L)).filter((x) => x !== '');
let k6 = 0, k6bad = 0, k6badSample = '';
for (const r of q("SELECT id,content_raw a,content_clean b FROM kb_meta WHERE content_clean IS NOT NULL AND content_clean<>content_raw")) {
  k6++; const A = linesOf(r.a, true), B = linesOf(r.b, false);
  let i = 0, miss = '';
  for (const line of B) { let found = false; while (i < A.length) { if (A[i] === line) { found = true; i++; break; } i++; } if (!found) { miss = line; break; } }
  if (miss) { k6bad++; if (!k6badSample) k6badSample = '#' + r.id + ' 缺行 ' + JSON.stringify(miss.slice(0, 40)); }
}
log('   · 知识层 改动行 ' + k6 + ' ｜ 违例 ' + k6bad + (k6badSample ? '（首个 ' + k6badSample + '）' : ''));
db.close();
log('完成：原文留存 + 检索文本清洗 + 留痕。');
