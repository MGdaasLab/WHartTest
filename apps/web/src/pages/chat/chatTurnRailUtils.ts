/**
 * 对话左侧轮次导轨（Turn Rail）纯函数模块（零依赖叶子模块，apps/web/tests 可用 node:test 直接驱动）。
 * 负责实时合并服务端全量 turnIndex 与流式/待落库消息、解析当前视口高亮轮次，以及计算悬停预览卡视口安全坐标。
 */
import type { ChatMessage, ChatSessionDetail, ChatTurnIndexItem } from './ChatPage.types';

export const TURN_RAIL_MIN_TURNS = 2;
export const TURN_HOVERCARD_EDGE_MARGIN = 16;
export const TURN_HOVERCARD_GAP = 12;

export interface TurnAnchorRect {
  top: number;
  right: number;
  bottom: number;
  left: number;
}

export interface TurnViewportEntry {
  id: string;
  top: number;
  bottom: number;
}

export function stripTurnExcerpt(raw: string, maxLen: number): string {
  const cleaned = String(raw ?? '')
    .replace(/```[^\n]*/g, ' ')
    .replace(/!\[([^\]]*)\]\([^)]*\)/g, '$1')
    .replace(/\[([^\]]+)\]\([^)]*\)/g, '$1')
    .replace(/^[ \t]*(?:#{1,6}[ \t]+|>[ \t]*)/gm, '')
    .replace(/[`*_~]+/g, '')
    .replace(/\s+/g, ' ')
    .trim();
  if (!cleaned) return '';
  if (cleaned.length <= maxLen) return cleaned;
  return `${cleaned.slice(0, Math.max(1, maxLen - 1)).trimEnd()}…`;
}

function fallbackReplyExcerpt(msg: ChatMessage): string {
  const thinking = stripTurnExcerpt(msg.thinking ?? '', 140);
  if (thinking) return thinking;
  if (Array.isArray(msg.toolCalls) && msg.toolCalls.length > 0) {
    const names = msg.toolCalls
      .slice(0, 3)
      .map((tc) => (tc.name || tc.tool || '').trim())
      .filter(Boolean);
    if (names.length > 0) return names.join(', ');
  }
  return '';
}

/** 从已加载的消息列表中推导轮次目录（用于无服务端 turnIndex 的旧快照或局部回退）。 */
export function deriveTurnsFromMessages(messages: readonly ChatMessage[]): ChatTurnIndexItem[] {
  const turns: ChatTurnIndexItem[] = [];
  let currentUserTurn: ChatTurnIndexItem | null = null;

  for (const msg of messages) {
    if (!msg?.id) continue;
    if (msg.role === 'user') {
      const imageCount = Array.isArray(msg.images) ? msg.images.length : 0;
      const entry: ChatTurnIndexItem = {
        id: msg.id,
        replyId: null,
        index: turns.length + 1,
        kind: 'turn',
        title: stripTurnExcerpt(msg.content, 80),
        preview: '',
        time: msg.time ?? '',
        ...(imageCount > 0 ? { imageCount } : {}),
      };
      turns.push(entry);
      currentUserTurn = entry;
      continue;
    }

    if (msg.proactive) {
      currentUserTurn = null;
      const preview = stripTurnExcerpt(msg.content, 160) || fallbackReplyExcerpt(msg);
      turns.push({
        id: msg.id,
        replyId: msg.id,
        index: turns.length + 1,
        kind: 'proactive',
        title: stripTurnExcerpt(msg.wakeupName || msg.triggerSummary || '', 80),
        preview,
        time: msg.time ?? '',
      });
      continue;
    }

    if (currentUserTurn) {
      currentUserTurn.replyId = msg.id;
      const preview = stripTurnExcerpt(msg.content, 160) || fallbackReplyExcerpt(msg);
      if (preview) currentUserTurn.preview = preview;
      if (msg.time) currentUserTurn.time = msg.time;
    }
  }

  return turns;
}

/**
 * 合并服务端全量 `detail.turnIndex` 与前端正在发送/流式生成的最新一轮，
 * 使轮次导轨在跨页、发送中和流式输出期间始终与实际对话实时一致。
 */
