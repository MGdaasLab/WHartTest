import { useEffect, useMemo, useRef, useState } from 'react';
import type { ReactNode } from 'react';
import {
  Alert,
  App as AntdApp,
  Button,
  Dropdown,
  Progress,
  Segmented,
  Select,
  Space,
  Spin,
  Switch,
  Table,
  Tag,
  Typography,
} from 'antd';
import type { ColumnsType } from 'antd/es/table';
import {
  ArrowLeftOutlined,
  CheckCircleOutlined,
  CloseCircleOutlined,
  DownloadOutlined,
  LoadingOutlined,
  MinusCircleOutlined,
  SettingOutlined,
  ThunderboltOutlined,
} from '@ant-design/icons';
import { EmptyData } from '../../../components/empty';
import { numberSorter, textSorter } from '../../../components/table';
import { useHost } from '../../../hooks/useHost';
import { api } from '../api';
import { downloadFile, errMsg } from '../../../api';
import type { RequirementDocument, RequirementModule } from '../../../types';
import { displayDocStatus, formatTime } from '../utils/format';
import { DimensionPickDialog } from './review/DimensionPickDialog';
import { IssueDetailDrawer } from './review/IssueDetailDrawer';
import { ReviewDimensionsDialog } from './review/ReviewDimensionsDialog';
import {
  dimensionsSnapshot,
  dismissHandoffFinished,
  getDocReviewData,
  getHandoffFinished,
  getLoadError,
  getReviewError,
  isLoadingDocReview,
  lastDocId,
  listRunningDocReviewIds,
  loadDocReview,
  restorePageRuns,
  runningEntry,
  setLastDocId,
  startDocAiReview,
  stopDocReview,
  toggleDimension,
  useReviewStoreVersion,
  type DimTask,
  type UiBridge,
} from './review/runStore';
import {
  asRecord,
  buildIssueRows,
  checklistOf,
  copyLabel,
  findDimensionForCheck,
  getFailedReviewDimensions,
  GRADE_BAR_COLOR,
  GRADE_TAG_COLOR,
  isChecklistItemFailed,
  numVal,
  scoreGrade,
  strVal,
  textToBase64,
  type CheckRow,
  type IssueRow,
  type ScoreGrade,
} from './review/checks';

export interface DocReviewViewProps {
  docId: string;
  documents: RequirementDocument[];
  onBack: () => void;
  onDocsChanged?: () => void;
}

interface ExportItem {
  key: string;
  title: string;
  desc: string;
}

const EXPORT_ITEMS: ExportItem[] = [
  { key: 'html', title: 'exportHtml', desc: 'exportHtmlDesc' },
  { key: 'md', title: 'exportMd', desc: 'exportMdDesc' },
  { key: 'csv', title: 'exportCsv', desc: 'exportCsvDesc' },
];

function clampScore(value: number): number {
  return Math.max(0, Math.min(100, Math.round(value)));
}

function resultTagColor(result: string, failed: boolean): 'success' | 'error' | 'default' | 'warning' {
  if (failed) return 'error';
  if (result === 'pass') return 'success';
  if (result === 'fail') return 'error';
  if (result === 'na') return 'default';
  return 'warning';
}

/**
 * Full-page document review view (React port of the legacy `viewDocReview` block):
 * dimension-managed AI reviews with concurrent per-dimension batches, retry / merge flows,
 * auto end-of-run dedupe, the deduped report (score / checklist / issues), HTML / MD / CSV
 * export and per-issue detail (read-only; the convert-to-requirement exit is offline).
 */
