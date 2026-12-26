
import { DatabaseSync } from 'node:sqlite';
import fs from 'node:fs';
import crypto from 'node:crypto';
const ENV=JSON.parse(fs.readFileSync(process.env.ENVF,'utf8'));
const BASE=ENV.base, KEY=ENV.key, MODEL=ENV.model, DB=process.env.DB, LOGF=process.env.LOGF, LIMIT=parseInt(process.env.LIMIT||'0',10);
const log=(s)=>fs.appendFileSync(LOGF,new Date().toISOString().slice(11,19)+' '+s+'\n');
const db=new DatabaseSync(DB);
db.exec("ATTACH DATABASE '"+process.env.SRC+"' AS src");
const CLASSES=['人物','势力','地点','作品','章节剧情','事件','设定','伏笔','战队','选手','赛事','名场面梗','黑称外号','英雄','术语','番剧','成员','梗','话题','玩法'];
// 取实体 + 它的证据（最多 3 条提及条目的标题与摘要）
const ents=db.prepare("SELECT id,name,work,class,mention_entries FROM kb_entity ORDER BY mention_entries DESC, id").all();
const evStmt=db.prepare("SELECT m.label,m.summary,m.domain FROM kb_mention t JOIN kb_meta m ON m.id=t.entry_id WHERE t.entity_id=? ORDER BY t.n DESC LIMIT 3");
const list=LIMIT>0?ents.slice(0,LIMIT):ents;
const SYS=['你是实体归类器。给你若干候选「实体名」以及它出现的知识条目（标题+摘要）。',
 '为每个实体判定三件事：',
 '1) class：从闭集选一个 —— '+CLASSES.join(' | '),
 '2) is_proper：是不是**专有实体**（人名/地名/组织/作品/角色/战队/赛事/英雄/特定梗名 → true；普通词、口语词、泛称、动作词 → false）',
 '3) work：所属作品名（能判断才填，否则空字符串）',
 '判定依据只看给定材料，拿不准就把 is_proper 判 false。',
 '只输出 JSON 数组，形如 [{"name":"…","class":"…","is_proper":true,"work":""}]，不要 markdown 围栏、不要解释。'].join('\n');
const CACHE=process.env.CACHE_DIR||''; const NO_CACHE=process.env.NO_CACHE==='1';
let cacheHit=0, cacheMiss=0;
const SPEC=process.env.SPEC_VERSION||'unknown';
const FP=crypto.createHash('sha1').update(MODEL+'|'+SPEC+'|'+SYS).digest('hex').slice(0,8);
if(CACHE){ fs.mkdirSync(CACHE+'/entity_typing/'+FP,{recursive:true}); }
async function call(batch){
  for(let t=0;t<3;t++){ try{
    const lines=batch.map((e,i)=>{const ev=evStmt.all(e.id).map(x=>'《'+String(x.label).slice(0,20)+'》'+(x.summary?'：'+String(x.summary).slice(0,50):'')).join(' ｜ ');
      return (i+1)+'. '+e.name+(e.work?'（疑属作品：'+e.work+'）':'')+'\n   出现于：'+(ev||'（无）');}).join('\n');
    const key=crypto.createHash('sha1').update(lines).digest('hex').slice(0,16);
    const cf3=CACHE?(CACHE+'/entity_typing/'+FP+'/'+key+'.json'):null;
    const legacy3=CACHE?(CACHE+'/entity_typing/'+key+'.json'):null;
    if(cf3&&!NO_CACHE&&!fs.existsSync(cf3)&&legacy3&&fs.existsSync(legacy3)){ try{ fs.copyFileSync(legacy3,cf3); }catch(e){} }
    if(cf3&&!NO_CACHE&&fs.existsSync(cf3)){ try{ cacheHit++; return JSON.parse(fs.readFileSync(cf3,'utf8')); }catch(e){} }
    const res=await fetch(BASE+'/chat/completions',{method:'POST',headers:{'Content-Type':'application/json','Authorization':'Bearer '+KEY},
      body:JSON.stringify({model:MODEL,messages:[{role:'system',content:SYS},{role:'user',content:lines}],temperature:0,max_tokens:1500})});
    if(!res.ok){ throw new Error('HTTP '+res.status+' '+(await res.text()).slice(0,120)); }
    const j=await res.json(); const txt=(j.choices&&j.choices[0]&&j.choices[0].message&&j.choices[0].message.content)||'';
    const i=txt.indexOf('['), k=txt.lastIndexOf(']'); if(i<0) throw new Error('无数组');
    const parsed=JSON.parse(txt.slice(i,k+1));
    if(cf3){ fs.writeFileSync(cf3, JSON.stringify(parsed), 'utf8'); cacheMiss++; }
    return parsed;
  }catch(e){ if(t===2){ log('ERR '+String(e.message||e).slice(0,160)); return null; } await new Promise(x=>setTimeout(x,700*(t+1))); } }
}
try{ db.exec("ALTER TABLE kb_entity ADD COLUMN proper INTEGER DEFAULT 1"); }catch(e){ log("proper 列已存在"); }
const upd=db.prepare("UPDATE OR IGNORE kb_entity SET class=?, proper=?, work=CASE WHEN length(?)>0 THEN ? ELSE work END WHERE id=?");
let done=0,ok=0,fail=0,properT=0; const t0=Date.now(); const B=12;
for(let i=0;i<list.length;i+=B){
  const batch=list.slice(i,i+B); const arr=await call(batch);
  db.exec('BEGIN');
  try{
    if(arr){ const byName=new Map(arr.map(x=>[String(x.name||'').trim(),x]));
      for(const e of batch){ const x=byName.get(e.name); done++;
        if(x){ ok++; const cls=CLASSES.includes(x.class)?x.class:e.class; const p=x.is_proper===false?0:1; if(p)properT++;
          upd.run(cls,p,String(x.work||''),String(x.work||''),e.id); } else { fail++; } }
    } else { done+=batch.length; fail+=batch.length; }
    db.exec('COMMIT');
  }catch(err){ db.exec('ROLLBACK'); log('批次回滚 '+err.message); }
  if(done%120===0||done===list.length) log('进度 '+done+'/'+list.length+' ok='+ok+' fail='+fail+' proper='+properT+' '+(Math.round((Date.now()-t0)/1000))+'s');
}
log('缓存指纹 '+FP+'（模型+说明书 '+SPEC+' +提示词）｜命中 '+cacheHit+' / 新调用 '+cacheMiss);
log('DONE total='+list.length+' ok='+ok+' fail='+fail+' proper='+properT+' 用时 '+Math.round((Date.now()-t0)/1000)+'s');
db.close();
