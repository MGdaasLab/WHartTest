/**
 * 存储与数据（设置 · settings-storage，契约 settings.storage@1）。
 *
 * 真实接口：GET /api/health、GET /api/v1/system/database-status、
 * GET /api/v1/system/config、GET /api/v1/ui/storage；
 * 写操作：PUT /api/v1/system/config、POST /api/v1/system/config/reset、
 * PUT /api/v1/ui/storage（clearAll），导出走 users / organizations / audit 的 CSV 接口。
 * 页面只装配不判权：写入口按服务端下发的操作级能力位收起（权限最终由后端校验）——
 * 保留策略 / 重置配置 = system.config.edit，清空界面偏好 = project.edit，三个导出各随自己的点。
 */
import { useCallback, useEffect, useState } from "react";
import {
  CAP,
  holds,
  Slot,
  ToastHost,
  useComposition,
  useTheme,
  useToasts,
} from "../../../../host";
import { dataStorageCopy } from "./DataStorage.copy";
import {
  dataStorageApi,
  describeStorageError,
  EXPORT_CAPABILITY,
  EXPORT_TARGETS,
  type DatabaseStatus,
  type ExportKind,
  type HealthInfo,
  type RetentionDraft,
  type RetentionValues,
  type SystemConfig,
} from "./DataStorageApi";
import {
  DataStorageConfirm,
  DataStorageErrorState,
  DataStorageSkeleton,
  type ChangeItem,
  type NoticeState,
} from "./DataStorageDialogs";
import {
  BasicInfoCard,
  DangerCard,
  ExportCard,
  RetentionCard,
  type RetentionField,
} from "./DataStorageSections";
import "./DataStorage.css";
import { Button } from "antd";
import { RefreshCcw } from "lucide-react";
import type { Language } from "../../../../host/ThemeProvider";

type LoadStatus = "loading" | "ready" | "error";

type DialogState =
  | { kind: "retention"; changes: ChangeItem[] }
  | { kind: "reset" }
  | { kind: "ui-clear" }
  | null;

const LIMITS: Record<RetentionField, { min: number; max: number }> = {
  artifactRetentionDays: { min: 1, max: 3650 },
  auditRetentionDays: { min: 1, max: 3650 },
  sessionTtlHours: { min: 1, max: 720 },
};

function toDraft(values: RetentionValues): RetentionDraft {
  return {
    artifactRetentionDays: String(values.artifactRetentionDays),
    auditRetentionDays: String(values.auditRetentionDays),
    sessionTtlHours: String(values.sessionTtlHours),
  };
}

function parseField(field: RetentionField, raw: string): number | null {
  const text = raw.trim();
  if (!text || !/^\d+$/.test(text)) return null;
  const value = Number(text);
  const { min, max } = LIMITS[field];
  return value >= min && value <= max ? value : null;
}

function fieldError(field: RetentionField, raw: string, language: Language): string | null {
  if (parseField(field, raw) !== null) return null;
  const { min, max } = LIMITS[field];
  const copy = dataStorageCopy(language);
  return copy.fieldError(min, max, copy.retentionFields[field].unit);
}

