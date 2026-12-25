/**
 * 助手回合统一执行过程（dsh 流式 UI 口径：思考段落首行摘要与扫光 / 工具行扫光与 IN/OUT 卡 / 输出后默认收起 / 审批卡常显）：
 * - 分组、摘要、耗时与状态文案规则在零依赖叶子 chatActivity.ts；
 * - 组件默认收起与接线按本目录惯例做源级断言；
 * - 完整对话页与快捷对话抽屉共用 ChatActivitySection。
 */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import {
  CHAT_ACTIVITY_COPY,
  buildActivityEntries,
  buildTurnDurationMap,
  buildTurnStartMap,
  computeElapsedSeconds,
  computeProcessScrollEdges,
  deriveToolSummary,
  firstLine,
  formatElapsedSeconds,
  isApprovalToolCall,
  isFailedToolCall,
  isRunningToolCall,
  latestStreamingLine,
  parseTimestampMs,
  pickLiveTurnStartMs,
  resolveToolIconKind,
  resolveTurnDurationSeconds,
  splitToolCallsForActivity,
  summarizeToolCalls,
  toolStepStatusLabel,
} from '../src/pages/chat/chatActivity.ts';
import {
  appendActivityTextStep,
  appendThinkingActivityStep,
  reduceTurnDelta,
  reduceTurnToolCall,
  upsertToolActivityStep,
} from '../src/pages/chat/chatTurnEvents.ts';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const webSrc = path.resolve(__dirname, '../src');
const read = (relPath: string): string => fs.readFileSync(path.join(webSrc, relPath), 'utf8');

function call(overrides: Record<string, unknown> = {}): {
  name?: string;
  tool?: string;
  status?: string;
  badge?: string;
  approvalId?: string;
  kind?: string;
  output?: string;
} {
  return { name: 'tool', status: 'done', badge: '已完成', ...overrides };
}

test('审批卡始终常显，其余工具调用（含运行中）按顺序进入串行步骤', () => {
  const calls = [
    call({ name: '加载插件', status: 'error', badge: '异常', toolCallId: 'tc-1' }),
    call({ name: '列出目录', status: 'done' }),
    call({ name: '运行中工具', status: 'running', badge: '执行中' }),
    call({ name: '审批中', status: 'pending_approval', approvalId: 'apr-1' }),
    call({ name: 'AI 审批中', status: 'ai_reviewing', approvalId: 'apr-2' }),
    call({ name: '已失效', status: 'expired', approvalId: 'apr-3' }),
    call({ name: '缺审批单 id', status: 'pending_approval' }),
  ];
  const { approvalCards, stepCards } = splitToolCallsForActivity(calls);
  assert.deepEqual(
    approvalCards.map((item) => item.name),
    ['审批中', 'AI 审批中', '已失效'],
  );
  assert.deepEqual(
    stepCards.map((item) => item.name),
    ['加载插件', '列出目录', '运行中工具', '缺审批单 id'],
  );
  assert.equal(isApprovalToolCall(calls[3]), true);
  assert.equal(isApprovalToolCall(calls[6]), false);
  assert.equal(isRunningToolCall(calls[2]), true);
  assert.equal(isFailedToolCall(calls[0]), true);
  assert.equal(isFailedToolCall(calls[1]), false);
});

test('摘要：工具总数、去重展示名与失败数', () => {
  const summary = summarizeToolCalls([
    call({ name: '加载插件', status: 'error' }),
    call({ name: '列出目录' }),
    call({ name: '列出目录' }),
    call({ name: '查询', status: 'denied' }),
    call({ name: '', tool: 'raw_tool' }),
  ]);
  assert.equal(summary.total, 5);
  assert.deepEqual(summary.names, ['加载插件', '列出目录', '查询', 'raw_tool']);
  assert.equal(summary.failedCount, 2);
  assert.deepEqual(summarizeToolCalls(undefined), { total: 0, names: [], failedCount: 0 });
});

test('步骤状态文案：成功不重复「已完成」，失败 / 拒绝 / 中断按双语本地化', () => {
  assert.equal(toolStepStatusLabel('done', '已完成', 'zh'), null);
  assert.equal(toolStepStatusLabel('running', '执行中', 'zh'), '执行中');
  assert.equal(toolStepStatusLabel('running', '执行中', 'en'), 'Running');
  assert.equal(toolStepStatusLabel('error', '异常', 'zh'), '执行失败');
  assert.equal(toolStepStatusLabel('error', '异常', 'en'), 'Failed');
  assert.equal(toolStepStatusLabel('error', '已中断', 'zh'), '已中断');
  assert.equal(toolStepStatusLabel('denied', '已拒绝', 'zh'), '已拒绝');
  assert.equal(toolStepStatusLabel('denied', '已拒绝', 'en'), 'Denied');
  assert.equal(toolStepStatusLabel('unknown', '自定义状态', 'zh'), '自定义状态');
});

test('思考收起摘要（动态推进口径）：流式取最新非空行、settled 取全文首行、剔除加粗标记', () => {
  // 流式：摘要随最新一行推进（新行刚起始为空时保持上一行，不闪空）。
  assert.equal(latestStreamingLine('第一行\n第二行\n第三行还在输出中'), '第三行还在输出中');
  assert.equal(latestStreamingLine('第一行\n第二行\n'), '第二行');
  assert.equal(latestStreamingLine('只有一行'), '只有一行');
  assert.equal(latestStreamingLine(''), '');
  assert.equal(latestStreamingLine('  \n  '), '');

  assert.equal(firstLine('首行\n次行'), '首行');
  assert.equal(firstLine('没有换行'), '没有换行');

  // buildActivityEntries 保留思考原文（不压单行）：分段交给展开态 Markdown 渲染。
  const entries = buildActivityEntries({ thinking: '第一段\n\n第二段', toolCalls: [] });
  assert.equal(entries[0]?.kind, 'thinking');
  assert.equal(entries[0]?.text, '第一段\n\n第二段');
});

