// 阶段 10：候选升级（candidate → confirmed）
// 规则（可重跑）：① 语料里反复出现（提及条目数 ≥3）→ 升级；② confidence=high 且提及 ≥2 → 升级；其余留候选。
// 为什么要先跑阶段 8：kb_utterance_entity 是规则扫描产物，新练进来的实体必须重扫才有提及数。
import { DatabaseSync } from 'node:sqlite';
import fs from 'node:fs';
const DB=process.env.DB, LOGF=process.env.LOGF||'stage10.log';
const log=(s)=>{const l=new Date().toISOString().slice(11,19)+' '+s+'\n'; fs.appendFileSync(LOGF,l); console.log(s);};
const MIN_HITS=parseInt(process.env.MIN_HITS||'3',10);
const db=new DatabaseSync(DB);
const cands=db.prepare("SELECT id,name,class,confidence,learned_from FROM kb_entity WHERE status='candidate'").all();
log('① 候选态实体: '+cands.length+' 个');
const hitStmt=db.prepare('SELECT COUNT(*) c FROM kb_utterance_entity WHERE entity_id=?');
const insLog=db.prepare('INSERT INTO kb_change_log(at,actor,action,target,tbl,row_id,field,why,src,before,after) VALUES(?,?,?,?,?,?,?,?,?,?,?)');
const now=Math.floor(Date.now()/1000);
let up=0; const ups=[];
db.exec('BEGIN');
for(const e of cands){
  const hits=hitStmt.get(e.id).c;
  const ok=(hits>=MIN_HITS)||((e.confidence==='high')&&hits>=2);
  if(!ok) continue;
  db.prepare("UPDATE kb_entity SET status='confirmed', proper=1, mention_entries=? WHERE id=?").run(hits,e.id);
  insLog.run(now,'stage10','promote_candidate',e.name,'kb_entity',e.id,'status','语料复现 '+hits+' 条'+((e.confidence==='high')?'（高置信）':''),'stage10_confirm','candidate','confirmed');
  up++; ups.push(e.name+'('+hits+')');
}
db.exec('COMMIT');
log('② 升级为正式: '+up+' 个 ｜ 仍为候选: '+(cands.length-up)+' 个');
if(ups.length) log('   升级清单: '+ups.slice(0,40).join(' '));
log('③ 库内现状: 正式 '+db.prepare("SELECT COUNT(*) c FROM kb_entity WHERE status<>'candidate'").get().c+' ｜ 候选 '+db.prepare("SELECT COUNT(*) c FROM kb_entity WHERE status='candidate'").get().c);
db.close();
