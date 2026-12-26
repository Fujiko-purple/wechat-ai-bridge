
import { DatabaseSync } from 'node:sqlite';
import fs from 'node:fs';
const ENV=JSON.parse(fs.readFileSync(process.env.ENVF,'utf8'));
const DB=process.env.DB, SRC=process.env.SRC, GROUP=process.env.GROUP||'';
const QS=JSON.parse(fs.readFileSync(process.env.QF,'utf8'));
const db=new DatabaseSync(DB); db.exec("ATTACH DATABASE '"+SRC+"' AS src");
const ents=db.prepare("SELECT id,name,class,work,mention_entries FROM kb_entity WHERE proper=1").all();
const byName=new Map(ents.map(e=>[e.name,e]));
const BOT_NAMES=['小助手','助手'];
const AT_BOT_RE=new RegExp('@\\s*(' + BOT_NAMES.join('|') + ')');
const EXCLUDE_ENT=new Set(BOT_NAMES);
const aliasMap=new Map(db.prepare("SELECT alias,canonical FROM kb_alias").all().map(x=>[x.alias,x.canonical]));
const aliasList=db.prepare("SELECT alias,canonical FROM kb_alias ORDER BY LENGTH(alias) DESC").all();
const SYS=['你是检索规划器。读用户问题，输出检索计划 JSON：',
 '{"need":true/false,  // 闲聊/问候/纯情绪 → false',
 ' "domains":["群内文化"|"群友原创"|"世界知识"],',
 ' "classes":["人物"|"作品"|"章节剧情"|"设定"|"势力"|"事件"|"伏笔"|"梗"|"成员"|"话题"|"玩法"|"战队"|"选手"|"赛事"|"名场面梗"|"黑称外号"|"英雄"|"术语"|"番剧"],',
 ' "entities":["问题里出现的具体名字（人名/作品名/战队名/梗名）"],',
 ' "keywords":["用于文本匹配的词，2-4 字，≤4 个"]}',
 '只输出 JSON，不要解释。'].join('\n');
async function plan(q){ for(let t=0;t<3;t++){ try{
  const res=await fetch(ENV.base+'/chat/completions',{method:'POST',headers:{'Content-Type':'application/json','Authorization':'Bearer '+ENV.key},
    body:JSON.stringify({model:ENV.model,messages:[{role:'system',content:SYS},{role:'user',content:q}],temperature:0,max_tokens:400})});
  if(!res.ok) throw new Error('HTTP '+res.status); const j=await res.json();
  const txt=(j.choices&&j.choices[0]&&j.choices[0].message&&j.choices[0].message.content)||'';
  const i=txt.indexOf('{'),k=txt.lastIndexOf('}'); return JSON.parse(txt.slice(i,k+1));
 }catch(e){ if(t===2) return null; await new Promise(x=>setTimeout(x,600*(t+1))); } } }
