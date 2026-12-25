/**
 * 左栏：会话列表（搜索、视图设置、新建、重命名、删除）与当前对话的 Token 用量。
 * 搜索与列表来自 GET /api/v1/chat/sessions（keyword 由服务端过滤）。
 * 主会话始终置顶，不参与分组 / 排序 / 筛选；其余会话按视图偏好（分组方式 / 排序方式 / 筛选 / 项目）推导。
 * 视图偏好的接线（useSessionViewPreference）与设置浮层（SessionViewPopover）同时给快捷对话抽屉的会话列表复用：
 * 两处读写的都是 ChatPage.sessionViewStore 里按账号记的同一份偏好。
 */
import React, { useCallback, useEffect, useId, useLayoutEffect, useRef, useState, useSyncExternalStore } from 'react';
import { Search } from 'lucide-react';
import { createPortal } from 'react-dom';
import { AppDialog } from '../../host/AppDialog';
import { AppCheckMark } from '../../components';
import { useTheme, type Language } from '../../host/ThemeProvider';
import { formatCompactCount } from '../../lib/format';
import { formatChatSessionTime } from './chatTime';
import {
  canDeleteSession,
  formatSessionDisplayTitle,
  partitionMainSession,
} from './chatMainSession';
import type { ChatSessionDetail, ChatSessionSummary } from './ChatPage.types';
import {
  buildChatSessionGroups,
  clearSearchSessionGroupCollapse,
  collectSessionProjectOptions,
  createSessionGroupCollapseState,
  mergeChatProjectFilterOptions,
  formatWakeupTriggerLabel,
  isSessionGroupOpen,
  isSystemSession,
  resolveSessionProjectTag,
  setSessionGroupOpen,
  type SessionFilter,
  type SessionGroupBy,
  type SessionSortBy,
  type SessionViewPreference,
} from './ChatPage.sessionGroups';
import { sessionViewStore } from './ChatPage.sessionViewStore';
import { useSendingSessionIds } from './ChatStreamStore';
import { useChatSessionUnreads } from './chatEventStream';
import { formatUnreadBadge } from './chatLiveEvents';
import { computeAnchoredPopoverPosition } from './chatContextRing';
import { useActiveProjectFilterNames } from './chatProjectFilterOptions';
import { describeError } from './ChatPage.api';
import {
  ChatBackIcon,
  ChatPencilIcon,
  ChatPlusIcon,
  ChatSearchIcon,
  ChatSlidersIcon,
  ChatSparkIcon,
  ChatTrashIcon,
} from './ChatPage.icons';
import { Input, Select } from 'antd';

export interface ChatSidebarProps {
  sessions: ChatSessionDetail[];
  /** 主会话当前活跃/最新小点的实时标题（用于在发送或切换后无延迟更新置顶主会话卡片）。 */
  mainLiveTitle?: string | null;
  /** 当前会话已累计的真实 token（后端 stats.tokens，无数据时为 "0"）。 */
  tokenCount?: string;
  /** 当前会话已累计的精确 token 数（后端 stats.tokenTotal），优先用于自动进位与 hover 完整值展示。 */
  tokenTotal?: number;
  activeId: string | null;
  loading: boolean;
  error: string | null;
  keyword: string;
  creating: boolean;
  /** 会话视图偏好（分组 / 排序 / 筛选 / 项目），由页面持有并持久化。 */
  sessionView: SessionViewPreference;
  onSessionViewChange: (next: SessionViewPreference) => void;
  onKeywordChange: (value: string) => void;
  onSelect: (id: string) => void;
  onCreate: () => void;
  /** 返回进入完整对话前的页面。 */
  onBack?: () => void;
  onReload: () => void;
  onRename: (session: ChatSessionSummary) => void;
  onDelete: (session: ChatSessionSummary) => void;
}

