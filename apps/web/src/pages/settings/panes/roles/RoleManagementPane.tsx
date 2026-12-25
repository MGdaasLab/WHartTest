import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { Slot, ToastHost, useComposition, useTheme, useToasts, type Language } from '../../../../host';
import { navigate } from '../../../../router';
import { GOVERNANCE_WRITE_POINTS } from '../../../../routes';
import { ConfirmDialog } from './ConfirmDialog';
import { PaneErrorState, TableSkeleton } from '../shared/PaneStates';
import type { NoticeState } from '../shared/PaneStates';
import { RoleFormDialog } from './RoleFormDialog';
import { RoleListPanel } from './RoleListPanel';
import { EmptyData } from '../../../../components/empty';
import { RolePermissionPanel } from './RolePermissionPanel';
import { createRole, deleteRole, describeRoleError, updateRole } from './roleApi';
import { useRoleAdminData } from './useRoleAdminData';
import { builtinRoleName } from '../orgs/builtinIdentityLabels';
import type { RoleMetaSubmit, RoleRecord, RoleUpdatePayload } from './types';
import { deriveModuleTags } from './types';
import './RoleManagementPane.css';
import { Button } from 'antd';
import { RefreshCcw, Save, Undo2 } from 'lucide-react';


const ROLE_PAGE_COPY: Record<
  Language,
  {
    title: string;
    refresh: string;
    refreshing: string;
    refreshTitle: string;
    saveLabel: string;
    discardLabel: string;
    unsavedLabel: string;
    createBtn: string;
    createTitle: string;
    formExpired: string;
    updated: string;
    created: string;
    permissionsSaved: string;
    savedRefreshFailed: string;
    deleted: (name: string) => string;
    deleteTitle: string;
    deleteConfirmBtn: string;
    deleteDesc: (name: string) => string;
    discardTitle: string;
    discardConfirmBtn: string;
    discardDesc: string;
    emptyTitle: string;
    emptyDesc: string;
  }
> = {
  zh: {
    title: '角色权限',
    refresh: '刷新',
    refreshing: '刷新中…',
    refreshTitle: '刷新角色数据',
    saveLabel: '保存配置',
    discardLabel: '放弃修改',
    unsavedLabel: '有未保存的修改',
    createBtn: '新建角色',
    createTitle: '新建角色',
    formExpired: '表单状态已失效，请重新打开。',
    updated: '角色信息已更新。',
    created: '角色已创建，可在右侧配置权限。',
    permissionsSaved: '角色权限已保存。',
    savedRefreshFailed: '角色已保存，但列表刷新失败，请点击刷新重试。',
    deleted: (name) => `角色「${name}」已删除。`,
    deleteTitle: '删除角色',
    deleteConfirmBtn: '删除角色',
    deleteDesc: (name) => `删除「${name}」后，已绑定该角色的成员将失去对应权限。此操作不可撤销。`,
    discardTitle: '放弃未保存的权限修改？',
    discardConfirmBtn: '放弃并继续',
    discardDesc: '当前角色的权限配置有未保存修改，继续操作将丢失这些更改。',
    emptyTitle: '暂无角色',
    emptyDesc: '创建角色后即可在右侧配置操作权限。',
  },
  en: {
    title: 'Roles & Permissions',
    refresh: 'Refresh',
    refreshing: 'Refreshing…',
    refreshTitle: 'Refresh role data',
    saveLabel: 'Save changes',
    discardLabel: 'Discard',
    unsavedLabel: 'Unsaved changes',
    createBtn: 'New Role',
    createTitle: 'New Role',
    formExpired: 'Form state expired. Reopen the dialog.',
    updated: 'Role updated.',
    created: 'Role created. Configure its permissions on the right.',
    permissionsSaved: 'Permissions saved.',
    savedRefreshFailed: 'Role saved, but refresh failed. Try refreshing manually.',
    deleted: (name) => `Deleted role "${name}".`,
    deleteTitle: 'Delete Role',
    deleteConfirmBtn: 'Delete Role',
    deleteDesc: (name) => `Permanently delete role "${name}"? Assigned members must be reassigned first.`,
    discardTitle: 'Discard unsaved changes?',
    discardConfirmBtn: 'Discard',
    discardDesc: 'You have unsaved permission changes for this role. Continuing will discard them.',
    emptyTitle: 'No roles yet',
    emptyDesc: 'Create a role to configure its permissions.',
  },
};

