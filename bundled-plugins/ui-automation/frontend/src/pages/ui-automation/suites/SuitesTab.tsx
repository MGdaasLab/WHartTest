/*
 * 测试套件列表页签（对齐旧 ui/suites.js）：
 * - suites/list 分页（每页 20、删除末页最后一条回退页码、分页条常显）；
 * - 壳传 keyword（变化重置页码并重载）、空态（过滤态清空筛选 / 非过滤态新建套件）；
 * - 表格列：编号 / 名称（纯文本展示）/ 用例数 / 失败策略标签 / 更新时间 / 操作；
 * - 行操作：运行（openStartRunDialog）、脚本（openScriptPreview）、编辑、删除（确认框）；
 *   只读或未选版本时（host.canWrite=false）写操作禁用。
 */
import { useCallback, useEffect, useRef, useState } from 'react';
import { App as AntdApp, Button, Dropdown, Tag, Typography } from 'antd';
import type { MenuProps, TableColumnsType, TableProps } from 'antd';
import { Code, Ellipsis, Pencil, Play, Plus, Trash2 } from 'lucide-react';
import { errorMessage, projectRead, read, write } from '../../../api';
import type { SuitesTabProps } from '../../../app/contracts';
import { useUiApp } from '../../../app/context';
import { AppIcon, AppPagination, AppSearch, AppTable, ConfirmDialog, EmptyData } from '../../../components';
import { sorterChange, TABLE_SORT_DIRECTIONS, tableSortOrder, type TableSortDir } from '../../../components/table';
import { DEFAULT_PAGE_SIZE } from '../../../constants';
import type { Suite, SuiteListResponse } from '../../../types';
import { formatTime, num } from '../../../utils';
import { SuiteEditorModal } from './SuiteEditorModal';
import './suites.css';

/** 表头列 key / dataIndex → 服务端排序白名单 key（排序在分页前完成，跨页一致）。 */
const COLUMN_SORT_KEYS: Record<string, string> = {
  code: 'code',
  name: 'name',
  caseCount: 'caseCount',
  stopOnFail: 'stopOnFail',
  updatedAt: 'updatedAt',
};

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

