import { useCallback, useEffect, useMemo, useState } from 'react';
import {
  describeSkillError,
  fetchSkillStore,
  fetchSkills,
  type ReadableSkillError,
  type SkillCategoryOption,
  type SkillRecord,
  type SkillStoreRecord,
} from './SkillsApi';

/** 关键词防抖：与用户目录保持一致，避免每次按键都打接口。 */
const DEBOUNCE_MS = 260;

export interface SkillsInstalledState {
  items: SkillRecord[];
  total: number;
  enabledCount: number;
  /** 后端下发的类别下拉数据（为空时下拉只显示「全部」）。 */
  categories: SkillCategoryOption[];
  /** 首屏骨架（还没有任何数据）。 */
  loading: boolean;
  /** 已有数据时的重新拉取。 */
  refreshing: boolean;
  error: ReadableSkillError | null;
}

export interface SkillsStoreState {
  items: SkillStoreRecord[];
  total: number;
  /** 后端下发的类别下拉数据（为空时下拉只显示「全部」）。 */
  categories: SkillCategoryOption[];
  loading: boolean;
  refreshing: boolean;
  error: ReadableSkillError | null;
}

export interface SkillsCatalog {
  installed: SkillsInstalledState;
  store: SkillsStoreState;
  keyword: string;
  setKeyword: (value: string) => void;
  category: string;
  setCategory: (value: string) => void;
  /** 关键词 / 类别筛选（两个页签共用）。 */
  hasFilters: boolean;
  /** 已安装页签的筛选：关键词 / 类别。 */
  hasInstalledFilters: boolean;
  clearFilters: () => void;
  reload: () => void;
}

/**
 * Skills 数据源：已安装列表 + 技能市场列表，筛选（类别 / 关键词 / 可见范围）由服务端完成。
 * 两个列表独立加载、独立报错，任一失败不影响另一侧。
 */
export function useSkillsCatalog(): SkillsCatalog {
  const [keywordInput, setKeywordInput] = useState('');
  const [keyword, setKeyword] = useState('');
  const [category, setCategory] = useState('all');
  const [tick, setTick] = useState(0);

  const [installedItems, setInstalledItems] = useState<SkillRecord[]>([]);
  const [installedTotal, setInstalledTotal] = useState(0);
  const [installedCategories, setInstalledCategories] = useState<SkillCategoryOption[]>([]);
  const [installedPending, setInstalledPending] = useState(true);
  const [installedError, setInstalledError] = useState<ReadableSkillError | null>(null);

  const [storeItems, setStoreItems] = useState<SkillStoreRecord[]>([]);
  const [storeTotal, setStoreTotal] = useState(0);
  const [storeCategories, setStoreCategories] = useState<SkillCategoryOption[]>([]);
  const [storePending, setStorePending] = useState(true);
  const [storeError, setStoreError] = useState<ReadableSkillError | null>(null);

  useEffect(() => {
    const timer = window.setTimeout(() => setKeyword(keywordInput.trim()), DEBOUNCE_MS);
    return () => window.clearTimeout(timer);
  }, [keywordInput]);

  useEffect(() => {
    let alive = true;
    setInstalledPending(true);
    setInstalledError(null);
    void fetchSkills({ category, keyword })
      .then((page) => {
        if (!alive) return;
        setInstalledItems(page.items ?? []);
        setInstalledTotal(page.total ?? 0);
        setInstalledCategories(page.categories ?? []);
      })
      .catch((err: unknown) => {
        if (!alive) return;
        setInstalledItems([]);
        setInstalledTotal(0);
        setInstalledCategories([]);
        setInstalledError(describeSkillError(err));
      })
      .finally(() => {
        if (alive) setInstalledPending(false);
      });
    return () => {
      alive = false;
    };
  }, [category, keyword, tick]);

  useEffect(() => {
    let alive = true;
    setStorePending(true);
    setStoreError(null);
    void fetchSkillStore({ category, keyword })
      .then((page) => {
        if (!alive) return;
        setStoreItems(page.items ?? []);
        setStoreTotal(page.total ?? 0);
        setStoreCategories(page.categories ?? []);
      })
      .catch((err: unknown) => {
        if (!alive) return;
        setStoreItems([]);
        setStoreTotal(0);
        setStoreCategories([]);
        setStoreError(describeSkillError(err));
      })
      .finally(() => {
        if (alive) setStorePending(false);
      });
    return () => {
      alive = false;
    };
  }, [category, keyword, tick]);

  const enabledCount = useMemo(
    () => installedItems.filter((item) => item.enabled).length,
    [installedItems],
  );

  const reload = useCallback(() => setTick((value) => value + 1), []);

  const clearFilters = useCallback(() => {
    setKeywordInput('');
    setKeyword('');
    setCategory('all');
  }, []);

  return {
    installed: {
      items: installedItems,
      total: installedTotal,
      enabledCount,
      categories: installedCategories,
      loading: installedPending && installedItems.length === 0,
      refreshing: installedPending && installedItems.length > 0,
      error: installedError,
    },
    store: {
      items: storeItems,
      total: storeTotal,
      categories: storeCategories,
      loading: storePending && storeItems.length === 0,
      refreshing: storePending && storeItems.length > 0,
      error: storeError,
    },
    keyword: keywordInput,
    setKeyword: setKeywordInput,
    category,
    setCategory,
    hasFilters: Boolean(keywordInput.trim()) || category !== 'all',
    hasInstalledFilters: Boolean(keywordInput.trim()) || category !== 'all',
    clearFilters,
    reload,
  };
}
