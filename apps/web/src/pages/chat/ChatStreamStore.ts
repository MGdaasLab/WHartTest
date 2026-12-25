/**
 * 模块级对话流式状态存储：
 * - 让正在进行中的 SSE 对话请求与流式状态脱离 React 页面组件的挂载/卸载生命周期；
 * - 用户切到其它菜单导致 ChatPage 卸载再切回，或切换全局快捷对话抽屉时，流式请求不中断、
 *   已生成的内容/思考过程/工具卡与停止对齐逻辑都能无缝衔接。
 */
import { DeltaCoalescer } from './chatDeltaCoalescer';
import { useSyncExternalStore } from 'react';
import { ApiError } from '../../lib/api';
import {
  dispatchPluginDataChanged,
  pluginIdsChangedByTools,
  pluginIdsTouchedByTools,
  type PluginDataChangeToolCall,
} from '../../host/pluginDataChanges';
import {
  chatApi,
  describeError,
  type SendMessageOptions,
  type StreamMessageHandlers,
} from './ChatPage.api';
import type {
  ChatDocumentAttachment,
  ChatImageAttachment,
  ChatLiveUsage,
  ChatMessage,
  ChatSessionDetail,
  ChatToolCall,
} from './ChatPage.types';
import { hasPluginLifecycleChange } from './ChatPluginDraftCard';
import { loadLastActiveSessionId, saveLastActiveSessionId } from './chatLastActiveSession';
import { hasQuickChatAvatarUpdate, syncQuickChatConfig } from '../settings/panes/quickchat/QuickChat.api';
import { notifySopsChanged } from '../settings/panes/sops/WorkflowSops.api';
import { hasWorkflowSopWriteChange } from './chatSopGuide';
import { clearInflightTurn, markInflightTurn } from './chatRefreshRecovery';
import {
  isTransportInterruption,
  resolveStreamSettlement,
  type StreamSettlement,
} from './chatStreamSettlement';
import { ChatExternalStopRegistry } from './chatExternalStops';
import {
  appendActivityTextStep,
  appendThinkingActivityStep,
  nextAppliedSeq,
  planResumeRetry,
  reduceTurnDelta,
  reduceTurnFinished,
  reduceTurnQueued,
  reduceTurnStart,
  reduceTurnToolCall,
  reduceTurnUsage,
  resumeRetryDelayMs,
  upsertToolActivityStep,
  upsertToolCallList,
  RESUME_RUNNING_RECONCILE_MAX,
  type ResumeAttemptOutcome,
} from './chatTurnEvents';

/** 生成中被用户停止的 assistant 消息标签（与后端 status=stopped 的 tag 保持一致）。 */
export const STOPPED_TAG = '已停止';
/** 停止后与后端对齐的轮询次数与间隔：后端在流关闭时才落盘，需要短暂等待。 */
const STOPPED_ALIGN_ATTEMPTS = 3;
const STOPPED_ALIGN_INTERVAL_MS = 180;
/**
 * start 事件还没到就被停止时的本地占位 id（WHTEST-1142 / 1226）：先画一条「已停止」助手消息让「对话已暂停」
 * 立刻可见；服务端落盘后由 alignStoppedDetail 用真实消息原位替换，没落盘时对齐兜底会留着它。
 */
const STOPPED_LOCAL_ID = 'stopped-local';

function createLocalStoppedReply(): ChatMessage {
  return { id: STOPPED_LOCAL_ID, role: 'assistant', time: nowTime(), content: '', status: 'stopped', tag: STOPPED_TAG };
}

/**
 * 文档是否正在卸载。刷新 / 整页跳转 / 开发服务器整页重载时浏览器会连带中断在途的流式请求，
 * 中断以 AbortError 上抛、但 signal 并未 aborted——只有不可取消的 pagehide 能把它和用户点「停止」区分开。
 * 卸载时不清在途标记、不改流状态：刷新后由刷新恢复（WHTEST-994）凭标记给出「继续生成」。
 */
let documentUnloading = false;
if (typeof window !== 'undefined') {
  window.addEventListener(
    'pagehide',
    () => {
      documentUnloading = true;
    },
  );
  // 往返缓存里恢复的页面没有销毁，后续收尾仍按常规判定。
  window.addEventListener(
    'pageshow',
    (event) => {
      if ((event as PageTransitionEvent).persisted) documentUnloading = false;
    },
  );
}

function nowTime(): string {
  return new Date().toLocaleTimeString('zh-CN', { hour12: false, hour: '2-digit', minute: '2-digit' });
}

/** 一条回合流（发送 / 续订阅共用的状态机）在连接层留下的痕迹：续订阅重试判定只看这些。 */
interface TurnEventFlags {
  /** 收到过任何回合事件（含回放；idle 不算）：续订阅据此判断「接上了」。 */
  attached: boolean;
  /** done / stopped 终态已由回调落定。 */
  completed: boolean;
  /** 收到过输出（正文 / 思考 / 工具卡）。 */
  receivedOutput: boolean;
  /** 服务端回合异常终态（error 事件）：回合已结束，错误文案随事件下发。 */
  turnError: boolean;
  turnErrorMessage?: string;
}

export interface SessionStreamState {
  sessionId: string;
  sending: boolean;
  creatingSession: boolean;
  resolvingApprovalId: string | null;
  reissuingApprovalId: string | null;
  pendingUser: ChatMessage | null;
  streamingMessage: ChatMessage | null;
  liveUsage: ChatLiveUsage | null;
  completedSession: ChatSessionDetail | null;
  completedSeq: number;
  error: string | null;
  failedDraft: string | null;
  failedImages: ChatImageAttachment[] | null;
  failedDocuments: ChatDocumentAttachment[] | null;
}

const IDLE_STREAM_STATE: SessionStreamState = Object.freeze({
  sessionId: '',
  sending: false,
  creatingSession: false,
  resolvingApprovalId: null,
  reissuingApprovalId: null,
  pendingUser: null,
  streamingMessage: null,
  liveUsage: null,
  completedSession: null,
  completedSeq: 0,
  error: null,
  failedDraft: null,
  failedImages: null,
  failedDocuments: null,
});

const CREATING_STREAM_STATE: SessionStreamState = Object.freeze({
  ...IDLE_STREAM_STATE,
  creatingSession: true,
});

function createDefaultState(sessionId: string): SessionStreamState {
  return {
    sessionId,
    sending: false,
    creatingSession: false,
    resolvingApprovalId: null,
    reissuingApprovalId: null,
    pendingUser: null,
    streamingMessage: null,
    liveUsage: null,
    completedSession: null,
    completedSeq: 0,
    error: null,
    failedDraft: null,
    failedImages: null,
    failedDocuments: null,
  };
}