test('工具行分型与入参摘要（dsh 口径）：关键字归类、分型键取参、摘要只取首行', () => {
  assert.equal(resolveToolIconKind({ name: '运行脚本', tool: 'bash_exec' }), 'bash');
  assert.equal(resolveToolIconKind({ name: '读文档', tool: 'wharttest__doc_read' }), 'read');
  assert.equal(resolveToolIconKind({ name: '需求查询', tool: 'req_query' }), 'search');
  assert.equal(resolveToolIconKind({ name: '保存场景', tool: 'save_scenario' }), 'write');
  assert.equal(resolveToolIconKind({ name: '更新用例', tool: 'update_case' }), 'edit');
  assert.equal(resolveToolIconKind({ name: '执行程序', tool: 'run_code' }), 'code');
  assert.equal(resolveToolIconKind({ name: '子智能体', kind: 'subagent' }), 'subagent');
  assert.equal(resolveToolIconKind({ name: '自定义动作' }), 'others');

  assert.equal(deriveToolSummary({ tool: 'bash', arguments: { command: 'ls -la\nsecond', desc: 'x' } }), 'ls -la');
  assert.equal(deriveToolSummary({ tool: 'read', arguments: { file_path: 'docs/a.md' } }), 'docs/a.md');
  assert.equal(deriveToolSummary({ tool: 'search', arguments: { keyword: '登录' } }), '登录');
  assert.equal(deriveToolSummary({ name: '动作', arguments: { nested: { a: 1 }, note: '备注\n第二行' } }), '备注');
  assert.equal(deriveToolSummary({ name: '动作', arguments: { count: 3 } }), '3');
  assert.equal(deriveToolSummary({ name: '动作', arguments: {} }), '');
  assert.equal(deriveToolSummary({ name: '动作' }), '');
  assert.equal(firstLine('a\nb'), 'a');
  assert.equal(firstLine('只有一行'), '只有一行');
});

test('过程稿限高滚动体的渐隐边界：还能往哪个方向滚就显示哪个方向的渐隐', () => {
  assert.deepEqual(computeProcessScrollEdges(null), { up: false, down: false });
  assert.deepEqual(computeProcessScrollEdges(undefined), { up: false, down: false });

  const el = { scrollHeight: 500, clientHeight: 200, scrollTop: 0 } as HTMLElement;
  assert.deepEqual(computeProcessScrollEdges(el), { up: false, down: true });
  el.scrollTop = 150;
  assert.deepEqual(computeProcessScrollEdges(el), { up: true, down: true });
  el.scrollTop = 300;
  assert.deepEqual(computeProcessScrollEdges(el), { up: true, down: false });

  const short = { scrollHeight: 200, clientHeight: 200, scrollTop: 0 } as HTMLElement;
  assert.deepEqual(computeProcessScrollEdges(short), { up: false, down: false });
});

test('本轮耗时：相邻 user → assistant 时间戳配对，异常 / 缺失不显示', () => {
  assert.equal(resolveTurnDurationSeconds('2026-12-18T10:00:00Z', '2026-12-18T10:00:14Z'), 14);
  assert.equal(resolveTurnDurationSeconds('2026-12-18T10:00:00Z', '2026-12-18T10:00:00.200Z'), 1);
  assert.equal(resolveTurnDurationSeconds('2026-12-18T10:00:00Z', '2026-12-18T10:00:00Z'), null);
  assert.equal(resolveTurnDurationSeconds('2026-12-18T10:00:00Z', '2026-12-17T10:00:00Z'), null);
  assert.equal(resolveTurnDurationSeconds(undefined, '2026-12-18T10:00:14Z'), null);
  assert.equal(resolveTurnDurationSeconds('bad', '2026-12-18T10:00:14Z'), null);

  const durations = buildTurnDurationMap([
    { id: 'u1', role: 'user', timestamp: '2026-12-18T10:00:00Z' },
    { id: 'a1', role: 'assistant', timestamp: '2026-12-18T10:00:14Z' },
    { id: 'u2', role: 'user' },
    { id: 'a2', role: 'assistant', timestamp: '2026-12-18T10:00:30Z' },
    { id: 'a3', role: 'assistant', timestamp: '2026-12-18T10:00:30Z' },
  ]);
  assert.equal(durations.get('a1'), 14);
  assert.equal(durations.has('a2'), false);
  assert.equal(durations.has('a3'), false);

  assert.equal(formatElapsedSeconds(14), '14s');
  assert.equal(formatElapsedSeconds(60), '1m');
  assert.equal(formatElapsedSeconds(80), '1m 20s');
  assert.equal(formatElapsedSeconds(3660), '1h 1m');
});

