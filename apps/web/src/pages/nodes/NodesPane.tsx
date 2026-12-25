/**
 * 服务 · 执行节点（/app/nodes，contract services.nodes@1）。
 * 查看接入的执行节点、生成一次性注册令牌及接入命令、移除节点。
 */
import React, { useCallback, useEffect, useId, useMemo, useState } from "react";
import { AppDialog } from "../../host/AppDialog";
import {
  Slot,
  TablePagination,
  ToastHost,
  useComposition,
  useTheme,
  useToasts,
} from "../../host";
import {
  formatOperationTs,
  formatOperationTsFull,
} from "../security/OperationLogs.api";
import { ConnectNodeDialog } from "./ConnectNodeDialog";
import { NodeEnvDialog } from "./NodeEnvDialog";
import { EmptyData } from "../../components/empty";
import { AppIcon } from "../../components/icon/AppIcon";
import {
  describeNodeError,
  describeNodeScopeError,
  nodesApi,
  notifyNodesChanged,
} from "./Nodes.api";
import { envComponentLabel, nodesCopy } from "./Nodes.copy";
import type { NodesCopy } from "./Nodes.copy";
import { nodeCaps } from "./Nodes.caps";
import {
  canModifyNode,
  type ExecutionNode,
  type ItemScope,
  type NodeEnvReport,
  type NodeStatusFilter,
} from "./Nodes.types";
import "./NodesPane.css";
import { Button, Dropdown, Input, Segmented, Switch, Tag, type MenuProps, type TableProps } from "antd";
import { AppTable as Table, textSorter, timestampSorter } from "../../components/table";
import {
  Ellipsis,
  PackagePlus,
  PlugZap,
  RefreshCcw,
  Search,
  Trash2,
  type LucideIcon,
} from "lucide-react";

const PAGE_SIZE = 20;

function osDisplay(node: ExecutionNode): string {
  const family = node.osName === "nt" ? "Windows" : "Linux/POSIX";
  const bits = [node.distro || family, node.arch].filter(Boolean);
  return bits.join(" · ");
}

/**
 * 环境就绪展示：已就绪组件一行灰字汇总；缺失组件改在「环境异常」列单独提示。
 * 从未上报过不占位（异常提示由环境异常列承担）。
 */
function renderEnvReadiness(
  report: NodeEnvReport | null,
  envCopy: NodesCopy["env"],
  probedTitle: string,
): React.ReactNode {
  if (!report || report.components.length === 0) return null;
  const okParts: string[] = [];
  for (const comp of report.components) {
    if (comp.status !== "ok") continue;
    const name = envComponentLabel(comp, envCopy);
    okParts.push(comp.version ? `${name} ${comp.version}` : name);
  }
  if (okParts.length === 0) return null;
  return (
    <span className="nodes-env" title={probedTitle}>
      <span className="nodes-env-ok">{okParts.join(" · ")}</span>
    </span>
  );
}

/** 环境异常提示：缺失组件一行警示——「缺什么」是行动信号；未检测占位；全部就绪显示 —。 */
function renderEnvIssues(
  report: NodeEnvReport | null,
  envCopy: NodesCopy["env"],
  emptyText: string,
): React.ReactNode {
  if (!report || report.components.length === 0) {
    return (
      <span className="nodes-env-issue nodes-env-issue--none">
        {envCopy.notProbed}
      </span>
    );
  }
  const missingParts = report.components
    .filter((comp) => comp.status === "missing")
    .map((comp) => envCopy.missingLabel(envComponentLabel(comp, envCopy)));
  if (missingParts.length === 0) {
    return <span className="nodes-env-issue--none">{emptyText}</span>;
  }
  return (
    <span className="nodes-env-issue" title={missingParts.join(" · ")}>
      {missingParts.join(" · ")}
    </span>
  );
}

