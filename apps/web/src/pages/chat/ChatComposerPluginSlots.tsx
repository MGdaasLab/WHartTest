import type React from 'react';
import { Button, Input } from 'antd';
type TextAreaRef = React.ComponentRef<typeof Input.TextArea>;
import { useCallback, useEffect, useState } from 'react';
import type { SlotItem } from '@wharttest/ui-plugin-sdk';
import { PluginIframe } from '../../host/PluginIframe';
import { Slot, apiAllowlistOf, bridgeTokenOf, iframeUrlOf } from '../../host/SlotRenderer';
import type { Language } from '../../host/ThemeProvider';
import { ApiError, WRITE_SUCCEEDED_EVENT, apiRequest } from '../../lib/api';
import { navigate } from '../../router';
import {
  ChatComposerVoiceButton,
  ChatComposerVoiceStatus,
  type ChatComposerVoiceController,
} from './ChatComposerVoiceAction';
import {
  parseComposerActionSlotItem,
  parseComposerStatusSlotItem,
  type ComposerActionDescriptor,
  type ComposerActionIcon,
  type ComposerStatusDescriptor,
  type ComposerStatusTone,
  type ComposerSurface,
} from './chatComposerSlots';
import { insertTranscriptAtSelection } from './chatComposerVoice';
import './ChatComposerPluginSlots.css';


export interface ComposerPluginNotice {
  id: string;
  text: string;
  tone: ComposerStatusTone;
  dismissible?: boolean;
  settingsPath?: string | null;
  actionLabel?: string | null;
}

interface PolledComposerStatusResponse {
  active?: boolean;
  enabled?: boolean;
  statusText?: string;
  text?: string;
  message?: string;
  tone?: string;
}

interface ActionInvokeResponse {
  ok?: boolean;
  active?: boolean;
  text?: string;
  message?: string;
  statusText?: string;
  tone?: string;
}

const VALID_TONES = new Set<ComposerStatusTone>(['info', 'active', 'warning', 'error']);

const SLOT_COPY: Record<
  Language,
  { settings: string; dismissAria: string; actionFailed: string }
> = {
  zh: {
    settings: '设置',
    dismissAria: '关闭提示',
    actionFailed: '插件操作执行失败',
  },
  en: {
    settings: 'Settings',
    dismissAria: 'Dismiss notice',
    actionFailed: 'Plugin action failed',
  },
};

function resolveTone(raw: unknown, fallback: ComposerStatusTone): ComposerStatusTone {
  if (typeof raw === 'string' && VALID_TONES.has(raw as ComposerStatusTone)) {
    return raw as ComposerStatusTone;
  }
  return fallback;
}

/** Shared ephemeral status-notice state driven by `chat.composer.action` toggles/actions. */
export function useComposerSlotNotices() {
  const [items, setItems] = useState<ComposerPluginNotice[]>([]);

  const upsert = useCallback((notice: ComposerPluginNotice) => {
    setItems((prev) => {
      const idx = prev.findIndex((entry) => entry.id === notice.id);
      if (idx >= 0) {
        const cur = prev[idx];
        if (
          cur.text === notice.text &&
          cur.tone === notice.tone &&
          cur.dismissible === notice.dismissible &&
          cur.settingsPath === notice.settingsPath &&
          cur.actionLabel === notice.actionLabel
        ) {
          return prev;
        }
        const next = [...prev];
        next[idx] = notice;
        return next;
      }
      return [...prev, notice];
    });
  }, []);

  const remove = useCallback((id: string) => {
    setItems((prev) => {
      const next = prev.filter((entry) => entry.id !== id);
      return next.length === prev.length ? prev : next;
    });
  }, []);

  return { items, upsert, remove };
}

