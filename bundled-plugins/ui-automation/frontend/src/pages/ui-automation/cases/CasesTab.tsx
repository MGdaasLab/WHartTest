/*
 * 用例列表页签（对齐旧 ui/cases.js）：
 * - cases/list 分页（每页 20、末页回退、分页条常显）、左侧目录树、优先级筛选、
 *   壳传 keyword（变化重置页码）、勾选与全选、批量条、空态（过滤态清空筛选）。
 * - 行操作：运行 / 脚本 / 编辑 / 复制 / 删除；评审状态已整体移除。
 * - AI 生成入口打开 AiGenerateDialog（本切片）。
 * - 目录实体（t-1182）：左侧树是插件自己的目录（ui_modules），根节点加号「新建模块」、
 *   目录行菜单重命名 / 删除 / 新建子模块（删除把归在其下的用例挪回未分组、子目录上移
 *   一级，确认提示带受影响用例数），操作后局部刷新（modules/* 动作 + cases/list）。
 *   目录的新增 / 删除都收在这棵树上；用例编辑器里只从这棵树选目录。
 * - 目录层级（t-1242）：侧栏目录树拆到 CaseTree.tsx；点节点筛选 = 节点 + 全部子孙
 *   （cases/list 带 moduleId，store 侧按目录 id 展开）；名称只在同一上级下唯一（不同文档
 *   下的同名模块可以并存），所以列表「模块」列显示完整路径；展开状态按人记在插件偏好
 *   （prefs），刷新后保持；新建对话框可选上级模块（目录树下拉，缺省顶级）。
 */
import { useEffect, useMemo, useRef, useState } from 'react';
import { App as AntdApp, Button, Dropdown, Form, Input, Select, Tag, TreeSelect } from 'antd';
import type { MenuProps, TableColumnsType, TableProps } from 'antd';
import type { Key } from 'react';
import {
  Code,
  Copy as CopyIcon,
  Ellipsis,
  Pencil,
  Play,
  Plus,
  Sparkles,
  Trash2,
} from 'lucide-react';
import { errCode, errMsg, errorMessage, getBridge, getVersionId, isCurrentScope, pageRuns, read, write } from '../../../api';
import type { CasesTabProps } from '../../../app/contracts';
import { useUiApp } from '../../../app/context';
import { AppDialog, AppForm, AppFormItem, AppPagination, AppIcon, AppSearch, AppTable, ConfirmDialog, EmptyData } from '../../../components';
import { sorterChange, TABLE_SORT_DIRECTIONS, tableSortOrder, type TableSortDir } from '../../../components/table';
import { usePluginModalMask } from '../../../hooks/usePluginModalMask';
import { DEFAULT_PAGE_SIZE, PRIORITIES } from '../../../constants';
import type { CaseListResponse, ModuleItem, UiCase } from '../../../types';
import { formatTime, num, statusTagClassName, statusTagColor } from '../../../utils';
import {
  buildDirectoryTree,
  directoryNodeMatches,
  directoryPaths,
  loadRequirementCatalog,
  type DirectorySelectNode,
  type InteropCaller,
  type RequirementCatalogEntry,
} from './shared';
import { AiGenerateDialog } from './AiGenerateDialog';
import { CaseTree } from './CaseTree';
import './cases.css';

const CASEGEN_PAGE_RUN_KIND = 'casegen_job';
const CASEGEN_POLL_MS = 3000;
const CASEGEN_WATCH_TTL_MS = 180_000;
const FOCUS_REFRESH_THROTTLE_MS = 2000;

/**
 * 深链（「生成UI自动化」闭环）已消费的导航令牌：test-cases 勾选用例经 host.navigate 带参跳来
 * （source=tc & caseIds），挂载读一次即打开 AI 生成弹窗并预选。令牌放模块级——同一次跳转在
 * 版本切换等组件重挂时不重复弹开；不同勾选集是新令牌，照常消费。
 */
let consumedTcNavToken = '';

interface ModuleFormValues {
  name: string;
  parentId: string;
}

/** 优先级是分类标签：不用全局状态点，只保留语义色。 */
const PRIORITY_TAG_META: Record<string, { color: string; className: string }> = {
  P0: { color: 'error', className: 'status no-circle status--danger' },
  P1: { color: 'warning', className: 'status no-circle status--warning' },
  P2: { color: 'processing', className: 'status no-circle status--accent' },
};

/** 表头列 key / dataIndex → 服务端排序白名单 key（排序在分页前完成，跨页一致）。 */
const COLUMN_SORT_KEYS: Record<string, string> = {
  code: 'code',
  name: 'name',
  module: 'module',
  priority: 'priority',
  latestExec: 'latestExec',
  stepCount: 'stepCount',
  updatedAt: 'updatedAt',
  version: 'versionId',
  versionId: 'versionId',
};

/** 服务端响应边界归一：modules 元数据只留带名字的模块行（t-1182 起为 ModuleItem 对象）。 */
function normalizeModules(raw: unknown): ModuleItem[] {
  if (!Array.isArray(raw)) return [];
  return raw.filter(
    (m): m is ModuleItem => Boolean(m) && typeof m === 'object' && typeof (m as ModuleItem).name === 'string',
  );
}

