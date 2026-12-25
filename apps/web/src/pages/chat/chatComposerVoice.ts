/**
 * Pure helper utilities for declarative `chat.composer.action` voice-input slots.
 *
 * Kept free of DOM/React/browser globals so Node unit tests can exercise slot parsing,
 * safe subpath sanitization, duration formatting, and caret-preserving text insertion.
 */

export type VoiceComposerSurface = 'chat' | 'quickchat';

export type VoicePhase =
  | 'idle'
  | 'starting'
  | 'recording'
  | 'transcribing'
  | 'awaiting_send'
  | 'waiting_reply';

export interface VoiceComposerSlotItemLike {
  id: string;
  label?: string;
  order?: number;
  data?: Record<string, unknown>;
}

export interface VoiceComposerSlotConfig {
  slotId: string;
  pluginId: string;
  label: string;
  transcribeAction: string;
  statusAction: string | null;
  settingsPath: string | null;
  maxDurationSec: number;
  autoStopOnSilence: boolean;
  silenceMs: number;
  autoSend: boolean;
  continuous: boolean;
}

const SAFE_ACTION_SEGMENT_RE = /^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$/;
const SAFE_PLUGIN_ID_RE = /^[a-z0-9][a-z0-9-]*(\.[a-z0-9][a-z0-9-]*)+$/;
const ASCII_WORD_RE = /[A-Za-z0-9]/;

export const DEFAULT_VOICE_MAX_DURATION_SEC = 60;
export const MIN_VOICE_MAX_DURATION_SEC = 5;
export const MAX_VOICE_MAX_DURATION_SEC = 60;
export const DEFAULT_VOICE_SILENCE_MS = 1500;
export const MIN_VOICE_SILENCE_MS = 600;
export const MAX_VOICE_SILENCE_MS = 5000;

function clampSlotSilenceMs(raw: unknown): number {
  if (raw === null || raw === undefined || typeof raw === 'boolean') {
    return DEFAULT_VOICE_SILENCE_MS;
  }
  if (typeof raw === 'string' && raw.trim() === '') {
    return DEFAULT_VOICE_SILENCE_MS;
  }
  const num = Number(raw);
  if (!Number.isFinite(num)) {
    return DEFAULT_VOICE_SILENCE_MS;
  }
  return Math.max(MIN_VOICE_SILENCE_MS, Math.min(MAX_VOICE_SILENCE_MS, Math.round(num)));
}

/**
 * Sanitize a relative plugin endpoint action (used under `/api/v1/x/<pluginId>/<action>`).
 * Rejects empty strings, leading/trailing traversal, or invalid characters.
 */
export function sanitizePluginActionPath(raw: unknown): string | null {
  if (typeof raw !== 'string') return null;
  const trimmed = raw.trim().replace(/^\/+|\/+$/g, '');
  if (!trimmed) return null;
  const segments = trimmed.split('/').filter(Boolean);
  if (segments.length === 0) return null;
  for (const seg of segments) {
    if (seg === '.' || seg === '..' || !SAFE_ACTION_SEGMENT_RE.test(seg)) {
      return null;
    }
  }
  return segments.join('/');
}

