// 阶段 5：消息层（原著层）—— 把群聊消息纳入知识库
// 设计要点：
//   ① 消息 = 原著层（不可变），一行一条发言，带 group_id / ts / speaker / uid
//   ② 可见范围红线：消息按群隔离（visibility='groups', visible_groups=group_id），绝不跨群
//   ③ 可重建：来源是 bot.db 的 messages 表（只读 ATTACH），随时重跑
import { DatabaseSync } from 'node:sqlite';
import fs from 'node:fs';
const DB=process.env.DB, SRC=process.env.SRC, LOGF=process.env.LOGF||'stage5.log';
const log=(s)=>{const l=new Date().toISOString().slice(11,19)+' '+s+'\n'; fs.appendFileSync(LOGF,l); console.log(s);};
if(!DB||!SRC){ console.error('缺少 DB / SRC'); process.exit(2); }
const db=new DatabaseSync(DB); db.exec("ATTACH DATABASE '"+SRC+"' AS src");
db.exec([
  'CREATE TABLE IF NOT EXISTS kb_utterance(id INTEGER PRIMARY KEY, group_id TEXT NOT NULL, ts INTEGER, speaker TEXT, uid TEXT,',
  '  content TEXT, len INTEGER, visibility TEXT DEFAULT \'groups\', visible_groups TEXT, source TEXT DEFAULT \'bot.db:messages\', stamp TEXT,',
  '  content_raw TEXT, content_clean TEXT, dirty INTEGER DEFAULT 0, edited INTEGER DEFAULT 0);',
  'CREATE INDEX IF NOT EXISTS idx_utt_speaker ON kb_utterance(speaker, ts);',
  'CREATE INDEX IF NOT EXISTS idx_utt_group ON kb_utterance(group_id, ts);',
].join('\n'));
db.exec('DELETE FROM kb_utterance');
const rows=db.prepare("SELECT rowid AS rid, group_id, ts, speaker, uid, content FROM src.messages WHERE LENGTH(IFNULL(content,''))>=2 AND IFNULL(is_own,0)=0").all();
// ★ speaker 归一：曾用名 → 规范名（kv.former_names），无署名统一
let FORMER={};
try{ const kv=db.prepare("SELECT value FROM src.kv WHERE key='former_names'").get(); if(kv&&kv.value) { const raw=JSON.parse(kv.value); for(const [canon,als] of Object.entries(raw)) for(const a of (Array.isArray(als)?als:[als])) FORMER[a]=canon; } }catch(e){ log('former_names 读取失败: '+e.message); }
const normSpeaker=(sp)=>{ const t=String(sp||'').trim(); if(!t||t==='未知'||t==='未知发送者'||t==='unknown') return '(无署名)'; return FORMER[t]||t; };
log('⓿ speaker 归一表: '+JSON.stringify(FORMER)+'（无署名统一为 (无署名)）');
const ins=db.prepare('INSERT OR REPLACE INTO kb_utterance(id,group_id,ts,speaker,uid,content,len,visibility,visible_groups,stamp) VALUES(?,?,?,?,?,?,?,?,?,?)');
const now=Math.floor(Date.now()/1000);
let n=0; db.exec('BEGIN');
for(const r of rows){
  const len=String(r.content).length;
  ins.run(r.rid, String(r.group_id), r.ts||0, normSpeaker(r.speaker), String(r.uid||''), String(r.content), len, 'groups', String(r.group_id), 'v3.0/utterance');
  n++;
}
db.exec('COMMIT');
log('① 消息层导入 '+n+' 条');
const perSpeaker=db.prepare('SELECT speaker, COUNT(*) c, MIN(ts) a, MAX(ts) b FROM kb_utterance GROUP BY speaker ORDER BY c DESC LIMIT 8').all();
log('② 按发言人: '+perSpeaker.map(x=>x.speaker+'('+x.c+')').join(' | '));
const perGroup=db.prepare('SELECT group_id, COUNT(*) c FROM kb_utterance GROUP BY group_id ORDER BY c DESC').all();
log('③ 按群: '+perGroup.map(x=>String(x.group_id).slice(0,10)+'…('+x.c+')').join(' | '));
const t=db.prepare('SELECT MIN(ts) a, MAX(ts) b FROM kb_utterance').get();
log('④ 时间跨度: '+new Date(t.a*1000).toISOString().slice(0,10)+' ~ '+new Date(t.b*1000).toISOString().slice(0,10));
// 画像素材：每个成员最近 N 条（作为「属性」的原著证据，先落成视图表，后续可换 LLM 摘要）
db.exec([
  'CREATE TABLE IF NOT EXISTS kb_member_snapshot(speaker TEXT, group_id TEXT, recent_n INTEGER, recent_text TEXT, updated_at INTEGER, evidence TEXT, PRIMARY KEY(speaker, group_id));',
].join('\n'));
db.exec('DELETE FROM kb_member_snapshot');
const speakers=db.prepare("SELECT DISTINCT speaker, group_id FROM kb_utterance WHERE speaker<>'(无署名)' GROUP BY speaker, group_id").all();
const insS=db.prepare('INSERT OR REPLACE INTO kb_member_snapshot(speaker,group_id,recent_n,recent_text,updated_at,evidence) VALUES(?,?,?,?,?,?)');
let sn=0;
for(const s of speakers){
  const rec=db.prepare('SELECT ts,group_id,content FROM kb_utterance WHERE speaker=? AND group_id=? ORDER BY ts DESC LIMIT 12').all(s.speaker, s.group_id);
  if(!rec.length) continue;
  const text=rec.slice().reverse().map(r=>'['+new Date(r.ts*1000).toISOString().slice(5,16).replace('T',' ')+'] '+String(r.content).slice(0,60)).join('\n');
  insS.run(s.speaker, rec[0].group_id, rec.length, text, now, 'kb_utterance:最近'+rec.length+'条');
  sn++;
}
log('⑤ 成员画像快照（最近 12 条）: '+sn+' 人');
log('⑥ 汇总: utterance='+db.prepare('SELECT COUNT(*) c FROM kb_utterance').get().c+' snapshot='+sn);
db.close();
