/** 工具审批页的通用状态件：骨架屏、空态、错误重试、结果提示、保存前二次确认。 */
import { useTheme, type Language } from '../../../../host';
import { AppDialog } from '../../../../host/AppDialog';
import type { ApprovalChange } from './ToolApproval.hooks';
import { Button, type TableProps } from 'antd';
import { AppTable as Table } from "../../../../components/table";
import { EmptyData } from '../../../../components/empty';

const SKELETON_COLUMNS: NonNullable<TableProps<number>['columns']> = Array.from(
  { length: 5 },
  (_, cell) => ({
    key: `cell-${cell}`,
    render: () => <span className="skeleton ta-skeleton-line" style={{ width: cell === 0 ? '64%' : '46%' }} />,
  }),
);


const COPY: Record<
  Language,
  {
    loadingAria: string;
    loadFailedTitle: string;
    retry: string;
    dismissAria: string;
    confirmTitle: string;
    close: string;
    confirmDesc: (n: number) => string;
    cancel: string;
    saving: string;
    confirmSave: string;
    fullAccessTitle: string;
    fullAccessDesc: string;
    fullAccessCancel: string;
    fullAccessConfirm: string;
  }
> = {
  zh: {
    loadingAria: '审批策略加载中',
    loadFailedTitle: '审批策略加载失败',
    retry: '重试',
    dismissAria: '关闭提示',
    confirmTitle: '保存审批策略',
    close: '关闭',
    confirmDesc: (n) => `策略保存后对新发起的工具调用立即生效，共 ${n} 项变更：`,
    cancel: '取消',
    saving: '保存中…',
    confirmSave: '确认保存',
    fullAccessTitle: '启用完全权限？',
    fullAccessDesc:
      '切换后，未单独设置规则的工具调用都会自动放行，不再等待人工确认。高风险操作可能造成不可逆影响，请确认仅在可信环境中使用。',
    fullAccessCancel: '取消',
    fullAccessConfirm: '确认启用',
  },
  en: {
    loadingAria: 'Loading approval policy',
    loadFailedTitle: 'Failed to load approval policy',
    retry: 'Retry',
    dismissAria: 'Dismiss notice',
    confirmTitle: 'Save Approval Policy',
    close: 'Close',
    confirmDesc: (n) => `Changes take effect immediately on new tool calls (${n} updates):`,
    cancel: 'Cancel',
    saving: 'Saving…',
    confirmSave: 'Save Changes',
    fullAccessTitle: 'Enable full access?',
    fullAccessDesc:
      'Tools without an explicit rule will run automatically without waiting for approval. High-risk actions can be irreversible—only enable this in a trusted environment.',
    fullAccessCancel: 'Cancel',
    fullAccessConfirm: 'Enable full access',
  },
};

export function ToolApprovalSkeleton() {
  const { language } = useTheme();
  const copy = COPY[language];
  return (
    <div className="ta-body" aria-busy="true" aria-label={copy.loadingAria}>
      <div className="ta-policy-bar" aria-hidden="true">
        <span className="skeleton ta-skeleton-line ta-skeleton-select" />
        <span className="skeleton ta-skeleton-line ta-skeleton-desc" />
      </div>
      <div className="ta-overview" aria-hidden="true">
        <span className="skeleton ta-skeleton-line" style={{ width: '30%' }} />
        <span className="skeleton ta-skeleton-bar" />
        <span className="skeleton ta-skeleton-line" style={{ width: '52%' }} />
      </div>
      <div className="panel">
        <div className="ta-table-wrap">
          <Table<number>
            className="table table--auto ta-table"
            rowKey={(row) => `row-${row}`}
            columns={SKELETON_COLUMNS}
            dataSource={[0, 1, 2, 3]}
            pagination={false}
            showHeader={false}
            tableLayout="fixed"
            onRow={() => ({ 'aria-hidden': true })}
          />
        </div>
      </div>
    </div>
  );
}

export function ToolApprovalEmpty({
  title,
  desc,
  action,
}: {
  title: string;
  desc?: string;
  action?: React.ReactNode;
}) {
  return (
    <div className="panel">
      <EmptyData variant="plain" title={title} description={desc}>
        {action}
      </EmptyData>
    </div>
  );
}

