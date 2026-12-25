/**
 * 插件详情「开放接口」页签与跨插件消费方预警面板。
 * - 三区块（按布局分组）：对外提供的接口 / 消费的外部接口 / 被以下插件消费；
 * - AntD Collapse 非互斥手风琴，支持同时展开多条接口对照；
 * - 参数表在窄抽屉内横向滚动（带可聚焦滚动区）；
 * - 集成代码片段仅用正则白名单校验后的 pluginId / export / mode 构造，绝不拼接自由文本。
 */
import { useEffect, useMemo, useRef, useState } from 'react';
import { type Language } from '../../host/i18n';
import { useTheme } from '../../host/ThemeProvider';
import { copyText } from '../../lib/clipboard';
import { marketCopy } from './PluginMarket.i18n';
import type {
  PluginDetail,
  PluginInteropConsumeStatus,
  PluginInteropConsumer,
  PluginInteropExport,
} from './PluginMarket.types';
import { Note, Section } from './PluginMarket.ui';
import './PluginMarket.interop.css';
import { Card, Button, Collapse, Tag, type TableProps } from 'antd';
import { AppTable as Table, numberSorter, textSorter } from "../../components/table";


const SAFE_PLUGIN_ID_RE = /^[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?)*$/;
const SAFE_EXPORT_NAME_RE = /^[a-z][a-z0-9_]{0,31}(?:\.[a-z][a-z0-9_]{0,31})+@[1-9][0-9]{0,3}$/;

let lastCopyLiveAnnouncement = '';

export function buildSafeInteropSnippet(
  pluginId: string,
  exportName: string,
  mode: 'read' | 'write',
  language: Language,
): string | null {
  if (!SAFE_PLUGIN_ID_RE.test(pluginId) || !SAFE_EXPORT_NAME_RE.test(exportName)) {
    return null;
  }
  const safeMode = mode === 'write' ? 'write' : 'read';
  const reasonPlaceholder =
    language === 'en' ? 'Describe why this plugin calls this API' : '请填写调用该开放接口的业务原因';
  return [
    '# wharttest.plugin.yaml',
    'client:',
    '  apiAllowlist:',
    '    - host.plugin.listAvailable',
    '    - host.plugin.call',
    'optionalConsumes:',
    `  - pluginId: ${pluginId}`,
    `    export: ${exportName}`,
    `    mode: ${safeMode}`,
    `    reason: ${reasonPlaceholder}`,
    '',
    '// T2 iframe JS',
    `const { items } = await bridge.request('host.plugin.listAvailable', { pluginId: '${pluginId}' });`,
    `if (items.some((it) => it.export === '${exportName}' && it.available)) {`,
    `  const res = await bridge.request('host.plugin.call', {`,
    `    pluginId: '${pluginId}',`,
    `    export: '${exportName}',`,
    `    payload: {},`,
    `  });`,
    `}`,
  ].join('\n');
}

interface SchemaFieldRow {
  name: string;
  type: string;
  required: boolean;
  details: string;
}

function formatSchemaType(prop: Record<string, unknown>): string {
  const rawType = prop.type;
  if (Array.isArray(rawType)) {
    return rawType.map((v) => String(v)).join(' | ');
  }
  if (typeof rawType === 'string') {
    if (rawType === 'array' && prop.items && typeof prop.items === 'object') {
      const itemType = (prop.items as Record<string, unknown>).type;
      if (typeof itemType === 'string') return `${itemType}[]`;
    }
    return rawType;
  }
  return 'any';
}

