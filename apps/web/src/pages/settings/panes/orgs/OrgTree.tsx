import React, { useMemo, useState } from "react";
import { useTheme, type Language } from "../../../../host";
import { AlertIcon, PlusIcon, RefreshIcon } from "./OrgIcons";
import type { Organization } from "./orgApi";
import { buildOrgTree, orgStatusModifier, type OrgBranch } from "./orgUtils";
import { builtinDisplayName, builtinOrgDescription, builtinOrgName } from "./builtinIdentityLabels";
import { Button, Tag, type TableProps } from "antd";
import { AppTable as Table, numberSorter, textSorter } from "../../../../components/table";
import { CaretDownFilled, CaretRightFilled } from "@ant-design/icons";
import { EmptyData } from "../../../../components/empty";

interface OrgActionItem {
  key: string;
  label: string;
  danger?: boolean;
  disabled?: boolean;
  title?: string;
  onClick: () => void;
}

const ORG_TREE_COPY: Record<
  Language,
  {
    panelTitle: string;
    loadFailed: string;
    retry: string;
    emptyFiltered: string;
    emptyAll: string;
    emptyFilteredDesc: string;
    emptyAllDesc: string;
    clearFilters: string;
    createBtn: string;
    colOrg: string;
    colCode: string;
    colLeader: string;
    colMembers: string;
    colStatus: string;
    colActions: string;
    expandAria: string;
    collapseAria: string;
    rootTag: string;
    statusActive: string;
    statusDisabled: string;
    editBtn: string;
    enableBtn: string;
    disableBtn: string;
    deleteBtn: string;
    rootDisableTitle: string;
    rootDeleteTitle: string;
  }
> = {
  zh: {
    panelTitle: "组织树",
    loadFailed: "组织列表加载失败",
    retry: "重试",
    emptyFiltered: "没有匹配的组织",
    emptyAll: "还没有组织",
    emptyFilteredDesc: "调整搜索关键词或状态筛选后再试。",
    emptyAllDesc: "新建组织，用于划分成员归属与协作范围。",
    clearFilters: "清除筛选",
    createBtn: "新建组织",
    colOrg: "组织",
    colCode: "编码",
    colLeader: "负责人",
    colMembers: "成员",
    colStatus: "状态",
    colActions: "操作",
    expandAria: "展开子组织",
    collapseAria: "收起子组织",
    rootTag: "根组织",
    statusActive: "启用",
    statusDisabled: "停用",
    editBtn: "编辑",
    enableBtn: "启用",
    disableBtn: "停用",
    deleteBtn: "删除",
    rootDisableTitle: "根组织不可停用",
    rootDeleteTitle: "根组织不可删除",
  },
  en: {
    panelTitle: "Organizations",
    loadFailed: "Failed to load organizations",
    retry: "Retry",
    emptyFiltered: "No matching organizations",
    emptyAll: "No organizations yet",
    emptyFilteredDesc: "Adjust your search keyword or status filter.",
    emptyAllDesc: "Create an organization to group members and scope.",
    clearFilters: "Clear filters",
    createBtn: "New Organization",
    colOrg: "Organization",
    colCode: "Code",
    colLeader: "Leader",
    colMembers: "Members",
    colStatus: "Status",
    colActions: "Actions",
    expandAria: "Expand children",
    collapseAria: "Collapse children",
    rootTag: "Root",
    statusActive: "Active",
    statusDisabled: "Disabled",
    editBtn: "Edit",
    enableBtn: "Enable",
    disableBtn: "Disable",
    deleteBtn: "Delete",
    rootDisableTitle: "Root organization cannot be disabled",
    rootDeleteTitle: "Root organization cannot be deleted",
  },
};

export interface OrgTreeProps {
  organizations: Organization[];
  loading: boolean;
  error: string | null;
  hasFilters: boolean;
  /** 空态「新建组织」按 org.create 显隐。 */
  canCreate?: boolean;
  /** 行内「编辑」与启停按 org.edit 显隐。 */
  canEdit?: boolean;
  selectedId: string | null;
  onSelect: (org: Organization) => void;
  onEdit: (org: Organization) => void;
  onToggleStatus: (org: Organization) => void;
  onDelete?: (org: Organization) => void;
  onRetry: () => void;
  onClearFilters: () => void;
  onCreate: () => void;
}

/** antd Table 的树形数据行：叶子行不带 children，交给 Table 渲染内置展开结构。 */
interface OrgTableRow {
  org: Organization;
  children?: OrgTableRow[];
}

function toTableRows(branches: OrgBranch[]): OrgTableRow[] {
  return branches.map((branch) => ({
    org: branch.org,
    children: branch.children.length ? toTableRows(branch.children) : undefined,
  }));
}

