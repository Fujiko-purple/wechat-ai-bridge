#!/usr/bin/env node
// 检索原型 + 评测（35 题）
// 用法: node retrieval/retrieve.mjs --eval --repeat 3
//       node retrieval/retrieve.mjs --q "示例主题"   （单题调试）
import { spawnSync } from 'node:child_process';
import fs from 'node:fs'; import path from 'node:path';
const argv=process.argv.slice(2); const arg=(k,d)=>{const i=argv.indexOf(k);return i>=0?argv[i+1]:d;};
const ROOT=path.resolve(import.meta.dirname,'..');
const TMP=path.resolve(ROOT,'.dsh-tmp');
const DB=arg('--db', path.join(ROOT,'data/kb_v2.db'));
const SRC=arg('--src', path.join(ROOT,'data/bot.db'));
const QF=arg('--questions', path.join(TMP,'eval35.json'));
const ENVF=process.env.WAB_KB_SETTINGS; if(!ENVF) throw Error('Set WAB_KB_SETTINGS'); fs.mkdirSync(TMP,{recursive:true});
const CORE=path.join(ROOT,'retrieval/retrieve_core.mjs');
const repeat=parseInt(arg('--repeat','1'),10);
if(!fs.existsSync(DB)){ console.error('找不到库: '+DB+'（先跑 node tools/build_kb.mjs）'); process.exit(1); }
const single=(q)=>{
  const tmpQ=path.join(TMP,'_one.json'); fs.writeFileSync(tmpQ, JSON.stringify([{id:'Q',q,expect:'any'}]),'utf8');
  const r=spawnSync('node',[CORE],{encoding:'utf8',windowsHide:true,timeout:600000,
    env:{...process.env, ENVF, DB, SRC, QF:tmpQ, GROUP:''}});
  console.log(((r.stdout||'')+(r.stderr||'')).split(/\n/).filter(l=>l&&!/Experimental/.test(l)).join('\n'));
};
if(arg('--q')){ single(arg('--q')); process.exit(0); }
if(!fs.existsSync(QF)){ console.error('找不到题库: '+QF); process.exit(1); }
const results=[];
for(let i=1;i<=repeat;i++){
  const r=spawnSync('node',[CORE],{encoding:'utf8',windowsHide:true,timeout:600000,
    env:{...process.env, ENVF, DB, SRC, QF, GROUP:''}});
  const txt=((r.stdout||'')+(r.stderr||'')).split(/\n/).filter(l=>l&&!/ExperimentalWarning|trace-warnings/.test(l)).join('\n');
  const line=txt.split(/\n/).find(l=>l.startsWith('PASS='))||'';
  const inj=txt.split(/\n/).find(l=>l.includes('注入:'))||'';
  if(repeat>1) console.log('第 '+i+' 次: '+line);
  if(repeat===1) console.log(txt);
  const m=line.match(/PASS=(\d+)/); if(m) results.push(parseInt(m[1],10));
  if(i===repeat){ const s=results.slice().sort((a,b)=>a-b); const med=s[Math.floor(s.length/2)];
    console.log('\n'+repeat+' 次 PASS: '+results.join(' / ')+'  → 中位 '+med); console.log(inj.split('|')[0]); }
}
