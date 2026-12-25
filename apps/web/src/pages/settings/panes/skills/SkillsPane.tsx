import { useCallback, useEffect, useMemo, useState } from "react";
import { Slot, ToastHost, useComposition, useToasts } from "../../../../host";
import { useTheme } from "../../../../host/ThemeProvider";
import { SKILLS_COPY } from "./Skills.copy";
import {
  canDeleteSkill,
  canEditSkill,
  canSwitchSkillScope,
  skillActionCaps,
} from "./Skills.caps";
import {
  SKILL_SCOPE_FORBIDDEN_COPY,
  deleteSkill,
  describeSkillError,
  describeSkillScopeError,
  fetchStoreSettings,
  installStoreSkill,
  localizedSkillCategoryLabel,
  needsStoreConfig,
  setSkillScope,
  toggleSkill,
  type ItemScope,
  type SkillCategoryOption,
  type SkillRecord,
  type SkillStoreRecord,
  type SkillStoreSettings,
} from "./SkillsApi";
import { useSkillsCatalog } from "./SkillsCatalog";
import { SkillsConfirmDialog } from "./SkillsConfirmDialog";
import { SkillsDetailDrawer } from "./SkillsDetailDrawer";
import { SkillsHubSettings } from "./SkillsHubSettings";
import { SkillsImportDialog } from "./SkillsImportDialog";
import { formatImportToast } from "./SkillsImportHelpers";
import {
  SkillsEmpty,
  SkillsError,
  SkillsStoreSkeleton,
  SkillsTableSkeleton,
} from "./SkillsStates";
import "./SkillsPane.css";
import {
  Button,
  Card,
  Input,
  Segmented,
  Select,
  Switch,
  Tag,
  type TableProps,
} from "antd";
import { AppTable as Table, compareSortNumber, numberSorter, textSorter } from "../../../../components/table";
import { RefreshCcw, Search, Upload } from "lucide-react";

type TabKey = "installed" | "store";

type PendingAction =
  | { kind: "toggle"; skill: SkillRecord; enabled: boolean }
  | { kind: "install"; skill: SkillStoreRecord }
  | { kind: "delete"; skill: SkillRecord };

interface Feedback {
  tone: "success" | "danger";
  text: string;
}

