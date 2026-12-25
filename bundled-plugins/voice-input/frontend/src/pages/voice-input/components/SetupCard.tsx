import { Button, Progress } from 'antd';
import type { Copy } from '../../../i18n';
import type { HostSetupStatus, VoiceStatus } from '../../../types';

interface SetupCardProps {
  status: VoiceStatus;
  setup: HostSetupStatus | null;
  /** Which phase the card renders: installing, downloading or failed. */
  phase: 'installing' | 'downloading' | 'failed';
  t: Copy;
  onRetry: () => void;
}

/** Auto-provisioning banner shown while sherpa-onnx / the model are not ready. */
export function SetupCard({ status, setup, phase, t, onRetry }: SetupCardProps) {
  const dl = status.sensevoice?.download || {};
  let title = t.autoSetupFailedTitle;
  let desc = setup?.error || dl.error || setup?.message || t.depMissing;
  let percent = 0;
  if (phase === 'installing') {
    title = t.autoSetupInstallingTitle;
    desc = setup?.message || t.autoSetupInstallingDesc;
    percent = 30;
  } else if (phase === 'downloading') {
    title = t.autoSetupDownloadingTitle;
    desc = dl.message || setup?.message || '';
    percent = Math.max(10, Number(dl.percent || 15));
  }
  return (
    <section className="vi-setup-card" role="status" aria-live="polite">
      <div className="vi-setup-row">
        <div className="vi-setup-copy">
          <div className="vi-setup-title" data-testid="setup-title">{title}</div>
          <div className="vi-setup-desc">{desc}</div>
        </div>
        {phase === 'failed' ? (
          <Button type="primary" onClick={onRetry} data-testid="btn-retry-setup">
            {t.autoSetupRetryBtn}
          </Button>
        ) : null}
      </div>
      <Progress percent={percent} showInfo={false} className="vi-setup-progress" />
    </section>
  );
}