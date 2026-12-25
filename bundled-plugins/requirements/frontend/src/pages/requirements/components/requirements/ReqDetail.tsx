import { useState } from 'react';
import { Button, Tabs, Tooltip } from 'antd';
import type { ReactNode } from 'react';
import {
  ArrowLeft,
  ChevronLeft,
  ChevronRight,
  Clock,
  FileText,
  GitBranch,
  Layers,
  Pencil,
} from 'lucide-react';
import type { Copy } from '../../../../i18n';
import type { Requirement } from '../../../../types';
import { SafeMarkdown } from '../Markdown';
import { formatTime } from '../../utils/format';
import type { LinkedCasesBucket, UiCasesBucket } from './shared';
import { AppDrawer } from '../../../../components/drawer';

export interface ReqDetailProps {
  req: Requirement;
  navInfo: { index: number; total: number } | null;
  copy: Copy;
  casesVisible: boolean;
  casesEntry: LinkedCasesBucket | null;
  /** UI 自动化用例组（ui-automation 不可用 / 未取到时为 null，整组不显示）。 */
  uiCasesEntry: UiCasesBucket | null;
  casesStatus: 'loading' | 'error' | 'ready' | null;
  casesReason: string;
  showCaseVersion: boolean;
  versionName: (id: string) => string;
  onBack: () => void;
  onPrev: () => void;
  onNext: () => void;
  onEdit: () => void;
  onDelete: () => void;
  onOpenCase: (caseId: string) => void;
}

function PrioTag({ value }: { value: unknown }) {
  const p = value === 'P0' || value === 'P2' ? value : 'P1';
  return <span className={'prio prio--' + p}>{p}</span>;
}

function changeChipOf(req: Requirement, copy: Copy) {
  const tag = String(req.changeTag || '');
  const label = (copy.changeTags as Record<string, string>)[tag];
  if (!tag || !label) return null;
  const cls = tag === 'new' ? 'tag--accent' : tag === 'deleted' ? 'tag--deleted' : 'tag--warning';
  return <span className={'tag ' + cls}>{label}</span>;
}

function originChipOf(req: Requirement, copy: Copy) {
  const code = String(req.originReqCode || '');
  return code ? <span className="tag mono req-origin-tag">{copy.splitOriginBadge(code)}</span> : null;
}

