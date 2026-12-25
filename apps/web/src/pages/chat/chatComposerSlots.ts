/**
 * Pure slot descriptors and sanitizers for declarative `chat.composer.status` and
 * `chat.composer.action` plugin contributions across Chat & QuickChat.
 *
 * Kept free of DOM/React/browser globals so Node unit tests can exercise slot parsing,
 * subpath sanitization, surface matching, and fail-closed validation directly.
 */

export type ComposerSurface = 'chat' | 'quickchat';
export type ComposerActionKind = 'toggle' | 'action' | 'navigate';
export type ComposerActionIcon =
  | 'sparkles'
  | 'search'
  | 'globe'
  | 'paperclip'
  | 'database'
  | 'plug'
  | 'sliders'
  | 'mic'
  | 'bolt';
export type ComposerStatusTone = 'info' | 'active' | 'warning' | 'error';

export interface ComposerSlotItemLike {
  id: string;
  label?: string;
  order?: number;
  path?: string;
  data?: Record<string, unknown>;
}

export interface ComposerActionDescriptor {
  slotId: string;
  pluginId: string;
  label: string;
  kind: ComposerActionKind;
  icon: ComposerActionIcon;
  showLabel: boolean;
  invokeAction: string | null;
  toggleAction: string | null;
  statusAction: string | null;
  settingsPath: string | null;
  activeStatusText: string | null;
  tone: ComposerStatusTone;
}

export interface ComposerStatusDescriptor {
  slotId: string;
  pluginId: string;
  label: string;
  mode: 'iframe' | 'polled' | 'static';
  text: string | null;
  tone: ComposerStatusTone;
  statusAction: string | null;
  settingsPath: string | null;
  actionLabel: string | null;
  minHeight: number;
}

const SAFE_ACTION_SEGMENT_RE = /^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$/;
const SAFE_PLUGIN_ID_RE = /^[a-z0-9][a-z0-9-]*(\.[a-z0-9][a-z0-9-]*)+$/;

const VALID_ICONS = new Set<ComposerActionIcon>([
  'sparkles',
  'search',
  'globe',
  'paperclip',
  'database',
  'plug',
  'sliders',
  'mic',
  'bolt',
]);

const VALID_TONES = new Set<ComposerStatusTone>(['info', 'active', 'warning', 'error']);

export const DEFAULT_STATUS_IFRAME_HEIGHT = 44;
export const MIN_STATUS_IFRAME_HEIGHT = 32;
export const MAX_STATUS_IFRAME_HEIGHT = 160;

