import assert from 'node:assert/strict';
import fs from 'node:fs';
import { registerHooks } from 'node:module';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath, pathToFileURL } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));

// 与 voiceHostBugs.test.ts 同一先例：浏览器源码用无扩展名相对 import（lib/api → router）。
// 静态 import 在 registerHooks 生效前就完成解析，所以依赖 lib/api 的模块必须在钩子注册后动态 import。
// 另：隔离 worktree 只软链了根 node_modules（apps/web/node_modules 不存在），bare 'react' 指到
// 共享 .pnpm store 里的真实 react——只是测试环境解析垫片，不增删任何依赖目录。
function resolveSharedReact(): string | null {
  const pnpmDir = path.resolve(__dirname, '../../../node_modules/.pnpm');
  try {
    const entry = fs.readdirSync(pnpmDir).find((n) => /^react@\d/.test(n));
    if (!entry) return null;
    return pathToFileURL(path.join(pnpmDir, entry, 'node_modules', 'react', 'index.js')).href;
  } catch {
    return null;
  }
}

registerHooks({
  resolve(specifier, context, nextResolve) {
    if (specifier === 'react') {
      const url = resolveSharedReact();
      if (url) return { url, shortCircuit: true };
    }
    if (
      (specifier.startsWith('./') || specifier.startsWith('../')) &&
      !/\.(ts|tsx|js|jsx|mjs|cjs|css|json)$/.test(specifier) &&
      context.parentURL?.startsWith('file://')
    ) {
      const parentDir = path.dirname(fileURLToPath(context.parentURL));
      const candidateTs = path.resolve(parentDir, `${specifier}.ts`);
      if (fs.existsSync(candidateTs)) {
        return { url: pathToFileURL(candidateTs).href, shortCircuit: true };
      }
    }
    return nextResolve(specifier, context);
  },
});

const { ApiError } = await import('../src/lib/api.ts');

const { describeSopError } = await import('../src/pages/settings/panes/sops/WorkflowSops.api.ts');

// WHTEST-976：service.py 会抛出的三个 invalid_* 码必须双语映射，
// en 界面不得回落 err.message 回显中文服务端文案。
test('describeSopError maps the three missing invalid_* codes bilingually (WHTEST-976)', () => {
  const cases: Array<[string, RegExp, RegExp]> = [
    ['invalid_step_description', /目标与产出说明不能为空/, /goal & output description cannot be empty/i],
    ['invalid_step_tool_access', /仅支持 none \/ readonly \/ full/, /only none \/ readonly \/ full/i],
    ['invalid_sop_payload', /请求体必须为 JSON 对象/, /Request body must be a JSON object/i],
  ];
  for (const [code, zh, en] of cases) {
    // 服务端 message 只有中文：命中映射时两种语言都必须走词典而不是 err.message。
    const err = new ApiError('服务端中文文案', 400, {}, code);
    assert.match(describeSopError(err, 'zh'), zh, code + ' zh');
    const enText = describeSopError(err, 'en');
    assert.match(enText, en, code + ' en');
    assert.ok(!/[\u4e00-\u9fff]/.test(enText), code + ' en copy must not contain Chinese');
  }
});

// WHTEST-1617：步骤名称重复（duplicate_step_subject）必须双语映射，en 界面不得回显中文服务端文案。
test('describeSopError maps duplicate_step_subject bilingually (WHTEST-1617)', () => {
  const err = new ApiError('步骤名称重复', 400, {}, 'duplicate_step_subject');
  assert.match(describeSopError(err, 'zh'), /步骤名称重复/);
  const enText = describeSopError(err, 'en');
  assert.match(enText, /Step titles must be unique/i);
  assert.ok(!/[\u4e00-\u9fff]/.test(enText), 'en copy must not contain Chinese');
});

test('describeSopError keeps existing mappings and fallbacks intact', () => {
  const dup = new ApiError('步骤标识重复', 400, {}, 'duplicate_step_id');
  assert.equal(describeSopError(dup, 'en'), 'Step IDs must be unique within a workflow SOP');
  const forbidden = new ApiError('HTTP 403', 403, {});
  assert.match(describeSopError(forbidden, 'en'), /ai\.model\.manage/);
  const unknown = new ApiError('server text', 400, {}, 'brand_new_code');
  assert.equal(describeSopError(unknown, 'en'), 'server text');
  assert.equal(describeSopError(null, 'en'), 'Request failed. Check your network or server status');
});