export function RoleManagementPane() {
  const { language } = useTheme();
  const copy = ROLE_PAGE_COPY[language];
  const { data, loading, error, refresh } = useRoleAdminData();
  const { can, refresh: refreshComposition } = useComposition();
  // 写入口按操作级点显隐（C1 前端只装配，判定在服务端）：保存权限矩阵 / 编辑信息 = role.edit、
  // 新建 = role.create、删除 = role.delete（PERMISSION-ACTIONS.md §4）；仅 role.view 为只读浏览。
  const canEditRole = can('role.edit');
  const canCreateRole = can('role.create');
  const canDeleteRole = can('role.delete');
  // 成员目录读口径（WHTEST-730 / WHTEST-1204）：user.view 或任一治理写动作，与 routes.ts 侧栏菜单、
  // 服务端 _USERS_READ_POINTS 同一口径；只读角色 / 只读组织点不再跨页看成员。
  const canViewMembers = can('user.view') || GOVERNANCE_WRITE_POINTS.some((p) => can(p));

  const [selectedRoleId, setSelectedRoleId] = useState<string | null>(null);
  const [panelDirty, setPanelDirty] = useState(false);
  /** 详情面板把「保存配置 / 放弃修改」注册到这里，页头按钮直接触发，不再单独占一条底部操作栏。 */
  const panelActionsRef = useRef<{ save: () => void; discard: () => void } | null>(null);
  const [pendingDiscardAction, setPendingDiscardAction] = useState<(() => void) | null>(null);
  const [form, setForm] = useState<{ mode: 'create' | 'edit'; role?: RoleRecord } | null>(null);
  const [deleting, setDeleting] = useState<RoleRecord | null>(null);
  const { items: toasts, push: pushToast, dismiss: dismissToast } = useToasts();

  const showNotice = useCallback(
    (tone: NoticeState['tone'], text: string) => {
      pushToast(text, tone === 'error' ? 'danger' : tone);
    },
    [pushToast],
  );

  useEffect(() => {
    if (error && data) showNotice('error', describeRoleError(error, language));
  }, [error, data, language, showNotice]);

  useEffect(() => {
    const roles = data?.roles ?? [];
    if (roles.length === 0) {
      if (selectedRoleId !== null) setSelectedRoleId(null);
      return;
    }
    if (!selectedRoleId || !roles.some((role) => role.id === selectedRoleId)) {
      setSelectedRoleId(roles[0].id);
    }
  }, [data?.roles, selectedRoleId]);

  const selectedRole = useMemo(() => {
    const roles = data?.roles ?? [];
    return roles.find((role) => role.id === selectedRoleId) ?? roles[0] ?? null;
  }, [data?.roles, selectedRoleId]);

  const guardDirty = useCallback(
    (action: () => void) => {
      if (!panelDirty) {
        action();
        return;
      }
      setPendingDiscardAction(() => action);
    },
    [panelDirty],
  );

  const selectRole = useCallback(
    (roleId: string) => {
      if (roleId === selectedRoleId) return;
      guardDirty(() => setSelectedRoleId(roleId));
    },
    [selectedRoleId, guardDirty],
  );

  const openCreate = () => {
    guardDirty(() => setForm({ mode: 'create' }));
  };

  const openEditInfo = (role: RoleRecord) => {
    guardDirty(() => setForm({ mode: 'edit', role }));
  };

  const viewMembers = (roleId: string) => {
    guardDirty(() => navigate(`/settings/users?role=${encodeURIComponent(roleId)}`));
  };

  const refreshData = () => {
    guardDirty(() => {
      void refresh(true);
    });
  };

  const submitMetaForm = async (values: RoleMetaSubmit) => {
    if (!form || !data) throw new Error(copy.formExpired);
    if (form.mode === 'edit' && form.role) {
      await updateRole(form.role.id, { name: values.name });
      const ok = await refresh(true);
      void refreshComposition();
      setForm(null);
      showNotice(ok ? 'success' : 'info', ok ? copy.updated : copy.savedRefreshFailed);
      return;
    }

    const defaultPermissions = data.permissions.some((row) => row.point === 'project.view')
      ? ['project.view']
      : data.permissions.slice(0, 1).map((row) => row.point);
    const created = await createRole({
      name: values.name,
      code: values.code,
      dataScope: '本项目',
      approvalScope: [],
      permissions: defaultPermissions,
      moduleTags: deriveModuleTags(defaultPermissions, data.permissions),
    });
    setSelectedRoleId(created.id);
    const ok = await refresh(true);
    void refreshComposition();
    setForm(null);
    showNotice(ok ? 'success' : 'info', ok ? copy.created : copy.savedRefreshFailed);
  };

  const savePermissions = async (roleId: string, patch: RoleUpdatePayload) => {
    await updateRole(roleId, patch);
    const ok = await refresh(true);
    void refreshComposition();
    showNotice(ok ? 'success' : 'info', ok ? copy.permissionsSaved : copy.savedRefreshFailed);
  };

  const confirmDelete = async () => {
    if (!deleting) return;
    const target = deleting;
    await deleteRole(target.id);
    setPanelDirty(false);
    const ok = await refresh(true);
    void refreshComposition();
    setDeleting(null);
    if (ok) showNotice('success', copy.deleted(builtinRoleName(target.id, target.name, language)));
  };

  if (!data) {
    return (
      <div className="page page--fixed role-admin" data-page="settings-roles">
        <header className="page-head">
          <h1 className="page-title">{copy.title}</h1>
        </header>
        {loading ? (
          <TableSkeleton rows={7} />
        ) : (
          <PaneErrorState
            message={describeRoleError(error, language)}
            onRetry={() => void refresh()}
          />
        )}
      </div>
    );
  }

  return (
    <div className="page page--fixed role-admin" data-page="settings-roles">
      <header className="page-head">
        <h1 className="page-title">{copy.title}</h1>
        <div className="page-actions">
          {panelDirty ? <span className="role-dirty-hint">{copy.unsavedLabel}</span> : null}
          <Button
            htmlType="button"
            onClick={refreshData}
            disabled={loading}
            title={copy.refreshTitle}
          >
            <RefreshCcw size={15} /> {loading ? copy.refreshing : copy.refresh}
          </Button>
          {panelDirty && canEditRole ? (
            <Button
              htmlType="button"
              onClick={() => panelActionsRef.current?.discard()}>
              <Undo2 size={15} /> {copy.discardLabel}
            </Button>
          ) : null}
          {canEditRole ? (
            <Button
              htmlType="button"
              onClick={() => panelActionsRef.current?.save()}
              disabled={!panelDirty || !selectedRole}
             type="primary">
              <Save size={15} /> {copy.saveLabel}
            </Button>
          ) : null}
        </div>
      </header>

      <div className="role-workspace">
        <RoleListPanel
          roles={data.roles}
          selectedRoleId={selectedRole?.id ?? null}
          onSelect={selectRole}
          onCreate={openCreate}
          canCreate={canCreateRole}
          createLabel={copy.createBtn}
          createTitle={copy.createTitle}
        />

        {selectedRole ? (
          <RolePermissionPanel
            key={selectedRole.id}
            role={selectedRole}
            permissionRows={data.permissions}
            canEdit={canEditRole}
            canDelete={canDeleteRole}
            canViewMembers={canViewMembers}
            onDirtyChange={setPanelDirty}
            actionsRef={panelActionsRef}
            onSave={savePermissions}
            onEditInfo={openEditInfo}
            onViewMembers={viewMembers}
            onDelete={setDeleting}
          />
        ) : (
          <section className="panel role-detail">
            <EmptyData variant="plain" title={copy.emptyTitle} description={copy.emptyDesc} />
          </section>
        )}
      </div>

      <Slot id="settings.section" contextData={{ scope: 'roles' }} />

      {form ? (
        <RoleFormDialog
          key={form.mode === 'edit' ? (form.role?.id ?? 'edit') : 'create'}
          mode={form.mode}
          role={form.role}
          onClose={() => setForm(null)}
          onSubmit={submitMetaForm}
        />
      ) : null}

      {deleting ? (
        <ConfirmDialog
          title={copy.deleteTitle}
          description={copy.deleteDesc(builtinRoleName(deleting.id, deleting.name, language))}
          confirmLabel={copy.deleteConfirmBtn}
          onCancel={() => setDeleting(null)}
          onConfirm={confirmDelete}
        />
      ) : null}

      {pendingDiscardAction ? (
        <ConfirmDialog
          title={copy.discardTitle}
          description={copy.discardDesc}
          confirmLabel={copy.discardConfirmBtn}
          onCancel={() => setPendingDiscardAction(null)}
          onConfirm={async () => {
            const action = pendingDiscardAction;
            setPendingDiscardAction(null);
            setPanelDirty(false);
            action();
          }}
        />
      ) : null}

      <ToastHost items={toasts} onDismiss={dismissToast} />
    </div>
  );
}
