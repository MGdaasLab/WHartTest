/**
 * 右栏：上下文检查器（三页签架构：上下文 / 长期记忆 / 主动唤醒）。
 * - 严格复用 theme.css 明暗主题 Token；
 * - 页签遵循 WAI-ARIA tablist 键盘交互、aria-selected 描边指示与 hidden="until-found" 页内查找同步；
 * - 窗口占比使用原生 <progress> 语义进度条。
 */
import type React from 'react';
import { useCallback, useEffect, useId, useLayoutEffect, useRef, useState } from 'react';
import { Slot } from '../../host';
import { EmptyData } from '../../components/empty';
import { useTheme } from '../../host/ThemeProvider';
import type {
  AgentWakeup,
  AgentWakeupsResponse,
  CanonicalMemoryType,
  ChatContextWindow,
  ChatMemory,
  ChatProjectContext,
  ChatPrompt,
  ContextFragment,
  MemoriesResponse,
} from './ChatPage.types';
import { projectContextNotice, shouldShowContextLoadError } from './chatProjectContext';
import { localizeContextGroupLabel, localizeContextItemDesc, localizeContextItemName } from './chatContextCopy';
import {
  MEMORY_TYPE_FILTERS,
  MEMORY_TYPE_LABELS,
  MEMORY_TYPE_LABELS_EN,
} from './ChatPage.types';
import {
  ChatChevronIcon,
  ChatPencilIcon,
  ChatPinIcon,
  ChatPlusIcon,
  ChatRefreshIcon,
  ChatSparkIcon,
  ChatTrashIcon,
} from './ChatPage.icons';
import { ChatCallout } from './ChatPage.ui';
import { Button } from 'antd';
import { RefreshCcw } from 'lucide-react';

export interface ChatContextPanelProps {
  context: ChatContextWindow | null;
  loading: boolean;
  error: string | null;
  busy: boolean;
  /** 历史压缩自己的进行中状态（WHTEST-856 / WHTEST-849）：压缩按钮只看它，不被片段开关 / 记忆抽取等共用 busy 的动作误伤。 */
  compressing: boolean;
  memories: MemoriesResponse | null;
  memoriesLoading: boolean;
  memoriesError: string | null;
  memoryType: 'all' | CanonicalMemoryType;
  activePrompt?: ChatPrompt;
  /**
   * 会话详情下发的所属项目状态（WHTEST-1250）：上下文接口自己没带、或请求因已无权而失败时，
   * 面板仍能按它给出「项目已删除 / 已无权」的说明，而不是「加载失败 + 重试」。缺省只看上下文接口带的那份。
   */
  projectContext?: ChatProjectContext | null;
  onReload: () => void;
  onReloadMemories: () => void;
  onToggleFragment: (fragment: ContextFragment) => void;
  onToggleAutoTrim: (enabled: boolean) => void;
  onCompress: () => void;
  onMemoryTypeChange: (type: 'all' | CanonicalMemoryType) => void;
  onCreateMemory: () => void;
  onEditMemory: (memory: ChatMemory) => void;
  onPreviewMemoryMd: () => void;
  onExtractMemory: () => void;
  onTogglePin: (memory: ChatMemory) => void;
  onForgetMemory: (memory: ChatMemory) => void;
  onToggleAutoMemory: (enabled: boolean) => void;
  wakeups: AgentWakeupsResponse | null;
  wakeupsLoading: boolean;
  wakeupsError: string | null;
  runningWakeupId: string | null;
  onReloadWakeups: () => void;
  onCreateWakeup: () => void;
  onEditWakeup: (wakeup: AgentWakeup) => void;
  onToggleWakeup: (wakeup: AgentWakeup, enabled: boolean) => void;
  onRunWakeup: (wakeup: AgentWakeup) => void;
  onViewWakeupRuns: (wakeup: AgentWakeup) => void;
  onDeleteWakeup: (wakeup: AgentWakeup) => void;
  onOpenPrompts: () => void;
}

type InspectorTab = 'context' | 'memories' | 'wakeups';
const TAB_ORDER: readonly InspectorTab[] = ['context', 'memories', 'wakeups'];

function Switch({
  checked,
  disabled,
  label,
  onChange,
}: {
  checked: boolean;
  disabled?: boolean;
  label: string;
  onChange: (next: boolean) => void;
}) {
  return (
    <button
      className={`switch${checked ? ' on' : ''}`}
      type="button"
      role="switch"
      aria-checked={checked}
      aria-label={label}
      title={label}
      disabled={disabled}
      onClick={() => onChange(!checked)}
    />
  );
}

