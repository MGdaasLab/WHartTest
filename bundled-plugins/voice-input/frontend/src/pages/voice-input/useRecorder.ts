import { useCallback, useEffect, useRef, useState } from 'react';
import { cancelAudioCapture, startAudioCapture, stopAudioCapture } from '../../api';
import { getBridge } from '../../api';
import { errMsg } from '../../api';
import type { AudioPayload } from '../../types';

export interface RecorderState {
  recording: boolean;
  level: number | null;
  durationMs: number;
}

interface UseRecorderOptions {
  autoStopOnSilence: boolean;
  silenceMs: number;
  maxDurationSec?: number;
  onStopped: (payload: AudioPayload) => void;
  onError: (message: string) => void;
}

/**
 * Host microphone bridge state machine. The host owns capture (fail-closed via
 * `audio:read`); the page only starts/stops/cancels and consumes level / stopped
 * / error events pushed over the bridge port.
 */
export function useRecorder(opts: UseRecorderOptions) {
  const [recording, setRecording] = useState(false);
  const [level, setLevel] = useState<number | null>(null);
  const [durationMs, setDurationMs] = useState(0);
  // Options and callbacks are read through refs so event handlers stay stable.
  const optsRef = useRef(opts);
  optsRef.current = opts;

  useEffect(() => {
    const bridge = getBridge();
    const off = bridge.onAudioEvent(({ topic, payload }) => {
      if (topic === 'host.audio.level') {
        setLevel(Number(payload.level || 0));
        setDurationMs(Number(payload.durationMs || 0));
        return;
      }
      if (topic === 'host.audio.stopped') {
        setRecording(false);
        setLevel(null);
        optsRef.current.onStopped(payload);
        return;
      }
      if (topic === 'host.audio.error') {
        setRecording(false);
        setLevel(null);
        optsRef.current.onError(payload.message || '');
      }
    });
    return off;
  }, []);

  const start = useCallback(async () => {
    const { autoStopOnSilence, silenceMs, maxDurationSec = 60 } = optsRef.current;
    setDurationMs(0);
    setLevel(0.05);
    try {
      await startAudioCapture({ maxDurationSec, autoStopOnSilence, silenceMs });
      setRecording(true);
      return true;
    } catch (e) {
      setLevel(null);
      throw new Error(errMsg(e));
    }
  }, []);

  const stop = useCallback(async (): Promise<AudioPayload> => {
    setRecording(false);
    setLevel(null);
    try {
      const audio = await stopAudioCapture();
      return audio || {};
    } catch (e) {
      throw new Error(errMsg(e));
    }
  }, []);

  const cancel = useCallback(async () => {
    setRecording(false);
    setLevel(null);
    setDurationMs(0);
    try {
      await cancelAudioCapture();
    } catch {
      /* cancel failures are silent, matching the legacy UI */
    }
  }, []);

  return { recording, level, durationMs, start, stop, cancel };
}
