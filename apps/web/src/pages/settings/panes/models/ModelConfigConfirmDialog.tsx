import { AppDialog } from '../../../../host/AppDialog';
import { useTheme } from '../../../../host/ThemeProvider';
import { shellCopy } from '../../../../host/i18n';

export interface ModelConfigConfirmDialogProps {
  open: boolean;
  title: string;
  description: string;
  detail?: string;
  confirmLabel: string;
  /** 停用 / 重置等破坏性动作使用 danger 按钮。 */
  tone?: 'primary' | 'danger';
  /** 服务商下还有模型时删除按钮禁用（服务端也会回 409，前端先拦一次）。 */
  confirmDisabled?: boolean;
  busy?: boolean;
  busyLabel?: string;
  error?: string | null;
  onConfirm: () => void;
  onClose: () => void;
}

/** 写操作二次确认（复用 theme.css 的 .modal 体系），提交中禁止关闭。 */
export function ModelConfigConfirmDialog({
  open,
  title,
  description,
  detail,
  confirmLabel,
  tone = 'primary',
  confirmDisabled = false,
  busy = false,
  busyLabel = '处理中…',
  error,
  onConfirm,
  onClose,
}: ModelConfigConfirmDialogProps) {
  const { language } = useTheme();
  const t = shellCopy(language);

  return (
    <AppDialog
      open={open}
      onClose={onClose}
      busy={busy}
      size="sm"
      title={title}
      footer={
        <>
          <button type="button" className="btn" onClick={onClose} disabled={busy} data-autofocus>
            {t.cancel}
          </button>
          <button
            type="button"
            className={tone === 'danger' ? 'btn btn-danger' : 'btn btn-primary'}
            onClick={onConfirm}
            disabled={busy || confirmDisabled}
          >
            {busy ? busyLabel : confirmLabel}
          </button>
        </>
      }
    >
      <p className="mcfg-confirm-text">{description}</p>
      {detail ? <pre className="mcfg-confirm-detail">{detail}</pre> : null}
      {error ? (
        <div className="callout callout--danger mcfg-dialog-error" role="alert">
          {error}
        </div>
      ) : null}
    </AppDialog>
  );
}