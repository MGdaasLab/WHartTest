/**
 * MCP 服务页面的数据钩子：加载、错误归一化、写后刷新。
 * 请求全部走 mcpServersApi；这里只管状态机，不碰界面。
 */
import { useCallback, useEffect, useRef, useState } from 'react';
import { useTheme } from '../../../../host';
import { describeMcpError, mcpServersApi, type ExternalMcpQuery } from './McpServers.api';
import type {
  ExternalMcpList,
  PlatformMcpGrantList,
  PlatformMcpGrantScope,
  PlatformMcpState,
} from './McpServers.types';

/** 搜索输入防抖：避免每敲一个字都打一次列表接口。 */
export function useDebouncedValue<T>(value: T, delay = 280): T {
  const [debounced, setDebounced] = useState(value);
  useEffect(() => {
    const timer = window.setTimeout(() => setDebounced(value), delay);
    return () => window.clearTimeout(timer);
  }, [value, delay]);
  return debounced;
}

export interface ExternalMcpListState {
  data: ExternalMcpList | null;
  /** 首次加载（无数据）时为 true，用于骨架屏。 */
  loading: boolean;
  /** 已有数据时的后台刷新。 */
  refreshing: boolean;
  error: string | null;
  reload: () => Promise<void>;
}

export function useExternalMcpServers(query: ExternalMcpQuery): ExternalMcpListState {
  const { language } = useTheme();
  const [data, setData] = useState<ExternalMcpList | null>(null);
  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const ticketRef = useRef(0);

  const load = useCallback(async () => {
    const ticket = ++ticketRef.current;
    setRefreshing(true);
    setError(null);
    try {
      const payload = await mcpServersApi.listExternal(query);
      if (ticket === ticketRef.current) {
        setData(payload);
        setLoading(false);
      }
    } catch (err) {
      if (ticket === ticketRef.current) {
        setError(describeMcpError(err, language));
        setLoading(false);
      }
    } finally {
      if (ticket === ticketRef.current) setRefreshing(false);
    }
  }, [query, language]);

  useEffect(() => {
    void load();
  }, [load]);

  return { data, loading, refreshing, error, reload: load };
}

export interface PlatformMcpStateResult {
  data: PlatformMcpState | null;
  loading: boolean;
  error: string | null;
  reload: () => Promise<void>;
  /** 工具开关等接口直接回传完整状态时，直接落库避免多余往返。 */
  apply: (next: PlatformMcpState) => void;
}

/** 默认立即加载；传 active=false 可延迟加载。 */
export function usePlatformMcp(active = true): PlatformMcpStateResult {
  const [data, setData] = useState<PlatformMcpState | null>(null);
  const [loading, setLoading] = useState(active);
  const [error, setError] = useState<string | null>(null);
  const ticketRef = useRef(0);

  const load = useCallback(async () => {
    const ticket = ++ticketRef.current;
    setLoading(true);
    setError(null);
    try {
      const payload = await mcpServersApi.getPlatform();
      if (ticket === ticketRef.current) setData(payload);
    } catch (err) {
      if (ticket === ticketRef.current) setError(describeMcpError(err));
    } finally {
      if (ticket === ticketRef.current) setLoading(false);
    }
  }, []);

  useEffect(() => {
    if (!active) return;
    void load();
  }, [active, load]);

  const apply = useCallback((next: PlatformMcpState) => {
    setData(next);
    setError(null);
    setLoading(false);
  }, []);

  return { data, loading, error, reload: load, apply };
}

export interface PlatformMcpGrantsState {
  data: PlatformMcpGrantList | null;
  loading: boolean;
  error: string | null;
  reload: () => Promise<void>;
}

export function usePlatformMcpGrants(scope: PlatformMcpGrantScope): PlatformMcpGrantsState {
  const [data, setData] = useState<PlatformMcpGrantList | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const ticketRef = useRef(0);

  const load = useCallback(async () => {
    const ticket = ++ticketRef.current;
    setLoading(true);
    setError(null);
    try {
      const payload = await mcpServersApi.listPlatformGrants(scope);
      if (ticket === ticketRef.current) setData(payload);
    } catch (err) {
      if (ticket === ticketRef.current) setError(describeMcpError(err));
    } finally {
      if (ticket === ticketRef.current) setLoading(false);
    }
  }, [scope]);

  useEffect(() => {
    void load();
  }, [load]);

  return { data, loading, error, reload: load };
}
