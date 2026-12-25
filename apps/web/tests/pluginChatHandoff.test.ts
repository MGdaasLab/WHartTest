import assert from 'node:assert/strict';
import test from 'node:test';
import {
  PLUGIN_CHAT_HANDOFF_MAX_PROMPT_CHARS,
  clearPluginChatHandoffs,
  newPluginChatHandoffId,
  pluginChatHandoffScope,
  preparePluginChatHandoff,
  sanitizePluginChatHandoffNodeId,
  sanitizePluginChatHandoffPrompt,
  sanitizePluginChatHandoffRef,
  sanitizePluginChatHandoffTitle,
  sanitizePluginChatHandoffTools,
  stagePluginChatHandoff,
  takePluginChatHandoff,
} from '../src/host/pluginChatHandoff.ts';

/**
 * t-915：插件「转交对话执行」通道（host.openChat）的叶子模块钉住——
 * prompt 清洗（控制字符 / 限长 / 空拒绝）、fail-closed 输入校验、待发队列一次性取出与有界 FIFO。
 */

test('sanitize strips control chars but keeps newline/tab, trims and caps length', () => {
  assert.equal(sanitizePluginChatHandoffPrompt('  你好\u0000\u0007\u001f世界\n第二行\t缩进\u007f '), '你好世界\n第二行\t缩进');
  const long = 'a'.repeat(PLUGIN_CHAT_HANDOFF_MAX_PROMPT_CHARS + 100);
  assert.equal(sanitizePluginChatHandoffPrompt(long).length, PLUGIN_CHAT_HANDOFF_MAX_PROMPT_CHARS);
  assert.equal(sanitizePluginChatHandoffPrompt('   '), null);
  assert.equal(sanitizePluginChatHandoffPrompt(undefined), null);
  assert.equal(sanitizePluginChatHandoffPrompt(42), null);
});

test('prepare validates prompt and pluginId, honors autoSend=false', () => {
  const ok = preparePluginChatHandoff({ prompt: '帮我拆解', autoSend: false }, 'com.wharttest.requirements');
  assert.deepEqual(ok, { prompt: '帮我拆解', autoSend: false });
  const defaults = preparePluginChatHandoff({ prompt: '帮我拆解' }, 'com.wharttest.requirements');
  assert.deepEqual(defaults, { prompt: '帮我拆解', autoSend: true });
  assert.equal(preparePluginChatHandoff({ prompt: '   ' }, 'com.wharttest.requirements'), null);
  assert.equal(preparePluginChatHandoff({ prompt: 'x' }, ''), null);
  assert.equal(preparePluginChatHandoff(null, 'com.wharttest.requirements'), null);
});

test('stage/take: one-shot by id, explicit id preserved, autoSend defaults true', () => {
  clearPluginChatHandoffs();
  const staged = stagePluginChatHandoff({ pluginId: 'p1', prompt: '第一' });
  assert.ok(staged.id.startsWith('handoff-'));
  assert.equal(staged.autoSend, true);
  const taken = takePluginChatHandoff(staged.id);
  assert.equal(taken?.prompt, '第一');
  assert.equal(takePluginChatHandoff(staged.id), null);
  const explicit = stagePluginChatHandoff({ id: 'fixed-id', pluginId: 'p2', prompt: '第二', autoSend: false });
  assert.equal(explicit.id, 'fixed-id');
  assert.equal(takePluginChatHandoff('fixed-id')?.autoSend, false);
  assert.equal(takePluginChatHandoff('missing'), null);
  assert.equal(takePluginChatHandoff(''), null);
});

test('queue is bounded FIFO (8 entries, oldest evicted)', () => {
  clearPluginChatHandoffs();
  const ids: string[] = [];
  for (let i = 0; i < 10; i += 1) {
    ids.push(stagePluginChatHandoff({ pluginId: 'p', prompt: `msg-${i}` }).id);
  }
  assert.equal(takePluginChatHandoff(ids[0]), null);
  assert.equal(takePluginChatHandoff(ids[1]), null);
  assert.equal(takePluginChatHandoff(ids[2])?.prompt, 'msg-2');
  assert.equal(takePluginChatHandoff(ids[9])?.prompt, 'msg-9');
  clearPluginChatHandoffs();
});

test('nodeId: sanitized when provided, omitted when empty or non-string, preserved through stage/take', () => {
  clearPluginChatHandoffs();
  assert.equal(sanitizePluginChatHandoffNodeId('  node-bfaf2b1b60\u0000\n '), 'node-bfaf2b1b60');
  assert.equal(sanitizePluginChatHandoffNodeId('   '), undefined);
  assert.equal(sanitizePluginChatHandoffNodeId(123), undefined);
  const withNode = preparePluginChatHandoff(
    { prompt: '生成登录用例', autoSend: true, nodeId: ' node-a ' },
    'com.wharttest.ui-automation',
  );
  assert.deepEqual(withNode, { prompt: '生成登录用例', autoSend: true, nodeId: 'node-a' });
  const staged = stagePluginChatHandoff({
    pluginId: 'com.wharttest.ui-automation',
    prompt: '生成登录用例',
    nodeId: 'node-a',
  });
  assert.equal(staged.nodeId, 'node-a');
  assert.equal(takePluginChatHandoff(staged.id)?.nodeId, 'node-a');
  clearPluginChatHandoffs();
});

