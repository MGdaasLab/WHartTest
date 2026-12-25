/**
 * 版本详情里「版本 × 仓库」Webhook（页在 pages/project/versions/）：纯规则在零依赖的 VersionsPage.hookRules.ts，
 * 由 node --test 直接驱动；接线（组件在哪个文件、调哪个接口、弹窗与详情平级渲染）用读源码断言锁住。
 *
 * 锁的三件事（简报 MR5）：
 * - 进行中才有按钮：canManageVersionHook 只对「有 project.version.manage 且版本进行中」为真——锁定 / 发布 / 归档
 *   一律不出按钮（后端对它们也一律 409）；
 * - 开关调对接口：同一个路径（`/versions/{id}/hooks/{repo_id}`，两段都 URL 编码）上 POST 开 / 重新生成、DELETE 关闭，
 *   shared/api.ts 的两个函数用的就是这两个方法与这个路径；
 * - 一次性令牌只在开 / 重生成之后显示：HookPanel 打开时没有令牌（关掉再开就没有了，库里只有哈希），
 *   开启 / 重新生成成功才带上新令牌，重新生成发出前先收起旧令牌，关闭即清。
 */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import {
  VERSION_HOOK_METHOD,
  canManageVersionHook,
  hookAddress,
  hookPanelClosed,
  hookPanelEnabled,
  hookPanelFrom,
  hookPanelOn,
  hookPanelRegenerating,
  versionHookPath,
} from '../src/pages/project/versions/VersionsPage.hookRules.ts';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const read = (rel: string): string => fs.readFileSync(path.join(HERE, '..', 'src', ...rel.split('/')), 'utf8');

/* ---------- 进行中才有按钮 ---------- */

test('the Webhook button is offered only for active versions and only with project.version.manage', () => {
  assert.equal(canManageVersionHook(true, 'active'), true);
  for (const status of ['locked', 'released', 'archived'] as const) {
    assert.equal(canManageVersionHook(true, status), false, status);
  }
  assert.equal(canManageVersionHook(false, 'active'), false, '只读用户没有这个按钮');
});

test('the detail dialog asks the rule with the live version status and opens the sibling dialog from the row', () => {
  const dialogs = read('pages/project/versions/VersionsPage.dialogs.tsx');
  assert.match(dialogs, /canManageVersionHook\(canVersion, version\.status\)/);
  assert.match(dialogs, /onHook\(version, anchor\)/);
  // 详情弹窗本身不是 Webhook 弹窗的容器：页面把两者平级渲染（原生 <dialog> 不能套在 inert 的祖先下）。
  const page = read('pages/project/versions/VersionsPage.tsx');
  const detail = page.indexOf('<VersionDetailDialog');
  const hook = page.indexOf('<VersionHookDialog');
  assert.ok(detail >= 0 && hook > detail, 'VersionHookDialog 必须与详情弹窗平级、排在它之后');
  assert.ok(hook < page.indexOf('<VersionActionConfirm'), 'Webhook 弹窗与详情同属页面挂载的弹窗区');
});

/* ---------- 开关调对接口 ---------- */

test('the management path is per version and repository, with both ids URL-encoded', () => {
  assert.equal(versionHookPath('v1', 'r1'), '/versions/v1/hooks/r1');
  assert.equal(versionHookPath('v 1', 'r/2'), '/versions/v%201/hooks/r%2F2');
});

test('enable / regenerate is POST and disable is DELETE on the same path', () => {
  assert.equal(VERSION_HOOK_METHOD.enable, 'POST');
  assert.equal(VERSION_HOOK_METHOD.disable, 'DELETE');
  const api = read('pages/project/shared/api.ts');
  // 两个函数都用路径助手 + 同一张方法表拼请求：改接口只会改一处。
  assert.match(api, /enableVersionHook\(pid, versionId, repoId\)[\s\S]*?versionHookPath\(versionId, repoId\)[\s\S]*?VERSION_HOOK_METHOD\.enable/);
  assert.match(api, /disableVersionHook\(pid, versionId, repoId\)[\s\S]*?versionHookPath\(versionId, repoId\)[\s\S]*?VERSION_HOOK_METHOD\.disable/);
  // 仓库级 Webhook 已下线：旧路径与旧类型 / 旧函数名都不在共用接口里（正则拆开写，免得文本检查误报）。
  assert.doesNotMatch(api, /\/hooks?\/repos\//);
  assert.doesNotMatch(api, /Repo[A-Za-z]*Hook/);
  assert.doesNotMatch(api, /(?:enable|disable)Repo[A-Za-z]*Hook\(/);
});

/* ---------- 一次性令牌只在开 / 重新生成之后显示 ---------- */

test('opening the dialog never shows a token; only an enable / regenerate response does', () => {
  const off = hookPanelFrom(null);
  assert.deepEqual(off, { url: '', issued: null });
  assert.equal(hookPanelOn(off), false);
  // 已开启的行重新打开：地址在，明文令牌不在（只显示一次，库里只有哈希）。
  const on = hookPanelFrom('/api/v1/hooks/versions/h1');
  assert.equal(hookPanelOn(on), true);
  assert.equal(on.issued, null);
});

test('enable / regenerate swaps in the new URL and the one-time token', () => {
  const enabled = hookPanelEnabled({ url: '/api/v1/hooks/versions/h2', secret: 'secret-2' });
  assert.deepEqual(enabled, { url: '/api/v1/hooks/versions/h2', issued: 'secret-2' });
});

test('regenerating first drops the old token, then shows the freshly issued one', () => {
  const enabled = hookPanelEnabled({ url: '/api/v1/hooks/versions/h2', secret: 'secret-2' });
  // 请求途中与失败之后都不显示一个马上作废 / 可能已被换掉的令牌；地址保持原样。
  const pending = hookPanelRegenerating(enabled);
  assert.deepEqual(pending, { url: '/api/v1/hooks/versions/h2', issued: null });
  const next = hookPanelEnabled({ url: '/api/v1/hooks/versions/h3', secret: 'secret-3' });
  assert.deepEqual(next, { url: '/api/v1/hooks/versions/h3', issued: 'secret-3' });
});

test('disabling clears both the URL and any token', () => {
  assert.deepEqual(hookPanelClosed(), { url: '', issued: null });
});

/* ---------- 地址按当前访问源拼 ---------- */

test('the address is the current origin plus the server-relative hook URL', () => {
  assert.equal(hookAddress('https://wharttest.example.com', '/api/v1/hooks/versions/h1'), 'https://wharttest.example.com/api/v1/hooks/versions/h1');
  assert.equal(hookAddress('https://wharttest.example.com', ''), '');
});
