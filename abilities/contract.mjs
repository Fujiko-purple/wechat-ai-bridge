// 工具接口契约（唯一协议）—— 所有给 AI 调用的工具都必须长这样
// 设计来源：旧项目 features/contract.py + registry.py；本文件只定协议，不含任何业务实现。

export const EFFECTS = ['read', 'write'];   // write = 会改库，必须走候选态 + 留痕
export const SCOPES = ['public', 'groups', 'private'];

/** 定义一个工具（唯一入口） */
export function defineTool(def) {
  const err = validateTool(def);
  if (err) throw new Error('工具契约不合规: ' + err);
  return Object.freeze({
    name: def.name,
    description: def.description,
    parameters: def.parameters,
    effect: def.effect,
    scopes: def.scopes || ['groups'],
    maxPerTurn: def.maxPerTurn || 1,        // 同一轮最多调用几次（防死循环）
    timeoutMs: def.timeoutMs || 15000,
    run: def.run,
  });
}

/** 契约校验：返回错误信息，合规返回 null */
export function validateTool(d) {
  if (!d || typeof d !== 'object') return '不是对象';
  if (!/^[a-z][a-z0-9_]{2,30}$/.test(String(d.name || ''))) return 'name 必须是 snake_case（3-31 字符）';
  if (!d.description || String(d.description).length < 4) return 'description 太短';
  if (!d.parameters || d.parameters.type !== 'object') return 'parameters 必须是 JSON Schema object';
  if (!EFFECTS.includes(d.effect)) return 'effect 必须是 ' + EFFECTS.join('|');
  if (d.scopes && !d.scopes.every(s => SCOPES.includes(s))) return 'scopes 含非法值';
  if (typeof d.run !== 'function') return 'run 必须是函数';
  return null;
}

/** 转成 LLM function calling 的 schema（注册表统一暴露给模型） */
export function toLLMSchema(t) {
  return { type: 'function', function: { name: t.name, description: t.description, parameters: t.parameters } };
}
