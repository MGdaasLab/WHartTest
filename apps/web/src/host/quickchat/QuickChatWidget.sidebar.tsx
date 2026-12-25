/**
 * 快捷对话抽屉的会话列表：搜索、置顶主会话、会话视图设置与按视图偏好推导的分组列表。
 * 列表推导与完整对话页左栏（ChatPage.sessions.tsx 的 ChatSidebar）是同一套：主会话始终置顶、不参与分组 / 排序 / 筛选，
 * 其余会话经 buildChatSessionGroups（触发方式 / 项目筛选 → 排序 → 分组）；搜索关键字在这之上再收窄。
 * 视图偏好在抽屉宿主（QuickChatWidget）经 useSessionViewPreference 取得后传进来，与完整页读写的是同一份。
 */
import { Search } from 'lucide-react';
import { useEffect, useMemo, useState } from 'react';
import { ChatPencilIcon, ChatSearchIcon, ChatSparkIcon, ChatTrashIcon } from '../../pages/chat/ChatPage.icons';
import { useSendingSessionIds } from '../../pages/chat/ChatStreamStore';
import { formatChatSessionTime } from '../../pages/chat/chatTime';
import {
  buildChatSessionGroups,
  clearSearchSessionGroupCollapse,
  collectSessionProjectOptions,
  createSessionGroupCollapseState,
  formatWakeupTriggerLabel,
  mergeChatProjectFilterOptions,
  isSessionGroupOpen,
  isSystemSession,
  resolveSessionProjectTag,
  setSessionGroupOpen,
  type SessionViewPreference,
} from '../../pages/chat/ChatPage.sessionGroups';
import {
  canDeleteSession,
  formatSessionDisplayTitle,
  partitionMainSession,
} from '../../pages/chat/chatMainSession';
import { SessionProjectSelect, SessionViewPopover } from '../../pages/chat/ChatPage.sessions';
import { useActiveProjectFilterNames } from '../../pages/chat/chatProjectFilterOptions';
import type { ChatSessionDetail } from '../../pages/chat/ChatPage.types';
import type { Language } from '../ThemeProvider';
import type { QuickChatCopy } from './QuickChatWidget.copy';
import { Input } from 'antd';

/** 系统执行会话行的来源徽标与缺省标题（与完整对话页左栏同一份文案）。 */
const SYSTEM_SESSION_COPY: Record<Language, { badge: string; fallbackTitle: string }> = {
  zh: { badge: '系统', fallbackTitle: '系统执行' },
  en: { badge: 'System', fallbackTitle: 'System run' },
};

export function SidebarToggleIcon() {
  return (
    <svg className="ic" viewBox="0 0 16 16" aria-hidden="true">
      <rect
        x="2.2"
        y="3"
        width="11.6"
        height="10"
        rx="2"
        fill="none"
        stroke="currentColor"
        strokeWidth="1.35"
      />
      <path d="M6.2 3v10" stroke="currentColor" strokeWidth="1.35" />
    </svg>
  );
}

