/**
 * LLM 对话页接口层：全部走 lib/api.ts 的 apiFetch（自动带凭据、统一错误）。
 * 路径与字段均按 curl 实测校准：/api/v1/chat/sessions、messages、context、memories、prompts。
 */
import { useCallback, useEffect, useRef, useState } from 'react';
import { ApiError, apiFetch, apiRequest, getToken, redirectToLogin } from '../../lib/api';
import { recordServerClockSample, recordSessionClockSamples } from './approvalClock';
import {
  CHAT_ERROR_COPY,
  describeChatError,
  isNetworkTransportError,
  type ChatErrorLanguage,
} from './chatErrorCopy';
import {
  CHAT_MESSAGE_PAGE_SIZE,
  mergePrependedMessages,
  mergeUpdatedTailDetail,
} from './chatMessagePagination';
import { subscribeProjectChanged } from '../projects/ProjectsPage.api';
import { subscribeAiModelsChanged } from '../settings/panes/models/ModelConfigApi';
import {
  WORKFLOW_SOPS_CHANGED_EVENT,
  fetchSops,
  type WorkflowSopRecord,
} from '../settings/panes/sops/WorkflowSops.api';
import type {
  AcceptCasesResponse,
  AgentWakeup,
  AgentWakeupDraft,
  AgentWakeupRunsResponse,
  AgentWakeupsResponse,
  ChatContextWindow,
  ChatDocumentAttachment,
  ChatStreamUsageEvent,
  ChatExecutionTarget,
  ChatImageAttachment,
  ChatLayer,
  ChatMemory,
  ChatMessage,
  ChatModelsResponse,
  ChatPrompt,
  ChatSessionDetail,
  ChatSessionsResponse,
  ChatToolCall,
  ExtractMemoryResponse,
  MemoriesResponse,
  MemoryDraft,
  MemoryMarkdownResponse,
  MemoryType,
  PromptDraft,
  PromptsResponse,
  RunWakeupNowResponse,
  SendMessageResponse,
} from './ChatPage.types';

/**
 * 轮次导轨跨页跳转的最大跳数（WHTEST-969）。服务端单次跳转跨度上限 MAX_JUMP_SPAN=400 条，
 * 30 跳 ≈ 12000 条，覆盖导轨最近 500 轮索引窗口内的深历史；超出预算不再静默复位，
 * 而是经 olderError 在历史条给出「继续向上翻页」的可操作提示。
 */
export const TURN_JUMP_MAX_HOPS = 30;

/** 插件转交任务的系统会话范围（host.openChat 带来的标题与工具白名单）。 */
export interface ChatHandoffScope {
  pluginId: string;
  title?: string;
  tools?: string[];
  /** 转交 id（插件占位行的 handoffId）：服务端据此在回合结束时收口插件里的占位行。 */
  ref?: string;
}

export interface SendMessageOptions {
  model?: string;
  thinkingLevel?: string;
  sopMode?: boolean;
  sopId?: string;
  pluginBuilderMode?: boolean;
  layer?: ChatLayer;
  projectId?: string;
  currentProjectId?: string;
  executionTarget?: ChatExecutionTarget | null;
  /** 新会话可选的工具审批策略覆盖（为空则继承全局默认）。 */
  approvalPolicy?: string;
  /** 插件转交（host.openChat）：新建系统执行会话并带任务范围（标题 + 工具白名单）。 */
  handoff?: ChatHandoffScope;
  images?: ChatImageAttachment[];
  documents?: ChatDocumentAttachment[];
}

export interface SendMessageStreamOptions extends SendMessageOptions {
  /** 用户点「停止」时中断请求；中断按正常收尾处理，不提示错误。 */
  signal?: AbortSignal;
}

export interface StreamMessageHandlers {
  onStart?: (userMessage: ChatMessage, assistantMessage: ChatMessage) => void;
  /**
   * 回合在模型并发闸门外排队（type=queued）：ahead = 前面还有几个回合；ahead = null 表示闸门已准入、
   * 不再排队（回到默认生成文案）。只在首个输出之前出现。
   */
  onQueued?: (ahead: number | null) => void;
  onDelta?: (contentDelta: string, thinkingDelta: string) => void;
  onToolCall?: (toolCall: ChatToolCall) => void;
  onUsage?: (usage: ChatStreamUsageEvent) => void;
  onDone?: (result: SendMessageResponse) => void;
  /** 每个原始事件（含 seq）：用于断线重连时告诉服务端已应用到哪里（WHTEST-994）。 */
  onEvent?: (event: { type?: string; seq?: number; message?: string }) => void;
  /** 回合被停止的终态：服务端已把已生成内容落成「已停止」（WHTEST-994）。 */
  onStopped?: (session: ChatSessionDetail | null) => void;
  /** 没有进行中的回合（仅续订阅会出现）。 */
  onIdle?: () => void;
}

export interface StreamApprovalHandlers {
  onDelta?: (contentDelta: string, thinkingDelta: string) => void;
  onToolCall?: (toolCall: ChatToolCall) => void;
  onUsage?: (usage: ChatStreamUsageEvent) => void;
  onDone?: (assistantMessage: ChatMessage, session: ChatSessionDetail, needsTitleSummary?: boolean) => void;
}

export interface ReissueApprovalResponse {
  approval: {
    requestId: string;
    previousRequestId: string;
    serverNow?: string;
    expiresAt: string;
    ttlSeconds: number;
    remainingSeconds?: number;
    mode: string;
  };
  assistantMessage: ChatMessage;
  session: ChatSessionDetail;
}

interface RawSseChatEvent {
  type?: string;
  userMessage?: ChatMessage;
  assistantMessage?: ChatMessage;
  content?: string;
  thinking?: string;
  toolCall?: ChatToolCall;
  usage?: ChatStreamUsageEvent;
  approval?: {
    requestId?: string;
    serverNow?: string;
    expiresAt?: string;
    ttlSeconds?: number;
    remainingSeconds?: number;
  };
  session?: ChatSessionDetail;
  needsTitleSummary?: boolean;
  /** 事件在回合内的序号（从 1 递增）：断线重连时告诉服务端已应用到哪里（WHTEST-994）。 */
  seq?: number;
  /** 服务端回合异常终态（type=error）的静态文案。 */
  message?: string;
  /** 工具执行期进度文本（type=tool_progress；进度已同时合入 toolCall.progressText）。 */
  text?: string;
  /** 排队位置（type=queued）：模型并发闸门外前面还有几个回合；null = 已准入、不再排队。 */
  ahead?: number | null;
}

