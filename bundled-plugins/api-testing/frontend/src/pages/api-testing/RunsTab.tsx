/**
 * 执行记录页签：执行列表、执行详情（分页结果 + 明细展开）、导出报告 / 取消 / 删除。
 * - 列表有 queued / running 的执行时每 2.5s 原地刷新（document.hidden 放缓到 10s），详情开着不刷；
 * - 详情运行中每 1s 拉一次 runs/get（上一次未回不叠加），到终态停；切走页签两路轮询都停；
 * - 结果行 key 用页内下标（r12 = 第 12 条），翻页时整套展开 / 步骤状态清掉重来；
 * - runs/get 的结果是分页的：每次请求带 resultOffset / resultLimit（列表与结果页都用全局页大小）。
 */
import React, { useEffect, useRef, useState } from "react";
import {
  App as AntdApp,
  Alert,
  Button,
  Segmented,
  Spin,
  Tag,
  Typography,
} from "antd";
import type { MenuProps, TableProps } from "antd";
import {
  ArrowLeft,
  ChevronRight,
  Download,
  Layers,
  RefreshCcw,
  Square,
  Trash2,
  TriangleAlert,
  Check,
  X,
} from "lucide-react";
import { canOpenClone, type TabProps } from "./ApiTestingPage";
import { AppIcon } from "../../components/icon/AppIcon";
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
} from "../../components/table";
import { AppPagination } from "../../components/pagination";
import { EmptyData } from "../../components/empty";
import { useConfirmAction } from "../../components/ConfirmDialog";
import { MethodBadge } from "../../components/badges";
import {
  canWriteLibrary,
  computeScope,
  read,
  resolveError,
  saveExport,
  write,
  type ExportResult,
} from "../../api";
import { useHost } from "../../hooks/useHost";
import { usePluginModalMask } from "../../hooks/usePluginModalMask";
import { getCopy } from "../../i18n";
import {
  DEFAULT_PAGE_SIZE,
  RUN_ACTIVE_STATUSES,
  RUN_LIST_POLL_MS,
  RUN_POLL_HIDDEN_MS,
  RUN_POLL_MS,
} from "../../constants";
import {
  formatDuration,
  formatSize,
  formatTime,
  num,
  parseJson,
  truncate,
} from "../../utils/format";

export interface RunsTabProps extends TabProps {
  openRunId?: string;
}

type MenuAction = Extract<
  NonNullable<MenuProps["items"]>[number],
  { type?: "item" }
>;

// AntDesign.md §4.1：3 个及以下动作平铺为纯文字钮；复用菜单项配置，保证危险 / 禁用 / 回调同源。
const renderInlineMenuAction = (
  item: NonNullable<MenuProps["items"]>[number],
  loading?: boolean,
) => {
  if (!item || !("onClick" in item) || !("key" in item)) return null;
  const action = item as MenuAction;
  return (
    <Button
      key={String(action.key)}
      title={action.title}
      disabled={action.disabled}
      loading={loading}
      variant="text"
      color={action.danger ? "danger" : "default"}
      onClick={(event) => {
        event.stopPropagation();
        action.onClick?.({ key: action.key, domEvent: event } as Parameters<
          NonNullable<MenuAction["onClick"]>
        >[0]);
      }}
    >
      {action.label}
    </Button>
  );
};

/* 执行记录里的执行 / 结果状态统一走 antd Tag + 全局语义类（AntDesign.md §2.4）。 */
type RunStatusTone = "success" | "warning" | "danger" | "accent" | "default";

const RUN_STATUS_TONES: Record<string, RunStatusTone> = {
  done: "success",
  passed: "success",
  approved: "success",
  queued: "warning",
  pending: "warning",
  error: "warning",
  failed: "danger",
  rejected: "danger",
  running: "accent",
  draft: "accent",
};

const renderRunStatusTag = (kind: string, label: React.ReactNode) => {
  const tone = RUN_STATUS_TONES[kind] || "default";
  const color =
    tone === "success"
      ? "success"
      : tone === "warning"
        ? "warning"
        : tone === "danger"
          ? "error"
          : tone === "accent"
            ? "processing"
            : "default";
  return (
    <Tag color={color} className={`status status--${tone}`}>
      {label}
    </Tag>
  );
};

interface RunSummary {
  id: string;
  code?: string;
  name?: string;
  itemCount?: number;
  scenarioCount?: number;
  environmentName?: string;
  total?: number;
  passed?: number;
  failed?: number;
  error?: number;
  status?: string;
  errorMessage?: string | null;
  durationMs?: number;
  versionId?: string;
  createdAt?: string;
  startedAt?: string | null;
  finishedAt?: string | null;
}

interface AssertionRow {
  success?: boolean;
  source?: string;
  property?: string;
  operator?: string;
  expected?: unknown;
  actual?: unknown;
  error?: string;
}

interface RunResult {
  kind?: string;
  id?: string;
  code?: string;
  name?: string;
  status?: string;
  durationMs?: number;
  error?: string;
  request?: {
    method?: string;
    url?: string;
    body?: string;
    headers?: Record<string, unknown>;
  } | null;
  response?: {
    statusCode?: number | string;
    statusText?: string;
    durationMs?: number;
    size?: number;
    body?: string;
    headers?: Record<string, unknown>;
    truncated?: boolean;
  } | null;
  assertions?: AssertionRow[];
  extracts?: { variable?: string; value?: unknown }[];
  hookLogs?: { phase?: string; level?: string; message?: string }[];
  steps?: RunResult[];
  iteration?: {
    index?: number;
    total?: number;
    data?: Record<string, unknown>;
  } | null;
}

type ResultRow = RunResult & { __idx?: number };
type StepRow = RunResult & { __stepKey?: string };

const str = (value: unknown): string =>
  value === null || value === undefined ? "" : String(value);
const hasActiveStatus = (status: string): boolean =>
  RUN_ACTIVE_STATUSES.has(status);

/* 详情筛选条只保留整体口径的三档（WHTEST-2273）：异常 / 其它由行内状态标签承载。 */
const FILTERS = ["", "passed", "failed"] as const;
type ResultFilter = (typeof FILTERS)[number];

/* ---------- 响应体 JSON 美化 ---------- */

const JSON_TOKEN =
  /("(?:\\.|[^"\\])*")(\s*:)?|\b(true|false|null)\b|(-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)|([{}[\],])/g;
const HIGHLIGHT_MAX_CHARS = 300000;

function isJsonText(text: string): boolean {
  const head = text.trim()[0];
  return head === "{" || head === "[";
}

function prettyJson(text: string): string | null {
  if (!isJsonText(text)) return null;
  const loaded = parseJson(text);
  if (loaded === undefined) return null;
  try {
    return JSON.stringify(loaded, null, 2);
  } catch {
    return null;
  }
}

