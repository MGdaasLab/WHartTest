/** 发送记录页签：全部通道的投递记录（筛选、分页、手动重发、导出 CSV）。 */
import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { TablePagination, ToastHost, useComposition, useTheme, useToasts } from '../../host';
import { EmptyData } from '../../components/empty';
import {
  NOTIFICATION_PAGE_SIZE,
  bilingual,
  describeNotificationError,
  formatNotificationTs,
  notificationsApi,
  useNotificationMeta,
  type DeliverySortDir,
  type DeliverySortKey,
  type DeliveryPage,
  type NotificationChannel,
} from './Notifications.api';
import { channelDisplayName, ntfCopy } from './Notifications.copy';
import {
  EmptyState,
  ErrorNotice,
  Notice,
  useElementWidth,
} from './Notifications.ui';
import { Button, Input, Select, Tag, type TableProps } from 'antd';
import {
  AppTable as Table,
  sortDirFromTableOrder,
  tableSortOrder,
} from "../../components/table";
import { Download, RefreshCcw, Search } from 'lucide-react';


const EMPTY_PAGE: DeliveryPage = { items: [], total: 0, page: 1, pageSize: NOTIFICATION_PAGE_SIZE };

/**
 * 表格按内容区宽度选择形态：
 * - 宽（≥ 900px）：8 列全显示；
 * - 中（700–899px）：隐藏「接收方」「重试」；
 * - 窄（< 700px）：再隐藏「通道」。
 */
const WIDE_PANEL_WIDTH = 900;
const COMPACT_PANEL_WIDTH = 700;
const WIDE_TABLE_MIN_WIDTH = 888;
const MEDIUM_TABLE_MIN_WIDTH = 740;
const COMPACT_TABLE_MIN_WIDTH = 620;
const SORT_DIRECTIONS: Array<'ascend' | 'descend'> = ['ascend', 'descend'];
const COLUMN_SORT_KEYS: Partial<Record<string, DeliverySortKey>> = {
  time: 'createdAt',
  channel: 'channelName',
  event: 'event',
  target: 'target',
  status: 'status',
  attempts: 'attemptCount',
  error: 'lastError',
};
/** 有进行中的投递时每 5 秒刷新一次，让「发送中 / 重试中」自动变成终态。 */
const PROGRESS_POLL_MS = 5000;

function statusClass(status: NotificationDeliveryStatus): string {
  if (status === 'sent') return 'status status--success';
  if (status === 'failed') return 'status status--danger';
  return 'status status--warning';
}

type NotificationDeliveryStatus = 'sent' | 'failed' | 'sending' | 'retrying';