export function ChatSidebar({
  sessions,
  mainLiveTitle,
  tokenCount,
  tokenTotal,
  activeId,
  loading,
  error,
  keyword,
  creating,
  sessionView,
  onSessionViewChange,
  onKeywordChange,
  onSelect,
  onCreate,
  onBack,
  onReload,
  onRename,
  onDelete,
}: ChatSidebarProps) {
  const { language } = useTheme();
  const isEn = language === 'en';
  const backLabel = isEn ? 'Back' : '返回';
  const backAria = isEn ? 'Back to previous page' : '返回进入对话前的页面';
  const newChatLabel = isEn ? (creating ? 'Creating…' : 'New chat') : creating ? '新建中…' : '新对话';
  const [nowMs, setNowMs] = useState(() => Date.now());
  const isSearching = keyword.trim().length > 0;
  const [collapseState, setCollapseState] = useState(createSessionGroupCollapseState);
  const sendingSessionIds = useSendingSessionIds();
  const sessionUnreads = useChatSessionUnreads();

  const onReloadRef = useRef(onReload);
  onReloadRef.current = onReload;
  useEffect(() => {
    const timer = window.setInterval(() => {
      setNowMs(Date.now());
      // 服务端仍有回合在跑的会话（系统执行 / 其它标签页发起），蓝点靠列表快照的 turnInProgress：
      // 页面开着不动时没有任何事件催刷新，借这个既有 30s 心跳顺带补刷一次（后台标签页不刷）。
      if (document.visibilityState === 'visible') onReloadRef.current();
    }, 30_000);
    return () => window.clearInterval(timer);
  }, []);

  useEffect(() => {
    setCollapseState((prev) => clearSearchSessionGroupCollapse(prev));
  }, [keyword]);

  const { mainSession, topicSessions } = partitionMainSession(sessions);
  const groups = buildChatSessionGroups(topicSessions, sessionView, language, nowMs);
  const viewNarrowed = isSearching || sessionView.filter !== 'all' || sessionView.projectFilter !== '';
  const empty =
    !loading && !error && !mainSession && topicSessions.length === 0 && !viewNarrowed;
  const noMatch = !loading && !error && groups.length === 0 && viewNarrowed;
  const showSkeleton = loading && sessions.length === 0;
  // 视图工具条跟着列表内容走：骨架 / 报错 / 真的一笔会话都没有时不出现；搜索无结果与筛选收窄时照常显示，方便改回筛选。
  const showViewbar = !error && !showSkeleton && !empty;
  // 「项目」筛选的选项 = 当前已加载会话派生的项目 ∪ 进行中的真实项目（与顶栏项目切换器同源，t-913）：
  // 新建项目还没有会话也能出现在筛选里；正在筛选的项目即使暂时没有匹配也留在选项里。
  const { projectNames: activeProjectNames, refreshProjectNames } = useActiveProjectFilterNames();
  const projectOptions = mergeChatProjectFilterOptions(
    collectSessionProjectOptions(topicSessions, language, sessionView.projectFilter),
    activeProjectNames,
    language,
  );
  const safeTokenTotal =
    typeof tokenTotal === 'number' && Number.isFinite(tokenTotal) ? Math.max(0, Math.round(tokenTotal)) : null;
  const usageLabel = safeTokenTotal !== null ? formatCompactCount(safeTokenTotal) : tokenCount || '0';
  const usageTitle =
    safeTokenTotal !== null && safeTokenTotal >= 1000 ? `${safeTokenTotal.toLocaleString()} tokens` : undefined;
  const searchPlaceholder = isEn ? 'Search conversations' : '搜索会话';
  const mainBadgeLabel = isEn ? 'Main' : '主会话';
  const renameLabel = isEn ? 'Rename' : '重命名';
  const deleteLabel = isEn ? 'Delete' : '删除';

  const renderTopicRow = (session: ChatSessionDetail) => {
    const active = session.id === activeId;
    // WHTEST-2154：后台任务回合（如 AI 生成用例）不经本页流注册表，服务端快照的
    // turnInProgress 同样代表「进行中」，蓝点两路都认。
    const isLive = sendingSessionIds.has(session.id) || Boolean(session.turnInProgress);
    const system = isSystemSession(session);
    const timeInfo = formatChatSessionTime(session, language, nowMs);
    // 实时事件先于列表刷新到达：会话级未读有记录就用它，否则用服务端摘要的 unreadCount。
    const liveUnread = sessionUnreads.get(session.id);
    const unread = Math.max(0, liveUnread ?? (typeof session.unreadCount === 'number' ? session.unreadCount : 0));
    const badgeText = formatUnreadBadge(unread);
    const displayTitle = system
      ? session.title.trim() || (session.wakeupName ?? '').trim() || (isEn ? 'System run' : '系统执行')
      : session.title;
    // 副标题：系统会话「触发类型 · 时间」，普通会话「时间 · N 条」。
    const subParts = [system ? formatWakeupTriggerLabel(session.triggerType, language) : '', timeInfo.label].filter(
      (part) => part.length > 0,
    );
    if (!system && session.messageCount) {
      subParts.push(isEn ? `${session.messageCount} msgs` : `${session.messageCount} 条`);
    }
    const subText = subParts.join(' · ');
    // 项目标识：名称快照放在副标题行首；按项目分组时组头已有项目名，行内不重复。
    const projectTag = resolveSessionProjectTag(session, sessionView.groupBy);
    return (
      <div className={`chat-session-row${active ? ' active' : ''}`} key={session.id}>
        <button
          className="session-item"
          type="button"
          aria-current={active ? 'true' : undefined}
          title={displayTitle}
          onClick={() => onSelect(session.id)}
        >
          <span className="session-copy">
            <span className="session-title">
              {isLive ? (
                <span
                  className="chat-session-live-dot"
                  aria-label={isEn ? 'Running' : '进行中'}
                  title={isEn ? 'Running' : '进行中'}
                />
              ) : null}
              {system ? <span className="chat-system-badge">{isEn ? 'System' : '系统'}</span> : null}
              <span className="session-title-text">{displayTitle}</span>
              {badgeText ? (
                <span
                  className="chat-unread-badge"
                  aria-label={isEn ? `${unread} unread` : `${unread} 条未读`}
                >
                  {badgeText}
                </span>
              ) : null}
            </span>
            <span className={`session-sub${projectTag ? ' session-sub--project' : ''}`} title={timeInfo.title}>
              {projectTag ? (
                <span className="chat-session-project" title={projectTag}>
                  {projectTag}
                </span>
              ) : null}
              <span className="session-sub-text">{subText}</span>
            </span>
          </span>
        </button>
        <span className="session-actions">
          <button
            className="btn btn-icon btn-sm btn-ghost"
            type="button"
            title={renameLabel}
            aria-label={`${renameLabel} ${displayTitle}`}
            onClick={() => onRename(session)}
          >
            <ChatPencilIcon />
          </button>
          {canDeleteSession(session) ? (
            <button
              className="btn btn-icon btn-sm btn-ghost chat-danger-icon"
              type="button"
              title={deleteLabel}
              aria-label={`${deleteLabel} ${displayTitle}`}
              onClick={() => onDelete(session)}
            >
              <ChatTrashIcon />
            </button>
          ) : null}
        </span>
      </div>
    );
  };

  return (
    <aside className="chat-side" aria-label={isEn ? 'Conversations' : '会话列表'}>
      <div className="chat-side-head">
        {onBack ? (
          <button
            className="btn btn-sm btn-ghost chat-back-btn"
            type="button"
            title={backAria}
            aria-label={backAria}
            onClick={onBack}
          >
            <ChatBackIcon />
            <span>{backLabel}</span>
          </button>
        ) : (
          <span className="chat-side-title">{isEn ? 'LLM Chat' : 'LLM 对话'}</span>
        )}
        <button className="btn btn-primary btn-sm" type="button" onClick={onCreate} disabled={creating}>
          <ChatPlusIcon />
          {newChatLabel}
        </button>
      </div>

      <div className="chat-search">
        <Input
          className="input"
          type="text"
          prefix={<Search size={15} style={{ color: 'var(--text-ph)' }} />}
          value={keyword}
          placeholder={searchPlaceholder}
          aria-label={searchPlaceholder}
          onChange={(event) => onKeywordChange(event.target.value)}
        />
      </div>

      <div className="chat-session-list" aria-busy={loading}>
        {showSkeleton ? (
          <div className="chat-side-skeleton" aria-hidden="true">
            {[0, 1, 2, 3].map((row) => (
              <div className="chat-side-skeleton-row" key={row}>
                <span className="chat-side-skeleton-copy session-skeleton-copy">
                  <span className="skeleton chat-side-skeleton-title" />
                  <span className="skeleton chat-side-skeleton-sub" />
                </span>
              </div>
            ))}
          </div>
        ) : null}

        {error ? (
          <div className="chat-side-error">
            <span>{error}</span>
            <button className="btn btn-sm" type="button" onClick={onReload}>
              {isEn ? 'Retry' : '重试'}
            </button>
          </div>
        ) : null}

        {empty ? (
          <div className="chat-side-empty">
            {isEn
              ? 'No conversations yet. Click "New chat" or send a message.'
              : '暂无会话，点击「新对话」或直接发送消息开始'}
          </div>
        ) : null}

        {noMatch ? (
          <div className="chat-side-empty chat-side-empty--no-match">
            <ChatSearchIcon />
            {isEn ? 'No matching conversations' : '没有匹配的会话'}
          </div>
        ) : null}

        {!error && mainSession ? (() => {
          const active = mainSession.id === activeId;
          // 与专题行同口径（WHTEST-2154）：服务端 turnInProgress 也算「进行中」。
          const isLive = sendingSessionIds.has(mainSession.id) || Boolean(mainSession.turnInProgress);
          const timeInfo = formatChatSessionTime(mainSession, language, nowMs);
          const displayTitle = formatSessionDisplayTitle(mainSession, language, mainLiveTitle);
          const unread = typeof mainSession.unreadCount === 'number' && mainSession.unreadCount > 0 ? mainSession.unreadCount : 0;
          const countText = mainSession.messageCount
            ? isEn
              ? `${mainSession.messageCount} msgs`
              : `${mainSession.messageCount} 条`
            : '';
          return (
            <div className="chat-main-session-slot">
              <div className={`chat-session-row chat-session-row--main${active ? ' active' : ''}`}>
                <button
                  className="session-item"
                  type="button"
                  aria-current={active ? 'true' : undefined}
                  title={displayTitle}
                  onClick={() => onSelect(mainSession.id)}
                >
                  <span className="session-copy">
                    <span className="session-title">
                      {isLive ? (
                        <span
                          className="chat-session-live-dot"
                          aria-label={isEn ? 'Running' : '进行中'}
                          title={isEn ? 'Running' : '进行中'}
                        />
                      ) : (
                        <span
                          className="chat-main-icon"
                          title={mainBadgeLabel}
                          aria-hidden="true"
                        >
                          <ChatSparkIcon />
                        </span>
                      )}
                      <span className="session-title-text">{displayTitle}</span>
                      {unread > 0 ? (
                        <span
                          className="chat-unread-badge"
                          aria-label={isEn ? `${unread} unread` : `${unread} 条未读`}
                        >
                          {unread > 99 ? '99+' : unread}
                        </span>
                      ) : null}
                    </span>
                    <span className="session-sub" title={timeInfo.title}>
                      {timeInfo.label}
                      {countText ? `${timeInfo.label ? ' · ' : ''}${countText}` : ''}
                    </span>
                  </span>
                </button>
                <span className="session-actions">
                  <button
                    className="btn btn-icon btn-sm btn-ghost"
                    type="button"
                    title={renameLabel}
                    aria-label={`${renameLabel} ${displayTitle}`}
                    onClick={() => onRename(mainSession)}
                  >
                    <ChatPencilIcon />
                  </button>
                </span>
              </div>
            </div>
          );
        })() : null}

        {showViewbar ? (
          <div className="chat-side-viewbar">
            <SessionProjectSelect
              preference={sessionView}
              onChange={onSessionViewChange}
              projectOptions={projectOptions}
              onOpenProjectOptions={refreshProjectNames}
            />
            <span className="chat-side-viewbar-actions">
              <SessionViewPopover
                preference={sessionView}
                onChange={onSessionViewChange}
              />
            </span>
          </div>
        ) : null}

        {!error
          ? groups.map((group) => {
              // 折叠状态按「分组方式:组键」记忆：切换分组方式时各组互不串键。
              const groupKey = `${sessionView.groupBy}:${group.key}`;
              const items = <div className="chat-session-group-items session-group-items">{group.items.map(renderTopicRow)}</div>;
              if (group.implicit) {
                return (
                  <div className="chat-session-group session-group chat-session-group--implicit" key={groupKey}>
                    {items}
                  </div>
                );
              }
              const isOpen = isSessionGroupOpen(groupKey, collapseState, isSearching, group.defaultCollapsed);
              return (
                <details
                  className="chat-session-group session-group"
                  key={groupKey}
                  data-group-key={group.key}
                  open={isOpen}
                  onToggle={(event) => {
                    const nextOpen = event.currentTarget.open;
                    if (nextOpen !== isOpen) {
                      setCollapseState((prev) =>
                        setSessionGroupOpen(prev, groupKey, nextOpen, isSearching, group.defaultCollapsed),
                      );
                    }
                  }}
                >
                  <summary
                    className="chat-session-group-label session-group-label"
                    onClick={(event) => {
                      event.preventDefault();
                      setCollapseState((prev) =>
                        setSessionGroupOpen(prev, groupKey, !isOpen, isSearching, group.defaultCollapsed),
                      );
                    }}
                  >
                    <span className="chat-session-group-text session-group-text">{group.label}</span>
                    <span className="chat-session-group-count session-group-count">{group.items.length}</span>
                  </summary>
                  {items}
                </details>
              );
            })
          : null}
      </div>

      <div className="chat-usage" aria-live="polite">
        <div className="chat-usage-head">
          <span>{isEn ? 'Session tokens' : '本次对话 Token'}</span>
          <span title={usageTitle}>{usageLabel}</span>
        </div>
      </div>
    </aside>
  );
}

