import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useTheme } from '../../host/ThemeProvider';
import {
  describeOplogError,
  fetchOperationLogs,
  localInputToIso,
  type OperationLogSortDir,
  type OperationLogSortKey,
  type OperationLogPage,
  type ReadableError,
  type StatusFilter,
} from './OperationLogs.api';

const PAGE_SIZE = 20;

const EMPTY_PAGE: OperationLogPage = {
  items: [],
  total: 0,
  page: 1,
  pageSize: PAGE_SIZE,
};

export interface OperationLogFilters {
  keyword: string;
  module: string;
  status: StatusFilter;
  start: string;
  end: string;
}

export interface OperationLogDirectory {
  page: OperationLogPage;
  loading: boolean;
  refreshing: boolean;
  error: ReadableError | null;
  filters: OperationLogFilters;
  setKeyword: (value: string) => void;
  setModule: (value: string) => void;
  setStatus: (value: StatusFilter) => void;
  /** 起止一次成对写入，避免范围筛选触发两次查询。 */
  setTimeRange: (start: string, end: string) => void;
  resetFilters: () => void;
  hasFilters: boolean;
  sortBy: OperationLogSortKey;
  sortDir: OperationLogSortDir;
  setSort: (sortBy: OperationLogSortKey, sortDir: OperationLogSortDir) => void;
  /** 当前展示的那一页（服务端回显）：翻页失败时它仍是最后一次成功加载的页码。 */
  currentPage: number;
  pageCount: number;
  goToPage: (page: number) => void;
  changePageSize: (pageSize: number) => void;
  reload: () => void;
}

/**
 * 操作日志数据源：分页列表 + 关键词 / 模块 / 状态 / 时间范围筛选。
 * 关键词 260ms 防抖；筛选变化回到第 1 页；时间范围在发请求前转成 UTC ISO（结束时间取整分钟的末尾）。
 */
export function useOperationLogs(): OperationLogDirectory {
  const { language } = useTheme();
  const [filters, setFilters] = useState<OperationLogFilters>({
    keyword: '',
    module: '',
    status: '',
    start: '',
    end: '',
  });
  const [keywordInput, setKeywordInput] = useState('');
  const [pageIndex, setPageIndex] = useState(1);
  const [pageSize, setPageSize] = useState(PAGE_SIZE);
  const [sortBy, setSortBy] = useState<OperationLogSortKey>('ts');
  const [sortDir, setSortDir] = useState<OperationLogSortDir>('desc');
  const [data, setData] = useState<OperationLogPage>(EMPTY_PAGE);
  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);
  const [rawError, setRawError] = useState<unknown>(null);
  const [reloadTick, setReloadTick] = useState(0);
  const loadedRef = useRef(false);
  const appliedKeywordRef = useRef('');
  const shownPageRef = useRef(1);
  const shownPageSizeRef = useRef(PAGE_SIZE);

  // 只缓存"原始错误"，文案在渲染时按当前语言计算：切换语言不需要重新请求。
  const error = useMemo(
    () => (rawError == null ? null : describeOplogError(rawError, language)),
    [rawError, language],
  );

  // 关键词防抖：只有关键词真的变了才回到第 1 页——输入后又改回原词不应打断正在看的那一页。
  useEffect(() => {
    const timer = window.setTimeout(() => {
      if (appliedKeywordRef.current === keywordInput) return;
      appliedKeywordRef.current = keywordInput;
      setFilters((prev) => ({ ...prev, keyword: keywordInput }));
      setPageIndex(1);
    }, 260);
    return () => window.clearTimeout(timer);
  }, [keywordInput]);

  useEffect(() => {
    let alive = true;
    // 被新请求取代的旧请求直接取消：服务端不必再跑一次已经没人要的查询。
    const controller = new AbortController();
    if (loadedRef.current) setRefreshing(true);
    else setLoading(true);
    setRawError(null);

    void fetchOperationLogs(
      {
        keyword: filters.keyword,
        module: filters.module,
        status: filters.status,
        start: localInputToIso(filters.start),
        end: localInputToIso(filters.end, { endOfMinute: true }),
        sortBy,
        sortDir,
        page: pageIndex,
        pageSize,
      },
      controller.signal,
    )
      .then((result) => {
        if (!alive) return;
        setData(result);
        shownPageRef.current = result.page || pageIndex;
        shownPageSizeRef.current = result.pageSize || pageSize;
        loadedRef.current = true;
        // 翻过了最后一页（例如记录被清理、筛选后总数变少）：回到实际存在的最后一页。
        const last = Math.max(1, Math.ceil(result.total / (result.pageSize || pageSize)));
        if (!result.degraded && result.items.length === 0 && result.total > 0 && result.page > last) {
          setPageIndex(last);
        }
      })
      .catch((err: unknown) => {
        if (!alive) return;
        setRawError(err);
        // 翻页失败：请求的页码回到正在展示的那一页，脚注、按钮与表格内容保持一致。
        setPageIndex((requested) => (requested === shownPageRef.current ? requested : shownPageRef.current));
        setPageSize((requested) => (requested === shownPageSizeRef.current ? requested : shownPageSizeRef.current));
      })
      .finally(() => {
        if (!alive) return;
        setLoading(false);
        setRefreshing(false);
      });

    return () => {
      alive = false;
      controller.abort();
    };
  }, [filters, pageIndex, pageSize, reloadTick, sortBy, sortDir]);

  const setFilter = useCallback((patch: Partial<OperationLogFilters>) => {
    setFilters((prev) => ({ ...prev, ...patch }));
    setPageIndex(1);
  }, []);

  const resetFilters = useCallback(() => {
    appliedKeywordRef.current = '';
    setKeywordInput('');
    setFilters({ keyword: '', module: '', status: '', start: '', end: '' });
    setSortBy('ts');
    setSortDir('desc');
    setPageIndex(1);
  }, []);

  const reload = useCallback(() => setReloadTick((tick) => tick + 1), []);

  const setSort = useCallback((nextSortBy: OperationLogSortKey, nextSortDir: OperationLogSortDir) => {
    setSortBy(nextSortBy);
    setSortDir(nextSortDir);
    setPageIndex(1);
  }, []);

  const pageCount = useMemo(() => {
    const size = data.pageSize || pageSize;
    return Math.max(1, Math.ceil(data.total / size));
  }, [data.pageSize, data.total, pageSize]);

  const hasFilters = Boolean(
    filters.keyword || filters.module || filters.status || filters.start || filters.end,
  );

  return {
    page: data,
    loading,
    refreshing,
    error,
    filters: { ...filters, keyword: keywordInput },
    setKeyword: setKeywordInput,
    setModule: (value) => setFilter({ module: value }),
    setStatus: (value) => setFilter({ status: value }),
    setTimeRange: (start, end) => setFilter({ start, end }),
    resetFilters,
    hasFilters,
    sortBy,
    sortDir,
    setSort,
    currentPage: shownPageRef.current,
    pageCount,
    goToPage: setPageIndex,
    changePageSize: (nextPageSize) => {
      setPageSize(nextPageSize);
      setPageIndex(1);
    },
    reload,
  };
}
