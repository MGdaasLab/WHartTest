/**
 * 回合事件 → 流式状态的纯归约（零依赖叶子模块，WHTEST-994）。
 *
 * 发送流与续订阅共用：刷新后接回来的回合按同一套归约回放服务端事件，已生成的内容不丢、不重、不乱序。
 * ChatStreamStore 只负责发请求与收尾判定，状态怎么变都在这里，apps/web/tests 用 node:test 直接驱动。
 * 续订阅链路的重试决策（planResumeRetry，WHTEST-994 回归）也在这里：续订阅连接被链路掐断时
 * 按已应用 seq 重试 / 与会话详情核对终局，截断不等于回合停止。
 */
import type {
  ChatActivityStep,
  ChatActivityTextStep,
  ChatActivityToolStep,
  ChatLiveUsage,
  ChatMessage,
  ChatSessionDetail,
  ChatStreamUsageEvent,
  ChatToolCall,
} from './ChatPage.types';
import type { StreamSettlement } from './chatStreamSettlement';

/** 一条会话的流式状态里与回合事件有关的部分（ChatStreamStore 的状态是它的超集）。 */
export interface TurnStreamState {
  sending: boolean;
  pendingUser: ChatMessage | null;
  streamingMessage: ChatMessage | null;
  completedSession: ChatSessionDetail | null;
  completedSeq: number;
  liveUsage?: ChatLiveUsage | null;
}

/** 思考增量按真实顺序归并：连续思考并入最后一条思考步骤，工具调用之后的新思考另起一步。 */
export function appendThinkingActivityStep(
  existing: ChatActivityStep[] | undefined,
  thinkingDelta: string,
): ChatActivityStep[] {
  const list = existing ?? [];
  if (!thinkingDelta) return list;
  const last = list[list.length - 1];
  if (last?.kind === 'thinking') {
    const nextText = `${last.text || ''}${thinkingDelta}`;
    return [...list.slice(0, -1), { kind: 'thinking', text: nextText }];
  }
  if (!thinkingDelta.trim()) return list;
  return [...list, { kind: 'thinking', text: thinkingDelta }];
}

/** 中间正文输出按执行顺序落成文本步骤；紧邻文本步骤合并。 */
export function appendActivityTextStep(
  existing: ChatActivityStep[] | undefined,
  text: string,
): ChatActivityStep[] {
  const list = existing ?? [];
  const clean = String(text || '').trim();
  if (!clean) return list;
  const last = list[list.length - 1];
  if (last?.kind === 'text') {
    const prev = String(last.text || '').trim();
    const merged: ChatActivityTextStep = {
      kind: 'text',
      text: prev ? `${prev}\n\n${clean}` : clean,
    };
    return [...list.slice(0, -1), merged];
  }
  return [...list, { kind: 'text', text: clean }];
}

/** 工具事件按 toolCallId / approvalId 落位到有序步骤末尾；已存在则保持首次出现顺序。 */
export function upsertToolActivityStep(
  existing: ChatActivityStep[] | undefined,
  toolCall: ChatToolCall,
): ChatActivityStep[] {
  const list = existing ?? [];
  const toolCallId = String(toolCall.toolCallId || '').trim();
  const approvalId = String(toolCall.approvalId || '').trim();
  if (!toolCallId && !approvalId) return list;
  const idx = list.findIndex(
    (step) =>
      step.kind === 'tool' &&
      ((Boolean(toolCallId) && step.toolCallId === toolCallId) ||
        (Boolean(approvalId) && step.approvalId === approvalId)),
  );
  if (idx >= 0) {
    const current = list[idx] as ChatActivityToolStep;
    const nextToolCallId = current.toolCallId || toolCallId || undefined;
    const nextApprovalId = current.approvalId || approvalId || undefined;
    if (nextToolCallId === current.toolCallId && nextApprovalId === current.approvalId) return list;
    const merged: ChatActivityToolStep = { kind: 'tool' };
    if (nextToolCallId) merged.toolCallId = nextToolCallId;
    if (nextApprovalId) merged.approvalId = nextApprovalId;
    return list.map((step, i) => (i === idx ? merged : step));
  }
  const entry: ChatActivityToolStep = { kind: 'tool' };
  if (toolCallId) entry.toolCallId = toolCallId;
  if (approvalId) entry.approvalId = approvalId;
  return [...list, entry];
}

