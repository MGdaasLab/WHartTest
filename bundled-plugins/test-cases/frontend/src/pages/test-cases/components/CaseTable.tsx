import React, { useMemo } from "react";
import {
  Button,
  Dropdown,
  Tag,
  Badge,
  type MenuProps,
  type TableProps,
} from "antd";
import { AppPagination, AppTable, EmptyData } from "../../../components";
import {
  sortDirFromTableOrder,
  tableSortOrder,
  type TableSortDir,
} from "../../../components/table";
import type { ColumnsType } from "antd/es/table";
import {
  EditOutlined,
  AuditOutlined,
  DeleteOutlined,
  EllipsisOutlined,
} from "@ant-design/icons";
import type { TestCase, Language, CaseSortKey } from "../../../types";
import type { Copy } from "../../../i18n";

type MenuAction = Extract<
  NonNullable<MenuProps["items"]>[number],
  { type?: "item" }
>;

const SORT_DIRECTIONS: Array<"ascend" | "descend"> = ["ascend", "descend"];

// AntDesign.md §4.1：3 个及以下动作平铺为纯文字钮；复用菜单项配置，保证危险 / 禁用 / 回调同源。
const renderInlineMenuAction = (
  item: NonNullable<MenuProps["items"]>[number],
) => {
  if (!item || !("onClick" in item) || !("key" in item)) return null;
  const action = item as MenuAction;
  return (
    <Button
      key={String(action.key)}
      title={action.title}
      disabled={action.disabled}
      variant="text"
      color={action.danger ? "danger" : "default"}
      onClick={(event) => {
        event.stopPropagation();
        action.onClick?.({ key: action.key, domEvent: event } as Parameters<
          NonNullable<MenuAction["onClick"]>
        >[0]);
      }}
    >
      {action.label}
    </Button>
  );
};

interface Props {
  items: TestCase[];
  loading: boolean;
  total: number;
  page: number;
  pageSize: number;
  lang: Language;
  t: Copy;
  selectedIds: Set<string>;
  canWrite: boolean;
  showVersion: boolean;
  versionNames?: Record<string, string>;
  sortBy: CaseSortKey;
  sortDir: TableSortDir;
  onSortChange: (sortBy: CaseSortKey, sortDir: TableSortDir) => void;
  onToggleSelect: (id: string) => void;
  onSelectAll: (checked: boolean) => void;
  onEdit: (item: TestCase) => void;
  onReview: (item: TestCase) => void;
  onDelete: (item: TestCase) => void;
  onPageChange: (page: number) => void;
  onPageSizeChange: (pageSize: number) => void;
}

function statusColor(status: string): string {
  if (status === "approved") return "success";
  if (status === "rejected") return "error";
  return "processing";
}

