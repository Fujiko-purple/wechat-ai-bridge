// 阶段 1：建表 + 确定性信封（不调 LLM）
// 用法：node tools/stage1_schema.mjs  （或 SRC=/DB= 环境变量 / 位置参数）
import { DatabaseSync } from 'node:sqlite';
import fs from 'node:fs';
const SRC=process.argv[2]||process.env.SRC, DST=process.argv[3]||process.env.DB;
if(!SRC||!DST){ console.error('缺少源库或目标库'); process.exit(2); }
if(fs.existsSync(DST)) throw Error('Output already exists');
const src=new DatabaseSync(SRC,{readOnly:true});
const db=new DatabaseSync(DST);
db.exec([
  'CREATE TABLE kb_meta(id INTEGER PRIMARY KEY, class TEXT, label TEXT, work TEXT, domain TEXT, summary TEXT,',
  '  env_json TEXT, visibility TEXT DEFAULT \'private\', visible_groups TEXT, deny_groups TEXT,',
  '  owner_group TEXT, evidence TEXT, source_layer TEXT DEFAULT \'source\', stamp TEXT, updated_at INTEGER,',
  '  content_raw TEXT, content_clean TEXT, dirty INTEGER DEFAULT 0, edited INTEGER DEFAULT 0);',
  'CREATE TABLE kb_entity(id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, class TEXT, work TEXT NOT NULL DEFAULT \'\',',
  '  aliases TEXT, visibility TEXT DEFAULT \'public\', owner_group TEXT, first_seen_entry INTEGER, stamp TEXT,',
  '  mention_count INTEGER DEFAULT 0, mention_entries INTEGER DEFAULT 0, proper INTEGER DEFAULT 1,',
  '  status TEXT DEFAULT \'candidate\',',
  '  UNIQUE(name, work));',
  'CREATE TABLE kb_mention(entry_id INTEGER, entity_id INTEGER, n INTEGER DEFAULT 1, PRIMARY KEY(entry_id, entity_id));',
  'CREATE TABLE kb_alias(id INTEGER PRIMARY KEY AUTOINCREMENT, alias TEXT NOT NULL, canonical TEXT NOT NULL,',
  '  entity_id INTEGER, scope_kind TEXT DEFAULT \'全局\', scope_value TEXT, origin_kind TEXT, origin_note TEXT, evidence TEXT,',
  '  reviewed INTEGER DEFAULT 0, needs_review INTEGER DEFAULT 0, UNIQUE(alias, canonical, scope_kind, scope_value));',
  'CREATE TABLE kb_alias_candidate(id INTEGER PRIMARY KEY AUTOINCREMENT, alias TEXT NOT NULL, canonical TEXT NOT NULL,',
  '  entity_id INTEGER, scope_kind TEXT, scope_value TEXT, source TEXT, evidence TEXT, confidence TEXT DEFAULT \'mid\',',
  '  status TEXT DEFAULT \'candidate\', reason TEXT, UNIQUE(alias, canonical, scope_kind, scope_value));',
  'CREATE TABLE kb_triple_candidate(id INTEGER PRIMARY KEY AUTOINCREMENT, s TEXT, r TEXT, o TEXT, s_entity INTEGER, o_entity INTEGER,',
  '  entry_id INTEGER, evidence TEXT, status TEXT DEFAULT \'candidate\', reason TEXT, rule_check TEXT, stamp TEXT,',
  '  UNIQUE(s,r,o,entry_id));',
  'CREATE TABLE kb_change_log(id INTEGER PRIMARY KEY AUTOINCREMENT, at INTEGER, actor TEXT, action TEXT, target TEXT, before TEXT, after TEXT,',
  '  tbl TEXT, row_id INTEGER, field TEXT, why TEXT, src TEXT);',
  'CREATE INDEX idx_meta_vis ON kb_meta(visibility, owner_group);',
  'CREATE INDEX idx_meta_domain ON kb_meta(domain, class);',
  'CREATE INDEX idx_entity_name ON kb_entity(name);',
  'CREATE INDEX idx_mention_entity ON kb_mention(entity_id);',
  'CREATE INDEX idx_triple_status ON kb_triple_candidate(status);',
  'CREATE INDEX idx_alias_alias ON kb_alias(alias);'
].join('\n'));
const DOMAIN={'云帆纪行':'群友原创','群友作品':'群友原创','群里的梗':'群内文化','大事记':'群内文化','群成员动态':'群内文化','话题':'群内文化','群友补充':'群内文化','群成员':'群内文化','玩法':'群内文化','KPL资料':'世界知识','抽象文化':'世界知识','游戏黑话':'世界知识','番剧':'世界知识','王者英雄':'世界知识','其他游戏':'世界知识'};
const TYPE=[[/^《.*》·\s*总览$/,'作品'],[/第\s*\d+\s*章|第[一二三四五六七八九十]+章|片段/,'章节剧情'],[/伏笔/,'伏笔'],[/人物/,'人物'],[/设定|地理|世界观|体系|势力/,'设定'],[/战队/,'战队'],[/选手|队员/,'选手'],[/黑称|外号/,'黑称外号'],[/名场面|梗/,'名场面梗'],[/英雄/,'英雄'],[/术语|黑话/,'术语'],[/番剧|动画/,'番剧'],[/话题/,'话题'],[/成员动态|画像/,'成员'],[/大事记|事件/,'事件']];
const WORK_RE=/云帆纪行|蓝星遥|林舟远/;
const EVID=/(出处|来源)[：:]\s*([^\n，。；]{4,60})/;
const rows=src.prepare('SELECT id,group_id,category,title,tags,content FROM knowledge ORDER BY id').all();
const ins=db.prepare('INSERT OR REPLACE INTO kb_meta(id,class,label,work,domain,summary,visibility,owner_group,evidence,source_layer,stamp,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)');
let n=0,evid=0,pub=0,priv=0; const now=Math.floor(Date.now()/1000);
db.exec('BEGIN');
for(const r of rows){
  const cat=String(r.category||'').trim(), domain=DOMAIN[cat]||'';
  const text=[r.title,r.tags,String(r.content||'').slice(0,1200)].join(' ');
  const work=WORK_RE.test(text)?'云帆纪行':(cat==='KPL资料'?'KPL':'');
  let cls=''; for(const [re,t] of TYPE){ if(re.test(String(r.title||''))){ cls=t; break; } }
  if(!cls) for(const [re,t] of TYPE){ if(re.test(String(r.tags||''))){ cls=t; break; } }
  if(!cls) for(const [re,t] of TYPE){ if(re.test(text)){ cls=t; break; } }
  const m=EVID.exec(String(r.content||''));
  const evidence=m?('entry:'+r.id+'#「'+m[2].slice(0,40)+'」'):''; if(evidence)evid++;
  const gid=String(r.group_id||'').trim(); const isGlobal=(domain==='世界知识');
  const vis=isGlobal?'public':'private'; if(isGlobal)pub++; else priv++;
  ins.run(r.id,cls,String(r.title||''),work,domain,'',vis,gid||null,evidence,'source','v2-deterministic',now); n++;
}
db.exec('COMMIT');
console.log('kb_meta 已铺 '+n+' 条');
console.log('  域: '+JSON.stringify(db.prepare('SELECT domain,COUNT(*) c FROM kb_meta GROUP BY domain').all().map(x=>x.domain+'='+x.c).join(' ')));
console.log('  作品: '+JSON.stringify(db.prepare("SELECT work,COUNT(*) c FROM kb_meta WHERE work<>'' GROUP BY work").all().map(x=>x.work+'='+x.c).join(' ')));
console.log('  证据(正则): '+evid+' | 可见范围 public='+pub+' private='+priv);
console.log('  表: '+db.prepare("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name").all().map(x=>x.name).join(', '));
db.close(); src.close();