/* ------------------------------------------------------------------ */
/* 会话视图偏好的接线：完整对话页左栏与快捷对话抽屉共用同一份            */
/* ------------------------------------------------------------------ */

/**
 * 当前账号的会话视图偏好与修改入口：读的是共享 store（ChatPage.sessionViewStore，按账号键分桶、快照引用稳定），
 * 同一标签页里完整页与抽屉任一处改动，另一处当帧跟上。账号 id 变化即换键：读的是新账号的偏好，
 * 改的也只写新账号的键（平台层页面不随账号重挂，就地切换）。
 */
export function useSessionViewPreference(
  userId: string | null | undefined,
): [SessionViewPreference, (next: SessionViewPreference) => void] {
  const subscribe = useCallback(
    (listener: () => void) => sessionViewStore.subscribe(userId, listener),
    [userId],
  );
  const getSnapshot = useCallback(() => sessionViewStore.getSnapshot(userId), [userId]);
  const preference = useSyncExternalStore(subscribe, getSnapshot);
  const changePreference = useCallback(
    (next: SessionViewPreference) => sessionViewStore.setPreference(userId, next),
    [userId],
  );
  return [preference, changePreference];
}

/* ------------------------------------------------------------------ */
/* 项目筛选：主会话卡下方工具条左侧的显式「项目」选择器（两处左栏共用）  */
/* ------------------------------------------------------------------ */

