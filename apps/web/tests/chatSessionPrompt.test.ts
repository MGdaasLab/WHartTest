/**
 * WHTEST-1241 回归：一个对话切换了提示词，其它对话还是展示自己所选的，不跟着切换。
 *
 * 根因：所选提示词只有服务端一份全局生效项（所有会话、所有用户共用）。
 * 修法：用户专题会话各自记住所选（会话上的 promptId，PATCH /api/v1/chat/sessions/{id} 写入，
 * 刷新后仍从会话详情读回）；主会话用专属的主会话提示词、系统执行会话沿用全局缺省，既有口径不变；
 * 旧会话缺字段时沿用现有默认（服务端在首次读到时补上当时生效的那一个）。
 * 收尾：服务端的模型回合与上下文面板也按会话取提示词，前端不再靠「切到某会话时把全局生效项
 * 同步成它的所选」过渡——专题会话里切换只写它自己，不动全局生效项；快捷对话抽屉同一套判定。
 * 服务端的取值口径由 tests/test_chat_session_prompt_choice_whtest1241.py 与
 * tests/test_chat_session_prompt_turn_whtest1241.py 覆盖。
 *
 * 规则在零依赖叶子 chatSessionPrompt.ts，直接驱动；接线按本目录惯例对源码做守卫。
 */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

import {
  applyPromptSelection,
  isSystemExecutionSession,
  promptSelectionTarget,
  resolveSessionPromptId,
  sessionPinsOwnPrompt,
  type SessionPromptFields,
} from '../src/pages/chat/chatSessionPrompt.ts';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const webSrc = path.resolve(__dirname, '../src');
const read = (relPath: string): string => fs.readFileSync(path.join(webSrc, relPath), 'utf8');

test('WHTEST-1241：只有用户专题会话自己记住所选；主会话与系统执行会话沿用既有口径', () => {
  assert.equal(sessionPinsOwnPrompt(null), false);
  assert.equal(sessionPinsOwnPrompt(undefined), false);
  assert.equal(sessionPinsOwnPrompt({ id: 'sess-001' }), true);
  assert.equal(sessionPinsOwnPrompt({ id: 'main-u-admin', kind: 'main', deletable: false }), false);
  // 旧快照里的主会话可能只有 deletable=false。
  assert.equal(sessionPinsOwnPrompt({ id: 'main-u-1', deletable: false }), false);
  assert.equal(sessionPinsOwnPrompt({ id: 'sys-1', kind: 'system' }), false);
  assert.equal(sessionPinsOwnPrompt({ id: 'sys-2', origin: 'system' }), false);
  // 存量系统执行会话可能只带来源插件。
  assert.equal(sessionPinsOwnPrompt({ id: 'sys-3', sourcePlugin: 'com.x.ai' }), false);
  assert.equal(isSystemExecutionSession({ origin: 'system' }), true);
  assert.equal(isSystemExecutionSession({ sourcePlugin: ' ' }), false);
});

test('WHTEST-1241：选择写到哪——用户专题会话写会话自己的字段，其它写全局生效项', () => {
  assert.equal(promptSelectionTarget({ id: 'sess-001' }), 'session');
  assert.equal(promptSelectionTarget({ id: 'main-u-admin', kind: 'main' }), 'global');
  assert.equal(promptSelectionTarget({ id: 'sys-1', origin: 'system' }), 'global');
  assert.equal(promptSelectionTarget(null), 'global');
});

test('WHTEST-1241：两个会话各自的选择互不影响，刷新后仍是该会话自己选的', () => {
  const globalActive = 'p-general';
  const sessionA: SessionPromptFields = { id: 'sess-a', promptId: 'p-review' };
  const sessionB: SessionPromptFields = { id: 'sess-b', promptId: 'p-case' };
  // A 切换到评审提示词后，B 仍是它自己选的用例生成；全局生效项是谁都不影响这两个会话的展示。
  assert.equal(resolveSessionPromptId(sessionA, globalActive), 'p-review');
  assert.equal(resolveSessionPromptId(sessionB, globalActive), 'p-case');
  assert.equal(resolveSessionPromptId(sessionB, 'p-review'), 'p-case');
  // A 再切一次，B 不动。
  assert.equal(resolveSessionPromptId({ ...sessionA, promptId: 'p-security' }, 'p-security'), 'p-security');
  assert.equal(resolveSessionPromptId(sessionB, 'p-security'), 'p-case');
});

