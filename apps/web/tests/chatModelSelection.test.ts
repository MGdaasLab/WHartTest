/**
 * WHTEST-707：所选模型按会话保存与恢复——完整对话页、快捷对话抽屉、新建会话同一条链路。
 *
 * 真实根因（前三轮没打中的两条路径）：
 * 1. 快捷对话抽屉的所选模型是纯内存态：选择不写回会话、也不从会话恢复，刷新后回落池默认；
 * 2. 完整页经抽屉「完整对话」等入口带着 ?model= 深链进入时，地址栏里的 model 每次刷新都重新应用，
 *    盖掉用户后来在这个会话里选的模型（「选了 B，刷新又回到第一个」）。
 * 现在输入区显示的模型永远从会话快照推导（本文件的纯规则），深链是一次性的显式选择。
 */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import { resolveChatModelSelection } from '../src/pages/chat/chatModelSelection.ts';
import {
  draftModelScopeKey,
  loadDraftModel,
  saveDraftModel,
} from '../src/pages/chat/chatDraftModel.ts';
import { stripModelQueryParam } from '../src/pages/chat/chatSessionSync.ts';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const webSrc = path.resolve(__dirname, '../src');
const read = (rel: string) => fs.readFileSync(path.join(webSrc, rel), 'utf8');

const POOL = [
  { id: 'm-first', name: '模型A' },
  { id: 'm-b', name: '模型B' },
  { id: 'm-default', name: '默认模型', isDefault: true },
];
const resolve = (over: Partial<Parameters<typeof resolveChatModelSelection>[0]> = {}) =>
  resolveChatModelSelection<typeof POOL[number]>({
    models: POOL,
    defaultChatModel: '',
    sessionModel: null,
    modelsLoading: false,
    draftModel: null,
    previous: '',
    ...over,
  });

test('会话持久化了模型 B：刷新后输入区就是 B，不会回到默认 / 第一个模型', () => {
  assert.equal(resolve({ sessionModel: 'm-b' })?.id, 'm-b');
  // 刷新前一刻输入区显示过默认模型（previous）也不影响：会话快照说了算。
  assert.equal(resolve({ sessionModel: 'm-b', previous: 'm-default' })?.id, 'm-b');
});

test('【修复前可复现】带 ?model= 深链进入的会话：旧规则每次刷新重新应用深链 → 回到第一个模型', () => {
  // 旧规则（修复前 ChatPage 对齐 effect 的口径）：URL 深链优先，且地址栏里的参数不会摘掉，
  // 刷新后 appliedRequestedModelRef 清零，深链模型再次盖过会话持久化的模型。
  const legacyRestoreOnRefresh = ({ urlModel }: { urlModel: string | null }) =>
    urlModel ? POOL.find((m) => m.id === urlModel) : POOL.find((m) => m.id === 'm-b');
  assert.equal(legacyRestoreOnRefresh({ urlModel: 'm-first' })?.id, 'm-first', '旧规则刷新后回到深链里的模型');
  // 新规则：深链是一次性的显式选择（应用后从地址栏摘掉），刷新只认会话快照。
  assert.equal(stripModelQueryParam('/app/chat?session=s1&model=m-first'), '/app/chat?session=s1');
  assert.equal(resolve({ sessionModel: 'm-b' })?.id, 'm-b');
});

test('【修复前可复现】快捷对话抽屉：选择不写回会话 → 刷新回落默认；写回后从会话恢复', () => {
  const session: { model?: string } = {};
  // 旧规则：抽屉的 selectedModelId 只是内存态，刷新（状态清空）后按池默认重新选。
  const legacyDrawerModel = (selectedInMemory: string | null) => selectedInMemory ?? 'm-default';
  assert.equal(legacyDrawerModel('m-b'), 'm-b');
  assert.equal(legacyDrawerModel(null), 'm-default', '旧规则刷新后回落默认模型');
  // 新规则：选择即写进会话，刷新后从会话快照恢复。
  session.model = 'm-b';
  assert.equal(resolve({ sessionModel: session.model })?.id, 'm-b');
});

test('会话模型暂不在当前池且池还在加载：沿用上一次的显示，不闪成默认（项目私有模型入池前的等待期）', () => {
  // 切到另一个会话：它选的私有模型还没进池，先保持上一个会话的显示，不闪成默认。
  assert.equal(resolve({ sessionModel: 'pmdl-x', modelsLoading: true, previous: 'm-b' })?.id, 'm-b');
  // 刚打开、还没显示过任何模型：宁可暂时定不下来，也不抢先显示默认。
  assert.equal(resolve({ sessionModel: 'pmdl-x', modelsLoading: true, previous: '' }), null);
  // 池已就位仍没有（模型被删 / 跨层打开）：回落默认，但只是显示上的回落。
  assert.equal(resolve({ sessionModel: 'pmdl-x', previous: 'm-b' })?.id, 'm-default');
});

