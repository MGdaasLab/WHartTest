/**
 * 场景用例页签：列表（Ant Design AppTable，行内 ⋯ 更多菜单、勾选批量删除）、搜索与空态，
 * 以及场景编辑器（主视图，左步骤列表 + 右步骤详情）。新建场景用例 / AI 生成在页签工具条里。
 */
import React, { useCallback, useEffect, useRef, useState } from 'react';
import { App as AntdApp, Button, Dropdown, Spin } from 'antd';
import type { MenuProps, TableProps } from 'antd';

import {
  Copy,
  Ellipsis,
  Layers,
  Pencil,
  Play,
  Plus,
  RefreshCcw,
  Sparkles,
  Trash2,
  Unlink,
} from 'lucide-react';
import { useHost } from '../../hooks/useHost';
import { getCopy } from '../../i18n';
import { canWriteLibrary, computeScope, read, resolveError, write } from '../../api';
import { DEFAULT_PAGE_SIZE, SEARCH_DEBOUNCE_MS } from '../../constants';
import { formatTime, num } from '../../utils/format';
import { AppIcon } from '../../components/icon/AppIcon';
import { AppSearch } from '../../components/search';
import {
  AppTable,
  DEFAULT_TABLE_SORT,
  serverSorter,
  sortParams,
  tableSortFromChange,
  type TableSortState,
} from '../../components/table';
import { AppPagination } from '../../components/pagination';
import { EmptyData } from '../../components/empty';
import { useConfirmAction } from '../../components/ConfirmDialog';
import { CaseChangeMark, caseChangeOf, caseRefClass } from '../../components/badges';
import { strOf } from './components/casepicker/caseGroups';
import { ScenarioEditor } from './components/scenario/ScenarioEditor';
import { AiDialog } from './components/AiDialog';
import { canOpenClone, type TabProps } from './ApiTestingPage';
import type { LinkedTestCase } from '../../types';

type MenuAction = Extract<NonNullable<MenuProps['items']>[number], { type?: 'item' }>;

// AntDesign.md §4.1：3 个及以下动作平铺为纯文字钮；复用菜单项配置，保证危险 / 禁用 / 回调同源。
const renderInlineMenuAction = (item: NonNullable<MenuProps['items']>[number], loading?: boolean) => {
  if (!item || !('onClick' in item) || !('key' in item)) return null;
  const action = item as MenuAction;
  return (
    <Button
      key={String(action.key)}
      title={action.title}
      disabled={action.disabled}
      loading={loading}
      variant="text"
      color={action.danger ? 'danger' : 'default'}
      onClick={(event) => {
        event.stopPropagation();
        action.onClick?.({ key: action.key, domEvent: event } as Parameters<NonNullable<MenuAction['onClick']>>[0]);
      }}
    >
      {action.label}
    </Button>
  );
};

interface ScenarioRow {
  id: unknown;
  code?: unknown;
  versionId?: unknown;
  name?: unknown;
  description?: unknown;
  stepCount?: unknown;
  datasetRowCount?: unknown;
  updatedAt?: unknown;
  testCase?: unknown;
}

export interface ScenariosTabProps extends TabProps {
  /** 行内「执行」入口：页面接线后传入；缺省时提示「执行功能就绪后可用」。 */
  onRunScenario?: (scenarioIds: string[], name: string) => void;
}

function testCaseOf(source: { testCase?: unknown } | null | undefined): LinkedTestCase | null {
  return source && source.testCase && typeof source.testCase === 'object'
    ? (source.testCase as LinkedTestCase)
    : null;
}

