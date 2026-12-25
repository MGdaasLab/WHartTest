import { useCallback, useEffect, useRef, useState } from 'react';
import { Alert, App as AntdApp, Button, Skeleton, Spin, Tag, Typography } from 'antd';
import type { MenuProps, TableProps } from 'antd';
import { Trash2 } from 'lucide-react';
import { errCode, errMsg, errorMessage, openChatSession, projectRead, read, write } from '../../../api';
import { AppIcon, AppPagination, AppTable, ConfirmDialog, DEFAULT_PAGE_SIZE, EmptyData } from '../../../components';
import { sorterChange, TABLE_SORT_DIRECTIONS, tableSortOrder, type TableSortDir } from '../../../components/table';
import { useUiApp } from '../../../app/context';
import type { Run, RunListResponse } from '../../../types';
import { formatDurationSec, formatTime, num } from '../../../utils';
import { createGate } from '../cases/aiHandoff';
import { sameRunRows } from './detail/runDetailShared';
import { runsCopy } from './i18n';
import { canStartRunRepair, collectFailedCases, startCaseRepair } from './repairHandoff';

type MenuAction = Extract<NonNullable<MenuProps['items']>[number], { type?: 'item' }>;

/** 表头列 key → 服务端排序白名单 key（排序在分页前完成，跨页一致）。 */
const COLUMN_SORT_KEYS: Record<string, string> = {
  code: 'code',
  name: 'name',
  status: 'status',
  nodeName: 'nodeName',
  // 「执行结果」列沿用服务端 progress 排序键（store._RUN_SORT_EXPRESSIONS：按通过率排序）。
  result: 'progress',
  duration: 'durationMs',
  durationMs: 'durationMs',
  started: 'startedAt',
  startedAt: 'startedAt',
};

// AntDesign.md §4.1：3 个及以下动作平铺为纯文字钮；复用菜单项配置，保证危险 / 禁用 / 回调同源。
const renderInlineMenuAction = (
  item: NonNullable<MenuProps['items']>[number],
  loading?: boolean,
) => {
  if (!item || !('onClick' in item) || !('key' in item)) return null;
  const action = item as MenuAction;
  return (
    <Button
      key={String(action.key)}
      title={action.title}
      disabled={action.disabled}
      loading={loading}
      variant="text"
      color={action.danger ? 'danger' : 'default'}
      onClick={(event) => {
        event.stopPropagation();
        action.onClick?.({ key: action.key, domEvent: event } as Parameters<NonNullable<MenuAction['onClick']>>[0]);
      }}
    >
      {action.label}
    </Button>
  );
};

/* 执行记录状态与接口测试执行记录同款：antd Tag + 全局语义类（AntDesign.md §2.4）。 */
type RunStatusTone = 'success' | 'warning' | 'danger' | 'accent' | 'default';

const RUN_STATUS_TONES: Record<string, RunStatusTone> = {
  done: 'success',
  passed: 'success',
  approved: 'success',
  queued: 'warning',
  pending: 'warning',
  error: 'warning',
  failed: 'danger',
  rejected: 'danger',
  running: 'accent',
  draft: 'accent',
};

function RunStatusTag({ status, label }: { status: string; label: string }) {
  const tone = RUN_STATUS_TONES[status] || 'default';
  const color =
    tone === 'success' ? 'success'
      : tone === 'warning' ? 'warning'
        : tone === 'danger' ? 'error'
          : tone === 'accent' ? 'processing'
            : 'default';
  return <Tag color={color} className={`status status--${tone}`}>{label}</Tag>;
}

/** 活动 run（queued / running）才参与轮询、才可取消。 */
export function isRunActive(status: unknown): boolean {
  return status === 'queued' || status === 'running';
}

/**
 * 批量删除容错：目标 run 已被删除（后端 not_found / http_404）按成功计，不进失败清单。
 * 宿主桥把后端 StoreError 转成 Error + code 透传，这里按 code 优先、文案兜底判定。
 */
function isRunAlreadyGone(err: unknown): boolean {
  const code = errCode(err);
  if (code === 'not_found' || code === 'http_404') return true;
  return /not_found|不存在|not found/i.test(errMsg(err));
}

/** 执行状态 Tag 与接口测试执行记录同款；活动 run（queued / running）附带轮询 Spin。 */
function RunStatus({ status, label }: { status: string; label: string }) {
  return (
    <span className="ua-pill-row">
      <RunStatusTag status={String(status || '')} label={label} />
      {isRunActive(status) ? <Spin size="small" /> : null}
    </span>
  );
}

