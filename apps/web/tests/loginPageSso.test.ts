/**
 * 登录不再要求 MFA（WHTEST-2155）：SSO 登录与密码登录都是一步建会话。
 *
 * 原实现：账号开了 MFA 时走两步校验（第一步只回「需要动态码」、不发会话，页面收集动态码后
 * 带码再提交一次）。现在登录页不再有 MFA 输入步骤：ssoLogin 只收 provider、请求体不带动态码；
 * 服务端未返回会话时一律 fail-closed 抛 ApiError 且绝不写会话（契约里的 mfaRequired 只作兜底）。
 * 宿主层没有可单测的纯函数，这里用文本守卫锁住接线：
 * - provider：ssoLogin / login 都无动态码参数、请求体不带 mfaCode、URL 不带查询串；没会话不落盘；
 * - 页面：只调 ssoLogin，不自己发请求、不自己落盘会话，也不再有任何 MFA 输入与文案。
 */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const webSrc = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../src');
const read = (rel: string): string => fs.readFileSync(path.join(webSrc, rel), 'utf8');

const provider = read('host/AuthProvider.tsx');
const page = read('pages/LoginPage.tsx');

/** AuthProvider 里 ssoLogin 的实现段（从 useCallback 到下一个 logout）。 */
const ssoLoginImpl = provider.slice(
  provider.indexOf('const ssoLogin = useCallback('),
  provider.indexOf('const logout = useCallback('),
);

test('provider：登录不再要求 MFA——login / ssoLogin 无动态码参数，请求体与 URL 都不带码', () => {
  assert.match(provider, /login: \(email: string, password: string, rememberMe\?: boolean\) => Promise<LoginResult>;/);
  assert.match(provider, /ssoLogin: \(provider: string\) => Promise<void>;/);
  assert.ok(ssoLoginImpl.length > 0, '找不到 AuthProvider 的 ssoLogin 实现');
  assert.ok(ssoLoginImpl.includes('async (provider: string): Promise<void> => {'));
  assert.ok(ssoLoginImpl.includes('/api/v1/auth/sso/${encodeURIComponent(provider)}/login'));
  const loginImpl = provider.slice(
    provider.indexOf('const login = useCallback('),
    provider.indexOf('const ssoLogin = useCallback('),
  );
  assert.ok(loginImpl.length > 0, '找不到 AuthProvider 的 login 实现');
  assert.doesNotMatch(loginImpl, /mfaCode|mfa_code/);
  assert.doesNotMatch(ssoLoginImpl, /mfaCode|mfa_code/);
  // 登录地址不带查询串（动态码已随登录链路一并移除）。
  assert.doesNotMatch(provider, /auth\/sso\/[^'"\s]*\?/);
});

test('provider：未拿到会话一律 fail-closed 不写会话（mfaRequired 只作契约兜底），拿到会话才落盘', () => {
  const noSession = ssoLoginImpl.indexOf('if (!data.session) {');
  const challenged = ssoLoginImpl.indexOf('if (data.mfaRequired) {');
  const reallyFailed = ssoLoginImpl.indexOf("'sso_no_session'");
  const persisted = ssoLoginImpl.indexOf('persistSession(data.session, true)');
  assert.ok(noSession >= 0 && challenged > noSession, '兜底分支必须在「没有会话」的判定之内');
  assert.ok(reallyFailed > challenged, '先认兜底分支，再判真正的失败');
  assert.ok(ssoLoginImpl.slice(challenged, reallyFailed).includes('throw new ApiError('), '失败以 ApiError 抛出');
  assert.ok(persisted > noSession && persisted > reallyFailed, '只有拿到会话才落盘');
  assert.equal(ssoLoginImpl.split('persistSession(').length - 1, 1, 'ssoLogin 只在一处写会话');
});

test('页面：登录页不再有内置 SSO / MFA 入口，只预留 login.provider 插件槽位，且不自己发请求或落盘会话', () => {
  assert.doesNotMatch(page, /\b(saveStoredSession|apiRequest|refreshSession|ssoLogin)\b/);
  assert.ok(page.includes('<Slot id="login.provider" contextData={{ placement: \'login-card\' }} />'));
  // WHTEST-2155：登录页不再收集 / 展示 MFA 动态码——输入组件、状态与中英文案一并移除。
  assert.doesNotMatch(page, /mfa/i);
});
