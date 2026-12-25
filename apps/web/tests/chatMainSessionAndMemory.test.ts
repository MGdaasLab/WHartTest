import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { dirname, resolve } from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import {
  canDeleteSession,
  formatSessionDisplayTitle,
  isMainSession,
  partitionMainSession,
  pickInitialSession,
  resolveMainSessionHeader,
} from '../src/pages/chat/chatMainSession.ts';
import type { ChatSessionSummary } from '../src/pages/chat/ChatPage.types.ts';

const here = dirname(fileURLToPath(import.meta.url));

test('isMainSession and canDeleteSession protect main sessions strictly', () => {
  const mainByKind: ChatSessionSummary = { id: 'main-u1', title: '主会话', kind: 'main', deletable: false };
  const mainByFlag: ChatSessionSummary = { id: 'main-u2', title: '我的管家', deletable: false };
  const topic: ChatSessionSummary = { id: 'sess-001', title: '普通专题', kind: 'topic' };
  const legacy: ChatSessionSummary = { id: 'sess-002', title: '旧会话' };

  assert.equal(isMainSession(mainByKind), true);
  assert.equal(isMainSession(mainByFlag), true);
  assert.equal(isMainSession(topic), false);
  assert.equal(isMainSession(legacy), false);
  assert.equal(isMainSession(null), false);

  assert.equal(canDeleteSession(mainByKind), false);
  assert.equal(canDeleteSession(mainByFlag), false);
  assert.equal(canDeleteSession(topic), true);
  assert.equal(canDeleteSession(legacy), true);
  assert.equal(canDeleteSession(undefined), false);
});

test('partitionMainSession separates pinned main session while preserving topic order', () => {
  const items: ChatSessionSummary[] = [
    { id: 'sess-1', title: '话题一' },
    { id: 'main-u1', title: '主会话', kind: 'main', deletable: false },
    { id: 'sess-2', title: '话题二' },
  ];
  const { mainSession, topicSessions } = partitionMainSession(items);
  assert.equal(mainSession?.id, 'main-u1');
  assert.deepEqual(
    topicSessions.map((s) => s.id),
    ['sess-1', 'sess-2'],
  );
});

test('pickInitialSession prefers explicit preferredId, then main session, then first item', () => {
  const items: ChatSessionSummary[] = [
    { id: 'sess-1', title: '话题一' },
    { id: 'main-u1', title: '主会话', kind: 'main', deletable: false },
    { id: 'sess-2', title: '话题二' },
  ];
  assert.equal(pickInitialSession(items, 'sess-2')?.id, 'sess-2');
  assert.equal(pickInitialSession(items, 'nonexistent')?.id, 'main-u1');
  assert.equal(pickInitialSession(items, null)?.id, 'main-u1');
  assert.equal(
    pickInitialSession([{ id: 'sess-9', title: '无主会话' }], null)?.id,
    'sess-9',
  );
  assert.equal(pickInitialSession([], null), null);
});

test('formatSessionDisplayTitle follows latest turn title, adapts empty main title, and respects custom renames', () => {
  const defaultMain: ChatSessionSummary = { id: 'main-u1', title: '主会话', kind: 'main', deletable: false };
  const activeMain: ChatSessionSummary = {
    id: 'main-u1',
    title: '主会话',
    kind: 'main',
    deletable: false,
    latestTurnTitle: '旧分支合并进去了吗',
  };
  const customMain: ChatSessionSummary = {
    id: 'main-u1',
    title: '阿里的研发搭子',
    kind: 'main',
    deletable: false,
    latestTurnTitle: '旧分支合并进去了吗',
  };

  assert.equal(formatSessionDisplayTitle(defaultMain, 'zh'), '主会话');
  assert.equal(formatSessionDisplayTitle(defaultMain, 'en'), 'Main Session');
  assert.equal(formatSessionDisplayTitle(activeMain, 'zh'), '旧分支合并进去了吗');
  assert.equal(formatSessionDisplayTitle(activeMain, 'en', '实时新话题'), '实时新话题');
  assert.equal(formatSessionDisplayTitle(customMain, 'en'), '阿里的研发搭子');
  assert.equal(formatSessionDisplayTitle(null, 'en'), 'New chat');
});

