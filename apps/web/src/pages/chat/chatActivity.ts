/**
 * 助手回合「执行过程」的纯规则（零依赖叶子模块，apps/web/tests 用 node:test 直接驱动）。
 *
 * agent 循环里思考与工具调用交替出现，界面不再分开展示成两块，而是收在同一条执行过程里：
 * - 生成中（尚无正文或仍有工具在跑）：展开为串行步骤——思考单行横向滚动，工具调用沿竖线排列；
 * - 最终输出后默认收起为摘要（耗时 + 已调用工具概览），点击展开；
 * - 审批卡（待审批 / AI 审批中 / 已失效）始终可见，不参与折叠。
 */
import type { Language } from '../../host/ThemeProvider';
import type { ChatActivityStep, ChatToolCall } from './ChatPage.types';

export interface ActivityToolCallFields {
  name?: string;
  tool?: string;
  status?: string;
  badge?: string;
  approvalId?: string;
  approvalDecision?: string;
  approvalReason?: string;
  approvalSource?: string;
  kind?: string;
  progressText?: string;
}

/** 审批卡判定：pending（带审批单 id）、AI 自动审批中或已失效，与 useApprovalCountdown 的判定同一口径。 */
export function isApprovalToolCall<T extends ActivityToolCallFields>(call: T): boolean {
  const status = String(call.status || '').trim();
  if (status === 'expired' || status === 'ai_reviewing') return true;
  return status === 'pending_approval' && Boolean(call.approvalId);
}

/** 运行中的工具调用：执行是当前回合的动作点，生成阶段需要持续可见。 */
export function isRunningToolCall<T extends ActivityToolCallFields>(call: T): boolean {
  return String(call.status || '').trim() === 'running';
}

/** 失败口径：异常 / 被拒绝 / 中断都计入摘要里的「N 失败」。 */
export function isFailedToolCall<T extends ActivityToolCallFields>(call: T): boolean {
  const status = String(call.status || '').trim();
  return status === 'error' || status === 'failed' || status === 'denied' || status === 'interrupted';
}

export interface SplitToolCallsForActivityResult<T extends ActivityToolCallFields> {
  /** 始终可见的审批卡（待审批 / AI 审批中 / 已失效）。 */
  approvalCards: T[];
  /** 按执行顺序进入过程时间线的步骤（含运行中、已完成、异常）。 */
  stepCards: T[];
}

export function splitToolCallsForActivity<T extends ActivityToolCallFields>(
  toolCalls: readonly T[] | undefined,
): SplitToolCallsForActivityResult<T> {
  const approvalCards: T[] = [];
  const stepCards: T[] = [];
  for (const call of toolCalls ?? []) {
    if (isApprovalToolCall(call)) approvalCards.push(call);
    else stepCards.push(call);
  }
  return { approvalCards, stepCards };
}

export interface ActivityRenderEntry {
  kind: 'thinking' | 'tool' | 'text';
  key: string;
  /** kind=thinking 时的单行思考文本；kind=text 时为中间输出正文。 */
  text?: string;
  /** kind=tool 时对应的工具卡与它在 toolCalls 里的下标（审批卡不进入过程主线）。 */
  call?: ChatToolCall;
  callIndex?: number;
}

/**
 * 构造按真实时间顺序排列的执行过程条目：
 * - 有 activitySteps（新消息 / 流式归约结果）时严格按步骤顺序渲染思考与工具交错；
 * - 步骤里引用的工具卡从 toolCalls 解析；未被步骤记录的非审批工具卡补在末尾（旧事件 / 插件兜底）；
 * - 旧消息没有 activitySteps 时回退为一条思考 + 工具卡列表。
 */