class ChatStreamStore {
  private streams = new Map<string, SessionStreamState>();
  private sendingIdsSnapshot: ReadonlySet<string> = new Set();
  private controllers = new Map<string, AbortController>();
  // 外部入口（插件 `host.ai.complete`）的流由插件自己发起 HTTP 请求：停止时要调用它登记的
  // 取消函数，服务端才会像普通对话一样断连收尾并把消息落成「已停止」。按「会话 × callId」
  // 登记（WHTEST-1240）：同一会话并发多条调用时，停止键停掉全部，收尾只摘自己那条。
  private externalStops = new ChatExternalStopRegistry();
  private summarizingIds = new Set<string>();
  /** 正在续订阅的会话（WHTEST-994）：同一回合只接一次。 */
  private resumingIds = new Set<string>();
  /** 每个会话已应用的最后一个事件序号（WHTEST-994）：连接中断后据此告诉服务端从哪里继续。 */
  private eventSeqs = new Map<string, number>();
  // 流式增量的合并通知（WHTEST-1261）：delta 只改状态不立即广播，每帧统一通知一次，
  // 避免高频 token 流把整页消息列表（Markdown 全文重排）冲成渲染风暴；终态与交互态不受影响。
  private deltaCoalescer = new DeltaCoalescer();

  constructor() {
    // 冲刷即广播：useSyncExternalStore 的监听器统一重读新快照（flush 已先清脏标记，无重入）。
    this.deltaCoalescer.notify = () => {
      this.listeners.forEach((listener) => listener());
    };
  }
  private creatingSession = false;
  private listeners = new Set<() => void>();
  private sessionListListeners = new Set<() => void>();
  private titlePatchListeners = new Set<(sessionId: string, title: string) => void>();
  private modelPatchListeners = new Set<(sessionId: string, modelId: string) => void>();
  // 整页刷新后内存清空，从 localStorage 恢复最近活跃会话（WHTEST-994）：
  // 生成中断连落盘的「已停止」内容因此仍能被用户看到，而不是回落后看不出会话丢过内容。
  private lastActiveSessionId: string | null = loadLastActiveSessionId();
  /** 当前登录账号（用于刷新恢复标记按账号隔离）；未设置时不写标记。 */
  private accountUserId: string | null = null;

  setAccount(userId: string | null): void {
    this.accountUserId = userId;
  }

  private syncSendingIdsSnapshot(): void {
    const next = new Set<string>();
    for (const [sid, st] of this.streams.entries()) {
      if (st.sending) next.add(sid);
    }
    if (next.size === this.sendingIdsSnapshot.size) {
      let same = true;
      for (const sid of next) {
        if (!this.sendingIdsSnapshot.has(sid)) {
          same = false;
          break;
        }
      }
      if (same) return;
    }
    this.sendingIdsSnapshot = next;
  }

  private emit(): void {
    // 挂起的流式增量随这次广播一起带给监听者（flush 只广播一次，保持事件次序）。
    if (this.deltaCoalescer.hasDirty()) {
      this.deltaCoalescer.flush();
      return;
    }
    this.listeners.forEach((listener) => listener());
  }

  private emitSessionList(): void {
    this.sessionListListeners.forEach((listener) => listener());
  }

  private emitTitlePatch(sessionId: string, title: string): void {
    this.titlePatchListeners.forEach((listener) => listener(sessionId, title));
  }


  /** 流式增量专用：更新状态但把通知交给合并器（WHTEST-1261）。 */
  private patchStateDeferred(
    sessionId: string,
    updater: (current: SessionStreamState) => SessionStreamState,
  ): void {
    const current = this.streams.get(sessionId) ?? createDefaultState(sessionId);
    const next = updater(current);
    if (next === current) return;
    this.streams.set(sessionId, next);
    this.deltaCoalescer.markDirty(sessionId);
  }
  private patchState(
    sessionId: string,
    updater: (current: SessionStreamState) => SessionStreamState,
  ): void {
    const current = this.streams.get(sessionId) ?? createDefaultState(sessionId);
    const next = updater(current);
    if (next === current) return;
    this.streams.set(sessionId, next);
    if (next.sending !== current.sending) {
      this.syncSendingIdsSnapshot();
    }
    this.emit();
  }

  subscribe = (listener: () => void): (() => void) => {
    this.listeners.add(listener);
    return () => {
      this.listeners.delete(listener);
    };
  };

  subscribeSessionList = (listener: () => void): (() => void) => {
    this.sessionListListeners.add(listener);
    return () => {
      this.sessionListListeners.delete(listener);
    };
  };

  /** 外部入口（如插件 `host.ai.complete` 写入会话记录）通知聊天列表立即刷新。 */
  notifySessionListChanged(): void {
    this.emitSessionList();
  }

  getSendingSessionIds = (): ReadonlySet<string> => {
    return this.sendingIdsSnapshot;
  };

  /** 插件桥接 `host.ai.complete` SSE 开始：立即登记进行中的流并触发会话列表刷新。 */
  beginExternalStream(
    sessionId: string,
    userMessage: ChatMessage | null,
    assistantMessage: ChatMessage | null,
    stop?: { callId: string; onStop: () => void },
  ): void {
    if (!sessionId) return;
    if (stop) this.externalStops.register(sessionId, stop.callId, stop.onStop);
    this.patchState(sessionId, (state) => ({
      ...state,
      sending: true,
      pendingUser: userMessage,
      streamingMessage: assistantMessage,
      error: null,
    }));
    this.emitSessionList();
  }

  /** 插件桥接 `host.ai.complete` SSE 增量推送（正文与思考过程）。 */
  appendExternalDelta(sessionId: string, contentDelta: string, thinkingDelta: string): void {
    if (!sessionId || (!contentDelta && !thinkingDelta)) return;
    this.patchState(sessionId, (state) => {
      const prev = state.streamingMessage;
      if (!prev) return state;
      return {
        ...state,
        streamingMessage: {
          ...prev,
          content: `${prev.content || ''}${contentDelta}`,
          thinking: thinkingDelta ? `${prev.thinking || ''}${thinkingDelta}` : prev.thinking,
          ...(thinkingDelta
            ? { activitySteps: appendThinkingActivityStep(prev.activitySteps, thinkingDelta) }
            : {}),
        },
      };
    });
  }

