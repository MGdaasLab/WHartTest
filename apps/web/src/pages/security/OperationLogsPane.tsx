import React, {
  useCallback,
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
} from "react";
import type { HTMLAttributes } from "react";
import {
  Slot,
  TablePagination,
  ToastHost,
  useTheme,
  useToasts,
  type Language,
} from "../../host";
import { AppDialog } from "../../host/AppDialog";
import { useComposition } from "../../host/CompositionProvider";
import {
  OPERATION_MODULES,
  describeOplogError,
  downloadOperationLogsCsv,
  formatOperationTs,
  formatOperationTsFull,
  localInputToIso,
  operationModuleLabel,
  repeatedCount,
  type OperationLogItem,
  type OperationLogSortKey,
} from "./OperationLogs.api";
import { useOperationLogs } from "./useOperationLogs";
import "./OperationLogsPane.css";
import { Button, DatePicker, Input, Select, Tag, type TableProps } from "antd";
import {
  AppTable as Table,
  sortDirFromTableOrder,
  tableSortOrder,
} from "../../components/table";
import { Download, RefreshCcw, Search } from "lucide-react";
import { EmptyData } from "../../components/empty";
import dayjs from "dayjs";

const OPLOG_COPY: Record<
  Language,
  {
    title: string;
    exporting: string;
    exportBtn: string;
    retry: string;
    searchPlaceholder: string;
    searchAria: string;
    moduleAria: string;
    allModules: string;
    statusAria: string;
    allStatus: string;
    statusSuccess: string;
    statusFailure: string;
    timeRange: string;
    start: string;
    end: string;
    clearFilters: string;
    refreshing: string;
    refresh: string;
    pageSummary: (total: number, page: number, totalPages: number) => string;
    colTime: string;
    colActor: string;
    colModule: string;
    colAction: string;
    colStatus: string;
    colIp: string;
    colActions: string;
    loadFailed: string;
    emptyFilteredTitle: string;
    emptyTitle: string;
    emptyFilteredDesc: string;
    emptyDesc: string;
    unnamed: string;
    anonymous: string;
    viewDetail: string;
    detailTitle: string;
    close: string;
    detailTime: string;
    detailActor: string;
    actorWithId: (name: string, id: string) => string;
    detailModule: string;
    detailAction: string;
    detailPath: string;
    detailStatus: string;
    statusWithCode: (label: string, code: number) => string;
    degradedTitle: string;
    degradedDesc: string;
    queryFailedTitle: string;
    queryTimeoutDesc: string;
    queryFailedDesc: string;
    detailIp: string;
    detailAgent: string;
    detailTrace: string;
    detailPayload: string;
    exported: (filename: string) => string;
  }