async function consumeChatSseResponse(
  response: Response,
  onEvent: (evt: RawSseChatEvent) => void,
  signal?: AbortSignal,
): Promise<void> {
  if (response.status === 401) {
    redirectToLogin();
    throw new ApiError('登录状态已失效，请重新登录', 401, null);
  }
  if (!response.ok || !response.body) {
    let message = `请求失败（${response.status}）`;
    let payload: unknown = null;
    try {
      payload = await response.json();
      const body = payload as { detail?: string; message?: string };
      message = body.detail || body.message || message;
    } catch {
      /* ignore non-json */
    }
    throw new ApiError(message, response.status, payload);
  }

  const reader = response.body.getReader();
  const decoder = new TextDecoder('utf-8');
  let buffer = '';

  /** 用户主动停止：取消读取并以正常收尾返回，不向上抛错。 */
  const cancelQuietly = async () => {
    try {
      await reader.cancel();
    } catch {
      /* 流已关闭时无需再取消 */
    }
  };

  const processEventBlock = (block: string) => {
    const lines = block.split(/\r?\n/);
    const dataLines = lines
      .filter((line) => line.startsWith('data:'))
      .map((line) => line.slice(5).trimStart());
    if (dataLines.length === 0) return;
    const raw = dataLines.join('\n');
    if (!raw || raw === '[DONE]') return;
    onEvent(JSON.parse(raw) as RawSseChatEvent);
  };

  while (true) {
    if (signal?.aborted) {
      await cancelQuietly();
      return;
    }
    let chunk: ReadableStreamReadResult<Uint8Array>;
    try {
      chunk = await reader.read();
    } catch (err) {
      // fetch 带 signal 时，abort 会让挂起的 read 抛 AbortError：同样安静返回。
      if (signal?.aborted) return;
      throw err;
    }
    if (chunk.done) break;
    buffer += decoder.decode(chunk.value, { stream: true });
    let sepIndex = buffer.indexOf('\n\n');
    while (sepIndex !== -1) {
      const block = buffer.slice(0, sepIndex);
      buffer = buffer.slice(sepIndex + 2);
      processEventBlock(block);
      sepIndex = buffer.indexOf('\n\n');
    }
  }
  if (buffer.trim()) {
    processEventBlock(buffer);
  }
}

function query(params: Record<string, string | undefined>): string {
  const search = new URLSearchParams();
  Object.entries(params).forEach(([key, value]) => {
    if (value) search.set(key, value);
  });
  const text = search.toString();
  return text ? `?${text}` : '';
}

/**
 * 把一条对话流事件分发给处理器（发送流与续订阅共用，WHTEST-994）：done 返回最终结果，其余原样带回。
 * 事件上的 seq 由调用方经 onEvent 记下，连接中断后重连时告诉服务端从哪里继续。
 */
function dispatchChatStreamEvent(
  evt: RawSseChatEvent,
  handlers: StreamMessageHandlers,
  previous: SendMessageResponse | null,
): SendMessageResponse | null {
  const receivedAt = Date.now();
  handlers.onEvent?.(evt);
  if (evt.approval) {
    recordServerClockSample(
      {
        approvalId: evt.approval.requestId,
        serverNow: evt.approval.serverNow,
        expiresAt: evt.approval.expiresAt,
        remainingSeconds: evt.approval.remainingSeconds,
      },
      receivedAt,
    );
  }
  if (evt.toolCall) {
    recordServerClockSample(evt.toolCall, receivedAt);
  }
  if (evt.type === 'start' && evt.userMessage && evt.assistantMessage) {
    handlers.onStart?.(evt.userMessage, evt.assistantMessage);
  } else if (evt.type === 'delta') {
    handlers.onDelta?.(evt.content || '', evt.thinking || '');
  } else if (
    (evt.type === 'tool_call' ||
      evt.type === 'tool_started' ||
      evt.type === 'approval_requested') &&
    evt.toolCall
  ) {
    handlers.onToolCall?.(evt.toolCall);
  } else if (evt.type === 'tool_progress' && evt.toolCall) {
    // 工具执行期进度（还在干活的心跳）：复用工具卡 upsert（同一张卡只保留最新一条 progressText），
    // 断线重连回放的重复 / 未知 toolCallId 进度都安全落在同一状态机上。
    handlers.onToolCall?.({ ...evt.toolCall, progressText: evt.text ?? evt.toolCall.progressText });
  } else if (evt.type === 'usage' && evt.usage) {
    handlers.onUsage?.(evt.usage);
  } else if (evt.type === 'queued') {
    // 排队位置：纯前端提示，不算输出（不动 receivedOutput）；ahead=null 表示已准入，清掉排队态。
    handlers.onQueued?.(typeof evt.ahead === 'number' ? evt.ahead : evt.ahead === null ? null : 0);
  } else if (evt.type === 'done' && evt.userMessage && evt.assistantMessage && evt.session) {
    recordSessionClockSamples(evt.session, receivedAt);
    const result: SendMessageResponse = {
      userMessage: evt.userMessage,
      assistantMessage: evt.assistantMessage,
      session: evt.session,
      needsTitleSummary: evt.needsTitleSummary,
    };
    handlers.onDone?.(result);
    return result;
  } else if (evt.type === 'stopped') {
    handlers.onStopped?.(evt.session ?? null);
  } else if (evt.type === 'idle') {
    handlers.onIdle?.();
  }
  return previous;
}