export function buildLiveTurnIndex(
  detail: ChatSessionDetail | null,
  pendingUser: ChatMessage | null,
  streamingMessage: ChatMessage | null,
): { items: ChatTurnIndexItem[]; totalTurns: number } {
  const serverItems = Array.isArray(detail?.turnIndex) ? detail.turnIndex : null;
  const baseItems: ChatTurnIndexItem[] =
    serverItems && (serverItems.length > 0 || (detail?.messages?.length ?? 0) === 0)
      ? serverItems.map((item) => ({ ...item }))
      : deriveTurnsFromMessages(detail?.messages ?? []);

  let totalTurns = Math.max(detail?.totalTurns ?? baseItems.length, baseItems.length);

  if (pendingUser?.id && !baseItems.some((item) => item.id === pendingUser.id)) {
    totalTurns += 1;
    const imageCount = Array.isArray(pendingUser.images) ? pendingUser.images.length : 0;
    baseItems.push({
      id: pendingUser.id,
      replyId: streamingMessage?.id ?? null,
      index: totalTurns,
      kind: 'turn',
      title: stripTurnExcerpt(pendingUser.content, 80),
      preview: streamingMessage
        ? stripTurnExcerpt(streamingMessage.content, 160) || fallbackReplyExcerpt(streamingMessage)
        : '',
      time: streamingMessage?.time || pendingUser.time || '',
      ...(imageCount > 0 ? { imageCount } : {}),
    });
  } else if (streamingMessage?.id && baseItems.length > 0) {
    const last = baseItems[baseItems.length - 1];
    if (last.kind === 'turn' && (!last.replyId || last.replyId === streamingMessage.id)) {
      last.replyId = streamingMessage.id;
      const livePreview =
        stripTurnExcerpt(streamingMessage.content, 160) || fallbackReplyExcerpt(streamingMessage);
      if (livePreview) last.preview = livePreview;
      if (streamingMessage.time) last.time = streamingMessage.time;
    }
  }

  return { items: baseItems, totalTurns };
}

/**
 * 根据滚动视口内已渲染轮次锚点的垂直位置，确定当前应高亮的轮次 id：
 * - 若滚到底部（`atBottom === true`），直接高亮最后一轮；
 * - 否则选取阅读焦点线（容器顶部向下 28%，最大 120px）处或之上最近的一轮；
 * - 若全部已渲染轮次都在焦点线下方，则高亮首个可见轮次。
 */
export function resolveActiveTurnId(
  turns: readonly Pick<ChatTurnIndexItem, 'id'>[],
  entries: readonly TurnViewportEntry[],
  viewportTop: number,
  viewportHeight: number,
  atBottom = false,
): string | null {
  if (turns.length === 0) return null;
  if (atBottom) return turns[turns.length - 1].id;
  if (entries.length === 0) return turns[turns.length - 1].id;

  const focusLine = viewportTop + Math.min(48, Math.max(24, viewportHeight * 0.12));
  let candidate: string | null = null;

  for (const entry of entries) {
    if (entry.top <= focusLine) {
      candidate = entry.id;
    } else {
      break;
    }
  }

  if (candidate) return candidate;
  const firstVisible = entries.find((entry) => entry.bottom >= viewportTop);
  return firstVisible?.id ?? entries[0].id;
}

/**
 * 计算轮次悬停预览卡的固定视口坐标：
 * 紧贴圆点右侧 `12px`，垂直居中于圆点并严格夹紧在 `[16px, viewportHeight - cardHeight - 16px]` 之内。
 */
export function computeTurnPopoverPosition(
  anchorRect: TurnAnchorRect,
  cardWidth: number,
  cardHeight: number,
  viewportWidth: number,
  viewportHeight: number,
): { left: number; top: number } {
  const safeWidth = Math.max(0, cardWidth);
  const safeHeight = Math.max(0, cardHeight);
  const maxLeft = Math.max(TURN_HOVERCARD_EDGE_MARGIN, viewportWidth - safeWidth - TURN_HOVERCARD_EDGE_MARGIN);
  const preferredLeft = anchorRect.right + TURN_HOVERCARD_GAP;
  const left = Math.max(TURN_HOVERCARD_EDGE_MARGIN, Math.min(preferredLeft, maxLeft));

  const anchorMidY = (anchorRect.top + anchorRect.bottom) / 2;
  const maxTop = Math.max(TURN_HOVERCARD_EDGE_MARGIN, viewportHeight - safeHeight - TURN_HOVERCARD_EDGE_MARGIN);
  const preferredTop = anchorMidY - safeHeight / 2;
  const top = Math.max(TURN_HOVERCARD_EDGE_MARGIN, Math.min(preferredTop, maxTop));

  return {
    left: Math.round(left),
    top: Math.round(top),
  };
}
