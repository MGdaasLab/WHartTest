import type React from 'react';
import { Button, Input } from 'antd';
type TextAreaRef = React.ComponentRef<typeof Input.TextArea>;
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useComposition } from '../../host/CompositionProvider';
import type { Language } from '../../host/ThemeProvider';
import { ApiError, WRITE_SUCCEEDED_EVENT, apiRequest } from '../../lib/api';
import {
  AudioCaptureError,
  VoiceRecorderController,
  type AudioCaptureResult,
} from '../../lib/audioCapture';
import { DEFAULT_CONTINUOUS_IDLE_TIMEOUT_MS } from '../../lib/audioSilence';
import { navigate } from '../../router';
import {
  DEFAULT_VOICE_SILENCE_MS,
  MAX_VOICE_SILENCE_MS,
  MIN_VOICE_SILENCE_MS,
  evaluateSendWatchdog,
  formatRecordingDuration,
  insertTranscriptAtSelection,
  resolveVoiceComposerSlot,
  shouldBlockVoiceResumeForDraft,
  shouldPauseListeningWhenSending,
  shouldStopVoiceOnSessionChange,
  type VoiceComposerSlotConfig,
  type VoiceComposerSurface,
  type VoicePhase,
} from './chatComposerVoice';
import './ChatComposerVoiceAction.css';
import { Mic, MicOff } from 'lucide-react';


interface VoiceCopy {
  micTitle: string;
  micAria: string;
  stopTitle: string;
  stopAria: string;
  endVoiceTitle: string;
  endVoiceBtnAria: string;
  recordingStatus: string;
  waitingSpeechAutoSend: string;
  waitingSpeechAutoStop: string;
  listeningAutoSend: string;
  listeningAutoStop: string;
  continuousWaitingSpeech: string;
  continuousListening: string;
  continuousWaitingReply: string;
  continuousEmptyRetry: string;
  continuousEmptyStopped: string;
  continuousIdleStopped: string;
  doneLabel: string;
  doneAria: string;
  sendNowLabel: string;
  sendNowAria: string;
  cancelLabel: string;
  cancelAria: string;
  endVoiceLabel: string;
  endVoiceAria: string;
  transcribing: string;
  transcribingAndSending: string;
  noSpeechStopped: string;
  emptyResult: string;
  configureLabel: string;
  retrySetupLabel: string;
  retryingSetup: string;
  installingInBg: string;
  downloadingModelInBg: (percent?: number) => string;
  dismissAria: string;
  errors: Record<
    'MIC_UNSUPPORTED' | 'MIC_PERMISSION_DENIED' | 'MIC_NOT_FOUND' | 'MIC_BUSY' | 'AUDIO_EMPTY' | 'CAPTURE_FAILED' | 'TRANSCRIBE_FAILED',
    string
  >;
}