test('流式计时：回合开始时间配对、已过秒数向下取整、500ms 时钟逐秒递增', () => {
  assert.equal(parseTimestampMs('2026-12-18T10:00:00Z'), Date.parse('2026-12-18T10:00:00Z'));
  assert.equal(parseTimestampMs(null), null);
  assert.equal(parseTimestampMs('bad'), null);

  const starts = buildTurnStartMap([
    { id: 'u1', role: 'user', timestamp: '2026-12-18T10:00:00Z' },
    { id: 'a1', role: 'assistant' },
    { id: 'u2', role: 'user' },
    { id: 'a2', role: 'assistant' },
  ]);
  assert.equal(starts.get('a1'), Date.parse('2026-12-18T10:00:00Z'));
  assert.equal(starts.has('a2'), false);

  assert.equal(computeElapsedSeconds(1000, 1000), 0);
  assert.equal(computeElapsedSeconds(1000, 1999), 0);
  assert.equal(computeElapsedSeconds(1000, 2000), 1);
  assert.equal(computeElapsedSeconds(1000, 2600), 1);
  assert.equal(computeElapsedSeconds(null, 2000), null);

  const hook = read('pages/chat/useChatLiveElapsed.ts');
  assert.match(hook, /const LIVE_ELAPSED_TICK_MS = 500;/);
  assert.match(hook, /window\.setInterval\(\(\) => setNowMs\(Date\.now\(\)\), LIVE_ELAPSED_TICK_MS\)/);
  assert.match(hook, /computeElapsedSeconds\(startMs, nowMs\)/);
});

test('流式有序步骤：连续思考合并、工具之后的新思考另起一步、工具只落位一次', () => {
  let steps = appendThinkingActivityStep(undefined, '第一段');
  steps = appendThinkingActivityStep(steps, '思考后续');
  assert.deepEqual(steps, [{ kind: 'thinking', text: '第一段思考后续' }]);

  const toolStart: ChatToolCall = { name: '需求查询', status: 'running', toolCallId: 'tc-1' };
  steps = upsertToolActivityStep(steps, toolStart);
  assert.deepEqual(steps[1], { kind: 'tool', toolCallId: 'tc-1' });

  // 工具执行结束卡只更新卡片，不重复追加步骤
  steps = upsertToolActivityStep(steps, { ...toolStart, status: 'done', badge: '已完成' });
  assert.equal(steps.length, 2);

  // 工具后的新思考单独成步（不再并回第一段）
  steps = appendThinkingActivityStep(steps, '\n\n工具返回后的第二段思考');
  assert.deepEqual(steps, [
    { kind: 'thinking', text: '第一段思考后续' },
    { kind: 'tool', toolCallId: 'tc-1' },
    { kind: 'thinking', text: '\n\n工具返回后的第二段思考' },
  ]);
  // 纯空白分隔符在工具后不会创建空思考步骤
  const afterTool = appendThinkingActivityStep(
    [{ kind: 'tool', toolCallId: 'tc-2' }],
    '\n\n',
  );
  assert.deepEqual(afterTool, [{ kind: 'tool', toolCallId: 'tc-2' }]);

  // 审批事件给同一步补 approvalId，保持首次出现顺序
  const pending = upsertToolActivityStep(steps, {
    name: '敏感操作',
    status: 'pending_approval',
    toolCallId: 'tc-1',
    approvalId: 'apr-1',
  });
  assert.deepEqual(pending[1], { kind: 'tool', toolCallId: 'tc-1', approvalId: 'apr-1' });
});

test('中间输出：工具事件冻结此前正文为 text 步骤并清空正文，后续正文继续累积为当前段', () => {
  const idle = {
    sending: true,
    pendingUser: null,
    streamingMessage: {
      id: 'a1',
      role: 'assistant' as const,
      content: '中间说明',
      thinking: '',
    },
    completedSession: null,
    completedSeq: 0,
  };
  let state = idle;
  // 直接驱动归约：工具事件到达时把此前正文冻结为中间输出步骤
  state = reduceTurnToolCall(state, { name: '查询', status: 'running', toolCallId: 'tc-1' });
  assert.equal(state.streamingMessage?.content, '');
  assert.deepEqual(state.streamingMessage?.activitySteps, [
    { kind: 'text', text: '中间说明' },
    { kind: 'tool', toolCallId: 'tc-1' },
  ]);
  // 工具结果卡（正文为空）不重复追加步骤；随后流式最终正文继续留在当前正文
  const afterResult = reduceTurnToolCall(state, {
    name: '查询',
    status: 'done',
    toolCallId: 'tc-1',
  });
  assert.equal(afterResult.streamingMessage?.content, '');
  assert.deepEqual(afterResult.streamingMessage?.activitySteps, [
    { kind: 'text', text: '中间说明' },
    { kind: 'tool', toolCallId: 'tc-1' },
  ]);
  const afterFinal = reduceTurnDelta(afterResult, '最终回答', '');
  assert.equal(afterFinal.streamingMessage?.content, '最终回答');
  assert.deepEqual(afterFinal.streamingMessage?.activitySteps, [
    { kind: 'text', text: '中间说明' },
    { kind: 'tool', toolCallId: 'tc-1' },
  ]);

  const merged = appendActivityTextStep(
    [{ kind: 'thinking', text: '想一想' }],
    '  先输出一段  ',
  );
  assert.deepEqual(merged, [
    { kind: 'thinking', text: '想一想' },
    { kind: 'text', text: '先输出一段' },
  ]);
  assert.deepEqual(appendActivityTextStep(merged, '继续说明'), [
    { kind: 'thinking', text: '想一想' },
    { kind: 'text', text: '先输出一段\n\n继续说明' },
  ]);
});

test('有序步骤含中间输出：思考 / 文本 / 工具按真实顺序平铺交错', () => {
  const query: ChatToolCall = {
    name: '需求查询',
    status: 'done',
    badge: '已完成',
    toolCallId: 'tc-1',
  };
  const entries = buildActivityEntries({
    steps: [
      { kind: 'thinking', text: '第一轮思考' },
      { kind: 'text', text: '先查一下' },
      { kind: 'tool', toolCallId: 'tc-1' },
      { kind: 'thinking', text: '第二轮思考' },
      { kind: 'text', text: '再核对一下' },
    ],
    toolCalls: [query],
  });
  assert.deepEqual(
    entries.map((entry) => `${entry.kind}:${entry.text ?? entry.call?.name}`),
    ['thinking:第一轮思考', 'text:先查一下', 'tool:需求查询', 'thinking:第二轮思考', 'text:再核对一下'],
  );
});

