import { useMemo, useState } from "react";
import { useTheme, type Language } from "../../../../host";
import type { RoleRecord } from "./types";
import { roleInitial } from "./types";
import { builtinRoleName } from "../orgs/builtinIdentityLabels";
import { Button, Input } from "antd";
import { EmptyData } from "../../../../components/empty";
import { Search, ShieldPlus } from "lucide-react";

const ROLE_LIST_COPY: Record<
  Language,
  {
    searchPlaceholder: string;
    searchAria: string;
    listAria: string;
    emptyAllTitle: string;
    emptyFilteredTitle: string;
    emptyAllDesc: string;
    emptyFilteredDesc: string;
    memberCountTitle: (count: number) => string;
  }
> = {
  zh: {
    searchPlaceholder: "搜索角色名称或编码",
    searchAria: "搜索角色",
    listAria: "角色列表",
    emptyAllTitle: "暂无角色",
    emptyFilteredTitle: "没有匹配的角色",
    emptyAllDesc: "点击上方「新建角色」开始配置权限。",
    emptyFilteredDesc: "调整搜索关键词后重试。",
    memberCountTitle: (count) => `${count} 位成员`,
  },
  en: {
    searchPlaceholder: "Search name or code",
    searchAria: "Search roles",
    listAria: "Role list",
    emptyAllTitle: "No roles yet",
    emptyFilteredTitle: "No matching roles",
    emptyAllDesc: "Create a role to configure permissions.",
    emptyFilteredDesc: "Try adjusting your search keyword.",
    memberCountTitle: (count) => `${count} member(s)`,
  },
};

export interface RoleListPanelProps {
  roles: RoleRecord[];
  selectedRoleId: string | null;
  onSelect: (roleId: string) => void;
  /** 新建角色入口就放在搜索框下方，避免用户跑到页头去找。 */
  onCreate?: () => void;
  canCreate?: boolean;
  createLabel?: string;
  createTitle?: string;
}

export function RoleListPanel({
  roles,
  selectedRoleId,
  onSelect,
  onCreate,
  canCreate = false,
  createLabel,
  createTitle,
}: RoleListPanelProps) {
  const { language } = useTheme();
  const copy = ROLE_LIST_COPY[language];
  const [keyword, setKeyword] = useState("");

  const filtered = useMemo(() => {
    const kw = keyword.trim().toLowerCase();
    // 搜索同时匹配存储名与按语言映射后的显示名：英文界面输 "platform" 也能命中内置角色。
    return roles.filter((role) => {
      if (!kw) return true;
      const label = builtinRoleName(role.id, role.name, language);
      return (
        role.name.toLowerCase().includes(kw) ||
        label.toLowerCase().includes(kw) ||
        role.code.toLowerCase().includes(kw)
      );
    });
  }, [roles, keyword, language]);

  return (
    <aside className="panel role-sidebar" aria-label={copy.listAria}>
      <div className="role-sidebar-search">
        <Input
          className="input"
          type="search"
          prefix={<Search size={15} style={{ color: "var(--text-ph)" }} />}
          value={keyword}
          onChange={(ev) => setKeyword(ev.target.value)}
          placeholder={copy.searchPlaceholder}
          aria-label={copy.searchAria}
        />
        {canCreate && onCreate ? (
          <Button
            htmlType="button"
            className=" btn-primary role-create-btn"
            onClick={onCreate}
            title={createTitle}
            type="primary"
          >
            <ShieldPlus size={15} /> {createLabel}
          </Button>
        ) : null}
      </div>

      {filtered.length === 0 ? (
        <EmptyData
          variant="plain"
          title={
            roles.length === 0 ? copy.emptyAllTitle : copy.emptyFilteredTitle
          }
          description={
            roles.length === 0 ? copy.emptyAllDesc : copy.emptyFilteredDesc
          }
        />
      ) : (
        <div
          className="role-sidebar-list"
          role="listbox"
          aria-label={copy.listAria}
        >
          {filtered.map((role) => {
            const isSelected = role.id === selectedRoleId;
            const isProtected = role.id === "admin" || role.roleType === "内置";
            const displayLabel = builtinRoleName(role.id, role.name, language);
            return (
              // 角色条目保持可聚焦、可回车的按钮：键盘选角色与鼠标同一条 onSelect。
              <div
                key={role.id}
                role="option"
                aria-selected={isSelected}
                className={`role-item${isSelected ? " is-selected" : ""}`}
                tabIndex={0}
                onClick={() => onSelect(role.id)}
                onKeyDown={(event) => {
                  if (event.key === "Enter" || event.key === " ") {
                    event.preventDefault();
                    onSelect(role.id);
                  }
                }}
              >
                <span
                  className={`role-avatar${isProtected ? " role-avatar--builtin" : ""}`}
                  aria-hidden="true"
                >
                  {roleInitial(displayLabel)}
                </span>
                <span className="cell-text role-item-meta">
                  <strong>{displayLabel}</strong>
                  <span>{role.code}</span>
                </span>
                <span
                  className="role-item-count"
                  title={copy.memberCountTitle(role.memberCount)}
                >
                  {role.memberCount}
                </span>
              </div>
            );
          })}
        </div>
      )}
    </aside>
  );
}