export function upsertToolCallList(
  existing: ChatToolCall[] | undefined,
  toolCall: ChatToolCall,
): ChatToolCall[] {
  const list = existing ?? [];
  const idx = list.findIndex(
    (item) =>
      (toolCall.approvalId && item.approvalId === toolCall.approvalId) ||
      (toolCall.toolCallId && item.toolCallId === toolCall.toolCallId && !item.approvalId),
  );
  if (idx >= 0) {
    const merged = { ...list[idx], ...toolCall };
    // 进度文本只在工具卡运行中保留：结果卡覆盖时若不带新进度，旧进度一并清掉（完成后自然被结果替代）。
    if (toolCall.progressText === undefined) delete merged.progressText;
    return list.map((item, i) => (i === idx ? merged : item));
  }
  return [...list, toolCall];
}

/**
 * start 事件：回合开始（或续订阅刚接上）。
 * keepPartial：连接被截断后重连时保留本页已渲染的半截回复——服务端只回放其后的事件，
 * 不能用 start 事件里的空草稿把它冲掉。
 */
export function reduceTurnStart<S extends TurnStreamState>(
  state: S,
  userMessage: ChatMessage,
  assistantMessage: ChatMessage,
  { keepPartial = false }: { keepPartial?: boolean } = {},
): S {
  const streaming =
    keepPartial && state.streamingMessage && state.streamingMessage.id === assistantMessage.id
      ? state.streamingMessage
      : assistantMessage;
  return {
    ...state,
    sending: true,
    pendingUser: userMessage,
    streamingMessage: streaming,
    ...(keepPartial ? {} : { liveUsage: null }),
  };
}

/**
 * queued 事件：回合在模型并发闸门外排队，ahead = 前面还有几个回合（非有限数按 0）。
 * 排队位置是纯前端瞬态字段，只在首个输出之前有意义：流式消息已有正文 / 思考 / 工具卡时忽略，
 * 首个输出到达由 reduceTurnDelta / reduceTurnToolCall 清掉，不再显示「排队中」。
 * ahead = null：闸门已准入、不再排队——删掉排队位置回到默认生成文案；本来就没在排队时原样返回
 * 同一个状态对象（store 据此跳过广播，不触发重渲染）。
 */
export function reduceTurnQueued<S extends TurnStreamState>(state: S, ahead: number | null): S {
  const prev = state.streamingMessage;
  if (!prev) return state;
  if (ahead === null) {
    if (!('queueAhead' in prev)) return state;
    const next: ChatMessage = { ...prev };
    delete next.queueAhead;
    return { ...state, streamingMessage: next };
  }
  if (prev.content || prev.thinking || (prev.toolCalls && prev.toolCalls.length > 0)) return state;
  const queueAhead = Number.isFinite(ahead) ? Math.max(0, Math.trunc(ahead)) : 0;
  return { ...state, streamingMessage: { ...prev, queueAhead } };
}

export function reduceTurnDelta<S extends TurnStreamState>(
  state: S,
  contentDelta: string,
  thinkingDelta: string,
): S {
  const prev = state.streamingMessage;
  if (!prev) return state;
  const nextSteps = thinkingDelta
    ? appendThinkingActivityStep(prev.activitySteps, thinkingDelta)
    : prev.activitySteps;
  const next: ChatMessage = {
    ...prev,
    content: `${prev.content || ''}${contentDelta}`,
    thinking: thinkingDelta ? `${prev.thinking || ''}${thinkingDelta}` : prev.thinking,
    ...(thinkingDelta ? { activitySteps: nextSteps } : {}),
  };
  // 首个输出到达：排队提示到此为止（空增量不算输出）。
  if (contentDelta || thinkingDelta) delete next.queueAhead;
  return { ...state, streamingMessage: next };
}

export function reduceTurnToolCall<S extends TurnStreamState>(state: S, toolCall: ChatToolCall): S {
  const prev = state.streamingMessage;
  if (!prev) return state;
  // 工具事件出现说明此前的正文是中间过程输出：冻结为 text 步骤并清空当前正文，
  // 后续正文再到就是下一段（最终回答只留在最后停住的 pending 正文里）。
  const rawContent = prev.content || '';
  let steps = prev.activitySteps;
  let nextContent = rawContent;
  if (rawContent.trim()) {
    steps = appendActivityTextStep(steps, rawContent);
    nextContent = '';
  }
  const nextSteps = upsertToolActivityStep(steps, toolCall);
  const next: ChatMessage = {
    ...prev,
    content: nextContent,
    toolCalls: upsertToolCallList(prev.toolCalls, toolCall),
    ...(nextSteps !== prev.activitySteps ? { activitySteps: nextSteps } : {}),
  };
  // 工具卡也是输出：排队提示到此为止。
  delete next.queueAhead;
  return { ...state, streamingMessage: next };
}