test('有序步骤渲染：思考片段与工具按真实顺序交错，审批卡不进入主线', () => {
  const query: ChatToolCall = {
    name: '需求查询',
    status: 'done',
    badge: '已完成',
    toolCallId: 'tc-1',
  };
  const approval: ChatToolCall = {
    name: '敏感操作',
    status: 'pending_approval',
    badge: '待审批',
    approvalId: 'apr-1',
    toolCallId: 'tc-3',
  };
  const split: ChatToolCall = {
    name: '需求拆解',
    status: 'done',
    badge: '已完成',
    toolCallId: 'tc-2',
  };
  const entries = buildActivityEntries({
    steps: [
      { kind: 'thinking', text: '用户要拆需求' },
      { kind: 'tool', toolCallId: 'tc-1' },
      { kind: 'thinking', text: '工具返回后继续思考' },
      { kind: 'tool', toolCallId: 'tc-2' },
      { kind: 'tool', toolCallId: 'tc-3' },
      { kind: 'thinking', text: '输出前的收尾思考' },
    ],
    // 旧的汇总 thinking 在有 activitySteps 时不再被当成一段整体展示
    thinking: '绝不应出现的合并思考',
    toolCalls: [query, approval, split],
  });
  assert.deepEqual(
    entries.map((entry) => (entry.kind === 'thinking' ? `思考:${entry.text}` : `工具:${entry.call?.name}`)),
    [
      '思考:用户要拆需求',
      '工具:需求查询',
      '思考:工具返回后继续思考',
      '工具:需求拆解',
      '思考:输出前的收尾思考',
    ],
  );
  assert.deepEqual(
    entries.filter((entry) => entry.kind === 'tool').map((entry) => entry.callIndex),
    [0, 2],
  );
  // 未记录进步骤的工具卡兜底补在末尾
  const fallbackTail = buildActivityEntries({
    steps: [{ kind: 'tool', toolCallId: 'tc-1' }],
    toolCalls: [query, split],
  });
  assert.deepEqual(
    fallbackTail.map((entry) => entry.call?.name),
    ['需求查询', '需求拆解'],
  );
  // 旧消息没有 activitySteps：回退成一条思考 + 工具列表
  const legacy = buildActivityEntries({
    thinking: '旧消息只有合并思考',
    toolCalls: [query, split],
  });
  assert.deepEqual(
    legacy.map((entry) => (entry.kind === 'thinking' ? `思考:${entry.text}` : `工具:${entry.call?.name}`)),
    ['思考:旧消息只有合并思考', '工具:需求查询', '工具:需求拆解'],
  );
});

test('中英文案成对：思考 / 生成中 / 回合收起头（已完成·用时·失败）/ 状态', () => {
  assert.equal(CHAT_ACTIVITY_COPY.zh.thinking, '思考');
  assert.equal(CHAT_ACTIVITY_COPY.en.thinking, 'Thinking');
  assert.equal(CHAT_ACTIVITY_COPY.zh.generating, '正在生成回复...');
  assert.equal(CHAT_ACTIVITY_COPY.en.generating, 'Generating reply...');
  // dsh 回合折叠头口径：「已完成」在最外层，用时几分几秒跟在后面。
  assert.equal(CHAT_ACTIVITY_COPY.zh.done, '已完成');
  assert.equal(CHAT_ACTIVITY_COPY.en.done, 'Completed');
  assert.equal(CHAT_ACTIVITY_COPY.zh.duration('1m 20s'), '用时 1m 20s');
  assert.equal(CHAT_ACTIVITY_COPY.en.duration('1m 20s'), 'took 1m 20s');
  assert.equal(CHAT_ACTIVITY_COPY.zh.failedCount(1), '1 失败');
  assert.equal(CHAT_ACTIVITY_COPY.en.failedCount(1), '1 failed');
});