export function NodesPane() {
  const { language, dateFormat } = useTheme();
  const { composition, can } = useComposition();
  const copy = nodesCopy(language);
  const captionId = useId();
  const searchId = useId();
  const revokeErrorId = useId();

  const [items, setItems] = useState<ExecutionNode[] | null>(null);
  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [statusFilter, setStatusFilter] = useState<NodeStatusFilter>("all");
  const [keyword, setKeyword] = useState("");
  const [page, setPage] = useState(1);
  const [connectOpen, setConnectOpen] = useState(false);
  const [revokingTarget, setRevokingTarget] = useState<ExecutionNode | null>(
    null,
  );
  const [revokeBusy, setRevokeBusy] = useState(false);
  /** 正在切换可见范围的那一行（提交期间该行胶囊禁用）。 */
  const [scopeBusyId, setScopeBusyId] = useState<string | null>(null);
  /** 正在重探环境的行集合：只有被点的行进入「检测中…」并禁用自身，其余行不受影响。 */
  const [probingIds, setProbingIds] = useState<ReadonlySet<string>>(new Set());
  const [revokeError, setRevokeError] = useState<string | null>(null);
  const { items: toasts, push: toast, dismiss: dismissToast } = useToasts();

  const ready = composition !== null;
  // 列表与各写入口按操作级点显隐（Nodes.caps.ts）；接入 = 签发连接令牌：公共需 node.create、私有只需 node.exec。
  const { canView, canCreate, canEdit, canDelete, canExec, canPackageManage } = nodeCaps(can);
  const canConnect = canCreate || canExec;
  const denied = ready && !canView;
  /** 正在初始化环境的节点（对话框载体；null = 关闭，特殊值 "manage" = 仅包库管理）。 */
  const [envInitNodeId, setEnvInitNodeId] = useState<string | "manage" | null>(null);

  const loadNodes = useCallback(
    async (mode: "initial" | "refresh" | "poll") => {
      if (!canView) return;
      if (mode === "initial") setLoading(true);
      else if (mode === "refresh") setRefreshing(true);
      try {
        const res = await nodesApi.list();
        setItems(res.items ?? []);
        setError(null);
      } catch (err) {
        if (mode !== "poll") {
          setError(describeNodeError(err, language));
        }
      } finally {
        setLoading(false);
        setRefreshing(false);
      }
    },
    [canView, language],
  );

  useEffect(() => {
    if (!ready || !canView) return undefined;
    void loadNodes("initial");
    return undefined;
  }, [ready, canView, loadNodes]);

  const counts = useMemo(() => {
    const list = items ?? [];
    const online = list.filter((item) => item.status === "online").length;
    return {
      all: list.length,
      online,
      offline: list.length - online,
    };
  }, [items]);

  const filtered = useMemo(() => {
    const list = items ?? [];
    const needle = keyword.trim().toLowerCase();
    return list.filter((item) => {
      if (statusFilter !== "all" && item.status !== statusFilter) return false;
      if (!needle) return true;
      const haystack = [
        item.name,
        item.nodeId,
        item.osName,
        item.distro,
        item.arch,
        item.workdir,
        ...item.allowedRoots,
        ...item.shells,
      ]
        .join(" ")
        .toLowerCase();
      return haystack.includes(needle);
    });
  }, [items, statusFilter, keyword]);

  // 前端分页：列表仍一次拉全量，筛选结果按当前页切片；筛选 / 搜索变化与数据变少时页码钳制在有效范围内。
  const total = filtered.length;
  const totalPages = Math.max(1, Math.ceil(total / PAGE_SIZE));
  const currentPage = Math.min(page, totalPages);
  const pageRows = useMemo(
    () => filtered.slice((currentPage - 1) * PAGE_SIZE, currentPage * PAGE_SIZE),
    [filtered, currentPage],
  );
  useEffect(() => {
    if (page > totalPages) setPage(totalPages);
  }, [page, totalPages]);

  const changeStatusFilter = (next: NodeStatusFilter) => {
    setStatusFilter(next);
    setPage(1);
  };

  const changeKeyword = (next: string) => {
    setKeyword(next);
    setPage(1);
  };

  const confirmRevoke = async () => {
    if (!revokingTarget || revokeBusy) return;
    setRevokeBusy(true);
    setRevokeError(null);
    try {
      await nodesApi.revoke(revokingTarget.nodeId);
      const removedName = revokingTarget.name;
      setItems((prev) =>
        prev
          ? prev.filter((item) => item.nodeId !== revokingTarget.nodeId)
          : prev,
      );
      setRevokingTarget(null);
      toast(copy.revokedNotice(removedName), "success");
      void loadNodes("poll");
    } catch (err) {
      setRevokeError(describeNodeError(err, language));
    } finally {
      setRevokeBusy(false);
    }
  };

  /** 行内可见范围开关：列表是本地状态，用返回的节点记录就地更新该行（不整页重拉）；再通知对话节点选择器等订阅方。 */
  const changeNodeScope = async (node: ExecutionNode, next: ItemScope) => {
    if (next === node.scope || scopeBusyId !== null) return;
    setScopeBusyId(node.nodeId);
    try {
      const updated = await nodesApi.setNodeScope(node.nodeId, next);
      setItems((prev) =>
        prev
          ? prev.map((item) =>
              item.nodeId === node.nodeId ? { ...item, ...updated } : item,
            )
          : prev,
      );
      notifyNodesChanged();
    } catch (err) {
      toast(describeNodeScopeError(err, language), "danger");
    } finally {
      setScopeBusyId(null);
    }
  };

  /** 行内「重新检测」：节点本地重跑只读探测，最新快照就地更新到该行（不整页重拉）。 */
  const confirmProbe = async (node: ExecutionNode) => {
    if (probingIds.has(node.nodeId)) return;
    setProbingIds((prev) => new Set(prev).add(node.nodeId));
    try {
      const report = await nodesApi.probeEnvironment(node.nodeId);
      setItems((prev) =>
        prev
          ? prev.map((item) =>
              item.nodeId === node.nodeId ? { ...item, envReport: report } : item,
            )
          : prev,
      );
      toast(copy.env.probeDoneToast, "success");
    } catch (err) {
      toast(describeNodeError(err, language), "danger");
    } finally {
      setProbingIds((prev) => {
        const next = new Set(prev);
        next.delete(node.nodeId);
        return next;
      });
    }
  };

  /**
   * 行内「初始化环境」入口：在线 + 环境有缺失，且按可见范围具备发起权限
   * （私有节点属主持 node.exec 即可；公共节点需 node.edit，与服务端 env/init 同口径）。
   */
  const canInitEnv = (node: ExecutionNode): boolean =>
    node.status === "online" &&
    (node.envReport?.components.some((c) => c.status === "missing") ?? false) &&
    (node.scope === "private" ? canExec : canEdit);

  /** 行内操作（AntDesign.md §4.1）：3 个及以下平铺文本钮；超过 3 个收进 Ellipsis + Dropdown（危险项标 danger）。 */
  const renderRowActions = (node: ExecutionNode): React.ReactNode => {
    const actions: Array<{
      key: string;
      label: string;
      icon: LucideIcon;
      danger?: boolean;
      disabled?: boolean;
      aria: string;
      onClick: () => void;
    }> = [];
    if (canInitEnv(node)) {
      actions.push({
        key: "init",
        label: copy.envInit.initBtn,
        icon: PackagePlus,
        aria: copy.envInit.initBtnAria(node.name),
        onClick: () => setEnvInitNodeId(node.nodeId),
      });
    }
    actions.push({
      key: "probe",
      label: probingIds.has(node.nodeId) ? copy.env.probing : copy.env.reprobeBtn,
      icon: RefreshCcw,
      // 只有被点的行自身禁用（防重复点击）；不同节点的探测走各自隧道，互不影响。
      disabled: probingIds.has(node.nodeId),
      aria: copy.env.reprobeAria(node.name),
      onClick: () => void confirmProbe(node),
    });
    if (canModifyNode(node, canDelete)) {
      actions.push({
        key: "remove",
        label: copy.revokeBtn,
        icon: Trash2,
        danger: true,
        aria: copy.revokeAria(node.name),
        onClick: () => {
          setRevokeError(null);
          setRevokingTarget(node);
        },
      });
    }
    if (actions.length > 3) {
      const menuItems: NonNullable<MenuProps["items"]> = actions.map((action) => ({
        key: action.key,
        label: action.label,
        icon: <AppIcon icon={action.icon} size={14} />,
        danger: action.danger,
        disabled: action.disabled,
      }));
      return (
        <Dropdown
          menu={{
            items: menuItems,
            onClick: ({ key }) => {
              actions.find((action) => action.key === key)?.onClick();
            },
          }}
          trigger={["click"]}
        >
          <Button
            htmlType="button"
            variant="text"
            size="small"
            aria-label={`${copy.cols.actions}: ${node.name}`}
            title={`${copy.cols.actions}: ${node.name}`}
            icon={<AppIcon icon={Ellipsis} size={14} />}
          />
        </Dropdown>
      );
    }
    return (
      <div className="nodes-row-actions">
        {actions.map((action) => (
          <Button
            key={action.key}
            htmlType="button"
            variant="text"
            color={action.danger ? "danger" : undefined}
            className={action.danger ? "nodes-danger" : undefined}
            disabled={action.disabled}
            aria-label={action.aria}
            onClick={action.onClick}
          >
            {action.label}
          </Button>
        ))}
      </div>
    );
  };

  const tableStyle = {
    "--col-status": JSON.stringify(copy.cols.status),
    "--col-env": JSON.stringify(copy.cols.env),
    "--col-env-issue": JSON.stringify(copy.cols.envIssue),
    "--col-workspace": JSON.stringify(copy.cols.workspace),
    "--col-seen": JSON.stringify(copy.cols.lastSeen),
    "--col-visibility": JSON.stringify(copy.cols.visibility),
    "--col-actions": JSON.stringify(copy.cols.actions),
  } as React.CSSProperties;

  const nodeColumns: NonNullable<TableProps<ExecutionNode>["columns"]> = [
    {
      title: copy.cols.node,
      key: "node",
      className: "nodes-row-head",
      sorter: textSorter<ExecutionNode>((node) => node.name),
      render: (_, node) => (
        <>
          <span className="nodes-cell-title" title={node.name}>
            {node.name}
          </span>
          <span className="nodes-cell-sub">{node.nodeId}</span>
        </>
      ),
    },
    {
      title: copy.cols.status,
      key: "status",
      className: "nodes-cell-status",
      sorter: textSorter<ExecutionNode>((node) => node.status),
      render: (_, node) => (
        <div className="nodes-status-group">
          <Tag
            color={node.status === "online" ? "success" : "default"}
            className={node.status === "online" ? "status status--success" : "status status--default"}
          >
            {node.status === "online" ? copy.statusOnline : copy.statusOffline}
          </Tag>
          {node.readOnly ? <Tag color="default" className="status status--default">{copy.readOnlyTag}</Tag> : null}
        </div>
      ),
    },
    {
      title: copy.cols.env,
      key: "env",
      className: "nodes-cell-env",
      sorter: textSorter<ExecutionNode>((node) => osDisplay(node)),
      render: (_, node) => (
        <>
          <span title={osDisplay(node)}>{osDisplay(node)}</span>
          {node.shells.length > 0 ? (
            <span className="nodes-cell-sub">{node.shells.join(", ")}</span>
          ) : null}
          {renderEnvReadiness(
            node.envReport,
            copy.env,
            node.envReport
              ? formatOperationTsFull(node.envReport.probedAt, dateFormat) ||
                  node.envReport.probedAt
              : "",
          )}
        </>
      ),
    },
    {
      title: copy.cols.envIssue,
      key: "envIssue",
      className: "nodes-cell-envissue",
      sorter: textSorter<ExecutionNode>((node) => {
        const components = node.envReport?.components ?? [];
        if (components.length === 0) return "";
        return components
          .filter((comp) => comp.status === "missing")
          .map((comp) => envComponentLabel(comp, copy.env))
          .join(" ");
      }),
      render: (_, node) => renderEnvIssues(node.envReport, copy.env, copy.neverSeen),
    },
    {
      title: copy.cols.workspace,
      key: "workspace",
      className: "nodes-cell-workspace",
      sorter: textSorter<ExecutionNode>((node) =>
        node.workdir ||
        (node.allowedRoots.length > 0 ? node.allowedRoots.join(", ") : ""),
      ),
      render: (_, node) => {
        const rootsText = node.allowedRoots.length
          ? node.allowedRoots.join(", ")
          : node.workdir || copy.neverSeen;
        return (
          <>
            <span className="nodes-cell-mono" title={node.workdir || rootsText}>
              {node.workdir || rootsText}
            </span>
            {node.allowedRoots.length > 0 && node.workdir !== rootsText ? (
              <span className="nodes-cell-sub" title={rootsText}>
                {rootsText}
              </span>
            ) : null}
          </>
        );
      },
    },
    {
      title: copy.cols.lastSeen,
      key: "lastSeen",
      className: "nodes-cell-seen",
      sorter: timestampSorter<ExecutionNode>((node) => node.lastSeenAt),
      render: (_, node) => {
        const seenShort =
          formatOperationTs(node.lastSeenAt, dateFormat) || copy.neverSeen;
        const seenFull =
          formatOperationTsFull(node.lastSeenAt, dateFormat) || node.lastSeenAt;
        return <span title={seenFull}>{seenShort}</span>;
      },
    },
    {
      title: copy.cols.visibility,
      key: "visibility",
      className: "nodes-col-visibility nodes-cell-visibility",
      align: "center",
      sorter: textSorter<ExecutionNode>((node) => node.scope),
      render: (_, node) => (
        <Switch
          checked={node.scope === "private"}
          aria-label={
            node.scope === "private"
              ? copy.makePublicAria(node.name)
              : copy.makePrivateAria(node.name)
          }
          disabled={!canEdit || scopeBusyId === node.nodeId}
          title={canEdit ? undefined : copy.errors.scopeForbidden}
          onChange={(checked) =>
            void changeNodeScope(node, checked ? "private" : "public")
          }
        />
      ),
    },
    {
      title: copy.cols.actions,
      key: "actions",
      className: "nodes-col-actions nodes-cell-actions",
      align: "center" as const,
      render: (_, node) => renderRowActions(node),
    },
  ];

  const skeletonColumns: NonNullable<TableProps<number>["columns"]> =
    nodeColumns.map((column) => ({
      title: column.title as React.ReactNode,
      key: column.key,
      className: column.className,
      align: column.align,
      render: () => <span className="skeleton nodes-skel" />,
    }));

  /** 空态二分：服务端回空、本地筛选滤空。 */
  const serverEmpty = (items?.length ?? 0) === 0;
  const emptyCopy = !serverEmpty
    ? { title: copy.filteredEmptyTitle, desc: copy.filteredEmptyDesc }
    : { title: copy.emptyTitle, desc: copy.emptyDesc };

  return (
    <div className="page page--fixed nodes-page" data-page="nodes">
      <header className="page-head">
        <h1 className="page-title">{copy.title}</h1>
        {ready && !denied ? (
          <div className="page-actions">
            <Button
              htmlType="button"
              disabled={refreshing}
              onClick={() => void loadNodes("refresh")}
            >
              <RefreshCcw size={15} />{" "}
              {refreshing ? copy.refreshing : copy.refreshBtn}
            </Button>
            {canPackageManage ? (
              <Button
                htmlType="button"
                onClick={() => setEnvInitNodeId("manage")}
              >
                <PackagePlus size={15} /> {copy.envInit.manageBtn}
              </Button>
            ) : null}
            {canConnect ? (
              <Button
                htmlType="button"
                onClick={() => setConnectOpen(true)}
                type="primary"
              >
                <PlugZap size={15} /> {copy.connectBtn}
              </Button>
            ) : null}
          </div>
        ) : null}
      </header>

      {ready ? (
        denied ? (
          <div className="panel nodes-denied">
            <div className="empty">
              <div className="empty-title">{copy.permissionDenied}</div>
            </div>
          </div>
        ) : (
          <section className="nodes-panel">
            <div className="search-toolbar nodes-search-toolbar">
              <Segmented<NodeStatusFilter>
                className="nodes-segmented"
                aria-label={copy.cols.status}
                value={statusFilter}
                options={(["all", "online", "offline"] as const).map((key) => ({
                  value: key,
                  label: (
                    <>
                      <span>{copy.filters[key]}</span>
                      <span className="segmented-count nodes-seg-cnt">
                        {counts[key]}
                      </span>
                    </>
                  ),
                }))}
                onChange={changeStatusFilter}
              />
              <search className="search-box" aria-label={copy.searchLabel}>
                <label htmlFor={searchId} className="sr-only">
                  {copy.searchLabel}
                </label>
                <Input
                  id={searchId}
                  name="q"
                  type="search"
                  className="input"
                  prefix={
                    <Search size={15} style={{ color: "var(--text-ph)" }} />
                  }
                  value={keyword}
                  placeholder={copy.searchPlaceholder}
                  autoCorrect="off"
                  autoCapitalize="none"
                  spellCheck={false}
                  onChange={(event) => changeKeyword(event.target.value)}
                />
              </search>
            </div>

            {error ? (
              <div className="nodes-alert-wrap">
                <div className="callout callout--danger" role="alert">
                  <span>{error || copy.loadError}</span>
                  <Button
                    htmlType="button"
                    className="btn btn-sm btn-ghost"
                    onClick={() => void loadNodes("refresh")}
                    type="text"
                    size="small"
                  >
                    {copy.retry}
                  </Button>
                </div>
              </div>
            ) : null}

            {loading && items === null ? (
              <div className="table-wrap nodes-table-wrap">
                <Table<number>
                  className="table table-sticky-head nodes-table"
                  style={tableStyle}
                  caption={<span className="sr-only">{copy.tableCaption}</span>}
                  rowKey={(row) => `sk-${row}`}
                  columns={skeletonColumns}
                  dataSource={[0, 1, 2]}
                  pagination={false}
                  tableLayout="fixed"
                  scroll={{ x: 880, y: "100%" }}
                  onRow={() => ({ "aria-hidden": true })}
                />
              </div>
            ) : filtered.length === 0 ? (
              <EmptyData
                variant="plain"
                title={emptyCopy.title}
                description={emptyCopy.desc}
              >
                {serverEmpty && canConnect ? (
                  <Button
                    htmlType="button"
                    className="btn btn-primary btn-sm"
                    onClick={() => setConnectOpen(true)}
                    type="primary"
                    size="small"
                  >
                    {copy.connectBtn}
                  </Button>
                ) : null}
              </EmptyData>
            ) : (
              <div className="node-panel">
                <div
                  tabIndex={0}
                  role="region"
                  aria-labelledby={captionId}
                  className="table-wrap nodes-table-wrap"
                >
                  <Table<ExecutionNode>
                    // WHTEST-1480：region 的 aria-labelledby 指向 caption 里的 id，表格区域必须有可达名称；caption 仅屏幕阅读器可见。
                    caption={<span id={captionId} className="sr-only">{copy.tableCaption}</span>}
                    className="table table-sticky-head nodes-table"
                    style={tableStyle}
                    rowKey="nodeId"
                    columns={nodeColumns}
                    dataSource={pageRows}
                    pagination={false}
                    tableLayout="fixed"
                    scroll={{ x: 880, y: "100%" }}
                    onRow={(node) =>
                      ({
                        "data-node-id": node.nodeId,
                      }) as React.HTMLAttributes<HTMLElement>
                    }
                  />
                </div>
                {total > 0 ? (
                  <TablePagination
                    className="nodes-pagination"
                    info={copy.pageSummary(total, currentPage, totalPages)}
                    current={currentPage}
                    total={total}
                    pageSize={PAGE_SIZE}
                    disabled={loading || refreshing}
                    onChange={(next) =>
                      setPage(Math.min(Math.max(1, next), totalPages))
                    }
                  />
                ) : null}
              </div>
            )}
          </section>
        )
      ) : null}

      <Slot id="page.tab" contextData={{ page: "nodes" }} />

      <ConnectNodeDialog
        open={connectOpen}
        canCreate={canCreate}
        onClose={() => {
          setConnectOpen(false);
          notifyNodesChanged();
          void loadNodes("refresh");
        }}
      />

      <NodeEnvDialog
        open={envInitNodeId !== null}
        node={
          envInitNodeId && envInitNodeId !== "manage"
            ? (items ?? []).find((item) => item.nodeId === envInitNodeId) ?? null
            : null
        }
        canPackageManage={canPackageManage}
        language={language}
        onClose={() => setEnvInitNodeId(null)}
        onEnvReport={(nodeId, report) =>
          setItems((prev) =>
            prev
              ? prev.map((item) =>
                  item.nodeId === nodeId ? { ...item, envReport: report } : item,
                )
              : prev,
          )
        }
      />

      <AppDialog
        open={revokingTarget !== null}
        onClose={() => {
          if (!revokeBusy) setRevokingTarget(null);
        }}
        title={copy.revokeDialog.title}
        size="sm"
        busy={revokeBusy}
        footer={
          <>
            <Button
              htmlType="button"
              className="btn"
              disabled={revokeBusy}
              data-autofocus
              onClick={() => setRevokingTarget(null)}
            >
              {copy.revokeDialog.cancel}
            </Button>
            <Button
              htmlType="button"
              className="btn btn-danger"
              disabled={revokeBusy}
              aria-describedby={revokeError ? revokeErrorId : undefined}
              onClick={() => void confirmRevoke()}
              danger
            >
              {revokeBusy
                ? copy.revokeDialog.confirming
                : copy.revokeDialog.confirm}
            </Button>
          </>
        }
      >
        <p className="dialog-text dialog-text--sm">
          {revokingTarget
            ? copy.revokeDialog.description(
                revokingTarget.name,
                revokingTarget.nodeId,
              )
            : ""}
        </p>
        {revokeError ? (
          <div
            id={revokeErrorId}
            className="callout callout--danger nodes-form-alert"
            role="alert"
          >
            <span>{revokeError}</span>
          </div>
        ) : null}
      </AppDialog>

      <ToastHost items={toasts} onDismiss={dismissToast} />
    </div>
  );
}