  /** 插件桥接 `host.ai.complete` SSE 工具卡片状态更新。 */
  upsertExternalToolCall(sessionId: string, toolCall: ChatToolCall): void {
    if (!sessionId) return;
    this.patchState(sessionId, (state) => {
      const prev = state.streamingMessage;
      if (!prev) return state;
      const rawContent = prev.content || '';
      let steps = prev.activitySteps;
      let nextContent = rawContent;
      if (rawContent.trim()) {
        steps = appendActivityTextStep(steps, rawContent);
        nextContent = '';
      }
      const nextSteps = upsertToolActivityStep(steps, toolCall);
      return {
        ...state,
        streamingMessage: {
          ...prev,
          content: nextContent,
          toolCalls: upsertToolCallList(prev.toolCalls, toolCall),
          ...(nextSteps !== prev.activitySteps ? { activitySteps: nextSteps } : {}),
        },
      };
    });
  }

  /** 插件桥接 `host.ai.complete` SSE 完成或失败：落定最终会话快照并刷新列表。 */
  finishExternalStream(
    sessionId: string,
    session: ChatSessionDetail | null,
    error: string | null = null,
    stopped = false,
    callId = '',
  ): void {
    if (!sessionId) return;
    this.externalStops.release(sessionId, callId);
    const othersActive = this.externalStops.has(sessionId);
    this.patchState(sessionId, (state) => {
      const current = state.streamingMessage;
      const stoppedMessage: ChatMessage = current
        ? { ...current, tag: STOPPED_TAG, status: 'stopped' }
        : createLocalStoppedReply();
      return {
        ...state,
        // 同一会话还有别的在途调用：这条结束不代表会话收尾，保持发送态与停止键可用（WHTEST-1240）。
        sending: othersActive,
        pendingUser: othersActive ? state.pendingUser : null,
        streamingMessage:
          current?.status === 'stopped'
            ? current
            : stopped
              ? stoppedMessage
              : othersActive
                ? current
                : null,
        completedSession: othersActive ? state.completedSession : (session ?? state.completedSession),
        completedSeq:
          !othersActive && session ? state.completedSeq + 1 : state.completedSeq,
        error: othersActive ? state.error : (error ?? null),
      };
    });
    this.emitSessionList();
  }

  subscribeTitlePatch = (listener: (sessionId: string, title: string) => void): (() => void) => {
    this.titlePatchListeners.add(listener);
    return () => {
      this.titlePatchListeners.delete(listener);
    };
  };

  subscribeModelPatch = (listener: (sessionId: string, modelId: string) => void): (() => void) => {
    this.modelPatchListeners.add(listener);
    return () => {
      this.modelPatchListeners.delete(listener);
    };
  };

  /**
   * 显式选择模型后的本地快照补丁（WHTEST-707）：各处界面把手里那份会话快照的 model 就地改掉，
   * 选择立即生效；真正的持久化由调用方经 PATCH /sessions/{id} 写回服务端。
   */
  emitModelPatch(sessionId: string, modelId: string): void {
    if (!sessionId || !modelId) return;
    this.patchState(sessionId, (state) =>
      state.completedSession && state.completedSession.id === sessionId
        ? { ...state, completedSession: { ...state.completedSession, model: modelId } }
        : state,
    );
    this.modelPatchListeners.forEach((listener) => listener(sessionId, modelId));
  }

  getSnapshot = (sessionId: string | null): SessionStreamState => {
    if (!sessionId) return this.creatingSession ? CREATING_STREAM_STATE : IDLE_STREAM_STATE;
    return this.streams.get(sessionId) ?? IDLE_STREAM_STATE;
  };

  setLastActiveSessionId(sessionId: string | null): void {
    this.lastActiveSessionId = sessionId;
    saveLastActiveSessionId(sessionId);
  }

  getPreferredSessionId(): string | null {
    if (this.lastActiveSessionId) {
      const current = this.streams.get(this.lastActiveSessionId);
      if (current?.sending) return this.lastActiveSessionId;
    }
    for (const [sid, state] of this.streams.entries()) {
      if (state.sending) return sid;
    }
    return this.lastActiveSessionId;
  }

  clearError(sessionId: string | null): void {
    if (!sessionId) return;
    const current = this.streams.get(sessionId);
    if (
      !current ||
      (current.error === null &&
        current.failedDraft === null &&
        current.failedImages === null &&
        current.failedDocuments === null)
    ) {
      return;
    }
    this.patchState(sessionId, (state) => ({
      ...state,
      error: null,
      failedDraft: null,
      failedImages: null,
      failedDocuments: null,
    }));
  }

  stop(sessionId: string | null): void {
    if (!sessionId) return;
    // 生成在服务端继续（WHTEST-994）：停止必须显式告诉服务端，本地断开只是不再观看。
    // 请求失败（网络抖动 / 旧服务端没有这条路由）时仍是旧口径：断开连接即停止。
    void chatApi.stopTurn(sessionId).catch(() => {
      /* 本地照常按「已停止」与服务端对齐 */
    });
    const controller = this.controllers.get(sessionId);
    if (controller && !controller.signal.aborted) {
      controller.abort();
    }
    const hadExternal = this.externalStops.stopSession(sessionId);
    if (hadExternal) {
      // 外部流没有 sendMessage 的结算路径：先就地标成「已停止」（首轮输出前没有消息时补占位），
      // 再等服务端在断连收尾时落盘（WHTEST-805），由 alignStoppedDetail 用服务端结果替换。
      this.patchState(sessionId, (state) => ({
        ...state,
        sending: false,
        pendingUser: null,
        streamingMessage: state.streamingMessage
          ? { ...state.streamingMessage, tag: STOPPED_TAG, status: 'stopped' }
          : createLocalStoppedReply(),
      }));
      // 插件断开 HTTP 流后服务端才落盘「已停止」：按普通对话停止的同一套轮询对齐详情。
      void this.alignStoppedDetail(sessionId);
    }
  }

  clearSession(sessionId: string): void {
    const controller = this.controllers.get(sessionId);
    if (controller) {
      this.controllers.delete(sessionId);
      if (!controller.signal.aborted) controller.abort();
    }
    this.externalStops.stopSession(sessionId);
    this.summarizingIds.delete(sessionId);
    this.resumingIds.delete(sessionId);
    this.eventSeqs.delete(sessionId);
    // 会话被删除：它在后台的回合一并停掉，不给一个已不存在的会话继续生成。
    void chatApi.stopTurn(sessionId).catch(() => {
      /* 会话已删除，停不掉也不影响删除本身 */
    });
    if (this.lastActiveSessionId === sessionId) {
      this.setLastActiveSessionId(null);
    }
    if (this.streams.delete(sessionId)) {
      this.syncSendingIdsSnapshot();
      this.emit();
    }
  }

  resetAll(): void {
    for (const controller of this.controllers.values()) {
      if (!controller.signal.aborted) controller.abort();
    }
    this.controllers.clear();
    this.externalStops.stopAll();
    this.summarizingIds.clear();
    this.resumingIds.clear();
    this.eventSeqs.clear();
    this.deltaCoalescer.flush();
    this.setLastActiveSessionId(null);
    if (this.streams.size > 0) {
      this.streams.clear();
      this.syncSendingIdsSnapshot();
      this.emit();
    }
  }

