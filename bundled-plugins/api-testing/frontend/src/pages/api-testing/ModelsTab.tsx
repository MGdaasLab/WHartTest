/**
 * 数据模型页签：数据模型来自导入（OpenAPI definitions / components.schemas）。
 * 列表用 AppTable 浏览、编辑（ModelDialog）与删除；点行打开 AppDrawer 详情查看字段表。
 */
import React, { useCallback, useEffect, useRef, useState } from 'react';
import { App as AntdApp, Button, Spin } from 'antd';
import type { TableProps } from 'antd';
import { Database, RefreshCcw, X } from 'lucide-react';
import { AppDrawer } from '../../components/drawer';
import { AppIcon } from '../../components/icon/AppIcon';
import { AppSearch } from '../../components/search';
import {
  AppTable,
  DEFAULT_TABLE_SORT,
  numberSorter,
  serverSorter,
  sortParams,
  tableSortFromChange,
  textSorter,
  timestampSorter,
  type TableSortState,
} from '../../components/table';
import { AppPagination, DEFAULT_PAGE_SIZE } from '../../components/pagination';
import { EmptyData } from '../../components/empty';
import { useConfirmAction } from '../../components/ConfirmDialog';
import { useHost } from '../../hooks/useHost';
import { usePluginModalMask } from '../../hooks/usePluginModalMask';
import { ModelDialog } from './components/ModelDialog';
import { getCopy } from '../../i18n';
import { canWriteLibrary, computeScope, currentVersionParams, read, resolveError, write } from '../../api';
import { SEARCH_DEBOUNCE_MS } from '../../constants';
import { formatTime, num } from '../../utils/format';
import { strText } from './components/apiTreeModel';
import type { TabProps } from './ApiTestingPage';

interface ModelField {
  name?: unknown;
  type?: unknown;
  required?: unknown;
  description?: unknown;
  [key: string]: unknown;
}

interface ModelRow {
  id: string;
  name?: unknown;
  description?: unknown;
  fields?: unknown;
  fieldCount?: unknown;
  versionId?: unknown;
  updatedAt?: unknown;
  [key: string]: unknown;
}

function fieldsOf(row: ModelRow): ModelField[] {
  return (Array.isArray(row.fields) ? row.fields : []).filter(
    (field): field is ModelField => Boolean(field) && typeof field === 'object',
  );
}

function fieldCountOf(row: ModelRow): number {
  return Array.isArray(row.fields) ? row.fields.length : Number(row.fieldCount) || 0;
}

