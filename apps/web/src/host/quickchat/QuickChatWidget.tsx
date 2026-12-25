/**
 * 全局快捷对话宿主机组件：
 * - 根据 GET /api/v1/ai/quickchat-config 决定渲染在「悬浮入口」还是「顶栏入口」；
 * - 监听 wharttest:quickchat-changed 事件，在设置页保存后无需刷新即可即时切换；
 * - 点击入口展开右侧顶满全高的抽屉，复用 /api/v1/chat/sessions 与 /api/v1/ai/models：
 *   支持默认收起的左侧历史会话列表（分组 / 排序 / 筛选与完整对话页共用同一份视图偏好）、模型选择、流式问答与工具审批，
 *   跳转完整对话页无缝延续当前会话。
 */
import type React from 'react';
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { useAuth } from '../AuthProvider';
import type { Input } from 'antd';
import { useComposition } from '../CompositionProvider';
import { useProjectLayer } from '../ProjectLayer';
import { useTheme } from '../ThemeProvider';
import { localizeMainPromptName } from '../../pages/chat/chatMainPrompt';
import type { ChatConfigLabels } from '../../pages/chat/ChatConfigPopover';
import { CHAT_IMAGE_COPY, readImageFiles } from '../../pages/chat/ChatImageAttachments';
import {
  CHAT_DOCUMENT_COPY,
  CHAT_DOCUMENT_LIMIT,
  CHAT_DOCUMENT_MAX_BYTES,
  inferChatDocumentKind,
} from '../../pages/chat/ChatDocumentAttachments.validation';
import { canDecideInChatApproval, chatActionCaps } from '../../pages/chat/chatActionCaps';
import {
  TURN_JUMP_MAX_HOPS,
  chatApi,
  describeError,
  setChatErrorLanguage,
  useChatSops,
  usePrompts,
} from '../../pages/chat/ChatPage.api';
import type { ChatHandoffScope } from '../../pages/chat/ChatPage.api';
import { ChatPromptTrigger } from '../../pages/chat/ChatPage.composer';
import { ChatSubagentHeaderControl } from '../../pages/chat/ChatSubagentPanel';
import { Astroid } from 'lucide-react';
import { ChatLayersIcon, ChatPlusIcon, ChatRefreshIcon } from '../../pages/chat/ChatPage.icons';
import { applyPromptSelection, resolveSessionPromptId } from '../../pages/chat/chatSessionPrompt';
import { RenameSessionDialog } from '../../pages/chat/ChatPage.sessions';
import { useSessionViewPreference } from '../../pages/chat/ChatPage.sessions';
import { useChatModelSelection } from '../../pages/chat/useChatModelSelection';
import { PromptDrawer } from '../../pages/chat/ChatPage.prompts';
import type {
  ChatContextWindow,
  ChatDocumentAttachment,
  ChatImageAttachment,
  ChatMessage,
  ChatModelOption,
  ChatPrompt,
  ChatSessionDetail,
  PromptDraft,
} from '../../pages/chat/ChatPage.types';
import { DEFAULT_THINKING_LEVELS } from '../../pages/chat/ChatPage.types';
import { copyText } from '../../lib/clipboard';
import { readInflightTurn, resolveRefreshRecovery } from '../../pages/chat/chatRefreshRecovery';
import { ToastHost, useToasts } from '../Toast';
import { chatStreamStore, useSessionStream, useSendingSessionIds } from '../../pages/chat/ChatStreamStore';
import { mergeLiveUsageIntoContext } from '../../pages/chat/chatContextRing';
import { createSopNameResolver } from '../../pages/chat/chatSopGuide';
import {
  chatLiveStore,
  formatUnreadBadge,
  useChatLiveEvents,
  useMainSessionUnread,
} from '../../pages/chat/chatEventStream';
import {
  canDeleteSession,
  formatSessionDisplayTitle,
  isMainSession,
  pickInitialSession,
} from '../../pages/chat/chatMainSession';
import {
  hasStreamOutput,
  mergeStreamingMessage,
  resolveSessionDetail,
  shouldMergeStreamingMessage,
} from '../../pages/chat/chatMessageList';
import {
  CHAT_MESSAGE_PAGE_SIZE,
  LOAD_OLDER_TOP_THRESHOLD_PX,
  computePrependScrollTop,
  detectPrependedMessages,
  mergePrependedMessages,
  mergeUpdatedTailDetail,
} from '../../pages/chat/chatMessagePagination';
import { DRAWER_MOBILE_BREAKPOINT } from '../drawerResizeMath';
import { useStickyBottomScroll } from '../../pages/chat/useStickyBottomScroll';
import { useOnlineNodes } from '../../pages/nodes/Nodes.api';
import { subscribeProjectChanged } from '../../pages/projects/ProjectsPage.api';
import { subscribeAiModelsChanged } from '../../pages/settings/panes/models/ModelConfigApi';
import {
  QUICK_CHAT_CHANGED_EVENT,
  QUICK_CHAT_DRAFT_EVENT,
  quickChatApi,
  type QuickChatConfig,
  type QuickChatDraftPreview,
} from '../../pages/settings/panes/quickchat/QuickChat.api';
import { QuickChatAvatarArt, QuickChatEntryChip, topbarAvatarOf } from '../../pages/settings/panes/quickchat/QuickChat.avatar';
import {
  PLUGIN_CHAT_HANDOFF_EVENT,
  pluginChatHandoffScope,
  resolvePluginChatHandoffDelivery,
  takePluginChatHandoff,
} from '../pluginChatHandoff';
import {
  QUICK_CHAT_FOCUS_SESSION_EVENT,
  recordPluginChatHandoffSession,
} from '../pluginChatHandoffSessions';
import { QuickChatPanelContext } from '../quickChatPanelContext';
import type { QuickChatPanelValue } from '../quickChatPanelContext';
import { QuickChatComposer } from './QuickChatWidget.composer';
import { QuickChatContextPane } from './QuickChatWidget.context';
import { COPY, THINKING_LEVEL_LABELS_I18N } from './QuickChatWidget.copy';
import {
  DRAWER_MIN_WIDTH,
  NARROW_DRAWER_THRESHOLD,
  readStoredDrawerWidth,
  useQuickChatLayout,
} from './QuickChatWidget.layout';
import { QuickChatMessageList } from './QuickChatWidget.messages';
import { pickLatestGeneratingSession } from './QuickChatWidget.focusSession';
import { QuickChatSessionSidebar, SidebarToggleIcon } from './QuickChatWidget.sidebar';
import './QuickChatWidget.css';

/** 输入框是 Ant Design 的 Input.TextArea：ref 拿到的是组件实例，原生节点经 resizableTextArea.textArea 取。 */
type TextAreaRef = React.ComponentRef<typeof Input.TextArea>;

/** 抽屉两侧留白 = theme.css 的 --drawer-inset（唯一值 8px；QuickChatWidget.css 的抽屉宽度用同一变量收口）。 */
const QC_DRAWER_INSET_PX = 8;

/**
 * 会话列表默认展开的口径（用户要求「改为默认展开」）：抽屉有效宽度达到窄抽屉阈值（NARROW_DRAWER_THRESHOLD，
 * 与 QuickChatWidget.css 里 @container qc-drawer max-width:749px 的浮层回落同一口径）才算宽抽屉、默认展开；
 * 更窄的抽屉里会话列表是带遮罩的浮层（qc-sidebar-scrim），默认展开会盖住消息区，保持收起。
 * 不记用户偏好：每次打开抽屉都回到这个默认值（见 QuickChatFloatingHost 的重置 effect）。
 */
function defaultSidebarOpen(): boolean {
  const viewport = typeof window === 'undefined' ? 1440 : window.innerWidth;
  const drawerWidth =
    viewport <= DRAWER_MOBILE_BREAKPOINT
      ? viewport // ≤640px 抽屉全屏（CSS 移动端回落 width:100vw），有效宽度按视口算
      : Math.min(readStoredDrawerWidth(), viewport - QC_DRAWER_INSET_PX * 2);
  return drawerWidth >= NARROW_DRAWER_THRESHOLD;
}

export interface QuickChatController {
  visible: boolean;
  config: QuickChatConfig | null;
  panelOpen: boolean;
  setPanelOpen: React.Dispatch<React.SetStateAction<boolean>>;
  /** 打开抽屉并自动发送；handoffId 是 host.openChat 的转交 id，建会话成功处据此补记映射（t-990）。 */
  pendingPrompt: string | null;
  openWithPrompt: (
    prompt: string,
    handoffId?: string,
    nodeId?: string,
    handoffScope?: ChatHandoffScope | null,
  ) => void;
  consumePendingPrompt: () => void;
  /** pendingPrompt 携带的转交 id（普通「带提示词打开」入口没有）：随发送建会话后记映射。 */
  pendingHandoffId: string | null;
  consumePendingHandoffId: () => void;
  /** pendingPrompt 携带的任务范围（系统会话标题 + 工具白名单）：随新会话创建提交。 */
  pendingHandoffScope: ChatHandoffScope | null;
  consumePendingHandoffScope: () => void;
  /** host.openChat 携带的执行节点 id（如 UI 自动化生成弹窗所选节点）：继承到新会话节点选择器与 executionTarget。 */
  pendingNodeId: string | null;
  consumePendingNodeId: () => void;
  /** host.openChat（autoSend=false）的草稿预填：抽屉打开后写进输入框，不自动发送。 */
  pendingDraft: string | null;
  openWithDraft: (prompt: string, nodeId?: string, handoffScope?: ChatHandoffScope | null) => void;
  consumePendingDraft: () => void;
  /** 草稿转交的任务范围：用户手动发送时随新会话创建提交。 */
  pendingDraftScope: ChatHandoffScope | null;
  consumePendingDraftScope: () => void;
  /** host.openChatSession 命中映射：打开抽屉并聚焦该会话（走会话行同一条 selectSession 链路）。 */
  pendingFocusSession: string | null;
  focusSession: (sessionId: string) => void;
  consumeFocusSession: () => void;
}

