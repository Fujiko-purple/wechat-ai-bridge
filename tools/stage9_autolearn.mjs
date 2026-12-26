// 阶段 9：自动练库（遇到才学）—— 支持全量并发跑
// 用法: FULL=1 CONC=6 node stage9_autolearn.mjs   （循环到消息耗尽）
import { DatabaseSync } from 'node:sqlite';
import fs from 'node:fs'; import crypto from 'node:crypto';
const ENV=JSON.parse(fs.readFileSync(process.env.ENVF,'utf8'));
const DB=process.env.DB, CACHE=process.env.CACHE_DIR||'', SPEC=process.env.SPEC_VERSION||'x';
const LOGF=process.env.LOGF||'stage9.log';
const log=(s)=>{ const l=new Date().toISOString().slice(11,19)+' '+s+'\n'; try{ fs.appendFileSync(LOGF,l); }catch(e){} console.log(s); };   // 日志失败绝不杀死进程
const CONC=parseInt(process.env.CONC||'6',10), BATCH=25;
const MINLEN=parseInt(process.env.MINLEN||'10',10);
const db=new DatabaseSync(DB);
db.exec('CREATE TABLE IF NOT EXISTS kb_learn_state(key TEXT PRIMARY KEY, last_ts INTEGER, updated_at INTEGER)');
const st=db.prepare("SELECT last_ts FROM kb_learn_state WHERE key='autolearn'").get();
let fromTs=st&&st.last_ts?st.last_ts:0;
const names=db.prepare('SELECT name FROM kb_entity WHERE proper=1').all().map(x=>x.name);
const aliasN=db.prepare('SELECT alias FROM kb_alias').all().map(x=>x.alias);
const nameList=names.slice(0,300).join('、'), aliasList=aliasN.slice(0,120).join('、');
const SYS=['你是知识库的「遇到才学」判定器：给一批群聊消息与已有词表，找出消息里出现但词表里没有的、有实指的个体或新叫法。',
 '输出 JSON 数组 [{"name":"","kind":"新个体|别名","class":"","domain":"群内文化|群友原创|世界知识","is_alias_of":"","evidence":"原文片段≤20字","confidence":"high|mid|low"}]',
 '★ class 只能从这个闭集里选（严禁自创、严禁带斜杠的组合名）：作品/游戏/战队/选手/赛事/名场面梗/黑称外号/英雄/术语/番剧/梗/成员/话题/玩法/人物/设定/势力/事件/伏笔/章节剧情/地点/合集' +
 '  选不出就留空字符串，不要硬凑。',
 '要点：① 只挑有实指的个体，日常词与语气词一律不要；',
 '② 某说法是已知个体的新叫法 → kind=别名 且 is_alias_of 填规范名；③ 没有就输出 []。只输出数组。'].join('\n');
