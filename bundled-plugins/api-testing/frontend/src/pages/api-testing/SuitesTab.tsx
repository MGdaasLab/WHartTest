/**
 * 测试套件页签：接口用例 + 场景用例 + 环境的持久化批次，可重复执行。
 * - 列表：AppTable（编号 / 名称 / 组成 / 环境 / 更新时间 / 操作），行内 ⋯ 更多菜单；
 * - 新建 / 编辑：AppDialog（lg）+ AppForm 字段 + 两组挑选列表（at-pick-grid）；接口用例
 *   按「目录 → 接口 → 用例」勾选树挑选（WHTEST-2357，与接口页同一套展示），场景用例
 *   数据上没有目录维度，保持平铺勾选列表；
 * - 「运行」走 suites/run（套件自带环境优先），成功后切到执行记录页签看报告。
 */
import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { Form } from 'antd';
import { App as AntdApp, Button, Checkbox, Dropdown, Input, Select, Spin } from 'antd';
import type { MenuProps, TableProps } from 'antd';
import { Ellipsis, Layers, Play, Plus, RefreshCcw, Trash2, Pencil } from 'lucide-react';
import type { TabProps } from './ApiTestingPage';
import { AppDialog } from '../../components/AppDialog';
import { AppForm, AppFormItem } from '../../components/form';
import { AppSearch } from '../../components/search';
import {
  AppTable,
  DEFAULT_TABLE_SORT,
  serverSorter,
  sortParams,
  tableSortFromChange,
  type TableSortState,
} from '../../components/table';
import { AppPagination, DEFAULT_PAGE_SIZE } from '../../components/pagination';
import { EmptyData } from '../../components/empty';
import { AppIcon } from '../../components/icon/AppIcon';
import { useConfirmAction } from '../../components/ConfirmDialog';
import { canWriteLibrary, read, resolveError, write } from '../../api';
import { useHost } from '../../hooks/useHost';
import { useEnvs } from '../../hooks/useEnvs';
import { usePluginModalMask } from '../../hooks/usePluginModalMask';
import { getCopy } from '../../i18n';
import { ENV_NONE, SEARCH_DEBOUNCE_MS } from '../../constants';
import { formatTime, num } from '../../utils/format';
import { buildCasePickTree, type PickCaseRow } from './components/picktree/pickTreeModel';
import { PickTree } from './components/picktree/PickTree';

export interface SuiteFormValues {
  name: string;
  environmentId: string;
  description: string;
  stopOnFail: boolean;
}

interface SuitesTabProps extends TabProps {
  /** 套件执行发起成功（页面切到执行记录页签并打开详情）。 */
  onRunStarted?: (runId: string) => void;
}

interface SuiteRow {
  id: string;
  code: string;
  name: string;
  description?: string;
  itemIds?: string[];
  scenarioIds?: string[];
  itemCount?: number;
  scenarioCount?: number;
  environmentId?: string;
  versionId?: string;
  stopOnFail?: boolean;
  updatedAt?: string;
}

/** 接口用例行（type 别名才有隐式下标签名，可赋给 pickTree 的 PickCaseRow）。 */
type PickTest = {
  id: string;
  name?: string;
  method?: string;
  path?: string;
  module?: string;
  apiId?: string | null;
  apiName?: string;
};

interface PickScenario {
  id: string;
  name?: string;
  stepCount?: number;
}


const str = (value: unknown): string => (value === null || value === undefined ? '' : String(value));

/** 行内操作按钮：与 antd Dropdown 菜单共用 item 结构（onClick 由外部传入）。 */
const renderInlineMenuAction = (
  item: NonNullable<MenuProps['items']>[number],
  onClick: ({ key }: { key: string }) => void,
  loading = false,
) => {
  if (!item || !('label' in item) || !('key' in item)) return null;
  const action = item as Extract<NonNullable<MenuProps['items']>[number], { type?: 'item' }>;
  return (
    <Button
      key={String(action.key)}
      title={action.title}
      disabled={action.disabled}
      variant="text"
      color={action.danger ? 'danger' : 'default'}
      loading={loading}
      onClick={(event) => {
        event.stopPropagation();
        onClick({ key: String(item.key) });
      }}
    >
      {item.label}
    </Button>
  );
};