test('组件接线（dsh 口径）：流式默认展开 / 结束自动收起 / 思考行扫光与横滚 / 过程体限高渐隐 / 审批卡常显 / 两处消息区共用', () => {
  const section = read('pages/chat/ChatActivitySection.tsx');
  assert.match(section, /const \[open, setOpen\] = useState\(streaming\)/, '流式阶段默认展开过程稿，历史消息默认收起');
  assert.match(section, /import \{ ChatShimmer \} from '\.\/ChatShimmer';/, '扫光组件收口在共享 ChatShimmer');
  assert.match(
    section,
    /const capped = open && !isLive;/,
    '展开且回合已结束才限高（dsh 分组体口径：流式中不限高）',
  );
  assert.match(
    section,
    /computeProcessScrollEdges\(el\)/,
    '限高体的渐隐边界按滚动位置计算',
  );
  assert.match(
    section,
    /capped && scrollEdges\.up \? ' fade-top' : ''/,
    '还能向上滚时显示顶部渐隐',
  );
  assert.match(
    section,
    /capped && scrollEdges\.down \? ' fade-bottom' : ''/,
    '还能向下滚时显示底部渐隐',
  );
  assert.match(
    section,
    /latestStreamingLine\(text\)/,
    '流式思考收起摘要取最新一行（随输出动态推进，右缘渐隐处滑入）',
  );
  assert.match(section, /firstLine\(text\)/, 'settled 思考收起摘要取全文首行');
  assert.match(section, /replaceAll\('\*\*', ''\)/, '收起摘要剔除加粗标记（dsh 口径）');
  assert.match(
    section,
    /data-streaming=\{autoScroll \|\| undefined\}/,
    '流式思考行右缘 48px 渐隐随流式尾部启用',
  );
  assert.match(
    section,
    /<ChatShimmer active=\{autoScroll\} className="chat-activity-title-box">/,
    '思考行标题与收起摘要在同一段扫光里（dsh DisclosureRow 口径）',
  );
  assert.match(section, /import \{ ChatMarkdown \} from '\.\/ChatMarkdown';/, '过程稿中间输出复用 Markdown 渲染');
  assert.match(
    section,
    /if \(entry\.kind === 'text'\) \{\s*return \(\s*<div key=\{entry\.key\} className="chat-activity-output">\s*<ChatMarkdown content=\{entry\.text \|\| ''\} \/>/,
    '中间输出与思考 / 工具同层按顺序平铺渲染',
  );
  assert.match(section, /className=\{`chat-activity-thought\$\{open \? ' is-open' : ''\}`\}/, '思考行展开态由 is-open 标记');
  assert.match(
    section,
    /\{open \? \(\s*<div\s+ref=\{bodyRef\}\s+className=\{`chat-activity-body\$\{capped \? ' is-capped' : ''\}/,
    '过程体展开态挂限高类（is-capped）',
  );
  assert.match(section, /\{entries\.map\(\(entry\) => renderEntry\(entry\)\)\}/, '过程稿直接平铺有序步骤');
  assert.doesNotMatch(section, /renderRound|chat-activity-round/, '不再渲染重复的轮次汇总行');
  assert.match(section, /className="chat-activity-thought-body"/, '思考行点开展开缩进全文');
  assert.match(section, /chat-activity-thought-preview/, '思考行收起时单行摘要预览');
  assert.match(section, /<RowLeading idleIcon=/, '行首图标盒（dsh DisclosureRow 口径：悬停换箭头）');
  const thoughtHead = /className="chat-activity-row-head"[\s\S]*?<\/Button>/.exec(section)?.[0] ?? '';
  assert.match(thoughtHead, /chat-activity-thought-preview/, '收起摘要位于思考行按钮内（与标题同段扫光）');
  assert.doesNotMatch(
    thoughtHead,
    /<>/,
    '思考行按钮子项不包 Fragment：antd Button 会为 Fragment 再套一层 span，标题落不进 flex 行导致错位',
  );
  assert.match(section, /className="chat-activity-output"/, '中间输出段落容器');
  assert.match(section, /approvalCards\.length > 0/, '审批卡单独渲染且不参与收起');
  assert.doesNotMatch(section, /if \(isLive\) setOpen\(false\)/, '步骤不再因进入实时阶段而自动展开');
  assert.match(section, /chat-activity-live-head/, '尚无步骤时仍渲染顶部耗时计时行');
  assert.match(
    section,
    /useLiveElapsedSeconds\(Boolean\(streaming\), startedAtMs\)/,
    '耗时计时收在过程组件内部，按流式状态实时递增',
  );
  assert.match(
    section,
    /const effectiveDurationSeconds = streaming \? liveElapsedSeconds : durationSeconds;/,
    '流式用实时计时，结束后切服务端最终耗时',
  );
  assert.match(section, /export function ChatGeneratingStatus/, '导出带星标图标的统一生成状态行');
  assert.match(
    section,
    /<ChatGeneratingStatus\s+language=\{language\}\s+text=\{queueAhead != null \? copy\.queued\(queueAhead\) : undefined\}\s*\/>/,
    '执行过程生成阶段复用同一生成状态行（排队中时换成排队文案）',
  );
  assert.match(
    section,
    /<ChatShimmer active=\{isLive\} className="chat-activity-head-shimmer">/,
    '过程稿摘要头在流式阶段整行扫光（dsh 过程分组头口径）',
  );
  assert.match(
    section,
    /if \(isLive\) return '';/,
    '流式收起头只报实时用时（不显示「已完成」）',
  );
  assert.match(
    section,
    /const parts = \[copy\.done\];/,
    '收起头以「已完成」在最外层（dsh TurnProcessNodeView 口径）',
  );
  assert.doesNotMatch(
    section,
    /copy\.toolSummary|copy\.thinkingSummary|summary\.names/,
    '工具数与工具名列表不再上收起头（dsh 无此信息，细节留给展开态）',
  );
  assert.match(
    section,
    /if \(streaming && !wasStreamingRef\.current\) \{\s*userToggledRef\.current = false;\s*setOpen\(true\);/,
    '进入流式阶段自动展开过程稿',
  );
  assert.match(
    section,
    /if \(wasStreamingRef\.current && !streaming && !userToggledRef\.current\) \{[\s\S]*?setOpen\(false\);/,
    '未手动操作时输出结束自动收起过程稿',
  );
  assert.match(section, /const userToggledRef = useRef\(false\)/, '记录用户手动展开/收起');
  assert.ok(
    (section.match(/markUserToggled/g) ?? []).length >= 4,
    '过程稿头、思考行与工具步骤的点击都计入用户手动操作',
  );
  assert.match(
    section,
    /buildActivityEntries\(\{ steps: activitySteps, thinking, toolCalls \}\)/,
    '按有序步骤构造执行时间线',
  );
  assert.doesNotMatch(
    section,
    /renderLiveCurrent|liveCurrentMode|chat-activity-live-current/,
    '流式中手动收起后不再继续输出后续步骤行',
  );
  assert.doesNotMatch(section, /LoaderCircle|isRunningToolCall/, '工具行不再用转圈 spinner 表达运行态（扫光替代）');

  const full = read('pages/chat/ChatPage.messages.tsx');
  assert.match(full, /<ChatActivitySection/, '完整对话页使用统一执行过程');
  assert.match(full, /activitySteps=\{message\.activitySteps\}/, '完整对话页传入有序执行步骤');
  assert.match(
    full,
    /layout=\{cardLayout === 'step' \? 'step' : 'card'\}/,
    '审批卡与步骤卡分别按布局渲染',
  );
  assert.match(full, /buildTurnDurationMap\(visibleMessages\)/, '完整对话页按时间戳计算本轮耗时');
  assert.match(full, /buildTurnStartMap\(visibleMessages\)/, '完整对话页配对回合开始时间');
  assert.match(
    full,
    /startedAtMs=\{isStreaming \? liveTurnStartMs : null\}/,
    '流式消息传入计时起点',
  );
  assert.match(
    full,
    /durationSeconds=\{turnDurations\.get\(message\.id\) \?\? null\}/,
    '结束后展示服务端落盘耗时',
  );
  assert.match(
    full,
    /<GeneratingMessage\s+language=\{language\}\s+startedAtMs=\{liveTurnStartMs\}\s+queueAhead=\{streamingMessage\?\.queueAhead \?\? null\}\s*\/>/,
    '开场占位传入计时起点与排队位置',
  );
  assert.match(
    full,
    /toolCalls=\{\[\]\}\s+streaming\s+hasContent=\{false\}\s+variant="full"\s+language=\{language\}\s+startedAtMs=\{startedAtMs\}\s+queueAhead=\{queueAhead\}/,
    '开场占位复用耗时计时行 + 生成状态行',
  );
  assert.doesNotMatch(full, /chat-typing|生成中…/, '不再使用三点气泡与「生成中…」脚注');
  assert.doesNotMatch(full, /ChatThinkingBlock|ChatToolCallsSection/, '不再使用旧的分块组件');
  const quick = read('host/quickchat/QuickChatWidget.messages.tsx');
  assert.match(quick, /<ChatActivitySection/, '快捷对话抽屉使用同一组件');
  assert.match(quick, /activitySteps=\{msg\.activitySteps\}/, '快捷对话抽屉传入有序执行步骤');
  assert.match(quick, /buildTurnDurationMap\(renderedMessages\)/, '快捷对话同口径计算本轮耗时');
  assert.match(quick, /buildTurnStartMap\(renderedMessages\)/, '快捷对话配对回合开始时间');
  assert.match(
    quick,
    /startedAtMs=\{isStreaming \? liveTurnStartMs : null\}/,
    '快捷对话流式消息传入计时起点',
  );
  assert.match(
    quick,
    /durationSeconds=\{turnDurations\.get\(msg\.id\) \?\? null\}/,
    '快捷对话结束后展示服务端落盘耗时',
  );
  assert.match(
    quick,
    /toolCalls=\{\[\]\}\s+streaming\s+hasContent=\{false\}\s+variant="quick"\s+language=\{language\}\s+startedAtMs=\{liveTurnStartMs\}\s+queueAhead=\{streamingMessage\?\.queueAhead \?\? null\}/,
    '快捷对话开场同样显示耗时计时行与生成状态',
  );
  assert.doesNotMatch(quick, /qc-msg-typing|t\.thinking/, '快捷对话不再使用旧文案占位');
  const quickCopy = read('host/quickchat/QuickChatWidget.copy.ts');
  assert.doesNotMatch(quickCopy, /thinking:\s*'(正在生成…|Generating…)'/, '旧生成中文案已移除');
  assert.doesNotMatch(quick, /ChatThinkingBlock|ChatToolCallsSection/, '快捷对话不再使用旧的分块组件');

  const card = read('pages/chat/ChatApprovalActions.tsx');
  assert.match(card, /layout\?: 'card' \| 'step'/, '工具卡支持步骤形态');
  assert.match(card, /isStep \? 'chat-step' : 'chat-apr-card'/, '步骤形态无独立卡片外壳');
  assert.match(card, /const running = isRunningToolCall\(call\);/, '工具行运行态判定收口在共享规则');
  assert.match(card, /<AppIcon icon=\{Wrench\} size=\{14\} \/>/, '工具行图标统一为小扳手（用户裁决，不再按分型换图标）');
  assert.doesNotMatch(card, /STEP_ICONS|resolveToolIconKind/, '分型图标表已从工具卡移除（分型仅剩入参摘要取键用）');
  assert.match(card, /const stepSummary = isStep \? deriveToolSummary\(call\) : '';/, '工具行收起摘要取自入参（dsh 摘要口径）');
  assert.match(card, /<ChatShimmer active=\{running\} className="chat-step-summary-box">/, '运行中的工具行整行扫光');
  assert.match(card, /chat-tool-io/, '步骤行展开为 IN/OUT 卡（dsh ioCard 口径）');
  assert.match(card, /chat-tool-io-label/, 'IN/OUT 卡带侧栏标签');
  assert.match(card, /data-error=\{isFailedToolCall\(call\) \|\| undefined\}/, '失败调用的输出文本染红（dsh error 口径）');
  assert.match(card, /hasStepDetails = Boolean\(showProgress \|\| stepArgsText \|\| call\.output \|\| stepImages\)/, '有入参 / 输出 / 进度 / 截图的步骤行才可展开');
  assert.match(
    card,
    /const stepStatus = isStep && !running \? toolStepStatusLabel/,
    '运行态不再显示「执行中」文案（扫光替代），失败 / 拒绝状态保留可见文案',
  );
  assert.match(card, /formatToolArguments\(call\.arguments\)/, 'IN 卡内容来自工具入参');
  assert.match(card, /input: '入参'/, 'IN/OUT 标签双语文案（zh）');
  assert.match(card, /input: 'Input'/, 'IN/OUT 标签双语文案（en）');

  const css = read('pages/chat/ChatActivitySection.css');
  assert.match(
    css,
    /\.chat-activity-thought-preview \{[\s\S]*?overflow:\s*hidden;[\s\S]*?text-overflow:\s*ellipsis;/,
    'settled 思考摘要为首行省略号截断（dsh summary 口径）',
  );
  assert.match(
    css,
    /\.chat-activity-thought-preview\[data-streaming\] \{[\s\S]*?text-overflow:\s*clip;[\s\S]*?mask-image: linear-gradient\(to right, black calc\(100% - 48px\), transparent\);/,
    '流式思考摘要右缘 48px 渐隐 + 硬裁不出省略号（dsh summary[data-streaming] 口径）',
  );
  assert.doesNotMatch(
    css,
    /chat-activity-thinking-scroll|chat-activity-thinking-text/,
    '思考行横向滚动容器样式已随 dsh 原生摘要行为移除',
  );
  assert.match(
    css,
    /\.chat-activity-body\.is-capped \{[\s\S]*?max-height:\s*min\(400px, 50vh\);[\s\S]*?overflow-y:\s*auto;[\s\S]*?scrollbar-gutter:\s*stable;/,
    '收起后再展开的过程体按 dsh 分组体口径限高竖向滚动',
  );
  assert.match(
    css,
    /\.chat-activity-body\.fade-top \{\s*mask-image: linear-gradient\(to bottom, transparent 0, black 24px, black 100%\);/,
    '限高体顶部 24px 渐隐',
  );
  assert.match(
    css,
    /\.chat-activity-body\.fade-bottom \{\s*mask-image: linear-gradient\(to bottom, black 0, black calc\(100% - 24px\), transparent 100%\);/,
    '限高体底部 24px 渐隐',
  );
  assert.match(
    css,
    /\.chat-activity \.chat-activity-head\.ant-btn \{[\s\S]*?height:\s*33px;[\s\S]*?border-bottom:\s*0\.5px solid var\(--border\);/,
    '过程稿摘要头为 dsh 回合折叠头样式（33px 行 + 0.5px 下缘线）',
  );
  assert.match(
    css,
    /\.chat-activity-thought-body \{[\s\S]*?padding:\s*4px 0 4px 22px;/,
    '展开后的思考全文缩进到标题文字下（dsh thinkBody 口径）',
  );
  const thoughtBodyRule = /\.chat-activity-thought-body \{[\s\S]*?\n\}/.exec(css)?.[0] ?? '';
  assert.doesNotMatch(thoughtBodyRule, /max-height/, '思考全文不再自带限高（竖向滚动由过程体承载）');
  assert.match(
    css,
    /\.chat-activity-thought-preview \{[\s\S]*?line-height:\s*20px;/,
    '收起的思考行仍为 24px 单行摘要',
  );
  assert.match(css, /\.chat-activity-leading \{[\s\S]*?width:\s*16px;/, '行首图标盒为 16px（dsh leading 口径）');
  assert.match(
    css,
    /\.chat-activity-row-head:hover \.chat-activity-leading-idle[\s\S]*?opacity:\s*0;/,
    '思考行悬停时业务图标淡出换箭头',
  );
  assert.match(
    css,
    /\.chat-activity-step \.chat-step\[open\] > summary \.chat-activity-leading-chevron--open \{[^}]*?opacity:\s*1;/,
    '工具步骤行展开后固定显示向上箭头',
  );
  assert.match(
    css,
    /\.chat-step:not\(\[open\]\) > summary:hover \.chat-activity-leading-chevron:not\(\.chat-activity-leading-chevron--open\) \{[^}]*?opacity:\s*1;/,
    '收起态悬停只点亮向下箭头（向上箭头被 :not 排除，修双箭头叠影）',
  );
  assert.match(css, /\.chat-activity-output \{/, '中间输出段落样式');
  assert.doesNotMatch(css, /chat-activity-live-current/, '不再残留进行中当前步骤行样式');
  assert.doesNotMatch(css, /chat-activity-spin/, '转圈 spinner 样式已随 dsh 扫光口径移除');
  const generatingIconRule = /\.chat-activity-generating-icon \{[\s\S]*?\n\}/.exec(css)?.[0] ?? '';
  assert.match(generatingIconRule, /width:\s*14px;/, '生成图标与步骤图标同宽，文案左缘一致');
  assert.match(css, /@keyframes chat-generating-twinkle/, '生成星标呼吸微闪动效');
  assert.match(
    css,
    /@media \(prefers-reduced-motion: no-preference\) \{\s*\.chat-activity-generating-icon \.ic \{\s*animation: chat-generating-twinkle/,
    '动效只在允许动态效果时播放',
  );
  assert.match(
    css,
    /@media \(prefers-reduced-motion: reduce\) \{[\s\S]*?\.chat-activity-leading-idle,[\s\S]*?transition:\s*none;/,
    '减弱动效偏好下行首图标切换不做过渡',
  );
  assert.match(css, /\.chat-activity-live-head \{/, '开场计时行样式');
  assert.doesNotMatch(css, /chat-generating-standalone/, '独立占位类已收口到计时行 + 生成行');
  assert.match(
    css,
    /\.chat-activity \.chat-activity-head\.ant-btn:hover:not\(:disabled\):not\(\.ant-btn-disabled\)[\s\S]*?background:\s*transparent;[\s\S]*?box-shadow:\s*none;/,
    '悬停/聚焦摘要头不出现背景框或焦点框',
  );
  assert.match(
    css,
    /\.chat-activity \.chat-activity-row-head\.ant-btn:focus-visible \{\s*outline:\s*none;\s*box-shadow:\s*none;/,
    '思考行焦点也不出现方框',
  );
  assert.doesNotMatch(css, /\.chat-typing|\.qc-msg-typing/, '旧三点气泡样式不再残留于活动样式');
  assert.match(
    css,
    /\.chat-activity \.ant-btn \.ant-wave \{\s*display:\s*none;/,
    'chat 区按钮禁用 antd wave（整行按钮上会闪框框）',
  );
  assert.match(
    css,
    /\.chat-activity-title-box \{[\s\S]*?flex:\s*1 1 auto;[\s\S]*?min-width:\s*0;/,
    '思考行标题盒可收缩：内层摘要 max-content 不得撑破行宽',
  );
  const rowHeadRule = /\.chat-activity \.chat-activity-row-head\.ant-btn \{[\s\S]*?\n\}/.exec(css)?.[0] ?? '';
  assert.match(rowHeadRule, /overflow:\s*hidden;/, '思考行自身裁剪横向溢出（dsh .row 口径）');
  assert.match(
    rowHeadRule,
    /gap:\s*0;/,
    '思考行按钮归零 antd v6 默认 icon gap（否则行首图标盒与内容被推开、与摘要头行错位）',
  );
  const durationRule = /\.chat-activity-duration \{[\s\S]*?\n\}/.exec(css)?.[0] ?? '';
  assert.match(durationRule, /font-variant-numeric:\s*tabular-nums;/, '计时数字等宽防止跳动');
  assert.doesNotMatch(
    durationRule,
    /font-family|font-size/,
    '用时与「已完成」同字体同字号（用户裁决：收起头整行字体统一）',
  );
  assert.match(
    css,
    /\.chat-activity-body\.is-capped \{[\s\S]*?overflow-x:\s*hidden;/,
    '限高过程体禁横向滚动条',
  );
  assert.match(
    css,
    /\.chat-activity \.chat-activity-head\.ant-btn:hover:not\(:disabled\):not\(\.ant-btn-disabled\)[\s\S]*?border:\s*0;[\s\S]*?border-bottom:\s*0\.5px solid var\(--border\);/,
    '悬停/聚焦/按下都钉回下缘线（antd v6 hover 会整段重置 border）',
  );
  assert.doesNotMatch(css, /#[0-9a-fA-F]{3,8}\b|rgba?\(|hsla?\(/, '样式只用主题 Token');

  const shimmerCss = read('pages/chat/ChatShimmer.css');
  assert.match(
    shimmerCss,
    /mask-image: linear-gradient\(105deg, transparent 0%, black 40% 60%, transparent 100%\);/,
    '扫光 mask 为 dsh 的 105° 斜向渐变',
  );
  assert.match(
    shimmerCss,
    /animation-duration:\s*1\.5s;[\s\S]*?animation-timing-function:\s*steps\(48, end\);/,
    '扫光 1.5s steps(48) 步进感（dsh 口径）',
  );
  assert.match(
    shimmerCss,
    /@media \(prefers-reduced-motion: reduce\) \{[\s\S]*?\.chat-shimmer-decoration \{\s*display:\s*none;/,
    '减弱动效偏好下扫光副本整体隐藏',
  );
  assert.match(
    shimmerCss,
    /color: color-mix\(in srgb, var\(--text-1\) 30%, transparent\);/,
    '扫光高亮色引用语义 Token 的 color-mix（亮色 30%）',
  );
  assert.doesNotMatch(shimmerCss, /#[0-9a-fA-F]{3,8}\b|rgba?\(|hsla?\(/, '扫光样式只用主题 Token');
});

test('WHTEST-2645: 流式计时起点取服务端时间戳与本地点击时刻的较早者', () => {
  // 服务端注册被拖慢（建会话 / 落盘、并发闸门排队）：锚点不得后移——否则 start 事件晚到时
  // 显示秒数跳回重数，「点击 → 服务端真正开跑」的真实等待被从计时里抹掉。
  assert.equal(pickLiveTurnStartMs(1_000_000, 500_000), 500_000);
  // 断线接回 / 刷新恢复：本地钟（页面打开时刻）晚于服务端时间戳，min 仍落到服务端口径。
  assert.equal(pickLiveTurnStartMs(500_000, 1_000_000), 500_000);
  // 缺任一侧回退到另一侧；两侧都缺为 null（由调用方的本地起表兜底）。
  assert.equal(pickLiveTurnStartMs(null, 500_000), 500_000);
  assert.equal(pickLiveTurnStartMs(500_000, null), 500_000);
  assert.equal(pickLiveTurnStartMs(undefined, 500_000), 500_000);
  assert.equal(pickLiveTurnStartMs(500_000, undefined), 500_000);
  assert.equal(pickLiveTurnStartMs(null, null), null);
  assert.equal(pickLiveTurnStartMs(undefined, undefined), null);

  // 两个宿主的 liveTurnStartMs 都走这一个收口（不是各写一份取锚逻辑）。
  const full = read('pages/chat/ChatPage.messages.tsx');
  const quick = read('host/quickchat/QuickChatWidget.messages.tsx');
  assert.match(full, /pickLiveTurnStartMs\(paired, localMs\)/, '完整对话页起表锚点走共享收口');
  assert.match(quick, /pickLiveTurnStartMs\(paired, localMs\)/, '快捷对话起表锚点走共享收口');
});
