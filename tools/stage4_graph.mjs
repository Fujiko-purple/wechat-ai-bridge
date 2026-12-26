// 阶段 4：mention 重建 + 关联度 + 别名归并 + 关系规则校验（纯本地，不调 LLM）
// 用法：ENVF=... DB=... SRC=... node tools/stage4_graph.mjs
import { DatabaseSync } from 'node:sqlite';
import fs from 'node:fs';
const DB=process.env.DB, SRC=process.env.SRC, LOGF=process.env.LOGF||'stage4.log';
const log=(s)=>{const l=new Date().toISOString().slice(11,19)+' '+s+'\n';fs.appendFileSync(LOGF,l);console.log(s);};
const db=new DatabaseSync(DB); db.exec("ATTACH DATABASE '"+SRC+"' AS src");
const q=(s,...p)=>db.prepare(s).all(...p);
// ① mention：按信封里的实体名重建（名字 → entity_id）
const ent=new Map(q('SELECT id,name FROM kb_entity').map(e=>[e.name,e.id]));
db.exec('DELETE FROM kb_mention');
const insM=db.prepare('INSERT OR REPLACE INTO kb_mention(entry_id,entity_id,n) VALUES(?,?,?)');
let mentions=0; db.exec('BEGIN');
for(const m of q('SELECT m.id, m.env_json, k.content FROM kb_meta m JOIN src.knowledge k ON k.id=m.id WHERE m.env_json IS NOT NULL')){
  let e; try{ e=JSON.parse(m.env_json); }catch{ continue; }
  for(const name of (e.entities||[])){ const id=ent.get(name); if(!id) continue;
    const c=String(m.content||''); let n=0,i=0; while((i=c.indexOf(name,i))>=0){n++;i+=name.length;}
    insM.run(m.id,id,Math.max(1,n)); mentions++; }
}
db.exec('COMMIT');
db.exec('UPDATE kb_entity SET mention_count=(SELECT IFNULL(SUM(n),0) FROM kb_mention WHERE entity_id=kb_entity.id), mention_entries=(SELECT COUNT(*) FROM kb_mention WHERE entity_id=kb_entity.id)');
log('① mention 重建 '+mentions+' 条');
// ② 关系规则校验（闭集 + 端点合法性 + 万能词标记）
const ENTITY_CLASSES=new Set(['作品','游戏','战队','选手','赛事','名场面梗','黑称外号','英雄','术语','番剧','梗','成员','话题','玩法','人物','设定','势力','事件','伏笔','章节剧情','地点','合集']);
const RELSET={群内文化:['创梗者','参与','关联于','出处','部分于','创作','同场','提及','引用','影射','同源','致敬','借梗','效力于'],群友原创:['部分于','出场于','客串于','出身于','隶属','创作','传承','拥有','师承','亲缘','敌对','回收于','关联于','同场','提及','引用','影射','引用','影射','同源','致敬','借梗'],世界知识:['效力于','参与','擅长','对阵','关联于','出处','部分于','创作','同场','提及','引用','影射','同源','致敬','借梗']};
const META=new Set(['群友原创','群内文化','世界知识','本片段','设定','人物','事件','伏笔','章节剧情','梗','话题','玩法','成员']);
const CHAP=/第\s*[0-9一二三四五六七八九十]+\s*[章卷节]|分卷|卷名/;
const upd=db.prepare('UPDATE kb_triple_candidate SET rule_check=?, status=? WHERE id=?');
const rows=q('SELECT t.id,t.s,t.r,t.o,m.domain FROM kb_triple_candidate t LEFT JOIN kb_meta m ON m.id=t.entry_id');
const names=new Set(q('SELECT name FROM kb_entity').map(x=>x.name)); let pass=0; const stat={};
db.exec('BEGIN');
for(const x of rows){ let v='pass', st='candidate';
  if(x.domain && !(RELSET[x.domain]||[]).includes(x.r)) v='fail:关系不在该域闭集';
  else if(META.has(x.s)||META.has(x.o)) v='fail:端点是标签词';
  else if(CHAP.test(x.s)||CHAP.test(x.o)) v='fail:端点是章节名';
  else if(x.s===x.o) v='fail:自环';
  else if(!names.has(x.s)&&!names.has(x.o)) v='warn:端点不在实体表';
  else if(x.r==='关联于') v='warn:万能词(待拆)';
  if(v==='pass') pass++; else if(v.startsWith('fail')) st='rejected';
  stat[v]=(stat[v]||0)+1; upd.run(v,st,x.id); }
