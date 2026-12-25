/**
 * 存储与数据的四张卡片：基础信息、保留策略、导出/备份、危险操作。
 * 只负责展示与交互回调，接口调用与状态机在 DataStoragePane。
 */
import {
  BACKEND_LABELS,
  OPERATION_LOG_LABELS,
  tableLabel,
  type DatabaseStatus,
  type ExportKind,
  type ExportTarget,
  type HealthInfo,
  type RetentionDraft,
  type SystemConfig,
} from "./DataStorageApi";
import { useTheme } from "../../../../host/ThemeProvider";
import { dataStorageCopy } from "./DataStorage.copy";
import {
  DataStorageEmptyBlock,
  DataStorageInlineError,
} from "./DataStorageDialogs";
import { Button, Card, Input, Tag, type TableProps } from "antd";
import { AppTable as Table, numberSorter, textSorter } from "../../../../components/table";
import { Download } from "lucide-react";

export type RetentionField = keyof RetentionDraft;

export interface BasicInfoCardProps {
  db: DatabaseStatus | null;
  health: HealthInfo | null;
  config: SystemConfig | null;
  healthError: string | null;
  onRetry: () => void;
}

export function BasicInfoCard({
  db,
  health,
  config,
  healthError,
  onRetry,
}: BasicInfoCardProps) {
  const { language } = useTheme();
  const copy = dataStorageCopy(language);
  const backend = db?.backend ?? health?.databaseBackend ?? "unknown";
  const dbPath = db?.dbPath ?? health?.dbPath ?? null;
  const counts = Object.entries(db?.tableCounts ?? {});
  const total = counts.reduce((sum, [, value]) => sum + value, 0);
  const version =
    health?.version && health.version !== "—"
      ? health.version
      : (config?.version ?? "—");
  const persisted = db?.enabled ?? health?.persistenceEnabled ?? false;
  const memoryMode = backend === "memory";
  const unavailable = backend === "postgresql-unavailable";
  const operationLog = db?.operationLog ?? null;
  const operationLogCopy = OPERATION_LOG_LABELS[language];
  const tableCountColumns: TableProps<[string, number]>["columns"] = [
    {
      title: copy.tableCol,
      key: "table",
      sorter: textSorter<[string, number]>((row) => tableLabel(row[0], language)),
      render: (_, row) => (
        <>
          <span className="cell-title">{tableLabel(row[0], language)}</span>
          <span className="cell-sub ds-mono">{row[0]}</span>
        </>
      ),
    },
    {
      title: copy.rowsCol,
      key: "count",
      sorter: numberSorter<[string, number]>((row) => row[1]),
      className: "num",
      render: (_, row) => row[1].toLocaleString(language === "en" ? "en-US" : "zh-CN"),
    },
  ];
  const tagText = memoryMode
    ? copy.tagMemory
    : unavailable
      ? copy.tagUnavailable
      : persisted
        ? copy.tagPersisted
        : copy.tagNotPersisted;
  const statusText = memoryMode
    ? copy.statusMemory
    : unavailable
      ? copy.statusUnavailable
      : persisted
        ? copy.statusEnabled
        : copy.statusDisabled;

  return (
    <Card className="panel ds-card" aria-labelledby="ds-basic-title">
      <div className="panel-header">
        <span className="panel-title" id="ds-basic-title">
          {copy.overviewTitle}
        </span>
        <Tag
          className={`status ${persisted && !memoryMode && !unavailable ? "status--success" : "status--warning"}`}
          color={
            persisted && !memoryMode && !unavailable ? "success" : "warning"
          }
        >
          {tagText}
        </Tag>
      </div>
      <div className="panel-body ds-stack">
        {healthError ? (
          <DataStorageInlineError message={healthError} onRetry={onRetry} />
        ) : null}
        <dl className="kv ds-kv">
          <dt>{copy.backendLabel}</dt>
          <dd>
            {BACKEND_LABELS[language][backend]}
            <span className="ds-mono">
              {backend === "unknown" ? "—" : backend}
            </span>
          </dd>
          <dt>{copy.persistenceLabel}</dt>
          <dd>{statusText}</dd>
          <dt>{copy.dbPathLabel}</dt>
          <dd className="ds-mono">{dbPath ?? "—"}</dd>
          <dt>{copy.dataDirLabel}</dt>
          <dd className="ds-mono">{config?.dataDirectory ?? "—"}</dd>
          {operationLog ? (
            <>
              <dt>{operationLogCopy.title}</dt>
              <dd>
                {BACKEND_LABELS[language][operationLog.backend]}
                {operationLog.degraded ? (
                  <Tag color="warning" className="tag tag--warning">
                    {operationLogCopy.degraded}
                  </Tag>
                ) : null}
                {operationLog.buffered > 0 ? (
                  <span className="ds-mono">
                    {operationLogCopy.buffered(operationLog.buffered)}
                  </span>
                ) : null}
              </dd>
            </>
          ) : null}
          <dt>{copy.platformVersionLabel}</dt>
          <dd className="ds-mono">{version}</dd>
        </dl>

        <div className="divider" />

        <div className="ds-section-head">
          <span className="ds-section-title">{copy.tableScaleTitle}</span>
          {counts.length ? (
            <span className="ds-section-meta">
              {copy.tableScaleMeta(
                counts.length,
                total.toLocaleString(language === "en" ? "en-US" : "zh-CN"),
              )}
            </span>
          ) : null}
        </div>
        {counts.length ? (
          <div className="table-wrap">
            <Table<[string, number]>
              className="table table--compact table--auto"
              rowKey={([key]) => key}
              columns={tableCountColumns}
              dataSource={counts}
              pagination={false}
              tableLayout="fixed"
              scroll={{ x: 420, y: "100%" }}
            />
          </div>
        ) : (
          <DataStorageEmptyBlock
            title={copy.noTableStatsTitle}
            desc={
              memoryMode
                ? copy.noTableStatsMemory
                : unavailable
                  ? copy.noTableStatsUnavailable
                  : copy.noTableStatsUnknown
            }
          />
        )}
      </div>
    </Card>
  );
}

