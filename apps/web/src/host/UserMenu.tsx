/**
 * 顶栏右上角用户菜单：纯圆形头像按钮 + 原生 Popover 个人账户面板。
 *
 * 内容对齐原型个人账户菜单：
 * - 头部：头像（带在线绿点）+ 显示名 + 角色徽章 + 邮箱；
 * - 内联快捷切换：主题（浅色 / 深色）、语言（中 / EN），点击不关闭弹窗；
 * - 动作分组：账号设置（齿轮图标，打开居中的账号设置弹窗——外观与语言 / 对话形象 / 通知设置 /
 *   修改密码 / API 密钥 / MCP 服务器 / 工具默认权限全都收容在里面，头像菜单只留这一个入口）
 *   · 关于 WHartTest（带版本号）/ 退出登录。
 *
 * 交互与定位遵循现代 Web 标准：
 * - `popover="auto"` + `commandfor` / `command="toggle-popover"` 原生开关与 light-dismiss；
 * - CSS Anchor Positioning（`position-area: block-end span-inline-start` + `position-try-fallbacks`），
 *   并在不支持的浏览器上回落到 `toggle` 事件内的视口边界定位；
 * - 原生 `focusgroup="menu nomemory"` 承载菜单项键盘方向键导航，不支持时安装 `role="menu"`/`menuitem` 与键盘回退。
 */
import React, { useCallback, useEffect, useId, useRef, useState } from 'react';
import type { Language } from './i18n';
import type { ThemeMode } from './ThemeProvider';
import { UserAvatar } from './UserAvatar';
import './UserMenu.css';
import { Button, Segmented } from 'antd';


export interface UserMenuCopy {
  menuAriaLabel: string;
  themeLabel: string;
  themeLight: string;
  themeDark: string;
  languageLabel: string;
  langZhShort: string;
  langEnShort: string;
  accountSettings: string;
  aboutProduct: string;
  logout: string;
}

export interface UserMenuProps {
  userId?: string;
  displayName: string;
  roleLabel?: string;
  email?: string;
  avatarUrl?: string | null;
  avatarSeed?: string | null;
  themeMode: ThemeMode;
  language: Language;
  version: string;
  copy: UserMenuCopy;
  onSelectTheme: (mode: ThemeMode) => void;
  onSelectLanguage: (language: Language) => void;
  /** 「账号设置」：收起账户菜单并打开账号设置弹窗（登录即可，不设权限点）。 */
  onOpenAccountSettings: () => void;
  onOpenAbout: () => void;
  onLogout: () => void;
}

type PopoverElement = HTMLDivElement & {
  showPopover?: (options?: { source?: HTMLElement }) => void;
  hidePopover?: () => void;
  togglePopover?: (options?: boolean | { force?: boolean; source?: HTMLElement }) => boolean;
};

type MenuControlElement = HTMLButtonElement | HTMLAnchorElement;

function IconFrame({ children }: { children: React.ReactNode }) {
  return (
    <svg
      className="um-item-ic"
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.75"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
      focusable="false"
    >
      {children}
    </svg>
  );
}

function SunIcon() {
  return (
    <IconFrame>
      <circle cx="12" cy="12" r="4" />
      <path d="M12 2v2" />
      <path d="M12 20v2" />
      <path d="m4.93 4.93 1.41 1.41" />
      <path d="m17.66 17.66 1.41 1.41" />
      <path d="M2 12h2" />
      <path d="M20 12h2" />
      <path d="m6.34 17.66-1.41 1.41" />
      <path d="m19.07 4.93-1.41 1.41" />
    </IconFrame>
  );
}

function MoonIcon() {
  return (
    <IconFrame>
      <path d="M12 3a6 6 0 0 0 9 9 9 9 0 1 1-9-9Z" />
    </IconFrame>
  );
}

function GlobeIcon() {
  return (
    <IconFrame>
      <circle cx="12" cy="12" r="10" />
      <path d="M12 2a14.5 14.5 0 0 0 0 20 14.5 14.5 0 0 0 0-20" />
      <path d="M2 12h20" />
    </IconFrame>
  );
}