const SESSION_PROJECT_FILTER_COPY: Record<Language, { label: string; all: string }> = {
  zh: { label: '项目', all: '全部项目' },
  en: { label: 'Project', all: 'All projects' },
};

export function SessionProjectSelect({
  preference,
  onChange,
  projectOptions,
  onOpenProjectOptions,
}: {
  preference: SessionViewPreference;
  onChange: (next: SessionViewPreference) => void;
  projectOptions: readonly string[];
  onOpenProjectOptions?: () => void;
}) {
  const { language } = useTheme();
  const copy = SESSION_PROJECT_FILTER_COPY[language];
  const activeProject = preference.projectFilter.trim();
  const options = [
    { value: '', label: copy.all },
    ...projectOptions.map((name) => ({ value: name, label: name })),
  ];
  return (
    <span className="chat-project-filter">
      <Select<string>
        className="chat-project-filter-select"
        classNames={{ popup: { root: 'chat-project-dropdown' } }}
        aria-label={copy.label}
        variant="borderless"
        value={activeProject}
        options={options}
        popupMatchSelectWidth={false}
        optionRender={(option) => {
          const selected = String(option.value ?? '') === activeProject;
          return (
            <span className="chat-project-option">
              <span className="chat-project-option-label">{option.label}</span>
              {selected ? <AppCheckMark className="chat-project-option-check" /> : null}
            </span>
          );
        }}
        onChange={(value) => onChange({ ...preference, projectFilter: value })}
        onOpenChange={(open) => {
          if (open) onOpenProjectOptions?.();
        }}
      />
    </span>
  );
}