export function ToolApprovalErrorState({ message, onRetry }: { message: string; onRetry: () => void }) {
  const { language } = useTheme();
  const copy = COPY[language];
  return (
    <div className="panel">
      <div className="empty" role="alert">
        <div className="empty-title">{copy.loadFailedTitle}</div>
        <div className="empty-desc">{message}</div>
        <Button htmlType="button" className="btn btn-sm" onClick={onRetry} size="small">
          {copy.retry}
        </Button>
      </div>
    </div>
  );
}

export type ToolApprovalNoticeTone = 'success' | 'danger' | 'info';

export interface ToolApprovalNoticeState {
  tone: ToolApprovalNoticeTone;
  text: string;
  details?: string[];
}

export function ToolApprovalNotice({
  notice,
  onDismiss,
}: {
  notice: ToolApprovalNoticeState;
  onDismiss: () => void;
}) {
  const { language } = useTheme();
  const copy = COPY[language];
  const className =
    notice.tone === 'danger'
      ? 'callout callout--danger ta-notice'
      : notice.tone === 'success'
        ? 'callout ta-notice ta-notice--success'
        : 'callout ta-notice';
  return (
    <div className={className} role={notice.tone === 'danger' ? 'alert' : 'status'}>
      <div className="ta-notice-body">
        <span>{notice.text}</span>
        {notice.details && notice.details.length > 0 ? (
          <ul className="ta-notice-list">
            {notice.details.map((detail) => (
              <li key={detail}>{detail}</li>
            ))}
          </ul>
        ) : null}
      </div>
      <Button htmlType="button" className="ta-notice-close" onClick={onDismiss} aria-label={copy.dismissAria}>
        ×
      </Button>
    </div>
  );
}

export function ApprovalConfirmDialog({
  changes,
  busy,
  error,
  onCancel,
  onConfirm,
}: {
  changes: ApprovalChange[];
  busy: boolean;
  error: string | null;
  onCancel: () => void;
  onConfirm: () => void;
}) {
  const { language } = useTheme();
  const copy = COPY[language];
  return (
    <AppDialog
      open
      onClose={onCancel}
      busy={busy}
      size="sm"
      title={copy.confirmTitle}
      footer={
        <>
          <Button htmlType="button" className="btn" onClick={onCancel} disabled={busy} data-autofocus>
            {copy.cancel}
          </Button>
          <Button htmlType="button" className="btn btn-primary" onClick={onConfirm} disabled={busy} type="primary">
            {busy ? copy.saving : copy.confirmSave}
          </Button>
        </>
      }
    >
      <p className="ta-confirm-text">{copy.confirmDesc(changes.length)}</p>
      <ul className="ta-confirm-list">
        {changes.map((change) => (
          <li key={`${change.label}-${change.from}-${change.to}`}>
            <span className="ta-confirm-label">{change.label}</span>
            <span className="ta-confirm-from">{change.from}</span>
            <span className="ta-confirm-arrow">→</span>
            <span className="ta-confirm-to">{change.to}</span>
          </li>
        ))}
      </ul>
      {error ? (
        <div className="ta-form-error" role="alert">
          {error}
        </div>
      ) : null}
    </AppDialog>
  );
}

/** 默认策略切到「完全权限」前的确认弹窗：取消保持原策略，确认后才写入草稿。 */
export function FullAccessConfirmDialog({
  onCancel,
  onConfirm,
}: {
  onCancel: () => void;
  onConfirm: () => void;
}) {
  const { language } = useTheme();
  const copy = COPY[language];
  return (
    <AppDialog
      open
      onClose={onCancel}
      size="sm"
      title={copy.fullAccessTitle}
      footer={
        <>
          <Button htmlType="button" className="btn" onClick={onCancel} data-autofocus>
            {copy.fullAccessCancel}
          </Button>
          <Button
            htmlType="button"
            className="btn btn-danger"
            onClick={onConfirm}
            type="primary"
            danger
          >
            {copy.fullAccessConfirm}
          </Button>
        </>
      }
    >
      <p className="ta-confirm-text">{copy.fullAccessDesc}</p>
    </AppDialog>
  );
}