function jsonSpans(text: string): React.ReactNode[] {
  const out: React.ReactNode[] = [];
  let last = 0;
  let i = 0;
  JSON_TOKEN.lastIndex = 0;
  let m = JSON_TOKEN.exec(text);
  while (m !== null) {
    if (m.index > last) out.push(text.slice(last, m.index));
    if (m[1]) {
      if (m[2]) {
        out.push(
          <span key={`k${i}`} className="at-j-key">
            {m[1]}
          </span>,
        );
        out.push(m[2]);
      } else {
        out.push(
          <span key={`s${i}`} className="at-j-str">
            {m[1]}
          </span>,
        );
      }
    } else if (m[3]) {
      out.push(
        <span
          key={`l${i}`}
          className={m[3] === "null" ? "at-j-null" : "at-j-lit"}
        >
          {m[3]}
        </span>,
      );
    } else if (m[4]) {
      out.push(
        <span key={`n${i}`} className="at-j-num">
          {m[4]}
        </span>,
      );
    } else if (m[5]) {
      out.push(m[5]);
    }
    last = m.index + m[0].length;
    i += 1;
    m = JSON_TOKEN.exec(text);
  }
  if (last < text.length) out.push(text.slice(last));
  return out;
}

function statusCodeClass(code: unknown): string {
  const n = Number(code);
  if (code === null || code === undefined || code === "" || !Number.isFinite(n))
    return "is-none";
  if (n < 300) return "is-ok";
  if (n < 400) return "is-warn";
  return "is-err";
}

function displayValue(value: unknown): string {
  if (value === null || value === undefined || value === "") return "—";
  if (typeof value === "string") return value;
  try {
    return JSON.stringify(value);
  } catch {
    return String(value);
  }
}

function assertionCountOf(r: RunResult): [number, number] {
  const assertions = Array.isArray(r.assertions) ? r.assertions : [];
  return [assertions.filter((a) => a && a.success).length, assertions.length];
}