db.exec('COMMIT');
log('② 关系校验 '+rows.length+' 条: pass='+pass+' '+JSON.stringify(stat));
// ②.5 构建别名候选（三来源：对照类条目 / 信封 aliases / kv 曾用名）
const TITLES=q("SELECT id,title FROM src.knowledge WHERE title LIKE '%对照%' OR title LIKE '%外号%' OR title LIKE '%黑称%' OR title LIKE '%叫法%' OR title LIKE '%本尊%' OR title LIKE '%更名%'");
const RE1=/([\u4e00-\u9fa5A-Za-z0-9·\-]{2,16})\s*[=＝→]\s*([\u4e00-\u9fa5A-Za-z0-9·\-]{2,16})/g;
const NOISE=/^(构词方式|赌博|打得好|打得差|褒称|贬称|把选手|读博)$/;
const NAMESET=new Set(q('SELECT name FROM kb_entity').map(x=>x.name));
db.exec('DELETE FROM kb_alias_candidate');
const insC=db.prepare('INSERT OR IGNORE INTO kb_alias_candidate(alias,canonical,entity_id,scope_kind,scope_value,source,evidence,confidence,reason) VALUES(?,?,?,?,?,?,?,?,?)');
const add=(alias,canon,source,ev,sk,sv)=>{ alias=String(alias).trim(); canon=String(canon).trim();
  if(!alias||!canon||alias===canon) return; if(alias.length<2||canon.length<2) return;
  if(NOISE.test(alias)||NOISE.test(canon)) return; if(/[的是了在把]/.test(alias)) return;
  const eid=NAMESET.has(canon)?db.prepare('SELECT id FROM kb_entity WHERE name=? LIMIT 1').get(canon).id:null;
  const r2=insC.run(alias,canon,eid,sk||'全局',sv||'',source,ev,eid?'mid':'low',eid?'':'规范名不在实体表'); return r2.changes>0; };
let cA=0,cB=0,cC=0; db.exec('BEGIN');
for(const t of TITLES){ const c=(db.prepare('SELECT content FROM src.knowledge WHERE id=?').get(t.id)||{}).content||''; let m;
  while((m=RE1.exec(c))){ if(add(m[1],m[2],'对照条目','entry:'+t.id)) cA++; } }
for(const m of q('SELECT id,domain,work,env_json FROM kb_meta WHERE env_json IS NOT NULL')){
  let e; try{ e=JSON.parse(m.env_json); }catch{ continue; }
  for(const a of (e.aliases||[])){ const p=String(a).split('='); if(p.length!==2) continue;
    const sk=m.work?'作品':(m.domain==='群内文化'?'群':'全局'); if(add(p[1],p[0],'抽取','entry:'+m.id,sk,m.work||'')) cB++; } }
for(const k of ['former_names','wx_nicknames']){ const r=db.prepare('SELECT value FROM src.kv WHERE key=?').get(k); if(!r) continue;
  let v; try{ v=JSON.parse(r.value); }catch{ continue; }
  for(const [canon,als] of Object.entries(v)) for(const a of (Array.isArray(als)?als:[als])) if(add(a,canon,'kv曾用名','kv:'+k,'群','')) cC++; }