export const chatApi = {
  /** 上传并预解析一个对话文档（存基座文件服务，返回轻量附件元数据）。 */
  async uploadDocument(file: File): Promise<ChatDocumentAttachment> {
    const form = new FormData();
    form.append('file', file, file.name || 'document');
    form.append('purpose', 'chat');
    const uploaded = await apiRequest<{
      item?: { id?: string; filename?: string; contentType?: string; size?: number };
    }>('/api/v1/files', { method: 'POST', body: form });
    const meta = uploaded?.item;
    if (!meta?.id) {
      throw new ApiError('文档上传失败', 500, uploaded);
    }
    try {
      const parsed = await apiRequest<{
        kind?: string;
        mediaType?: string;
        chars?: number;
        truncated?: boolean;
      }>(`/api/v1/files/${encodeURIComponent(meta.id)}/parse`, {
        method: 'POST',
        readOnly: true,
      });
      return {
        id: meta.id,
        fileId: meta.id,
        name: meta.filename || file.name || 'document',
        kind: parsed.kind || 'document',
        mediaType: parsed.mediaType || meta.contentType || '',
        bytes: meta.size ?? file.size,
        chars: parsed.chars ?? 0,
        truncated: Boolean(parsed.truncated),
      };
    } catch (err) {
      try {
        await apiRequest(`/api/v1/files/${encodeURIComponent(meta.id)}`, {
          method: 'DELETE',
          readOnly: true,
        });
      } catch {
        /* 清理失败不影响把解析错误交给调用方 */
      }
      throw err;
    }
  },
  async deleteDocument(fileId: string): Promise<void> {
    await apiRequest(`/api/v1/files/${encodeURIComponent(fileId)}`, { method: 'DELETE' });
  },
  async getMainSession(options?: { summaryOnly?: boolean }) {
    const res = await apiRequest<ChatSessionDetail>(
      `/api/v1/chat/main-session${query({
        tzOffsetMinutes: String(-new Date().getTimezoneOffset()),
        summaryOnly: options?.summaryOnly ? 'true' : undefined,
      })}`,
    );
    recordSessionClockSamples(res);
    return res;
  },
  async listSessions(keyword = '', ensureMain = true, options?: { summaryOnly?: boolean }) {
    // 会话时间按查看者时区渲染（与发送消息的 tzOffsetMinutes 同一约定，WHTEST-699/737）。
    // 列表接口默认仅拉摘要，消息正文由 getSession 分页按需加载。
    const summaryOnly = options?.summaryOnly ?? true;
    const res = await apiRequest<ChatSessionsResponse>(
      `/api/v1/chat/sessions${query({
        keyword,
        ensureMain: ensureMain ? 'true' : undefined,
        summaryOnly: summaryOnly ? 'true' : undefined,
        tzOffsetMinutes: String(-new Date().getTimezoneOffset()),
      })}`,
    );
    const receivedAt = Date.now();
    recordServerClockSample({ serverNow: res.serverNow }, receivedAt);
    for (const item of res.items ?? []) {
      recordSessionClockSamples(item, receivedAt);
    }
    return res;
  },
  async getSession(
    id: string,
    options?: { limit?: number; beforeId?: string | null; untilId?: string | null },
  ) {
    const limitVal =
      typeof options?.limit === 'number' && options.limit > 0 ? String(Math.floor(options.limit)) : undefined;
    const beforeVal = options?.beforeId ? options.beforeId.trim() : undefined;
    const untilVal = options?.untilId ? options.untilId.trim() : undefined;
    const res = await apiRequest<ChatSessionDetail>(
      `/api/v1/chat/sessions/${encodeURIComponent(id)}${query({
        tzOffsetMinutes: String(-new Date().getTimezoneOffset()),
        limit: limitVal,
        before_id: beforeVal || undefined,
        until_id: untilVal || undefined,
      })}`,
    );
    recordSessionClockSamples(res);
    return res;
  },
  createSession(
    title: string,
    options?: {
      autoTitle?: boolean;
      pluginBuilderMode?: boolean;
      layer?: ChatLayer;
      projectId?: string;
      currentProjectId?: string;
      /** 新会话沿用当前所选模型（WHTEST-707 / 715）：随创建请求一次写进会话。 */
      model?: string;
      /** 新会话沿用当前所选执行节点（如插件转交继承节点）：随创建请求一次写进会话。 */
      executionTarget?: ChatExecutionTarget | null;
      /** 新会话可选的工具审批策略覆盖（为空则继承全局默认）。 */
      approvalPolicy?: string;
      /** 插件转交：创建系统执行会话并带任务范围（标题 + 工具白名单）。 */
      handoff?: ChatHandoffScope;
    },
  ) {
    const body: Record<string, unknown> = { title };
    if (options?.model) body.model = options.model;
    if (options?.autoTitle !== undefined) body.autoTitle = options.autoTitle;
    if (options?.pluginBuilderMode) body.pluginBuilderMode = true;
    if (options?.layer) body.layer = options.layer;
    if (options?.projectId) body.projectId = options.projectId;
    if (options?.currentProjectId !== undefined) body.currentProjectId = options.currentProjectId;
    if (options?.executionTarget) body.executionTarget = options.executionTarget;
    if (options?.approvalPolicy) body.approvalPolicy = options.approvalPolicy;
    if (options?.handoff) body.handoff = options.handoff;
    return apiRequest<ChatSessionDetail>('/api/v1/chat/sessions', {
      method: 'POST',
      json: body,
    });
  },
  renameSession(id: string, title: string) {
    return apiRequest<ChatSessionDetail>(`/api/v1/chat/sessions/${encodeURIComponent(id)}`, {
      method: 'PATCH',
      json: { title },
    });
  },
  /** 显式选择模型即落库（WHTEST-707）：未发送就刷新也能从会话详情恢复该选择。 */
  updateSessionModel(id: string, modelId: string) {
    return apiRequest<ChatSessionDetail>(`/api/v1/chat/sessions/${encodeURIComponent(id)}`, {
      method: 'PATCH',
      json: { model: modelId },
    });
  },
  /** 为单个会话单独设置工具权限策略（空串表示恢复跟随全局默认）。 */
  updateSessionApprovalPolicy(id: string, approvalPolicy: string) {
    return apiRequest<ChatSessionDetail>(`/api/v1/chat/sessions/${encodeURIComponent(id)}`, {
      method: 'PATCH',
      json: { approvalPolicy },
    });
  },
  /**
   * 会话自己记住所选的专题提示词（WHTEST-1241）：只影响这一个会话，刷新后仍是它所选的。
   * 服务端只把它落在用户专题会话上（主会话 / 系统执行会话沿用既有口径，不保存自选）。
   */
  updateSessionPrompt(id: string, promptId: string) {
    return apiRequest<ChatSessionDetail>(`/api/v1/chat/sessions/${encodeURIComponent(id)}`, {
      method: 'PATCH',
      json: { promptId },
    });
  },
  /** 当前用户在服务端的「当前项目」指针（平台层没有项目上下文时，「去策略配置」要知道去哪个项目）。 */
  readCurrentProjectId() {
    return apiRequest<{ projectId?: string | null }>('/api/v1/projects/me/current');
  },
  deleteSession(id: string) {
    return apiRequest<unknown>(`/api/v1/chat/sessions/${encodeURIComponent(id)}`, { method: 'DELETE' });
  },
  summarizeTitle(id: string, options?: { onlyIfPending?: boolean }) {
    return apiRequest<ChatSessionDetail>(
      `/api/v1/chat/sessions/${encodeURIComponent(id)}/summarize-title`,
      {
        method: 'POST',
        json: options?.onlyIfPending !== undefined ? { onlyIfPending: options.onlyIfPending } : {},
      },
    );
  },
  listModels(projectId?: string | null) {
    const pid = (projectId || '').trim();
    const qs = pid
      ? `?project_scope=true&project_id=${encodeURIComponent(pid)}`
      : '?project_scope=true';
    return apiRequest<ChatModelsResponse>(`/api/v1/ai/models${qs}`);
  },
  async sendMessage(id: string, content: string, options?: SendMessageOptions) {
    const res = await apiRequest<SendMessageResponse>(
      `/api/v1/chat/sessions/${encodeURIComponent(id)}/messages`,
      { method: 'POST', json: { content, tzOffsetMinutes: -new Date().getTimezoneOffset(), ...options } },
    );
    const receivedAt = Date.now();
    recordSessionClockSamples(res.session, receivedAt);
    for (const tc of res.assistantMessage?.toolCalls ?? []) {
      recordServerClockSample(tc, receivedAt);
    }
    return res;
  },
  async sendMessageStream(
    id: string,
    content: string,
    handlers: StreamMessageHandlers,
    options?: SendMessageStreamOptions,
  ): Promise<SendMessageResponse | null> {
    const { signal, ...payload } = options ?? {};
    const headers = new Headers({
      'Content-Type': 'application/json',
      Accept: 'text/event-stream',
    });
    const token = getToken();
    if (token) headers.set('Authorization', `Bearer ${token}`);

    const response = await fetch(`/api/v1/chat/sessions/${encodeURIComponent(id)}/messages/stream`, {
      method: 'POST',
      credentials: 'include',
      headers,
      body: JSON.stringify({ content, tzOffsetMinutes: -new Date().getTimezoneOffset(), ...payload }),
      signal,
    });

    let finalResult: SendMessageResponse | null = null;
    await consumeChatSseResponse(
      response,
      (evt) => {
        finalResult = dispatchChatStreamEvent(evt, handlers, finalResult);
      },
      signal,
    );
    return finalResult;
  },

  /**
   * 续订阅会话当前回合（WHTEST-994）：页面刷新 / 连接中断后接回服务端仍在进行的生成。
   * fromSeq 之前的事件本页面已经应用过，服务端只回放其后的事件——不丢、不重、不乱序。
   * 没有进行中的回合时服务端只回一条 idle；会话不可见、或老服务端没有这条路由（404 / 405）
   * 同样按「没有回合」处理：续订阅是页面自己发起的旁路请求，不打扰用户。
   */
  async resumeTurnStream(
    sessionId: string,
    handlers: StreamMessageHandlers,
    options: { fromSeq?: number; signal?: AbortSignal } = {},
  ): Promise<void> {
    const { signal } = options;
    const fromSeq = Math.max(0, Math.floor(options.fromSeq ?? 0));
    let response: Response;
    try {
      response = await apiFetch(
        '/api/v1/chat/sessions/' + encodeURIComponent(sessionId) + '/stream?fromSeq=' + String(fromSeq),
        { headers: { Accept: 'text/event-stream' }, credentials: 'include', signal },
      );
    } catch (err) {
      // 带 signal 的 fetch 被中止时抛 AbortError：按安静返回处理（与发送流同一口径）。
      if (signal?.aborted) return;
      throw err;
    }
    if (!response.ok) {
      await response.body?.cancel().catch(() => undefined);
      handlers.onIdle?.();
      return;
    }
    await consumeChatSseResponse(
      response,
      (evt) => {
        dispatchChatStreamEvent(evt, handlers, null);
      },
      signal,
    );
  },

  /** 停止会话正在后台生成的回合（WHTEST-994）：生成不再跟随连接，停止必须显式告诉服务端。 */
  stopTurn(sessionId: string) {
    return apiRequest<{ stopped: boolean }>(
      '/api/v1/chat/sessions/' + encodeURIComponent(sessionId) + '/stop',
      { method: 'POST', readOnly: true },
    );
  },
  async resumeApprovalStream(
    sessionId: string,
    requestId: string,
    decision: 'allow' | 'deny',
    handlers: StreamApprovalHandlers,
    signal?: AbortSignal,
  ): Promise<void> {
    const headers = new Headers({
      'Content-Type': 'application/json',
      Accept: 'text/event-stream',
    });
    const token = getToken();
    if (token) headers.set('Authorization', `Bearer ${token}`);

    const response = await fetch(
      `/api/v1/chat/sessions/${encodeURIComponent(sessionId)}/approvals/${encodeURIComponent(requestId)}/stream`,
      {
        method: 'POST',
        credentials: 'include',
        headers,
        body: JSON.stringify({ decision }),
        signal,
      },
    );
    await consumeChatSseResponse(response, (evt) => {
      const receivedAt = Date.now();
      if (evt.approval) {
        recordServerClockSample(
          {
            approvalId: evt.approval.requestId,
            serverNow: evt.approval.serverNow,
            expiresAt: evt.approval.expiresAt,
            remainingSeconds: evt.approval.remainingSeconds,
          },
          receivedAt,
        );
      }
      if (evt.toolCall) {
        recordServerClockSample(evt.toolCall, receivedAt);
      }
      if (evt.type === 'delta') {
        handlers.onDelta?.(evt.content || '', evt.thinking || '');
      } else if (
        (evt.type === 'tool_call' ||
          evt.type === 'tool_started' ||
          evt.type === 'approval_requested') &&
        evt.toolCall
      ) {
        handlers.onToolCall?.(evt.toolCall);
      } else if (evt.type === 'tool_progress' && evt.toolCall) {
        handlers.onToolCall?.({
          ...evt.toolCall,
          progressText: evt.text ?? evt.toolCall.progressText,
        });
      } else if (evt.type === 'usage' && evt.usage) {
        handlers.onUsage?.(evt.usage);
      } else if (evt.type === 'done' && evt.assistantMessage && evt.session) {
        recordSessionClockSamples(evt.session, receivedAt);
        handlers.onDone?.(evt.assistantMessage, evt.session, evt.needsTitleSummary);
      }
    }, signal);
  },
  async reissueApproval(sessionId: string, requestId: string) {
    const res = await apiRequest<ReissueApprovalResponse>(
      `/api/v1/chat/sessions/${encodeURIComponent(sessionId)}/approvals/${encodeURIComponent(requestId)}/reissue`,
      { method: 'POST' },
    );
    const receivedAt = Date.now();
    recordServerClockSample(
      {
        approvalId: res.approval.requestId,
        serverNow: res.approval.serverNow,
        expiresAt: res.approval.expiresAt,
        remainingSeconds: res.approval.remainingSeconds,
      },
      receivedAt,
    );
    recordSessionClockSamples(res.session, receivedAt);
    return res;
  },
  acceptCases(id: string, count: number) {
    return apiRequest<AcceptCasesResponse>(
      `/api/v1/chat/sessions/${encodeURIComponent(id)}/accept-cases`,
      { method: 'POST', json: { count } },
    );
  },
  getContext(
    sessionId?: string | null,
    model?: string | null,
    layer?: ChatLayer,
    projectId?: string | null,
  ) {
    return apiRequest<ChatContextWindow>(
      `/api/v1/chat/context${query({
        session_id: sessionId || undefined,
        model: model || undefined,
        layer: layer || undefined,
        project_id: (projectId || '').trim() || undefined,
      })}`,
    );
  },
  toggleFragment(fragmentId: string, sessionId?: string | null, model?: string | null) {
    return apiRequest<ChatContextWindow>(
      `/api/v1/chat/context/fragments/${encodeURIComponent(fragmentId)}/toggle${query({ session_id: sessionId || undefined, model: model || undefined })}`,
      { method: 'POST' },
    );
  },
  setAutoTrim(enabled: boolean, sessionId?: string | null, model?: string | null) {
    return apiRequest<ChatContextWindow>(
      `/api/v1/chat/context/auto-trim${query({ session_id: sessionId || undefined, model: model || undefined })}`,
      {
        method: 'POST',
        json: { enabled },
      },
    );
  },
  compressHistory(sessionId?: string | null, model?: string | null) {
    return apiRequest<ChatContextWindow>(
      `/api/v1/chat/context/compress-history${query({ session_id: sessionId || undefined, model: model || undefined })}`,
      { method: 'POST' },
    );
  },
  // 长期记忆严格按用户隔离：只读写当前登录用户本人的记忆，接口不再带项目 / 范围参数。
  listMemories(type: 'all' | MemoryType = 'all', keyword = '') {
    return apiRequest<MemoriesResponse>(
      `/api/v1/chat/memories${query({
        type,
        keyword,
      })}`,
    );
  },
  getMemoryMarkdown() {
    return apiRequest<MemoryMarkdownResponse>('/api/v1/chat/memories/markdown');
  },
  createMemory(draft: MemoryDraft) {
    return apiRequest<ChatMemory>('/api/v1/chat/memories', {
      method: 'POST',
      json: draft,
    });
  },
  updateMemory(id: string, draft: MemoryDraft) {
    return apiRequest<ChatMemory>(`/api/v1/chat/memories/${encodeURIComponent(id)}`, {
      method: 'PUT',
      json: draft,
    });
  },
  extractMemory(sessionId?: string | null) {
    return apiRequest<ExtractMemoryResponse>(
      `/api/v1/chat/memories/extract${query({
        session_id: sessionId || undefined,
      })}`,
      { method: 'POST' },
    );
  },
  pinMemory(id: string) {
    return apiRequest<ChatMemory>(`/api/v1/chat/memories/${encodeURIComponent(id)}/pin`, {
      method: 'POST',
    });
  },
  forgetMemory(id: string) {
    return apiRequest<{ forgotten: string; remainingTotal: number }>(
      `/api/v1/chat/memories/${encodeURIComponent(id)}`,
      { method: 'DELETE' },
    );
  },
  setAutoMemory(enabled: boolean) {
    return apiRequest<{ autoMemory: boolean }>('/api/v1/chat/memories/auto-memory', {
      method: 'POST',
      json: { enabled },
    });
  },
  listPrompts() {
    return apiRequest<PromptsResponse>('/api/v1/chat/prompts');
  },
  selectPrompt(promptId: string) {
    return apiRequest<PromptsResponse>('/api/v1/chat/prompts/select', {
      method: 'POST',
      json: { promptId },
    });
  },
  createPrompt(draft: PromptDraft) {
    return apiRequest<ChatPrompt>('/api/v1/chat/prompts', { method: 'POST', json: draft });
  },
  updatePrompt(promptId: string, draft: PromptDraft) {
    return apiRequest<ChatPrompt>(`/api/v1/chat/prompts/${encodeURIComponent(promptId)}`, {
      method: 'PUT',
      json: draft,
    });
  },
  resetMainPrompt() {
    return apiRequest<ChatPrompt>('/api/v1/chat/prompts/p-main-session/reset', {
      method: 'POST',
    });
  },
  duplicatePrompt(promptId: string) {
    return apiRequest<ChatPrompt>(
      `/api/v1/chat/prompts/${encodeURIComponent(promptId)}/duplicate`,
      { method: 'POST' },
    );
  },
  deletePrompt(promptId: string) {
    return apiRequest<{ deleted: string; remainingTotal: number }>(
      `/api/v1/chat/prompts/${encodeURIComponent(promptId)}`,
      { method: 'DELETE' },
    );
  },
  markMainSessionRead() {
    return apiRequest<{ sessionId: string; unreadCount: number }>('/api/v1/chat/main-session/read', {
      method: 'POST',
    });
  },
  /**
   * 把任意（非主）会话标记为已读：返回仅含摘要的会话对象（messages 为空、不带 turnIndex，
   * WHTEST-970 已读载荷瘦身），调用方只关心未读清零；他人 / 不存在的会话 404。
   */
  markSessionRead(sessionId: string) {
    return apiRequest<ChatSessionDetail>(
      `/api/v1/chat/sessions/${encodeURIComponent(sessionId)}/read`,
      { method: 'POST' },
    );
  },
  listWakeups(projectId?: string | null) {
    return apiRequest<AgentWakeupsResponse>(
      `/api/v1/chat/wakeups${query({ project_id: (projectId || '').trim() || undefined })}`,
    );
  },
  createWakeup(draft: AgentWakeupDraft) {
    return apiRequest<AgentWakeup>('/api/v1/chat/wakeups', {
      method: 'POST',
      json: draft,
    });
  },
  updateWakeup(wakeupId: string, patch: Partial<AgentWakeupDraft>) {
    return apiRequest<AgentWakeup>(`/api/v1/chat/wakeups/${encodeURIComponent(wakeupId)}`, {
      method: 'PUT',
      json: patch,
    });
  },
  deleteWakeup(wakeupId: string) {
    return apiRequest<{ deleted: string }>(`/api/v1/chat/wakeups/${encodeURIComponent(wakeupId)}`, {
      method: 'DELETE',
    });
  },
  runWakeupNow(wakeupId: string) {
    return apiRequest<RunWakeupNowResponse>(
      `/api/v1/chat/wakeups/${encodeURIComponent(wakeupId)}/run`,
      { method: 'POST' },
    );
  },
  listWakeupRuns(wakeupId: string, limit = 20) {
    return apiRequest<AgentWakeupRunsResponse>(
      `/api/v1/chat/wakeups/${encodeURIComponent(wakeupId)}/runs${query({ limit: String(limit) })}`,
    );
  },
};

