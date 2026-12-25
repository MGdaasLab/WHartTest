/**
 * The response viewer: status code / duration / size line, the actually-sent request line,
 * error banner, and the Body / Headers / 控制台 / 校验 sections selected by an Ant Design
 * Segmented control, with JSON highlighting. Pure display: it renders the state the parent
 * passes in and keeps only the active section and the pretty/raw choice locally.
 */
import React, { useEffect, useRef, useState } from 'react';
import { Alert, Segmented, Spin } from 'antd';
import { Check, Terminal, X } from 'lucide-react';
import { getCopy } from '../../../../i18n';
import { formatDuration, formatSize, truncate } from '../../../../utils/format';
import { AppIcon } from '../../../../components/icon/AppIcon';
import { EmptyData } from '../../../../components/empty';
import { AppTable } from '../../../../components/table';
import { MethodBadge } from '../../../../components/badges';
import type { Language } from '../../../../types';
import { bodyBlockNodes, prettyJson } from './json';
import type { SendResult, SendResultAssertionRow, SendResultExtractRow, SendResultHookLog } from './types';

export interface ResponseViewerState {
  kind: 'empty' | 'pending' | 'error' | 'result';
  message?: string;
  result?: SendResult;
}

export interface ResponseViewerProps {
  state:
    | { kind: 'empty' }
    | { kind: 'pending' }
    | { kind: 'error'; message: string }
    | { kind: 'result'; result: SendResult };
  lang: Language;
}

type ViewTab = 'body' | 'headers' | 'console' | 'checks';

function statusClass(code: unknown): string {
  const n = Number(code);
  if (code === null || code === undefined || code === '' || !Number.isFinite(n)) return 'is-none';
  if (n < 300) return 'is-ok';
  if (n < 400) return 'is-warn';
  return 'is-err';
}

function displayValue(value: unknown): string {
  if (value === null || value === undefined || value === '') return '—';
  if (typeof value === 'string') return value;
  try {
    return JSON.stringify(value);
  } catch {
    return String(value);
  }
}

function asText(value: unknown): string {
  return value === null || value === undefined ? '' : String(value);
}

