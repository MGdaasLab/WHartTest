import { Button } from 'antd';
import { CloseOutlined, CopyOutlined, ThunderboltOutlined } from '@ant-design/icons';
import { SafeMarkdown } from '../Markdown';
import { formatTime } from '../../utils/format';
import type { Copy } from '../../../../i18n';
import { CI } from './ci';
import type { ImpactAnalysis, ImpactRowState } from './ci';
import { AiRunningState } from './ui';

/**
 * 提交行「影响分析」展开区的 React 移植（legacy commitImpactPanel.detailHtml 语义）：
 * 分析对象明细（仓库 / 提交 / 标题 / 时间 / 版本范围 / 分析依据 / 分批）、可折叠的文件清单、
 * 加载（分批进度 + 已用时长）/ 失败（哪一步 + 原话 + 网络或超时提示）/ 结果（Markdown）。
 */

function basisText(subject: ImpactAnalysis['subject'], copy: Copy): string {
  const s = subject ?? {};
  const fileCount = Number(s.fileCount) || 0;
  const suffix = s.fallbackReason ? copy.cmpImpactFallbackSuffix(s.fallbackReason) : '';
  if (s.evidence === 'changeset') {
    const patches = Number(s.patchFileCount) || 0;
    const binary = Number(s.binaryFileCount) || 0;
    const total = s.filesTotal === null || s.filesTotal === undefined ? null : Number(s.filesTotal);
    const base =
      s.filesTruncated && total !== null
        ? copy.cmpImpactBasisChangesetPartial(fileCount, total)
        : copy.cmpImpactBasisChangeset(fileCount, patches, binary);
    return base + suffix;
  }
  if (s.fileBasis === 'commit') {
    const base = fileCount > 0 ? copy.cmpImpactBasisCommit(fileCount) : copy.cmpImpactBasisCommitNone;
    return base + suffix;
  }
  return copy.cmpImpactBasisRange(Number(s.commitCountInRepo) || 0) + suffix;
}

/** 分析对象明细（展开区顶部与复制文本共用同一份口径）。 */
export function impactSubjectPairs(analysis: ImpactAnalysis, copy: Copy): Array<[string, string]> {
  const s = analysis.subject ?? {};
  const time = CI.commitIsoTime({ commitTime: s.commitTime });
  const pairs: Array<[string, string]> = [
    [copy.cmpImpactLabelRepo, s.repoName || '-'],
    [copy.cmpImpactLabelCommit, s.shortSha || '-'],
    [copy.cmpImpactLabelTitle, s.summary || '-'],
    [copy.cmpImpactLabelTime, time ? formatTime(time) : '-'],
    [
      copy.cmpImpactLabelRange,
      copy.cmpImpactRange(s.baseProjectVersionName || '-', s.targetProjectVersionName || '-'),
    ],
    [copy.cmpImpactLabelBasis, basisText(s, copy)],
  ];
  const coverage = analysis.basis?.coverage;
  if (coverage && Number(coverage.stepCount) > 1) {
    pairs.push([
      copy.cmpImpactLabelSteps,
      copy.cmpImpactSteps(Number(coverage.batchCount) || 0, Number(coverage.stepCount) || 0),
    ]);
  }
  return pairs;
}

function FilesList({ subject, copy }: { subject: ImpactAnalysis['subject']; copy: Copy }) {
  const s = subject ?? {};
  const files = Array.isArray(s.files) ? s.files : [];
  if (s.fileBasis === 'range' || !files.length) return null;
  const statusClass = (status: string): string => {
    if (status === 'added') return 'tag tag--success';
    if (status === 'deleted') return 'tag tag--danger';
    if (status === 'renamed') return 'tag tag--accent';
    return 'tag tag--warning';
  };
  const total = Number(s.fileCount) || files.length;
  const more =
    s.filesSummaryTruncated && total > files.length ? (
      <li className='muted-sm'>{copy.cmpImpactFilesMore(total - files.length)}</li>
    ) : null;
  return (
    <details className='cmp-impact-files'>
      <summary>{copy.cmpImpactFilesSummary(total, Number(s.patchFileCount) || 0)}</summary>
      <ul className='cmp-impact-file-list'>
        {files.map((file, i) => {
          const tags = [
            <span key='st' className={statusClass(file.status)}>
              {(copy.cmpImpactFileStatus as Record<string, string>)[file.status] || file.status}
            </span>,
            <span key='cnt' className='mono muted-sm'>
              {"+" + (Number(file.additions) || 0) + " / -" + (Number(file.deletions) || 0)}
            </span>,
          ];
          if (file.binary) tags.push(<span key='bin' className='tag'>{copy.cmpImpactFileBinary}</span>);
          else if (file.segments)
            tags.push(<span key='seg' className='tag'>{copy.cmpImpactFileSegments(Number(file.segments))}</span>);
          if (file.patchTruncated)
            tags.push(<span key='tr' className='tag tag--warning'>{copy.cmpImpactFileTruncated}</span>);
          return (
            <li key={file.path + "-" + i}>
              <div className='cmp-impact-file'>
                {file.previousPath ? <div className='cmp-impact-file-prev muted-sm'>{file.previousPath} →</div> : null}
                <span className='cmp-impact-file-path mono'>{file.path}</span>
                <span className='cmp-impact-file-tags'>{tags}</span>
              </div>
            </li>
          );
        })}
        {more}
      </ul>
    </details>
  );
}

