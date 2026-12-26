// 工具注册表：收集所有工具 → 暴露给模型 → 统一执行（限流 + ctx 注入 + 审计）
import { DatabaseSync } from 'node:sqlite';
import { validateTool, toLLMSchema } from './contract.mjs';

const tools = new Map();
const counters = new Map();   // 每轮调用计数（turnId -> {tool: n}）

export function register(def) {
  const err = validateTool(def);
  if (err) throw new Error('工具契约不合规: ' + def.name + ' → ' + err);
  if (tools.has(def.name)) throw new Error('工具重名: ' + def.name);
  tools.set(def.name, def);
  return def;
}

export function list() { return [...tools.values()]; }
export function schemas() { return list().map(toLLMSchema); }

/** 统一执行入口：ctx 必须由编排层注入，工具无权自己决定看哪个群 */
export async function call(name, args, ctx, db) {
  const t = tools.get(name);
  if (!t) return { ok: false, error: '未注册的工具: ' + name };
  if (!ctx || !ctx.group_id) return { ok: false, error: 'ctx 缺 group_id（群隔离红线）' };
  // ① 限流
  const turn = ctx.turn_id || 'default';
  if (!counters.has(turn)) counters.set(turn, new Map());
  const c = counters.get(turn); const used = c.get(name) || 0;
  if (used >= t.maxPerTurn) return { ok: false, error: '本轮 ' + name + ' 已达上限 ' + t.maxPerTurn };
  c.set(name, used + 1);
  // ② 执行（超时保护）
  const t0 = Date.now(); let out, err = null;
  try {
    out = await Promise.race([
      Promise.resolve(t.run(args || {}, ctx)),
      new Promise((_, rej) => setTimeout(() => rej(new Error('工具超时 ' + t.timeoutMs + 'ms')), t.timeoutMs)),
    ]);
  } catch (e) { err = String(e.message || e); }
  const ms = Date.now() - t0;
  // ③ 审计留痕（每次调用都记）
  try {
    if (db) db.prepare('INSERT INTO kb_tool_trace(at,turn_id,group_id,speaker,tool,args_digest,ok,result_digest,ms,effect) VALUES(?,?,?,?,?,?,?,?,?,?)')
      .run(Math.floor(Date.now() / 1000), turn, String(ctx.group_id), String(ctx.speaker || ''), name,
        JSON.stringify(args || {}).slice(0, 300), err ? 0 : 1, String(err || JSON.stringify(out) || '').slice(0, 300), ms, t.effect);
  } catch (e) {}
  return err ? { ok: false, error: err, ms } : { ok: true, result: out, ms };
}

/** 新的一轮开始（清计数） */
export function newTurn(turnId) { counters.delete(turnId); return turnId; }

/** 建审计表（若有 db） */
export function ensureTrace(db) {
  db.exec('CREATE TABLE IF NOT EXISTS kb_tool_trace(id INTEGER PRIMARY KEY AUTOINCREMENT, at INTEGER, turn_id TEXT, group_id TEXT, speaker TEXT, tool TEXT, args_digest TEXT, ok INTEGER, result_digest TEXT, ms INTEGER, effect TEXT)');
}