export function QuickChatSessionSidebar({
  t,
  language,
  nowMs,
  keyword,
  onKeywordChange,
  sessionsLoading,
  sessionsCount,
  sessionsError,
  sessions,
  sessionView,
  onSessionViewChange,
  activeSessionId,
  confirmDeleteId,
  onCloseSidebar,
  onRetry,
  onSelectSession,
  onConfirmDeleteChange,
  onDeleteSession,
  onRenameSession,
}: {
  t: QuickChatCopy;
  language: Language;
  nowMs: number;
  keyword: string;
  onKeywordChange: (next: string) => void;
  sessionsLoading: boolean;
  sessionsCount: number;
  sessionsError: string | null;
  /** 按搜索关键字收窄后的会话（对应完整页由服务端过滤后的列表）。 */
  sessions: ChatSessionDetail[];
  /** 会话视图偏好（分组 / 排序 / 筛选 / 项目），由抽屉宿主持有、与完整对话页是同一份。 */
  sessionView: SessionViewPreference;
  onSessionViewChange: (next: SessionViewPreference) => void;
  activeSessionId: string | null;
  confirmDeleteId: string | null;
  onCloseSidebar: () => void;
  onRetry: () => void;
  onSelectSession: (sessionId: string) => void;
  onConfirmDeleteChange: (sessionId: string | null) => void;
  onDeleteSession: (sessionId: string) => void;
  onRenameSession: (session: ChatSessionDetail) => void;
}) {
  const isSearching = keyword.trim().length > 0;
  const sendingIds = useSendingSessionIds();
  const [collapseState, setCollapseState] = useState(createSessionGroupCollapseState);

  useEffect(() => {
    setCollapseState((prev) => clearSearchSessionGroupCollapse(prev));
  }, [keyword]);

  // 与完整对话页左栏同一套推导、同一组状态口径（ChatSidebar）：主会话置顶不进分组；
  // 其余会话先按视图偏好筛选（触发方式 / 项目）→ 排序 → 分组，搜索关键字已经在 sessions 上收窄。
  const { mainSession, topicSessions } = useMemo(() => partitionMainSession(sessions), [sessions]);
  const groups = useMemo(
    () => buildChatSessionGroups(topicSessions, sessionView, language, nowMs),
    [topicSessions, sessionView, language, nowMs],
  );
  const viewNarrowed = isSearching || sessionView.filter !== 'all' || sessionView.projectFilter !== '';
  const empty = !sessionsLoading && !sessionsError && !mainSession && topicSessions.length === 0 && !viewNarrowed;
  const noMatch = !sessionsLoading && !sessionsError && groups.length === 0 && viewNarrowed;
  const showSkeleton = sessionsLoading && sessionsCount === 0;
  // 视图工具条跟着列表内容走：骨架 / 报错 / 真的一笔会话都没有时不出现；搜索无结果与筛选收窄时照常显示，方便改回筛选。
  const showViewbar = !sessionsError && !showSkeleton && !empty;
  // 「项目」筛选的选项 = 当前已加载会话派生的项目 ∪ 进行中的真实项目（与顶栏项目切换器同源，t-913）：
  // 新建项目还没有会话也能出现在筛选里；正在筛选的项目即使暂时没有匹配也留在选项里。
  const { projectNames: activeProjectNames, refreshProjectNames } = useActiveProjectFilterNames();
  const projectOptions = useMemo(
    () =>
      mergeChatProjectFilterOptions(
        collectSessionProjectOptions(topicSessions, language, sessionView.projectFilter),
        activeProjectNames,
        language,
      ),
    [topicSessions, activeProjectNames, language, sessionView.projectFilter],
  );
  const systemCopy = SYSTEM_SESSION_COPY[language];

  return (
    <>
      <div className="qc-sidebar-scrim" aria-hidden="true" onClick={onCloseSidebar} />
      <aside className="qc-sidebar" id="qc-session-sidebar" aria-label={t.title}>
        <div className="qc-sidebar-search">
          <Input
            className="input"
            type="text"
            prefix={<Search size={15} style={{ color: 'var(--text-ph)' }} />}
            value={keyword}
            placeholder={t.searchPlaceholder}
            aria-label={t.searchPlaceholder}
            onChange={(event) => onKeywordChange(event.target.value)}
          />
        </div>

        <div className="qc-sidebar-list" aria-busy={sessionsLoading}>
          {/* 加载状态条常驻（空着也在）：读屏只播报变化，状态条随文案一起出现时不会被念出来；骨架本身只供视觉 */}
          <div className="qc-sr-only" role="status">
            {showSkeleton ? t.loadingSessions : ''}
          </div>

          {showSkeleton ? (
            <div className="qc-sidebar-skeleton" aria-hidden="true">
              {[0, 1, 2, 3].map((row) => (
                <div className="qc-sidebar-skeleton-row" key={row}>
                  <span className="qc-sidebar-skeleton-copy session-skeleton-copy">
                    <span className="skeleton qc-sidebar-skeleton-title" />
                    <span className="skeleton qc-sidebar-skeleton-sub" />
                  </span>
                </div>
              ))}
            </div>
          ) : null}

          {sessionsError ? (
            <div className="qc-sidebar-error">
              <span>{sessionsError}</span>
              <button className="btn btn-sm" type="button" onClick={onRetry}>
                {t.retry}
              </button>
            </div>
          ) : null}

          {empty ? <div className="qc-sidebar-empty">{t.sessionsEmpty}</div> : null}

          {noMatch ? (
            <div className="qc-sidebar-empty qc-sidebar-empty--no-match">
              <ChatSearchIcon />
              {t.sessionsNoMatch}
            </div>
          ) : null}

          {!sessionsError && mainSession ? (() => {
            const active = mainSession.id === activeSessionId;
            // 与完整对话页左栏同口径（WHTEST-2154）：服务端快照的 turnInProgress 也算「进行中」，
            // 后台任务回合（AI 执行 / 其它标签页发起）不经本页流注册表，蓝点两路都认。
            const isLive = sendingIds.has(mainSession.id) || Boolean(mainSession.turnInProgress);
            const timeInfo = formatChatSessionTime(mainSession, language, nowMs);
            const displayTitle = formatSessionDisplayTitle(mainSession, language);
            return (
              <div className="qc-main-session-slot" data-onboarding="quickchat-main-session">
                <div
                  className={`qc-session-row qc-session-row--main${active ? ' is-active' : ''}${isLive ? ' is-live' : ''}`}
                >
                  <button
                    type="button"
                    className="qc-session-item"
                    aria-current={active ? 'true' : undefined}
                    title={displayTitle}
                    onClick={() => onSelectSession(mainSession.id)}
                  >
                    <span className="qc-session-copy">
                      <span className="qc-session-title-row">
                        {isLive ? (
                          <span className="qc-session-live-dot" aria-hidden="true" />
                        ) : (
                          <span className="qc-main-icon" title={t.mainBadge} aria-hidden="true">
                            <ChatSparkIcon />
                          </span>
                        )}
                        <span className="qc-session-title session-name">{displayTitle}</span>
                      </span>
                      <span className="qc-session-sub" title={timeInfo.title}>
                        {timeInfo.label}
                        {mainSession.messageCount
                          ? `${timeInfo.label ? ' · ' : ''}${t.msgCount(mainSession.messageCount)}`
                          : ''}
                      </span>
                    </span>
                  </button>
                  <span className="qc-session-actions">
                    <button
                      className="btn btn-icon btn-sm btn-ghost"
                      type="button"
                      title={t.renameSession}
                      aria-label={`${t.renameSession} ${displayTitle}`}
                      onClick={() => onRenameSession(mainSession)}
                    >
                      <ChatPencilIcon />
                    </button>
                  </span>
                </div>
              </div>
            );
          })() : null}

          {/* 会话视图设置：主会话卡下方、分组列表上方的薄工具条（与完整对话页左栏同一位置、同一浮层） */}
          {showViewbar ? (
            <div className="qc-sidebar-viewbar">
              <SessionProjectSelect
                preference={sessionView}
                onChange={onSessionViewChange}
                projectOptions={projectOptions}
                onOpenProjectOptions={refreshProjectNames}
              />
              <span className="qc-sidebar-viewbar-actions">
                <SessionViewPopover
                  preference={sessionView}
                  onChange={onSessionViewChange}
                />
              </span>
            </div>
          ) : null}

          {!sessionsError
            ? groups.map((group) => {
                // 折叠状态按「分组方式:组键」记忆：切换分组方式时各组互不串键。
                const groupKey = `${sessionView.groupBy}:${group.key}`;
                const items = (
                  <div className="qc-session-group-items session-group-items">
                    {group.items.map((session) => {
                      const active = session.id === activeSessionId;
                      // 与完整对话页左栏同口径（WHTEST-2154）：服务端快照的 turnInProgress 也算「进行中」。
                      const isLive = sendingIds.has(session.id) || Boolean(session.turnInProgress);
                      const isConfirming = confirmDeleteId === session.id;
                      const timeInfo = formatChatSessionTime(session, language, nowMs);
                      // 系统执行会话与完整对话页左栏同一口径：标题缺省回落唤醒名 /「系统执行」，
                      // 副标题带触发类型（按触发方式分组、按来源筛选时靠它们分辨）。
                      const system = isSystemSession(session);
                      const displayTitle = system
                        ? session.title.trim() || (session.wakeupName ?? '').trim() || systemCopy.fallbackTitle
                        : session.title;
                      const subParts = [
                        system ? formatWakeupTriggerLabel(session.triggerType, language) : '',
                        timeInfo.label,
                      ].filter((part) => part.length > 0);
                      if (!system && session.messageCount) subParts.push(t.msgCount(session.messageCount));
                      // 项目标识：名称快照放在副标题行首（与完整对话页左栏同一做法）；按项目分组时组头已有项目名，行内不重复。
                      const projectTag = resolveSessionProjectTag(session, sessionView.groupBy);
                      return (
                        <div
                          className={`qc-session-row${active ? ' is-active' : ''}${isLive ? ' is-live' : ''}${isConfirming ? ' is-confirming' : ''}`}
                          key={session.id}
                        >
                          <button
                            type="button"
                            className="qc-session-item"
                            aria-current={active ? 'true' : undefined}
                            title={displayTitle}
                            onClick={() => onSelectSession(session.id)}
                          >
                            <span className="qc-session-copy">
                              <span className="qc-session-title-row">
                                {isLive ? <span className="qc-session-live-dot" aria-hidden="true" /> : null}
                                {system ? <span className="qc-system-badge">{systemCopy.badge}</span> : null}
                                <span className="qc-session-title session-name">{displayTitle}</span>
                              </span>
                              <span className={`qc-session-sub${projectTag ? ' qc-session-sub--project' : ''}`} title={timeInfo.title}>
                                {projectTag ? (
                                  <span className="qc-session-project" title={projectTag}>
                                    {projectTag}
                                  </span>
                                ) : null}
                                <span className="qc-session-sub-text">{subParts.join(' · ')}</span>
                              </span>
                            </span>
                          </button>
                          <span className="qc-session-actions">
                            <button
                              className="btn btn-icon btn-sm btn-ghost"
                              type="button"
                              title={t.renameSession}
                              aria-label={`${t.renameSession} ${session.title}`}
                              disabled={isConfirming}
                              onClick={() => onRenameSession(session)}
                            >
                              <ChatPencilIcon />
                            </button>
                            {canDeleteSession(session) ? (
                              isConfirming ? (
                                <button
                                  className="btn btn-sm qc-session-confirm-del"
                                  type="button"
                                  onClick={() => onDeleteSession(session.id)}
                                >
                                  {t.confirmDelete}
                                </button>
                              ) : (
                                <button
                                  className="btn btn-icon btn-sm btn-ghost qc-danger-icon"
                                  type="button"
                                  title={t.deleteSession}
                                  aria-label={`${t.deleteSession} ${session.title}`}
                                  onClick={() => onConfirmDeleteChange(session.id)}
                                >
                                  <ChatTrashIcon />
                                </button>
                              )
                            ) : null}
                          </span>
                        </div>
                      );
                    })}
                  </div>
                );
                // 不分组的唯一隐式组：没有分组头，也不可折叠。
                if (group.implicit) {
                  return (
                    <div className="qc-session-group session-group qc-session-group--implicit" key={groupKey}>
                      {items}
                    </div>
                  );
                }
                const isOpen = isSessionGroupOpen(groupKey, collapseState, isSearching, group.defaultCollapsed);
                return (
                  <details
                    className="qc-session-group session-group"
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
                      className="qc-session-group-label session-group-label"
                      onClick={(event) => {
                        event.preventDefault();
                        setCollapseState((prev) =>
                          setSessionGroupOpen(prev, groupKey, !isOpen, isSearching, group.defaultCollapsed),
                        );
                      }}
                    >
                      <span className="qc-session-group-text session-group-text">{group.label}</span>
                      <span className="qc-session-group-count session-group-count">{group.items.length}</span>
                    </summary>
                    {items}
                  </details>
                );
              })
            : null}
        </div>
      </aside>
    </>
  );
}
