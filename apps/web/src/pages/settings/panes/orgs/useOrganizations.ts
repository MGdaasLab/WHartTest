import { useCallback, useEffect, useState } from 'react';
import { useTheme } from '../../../../host';
import {
  describeApiError,
  listOrganizationMembers,
  listOrganizations,
  type OrgListResponse,
  type OrgMember,
  type OrgStatus,
} from './orgApi';

const SEARCH_DEBOUNCE_MS = 280;

export interface OrganizationsState {
  /** 输入框即时值（用于受控输入）。 */
  keyword: string;
  setKeyword: (value: string) => void;
  status: OrgStatus | '';
  setStatus: (value: OrgStatus | '') => void;
  data: OrgListResponse | null;
  members: OrgMember[];
  loading: boolean;
  membersLoading: boolean;
  error: string | null;
  refresh: () => void;
  resetFilters: () => void;
  hasFilters: boolean;
}

/**
 * 组织列表数据源：搜索防抖后带 keyword/status 请求后端，
 * 同时拉一份成员列表用于配额与账号统计。所有失败都以可读中文落到 error。
 */
export function useOrganizations(): OrganizationsState {
  const { language } = useTheme();
  const [keyword, setKeyword] = useState('');
  const [debouncedKeyword, setDebouncedKeyword] = useState('');
  const [status, setStatus] = useState<OrgStatus | ''>('');
  const [data, setData] = useState<OrgListResponse | null>(null);
  const [members, setMembers] = useState<OrgMember[]>([]);
  const [loading, setLoading] = useState(true);
  const [membersLoading, setMembersLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [reloadToken, setReloadToken] = useState(0);

  useEffect(() => {
    const timer = window.setTimeout(() => setDebouncedKeyword(keyword), SEARCH_DEBOUNCE_MS);
    return () => window.clearTimeout(timer);
  }, [keyword]);

  useEffect(() => {
    let active = true;
    setLoading(true);
    setError(null);
    listOrganizations({ keyword: debouncedKeyword, status })
      .then((result) => {
        if (active) setData(result);
      })
      .catch((err: unknown) => {
        if (!active) return;
        setData(null);
        setError(describeApiError(err, language));
      })
      .finally(() => {
        if (active) setLoading(false);
      });
    return () => {
      active = false;
    };
  }, [debouncedKeyword, language, reloadToken, status]);

  useEffect(() => {
    let active = true;
    setMembersLoading(true);
    listOrganizationMembers()
      .then((result) => {
        if (active) setMembers(result.items ?? []);
      })
      .catch(() => {
        // 成员统计属于辅助信息：失败时降级为空，不阻断组织主流程
        if (active) setMembers([]);
      })
      .finally(() => {
        if (active) setMembersLoading(false);
      });
    return () => {
      active = false;
    };
  }, [reloadToken]);

  const refresh = useCallback(() => setReloadToken((token) => token + 1), []);
  const resetFilters = useCallback(() => {
    setKeyword('');
    setStatus('');
  }, []);

  return {
    keyword,
    setKeyword,
    status,
    setStatus,
    data,
    members,
    loading,
    membersLoading,
    error,
    refresh,
    resetFilters,
    hasFilters: keyword.trim().length > 0 || status !== '',
  };
}