export function buildActivityEntries({
  steps,
  thinking,
  toolCalls,
}: {
  steps?: readonly ChatActivityStep[] | null;
  thinking?: string | null;
  toolCalls?: readonly ChatToolCall[] | null;
}): ActivityRenderEntry[] {
  const calls = toolCalls ?? [];
  const entries: ActivityRenderEntry[] = [];
  const usedCallIndexes = new Set<number>();

  const pushThinking = (raw: string) => {
    // 保留原文（含换行分段）：收起摘要由组件按 dsh 口径取段落首行，展开全文按 Markdown 渲染分段。
    const text = String(raw ?? '');
    if (!text.trim()) return;
    entries.push({ kind: 'thinking', key: `thinking-${entries.length}`, text });
  };
  const pushText = (raw: string) => {
    const text = String(raw || '').trim();
    if (!text) return;
    entries.push({ kind: 'text', key: `output-${entries.length}`, text });
  };
  const pushTool = (call: ChatToolCall, index: number) => {
    if (usedCallIndexes.has(index) || isApprovalToolCall(call)) return;
    usedCallIndexes.add(index);
    const key = call.toolCallId
      ? `tool-${call.toolCallId}`
      : call.approvalId
        ? `tool-${call.approvalId}`
        : `tool-${index}`;
    entries.push({ kind: 'tool', key, call, callIndex: index });
  };

  const list = Array.isArray(steps) && steps.length > 0 ? steps : null;
  if (list) {
    for (const step of list) {
      if (step.kind === 'thinking') {
        pushThinking(step.text);
        continue;
      }
      if (step.kind === 'text') {
        pushText(step.text);
        continue;
      }
      const idx = calls.findIndex(
        (call, i) =>
          !usedCallIndexes.has(i) &&
          ((Boolean(step.toolCallId) &&
            (call.toolCallId === step.toolCallId || call.approvalId === step.toolCallId)) ||
            (Boolean(step.approvalId) && call.approvalId === step.approvalId)),
      );
      if (idx >= 0) pushTool(calls[idx], idx);
    }
    calls.forEach((call, index) => pushTool(call, index));
    return entries;
  }

  if (thinking) pushThinking(thinking);
  calls.forEach((call, index) => pushTool(call, index));
  return entries;
}

export interface ActivityToolSummary {
  total: number;
  /** 去重后的工具展示名（按首次出现顺序）。 */
  names: string[];
  failedCount: number;
}

export function summarizeToolCalls<T extends ActivityToolCallFields>(
  toolCalls: readonly T[] | undefined,
): ActivityToolSummary {
  const calls = toolCalls ?? [];
  const names: string[] = [];
  const seen = new Set<string>();
  let failedCount = 0;
  for (const call of calls) {
    const name = String(call.name || call.tool || '').trim();
    if (name && !seen.has(name)) {
      seen.add(name);
      names.push(name);
    }
    if (isFailedToolCall(call)) failedCount += 1;
  }
  return { total: calls.length, names, failedCount };
}

/** 文本的第一行（dsh 行摘要口径：摘要行只取首行）。 */
export function firstLine(text: string): string {
  const newline = text.indexOf('\n');
  return newline === -1 ? text : text.slice(0, newline);
}

/**
 * 流式思考的收起摘要（动态推进口径）：取最新一个非空行——新内容随流式不断把这一行写长、
 * 在右缘渐隐处滑入，视觉上类似横向滚动推进；新行刚起始为空时保持上一行不闪空。
 * （wharttest 的思考文本多为单换行分段，dsh 的「段落首行」算法会一直钉在第一行，故改用本口径。）
 */
export function latestStreamingLine(text: string): string {
  const lines = String(text ?? '').split('\n');
  for (let index = lines.length - 1; index >= 0; index -= 1) {
    const line = lines[index].trim();
    if (line !== '') return line;
  }
  return '';
}

/** 工具行图标分型（参考 dsh 的 variant 口径，只决定图标外观，不影响行为）。 */
export type ToolIconKind = 'bash' | 'read' | 'search' | 'write' | 'edit' | 'code' | 'subagent' | 'others';