/** Sanitize a relative plugin endpoint action (reject traversal, whitespace, queries). */
export function sanitizeComposerActionPath(raw: unknown): string | null {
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

/** Validate an internal SPA path contributed by a composer slot item. */
export function sanitizeComposerInternalPath(raw: unknown): string | null {
  if (typeof raw !== 'string') return null;
  const trimmed = raw.trim();
  if (!trimmed.startsWith('/') || trimmed.startsWith('//') || /[\s?#]/.test(trimmed)) {
    return null;
  }
  return trimmed.length <= 160 ? trimmed : null;
}

function resolveSlotPluginId(item: ComposerSlotItemLike): string | null {
  if (item.data?.pluginId !== undefined && item.data?.pluginId !== null) {
    const explicit = typeof item.data.pluginId === 'string' ? item.data.pluginId.trim() : '';
    return explicit && SAFE_PLUGIN_ID_RE.test(explicit) ? explicit : null;
  }
  const lastDot = item.id.lastIndexOf('.');
  if (lastDot > 0 && lastDot < item.id.length - 1) {
    const candidate = item.id.slice(0, lastDot).trim();
    if (SAFE_PLUGIN_ID_RE.test(candidate)) return candidate;
  }
  const whole = item.id.trim();
  return SAFE_PLUGIN_ID_RE.test(whole) ? whole : null;
}

function normalizeTone(raw: unknown): ComposerStatusTone {
  if (typeof raw === 'string' && VALID_TONES.has(raw as ComposerStatusTone)) {
    return raw as ComposerStatusTone;
  }
  return 'active';
}

function normalizeIcon(raw: unknown): ComposerActionIcon {
  if (typeof raw === 'string' && VALID_ICONS.has(raw as ComposerActionIcon)) {
    return raw as ComposerActionIcon;
  }
  return 'plug';
}

function clampIframeHeight(raw: unknown): number {
  if (raw === null || raw === undefined || typeof raw === 'boolean') {
    return DEFAULT_STATUS_IFRAME_HEIGHT;
  }
  if (typeof raw === 'string' && raw.trim() === '') {
    return DEFAULT_STATUS_IFRAME_HEIGHT;
  }
  const num = Number(raw);
  if (!Number.isFinite(num)) {
    return DEFAULT_STATUS_IFRAME_HEIGHT;
  }
  return Math.max(MIN_STATUS_IFRAME_HEIGHT, Math.min(MAX_STATUS_IFRAME_HEIGHT, Math.round(num)));
}

/**
 * Parse a non-voice `chat.composer.action` contribution fail-closed.
 * Voice-input items (`data.kind === 'voice-input'`) are skipped here because they are
 * rendered by `ChatComposerVoiceButton`.
 */
export function parseComposerActionSlotItem(
  item: ComposerSlotItemLike | null | undefined,
): ComposerActionDescriptor | null {
  if (!item || typeof item.id !== 'string' || !item.id.trim()) return null;
  const data = item.data;
  if (!data || typeof data !== 'object') return null;
  if (data.kind === 'voice-input') return null;

  const pluginId = resolveSlotPluginId(item);
  if (!pluginId) return null;

  const invokeAction = sanitizeComposerActionPath(data.invokeAction);
  const toggleAction = sanitizeComposerActionPath(data.toggleAction);
  const statusAction = sanitizeComposerActionPath(data.statusAction);
  const settingsPath = sanitizeComposerInternalPath(data.settingsPath ?? data.path ?? item.path);

  let kind: ComposerActionKind | null = null;
  if (data.kind === 'toggle') {
    kind = 'toggle';
  } else if (data.kind === 'action' || (data.kind === undefined && invokeAction)) {
    if (!invokeAction) return null;
    kind = 'action';
  } else if (data.kind === 'navigate' || (data.kind === undefined && settingsPath)) {
    if (!settingsPath) return null;
    kind = 'navigate';
  }

  if (!kind) return null;

  const label = (typeof item.label === 'string' && item.label.trim()) || item.id;
  const activeStatusText =
    typeof data.activeStatusText === 'string' && data.activeStatusText.trim()
      ? data.activeStatusText.trim()
      : null;

  return {
    slotId: item.id,
    pluginId,
    label,
    kind,
    icon: normalizeIcon(data.icon),
    showLabel: data.showLabel === true,
    invokeAction,
    toggleAction,
    statusAction,
    settingsPath,
    activeStatusText,
    tone: normalizeTone(data.tone),
  };
}

/**
 * Parse a `chat.composer.status` contribution fail-closed.
 * Only renders an embedded T2 iframe when `data.renderMode === 'iframe'`; all other
 * contributions render declaratively via `statusAction` polling or static status text.
 */
export function parseComposerStatusSlotItem(
  item: ComposerSlotItemLike | null | undefined,
): ComposerStatusDescriptor | null {
  if (!item || typeof item.id !== 'string' || !item.id.trim()) return null;
  const data = item.data ?? {};
  if (data.kind === 'voice-input' || data.hidden === true) return null;

  const pluginId = resolveSlotPluginId(item);
  if (!pluginId) return null;

  const label = (typeof item.label === 'string' && item.label.trim()) || item.id;
  const statusAction = sanitizeComposerActionPath(data.statusAction);
  const settingsPath = sanitizeComposerInternalPath(data.settingsPath ?? data.path ?? item.path);
  const actionLabel =
    typeof data.actionLabel === 'string' && data.actionLabel.trim()
      ? data.actionLabel.trim()
      : null;
  const rawText = typeof data.text === 'string' ? data.text.trim() : '';
  const tone = normalizeTone(data.tone);

  if (data.renderMode === 'iframe') {
    return {
      slotId: item.id,
      pluginId,
      label,
      mode: 'iframe',
      text: rawText || null,
      tone,
      statusAction,
      settingsPath,
      actionLabel,
      minHeight: clampIframeHeight(data.minHeight),
    };
  }

  if (statusAction) {
    return {
      slotId: item.id,
      pluginId,
      label,
      mode: 'polled',
      text: rawText || null,
      tone,
      statusAction,
      settingsPath,
      actionLabel,
      minHeight: DEFAULT_STATUS_IFRAME_HEIGHT,
    };
  }

  const staticText = rawText || (typeof item.label === 'string' ? item.label.trim() : '');
  if (!staticText) return null;

  return {
    slotId: item.id,
    pluginId,
    label,
    mode: 'static',
    text: staticText,
    tone,
    statusAction: null,
    settingsPath,
    actionLabel,
    minHeight: DEFAULT_STATUS_IFRAME_HEIGHT,
  };
}

/** Count valid non-voice `chat.composer.action` contributions targeting `surface`. */
export function countNonVoiceComposerActions(
  slots: Partial<Record<string, ComposerSlotItemLike[]>> | null | undefined,
  surface: ComposerSurface,
): number {
  const raw = slots?.['chat.composer.action'];
  if (!Array.isArray(raw) || raw.length === 0) return 0;

  let count = 0;
  for (const item of raw) {
    if (!item || typeof item !== 'object') continue;
    const itemSurface = item.data?.surface;
    if (itemSurface !== undefined && itemSurface !== null && itemSurface !== surface) {
      continue;
    }
    if (parseComposerActionSlotItem(item)) {
      count += 1;
    }
  }
  return count;
}
