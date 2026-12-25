/**
 * 项目配置模块共用的确认框（解锁 / 发布 / 归档 / 删除，设计稿 §8.5）：基于 AppDialog，焦点落在「取消」上。
 * 本片随通用件一起落地，第一个调用方是版本控制页（后续切片）。
 *
 * - 点确认：onConfirm resolve 后组件自动调用 onClose 关闭；reject 则留在弹窗内展示原因（configErrorMessage 翻译）。
 * - busy（父组件给的或提交中）：拦截 Esc 与遮罩点击，两个按钮禁用。
 * - 文案由调用方按当前语言生成（title / confirmLabel / cancelLabel）。
 */
import React, { useEffect, useId, useRef, useState } from 'react';
import { AppDialog } from '../../../host/AppDialog';
import { useTheme } from '../../../host/ThemeProvider';
import { configErrorMessage } from './configErrors';
import './shared.css';
import { Button } from 'antd';


export interface ConfirmDialogProps {
  /** 是否打开。 */
  open: boolean;
  title: string;
  /** 正文：一句事实，或含受影响对象清单的节点。 */
  message?: React.ReactNode;
  confirmLabel: string;
  cancelLabel: string;
  /** danger = 破坏性 / 逆向动作（删除、归档）；primary = 推进动作（解锁、发布）。缺省 danger。 */
  tone?: 'danger' | 'primary';
  /** 父组件已知的提交中状态，与组件自己的提交中状态合并。 */
  busy?: boolean;
  /** 附加在弹窗面板上的类名（模块面板类，如 versions-dialog：弹窗排版样式按面板类作用域生效）。 */
  className?: string;
  /** 点确认：resolve 后自动关闭；reject 则留在弹窗内显示原因。 */
  onConfirm: () => void | Promise<void>;
  /** 用户关闭（取消 / Esc / 遮罩 / 右上角），以及确认成功之后。 */
  onClose: () => void;
}

export function ConfirmDialog({
  open,
  title,
  message,
  confirmLabel,
  cancelLabel,
  tone = 'danger',
  busy = false,
  className,
  onConfirm,
  onClose,
}: ConfirmDialogProps): JSX.Element | null {
  const { language } = useTheme();
  const [running, setRunning] = useState(false);
  const [failure, setFailure] = useState<string | null>(null);
  const errorId = useId();
  // 提交途中父组件一重渲染就会换掉回调与 busy：以 ref 取最新值，提交状态不被重置。
  const onConfirmRef = useRef(onConfirm);
  const onCloseRef = useRef(onClose);
  onConfirmRef.current = onConfirm;
  onCloseRef.current = onClose;

  // 只在「打开」时重置，不在提交过程中清掉提交中状态与错误提示。
  useEffect(() => {
    if (open) {
      setRunning(false);
      setFailure(null);
    }
  }, [open]);

  const isBusy = busy || running;

  const confirm = async () => {
    if (isBusy) return;
    setRunning(true);
    setFailure(null);
    let succeeded = false;
    try {
      await onConfirmRef.current();
      succeeded = true;
    } catch (err) {
      setFailure(configErrorMessage(err, language));
    } finally {
      setRunning(false);
    }
    if (succeeded) onCloseRef.current();
  };

  const cancel = () => {
    if (!isBusy) onCloseRef.current();
  };

  return (
    <AppDialog
      open={open}
      onClose={cancel}
      title={title}
      size="sm"
      busy={isBusy}
      className={className}
      footer={
        <>
          <Button htmlType="button" className="btn" onClick={cancel} disabled={isBusy} data-autofocus>
            {cancelLabel}
          </Button>
          <Button
            htmlType="button"
            className={tone === 'primary' ? 'btn btn-primary' : 'btn btn-danger'}
            onClick={() => void confirm()}
            disabled={isBusy}
            aria-describedby={failure ? errorId : undefined}
           type="primary" danger>
            {running ? `${confirmLabel}…` : confirmLabel}
          </Button>
        </>
      }
    >
      {message !== undefined && message !== null ? <div className="dialog-text dialog-text--wrap">{message}</div> : null}
      {failure ? (
        <div className="callout callout--danger pc-dialog-alert" id={errorId} role="alert">
          <span>{failure}</span>
        </div>
      ) : null}
    </AppDialog>
  );
}
