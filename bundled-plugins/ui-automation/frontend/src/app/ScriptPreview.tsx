import { useCallback, useEffect, useRef, useState } from 'react';
import { Alert, App as AntdApp, Button, Input } from 'antd';
import { Copy, Download } from 'lucide-react';
import { downloadFile, errorMessage, write } from '../api';
import { AppDrawer, AppIcon } from '../components';
import { useHost } from '../hooks/useHost';
import type { ScriptPreviewProps } from './contracts';

interface PreviewResult {
  filename: string;
  code: string;
}

interface ZipResult {
  filename: string;
  mimeType?: string;
  contentBase64: string;
}

/** Playwright (pytest) script preview / export drawer. */
export function ScriptPreview({ opts, environmentId, onClose }: ScriptPreviewProps) {
  const host = useHost();
  const copy = host.t;
  const { message } = AntdApp.useApp();
  const [preview, setPreview] = useState<PreviewResult | null>(null);
  const [code, setCode] = useState('');
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<unknown>(null);
  const [zipBusy, setZipBusy] = useState(false);
  const aliveRef = useRef(true);

  const payload = useCallback((): Record<string, unknown> => {
    const body: Record<string, unknown> = { environmentId };
    if (opts.suiteId) body.suiteId = opts.suiteId;
    else body.caseIds = Array.isArray(opts.caseIds) ? opts.caseIds : [];
    return body;
  }, [environmentId, opts]);

  useEffect(() => {
    aliveRef.current = true;
    let cancelled = false;
    setLoading(true);
    setError(null);
    setPreview(null);
    setCode('');
    void (async () => {
      try {
        const res = await write<PreviewResult>('exports/script-preview', payload());
        // User already went back while the request was in flight: do not write back to a closed view.
        if (cancelled || !aliveRef.current) return;
        const filename = String(res?.filename || '');
        const source = String(res?.code ?? '');
        setPreview({ filename, code: source });
        setCode(source);
      } catch (err) {
        if (cancelled || !aliveRef.current) return;
        setError(err);
      } finally {
        if (!cancelled && aliveRef.current) setLoading(false);
      }
    })();
    return () => {
      cancelled = true;
      aliveRef.current = false;
    };
  }, [payload]);

  const onCopy = async () => {
    try {
      await navigator.clipboard.writeText(code);
      message.success(copy.copied);
    } catch {
      message.info(copy.copied);
    }
  };

  const onDownloadZip = async () => {
    setZipBusy(true);
    try {
      const z = await write<ZipResult>('exports/script-zip', payload());
      await downloadFile(z.filename, z.mimeType || 'application/zip', z.contentBase64);
      message.success(copy.exportDone);
    } catch (err) {
      message.error(errorMessage(err, host.lang));
    } finally {
      setZipBusy(false);
    }
  };

  const title = preview ? copy.scriptTitle + ' · ' + preview.filename : copy.scriptTitle;


  return (
    <AppDrawer open onClose={onClose} title={title} size={820} className="ua-script-drawer">
      <div className="ua-view" aria-label={copy.scriptTitle}>
        <div className="ua-view-body">
          {loading ? (
            <div className="ua-view-state" role="status">{copy.loading}</div>
          ) : error ? (
            <Alert type="error" showIcon title={errorMessage(error, host.lang)} />
          ) : (
            <div className="ua-view-inner ua-script-preview">
              <Input.TextArea
                className="ua-code-pre"
                value={code}
                onChange={(event) => setCode(event.target.value)}
                spellCheck={false}
                aria-label={copy.scriptTitle}
              />
            </div>
          )}
        </div>
        <footer className="ua-view-foot">
          <Button onClick={() => void onCopy()} disabled={!preview}>
            <AppIcon icon={Copy} size={14} />
            <span>{copy.copy}</span>
          </Button>
          <Button type="primary" onClick={() => void onDownloadZip()} loading={zipBusy} disabled={!preview} title={copy.downloadZipHint}>
            <AppIcon icon={Download} size={14} />
            <span>{copy.downloadZip}</span>
          </Button>
        </footer>
      </div>
    </AppDrawer>
  );
}
