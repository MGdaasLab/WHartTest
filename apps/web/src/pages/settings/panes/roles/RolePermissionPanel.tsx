import { useEffect, useMemo, useState, type MutableRefObject } from 'react';
import { useTheme, type Language } from '../../../../host';
import { describeRoleError } from './roleApi';
import { RolePermissionTree } from './RolePermissionTree';
import { buildPermissionTree, checkState, setPoints, togglePoint } from './permissionTree';
import { builtinRoleName } from '../orgs/builtinIdentityLabels';
import type { PermissionRow, RoleRecord, RoleUpdatePayload } from './types';
import { isLockedRole, permissionSavePayload } from './types';
import { Button, Tag } from 'antd';

const PERM_PANEL_COPY: Record<
  Language,
  {
    lockedTag: string;
    membersBtn: (count: number) => string;
    editInfoBtn: string;
    deleteBtn: string;
    deleteTitle: string;
    builtinImmutableTitle: string;
    permissionRequired: string;
  }
> = {
  zh: {
    lockedTag: '全量权限',
    membersBtn: (count) => `成员 (${count})`,
    editInfoBtn: '编辑信息',
    deleteBtn: '删除',
    deleteTitle: '删除角色',
    builtinImmutableTitle: '系统管理员角色不可删除',
    permissionRequired: '至少选择一项权限。',
  },
  en: {
    lockedTag: 'Full Access',
    membersBtn: (count) => `Members (${count})`,
    editInfoBtn: 'Edit Info',
    deleteBtn: 'Delete',
    deleteTitle: 'Delete role',
    builtinImmutableTitle: 'System administrator role cannot be deleted',
    permissionRequired: 'Select at least one permission.',
  },
};

function sameSet(a: string[], b: string[]): boolean {
  if (a.length !== b.length) return false;
  const sa = [...a].sort();
  const sb = [...b].sort();
  return sa.every((item, idx) => item === sb[idx]);
}

export interface RolePermissionPanelProps {
  role: RoleRecord;
  permissionRows: PermissionRow[];
  /** 持有 role.edit：可勾选并保存权限矩阵、编辑信息（同一管理点，PERMISSION-ACTIONS.md §4）。 */
  canEdit: boolean;
  /** 持有 role.delete：显示删除入口。 */
  canDelete: boolean;
  /** 能否读成员目录（WHTEST-730 只读点按模块收窄）：无权时隐藏跨页「成员」入口，避免跳进 403。 */
  canViewMembers: boolean;
  onDirtyChange: (dirty: boolean) => void;
  onSave: (roleId: string, patch: RoleUpdatePayload) => Promise<void>;
  onEditInfo: (role: RoleRecord) => void;
  onViewMembers: (roleId: string) => void;
  onDelete: (role: RoleRecord) => void;
  /** 把「保存配置 / 放弃修改」暴露给页头按钮，避免再加一条底部操作栏。 */
  actionsRef?: MutableRefObject<{ save: () => void; discard: () => void } | null>;
}

export function RolePermissionPanel({
  role,
  permissionRows,
  canEdit,
  canDelete,
  canViewMembers,
  onDirtyChange,
  onSave,
  onEditInfo,
  onViewMembers,
  onDelete,
  actionsRef,
}: RolePermissionPanelProps) {
  const { language } = useTheme();
  const copy = PERM_PANEL_COPY[language];
  const locked = isLockedRole(role);
  const isProtected = role.id === 'admin' || role.roleType === '内置';
  const roleLabel = builtinRoleName(role.id, role.name, language);

  /** 权限树只收操作级点（menu → resource → actions）；过渡别名与未归入菜单的点不在树上。 */
  const tree = useMemo(() => buildPermissionTree(permissionRows), [permissionRows]);
  const rolePermsKey = useMemo(() => [...role.permissions].sort().join('|'), [role.permissions]);

  const [permissions, setPermissions] = useState<string[]>(role.permissions);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    setPermissions(role.permissions);
    setError(null);
  }, [role.id, rolePermsKey, role.permissions]);

  const selected = useMemo(() => new Set(permissions), [permissions]);
  const isDirty = !locked && !sameSet(permissions, role.permissions);

  useEffect(() => {
    onDirtyChange(isDirty);
  }, [isDirty, onDirtyChange]);

  useEffect(() => () => onDirtyChange(false), [onDirtyChange]);

  const editable = canEdit && !locked && !saving;

  const handleTogglePoint = (point: string) => {
    if (!editable) return;
    setError(null);
    setPermissions((prev) => togglePoint(prev, point));
  };

  /** 三态节点：这组点已全选则清空，否则全选；不在树上的已持有点不受影响。 */
  const handleTogglePoints = (points: readonly string[]) => {
    if (!editable) return;
    setError(null);
    setPermissions((prev) => setPoints(prev, points, !checkState(new Set(prev), points).checked));
  };

  const discard = () => {
    if (saving) return;
    setPermissions(role.permissions);
    setError(null);
  };

  const save = async () => {
    if (!canEdit || saving || !isDirty) return;
    if (!locked && permissions.length === 0) {
      setError(copy.permissionRequired);
      return;
    }
    setError(null);
    setSaving(true);
    try {
      await onSave(role.id, permissionSavePayload(permissions, role, permissionRows));
    } catch (err) {
      setError(describeRoleError(err, language));
    } finally {
      setSaving(false);
    }
  };

  useEffect(() => {
    if (!actionsRef) return;
    actionsRef.current = { save: () => void save(), discard };
    return () => {
      actionsRef.current = null;
    };
  }, [actionsRef, discard, save]);

  return (
    <section className="panel role-detail" aria-label={roleLabel}>
      <div className="panel-header role-detail-head">
        <div className="toolbar-group">
          <h2 className="panel-title">{roleLabel}</h2>
          <span className="mono-sm role-detail-code">{role.code}</span>
          {locked ? <Tag color="processing" className="status status--accent">{copy.lockedTag}</Tag> : null}
        </div>
        <div className="role-detail-actions">
          {canViewMembers ? (
            <Button
              htmlType="button"
              className="btn btn-ghost"
              onClick={() => onViewMembers(role.id)}
              type="text"
            >
              {copy.membersBtn(role.memberCount)}
            </Button>
          ) : null}
          {/* 编辑信息随 role.edit、删除随 role.delete：各按自己的操作级点出现。 */}
          {canEdit ? (
            <Button
              htmlType="button"
              className="btn btn-ghost"
              onClick={() => onEditInfo(role)}
              disabled={saving}
              type="text"
            >
              {copy.editInfoBtn}
            </Button>
          ) : null}
          {canDelete ? (
            <Button
              htmlType="button"
              className="btn btn-ghost role-danger-action"
              onClick={() => onDelete(role)}
              disabled={isProtected || saving}
              title={isProtected ? copy.builtinImmutableTitle : copy.deleteTitle}
              type="text"
            >
              {copy.deleteBtn}
            </Button>
          ) : null}
        </div>
      </div>

      <div className="panel-body role-detail-body">
        {error ? (
          <div className="role-form-error" role="alert">
            {error}
          </div>
        ) : null}

        <RolePermissionTree
          tree={tree}
          selected={selected}
          locked={locked}
          disabled={!editable}
          onTogglePoint={handleTogglePoint}
          onTogglePoints={handleTogglePoints}
        />
      </div>
    </section>
  );
}