function GearIcon() {
  return (
    <IconFrame>
      <circle cx="12" cy="12" r="3" />
      <path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 1 1-4 0v-.09a1.65 1.65 0 0 0-1-1.51 1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 1 1-2.83-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 1 1 0-4h.09a1.65 1.65 0 0 0 1.51-1 1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06a1.65 1.65 0 0 0 1.82.33h.01a1.65 1.65 0 0 0 1-1.51V3a2 2 0 1 1 4 0v.09a1.65 1.65 0 0 0 1 1.51h.01a1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 1 1 2.83 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82v.01a1.65 1.65 0 0 0 1.51 1H21a2 2 0 1 1 0 4h-.09a1.65 1.65 0 0 0-1.51 1z" />
    </IconFrame>
  );
}

function InfoIcon() {
  return (
    <IconFrame>
      <circle cx="12" cy="12" r="10" />
      <path d="M12 16v-4" />
      <path d="M12 8h.01" />
    </IconFrame>
  );
}

function LogoutIcon() {
  return (
    <IconFrame>
      <path d="M9 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h4" />
      <polyline points="16 17 21 12 16 7" />
      <line x1="21" y1="12" x2="9" y2="12" />
    </IconFrame>
  );
}

function supportsPopover(): boolean {
  return typeof HTMLElement !== 'undefined' && 'popover' in HTMLElement.prototype;
}

function supportsInvokerCommands(): boolean {
  return typeof HTMLButtonElement !== 'undefined' && 'commandForElement' in HTMLButtonElement.prototype;
}

function supportsAnchorArea(): boolean {
  return typeof CSS !== 'undefined' && typeof CSS.supports === 'function' && CSS.supports('position-area: block-end');
}

function supportsToggleSource(): boolean {
  return typeof ToggleEvent !== 'undefined' && 'source' in ToggleEvent.prototype;
}

function supportsFocusGroup(): boolean {
  return typeof HTMLElement !== 'undefined' && 'focusGroup' in HTMLElement.prototype;
}