/** 行内操作按钮：与 antd Dropdown 菜单共用 item 结构（onClick 由外部传入）。 */
function renderInlineMenuAction(
  item: NonNullable<MenuProps['items']>[number],
  onClick: ({ key }: { key: string }) => void,
) {
  if (!item || !('label' in item) || !('key' in item)) return null;
  const action = item as Extract<NonNullable<MenuProps['items']>[number], { type?: 'item' }>;
  return (
    <Button
      key={String(action.key)}
      title={action.title}
      disabled={action.disabled}
      variant="text"
      color={action.danger ? 'danger' : 'default'}
      onClick={(event) => {
        event.stopPropagation();
        onClick({ key: String(item.key) });
      }}
    >
      {item.label}
    </Button>
  );
}

export function CasesTab({ keyword, search }: CasesTabProps) {
  const app = useUiApp();
  const host = app.host;
  const { lang } = host;
  const copy = host.t;
  const { message } = AntdApp.useApp();

  const [items, setItems] = useState<UiCase[]>([]);
  const [total, setTotal] = useState(0);
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState(DEFAULT_PAGE_SIZE);
  const [sortBy, setSortBy] = useState('');
  const [sortDir, setSortDir] = useState<TableSortDir>('asc');
  const [modules, setModules] = useState<ModuleItem[]>([]);
  const [allCount, setAllCount] = useState(0);
  // 目录筛选（左侧目录树行驱动）：后端按目录 id 展开「节点 + 全部子孙」；空串 = 全部用例。
  const [moduleFilter, setModuleFilter] = useState('');
  // 需求目录（requirements.list@1 全量）：AI 生成弹窗「从测试用例导入」清单的组名兜底。
  const [reqCatalog, setReqCatalog] = useState<RequirementCatalogEntry[]>([]);
  const [priority, setPriority] = useState('');
  const [selected, setSelected] = useState<Set<string>>(() => new Set());
  const [loaded, setLoaded] = useState(false);
  const [aiOpen, setAiOpen] = useState(false);
  // 深链预选（「生成UI自动化」闭环）：从 test-cases 带参跳来时打开弹窗并预选这些用例。
  const [aiPreselect, setAiPreselect] = useState<string[]>([]);
  // 模型并发（t-1316）：cases/list 响应携带的 aiConcurrency（宿主注入的 _host.aiLimits），
  // 缺省 8——分批转交的每批条目数。
  const [aiConcurrency, setAiConcurrency] = useState(8);
  const [moduleForm] = Form.useForm<ModuleFormValues>();
  const [deleteTarget, setDeleteTarget] = useState<UiCase | null>(null);
  // 新建子模块后要展开的上级目录（交给目录树的 reveal）：顶级目录与根节点平级、天然可见，
  // 只有挂在收着的上级下面的新目录需要这一下才立刻可见。nonce 变化即触发一次。
  const [revealDirectory, setRevealDirectory] = useState<{ key: string; nonce: number } | null>(null);
  // 模块新建 / 重命名弹窗（t-1182）；删除走与表格删除一致的确认框，提示挪回未分组的用例数。
  // 层级化后新建模式多一个「上级模块」选择（缺省顶级）；新建入口带预设上级
  // （左侧目录树根节点加号 = 顶级空串，目录行菜单 = 该目录 id）；重命名 / 删除入口在目录行菜单。
  const [moduleModal, setModuleModal] = useState<{
    mode: 'create' | 'rename';
    id: string;
    initialName: string;
    parentId: string;
  } | null>(null);
  // 模块新建 / 重命名弹窗蒙版留在插件 iframe 内；最大化时经桥通知宿主。
  usePluginModalMask(Boolean(moduleModal));
  // 批量删除确认快照（t-1284）：打开时按勾选生成，确认后按快照逐条删除（后端无批量动作）。
  const [batchDeleteTarget, setBatchDeleteTarget] = useState<string[] | null>(null);
  // 模块删除确认快照：树菜单触发时留存该模块，弹窗内确认后按它执行。
  const [moduleDeleteTarget, setModuleDeleteTarget] = useState<ModuleItem | null>(null);

  // 深链（「生成UI自动化」闭环）：test-cases 勾选用例经 host.navigate 带参跳来，读一次
  // navigation 打开 AI 生成弹窗并预选；同一勾选集不因组件重挂重复弹开（consumedTcNavToken）。
  useEffect(() => {
    const nav = host.navigation;
    if (!nav || String(nav.source || '') !== 'tc') return;
    const ids = String(nav.caseIds || '')
      .split(',')
      .map((id) => id.trim())
      .filter(Boolean);
    if (!ids.length) return;
    const token = ids.join(',');
    if (consumedTcNavToken === token) return;
    consumedTcNavToken = token;
    setAiPreselect(ids);
    setAiOpen(true);
  }, [host.navigation]);

  const seqRef = useRef(0);
  const queryRef = useRef({
    page: 1,
    pageSize: DEFAULT_PAGE_SIZE,
    moduleId: '',
    priority: '',
    keyword: '',
    sortBy: '',
    sortDir: 'asc' as TableSortDir,
  });
  const totalRef = useRef(0);
  /** 是否已有一次成功落定的列表响应（casegen watch 基线可信的前提）。 */
  const listLoadedRef = useRef(false);
  const mountedRef = useRef(true);
  const lastFocusRefreshRef = useRef(0);
  const casegenWatchRef = useRef<{
    active: boolean;
    baselineTotal: number;
    /** baselineTotal 是否可信（首次列表拉取落定后才建立基线）：mount 恢复型 watch 先于
     * cases/list 完成时 totalRef 还是 0，直接比较会把「总数从未知变已知」误判成落库而停轮询
     * （J1dwnddMW813wPGq）。 */
    baselineValid: boolean;
    seenKeys: Set<string>;
    deadline: number;
    timer: ReturnType<typeof setTimeout> | null;
    inFlight: boolean;
  }>({
    active: false,
    baselineTotal: 0,
    baselineValid: false,
    seenKeys: new Set(),
    deadline: 0,
    timer: null,
    inFlight: false,
  });

  /** 成功取回列表时返回本次 total（供 watch 在真实落定的响应上重建基线）；失败 / 被新版次取代返回 null。 */
  const load = async (silent = false): Promise<number | null> => {
    const q = queryRef.current;
    const my = ++seqRef.current;
    try {
      // 列表是读动作，必须走 read()：全部版本范围下发 allVersions=1、钉版本下发 projectVersionId。
      // write() 会无条件注入 projectVersionId，在全部版本范围下列表会被错钉成单版本
      // （徽标/树是全量口径，出现「徽标 9 条、列表 0 条」的口径撕裂）。
      const res = await read<CaseListResponse>('cases/list', {
        keyword: q.keyword,
        moduleId: q.moduleId,
        priority: q.priority,
        page: q.page,
        pageSize: q.pageSize,
        ...(q.sortBy ? { sortBy: q.sortBy, sortDir: q.sortDir } : {}),
      });
      if (my !== seqRef.current || !mountedRef.current) return null;
      const nextItems = Array.isArray(res?.items) ? res.items : [];
      const nextTotal = Number(res?.total ?? 0) || 0;
      // 删除末页最后一条后当前页为空：按最新 total 重算页码并重取（旧 cases.js 同口径）。
      if (q.page > 1 && nextItems.length === 0) {
        q.page = Math.max(1, Math.ceil(nextTotal / q.pageSize) || 1);
        setPage(q.page);
        return load(silent);
      }
      totalRef.current = nextTotal;
      listLoadedRef.current = true;
      setItems(nextItems);
      setTotal(nextTotal);
      setAllCount(Number(res?.allCount ?? 0) || 0);
      setAiConcurrency(Number(res?.aiConcurrency) || 8);
      setModules(normalizeModules(res?.modules));
      setLoaded(true);
      return nextTotal;
    } catch (err) {
      if (my === seqRef.current && mountedRef.current) {
        setLoaded(true);
        if (!silent) message.error(errorMessage(err, lang));
      }
      return null;
    }
  };

  const stopCasegenWatch = () => {
    const w = casegenWatchRef.current;
    w.active = false;
    w.seenKeys.clear();
    if (w.timer !== null) {
      clearTimeout(w.timer);
      w.timer = null;
    }
  };

  const pollCasegenOnce = async () => {
    const w = casegenWatchRef.current;
    if (!w.active || !mountedRef.current || w.inFlight) return;
    if (Date.now() > w.deadline) {
      stopCasegenWatch();
      return;
    }
    w.inFlight = true;
    try {
      let currentKeys = new Set<string>();
      let runsReachable = false;
      try {
        const res = await pageRuns(CASEGEN_PAGE_RUN_KIND);
        runsReachable = true;
        currentKeys = new Set(
          (res.runs || [])
            .filter((row) => row.kind === CASEGEN_PAGE_RUN_KIND && row.runKey)
            .map((row) => row.runKey),
        );
      } catch {
        // page-runs 瞬时失败不中断追踪，继续走用例总数对比兜底
      }
      if (!mountedRef.current || !w.active) return;

      let finished = false;
      if (runsReachable) {
        for (const key of currentKeys) w.seenKeys.add(key);
        for (const key of [...w.seenKeys]) {
          if (!currentKeys.has(key)) {
            w.seenKeys.delete(key);
            finished = true;
          }
        }
      }

      if (finished) {
        const settledTotal = await load(true);
        void app.afterWrite('status');
        // 基线只在真实落定的响应上重建（load 被新版次取代时返回 null，保持原基线语义）。
        if (settledTotal !== null) {
          w.baselineTotal = settledTotal;
          w.baselineValid = true;
        }
        if (currentKeys.size === 0) {
          stopCasegenWatch();
          return;
        }
      } else {
        // 兜底：若模型微调了 goal 措辞导致原转交占位未被认领（工具另建并删掉了新占位），
        // 直接按列表总数变动感知落库并立即更新表格与顶部角标。基线未建立时（mount 恢复型
        // watch 先于首次列表拉取落定）先把本拍观测值立为基线，绝不用「0 → 已知总数」误停轮询。
        const q = queryRef.current;
        try {
          const res = await read<CaseListResponse>('cases/list', {
            keyword: q.keyword,
            moduleId: q.moduleId,
            priority: q.priority,
            page: q.page,
            pageSize: q.pageSize,
            ...(q.sortBy ? { sortBy: q.sortBy, sortDir: q.sortDir } : {}),
          });
          if (!mountedRef.current || !w.active) return;
          const nextTotal = Number(res?.total ?? 0) || 0;
          if (!w.baselineValid) {
            w.baselineTotal = nextTotal;
            w.baselineValid = true;
          } else if (nextTotal !== w.baselineTotal) {
            const nextItems = Array.isArray(res?.items) ? res.items : [];
            totalRef.current = nextTotal;
            setItems(nextItems);
            setTotal(nextTotal);
            setAllCount(Number(res?.allCount ?? 0) || 0);
            setModules(normalizeModules(res?.modules));
            setLoaded(true);
            void app.afterWrite('status');
            stopCasegenWatch();
            return;
          }
        } catch {
          // 静默等待下一拍
        }
      }
    } finally {
      w.inFlight = false;
      if (w.active && mountedRef.current) {
        if (w.timer !== null) clearTimeout(w.timer);
        w.timer = setTimeout(() => { void pollCasegenOnce(); }, CASEGEN_POLL_MS);
      }
    }
  };

  const startCasegenWatch = (initialKeys: string[] = []) => {
    const w = casegenWatchRef.current;
    w.active = true;
    // 基线取「最后一次成功拉取」的 total；mount 恢复型 watch 常先于首次 cases/list 落定，
    // 此时还没有可信 total——baselineValid=false，等轮询里第一次真实观测再立基线
    // （J1dwnddMW813wPGq：防止把「总数从未知变已知」误判为落库而停掉轮询）。
    w.baselineTotal = totalRef.current;
    w.baselineValid = listLoadedRef.current;
    for (const k of initialKeys) {
      if (k) w.seenKeys.add(k);
    }
    w.deadline = Date.now() + CASEGEN_WATCH_TTL_MS;
    if (w.timer !== null) clearTimeout(w.timer);
    w.timer = setTimeout(() => { void pollCasegenOnce(); }, CASEGEN_POLL_MS);
  };

  // 挂载时检测是否有未结束的 casegen_job（如切走页签/刷新后回来），并监听窗口重获焦点自动刷新。
  useEffect(() => {
    mountedRef.current = true;
    // 需求目录（requirements.list@1 分页拉取，optionalConsumes 弱依赖）：只给 AI 生成弹窗
    // 「从测试用例导入」清单补文档 / 模块名；拉不到按「无目录」降级（组名回落快照或 id）。
    const callCatalog: InteropCaller = (pluginId, exportName, params, timeoutMs) =>
      getBridge().pluginCall(pluginId, exportName, params, timeoutMs);
    void loadRequirementCatalog(callCatalog, isCurrentScope() ? getVersionId() : undefined)
      .then((catalog) => {
        if (mountedRef.current) setReqCatalog(catalog);
      })
      .catch(() => undefined);
    void pageRuns(CASEGEN_PAGE_RUN_KIND)
      .then((res) => {
        if (!mountedRef.current) return;
        const liveKeys = (res.runs || [])
          .filter((row) => row.kind === CASEGEN_PAGE_RUN_KIND && row.runKey)
          .map((row) => row.runKey);
        if (liveKeys.length > 0) {
          startCasegenWatch(liveKeys);
        }
      })
      .catch(() => undefined);

    const handleWake = () => {
      if (!mountedRef.current) return;
      if (document.visibilityState === 'hidden') return;
      if (casegenWatchRef.current.active) {
        void pollCasegenOnce();
        return;
      }
      const now = Date.now();
      if (now - lastFocusRefreshRef.current < FOCUS_REFRESH_THROTTLE_MS) return;
      lastFocusRefreshRef.current = now;
      void load(true);
      void app.afterWrite('status');
    };
    window.addEventListener('focus', handleWake);
    document.addEventListener('visibilitychange', handleWake);
    return () => {
      mountedRef.current = false;
      stopCasegenWatch();
      window.removeEventListener('focus', handleWake);
      document.removeEventListener('visibilitychange', handleWake);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps -- 挂载生命周期只注册一次
  }, []);

  // keyword 由壳防抖下发（含首次挂载）：变化即重置页码再取。
  useEffect(() => {
    queryRef.current.keyword = String(keyword || '').trim();
    queryRef.current.page = 1;
    setPage(1);
    void load();
    // eslint-disable-next-line react-hooks/exhaustive-deps -- keyword 是唯一外部驱动
  }, [keyword]);

  const applyPage = (next: number) => {
    queryRef.current.page = next;
    setPage(next);
    void load();
  };

  const applyPageSize = (next: number) => {
    queryRef.current.pageSize = next;
    queryRef.current.page = 1;
    setPageSize(next);
    setPage(1);
    void load();
  };

  const applySort = (nextSortBy: string, nextSortDir: TableSortDir) => {
    if (queryRef.current.sortBy === nextSortBy && queryRef.current.sortDir === nextSortDir) return;
    queryRef.current.sortBy = nextSortBy;
    queryRef.current.sortDir = nextSortDir;
    queryRef.current.page = 1;
    setSortBy(nextSortBy);
    setSortDir(nextSortDir);
    setPage(1);
    void load();
  };

  // 目录筛选（左侧目录树行驱动）：moduleId 交后端展开子树；点「全部用例」传空串回到全部。
  const applyModule = (next: string) => {
    queryRef.current.moduleId = next;
    queryRef.current.page = 1;
    setModuleFilter(next);
    setPage(1);
    void load();
  };

  const applyPriority = (next: string) => {
    queryRef.current.priority = next;
    queryRef.current.page = 1;
    setPriority(next);
    setPage(1);
    void load();
  };

  // 清空筛选只清本页签拥有的 moduleId / priority；搜索词由壳输入框持有。
  const resetFilters = () => {
    queryRef.current.moduleId = '';
    queryRef.current.priority = '';
    queryRef.current.page = 1;
    setModuleFilter('');
    setPriority('');
    setPage(1);
    void load();
  };

  const duplicateCase = async (id: string) => {
    try {
      await write('cases/duplicate', { id });
      message.success(copy.saved);
      await load();
      await app.afterWrite('status');
    } catch (err) {
      message.error(errorMessage(err, lang));
    }
  };

  const confirmDeleteCase = (c: UiCase) => {
    setDeleteTarget(c);
  };

  const deleteSelectedCase = async () => {
    if (!deleteTarget) return;
    try {
      await write('cases/delete', { id: deleteTarget.id });
      setSelected((prev) => {
        const next = new Set(prev);
        next.delete(deleteTarget.id);
        return next;
      });
      message.success(copy.deleted);
      await load();
      await app.afterWrite('status');
    } catch (err) {
      message.error(errorMessage(err, host.lang));
    }
  };

  /** 用例已不存在按成功容错（批量删除竞态：行已被他人删除，参照 RunsTab 同款口径）。 */
  const isCaseAlreadyGone = (err: unknown): boolean => {
    const code = errCode(err);
    if (code === 'not_found' || code === 'http_404') return true;
    return /not_found|不存在|not found/i.test(errMsg(err));
  };

  /** 打开批量删除确认框：按勾选 id 生成快照（勾选可跨页保留）。 */
  const openBatchDelete = () => {
    const ids = [...selected];
    if (!ids.length) return;
    setBatchDeleteTarget(ids);
  };

  /**
   * 批量删除（t-1284）：逐条复用现有 cases/delete（后端无批量动作），已删除 / 不存在
   * 按成功容错；失败收集后统一提示，结束清空勾选并刷新列表与树计数（末页回退沿用 load）。
   */
  const deleteBatchCases = async () => {
    const ids = batchDeleteTarget;
    if (!ids || !ids.length) return;
    let deleted = 0;
    let failed = 0;
    for (const id of ids) {
      try {
        await write('cases/delete', { id });
        deleted += 1;
      } catch (err) {
        if (isCaseAlreadyGone(err)) deleted += 1;
        else failed += 1;
      }
    }
    setBatchDeleteTarget(null);
    setSelected(new Set());
    if (deleted > 0) message.success(copy.batchDeleted(String(deleted)));
    if (failed > 0) message.error(copy.batchDeleteFailed(String(failed)));
    void load();
    void app.afterWrite('status');
  };

  const handleAiApplied = (handedRunKeys: string[]) => {
    void load(true);
    void app.afterWrite('status');
    // 转交后 AI 在对话侧异步探页、生成并落库：启动轻轮询监听 casegen_job 结束或用例数变化，
    // 落库完成即自动刷新用例列表与顶部计数，无需手动刷新页面。
    startCasegenWatch(handedRunKeys);
  };

  /* ---------- 模块增删改（t-1182；入口都在左侧目录树：根节点加号 / 目录行菜单） ---------- */

  const openCreateModule = (parentId = '') =>
    setModuleModal({ mode: 'create', id: '', initialName: '', parentId });

  const openRenameModule = (m: ModuleItem) =>
    setModuleModal({ mode: 'rename', id: m.id, initialName: m.name, parentId: '' });

  // 弹窗打开时重置模块表单（WHTEST-2433）：moduleForm 是页面级 useForm 实例，弹窗关闭只卸载
  // AppForm，store 仍保留上一次的输入；再打开时 initialValues 会被 store 旧值盖掉，名称框
  // 残留上次输入。挂载后先清残留再按本次打开写入初始值（与 test-cases ModuleDialogs 同口径）。
  useEffect(() => {
    if (!moduleModal) return;
    moduleForm.resetFields();
    moduleForm.setFieldsValue({ name: moduleModal.initialName, parentId: moduleModal.parentId });
  }, [moduleModal, moduleForm]);

  const submitModuleModal = async (values: ModuleFormValues): Promise<void> => {
    const m = moduleModal;
    if (!m) return;
    const name = values.name.trim();
    try {
      if (m.mode === 'rename') {
        // 重命名只改名称（入口不带层级）；模块 id 不变，按 id 的筛选不受影响，重取即可。
        await write('modules/rename', { id: m.id, name });
        await load(true);
      } else {
        // 新建可选上级模块：parentId 空 = 顶级（t-1242）。
        await write('modules/create', { name, parentId: values.parentId });
        const createdParent = String(values.parentId || '');
        if (createdParent) setRevealDirectory({ key: `mod:${createdParent}`, nonce: Date.now() });
        await load(true);
      }
      setModuleModal(null);
      message.success(copy.saved);
    } catch (err) {
      message.error(errorMessage(err, lang));
    }
  };

  const confirmDeleteModule = (m: ModuleItem) => {
    setModuleDeleteTarget(m);
  };

  const deleteSelectedModule = async () => {
    const m = moduleDeleteTarget;
    if (!m) return;
    try {
      // 删除语义（t-1242）：其下用例挪回未分组，直接子模块整体上移一级（子模块的用例不动）。
      await write('modules/delete', { id: m.id });
      message.success(copy.deleted);
      // 当前正筛选被删模块：清筛选回到「全部模块」（applyModule 内部会重取列表）。
      if (moduleFilter === m.id) applyModule('');
      else await load(true);
    } catch (err) {
      message.error(errorMessage(err, lang));
    }
  };

  /* ---------- 目录树（t-1242 层级化，树交互拆到 CaseTree.tsx） ---------- */

  const itemsById = useMemo(() => new Map(modules.map((m) => [String(m.id), m])), [modules]);
  // 直接子模块数（删除确认提示「N 个子模块将上移一级」）。
  const directChildCount = useMemo(() => {
    const counts = new Map<string, number>();
    for (const m of modules) {
      const pid = String(m.parentId || '');
      if (pid && itemsById.has(pid)) counts.set(pid, (counts.get(pid) || 0) + 1);
    }
    return counts;
  }, [modules, itemsById]);
  // 新建弹窗「上级模块」下拉：与左侧目录树同一层级（目录树下拉）。
  const moduleParentTree = useMemo(() => buildDirectoryTree(modules), [modules]);
  // 列表「模块」列的完整路径：名称只在同一上级下唯一，不同文档下的同名模块靠路径区分。
  const modulePathById = useMemo(() => directoryPaths(modules), [modules]);

  const canWrite = host.canWrite;
  // 版本列恒显示（t-1329）：行名回退链 versionId → 宿主版本映射（当前版本范围显示所选版本名）。
  const versionNames = host.versionNames;
  const trimmedKeyword = String(keyword || '').trim();
  const filtered = Boolean(trimmedKeyword || moduleFilter || priority);

  const columnSort = (key: string) => ({
    sorter: true as const,
    sortOrder: tableSortOrder(key, sortBy, sortDir),
    sortDirections: TABLE_SORT_DIRECTIONS,
  });

  const columns: TableColumnsType<UiCase> = [
    {
      title: copy.colCode,
      dataIndex: 'code',
      width: 128,
      ...columnSort('code'),
      render: (_: unknown, c: UiCase) => <span className="ua-cases-code">{c.code}</span>,
    },
    {
      title: copy.colName,
      dataIndex: 'name',
      ellipsis: true,
      ...columnSort('name'),
      render: (_: unknown, c: UiCase) => (
        <div className="ua-cases-name">
          <span className="ua-ellipsis" title={c.name}>{c.name}</span>
          {c.origin && c.origin !== 'manual' ? (
            <Tag color="purple" className="status no-circle status--purple">{copy.origins[c.origin] || c.origin}</Tag>
          ) : null}
        </div>
      ),
    },
    {
      title: copy.colModule,
      dataIndex: 'module',
      width: 150,
      ellipsis: true,
      ...columnSort('module'),
      // 所属目录的完整路径（目录行数据未到 / 归属目录已被删时回落末级名文本）。
      render: (_: unknown, c: UiCase) => {
        const text = (c.moduleId && modulePathById.get(c.moduleId)) || c.module;
        return text ? <span className="ua-ellipsis" title={text}>{text}</span> : '—';
      },
    },
    {
      title: copy.colPriority,
      dataIndex: 'priority',
      width: 96,
      ...columnSort('priority'),
      render: (_: unknown, c: UiCase) => {
        const meta = PRIORITY_TAG_META[c.priority] || { color: 'default', className: 'status no-circle status--default' };
        return <Tag color={meta.color} className={meta.className}>{c.priority}</Tag>;
      },
    },
    {
      // 评审流转已整体移除：用例只看最近执行结果，没跑过显示 —。
      title: copy.colExecStatus,
      dataIndex: 'latestExec',
      width: 108,
      ...columnSort('latestExec'),
      render: (_: unknown, c: UiCase) => (c.latestExec ? (
        <Tag
          color={statusTagColor(c.latestExec.status)}
          className={statusTagClassName(c.latestExec.status)}
          title={copy.latestExecTitle(c.latestExec.runCode || '—', formatTime(c.latestExec.runAt))}
        >
          {copy.execStatuses[c.latestExec.status] || c.latestExec.status}
        </Tag>
      ) : '—'),
    },
    {
      title: copy.colSteps,
      dataIndex: 'stepCount',
      width: 112,
      ...columnSort('stepCount'),
      render: (_: unknown, c: UiCase) => (c.stepCount ? num(c.stepCount) : '—'),
    },
    {
      title: copy.colUpdated,
      dataIndex: 'updatedAt',
      width: 150,
      ...columnSort('updatedAt'),
      render: (_: unknown, c: UiCase) => formatTime(c.updatedAt),
    },
    ...[{
      // 版本列（t-1329）：恒显示，按行 versionId 映射版本名（对齐 test-cases CaseTable 回退链）。
      title: copy.colVersion,
      dataIndex: 'versionId',
      key: 'version',
      width: 100,
      ellipsis: true,
      ...columnSort('versionId'),
      render: (_: unknown, c: UiCase) =>
        versionNames[String(c.versionId || '')] || c.versionId || '—',
    }],
    {
      title: copy.colActions,
      key: 'actions',
      width: 240,
      align: 'center',
      render: (_: unknown, c: UiCase) => {
        const actionItems: NonNullable<MenuProps['items']> = [
          {
            key: 'run',
            icon: <AppIcon icon={Play} size={14} />,
            label: copy.run,
            disabled: !canWrite,
          },
          {
            key: 'script',
            icon: <AppIcon icon={Code} size={14} />,
            label: copy.script,
          },
          {
            key: 'edit',
            icon: <AppIcon icon={Pencil} size={14} />,
            label: copy.edit,
          },
          {
            key: 'duplicate',
            icon: <AppIcon icon={CopyIcon} size={14} />,
            label: copy.duplicate,
            disabled: !canWrite,
          },
          {
            key: 'delete',
            icon: <AppIcon icon={Trash2} size={14} />,
            label: copy.delete,
            danger: true,
            disabled: !canWrite,
          },
        ];
        const handleClick = ({ key }: { key: string }) => {
          if (key === 'run') app.openStartRunDialog({ caseIds: [c.id] });
          if (key === 'script') app.openScriptPreview({ caseIds: [c.id] });
          if (key === 'edit') app.openCaseEditor(c.id);
          if (key === 'duplicate') void duplicateCase(c.id);
          if (key === 'delete') confirmDeleteCase(c);
        };
        // ≤ 3 平铺、> 3 收进更多菜单（对齐 test-cases CaseTable 口径）。
        const visibleActions = actionItems.length > 3 ? actionItems.slice(0, 3) : actionItems;
        const overflowActions = actionItems.length > 3 ? actionItems.slice(3) : [];
        return (
          <span className="ua-row-actions">
            {visibleActions.map((item) => renderInlineMenuAction(item, handleClick))}
            {overflowActions.length > 0 ? (
              <Dropdown
                trigger={['click']}
                placement="bottomRight"
                menu={{ items: overflowActions, onClick: handleClick }}
              >
                <Button
                  variant="text"
                  color="default"
                  title={copy.moreActions}
                  aria-label={copy.moreActions}
                  aria-haspopup="menu"
                  icon={<AppIcon icon={Ellipsis} size={14} />}
                  onClick={(e) => e.stopPropagation()}
                />
              </Dropdown>
            ) : null}
          </span>
        );
      },
    },
  ];

  const handleTableChange: TableProps<UiCase>['onChange'] = (_pagination, _filters, sorter) => {
    const next = sorterChange(sorter, COLUMN_SORT_KEYS);
    if (next) applySort(next.sortBy, next.sortDir);
  };

  // 勾选集合跨页保留：表头全选只作用当前页条目（preserveSelectedRowKeys 合并）。
  const rowSelection = {
    selectedRowKeys: [...selected],
    preserveSelectedRowKeys: true,
    onChange: (keys: readonly Key[]) => setSelected(new Set(keys.map(String))),
  };

  const emptyMarkup = (
    <EmptyData
      variant="plain"
      title={filtered ? copy.emptyFiltered : copy.emptyCases}
      description={filtered ? null : copy.emptyCasesDesc}
    >
      {filtered ? (
        <Button onClick={resetFilters}>{copy.clearFilters}</Button>
      ) : (
        <>
          <Button disabled={!canWrite} onClick={() => setAiOpen(true)}>
            <AppIcon icon={Sparkles} size={14} />
            <span>{copy.aiGenerate}</span>
          </Button>
          <Button type="primary" disabled={!canWrite} onClick={() => app.openCaseEditor(null)}>
            <AppIcon icon={Plus} size={14} />
            <span>{copy.newCase}</span>
          </Button>
        </>
      )}
    </EmptyData>
  );

  return (
    <div className="ua-cases-panel">
      <aside className="ua-cases-side" aria-label={copy.treeLabel}>
        <div className="ua-cases-side-list">
          {/* 插件自己的目录树（ui_modules）：根节点「全部用例」与顶级目录平级（默认可见、各自
           * 收起）；点目录行按「节点 + 全部子孙」筛选，目录的新增 / 删除都在这棵树上；展开
           * 状态按人记忆。不镜像测试用例侧的需求树。 */}
          <CaseTree
            canWrite={canWrite}
            modules={modules}
            activeModuleId={moduleFilter}
            copy={copy}
            reveal={revealDirectory}
            onClearSelect={() => applyModule('')}
            onModuleCreate={openCreateModule}
            onModuleSelect={applyModule}
            onModuleRename={openRenameModule}
            onModuleDelete={confirmDeleteModule}
          />
        </div>
      </aside>
      <div className="ua-cases-main">
        <div className="ua-cases-toolbar">
          {search ? (
            <AppSearch
              type="search"
              width={240}
              value={search.value}
              placeholder={search.placeholder}
              aria-label={search.ariaLabel}
              onChange={(event) => search.onChange(event.target.value)}
              allowClear
            />
          ) : null}


          <Select
            className="ua-cases-prio"
            value={priority || undefined}
            placeholder={copy.allPriorities}
            allowClear
            options={PRIORITIES.map((p) => ({ value: p, label: p }))}
            onChange={(value) => applyPriority(value === undefined || value === null ? '' : String(value))}
            aria-label={copy.allPriorities}
          />
          <div className="ua-cases-toolbar-side">
            {selected.size > 0 ? (
              <div className="ua-cases-batch">
                <span>{copy.selectedCount(String(selected.size))}</span>
                <Button
                  type="primary"
                  disabled={!canWrite}
                  onClick={() => app.openStartRunDialog({ caseIds: [...selected] })}
                >
                  <AppIcon icon={Play} size={12} />
                  <span>{copy.batchRun}</span>
                </Button>
                <Button
                  onClick={() => app.openScriptPreview({ caseIds: [...selected] })}
                >
                  <AppIcon icon={Code} size={12} />
                  <span>{copy.script}</span>
                </Button>
                <Button
                  danger
                  disabled={!canWrite}
                  data-testid="batch-delete"
                  onClick={openBatchDelete}
                >
                  <AppIcon icon={Trash2} size={12} />
                  <span>{copy.batchDelete}</span>
                </Button>
              </div>
            ) : null}
            <Button disabled={!canWrite} onClick={() => setAiOpen(true)}>
              <AppIcon icon={Sparkles} size={14} />
              <span>{copy.aiGenerate}</span>
            </Button>
            <Button type="primary" disabled={!canWrite} onClick={() => app.openCaseEditor(null)}>
              <AppIcon icon={Plus} size={14} />
              <span>{copy.newCase}</span>
            </Button>
          </div>
        </div>
        <div className="ua-cases-tablewrap">
          <AppTable<UiCase>
            className="ua-cases-table"
            rowKey="id"
            columns={columns}
            dataSource={items}
            rowSelection={rowSelection}
            loading={!loaded}
            pagination={false}
            onChange={handleTableChange}
            scroll={{ x: 'max-content' }}
            locale={{ emptyText: emptyMarkup }}
          />
        </div>
        <AppPagination
          className="ua-pagination"
          current={page}
          pageSize={pageSize}
          total={total}
          onChange={(p, nextPageSize) => {
            const size = Number(nextPageSize) || DEFAULT_PAGE_SIZE;
            if (size !== queryRef.current.pageSize) applyPageSize(size);
            else applyPage(Number(p));
          }}
          showSizeChanger
          showTotal={(n) => copy.totalRows(String(n))}
        />
      </div>
      {aiOpen ? (
    <AiGenerateDialog
      onClose={() => setAiOpen(false)}
      onApplied={handleAiApplied}
      aiConcurrency={aiConcurrency}
      preselectCaseIds={aiPreselect}
      reqCatalog={reqCatalog}
    />
  ) : null}
      <ConfirmDialog
        open={deleteTarget !== null}
        title={copy.confirmDeleteTitle}
        message={deleteTarget ? copy.confirmDeleteCase(deleteTarget.name) : undefined}
        confirmLabel={copy.confirm}
        cancelLabel={copy.cancel}
        onConfirm={deleteSelectedCase}
        onClose={() => setDeleteTarget(null)}
      />
      <ConfirmDialog
        open={batchDeleteTarget !== null}
        title={copy.batchDelete}
        message={batchDeleteTarget ? copy.batchDeleteConfirm(String(batchDeleteTarget.length)) : undefined}
        confirmLabel={copy.confirm}
        cancelLabel={copy.cancel}
        onConfirm={() => void deleteBatchCases()}
        onClose={() => setBatchDeleteTarget(null)}
      />
      <ConfirmDialog
        open={moduleDeleteTarget !== null}
        title={copy.confirmDeleteTitle}
        message={moduleDeleteTarget
          ? copy.moduleDeleteConfirm(
            moduleDeleteTarget.name,
            String(Number(moduleDeleteTarget.caseCount ?? 0) || 0),
            directChildCount.get(moduleDeleteTarget.id) || 0,
          )
          : undefined}
        confirmLabel={copy.confirm}
        cancelLabel={copy.cancel}
        onConfirm={deleteSelectedModule}
        onClose={() => setModuleDeleteTarget(null)}
      />
      {moduleModal ? (
        <AppDialog
          open
          title={moduleModal.mode === 'rename' ? copy.renameModule : copy.newModule}
          size="sm"
          onClose={() => setModuleModal(null)}
          footer={(
            <>
              <Button onClick={() => setModuleModal(null)}>{copy.cancel}</Button>
              <Button type="primary" onClick={() => moduleForm.submit()}>{copy.confirm}</Button>
            </>
          )}
        >
          <AppForm
            className="ua-cases-mod-form"
            form={moduleForm}
            layout="vertical"
            initialValues={{ name: moduleModal.initialName, parentId: moduleModal.parentId }}
            onFinish={(values) => void submitModuleModal(values)}
          >
            <AppFormItem
              name="name"
              label={copy.moduleLabel}
              required
              rules={[{ required: true, whitespace: true, message: copy.moduleNameRequired }]}
            >
              <Input
                placeholder={copy.moduleNamePh}
                maxLength={120}
                data-testid="module-name-input"
                onPressEnter={() => moduleForm.submit()}
              />
            </AppFormItem>
            {moduleModal.mode === 'create' ? (
              <AppFormItem name="parentId" label={copy.moduleParentLabel} className="ua-cases-mod-parent">
                {/* 上级目录：与左侧目录树同一层级（目录树下拉，选中后显示完整路径）；
                 * 清空 = 顶级。 */}
                <TreeSelect
                  treeData={moduleParentTree}
                  treeNodeLabelProp="path"
                  allowClear
                  placeholder={copy.moduleParentNone}
                  showSearch
                  filterTreeNode={(query, node) => directoryNodeMatches(node as unknown as DirectorySelectNode, query)}
                  popupMatchSelectWidth={false}
                  style={{ width: '100%' }}
                  aria-label={copy.moduleParentLabel}
                />
              </AppFormItem>
            ) : null}
          </AppForm>
        </AppDialog>
      ) : null}
    </div>
  );
}