/* ------------------------------------------------------------------ */
/* 会话视图设置浮层：分组方式 / 排序方式 / 筛选会话 / 项目 四段单选      */
/* ------------------------------------------------------------------ */

interface ViewOption<T extends string> {
  value: T;
  label: Record<Language, string>;
  /** 文案可能被截断的选项（项目名）给出完整文案，悬停可见。 */
  title?: string;
}

const GROUP_BY_OPTIONS: readonly ViewOption<SessionGroupBy>[] = [
  { value: 'time', label: { zh: '按时间', en: 'By time' } },
  { value: 'project', label: { zh: '按项目', en: 'By project' } },
  { value: 'origin', label: { zh: '按触发方式', en: 'By trigger' } },
  { value: 'none', label: { zh: '不分组', en: 'No grouping' } },
];

const SORT_BY_OPTIONS: readonly ViewOption<SessionSortBy>[] = [
  { value: 'updated', label: { zh: '最近更新', en: 'Recently updated' } },
  { value: 'created', label: { zh: '最近创建', en: 'Recently created' } },
];

const FILTER_OPTIONS: readonly ViewOption<SessionFilter>[] = [
  { value: 'all', label: { zh: '全部', en: 'All' } },
  { value: 'user', label: { zh: '用户对话', en: 'User chats' } },
  { value: 'system', label: { zh: '系统执行', en: 'System runs' } },
];