const VOICE_COPY: Record<Language, VoiceCopy> = {
  zh: {
    micTitle: '语音输入',
    micAria: '开始语音输入',
    stopTitle: '停止录音并转写',
    stopAria: '停止录音并转写',
    endVoiceTitle: '结束持续语音对话',
    endVoiceBtnAria: '结束持续语音对话',
    recordingStatus: '正在录音',
    waitingSpeechAutoSend: '请开始讲话，说完停顿自动发送…',
    waitingSpeechAutoStop: '请开始讲话，说完停顿自动转写…',
    listeningAutoSend: '正在聆听，停止讲话后自动发送…',
    listeningAutoStop: '正在聆听，停止讲话后自动转写…',
    continuousWaitingSpeech: '语音持续对话中 · 请开始讲话，说完自动发送…',
    continuousListening: '语音持续对话中 · 正在聆听，停顿后自动发送…',
    continuousWaitingReply: '语音持续对话中 · 等待回复完成后自动继续聆听…',
    continuousEmptyRetry: '未识别到语音，继续聆听…',
    continuousEmptyStopped: '连续多次未识别到有效语音，已结束语音对话',
    continuousIdleStopped: '长时间未说话，已自动结束语音对话',
    doneLabel: '完成',
    doneAria: '完成录音并转写',
    sendNowLabel: '立即发送',
    sendNowAria: '立即结束当前讲话并发送',
    cancelLabel: '取消',
    cancelAria: '取消本次录音',
    endVoiceLabel: '结束对话',
    endVoiceAria: '结束持续语音对话',
    transcribing: '正在将语音转为文字…',
    transcribingAndSending: '正在转写并发送…',
    noSpeechStopped: '未检测到说话，已自动停止录音',
    emptyResult: '未识别到有效语音内容',
    configureLabel: '前往配置',
    retrySetupLabel: '自动安装',
    retryingSetup: '正在触发自动安装依赖与模型…',
    installingInBg: '语音输入正在后台自动安装运行依赖与模型，完成后即可使用…',
    downloadingModelInBg: (percent?: number) =>
      typeof percent === 'number' && percent > 0
        ? `正在后台自动下载 SenseVoice 模型（${percent}%），完成后即可录音…`
        : '正在后台自动下载 SenseVoice 模型，完成后即可录音…',
    dismissAria: '关闭语音提示',
    errors: {
      MIC_UNSUPPORTED: '当前浏览器或非安全上下文不支持麦克风采集（请使用 HTTPS 或 localhost）',
      MIC_PERMISSION_DENIED: '麦克风权限被拒绝，请在浏览器地址栏允许麦克风访问后重试',
      MIC_NOT_FOUND: '未检测到可用麦克风设备',
      MIC_BUSY: '麦克风正被其他应用占用，无法采集',
      AUDIO_EMPTY: '录音时间过短或未采集到有效音频',
      CAPTURE_FAILED: '录音采集失败，请重试',
      TRANSCRIBE_FAILED: '语音转写失败，请检查语音识别配置',
    },
  },
  en: {
    micTitle: 'Voice input',
    micAria: 'Start voice input',
    stopTitle: 'Stop recording and transcribe',
    stopAria: 'Stop recording and transcribe',
    endVoiceTitle: 'End continuous voice chat',
    endVoiceBtnAria: 'End continuous voice chat',
    recordingStatus: 'Recording',
    waitingSpeechAutoSend: 'Speak now — sends automatically when you pause…',
    waitingSpeechAutoStop: 'Speak now — transcribes automatically when you pause…',
    listeningAutoSend: 'Listening — will send when you stop speaking…',
    listeningAutoStop: 'Listening — will transcribe when you stop speaking…',
    continuousWaitingSpeech: 'Voice chat active · Speak now, sends automatically…',
    continuousListening: 'Voice chat active · Listening, sends when you pause…',
    continuousWaitingReply: 'Voice chat active · Waiting for reply to resume listening…',
    continuousEmptyRetry: 'No speech detected, still listening…',
    continuousEmptyStopped: 'No speech recognized repeatedly — voice chat ended',
    continuousIdleStopped: 'Idle timeout — voice chat ended',
    doneLabel: 'Done',
    doneAria: 'Finish recording and transcribe',
    sendNowLabel: 'Send now',
    sendNowAria: 'Finish current utterance and send immediately',
    cancelLabel: 'Cancel',
    cancelAria: 'Cancel voice recording',
    endVoiceLabel: 'End voice chat',
    endVoiceAria: 'End continuous voice chat',
    transcribing: 'Transcribing speech to text…',
    transcribingAndSending: 'Transcribing and sending…',
    noSpeechStopped: 'No speech detected — recording stopped',
    emptyResult: 'No speech detected in the recording',
    configureLabel: 'Configure',
    retrySetupLabel: 'Auto-install',
    retryingSetup: 'Starting automatic dependency & model installation…',
    installingInBg: 'Voice dependencies and model are installing in background. Try again shortly…',
    downloadingModelInBg: (percent?: number) =>
      typeof percent === 'number' && percent > 0
        ? `Downloading SenseVoice model in background (${percent}%). Try again shortly…`
        : 'Downloading SenseVoice model in background. Try again shortly…',
    dismissAria: 'Dismiss voice notice',
    errors: {
      MIC_UNSUPPORTED: 'Microphone capture is unavailable in this browser or context (requires HTTPS or localhost)',
      MIC_PERMISSION_DENIED: 'Microphone permission was denied. Allow microphone access in your browser and try again.',
      MIC_NOT_FOUND: 'No microphone device found',
      MIC_BUSY: 'Microphone is busy or unavailable',
      AUDIO_EMPTY: 'Recording was too short or empty',
      CAPTURE_FAILED: 'Microphone capture failed',
      TRANSCRIBE_FAILED: 'Transcription failed. Check voice input configuration.',
    },
  },
};

interface VoiceNoticeState {
  tone: 'info' | 'recording' | 'waiting' | 'error';
  message: string;
  needsSetup?: boolean;
  canRetrySetup?: boolean;
}

interface PluginStatusResponse {
  enabled?: boolean;
  composerEnabled?: boolean;
  composer?: {
    autoStopOnSilence?: boolean;
    silenceMs?: number;
    autoSend?: boolean;
    continuous?: boolean;
  };
  sensevoice?: {
    download?: {
      state?: string;
      percent?: number;
    };
  };
}

interface PluginSetupStatusResponse {
  state?: string;
  message?: string;
  error?: string;
}

interface TranscribeResponse {
  ok?: boolean;
  text?: string;
  code?: string;
  message?: string;
  needsSetup?: boolean;
}

export interface ChatComposerVoiceController {
  visible: boolean;
  starting: boolean;
  recording: boolean;
  transcribing: boolean;
  continuousActive: boolean;
  waitingReply: boolean;
  level: number;
  elapsedMs: number;
  maxDurationMs: number;
  notice: VoiceNoticeState | null;
  slot: VoiceComposerSlotConfig | null;
  disabled: boolean;
  language: Language;
  toggleRecording: () => void;
  stopAndTranscribe: () => void;
  cancelRecording: () => void;
  stopContinuous: () => void;
  retrySetup: () => void;
  dismissNotice: () => void;
}

