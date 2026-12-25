/**
 * 接口页签：左侧接口树（Ant Design Tree）+ 右侧调试台（DebugPane）。
 * 树支持多级目录（/ 分隔，api_modules 注册 + api.module 去重 + 空目录）、接口（展开按需取
 * 接口用例，全量取数 + 展开缓存）、树内搜索（250ms 去抖 + Enter 立即，搜索时全部目录摊开）、
 * 计数徽标（目录行 = 子树内接口用例数、接口行 = 名下接口用例数，都取 `apis/list` 的
 * `itemCount`，不依赖展开；WHTEST-2510）、
 * 批量选择（目录 / 接口 / 用例，目录与接口按级联连带删除：勾目录带全部接口与用例、
 * 勾接口带名下用例，展示上同步勾选）与行内 ⋯ 菜单（标记状态 /
 * 编辑 / 删除）。接口用例必须挂在接口下。右侧调试台是 DebugPane：点接口行调该接口、点用例行
 * 内联编辑、行内「新建接口用例」进新建模式；头部「新建接口用例」先弹接口选择框。
 */
import React, { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { App as AntdApp, Button, Dropdown, Skeleton, Spin, Tooltip } from 'antd';
import type { DataNode } from 'antd/es/tree';
import type { MenuProps } from 'antd';
import {
  AlertTriangle,
  Check,
  Clock,
  Copy,
  Download,
  Ellipsis,
  EllipsisVertical,
  FileText,
  FolderPlus,
  Pencil,
  Plus,
  RefreshCcw,
  Search,
  Sparkles,
  Trash2,
  Upload,
  X,
} from 'lucide-react';
import { AppIcon } from '../../components/icon/AppIcon';
import { AppSearch } from '../../components/search';
import { AppTree, type AppTreeRef } from '../../components/tree';
import { EmptyData } from '../../components/empty';
import { useConfirmAction } from '../../components/ConfirmDialog';
import { MethodBadge } from '../../components/badges';
import { useHost } from '../../hooks/useHost';
import { getCopy } from '../../i18n';
import { canWriteLibrary, computeScope, read, resolveError, saveExport, write, type ExportResult } from '../../api';
import { SEARCH_DEBOUNCE_MS, TOAST_LONG_MS } from '../../constants';
import { num } from '../../utils/format';
import { canOpenClone, type TabProps } from './ApiTestingPage';
import {
  DebugPane,
  type DebugApiUpdate,
  type DebugPaneHandle,
  type DebugPaneNewCaseSeed,
} from './components/DebugPane';
import { ApiDialog } from './components/ApiDialog';
import { ImportDialog } from './components/ImportDialog';
import { GroupPromptDialog, PickApiDialog, type GroupPromptRequest } from './components/ApiTreeDialogs';
import {
  buildDirectoryTree,
  caseCountOf,
  compareDirs,
  directoryPaths,
  encodeDir,
  newCaseGroupState,
  normalizeDirPath,
  normalizeItems,
  normalizeModules,
  strText,
  subtreeCaseCount,
  type ApiCaseRow,
  type ApiRow,
  type CaseGroupState,
  type DirNode,
} from './components/apiTreeModel';

/** 树的选中状态（右侧调试台跟着切）。 */
export type ApiSelection =
  | { kind: 'api'; id: string }
  | { kind: 'case'; node: ApiCaseRow; apiId?: string }
  | { kind: 'new-case'; seed: DebugPaneNewCaseSeed }
  | null;

export interface ApiTabProps extends TabProps {
  /** 页头「AI 生成」入口：页面接线 AI 弹窗后传入；缺省时按钮禁用。 */
  onOpenAi?: () => void;
}

interface TreeState {
  items: ApiRow[];
  /** 全量取数的服务端总数：items.length < total 说明触顶（树上尾部的「截断」提示行用它）。 */
  total: number;
  keyword: string;
  /** 目录路径：接口上的 module 去重 + 注册表里还没有挂接口的空目录（来自 apis/list 的 modules）。 */
  modules: string[];
  loading: boolean;
  loaded: boolean;
  error: unknown;
  seq: number;
  /** 显式展开的目录（键是完整目录路径，'' = 无目录）：默认全部收起。 */
  expandedDirs: Set<string>;
  /** 展开的节点（接口 id）。 */
  expanded: Set<string>;
  /** 每组接口用例的取数状态（展开缓存）。 */
  cases: Map<string, CaseGroupState>;
  selecting: boolean;
  pickedApis: Set<string>;
  pickedCases: Set<string>;
  /** 勾选的目录（完整路径）：目录按整体删除，删除时其中的接口与接口用例由后端级联清掉。 */
  pickedDirs: Set<string>;
  deleting: boolean;
  exporting: boolean;
  /** 搜索词已变、去抖还没落：搜索框里的小转圈先转起来。 */
  searchWaiting: boolean;
}

/** 树节点的轻量元信息：树结构缓存只存它，标题在 titleRender 里按可见行现渲染。 */
type TreeMeta =
  // dir.count = 子树内接口用例数（'' = 无目录组，同样按名下用例数求和）。
  | { kind: 'dir'; path: string; name: string; count: number }
  | { kind: 'api'; api: ApiRow }
  | { kind: 'case'; cse: ApiCaseRow; apiId: string }
  | { kind: 'add'; apiId: string }
  | { kind: 'loading' }
  | { kind: 'empty' }
  | { kind: 'error'; apiId: string; error: unknown }
  | { kind: 'truncated'; total: number };

function createState(): TreeState {
  return {
    items: [],
    total: 0,
    keyword: '',
    modules: [],
    loading: false,
    loaded: false,
    error: null,
    seq: 0,
    expandedDirs: new Set(),
    expanded: new Set(),
    cases: new Map(),
    selecting: false,
    pickedApis: new Set(),
    pickedCases: new Set(),
    pickedDirs: new Set(),
    deleting: false,
    exporting: false,
    searchWaiting: false,
  };
}

/** 删除接口 / 接口用例的响应里点名被动过步骤的场景：取出来按 id 去重（两路删除可能命中同一场景）。 */
function removedScenariosOf(res: unknown): { rows: Record<string, unknown>[]; total: number } {
  const raw = (res as { removedFromScenarios?: unknown } | null)?.removedFromScenarios;
  const byId = new Map<string, Record<string, unknown>>();
  for (const x of Array.isArray(raw) ? raw : []) {
    if (!x || typeof x !== 'object') continue;
    const row = x as Record<string, unknown>;
    byId.set(strText(row.id), row);
  }
  const rows = [...byId.values()];
  const declared = Number((res as { removedFromScenariosTotal?: unknown } | null)?.removedFromScenariosTotal);
  return { rows, total: Number.isFinite(declared) && declared > 0 ? declared : rows.length };
}

/** 被动过步骤的场景拼成提示：计数用后端总数，名字最多点名 3 个，多出的用「等」收尾。 */
function scenarioToastText(
  removed: { rows: Record<string, unknown>[]; total: number },
): [number, string, boolean] {
  const names = removed.rows
    .slice(0, 3)
    .map((sx) => `${strText(sx.code)} ${strText(sx.name)}`.trim())
    .join('、');
  return [removed.total, names, removed.total > 3];
}

export function ApiTab({ active, revision, scopeKey, afterWrite, openClone, onOpenAi }: ApiTabProps) {
  const host = useHost();
  const t = getCopy(host.lang);
  const { message } = AntdApp.useApp();
  const { dialog: confirmDialog, ask: confirmAsk } = useConfirmAction();

  /* ---------- 树状态：与原生 S 对象同构的可变状态 + 渲染计数 ---------- */
  const stRef = useRef<TreeState>(null!);
  if (!stRef.current) stRef.current = createState();
  const st = stRef.current;
  const [tick, setTick] = useState(0);
  const bump = useCallback(() => setTick((n) => n + 1), []);
  /** 结构性变化（items / modules / keyword / cases / 批量勾选目录等）才递增，用于树数据缓存失效。 */
  const [treeRev, setTreeRev] = useState(0);
  const bumpTree = useCallback(() => {
    setTreeRev((n) => n + 1);
    setTick((n) => n + 1);
  }, []);

  /* ---------- 选中状态（右侧调试台跟着切） ---------- */
  const [selected, setSelected] = useState<ApiSelection>(null);
  const selectedRef = useRef<ApiSelection>(null);
  selectedRef.current = selected;

  /* ---------- 弹窗 / 抽屉状态 ---------- */
  const [drawer, setDrawer] = useState<{ open: boolean; id: string; prefillModule?: string }>({ open: false, id: '' });
  const [importOpen, setImportOpen] = useState(false);
  const [pickApiOpen, setPickApiOpen] = useState(false);
  const [pickApis, setPickApis] = useState<ApiRow[]>([]);
  const [pickApiCapped, setPickApiCapped] = useState(0);
  const [groupPrompt, setGroupPrompt] = useState<GroupPromptRequest | null>(null);

  const [keywordInput, setKeywordInput] = useState('');

  const wrapRef = useRef<HTMLDivElement | null>(null);
  const treeHostRef = useRef<HTMLDivElement | null>(null);
  const treeRef = useRef<AppTreeRef | null>(null);
  const [treeHeight, setTreeHeight] = useState(0);
  const searchTimerRef = useRef<number | null>(null);
  const debugRef = useRef<DebugPaneHandle | null>(null);
  const newCaseNonceRef = useRef(0);

  /* ---------- 虚拟滚动：量树视口高度（隐藏面板时为 0，保留上次高度避免退回全量渲染） ---------- */
  useLayoutEffect(() => {
    const el = treeHostRef.current;
    if (!el) return;
    const measure = () => {
      const next = Math.floor(el.clientHeight);
      if (next > 0) setTreeHeight((prev) => (prev === next ? prev : next));
    };
    measure();
    if (typeof ResizeObserver === 'undefined') {
      window.addEventListener('resize', measure);
      return () => window.removeEventListener('resize', measure);
    }
    const ro = new ResizeObserver(measure);
    ro.observe(el);
    return () => ro.disconnect();
  }, []);

  const writable = canWriteLibrary();

  /* ---------- 取数（seq 防竞态，晚到的旧响应丢弃） ---------- */

  const loadCasesRef = useRef<(key: string) => Promise<void>>(async () => {});
  const loadRef = useRef<(options?: { top?: boolean }) => Promise<void>>(async () => {});

  const loadCases = useCallback(
    async (key: string) => {
      const s = stRef.current;
      const cs = s.cases.get(key) || newCaseGroupState();
      s.cases.set(key, cs);
      const seq = ++cs.seq;
      cs.loading = true;
      cs.error = null;
      bumpTree();
      try {
        const res = (await read('tests/list', { apiId: key, all: true })) as { items?: unknown; total?: unknown } | null;
        if (seq !== cs.seq) return;
        cs.items = (Array.isArray(res?.items) ? res.items : []).filter(
          (x): x is ApiCaseRow => Boolean(x) && typeof x === 'object' && strText((x as ApiCaseRow).id) !== '',
        );
        cs.total = Number(res?.total) || 0;
        cs.loaded = true;
      } catch (err) {
        if (seq !== cs.seq) return;
        cs.error = err;
        cs.loaded = true;
      } finally {
        if (seq === cs.seq) {
          cs.loading = false;
          bumpTree();
        }
      }
    },
    [bumpTree],
  );

  const load = useCallback(
    async (options: { top?: boolean } = {}) => {
      const s = stRef.current;
      const seq = ++s.seq;
      s.loading = true;
      s.error = null;
      bump();
      try {
        const res = (await read('apis/list', {
          all: true,
          ...(s.keyword ? { keyword: s.keyword } : {}),
        })) as { items?: unknown; modules?: unknown; total?: unknown } | null;
        if (seq !== s.seq) return;
        s.items = normalizeItems(res?.items);
        s.modules = normalizeModules(res?.modules);
        s.total = Number(res?.total) || 0;
        s.loaded = true;
      } catch (err) {
        if (seq !== s.seq) return;
        s.error = err;
        s.loaded = true;
      } finally {
        if (seq === s.seq) {
          s.loading = false;
        }
        bumpTree();
      }
      for (const key of s.expanded) {
        void loadCasesRef.current(key);
      }
      if (options.top) {
        if (wrapRef.current) wrapRef.current.scrollTop = 0;
        treeRef.current?.scrollTo({ top: 0 });
      }
    },
    [bump, bumpTree],
  );

  useEffect(() => {
    loadRef.current = load;
    loadCasesRef.current = loadCases;
  });

  /* ---------- 展开 / 收起与目录 ---------- */

  const toggleExpand = useCallback(
    (key: string) => {
      const s = stRef.current;
      if (s.expanded.has(key)) s.expanded.delete(key);
      else {
        s.expanded.add(key);
        const cs = s.cases.get(key);
        if (!cs || !cs.loaded) void loadCases(key);
      }
      bump();
    },
    [bump, loadCases],
  );

  const toggleDir = useCallback(
    (path: string) => {
      const s = stRef.current;
      if (s.keyword) return;
      if (s.expandedDirs.has(path)) s.expandedDirs.delete(path);
      else s.expandedDirs.add(path);
      bump();
    },
    [bump],
  );

  /* ---------- 树内搜索 ---------- */

  const runSearch = useCallback(
    (next: string) => {
      const s = stRef.current;
      s.keyword = next;
      s.searchWaiting = false;
      bumpTree();
      void loadRef.current({ top: true });
    },
    [bumpTree],
  );

  const onSearchInput = useCallback(
    (value: string) => {
      setKeywordInput(value);
      if (searchTimerRef.current !== null) {
        window.clearTimeout(searchTimerRef.current);
        searchTimerRef.current = null;
      }
      const next = value.trim();
      if (next === stRef.current.keyword) {
        if (stRef.current.searchWaiting) {
          stRef.current.searchWaiting = false;
          bump();
        }
        return;
      }
      stRef.current.searchWaiting = true;
      bump();
      searchTimerRef.current = window.setTimeout(() => {
        searchTimerRef.current = null;
        runSearch(next);
      }, SEARCH_DEBOUNCE_MS);
    },
    [bump, runSearch],
  );

  const flushSearch = useCallback(() => {
    if (searchTimerRef.current !== null) {
      window.clearTimeout(searchTimerRef.current);
      searchTimerRef.current = null;
    }
    const next = keywordInput.trim();
    if (next !== stRef.current.keyword) runSearch(next);
  }, [keywordInput, runSearch]);

  const clearSearch = useCallback(() => {
    if (searchTimerRef.current !== null) {
      window.clearTimeout(searchTimerRef.current);
      searchTimerRef.current = null;
    }
    setKeywordInput('');
    const s = stRef.current;
    s.searchWaiting = false;
    if (s.keyword) {
      s.keyword = '';
      bumpTree();
      void loadRef.current({ top: true });
    } else {
      bump();
    }
  }, [bump, bumpTree]);

  useEffect(
    () => () => {
      if (searchTimerRef.current !== null) window.clearTimeout(searchTimerRef.current);
    },
    [],
  );

  /* ---------- 范围变化重置 + 数据 effect ---------- */

  const resetState = useCallback(() => {
    const s = stRef.current;
    s.seq += 1;
    s.items = [];
    s.modules = [];
    s.total = 0;
    s.keyword = '';
    s.loading = false;
    s.loaded = false;
    s.error = null;
    s.expandedDirs.clear();
    s.expanded.clear();
    s.cases.clear();
    s.selecting = false;
    s.pickedApis = new Set();
    s.pickedCases = new Set();
    s.pickedDirs = new Set();
    s.deleting = false;
    s.exporting = false;
    s.searchWaiting = false;
    if (searchTimerRef.current !== null) {
      window.clearTimeout(searchTimerRef.current);
      searchTimerRef.current = null;
    }
    setKeywordInput('');
    setSelected(null);
    bumpTree();
  }, [bumpTree]);

  const prevScopeRef = useRef(scopeKey);
  const prevRevisionRef = useRef(revision);
  useEffect(() => {
    if (!active) return;
    const scopeChanged = prevScopeRef.current !== scopeKey;
    const revisionChanged = prevRevisionRef.current !== revision;
    prevScopeRef.current = scopeKey;
    prevRevisionRef.current = revision;
    if (scopeChanged) {
      resetState();
      void loadRef.current({ top: true });
      return;
    }
    if (revisionChanged) {
      stRef.current.cases.clear();
      void loadRef.current();
      return;
    }
    if (!stRef.current.loaded) void loadRef.current({ top: true });
  }, [active, revision, scopeKey, resetState]);

  /* ---------- 确认框 / 放弃调试 ---------- */

  const confirmAction = useCallback(
    (options: { title: string; content: string; okText: string; danger?: boolean }) =>
      confirmAsk({
        title: options.title,
        message: options.content,
        confirmLabel: options.okText,
        cancelLabel: t.cancel,
        tone: options.danger ? 'danger' : 'primary',
      }),
    [confirmAsk, t],
  );

  const confirmLeave = useCallback(async () => {
    const guard = debugRef.current;
    if (guard && typeof guard.confirmLeave === 'function') return guard.confirmLeave();
    return true;
  }, []);

  /* ---------- 选中接口 / 用例 ---------- */

  const selectItem = useCallback(
    async (item: ApiRow) => {
      if (!(await confirmLeave())) return;
      setSelected({ kind: 'api', id: item.id });
    },
    [confirmLeave],
  );

  const selectCase = useCallback(
    async (item: ApiCaseRow, apiId?: string) => {
      if (!(await confirmLeave())) return;
      setSelected({ kind: 'case', node: item, apiId });
    },
    [confirmLeave],
  );

  const openPickApi = useCallback(() => {
    const s = stRef.current;
    setPickApiOpen(true);
    if (!s.keyword) {
      setPickApis(s.items);
      setPickApiCapped(s.items.length < s.total ? s.total : 0);
      return;
    }
    setPickApis([]);
    setPickApiCapped(0);
    void (async () => {
      try {
        const res = (await read('apis/list', { all: true })) as { items?: unknown; total?: unknown } | null;
        const rows = normalizeItems(res?.items);
        setPickApis(rows);
        const total = Number(res?.total) || 0;
        setPickApiCapped(rows.length < total ? total : 0);
      } catch {
        setPickApis(s.items);
        setPickApiCapped(s.items.length < s.total ? s.total : 0);
      }
    })();
  }, []);

  const openCreateCase = useCallback(
    async (apiId: string) => {
      if (!(await confirmLeave())) return;
      newCaseNonceRef.current += 1;
      setSelected({ kind: 'new-case', seed: { apiId, nonce: newCaseNonceRef.current } });
    },
    [confirmLeave],
  );

  const applyApiStatus = useCallback(
    (apiId: string, status: string) => {
      const item = stRef.current.items.find((x) => x.id === String(apiId || ''));
      if (!item || item.status === status) return;
      item.status = status;
      bump();
    },
    [bump],
  );

  /* ---------- DebugPane 回调 ---------- */

  const onDebugWrite = useCallback(() => {
    afterWrite('apis');
  }, [afterWrite]);

  const onCasesChanged = useCallback(() => {
    const s = stRef.current;
    s.cases.clear();
    bumpTree();
    for (const key of s.expanded) void loadCasesRef.current(key);
    void loadRef.current();
  }, [bumpTree]);

  const onSavedCase = useCallback(
    (caseId: string, _isNew: boolean) => {
      if (!caseId) return;
      const cur = selectedRef.current;
      const group =
        cur?.kind === 'new-case'
          ? cur.seed.apiId
          : cur?.kind === 'case'
            ? cur.apiId
            : '';
      setSelected({ kind: 'case', node: { id: caseId }, apiId: group || undefined });
      const s = stRef.current;
      if (group) s.expanded.add(group);
      s.cases.clear();
      bumpTree();
      for (const key of s.expanded) void loadCasesRef.current(key);
      void loadRef.current();
      afterWrite('apis');
    },
    [afterWrite, bumpTree],
  );

  /* ---------- 接口用例的树行操作 ---------- */

  const onCaseRemoved = useCallback(
    (item: ApiCaseRow) => {
      const s = stRef.current;
      s.pickedCases.delete(item.id);
      if (selectedRef.current?.kind === 'case' && selectedRef.current.node.id === item.id) {
        setSelected(null);
      }
      onCasesChanged();
    },
    [onCasesChanged],
  );

  const removeCase = useCallback(
    async (item: ApiCaseRow) => {
      const ok = await confirmAction({
        title: t.deleteTestTitle,
        content: t.deleteTestMsg(strText(item.name)),
        okText: t.actionDelete,
        danger: true,
      });
      if (!ok) return;
      try {
        const res = (await write('tests/delete', { id: item.id })) as { removedFromScenarios?: unknown } | null;
        const removed = removedScenariosOf(res);
        if (!removed.rows.length) {
          message.success(t.deleted);
        } else {
          message.info(t.deletedFromScenarios(...scenarioToastText(removed)), TOAST_LONG_MS / 1000);
        }
        afterWrite('apis');
        onCaseRemoved(item);
      } catch (err) {
        const msg = resolveError(err);
        if (msg) message.error(msg);
      }
    },
    [afterWrite, confirmAction, message, onCaseRemoved, t],
  );

  /* ---------- 接口操作 ---------- */

  const removeApi = useCallback(
    async (item: ApiRow) => {
      const ok = await confirmAction({
        title: t.deleteApiTitle,
        content: t.deleteApiMsg(strText(item.name)),
        okText: t.actionDelete,
        danger: true,
      });
      if (!ok) return;
      const cur = selectedRef.current;
      const beingDebugged =
        (cur?.kind === 'api' && cur.id === item.id) ||
        (cur?.kind === 'case' && cur.apiId === item.id) ||
        (cur?.kind === 'new-case' && cur.seed.apiId === item.id);
      if (beingDebugged) {
        if (!(await confirmLeave())) return;
      }
      try {
        const res = (await write('apis/delete', { id: item.id })) as {
          removedFromScenarios?: unknown;
        } | null;
        if (beingDebugged) setSelected(null);
        const s = stRef.current;
        s.expanded.delete(item.id);
        s.cases.delete(item.id);
        const removed = removedScenariosOf(res);
        if (!removed.rows.length) {
          message.success(t.deleted);
        } else {
          message.info(t.deletedApiFromScenarios(...scenarioToastText(removed)), TOAST_LONG_MS / 1000);
        }
        afterWrite('apis');
        void loadRef.current();
      } catch (err) {
        const msg = resolveError(err);
        if (msg) message.error(msg);
      }
    },
    [afterWrite, confirmAction, confirmLeave, message, t],
  );

  const setStatus = useCallback(
    async (api: ApiRow, status: string) => {
      if (!canWriteLibrary()) {
        message.error(t.versionRequired);
        return;
      }
      try {
        const res = (await write('apis/set-status', { id: api.id, status })) as { item?: { status?: unknown } } | null;
        applyApiStatus(api.id, strText(res?.item?.status) || status);
      } catch (err) {
        const msg = resolveError(err);
        if (msg) message.error(msg);
      }
    },
    [applyApiStatus, message, t],
  );

  /* ---------- 批量删除 ---------- */

  const setSelecting = useCallback(
    (on: boolean) => {
      const s = stRef.current;
      s.selecting = Boolean(on);
      if (s.selecting) {
        s.pickedApis = new Set();
        s.pickedCases = new Set();
        s.pickedDirs = new Set();
      }
      bumpTree();
    },
    [bumpTree],
  );

  const togglePicked = useCallback(
    (kind: 'api' | 'case', id: string, on: boolean) => {
      const s = stRef.current;
      const set = kind === 'api' ? s.pickedApis : s.pickedCases;
      if (on) set.add(id);
      else set.delete(id);
      bump();
    },
    [bump],
  );

  const dirChecked = useCallback((path: string): boolean => {
    const s = stRef.current;
    if (s.pickedDirs.has(path)) return true;
    for (const picked of s.pickedDirs) {
      if (picked && path.startsWith(`${picked}/`)) return true;
    }
    return false;
  }, []);

  const dirLocked = useCallback(
    (path: string): boolean => !stRef.current.pickedDirs.has(path) && dirChecked(path),
    [dirChecked],
  );

  const togglePickedDir = useCallback(
    (path: string, on: boolean) => {
      const s = stRef.current;
      if (on) s.pickedDirs.add(path);
      else s.pickedDirs.delete(path);
      bumpTree();
    },
    [bumpTree],
  );

  const clearSelectionUnderDirs = useCallback(
    (deletedDirs: string[]) => {
      if (!deletedDirs.length) return;
      const s = stRef.current;
      const under = (module: unknown): boolean => {
        const path = normalizeDirPath(module);
        return Boolean(path) && deletedDirs.some((dir) => path === dir || path.startsWith(`${dir}/`));
      };
      const cur = selectedRef.current;
      if (!cur) return;
      const moduleOfApiId = (apiId: string | undefined): unknown =>
        apiId ? s.items.find((x) => x.id === apiId)?.module : undefined;
      const targetModule =
        cur.kind === 'api'
          ? moduleOfApiId(cur.id)
          : cur.kind === 'case'
            ? moduleOfApiId(cur.apiId)
            : cur.kind === 'new-case'
              ? moduleOfApiId(cur.seed.apiId)
              : undefined;
      if (typeof targetModule === 'string' && targetModule && under(targetModule)) setSelected(null);
    },
    [],
  );

  const batchDelete = useCallback(async () => {
    const s = stRef.current;
    if (s.deleting) return;
    const pickedDirs = [...s.pickedDirs];
    const dirs = pickedDirs.filter(
      (dir) => !pickedDirs.some((other) => other !== dir && dir.startsWith(`${other}/`)),
    );
    const inPickedDir = (module: string): boolean =>
      dirs.some((dir) => module === dir || module.startsWith(`${dir}/`));
    const apiIds = [...s.pickedApis].filter((id) => {
      const api = s.items.find((x) => x.id === id);
      return !api || !inPickedDir(normalizeDirPath(api.module));
    });
    const casesUnderDirs = new Set<string>();
    const casesUnderApis = new Set<string>();
    for (const [key, cs] of s.cases) {
      if (s.pickedApis.has(key)) for (const c of cs.items) casesUnderApis.add(c.id);
      const api = s.items.find((x) => x.id === key);
      if (api && inPickedDir(normalizeDirPath(api.module))) {
        for (const c of cs.items) casesUnderDirs.add(c.id);
      }
    }
    // 名下用例已随接口由 apis/delete 级联删掉：显式勾过的也不重复发 tests/delete。
    const caseIds = [...s.pickedCases].filter((id) => !casesUnderDirs.has(id) && !casesUnderApis.has(id));
    if (!dirs.length && !apiIds.length && !caseIds.length) return;
    if (!canWriteLibrary()) {
      message.error(t.versionRequired);
      return;
    }
    const dirAllVersions = computeScope() === 'all';
    const ok = await confirmAction({
      title: t.batchDeleteTitle,
      content: t.batchDeleteMsg(dirs.length, apiIds.length, caseIds.length, dirAllVersions),
      okText: t.actionDelete,
      danger: true,
    });
    if (!ok) return;
    s.deleting = true;
    bump();
    try {
      const touched = new Map<string, Record<string, unknown>>();
      let declaredMax = 0;
      let removedApis = 0;
      let removedCases = 0;
      const collect = (res: unknown) => {
        const one = removedScenariosOf(res);
        for (const row of one.rows) touched.set(strText(row.id), row);
        if (one.total > one.rows.length) declaredMax = Math.max(declaredMax, one.total);
        const counts = (res ?? {}) as { removedApis?: unknown; removedCases?: unknown };
        removedApis += Number(counts.removedApis) || 0;
        removedCases += Number(counts.removedCases) || 0;
      };
      const failedDirs: string[] = [];
      for (const dir of dirs) {
        try {
          collect(await write('modules/delete', { name: dir, ...(dirAllVersions ? { allVersions: true } : {}) }));
        } catch (dirErr) {
          failedDirs.push(dir);
          const dirMsg = resolveError(dirErr);
          if (dirMsg) message.error(dirMsg);
        }
      }
      if (apiIds.length) collect(await write('apis/delete', { ids: apiIds }));
      if (caseIds.length) collect(await write('tests/delete', { ids: caseIds }));
      const cur = selectedRef.current;
      const hadSelectedApi = cur?.kind === 'api' ? apiIds.includes(cur.id) : false;
      const hadSelectedCase = cur?.kind === 'case' ? caseIds.includes(cur.node.id) : false;
      if (hadSelectedApi || hadSelectedCase) setSelected(null);
      const dirsDeleted = dirs.length - failedDirs.length;
      if (dirsDeleted > 0) clearSelectionUnderDirs(dirs);
      for (const id of apiIds) s.expanded.delete(id);
      for (const dir of dirs) if (!failedDirs.includes(dir)) s.expandedDirs.delete(dir);
      s.cases.clear();
      s.deleting = false;
      setSelecting(false);
      const removed = { rows: [...touched.values()], total: Math.max(declaredMax, touched.size) };
      const anySuccess = apiIds.length > 0 || caseIds.length > 0 || dirsDeleted > 0;
      if (!removed.rows.length) {
        if (anySuccess) {
          if (dirsDeleted > 0) message.success(t.deletedGroupOk(removedApis, removedCases));
          else message.success(t.deleted);
        }
      } else if (apiIds.length || dirsDeleted > 0) {
        message.info(t.deletedApiFromScenarios(...scenarioToastText(removed)), TOAST_LONG_MS / 1000);
      } else {
        message.info(t.deletedFromScenarios(...scenarioToastText(removed)), TOAST_LONG_MS / 1000);
      }
      if (failedDirs.length) {
        const names = failedDirs.slice(0, 3).join('、');
        message.warning(t.dirDeleteFailed(names, failedDirs.length > 3), TOAST_LONG_MS / 1000);
      }
      afterWrite('apis');
      await loadRef.current();
    } catch (err) {
      s.deleting = false;
      bump();
      const msg = resolveError(err);
      if (msg) message.error(msg);
      afterWrite('apis');
      await loadRef.current();
    }
  }, [afterWrite, clearSelectionUnderDirs, confirmAction, message, setSelecting, t, bump]);

  /* ---------- 导出 ---------- */

  const exportApis = useCallback(async () => {
    const s = stRef.current;
    if (s.exporting) return;
    s.exporting = true;
    bump();
    try {
      const res = (await read('exports/run', { kind: 'apis' })) as ExportResult;
      const saved = await saveExport(res);
      if (saved.truncated) message.warning(t.exportTruncated(num(saved.exported), num(saved.total)));
    } catch (err) {
      const msg = resolveError(err);
      if (msg) message.error(msg);
    } finally {
      s.exporting = false;
      bump();
    }
  }, [bump, message, t]);

  /* ---------- 目录与接口快捷操作 ---------- */

  const removeGroup = useCallback(
    async (name: string) => {
      const allVersions = computeScope() === 'all';
      const ok = await confirmAction({
        title: t.deleteGroupTitle,
        content: t.deleteGroupMsg(name, allVersions),
        okText: t.actionDelete,
        danger: true,
      });
      if (!ok) return;
      try {
        const res = (await write('modules/delete', { name, ...(allVersions ? { allVersions: true } : {}) })) as {
          removedApis?: unknown;
          removedCases?: unknown;
          removedFromScenarios?: unknown;
        } | null;
        stRef.current.expandedDirs.delete(name);
        clearSelectionUnderDirs([name]);
        const removed = removedScenariosOf(res);
        if (!removed.rows.length) {
          message.success(t.deletedGroupOk(Number(res?.removedApis) || 0, Number(res?.removedCases) || 0));
        } else {
          message.info(t.deletedApiFromScenarios(...scenarioToastText(removed)), TOAST_LONG_MS / 1000);
        }
        afterWrite('apis');
        void loadRef.current();
      } catch (err) {
        const msg = resolveError(err);
        if (msg) message.error(msg);
      }
    },
    [afterWrite, clearSelectionUnderDirs, confirmAction, message, t],
  );

  const openRenameGroup = useCallback((name: string) => {
    const idx = name.lastIndexOf('/');
    const parent = idx >= 0 ? name.slice(0, idx) : '';
    setGroupPrompt({ kind: 'rename', target: name, parent });
  }, []);

  const onDirMenu = useCallback(
    (path: string, key: string) => {
      if (!path) return;
      if (key === 'new-subdir') setGroupPrompt({ kind: 'create', parent: path });
      else if (key === 'rename-group') openRenameGroup(path);
      else if (key === 'delete-group') void removeGroup(path);
    },
    [openRenameGroup, removeGroup],
  );

  const onApiMenu = useCallback(
    (api: ApiRow, key: string) => {
      if (key === 'set-status') void setStatus(api, api.status === 'tested' ? 'pending' : 'tested');
      else if (key === 'edit') setDrawer({ open: true, id: api.id });
      else if (key === 'delete') void removeApi(api);
    },
    [removeApi, setStatus],
  );

  /* ---------- 抽屉 / 导入 / 目录对话框的收尾 ---------- */

  const onApiSaved = useCallback(
    async (item: ApiRow | null, isCreate: boolean) => {
      if (item && strText(item.id)) {
        debugRef.current?.updateApi(item as unknown as DebugApiUpdate);
      }
      afterWrite('apis');
      await loadRef.current();
      if (isCreate && item && strText(item.id)) {
        const s = stRef.current;
        const created = s.items.find((x) => x.id === strText(item.id)) || item;
        await selectItem(created);
      }
    },
    [afterWrite, selectItem],
  );

  const onImported = useCallback(() => {
    afterWrite('apis');
    void loadRef.current();
  }, [afterWrite]);

  const onGroupPromptDone = useCallback(
    (req: GroupPromptRequest | null) => {
      const s = stRef.current;
      if (req?.kind === 'create' && req.parent) s.expandedDirs.add(req.parent);
      if (req?.kind === 'rename') s.expandedDirs.add(req.target);
      afterWrite('apis');
      void loadRef.current();
    },
    [afterWrite],
  );

  /* ---------- 树节点渲染（Ant Design Tree） ---------- */

  // 直接读可变 ref，靠 treeRev 版本号（结构性变化时才递增）失效，避免每次渲染重排目录。
  const allDirPaths = useMemo(() => directoryPaths(st.items, st.modules, host.lang), [treeRev, host.lang]);
  const groupPromptPaths = useMemo(() => {
    if (groupPrompt?.kind === 'rename') {
      const target = groupPrompt.target;
      return allDirPaths.filter((p) => p !== target && !p.startsWith(`${target}/`));
    }
    return allDirPaths;
  }, [allDirPaths, groupPrompt]);

  const versionTag = (versionId: unknown): React.ReactNode => {
    const vid = strText(versionId);
    if (!vid || computeScope() === 'current') return null;
    const name = (host.versions || []).find((v) => v && v.id === vid)?.name || '';
    if (!name) return null;
    return (
      <span className="at-ver" title={name}>
        {name}
      </span>
    );
  };

  const dirMenuItems = (): MenuProps['items'] => [
    { key: 'new-subdir', icon: <AppIcon icon={FolderPlus} size={14} />, label: t.newSubdirectory, disabled: !writable },
    { key: 'rename-group', icon: <AppIcon icon={Pencil} size={14} />, label: t.actionRename, disabled: !writable },
    { key: 'delete-group', icon: <AppIcon icon={Trash2} size={14} />, label: t.actionDelete, danger: true, disabled: !writable },
  ];

  const apiMenuItems = (api: ApiRow): MenuProps['items'] => {
    const tested = api.status === 'tested';
    return [
      {
        key: 'set-status',
        icon: <AppIcon icon={tested ? Clock : Check} size={14} />,
        label: tested ? t.markPending : t.markTested,
        disabled: !writable,
      },
      { key: 'edit', icon: <AppIcon icon={FileText} size={14} />, label: t.actionEdit },
      { key: 'delete', icon: <AppIcon icon={Trash2} size={14} />, label: t.actionDelete, danger: true, disabled: !writable },
    ];
  };

  const renderMenuTrigger = (items: MenuProps['items'], onPick: (key: string) => void, label: string) => (
    <Dropdown
      trigger={['click']}
      menu={{
        items,
        onClick: ({ key, domEvent }) => {
          domEvent.stopPropagation();
          onPick(key);
        },
      }}
    >
      <Button
        type="text"
        className="at-tree-action"
        icon={<AppIcon icon={EllipsisVertical} size={14} />}
        title={label}
        aria-label={label}
        onClick={(e) => e.stopPropagation()}
      />
    </Dropdown>
  );

  const renderDirTitle = (node: { path: string; name: string; count: number }): React.ReactNode => {
    const label = node.name || t.noModule;
    return (
      <span className="at-tree-row at-tree-row--dir">
        <span className="at-tree-name" title={label}>
          {label}
        </span>
        <span className="at-tree-count" title={t.colTestItems}>
          {num(node.count)}
        </span>
        {node.path ? (
          <span className="at-tree-actions">
            {renderMenuTrigger(dirMenuItems(), (key) => onDirMenu(node.path, key), t.moreActions)}
          </span>
        ) : null}
      </span>
    );
  };

  const renderApiTitle = (item: ApiRow): React.ReactNode => (
    <span className="at-tree-row at-tree-row--api">
      <MethodBadge method={strText(item.method)} />
      <span className="at-tree-name" title={strText(item.name)}>
        {strText(item.name)}
      </span>
      <span className="at-tree-count" title={t.colTestItems}>
        {num(caseCountOf(item))}
      </span>
      <span className="at-tree-actions">
        {renderMenuTrigger(apiMenuItems(item), (key) => onApiMenu(item, key), t.moreActions)}
      </span>
    </span>
  );

  const renderCaseTitle = (item: ApiCaseRow, apiId: string): React.ReactNode => (
    <span className="at-tree-row at-tree-row--case">
      <span className="at-tree-name" title={strText(item.name)}>
        {strText(item.name)}
      </span>
      {versionTag(item.versionId)}
      {/* 用例行不放行内操作：执行 = 调试台「发送」，删除 = 调试台头部（onDeleteCase）。 */}
    </span>
  );

  // 树结构缓存为轻量节点（不建 JSX），只有结构变化（treeRev）才重建；可见行的标题走 titleRender。
  const { treeData, metaByKey, hasUngrouped } = useMemo(() => {
    const s = stRef.current;
    const meta = new Map<string, TreeMeta>();
    const { root, ungrouped } = buildDirectoryTree(s.items, s.modules, s.keyword);

    const caseChildren = (apiId: string): DataNode[] => {
      const out: DataNode[] = [];
      const cs = s.cases.get(apiId);
      if (!cs || (!cs.loaded && !cs.loading) || (cs.loading && !cs.loaded)) {
        const loadingKey = `hint:${apiId}:loading`;
        meta.set(loadingKey, { kind: 'loading' });
        out.push({ key: loadingKey, title: '', selectable: false, checkable: false, isLeaf: true });
      } else {
        for (const item of cs.items) {
          const key = `c:${apiId}:${item.id}`;
          meta.set(key, { kind: 'case', cse: item, apiId });
          out.push({ key, title: '', isLeaf: true });
        }
        if (cs.error && !cs.items.length) {
          const key = `err:${apiId}`;
          meta.set(key, { kind: 'error', apiId, error: cs.error });
          out.push({ key, title: '', selectable: true, checkable: false, isLeaf: true });
        } else if (cs.items.length < cs.total) {
          const key = `trunc:${apiId}`;
          meta.set(key, { kind: 'truncated', total: cs.total });
          out.push({ key, title: '', selectable: false, checkable: false, isLeaf: true });
        }
      }
      const addKey = `add:${apiId}`;
      meta.set(addKey, { kind: 'add', apiId });
      out.push({ key: addKey, title: '', selectable: false, checkable: false, isLeaf: true });
      return out;
    };

    const apiNode = (item: ApiRow): DataNode => {
      const key = `a:${item.id}`;
      meta.set(key, { kind: 'api', api: item });
      const modulePath = normalizeDirPath(item.module);
      const locked = s.selecting && dirChecked(modulePath);
      return {
        key,
        title: '',
        isLeaf: false,
        selectable: true,
        checkable: s.selecting,
        disableCheckbox: locked,
        children: caseChildren(item.id),
      };
    };

    const dirNode = (node: DirNode): DataNode => {
      const key = `d:${node.path}`;
      const count = subtreeCaseCount(node);
      const children: DataNode[] = [];
      const childNodes = [...node.children.values()].sort((a, b) => compareDirs(a.name, b.name, host.lang));
      for (const child of childNodes) children.push(dirNode(child));
      for (const item of node.items) children.push(apiNode(item));
      if (!childNodes.length && !node.items.length) {
        const emptyKey = `empty:${encodeDir(node.path)}`;
        meta.set(emptyKey, { kind: 'empty' });
        children.push({ key: emptyKey, title: '', selectable: false, checkable: false, isLeaf: true });
      }
      meta.set(key, { kind: 'dir', path: node.path, name: node.name, count });
      return {
        key,
        title: '',
        isLeaf: children.length === 0,
        selectable: true,
        checkable: s.selecting && node.path !== '',
        disableCheckbox: s.selecting && dirLocked(node.path),
        children,
      };
    };

    const nodes: DataNode[] = [...root.children.values()]
      .sort((a, b) => compareDirs(a.name, b.name, host.lang))
      .map(dirNode);
    if (ungrouped.length) {
      const key = 'd:';
      meta.set(key, {
        kind: 'dir',
        path: '',
        name: '',
        count: ungrouped.reduce((sum, item) => sum + caseCountOf(item), 0),
      });
      nodes.push({
        key,
        title: '',
        isLeaf: false,
        selectable: true,
        checkable: false,
        children: ungrouped.map(apiNode),
      });
    }
    if (s.items.length < s.total) {
      meta.set('trunc:root', { kind: 'truncated', total: s.total });
      nodes.push({
        key: 'trunc:root',
        title: '',
        selectable: false,
        checkable: false,
        isLeaf: true,
      });
    }
    return { treeData: nodes, metaByKey: meta, hasUngrouped: ungrouped.length > 0 };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [treeRev, host.lang]);

  const renderNodeTitle = (node: DataNode): React.ReactNode => {
    const meta = metaByKey.get(String(node.key));
    if (!meta) return null;
    if (meta.kind === 'dir') {
      return renderDirTitle(meta);
    }
    if (meta.kind === 'api') return renderApiTitle(meta.api);
    if (meta.kind === 'case') return renderCaseTitle(meta.cse, meta.apiId);
    if (meta.kind === 'loading') {
      return (
        <span className="at-tree-hint">
          <Spin size="small" />
          <span>{t.loading}</span>
        </span>
      );
    }
    if (meta.kind === 'error') {
      return (
        <span className="at-tree-hint at-tree-hint--error">
          <AppIcon icon={AlertTriangle} size={14} />
          <span>{resolveError(meta.error)}</span>
        </span>
      );
    }
    if (meta.kind === 'truncated') {
      return (
        <span className="at-tree-hint" title={t.listTruncated(meta.total)}>
          {t.listTruncated(meta.total)}
        </span>
      );
    }
    if (meta.kind === 'add') {
      return (
        <Button
          type="text"
          className="at-tree-add-btn"
          icon={<AppIcon icon={Plus} size={14} />}
          disabled={!writable}
          onClick={(e) => {
            e.stopPropagation();
            void openCreateCase(meta.apiId);
          }}
        >
          {t.newTest}
        </Button>
      );
    }
    return <span className="at-tree-hint">{t.groupNoApis}</span>;
  };

  const selectedKeys: React.Key[] = (() => {
    if (!selected) return [];
    if (selected.kind === 'api') return [`a:${selected.id}`];
    if (selected.kind === 'case') {
      if (selected.apiId) return [`c:${selected.apiId}:${selected.node.id}`];
      for (const [apiId, cs] of st.cases) {
        if (cs.items.some((item) => item.id === selected.node.id)) return [`c:${apiId}:${selected.node.id}`];
      }
    }
    return [];
  })();

  const allDirKeys = useMemo(() => {
    const keys = allDirPaths.map((path) => `d:${path}`);
    if (hasUngrouped) keys.push('d:');
    return keys;
  }, [allDirPaths, hasUngrouped]);
  // tick 覆盖 expandedDirs / expanded / keyword 的就地修改；选中变化不改投影，避免 rc-tree 整树重展平。
  const expandedKeys: React.Key[] = useMemo(
    () => [
      ...(st.keyword ? allDirKeys : allDirKeys.filter((key) => st.expandedDirs.has(key.slice(2)))),
      ...[...st.expanded].map((id) => `a:${id}`),
    ],
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [tick, allDirKeys],
  );

  const checkedKeys: React.Key[] = [];
  if (st.selecting) {
    for (const path of allDirPaths) {
      if (dirChecked(path)) checkedKeys.push(`d:${path}`);
    }
    if (hasUngrouped && dirChecked('')) checkedKeys.push('d:');
    for (const item of st.items) {
      const modulePath = normalizeDirPath(item.module);
      if (st.pickedApis.has(item.id) || (modulePath && dirChecked(modulePath))) checkedKeys.push(`a:${item.id}`);
    }
    if (st.cases.size) {
      const apiById = new Map(st.items.map((item) => [item.id, item]));
      for (const [apiId, cs] of st.cases) {
        const modulePath = normalizeDirPath(apiById.get(apiId)?.module);
        for (const c of cs.items) {
          // 勾接口时名下用例随接口一并删除（WHTEST-2427），展示上同步勾上；取消接口勾选一并回落。
          if (st.pickedCases.has(c.id) || st.pickedApis.has(apiId) || (modulePath && dirChecked(modulePath))) {
            checkedKeys.push(`c:${apiId}:${c.id}`);
          }
        }
      }
    }
  }

  const onTreeExpand = (keys: React.Key[], info: { expanded: boolean; node: { key: React.Key } }) => {
    const s = stRef.current;
    const key = String(info.node.key);
    if (key.startsWith('d:')) {
      if (!s.keyword) {
        const path = key.slice(2);
        if (info.expanded) s.expandedDirs.add(path);
        else s.expandedDirs.delete(path);
        bump();
      }
      return;
    }
    if (key.startsWith('a:')) {
      const id = key.slice(2);
      if (info.expanded) {
        s.expanded.add(id);
        const cs = s.cases.get(id);
        if (!cs || !cs.loaded) void loadCases(id);
      } else {
        s.expanded.delete(id);
      }
      bump();
    }
  };

  const onTreeSelect = (_keys: React.Key[], info: { node: { key: React.Key } }) => {
    const s = stRef.current;
    const key = String(info.node.key);
    const meta = metaByKey.get(key);
    if (!meta) return;
    if (meta.kind === 'dir') {
      const path = meta.path || '';
      if (s.selecting) {
        if (path) togglePickedDir(path, !dirChecked(path));
      } else {
        toggleDir(path);
      }
      return;
    }
    if (meta.kind === 'api' && meta.api) {
      if (s.selecting) togglePicked('api', meta.api.id, !s.pickedApis.has(meta.api.id));
      else void selectItem(meta.api);
      return;
    }
    if (meta.kind === 'case' && meta.cse) {
      if (s.selecting) togglePicked('case', meta.cse.id, !s.pickedCases.has(meta.cse.id));
      else void selectCase(meta.cse, meta.apiId);
      return;
    }
    if (meta.kind === 'error' && meta.apiId) {
      void loadCases(meta.apiId);
      return;
    }
    if (meta.kind === 'add' && meta.apiId) {
      void openCreateCase(meta.apiId);
    }
  };

  const onTreeCheck = (
    _keys: React.Key[] | { checked: React.Key[]; halfChecked: React.Key[] },
    info: { node: { key: React.Key }; checked?: boolean },
  ) => {
    const key = String(info.node.key);
    const on = Boolean(info.checked);
    const meta = metaByKey.get(key);
    if (!meta) return;
    if (meta.kind === 'dir' && meta.path) togglePickedDir(meta.path, on);
    else if (meta.kind === 'api' && meta.api) togglePicked('api', meta.api.id, on);
    else if (meta.kind === 'case' && meta.cse) togglePicked('case', meta.cse.id, on);
  };

  /* ---------- 空态 / 错误态 ---------- */

  const pickedCount = st.pickedApis.size + st.pickedCases.size + st.pickedDirs.size;
  const searchBusy = st.loading || st.searchWaiting;
  const sideState = (() => {
    if (st.error && !st.items.length) {
      return (
        <EmptyData
          variant="plain"
          module="default"
          title={t.loadFailed}
          description={resolveError(st.error)}
        >
          <Button icon={<AppIcon icon={RefreshCcw} size={14} />} onClick={() => void loadRef.current({ top: true })}>
            {t.retry}
          </Button>
        </EmptyData>
      );
    }
    if (st.keyword && !st.items.length && st.loaded) {
      return (
        <EmptyData
          variant="plain"
          module="default"
          title={t.emptySearchApis}
          description={t.emptySearchApisDesc}
        >
          <Button icon={<AppIcon icon={X} size={14} />} onClick={clearSearch}>
            {t.clearFilters}
          </Button>
        </EmptyData>
      );
    }
    if (!st.items.length && st.loaded) {
      return (
        <EmptyData variant="plain" module="default" title={t.emptyApis} description={t.emptyApisDesc}>
          <Button
            type="primary"
            icon={<AppIcon icon={Plus} size={14} />}
            disabled={!writable}
            onClick={() => setDrawer({ open: true, id: '' })}
          >
            {t.newApi}
          </Button>
          <Button
            icon={<AppIcon icon={Sparkles} size={14} />}
            disabled={!writable || !onOpenAi}
            onClick={() => onOpenAi?.()}
          >
            {t.aiGenerate}
          </Button>
          <Button
            icon={<AppIcon icon={Upload} size={14} />}
            disabled={!writable}
            onClick={() => {
              if (writable) setImportOpen(true);
            }}
          >
            {t.importApis}
          </Button>
          {canOpenClone() ? (
            <Button icon={<AppIcon icon={Copy} size={14} />} onClick={openClone}>
              {t.cloneFromVersion}
            </Button>
          ) : null}
        </EmptyData>
      );
    }
    return null;
  })();

  const moreMenu: MenuProps = {
    items: [
      { key: 'new-test', icon: <AppIcon icon={Plus} size={14} />, label: t.newTest, disabled: !writable },
      { key: 'import', icon: <AppIcon icon={Upload} size={14} />, label: t.importApis, disabled: !writable },
      { key: 'export', icon: <AppIcon icon={Download} size={14} />, label: t.exportApis, disabled: st.exporting },
      { type: 'divider' },
      { key: 'new-dir', icon: <AppIcon icon={FolderPlus} size={14} />, label: t.newDirectory, disabled: !writable },
      {
        key: 'batch-delete',
        icon: <AppIcon icon={Trash2} size={14} />,
        label: t.batchDelete,
        danger: true,
        disabled: !writable,
      },
    ],
    onClick: ({ key }) => {
      if (key === 'new-test') openPickApi();
      else if (key === 'import') setImportOpen(true);
      else if (key === 'export') void exportApis();
      else if (key === 'new-dir') setGroupPrompt({ kind: 'create', parent: '' });
      else if (key === 'batch-delete') setSelecting(true);
    },
  };

  const skeleton = !st.loaded && !st.items.length;
  const wTitle = (title: string) => (writable ? title : t.versionRequired);

  return (
    <div className="at-split">
      {confirmDialog}
      <aside className="at-split-side" aria-label={t.tabApis}>
        <div className="at-side-head">
          <span className="at-side-title">
            <span>{t.tabApis}</span>
            <span className="at-count">{num(st.total || st.items.length)}</span>
            {st.loading ? <Spin size="small" /> : null}
          </span>
          <div className="at-side-tools">
            <Tooltip title={wTitle(t.aiGenerate)}>
              <Button
                variant="text"
                color="primary"
                icon={<AppIcon icon={Sparkles} size={14} />}
                aria-label={t.aiGenerate}
                disabled={!writable || !onOpenAi}
                onClick={() => onOpenAi?.()}
              >
                {t.aiShort}
              </Button>
            </Tooltip>
            <Dropdown trigger={['click']} menu={moreMenu}>
              <Button
                type="text"
                icon={<AppIcon icon={Ellipsis} size={16} />}
                title={t.moreActions}
                aria-label={t.moreActions}
              />
            </Dropdown>
          </div>
        </div>
        {st.selecting ? (
          <div className="at-select-bar">
            <span className="at-ellipsis at-num">{t.batchSelectCount(pickedCount)}</span>
            <span className="at-spacer" />
            <Button
              danger
              disabled={!writable || pickedCount === 0 || st.deleting}
              loading={st.deleting}
              onClick={() => void batchDelete()}
            >
              {t.actionDeleteSelected(pickedCount)}
            </Button>
            <Button onClick={() => setSelecting(false)}>{t.cancel}</Button>
          </div>
        ) : (
          <div className="at-side-search">
            <AppSearch
              block
              value={keywordInput}
              placeholder={t.searchApiPlaceholder}
              aria-label={t.searchApiPlaceholder}
              shortcut={searchBusy ? <Spin size="small" /> : undefined}
              onChange={(e) => onSearchInput(e.target.value)}
              onPressEnter={(e) => {
                if (e.key !== 'Enter') return;
                e.preventDefault();
                flushSearch();
              }}
            />
            <Tooltip title={wTitle(t.newApi)}>
              <Button
                type="primary"
                icon={<AppIcon icon={Plus} size={14} />}
                disabled={!writable}
                onClick={() => setDrawer({ open: true, id: '' })}
              >
                {t.newApi}
              </Button>
            </Tooltip>
          </div>
        )}
        <div className="at-tree-scroll" ref={wrapRef}>
          <div className="at-tree-host" ref={treeHostRef}>
            {skeleton && !sideState ? (
              <div style={{ padding: '8px 4px' }}>
                <Skeleton active title={false} paragraph={{ rows: 6 }} />
              </div>
            ) : null}
            {treeData.length && !skeleton ? (
              <AppTree
                ref={treeRef}
                className={`app-tree at-tree${st.selecting ? ' is-selecting' : ''}`}
                draggable={false}
                checkable={st.selecting}
                checkStrictly
                selectable
                multiple={false}
                height={treeHeight > 0 ? treeHeight : undefined}
                itemHeight={32}
                treeData={treeData}
                titleRender={renderNodeTitle}
                expandedKeys={expandedKeys}
                selectedKeys={selectedKeys}
                checkedKeys={checkedKeys}
                onExpand={onTreeExpand}
                onSelect={onTreeSelect}
                onCheck={onTreeCheck}
                aria-label={t.tabApis}
              />
            ) : null}
            {sideState ? <div className="at-state">{sideState}</div> : null}
          </div>
        </div>
      </aside>
      <DebugPane
        ref={debugRef}
        apiId={selected?.kind === 'api' ? selected.id : undefined}
        caseId={selected?.kind === 'case' ? selected.node.id : undefined}
        newCaseSeed={selected?.kind === 'new-case' ? selected.seed : null}
        onSavedCase={onSavedCase}
        onDeleteCase={() => {
          if (selected?.kind !== 'case') return;
          const caseId = selected.node.id;
          // 用例行可能不在已加载的树缓存里（列表截断）：缺行时退化为只有 id，确认框名称留空。
          let row: ApiCaseRow | undefined;
          for (const list of stRef.current.cases.values()) {
            const hit = list.items.find((item) => item.id === caseId);
            if (hit) {
              row = hit;
              break;
            }
          }
          void removeCase(row ?? { id: caseId });
        }}
        onEditApi={(apiId) => setDrawer({ open: true, id: apiId })}
        onCreateApi={() => setDrawer({ open: true, id: '' })}
        onCreateCase={openPickApi}
        onImport={() => setImportOpen(true)}
        onWrite={onDebugWrite}
        confirmLeave={confirmLeave}
        onDetach={() => setSelected(null)}
        onApiTested={(apiId) => applyApiStatus(apiId, 'tested')}
      />
      <ApiDialog
        open={drawer.open}
        apiId={drawer.id}
        prefillModule={drawer.prefillModule}
        paths={allDirPaths}
        onClose={() => setDrawer((cur) => ({ ...cur, open: false }))}
        onSaved={(item, isCreate) => void onApiSaved(item, isCreate)}
      />
      <ImportDialog open={importOpen} onClose={() => setImportOpen(false)} onImported={onImported} />
      <GroupPromptDialog
        request={groupPrompt}
        paths={groupPromptPaths}
        onClose={() => setGroupPrompt(null)}
        onDone={() => {
          const req = groupPrompt;
          setGroupPrompt(null);
          onGroupPromptDone(req);
        }}
      />
      <PickApiDialog
        open={pickApiOpen}
        apis={pickApis}
        cappedTotal={pickApiCapped}
        onClose={() => setPickApiOpen(false)}
        onPick={(apiId) => {
          setPickApiOpen(false);
          void openCreateCase(apiId);
        }}
      />
    </div>
  );
}