export function CaseTable(props: Props) {
  const {
    items,
    loading,
    lang,
    t,
    selectedIds,
    canWrite,
    showVersion,
    versionNames = {},
  } = props;

  const columns = useMemo<ColumnsType<TestCase>>(() => {
    const cols: ColumnsType<TestCase> = [
      {
        title: t.colCode,
        dataIndex: "code",
        key: "code",
        width: 100,
        sorter: true,
        sortOrder: tableSortOrder("code", props.sortBy, props.sortDir),
        sortDirections: SORT_DIRECTIONS,
        render: (_, r) => r.code,
      },
      {
        title: t.colTitle,
        dataIndex: "title",
        key: "title",
        ellipsis: true,
        sorter: true,
        sortOrder: tableSortOrder("title", props.sortBy, props.sortDir),
        sortDirections: SORT_DIRECTIONS,
        render: (_, r) =>
          // The title is an edit entry: read-only users get plain text, matching the
          // disabled 「编辑」 menu item below (no half-open write entries in read-only mode).
          canWrite ? (
            <a onClick={() => props.onEdit(r)} style={{ fontWeight: 500 }}>
              {r.title}
            </a>
          ) : (
            <span style={{ fontWeight: 500 }}>{r.title}</span>
          ),
      },
      {
        title: t.colPriority,
        dataIndex: "priority",
        key: "priority",
        width: 120,
        sorter: true,
        sortOrder: tableSortOrder("priority", props.sortBy, props.sortDir),
        sortDirections: SORT_DIRECTIONS,
        render: (_, r) => (
          <Tag
            color={
              r.priority === "P0"
                ? "error"
                : r.priority === "P1"
                  ? "warning"
                  : "processing"
            }
            style={{ fontWeight: 600, fontSize: 12 }}
          >
            {r.priority || "P1"}
          </Tag>
        ),
      },
      {
        title: t.colStatus,
        dataIndex: "status",
        key: "status",
        width: 110,
        sorter: true,
        sortOrder: tableSortOrder("status", props.sortBy, props.sortDir),
        sortDirections: SORT_DIRECTIONS,
        render: (_, r) => (
          <Badge
            status={statusColor(r.status) as "success" | "error" | "processing"}
            text={t.statusLabels[r.status] || String(r.status)}
          />
        ),
      },
      {
        title: t.colCreator,
        dataIndex: "createdBy",
        key: "creator",
        width: 100,
        ellipsis: true,
        sorter: true,
        sortOrder: tableSortOrder("creator", props.sortBy, props.sortDir),
        sortDirections: SORT_DIRECTIONS,
        render: (_, r) => r.createdBy || "—",
      },
      {
        title: t.colUpdated,
        dataIndex: "updatedAt",
        key: "updatedAt",
        width: 150,
        sorter: true,
        sortOrder: tableSortOrder("updatedAt", props.sortBy, props.sortDir),
        sortDirections: SORT_DIRECTIONS,
        render: (_, r) => formatDate(r.updatedAt),
      },
    ];
    if (showVersion) {
      cols.push({
        title: t.colVersion,
        dataIndex: "versionId",
        key: "version",
        width: 100,
        ellipsis: true,
        sorter: true,
        sortOrder: tableSortOrder("version", props.sortBy, props.sortDir),
        sortDirections: SORT_DIRECTIONS,
        render: (_, r) =>
          r.versionName ||
          versionNames[String(r.versionId || "")] ||
          r.versionId ||
          "—",
      });
    }
    cols.push({
      title: t.colActions,
      key: "actions",
      width: 250,
      align: "center",
      render: (_, r) => {
        // 行操作按 AntDesign.md §4.1：超过 3 个动作收进三个点菜单，3 个及以下平铺。
        // 用例执行已并入 UI 自动化插件，这里只保留编辑 / 评审 / 删除。
        const actionItems: NonNullable<MenuProps["items"]> = [];
        actionItems.push({
          key: "edit",
          label: t.actionEdit,
          icon: <EditOutlined />,
          // Edit is a write entry: gated by canWrite alone (a read-only user must not get a
          // half-enabled edit on non-approved rows; approved rows reset to review on save).
          disabled: !canWrite,
          onClick: () => props.onEdit(r),
        });
        if (r.status !== "approved") {
          actionItems.push({
            key: "review",
            label: t.actionReview,
            icon: <AuditOutlined />,
            disabled: !props.canWrite,
            onClick: () => props.onReview(r),
          });
        }
        actionItems.push({
          key: "delete",
          label: t.actionDelete,
          icon: <DeleteOutlined />,
          danger: true,
          disabled: !props.canWrite,
          onClick: () => props.onDelete(r),
        });

        return (
          <div className="tc-row-actions">
            {actionItems.length > 3 ? (
              <Dropdown
                menu={{ items: actionItems }}
                trigger={["click"]}
                placement="bottomRight"
              >
                <Button
                  type="text"
                  aria-label={`${t.colActions}: ${r.title}`}
                  icon={<EllipsisOutlined />}
                />
              </Dropdown>
            ) : (
              actionItems.map((item) => renderInlineMenuAction(item))
            )}
          </div>
        );
      },
    });
    return cols;
  }, [t, lang, canWrite, showVersion, versionNames, props]);

  const handleTableChange: TableProps<TestCase>["onChange"] = (
    _pagination,
    _filters,
    sorter,
  ) => {
    const single = Array.isArray(sorter) ? sorter[0] : sorter;
    if (!single?.order) {
      props.onSortChange(
        props.sortBy,
        props.sortDir === "asc" ? "desc" : "asc",
      );
      return;
    }
    const nextDir = sortDirFromTableOrder(single.order);
    const field = single.columnKey ?? single.field ?? single.column?.key;
    const nextKey = String(field ?? "");
    if (!nextKey || !nextDir) return;
    props.onSortChange(nextKey as CaseSortKey, nextDir);
  };

  return (
    <div className="tc-table-area">
      <div className="tc-table-scroll">
        {!loading && items.length === 0 ? (
          <EmptyData title={t.emptyCases} description="" variant="plain" />
        ) : (
          <AppTable<TestCase>
            columns={columns}
            dataSource={items}
            rowKey="id"
            loading={loading}
            rowSelection={{
              selectedRowKeys: Array.from(selectedIds),
              onSelect: (record) => props.onToggleSelect(record.id),
              onSelectAll: (checked) => props.onSelectAll(checked),
              columnWidth: 36,
            }}
            pagination={false}
            scroll={{ x: "max-content" }}
            onChange={handleTableChange}
          />
        )}
      </div>
      {props.total > 0 && (
        <AppPagination
          className="tc-table-pagination"
          current={props.page}
          total={props.total}
          pageSize={props.pageSize}
          showTotal={(n) => t.totalRows(String(n))}
          showSizeChanger={true}
          onChange={(page, pageSize) => {
            if (pageSize !== props.pageSize) props.onPageSizeChange(pageSize);
            else props.onPageChange(page);
          }}
        />
      )}
    </div>
  );
}

function formatDate(iso: string): string {
  if (!iso) return "—";
  const raw = /^(?:\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?)$/.test(
    iso,
  )
    ? `${iso}Z`
    : iso;
  const d = new Date(raw);
  if (isNaN(d.getTime())) return iso;
  const p = (n: number) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
}