function ComposerActionSvgIcon({ icon }: { icon: ComposerActionIcon }) {
  switch (icon) {
    case 'search':
      return (
        <svg className="ic" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.45" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
          <circle cx="7" cy="7" r="4.5" />
          <path d="M10.5 10.5 14 14" />
        </svg>
      );
    case 'globe':
      return (
        <svg className="ic" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.4" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
          <circle cx="8" cy="8" r="5.75" />
          <path d="M2.5 8h11" />
          <path d="M8 2.25a8.5 8.5 0 0 1 0 11.5" />
          <path d="M8 2.25a8.5 8.5 0 0 0 0 11.5" />
        </svg>
      );
    case 'paperclip':
      return (
        <svg className="ic" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.4" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
          <path d="m11.8 5.2-5 5a1.8 1.8 0 0 1-2.5-2.5l5.3-5.3a2.9 2.9 0 0 1 4.1 4.1l-5.6 5.6a4 4 0 0 1-5.7-5.7l4.6-4.6" />
        </svg>
      );
    case 'database':
      return (
        <svg className="ic" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.4" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
          <ellipse cx="8" cy="3.75" rx="5" ry="1.85" />
          <path d="M3 3.75v8.5C3 13.3 5.2 14.1 8 14.1s5-.8 5-1.85v-8.5" />
          <path d="M3 8c0 1.05 2.2 1.85 5 1.85S13 9.05 13 8" />
        </svg>
      );
    case 'sliders':
      return (
        <svg className="ic" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.4" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
          <path d="M3 4.5h10M3 8h10M3 11.5h10" />
          <circle cx="6" cy="4.5" r="1.2" fill="currentColor" />
          <circle cx="10.5" cy="8" r="1.2" fill="currentColor" />
          <circle cx="5.5" cy="11.5" r="1.2" fill="currentColor" />
        </svg>
      );
    case 'mic':
      return (
        <svg className="ic" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.4" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
          <rect x="5.75" y="1.75" width="4.5" height="7.5" rx="2.25" />
          <path d="M3.25 7.75a4.75 4.75 0 0 0 9.5 0" />
          <path d="M8 12.5v2" />
        </svg>
      );
    case 'bolt':
      return (
        <svg className="ic" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.45" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
          <path d="M8.8 1.75 3.6 8.9h4.1L7.1 14.25l5.3-7.15H8.3l.5-5.35Z" />
        </svg>
      );
    case 'sparkles':
      return (
        <svg className="ic" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.4" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
          <path d="M8 1.8 9.4 5.6 13.2 7 9.4 8.4 8 12.2 6.6 8.4 2.8 7l3.8-1.4L8 1.8Z" />
          <path d="M12.5 10.8v2.4M11.3 12h2.4" />
        </svg>
      );
    default:
      return (
        <svg className="ic" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.4" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
          <path d="M6 2.5v3M10 2.5v3M4.2 5.5h7.6v2.2a3.8 3.8 0 0 1-7.6 0V5.5ZM8 11.5v2.75" />
        </svg>
      );
  }
}

function ChatComposerStatusBarView({
  text,
  tone,
  settingsPath,
  actionLabel,
  dismissible,
  onDismiss,
  language,
  slotItemId,
}: {
  text: string;
  tone: ComposerStatusTone;
  settingsPath?: string | null;
  actionLabel?: string | null;
  dismissible?: boolean;
  onDismiss?: () => void;
  language: Language;
  slotItemId?: string;
}) {
  const copy = SLOT_COPY[language] ?? SLOT_COPY.zh;
  const toneClass =
    tone === 'active'
      ? ' chat-composer-status-bar--active'
      : tone === 'warning'
        ? ' chat-composer-status-bar--warning'
        : tone === 'error'
          ? ' chat-composer-status-bar--error'
          : '';

  return (
    <div
      className={`chat-composer-status-bar${toneClass}`}
      data-composer-status-id={slotItemId}
      role={tone === 'error' ? 'alert' : 'status'}
      aria-live={tone === 'error' ? 'assertive' : 'polite'}
    >
      <div className="notice-main">
        <span className="chat-composer-status-dot" aria-hidden="true" />
        <span className="chat-composer-status-text">{text}</span>
      </div>
      {settingsPath || dismissible ? (
        <div className="chat-composer-status-actions">
          {settingsPath ? (
            <Button
              htmlType="button"
              className="chat-composer-status-btn"
              onClick={() => navigate(settingsPath)}
            >
              {actionLabel || copy.settings}
            </Button>
          ) : null}
          {dismissible && onDismiss ? (
            <Button
              htmlType="button"
              className="chat-composer-status-btn"
              aria-label={copy.dismissAria}
              onClick={onDismiss}
            >
              ×
            </Button>
          ) : null}
        </div>
      ) : null}
    </div>
  );
}