/**
 * describeError 的缺省语言登记（WHTEST-2580）：内部调用点（hooks / store / 弹窗）拿不到
 * React 上下文，由挂载了对话界面的页面（ChatPage / QuickChatWidget）在挂载与语言切换时登记；
 * 未登记时维持原中文缺省，行为与旧版一致。
 */
let activeErrorLanguage: ChatErrorLanguage = 'zh';

export function setChatErrorLanguage(language: ChatErrorLanguage): void {
  activeErrorLanguage = language;
}

/**
 * 把异常翻译成给用户看的一句话。规则在零依赖叶子 chatErrorCopy.ts：
 * - 网络层失败（请求没发出去 / 连接中断）→ 统一的网络提示，不把浏览器原文「Failed to fetch」直接给用户；
 * - 项目类错误码（session_project_unavailable / project_not_found）→ 转述服务端返回的具体原因（WHTEST-1250）；
 * - 其余 404 / 403 / 405 文案保持不变。
 */
export function describeError(err: unknown, language: ChatErrorLanguage = activeErrorLanguage): string {
  if (err instanceof ApiError) {
    return describeChatError({ status: err.status, code: err.code, message: err.message }, language);
  }
  if (err instanceof Error) {
    if (isNetworkTransportError(err.name, err.message)) {
      return describeChatError({ status: null }, language);
    }
    // 业务代码主动抛出的提示（图片过大、校验失败等）原文照用。
    return err.message || describeChatError({ status: null }, language);
  }
  return CHAT_ERROR_COPY[language].unknown;
}

