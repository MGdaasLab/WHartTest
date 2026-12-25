import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useTheme } from '../../../../host/ThemeProvider';
import { currentPath, navigate, readQueryParam, useLocationPath } from '../../../../router';
import {
  describeError,
  fetchOrganizations,
  fetchRoles,
  fetchUsers,
  type OrganizationRecord,
  type ReadableError,
  type RoleRecord,
  type UserSortDir,
  type UserSortKey,
  type UsersPage,
  type UsersQuery,
} from './usersApi';
import { sortUsersByCreatedAtDesc } from './userCreatedAt';
import { DEFAULT_PAGE_SIZE } from '../../../../components/pagination';

const PAGE_SIZE = DEFAULT_PAGE_SIZE;

const EMPTY_PAGE: UsersPage = {
  items: [],
  total: 0,
  page: 1,
  pageSize: PAGE_SIZE,
  summary: { totalMembers: 0, adminCount: 0, onlineCount: 0 },
};

export type StatusFilter = '' | 'active' | 'disabled';

export interface UserDirectory {
  /** 当前页成员与汇总信息。 */
  page: UsersPage;
  roles: RoleRecord[];
  organizations: OrganizationRecord[];
  /** 首屏加载中（骨架屏）。 */
  loading: boolean;
  /** 已有数据时的再次刷新。 */
  refreshing: boolean;
  error: ReadableError | null;
  filters: { keyword: string; role: string; org: string; status: StatusFilter };
  setKeyword: (value: string) => void;
  setRole: (value: string) => void;
  setOrg: (value: string) => void;
  setStatus: (value: StatusFilter) => void;
  resetFilters: () => void;
  hasFilters: boolean;
  sortBy: UserSortKey;
  sortDir: UserSortDir;
  setSort: (sortBy: UserSortKey, sortDir: UserSortDir) => void;
  pageIndex: number;
  pageCount: number;
  goToPage: (page: number) => void;
  reload: () => void;
}

/**
 * 用户目录数据源：成员列表 + 角色 / 组织选项。
 * 搜索关键词做 260ms 防抖；筛选变化回到第 1 页；任一请求失败统一收敛到 error。
 */
export function useUserDirectory(): UserDirectory {
  const { language } = useTheme();
  const locationPath = useLocationPath();
  const [filters, setFilters] = useState(() => ({
    keyword: '',
    role: readQueryParam(currentPath(), 'role'),
    org: '',
    status: '' as StatusFilter,
  }));
  const [keywordInput, setKeywordInput] = useState('');
  const [pageIndex, setPageIndex] = useState(1);
  const [data, setData] = useState<UsersPage>(EMPTY_PAGE);
  const [sortBy, setSortBy] = useState<UserSortKey>('createdAt');
  const [sortDir, setSortDir] = useState<UserSortDir>('desc');
  const [roles, setRoles] = useState<RoleRecord[]>([]);
  const [organizations, setOrganizations] = useState<OrganizationRecord[]>([]);
  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);
  const [error, setError] = useState<ReadableError | null>(null);
  const [reloadTick, setReloadTick] = useState(0);
  const loadedRef = useRef(false);

  // 支持从角色管理点击「成员」带 ?role= 进入时自动同步筛选
  useEffect(() => {
    const urlRole = readQueryParam(locationPath, 'role');
    if (!urlRole) return;
    setFilters((prev) => (prev.role === urlRole ? prev : { ...prev, role: urlRole }));
    setPageIndex(1);
  }, [locationPath]);

  // 关键词防抖：输入停止后再打接口，避免每次按键都请求。
  useEffect(() => {
    const timer = window.setTimeout(() => {
      setFilters((prev) => (prev.keyword === keywordInput ? prev : { ...prev, keyword: keywordInput }));
      setPageIndex(1);
    }, 260);
    return () => window.clearTimeout(timer);
  }, [keywordInput]);

  // 角色 / 组织选项只需加载一次，失败不阻塞成员列表。
  // WHTEST-730：只读点按模块收窄后，跨页选项可能因缺点 403——按接口各自降级，
  // 缺哪个清空哪个，另一侧筛选仍可用（管理点共享读口径不变）。
  useEffect(() => {
    let alive = true;
    void fetchRoles()
      .then((rolesRes) => {
        if (alive) setRoles(rolesRes.items);
      })
      .catch(() => {
        if (alive) setRoles([]);
      });
    void fetchOrganizations()
      .then((orgsRes) => {
        if (alive) setOrganizations(orgsRes.items);
      })
      .catch(() => {
        if (alive) setOrganizations([]);
      });
    return () => {
      alive = false;
    };
  }, []);

  useEffect(() => {
    let alive = true;
    if (loadedRef.current) setRefreshing(true);
    else setLoading(true);
    setError(null);

    const query: UsersQuery = {
      ...filters,
      sortBy,
      sortDir,
      page: pageIndex,
      pageSize: PAGE_SIZE,
    };
    void fetchUsers(query)
      .then((result) => {
        if (!alive) return;
        // 列表默认按创建时间倒序展示（后端分页前已排序，这里兜底保证邀请 / 编辑刷新后的当页顺序稳定）。
        const items =
          sortBy === 'createdAt' && sortDir === 'desc'
            ? sortUsersByCreatedAtDesc(result.items)
            : result.items;
        setData({ ...result, items });
        loadedRef.current = true;
      })
      .catch((err: unknown) => {
        if (!alive) return;
        setError(describeError(err, language));
      })
      .finally(() => {
        if (!alive) return;
        setLoading(false);
        setRefreshing(false);
      });

    return () => {
      alive = false;
    };
  }, [filters, language, pageIndex, reloadTick, sortBy, sortDir]);

  const setFilter = useCallback((patch: Partial<typeof filters>) => {
    setFilters((prev) => ({ ...prev, ...patch }));
    setPageIndex(1);
  }, []);

  const resetFilters = useCallback(() => {
    if (readQueryParam(currentPath(), 'role')) navigate('/settings/users', true);
    setKeywordInput('');
    setFilters({ keyword: '', role: '', org: '', status: '' });
    setSortBy('createdAt');
    setSortDir('desc');
    setPageIndex(1);
  }, []);

  const setRole = useCallback(
    (value: string) => {
      if (readQueryParam(currentPath(), 'role')) navigate('/settings/users', true);
      setFilter({ role: value });
    },
    [setFilter],
  );

  const reload = useCallback(() => setReloadTick((tick) => tick + 1), []);

  const setSort = useCallback((nextSortBy: UserSortKey, nextSortDir: UserSortDir) => {
    setSortBy(nextSortBy);
    setSortDir(nextSortDir);
    setPageIndex(1);
  }, []);

  const pageCount = useMemo(() => {
    const size = data.pageSize || PAGE_SIZE;
    return Math.max(1, Math.ceil(data.total / size));
  }, [data.pageSize, data.total]);

  const hasFilters = Boolean(filters.keyword || filters.role || filters.org || filters.status);

  return {
    page: data,
    roles,
    organizations,
    loading,
    refreshing,
    error,
    filters: { ...filters, keyword: keywordInput },
    setKeyword: setKeywordInput,
    setRole,
    setOrg: (value) => setFilter({ org: value }),
    setStatus: (value) => setFilter({ status: value }),
    resetFilters,
    hasFilters,
    sortBy,
    sortDir,
    setSort,
    pageIndex,
    pageCount,
    goToPage: setPageIndex,
    reload,
  };
}