> = {
  zh: {
    title: "操作日志",
    exporting: "导出中…",
    exportBtn: "导出",
    retry: "重试",
    searchPlaceholder: "搜索动作、路径或操作人",
    searchAria: "搜索操作日志",
    moduleAria: "按模块筛选",
    allModules: "全部模块",
    statusAria: "按结果筛选",
    allStatus: "全部结果",
    statusSuccess: "成功",
    statusFailure: "失败",
    timeRange: "时间范围",
    start: "开始时间",
    end: "结束时间",
    clearFilters: "清除",
    refreshing: "刷新中…",
    refresh: "刷新",
    pageSummary: (total, page, totalPages) =>
      `共 ${total.toLocaleString()} 条 · 第 ${page} / ${totalPages} 页`,

    colTime: "时间",
    colActor: "操作人",
    colModule: "模块",
    colAction: "动作",
    colStatus: "结果",
    colIp: "来源 IP",
    colActions: "操作",
    loadFailed: "操作日志加载失败",
    emptyFilteredTitle: "没有匹配的操作日志",
    emptyTitle: "暂无操作日志",
    emptyFilteredDesc: "换一个关键词，或清除筛选条件后重试。",
    emptyDesc: "系统内的写操作与登录事件会记录在这里。",
    unnamed: "未知操作人",
    anonymous: "匿名",
    viewDetail: "详情",
    detailTitle: "操作详情",
    close: "关闭",
    detailTime: "时间",
    detailActor: "操作人",
    actorWithId: (name, id) => `${name}（${id}）`,
    detailModule: "模块",
    detailAction: "动作",
    detailPath: "路径",
    detailStatus: "结果",
    statusWithCode: (label, code) => `${label}（HTTP ${code}）`,
    degradedTitle: "操作日志数据库暂不可用",
    degradedDesc:
      "当前显示的是内存缓冲中的记录，可能不完整；数据库恢复后请刷新。",
    queryFailedTitle: "查询未完成",
    queryTimeoutDesc: "查询超时，请缩小时间范围或关键词后重试。",
    queryFailedDesc: "查询被拒绝，请调整筛选条件后重试。",
    detailIp: "来源 IP",
    detailAgent: "User Agent",
    detailTrace: "Trace ID",
    detailPayload: "详细信息",
    exported: (filename) => `已导出操作日志（${filename}）`,
  },
  en: {
    title: "Operation Logs",
    exporting: "Exporting…",
    exportBtn: "Export",
    retry: "Retry",
    searchPlaceholder: "Search action, path, or actor",
    searchAria: "Search operation logs",
    moduleAria: "Filter by module",
    allModules: "All Modules",
    statusAria: "Filter by result",
    allStatus: "All Results",
    statusSuccess: "Success",
    statusFailure: "Failure",
    timeRange: "Time range",
    start: "Start time",
    end: "End time",
    clearFilters: "Clear",
    refreshing: "Refreshing…",
    refresh: "Refresh",
    pageSummary: (total, page, totalPages) =>
      `${total.toLocaleString()} records · Page ${page} / ${totalPages}`,

    colTime: "Time",
    colActor: "Actor",
    colModule: "Module",
    colAction: "Action",
    colStatus: "Result",
    colIp: "Source IP",
    colActions: "Actions",
    loadFailed: "Failed to load operation logs",
    emptyFilteredTitle: "No matching logs",
    emptyTitle: "No operation logs yet",
    emptyFilteredDesc: "Try another keyword or clear filters.",
    emptyDesc: "Write operations and sign-in events will appear here.",
    unnamed: "Unknown actor",
    anonymous: "Anonymous",
    viewDetail: "Detail",
    detailTitle: "Operation Detail",
    close: "Close",
    detailTime: "Time",
    detailActor: "Actor",
    actorWithId: (name, id) => `${name} (${id})`,
    detailModule: "Module",
    detailAction: "Action",
    detailPath: "Path",
    detailStatus: "Result",
    statusWithCode: (label, code) => `${label} (HTTP ${code})`,
    degradedTitle: "Operation log database unavailable",
    degradedDesc:
      "Showing buffered records only; data may be incomplete. Refresh after the database recovers.",
    queryFailedTitle: "Query not completed",
    queryTimeoutDesc:
      "The query timed out. Narrow the time range or keyword and try again.",
    queryFailedDesc:
      "The query was rejected. Adjust the filters and try again.",
    detailIp: "Source IP",
    detailAgent: "User Agent",
    detailTrace: "Trace ID",
    detailPayload: "Details",
    exported: (filename) => `Exported operation logs (${filename})`,
  },
};

/**
 * 表格按内容区实际宽度选择形态（侧栏可折叠，不能按视口宽度判断）。各列有确定的像素宽度，
 * 剩余宽度全部给最关键的「动作」列；放不下时按信息价值从低到高隐藏整列，而不是把每一列都挤成省略号：
 * - 宽（≥ 900px）：7 列全显示；
 * - 中（700–899px）：隐藏「模块」（可由动作路径的前缀推出）；
 * - 窄（< 700px）：再隐藏「来源 IP」。被隐藏的信息在详情弹窗里仍然完整。
 */
const WIDE_PANEL_WIDTH = 900;
const COMPACT_PANEL_WIDTH = 700;
const WIDE_TABLE_MIN_WIDTH = 836;
const MEDIUM_TABLE_MIN_WIDTH = 720;
const COMPACT_TABLE_MIN_WIDTH = 628;
const SORT_DIRECTIONS: Array<"ascend" | "descend"> = ["ascend", "descend"];
const COLUMN_SORT_KEYS: Partial<Record<string, OperationLogSortKey>> = {
  time: "ts",
  actor: "actor",
  module: "module",
  action: "action",
  status: "status",
  ip: "ip",
};

