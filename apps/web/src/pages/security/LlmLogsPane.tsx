import {
  useCallback,
  useEffect,
  useId,
  useMemo,
  useRef,
  useState,
} from "react";
import { Button, Card, Checkbox, DatePicker, Input, Segmented, Select, type TableProps } from "antd";
import { AppTable as Table } from "../../components/table";
import dayjs from "dayjs";
import { EmptyData } from "../../components/empty";
import {
  Slot,
  TablePagination,
  ToastHost,
  useTheme,
  useToasts,
} from "../../host";
import { AppDialog } from "../../host/AppDialog";
import { useComposition } from "../../host/CompositionProvider";
import { useCenteredDropdownClamp } from "../../host/useCenteredDropdownClamp";
import { ApiError } from "../../lib/api";
import { navigate } from "../../router";
import {
  ALL_LLM_LOG_COLUMNS,
  DEFAULT_VISIBLE_COLUMNS,
  downloadLlmLogsCsv,
  fetchLlmLogs,
  fetchLlmLogsAnalytics,
  formatDurationSec,
  formatLogTimestamp,
  formatReasoningEffort,
  formatSourceLabel,
  formatTokenShort,
  INITIAL_LLM_LOGS_FILTERS,
  loadVisibleColumns,
  saveVisibleColumns,
  type LlmLogColumnKey,
  type LlmLogItem,
  type LlmLogsAnalyticsResponse,
  type LlmLogsFilters,
  type LlmLogsPageResponse,
  type SortDirection,
  type SortField,
  type TimePreset,
  type TrendGranularity,
} from "./LlmLogs.api";
import { LlmDistributionCard, LlmTokenTrendCard } from "./LlmLogs.charts";
import { LLM_LOGS_COPY } from "./LlmLogs.copy";
import { Download, RefreshCcw, Search, Settings } from "lucide-react";
import "./LlmLogsPane.css";
import { AppIcon } from "../../components/icon";

const PAGE_SIZE = 20;

/** antd 排序方向约定：先降序（与 main 的表头三态循环一致：desc → asc）。 */
const SORT_DIRECTIONS: Array<"descend" | "ascend"> = ["descend", "ascend"];

const TIME_PRESETS: ReadonlyArray<Exclude<TimePreset, "custom">> = [
  "24h",
  "7d",
  "30d",
  "all",
];

