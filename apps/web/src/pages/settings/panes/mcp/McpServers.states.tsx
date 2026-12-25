/** MCP 服务页的通用状态件：骨架屏、空态、错误重试、结果提示、二次确认弹窗。 */
import { useState, type ReactNode } from 'react';
import { AppDialog } from '../../../../host/AppDialog';
import { useTheme, type Language } from '../../../../host/ThemeProvider';
import { Button, type TableProps } from 'antd';
import { AppTable as Table } from "../../../../components/table";
import { EmptyData } from '../../../../components/empty';

/** 确认框固定按钮与兜底文案双语（WHTEST-2580）。 */
const CONFIRM_COPY: Record<Language, { cancel: string; busy: string; confirm: string; failed: string }> = {
  zh: { cancel: '取消', busy: '处理中…', confirm: '确认', failed: '操作失败，请稍后重试' },
  en: { cancel: 'Cancel', busy: 'Working…', confirm: 'Confirm', failed: 'Operation failed; try again later' },
};

const SKELETON_COLUMNS: NonNullable<TableProps<number>['columns']> = [
  {
    key: 'server',
    render: () => (
      <>
        <span className="skeleton mcp-skeleton-line" style={{ width: '62%' }} />
        <span className="skeleton mcp-skeleton-line" style={{ width: '40%' }} />
      </>
    ),
  },
  ...Array.from({ length: 7 }, (_, cell) => ({
    key: `cell-${cell}`,
    render: () => <span className="skeleton mcp-skeleton-line" style={{ width: cell === 6 ? '58%' : '44%' }} />,
  })),
];


export function McpTableSkeleton({ rows = 4 }: { rows?: number }) {
  return (
    <div className="panel mcp-panel">
      <div className="table-wrap">
        <Table<number>
          className="table table--auto mcp-table"
          rowKey={(row) => `row-${row}`}
          columns={SKELETON_COLUMNS}
          dataSource={Array.from({ length: rows }, (_, index) => index)}
          pagination={false}
          showHeader={false}
          tableLayout="fixed"
          onRow={() => ({ 'aria-hidden': true })}
        />
      </div>
    </div>
  );
}


export function McpEmptyState({
  title,
  desc,
  action,
  bare = false,
}: {
  title: string;
  desc?: string;
  action?: ReactNode;
  /** 已在面板内部时用 bare，避免出现嵌套边框。 */
  bare?: boolean;
}) {
  const body = (
    <EmptyData variant="plain" title={title} description={desc}>
      {action}
    </EmptyData>
  );
  return bare ? body : <div className="panel mcp-panel">{body}</div>;
}

export function McpErrorState({ message, onRetry }: { message: string; onRetry: () => void }) {
  return (
    <div className="panel mcp-panel">
      <div className="empty" role="alert">
        <div className="empty-title">数据加载失败</div>
        <div className="empty-desc">{message}</div>
        <Button htmlType="button" className="btn btn-sm" onClick={onRetry} size="small">
          重试
        </Button>
      </div>
    </div>
  );
}

export type McpNoticeTone = 'success' | 'danger' | 'info';

export interface McpConfirmSpec {
  title: string;
  description: string;
  confirmLabel?: string;
  /** 破坏性 / 敏感操作使用 danger 按钮。 */
  danger?: boolean;
  run: () => Promise<void>;
}

/** 统一弹窗骨架：委托 AppDialog 支持拖动、放大全屏、遮罩点击与 Esc 关闭。 */
export function McpDialog({
  open,
  title,
  size = 'md',
  busy = false,
  onClose,
  footer,
  children,
}: {
  open: boolean;
  title: string;
  size?: 'sm' | 'md' | 'lg';
  busy?: boolean;
  onClose: () => void;
  footer: ReactNode;
  children: ReactNode;
}) {
  return (
    <AppDialog open={open} title={title} size={size} busy={busy} onClose={onClose} footer={footer}>
      {children}
    </AppDialog>
  );
}

/** 写操作二次确认；执行失败保留弹窗并展示可读原因。 */
export function McpConfirmDialog({ spec, onClose }: { spec: McpConfirmSpec; onClose: () => void }) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const copy = CONFIRM_COPY[useTheme().language];

  const confirm = async () => {
    setBusy(true);
    setError(null);
    try {
      await spec.run();
      onClose();
    } catch (err) {
      setError(err instanceof Error ? err.message : copy.failed);
      setBusy(false);
    }
  };

  return (
    <McpDialog
      open
      size="sm"
      busy={busy}
      title={spec.title}
      onClose={onClose}
      footer={
        <>
          <Button htmlType="button" className="btn" onClick={onClose} disabled={busy} data-autofocus="">
            {copy.cancel}
          </Button>
          <Button
            htmlType="button"
            className={spec.danger ? 'btn btn-danger' : 'btn btn-primary'}
            onClick={() => void confirm()}
            disabled={busy}
           type="primary" danger>
            {busy ? copy.busy : spec.confirmLabel ?? copy.confirm}
          </Button>
        </>
      }
    >
      <p className="mcp-confirm-text">{spec.description}</p>
      {error ? (
        <div className="callout callout--danger mcp-dialog-alert" role="alert">
          <span>{error}</span>
        </div>
      ) : null}
    </McpDialog>
  );
}
