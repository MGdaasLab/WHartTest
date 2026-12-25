import { Fragment } from 'react';
import { Button, Segmented } from 'antd';
import { DiffOutlined, ThunderboltOutlined } from '@ant-design/icons';
import { SafeMarkdown } from '../Markdown';
import { formatTime } from '../../utils/format';
import type { Copy } from '../../../../i18n';
import type { HostVersion } from '../../../../hooks/useHost';
import { CI } from './ci';
import type { ImpactState } from './ci';
import type { ChangesetData, ChangeDocData, CodeTab } from './types';
import { AiRunningState, EmptyState, TagAccent, TagPlain, TagOk } from './ui';
import { CommitImpactDetail } from './CommitImpactDetail';

/**
 * 代码变更页签（renderCompareCodePanel 的 React 移植）：变更集摘要条、
 * 提交记录（行内影响分析展开区）/ 变更文件 / AI 差异说明 三个局部页签。
 */

interface CodePanelProps {
  copy: Copy;
  pvs: HostVersion[];
  basePvId: string;
  targetPvId: string;
  changeset: ChangesetData | null;
  codeLoading: boolean;
  codeError: string;
  codeTab: CodeTab;
  onSetCodeTab: (tab: CodeTab) => void;
  changeDoc: ChangeDocData | null;
  /** 「AI 差异说明」转交占位进行中（页面不自跑模型，等待对话侧工具落库）。 */
  changeDocHandoffPending: boolean;
  changeDocError: string;
  onGenerateDoc: () => void;
  /** 提交影响分析的行级状态（utils/commitImpact.js 状态机，可变对象）。 */
  impactState: ImpactState | null;
  /** 当前毫秒（父组件每秒重渲染）：驱动加载态的「已用 N 秒」。 */
  nowMs: number;
  onToggleImpact: (key: string) => void;
  onImpactRun: (key: string, force?: boolean) => void;
  onImpactCopy: (key: string) => void;
  onImpactClose: (key: string) => void;
}

function fileTagClass(status: string): string {
  if (status === 'added') return 'tag tag--success';
  if (status === 'deleted') return 'tag tag--danger';
  return 'tag tag--warning';
}

