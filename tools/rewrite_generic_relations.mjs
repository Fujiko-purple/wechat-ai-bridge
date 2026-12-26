// A 线 · 万能词「关联于」精确化（原文证据 + LLM 判定）—— 可重跑、带缓存、证据必须能在原文逐字核到
// 用法示例：
//   DB=... SRC=... ENVF=.dsh-tmp/kb_env.json CACHE_DIR=wechat-ai-bot-v2/data/llm_cache \
//   CONTRACT=<说明书.yaml> LOGF=.dsh-tmp/rewrite.log node wechat-ai-bot-v2/tools/rewrite_generic_relations.mjs
// 注意：原 CONTRACT 指向的说明书 yaml 已随 docs/知识架构 目录于 2026-11-24 移除；
//       本脚本是 v1 知识图谱的归档工具，要重跑需自备一份说明书 yaml。
// 可选：LIMIT=12（只处理前 N 个条目，试点）/ CONC=4（并发）/ DRY=1（只判定不落库）
// 写作用域：**只写 kb_triple_candidate**（只读 kb_meta / kb_entity / src.knowledge）
import { DatabaseSync } from 'node:sqlite';
import fs from 'node:fs'; import crypto from 'node:crypto';

const DB = process.env.DB, SRC = process.env.SRC;
if (!DB || !SRC) { console.error('需要 DB= 与 SRC='); process.exit(2); }
const ENVF = process.env.ENVF || '.dsh-tmp/kb_env.json';
const CACHE = process.env.CACHE_DIR || '';
const CONTRACT = process.env.CONTRACT || '';
const LOGF = process.env.LOGF || '';
const LIMIT = Number(process.env.LIMIT || 0);
const CONC = Math.max(1, Number(process.env.CONC || 4));
const DRY = process.env.DRY === '1';
const ENV = JSON.parse(fs.readFileSync(ENVF, 'utf8'));
const MODEL = ENV.model;
const log = (s) => { const l = new Date().toISOString().slice(11, 19) + ' ' + s + '\n'; if (LOGF) fs.appendFileSync(LOGF, l); console.log(s); };
const sleep = (ms) => new Promise(r => setTimeout(r, ms));