/** 元素的内容区宽度（ResizeObserver；首帧用 layout effect 量一次，避免先按宽屏渲染再跳变）。 */
function useElementWidth(ref: React.RefObject<HTMLElement>): number {
  const [width, setWidth] = useState(0);
  useLayoutEffect(() => {
    const element = ref.current;
    if (!element) return;
    const measure = () => setWidth(element.clientWidth);
    measure();
    if (typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(measure);
    observer.observe(element);
    return () => observer.disconnect();
  }, [ref]);
  return width;
}

function actorLabel(
  item: OperationLogItem,
  copy: (typeof OPLOG_COPY)[Language],
): string {
  return item.actor === "anonymous" ? copy.anonymous : item.actor;
}

/**
 * 操作日志（安全 · security-oplogs）。
 * 数据来自 /api/v1/security/oplogs（oplog.read 服务端强校验）；本页只读，唯一的"写"是导出。
 */
export function OperationLogsPane() {
  const { language, dateFormat } = useTheme();
  const { can } = useComposition();
  const copy = OPLOG_COPY[language];
  const directory = useOperationLogs();
  const [detail, setDetail] = useState<{
    item: OperationLogItem;
    trigger: HTMLElement | null;
  } | null>(null);
  const [exporting, setExporting] = useState(false);
  const { items: toasts, push: toast, dismiss: dismissToast } = useToasts();
  const panelRef = useRef<HTMLDivElement>(null);
  const panelWidth = useElementWidth(panelRef);
  const hideModule = panelWidth > 0 && panelWidth < WIDE_PANEL_WIDTH;
  const hideIp = panelWidth > 0 && panelWidth < COMPACT_PANEL_WIDTH;
  const tableMinWidth = hideIp
    ? COMPACT_TABLE_MIN_WIDTH
    : hideModule
      ? MEDIUM_TABLE_MIN_WIDTH
      : WIDE_TABLE_MIN_WIDTH;
  // oplog.read 与其它页面级权限一样由 composition 发布成能力位：没有就不渲染「导出」。
  const canRead = can("oplog.read");
  const closeDetail = useCallback(() => setDetail(null), []);
  const handleTableChange: TableProps<OperationLogItem>["onChange"] = (
    _pagination,
    _filters,
    sorter,
  ) => {
    const entry = Array.isArray(sorter) ? sorter[0] : sorter;
    const order = entry?.order;
    if (!order) {
      directory.setSort(
        directory.sortBy,
        directory.sortDir === "asc" ? "desc" : "asc",
      );
      return;
    }
    const field = entry?.columnKey ?? entry?.field ?? entry?.column?.key;
    const nextKey = COLUMN_SORT_KEYS[String(field ?? "")];
    const nextDir = sortDirFromTableOrder(order);
    if (!nextKey || !nextDir) return;
    directory.setSort(nextKey, nextDir);
  };

  const handleExport = async () => {
    setExporting(true);
    try {
      const filename = await downloadOperationLogsCsv(
        {
          keyword: directory.filters.keyword,
          module: directory.filters.module,
          status: directory.filters.status,
          start: localInputToIso(directory.filters.start),
          end: localInputToIso(directory.filters.end, { endOfMinute: true }),
        },
        language,
      );
      toast(copy.exported(filename), "success");
    } catch (err) {
      toast(describeOplogError(err, language).message, "danger");
    } finally {
      setExporting(false);
    }
  };

  const { page, loading, refreshing, error, filters } = directory;
  // 没有权限时筛选控件都没有意义：只留一句权限提示（服务端 403 是唯一的判定来源）。
  const permissionDenied = error?.status === 403;
  const degraded = Boolean(page.degraded);
  const queryFailed =
    page.degradedReason === "query_timeout" ||
    page.degradedReason === "query_failed";

  const tableColumns: TableProps<OperationLogItem>["columns"] = [
    {
      title: copy.colTime,
      key: "time",
      dataIndex: "ts",
      width: 148,
      sorter: true,
      sortOrder: tableSortOrder("ts", directory.sortBy, directory.sortDir),
      sortDirections: SORT_DIRECTIONS,
      render: (_, item) => (
        <span>{formatOperationTs(item.ts, dateFormat)}</span>
      ),
    },
    {
      title: copy.colActor,
      key: "actor",
      dataIndex: "actorName",
      width: 128,
      sorter: true,
      sortOrder: tableSortOrder("actor", directory.sortBy, directory.sortDir),
      sortDirections: SORT_DIRECTIONS,
      render: (_, item) => (
        <div className="olp-actor">
          <span
            className="olp-actor-name"
            title={item.actorName || actorLabel(item, copy)}
          >
            {item.actorName || actorLabel(item, copy)}
          </span>
          {item.actorName ? (
            <span className="ellipsis-sub">{actorLabel(item, copy)}</span>
          ) : null}
        </div>
      ),
    },
    ...(hideModule
      ? []
      : [
          {
            title: copy.colModule,
            key: "module",
            dataIndex: "module",
            width: 96,
            sorter: true,
            sortOrder: tableSortOrder("module", directory.sortBy, directory.sortDir),
            sortDirections: SORT_DIRECTIONS,
            render: (_: unknown, item: OperationLogItem) => (
              <Tag color="default" className="status no-circle">
                {operationModuleLabel(item.module, language)}
              </Tag>
            ),
          },
        ]),
    {
      title: copy.colAction,
      key: "action",
      dataIndex: "action",
      sorter: true,
      sortOrder: tableSortOrder("action", directory.sortBy, directory.sortDir),
      sortDirections: SORT_DIRECTIONS,
      render: (_, item) => {
        const repeated = repeatedCount(item.detail);
        return (
          <div className="olp-action" title={item.action + "\n" + item.path}>
            <span className="olp-action-line">
              <span className="olp-action-text">{item.action}</span>
              {repeated ? (
                <Tag
                  color="default"
                  className="status status--default olp-repeat"
                >
                  ×{repeated}
                </Tag>
              ) : null}
            </span>
            {item.path && item.path !== item.action ? (
              <span className="ellipsis-sub">{item.path}</span>
            ) : null}
          </div>
        );
      },
    },
    {
      title: copy.colStatus,
      key: "status",
      dataIndex: "status",
      width: 88,
      sorter: true,
      sortOrder: tableSortOrder("status", directory.sortBy, directory.sortDir),
      sortDirections: SORT_DIRECTIONS,
      render: (_, item) =>
        item.status === "failure" ? (
          <Tag color="error" className="status status--danger">
            {copy.statusFailure}
          </Tag>
        ) : (
          <Tag color="success" className="status status--success">
            {copy.statusSuccess}
          </Tag>
        ),
    },
    ...(hideIp
      ? []
      : [
          {
            title: copy.colIp,
            key: "ip",
            dataIndex: "ip",
            width: 132,
            sorter: true,
            sortOrder: tableSortOrder("ip", directory.sortBy, directory.sortDir),
            sortDirections: SORT_DIRECTIONS,
            render: (_: unknown, item: OperationLogItem) => item.ip || "—",
          },
        ]),
    {
      title: copy.colActions,
      key: "actions",
      width: 72,
      className: "olp-col-actions",
      align: "center",
      render: (_, item) => (
        <Button
          htmlType="button"
          onClick={(event) => setDetail({ item, trigger: event.currentTarget })}
          variant="text"
          size="small"
          color="primary"
        >
          {copy.viewDetail}
        </Button>
      ),
    },
  ];

  return (
    <div className="page page--fixed olp" data-page="security-oplogs">
      <header className="page-head">
        <h1 className="page-title">{copy.title}</h1>
        <div className="page-actions">
          <Button onClick={directory.reload} disabled={refreshing}>
            <RefreshCcw size={15} />
            {refreshing ? copy.refreshing : copy.refresh}
          </Button>
          {canRead ? (
            <Button
              htmlType="button"
              onClick={() => void handleExport()}
              disabled={exporting || permissionDenied}
            >
              <Download size={15} />{" "}
              {exporting ? copy.exporting : copy.exportBtn}
            </Button>
          ) : null}
        </div>
      </header>

      {error && page.items.length > 0 ? (
        <div className="callout callout--danger olp-feedback" role="alert">
          <span>{error.message}</span>
          <Button
            className="btn btn-sm btn-ghost"
            htmlType="button"
            onClick={directory.reload}
            type="text"
            size="small"
          >
            {copy.retry}
          </Button>
        </div>
      ) : null}

      {degraded ? (
        <div className="callout callout--warning olp-feedback" role="alert">
          <span>
            <strong>
              {queryFailed ? copy.queryFailedTitle : copy.degradedTitle}
            </strong>{" "}
            ·{" "}
            {page.degradedReason === "query_timeout"
              ? copy.queryTimeoutDesc
              : queryFailed
                ? copy.queryFailedDesc
                : copy.degradedDesc}
          </span>
          <Button
            htmlType="button"
            onClick={directory.reload}
            disabled={refreshing}
          >
            <RefreshCcw size={15} />{" "}
            {refreshing ? copy.refreshing : copy.refresh}
          </Button>
        </div>
      ) : null}

      <div className="panel  page-panel olp-panel" ref={panelRef}>
        {permissionDenied ? null : (
          <div className="search-toolbar">
            <div className="search-box">
              <Input
                id="oplog-keyword"
                name="keyword"
                className="input"
                prefix={
                  <Search size={15} style={{ color: "var(--text-ph)" }} />
                }
                value={filters.keyword}
                placeholder={copy.searchPlaceholder}
                aria-label={copy.searchAria}
                onChange={(event) => directory.setKeyword(event.target.value)}
              />
              <div className="select-wrap select-wrap--auto">
                <Select
                  id="oplog-module"
                  className="select"
                  aria-label={copy.moduleAria}
                  value={filters.module}
                  onChange={(value) => directory.setModule(value)}
                >
                  <Select.Option value="">{copy.allModules}</Select.Option>
                  {OPERATION_MODULES.map((item) => (
                    <Select.Option key={item.value} value={item.value}>
                      {item[language]}
                    </Select.Option>
                  ))}
                </Select>
              </div>
              <div className="select-wrap select-wrap--auto">
                <Select
                  id="oplog-status"
                  className="select"
                  aria-label={copy.statusAria}
                  value={filters.status}
                  onChange={(value) =>
                    directory.setStatus(value as typeof filters.status)
                  }
                >
                  <Select.Option value="">{copy.allStatus}</Select.Option>
                  <Select.Option value="success">
                    {copy.statusSuccess}
                  </Select.Option>
                  <Select.Option value="failure">
                    {copy.statusFailure}
                  </Select.Option>
                </Select>
              </div>
              <div
                className="olp-range"
                role="group"
                aria-label={copy.timeRange}
              >
                <DatePicker.RangePicker
                  id={{ start: "oplog-start", end: "oplog-end" }}
                  className="olp-range-picker"
                  value={[
                    filters.start ? dayjs(filters.start) : null,
                    filters.end ? dayjs(filters.end) : null,
                  ]}
                  showTime={{ format: "HH:mm" }}
                  format="YYYY-MM-DD HH:mm"
                  placeholder={[copy.start, copy.end]}
                  onChange={(dates) => {
                    const [start, end] = dates ?? [null, null];
                    directory.setTimeRange(
                      start ? start.format("YYYY-MM-DDTHH:mm") : "",
                      end ? end.format("YYYY-MM-DDTHH:mm") : "",
                    );
                  }}
                />
              </div>
            </div>
            <div className="actions">
              {directory.hasFilters ? (
                <Button
                  htmlType="button"
                  onClick={directory.resetFilters}
                  type="primary"
                >
                  {copy.clearFilters}
                </Button>
              ) : null}
            </div>
          </div>
        )}

        <div className="table-wrap">
          <Table<OperationLogItem>
            className="table table--auto olp-table"
            rowKey="id"
            columns={tableColumns}
            dataSource={page.items}
            loading={loading}
            pagination={false}
            tableLayout="fixed"
            scroll={{ x: tableMinWidth, y: "100%" }}
            onChange={handleTableChange}
            locale={{
              emptyText:
                loading || degraded || page.items.length > 0 ? null : error ? (
                  <div className="empty" role="alert">
                    <div className="empty-title">{copy.loadFailed}</div>
                    <div className="empty-desc">{error.message}</div>
                    {!permissionDenied ? (
                      <Button
                        className="btn btn-sm"
                        htmlType="button"
                        onClick={directory.reload}
                        size="small"
                      >
                        {copy.retry}
                      </Button>
                    ) : null}
                  </div>
                ) : (
                  <EmptyData
                    variant="plain"
                    title={
                      directory.hasFilters
                        ? copy.emptyFilteredTitle
                        : copy.emptyTitle
                    }
                    description={
                      directory.hasFilters
                        ? copy.emptyFilteredDesc
                        : copy.emptyDesc
                    }
                  >
                    {directory.hasFilters ? (
                      <Button
                        className="btn btn-sm"
                        htmlType="button"
                        onClick={directory.resetFilters}
                        size="small"
                      >
                        {copy.clearFilters}
                      </Button>
                    ) : null}
                  </EmptyData>
                ),
            }}
            onRow={(item) =>
              ({ "data-oplog-id": item.id }) as HTMLAttributes<HTMLElement>
            }
          />
        </div>

        {page.total > 0 && !degraded ? (
          <TablePagination
            info={copy.pageSummary(
              page.total,
              directory.currentPage,
              directory.pageCount,
            )}
            current={directory.currentPage}
            total={page.total}
            pageSize={page.pageSize || 20}
            disabled={refreshing}
            showSizeChanger
            showQuickJumper
            onChange={(nextPage, nextPageSize) => {
              if (nextPageSize !== (page.pageSize || 20)) {
                directory.changePageSize(nextPageSize);
                return;
              }
              directory.goToPage(Math.min(Math.max(1, nextPage), directory.pageCount));
            }}
          />
        ) : null}
      </div>

      <Slot id="settings.section" contextData={{ scope: "security-oplogs" }} />

      <OperationLogDetailModal
        item={detail?.item ?? null}
        trigger={detail?.trigger ?? null}
        language={language}
        dateFormat={dateFormat}
        onClose={closeDetail}
      />

      <ToastHost items={toasts} onDismiss={dismissToast} />
    </div>
  );
}

function OperationLogDetailModal({
  item,
  trigger,
  language,
  dateFormat,
  onClose,
}: {
  item: OperationLogItem | null;
  /** 打开弹窗的那颗「详情」按钮：关闭后把焦点还回去。 */
  trigger: HTMLElement | null;
  language: Language;
  dateFormat: string;
  onClose: () => void;
}) {
  const copy = OPLOG_COPY[language];
  const cachedItemRef = useRef<OperationLogItem | null>(item);
  if (item) cachedItemRef.current = item;

  useEffect(() => {
    if (!item) return undefined;
    return () => {
      if (trigger?.isConnected) trigger.focus();
    };
  }, [item, trigger]);

  const activeItem = item ?? cachedItemRef.current;
  let detailText = activeItem?.detail || "";
  try {
    const parsed: unknown = JSON.parse(detailText);
    detailText = JSON.stringify(parsed, null, 2);
  } catch {
    detailText = detailText || "-";
  }
  const statusLabel =
    activeItem?.status === "failure" ? copy.statusFailure : copy.statusSuccess;
  const repeated = activeItem ? repeatedCount(activeItem.detail) : 0;
  const fields: Array<[string, string]> = activeItem
    ? [
        [copy.detailTime, formatOperationTsFull(activeItem.ts, dateFormat)],
        [
          copy.detailActor,
          activeItem.actorName
            ? copy.actorWithId(
                activeItem.actorName,
                actorLabel(activeItem, copy),
              )
            : actorLabel(activeItem, copy),
        ],
        [copy.detailModule, operationModuleLabel(activeItem.module, language)],
        [
          copy.detailAction,
          repeated ? `${activeItem.action} ×${repeated}` : activeItem.action,
        ],
        [copy.detailPath, activeItem.path || "—"],
        [
          copy.detailStatus,
          activeItem.statusCode != null
            ? copy.statusWithCode(statusLabel, activeItem.statusCode)
            : statusLabel,
        ],
        [copy.detailIp, activeItem.ip || "—"],
        [copy.detailAgent, activeItem.userAgent || "—"],
        [copy.detailTrace, activeItem.traceId || "—"],
      ]
    : [];

  return (
    <AppDialog
      open={item !== null}
      onClose={onClose}
      size="lg"
      title={copy.detailTitle}
      footer={
        <Button
          htmlType="button"
          className="btn btn-sm"
          onClick={onClose}
          data-autofocus
          size="small"
        >
          {copy.close}
        </Button>
      }
    >
      {activeItem ? (
        <>
          <dl className="detail-grid olp-detail-grid">
            {fields.map(([label, value]) => (
              <div className="olp-detail-field" key={label}>
                <dt>{label}</dt>
                <dd className="olp-detail-value">{value}</dd>
              </div>
            ))}
          </dl>
          <div className="olp-detail-payload">
            <div className="olp-detail-payload-title">{copy.detailPayload}</div>
            <pre className="olp-detail-pre">{detailText}</pre>
          </div>
        </>
      ) : null}
    </AppDialog>
  );
}
