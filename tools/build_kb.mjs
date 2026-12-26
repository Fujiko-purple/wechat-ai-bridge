import { spawnSync } from 'node:child_process';
import fs from 'node:fs';
import path from 'node:path';
const argv=process.argv.slice(2);
const arg=(k,d)=>{const i=argv.indexOf(k);return i>=0?argv[i+1]:d;};
const ROOT=path.resolve(import.meta.dirname,'..');
const V3_ROOT=path.resolve(import.meta.dirname,'..');
const SRC=path.resolve(ROOT, arg('--src','data/bot.db'));
const OUT=path.resolve(ROOT, arg('--out','data/kb_v2.db'));
const SKIP_LLM=argv.includes('--skip-llm');
const TMP=path.resolve(ROOT,'.dsh-tmp'); fs.mkdirSync(TMP,{recursive:true});
const LOGF=path.join(TMP,'build_kb.log');
const CACHE_DIR=path.resolve(ROOT, arg('--cache','data/llm_cache'));
// 说明书已随 docs/知识架构 移除（2026-11-24）；缓存指纹固定用这一串，改 schema 时手动改版本
const SPEC_VERSION='kb-schema-v2';
fs.mkdirSync(CACHE_DIR,{recursive:true});
const ENVF=process.env.WAB_KB_SETTINGS || '';
if(!fs.existsSync(SRC) || SRC === OUT || fs.existsSync(OUT)) throw Error('Use an existing source and a fresh, distinct output.');
if(!SKIP_LLM && (!ENVF || !fs.existsSync(ENVF))) throw Error('Set WAB_KB_SETTINGS or pass --skip-llm');
const run=(name, script, extraEnv={})=>{
  console.log('\n===== '+name+' =====');
  const r=spawnSync('node',[path.join(V3_ROOT,'tools',script)],{
    encoding:'utf8', windowsHide:true, timeout:30*60*1000,
    env:{...process.env, DB:OUT, SRC, LOGF, ENVF, LIMIT:'0', CACHE_DIR, SPEC_VERSION, ...extraEnv}});
  const out=((r.stdout||'')+(r.stderr||'')).split(/\n/).filter(l=>l&&!/ExperimentalWarning|trace-warnings/.test(l));
  out.slice(-6).forEach(l=>console.log('  '+l));
  if(r.status!==0){ console.error('  ✗ 失败，退出码 '+r.status+'（详见 '+LOGF+'）'); process.exit(1); }
  return r.status;
};
console.log('源库: '+SRC);
console.log('LLM 缓存: '+CACHE_DIR+'（指纹=模型+说明书'+SPEC_VERSION+'+提示词；改任一项自动换目录，不会误用旧结果）');
console.log('目标: '+OUT);
run('阶段1 建表 + 确定性信封', 'stage1_schema.mjs');
if(!SKIP_LLM){
  run('阶段2 LLM 信封（域/类/实体/摘要）', 'stage2_envelope.mjs');
  run('阶段3 实体独立归类', 'stage3_entity_typing.mjs');
} else console.log('\n(已跳过阶段2/3：--skip-llm)');
run('阶段4 mention + 关系校验 + 别名归并', 'stage4_graph.mjs');
run('阶段5 消息层（群聊入库）', 'stage5_utterance.mjs');
if(!SKIP_LLM) run('阶段6 成员画像（LLM 档案）', 'stage6_profile.mjs');
run('阶段7 清洗层（原文/检索分离 + 留痕）', 'stage7_clean.mjs');
run('阶段8 消息层实体抽取（规则层）', 'stage8_utterance_entity.mjs');
console.log('\n完成。检索与评测：');
console.log('  node retrieval/retrieve.mjs --eval --repeat 3');
