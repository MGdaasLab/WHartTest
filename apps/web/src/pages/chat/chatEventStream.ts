/**
 * 实时 SSE 事件通道与未读 Store。
 *
 * - 全页对话（ChatPage）与全局快捷对话（QuickChatWidget）共享同一条 `/api/v1/chat/events` 连接；
 * - 未读分两层：主会话的全局计数（快捷对话角标沿用）+ 按 sessionId 的会话级未读表（会话列表角标）；
 *   带 sessionId 的事件两层都按会话定位，没有 sessionId 的旧事件仍只动主会话的全局计数；
 * - 账号切换或登出时经 `onAccountCleared` 立即中断旧连接并清零未读；
 * - 断线采用有界指数退避重连，遇到 401/403 立即停止重连等待重新登录。
 */
import { useEffect, useState } from 'react';
import { onAccountCleared } from '../../host/accountScope';
import { schedulePluginDataChanged } from '../../host/pluginDataChanges';
import { getToken } from '../../lib/api';
import { chatApi } from './ChatPage.api';
import type { ChatLiveEvent } from './ChatPage.types';
import {
  formatUnreadBadge,
  parseLiveEventLine,
  pluginDataChangedTarget,
  resolveLiveEventSessionId,
} from './chatLiveEvents';

export { formatUnreadBadge, parseLiveEventLine };

type EventListener = (event: ChatLiveEvent) => void;
type UnreadListener = (count: number) => void;
type SessionUnreadListener = (next: ReadonlyMap<string, number>) => void;

function cleanCount(raw: unknown): number {
  return Math.max(0, Math.floor(Number(raw) || 0));
}

const INITIAL_RETRY_MS = 1_500;
const MAX_RETRY_MS = 30_000;

class ChatLiveEventStore {
  private eventListeners = new Set<EventListener>();
  private unreadListeners = new Set<UnreadListener>();
  private unreadCount = 0;
  private sessionUnreadListeners = new Set<SessionUnreadListener>();
  /** 会话级未读表：每次变化换新 Map 实例，React 以引用判定重渲染。 */
  private sessionUnreads: ReadonlyMap<string, number> = new Map();
  /** 种子读取拿到的主会话 id：主会话的事件同时驱动全局未读计数。 */
  private mainSessionId: string | null = null;
  private seeded = false;
  private controller: AbortController | null = null;
  private retryTimer: number | null = null;
  private retryDelayMs = INITIAL_RETRY_MS;
  private generation = 0;

  getUnreadCount(): number {
    return this.unreadCount;
  }

  /** 主会话全局计数（快捷对话角标）；同步镜像进会话级未读表，两处角标不会各说各话。 */
  setUnreadCount(next: number): void {
    const clean = cleanCount(next);
    if (this.mainSessionId) this.setSessionUnread(this.mainSessionId, clean);
    if (clean === this.unreadCount) return;
    this.unreadCount = clean;
    for (const listener of [...this.unreadListeners]) {
      listener(clean);
    }
  }

  getSessionUnreads(): ReadonlyMap<string, number> {
    return this.sessionUnreads;
  }

  setSessionUnread(sessionId: string, next: number): void {
    const id = sessionId.trim();
    if (!id) return;
    const clean = cleanCount(next);
    if (this.sessionUnreads.get(id) === clean) return;
    const nextMap = new Map(this.sessionUnreads);
    nextMap.set(id, clean);
    this.sessionUnreads = nextMap;
    for (const listener of [...this.sessionUnreadListeners]) {
      listener(nextMap);
    }
  }

  /** 事件没有带未读数、但运行确实落了一条消息时，在本地计数上加一。 */
  bumpSessionUnread(sessionId: string): void {
    this.setSessionUnread(sessionId, (this.sessionUnreads.get(sessionId) ?? 0) + 1);
  }

  subscribeSessionUnreads(listener: SessionUnreadListener): () => void {
    this.sessionUnreadListeners.add(listener);
    this.ensureConnected();
    this.seedUnreadOnce();
    return () => {
      this.sessionUnreadListeners.delete(listener);
      this.teardownIfIdle();
    };
  }

  subscribeUnread(listener: UnreadListener): () => void {
    this.unreadListeners.add(listener);
    this.ensureConnected();
    this.seedUnreadOnce();
    return () => {
      this.unreadListeners.delete(listener);
      this.teardownIfIdle();
    };
  }

  subscribeEvents(listener: EventListener): () => void {
    this.eventListeners.add(listener);
    this.ensureConnected();
    this.seedUnreadOnce();
    return () => {
      this.eventListeners.delete(listener);
      this.teardownIfIdle();
    };
  }

  reset(): void {
    this.generation += 1;
    this.seeded = false;
    if (this.retryTimer !== null) {
      window.clearTimeout(this.retryTimer);
      this.retryTimer = null;
    }
    if (this.controller) {
      this.controller.abort();
      this.controller = null;
    }
    this.retryDelayMs = INITIAL_RETRY_MS;
    this.mainSessionId = null;
    this.setUnreadCount(0);
    if (this.sessionUnreads.size > 0) {
      this.sessionUnreads = new Map();
      for (const listener of [...this.sessionUnreadListeners]) {
        listener(this.sessionUnreads);
      }
    }
  }

  private hasListeners(): boolean {
    return (
      this.eventListeners.size > 0 ||
      this.unreadListeners.size > 0 ||
      this.sessionUnreadListeners.size > 0
    );
  }