export function useDebouncedValue<T>(value: T, delay = 260): T {
  const [debounced, setDebounced] = useState(value);
  useEffect(() => {
    const timer = window.setTimeout(() => setDebounced(value), delay);
    return () => window.clearTimeout(timer);
  }, [value, delay]);
  return debounced;
}

export interface AsyncState<T> {
  data: T | null;
  loading: boolean;
  error: string | null;
  reload: () => void;
}

/** 会话列表：keyword 由服务端过滤（title / requirement）。 */
export function useChatSessions(keyword: string): AsyncState<ChatSessionsResponse> & {
  patchTitle: (sessionId: string, title: string) => void;
  /** 显式选择模型后就地改列表项（WHTEST-707）：会话列表项与详情带的是同一个 model。 */
  patchModel: (sessionId: string, modelId: string) => void;
} {
  const [data, setData] = useState<ChatSessionsResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [version, setVersion] = useState(0);
  const seqRef = useRef(0);
  const reload = useCallback(() => setVersion((v) => v + 1), []);
  const patchTitle = useCallback((sessionId: string, title: string) => {
    setData((prev) => {
      if (!prev) return prev;
      let changed = false;
      const items = prev.items.map((item) => {
        if (item.id !== sessionId) return item;
        changed = true;
        return { ...item, title, autoTitle: undefined };
      });
      return changed ? { ...prev, items } : prev;
    });
  }, []);

  const patchModel = useCallback((sessionId: string, modelId: string) => {
    setData((prev) => {
      if (!prev) return prev;
      let changed = false;
      const items = prev.items.map((item) => {
        if (item.id !== sessionId || item.model === modelId) return item;
        changed = true;
        return { ...item, model: modelId };
      });
      return changed ? { ...prev, items } : prev;
    });
  }, []);

  useEffect(() => {
    const seq = ++seqRef.current;
    setLoading(true);
    chatApi
      .listSessions(keyword)
      .then((res) => {
        if (seq !== seqRef.current) return;
        setData(res);
        setError(null);
      })
      .catch((err) => {
        if (seq === seqRef.current) setError(describeError(err));
      })
      .finally(() => {
        if (seq === seqRef.current) setLoading(false);
      });
  }, [keyword, version]);

  return { data, loading, error, reload, patchTitle, patchModel };
}