/** Validate an internal SPA path contributed by a slot (never allow external or protocol-relative URLs). */
export function sanitizeInternalSettingsPath(raw: unknown): string | null {
  if (typeof raw !== 'string') return null;
  const trimmed = raw.trim();
  if (!trimmed.startsWith('/') || trimmed.startsWith('//') || /[\s?#]/.test(trimmed)) {
    return null;
  }
  return trimmed.length <= 160 ? trimmed : null;
}

/** Sort slots deterministically matching `@wharttest/ui-kit` (`order` asc -> `id` lexicographic). */
function compareSlotItems(a: VoiceComposerSlotItemLike, b: VoiceComposerSlotItemLike): number {
  const orderDiff = (a.order ?? 100) - (b.order ?? 100);
  if (orderDiff !== 0) return orderDiff;
  return a.id.localeCompare(b.id);
}

/**
 * Resolve the highest-priority active `chat.composer.action` contribution with `data.kind === 'voice-input'`.
 * When `surface` is provided, contributions whose `data.surface` targets another surface are skipped
 * (omitted/null `data.surface` is treated as universal, matching `SlotRenderer.matchSlotItemContext`).
 */
export function resolveVoiceComposerSlot(
  slots: Partial<Record<string, VoiceComposerSlotItemLike[]>> | null | undefined,
  surface?: VoiceComposerSurface,
): VoiceComposerSlotConfig | null {
  const rawItems = slots?.['chat.composer.action'];
  if (!Array.isArray(rawItems) || rawItems.length === 0) return null;

  const sorted = [...rawItems].sort(compareSlotItems);
  for (const item of sorted) {
    if (!item || typeof item.id !== 'string') continue;
    const data = item.data;
    if (!data || typeof data !== 'object') continue;
    if (data.kind !== 'voice-input') continue;

    if (surface !== undefined) {
      const itemSurface = data.surface;
      if (itemSurface !== undefined && itemSurface !== null && itemSurface !== surface) {
        continue;
      }
    }

    const rawPluginId = typeof data.pluginId === 'string' ? data.pluginId.trim() : '';
    if (!SAFE_PLUGIN_ID_RE.test(rawPluginId)) continue;

    const transcribeAction =
      sanitizePluginActionPath(data.transcribeAction ?? 'transcribe') ?? null;
    if (!transcribeAction) continue;

    const statusAction =
      data.statusAction !== undefined ? sanitizePluginActionPath(data.statusAction) : null;
    const settingsPath =
      data.settingsPath !== undefined ? sanitizeInternalSettingsPath(data.settingsPath) : null;

    const rawDuration = Number(data.maxDurationSec);
    const maxDurationSec = Number.isFinite(rawDuration)
      ? Math.max(
          MIN_VOICE_MAX_DURATION_SEC,
          Math.min(MAX_VOICE_MAX_DURATION_SEC, Math.round(rawDuration)),
        )
      : DEFAULT_VOICE_MAX_DURATION_SEC;

    return {
      slotId: item.id,
      pluginId: rawPluginId,
      label: (typeof item.label === 'string' && item.label.trim()) || item.id,
      transcribeAction,
      statusAction,
      settingsPath,
      maxDurationSec,
      autoStopOnSilence: data.autoStopOnSilence !== false,
      silenceMs: clampSlotSilenceMs(data.silenceMs),
      autoSend: data.autoSend !== false,
      // Continuous hands-free loop is strictly opt-in so existing voice plugins stay single-shot by default.
      continuous: data.continuous === true,
    };
  }

  return null;
}

/** Non-empty draft blocks continuous-mode auto-resume (e.g. failed send restored draft or user typing). */
export function shouldBlockVoiceResumeForDraft(draftValue: string): boolean {
  return draftValue.trim().length > 0;
}

/**
 * Evaluate the continuous-mode send-start watchdog:
 * - `'wait'`: sending or an async `onAutoSend` invocation (e.g. slow `createSession`) is still in flight.
 * - `'stop_draft_present'`: draft is non-empty (failed send restored text), exit continuous loop.
 * - `'resume'`: send did not start and draft is empty, safe to resume listening.
 */
export function evaluateSendWatchdog(params: {
  sending: boolean;
  autoSendInFlight: boolean;
  draftValue: string;
}): 'wait' | 'stop_draft_present' | 'resume' {
  if (params.sending || params.autoSendInFlight) {
    return 'wait';
  }
  if (shouldBlockVoiceResumeForDraft(params.draftValue)) {
    return 'stop_draft_present';
  }
  return 'resume';
}

/** Whether continuous listening must pause and transition to `waiting_reply` because a send started. */
export function shouldPauseListeningWhenSending(params: {
  phase: VoicePhase;
  continuousActive: boolean;
  sending: boolean;
}): boolean {
  return (
    params.continuousActive &&
    params.sending &&
    (params.phase === 'starting' || params.phase === 'recording')
  );
}

/**
 * Decide whether a session context change must stop an active voice / continuous session.
 * Adopting the newly created session ID (`null -> created.id`) for a voice auto-send initiated on a
 * brand-new chat (without an explicit user switch) keeps continuous mode alive; every other session
 * switch or new-chat action immediately stops voice capture and exits continuous mode.
 */
export function shouldStopVoiceOnSessionChange(params: {
  previousSessionId: string | null | undefined;
  nextSessionId: string | null | undefined;
  previousSwitchSeq?: number;
  nextSwitchSeq?: number;
  awaitingAutoSendFromNewSession: boolean;
}): boolean {
  const seqChanged =
    params.previousSwitchSeq !== undefined &&
    params.nextSwitchSeq !== undefined &&
    params.previousSwitchSeq !== params.nextSwitchSeq;
  const prev = params.previousSessionId ?? null;
  const next = params.nextSessionId ?? null;
  if (!seqChanged && prev === next) {
    return false;
  }
  if (!seqChanged && prev === null && next !== null && params.awaitingAutoSendFromNewSession) {
    return false;
  }
  return true;
}

/**
 * Insert recognized transcript text into the composer value at the active selection range
 * (or append at the end if selection bounds are unavailable).
 */
export function insertTranscriptAtSelection(
  currentText: string,
  transcript: string,
  selectionStart?: number | null,
  selectionEnd?: number | null,
): { value: string; caret: number } {
  const cleanTranscript = transcript.trim();
  if (!cleanTranscript) {
    return { value: currentText, caret: currentText.length };
  }

  const len = currentText.length;
  const hasValidRange =
    typeof selectionStart === 'number' &&
    Number.isInteger(selectionStart) &&
    selectionStart >= 0 &&
    selectionStart <= len;
  const start = hasValidRange ? selectionStart : len;
  const end =
    hasValidRange &&
    typeof selectionEnd === 'number' &&
    Number.isInteger(selectionEnd) &&
    selectionEnd >= start &&
    selectionEnd <= len
      ? selectionEnd
      : start;

  const before = currentText.slice(0, start);
  const after = currentText.slice(end);

  const prevChar = before.length > 0 ? before[before.length - 1] : '';
  const firstInsertChar = cleanTranscript[0];
  const needsLeadingSpace =
    prevChar.length > 0 && ASCII_WORD_RE.test(prevChar) && ASCII_WORD_RE.test(firstInsertChar);

  const nextChar = after.length > 0 ? after[0] : '';
  const lastInsertChar = cleanTranscript[cleanTranscript.length - 1];
  const needsTrailingSpace =
    nextChar.length > 0 && ASCII_WORD_RE.test(lastInsertChar) && ASCII_WORD_RE.test(nextChar);

  const prefix = needsLeadingSpace ? ' ' : '';
  const suffix = needsTrailingSpace ? ' ' : '';
  const inserted = `${prefix}${cleanTranscript}${suffix}`;
  const value = `${before}${inserted}${after}`;
  const caret = before.length + prefix.length + cleanTranscript.length;

  return { value, caret };
}

/** Format milliseconds as `MM:SS`. */
export function formatRecordingDuration(ms: number): string {
  const totalSec = Math.max(0, Math.floor(ms / 1000));
  const mins = Math.floor(totalSec / 60);
  const secs = totalSec % 60;
  return `${String(mins).padStart(2, '0')}:${String(secs).padStart(2, '0')}`;
}
