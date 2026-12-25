/**
 * 对话输入栏 · 当前会话工具权限选择器（完整对话页 + 快捷对话抽屉共用）：
 * - 触发器复用截图同款浅色胶囊形态（盾牌图标 + 权限档位名 + 下拉箭头），位于「+」菜单右侧；
 * - 弹层经 portal 挂到 body，支持为当前会话单独覆盖 defaultPolicy（显式工具规则仍优先）；
 * - 切换到「完全权限（全部自动通过）」前复用设置页同款 FullAccessConfirmDialog 二次确认。
 */
import { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { Button } from 'antd';
import { Shield, ShieldAlert, ShieldCheck, ShieldQuestion } from 'lucide-react';
import type { Language } from '../../host/ThemeProvider';
import { AppCheckMark } from '../../components';
import { FullAccessConfirmDialog } from '../settings/panes/approvals/ToolApproval.states';
import {
  AUTO_APPROVAL_POLICY,
  DEFAULT_POLICY_OPTIONS,
  FULL_ACCESS_POLICY,
  formatDefaultPolicy,
  formatDefaultPolicyDescription,
  normalizeDefaultPolicyValue,
} from '../settings/panes/approvals/ToolApproval.types';
import { ChatChevronIcon } from './ChatPage.icons';
import './ChatApprovalPolicyPicker.css';

const PICKER_COPY: Record<
  Language,
  {
    triggerAria: (label: string) => string;
    menuHead: string;
    resetToDefault: (label: string) => string;
    customBadge: string;
  }
> = {
  zh: {
    triggerAria: (label) => `工具权限：${label}`,
    menuHead: '当前会话工具权限',
    resetToDefault: (label) => `恢复跟随默认（${label}）`,
    customBadge: '会话独立设置',
  },
  en: {
    triggerAria: (label) => `Tool permissions: ${label}`,
    menuHead: 'Session tool permissions',
    resetToDefault: (label) => `Follow default (${label})`,
    customBadge: 'Session override',
  },
};

function PolicyIcon({ policy, size = 15 }: { policy: string; size?: number }) {
  if (policy === FULL_ACCESS_POLICY) return <ShieldAlert size={size} strokeWidth={1.8} />;
  if (policy === AUTO_APPROVAL_POLICY) return <ShieldCheck size={size} strokeWidth={1.8} />;
  if (policy === '全部需审批') return <ShieldQuestion size={size} strokeWidth={1.8} />;
  return <Shield size={size} strokeWidth={1.8} />;
}

export interface ChatApprovalPolicyPickerProps {
  /** 会话级覆盖策略（空串 = 跟随全局默认）。 */
  value: string;
  /** 全局默认策略（服务端随会话出站下发，回落 '写操作需审批'）。 */
  defaultPolicy?: string;
  disabled?: boolean;
  language: Language;
  onChange: (nextPolicy: string) => void;
}

interface MenuPos {
  left: number;
  top: number;
  width: number;
}

export function ChatApprovalPolicyPicker({
  value,
  defaultPolicy = '写操作需审批',
  disabled = false,
  language,
  onChange,
}: ChatApprovalPolicyPickerProps) {
  const copy = PICKER_COPY[language] ?? PICKER_COPY.zh;
  const normalizedDefault = normalizeDefaultPolicyValue(defaultPolicy);
  const hasOverride = Boolean(value.trim());
  const effectivePolicy = hasOverride
    ? normalizeDefaultPolicyValue(value)
    : normalizedDefault;
  const activeLabel = formatDefaultPolicy(effectivePolicy, language);

  const [open, setOpen] = useState(false);
  const [confirmFullOpen, setConfirmFullOpen] = useState(false);
  const [pos, setPos] = useState<MenuPos | null>(null);
  const triggerRef = useRef<HTMLButtonElement>(null);
  const menuRef = useRef<HTMLDivElement>(null);

  const close = useCallback((restoreFocus: boolean) => {
    setOpen(false);
    setPos(null);
    if (restoreFocus) triggerRef.current?.focus();
  }, []);

  const reposition = useCallback(() => {
    const trigger = triggerRef.current;
    const menu = menuRef.current;
    if (!trigger || !menu) return;
    const triggerRect = trigger.getBoundingClientRect();
    const vw = window.innerWidth;
    const vh = window.innerHeight;
    const edge = 16;
    const gap = 8;
    const maxW = Math.max(200, vw - edge * 2);
    const width = Math.min(220, maxW);
    const left = Math.max(edge, Math.min(triggerRect.left, vw - width - edge));
    const mh = menu.offsetHeight || 190;
    const spaceAbove = triggerRect.top - edge - gap;
    const top =
      mh <= spaceAbove || triggerRect.top > vh - triggerRect.bottom
        ? Math.max(edge, triggerRect.top - gap - mh)
        : Math.min(vh - edge - mh, triggerRect.bottom + gap);
    setPos((prev) =>
      prev && prev.top === top && prev.left === left && prev.width === width
        ? prev
        : { top, left, width },
    );
  }, []);

  useEffect(() => {
    if (!open) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        event.preventDefault();
        event.stopPropagation();
        close(true);
        return;
      }
      if (!menuRef.current) return;
      const items = Array.from(menuRef.current.querySelectorAll<HTMLButtonElement>('[role="menuitemradio"], [role="menuitem"]'));
      if (items.length === 0) return;
      const idx = items.indexOf(document.activeElement as HTMLButtonElement);
      if (event.key === 'ArrowDown') {
        event.preventDefault();
        items[(idx + 1 + items.length) % items.length]?.focus();
      } else if (event.key === 'ArrowUp') {
        event.preventDefault();
        items[(idx - 1 + items.length) % items.length]?.focus();
      } else if (event.key === 'Home') {
        event.preventDefault();
        items[0]?.focus();
      } else if (event.key === 'End') {
        event.preventDefault();
        items[items.length - 1]?.focus();
      }
    };
    const onPointerDown = (event: PointerEvent) => {
      const target = event.target instanceof Node ? event.target : null;
      if (!target) return;
      if (menuRef.current?.contains(target) || triggerRef.current?.contains(target)) return;
      close(false);
    };
    window.addEventListener('keydown', onKeyDown, true);
    document.addEventListener('pointerdown', onPointerDown, true);
    return () => {
      window.removeEventListener('keydown', onKeyDown, true);
      document.removeEventListener('pointerdown', onPointerDown, true);
    };
  }, [open, close]);

  useLayoutEffect(() => {
    if (!open) return;
    reposition();
    const raf = window.requestAnimationFrame(() => {
      reposition();
      const selected = menuRef.current?.querySelector<HTMLButtonElement>('[aria-checked="true"]');
      selected?.focus();
    });
    return () => window.cancelAnimationFrame(raf);
  }, [open, reposition]);

  useEffect(() => {
    if (!open) return;
    const onReflow = () => reposition();
    window.addEventListener('resize', onReflow);
    window.addEventListener('scroll', onReflow, true);
    return () => {
      window.removeEventListener('resize', onReflow);
      window.removeEventListener('scroll', onReflow, true);
    };
  }, [open, reposition]);

  const toggle = () => {
    if (disabled) return;
    if (open) {
      close(false);
    } else {
      setPos(null);
      setOpen(true);
    }
  };

  const handleSelect = (option: string) => {
    if (option === FULL_ACCESS_POLICY && effectivePolicy !== FULL_ACCESS_POLICY) {
      close(false);
      setConfirmFullOpen(true);
      return;
    }
    onChange(option);
    close(true);
  };

  const triggerAria = copy.triggerAria(activeLabel);
  const isFullAccess = effectivePolicy === FULL_ACCESS_POLICY;

  return (
    <div className="chat-approval-picker">
      <Button
        ref={triggerRef}
        htmlType="button"
        className={`chat-toolbar-btn chat-approval-trigger${isFullAccess ? ' is-full-access' : ''}`}
        aria-haspopup="menu"
        aria-expanded={open}
        aria-label={triggerAria}
        title={hasOverride ? `${triggerAria}（${copy.customBadge}）` : triggerAria}
        disabled={disabled}
        onClick={toggle}
      >
        <span className="chat-approval-trigger-icon" aria-hidden="true">
          <PolicyIcon policy={effectivePolicy} size={15} />
        </span>
        <span className="chat-approval-trigger-label">{activeLabel}</span>
        <span className="chat-approval-trigger-caret" aria-hidden="true">
          <ChatChevronIcon />
        </span>
      </Button>

      {open
        ? createPortal(
            <div
              ref={menuRef}
              className="chat-approval-menu"
              role="menu"
              aria-label={copy.menuHead}
              style={{
                position: 'fixed',
                left: pos ? pos.left : 0,
                top: pos ? pos.top : 0,
                width: pos ? pos.width : undefined,
                zIndex: 'var(--z-inline-overlay)',
                visibility: pos ? 'visible' : 'hidden',
              }}
            >
              <div className="chat-approval-menu-head">
                <span>{copy.menuHead}</span>
                {hasOverride ? (
                  <span className="chat-approval-menu-badge">{copy.customBadge}</span>
                ) : null}
              </div>
              <div className="chat-approval-menu-list">
                {DEFAULT_POLICY_OPTIONS.map((option) => {
                  const selected = option === effectivePolicy;
                  const optionFull = option === FULL_ACCESS_POLICY;
                  return (
                    <Button
                      htmlType="button"
                      key={option}
                      role="menuitemradio"
                      aria-checked={selected}
                      className={`chat-approval-option${selected ? ' is-selected' : ''}${optionFull ? ' is-full-access' : ''}`}
                      title={formatDefaultPolicyDescription(option, language)}
                      onClick={() => handleSelect(option)}
                    >
                      <span className="chat-approval-option-icon" aria-hidden="true">
                        <PolicyIcon policy={option} size={16} />
                      </span>
                      <span className="chat-approval-option-label">
                        {formatDefaultPolicy(option, language)}
                      </span>
                      {selected ? (
                        <span className="chat-approval-option-check" aria-hidden="true">
                          <AppCheckMark />
                        </span>
                      ) : null}
                    </Button>
                  );
                })}
              </div>
              {hasOverride ? (
                <div className="chat-approval-menu-foot">
                  <Button
                    htmlType="button"
                    role="menuitem"
                    className="chat-approval-reset"
                    onClick={() => {
                      onChange('');
                      close(true);
                    }}
                  >
                    {copy.resetToDefault(formatDefaultPolicy(normalizedDefault, language))}
                  </Button>
                </div>
              ) : null}
            </div>,
            document.body,
          )
        : null}

      {confirmFullOpen ? (
        <FullAccessConfirmDialog
          onCancel={() => {
            setConfirmFullOpen(false);
            triggerRef.current?.focus();
          }}
          onConfirm={() => {
            setConfirmFullOpen(false);
            onChange(FULL_ACCESS_POLICY);
            triggerRef.current?.focus();
          }}
        />
      ) : null}
    </div>
  );
}
