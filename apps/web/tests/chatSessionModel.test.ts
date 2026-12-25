/**
 * WHTEST-716：思考等级是 composer 级用户设置、服务端不按会话持久化。
 * 跨会话切换恢复模型时保留用户已设等级（须在恢复模型合法列表内），刷新/首次同步/项目切换仍按默认对齐。
 * 所选模型本身的保存与恢复见 chatModelSelection.test.ts（WHTEST-707 单一链路）。
 */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import { resolveSessionThinkingLevel } from '../src/pages/chat/chatSessionModel.ts';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const chatPage = fs.readFileSync(path.resolve(__dirname, '../src/pages/chat/ChatPage.tsx'), 'utf8');
const LEVELS = ['off', 'low', 'medium', 'high'];

test('跨会话切换：用户等级合法 → 保留（同模型或不同模型都保留）', () => {
  assert.equal(resolveSessionThinkingLevel(LEVELS, 'medium', 'high', true), 'high');
  assert.equal(resolveSessionThinkingLevel(LEVELS, 'medium', 'off', true), 'off');
  // 切到另一会话恢复出不同模型（默认 low），只要 high 仍合法就保留。
  assert.equal(resolveSessionThinkingLevel(['low', 'medium', 'high'], 'low', 'high', true), 'high');
});

test('跨会话切换：用户等级不在恢复模型合法列表 → 回落模型默认', () => {
  assert.equal(resolveSessionThinkingLevel(['off', 'low'], 'low', 'high', true), 'low');
});

test('非切换（刷新/首次同步/项目切换）：一律按模型默认对齐，即使用户等级合法', () => {
  assert.equal(resolveSessionThinkingLevel(LEVELS, 'medium', 'high', false), 'medium');
  assert.equal(resolveSessionThinkingLevel(LEVELS, 'medium', 'off', false), 'medium');
});

test('ChatPage 接线：切换会话保留等级，刷新/首次同步/项目切换不保留；用户刚选的模型按选模型器口径', () => {
  assert.ok(
    chatPage.includes('resolveSessionThinkingLevel(levels, defaultLevel || levels[0], current, sessionSwitch)'),
    '恢复模型时必须按 sessionSwitch 决定是否保留用户思考等级',
  );
  assert.ok(
    chatPage.includes('applied.sessionId !== null && applied.sessionId !== activeId'),
    'sessionSwitch 只认真正的跨会话切换：首次同步（还没有上一次对齐）与项目切换（同一会话）都不算',
  );
  assert.ok(
    chatPage.includes('setThinkingLevel(defaultLevel || (levels.includes(thinkingLevel) ? thinkingLevel : levels[0]));'),
    '用户显式选模型：模型有默认等级用它，没有则保留当前等级',
  );
});