  private teardownIfIdle(): void {
    if (this.hasListeners()) return;
    this.generation += 1;
    if (this.retryTimer !== null) {
      window.clearTimeout(this.retryTimer);
      this.retryTimer = null;
    }
    if (this.controller) {
      this.controller.abort();
      this.controller = null;
    }
  }

  private seedUnreadOnce(): void {
    if (this.seeded || typeof window === 'undefined') return;
    this.seeded = true;
    const gen = this.generation;
    chatApi
      .getMainSession({ summaryOnly: true })
      .then((sess) => {
        if (gen !== this.generation) return;
        this.mainSessionId = sess.id || null;
        this.setUnreadCount(Number(sess.unreadCount ?? 0));
      })
      .catch(() => {
        if (gen === this.generation) this.seeded = false;
      });
  }

  private ensureConnected(): void {
    if (typeof window === 'undefined' || typeof fetch !== 'function') return;
    if (this.controller || this.retryTimer !== null || !this.hasListeners()) return;
    const gen = this.generation;
    const ctrl = new AbortController();
    this.controller = ctrl;
    void this.runStream(ctrl, gen);
  }

  private scheduleReconnect(gen: number): void {
    if (gen !== this.generation || !this.hasListeners()) return;
    if (this.retryTimer !== null) return;
    const delay = this.retryDelayMs;
    this.retryDelayMs = Math.min(MAX_RETRY_MS, Math.round(this.retryDelayMs * 1.8));
    this.retryTimer = window.setTimeout(() => {
      this.retryTimer = null;
      if (gen === this.generation && this.hasListeners()) {
        this.ensureConnected();
      }
    }, delay);
  }

  private dispatch(evt: ChatLiveEvent): void {
    // 服务端 AI 任务回合里的写工具落库（没有浏览器订阅那条回合流时的刷新通道）：转成宿主窗口事件，
    // PluginIframe 订阅后经桥唤醒对应插件页重拉。与会话 / 未读无关，任何页面都处理。
    const changedPlugin = pluginDataChangedTarget(evt);
    if (changedPlugin) schedulePluginDataChanged(changedPlugin, 'ai_job_tool');
    if (typeof evt.unreadCount === 'number') {
      const sessionId = resolveLiveEventSessionId(evt);
      if (sessionId) this.setSessionUnread(sessionId, evt.unreadCount);
      // 旧事件没有 sessionId：仍是主会话的未读；带主会话 id 的事件两层都要更新。
      if (!sessionId || sessionId === this.mainSessionId) this.setUnreadCount(evt.unreadCount);
    }
    for (const listener of [...this.eventListeners]) {
      listener(evt);
    }
  }

  private async runStream(ctrl: AbortController, gen: number): Promise<void> {
    try {
      const headers = new Headers({ Accept: 'text/event-stream' });
      const token = getToken();
      if (token) headers.set('Authorization', `Bearer ${token}`);
      const res = await fetch('/api/v1/chat/events', {
        method: 'GET',
        credentials: 'include',
        headers,
        signal: ctrl.signal,
      });
      if (res.status === 401 || res.status === 403) {
        this.controller = null;
        return;
      }
      if (!res.ok || !res.body) {
        throw new Error(`HTTP ${res.status}`);
      }
      this.retryDelayMs = INITIAL_RETRY_MS;
      const reader = res.body.getReader();
      const decoder = new TextDecoder();
      let buffer = '';
      while (true) {
        const { done, value } = await reader.read();
        if (done) break;
        if (gen !== this.generation) return;
        buffer += decoder.decode(value, { stream: true });
        let nlIdx = buffer.indexOf('\n');
        while (nlIdx !== -1) {
          const line = buffer.slice(0, nlIdx).replace(/\r$/, '');
          buffer = buffer.slice(nlIdx + 1);
          const parsed = parseLiveEventLine(line);
          if (parsed) this.dispatch(parsed);
          nlIdx = buffer.indexOf('\n');
        }
      }
    } catch {
      /* 中断或网络抖动时走下方退避重连 */
    } finally {
      if (this.controller === ctrl) {
        this.controller = null;
      }
      if (!ctrl.signal.aborted && gen === this.generation && this.hasListeners()) {
        this.scheduleReconnect(gen);
      }
    }
  }
}

export const chatLiveStore = new ChatLiveEventStore();

onAccountCleared(() => {
  chatLiveStore.reset();
});

export function useMainSessionUnread(enabled: boolean): number {
  const [count, setCount] = useState(() => (enabled ? chatLiveStore.getUnreadCount() : 0));

  useEffect(() => {
    if (!enabled) {
      setCount(0);
      return;
    }
    setCount(chatLiveStore.getUnreadCount());
    return chatLiveStore.subscribeUnread(setCount);
  }, [enabled]);

  return count;
}

/** 会话级未读表（sessionId → 未读数）：会话列表各行按 id 取用，没有记录时回落服务端摘要的 unreadCount。 */
export function useChatSessionUnreads(): ReadonlyMap<string, number> {
  const [unreads, setUnreads] = useState(() => chatLiveStore.getSessionUnreads());

  useEffect(() => chatLiveStore.subscribeSessionUnreads(setUnreads), []);

  return unreads;
}

export function useChatLiveEvents(enabled: boolean, onEvent: (event: ChatLiveEvent) => void): void {
  useEffect(() => {
    if (!enabled) return;
    return chatLiveStore.subscribeEvents(onEvent);
  }, [enabled, onEvent]);
}
