/**
 * 主会话（Main Session）纯逻辑工具：零 React / DOM 依赖，供 ChatPage 与 QuickChatWidget 共用。
 */
import type { Language } from '../../host/ThemeProvider';
import type { ChatSessionSummary, ChatTurnIndexItem } from './ChatPage.types';

const DEFAULT_MAIN_TITLES = new Set(['主会话', 'Main Session', 'Main session']);

/** 主会话默认标题按界面语言展示；用户自定义标题保持原样。 */
export function localizeDefaultMainTitle(
  rawTitle: string | null | undefined,
  language: Language,
): string {
  const raw = (rawTitle || '').trim();
  if (!raw) return language === 'en' ? 'New chat' : '新对话';
  if (DEFAULT_MAIN_TITLES.has(raw)) return language === 'en' ? 'Main Session' : '主会话';
  return raw;
}

/** 判断主会话是否已被用户显式自定义重命名（非默认占位名）。 */
export function hasCustomMainTitle(
  session: Pick<ChatSessionSummary, 'title' | 'kind' | 'deletable'> | null | undefined,
): boolean {
  if (!session || !isMainSession(session)) return false;
  const raw = (session.title || '').trim();
  return Boolean(raw) && !DEFAULT_MAIN_TITLES.has(raw);
}

/** 判断会话是否为不可删除的常驻主会话。 */
export function isMainSession(session: Pick<ChatSessionSummary, 'kind' | 'deletable'> | null | undefined): boolean {
  if (!session) return false;
  return session.kind === 'main' || session.deletable === false;
}

/** 仅普通专题会话允许删除；主会话始终不可删除。 */
export function canDeleteSession(session: Pick<ChatSessionSummary, 'kind' | 'deletable'> | null | undefined): boolean {
  return Boolean(session) && !isMainSession(session);
}

/** 将会话列表拆分为「置顶主会话」与「按时间分组的普通会话」。 */
export function partitionMainSession<T extends Pick<ChatSessionSummary, 'kind' | 'deletable'>>(
  sessions: readonly T[],
): { mainSession: T | null; topicSessions: T[] } {
  let mainSession: T | null = null;
  const topicSessions: T[] = [];
  for (const item of sessions) {
    if (!mainSession && isMainSession(item)) {
      mainSession = item;
    } else {
      topicSessions.push(item);
    }
  }
  return { mainSession, topicSessions };
}

/**
 * 首次打开对话页或快捷对话时的默认选中策略：
 * 1) 优先恢复上次活跃且仍在列表中的会话；
 * 2) 否则默认落到用户常驻主会话；
 * 3) 若主会话不在列表（如搜索过滤态），回退到第一条会话。
 */
export function pickInitialSession<T extends Pick<ChatSessionSummary, 'id' | 'kind' | 'deletable'>>(
  sessions: readonly T[],
  preferredId?: string | null,
): T | null {
  if (sessions.length === 0) return null;
  if (preferredId) {
    const preferred = sessions.find((item) => item.id === preferredId);
    if (preferred) return preferred;
  }
  const main = sessions.find((item) => isMainSession(item));
  return main ?? sessions[0] ?? null;
}

/**
 * 主会话标题展示规则：
 * 1) 用户手动重命名过 -> 尊重自定义标题；
 * 2) 已有对话轮次（`latestTurnTitle` 或实时传入的 `liveTurnTitle`）-> 直接动态显示最新小点话题；
 * 3) 完全空白主会话 -> 回落中英自适应默认名（`主会话` / `Main Session`）。
 */
export function formatSessionDisplayTitle(
  session: Pick<ChatSessionSummary, 'title' | 'kind' | 'deletable' | 'latestTurnTitle'> | null | undefined,
  language: Language,
  liveTurnTitle?: string | null,
): string {
  if (!session) return language === 'en' ? 'New chat' : '新对话';
  const raw = (session.title || '').trim();
  if (isMainSession(session)) {
    if (raw && !DEFAULT_MAIN_TITLES.has(raw)) return raw;
    const dynamic = (liveTurnTitle ?? session.latestTurnTitle ?? '').trim();
    if (dynamic) return dynamic;
    return localizeDefaultMainTitle(raw, language);
  }
  return localizeDefaultMainTitle(raw, language);
}

export interface MainSessionHeaderDisplay {
  title: string;
  subtitle: string | null;
  proactiveTag: string | null;
}

/**
 * 解析主会话中栏顶栏展示内容：
 * - 去掉多余的「主会话」标签与「长期主会话」占位副标；
 * - 存在当前高亮小点（`activeTurn`）时，主标题直接随小点动态切换，副行展示克制的 `N / Total · 时间`；
 * - 若用户手动重命名过主会话，在副行最前轻带自定义名，不抢主标题。
 */
export function resolveMainSessionHeader(options: {
  session: Pick<ChatSessionSummary, 'title' | 'kind' | 'deletable' | 'latestTurnTitle'> | null | undefined;
  activeTurn: ChatTurnIndexItem | null;
  totalTurns: number;
  language: Language;
}): MainSessionHeaderDisplay {
  const { session, activeTurn, totalTurns, language } = options;
  const isEn = language === 'en';

  if (activeTurn) {
    let title = (activeTurn.title || '').trim();
    if (!title) {
      if (activeTurn.kind === 'proactive') {
        title = isEn ? 'Proactive update' : '主动推送';
      } else if ((activeTurn.imageCount ?? 0) > 0) {
        const count = activeTurn.imageCount ?? 1;
        title = isEn ? (count > 1 ? `[${count} images]` : '[Image]') : count > 1 ? `[图片 ×${count}]` : '[图片]';
      } else {
        title = isEn ? `Turn ${activeTurn.index}` : `第 ${activeTurn.index} 轮对话`;
      }
    }

    const effectiveTotal = Math.max(totalTurns, activeTurn.index);
    const parts: string[] = [];
    if (hasCustomMainTitle(session)) {
      parts.push((session?.title || '').trim());
    }
    if (effectiveTotal > 0) {
      parts.push(isEn ? `${activeTurn.index} of ${effectiveTotal}` : `${activeTurn.index} / ${effectiveTotal}`);
    }
    const timeText = (activeTurn.time || '').trim();
    if (timeText) {
      parts.push(timeText);
    }

    return {
      title,
      subtitle: parts.length > 0 ? parts.join(' · ') : null,
      proactiveTag: activeTurn.kind === 'proactive' ? (isEn ? 'Proactive' : '主动推送') : null,
    };
  }

  return {
    title: formatSessionDisplayTitle(session, language),
    subtitle: null,
    proactiveTag: null,
  };
}