export function DocReviewView({ docId, documents, onBack, onDocsChanged }: DocReviewViewProps) {
  const host = useHost();
  const copy = host.t;
  const { message } = AntdApp.useApp();
  useReviewStoreVersion();

  const ui = useMemo<UiBridge>(() => ({
    lang: host.lang,
    copy,
    toast: (msg, tone) => message[tone](msg),
    docsChanged: onDocsChanged,
    docName: (id) => documents.find((d) => d.id === id)?.name || id,
  }), [host.lang, copy, message, onDocsChanged, documents]);

  const hasDoc = (id: string) => Boolean(id) && documents.some((d) => d.id === id);
  const resolveInitial = (): string => {
    if (hasDoc(docId)) return docId;
    const firstRunning = listRunningDocReviewIds().find((id) => documents.some((d) => d.id === id));
    if (firstRunning) return firstRunning;
    const last = lastDocId();
    if (hasDoc(last)) return last;
    return documents[0]?.id || '';
  };

  const [activeId, setActiveId] = useState(resolveInitial);
  const [issueSev, setIssueSev] = useState('');
  const [issueDim, setIssueDim] = useState('');
  const [dimsDialogOpen, setDimsDialogOpen] = useState(false);
  const [pickDialogOpen, setPickDialogOpen] = useState(false);
  const [activeIssue, setActiveIssue] = useState<IssueRow | null>(null);
  const [exporting, setExporting] = useState(false);
  const [reloadToken, setReloadToken] = useState(0);

  const prevIdRef = useRef('');

  // Restore in-flight reviews persisted by this or another open requirements page.
  useEffect(() => {
    void restorePageRuns();
  }, []);

  // A parent-driven docId always wins when it points at a known document.
  useEffect(() => {
    if (!hasDoc(docId)) return;
    setActiveId((prev) => (prev === docId ? prev : docId));
    // eslint-disable-next-line react-hooks/exhaustive-deps -- documents identity changes on refresh
  }, [docId, documents]);

  useEffect(() => {
    if (prevIdRef.current !== activeId) {
      prevIdRef.current = activeId;
      setIssueSev('');
      setIssueDim('');
    }
    if (!activeId) return;
    setLastDocId(activeId);
    void loadDocReview(activeId, host.lang);
  }, [activeId, host.lang, reloadToken]);

  const { dims, concurrency } = dimensionsSnapshot();
  const enabledCount = dims.filter((d) => d.enabled).length;

  const data = activeId ? getDocReviewData(activeId) : null;
  const loadError = activeId ? getLoadError(activeId) : '';
  const loading = activeId ? isLoadingDocReview(activeId) : false;
  const run = activeId ? runningEntry(activeId) : null;
  const reviewError = activeId ? getReviewError(activeId) : '';
  // 转交终态（t-1135）：对话侧评审工具回写占位终态后，页面轮询把它收敛成这里的横幅信息；
  // done → 报告已在下方呈现，failed / cancelled → 可读错误 / 取消说明 + 重试入口。
  const handoffFinished = activeId ? getHandoffFinished(activeId) : null;
  const finishedTone: 'error' | 'warning' | 'success' =
    handoffFinished?.status === 'failed' ? 'error' : handoffFinished?.status === 'cancelled' ? 'warning' : 'success';
  const finishedTitle =
    handoffFinished?.status === 'failed'
      ? copy.reviewFinishFailedTitle
      : handoffFinished?.status === 'cancelled'
        ? copy.reviewFinishCancelledTitle
        : copy.reviewFinishDoneTitle;
  // 已取消的说明：占位行带原因（对话被停止 / 出错时平台收口占位）就显示原因——评审确实没做完；
  // 页面自己点「停止」只停止本页跟踪（对话侧照常执行），没有原因，走默认说明。
  const finishedDesc =
    handoffFinished?.status === 'failed'
      ? handoffFinished.message || copy.reviewFinishFailedTitle
      : handoffFinished?.status === 'cancelled'
        ? handoffFinished.message || copy.reviewFinishCancelledDesc
        : copy.reviewFinishDoneDesc;

  const doc = useMemo<RequirementDocument | null>(() => {
    const fromData = (data?.document as RequirementDocument | null) || null;
    return fromData || documents.find((d) => d.id === activeId) || null;
  }, [data, documents, activeId]);

  const reviewRec = asRecord(data?.review);
  const hasReview = Boolean(reviewRec);

  const tasks = run?.tasks || [];
  const settled = tasks.filter((t) => t.status === 'done' || t.status === 'failed' || t.status === 'stopped').length;
  const total = tasks.length;
  const pct = total > 0 ? Math.round((settled / total) * 100) : 0;
  const isRunning = Boolean(run);

  const statusKey = isRunning ? 'reviewing' : displayDocStatus(doc?.reviewStatus);
  const statusLabel = copyLabel(copy.docStatusLabels, statusKey);
  const statusColor =
    statusKey === 'approved' ? 'success' : statusKey === 'reviewing' ? 'processing' : 'default';

  const runLabel = isRunning
    ? total > 0
      ? copy.docReviewRunningBtnProgress(settled, total)
      : copy.docReviewRunningBtn
    : hasReview
      ? copy.rerunDocAiReview
      : copy.runDocAiReview;
  const runDisabled = isRunning || (dims.length > 0 && enabledCount === 0);

  const headMeta = useMemo(() => {
    const name = doc?.name || '';
    const ver = strVal(doc?.currentVersion);
    if (isRunning) {
      const conc = total > 0 ? ` · ${copy.reviewConcurrencyOption(run?.concurrency || concurrency)}` : '';
      return name ? `${name} · ${ver}${conc}` : '';
    }
    if (!hasReview) {
      return dims.length
        ? `${name} · ${ver} · ${copy.dimEnabledSummary(enabledCount, dims.length)} · ${copy.reviewConcurrencyOption(concurrency)}`
        : `${name} · ${ver}`;
    }
    return `${strVal(reviewRec?.docVersionLabel) || ver} · ${formatTime(reviewRec?.createdAt)}`;
  }, [doc, isRunning, total, run, concurrency, copy, dims, enabledCount, hasReview, reviewRec]);

  const handleExport = async (fmt: string) => {
    if (!activeId || exporting) return;
    setExporting(true);
    try {
      const rec = asRecord(await api.exportDocReview(activeId, fmt, host.lang)) || {};
      const filename = strVal(rec.filename) || `review-report.${fmt}`;
      const mimeType = strVal(rec.mimeType) || 'application/octet-stream';
      await downloadFile({ filename, mimeType, contentBase64: textToBase64(strVal(rec.content)) });
      message.success(copy.exportSuccess(filename));
    } catch (err) {
      message.error(errMsg(err));
    } finally {
      setExporting(false);
    }
  };

  const startReview = (dimensionIds?: string[], mergeExisting?: boolean) => {
    if (!activeId) return;
    void startDocAiReview({ docId: activeId, dimensionIds, mergeExisting, ui });
  };

  const { failedChecks, failedDims } = useMemo(
    () => getFailedReviewDimensions(data?.review || null, dims),
    [data, dims],
  );

  /* ---------------- report-derived view data ---------------- */

  const issueRows = useMemo(
    () => buildIssueRows(data, doc?.modules as RequirementModule[] | undefined),
    [data, doc],
  );

  const sevCounts = {
    all: issueRows.length,
    high: issueRows.filter((i) => i.severity === 'high').length,
    medium: issueRows.filter((i) => i.severity === 'medium').length,
    low: issueRows.filter((i) => i.severity === 'low').length,
  };

  const dimOptions = useMemo(
    () =>
      Array.from(
        new Set(
          issueRows.flatMap((i) => {
            const all = Array.isArray(i.allCheckItems)
              ? i.allCheckItems.map((d) => strVal(d).trim()).filter(Boolean)
              : [];
            if (all.length) return all;
            const single = strVal(i.checkItem).trim();
            return single ? [single] : [];
          }),
        ),
      ),
    [issueRows],
  );

  const effectiveIssueDim = issueDim && dimOptions.includes(issueDim) ? issueDim : '';
  const filteredIssues = issueRows.filter((i) => {
    if (issueSev && i.severity !== issueSev) return false;
    if (effectiveIssueDim) {
      const own = Array.isArray(i.allCheckItems)
        ? i.allCheckItems.map((d) => strVal(d).trim())
        : [strVal(i.checkItem).trim()];
      if (!own.includes(effectiveIssueDim)) return false;
    }
    return true;
  });

  const checklist = useMemo(() => checklistOf(data?.review || null), [data]);
  const passedChecks = checklist.filter((c) => !isChecklistItemFailed(c) && c.result === 'pass').length;
  const applicableChecks = checklist.filter((c) => c.result !== 'na').length;
  const totalChecks = applicableChecks || checklist.length;
  const overallScore = clampScore(numVal(reviewRec?.score) ?? 0);
  const overallGrade: ScoreGrade = scoreGrade(overallScore);

  /* ---------------- render helpers ---------------- */

  const renderTaskRow = (task: DimTask) => {
    const st = task.status;
    const tagColor =
      st === 'running' ? 'processing' : st === 'done' ? 'success' : st === 'failed' ? 'error' : 'default';
    const tagLabel =
      st === 'running'
        ? copy.dimTaskRunning
        : st === 'done'
          ? copy.dimTaskDone
          : st === 'failed'
            ? copy.dimTaskFailed
            : st === 'stopped'
              ? copy.dimTaskStopped
              : copy.dimTaskQueued;
    return (
      <div key={task.id} style={{ display: 'flex', alignItems: 'center', gap: 10, padding: '6px 0' }}>
        <span style={{ width: 20, textAlign: 'center' }}>
          {st === 'running' ? (
            <LoadingOutlined spin />
          ) : st === 'done' ? (
            <CheckCircleOutlined style={{ color: 'var(--success)' }} />
          ) : st === 'failed' ? (
            <CloseCircleOutlined style={{ color: 'var(--danger)' }} />
          ) : (
            <MinusCircleOutlined style={{ color: 'var(--text-tertiary)' }} />
          )}
        </span>
        <div style={{ minWidth: 0, flex: 1 }}>
          <div style={{ fontWeight: 500 }}>{task.name}</div>
          {st === 'failed' && task.error ? (
            <Typography.Text type="danger" style={{ fontSize: 12, wordBreak: 'break-all' }}>
              {task.error}
            </Typography.Text>
          ) : task.description ? (
            <Typography.Text type="secondary" style={{ fontSize: 12, wordBreak: 'break-all' }}>
              {task.description}
            </Typography.Text>
          ) : null}
        </div>
        <Tag color={tagColor}>{tagLabel}</Tag>
      </div>
    );
  };

  const renderRunning = () => {
    const title = run?.mergeExisting ? copy.docReviewRetryRunningTitle : copy.docReviewRunningTitle;
    const metaBase = run?.merging
      ? copy.docReviewMerging
      : copy.docReviewRunningMeta(settled, total, run?.concurrency || concurrency);
    const meta = run?.restored ? `${metaBase} · ${copy.docReviewLiveNote}` : metaBase;
    return (
      <div role="status" aria-live="polite" style={{ maxWidth: 760 }}>
        <div style={{ display: 'flex', alignItems: 'flex-start', gap: 12 }}>
          <Spin aria-label={title} />
          <div style={{ flex: 1 }}>
            <div style={{ fontWeight: 600 }}>{title}</div>
            <Typography.Text type="secondary" style={{ fontSize: 12 }}>
              {meta}
            </Typography.Text>
            <Progress percent={pct} showInfo={false} style={{ marginTop: 6 }} />
          </div>
          {run && !run.merging && !run.restored ? (
            <Button
              danger
              type={run.stopRequested ? 'default' : 'primary'}
              ghost={!run.stopRequested}
              disabled={run.stopRequested}
              onClick={() => stopDocReview(activeId)}
            >
              {run.stopRequested ? copy.docReviewStoppingBtn : copy.docReviewStopBtn}
            </Button>
          ) : null}
        </div>
        {total > 0 ? (
          <div style={{ marginTop: 8, borderTop: '1px solid var(--border)', paddingTop: 4 }}>
            {tasks.map(renderTaskRow)}
          </div>
        ) : (
          <Typography.Text type="secondary" style={{ display: 'block', marginTop: 8, fontSize: 12 }}>
            {copy.docReviewRunningHint}
          </Typography.Text>
        )}
      </div>
    );
  };

  const renderDimPreview = () => {
    if (!dims.length) {
      return <EmptyData module="requirements" variant="plain" title={copy.noReviewYet} description="" />;
    }
    return (
      <section
        style={{ border: '1px solid var(--border)', borderRadius: 10, padding: '12px 16px', maxWidth: 760 }}
      >
        <div style={{ fontWeight: 600 }}>{copy.dimPreviewTitle(enabledCount, dims.length)}</div>
        <Typography.Text type="secondary" style={{ fontSize: 12 }}>
          {copy.dimPreviewHint}
        </Typography.Text>
        <div
          style={{
            marginTop: 10,
            display: 'grid',
            gridTemplateColumns: 'repeat(auto-fill, minmax(240px, 1fr))',
            gap: 8,
          }}
        >
          {dims.map((d) => (
            <label
              key={d.id}
              style={{
                display: 'flex',
                alignItems: 'flex-start',
                gap: 10,
                border: '1px solid var(--border)',
                borderRadius: 8,
                padding: '8px 10px',
                opacity: d.enabled ? 1 : 0.55,
                cursor: 'pointer',
              }}
            >
              <Switch
                checked={d.enabled}
                aria-label={d.name}
                onChange={(checked) => void toggleDimension(d.id, checked, ui)}
              />
              <span style={{ minWidth: 0 }}>
                <span style={{ fontWeight: 500 }}>{d.name}</span>
                {d.description ? (
                  <Typography.Text type="secondary" style={{ display: 'block', fontSize: 12 }}>
                    {d.description}
                  </Typography.Text>
                ) : null}
              </span>
            </label>
          ))}
        </div>
        {enabledCount === 0 ? (
          <Typography.Text type="danger" style={{ display: 'block', marginTop: 10, fontSize: 12 }} role="alert">
            {copy.dimAtLeastOneHint}
          </Typography.Text>
        ) : null}
      </section>
    );
  };

  const checkColumns: ColumnsType<CheckRow> = [
    {
      title: copy.lblCheckItem,
      width: 180,
      sorter: textSorter<CheckRow>((c) => strVal(c.item)),
      render: (_, c) => <strong>{strVal(c.item)}</strong>,
    },
    {
      title: copy.lblScore,
      width: 140,
      sorter: numberSorter<CheckRow>((c) => (isChecklistItemFailed(c) ? null : numVal(c.score))),
      render: (_, c) => {
        const failed = isChecklistItemFailed(c);
        const raw = failed ? null : numVal(c.score);
        if (raw === null) return <Typography.Text type="secondary">—</Typography.Text>;
        const score = clampScore(raw);
        const grade = scoreGrade(score);
        return (
          <span style={{ display: 'inline-flex', alignItems: 'center', gap: 8 }}>
            <span
              style={{ fontFamily: 'var(--font-mono, monospace)', color: `var(--${grade === 'excellent' ? 'success' : grade === 'good' ? 'accent' : grade === 'fair' ? 'warning' : 'danger'})` }}
            >
              {copy.scorePoints(score)}
            </span>
            <Progress
              percent={score}
              showInfo={false}
              strokeColor={GRADE_BAR_COLOR[grade]}
              style={{ width: 72, margin: 0 }}
            />
          </span>
        );
      },
    },
    {
      title: copy.lblResult,
      width: 96,
      sorter: textSorter<CheckRow>((c) => (
        isChecklistItemFailed(c)
          ? copy.dimTaskFailed
          : copyLabel(copy.checkResultLabels, strVal(c.result))
      )),
      render: (_, c) => {
        const failed = isChecklistItemFailed(c);
        const result = strVal(c.result);
        return (
          <Tag color={resultTagColor(result, failed)}>
            {failed ? copy.dimTaskFailed : copyLabel(copy.checkResultLabels, result)}
          </Tag>
        );
      },
    },
    {
      title: copy.lblNote,
      sorter: textSorter<CheckRow>((c) => strVal(c.note)),
      render: (_, c) => <span style={{ whiteSpace: 'pre-wrap' }}>{strVal(c.note)}</span>,
    },
    {
      title: copy.colAction,
      width: 88,
      render: (_, c) => {
        const matched = findDimensionForCheck(c, dims);
        if (!matched) return <Typography.Text type="secondary">—</Typography.Text>;
        const failed = isChecklistItemFailed(c);
        return (
          <Button
            type="text"
            danger={failed}
            onClick={() => startReview([matched.id], true)}
          >
            {failed ? copy.retrySingleDimBtn : copy.rerunSingleDimBtn}
          </Button>
        );
      },
    },
  ];

  const issueColumns: ColumnsType<IssueRow> = [
    {
      title: copy.colCode,
      width: 110,
      sorter: textSorter<IssueRow>((i) => strVal(i.code)),
      render: (_, i) => (
        <span style={{ fontFamily: 'var(--font-mono, monospace)' }}>{strVal(i.code)}</span>
      ),
    },
    {
      title: copy.lblCrossIssues,
      sorter: textSorter<IssueRow>((i) => strVal(i.title)),
      render: (_, i) => (
        <div style={{ maxWidth: 360, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
          {strVal(i.title)}
        </div>
      ),
    },
    {
      title: copy.lblDimension,
      width: 150,
      sorter: textSorter<IssueRow>((i) => strVal(i.checkItem)),
      render: (_, i) => (
        <Typography.Text type="secondary" style={{ fontSize: 12 }}>
          {strVal(i.checkItem) || '-'}
        </Typography.Text>
      ),
    },
    {
      title: copy.lblLocation,
      width: 200,
      sorter: textSorter<IssueRow>((i) => strVal(i.location)),
      render: (_, i) => (
        <div
          title={strVal(i.location)}
          style={{ maxWidth: 190, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}
        >
          {strVal(i.location) || '-'}
        </div>
      ),
    },
    {
      title: copy.lblSeverity,
      width: 84,
      sorter: numberSorter<IssueRow>((i) => {
        const sev = strVal(i.severity);
        return sev === 'high' ? 0 : sev === 'medium' ? 1 : sev === 'low' ? 2 : 3;
      }),
      render: (_, i) => {
        const sev = strVal(i.severity);
        const color = sev === 'high' ? 'error' : sev === 'medium' ? 'warning' : 'default';
        return <Tag color={color}>{copyLabel(copy.severityLabels, sev)}</Tag>;
      },
    },
  ];

  const renderReport = () => {
    const partialBanner =
      failedChecks.length > 0 ? (
        <Alert
          type="warning"
          showIcon
          style={{ marginBottom: 12 }}
          message={copy.docReviewPartialBannerTitle(failedChecks.length)}
          description={copy.docReviewPartialBannerDesc(
            failedChecks.map((c) => strVal(c.item)).filter(Boolean),
          )}
          action={
            failedDims.length > 0 ? (
              <Button
                type="primary"
                icon={<ThunderboltOutlined />}
                onClick={() => startReview(failedDims.map((d) => d.id), true)}
              >
                {copy.retryFailedDimsBtn(failedDims.length)}
              </Button>
            ) : undefined
          }
        />
      ) : reviewError ? (
        <Alert
          type="error"
          showIcon
          role="alert"
          style={{ marginBottom: 12 }}
          message={copy.docReviewFailedTitle}
          description={reviewError}
        />
      ) : null;

    const conclusion = copyLabel(copy.conclusionLabels, strVal(reviewRec?.aiConclusion));
    return (
      <>
        {partialBanner}
        <section
          style={{
            display: 'flex',
            gap: 20,
            flexWrap: 'wrap',
            border: '1px solid var(--border)',
            borderRadius: 10,
            padding: '14px 16px',
            marginBottom: 14,
          }}
        >
          <div style={{ display: 'flex', flexDirection: 'column', alignItems: 'center', gap: 6 }}>
            <Typography.Text type="secondary" style={{ fontSize: 12 }}>
              {copy.lblOverallScore}
            </Typography.Text>
            <Progress
              type="circle"
              percent={overallScore}
              size={116}
              strokeColor={GRADE_BAR_COLOR[overallGrade]}
              format={(p) => (
                <span>
                  <span style={{ fontSize: 26, fontWeight: 600 }}>{p ?? 0}</span>
                  <span style={{ display: 'block', fontSize: 11, color: 'var(--text-tertiary)' }}>
                    {copy.scoreOutOf}
                  </span>
                </span>
              )}
              aria-label={copy.lblOverallScore}
            />
            <Tag color={GRADE_TAG_COLOR[overallGrade]}>{copyLabel(copy.scoreGradeLabels, overallGrade)}</Tag>
          </div>
          <div style={{ flex: 1, minWidth: 300 }}>
            <div
              style={{
                display: 'grid',
                gridTemplateColumns: 'repeat(auto-fit, minmax(140px, 1fr))',
                gap: 8,
              }}
            >
              <div style={{ border: '1px solid var(--border)', borderRadius: 8, padding: '8px 10px' }}>
                <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                  {copy.lblAiConclusion}
                </Typography.Text>
                <div style={{ fontSize: 15, fontWeight: 600 }}>{conclusion}</div>
              </div>
              <div style={{ border: '1px solid var(--border)', borderRadius: 8, padding: '8px 10px' }}>
                <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                  {copy.lblCheckPass}
                </Typography.Text>
                <div style={{ fontSize: 18, fontWeight: 600 }}>{passedChecks}/{totalChecks}</div>
              </div>
              <div style={{ border: '1px solid var(--border)', borderRadius: 8, padding: '8px 10px' }}>
                <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                  {copy.lblIssueCount}
                </Typography.Text>
                <div style={{ fontSize: 18, fontWeight: 600 }}>{issueRows.length}</div>
              </div>
              <div style={{ border: '1px solid var(--border)', borderRadius: 8, padding: '8px 10px' }}>
                <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                  {copy.lblReviewModel}
                </Typography.Text>
                <div
                  style={{ fontFamily: 'var(--font-mono, monospace)', fontSize: 13, wordBreak: 'break-all' }}
                >
                  {strVal(reviewRec?.modelName) || '-'}
                </div>
              </div>
            </div>
            <div
              style={{
                marginTop: 10,
                border: '1px solid var(--border)',
                borderRadius: 8,
                padding: '8px 10px',
                background: 'var(--accent-soft)',
              }}
            >
              <strong>{copy.lblAiSummary}</strong>
              <span style={{ whiteSpace: 'pre-wrap' }}>{strVal(reviewRec?.aiSummary) || '-'}</span>
            </div>
          </div>
        </section>

        <section style={{ marginBottom: 14 }}>
          <div
            style={{
              display: 'flex',
              alignItems: 'center',
              justifyContent: 'space-between',
              gap: 8,
              marginBottom: 8,
            }}
          >
            <h3 style={{ margin: 0, fontSize: 15 }}>
              {copy.docReviewDimSectionTitle}
              <Tag style={{ marginLeft: 8 }}>{checklist.length}</Tag>
            </h3>
          </div>
          <Table
            columns={checkColumns}
            dataSource={checklist}
            rowKey={(_, idx) => String(idx ?? 0)}
            pagination={false}
          />
        </section>

        <section>
          <div
            style={{
              display: 'flex',
              alignItems: 'center',
              justifyContent: 'space-between',
              gap: 8,
              flexWrap: 'wrap',
              marginBottom: 8,
            }}
          >
            <h3 style={{ margin: 0, fontSize: 15 }}>
              {copy.docReviewIssueSectionTitle}
              <Tag style={{ marginLeft: 8 }}>
                {filteredIssues.length}
                {filteredIssues.length !== issueRows.length ? ` / ${issueRows.length}` : ''}
              </Tag>
            </h3>
            {issueRows.length > 0 ? (
              <Space wrap>
                <Segmented
                  aria-label={copy.lblSeverity}
                  value={issueSev}
                  onChange={(v) => setIssueSev(String(v))}
                  options={[
                    { label: `${copy.filterAllSeverities} (${sevCounts.all})`, value: '' },
                    { label: `${copyLabel(copy.severityLabels, 'high')} (${sevCounts.high})`, value: 'high' },
                    { label: `${copyLabel(copy.severityLabels, 'medium')} (${sevCounts.medium})`, value: 'medium' },
                    { label: `${copyLabel(copy.severityLabels, 'low')} (${sevCounts.low})`, value: 'low' },
                  ]}
                />
                {dimOptions.length > 1 ? (
                  <Select
                    aria-label={copy.lblDimension}
                    allowClear
                    placeholder={copy.filterAllDimensions}
                    style={{ minWidth: 180 }}
                    value={effectiveIssueDim || undefined}
                    onChange={(v) => setIssueDim(strVal(v))}
                    options={dimOptions.map((name) => ({ value: name, label: name }))}
                  />
                ) : null}
              </Space>
            ) : null}
          </div>
          <Table
            columns={issueColumns}
            dataSource={filteredIssues}
            rowKey={(row) => strVal(row.id) || `issue-${strVal(row.code)}`}
            pagination={false}
            locale={{
              emptyText: issueRows.length > 0 ? copy.lblNoMatchingIssues : copy.lblNoBlockingIssues,
            }}
            onRow={(row) => ({
              onClick: () => setActiveIssue(row),
              style: { cursor: 'pointer' },
            })}
          />
        </section>
      </>
    );
  };

  /* ---------------- main render ---------------- */

  let body: ReactNode;
  if (isRunning) {
    body = renderRunning();
  } else if (loadError) {
    body = (
      <Alert
        type="error"
        showIcon
        role="alert"
        message={loadError}
        action={
          <Button onClick={() => setReloadToken((n) => n + 1)}>
            {copy.rerunSingleDimBtn}
          </Button>
        }
      />
    );
  } else if (loading && !data) {
    body = (
      <div style={{ padding: 40, textAlign: 'center' }}>
        <Spin />
      </div>
    );
  } else if (!hasReview) {
    body = renderDimPreview();
  } else {
    body = renderReport();
  }

  return (
    <div className="req-view-doc-review" style={{ height: '100%', display: 'flex', flexDirection: 'column', minHeight: 0 }}>
      <header
        style={{
          display: 'flex',
          alignItems: 'center',
          justifyContent: 'space-between',
          gap: 12,
          flexWrap: 'wrap',
          padding: '10px 16px',
          borderBottom: '1px solid var(--border)',
        }}
      >
        <div style={{ display: 'flex', alignItems: 'center', gap: 10, flexWrap: 'wrap', minWidth: 0 }}>
          <Button type="text" icon={<ArrowLeftOutlined />} onClick={onBack}>
            {copy.backToList}
          </Button>
          <h2 style={{ margin: 0, fontSize: 16 }}>{copy.docReviewReport}</h2>
          <Select
            aria-label={copy.docReviewReport}
            style={{ minWidth: 220, maxWidth: 320 }}
            value={activeId || undefined}
            onChange={(id) => setActiveId(strVal(id))}
            options={documents.map((d) => ({
              value: d.id,
              label: `${d.name} (${strVal(d.currentVersion)})`,
            }))}
          />
          <Tag color={statusColor}>{statusLabel}</Tag>
          {headMeta ? (
            <Typography.Text type="secondary" style={{ fontSize: 12 }}>
              {headMeta}
            </Typography.Text>
          ) : null}
        </div>
        <Space wrap size={8}>
          <Button
            icon={<SettingOutlined />}
            onClick={() => setDimsDialogOpen(true)}
          >
            {copy.manageReviewDims}
          </Button>
          {hasReview && !isRunning ? (
            <Dropdown
              menu={{
                items: EXPORT_ITEMS.map((item) => ({
                  key: item.key,
                  label: (
                    <div style={{ maxWidth: 320, whiteSpace: 'normal' }}>
                      <div>{copyLabel(copy, item.title)}</div>
                      <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                        {copyLabel(copy, item.desc)}
                      </Typography.Text>
                    </div>
                  ),
                })),
                onClick: ({ key }) => void handleExport(key),
              }}
              trigger={['click']}
            >
              <Button icon={<DownloadOutlined />} loading={exporting}>
                {copy.exportReport}
              </Button>
            </Dropdown>
          ) : null}
          <Button
            type="primary"
            icon={<ThunderboltOutlined />}
            disabled={runDisabled}
            onClick={() => {
              if (!activeId) return;
              if (hasReview) setPickDialogOpen(true);
              else startReview();
            }}
          >
            {runLabel}
          </Button>
        </Space>
      </header>
      <div
        className="doc-review-page-body"
        style={{ flex: 1, minHeight: 0, overflow: 'auto', padding: '14px 16px' }}
      >
        {documents.length === 0 ? (
          <EmptyData module="requirements" variant="plain" title={copy.docsEmptyTitle} description="" />
        ) : (
          <>
            {handoffFinished ? (
              <Alert
                type={finishedTone}
                showIcon
                role="alert"
                style={{ marginBottom: 12, maxWidth: 760 }}
                message={finishedTitle}
                description={finishedDesc}
                action={
                  <Space wrap>
                    {handoffFinished.status !== 'done' ? (
                      <Button
                        type="primary"
                        icon={<ThunderboltOutlined />}
                        onClick={() => {
                          dismissHandoffFinished(activeId);
                          startReview();
                        }}
                      >
                        {copy.reviewFinishRetryBtn}
                      </Button>
                    ) : null}
                    <Button onClick={() => dismissHandoffFinished(activeId)}>
                      {copy.reviewFinishDismissBtn}
                    </Button>
                  </Space>
                }
              />
            ) : null}
            {body}
          </>
        )}
      </div>

      <ReviewDimensionsDialog open={dimsDialogOpen} onClose={() => setDimsDialogOpen(false)} />
      <DimensionPickDialog
        open={pickDialogOpen}
        docId={activeId}
        onClose={() => setPickDialogOpen(false)}
        onStart={(ids, merge) => {
          setPickDialogOpen(false);
          startReview(ids, merge);
        }}
        onManageDims={() => {
          setPickDialogOpen(false);
          setDimsDialogOpen(true);
        }}
      />
      <IssueDetailDrawer issue={activeIssue} onClose={() => setActiveIssue(null)} />
    </div>
  );
}