const FP=crypto.createHash('sha1').update(ENV.model+'|'+SPEC+'|'+SYS).digest('hex').slice(0,8);
if(CACHE) fs.mkdirSync(CACHE+'/autolearn/'+FP,{recursive:true});
const mem=new Map();
async function ask(txt,key){
  if(mem.has(key)) return mem.get(key);
  const cf=CACHE?(CACHE+'/autolearn/'+FP+'/'+key+'.json'):null;
  if(cf&&fs.existsSync(cf)){ try{ const v=JSON.parse(fs.readFileSync(cf,'utf8')); mem.set(key,v); return v; }catch(e){} }
  for(let t=0;t<3;t++){ try{
    const res=await fetch(ENV.base+'/chat/completions',{method:'POST',headers:{'Content-Type':'application/json','Authorization':'Bearer '+ENV.key},
      body:JSON.stringify({model:ENV.model,messages:[{role:'system',content:SYS},{role:'user',content:txt}],temperature:0,max_tokens:1500})});
    if(!res.ok) throw new Error('HTTP '+res.status);
    const j=await res.json(); const x=(j.choices&&j.choices[0]&&j.choices[0].message&&j.choices[0].message.content)||'';
    const i=x.indexOf('['),k=x.lastIndexOf(']'); if(i<0) throw new Error('无数组');
    const arr=JSON.parse(x.slice(i,k+1)); if(cf) fs.writeFileSync(cf,JSON.stringify(arr),'utf8'); mem.set(key,arr); return arr;
  }catch(e){ if(t===2){ log('ERR '+String(e.message||e).slice(0,70)); return []; } await new Promise(z=>setTimeout(z,600*(t+1))); } }
}
const insE=db.prepare('INSERT OR IGNORE INTO kb_entity(name,class,work,visibility,owner_group,proper,stamp,status,learned_from,learned_at,confidence,mention_count,mention_entries) VALUES(?,?,?,?,?,?,?,?,?,?,?,0,0)');
const insC=db.prepare('INSERT OR IGNORE INTO kb_alias_candidate(alias,canonical,scope_kind,scope_value,source,evidence,confidence,reason) VALUES(?,?,?,?,?,?,?,?)');
const insLog=db.prepare('INSERT INTO kb_change_log(at,actor,action,target,tbl,field,why,src,before,after) VALUES(?,?,?,?,?,?,?,?,?,?)');
let ne=0,na=0,rj=0,seen=0,nb=0; const now=Math.floor(Date.now()/1000);
async function proc(chunk){
  const txt='【已知词表片段】'+nameList+'\n【已知别名】'+aliasList+'\n\n【群聊消息】\n'+chunk.map((r,k)=>(k+1)+'. '+String(r.t).slice(0,80)).join('\n');
  const arr=await ask(txt,'w'+Math.floor(chunk[0].ts)+'_'+chunk[0].id);
  for(const v of arr){
    const nm=String(v.name||'').trim(); seen++;
    if(!nm||nm.length<2||nm.length>10||!/^[\u4e00-\u9fa5A-Za-z0-9·]+$/.test(nm)){ rj++; continue; }
    if(names.includes(nm)||aliasN.includes(nm)){ rj++; continue; }
    const gid=String(chunk[0].group_id); const ev=String(v.evidence||'').slice(0,40);
    if(v.kind==='别名'&&String(v.is_alias_of||'').trim()){
      const rr=insC.run(nm,String(v.is_alias_of).trim(),'群',gid,'autolearn',ev,v.confidence||'low','遇到才学：'+ev);
      if(rr.changes){ na++; insLog.run(now,'autolearn','insert_alias_candidate',nm,'kb_alias_candidate','alias',ev,'stage9','' ,String(v.is_alias_of)); } continue; }
    if(!(v.confidence==='high'||v.confidence==='mid')){ rj++; continue; }
    const dom=String(v.domain||'群内文化'); const vis=dom==='世界知识'?'public':'private';
    const rr=insE.run(nm,String(v.class||''),'',vis,dom==='世界知识'?null:gid,1,'autolearn/v2/'+SPEC,'candidate','stage9:'+new Date(chunk[0].ts*1000).toISOString().slice(0,10)+' '+ev,now,v.confidence);
    if(rr.changes){ ne++; names.push(nm); insLog.run(now,'autolearn','insert_entity_candidate',nm,'kb_entity','name',ev,'stage9','',String(v.class||'')+'/'+dom); }
  }
}
const t0=Date.now();
while(true){
  const rows=db.prepare("SELECT id,group_id,ts,speaker,IFNULL(NULLIF(content_clean,''),content) t FROM kb_utterance WHERE LENGTH(IFNULL(NULLIF(content_clean,''),content))>=? AND ts>? ORDER BY ts ASC LIMIT ?").all(MINLEN,fromTs,BATCH*CONC);
  if(!rows.length) break;
  const chunks=[]; for(let i=0;i<rows.length;i+=BATCH) chunks.push(rows.slice(i,i+BATCH));
  await Promise.all(chunks.map(proc));
  fromTs=rows[rows.length-1].ts; nb+=chunks.length;
  db.prepare("INSERT OR REPLACE INTO kb_learn_state(key,last_ts,updated_at) VALUES('autolearn',?,?)").run(fromTs,now);
  if(nb%20===0) log('  ... 已处理 '+nb+' 批 ｜ 新个体 '+ne+' ｜ 别名 '+na+' ｜ 水位 '+new Date(fromTs*1000).toISOString().slice(0,10));
}
log('★ 全量完成: 批 '+nb+' ｜ 提出 '+seen+' ｜ 新个体候选 '+ne+' ｜ 别名候选 '+na+' ｜ 驳回 '+rj+' ｜ 用时 '+((Date.now()-t0)/60000).toFixed(1)+' 分钟');
log('  候选态实体累计: '+db.prepare("SELECT COUNT(*) c FROM kb_entity WHERE status='candidate'").get().c);
const byc=db.prepare("SELECT class, COUNT(*) c FROM kb_entity WHERE status='candidate' GROUP BY class ORDER BY c DESC LIMIT 10").all();
log('  候选按类: '+byc.map(x=>(x.class||'(空)')+'='+x.c).join(' '));
db.close();