function PolledComposerStatusBar({
  descriptor,
  surface,
  language,
}: {
  descriptor: ComposerStatusDescriptor;
  surface: ComposerSurface;
  language: Language;
}) {
  const [liveState, setLiveState] = useState<{
    visible: boolean;
    text: string;
    tone: ComposerStatusTone;
  }>({ visible: false, text: '', tone: descriptor.tone });

  useEffect(() => {
    if (!descriptor.statusAction) return;
    const statusPath = `/api/v1/x/${encodeURIComponent(descriptor.pluginId)}/${descriptor.statusAction}?surface=${encodeURIComponent(surface)}`;
    const pluginPrefix = `/api/v1/x/${encodeURIComponent(descriptor.pluginId)}/`;
    const controller = new AbortController();

    const probe = () => {
      void apiRequest<PolledComposerStatusResponse>(statusPath, {
        method: 'GET',
        signal: controller.signal,
        authRedirect: false,
      })
        .then((res) => {
          if (controller.signal.aborted || !res || typeof res !== 'object') return;
          if (res.active === false || res.enabled === false) {
            setLiveState({ visible: false, text: '', tone: descriptor.tone });
            return;
          }
          const rawMsg =
            typeof res.statusText === 'string'
              ? res.statusText
              : typeof res.text === 'string'
                ? res.text
                : typeof res.message === 'string'
                  ? res.message
                  : res.active === true
                    ? descriptor.text ?? ''
                    : '';
          const trimmed = rawMsg.trim();
          if (!trimmed) {
            setLiveState({ visible: false, text: '', tone: descriptor.tone });
            return;
          }
          setLiveState({
            visible: true,
            text: trimmed,
            tone: resolveTone(res.tone, descriptor.tone),
          });
        })
        .catch(() => {
          /* Status bar stays hidden when plugin backend status cannot be read */
        });
    };

    probe();
    const onWrite = (event: Event) => {
      const detail = (event as CustomEvent<{ path?: string }>).detail;
      if (detail?.path && detail.path.includes(pluginPrefix)) {
        probe();
      }
    };
    window.addEventListener(WRITE_SUCCEEDED_EVENT, onWrite);
    return () => {
      controller.abort();
      window.removeEventListener(WRITE_SUCCEEDED_EVENT, onWrite);
    };
  }, [descriptor, surface]);

  if (!liveState.visible || !liveState.text) return null;
  return (
    <ChatComposerStatusBarView
      text={liveState.text}
      tone={liveState.tone}
      settingsPath={descriptor.settingsPath}
      actionLabel={descriptor.actionLabel}
      language={language}
      slotItemId={descriptor.slotId}
    />
  );
}

