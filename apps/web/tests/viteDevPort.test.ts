/**
 * 回归（J1dwnddMQz7fNZ6c）：WHARTTEST_DEV_PORT 传非法值时曾静默回落 vite 内置默认 5173，
 * 而非项目默认 5174。修复后：非法值必须回落 5174 并显式告警，合法值原样生效。
 */
import assert from 'node:assert/strict';
import test from 'node:test';
import { DEFAULT_DEV_PORT, resolveDevPort } from '../vite.devPort.ts';

test('合法端口原样生效', () => {
  assert.equal(resolveDevPort('3000'), 3000);
  assert.equal(resolveDevPort('5174'), 5174);
  assert.equal(resolveDevPort('65535'), 65535);
});

test('未设置或空白回落项目默认 5174', () => {
  assert.equal(DEFAULT_DEV_PORT, 5174);
  assert.equal(resolveDevPort(undefined), 5174);
  assert.equal(resolveDevPort(''), 5174);
  assert.equal(resolveDevPort('   '), 5174);
});

test('非法值回落默认 5174 且逐条告警，不静默落到 vite 默认 5173', (t) => {
  const warn = t.mock.method(console, 'warn', () => {});
  const bad = ['abc', '0', '-1', '65536', '5174.5'];
  for (const value of bad) assert.equal(resolveDevPort(value), 5174, value);
  assert.equal(warn.mock.callCount(), bad.length);
  assert.ok(String(warn.mock.calls[0].arguments[0]).includes('WHARTTEST_DEV_PORT'));
});