interface SessionViewCopy {
  trigger: string;
  menuLabel: string;
  groupBy: string;
  sortBy: string;
  filter: string;
}

const SESSION_VIEW_COPY: Record<Language, SessionViewCopy> = {
  zh: {
    trigger: '会话视图设置', menuLabel: '会话视图',
    groupBy: '分组方式',
    sortBy: '排序方式',
    filter: '筛选会话',
  },
  en: {
    trigger: 'Conversation view', menuLabel: 'Conversation view',
    groupBy: 'Group by',
    sortBy: 'Sort by',
    filter: 'Filter',
  },
};

/**
 * 与 ChatConfigPopover 同一做法：portal 到 body 的 fixed 浮层（不被左栏裁剪），Esc / 面板外点击收起，
 * 打开后本帧测量定位并在视口变化时跟随；选项为原生单选（键盘方向键可直接切换）。
 * 触发器放在主会话卡下方的 .chat-side-viewbar 里（只管它下方分组列表的视图，所以不进标题行），
 * 浮层坐标按这个触发器的实时位置计算。
 * 完整对话页左栏与快捷对话抽屉的会话列表共用这一个浮层：图标、无障碍名称与中英文案只有这一份。
 * 项目筛选已移到工具条左侧的显式「项目」选择器（SessionProjectSelect），浮层里不再重复。
 */
