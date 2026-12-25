import { useCallback, useEffect, useMemo, useState } from "react";
import {
  CAP,
  Slot,
  ToastHost,
  holds,
  useComposition,
  useTheme,
  useToasts,
  type Language,
} from "../../../../host";
import { OrgConfirmDialog } from "./OrgConfirmDialog";
import { OrgForm } from "./OrgForm";
import { OrgTree } from "./OrgTree";
import "./org-management.css";
import {
  createOrganization,
  deleteOrganization,
  describeApiError,
  downloadTextFile,
  exportOrganizationsCsv,
  updateOrganization,
  type Organization,
  type OrganizationUpdatePayload,
  type OrgStatus,
} from "./orgApi";
import { diffOrganization, type OrgFormValues } from "./orgUtils";
import { useOrganizations } from "./useOrganizations";
import { Button, Input, Select } from "antd";
import { Download, Plus, RefreshCcw, Search } from "lucide-react";

type PendingWrite =
  | { kind: "status"; org: Organization; nextStatus: OrgStatus }
  | { kind: "delete"; org: Organization };

const ORG_PAGE_COPY: Record<
  Language,
  {
    title: string;
    exporting: string;
    exportBtn: string;
    createBtn: string;
    searchPlaceholder: string;
    searchAria: string;
    statusAria: string;
    allStatus: string;
    statusActive: string;
    statusDisabled: string;
    refresh: string;
    refreshing: string;
    noChanges: string;
    exportEmpty: string;
    exported: (count: number) => string;
    created: (name: string) => string;
    updated: (name: string) => string;
    statusChanged: (nextStatus: OrgStatus, name: string) => string;
    deleted: (name: string) => string;
    confirmDisableTitle: string;
    confirmEnableTitle: string;
    confirmDisableBtn: string;
    confirmEnableBtn: string;
    confirmDisableDesc: (name: string) => string;
    confirmEnableDesc: (name: string) => string;
    confirmDeleteTitle: string;
    confirmDeleteBtn: string;
    confirmDeleteDesc: (name: string) => string;
  }
> = {
  zh: {
    title: "组织管理",
    exporting: "导出中…",
    exportBtn: "导出组织",
    createBtn: "新建组织",
    searchPlaceholder: "搜索组织、编码或负责人",
    searchAria: "搜索组织",
    statusAria: "按状态筛选",
    allStatus: "全部状态",
    statusActive: "启用",
    statusDisabled: "停用",
    refresh: "刷新",
    refreshing: "刷新中…",
    noChanges: "没有需要保存的修改。",
    exportEmpty: "导出内容为空，请稍后重试。",
    exported: (count) => `已导出 ${count} 个组织的 CSV 清单`,
    created: (name) => `已创建组织「${name}」`,
    updated: (name) => `已保存「${name}」的修改`,
    statusChanged: (nextStatus, name) => `已${nextStatus}「${name}」`,
    deleted: (name) => `已删除组织「${name}」`,
    confirmDisableTitle: "停用组织",
    confirmEnableTitle: "启用组织",
    confirmDisableBtn: "确认停用",
    confirmEnableBtn: "确认启用",
    confirmDisableDesc: (name) =>
      `停用后「${name}」成员的现有会话与登录将受限，可随时重新启用。`,
    confirmEnableDesc: (name) => `启用后「${name}」的成员恢复登录与组织归属。`,
    confirmDeleteTitle: "删除组织",
    confirmDeleteBtn: "确认删除",
    confirmDeleteDesc: (name) =>
      `确认永久删除空组织「${name}」吗？此操作无法撤销。`,
  },
  en: {
    title: "Organizations",
    exporting: "Exporting…",
    exportBtn: "Export",
    createBtn: "New Organization",
    searchPlaceholder: "Search name, code, or leader",
    searchAria: "Search organizations",
    statusAria: "Filter by status",
    allStatus: "All Statuses",
    statusActive: "Active",
    statusDisabled: "Disabled",
    refresh: "Refresh",
    refreshing: "Refreshing…",
    noChanges: "No changes to save.",
    exportEmpty: "Export returned empty content.",
    exported: (count) => `Exported ${count} organizations to CSV`,
    created: (name) => `Created organization "${name}"`,
    updated: (name) => `Saved changes to "${name}"`,
    statusChanged: (nextStatus, name) =>
      nextStatus === "停用" ? `Disabled "${name}"` : `Enabled "${name}"`,
    deleted: (name) => `Deleted organization "${name}"`,
    confirmDisableTitle: "Disable Organization",
    confirmEnableTitle: "Enable Organization",
    confirmDisableBtn: "Disable",
    confirmEnableBtn: "Enable",
    confirmDisableDesc: (name) =>
      `Disabling "${name}" blocks its members from signing in and revokes active sessions.`,
    confirmEnableDesc: (name) =>
      `Enabling "${name}" restores sign-in access for its members.`,
    confirmDeleteTitle: "Delete Organization",
    confirmDeleteBtn: "Delete",
    confirmDeleteDesc: (name) =>
      `Permanently delete organization "${name}"? This cannot be undone.`,
  },
};

