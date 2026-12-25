import { useState, useEffect, useCallback, useMemo, useRef } from 'react';
import {
  read, write, resolveError, resolveRequirementCoords, getRequirementCoords, notifyCasesDeleted,
  fetchRequirementDocs,
} from '../../../api';
import { DEFAULT_PAGE_SIZE } from '../../../components/pagination';
import type { TableSortDir } from '../../../components/table';
import { buildRequirementTree } from '../utils/tree';
import type {
  TestCase, CaseListResponse, CaseStats, CaseSortKey, TreeDocNode, TreeReqIndexNode, Language,
  RequirementDocCatalog, ModuleIndex, ModuleFilter,
} from '../../../types';
import type { Copy } from '../../../i18n';

export interface CaseListState {
  items: TestCase[];
  total: number;
  page: number;
  pageSize: number;
  loading: boolean;
  error: string;
  tree: TreeDocNode[];
  treeTruncated: boolean;
  /** Per-module counts + unclassified bucket for the module directory tree. */
  moduleTree: ModuleIndex | null;
  /** Requirement documents and functional modules from Requirements Management (weak interop). */
  moduleDocs: RequirementDocCatalog[];
  /** Active module-directory selection (null = all cases / requirement filter). */
  moduleFilter: ModuleFilter | null;
  selectModule: (filter: ModuleFilter | null) => void;
  /** Requirement functional module behind the current selection ("" = none): the tree's module
   * node was clicked, so the list answers "linked requirement of that module OR module field
   * equals it" (WHTEST-2254) — set together with `requirementIds`, cleared with them. */
  activeRequirementModule: string;
  /** Scope-wide review counts (stat chips); null until the first page. */
  stats: CaseStats | null;
  keyword: string;
  priorities: string[];
  statuses: string[];
  requirementIds: string[];
}


/** A catalog node (document / module) clicked while no case links a requirement under it yet:
 * the tree keeps the node selected and the list area shows a dedicated empty state. */
export interface TreePlaceholderSelection {
  key: string;
  label: string;
}

