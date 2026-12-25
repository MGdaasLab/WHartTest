import { useCallback, useEffect, useRef, useState } from 'react';
import { describeModelError } from './ModelConfigApi';
import { useModelPool, type ModelPoolState } from './ModelConfigUseModels';
import { fetchProviders, providerErrorOf, type AiProviderList, type AiProviderRecord } from './ProviderApi';
import { useTheme } from '../../../../host';

export interface ProviderPoolState extends ModelPoolState {
  providers: AiProviderRecord[];
  providersLoading: boolean;
  /** 服务商列表单独的加载错误（模型池自身错误仍在 error 上）。 */
  providersError: string | null;
  migration: AiProviderList['migration'] | null;
  dismissMigration: () => void;
  applyProviders: (items: AiProviderRecord[]) => void;
}

/**
 * 模型池页的数据状态：模型池 + 模块路由（沿用 useModelPool）+ 服务商列表。
 * 两块接口各自独立失败：服务商读不到时仍能用扁平模型列表渲染历史数据。
 */
export function useProviderPool(): ProviderPoolState {
  const { language } = useTheme();
  const base = useModelPool();
  const [providers, setProviders] = useState<AiProviderRecord[]>([]);
  const [providersLoading, setProvidersLoading] = useState(true);
  const [providersError, setProvidersError] = useState<string | null>(null);
  const [migration, setMigration] = useState<AiProviderList['migration'] | null>(null);
  const [stamp, setStamp] = useState(0);
  const alive = useRef(true);

  const { reload: reloadModels } = base;

  const load = useCallback(async () => {
    setProvidersLoading(true);
    try {
      const list = await fetchProviders();
      if (!alive.current) return;
      setProviders(list.items);
      setMigration(list.migration || null);
      setProvidersError(null);
    } catch (err) {
      if (!alive.current) return;
      setProvidersError(providerErrorOf(err, language));
    } finally {
      if (!alive.current) return;
      setProvidersLoading(false);
    }
  }, [language]);

  useEffect(() => {
    alive.current = true;
    void load();
    return () => {
      alive.current = false;
    };
  }, [load, stamp]);

  const reload = useCallback(() => {
    setStamp((prev) => prev + 1);
    reloadModels();
  }, [reloadModels]);

  return {
    ...base,
    error: base.error || (providers.length === 0 ? providersError : null),
    reload,
    providers,
    providersLoading,
    providersError,
    migration,
    dismissMigration: () => setMigration(null),
    applyProviders: setProviders,
  };
}

/** 统一的页面错误文案（模型池 / 服务商共用一套错误码映射）。 */
export function poolErrorText(error: unknown, language: 'zh' | 'en'): string {
  const mapped = providerErrorOf(error, language);
  return mapped || describeModelError(error);
}
