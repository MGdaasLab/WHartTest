/**
 * LLM 对话页（/app/chat，route id: langgraph-chat，contract page.langgraph-chat@1）。
 *
 * 三栏装配：会话列表 / 消息流 + 输入区 / 上下文与记忆；数据全部来自 /api/v1/chat/*。
 * 页面不判权：只读取 composition.uiCapabilities 的展示能力位（ai.chat）决定是否展示
 * 「写入待评审」，插件扩展统一由 <Slot id="page.tab" contextData={{ page: 'chat' }} /> 挂载。
 */
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { ToastHost, useComposition, useToasts } from '../../host';
import { useAuth } from '../../host/AuthProvider';
import { useProjectLayer } from '../../host/projectLayerContext';
import { useTheme } from '../../host/ThemeProvider';
import { navigate, readQueryParam, useLocationPath } from '../../router';
import { takePluginChatHandoff, pluginChatHandoffScope } from '../../host/pluginChatHandoff';
import { recordPluginChatHandoffSession } from '../../host/pluginChatHandoffSessions';
import type { ChatHandoffScope } from './ChatPage.api';
import type {
  AgentWakeup,
  CanonicalMemoryType,
  ChatImageAttachment,
  ChatDocumentAttachment,
  ChatLayer,
  ChatLiveEvent,
  ChatMemory,
  ChatMessage,
  ChatSessionSummary,
  ChatTurnIndexItem,
} from './ChatPage.types';
import { DEFAULT_THINKING_LEVELS } from './ChatPage.types';
import {
  canDeleteSession,
  formatSessionDisplayTitle,
  isMainSession,
  pickInitialSession,
  resolveMainSessionHeader,
} from './chatMainSession';
import { stripTurnExcerpt } from './chatTurnRailUtils';
import {
  resolveSessionDetailBuilderSync,
  stripModelQueryParam,
  stripPluginBuilderQueryParams,
  stripChatHandoffQueryParam,
} from './chatSessionSync';
import { canDecideInChatApproval, chatActionCaps } from './chatActionCaps';
import { getChatReturnPath } from './chatReturnTarget';
import { resolveSessionThinkingLevel } from './chatSessionModel';
import { useChatModelSelection } from './useChatModelSelection';
import { resolveSessionPromptId } from './chatSessionPrompt';
import { CHAT_IMAGE_COPY, readImageFiles } from './ChatImageAttachments';
import {
  CHAT_DOCUMENT_COPY,
  CHAT_DOCUMENT_LIMIT,
  CHAT_DOCUMENT_MAX_BYTES,
  inferChatDocumentKind,
} from './ChatDocumentAttachments.validation';
import {
  chatApi,
  describeError,
  setChatErrorLanguage,
  useChatContext,
  useChatModels,
  useChatSessions,
  useChatSops,
  useDebouncedValue,
  useMemories,
  usePrompts,
  useSessionDetail,
  useWakeups,
} from './ChatPage.api';
import { chatLiveStore, useChatLiveEvents } from './chatEventStream';
import { isWakeupRunDelivered, resolveLiveEventSessionId } from './chatLiveEvents';
import { chatStreamStore, useSessionStream } from './ChatStreamStore';
import { mergeLiveUsageIntoContext } from './chatContextRing';
import { useChatDataActions, useWakeupActions } from './ChatPage.actions';
import { ChatSidebar, RenameSessionDialog } from './ChatPage.sessions';
import { useSessionViewPreference } from './ChatPage.sessions';
import { ChatMessages } from './ChatPage.messages';
import { resolveSessionDetail } from './chatMessageList';
import { mergeUpdatedTailDetail } from './chatMessagePagination';
import { CHAT_PROMPT_TRIGGER_COPY, ChatComposer, ChatPromptTrigger } from './ChatPage.composer';
import { ChatSubagentHeaderControl } from './ChatSubagentPanel';
import { ChatContextPanel } from './ChatPage.context';
import { MemoryEditorDialog, MemoryMarkdownDialog } from './ChatPage.memoryDialog';
import { WakeupEditorDialog, WakeupRunsDialog } from './ChatPage.wakeupDialog';
import { PromptDrawer } from './ChatPage.prompts';
import { ChatLayersIcon, ChatRefreshIcon } from './ChatPage.icons';
import { ConfirmDialog, type ConfirmSpec } from './ChatPage.ui';
import { copyText } from '../../lib/clipboard';
import { useChatNodeDirectory } from './chatNodeDirectory';
import {
  readInflightTurn,
  readRememberedSession,
  rememberActiveSession,
  resolveRefreshRecovery,
} from './chatRefreshRecovery';
import './ChatPage.css';
import './ChatPage.messages.css';
import './ChatPage.composer.css';
import './ChatPage.context.css';
import './ChatPage.prompts.css';
import { Button, Tag } from 'antd';