/**
 * usage 事件：回合进行中每次模型调用完成后实时更新本轮累计 token 与主会话上下文占用。
 * 子智能体调用只累加本轮 token 与调用次数，绝不覆盖主会话的上下文窗口占用。
 */
export function reduceTurnUsage<S extends TurnStreamState>(
  state: S,
  usage: ChatStreamUsageEvent,
): S {
  const toNonNeg = (val: unknown): number =>
    typeof val === 'number' && Number.isFinite(val) && val > 0 ? Math.round(val) : 0;
  const inTok = toNonNeg(usage.inputTokens);
  const outTok = toNonNeg(usage.outputTokens);
  const crTok = toNonNeg(usage.cacheReadTokens);
  const cwTok = toNonNeg(usage.cacheWriteTokens);
  const totTok = toNonNeg(usage.totalTokens) || inTok + outTok;
  const prev = state.liveUsage;
  const next: ChatLiveUsage = {
    requests: (prev?.requests ?? 0) + 1,
    inputTokens: (prev?.inputTokens ?? 0) + inTok,
    outputTokens: (prev?.outputTokens ?? 0) + outTok,
    cacheReadTokens: (prev?.cacheReadTokens ?? 0) + crTok,
    cacheWriteTokens: (prev?.cacheWriteTokens ?? 0) + cwTok,
    totalTokens: (prev?.totalTokens ?? 0) + totTok,
    contextUsedTokensK: prev?.contextUsedTokensK,
    contextCapacityK: prev?.contextCapacityK,
    contextCapacityLabel: prev?.contextCapacityLabel,
    contextPercent: prev?.contextPercent,
  };
  const isSubagent = String(usage.source || '').trim().toLowerCase() === 'subagent';
  if (
    !isSubagent &&
    typeof usage.contextUsedTokensK === 'number' &&
    Number.isFinite(usage.contextUsedTokensK) &&
    usage.contextUsedTokensK > 0
  ) {
    next.contextUsedTokensK = usage.contextUsedTokensK;
    if (
      typeof usage.contextCapacityK === 'number' &&
      Number.isFinite(usage.contextCapacityK) &&
      usage.contextCapacityK > 0
    ) {
      next.contextCapacityK = usage.contextCapacityK;
    }
    if (typeof usage.contextCapacityLabel === 'string' && usage.contextCapacityLabel.trim()) {
      next.contextCapacityLabel = usage.contextCapacityLabel.trim();
    }
    if (typeof usage.contextPercent === 'number' && Number.isFinite(usage.contextPercent)) {
      next.contextPercent = usage.contextPercent;
    }
  }
  return { ...state, liveUsage: next };
}

/** 回合终态（done / stopped）：以服务端落盘的会话为准，流式消息让位给完整快照。 */
export function reduceTurnFinished<S extends TurnStreamState>(
  state: S,
  session: ChatSessionDetail | null,
): S {
  return {
    ...state,
    sending: false,
    pendingUser: null,
    streamingMessage: null,
    liveUsage: null,
    completedSession: session ?? state.completedSession,
    completedSeq: session ? state.completedSeq + 1 : state.completedSeq,
  };
}

/**
 * 本页已应用到的最后一个事件序号：带 seq 的事件记下它的序号，重连时告诉服务端从哪里继续；
 * 没带 seq（旧服务端）保持原值——那种服务端没有续订阅路由，重连本来也接不上。
 */
export function nextAppliedSeq(previous: number, event: { seq?: number }): number {
  return typeof event.seq === 'number' && event.seq > previous ? event.seq : previous;
}

/**
 * 续订阅结束后的动作（WHTEST-994）。
 * - none：没接上（页面刚打开、没有进行中的回合）、回合正常完成、或页面正在卸载——什么都不用做；
 * - align-stopped：用户停止 / 重连后再次被截断 / 重连没接上而本页还留着半截回复与发送态——
 *   已收到的内容按「已停止」保留并与服务端详情对齐。
 */
