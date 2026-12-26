// 工具示例：memory_note —— 记住一条关于群成员的持久事实（写入候选，需确认）
import { defineTool } from '../contract.mjs';

export default defineTool({
  name: 'memory_note',
  description: '记住一条关于群成员/群内事物的持久事实（真名、外号、身份、关系、习惯、新梗含义）。只记群里明确说过的，不记推测。写入候选态，需确认后才生效。',
  parameters: {
    type: 'object',
    properties: {
      subject: { type: 'string', description: '主体：群成员显示名/外号，或「作品名·最小实体」' },
      fact: { type: 'string', description: '事实内容（一句话）' },
      evidence: { type: 'string', description: '原话依据（≤40字）' },
    },
    required: ['subject', 'fact'],
  },
  effect: 'write',
  scopes: ['groups'],
  maxPerTurn: 1,
  async run(args, ctx) {
    const db = ctx.db; if (!db) return { skipped: '无 db' };
    db.exec('CREATE TABLE IF NOT EXISTS kb_note_candidate(id INTEGER PRIMARY KEY AUTOINCREMENT, subject TEXT, fact TEXT, evidence TEXT, group_id TEXT, status TEXT DEFAULT \'candidate\', at INTEGER)');
    const at = Math.floor(Date.now() / 1000);
    db.prepare('INSERT INTO kb_note_candidate(subject,fact,evidence,group_id,status,at) VALUES(?,?,?,?,?,?)')
      .run(String(args.subject || '').slice(0, 60), String(args.fact || '').slice(0, 200), String(args.evidence || '').slice(0, 60), String(ctx.group_id), 'candidate', at);
    db.prepare('INSERT INTO kb_change_log(at,actor,action,target,tbl,field,why,src,before,after) VALUES(?,?,?,?,?,?,?,?,?,?)')
      .run(at, 'tool:memory_note', 'insert_note_candidate', String(args.subject || ''), 'kb_note_candidate', 'fact', String(args.evidence || ''), 'abilities/memory_note', '', String(args.fact || '').slice(0, 100));
    return { saved: true, status: 'candidate', subject: args.subject };
  },
});