  triggerAutoTitleSummary(sessionId: string): void {
    if (!sessionId || this.summarizingIds.has(sessionId)) return;
    this.summarizingIds.add(sessionId);
    void chatApi
      .summarizeTitle(sessionId, { onlyIfPending: true })
      .then((updated) => {
        if (updated?.title) {
          const existing = this.streams.get(sessionId);
          if (existing?.completedSession && existing.completedSession.id === sessionId) {
            this.patchState(sessionId, (state) => ({
              ...state,
              completedSession: state.completedSession
                ? { ...state.completedSession, title: updated.title, autoTitle: undefined }
                : null,
            }));
          }
          this.emitTitlePatch(sessionId, updated.title);
        }
        this.emitSessionList();
      })
      .catch(() => {
        /* 后台标题总结失败不影响主对话完成 */
      })
      .finally(() => {
        this.summarizingIds.delete(sessionId);
      });
  }

  private async syncExpiredApproval(sessionId: string, requestId: string): Promise<void> {
    try {
      const fresh = await chatApi.getSession(sessionId);
      // 即使后端仍是旧进程未在 GET 中回写状态，也确保当前 409 失效的审批单立即置灰。
      const patched: ChatSessionDetail = {
        ...fresh,
        messages: fresh.messages.map((msg) => {
          if (!msg.toolCalls || !msg.toolCalls.some((c) => c.approvalId === requestId)) {
            return msg;
          }
          const nextCalls = msg.toolCalls.map((call) =>
            call.approvalId === requestId && call.status === 'pending_approval'
              ? { ...call, status: 'expired', badge: '已失效' }
              : call,
          );
          const hasLivePending = nextCalls.some((c) => c.status === 'pending_approval');
          return {
            ...msg,
            toolCalls: nextCalls,
            tag: !hasLivePending && msg.tag === '待审批' ? '已失效' : msg.tag,
          };
        }),
      };
      this.patchState(sessionId, (state) => ({
        ...state,
        completedSession: patched,
        completedSeq: state.completedSeq + 1,
      }));
      this.emitSessionList();
    } catch {
      /* 同步会话失败时保持错误提示，不额外覆盖状态 */
    }
  }

  private async alignStoppedDetail(sessionId: string): Promise<void> {
    this.emitSessionList();
    for (let attempt = 0; attempt < STOPPED_ALIGN_ATTEMPTS; attempt += 1) {
      try {
        const fresh = await chatApi.getSession(sessionId);
        const last = fresh.messages[fresh.messages.length - 1];
        if (last && last.role === 'assistant' && (last.status === 'stopped' || last.tag === STOPPED_TAG)) {
          this.patchState(sessionId, (state) => ({
            ...state,
            sending: false,
            pendingUser: null,
            streamingMessage: null,
            completedSession: fresh,
            completedSeq: state.completedSeq + 1,
          }));
          this.emitSessionList();
          return;
        }
      } catch {
        /* 后端尚未落盘或网络抖动：下一轮重试 */
      }
      await new Promise((resolve) => window.setTimeout(resolve, STOPPED_ALIGN_INTERVAL_MS));
    }
    try {
      const fresh = await chatApi.getSession(sessionId);
      this.patchState(sessionId, (state) => ({
        ...state,
        sending: false,
        pendingUser: null,
        // 后端没有（或还没）落盘「已停止」消息：保留本地 stopped 消息，「对话已暂停」提示不闪失
        // （WHTEST-1142）；服务端消息落盘后会由上面轮询里的成功分支接管。
        streamingMessage:
          state.streamingMessage?.status === 'stopped' ? state.streamingMessage : null,
        completedSession: fresh,
        completedSeq: state.completedSeq + 1,
      }));
      this.emitSessionList();
    } catch {
      this.patchState(sessionId, (state) => ({
        ...state,
        sending: false,
        pendingUser: null,
        streamingMessage:
          state.streamingMessage?.status === 'stopped' ? state.streamingMessage : null,
      }));
    }
  }