export function ModelsTab({ active, revision, scopeKey, afterWrite }: TabProps) {
  const host = useHost();
  const t = getCopy(host.lang);
  const { message } = AntdApp.useApp();
  const { dialog: confirmDialog, ask: confirmAsk } = useConfirmAction();

  const [items, setItems] = useState<ModelRow[]>([]);
  const [total, setTotal] = useState(0);
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState(DEFAULT_PAGE_SIZE);
  const [sort, setSort] = useState<TableSortState>(DEFAULT_TABLE_SORT);
  const [kwInput, setKwInput] = useState('');
  const [kw, setKw] = useState('');
  const [loading, setLoading] = useState(false);
  const [loaded, setLoaded] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const [detail, setDetail] = useState<{ row: ModelRow; loading: boolean } | null>(null);
  const [deletingId, setDeletingId] = useState('');
  const [editingId, setEditingId] = useState('');

  usePluginModalMask(detail !== null);

  const seqRef = useRef(0);
  const writable = canWriteLibrary();
  const allVersions = computeScope() === 'all';
  const versionNameOf = (row: ModelRow): string => {
    const vid = strText(row.versionId);
    if (!vid || !allVersions) return '';
    return (host.versions || []).find((v) => v && v.id === vid)?.name || '';
  };

  useEffect(() => {
    const timer = window.setTimeout(() => {
      const next = kwInput.trim();
      setKw((cur) => {
        if (next === cur) return cur;
        setPage(1);
        return next;
      });
    }, SEARCH_DEBOUNCE_MS);
    return () => window.clearTimeout(timer);
  }, [kwInput]);

  const load = useCallback(async () => {
    const seq = ++seqRef.current;
    setLoading(true);
    setError(null);
    try {
      const res = (await read('models/list', {
        page,
        pageSize,
        ...sortParams(sort),
        ...currentVersionParams(),
        ...(kw ? { keyword: kw } : {}),
      })) as { items?: unknown; total?: unknown } | null;
      if (seq !== seqRef.current) return;
      const rows = (Array.isArray(res?.items) ? res.items : []).filter(
        (row): row is ModelRow => Boolean(row) && typeof row === 'object' && strText((row as ModelRow).id) !== '',
      );
      setItems(rows);
      setTotal(Number(res?.total) || rows.length);
      setLoaded(true);
    } catch (err) {
      if (seq !== seqRef.current) return;
      setError(err);
      setLoaded(true);
    } finally {
      if (seq === seqRef.current) setLoading(false);
    }
  }, [kw, page, pageSize, sort]);

  useEffect(() => {
    if (!active) return;
    void load();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [active, revision, scopeKey, kw, page, pageSize, sort]);

  const openDetail = useCallback(
    async (row: ModelRow) => {
      setDetail({ row, loading: true });
      try {
        const res = (await read('models/get', { id: row.id })) as { item?: unknown } | null;
        const item = res && typeof res.item === 'object' && res.item !== null ? (res.item as ModelRow) : row;
        setDetail({ row: item, loading: false });
      } catch (err) {
        const msg = resolveError(err);
        if (msg) message.error(msg);
        setDetail(null);
      }
    },
    [message],
  );

  const removeModel = useCallback(
    async (row: ModelRow) => {
      const name = strText(row.name);
      const ok = await confirmAsk({
        title: t.modelDeleteTitle,
        message: t.modelDeleteMsg(name),
        confirmLabel: t.actionDelete,
        cancelLabel: t.cancel,
        tone: 'danger',
      });
      if (!ok) return;
      setDeletingId(row.id);
      try {
        await write('models/delete', { id: row.id });
        message.success(t.deleted);
        setDetail((cur) => (cur?.row.id === row.id ? null : cur));
        afterWrite('models');
        if (items.length === 1 && page > 1) setPage((cur) => Math.max(1, cur - 1));
        else void load();
      } catch (err) {
        const msg = resolveError(err);
        if (msg) message.error(msg);
      } finally {
        setDeletingId('');
      }
    },
    [afterWrite, confirmAsk, items.length, load, message, page, t],
  );

  const totalPages = Math.max(1, Math.ceil(total / pageSize));
  const reason = writable ? undefined : t.versionRequired;

  const onModelSaved = useCallback(
    (item: Record<string, unknown> | null) => {
      afterWrite('models');
      void load();
      // 详情抽屉开着的就是这条模型：用返回行就地刷新（字段表已带在 item 里）。
      const updated = item as ModelRow | null;
      if (updated && detail?.row.id === updated.id) setDetail({ row: updated, loading: false });
    },
    [afterWrite, detail?.row.id, load],
  );

  const columns: TableProps<ModelRow>['columns'] = [
    {
      title: t.colName,
      dataIndex: 'name',
      ellipsis: true,
      ...serverSorter('name', sort),
      render: (_: unknown, row) => (
        <div className="at-column">
          <div className="at-cell-title at-ellipsis" title={strText(row.name)}>
            {strText(row.name)}
          </div>
          {allVersions && versionNameOf(row) ? (
            <div className="at-ver" title={versionNameOf(row)}>
              {versionNameOf(row)}
            </div>
          ) : null}
        </div>
      ),
    },
    {
      title: t.colFieldCount,
      width: 116,
      align: 'left',
      ...serverSorter('fieldCount', sort),
      render: (_: unknown, row) => <span className="at-num">{fieldCountOf(row)}</span>,
    },
    {
      title: t.colDescription,
      dataIndex: 'description',
      ellipsis: true,
      ...serverSorter('description', sort),
      render: (value: unknown) => (
        <span className="at-ellipsis" title={strText(value)}>
          {strText(value)}
        </span>
      ),
    },
    {
      title: t.colUpdated,
      dataIndex: 'updatedAt',
      width: 176,
      responsive: ['lg'],
      ...serverSorter('updatedAt', sort),
      render: (value: unknown) => <span>{formatTime(value)}</span>,
    },
    {
      title: t.colActions,
      key: 'actions',
      width: 140,
      align: 'center',
      render: (_: unknown, row) => (
        <span className="at-row">
          <Button
            variant="text"
            color="default"
            title={reason || t.modelEditTitle}
            aria-label={`${t.modelEditTitle}: ${strText(row.name)}`}
            disabled={!writable}
            onClick={(e) => {
              e.stopPropagation();
              setEditingId(row.id);
            }}
          >
            {t.actionEdit}
          </Button>
          <Button
            variant="text"
            color="danger"
            title={reason || t.modelDeleteTitle}
            aria-label={`${t.modelDeleteTitle}: ${strText(row.name)}`}
            disabled={!writable || deletingId === row.id}
            onClick={(e) => {
              e.stopPropagation();
              void removeModel(row);
            }}
          >
            {t.actionDelete}
          </Button>
        </span>
      ),
    },
  ];

  const fieldColumns: TableProps<ModelField>['columns'] = [
    {
      title: t.colField,
      dataIndex: 'name',
      sorter: textSorter<ModelField>((row) => row.name),
      render: (value: unknown) => <span className="at-mono">{strText(value)}</span>,
    },
    {
      title: t.colType,
      dataIndex: 'type',
      width: 140,
      sorter: textSorter<ModelField>((row) => row.type),
      render: (value: unknown) => <span>{strText(value)}</span>,
    },
    {
      title: t.colRequired,
      dataIndex: 'required',
      width: 80,
      sorter: numberSorter<ModelField>((row) => (row.required ? 1 : 0)),
      render: (value: unknown) => (value ? t.colRequired : ''),
    },
    {
      title: t.colDescription,
      dataIndex: 'description',
      sorter: textSorter<ModelField>((row) => row.description),
      render: (value: unknown) => <span >{strText(value)}</span>,
    },
  ];

  const detailFields = detail ? fieldsOf(detail.row) : [];
  const showTable = loaded && items.length > 0;

  const stateNode = error && !items.length ? (
    <EmptyData variant="plain" module="default" title={t.loadFailed} description={resolveError(error)}>
      <Button icon={<AppIcon icon={RefreshCcw} size={14} />} onClick={() => void load()}>
        {t.retry}
      </Button>
    </EmptyData>
  ) : loaded && !items.length ? (
    <EmptyData
      variant="plain"
      module="default"
      title={kw ? t.emptyFiltered : t.emptyModels}
      description={kw ? t.emptyFilteredDesc : t.emptyModelsDesc}
    >
      {kw ? (
        <Button
          icon={<AppIcon icon={X} size={14} />}
          onClick={() => {
            setKwInput('');
            setKw('');
            setPage(1);
          }}
        >
          {t.clearFilters}
        </Button>
      ) : null}
    </EmptyData>
  ) : null;

  return (
    <div className="at-panel">
      {confirmDialog}
      <div className="at-toolbar">
        <div className="at-toolbar-left">
          {/* <span className="at-toolbar-title">
            {t.tabModels}
            <span className="at-count">{num(total)}</span>
          </span> */}
          <AppSearch
            width={280}
            value={kwInput}
            placeholder={t.searchModelsPlaceholder}
            aria-label={t.searchModelsPlaceholder}
            onChange={(e) => setKwInput(e.target.value)}
            shortcut={loading ? <Spin size="small" /> : undefined}
          />
        </div>
      </div>
      <div className="at-table-wrap">
        {showTable ? (
          <AppTable<ModelRow>
            rowKey="id"
            columns={columns}
            dataSource={items}
            pagination={false}
            loading={loading}
            onChange={(_pagination, _filters, sorter, extra) => {
              if (extra.action !== 'sort') return;
              const next = tableSortFromChange(sorter);
              if (next.key === sort.key && next.dir === sort.dir) return;
              setSort(next);
              setPage(1);
            }}
            onRow={(row) => ({
              className: 'is-clickable',
              onClick: (e) => {
                const target = e.target as HTMLElement | null;
                if (target?.closest('button, a, input, label')) return;
                void openDetail(row);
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
        ) : (
          <div className="at-state">
            <EmptyData variant="plain" module="default" title={t.emptyModels} description={t.emptyModelsDesc} />
          </div>
        )}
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
              setPage(Math.min(totalPages, Math.max(1, next)));
            }}
          />
        </footer>
      ) : null}
      <AppDrawer
        rootClassName="at-model-drawer"
        open={detail !== null}
        onClose={() => setDetail(null)}
        title={strText(detail?.row.name) || t.tabModels}
        size={560}
        destroyOnHidden
        footer={
          <div className="at-dlg-foot">
            <Button onClick={() => setDetail(null)}>{t.close}</Button>
          </div>
        }
      >
        <div className="at-stack at-model-detail">
          {detail?.row.description ? <p className="at-model-desc">{strText(detail.row.description)}</p> : null}
          {detail?.loading ? (
            <div className="at-inline-loading" role="status">
              <Spin />
              <span>{t.loading}</span>
            </div>
          ) : detailFields.length ? (
            <div className="at-table-wrap--inner">
              <AppTable<ModelField>
                rowKey={(field, index) => `${strText(field.name)}-${index}`}
                columns={fieldColumns}
                dataSource={detailFields}
                pagination={false}
                scroll={{ x: 'max-content' }}
              />
            </div>
          ) : (
            <EmptyData variant="plain" module="database" title={t.emptyModelFields} description="" />
          )}
        </div>
      </AppDrawer>
      <ModelDialog
        open={editingId !== ''}
        modelId={editingId}
        onClose={() => setEditingId('')}
        onSaved={onModelSaved}
      />
    </div>
  );
}