db.exec('COMMIT');
log('②.5 别名候选: 对照条目 '+cA+' + 抽取 '+cB+' + kv '+cC);
// ③ 别名归并：互为别名的名字取连通分量，选规范名（真名/官方名优先，戏谑前缀与黑称降权）
const pairs=q('SELECT alias,canonical FROM kb_alias_candidate');
const parent=new Map(); const find=(x)=>{while(parent.get(x)!==x){parent.set(x,parent.get(parent.get(x)));x=parent.get(x);}return x;};
const union=(a,b)=>{if(!parent.has(a))parent.set(a,a);if(!parent.has(b))parent.set(b,b);const ra=find(a),rb=find(b);if(ra!==rb)parent.set(ra,rb);};
pairs.forEach(p=>union(p.alias,p.canonical));
const cl=new Map(); pairs.forEach(p=>{const r=find(p.alias);if(!cl.has(r))cl.set(r,new Set());cl.get(r).add(p.alias);cl.get(r).add(p.canonical);});
const cls=new Map(q('SELECT id,name,class,mention_entries FROM kb_entity').map(e=>[e.name,e]));
const PROPER=new Set(['选手','战队','成员','人物','作品','势力','赛事','英雄','番剧','地点','合集','梗']);
const JOKE=/^(牢|大|小|黑|老|神|皇|酱|崽|÷|狗|猪|猴|球|饼|爹|爷)/;
const OFFICIAL=/俱乐部|战队|超玩会|电子竞技|《|》|eStar|狼队|AG|TTG|Hero|DRG|KPL/;
const score=(n)=>{const e=cls.get(n); let s=e?Math.min(e.mention_entries||0,200)*10:0;
  if(OFFICIAL.test(n))s+=25; if(e&&PROPER.has(e.class))s+=40; if(e&&e.class==='黑称外号')s-=60;
  if(JOKE.test(n))s-=50; if(e&&['梗','术语','名场面梗'].includes(e.class)&&!PROPER.has(e.class))s-=10; return s;};
db.exec('DELETE FROM kb_alias');
const insA=db.prepare('INSERT OR IGNORE INTO kb_alias(alias,canonical,entity_id,scope_kind,origin_kind,reviewed,needs_review) VALUES(?,?,?,?,?,?,?)');
let aliases=0, clusters=0; db.exec('BEGIN');
for(const [,members] of cl){ const names2=[...members]; if(names2.length<2) continue; clusters++;
  let canon=names2[0]; for(const n of names2) if(score(n)>score(canon)) canon=n;
  const e=cls.get(canon); const flag=(!e||!PROPER.has(e.class))?1:0;
  for(const a of names2){ if(a===canon) continue; if(a.replace(/[\s·]/g,'')===canon.replace(/[\s·]/g,'')) continue;
    insA.run(a,canon,e?e.id||null:null,'全局','derived',0,flag); aliases++; } }
db.exec('COMMIT');
log('③ 别名归并: '+clusters+' 簇 / '+aliases+' 对');
// ⑤ 应用人工修正表（钉住：重跑 LLM 归类也不会丢）
try {
  const ovPath=new URL('./entity_overrides.json', import.meta.url);
  const ovs=JSON.parse(fs.readFileSync(ovPath,'utf8'));
  let ovN=0;
  for(const o of ovs){ const r=db.prepare('UPDATE kb_entity SET class=? WHERE name=? AND class<>?').run(o.class,o.name,o.class); ovN+=r.changes; }
  log('⑤ 人工修正表: 应用 '+ovN+' 处（共 '+ovs.length+' 条规则）');
} catch(e){ log('⑤ 人工修正表: 未应用（'+String(e.message).slice(0,60)+'）'); }
// ⑤.5 实体类闭集校验（2026-10-14 加：此前只校验关系，不校验实体类 → 类名漂到 147 种）
try {
  const bad=db.prepare("SELECT class, COUNT(*) c FROM kb_entity WHERE status NOT IN ('candidate','rejected') AND class<>'' GROUP BY class").all().filter(x=>!ENTITY_CLASSES.has(x.class));
  if(bad.length) log('⑤.5 实体类越界: '+bad.map(x=>x.class+'×'+x.c).join(' ')+'  ← 必须归回闭集');
  else log('⑤.5 实体类闭集校验: 通过（全部 ∈ 说明书类清单）');
} catch(e){ log('⑤.5 实体类校验失败: '+String(e.message).slice(0,60)); }

// ④ 汇总
const cnt=(t)=>db.prepare('SELECT COUNT(*) c FROM '+t).get().c;
log('④ 汇总: meta='+cnt('kb_meta')+' entity='+cnt('kb_entity')+' mention='+cnt('kb_mention')+' triple='+cnt('kb_triple_candidate')+' alias='+cnt('kb_alias'));
db.close();