/** 单个会话详情（消息流，首屏取最近一页并支持向上滚动游标翻页）。sessionId 为空表示「新对话，尚未创建」。 */
export function useSessionDetail(sessionId: string | null) {
  const [detail, setDetail] = useState<ChatSessionDetail | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  /** 加载时 404 的那一个会话 id（已不存在）：页面据此清掉失效引用、回落到默认会话（WHTEST-1253）。 */
  const [notFoundId, setNotFoundId] = useState<string | null>(null);
  const [loadingOlder, setLoadingOlder] = useState(false);
  const [olderError, setOlderError] = useState<string | null>(null);
  const [version, setVersion] = useState(0);
  const seqRef = useRef(0);
  const olderSeqRef = useRef(0);
  const loadingOlderRef = useRef(false);
  const detailRef = useRef<ChatSessionDetail | null>(null);
  detailRef.current = detail;
  const lastSessionRef = useRef<string | null>(null);
  const reload = useCallback(() => setVersion((v) => v + 1), []);

  /** 写操作（发送消息 / 新建会话）直接落地服务端返回的会话，并作废仍在飞行中的读取。 */
  const applyDetail = useCallback((next: ChatSessionDetail | null) => {
    seqRef.current += 1;
    setDetail((prev) => (next ? mergeUpdatedTailDetail(prev, next) : null));
    setLoading(false);
    setError(null);
  }, []);

  const patchTitle = useCallback((targetId: string, title: string) => {
    setDetail((prev) => {
      if (!prev || prev.id !== targetId) return prev;
      return { ...prev, title, autoTitle: undefined };
    });
  }, []);

  /** 显式选择模型后就地改详情（WHTEST-707）：输入区显示的模型永远从会话快照推导。 */
  const patchModel = useCallback((targetId: string, modelId: string) => {
    setDetail((prev) => {
      if (!prev || prev.id !== targetId || prev.model === modelId) return prev;
      return { ...prev, model: modelId };
    });
  }, []);

  const loadOlder = useCallback(async () => {
    const targetId = sessionId;
    const cur = detailRef.current;
    if (!targetId || !cur || cur.id !== targetId || !cur.hasMore || loadingOlderRef.current) {
      return;
    }
    const cursor = cur.oldestMessageId || cur.messages[0]?.id || '';
    if (!cursor) return;
    loadingOlderRef.current = true;
    setLoadingOlder(true);
    setOlderError(null);
    const reqSeq = ++olderSeqRef.current;
    try {
      const page = await chatApi.getSession(targetId, {
        limit: CHAT_MESSAGE_PAGE_SIZE,
        beforeId: cursor,
      });
      if (reqSeq !== olderSeqRef.current || lastSessionRef.current !== targetId) return;
      const olderMsgs = page.messages ?? [];
      setDetail((prev) => {
        if (!prev || prev.id !== targetId) return prev;
        const merged = mergePrependedMessages(olderMsgs, prev.messages ?? []);
        const total = Math.max(
          page.totalMessages ?? merged.length,
          prev.totalMessages ?? merged.length,
          merged.length,
        );
        return {
          ...prev,
          messages: merged,
          hasMore: Boolean(page.hasMore) && olderMsgs.length > 0 && merged.length < total,
          oldestMessageId: merged[0]?.id ?? page.oldestMessageId ?? null,
          totalMessages: total,
          turnIndex: page.turnIndex ?? prev.turnIndex,
          totalTurns: page.totalTurns ?? prev.totalTurns,
        };
      });
    } catch (err) {
      if (reqSeq === olderSeqRef.current && lastSessionRef.current === targetId) {
        setOlderError(describeError(err));
      }
    } finally {
      if (reqSeq === olderSeqRef.current) {
        loadingOlderRef.current = false;
        setLoadingOlder(false);
      }
    }
  }, [sessionId]);

  /**
   * 跨页直达目标历史消息：若该消息尚在更早未加载页中，按 `before_id + until_id` 连续向前拉取
   * （单次最多跨越 400 条，最多循环 TURN_JUMP_MAX_HOPS 跳），保持已加载消息区间连续不留空洞。
   * 预算耗尽仍未到达目标时经 olderError 给出可操作提示，不再静默复位（WHTEST-969）。
   */
  const loadUntilMessage = useCallback(
    async (targetMessageId: string): Promise<boolean> => {
      const targetId = sessionId;
      const cleanTarget = targetMessageId.trim();
      if (!targetId || !cleanTarget) return false;
      const initial = detailRef.current;
      if (!initial || initial.id !== targetId) return false;
      if ((initial.messages ?? []).some((m) => m.id === cleanTarget)) return true;
      if (!initial.hasMore) return false;

      // 抢占分页序，避免与同时触发的滚动加载互相覆盖。
      const reqSeq = ++olderSeqRef.current;
      loadingOlderRef.current = true;
      setLoadingOlder(true);
      setOlderError(null);

      try {
        let currentMessages = initial.messages ?? [];
        let cursor = initial.oldestMessageId || currentMessages[0]?.id || '';
        let hasMorePages = Boolean(initial.hasMore);
        let latestTurnIndex = initial.turnIndex;
        let latestTotalTurns = initial.totalTurns;
        let latestTotalMessages = initial.totalMessages ?? currentMessages.length;

        for (let hop = 0; hop < TURN_JUMP_MAX_HOPS && hasMorePages && cursor; hop += 1) {
          const page = await chatApi.getSession(targetId, {
            limit: CHAT_MESSAGE_PAGE_SIZE,
            beforeId: cursor,
            untilId: cleanTarget,
          });
          if (reqSeq !== olderSeqRef.current || lastSessionRef.current !== targetId) {
            return false;
          }
          const olderMsgs = page.messages ?? [];
          if (olderMsgs.length === 0) {
            hasMorePages = false;
            break;
          }
          currentMessages = mergePrependedMessages(olderMsgs, currentMessages);
          latestTotalMessages = Math.max(
            page.totalMessages ?? currentMessages.length,
            latestTotalMessages,
            currentMessages.length,
          );
          hasMorePages = Boolean(page.hasMore) && currentMessages.length < latestTotalMessages;
          cursor = currentMessages[0]?.id ?? page.oldestMessageId ?? '';
          latestTurnIndex = page.turnIndex ?? latestTurnIndex;
          latestTotalTurns = page.totalTurns ?? latestTotalTurns;

          const snapshotMsgs = currentMessages;
          const snapshotHasMore = hasMorePages;
          const snapshotOldest = cursor || null;
          const snapshotTotal = latestTotalMessages;
          const snapshotTurnIndex = latestTurnIndex;
          const snapshotTotalTurns = latestTotalTurns;

          setDetail((prev) => {
            if (!prev || prev.id !== targetId) return prev;
            const merged = mergePrependedMessages(snapshotMsgs, prev.messages ?? []);
            const total = Math.max(snapshotTotal, prev.totalMessages ?? merged.length, merged.length);
            return {
              ...prev,
              messages: merged,
              hasMore: snapshotHasMore && merged.length < total,
              oldestMessageId: merged[0]?.id ?? snapshotOldest,
              totalMessages: total,
              turnIndex: snapshotTurnIndex ?? prev.turnIndex,
              totalTurns: snapshotTotalTurns ?? prev.totalTurns,
            };
          });

          if (currentMessages.some((m) => m.id === cleanTarget)) {
            return true;
          }
        }
        const found = currentMessages.some((m) => m.id === cleanTarget);
        if (!found && hasMorePages) {
          // WHTEST-969：跳转预算耗尽但仍有更早历史——不再静默复位 jumping 态，
          // 经 olderError 让历史条显示可操作入口，从已推进的游标继续向上翻页即可到达目标。
          setOlderError('目标消息过旧，超出一次跳转的加载范围；请点击历史条继续向上翻页加载');
        }
        return found;
      } catch (err) {
        if (reqSeq === olderSeqRef.current && lastSessionRef.current === targetId) {
          setOlderError(describeError(err));
        }
        return false;
      } finally {
        if (reqSeq === olderSeqRef.current) {
          loadingOlderRef.current = false;
          setLoadingOlder(false);
        }
      }
    },
    [sessionId],
  );

  useEffect(() => {
    if (!sessionId) {
      seqRef.current += 1;
      olderSeqRef.current += 1;
      loadingOlderRef.current = false;
      lastSessionRef.current = null;
      setDetail(null);
      setError(null);
      setNotFoundId(null);
      setLoading(false);
      setLoadingOlder(false);
      setOlderError(null);
      return undefined;
    }
    const switched = lastSessionRef.current !== sessionId;
    if (switched) {
      lastSessionRef.current = sessionId;
      olderSeqRef.current += 1;
      loadingOlderRef.current = false;
      setDetail(null);
      setLoadingOlder(false);
      setOlderError(null);
    }
    const seq = ++seqRef.current;
    setLoading(true);
    setError(null);
    setNotFoundId(null);
    chatApi
      .getSession(sessionId, { limit: CHAT_MESSAGE_PAGE_SIZE })
      .then((res) => {
        if (seq !== seqRef.current) return;
        setDetail((prev) => (switched ? mergeUpdatedTailDetail(null, res) : mergeUpdatedTailDetail(prev, res)));
      })
      .catch((err) => {
        if (seq !== seqRef.current) return;
        setError(describeError(err));
        // 只有「对象不存在」才算会话已没了；其它失败（网络 / 5xx）照常留在页面上让用户重试。
        if (err instanceof ApiError && err.status === 404) setNotFoundId(sessionId);
      })
      .finally(() => {
        if (seq === seqRef.current) setLoading(false);
      });
  }, [sessionId, version]);

  return {
    detail,
    loading,
    error,
    notFoundId,
    loadingOlder,
    olderError,
    hasMore: Boolean(detail?.hasMore),
    totalMessages: detail?.totalMessages ?? detail?.messages.length ?? 0,
    reload,
    loadOlder,
    loadUntilMessage,
    setDetail: applyDetail,
    patchTitle,
    patchModel,
  };
}

