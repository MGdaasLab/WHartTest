/**
 * 零依赖实时事件解析与未读角标格式化纯函数，便于直接单测。
 */
import type { ChatLiveEvent } from './ChatPage.types';

export function formatUnreadBadge(count: number): string {
  const n = Math.max(0, Math.floor(Number(count) || 0));
  if (n <= 0) return '';
  return n > 99 ? '99+' : String(n);
}

export function parseLiveEventLine(line: string): ChatLiveEvent | null {
  if (!line.startsWith('data:')) return null;
  const raw = line.slice(5).trim();
  if (!raw) return null;
  try {
    const parsed = JSON.parse(raw) as ChatLiveEvent;
    if (parsed && typeof parsed === 'object' && typeof parsed.type === 'string') {
      return parsed;
    }
  } catch {
    /* 忽略非 JSON 心跳或残片 */
  }
  return null;
}

/**
 * 事件落在哪个会话：唤醒运行 / 主动消息事件带 sessionId 时按它定位未读；
 * 旧事件没有 sessionId → null，沿用「只给主会话计数」的旧逻辑。
 */
export function resolveLiveEventSessionId(event: Pick<ChatLiveEvent, 'sessionId'>): string | null {
  const id = typeof event.sessionId === 'string' ? event.sessionId.trim() : '';
  return id || null;
}

/**
 * 唤醒运行是否已把一条新消息落进会话：只有 succeeded 的运行会产生消息，
 * 运行中 / 失败 / 跳过都不该给目标会话加未读。
 */
export function isWakeupRunDelivered(event: Pick<ChatLiveEvent, 'type' | 'run'>): boolean {
  return event.type === 'wakeup_run_updated' && event.run?.status === 'succeeded';
}

/**
 * `plugin_data_changed`（服务端 AI 任务回合里的写工具落库）要唤醒的插件 id；
 * 不是这类事件、或事件没带插件 id 时为 null。
 */
export function pluginDataChangedTarget(
  event: Pick<ChatLiveEvent, 'type' | 'pluginId'>,
): string | null {
  if (event.type !== 'plugin_data_changed') return null;
  return typeof event.pluginId === 'string' && event.pluginId.trim() ? event.pluginId.trim() : null;
}
