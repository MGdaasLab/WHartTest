import { useState } from 'react';
import type { ReactNode } from 'react';
import { Button, Checkbox } from 'antd';
import { AppDialog } from '../../../components/AppDialog';
import { useHost } from '../../../hooks/useHost';

export interface ConfirmOptions {
  title: string;
  message: ReactNode;
  actionLabel?: string;
  requireAck?: boolean;
  ackLabel?: string;
  onConfirm: () => void | Promise<void>;
}

export function useConfirmDialog() {
  const host = useHost();
  const [state, setState] = useState<ConfirmOptions | null>(null);
  const [ack, setAck] = useState(false);
  const [busy, setBusy] = useState(false);

  const confirm = (options: ConfirmOptions) => {
    setAck(false);
    setState(options);
  };

  const close = () => {
    if (busy) return;
    setState(null);
    setAck(false);
  };

  const handleOk = async () => {
    if (!state) return;
    if (state.requireAck && !ack) return;
    setBusy(true);
    try {
      await state.onConfirm();
      setState(null);
      setAck(false);
    } finally {
      setBusy(false);
    }
  };

  const dialog = state ? (
    <AppDialog
      open
      title={state.title}
      size="sm"
      busy={busy}
      onClose={close}
      footer={
        <>
          <Button onClick={close} disabled={busy} data-autofocus>{host.t.cancel}</Button>
          <Button
            type="primary"
            danger={Boolean(state.requireAck)}
            loading={busy}
            disabled={Boolean(state.requireAck) && !ack}
            onClick={() => void handleOk()}
          >
            {state.actionLabel}
          </Button>
        </>
      }
    >
      <div>{state.message}</div>
      {state.requireAck ? (
        <div style={{ marginTop: 12 }}>
          <Checkbox checked={ack} onChange={(e) => setAck(e.target.checked)}>
            {state.ackLabel}
          </Checkbox>
        </div>
      ) : null}
    </AppDialog>
  ) : null;

  return { confirm, dialog };
}