export function useQuickChatEntry(enabled: boolean, isChatPage: boolean): QuickChatController {
  const [config, setConfig] = useState<QuickChatConfig | null>(null);
  const [draftPreview, setDraftPreview] = useState<QuickChatDraftPreview | null>(null);
  const [panelOpen, setPanelOpen] = useState(false);
  const [pendingPrompt, setPendingPrompt] = useState<string | null>(null);
  const [pendingHandoffId, setPendingHandoffId] = useState<string | null>(null);
  const [pendingHandoffScope, setPendingHandoffScope] = useState<ChatHandoffScope | null>(null);
  const [pendingNodeId, setPendingNodeId] = useState<string | null>(null);
  const [pendingDraft, setPendingDraft] = useState<string | null>(null);
  const [pendingDraftScope, setPendingDraftScope] = useState<ChatHandoffScope | null>(null);
  const [pendingFocusSession, setPendingFocusSession] = useState<string | null>(null);

  const openWithPrompt = useCallback(
    (
      prompt: string,
      handoffId?: string,
      nodeId?: string,
      handoffScope?: ChatHandoffScope | null,
    ) => {
      const clean = prompt.trim();
      if (clean) setPendingPrompt(clean);
      setPendingHandoffId(typeof handoffId === 'string' && handoffId.trim() ? handoffId.trim() : null);
      setPendingHandoffScope(handoffScope ?? null);
      setPendingNodeId(typeof nodeId === 'string' && nodeId.trim() ? nodeId.trim() : null);
      setPanelOpen(true);
    },
    [],
  );

  const consumePendingPrompt = useCallback(() => {
    setPendingPrompt(null);
  }, []);

  const consumePendingHandoffId = useCallback(() => {
    setPendingHandoffId(null);
  }, []);

  const consumePendingHandoffScope = useCallback(() => {
    setPendingHandoffScope(null);
  }, []);

  const consumePendingNodeId = useCallback(() => {
    setPendingNodeId(null);
  }, []);

  const openWithDraft = useCallback(
    (prompt: string, nodeId?: string, handoffScope?: ChatHandoffScope | null) => {
      const clean = prompt.trim();
      if (clean) setPendingDraft(clean);
      setPendingDraftScope(handoffScope ?? null);
      setPendingNodeId(typeof nodeId === 'string' && nodeId.trim() ? nodeId.trim() : null);
      setPanelOpen(true);
    },
    [],
  );

  const consumePendingDraft = useCallback(() => {
    setPendingDraft(null);
  }, []);

  const consumePendingDraftScope = useCallback(() => {
    setPendingDraftScope(null);
  }, []);

  const focusSession = useCallback((sessionId: string) => {
    const id = sessionId.trim();
    if (id) setPendingFocusSession(id);
    setPanelOpen(true);
  }, []);

  const consumeFocusSession = useCallback(() => {
    setPendingFocusSession(null);
  }, []);

  useEffect(() => {
    if (!enabled) return;
    let active = true;
    quickChatApi
      .get()
      .then((res) => {
        if (active) setConfig(res);
      })
      .catch(() => {
        /* 接口不可用时不强行展示 */
      });

    const onChanged = (event: Event) => {
      const detail = (event as CustomEvent<QuickChatConfig>).detail;
      if (detail) {
        setConfig(detail);
        setDraftPreview(null);
      }
    };
    const onDraft = (event: Event) => {
      const detail = (event as CustomEvent<QuickChatDraftPreview | null>).detail;
      setDraftPreview(detail ?? null);
    };
    window.addEventListener(QUICK_CHAT_CHANGED_EVENT, onChanged);
    window.addEventListener(QUICK_CHAT_DRAFT_EVENT, onDraft);
    return () => {
      active = false;
      window.removeEventListener(QUICK_CHAT_CHANGED_EVENT, onChanged);
      window.removeEventListener(QUICK_CHAT_DRAFT_EVENT, onDraft);
    };
  }, [enabled]);

  useEffect(() => {
    if (isChatPage && panelOpen) setPanelOpen(false);
  }, [isChatPage, panelOpen]);

  // 插件「转交对话执行」（host.openChat）优先由本抽屉承接：PluginIframe 入队后同步派发可取消的
  // wharttest:quickchat-handoff 事件，这里在抽屉可用时取出队列并打开抽屉（preventDefault=已承接，
  // 调用方不再跳页）。抽屉不可用（未启用 / 配置未就绪 / 正在完整对话页）不认领也不取队列——
  // 队列原样留给回退路径的 ChatPage 按 id 消费，语义与旧跳页一致；取出即删（一次性）不变。
  useEffect(() => {
    if (!enabled) return;
    const onHandoff = (event: Event) => {
      const detail = (event as CustomEvent<{ handoffId?: unknown }>).detail;
      const handoffId = typeof detail?.handoffId === 'string' ? detail.handoffId : '';
      // 先判可用性再取队列：不可用时队列不动，回退跳页的 ChatPage 才能按 id 取到。
      if (!config || isChatPage) return;
      const handoff = takePluginChatHandoff(handoffId);
      const delivery = resolvePluginChatHandoffDelivery({ handoff, drawerAvailable: true });
      if (delivery === 'fallback-navigate' || !handoff) return;
      event.preventDefault();
      const scope = pluginChatHandoffScope(handoff);
      if (delivery === 'drawer-send') openWithPrompt(handoff.prompt, handoff.id, handoff.nodeId, scope);
      else openWithDraft(handoff.prompt, handoff.nodeId, scope);
    };
    window.addEventListener(PLUGIN_CHAT_HANDOFF_EVENT, onHandoff);
    return () => window.removeEventListener(PLUGIN_CHAT_HANDOFF_EVENT, onHandoff);
  }, [enabled, config, isChatPage, openWithPrompt, openWithDraft]);

  // 插件「聚焦转交会话」（host.openChatSession，t-990）：PluginIframe 查到映射后同步派发可取消的
  // wharttest:quickchat-focus-session 事件，这里在抽屉可用时认领（preventDefault=已承接）并打开
  // 抽屉聚焦该会话；抽屉不可用（未启用 / 配置未就绪 / 正在完整对话页）不认领，PluginIframe
  // 回退跳 /app/chat?session=<sessionId> 深链（与 host.openChat 同一套可用判定）。
  useEffect(() => {
    if (!enabled) return;
    const onFocusSession = (event: Event) => {
      const detail = (event as CustomEvent<{ sessionId?: unknown }>).detail;
      const sessionId = typeof detail?.sessionId === 'string' ? detail.sessionId.trim() : '';
      if (!sessionId || !config || isChatPage) return;
      event.preventDefault();
      focusSession(sessionId);
    };
    window.addEventListener(QUICK_CHAT_FOCUS_SESSION_EVENT, onFocusSession);
    return () => window.removeEventListener(QUICK_CHAT_FOCUS_SESSION_EVENT, onFocusSession);
  }, [enabled, config, isChatPage, focusSession]);

  const effectiveConfig = useMemo<QuickChatConfig | null>(() => {
    if (!config) return null;
    if (!draftPreview) return config;
    return {
      ...config,
      mode: draftPreview.mode,
      selectedAvatarId: draftPreview.avatar.id,
      selectedAvatar: draftPreview.avatar,
    };
  }, [config, draftPreview]);

  return {
    visible: Boolean(enabled && effectiveConfig && !isChatPage),
    config: effectiveConfig,
    panelOpen,
    setPanelOpen,
    pendingPrompt,
    openWithPrompt,
    consumePendingPrompt,
    pendingHandoffId,
    consumePendingHandoffId,
    pendingHandoffScope,
    consumePendingHandoffScope,
    pendingNodeId,
    consumePendingNodeId,
    pendingDraft,
    openWithDraft,
    consumePendingDraft,
    pendingDraftScope,
    consumePendingDraftScope,
    pendingFocusSession,
    focusSession,
    consumeFocusSession,
  };
}

/**
 * 把快捷对话抽屉的开关交给页面子树（Provider 在 AppShell，包住 ProjectGate 与页面）：页面经叶子的
 * useQuickChatPanel 取值（host/quickChatPanelContext），与顶栏 / 悬浮入口、插件 AI 生成弹的是同一个抽屉。
 * 上下文值只随「抽屉是否可用」变：setPanelOpen 是稳定引用，壳层重渲染不会带着消费页面一起重渲染。
 */
export function QuickChatPanelProvider({
  ctrl,
  children,
}: {
  ctrl: QuickChatController;
  children: React.ReactNode;
}) {
  const { visible, setPanelOpen } = ctrl;
  const value = useMemo<QuickChatPanelValue>(
    () => ({ available: visible, open: () => setPanelOpen(true) }),
    [visible, setPanelOpen],
  );
  return <QuickChatPanelContext.Provider value={value}>{children}</QuickChatPanelContext.Provider>;
}

export function QuickChatTopbarTrigger({ ctrl }: { ctrl: QuickChatController }) {
  const { language } = useTheme();
  const t = COPY[language] ?? COPY.zh;
  const unreadCount = useMainSessionUnread(Boolean(ctrl.visible && ctrl.config?.mode === 'topbar'));
  const badgeText = formatUnreadBadge(unreadCount);
  if (!ctrl.visible || !ctrl.config || ctrl.config.mode !== 'topbar') return null;
  return (
    <button
      className="qc-topbar-btn"
      type="button"
      data-onboarding="quickchat-topbar-entry"
      draggable={false}
      onDragStart={(event) => event.preventDefault()}
      title={unreadCount > 0 ? `${t.openLabel} · ${t.unreadAria(unreadCount)}` : t.openLabel}
      aria-label={unreadCount > 0 ? `${t.openLabel} (${t.unreadAria(unreadCount)})` : t.openLabel}
      aria-expanded={ctrl.panelOpen}
      onClick={() => ctrl.setPanelOpen((prev) => !prev)}
    >
      <QuickChatEntryChip avatar={topbarAvatarOf(ctrl.config.selectedAvatar)} size="sm" />
      {badgeText ? (
        <span className="qc-unread-badge qc-unread-badge--sm" aria-hidden="true">
          {badgeText}
        </span>
      ) : null}
    </button>
  );
}

/**
 * 「完整对话」入口按钮已按产品要求隐藏（只摘除头部按钮渲染；页面与路由、AppShell 的 onOpenFullChat
 * 传参链保持不动）：恢复入口时在头部按钮 onClick 里调用本函数并把结果传给 onOpenFullChat 即可。
 * 项目私有模型（pmdl-*）与项目作用域模型不带出平台层的手递手规则保持唯一一份：
 * 主会话回平台层一律回落默认模型，其余会话带上当前所选模型（chatMainSessionAndMemory.test 钉住）。
 */
export function handoffModelId(input: {
  viewingMainSession: boolean;
  selectedModelScope?: string;
  selectedModelId: string;
}): string | undefined {
  const projectScoped =
    input.viewingMainSession &&
    (input.selectedModelScope === 'project' || input.selectedModelId.startsWith('pmdl-'));
  return projectScoped ? undefined : input.selectedModelId || undefined;
}