  /**
   * 发送流与续订阅共用的回合事件处理（WHTEST-994）：接回来的回合与现场发送走同一套状态机，
   * 刷新回来的页面看到的输出、工具卡与收尾和没刷新过一样。
   *
   * keepPartial：连接被截断后重连时保留本页已渲染的半截回复——服务端只回放其后的事件，
   * 不能用 start 事件里的空草稿把它冲掉。
   */
  private turnEventHandlers(
    targetId: string,
    flags: TurnEventFlags,
    { keepPartial = false }: { keepPartial?: boolean } = {},
  ): StreamMessageHandlers {
    // 本回合触达过的插件写工具（任何状态，WHTEST-2396/2399/2403）：回合被停止 / 出错时
    // 在途的写工具不会有成功落定记录，收尾凭这份名单唤醒对应插件页对账占位行终态。
    const seenWriteToolCalls: PluginDataChangeToolCall[] = [];
    const settle = (
      session: ChatSessionDetail | null,
      assistantMessage: ChatMessage | undefined,
      needsTitleSummary: boolean | undefined,
    ): void => {
      flags.completed = true;
      clearInflightTurn(this.accountUserId, targetId);
      this.patchState(targetId, (state) => reduceTurnFinished(state, session));
      this.emitSessionList();
      const toolCalls = assistantMessage ? assistantMessage.toolCalls : undefined;
      if (hasQuickChatAvatarUpdate(toolCalls)) {
        void syncQuickChatConfig();
      }
      if (hasPluginLifecycleChange(toolCalls)) {
        document.dispatchEvent(new Event('wh:pluginschange'));
      }
      if (hasWorkflowSopWriteChange(toolCalls)) {
        notifySopsChanged();
      }
      // AI 写工具落库插件数据后通知对应插件页重拉（窗口事件 → 桥 host.dataChanged，弱通知）：
      // 需求 / 测试用例 / 接口测试 / UI 自动化的写工具名单与跨插件数据源消费方都在
      // pluginIdsChangedByTools 里统一判定（WHTEST-2274）。
      const changedIds = pluginIdsChangedByTools(toolCalls);
      for (const changedPluginId of changedIds) {
        dispatchPluginDataChanged(changedPluginId, 'ai_tool');
      }
      // 触达过但没有成功落定的写工具（单工具失败 / 回合被停止 / 回合出错）也唤醒一次：
      // 插件页据此立刻核对占位行终态（失败 / 已中断撤 Loading），不再干等兜底轮询。
      const touchedIds = pluginIdsTouchedByTools(
        seenWriteToolCalls.length ? seenWriteToolCalls : toolCalls,
      );
      for (const touchedId of touchedIds) {
        if (!changedIds.includes(touchedId)) {
          dispatchPluginDataChanged(touchedId, 'ai_tool_interrupted');
        }
      }
      if (session && (needsTitleSummary || session.autoTitle)) {
        this.triggerAutoTitleSummary(session.id);
      }
    };
    return {
      onEvent: (evt) => {
        this.eventSeqs.set(targetId, nextAppliedSeq(this.eventSeqs.get(targetId) ?? 0, evt));
        // 回放续订阅（fromSeq > 0）没有 start 事件：收到任何回合事件都算「接上了」，
        // 否则截断重连会被误判成「没接上」（WHTEST-994 回归）。idle 表示服务端没有回合，不算。
        if (evt.type === 'error') {
          // 服务端回合异常终态（error 事件后流即结束）：记下静态文案供收尾呈现。
          flags.attached = true;
          flags.turnError = true;
          flags.turnErrorMessage = typeof evt.message === 'string' && evt.message.trim() ? evt.message : undefined;
          return;
        }
        if (evt.type && evt.type !== 'idle') {
          if (!flags.attached) {
            // 回合首个事件到达即服务端已登记（turn_hub 里 turn 已入册，此刻拉列表才带得到
            // turnInProgress）：顺手刷一次会话列表，盖掉「列表快照早于回合注册」的蓝点窗口。
            this.emitSessionList();
          }
          flags.attached = true;
        }
      },
      onStart: (userMsg, assistantMsg) => {
        flags.attached = true;
        if (this.accountUserId) {
          // 续订阅接上的回合同样记在途标记：再次断开时刷新恢复（WHTEST-994）仍能认出这一轮。
          markInflightTurn({
            userId: this.accountUserId,
            sessionId: targetId,
            content: userMsg.content,
            startedAt: Date.now(),
          });
        }
        this.patchState(targetId, (state) => ({
          ...reduceTurnStart(state, userMsg, assistantMsg, { keepPartial }),
          error: null,
        }));
        this.emitSessionList();
      },
      // 排队位置只是前端瞬态提示：与 start 同一条即时 patch 通道，不算输出、不动收尾判定。
      onQueued: (ahead) => {
        this.patchState(targetId, (state) => reduceTurnQueued(state, ahead));
      },
      onDelta: (contentDelta, thinkingDelta) => {
        if (contentDelta || thinkingDelta) flags.receivedOutput = true;
        // WHTEST-1261：增量合并通知——状态立即生效，广播每帧最多一次。
        this.patchStateDeferred(targetId, (state) => reduceTurnDelta(state, contentDelta, thinkingDelta));
      },
      onToolCall: (toolCall) => {
        flags.receivedOutput = true;
        seenWriteToolCalls.push({ tool: toolCall.tool || toolCall.name, status: toolCall.status });
        this.patchState(targetId, (state) => reduceTurnToolCall(state, toolCall));
        if (toolCall.status === 'done' && hasQuickChatAvatarUpdate([toolCall])) {
          void syncQuickChatConfig();
        }
        if (toolCall.status === 'done' && hasPluginLifecycleChange([toolCall])) {
          document.dispatchEvent(new Event('wh:pluginschange'));
        }
        if (toolCall.status === 'done' && hasWorkflowSopWriteChange([toolCall])) {
          notifySopsChanged();
        }
        // 同收尾判定：插件域写工具逐个落定即逐个派发（生成编排工具 done 即整单落库完成）。
        for (const changedPluginId of pluginIdsChangedByTools([toolCall])) {
          dispatchPluginDataChanged(changedPluginId, 'ai_tool');
        }
      },
      onUsage: (usage) => {
        this.patchState(targetId, (state) => reduceTurnUsage(state, usage));
      },
      onDone: (result) => settle(result.session, result.assistantMessage, result.needsTitleSummary),
      onStopped: (session) => settle(session, undefined, undefined),
    };
  }

  /**
   * 续订阅：接回服务端仍在进行的回合（WHTEST-994）。
   * - 页面刷新 / 打开会话时：会话快照标了 turnInProgress 才调用，从 seq 0 回放整条流；
   * - 连接被截断（afterInterrupt）：带上本页已应用到的 seq，只补其后的事件，不重复已渲染的输出。
   *
   * 续订阅连接本身会被链路掐断（代理读超时 / 网络瞬断 / 休眠唤醒）——被掐的只是「观看通道」，
   * 服务端回合仍在继续（WHTEST-994 回归实测：掐断后页面定格在半截，既不重试也不核对终局）。
   * 因此一次尝试结束后按 chatTurnEvents.planResumeRetry 循环：截断就带最新 seq 重试
   * （已渲染内容 keepPartial，不重不丢），预算耗尽或回合已清理就拉会话详情核对真实终局；
   * 只有用户停止 / 页面卸载 / 服务端明确没有回合才按既有口径就地收尾。
   *
   * 返回是否真的接上了进行中的回合。没有回合（idle / 会话不可见 / 旧服务端没有这条路由）时静默返回 false。
   */
  async resumeTurn(
    sessionId: string,
    { afterInterrupt = false }: { afterInterrupt?: boolean } = {},
  ): Promise<boolean> {
    if (!sessionId || this.resumingIds.has(sessionId)) return false;
    if (!afterInterrupt && this.streams.get(sessionId)?.sending) return false;
    this.resumingIds.add(sessionId);
    const controller = new AbortController();
    this.controllers.set(sessionId, controller);
    let everAttached = false;
    try {
      let attempt = 0;
      let runningReconciles = 0;
      while (!controller.signal.aborted && !documentUnloading) {
        attempt += 1;
        const flags: TurnEventFlags = {
          attached: false,
          completed: false,
          receivedOutput: false,
          turnError: false,
        };
        const outcome = await this.subscribeTurnOnce(sessionId, flags, controller, {
          // 首次（页面刷新接回）从 seq 0 回放整条流；截断重连与重试都带已应用到的序号，
          // 只补其后的事件，keepPartial 保住已渲染的半截回复。
          fromSeq: afterInterrupt || attempt > 1 ? this.eventSeqs.get(sessionId) ?? 0 : 0,
          keepPartial: afterInterrupt || attempt > 1,
        });
        everAttached = everAttached || flags.attached;
        if (flags.completed) break;
        if (flags.turnError) {
          // 服务端回合异常终态：与发送流失败同一口径呈现（文案是服务端下发的静态提示）。
          clearInflightTurn(this.accountUserId, sessionId);
          this.patchState(sessionId, (state) => ({
            ...state,
            sending: false,
            pendingUser: null,
            streamingMessage: null,
            error: flags.turnErrorMessage ?? describeError(null),
            failedDraft: null,
            failedImages: null,
            failedDocuments: null,
          }));
          break;
        }
        const plan = planResumeRetry({
          outcome,
          sawTurnEvents: everAttached,
          signalAborted: controller.signal.aborted,
          documentUnloading,
          attempt,
          afterInterrupt,
        });
        if (plan.kind === 'retry') {
          await this.waitResumeRetryDelay(resumeRetryDelayMs(attempt), controller.signal);
          continue;
        }
        if (plan.kind === 'reconcile') {
          const verdict = await this.reconcileTurnAfterResume(sessionId, controller.signal);
          if (verdict === 'running') {
            // 回合仍在生成却始终接不上：多给几次机会保持续流；超过上限按停止口径收尾，
            // 把「停止 / 再试」的主动权交还给用户，不让页面定格。
            runningReconciles += 1;
            if (runningReconciles <= RESUME_RUNNING_RECONCILE_MAX) {
              await this.waitResumeRetryDelay(resumeRetryDelayMs(attempt), controller.signal);
              continue;
            }
            await this.alignStoppedAfterResume(sessionId);
          }
          // finished / stopped 已由 reconcile 落定；unknown（详情拉不到）保持现状不误标。
          break;
        }
        if (plan.alignStopped) await this.alignStoppedAfterResume(sessionId);
        // give-up（completed / 卸载 / 明确没有回合）：不改状态，终态已在事件回调里落定。
        break;
      }
    } finally {
      if (this.controllers.get(sessionId) === controller) {
        this.controllers.delete(sessionId);
      }
      this.resumingIds.delete(sessionId);
    }
    return everAttached;
  }