test('title/tools: sanitized into the system-session scope, omitted when absent', () => {
  clearPluginChatHandoffs();
  assert.equal(sanitizePluginChatHandoffTitle('  AI 差异分析\u0007\n '), 'AI 差异分析');
  assert.equal(sanitizePluginChatHandoffTitle('   '), undefined);
  assert.equal(sanitizePluginChatHandoffTitle(1), undefined);
  assert.deepEqual(
    sanitizePluginChatHandoffTools([' wharttest__requirement_generate ', 'bad tool', '', 'wharttest__requirement_generate', 7]),
    ['wharttest__requirement_generate'],
  );
  assert.equal(sanitizePluginChatHandoffTools('not-a-list'), undefined);
  const prepared = preparePluginChatHandoff(
    {
      prompt: '拆解',
      title: 'AI 拆分需求',
      tools: ['wharttest__requirement_generate', 'bad tool'],
    },
    'com.wharttest.requirements',
  );
  assert.deepEqual(prepared, {
    prompt: '拆解',
    autoSend: true,
    title: 'AI 拆分需求',
    tools: ['wharttest__requirement_generate'],
  });
  const staged = stagePluginChatHandoff({
    pluginId: 'com.wharttest.requirements',
    prompt: '拆解',
    title: 'AI 拆分需求',
    tools: ['wharttest__requirement_generate'],
  });
  const taken = takePluginChatHandoff(staged.id);
  assert.equal(taken?.title, 'AI 拆分需求');
  assert.deepEqual(taken?.tools, ['wharttest__requirement_generate']);
  // 会话范围带上转交 id（ref）：它就是插件页写进占位行 progress.handoffId 的那个值——服务端据此在
  // 回合结束时让插件收口那一行（AI 对话面板里停掉转交会话后，「AI 拆解中」不再等租期）。
  assert.deepEqual(pluginChatHandoffScope(staged), {
    pluginId: 'com.wharttest.requirements',
    title: 'AI 拆分需求',
    tools: ['wharttest__requirement_generate'],
    ref: staged.id,
  });
  clearPluginChatHandoffs();
});

test('id generator is unique enough', () => {
  clearPluginChatHandoffs();
  const a = newPluginChatHandoffId();
  const b = newPluginChatHandoffId();
  assert.notEqual(a, b);
  assert.ok(a.startsWith('handoff-'));
  clearPluginChatHandoffs();
});

test('ref: plugin-generated handoff refs pass through; illegal shapes fall back to host generation', () => {
  clearPluginChatHandoffs();
  // 形状与服务端 HANDOFF_REF_RE（^[A-Za-z0-9_.:-]{1,80}$）一致：页面登记占位时就写进
  // progress.handoffId，随 openChat 的 ref 传给宿主——占位行与会话从出生起就是同一条链接，
  // 回合结束的收口不再依赖 openChat 应答后的回写。
  assert.equal(sanitizePluginChatHandoffRef('  handoff-abc-123 '), 'handoff-abc-123');
  assert.equal(sanitizePluginChatHandoffRef(''), undefined);
  assert.equal(sanitizePluginChatHandoffRef('bad ref with space'), undefined);
  assert.equal(sanitizePluginChatHandoffRef('x'.repeat(81)), undefined);
  assert.equal(sanitizePluginChatHandoffRef(7), undefined);
  const prepared = preparePluginChatHandoff(
    { prompt: '拆解', ref: 'handoff-abc-123' },
    'com.wharttest.requirements',
  );
  assert.deepEqual(prepared, { prompt: '拆解', autoSend: true, ref: 'handoff-abc-123' });
  // 非法引用被丢弃 → staged 用宿主自生成 id（旧插件兼容路径）。
  const fallback = preparePluginChatHandoff({ prompt: '拆解', ref: 'bad ref' }, 'com.wharttest.requirements');
  assert.deepEqual(fallback, { prompt: '拆解', autoSend: true });
  const staged = stagePluginChatHandoff({
    id: 'handoff-abc-123',
    pluginId: 'com.wharttest.requirements',
    prompt: '拆解',
  });
  assert.equal(staged.id, 'handoff-abc-123');
  assert.equal(pluginChatHandoffScope(staged).ref, 'handoff-abc-123');
  assert.equal(takePluginChatHandoff('handoff-abc-123')?.prompt, '拆解');
  clearPluginChatHandoffs();
});