function extractSchemaRows(schema: Record<string, unknown> | undefined): {
  rows: SchemaFieldRow[];
  anyOfGroups: string[];
} {
  if (!schema || typeof schema !== 'object') return { rows: [], anyOfGroups: [] };
  const props = schema.properties;
  if (!props || typeof props !== 'object' || Array.isArray(props)) {
    return { rows: [], anyOfGroups: [] };
  }
  const requiredSet = new Set(
    Array.isArray(schema.required) ? schema.required.map((v) => String(v)) : [],
  );
  const anyOfGroups: string[] = [];
  if (Array.isArray(schema.anyOf)) {
    for (const branch of schema.anyOf) {
      if (branch && typeof branch === 'object' && Array.isArray((branch as Record<string, unknown>).required)) {
        const keys = ((branch as Record<string, unknown>).required as unknown[]).map((v) => String(v));
        if (keys.length > 0) anyOfGroups.push(keys.join(' + '));
      }
    }
  }
  const rows: SchemaFieldRow[] = Object.entries(props as Record<string, unknown>).map(([key, raw]) => {
    const prop = raw && typeof raw === 'object' && !Array.isArray(raw) ? (raw as Record<string, unknown>) : {};
    const parts: string[] = [];
    if (typeof prop.description === 'string' && prop.description.trim()) {
      parts.push(prop.description.trim());
    }
    if (Array.isArray(prop.enum) && prop.enum.length > 0) {
      parts.push(`enum: ${prop.enum.map((v) => String(v)).join(' | ')}`);
    }
    if (prop.default !== undefined) {
      parts.push(`default: ${JSON.stringify(prop.default)}`);
    }
    if (typeof prop.minimum === 'number' || typeof prop.maximum === 'number') {
      const min = typeof prop.minimum === 'number' ? String(prop.minimum) : '-∞';
      const max = typeof prop.maximum === 'number' ? String(prop.maximum) : '+∞';
      parts.push(`[${min}..${max}]`);
    }
    if (typeof prop.minLength === 'number') {
      parts.push(`minLen: ${prop.minLength}`);
    }
    return {
      name: key,
      type: formatSchemaType(prop),
      required: requiredSet.has(key),
      details: parts.join(' · ') || '—',
    };
  });
  return { rows, anyOfGroups };
}

function CopySnippetButton({
  text,
  label,
  copiedLabel,
  failedLabel,
  ariaLabel,
}: {
  text: string;
  label: string;
  copiedLabel: string;
  failedLabel: string;
  ariaLabel: string;
}) {
  const [state, setState] = useState<'idle' | 'copied' | 'failed'>('idle');
  const [liveText, setLiveText] = useState('');
  const timerRef = useRef<number | null>(null);

  useEffect(() => {
    return () => {
      if (timerRef.current !== null) window.clearTimeout(timerRef.current);
    };
  }, []);

  const announce = (ok: boolean) => {
    if (timerRef.current !== null) window.clearTimeout(timerRef.current);
    setState(ok ? 'copied' : 'failed');
    let msg = ok ? copiedLabel : failedLabel;
    if (msg === lastCopyLiveAnnouncement) msg += '\u00A0';
    lastCopyLiveAnnouncement = msg;
    setLiveText('');
    window.requestAnimationFrame(() => setLiveText(msg));
    timerRef.current = window.setTimeout(() => {
      setState('idle');
      setLiveText('');
    }, 2000);
  };

  const handleCopy = async () => {
    announce(await copyText(text));
  };

  return (
    <span className="pmk-interop-copy-wrap">
      <Button
        htmlType="button"
        className="pmk-interop-copy-btn"
        aria-label={ariaLabel}
        data-copied={state === 'copied' ? '' : undefined}
        data-failed={state === 'failed' ? '' : undefined}
        onClick={() => void handleCopy()}
      >
        {state === 'copied' ? (
          <svg
            width="13"
            height="13"
            viewBox="0 0 16 16"
            fill="none"
            stroke="currentColor"
            strokeWidth="1.8"
            strokeLinecap="round"
            strokeLinejoin="round"
            aria-hidden="true"
            focusable="false"
          >
            <path d="M3.5 8.5 6.5 11.5 12.5 4.5" />
          </svg>
        ) : (
          <svg
            width="13"
            height="13"
            viewBox="0 0 16 16"
            fill="none"
            stroke="currentColor"
            strokeWidth="1.5"
            strokeLinecap="round"
            strokeLinejoin="round"
            aria-hidden="true"
            focusable="false"
          >
            <rect x="5.5" y="5.5" width="8" height="8" rx="1.5" />
            <path d="M10.5 5.5V3.5A1.5 1.5 0 0 0 9 2H3.5A1.5 1.5 0 0 0 2 3.5V9a1.5 1.5 0 0 0 1.5 1.5h2" />
          </svg>
        )}
        <span>{label}</span>
      </Button>
      <span
        className="pmk-interop-copy-status"
        role="status"
        data-visible={liveText ? 'true' : 'false'}
        data-state={state}
      >
        {liveText}
      </span>
    </span>
  );
}