/** 工具名（tool id 或展示名）按关键字归类的优先级顺序：先命中先归类。 */
const TOOL_ICON_KEYWORDS: readonly (readonly [ToolIconKind, readonly string[]])[] = [
  ['code', ['code']],
  ['bash', ['bash', 'shell', 'command', 'exec', 'script', 'terminal', 'cli']],
  ['edit', ['edit', 'update', 'patch', 'modify', 'rename', 'replace']],
  ['write', ['write', 'create', 'save', 'add', 'import', 'upload', 'publish']],
  ['search', ['search', 'query', 'grep', 'find', 'list', 'lookup', 'scan', 'analyze', 'review', 'report', 'stats']],
  ['read', ['read', 'doc', 'file', 'fetch', 'load', 'browse', 'open', 'view', 'detail', 'get']],
];

export function resolveToolIconKind(call: { name?: string; tool?: string; kind?: string }): ToolIconKind {
  if (String(call.kind || '').trim() === 'subagent') return 'subagent';
  const raw = String(call.tool || call.name || '').toLowerCase();
  for (const [kind, keywords] of TOOL_ICON_KEYWORDS) {
    if (keywords.some((keyword) => raw.includes(keyword))) return kind;
  }
  return 'others';
}

/** 各分型收起摘要优先取的入参键（对齐 dsh SUMMARY_KEYS；键名大小写不敏感）。 */
const TOOL_SUMMARY_KEYS: Record<ToolIconKind, readonly string[]> = {
  bash: ['description', 'command', 'script'],
  read: ['path', 'file_path', 'url', 'docid', 'id', 'name'],
  search: ['query', 'pattern', 'keyword', 'url', 'name'],
  write: ['path', 'file_path', 'title', 'name'],
  edit: ['path', 'file_path', 'title', 'name'],
  code: ['description'],
  subagent: ['prompt', 'description', 'task'],
  others: [],
};

function pickStringArg(args: Record<string, unknown>, keys: readonly string[]): string | undefined {
  const lowered = new Map<string, unknown>();
  for (const [key, value] of Object.entries(args)) lowered.set(key.toLowerCase(), value);
  for (const key of keys) {
    const value = lowered.get(key);
    if (typeof value === 'string' && value.trim() !== '') return value;
  }
  return undefined;
}

/**
 * 工具行收起摘要（dsh 口径）：按分型键取首个字符串入参的首行，没有匹配键时回退第一个字符串值；
 * 没有任何可用入参返回空串（行只剩工具名，不渲染分隔点与摘要）。
 */
export function deriveToolSummary(call: {
  name?: string;
  tool?: string;
  kind?: string;
  arguments?: Record<string, unknown> | null;
}): string {
  const args = call.arguments;
  if (!args || typeof args !== 'object' || Array.isArray(args)) return '';
  const entries = Object.values(args);
  if (entries.length === 0) return '';
  const picked = pickStringArg(args, TOOL_SUMMARY_KEYS[resolveToolIconKind(call)]);
  if (picked !== undefined) return firstLine(picked.trim());
  for (const value of entries) {
    if (typeof value === 'string' && value.trim() !== '') return firstLine(value.trim());
    if (typeof value === 'number' || typeof value === 'boolean') return String(value);
  }
  return '';
}

/** 过程稿限高滚动体的上下渐隐边界（dsh 口径：能向上/向下滚才显示对应渐隐）。 */
export interface ProcessScrollEdges {
  up: boolean;
  down: boolean;
}

export function computeProcessScrollEdges(el: HTMLElement | null | undefined): ProcessScrollEdges {
  if (!el) return { up: false, down: false };
  const maxScroll = el.scrollHeight - el.clientHeight;
  if (maxScroll <= 1) return { up: false, down: false };
  return { up: el.scrollTop > 1, down: el.scrollTop < maxScroll - 1 };
}

export interface TurnDurationMessage {
  id: string;
  role: string;
  timestamp?: string | null;
}