export function SkillsPane() {
  const { language } = useTheme();
  const copy = SKILLS_COPY[language];

  const catalog = useSkillsCatalog();
  const { can } = useComposition();
  /** 操作级能力位（docs/PERMISSION-ACTIONS.md §2）：公共项按动作点显隐，私有项自助；页面不判权。 */
  const caps = skillActionCaps(can);

  const [tab, setTab] = useState<TabKey>("installed");
  const [pending, setPending] = useState<PendingAction | null>(null);
  const [importOpen, setImportOpen] = useState(false);
  const [updateTarget, setUpdateTarget] = useState<SkillRecord | null>(null);
  const [inspectSkillId, setInspectSkillId] = useState<string | null>(null);
  /** 正在切换可见范围的那一行（提交期间该行胶囊禁用）。 */
  const [scopeBusyId, setScopeBusyId] = useState<string | null>(null);
  const [drawerRefreshSeq, setDrawerRefreshSeq] = useState(0);
  const [hubOpen, setHubOpen] = useState(false);
  const [hubSettings, setHubSettings] = useState<SkillStoreSettings | null>(
    null,
  );
  const { items: toasts, push: pushToast, dismiss: dismissToast } = useToasts();

  const notify = useCallback(
    (tone: Feedback["tone"], text: string) => {
      pushToast(text, tone);
    },
    [pushToast],
  );

  useEffect(() => {
    let alive = true;
    void fetchStoreSettings()
      .then((next) => {
        if (alive) setHubSettings(next);
      })
      .catch(() => {
        if (alive) setHubSettings(null);
      });
    return () => {
      alive = false;
    };
  }, []);

  const hubReady = Boolean(hubSettings?.hasToken);

  const installedIds = useMemo(
    () => new Set(catalog.installed.items.map((item) => item.id)),
    [catalog.installed.items],
  );

  const inspectingSkill = useMemo(
    () =>
      inspectSkillId
        ? (catalog.installed.items.find((item) => item.id === inspectSkillId) ??
          null)
        : null,
    [inspectSkillId, catalog.installed.items],
  );

  const dialog = useMemo(() => {
    if (!pending) return null;
    if (pending.kind === "toggle") {
      const { skill, enabled } = pending;
      return {
        title: enabled ? copy.confirm.enableTitle : copy.confirm.disableTitle,
        description: enabled
          ? copy.confirm.enableDesc(skill.name)
          : copy.confirm.disableDesc(skill.name),
        detail: (
          <span className="skl-confirm-meta">
            v{skill.version} · {localizedSkillCategoryLabel(skill.category, skill.categoryLabel, language)}
          </span>
        ),
        confirmLabel: enabled
          ? copy.confirm.enableBtn
          : copy.confirm.disableBtn,
        tone: enabled ? ("default" as const) : ("danger" as const),
      };
    }
    if (pending.kind === "delete") {
      const { skill } = pending;
      return {
        title: copy.confirm.deleteTitle,
        description: copy.confirm.deleteDesc(skill.name),
        detail: (
          <span className="skl-confirm-meta">
            v{skill.version} · {localizedSkillCategoryLabel(skill.category, skill.categoryLabel, language)}
          </span>
        ),
        confirmLabel: copy.confirm.deleteBtn,
        tone: "danger" as const,
      };
    }
    const { skill } = pending;
    return {
      title: copy.confirm.installTitle,
      description: copy.confirm.installDesc(skill.name),
      detail: (
        <span className="skl-confirm-meta">
          v{skill.version} · {skill.author}
        </span>
      ),
      confirmLabel: copy.confirm.installBtn,
      tone: "default" as const,
    };
  }, [pending, copy]);

  const runPending = async () => {
    if (!pending) return;
    try {
      if (pending.kind === "toggle") {
        await toggleSkill(pending.skill.id, pending.enabled);
        notify(
          "success",
          pending.enabled
            ? copy.toasts.enabled(pending.skill.name)
            : copy.toasts.disabled(pending.skill.name),
        );
      } else if (pending.kind === "delete") {
        await deleteSkill(pending.skill.id);
        if (inspectSkillId === pending.skill.id) setInspectSkillId(null);
        notify("success", copy.toasts.deleted(pending.skill.name));
      } else {
        await installStoreSkill(pending.skill.id);
        notify("success", copy.toasts.installed(pending.skill.name));
      }
      setPending(null);
      catalog.reload();
    } catch (err) {
      throw new Error(describeSkillError(err, language).message);
    }
  };

  /** 行内可见范围开关：成功后按列表既有口径重拉（视图按 scope 过滤，条目随之离开 / 进入当前视图）。 */
  const changeSkillScope = async (skill: SkillRecord, next: ItemScope) => {
    if (next === skill.scope || scopeBusyId !== null) return;
    setScopeBusyId(skill.id);
    try {
      await setSkillScope(skill.id, next);
      catalog.reload();
    } catch (err) {
      notify("danger", describeSkillScopeError(err, language).message);
    } finally {
      setScopeBusyId(null);
    }
  };

  const installedColumns: TableProps<SkillRecord>["columns"] = [
    {
      title: copy.table.name,
      key: "name",
      sorter: textSorter<SkillRecord>((skill) => skill.name),
      className: "skl-col-name",
      width: 180,
      render: (_, skill) => (
        <Button
          title={skill.name}
          onClick={() => setInspectSkillId(skill.id)}
          variant="text"
          color="primary"
        >
          {skill.name}
        </Button>
      ),
    },
    {
      title: copy.table.desc,
      key: "description",
      sorter: textSorter<SkillRecord>((skill) => skill.description),
      className: "skl-col-desc",
      render: (_, skill) => (
        <div className="skl-skill-desc" title={skill.description || undefined}>
          {skill.description || "—"}
        </div>
      ),
    },
    {
      title: copy.table.files,
      key: "files",
      sorter: (a, b) =>
        compareSortNumber(a.fileCount ?? 1, b.fileCount ?? 1) ||
        compareSortNumber(a.scriptCount ?? 0, b.scriptCount ?? 0),
      className: "skl-col-files",
      width: 108,
      render: (_, skill) => {
        const fileCount = skill.fileCount ?? 1;
        const scriptCount = skill.scriptCount ?? 0;
        return fileCount > 1 || scriptCount > 0 ? (
          <Tag color="default" className="status no-circle skl-files-pill">
            {copy.table.filesBadge(fileCount, scriptCount)}
          </Tag>
        ) : (
          <span className="skl-mono">{copy.table.singleMd}</span>
        );
      },
    },
    {
      title: copy.table.version,
      key: "version",
      sorter: textSorter<SkillRecord>((skill) => skill.version),
      className: "skl-col-version",
      width: 148,
      render: (_, skill) => <span className="skl-mono">v{skill.version}</span>,
    },
    {
      title: copy.table.category,
      key: "category",
      sorter: textSorter<SkillRecord>((skill) =>
        localizedSkillCategoryLabel(skill.category, skill.categoryLabel, language),
      ),
      className: "skl-col-category",
      width: 108,
      render: (_, skill) => (
        <Tag color="processing" className="status status--accent">
          {localizedSkillCategoryLabel(skill.category, skill.categoryLabel, language)}
        </Tag>
      ),
    },
    {
      title: copy.table.visibility,
      key: "scope",
      className: "skl-col-scope",
      align: "left" as const,
      width: 88,
      sorter: textSorter<SkillRecord>((skill) => skill.scope),
      render: (_, skill) => {
        // 可见范围开关：私有改公共 = 新建公共项（ai.skill.create），公共改私有 = 调整范围（ai.skill.edit）。
        const canSwitchScope = canSwitchSkillScope(skill, caps);
        return (
          <Switch
            checked={skill.scope === "private"}
            disabled={!canSwitchScope || scopeBusyId === skill.id}
            aria-label={
              skill.scope === "private"
                ? copy.table.makePublicAction(skill.name)
                : copy.table.makePrivateAction(skill.name)
            }
            title={
              canSwitchScope ? undefined : SKILL_SCOPE_FORBIDDEN_COPY[language]
            }
            onChange={(checked) =>
              void changeSkillScope(skill, checked ? "private" : "public")
            }
          />
        );
      },
    },
    {
      title: copy.table.enabled,
      key: "enabled",
      sorter: numberSorter<SkillRecord>((skill) => skill.enabled),
      className: "skl-col-state",
      align: "left" as const,
      width: 88,
      render: (_, skill) => (
        <Switch
          checked={skill.enabled}
          disabled={!canEditSkill(skill, caps)}
          aria-label={
            skill.enabled
              ? copy.table.disableAction(skill.name)
              : copy.table.enableAction(skill.name)
          }
          onChange={(checked) =>
            setPending({ kind: "toggle", skill, enabled: checked })
          }
        />
      ),
    },
    {
      title: copy.table.actions,
      key: "actions",
      align: "center" as const,
      className: "skl-col-actions",
      width: 140,
      render: (_, skill) => (
        <div className="inline-row-actions skl-row-actions">
          <Button
            htmlType="button"
            onClick={() => setInspectSkillId(skill.id)}
            variant="text"
            color="primary"
          >
            {copy.table.inspect}
          </Button>
          <Button
            aria-label={copy.table.uninstallAction(skill.name)}
            disabled={!canDeleteSkill(skill, caps)}
            onClick={() => setPending({ kind: "delete", skill })}
            variant="text"
            color="danger"
          >
            {copy.table.uninstall}
          </Button>
        </div>
      ),
    },
  ];

  const { installed, store } = catalog;

  const categoryOptions = useMemo<SkillCategoryOption[]>(() => {
    const fromServer =
      tab === "installed" ? installed.categories : store.categories;
    if (fromServer.length === 0)
      return [{ id: "all", label: copy.allCategory, count: 0 }];
    return fromServer.map((opt) =>
      opt.id === "all"
        ? { ...opt, label: copy.allCategory }
        : { ...opt, label: localizedSkillCategoryLabel(opt.id, opt.label, language) },
    );
  }, [tab, installed.categories, store.categories, copy.allCategory, language]);

  useEffect(() => {
    if (catalog.category === "all") return;
    const fromServer =
      tab === "installed" ? installed.categories : store.categories;
    if (fromServer.length === 0) return;
    if (fromServer.some((option) => option.id === catalog.category)) return;
    catalog.setCategory("all");
  }, [
    tab,
    installed.categories,
    store.categories,
    catalog.category,
    catalog.setCategory,
  ]);

  const renderInstalled = () => {
    if (installed.error) {
      return (
        <SkillsError
          title={copy.installedStates.loadErrorTitle}
          message={installed.error.message}
          retryLabel={copy.store.retry}
          onRetry={catalog.reload}
        />
      );
    }
    if (installed.loading) return <SkillsTableSkeleton />;
    if (installed.items.length === 0) {
      if (catalog.hasInstalledFilters) {
        return (
          <SkillsEmpty
            title={copy.store.noMatchTitle}
            description={copy.store.noMatchDesc}
            action={
              <Button
                className="btn btn-sm"
                htmlType="button"
                onClick={catalog.clearFilters}
                size="small"
              >
                {copy.store.clearFilters}
              </Button>
            }
          />
        );
      }
      return (
        <SkillsEmpty
          title={copy.installedStates.emptyTitle}
          description={copy.installedStates.emptyDesc}
          action={
            <Button
              className="btn btn-sm btn-primary"
              htmlType="button"
              onClick={() => setTab("store")}
              type="primary"
              size="small"
            >
              {copy.installedStates.goStore}
            </Button>
          }
        />
      );
    }
    return (
      <div className="table-wrap">
        <Table<SkillRecord>
          className="table table--auto skl-table"
          rowKey="id"
          columns={installedColumns}
          dataSource={installed.items}
          pagination={false}
          tableLayout="fixed"
          scroll={{ x: 1000, y: 360 }}
          rowClassName={() => "skl-row"}
        />
      </div>
    );
  };

  const renderStore = () => {
    if (store.error) {
      const configurable = needsStoreConfig(store.error.code);
      return (
        <div className="empty skl-empty" role="alert">
          <div className="empty-title">{copy.store.loadErrorTitle}</div>
          <div className="empty-desc">{store.error.message}</div>
          <div className="skl-empty-actions">
            <Button
              className="btn btn-sm"
              htmlType="button"
              onClick={catalog.reload}
              size="small"
            >
              {copy.store.retry}
            </Button>
            {configurable ? (
              <Button
                className="btn btn-sm btn-primary"
                htmlType="button"
                disabled={!caps.canEdit}
                onClick={() => setHubOpen(true)}
                type="primary"
                size="small"
              >
                {copy.store.goConfigure}
              </Button>
            ) : null}
          </div>
        </div>
      );
    }
    if (store.loading) return <SkillsStoreSkeleton />;
    if (store.items.length === 0) {
      return catalog.hasFilters ? (
        <SkillsEmpty
          title={copy.store.noMatchTitle}
          description={copy.store.noMatchDesc}
          action={
            <Button
              className="btn btn-sm"
              htmlType="button"
              onClick={catalog.clearFilters}
              size="small"
            >
              {copy.store.clearFilters}
            </Button>
          }
        />
      ) : (
        <SkillsEmpty
          title={copy.store.emptyTitle}
          description={copy.store.emptyDesc}
        />
      );
    }
    return (
      <div className="skl-store-grid">
        {store.items.map((item) => {
          const installedHere = item.installed || installedIds.has(item.id);
          return (
            <Card className="skl-store-card" key={item.id}>
              <div className="skl-store-head">
                <div className="skl-store-copy">
                  <div className="skl-store-name">{item.name}</div>
                  <div className="skl-store-meta">
                    v{item.version} · {item.author}
                  </div>
                </div>
                {installedHere ? (
                  <Tag color="success" className="status status--success">
                    {copy.store.installedTag}
                  </Tag>
                ) : null}
              </div>
              <p className="skl-store-desc">{item.description}</p>
              <div className="skl-store-foot">
                <div className="skl-tags">
                  {item.tags.slice(0, 3).map((tag) => (
                    <Tag color="default" className="tag tag--outline" key={tag}>
                      {tag}
                    </Tag>
                  ))}
                </div>
                {installedHere ? null : (
                  <Button
                    className="btn btn-sm btn-primary"
                    htmlType="button"
                    onClick={() => setPending({ kind: "install", skill: item })}
                    type="primary"
                    size="small"
                  >
                    {copy.store.installBtn}
                  </Button>
                )}
              </div>
            </Card>
          );
        })}
      </div>
    );
  };

  const renderToolbar = (activeTab: TabKey) => {
    const refreshing =
      activeTab === "installed" ? installed.refreshing : store.refreshing;
    return (
      <div className="search-toolbar">
        <div className="search-box">
          <Input
            className="input"
            type="search"
            prefix={<Search size={15} style={{ color: "var(--text-ph)" }} />}
            value={catalog.keyword}
            placeholder={copy.searchPlaceholder}
            aria-label={copy.searchPlaceholder}
            onChange={(event) => catalog.setKeyword(event.target.value)}
          />
          <div className="select-wrap select-wrap--auto">
            <Select
              className="select"
              aria-label={copy.categoryFilterLabel}
              value={catalog.category}
              onChange={(value) => catalog.setCategory(value)}
            >
              {categoryOptions.map((option) => (
                <Select.Option key={option.id} value={option.id}>
                  {option.label}
                </Select.Option>
              ))}
            </Select>
          </div>
        </div>
        <div className="actions">
          {(
            activeTab === "installed"
              ? catalog.hasInstalledFilters
              : catalog.hasFilters
          ) ? (
            <Button
              htmlType="button"
              onClick={catalog.clearFilters}
              type="primary"
            >
              {copy.clear}
            </Button>
          ) : null}
          <Button
            htmlType="button"
            onClick={catalog.reload}
            disabled={refreshing}
          >
            <RefreshCcw size={15} />{" "}
            {refreshing ? copy.refreshing : copy.refresh}
          </Button>
          {activeTab === "store" ? (
            <div className="skl-hub">
              <Button
                htmlType="button"
                disabled={!caps.canEdit}
                onClick={() => setHubOpen(true)}
              >
                {copy.hubConfigure}
              </Button>
              {hubSettings ? (
                <>
                  <span
                    className={`dot ${hubReady ? "dot--success" : "dot--tertiary"}`}
                    aria-hidden="true"
                  />
                  <span
                    className="skl-hub-state"
                    title={hubReady ? undefined : copy.hubBrowseOnlyHint}
                  >
                    {hubReady ? copy.hubConnected : copy.hubBrowseOnly}
                  </span>
                </>
              ) : null}
            </div>
          ) : null}
        </div>
      </div>
    );
  };

  const renderTabContent = (activeTab: TabKey) => (
    <>
      {renderToolbar(activeTab)}
      <div className="page-panel skl-pane">
        {activeTab === "installed" ? renderInstalled() : renderStore()}
      </div>
    </>
  );

  return (
    <div className="page page--fixed skl" data-page="settings-skills">
      <header className="page-head">
        <h1 className="page-title">{copy.title}</h1>
        <div className="page-actions">
          <Button
            htmlType="button"
            onClick={() => {
              setUpdateTarget(null);
              setImportOpen(true);
            }}
            type="primary"
          >
            <Upload size={15} /> {copy.importBtn}
          </Button>
        </div>
      </header>

      <div className="panel page-panel skl-panel">
        <div className="skl-seg-row">
          <Segmented<TabKey>
            className="skl-segmented"
            aria-label={copy.tabsViewLabel}
            value={tab}
            options={[
              {
                value: "installed",
                label: (
                  <>
                    <span>{copy.tabInstalled}</span>
                    <span className="segmented-count skl-seg-cnt">
                      {installed.total}
                    </span>
                  </>
                ),
              },
              {
                value: "store",
                label: (
                  <>
                    <span>{copy.tabStore}</span>
                    <span className="segmented-count skl-seg-cnt">
                      {store.total}
                    </span>
                  </>
                ),
              },
            ]}
            onChange={(next) => setTab(next)}
          />
        </div>
        {renderTabContent(tab)}
      </div>

      <Slot id="settings.section" contextData={{ scope: "skills" }} />

      <SkillsDetailDrawer
        skill={inspectingSkill}
        refreshVersion={drawerRefreshSeq}
        canEdit={Boolean(
          inspectingSkill && canEditSkill(inspectingSkill, caps),
        )}
        canDelete={Boolean(
          inspectingSkill && canDeleteSkill(inspectingSkill, caps),
        )}
        onClose={() => setInspectSkillId(null)}
        onToggle={(skill, nextEnabled) =>
          setPending({ kind: "toggle", skill, enabled: nextEnabled })
        }
        onUpdatePackage={(skill) => {
          setUpdateTarget(skill);
          setImportOpen(true);
        }}
        onDelete={(skill) => setPending({ kind: "delete", skill })}
      />

      <SkillsConfirmDialog
        open={pending !== null}
        title={dialog?.title ?? ""}
        description={dialog?.description ?? ""}
        detail={dialog?.detail}
        confirmLabel={dialog?.confirmLabel ?? ""}
        tone={dialog?.tone ?? "default"}
        onCancel={() => setPending(null)}
        onConfirm={runPending}
      />

      <SkillsHubSettings
        open={hubOpen}
        settings={hubSettings}
        canTest={caps.canTest}
        onClose={() => setHubOpen(false)}
        onSaved={(next) => {
          setHubSettings(next);
          setHubOpen(false);
          notify("success", copy.hubSavedToast);
          catalog.reload();
        }}
      />

      <SkillsImportDialog
        open={importOpen}
        installedIds={installedIds}
        targetSkill={updateTarget}
        canCreate={caps.canCreate}
        onClose={() => {
          setImportOpen(false);
          setUpdateTarget(null);
        }}
        onImported={(skill, updated) => {
          setImportOpen(false);
          setUpdateTarget(null);
          // 成功提示点明实际落下的 Skill ID；包内目录名与 ID 不一致时说明已按 ID 安装（WHTEST-1216）。
          notify("success", formatImportToast(copy.toasts, skill, updated));
          setDrawerRefreshSeq((seq) => seq + 1);
          catalog.reload();
        }}
      />

      <ToastHost items={toasts} onDismiss={dismissToast} />
    </div>
  );
}