export interface RetentionCardProps {
  config: SystemConfig | null;
  draft: RetentionDraft | null;
  fieldErrors: Record<RetentionField, string | null>;
  dirty: boolean;
  disabled: boolean;
  saving: boolean;
  configError: string | null;
  onRetry: () => void;
  onChange: (field: RetentionField, value: string) => void;
  onSave: () => void;
}

const RETENTION_FIELDS: Array<{
  field: RetentionField;
  min: number;
  max: number;
}> = [
  {
    field: "artifactRetentionDays",
    min: 1,
    max: 3650,
  },
  {
    field: "auditRetentionDays",
    min: 1,
    max: 3650,
  },
  {
    field: "sessionTtlHours",
    min: 1,
    max: 720,
  },
];

export function RetentionCard({
  config,
  draft,
  fieldErrors,
  dirty,
  disabled,
  saving,
  configError,
  onRetry,
  onChange,
  onSave,
}: RetentionCardProps) {
  const { language } = useTheme();
  const copy = dataStorageCopy(language);
  const hasError = Object.values(fieldErrors).some(Boolean);

  return (
    <Card className="panel ds-card" aria-labelledby="ds-retention-title">
      <div className="panel-header">
        <span className="panel-title" id="ds-retention-title">
          {copy.retentionTitle}
        </span>
        <div className="panel-actions">
          <Button
            htmlType="button"
            className="btn btn-primary btn-sm"
            onClick={onSave}
            disabled={!dirty || disabled || saving || hasError || !draft}
            type="primary"
            size="small"
          >
            {saving ? copy.retentionSaving : copy.retentionSave}
          </Button>
        </div>
      </div>
      <div className="panel-body ds-stack">
        {configError ? (
          <DataStorageInlineError message={configError} onRetry={onRetry} />
        ) : null}
        {config && !config.retention ? (
          <DataStorageEmptyBlock
            title={copy.retentionEmptyTitle}
            desc={copy.retentionEmptyDesc}
          />
        ) : null}
        {draft ? (
          <div className="ds-field-grid">
            {RETENTION_FIELDS.map((item) => {
              const error = fieldErrors[item.field];
              const fieldCopy = copy.retentionFields[item.field];
              return (
                <label className="field" key={item.field}>
                  <span className="field-label">
                    {fieldCopy.label}
                    <span className="ds-unit">（{fieldCopy.unit}）</span>
                  </span>
                  <div className="input-group ds-input-group">
                    <Input
                      className="input"
                      type="number"
                      inputMode="numeric"
                      min={item.min}
                      max={item.max}
                      value={draft[item.field]}
                      onChange={(ev) => onChange(item.field, ev.target.value)}
                      disabled={disabled || saving}
                      aria-invalid={error ? "true" : "false"}
                      aria-label={fieldCopy.label}
                    />
                  </div>
                  {error ? (
                    <span className="field-hint ds-field-error">{error}</span>
                  ) : null}
                </label>
              );
            })}
          </div>
        ) : null}
      </div>
    </Card>
  );
}