/** 根据分组语义分配柔和的数据色点（全部来自 theme.css Token）。 */
function resolveGroupDotTone(groupId: string): 'accent' | 'purple' | 'warning' | 'muted' {
  if (groupId === 'memory') return 'purple';
  if (groupId === 'history') return 'warning';
  if (groupId === 'sys') return 'muted';
  return 'accent';
}

export function ChatContextPanel({
  context,
  loading,
  error,
  busy,
  compressing,
  memories,
  memoriesLoading,
  memoriesError,
  memoryType,
  activePrompt,
  projectContext: sessionProjectContext,
  onReload,
  onReloadMemories,
  onToggleFragment,
  onToggleAutoTrim,
  onCompress,
  onMemoryTypeChange,
  onCreateMemory,
  onEditMemory,
  onPreviewMemoryMd,
  onExtractMemory,
  onTogglePin,
  onForgetMemory,
  onToggleAutoMemory,
  wakeups,
  wakeupsLoading,
  wakeupsError,
  runningWakeupId,
  onReloadWakeups,
  onCreateWakeup,
  onEditWakeup,
  onToggleWakeup,
  onRunWakeup,
  onViewWakeupRuns,
  onDeleteWakeup,
  onOpenPrompts,
}: ChatContextPanelProps) {
  const { language } = useTheme();
  const isEn = language === 'en';
  const idPrefix = useId();
  const [activeTab, setActiveTab] = useState<InspectorTab>('context');

  const tabRefs = useRef<Record<InspectorTab, HTMLButtonElement | null>>({
    context: null,
    memories: null,
    wakeups: null,
  });
  const panelRefs = useRef<Record<InspectorTab, HTMLDivElement | null>>({
    context: null,
    memories: null,
    wakeups: null,
  });

  // 支持浏览器原生 Ctrl+F 页内查找：匹配到隐藏页签内文本时自动切至对应页签（hidden="until-found" + beforematch）。
  useEffect(() => {
    const cleanups: Array<() => void> = [];
    for (const tab of TAB_ORDER) {
      const node = panelRefs.current[tab];
      if (!node) continue;
      const onBeforeMatch = () => setActiveTab(tab);
      node.addEventListener('beforematch', onBeforeMatch);
      cleanups.push(() => node.removeEventListener('beforematch', onBeforeMatch));
    }
    return () => {
      for (const fn of cleanups) fn();
    };
  }, []);

  // 同步 hidden="until-found" 属性（初始渲染与切页后均保持非活跃面板可被浏览器 Ctrl+F 检索），并将选中页签滚入视野。
  useLayoutEffect(() => {
    for (const tab of TAB_ORDER) {
      const node = panelRefs.current[tab];
      if (!node) continue;
      if (tab === activeTab) {
        node.removeAttribute('hidden');
      } else {
        node.setAttribute('hidden', 'until-found');
      }
    }
    tabRefs.current[activeTab]?.scrollIntoView({ block: 'nearest', inline: 'nearest' });
  }, [activeTab]);

  const handleTabKeyDown = useCallback((event: React.KeyboardEvent<HTMLDivElement>) => {
    const idx = TAB_ORDER.indexOf(activeTab);
    if (idx < 0) return;
    let nextIdx: number | null = null;
    if (event.key === 'ArrowRight') nextIdx = (idx + 1) % TAB_ORDER.length;
    else if (event.key === 'ArrowLeft') nextIdx = (idx - 1 + TAB_ORDER.length) % TAB_ORDER.length;
    else if (event.key === 'Home') nextIdx = 0;
    else if (event.key === 'End') nextIdx = TAB_ORDER.length - 1;
    if (nextIdx === null) return;
    event.preventDefault();
    const nextTab = TAB_ORDER[nextIdx];
    setActiveTab(nextTab);
    tabRefs.current[nextTab]?.focus();
  }, [activeTab]);

  const handleRefreshActive = useCallback(() => {
    if (activeTab === 'memories') {
      onReloadMemories();
    } else if (activeTab === 'wakeups') {
      onReloadWakeups();
    } else {
      onReload();
    }
  }, [activeTab, onReload, onReloadMemories, onReloadWakeups]);

  const percent = Math.max(0, Math.min(100, context?.percent ?? 0));
  const usageTone: 'normal' | 'warn' | 'danger' =
    percent >= 85 ? 'danger' : percent >= 70 ? 'warn' : 'normal';
  const capacityText = context
    ? `${context.usedTokensK}K / ${context.capacityLabel || `${context.capacityK}K`}`
    : '—';

  const memoriesTotal = memories?.allTotal ?? memories?.total ?? 0;
  const wakeupsEnabled = wakeups?.enabledCount ?? 0;
  const wakeupsTotal = wakeups?.total ?? 0;
  const typeLabels = isEn ? MEMORY_TYPE_LABELS_EN : MEMORY_TYPE_LABELS;

  // 系统提示词与其它上下文分组拆分呈现，消除原先顶部+底部重复出现两次提示词的问题。
  const sysGroup = context?.groups.find((g) => g.id === 'sys') ?? null;
  const otherGroups = (context?.groups ?? []).filter((g) => g.id !== 'sys');
  const sysPromptTokens =
    typeof sysGroup?.groupTokensK === 'number'
      ? sysGroup.groupTokensK
      : typeof sysGroup?.items[0]?.tokens === 'number'
        ? sysGroup.items[0].tokens
        : null;
  const promptTitle =
    activePrompt?.name ||
    (sysGroup?.items[0]
      ? localizeContextItemName(sysGroup.id, sysGroup.items[0].name, language)
      : null) ||
    (isEn ? 'Default assistant' : '默认助手');
  const promptSubtitle = activePrompt?.desc ||
    (sysGroup?.items[0]?.desc
      ? localizeContextItemDesc(sysGroup.id, sysGroup.items[0].desc, language)
      : '') ||
    '';

  // WHTEST-1250：所属项目已归档 / 已删除 / 已无权时，按服务端下发的状态给一句准确的说明；
  // 上下文接口与流式收尾都带 projectContext，以接口刚返回的为准、会话详情的那份兜底；旧服务端没有字段则不显示。
  const projectNotice = projectContextNotice(
    context?.projectContext?.state ?? sessionProjectContext?.state,
    isEn ? 'en' : 'zh',
  );
  // 已无权时上下文请求必然失败、重试也没有用：只留说明，不再显示「加载失败 + 重试」。
  const showContextError = shouldShowContextLoadError(error, projectNotice);

  const breakdownGroups = (context?.groups ?? []).filter(
    (g) => typeof g.groupTokensK === 'number' && g.groupTokensK > 0,
  );
  const refreshBusy =
    activeTab === 'memories' ? memoriesLoading : activeTab === 'wakeups' ? wakeupsLoading : loading;

  return (
    <aside className="chat-context" aria-label={isEn ? 'Context and memory' : '上下文与记忆'}>
      <header className="context-head">
        <div
          className="ctx-tablist"
          role="tablist"
          aria-label={isEn ? 'Inspector sections' : '上下文检查器分组'}
          onKeyDown={handleTabKeyDown}
        >
          <button
            ref={(el) => {
              tabRefs.current.context = el;
            }}
            id={`${idPrefix}-tab-context`}
            className="ctx-tab"
            type="button"
            role="tab"
            aria-selected={activeTab === 'context'}
            tabIndex={activeTab === 'context' ? 0 : -1}
            onClick={() => setActiveTab('context')}
          >
            <span>{isEn ? 'Context' : '上下文'}</span>
          </button>
          <button
            ref={(el) => {
              tabRefs.current.memories = el;
            }}
            id={`${idPrefix}-tab-memories`}
            className="ctx-tab"
            type="button"
            role="tab"
            aria-selected={activeTab === 'memories'}
            tabIndex={activeTab === 'memories' ? 0 : -1}
            onClick={() => setActiveTab('memories')}
          >
            <span>{isEn ? 'Memory' : '记忆'}</span>
            {memoriesTotal > 0 ? <span className="ctx-tab-count">{memoriesTotal}</span> : null}
          </button>
          <button
            ref={(el) => {
              tabRefs.current.wakeups = el;
            }}
            id={`${idPrefix}-tab-wakeups`}
            className="ctx-tab"
            type="button"
            role="tab"
            aria-selected={activeTab === 'wakeups'}
            tabIndex={activeTab === 'wakeups' ? 0 : -1}
            onClick={() => setActiveTab('wakeups')}
          >
            <span>{isEn ? 'Wakeups' : '唤醒'}</span>
            {wakeupsTotal > 0 ? (
              <span className="ctx-tab-count">
                {wakeupsEnabled}/{wakeupsTotal}
              </span>
            ) : null}
          </button>
        </div>

        <Button
          htmlType="button"
          title={isEn ? 'Refresh' : '刷新'}
          aria-label={isEn ? 'Refresh current panel' : '刷新当前面板'}
          onClick={handleRefreshActive}
          disabled={refreshBusy}
        >
          <RefreshCcw size={15} />
        </Button>
      </header>

      <div className="ctx-panels">
        {/* 页签 1：上下文窗口、系统提示词、片段与压缩策略 */}
        <div
          ref={(el) => {
            panelRefs.current.context = el;
          }}
          className="ctx-tabpanel"
          role="tabpanel"
          aria-labelledby={`${idPrefix}-tab-context`}
          hidden={activeTab !== 'context'}
        >
          <div className="ctx-scroll">
            {/* WHTEST-1250：项目状态说明复用现有提示条（ChatCallout），归档 / 删除为告知，已无权为阻断。 */}
            {projectNotice ? (
              <div className="ctx-project-notice" data-project-state={context?.projectContext?.state ?? sessionProjectContext?.state}>
                <ChatCallout tone={projectNotice.tone} title={projectNotice.text} />
              </div>
            ) : null}
            {showContextError ? (
              <ChatCallout
                title={isEn ? 'Failed to load context' : '上下文加载失败'}
                detail={error ?? undefined}
                actionLabel={isEn ? 'Retry' : '重试'}
                onAction={onReload}
              />
            ) : null}

            {context ? (
              <>
                <section
                  className="ctx-hero"
                  data-tone={usageTone}
                  aria-label={isEn ? 'Context window usage' : '上下文窗口占用'}
                >
                  <div className="ctx-hero-top">
                    <div className="ctx-hero-pct">{percent}%</div>
                    <div className="ctx-hero-stats">
                      <span className="ctx-hero-ratio">{capacityText}</span>
                      <span className="ctx-hero-sub">
                        {isEn
                          ? `${context.enabledCount}/${context.totalCount} active`
                          : `已启用 ${context.enabledCount}/${context.totalCount} 项`}
                      </span>
                    </div>
                  </div>
                  <progress
                    className="ctx-progress"
                    value={percent}
                    max={100}
                    aria-label={isEn ? 'Context window usage' : '上下文窗口占用'}
                    aria-valuetext={`${percent}% (${capacityText})`}
                  />
                  {breakdownGroups.length > 0 ? (
                    <div className="ctx-breakdown">
                      {breakdownGroups.map((group) => (
                        <span className="ctx-breakdown-item" key={group.id}>
                          <i
                            className="ctx-dot"
                            data-tone={resolveGroupDotTone(group.id)}
                            aria-hidden="true"
                          />
                          <span className="ctx-breakdown-label">{localizeContextGroupLabel(group.id, group.label, language)}</span>
                          <span className="ctx-breakdown-val">{group.groupTokensK}K</span>
                        </span>
                      ))}
                    </div>
                  ) : null}
                </section>

                <section className="ctx-section">
                  <div className="ctx-section-head">
                    <span className="ctx-section-title">{isEn ? 'System prompt' : '系统提示词'}</span>
                    {sysPromptTokens !== null ? (
                      <span className="ctx-section-meta">{sysPromptTokens}K</span>
                    ) : null}
                  </div>
                  <button
                    className="ctx-prompt-row"
                    type="button"
                    onClick={onOpenPrompts}
                    title={isEn ? 'View or manage system prompts' : '查看或管理系统提示词'}
                  >
                    <span className="ctx-item-copy">
                      <span className="ctx-item-name session-name">{promptTitle}</span>
                      {promptSubtitle ? <span className="ctx-item-desc">{promptSubtitle}</span> : null}
                    </span>
                    <span className="ctx-prompt-action">
                      <span>{isEn ? 'Manage' : '管理'}</span>
                      <span className="ctx-prompt-chevron" aria-hidden="true">
                        <ChatChevronIcon />
                      </span>
                    </span>
                  </button>
                </section>

                {otherGroups.map((group) => (
                  <section className="ctx-section" key={group.id}>
                    <div className="ctx-section-head">
                      <span className="ctx-section-title">{localizeContextGroupLabel(group.id, group.label, language)}</span>
                      {typeof group.groupTokensK === 'number' ? (
                        <span className="ctx-section-meta">{group.groupTokensK}K</span>
                      ) : null}
                    </div>
                    <div className="ctx-list">
                      {group.items.map((item) => {
                        const itemName = localizeContextItemName(group.id, item.name, language);
                        const itemDesc = item.desc
                          ? localizeContextItemDesc(group.id, item.desc, language)
                          : '';
                        return (
                          <div className="ctx-row" key={item.id}>
                            <div className="ctx-item-copy">
                              <span className="ctx-item-name session-name" title={itemName}>
                                {itemName}
                              </span>
                              {itemDesc ? (
                                <span className="ctx-item-desc" title={itemDesc}>
                                  {itemDesc}
                                </span>
                              ) : null}
                            </div>
                            {item.locked ? (
                              <span className="ctx-locked-text">{isEn ? 'Fixed' : '固定'}</span>
                            ) : (
                              <Switch
                                checked={Boolean(item.enabled)}
                                disabled={busy}
                                label={isEn ? `${itemName} fragment` : `${itemName} 关联片段`}
                                onChange={() => onToggleFragment(item)}
                              />
                            )}
                          </div>
                        );
                      })}
                    </div>
                  </section>
                ))}

                <section className="ctx-section">
                  <div className="ctx-section-head">
                    <span className="ctx-section-title">{isEn ? 'Compaction' : '上下文压缩'}</span>
                  </div>
                  <div className="ctx-surface-list">
                    <div className="ctx-row">
                      <div className="ctx-item-copy">
                        <span className="ctx-item-name session-name">{isEn ? 'Auto compact' : '自动压缩'}</span>
                        <span className="ctx-item-desc">
                          {isEn
                            ? `Past ${context.autoCompactThresholdPercent ?? 75}% or 10 msgs`
                            : `达 ${context.autoCompactThresholdPercent ?? 75}% 或超 10 条自动摘要`}
                        </span>
                      </div>
                      <Switch
                        checked={context.autoTrim}
                        disabled={busy}
                        label={isEn ? 'Auto compact' : '自动压缩'}
                        onChange={onToggleAutoTrim}
                      />
                    </div>
                    <div className="ctx-row">
                      <div className="ctx-item-copy">
                        <span className="ctx-item-name session-name">{isEn ? 'Compact history' : '历史压缩'}</span>
                        {(context.compressedMessages ?? 0) > 0 ? (
                          <span className="ctx-item-desc">
                            {isEn
                              ? `${context.compressedMessages} earlier msgs summarized`
                              : `已滚动摘要 ${context.compressedMessages} 条早期消息`}
                          </span>
                        ) : (
                          <span className="ctx-item-desc">
                            {isEn ? 'Summarize earlier turns now' : '主动把早期原话压为摘要'}
                          </span>
                        )}
                      </div>
                      <button
                        className="btn btn-sm ctx-compact-btn"
                        type="button"
                        disabled={compressing || context.historyCompressed}
                        onClick={onCompress}
                      >
                        {compressing
                          ? isEn
                            ? 'Compacting…'
                            : '压缩中…'
                          : context.historyCompressed
                            ? isEn
                              ? 'Compacted'
                              : '已压缩'
                            : isEn
                              ? 'Compact'
                              : '压缩'}
                      </button>
                    </div>
                  </div>
                </section>
              </>
            ) : loading ? (
              <div className="ctx-loading" aria-busy="true">
                <span className="skeleton ctx-loading-hero" />
                <span className="skeleton ctx-loading-line" />
                <span className="skeleton ctx-loading-line is-short" />
              </div>
            ) : null}

            {/* 宿主页面必须渲染的插件扩展区；没有贡献项时 Slot 返回 null，容器不占位 */}
            <div className="ctx-section ctx-slot">
              <Slot id="page.tab" contextData={{ page: 'chat' }} />
            </div>
          </div>
        </div>

        {/* 页签 2：长期记忆工作区 */}
        <div
          ref={(el) => {
            panelRefs.current.memories = el;
          }}
          className="ctx-tabpanel"
          role="tabpanel"
          aria-labelledby={`${idPrefix}-tab-memories`}
          hidden={activeTab !== 'memories'}
        >
          <div className="ctx-scroll ctx-scroll--sticky-head">
            {/* 吸顶整块（WHTEST-1223）：自动记忆开关、三个操作与类型筛选固定在滚动区顶部，记忆卡片列表从下方滚过。 */}
            <div className="ctx-mem-sticky">
              <div className="ctx-mem-head-card">
                <div className="ctx-row">
                  <div className="ctx-item-copy">
                    <span className="ctx-item-name session-name">{isEn ? 'Auto memory' : '自动记忆'}</span>
                    <span className="ctx-item-desc">
                      {isEn
                        ? 'Auto-capture & deduplicate in background'
                        : '每轮自动沉淀并后台去重'}
                    </span>
                  </div>
                  <Switch
                    checked={Boolean(memories?.autoMemory)}
                    disabled={busy || memoriesLoading}
                    label={isEn ? 'Auto memory' : '自动记忆'}
                    onChange={onToggleAutoMemory}
                  />
                </div>
                <div className="ctx-mem-actions-bar">
                  <button
                    className="btn btn-sm ctx-action-primary"
                    type="button"
                    title={isEn ? 'Add memory' : '新建长期记忆'}
                    disabled={busy}
                    onClick={onCreateMemory}
                  >
                    <ChatPlusIcon />
                    <span>{isEn ? 'New' : '新建'}</span>
                  </button>
                  <button
                    className="btn btn-sm btn-ghost ctx-action-ghost"
                    type="button"
                    title={isEn ? 'Extract memories from current session' : '从当前会话抽取记忆'}
                    disabled={busy || memoriesLoading}
                    onClick={onExtractMemory}
                  >
                    <ChatSparkIcon />
                    <span>{isEn ? 'Extract' : '抽取'}</span>
                  </button>
                  <button
                    className="chat-link ctx-md-link"
                    type="button"
                    title={isEn ? 'Preview compiled MEMORY.md' : '预览注入模型的 MEMORY.md'}
                    onClick={onPreviewMemoryMd}
                  >
                    MEMORY.md
                  </button>
                </div>
              </div>

              <div className="ctx-filters">
                <div
                  className="ctx-type-strip"
                  role="group"
                  aria-label={isEn ? 'Memory type' : '记忆类型'}
                >
                  {MEMORY_TYPE_FILTERS.map((filter) => (
                    <button
                      key={filter.value}
                      className={`ctx-type-tab${memoryType === filter.value ? ' is-active' : ''}`}
                      type="button"
                      aria-pressed={memoryType === filter.value}
                      onClick={() => onMemoryTypeChange(filter.value)}
                    >
                      {isEn ? filter.labelEn : filter.label}
                    </button>
                  ))}
                </div>
              </div>
            </div>

            {memoriesError ? (
              <ChatCallout
                title={isEn ? 'Failed to load memories' : '记忆加载失败'}
                detail={memoriesError}
                actionLabel={isEn ? 'Retry' : '重试'}
                onAction={onReloadMemories}
              />
            ) : null}

            {memoriesLoading && !memories ? (
              <div className="ctx-loading" aria-busy="true">
                <span className="skeleton ctx-loading-line" />
                <span className="skeleton ctx-loading-line is-short" />
              </div>
            ) : null}

            {memories && memories.items.length === 0 ? (
              <EmptyData
                variant="plain"
                title={
                  memoryType === 'all'
                    ? isEn
                      ? 'No memories saved yet'
                      : '还没有长期记忆'
                    : isEn
                      ? 'No matching memories'
                      : '当前筛选下暂无记忆'
                }
                description={
                  memoryType === 'all'
                    ? isEn
                      ? 'Preferences, habits, and project context will be captured automatically from Main Session.'
                      : '主会话会自动沉淀你的偏好、工作习惯与项目背景，也可以随时手动新建。'
                    : isEn
                      ? 'Try switching the type filter above.'
                      : '可以切换上方的类型筛选查看全部记忆。'
                }
              />
            ) : null}

            <div className="ctx-card-stack">
              {memories?.items.map((memory) => {
                const displayTitle = (memory.title || '').trim();
                const displayBody = (memory.content || memory.text || '').trim();
                const typeText = typeLabels[memory.memType || memory.type] || memory.type;
                const metaParts = [typeText];
                if (memory.time) metaParts.push(memory.time);
                if (typeof memory.recalls === 'number' && memory.recalls > 0) {
                  metaParts.push(isEn ? `${memory.recalls} recalls` : `召回 ${memory.recalls}`);
                }

                return (
                  <article
                    className={`ctx-mem-card${memory.pinned ? ' is-pinned' : ''}`}
                    key={memory.id}
                  >
                    <div className="ctx-mem-card-top">
                      <div className="ctx-mem-card-head">
                        {memory.pinned ? (
                          <span
                            className="ctx-pin-mark"
                            title={isEn ? 'Pinned core memory' : '已固定为核心记忆'}
                            aria-label={isEn ? 'Pinned' : '已固定'}
                          >
                            <ChatPinIcon />
                          </span>
                        ) : null}
                        <span className="ctx-mem-title">
                          {displayTitle || (isEn ? 'Untitled memory' : '未命名记忆')}
                        </span>
                      </div>
                      <span className="ctx-card-actions">
                        <button
                          className="btn btn-icon btn-sm btn-ghost"
                          type="button"
                          title={isEn ? 'Edit memory' : '编辑记忆'}
                          aria-label={isEn ? 'Edit memory' : '编辑记忆'}
                          disabled={busy}
                          onClick={() => onEditMemory(memory)}
                        >
                          <ChatPencilIcon />
                        </button>
                        <button
                          className={`btn btn-icon btn-sm btn-ghost${memory.pinned ? ' is-active' : ''}`}
                          type="button"
                          title={
                            memory.pinned
                              ? isEn
                                ? 'Unpin'
                                : '取消固定'
                              : isEn
                                ? 'Pin to core memory'
                                : '固定到核心记忆'
                          }
                          aria-label={
                            memory.pinned
                              ? isEn
                                ? 'Unpin'
                                : '取消固定'
                              : isEn
                                ? 'Pin to core memory'
                                : '固定到核心记忆'
                          }
                          disabled={busy}
                          onClick={() => onTogglePin(memory)}
                        >
                          <ChatPinIcon />
                        </button>
                        <button
                          className="btn btn-icon btn-sm btn-ghost chat-danger-icon"
                          type="button"
                          title={isEn ? 'Forget memory' : '遗忘该记忆'}
                          aria-label={isEn ? 'Forget memory' : '遗忘该记忆'}
                          disabled={busy}
                          onClick={() => onForgetMemory(memory)}
                        >
                          <ChatTrashIcon />
                        </button>
                      </span>
                    </div>
                    <p className="ctx-mem-body">{displayBody}</p>
                    <div className="ctx-mem-foot">{metaParts.join(' · ')}</div>
                  </article>
                );
              })}
            </div>
          </div>
        </div>

        {/* 页签 3：主动唤醒规则 */}
        <div
          ref={(el) => {
            panelRefs.current.wakeups = el;
          }}
          className="ctx-tabpanel"
          role="tabpanel"
          aria-labelledby={`${idPrefix}-tab-wakeups`}
          hidden={activeTab !== 'wakeups'}
        >
          <div className="ctx-scroll">
            <div className="ctx-wk-toolbar">
              <span className="ctx-wk-summary">
                {isEn
                  ? `${wakeupsEnabled} active · ${wakeupsTotal} total`
                  : `已启用 ${wakeupsEnabled} / ${wakeupsTotal} 条`}
              </span>
              <button
                className="btn btn-sm ctx-action-primary"
                type="button"
                disabled={busy}
                onClick={onCreateWakeup}
                title={isEn ? 'New proactive wakeup' : '新建主动唤醒规则'}
              >
                <ChatPlusIcon />
                <span>{isEn ? 'New' : '新建'}</span>
              </button>
            </div>

            {wakeupsError ? (
              <ChatCallout
                tone="danger"
                title={isEn ? 'Failed to load wakeups' : '主动唤醒加载失败'}
                detail={wakeupsError}
                actionLabel={isEn ? 'Retry' : '重试'}
                onAction={onReloadWakeups}
              />
            ) : null}

            {!wakeups && wakeupsLoading ? (
              <div className="ctx-loading" aria-busy="true">
                <span className="skeleton ctx-loading-line" />
                <span className="skeleton ctx-loading-line is-short" />
              </div>
            ) : null}

            {wakeups && wakeups.items.length === 0 ? (
              <EmptyData
                variant="plain"
                title={isEn ? 'No proactive wakeups yet' : '暂无主动唤醒规则'}
                description={
                  isEn
                    ? 'Schedule one-time reminders, recurring briefings, or repo/version watches; runs are filed under a dedicated System conversation.'
                    : '可配置一次性提醒、定时巡检或仓库/版本变更监控，运行结果归档到独立的「系统执行」会话。'
                }
              />
            ) : null}

            <div className="ctx-card-stack">
              {(wakeups?.items ?? []).map((wk) => {
                let triggerLabel: string;
                if (wk.triggerType === 'once') {
                  const targetIso = wk.runAt ?? wk.nextRunAt;
                  if (targetIso) {
                    const dt = new Date(targetIso);
                    const formatted = Number.isNaN(dt.getTime())
                      ? targetIso.slice(0, 16)
                      : `${String(dt.getMonth() + 1).padStart(2, '0')}-${String(dt.getDate()).padStart(2, '0')} ${String(dt.getHours()).padStart(2, '0')}:${String(dt.getMinutes()).padStart(2, '0')}`;
                    triggerLabel = isEn ? `Once · ${formatted}` : `一次性 · ${formatted}`;
                  } else {
                    triggerLabel = isEn ? 'Once · Done' : '一次性 · 已完成';
                  }
                } else if (wk.triggerType === 'cron') {
                  triggerLabel = wk.cronExpr || 'Cron';
                } else if (wk.triggerType === 'repo_sync') {
                  triggerLabel = isEn ? 'Repo sync' : '仓库同步';
                } else {
                  triggerLabel = isEn ? 'Version changeset' : '版本变更';
                }
                const statusLabel =
                  wk.lastStatus === 'succeeded'
                    ? isEn
                      ? 'Delivered'
                      : '已归档'
                    : wk.lastStatus === 'failed'
                      ? isEn
                        ? 'Failed'
                        : '失败'
                      : wk.lastStatus === 'skipped'
                        ? isEn
                          ? 'Skipped'
                          : '跳过'
                        : wk.lastStatus || '';
                const isRunning = runningWakeupId === wk.id;

                return (
                  <article className={`ctx-wk-card${wk.enabled ? '' : ' is-off'}`} key={wk.id}>
                    <div className="ctx-wk-head">
                      <span className="ctx-wk-title-wrap">
                        <i
                          className={`ctx-wk-dot${wk.enabled ? ' is-on' : ''}`}
                          aria-hidden="true"
                        />
                        <span className="ctx-wk-name" title={wk.name}>
                          {wk.name}
                        </span>
                      </span>
                      <Switch
                        checked={wk.enabled}
                        disabled={busy || isRunning}
                        label={
                          wk.enabled
                            ? isEn
                              ? `Disable ${wk.name}`
                              : `停用 ${wk.name}`
                            : isEn
                              ? `Enable ${wk.name}`
                              : `启用 ${wk.name}`
                        }
                        onChange={(next) => onToggleWakeup(wk, next)}
                      />
                    </div>

                    <div className="ctx-wk-meta">
                      <span className="ctx-wk-schedule">{triggerLabel}</span>
                      {wk.executionMode === 'analyze' ? (
                        <span className="ctx-wk-status">
                          {isEn ? 'Analyze' : '只读分析'}
                        </span>
                      ) : wk.executionMode === 'controlled_exec' ? (
                        <span className="ctx-wk-status is-running">
                          {isEn ? 'Controlled Exec' : '受控回归'}
                        </span>
                      ) : null}
                      {statusLabel ? (
                        <span className={`ctx-wk-status is-${wk.lastStatus}`}>
                          {statusLabel}
                        </span>
                      ) : null}
                    </div>

                    <div className="ctx-wk-foot">
                      <button
                        className="ctx-wk-btn"
                        type="button"
                        title={isEn ? 'Run now' : '立即试跑一次'}
                        aria-label={isEn ? `Run ${wk.name} now` : `立即试跑 ${wk.name}`}
                        disabled={busy || isRunning}
                        onClick={() => onRunWakeup(wk)}
                      >
                        <ChatSparkIcon />
                        <span>{isEn ? 'Run' : '试跑'}</span>
                      </button>
                      <button
                        className="ctx-wk-btn"
                        type="button"
                        title={isEn ? 'Run history' : '查看执行记录'}
                        aria-label={isEn ? `History for ${wk.name}` : `查看 ${wk.name} 执行记录`}
                        disabled={busy}
                        onClick={() => onViewWakeupRuns(wk)}
                      >
                        <ChatRefreshIcon />
                        <span>{isEn ? 'Runs' : '记录'}</span>
                      </button>
                      <span className="ctx-wk-foot-right">
                        <button
                          className="btn btn-icon btn-sm btn-ghost"
                          type="button"
                          title={isEn ? 'Edit wakeup' : '编辑规则'}
                          aria-label={isEn ? `Edit ${wk.name}` : `编辑 ${wk.name}`}
                          disabled={busy}
                          onClick={() => onEditWakeup(wk)}
                        >
                          <ChatPencilIcon />
                        </button>
                        <button
                          className="btn btn-icon btn-sm btn-ghost chat-danger-icon"
                          type="button"
                          title={isEn ? 'Delete wakeup' : '删除规则'}
                          aria-label={isEn ? `Delete ${wk.name}` : `删除 ${wk.name}`}
                          disabled={busy}
                          onClick={() => onDeleteWakeup(wk)}
                        >
                          <ChatTrashIcon />
                        </button>
                      </span>
                    </div>
                  </article>
                );
              })}
            </div>
          </div>
        </div>
      </div>
    </aside>
  );
}