function progressNode(entry: ImpactRowState, copy: Copy) {
  const p = entry.progress ?? null;
  if (!p || !Number(p.total)) return null;
  const text = p.phase === 'merge' || p.phase === 'reduce'
    ? copy.cmpImpactProgressConsolidating
    : copy.cmpImpactProgressBatch(Number(p.done) || 0, Number(p.total));
  return <div className='cmp-impact-progress'>{text}</div>;
}

function ErrorBanner({ entry, copy }: { entry: ImpactRowState; copy: Copy }) {
  const failure = entry.failure ?? null;
  const stepName = failure ? copy.cmpImpactStepNames[failure.step] || '' : '';
  const head = stepName ? copy.cmpImpactErrorAt(stepName, entry.error || '') : entry.error || '';
  // INTERNAL_ERROR 是宿主对一切处理器异常的统一码，单独看没有信息量，不展示
  const code = failure && failure.code && failure.code !== 'INTERNAL_ERROR' ? failure.code : '';
  const hint =
    failure && failure.kind === 'network'
      ? copy.cmpImpactNetworkHint
      : failure && failure.kind === 'timeout'
        ? copy.cmpImpactTimeoutHint
        : '';
  return (
    <div className='ai-error-banner' role='alert'>
      <strong>{copy.cmpImpactFailed}</strong>
      <span title={failure ? copy.cmpImpactFailedAction(failure.action) : undefined}>{head}</span>
      {code ? <span className='tag mono'>{code}</span> : null}
      {hint ? <div className='cmp-impact-note cmp-impact-error-hint'>{hint}</div> : null}
    </div>
  );
}

interface CommitImpactDetailProps {
  /** 提交行键（仓库 × 完整 SHA）：回调按它分发。 */
  impactKey: string;
  entry: ImpactRowState;
  panelId: string;
  copy: Copy;
  /** 当前毫秒（父组件每秒重渲染）：驱动「已用 N 秒」。 */
  nowMs: number;
  onCopy: (key: string) => void;
  onRegen: (key: string) => void;
  onClose: (key: string) => void;
}

export function CommitImpactDetail({ impactKey, entry, panelId, copy, nowMs, onCopy, onRegen, onClose }: CommitImpactDetailProps) {
  if (!entry.open) return null;
  const titleId = panelId + "-title";
  const analysis = entry.status === "ready" ? entry.analysis : null;
  const ready = Boolean(analysis);
  const model = analysis?.model || '';
  const missingSections = analysis?.basis?.coverage?.missingSections ?? [];
  const sectionNames = copy.cmpImpactSectionNames as Record<string, string>;
  const missingNames = missingSections
    .map((m) => sectionNames[m] || m)
    .join(copy.cmpImpactListSep);
  const elapsed = entry.startedAt
    ? Math.max(0, Math.floor((nowMs - entry.startedAt) / 1000))
    : 0;

  let body;
  if (entry.status === "loading") {
    // 分析要等模型跑完：转动的加载态 + 分批进度 + 已用时长（与差异说明的加载态同一语言）。
    body = (
      <>
        <AiRunningState title={copy.cmpImpactRunningTitle} hint={copy.cmpImpactRunningHint} />
        {progressNode(entry, copy)}
        <div className='ai-running-elapsed' data-cmp-impact-elapsed={String(entry.startedAt)} aria-hidden='true'>
          {copy.cmpImpactElapsed(elapsed)}
        </div>
      </>
    );
  } else if (entry.status === "error") {
    body = <ErrorBanner entry={entry} copy={copy} />;
  } else if (analysis) {
    body = (
      <>
        {missingSections.length ? (
          <div className='cmp-impact-note'>{copy.cmpImpactMissingSections(missingNames)}</div>
        ) : null}
        <div className='doc-preview-box doc-preview-box--rich'>
          <SafeMarkdown text={analysis.content || ""} />
        </div>
      </>
    );
  } else {
    body = null;
  }

  const subjectBlock =
    ready && analysis ? (
      <>
        <dl className='cmp-impact-subject'>
          {impactSubjectPairs(analysis, copy).map(([label, value]) => (
            <FragmentWrap key={label} label={label} value={value} />
          ))}
        </dl>
        <FilesList subject={analysis.subject} copy={copy} />
      </>
    ) : null;

  return (
    <td colSpan={5}>
      <div className='cmp-impact-panel' role='region' aria-labelledby={titleId}>
        <div className='cmp-impact-head'>
          <div className='row gap-8'>
            <ThunderboltOutlined aria-hidden='true' />
            <b id={titleId}>{copy.cmpImpactTitle}</b>
            {model ? <span className='tag mono'>{model}</span> : null}
          </div>
          <div className='row gap-8'>
            {ready ? (
              <Button type='text' icon={<CopyOutlined />} onClick={() => onCopy(impactKey)}>
                {copy.cmpImpactCopy}
              </Button>
            ) : null}
            {entry.status === "ready" || entry.status === "error" ? (
              <Button type='text' icon={<ThunderboltOutlined />} onClick={() => onRegen(impactKey)}>
                {entry.status === "error" ? copy.cmpImpactRetry : copy.cmpImpactRegen}
              </Button>
            ) : null}
            <Button type='text' icon={<CloseOutlined />} aria-label={copy.cmpImpactClose} title={copy.cmpImpactClose} onClick={() => onClose(impactKey)} />
          </div>
        </div>
        {subjectBlock}
        <div className='cmp-impact-body'>{body}</div>
      </div>
    </td>
  );
}

function FragmentWrap({ label, value }: { label: string; value: string }) {
  return (
    <>
      <dt>{label}</dt>
      <dd>{value}</dd>
    </>
  );
}