test('会话快照还没到：不抢先显示默认模型；快照到了且没有持久化模型才回落默认链', () => {
  assert.equal(resolve({ sessionModel: undefined }), null);
  assert.equal(resolve({ sessionModel: undefined, previous: 'm-b' })?.id, 'm-b');
  assert.equal(resolve({ sessionModel: null })?.id, 'm-default');
  assert.equal(resolve({ sessionModel: null, models: [POOL[0], POOL[1]] })?.id, 'm-first');
  assert.equal(resolve({ models: [], sessionModel: 'm-b' }), null);
});

test('还没落库的新对话：显式选过的草稿模型优先，没有草稿才是池默认', () => {
  assert.equal(resolve({ sessionModel: null, draftModel: 'm-b' })?.id, 'm-b');
  // 草稿模型已不在池里（被删）：回落默认。
  assert.equal(resolve({ sessionModel: null, draftModel: 'gone' })?.id, 'm-default');
});

test('草稿模型按「账号 × 层 × 项目」隔离存取，刷新后仍在', () => {
  const store = new Map<string, string>();
  const storage = {
    getItem: (k: string) => store.get(k) ?? null,
    setItem: (k: string, v: string) => void store.set(k, v),
    removeItem: (k: string) => void store.delete(k),
  };
  const mine = draftModelScopeKey('u-1', 'platform', null);
  const otherProject = draftModelScopeKey('u-1', 'project', 'p-1');
  const otherUser = draftModelScopeKey('u-2', 'platform', null);
  assert.notEqual(mine, otherProject);
  assert.notEqual(mine, otherUser);
  saveDraftModel(mine, 'm-b', storage);
  assert.equal(loadDraftModel(mine, storage), 'm-b');
  assert.equal(loadDraftModel(otherProject, storage), null);
  assert.equal(loadDraftModel(otherUser, storage), null);
  saveDraftModel(mine, null, storage);
  assert.equal(loadDraftModel(mine, storage), null);
  // 存储里是坏 JSON / 非对象：按没有记录处理，不抛。
  storage.setItem('wharttest.chat.draftModel.v1', '{bad json');
  assert.equal(loadDraftModel(mine, storage), null);
  saveDraftModel(mine, 'm-b', null);
  assert.equal(loadDraftModel(mine, null), null);
});

test('深链 model 参数只摘自己，其余查询参数原样保留', () => {
  assert.equal(stripModelQueryParam('/app/chat?model=m-b&session=s1'), '/app/chat?session=s1');
  assert.equal(stripModelQueryParam('/app/chat?session=s1'), '/app/chat?session=s1');
  assert.equal(stripModelQueryParam('/app/chat'), '/app/chat');
});

test('接线：完整对话页与快捷对话抽屉走同一条链路，不再有「已同步」标记位', () => {
  const chatPage = read('pages/chat/ChatPage.tsx');
  const widget = read('host/quickchat/QuickChatWidget.tsx');
  const hook = read('pages/chat/useChatModelSelection.ts');
  for (const legacy of ['syncedSessionModelRef', 'appliedRequestedModelRef', 'pendingProjectResetRef']) {
    assert.ok(!chatPage.includes(legacy), '对话页不得再有打补丁式的标记位：' + legacy);
  }
  assert.ok(chatPage.includes('useChatModelSelection('), '完整对话页必须经共享链路取所选模型');
  assert.ok(widget.includes('useChatModelSelection('), '快捷对话抽屉必须经同一条链路取所选模型');
  assert.ok(!widget.includes('setSelectedModelId'), '抽屉不得再自己维护一份内存态的所选模型');
  assert.ok(widget.includes('subscribeModelPatch('), '抽屉要跟随任一处界面的显式选择更新会话快照');
  assert.ok(hook.includes('.updateSessionModel(activeId, modelId)'), '显式选择必须写回会话（服务端持久化）');
  assert.ok(hook.includes('chatStreamStore.emitModelPatch('), '显式选择必须同步各处界面的本地会话快照');
  assert.ok(hook.includes('saveDraftModel('), '还没落库的新对话把选择记为草稿');
});

test('接线：URL 深链 model 应用后从地址栏摘掉，刷新不再重复应用', () => {
  const chatPage = read('pages/chat/ChatPage.tsx');
  assert.ok(
    chatPage.includes('const nextPath = stripModelQueryParam(locationPath);') &&
      chatPage.includes('navigate(nextPath, true)'),
    '深链模型消费后必须改写地址栏',
  );
  const create = chatPage.match(/const createSession = async \(\) => \{([\s\S]*?\n\s*\};)/)?.[0] ?? '';
  assert.ok(create.includes('model: creationModelId'), '新建会话随请求带上当前所选模型（WHTEST-715）');
});

test('接线：思考等级仍按 WHTEST-716 对齐（跨会话切换保留，刷新 / 项目切换按默认）', () => {
  const chatPage = read('pages/chat/ChatPage.tsx');
  assert.ok(
    chatPage.includes('resolveSessionThinkingLevel(levels, defaultLevel || levels[0], current, sessionSwitch)'),
    '恢复模型时必须按 sessionSwitch 决定是否保留用户思考等级',
  );
  assert.ok(
    chatPage.includes('applied.sessionId !== null && applied.sessionId !== activeId'),
    'sessionSwitch 只认真正的跨会话切换（刷新 / 首次同步 / 项目切换都不算）',
  );
});
