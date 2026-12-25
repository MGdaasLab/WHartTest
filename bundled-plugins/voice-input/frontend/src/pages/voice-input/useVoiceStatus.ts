import { useCallback, useEffect, useRef, useState } from 'react';
import { fetchSetupStatus, invokeAction, retrySetup } from '../../api';
import { errMsg } from '../../api';
import type {
  HostSetupStatus,
  SenseVoiceDependency,
  SenseVoiceDownload,
  SenseVoiceModel,
  VoiceStatus,
} from '../../types';

export type BannerTone = 'info' | 'success' | 'error';

export interface Banner {
  text: string;
  tone: BannerTone;
}

interface SetupSnapshot {
  status: VoiceStatus | null;
  setup: HostSetupStatus | null;
}

function asRecord(value: unknown): Record<string, unknown> | null {
  return value && typeof value === 'object' && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : null;
}

/**
 * Worker status + host auto-provisioning state, including the 1.4 s poll that
 * tracks sherpa-onnx installation and model downloads until they settle.
 */
export function useVoiceStatus() {
  const [status, setStatus] = useState<VoiceStatus | null>(null);
  const [setup, setSetup] = useState<HostSetupStatus | null>(null);
  const [banner, setBannerState] = useState<Banner | null>(null);
  const autoProvisioningRef = useRef(false);
  const completionCopyRef = useRef<string>('');

  const setBanner = useCallback((text: string, tone: BannerTone = 'info') => {
    setBannerState(text ? { text, tone } : null);
  }, []);

  const refreshStatus = useCallback(async () => {
    try {
      const [nextStatus, nextSetup] = await Promise.all([
        invokeAction<VoiceStatus>('status', 'GET'),
        fetchSetupStatus().catch(() => null),
      ]);
      setStatus(nextStatus);
      if (nextSetup) setSetup(nextSetup);
    } catch (e) {
      setBanner(errMsg(e), 'error');
    }
  }, [setBanner]);

  /** Persist a config patch; the worker replies with the fresh status snapshot. */
  const saveConfigPatch = useCallback(
    async (patch: Record<string, unknown>, successMessage?: string): Promise<VoiceStatus | null> => {
      try {
        const res = await invokeAction<VoiceStatus>('config/update', 'POST', patch, 20000);
        if (res && res.ok === false) {
          setBanner(String((res as { message?: string }).message || ''), 'error');
          return null;
        }
        setStatus(res);
        if (successMessage) setBanner(successMessage, 'success');
        return res;
      } catch (e) {
        setBanner(errMsg(e), 'error');
        return null;
      }
    },
    [setBanner],
  );

  const handleRetrySetup = useCallback(async () => {
    try {
      const res = await retrySetup();
      if (res && res.setup) setSetup(res.setup);
      await refreshStatus();
    } catch (e) {
      setBanner(errMsg(e), 'error');
    }
  }, [refreshStatus, setBanner]);

  const handleDownloadModel = useCallback(
    async (customUrl?: string): Promise<boolean> => {
      try {
        const res = await invokeAction<{ ok?: boolean; job?: SenseVoiceDownload }>('model/download', 'POST',
          customUrl ? { url: customUrl } : {},
        );
        if (res && res.ok === false) {
          setBanner(String((res as { message?: string }).message || ''), 'error');
          return false;
        }
        // Show the freshly started job immediately; the poll keeps it fresh afterwards.
        setStatus((prev) =>
          prev
            ? {
                ...prev,
                sensevoice: {
                  ...prev.sensevoice,
                  download: res.job || { state: 'downloading', percent: 0 },
                },
              }
            : prev,
        );
        return true;
      } catch (e) {
        setBanner(errMsg(e), 'error');
        return false;
      }
    },
    [setBanner],
  );

  const handleDeleteModel = useCallback(async (): Promise<boolean> => {
    try {
      const res = await invokeAction('model/delete', 'POST', {});
      if (res && (res as { ok?: boolean }).ok === false) {
        setBanner(String((res as { message?: string }).message || ''), 'error');
        return false;
      }
      await refreshStatus();
      return true;
    } catch (e) {
      setBanner(errMsg(e), 'error');
      return false;
    }
  }, [refreshStatus, setBanner]);

  const handleTestProvider = useCallback(
    async (provider: string): Promise<{ ok: boolean; message: string }> => {
      try {
        const res = await invokeAction<{ ok?: boolean; message?: string }>('provider/test', 'POST',
          { provider },
          15000,
        );
        const ok = Boolean(res && res.ok !== false);
        const message = String(res?.message || '');
        setBanner(message, ok ? 'success' : 'error');
        return { ok, message };
      } catch (e) {
        const message = errMsg(e);
        setBanner(message, 'error');
        return { ok: false, message };
      }
    },
    [setBanner],
  );

  const sv = status?.sensevoice;
  const dl = sv?.download || {};
  const dep = sv?.dependency || {};
  const model = sv?.model || {};
  const setupState = setup?.state || 'idle';
  const isHostInstalling = setupState === 'installing';
  const isHostInit = setupState === 'initializing';
  const isDlActive = dl.state === 'downloading' || dl.state === 'extracting';
  const svNeeded = Boolean(status?.enabled && status?.activeProvider === 'sensevoice');
  const hasFailure =
    svNeeded &&
    (setupState === 'failed' ||
      setupState === 'skipped' ||
      dl.state === 'error' ||
      (!dep.installed && setupState !== 'installing') ||
      (!model.ready && !isDlActive && !isHostInstalling && !isHostInit));
  const setupActive = svNeeded && (isHostInstalling || isDlActive || isHostInit || hasFailure);

  // Completed banner: auto-provisioning ran and the environment is now fully ready.
  useEffect(() => {
    if (setupActive) {
      autoProvisioningRef.current = true;
      return;
    }
    if (autoProvisioningRef.current && dep.installed && model.ready) {
      autoProvisioningRef.current = false;
      if (completionCopyRef.current) setBanner(completionCopyRef.current, 'success');
    }
  }, [setupActive, dep.installed, model.ready, setBanner]);

  /** Provide the completion banner text without coupling the effect to i18n changes. */
  const setCompletionMessage = useCallback((text: string) => {
    completionCopyRef.current = text;
  }, []);

  // Poll setup + model status while any provisioning job is running; a settled state
  // triggers one final full refresh (fresh dependency/model pills, component statuses).
  useEffect(() => {
    if (!setupActive) return undefined;
    let cancelled = false;
    const timer = window.setInterval(async () => {
      try {
        const [nextSetup, res] = await Promise.all([
          fetchSetupStatus().catch(() => null),
          invokeAction<Record<string, unknown>>('model/status', 'GET').catch(() => null),
        ]);
        if (cancelled) return;
        if (nextSetup) setSetup(nextSetup);
        const payload = asRecord(res);
        if (payload) {
          setStatus((prev) =>
            prev
              ? {
                  ...prev,
                  sensevoice: {
                    ...prev.sensevoice,
                    download:
                      (payload.download as SenseVoiceDownload | undefined) ?? prev.sensevoice?.download,
                    model:
                      (payload.model as SenseVoiceModel | undefined) ?? prev.sensevoice?.model,
                    dependency:
                      (payload.dependency as SenseVoiceDependency | undefined) ?? prev.sensevoice?.dependency,
                  },
                }
              : prev,
          );
        }      } catch {
        /* transient poll errors are ignored; the next tick retries */
      }
    }, 1400);
    return () => {
      cancelled = true;
      window.clearInterval(timer);
    };
  }, [setupActive]);

  // A settled poll means the environment changed: pull a full fresh status once.
  const settledRef = useRef(false);
  useEffect(() => {
    if (!setupActive) {
      if (settledRef.current) {
        settledRef.current = false;
        void refreshStatus();
      }
      return;
    }
    settledRef.current = true;
  }, [setupActive, refreshStatus]);

  return {
    status,
    setup,
    banner,
    setBanner,
    refreshStatus,
    saveConfigPatch,
    handleRetrySetup,
    handleDownloadModel,
    handleDeleteModel,
    handleTestProvider,
    setupActive,
    setCompletionMessage,
  };
}