/** 上下文窗口（片段开关、自动裁剪、历史压缩）。 */
export function useChatContext(
  sessionId?: string | null,
  model?: string | null,
  layer?: ChatLayer,
  projectId?: string | null,
) {
  const [context, setContext] = useState<ChatContextWindow | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [version, setVersion] = useState(0);
  const seqRef = useRef(0);
  const reload = useCallback(() => setVersion((v) => v + 1), []);

  const apply = useCallback((next: ChatContextWindow) => {
    seqRef.current += 1;
    setContext(next);
    setLoading(false);
    setError(null);
  }, []);

  useEffect(() => {
    const seq = ++seqRef.current;
    setLoading(true);
    chatApi
      .getContext(sessionId, model, layer, projectId)
      .then((res) => {
        if (seq !== seqRef.current) return;
        setContext(res);
        setError(null);
      })
      .catch((err) => {
        if (seq === seqRef.current) setError(describeError(err));
      })
      .finally(() => {
        if (seq === seqRef.current) setLoading(false);
      });
  }, [sessionId, model, layer, projectId, version]);

  return { context, loading, error, reload, apply };
}

/** 长期记忆（按用户隔离，支持类型筛选与关键词）。 */
export function useMemories(type: 'all' | MemoryType, keyword: string) {
  const [data, setData] = useState<MemoriesResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [version, setVersion] = useState(0);
  const seqRef = useRef(0);
  const reload = useCallback(() => setVersion((v) => v + 1), []);

  useEffect(() => {
    const seq = ++seqRef.current;
    setLoading(true);
    chatApi
      .listMemories(type, keyword)
      .then((res) => {
        if (seq !== seqRef.current) return;
        setData(res);
        setError(null);
      })
      .catch((err) => {
        if (seq === seqRef.current) setError(describeError(err));
      })
      .finally(() => {
        if (seq === seqRef.current) setLoading(false);
      });
  }, [type, keyword, version]);

  return { data, loading, error, reload };
}