export function useCaseList(
  lang: Language,
  t: Copy,
  versionId: string,
  enabled = true,
  scopePref: 'current' | 'all' = 'current',
) {
  const [items, setItems] = useState<TestCase[]>([]);
  const [total, setTotal] = useState(0);
  const [stats, setStats] = useState<CaseStats | null>(null);
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState(DEFAULT_PAGE_SIZE);
  const [sortBy, setSortBy] = useState<CaseSortKey>('code');
  const [sortDir, setSortDir] = useState<TableSortDir>('asc');
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');
  const [requirementIndex, setRequirementIndex] = useState<TreeReqIndexNode[]>([]);
  const [docCatalog, setDocCatalog] = useState<RequirementDocCatalog[]>([]);
  const [treeTruncated, setTreeTruncated] = useState(false);
  const [moduleTree, setModuleTree] = useState<ModuleIndex | null>(null);
  const [moduleFilter, setModuleFilter] = useState<ModuleFilter | null>(null);
  const [requirementModule, setRequirementModule] = useState('');
  const [keyword, setKeyword] = useState('');
  const [priorities, setPriorities] = useState<string[]>([]);
  const [statuses, setStatuses] = useState<string[]>([]);
  const [requirementIds, setRequirementIds] = useState<string[]>([]);
  const [placeholder, setPlaceholder] = useState<TreePlaceholderSelection | null>(null);
  const [selectedIds, setSelectedIds] = useState<Set<string>>(new Set());
  const seqRef = useRef(0);
  const scopeKeyRef = useRef(`${versionId}|${scopePref}`);
  const debounceRef = useRef<ReturnType<typeof setTimeout>>();

  const fetchList = useCallback(async (kw: string, nextPage = page, nextPageSize = pageSize) => {
    // Card surfaces render only their own aggregate view; keep the page dataset idle until enabled.
    if (!enabled) return;
    const seq = ++seqRef.current;
    setLoading(true);
    setError('');
    try {
      const params: Record<string, unknown> = {
        withTree: true,
        withStats: true,
        withModuleTree: true,
        page: nextPage,
        pageSize: nextPageSize,
        sortBy,
        sortDir,
      };
      if (kw.trim()) params.keyword = kw.trim();
      if (priorities.length) params.priorities = priorities;
      if (statuses.length) params.statuses = statuses;
      if (requirementIds.length) params.requirementIds = requirementIds;
      if (requirementModule) params.requirementModule = requirementModule;
      if (moduleFilter?.kind === 'subtree') params.moduleSubtree = moduleFilter.path;
      if (moduleFilter?.kind === 'unclassified') params.unclassified = true;
      const res = await read('cases/list', params) as CaseListResponse;
      if (seq !== seqRef.current) return;
      setItems(res.items || []);
      setTotal(res.total || 0);
      // Scope-wide counts (the server ignores keyword/module/status for them): the stat chips
      // stay stable while a filter they set is on. Older workers do not send stats at all.
      setStats(res.stats || null);
      setModuleTree(res.moduleTree || null);
      const requirements = res.tree?.requirements || [];
      setRequirementIndex(requirements);
      setTreeTruncated(Boolean(res.tree?.truncated));
      // Snapshot coordinates render immediately; resolve missing/renamed coordinates through the
      // optional Requirements plugin, then rebuild the same tree once.
      void resolveRequirementCoords(requirements.map((item) => item.id)).then(() => {
        if (seq !== seqRef.current) return;
        setRequirementIndex(requirements.map((item) => {
          const coords = getRequirementCoords(item.id);
          if (!coords) return item;
          const changeTag = coords.changeTag || item.changeTag || '';
          const gone = changeTag === 'deleted' || coords.archived === true;
          return {
            ...item,
            // coords 是需求侧解析到的实时真值：文档 / 模块归属被移除后（值变空，如模块删除经
            // 外键置空）树要跟着重新分组，不能回退到关联那一刻的快照——快照名会让需求永远
            // 挂在幽灵文档 / 模块下（useCases.test.ts 有两种口径的对照用例）。
            documentId: coords.documentId,
            documentName: coords.documentName,
            moduleId: coords.moduleId,
            moduleName: coords.moduleName,
            ...(changeTag ? { changeTag } : {}),
            ...(gone ? { change: 'deleted' } : {}),
          };
        }));
      });
    } catch (e) {
      if (seq !== seqRef.current) return;
      setError(resolveError(e, t.errorCodes, lang));
      setItems([]);
      setTotal(0);
      setStats(null);
      setModuleTree(null);
      setRequirementIndex([]);
      setTreeTruncated(false);
    } finally {
      if (seq === seqRef.current) setLoading(false);
    }
  }, [enabled, priorities, statuses, requirementIds, requirementModule, moduleFilter, lang, t, page, pageSize, scopePref, sortBy, sortDir]);

  // Keep the latest query runner for debounced searches; state setters during the delay would
  // otherwise make the timer use a stale page closure.
  const fetchRef = useRef(fetchList);
  useEffect(() => { fetchRef.current = fetchList; });

  // Documents and functional modules come from Requirements Management (weak interop): the tree
  // keeps every document/module even when no case links a requirement under it yet. Any failure
  // degrades to the snapshot grouping built from the linked requirements above.
  useEffect(() => {
    if (!enabled) {
      setDocCatalog([]);
      return;
    }
    let cancelled = false;
    const projectVersionId = scopePref === 'current' && versionId ? versionId : undefined;
    void fetchRequirementDocs({ projectVersionId }).then(
      (docs) => { if (!cancelled) setDocCatalog(docs); },
      () => { if (!cancelled) setDocCatalog([]); },
    );
    return () => { cancelled = true; };
  }, [enabled, scopePref, versionId]);

  // The tree index is per version scope: a stale requirement filter would hide every row after
  // switching the host version/scope, so the selection resets with the scope boundary. A stale
  // placeholder node may no longer exist after the switch, so it clears too.
  useEffect(() => {
    const key = `${versionId}|${scopePref}`;
    if (scopeKeyRef.current === key) return;
    scopeKeyRef.current = key;
    setPlaceholder(null);
    setRequirementIds((prev) => (prev.length ? [] : prev));
    setRequirementModule('');
    setModuleFilter((prev) => (prev ? null : prev));
    setPage((prev) => (prev === 1 ? prev : 1));
  }, [versionId, scopePref]);

  // Debounced keyword search always starts a new filtered query on page 1.
  const setKeywordDebounced = useCallback((kw: string) => {
    setPlaceholder(null);
    setKeyword(kw);
    setPage(1);
    setSelectedIds(new Set());
    if (debounceRef.current) clearTimeout(debounceRef.current);
    debounceRef.current = setTimeout(() => { void fetchRef.current(kw, 1, pageSize); }, 250);
  }, [pageSize]);

  // Filter, page, size and version changes are one reload boundary; changing them also invalidates
  // the current-page selection. A visible placeholder owns the list area instead: no query runs
  // (a placeholder node has no requirement ids to filter by) until some filter change clears it.
  // Disabling the hook also cancels a pending debounce and any in-flight request without leaving
  // a stale loading state.
  useEffect(() => {
    if (!enabled) {
      if (debounceRef.current) clearTimeout(debounceRef.current);
      seqRef.current += 1;
      setLoading(false);
      return;
    }
    if (placeholder) return;
    setSelectedIds(new Set());
    void fetchList(keyword);
    return () => {
      if (debounceRef.current) clearTimeout(debounceRef.current);
    };
  }, [enabled, priorities, statuses, requirementIds, requirementModule, moduleFilter, versionId, scopePref, page, pageSize, placeholder, sortBy, sortDir]); // eslint-disable-line

  const refresh = useCallback(() => {
    if (!enabled) return;
    // Leaving the placeholder view is the honest refresh: an edit saved elsewhere changes the
    // real list, and the stale empty state would keep hiding it.
    if (placeholder) {
      setPlaceholder(null);
      return;
    }
    // Deleting the last row on a non-first page would otherwise leave an empty current page.
    if (!items.length && page > 1) setPage(page - 1);
    else void fetchList(keyword);
  }, [enabled, items.length, page, fetchList, keyword, placeholder]);

  const changePage = useCallback((nextPage: number) => setPage(nextPage), []);
  const changePageSize = useCallback((nextPageSize: number) => {
    setPageSize(nextPageSize);
    setPage(1);
  }, []);
  const changeSort = useCallback((nextSortBy: CaseSortKey, nextSortDir: TableSortDir) => {
    setSortBy(nextSortBy);
    setSortDir(nextSortDir);
    setPage(1);
  }, []);

  const toggleSelect = useCallback((id: string) => {
    setSelectedIds((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id); else next.add(id);
      return next;
    });
  }, []);

  const selectAll = useCallback((checked: boolean) => {
    if (checked) setSelectedIds(new Set(items.map((it) => it.id)));
    else setSelectedIds(new Set());
  }, [items]);

  const clearSelection = useCallback(() => setSelectedIds(new Set()), []);

  const tree = useMemo(() => buildRequirementTree(
    requirementIndex,
    lang,
    t.noDocument,
    t.noModule,
    docCatalog,
  ), [requirementIndex, lang, t, docCatalog]);

  const selectRequirements = useCallback((ids: string[], moduleName = '') => {
    setPlaceholder(null);
    setModuleFilter((prev) => (prev ? null : prev));
    setRequirementIds(ids);
    setRequirementModule(moduleName);
    setPage(1);
  }, []);

  // Selecting a module directory (or unclassified) switches the single active tree filter to
  // the module axis: requirement ids and any placeholder view are cleared.
  const selectModule = useCallback((filter: ModuleFilter | null) => {
    setPlaceholder(null);
    setModuleFilter(filter);
    setRequirementIds((prev) => (prev.length ? [] : prev));
    setRequirementModule('');
    setPage(1);
  }, []);

  // Clicking a document/module with no linked cases yet selects it and shows the dedicated empty
  // state; any later filter change (including a real tree selection) exits the placeholder view.
  const selectPlaceholder = useCallback((node: TreePlaceholderSelection) => {
    setPlaceholder(node);
    setItems([]);
    setTotal(0);
    setSelectedIds(new Set());
    setRequirementIds((prev) => (prev.length ? [] : prev));
    setRequirementModule('');
    setModuleFilter((prev) => (prev ? null : prev));
    setPage(1);
  }, []);

  // The filter setters are wrapped so leaving the placeholder view is owned by one place; the
  // reload effect then refetches with the changed filter in the same render batch.
  const setPrioritiesWrapped = useCallback((v: string[]) => {
    setPlaceholder(null);
    setPriorities(v);
  }, []);
  const setStatusesWrapped = useCallback((v: string[]) => {
    setPlaceholder(null);
    setStatuses(v);
  }, []);

  return {
    items, total, page, pageSize, loading, error, tree, treeTruncated,
    moduleTree, moduleDocs: docCatalog, moduleFilter, selectModule,
    activeRequirementModule: requirementModule,
    stats,
    keyword, setKeywordDebounced,
    priorities, setPriorities: setPrioritiesWrapped,
    statuses, setStatuses: setStatusesWrapped,
    requirementIds, selectRequirements,
    placeholder, selectPlaceholder,
    selectedIds, toggleSelect, selectAll, clearSelection,
    changePage, changePageSize, sortBy, sortDir, changeSort,
    refresh,
  };
}