/** 超过该跨度的相邻时间戳不当作本轮耗时（避免缺时间戳的旧消息或跨天消息算出离谱数字）。 */
const MAX_TURN_DURATION_MS = 24 * 60 * 60 * 1000;

/** 用户提问时间戳到助手回复落盘时间戳之间的耗时（秒）；缺失 / 非法 / 非正数时返回 null。 */
export function resolveTurnDurationSeconds(
  userTimestamp: string | null | undefined,
  assistantTimestamp: string | null | undefined,
): number | null {
  if (!userTimestamp || !assistantTimestamp) return null;
  const start = Date.parse(userTimestamp);
  const end = Date.parse(assistantTimestamp);
  if (!Number.isFinite(start) || !Number.isFinite(end)) return null;
  const diffMs = end - start;
  if (diffMs <= 0 || diffMs > MAX_TURN_DURATION_MS) return null;
  return Math.max(1, Math.round(diffMs / 1000));
}

/** 为每条助手消息算出本轮耗时（按相邻的 user → assistant 时间戳配对）。 */
export function buildTurnDurationMap(messages: readonly TurnDurationMessage[]): Map<string, number> {
  const durations = new Map<string, number>();
  let userTimestamp: string | null = null;
  for (const message of messages) {
    if (message.role === 'user') {
      userTimestamp = message.timestamp ?? null;
      continue;
    }
    if (message.role !== 'assistant') continue;
    if (!userTimestamp) continue;
    const seconds = resolveTurnDurationSeconds(userTimestamp, message.timestamp);
    if (seconds !== null) durations.set(message.id, seconds);
    userTimestamp = null;
  }
  return durations;
}

/** 解析服务端 ISO 时间戳为毫秒；缺失 / 非法时返回 null。 */
export function parseTimestampMs(timestamp: string | null | undefined): number | null {
  if (!timestamp) return null;
  const ms = Date.parse(timestamp);
  return Number.isFinite(ms) ? ms : null;
}

/** 为每条助手消息结对出本轮开始时间（用户提问时间戳，毫秒）；流式进行中的助手消息同样可配对。 */
export function buildTurnStartMap(messages: readonly TurnDurationMessage[]): Map<string, number> {
  const starts = new Map<string, number>();
  let userStartMs: number | null = null;
  for (const message of messages) {
    if (message.role === 'user') {
      userStartMs = parseTimestampMs(message.timestamp);
      continue;
    }
    if (message.role !== 'assistant') continue;
    if (userStartMs !== null) {
      starts.set(message.id, userStartMs);
      userStartMs = null;
    }
  }
  return starts;
}

/**
 * 流式计时起点：服务端消息时间戳与本地点击时刻（localTurnStartRef）取较早者（WHTEST-2645）。
 * start 事件把乐观占位（本地钟）换成服务端落盘的用户消息时，服务端注册晚于点击（建会话 /
 * 落盘、并发闸门排队被拖住）会让显示秒数跳回、抹掉「点击 → 服务端真正开跑」的真实等待。
 * 断线接回 / 刷新恢复时本地钟晚于服务端时间戳，min 仍落到服务端口径，行为不变。
 */
export function pickLiveTurnStartMs(
  serverMs: number | null | undefined,
  localMs: number | null | undefined,
): number | null {
  if (serverMs === null || serverMs === undefined) return localMs ?? null;
  if (localMs === null || localMs === undefined) return serverMs;
  return Math.min(serverMs, localMs);
}

/** 流式计时：从开始时间到当前毫秒的已过秒数（向下取整，最小 0）；非法入参返回 null。 */
export function computeElapsedSeconds(
  startMs: number | null | undefined,
  nowMs: number,
): number | null {
  if (
    startMs === null ||
    startMs === undefined ||
    !Number.isFinite(startMs) ||
    !Number.isFinite(nowMs)
  ) {
    return null;
  }
  return Math.max(0, Math.floor((nowMs - startMs) / 1000));
}

