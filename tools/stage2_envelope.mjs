
import { DatabaseSync } from 'node:sqlite';
import crypto from 'node:crypto';
import fs from 'node:fs';
const ENV=JSON.parse(fs.readFileSync(process.env.ENVF,'utf8'));
const BASE=ENV.base, KEY=ENV.key, MODEL=ENV.model, DB=process.env.DB, LOGF=process.env.LOGF, LIMIT=parseInt(process.env.LIMIT||'0',10);
const log=(s)=>{const line=new Date().toISOString().slice(11,19)+' '+s+'\n';fs.appendFileSync(LOGF,line);};
const db=new DatabaseSync(DB);
db.exec("ATTACH DATABASE '"+process.env.SRC+"' AS src");
const CLASSES={'群内文化':['梗','事件','成员','话题','玩法'],'群友原创':['人物','章节剧情','事件','设定','伏笔','作品'],'世界知识':['战队','选手','赛事','名场面梗','黑称外号','英雄','术语','番剧']};
const RELS={'群内文化':['创梗者','参与','关联于','出处'],'群友原创':['部分于','出场于','隶属','创作','传承','拥有','师承','亲缘','敌对','回收于','关联于'],'世界知识':['效力于','对阵','关联于','出处']};
const META=new Set(['群友原创','群内文化','世界知识','群友作品','本片段','片段','设定','人物','事件','伏笔','章节剧情','进度','梗','话题','玩法','成员']);
const CHAP=/第\s*[0-9一二三四五六七八九十]+\s*[章卷节]|分卷|卷名/;
const GENERIC=/^(师父|师傅|恩师|老师|前辈|大人|老祖|长老|殿下|公子|先生|船主|作者|群友|老船夫|大师兄)$/;
const KIN=/[亲兄姐弟妹父母子女叔姨爷祖孙夫妇妻]/;
let rows=db.prepare("SELECT m.id,m.class,m.label,m.work,m.domain,m.owner_group,k.tags,k.content FROM kb_meta m JOIN src.knowledge k ON k.id=m.id WHERE m.env_json IS NULL ORDER BY m.id").all();
if(LIMIT>0) rows=rows.slice(0,LIMIT);
log('待跑 '+rows.length+' 条');
const SYS=(dom)=>['你是知识抽取器。铁律：只依据【正文】抽取，正文里没有的一律不许写。',
 '本条所属域：'+dom+'。类闭集：'+CLASSES[dom].join(' | ')+'。',
 '关系闭集：'+RELS[dom].join(' | ')+'。端点是作品名时可直接用作品名。',
 '关系硬规则：s/o 必须是正文里出现的具体实体名；禁止用域名/库标签/占位符/章节名当端点；语义要对（卷名不能用「出场于」；「部分于」是小属于大；「亲缘」须正文有亲属依据）。',
 '实体硬规则：实体名必须**逐字出现在正文里**，不许拼接、不许缩写、不许把描述句当实体、不许输出书名切片；标题里才有而正文没有的不许输出。',
 '别名硬规则：只有正文明确写了「某某＝某某称呼」才输出；禁自映射、禁单字、禁泛称（恩师/船主/大师兄不是别名）。',
 '只输出一个 JSON 对象，不要 markdown 围栏、不要解释。'].join('\n');
const ask=(r,w)=>['【正文】'+String(r.content||'').slice(0,1600),'【标题】'+r.label,'【所属域】'+r.domain,'',
 '输出 JSON（不确定就留空数组，宁缺勿错）：',
 '{"type":"<'+CLASSES[r.domain].join('|')+' 之一>","entities":["正文里逐字出现的实体名，≤8"],"aliases":["规范名=别名，≤4"],"relations":[{"s":"实体","r":"<闭集之一>","o":"实体"}],"one_line":"≤40字摘要","confidence":"high|mid|low"}'].join('\n');