test('WHTEST-1241：缺字段 / 主会话 / 系统执行会话沿用现有默认；所选失效时回落', () => {
  assert.equal(resolveSessionPromptId({ id: 'sess-old' }, 'p-general'), 'p-general', '旧会话缺字段：沿用现有默认');
  assert.equal(resolveSessionPromptId({ id: 'sess-x', promptId: '  ' }, 'p-general'), 'p-general');
  assert.equal(resolveSessionPromptId({ id: 'main-u-admin', kind: 'main', promptId: 'p-case' }, 'p-general'), 'p-general');
  assert.equal(resolveSessionPromptId({ id: 'sys-1', origin: 'system', promptId: 'p-case' }, 'p-general'), 'p-general');
  assert.equal(resolveSessionPromptId(null, 'p-general'), 'p-general');
  assert.equal(resolveSessionPromptId({ id: 'sess-a', promptId: 'p-review' }, ''), 'p-review', '全局项为空也会话自己的');
  // 所选提示词被删除 / 停用（不在可用清单里）：回落到全局生效项，不指向一个用不了的提示词。
  assert.equal(
    resolveSessionPromptId({ id: 'sess-a', promptId: 'p-gone' }, 'p-general', ['p-general', 'p-case']),
    'p-general',
  );
  // 还没拿到可用清单（清单参省略）：只要会话记了 id 就认它。
  assert.equal(resolveSessionPromptId({ id: 'sess-a', promptId: 'p-gone' }, 'p-general'), 'p-gone');
});

test('WHTEST-1241：点选提示词的落地——专题会话只写自己，主会话 / 系统执行会话 / 没有会话才动全局生效项', async () => {
  const calls: string[] = [];
  const deps = {
    sessionId: 'sess-001',
    session: { id: 'sess-001', promptId: 'p-review' } satisfies SessionPromptFields,
    pinSessionPrompt: async (promptId: string) => {
      calls.push(`session:${promptId}`);
    },
    selectGlobalPrompt: async (promptId: string) => {
      calls.push(`global:${promptId}`);
    },
  };

  // 用户专题会话：只写会话自己的选择，全局生效项不动（回合与上下文面板都按会话取值）。
  assert.equal(await applyPromptSelection('p-security', deps), 'session');
  assert.deepEqual(calls, ['session:p-security']);

  // 主会话 / 系统执行会话：既有口径，切换全局生效项。
  calls.length = 0;
  assert.equal(
    await applyPromptSelection('p-security', { ...deps, session: { id: 'main-u-admin', kind: 'main' } }),
    'global',
  );
  assert.equal(
    await applyPromptSelection('p-security', { ...deps, session: { id: 'sys-1', origin: 'system' } }),
    'global',
  );
  assert.deepEqual(calls, ['global:p-security', 'global:p-security']);

  // 还没有会话（新对话尚未创建）/ 调用方没有提供「写会话」的出口：只改全局生效项。
  calls.length = 0;
  assert.equal(await applyPromptSelection('p-security', { ...deps, sessionId: null }), 'global');
  const { pinSessionPrompt: _omitted, ...withoutPin } = deps;
  assert.equal(await applyPromptSelection('p-security', withoutPin), 'global');
  assert.deepEqual(calls, ['global:p-security', 'global:p-security']);

  // 写会话失败要原样抛给调用方（界面提示失败），不能悄悄改成去动全局生效项。
  calls.length = 0;
  await assert.rejects(
    applyPromptSelection('p-security', {
      ...deps,
      pinSessionPrompt: async () => {
        throw new Error('patch failed');
      },
    }),
    /patch failed/,
  );
  assert.deepEqual(calls, []);
});