/** 组织管理（设置 /settings/orgs）：真实接口驱动组织树、写操作二次确认与配额详情。 */
export function OrgManagementPane() {
  const { language } = useTheme();
  const copy = ORG_PAGE_COPY[language];
  const { can } = useComposition();
  // 写入口各按操作级点显隐（docs/PERMISSION-ACTIONS.md §2「用户管理」的组织资源）：新建 = org.create，
  // 编辑（含启停）= org.edit，导出 = org.export，删除 = org.delete。
  const canCreate = holds(can, CAP.org.create);
  const canEdit = holds(can, CAP.org.edit);
  const canExport = holds(can, CAP.org.export);
  const canDelete = holds(can, CAP.org.delete);
  const orgs = useOrganizations();

  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [formMode, setFormMode] = useState<"create" | "edit" | null>(null);
  const [editing, setEditing] = useState<Organization | null>(null);
  const [pending, setPending] = useState<PendingWrite | null>(null);
  const [submitting, setSubmitting] = useState(false);
  const [writeError, setWriteError] = useState<string | null>(null);
  const { items: toasts, push: notify, dismiss: dismissToast } = useToasts();
  const [exporting, setExporting] = useState(false);

  const organizations = useMemo(() => orgs.data?.items ?? [], [orgs.data]);

  // 列表刷新 / 筛选后，保证始终有一个可展示的选中组织
  useEffect(() => {
    if (organizations.length === 0) {
      if (selectedId !== null) setSelectedId(null);
      return;
    }
    if (!selectedId || !organizations.some((org) => org.id === selectedId)) {
      const fallback =
        organizations.find((org) => org.isRoot) ?? organizations[0];
      setSelectedId(fallback.id);
    }
  }, [organizations, selectedId]);

  const closeForm = useCallback(() => {
    setFormMode(null);
    setEditing(null);
    setWriteError(null);
  }, []);

  const openCreate = useCallback(() => {
    setEditing(null);
    setWriteError(null);
    setFormMode("create");
  }, []);

  const openEdit = useCallback((org: Organization) => {
    setEditing(org);
    setWriteError(null);
    setFormMode("edit");
  }, []);

  const handleFormSubmit = async (values: OrgFormValues): Promise<void> => {
    if (formMode === "edit" && editing) {
      const changes = diffOrganization(
        editing,
        values,
        values.parentId,
        language,
      );
      if (changes.length === 0) {
        notify(copy.noChanges, "info");
        closeForm();
        return;
      }
      const payload: OrganizationUpdatePayload = {};
      if (values.name !== editing.name) payload.name = values.name;
      if (values.code && values.code !== editing.code) {
        payload.code = values.code;
      }
      if (values.leader !== editing.leader) payload.leader = values.leader;
      if (values.description !== editing.description) {
        payload.description = values.description;
      }
      if (!editing.isRoot && values.parentId !== (editing.parentId ?? "")) {
        payload.parentId = values.parentId || null;
      }
      const updated = await updateOrganization(editing.id, payload);
      notify(copy.updated(updated.name), "success");
      closeForm();
      orgs.refresh();
      return;
    }

    const created = await createOrganization({
      name: values.name,
      code: values.code || undefined,
      parentId: values.parentId || null,
      leader: values.leader || undefined,
      description: values.description || undefined,
    });
    setSelectedId(created.id);
    notify(copy.created(created.name), "success");
    closeForm();
    orgs.refresh();
  };

  const handleToggleStatus = (org: Organization) => {
    setWriteError(null);
    setPending({
      kind: "status",
      org,
      nextStatus: org.status === "停用" ? "启用" : "停用",
    });
  };

  const handleDelete = (org: Organization) => {
    setWriteError(null);
    setPending({ kind: "delete", org });
  };

  const handleExport = async () => {
    setExporting(true);
    try {
      const csv = await exportOrganizationsCsv();
      if (!csv.trim()) {
        notify(copy.exportEmpty, "danger");
        return;
      }
      downloadTextFile("wharttest-organizations.csv", csv);
      notify(copy.exported(organizations.length), "success");
    } catch (error) {
      notify(describeApiError(error, language), "danger");
    } finally {
      setExporting(false);
    }
  };

  const runPending = async () => {
    if (!pending) return;
    setSubmitting(true);
    setWriteError(null);
    try {
      if (pending.kind === "delete") {
        await deleteOrganization(pending.org.id);
        if (selectedId === pending.org.id) setSelectedId(null);
        if (editing?.id === pending.org.id) closeForm();
        notify(copy.deleted(pending.org.name), "success");
      } else {
        const updated = await updateOrganization(pending.org.id, {
          status: pending.nextStatus,
        });
        notify(copy.statusChanged(pending.nextStatus, updated.name), "success");
      }
      setPending(null);
      orgs.refresh();
    } catch (error) {
      setWriteError(describeApiError(error, language));
    } finally {
      setSubmitting(false);
    }
  };

  const dialog = (() => {
    if (!pending) return null;
    if (pending.kind === "delete") {
      return {
        title: copy.confirmDeleteTitle,
        confirmLabel: copy.confirmDeleteBtn,
        tone: "danger" as const,
        description: (
          <p className="org-confirm-body">
            {copy.confirmDeleteDesc(pending.org.name)}
          </p>
        ),
      };
    }
    const disabling = pending.nextStatus === "停用";
    return {
      title: disabling ? copy.confirmDisableTitle : copy.confirmEnableTitle,
      confirmLabel: disabling ? copy.confirmDisableBtn : copy.confirmEnableBtn,
      tone: disabling ? ("danger" as const) : ("primary" as const),
      description: (
        <p className="org-confirm-body">
          {disabling
            ? copy.confirmDisableDesc(pending.org.name)
            : copy.confirmEnableDesc(pending.org.name)}
        </p>
      ),
    };
  })();

  return (
    <div className="page page--fixed org-page" data-page="settings-orgs">
      <header className="page-head">
        <h1 className="page-title">{copy.title}</h1>
        <div className="page-actions">
          <Button onClick={orgs.refresh} disabled={orgs.loading}>
            <RefreshCcw size={15} />
            {orgs.loading ? copy.refreshing : copy.refresh}
          </Button>
          {canExport ? (
            <Button
              htmlType="button"
              onClick={handleExport}
              disabled={exporting || orgs.loading}
            >
              <Download size={15} />
              {exporting ? copy.exporting : copy.exportBtn}
            </Button>
          ) : null}
          {canCreate ? (
            <Button htmlType="button" onClick={openCreate} type="primary">
              <Plus size={15} />
              {copy.createBtn}
            </Button>
          ) : null}
        </div>
      </header>
      <div className="panel page-panel">
        <div className="search-toolbar">
          <div className="search-box">
            <Input
              className="input"
              prefix={<Search size={15} style={{ color: "var(--text-ph)" }} />}
              value={orgs.keyword}
              placeholder={copy.searchPlaceholder}
              aria-label={copy.searchAria}
              onChange={(event) => orgs.setKeyword(event.target.value)}
            />
            <div className="select-wrap select-wrap--auto">
              <Select
                className="select"
                aria-label={copy.statusAria}
                value={orgs.status}
                onChange={(value) => orgs.setStatus(value as OrgStatus | "")}
              >
                <Select.Option value="">{copy.allStatus}</Select.Option>
                <Select.Option value="启用">{copy.statusActive}</Select.Option>
                <Select.Option value="停用">
                  {copy.statusDisabled}
                </Select.Option>
              </Select>
            </div>
          </div>

          <div className="actions"></div>
        </div>

        <div className="org-layout">
          <OrgTree
            organizations={organizations}
            loading={orgs.loading}
            error={orgs.error}
            hasFilters={orgs.hasFilters}
            canCreate={canCreate}
            canEdit={canEdit}
            selectedId={selectedId}
            onSelect={(org) => setSelectedId(org.id)}
            onEdit={openEdit}
            onToggleStatus={handleToggleStatus}
            onDelete={canDelete ? handleDelete : undefined}
            onRetry={orgs.refresh}
            onClearFilters={orgs.resetFilters}
            onCreate={openCreate}
          />
        </div>
      </div>

      <div className="org-plugin-slot">
        <Slot id="settings.section" contextData={{ scope: "orgs" }} />
      </div>

      {formMode ? (
        <OrgForm
          key={formMode === "edit" ? (editing?.id ?? "edit") : "create"}
          mode={formMode}
          initial={editing}
          organizations={organizations}
          onSubmit={handleFormSubmit}
          onCancel={closeForm}
        />
      ) : null}

      {dialog ? (
        <OrgConfirmDialog
          title={dialog.title}
          description={dialog.description}
          confirmLabel={dialog.confirmLabel}
          tone={dialog.tone}
          busy={submitting}
          error={writeError}
          onConfirm={runPending}
          onCancel={() => {
            if (submitting) return;
            setPending(null);
            setWriteError(null);
          }}
        />
      ) : null}

      <ToastHost items={toasts} onDismiss={dismissToast} />
    </div>
  );
}
