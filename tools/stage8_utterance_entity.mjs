// 阶段 8：消息层实体抽取（规则层）—— 用现成实体名 + 别名扫描全部消息
// 产出 kb_utterance_entity(utterance_id, entity_id, n, via)：让「聊天记录里的提及」可检索
// 设计：① 纯本地、不调 LLM、几秒跑完；② 别名先归一到规范名；③ 长名优先（避免子串误伤）
import { DatabaseSync } from 'node:sqlite';
import fs from 'node:fs';
const DB=process.env.DB, LOGF=process.env.LOGF||'stage8.log';
const log=(s)=>{const l=new Date().toISOString().slice(11,19)+' '+s+'\n'; fs.appendFileSync(LOGF,l); console.log(s);};
const db=new DatabaseSync(DB);
db.exec([
  'CREATE TABLE IF NOT EXISTS kb_utterance_entity(utterance_id INTEGER, entity_id INTEGER, n INTEGER DEFAULT 1, via TEXT, PRIMARY KEY(utterance_id, entity_id));',
  'CREATE INDEX IF NOT EXISTS idx_ue_entity ON kb_utterance_entity(entity_id);',
].join('\n'));
db.exec('DELETE FROM kb_utterance_entity');
// ① 词表：别名 → 规范名（别名优先，避免「作者甲」被当成独立个体）
const aliasMap=new Map();
for(const a of db.prepare('SELECT alias,canonical FROM kb_alias').all()) aliasMap.set(a.alias, a.canonical);
const names=db.prepare('SELECT id,name FROM kb_entity WHERE proper=1 AND LENGTH(name)>=2').all();
// 按首字符分组的反向索引（加速）
const isLatin=(nm)=>/^[A-Za-z0-9][A-Za-z0-9 .\-_]*$/.test(nm);   // 拉丁/数字名 → 需词边界
const isWordChar=(ch)=>/[A-Za-z0-9_]/.test(ch);
const byFirst=new Map();
const canonOf=new Map();   // 名称 → 规范名
for(const e of names){ const canon=aliasMap.get(e.name)||e.name; canonOf.set(e.name, canon); }
const canonId=new Map();
for(const e of names) canonId.set(e.name, e.id);
for(const [alias,canon] of aliasMap){ if(alias.length>=2 && !canonOf.has(alias)) canonOf.set(alias, canon); }
for(const [nm] of canonOf){ const f=nm[0]; if(!byFirst.has(f)) byFirst.set(f,[]); byFirst.get(f).push(nm); }
for(const [,arr] of byFirst) arr.sort((a,b)=>b.length-a.length);   // 长名优先
log('① 词表: 实体名 '+names.length+' + 别名 '+aliasMap.size+' → 待扫名称 '+canonOf.size);
// ② 扫描全部消息
const rows=db.prepare("SELECT id, IFNULL(content_clean, content) txt FROM kb_utterance WHERE LENGTH(IFNULL(content_clean, content))>=2").all();
const ins=db.prepare('INSERT OR REPLACE INTO kb_utterance_entity(utterance_id,entity_id,n,via) VALUES(?,?,?,?)');
const entIdOf=new Map(db.prepare('SELECT name,id FROM kb_entity').all().map(x=>[x.name,x.id]));
let hitMsgs=0, links=0; const t0=Date.now();
db.exec('BEGIN');
for(const r of rows){
  const t=String(r.txt); const found=new Map();
  for(let i=0;i<t.length;i++){
    const cand=byFirst.get(t[i]); if(!cand) continue;
    for(const nm of cand){ if(nm.length>t.length-i) continue;
      if(t.startsWith(nm,i)){
        if(isLatin(nm)){ const before=i>0?t[i-1]:' '; const after=(i+nm.length)<t.length?t[i+nm.length]:' ';
          if(isWordChar(before)||isWordChar(after)) continue; }   // 词边界：again/tag 不算 ag
        const canon=canonOf.get(nm)||nm; const id=entIdOf.get(canon);
        if(id){ found.set(id, (found.get(id)||0)+1); } break; } }
  }
  if(found.size){ hitMsgs++;
    for(const [id,n] of found){ ins.run(r.id, id, n, 'rule:name+alias'); links++; } }
}
db.exec('COMMIT');
log('② 扫描完成: 消息 '+rows.length+' 条 → 有提及 '+hitMsgs+' 条（'+(rows.length ? hitMsgs/rows.length*100 : 0).toFixed(1)+'%）｜ 提及链接 '+links+' 条 ｜ 用时 '+((Date.now()-t0)/1000).toFixed(1)+'s');
const top=db.prepare('SELECT e.name, COUNT(*) c, SUM(ue.n) tot FROM kb_utterance_entity ue JOIN kb_entity e ON e.id=ue.entity_id GROUP BY e.id ORDER BY c DESC LIMIT 10').all();
log('③ 被提及最多的个体: '+top.map(x=>x.name+'('+x.c+'条/'+x.tot+'次)').join(' | '));
const byGrp=db.prepare('SELECT e.class, COUNT(*) c FROM kb_utterance_entity ue JOIN kb_entity e ON e.id=ue.entity_id GROUP BY e.class ORDER BY c DESC LIMIT 8').all();
log('④ 按类分布: '+byGrp.map(x=>x.class+'='+x.c).join(' '));
db.close();
