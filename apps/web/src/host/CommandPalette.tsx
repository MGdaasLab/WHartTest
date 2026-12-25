import React, { useCallback, useEffect, useId, useMemo, useRef, useState } from 'react';
import { apiRequest } from '../lib/api';
import { copyText } from '../lib/clipboard';
import { onAccountCleared } from './accountScope';
import { PALETTE_COPY, ROUTE_SEARCH_KEYWORDS } from './CommandPalette.copy';
import {
  type OnboardingPrefs,
} from './onboarding/onboarding';
import {
  GUIDE_CATEGORY_LABELS,
  GUIDE_ICONS,
  getOperationGuide,
  orderedCategoriesForLayer,
  type OperationGuideId,
} from './onboarding/operationGuides';
import {
  getOnboardingPrefsSnapshot,
  subscribeOnboardingPrefs,
} from './onboarding/OnboardingGuide';
import {
  clearRecentMemoryCache,
  clearRecentVisits,
  cycleSearchScope,
  EMPTY_GLOBAL_SEARCH,
  parseSearchQuery,
  readRecentVisits,
  recordRecentVisit,
  scoreTextMatch,
  SEARCH_SCOPES,
  splitHighlightSegments,
  type GlobalSearchResponse,
  type RecentVisitItem,
  type SearchScope,
} from './CommandPalette.model';

onAccountCleared(clearRecentMemoryCache);
import { NavIcon } from './NavIcon';
import { useTheme } from './ThemeProvider';
import { localizeDefaultMainTitle } from '../pages/chat/chatMainSession';
import {
  ALL_VERSIONS,
  preferencesSnapshot,
  versionPreferenceKey,
  writePreference,
} from './versionPreference';
import './CommandPalette.css';
import { Button, Input, type InputRef } from 'antd';


export interface CommandPaletteNavItem {
  id: string;
  path: string;
  label: string;
  icon: string;
  groupKey: string;
  groupLabel: string;
  /** 单条目且与分组同名的页面归并到「工作台」分组，避免重复标题。 */
  standalone?: boolean;
}

export interface CommandPaletteProjectTarget {
  id: string;
  name: string;
  status: string;
}

export interface CommandPaletteProps {
  items: CommandPaletteNavItem[];
  activePath: string;
  userId?: string | null;
  layer?: 'platform' | 'project';
  projectId?: string | null;
  onNavigate: (path: string) => void;
  onSelectProject?: (project: CommandPaletteProjectTarget) => void;
  onOpenSession?: (sessionId: string) => void;
  onChangePassword: () => void;
  onOpenOnboarding?: () => void;
  onboardingGuideIds?: readonly OperationGuideId[];
  onStartFullOnboarding?: () => void;
  onStartOnboardingGuide?: (id: OperationGuideId) => void;
  onOpenChat?: () => void;
  onAskQuickChat?: (prompt: string) => void;
  onOpenQuickChat?: () => void;
  onReturnPlatform?: () => void;
  onRefreshComposition?: () => void;
}

type BadgeTone = 'accent' | 'success' | 'muted' | 'warn';

interface PaletteEntry {
  id: string;
  scope: Exclude<SearchScope, 'all'>;
  kind: 'route' | 'project' | 'session' | 'ai' | 'version' | 'repo' | 'action' | 'ask' | 'recent';
  label: string;
  subtitle?: string;
  section: string;
  icon: string;
  keywords: string;
  path?: string;
  badge?: string;
  badgeTone?: BadgeTone;
  current?: boolean;
  onSelect: () => void;
}

function isMacPlatform(): boolean {
  if (typeof navigator === 'undefined') return false;
  const nav = navigator as Navigator & { userAgentData?: { platform?: string } };
  const platform = nav.userAgentData?.platform || navigator.platform || '';
  return /mac/i.test(platform);
}

export function groupPaletteEntries<T extends { section: string }>(
  filtered: readonly T[],
): { grouped: Array<[string, T[]]>; visible: T[] } {
  const map = new Map<string, T[]>();
  for (const entry of filtered) {
    const bucket = map.get(entry.section);
    if (bucket) bucket.push(entry);
    else map.set(entry.section, [entry]);
  }
  const grouped = Array.from(map.entries());
  return {
    grouped,
    visible: grouped.flatMap(([, sectionEntries]) => sectionEntries),
  };
}

function HighlightedText({
  text,
  tokens,
}: {
  text: string;
  tokens: readonly string[];
}) {
  const segments = useMemo(() => splitHighlightSegments(text, tokens), [text, tokens]);
  return (
    <>
      {segments.map((seg, i) =>
        seg.match ? (
          <mark key={i} className="cmdk-hl">
            {seg.text}
          </mark>
        ) : (
          <React.Fragment key={i}>{seg.text}</React.Fragment>
        ),
      )}
    </>
  );
}

function SearchIcon({ className }: { className?: string }) {
  return (
    <svg
      className={className}
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.9"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
      focusable="false"
    >
      <circle cx="11" cy="11" r="7" />
      <path d="m20 20-3.8-3.8" />
    </svg>
  );
}

/**
 * 顶栏全局搜索框 + 宽下拉命令面板（Ctrl+K / ⌘K）：
 * - 实时调用 GET /api/v1/search 检索服务端按 RBAC 裁剪的真实业务资源（项目、会话、模型、MCP、Skills、团队、节点、插件及项目层版本/仓库）；
 * - 支持顶部分类标签（Tab / Shift+Tab 切换）与快捷前缀（> 命令 / @ 项目 / / 页面 / # 会话 / ? 直达 AI）；
 * - 空输入优先展示按账号隔离的最近访问记录；输入任意词支持关键词高亮与直达快捷助手提问；
 * - 严格防护中文输入法（IME）Enter 选词误触提交（isComposing || keyCode === 229）。
 */