function collectAllOrgKeys(branches: OrgBranch[], keys: React.Key[] = []): React.Key[] {
  for (const branch of branches) {
    keys.push(branch.org.id);
    collectAllOrgKeys(branch.children, keys);
  }
  return keys;
}

function TreeSkeleton() {
  return (
    <div className="org-skeleton" aria-hidden="true">
      {[0, 1, 2, 3, 4].map((index) => (
        <div className="org-skeleton-row" key={index}>
          <span
            className="skeleton"
            style={{ width: `${46 - index * 5}%`, height: 12 }}
          />
          <span className="skeleton" style={{ width: 66, height: 10 }} />
          <span className="skeleton" style={{ width: 44, height: 10 }} />
        </div>
      ))}
    </div>
  );
}

/** 组织树面板：加载骨架 / 错误重试 / 空态 / 树形表格（可折叠、可选中）。 */
export function OrgTree({
  organizations,
  loading,
  error,
  hasFilters,
  canCreate = true,
  canEdit = true,
  selectedId,
  onSelect,
  onEdit,
  onToggleStatus,
  onDelete,
  onRetry,
  onClearFilters,
  onCreate,
}: OrgTreeProps) {
  const { language } = useTheme();
  const copy = ORG_TREE_COPY[language];
  // 操作列：行内「删除」由调用方按 org.delete 决定是否传入，其余按钮按 org.edit。
  const hasActions = canEdit || Boolean(onDelete);
  // 未手动展开 / 收起前默认全部展开；手动操作后按用户选择的 keys 受控展开。
  const [expandedKeys, setExpandedKeys] = useState<React.Key[] | null>(null);
  const branches = useMemo(() => buildOrgTree(organizations), [organizations]);
  const allKeys = useMemo(() => collectAllOrgKeys(branches), [branches]);
  const tableRows = useMemo(() => toTableRows(branches), [branches]);
  const effectiveExpandedKeys = expandedKeys ?? allKeys;

  const columns: TableProps<OrgTableRow>["columns"] = [
    {
      title: copy.colOrg,
      key: "org",
      sorter: textSorter<OrgTableRow>((row) => builtinOrgName(row.org.name, language)),
      render: (_, row) => (
        <div className="cell-main">
          <span className="cell-text">
            <span className="cell-title">
              {builtinOrgName(row.org.name, language)}
              {row.org.isRoot ? (
                <Tag color="default" className="status no-circle">{copy.rootTag}</Tag>
              ) : null}
            </span>
            {row.org.description ? (
              <span className="cell-sub">{builtinOrgDescription(row.org.description, language)}</span>
            ) : null}
          </span>
        </div>
      ),
    },
    {
      title: copy.colCode,
      key: "code",
      sorter: textSorter<OrgTableRow>((row) => row.org.code),
      width: 140,
      render: (_, row) => row.org.code,
    },
    {
      title: copy.colLeader,
      key: "leader",
      sorter: textSorter<OrgTableRow>((row) => row.org.leader),
      width: 100,
      render: (_, row) => (row.org.leader ? builtinDisplayName(row.org.leader, language) : "—"),
    },
    {
      title: copy.colMembers,
      key: "memberCount",
      sorter: numberSorter<OrgTableRow>((row) => row.org.memberCount),
      className: "num",
      width: 100,
      render: (_, row) => row.org.memberCount,
    },
    {
      title: copy.colStatus,
      key: "status",
      sorter: textSorter<OrgTableRow>((row) => row.org.status),
      width: 100,
      render: (_, row) => (
        <Tag
          className={`status ${orgStatusModifier(row.org.status)}`}
          color={row.org.status === "停用" ? "default" : "success"}
        >
          {row.org.status === "停用" ? copy.statusDisabled : copy.statusActive}
        </Tag>
      ),
    },
    ...(hasActions
      ? [
          {
            title: copy.colActions,
            key: "actions",
            align: "center" as const,
            className: "actions",
            width: 240,
            render: (_: unknown, row: OrgTableRow) => {
              // 行内「编辑」与启停随 org.edit；「删除」随调用方是否传入 onDelete（org.delete）。
              const actionItems: OrgActionItem[] = [];
              if (canEdit) {
                actionItems.push(
                  {
                    key: "edit",
                    label: copy.editBtn,
                    onClick: () => onEdit(row.org),
                  },
                  {
                    key: "toggle-status",
                    label:
                      row.org.status === "停用"
                        ? copy.enableBtn
                        : copy.disableBtn,
                    disabled: row.org.isRoot,
                    title: row.org.isRoot ? copy.rootDisableTitle : undefined,
                    onClick: () => onToggleStatus(row.org),
                  },
                );
              }
              if (onDelete) {
                actionItems.push({
                  key: "delete",
                  label: copy.deleteBtn,
                  danger: true,
                  disabled: row.org.isRoot,
                  title: row.org.isRoot ? copy.rootDeleteTitle : undefined,
                  onClick: () => onDelete(row.org),
                });
              }
              // 全部动作行内平铺展示，每个按钮仍只随自己的操作级点出现。
              return (
                <div className="inline-row-actions org-row-actions">
                  {actionItems.map((item) => (
                    <Button
                      key={item.key}
                      htmlType="button"
                      danger={item.danger === true}
                      disabled={item.disabled === true}
                      title={item.title}
                      onClick={(event) => {
                        event.stopPropagation();
                        item.onClick();
                      }}
                      variant="text"
                      color={item.danger ? "danger" : "default"}
                    >
                      {item.label}
                    </Button>
                  ))}
                </div>
              );
            },
          },
        ]
      : []),
  ];

  let body: React.ReactNode;
  if (loading) {
    body = <TreeSkeleton />;
  } else if (error) {
    body = (
      <div className="empty">
        <div className="empty-icon" aria-hidden="true">
          <AlertIcon />
        </div>
        <div className="empty-title">{copy.loadFailed}</div>
        <div className="empty-desc">{error}</div>
        <Button
          className="btn btn-sm"
          htmlType="button"
          onClick={onRetry}
          size="small"
        >
          <RefreshIcon />
          {copy.retry}
        </Button>
      </div>
    );
  } else if (organizations.length === 0) {
    body = (
      <EmptyData
        variant="plain"
        title={hasFilters ? copy.emptyFiltered : copy.emptyAll}
        description={hasFilters ? copy.emptyFilteredDesc : copy.emptyAllDesc}
      >
        {hasFilters ? (
          <Button
            className="btn btn-sm"
            htmlType="button"
            onClick={onClearFilters}
            size="small"
          >
            {copy.clearFilters}
          </Button>
        ) : canCreate ? (
          <Button
            className="btn btn-sm btn-primary"
            htmlType="button"
            onClick={onCreate}
            type="primary"
            size="small"
          >
            <PlusIcon />
            {copy.createBtn}
          </Button>
        ) : null}
      </EmptyData>
    );
  } else {
    body = (
      <div className="table-wrap page-panel">
        <Table<OrgTableRow>
          className="table table--compact table--auto org-table"
          rowKey={(row) => row.org.id}
          columns={columns}
          dataSource={tableRows}
          pagination={false}
          tableLayout="fixed"
          scroll={{ x: 780, y: "100%" }}
          expandable={{
            childrenColumnName: "children",
            expandedRowKeys: effectiveExpandedKeys,
            onExpandedRowsChange: (keys) => setExpandedKeys([...keys]),
            // 展开图标用实心箭头，替换 antd 默认的 + / -。
            expandIcon: ({
              expanded,
              expandable,
              onExpand,
              record,
            }) =>
              expandable ? (
                <Button
                  className="org-expand"
                  htmlType="button"
                  aria-label={expanded ? copy.collapseAria : copy.expandAria}
                  aria-expanded={expanded}
                  icon={
                    expanded ? <CaretDownFilled /> : <CaretRightFilled />
                  }
                  onClick={(event) => {
                    event.stopPropagation();
                    onExpand(record, event);
                  }}
                  variant="text"
                  color="default"
                  size="small"
                />
              ) : (
                // 叶子行保留与展开图标等宽的占位，保证同级标题对齐。
                <span
                  aria-hidden="true"
                  className="org-expand org-expand-spacer"
                />
              ),
          }}
          rowClassName={(row) =>
            row.org.id === selectedId ? "org-row is-selected" : "org-row"
          }
          onRow={(row) => ({
            tabIndex: 0,
            "aria-current": row.org.id === selectedId ? "true" : undefined,
            onClick: () => onSelect(row.org),
            onKeyDown: (event) => {
              // 焦点在行内的按钮（展开 / 操作）上时交给按钮自己，不让行的选中处理吞掉它的 Enter / 空格。
              if (event.target !== event.currentTarget) return;
              if (event.key === "Enter" || event.key === " ") {
                event.preventDefault();
                onSelect(row.org);
              }
            },
          })}
        />
      </div>
    );
  }

  return (
    <section className="page-panel" aria-busy={loading}>
      <div className="panel-header">
        <span className="panel-title">
          {copy.panelTitle}
          {organizations.length > 0 ? (
            <span className="panel-badge">{organizations.length}</span>
          ) : null}
        </span>
      </div>
      {body}
    </section>
  );
}