export function ScenariosTab({
  active,
  revision,
  scopeKey,
  afterWrite,
  openClone,
  onRunScenario,
  onSwitchTab,
}: ScenariosTabProps) {
  const host = useHost();
  const t = getCopy(host.lang);
  const { message } = AntdApp.useApp();
  const { dialog: confirmDialog, ask: confirmAsk } = useConfirmAction();

  const [items, setItems] = useState<ScenarioRow[]>([]);
  const [total, setTotal] = useState(0);
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState(DEFAULT_PAGE_SIZE);
  const [sort, setSort] = useState<TableSortState>(DEFAULT_TABLE_SORT);
  const [loading, setLoading] = useState(false);
  const [loaded, setLoaded] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const [kwInput, setKwInput] = useState('');
  const [keyword, setKeyword] = useState('');
  const [editor, setEditor] = useState<{ open: boolean; id: string }>({ open: false, id: '' });
  const [aiOpen, setAiOpen] = useState(false);
  const [selectedKeys, setSelectedKeys] = useState<React.Key[]>([]);
  const [batchDeleting, setBatchDeleting] = useState(false);

  const seqRef = useRef(0);
  const keywordRef = useRef(keyword);
  const pageRef = useRef(page);
  const pageSizeRef = useRef(DEFAULT_PAGE_SIZE);
  const sortRef = useRef<TableSortState>(DEFAULT_TABLE_SORT);
  keywordRef.current = keyword;
  pageRef.current = page;
  sortRef.current = sort;

  // Search input debounce (250ms).
  useEffect(() => {
    const timer = window.setTimeout(() => {
      const next = kwInput.trim();
      setKeyword((cur) => {
        if (next === cur) return cur;
        pageRef.current = 1;
        setPage(1);
        return next;
      });
    }, SEARCH_DEBOUNCE_MS);
    return () => window.clearTimeout(timer);
  }, [kwInput]);

  const load = async () => {
    const seq = ++seqRef.current;
    setLoading(true);
    setError(null);
    try {
      const res = (await read('scenarios/list', {
        keyword: keywordRef.current,
        page: pageRef.current,
        pageSize: pageSizeRef.current,
        ...sortParams(sortRef.current),
      })) as { items?: unknown; total?: unknown; page?: unknown } | null;
      if (seq !== seqRef.current) return;
      const rows = (Array.isArray(res?.items) ? res.items : []).filter(
        (item): item is ScenarioRow => Boolean(item) && typeof item === 'object' && strOf((item as ScenarioRow).id) !== '',
      );
      const totalNow = Number(res?.total) || 0;
      const pageNow = Number(res?.page) || pageRef.current;
      // 勾选只对当前列表快照成立：每次取数落定（翻页 / 搜索 / 刷新）都清空，不留跨页脏勾选。
      setSelectedKeys([]);
      setItems(rows);
      setTotal(totalNow);
      pageRef.current = pageNow;
      setPage(pageNow);
      setLoaded(true);
      if (!rows.length && pageNow > 1) {
        const nextPage = Math.max(1, Math.ceil(totalNow / pageSizeRef.current));
        pageRef.current = nextPage;
        setPage(nextPage);
        void loadRef.current();
        return;
      }
    } catch (err) {
      if (seq !== seqRef.current) return;
      setError(err);
      setLoaded(true);
    } finally {
      if (seq === seqRef.current) setLoading(false);
    }
  };
  const loadRef = useRef(load);
  useEffect(() => {
    loadRef.current = load;
  });

  const prevScopeRef = useRef(scopeKey);
  useEffect(() => {
    if (!active) return;
    if (prevScopeRef.current !== scopeKey) {
      prevScopeRef.current = scopeKey;
      seqRef.current += 1;
      setItems([]);
      setTotal(0);
      pageRef.current = 1;
      setPage(1);
      setLoaded(false);
      setError(null);
    }
    void loadRef.current();
  }, [active, revision, scopeKey, keyword, sort]);

  const openCreate = () => setEditor({ open: true, id: '' });
  const openEdit = (id: string) => setEditor({ open: true, id });

  const runScenario = (item: ScenarioRow) => {
    if (onRunScenario) onRunScenario([strOf(item.id)], strOf(item.name));
    else message.info(t.runComingSoon);
  };

  const confirmAction = (options: { title: string; content: string; okText: string; danger?: boolean }) =>
    confirmAsk({
      title: options.title,
      message: options.content,
      confirmLabel: options.okText,
      cancelLabel: t.cancel,
      tone: options.danger ? 'danger' : 'primary',
    });

  const deleteRow = async (item: ScenarioRow) => {
    const ok = await confirmAction({
      title: t.deleteScenarioTitle,
      content: t.deleteScenarioMsg(strOf(item.name)),
      okText: t.actionDelete,
      danger: true,
    });
    if (!ok) return;
    try {
      await write('scenarios/delete', { id: strOf(item.id) });
      message.success(t.deleted);
      afterWrite('scenarios');
      void loadRef.current();
    } catch (err) {
      const msg = resolveError(err);
      if (msg) message.error(msg);
    }
  };

  const unlinkRow = async (item: ScenarioRow) => {
    const tc = testCaseOf(item);
    const ok = await confirmAction({
      title: t.scenarioUnlinkTitle,
      content: t.scenarioUnlinkMsg(tc ? strOf(tc.title) : strOf(item.name)),
      okText: t.scenarioUnlinkCase,
    });
    if (!ok) return;
    try {
      await write('scenarios/unlink', { id: strOf(item.id) });
      message.success(t.unlinkedOk);
      afterWrite('scenarios');
      void loadRef.current();
    } catch (err) {
      const msg = resolveError(err);
      if (msg) message.error(msg);
    }
  };

  // 批量删除：ids 在点「删除」前捕获——确认框打开期间列表若刷新清空勾选，删的仍是确认时的那批。
  const batchDeleteRows = async () => {
    const ids = selectedKeys.map((key) => String(key)).filter(Boolean);
    if (!ids.length || batchDeleting) return;
    const ok = await confirmAction({
      title: t.batchDeleteTitle,
      content: t.deleteScenariosBatchMsg(ids.length),
      okText: t.actionDelete,
      danger: true,
    });
    if (!ok) return;
    setBatchDeleting(true);
    try {
      await write('scenarios/delete', { ids });
      message.success(t.deleted);
      afterWrite('scenarios');
      void loadRef.current();
    } catch (err) {
      const msg = resolveError(err);
      if (msg) message.error(msg);
    } finally {
      setBatchDeleting(false);
    }
  };

  const pages = Math.max(1, Math.ceil(Math.max(0, total) / pageSizeRef.current));
  const goPage = (next: number) => {
    const clamped = Math.min(pages, Math.max(1, next));
    if (clamped === pageRef.current) return;
    pageRef.current = clamped;
    setPage(clamped);
    void loadRef.current();
  };

  const applyPageSize = (next: number) => {
    pageSizeRef.current = next;
    pageRef.current = 1;
    setPageSize(next);
    setPage(1);
    void loadRef.current();
  };

  if (editor.open) {
    return (
      <section className="at-panel">
        {confirmDialog}
        <ScenarioEditor
          scenarioId={editor.id}
          onClose={() => setEditor((cur) => ({ ...cur, open: false }))}
          afterWrite={() => afterWrite('scenarios')}
          reload={() => void loadRef.current()}
        />
      </section>
    );
  }

  const writable = canWriteLibrary();
  const reason = writable ? undefined : t.versionRequired;
  // 只读（未选项目版本）时不出选择列：批量删除与行内删除同一写门槛。
  const rowSelection: TableProps<ScenarioRow>['rowSelection'] = writable
    ? {
        selectedRowKeys: selectedKeys,
        onChange: (keys) => setSelectedKeys([...keys]),
      }
    : undefined;

  const moreItems = (item: ScenarioRow): NonNullable<MenuProps['items']> => {
    const tc = testCaseOf(item);
    const labelNode = (text: string, disabled?: boolean) =>
      disabled ? <span title={reason}>{text}</span> : text;
    const list: NonNullable<MenuProps['items']> = [
      {
        key: 'run',
        icon: <AppIcon icon={Play} size={14} />,
        label: labelNode(t.actionRun, !writable),
        disabled: !writable,
        onClick: () => runScenario(item),
      },
      {
        key: 'edit',
        icon: <AppIcon icon={Pencil} size={14} />,
        label: t.actionEdit,
        onClick: () => openEdit(strOf(item.id)),
      },
    ];
    if (tc) {
      list.push({
        key: 'unlink',
        icon: <AppIcon icon={Unlink} size={14} />,
        label: labelNode(t.unlinkAction, !writable),
        disabled: !writable,
        onClick: () => void unlinkRow(item),
      });
    }
    list.push({
      key: 'delete',
      icon: <AppIcon icon={Trash2} size={14} />,
      label: labelNode(t.actionDelete, !writable),
      danger: true,
      disabled: !writable,
      onClick: () => void deleteRow(item),
    });
    return list;
  };

  const columns: TableProps<ScenarioRow>['columns'] = [
    {
      title: t.colCode,
      dataIndex: 'code',
      width: 144,
      ...serverSorter('code', sort),
      render: (_: unknown, item) => {
        const versionId = strOf(item.versionId);
        const versionName = versionId
          ? (host.versions || []).find((v) => v && v.id === versionId)?.name || ''
          : '';
        return (
          <div className="at-column">
            <div className="at-title-code">{strOf(item.code)}</div>
            {versionId && computeScope() === 'all' && versionName ? (
              <div className="at-ver" title={versionName}>
                {versionName}
              </div>
            ) : null}
          </div>
        );
      },
    },
    {
      title: t.colName,
      dataIndex: 'name',
      ellipsis: true,
      ...serverSorter('name', sort),
      render: (_: unknown, item) => {
        const tc = testCaseOf(item);
        const code = tc ? strOf(tc.code) : '';
        return (
          <span className={caseRefClass(tc, 'at-row at-cell-title-row')}>
            {code ? <span className="at-code">{code}</span> : null}
            <span className="at-cell-title at-ellipsis" title={strOf(item.name)}>
              {strOf(item.name)}
            </span>
            {Number(item.datasetRowCount) > 0 ? (
              <span className="at-tag">{t.datasetBadge(num(item.datasetRowCount))}</span>
            ) : null}
            <CaseChangeMark change={caseChangeOf(tc)} noun={t.nounScenario} />
          </span>
        );
      },
    },
    {
      title: t.colSteps,
      dataIndex: 'stepCount',
      width: 100,
      align: 'left',
      ...serverSorter('stepCount', sort),
      render: (value: unknown) => <span className="at-num">{num(value)}</span>,
    },
    {
      title: t.colDescription,
      dataIndex: 'description',
      ellipsis: true,
      ...serverSorter('description', sort),
      render: (value: unknown) => (
        <span className="at-ellipsis" title={strOf(value)}>
          {strOf(value) || '—'}
        </span>
      ),
    },
    {
      title: t.colUpdated,
      dataIndex: 'updatedAt',
      width: 156,
      responsive: ['lg'],
      ...serverSorter('updatedAt', sort),
      render: (value: unknown) => <span>{formatTime(value)}</span>,
    },
    {
      title: t.colActions,
      key: 'actions',
      width: 320,
      align: 'center',
      render: (_: unknown, item) => {
        const items = moreItems(item);
        const visibleItems = items.length > 3 ? items.slice(0, 3) : items;
        const overflowItems = items.length > 3 ? items.slice(3) : [];
        return (
          <span className="at-row" onClick={(event) => event.stopPropagation()}>
            {visibleItems.map((action) => renderInlineMenuAction(action))}
            {overflowItems.length > 0 ? (
            <Dropdown
              trigger={['click']}
              placement="bottomRight"
              // 动作回调统一收口在菜单项 onClick（WHTEST-2361）；menu 级只拦冒泡，
              // 否则 antd 会项级 + menu 级双触发，把「执行」跑两次。
              menu={{
                items: overflowItems,
                onClick: ({ domEvent }) => {
                  domEvent.stopPropagation();
                },
              }}
            >
              <Button
                variant="text"
                color="default"
                aria-label={`${t.colActions}: ${strOf(item.name)}`}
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

  const showTable = loaded && items.length > 0;
  const stateNode = error && !items.length ? (
    <EmptyData variant="plain" module="default" title={t.loadFailed} description={resolveError(error)}>
      <Button icon={<AppIcon icon={RefreshCcw} size={14} />} onClick={() => void loadRef.current()}>
        {t.retry}
      </Button>
    </EmptyData>
  ) : keyword && !items.length ? (
    <EmptyData variant="plain" module="default" title={t.emptyFiltered} description={t.emptyFilteredDesc}>
      <Button onClick={() => setKwInput('')}>{t.clearFilters}</Button>
    </EmptyData>
  ) : loaded && !items.length ? (
    <EmptyData variant="plain" module="default" title={t.emptyScenarios} description={t.emptyScenariosDesc}>
      <Button
        type="primary"
        icon={<AppIcon icon={Plus} size={14} />}
        disabled={!writable}
        onClick={openCreate}
      >
        {t.newScenario}
      </Button>
      {canOpenClone() ? (
        <Button icon={<AppIcon icon={Copy} size={14} />} onClick={openClone}>
          {t.cloneFromVersion}
        </Button>
      ) : null}
    </EmptyData>
  ) : null;

  return (
    <section className="at-panel">
      {confirmDialog}
      <div className="at-toolbar">
        <div className="at-toolbar-left">
          {/* <span className="at-toolbar-title">
            {t.tabScenarios}
            <span className="at-count">{num(total)}</span>
          </span> */}
          <AppSearch
            width={280}
            value={kwInput}
            placeholder={t.searchScenarios}
            aria-label={t.searchScenarios}
            onChange={(e) => setKwInput(e.target.value)}
            shortcut={loading ? <Spin size="small" /> : undefined}
          />
        </div>
        <div className="at-toolbar-right">
          <Button
            danger
            icon={<AppIcon icon={Trash2} size={14} />}
            disabled={!writable || selectedKeys.length === 0}
            loading={batchDeleting}
            onClick={() => void batchDeleteRows()}
          >
            {t.actionDeleteSelected(selectedKeys.length)}
          </Button>
          <Button
            icon={<AppIcon icon={Sparkles} size={14} />}
            disabled={!writable}
            onClick={() => setAiOpen(true)}
          >
            {t.aiGenerate}
          </Button>
          <Button
            type="primary"
            icon={<AppIcon icon={Plus} size={14} />}
            disabled={!writable}
            onClick={openCreate}
          >
            {t.newScenario}
          </Button>
        </div>
      </div>
      <div className="at-table-wrap">
        {showTable ? (
          <AppTable<ScenarioRow>
            rowKey={(item) => strOf(item.id)}
            columns={columns}
            dataSource={items}
            pagination={false}
            loading={loading}
            rowSelection={rowSelection}
            onChange={(_pagination, _filters, sorter, extra) => {
              if (extra.action !== 'sort') return;
              const next = tableSortFromChange(sorter);
              if (next.key === sortRef.current.key && next.dir === sortRef.current.dir) return;
              sortRef.current = next;
              pageRef.current = 1;
              setSort(next);
              setPage(1);
            }}
            onRow={(item) => ({
              className: 'is-clickable',
              onClick: (e) => {
                const target = e.target as HTMLElement | null;
                if (target?.closest('button, a, input, label, .ant-dropdown')) return;
                openEdit(strOf(item.id));
              },
            })}
          />
        ) : stateNode ? (
          <div className="at-state">{stateNode}</div>
        ) : loading ? (
          <div className="at-state">
            <div className="at-inline-loading" role="status">
              <Spin />
              <span>{t.loading}</span>
            </div>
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
              if (size !== pageSizeRef.current) applyPageSize(size);
              else goPage(next);
            }}
          />
        </footer>
      ) : null}
      <AiDialog
        open={aiOpen}
        mode="cases"
        onClose={() => setAiOpen(false)}
        onDone={() => {
          afterWrite('scenarios');
          void loadRef.current();
        }}
        onNavigate={(target) => onSwitchTab?.(target)}
        onHandoffFailed={() => setAiOpen(true)}
      />
    </section>
  );
}
