import { useCallback, useEffect, useRef, useState } from 'react';
import {
  describeModelError,
  fetchModelPool,
  fetchModuleRouting,
  type AiModelPool,
  type ModuleRoutingSnapshot,
} from './ModelConfigApi';

export interface ModelPoolState {
  pool: AiModelPool | null;
  routing: ModuleRoutingSnapshot | null;
  loading: boolean;
  refreshing: boolean;
  error: string | null;
  reload: () => void;
  applyPool: (pool: AiModelPool) => void;
  applyRouting: (routing: ModuleRoutingSnapshot) => void;
}

/** 模型池 + 模块路由的读取状态（真实接口，失败可重试）。 */
export function useModelPool(): ModelPoolState {
  const [pool, setPool] = useState<AiModelPool | null>(null);
  const [routing, setRouting] = useState<ModuleRoutingSnapshot | null>(null);
  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const alive = useRef(true);

  const load = useCallback(async (mode: 'initial' | 'refresh') => {
    if (mode === 'refresh') setRefreshing(true);
    else setLoading(true);
    try {
      const [nextPool, nextRouting] = await Promise.all([fetchModelPool(), fetchModuleRouting()]);
      if (!alive.current) return;
      setPool(nextPool);
      setRouting(nextRouting);
      setError(null);
    } catch (err) {
      if (!alive.current) return;
      setError(describeModelError(err));
    } finally {
      if (!alive.current) return;
      setLoading(false);
      setRefreshing(false);
    }
  }, []);

  useEffect(() => {
    alive.current = true;
    void load('initial');
    return () => {
      alive.current = false;
    };
  }, [load]);

  const reload = useCallback(() => {
    void load(pool ? 'refresh' : 'initial');
  }, [load, pool]);

  return {
    pool,
    routing,
    loading,
    refreshing,
    error,
    reload,
    applyPool: setPool,
    applyRouting: setRouting,
  };
}
