import { useEffect, useState } from 'react';
import { Alert } from 'antd';
import { AppDialog } from '../components/AppDialog';
import { artifactDataUrl, errorMessage } from '../api';
import { useHost } from '../hooks/useHost';
import type { LightboxProps } from './contracts';

/** Global screenshot lightbox: artifacts/get → data URL; shows loading / error states. */
export function Lightbox({ artifactId, onClose }: LightboxProps) {
  const host = useHost();
  const copy = host.t;
  const [src, setSrc] = useState('');
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<unknown>(null);

  useEffect(() => {
    if (!artifactId) {
      setSrc('');
      setError(null);
      setLoading(false);
      return undefined;
    }
    let cancelled = false;
    setSrc('');
    setError(null);
    setLoading(true);
    void (async () => {
      try {
        const url = await artifactDataUrl(artifactId);
        if (cancelled) return;
        setSrc(url);
      } catch (err) {
        if (cancelled) return;
        setError(err);
      } finally {
        if (!cancelled) setLoading(false);
      }
    })();
    return () => { cancelled = true; };
  }, [artifactId]);

  return (
    <AppDialog
      open={Boolean(artifactId)}
      title={copy.shotTitle}
      footer={null}
      onClose={onClose}
      size="lg"
    >
      {loading ? (
        <div className="ua-view-state" role="status">{copy.loading}</div>
      ) : error ? (
        <Alert type="error" showIcon title={errorMessage(error, host.lang)} />
      ) : src ? (
        <img className="ua-shot-img" src={src} alt={copy.shotTitle} />
      ) : null}
    </AppDialog>
  );
}