export function SuitesTab({ keyword, search }: SuitesTabProps) {
  const app = useUiApp();
  const host = app.host;
  const copy = host.t;
  const { message } = AntdApp.useApp();

  const [items, setItems] = useState<Suite[]>([]);
  const [total, setTotal] = useState(0);
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState(DEFAULT_PAGE_SIZE);
  const [sortBy, setSortBy] = useState('');
  const [sortDir, setSortDir] = useState<TableSortDir>('asc');
  const [loaded, setLoaded] = useState(false);
  const [editorOpen, setEditorOpen] = useState(false);
  const [editing, setEditing] = useState<Suite | null>(null);
  const [deleteTarget, setDeleteTarget] = useState<Suite | null>(null);

  const seq = useRef(0);
  const pageSizeRef = useRef(DEFAULT_PAGE_SIZE);
  const sortRef = useRef<{ sortBy: string; sortDir: TableSortDir }>({
    sortBy: '',
    sortDir: 'asc',
  });
  const canWrite = host.canWrite;

  const load = useCallback(async (nextPage: number, kw: string, depth = 0) => {
    const my = ++seq.current;
    try {
      const res = await read<SuiteListResponse>('suites/list', {
        keyword: kw,
        page: nextPage,
        pageSize: pageSizeRef.current,
        ...(sortRef.current.sortBy
          ? { sortBy: sortRef.current.sortBy, sortDir: sortRef.current.sortDir }
          : {}),
      });
      if (my !== seq.current) return;
      const nextItems = Array.isArray(res?.items) ? res.items : [];
      const nextTotal = Number(res?.total ?? 0) || 0;
      // 删除末页最后一条后当前页为空：按最新 total 重算页码并重取（旧 suites.js 同口径）。
      if (nextPage > 1 && nextItems.length === 0 && depth < 4) {
        const fallbackPage = Math.max(1, Math.ceil(nextTotal / pageSizeRef.current) || 1);
        if (fallbackPage !== nextPage) {
          setPage(fallbackPage);
          await load(fallbackPage, kw, depth + 1);
          return;
        }
      }
      setItems(nextItems);
      setTotal(nextTotal);
      setLoaded(true);
    } catch (err) {
      if (my === seq.current) {
        setLoaded(true);
        message.error(errorMessage(err, host.lang));
      }
    }
  }, [message, host.lang]);

  const trimmedKeyword = keyword.trim();
  // 初次挂载与关键词变化（壳已防抖）：回第一页并重新加载。
  useEffect(() => {
    setPage(1);
    void load(1, trimmedKeyword);
    // eslint-disable-next-line react-hooks/exhaustive-deps -- keyword 是唯一外部驱动
  }, [trimmedKeyword]);

  const reload = useCallback(() => load(page, trimmedKeyword), [load, page, trimmedKeyword]);

  const afterChange = useCallback(async () => {
    await Promise.all([reload(), app.afterWrite('status')]);
  }, [reload, app]);

  const onPageChange = (next: number) => {
    setPage(next);
    void load(next, trimmedKeyword);
  };

  const onPageSizeChange = (next: number) => {
    pageSizeRef.current = next;
    setPageSize(next);
    setPage(1);
    void load(1, trimmedKeyword);
  };

  const onSortChange = (nextSortBy: string, nextSortDir: TableSortDir) => {
    if (sortRef.current.sortBy === nextSortBy && sortRef.current.sortDir === nextSortDir) return;
    sortRef.current = { sortBy: nextSortBy, sortDir: nextSortDir };
    setSortBy(nextSortBy);
    setSortDir(nextSortDir);
    setPage(1);
    void load(1, trimmedKeyword);
  };

  // 清空筛选只复位本页签自己的状态：套件页签没有本地过滤条件，搜索词由壳输入框持有，
  // 这里按旧 data-s-reset 的口径回第一页重取。
  const resetFilters = () => {
    setPage(1);
    void load(1, trimmedKeyword);
  };

  const openCreate = () => {
    setEditing(null);
    setEditorOpen(true);
  };

  const openEdit = async (id: string) => {
    try {
      const res = await projectRead<{ item?: Suite }>('suites/get', { id });
      setEditing(res && res.item ? res.item : null);
      setEditorOpen(true);
    } catch (err) {
      message.error(errorMessage(err, host.lang));
    }
  };

  const confirmDelete = (suite: Suite) => {
    setDeleteTarget(suite);
  };

  const deleteSelectedSuite = async () => {
    if (!deleteTarget) return;
    try {
      await write('suites/delete', { id: deleteTarget.id });
      message.success(copy.deleted);
      await afterChange();
    } catch (err) {
      message.error(errorMessage(err, host.lang));
    }
  };

  const filtered = Boolean(trimmedKeyword);

  const columnSort = (key: string) => ({
    sorter: true as const,
    sortOrder: tableSortOrder(key, sortBy, sortDir),
    sortDirections: TABLE_SORT_DIRECTIONS,
  });

  const columns: TableColumnsType<Suite> = [
    {
      title: copy.colCode,
      dataIndex: 'code',
      width: 128,
      ...columnSort('code'),
      render: (code: string) => <Typography.Text code>{code}</Typography.Text>,
    },
    {
      title: copy.colName,
      dataIndex: 'name',
      ellipsis: true,
      ...columnSort('name'),
      render: (name: string, suite: Suite) => (
        <span className="ua-suites-name-link">
          {name}
        </span>
      ),
    },
    {
      title: copy.colCaseCount,
      dataIndex: 'caseCount',
      width: 124,
      ...columnSort('caseCount'),
      render: (value: unknown, suite: Suite) => num(value !== undefined && value !== null ? value : (suite.caseIds || []).length),
    },
    {
      title: copy.colStopOnFail,
      dataIndex: 'stopOnFail',
      width: 128,
      ...columnSort('stopOnFail'),
      render: (on: boolean) => (
        <Tag
          color={on ? 'warning' : 'default'}
          className={`status no-circle ${on ? 'status--warning' : 'status--default'}`}
        >
          {on ? copy.stopOnFailYes : copy.stopOnFailNo}
        </Tag>
      ),
    },
    {
      title: copy.colUpdated,
      dataIndex: 'updatedAt',
      width: 150,
      ...columnSort('updatedAt'),
      render: (value: string) => formatTime(value),
    },
    {
      title: copy.colActions,
      key: 'actions',
      width: 300,
      align: 'center',
      render: (_: unknown, suite: Suite) => {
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
            key: 'delete',
            icon: <AppIcon icon={Trash2} size={14} />,
            label: copy.delete,
            danger: true,
            disabled: !canWrite,
          },
        ];
        const handleClick = ({ key }: { key: string }) => {
          if (key === 'run') app.openStartRunDialog({ suiteIds: [suite.id] });
          if (key === 'script') app.openScriptPreview({ suiteId: suite.id });
          if (key === 'edit') void openEdit(suite.id);
          if (key === 'delete') confirmDelete(suite);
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

  const handleTableChange: TableProps<Suite>['onChange'] = (_pagination, _filters, sorter) => {
    const next = sorterChange(sorter, COLUMN_SORT_KEYS);
    if (next) onSortChange(next.sortBy, next.sortDir);
  };

  const emptyMarkup = loaded && !items.length ? (
    filtered ? (
      <EmptyData title={copy.emptyFiltered} description={null} variant="plain">
        <Button onClick={resetFilters}>{copy.clearFilters}</Button>
      </EmptyData>
    ) : (
      <EmptyData title={copy.emptySuites} description={copy.emptySuitesDesc}>
        <Button type="primary" disabled={!canWrite} onClick={openCreate}>
          <AppIcon icon={Plus} size={14} />
          <span>{copy.newSuite}</span>
        </Button>
      </EmptyData>
    )
  ) : null;

  return (
    <section className="ua-panel-content" aria-label={copy.tabSuites}>
      <div className="ua-suites-toolbar">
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
        <Button type="primary" disabled={!canWrite} onClick={openCreate}>
          <AppIcon icon={Plus} size={14} />
          <span>{copy.newSuite}</span>
        </Button>
      </div>

      <div className="ua-panel-tablewrap">
        {emptyMarkup ? emptyMarkup : (
          <AppTable<Suite>
            rowKey="id"
            columns={columns}
            dataSource={items}
            loading={!loaded}
            pagination={false}
            onChange={handleTableChange}
          />
        )}
      </div>

      {/* 分页条常显（对齐旧 renderPager 常显口径） */}
      <AppPagination
        className="ua-pagination"
        current={page}
        pageSize={pageSize}
        total={total}
        showSizeChanger
        onChange={(next, nextPageSize) => {
          const size = Number(nextPageSize) || DEFAULT_PAGE_SIZE;
          if (size !== pageSizeRef.current) onPageSizeChange(size);
          else onPageChange(next);
        }}
        showTotal={(n) => copy.totalRows(String(n))}
      />

      {editorOpen ? (
        <SuiteEditorModal
          suite={editing}
          onClose={() => setEditorOpen(false)}
          onSaved={() => {
            // 弹窗保存成功只回调 onSaved、不调 onClose：关窗由父级负责，否则保存后弹窗留着（WHTEST-2534）。
            setEditorOpen(false);
            void afterChange();
          }}
        />
      ) : null}
      <ConfirmDialog
        open={deleteTarget !== null}
        title={copy.confirmDeleteTitle}
        message={deleteTarget ? copy.confirmDeleteSuite(deleteTarget.name) : undefined}
        confirmLabel={copy.delete}
        cancelLabel={copy.cancel}
        onConfirm={deleteSelectedSuite}
        onClose={() => setDeleteTarget(null)}
      />
    </section>
  );
}