test('resolveMainSessionHeader tracks active turn dot cleanly without repeating Main Session copy', () => {
  const main: ChatSessionSummary = { id: 'main-u1', title: '主会话', kind: 'main', deletable: false };
  const custom: ChatSessionSummary = { id: 'main-u1', title: '我的工作台', kind: 'main', deletable: false };

  const turnHeader = resolveMainSessionHeader({
    session: main,
    activeTurn: {
      id: 'm5',
      replyId: 'm6',
      index: 3,
      kind: 'turn',
      title: '#3 把消息流向上滚动分页加上',
      preview: '已实现',
      time: '22:06',
    },
    totalTurns: 28,
    language: 'zh',
  });
  assert.deepEqual(turnHeader, {
    title: '#3 把消息流向上滚动分页加上',
    subtitle: '3 / 28 · 22:06',
    proactiveTag: null,
  });

  const proactiveHeader = resolveMainSessionHeader({
    session: main,
    activeTurn: {
      id: 'm15',
      replyId: 'm15',
      index: 8,
      kind: 'proactive',
      title: '工作日早报巡检',
      preview: '全部通过',
      time: '09:00',
    },
    totalTurns: 28,
    language: 'en',
  });
  assert.deepEqual(proactiveHeader, {
    title: '工作日早报巡检',
    subtitle: '8 of 28 · 09:00',
    proactiveTag: 'Proactive',
  });

  const customHeader = resolveMainSessionHeader({
    session: custom,
    activeTurn: {
      id: 'm5',
      replyId: 'm6',
      index: 3,
      kind: 'turn',
      title: '排查分页',
      preview: '',
      time: '22:06',
    },
    totalTurns: 10,
    language: 'zh',
  });
  assert.equal(customHeader.title, '排查分页');
  assert.equal(customHeader.subtitle, '我的工作台 · 3 / 10 · 22:06');

  const emptyHeader = resolveMainSessionHeader({
    session: main,
    activeTurn: null,
    totalTurns: 0,
    language: 'zh',
  });
  assert.deepEqual(emptyHeader, { title: '主会话', subtitle: null, proactiveTag: null });
});

test('PromptDrawer, ChatPage, and QuickChatWidget wire viewable/editable/resettable Main Session prompt', () => {
  const promptsDrawerSrc = readFileSync(resolve(here, '../src/pages/chat/ChatPage.prompts.tsx'), 'utf8');
  const chatPageSrc = readFileSync(resolve(here, '../src/pages/chat/ChatPage.tsx'), 'utf8');
  const quickChatSrc = readFileSync(resolve(here, '../src/host/quickchat/QuickChatWidget.tsx'), 'utf8');
  const apiSrc = readFileSync(resolve(here, '../src/pages/chat/ChatPage.api.ts'), 'utf8');

  assert.match(apiSrc, /\/api\/v1\/chat\/prompts\/p-main-session\/reset/);
  assert.match(promptsDrawerSrc, /prompts\?\.mainPrompt/);
  assert.match(promptsDrawerSrc, /chat-prompt-preview/);
  assert.match(promptsDrawerSrc, /onResetMainPrompt/);
  assert.match(promptsDrawerSrc, /Main Session prompt/);
  assert.match(chatPageSrc, /isMainSessionActive=\{viewingMainSession\}/);
  assert.match(chatPageSrc, /onResetMainPrompt=\{resetMainPrompt\}/);
  assert.match(quickChatSrc, /isMainSessionActive=\{viewingMainSession\}/);
  assert.match(quickChatSrc, /onResetMainPrompt=\{handleResetMainPrompt\}/);
});

test('Main Session in platform layer never leaks project-private pmdl-* models across layers', () => {
  const chatPageSrc = readFileSync(resolve(here, '../src/pages/chat/ChatPage.tsx'), 'utf8');
  const apiSrc = readFileSync(resolve(here, '../src/pages/chat/ChatPage.api.ts'), 'utf8');
  const quickChatSrc = readFileSync(resolve(here, '../src/host/quickchat/QuickChatWidget.tsx'), 'utf8');

  // 作用域的依据是「详情，详情未到时是列表项」（WHTEST-707：刷新时列表先到，项目层会话要尽早按项目取模型池）；
  // 主会话的判定对两者同一口径，平台层照样不会拿主会话历史 projectId 去拉 pmdl-*。
  assert.match(chatPageSrc, /const detailIsMain = Boolean\(scopeSession && isMainSession\(scopeSession\)\)/);
  assert.match(chatPageSrc, /const scopeSession =\n    detailState\.detail && detailState\.detail\.id === activeId\n      \? detailState\.detail\n      : \(sessionsState\.data\?\.items\?\.find/);
  assert.match(chatPageSrc, /!detailIsMain &&/);
  assert.match(apiSrc, /!item\.id\.startsWith\('pmdl-'\)/);
  // model_not_found（404）→ 友好提示：规则随 describeError 的重构（WHTEST-1250）搬到了零依赖叶子 chatErrorCopy.ts，意图不变。
  const errorCopySrc = readFileSync(resolve(here, '../src/pages/chat/chatErrorCopy.ts'), 'utf8');
  assert.match(errorCopySrc, /facts\.status === 404 && facts\.code === 'model_not_found'/);
  assert.match(errorCopySrc, /所选模型在当前作用域不可用，请切换模型后重试/);
  assert.match(quickChatSrc, /handoffModelId/);
});

test('WakeupEditorDialog and ChatContextPanel support native one-time (once) wakeups', () => {
  const wakeupDialogSrc = readFileSync(resolve(here, '../src/pages/chat/ChatPage.wakeupDialog.tsx'), 'utf8');
  const contextSrc = readFileSync(resolve(here, '../src/pages/chat/ChatPage.context.tsx'), 'utf8');

  assert.match(wakeupDialogSrc, /'once'/);
  assert.match(wakeupDialogSrc, /<DatePicker[\s\S]*?name="runAt"[\s\S]*?showTime/);
  assert.match(wakeupDialogSrc, /一次性定时/);
  assert.match(wakeupDialogSrc, /One-time/);
  assert.match(contextSrc, /wk\.triggerType === 'once'/);
  assert.match(contextSrc, /一次性 · 已完成/);
});
