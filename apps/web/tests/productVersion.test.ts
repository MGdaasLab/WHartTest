/**
 * 「关于 WHartTest」弹窗与账户菜单徽章的产品版本（WHTEST-815）：版本不再写死在壳层里，
 * 而是壳层挂载后读服务端 `GET /api/health` 的 `version`（host/productVersion.ts，零依赖叶子）。
 *
 * 纯函数在 node 里直接驱动：服务端的 `3.0.0` 展示成 `V3.0.0`（与原写死文案一致）；已带 V / v 前缀的不重复加；
 * 首尾空白先裁掉；空串 / 非字符串 / 响应不是对象 / 缺字段（老服务端）都给占位符 `—`，不抛。
 * 接线只锁几条源码断言：AppShell 不再留写死的版本号，初始值是占位符，取数走 /api/health 并经 readProductVersion 归一，
 * 账户菜单的 version 与「关于」弹窗的两处都读同一个 state。
 */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import {
  PRODUCT_VERSION_PLACEHOLDER,
  formatProductVersion,
  readProductVersion,
} from '../src/host/productVersion.ts';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const webSrc = path.resolve(__dirname, '../src');

test('WHTEST-815: 服务端版本号展示成 V 前缀文案，已带前缀的不重复加', () => {
  assert.equal(formatProductVersion('3.0.0'), 'V3.0.0');
  assert.equal(formatProductVersion('3.1.4'), 'V3.1.4');
  assert.equal(formatProductVersion('V3.0.0'), 'V3.0.0');
  assert.equal(formatProductVersion('v3.0.0-beta.1'), 'v3.0.0-beta.1');
  assert.equal(formatProductVersion('  3.0.0  '), 'V3.0.0');
});

test('WHTEST-815: 读不到版本时给占位符，不抛', () => {
  assert.equal(PRODUCT_VERSION_PLACEHOLDER, '—');
  assert.equal(formatProductVersion(''), PRODUCT_VERSION_PLACEHOLDER);
  assert.equal(formatProductVersion('   '), PRODUCT_VERSION_PLACEHOLDER);
  assert.equal(formatProductVersion(undefined), PRODUCT_VERSION_PLACEHOLDER);
  assert.equal(formatProductVersion(null), PRODUCT_VERSION_PLACEHOLDER);
  assert.equal(formatProductVersion(3), PRODUCT_VERSION_PLACEHOLDER);
  assert.equal(formatProductVersion({ version: '3.0.0' }), PRODUCT_VERSION_PLACEHOLDER);
});

test('WHTEST-815: 从 /api/health 响应体里取 version，形状不对或老服务端缺字段都给占位符', () => {
  assert.equal(
    readProductVersion({ status: 'ok', version: '3.0.0', aiEngine: 'agentscope' }),
    'V3.0.0',
  );
  assert.equal(readProductVersion({ version: '3.2.1' }), 'V3.2.1');
  assert.equal(readProductVersion({ status: 'ok' }), PRODUCT_VERSION_PLACEHOLDER);
  assert.equal(readProductVersion({ version: null }), PRODUCT_VERSION_PLACEHOLDER);
  assert.equal(readProductVersion({ version: 3 }), PRODUCT_VERSION_PLACEHOLDER);
  assert.equal(readProductVersion(null), PRODUCT_VERSION_PLACEHOLDER);
  assert.equal(readProductVersion(undefined), PRODUCT_VERSION_PLACEHOLDER);
  assert.equal(readProductVersion('3.0.0'), PRODUCT_VERSION_PLACEHOLDER);
  assert.equal(readProductVersion(['3.0.0']), PRODUCT_VERSION_PLACEHOLDER);
});

test('WHTEST-815: AppShell 不再写死版本号，账户菜单徽章与「关于」弹窗都读服务端返回的版本', () => {
  const shell = fs.readFileSync(path.join(webSrc, 'host/AppShell.tsx'), 'utf8');
  assert.doesNotMatch(shell, /['"]V3\.0\.0['"]/);
  assert.doesNotMatch(shell, /const\s+productVersion\s*=\s*['"]/);
  assert.match(shell, /import\s*\{[^}]*readProductVersion[^}]*\}\s*from\s*["']\.\/productVersion["']/);
  assert.match(
    shell,
    /const\s+\[productVersion,\s*setProductVersion\]\s*=\s*useState\(\s*PRODUCT_VERSION_PLACEHOLDER,?\s*\)/,
  );
  assert.match(shell, /apiRequest<unknown>\(["']\/api\/health["']/);
  assert.match(shell, /setProductVersion\(readProductVersion\(health\)\)/);
  // 两处展示都读同一个 state：账户菜单的 version 属性与「关于」弹窗的徽章 / 版本行。
  assert.match(shell, /version=\{productVersion\}/);
  assert.match(shell, /<span className="um-role-badge">\{productVersion\}<\/span>/);
  assert.match(shell, /<dd className="um-dialog-mono">\{productVersion\}<\/dd>/);
});