export function CodePanel({
  copy,
  pvs,
  basePvId,
  targetPvId,
  changeset,
  codeLoading,
  codeError,
  codeTab,
  onSetCodeTab,
  changeDoc,
  changeDocHandoffPending,
  changeDocError,
  onGenerateDoc,
  impactState,
  nowMs,
  onToggleImpact,
  onImpactRun,
  onImpactCopy,
  onImpactClose,
}: CodePanelProps) {
  const hasPair = pvs.length >= 2 && Boolean(basePvId && targetPvId) && basePvId !== targetPvId;
  if (!hasPair) {
    return (
      <div className="compare-panel">
        <EmptyState icon={<DiffOutlined />} title={copy.cmpNeedTwoPvTitle} desc={copy.cmpNeedTwoPvDesc} />
      </div>
    );
  }
  if (codeLoading) {
    return (
      <div className="compare-panel">
        <AiRunningState title={copy.cmpCodeLoading} hint={copy.cmpLoadingHint} />
      </div>
    );
  }
  if (codeError) {
    return (
      <div className="compare-panel">
        <EmptyState icon={<DiffOutlined />} title={codeError} />
      </div>
    );
  }
  const cs = changeset;
  const noChangeset = !cs || cs.status === 'no_baseline' || cs.status === 'unavailable';
  if (noChangeset) {
    const failMsg = cs && cs.failed.length
      ? cs.failed
          .map((f) => (f.repoName ? f.repoName + ': ' + f.errorMessage : f.errorMessage))
          .filter(Boolean)
          .join('；')
      : '';
    return (
      <div className="compare-panel">
        <EmptyState icon={<DiffOutlined />} title={copy.cmpNoCodeChanges} desc={failMsg} />
      </div>
    );
  }

  const summary = cs.summary;
  const commits = cs.commits;
  const files = cs.files;
  const doc = changeDoc?.doc ?? null;
  const hasDoc = Boolean(doc && doc.content);
  const docBtnLabel = hasDoc ? copy.cmpRegenCodeDoc : copy.cmpGenCodeDoc;

  // 提交记录行内「影响分析」：行键 = 仓库 × 完整 SHA，展开 / 加载 / 结果状态在行级状态机里。
  const impactRows = commits.map((c, idx) => {
    const key = CI.keyOf(c);
    const entry = impactState ? CI.row(impactState, key) : null;
    return { key, idx, entry, open: Boolean(entry && entry.open) };
  });

  const commitsTable = commits.length ? (
    <table className="req-table code-table">
      <thead>
        <tr>
          <th className="col-code-sha">{copy.cmpCodeColCommit}</th>
          <th>{copy.cmpCodeColSummary}</th>
          <th className="col-code-repo">{copy.cmpCodeColRepo}</th>
          <th className="col-code-time">{copy.cmpCodeColTime}</th>
          <th className="col-code-act">{copy.cmpImpactColActions}</th>
        </tr>
      </thead>
      <tbody>
        {commits.map((c, idx) => {
          const row = impactRows[idx];
          const iso = CI.commitIsoTime(c);
          const panelId = 'cmp-impact-' + idx;
          return (
            <Fragment key={row.key || idx}>
              <tr>
                <td className="col-code-sha mono">{CI.shortSha(c.sha)}</td>
                <td>{c.summary}</td>
                <td className="col-code-repo">{c.repoName || '-'}</td>
                <td className="col-code-time muted-sm">{iso ? formatTime(iso) : '-'}</td>
                <td className="col-code-act">
                  <Button
                    type="text"
                    className="cmp-impact-toggle"
                    icon={<ThunderboltOutlined />}
                    aria-expanded={row.open ? 'true' : 'false'}
                    aria-controls={panelId}
                    title={copy.cmpImpactActionTitle(CI.shortSha(c.sha))}
                    onClick={() => onToggleImpact(row.key)}
                  >
                    {copy.cmpImpactAction}
                  </Button>
                </td>
              </tr>
              {row.open && row.entry ? (
                <tr className="cmp-impact-row" id={panelId} data-cmp-impact-row={row.key}>
                  <CommitImpactDetail
                    impactKey={row.key}
                    entry={row.entry}
                    panelId={panelId}
                    copy={copy}
                    nowMs={nowMs}
                    onCopy={onImpactCopy}
                    onRegen={(k) => onImpactRun(k, true)}
                    onClose={onImpactClose}
                  />
                </tr>
              ) : null}
            </Fragment>
          );
        })}
      </tbody>
    </table>
  ) : (
    <EmptyState icon={<DiffOutlined />} title={copy.cmpNoCodeChanges} />
  );

  const filesTable = files.length ? (
    <table className="req-table code-table">
      <thead>
        <tr>
          <th>{copy.cmpCodeColFile}</th>
          <th className="col-code-repo">{copy.cmpCodeColRepo}</th>
          <th className="col-code-fstat">{copy.cmpCodeColStatus}</th>
        </tr>
      </thead>
      <tbody>
        {files.map((f, i) => (
          <tr key={(f.repoId || f.repoName || '') + '/' + f.path + '-' + i}>
            <td className="mono">{f.path}</td>
            <td className="col-code-repo">{f.repoName || '-'}</td>
            <td className="col-code-fstat">
              <span className={fileTagClass(f.status)}>{f.status || 'modified'}</span>
            </td>
          </tr>
        ))}
      </tbody>
    </table>
  ) : (
    <EmptyState icon={<DiffOutlined />} title={copy.cmpNoCodeChanges} />
  );

  const docTab = (
    <>
      <div className="code-doc-head">
        <div className="row gap-8">
          <b>{copy.cmpCodeDocTitle}</b>
          {hasDoc && doc?.model ? <span className="tag mono">{doc.model}</span> : null}
        </div>
        <Button
          type={hasDoc ? 'default' : 'primary'}
          icon={<ThunderboltOutlined />}
          onClick={() => onGenerateDoc()}
        >
          {docBtnLabel}
        </Button>
      </div>
      <div className="code-list-scroll">
        <div className="code-doc-body">
          {changeDocHandoffPending ? (
            <AiRunningState title={copy.cmpCodeDocTitle} hint={copy.analysisHandoffNotice} />
          ) : changeDocError ? (
            <div className="muted-sm" style={{ color: 'var(--danger)' }}>
              {changeDocError}
            </div>
          ) : hasDoc && doc ? (
            <div className="doc-preview-box">
              <SafeMarkdown text={doc.content} />
            </div>
          ) : (
            <EmptyState icon={<ThunderboltOutlined />} title={copy.cmpCodeDocTitle} desc={copy.cmpCodeDocEmpty} />
          )}
        </div>
      </div>
    </>
  );

  const tabOptions = [
    { label: copy.cmpCodeCommitsTab + ' (' + commits.length + ')', value: 'commits' as CodeTab },
    { label: copy.cmpCodeFilesTab + ' (' + files.length + ')', value: 'files' as CodeTab },
    { label: copy.cmpCodeDocTab, value: 'doc' as CodeTab },
  ];

  return (
    <div className="compare-panel">
      <div className="code-summary-strip">
        <TagAccent>{copy.cmpCodeStatsCommits(summary?.commits ?? commits.length)}</TagAccent>
        <TagOk>{copy.cmpCodeStatsFiles(summary?.files ?? files.length)}</TagOk>
        <TagPlain>{copy.cmpCodeStatsContribs(summary?.contributors || 0)}</TagPlain>
        {cs.truncated ? <span className="muted-sm">{copy.cmpTruncatedHint}</span> : null}
      </div>
      <div className="code-list-card">
        <div className="code-list-head">
          <Segmented options={tabOptions} value={codeTab} onChange={(v) => onSetCodeTab(v as CodeTab)} />
          {codeTab === 'doc' && !hasDoc ? <span className="count-badge">{copy.cmpCodeDocTabNone}</span> : null}
        </div>
        {codeTab === 'doc' ? (
          docTab
        ) : (
          <div className="code-list-scroll">{codeTab === 'files' ? filesTable : commitsTable}</div>
        )}
      </div>
    </div>
  );
}