export function SessionViewPopover({
  preference,
  onChange,
}: {
  preference: SessionViewPreference;
  onChange: (next: SessionViewPreference) => void;
}) {
  const { language } = useTheme();
  const copy = SESSION_VIEW_COPY[language];
  const uid = useId();
  const [open, setOpen] = useState(false);
  /** 未测量完成时为 null（首帧隐藏，避免跳动） */
  const [pos, setPos] = useState<{ top: number; left: number } | null>(null);
  const triggerRef = useRef<HTMLButtonElement>(null);
  const panelRef = useRef<HTMLDivElement>(null);

  const close = useCallback((restoreFocus: boolean) => {
    setOpen(false);
    setPos(null);
    if (restoreFocus) triggerRef.current?.focus();
  }, []);

  /* 浮层打开时 Esc 由浮层优先消费（捕获阶段且不再传播）：只收起浮层并回焦触发器，不交给外层——
     快捷对话抽屉自己监听 Esc 关抽屉，同一个浮层盖在抽屉里时不能被连带关掉（与 ChatConfigPopover 同一做法）。 */
  useEffect(() => {
    if (!open) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key !== 'Escape') return;
      event.preventDefault();
      event.stopPropagation();
      event.stopImmediatePropagation();
      close(true);
    };
    window.addEventListener('keydown', onKeyDown, true);
    return () => window.removeEventListener('keydown', onKeyDown, true);
  }, [open, close]);

  useEffect(() => {
    if (!open) return;
    const onPointerDown = (event: PointerEvent) => {
      const target = event.target instanceof Node ? event.target : null;
      if (!target) return;
      if (panelRef.current?.contains(target) || triggerRef.current?.contains(target)) return;
      close(false);
    };
    document.addEventListener('pointerdown', onPointerDown, true);
    return () => document.removeEventListener('pointerdown', onPointerDown, true);
  }, [open, close]);

  const reposition = useCallback(() => {
    const trigger = triggerRef.current;
    const panel = panelRef.current;
    if (!trigger || !panel) return;
    const rect = trigger.getBoundingClientRect();
    const next = computeAnchoredPopoverPosition(
      rect,
      panel.offsetWidth || Math.min(248, window.innerWidth - 32),
      panel.offsetHeight,
      window.innerWidth,
      window.innerHeight,
      8,
      16,
    );
    setPos((prev) => (prev && prev.top === next.top && prev.left === next.left ? prev : next));
  }, []);

  useLayoutEffect(() => {
    if (!open) return;
    reposition();
    const raf = window.requestAnimationFrame(reposition);
    return () => window.cancelAnimationFrame(raf);
  }, [open, reposition]);

  useEffect(() => {
    if (!open) return;
    const onReflow = () => reposition();
    window.addEventListener('resize', onReflow);
    window.addEventListener('scroll', onReflow, true);
    return () => {
      window.removeEventListener('resize', onReflow);
      window.removeEventListener('scroll', onReflow, true);
    };
  }, [open, reposition]);

  function section<T extends string>(
    title: string,
    name: string,
    options: readonly ViewOption<T>[],
    current: T,
    onPick: (value: T) => void,
  ) {
    return (
      <div className="chat-view-section" role="radiogroup" aria-label={title}>
        <div className="chat-view-section-title">{title}</div>
        {options.map((option) => {
          const checked = option.value === current;
          return (
            <label key={option.value} className={`chat-view-option${checked ? ' is-checked' : ''}`}>
              <input
                type="radio"
                name={name}
                value={option.value}
                checked={checked}
                onChange={() => {
                  if (!checked) onPick(option.value);
                }}
              />
              <span className="chat-view-option-label" title={option.title}>
                {option.label[language]}
              </span>
              <span className="chat-view-check" aria-hidden="true">
                <AppCheckMark />
              </span>
            </label>
          );
        })}
      </div>
    );
  }

  return (
    <>
      <button
        ref={triggerRef}
        className="btn btn-icon btn-sm btn-ghost chat-side-viewbar-btn"
        type="button"
        aria-haspopup="dialog"
        aria-expanded={open}
        aria-label={copy.trigger}
        title={copy.trigger}
        onClick={() => {
          if (open) {
            close(false);
            return;
          }
          setPos(null);
          setOpen(true);
        }}
      >
        <ChatSlidersIcon />
      </button>

      {open
        ? createPortal(
            <div
              ref={panelRef}
              className="chat-view-menu"
              role="dialog"
              aria-label={copy.menuLabel}
              style={{
                position: 'fixed',
                left: pos ? pos.left : 0,
                top: pos ? pos.top : 0,
                zIndex: 1200,
                visibility: pos ? 'visible' : 'hidden',
              }}
            >
              {section(copy.groupBy, `${uid}:groupby`, GROUP_BY_OPTIONS, preference.groupBy, (value) =>
                onChange({ ...preference, groupBy: value }),
              )}
              {section(copy.sortBy, `${uid}:sortby`, SORT_BY_OPTIONS, preference.sortBy, (value) =>
                onChange({ ...preference, sortBy: value }),
              )}
              {section(copy.filter, `${uid}:filter`, FILTER_OPTIONS, preference.filter, (value) =>
                onChange({ ...preference, filter: value }),
              )}
            </div>,
            document.body,
          )
        : null}
    </>
  );
}