export function resolveTurnResumeAction(
  outcome: 'idle' | StreamSettlement,
  afterInterrupt: boolean,
): 'none' | 'align-stopped' {
  if (outcome === 'stopped' || outcome === 'interrupted') return 'align-stopped';
  if (afterInterrupt && (outcome === 'idle' || outcome === 'failed')) return 'align-stopped';
  return 'none';
}

/** 续订阅连接被截断后的最大重试次数（指数退避下约 15s 窗口；终局由 reconcile 兜底）。 */
export const RESUME_MAX_ATTEMPTS = 6;
/** reconcile 反复遇到「回合仍在进行」的上限：超过后按既有停止口径收尾，不再无限等。 */
export const RESUME_RUNNING_RECONCILE_MAX = 3;

/** 第 attempt 次重试前等待的毫秒数：400ms 起指数退避，封顶 3.2s（attempt 从 1 计）。 */
export function resumeRetryDelayMs(attempt: number): number {
  const n = Number.isFinite(attempt) ? Math.max(1, Math.floor(attempt)) : 1;
  return Math.min(3200, 400 * 2 ** (n - 1));
}

/** 一次续订阅尝试的结局：连接层落定判定（chatStreamSettlement）或服务端明确没有回合（idle）。 */
export type ResumeAttemptOutcome = 'idle' | StreamSettlement;

export interface ResumeRetryInput {
  /** 本次（或累计）结局。 */
  outcome: ResumeAttemptOutcome;
  /** 本轮续订阅是否收到过任何回合事件（含回放；idle 事件不算）。 */
  sawTurnEvents: boolean;
  /** 用户点了「停止」（signal 已 aborted）。 */
  signalAborted: boolean;
  /** 页面正在卸载。 */
  documentUnloading: boolean;
  /** 即将进行的尝试序号（1 起）：达到上限后不再 retry。 */
  attempt: number;
  /** 是否截断重连场景（发送流被掐后的接回；影响 give-up 的既有口径）。 */
  afterInterrupt: boolean;
}

export type ResumeRetryPlan =
  | { kind: 'retry' }
  | { kind: 'reconcile' }
  | { kind: 'give-up'; alignStopped: boolean };

function giveUp(afterInterrupt: boolean, outcome: ResumeAttemptOutcome): ResumeRetryPlan {
  // 一个事件都没收到时的既有口径：服务端明确没有回合（idle）或预算耗尽的连接层失败，
  // 按 resolveTurnResumeAction 判定是否就地按「已停止」对齐（afterInterrupt 才对齐）。
  return { kind: 'give-up', alignStopped: resolveTurnResumeAction(outcome, afterInterrupt) === 'align-stopped' };
}

/**
 * 续订阅一次尝试结束后的下一步计划。规则（按序判定）：
 * 1. done / stopped 已由事件回调落定终态 → 不再动作；
 * 2. 页面正在卸载 → 不再动作（刷新由下个页面接手）；
 * 3. 用户停止 → 按「已停止」与服务端对齐（回合已被显式取消）；
 * 4. 收到过回合事件后连接被截断 / 失败 → 未达上限就按已应用序号重试（保持持续流式），
 *    达到上限就 reconcile 核对终局——截断不等于回合停止，禁止把还在生成的回合误标
 *    「已停止」，也不许让页面定格；
 * 5. 收到过事件后又收到 idle（回合已结束且被清理）→ reconcile 核对终局；
 * 6. 一个事件都没收到：服务端明确 idle → 既有 give-up 口径；其余（连接层失败 / 截断，回放
 *    还没到）多半是链路瞬断 → 未达上限就重试，达到上限走既有 give-up 口径。
 */
export function planResumeRetry(input: ResumeRetryInput): ResumeRetryPlan {
  const { outcome, sawTurnEvents, signalAborted, documentUnloading, attempt, afterInterrupt } = input;
  if (outcome === 'completed') return { kind: 'give-up', alignStopped: false };
  if (documentUnloading) return { kind: 'give-up', alignStopped: false };
  if (signalAborted) return { kind: 'give-up', alignStopped: true };
  if (sawTurnEvents) {
    if (outcome === 'idle') return { kind: 'reconcile' };
    if (attempt < RESUME_MAX_ATTEMPTS) return { kind: 'retry' };
    return { kind: 'reconcile' };
  }
  if (outcome === 'idle') return giveUp(afterInterrupt, outcome);
  if (attempt < RESUME_MAX_ATTEMPTS) return { kind: 'retry' };
  return giveUp(afterInterrupt, outcome);
}
