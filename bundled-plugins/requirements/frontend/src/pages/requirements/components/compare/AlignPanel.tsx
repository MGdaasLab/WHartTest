import type { ReactNode } from 'react';
import { Button } from 'antd';
import { DiffOutlined, ThunderboltOutlined } from '@ant-design/icons';
import { formatTime } from '../../utils/format';
import type { Copy } from '../../../../i18n';
import type { AlignItem, AlignMode, AlignReportView } from './types';
import { AiRunningState, EmptyState, PrioBadge, SeverityTag, TagAccent, TagDanger } from './ui';

/**
 * 需码对照页签（renderCompareAlignPanel 的 React 移植）：全量对照（对账总结 + 已覆盖 / 未覆盖 /
 * 代码新增 / 疑似删除四列）、带需求影响的新口径（受影响需求点 / 代码新增 / 疑似删除 + 疑似漏实现横条）、
 * 旧口径（已匹配 / 疑似漏实现 / 需求外改动）。截断 / 超限横幅成对出现，报告永不默默装完整。
 */

interface AlignPanelProps {
  copy: Copy;
  /** 渲染视图（由原始报告派生）。 */
  report: AlignReportView | null;
  /** 新口径判定：原始报告里带 impactedRequirements / addedByCode / removedByCode 任一键（旧报告没有）。 */
  hasNewReqImpact: boolean;
  model: string;
  updatedAt: string;
  loading: boolean;
  /** 恢复出来的「进行中」条目对应当前键（只读呈现，不可重复发起）。 */
  restored: boolean;
  error: string;
  mode: AlignMode;
  /** 全量对照的基线版本名（最早项目版本）。 */
  fullBaselineName: string;
  /** 当前文档修订差异是否已加载（增量对照的范围徽标据此切换）。 */
  hasDocDiff: boolean;
  heroOpen: boolean;
  onSetHeroOpen: (open: boolean) => void;
  runLabel: string;
  onRun: () => void;
  onOpenReq: (reqId: string) => void;
  onArchive: (reqId: string, idx: number) => void;
}

/** 报告的不完整性备注：截断 / 超限的任何一种已知缩短都要浮出来（WHTEST-1034/1039/1040/1148/1154/1155）。 */
export function compareTruncNotes(report: AlignReportView, copy: Copy): string[] {
  const notes: string[] = [];
  if (report.truncatedRepaired) notes.push(copy.cmpTruncatedRepairHint);
  if (report.baselineTruncated) notes.push(copy.cmpBaselineTruncatedHint);
  if (report.changesetTruncated) notes.push(copy.cmpChangesetTruncatedHint);
  if (report.docTruncated) notes.push(copy.cmpDocTruncatedHint);
  if (report.truncatedLists) notes.push(copy.cmpTruncatedHint);
  return notes;
}

function coverageClass(cov: number): string {
  return cov >= 80 ? 'tag tag--success' : cov >= 50 ? 'tag tag--warning' : 'tag tag--danger';
}

function ReqRef({ item, onOpenReq }: { item: AlignItem; onOpenReq: (id: string) => void }) {
  if (item.reqId) {
    return (
      <Button type="text" className="align-req-link" onClick={() => onOpenReq(item.reqId as string)}>
        {item.reqCode || ''}
      </Button>
    );
  }
  if (item.reqCode) return <span className="tag mono">{item.reqCode}</span>;
  return null;
}

/** 已补录条目只读展示：跳到补录出的需求（「补录为需求」入口已下线，报告里不再发起新补录）。 */
function AdoptedReqLink({
  item,
  copy,
  onOpenReq,
}: {
  item: AlignItem;
  copy: Copy;
  onOpenReq: (id: string) => void;
}) {
  if (!item.adoptedReqCode) return null;
  return (
    <Button
      type="text"
      className="align-req-link"
      onClick={() => onOpenReq(item.adoptedReqId || '')}
    >
      {copy.cmpAdoptedReqTag(item.adoptedReqCode)}
    </Button>
  );
}

function ModuleTag({ name }: { name?: string }) {
  return name ? <span className="tag">{name}</span> : <span />;
}