export function useChatComposerVoice({
  surface,
  sessionId = null,
  sessionSwitchSeq,
  textareaRef,
  value,
  onChange,
  canAutoSend = false,
  onAutoSend,
  sending = false,
  creatingSession = false,
  disabled,
  language,
}: {
  surface?: VoiceComposerSurface;
  sessionId?: string | null;
  sessionSwitchSeq?: number;
  textareaRef: React.RefObject<TextAreaRef | null>;
  value: string;
  onChange: (nextValue: string) => void;
  canAutoSend?: boolean;
  onAutoSend?: (text: string) => void | boolean | Promise<unknown>;
  sending?: boolean;
  creatingSession?: boolean;
  disabled?: boolean;
  language: Language;
}): ChatComposerVoiceController {
  const { composition, can } = useComposition();
  const slot = useMemo(
    () => resolveVoiceComposerSlot(composition?.slots, surface),
    [composition?.slots, surface],
  );
  const effectiveSending = Boolean(sending || creatingSession);

  const [composerEnabled, setComposerEnabled] = useState(true);
  const [phase, setPhase] = useState<VoicePhase>('idle');
  const [continuousActive, setContinuousActive] = useState(false);
  const [level, setLevel] = useState(0);
  const [elapsedMs, setElapsedMs] = useState(0);
  const [maxDurationMs, setMaxDurationMs] = useState(60_000);
  const [notice, setNotice] = useState<VoiceNoticeState | null>(null);

  const recorderRef = useRef<VoiceRecorderController | null>(null);
  const mountedRef = useRef(true);
  const phaseRef = useRef<VoicePhase>('idle');
  const latestValueRef = useRef(value);
  const selectionRef = useRef<{ start: number | null; end: number | null }>({
    start: null,
    end: null,
  });
  const onChangeRef = useRef(onChange);
  const canAutoSendRef = useRef(canAutoSend);
  const onAutoSendRef = useRef(onAutoSend);
  // plugin.edit：语音入口里的插件管理动作随对话的插件工坊能力位（docs/PERMISSION-ACTIONS.md §4）。
  const canManagePluginsRef = useRef(can('plugin.edit'));
  const sendingRef = useRef(effectiveSending);
  const autoSendInFlightRef = useRef(false);
  const awaitingAutoSendFromNewSessionRef = useRef(false);
  const sessionIdRef = useRef<string | null>(sessionId ?? null);
  const prevSessionRef = useRef<{ id: string | null; switchSeq: number | undefined }>({
    id: sessionId ?? null,
    switchSeq: sessionSwitchSeq,
  });
  const continuousActiveRef = useRef(false);
  const consecutiveEmptyRef = useRef(0);
  const loopGenerationRef = useRef(0);
  const resumeTimerRef = useRef<number | null>(null);
  const sendStartTimerRef = useRef<number | null>(null);
  const startListeningRoundRef = useRef<(isContinuousSession: boolean) => void>(() => {});
  const composerPrefsRef = useRef({
    autoStopOnSilence: true,
    silenceMs: DEFAULT_VOICE_SILENCE_MS,
    autoSend: true,
    continuous: false,
  });
  const languageRef = useRef(language);

  latestValueRef.current = value;
  onChangeRef.current = onChange;
  canAutoSendRef.current = canAutoSend;
  onAutoSendRef.current = onAutoSend;
  canManagePluginsRef.current = can('plugin.edit');
  sendingRef.current = effectiveSending;
  sessionIdRef.current = sessionId ?? null;
  languageRef.current = language;

  const updatePhase = useCallback((next: VoicePhase) => {
    phaseRef.current = next;
    setPhase(next);
  }, []);

  const clearLoopTimers = useCallback(() => {
    if (resumeTimerRef.current !== null) {
      window.clearTimeout(resumeTimerRef.current);
      resumeTimerRef.current = null;
    }
    if (sendStartTimerRef.current !== null) {
      window.clearTimeout(sendStartTimerRef.current);
      sendStartTimerRef.current = null;
    }
  }, []);

  const exitContinuous = useCallback(() => {
    continuousActiveRef.current = false;
    consecutiveEmptyRef.current = 0;
    autoSendInFlightRef.current = false;
    awaitingAutoSendFromNewSessionRef.current = false;
    clearLoopTimers();
    setContinuousActive(false);
  }, [clearLoopTimers]);

  const isContinuousConfigured = useCallback(
    () =>
      Boolean(
        composerPrefsRef.current.continuous &&
          composerPrefsRef.current.autoStopOnSilence &&
          composerPrefsRef.current.autoSend &&
          onAutoSendRef.current,
      ),
    [],
  );

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      loopGenerationRef.current += 1;
      continuousActiveRef.current = false;
      clearLoopTimers();
      recorderRef.current?.cancel();
      recorderRef.current = null;
    };
  }, [clearLoopTimers]);

  // Poll lightweight plugin status once when mounted/switched and when the plugin writes config
  // so disabling "录音输入" inside the plugin settings immediately hides the composer mic icon.
  useEffect(() => {
    if (!slot) {
      setComposerEnabled(false);
      return;
    }
    setComposerEnabled(true);
    composerPrefsRef.current = {
      autoStopOnSilence: slot.autoStopOnSilence,
      silenceMs: slot.silenceMs,
      autoSend: slot.autoSend,
      continuous: slot.continuous,
    };
    if (!slot.statusAction) return;

    const statusPath = `/api/v1/x/${encodeURIComponent(slot.pluginId)}/${slot.statusAction}`;
    const pluginPrefix = `/api/v1/x/${encodeURIComponent(slot.pluginId)}/`;
    const controller = new AbortController();

    const syncStatus = () => {
      void apiRequest<PluginStatusResponse>(statusPath, {
        method: 'GET',
        signal: controller.signal,
        authRedirect: false,
      })
        .then((res) => {
          if (!mountedRef.current || controller.signal.aborted) return;
          if (res && typeof res === 'object') {
            if (res.composerEnabled === false || res.enabled === false) {
              setComposerEnabled(false);
            } else {
              setComposerEnabled(true);
            }
            if (res.composer && typeof res.composer === 'object') {
              const rawSilence = Number(res.composer.silenceMs);
              const silenceMs = Number.isFinite(rawSilence)
                ? Math.max(
                    MIN_VOICE_SILENCE_MS,
                    Math.min(MAX_VOICE_SILENCE_MS, Math.round(rawSilence)),
                  )
                : slot.silenceMs;
              composerPrefsRef.current = {
                autoStopOnSilence:
                  res.composer.autoStopOnSilence !== undefined
                    ? Boolean(res.composer.autoStopOnSilence)
                    : slot.autoStopOnSilence,
                silenceMs,
                autoSend:
                  res.composer.autoSend !== undefined
                    ? Boolean(res.composer.autoSend)
                    : slot.autoSend,
                continuous:
                  res.composer.continuous !== undefined
                    ? Boolean(res.composer.continuous)
                    : slot.continuous,
              };
            }
          }
        })
        .catch(() => {
          /* Non-fatal status probe: keep slot visible unless plugin explicitly reports disabled */
        });
    };

    syncStatus();

    const onWriteSucceeded = (event: Event) => {
      const detail = (event as CustomEvent<{ path?: string }>).detail;
      if (detail?.path && detail.path.includes(pluginPrefix)) {
        syncStatus();
      }
    };
    window.addEventListener(WRITE_SUCCEEDED_EVENT, onWriteSucceeded);
    return () => {
      controller.abort();
      window.removeEventListener(WRITE_SUCCEEDED_EVENT, onWriteSucceeded);
    };
  }, [slot]);

  const stopContinuous = useCallback(() => {
    loopGenerationRef.current += 1;
    exitContinuous();
    if (recorderRef.current) {
      const active = recorderRef.current;
      recorderRef.current = null;
      active.cancel();
    }
    updatePhase('idle');
    setLevel(0);
    setElapsedMs(0);
    setNotice(null);
  }, [exitContinuous, updatePhase]);

  // Cancel any active recording / continuous session if slot disappears or gets disabled.
  useEffect(() => {
    if (!slot || !composerEnabled) {
      stopContinuous();
    }
  }, [slot, composerEnabled, stopContinuous]);

  // End active continuous / recording session when switching chats or starting a new chat.
  useEffect(() => {
    const prev = prevSessionRef.current;
    const nextId = sessionId ?? null;
    const shouldStop = shouldStopVoiceOnSessionChange({
      previousSessionId: prev.id,
      nextSessionId: nextId,
      previousSwitchSeq: prev.switchSeq,
      nextSwitchSeq: sessionSwitchSeq,
      awaitingAutoSendFromNewSession: awaitingAutoSendFromNewSessionRef.current,
    });
    prevSessionRef.current = { id: nextId, switchSeq: sessionSwitchSeq };
    if (!shouldStop) {
      if (prev.id === null && nextId !== null && awaitingAutoSendFromNewSessionRef.current) {
        awaitingAutoSendFromNewSessionRef.current = false;
      }
      return;
    }
    stopContinuous();
  }, [sessionId, sessionSwitchSeq, stopContinuous]);

  const submitAudio = useCallback(
    async (activeSlot: VoiceComposerSlotConfig, audio: AudioCaptureResult) => {
      const copy = VOICE_COPY[languageRef.current] ?? VOICE_COPY.zh;
      if (!mountedRef.current) return;
      const gen = loopGenerationRef.current;
      const shouldAutoSendOnStart = Boolean(
        composerPrefsRef.current.autoSend && canAutoSendRef.current && onAutoSendRef.current,
      );
      updatePhase('transcribing');
      setLevel(0);
      setNotice({
        tone: 'info',
        message: shouldAutoSendOnStart ? copy.transcribingAndSending : copy.transcribing,
      });

      try {
        const res = await apiRequest<TranscribeResponse>(
          `/api/v1/x/${encodeURIComponent(activeSlot.pluginId)}/${activeSlot.transcribeAction}`,
          {
            method: 'POST',
            readOnly: true,
            json: {
              audioBase64: audio.audioBase64,
              mimeType: audio.mimeType,
              sampleRate: audio.sampleRate,
              durationMs: audio.durationMs,
              language: languageRef.current,
            },
          },
        );
        if (!mountedRef.current || gen !== loopGenerationRef.current) return;

        if (res && res.ok === false) {
          exitContinuous();
          let finalNotice: VoiceNoticeState = {
            tone: 'error',
            message: res.message?.trim() || copy.errors.TRANSCRIBE_FAILED,
            needsSetup: Boolean(res.needsSetup),
            canRetrySetup: Boolean(res.needsSetup && canManagePluginsRef.current),
          };
          if (res.code === 'dependency_missing' || res.code === 'model_not_ready') {
            try {
              const [setupSt, pluginSt] = await Promise.all([
                apiRequest<PluginSetupStatusResponse>(
                  `/api/v1/plugins/${encodeURIComponent(activeSlot.pluginId)}/setup-status`,
                  { method: 'GET', authRedirect: false },
                ).catch(() => null),
                activeSlot.statusAction
                  ? apiRequest<PluginStatusResponse>(
                      `/api/v1/x/${encodeURIComponent(activeSlot.pluginId)}/${activeSlot.statusAction}`,
                      { method: 'GET', authRedirect: false },
                    ).catch(() => null)
                  : Promise.resolve(null),
              ]);
              const dlState = pluginSt?.sensevoice?.download?.state;
              const dlPct = pluginSt?.sensevoice?.download?.percent;
              if (dlState === 'downloading' || dlState === 'extracting') {
                finalNotice = {
                  tone: 'info',
                  message: copy.downloadingModelInBg(dlPct),
                };
              } else if (setupSt?.state === 'installing' || setupSt?.state === 'initializing') {
                finalNotice = {
                  tone: 'info',
                  message: setupSt.message?.trim() || copy.installingInBg,
                };
              }
            } catch {
              /* fallback to original message */
            }
          }
          if (!mountedRef.current || gen !== loopGenerationRef.current) return;
          setNotice(finalNotice);
          updatePhase('idle');
          return;
        }

        const recognized = typeof res?.text === 'string' ? res.text.trim() : '';
        if (!recognized) {
          if (continuousActiveRef.current && isContinuousConfigured()) {
            consecutiveEmptyRef.current += 1;
            if (consecutiveEmptyRef.current <= 2) {
              if (shouldBlockVoiceResumeForDraft(latestValueRef.current)) {
                exitContinuous();
                updatePhase('idle');
                setNotice(null);
                return;
              }
              updatePhase('waiting_reply');
              setNotice({ tone: 'info', message: copy.continuousEmptyRetry });
              resumeTimerRef.current = window.setTimeout(() => {
                resumeTimerRef.current = null;
                if (
                  !mountedRef.current ||
                  gen !== loopGenerationRef.current ||
                  !continuousActiveRef.current ||
                  sendingRef.current ||
                  recorderRef.current
                ) {
                  return;
                }
                if (shouldBlockVoiceResumeForDraft(latestValueRef.current)) {
                  exitContinuous();
                  updatePhase('idle');
                  setNotice(null);
                  return;
                }
                startListeningRoundRef.current(true);
              }, 450);
              return;
            }
            exitContinuous();
            updatePhase('idle');
            setNotice({ tone: 'info', message: copy.continuousEmptyStopped });
            return;
          }
          setNotice({ tone: 'info', message: copy.emptyResult });
          updatePhase('idle');
          return;
        }

        consecutiveEmptyRef.current = 0;
        const next = insertTranscriptAtSelection(
          latestValueRef.current,
          recognized,
          selectionRef.current.start,
          selectionRef.current.end,
        );
        if (
          composerPrefsRef.current.autoSend &&
          canAutoSendRef.current &&
          onAutoSendRef.current &&
          next.value.trim()
        ) {
          if (continuousActiveRef.current && isContinuousConfigured()) {
            updatePhase('awaiting_send');
            setNotice({ tone: 'waiting', message: copy.continuousWaitingReply });
            awaitingAutoSendFromNewSessionRef.current = sessionIdRef.current === null;

            const runWatchdogCheck = () => {
              if (
                !mountedRef.current ||
                gen !== loopGenerationRef.current ||
                !continuousActiveRef.current
              ) {
                return;
              }
              const verdict = evaluateSendWatchdog({
                sending: sendingRef.current,
                autoSendInFlight: autoSendInFlightRef.current,
                draftValue: latestValueRef.current,
              });
              if (verdict === 'wait') return;
              if (verdict === 'stop_draft_present') {
                // Non-empty draft implies send failed and restored text; stop looping so user can inspect.
                exitContinuous();
                updatePhase('idle');
                setNotice(null);
                return;
              }
              startListeningRoundRef.current(true);
            };

            let outcome: void | boolean | Promise<unknown>;
            try {
              outcome = onAutoSendRef.current(next.value);
            } catch {
              exitContinuous();
              updatePhase('idle');
              setNotice(null);
              return;
            }
            if (outcome === false) {
              exitContinuous();
              updatePhase('idle');
              setNotice(null);
              return;
            }
            const isAsyncOutcome =
              outcome !== null &&
              typeof outcome === 'object' &&
              typeof (outcome as PromiseLike<unknown>).then === 'function';
            if (isAsyncOutcome) {
              autoSendInFlightRef.current = true;
              void Promise.resolve(outcome)
                .then(() => {
                  if (gen !== loopGenerationRef.current) return;
                  autoSendInFlightRef.current = false;
                  if (
                    !mountedRef.current ||
                    !continuousActiveRef.current ||
                    phaseRef.current !== 'awaiting_send' ||
                    sendingRef.current
                  ) {
                    return;
                  }
                  if (sendStartTimerRef.current === null) {
                    sendStartTimerRef.current = window.setTimeout(() => {
                      sendStartTimerRef.current = null;
                      runWatchdogCheck();
                    }, 150);
                  }
                })
                .catch(() => {
                  if (gen !== loopGenerationRef.current) return;
                  autoSendInFlightRef.current = false;
                  if (!mountedRef.current || !continuousActiveRef.current) return;
                  exitContinuous();
                  updatePhase('idle');
                  setNotice(null);
                });
            }

            sendStartTimerRef.current = window.setTimeout(() => {
              sendStartTimerRef.current = null;
              runWatchdogCheck();
            }, 1500);
            return;
          }
          setNotice(null);
          updatePhase('idle');
          void onAutoSendRef.current(next.value);
          return;
        }

        if (continuousActiveRef.current) {
          exitContinuous();
        }
        onChangeRef.current(next.value);
        setNotice(null);
        updatePhase('idle');

        window.requestAnimationFrame(() => {
          const el = textareaRef.current?.resizableTextArea?.textArea;
          if (!el || !mountedRef.current) return;
          el.focus();
          try {
            el.setSelectionRange(next.caret, next.caret);
          } catch {
            /* ignore if element no longer supports selection */
          }
        });
      } catch (err) {
        if (!mountedRef.current || gen !== loopGenerationRef.current) return;
        exitContinuous();
        const msg =
          err instanceof ApiError
            ? err.message
            : err instanceof Error && err.message
              ? err.message
              : copy.errors.TRANSCRIBE_FAILED;
        setNotice({
          tone: 'error',
          message: msg,
          needsSetup: true,
        });
        updatePhase('idle');
      }
    },
    [exitContinuous, isContinuousConfigured, textareaRef, updatePhase],
  );

  const startListeningRound = useCallback(
    (isContinuousSession: boolean) => {
      if (!slot || !mountedRef.current) return;
      if (isContinuousSession && !continuousActiveRef.current) return;
      if (phaseRef.current === 'starting') return;

      if (recorderRef.current) {
        const prev = recorderRef.current;
        recorderRef.current = null;
        prev.cancel();
      }

      const el = textareaRef.current?.resizableTextArea?.textArea;
      selectionRef.current = {
        start: el ? el.selectionStart : null,
        end: el ? el.selectionEnd : null,
      };

      const gen = loopGenerationRef.current;
      const copy = VOICE_COPY[languageRef.current] ?? VOICE_COPY.zh;
      const prefs = composerPrefsRef.current;
      const limitMs = slot.maxDurationSec * 1000;
      const recorder = new VoiceRecorderController();
      let announcedListening = false;
      recorderRef.current = recorder;
      updatePhase('starting');
      setElapsedMs(0);
      setLevel(0);
      setMaxDurationMs(limitMs);

      void recorder
        .start({
          maxDurationMs: limitMs,
          autoStopOnSilence: prefs.autoStopOnSilence,
          silenceDurationMs: prefs.silenceMs,
          noSpeechTimeoutMs: isContinuousSession ? DEFAULT_CONTINUOUS_IDLE_TIMEOUT_MS : undefined,
          trimLeadingSilence: isContinuousSession,
          onLevel: (rms, durMs, capMs, meta) => {
            if (!mountedRef.current || gen !== loopGenerationRef.current || recorderRef.current !== recorder) {
              return;
            }
            setLevel(rms);
            setElapsedMs(durMs);
            setMaxDurationMs(capMs);
            if (prefs.autoStopOnSilence && meta?.hasSpoken && !announcedListening) {
              announcedListening = true;
              setNotice({
                tone: 'recording',
                message: isContinuousSession
                  ? copy.continuousListening
                  : prefs.autoSend
                    ? copy.listeningAutoSend
                    : copy.listeningAutoStop,
              });
            }
          },
          onAutoStop: (audio) => {
            if (!mountedRef.current || gen !== loopGenerationRef.current || recorderRef.current !== recorder) {
              return;
            }
            recorderRef.current = null;
            void submitAudio(slot, audio);
          },
          onNoSpeech: () => {
            if (!mountedRef.current || gen !== loopGenerationRef.current || recorderRef.current !== recorder) {
              return;
            }
            recorderRef.current = null;
            const wasContinuous = continuousActiveRef.current;
            if (wasContinuous) {
              exitContinuous();
            }
            updatePhase('idle');
            setLevel(0);
            setNotice({
              tone: 'info',
              message: wasContinuous ? copy.continuousIdleStopped : copy.noSpeechStopped,
            });
          },
          onError: (err) => {
            if (!mountedRef.current || gen !== loopGenerationRef.current || recorderRef.current !== recorder) {
              return;
            }
            recorderRef.current = null;
            exitContinuous();
            updatePhase('idle');
            setNotice({
              tone: 'error',
              message: copy.errors[err.code] ?? copy.errors.CAPTURE_FAILED,
            });
          },
        })
        .then((started) => {
          if (
            !mountedRef.current ||
            gen !== loopGenerationRef.current ||
            recorderRef.current !== recorder ||
            (isContinuousSession && !continuousActiveRef.current)
          ) {
            recorder.cancel();
            if (recorderRef.current === recorder) recorderRef.current = null;
            return;
          }
          setMaxDurationMs(started.maxDurationMs);
          updatePhase('recording');
          const startMessage = isContinuousSession
            ? copy.continuousWaitingSpeech
            : prefs.autoStopOnSilence
              ? prefs.autoSend
                ? copy.waitingSpeechAutoSend
                : copy.waitingSpeechAutoStop
              : copy.recordingStatus;
          setNotice({ tone: 'recording', message: startMessage });
        })
        .catch((err) => {
          if (recorderRef.current !== recorder) return;
          recorderRef.current = null;
          if (!mountedRef.current || gen !== loopGenerationRef.current) return;
          exitContinuous();
          const code = err instanceof AudioCaptureError ? err.code : 'CAPTURE_FAILED';
          updatePhase('idle');
          setNotice({
            tone: 'error',
            message: copy.errors[code] ?? copy.errors.CAPTURE_FAILED,
          });
        });
    },
    [exitContinuous, slot, submitAudio, textareaRef, updatePhase],
  );
  startListeningRoundRef.current = startListeningRound;

  // Transition between starting/recording/awaiting_send -> waiting_reply -> next listening round as LLM stream finishes.
  useEffect(() => {
    if (!continuousActiveRef.current) return;
    if (
      shouldPauseListeningWhenSending({
        phase,
        continuousActive: continuousActiveRef.current,
        sending: effectiveSending,
      })
    ) {
      if (recorderRef.current) {
        const active = recorderRef.current;
        recorderRef.current = null;
        active.cancel();
      }
      clearLoopTimers();
      const copy = VOICE_COPY[languageRef.current] ?? VOICE_COPY.zh;
      updatePhase('waiting_reply');
      setLevel(0);
      setElapsedMs(0);
      setNotice({ tone: 'waiting', message: copy.continuousWaitingReply });
      return;
    }
    if (phase === 'awaiting_send' && effectiveSending) {
      if (sendStartTimerRef.current !== null) {
        window.clearTimeout(sendStartTimerRef.current);
        sendStartTimerRef.current = null;
      }
      const copy = VOICE_COPY[languageRef.current] ?? VOICE_COPY.zh;
      updatePhase('waiting_reply');
      setNotice({ tone: 'waiting', message: copy.continuousWaitingReply });
      return;
    }
    if (phase === 'waiting_reply' && !effectiveSending) {
      if (shouldBlockVoiceResumeForDraft(latestValueRef.current)) {
        exitContinuous();
        updatePhase('idle');
        setNotice(null);
        return;
      }
      const gen = loopGenerationRef.current;
      resumeTimerRef.current = window.setTimeout(() => {
        resumeTimerRef.current = null;
        if (
          !mountedRef.current ||
          gen !== loopGenerationRef.current ||
          !continuousActiveRef.current ||
          sendingRef.current ||
          recorderRef.current
        ) {
          return;
        }
        if (shouldBlockVoiceResumeForDraft(latestValueRef.current)) {
          exitContinuous();
          updatePhase('idle');
          setNotice(null);
          return;
        }
        if (!isContinuousConfigured()) {
          exitContinuous();
          updatePhase('idle');
          setNotice(null);
          return;
        }
        startListeningRoundRef.current(true);
      }, 450);
      return () => {
        if (resumeTimerRef.current !== null) {
          window.clearTimeout(resumeTimerRef.current);
          resumeTimerRef.current = null;
        }
      };
    }
  }, [clearLoopTimers, effectiveSending, exitContinuous, isContinuousConfigured, phase, updatePhase]);

  const stopAndTranscribe = useCallback(() => {
    const recorder = recorderRef.current;
    if (!recorder || !slot || phaseRef.current !== 'recording') return;
    recorderRef.current = null;
    const copy = VOICE_COPY[languageRef.current] ?? VOICE_COPY.zh;
    void recorder
      .stop()
      .then((audio) => submitAudio(slot, audio))
      .catch((err) => {
        if (!mountedRef.current) return;
        const code = err instanceof AudioCaptureError ? err.code : 'CAPTURE_FAILED';
        exitContinuous();
        updatePhase('idle');
        setNotice({
          tone: 'error',
          message: copy.errors[code] ?? copy.errors.CAPTURE_FAILED,
        });
      });
  }, [exitContinuous, slot, submitAudio, updatePhase]);

  const cancelRecording = useCallback(() => {
    stopContinuous();
  }, [stopContinuous]);

  const toggleRecording = useCallback(() => {
    if (!slot) return;
    if (phaseRef.current === 'starting') {
      return;
    }
    if (continuousActiveRef.current) {
      stopContinuous();
      return;
    }
    if (disabled || sendingRef.current || phaseRef.current === 'transcribing') return;
    if (phaseRef.current === 'recording') {
      stopAndTranscribe();
      return;
    }

    if (recorderRef.current) {
      const prev = recorderRef.current;
      recorderRef.current = null;
      prev.cancel();
    }
    loopGenerationRef.current += 1;
    clearLoopTimers();
    const willBeContinuous = isContinuousConfigured();
    continuousActiveRef.current = willBeContinuous;
    consecutiveEmptyRef.current = 0;
    setContinuousActive(willBeContinuous);
    startListeningRound(willBeContinuous);
  }, [
    clearLoopTimers,
    disabled,
    isContinuousConfigured,
    slot,
    startListeningRound,
    stopAndTranscribe,
    stopContinuous,
  ]);

  const dismissNotice = useCallback(() => {
    if (phase === 'idle' && !continuousActiveRef.current) setNotice(null);
  }, [phase]);

  const retrySetup = useCallback(() => {
    if (!slot || phase !== 'idle') return;
    const copy = VOICE_COPY[languageRef.current] ?? VOICE_COPY.zh;
    setNotice({ tone: 'info', message: copy.retryingSetup });
    void apiRequest<{ setup?: PluginSetupStatusResponse }>(
      `/api/v1/plugins/${encodeURIComponent(slot.pluginId)}/setup-retry`,
      { method: 'POST', readOnly: true },
    )
      .then((res) => {
        if (!mountedRef.current) return;
        const st = res?.setup;
        if (st?.state === 'failed') {
          setNotice({
            tone: 'error',
            message: st.error || copy.errors.TRANSCRIBE_FAILED,
            needsSetup: true,
            canRetrySetup: canManagePluginsRef.current,
          });
          return;
        }
        setNotice({
          tone: 'info',
          message: st?.message || copy.installingInBg,
        });
      })
      .catch((err) => {
        if (!mountedRef.current) return;
        setNotice({
          tone: 'error',
          message: err instanceof ApiError ? err.message : copy.errors.TRANSCRIBE_FAILED,
          needsSetup: true,
          canRetrySetup: canManagePluginsRef.current,
        });
      });
  }, [phase, slot]);

  return {
    visible: Boolean(slot && composerEnabled),
    starting: phase === 'starting',
    recording: phase === 'recording',
    transcribing: phase === 'transcribing',
    continuousActive,
    waitingReply: phase === 'awaiting_send' || phase === 'waiting_reply',
    level,
    elapsedMs,
    maxDurationMs,
    notice,
    slot,
    disabled: Boolean(disabled),
    language,
    toggleRecording,
    stopAndTranscribe,
    cancelRecording,
    stopContinuous,
    retrySetup,
    dismissNotice,
  };
}

