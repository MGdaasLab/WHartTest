/**
 * 环境依赖（系统管理 · settings-runtime，契约 settings.runtime@1）。
 *
 * 管理 T1 插件共用的隔离 Python 虚拟环境（<storage>/plugin-venv）、自定义依赖增删、
 * PyPI 镜像源配置与只读宿主基础包清单。前端只按服务端下发的操作级能力位（system.config.edit）
 * 与运行环境概览自带的 canManage 控制写入口显隐，最终鉴权一律由后端路由强制执行。
 */
import {
  type HTMLAttributes,
  useCallback,
  useEffect,
  useId,
  useMemo,
  useRef,
  useState,
} from "react";
import {
  CAP,
  holds,
  Slot,
  ToastHost,
  useComposition,
  useTheme,
  useToasts,
} from "../../../../host";
import { AppDialog } from "../../../../host/AppDialog";
import { TableSkeleton } from "../shared/PaneStates";
import {
  COPY,
  describeRuntimeEnvError,
  formatTimestamp,
  parsePackageInput,
  runtimeEnvApi,
  validateMirrorUrlInput,
  validatePackageInput,
  type RuntimeEnvJob,
  type RuntimeEnvOverview,
  type RuntimeEnvPackage,
} from "./RuntimeEnv.support";
import "./RuntimeEnv.css";
import { Button, Form, Input, Segmented, Tag, type TableProps } from "antd";
import { AppTable as Table, textSorter, timestampSorter } from "../../../../components/table";
import { EmptyData } from "../../../../components/empty";
import { AppWindowPlus, RefreshCcw, Search } from "lucide-react";
import { AppIcon } from "../../../../components/icon";

type LoadStatus = "loading" | "ready" | "error";
type LowerTab = "base" | "jobs";

interface NoticeState {
  tone: "success" | "error";
  text: string;
}