/**
 * 执行记录页签：runs/list 分页列表（每页 10 条、删除末页回退、分页条常显）+ 活动 run 1s 轮询
 * （终态停轮询、卸载清理）+ 行操作（查看详情 / AI 修复并重试 / 取消 / 删除）+ 复选框多选批量删除（逐条复用
 * runs/delete，确认框承诺连带截图 / trace；选择只对当前页有效，翻页 / 刷新即失效）。HTML 报告导出归执行详情切片。
 */
export function RunsTab() {
  const app = useUiApp();
  const host = app.host;
  const copy = host.t;
  const sliceCopy = runsCopy(host.lang);
  const { message } = AntdApp.useApp();

  const [items, setItems] = useState<Run[]>([]);
  const [total, setTotal] = useState(0);
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState(DEFAULT_PAGE_SIZE);
  const [sortBy, setSortBy] = useState('');
  const [sortDir, setSortDir] = useState<TableSortDir>('asc');
  const [loaded, setLoaded] = useState(false);
  const [loadError, setLoadError] = useState<unknown>(null);
  const [deleteTarget, setDeleteTarget] = useState<Run | null>(null);
  /** 当前页勾选的 run id（受控 rowSelection；只在当前页有效，翻页 / 刷新修剪）。 */
  const [selectedIds, setSelectedIds] = useState<string[]>([]);
  // 选择数组的同步镜像：轮询修剪要拿「此刻的选择」做同步比较，不走异步 updater。
  const selectedIdsRef = useRef<string[]>([]);
  const applySelection = useCallback((next: string[]) => {
    selectedIdsRef.current = next;
    setSelectedIds(next);
  }, []);
  /** 批量删除确认框的快照：打开时按勾选生成，确认后按快照逐条删除。 */
  const [batchTarget, setBatchTarget] = useState<Run[] | null>(null);
  const pageRef = useRef(1);
  const pageSizeRef = useRef(DEFAULT_PAGE_SIZE);
  const sortByRef = useRef('');
  const sortDirRef = useRef<TableSortDir>('asc');
  const loadSeq = useRef(0);
  // 最近一次进入 state 的整页快照签名（WHTEST-2152 防闪：同载荷轮询秒不重渲列表）。
  const appliedRowsRef = useRef<Run[]>([]);
  const appliedTotalRef = useRef(0);

  const load = useCallback(async () => {
    const seq = ++loadSeq.current;
    try {
      const sortParams = sortByRef.current
        ? { sortBy: sortByRef.current, sortDir: sortDirRef.current }
        : {};
      const res = await read<RunListResponse>('runs/list', {
        page: pageRef.current,
        pageSize: pageSizeRef.current,
        ...sortParams,
      });
      if (seq !== loadSeq.current) return;
      const nextItems = Array.isArray(res?.items) ? res.items : [];
      const nextTotal = Number(res?.total || 0);
      // 删除末页最后一条后回退页码：当前页空且不在第 1 页时按最新 total 重算并重取。
      if (pageRef.current > 1 && !nextItems.length) {
        const target = Math.max(1, Math.ceil(nextTotal / pageSizeRef.current));
        if (target !== pageRef.current) {
          pageRef.current = target;
          setPage(target);
          void load();
          return;
        }
      }
      // 选择只在当前页有效：每次刷新按当前页条目修剪（已删除 / 翻走的 id 自动出选），
      // 活动 run 轮询期间对终态 run 的勾选得以保留；无修剪时不发新的选择数组。
      const prevSelection = selectedIdsRef.current;
      const nextSelection = prevSelection.filter((id) => nextItems.some((run) => run.id === id));
      const selectionChanged = nextSelection.length !== prevSelection.length;
      if (selectionChanged) applySelection(nextSelection);
      // 轮询防闪（WHTEST-2152）：行集合与 total 都没变（活动 run 的静止秒 / 排队中）时
      // 跳过 setItems / setTotal，列表不逐秒全量重渲；任一行数据变化立即照常更新。
      if (
        !selectionChanged &&
        appliedTotalRef.current === nextTotal &&
        sameRunRows(appliedRowsRef.current, nextItems)
      ) {
        setLoadError(null);
        setLoaded(true);
        return;
      }
      appliedRowsRef.current = nextItems;
      appliedTotalRef.current = nextTotal;
      setItems(nextItems);
      setTotal(nextTotal);
      setLoadError(null);
      setLoaded(true);
    } catch (err) {
      if (seq !== loadSeq.current) return;
      setLoadError(err);
      setLoaded(true);
    }
  }, []);

  useEffect(() => { void load(); }, [load]);

  const hasActive = items.some((run) => isRunActive(run.status));
  // 活动 run 1s 轮询；全部落终态即停；换页签 / 卸载时随 effect 清理（旧 stopListPoll/onHide 语义）。
  useEffect(() => {
    if (!hasActive) return;
    const timer = window.setInterval(() => void load(), 1000);
    return () => window.clearInterval(timer);
  }, [hasActive, load]);

  const onPageChange = useCallback((next: number) => {
    pageRef.current = next;
    setPage(next);
    // 翻页即清空选择：选择只对当前页生效。
    applySelection([]);
    void load();
  }, []);

  const onPageSizeChange = useCallback((next: number) => {
    pageSizeRef.current = next;
    setPageSize(next);
    onPageChange(1);
  }, [onPageChange]);

  const onSortChange = useCallback((nextSortBy: string, nextSortDir: TableSortDir) => {
    if (sortByRef.current === nextSortBy && sortDirRef.current === nextSortDir) return;
    sortByRef.current = nextSortBy;
    sortDirRef.current = nextSortDir;
    setSortBy(nextSortBy);
    setSortDir(nextSortDir);
    // 排序变化等价于回到第一页重排：选择只对当前页生效，同步清空。
    pageRef.current = 1;
    setPage(1);
    applySelection([]);
    void load();
  }, [applySelection, load]);

  const onCancelRun = useCallback(async (run: Run) => {
    try {
      await write('runs/cancel', { runId: run.id });
      void load();
    } catch (err) {
      message.error(errorMessage(err, host.lang));
    }
  }, [host.lang, load, message]);

  /* ---------- AI 修复并重试（列表行入口，t-1378）：与执行详情页同一条转交链路 ---------- */
  // 防重入闸门：双击 / 连点只转交一次（与详情页同款）。
  const repairGateRef = useRef<ReturnType<typeof createGate> | null>(null);
  if (repairGateRef.current === null) repairGateRef.current = createGate();

  const onOpenSession = useCallback(
    (handoffId: string) => {
      openChatSession(handoffId).catch((err: unknown) => {
        message.error(errorMessage(err, host.lang));
      });
    },
    [host.lang, message],
  );

  const onStartRunRepair = useCallback(async (run: Run) => {
    const gate = repairGateRef.current;
    if (!gate || !gate.enter()) return;
    try {
      // 列表行只有结果汇总：先取执行详情，失败用例上下文（失败步骤要点 / 定位器 / 最后页面）
      // 都在详情数据里；取数失败如实报错，不静默。
      let detail: Run | null = null;
      try {
        const res = await projectRead<{ item?: Run | null }>('runs/get', { runId: run.id });
        detail = res?.item || null;
      } catch (err) {
        message.error(errorMessage(err, host.lang));
        return;
      }
      // 汇总判定有失败但详情里已无失败用例（执行被重跑覆盖等）：给可读提示，不静默。
      const failedCases = collectFailedCases(detail);
      if (!failedCases.length) {
        message.info(sliceCopy.runRepairNoFailedCase);
        return;
      }
      // 行级入口取第一个失败用例（stepNo=0 自动取第一个失败步骤，与详情页用例行修复同口径）；
      // 其余失败用例仍在详情页逐个发起。提示词与转交链路收口在 repairHandoff（不复制文案）。
      await startCaseRepair({
        runId: run.id,
        run: detail,
        caseId: failedCases[0].caseId,
        stepNo: 0,
        message,
        lang: host.lang,
        copy,
        onOpenSession,
      });
    } finally {
      gate.release();
    }
  }, [copy, host.lang, message, onOpenSession, sliceCopy]);

  const onDeleteRun = (run: Run) => {
    setDeleteTarget(run);
  };

  const deleteSelectedRun = async () => {
    if (!deleteTarget) return;
    try {
      await write('runs/delete', { runId: deleteTarget.id });
      message.success(copy.deleted);
      void load();
      // 旧 afterWrite('runs') 只刷新状态（lastRun / counts）。
      void app.afterWrite('status');
    } catch (err) {
      message.error(errorMessage(err, host.lang));
    }
  };

  /** 打开批量删除确认框：按勾选生成快照；活动 run 双保险跳过（复选框已禁用）。 */
  const openBatchDelete = () => {
    const targets = items.filter((run) => selectedIds.includes(run.id) && !isRunActive(run.status));
    if (!targets.length) return;
    setBatchTarget(targets);
  };

  /**
   * 批量删除：逐条复用现有 runs/delete（不新增后端动作），已删除 / 不存在按成功容错；
   * 失败收集后统一提示「N 条删除失败」，结束清空选择并刷新列表（沿用末页回退语义）。
   */
  const deleteBatchRuns = async () => {
    const targets = batchTarget;
    if (!targets || !targets.length) return;
    let deleted = 0;
    let failed = 0;
    for (const run of targets) {
      try {
        await write('runs/delete', { runId: run.id });
        deleted += 1;
      } catch (err) {
        if (isRunAlreadyGone(err)) deleted += 1;
        else failed += 1;
      }
    }
    setBatchTarget(null);
    applySelection([]);
    if (deleted > 0) message.success(sliceCopy.batchDeleted(deleted));
    if (failed > 0) message.error(sliceCopy.batchDeleteFailed(failed));
    void load();
    void app.afterWrite('status');
  };

  const selectedCount = items.filter((run) => selectedIds.includes(run.id)).length;
  const rowSelection: TableProps<Run>["rowSelection"] = {
    selectedRowKeys: selectedIds,
    onChange: (keys) => applySelection(keys.map(String)),
    // 活动 run（queued / running）与单条删除同口径：复选框禁用，表头全选由 antd 自动跳过；
    // 只读项目无写权限，同样禁选。
    getCheckboxProps: (run: Run) => ({ disabled: isRunActive(run.status) || !host.canWrite }),
  };

  const columnSort = (key: string) => ({
    sorter: true as const,
    sortOrder: tableSortOrder(key, sortBy, sortDir),
    sortDirections: TABLE_SORT_DIRECTIONS,
  });

  const columns: TableProps<Run>["columns"] = [
    {
      title: copy.colCode,
      dataIndex: 'code',
      key: 'code',
      ...columnSort('code'),
      render: (code: string) => <span className="ua-code">{code}</span>,
    },
    {
      title: copy.colName,
      dataIndex: 'name',
      key: 'name',
      ...columnSort('name'),
      render: (_: unknown, run: Run) => (
        // 名称列两行结构（WHTEST-2413 与接口测试执行记录统一）：主行链接 + 副行本次执行的用例数。
        <div className="ua-cell-main">
          <Typography.Link onClick={() => app.openRunDetail(run.id)}>{run.name}</Typography.Link>
          {Number(run.total) > 0 ? (
            <div className="ua-cell-sub">{sliceCopy.runCasesSub(Number(run.total))}</div>
          ) : null}
        </div>
      ),
    },
    {
      title: copy.colEnv,
      dataIndex: 'environmentName',
      key: 'env',
      width: 140,
      responsive: ['lg'],
      ellipsis: true,
      render: (name: string) => <span title={name || ''}>{name || '—'}</span>,
    },
    {
      title: copy.colStatus,
      key: 'status',
      ...columnSort('status'),
      width: 130,
      render: (_: unknown, run: Run) => (
        <RunStatus status={String(run.status)} label={copy.runStatuses[run.status] || String(run.status)} />
      ),
    },
    {
      // 「执行结果」列：成功数 / 总数两个数（悬浮口径仍见 runRatioSummary，zh / en 成对）；
      // 排序沿用服务端 progress 键（按通过率），与接口测试执行记录列序统一（编号 / 名称 /
      // 环境 / 状态 / 执行结果 / 执行节点 / 耗时 / 时间 / 操作）。
      title: copy.colExecStatus,
      key: 'result',
      ...columnSort('result'),
      render: (_: unknown, run: Run) => {
        const total = Number(run.total) || 0;
        const passed = Number(run.passed) || 0;
        const failed = Number(run.failed) || 0;
        const error = Number(run.error) || 0;
        const passPct = total
          ? Math.max(0, Math.min(100, (passed / total) * 100))
          : 0;
        return (
          <span className="ua-run-ratio" title={sliceCopy.runRatioSummary(passed, failed, error, total)}>
            <span className="ua-run-ratio-bar" aria-hidden="true">
              <i style={{ width: `${passPct}%` }} />
            </span>
            <span className="ua-run-ratio-text">
              {passed} / {total}
            </span>
          </span>
        );
      },
    },
    {
      title: copy.colNode,
      dataIndex: 'nodeName',
      key: 'nodeName',
      ...columnSort('nodeName'),
      width: 160,
      render: (name: string) => name || '—',
    },
    {
      title: copy.colDuration,
      dataIndex: 'durationMs',
      key: 'duration',
      ...columnSort('durationMs'),
      width: 140,
      render: (ms: number) => <span>{formatDurationSec(ms)} {copy.durationUnitSec}</span>,
    },
    {
      // 时间列（WHTEST-2413 与接口测试执行记录统一）：口径同为 run 记录的创建时间。
      title: copy.colTime,
      dataIndex: 'createdAt',
      key: 'createdAt',
      ...columnSort('createdAt'),
      render: (value: string) => <span>{formatTime(value)}</span>,
    },
    {
      title: copy.colActions,
      key: 'actions',
      width: 260,
      align: 'center' as const,
      render: (_: unknown, run: Run) => {
        const active = isRunActive(run.status);
        const actions: NonNullable<MenuProps['items']> = [
          {
            key: 'detail',
            label: sliceCopy.viewDetail,
            onClick: () => app.openRunDetail(run.id),
          },
          // AI 修复并重试（t-1378）：与执行详情页同口径——仅存在失败用例且非 whart-ui 引擎时
          // 显示；提示词与转交链路复用 repairHandoff（详情页同一实现）。
          ...(canStartRunRepair(run) ? [{
            key: 'repair',
            label: copy.runDiagnose,
            onClick: () => void onStartRunRepair(run),
          }] : []),
          ...(active ? [{
              key: 'cancel',
              label: copy.runCancel,
              onClick: () => void onCancelRun(run),
            }] : [{
              key: 'delete',
              label: copy.delete,
              danger: true,
              disabled: !host.canWrite,
              onClick: () => onDeleteRun(run),
            }]),
        ];
        // 至多 3 个动作（详情 / AI 修复并重试 / 取消或删除）：按新规范平铺，不再包「更多」。
        return (
          <span className="ua-row-actions">
            {actions.map((action) => renderInlineMenuAction(action))}
          </span>
        );
      },
    },
  ];

  const handleTableChange: TableProps<Run>['onChange'] = (_pagination, _filters, sorter) => {
    const next = sorterChange(sorter, COLUMN_SORT_KEYS);
    if (next) onSortChange(next.sortBy, next.sortDir);
  };

  return (
    <div className="ua-runs-tab">
      {/* 发起执行入口已下线（从本页移除；用例 / 套件页仍可发起）：工具条只在有勾选时渲染批量删除。 */}
      {selectedCount > 0 && (
        <div className="ua-panel-toolbar ua-runs-toolbar">
          <Button danger disabled={!host.canWrite} onClick={openBatchDelete}>
            <AppIcon icon={Trash2} size={14} />
            <span>{sliceCopy.batchDeleteLabel(selectedCount)}</span>
          </Button>
        </div>
      )}
      <div className="ua-panel-tablewrap">
        {!loaded ? (
          <div className="ua-runs-skeleton" role="status" aria-label={copy.loading}>
            <Skeleton active title={false} paragraph={{ rows: 6 }} />
          </div>
        ) : loadError && !items.length ? (
          <Alert
            type="error"
            showIcon
            title={errorMessage(loadError, host.lang)}
            action={<Button onClick={() => void load()}>{copy.retry}</Button>}
          />
        ) : !items.length ? (
          <EmptyData variant="plain" title={copy.emptyRuns} description={copy.emptyRunsDesc} />
        ) : (
          <AppTable<Run>
            rowKey="id"
            columns={columns}
            dataSource={items}
            rowSelection={rowSelection}
            onChange={handleTableChange}
          />
        )}
      </div>
      <AppPagination
        className="ua-pagination"
        current={page}
        pageSize={pageSize}
        total={total}
        showSizeChanger
        showTotal={(n) => copy.totalRows(String(n))}
        onChange={(next, nextPageSize) => {
          const size = Number(nextPageSize) || DEFAULT_PAGE_SIZE;
          if (size !== pageSizeRef.current) onPageSizeChange(size);
          else onPageChange(next);
        }}
      />
      <ConfirmDialog
        open={deleteTarget !== null}
        title={copy.confirmDeleteTitle}
        message={deleteTarget ? copy.confirmDeleteRun(deleteTarget.code) : undefined}
        confirmLabel={copy.confirm}
        cancelLabel={copy.cancel}
        onConfirm={deleteSelectedRun}
        onClose={() => setDeleteTarget(null)}
      />
      <ConfirmDialog
        open={batchTarget !== null}
        title={copy.confirmDeleteTitle}
        message={batchTarget ? sliceCopy.confirmBatchDeleteRuns(batchTarget.length) : undefined}
        confirmLabel={copy.confirm}
        cancelLabel={copy.cancel}
        onConfirm={deleteBatchRuns}
        onClose={() => setBatchTarget(null)}
      />
    </div>
  );
}
