/**
 * 快捷对话设置的数据加载：配置本体（含重试/刷新）与只读的模型信息。
 * 写操作不放在 hook 里，由页面在用户确认后调用，便于反馈与失败处理。
 */
import { useCallback, useEffect, useState } from 'react';
import type { Language } from '../../../../host';
import {
  QUICK_CHAT_CHANGED_EVENT,
  describeQuickChatError,
  fetchQuickChatModelInfo,
  quickChatApi,
  type QuickChatConfig,
  type QuickChatModelInfo,
} from './QuickChat.api';

export interface QuickChatConfigStore {
  config: QuickChatConfig | null;
  loading: boolean;
  error: string | null;
  reload: () => void;
  /** 写接口返回的最新配置直接落库，避免额外一次 GET。 */
  applyConfig: (next: QuickChatConfig) => void;
}

export function useQuickChatConfig(language: Language = 'zh'): QuickChatConfigStore {
  const [config, setConfig] = useState<QuickChatConfig | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [tick, setTick] = useState(0);

  useEffect(() => {
    let cancelled = false;
    setLoading(true);
    setError(null);
    quickChatApi
      .get()
      .then((next) => {
        if (!cancelled) setConfig(next);
      })
      .catch((err: unknown) => {
        if (!cancelled) setError(describeQuickChatError(err, language));
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [tick, language]);

  useEffect(() => {
    const onChanged = (event: Event) => {
      const detail = (event as CustomEvent<QuickChatConfig>).detail;
      if (detail) {
        setConfig(detail);
        setError(null);
        setLoading(false);
      }
    };
    window.addEventListener(QUICK_CHAT_CHANGED_EVENT, onChanged);
    return () => window.removeEventListener(QUICK_CHAT_CHANGED_EVENT, onChanged);
  }, []);

  const reload = useCallback(() => setTick((value) => value + 1), []);
  const applyConfig = useCallback((next: QuickChatConfig) => {
    setConfig(next);
    setError(null);
    setLoading(false);
  }, []);

  return { config, loading, error, reload, applyConfig };
}

export interface QuickChatModelStore {
  info: QuickChatModelInfo | null;
  loading: boolean;
  error: string | null;
  reload: () => void;
}

/** 快捷对话沿用 LLM 对话模块路由：模型与系统提示词在本页只读展示。 */
export function useQuickChatModelInfo(language: Language = 'zh'): QuickChatModelStore {
  const [info, setInfo] = useState<QuickChatModelInfo | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [tick, setTick] = useState(0);

  useEffect(() => {
    let cancelled = false;
    setLoading(true);
    setError(null);
    fetchQuickChatModelInfo(language)
      .then((next) => {
        if (!cancelled) setInfo(next);
      })
      .catch((err: unknown) => {
        if (!cancelled) setError(describeQuickChatError(err, language));
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [tick, language]);

  const reload = useCallback(() => setTick((value) => value + 1), []);
  return { info, loading, error, reload };
}