export function AlignPanel({
  copy,
  report,
  hasNewReqImpact,
  model,
  updatedAt,
  loading,
  restored,
  error,
  mode,
  fullBaselineName,
  hasDocDiff,
  heroOpen,
  onSetHeroOpen,
  runLabel,
  onRun,
  onOpenReq,
  onArchive,
}: AlignPanelProps) {
  const full = mode === 'full';

  if (loading || restored) {
    return (
      <div className="compare-panel">
        <AiRunningState
          title={full ? copy.cmpFullAlignRunningTitle : copy.cmpAlignRunningTitle}
          hint={full ? copy.cmpFullAlignRunningHint : copy.cmpAlignRunningHint}
        />
      </div>
    );
  }

  if (error) {
    return (
      <div className="compare-panel">
        <EmptyState
          icon={<DiffOutlined />}
          title={error}
          actions={
            <Button type="primary" icon={<ThunderboltOutlined />} onClick={onRun}>
              {runLabel}
            </Button>
          }
        />
      </div>
    );
  }

  if (!report) {
    return (
      <div className="compare-panel">
        <EmptyState
          icon={<ThunderboltOutlined />}
          title={full ? copy.cmpFullAlignEmptyTitle : copy.cmpAlignEmptyTitle}
          desc={full ? copy.cmpFullAlignEmptyDesc : copy.cmpAlignEmptyDesc}
          actions={
            <Button type="primary" icon={<ThunderboltOutlined />} onClick={onRun}>
              {runLabel}
            </Button>
          }
        />
      </div>
    );
  }

  const impacted = report.impactedRequirements;
  const addedCode = report.addedByCode;
  const removedCode = report.removedByCode;
  const matched = report.matched;
  const missing = report.missingInCode;
  const extra = report.extraInCode;
  const cov = Number(report.coverageRate || 0);
  const truncNotes = compareTruncNotes(report, copy);
  const truncBanner = truncNotes.length ? (
    <div className="tag tag--warning align-trunc-banner" role="status">
      {truncNotes.join(' ')}
    </div>
  ) : null;
  const covPill = (
    <div className="align-cov-pill">
      <span className="muted-sm">{copy.cmpAlignCoverage}</span>
      <span className={coverageClass(cov) + ' mono'}>{cov}%</span>
    </div>
  );
  const metaLine = (
    <div className="align-hero-meta">
      {model ? <span className="tag mono">{model}</span> : null}
      {updatedAt ? <span className="muted-sm">{formatTime(updatedAt)}</span> : null}
    </div>
  );

  if (report.mode === 'full') {
    // 全量对照：每条存量需求都要有结论（已覆盖 / 未覆盖），另有代码里多出的功能与疑似删除。
    const coveredList = impacted.length ? (
      impacted.map((m, i) => (
        <div className="align-item" key={keyOf(m, i)}>
          <div className="align-item-head">
            <div className="row gap-4" style={{ flexWrap: 'wrap' }}>
              <ReqRef item={m} onOpenReq={onOpenReq} />
              <b>{m.reqTitle || ''}</b>
            </div>
            <SeverityTag level={m.risk} copy={copy} fallback="low" />
          </div>
          {m.codeEvidence ? <div className="align-item-sub">{m.codeEvidence}</div> : null}
          {m.impactSummary ? <div className="align-item-note">{m.impactSummary}</div> : null}
          {m.testFocus ? (
            <div className="align-item-note">
              <b>{copy.cmpTestFocusLabel}：</b>
              {m.testFocus}
            </div>
          ) : null}
        </div>
      ))
    ) : (
      <NoneNote copy={copy} />
    );
    const uncoveredList = missing.length ? (
      missing.map((m, i) => (
        <div className="align-item" key={keyOf(m, i)}>
          <div className="align-item-head">
            <div className="row gap-4" style={{ flexWrap: 'wrap' }}>
              <ReqRef item={m} onOpenReq={onOpenReq} />
              <b>{m.reqTitle || m.requirementChange || ''}</b>
            </div>
            <SeverityTag level={m.severity} copy={copy} fallback="high" />
          </div>
          {m.reason ? (
            <div className="align-item-note">
              <b>{copy.cmpReasonLabel}：</b>
              {m.reason}
            </div>
          ) : null}
          {m.action ? (
            <div className="align-item-note">
              <b>{copy.cmpActionLabel}：</b>
              {m.action}
            </div>
          ) : null}
        </div>
      ))
    ) : (
      <NoneNote copy={copy} />
    );
    const addedList = addedCode.length ? (
      addedCode.map((m, idx) => (
        <div className="align-item" key={keyOf(m, idx)}>
          <div className="align-item-head">
            <div className="row gap-4" style={{ flexWrap: 'wrap' }}>
              <PrioBadge priority={m.priority || 'P1'} />
              <b>{m.title || ''}</b>
            </div>
            <SeverityTag level={m.risk} copy={copy} fallback="medium" />
          </div>
          {m.codeEvidence ? <div className="align-item-sub">{m.codeEvidence}</div> : null}
          {m.description ? <div className="align-item-note">{m.description}</div> : null}
          <div className="align-item-actions">
            <ModuleTag name={m.moduleName} />
            <AdoptedReqLink item={m} copy={copy} onOpenReq={onOpenReq} />
          </div>
        </div>
      ))
    ) : (
      <NoneNote copy={copy} />
    );
    const removedList = removedCode.length ? (
      removedCode.map((m, idx) => (
        <div className="align-item" key={keyOf(m, idx)}>
          <div className="align-item-head">
            <div className="row gap-4" style={{ flexWrap: 'wrap' }}>
              <ReqRef item={m} onOpenReq={onOpenReq} />
              <b>{m.reqTitle || ''}</b>
            </div>
            <SeverityTag level={m.risk} copy={copy} fallback="high" />
          </div>
          {m.codeEvidence ? <div className="align-item-sub">{m.codeEvidence}</div> : null}
          {m.reason ? <div className="align-item-note">{m.reason}</div> : null}
          <div className="align-item-actions">
            <ModuleTag name={m.moduleName} />
            {m.archived ? (
              <span className="tag">{copy.cmpArchivedReqTag}</span>
            ) : m.reqId ? (
              <Button danger type="default" onClick={() => onArchive(m.reqId as string, idx)}>
                {copy.cmpArchiveReqBtn}
              </Button>
            ) : null}
          </div>
        </div>
      ))
    ) : (
      <NoneNote copy={copy} />
    );
    return (
      <div className="compare-panel">
        <details
          className="align-hero-box"
          open={heroOpen}
          onToggle={(e) => onSetHeroOpen((e.target as HTMLDetailsElement).open)}
        >
          <summary className="align-hero-summary">
            <span className="align-hero-summary-left">
              <span className="diff-sections-label">{copy.cmpFullSummaryLabel}</span>
              <TagAccent>{copy.cmpScopeFull}</TagAccent>
              {fullBaselineName ? (
                <span className="tag">{copy.cmpFullBaselineTag(fullBaselineName)}</span>
              ) : null}
            </span>
            <span className="diff-sections-counts">
              {truncNotes.length ? (
                <span className="tag tag--warning" title={truncNotes.join(' ')}>
                  {copy.cmpFullTruncTag}
                </span>
              ) : null}
              {covPill}
            </span>
          </summary>
          <div className="align-hero-body">
            <div className="align-summary">{report.summary}</div>
            {truncBanner}
            {metaLine}
          </div>
        </details>
        <div className="align-grid align-grid--full">
          <AlignCard title={copy.cmpFullCoveredTitle} count={impacted.length} countClass="tag tag--success" body={coveredList} />
          <AlignCard title={copy.cmpFullUncoveredTitle} count={missing.length} countClass="tag tag--danger" body={uncoveredList} />
          <AlignCard title={copy.cmpAddedByCodeTitle} count={addedCode.length} countClass="tag tag--accent" body={addedList} />
          <AlignCard title={copy.cmpRemovedByCodeTitle} count={removedCode.length} countClass="tag tag--warning" body={removedList} />
        </div>
      </div>
    );
  }

  if (hasNewReqImpact) {
    const scopeBadge = (
      <span className={hasDocDiff ? 'tag tag--accent' : 'tag tag--success'}>
        {hasDocDiff ? copy.cmpScopePrdAndCode : copy.cmpScopeCodeOnly}
      </span>
    );
    const missingStrip = missing.length ? (
      <section className="align-missing-strip">
        <div className="align-card-head">
          <span>{copy.cmpMissingInCodeTitle}</span>
          <TagDanger>{missing.length}</TagDanger>
        </div>
        <div className="align-missing-list">
          {missing.map((m, i) => (
            <div className="align-item" key={keyOf(m, i)}>
              <div className="align-item-head">
                <b>{m.requirementChange || ''}</b>
                <SeverityTag level={m.severity} copy={copy} fallback="high" />
              </div>
              {m.reason ? (
                <div className="align-item-note">
                  <b>{copy.cmpReasonLabel}：</b>
                  {m.reason}
                </div>
              ) : null}
              {m.action ? (
                <div className="align-item-note">
                  <b>{copy.cmpActionLabel}：</b>
                  {m.action}
                </div>
              ) : null}
            </div>
          ))}
        </div>
      </section>
    ) : null;
    return (
      <div className="compare-panel">
        <div className="align-hero">
          {scopeBadge}
          {hasDocDiff ? covPill : null}
          <div className="align-summary">{report.summary}</div>
          {truncBanner}
          {metaLine}
        </div>
        <div className="align-grid">
          <AlignCard
            title={copy.cmpImpactedReqsTitle}
            count={impacted.length}
            countClass="tag tag--warning"
            body={
              impacted.length ? (
                impacted.map((m, i) => (
                  <div className="align-item" key={keyOf(m, i)}>
                    <div className="align-item-head">
                      <div className="row gap-4" style={{ flexWrap: 'wrap' }}>
                        <ReqRef item={m} onOpenReq={onOpenReq} />
                        <b>{m.reqTitle || ''}</b>
                      </div>
                      <SeverityTag level={m.risk} copy={copy} fallback="medium" />
                    </div>
                    {m.codeEvidence ? <div className="align-item-sub">{m.codeEvidence}</div> : null}
                    {m.impactSummary ? <div className="align-item-note">{m.impactSummary}</div> : null}
                    {m.testFocus ? (
                      <div className="align-item-note">
                        <b>{copy.cmpTestFocusLabel}：</b>
                        {m.testFocus}
                      </div>
                    ) : null}
                  </div>
                ))
              ) : (
                <NoneNote copy={copy} />
              )
            }
          />
          <AlignCard
            title={copy.cmpAddedByCodeTitle}
            count={addedCode.length}
            countClass="tag tag--accent"
            body={
              addedCode.length ? (
                addedCode.map((m, idx) => (
                  <div className="align-item" key={keyOf(m, idx)}>
                    <div className="align-item-head">
                      <div className="row gap-4" style={{ flexWrap: 'wrap' }}>
                        <PrioBadge priority={m.priority || 'P1'} />
                        <b>{m.title || ''}</b>
                      </div>
                      <SeverityTag level={m.risk} copy={copy} fallback="medium" />
                    </div>
                    {m.codeEvidence ? <div className="align-item-sub">{m.codeEvidence}</div> : null}
                    {m.description ? <div className="align-item-note">{m.description}</div> : null}
                    <div className="align-item-actions">
                      <ModuleTag name={m.moduleName} />
                      <AdoptedReqLink item={m} copy={copy} onOpenReq={onOpenReq} />
                    </div>
                  </div>
                ))
              ) : (
                <NoneNote copy={copy} />
              )
            }
          />
          <AlignCard
            title={copy.cmpRemovedByCodeTitle}
            count={removedCode.length}
            countClass="tag tag--danger"
            body={
              removedCode.length ? (
                removedCode.map((m, idx) => (
                  <div className="align-item" key={keyOf(m, idx)}>
                    <div className="align-item-head">
                      <div className="row gap-4" style={{ flexWrap: 'wrap' }}>
                        <ReqRef item={m} onOpenReq={onOpenReq} />
                        <b>{m.reqTitle || ''}</b>
                      </div>
                      <SeverityTag level={m.risk} copy={copy} fallback="high" />
                    </div>
                    {m.codeEvidence ? <div className="align-item-sub">{m.codeEvidence}</div> : null}
                    {m.reason ? <div className="align-item-note">{m.reason}</div> : null}
                    <div className="align-item-actions">
                      <ModuleTag name={m.moduleName} />
                      {m.archived ? (
                        <span className="tag">{copy.cmpArchivedReqTag}</span>
                      ) : m.reqId ? (
                        <Button danger type="default" onClick={() => onArchive(m.reqId as string, idx)}>
                          {copy.cmpArchiveReqBtn}
                        </Button>
                      ) : null}
                    </div>
                  </div>
                ))
              ) : (
                <NoneNote copy={copy} />
              )
            }
          />
        </div>
        {missingStrip}
      </div>
    );
  }

  return (
    <div className="compare-panel">
      <div className="align-hero">
        {covPill}
        <div className="align-summary">{report.summary}</div>
        {truncBanner}
        {metaLine}
      </div>
      <div className="align-grid">
        <AlignCard
          title={copy.cmpMatchedTitle}
          count={matched.length}
          countClass="tag tag--success"
          body={
            matched.length ? (
              matched.map((m, i) => (
                <div className="align-item" key={keyOf(m, i)}>
                  <div className="align-item-head">
                    <b>{m.requirementChange || ''}</b>
                    <SeverityTag level={m.risk} copy={copy} fallback="low" />
                  </div>
                  <div className="align-item-sub">{m.codeEvidence || ''}</div>
                  {m.testFocus ? (
                    <div className="align-item-note">
                      <b>{copy.cmpTestFocusLabel}：</b>
                      {m.testFocus}
                    </div>
                  ) : null}
                </div>
              ))
            ) : (
              <NoneNote copy={copy} />
            )
          }
        />
        <AlignCard
          title={copy.cmpMissingTitle}
          count={missing.length}
          countClass="tag tag--danger"
          body={
            missing.length ? (
              missing.map((m, i) => (
                <div className="align-item" key={keyOf(m, i)}>
                  <div className="align-item-head">
                    <b>{m.requirementChange || ''}</b>
                    <SeverityTag level={m.severity} copy={copy} fallback="high" />
                  </div>
                  {m.reason ? (
                    <div className="align-item-note">
                      <b>{copy.cmpReasonLabel}：</b>
                      {m.reason}
                    </div>
                  ) : null}
                  {m.action ? (
                    <div className="align-item-note">
                      <b>{copy.cmpActionLabel}：</b>
                      {m.action}
                    </div>
                  ) : null}
                </div>
              ))
            ) : (
              <NoneNote copy={copy} />
            )
          }
        />
        <AlignCard
          title={copy.cmpExtraTitle}
          count={extra.length}
          countClass="tag tag--warning"
          body={
            extra.length ? (
              extra.map((m, i) => (
                <div className="align-item" key={keyOf(m, i)}>
                  <div className="align-item-head">
                    <b>{m.codeChange || ''}</b>
                    <SeverityTag level={m.severity} copy={copy} fallback="medium" />
                  </div>
                  {m.impact ? (
                    <div className="align-item-note">
                      <b>{copy.cmpImpactLabel}：</b>
                      {m.impact}
                    </div>
                  ) : null}
                  {m.testAdvice ? (
                    <div className="align-item-note">
                      <b>{copy.cmpAdviceLabel}：</b>
                      {m.testAdvice}
                    </div>
                  ) : null}
                </div>
              ))
            ) : (
              <NoneNote copy={copy} />
            )
          }
        />
      </div>
    </div>
  );
}

function keyOf(item: AlignItem, idx: number): string {
  return (item.reqId || item.title || item.requirementChange || item.codeChange || 'item') + '-' + idx;
}

function NoneNote({ copy }: { copy: Copy }) {
  return <div className="muted-sm">{copy.cmpNoneInSection}</div>;
}

function AlignCard({
  title,
  count,
  countClass,
  body,
}: {
  title: string;
  count: number;
  countClass: string;
  body: ReactNode;
}) {
  return (
    <section className="align-card">
      <div className="align-card-head">
        <span>{title}</span>
        <span className={countClass}>{count}</span>
      </div>
      <div className="align-card-body">{body}</div>
    </section>
  );
}