const vis="((m.visibility='public' AND (m.deny_groups IS NULL OR m.deny_groups NOT LIKE ?)) OR (m.visibility='groups' AND m.visible_groups LIKE ?) OR (m.visibility='private' AND IFNULL(m.owner_group,'')=?))";
const COLS="m.id,m.label,m.class,m.work,m.domain,m.summary,m.evidence";
const srcStmt=db.prepare("SELECT LENGTH(IFNULL(content,'')) L FROM src.knowledge WHERE id=?");
function fallback(q){
  /* 修B：确定性实体/别名命中优先，不受 need=false 影响 */
  const seen2=new Map(); const push2=(rows)=>{for(const r of rows) if(!seen2.has(r.id)) seen2.set(r.id,r);};
  const mm=db.prepare("SELECT id,name FROM kb_entity WHERE class IN ('梗','名场面梗') AND LENGTH(name)>=4").all();
  const hit=mm.filter(x=>q.includes(x.name)||x.name.includes(q));
  if(hit.length){ const ids=hit.map(x=>x.id); const ph=ids.map(()=>'?').join(',');
    push2(db.prepare("SELECT "+COLS+",(SELECT COUNT(*) FROM kb_mention t WHERE t.entry_id=m.id AND t.entity_id IN ("+ph+")) hits FROM kb_meta m WHERE "+vis+" AND hits>0 ORDER BY hits DESC LIMIT 6").all(...ids,GROUP,GROUP,GROUP)); }
  const detAlias=[]; for(const x of aliasList) if(x.alias.length>=2 && q.includes(x.alias) && !EXCLUDE_ENT.has(x.canonical)) detAlias.push(x.canonical);
  const detEnt=[]; for(const e of ents) if(e.name.length>=2 && q.includes(e.name) && !EXCLUDE_ENT.has(e.name)) detEnt.push(e.name);
  const det=[...new Set([...detEnt,...detAlias])].map(n=>byName.get(n)).filter(Boolean);
  if(det.length){ const ids=det.map(e=>e.id); const ph=ids.map(()=>'?').join(',');
    push2(db.prepare("SELECT "+COLS+",(SELECT COUNT(*) FROM kb_mention t WHERE t.entry_id=m.id AND t.entity_id IN ("+ph+")) hits FROM kb_meta m WHERE "+vis+" AND hits>0 ORDER BY hits DESC LIMIT 8").all(...ids,GROUP,GROUP,GROUP)); }
  if(!seen2.size && q.length>=4){ const like='%'+q+'%';
    push2(db.prepare("SELECT "+COLS+",0 hits FROM kb_meta m WHERE "+vis+" AND (m.label LIKE ? OR m.label = ?) ORDER BY m.id LIMIT 5").all(GROUP,GROUP,GROUP,like,q)); }
  return [...seen2.values()];
}
function run(p,q,cls0,gid){
  const fb=fallback(q); if(fb.length) return fb;
  if(!p||p.need===false) return [];
  // ① 规划器给的实体名 → 先过别名归一
  const names=new Set();
  (p.entities||[]).forEach(n=>{ const c=aliasMap.get(n)||n; names.add(c); });
  // ② 确定性别名扫描：问题里直接出现的别名 → 归一
  for(const a of aliasList) if(a.alias.length>=2 && q.includes(a.alias)) names.add(a.canonical);
  const entsP=[...names].filter(n=>!EXCLUDE_ENT.has(n)).map(n=>byName.get(n)).filter(Boolean);
  const ids=entsP.map(e=>e.id), doms=(p.domains||[]).filter(Boolean), kws=(p.keywords||[]).filter(x=>String(x).length>=2);
  const seen=new Map(); const push=(rows)=>{for(const r of rows){const cur=seen.get(r.id); if(!cur||r.hits>cur.hits) seen.set(r.id,r);} };
  if(ids.length){ const ph=ids.map(()=>'?').join(',');
    const base="SELECT "+COLS+",(SELECT COUNT(*) FROM kb_mention t WHERE t.entry_id=m.id AND t.entity_id IN ("+ph+")) hits FROM kb_meta m WHERE "+vis+" AND hits>0";
    if(doms.length>1){ for(const d of doms){ push(db.prepare(base+" AND m.domain=? ORDER BY hits DESC LIMIT 8").all(...ids,GROUP,GROUP,GROUP,d)); } }
    else push(db.prepare(base+" ORDER BY hits DESC LIMIT 12").all(...ids,GROUP,GROUP,GROUP)); }
  // 一跳展开（选边版）：按关系权重挑邻居，而不是平铺
  if(entsP.length){
    const W={出场于:9,效力于:9,创作:9,部分于:8,隶属:8,客串于:8,亲缘:8,师承:8,敌对:8,传承:7,拥有:7,回收于:7,
             参与:6,对阵:6,出处:6,创梗者:6,同源:6,引用:6,借梗:6,影射:5,致敬:5,关联于:2,同场:2,提及:1};
    const plClasses=new Set(cls0||[]);
    const relStmt=db.prepare("SELECT s,r,o FROM kb_triple_candidate WHERE (s=? OR o=?) AND rule_check='pass'");
    const cand=new Map();   // 邻居名 -> 最高得分
    for(const e of entsP.slice(0,3)){
      for(const rr of relStmt.all(e.name,e.name)){
        const other=(rr.s===e.name?rr.o:rr.s); if(!other||names.has(other)) continue;
        const oe=byName.get(other); if(!oe) continue;
        let sc=(W[rr.r]||1)*10;
        if(plClasses.size&&oe.class&&plClasses.has(oe.class)) sc+=25;   // 邻居的类与问题相关 → 加权
        if(oe.mention_entries>=3) sc+=8;                                 // 高频个体优先
        const cur=cand.get(other); if(!cur||sc>cur.sc) cand.set(other,{e:oe,sc,r:rr.r});
      }
    }
    const hopE=[...cand.values()].sort((a,b)=>b.sc-a.sc).slice(0,6).map(x=>x.e);
    if(hopE.length){ const ids2=hopE.map(e=>e.id); const ph2=ids2.map(()=>'?').join(',');
      push(db.prepare("SELECT "+COLS+",(SELECT COUNT(*) FROM kb_mention t WHERE t.entry_id=m.id AND t.entity_id IN ("+ph2+")) hits FROM kb_meta m WHERE "+vis+" AND hits>0 ORDER BY hits DESC LIMIT 6").all(...ids2,GROUP,GROUP,GROUP)); }
  }
  // 消息提及：这些个体在群里被说过什么（按群隔离）
  if(entsP.length && gid){
    try{
      const ids3=entsP.map(e=>e.id); const ph3=ids3.map(()=>'?').join(',');
      const us=db.prepare("SELECT u.ts,u.speaker,substr(IFNULL(NULLIF(u.content_clean,''),u.content),1,58) t FROM kb_utterance_entity ue JOIN kb_utterance u ON u.id=ue.utterance_id WHERE ue.entity_id IN ("+ph3+") AND u.group_id=? AND LENGTH(IFNULL(NULLIF(u.content_clean,''),u.content))>=6 ORDER BY u.ts DESC LIMIT 4").all(...ids3, gid);
      if(us.length){ const txt=us.map(x=>'['+new Date(x.ts*1000).toISOString().slice(5,10)+'] '+x.speaker+'：'+x.t).join('\n');
        push([{id:-2,label:'群聊记录 · 相关发言',class:'发言',work:'',domain:'群内文化',summary:txt.slice(0,260),evidence:'kb_utterance_entity'}]); }
    }catch(e){}
  }
  if(kws.length){ const cond=kws.map(()=>"(m.label LIKE ? OR m.summary LIKE ?)").join(' OR ');
    const ps=[]; kws.forEach(k=>ps.push('%'+k+'%','%'+k+'%'));
    let sql="SELECT "+COLS+",0 hits FROM kb_meta m WHERE "+vis+" AND ("+cond+")";
    if(doms.length) sql+=" AND m.domain IN ("+doms.map(()=>'?').join(',')+")";
    sql+=" ORDER BY m.id LIMIT 8"; push(db.prepare(sql).all(GROUP,GROUP,GROUP,...ps,...doms)); }
  const cls=(p.classes||[]).filter(Boolean);
  if(!seen.size&&cls.length){ push(db.prepare("SELECT "+COLS+",0 hits FROM kb_meta m WHERE "+vis+" AND m.class IN ("+cls.map(()=>'?').join(',')+") ORDER BY m.id LIMIT 8").all(GROUP,GROUP,GROUP,...cls)); }
  return [...seen.values()].slice(0,14);
}
const out=[];
for(const it of QS){
  const p=await plan(it.q); const rows=run(p,it.q,(p&&p.classes)||[],it.gid);
  // 发言人入口：必然注入其近况快照（按群隔离，绝不跨群）
  const atBot=AT_BOT_RE.test(String(it.q||''));
  if(it.sender && (atBot || (p && p.need !== false))){
    try{
const prof=db.prepare('SELECT summary,topics,mood,style,catchphrases,updated_at FROM kb_member_profile WHERE speaker=? AND group_id=?').get(it.sender, it.gid);
const snap=prof?null:db.prepare('SELECT speaker,group_id,recent_n,recent_text FROM kb_member_snapshot WHERE speaker=? AND group_id=?').get(it.sender, it.gid);
      if(prof){
        const tp=JSON.parse(prof.topics||'[]').slice(0,4).join('/'); const cp=JSON.parse(prof.catchphrases||'[]').slice(0,4).join('/');
        const txt=[String(prof.summary||''), tp?('常聊：'+tp):'', prof.mood?('情绪：'+prof.mood):'', cp?('口癖：'+cp):''].filter(Boolean).join('｜');
        rows.unshift({id:-1,label:'发言人档案 · '+it.sender,class:'成员',work:'',domain:'群内文化',summary:txt.slice(0,200),evidence:'kb_member_profile'});
      } else if(snap){
        rows.unshift({id:-1,label:'发言人近况 · '+snap.speaker,class:'成员',work:'',domain:'群内文化',summary:'（最近 '+snap.recent_n+' 条发言）\n'+String(snap.recent_text).slice(0,240),evidence:'kb_member_snapshot'});
      }
    }catch(e){}
  }
  let sum=0,src=0; rows.forEach(x=>{sum+=String(x.summary||'').length; const s=srcStmt.get(x.id); src+=s?s.L:0;});
  const anyWork=rows.some(x=>x.work==='云帆纪行'), anyWorld=rows.some(x=>x.domain==='世界知识');
  const bad=(it.expect==='work:云帆纪行')? rows.some(x=>x.domain!=='群友原创') : (it.expect==='domain:世界知识'? rows.some(x=>x.domain!=='世界知识'):false);
  let v='—';
  if(it.expect==='zero') v= rows.length===0?'PASS(零注入)':'FAIL('+rows.length+')';
  else if(it.expect==='work:云帆纪行') v= anyWork?(bad?'部分':'PASS'):'MISS';
  else if(it.expect.startsWith('domain:')) { const d=it.expect.slice(7); v= rows.some(x=>x.domain===d)?'PASS':'MISS'; }
  else if(it.expect==='both') v= (anyWork&&anyWorld)?'PASS(两域)':((anyWork||anyWorld)?'部分(单域)':'MISS');
  else v= rows.length?'PASS(有召回)':'MISS';
  out.push({id:it.id,n:rows.length,sum,src,v,names:[...new Set((p&&p.entities||[]))].join('+')});
}
for(const o of out) console.log([o.id,String(o.n).padStart(2),('摘'+o.sum).padEnd(7),('原'+(o.src/1000).toFixed(1)+'k').padEnd(9),o.v,o.names.slice(0,16)].join(' | '));
const avg=a=>Math.round(a.reduce((x,y)=>x+y,0)/a.length);
const agg={P:0,B:0,M:0,F:0}; out.forEach(o=>{if(/^PASS/.test(o.v))agg.P++;else if(/^部分/.test(o.v))agg.B++;else if(o.v==='MISS')agg.M++;else agg.F++;});
console.log('\n=== v4（含别名归一）===');
console.log('PASS='+agg.P+' 部分='+agg.B+' MISS='+agg.M+' FAIL='+agg.F+' / '+out.length);
console.log('注入: 摘要平均 '+avg(out.map(o=>o.sum))+' 字 | 原文平均 '+avg(out.map(o=>o.src))+' 字');
const z=out.filter(o=>o.id[0]==='D'); console.log('D 零注入: '+z.filter(o=>/PASS/.test(o.v)).length+'/'+z.length);
const e=out.filter(o=>o.id[0]==='E'); console.log('E 两域: '+e.filter(o=>/PASS/.test(o.v)).length+'/'+e.length);
db.close();