export function ResponseViewer({ state, lang }: ResponseViewerProps) {
  const t = getCopy(lang);
  const [tab, setTab] = useState<ViewTab>('body');
  const [pretty, setPretty] = useState(true);
  const scrollRef = useRef<HTMLDivElement | null>(null);

  const r = state.kind === 'result' ? state.result : null;
  const hasResult = Boolean(r);

  const headers = (r && r.headers && typeof r.headers === 'object' ? r.headers : {}) as Record<string, string>;
  const headerCount = Object.keys(headers).length;
  const hookLogs = ((r && Array.isArray(r.hookLogs) ? r.hookLogs : []) as SendResultHookLog[]).filter(
    (entry): entry is SendResultHookLog => Boolean(entry) && typeof entry === 'object',
  );
  const hasAssert = Boolean(r && Array.isArray(r.assertions));
  const hasExtract = Boolean(r && Array.isArray(r.extracts));
  const assertionRows = (hasAssert ? r?.assertions ?? [] : []) as SendResultAssertionRow[];
  const extractRows = (hasExtract ? r?.extracts ?? [] : []) as SendResultExtractRow[];
  const hasChecks = hasAssert || hasExtract;

  const effectiveTab: ViewTab = tab === 'console' && hookLogs.length === 0 ? 'body' : tab === 'checks' && !hasChecks ? 'body' : tab;

  useEffect(() => {
    if (scrollRef.current) scrollRef.current.scrollTop = 0;
  }, [state, pretty, effectiveTab, lang]);

  const statusLine =
    r !== null ? (
      <span className="at-resp-status" data-v="status">
        <b className={`at-status-code ${statusClass(r.statusCode)}`}>
          {r.statusCode === null || r.statusCode === undefined || r.statusCode === '' ? '—' : String(r.statusCode)}
        </b>
        {asText(r.statusText) ? <span className="at-status-text at-ellipsis">{asText(r.statusText)}</span> : null}
        <span className="at-meta">{formatDuration(r.durationMs)}</span>
        <span className="at-meta">{formatSize(r.size)}</span>
      </span>
    ) : null;

  if (!hasResult) {
    return (
      <div className="at-viewer">
        <div className="at-resp-head">
          <span className="at-pane-title">{t.response}</span>
        </div>
        <div className="at-viewer-empty-wrap">
          {state.kind === 'pending' ? (
            <div className="at-inline-loading" role="status">
              <Spin />
              <span>{t.respPending}</span>
            </div>
          ) : state.kind === 'error' ? (
            <Alert className="at-viewer-error" type="error" showIcon message={state.message} />
          ) : (
            <EmptyData variant="plain" module="default" title={t.respEmptyTitle} description="" />
          )}
        </div>
      </div>
    );
  }

  const method = asText(r?.request?.method).toUpperCase();
  const requestUrl = asText(r?.request?.url);
  const bodyBlock = bodyBlockNodes(r?.body, { pretty });
  const canPretty = prettyJson(r?.body) !== null;

  const viewOptions: Array<{ value: ViewTab; label: React.ReactNode }> = [
    { value: 'body', label: <span>{t.colBody}</span> },
    {
      value: 'headers',
      label: (
        <span className="at-editor-tab">
          <span>{t.colHeadersTab}</span>
          {headerCount > 0 ? <span className="at-count">{headerCount}</span> : null}
        </span>
      ),
    },
  ];
  if (hookLogs.length > 0) {
    viewOptions.push({
      value: 'console',
      label: (
        <span className="at-editor-tab">
          <span>{t.consoleTab}</span>
          <span className="at-count">{hookLogs.length}</span>
        </span>
      ),
    });
  }
  if (hasChecks) {
    viewOptions.push({
      value: 'checks',
      label: (
        <span className="at-editor-tab">
          <span>{t.checksTab}</span>
          <span className="at-count">
            {hasAssert
              ? `${assertionRows.filter((a) => a.success).length}/${assertionRows.length}`
              : String(extractRows.length)}
          </span>
        </span>
      ),
    });
  }

  const assertionColumns = [
    {
      title: '',
      key: 'mark',
      width: 36,
      align: 'center' as const,
      render: (_: unknown, a: SendResultAssertionRow) =>
        a.success ?? a.ok ? (
          <AppIcon icon={Check} size={14} style={{ color: 'var(--success-ink)' }} />
        ) : (
          <AppIcon icon={X} size={14} style={{ color: 'var(--danger)' }} />
        ),
    },
    {
      title: t.colSource,
      dataIndex: 'source',
      render: (value: unknown) => (t.sourceLabels as Record<string, string>)[asText(value)] || asText(value),
    },
    { title: t.colProperty, dataIndex: 'property', render: (v: unknown) => <span className="at-mono">{asText(v) || '—'}</span> },
    { title: t.colOperator, dataIndex: 'operator', render: (v: unknown) => (t.operatorLabels as Record<string, string>)[asText(v)] || asText(v) },
    { title: t.colExpected, dataIndex: 'expected', render: (v: unknown) => <span className="at-mono">{truncate(displayValue(v), 200)}</span> },
    { title: t.colActual, dataIndex: 'actual', render: (v: unknown) => <span className="at-mono">{truncate(displayValue(v), 200)}</span> },
    {
      title: t.colResult,
      dataIndex: 'error',
      ellipsis: true,
      render: (v: unknown) => <span title={asText(v)}>{asText(v) || '—'}</span>,
    },
  ];

  const prettyOptions = [
    { value: 'pretty', label: t.pretty },
    { value: 'raw', label: t.raw },
  ];

  return (
    <div className="at-viewer">
      <div className="at-resp-head">
        <span className="at-pane-title">{t.response}</span>
        {statusLine}
      </div>
      {r?.request ? (
        <div className="at-actual" data-v="actual" title={`${method} ${requestUrl}`}>
          <MethodBadge method={method} />
          <span className="at-mono at-ellipsis">{requestUrl}</span>
        </div>
      ) : null}
      {asText(r?.error) ? (
        <Alert
          className="at-viewer-banner"
          type={asText(r?.errorTone) === 'danger' ? 'error' : 'warning'}
          showIcon
          message={asText(r?.error)}
          data-v="banner"
        />
      ) : null}
      <div className="at-resp-toolbar">
        <Segmented<ViewTab>
          aria-label={t.response}
          value={effectiveTab}
          options={viewOptions}
          onChange={(next) => setTab(next)}
        />
        {canPretty && effectiveTab === 'body' ? (
          <Segmented
            aria-label={t.colBody}
            value={pretty ? 'pretty' : 'raw'}
            options={prettyOptions}
            onChange={(next) => setPretty(next === 'pretty')}
          />
        ) : null}
        {r?.truncated && effectiveTab === 'body' ? <span className="at-meta">{t.truncated}</span> : null}
      </div>
      <div className="at-viewer-scroll" data-v="bodypane" role="tabpanel" ref={scrollRef}>
        {effectiveTab === 'body' ? bodyBlock.node : null}
        {effectiveTab === 'headers'
          ? Object.entries(headers)
              .filter(([name]) => asText(name))
              .map(([name, value]) => (
                <div key={name} className="at-hrow" role="row">
                  <span className="at-hname">{name}</span>
                  <span className="at-hvalue">{asText(value)}</span>
                </div>
              ))
          : null}
        {effectiveTab === 'console' ? (
          <div className="at-hook-logs">
            {hookLogs.map((entry, i) => {
              const phase = entry.phase === 'pre' ? t.colPreHooks : entry.phase === 'post' ? t.colPostHooks : '';
              const level = ['info', 'warn', 'error'].includes(asText(entry.level)) ? asText(entry.level) : 'log';
              return (
                <div key={`l${i}`} className={`at-log-line at-log-line--${level}`}>
                  {`${phase ? `[${phase}] ` : ''}${asText(entry.message)}`}
                </div>
              );
            })}
          </div>
        ) : null}
        {effectiveTab === 'checks' ? (
          <div className="at-check-pane">
            {hasAssert ? (
              <section className="at-check-block">
                <h4 className="at-detail-title">
                  {t.colAssertions}
                  <span className="at-count">
                    {t.assertionRatio(assertionRows.filter((a) => a.success).length, assertionRows.length)}
                  </span>
                </h4>
                {assertionRows.length ? (
                  <div className="at-table-wrap--inner">
                    <AppTable<SendResultAssertionRow>
                      rowKey={(row, index) => row.id || `a${index}`}
                      columns={assertionColumns}
                      dataSource={assertionRows}
                      pagination={false}
                      scroll={{ x: 'max-content' }}
                    />
                  </div>
                ) : (
                  <div className="at-hint">{t.assertionsNotRun}</div>
                )}
              </section>
            ) : null}
            {hasExtract ? (
              <section className="at-check-block">
                <h4 className="at-detail-title">{t.extractTitle}</h4>
                {extractRows.length ? (
                  <div className="at-chips">
                    {extractRows.map((x, i) => (
                      <span key={`${asText(x.variable)}:${i}`} className="at-chip at-mono">
                        {`${asText(x.variable)} = ${truncate(asText(x.value), 120)}`}
                      </span>
                    ))}
                  </div>
                ) : (
                  <div className="at-hint">{t.checkExtractEmpty}</div>
                )}
              </section>
            ) : null}
          </div>
        ) : null}
      </div>
    </div>
  );
}