export function ChatPage() {
  const { can } = useComposition();
  const { projectId: layerProjectId, project: layerProject } = useProjectLayer();
  const chatLayer: ChatLayer = layerProjectId ? 'project' : 'platform';
  const { language } = useTheme();
  // describeError 的内部调用点拿不到上下文：挂载与语言切换时登记一次（WHTEST-2580）。
  useEffect(() => {
    setChatErrorLanguage(language);
  }, [language]);
  const canChat = can('ai.chat');
  const canUseNodes = can('node.exec') || can('node.manage');
  /** 按钮级能力位（docs/PERMISSION-ACTIONS.md §2）：对话内的插件工坊 / 提示词模板 / 审批裁决；页面不判权。 */
  const caps = chatActionCaps(can);
  const canPluginBuilder = caps.canBuildPlugin;
  const locationPath = useLocationPath();
  const requestedSessionId = readQueryParam(locationPath, 'session').trim();
  const requestedModelId = readQueryParam(locationPath, 'model').trim();
  const requestedNodeId = readQueryParam(locationPath, 'nodeId').trim();
  const requestedPluginBuilder = readQueryParam(locationPath, 'pluginBuilder') === '1';
  const requestedChatHandoffId = readQueryParam(locationPath, 'chatHandoff').trim();
  const requestedPluginId = readQueryParam(locationPath, 'pluginId').trim();

  const [keyword, setKeyword] = useState('');
  // 会话视图偏好（分组 / 排序 / 筛选）：按账号记在浏览器本地、不写服务端（WHTEST-973），列表自己消费；
  // 与快捷对话抽屉共用同一份（ChatPage.sessionViewStore），同一标签页里任一处改动另一处即时同步。
  const { user } = useAuth();
  const sessionViewUserId = user?.id ?? null;
  // 平台层页面不随账号重挂：/auth/me 换了账号时随账号键就地切到新账号的偏好，不沿用上一个账号的视图。
  const [sessionView, changeSessionView] = useSessionViewPreference(sessionViewUserId);
  const debouncedKeyword = useDebouncedValue(keyword.trim(), 260);
  const sessionsState = useChatSessions(debouncedKeyword);
  const [activeId, setActiveId] = useState<string | null>(() =>
    requestedPluginBuilder && !requestedSessionId
      ? null
      : requestedSessionId ||
        chatStreamStore.getPreferredSessionId() ||
        readRememberedSession(user?.id ?? null),
  );
  const suppressAutoSelectRef = useRef<boolean>(requestedPluginBuilder && !requestedSessionId);
  const appliedRequestedSessionRef = useRef(requestedSessionId);
  const detailState = useSessionDetail(activeId);
  const stream = useSessionStream(activeId);
  const [draftApprovalPolicy, setDraftApprovalPolicy] = useState<string>('');
  const [selectedNodeId, setSelectedNodeId] = useState<string>(() =>
    canUseNodes ? requestedNodeId : '',
  );
  const selectedNodeIdRef = useRef<string>(selectedNodeId);
  selectedNodeIdRef.current = selectedNodeId;
  const applySelectedNodeId = (nextNodeId: string) => {
    selectedNodeIdRef.current = nextNodeId;
    setSelectedNodeId(nextNodeId);
  };
  const appliedRequestedNodeIdRef = useRef(canUseNodes ? requestedNodeId : '');
  const syncedSessionNodeRef = useRef<string | null>(null);
  const [pluginBuilderMode, setPluginBuilderMode] = useState<boolean>(
    () => requestedPluginBuilder && canPluginBuilder,
  );
  const appliedRequestedBuilderKeyRef = useRef<string>('');
  const requestedBuilderSessionRef = useRef<string | null>(
    requestedPluginBuilder && requestedSessionId ? requestedSessionId : null,
  );
  const syncedSessionBuilderRef = useRef<string | null>(null);
  // 当前会话 id 与已完成序号的同步镜像：保证挂载恢复与切会话时只消费新增完成的结果。
  const activeIdRef = useRef<string | null>(activeId);
  activeIdRef.current = activeId;
  const appliedCompletedSeqRef = useRef<{ id: string | null; seq: number }>({
    id: activeId,
    seq: stream.completedSeq,
  });
  const creatingRef = useRef(false);

  /** 切换/新建会话时同步更新 ref 与最近会话记录。 */
  const applyActiveId = (nextId: string | null) => {
    if (nextId) {
      suppressAutoSelectRef.current = false;
    }
    if (requestedBuilderSessionRef.current && nextId !== requestedBuilderSessionRef.current) {
      requestedBuilderSessionRef.current = null;
    }
    activeIdRef.current = nextId;
    chatStreamStore.setLastActiveSessionId(nextId);
    setActiveId(nextId);
  };
  // 主会话归属用户级，动态跟随当前导航层（平台层绝不复用历史 projectId 拉取项目私有模型 pmdl-*）；
  // 普通专题会话仍保持其创建时绑定的项目作用域。
  // 作用域的依据认列表项：刷新时列表先于详情到达，项目层会话的私有模型要等按项目取回的模型池，
  // 池的加载期先于详情开始，输入区才不会先闪成默认模型（WHTEST-707）。
  const scopeSession =
    detailState.detail && detailState.detail.id === activeId
      ? detailState.detail
      : (sessionsState.data?.items?.find((session) => session.id === activeId) ?? null);
  const detailIsMain = Boolean(scopeSession && isMainSession(scopeSession));
  // 对话内审批的显隐口径（WHTEST-1270）：持 approval.decide 能力位，或当前查看者就是会话主人
  //（非管理员只能看到自己的会话，主人裁决自己这轮的工具调用；服务端同样强校验）。
  const isOwnActiveSession =
    Boolean(scopeSession?.ownerUserId) && scopeSession?.ownerUserId === (user?.id ?? null);
  const canDecideInChat = canDecideInChatApproval({
    hasDecideCap: caps.canDecideApproval,
    isSessionOwner: isOwnActiveSession,
  });
  const activeSessionProjectId =
    layerProjectId ||
    (!detailIsMain &&
    scopeSession &&
    scopeSession.layer === 'project' &&
    scopeSession.projectId
      ? scopeSession.projectId
      : null);
  const { models, defaultChatModel, loading: modelsLoading, policy: modelPolicy } =
    useChatModels(activeSessionProjectId);
  // 所选模型按会话保存与恢复（WHTEST-707 单一事实源）：输入区显示的模型永远从当前会话的服务端快照推导——
  // 本页刚完成的回合快照 → 详情 → 列表项，取最先可用的那一份。undefined 表示快照还没到（不急着回落默认），
  // null 表示到了而会话没有持久化模型（旧会话 / 还没落库的新对话）。
  const sessionModel: string | null | undefined = useMemo(() => {
    if (!activeId) return null;
    const completed =
      stream.completedSession && stream.completedSession.id === activeId ? stream.completedSession : null;
    const loaded = detailState.detail && detailState.detail.id === activeId ? detailState.detail : null;
    const snapshot = completed ?? loaded;
    if (snapshot) return snapshot.model ?? null;
    const item = sessionsState.data?.items?.find((session) => session.id === activeId);
    if (item) return item.model ?? null;
    return sessionsState.loading || detailState.loading ? undefined : null;
  }, [
    activeId,
    stream.completedSession,
    detailState.detail,
    detailState.loading,
    sessionsState.data,
    sessionsState.loading,
  ]);
  const { selectedModel, selectedModelId, selectModel } = useChatModelSelection({
    models,
    defaultChatModel,
    modelsLoading,
    sessionId: activeId,
    sessionModel,
    layer: chatLayer,
    projectId: layerProjectId,
    userId: user?.id ?? null,
  });

  const effectiveContextLayer: ChatLayer = activeSessionProjectId ? 'project' : chatLayer;
  const contextState = useChatContext(
    activeId,
    selectedModelId,
    effectiveContextLayer,
    activeSessionProjectId,
  );
  const [memoryType, setMemoryType] = useState<'all' | CanonicalMemoryType>('all');
  const [memoryEditor, setMemoryEditor] = useState<{ open: true; target: ChatMemory | null } | null>(null);
  const [memoryMdOpen, setMemoryMdOpen] = useState(false);
  const memoriesState = useMemories(memoryType, '');
  const wakeupsState = useWakeups(true, activeSessionProjectId);
  const [wakeupEditor, setWakeupEditor] = useState<{ open: true; target: AgentWakeup | null } | null>(null);
  const [wakeupRunsTarget, setWakeupRunsTarget] = useState<AgentWakeup | null>(null);
  const loadMemoryMarkdown = useCallback(() => chatApi.getMemoryMarkdown(), []);
  const promptsState = usePrompts();
  const { sops } = useChatSops();
  const { onlineNodes, nameById: nodeNameById } = useChatNodeDirectory(canUseNodes);
  const { items: toasts, push, dismiss } = useToasts();

  const [thinkingLevel, setThinkingLevel] = useState('medium');
  const [draft, setDraft] = useState('');
  const [pendingImages, setPendingImages] = useState<ChatImageAttachment[]>([]);
  const [imageNotice, setImageNotice] = useState<string | null>(null);
  const pendingImagesRef = useRef<ChatImageAttachment[]>(pendingImages);
  pendingImagesRef.current = pendingImages;
  const [pendingDocuments, setPendingDocuments] = useState<ChatDocumentAttachment[]>([]);
  const [documentNotice, setDocumentNotice] = useState<string | null>(null);
  const [documentsBusy, setDocumentsBusy] = useState(false);
  const pendingDocumentsRef = useRef<ChatDocumentAttachment[]>(pendingDocuments);
  pendingDocumentsRef.current = pendingDocuments;
  const [creating, setCreating] = useState(false);
  const [sessionSwitchSeq, setSessionSwitchSeq] = useState(0);
  const [busy, setBusy] = useState(false);
  const [renameTarget, setRenameTarget] = useState<ChatSessionSummary | null>(null);
  const [confirm, setConfirm] = useState<ConfirmSpec | null>(null);
  const [promptsOpen, setPromptsOpen] = useState(false);
  // 右侧上下文面板默认收起：需要时点顶栏按钮展开。
  const [contextOpen, setContextOpen] = useState(false);
  const [deletedIds, setDeletedIds] = useState<string[]>([]);
  const [activeTurnMeta, setActiveTurnMeta] = useState<{
    sessionId: string | null;
    turn: ChatTurnIndexItem | null;
    totalTurns: number;
  }>({ sessionId: null, turn: null, totalTurns: 0 });

  // 刷新恢复（WHTEST-994）：按账号隔离在途标记，并记住最近活跃会话供刷新回位。
  const [refreshRecovery, setRefreshRecovery] = useState<{
    sessionId: string;
    messageId: string;
    content: string;
  } | null>(null);
  useEffect(() => {
    chatStreamStore.setAccount(user?.id ?? null);
  }, [user?.id]);
  useEffect(() => {
    rememberActiveSession(user?.id ?? null, activeId);
  }, [user?.id, activeId]);

  useEffect(() => {
    chatStreamStore.setLastActiveSessionId(activeId);
    if (appliedCompletedSeqRef.current.id !== activeId) {
      appliedCompletedSeqRef.current = { id: activeId, seq: stream.completedSeq };
    }
  }, [activeId, stream.completedSeq]);

  // 刷新后检测被中断的回合：在途标记命中本会话、且最后一轮是被打断的 stopped 回复时，给出「继续生成」。
  // 系统自动停止（带 stopReason）不算被打断，不提供这个按钮——判定收在 resolveRefreshRecovery。
  useEffect(() => {
    if (stream.sending || !activeId || !detailState.detail || detailState.detail.id !== activeId) {
      setRefreshRecovery(null);
      return;
    }
    const marker = readInflightTurn(user?.id ?? null);
    const decision = resolveRefreshRecovery(detailState.detail, marker);
    if (!decision.recover || decision.reason !== 'stopped-reply' || !marker) {
      setRefreshRecovery(null);
      return;
    }
    const last = detailState.detail.messages[detailState.detail.messages.length - 1];
    setRefreshRecovery({ sessionId: activeId, messageId: last.id, content: marker.content });
  }, [activeId, detailState.detail, stream.sending, user?.id]);


  useEffect(() => {
    const unsubList = chatStreamStore.subscribeSessionList(() => sessionsState.reload());
    const unsubTitle = chatStreamStore.subscribeTitlePatch((sid, title) => {
      detailState.patchTitle(sid, title);
      sessionsState.patchTitle(sid, title);
    });
    const unsubModel = chatStreamStore.subscribeModelPatch((sid, modelId) => {
      detailState.patchModel(sid, modelId);
      sessionsState.patchModel(sid, modelId);
    });
    return () => {
      unsubList();
      unsubTitle();
      unsubModel();
    };
  }, [
    sessionsState.reload,
    sessionsState.patchTitle,
    sessionsState.patchModel,
    detailState.patchTitle,
    detailState.patchModel,
  ]);

  useEffect(() => {
    if (!activeId || !stream.completedSession || stream.completedSession.id !== activeId) return;
    if (
      appliedCompletedSeqRef.current.id === activeId &&
      stream.completedSeq <= appliedCompletedSeqRef.current.seq
    ) {
      return;
    }
    appliedCompletedSeqRef.current = { id: activeId, seq: stream.completedSeq };
    detailState.setDetail(stream.completedSession);
    contextState.reload();
    memoriesState.reload();
    wakeupsState.reload();
  }, [
    activeId,
    stream.completedSeq,
    stream.completedSession,
    detailState.setDetail,
    contextState.reload,
    memoriesState.reload,
    wakeupsState.reload,
  ]);

  const markMainRead = useCallback(() => {
    chatLiveStore.setUnreadCount(0);
    chatApi.markMainSessionRead().catch(() => {
      /* 标记已读失败时不打断当前浏览 */
    });
  }, []);

  // 当前打开的是否主会话：只有主会话的未读需要同步服务端（markMainSessionRead）。
  const activeIsMainSession = Boolean(
    detailState.detail && detailState.detail.id === activeId && isMainSession(detailState.detail),
  );
  // 订阅 /api/v1/chat/events：唤醒运行落在哪个会话由 sessionId 定位——当前打开的会话刷新详情并清未读，
  // 其它会话靠列表刷新与会话级未读角标提示；没有 sessionId 的旧事件仍按主会话旧逻辑处理。
  const handleLiveEvent = useCallback(
    (evt: ChatLiveEvent) => {
      const targetId = resolveLiveEventSessionId(evt);
      const isOpenTarget = targetId !== null && targetId === activeId;
      // 正打开的会话落了新消息：本地清角标并同步服务端已读（主会话走原接口，其它会话走通用 read）。
      const markTargetRead = () => {
        if (!targetId) return;
        chatLiveStore.setSessionUnread(targetId, 0);
        if (activeIsMainSession) markMainRead();
        else {
          chatApi.markSessionRead(targetId).catch(() => {
            /* 标记已读失败不打断浏览，下次打开再试 */
          });
        }
      };
      if (evt.type === 'proactive_message') {
        sessionsState.reload();
        wakeupsState.reload();
        if (isOpenTarget) {
          if (evt.message) detailState.reload();
          markTargetRead();
        } else if (!targetId && evt.wakeupName) {
          push(
            language === 'en'
              ? `Proactive update from "${evt.wakeupName}"`
              : `主会话收到主动推送：${evt.wakeupName}`,
            'info',
          );
        }
      } else if (evt.type === 'unread_updated') {
        sessionsState.reload();
      } else if (evt.type === 'wakeup_run_updated') {
        wakeupsState.reload();
        if (targetId) {
          if (isOpenTarget) {
            detailState.reload();
            chatLiveStore.setSessionUnread(targetId, 0);
            if (isWakeupRunDelivered(evt)) markTargetRead();
          } else {
            if (isWakeupRunDelivered(evt) && typeof evt.unreadCount !== 'number') {
              chatLiveStore.bumpSessionUnread(targetId);
            }
            sessionsState.reload();
          }
        }
      } else if (evt.type === 'memories_updated') {
        memoriesState.reload();
        contextState.reload();
      }
    },
    [
      activeId,
      contextState.reload,
      detailState.reload,
      activeIsMainSession,
      language,
      markMainRead,
      memoriesState.reload,
      push,
      sessionsState.reload,
      wakeupsState.reload,
    ],
  );
  useChatLiveEvents(true, handleLiveEvent);

  // 唤醒规则的写操作与快捷抽屉的上下文面板共用一份（ChatPage.actions 的 useWakeupActions）
  const { saveWakeup, toggleWakeup, runWakeupNow, deleteWakeup, runningWakeupId } = useWakeupActions({
    language,
    push,
    setBusy,
    setConfirm,
    reloadWakeups: wakeupsState.reload,
    reloadSessions: sessionsState.reload,
    activeSessionId: activeId,
    onActiveSessionDetail: detailState.setDetail,
    onMainSessionRead: markMainRead,
  });

  useEffect(() => {
    if (!stream.error) return;
    push(stream.error, 'error');
    if (stream.failedDraft) {
      setDraft((prev) => (prev ? prev : stream.failedDraft ?? ''));
    }
    if (stream.failedImages?.length) {
      setPendingImages((prev) => (prev.length > 0 ? prev : stream.failedImages ?? []));
    }
    if (stream.failedDocuments?.length) {
      setPendingDocuments((prev) => (prev.length > 0 ? prev : stream.failedDocuments ?? []));
    }
    chatStreamStore.clearError(activeId);
  }, [
    activeId,
    stream.error,
    stream.failedDraft,
    stream.failedImages,
    stream.failedDocuments,
    push,
  ]);

  // 删除成功后到列表刷新完成之间，先把已删会话从本地列表剔除，避免自动选中已删除项。
  const sessions = (sessionsState.data?.items ?? []).filter((session) => !deletedIds.includes(session.id));
  const activeSession = sessions.find((session) => session.id === activeId) ?? null;
  // detail 只在其归属当前会话时参与渲染：切换 / 新建会话瞬间不会把旧会话消息画到新会话。
  // 流式完成的那次提交 streamingMessage 已置空、detail 要等 effect 才跟上：直接画尚未应用的
  // completedSession，否则消息行回退到审批暂停时的旧副本、预览卡与 iframe 卸载重建（WHTEST-787）。
  const rawActiveDetail = resolveSessionDetail({
    activeId,
    detail: detailState.detail,
    completedSession: stream.completedSession,
    applied: appliedCompletedSeqRef.current,
    completedSeq: stream.completedSeq,
  });
  const activeDetail =
    rawActiveDetail &&
    detailState.detail &&
    rawActiveDetail !== detailState.detail &&
    rawActiveDetail.id === detailState.detail.id
      ? mergeUpdatedTailDetail(detailState.detail, rawActiveDetail)
      : rawActiveDetail;
  const headSession = activeDetail ?? activeSession;

  // 刷新 / 打开会话时接回服务端仍在进行的回合（WHTEST-994）：快照标了 turnInProgress 才续订阅，
  // 回放的事件走与现场发送同一套状态机——已生成的内容不丢，后续输出继续实时显示。
  useEffect(() => {
    if (activeId && activeDetail && activeDetail.id === activeId && activeDetail.turnInProgress) {
      void chatStreamStore.resumeTurn(activeId);
    }
  }, [activeId, activeDetail?.id, activeDetail?.turnInProgress]);

  // 打开的会话自动清未读：主会话清零全局计数并经 main-session/read 同步其它标签页；
  // 其它会话（系统执行等）经通用 sessions/{id}/read 标记已读并清本地角标。
  useEffect(() => {
    if (!headSession) return;
    if (isMainSession(headSession)) {
      if ((headSession.unreadCount ?? 0) > 0 || chatLiveStore.getUnreadCount() > 0) {
        markMainRead();
      }
      return;
    }
    const liveUnread = chatLiveStore.getSessionUnreads().get(headSession.id) ?? 0;
    if ((headSession.unreadCount ?? 0) > 0 || liveUnread > 0) {
      chatLiveStore.setSessionUnread(headSession.id, 0);
      chatApi.markSessionRead(headSession.id).catch(() => {
        /* 标记已读失败时不打断当前浏览 */
      });
    }
  }, [headSession?.id, headSession?.unreadCount, markMainRead]);
  // 切换会话瞬间 detail 仍是上一会话，Token 展示只认与 activeId 匹配的会话，避免短暂串号。
  const tokenSession =
    detailState.detail && detailState.detail.id === activeId ? detailState.detail : activeSession;
  // WHTEST-1241：当前会话把所选提示词记在自己身上（只影响这一个会话）；写入成功后用返回的会话详情更新本地。
  const pinActiveSessionPrompt = useCallback(
    async (promptId: string) => {
      if (!activeId) return;
      const next = await chatApi.updateSessionPrompt(activeId, promptId);
      if (next && next.id === activeId) detailState.setDetail(next);
    },
    [activeId, detailState.setDetail],
  );

  const {
    toggleFragment,
    toggleAutoTrim,
    compressHistory,
    compressing,
    saveMemory,
    extractMemory,
    togglePin,
    forgetMemory,
    toggleAutoMemory,
    selectPrompt,
    createPrompt,
    updatePrompt,
    resetMainPrompt,
    duplicatePrompt,
    deletePrompt,
  } = useChatDataActions({
    sessionId: activeId,
    session: tokenSession,
    pinSessionPrompt: pinActiveSessionPrompt,
    model: selectedModelId,
    language,
    push,
    setBusy,
    setConfirm,
    applyContext: contextState.apply,
    reloadContext: contextState.reload,
    reloadMemories: memoriesState.reload,
    applyPrompts: promptsState.apply,
    reloadPrompts: promptsState.reload,
  });

  useEffect(() => {
    if (!requestedSessionId || appliedRequestedSessionRef.current === requestedSessionId) return;
    appliedRequestedSessionRef.current = requestedSessionId;
    setSessionSwitchSeq((prev) => prev + 1);
    applyActiveId(requestedSessionId);
  }, [requestedSessionId]);

  useEffect(() => {
    if (!canUseNodes || !requestedNodeId || appliedRequestedNodeIdRef.current === requestedNodeId) {
      return;
    }
    appliedRequestedNodeIdRef.current = requestedNodeId;
    setSelectedNodeId(requestedNodeId);
  }, [canUseNodes, requestedNodeId]);

  useEffect(() => {
    if (!requestedPluginBuilder) {
      appliedRequestedBuilderKeyRef.current = '';
      return;
    }
    if (!canPluginBuilder) return;
    const reqKey = `${requestedPluginBuilder}:${requestedPluginId}:${requestedSessionId}`;
    if (appliedRequestedBuilderKeyRef.current === reqKey) return;
    appliedRequestedBuilderKeyRef.current = reqKey;
    requestedBuilderSessionRef.current =
      requestedSessionId && syncedSessionBuilderRef.current !== requestedSessionId
        ? requestedSessionId
        : null;
    setPluginBuilderMode(true);
    if (!requestedSessionId) {
      suppressAutoSelectRef.current = true;
      setSessionSwitchSeq((prev) => prev + 1);
      applyActiveId(null);
    }
    if (requestedPluginId) {
      const prefill =
        language === 'en'
          ? `Please read the source files of installed plugin ${requestedPluginId} and help me make the following changes: `
          : `请读取已安装插件 ${requestedPluginId} 的代码，并帮我进行如下修改：`;
      setDraft((prev) => prev || prefill);
    }
    const nextPath = stripPluginBuilderQueryParams(locationPath);
    if (nextPath !== locationPath) {
      navigate(nextPath, true);
    }
  }, [
    requestedPluginBuilder,
    requestedPluginId,
    requestedSessionId,
    canPluginBuilder,
    language,
    locationPath,
  ]);

  useEffect(() => {
    if (!canPluginBuilder && pluginBuilderMode) {
      setPluginBuilderMode(false);
    }
  }, [canPluginBuilder, pluginBuilderMode]);

  // 插件「转交对话执行」（t-915）：按 id 一次性取出 handoff（内容不进 URL），
  // 新会话自动发送（autoSend=false 仅预填草稿）。发送引用用 ref 规避闭包过期。
  const sendRef = useRef<
    (
      text: string,
      imagesOverride?: ChatImageAttachment[],
      documentsOverride?: ChatDocumentAttachment[],
      handoffScope?: ChatHandoffScope | null,
    ) => Promise<boolean | undefined>
  >(async () => false);
  // t-990：自动发送建会话成功处补记 handoffId→sessionId 映射（host.openChatSession 徽标聚焦用）；
  // 发送结束（无论成败）即清 ref，映射只挂在 handoff 触发建出的那条会话上。
  const chatHandoffSessionRef = useRef<string | null>(null);
  // host.openChat（autoSend=false）草稿转交带的任务范围：用户手动发送时随新会话创建一并提交。
  const handoffDraftScopeRef = useRef<ChatHandoffScope | null>(null);
  useEffect(() => {
    if (!requestedChatHandoffId) return;
    const handoff = takePluginChatHandoff(requestedChatHandoffId);
    const nextPath = stripChatHandoffQueryParam(locationPath);
    if (nextPath !== locationPath) navigate(nextPath, true);
    if (!handoff) return;
    // 与 Plugin Builder 深链同口径：压制自动选中旧会话，发送时按需新建当前项目会话。
    suppressAutoSelectRef.current = true;
    setSessionSwitchSeq((prev) => prev + 1);
    applyActiveId(null);
    applySelectedNodeId(canUseNodes && handoff.nodeId ? handoff.nodeId : '');
    if (handoff.autoSend) {
      chatHandoffSessionRef.current = handoff.id;
      void sendRef.current(handoff.prompt, undefined, undefined, pluginChatHandoffScope(handoff)).finally(() => {
        chatHandoffSessionRef.current = null;
      });
    } else {
      handoffDraftScopeRef.current = pluginChatHandoffScope(handoff);
      setDraft((prev) => prev || handoff.prompt);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps -- 一次性深链：按 id 触发，send 走 ref
  }, [requestedChatHandoffId]);

  useEffect(() => {
    if (!detailState.detail) {
      if (!activeId) {
        syncedSessionNodeRef.current = null;
        syncedSessionBuilderRef.current = null;
      }
      return;
    }
    if (syncedSessionNodeRef.current !== detailState.detail.id) {
      syncedSessionNodeRef.current = detailState.detail.id;
      const target = detailState.detail.executionTarget;
      const persistedNodeId = target?.mode === 'node' ? target.nodeId : '';
      if (persistedNodeId || !(requestedNodeId && detailState.detail.id === requestedSessionId)) {
        setSelectedNodeId(persistedNodeId);
      }
    }
    let preservedBuilderOverride = false;
    if (syncedSessionBuilderRef.current !== detailState.detail.id) {
      syncedSessionBuilderRef.current = detailState.detail.id;
      const builderSync = resolveSessionDetailBuilderSync({
        canPluginBuilder,
        suppressAutoSelect: suppressAutoSelectRef.current,
        currentPluginBuilderMode: pluginBuilderMode,
        detailId: detailState.detail.id,
        detailPluginBuilderMode: detailState.detail.pluginBuilderMode,
        requestedPluginBuilderSessionId: requestedBuilderSessionRef.current,
      });
      preservedBuilderOverride = builderSync.preserveBuilderOverride;
      if (preservedBuilderOverride) {
        requestedBuilderSessionRef.current = null;
      }
      if (!suppressAutoSelectRef.current) {
        setPluginBuilderMode(builderSync.pluginBuilderMode);
      }
    }
  }, [
    detailState.detail,
    activeId,
    requestedNodeId,
    requestedSessionId,
    canPluginBuilder,
    pluginBuilderMode,
  ]);

  // 打开的会话已不存在（另一个标签页 / 抽屉里删掉了，或深链 / 最近活跃记录指向已删会话）：不把 404 当成
  // 「消息加载失败」留在页面上——清掉这条失效引用，回到默认选中的会话（WHTEST-1253）。
  useEffect(() => {
    if (!activeId || detailState.notFoundId !== activeId) return;
    chatStreamStore.setLastActiveSessionId(null);
    setSessionSwitchSeq((prev) => prev + 1);
    applyActiveId(null);
    detailState.setDetail(null);
  }, [activeId, detailState.notFoundId, detailState.setDetail]);

  // 列表首次到达时默认打开常驻主会话（优先恢复刚在运行/浏览的会话），不覆盖 URL 指定 session 或插件开发深链。
  useEffect(() => {
    if (activeId || !sessionsState.data || suppressAutoSelectRef.current) return;
    const preferred = chatStreamStore.getPreferredSessionId() || readRememberedSession(user?.id ?? null);
    const visibleItems = sessionsState.data.items.filter((item) => !deletedIds.includes(item.id));
    const initial = pickInitialSession(visibleItems, preferred);
    if (initial) applyActiveId(initial.id);
  }, [activeId, sessionsState.data, deletedIds, user?.id]);

  // 显式选择的时间点：思考等级按「用户刚选的模型」对齐，不被下面的恢复对齐覆盖。
  const userPickRef = useRef<{ sessionId: string | null; modelId: string } | null>(null);
  // 上一次对齐过的（会话, 模型）：用来分辨「跨会话切换」与「刷新 / 首次同步 / 项目切换」。
  const appliedSelectionRef = useRef<{ sessionId: string | null; modelId: string } | null>(null);
  // 思考等级随所选模型对齐（WHTEST-716）：跨会话切换保留用户已设等级，刷新 / 首次同步 / 项目切换按模型默认。
  useEffect(() => {
    if (!selectedModelId) return;
    const picked = userPickRef.current;
    const isUserPick = picked !== null && picked.sessionId === activeId && picked.modelId === selectedModelId;
    if (isUserPick) userPickRef.current = null;
    const applied = appliedSelectionRef.current;
    const changed = applied?.sessionId !== activeId || applied?.modelId !== selectedModelId;
    if (!changed && !isUserPick) return;
    appliedSelectionRef.current = { sessionId: activeId, modelId: selectedModelId };
    const model = models.find((item) => item.id === selectedModelId);
    if (!model) return;
    const levels = model.reasoningLevels?.length ? model.reasoningLevels : DEFAULT_THINKING_LEVELS;
    const defaultLevel =
      model.defaultReasoningLevel && levels.includes(model.defaultReasoningLevel)
        ? model.defaultReasoningLevel
        : '';
    if (isUserPick) {
      // 与选模型器原有口径一致：模型有默认等级就用它，没有则保留当前等级（须合法）。
      setThinkingLevel(defaultLevel || (levels.includes(thinkingLevel) ? thinkingLevel : levels[0]));
      return;
    }
    const sessionSwitch = applied !== null && applied.sessionId !== null && applied.sessionId !== activeId;
    setThinkingLevel((current) =>
      resolveSessionThinkingLevel(levels, defaultLevel || levels[0], current, sessionSwitch),
    );
  }, [selectedModelId, activeId, models, thinkingLevel]);

  // URL 深链 model 是一次性的显式选择（WHTEST-707）：等模型池到了认出它，按选择落进会话（或新对话草稿），
  // 随后从地址栏摘掉——留在地址栏的话每次刷新都会重新应用，盖掉用户后来在这个会话里选的模型。
  useEffect(() => {
    if (!requestedModelId) return;
    if (modelsLoading && models.length === 0) return;
    const match = models.find((item) => item.id === requestedModelId);
    if (match) {
      userPickRef.current = { sessionId: activeId, modelId: match.id };
      selectModel(match.id);
    }
    const nextPath = stripModelQueryParam(locationPath);
    if (nextPath !== locationPath) navigate(nextPath, true);
  }, [requestedModelId, models, modelsLoading, activeId, locationPath, selectModel]);


  // 刷新中断后一键续跑（WHTEST-994）：以原问题重发一轮，产出完整结果。store 先尝试接回
  // 仍在跑的原回合（异常收尾的标记保留后，这条入口也会在回合其实还活着时命中），确认没有
  // 回合才重发——绝不重发成两条并行回合。
  const resumeStoppedTurn = useCallback(() => {
    if (!refreshRecovery) return;
    setRefreshRecovery(null);
    void chatStreamStore.resumeStoppedTurn({
      sessionId: refreshRecovery.sessionId,
      content: refreshRecovery.content,
      options: {
        model: selectedModel?.id || selectedModel?.name || undefined,
        thinkingLevel,
        layer: chatLayer,
        projectId: layerProjectId ?? undefined,
        currentProjectId: layerProjectId ?? '',
      },
    });
  }, [refreshRecovery, selectedModel, thinkingLevel, chatLayer, layerProjectId]);

  const currentApprovalPolicy = activeId
    ? (detailState.detail?.approvalPolicy ?? tokenSession?.approvalPolicy ?? '')
    : draftApprovalPolicy;
  const currentDefaultApprovalPolicy =
    detailState.detail?.defaultApprovalPolicy ??
    tokenSession?.defaultApprovalPolicy ??
    sessionsState.data?.items?.[0]?.defaultApprovalPolicy ??
    '写操作需审批';

  const handleApprovalPolicyChange = (nextPolicy: string) => {
    const sid = activeIdRef.current;
    if (!sid) {
      setDraftApprovalPolicy(nextPolicy);
      return;
    }
    const baseDetail = detailState.detail && detailState.detail.id === sid ? detailState.detail : null;
    const prevPolicy = baseDetail?.approvalPolicy ?? '';
    if (baseDetail) {
      detailState.setDetail({
        ...baseDetail,
        approvalPolicy: nextPolicy || undefined,
        effectiveApprovalPolicy: nextPolicy || baseDetail.defaultApprovalPolicy || currentDefaultApprovalPolicy,
      });
    }
    void chatApi.updateSessionApprovalPolicy(sid, nextPolicy).then(
      (updated) => {
        if (activeIdRef.current === sid) {
          detailState.setDetail(baseDetail ? { ...baseDetail, ...updated } : updated);
        }
      },
      (err) => {
        if (activeIdRef.current === sid && baseDetail) {
          detailState.setDetail({
            ...baseDetail,
            approvalPolicy: prevPolicy || undefined,
            effectiveApprovalPolicy: prevPolicy || baseDetail.defaultApprovalPolicy || currentDefaultApprovalPolicy,
          });
        }
        notifyError(err);
      },
    );
  };

  const handleModelChange = (modelId: string) => {
    // 显式选择：写回会话 / 记为新对话草稿（见 useChatModelSelection），思考等级在上面按「用户刚选的」对齐。
    userPickRef.current = { sessionId: activeId, modelId };
    selectModel(modelId);
    setImageNotice(null);
  };

  // WHTEST-1235：项目策略限制了可选模型时，选模型浮层给「去策略配置」的入口。去哪个项目 = 会话所属项目 →
  // 项目层当前项目 → 用户在服务端的当前项目（平台层没有项目上下文时读一次指针）。页面不判权：
  // 入口按服务端下发的能力位显隐，策略页自己再按查看 / 管理两点决定只读还是可改。
  const openModelPolicy = useCallback(async () => {
    const explicitProjectId = (activeSessionProjectId || layerProjectId || '').trim();
    try {
      const pointer = explicitProjectId
        ? { projectId: explicitProjectId }
        : await chatApi.readCurrentProjectId();
      const pid = (pointer.projectId || '').trim();
      if (!pid) {
        push(
          language === 'en'
            ? 'No active project, so there is no policy to open'
            : '当前没有进行中的项目，暂无策略配置可打开',
          'info',
        );
        return;
      }
      navigate('/app/projects/' + encodeURIComponent(pid) + '/policy');
    } catch (err) {
      notifyError(err);
    }
  }, [activeSessionProjectId, layerProjectId, language, push]);

  const handleAddImages = async (files: File[]) => {
    if (files.length === 0) return;
    const { added, error } = await readImageFiles(files, pendingImagesRef.current, language);
    if (added.length > 0) {
      setPendingImages((prev) => [...prev, ...added]);
    }
    if (error) {
      setImageNotice(error);
      push(error, 'warning');
    } else {
      setImageNotice(null);
    }
  };

  const handleRemoveImage = (id: string) => {
    setPendingImages((prev) => prev.filter((item) => item.id !== id));
    setImageNotice(null);
  };

  const handleAddDocuments = async (files: File[]) => {
    if (files.length === 0) return;
    const copy = CHAT_DOCUMENT_COPY[language] ?? CHAT_DOCUMENT_COPY.zh;
    let remaining = CHAT_DOCUMENT_LIMIT - pendingDocumentsRef.current.length;
    if (remaining <= 0) {
      setDocumentNotice(copy.tooManyDocuments);
      push(copy.tooManyDocuments, 'warning');
      return;
    }
    const accepted: File[] = [];
    let notice: string | null = null;
    for (const file of files) {
      if (remaining <= 0) {
        notice = copy.tooManyDocuments;
        break;
      }
      if (!inferChatDocumentKind(file)) {
        notice = copy.unsupportedType;
        continue;
      }
      if (!file.size || file.size > CHAT_DOCUMENT_MAX_BYTES) {
        notice = copy.fileTooLarge;
        continue;
      }
      accepted.push(file);
      remaining -= 1;
    }
    if (accepted.length === 0) {
      setDocumentNotice(notice);
      if (notice) push(notice, 'warning');
      return;
    }
    setDocumentsBusy(true);
    setDocumentNotice(null);
    const added: ChatDocumentAttachment[] = [];
    try {
      for (const file of accepted) {
        try {
          added.push(await chatApi.uploadDocument(file));
        } catch (err) {
          notice = describeError(err) || copy.uploadFailed;
        }
      }
    } finally {
      setDocumentsBusy(false);
    }
    if (added.length > 0) {
      setPendingDocuments((prev) => {
        const seen = new Set(prev.map((item) => item.fileId));
        return [...prev, ...added.filter((item) => !seen.has(item.fileId))];
      });
    }
    setDocumentNotice(notice);
    if (notice) push(notice, 'warning');
  };

  const handleRemoveDocument = (id: string) => {
    setPendingDocuments((prev) => prev.filter((item) => item.id !== id));
    setDocumentNotice(null);
  };

  const handleVisionDisabledPaste = () => {
    const message = (CHAT_IMAGE_COPY[language] ?? CHAT_IMAGE_COPY.zh).visionDisabledPaste;
    setImageNotice(message);
    push(message, 'warning');
  };

  const notifyError = (err: unknown) => push(describeError(err), 'error');

  const createSession = async () => {
    // creatingRef 同步防重入：按钮 disabled 要等一次渲染才生效，双击/回车连击会叠出两条 toast。
    if (creatingRef.current) return;
    creatingRef.current = true;
    setSessionSwitchSeq((prev) => prev + 1);
    setCreating(true);
    try {
      // 新会话沿用当前所选模型（WHTEST-715）：随创建请求一次写进会话。平台层新建不带项目私有模型——
      // 它在平台层的模型池里用不了，带过去只会在切回项目层时显得莫名。
      const creationModelId =
        selectedModelId && (chatLayer === 'project' || selectedModel?.scope !== 'project')
          ? selectedModelId
          : undefined;
      const session = await chatApi.createSession('新对话', {
        layer: chatLayer,
        projectId: layerProjectId ?? undefined,
        currentProjectId: layerProjectId ?? '',
        model: creationModelId,
      });
      applyActiveId(session.id);
      detailState.setDetail(session);
      setDraft('');
      setPendingImages([]);
      setImageNotice(null);
      setPendingDocuments([]);
      setDocumentNotice(null);
      sessionsState.reload();
      push('已新建对话', 'success');
    } catch (err) {
      notifyError(err);
    } finally {
      creatingRef.current = false;
      setCreating(false);
    }
  };


  /** 停止生成：中断当前会话后台流，保留已收到的 partial 内容。 */
  const stopSending = () => {
    chatStreamStore.stop(activeId);
  };

  const send = async (
    text: string,
    imagesOverride?: ChatImageAttachment[],
    documentsOverride?: ChatDocumentAttachment[],
    handoffScopeOverride?: ChatHandoffScope | null,
  ) => {
    const content = text.trim();
    const imgs = imagesOverride ?? pendingImagesRef.current;
    const docs = documentsOverride ?? pendingDocumentsRef.current;
    if ((!content && imgs.length === 0 && docs.length === 0) || stream.sending || stream.creatingSession) {
      return false;
    }
    if (imgs.length > 0 && !selectedModel?.supportsVision) {
      handleVisionDisabledPaste();
      return false;
    }
    setDraft('');
    if (!imagesOverride) setPendingImages([]);
    if (!documentsOverride) {
      setPendingDocuments([]);
      setDocumentNotice(null);
    }
    setImageNotice(null);
    const handoffScope =
      handoffScopeOverride ?? (activeIdRef.current ? null : handoffDraftScopeRef.current);
    try {
      const effectiveBuilderMode = Boolean(canPluginBuilder && pluginBuilderMode);
      await chatStreamStore.sendMessage({
        // 读 ref 而不是闭包 activeId（WHTEST-1307）：插件「转交对话」在 applyActiveId(null) 之后同拍调用
        // sendRef，闭包里的 activeId 还是旧会话——消息会发进旧会话而不是新建的会话。
        sessionId: activeIdRef.current,
        content,
        options: {
          model: selectedModel?.id || selectedModel?.name || undefined,
          thinkingLevel,
          sopMode: !effectiveBuilderMode,
          pluginBuilderMode: effectiveBuilderMode,
          layer: chatLayer,
          projectId: layerProjectId ?? undefined,
          currentProjectId: layerProjectId ?? '',
          ...(handoffScope ? { handoff: handoffScope } : {}),
          ...(imgs.length > 0 ? { images: imgs } : {}),
          ...(docs.length > 0 ? { documents: docs } : {}),
          ...(canUseNodes
            ? {
                executionTarget: selectedNodeIdRef.current
                  ? { mode: 'node', nodeId: selectedNodeIdRef.current }
                  : null,
              }
            : {}),
          ...(!activeIdRef.current && draftApprovalPolicy
            ? { approvalPolicy: draftApprovalPolicy }
            : {}),
        },
        onSessionCreated: (created) => {
          syncedSessionNodeRef.current = created.id;
          syncedSessionBuilderRef.current = created.id;
          if (handoffScope) handoffDraftScopeRef.current = null;
          applyActiveId(created.id);
          detailState.setDetail(created);
          // t-990：这次发送是插件转交 handoff 触发的自动发送时，补记映射供徽标聚焦。
          if (chatHandoffSessionRef.current) {
            recordPluginChatHandoffSession(chatHandoffSessionRef.current, created.id);
          }
        },
      });
    } catch (err) {
      setDraft(content);
      if (!imagesOverride && imgs.length > 0) setPendingImages(imgs);
      if (!documentsOverride && docs.length > 0) setPendingDocuments(docs);
      notifyError(err);
    }
  };

  // 转交对话（t-915）的自动发送经由这个 ref：effect 在 send 定义之前声明，赋值放这里。
  sendRef.current = send;

  const reissueApproval = (requestId: string) => {
    if (!activeId || stream.resolvingApprovalId || stream.reissuingApprovalId) return;
    void chatStreamStore.reissueApproval({ sessionId: activeId, requestId });
  };

  const submitRename = async (title: string) => {
    if (!renameTarget) return;
    await chatApi.renameSession(renameTarget.id, title);
    sessionsState.reload();
    push('已重命名会话', 'success');
  };

  const askDeleteSession = (session: ChatSessionSummary) => {
    if (!canDeleteSession(session)) {
      push(language === 'en' ? 'Main session cannot be deleted' : '主会话为常驻会话，不可删除', 'warning');
      return;
    }
    setConfirm({
      title: language === 'en' ? `Delete "${session.title}"` : `删除会话「${session.title}」`,
      description:
        language === 'en'
          ? 'This conversation and its messages will be permanently removed.'
          : '会话及其消息将从列表移除，无法恢复。',
      confirmLabel: language === 'en' ? 'Delete' : '删除会话',
      danger: true,
      run: async () => {
        chatStreamStore.clearSession(session.id);
        await chatApi.deleteSession(session.id);
        setDeletedIds((prev) => (prev.includes(session.id) ? prev : [...prev, session.id]));
        if (activeIdRef.current === session.id) {
          const remaining = sessions.filter((item) => item.id !== session.id);
          const next = pickInitialSession(remaining)?.id ?? null;
          setSessionSwitchSeq((prev) => prev + 1);
          applyActiveId(next);
          detailState.setDetail(null);
          setPendingImages([]);
          setImageNotice(null);
          setPendingDocuments([]);
          setDocumentNotice(null);
        }
        sessionsState.reload();
        push(language === 'en' ? 'Conversation deleted' : '已删除会话', 'warning');
      },
    });
  };

  const copyMessage = async (message: ChatMessage) => {
    const ok = await copyText(message.content);
    push(ok ? '已复制消息' : '复制失败，请手动选择文本', ok ? 'success' : 'error');
  };

  const resolveApproval = async (requestId: string, decision: 'allow' | 'deny') => {
    if (!activeId || stream.resolvingApprovalId) return;
    const targetMessage =
      activeDetail?.messages.find((item) =>
        item.toolCalls?.some((call) => call.approvalId === requestId),
      ) ?? null;
    await chatStreamStore.resumeApproval({
      sessionId: activeId,
      requestId,
      decision,
      targetMessage,
    });
  };

  const acceptCases = async (count: number) => {
    if (!activeId) return;
    setBusy(true);
    try {
      const result = await chatApi.acceptCases(activeId, count);
      detailState.reload();
      push(result.message, 'success');
    } catch (err) {
      notifyError(err);
    } finally {
      setBusy(false);
    }
  };

  const mainPrompt = promptsState.data?.mainPrompt;
  // WHTEST-1241：当前会话生效的专题提示词——用户专题会话用自己记住的那一个，别的对话不跟着切换；
  // 所选提示词已被删除 / 停用时回落到全局生效项（规则在零依赖叶子 chatSessionPrompt.ts）。服务端的
  // 模型回合与上下文面板按同一口径取值，界面显示的这一条就是模型用的那一条，不再同步全局生效项。
  const promptItems = promptsState.data?.items ?? [];
  const globalPromptId = promptsState.data?.activePromptId ?? '';
  const sessionPromptId = resolveSessionPromptId(
    tokenSession,
    globalPromptId,
    promptItems.filter((item) => item.enabled).map((item) => item.id),
  );
  const activePrompt =
    promptItems.find((item) => item.id === sessionPromptId) ?? promptsState.data?.activePrompt;
  const viewingMainSession = Boolean(headSession && isMainSession(headSession) && !pluginBuilderMode);
  const displayPrompt = viewingMainSession
    ? mainPrompt ?? {
        id: 'p-main-session',
        name: language === 'en' ? 'Main Assistant' : '主会话助手',
        type: 'general' as const,
        desc:
          language === 'en'
            ? 'Dedicated Main Session prompt (cross-session memory & proactive wakeups)'
            : '常驻主会话专属提示词（长期记忆与主动唤醒，不受专题提示词影响）',
        content: '',
        isMain: true,
      }
    : activePrompt;
  const headIsMain = isMainSession(headSession);
  // 系统执行会话顶部不展示 requirement（常为插件 id 等英文串，WHTEST-1139）；
  // 去掉副标后标题在 48px 顶栏内垂直居中，不再贴近顶边。
  const headIsSystem = headSession?.kind === 'system' || headSession?.origin === 'system';
  const headRequirement = headIsMain || headIsSystem ? '' : headSession?.requirement?.trim() ?? '';
  const fallbackLastTurn =
    activeDetail?.turnIndex && activeDetail.turnIndex.length > 0
      ? activeDetail.turnIndex[activeDetail.turnIndex.length - 1]
      : null;
  const currentHeadTurn =
    activeTurnMeta.sessionId === activeId && activeTurnMeta.turn
      ? activeTurnMeta.turn
      : fallbackLastTurn;
  const currentHeadTotalTurns =
    activeTurnMeta.sessionId === activeId && activeTurnMeta.totalTurns > 0
      ? activeTurnMeta.totalTurns
      : activeDetail?.totalTurns ?? activeDetail?.turnIndex?.length ?? 0;
  const mainHeader = headIsMain
    ? resolveMainSessionHeader({
        session: headSession,
        activeTurn: currentHeadTurn,
        totalTurns: currentHeadTotalTurns,
        language,
      })
    : null;
  // 提示词胶囊按会话状态就近渲染（两处互斥、单实例不闪烁）：空会话在输入框上方（composer 内），
  // 发送过消息（含发送中）后移到头部标题旁，由这里渲染。
  const chatSessionStarted =
    (activeDetail?.messages.length ?? 0) > 0 || Boolean(stream.pendingUser);
  const chatBuilderActive = canPluginBuilder && pluginBuilderMode;
  const promptTriggerCopy = CHAT_PROMPT_TRIGGER_COPY[language] ?? CHAT_PROMPT_TRIGGER_COPY.zh;
  const liveMainSidebarTitle = headIsMain
    ? (stream.pendingUser?.content ? stripTurnExcerpt(stream.pendingUser.content, 80) : '') ||
      fallbackLastTurn?.title ||
      activeDetail?.latestTurnTitle ||
      null
    : null;

  const handleActiveTurnChange = useCallback(
    (turn: ChatTurnIndexItem | null, totalTurns: number) => {
      setActiveTurnMeta((prev) => {
        if (prev.sessionId === activeId && prev.turn?.id === turn?.id && prev.turn?.title === turn?.title && prev.totalTurns === totalTurns) {
          return prev;
        }
        return { sessionId: activeId, turn, totalTurns };
      });
    },
    [activeId],
  );

  return (
    <div
      className="page page--flush page-chat"
      data-page="langgraph-chat"
      data-context-open={contextOpen ? 'true' : 'false'}
    >
      <ChatSidebar
        sessions={sessions}
        mainLiveTitle={liveMainSidebarTitle}
        tokenCount={tokenSession?.stats?.tokens}
        tokenTotal={tokenSession?.stats?.tokenTotal}
        activeId={activeId}
        loading={sessionsState.loading}
        error={sessionsState.error}
        keyword={keyword}
        creating={creating}
        sessionView={sessionView}
        onSessionViewChange={changeSessionView}
        onKeywordChange={setKeyword}
        onSelect={(nextId) => {
          if (nextId !== activeIdRef.current) {
            setSessionSwitchSeq((prev) => prev + 1);
            setPendingImages([]);
            setImageNotice(null);
            setPendingDocuments([]);
            setDocumentNotice(null);
          }
          setActiveId(nextId);
        }}
        onCreate={() => void createSession()}
        onBack={() => navigate(getChatReturnPath())}
        onReload={sessionsState.reload}
        onRename={setRenameTarget}
        onDelete={askDeleteSession}
      />

      <section className="chat-main" aria-label="对话">
        <header className="chat-head">
          <div className="chat-head-copy">
            <div className="ellipsis-title ellipsis-title--sm" title={mainHeader ? mainHeader.title : formatSessionDisplayTitle(headSession, language)}>
              {mainHeader?.proactiveTag ? (
                <Tag color="default" className="chat-head-proactive-pill">{mainHeader.proactiveTag}</Tag>
              ) : null}
              <span className="chat-head-title-text">
                {mainHeader ? mainHeader.title : formatSessionDisplayTitle(headSession, language)}
              </span>
              {!chatBuilderActive && chatSessionStarted ? (
                <ChatPromptTrigger
                  label={displayPrompt?.name || promptTriggerCopy.defaultLabel}
                  title={promptTriggerCopy.title}
                  onClick={() => setPromptsOpen(true)}
                />
              ) : null}
            </div>
            {mainHeader ? (
              mainHeader.subtitle ? (
                <div className="chat-head-sub">{mainHeader.subtitle}</div>
              ) : null
            ) : headRequirement ? (
              <div className="chat-head-sub">{headRequirement}</div>
            ) : null}
          </div>
          <div className="chat-head-actions">
            <ChatSubagentHeaderControl
              sessionId={activeId}
              sending={stream.sending}
              language={language}
            />
            <Button
              htmlType="button"
              title={language === 'en' ? 'Refresh messages' : '刷新消息'}
              aria-label={language === 'en' ? 'Refresh messages' : '刷新消息'}
              disabled={!activeId || detailState.loading}
              onClick={detailState.reload}
            >
              <ChatRefreshIcon />
            </Button>
            <Button
              className={`btn btn-icon btn-sm btn-ghost${contextOpen ? ' is-active' : ''}`}
              htmlType="button"
              title={contextOpen ? '收起上下文面板' : '展开上下文面板'}
              aria-label={contextOpen ? '收起上下文面板' : '展开上下文面板'}
              aria-pressed={contextOpen}
              onClick={() => setContextOpen((prev) => !prev)}
             type="text" size="small">
              <ChatLayersIcon />
            </Button>
          </div>
        </header>

        <ChatMessages
          detail={activeDetail}
          loading={detailState.loading}
          error={detailState.error}
          sending={stream.sending}
          pendingUser={stream.pendingUser}
          streamingMessage={stream.streamingMessage}
          canChat={canChat}
          pluginBuilderMode={canPluginBuilder && pluginBuilderMode}
          hasMore={Boolean(activeDetail?.hasMore)}
          loadingOlder={detailState.loadingOlder}
          olderError={detailState.olderError}
          totalMessages={activeDetail?.totalMessages ?? activeDetail?.messages.length ?? 0}
          resolvingApprovalId={stream.resolvingApprovalId}
          reissuingApprovalId={stream.reissuingApprovalId}
          onRetry={detailState.reload}
          onLoadOlder={() => void detailState.loadOlder()}
          onLoadUntilMessage={(targetMsgId) => detailState.loadUntilMessage(targetMsgId)}
          onActiveTurnChange={handleActiveTurnChange}
          onCopy={(message) => void copyMessage(message)}
          onStarter={(text) => void send(text, [])}
          onAcceptCases={(count) => void acceptCases(count)}
          onResolveApproval={
            canDecideInChat ? (reqId, decision) => void resolveApproval(reqId, decision) : undefined
          }
          onReinitiateApproval={canDecideInChat ? reissueApproval : undefined}
          sops={sops}
          resumeTargetId={refreshRecovery?.messageId ?? null}
          onResumeStopped={resumeStoppedTurn}
        />

        <ChatComposer
          sessionId={activeId}
          sessionSwitchSeq={sessionSwitchSeq}
          creatingSession={stream.creatingSession}
          value={draft}
          onChange={setDraft}
          onSend={() => void send(draft)}
          onAutoSend={(text) => send(text)}
          onStop={stopSending}
          sending={stream.sending}
          models={models}
          modelPolicy={modelPolicy}
          onOpenModelPolicy={
            can('project.policy.manage') || can('project.policy.view') ? openModelPolicy : undefined
          }
          selectedModelId={selectedModelId}
          onModelChange={handleModelChange}
          thinkingLevel={thinkingLevel}
          onThinkingLevelChange={setThinkingLevel}
          onlineNodes={canUseNodes ? onlineNodes : []}
          selectedNodeId={canUseNodes ? selectedNodeId : ''}
          onNodeIdChange={setSelectedNodeId}
          nodeNames={canUseNodes ? nodeNameById : undefined}
          approvalPolicy={currentApprovalPolicy}
          defaultApprovalPolicy={currentDefaultApprovalPolicy}
          onApprovalPolicyChange={handleApprovalPolicyChange}
          canPluginBuilder={canPluginBuilder}
          pluginBuilderMode={canPluginBuilder && pluginBuilderMode}
          onPluginBuilderModeChange={(enabled) => {
            requestedBuilderSessionRef.current = null;
            setPluginBuilderMode(enabled);
          }}
          layer={chatLayer}
          promptName={displayPrompt?.name}
          projectName={layerProject?.name ?? tokenSession?.projectName ?? undefined}
          sessionStarted={chatSessionStarted}
          onOpenPrompts={() => setPromptsOpen(true)}
          images={pendingImages}
          onAddImages={(files) => void handleAddImages(files)}
          onRemoveImage={handleRemoveImage}
          imageNotice={imageNotice}
          documents={pendingDocuments}
          onAddDocuments={(files) => void handleAddDocuments(files)}
          onRemoveDocument={handleRemoveDocument}
          documentNotice={documentNotice}
          documentsBusy={documentsBusy}
          onVisionDisabledPaste={handleVisionDisabledPaste}
          context={mergeLiveUsageIntoContext(contextState.context, stream.liveUsage)}
        />
      </section>

      {contextOpen ? (
        <ChatContextPanel
          context={mergeLiveUsageIntoContext(contextState.context, stream.liveUsage)}
          loading={contextState.loading}
          error={contextState.error}
          busy={busy}
          compressing={compressing}
          memories={memoriesState.data}
          memoriesLoading={memoriesState.loading}
          memoriesError={memoriesState.error}
          memoryType={memoryType}
          activePrompt={displayPrompt}
          projectContext={tokenSession?.projectContext}
          onReload={contextState.reload}
          onReloadMemories={memoriesState.reload}
          onToggleFragment={(fragment) => void toggleFragment(fragment)}
          onToggleAutoTrim={(enabled) => void toggleAutoTrim(enabled)}
          onCompress={() => void compressHistory()}
          onMemoryTypeChange={setMemoryType}
          onCreateMemory={() => setMemoryEditor({ open: true, target: null })}
          onEditMemory={(memory) => setMemoryEditor({ open: true, target: memory })}
          onPreviewMemoryMd={() => setMemoryMdOpen(true)}
          onExtractMemory={() => void extractMemory()}
          onTogglePin={(memory) => void togglePin(memory)}
          onForgetMemory={forgetMemory}
          onToggleAutoMemory={(enabled) => void toggleAutoMemory(enabled)}
          wakeups={wakeupsState.data}
          wakeupsLoading={wakeupsState.loading}
          wakeupsError={wakeupsState.error}
          runningWakeupId={runningWakeupId}
          onReloadWakeups={wakeupsState.reload}
          onCreateWakeup={() => setWakeupEditor({ open: true, target: null })}
          onEditWakeup={(wk) => setWakeupEditor({ open: true, target: wk })}
          onToggleWakeup={(wk, enabled) => void toggleWakeup(wk, enabled)}
          onRunWakeup={(wk) => void runWakeupNow(wk)}
          onViewWakeupRuns={(wk) => setWakeupRunsTarget(wk)}
          onDeleteWakeup={deleteWakeup}
          onOpenPrompts={() => setPromptsOpen(true)}
        />
      ) : null}

      {wakeupEditor ? (
        <WakeupEditorDialog
          wakeup={wakeupEditor.target}
          templates={wakeupsState.data?.templates ?? []}
          projectId={activeSessionProjectId}
          onClose={() => setWakeupEditor(null)}
          onSubmit={saveWakeup}
        />
      ) : null}

      {wakeupRunsTarget ? (
        <WakeupRunsDialog
          wakeup={wakeupRunsTarget}
          onClose={() => setWakeupRunsTarget(null)}
        />
      ) : null}

      {memoryEditor ? (
        <MemoryEditorDialog
          memory={memoryEditor.target}
          onClose={() => setMemoryEditor(null)}
          onSubmit={saveMemory}
        />
      ) : null}

      {memoryMdOpen ? (
        <MemoryMarkdownDialog
          loadMarkdown={loadMemoryMarkdown}
          onClose={() => setMemoryMdOpen(false)}
        />
      ) : null}

      {promptsOpen ? (
        <PromptDrawer
          prompts={promptsState.data}
          loading={promptsState.loading}
          error={promptsState.error}
          busy={busy}
          isMainSessionActive={viewingMainSession}
          activePromptId={sessionPromptId}
          canCreate={caps.canCreatePrompt}
          canEdit={caps.canEditPrompt}
          canDelete={caps.canDeletePrompt}
          onClose={() => setPromptsOpen(false)}
          onReload={promptsState.reload}
          onSelect={selectPrompt}
          onCreate={createPrompt}
          onUpdate={updatePrompt}
          onResetMainPrompt={resetMainPrompt}
          onDuplicate={duplicatePrompt}
          onDelete={deletePrompt}
        />
      ) : null}

      {renameTarget ? (
        <RenameSessionDialog
          session={renameTarget}
          onClose={() => setRenameTarget(null)}
          onSubmit={submitRename}
        />
      ) : null}

      {confirm ? <ConfirmDialog spec={confirm} onClose={() => setConfirm(null)} /> : null}

      <ToastHost items={toasts} onDismiss={dismiss} />
    </div>
  );
}
