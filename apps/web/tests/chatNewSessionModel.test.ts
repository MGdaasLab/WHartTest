/**
 * WHTEST-715：新建会话（含首条消息自动建会话）不得把已选模型重置为默认。
 *
 * 现在的机制（WHTEST-707 单一链路）：所选模型按会话保存与恢复，没有「已同步」标记位。
 * - 「新对话」按钮：当前所选模型随创建请求一次写进新会话（model），详情到达即恢复得出同一个模型；
 * - 首条消息自动建会话：发送请求带着所选模型，服务端落库后 completedSession / 详情带回同一个模型；
 * - 还没落库的新对话（抽屉的新对话 / 插件开发深链）：所选模型记为草稿，不因快照未到而回落默认。
 * 页面接线无法在 node:test 里渲染，这里按本目录既有方式直接断言源码接线 + 直接驱动纯规则。
 */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import { resolveChatModelSelection } from '../src/pages/chat/chatModelSelection.ts';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const chatPage = fs.readFileSync(path.resolve(__dirname, '../src/pages/chat/ChatPage.tsx'), 'utf8');
const api = fs.readFileSync(path.resolve(__dirname, '../src/pages/chat/ChatPage.api.ts'), 'utf8');

const POOL = [
  { id: 'm-first', name: '模型A' },
  { id: 'm-b', name: '模型B' },
];

test('WHTEST-715 路径A：新建会话把当前所选模型随创建请求写进会话', () => {
  const body = chatPage.match(/const createSession = async \(\) => \{([\s\S]*?)\n\s*\};/)?.[1] ?? '';
  assert.ok(body, 'ChatPage 必须保留 createSession 函数');
  assert.ok(body.includes('model: creationModelId'), '新建会话请求必须带上当前所选模型');
  assert.ok(
    body.indexOf('chatApi.createSession(') < body.indexOf('applyActiveId(session.id)'),
    '新会话必须先带着模型创建成功，再切换到它',
  );
  // 平台层新建不带项目私有模型：它在平台层的模型池里用不了。
  assert.ok(
    body.includes("chatLayer === 'project' || selectedModel?.scope !== 'project'"),
    '平台层新建会话不得把项目私有模型带过去',
  );
  assert.ok(api.includes('if (options?.model) body.model = options.model;'), 'createSession 必须把 model 写进请求体');
});

test('WHTEST-715 路径B：首条消息自动建会话——发送带所选模型，落地后从会话快照恢复得出同一个', () => {
  const body = chatPage.match(/onSessionCreated: \(created\) => \{([\s\S]*?)\n\s*\},/)?.[1] ?? '';
  assert.ok(body, 'send 必须保留 onSessionCreated 回调');
  assert.ok(body.includes('detailState.setDetail(created)'), '新会话的服务端快照要落地');
  const send = chatPage.match(/const send = async \(\s*text: string[^]*?\n  \};/)?.[0] ?? '';
  assert.ok(send.includes('model: selectedModel?.id || selectedModel?.name || undefined'), '首条消息带当前所选模型发送');
  // 服务端按发送的模型落库后，快照里就是它：恢复链直接得出同一个模型，不经过任何标记位。
  const created = { id: 'sess-new', model: 'm-b' };
  assert.equal(
    resolveChatModelModel(created.model),
    'm-b',
  );
});

test('WHTEST-715 路径C：还没落库的新对话（抽屉新对话 / 插件开发深链）保留草稿模型', () => {
  const widget = fs.readFileSync(path.resolve(__dirname, '../src/host/quickchat/QuickChatWidget.tsx'), 'utf8');
  assert.ok(widget.includes('useChatModelSelection('), '抽屉的新对话从同一链路的草稿模型（最近一次显式选择）开始');
  assert.ok(widget.includes('model: selectedModel?.id || selectedModel?.name || undefined'), '抽屉首条消息带当前所选模型');
  assert.equal(
    resolveChatModelSelection({ models: POOL, defaultChatModel: '', sessionModel: null, modelsLoading: false, draftModel: 'm-b', previous: '' })?.id,
    'm-b',
  );
  // 快照未到（undefined）时不回落默认：沿用上一次显示。
  assert.equal(
    resolveChatModelSelection({ models: POOL, defaultChatModel: '', sessionModel: undefined, modelsLoading: false, draftModel: null, previous: 'm-b' })?.id,
    'm-b',
  );
});

function resolveChatModelModel(model: string): string {
  return resolveChatModelSelection({
    models: POOL,
    defaultChatModel: '',
    sessionModel: model,
    modelsLoading: false,
    draftModel: null,
    previous: '',
  })?.id ?? '';
}