export function CommandPalette({
  items,
  activePath,
  userId,
  layer = 'platform',
  projectId,
  onNavigate,
  onSelectProject,
  onOpenSession,
  onChangePassword,
  onOpenOnboarding,
  onboardingGuideIds,
  onStartFullOnboarding,
  onStartOnboardingGuide,
  onOpenChat,
  onAskQuickChat,
  onOpenQuickChat,
  onReturnPlatform,
  onRefreshComposition,
}: CommandPaletteProps) {
  const { language, mode, toggleTheme, toggleLanguage } = useTheme();
  const t = PALETTE_COPY[language];
  const inputId = useId();
  const listboxId = useId();
  const wrapRef = useRef<HTMLDivElement>(null);
  const inputRef = useRef<InputRef>(null);
  const itemsRef = useRef(items);
  itemsRef.current = items;
  const optionRefs = useRef(new Map<string, HTMLElement | null>());
  const fetchSeqRef = useRef(0);
  const copyFeedbackTimerRef = useRef<number | null>(null);

  const [open, setOpen] = useState(false);
  const [query, setQuery] = useState('');
  const [manualScope, setManualScope] = useState<SearchScope>('all');
  const [guidesTabActive, setGuidesTabActive] = useState(false);
  const [onboardingPrefs, setOnboardingPrefs] = useState<OnboardingPrefs>(() =>
    getOnboardingPrefsSnapshot(),
  );
  const [activeIndex, setActiveIndex] = useState(0);
  const [remoteData, setRemoteData] = useState<GlobalSearchResponse>(EMPTY_GLOBAL_SEARCH);
  const [searching, setSearching] = useState(false);
  const [recents, setRecents] = useState<RecentVisitItem[]>(() => readRecentVisits(userId));
  const [copiedNotice, setCopiedNotice] = useState(false);
  const [liveAnnouncement, setLiveAnnouncement] = useState('');

  const shortcutLabel = useMemo(() => (isMacPlatform() ? '⌘ K' : 'Ctrl K'), []);
  const parsed = useMemo(() => parseSearchQuery(query, manualScope), [query, manualScope]);
  const currentVersionId = useMemo(() => {
    if (layer !== 'project' || !projectId) return null;
    const key = versionPreferenceKey(userId, projectId);
    return preferencesSnapshot()[key] ?? null;
  }, [layer, projectId, userId, open]);
  // 这里读的是偏好原始值：没存过 = 默认的全部版本；'*' = 显式选了全部版本。
  const viewingAll = currentVersionId === null || currentVersionId === ALL_VERSIONS;

  /* 账号切换时同步重置远端搜索结果与最近访问记录，防止跨账号残留 */
  useEffect(() => {
    setRemoteData(EMPTY_GLOBAL_SEARCH);
    setRecents(readRecentVisits(userId));
  }, [userId]);

  useEffect(
    () => () => {
      if (copyFeedbackTimerRef.current !== null) {
        window.clearTimeout(copyFeedbackTimerRef.current);
      }
    },
    [],
  );

  const closePalette = useCallback((blurInput = true) => {
    setOpen(false);
    setQuery('');
    setManualScope('all');
    setGuidesTabActive(false);
    if (blurInput) {
      inputRef.current?.blur();
    }
  }, []);

  const openPalette = useCallback(() => {
    setRecents(readRecentVisits(userId));
    setOpen(true);
    setActiveIndex(0);
    window.requestAnimationFrame(() => inputRef.current?.focus());
  }, [userId]);

  /* 全局快捷键 Ctrl+K / ⌘+K 唤起或收起 */
  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (!(event.ctrlKey || event.metaKey) || event.altKey || event.shiftKey) return;
      if (event.key.toLowerCase() !== 'k') return;
      if (event.isComposing || event.keyCode === 229) return;
      if (document.querySelector('dialog[open]')) return;
      event.preventDefault();
      if (open && document.activeElement === inputRef.current?.nativeElement) {
        closePalette(true);
      } else {
        openPalette();
      }
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [open, openPalette, closePalette]);

  /* 点击外部区域关闭 */
  useEffect(() => {
    if (!open) return undefined;
    const onPointerDown = (event: PointerEvent) => {
      const wrap = wrapRef.current;
      if (!wrap) return;
      if (!wrap.contains(event.target as Node | null)) {
        closePalette(false);
      }
    };
    window.addEventListener('pointerdown', onPointerDown, true);
    return () => window.removeEventListener('pointerdown', onPointerDown, true);
  }, [open, closePalette]);

  /* 路由变化后自动收起 */
  useEffect(() => {
    setOpen(false);
    setQuery('');
    setManualScope('all');
  }, [activePath]);

  /* 静默登记当前可见页面到账号级最近访问（通过 itemsRef 避免父级重渲染关闭下拉） */
  useEffect(() => {
    if (!userId || !activePath) return;
    const matched = itemsRef.current.find((item) => item.path === activePath);
    if (!matched) return;
    const next = recordRecentVisit(userId, {
      id: `route:${matched.path}`,
      kind: 'route',
      label: matched.label,
      subtitle: matched.standalone ? undefined : matched.groupLabel,
      icon: matched.icon,
      path: matched.path,
    });
    setRecents(next);
  }, [activePath, userId]);

  const hasGuidesTab = Boolean(
    onboardingGuideIds?.length && (onStartFullOnboarding || onStartOnboardingGuide),
  );
  const showingGuidesTab = hasGuidesTab && guidesTabActive && !parsed.prefixLocked && !parsed.isAskPrefix;

  useEffect(() => {
    if (!hasGuidesTab) return undefined;
    setOnboardingPrefs(getOnboardingPrefsSnapshot());
    return subscribeOnboardingPrefs(setOnboardingPrefs);
  }, [hasGuidesTab]);

  /* 打开面板与输入变化时实时拉取 GET /api/v1/search（空词立即预取，有词 160ms 防抖 + AbortController） */
  useEffect(() => {
    if (!open) return undefined;
    if (
      showingGuidesTab ||
      parsed.isAskPrefix ||
      parsed.effectiveScope === 'commands' ||
      parsed.effectiveScope === 'pages'
    ) {
      setSearching(false);
      return undefined;
    }

    const seq = ++fetchSeqRef.current;
    const controller = new AbortController();
    const delayMs = parsed.searchText ? 160 : 0;

    const timer = window.setTimeout(() => {
      setSearching(true);
      const params = new URLSearchParams();
      if (parsed.searchText) params.set('q', parsed.searchText);
      if (layer === 'project' && projectId) params.set('projectId', projectId);
      params.set('limit', parsed.searchText ? '8' : '4');
      params.set('tzOffsetMinutes', String(-new Date().getTimezoneOffset()));
      apiRequest<GlobalSearchResponse>(`/api/v1/search?${params.toString()}`, {
        authRedirect: false,
        signal: controller.signal,
      })
        .then((res) => {
          if (seq !== fetchSeqRef.current) return;
          setRemoteData({
            ...EMPTY_GLOBAL_SEARCH,
            ...res,
          });
        })
        .catch(() => {
          /* 静默保留本地路由/命令检索能力，不向控制台抛噪音错误 */
        })
        .finally(() => {
          if (seq === fetchSeqRef.current) {
            setSearching(false);
          }
        });
    }, delayMs);

    return () => {
      window.clearTimeout(timer);
      controller.abort();
    };
  }, [open, parsed.searchText, parsed.isAskPrefix, parsed.effectiveScope, layer, projectId]);

  const rememberVisit = useCallback(
    (item: Omit<RecentVisitItem, 'visitedAt'>) => {
      const next = recordRecentVisit(userId, item);
      setRecents(next);
    },
    [userId],
  );

  const handleClearRecents = useCallback(
    (event: React.MouseEvent<HTMLButtonElement>) => {
      event.preventDefault();
      event.stopPropagation();
      clearRecentVisits(userId);
      setRecents([]);
    },
    [userId],
  );

  /* 1. 静态可见页面条目（已由服务端 composition 裁剪） */
  const pageEntries = useMemo<PaletteEntry[]>(() => {
    const raw: PaletteEntry[] = items.map((item) => ({
      id: `route:${item.id}`,
      scope: 'pages',
      kind: 'route',
      label: item.label,
      subtitle: item.standalone ? item.path : `${item.groupLabel} · ${item.path}`,
      section: item.standalone ? t.workspaceSection : item.groupLabel,
      icon: item.icon,
      keywords: `${item.groupLabel} ${item.path} ${ROUTE_SEARCH_KEYWORDS[item.id] ?? ''}`,
      path: item.path,
      current: item.path === activePath,
      badge: item.path === activePath ? t.currentBadge : undefined,
      badgeTone: item.path === activePath ? 'accent' : undefined,
      onSelect: () => {
        rememberVisit({
          id: `route:${item.path}`,
          kind: 'route',
          label: item.label,
          subtitle: item.standalone ? undefined : item.groupLabel,
          icon: item.icon,
          path: item.path,
        });
        closePalette();
        onNavigate(item.path);
      },
    }));

    if (parsed.tokens.length === 0) return raw;
    return raw
      .map((entry, idx) => ({
        entry,
        score: scoreTextMatch(parsed.tokens, entry.label, `${entry.section} ${entry.keywords}`),
        idx,
      }))
      .filter((row) => row.score > 0)
      .sort((a, b) => b.score - a.score || a.idx - b.idx)
      .map((row) => row.entry);
  }, [items, activePath, t, parsed.tokens, rememberVisit, closePalette, onNavigate]);

  /* 2. 项目 + 项目层版本 & 仓库条目 */
  const projectEntries = useMemo<PaletteEntry[]>(() => {
    const out: PaletteEntry[] = [];

    if (layer === 'project' && projectId) {
      if (remoteData.versions.length > 0) {
        out.push({
          id: 'version:all',
          scope: 'projects',
          kind: 'version',
          label: t.allVersions,
          section: t.versionsSection,
          icon: 'project-versions',
          keywords: 'all versions version scope',
          badge: viewingAll ? t.currentBadge : undefined,
          badgeTone: viewingAll ? 'accent' : undefined,
          current: viewingAll,
          onSelect: () => {
            writePreference(versionPreferenceKey(userId, projectId), ALL_VERSIONS);
            closePalette();
          },
        });
      }

      for (const ver of remoteData.versions) {
        const isCurrent = currentVersionId === ver.id;
        const statusLabel = t.versionStatus[ver.status] ?? ver.status;
        out.push({
          id: `version:${ver.id}`,
          scope: 'projects',
          kind: 'version',
          label: ver.name,
          subtitle: ver.note || statusLabel,
          section: t.versionsSection,
          icon: 'project-versions',
          keywords: `${ver.name} ${ver.note} ${ver.status} version`,
          badge: isCurrent ? t.currentBadge : statusLabel,
          badgeTone: isCurrent ? 'accent' : ver.status === 'archived' ? 'muted' : 'success',
          current: isCurrent,
          onSelect: () => {
            // 已归档的版本同样可选（归档不影响选择）；只有人不在该项目层时才顺带跳到版本控制页。
            writePreference(versionPreferenceKey(userId, projectId), ver.id);
            closePalette();
            if (!activePath.startsWith(`/projects/${projectId}/`)) {
              onNavigate(`/projects/${projectId}/versions`);
            }
          },
        });
      }

      for (const repo of remoteData.repos) {
        const failed = repo.syncStatus === 'failed';
        out.push({
          id: `repo:${repo.id}`,
          scope: 'projects',
          kind: 'repo',
          label: repo.name,
          subtitle: repo.description,
          section: t.reposSection,
          icon: 'project-repos',
          keywords: `${repo.name} ${repo.description} repo git`,
          badge: failed ? t.syncFailedBadge : undefined,
          badgeTone: failed ? 'warn' : 'muted',
          onSelect: () => {
            closePalette();
            onNavigate(`/projects/${projectId}/repos`);
          },
        });
      }
    }

    for (const proj of remoteData.projects) {
      const archived = proj.status === 'archived';
      out.push({
        id: `project:${proj.id}`,
        scope: 'projects',
        kind: 'project',
        label: proj.name,
        subtitle: proj.description || proj.id,
        section: t.projectsSection,
        icon: 'projects',
        keywords: `${proj.name} ${proj.id} ${proj.description} project`,
        badge: archived ? t.archivedBadge : proj.isCurrent ? t.currentBadge : undefined,
        badgeTone: archived ? 'muted' : proj.isCurrent ? 'accent' : undefined,
        current: proj.isCurrent && layer === 'project' && projectId === proj.id,
        onSelect: () => {
          rememberVisit({
            id: `project:${proj.id}`,
            kind: 'project',
            label: proj.name,
            subtitle: proj.description || proj.id,
            icon: 'projects',
            projectId: proj.id,
          });
          closePalette();
          if (onSelectProject) {
            onSelectProject({ id: proj.id, name: proj.name, status: proj.status });
          } else {
            onNavigate(`/projects/${proj.id}/overview`);
          }
        },
      });
    }

    return out;
  }, [
    layer,
    projectId,
    remoteData.versions,
    remoteData.repos,
    remoteData.projects,
    currentVersionId,
    viewingAll,
    t,
    userId,
    activePath,
    rememberVisit,
    closePalette,
    onNavigate,
    onSelectProject,
  ]);

  /* 3. AI 会话条目：不挂「SOP」徽标——普通会话一律开启流程参考，逐行都亮等于噪音（WHTEST-2575） */
  const sessionEntries = useMemo<PaletteEntry[]>(() => {
    return remoteData.sessions.map((sess) => {
      const label = localizeDefaultMainTitle(sess.title, language);
      return {
        id: `session:${sess.id}`,
        scope: 'sessions',
        kind: 'session',
        label,
        subtitle: [sess.projectName, sess.updatedAt].filter(Boolean).join(' · ') || undefined,
        section: t.sessionsSection,
        icon: 'langgraph-chat',
        keywords: `${sess.title} ${label} ${sess.projectName ?? ''} chat session`,
        onSelect: () => {
          rememberVisit({
            id: `session:${sess.id}`,
            kind: 'session',
            label,
            subtitle: sess.projectName || undefined,
            icon: 'langgraph-chat',
            sessionId: sess.id,
          });
          closePalette();
          if (onOpenSession) {
            onOpenSession(sess.id);
          } else {
            onNavigate(`/chat?session=${encodeURIComponent(sess.id)}`);
          }
        },
      };
    });
  }, [remoteData.sessions, language, t, rememberVisit, closePalette, onOpenSession, onNavigate]);

  /* 4. AI 资源、节点与插件条目 */
  const aiEntries = useMemo<PaletteEntry[]>(() => {
    const out: PaletteEntry[] = [];

    for (const model of remoteData.models) {
      out.push({
        id: `model:${model.id}`,
        scope: 'ai',
        kind: 'ai',
        label: model.name,
        subtitle: [model.provider, model.modelId].filter(Boolean).join(' · '),
        section: t.aiSection,
        icon: 'settings-models',
        keywords: `${model.name} ${model.provider} ${model.modelId} model`,
        badge: !model.enabled ? t.disabledBadge : model.isDefault ? t.defaultBadge : t.modelBadge,
        badgeTone: !model.enabled ? 'muted' : model.isDefault ? 'accent' : 'muted',
        onSelect: () => {
          closePalette();
          onNavigate('/settings/models');
        },
      });
    }

    for (const mcp of remoteData.mcpServers) {
      const connected = mcp.enabled && (mcp.status === '已连接' || mcp.status.toLowerCase() === 'connected');
      out.push({
        id: `mcp:${mcp.id}`,
        scope: 'ai',
        kind: 'ai',
        label: mcp.name,
        subtitle: [mcp.transport || 'HTTP', t.toolsCount(mcp.toolsCount)].filter(Boolean).join(' · '),
        section: t.aiSection,
        icon: 'settings-mcp',
        keywords: `${mcp.name} ${mcp.transport} mcp`,
        badge: !mcp.enabled ? t.disabledBadge : connected ? t.connectedBadge : t.mcpBadge,
        badgeTone: !mcp.enabled ? 'muted' : connected ? 'success' : 'muted',
        onSelect: () => {
          closePalette();
          onNavigate('/settings/mcp');
        },
      });
    }

    for (const skill of remoteData.skills) {
      out.push({
        id: `skill:${skill.id}`,
        scope: 'ai',
        kind: 'ai',
        label: skill.name,
        subtitle: skill.description || skill.category || skill.id,
        section: t.aiSection,
        icon: 'settings-skills',
        keywords: `${skill.name} ${skill.id} ${skill.description} ${skill.category} skill`,
        badge: !skill.enabled ? t.disabledBadge : t.skillBadge,
        badgeTone: 'muted',
        onSelect: () => {
          closePalette();
          onNavigate('/settings/skills');
        },
      });
    }

    for (const sop of remoteData.sops) {
      const label = language === 'en' && sop.nameEn ? sop.nameEn : sop.name;
      const desc = language === 'en' && sop.descriptionEn ? sop.descriptionEn : sop.description;
      out.push({
        id: `sop:${sop.id}`,
        scope: 'ai',
        kind: 'ai',
        label,
        subtitle: [t.stepsCount(sop.stepCount), desc].filter(Boolean).join(' · '),
        section: t.aiSection,
        icon: 'settings-sops',
        keywords: `${sop.name} ${sop.nameEn} ${sop.description} sop workflow`,
        badge: sop.isDefault ? t.defaultBadge : t.sopBadge,
        badgeTone: sop.isDefault ? 'accent' : 'muted',
        onSelect: () => {
          closePalette();
          onNavigate('/settings/sops');
        },
      });
    }

    for (const node of remoteData.nodes) {
      const online = node.status === 'online';
      out.push({
        id: `node:${node.id}`,
        scope: 'ai',
        kind: 'ai',
        label: node.name,
        subtitle: [node.platform, node.id].filter(Boolean).join(' · '),
        section: t.aiSection,
        icon: 'nodes',
        keywords: `${node.name} ${node.id} ${node.platform} node`,
        badge: online ? t.onlineBadge : t.offlineBadge,
        badgeTone: online ? 'success' : 'muted',
        onSelect: () => {
          closePalette();
          onNavigate('/nodes');
        },
      });
    }

    for (const plugin of remoteData.plugins) {
      const active = plugin.state === 'active';
      out.push({
        id: `plugin:${plugin.id}`,
        scope: 'ai',
        kind: 'ai',
        label: plugin.name,
        subtitle: [plugin.version ? `v${plugin.version}` : '', plugin.id].filter(Boolean).join(' · '),
        section: t.aiSection,
        icon: 'plugin-market',
        keywords: `${plugin.name} ${plugin.id} ${plugin.version} plugin`,
        badge: active ? t.activeBadge : t.pluginBadge,
        badgeTone: active ? 'success' : 'muted',
        onSelect: () => {
          closePalette();
          onNavigate('/plugin-market');
        },
      });
    }

    return out;
  }, [
    remoteData.models,
    remoteData.mcpServers,
    remoteData.skills,
    remoteData.sops,
    remoteData.nodes,
    remoteData.plugins,
    language,
    t,
    closePalette,
    onNavigate,
  ]);

  /* 5. 快捷命令条目 */
  const commandEntries = useMemo<PaletteEntry[]>(() => {
    const isDark = mode === 'dark';
    const raw: PaletteEntry[] = [
      {
        id: 'action:toggle-theme',
        scope: 'commands',
        kind: 'action',
        label: isDark ? t.switchToLight : t.switchToDark,
        section: t.quickActionsSection,
        icon: 'settings-appearance',
        keywords: '主题 浅色 深色 暗黑 夜间 日间 切换 theme dark light mode switch',
        onSelect: () => {
          closePalette();
          // 主题 / 语言是当前账号的个人偏好，切换即写回自己，不需要任何权限点。
          toggleTheme();
        },
      },
      {
        id: 'action:toggle-language',
        scope: 'commands',
        kind: 'action',
        label: language === 'zh' ? t.switchToEnglish : t.switchToChinese,
        section: t.quickActionsSection,
        icon: 'sliders',
        keywords: '语言 中文 英文 切换 language english chinese zh en i18n locale',
        onSelect: () => {
          closePalette();
          toggleLanguage();
        },
      },
    ];

    if (onOpenQuickChat) {
      raw.push({
        id: 'action:open-quickchat',
        scope: 'commands',
        kind: 'action',
        label: t.openQuickChat,
        section: t.quickActionsSection,
        icon: 'sparkles',
        keywords: '快捷对话 快捷助手 浮窗 ai 问答 quick chat drawer assistant',
        onSelect: () => {
          closePalette();
          onOpenQuickChat();
        },
      });
    }

    if (onOpenChat) {
      raw.push({
        id: 'action:open-chat',
        scope: 'commands',
        kind: 'action',
        label: t.openChat,
        section: t.quickActionsSection,
        icon: 'langgraph-chat',
        keywords: '对话 聊天 新建对话 llm ai chat assistant',
        path: '/chat',
        current: activePath === '/chat',
        badge: activePath === '/chat' ? t.currentBadge : undefined,
        badgeTone: activePath === '/chat' ? 'accent' : undefined,
        onSelect: () => {
          closePalette();
          onOpenChat();
        },
      });
    }

    if (onReturnPlatform) {
      raw.push({
        id: 'action:return-platform',
        scope: 'commands',
        kind: 'action',
        label: t.returnPlatform,
        section: t.quickActionsSection,
        icon: 'dashboard',
        keywords: '返回 平台层 首页 退出项目 platform home back workspace',
        onSelect: () => {
          closePalette();
          onReturnPlatform();
        },
      });
    }

    raw.push({
      id: 'action:copy-url',
      scope: 'commands',
      kind: 'action',
      label: t.copyPageLink,
      section: t.quickActionsSection,
      icon: 'file-text',
      keywords: '复制 链接 地址 分享 copy url link share',
      onSelect: () => {
        void copyText(window.location.href).then((ok) => {
          if (!ok) return;
          setCopiedNotice(true);
          if (copyFeedbackTimerRef.current !== null) {
            window.clearTimeout(copyFeedbackTimerRef.current);
          }
          copyFeedbackTimerRef.current = window.setTimeout(() => {
            setCopiedNotice(false);
            copyFeedbackTimerRef.current = null;
          }, 1600);
        });
        closePalette();
      },
    });

    if (onRefreshComposition) {
      raw.push({
        id: 'action:refresh-composition',
        scope: 'commands',
        kind: 'action',
        label: t.refreshPermissions,
        section: t.quickActionsSection,
        icon: 'refresh',
        keywords: '刷新 权限 菜单 重载 refresh reload permissions composition menu',
        onSelect: () => {
          closePalette();
          onRefreshComposition();
        },
      });
    }

    if (onOpenOnboarding) {
      raw.push({
        id: 'action:open-onboarding',
        scope: 'commands',
        kind: 'action',
        label: t.openOnboarding,
        section: t.quickActionsSection,
        icon: 'sparkles',
        keywords: '新手指引 新手引导 引导 指引 教程 onboarding guide help tour',
        onSelect: () => {
          closePalette();
          onOpenOnboarding();
        },
      });
    }

    if (onStartOnboardingGuide && onboardingGuideIds?.length) {
      for (const guideId of onboardingGuideIds) {
        const spec = getOperationGuide(guideId);
        if (!spec) continue;
        raw.push({
          id: `action:onboarding-guide:${guideId}`,
          scope: 'commands',
          kind: 'action',
          label: `${t.guidesTab}: ${spec.title[language]}`,
          section: t.quickActionsSection,
          icon: GUIDE_ICONS[guideId],
          keywords: `${spec.summary[language]} ${spec.keywords}`,
          onSelect: () => {
            closePalette();
            onStartOnboardingGuide(guideId);
          },
        });
      }
    }

    raw.push({
      id: 'action:change-password',
      scope: 'commands',
      kind: 'action',
      label: t.changePassword,
      section: t.quickActionsSection,
      icon: 'settings-roles',
      keywords: '修改密码 密码 凭据 账号 安全 password security account',
      onSelect: () => {
        closePalette();
        onChangePassword();
      },
    });

    if (parsed.tokens.length === 0) return raw;
    return raw
      .map((entry, idx) => ({
        entry,
        score: scoreTextMatch(parsed.tokens, entry.label, entry.keywords),
        idx,
      }))
      .filter((row) => row.score > 0)
      .sort((a, b) => b.score - a.score || a.idx - b.idx)
      .map((row) => row.entry);
  }, [
    mode,
    language,
    t,
    activePath,
    parsed.tokens,
    closePalette,
    toggleTheme,
    toggleLanguage,
    onOpenQuickChat,
    onOpenChat,
    onReturnPlatform,
    onRefreshComposition,
    onChangePassword,
    onOpenOnboarding,
    onboardingGuideIds,
    onStartOnboardingGuide,
  ]);

  /* 7. 顶栏「指引」标签条目：完整主线 + 按 4 大任务域分组的单项操作指引（带实时完成 / 跳过状态徽章） */
  const guideTabEntries = useMemo<PaletteEntry[]>(() => {
    if (!hasGuidesTab || !onboardingGuideIds?.length) return [];
    const resolveStatus = (id: string): 'todo' | 'completed' | 'skipped' => {
      const value = onboardingPrefs.steps[id];
      return value === 'completed' || value === 'skipped' ? value : 'todo';
    };
    const total = onboardingGuideIds.length;
    const completed = onboardingGuideIds.filter((id) => resolveStatus(id) === 'completed').length;
    const allDone = total > 0 && completed >= total;
    const raw: PaletteEntry[] = [];
    if (onStartFullOnboarding && total > 0) {
      raw.push({
        id: 'guide:full',
        scope: 'commands',
        kind: 'action',
        label: allDone
          ? t.guidesRestartFull
          : completed > 0
            ? t.guidesContinueFull
            : t.guidesStartFull,
        subtitle: t.guidesFullHint,
        section: t.guidesFullSection,
        icon: 'sparkles',
        badge: t.guidesProgress(completed, total),
        badgeTone: allDone ? 'success' : 'accent',
        keywords: '完整指引 新手指引 全部 重走 full onboarding guide',
        onSelect: () => {
          closePalette();
          onStartFullOnboarding();
        },
      });
    }
    if (onStartOnboardingGuide) {
      const specs = onboardingGuideIds
        .map((id) => getOperationGuide(id))
        .filter((spec): spec is NonNullable<ReturnType<typeof getOperationGuide>> => Boolean(spec));
      for (const category of orderedCategoriesForLayer(layer)) {
        const sectionLabel = GUIDE_CATEGORY_LABELS[category][language];
        for (const spec of specs) {
          if (spec.category !== category) continue;
          const status = resolveStatus(spec.id);
          raw.push({
            id: `guide:single:${spec.id}`,
            scope: 'commands',
            kind: 'action',
            label: spec.title[language],
            subtitle: spec.summary[language],
            section: sectionLabel,
            icon: GUIDE_ICONS[spec.id],
            badge:
              status === 'completed'
                ? t.guidesCompleted
                : status === 'skipped'
                  ? t.guidesSkipped
                  : undefined,
            badgeTone:
              status === 'completed' ? 'success' : status === 'skipped' ? 'muted' : undefined,
            keywords: spec.keywords,
            onSelect: () => {
              closePalette();
              onStartOnboardingGuide(spec.id);
            },
          });
        }
      }
    }
    if (parsed.tokens.length === 0) return raw;
    return raw.filter(
      (entry) =>
        scoreTextMatch(parsed.tokens, entry.label, `${entry.subtitle ?? ''} ${entry.keywords}`) > 0,
    );
  }, [
    hasGuidesTab,
    layer,
    language,
    onboardingGuideIds,
    onboardingPrefs,
    onStartFullOnboarding,
    onStartOnboardingGuide,
    t,
    parsed.tokens,
    closePalette,
  ]);

  /* 6. 最近访问条目（空词 + all 分类时置顶展示，跳过当前停留页以便一键切回上一页） */
  const recentEntries = useMemo<PaletteEntry[]>(() => {
    if (parsed.searchText || parsed.effectiveScope !== 'all' || parsed.isAskPrefix) return [];
    const allowedRoutePaths = new Set(items.map((item) => item.path));
    return recents
      .filter((item) => {
        if (item.kind === 'route') {
          return Boolean(item.path && item.path !== activePath && allowedRoutePaths.has(item.path));
        }
        return true;
      })
      .slice(0, 4)
      .map((item) => ({
        id: `recent:${item.id}`,
        scope: item.kind === 'project' ? 'projects' : item.kind === 'session' ? 'sessions' : 'pages',
        kind: 'recent',
        label: item.label,
        subtitle: item.subtitle,
        section: t.recentSection,
        icon: item.icon,
        keywords: '',
        current: item.kind === 'route' && item.path === activePath,
        badge: item.kind === 'route' && item.path === activePath ? t.currentBadge : undefined,
        badgeTone: item.kind === 'route' && item.path === activePath ? 'accent' : undefined,
        onSelect: () => {
          closePalette();
          if (item.kind === 'project' && item.projectId) {
            if (onSelectProject) {
              onSelectProject({ id: item.projectId, name: item.label, status: 'active' });
            } else {
              onNavigate(`/projects/${item.projectId}/overview`);
            }
          } else if (item.kind === 'session' && item.sessionId) {
            if (onOpenSession) onOpenSession(item.sessionId);
            else onNavigate(`/chat?session=${encodeURIComponent(item.sessionId)}`);
          } else if (item.path) {
            onNavigate(item.path);
          }
        },
      }));
  }, [
    parsed.searchText,
    parsed.effectiveScope,
    parsed.isAskPrefix,
    items,
    recents,
    t,
    activePath,
    closePalette,
    onSelectProject,
    onOpenSession,
    onNavigate,
  ]);

  /* 7. 直达 AI 问答条目 */
  const askAiEntry = useMemo<PaletteEntry | null>(() => {
    if (!onAskQuickChat && !onOpenChat) return null;
    if (!parsed.isAskPrefix && !parsed.searchText) return null;
    const prompt = parsed.searchText;
    return {
      id: 'ask:quickchat',
      scope: 'ai',
      kind: 'ask',
      label: prompt ? t.askQuickChatWith(prompt) : t.askQuickChatEmpty,
      subtitle: t.askQuickChatHint,
      section: t.askAiSection,
      icon: 'sparkles',
      keywords: '',
      badge: t.askBadge,
      badgeTone: 'accent',
      onSelect: () => {
        if (!prompt) {
          inputRef.current?.focus();
          return;
        }
        closePalette();
        if (onAskQuickChat) {
          onAskQuickChat(prompt);
        } else if (onOpenChat) {
          onOpenChat();
        }
      },
    };
  }, [onAskQuickChat, onOpenChat, parsed.isAskPrefix, parsed.searchText, t, closePalette]);

  /* 各分类计数徽章（仅在远端数据与当前检索词同步时展示远端分类计数，避免切换前缀后残留旧词计数） */
  const remoteSynced = remoteData.query.toLowerCase() === parsed.searchText.toLowerCase();
  const scopeCounts = useMemo<Record<SearchScope, number>>(() => {
    const pages = pageEntries.length;
    const projects = remoteSynced ? projectEntries.length : 0;
    const sessions = remoteSynced ? sessionEntries.length : 0;
    const ai = remoteSynced ? aiEntries.length : 0;
    const commands = commandEntries.length;
    return {
      all: pages + projects + sessions + ai + commands,
      pages,
      projects,
      sessions,
      ai,
      commands,
    };
  }, [
    remoteSynced,
    pageEntries.length,
    projectEntries.length,
    sessionEntries.length,
    aiEntries.length,
    commandEntries.length,
  ]);

  /* 按当前分类汇总最终展示列表 */
  const filtered = useMemo<PaletteEntry[]>(() => {
    if (showingGuidesTab) {
      return guideTabEntries;
    }
    if (parsed.isAskPrefix) {
      return askAiEntry ? [askAiEntry] : [];
    }

    const scope = parsed.effectiveScope;
    const hasQuery = parsed.searchText.length > 0;
    const out: PaletteEntry[] = [];

    if (scope === 'pages') {
      out.push(...pageEntries);
    } else if (scope === 'projects') {
      out.push(...projectEntries);
    } else if (scope === 'sessions') {
      out.push(...sessionEntries);
    } else if (scope === 'ai') {
      out.push(...aiEntries);
    } else if (scope === 'commands') {
      out.push(...commandEntries);
    } else if (!hasQuery) {
      // 空输入态保持聚焦克制：最近访问 → 项目层版本/仓库 → 当前层页面 → 项目/会话摘要 → 快捷命令
      out.push(...recentEntries);
      if (layer === 'project') {
        out.push(...projectEntries.filter((e) => e.kind === 'version' || e.kind === 'repo'));
      }
      out.push(...pageEntries);
      out.push(...projectEntries.filter((e) => e.kind === 'project'));
      out.push(...sessionEntries);
      out.push(...commandEntries);
    } else {
      // 有搜索词：全类命中按高相关度依次展开
      out.push(...projectEntries, ...pageEntries, ...sessionEntries, ...aiEntries, ...commandEntries);
    }

    if (askAiEntry && hasQuery) {
      out.push(askAiEntry);
    }
    return out;
  }, [
    showingGuidesTab,
    guideTabEntries,
    parsed.isAskPrefix,
    parsed.effectiveScope,
    parsed.searchText,
    askAiEntry,
    pageEntries,
    projectEntries,
    sessionEntries,
    aiEntries,
    commandEntries,
    recentEntries,
    layer,
  ]);

  const grouped = useMemo(() => groupPaletteEntries(filtered).grouped, [filtered]);

  const visibleEntries = useMemo(
    () => grouped.flatMap(([, sectionEntries]) => sectionEntries),
    [grouped],
  );

  useEffect(() => {
    setActiveIndex(0);
  }, [query, manualScope, guidesTabActive, open]);

  const clampedIndex = visibleEntries.length > 0 ? Math.min(activeIndex, visibleEntries.length - 1) : -1;
  const activeEntry = clampedIndex >= 0 ? visibleEntries[clampedIndex] : null;

  useEffect(() => {
    if (!open || !activeEntry) return;
    optionRefs.current.get(activeEntry.id)?.scrollIntoView({ block: 'nearest' });
  }, [open, activeEntry]);

  /* 对屏幕阅读器的结果数播报做 320ms 防抖，避免打字过程频繁打断 */
  useEffect(() => {
    if (!open || !parsed.searchText) {
      setLiveAnnouncement('');
      return undefined;
    }
    const timer = window.setTimeout(() => {
      setLiveAnnouncement(t.resultsSummary(visibleEntries.length));
    }, 320);
    return () => window.clearTimeout(timer);
  }, [open, parsed.searchText, visibleEntries.length, t]);

  const onInputKeyDown = (event: React.KeyboardEvent<HTMLInputElement>) => {
    if (event.key === 'Escape') {
      event.preventDefault();
      closePalette(true);
      return;
    }
    if (event.key === 'Tab' && open) {
      event.preventDefault();
      const delta: 1 | -1 = event.shiftKey ? -1 : 1;
      if (parsed.prefixLocked) {
        setQuery(parsed.searchText);
      }
      if (hasGuidesTab) {
        const tabs: Array<SearchScope | 'guides'> = [...SEARCH_SCOPES, 'guides'];
        const currentTab: SearchScope | 'guides' = showingGuidesTab
          ? 'guides'
          : parsed.prefixLocked
            ? parsed.effectiveScope
            : manualScope;
        const idx = tabs.indexOf(currentTab);
        const nextTab = tabs[(idx + delta + tabs.length) % tabs.length];
        if (nextTab === 'guides') {
          setGuidesTabActive(true);
        } else {
          setGuidesTabActive(false);
          setManualScope(nextTab);
        }
        return;
      }
      setGuidesTabActive(false);
      setManualScope((prev) => cycleSearchScope(parsed.prefixLocked ? parsed.effectiveScope : prev, delta));
      return;
    }
    if (event.key === 'ArrowDown') {
      if (!open) setOpen(true);
      if (visibleEntries.length === 0) return;
      event.preventDefault();
      setActiveIndex((prev) => (prev + 1) % visibleEntries.length);
      return;
    }
    if (event.key === 'ArrowUp') {
      if (!open) setOpen(true);
      if (visibleEntries.length === 0) return;
      event.preventDefault();
      setActiveIndex((prev) => (prev - 1 + visibleEntries.length) % visibleEntries.length);
      return;
    }
    if (event.key === 'Enter') {
      event.preventDefault();
      if (event.nativeEvent.isComposing || event.nativeEvent.keyCode === 229) return;
      activeEntry?.onSelect();
    }
  };

  const handleSelectScope = (scope: SearchScope) => {
    if (parsed.prefixLocked) {
      setQuery(parsed.searchText);
    }
    setGuidesTabActive(false);
    setManualScope(scope);
    inputRef.current?.focus();
  };

  const handleSelectGuidesTab = () => {
    if (parsed.prefixLocked) {
      setQuery(parsed.searchText);
    }
    setGuidesTabActive(true);
    inputRef.current?.focus();
  };

  let flatCursor = 0;

  return (
    <div ref={wrapRef} className={`cmdk-wrap${open ? ' is-open' : ''}`}>
      <div
        className={`cmdk-trigger${open ? ' is-open' : ''}`}
        data-onboarding="header-search"
        onClick={() => {
          if (!open) setOpen(true);
          inputRef.current?.focus();
        }}
      >
        <SearchIcon className="cmdk-trigger-icon" />
        <label className="sr-only" htmlFor={inputId}>
          {t.inputLabel}
        </label>
        <Input
          id={inputId}
          ref={inputRef}
          type="search"
          className="cmdk-inline-input"
          value={query}
          onFocus={() => {
            setRecents(readRecentVisits(userId));
            setOpen(true);
          }}
          onChange={(ev) => {
            setQuery(ev.target.value);
            if (!open) setOpen(true);
          }}
          onKeyDown={onInputKeyDown}
          placeholder={copiedNotice ? t.copiedToast : t.triggerPlaceholder}
          aria-label={t.triggerAria}
          aria-autocomplete="list"
          aria-expanded={open}
          aria-controls={open ? listboxId : undefined}
          aria-activedescendant={open && activeEntry ? `${listboxId}-${activeEntry.id}` : undefined}
          role="combobox"
          autoComplete="off"
          spellCheck={false}
        />
        {query ? (
          <Button
            htmlType="button"
            className="cmdk-clear-btn"
            aria-label={t.clearSearch}
            tabIndex={-1}
            onMouseDown={(ev) => ev.preventDefault()}
            onClick={(ev) => {
              ev.stopPropagation();
              setQuery('');
              inputRef.current?.focus();
            }}
          >
            ×
          </Button>
        ) : (
          <kbd className="cmdk-kbd" aria-hidden="true">
            {open ? 'ESC' : shortcutLabel}
          </kbd>
        )}
      </div>

      {open ? (
        <div className="cmdk-dropdown" role="region" aria-label={t.dialogAria}>
          <div className="cmdk-scope-bar" role="group" aria-label={t.scopeBarAria}>
            <div className="cmdk-scope-pills">
              {SEARCH_SCOPES.map((scope) => {
                const isActive =
                  !showingGuidesTab && !parsed.isAskPrefix && parsed.effectiveScope === scope;
                const count = scopeCounts[scope];
                return (
                  <Button
                    key={scope}
                    htmlType="button"
                    tabIndex={-1}
                    aria-pressed={isActive}
                    className={`cmdk-scope-pill${isActive ? ' is-active' : ''}`}
                    onMouseDown={(ev) => ev.preventDefault()}
                    onClick={() => handleSelectScope(scope)}
                  >
                    <span>{t.scopes[scope]}</span>
                    {count > 0 && scope !== 'all' ? (
                      <span className="cmdk-scope-count">{count}</span>
                    ) : null}
                  </Button>
                );
              })}
              {hasGuidesTab ? (
                <Button
                  key="guides"
                  htmlType="button"
                  tabIndex={-1}
                  aria-pressed={showingGuidesTab}
                  data-onboarding="palette-guides-tab"
                  className={`cmdk-scope-pill${showingGuidesTab ? ' is-active' : ''}`}
                  onMouseDown={(ev) => ev.preventDefault()}
                  onClick={handleSelectGuidesTab}
                >
                  <span>{t.guidesTab}</span>
                  {onboardingGuideIds && onboardingGuideIds.length > 0 ? (
                    <span className="cmdk-scope-count">{onboardingGuideIds.length}</span>
                  ) : null}
                </Button>
              ) : null}
            </div>
            {parsed.prefix ? (
              <span className="cmdk-prefix-chip" aria-hidden="true">
                {parsed.prefix} {t.prefixHints[parsed.prefix]}
              </span>
            ) : searching ? (
              <span className="cmdk-searching-dot" aria-hidden="true" title={t.searching} />
            ) : null}
          </div>

          <div className="cmdk-results" id={listboxId} role="listbox" aria-label={t.dialogAria}>
            {grouped.length === 0 ? (
              <div className="cmdk-empty">
                <div className="cmdk-empty-title">
                  {parsed.searchText ? t.emptyTitle(parsed.searchText) : t.searching}
                </div>
                <div className="cmdk-empty-hint">{t.emptyHint}</div>
              </div>
            ) : (
              grouped.map(([sectionTitle, sectionEntries]) => {
                const isRecentSection = sectionTitle === t.recentSection;
                return (
                  <div className="cmdk-group" key={sectionTitle} role="group" aria-label={sectionTitle}>
                    <div className="cmdk-group-head">
                      <span className="cmdk-group-title">{sectionTitle}</span>
                      {isRecentSection ? (
                        <Button
                          htmlType="button"
                          className="cmdk-group-clear"
                          tabIndex={-1}
                          onMouseDown={(ev) => ev.preventDefault()}
                          onClick={handleClearRecents}
                        >
                          {t.clearRecents}
                        </Button>
                      ) : null}
                    </div>
                    {sectionEntries.map((entry) => {
                      const entryIndex = flatCursor++;
                      const isActive = entryIndex === clampedIndex;
                      const isAsk = entry.kind === 'ask';
                      return (
                        <Button
                          key={entry.id}
                          ref={(node) => {
                            if (node) optionRefs.current.set(entry.id, node);
                            else optionRefs.current.delete(entry.id);
                          }}
                          id={`${listboxId}-${entry.id}`}
                          htmlType="button"
                          role="option"
                          tabIndex={-1}
                          aria-selected={isActive}
                          className={`cmdk-item${isActive ? ' is-active' : ''}${isAsk ? ' is-ask' : ''}`}
                          onMouseDown={(ev) => ev.preventDefault()}
                          onMouseEnter={() => setActiveIndex(entryIndex)}
                          onClick={() => entry.onSelect()}
                        >
                          <span className={`cmdk-item-icon${isAsk ? ' is-ask' : ''}`}>
                            <NavIcon id={entry.icon} />
                          </span>
                          <span className="cmdk-item-body">
                            <span className="cmdk-item-label">
                              {isAsk ? (
                                entry.label
                              ) : (
                                <HighlightedText text={entry.label} tokens={parsed.tokens} />
                              )}
                            </span>
                            {entry.subtitle ? (
                              <span className="cmdk-item-sub">
                                {isAsk ? (
                                  entry.subtitle
                                ) : (
                                  <HighlightedText text={entry.subtitle} tokens={parsed.tokens} />
                                )}
                              </span>
                            ) : null}
                          </span>
                          {entry.badge ? (
                            <span className={`cmdk-item-badge tone-${entry.badgeTone ?? 'accent'}`}>
                              {entry.badge}
                            </span>
                          ) : null}
                        </Button>
                      );
                    })}
                  </div>
                );
              })
            )}
          </div>

          <div className="cmdk-footer" aria-hidden="true">
            <span className="cmdk-footer-group">
              <span className="cmdk-footer-hint">
                <kbd className="cmdk-footer-kbd">↑↓</kbd> {t.footerNavigate}
              </span>
              <span className="cmdk-footer-hint">
                <kbd className="cmdk-footer-kbd">↵</kbd> {t.footerConfirm}
              </span>
              <span className="cmdk-footer-hint">
                <kbd className="cmdk-footer-kbd">Tab</kbd> {t.footerScope}
              </span>
              <span className="cmdk-footer-hint">
                <kbd className="cmdk-footer-kbd">Esc</kbd> {t.footerClose}
              </span>
            </span>
            <span className="cmdk-footer-prefixes ellipsis-sub">{t.footerPrefixes}</span>
          </div>

          <div className="sr-only" aria-live="polite" aria-atomic="true">
            {liveAnnouncement}
          </div>
        </div>
      ) : null}
    </div>
  );
}