export function formatElapsedSeconds(seconds: number): string {
  const total = Math.max(0, Math.round(seconds));
  if (total < 60) return `${total}s`;
  const minutes = Math.floor(total / 60);
  const rest = total % 60;
  if (minutes < 60) return rest ? `${minutes}m ${rest}s` : `${minutes}m`;
  const hours = Math.floor(minutes / 60);
  const restMinutes = minutes % 60;
  return restMinutes ? `${hours}h ${restMinutes}m` : `${hours}h`;
}

export interface ChatActivityCopy {
  thinking: string;
  thinkingAria: string;
  /** 回合收起头的「已完成」标签（dsh TurnProcessNodeView 口径），与用时 / 失败数拼成一行。 */
  done: string;
  generating: string;
  /** 生成中但回合在模型并发闸门外排队：ahead > 0 报前面还有几个回合，= 0 只说模型繁忙。 */
  queued: (ahead: number) => string;
  toggleAria: string;
  duration: (elapsed: string) => string;
  failedCount: (count: number) => string;
  running: string;
  failed: string;
  denied: string;
  interrupted: string;
  pending: string;
  expired: string;
  aiReviewing: string;
}

export const CHAT_ACTIVITY_COPY: Record<Language, ChatActivityCopy> = {
  zh: {
    thinking: '思考',
    thinkingAria: '模型思考过程',
    done: '已完成',
    generating: '正在生成回复...',
    queued: (ahead) => (ahead > 0 ? `排队中 · 前面还有 ${ahead} 个` : '模型繁忙，排队中...'),
    toggleAria: '展开 / 收起执行过程',
    duration: (elapsed) => `用时 ${elapsed}`,
    failedCount: (count) => `${count} 失败`,
    running: '执行中',
    failed: '执行失败',
    denied: '已拒绝',
    interrupted: '已中断',
    pending: '待审批',
    expired: '已失效',
    aiReviewing: 'AI 审批中',
  },
  en: {
    thinking: 'Thinking',
    thinkingAria: 'Model thinking',
    done: 'Completed',
    generating: 'Generating reply...',
    queued: (ahead) => (ahead > 0 ? `Queued · ${ahead} ahead` : 'Model busy, queued...'),
    toggleAria: 'Expand or collapse the process',
    duration: (elapsed) => `took ${elapsed}`,
    failedCount: (count) => `${count} failed`,
    running: 'Running',
    failed: 'Failed',
    denied: 'Denied',
    interrupted: 'Interrupted',
    pending: 'Pending',
    expired: 'Expired',
    aiReviewing: 'AI reviewing',
  },
};

/** 步骤行上的状态文案：成功的步骤不重复「已完成」；异常 / 拒绝等按状态本地化，未知状态回落后端 badge。 */
export function toolStepStatusLabel(
  status: string | null | undefined,
  fallbackBadge: string | null | undefined,
  language: Language,
): string | null {
  const normalized = String(status || '').trim();
  const copy = CHAT_ACTIVITY_COPY[language] ?? CHAT_ACTIVITY_COPY.zh;
  switch (normalized) {
    case '':
    case 'done':
    case 'success':
      return null;
    case 'running':
      return copy.running;
    case 'error':
    case 'failed':
      return String(fallbackBadge || '').trim() === '已中断' ? copy.interrupted : copy.failed;
    case 'denied':
      return copy.denied;
    case 'interrupted':
      return copy.interrupted;
    case 'pending_approval':
      return copy.pending;
    case 'expired':
      return copy.expired;
    case 'ai_reviewing':
      return copy.aiReviewing;
    default:
      return String(fallbackBadge || normalized).trim() || null;
  }
}

/** 工具进度行的新界面文案（zh / en 成对）：正文是服务端下发的进度文本（批次号 / 模块名）。 */
export const TOOL_PROGRESS_COPY: Record<Language, { label: string }> = {
  zh: { label: '进行中' },
  en: { label: 'Running' },
};