  /** 续订阅的一次尝试：发起 GET …/stream?fromSeq=N 并读至连接结束，返回连接层结局。 */
  private async subscribeTurnOnce(
    sessionId: string,
    flags: TurnEventFlags,
    controller: AbortController,
    { fromSeq, keepPartial }: { fromSeq: number; keepPartial: boolean },
  ): Promise<ResumeAttemptOutcome> {
    let outcome: ResumeAttemptOutcome = 'idle';
    const settleWith = (error: unknown): ResumeAttemptOutcome =>
      resolveStreamSettlement({
        completed: flags.completed,
        signalAborted: controller.signal.aborted,
        documentUnloading,
        receivedOutput: flags.receivedOutput,
        error,
      });
    try {
      await chatApi.resumeTurnStream(
        sessionId,
        this.turnEventHandlers(sessionId, flags, { keepPartial }),
        { fromSeq, signal: controller.signal },
      );
      if (flags.attached) outcome = settleWith(null);
    } catch (err) {
      // 与发送流同一口径（WHTEST-1208）：文档卸载时的 AbortError 先让出一个宏任务等 pagehide 落定。
      if (!controller.signal.aborted && isTransportInterruption(err)) {
        await new Promise<void>((resolve) => window.setTimeout(resolve, 0));
      }
      // 没收到任何事件就抛错（回放还没到连接就断了）：按连接层失败交给重试判定。
      outcome = flags.attached ? settleWith(err) : 'failed';
    }
    return outcome;
  }

  /** 重试间隔等待：用户停止 / 页面卸载时立刻返回。 */
  private waitResumeRetryDelay(ms: number, signal: AbortSignal): Promise<void> {
    return new Promise((resolve) => {
      if (signal.aborted || documentUnloading) {
        resolve();
        return;
      }
      const timer = window.setTimeout(resolve, ms);
      const onAbort = (): void => {
        window.clearTimeout(timer);
        signal.removeEventListener('abort', onAbort);
        resolve();
      };
      signal.addEventListener('abort', onAbort, { once: true });
    });
  }

  /**
   * 与服务端核对续订阅的真实终局：回合仍在生成 → running（上层继续重试）；
   * 已按「已停止」落盘 → 就地对齐；已完整落盘 → 以服务端快照收尾（内容不丢、发送态解除）。
   */
  private async reconcileTurnAfterResume(
    sessionId: string,
    signal: AbortSignal,
  ): Promise<'running' | 'finished' | 'stopped' | 'unknown'> {
    let fresh: ChatSessionDetail;
    try {
      fresh = await chatApi.getSession(sessionId);
    } catch {
      return 'unknown';
    }
    if (signal.aborted || documentUnloading) return 'unknown';
    const last = fresh.messages[fresh.messages.length - 1];
    if (fresh.turnInProgress) return 'running';
    if (
      (last && last.role === 'assistant' && (last.status === 'stopped' || last.tag === STOPPED_TAG)) ||
      (last && last.role === 'user')
    ) {
      // 服务端落盘的是「已停止」回复，或这条回合在服务端没有任何回复痕迹（部署重启把回合
      // 进程一起带走）——都不是完整结束：按停止口径就地收口，在途标记保留供「继续生成」。
      await this.alignStoppedAfterResume(sessionId);
      return 'stopped';
    }
    clearInflightTurn(this.accountUserId, sessionId);
    this.patchState(sessionId, (state) => reduceTurnFinished(state, fresh));
    this.emitSessionList();
    return 'finished';
  }

  /** 续订阅链路按「已停止」就地收尾：保留已收到内容并与服务端落盘结果对齐。 */
  private async alignStoppedAfterResume(sessionId: string): Promise<void> {
    // 在途标记保留（非用户主动停止的收尾都走这里）：服务端确实没有这条回合时（部署重启把
    // 回合进程带走）标记是「继续生成」的依据；服务端回合其实还在跑而观看链路放弃时，
    // resumeStoppedTurn 会先接回原回合、确认没有回合才重发，不会造成两条并行回合。
    this.patchState(sessionId, (state) => ({
      ...state,
      sending: false,
      pendingUser: null,
      streamingMessage: state.streamingMessage
        ? { ...state.streamingMessage, tag: STOPPED_TAG, status: 'stopped' }
        : createLocalStoppedReply(),
    }));
    await this.alignStoppedDetail(sessionId);
  }

  /**
   * 被打断回合的「继续生成」：先尝试接回服务端仍在跑的同一回合（观看链路放弃但回合还在时，
   * 直接重发会变成两条并行回合）；服务端确实没有这条回合（部署重启 / 已结束）才以原提问重发。
   */
  async resumeStoppedTurn({
    sessionId,
    content,
    options,
  }: {
    sessionId: string;
    content: string;
    options?: SendMessageOptions;
  }): Promise<void> {
    if (!sessionId || this.streams.get(sessionId)?.sending) return;
    const attached = await this.resumeTurn(sessionId);
    if (attached) return;
    clearInflightTurn(this.accountUserId, sessionId);
    await this.sendMessage({ sessionId, content, options });
  }