export function LlmLogsPane() {
  const { language, dateFormat } = useTheme();
  const { can, loading: compositionLoading } = useComposition();
  const canRead = can("llmlog.read");
  const t = LLM_LOGS_COPY[language];
  const toast = useToasts();
  const tableCaptionId = useId();

  const [filters, setFilters] = useState<LlmLogsFilters>(
    INITIAL_LLM_LOGS_FILTERS,
  );
  const [debouncedKeyword, setDebouncedKeyword] = useState("");
  const [page, setPage] = useState(1);
  const [sortBy, setSortBy] = useState<SortField>("ts");
  const [sortDir, setSortDir] = useState<SortDirection>("desc");
  const [visibleCols, setVisibleCols] =
    useState<LlmLogColumnKey[]>(loadVisibleColumns);
  const [colMenuOpen, setColMenuOpen] = useState(false);
  const colMenuRef = useRef<HTMLDivElement>(null);
  const colPanelRef = useRef<HTMLDivElement>(null);
  useCenteredDropdownClamp(colMenuOpen, colPanelRef);

  const [analytics, setAnalytics] = useState<LlmLogsAnalyticsResponse | null>(
    null,
  );
  const [listData, setListData] = useState<LlmLogsPageResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [apiDenied, setApiDenied] = useState(false);
  const [exporting, setExporting] = useState(false);
  const [refreshSeq, setRefreshSeq] = useState(0);
  const [selectedRow, setSelectedRow] = useState<LlmLogItem | null>(null);
  const [sortAnnouncement, setSortAnnouncement] = useState("");

  useEffect(() => {
    const timer = window.setTimeout(
      () => setDebouncedKeyword(filters.keyword),
      240,
    );
    return () => window.clearTimeout(timer);
  }, [filters.keyword]);

  useEffect(() => {
    if (!colMenuOpen) return undefined;
    const onPointerDown = (ev: PointerEvent) => {
      if (!colMenuRef.current?.contains(ev.target as Node | null)) {
        setColMenuOpen(false);
      }
    };
    const onKeyDown = (ev: KeyboardEvent) => {
      if (ev.key === "Escape") setColMenuOpen(false);
    };
    window.addEventListener("pointerdown", onPointerDown, true);
    window.addEventListener("keydown", onKeyDown);
    return () => {
      window.removeEventListener("pointerdown", onPointerDown, true);
      window.removeEventListener("keydown", onKeyDown);
    };
  }, [colMenuOpen]);

  const effectiveFilters = useMemo<LlmLogsFilters>(
    () => ({ ...filters, keyword: debouncedKeyword }),
    [filters, debouncedKeyword],
  );

  useEffect(() => {
    if (compositionLoading) return undefined;
    if (!canRead) {
      setLoading(false);
      setAnalytics(null);
      setListData(null);
      setError(null);
      return undefined;
    }
    const controller = new AbortController();
    setLoading(true);
    setError(null);
    setApiDenied(false);
    Promise.all([
      fetchLlmLogsAnalytics(effectiveFilters, controller.signal),
      fetchLlmLogs(
        effectiveFilters,
        { page, pageSize: PAGE_SIZE, sortBy, sortDir },
        controller.signal,
      ),
    ])
      .then(([anaRes, listRes]) => {
        if (controller.signal.aborted) return;
        setAnalytics(anaRes);
        setListData(listRes);
      })
      .catch((err: unknown) => {
        if (controller.signal.aborted) return;
        if (err instanceof ApiError && err.status === 403) {
          setApiDenied(true);
          setAnalytics(null);
          setListData(null);
          return;
        }
        setError(err instanceof Error ? err.message : t.loadFailed);
      })
      .finally(() => {
        if (!controller.signal.aborted) setLoading(false);
      });
    return () => controller.abort();
  }, [
    compositionLoading,
    canRead,
    effectiveFilters,
    page,
    sortBy,
    sortDir,
    refreshSeq,
    t.loadFailed,
  ]);

  const updateFilter = useCallback(
    <K extends keyof LlmLogsFilters>(key: K, value: LlmLogsFilters[K]) => {
      setFilters((prev) => ({ ...prev, [key]: value }));
      setPage(1);
    },
    [],
  );

  const handleSelectPreset = (preset: Exclude<TimePreset, "custom">) => {
    setFilters((prev) => ({
      ...prev,
      preset,
      customStart: "",
      customEnd: "",
      granularity: preset === "24h" ? "hour" : "day",
    }));
    setPage(1);
  };

  const handleCustomDateChange = (start: string, end: string) => {
    setFilters((prev) => ({
      ...prev,
      preset: start || end ? "custom" : "24h",
      customStart: start,
      customEnd: end,
      granularity: "day",
    }));
    setPage(1);
  };

  const handleReset = () => {
    setFilters(INITIAL_LLM_LOGS_FILTERS);
    setPage(1);
    setSortBy("ts");
    setSortDir("desc");
  };

  const toggleColumn = (key: LlmLogColumnKey) => {
    setVisibleCols((prev) => {
      const exists = prev.includes(key);
      if (exists && prev.length <= 2) return prev;
      const next = exists
        ? prev.filter((k) => k !== key)
        : ALL_LLM_LOG_COLUMNS.filter((k) => k === key || prev.includes(k));
      saveVisibleColumns(next);
      return next;
    });
  };

  // antd 受控排序（G7）：表头交互 / aria-sort / 排序图标交给 antd，这里把方向映射回 sortBy / sortDir，并保留 main 的排序公告。
  const handleAntdSort = (
    sorter:
      | { columnKey?: React.Key | null; order?: "ascend" | "descend" | null }
      | readonly {
          columnKey?: React.Key | null;
          order?: "ascend" | "descend" | null;
        }[],
  ) => {
    const entry = Array.isArray(sorter) ? sorter[0] : sorter;
    const fieldByColumnKey: Partial<Record<string, SortField>> = {
      model: "model",
      reasoning: "reasoning",
      endpoint: "endpoint",
      source: "source",
      actorProject: "actorProject",
      stream: "stream",
      status: "status",
      tokens: "totalTokens",
      latency: "durationMs",
      time: "ts",
    };
    const field = fieldByColumnKey[String(entry?.columnKey ?? "")];
    if (!field || !entry?.order) return;
    const nextDir: SortDirection = entry.order === "ascend" ? "asc" : "desc";
    if (sortBy === field && sortDir === nextDir) return;
    const labels: Partial<Record<SortField, string>> = {
      model: t.columns.model,
      reasoning: t.columns.reasoning,
      endpoint: t.columns.endpoint,
      source: t.columns.source,
      actorProject: t.columns.actorProject,
      stream: t.columns.stream,
      status: t.columns.status,
      totalTokens: t.columns.tokens,
      durationMs: t.columns.latency,
      ts: t.columns.time,
    };
    setSortBy(field);
    setSortDir(nextDir);
    setPage(1);
    setSortAnnouncement(t.sortedStatus(labels[field] ?? "", nextDir));
  };

  const handleExport = async () => {
    if (exporting) return;
    setExporting(true);
    try {
      const filename = await downloadLlmLogsCsv(effectiveFilters, language);
      toast.push(t.exportedToast(filename), "success");
    } catch (err) {
      // 与操作日志导出一致：展示映射后的具体错误（如权限不足），网络等异常回落通用文案。
      toast.push(
        err instanceof ApiError ? err.message : t.exportFailed,
        "error",
      );
    } finally {
      setExporting(false);
    }
  };

  const hasActiveFilters = Boolean(
    filters.model ||
    filters.source ||
    filters.projectId ||
    filters.reasoningLevel ||
    filters.stream ||
    filters.status ||
    filters.keyword.trim() ||
    filters.preset !== "24h",
  );

  const summary = analytics?.summary;
  const totalRows = listData?.total ?? 0;
  const totalPages = Math.max(1, Math.ceil(totalRows / PAGE_SIZE));
  const items = listData?.items ?? [];
  const opts = analytics?.filterOptions;
  const colSet = useMemo(() => new Set(visibleCols), [visibleCols]);

  /** antd 受控排序的当前方向（main 语义：按列三态循环，映射到 ascend / descend）。 */
  const sortOrderFor = (field: SortField): "descend" | "ascend" | null =>
    sortBy === field ? (sortDir === "desc" ? "descend" : "ascend") : null;

  const llmlColumns: NonNullable<TableProps<LlmLogItem>["columns"]> = [
    ...(colSet.has("model")
      ? [
          {
            title: t.columns.model,
            key: "model",
            sorter: true,
            sortOrder: sortOrderFor("model"),
            sortDirections: SORT_DIRECTIONS,
            render: (_: unknown, row: LlmLogItem) => (
              <div className="llml-model-cell">
                <span className="llml-model-name">{row.modelName}</span>
                {row.provider ? (
                  <span className="llml-sub-text">{row.provider}</span>
                ) : null}
              </div>
            ),
          },
        ]
      : []),
    ...(colSet.has("reasoning")
      ? [
          {
            title: t.columns.reasoning,
            key: "reasoning",
            sorter: true,
            sortOrder: sortOrderFor("reasoning"),
            sortDirections: SORT_DIRECTIONS,
            render: (_: unknown, row: LlmLogItem) => (
              <span className="llml-effort">
                {formatReasoningEffort(row.reasoningLevel, language)}
              </span>
            ),
          },
        ]
      : []),
    ...(colSet.has("endpoint")
      ? [
          {
            title: t.columns.endpoint,
            key: "endpoint",
            sorter: true,
            sortOrder: sortOrderFor("endpoint"),
            sortDirections: SORT_DIRECTIONS,
            render: (_: unknown, row: LlmLogItem) => (
              <code className="llml-endpoint" title={row.endpoint}>
                {row.endpoint}
              </code>
            ),
          },
        ]
      : []),
    ...(colSet.has("source")
      ? [
          {
            title: t.columns.source,
            key: "source",
            sorter: true,
            sortOrder: sortOrderFor("source"),
            sortDirections: SORT_DIRECTIONS,
            render: (_: unknown, row: LlmLogItem) => (
              <span className="llml-pill tone-muted">
                {formatSourceLabel(row.source, language)}
              </span>
            ),
          },
        ]
      : []),
    ...(colSet.has("actorProject")
      ? [
          {
            title: t.columns.actorProject,
            key: "actorProject",
            sorter: true,
            sortOrder: sortOrderFor("actorProject"),
            sortDirections: SORT_DIRECTIONS,
            render: (_: unknown, row: LlmLogItem) => (
              <div className="llml-actor-cell">
                <span className="llml-actor-name">
                  {row.actorName || row.actor || "-"}
                </span>
                <span className="llml-sub-text">
                  {row.projectName || row.projectId || t.platformLayerLabel}
                </span>
              </div>
            ),
          },
        ]
      : []),
    ...(colSet.has("stream")
      ? [
          {
            title: t.columns.stream,
            key: "stream",
            sorter: true,
            sortOrder: sortOrderFor("stream"),
            sortDirections: SORT_DIRECTIONS,
            render: (_: unknown, row: LlmLogItem) => (
              <span className="llml-pill tone-blue">
                {row.stream ? t.typeStream : t.typeSync}
              </span>
            ),
          },
        ]
      : []),
    ...(colSet.has("status")
      ? [
          {
            title: t.columns.status,
            key: "status",
            sorter: true,
            sortOrder: sortOrderFor("status"),
            sortDirections: SORT_DIRECTIONS,
            render: (_: unknown, row: LlmLogItem) => (
              <span
                className={`llml-pill ${row.status === "ok" ? "tone-green" : "tone-red"}`}
              >
                {row.status === "ok" ? t.statusOk : t.statusError}
              </span>
            ),
          },
        ]
      : []),
    ...(colSet.has("tokens")
      ? [
          {
            title: t.columns.tokens,
            key: "tokens",
            sorter: true,
            sortOrder: sortOrderFor("totalTokens"),
            sortDirections: SORT_DIRECTIONS,
            render: (_: unknown, row: LlmLogItem) => (
              <div className="llml-token-cell">
                <div className="llml-token-row">
                  <span
                    className="llml-tok-in"
                    title={t.detailMeta.uncachedInput}
                  >
                    ↓ {formatTokenShort(row.uncachedInputTokens)}
                  </span>
                  <span className="llml-tok-out" title={t.detailMeta.output}>
                    ↑ {formatTokenShort(row.outputTokens)}
                  </span>
                </div>
                {row.cacheReadTokens > 0 || row.cacheWriteTokens > 0 ? (
                  <div
                    className="llml-token-cache"
                    title={t.detailMeta.cacheRead}
                  >
                    <span className="llml-cache-ic" aria-hidden="true">
                      ▤
                    </span>
                    <span>{formatTokenShort(row.cacheReadTokens)}</span>
                    <span className="llml-cache-pct">
                      {row.cacheHitRate.toFixed(0)}%
                    </span>
                  </div>
                ) : null}
              </div>
            ),
          },
        ]
      : []),
    ...(colSet.has("latency")
      ? [
          {
            title: t.columns.latency,
            key: "latency",
            sorter: true,
            sortOrder: sortOrderFor("durationMs"),
            sortDirections: SORT_DIRECTIONS,
            render: (_: unknown, row: LlmLogItem) => (
              <div className="llml-latency-cell">
                <div className="llml-lat-row">
                  <span className="llml-lat-k">{t.ttftLabel}</span>
                  <span className="llml-lat-v is-ttft">
                    {formatDurationSec(row.ttftMs)}
                  </span>
                </div>
                <div className="llml-lat-row">
                  <span className="llml-lat-k">{t.totalDurationLabel}</span>
                  <span className="llml-lat-v is-dur">
                    {formatDurationSec(row.durationMs)}
                  </span>
                </div>
                <div className="llml-lat-row">
                  <span className="llml-lat-k">{t.outputTpsLabel}</span>
                  <span className="llml-lat-v">
                    {row.outputTps > 0
                      ? `${row.outputTps.toFixed(1)} tok/s`
                      : "-"}
                  </span>
                </div>
              </div>
            ),
          },
        ]
      : []),
    ...(colSet.has("time")
      ? [
          {
            title: t.columns.time,
            key: "time",
            sorter: true,
            sortOrder: sortOrderFor("ts"),
            sortDirections: SORT_DIRECTIONS,
            render: (_: unknown, row: LlmLogItem) => (
              <time className="llml-time" dateTime={row.ts}>
                {formatLogTimestamp(row.ts, dateFormat)}
              </time>
            ),
          },
        ]
      : []),
  ];

  const permissionDenied = (!compositionLoading && !canRead) || apiDenied;

  if (permissionDenied) {
    return (
      <div className="page llml" data-page="security-llmlogs">
        <div className="llml-head">
          <h1 className="llml-title">{t.title}</h1>
        </div>
        <Card className="llml-card llml-denied" role="alert">
          <div className="empty">
            <div className="empty-title">{t.permissionDeniedTitle}</div>
            <div className="empty-desc">{t.permissionDeniedDesc}</div>
          </div>
        </Card>
      </div>
    );
  }

  return (
    <div className="page llml" data-page="security-llmlogs">
      <div className="llml-head">
        <h1 className="llml-title">{t.title}</h1>
        <div className="llml-head-controls">
          <div className="llml-time-bar">
            <span className="llml-time-label">{t.timeRangeLabel}</span>
            <Segmented<Exclude<TimePreset, "custom">>
              className="llml-segmented"
              aria-label={t.timeRangeLabel}
              value={filters.preset === "custom" ? undefined : filters.preset}
              options={TIME_PRESETS.map((preset) => ({
                value: preset,
                label: t.presets[preset],
              }))}
              onChange={handleSelectPreset}
            />
            <DatePicker.RangePicker
              className="llml-date-range-picker"
              value={[
                filters.customStart ? dayjs(filters.customStart) : null,
                filters.customEnd ? dayjs(filters.customEnd) : null,
              ]}
              format="YYYY-MM-DD"
              placeholder={[t.dateStartPlaceholder, t.dateEndPlaceholder]}
              onChange={(dates) => {
                const [start, end] = dates ?? [null, null];
                handleCustomDateChange(
                  start ? start.format("YYYY-MM-DD") : "",
                  end ? end.format("YYYY-MM-DD") : "",
                );
              }}
            />
          </div>

          <div className="llml-gran-bar">
            <span className="llml-time-label">{t.granularityLabel}</span>
            <Segmented<TrendGranularity>
              className="llml-segmented"
              aria-label={t.granularityLabel}
              value={filters.granularity}
              options={(["hour", "day"] as const).map((gran) => ({
                value: gran,
                label: t.granularities[gran],
              }))}
              onChange={(value) => updateFilter("granularity", value)}
            />
          </div>
        </div>
      </div>

      {analytics?.degraded || listData?.degraded ? (
        <div className="llml-banner" role="status">
          {t.degradedHint}
        </div>
      ) : null}

      {error ? (
        <div className="llml-error" role="alert">
          <span>{error}</span>
          <Button size="small" onClick={() => setRefreshSeq((n) => n + 1)}>
            {t.retry}
          </Button>
        </div>
      ) : null}

      {/* 4 KPI 汇总卡 */}
      <section className="llml-kpi-grid" aria-label={t.title}>
        <Card className="llml-kpi-card">
          <div className="llml-kpi-ic tone-blue" aria-hidden="true">
            <svg
              viewBox="0 0 24 24"
              fill="none"
              stroke="currentColor"
              strokeWidth="1.8"
            >
              <path d="M4 6h16M4 12h16M4 18h10" strokeLinecap="round" />
            </svg>
          </div>
          <div className="llml-kpi-body">
            <span className="llml-kpi-label">{t.kpiRequests}</span>
            <strong className="llml-kpi-val">
              {(summary?.totalRequests ?? 0).toLocaleString()}
            </strong>
            <span className="llml-kpi-sub">
              {t.kpiRequestsSub(
                summary?.okRequests ?? 0,
                summary?.errorRequests ?? 0,
              )}
            </span>
          </div>
        </Card>

        <Card className="llml-kpi-card">
          <div className="llml-kpi-ic tone-amber" aria-hidden="true">
            <svg
              viewBox="0 0 24 24"
              fill="none"
              stroke="currentColor"
              strokeWidth="1.8"
            >
              <path
                d="M12 3 4 7.5v9L12 21l8-4.5v-9L12 3Z"
                strokeLinejoin="round"
              />
              <path
                d="M12 12 20 7.5M12 12 4 7.5M12 12v9"
                strokeLinejoin="round"
              />
            </svg>
          </div>
          <div className="llml-kpi-body">
            <span className="llml-kpi-label">{t.kpiTokens}</span>
            <strong className="llml-kpi-val">
              {formatTokenShort(summary?.totalTokens ?? 0)}
            </strong>
            <span className="llml-kpi-sub">
              {t.kpiTokensSub(
                formatTokenShort(summary?.uncachedInputTokens ?? 0),
                formatTokenShort(summary?.outputTokens ?? 0),
                formatTokenShort(summary?.cacheReadTokens ?? 0),
              )}
            </span>
          </div>
        </Card>

        <Card className="llml-kpi-card">
          <div className="llml-kpi-ic tone-teal" aria-hidden="true">
            <svg
              viewBox="0 0 24 24"
              fill="none"
              stroke="currentColor"
              strokeWidth="1.8"
            >
              <circle cx="12" cy="12" r="9" />
              <path
                d="M12 7v5l3 2"
                strokeLinecap="round"
                strokeLinejoin="round"
              />
            </svg>
          </div>
          <div className="llml-kpi-body">
            <span className="llml-kpi-label">{t.kpiLatency}</span>
            <strong className="llml-kpi-val">
              {formatDurationSec(summary?.avgDurationMs)}
            </strong>
            <span className="llml-kpi-sub">
              {t.kpiLatencySub(formatDurationSec(summary?.avgTtftMs))}
            </span>
          </div>
        </Card>

        <Card className="llml-kpi-card">
          <div className="llml-kpi-ic tone-green" aria-hidden="true">
            <svg
              viewBox="0 0 24 24"
              fill="none"
              stroke="currentColor"
              strokeWidth="1.8"
            >
              <path
                d="M13 2 4 14h7l-1 8 10-12h-7l0-8Z"
                strokeLinejoin="round"
              />
            </svg>
          </div>
          <div className="llml-kpi-body">
            <span className="llml-kpi-label">{t.kpiCacheHit}</span>
            <strong className="llml-kpi-val">
              {(summary?.cacheHitRate ?? 0).toFixed(1)}%
            </strong>
            <span className="llml-kpi-sub">
              {t.kpiCacheHitSub(summary?.avgOutputTps ?? 0)}
            </span>
          </div>
        </Card>
      </section>

      {/* 2×2 分布与趋势分析 */}
      <div className="llml-charts-grid">
        <LlmDistributionCard
          title={t.distModelTitle}
          items={analytics?.byModel ?? []}
          t={t}
          onPickKey={(key) =>
            updateFilter("model", filters.model === key ? "" : key)
          }
        />
        <LlmDistributionCard
          title={t.distSourceTitle}
          items={analytics?.bySource ?? []}
          formatName={(b) => formatSourceLabel(b.key, language)}
          t={t}
          onPickKey={(key) =>
            updateFilter("source", filters.source === key ? "" : key)
          }
        />
        <LlmDistributionCard
          title={t.distProjectTitle}
          items={analytics?.byProject ?? []}
          formatName={(b) =>
            b.key === "__platform__" ? t.platformLayerLabel : b.label || b.key
          }
          t={t}
          onPickKey={(key) =>
            updateFilter("projectId", filters.projectId === key ? "" : key)
          }
        />
        <LlmTokenTrendCard points={analytics?.trend ?? []} t={t} />
      </div>

      {/* 筛选条与表格工具栏 */}
      <Card className="llml-card llml-table-card">
        <div className="search-toolbar">
          <div className="search-box">
            <div className="select-wrap select-wrap--auto">
              <Select
                className="select"
                aria-label={t.filterModel}
                value={filters.model}
                onChange={(value) => updateFilter("model", value)}
              >
                <Select.Option value="">{`${t.filterModel}：${t.allOption}`}</Select.Option>
                {(opts?.models ?? []).map((m) => (
                  <Select.Option key={m} value={m}>
                    {m}
                  </Select.Option>
                ))}
              </Select>
            </div>

            <div className="select-wrap select-wrap--auto">
              <Select
                className="select"
                aria-label={t.filterSource}
                value={filters.source}
                onChange={(value) => updateFilter("source", value)}
              >
                <Select.Option value="">{`${t.filterSource}：${t.allOption}`}</Select.Option>
                {(opts?.sources ?? []).map((s) => (
                  <Select.Option key={s} value={s}>
                    {formatSourceLabel(s, language)}
                  </Select.Option>
                ))}
              </Select>
            </div>

            <div className="select-wrap select-wrap--auto">
              <Select
                className="select"
                aria-label={t.filterProject}
                value={filters.projectId}
                onChange={(value) => updateFilter("projectId", value)}
              >
                <Select.Option value="">{`${t.filterProject}：${t.allOption}`}</Select.Option>
                <Select.Option value="__platform__">
                  {t.platformLayerLabel}
                </Select.Option>
                {(opts?.projects ?? []).map((p) => (
                  <Select.Option key={p.id} value={p.id}>
                    {p.name}
                  </Select.Option>
                ))}
              </Select>
            </div>

            <div className="select-wrap select-wrap--auto">
              <Select
                className="select"
                aria-label={t.filterEffort}
                value={filters.reasoningLevel}
                onChange={(value) => updateFilter("reasoningLevel", value)}
              >
                <Select.Option value="">{`${t.filterEffort}：${t.allOption}`}</Select.Option>
                {(opts?.reasoningLevels ?? []).map((rl) => (
                  <Select.Option key={rl} value={rl}>
                    {formatReasoningEffort(rl, language)}
                  </Select.Option>
                ))}
              </Select>
            </div>

            <div className="select-wrap select-wrap--auto">
              <Select
                className="select"
                aria-label={t.filterType}
                value={filters.stream}
                onChange={(value) => updateFilter("stream", value)}
              >
                <Select.Option value="">{`${t.filterType}：${t.allOption}`}</Select.Option>
                <Select.Option value="true">{t.typeStream}</Select.Option>
                <Select.Option value="false">{t.typeSync}</Select.Option>
              </Select>
            </div>

            <div className="select-wrap select-wrap--auto">
              <Select
                className="select"
                aria-label={t.filterStatus}
                value={filters.status}
                onChange={(value) => updateFilter("status", value)}
              >
                <Select.Option value="">{`${t.filterStatus}：${t.allOption}`}</Select.Option>
                <Select.Option value="ok">{t.statusOk}</Select.Option>
                <Select.Option value="error">{t.statusError}</Select.Option>
              </Select>
            </div>

            <Input
              className="input"
              prefix={<Search size={15} style={{ color: "var(--text-ph)" }} />}
              value={filters.keyword}
              placeholder={t.keywordPlaceholder}
              aria-label={t.keywordPlaceholder}
              onChange={(event) => updateFilter("keyword", event.target.value)}
            />
          </div>

          <div className="actions">
            <Button
              htmlType="button"
              disabled={loading}
              onClick={() => setRefreshSeq((n) => n + 1)}
            >
              <RefreshCcw size={15} /> {loading ? t.refreshing : t.refresh}
            </Button>
            {hasActiveFilters ? (
              <Button htmlType="button" onClick={handleReset} type="primary">
                {t.reset}
              </Button>
            ) : null}

            <div className="llml-col-menu-wrap" ref={colMenuRef}>
              <Button
                htmlType="button"
                aria-expanded={colMenuOpen}
                onClick={() => setColMenuOpen((prev) => !prev)}
              >
                <AppIcon icon={Settings} size={16} />
                {t.columnSettings}
              </Button>
              {colMenuOpen ? (
                <div
                  className="llml-col-popover"
                  ref={colPanelRef}
                  role="group"
                  aria-label={t.columnSettings}
                >
                  {ALL_LLM_LOG_COLUMNS.map((colKey) => {
                    const checked = colSet.has(colKey);
                    return (
                      <Checkbox
                        key={colKey}
                        className="llml-col-option"
                        checked={checked}
                        onChange={() => toggleColumn(colKey)}
                      >
                        {t.columns[colKey]}
                      </Checkbox>
                    );
                  })}
                  <Button
                    className="llml-col-reset"
                    type="link"
                    size="small"
                    onClick={() => {
                      const next = [...DEFAULT_VISIBLE_COLUMNS];
                      setVisibleCols(next);
                      saveVisibleColumns(next);
                    }}
                  >
                    {t.reset}
                  </Button>
                </div>
              ) : null}
            </div>

            {canRead ? (
              <Button
                htmlType="button"
                disabled={exporting}
                onClick={() => void handleExport()}
                type="primary"
              >
                <Download size={15} /> {exporting ? t.exporting : t.exportCsv}
              </Button>
            ) : null}
          </div>
        </div>
        {/* 明细表格（响应式滚动容器 + 语义可排序表头）：antd Table，排序按钮 / aria-sort / 行键盘访问原样保留 */}
        <div
          className="llml-table-wrap"
          role="region"
          aria-labelledby={tableCaptionId}
          tabIndex={0}
        >
          <Table<LlmLogItem>
            // WHTEST-1487/1519：region 的 aria-labelledby 指回 caption 的 id，明细表区域恢复可达名称。
            caption={
              <span id={tableCaptionId} className="sr-only">
                {t.tableCaption}
              </span>
            }
            className="llml-table"
            rowKey="id"
            columns={llmlColumns}
            dataSource={items}
            pagination={false}
            tableLayout="fixed"
            scroll={{ x: 860, y: 420 }}
            showSorterTooltip={false}
            onChange={(_pagination, _filters, sorter) => handleAntdSort(sorter)}
            /* 行键盘访问（Tab 聚焦 + 回车/空格选中详情）与错误行标记原样保留。 */
            rowClassName={(row) =>
              `llml-row${row.status === "error" ? " is-error" : ""}`
            }
            onRow={(row) =>
              ({
                tabIndex: 0,
                onClick: () => setSelectedRow(row),
                onKeyDown: (event: React.KeyboardEvent) => {
                  if (event.key === "Enter" || event.key === " ") {
                    event.preventDefault();
                    setSelectedRow(row);
                  }
                },
              }) as React.HTMLAttributes<HTMLElement>
            }
            locale={{
              emptyText: loading ? (
                <span />
              ) : (
                <EmptyData
                  variant="plain"
                  title={hasActiveFilters ? t.emptyFilteredTitle : t.emptyTitle}
                  description={t.emptyDesc}
                />
              ),
            }}
          />
        </div>

        {/* 分页脚（全站唯一实现：host/TablePagination 内部复用 Ant Design Pagination）；页码状态仍由本页持有 */}
        <TablePagination
          info={t.pageSummary(totalRows, page, totalPages)}
          current={page}
          total={totalRows}
          pageSize={PAGE_SIZE}
          disabled={loading}
          onChange={(next) => setPage(Math.min(Math.max(1, next), totalPages))}
        />
      </Card>
      <div
        className="sr-only"
        role="status"
        aria-live="polite"
        aria-atomic="true"
      >
        {sortAnnouncement}
      </div>

      {/* 单条请求详情弹窗 */}
      <AppDialog
        open={selectedRow !== null}
        onClose={() => setSelectedRow(null)}
        title={t.detailTitle}
        size="lg"
        footer={
          <>
            {selectedRow?.sessionId ? (
              <Button
                size="small"
                onClick={() => {
                  const sid = selectedRow.sessionId;
                  setSelectedRow(null);
                  navigate(`/chat?session=${encodeURIComponent(sid)}`);
                }}
              >
                {t.openSession}
              </Button>
            ) : null}
            <Button
              size="small"
              type="primary"
              onClick={() => setSelectedRow(null)}
            >
              {t.close}
            </Button>
          </>
        }
      >
        {selectedRow ? (
          <div className="llml-detail">
            <dl className="detail-grid llml-detail-grid">
              <div>
                <dt>{t.detailMeta.model}</dt>
                <dd>{selectedRow.modelName}</dd>
              </div>
              <div>
                <dt>{t.detailMeta.provider}</dt>
                <dd>{selectedRow.provider || "-"}</dd>
              </div>
              <div>
                <dt>{t.detailMeta.reasoning}</dt>
                <dd>
                  {formatReasoningEffort(selectedRow.reasoningLevel, language)}
                </dd>
              </div>
              <div>
                <dt>{t.detailMeta.endpoint}</dt>
                <dd>
                  <code>{selectedRow.endpoint}</code>
                </dd>
              </div>
              <div>
                <dt>{t.detailMeta.source}</dt>
                <dd>{formatSourceLabel(selectedRow.source, language)}</dd>
              </div>
              <div>
                <dt>{t.detailMeta.type}</dt>
                <dd>{selectedRow.stream ? t.typeStream : t.typeSync}</dd>
              </div>
              <div>
                <dt>{t.detailMeta.status}</dt>
                <dd>
                  <span
                    className={`llml-pill ${selectedRow.status === "ok" ? "tone-green" : "tone-red"}`}
                  >
                    {selectedRow.status === "ok" ? t.statusOk : t.statusError}
                  </span>
                </dd>
              </div>
              <div>
                <dt>{t.detailMeta.finishReason}</dt>
                <dd>{selectedRow.finishReason || "-"}</dd>
              </div>
              <div>
                <dt>{t.detailMeta.actor}</dt>
                <dd>{selectedRow.actorName || selectedRow.actor || "-"}</dd>
              </div>
              <div>
                <dt>{t.detailMeta.project}</dt>
                <dd>
                  {selectedRow.projectName ||
                    selectedRow.projectId ||
                    t.platformLayerLabel}
                </dd>
              </div>
              <div>
                <dt>{t.detailMeta.time}</dt>
                <dd>{formatLogTimestamp(selectedRow.ts, dateFormat)}</dd>
              </div>
              <div>
                <dt>{t.detailMeta.id}</dt>
                <dd>
                  <code>{selectedRow.id}</code>
                </dd>
              </div>
              {selectedRow.agentName ? (
                <div>
                  <dt>{t.detailMeta.agent}</dt>
                  <dd>{selectedRow.agentName}</dd>
                </div>
              ) : null}
              {selectedRow.sessionId ? (
                <div>
                  <dt>{t.detailMeta.session}</dt>
                  <dd>
                    <code>{selectedRow.sessionId}</code>
                  </dd>
                </div>
              ) : null}
            </dl>

            <div className="llml-detail-section">
              <h3>{t.detailMeta.tokensTitle}</h3>
              <div className="llml-detail-metrics">
                <div>
                  <span>{t.detailMeta.uncachedInput}</span>
                  <strong>
                    {selectedRow.uncachedInputTokens.toLocaleString()}
                  </strong>
                </div>
                <div>
                  <span>{t.detailMeta.output}</span>
                  <strong>{selectedRow.outputTokens.toLocaleString()}</strong>
                </div>
                <div>
                  <span>{t.detailMeta.cacheRead}</span>
                  <strong>
                    {selectedRow.cacheReadTokens.toLocaleString()}
                  </strong>
                </div>
                <div>
                  <span>{t.detailMeta.cacheWrite}</span>
                  <strong>
                    {selectedRow.cacheWriteTokens.toLocaleString()}
                  </strong>
                </div>
                <div>
                  <span>{t.detailMeta.totalTokens}</span>
                  <strong>{selectedRow.totalTokens.toLocaleString()}</strong>
                </div>
                <div>
                  <span>{t.detailMeta.cacheHitRate}</span>
                  <strong>{selectedRow.cacheHitRate.toFixed(1)}%</strong>
                </div>
              </div>
            </div>

            <div className="llml-detail-section">
              <h3>{t.detailMeta.latencyTitle}</h3>
              <div className="llml-detail-metrics">
                <div>
                  <span>{t.detailMeta.ttft}</span>
                  <strong>{formatDurationSec(selectedRow.ttftMs)}</strong>
                </div>
                <div>
                  <span>{t.detailMeta.duration}</span>
                  <strong>{formatDurationSec(selectedRow.durationMs)}</strong>
                </div>
                <div>
                  <span>{t.detailMeta.outputTps}</span>
                  <strong>
                    {selectedRow.outputTps > 0
                      ? `${selectedRow.outputTps.toFixed(1)} tok/s`
                      : "-"}
                  </strong>
                </div>
              </div>
            </div>

            {selectedRow.errorMessage ? (
              <div className="llml-detail-section">
                <h3>{t.detailMeta.errorTitle}</h3>
                <pre className="llml-detail-error">
                  {selectedRow.errorMessage}
                </pre>
              </div>
            ) : null}
          </div>
        ) : null}
      </AppDialog>

      <Slot id="settings.section" contextData={{ scope: "security-llmlogs" }} />
      <ToastHost items={toast.items} onDismiss={toast.dismiss} />
    </div>
  );
}