function SchemaParamTable({
  title,
  schema,
  language,
}: {
  title: string;
  schema: Record<string, unknown> | undefined;
  language: Language;
}) {
  const t = marketCopy(language).interop;
  const { rows, anyOfGroups } = useMemo(() => extractSchemaRows(schema), [schema]);
  const columns: TableProps<SchemaFieldRow>['columns'] = [
    {
      title: t.colField,
      key: 'field',
      width: '26%',
      sorter: textSorter<SchemaFieldRow>((row) => row.name),
      render: (_, row) => row.name,
    },
    {
      title: t.colType,
      key: 'type',
      width: '18%',
      sorter: textSorter<SchemaFieldRow>((row) => row.type),
      render: (_, row) => <span className="pmk-interop-type">{row.type}</span>,
    },
    {
      title: t.colRequired,
      key: 'required',
      width: '14%',
      sorter: numberSorter<SchemaFieldRow>((row) => row.required),
      render: (_, row) => (
        <span className={row.required ? 'pmk-interop-req' : 'pmk-interop-opt'}>
          {row.required ? t.requiredYes : t.requiredOptional}
        </span>
      ),
    },
    {
      title: t.colDesc,
      key: 'description',
      sorter: textSorter<SchemaFieldRow>((row) => row.details),
      render: (_, row) => row.details,
    },
  ];

  return (
    <div>
      <div className="pmk-interop-subhead">
        <span>{title}</span>
      </div>
      {rows.length === 0 ? (
        <div className="pmk-muted">{t.noParams}</div>
      ) : (
        <>
          <div
            className="pmk-interop-table-wrap"
            tabIndex={0}
            role="region"
            aria-label={title}
          >
            <Table<SchemaFieldRow>
              className="pmk-interop-table"
              rowKey="name"
              columns={columns}
              dataSource={rows}
              pagination={false}
              tableLayout="fixed"
              scroll={{ x: 520 }}
            />
          </div>
          {anyOfGroups.length > 0 ? (
            <div className="pmk-muted" style={{ marginTop: 4 }}>
              {t.anyOfHint(anyOfGroups)}
            </div>
          ) : null}
        </>
      )}
    </div>
  );
}

function consumeStatusTone(status: PluginInteropConsumeStatus): 'success' | 'warning' | 'idle' {
  if (status === 'available') return 'success';
  if (status === 'disabled' || status === 'not_installed') return 'idle';
  return 'warning';
}

function consumeStatusColor(status: PluginInteropConsumeStatus): 'success' | 'warning' | 'default' {
  if (status === 'available') return 'success';
  if (status === 'disabled' || status === 'not_installed') return 'default';
  return 'warning';
}

function exportKindModeLabel(exp: PluginInteropExport, t: ReturnType<typeof marketCopy>['interop']): string {
  if (exp.kind === 'data') return t.kindDataRead;
  return exp.mode === 'write' ? t.kindActionWrite : t.kindActionRead;
}