/** 需求详情：面包屑 + 概览三卡（描述 / 验收标准 / 关联用例）+ 变更记录 + 需求属性。 */
export function ReqDetail({
  req,
  navInfo,
  copy,
  casesVisible,
  casesEntry,
  uiCasesEntry,
  casesStatus,
  casesReason,
  showCaseVersion,
  versionName,
  onBack,
  onPrev,
  onNext,
  onEdit,
  onDelete,
  onOpenCase,
}: ReqDetailProps) {
  const [tab, setTab] = useState('overview');
  const acceptance = Array.isArray(req.acceptanceCriteria) ? req.acceptanceCriteria : [];
  const history = Array.isArray(req.history) ? req.history : [];
  const tags = Array.isArray(req.tags) ? req.tags.map((t) => String(t)) : [];
  const documentVersion = String(req.documentVersion || '');

  const casesBody = (() => {
    if (!casesEntry) {
      return casesStatus === 'error'
        ? <p className="muted-sm" role="alert">{casesReason || copy.linkedCasesLoadFailed}</p>
        : <p className="muted-sm" role="status">{copy.linkedCasesLoading}…</p>;
    }
    const uiCases = uiCasesEntry ? uiCasesEntry.cases : [];
    const functionalTotal = Number(casesEntry.total) || 0;
    const uiTotal = uiCasesEntry ? Number(uiCasesEntry.total) || 0 : 0;
    if (functionalTotal + uiTotal <= 0) {
      return <p className="muted-sm">{copy.linkedCasesEmptyHint(String(req.code || ''))}</p>;
    }
    const execLabel = (status: string) => (copy.uiExecLabels as Record<string, string>)[status] || status;
    // UI 自动化用例组：有数据才整组出现（组头带来源与计数），未装 / 停用 / 未授权时静默缺席。
    const uiGroup = uiCases.length ? (
      <>
        <div className="req-cases-group-title">
          {copy.linkedCasesGroupUi}
          <span className="tab-count">{uiTotal}</span>
        </div>
        <ul className="req-cases-list">
          {uiCases.map((c) => {
            const version = showCaseVersion && c.versionId ? versionName(c.versionId) || c.versionId : '';
            return (
              <li key={c.id || c.code || c.title} className="req-case-item">
                <span className="req-case-code mono">{c.code || '-'}</span>
                <span className="req-case-title">{c.title || '-'}</span>
                <span className="req-case-meta">
                  {/* {c.module ? <span className="req-case-module">{c.module}</span> : null} */}
                  <PrioTag value={c.priority} />
                  <span>{copy.linkedCaseSteps(c.stepsCount)}</span>
                </span>
                {c.execStatus ? (
                  <span className={'status-pill status-pill--' + c.execStatus}>{execLabel(c.execStatus)}</span>
                ) : null}
                {/* {version ? <span className="tag mono req-case-version">{version}</span> : null} */}
              </li>
            );
          })}
        </ul>
      </>
    ) : null;
    if (!(functionalTotal > 0)) return uiGroup;
    return (
      <>
        {uiGroup ? (
          <div className="req-cases-group-title">
            {copy.linkedCasesGroupFunctional}
            <span className="tab-count">{functionalTotal}</span>
          </div>
        ) : null}
        <ul className="req-cases-list">
          {casesEntry.cases.map((c) => {
            const statusLabel = (copy.caseStatusLabels as Record<string, string>)[c.status] || c.status;
            const version = showCaseVersion && c.versionId ? versionName(c.versionId) || c.versionId : '';
            return (
              <li key={c.id || c.code || c.title} className="req-case-item">
                <span className="req-case-code mono">{c.code || '-'}</span>
                {c.id ? (
                  <div
                    className="req-case-title req-case-open"
                    title={copy.linkedCaseOpen}
                    onClick={() => onOpenCase(c.id)}
                  >
                    {c.title || '-'}
                  </div>
                ) : (
                  <span className="req-case-title">{c.title || '-'}</span>
                )}
                <span className="req-case-meta">
                  {/* {c.module ? <span className="req-case-module">{c.module}</span> : null} */}
                  <PrioTag value={c.priority} />
                  <span>{copy.linkedCaseSteps(c.stepsCount)}</span>
                </span>
                <span className={'status-pill status-pill--' + c.status}>{statusLabel}</span>
                {/* {version ? <span className="tag mono req-case-version">{version}</span> : null} */}
              </li>
            );
          })}
        </ul>
        {casesEntry.total > casesEntry.cases.length ? (
          <div className="muted-sm req-cases-note">{copy.linkedCasesTruncated(casesEntry.cases.length, casesEntry.total)}</div>
        ) : null}
        {uiGroup}
      </>
    );
  })();

  const casesTotal = casesEntry
    ? (Number(casesEntry.total) || 0) + (uiCasesEntry ? Number(uiCasesEntry.total) || 0 : 0)
    : null;

  const historyBody = history.length ? (
    <div className="timeline">
      {history.map((h, i) => {
        const o = (h && typeof h === 'object' ? h : {}) as Record<string, unknown>;
        return (
          <div key={i} className="timeline-item">
            <div>
              <strong>{String(o.summary || '-')}</strong>
              <div className="muted-sm">{String(o.actor || '')} · {String(o.action || '')}</div>
            </div>
            <span className="muted-sm">{formatTime(o.createdAt)}</span>
          </div>
        );
      })}
    </div>
  ) : (
    <div className="muted-sm">-</div>
  );

  const attrItem = (label: string, content: ReactNode) => (
    <div className="attr-item"><label>{label}</label><div>{content}</div></div>
  );

  return (
    <AppDrawer open onClose={onBack} title={req.title} size={780}>
      <div className="req-view-detail" style={{ height: '100%', overflow: 'auto' }}>
      <div className="detail-inner">
        <nav className="detail-crumb" aria-label="breadcrumb">
          <div className="detail-crumb-left">
            <Button type="text" icon={<ArrowLeft size={14} />} onClick={onBack}>
              {copy.backToList}
            </Button>
            <span>/</span>
            <span>{String(req.documentName || '-')}</span>
            <span>/</span>
            <span>{String(req.moduleName || '-')}</span>
            <span>/</span>
            <span className="mono">{String(req.code || '')}</span>
          </div>
          {navInfo && navInfo.total > 1 ? (
            <Tooltip title={copy.detailShortcutHint}>
              <div className="detail-nav">
                <span className="detail-nav-pos mono">{copy.detailPos(navInfo.index + 1, navInfo.total)}</span>
                <div className="detail-nav-group" role="group" aria-label={copy.detailShortcutHint}>
                  <Button
                    icon={<ChevronLeft size={14} />}
                    disabled={navInfo.index <= 0}
                    onClick={onPrev}
                  >
                    {copy.prevReq}
                  </Button>
                  <Button
                    disabled={navInfo.index >= navInfo.total - 1}
                    onClick={onNext}
                  >
                    {copy.nextReq}
                    <ChevronRight size={14} />
                  </Button>
                </div>
              </div>
            </Tooltip>
          ) : null}
        </nav>
        <header className="detail-hero">
          <div className="detail-hero-top">
            <div>
              <div className="row gap-8">
                <span className="tag mono">{String(req.code || '')}</span>
                <PrioTag value={req.priority} />
                {req.archived ? (
                  <span className="status-pill status-pill--unreviewed">{copy.statusLabels.archived}</span>
                ) : null}
                {changeChipOf(req, copy)}
                {originChipOf(req, copy)}
              </div>
              <h1 className="detail-title">{req.title}</h1>
              <div className="detail-meta">
                <span className="detail-meta-item">
                  <FileText size={13} aria-hidden="true" />
                  {String(req.documentName || '-')} {documentVersion ? <em className="mono">{documentVersion}</em> : null}
                </span>
                <span className="detail-meta-item"><Layers size={13} aria-hidden="true" />{String(req.moduleName || '-')}</span>
                <span className="detail-meta-item">
                  <GitBranch size={13} aria-hidden="true" />
                  {String(req.projectVersionName || copy.unassignedVersion)}
                </span>
                <span className="detail-meta-item"><Clock size={13} aria-hidden="true" />{formatTime(req.updatedAt)}</span>
              </div>
            </div>
            <div className="row gap-8">
              <Button icon={<Pencil size={13} />} onClick={onEdit}>{copy.editReq}</Button>
              <Button danger onClick={onDelete}>{copy.actionDelete}</Button>
            </div>
          </div>
          <div className={'detail-kpis' + (casesVisible ? '' : ' detail-kpis--3')}>
            <div className="kpi-box"><div className="kpi-label">{copy.acceptanceTitle}</div><div className="kpi-val">{acceptance.length}</div></div>
            <div className="kpi-box"><div className="kpi-label">{copy.colPriority}</div><div className="kpi-val" style={{ fontSize: 15 }}><PrioTag value={req.priority} /></div></div>
            <div className="kpi-box"><div className="kpi-label">{copy.tabHistory}</div><div className="kpi-val">{history.length}</div></div>
            {casesVisible ? (
              <div className="kpi-box">
                <div className="kpi-label">{copy.linkedCasesTitle}</div>
                <div className="kpi-val">{casesTotal === null ? '…' : casesTotal}</div>
              </div>
            ) : null}
          </div>
        </header>
        <div className="tabs-shell">
          <Tabs
            activeKey={tab}
            onChange={setTab}
            items={[
              {
                key: 'overview',
                label: copy.tabOverview,
                children: (
                  <div>
                    <div className="card-box">
                      <h3 className="card-box-title">{copy.reqDescription}</h3>
                      {req.description
                        ? <SafeMarkdown text={req.description} />
                        : <p className="muted-sm">{copy.noDescription}</p>}
                    </div>
                    <div className="card-box mt-12">
                      <h3 className="card-box-title">{copy.acceptanceTitle}</h3>
                      {acceptance.length ? (
                        <ol className="ac-list">
                          {acceptance.map((a, i) => <li key={i}>{String(a)}</li>)}
                        </ol>
                      ) : (
                        <p className="muted-sm">{copy.noAcceptance}</p>
                      )}
                    </div>
                    {casesVisible ? (
                      <div className="card-box mt-12 req-detail-cases">
                        <h3 className="card-box-title">
                          <span className="req-detail-cases-title">
                            {copy.linkedCasesTitle}
                            {casesTotal !== null ? <span className="tab-count">{casesTotal}</span> : null}
                          </span>
                        </h3>
                        {casesBody}
                      </div>
                    ) : null}
                  </div>
                ),
              },
              {
                key: 'history',
                label: (
                  <span>
                    {copy.tabHistory}
                    <span className="tab-count">{history.length}</span>
                  </span>
                ),
                children: historyBody,
              },
              {
                key: 'attributes',
                label: copy.tabAttributes,
                children: (
                  <div className="attr-grid">
                    {attrItem(copy.colCode, <span className="mono">{String(req.code || '')}</span>)}
                    {attrItem(copy.linkedDoc, <span>{String(req.documentName || '-')} {documentVersion}</span>)}
                    {attrItem(copy.colModule, String(req.moduleName || '-'))}
                    {attrItem(copy.projectVersion, String(req.projectVersionName || copy.unassignedVersion))}
                    {attrItem(copy.colPriority, <PrioTag value={req.priority} />)}
                    {attrItem(copy.colOwner, String(req.owner || '-'))}
                    {attrItem(copy.lblSource, String(req.sourceRef || '-'))}
                    {attrItem(copy.tagsLabel, tags.length
                      ? <span className="row gap-4">{tags.map((tg, i) => <span key={i} className="tag">{tg}</span>)}</span>
                      : <span className="muted-sm">-</span>)}
                    {attrItem(copy.lblCreated, formatTime(req.createdAt))}
                    {attrItem(copy.colUpdated, formatTime(req.updatedAt))}
                  </div>
                ),
              },
            ]}
          />
        </div>
      </div>
      </div>
    </AppDrawer>
  );
}
