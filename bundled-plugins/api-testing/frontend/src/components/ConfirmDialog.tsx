/**
 * 确认框（对齐宿主 pages/project/shared/ConfirmDialog.tsx 的合同）：基于 AppDialog，
 * 焦点落在「取消」上；文案由调用方按当前语言生成。
 *
 * - 点确认：onConfirm resolve 后组件自动调用 onClose 关闭；reject 则留在弹窗内
 *   （与原 modal.confirm 的 onOk 拒绝语义一致，失败提示由调用方自己 Toast）。
 * - busy（父组件给的或提交中）：拦截 Esc 与遮罩点击，两个按钮禁用。
 * - 另配 useConfirmAction：把确认框包成 ask(options): Promise<boolean> 的命令式用法，
 *   供「先问一句再动手」的调用点（替代原 modal.confirm 的 Promise 包装）。
 */
import React, { useEffect, useRef, useState } from 'react';
import { Button } from 'antd';
import { AppDialog } from './AppDialog';

export interface ConfirmDialogProps {
  /** 是否打开。 */
  open: boolean;
  title: string;
  /** 正文：一句事实，或含受影响对象清单的节点。 */
  message?: React.ReactNode;
  confirmLabel: string;
  cancelLabel: string;
  /** danger = 破坏性 / 逆向动作（删除、放弃）；primary = 推进动作。缺省 danger。 */
  tone?: 'danger' | 'primary';
  /** 父组件已知的提交中状态，与组件自己的提交中状态合并。 */
  busy?: boolean;
  /** 确认按钮是否禁用（如批量删除需先勾选确认）。 */
  confirmDisabled?: boolean;
  /** 点确认：resolve 后自动关闭；reject 则留在弹窗内。 */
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
  confirmDisabled = false,
  onConfirm,
  onClose,
}: ConfirmDialogProps): JSX.Element {
  const [running, setRunning] = useState(false);
  // 提交途中父组件一重渲染就会换掉回调：以 ref 取最新值，提交状态不被重置。
  const onConfirmRef = useRef(onConfirm);
  const onCloseRef = useRef(onClose);
  onConfirmRef.current = onConfirm;
  onCloseRef.current = onClose;

  // 只在「打开」时重置，不在提交过程中清掉提交中状态。
  useEffect(() => {
    if (open) setRunning(false);
  }, [open]);

  const isBusy = busy || running;

  const confirm = async () => {
    if (isBusy) return;
    setRunning(true);
    let succeeded = false;
    try {
      await onConfirmRef.current();
      succeeded = true;
    } catch {
      // 留在弹窗内：与原 modal.confirm 的 onOk 拒绝语义一致，提示由调用方负责。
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
      footer={
        <>
          <Button htmlType="button" onClick={cancel} disabled={isBusy} data-autofocus>
            {cancelLabel}
          </Button>
          <Button
            htmlType="button"
            type="primary"
            danger={tone === 'danger'}
            onClick={() => void confirm()}
            disabled={isBusy || confirmDisabled}
          >
            {running ? `${confirmLabel}…` : confirmLabel}
          </Button>
        </>
      }
    >
      {message !== undefined && message !== null ? <div>{message}</div> : null}
    </AppDialog>
  );
}

export interface ConfirmActionOptions {
  title: string;
  /** 正文：一句事实，或含受影响对象清单的节点。 */
  message?: React.ReactNode;
  confirmLabel: string;
  cancelLabel: string;
  /** danger = 破坏性 / 逆向动作；primary = 推进动作。缺省 danger。 */
  tone?: 'danger' | 'primary';
}

export interface ConfirmActionHandle {
  /** 渲染在组件树里的确认框节点（每次 ask 都复用同一实例）。 */
  dialog: JSX.Element;
  /** ask 在用户点确认时 resolve(true)、取消 / Esc / 遮罩时 resolve(false)。 */
  ask: (options: ConfirmActionOptions) => Promise<boolean>;
}

export function useConfirmAction(): ConfirmActionHandle {
  const [pending, setPending] = useState<
    (ConfirmActionOptions & { resolve: (ok: boolean) => void }) | null
  >(null);

  const ask = React.useCallback((options: ConfirmActionOptions) => {
    return new Promise<boolean>((resolve) => {
      setPending({ ...options, resolve });
    });
  }, []);

  const settle = (ok: boolean) => {
    pending?.resolve(ok);
    setPending(null);
  };

  const dialog = (
    <ConfirmDialog
      open={pending !== null}
      title={pending?.title ?? ''}
      message={pending?.message}
      confirmLabel={pending?.confirmLabel ?? ''}
      cancelLabel={pending?.cancelLabel ?? ''}
      tone={pending?.tone}
      onConfirm={() => settle(true)}
      onClose={() => settle(false)}
    />
  );

  return { dialog, ask };
}