export function UserMenu({
  userId,
  displayName,
  roleLabel,
  email,
  avatarUrl,
  avatarSeed,
  themeMode,
  language,
  version,
  copy,
  onSelectTheme,
  onSelectLanguage,
  onOpenAccountSettings,
  onOpenAbout,
  onLogout,
}: UserMenuProps) {
  const reactId = useId().replace(/[^a-zA-Z0-9_-]/g, '');
  const triggerId = `um-trigger-${reactId}`;
  const menuId = `um-menu-${reactId}`;
  const triggerRef = useRef<HTMLAnchorElement | HTMLButtonElement | null>(null);
  const popoverRef = useRef<PopoverElement | null>(null);
  const groupRef = useRef<HTMLDivElement | null>(null);
  const enterOnOpenRef = useRef(false);
  const pointerDownRef = useRef(false);
  const [open, setOpen] = useState(false);

  const cleanEmail = (email || '').trim();
  const cleanRole = (roleLabel || '').trim();

  const positionFallback = useCallback(() => {
    const trigger = triggerRef.current;
    const popover = popoverRef.current;
    if (!trigger || !popover || supportsAnchorArea()) return;
    const rect = trigger.getBoundingClientRect();
    const popRect = popover.getBoundingClientRect();
    const gap = 6;
    const margin = 16;
    const width = popRect.width || 256;
    const height = popRect.height || 360;
    let left = rect.right - width;
    if (left < margin) left = margin;
    if (left + width > window.innerWidth - margin) {
      left = Math.max(margin, window.innerWidth - width - margin);
    }
    let top = rect.bottom + gap;
    if (top + height > window.innerHeight - margin && rect.top - gap - height >= margin) {
      top = rect.top - gap - height;
    }
    popover.style.left = `${Math.round(left)}px`;
    popover.style.top = `${Math.round(top)}px`;
  }, []);

  const getMenuItems = useCallback((): MenuControlElement[] => {
    const group = groupRef.current;
    if (!group) return [];
    return Array.from(group.querySelectorAll<MenuControlElement>('button, a[href]')).filter(
      (el) => !('disabled' in el && el.disabled) && el.getAttribute('aria-disabled') !== 'true',
    );
  }, []);

  const closeMenu = useCallback((restoreFocus = false) => {
    const popover = popoverRef.current;
    if (supportsPopover() && popover?.hidePopover) {
      try {
        if (popover.matches(':popover-open')) popover.hidePopover();
      } catch {
        /* 浏览器不支持 :popover-open 时忽略 */
      }
    } else {
      setOpen(false);
    }
    if (restoreFocus) {
      triggerRef.current?.focus({ preventScroll: true });
    }
  }, []);

  // 早期锚点实现（支持 position-area 但 ToggleEvent 尚未带 source）时通过脚本挂显式锚点名。
  useEffect(() => {
    const trigger = triggerRef.current;
    const popover = popoverRef.current;
    if (!trigger || !popover) return;
    if (supportsAnchorArea() && !supportsToggleSource()) {
      const anchorName = `--um-anchor-${reactId}`;
      trigger.style.setProperty('anchor-name', anchorName);
      popover.style.setProperty('position-anchor', anchorName);
    }
  }, [reactId]);

  // 仅在浏览器缺少原生 focusgroup 时设置 ARIA menu/menuitem 角色与方向键回退。
  useEffect(() => {
    const group = groupRef.current;
    if (!group || supportsFocusGroup()) return;
    group.setAttribute('role', 'menu');
    for (const el of group.querySelectorAll<MenuControlElement>('button:not([role]), a[href]:not([role])')) {
      el.setAttribute('role', 'menuitem');
    }
    const onKeyDown = (event: KeyboardEvent) => {
      if (!['ArrowDown', 'ArrowUp', 'Home', 'End'].includes(event.key)) return;
      const items = getMenuItems();
      if (items.length === 0) return;
      const current = items.indexOf(document.activeElement as MenuControlElement);
      const next =
        event.key === 'Home'
          ? 0
          : event.key === 'End'
            ? items.length - 1
            : current < 0
              ? 0
              : (current + (event.key === 'ArrowUp' ? -1 : 1) + items.length) % items.length;
      event.preventDefault();
      event.stopImmediatePropagation();
      items[next]?.focus({ preventScroll: true });
    };
    group.addEventListener('keydown', onKeyDown, true);
    return () => group.removeEventListener('keydown', onKeyDown, true);
  }, [getMenuItems]);

  // 监听原生 popover toggle 事件：同步 aria-expanded、按需聚焦首项与位置回退。
  useEffect(() => {
    const popover = popoverRef.current;
    if (!popover || !supportsPopover()) return;
    const onToggle = (event: Event) => {
      const nextOpen = (event as ToggleEvent).newState === 'open';
      setOpen(nextOpen);
      if (nextOpen) {
        positionFallback();
        if (enterOnOpenRef.current) {
          enterOnOpenRef.current = false;
          getMenuItems()[0]?.focus({ preventScroll: true });
        } else {
          // 指针打开时保持焦点留在触发按钮（无可见聚焦环），使随后按 ↓ 也能进入菜单。
          triggerRef.current?.focus({ preventScroll: true });
        }
      } else {
        enterOnOpenRef.current = false;
      }
    };
    popover.addEventListener('toggle', onToggle);
    return () => popover.removeEventListener('toggle', onToggle);
  }, [getMenuItems, positionFallback]);

  // 打开态下的焦点移出关闭与视口尺寸变化定位回退。
  useEffect(() => {
    if (!open) return;
    const onFocusIn = (event: FocusEvent) => {
      const target = event.target as Node | null;
      if (!target) return;
      if (triggerRef.current?.contains(target) || popoverRef.current?.contains(target)) return;
      closeMenu(false);
    };
    const onResize = () => positionFallback();
    document.addEventListener('focusin', onFocusIn);
    window.addEventListener('resize', onResize);
    if (!supportsPopover()) {
      const onPointerDown = (event: PointerEvent) => {
        const target = event.target as Node | null;
        if (!target) return;
        if (triggerRef.current?.contains(target) || popoverRef.current?.contains(target)) return;
        setOpen(false);
      };
      const onEscape = (event: KeyboardEvent) => {
        if (event.key === 'Escape') closeMenu(true);
      };
      document.addEventListener('pointerdown', onPointerDown);
      document.addEventListener('keydown', onEscape);
      return () => {
        document.removeEventListener('focusin', onFocusIn);
        window.removeEventListener('resize', onResize);
        document.removeEventListener('pointerdown', onPointerDown);
        document.removeEventListener('keydown', onEscape);
      };
    }
    return () => {
      document.removeEventListener('focusin', onFocusIn);
      window.removeEventListener('resize', onResize);
    };
  }, [open, closeMenu, positionFallback]);

  const handleTriggerPointerDown = () => {
    pointerDownRef.current = true;
    enterOnOpenRef.current = false;
  };

  const handleTriggerClick = () => {
    const fromPointer = pointerDownRef.current;
    pointerDownRef.current = false;
    if (!fromPointer && !open) {
      enterOnOpenRef.current = true;
    }
    // 支持原生 Invoker commands 时交由浏览器 toggle-popover 处理；否则走脚本回退。
    if (supportsInvokerCommands()) return;
    const popover = popoverRef.current;
    const trigger = triggerRef.current;
    if (supportsPopover() && popover?.togglePopover) {
      if (supportsToggleSource() && trigger) {
        popover.togglePopover({ source: trigger });
      } else {
        popover.togglePopover();
      }
      return;
    }
    setOpen((prev) => {
      const next = !prev;
      if (next) {
        window.requestAnimationFrame(() => {
          positionFallback();
          if (enterOnOpenRef.current) {
            enterOnOpenRef.current = false;
            getMenuItems()[0]?.focus({ preventScroll: true });
          }
        });
      }
      return next;
    });
  };

  const handleTriggerKeyDown = (event: React.KeyboardEvent<HTMLButtonElement>) => {
    if (event.key === 'ArrowDown') {
      event.preventDefault();
      if (open) {
        getMenuItems()[0]?.focus({ preventScroll: true });
      } else {
        enterOnOpenRef.current = true;
        triggerRef.current?.click();
      }
    } else if (event.key === 'Enter' || event.key === ' ') {
      if (!open) {
        enterOnOpenRef.current = true;
      }
    }
  };

  const handlePopoverKeyDown = (event: React.KeyboardEvent<HTMLDivElement>) => {
    if (event.key === 'Escape') {
      event.preventDefault();
      closeMenu(true);
    }
  };

  const handleMenuKeyDown = (event: React.KeyboardEvent<HTMLDivElement>) => {
    if (event.key === 'Tab') {
      closeMenu(false);
    } else if (event.key === 'Escape') {
      event.preventDefault();
      closeMenu(true);
    }
  };

  const handleItemPointerMove = (event: React.PointerEvent<MenuControlElement>) => {
    if (event.pointerType === 'touch') return;
    const target = event.currentTarget;
    const hit = document.elementFromPoint(event.clientX, event.clientY);
    if (hit && target.contains(hit) && document.activeElement !== target) {
      target.focus({ preventScroll: true });
    }
  };

  const hasPopover = supportsPopover();

  const triggerCommandAttrs = {
    commandfor: menuId,
    command: 'toggle-popover',
  } as unknown as React.ComponentProps<typeof Button>;

  const popoverAttrs = (
    hasPopover ? { popover: 'auto' } : {}
  ) as unknown as React.HTMLAttributes<HTMLDivElement>;

  const focusgroupAttrs = {
    focusgroup: 'menu nomemory',
  } as unknown as React.HTMLAttributes<HTMLDivElement>;

  return (
    <>
      <Button
        id={triggerId}
        ref={triggerRef}
        htmlType="button"
        className="um-trigger"
        aria-haspopup="menu"
        aria-expanded={open}
        aria-label={`${copy.menuAriaLabel}：${displayName}`}
        title={cleanEmail ? `${displayName} (${cleanEmail})` : displayName}
        onPointerDown={handleTriggerPointerDown}
        onClick={handleTriggerClick}
        onKeyDown={handleTriggerKeyDown}
        data-nav="account-menu"
        {...triggerCommandAttrs}
      >
        <UserAvatar
          className="um-avatar"
          avatarUrl={avatarUrl}
          avatarSeed={avatarSeed}
          userId={userId}
          displayName={displayName}
          email={cleanEmail}
          role={roleLabel}
          size="md"
        />
      </Button>

      <div
        id={menuId}
        ref={popoverRef}
        className="um-popover"
        data-fallback-open={hasPopover ? undefined : open ? 'true' : 'false'}
        onKeyDown={handlePopoverKeyDown}
        {...popoverAttrs}
      >
        <div className="um-profile">
          <span className="um-avatar-wrap">
            <UserAvatar
              className="um-avatar um-avatar--lg"
              avatarUrl={avatarUrl}
              avatarSeed={avatarSeed}
              userId={userId}
              displayName={displayName}
              email={cleanEmail}
              role={roleLabel}
              size="lg"
            />
            <span className="um-online-dot" aria-hidden="true" />
          </span>
          <div className="um-profile-meta">
            <div className="um-profile-head">
              <div className="um-profile-name" title={displayName}>
                {displayName}
              </div>
              {cleanRole ? (
                <span className="um-role-badge" title={cleanRole}>
                  {cleanRole}
                </span>
              ) : null}
            </div>
            {cleanEmail ? (
              <div className="um-profile-email" title={cleanEmail}>
                {cleanEmail}
              </div>
            ) : null}
          </div>
        </div>

        <hr className="um-sep" />

        <div className="um-prefs">
          <div className="um-tile" data-pref="theme">
            <span className="um-tile-left">
              {themeMode === 'dark' ? <MoonIcon /> : <SunIcon />}
              <span>{copy.themeLabel}</span>
            </span>
            <Segmented<ThemeMode>
              className="um-toggle"
              aria-label={copy.themeLabel}
              value={themeMode}
              options={[
                { value: 'light', label: copy.themeLight },
                { value: 'dark', label: copy.themeDark },
              ]}
              onChange={(value) => onSelectTheme(value)}
            />
          </div>

          <div className="um-tile" data-pref="language">
            <span className="um-tile-left">
              <GlobeIcon />
              <span>{copy.languageLabel}</span>
            </span>
            <Segmented<Language>
              className="um-toggle"
              aria-label={copy.languageLabel}
              value={language}
              options={[
                { value: 'zh', label: copy.langZhShort },
                { value: 'en', label: copy.langEnShort },
              ]}
              onChange={(value) => onSelectLanguage(value)}
            />
          </div>
        </div>

        <hr className="um-sep" />

        <div
          ref={groupRef}
          className="um-menu"
          aria-labelledby={triggerId}
          onKeyDown={handleMenuKeyDown}
          {...focusgroupAttrs}
        >
          <Button
            htmlType="button"
            className="um-item"
            data-nav="account-settings"
            onPointerMove={handleItemPointerMove}
            onClick={() => {
              // 先把焦点还给头像按钮再打开弹窗：弹窗关闭时基座会把焦点还原到打开前聚焦的元素，也就是这个头像。
              closeMenu(true);
              onOpenAccountSettings();
            }}
          >
            <GearIcon />
            <span className="um-item-label">{copy.accountSettings}</span>
          </Button>

          <hr className="um-sep" />

          <Button
            htmlType="button"
            className="um-item"
            onPointerMove={handleItemPointerMove}
            onClick={() => {
              closeMenu(false);
              onOpenAbout();
            }}
          >
            <InfoIcon />
            <span className="um-item-label">{copy.aboutProduct}</span>
            <span className="um-item-hint">{version}</span>
          </Button>

          <hr className="um-sep" />

          <Button
            htmlType="button"
            className="um-item um-item--danger"
            onPointerMove={handleItemPointerMove}
            onClick={() => {
              closeMenu(false);
              onLogout();
            }}
          >
            <LogoutIcon />
            <span className="um-item-label">{copy.logout}</span>
          </Button>
        </div>
      </div>
    </>
  );
}
