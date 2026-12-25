/**
 * 对话消息流向上滚动分页与合并纯函数（零依赖叶子模块，apps/web/tests 可用 node:test 直接驱动）。
 */
import type { ChatMessage, ChatSessionDetail } from './ChatPage.types';

/** 首屏及每次向上翻页拉取的历史消息条数。 */
export const CHAT_MESSAGE_PAGE_SIZE = 40;

/** 滚动条距顶部小于等于该阈值（px）时自动触发加载更早一页。 */
export const LOAD_OLDER_TOP_THRESHOLD_PX = 80;

/**
 * 将更早一页历史消息前置合并到当前已渲染消息列表，按消息 id 去重并保持时间顺序。
 */
export function mergePrependedMessages(
  older: readonly ChatMessage[],
  current: readonly ChatMessage[],
): ChatMessage[] {
  if (older.length === 0) return [...current];
  const existingIds = new Set(current.map((msg) => msg.id));
  const uniqueOlder = older.filter((msg) => !existingIds.has(msg.id));
  if (uniqueOlder.length === 0) return [...current];
  return [...uniqueOlder, ...current];
}

/**
 * 合并同一会话的新详情快照（尾部刷新 / 流式完成 / 主动推送）：
 * - 当 `incoming` 是后端分页返回（`hasMore === true`）且与当前已加载列表重叠时，
 *   保留用户之前已经向上翻阅过的更早前缀，不回退截断为仅 40 条；
 * - 当 `prev` 已分页截断（`prev.hasMore === true`）而 `incoming` 是写接口返回的全量会话
 *   （`hasMore === undefined`）时，保持当前已加载的视窗起点，避免把数百条历史一次性灌进 DOM。
 */
export function mergeUpdatedTailDetail(
  prev: ChatSessionDetail | null,
  incoming: ChatSessionDetail,
): ChatSessionDetail {
  const incomingMsgs = Array.isArray(incoming.messages) ? incoming.messages : [];
  const nextTurnIndex = incoming.turnIndex ?? prev?.turnIndex;
  const nextTotalTurns = incoming.totalTurns ?? prev?.totalTurns;
  const nextLatestTurnTitle = incoming.latestTurnTitle ?? prev?.latestTurnTitle;

  if (!prev || prev.id !== incoming.id) {
    return {
      ...incoming,
      messages: incomingMsgs,
      totalMessages: incoming.totalMessages ?? incomingMsgs.length,
      hasMore: Boolean(incoming.hasMore),
      oldestMessageId: incoming.oldestMessageId ?? incomingMsgs[0]?.id ?? null,
      turnIndex: incoming.turnIndex,
      totalTurns: incoming.totalTurns,
      latestTurnTitle: incoming.latestTurnTitle,
    };
  }

  const prevMsgs = Array.isArray(prev.messages) ? prev.messages : [];

  // 情况 1：写接口（send / stream done / wakeup run）返回未显式声明 hasMore 的完整会话，
  // 而前端当前处于分页截断态（prev.hasMore === true）——沿用当前最早已加载消息作起点，保持 DOM 轻量。
  if (incoming.hasMore === undefined && prev.hasMore && prevMsgs.length > 0) {
    const anchorId = prevMsgs[0].id;
    const anchorIdx = incomingMsgs.findIndex((msg) => msg.id === anchorId);
    if (anchorIdx > 0) {
      const sliced = incomingMsgs.slice(anchorIdx);
      return {
        ...incoming,
        messages: sliced,
        hasMore: true,
        oldestMessageId: sliced[0]?.id ?? null,
        totalMessages: incomingMsgs.length,
        turnIndex: nextTurnIndex,
        totalTurns: nextTotalTurns,
        latestTurnTitle: nextLatestTurnTitle,
      };
    }
    return {
      ...incoming,
      messages: incomingMsgs,
      hasMore: false,
      oldestMessageId: incomingMsgs[0]?.id ?? null,
      totalMessages: incomingMsgs.length,
      turnIndex: nextTurnIndex,
      totalTurns: nextTotalTurns,
      latestTurnTitle: nextLatestTurnTitle,
    };
  }

  // 情况 2：incoming 属于尾部页，保留 prev 中位于 incoming 首条重叠消息之前的已加载历史前缀。
  if (prevMsgs.length > 0 && incomingMsgs.length > 0) {
    const incomingIds = new Set(incomingMsgs.map((msg) => msg.id));
    const firstOverlapIdx = prevMsgs.findIndex((msg) => incomingIds.has(msg.id));
    if (firstOverlapIdx > 0) {
      const olderPrefix = prevMsgs.slice(0, firstOverlapIdx);
      const merged = [...olderPrefix, ...incomingMsgs];
      const total = Math.max(incoming.totalMessages ?? merged.length, merged.length);
      const hasMore =
        prev.hasMore === false ? false : Boolean(incoming.hasMore ?? prev.hasMore) && merged.length < total;
      return {
        ...incoming,
        messages: merged,
        totalMessages: total,
        hasMore,
        oldestMessageId: merged[0]?.id ?? null,
        turnIndex: nextTurnIndex,
        totalTurns: nextTotalTurns,
        latestTurnTitle: nextLatestTurnTitle,
      };
    }
  }

  const total = Math.max(incoming.totalMessages ?? incomingMsgs.length, incomingMsgs.length);
  return {
    ...incoming,
    messages: incomingMsgs,
    totalMessages: total,
    hasMore: Boolean(incoming.hasMore) && incomingMsgs.length < total,
    oldestMessageId: incoming.oldestMessageId ?? incomingMsgs[0]?.id ?? null,
    turnIndex: nextTurnIndex,
    totalTurns: nextTotalTurns,
    latestTurnTitle: nextLatestTurnTitle,
  };
}

/**
 * 判断本轮渲染是否在前部插入了更早消息：
 * 只要上一帧首条消息 `prevFirstId` 仍存在于列表中且下标严格大于 0，即视为前置加载。
 */
export function detectPrependedMessages(
  prevFirstId: string | null,
  messages: readonly Pick<ChatMessage, 'id'>[],
): boolean {
  if (!prevFirstId || messages.length === 0) return false;
  const idx = messages.findIndex((msg) => msg.id === prevFirstId);
  return idx > 0;
}

/**
 * 前置加载更早消息后，计算补偿后的 `scrollTop`，使视口停留在同一条消息的同一像素位置。
 */
export function computePrependScrollTop(
  prevScrollTop: number,
  prevScrollHeight: number,
  nextScrollHeight: number,
): number {
  const delta = Math.max(0, nextScrollHeight - prevScrollHeight);
  return Math.max(0, prevScrollTop + delta);
}