export function InteropApisPane({ detail }: { detail: PluginDetail }) {
  const { language } = useTheme();
  const t = marketCopy(language).interop;
  const [kindFilter, setKindFilter] = useState<'all' | 'data' | 'action'>('all');

  const interop = detail.interop ?? { exports: [], consumes: [], consumers: [] };
  const exportsList = interop.exports ?? [];
  const consumesList = interop.consumes ?? [];
  const consumersList = interop.consumers ?? [];

  const dataCount = exportsList.filter((e) => e.kind === 'data').length;
  const actionCount = exportsList.filter((e) => e.kind === 'action').length;
  const visibleExports =
    kindFilter === 'all' ? exportsList : exportsList.filter((e) => e.kind === kindFilter);

  return (
    <>
      <Section title={`${t.exportsSection} (${exportsList.length})`}>
        {exportsList.length === 0 ? (
          <div className="pmk-muted">{t.noExports}</div>
        ) : (
          <>
            <div className="pmk-interop-bar">
              <div className="pmk-interop-filters" role="group" aria-label={t.exportsSection}>
                {(
                  [
                    ['all', t.filterAll, exportsList.length],
                    ['data', t.filterData, dataCount],
                    ['action', t.filterAction, actionCount],
                  ] as const
                ).map(([key, label, count]) => (
                  <Button
                    key={key}
                    htmlType="button"
                    className={`pmk-interop-chip${kindFilter === key ? ' active' : ''}`}
                    aria-pressed={kindFilter === key}
                    onClick={() => setKindFilter(key)}
                  >
                    <span>{label}</span>
                    <span className="pmk-interop-chip-count">{count}</span>
                  </Button>
                ))}
              </div>
            </div>

            {visibleExports.length === 0 ? (
              <div className="pmk-muted">{t.noFilteredExports}</div>
            ) : (
              <div className="pmk-interop-list">
                {visibleExports.map((exp) => {
                  const title = language === 'en' ? exp.titleEn || exp.title : exp.title;
                  const desc = language === 'en' ? exp.descriptionEn || exp.description : exp.description;
                  const depReason =
                    language === 'en'
                      ? exp.deprecatedReasonEn || exp.deprecatedReason
                      : exp.deprecatedReason;
                  const snippet = buildSafeInteropSnippet(detail.pluginId, exp.name, exp.mode, language);
                  const isWrite = exp.mode === 'write';
                  return (
                    <Collapse
                      className="pmk-interop-item"
                      key={exp.name}
                      items={[
                        {
                          key: exp.name,
                          label: <span className="pmk-interop-summary">
                        <span className="pmk-interop-summary-main">
                          <span className="pmk-interop-summary-head">
                            <span className="pmk-interop-title">{title}</span>
                            <code className="pmk-interop-contract">{exp.name}</code>
                          </span>
                          <span className="pmk-interop-tags">
                            <Tag
                              color={isWrite ? 'warning' : 'processing'}
                              className={`pmk-interop-pill ${
                                isWrite ? 'pmk-interop-pill--write' : 'pmk-interop-pill--data'
                              }`}
                            >
                              {exportKindModeLabel(exp, t)}
                            </Tag>
                            <Tag color="default" className="pmk-interop-pill pmk-interop-pill--perm">{exp.permission}</Tag>
                            <Tag color="default" className="pmk-interop-pill">
                              {exp.scope === 'project' ? t.scopeProject : t.scopePlatform}
                            </Tag>
                            {exp.deprecated ? (
                              <Tag color="error" className="pmk-interop-pill pmk-interop-pill--deprecated">
                                {t.deprecatedBadge}
                              </Tag>
                            ) : null}
                          </span>
                        </span>
                      </span>,
                          children: <div className="pmk-interop-body">
                        {desc ? <p className="pmk-interop-desc">{desc}</p> : null}
                        {exp.deprecated ? (
                          <Note tone="warning">{depReason || t.deprecatedBadge}</Note>
                        ) : null}
                        <SchemaParamTable
                          title={t.inputParams}
                          schema={exp.inputSchema}
                          language={language}
                        />
                        <SchemaParamTable
                          title={t.outputFields}
                          schema={exp.outputSchema}
                          language={language}
                        />
                        {snippet ? (
                          <div className="pmk-interop-snippet-box">
                            <div className="pmk-interop-subhead">
                              <span>{t.snippetTitle}</span>
                              <CopySnippetButton
                                text={snippet}
                                label={t.copySnippet}
                                copiedLabel={t.copied}
                                failedLabel={t.copyFailed}
                                ariaLabel={t.copyAria(exp.name)}
                              />
                            </div>
                            <pre className="pmk-interop-code" tabIndex={0}>
                              <code>{snippet}</code>
                            </pre>
                          </div>
                        ) : null}
                      </div>,
                        },
                      ]}
                    />
                  );
                })}
              </div>
            )}
          </>
        )}
      </Section>

      <Section title={`${t.consumesSection} (${consumesList.length})`}>
        {consumesList.length === 0 ? (
          <div className="pmk-muted">{t.noConsumes}</div>
        ) : (
          <div className="pmk-interop-list">
            {consumesList.map((item) => {
              const reason = language === 'en' ? item.reasonEn || item.reason : item.reason;
              const statusToneClass = consumeStatusTone(item.status);
              return (
                <Card className="pmk-interop-rel-card" key={`${item.pluginId}:${item.export}`}>
                  <div className="pmk-interop-rel-head">
                    <div className="pmk-interop-rel-title">
                      <span className="pmk-interop-rel-name">{item.pluginName || item.pluginId}</span>
                      <code className="pmk-interop-contract">{item.export}</code>
                    </div>
                    <Tag color={consumeStatusColor(item.status)} className={`tag tag--${statusToneClass}`}>
                      {t.statusLabels[item.status] || item.status}
                    </Tag>
                  </div>
                  <div className="pmk-interop-tags">
                    <Tag color="default" className="pmk-interop-pill">
                      {item.optional ? t.consumeOptional : t.consumeRequired}
                    </Tag>
                    <Tag
                      color={item.mode === 'write' ? 'warning' : 'processing'}
                      className={`pmk-interop-pill ${
                        item.mode === 'write' ? 'pmk-interop-pill--write' : 'pmk-interop-pill--data'
                      }`}
                    >
                      {item.mode === 'write' ? t.modeWrite : t.modeRead}
                    </Tag>
                    <Tag color="default" className="pmk-interop-pill pmk-interop-pill--perm">{item.pluginId}</Tag>
                  </div>
                  {reason ? <div className="pmk-interop-rel-reason">{reason}</div> : null}
                </Card>
              );
            })}
          </div>
        )}
      </Section>

      <Section title={`${t.consumersSection} (${consumersList.length})`}>
        {consumersList.length === 0 ? (
          <div className="pmk-muted">{t.noConsumers}</div>
        ) : (
          <div className="pmk-interop-list">
            {consumersList.map((consumer) => (
              <Card className="pmk-interop-rel-card" key={consumer.pluginId}>
                <div className="pmk-interop-rel-head">
                  <div className="pmk-interop-rel-title">
                    <span className="pmk-interop-rel-name">
                      {consumer.pluginName || consumer.name || consumer.pluginId}
                    </span>
                    <Tag color="default" className="pmk-interop-pill pmk-interop-pill--perm">{consumer.pluginId}</Tag>
                  </div>
                  <Tag color={consumer.enabled ? 'success' : 'default'} className={`tag tag--${consumer.enabled ? 'success' : 'idle'}`}>
                    {consumer.enabled ? t.consumerEnabled : t.consumerDisabled}
                  </Tag>
                </div>
                <div className="pmk-interop-tags">
                  <Tag color="default" className="pmk-interop-pill">
                    {consumer.optional ? t.consumeOptional : t.consumeRequired}
                  </Tag>
                  {consumer.exports.map((expName) => (
                    <code className="pmk-interop-contract" key={expName}>
                      {expName}
                    </code>
                  ))}
                </div>
              </Card>
            ))}
          </div>
        )}
      </Section>
    </>
  );
}