export function DataStoragePane() {
  const { language } = useTheme();
  const copy = dataStorageCopy(language);
  const { can } = useComposition();
  const canEditConfig = holds(can, CAP.systemConfig.edit);
  const canClearUi = holds(can, CAP.project.edit);
  /** 只列出当前账号有能力导出的条目；一条都没有时整张「数据导出」卡片不渲染。 */
  const exportTargets = EXPORT_TARGETS.filter((target) => holds(can, EXPORT_CAPABILITY[target.kind]));

  const [status, setStatus] = useState<LoadStatus>("loading");
  const [reloading, setReloading] = useState(false);
  const [fatal, setFatal] = useState("");
  const [db, setDb] = useState<DatabaseStatus | null>(null);
  const [health, setHealth] = useState<HealthInfo | null>(null);
  const [config, setConfig] = useState<SystemConfig | null>(null);
  const [healthError, setHealthError] = useState<string | null>(null);
  const [configError, setConfigError] = useState<string | null>(null);
  const [uiKeyCount, setUiKeyCount] = useState<number | null>(null);

  const [draft, setDraft] = useState<RetentionDraft | null>(null);
  const [dialog, setDialog] = useState<DialogState>(null);
  const [busy, setBusy] = useState(false);
  const [dialogError, setDialogError] = useState<string | null>(null);
  const [exporting, setExporting] = useState<ExportKind | null>(null);
  const { items: toasts, push: pushToast, dismiss: dismissToast } = useToasts();

  const notify = useCallback(
    (tone: NoticeState["tone"], text: string) => {
      pushToast(text, tone === "error" ? "danger" : tone);
    },
    [pushToast],
  );

  const load = useCallback(async (initial: boolean) => {
    if (initial) setStatus("loading");
    else setReloading(true);
    const [healthResult, dbResult, configResult, uiResult] =
      await Promise.allSettled([
        dataStorageApi.health(),
        dataStorageApi.databaseStatus(),
        dataStorageApi.config(),
        dataStorageApi.uiStorageCount(),
      ]);

    if (dbResult.status === "rejected" && configResult.status === "rejected") {
      setFatal(describeStorageError(dbResult.reason, language));
      setStatus("error");
      setReloading(false);
      return;
    }

    if (healthResult.status === "fulfilled") {
      setHealth(healthResult.value);
      setHealthError(null);
    } else {
      setHealthError(describeStorageError(healthResult.reason, language));
    }

    if (dbResult.status === "fulfilled") setDb(dbResult.value);
    if (configResult.status === "fulfilled") {
      setConfig(configResult.value);
      setConfigError(null);
      setDraft(
        configResult.value.retention
          ? toDraft(configResult.value.retention)
          : null,
      );
    } else {
      setConfigError(describeStorageError(configResult.reason, language));
    }

    setUiKeyCount(uiResult.status === "fulfilled" ? uiResult.value : null);
    setStatus("ready");
    setReloading(false);
  }, [language]);

  useEffect(() => {
    void load(true);
  }, [load]);

  const retentionBase = config?.retention ?? null;
  const parsed: RetentionValues | null = draft
    ? {
        artifactRetentionDays:
          parseField("artifactRetentionDays", draft.artifactRetentionDays) ??
          -1,
        auditRetentionDays:
          parseField("auditRetentionDays", draft.auditRetentionDays) ?? -1,
        sessionTtlHours:
          parseField("sessionTtlHours", draft.sessionTtlHours) ?? -1,
      }
    : null;

  const fieldErrors: Record<RetentionField, string | null> = {
    artifactRetentionDays: draft
      ? fieldError("artifactRetentionDays", draft.artifactRetentionDays, language)
      : null,
    auditRetentionDays: draft
      ? fieldError("auditRetentionDays", draft.auditRetentionDays, language)
      : null,
    sessionTtlHours: draft
      ? fieldError("sessionTtlHours", draft.sessionTtlHours, language)
      : null,
  };
  const hasFieldError = Object.values(fieldErrors).some(Boolean);

  const changes: ChangeItem[] = [];
  if (retentionBase && parsed && !hasFieldError) {
    (Object.keys(LIMITS) as RetentionField[]).forEach((field) => {
      if (retentionBase[field] !== parsed[field]) {
        changes.push({
          label: copy.retentionFields[field].label,
          from: `${retentionBase[field]} ${copy.retentionFields[field].unit}`,
          to: `${parsed[field]} ${copy.retentionFields[field].unit}`,
        });
      }
    });
  }
  const dirty = changes.length > 0;

  const onChange = (field: RetentionField, value: string) => {
    setDraft((prev) => (prev ? { ...prev, [field]: value } : prev));
  };

  const openRetentionDialog = () => {
    if (!changes.length) return;
    setDialogError(null);
    setDialog({ kind: "retention", changes });
  };

  const saveRetention = async () => {
    if (!parsed || hasFieldError)
      throw new Error(copy.retentionIncomplete);
    setBusy(true);
    setDialogError(null);
    try {
      const saved = await dataStorageApi.saveRetention(parsed);
      setConfig(saved);
      setDraft(saved.retention ? toDraft(saved.retention) : null);
      const mismatched = (Object.keys(LIMITS) as RetentionField[]).filter(
        (field) => saved.retention?.[field] !== parsed[field],
      );
      setDialog(null);
      if (mismatched.length) {
        notify(
          "error",
          copy.retentionMismatch(
            mismatched.map((f) => copy.retentionFields[f].label),
          ),
        );
      } else {
        notify("success", copy.retentionSaved);
      }
    } catch (error) {
      setDialogError(describeStorageError(error, language));
    } finally {
      setBusy(false);
    }
  };

  const resetConfig = async () => {
    setBusy(true);
    setDialogError(null);
    try {
      const restored = await dataStorageApi.resetConfig();
      setConfig(restored);
      setDraft(restored.retention ? toDraft(restored.retention) : null);
      setDialog(null);
      notify("success", copy.configReset);
      void load(false);
    } catch (error) {
      setDialogError(describeStorageError(error, language));
    } finally {
      setBusy(false);
    }
  };

  const clearUiStorage = async () => {
    setBusy(true);
    setDialogError(null);
    try {
      const result = await dataStorageApi.clearUiStorage();
      setDialog(null);
      notify("success", copy.uiCleared(result?.count ?? 0));
      const nextCount = await dataStorageApi.uiStorageCount().catch(() => null);
      setUiKeyCount(nextCount);
    } catch (error) {
      setDialogError(describeStorageError(error, language));
    } finally {
      setBusy(false);
    }
  };

  const runExport = async (kind: ExportKind) => {
    setExporting(kind);
    try {
      const filename = await dataStorageApi.exportCsv(kind, language);
      notify("success", copy.exported(filename));
    } catch (error) {
      notify("error", describeStorageError(error, language));
    } finally {
      setExporting(null);
    }
  };

  const openDanger = (kind: "reset" | "ui-clear") => {
    setDialogError(null);
    setDialog({ kind });
  };

  const closeDialog = () => {
    if (busy) return;
    setDialog(null);
    setDialogError(null);
  };

  return (
    <div className="page page--fixed ds-page" data-page="settings-storage">
      <header className="page-head">
        <h1 className="page-title">{copy.title}</h1>
        <div className="page-actions">
          <Button
            htmlType="button"
            onClick={() => void load(false)}
            disabled={status === "loading" || reloading || busy}
          >
            <RefreshCcw size={15} /> {reloading ? copy.refreshing : copy.refresh}
          </Button>
        </div>
      </header>

      {status === "loading" ? <DataStorageSkeleton /> : null}

      {status === "error" ? (
        <DataStorageErrorState
          message={fatal || copy.unknownError}
          onRetry={() => void load(true)}
        />
      ) : null}

      {status === "ready" ? (
        <div className="ds-body">
          <BasicInfoCard
            db={db}
            health={health}
            config={config}
            healthError={healthError}
            onRetry={() => void load(false)}
          />
          <RetentionCard
            config={config}
            draft={draft}
            fieldErrors={fieldErrors}
            dirty={dirty}
            disabled={!canEditConfig}
            saving={busy}
            configError={configError}
            onRetry={() => void load(false)}
            onChange={onChange}
            onSave={openRetentionDialog}
          />
          {exportTargets.length > 0 ? (
            <ExportCard targets={exportTargets} exporting={exporting} onExport={(kind) => void runExport(kind)} />
          ) : null}
          <DangerCard
            canResetConfig={canEditConfig}
            canClearUi={canClearUi}
            uiKeyCount={uiKeyCount}
            onReset={() => openDanger("reset")}
            onClearUi={() => openDanger("ui-clear")}
          />
        </div>
      ) : null}

      <Slot id="settings.section" contextData={{ scope: "storage" }} />

      {dialog?.kind === "retention" ? (
        <DataStorageConfirm
          title={copy.retentionConfirmTitle}
          description={copy.retentionConfirmDesc}
          impacts={dialog.changes.map(
            (item) =>
              language === "en"
                ? `${item.label}: ${item.from} → ${item.to}`
                : `${item.label}：${item.from} → ${item.to}`,
          )}
          confirmLabel={copy.retentionConfirmLabel}
          busy={busy}
          error={dialogError}
          onCancel={closeDialog}
          onConfirm={saveRetention}
        />
      ) : null}

      {dialog?.kind === "reset" ? (
        <DataStorageConfirm
          title={copy.resetConfirmTitle}
          description={copy.resetConfirmDesc}
          impacts={[
            copy.resetImpact1,
            copy.resetImpact2,
            copy.resetImpact3,
          ]}
          confirmLabel={copy.resetConfirmLabel}
          danger
          requireAck
          busy={busy}
          error={dialogError}
          onCancel={closeDialog}
          onConfirm={resetConfig}
        />
      ) : null}

      {dialog?.kind === "ui-clear" ? (
        <DataStorageConfirm
          title={copy.clearUiConfirmTitle}
          description={copy.clearUiConfirmDesc}
          impacts={[
            copy.clearUiCurrentKeys(uiKeyCount),
            copy.clearUiImpact2,
            copy.clearUiImpact3,
          ]}
          confirmLabel={copy.clearUiConfirmLabel}
          danger
          requireAck
          busy={busy}
          error={dialogError}
          onCancel={closeDialog}
          onConfirm={clearUiStorage}
        />
      ) : null}

      <ToastHost items={toasts} onDismiss={dismissToast} />
    </div>
  );
}