  async sendMessage({
    sessionId,
    content,
    options,
    onSessionCreated,
  }: {
    sessionId: string | null;
    content: string;
    options?: SendMessageOptions;
    onSessionCreated?: (session: ChatSessionDetail) => void;
  }): Promise<string | null> {
    const clean = content.trim();
    const images = options?.images?.length ? options.images : undefined;
    const documents = options?.documents?.length ? options.documents : undefined;
    if (!clean && !images?.length && !documents?.length) return sessionId;
    if (sessionId && this.streams.get(sessionId)?.sending) return sessionId;

    let targetId = sessionId;
    if (!targetId) {
      if (this.creatingSession) return null;
      this.creatingSession = true;
      this.emit();
      try {
        const handoff = options?.handoff;
        const created = await chatApi.createSession(
          handoff
            ? handoff.title || ''
            : clean.slice(0, 20) || (images?.length ? '图片对话' : documents?.length ? '文档对话' : '新建对话'),
          {
          autoTitle: !handoff,
          pluginBuilderMode: options?.pluginBuilderMode,
          layer: options?.layer,
          projectId: options?.projectId,
          currentProjectId: options?.currentProjectId,
          ...(handoff ? { handoff } : {}),
          ...(options?.executionTarget ? { executionTarget: options.executionTarget } : {}),
          ...(options?.approvalPolicy ? { approvalPolicy: options.approvalPolicy } : {}),
        });
        targetId = created.id;
        this.setLastActiveSessionId(targetId);
        onSessionCreated?.(created);
        this.emitSessionList();
      } finally {
        this.creatingSession = false;
        this.emit();
      }
    }

    if (this.streams.get(targetId)?.sending) return targetId;

    const controller = new AbortController();
    this.controllers.set(targetId, controller);
    this.setLastActiveSessionId(targetId);

    const optimisticUser: ChatMessage = {
      id: 'pending-user',
      role: 'user',
      sender: '我',
      time: nowTime(),
      content: clean,
      ...(images ? { images } : {}),
      ...(documents ? { documents } : {}),
    };

    this.patchState(targetId, (state) => ({
      ...state,
      sending: true,
      resolvingApprovalId: null,
      pendingUser: optimisticUser,
      streamingMessage: null,
      error: null,
      failedDraft: null,
      failedImages: null,
      failedDocuments: null,
    }));
    // 刷新恢复（WHTEST-994）：记录在途回合；正常完成 / 停止 / 失败时清除。
    if (this.accountUserId) {
      markInflightTurn({
        userId: this.accountUserId,
        sessionId: targetId,
        content: clean,
        startedAt: Date.now(),
      });
    }

    const flags: TurnEventFlags = {
      attached: false,
      completed: false,
      receivedOutput: false,
      turnError: false,
    };
    let settlement: StreamSettlement = 'failed';
    let failure: unknown = null;
    const settleWith = (error: unknown): StreamSettlement =>
      resolveStreamSettlement({
        completed: flags.completed,
        signalAborted: controller.signal.aborted,
        documentUnloading,
        receivedOutput: flags.receivedOutput,
        error,
      });
    try {
      await chatApi.sendMessageStream(targetId, clean, this.turnEventHandlers(targetId, flags), {
        ...options,
        signal: controller.signal,
      });
      // 读尽：done 已触发即完整收尾；没有 done 则是服务端 / 代理提前收尾，交给落定判定。
      settlement = settleWith(null);
    } catch (err) {
      // 浏览器在文档卸载（刷新 / 整页跳转 / 开发服务器整页重载）时以 AbortError 中断在途请求，而 signal
      // 并未 aborted。卸载序列同步派发 pagehide：先让出一个宏任务再判定，才不会把「页面正在离开」当成用户停止。
      if (!controller.signal.aborted && isTransportInterruption(err)) {
        await new Promise<void>((resolve) => window.setTimeout(resolve, 0));
      }
      settlement = settleWith(err);
      failure = err;
    }

    if (flags.turnError) {
      // 服务端回合异常终态（error 事件后流即结束）：以服务端下发的静态文案呈现，按失败收尾。
      clearInflightTurn(this.accountUserId, targetId);
      this.patchState(targetId, (state) => ({
        ...state,
        sending: false,
        pendingUser: null,
        streamingMessage: null,
        error: flags.turnErrorMessage ?? describeError(failure),
        failedDraft: clean,
        failedImages: images ?? null,
        failedDocuments: documents ?? null,
      }));
    } else if (settlement === 'interrupted') {
      // 页面还在、连接却被截断（代理超时 / 网络抖动）：回合在服务端继续（WHTEST-994），
      // 先带着已应用到的 seq 接回去；接不上时 resumeTurn 自己按「已停止」与服务端对齐。
      await this.resumeTurn(targetId, { afterInterrupt: true });
      if (this.controllers.get(targetId) === controller) {
        this.controllers.delete(targetId);
      }
      return targetId;
    }
    if (settlement === 'stopped') {
      // 用户主动停止：回合到此为止，在途标记随之清除。
      clearInflightTurn(this.accountUserId, targetId);
      // WHTEST-1142 / 1226：还没有任何流式消息（首个输出之前、start 事件尚未到达就点了停止）：本地补一条
      // 「已停止」占位，否则列表里只剩用户提问、看不出这一轮是停了还是没答，「对话已暂停」也没有挂载点。
      this.patchState(targetId, (state) => ({
        ...state,
        sending: false,
        streamingMessage: state.streamingMessage
          ? { ...state.streamingMessage, tag: STOPPED_TAG, status: 'stopped' }
          : createLocalStoppedReply(),
      }));
      await this.alignStoppedDetail(targetId);
    } else if (settlement === 'failed') {
      clearInflightTurn(this.accountUserId, targetId);
      this.patchState(targetId, (state) => ({
        ...state,
        sending: false,
        pendingUser: null,
        streamingMessage: null,
        error: describeError(failure),
        failedDraft: clean,
        failedImages: images ?? null,
        failedDocuments: documents ?? null,
      }));
    }
    // unloading：页面即将销毁，不改状态、不清在途标记；completed / stopped 终态已在事件回调里落定。

    if (this.controllers.get(targetId) === controller) {
      this.controllers.delete(targetId);
    }
    return targetId;
  }

  async reissueApproval({
    sessionId,
    requestId,
  }: {
    sessionId: string;
    requestId: string;
  }): Promise<void> {
    const existing = this.streams.get(sessionId);
    if (existing?.sending || existing?.resolvingApprovalId || existing?.reissuingApprovalId) return;

    this.setLastActiveSessionId(sessionId);
    this.patchState(sessionId, (state) => ({
      ...state,
      reissuingApprovalId: requestId,
      error: null,
    }));
    try {
      const res = await chatApi.reissueApproval(sessionId, requestId);
      this.patchState(sessionId, (state) => ({
        ...state,
        reissuingApprovalId: null,
        completedSession: res.session,
        completedSeq: state.completedSeq + 1,
      }));
      this.emitSessionList();
    } catch (err) {
      this.patchState(sessionId, (state) => ({
        ...state,
        reissuingApprovalId: null,
        error: describeError(err),
      }));
    }
  }

