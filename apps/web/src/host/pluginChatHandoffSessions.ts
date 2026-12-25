/**
 * 插件「转交对话执行」的 handoffId → sessionId 映射（t-990，零依赖叶子模块）。
 *
 * `host.openChat` 只回 handoffId（prompt 不进 URL，会话是之后才建出来的），插件侧的
 * 「AI 拆解中」徽标点击时经 `host.openChatSession { handoffId }` 回宿主聚焦那次拆解的会话。
 * 映射在两条消费路径「因这次 handoff 建会话成功」处补记：
 * ① 快捷对话抽屉认领 handoff 后自动发送（QuickChatWidget 的 onSessionCreated）；
 * ② 回退路径 ChatPage 消费 chatHandoff 深链后自动发送（ChatPage 的 onSessionCreated）。
 * autoSend=false 只预填草稿、会话由用户之后手动发送才建出来，不记映射（徽标降级为 toast）。
 *
 * 存储在 localStorage：有界（最多 20 条，超出按记录时间淘汰最老）+ TTL（24 小时，读时惰性剔除）；
 * 登出 / 换账号经 accountScope 登记的清理钩子整表清空。读写都 fail-quiet：localStorage 不可用
 * （隐私模式 / SSR / node 测试）时不抛错，resolve 回 null。
 */

import { onAccountCleared } from './accountScope';

export const PLUGIN_CHAT_HANDOFF_SESSIONS_KEY = 'wharttest.pluginChatHandoffSessions.v1';
/** 映射条目上限：超出按 recordedAt 淘汰最老的一条（FIFO）。 */
export const PLUGIN_CHAT_HANDOFF_SESSIONS_MAX = 20;
/** 映射存活时长：超过即视为过期（插件占位早已结束，聚焦无意义）。 */
export const PLUGIN_CHAT_HANDOFF_SESSION_TTL_MS = 24 * 60 * 60 * 1000;

interface StoredEntry {
  sessionId: string;
  recordedAt: number;
}

type StoredMap = Record<string, StoredEntry>;

function readStore(): StoredMap {
  if (typeof window === 'undefined' || !window.localStorage) return {};
  try {
    const raw = window.localStorage.getItem(PLUGIN_CHAT_HANDOFF_SESSIONS_KEY);
    if (!raw) return {};
    const parsed: unknown = JSON.parse(raw);
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) return {};
    return parsed as StoredMap;
  } catch {
    return {};
  }
}

function writeStore(map: StoredMap): void {
  if (typeof window === 'undefined' || !window.localStorage) return;
  try {
    window.localStorage.setItem(PLUGIN_CHAT_HANDOFF_SESSIONS_KEY, JSON.stringify(map));
  } catch {
    /* 配额满 / 隐私模式：映射是辅助信息，写失败静默放弃 */
  }
}

function pruneExpired(map: StoredMap, now: number): StoredMap {
  const next: StoredMap = {};
  let changed = false;
  for (const [handoffId, entry] of Object.entries(map)) {
    if (entry && typeof entry.sessionId === 'string' && typeof entry.recordedAt === 'number'
      && now - entry.recordedAt < PLUGIN_CHAT_HANDOFF_SESSION_TTL_MS) {
      next[handoffId] = entry;
    } else {
      changed = true;
    }
  }
  return changed ? next : map;
}

/**
  * 建会话成功处补记映射（覆盖同 id 旧值）；`recordedAt` 仅供测试注入时钟。
  * 超过上限时按 recordedAt 淘汰最老的条目，保证键体积有界。
  */
export function recordPluginChatHandoffSession(
  handoffId: string,
  sessionId: string,
  recordedAt: number = Date.now(),
): void {
  const id = (handoffId || '').trim();
  const sid = (sessionId || '').trim();
  if (!id || !sid) return;
  const map = pruneExpired(readStore(), recordedAt);
  map[id] = { sessionId: sid, recordedAt };
  const entries = Object.entries(map).sort((a, b) => a[1].recordedAt - b[1].recordedAt);
  while (entries.length > PLUGIN_CHAT_HANDOFF_SESSIONS_MAX) {
    const oldest = entries.shift();
    if (!oldest) break;
    delete map[oldest[0]];
  }
  writeStore(map);
}

/** 按 handoffId 取会话 id：过期 / 未知 / 存储不可用一律 null（调用方转成可读错误）。 */
export function resolvePluginChatHandoffSession(handoffId: string): string | null {
  const id = (handoffId || '').trim();
  if (!id) return null;
  const hit = pruneExpired(readStore(), Date.now())[id];
  return hit ? hit.sessionId : null;
}

/** 测试隔离 / 登出清理。 */
export function clearPluginChatHandoffSessions(): void {
  if (typeof window === 'undefined' || !window.localStorage) return;
  try {
    window.localStorage.removeItem(PLUGIN_CHAT_HANDOFF_SESSIONS_KEY);
  } catch {
    /* 同 writeStore：静默放弃 */
  }
}

/**
  * 「聚焦会话」事件（`host.openChatSession` 命中映射时派发）：PluginIframe 派发、
  * useQuickChatEntry 监听认领——抽屉可用时 preventDefault 并聚焦该会话，没人认领则
  * PluginIframe 回退跳 `/app/chat?session=<sessionId>`（旧深链行为）。
  */
export const QUICK_CHAT_FOCUS_SESSION_EVENT = 'wharttest:quickchat-focus-session';

export function dispatchQuickChatFocusSessionEvent(sessionId: string): boolean {
  if (typeof window === 'undefined' || typeof window.dispatchEvent !== 'function') return false;
  const event = new CustomEvent<{ sessionId: string }>(QUICK_CHAT_FOCUS_SESSION_EVENT, {
    detail: { sessionId },
    cancelable: true,
  });
  window.dispatchEvent(event);
  return event.defaultPrevented;
}

// 登出 / 换账号整表清空（模块加载时登记，与 chatEventStream 等同一登记方式）。
onAccountCleared(clearPluginChatHandoffSessions);