export function DeliveriesTab({
  presetChannel,
  onPresetConsumed,
}: {
  /** 从通道卡片的「日志」跳转过来时带入的通道筛选。 */
  presetChannel: string | null;
  onPresetConsumed: () => void;
}) {
  const { language, dateFormat } = useTheme();
  const { can } = useComposition();
  // 导出与手动重发按 notification.edit 显隐：只读角色（notification.view）不渲染这两个入口。
  const canEdit = can('notification.edit');
  const copy = ntfCopy(language);
  const t = copy.log;
  const meta = useNotificationMeta(language);
  const [channels, setChannels] = useState<NotificationChannel[]>([]);
  const [keywordInput, setKeywordInput] = useState('');
  const [filters, setFilters] = useState({ keyword: '', channel: '', status: '' });
  const [pageIndex, setPageIndex] = useState(1);
  const [pageSize, setPageSize] = useState(NOTIFICATION_PAGE_SIZE);
  const [sortBy, setSortBy] = useState<DeliverySortKey>('createdAt');
  const [sortDir, setSortDir] = useState<DeliverySortDir>('desc');
  const [data, setData] = useState<DeliveryPage>(EMPTY_PAGE);
  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);
  const [exporting, setExporting] = useState(false);
  const [rawError, setRawError] = useState<unknown>(null);
  const [tick, setTick] = useState(0);
  const [retryingId, setRetryingId] = useState<string | null>(null);
  const { items: toasts, push: toast, dismiss: dismissToast } = useToasts();
  const panelRef = useRef<HTMLDivElement>(null);
  const panelWidth = useElementWidth(panelRef);
  const loadedRef = useRef(false);
  const appliedKeywordRef = useRef('');
  const shownPageRef = useRef(1);
  const shownPageSizeRef = useRef(NOTIFICATION_PAGE_SIZE);

  const reload = useCallback(() => setTick((value) => value + 1), []);

  useEffect(() => {
    let alive = true;
    notificationsApi
      .channels()
      .then((result) => {
        if (alive) setChannels(result.items);
      })
      .catch(() => {
        /* 通道清单只用于筛选下拉：加载失败时下拉只剩「全部通道」，不影响记录本身 */
      });
    return () => {
      alive = false;
    };
  }, []);

  // 关键词防抖：只有关键词真的变了才回到第 1 页。
  useEffect(() => {
    const timer = window.setTimeout(() => {
      if (appliedKeywordRef.current === keywordInput) return;
      appliedKeywordRef.current = keywordInput;
      setFilters((prev) => ({ ...prev, keyword: keywordInput }));
      setPageIndex(1);
    }, 260);
    return () => window.clearTimeout(timer);
  }, [keywordInput]);

  // 从通道卡片跳转过来：套用该通道筛选。
  useEffect(() => {
    if (presetChannel === null) return;
    setFilters((prev) => ({ ...prev, channel: presetChannel }));
    setPageIndex(1);
    onPresetConsumed();
  }, [presetChannel, onPresetConsumed]);

  const inProgress = useMemo(
    () => (data.summary?.pending ?? 0) > 0 || data.items.some((item) => item.displayStatus === 'sending' || item.displayStatus === 'retrying'),
    [data],
  );

  useEffect(() => {
    if (!inProgress) return undefined;
    const timer = window.setInterval(reload, PROGRESS_POLL_MS);
    return () => window.clearInterval(timer);
  }, [inProgress, reload]);

  useEffect(() => {
    let alive = true;
    // 被新请求取代的旧请求直接取消：服务端不必再跑一次已经没人要的查询。
    const controller = new AbortController();
    if (loadedRef.current) setRefreshing(true);
    else setLoading(true);
    setRawError(null);
    notificationsApi
      .deliveries(
        {
          keyword: filters.keyword,
          channel: filters.channel,
          status: filters.status,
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
        const last = Math.max(1, Math.ceil(result.total / (result.pageSize || pageSize)));
        if (!result.degraded && result.items.length === 0 && result.total > 0 && result.page > last) {
          setPageIndex(last);
        }
      })
      .catch((err: unknown) => {
        if (!alive) return;
        setRawError(err);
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
  }, [filters, pageIndex, pageSize, tick, sortBy, sortDir]);

  const setFilter = (patch: Partial<typeof filters>) => {
    setFilters((prev) => ({ ...prev, ...patch }));
    setPageIndex(1);
  };

  const resetFilters = () => {
    appliedKeywordRef.current = '';
    setKeywordInput('');
    setFilters({ keyword: '', channel: '', status: '' });
    setSortBy('createdAt');
    setSortDir('desc');
    setPageIndex(1);
  };

  const changePageSize = (nextPageSize: number) => {
    setPageSize(nextPageSize);
    setPageIndex(1);
  };

  const setSort = (nextSortBy: DeliverySortKey, nextSortDir: DeliverySortDir) => {
    setSortBy(nextSortBy);
    setSortDir(nextSortDir);
    setPageIndex(1);
  };

  const handleTableChange: TableProps<DeliveryPage['items'][number]>['onChange'] = (
    _pagination,
    _filters,
    sorter,
  ) => {
    const entry = Array.isArray(sorter) ? sorter[0] : sorter;
    const order = entry?.order;
    if (!order) {
      setSort(sortBy, sortDir === 'asc' ? 'desc' : 'asc');
      return;
    }
    const field = entry?.columnKey ?? entry?.field ?? entry?.column?.key;
    const nextKey = COLUMN_SORT_KEYS[String(field ?? '')];
    const nextDir = sortDirFromTableOrder(order);
    if (!nextKey || !nextDir) return;
    setSort(nextKey, nextDir);
  };

  const error = useMemo(() => (rawError ? describeNotificationError(rawError, language) : null), [rawError, language]);
  const permissionDenied = error?.status === 403;
  const degraded = Boolean(data.degraded);
  const metaReady = meta.data;
  const eventById = useMemo(
    () => new Map((metaReady?.events.events ?? []).map((event) => [event.key, event])),
    [metaReady],
  );
  const hasFilters = Boolean(filters.keyword || filters.channel || filters.status);

  const hideTarget = panelWidth > 0 && panelWidth < WIDE_PANEL_WIDTH;
  const hideChannel = panelWidth > 0 && panelWidth < COMPACT_PANEL_WIDTH;
  const tableMinWidth = hideChannel
    ? COMPACT_TABLE_MIN_WIDTH
    : hideTarget
      ? MEDIUM_TABLE_MIN_WIDTH
      : WIDE_TABLE_MIN_WIDTH;

  const statusTagColor: Record<NotificationDeliveryStatus, 'success' | 'error' | 'warning'> = {
    sent: 'success',
    failed: 'error',
    sending: 'warning',
    retrying: 'warning',
  };

  // 列裁剪跟随容器宽度（与列裁剪常量同一口径）：中档隐藏「接收方」「重试次数」，窄档再隐藏「通道」。
  const deliveryColumns: NonNullable<TableProps<DeliveryPage['items'][number]>['columns']> = [
    { title: t.columns.time, key: 'time', width: 128, sorter: true, sortOrder: tableSortOrder('createdAt', sortBy, sortDir), sortDirections: SORT_DIRECTIONS, render: (_, item) => (
      <span className="ntf-cell-text">{formatNotificationTs(item.createdAt, dateFormat)}</span>
    ) },
    ...(hideChannel
      ? []
      : [
          {
            title: t.columns.channel,
            key: 'channel',
            width: 110,
            sorter: true,
            sortOrder: tableSortOrder('channelName', sortBy, sortDir),
            sortDirections: SORT_DIRECTIONS,
            render: (_: unknown, item: DeliveryPage['items'][number]) => (
              <Tag color="default" className="status no-circle" title={channelText(item)}>
                {channelText(item)}
              </Tag>
            ),
          },
        ]),
    {
      title: t.columns.event,
      key: 'event',
      sorter: true,
      sortOrder: tableSortOrder('event', sortBy, sortDir),
      sortDirections: SORT_DIRECTIONS,
      render: (_, item) => (
        <div className="ntf-rule-cell">
          <span className="ntf-cell-title" title={eventLabel(item.event)}>
            {eventLabel(item.event)}
          </span>
          {/* 第二行放消息摘要：事件名已经是第一行，标题通常与它相同。 */}
          {item.body ? (
            <span className="ntf-cell-sub" title={item.body}>
              {item.body}
            </span>
          ) : null}
        </div>
      ),
    },
    ...(hideTarget
      ? []
      : [
          {
            title: t.columns.target,
            key: 'target',
            width: 140,
            className: 'ntf-cell-text',
            sorter: true,
            sortOrder: tableSortOrder('target', sortBy, sortDir),
            sortDirections: SORT_DIRECTIONS,
            render: (_: unknown, item: DeliveryPage['items'][number]) => (
              <span className="ntf-cell-text" title={item.target}>
                {item.target || '—'}
              </span>
            ),
          },
        ]),
    {
      title: t.columns.status,
      key: 'status',
      width: 84,
      sorter: true,
      sortOrder: tableSortOrder('status', sortBy, sortDir),
      sortDirections: SORT_DIRECTIONS,
      render: (_, item) => (
        <Tag className={statusClass(item.displayStatus)} color={statusTagColor[item.displayStatus]}>
          {t.status[item.displayStatus] ?? item.displayStatus}
        </Tag>
      ),
    },
    ...(hideTarget
      ? []
      : [
          {
            title: t.columns.attempts,
            key: 'attempts',
            width: 60,
            align: 'right' as const,
            className: 'ntf-col-num',
            sorter: true,
            sortOrder: tableSortOrder('attemptCount', sortBy, sortDir),
            sortDirections: SORT_DIRECTIONS,
            render: (_: unknown, item: DeliveryPage['items'][number]) => {
              const nextAttempt =
                item.displayStatus === 'retrying' && item.nextAttemptAt
                  ? formatNotificationTs(item.nextAttemptAt, dateFormat)
                  : '';
              return (
                <span
                  className="ntf-cell-text"
                  title={nextAttempt ? t.nextAttempt(nextAttempt) : undefined}
                >
                  {item.attemptCount || '—'}
                </span>
              );
            },
          },
        ]),
    {
      title: t.columns.error,
      key: 'error',
      width: 200,
      sorter: true,
      sortOrder: tableSortOrder('lastError', sortBy, sortDir),
      sortDirections: SORT_DIRECTIONS,
      render: (_, item) => (
        <span className="ntf-cell-ellipsis ntf-cell-error" title={item.lastError || undefined}>
          {item.lastError || '—'}
        </span>
      ),
    },
    ...(canEdit
      ? [
          {
            title: t.columns.actions,
            key: 'actions',
            width: 80,
            align: 'center' as const,
            className: 'ntf-col-actions',
            render: (_: unknown, item: DeliveryPage['items'][number]) =>
              item.displayStatus === 'failed' ? (
                <Button
                  htmlType="button"
                  className="btn btn-sm btn-ghost"
                  onClick={() => void retry(item)}
                  disabled={retryingId === item.id}
                  type="text"
                  size="small"
                >
                  {t.retry}
                </Button>
              ) : (
                <span className="ntf-cell-text">—</span>
              ),
          },
        ]
      : []),
  ];

  const skeletonColumns: NonNullable<TableProps<number>['columns']> = deliveryColumns.map((column) => ({
    title: column.title as React.ReactNode,
    key: column.key,
    className: column.className,
    align: column.align,
    render: () => <span className="skeleton ntf-skeleton-line" />,
  }));

  const emptyState = (title: string, description?: string, action?: React.ReactNode) => (
    <EmptyState title={title} description={description} action={action} />
  );

  const retry = async (delivery: DeliveryPage['items'][number]) => {
    setRetryingId(delivery.id);
    try {
      await notificationsApi.retryDelivery(delivery.id);
      toast(t.retryQueued, 'success');
      reload();
    } catch (err) {
      toast(describeNotificationError(err, language).message, 'danger');
    } finally {
      setRetryingId(null);
    }
  };

  const exportCsv = async () => {
    setExporting(true);
    try {
      const filename = await notificationsApi.exportDeliveriesCsv(
        { keyword: filters.keyword, channel: filters.channel, status: filters.status },
        language,
      );
      toast(t.exported(filename), 'success');
    } catch (err) {
      toast(describeNotificationError(err, language).message, 'danger');
    } finally {
      setExporting(false);
    }
  };

  const eventLabel = (key: string) =>
    key === 'channel.test' ? copy.testEvent : bilingual(language, eventById.get(key)?.label, key);
  // 通道列：内置站内信的名称跟随界面语言；其余通道显示管理员起的名字（通道已删除时用投递时记下的名字）。
  const channelText = (item: DeliveryPage['items'][number]) => {
    const channel = channels.find((entry) => entry.id === item.channelId);
    return channel ? channelDisplayName(channel, copy) : item.channelName || item.channelKind;
  };
  const pageCount = Math.max(1, Math.ceil(data.total / (data.pageSize || pageSize)));

  return (
    <section className="panel page-panel ntf-panel" aria-label={copy.tabs.log} ref={panelRef}>
      <header className="panel-header">
        <h2 className="panel-title">{copy.tabs.log}</h2>
        <div className="panel-actions">
          {canEdit ? (
            <Button className="btn" onClick={() => void exportCsv()} disabled={exporting || permissionDenied}>
              <Download size={15} />
              {exporting ? t.exporting : t.export}
            </Button>
          ) : null}
        </div>
      </header>
      {degraded ? (
        <div className="ntf-panel-notice">
          <Notice notice={{ tone: 'warning', text: t.degraded }} />
        </div>
      ) : null}
      {error && data.items.length > 0 ? (
        <div className="ntf-panel-notice">
          <ErrorNotice message={error.message} retryLabel={copy.retry} onRetry={reload} />
        </div>
      ) : null}

      <div className="search-toolbar">
        <div className="search-box">
        <Input
          className="input"
          type="search"
          prefix={<Search size={15} style={{ color: 'var(--text-ph)' }} />}
          value={keywordInput}
          placeholder={t.searchPlaceholder}
          aria-label={t.searchPlaceholder}
          onChange={(event) => setKeywordInput(event.target.value)}
        />
        <div className="select-wrap select-wrap--auto">
          <Select
            className="select"
            aria-label={t.allChannels}
            value={filters.channel}
            onChange={(value) => setFilter({ channel: value })}
          >
            <Select.Option value="">{t.allChannels}</Select.Option>
            {channels.map((channel) => (
              <Select.Option key={channel.id} value={channel.id}>
                {channelDisplayName(channel, copy)}
              </Select.Option>
            ))}
          </Select>
        </div>
        <div className="select-wrap select-wrap--auto">
          <Select
            className="select"
            aria-label={t.allStatuses}
            value={filters.status}
            onChange={(value) => setFilter({ status: value })}
          >
            <Select.Option value="">{t.allStatuses}</Select.Option>
            <Select.Option value="sent">{t.status.sent}</Select.Option>
            <Select.Option value="failed">{t.status.failed}</Select.Option>
            <Select.Option value="pending">{t.statusFilterPending}</Select.Option>
          </Select>
        </div>
        </div>
        <div className="actions">
          {hasFilters ? (
            <Button htmlType="button" onClick={resetFilters} type="primary">
              {t.clearFilters}
            </Button>
          ) : null}
          <Button
            htmlType="button"
            onClick={reload}
            disabled={refreshing}>
            <RefreshCcw size={15} /> {refreshing ? t.refreshing : t.refresh}
          </Button>
        </div>
      </div>

      {loading ? (
        <div className="table-wrap page-panel">
          <Table<number>
            className="table ntf-table"
            rowKey={(row) => `sk-${row}`}
            columns={skeletonColumns}
            dataSource={[0, 1, 2, 3, 4, 5]}
            pagination={false}
            tableLayout="fixed"
            scroll={{ x: tableMinWidth, y: 'auto' }}
            onRow={() => ({ 'aria-hidden': true })}
          />
        </div>
      ) : error && data.items.length === 0 ? (
        <div className="table-wrap page-panel">
          <Table<number>
            className="table ntf-table"
            rowKey={(row) => `empty-${row}`}
            columns={skeletonColumns.map((column) => ({ ...column, render: () => null }))}
            dataSource={[0]}
            pagination={false}
            tableLayout="fixed"
            components={{
              body: {
                row: () => (
                  <tr>
                    <td colSpan={skeletonColumns.length}>
                      {emptyState(
                        permissionDenied ? copy.permissionDenied : t.loadFailed,
                        permissionDenied ? undefined : error.message,
                        permissionDenied ? undefined : (
                          <Button htmlType="button" className="btn btn-sm" onClick={reload} size="small">
                            {copy.retry}
                          </Button>
                        ),
                      )}
                    </td>
                  </tr>
                ),
              },
            }}
          />
        </div>
      ) : !error && !degraded && data.items.length === 0 ? (
        <div className="table-wrap page-panel">
          <EmptyData
            variant="plain"
            title={t.emptyTitle}
            description={hasFilters ? t.emptyDesc : undefined}
          >
            {hasFilters ? (
              <Button htmlType="button" className="btn btn-sm" onClick={resetFilters} size="small">
                {t.clearFilters}
              </Button>
            ) : undefined}
          </EmptyData>
        </div>
      ) : (
        <div className="table-wrap page-panel">
          <Table<DeliveryPage['items'][number]>
            className="table ntf-table"
            rowKey="id"
            columns={deliveryColumns}
            dataSource={data.items}
            pagination={false}
            tableLayout="fixed"
            scroll={{ x: tableMinWidth, y: 'auto' }}
            onChange={handleTableChange}
            onRow={(item) =>
              ({ 'data-delivery-id': item.id, 'data-status': item.displayStatus }) as React.HTMLAttributes<HTMLElement>
            }
          />
        </div>
      )}

      {data.total > 0 && !degraded ? (
        <TablePagination
          info={t.pageNote(shownPageRef.current, pageCount)}
          current={shownPageRef.current}
          total={data.total}
          pageSize={data.pageSize || pageSize}
          disabled={refreshing}
          showSizeChanger
          showQuickJumper
          onChange={(nextPage, nextPageSize) => {
            if (nextPageSize !== (data.pageSize || pageSize)) {
              changePageSize(nextPageSize);
              return;
            }
            setPageIndex(Math.min(Math.max(1, nextPage), pageCount));
          }}
        />
      ) : null}

      <ToastHost items={toasts} onDismiss={dismissToast} />
    </section>
  );
}