export function SuitesTab({ active, revision, scopeKey, afterWrite, onRunStarted }: SuitesTabProps) {
  const host = useHost();
  const t = getCopy(host.lang);
  const { message } = AntdApp.useApp();
  const { dialog: confirmDialog, ask: confirmAsk } = useConfirmAction();
  const envs = useEnvs();
  usePluginModalMask(true);

  const writable = Boolean(host.canWrite && canWriteLibrary());
  const hasVersion = Boolean(host.versionId);

  /* ---------- 列表 ---------- */
  const [items, setItems] = useState<SuiteRow[]>([]);
  const [total, setTotal] = useState(0);
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState(DEFAULT_PAGE_SIZE);
  const [sort, setSort] = useState<TableSortState>(DEFAULT_TABLE_SORT);
  const [listLoading, setListLoading] = useState(false);
  const [loaded, setLoaded] = useState(false);
  const [listError, setListError] = useState('');
  const listSeqRef = useRef(0);

  const pages = Math.max(1, Math.ceil(total / pageSize));

  const load = useCallback(async () => {
    const seq = ++listSeqRef.current;
    setListLoading(true);
    setListError('');
    try {
      const res = (await read('suites/list', { page, pageSize, ...sortParams(sort) })) as {
        items?: unknown;
        total?: unknown;
      } | null;
      if (seq !== listSeqRef.current) return;
      setItems(
        (Array.isArray(res?.items) ? res.items : []).filter(
          (item): item is SuiteRow => Boolean(item) && typeof item === 'object' && Boolean((item as SuiteRow).id),
        ),
      );
      setTotal(Number(res?.total) || 0);
      setLoaded(true);
    } catch (err) {
      if (seq !== listSeqRef.current) return;
      setListError(resolveError(err) || t.errUnknown);
      setLoaded(true);
    } finally {
      if (seq === listSeqRef.current) setListLoading(false);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [page, pageSize, sort]);

  const loadRef = useRef(load);
  useEffect(() => {
    loadRef.current = load;
  });
  useEffect(() => {
    if (!active) return;
    void loadRef.current();
  }, [active, revision, scopeKey, page, pageSize, load]);

  /* ---------- 新建 / 编辑 ---------- */
  const [editorOpen, setEditorOpen] = useState(false);
  const [editing, setEditing] = useState<SuiteRow | null>(null);
  const [suiteForm] = Form.useForm<SuiteFormValues>();

  const [saving, setSaving] = useState(false);
  const [pickedTests, setPickedTests] = useState<ReadonlySet<string>>(new Set());
  const [pickedScenarios, setPickedScenarios] = useState<ReadonlySet<string>>(new Set());
  const [pickTests, setPickTests] = useState<PickTest[]>([]);
  const [pickScenarios, setPickScenarios] = useState<PickScenario[]>([]);
  const [extraTests, setExtraTests] = useState<PickTest[]>([]);
  const [extraScenarios, setExtraScenarios] = useState<PickScenario[]>([]);
  const [testSearch, setTestSearch] = useState('');
  const [scenarioSearch, setScenarioSearch] = useState('');
  /** 接口用例树（WHTEST-2357）：搜索词落定值（搜索态全展开用）+ 显式展开的目录集合（默认收起）。 */
  const [testKeyword, setTestKeyword] = useState('');
  const [testDirExpanded, setTestDirExpanded] = useState<ReadonlySet<string>>(new Set());
  const [pickLoading, setPickLoading] = useState(false);
  const pickSeqRef = useRef(0);
  const scenarioPickSeqRef = useRef(0);
  const testKeywordRef = useRef('');
  const scenarioKeywordRef = useRef('');
  const testTimerRef = useRef<number | null>(null);
  const scenarioTimerRef = useRef<number | null>(null);

  usePluginModalMask(editorOpen);

  const resetEditor = useCallback((row: SuiteRow | null) => {
    setEditing(row);
    suiteForm.setFieldsValue({
      name: row ? row.name : '',
      description: row ? row.description || '' : '',
      environmentId: row ? row.environmentId || '' : '',
      stopOnFail: row ? Boolean(row.stopOnFail) : false,
    });
    setPickedTests(new Set(row ? row.itemIds || [] : []));
    setPickedScenarios(new Set(row ? row.scenarioIds || [] : []));
    setPickTests([]);
    setPickScenarios([]);
    setExtraTests([]);
    setExtraScenarios([]);
    setTestSearch('');
    setScenarioSearch('');
    setTestKeyword('');
    setTestDirExpanded(new Set());
    testKeywordRef.current = '';
    scenarioKeywordRef.current = '';
  }, []);

  const openCreate = useCallback(() => {
    resetEditor(null);
    setEditorOpen(true);
  }, [resetEditor]);

  const openEdit = useCallback(
    (row: SuiteRow) => {
      resetEditor(row);
      setEditorOpen(true);
    },
    [resetEditor],
  );

  const loadPickTests = useCallback(async () => {
    const seq = ++pickSeqRef.current;
    try {
      const res = (await read('tests/list', {
        all: true,
        ...(testKeywordRef.current ? { keyword: testKeywordRef.current } : {}),
      })) as { items?: unknown } | null;
      if (seq !== pickSeqRef.current) return;
      setPickTests(
        (Array.isArray(res?.items) ? res.items : []).filter(
          (item): item is PickTest => Boolean(item) && typeof item === 'object' && Boolean((item as PickTest).id),
        ),
      );
    } catch (err) {
      if (seq !== pickSeqRef.current) return;
      message.error(resolveError(err) || t.errUnknown);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [message, t]);

  const loadPickScenarios = useCallback(async () => {
    const seq = ++scenarioPickSeqRef.current;
    try {
      const res = (await read('scenarios/list', {
        all: true,
        ...(scenarioKeywordRef.current ? { keyword: scenarioKeywordRef.current } : {}),
      })) as { items?: unknown } | null;
      if (seq !== scenarioPickSeqRef.current) return;
      setPickScenarios(
        (Array.isArray(res?.items) ? res.items : []).filter(
          (item): item is PickScenario =>
            Boolean(item) && typeof item === 'object' && Boolean((item as PickScenario).id),
        ),
      );
    } catch (err) {
      if (seq !== scenarioPickSeqRef.current) return;
      message.error(resolveError(err) || t.errUnknown);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [message, t]);

  useEffect(() => {
    if (!editorOpen) return;
    let stale = false;
    setPickLoading(true);
    void (async () => {
      await Promise.all([loadPickTests(), loadPickScenarios()]);
      if (stale) return;
      setPickLoading(false);
      const ensure = async (
        ids: ReadonlySet<string>,
        have: { id: string }[],
        get: (id: string) => Promise<{ item?: unknown } | null>,
        append: (item: { id: string }) => void,
      ) => {
        for (const id of [...ids].slice(0, 50)) {
          if (have.some((x) => x.id === id)) continue;
          try {
            const res = (await get(id)) as { item?: unknown } | null;
            const item = res && typeof res.item === 'object' && res.item !== null ? (res.item as { id: string }) : null;
            if (item && item.id) append(item);
          } catch {
            // 已不存在（被删）：勾选保留但没有行可看
          }
        }
      };
      await ensure(pickedTests, [...pickTests, ...extraTests], (id) => read('tests/get', { id }) as Promise<{ item?: unknown } | null>, (item) =>
        setExtraTests((prev) => [...prev, item as PickTest]),
      );
      await ensure(pickedScenarios, [...pickScenarios, ...extraScenarios], (id) => read('scenarios/get', { id }) as Promise<{ item?: unknown } | null>, (item) =>
        setExtraScenarios((prev) => [...prev, item as PickScenario]),
      );
    })();
    return () => {
      stale = true;
      if (testTimerRef.current !== null) window.clearTimeout(testTimerRef.current);
      if (scenarioTimerRef.current !== null) window.clearTimeout(scenarioTimerRef.current);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [editorOpen]);

  const onTestSearch = (value: string) => {
    setTestSearch(value);
    if (testTimerRef.current !== null) window.clearTimeout(testTimerRef.current);
    testTimerRef.current = window.setTimeout(() => {
      testTimerRef.current = null;
      testKeywordRef.current = value.trim();
      setTestKeyword(value.trim());
      void loadPickTests();
    }, SEARCH_DEBOUNCE_MS);
  };

  const onScenarioSearch = (value: string) => {
    setScenarioSearch(value);
    if (scenarioTimerRef.current !== null) window.clearTimeout(scenarioTimerRef.current);
    scenarioTimerRef.current = window.setTimeout(() => {
      scenarioTimerRef.current = null;
      scenarioKeywordRef.current = value.trim();
      void loadPickScenarios();
    }, SEARCH_DEBOUNCE_MS);
  };

  const toggleIn = (set: ReadonlySet<string>, id: string, on: boolean): ReadonlySet<string> => {
    const next = new Set(set);
    if (on) next.add(id);
    else next.delete(id);
    return next;
  };

  const shownTests = [...extraTests.filter((x) => !pickTests.some((a) => a.id === x.id)), ...pickTests];
  const shownScenarios = [...extraScenarios.filter((x) => !pickScenarios.some((a) => a.id === x.id)), ...pickScenarios];

  /* ---------- 接口用例勾选树（WHTEST-2357：与接口页 / AI 生成同一套目录树展示） ---------- */

  // 搜索走 tests/list 的服务端 keyword（沿用既有取数）；树在客户端按返回行分组。
  // 默认全收起（与 AiDialog 同口径），显式展开记进 testDirExpanded；搜索态全展开。
  // extraTests（已删但仍勾选的用例）module 未知，落进「无目录」组保持可见、可取消勾选。
  const testTree = useMemo(
    () => buildCasePickTree(shownTests as PickCaseRow[], [], testKeyword, host.lang, 0),
    [shownTests, testKeyword, host.lang],
  );
  const testExpandedKeys: React.Key[] = testKeyword
    ? testTree.allExpandableKeys
    : testTree.allExpandableKeys.filter((key) => testDirExpanded.has(String(key).slice(2)));
  const testCheckedKeys: React.Key[] = [...pickedTests].map((id) => `c:${id}`);

  const onTestTreeExpand = (keys: React.Key[], info: { expanded: boolean; node: { key: React.Key } }): void => {
    const path = String(info.node.key).slice(2);
    setTestDirExpanded((prev) => {
      const next = new Set(prev);
      if (info.expanded) next.add(path);
      else next.delete(path);
      return next;
    });
  };

  // onCheck 回传级联后的全量 keys（目录 / 接口键在内）：展开成用例 id 重算 picked 集合。
  // 搜索视图过滤掉的已选用例不参与本次重算——勾选只治理当前可见的行。
  const onTestTreeCheck = (checked: React.Key[] | { checked: React.Key[]; halfChecked: React.Key[] }): void => {
    const keys = Array.isArray(checked) ? checked : checked.checked;
    const visible = new Set(shownTests.map((item) => item.id));
    const next = new Set([...pickedTests].filter((id) => !visible.has(id)));
    const seen = new Set<string>();
    const addId = (id: string): void => {
      if (!id || seen.has(id)) return;
      seen.add(id);
      next.add(id);
    };
    for (const key of keys) {
      const k = String(key);
      if (k.startsWith('c:')) addId(k.slice(2));
      else if (k.startsWith('a:')) for (const id of testTree.apiLeafIds.get(k.slice(2)) ?? []) addId(id);
      else if (k.startsWith('d:')) for (const id of testTree.dirLeafIds.get(k.slice(2)) ?? []) addId(id);
    }
    setPickedTests(next);
  };

  // 行点击只对用例行生效（点行等价勾选）；目录 / 接口行交给展开箭头与勾选框。
  const onTestTreeSelect = (_keys: React.Key[], info: { node: { key: React.Key } }): void => {
    const k = String(info.node.key);
    if (!k.startsWith('c:')) return;
    const id = k.slice(2);
    setPickedTests((prev) => toggleIn(prev, id, !prev.has(id)));
  };

  const save = useCallback(async (values: SuiteFormValues) => {
    if (saving) return;
    const name = values.name.trim();
    if (!pickedTests.size && !pickedScenarios.size) {
      message.error(t.suiteNoSelection);
      return;
    }
    setSaving(true);
    try {
      const payload = {
        name,
        description: values.description || '',
        itemIds: [...pickedTests],
        scenarioIds: [...pickedScenarios],
        environmentId: values.environmentId || '',
        stopOnFail: Boolean(values.stopOnFail),
      };
      if (editing) await write('suites/update', { id: editing.id, ...payload });
      else await write('suites/create', { ...payload, projectVersionId: host.versionId });
      message.success(t.suitesSaved);
      setEditorOpen(false);
      afterWrite('suites');
      void loadRef.current();
    } catch (err) {
      message.error(resolveError(err));
    } finally {
      setSaving(false);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [saving, pickedTests, pickedScenarios, editing, host.versionId, afterWrite, message, t]);

  /* ---------- 运行 / 删除 ---------- */
  // 同一项目同时只能有一个执行：发起执行同一时间只放一个在途（WHTEST-2555）。ref 是锁——同步生效，
  // 挡住重渲染之前的连点；state 只记是哪一行：那一行的「运行」转 loading，其余行的「运行」置灰。
  const launchingRef = useRef(false);
  const [launchingId, setLaunchingId] = useState('');
  const runSuite = useCallback(
    async (row: SuiteRow) => {
      if (launchingRef.current) return;
      const environmentId =
        str(row.environmentId) ||
        (envs.envChoice && envs.envChoice !== ENV_NONE ? str(envs.envChoice) : '');
      if (!environmentId) {
        message.error(t.environmentRequired);
        return;
      }
      // 套件绑定版本 ≠ 当前版本上下文时直接提示（WHTEST-2359：版本名在此展示，后端守卫兜底）。
      const suiteVersionId = str(row.versionId);
      if (suiteVersionId && host.versionId && suiteVersionId !== host.versionId) {
        const versionName =
          (host.versions || []).find((v) => v && v.id === suiteVersionId)?.name || suiteVersionId;
        message.error(t.suitesVersionMismatch(str(row.code), versionName));
        return;
      }
      launchingRef.current = true;
      setLaunchingId(row.id);
      try {
        const res = (await write('suites/run', {
          id: row.id,
          environmentId,
          ...(envs.selectedNodeId ? { nodeId: envs.selectedNodeId } : {}),
        })) as { item?: { id?: unknown } } | null;
        const runId = res?.item && res.item.id ? String(res.item.id) : '';
        message.success(t.suitesRunStarted(str(row.code)));
        afterWrite?.('suites');
        if (runId) onRunStarted?.(runId);
      } catch (err) {
        message.error(resolveError(err));
      } finally {
        launchingRef.current = false;
        setLaunchingId('');
      }
    },
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [message, t, envs.envChoice, envs.selectedNodeId, afterWrite, onRunStarted, host.versionId, host.versions],
  );

  const removeSuite = useCallback(
    async (row: SuiteRow) => {
      const ok = await confirmAsk({
        title: t.suitesDeleteTitle,
        message: t.suitesDeleteMsg(str(row.name)),
        confirmLabel: t.actionDelete,
        cancelLabel: t.cancel,
      });
      if (!ok) return;
      try {
        await write('suites/delete', { id: row.id });
        message.success(t.suitesDeleted);
        afterWrite('suites');
        void loadRef.current();
      } catch (err) {
        message.error(resolveError(err));
      }
    },
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [confirmAsk, afterWrite, message, t],
  );

  const envName = useCallback(
    (envId: string) => {
      if (!envId) return t.envNone;
      const found = (envs.envs as { id: string; name: string }[]).find((env) => env && env.id === envId);
      return found ? found.name : envId;
    },
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [envs.envs, t],
  );

  const menuItems = (row: SuiteRow): NonNullable<MenuProps['items']> => {
    const disabled = !writable || !hasVersion;
    const labelNode = (text: string) => (disabled ? <span title={t.versionRequired}>{text}</span> : text);
    // 发起执行期间其余行的「运行」置灰；置灰的按钮不派发鼠标事件，原因挂在标签的 span 上。
    const runLocked = launchingId !== '' && row.id !== launchingId;
    return [
      {
        key: 'run',
        icon: <AppIcon icon={Play} size={14} />,
        label:
          runLocked && !disabled ? <span title={t.suitesRunLaunching}>{t.suitesRunAction}</span> : labelNode(t.suitesRunAction),
        disabled: disabled || runLocked,
      },
      {
        key: 'edit',
        icon: <AppIcon icon={Pencil} size={14} />,
        label: labelNode(t.suitesEdit),
        disabled,
      },
      {
        key: 'delete',
        icon: <AppIcon icon={Trash2} size={14} />,
        label: labelNode(t.actionDelete),
        danger: true,
        disabled,
      },
    ];
  };

  const columns: TableProps<SuiteRow>['columns'] = [
    {
      title: t.colCode,
      dataIndex: 'code',
      width: 144,
      ...serverSorter('code', sort),
      render: (value: unknown) => <span>{str(value)}</span>,
    },
    {
      title: t.colName,
      dataIndex: 'name',
      ellipsis: true,
      ...serverSorter('name', sort),
      render: (_: unknown, row) => (
        <div className="at-cell-main">
          <span className="at-cell-title at-ellipsis" title={str(row.name)}>
            {str(row.name)}
          </span>
          {row.description ? (
            <div className="at-cell-sub at-ellipsis" title={str(row.description)}>
              {str(row.description)}
            </div>
          ) : null}
        </div>
      ),
    },
    {
      title: t.colEnv,
      dataIndex: 'environmentId',
      width: 172,
      responsive: ['lg'],
      ellipsis: true,
      ...serverSorter('environment', sort),
      render: (value: unknown) => <span title={envName(str(value))}>{envName(str(value))}</span>,
    },
    {
      title: t.colCases,
      width: 138,
      align: 'left',
      ...serverSorter('itemCount', sort),
      render: (_: unknown, row) => <span className="at-num">{num(row.itemCount ?? row.itemIds?.length ?? 0)}</span>,
    },
    {
      title: t.colScenarioCases,
      width: 132,
      align: 'left',
      ...serverSorter('scenarioCount', sort),
      render: (_: unknown, row) => (
        <span className="at-num">{num(row.scenarioCount ?? row.scenarioIds?.length ?? 0)}</span>
      ),
    },
    {
      title: t.colTime,
      dataIndex: 'updatedAt',
      width: 156,
      responsive: ['lg'],
      ...serverSorter('updatedAt', sort),
      render: (value: unknown) => <span>{formatTime(str(value))}</span>,
    },
    {
      title: t.colActions,
      key: 'actions',
      width: 260,
      align: 'center',
      render: (_: unknown, row) => {
        const actionItems = menuItems(row);
        const handleClick = ({ key }: { key: string }) => {
          if (key === 'run') void runSuite(row);
          if (key === 'edit') openEdit(row);
          if (key === 'delete') void removeSuite(row);
        };
        // ≤ 3 平铺、> 3 收进更多菜单（对齐 test-cases CaseTable 口径）。
        return (
          <span className="at-row">
            {actionItems.length > 3 ? (
              <Dropdown
                trigger={['click']}
                menu={{
                  items: actionItems,
                  onClick: ({ key, domEvent }) => {
                    domEvent.stopPropagation();
                    handleClick({ key });
                  },
                }}
              >
                <Button
                  variant="text"
                  color="default"
                  aria-label={`${t.colActions}: ${str(row.name)}`}
                  icon={<AppIcon icon={Ellipsis} size={14} />}
                />
              </Dropdown>
            ) : (
              actionItems.map((item) =>
                renderInlineMenuAction(
                  item,
                  handleClick,
                  row.id === launchingId && item !== null && 'key' in item && item.key === 'run',
                ),
              )
            )}
          </span>
        );
      },
    },
  ];

  const showTable = loaded && items.length > 0;

  return (
    <div className="at-panel">
      {confirmDialog}
      <div className="at-toolbar">
        <div className="at-toolbar-left">
          {/* <span className="at-toolbar-title">
            {t.tabSuites}
            <span className="at-count">{num(total)}</span>
          </span> */}
        </div>
        <div className="at-toolbar-right">
          <Button
            type="primary"
            icon={<AppIcon icon={Plus} size={14} />}
            disabled={!writable || !hasVersion}
            title={!hasVersion ? t.versionRequired : undefined}
            onClick={openCreate}
          >
            {t.suitesCreate}
          </Button>
        </div>
      </div>
      <div className="at-table-wrap">
        {showTable ? (
          <AppTable<SuiteRow>
            rowKey="id"
            columns={columns}
            dataSource={items}
            pagination={false}
            loading={listLoading}
            onChange={(_pagination, _filters, sorter, extra) => {
              if (extra.action !== 'sort') return;
              const next = tableSortFromChange(sorter);
              if (next.key === sort.key && next.dir === sort.dir) return;
              setSort(next);
              setPage(1);
            }}
          />
        ) : listLoading ? (
          <div className="at-state">
            <div className="at-inline-loading" role="status">
              <Spin />
              <span>{t.loading}</span>
            </div>
          </div>
        ) : listError ? (
          <div className="at-state">
            <EmptyData variant="plain" module="default" title={t.loadFailed} description={listError}>
              <Button icon={<AppIcon icon={RefreshCcw} size={14} />} onClick={() => void loadRef.current()}>
                {t.retry}
              </Button>
            </EmptyData>
          </div>
        ) : loaded ? (
          <div className="at-state">
            <EmptyData variant="plain" module="default" title={t.suitesEmptyTitle} description={t.suitesEmptyDesc}>
              {writable && hasVersion ? (
                <Button
                  type="primary"
                  icon={<AppIcon icon={Plus} size={14} />}
                  onClick={openCreate}
                >
                  {t.suitesCreate}
                </Button>
              ) : null}
            </EmptyData>
          </div>
        ) : null}
      </div>
      {total > 0 ? (
        <footer className="at-pager">
          <span className="at-pager-info">{t.totalRows(total)}</span>
          <AppPagination
            current={page}
            pageSize={pageSize}
            total={total}
            showSizeChanger
            onChange={(next, nextPageSize) => {
              const size = Number(nextPageSize) || DEFAULT_PAGE_SIZE;
              if (size !== pageSize) {
                setPageSize(size);
                setPage(1);
                return;
              }
              setPage(Math.min(pages, Math.max(1, next)));
            }}
          />
        </footer>
      ) : null}

      <AppDialog
        open={editorOpen}
        onClose={() => setEditorOpen(false)}
        title={editing ? `${t.suitesEdit} · ${str(editing.code)}` : t.suitesCreate}
        size="lg"
        busy={saving}
        className="at-run-dlg"
        footer={
          <div className="at-dlg-foot">
            <span className="at-muted">{t.suitesPicked(pickedTests.size, pickedScenarios.size)}</span>
            <span className="at-spacer" />
            <Button onClick={() => setEditorOpen(false)}>{t.cancel}</Button>
            <Button type="primary" disabled={!writable || saving} loading={saving} onClick={() => suiteForm.submit()}>
              {t.save}
            </Button>
          </div>
        }
      >
        <div className="at-stack">
          <AppForm form={suiteForm} layout="vertical" onFinish={(values) => void save(values)}>
            <div className="at-grid at-grid--2">
              <AppFormItem name="name" label={t.suiteNameLabel} required style={{ marginBottom: 0 }} rules={[{ required: true, whitespace: true, message: t.suiteNameRequired }]}>
                <Input
                  id="at-suite-name"
                  maxLength={200}
                  autoComplete="off"
                  data-autofocus
                  placeholder={t.suiteNamePlaceholder}
                  aria-label={t.suiteNameLabel}
                />
              </AppFormItem>
              <AppFormItem name="environmentId" label={t.runEnvLabel} style={{ marginBottom: 0 }}>
                <Select
                  id="at-suite-env"
                  style={{ width: '100%' }}
                  placeholder={t.envNoDefault}
                  allowClear
                  options={(envs.envs as { id: string; name: string }[]).map((env: { id: string; name: string }) => ({
                    value: env.id,
                    label: env.name,
                  }))}
                  aria-label={t.runEnvLabel}
                />
              </AppFormItem>
            </div>
            <AppFormItem name="description" label={t.suiteDescLabel} style={{ marginBottom: 0, marginTop: 12 }}>
              <Input
                id="at-suite-desc"
                maxLength={20000}
                autoComplete="off"
                aria-label={t.suiteDescLabel}
              />
            </AppFormItem>
            {/* 失败即停（与 UI 自动化套件同款提示与位置：描述/说明之下）。 */}
            <AppFormItem name="stopOnFail" valuePropName="checked" style={{ marginBottom: 0, marginTop: 12 }}>
              <Checkbox id="at-suite-stop" aria-label={t.suiteStopOnFail}>{t.suiteStopOnFail}</Checkbox>
            </AppFormItem>
          </AppForm>
          <div className="at-pick-grid">
            <div className="at-pick">
              <div className="at-pick-head">
                <span className="at-pick-title">{t.runPickTests}</span>
                {pickedTests.size ? <span className="at-count">{pickedTests.size}</span> : null}
                <div className="at-spacer" />
                <AppSearch
                  width={180}
                  value={testSearch}
                  placeholder={t.searchTestsPicker}
                  aria-label={t.searchTestsPicker}
                  onChange={(e) => onTestSearch(e.target.value)}
                />
              </div>
              <div className="at-pick-list" role="group" aria-label={t.runPickTests}>
                {pickLoading ? (
                  <div className="at-inline-loading" role="status">
                    <Spin size="small" />
                    <span>{t.loading}</span>
                  </div>
                ) : shownTests.length ? (
                  <PickTree
                    className="app-tree at-pick-tree"
                    nodes={testTree.nodes}
                    meta={testTree.meta}
                    t={t}
                    countTitle={t.runPickTests}
                    checkable
                    selectedKeys={[]}
                    checkedKeys={testCheckedKeys}
                    expandedKeys={testExpandedKeys}
                    onExpand={onTestTreeExpand}
                    onSelect={onTestTreeSelect}
                    onCheck={onTestTreeCheck}
                    aria-label={t.runPickTests}
                  />
                ) : (
                  <div className="at-hint">{t.emptyFiltered}</div>
                )}
              </div>
            </div>
            <div className="at-pick">
              <div className="at-pick-head">
                <span className="at-pick-title">{t.runPickScenarios}</span>
                {pickedScenarios.size ? <span className="at-count">{pickedScenarios.size}</span> : null}
                <div className="at-spacer" />
                <AppSearch
                  width={180}
                  value={scenarioSearch}
                  placeholder={t.searchScenariosPicker}
                  aria-label={t.searchScenariosPicker}
                  onChange={(e) => onScenarioSearch(e.target.value)}
                />
              </div>
              <div className="at-pick-list" role="group" aria-label={t.runPickScenarios}>
                {pickLoading ? (
                  <div className="at-inline-loading" role="status">
                    <Spin size="small" />
                    <span>{t.loading}</span>
                  </div>
                ) : shownScenarios.length ? (
                  shownScenarios.map((item) => {
                    const picked = pickedScenarios.has(item.id);
                    return (
                      <div
                        key={item.id}
                        className={`at-pick-row${picked ? ' is-picked' : ''}`}
                        onClick={() => setPickedScenarios((prev) => toggleIn(prev, item.id, !picked))}
                      >
                        <Checkbox
                          checked={picked}
                          onChange={(e) => setPickedScenarios((prev) => toggleIn(prev, item.id, e.target.checked))}
                          aria-label={String(item.name || '')}
                        />
                        <span className="at-pick-name at-ellipsis" title={String(item.name || '')}>
                          {String(item.name || '')}
                        </span>
                        <span className="at-muted">
                          {t.colSteps} {num(item.stepCount)}
                        </span>
                      </div>
                    );
                  })
                ) : (
                  <div className="at-hint">{t.emptyFiltered}</div>
                )}
              </div>
            </div>
          </div>
        </div>
      </AppDialog>
    </div>
  );
}