/** Perform a review action on a case. */
export async function reviewCase(caseId: string, action: 'approve' | 'reject' | 'submit'): Promise<void> {
  await write('cases/review', { id: caseId, action });
}

export async function batchReview(ids: string[], action: 'approve' | 'reject'): Promise<{ ok: boolean; skipped: number }> {
  const res = await write('cases/review-batch', { ids, action }) as {
    ok?: boolean;
    skipped?: unknown;
  };
  // The worker reports skipped rows as [{id, reason}]; older callers only read a count.
  const skipped = Array.isArray(res?.skipped)
    ? res.skipped.length
    : Number(res?.skipped) || 0;
  return { ok: Boolean(res?.ok), skipped };
}

export async function deleteCase(id: string): Promise<void> {
  await write('cases/delete', { id });
  // Linked plugins mark deletions through this best-effort side channel; a failed mark
  // must not turn an already-successful delete into an error.
  await notifyCasesDeleted([id]);
}

export async function batchDelete(ids: string[]): Promise<{ deleted: number; skipped: number }> {
  const res = await write('cases/delete-batch', { ids }) as {
    deleted?: { id?: string }[] | number;
    skipped?: unknown[];
  };
  const deletedRows = Array.isArray(res?.deleted) ? res.deleted : [];
  await notifyCasesDeleted(deletedRows.map((row) => row?.id).filter(Boolean));
  return { deleted: deletedRows.length, skipped: Array.isArray(res?.skipped) ? res.skipped.length : 0 };
}

/** Create an empty module directory in the current project version. */
export async function createModule(name: string): Promise<void> {
  await write('modules/create', { name });
}

/** Rename a module directory (and its subtree) across the project's versions. */
export async function renameModule(from: string, to: string): Promise<void> {
  await write('modules/rename', { from, to });
}

/** Delete a module directory subtree with every case under it; notifies linked plugins about
 * the deleted case ids (bounded by the worker to 200 per deletion). */
export async function deleteModule(
  name: string,
  allVersions: boolean,
): Promise<{ removedCases: number }> {
  const res = await write('modules/delete', {
    name,
    ...(allVersions ? { allVersions: true } : {}),
  }) as { removedCases?: unknown; removedCaseIds?: unknown } | null;
  const ids = Array.isArray(res?.removedCaseIds) ? res.removedCaseIds : [];
  await notifyCasesDeleted(ids);
  return { removedCases: Number(res?.removedCases) || 0 };
}