const CACHE=process.env.CACHE_DIR||''; const NO_CACHE=process.env.NO_CACHE==='1';
let cacheHit=0, cacheMiss=0;
const SPEC=process.env.SPEC_VERSION||'unknown';
const FP=crypto.createHash('sha1').update(MODEL+'|'+SPEC+'|'+SYS.toString()).digest('hex').slice(0,8);
if(CACHE){ fs.mkdirSync(CACHE+'/envelope/'+FP,{recursive:true}); }
async function one(r){
  const cf=CACHE?(CACHE+'/envelope/'+FP+'/'+r.id+'.json'):null;
  const legacy=CACHE?(CACHE+'/envelope/'+r.id+'.json'):null;
  if(cf&&!NO_CACHE&&!fs.existsSync(cf)&&legacy&&fs.existsSync(legacy)){ try{ fs.copyFileSync(legacy,cf); }catch(e){} }
  if(cf&&!NO_CACHE&&fs.existsSync(cf)){ try{ cacheHit++; return JSON.parse(fs.readFileSync(cf,'utf8')); }catch(e){} }
  for(let t=0;t<3;t++){ try{
    const payload={model:MODEL,messages:[{role:'system',content:SYS(r.domain)},{role:'user',content:ask(r)}],temperature:0,max_tokens:1200};
    const bs=JSON.stringify(payload);
    const res=await fetch(BASE+'/chat/completions',{method:'POST',headers:{'Content-Type':'application/json','Authorization':'Bearer '+KEY},body:bs});
    if(!res.ok){ const bt=await res.text(); throw new Error('HTTP '+res.status+' '+bt.slice(0,140)); }
    const j=await res.json(); const txt=(j.choices&&j.choices[0]&&j.choices[0].message&&j.choices[0].message.content)||'';
    const i=txt.indexOf('{'),k2=txt.lastIndexOf('}'); if(i<0) throw new Error('空正文');
    const parsed=JSON.parse(txt.slice(i,k2+1));
    if(cf){ fs.writeFileSync(cf, JSON.stringify(parsed), 'utf8'); cacheMiss++; }
    return parsed;
  }catch(e){ if(t===2){ fs.appendFileSync(LOGF,'ERR '+String(e&&e.message||e).slice(0,700)+'\n'); return null; } await new Promise(x=>setTimeout(x,700*(t+1))); } }
}
function validate(r,raw){
  if(!raw) return null;
  const body=String(r.content||''); const inB=(s)=>!!s&&body.includes(s);
  const cls=CLASSES[r.domain].includes(raw.type)?raw.type:'';
  let entities=[...new Set((raw.entities||[]).map(s=>String(s).trim()))].filter(s=>{ if(!s||META.has(s)||s===r.work)return false;
    if(s.length>=2) return inB(s); return /^[\u4e00-\u9fa5]$/.test(s)&&inB(s); });
  const entSet=new Set(entities);
  const aliases=[]; (raw.aliases||[]).forEach(a=>{const p=String(a).split('=').map(s=>s.trim());
    if(p.length!==2||!p[0]||!p[1]||p[0]===p[1])return; if(p[0].length<2||p[1].length<2||p[1].length>8)return;
    if(/[的是了在]/.test(p[1])||GENERIC.test(p[1])||GENERIC.test(p[0]))return; if(!inB(p[1]))return; aliases.push(p[0]+'='+p[1]);});
  const rels=[]; (raw.relations||[]).forEach(x=>{const s=String(x.s||'').replace(/\|/g,'').trim(),o=String(x.o||'').replace(/\|/g,'').trim(),rel=String(x.r||'').trim();
    if(!RELS[r.domain].includes(rel)||s===o)return; if(CHAP.test(s)||CHAP.test(o)||META.has(s)||META.has(o))return;
    const fix=(t)=>{ if(t===r.work) return true; if(entSet.has(t)) return true; if(t.length>=2&&inB(t)){entSet.add(t);entities.push(t);return true;} return false; };
    if(!fix(s)||!fix(o))return;
    if(rel==='亲缘'){const i=body.indexOf(s),j=body.indexOf(o);const lo=Math.max(0,Math.min(i,j)-40),hi=Math.min(body.length,Math.max(i,j)+40);
      if(i<0||j<0||!KIN.test(body.slice(lo,hi)))return;}
    rels.push({s,r:rel,o});});
  const kept=[cls?1:0,entities.length?1:0,rels.length?1:0,aliases.length?1:0].reduce((a,b)=>a+b,0);
  return {cls,entities,aliases,rels,one_line:String(raw.one_line||'').slice(0,60),confidence:kept>=3?'high':kept===2?'mid':'low'};
}
const upMeta=db.prepare('UPDATE kb_meta SET class=COALESCE(NULLIF(?,\'\'),class), summary=?, env_json=?, updated_at=? WHERE id=?');
const insEnt=db.prepare('INSERT OR IGNORE INTO kb_entity(name,class,work,aliases,visibility,owner_group,first_seen_entry,stamp) VALUES(?,?,?,?,?,?,?,?)');
const insTri=db.prepare('INSERT OR IGNORE INTO kb_triple_candidate(s,r,o,entry_id,evidence,status,reason,rule_check,stamp) VALUES(?,?,?,?,?,?,?,?,?)');
const t0=Date.now(); let done=0,ok=0,fail=0,ents=0,tris=0; const CONC=4; const stamp='v1.3/glm-5.3-flash/'+new Date().toISOString().slice(0,10);
for(let i=0;i<rows.length;i+=CONC){
  const batch=rows.slice(i,i+CONC);
  const res=await Promise.all(batch.map(async r=>({r,raw:await one(r)})));
  db.exec('BEGIN');
  try{ for(const {r,raw} of res){ const v=validate(r,raw); done++;
      if(v){ ok++; upMeta.run(v.cls,v.one_line,JSON.stringify({entities:v.entities,aliases:v.aliases,confidence:v.confidence}),Math.floor(Date.now()/1000),r.id);
        for(const e of v.entities){ insEnt.run(e,v.cls==='人物'?'人物':null,r.work||null,null,'public',r.owner_group,r.id,stamp); ents++; }
        for(const x of v.rels){ insTri.run(x.s,x.r,x.o,r.id,'entry:'+r.id,'candidate','LLM 抽取·待规则复验','pending',stamp); tris++; } }
      else fail++; }
    db.exec('COMMIT');
  }catch(e){ db.exec('ROLLBACK'); log('批次回滚 '+e.message); }
  if(done%80===0||done===rows.length) log('进度 '+done+'/'+rows.length+' ok='+ok+' fail='+fail+' 实体'+ents+' 关系候选'+tris+' '+(Math.round((Date.now()-t0)/1000))+'s');
}
log('DONE total='+rows.length+' ok='+ok+' fail='+fail+' 用时 '+Math.round((Date.now()-t0)/1000)+'s');
db.close();