/** 可用对话模型列表（仅在明确传入 projectId 时包含该项目私有自定义模型；平台层严格不含任何项目私有模型）。 */
export function useChatModels(projectId?: string | null) {
  const [data, setData] = useState<ChatModelsResponse | null>(null);
  const [loading, setLoading] = useState(true);

  useEffect(() => {
    let active = true;
    let seq = 0;
    const loadModels = () => {
      const reqSeq = ++seq;
      setLoading(true);
      chatApi
        .listModels(projectId)
        .then((result) => {
          if (active && reqSeq === seq) setData(result);
        })
        .catch(() => {
          /* 模型列表不可用时保持空态，发送时由后端给出明确提示 */
        })
        .finally(() => {
          if (active && reqSeq === seq) setLoading(false);
        });
    };
    loadModels();
    const unsubscribeProject = subscribeProjectChanged(() => {
      loadModels();
    });
    const unsubscribeModels = subscribeAiModelsChanged(() => {
      loadModels();
    });
    return () => {
      active = false;
      unsubscribeProject();
      unsubscribeModels();
    };
  }, [projectId]);

  const scopedProjectId = (projectId || '').trim();
  const models = (data?.items ?? []).filter(
    (item) =>
      item.enabled &&
      item.modelType !== 'embedding' &&
      (scopedProjectId
        ? item.scope !== 'project' || !item.projectId || item.projectId === scopedProjectId
        : item.scope !== 'project' && !item.id.startsWith('pmdl-')),
  );
  return {
    models,
    defaultChatModel: data?.defaultChatModel || '',
    loading,
    // WHTEST-1235：可用与否由服务端判定并下发；策略摘要只用于在选模型器里说明「策略只开放了这些」。
    policy: data?.projectPolicy ?? null,
  };
}

/** 可用的流程 SOP 列表（含内置标准流程及自定义流程），监听设置变更事件实时刷新；不再下发默认流程（对话默认自动匹配）。 */
export function useChatSops() {
  const [sops, setSops] = useState<WorkflowSopRecord[]>([]);
  const [loading, setLoading] = useState(true);

  const reload = useCallback(() => {
    let active = true;
    fetchSops()
      .then((res) => {
        if (!active) return;
        setSops(res.items ?? []);
      })
      .catch(() => {
        /* 流程 SOP 列表拉取失败时保留当前值，发送时由服务端兜底 */
      })
      .finally(() => {
        if (active) setLoading(false);
      });
    return () => {
      active = false;
    };
  }, []);

  useEffect(() => {
    const cancel = reload();
    const onChanged = () => {
      void reload();
    };
    window.addEventListener(WORKFLOW_SOPS_CHANGED_EVENT, onChanged);
    return () => {
      cancel();
      window.removeEventListener(WORKFLOW_SOPS_CHANGED_EVENT, onChanged);
    };
  }, [reload]);

  return { sops, loading };
}

/** 系统提示词列表与当前生效项。 */
export function usePrompts(enabled = true) {
  const [data, setData] = useState<PromptsResponse | null>(null);
  const [loading, setLoading] = useState(enabled);
  const [error, setError] = useState<string | null>(null);
  const [version, setVersion] = useState(0);
  const seqRef = useRef(0);
  const reload = useCallback(() => setVersion((v) => v + 1), []);

  const apply = useCallback((next: PromptsResponse) => {
    seqRef.current += 1;
    setData(next);
    setLoading(false);
    setError(null);
  }, []);

  useEffect(() => {
    if (!enabled) return;
    const seq = ++seqRef.current;
    setLoading(true);
    chatApi
      .listPrompts()
      .then((res) => {
        if (seq !== seqRef.current) return;
        setData(res);
        setError(null);
      })
      .catch((err) => {
        if (seq === seqRef.current) setError(describeError(err));
      })
      .finally(() => {
        if (seq === seqRef.current) setLoading(false);
      });
  }, [enabled, version]);

  return { data, loading, error, reload, apply };
}

/** 主动唤醒规则列表与预置模板。 */
export function useWakeups(enabled = true, projectId?: string | null) {
  const [data, setData] = useState<AgentWakeupsResponse | null>(null);
  const [loading, setLoading] = useState(enabled);
  const [error, setError] = useState<string | null>(null);
  const [version, setVersion] = useState(0);
  const seqRef = useRef(0);
  const reload = useCallback(() => setVersion((v) => v + 1), []);

  useEffect(() => {
    if (!enabled) return;
    const seq = ++seqRef.current;
    setLoading(true);
    chatApi
      .listWakeups(projectId)
      .then((res) => {
        if (seq !== seqRef.current) return;
        setData(res);
        setError(null);
      })
      .catch((err) => {
        if (seq === seqRef.current) setError(describeError(err));
      })
      .finally(() => {
        if (seq === seqRef.current) setLoading(false);
      });
  }, [enabled, projectId, version]);

  return { data, loading, error, reload };
}
