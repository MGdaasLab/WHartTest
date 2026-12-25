import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';

const config = fs.readFileSync(
  path.resolve(import.meta.dirname, '../vite.config.ts'),
  'utf8',
);

// WHTEST-1428：dev 代理默认目标必须是本机控制面（README「开发模式」/ AGENTS.md 8080 口径）；
// 共享 QA 环境只允许通过 WHARTTEST_API_TARGET 显式覆盖，不得作为默认值写死。
test('vite dev proxy defaults to the local control plane, QA only via env override (WHTEST-1428)', () => {
  assert.match(
    config,
    /process\.env\.WHARTTEST_API_TARGET \|\| ['"]http:\/\/127\.0\.0\.1:8080['"]/,
  );
  // 覆盖通道仍在：/api 与 /mcp 两条代理都吃同一个 apiTarget。
  assert.match(config, /'\/api': \{\s*target: apiTarget,/);
  assert.match(config, /'\/mcp': \{\s*target: apiTarget,/);
  assert.doesNotMatch(config, /example-qa\.com/, '默认值不得指向共享 QA 环境');
});
