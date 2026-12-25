/**
 * WHTEST-1270 回归：普通用户在对话内审批必须有「允许执行 / 拒绝」按钮。
 *
 * 显隐口径收口在 chatActionCaps.canDecideInChatApproval（approval.decide 能力位 或 会话主人）；
 * 服务端三条审批路由用同一口径强校验（owner gate），接线按本目录惯例对源码做守卫。
 */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

import { canDecideInChatApproval } from '../src/pages/chat/chatActionCaps.ts';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const repoSrc = path.resolve(__dirname, '../../..');
const read = (relPath: string): string => fs.readFileSync(path.join(repoSrc, relPath), 'utf8');

test('持 approval.decide 或会话主人任一即可裁决对话内审批', () => {
  assert.equal(canDecideInChatApproval({ hasDecideCap: true, isSessionOwner: false }), true);
  assert.equal(canDecideInChatApproval({ hasDecideCap: false, isSessionOwner: true }), true);
  assert.equal(canDecideInChatApproval({ hasDecideCap: false, isSessionOwner: false }), false);
});

test('完整对话页与快捷抽屉按主人口径接线审批回调', () => {
  const page = read('apps/web/src/pages/chat/ChatPage.tsx');
  assert.match(page, /canDecideInChatApproval\(/, '对话页调用统一口径函数');
  assert.match(page, /onResolveApproval=\{\s*canDecideInChat \?/, '回调按口径传递');
  const quick = read('apps/web/src/host/quickchat/QuickChatWidget.tsx');
  assert.match(quick, /canDecideInChatApproval\(/, '快捷抽屉调用统一口径函数');
});

test('服务端三条审批路由使用主人裁决门而非裸权限点', () => {
  const routes = read('apps/server/src/wharttest_server/chat_routes.py');
  const gateCalls = routes.split('_require_in_chat_approval_decision(session_id, scope)').length - 1;
  assert.equal(gateCalls, 3, '三条审批路由都过裁决门');
  assert.match(routes, /def _require_in_chat_approval_decision/, '裁决门函数存在');
  assert.match(routes, /owner == str\(scope\.get\(['" ]owner_user_id['" ]\)/, '门里校验会话主人');
});