export function RenameSessionDialog({
  session,
  onClose,
  onSubmit,
}: {
  session: ChatSessionSummary;
  onClose: () => void;
  onSubmit: (title: string) => Promise<void>;
}) {
  const { language } = useTheme();
  const isEn = language === 'en';
  const [title, setTitle] = useState(session.title);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const submit = async (event: React.FormEvent) => {
    event.preventDefault();
    const next = title.trim();
    if (!next) {
      setError(isEn ? 'Enter a conversation name' : '请填写会话名称');
      return;
    }
    if (next === session.title) {
      onClose();
      return;
    }
    setBusy(true);
    setError(null);
    try {
      await onSubmit(next);
      onClose();
    } catch (err) {
      setError(describeError(err));
    } finally {
      setBusy(false);
    }
  };

  return (
    <AppDialog
      className="chat-dialog-blur-off"
      open
      onClose={onClose}
      busy={busy}
      size="sm"
      title={isEn ? 'Rename conversation' : '重命名会话'}
      footer={
        <>
          <button className="btn" type="button" onClick={onClose} disabled={busy}>
            {isEn ? 'Cancel' : '取消'}
          </button>
          <button className="btn btn-primary" type="submit" form="chat-rename-form" disabled={busy}>
            {busy ? (isEn ? 'Saving…' : '保存中…') : isEn ? 'Save' : '保存'}
          </button>
        </>
      }
    >
      <form id="chat-rename-form" onSubmit={(ev) => void submit(ev)}>
        <div className="field">
          <label className="field-label" htmlFor="chat-rename-input">
            {isEn ? 'Conversation name' : '会话名称'}
          </label>
          <input
            className="input"
            id="chat-rename-input"
            type="text"
            maxLength={60}
            value={title}
            data-autofocus=""
            onChange={(event) => setTitle(event.target.value)}
          />
        </div>
        {error ? <div className="callout callout--danger chat-confirm-error">{error}</div> : null}
      </form>
    </AppDialog>
  );
}