// ---- 域闭集（与 stage4_graph.mjs 的 RELSET 保持一致；此处为读时副本，判定只允许落在闭集内，避免 fail）----
const RELSET = {
  群内文化: ['创梗者','参与','关联于','出处','部分于','创作','同场','提及','引用','影射','同源','致敬','借梗','效力于'],
  群友原创: ['部分于','出场于','客串于','隶属','创作','传承','拥有','师承','亲缘','敌对','回收于','关联于','同场','提及','引用','影射','同源','致敬','借梗'],
  世界知识: ['效力于','参与','对阵','关联于','出处','部分于','创作','同场','提及','引用','影射','同源','致敬','借梗'],
};
// 关系释义（方向按库内既有边的实际用法写，括号里标明 s→o 方向，防 LLM 反向）
const DEF = {
  部分于: '部分→整体：章节/地点/构件 属于更大的作品、地区或整体（中州 部分于 九州）',
  创作: '作品→作者：这个人/团队创作了该作品（成员→作品）',
  同场: '两者在同一场景/同一段情节/同一场比赛片段里共同出现，没有更强的因果关系',
  提及: '正文只是顺带提到，两者之间没有实质关系（比 同场 更弱的兜底）',
  出场于: '角色/事件→作品：这个人物或事件出现在这部作品里（人物→作品）',
  客串于: '人物/设定→作品：跨作品借调出场（人物→别人家的作品）',
  隶属: '成员→组织：人/势力/物件 隶属于 势力、宗门、组织（浑天 隶属 墨门）',
  师承: '徒弟→师父：师门传承关系（方向固定，徒弟在前）',
  亲缘: '人物↔人物：亲属关系（父子/母子/兄妹/夫妻/祖孙）',
  敌对: '人物/势力↔人物/势力：立场敌对、结仇、交战为敌',
  传承: '功法/技艺/衣钵→道统或师门',
  拥有: '持有者→所拥有之物：人 拥有 物件/设定/能力（与库内既有 63 条同向）',
  回收于: '伏笔→章节剧情：这条伏笔在后面某章被回收',
  效力于: '选手/教练→战队：为某支战队效力（人→战队，方向固定）',
  对阵: '战队↔战队 / 选手↔选手：两者在比赛中对抗',
  参与: '人/战队→赛事：参加了某项赛事或比赛（参与者→赛事）',
  出处: '梗/称呼/术语→来源：这个梗或叫法出自某人、某句发言、某个事件或某场比赛（梗在前，来源是 o）',
  创梗者: '梗→造梗的人：这个梗是这个人造出来的（梗→人）',
  引用: '本条内容引用了另一域的作品、典故、台词或数据',
  影射: '暗指某人/某事，不点名',
  同源: '同一来源/同一个东西的不同形态（如曾用名、同一出处的两种说法）',
  致敬: '向某作品/人物致敬',
  借梗: '借用了某个梗的句式或说法',
};
const VER = (() => { try { const m = fs.readFileSync(CONTRACT, 'utf8').match(/^version:\s*(\S+)/m); return m ? m[1] : 'unknown'; } catch { return 'unknown'; } })();
const SYS = [
  '你是知识图谱的关系判定器。给定一条知识条目（原文摘录）和若干条待判定边（s → o），',
  '你要为每条边从「允许关系」里选出**原文明确支持**的那一个；原文支持不了任何一条就填 null —— 不许硬凑、不许凭常识补。',
  '常用判定范式（先套这些）：',
  '- 曾用名 / 更名 / 前身 / 同一个队或同一个人的新旧叫法 → 同源',
  '- 分部 / 子战队 / 下属机构 → 部分于（分部 部分于 俱乐部/整体）',
  '- 选手或教练 → 战队：效力于；选手或战队 → 赛事：参与；两队（或两人）在比赛里交手：对阵',
  '- 角色或事件出现在某部作品里 → 出场于；人物属于势力/宗门 → 隶属；亲属 → 亲缘；对立为敌 → 敌对',
  '- 梗/黑称/术语 出自某人或某场 → 出处；梗是该人造的 → 创梗者',
  '- 注意：同源 只用于「曾用名 / 更名 / 前身 / 同一事物的新旧叫法」；「A 是 B 的一种、一类、一部分」要用 部分于',
  '硬规矩：',
  '① 只能从给出的允许关系里选，关系名字面一字不差；方向必须按释义里括号的方向，反了就是错的；',
  '② 「X 是 Y 的称呼/谐音/外号/别称/黑称」属于别名，不是关系 → 填 null；',
  '③ 强关系（效力于/对阵/参与/部分于/亲缘/隶属/师承/创作/拥有/传承/出场于/客串于/出处/创梗者/回收于/敌对）',
  '   必须正文有**明确说法**；靠常识或背景知识推的一律填 null；',
  '④ 弱关系：正文把两者写在同一场景、同一段叙述里 → 同场；只是各提了一句（列表、分类、顺带提及）→ 提及；',
  '⑤ why 必须**逐字照抄正文**（≤30 字），不许改写、不许总结、不许抄摘要；抄不出原文就说明没有依据 → 填 null；',
  '⑥ s/o 必须原样照抄待判定边里的名字，不能新增、不能改写成别的实体。',
  '只输出 JSON 数组，每项 {"s":"...","r":"关系名或null","o":"...","why":"原文依据≤30字"}。',
].join('\n');
const FP = crypto.createHash('sha1').update(MODEL + '|' + VER + '|' + SYS).digest('hex').slice(0, 8);

const db = new DatabaseSync(DB);
db.exec("ATTACH DATABASE '" + SRC + "' AS src");
const q = (s, ...p) => db.prepare(s).all(...p);

// ---- ① 取目标边：万能词 + 两端点都在实体表 ----
const SEL = 'SELECT t.id,t.s,t.o,t.entry_id,m.domain,m.class mclass,m.work,m.label,m.summary,' +
  '(SELECT class FROM kb_entity e WHERE e.name=t.s) sc,(SELECT class FROM kb_entity e WHERE e.name=t.o) oc ' +
  "FROM kb_triple_candidate t LEFT JOIN kb_meta m ON m.id=t.entry_id " +
  "WHERE t.r='关联于' AND t.rule_check LIKE '%万能词%' " +
  'AND EXISTS(SELECT 1 FROM kb_entity e WHERE e.name=t.s) AND EXISTS(SELECT 1 FROM kb_entity e WHERE e.name=t.o) ' +
  'ORDER BY t.entry_id, t.id';