/** 停用 / 卸载 / 批量操作弹窗中共用的跨插件消费方非阻塞预警区。 */
export function InteropConsumersWarning({
  consumers,
}: {
  consumers: PluginInteropConsumer[];
}) {
  const { language } = useTheme();
  const t = marketCopy(language);
  if (consumers.length === 0) return null;

  return (
    <div className="pmk-interop-warn-box" role="alert">
      <div className="pmk-interop-warn-title">{t.dialogs.interopConsumersHeading}</div>
      <ul className="pmk-interop-warn-list">
        {consumers.map((c) => (
          <li className="pmk-interop-warn-row" key={c.pluginId}>
            <span>
              <b>{c.pluginName || c.name || c.pluginId}</b>{' '}
              <span className="pmk-muted">
                ({c.optional ? t.dialogs.interopConsumerOptional : t.dialogs.interopConsumerRequired} ·{' '}
                {c.enabled ? t.dialogs.interopConsumerEnabled : t.dialogs.interopConsumerDisabled})
              </span>
            </span>
            <span className="pmk-interop-warn-exports">
              {c.exports.map((exp) => (
                <code className="pmk-interop-contract" key={exp}>
                  {exp}
                </code>
              ))}
            </span>
          </li>
        ))}
      </ul>
    </div>
  );
}
