// 阶段 6：成员画像（整理层）—— 把「最近 N 条原文」升级成 LLM 档案
// 产出：kb_member_profile（按 人 × 群），字段：近况 / 常聊主题 / 情绪基调 / 说话风格 / 关系 / 口头禅
// 设计：① 原著是 kb_utterance（不动）；② 画像是整理层产物，可重算；③ 缓存 key 含 模型+说明书版本+提示词
import { DatabaseSync } from 'node:sqlite';
import fs from 'node:fs'; import crypto from 'node:crypto';
const ENV=JSON.parse(fs.readFileSync(process.env.ENVF,'utf8'));
const DB=process.env.DB, CACHE=process.env.CACHE_DIR||'', SPEC=process.env.SPEC_VERSION||'unknown';
const LOGF=process.env.LOGF||'stage6.log';
const log=(s)=>{const l=new Date().toISOString().slice(11,19)+' '+s+'\n'; fs.appendFileSync(LOGF,l); console.log(s);};
const db=new DatabaseSync(DB);
db.exec([
  'CREATE TABLE IF NOT EXISTS kb_member_profile(speaker TEXT, group_id TEXT, recent_n INTEGER, sample_n INTEGER,',
  '  span_from INTEGER, span_to INTEGER, summary TEXT, topics TEXT, mood TEXT, style TEXT, relations TEXT, catchphrases TEXT,',
  '  raw_json TEXT, updated_at INTEGER, evidence TEXT, PRIMARY KEY(speaker, group_id));',
].join('\n'));
const SYS=['你是群聊画像整理器。读某个群成员最近的发言，产出**简洁、可核查**的画像。',
 '只输出 JSON：{',
 '"summary":"近况与身份，≤80字，只写发言里能看出的",',
 '"topics":["常聊主题，≤5个，各≤8字"],',
 '"mood":"情绪基调，≤20字",',
 '"style":"说话风格（口癖/句式），≤30字",',
 '"relations":["与其他成员的关系，≤4条，各≤16字"],',
 '"catchphrases":["高频用语，≤5个，各≤10字"]',
 '}',
 '要求：只依据给出的发言，不要编造；看不出的字段留空字符串或空数组。不要 markdown 围栏。'].join('\n');
const FP=crypto.createHash('sha1').update(ENV.model+'|'+SPEC+'|'+SYS).digest('hex').slice(0,8);
if(CACHE) fs.mkdirSync(CACHE+'/member_profile/'+FP,{recursive:true});
async function ask(txt,key){
  const cf=CACHE?(CACHE+'/member_profile/'+FP+'/'+key+'.json'):null;
  if(cf&&fs.existsSync(cf)){ try{ return {v:JSON.parse(fs.readFileSync(cf,'utf8')),hit:true}; }catch(e){} }
  for(let t=0;t<3;t++){ try{
    const res=await fetch(ENV.base+'/chat/completions',{method:'POST',headers:{'Content-Type':'application/json','Authorization':'Bearer '+ENV.key},
      body:JSON.stringify({model:ENV.model,messages:[{role:'system',content:SYS},{role:'user',content:txt}],temperature:0,max_tokens:800})});
    if(!res.ok) throw new Error('HTTP '+res.status);
    const j=await res.json(); const c=(j.choices&&j.choices[0]&&j.choices[0].message&&j.choices[0].message.content)||'';
    const i=c.indexOf('{'),k=c.lastIndexOf('}'); if(i<0) throw new Error('无 JSON');
    const v=JSON.parse(c.slice(i,k+1)); if(cf) fs.writeFileSync(cf,JSON.stringify(v),'utf8');
    return {v,hit:false};
  }catch(e){ if(t===2){ log('ERR '+key+' '+String(e.message||e).slice(0,120)); return {v:null,hit:false}; } await new Promise(x=>setTimeout(x,800*(t+1))); } }
}
const people=db.prepare("SELECT speaker, group_id, COUNT(*) n FROM kb_utterance WHERE speaker<>'(无署名)' GROUP BY speaker, group_id ORDER BY n DESC").all();
log('① 待建档成员: '+people.length+' 个（人 × 群）');
let done=0,hitN=0,fail=0;
for(const p of people){
  const recent=db.prepare('SELECT ts,content FROM kb_utterance WHERE speaker=? AND group_id=? ORDER BY ts DESC LIMIT 120').all(p.speaker,p.group_id);
  const older=db.prepare('SELECT ts,content FROM kb_utterance WHERE speaker=? AND group_id=? ORDER BY ts ASC LIMIT 60').all(p.speaker,p.group_id);
  if(!recent.length) continue;
  const fmt=(rows)=>rows.slice().reverse().map(r=>'['+new Date(r.ts*1000).toISOString().slice(5,16).replace('T',' ')+'] '+String(r.content).slice(0,80)).join('\n');
  const txt='【成员】'+p.speaker+'\n【总发言数】'+p.n+'\n【最近发言（新→旧）】\n'+fmt(recent)+'\n\n【更早的样本（早期发言）】\n'+fmt(older);
  const key=crypto.createHash('sha1').update(p.speaker+'|'+p.group_id).digest('hex').slice(0,16);
  const r=await ask(txt,key); if(r.hit) hitN++; if(!r.v){ fail++; continue; }
  const v=r.v;
  db.prepare('INSERT OR REPLACE INTO kb_member_profile(speaker,group_id,recent_n,sample_n,span_from,span_to,summary,topics,mood,style,relations,catchphrases,raw_json,updated_at,evidence) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)')
    .run(p.speaker,p.group_id,recent.length,older.length,older.length?older[0].ts:recent[recent.length-1].ts,recent[0].ts,
      String(v.summary||'').slice(0,120),JSON.stringify(v.topics||[]),String(v.mood||'').slice(0,40),String(v.style||'').slice(0,60),
      JSON.stringify(v.relations||[]),JSON.stringify(v.catchphrases||[]),JSON.stringify(v),Math.floor(Date.now()/1000),'kb_utterance:最近'+recent.length+'条+早期'+older.length+'条');
  done++;
  log('  · 已处理一条成员画像');
}
log('② 画像完成: '+done+' 份 ｜ 缓存命中 '+hitN+' ｜ 失败 '+fail);
const row=db.prepare('SELECT COUNT(*) c FROM kb_member_profile').get();
log('③ kb_member_profile 行数: '+row.c);
db.close();