export function ChatComposerVoiceButton({
  controller,
}: {
  controller: ChatComposerVoiceController;
}) {
  if (!controller.visible) return null;
  const copy = VOICE_COPY[controller.language] ?? VOICE_COPY.zh;
  const active = controller.recording || controller.continuousActive;
  const title = controller.continuousActive
    ? copy.endVoiceTitle
    : controller.recording
      ? copy.stopTitle
      : controller.slot?.label || copy.micTitle;
  const ariaLabel = controller.continuousActive
    ? copy.endVoiceBtnAria
    : controller.recording
      ? copy.stopAria
      : copy.micAria;

  return (
    <Button
      htmlType="button"
      className="chat-toolbar-btn chat-toolbar-btn--icon chat-voice-btn"
      data-chat-voice-btn="true"
      aria-pressed={active}
      aria-label={ariaLabel}
      title={title}
      disabled={
        controller.starting ||
        (controller.continuousActive ? false : controller.disabled || controller.transcribing)
      }
      onClick={controller.toggleRecording}
    >
      {active ? <MicOff /> : <Mic />}
    </Button>
  );
}

export function ChatComposerVoiceStatus({
  controller,
}: {
  controller: ChatComposerVoiceController;
}) {
  if (!controller.visible || !controller.notice) return null;
  const copy = VOICE_COPY[controller.language] ?? VOICE_COPY.zh;
  const { notice } = controller;
  const meterPercent = Math.max(12, Math.min(100, Math.round(controller.level * 100)));

  return (
    <div
      className={`chat-voice-notice${
        notice.tone === 'recording'
          ? ' chat-voice-notice--recording'
          : notice.tone === 'waiting'
            ? ' chat-voice-notice--waiting'
            : notice.tone === 'error'
              ? ' chat-voice-notice--error'
              : ''
      }`}
      role={notice.tone === 'error' ? 'alert' : 'status'}
      aria-live={notice.tone === 'error' ? 'assertive' : 'polite'}
    >
      <div className="notice-main">
        {controller.recording ? (
          <>
            <span className="chat-voice-dot" aria-hidden="true" />
            <span className="chat-voice-meter" aria-hidden="true">
              <span className="chat-voice-meter-fill" style={{ width: `${meterPercent}%` }} />
            </span>
            <span className="chat-voice-timer">
              {formatRecordingDuration(controller.elapsedMs)} /{' '}
              {formatRecordingDuration(controller.maxDurationMs)}
            </span>
          </>
        ) : notice.tone === 'waiting' || (controller.continuousActive && controller.transcribing) ? (
          <span className="chat-voice-dot chat-voice-dot--waiting" aria-hidden="true" />
        ) : null}
        <span className="chat-voice-text">{notice.message}</span>
      </div>

      <div className="chat-voice-notice-actions">
        {controller.recording ? (
          <>
            <Button
              htmlType="button"
              className="chat-voice-pill-btn chat-voice-pill-btn--primary"
              aria-label={controller.continuousActive ? copy.sendNowAria : copy.doneAria}
              onClick={controller.stopAndTranscribe}
            >
              {controller.continuousActive ? copy.sendNowLabel : copy.doneLabel}
            </Button>
            <Button
              htmlType="button"
              className="chat-voice-pill-btn"
              aria-label={controller.continuousActive ? copy.endVoiceAria : copy.cancelAria}
              onClick={controller.continuousActive ? controller.stopContinuous : controller.cancelRecording}
            >
              {controller.continuousActive ? copy.endVoiceLabel : copy.cancelLabel}
            </Button>
          </>
        ) : null}
        {!controller.recording && controller.continuousActive ? (
          <Button
            htmlType="button"
            className="chat-voice-pill-btn"
            aria-label={copy.endVoiceAria}
            onClick={controller.stopContinuous}
          >
            {copy.endVoiceLabel}
          </Button>
        ) : null}
        {!controller.recording &&
        notice.tone === 'error' &&
        notice.canRetrySetup ? (
          <Button
            htmlType="button"
            className="chat-voice-pill-btn chat-voice-pill-btn--primary"
            onClick={controller.retrySetup}
          >
            {copy.retrySetupLabel}
          </Button>
        ) : null}
        {!controller.recording &&
        notice.tone === 'error' &&
        notice.needsSetup &&
        controller.slot?.settingsPath ? (
          <Button
            htmlType="button"
            className="chat-voice-pill-btn"
            onClick={() => navigate(controller.slot!.settingsPath!)}
          >
            {copy.configureLabel}
          </Button>
        ) : null}
        {!controller.starting &&
        !controller.recording &&
        !controller.transcribing &&
        !controller.continuousActive ? (
          <Button
            htmlType="button"
            className="chat-voice-pill-btn"
            aria-label={copy.dismissAria}
            onClick={controller.dismissNotice}
          >
            ×
          </Button>
        ) : null}
      </div>
    </div>
  );
}