export function RunsTab({
  active,
  revision,
  scopeKey,
  afterWrite,
  openClone,
  openRunId,
  onSwitchTab,
}: RunsTabProps) {
  const host = useHost();
  const t = getCopy(host.lang);
  const { message } = AntdApp.useApp();
  const { dialog: confirmDialog, ask: confirmAsk } = useConfirmAction();
  usePluginModalMask(true);

  /* ---------- 列表状态 ---------- */
  const [items, setItems] = useState<RunSummary[]>([]);
  const [total, setTotal] = useState(0);
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState(DEFAULT_PAGE_SIZE);
  const [sort, setSort] = useState<TableSortState>(DEFAULT_TABLE_SORT);
  const [listLoading, setListLoading] = useState(false);
  const [loaded, setLoaded] = useState(false);
  const [listError, setListError] = useState("");

  /* ---------- 详情状态 ---------- */
  const [detailId, setDetailId] = useState("");
  const [detailItem, setDetailItem] = useState<RunSummary | null>(null);
  const [results, setResults] = useState<RunResult[]>([]);
  const [resultOffset, setResultOffset] = useState(0);
  const [resultPageSize, setResultPageSize] = useState(DEFAULT_PAGE_SIZE);
  const [resultsTotal, setResultsTotal] = useState(0);
  const [nextResultOffset, setNextResultOffset] = useState<number | null>(null);
  const [detailLoading, setDetailLoading] = useState(false);
  const [detailError, setDetailError] = useState("");
  const [filter, setFilter] = useState<ResultFilter>("");
  const [expanded, setExpanded] = useState<ReadonlySet<string>>(new Set());
  const [stepOpen, setStepOpen] = useState<ReadonlySet<string>>(new Set());
  const [tabs, setTabs] = useState<Record<string, "body" | "headers">>({});
  const [exportingId, setExportingId] = useState("");

  /* ---------- refs ---------- */
  const listSeqRef = useRef(0);
  const detailSeqRef = useRef(0);
  const pageRef = useRef(1);
  const pageSizeRef = useRef(DEFAULT_PAGE_SIZE);
  const sortRef = useRef<TableSortState>(DEFAULT_TABLE_SORT);
  sortRef.current = sort;
  const loadedRef = useRef(false);
  const staleRef = useRef(false);
  const itemsRef = useRef<RunSummary[]>([]);
  const listLoadingRef = useRef(false);
  const listTimerRef = useRef<number | null>(null);
  const activeRef = useRef(active);

  const detailIdRef = useRef("");
  const detailItemRef = useRef<RunSummary | null>(null);
  const detailLoadingRef = useRef(false);
  const offsetRef = useRef(0);
  const resultPageSizeRef = useRef(DEFAULT_PAGE_SIZE);
  const detailTimerRef = useRef<number | null>(null);
  const exportingRef = useRef(false);

  const scopeKeyRef = useRef(scopeKey);
  const revisionRef = useRef(revision);
  const openRunIdRef = useRef("");

  const runStatusLabel = (status: unknown): string => {
    const key = str(status);
    return (t.runStatusLabels as Record<string, string>)[key] || key || "—";
  };
  const resultStatusLabel = (status: unknown): string => {
    const key = str(status);
    return (t.resultStatusLabels as Record<string, string>)[key] || key || "—";
  };
  const compositionText = (item: RunSummary | null): string => {
    if (!item) return "";
    const tests = Number(item.itemCount) || 0;
    const scenarios = Number(item.scenarioCount) || 0;
    if (!tests && !scenarios) return "";
    return t.runComposition(tests, scenarios);
  };
  const versionNameOf = (versionId: string): string =>
    (host.versions || []).find((v) => v && v.id === versionId)?.name || "";
  const writable = Boolean(host.canWrite && canWriteLibrary());

  /* ---------- 列表 ---------- */

  function stopListPoll(): void {
    if (listTimerRef.current !== null) {
      window.clearInterval(listTimerRef.current);
      listTimerRef.current = null;
    }
  }

  function stopDetailPoll(): void {
    if (detailTimerRef.current !== null) {
      window.clearInterval(detailTimerRef.current);
      detailTimerRef.current = null;
    }
  }

  function armListPoll(): void {
    stopListPoll();
    if (!activeRef.current) return;
    if (detailIdRef.current) return;
    if (!itemsRef.current.some((item) => hasActiveStatus(str(item.status))))
      return;
    const delay = document.hidden ? RUN_POLL_HIDDEN_MS : RUN_LIST_POLL_MS;
    listTimerRef.current = window.setInterval(() => {
      if (detailIdRef.current) {
        stopListPoll();
        return;
      }
      if (listLoadingRef.current || staleRef.current || !loadedRef.current)
        return;
      void load();
    }, delay);
  }

  async function load(): Promise<void> {
    const seq = ++listSeqRef.current;
    listLoadingRef.current = true;
    setListLoading(true);
    setListError("");
    try {
      const res = (await read("runs/list", {
        page: pageRef.current,
        pageSize: pageSizeRef.current,
        ...sortParams(sortRef.current),
      })) as {
        items?: unknown;
        total?: unknown;
        page?: unknown;
      } | null;
      if (seq !== listSeqRef.current) return;
      const rows = (
        Array.isArray(res?.items) ? (res.items as unknown[]) : []
      ).filter((item): item is RunSummary =>
        Boolean(item && typeof item === "object" && (item as RunSummary).id),
      );
      const rawTotal = Number(res?.total) || 0;
      const rawPage = Number(res?.page) || pageRef.current;
      itemsRef.current = rows;
      setItems(rows);
      setTotal(rawTotal);
      setPage(rawPage);
      pageRef.current = rawPage;
      loadedRef.current = true;
      setLoaded(true);
      staleRef.current = false;
      if (!rows.length && rawPage > 1) {
        const fallback = Math.max(1, Math.ceil(rawTotal / pageSizeRef.current));
        pageRef.current = fallback;
        setPage(fallback);
        void load();
        return;
      }
      armListPoll();
    } catch (err) {
      if (seq !== listSeqRef.current) return;
      setListError(resolveError(err) || t.errUnknown);
      loadedRef.current = true;
      setLoaded(true);
    } finally {
      if (seq === listSeqRef.current) {
        listLoadingRef.current = false;
        setListLoading(false);
      }
    }
  }

  function goPage(next: number): void {
    pageRef.current = next;
    setPage(next);
    void load();
  }

  function applyPageSize(next: number): void {
    pageSizeRef.current = next;
    setPageSize(next);
    goPage(1);
  }

  function changeSort(sorter: unknown): void {
    const next = tableSortFromChange(sorter);
    if (next.key === sortRef.current.key && next.dir === sortRef.current.dir)
      return;
    sortRef.current = next;
    setSort(next);
    goPage(1);
  }

  /* ---------- 详情 ---------- */

  function armDetailPoll(): void {
    stopDetailPoll();
    if (!activeRef.current) return;
    const delay = document.hidden ? RUN_POLL_HIDDEN_MS : RUN_POLL_MS;
    detailTimerRef.current = window.setInterval(() => {
      if (!detailIdRef.current) {
        stopDetailPoll();
        return;
      }
      if (detailLoadingRef.current) return;
      void pollDetail();
    }, delay);
  }

  function syncDetailPoll(): void {
    const item = detailItemRef.current;
    if (detailIdRef.current && item && hasActiveStatus(str(item.status)))
      armDetailPoll();
    else stopDetailPoll();
  }

  async function pollDetail(): Promise<void> {
    await fetchDetail(false);
    syncDetailPoll();
  }

  function resetDetailState(): void {
    detailSeqRef.current += 1;
    stopDetailPoll();
    detailIdRef.current = "";
    detailItemRef.current = null;
    detailLoadingRef.current = false;
    offsetRef.current = 0;
    setDetailId("");
    setDetailItem(null);
    setResults([]);
    setResultOffset(0);
    setResultsTotal(0);
    setNextResultOffset(null);
    setDetailLoading(false);
    setDetailError("");
    setFilter("");
    setExpanded(new Set());
    setStepOpen(new Set());
    setTabs({});
  }

  async function fetchDetail(initial: boolean): Promise<void> {
    const id = detailIdRef.current;
    if (!id) return;
    const seq = ++detailSeqRef.current;
    detailLoadingRef.current = true;
    setDetailLoading(true);
    try {
      const res = (await read("runs/get", {
        id,
        resultOffset: offsetRef.current,
        resultLimit: resultPageSizeRef.current,
      })) as {
        item?: unknown;
        resultsTotal?: unknown;
        resultsTruncated?: unknown;
        nextResultOffset?: unknown;
      } | null;
      if (seq !== detailSeqRef.current) return;
      const rawItem =
        res && typeof res.item === "object" && res.item !== null
          ? (res.item as Record<string, unknown>)
          : {};
      const rows = (
        Array.isArray(rawItem.results) ? (rawItem.results as unknown[]) : []
      ).filter((row): row is RunResult =>
        Boolean(row && typeof row === "object"),
      );
      const rawTotal = Number(res?.resultsTotal);
      const summary = {
        ...rawItem,
        results: undefined,
      } as unknown as RunSummary;
      detailItemRef.current = summary;
      detailItemRef.current = summary;
      setDetailItem(summary);
      setResults(rows);
      setResultsTotal(Number.isFinite(rawTotal) ? rawTotal : rows.length);
      const rawNext = res?.nextResultOffset;
      setNextResultOffset(
        rawNext !== null &&
          rawNext !== undefined &&
          Number.isFinite(Number(rawNext))
          ? Number(rawNext)
          : null,
      );
      setDetailError("");
    } catch (err) {
      if (seq !== detailSeqRef.current) return;
      if (!detailItemRef.current)
        setDetailError(resolveError(err) || t.errUnknown);
      else if (initial) message.error(resolveError(err) || t.errUnknown);
    } finally {
      if (seq === detailSeqRef.current) {
        detailLoadingRef.current = false;
        setDetailLoading(false);
      }
    }
  }

  async function openDetail(id: string): Promise<void> {
    stopListPoll();
    resetDetailState();
    detailIdRef.current = id;
    setDetailId(id);
    void (async () => {
      await fetchDetail(true);
      syncDetailPoll();
    })();
  }

  function closeDetail(): void {
    resetDetailState();
    void load();
  }

  function changeResultPage(nextOffset: number): void {
    stopDetailPoll();
    const next = Math.max(0, nextOffset);
    offsetRef.current = next;
    setResultOffset(next);
    setResults([]);
    setExpanded(new Set());
    setStepOpen(new Set());
    setTabs({});
    void (async () => {
      await fetchDetail(false);
      syncDetailPoll();
    })();
  }

  /* ---------- 导出 / 取消 / 删除 ---------- */

  async function exportReport(item: RunSummary): Promise<void> {
    if (exportingRef.current || !item) return;
    exportingRef.current = true;
    setExportingId(item.id);
    try {
      const res = (await read("exports/run", {
        runId: item.id,
        versionName: versionNameOf(str(item.versionId)) || undefined,
        projectName: host.projectName || undefined,
        language: host.lang,
      })) as ExportResult | null;
      const saved = await saveExport(res);
      if (saved && saved.truncated)
        message.warning(
          t.exportTruncated(num(saved.exported), num(saved.total)),
        );
    } catch (err) {
      message.error(resolveError(err) || t.errUnknown);
    } finally {
      exportingRef.current = false;
      setExportingId("");
    }
  }

  async function cancelRun(runId: string): Promise<void> {
    try {
      await write("runs/cancel", { runId });
      message.info(t.cancelRequested);
      if (detailIdRef.current === runId && !detailLoadingRef.current)
        void pollDetail();
    } catch (err) {
      message.error(resolveError(err) || t.errUnknown);
    }
  }

  function removeRun(item: RunSummary, fromDetail: boolean): void {
    void confirmAsk({
      title: t.runDeleteTitle,
      message: t.runDeleteMsg(str(item.code)),
      confirmLabel: t.actionDelete,
      cancelLabel: t.cancel,
    }).then(async (ok) => {
      if (!ok) return;
      try {
        await write("runs/delete", { runId: item.id });
        message.success(t.deleted);
        const rest = itemsRef.current.filter((row) => row.id !== item.id);
        itemsRef.current = rest;
        setItems(rest);
        setTotal((prev) => Math.max(0, prev - 1));
        if (fromDetail) closeDetail();
        else void load();
        afterWrite("runs");
      } catch (err) {
        message.error(resolveError(err) || t.errUnknown);
      }
    });
  }

  /* ---------- 结果表辅助 ---------- */

  function matchFilter(r: RunResult): boolean {
    if (!filter) return true;
    return str(r.status) === filter;
  }

  function filterCount(key: ResultFilter): number {
    if (!detailItem) return 0;
    const totalCount = Number(detailItem.total) || 0;
    const known = {
      passed: Number(detailItem.passed) || 0,
      failed: Number(detailItem.failed) || 0,
    };
    if (key === "") return totalCount;
    return known[key];
  }

  function toggleExpand(key: string): void {
    setExpanded((prev) => {
      const next = new Set(prev);
      if (next.has(key)) next.delete(key);
      else next.add(key);
      return next;
    });
  }

  function toggleStep(key: string): void {
    setStepOpen((prev) => {
      const next = new Set(prev);
      if (next.has(key)) next.delete(key);
      else next.add(key);
      return next;
    });
  }

  function setDetailTab(scope: string, name: "body" | "headers"): void {
    setTabs((prev) => ({ ...prev, [scope]: name }));
  }

  /* ---------- 生命周期接线 ---------- */

  useEffect(() => {
    activeRef.current = active;
    if (!active) {
      stopListPoll();
      stopDetailPoll();
      return;
    }
    const scopeChanged = scopeKeyRef.current !== scopeKey;
    const revisionChanged = revisionRef.current !== revision;
    scopeKeyRef.current = scopeKey;
    revisionRef.current = revision;
    if (scopeChanged) {
      pageRef.current = 1;
      setPage(1);
      loadedRef.current = false;
      setLoaded(false);
      itemsRef.current = [];
      setItems([]);
      resetDetailState();
    }
    if (detailIdRef.current) {
      if (!detailLoadingRef.current) void pollDetail();
      else armDetailPoll();
      return;
    }
    if (
      scopeChanged ||
      revisionChanged ||
      !loadedRef.current ||
      staleRef.current
    )
      void load();
    else if (itemsRef.current.some((item) => hasActiveStatus(str(item.status))))
      armListPoll();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [active, revision, scopeKey]);

  useEffect(() => {
    if (!openRunId || openRunIdRef.current === openRunId) return;
    openRunIdRef.current = openRunId;
    void openDetail(openRunId);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [openRunId]);

  useEffect(() => {
    const onVisibility = (): void => {
      if (!activeRef.current) return;
      if (detailIdRef.current) {
        const item = detailItemRef.current;
        if (item && hasActiveStatus(str(item.status))) armDetailPoll();
        return;
      }
      if (itemsRef.current.some((item) => hasActiveStatus(str(item.status))))
        armListPoll();
    };
    document.addEventListener("visibilitychange", onVisibility);
    return () => document.removeEventListener("visibilitychange", onVisibility);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  useEffect(
    () => () => {
      if (listTimerRef.current !== null)
        window.clearInterval(listTimerRef.current);
      if (detailTimerRef.current !== null)
        window.clearInterval(detailTimerRef.current);
    },
    [],
  );

  /* ---------- 渲染数据 ---------- */

  const status = str(detailItem?.status);
  const isActiveRun = hasActiveStatus(status);
  const detailTotal = Number(detailItem?.total) || 0;
  const detailPassed = Number(detailItem?.passed) || 0;
  const detailFailed = Number(detailItem?.failed) || 0;
  const done = Math.min(resultsTotal, detailTotal);
  const progressPct = detailTotal
    ? (done / detailTotal) * 100
    : isActiveRun
      ? 0
      : 100;
  const passRate = detailTotal
    ? Math.round((detailPassed * 100) / detailTotal)
    : 0;
  const detailMeta = detailItem
    ? [
        `${t.colEnv} ${str(detailItem.environmentName) || "—"}`,
        detailItem.startedAt
          ? `${t.startedAt} ${formatTime(detailItem.startedAt, true)}`
          : "",
        detailItem.finishedAt
          ? `${t.finishedAt} ${formatTime(detailItem.finishedAt, true)}`
          : "",
      ]
        .filter(Boolean)
        .join(" · ")
    : "";

  const pages = Math.max(
    1,
    Math.ceil(Math.max(0, total) / pageSizeRef.current),
  );
  const hasRows = items.length > 0;
  const resultFrom = resultsTotal
    ? Math.min(resultOffset + 1, resultsTotal)
    : 0;
  const resultTo = Math.min(resultsTotal, resultOffset + results.length);
  const resultPage = Math.floor(resultOffset / resultPageSizeRef.current) + 1;

  function renderExecResult(item: RunSummary): React.ReactNode {
    const totalCount = Number(item.total) || 0;
    const passed = Number(item.passed) || 0;
    const failed = Number(item.failed) || 0;
    const error = Number(item.error) || 0;
    const title = `${t.passed} ${passed} · ${t.failed} ${failed} · ${t.error} ${error} · ${t.total} ${totalCount}`;
    // 「执行结果」列：成功数 / 总数两个数（悬浮明细保留通过 / 失败 / 异常 / 总数口径）。
    const passPct = totalCount
      ? Math.max(0, Math.min(100, (passed / totalCount) * 100))
      : 0;
    return (
      <span className="at-ratio" title={title}>
        <span className="at-ratio-bar" aria-hidden="true">
          <i style={{ width: `${passPct}%` }} />
        </span>
        <span className="at-num at-ratio-text">
          {passed} / {totalCount}
        </span>
      </span>
    );
  }

  function renderVersionTag(versionId: string): React.ReactNode {
    if (!versionId || computeScope() === "current") return null;
    const name = versionNameOf(versionId);
    if (!name) return null;
    return (
      <div className="at-ver" title={name}>
        {name}
      </div>
    );
  }

  const listColumns: TableProps<RunSummary>["columns"] = [
    {
      title: t.colCode,
      dataIndex: "code",
      width: 136,
      ...serverSorter("code", sort),
      render: (_: unknown, item) => (
        <div className="at-column">
          <div className="at-title-code">{str(item.code)}</div>
          {renderVersionTag(str(item.versionId))}
        </div>
      ),
    },
    {
      title: t.colName,
      dataIndex: "name",
      ellipsis: true,
      ...serverSorter("name", sort),
      render: (_: unknown, item) => (
        // 名称列主行做成链接（WHTEST-2413 与 UI 自动化执行记录统一）；行点击本就打开详情，
        // 链接目标一致，行 onRow 对 <a> 目标已豁免，不会双触发。
        <div className="at-cell-main">
          <span className="at-cell-title at-ellipsis" title={str(item.name)}>
            <Typography.Link onClick={() => void openDetail(item.id)}>
              {str(item.name)}
            </Typography.Link>
          </span>
          {compositionText(item) ? (
            <div className="at-cell-sub">{compositionText(item)}</div>
          ) : null}
        </div>
      ),
    },
    {
      title: t.colEnv,
      dataIndex: "environmentName",
      width: 160,
      responsive: ["lg"],
      ellipsis: true,
      ...serverSorter("environmentName", sort),
      render: (value: unknown) => (
        <span title={str(value)}>{str(value) || "—"}</span>
      ),
    },
    {
      title: t.colStatus,
      dataIndex: "status",
      width: 140,
      ...serverSorter("status", sort),
      render: (_: unknown, item) => (
        <span className="at-row">
          {renderRunStatusTag(str(item.status), runStatusLabel(item.status))}
          {hasActiveStatus(str(item.status)) ? <Spin size="small" /> : null}
        </span>
      ),
    },
    {
      // 「执行结果」列：成功数 / 总数两个数；列序与 UI 自动化执行记录统一
      // （编号 / 名称 / 环境 / 状态 / 执行结果 / 耗时 / 时间 / 操作）。
      title: t.colExecResult,
      width: 200,
      ...serverSorter("total", sort),
      render: (_: unknown, item) => renderExecResult(item),
    },
    {
      title: t.colDuration,
      dataIndex: "durationMs",
      width: 126,
      responsive: ["md"],
      ...serverSorter("durationMs", sort),
      render: (value: unknown) => (
        <span className="at-num">{formatDuration(value)}</span>
      ),
    },
    {
      title: t.colTime,
      dataIndex: "createdAt",
      width: 156,
      responsive: ["lg"],
      ...serverSorter("createdAt", sort),
      render: (value: unknown) => <span>{formatTime(value)}</span>,
    },
    {
      title: t.colActions,
      key: "actions",
      width: 320,
      align: "center",
      render: (_: unknown, item) => {
        const rowActive = hasActiveStatus(str(item.status));
        // 内联按钮渲染要求每项带 onClick（WHTEST-2361：曾因漏挂导致操作列整列空白）。
        const menuItems: NonNullable<MenuProps["items"]> = [
          {
            key: "view",
            label: t.actionView,
            onClick: () => void openDetail(item.id),
          },
          {
            key: "export",
            label: exportingId ? (
              <span title={t.actionExportReport}>{t.actionExportReport}</span>
            ) : (
              t.actionExportReport
            ),
            disabled: Boolean(exportingId),
            onClick: () => void exportReport(item),
          },
          rowActive
            ? {
                key: "cancel",
                label: writable ? (
                  t.actionCancelRun
                ) : (
                  <span title={t.versionRequired}>{t.actionCancelRun}</span>
                ),
                disabled: !writable,
                onClick: () => void cancelRun(item.id),
              }
            : {
                key: "delete",
                label: writable ? (
                  t.actionDelete
                ) : (
                  <span title={t.versionRequired}>{t.actionDelete}</span>
                ),
                danger: true,
                disabled: !writable,
                onClick: () => removeRun(item, false),
              },
        ];
        // 固定 3 个动作：按新规范平铺，不再每次多点一层「更多」。
        return (
          <span className="at-row" onClick={(event) => event.stopPropagation()}>
            {menuItems.map((action) =>
              renderInlineMenuAction(
                action,
                exportingId === item.id && action?.key === "export",
              ),
            )}
          </span>
        );
      },
    },
  ];

  /* ---------- 结果明细 ---------- */

  function renderSubtabs(
    scope: string,
    current: "body" | "headers",
  ): React.ReactNode {
    return (
      <Segmented<"body" | "headers">
        aria-label={t.colBody}
        value={current}
        options={[
          { value: "body", label: t.colBody },
          { value: "headers", label: t.colHeadersTab },
        ]}
        onChange={(next) => setDetailTab(scope, next)}
      />
    );
  }

  function renderHeaders(headers: unknown): React.ReactNode {
    const entries = Object.entries(
      headers && typeof headers === "object"
        ? (headers as Record<string, unknown>)
        : {},
    ).filter(([name]) => str(name));
    if (!entries.length) return null;
    return (
      <>
        {entries.map(([name, value]) => (
          <div key={name} className="at-hrow" role="row">
            <span className="at-hname">{name}</span>
            <span className="at-hvalue">{str(value)}</span>
          </div>
        ))}
      </>
    );
  }

  function renderStatusLine(
    resp: NonNullable<RunResult["response"]>,
  ): React.ReactNode {
    const label =
      resp.statusCode === null ||
      resp.statusCode === undefined ||
      resp.statusCode === ""
        ? "—"
        : String(resp.statusCode);
    return (
      <span className="at-resp-status">
        <b className={`at-status-code ${statusCodeClass(resp.statusCode)}`}>
          {label}
        </b>
        {str(resp.statusText) ? (
          <span className="at-status-text at-ellipsis">
            {str(resp.statusText)}
          </span>
        ) : null}
        <span className="at-meta">{formatDuration(resp.durationMs)}</span>
        <span className="at-meta">{formatSize(resp.size)}</span>
      </span>
    );
  }

  const assertionColumns: TableProps<AssertionRow>["columns"] = [
    {
      title: "",
      key: "mark",
      width: 36,
      align: "center",
      sorter: numberSorter<AssertionRow>((row) => (row.success ? 1 : 0)),
      render: (_: unknown, a) =>
        a.success ? (
          <AppIcon
            icon={Check}
            size={14}
            style={{ color: "var(--success-ink)" }}
          />
        ) : (
          <AppIcon icon={X} size={14} style={{ color: "var(--danger)" }} />
        ),
    },
    {
      title: t.colSource,
      dataIndex: "source",
      sorter: textSorter<AssertionRow>(
        (row) =>
          (t.sourceLabels as Record<string, string>)[str(row.source)] ||
          str(row.source),
      ),
      render: (v: unknown) =>
        (t.sourceLabels as Record<string, string>)[str(v)] || str(v),
    },
    {
      title: t.colProperty,
      dataIndex: "property",
      sorter: textSorter<AssertionRow>((row) => str(row.property)),
      render: (v: unknown) => <span className="at-mono">{str(v) || "—"}</span>,
    },
    {
      title: t.colOperator,
      dataIndex: "operator",
      sorter: textSorter<AssertionRow>(
        (row) =>
          (t.operatorLabels as Record<string, string>)[str(row.operator)] ||
          str(row.operator),
      ),
      render: (v: unknown) =>
        (t.operatorLabels as Record<string, string>)[str(v)] || str(v),
    },
    {
      title: t.colExpected,
      dataIndex: "expected",
      sorter: textSorter<AssertionRow>((row) => displayValue(row.expected)),
      render: (v: unknown) => (
        <span className="at-mono">{truncate(displayValue(v), 200)}</span>
      ),
    },
    {
      title: t.colActual,
      dataIndex: "actual",
      sorter: textSorter<AssertionRow>((row) => displayValue(row.actual)),
      render: (v: unknown) => (
        <span className="at-mono">{truncate(displayValue(v), 200)}</span>
      ),
    },
    {
      title: t.colResult,
      key: "assertResult",
      ellipsis: true,
      sorter: numberSorter<AssertionRow>((row) => (row.success ? 1 : 0)),
      // WHTEST-2094：结果列显成功/失败（此前绑定 error 字段，成功时恒显示「—」）；失败原因随行补充。
      render: (_: unknown, a) => (
        <span className="at-row">
          {renderRunStatusTag(
            a.success ? "passed" : "failed",
            resultStatusLabel(a.success ? "passed" : "failed"),
          )}
          {str(a.error) ? (
            <span title={str(a.error)}>{str(a.error)}</span>
          ) : null}
        </span>
      ),
    },
  ];

  function renderAssertionTable(assertions: AssertionRow[]): React.ReactNode {
    return (
      <div className="at-table-wrap--inner">
        <AppTable<AssertionRow>
          rowKey={(_, index) => `assert-${index}`}
          columns={assertionColumns}
          dataSource={assertions}
          pagination={false}
          scroll={{ x: "max-content" }}
        />
      </div>
    );
  }

  function renderHookLogs(
    hookLogs: NonNullable<RunResult["hookLogs"]>,
  ): React.ReactNode {
    const lines = hookLogs
      .filter((entry) => entry && typeof entry === "object")
      .map((entry, i) => {
        const phase =
          entry.phase === "pre"
            ? t.colPreHooks
            : entry.phase === "post"
              ? t.colPostHooks
              : "";
        const level = ["info", "warn", "error"].includes(str(entry.level))
          ? str(entry.level)
          : "log";
        const text = `${phase ? `[${phase}] ` : ""}${str(entry.message)}`;
        return (
          <div key={i} className={`at-log-line at-log-line--${level}`}>
            {text}
          </div>
        );
      });
    return lines.length ? <div className="at-hook-logs">{lines}</div> : null;
  }

  function resultColumns(): TableProps<ResultRow>["columns"] {
    return [
      {
        title: t.methodLabel,
        key: "method",
        width: 106,
        sorter: textSorter<ResultRow>((row) => str(row.request?.method)),
        render: (_: unknown, r) =>
          str(r.kind) === "scenario" ? (
            <span
              className="at-kind"
              title={t.kindScenario(
                (Array.isArray(r.steps) ? r.steps : []).length,
              )}
            >
              <AppIcon icon={Layers} size={16} />
            </span>
          ) : (
            <MethodBadge method={str(r.request?.method)} />
          ),
      },
      {
        title: t.colName,
        dataIndex: "name",
        ellipsis: true,
        sorter: textSorter<ResultRow>((row) => str(row.name)),
        render: (_: unknown, r) => {
          const isScenario = str(r.kind) === "scenario";
          const steps = (Array.isArray(r.steps) ? r.steps : []).filter(
            (step) => step && typeof step === "object",
          );
          const iteration =
            r.iteration && typeof r.iteration === "object" ? r.iteration : null;
          return (
            <>
              <div className="at-cell-title at-ellipsis" title={str(r.name)}>
                {str(r.name) || "—"}
              </div>
              <div className="at-cell-sub at-ellipsis">
                {r.code ? <span className="at-code">{str(r.code)}</span> : null}
                {isScenario ? (
                  <span className="at-muted">
                    {t.kindScenario(steps.length)}
                  </span>
                ) : null}
                {iteration ? (
                  <span className="at-tag">
                    {t.runIteration(num(iteration.index), num(iteration.total))}
                  </span>
                ) : null}
                {r.error ? (
                  <span className="at-err" title={str(r.error)}>
                    {str(r.error)}
                  </span>
                ) : null}
              </div>
            </>
          );
        },
      },
      {
        title: t.colStatus,
        dataIndex: "status",
        width: 112,
        sorter: textSorter<ResultRow>((row) => str(row.status)),
        render: (v: unknown, r) => {
          // 无（启用）断言的「通过」显示为「未校验」（WHTEST-2124）：无断言的 2xx 执行没有
          // 校验依据，绿色「通过」会误导排查；非 2xx 已由执行引擎判 failed（WHTEST-2151
          // 统一口径），这里兜住 2xx 无断言行与改动前的旧历史行。
          const unchecked = str(v) === "passed" && assertionCountOf(r)[1] === 0;
          return renderRunStatusTag(
            unchecked ? "neutral" : str(v),
            unchecked ? t.resultStatusLabels.unchecked : resultStatusLabel(v),
          );
        },
      },
      {
        title: t.colStatusCode,
        key: "scode",
        width: 104,
        sorter: numberSorter<ResultRow>((row) => row.response?.statusCode),
        render: (_: unknown, r) => {
          const code = r.response ? r.response.statusCode : null;
          return statusCodeClass(code) === "is-none" ? (
            <span className="at-muted">—</span>
          ) : (
            <b className={`at-status-code ${statusCodeClass(code)}`}>
              {str(code)}
            </b>
          );
        },
      },
      {
        title: t.colDuration,
        dataIndex: "durationMs",
        width: 100,
        responsive: ["lg"],
        sorter: numberSorter<ResultRow>((row) => row.durationMs),
        render: (v: unknown) => (
          <span className="at-num">{formatDuration(v)}</span>
        ),
      },
      {
        title: t.colAssertions,
        key: "assert",
        width: 112,
        responsive: ["lg"],
        align: "right",
        sorter: numberSorter<ResultRow>((row) => {
          const [, all] = assertionCountOf(row);
          return all;
        }),
        render: (_: unknown, r) => {
          const [ok, all] = assertionCountOf(r);
          return <span className="at-num">{all ? `${ok} / ${all}` : "—"}</span>;
        },
      },
    ];
  }

  function renderSteps(r: RunResult, scope: string): React.ReactNode {
    const steps = (Array.isArray(r.steps) ? r.steps : []).filter(
      (step) => step && typeof step === "object",
    );
    if (!steps.length) return null;
    const stepRows: StepRow[] = steps.map((step, i) => ({
      ...step,
      __stepKey: `${scope}s${i}`,
    }));
    return (
      <section className="at-detail-box">
        <h4 className="at-detail-title">
          {t.stepsTitle}
          <span className="at-count">{steps.length}</span>
        </h4>
        <div className="at-table-wrap--inner">
          <AppTable<StepRow>
            rowKey={(row) => row.__stepKey || ""}
            columns={resultColumns() as TableProps<StepRow>["columns"]}
            dataSource={stepRows}
            pagination={false}
            scroll={{ x: "max-content" }}
            expandable={{
              expandedRowKeys: stepRows
                .filter((row) => stepOpen.has(row.__stepKey || ""))
                .map((row) => row.__stepKey || ""),
              onExpand: (_expanded, record) => {
                if (record.__stepKey) toggleStep(record.__stepKey);
              },
              expandedRowRender: (record) =>
                renderResultDetail(record, record.__stepKey || ""),
              expandRowByClick: true,
            }}
          />
        </div>
      </section>
    );
  }

  function renderResultDetail(r: RunResult, scope: string): React.ReactNode {
    const req = (r.request || {}) as NonNullable<RunResult["request"]>;
    const resp = (r.response || {}) as NonNullable<RunResult["response"]>;
    const assertions = (Array.isArray(r.assertions) ? r.assertions : []).filter(
      (a): a is AssertionRow => Boolean(a && typeof a === "object"),
    );
    const extracts = (Array.isArray(r.extracts) ? r.extracts : []).filter(
      (x): x is NonNullable<RunResult["extracts"]>[number] =>
        Boolean(x && typeof x === "object"),
    );
    const hookLogs = (Array.isArray(r.hookLogs) ? r.hookLogs : []).filter(
      (x): x is NonNullable<RunResult["hookLogs"]>[number] =>
        Boolean(x && typeof x === "object"),
    );
    const [ok, all] = assertionCountOf(r);
    const errorBanner = r.error ? (
      <Alert type="warning" showIcon message={str(r.error)} />
    ) : null;
    const stepsBlock = renderSteps(r, scope);
    const iteration =
      r.iteration && typeof r.iteration === "object" ? r.iteration : null;
    const iterationData =
      iteration && iteration.data && typeof iteration.data === "object"
        ? Object.entries(iteration.data)
        : [];
    const iterationBlock = iteration ? (
      <section className="at-detail-box">
        <h4 className="at-detail-title">
          {t.runIterationData}
          <span className="at-count">
            {t.runIteration(num(iteration.index), num(iteration.total))}
          </span>
        </h4>
        {iterationData.length ? (
          <div className="at-chips">
            {iterationData.map(([key, value]) => (
              <span key={key} className="at-chip at-mono" title={str(value)}>
                {`${key} = ${truncate(str(value), 120)}`}
              </span>
            ))}
          </div>
        ) : null}
      </section>
    ) : null;
    if (str(r.kind) === "scenario") {
      return (
        <div className="at-detail">
          {errorBanner}
          {iterationBlock}
          {stepsBlock}
        </div>
      );
    }
    const respTab = tabs[scope] || "body";
    const reqTab = tabs[`${scope}q`] || "body";
    const bodyText = str(resp.body);
    const pretty = prettyJson(bodyText);
    const url = str(req.url);
    const reqBodyText = str(req.body);
    return (
      <div className="at-detail">
        <div className="at-detail-grid">
          <section className="at-detail-box">
            <div className="at-detail-boxbar">
              <h4 className="at-detail-title">{t.colRequest}</h4>
              {renderSubtabs(`${scope}q`, reqTab)}
            </div>
            <div className="at-req-line">
              <MethodBadge method={str(req.method)} />
              <span className="at-mono at-ellipsis" title={url}>
                {url || "—"}
              </span>
            </div>
            <div className="at-detail-scroll">
              {reqTab === "body" ? (
                reqBodyText ? (
                  <pre className="at-code-view at-code-view--plain">
                    {reqBodyText}
                  </pre>
                ) : (
                  <div className="at-hint">{t.bodyNoneHint}</div>
                )
              ) : (
                renderHeaders(req.headers)
              )}
            </div>
          </section>
          <section className="at-detail-box">
            <div className="at-detail-boxbar">
              {renderStatusLine(resp)}
              {renderSubtabs(scope, respTab)}
            </div>
            <div className="at-detail-scroll">
              {respTab === "body" ? (
                bodyText ? (
                  pretty !== null ? (
                    <pre className="at-code-view">
                      {pretty.length > HIGHLIGHT_MAX_CHARS
                        ? pretty
                        : jsonSpans(pretty)}
                    </pre>
                  ) : (
                    <pre className="at-code-view at-code-view--plain">
                      {bodyText}
                    </pre>
                  )
                ) : (
                  <div className="at-hint">{t.noResponse}</div>
                )
              ) : (
                renderHeaders(resp.headers)
              )}
              {resp.truncated && respTab === "body" ? (
                <div className="at-meta">{t.truncated}</div>
              ) : null}
            </div>
          </section>
        </div>
        {errorBanner}
        <section className="at-detail-box">
          <h4 className="at-detail-title">
            {t.colAssertions}
            <span className="at-count">{t.assertionRatio(ok, all)}</span>
          </h4>
          {assertions.length ? (
            renderAssertionTable(assertions)
          ) : (
            <div className="at-hint">{t.assertionsNotRun}</div>
          )}
        </section>
        {extracts.length ? (
          <div className="at-detail-box">
            <h4 className="at-detail-title">{t.extractTitle}</h4>
            <div className="at-chips">
              {extracts.map((x, i) => (
                <span key={i} className="at-chip at-mono">
                  {`${str(x.variable)} = ${truncate(str(x.value), 120)}`}
                </span>
              ))}
            </div>
          </div>
        ) : null}
        {hookLogs.length ? (
          <section className="at-detail-box">
            <h4 className="at-detail-title">
              {t.scriptLogsTitle}
              <span className="at-count">{hookLogs.length}</span>
            </h4>
            {renderHookLogs(hookLogs)}
          </section>
        ) : null}
        {stepsBlock}
      </div>
    );
  }

  const resultRows: ResultRow[] = results
    .map((r, idx) => ({ ...r, __idx: idx }))
    .filter((r) => r && typeof r === "object" && matchFilter(r));
  const visibleResultCount = resultRows.length;

  const renderListState = (): React.ReactNode => {
    if (listError && !hasRows) {
      return (
        <EmptyData
          variant="plain"
          module="default"
          title={t.loadFailed}
          description={listError}
        >
          <Button
            icon={<AppIcon icon={RefreshCcw} size={14} />}
            onClick={() => void load()}
          >
            {t.retry}
          </Button>
        </EmptyData>
      );
    }
    return (
      <EmptyData
        variant="plain"
        module="default"
        title={t.emptyRuns}
        description={t.emptyRunsDesc}
      >
        <Button
          type="primary"
          icon={<AppIcon icon={Layers} size={14} />}
          onClick={() => onSwitchTab?.("suites")}
        >
          {t.goToSuites}
        </Button>
        {canOpenClone() ? (
          <Button onClick={openClone}>{t.cloneFromVersion}</Button>
        ) : null}
      </EmptyData>
    );
  };

  if (detailId) {
    const filterOptions = FILTERS.map((key) => ({
      value: key,
      label: (
        <span className="at-editor-tab">
          <span>{key ? resultStatusLabel(key) : t.allResultStatuses}</span>
          <span className="at-count">{detailItem ? filterCount(key) : ""}</span>
        </span>
      ),
    }));
    return (
      <div className="at-panel">
        {confirmDialog}
        <div className="at-run-detail">
          <div className="at-run-detail-content">
            <div className="at-run-head">
              <Button
                variant="text"
                color="default"
                className="at-run-head-back"
                icon={<AppIcon icon={ArrowLeft} size={14} />}
                onClick={closeDetail}
              >
                {t.actionBack}
              </Button>
              <div className="at-run-title">
                <span className="at-code">{str(detailItem?.code)}</span>
                <span className="at-ellipsis" title={str(detailItem?.name)}>
                  {str(detailItem?.name)}
                </span>
                <span className="at-run-composition">
                  {compositionText(detailItem)}
                </span>
                {detailItem ? (
                  <>
                    {renderRunStatusTag(status, runStatusLabel(status))}
                    {isActiveRun ? <Spin size="small" /> : null}
                  </>
                ) : null}
              </div>
              <div className="at-run-head-actions">
                {detailItem ? (
                  <>
                    <Button
                      icon={<AppIcon icon={Download} size={14} />}
                      loading={exportingId === detailItem.id}
                      disabled={Boolean(exportingId)}
                      onClick={() => void exportReport(detailItem)}
                    >
                      {t.actionExportReport}
                    </Button>
                    {isActiveRun ? (
                      <Button
                        icon={<AppIcon icon={Square} size={14} />}
                        disabled={!writable}
                        title={writable ? undefined : t.versionRequired}
                        onClick={() => void cancelRun(detailId)}
                      >
                        {t.actionCancelRun}
                      </Button>
                    ) : (
                      <Button
                        danger
                        icon={<AppIcon icon={Trash2} size={14} />}
                        disabled={!writable}
                        title={writable ? undefined : t.versionRequired}
                        onClick={() => removeRun(detailItem, true)}
                      >
                        {t.actionDelete}
                      </Button>
                    )}
                  </>
                ) : null}
              </div>
            </div>
            <div className="at-run-progress">
              <div className="at-bar" aria-hidden="true">
                <i style={{ width: `${progressPct}%` }} />
              </div>
              <span className="at-count">
                {detailItem
                  ? `${runStatusLabel(status)} · ${done} / ${detailTotal}`
                  : ""}
              </span>
            </div>
            {detailItem ? (
              <div className="at-kpis">
                <div className="at-kpi">
                  <span className="at-kpi-value">{num(detailTotal)}</span>
                  <span className="at-kpi-label">{t.total}</span>
                </div>
                <div className="at-kpi at-kpi--success">
                  <span className="at-kpi-value">{num(detailPassed)}</span>
                  <span className="at-kpi-label">{t.passed}</span>
                </div>
                <div className="at-kpi at-kpi--danger">
                  <span className="at-kpi-value">{num(detailFailed)}</span>
                  <span className="at-kpi-label">{t.failed}</span>
                </div>
                <div className="at-kpi">
                  <span className="at-kpi-value">{passRate}%</span>
                  <span className="at-kpi-label">{t.passRate}</span>
                </div>
                <div className="at-run-meta at-ellipsis" title={detailMeta}>
                  {detailMeta}
                </div>
              </div>
            ) : null}
            {detailItem && str(detailItem.errorMessage) ? (
              <Alert
                type={status === "failed" ? "error" : "warning"}
                showIcon
                message={str(detailItem.errorMessage)}
              />
            ) : null}
            <div className="at-detail-toolbar">
              <div className="at-toolbar-left">
                <Segmented<ResultFilter>
                  aria-label={t.colStatus}
                  value={filter}
                  options={filterOptions}
                  onChange={(next) => setFilter(next)}
                />
              </div>
              <div className="at-toolbar-right">
                {detailLoading && detailItem ? <Spin size="small" /> : null}
              </div>
            </div>
            <div className="at-table-wrap">
              {!detailItem ? (
                detailError ? (
                  <div className="at-state">
                    <EmptyData
                      variant="plain"
                      module="default"
                      title={t.loadFailed}
                      description={detailError}
                    >
                      <Button
                        icon={<AppIcon icon={RefreshCcw} size={14} />}
                        onClick={() => void pollDetail()}
                      >
                        {t.retry}
                      </Button>
                    </EmptyData>
                  </div>
                ) : (
                  <div className="at-inline-loading" role="status">
                    <Spin />
                    <span>{t.loading}</span>
                  </div>
                )
              ) : !results.length ? (
                <div className="at-state">
                  {detailLoading || isActiveRun ? (
                    <div className="at-inline-loading" role="status">
                      <Spin />
                      <span>{t.loading}</span>
                    </div>
                  ) : (
                    <EmptyData
                      variant="plain"
                      module="default"
                      title={t.emptyFiltered}
                    />
                  )}
                </div>
              ) : visibleResultCount === 0 ? (
                <div className="at-state">
                  <EmptyData
                    variant="plain"
                    module="default"
                    title={t.emptyFiltered}
                  />
                </div>
              ) : (
                <AppTable<ResultRow>
                  rowKey={(row) => `r${row.__idx}`}
                  columns={resultColumns()}
                  dataSource={resultRows}
                  pagination={false}
                  expandable={{
                    expandedRowKeys: [...expanded],
                    onExpand: (_expanded, record) => {
                      if (record.__idx !== undefined)
                        toggleExpand(`r${record.__idx}`);
                    },
                    expandedRowRender: (record) =>
                      renderResultDetail(record, `r${record.__idx}`),
                    expandRowByClick: true,
                  }}
                />
              )}
            </div>
          </div>

          {detailItem ? (
            <footer className="at-pager">
              <span className="at-pager-info">
                {resultsTotal
                  ? t.resultsPage(resultFrom, resultTo, resultsTotal)
                  : ""}
              </span>
              <AppPagination
                current={resultPage}
                pageSize={resultPageSize}
                total={resultsTotal}
                showSizeChanger
                onChange={(nextPage, nextPageSize) => {
                  const size = Number(nextPageSize) || DEFAULT_PAGE_SIZE;
                  if (size !== resultPageSizeRef.current) {
                    resultPageSizeRef.current = size;
                    setResultPageSize(size);
                    changeResultPage((nextPage - 1) * size);
                    return;
                  }
                  changeResultPage(
                    nextPage === resultPage + 1 && nextResultOffset !== null
                      ? nextResultOffset
                      : (nextPage - 1) * resultPageSizeRef.current,
                  );
                }}
              />
            </footer>
          ) : null}
        </div>
      </div>
    );
  }

  const showListTable = loaded && hasRows;
  return (
    <div className="at-panel">
      {confirmDialog}
      {/* <div className="at-toolbar">
        <div className="at-toolbar-left">
          <span className="at-toolbar-title">
            {t.tabRuns}
            <span className="at-count">{num(total)}</span>
          </span>
          {listLoading && hasRows ? <Spin size="small" /> : null}
        </div>
      </div> */}
      <div className="at-table-wrap">
        {showListTable ? (
          <AppTable<RunSummary>
            rowKey="id"
            columns={listColumns}
            dataSource={items}
            pagination={false}
            loading={listLoading}
            onChange={(_pagination, _filters, sorter, extra) => {
              if (extra.action !== "sort") return;
              changeSort(sorter);
            }}
            onRow={(item) => ({
              className: "is-clickable",
              onClick: (e) => {
                const target = e.target as HTMLElement | null;
                if (target?.closest("button, a, input, label, .ant-dropdown"))
                  return;
                void openDetail(item.id);
              },
            })}
          />
        ) : !loaded ? (
          <div className="at-state">
            <div className="at-inline-loading" role="status">
              <Spin />
              <span>{t.loading}</span>
            </div>
          </div>
        ) : (
          <div className="at-state">{renderListState()}</div>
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
              if (size !== pageSizeRef.current) applyPageSize(size);
              else goPage(Math.min(pages, Math.max(1, next)));
            }}
          />
        </footer>
      ) : null}
    </div>
  );
}