test('WHTEST-1241：完整对话页按会话读取与展示「使用中」，切换只写当前会话', () => {
  const page = read('pages/chat/ChatPage.tsx');
  assert.match(page, /import \{ resolveSessionPromptId \} from '\.\/chatSessionPrompt';/);
  // 「使用中」= 当前会话生效的那一个（用户专题会话用自己记住的，其它回落到全局生效项）。
  assert.match(page, /const sessionPromptId = resolveSessionPromptId\(/);
  assert.match(page, /activePromptId=\{sessionPromptId\}/);
  assert.match(page, /promptItems\.find\(\(item\) => item\.id === sessionPromptId\) \?\? promptsState\.data\?\.activePrompt/);
  // 写入只针对当前会话：把所选写到会话上并用返回的详情更新本地。
  assert.match(page, /const next = await chatApi\.updateSessionPrompt\(activeId, promptId\);/);
  assert.match(page, /if \(next && next\.id === activeId\) detailState\.setDetail\(next\);/);
  assert.match(page, /pinSessionPrompt: pinActiveSessionPrompt,/);
  assert.match(page, /session: tokenSession,/);
  // 过渡桥接已删净：服务端按会话取提示词后，页面不再在切会话时把全局生效项同步成该会话的所选。
  assert.doesNotMatch(page, /promptSyncChainRef|过渡桥接/);
  assert.doesNotMatch(page, /chatApi\.selectPrompt\(sessionPromptId\)/);

  const drawer = read('pages/chat/ChatPage.prompts.tsx');
  assert.match(drawer, /activePromptId\?: string;/);
  assert.match(drawer, /const activeId = activePromptIdOverride \?\? prompts\?\.activePromptId \?\? '';/);
  assert.match(drawer, /const isActive = prompt\.id === activeId;/);
  assert.match(drawer, /'Active in this conversation'\n\s*: '本会话正在使用'/);

  const actions = read('pages/chat/ChatPage.actions.ts');
  // 切换只经 applyPromptSelection 落地：专题会话写会话、其余写全局；全局生效项只在「写全局」那个出口里被切。
  assert.match(
    actions,
    /await applyPromptSelection\(prompt\.id, \{\s*sessionId,\s*session,\s*pinSessionPrompt,\s*selectGlobalPrompt: async \(promptId\) => applyPrompts\(await chatApi\.selectPrompt\(promptId\)\),\s*\}\);/,
  );
  assert.equal(actions.split('chatApi.selectPrompt(').length - 1, 1);
  assert.doesNotMatch(actions, /promptSelectionTarget/);

  const api = read('pages/chat/ChatPage.api.ts');
  const update = api.slice(api.indexOf('  updateSessionPrompt(id: string, promptId: string) {'), api.indexOf('  readCurrentProjectId()'));
  assert.match(update, /method: 'PATCH',/);
  assert.match(update, /json: \{ promptId \},/);

  // 类型：会话详情带 promptId（缺省 = 旧服务端 / 主会话 / 系统执行会话）。
  const types = read('pages/chat/ChatPage.types.ts');
  assert.match(types, /export interface ChatSessionSummary \{[\s\S]*?promptId\?: string;/);
});

test('WHTEST-1241：快捷对话抽屉的提示词切换按会话——与完整对话页同一套判定，只影响抽屉当前所在的会话', () => {
  const widget = read('host/quickchat/QuickChatWidget.tsx');
  // 同一份判定：复用零依赖叶子，不在抽屉里另写一套。
  assert.match(
    widget,
    /import \{ applyPromptSelection, resolveSessionPromptId \} from '\.\.\/\.\.\/pages\/chat\/chatSessionPrompt';/,
  );
  // 「使用中」按会话算：当前所在会话生效的那一条（与完整页同款回退），不再直接用服务端的全局生效项。
  assert.match(widget, /const promptSession = activeDetail \?\? sessions\.find\(\(s\) => s\.id === activeSessionId\) \?\? null;/);
  assert.match(widget, /const sessionPromptId = resolveSessionPromptId\(\s*promptSession,/);
  assert.match(widget, /activePromptId=\{sessionPromptId\}/);
  assert.match(
    widget,
    /const activePrompt =\s*promptItems\.find\(\(item\) => item\.id === sessionPromptId\) \?\? promptsState\.data\?\.activePrompt;/,
  );
  assert.doesNotMatch(widget, /const activePrompt = promptsState\.data\?\.activePrompt;/);
  // 切换只经 applyPromptSelection 落地：专题会话把所选记在抽屉当前所在的会话上（PATCH），主会话 /
  // 系统执行会话才切全局生效项——抽屉里不再无条件地 chatApi.selectPrompt(prompt.id)。
  assert.match(
    widget,
    /await applyPromptSelection\(prompt\.id, \{\s*sessionId: activeSessionId,\s*session: promptSession,\s*pinSessionPrompt: pinActiveSessionPrompt,\s*selectGlobalPrompt: async \(promptId\) => promptsState\.apply\(await chatApi\.selectPrompt\(promptId\)\),\s*\}\);/,
  );
  assert.doesNotMatch(widget, /promptsState\.apply\(await chatApi\.selectPrompt\(prompt\.id\)\)/);
  assert.match(widget, /const next = await chatApi\.updateSessionPrompt\(sessionId, promptId\);/);
  // 写成功后详情与列表摘要一起更新：切走再切回，「使用中」仍是这个会话自己选的那条。
  assert.match(
    widget,
    /setSessions\(\(prev\) =>\s*prev\.map\(\(item\) => \(item\.id === next\.id \? \{ \.\.\.item, promptId: next\.promptId \} : item\)\),?\s*\);\s*if \(next\.id === activeSessionIdRef\.current\) setDetail\(next\);/,
  );
  // 上下文指示跟着会话生效的提示词走（切会话 / 在抽屉里切换后重新拉取）。
  const effect = widget.slice(widget.indexOf('.getContext(activeSessionId'), widget.indexOf('const visiblePendingUser'));
  assert.match(effect, /sessionPromptId,/);
  assert.doesNotMatch(effect, /promptsState\.data\?\.activePromptId/);
});
