import { useCallback, useEffect, useRef, useState } from 'react';
import { fetchRoleAdminData } from './roleApi';
import type { RoleAdminData } from './types';

export interface RoleAdminState {
  data: RoleAdminData | null;
  loading: boolean;
  error: unknown;
  /** silent 为 true 时保留现有内容，仅后台刷新。 */
  refresh: (silent?: boolean) => Promise<boolean>;
}

export function useRoleAdminData(): RoleAdminState {
  const [data, setData] = useState<RoleAdminData | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<unknown>(null);
  const requestSeq = useRef(0);

  const refresh = useCallback(async (silent = false): Promise<boolean> => {
    requestSeq.current += 1;
    const current = requestSeq.current;
    if (!silent) setLoading(true);
    try {
      const next = await fetchRoleAdminData();
      if (requestSeq.current !== current) return false;
      setData(next);
      setError(null);
      return true;
    } catch (err) {
      if (requestSeq.current !== current) return false;
      setError(err);
      return false;
    } finally {
      if (requestSeq.current === current) setLoading(false);
    }
  }, []);

  useEffect(() => {
    void refresh();
  }, [refresh]);

  return { data, loading, error, refresh };
}