const rows = q(SEL);
const byEntry = new Map();
for (const r of rows) { if (!byEntry.has(r.entry_id)) byEntry.set(r.entry_id, []); byEntry.get(r.entry_id).push(r); }
let eids = [...byEntry.keys()];
if (LIMIT > 0) eids = eids.slice(0, LIMIT);
const targetEdges = eids.reduce((a, e) => a + byEntry.get(e).length, 0);
log('① 目标：' + rows.length + ' 条万能词（两端点均在实体表）/ ' + byEntry.size + ' 个条目；本次处理 ' + eids.length + ' 个条目 / ' + targetEdges + ' 条边');
log('   指纹 model=' + MODEL + ' 说明书=' + VER + ' -> ' + FP + ' 缓存=' + (CACHE || '(关闭)') + ' 并发=' + CONC + (DRY ? ' [DRY]' : ''));

const cacheDir = CACHE ? CACHE + '/rewrite_generic/' + FP : null;
if (cacheDir) fs.mkdirSync(cacheDir, { recursive: true });
let hit = 0, call = 0, failCall = 0;

function buildPrompt(eid, edges) {
  const m = edges[0];
  const body = db.prepare('SELECT substr(content,1,600) c FROM src.knowledge WHERE id=?').get(eid);
  const allowed = RELSET[m.domain] || [];
  const L = [];
  L.push('【条目】' + String(m.label || '').slice(0, 40) + '（域：' + (m.domain || '?') + ' / 类：' + (m.mclass || '?') + (m.work ? ' / 作品：' + m.work : '') + '）');
  L.push('【摘要】' + String(m.summary || '').slice(0, 160));
  L.push('【正文】' + String((body || {}).c || '').replace(/\n/g, ' | '));
  L.push('【允许关系】（只能从这些里选，选不出就 null）');
  for (const r of allowed) L.push('- ' + r + ' = ' + (DEF[r] || ''));
  L.push('【待判定边】（s/o 原样照抄，逐条判定）');
  edges.forEach((e, i) => L.push((i + 1) + '. ' + e.s + ' [' + (e.sc || '?') + '] → ' + e.o + ' [' + (e.oc || '?') + ']'));
  L.push('输出 JSON 数组，每项 {"s":"...","r":"关系名或null","o":"...","why":"照抄原文的依据，≤30字"}');
  return L.join('\n');
}
function parseArr(c) {
  const i = c.indexOf('['), k = c.lastIndexOf(']');
  if (i < 0 || k < 0) throw new Error('无数组');
  return JSON.parse(c.slice(i, k + 1));
}
async function ask(prompt) {
  const cf = cacheDir ? cacheDir + '/' + crypto.createHash('sha1').update(prompt).digest('hex').slice(0, 16) + '.json' : null;
  if (cf && fs.existsSync(cf)) { hit++; return JSON.parse(fs.readFileSync(cf, 'utf8')); }
  for (let t = 0; t < 3; t++) {
    try {
      const res = await fetch(ENV.base + '/chat/completions', {
        method: 'POST', headers: { 'Content-Type': 'application/json', 'Authorization': 'Bearer ' + ENV.key },
        body: JSON.stringify({ model: MODEL, messages: [{ role: 'system', content: SYS }, { role: 'user', content: prompt }], temperature: 0, max_tokens: 900 }),
      });
      if (!res.ok) throw new Error('HTTP ' + res.status);
      const j = await res.json();
      const c = (j.choices && j.choices[0] && j.choices[0].message && j.choices[0].message.content) || '';
      const arr = parseArr(c);
      if (cf) fs.writeFileSync(cf, JSON.stringify(arr), 'utf8');
      call++; return arr;
    } catch (e) { if (t === 2) { failCall++; return null; } await sleep(700 * (t + 1)); }
  }
}
// 原文可核：剔除 markdown 标记/空白/标点后求 why 与正文的最长公共子串，并映射回原文下标
const CLEAN_RE = /[*#`>\s「」“”"'（）()【】\[\]，,。.；;：:！!？?、—\-–~～…|]/g;
function cleanMap(text) {
  const c = []; const map = [];
  for (let i = 0; i < String(text).length; i++) { const ch = String(text)[i]; if (/[*#`>\s「」“”"'（）()【】\[\]，,。.；;：:！!？?、—\-–~～…|]/.test(ch)) continue; c.push(ch); map.push(i); }
  return { c: c.join(''), map };
}
function lcsMatch(why, text) {
  const w = String(why || '').replace(CLEAN_RE, '');
  const { c, map } = cleanMap(text);
  let best = '', bp = -1;
  for (let i = 0; i < w.length; i++) for (let j = i + best.length + 1; j <= w.length; j++) {
    const sub = w.slice(i, j), p = c.indexOf(sub);
    if (p >= 0) { if (sub.length > best.length) { best = sub; bp = map[p]; } } else break;
  }
  return [best, bp];
}
// 人工复核驳回清单（钉住：重跑不会再把错判写回去）
const OV = (() => { try { return JSON.parse(fs.readFileSync(new URL('./rewrite_generic_relations.overrides.json', import.meta.url), 'utf8')); } catch { return { rejects: [] }; } })();
const REJECT = new Map((OV.rejects || []).map(x => [x.id, x.why]));
const results = []; const lastRaw = new Map();
let done = 0;
async function handleEntry(eid) {
  const all = byEntry.get(eid);
  for (const e of all) if (REJECT.has(e.id)) results.push({ eid, edge: e, r: null, why: '', note: '人工驳回:' + REJECT.get(e.id) });
  const edges = all.filter(e => !REJECT.has(e.id));
  if (!edges.length) return;
  const prompt = buildPrompt(eid, edges);
  const arr = await ask(prompt);
  lastRaw.set(eid, arr);
  done++; if (done % 20 === 0) log('   ...进度 ' + done + '/' + eids.length + '（缓存命中 ' + hit + ' / 调用 ' + call + ' / 失败 ' + failCall + '）');
  const contentRaw = String((db.prepare('SELECT content FROM src.knowledge WHERE id=?').get(eid) || {}).content || '').replace(/\n/g, ' | ');
  const allowed = RELSET[edges[0].domain] || [];
  const byKey = new Map(edges.map(e => [e.s + '|' + e.o, e]));
  const seen = new Set();
  const norm = (v) => {                       // 模型可能把「名字 [类]」整串回抄 → 先精确匹配，再去类名
    const t = String(v == null ? '' : v).trim();
    const cands = [t];
    const stripped = t.replace(/\s*[\[(（]\s*[^\])）]{0,12}\s*[\])）]\s*$/, '').trim().replace(/^["「“]|["」”]$/g, '');
    if (stripped !== t) cands.push(stripped);
    return cands;
  };
  if (arr) for (const x of arr) {
    if (!x || typeof x.s !== 'string' || typeof x.o !== 'string') continue;
    let e = null;
    for (const ns of norm(x.s)) for (const no of norm(x.o)) { e = byKey.get(ns + '|' + no); if (e) break; if (e) break; }
    if (!e) continue;
    if (seen.has(e.id)) continue; seen.add(e.id);
    const why = String(x.why === undefined || x.why === null ? '' : x.why);
    if (x.r === null || x.r === undefined || x.r === '' || String(x.r) === 'null') { results.push({ eid, edge: e, r: null, why, note: 'LLM判null' }); continue; }
    if (x.r === '关联于') { results.push({ eid, edge: e, r: null, why, note: '仍判万能词' }); continue; }
    if (!allowed.includes(x.r)) { results.push({ eid, edge: e, r: null, why, note: '域闭集外:' + x.r }); continue; }
    const mm = lcsMatch(why, contentRaw);
    const need = Math.max(6, Math.ceil(String(why).replace(CLEAN_RE, '').length * 0.3));
    if (mm[0].length < need) { results.push({ eid, edge: e, r: null, why, note: '证据核不到原文' }); continue; }
    const st = Math.max(0, Math.min(mm[1] - 4, Math.max(0, contentRaw.length - 30)));
    const snip = contentRaw.slice(st, st + 30).replace(/\s+/g, ' ').trim();
    results.push({ eid, edge: e, r: x.r, why, snip, note: 'ok' });
  }
  for (const e of edges) if (!seen.has(e.id)) results.push({ eid, edge: e, r: null, why: '', note: 'LLM未返回' });
}
let ptr = 0;
async function worker() { while (ptr < eids.length) { const i = ptr++; await handleEntry(eids[i]); } }
await Promise.all(Array.from({ length: Math.min(CONC, eids.length) }, () => worker()));
log('② LLM 判定完成：缓存命中 ' + hit + ' / 新调用 ' + call + ' / 失败 ' + failCall + ' / 边结果 ' + results.length + ' 条');

// ---- ③ 落库：只写 kb_triple_candidate（更新 r/evidence/reason/stamp；同边重复则删本条）----
const ok = results.filter(x => x.r && x.note === 'ok').sort((a, b) => a.edge.id - b.edge.id);
const dup = new Map();
for (const r of q('SELECT id,s,r,o FROM kb_triple_candidate')) dup.set(r.s + '|' + r.r + '|' + r.o, r.id);
const withTx = (fn) => { for (let i = 0; i < 10; i++) { try { db.exec('BEGIN IMMEDIATE'); try { const x = fn(); db.exec('COMMIT'); return x; } catch (e) { try { db.exec('ROLLBACK'); } catch {} throw e; } } catch (e) { if (/locked|busy/i.test(String(e.message))) { const t0 = Date.now(); while (Date.now() - t0 < 400 * (i + 1)) { /* 退避 */ } continue; } throw e; } } throw new Error('database is locked 重试超限'); };
let updated = 0, deleted = 0, conflict = 0;
if (!DRY) withTx(() => {
  const upd = db.prepare("UPDATE kb_triple_candidate SET r=?, evidence=?, reason=?, stamp=? WHERE id=? AND r='关联于'");
  const del = db.prepare('DELETE FROM kb_triple_candidate WHERE id=?');
  for (const x of ok) {
    const key = x.edge.s + '|' + x.r + '|' + x.edge.o;
    const other = dup.get(key);
    if (other !== undefined && other !== x.edge.id) { del.run(x.edge.id); deleted++; dup.delete(x.edge.s + '|关联于|' + x.edge.o); continue; }
    const ev = 'entry:' + x.eid + '#「' + x.snip + '」';
    const rs = upd.run(x.r, ev, 'A线精确化(原文证据): ' + x.why.slice(0, 60), 'v' + VER.replace(/^v/, '') + '/rel-A/2026-10-13', x.edge.id);
    if (rs.changes) { updated++; dup.set(key, x.edge.id); dup.delete(x.edge.s + '|关联于|' + x.edge.o); } else conflict++;
  }
});
log('③ 落库：更新 ' + updated + ' 条 / 删除同边重复 ' + deleted + ' 条 / 跳过(并发改动) ' + conflict + ' 条' + (DRY ? ' [DRY 未写库]' : ''));

// ---- ④ 分布与剩余 ----
const dist = {};
for (const x of ok) dist[x.r] = (dist[x.r] || 0) + 1;
const notes = {};
for (const x of results) notes[x.note.split(':')[0]] = (notes[x.note.split(':')[0]] || 0) + 1;
log('④ 判定分布：' + JSON.stringify(Object.entries(dist).sort((a, b) => b[1] - a[1])));
log('   未改原因：' + JSON.stringify(Object.entries(notes).sort((a, b) => b[1] - a[1])));
const left = db.prepare("SELECT COUNT(*) c FROM kb_triple_candidate WHERE r='关联于'").get().c;
log('   处理域内剩余「关联于」：' + Math.max(0, targetEdges - updated - deleted) + ' 条（本次范围）；全库「关联于」共 ' + left + ' 条');
if (process.env.DUMP && process.env.DUMP !== '0') fs.writeFileSync(process.env.DUMP, JSON.stringify(results.map(x => ({ id: x.edge.id, s: x.edge.s, o: x.edge.o, eid: x.eid, r: x.r, why: x.why, snip: x.snip, note: x.note, raw: lastRaw.get(x.eid) })), null, 1), 'utf8');
db.close();