  async resumeApproval({
    sessionId,
    requestId,
    decision,
    targetMessage,
  }: {
    sessionId: string;
    requestId: string;
    decision: 'allow' | 'deny';
    targetMessage?: ChatMessage | null;
  }): Promise<void> {
    const existing = this.streams.get(sessionId);
    if (existing?.sending || existing?.resolvingApprovalId || existing?.reissuingApprovalId) return;

    const controller = new AbortController();
    this.controllers.set(sessionId, controller);
    this.setLastActiveSessionId(sessionId);

    this.patchState(sessionId, (state) => ({
      ...state,
      sending: true,
      resolvingApprovalId: requestId,
      streamingMessage: targetMessage
        ? {
            ...targetMessage,
            toolCalls: (targetMessage.toolCalls ?? []).map((call) =>
              call.approvalId === requestId ? { ...call, status: 'running' } : call,
            ),
          }
        : null,
      error: null,
      failedDraft: null,
      failedImages: null,
      failedDocuments: null,
    }));

    let completed = false;
    let receivedOutput = false;
    let settlement: StreamSettlement = 'failed';
    let failure: unknown = null;
    try {
      await chatApi.resumeApprovalStream(
        sessionId,
        requestId,
        decision,
        {
          onDelta: (contentDelta, thinkingDelta) => {
            if (contentDelta || thinkingDelta) receivedOutput = true;
            // WHTEST-1261：审批续跑的流式输出同样合并通知（状态即时生效，广播每帧一次）。
            this.patchStateDeferred(sessionId, (state) => {
              const prev: ChatMessage = state.streamingMessage ?? {
                id: 'resuming-assistant',
                role: 'assistant',
                content: '',
              };
              return {
                ...state,
                streamingMessage: {
                  ...prev,
                  content: `${prev.content || ''}${contentDelta}`,
                  thinking: thinkingDelta ? `${prev.thinking || ''}${thinkingDelta}` : prev.thinking,
                },
              };
            });
          },
          onToolCall: (toolCall) => {
            receivedOutput = true;
            this.patchState(sessionId, (state) => {
              const prev: ChatMessage = state.streamingMessage ?? {
                id: 'resuming-assistant',
                role: 'assistant',
                content: '',
              };
              return {
                ...state,
                streamingMessage: {
                  ...prev,
                  toolCalls: upsertToolCallList(prev.toolCalls, toolCall),
                },
              };
            });
            if (toolCall.status === 'done' && hasQuickChatAvatarUpdate([toolCall])) {
              void syncQuickChatConfig();
            }
            if (toolCall.status === 'done' && hasWorkflowSopWriteChange([toolCall])) {
              notifySopsChanged();
            }
          },
          onUsage: (usage) => {
            this.patchState(sessionId, (state) => reduceTurnUsage(state, usage));
          },
          onDone: (assistantMessage, session, needsTitleSummary) => {
            completed = true;
            this.patchState(sessionId, (state) => ({
              ...state,
              sending: false,
              resolvingApprovalId: null,
              streamingMessage: null,
              liveUsage: null,
              completedSession: session,
              completedSeq: state.completedSeq + 1,
            }));
            this.emitSessionList();
            if (hasQuickChatAvatarUpdate(assistantMessage.toolCalls)) {
              void syncQuickChatConfig();
            }
            if (hasWorkflowSopWriteChange(assistantMessage.toolCalls)) {
              notifySopsChanged();
            }
            if (needsTitleSummary || session.autoTitle) {
              this.triggerAutoTitleSummary(session.id);
            }
          },
        },
        controller.signal,
      );
      // 读尽：done 已触发即完整收尾；没有 done 则是服务端 / 代理提前收尾，交给落定判定。
      settlement = resolveStreamSettlement({
        completed,
        signalAborted: controller.signal.aborted,
        documentUnloading,
        receivedOutput,
        error: null,
      });
    } catch (err) {
      // 与 sendMessageStream 同一口径（WHTEST-1208）：浏览器在文档卸载（刷新 / 整页跳转）时以 AbortError
      // 中断在途请求而 signal 并未 aborted，先让出一个宏任务等 pagehide 落定，不把「页面正在离开」当成用户停止。
      if (!controller.signal.aborted && isTransportInterruption(err)) {
        await new Promise<void>((resolve) => window.setTimeout(resolve, 0));
      }
      settlement = resolveStreamSettlement({
        completed,
        signalAborted: controller.signal.aborted,
        documentUnloading,
        receivedOutput,
        error: err,
      });
      failure = err;
    }

    if (settlement === 'stopped' || settlement === 'interrupted') {
      // 用户停止 / 传输中断：已收到的内容按「已停止」保留并与服务端对齐；中断不按失败报错，内容不丢。
      this.patchState(sessionId, (state) => ({
        ...state,
        sending: false,
        resolvingApprovalId: null,
        streamingMessage: state.streamingMessage
          ? { ...state.streamingMessage, tag: STOPPED_TAG, status: 'stopped' }
          : null,
      }));
      await this.alignStoppedDetail(sessionId);
    } else if (settlement === 'failed') {
      const isExpiredErr =
        (failure instanceof ApiError && failure.status === 409) ||
        String(failure).includes('approval_session_expired');
      this.patchState(sessionId, (state) => ({
        ...state,
        sending: false,
        resolvingApprovalId: null,
        streamingMessage: null,
        error: describeError(failure),
      }));
      if (isExpiredErr) {
        void this.syncExpiredApproval(sessionId, requestId);
      }
    }
    // unloading：页面即将销毁，不改状态；completed：onDone 已落定。

    if (this.controllers.get(sessionId) === controller) {
      this.controllers.delete(sessionId);
    }
  }
}

export const chatStreamStore = new ChatStreamStore();


export function useSessionStream(sessionId: string | null): SessionStreamState {
  return useSyncExternalStore(
    chatStreamStore.subscribe,
    () => chatStreamStore.getSnapshot(sessionId),
    () => IDLE_STREAM_STATE,
  );
}

const EMPTY_SENDING_IDS: ReadonlySet<string> = new Set();

export function useSendingSessionIds(): ReadonlySet<string> {
  return useSyncExternalStore(
    chatStreamStore.subscribe,
    chatStreamStore.getSendingSessionIds,
    () => EMPTY_SENDING_IDS,
  );
}