export interface ExportCardProps {
  /** 调用方按各导出条目自己的能力位筛过的条目（一条都没有时调用方不渲染本卡片）。 */
  targets: ExportTarget[];
  exporting: ExportKind | null;
  onExport: (kind: ExportKind) => void;
}

export function ExportCard({
  targets,
  exporting,
  onExport,
}: ExportCardProps) {
  const { language } = useTheme();
  const copy = dataStorageCopy(language);
  return (
    <Card className="panel ds-card" aria-labelledby="ds-export-title">
      <div className="panel-header">
        <span className="panel-title" id="ds-export-title">
          {copy.exportTitle}
        </span>
      </div>
      <div className="panel-body ds-stack">
        <div className="ds-export-list">
          {targets.map((target) => (
            <div className="ds-row" key={target.kind}>
              <div className="ds-row-copy">
                <div className="ds-row-title">
                  {language === "en" ? target.labelEn : target.label}
                </div>
              </div>
              <Button
                htmlType="button"
                className="btn btn-sm"
                onClick={() => onExport(target.kind)}
                disabled={exporting !== null}
                size="small"
              >
                <Download size={15} />{" "}
                {exporting === target.kind ? copy.exporting : copy.export}
              </Button>
            </div>
          ))}
        </div>
      </div>
    </Card>
  );
}

export interface DangerCardProps {
  canResetConfig: boolean;
  canClearUi: boolean;
  uiKeyCount: number | null;
  onReset: () => void;
  onClearUi: () => void;
}

export function DangerCard({
  canResetConfig,
  canClearUi,
  uiKeyCount,
  onReset,
  onClearUi,
}: DangerCardProps) {
  const { language } = useTheme();
  const copy = dataStorageCopy(language);
  return (
    <Card
      className="panel ds-card ds-card--danger"
      aria-labelledby="ds-danger-title"
    >
      <div className="panel-header">
        <span className="panel-title" id="ds-danger-title">
          {copy.dangerTitle}
        </span>
      </div>
      <div className="panel-body ds-stack">
        <div className="ds-row">
          <div className="ds-row-copy">
            <div className="ds-row-title">{copy.resetTitle}</div>
            <div className="ds-row-desc">{copy.resetDesc}</div>
          </div>
          <Button
            htmlType="button"
            className="btn btn-danger btn-sm"
            onClick={onReset}
            disabled={!canResetConfig}
            danger
            size="small"
          >
            {copy.resetAction}
          </Button>
        </div>
        <div className="divider" />
        <div className="ds-row">
          <div className="ds-row-copy">
            <div className="ds-row-title">{copy.clearUiTitle}</div>
            <div className="ds-row-desc">
              {copy.clearUiDescPrefix}
              {uiKeyCount === null ? "" : copy.clearUiDescCount(uiKeyCount)}
              {copy.clearUiDescSuffix}
            </div>
          </div>
          <Button
            htmlType="button"
            className="btn btn-danger btn-sm"
            onClick={onClearUi}
            disabled={!canClearUi}
            danger
            size="small"
          >
            {copy.clearUiAction}
          </Button>
        </div>
      </div>
    </Card>
  );
}
