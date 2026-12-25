/**
 * 登录页「账号密码登录 / 企业统一身份」双页签的错误提示归属（WHTEST-1214）。
 *
 * 原缺陷：两个面板共用一份组件级 error，切页签不清——账号页签提交失败后切到「企业统一身份」，
 * 上一页签的错误条原样出现在 SSO 面板里（反向同理）。页签与错误提示现在由零依赖叶子
 * LoginPage.tabs.ts 的状态机管理：这里直接驱动它复现缺陷路径，再用文本守卫锁住组件接线。
 */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import {
  errorForTab,
  LOGIN_PANEL_INITIAL,
  loginPanelReducer,
  type LoginPanelAction,
  type LoginPanelState,
  type LoginTab,
} from '../src/pages/LoginPage.tabs.ts';

const webSrc = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../src');

/** 两个面板此刻各自渲染的错误提示（null = 不渲染）。 */
const visible = (state: LoginPanelState): Record<LoginTab, string | null> => ({
  account: errorForTab(state.error, 'account'),
  sso: errorForTab(state.error, 'sso'),
});

const run = (state: LoginPanelState, ...actions: LoginPanelAction[]): LoginPanelState =>
  actions.reduce(loginPanelReducer, state);

test('WHTEST-1214：账号页签提交失败后切到企业统一身份，SSO 面板不再残留账号页签的错误条', () => {
  const failed = run(
    LOGIN_PANEL_INITIAL,
    { type: 'submit' },
    { type: 'fail', tab: 'account', message: '邮箱或密码错误' },
  );
  assert.deepEqual(visible(failed), { account: '邮箱或密码错误', sso: null });

  const switched = run(failed, { type: 'switch-tab', tab: 'sso' });
  assert.equal(switched.tab, 'sso');
  assert.deepEqual(visible(switched), { account: null, sso: null });
});

test('反向同理：SSO 失败后切回账号页签不残留；回到原页签也不会再见上一次的提示', () => {
  const failed = run(
    LOGIN_PANEL_INITIAL,
    { type: 'switch-tab', tab: 'sso' },
    { type: 'submit' },
    { type: 'fail', tab: 'sso', message: '企业身份提供方不可用' },
  );
  assert.deepEqual(visible(failed), { account: null, sso: '企业身份提供方不可用' });

  const backToAccount = run(failed, { type: 'switch-tab', tab: 'account' });
  assert.deepEqual(visible(backToAccount), { account: null, sso: null });

  const backToSso = run(backToAccount, { type: 'switch-tab', tab: 'sso' });
  assert.deepEqual(visible(backToSso), { account: null, sso: null });
});

test('请求在途时已切走：迟到的失败落回原页签名下，不串进当前面板，回到原页签时已清', () => {
  // 账号页签提交 → 等待响应时切到 SSO → 账号请求这才失败
  const lateAccountFailure = run(
    LOGIN_PANEL_INITIAL,
    { type: 'submit' },
    { type: 'switch-tab', tab: 'sso' },
    { type: 'fail', tab: 'account', message: '登录失败，请重试' },
  );
  assert.equal(lateAccountFailure.tab, 'sso');
  assert.deepEqual(visible(lateAccountFailure), { account: '登录失败，请重试', sso: null });
  assert.deepEqual(visible(run(lateAccountFailure, { type: 'switch-tab', tab: 'account' })), {
    account: null,
    sso: null,
  });

  // 反向：SSO 在途时切回账号页签，SSO 的迟到失败不出现在账号面板
  const lateSsoFailure = run(
    LOGIN_PANEL_INITIAL,
    { type: 'switch-tab', tab: 'sso' },
    { type: 'submit' },
    { type: 'switch-tab', tab: 'account' },
    { type: 'fail', tab: 'sso', message: '跳转企业身份提供方失败' },
  );
  assert.equal(lateSsoFailure.tab, 'account');
  assert.deepEqual(visible(lateSsoFailure), { account: null, sso: '跳转企业身份提供方失败' });
});

test('同一页签再次提交先清掉上一次的提示；无事可做时返回同一份状态，不多触发一次渲染', () => {
  const failed = run(LOGIN_PANEL_INITIAL, { type: 'fail', tab: 'account', message: '上一次的失败' });
  const resubmitted = run(failed, { type: 'submit' });
  assert.deepEqual(visible(resubmitted), { account: null, sso: null });
  assert.equal(resubmitted.tab, 'account', '提交不改变当前页签');

  assert.equal(run(LOGIN_PANEL_INITIAL, { type: 'submit' }), LOGIN_PANEL_INITIAL);
  assert.equal(run(LOGIN_PANEL_INITIAL, { type: 'switch-tab', tab: 'account' }), LOGIN_PANEL_INITIAL);
  const onSso = run(LOGIN_PANEL_INITIAL, { type: 'switch-tab', tab: 'sso' });
  assert.equal(run(onSso, { type: 'switch-tab', tab: 'sso' }), onSso);
});

test('接线守卫：LoginPage.tsx 已移除内置企业统一身份双页签，改为预留 login.provider 插件槽位', () => {
  const src = fs.readFileSync(path.join(webSrc, 'pages/LoginPage.tsx'), 'utf8');
  assert.doesNotMatch(src, /id="loginTabSso"|id="loginPanelSso"|ssoLogin\(/);
  assert.match(src, /<Slot id="login\.provider"/);
  assert.match(src, /\{error(?:\s*&&\s*!horizontal)? \? \(\s*<div className="login-error" role="alert">\s*\{error\}/);
});