function ComposerPluginActionButton({
  descriptor,
  surface,
  disabled,
  language,
  textareaRef,
  value,
  onChange,
  onNotice,
  onClearNotice,
}: {
  descriptor: ComposerActionDescriptor;
  surface: ComposerSurface;
  disabled?: boolean;
  language: Language;
  textareaRef: React.RefObject<TextAreaRef | null>;
  value: string;
  onChange: (nextValue: string) => void;
  onNotice: (notice: ComposerPluginNotice) => void;
  onClearNotice: (id: string) => void;
}) {
  const [active, setActive] = useState(false);
  const [busy, setBusy] = useState(false);
  const noticeId = `action:${descriptor.slotId}`;
  const copy = SLOT_COPY[language] ?? SLOT_COPY.zh;

  useEffect(() => {
    return () => onClearNotice(noticeId);
  }, [noticeId, onClearNotice]);

  useEffect(() => {
    if (descriptor.kind !== 'toggle' || !descriptor.statusAction) return;
    const statusPath = `/api/v1/x/${encodeURIComponent(descriptor.pluginId)}/${descriptor.statusAction}?surface=${encodeURIComponent(surface)}`;
    const pluginPrefix = `/api/v1/x/${encodeURIComponent(descriptor.pluginId)}/`;
    const controller = new AbortController();

    const syncToggle = () => {
      void apiRequest<PolledComposerStatusResponse>(statusPath, {
        method: 'GET',
        signal: controller.signal,
        authRedirect: false,
      })
        .then((res) => {
          if (controller.signal.aborted || !res || typeof res !== 'object') return;
          const nextActive = Boolean(
            res.active !== undefined ? res.active : res.enabled,
          );
          setActive(nextActive);
          const msg =
            (typeof res.statusText === 'string' && res.statusText.trim()) ||
            (typeof res.text === 'string' && res.text.trim()) ||
            descriptor.activeStatusText ||
            '';
          if (nextActive && msg) {
            onNotice({
              id: noticeId,
              text: msg,
              tone: resolveTone(res.tone, descriptor.tone),
              settingsPath: descriptor.settingsPath,
            });
          } else {
            onClearNotice(noticeId);
          }
        })
        .catch(() => {
          /* Ignore non-fatal initial probe failures */
        });
    };

    syncToggle();
    const onWrite = (event: Event) => {
      const detail = (event as CustomEvent<{ path?: string }>).detail;
      if (detail?.path && detail.path.includes(pluginPrefix)) {
        syncToggle();
      }
    };
    window.addEventListener(WRITE_SUCCEEDED_EVENT, onWrite);
    return () => {
      controller.abort();
      window.removeEventListener(WRITE_SUCCEEDED_EVENT, onWrite);
    };
  }, [descriptor, noticeId, onClearNotice, onNotice, surface]);

  const handleClick = () => {
    if (disabled || busy) return;

    if (descriptor.kind === 'navigate' && descriptor.settingsPath) {
      navigate(descriptor.settingsPath);
      return;
    }

    if (descriptor.kind === 'toggle') {
      const targetState = !active;
      if (!descriptor.toggleAction) {
        setActive(targetState);
        if (targetState && descriptor.activeStatusText) {
          onNotice({
            id: noticeId,
            text: descriptor.activeStatusText,
            tone: descriptor.tone,
            settingsPath: descriptor.settingsPath,
          });
        } else {
          onClearNotice(noticeId);
        }
        return;
      }

      setBusy(true);
      void apiRequest<ActionInvokeResponse>(
        `/api/v1/x/${encodeURIComponent(descriptor.pluginId)}/${descriptor.toggleAction}`,
        {
          method: 'POST',
          json: { surface, active: targetState },
        },
      )
        .then((res) => {
          const nextActive = res && typeof res.active === 'boolean' ? res.active : targetState;
          setActive(nextActive);
          const msg =
            (res && typeof res.statusText === 'string' && res.statusText.trim()) ||
            descriptor.activeStatusText ||
            '';
          if (nextActive && msg) {
            onNotice({
              id: noticeId,
              text: msg,
              tone: resolveTone(res?.tone, descriptor.tone),
              settingsPath: descriptor.settingsPath,
            });
          } else {
            onClearNotice(noticeId);
          }
        })
        .catch((err) => {
          onNotice({
            id: noticeId,
            text: err instanceof ApiError ? err.message : copy.actionFailed,
            tone: 'error',
            dismissible: true,
            settingsPath: descriptor.settingsPath,
          });
        })
        .finally(() => setBusy(false));
      return;
    }

    if (descriptor.kind === 'action' && descriptor.invokeAction) {
      setBusy(true);
      void apiRequest<ActionInvokeResponse>(
        `/api/v1/x/${encodeURIComponent(descriptor.pluginId)}/${descriptor.invokeAction}`,
        {
          method: 'POST',
          json: { surface, draft: value },
        },
      )
        .then((res) => {
          if (res && typeof res.text === 'string' && res.text.trim()) {
            const el = textareaRef.current?.resizableTextArea?.textArea;
            const next = insertTranscriptAtSelection(
              value,
              res.text,
              el ? el.selectionStart : null,
              el ? el.selectionEnd : null,
            );
            onChange(next.value);
            window.requestAnimationFrame(() => {
              const target = textareaRef.current?.resizableTextArea?.textArea;
              if (!target) return;
              target.focus();
              try {
                target.setSelectionRange(next.caret, next.caret);
              } catch {
                /* ignore */
              }
            });
          }
          if (res && typeof res.message === 'string' && res.message.trim()) {
            onNotice({
              id: noticeId,
              text: res.message.trim(),
              tone: resolveTone(res.tone, descriptor.tone),
              dismissible: true,
              settingsPath: descriptor.settingsPath,
            });
          }
        })
        .catch((err) => {
          onNotice({
            id: noticeId,
            text: err instanceof ApiError ? err.message : copy.actionFailed,
            tone: 'error',
            dismissible: true,
            settingsPath: descriptor.settingsPath,
          });
        })
        .finally(() => setBusy(false));
    }
  };

  return (
    <Button
      htmlType="button"
      className={`chat-composer-action-btn${descriptor.showLabel ? '' : ' chat-composer-action-btn--icon'}`}
      data-composer-action-id={descriptor.slotId}
      aria-label={descriptor.label}
      title={descriptor.label}
      {...(descriptor.kind === 'toggle' ? { 'aria-pressed': active } : {})}
      disabled={Boolean(disabled || busy)}
      onClick={handleClick}
    >
      <ComposerActionSvgIcon icon={descriptor.icon} />
      {descriptor.showLabel ? (
        <span className="chat-composer-action-label">{descriptor.label}</span>
      ) : null}
    </Button>
  );
}