export function QuickChatFloatingHost({
  ctrl,
  currentRouteId: _currentRouteId,
  // 入口按钮已按产品要求隐藏，保留链路便于恢复
  onOpenFullChat: _onOpenFullChat,
}: {
  ctrl: QuickChatController;
  currentRouteId: string;
  onOpenFullChat: (
    sessionId?: string | null,
    modelId?: string,
    pluginBuilderMode?: boolean,
    nodeId?: string,
  ) => void;
}) {
  const { can } = useComposition();
  const canUseNodes = can('node.exec') || can('node.manage');
  /** 按钮级能力位（与完整对话页同一张表，docs/PERMISSION-ACTIONS.md §2）：审批裁决、插件工坊；页面不判权。 */
  const caps = chatActionCaps(can);
  const canPluginBuilder = caps.canBuildPlugin;
  const { language } = useTheme();
  const { projectId: layerProjectId, project: layerProject } = useProjectLayer();
  const chatLayer = layerProjectId ? 'project' : 'platform';
  const t = COPY[language] ?? COPY.zh;
  // describeError 的内部调用点拿不到上下文：抽屉挂载与语言切换时登记一次（WHTEST-2580）。
  useEffect(() => {
    setChatErrorLanguage(language);
  }, [language]);
  // 会话视图偏好（分组 / 排序 / 筛选）：与完整对话页共用同一份按账号记在本地的偏好（ChatPage.sessionViewStore），
  // 抽屉里改了、关掉抽屉后页面列表即已是新筛选；账号 id 变化即换键，不沿用上一个账号的视图。
  const { user } = useAuth();
  const sessionViewUserId = user?.id ?? null;
  const [sessionView, changeSessionView] = useSessionViewPreference(sessionViewUserId);

  // 会话列表默认展开（宽抽屉）；窄抽屉的浮层回落保持收起，口径见 defaultSidebarOpen。
  const [sidebarOpen, setSidebarOpen] = useState(defaultSidebarOpen);
  // 抽屉常驻挂载（不可见时才 return null），关掉再开不会重挂：每次打开都重置回默认展开，
  // 不在两次打开之间记忆上次的手动开关，也不新增偏好存储。
  useEffect(() => {
    if (ctrl.panelOpen) setSidebarOpen(defaultSidebarOpen());
  }, [ctrl.panelOpen]);
  const [sessions, setSessions] = useState<ChatSessionDetail[]>([]);
  const [sessionsLoading, setSessionsLoading] = useState(false);
  const [sessionsError, setSessionsError] = useState<string | null>(null);
  const [keyword, setKeyword] = useState('');
  const [confirmDeleteId, setConfirmDeleteId] = useState<string | null>(null);
  // 与完整对话页同一组操作：会话重命名、刷新消息、上下文面板（面板打开时与会话列表互斥，二者都是抽屉里的覆盖层）
  const [renameTarget, setRenameTarget] = useState<ChatSessionDetail | null>(null);
  const [contextOpen, setContextOpen] = useState(false);
  const { items: toasts, push, dismiss } = useToasts();

  const [activeSessionId, setActiveSessionId] = useState<string | null>(null);
  const [sessionSwitchSeq, setSessionSwitchSeq] = useState(0);
  const activeSessionIdRef = useRef<string | null>(null);
  const hasAutoSelectedRef = useRef(false);
  // 打开抽屉那一刻的「自动定位到正在生成会话」用到的三份快照（见下方 panelOpen effect）：
  // 会话列表镜像（列表未回来 / 生成会话不在列表时兜底）、每个会话「开始生成」的首次观察时间、
  // 与会话行点击同一条激活链路的 selectSession（定义在早退之后，经 ref 供 effect 调用）。
  const sessionsRef = useRef<ChatSessionDetail[]>([]);
  sessionsRef.current = sessions;
  const generatingSinceRef = useRef(new Map<string, number>());
  const selectSessionRef = useRef<(sessionId: string) => void>(() => {});

  const [detail, setDetailState] = useState<ChatSessionDetail | null>(null);
  const setDetail = useCallback(
    (
      next:
        | ChatSessionDetail
        | null
        | ((prev: ChatSessionDetail | null) => ChatSessionDetail | null),
    ) => {
      if (typeof next === 'function') {
        setDetailState(next);
      } else {
        setDetailState((prev) => (next ? mergeUpdatedTailDetail(prev, next) : null));
      }
    },
    [],
  );
  const [detailLoading, setDetailLoading] = useState(false);
  const [detailError, setDetailError] = useState<string | null>(null);
  const [loadingOlder, setLoadingOlder] = useState(false);
  const [olderError, setOlderError] = useState<string | null>(null);
  const detailSeqRef = useRef(0);
  const olderSeqRef = useRef(0);
  const loadingOlderRef = useRef(false);
  const detailRef = useRef<ChatSessionDetail | null>(null);
  detailRef.current = detail;

  const [models, setModels] = useState<ChatModelOption[]>([]);
  const [modelsReady, setModelsReady] = useState(false);
  const [defaultChatModel, setDefaultChatModel] = useState('');
  // 当前会话持久化的模型（WHTEST-707，与完整对话页同一口径）：详情 → 列表项；快照未到为 undefined。
  const sessionModel: string | null | undefined = useMemo(() => {
    if (activeSessionId === null) return null;
    const snapshot =
      detail && detail.id === activeSessionId
        ? detail
        : (sessions.find((item) => item.id === activeSessionId) ?? null);
    return snapshot ? (snapshot.model ?? null) : undefined;
  }, [activeSessionId, detail, sessions]);
  // 当前会话对象（详情 → 列表项）：对话内审批的显隐要读会话主人（WHTEST-1270）。
  const activeSession = useMemo(() => {
    if (activeSessionId === null) return null;
    return detail && detail.id === activeSessionId
      ? detail
      : (sessions.find((item) => item.id === activeSessionId) ?? null);
  }, [activeSessionId, detail, sessions]);
  // 对话内审批的显隐口径（WHTEST-1270）：持 approval.decide 或当前查看者是会话主人（与完整对话页同一判定）。
  const isOwnActiveSession =
    Boolean(activeSession?.ownerUserId) && activeSession?.ownerUserId === (user?.id ?? null);
  const canDecideInChat = canDecideInChatApproval({
    hasDecideCap: caps.canDecideApproval,
    isSessionOwner: isOwnActiveSession,
  });
  // 所选模型按会话保存与恢复（WHTEST-707）：显示从会话快照推导，选择即写回会话；与完整对话页同一条链路。
  const { selectedModel, selectedModelId, selectModel } = useChatModelSelection({
      models,
      defaultChatModel,
      modelsLoading: !modelsReady,
      sessionId: activeSessionId,
      sessionModel,
      layer: chatLayer,
      projectId: layerProjectId,
      userId: sessionViewUserId,
    });
  const [thinkingLevel, setThinkingLevel] = useState('medium');
  const [draftApprovalPolicy, setDraftApprovalPolicy] = useState('');
  const [selectedNodeId, setSelectedNodeId] = useState('');
  const selectedNodeIdRef = useRef(selectedNodeId);
  selectedNodeIdRef.current = selectedNodeId;
  const applySelectedNodeId = useCallback((nextNodeId: string) => {
    selectedNodeIdRef.current = nextNodeId;
    setSelectedNodeId(nextNodeId);
  }, []);
  const [pluginBuilderMode, setPluginBuilderMode] = useState(false);
  const [promptsOpen, setPromptsOpen] = useState(false);
  const [promptBusy, setPromptBusy] = useState(false);
  const [qcContext, setQcContext] = useState<ChatContextWindow | null>(null);
  const qcContextSeqRef = useRef(0);
  const builderActive = Boolean(canPluginBuilder && pluginBuilderMode);
  const { nodes: onlineNodes } = useOnlineNodes(
    Boolean(ctrl.panelOpen && ctrl.visible && canUseNodes),
  );
  const promptsState = usePrompts(Boolean(ctrl.panelOpen && ctrl.visible));

  useEffect(() => {
    if (!canPluginBuilder && pluginBuilderMode) {
      setPluginBuilderMode(false);
    }
  }, [canPluginBuilder, pluginBuilderMode]);

  const { sops } = useChatSops();
  const resolveSopName = useMemo(() => createSopNameResolver(sops, language), [sops, language]);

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
  const [sendError, setSendError] = useState<string | null>(null);
  const [copiedMsgId, setCopiedMsgId] = useState<string | null>(null);
  const [locallyExpiredIds, setLocallyExpiredIds] = useState<Set<string>>(() => new Set());

  const markApprovalExpired = useCallback((approvalId: string) => {
    setLocallyExpiredIds((prev) => {
      if (prev.has(approvalId)) return prev;
      const next = new Set(prev);
      next.add(approvalId);
      return next;
    });
  }, []);

  const stream = useSessionStream(activeSessionId);
  const { sending, pendingUser, streamingMessage, resolvingApprovalId, reissuingApprovalId } = stream;
  // 正在生成的会话集合（与侧栏「正在发送」小点同一来源）：抽屉宿主常驻挂载（不可见才 return null），
  // 关着抽屉也能持续观察到插件 / 系统执行发起的生成，供打开那一刻挑「最近开始生成」的会话用。
  const sendingSessionIds = useSendingSessionIds();
  const floatingUnread = useMainSessionUnread(ctrl.visible);
  const floatingBadgeText = formatUnreadBadge(floatingUnread);

  const scrollRef = useRef<HTMLDivElement>(null);
  const inputRef = useRef<TextAreaRef>(null);
  const sessionsSeqRef = useRef(0);
  const appliedCompletedSeqRef = useRef<{ id: string | null; seq: number }>({
    id: activeSessionId,
    seq: stream.completedSeq,
  });

  const layout = useQuickChatLayout({
    visible: ctrl.visible,
    panelOpen: ctrl.panelOpen,
    setPanelOpen: ctrl.setPanelOpen,
    config: ctrl.config,
    language,
    t,
    onPanelClosed: () => {
      setConfirmDeleteId(null);
      setPromptsOpen(false);
      setContextOpen(false);
      setRenameTarget(null);
    },
  });
  const { drawerWidth, drawerWidthLimit, resizing, entering, setEntering } = layout;

  activeSessionIdRef.current = activeSessionId;

  const setCurrentSessionId = useCallback((id: string | null) => {
    activeSessionIdRef.current = id;
    if (id) chatStreamStore.setLastActiveSessionId(id);
    setActiveSessionId(id);
  }, []);

  const loadSessionDetail = useCallback(
    async (sessionId: string, { syncSopMode = false }: { syncSopMode?: boolean } = {}) => {
      const seq = ++detailSeqRef.current;
      setDetailLoading(true);
      setDetailError(null);
      try {
        const res = await chatApi.getSession(sessionId, { limit: CHAT_MESSAGE_PAGE_SIZE });
        if (seq === detailSeqRef.current && activeSessionIdRef.current === sessionId) {
          setDetail((prev) => mergeUpdatedTailDetail(prev && prev.id === sessionId ? prev : null, res));
          if (syncSopMode) {
            setPluginBuilderMode(canPluginBuilder && Boolean(res.pluginBuilderMode));
            setSelectedNodeId(res.executionTarget?.mode === 'node' ? res.executionTarget.nodeId : '');
          }
        }
      } catch (err) {
        if (seq === detailSeqRef.current && activeSessionIdRef.current === sessionId) {
          setDetailError(describeError(err));
        }
      } finally {
        if (seq === detailSeqRef.current) setDetailLoading(false);
      }
    },
    [canPluginBuilder],
  );

  const loadOlderMessages = useCallback(async () => {
    const targetId = activeSessionIdRef.current;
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
      if (reqSeq !== olderSeqRef.current || activeSessionIdRef.current !== targetId) return;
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
        };
      });
    } catch (err) {
      if (reqSeq === olderSeqRef.current && activeSessionIdRef.current === targetId) {
        setOlderError(describeError(err));
      }
    } finally {
      if (reqSeq === olderSeqRef.current) {
        loadingOlderRef.current = false;
        setLoadingOlder(false);
      }
    }
  }, []);


  /**
   * 轮次导轨跨页直达（与完整对话页 ChatPage.api.loadUntilMessage 同一服务端契约 before_id + until_id）：
   * 目标消息还在更早未加载页时连续向前拉取（单次最多 TURN_JUMP_MAX_HOPS 跳），保持已加载消息区间连续不留空洞；
   * 预算耗尽仍未到达时经 olderError 给出「继续向上翻页」提示，不静默复位。抢占 olderSeqRef 分页序，
   * 避免与同时触发的滚动向上翻页互相覆盖。
   */
  const loadUntilMessage = useCallback(
    async (targetMessageId: string): Promise<boolean> => {
      const targetId = activeSessionIdRef.current;
      const cleanTarget = targetMessageId.trim();
      if (!targetId || !cleanTarget) return false;
      const initial = detailRef.current;
      if (!initial || initial.id !== targetId) return false;
      if ((initial.messages ?? []).some((m) => m.id === cleanTarget)) return true;
      if (!initial.hasMore) return false;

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
          if (reqSeq !== olderSeqRef.current || activeSessionIdRef.current !== targetId) return false;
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
          // 与完整对话页同一口径（WHTEST-969）：跳转预算耗尽但仍有更早历史——
          // 经 olderError 让历史条显示可操作入口，从已推进的游标继续向上翻页即可到达目标。
          setOlderError(t.loadUntilTooOld);
        }
        return found;
      } catch (err) {
        if (reqSeq === olderSeqRef.current && activeSessionIdRef.current === targetId) {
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
    // COPY[language] 是稳定引用：语言切换时才换新值，这里随它更新提示文案
    [t],
  );
  const refreshSessions = useCallback(
    async ({ syncActiveDetail = false }: { syncActiveDetail?: boolean } = {}) => {
      const seq = ++sessionsSeqRef.current;
      setSessionsLoading(true);
      setSessionsError(null);
      try {
        const res = await chatApi.listSessions('');
        if (seq !== sessionsSeqRef.current) return;
        const items = res.items ?? [];
        setSessions(items);

        const currentId = activeSessionIdRef.current;
        if (!currentId && !hasAutoSelectedRef.current && items.length > 0) {
          hasAutoSelectedRef.current = true;
          const preferredId = chatStreamStore.getPreferredSessionId();
          const initial = pickInitialSession(items, preferredId);
          if (!initial) return;
          const firstId = initial.id;
          setCurrentSessionId(firstId);
          setDetail(null);
          setPluginBuilderMode(canPluginBuilder && Boolean(initial.pluginBuilderMode));
          setSelectedNodeId(
            initial.executionTarget?.mode === 'node' ? initial.executionTarget.nodeId : '',
          );
          void loadSessionDetail(firstId, { syncSopMode: true });
          return;
        }
        if (currentId) {
          const exists = items.some((s) => s.id === currentId);
          if (!exists) {
            setSessionSwitchSeq((prev) => prev + 1);
            setCurrentSessionId(null);
            setDetail(null);
            setSelectedNodeId('');
            setPluginBuilderMode(false);
          } else if (syncActiveDetail) {
            void loadSessionDetail(currentId);
          }
        }
      } catch (err) {
        if (seq === sessionsSeqRef.current) setSessionsError(describeError(err));
      } finally {
        if (seq === sessionsSeqRef.current) setSessionsLoading(false);
      }
    },
    [canPluginBuilder, loadSessionDetail, setCurrentSessionId],
  );

  useEffect(() => {
    olderSeqRef.current += 1;
    loadingOlderRef.current = false;
    setLoadingOlder(false);
    setOlderError(null);
  }, [activeSessionId]);

  useEffect(() => {
    if (appliedCompletedSeqRef.current.id !== activeSessionId) {
      appliedCompletedSeqRef.current = { id: activeSessionId, seq: stream.completedSeq };
    }
  }, [activeSessionId, stream.completedSeq]);

  useEffect(() => {
    if (!ctrl.panelOpen || !ctrl.visible) return;
    const unsubList = chatStreamStore.subscribeSessionList(() => {
      void refreshSessions();
    });
    const unsubTitle = chatStreamStore.subscribeTitlePatch((sessionId, title) => {
      setDetail((prev) =>
        prev && prev.id === sessionId ? { ...prev, title, autoTitle: undefined } : prev,
      );
      setSessions((prev) =>
        prev.map((item) =>
          item.id === sessionId ? { ...item, title, autoTitle: undefined } : item,
        ),
      );
    });
    const unsubModel = chatStreamStore.subscribeModelPatch((sessionId, modelId) => {
      // 显式选择模型（任一处界面）：手里的会话快照同步改掉，输入区立即显示新选择（WHTEST-707）。
      setDetail((prev) => (prev && prev.id === sessionId ? { ...prev, model: modelId } : prev));
      setSessions((prev) =>
        prev.map((item) => (item.id === sessionId ? { ...item, model: modelId } : item)),
      );
    });
    return () => {
      unsubList();
      unsubTitle();
      unsubModel();
    };
  }, [ctrl.panelOpen, ctrl.visible, refreshSessions]);

  const markQuickChatMainRead = useCallback(() => {
    chatLiveStore.setUnreadCount(0);
    chatApi.markMainSessionRead().catch(() => {
      /* 静默容错 */
    });
  }, []);

  useEffect(() => {
    if (!ctrl.panelOpen || !ctrl.visible) return;
    const current = detail ?? sessions.find((s) => s.id === activeSessionId) ?? null;
    if (!current || !isMainSession(current)) return;
    if ((current.unreadCount ?? 0) > 0 || chatLiveStore.getUnreadCount() > 0) {
      markQuickChatMainRead();
    }
  }, [ctrl.panelOpen, ctrl.visible, activeSessionId, detail, sessions, markQuickChatMainRead]);

  // 当前打开的是否主会话：唤醒运行落进系统执行会话后，只有主会话的未读才走 markMainSessionRead
  // 同步服务端（与 ChatPage 同口径）；回调从 ref 取值，detail / sessions 变化不会重订阅实时事件。
  const activeIsMainSessionRef = useRef(false);
  activeIsMainSessionRef.current = isMainSession(
    detail && detail.id === activeSessionId
      ? detail
      : (sessions.find((s) => s.id === activeSessionId) ?? null),
  );

  const handleQuickChatLiveEvent = useCallback(
    (evt: { type: string; sessionId?: string }) => {
      if (!ctrl.panelOpen || !ctrl.visible) return;
      if (evt.type === 'proactive_message') {
        void refreshSessions({ syncActiveDetail: evt.sessionId === activeSessionIdRef.current });
        if (evt.sessionId && evt.sessionId === activeSessionIdRef.current) {
          if (activeIsMainSessionRef.current) {
            markQuickChatMainRead();
          } else {
            // 正打开的是系统执行等非主会话：只清该会话未读并走通用已读接口，不能动主会话角标。
            chatLiveStore.setSessionUnread(evt.sessionId, 0);
            chatApi.markSessionRead(evt.sessionId).catch(() => {
              /* 静默容错 */
            });
          }
        }
      } else if (evt.type === 'unread_updated') {
        void refreshSessions();
      }
    },
    [ctrl.panelOpen, ctrl.visible, refreshSessions, markQuickChatMainRead],
  );
  useChatLiveEvents(ctrl.visible, handleQuickChatLiveEvent);

  // 记录每个会话「开始生成」的首次观察时间：打开抽屉挑「最近开始生成」的那一个用
  // （QuickChatWidget.focusSession）。生成结束的会话随即摘除，下一次生成重新记。
  useEffect(() => {
    const seen = generatingSinceRef.current;
    for (const id of sendingSessionIds) {
      if (!seen.has(id)) seen.set(id, Date.now());
    }
    for (const id of [...seen.keys()]) {
      if (!sendingSessionIds.has(id)) seen.delete(id);
    }
  }, [sendingSessionIds]);

  // 打开抽屉那一刻：若存在正在生成的会话（插件 / 系统执行发起、跑在独立会话里），自动定位到
  // 最近开始生成的那一个，并走与点击会话行完全相同的激活链路（selectSession：加载详情、清错误态、
  // 窄抽屉收起列表）；没有正在生成的会话就不动（维持现状默认落点）。判定只在「打开这一次」生效——
  // 依赖只有 panelOpen / visible，打开后用户手动切会话不被接管；关闭再打开时按当时的生成集合重新判定。
  // 带提示词打开（openWithPrompt）是要开新会话发送，不抢定位；带草稿打开（openWithDraft，
  // host.openChat autoSend=false）与聚焦打开（focusSession，host.openChatSession）同理不抢定位；
  // 最近开始生成的就是主会话也不跳（行为不变）。
  useEffect(() => {
    if (!ctrl.panelOpen || !ctrl.visible) return;
    if (ctrl.pendingPrompt) return;
    if (ctrl.pendingDraft) return;
    if (ctrl.pendingFocusSession) return;
    const target = pickLatestGeneratingSession(
      chatStreamStore.getSendingSessionIds(),
      sessionsRef.current,
      generatingSinceRef.current,
    );
    if (!target) return;
    // 主会话再兜底判一次（生成会话尚未进列表时 pickLatestGeneratingSession 拿不到 kind）。
    const targetSnapshot =
      sessionsRef.current.find((item) => item.id === target) ??
      (detailRef.current?.id === target ? detailRef.current : null);
    if (targetSnapshot && isMainSession(targetSnapshot)) return;
    // 抢在 refreshSessions 的「默认主会话」兜底之前：列表回来后不再覆盖本次定位。
    hasAutoSelectedRef.current = true;
    selectSessionRef.current(target);
  }, [ctrl.panelOpen, ctrl.visible]);

  useEffect(() => {
    if (!activeSessionId || !stream.completedSession || stream.completedSession.id !== activeSessionId) {
      return;
    }
    if (
      appliedCompletedSeqRef.current.id === activeSessionId &&
      stream.completedSeq <= appliedCompletedSeqRef.current.seq
    ) {
      return;
    }
    appliedCompletedSeqRef.current = { id: activeSessionId, seq: stream.completedSeq };
    setDetail(stream.completedSession);
  }, [activeSessionId, stream.completedSeq, stream.completedSession, setDetail]);

  useEffect(() => {
    if (!stream.error) return;
    setSendError(stream.error);
    if (stream.failedDraft) {
      setDraft((prev) => (prev ? prev : stream.failedDraft ?? ''));
    }
    if (stream.failedImages?.length) {
      setPendingImages((prev) => (prev.length > 0 ? prev : stream.failedImages ?? []));
    }
    if (stream.failedDocuments?.length) {
      setPendingDocuments((prev) => (prev.length > 0 ? prev : stream.failedDocuments ?? []));
    }
    chatStreamStore.clearError(activeSessionId);
  }, [
    activeSessionId,
    stream.error,
    stream.failedDraft,
    stream.failedImages,
    stream.failedDocuments,
  ]);

  useEffect(() => {
    if (!ctrl.panelOpen || !ctrl.visible) return;
    let active = true;
    let seq = 0;

    const loadModels = () => {
      const reqSeq = ++seq;
      chatApi
        .listModels(layerProjectId)
        .then((res) => {
          if (!active || reqSeq !== seq) return;
          const available = (res.items ?? []).filter(
            (item) => item.enabled && item.modelType !== 'embedding',
          );
          setModels(available);
          setDefaultChatModel(res.defaultChatModel || '');
          // 所选模型不在这里定：输入区显示的模型从当前会话快照推导（useChatModelSelection，WHTEST-707）。
        })
        .catch(() => {
          /* 模型列表暂不可用时不阻断抽屉打开 */
        })
        .finally(() => {
          if (active && reqSeq === seq) setModelsReady(true);
        });
    };

    loadModels();
    const unsubscribeProject = subscribeProjectChanged(() => {
      loadModels();
    });
    const unsubscribeModels = subscribeAiModelsChanged(() => {
      loadModels();
    });
    void refreshSessions({ syncActiveDetail: Boolean(activeSessionIdRef.current) });

    return () => {
      active = false;
      unsubscribeProject();
      unsubscribeModels();
    };
  }, [ctrl.panelOpen, ctrl.visible, layerProjectId, refreshSessions]);

  useEffect(() => {
    const model = models.find((m) => m.id === selectedModelId) ?? null;
    const options = model?.reasoningLevels?.length ? model.reasoningLevels : DEFAULT_THINKING_LEVELS;
    const preferred = model?.defaultReasoningLevel || 'medium';
    setThinkingLevel(options.includes(preferred) ? preferred : options[0]);
  }, [models, selectedModelId]);

  const sendMessageRef = useRef<
    (textOverride?: string, handoffScopeOverride?: ChatHandoffScope | null) => Promise<boolean | undefined>
  >(async () => false);
  // pendingPrompt 携带的转交 id（t-990）：随这次发送建会话成功处补记 handoffId→sessionId 映射；
  // 发送结束（无论成败）即清 ref，不把映射挂到用户后续手动发起的会话上。
  const claimedHandoffIdRef = useRef<string | null>(null);
  // host.openChat 的任务范围（标题 + 工具白名单）：随新会话创建提交；草稿路径等用户手动发送时用。
  const claimedHandoffScopeRef = useRef<ChatHandoffScope | null>(null);
  const draftHandoffScopeRef = useRef<ChatHandoffScope | null>(null);

  useEffect(() => {
    if (!ctrl.visible || !ctrl.panelOpen || !ctrl.pendingPrompt) return;
    // 防止首次打开时 refreshSessions 自动切回旧会话覆盖本次搜索提问
    hasAutoSelectedRef.current = true;
    const inheritedNodeId = canUseNodes && ctrl.pendingNodeId ? ctrl.pendingNodeId : '';
    // 若当前停留在旧会话，先切到干净的新会话再发送，避免混入无关上下文或被旧会话流阻塞
    if (activeSessionIdRef.current !== null) {
      setSessionSwitchSeq((prev) => prev + 1);
      detailSeqRef.current += 1;
      setCurrentSessionId(null);
      setDetail(null);
      setDetailError(null);
      setSendError(null);
      setPendingImages([]);
      setImageNotice(null);
      setPendingDocuments([]);
      setDocumentNotice(null);
      setConfirmDeleteId(null);
      applySelectedNodeId(inheritedNodeId);
      setPluginBuilderMode(false);
      return;
    }
    if (!modelsReady || sending || stream.creatingSession) return;
    const text = ctrl.pendingPrompt;
    const claimedHandoffId = ctrl.pendingHandoffId;
    const claimedHandoffScope = ctrl.pendingHandoffScope;
    ctrl.consumePendingPrompt();
    ctrl.consumePendingHandoffId();
    ctrl.consumePendingHandoffScope();
    ctrl.consumePendingNodeId();
    applySelectedNodeId(inheritedNodeId);
    claimedHandoffIdRef.current = claimedHandoffId;
    claimedHandoffScopeRef.current = claimedHandoffScope;
    void sendMessageRef.current(text).finally(() => {
      claimedHandoffIdRef.current = null;
      claimedHandoffScopeRef.current = null;
    });
  }, [
    ctrl.visible,
    ctrl.panelOpen,
    ctrl.pendingPrompt,
    ctrl.consumePendingPrompt,
    ctrl.pendingHandoffId,
    ctrl.consumePendingHandoffId,
    ctrl.pendingHandoffScope,
    ctrl.consumePendingHandoffScope,
    ctrl.pendingNodeId,
    ctrl.consumePendingNodeId,
    canUseNodes,
    activeSessionId,
    modelsReady,
    sending,
    stream.creatingSession,
    setCurrentSessionId,
    applySelectedNodeId,
  ]);

  // host.openChat（autoSend=false）的草稿预填：与自动发送同一条「先切干净新会话」的链路
  // （与完整对话页 handoff 草稿路径同口径），但只把指令写进输入框、不自动发送——由用户确认后
  // 自己发送；发送失败的可读报错与普通草稿发送同一条 setSendError 路径。
  useEffect(() => {
    if (!ctrl.visible || !ctrl.panelOpen || !ctrl.pendingDraft) return;
    hasAutoSelectedRef.current = true;
    const inheritedNodeId = canUseNodes && ctrl.pendingNodeId ? ctrl.pendingNodeId : '';
    if (activeSessionIdRef.current !== null) {
      setSessionSwitchSeq((prev) => prev + 1);
      detailSeqRef.current += 1;
      setCurrentSessionId(null);
      setDetail(null);
      setDetailError(null);
      setSendError(null);
      setPendingImages([]);
      setImageNotice(null);
      setPendingDocuments([]);
      setDocumentNotice(null);
      setConfirmDeleteId(null);
      applySelectedNodeId(inheritedNodeId);
      setPluginBuilderMode(false);
      return;
    }
    applySelectedNodeId(inheritedNodeId);
    setDraft(ctrl.pendingDraft);
    draftHandoffScopeRef.current = ctrl.pendingDraftScope;
    ctrl.consumePendingDraft();
    ctrl.consumePendingDraftScope();
    ctrl.consumePendingNodeId();
    window.requestAnimationFrame(() => inputRef.current?.focus());
  }, [
    ctrl.visible,
    ctrl.panelOpen,
    ctrl.pendingDraft,
    ctrl.consumePendingDraft,
    ctrl.pendingDraftScope,
    ctrl.consumePendingDraftScope,
    ctrl.pendingNodeId,
    ctrl.consumePendingNodeId,
    canUseNodes,
    activeSessionId,
    setCurrentSessionId,
    applySelectedNodeId,
  ]);

  // host.openChatSession 命中映射（t-990）：抽屉打开后走与点击会话行同一条 selectSession 链路聚焦
  // 会话（找不到的会话由详情 404 回落与列表既有口径兜底，不弹错误）。声明在「自动定位」effect 之后：
  // 打开那一拍自动定位先看到 pendingFocusSession 直接让位，这里再消费并选中。
  useEffect(() => {
    if (!ctrl.visible || !ctrl.panelOpen || !ctrl.pendingFocusSession) return;
    const sessionId = ctrl.pendingFocusSession;
    ctrl.consumeFocusSession();
    selectSessionRef.current(sessionId);
  }, [
    ctrl.visible,
    ctrl.panelOpen,
    ctrl.pendingFocusSession,
    ctrl.consumeFocusSession,
  ]);

  useEffect(() => {
    if (!ctrl.panelOpen) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape' && !promptsOpen && !contextOpen && !document.querySelector('dialog[open]')) {
        ctrl.setPanelOpen(false);
      }
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [ctrl, promptsOpen, contextOpen]);

  const streamHasOutput = hasStreamOutput(streamingMessage);
  // 流式完成的那次提交 streamingMessage 已置空、detail 要等 effect 才跟上：直接画尚未应用的
  // completedSession，否则消息行回退到审批暂停时的旧副本、预览卡与 iframe 卸载重建（WHTEST-787）。
  const rawActiveDetail = resolveSessionDetail({
    activeId: activeSessionId,
    detail,
    completedSession: stream.completedSession,
    applied: appliedCompletedSeqRef.current,
    completedSeq: stream.completedSeq,
  });
  const activeDetail =
    rawActiveDetail &&
    detail &&
    rawActiveDetail !== detail &&
    rawActiveDetail.id === detail.id
      ? mergeUpdatedTailDetail(detail, rawActiveDetail)
      : rawActiveDetail;

  // 刷新 / 打开抽屉时接回服务端仍在进行的回合（WHTEST-994）：与完整对话页同一入口、同一套状态机。
  useEffect(() => {
    if (
      ctrl.panelOpen &&
      ctrl.visible &&
      activeSessionId &&
      activeDetail &&
      activeDetail.id === activeSessionId &&
      activeDetail.turnInProgress
    ) {
      void chatStreamStore.resumeTurn(activeSessionId);
    }
  }, [ctrl.panelOpen, ctrl.visible, activeSessionId, activeDetail?.id, activeDetail?.turnInProgress]);
  const rawMessages =
    activeDetail?.messages ?? sessions.find((s) => s.id === activeSessionId)?.messages ?? [];

  // WHTEST-1241：抽屉当前所在会话生效的专题提示词——与完整对话页同一份判定（chatSessionPrompt.ts）：
  // 用户专题会话用自己记住的那一个，别的对话不跟着切换；主会话 / 系统执行会话 / 所选已失效时是全局生效项。
  const promptItems = promptsState.data?.items ?? [];
  const promptSession = activeDetail ?? sessions.find((s) => s.id === activeSessionId) ?? null;
  const sessionPromptId = resolveSessionPromptId(
    promptSession,
    promptsState.data?.activePromptId ?? '',
    promptItems.filter((item) => item.enabled).map((item) => item.id),
  );
  const activePrompt =
    promptItems.find((item) => item.id === sessionPromptId) ?? promptsState.data?.activePrompt;

  useEffect(() => {
    if (!ctrl.panelOpen || !ctrl.visible) return;
    const seq = ++qcContextSeqRef.current;
    chatApi
      .getContext(activeSessionId, selectedModelId || undefined, chatLayer, layerProjectId)
      .then((res) => {
        if (seq !== qcContextSeqRef.current) return;
        setQcContext(res);
      })
      .catch(() => {
        /* 快捷抽屉上下文指示为非阻断辅助信息，拉取失败时静默保留上次状态 */
      });
  }, [
    ctrl.panelOpen,
    ctrl.visible,
    activeSessionId,
    selectedModelId,
    chatLayer,
    layerProjectId,
    stream.completedSeq,
    rawMessages.length,
    activeDetail?.stats?.tokenTotal,
    sessionPromptId,
    promptsState.data?.mainPrompt?.content,
  ]);

  const visiblePendingUser =
    pendingUser && !rawMessages.some((msg) => msg.id === pendingUser.id) ? pendingUser : null;
  // 提示词胶囊按会话状态就近渲染（与 composer 两处互斥）：空会话在输入框上方，发送过消息（含发送中）后移到头部标题旁。
  const qcSessionStarted =
    (activeDetail?.messages.length ?? 0) > 0 || Boolean(visiblePendingUser);
  // 待落库的用户消息与流式 assistant 消息都并入同一个按 id keyed 的列表（用户消息在前、回复在后）：
  // 流式结束时同 key 原位复用，草稿预览卡与 iframe 不重挂，避免插件开发完成那一刻预览整帧重载闪动（WHTEST-770）。
  // 首个输出之前被停止的回合同样并入这条 status=stopped 的消息：与完整对话页一致显示「对话已暂停」（WHTEST-1225）。
  const renderedMessages = mergeStreamingMessage(
    visiblePendingUser ? [...rawMessages, visiblePendingUser] : rawMessages,
    shouldMergeStreamingMessage(streamingMessage) ? streamingMessage : null,
  );

  // 被打断回合的「继续生成」：与完整对话页同一判定（resolveRefreshRecovery）。在途标记只在用户
  // 停止 / 正常完成时清除，异常收尾（断流 / 部署重启把回合进程带走）保留它——据此认出「最后一轮
  // 没有完整结束」。判定吃本地并入的流式消息：服务端没落盘回复时，本地 stopped 占位也要挂得上按钮。
  const qcResume = (() => {
    if (sending || stream.creatingSession || !activeSessionId) return null;
    const marker = readInflightTurn(sessionViewUserId);
    if (!marker) return null;
    const decision = resolveRefreshRecovery(
      { id: activeSessionId, messages: renderedMessages },
      marker,
    );
    if (!decision.recover || decision.reason !== 'stopped-reply') return null;
    const lastMsg = renderedMessages[renderedMessages.length - 1];
    return lastMsg ? { messageId: lastMsg.id, content: marker.content } : null;
  })();

  const { handlers: scrollHandlers, pinIfSticky, forcePin, releaseSticky } =
    useStickyBottomScroll(scrollRef);
  const prevSendingRef = useRef(sending);
  const firstRenderedId = renderedMessages[0]?.id ?? null;
  const prevScrollSessionRef = useRef<string | null>(activeSessionId);
  const prevFirstRenderedIdRef = useRef<string | null>(firstRenderedId);
  const prevScrollMetricsRef = useRef<{ scrollTop: number; scrollHeight: number }>({
    scrollTop: 0,
    scrollHeight: 0,
  });
  const suppressAutoLoadRef = useRef(false);
  const hasMoreOlder = Boolean(activeDetail?.hasMore);

  const handleMessageListScroll = useCallback<React.UIEventHandler<HTMLDivElement>>(
    (event) => {
      scrollHandlers.onScroll(event);
      const el = scrollRef.current ?? event.currentTarget;
      prevScrollMetricsRef.current = {
        scrollTop: el.scrollTop,
        scrollHeight: el.scrollHeight,
      };
      if (suppressAutoLoadRef.current) {
        suppressAutoLoadRef.current = false;
        return;
      }
      if (
        hasMoreOlder &&
        !loadingOlder &&
        !detailLoading &&
        el.scrollHeight > el.clientHeight &&
        el.scrollTop <= LOAD_OLDER_TOP_THRESHOLD_PX
      ) {
        void loadOlderMessages();
      }
    },
    [scrollHandlers, hasMoreOlder, loadingOlder, detailLoading, loadOlderMessages],
  );

  const mergedScrollHandlers = useMemo(
    () => ({
      ...scrollHandlers,
      onScroll: handleMessageListScroll,
    }),
    [scrollHandlers, handleMessageListScroll],
  );

  // 切换会话或重新打开抽屉时恢复吸底，方便立即看到最新消息。
  useLayoutEffect(() => {
    const el = scrollRef.current;
    prevScrollSessionRef.current = activeSessionId;
    prevFirstRenderedIdRef.current = firstRenderedId;
    if (ctrl.panelOpen) forcePin();
    if (el) {
      prevScrollMetricsRef.current = {
        scrollTop: el.scrollTop,
        scrollHeight: el.scrollHeight,
      };
    }
  }, [activeSessionId, ctrl.panelOpen, forcePin]);

  // 仅在用户发起新一轮提问（sending false -> true）时恢复吸底，中途流式更新尊重用户上滑。
  useLayoutEffect(() => {
    const justStartedSending = sending && !prevSendingRef.current;
    prevSendingRef.current = sending;
    if (justStartedSending) forcePin();
  }, [sending, forcePin]);

  useLayoutEffect(() => {
    if (!ctrl.panelOpen) return;
    const el = scrollRef.current;
    const sameSession = prevScrollSessionRef.current === activeSessionId;
    const didPrepend = sameSession && detectPrependedMessages(prevFirstRenderedIdRef.current, renderedMessages);
    if (didPrepend && el) {
      suppressAutoLoadRef.current = true;
      el.scrollTop = computePrependScrollTop(
        prevScrollMetricsRef.current.scrollTop,
        prevScrollMetricsRef.current.scrollHeight,
        el.scrollHeight,
      );
      window.requestAnimationFrame(() => {
        suppressAutoLoadRef.current = false;
      });
    } else {
      pinIfSticky();
    }
    prevScrollSessionRef.current = activeSessionId;
    prevFirstRenderedIdRef.current = firstRenderedId;
    if (el) {
      prevScrollMetricsRef.current = {
        scrollTop: el.scrollTop,
        scrollHeight: el.scrollHeight,
      };
    }
  }, [
    activeSessionId,
    firstRenderedId,
    renderedMessages.length,
    loadingOlder,
    visiblePendingUser?.id,
    streamingMessage?.content,
    streamingMessage?.thinking,
    streamingMessage?.toolCalls?.length,
    sending,
    ctrl.panelOpen,
    pinIfSticky,
  ]);

  useEffect(() => {
    if (!ctrl.panelOpen) return;
    const frame = window.requestAnimationFrame(() => inputRef.current?.focus());
    return () => window.cancelAnimationFrame(frame);
  }, [ctrl.panelOpen]);

  useEffect(() => {
    const el = inputRef.current?.resizableTextArea?.textArea;
    if (!el) return;
    el.style.height = 'auto';
    el.style.height = `${Math.min(120, Math.max(36, el.scrollHeight))}px`;
  }, [draft, ctrl.panelOpen]);

  const filteredSessions = useMemo(() => {
    const kw = keyword.trim().toLowerCase();
    if (!kw) return sessions;
    return sessions.filter(
      (s) =>
        s.title.toLowerCase().includes(kw) ||
        (s.requirement || '').toLowerCase().includes(kw) ||
        (s.latestTurnTitle || '').toLowerCase().includes(kw),
    );
  }, [sessions, keyword]);

  const [nowMs, setNowMs] = useState(() => Date.now());
  useEffect(() => {
    if (!ctrl.panelOpen || !sidebarOpen) return undefined;
    setNowMs(Date.now());
    const timer = window.setInterval(() => setNowMs(Date.now()), 30_000);
    return () => window.clearInterval(timer);
  }, [ctrl.panelOpen, sidebarOpen]);

  const visionEnabled = Boolean(selectedModel?.supportsVision);
  const imgCopy = CHAT_IMAGE_COPY[language] ?? CHAT_IMAGE_COPY.zh;
  const docCopy = CHAT_DOCUMENT_COPY[language] ?? CHAT_DOCUMENT_COPY.zh;
  const visionMismatch = pendingImages.length > 0 && !visionEnabled;
  const effectiveImageNotice = visionMismatch ? imgCopy.visionSwitchedNotice : imageNotice;
  const canSendMessage =
    !sending &&
    !stream.creatingSession &&
    !visionMismatch &&
    (draft.trim().length > 0 || pendingImages.length > 0 || pendingDocuments.length > 0);
  const thinkingOptions = selectedModel?.reasoningLevels?.length
    ? selectedModel.reasoningLevels
    : DEFAULT_THINKING_LEVELS;
  const thinkingLabels = THINKING_LEVEL_LABELS_I18N[language] ?? THINKING_LEVEL_LABELS_I18N.zh;
  const activeThinkingLevel = thinkingOptions.includes(thinkingLevel)
    ? thinkingLevel
    : thinkingOptions[0];

  if (!ctrl.visible || !ctrl.config) return null;

  const { mode, selectedAvatar } = ctrl.config;
  const configLabels: ChatConfigLabels = {
    trigger: t.configAria,
    model: t.model,
    reasoningLevel: t.reasoningLevel,
    noModel: t.noModel,
    selectModel: t.selectModel,
    selectReasoningLevel: t.selectReasoningLevel,
    levelLabels: thinkingLabels,
  };
  const activeSummary = sessions.find((s) => s.id === activeSessionId);
  const currentSessionObj = detail?.id === activeSessionId ? detail : activeSummary;
  const currentTitle = currentSessionObj
    ? formatSessionDisplayTitle(currentSessionObj, language)
    : t.title;

  const selectSession = (sessionId: string) => {
    setSendError(null);
    setConfirmDeleteId(null);
    if (sessionId !== activeSessionIdRef.current) {
      setSessionSwitchSeq((prev) => prev + 1);
      setPendingImages([]);
      setImageNotice(null);
      setPendingDocuments([]);
      setDocumentNotice(null);
      setCurrentSessionId(sessionId);
      const cached = sessions.find((s) => s.id === sessionId) ?? null;
      setDetail(null);
      setPluginBuilderMode(canPluginBuilder && Boolean(cached?.pluginBuilderMode));
      setSelectedNodeId(
        cached?.executionTarget?.mode === 'node' ? cached.executionTarget.nodeId : '',
      );
    }
    void loadSessionDetail(sessionId, { syncSopMode: true });
    if (drawerWidth < NARROW_DRAWER_THRESHOLD) setSidebarOpen(false);
  };
  // 打开抽屉的自动定位复用这条与点击会话行相同的激活链路（effect 在早退之前，只能经 ref 调到这里）。
  selectSessionRef.current = selectSession;

  const startNewSession = () => {
    // WHTEST-1441：进行中的对话不阻断新建——会话流按 sessionId 隔离（旧会话在后台继续流式，
    // 列表徽标照常显示），「新对话」只是把本地视图切到一张干净的空会话，不需要等旧流结束。
    setSessionSwitchSeq((prev) => prev + 1);
    hasAutoSelectedRef.current = true;
    // 新对话的模型取这一作用域最近一次显式选择（useChatModelSelection 的草稿模型，WHTEST-707 / 715），
    // 首条消息创建会话时随请求写进会话。
    detailSeqRef.current += 1;
    setCurrentSessionId(null);
    setDetail(null);
    setDetailError(null);
    setSendError(null);
    setPendingImages([]);
    setImageNotice(null);
    setPendingDocuments([]);
    setDocumentNotice(null);
    setConfirmDeleteId(null);
    setSelectedNodeId('');
    setPluginBuilderMode(false);
    if (drawerWidth < NARROW_DRAWER_THRESHOLD) setSidebarOpen(false);
    window.requestAnimationFrame(() => inputRef.current?.focus());
  };

  const deleteSession = async (sessionId: string) => {
    const target = sessions.find((s) => s.id === sessionId);
    if (target && !canDeleteSession(target)) {
      setConfirmDeleteId(null);
      return;
    }
    try {
      chatStreamStore.clearSession(sessionId);
      await chatApi.deleteSession(sessionId);
      const nextList = sessions.filter((s) => s.id !== sessionId);
      setSessions(nextList);
      setConfirmDeleteId(null);
      if (activeSessionIdRef.current === sessionId) {
        setSessionSwitchSeq((prev) => prev + 1);
        setPendingImages([]);
        setImageNotice(null);
        setPendingDocuments([]);
        setDocumentNotice(null);
        const nextId = nextList[0]?.id ?? null;
        setCurrentSessionId(nextId);
        if (nextId) {
          setDetail(null);
          setPluginBuilderMode(canPluginBuilder && Boolean(nextList[0].pluginBuilderMode));
          setSelectedNodeId(
            nextList[0].executionTarget?.mode === 'node' ? nextList[0].executionTarget.nodeId : '',
          );
          void loadSessionDetail(nextId, { syncSopMode: true });
        } else {
          setDetail(null);
          setSelectedNodeId('');
          setPluginBuilderMode(false);
        }
      }
    } catch (err) {
      setSendError(describeError(err));
    }
  };

  const handleAddImages = async (files: File[]) => {
    if (files.length === 0) return;
    const { added, error } = await readImageFiles(files, pendingImagesRef.current, language);
    if (added.length > 0) {
      setPendingImages((prev) => [...prev, ...added]);
    }
    setImageNotice(error);
  };

  const handleRemoveImage = (id: string) => {
    setPendingImages((prev) => prev.filter((item) => item.id !== id));
    setImageNotice(null);
  };

  const handleAddDocuments = async (files: File[]) => {
    if (files.length === 0) return;
    let remaining = CHAT_DOCUMENT_LIMIT - pendingDocumentsRef.current.length;
    if (remaining <= 0) {
      setDocumentNotice(docCopy.tooManyDocuments);
      return;
    }
    const accepted: File[] = [];
    let notice: string | null = null;
    for (const file of files) {
      if (remaining <= 0) {
        notice = docCopy.tooManyDocuments;
        break;
      }
      if (!inferChatDocumentKind(file)) {
        notice = docCopy.unsupportedType;
        continue;
      }
      if (!file.size || file.size > CHAT_DOCUMENT_MAX_BYTES) {
        notice = docCopy.fileTooLarge;
        continue;
      }
      accepted.push(file);
      remaining -= 1;
    }
    if (accepted.length === 0) {
      setDocumentNotice(notice);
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
          notice = describeError(err) || docCopy.uploadFailed;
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
  };

  const handleRemoveDocument = (id: string) => {
    setPendingDocuments((prev) => prev.filter((item) => item.id !== id));
    setDocumentNotice(null);
  };

  const handleVisionDisabledPaste = () => {
    setImageNotice(imgCopy.visionDisabledPaste);
  };

  const stopSending = () => {
    chatStreamStore.stop(activeSessionIdRef.current);
  };

  const sendMessage = async (textOverride?: string, handoffScopeOverride?: ChatHandoffScope | null) => {
    const content = (typeof textOverride === 'string' ? textOverride : draft).trim();
    const imgs = pendingImagesRef.current;
    const docs = pendingDocumentsRef.current;
    if ((!content && imgs.length === 0 && docs.length === 0) || sending || stream.creatingSession) return false;
    if (imgs.length > 0 && !visionEnabled) {
      handleVisionDisabledPaste();
      return false;
    }
    setSendError(null);
    setImageNotice(null);
    setDocumentNotice(null);
    setDraft('');
    setPendingImages([]);
    setPendingDocuments([]);
    const targetSessionId = activeSessionIdRef.current;
    const handoffScope = targetSessionId
      ? null
      : (handoffScopeOverride ?? claimedHandoffScopeRef.current ?? draftHandoffScopeRef.current);
    try {
      await chatStreamStore.sendMessage({
        sessionId: targetSessionId,
        content,
        options: {
          model: selectedModel?.id || selectedModel?.name || undefined,
          thinkingLevel: activeThinkingLevel,
          sopMode: !builderActive,
          pluginBuilderMode: builderActive,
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
          ...(!targetSessionId && draftApprovalPolicy
            ? { approvalPolicy: draftApprovalPolicy }
            : {}),
        },
        onSessionCreated: (created) => {
          hasAutoSelectedRef.current = true;
          if (handoffScope) draftHandoffScopeRef.current = null;
          setCurrentSessionId(created.id);
          setDetail(created);
          setSessions((prev) => [created, ...prev.filter((item) => item.id !== created.id)]);
          // t-990：这次发送是 handoff 触发的自动发送时，补记 handoffId→sessionId 映射供徽标聚焦。
          if (claimedHandoffIdRef.current) {
            recordPluginChatHandoffSession(claimedHandoffIdRef.current, created.id);
          }
        },
      });
    } catch (err) {
      setDraft(content);
      if (imgs.length > 0) setPendingImages(imgs);
      if (docs.length > 0) setPendingDocuments(docs);
      setSendError(describeError(err));
    }
  };
  sendMessageRef.current = sendMessage;

  // 被打断回合的「继续生成」：store 先尝试接回仍在跑的原回合，确认没有回合才以原提问重发。
  const resumeStoppedTurn = () => {
    const targetSessionId = activeSessionIdRef.current;
    if (!targetSessionId || !qcResume || sending || stream.creatingSession) return;
    void chatStreamStore.resumeStoppedTurn({
      sessionId: targetSessionId,
      content: qcResume.content,
      options: {
        model: selectedModel?.id || selectedModel?.name || undefined,
        thinkingLevel: activeThinkingLevel,
        sopMode: !builderActive,
        pluginBuilderMode: builderActive,
        layer: chatLayer,
        projectId: layerProjectId ?? undefined,
        currentProjectId: layerProjectId ?? '',
        ...(canUseNodes
          ? {
              executionTarget: selectedNodeIdRef.current
                ? { mode: 'node', nodeId: selectedNodeIdRef.current }
                : null,
            }
          : {}),
      },
    });
  };

  const reissueApproval = (requestId: string) => {
    const targetSessionId = activeSessionIdRef.current;
    if (!targetSessionId || resolvingApprovalId || reissuingApprovalId) return;
    setSendError(null);
    void chatStreamStore.reissueApproval({ sessionId: targetSessionId, requestId });
  };

  const resolveApproval = async (requestId: string, decision: 'allow' | 'deny') => {
    const targetSessionId = activeSessionIdRef.current;
    if (!targetSessionId || resolvingApprovalId) return;
    setSendError(null);
    const targetMessage =
      rawMessages.find((item) => item.toolCalls?.some((call) => call.approvalId === requestId)) ?? null;
    await chatStreamStore.resumeApproval({
      sessionId: targetSessionId,
      requestId,
      decision,
      targetMessage,
    });
  };

  const handleCopyMessage = async (msg: ChatMessage) => {
    const ok = await copyText(msg.content);
    if (ok) {
      setCopiedMsgId(msg.id);
      window.setTimeout(() => {
        setCopiedMsgId((curr) => (curr === msg.id ? null : curr));
      }, 1600);
    }
  };

  const runPromptAction = async (fn: () => Promise<void>) => {
    setPromptBusy(true);
    try {
      await fn();
    } finally {
      setPromptBusy(false);
    }
  };

  // 注意：这里在「抽屉不可见就返回」的早退之后，不能再调用任何 Hook（否则抽屉打开那一次渲染会比上一次多出
  // Hook，整页白屏）。只用 ref 与稳定的 setter，写成普通函数即可。
  /** 把所选提示词记到抽屉当前所在的会话上，并用返回的详情同步本地（详情与列表摘要一起更新，同重命名的做法）。 */
  const pinActiveSessionPrompt = async (promptId: string) => {
    const sessionId = activeSessionIdRef.current;
    if (!sessionId) return;
    const next = await chatApi.updateSessionPrompt(sessionId, promptId);
    setSessions((prev) =>
      prev.map((item) => (item.id === next.id ? { ...item, promptId: next.promptId } : item)),
    );
    if (next.id === activeSessionIdRef.current) setDetail(next);
  };

  const handleSelectPrompt = (prompt: ChatPrompt) =>
    runPromptAction(async () => {
      // WHTEST-1241：与完整对话页同一套判定与落地（applyPromptSelection）——用户专题会话只把所选记在
      // 抽屉当前所在的会话上，服务端的回合与上下文面板按会话取值，不动全局生效项；主会话 / 系统执行
      // 会话沿用全局口径。
      await applyPromptSelection(prompt.id, {
        sessionId: activeSessionId,
        session: promptSession,
        pinSessionPrompt: pinActiveSessionPrompt,
        selectGlobalPrompt: async (promptId) => promptsState.apply(await chatApi.selectPrompt(promptId)),
      });
    });

  const handleCreatePrompt = (nextDraft: PromptDraft) =>
    runPromptAction(async () => {
      await chatApi.createPrompt(nextDraft);
      promptsState.reload();
    });

  const handleUpdatePrompt = (id: string, nextDraft: PromptDraft) =>
    runPromptAction(async () => {
      await chatApi.updatePrompt(id, nextDraft);
      promptsState.reload();
    });

  const handleResetMainPrompt = () =>
    runPromptAction(async () => {
      await chatApi.resetMainPrompt();
      promptsState.reload();
    });

  const handleDuplicatePrompt = (prompt: ChatPrompt) =>
    runPromptAction(async () => {
      await chatApi.duplicatePrompt(prompt.id);
      promptsState.reload();
    });

  const handleDeletePrompt = (prompt: ChatPrompt) =>
    runPromptAction(async () => {
      await chatApi.deletePrompt(prompt.id);
      promptsState.reload();
    });

  const activeSessionSummary = detail ?? sessions.find((s) => s.id === activeSessionId) ?? null;
  const viewingMainSession = Boolean(
    activeSessionSummary && isMainSession(activeSessionSummary) && !builderActive,
  );
  const displayPromptName = viewingMainSession
    ? localizeMainPromptName(promptsState.data?.mainPrompt?.name, language)
    : activePrompt?.name;

  return (
    <>
      {ctrl.panelOpen ? (
        <div
          className="qc-drawer-backdrop"
          aria-hidden="true"
          onClick={() => ctrl.setPanelOpen(false)}
        />
      ) : null}

      {ctrl.panelOpen ? (
        <section
          className={`qc-popover${entering ? ' qc-popover--enter' : ''}${
            resizing ? ' qc-popover--resizing' : ''
          }`}
          style={{ '--qc-drawer-w': `${drawerWidth}px` } as React.CSSProperties}
          role="dialog"
          aria-modal="true"
          aria-label={t.title}
          onAnimationEnd={(event) => {
            if (event.animationName === 'qc-drawer-in') setEntering(false);
          }}
        >
          <div
            ref={layout.resizerRef}
            className="qc-drawer-resizer"
            role="separator"
            aria-orientation="vertical"
            tabIndex={0}
            aria-label={t.resizeAria}
            title={t.resizeAria}
            aria-valuemin={DRAWER_MIN_WIDTH}
            aria-valuemax={drawerWidthLimit}
            aria-valuenow={drawerWidth}
            onPointerDown={layout.onResizePointerDown}
            onPointerMove={layout.onResizePointerMove}
            onPointerUp={layout.onResizePointerEnd}
            onPointerCancel={layout.onResizePointerEnd}
            onDoubleClick={layout.resetDrawerWidth}
            onKeyDown={layout.onResizeKeyDown}
          />

          <header className="qc-popover-head">
            <QuickChatAvatarArt
              avatar={ctrl.config?.mode === 'topbar' ? topbarAvatarOf(selectedAvatar) : selectedAvatar}
              size="sm"
            />
            <button
              className={`btn btn-icon btn-sm btn-ghost${sidebarOpen ? ' is-active' : ''}`}
              type="button"
              aria-controls="qc-session-sidebar"
              aria-expanded={sidebarOpen}
              aria-label={sidebarOpen ? t.toggleSidebarClose : t.toggleSidebarOpen}
              title={sidebarOpen ? t.toggleSidebarClose : t.toggleSidebarOpen}
              onClick={() => {
                setSidebarOpen((prev) => !prev);
              }}
            >
              <SidebarToggleIcon />
            </button>
            <div className="qc-popover-title">
              <strong className="ellipsis-title ellipsis-title--sm" title={currentTitle}>{currentTitle}</strong>
              {!builderActive && qcSessionStarted ? (
                <ChatPromptTrigger
                  label={displayPromptName || t.promptDefault}
                  title={displayPromptName || t.promptDefault}
                  ariaLabel={displayPromptName || t.promptDefault}
                  icon={<Astroid />}
                  onClick={() => setPromptsOpen(true)}
                />
              ) : null}
            </div>
            <div className="qc-popover-actions">
              <ChatSubagentHeaderControl
                sessionId={activeSessionId}
                sending={sending}
                language={language}
              />
              <button
                className="btn btn-icon btn-sm btn-ghost"
                type="button"
                aria-label={t.newChat}
                title={t.newChat}
                onClick={startNewSession}
              >
                <ChatPlusIcon />
              </button>
              <button
                className="btn btn-icon btn-sm btn-ghost"
                type="button"
                aria-label={t.refreshMessages}
                title={t.refreshMessages}
                disabled={!activeSessionId || detailLoading}
                onClick={() => {
                  if (activeSessionId) void loadSessionDetail(activeSessionId);
                }}
              >
                <ChatRefreshIcon />
              </button>
              <button
                className={`btn btn-icon btn-sm btn-ghost${contextOpen ? ' is-active' : ''}`}
                type="button"
                aria-controls="qc-context-pane"
                aria-pressed={contextOpen}
                aria-label={contextOpen ? t.contextPanelClose : t.contextPanelOpen}
                title={contextOpen ? t.contextPanelClose : t.contextPanelOpen}
                onClick={() => {
                  setContextOpen((prev) => !prev);
                }}
              >
                <ChatLayersIcon />
              </button>
              <button
                className="btn btn-icon btn-sm btn-ghost"
                type="button"
                aria-label={t.close}
                title={t.close}
                onClick={() => ctrl.setPanelOpen(false)}
              >
                ×
              </button>
            </div>
          </header>

          <div className="qc-workspace">
            {sidebarOpen ? (
              <QuickChatSessionSidebar
                t={t}
                language={language}
                nowMs={nowMs}
                keyword={keyword}
                onKeywordChange={setKeyword}
                sessionsLoading={sessionsLoading}
                sessionsCount={sessions.length}
                sessionsError={sessionsError}
                sessions={filteredSessions}
                sessionView={sessionView}
                onSessionViewChange={changeSessionView}
                activeSessionId={activeSessionId}
                confirmDeleteId={confirmDeleteId}
                onCloseSidebar={() => setSidebarOpen(false)}
                onRetry={() => void refreshSessions()}
                onSelectSession={selectSession}
                onConfirmDeleteChange={setConfirmDeleteId}
                onDeleteSession={(id) => void deleteSession(id)}
                onRenameSession={(session) => {
                  setConfirmDeleteId(null);
                  setRenameTarget(session);
                }}
              />
            ) : null}

            <div className="qc-chat-col">
              <QuickChatMessageList
                scrollRef={scrollRef}
                scrollHandlers={mergedScrollHandlers}
                releaseSticky={releaseSticky}
                activeSessionId={activeSessionId}
                detail={activeDetail}
                detailError={detailError}
                sendError={sendError}
                detailLoading={detailLoading}
                hasMore={hasMoreOlder}
                loadingOlder={loadingOlder}
                olderError={olderError}
                totalMessages={activeDetail?.totalMessages ?? activeDetail?.messages.length ?? 0}
                renderedMessages={renderedMessages}
                visiblePendingUser={visiblePendingUser}
                hasStreamOutput={streamHasOutput}
                streamingMessage={streamingMessage ?? null}
                sending={sending}
                language={language}
                t={t}
                pluginBuilderMode={builderActive}
                resolveSopName={resolveSopName}
                resolvingApprovalId={resolvingApprovalId ?? null}
                reissuingApprovalId={reissuingApprovalId ?? null}
                copiedMsgId={copiedMsgId}
                locallyExpiredIds={locallyExpiredIds}
                onRetryDetail={(id) => void loadSessionDetail(id)}
                onLoadOlder={() => void loadOlderMessages()}
                onLoadUntilMessage={loadUntilMessage}
                onStarter={(text) => void sendMessage(text)}
                onResolveApproval={
                  canDecideInChat
                    ? (reqId, decision) => void resolveApproval(reqId, decision)
                    : undefined
                }
                onReissueApproval={canDecideInChat ? reissueApproval : undefined}
                onApprovalExpired={markApprovalExpired}
                onCopyMessage={(msg) => void handleCopyMessage(msg)}
                resumeMessageId={qcResume?.messageId ?? null}
                onResumeStopped={qcResume ? resumeStoppedTurn : undefined}
              />

              <QuickChatComposer
                sessionId={activeSessionId}
                sessionSwitchSeq={sessionSwitchSeq}
                creatingSession={stream.creatingSession}
                inputRef={inputRef}
                language={language}
                t={t}
                drawerWidth={drawerWidth}
                draft={draft}
                onDraftChange={setDraft}
                pendingImages={pendingImages}
                pendingDocuments={pendingDocuments}
                effectiveImageNotice={effectiveImageNotice}
                documentNotice={documentNotice}
                documentsBusy={documentsBusy}
                visionEnabled={visionEnabled}
                sending={sending}
                canSendMessage={canSendMessage}
                canPluginBuilder={canPluginBuilder}
                builderActive={builderActive}
                onToggleBuilder={(next) => {
                  setPluginBuilderMode(next);
                }}
                onlineNodes={canUseNodes ? onlineNodes : []}
                selectedNodeId={canUseNodes ? selectedNodeId : ''}
                onNodeIdChange={applySelectedNodeId}
                approvalPolicy={
                  activeSessionId
                    ? (detail?.approvalPolicy ?? activeSession?.approvalPolicy ?? '')
                    : draftApprovalPolicy
                }
                defaultApprovalPolicy={
                  detail?.defaultApprovalPolicy ??
                  activeSession?.defaultApprovalPolicy ??
                  sessions[0]?.defaultApprovalPolicy ??
                  '写操作需审批'
                }
                onApprovalPolicyChange={(nextPolicy) => {
                  const sid = activeSessionIdRef.current;
                  if (!sid) {
                    setDraftApprovalPolicy(nextPolicy);
                    return;
                  }
                  const prevPolicy = detail?.approvalPolicy ?? activeSession?.approvalPolicy ?? '';
                  const patchLocal = (policy: string) => {
                    setDetail((prev) =>
                      prev && prev.id === sid
                        ? {
                            ...prev,
                            approvalPolicy: policy || undefined,
                            effectiveApprovalPolicy: policy || prev.defaultApprovalPolicy || '写操作需审批',
                          }
                        : prev,
                    );
                    setSessions((prev) =>
                      prev.map((item) =>
                        item.id === sid
                          ? {
                              ...item,
                              approvalPolicy: policy || undefined,
                              effectiveApprovalPolicy: policy || item.defaultApprovalPolicy || '写操作需审批',
                            }
                          : item,
                      ),
                    );
                  };
                  patchLocal(nextPolicy);
                  void chatApi.updateSessionApprovalPolicy(sid, nextPolicy).then(
                    (updated) => {
                      if (activeSessionIdRef.current === sid) {
                        setDetail((prev) => (prev && prev.id === sid ? { ...prev, ...updated } : prev));
                      }
                      setSessions((prev) =>
                        prev.map((item) => (item.id === sid ? { ...item, ...updated } : item)),
                      );
                    },
                    (err) => {
                      patchLocal(prevPolicy);
                      setSendError(describeError(err));
                    },
                  );
                }}
                promptName={displayPromptName}
                projectName={layerProject?.name ?? activeSession?.projectName ?? undefined}
                sessionStarted={qcSessionStarted}
                onOpenPrompts={() => setPromptsOpen(true)}
                models={models}
                selectedModelId={selectedModelId}
                onModelChange={(modelId) => {
                  selectModel(modelId);
                  setImageNotice(null);
                }}
                thinkingOptions={thinkingOptions}
                activeThinkingLevel={activeThinkingLevel}
                onThinkingLevelChange={setThinkingLevel}
                configLabels={configLabels}
                onAddImages={(files) => void handleAddImages(files)}
                onRemoveImage={handleRemoveImage}
                onAddDocuments={(files) => void handleAddDocuments(files)}
                onRemoveDocument={handleRemoveDocument}
                onVisionDisabledPaste={handleVisionDisabledPaste}
                onSend={() => void sendMessage()}
                onAutoSend={(text) => sendMessage(text)}
                onStop={stopSending}
                context={mergeLiveUsageIntoContext(qcContext, stream.liveUsage)}
              />
            </div>

            {/* 上下文面板是工作区覆盖层：会话历史列表保持展开但随底层内容一起置灰 */}
            {contextOpen ? (
              <QuickChatContextPane
                onClose={() => setContextOpen(false)}
                sessionId={activeSessionId}
                model={selectedModelId}
                layer={chatLayer}
                projectId={layerProjectId}
                busy={sending}
                activePrompt={activePrompt}
                applyPrompts={promptsState.apply}
                reloadPrompts={promptsState.reload}
                onOpenPrompts={() => setPromptsOpen(true)}
                push={push}
                onSessionsChanged={() => void refreshSessions()}
                onActiveSessionDetail={setDetail}
                onMainSessionRead={markQuickChatMainRead}
              />
            ) : null}
          </div>
        </section>
      ) : null}

      {promptsOpen && ctrl.panelOpen ? (
        <PromptDrawer
          prompts={promptsState.data}
          loading={promptsState.loading}
          error={promptsState.error}
          busy={promptBusy}
          isMainSessionActive={viewingMainSession}
          activePromptId={sessionPromptId}
          canCreate={caps.canCreatePrompt}
          canEdit={caps.canEditPrompt}
          canDelete={caps.canDeletePrompt}
          onClose={() => setPromptsOpen(false)}
          onReload={promptsState.reload}
          onSelect={handleSelectPrompt}
          onCreate={handleCreatePrompt}
          onUpdate={handleUpdatePrompt}
          onResetMainPrompt={handleResetMainPrompt}
          onDuplicate={handleDuplicatePrompt}
          onDelete={handleDeletePrompt}
        />
      ) : null}

      {renameTarget ? (
        <RenameSessionDialog
          session={renameTarget}
          onClose={() => setRenameTarget(null)}
          onSubmit={async (title) => {
            const target = renameTarget;
            await chatApi.renameSession(target.id, title);
            void refreshSessions();
            if (detailRef.current?.id === target.id) {
              setDetailState((prev) => (prev && prev.id === target.id ? { ...prev, title } : prev));
            }
            push(t.sessionRenamed, 'success');
          }}
        />
      ) : null}

      <ToastHost items={toasts} onDismiss={dismiss} />

      {mode === 'floating' ? (
        <div className="sr-only" aria-live="polite" aria-atomic="true">
          {layout.fabAnnouncement}
        </div>
      ) : null}

      {mode === 'floating' && !ctrl.panelOpen ? (
        <button
          ref={layout.fabRef}
          className={layout.fabDragging ? 'qc-floating-fab qc-floating-fab--dragging' : 'qc-floating-fab'}
          style={{ right: `${layout.fabOffset.right}px`, bottom: `${layout.fabOffset.bottom}px` }}
          type="button"
          data-onboarding="quickchat-floating-entry"
          draggable={false}
          title={floatingUnread > 0 ? `${t.fabTitle} · ${t.unreadAria(floatingUnread)}` : t.fabTitle}
          aria-label={floatingUnread > 0 ? `${t.fabAriaLabel} (${t.unreadAria(floatingUnread)})` : t.fabAriaLabel}
          aria-expanded={ctrl.panelOpen}
          onPointerDown={layout.onFabPointerDown}
          onPointerMove={layout.onFabPointerMove}
          onPointerUp={layout.onFabPointerEnd}
          onPointerCancel={layout.onFabPointerEnd}
          onLostPointerCapture={() => layout.endFabDrag()}
          onKeyDown={layout.onFabKeyDown}
          onClick={layout.onFabClick}
        >
          <QuickChatEntryChip avatar={selectedAvatar} size="md" />
          {floatingBadgeText ? (
            <span className="qc-unread-badge" aria-hidden="true">
              {floatingBadgeText}
            </span>
          ) : null}
        </button>
      ) : null}
    </>
  );
}