export function RuntimeEnvPane() {
  const { language } = useTheme();
  const { can } = useComposition();
  const copy = COPY[language] ?? COPY.zh;

  const [status, setStatus] = useState<LoadStatus>("loading");
  const [reloading, setReloading] = useState(false);
  const [fatalError, setFatalError] = useState("");
  const [overview, setOverview] = useState<RuntimeEnvOverview | null>(null);
  const { items: toasts, push: pushToast, dismiss: dismissToast } = useToasts();

  // Install input & post-interaction validation state
  const [pkgInput, setPkgInput] = useState("");
  const [pkgTouched, setPkgTouched] = useState(false);
  const [installing, setInstalling] = useState(false);

  // Mirror form & post-interaction validation state
  const [indexUrl, setIndexUrl] = useState("");
  const [extraIndexUrl, setExtraIndexUrl] = useState("");
  const [indexTouched, setIndexTouched] = useState(false);
  const [extraTouched, setExtraTouched] = useState(false);
  const [savingMirror, setSavingMirror] = useState(false);

  // Init / uninstall / log dialog state
  const [initializing, setInitializing] = useState(false);
  const [confirmPkg, setConfirmPkg] = useState<RuntimeEnvPackage | null>(null);
  const [uninstalling, setUninstalling] = useState(false);
  const [dialogError, setDialogError] = useState("");
  const [activeJob, setActiveJob] = useState<RuntimeEnvJob | null>(null);

  // Lower panel tabs & search
  const [lowerTab, setLowerTab] = useState<LowerTab>("base");
  const [baseSearch, setBaseSearch] = useState("");

  const reqSeq = useRef(0);
  const installInputId = useId();
  const installErrId = useId();
  const indexInputId = useId();
  const indexErrId = useId();
  const extraInputId = useId();
  const extraErrId = useId();
  const customHeadingId = useId();
  const lowerHeadingId = useId();

  const showNotice = useCallback(
    (tone: NoticeState["tone"], text: string) => {
      pushToast(text, tone === "error" ? "danger" : tone);
    },
    [pushToast],
  );

  const syncOverview = useCallback((next: RuntimeEnvOverview) => {
    setOverview(next);
    setIndexUrl(next.config.indexUrl);
    setExtraIndexUrl(next.config.extraIndexUrl);
    setIndexTouched(false);
    setExtraTouched(false);
  }, []);

  const loadOverview = useCallback(
    async (initial: boolean) => {
      const seq = ++reqSeq.current;
      if (initial) setStatus("loading");
      else setReloading(true);
      try {
        const data = await runtimeEnvApi.overview();
        if (seq !== reqSeq.current) return;
        syncOverview(data);
        setFatalError("");
        setStatus("ready");
      } catch (err) {
        if (seq !== reqSeq.current) return;
        const msg = describeRuntimeEnvError(err, language);
        if (initial) {
          setFatalError(msg);
          setStatus("error");
        } else {
          showNotice("error", msg);
        }
      } finally {
        if (seq === reqSeq.current) setReloading(false);
      }
    },
    [language, showNotice, syncOverview],
  );

  useEffect(() => {
    void loadOverview(true);
  }, [loadOverview]);

  const canManage = Boolean(
    holds(can, CAP.systemConfig.edit) && (overview?.canManage ?? true),
  );
  const anyMutationBusy = Boolean(
    installing || initializing || uninstalling || overview?.busy,
  );

  const pkgValidationError = pkgTouched
    ? validatePackageInput(pkgInput, language)
    : null;
  const indexValidationError = indexTouched
    ? validateMirrorUrlInput(indexUrl, language)
    : null;
  const extraValidationError = extraTouched
    ? validateMirrorUrlInput(extraIndexUrl, language)
    : null;

  const mirrorDirty =
    overview !== null &&
    (indexUrl.trim() !== overview.config.indexUrl ||
      extraIndexUrl.trim() !== overview.config.extraIndexUrl);

  const filteredBasePackages = useMemo(() => {
    const list = overview?.basePackages ?? [];
    const kw = baseSearch.trim().toLowerCase();
    if (!kw) return list;
    return list.filter(
      (pkg) =>
        pkg.name.toLowerCase().includes(kw) ||
        pkg.normalizedName.includes(kw) ||
        pkg.summary.toLowerCase().includes(kw),
    );
  }, [overview?.basePackages, baseSearch]);

  const handleInitVenv = async () => {
    if (!canManage || anyMutationBusy) return;
    setInitializing(true);
    try {
      const res = await runtimeEnvApi.init();
      syncOverview(res.overview);
      showNotice("success", copy.noticeInitOk);
    } catch (err) {
      showNotice("error", describeRuntimeEnvError(err, language));
      void loadOverview(false);
    } finally {
      setInitializing(false);
    }
  };

  const handleInstall = async () => {
    if (!canManage || anyMutationBusy) return;
    setPkgTouched(true);
    const errText = validatePackageInput(pkgInput, language);
    if (errText) return;
    const specs = parsePackageInput(pkgInput);
    setInstalling(true);
    try {
      const res = await runtimeEnvApi.install(specs);
      syncOverview(res.overview);
      setPkgInput("");
      setPkgTouched(false);
      showNotice("success", copy.noticeInstallOk(specs));
    } catch (err) {
      showNotice("error", describeRuntimeEnvError(err, language));
      void loadOverview(false);
    } finally {
      setInstalling(false);
    }
  };

  const handleSaveMirror = async () => {
    if (!canManage || savingMirror) return;
    setIndexTouched(true);
    setExtraTouched(true);
    if (
      validateMirrorUrlInput(indexUrl, language) ||
      validateMirrorUrlInput(extraIndexUrl, language)
    ) {
      return;
    }
    setSavingMirror(true);
    try {
      const saved = await runtimeEnvApi.updateConfig(
        indexUrl.trim(),
        extraIndexUrl.trim(),
      );
      setOverview((prev) => (prev ? { ...prev, config: saved } : prev));
      setIndexUrl(saved.indexUrl);
      setExtraIndexUrl(saved.extraIndexUrl);
      setIndexTouched(false);
      setExtraTouched(false);
      showNotice("success", copy.noticeMirrorOk);
    } catch (err) {
      showNotice("error", describeRuntimeEnvError(err, language));
    } finally {
      setSavingMirror(false);
    }
  };

  const handleClearMirror = async () => {
    if (!canManage || savingMirror) return;
    setSavingMirror(true);
    try {
      const saved = await runtimeEnvApi.updateConfig("", "");
      setOverview((prev) => (prev ? { ...prev, config: saved } : prev));
      setIndexUrl("");
      setExtraIndexUrl("");
      setIndexTouched(false);
      setExtraTouched(false);
      showNotice("success", copy.noticeMirrorOk);
    } catch (err) {
      showNotice("error", describeRuntimeEnvError(err, language));
    } finally {
      setSavingMirror(false);
    }
  };

  const handleConfirmUninstall = async () => {
    if (!confirmPkg || !canManage || uninstalling) return;
    setUninstalling(true);
    setDialogError("");
    try {
      const res = await runtimeEnvApi.uninstall(confirmPkg.normalizedName);
      syncOverview(res.overview);
      showNotice("success", copy.noticeUninstallOk(confirmPkg.name));
      setConfirmPkg(null);
    } catch (err) {
      setDialogError(describeRuntimeEnvError(err, language));
      void loadOverview(false);
    } finally {
      setUninstalling(false);
    }
  };

  const actionLabel = (action: string) => {
    if (action === "init") return copy.actionInit;
    if (action === "install") return copy.actionInstall;
    if (action === "uninstall") return copy.actionUninstall;
    return action || "—";
  };

  const statusMeta = (
    jobStatus: string,
  ): { label: string; cls: string; color: "success" | "error" | "processing" | "default" } => {
    if (jobStatus === "succeeded")
      return { label: copy.jobSucceeded, cls: "status--success", color: "success" };
    if (jobStatus === "failed")
      return { label: copy.jobFailed, cls: "status--danger", color: "error" };
    if (jobStatus === "running")
      return { label: copy.jobRunning, cls: "status--accent", color: "processing" };
    return { label: copy.jobPending, cls: "status--default", color: "default" };
  };

  const statusTag:
    | { label: string; cls: string; color: "processing" | "success" | "warning" }
    = overview?.busy || anyMutationBusy
      ? { label: copy.statusBusy, cls: "status--accent", color: "processing" }
      : overview?.initialized
        ? { label: copy.statusReady, cls: "status--success", color: "success" }
        : { label: copy.statusNotInit, cls: "status--warning", color: "warning" };

  const cellDataLabel = (label: string): HTMLAttributes<HTMLElement> =>
    ({ "data-label": label }) as HTMLAttributes<HTMLElement>;

  const packageColumns: TableProps<RuntimeEnvPackage>["columns"] = [
    {
      title: copy.colPackage,
      key: "name",
      sorter: textSorter<RuntimeEnvPackage>((pkg) => pkg.name),
      width: 180,
      onCell: () => cellDataLabel(copy.colPackage),
      render: (_, pkg) => pkg.name,
    },
    {
      title: copy.colVersion,
      key: "version",
      sorter: textSorter<RuntimeEnvPackage>((pkg) => pkg.version),
      width: 120,
      onCell: () => cellDataLabel(copy.colVersion),
      render: (_, pkg) => pkg.version || "—",
    },
    {
      title: copy.colSummary,
      key: "summary",
      sorter: textSorter<RuntimeEnvPackage>((pkg) => pkg.summary),
      ellipsis: true,
      onCell: () => cellDataLabel(copy.colSummary),
      render: (_, pkg) => <span title={pkg.summary}>{pkg.summary || "—"}</span>,
    },
  ];

  const actionColumns: TableProps<RuntimeEnvPackage>["columns"] = canManage
    ? [
        {
          title: copy.colActions,
          key: "actions",
          className: "rtenv-col-action",
          width: 100,
          align: "center",
          render: (_, pkg) => (
            <Button
              htmlType="button"
              disabled={!pkg.removable || anyMutationBusy}
              onClick={() => {
                setDialogError("");
                setConfirmPkg(pkg);
              }}
              variant="text"
              size="small"
              color="primary"
            >
              {copy.uninstall}
            </Button>
          ),
        },
      ]
    : [];

  const customPackageColumns: TableProps<RuntimeEnvPackage>["columns"] = [
    ...(packageColumns ?? []),
    ...(actionColumns ?? []),
  ];

  const jobColumns: TableProps<RuntimeEnvJob>["columns"] = [
    {
      title: copy.colAction,
      key: "action",
      sorter: textSorter<RuntimeEnvJob>((job) => actionLabel(job.action)),
      width: 120,
      onCell: () => cellDataLabel(copy.colAction),
      render: (_, job) => actionLabel(job.action),
    },
    {
      title: copy.colTargets,
      key: "packages",
      sorter: textSorter<RuntimeEnvJob>((job) => job.packages.join(", ")),
      className: "rtenv-col-summary",
      ellipsis: true,
      onCell: () => cellDataLabel(copy.colTargets),
      render: (_, job) =>
        job.packages.length > 0 ? job.packages.join(", ") : "—",
    },
    {
      title: copy.colStatus,
      key: "status",
      sorter: textSorter<RuntimeEnvJob>((job) => statusMeta(job.status).label),
      width: 110,
      onCell: () => cellDataLabel(copy.colStatus),
      render: (_, job) => {
        const meta = statusMeta(job.status);
        return <Tag color={meta.color} className={`status ${meta.cls}`}>{meta.label}</Tag>;
      },
    },
    {
      title: copy.colActor,
      key: "actor",
      sorter: textSorter<RuntimeEnvJob>((job) => job.actor),
      width: 140,
      onCell: () => cellDataLabel(copy.colActor),
      render: (_, job) => job.actor || "—",
    },
    {
      title: copy.colTime,
      key: "createdAt",
      sorter: timestampSorter<RuntimeEnvJob>((job) => job.createdAt),
      className: "rtenv-col-version",
      width: 170,
      onCell: () => cellDataLabel(copy.colTime),
      render: (_, job) => formatTimestamp(job.createdAt, language),
    },
    {
      title: copy.colActions,
      key: "actions",
      align: "center" as const,
      className: "rtenv-col-action",
      width: 100,
      onCell: () => cellDataLabel(copy.colActions),
      render: (_, job) => (
        <Button
          htmlType="button"
          className="btn btn-ghost btn-sm"
          onClick={() => setActiveJob(job)}
          type="text"
          size="small"
        >
          {copy.viewLog}
        </Button>
      ),
    },
  ];

  return (
    <div className="page page--fixed rtenv-page" data-page="settings-runtime">
      <header className="page-head">
        <h1 className="page-title">{copy.title}</h1>
        <div className="rtenv-head-actions">
          {overview && !overview.initialized && canManage ? (
            <Button
              htmlType="button"
              className="btn btn-primary btn-sm"
              disabled={anyMutationBusy}
              onClick={() => void handleInitVenv()}
              type="primary"
              size="small"
            >
              {initializing ? copy.initializing : copy.initVenv}
            </Button>
          ) : null}
          <Button
            htmlType="button"
            disabled={reloading || status === "loading"}
            onClick={() => void loadOverview(false)}
          >
            <RefreshCcw size={15} />{" "}
            {reloading ? copy.refreshing : copy.refresh}
          </Button>
        </div>
      </header>

      {status === "loading" ? (
        <div role="status" aria-label={copy.loading}>
          <TableSkeleton rows={5} />
        </div>
      ) : status === "error" || !overview ? (
        <div className="empty">
          <div className="empty-title">{copy.loadFailed}</div>
          <div className="empty-desc">{fatalError}</div>
          <Button
            htmlType="button"
            className="btn btn-primary btn-sm"
            onClick={() => void loadOverview(true)}
            type="primary"
            size="small"
          >
            {copy.retry}
          </Button>
        </div>
      ) : (
        <div className="rtenv-body">
          {/* 1. 隔离环境概况 */}
          <section className="panel" aria-labelledby="rtenv-overview-title">
            <div className="panel-header">
              <span className="panel-title" id="rtenv-overview-title">
                {copy.overviewTitle}
              </span>
              <Tag color={statusTag.color} className={`status ${statusTag.cls}`}>{statusTag.label}</Tag>
            </div>
            <div className="panel-body rtenv-stack">
              <div className="rtenv-stats">
                <div className="rtenv-stat">
                  <span className="rtenv-stat-label">{copy.statPython}</span>
                  <span className="rtenv-stat-value">
                    {overview.pythonVersion}
                  </span>
                </div>
                <div className="rtenv-stat">
                  <span className="rtenv-stat-label">{copy.statCustom}</span>
                  <span className="rtenv-stat-value">
                    {overview.customCount}
                  </span>
                </div>
                <div className="rtenv-stat">
                  <span className="rtenv-stat-label">{copy.statBase}</span>
                  <span className="rtenv-stat-value">{overview.baseCount}</span>
                </div>
                <div className="rtenv-stat">
                  <span className="rtenv-stat-label">{copy.statInstaller}</span>
                  <span className="rtenv-stat-value">{overview.installer}</span>
                </div>
              </div>

              <dl className="kv rtenv-kv">
                <dt>{copy.kvVenvPath}</dt>
                <dd className="rtenv-mono">
                  {overview.venvPath || copy.notInitializedPath}
                </dd>
                <dt>{copy.kvPythonExec}</dt>
                <dd className="rtenv-mono">{overview.pythonExecutable}</dd>
                <dt>{copy.kvStorageBackend}</dt>
                <dd>
                  {overview.backend === "postgresql"
                    ? copy.backendPostgres
                    : copy.backendMemory}
                </dd>
              </dl>
            </div>
          </section>

          {/* 2. 自定义依赖安装与管理 */}
          <section className="panel" aria-labelledby={customHeadingId}>
            <div className="panel-header">
              <span className="panel-title" id={customHeadingId}>
                {copy.customTitle}
              </span>
            </div>
            <div className="panel-body rtenv-stack">
              {canManage ? (
                <Form
                  className="rtenv-install-form"
                  onFinish={() => void handleInstall()}
                  noValidate
                >
                  <div className="rtenv-field-head">
                    <label className="rtenv-label" htmlFor={installInputId}>
                      {copy.installLabel}
                    </label>
                  </div>
                  <div className="rtenv-install-row">
                    <Input
                      id={installInputId}
                      type="text"
                      className={`input rtenv-input${pkgValidationError ? " rtenv-input--invalid" : ""}`}
                      value={pkgInput}
                      disabled={anyMutationBusy}
                      placeholder={copy.installPlaceholder}
                      aria-invalid={pkgValidationError ? "true" : "false"}
                      aria-describedby={
                        pkgValidationError ? installErrId : undefined
                      }
                      onChange={(e) => setPkgInput(e.target.value)}
                      onBlur={() => {
                        if (pkgInput.trim()) setPkgTouched(true);
                      }}
                    />
                    <Button
                      htmlType="submit"
                      className="btn btn-primary"
                      disabled={anyMutationBusy}
                      type="primary"
                    >
                      <AppIcon icon={AppWindowPlus} size={16} />
                      {installing ? copy.installing : copy.installAction}
                    </Button>
                  </div>
                  {pkgValidationError ? (
                    <div id={installErrId} className="rtenv-field-error">
                      {pkgValidationError}
                    </div>
                  ) : null}
                </Form>
              ) : null}

              {overview.customPackages.length > 0 ? (
                <div
                  tabIndex={0}
                  role="region"
                  aria-label={copy.customTableRegionAria}
                  className="rtenv-table-region"
                >
                  <Table<RuntimeEnvPackage>
                    className="rtenv-table table--density table-sticky-head"
                    rowKey="normalizedName"
                    columns={customPackageColumns}
                    dataSource={overview.customPackages}
                    pagination={false}
                    tableLayout="fixed"
                    scroll={{ x: 700, y: 320 }}
                  />
                </div>
              ) : (
                <EmptyData variant="plain" title={copy.emptyCustom} description="" />
              )}
            </div>
          </section>

          {/* 3. PyPI 镜像源配置 */}
          <section className="panel" aria-labelledby="rtenv-mirror-title">
            <div className="panel-header">
              <span className="panel-title" id="rtenv-mirror-title">
                {copy.mirrorTitle}
              </span>
              {overview.config.hasIndexCredentials ||
              overview.config.hasExtraIndexCredentials ? (
                <Tag color="processing" className="status status--accent">{copy.credentialsSaved}</Tag>
              ) : null}
            </div>
            <div className="panel-body">
              <Form
                className="rtenv-stack"
                onFinish={() => void handleSaveMirror()}
                noValidate
              >
                <div className="rtenv-mirror-grid">
                  <div className="rtenv-field">
                    <label className="rtenv-label" htmlFor={indexInputId}>
                      {copy.indexUrlLabel}
                    </label>
                    <Input
                      id={indexInputId}
                      type="url"
                      className={`input rtenv-input${indexValidationError ? " rtenv-input--invalid" : ""}`}
                      value={indexUrl}
                      disabled={!canManage || savingMirror}
                      placeholder={copy.indexPlaceholder}
                      aria-invalid={indexValidationError ? "true" : "false"}
                      aria-describedby={
                        indexValidationError ? indexErrId : undefined
                      }
                      onChange={(e) => setIndexUrl(e.target.value)}
                      onBlur={() => setIndexTouched(true)}
                    />
                    {indexValidationError ? (
                      <div id={indexErrId} className="rtenv-field-error">
                        {indexValidationError}
                      </div>
                    ) : null}
                  </div>

                  <div className="rtenv-field">
                    <label className="rtenv-label" htmlFor={extraInputId}>
                      {copy.extraIndexUrlLabel}
                    </label>
                    <Input
                      id={extraInputId}
                      type="url"
                      className={`input rtenv-input${extraValidationError ? " rtenv-input--invalid" : ""}`}
                      value={extraIndexUrl}
                      disabled={!canManage || savingMirror}
                      placeholder={copy.extraPlaceholder}
                      aria-invalid={extraValidationError ? "true" : "false"}
                      aria-describedby={
                        extraValidationError ? extraErrId : undefined
                      }
                      onChange={(e) => setExtraIndexUrl(e.target.value)}
                      onBlur={() => setExtraTouched(true)}
                    />
                    {extraValidationError ? (
                      <div id={extraErrId} className="rtenv-field-error">
                        {extraValidationError}
                      </div>
                    ) : null}
                  </div>
                </div>

                <div className="rtenv-form-footer">
                  <span className="rtenv-hint">
                    {overview.config.updatedAt
                      ? copy.mirrorUpdatedBy(
                          overview.config.updatedBy,
                          formatTimestamp(overview.config.updatedAt, language),
                        )
                      : ""}
                  </span>
                  {canManage ? (
                    <div className="rtenv-form-actions">
                      {overview.config.indexUrl ||
                      overview.config.extraIndexUrl ? (
                        <Button
                          htmlType="button"
                          className="btn "
                          disabled={savingMirror}
                          onClick={() => void handleClearMirror()}
                        >
                          {copy.clearMirror}
                        </Button>
                      ) : null}
                      <Button
                        htmlType="submit"
                        className="btn btn-primary"
                        disabled={!mirrorDirty || savingMirror}
                        type="primary"
                      >
                        {savingMirror ? copy.savingMirror : copy.saveMirror}
                      </Button>
                    </div>
                  ) : null}
                </div>
              </Form>
            </div>
          </section>

          {/* 4. 宿主基础依赖（只读）与变更任务记录 */}
          <section className="panel" aria-labelledby={lowerHeadingId}>
            <div className="panel-header">
              <Segmented<LowerTab>
                className="rtenv-tabs"
                id={lowerHeadingId}
                value={lowerTab}
                onChange={setLowerTab}
                options={[
                  { value: "base", label: copy.tabBase(overview.baseCount) },
                  {
                    value: "jobs",
                    label: copy.tabJobs(overview.recentJobs.length),
                  },
                ]}
              />
              {lowerTab === "base" ? (
                <div className="search-box">
                  <Input
                    type="search"
                    className="input"
                    prefix={
                      <Search size={15} style={{ color: "var(--text-ph)" }} />
                    }
                    value={baseSearch}
                    placeholder={copy.searchBasePlaceholder}
                    aria-label={copy.searchBaseAria}
                    onChange={(e) => setBaseSearch(e.target.value)}
                  />
                </div>
              ) : null}
            </div>
            <div className="panel-body">
              {lowerTab === "base" ? (
                filteredBasePackages.length > 0 ? (
                  <div
                    tabIndex={0}
                    role="region"
                    aria-label={copy.baseTableRegionAria}
                    className="rtenv-table-region"
                  >
                    <Table<RuntimeEnvPackage>
                      className="rtenv-table table--density table-sticky-head"
                      rowKey="normalizedName"
                      columns={packageColumns}
                      dataSource={filteredBasePackages}
                      pagination={false}
                      tableLayout="fixed"
                      scroll={{ x: 700, y: 320 }}
                    />
                  </div>
                ) : (
                  <EmptyData variant="plain" title={copy.emptyBaseMatch} description="" />
                )
              ) : overview.recentJobs.length > 0 ? (
                <div
                  tabIndex={0}
                  role="region"
                  aria-label={copy.jobsTableRegionAria}
                  className="rtenv-table-region"
                >
                  <Table<RuntimeEnvJob>
                    className="rtenv-table table--density table-sticky-head"
                    rowKey="id"
                    columns={jobColumns}
                    dataSource={overview.recentJobs}
                    pagination={false}
                    tableLayout="fixed"
                    scroll={{ x: 820, y: 320 }}
                  />
                </div>
              ) : (
                <EmptyData variant="plain" title={copy.emptyJobs} description="" />
              )}
            </div>
          </section>

          <Slot
            id="settings.section"
            contextData={{ contract: "settings.runtime@1" }}
          />
        </div>
      )}

      {/* 卸载确认弹窗 */}
      <AppDialog
        open={confirmPkg !== null}
        onClose={() => {
          if (!uninstalling) setConfirmPkg(null);
        }}
        title={copy.confirmUninstallTitle}
        size="sm"
        busy={uninstalling}
        footer={
          <>
            <Button
              htmlType="button"
              className="btn btn-sm"
              data-autofocus
              disabled={uninstalling}
              onClick={() => setConfirmPkg(null)}
              size="small"
            >
              {copy.cancel}
            </Button>
            <Button
              htmlType="button"
              className="btn btn-danger btn-sm"
              disabled={uninstalling}
              onClick={() => void handleConfirmUninstall()}
              danger
              size="small"
            >
              {uninstalling ? copy.uninstalling : copy.confirmUninstallBtn}
            </Button>
          </>
        }
      >
        <p>{confirmPkg ? copy.confirmUninstallBody(confirmPkg.name) : ""}</p>
        {dialogError ? (
          <div className="rtenv-field-error">{dialogError}</div>
        ) : null}
      </AppDialog>

      {/* 任务日志弹窗 */}
      <AppDialog
        open={activeJob !== null}
        onClose={() => setActiveJob(null)}
        title={activeJob ? copy.logDialogTitle(activeJob.id) : ""}
        size="lg"
        footer={
          <Button
            htmlType="button"
            className="btn btn-sm"
            data-autofocus
            onClick={() => setActiveJob(null)}
            size="small"
          >
            {copy.close}
          </Button>
        }
      >
        {activeJob ? (
          <>
            <div className="rtenv-dialog-meta">
              <span>
                {copy.colAction}: {actionLabel(activeJob.action)}
              </span>
              <span>
                {copy.colActor}: {activeJob.actor || "—"}
              </span>
              <span>
                {copy.colTime}: {formatTimestamp(activeJob.createdAt, language)}
              </span>
            </div>
            {activeJob.errorMessage ? (
              <div className="rtenv-field-error" style={{ marginBottom: 8 }}>
                {activeJob.errorMessage}
              </div>
            ) : null}
            <pre className="rtenv-log-pre">
              {activeJob.outputLog || copy.logEmpty}
            </pre>
          </>
        ) : null}
      </AppDialog>

      <ToastHost items={toasts} onDismiss={dismissToast} />
    </div>
  );
}