/**
 * Reserved plugin status tray directly above the Chat / QuickChat input card.
 * Hosts the voice recording bar, active composer-action notices, and `chat.composer.status` slots.
 */
export function ChatComposerStatusTray({
  surface,
  voice,
  notices,
  onDismissNotice,
  language,
}: {
  surface: ComposerSurface;
  voice: ChatComposerVoiceController;
  notices: ComposerPluginNotice[];
  onDismissNotice: (id: string) => void;
  language: Language;
}) {
  const renderStatusItem = (item: SlotItem) => {
    const descriptor = parseComposerStatusSlotItem(item);
    if (!descriptor) return null;

    if (descriptor.mode === 'iframe') {
      const iframeUrl = iframeUrlOf(item);
      if (!iframeUrl) return null;
      return (
        <div className="chat-composer-status-frame" data-composer-status-id={descriptor.slotId}>
          <PluginIframe
            pluginId={descriptor.pluginId}
            src={iframeUrl}
            title={descriptor.label}
            apiAllowlist={apiAllowlistOf(item)}
            bridgeToken={bridgeTokenOf(item)}
            minHeight={descriptor.minHeight}
          />
        </div>
      );
    }

    if (descriptor.mode === 'polled') {
      return (
        <PolledComposerStatusBar
          descriptor={descriptor}
          surface={surface}
          language={language}
        />
      );
    }

    if (!descriptor.text) return null;
    return (
      <ChatComposerStatusBarView
        text={descriptor.text}
        tone={descriptor.tone}
        settingsPath={descriptor.settingsPath}
        actionLabel={descriptor.actionLabel}
        language={language}
        slotItemId={descriptor.slotId}
      />
    );
  };

  return (
    <div className="chat-composer-status-tray" data-composer-slot-tray="status">
      <ChatComposerVoiceStatus controller={voice} />
      {notices.map((notice) => (
        <ChatComposerStatusBarView
          key={notice.id}
          text={notice.text}
          tone={notice.tone}
          settingsPath={notice.settingsPath}
          actionLabel={notice.actionLabel}
          dismissible={notice.dismissible}
          onDismiss={() => onDismissNotice(notice.id)}
          language={language}
          slotItemId={notice.id}
        />
      ))}
      <Slot id="chat.composer.status" contextData={{ surface }} renderItem={renderStatusItem} />
    </div>
  );
}

/**
 * Reserved plugin action slot inside the composer bottom toolbar row (alongside image upload).
 * Renders voice-input actions and future plugin toggles/actions cleanly inside <PluginBoundary>.
 */
export function ChatComposerActionSlot({
  surface,
  voice,
  disabled,
  language,
  textareaRef,
  value,
  onChange,
  onNotice,
  onClearNotice,
}: {
  surface: ComposerSurface;
  voice: ChatComposerVoiceController;
  disabled?: boolean;
  language: Language;
  textareaRef: React.RefObject<TextAreaRef | null>;
  value: string;
  onChange: (nextValue: string) => void;
  onNotice: (notice: ComposerPluginNotice) => void;
  onClearNotice: (id: string) => void;
}) {
  const renderActionItem = (item: SlotItem) => {
    if (item.data?.kind === 'voice-input') {
      return item.id === voice.slot?.slotId ? <ChatComposerVoiceButton controller={voice} /> : null;
    }
    const descriptor = parseComposerActionSlotItem(item);
    if (!descriptor) return null;
    return (
      <ComposerPluginActionButton
        descriptor={descriptor}
        surface={surface}
        disabled={disabled}
        language={language}
        textareaRef={textareaRef}
        value={value}
        onChange={onChange}
        onNotice={onNotice}
        onClearNotice={onClearNotice}
      />
    );
  };

  return <Slot id="chat.composer.action" contextData={{ surface }} renderItem={renderActionItem} />;
}
