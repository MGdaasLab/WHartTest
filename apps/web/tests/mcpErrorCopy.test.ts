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

const { describeMcpError } = await import('../src/pages/settings/panes/mcp/McpServers.api.ts');

const mcpDir = path.resolve(__dirname, '../src/pages/settings/panes/mcp');

// WHTEST-974：403 / 401 与其余静态回落文案必须走 zh/en 词典，英文界面不再中英混杂。
test('describeMcpError 403/401 and fallbacks are bilingual (WHTEST-974)', () => {
  const e403 = new ApiError('HTTP 403', 403, {});
  assert.equal(describeMcpError(e403, 'zh'), '没有权限执行该操作');
  assert.equal(describeMcpError(e403, 'en'), 'You do not have permission to perform this action');
  // 服务端动态 message 仍原样附注（zh 全角括号 / en 半角括号）。
  const e403d = new ApiError('node_policy_denied', 403, {});
  assert.equal(describeMcpError(e403d, 'zh'), '没有权限执行该操作（node_policy_denied）');
  assert.equal(describeMcpError(e403d, 'en'), 'You do not have permission to perform this action (node_policy_denied)');
  const e401 = new ApiError('HTTP 401', 401, {});
  assert.equal(describeMcpError(e401, 'zh'), '登录状态已失效，请重新登录后再试');
  assert.equal(describeMcpError(e401, 'en'), 'Your session has expired. Sign in again and retry');
  assert.equal(describeMcpError(new ApiError('', 409, {}), 'en'), 'The current state does not allow this action');
  assert.equal(describeMcpError(new ApiError('HTTP 500', 500, {}), 'zh'), '服务端异常（500），请稍后重试');
  assert.equal(describeMcpError(new ApiError('HTTP 500', 500, {}), 'en'), 'Server error (500). Try again later');
  assert.equal(describeMcpError(new ApiError('', 400, {}), 'en'), 'Request failed (400)');
  assert.equal(describeMcpError(null, 'zh'), '请求失败，请检查网络后重试');
  assert.equal(describeMcpError(null, 'en'), 'Request failed. Check your network and retry');
  // 既有双语映射不降级。
  assert.equal(describeMcpError(new ApiError('HTTP 404', 404, {}), 'en'), 'MCP server not found or already removed');
  assert.match(describeMcpError(new ApiError('x', 403, {}, 'public_item_forbidden'), 'en'), /Only administrators/);
});

test('external MCP empty states render from a symmetric zh/en dictionary (WHTEST-974)', () => {
  const panel = fs.readFileSync(path.join(mcpDir, 'McpServers.ExternalPanel.tsx'), 'utf8');
  const dictMatch = panel.match(/export const MCP_EXTERNAL_EMPTY_COPY = \{([\s\S]*?)\} satisfies Record<Language,/);
  assert.ok(dictMatch, 'MCP_EXTERNAL_EMPTY_COPY dictionary must exist');
  const dict = dictMatch[1];
  const enStart = dict.indexOf('en: {');
  assert.ok(enStart > 0, 'dictionary must carry an en block');
  const zhBlock = dict.slice(0, enStart);
  const enBlock = dict.slice(enStart);
  for (const key of ['noMatchTitle', 'noMatchDesc', 'noMatchAction', 'emptyTitle', 'emptyDesc', 'emptyAction']) {
    assert.ok(zhBlock.includes(key + ':'), 'zh missing ' + key);
    assert.ok(enBlock.includes(key + ':'), 'en missing ' + key);
  }
  assert.ok(!/[\u4e00-\u9fff]/.test(enBlock), 'en block must not contain Chinese');
  // 两态空态（无匹配 / 未接入）都消费词典，不再硬编码中文。
  assert.match(panel, /const emptyCopy = MCP_EXTERNAL_EMPTY_COPY\[language\];/);
  assert.match(panel, /title=\{emptyCopy\.noMatchTitle\}/);
  assert.match(panel, /\{emptyCopy\.noMatchAction\}/);
  assert.match(panel, /title=\{emptyCopy\.emptyTitle\}/);
  assert.match(panel, /desc=\{emptyCopy\.emptyDesc\}/);
  assert.match(panel, /\{emptyCopy\.emptyAction\}/);
  assert.doesNotMatch(panel, /title="还没有接入外部 MCP 服务"|title="没有匹配的服务"/);
});