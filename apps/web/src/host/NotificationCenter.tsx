/**
 * 顶栏通知中心：铃铛 + 未读红点 + 锚定右上角下拉收件箱（原生 Popover）。
 * 收件箱只读写成员自己的站内信（登录即可，不需要 notification.edit）。
 * 未读数每 30 秒轮询一次（页面隐藏时不轮询），任意写请求成功后立即刷新，
 * 所以自己触发的通知不必等下一个轮询周期。
 * 标记已读是乐观更新：服务端没能落库（如 503）时就地还原并提示，不会显示成已读。
 * 列表滚动到接近底部时自动续下一页（懒加载），页脚不再提供「加载更多」按钮。
 * 下拉只是收件箱，页脚没有设置类入口：个人通知设置在头像菜单的「账号设置 → 通知设置」，
 * 平台级的通知管理（通道 / 策略 / 发送记录）在「系统管理」子菜单。
 */
import React, { useCallback, useEffect, useId, useRef, useState } from 'react';
import {
  NOTIFICATION_PAGE_SIZE,
  describeNotificationError,
  formatNotificationTs,
  formatRelativeTime,
  notificationsApi,
  type NotificationDelivery,
} from '../pages/notifications/Notifications.api';
import { WRITE_SUCCEEDED_EVENT } from '../lib/api';
import { navigate, useLocationPath } from '../router';
import { shellCopy } from './i18n';
import { useTheme } from './ThemeProvider';
import './NotificationCenter.css';
import { Button } from 'antd';
import { Bell } from 'lucide-react';


const POLL_MS = 30_000;

type PopoverElement = HTMLDivElement & {
  showPopover?: (options?: { source?: HTMLElement }) => void;
  hidePopover?: () => void;
  togglePopover?: (options?: boolean | { force?: boolean; source?: HTMLElement }) => boolean;
};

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

function BellIcon() {
  return (
    <Bell size={16} />
  );
}

function useUnreadCount(): {
  unread: number;
  adjust: (delta: number) => void;
  sync: (value: number) => void;
} {
  const [unread, setUnread] = useState(0);
  const path = useLocationPath();

  useEffect(() => {
    let alive = true;
    const refresh = () => {
      // 页面在后台时不轮询；回到前台时由 visibilitychange 立即刷新。
      if (document.visibilityState === 'hidden') return;
      notificationsApi
        .unreadCount()
        .then((result) => {
          if (alive) setUnread(result.unread);
        })
        .catch(() => {
          /* 未读数拿不到时保持上一次的值：红点是辅助信息，不弹错误 */
        });
    };
    refresh();
    const timer = window.setInterval(refresh, POLL_MS);
    const onVisible = () => {
      if (document.visibilityState === 'visible') refresh();
    };
    document.addEventListener('visibilitychange', onVisible);
    // 写请求成功（比如刚改了模型配置）可能立即产生通知：防抖后马上刷新未读数。
    let debounce: number | undefined;
    const onWrite = (event: Event) => {
      const changedPath = String((event as CustomEvent<{ path?: string }>).detail?.path ?? '');
      // 自己的已读操作由收件箱就地更新，不必再请求一次。
      if (changedPath.startsWith('/api/v1/notifications/me')) return;
      window.clearTimeout(debounce);
      debounce = window.setTimeout(refresh, 300);
    };
    window.addEventListener(WRITE_SUCCEEDED_EVENT, onWrite);
    return () => {
      alive = false;
      window.clearInterval(timer);
      window.clearTimeout(debounce);
      document.removeEventListener('visibilitychange', onVisible);
      window.removeEventListener(WRITE_SUCCEEDED_EVENT, onWrite);
    };
  }, [path]);

  const adjust = useCallback((delta: number) => {
    setUnread((value) => Math.max(0, value + delta));
  }, []);
  const sync = useCallback((value: number) => {
    setUnread(Math.max(0, value));
  }, []);
  return { unread, adjust, sync };
}

function dotClassOf(item: NotificationDelivery): string {
  if (item.readAt) return 'ncn-dot';
  if (item.level === 'critical') return 'ncn-dot is-unread ncn-dot--critical';
  if (item.level === 'warning') return 'ncn-dot is-unread ncn-dot--warning';
  return 'ncn-dot is-unread';
}

export function NotificationCenter() {
  const { language, dateFormat } = useTheme();
  const t = shellCopy(language);
  const path = useLocationPath();
  const { unread, adjust: onRead, sync: onUnreadSync } = useUnreadCount();

  const reactId = useId().replace(/[^a-zA-Z0-9_-]/g, '');
  const triggerId = `ncn-trigger-${reactId}`;
  const panelId = `ncn-panel-${reactId}`;

  const triggerRef = useRef<HTMLAnchorElement | HTMLButtonElement | null>(null);
  const popoverRef = useRef<PopoverElement | null>(null);

  const [open, setOpen] = useState(false);
  const [unreadOnly, setUnreadOnly] = useState(false);
  const [items, setItems] = useState<NotificationDelivery[]>([]);
  const [total, setTotal] = useState(0);
  const [page, setPage] = useState(0);
  // 续页拿回空页：视为已到底。total 与实际可拉取的条数不一致时，避免反复请求同一位置。
  const [exhausted, setExhausted] = useState(false);
  const [loading, setLoading] = useState(true);
  const [loadingMore, setLoadingMore] = useState(false);
  const [failure, setFailure] = useState<unknown>(null);
  const [reloadTick, setReloadTick] = useState(0);
  // 正在标记已读的那一条：等待服务端落库期间该行给出等待态，并挡住重复点击。
  const [markingId, setMarkingId] = useState<string | null>(null);

  const seenUnread = useRef(unread);
  // 已读操作的代数：请求发出后又标记过已读时，那份列表里的未读数是旧的，不能拿来同步红点。
  const readGen = useRef(0);
  // 当前在途的收件箱请求。同一时刻只承认最新一次：发新请求前先取消上一个，
  // 迟到的响应（比如上一个筛选下很慢的「加载更多」）不能再写进当前列表，被取消的请求也不算加载失败。
  const inflight = useRef<AbortController | null>(null);
  const openRef = useRef(open);
  openRef.current = open;
  const unreadNow = useRef(unread);
  unreadNow.current = unread;

  const positionFallback = useCallback(() => {
    const trigger = triggerRef.current;
    const popover = popoverRef.current;
    if (!trigger || !popover || supportsAnchorArea()) return;
    const rect = trigger.getBoundingClientRect();
    const popRect = popover.getBoundingClientRect();
    const gap = 6;
    const margin = 16;
    const width = popRect.width || Math.min(344, window.innerWidth - margin * 2);
    const height = popRect.height || 240;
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

  const closePopover = useCallback((restoreFocus = false) => {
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

  // 支持 CSS Anchor Positioning 时为触发器与面板绑定唯一显式锚点名，
  // 确保无论是 commandfor 还是脚本 togglePopover() 都能可靠锚定在铃铛右缘下方。
  useEffect(() => {
    const trigger = triggerRef.current;
    const popover = popoverRef.current;
    if (!trigger || !popover || !supportsAnchorArea()) return;
    const anchorName = `--ncn-anchor-${reactId}`;
    trigger.style.setProperty('anchor-name', anchorName);
    popover.style.setProperty('position-anchor', anchorName);
  }, [reactId]);

  // 监听原生 popover beforetoggle / toggle 事件：
  // beforetoggle 在不支持锚点定位时先就位避免首帧闪烁；toggle 同步 React 打开态。
  useEffect(() => {
    const popover = popoverRef.current;
    if (!popover || !supportsPopover()) return;
    const onBeforeToggle = (event: Event) => {
      if ((event as ToggleEvent).newState === 'open') {
        positionFallback();
      }
    };
    const onToggle = (event: Event) => {
      const nextOpen = (event as ToggleEvent).newState === 'open';
      setOpen(nextOpen);
      if (nextOpen) {
        positionFallback();
      }
    };
    popover.addEventListener('beforetoggle', onBeforeToggle);
    popover.addEventListener('toggle', onToggle);
    return () => {
      popover.removeEventListener('beforetoggle', onBeforeToggle);
      popover.removeEventListener('toggle', onToggle);
    };
  }, [positionFallback]);

  // 路由变化时自动收起下拉面板。
  useEffect(() => {
    if (openRef.current) {
      closePopover(false);
    }
  }, [path, closePopover]);

  // 打开态下：监听视口变化重算回退定位；不支持原生 popover 时补点外关闭与 Escape 退回焦点。
  useEffect(() => {
    if (!open) return;
    const onResize = () => positionFallback();
    window.addEventListener('resize', onResize);
    if (!supportsPopover()) {
      const onPointerDown = (event: PointerEvent) => {
        const target = event.target as Node | null;
        if (!target) return;
        if (triggerRef.current?.contains(target) || popoverRef.current?.contains(target)) return;
        setOpen(false);
      };
      const onEscape = (event: KeyboardEvent) => {
        if (event.key === 'Escape') {
          event.preventDefault();
          closePopover(true);
        }
      };
      document.addEventListener('pointerdown', onPointerDown);
      document.addEventListener('keydown', onEscape);
      return () => {
        window.removeEventListener('resize', onResize);
        document.removeEventListener('pointerdown', onPointerDown);
        document.removeEventListener('keydown', onEscape);
      };
    }
    return () => {
      window.removeEventListener('resize', onResize);
    };
  }, [open, closePopover, positionFallback]);

  const loadPage = useCallback(
    async (target: number, append: boolean) => {
      inflight.current?.abort();
      const controller = new AbortController();
      inflight.current = controller;
      const isCurrent = () => inflight.current === controller;
      const readGenAtStart = readGen.current;
      try {
        const result = await notificationsApi.inbox(
          { unread: unreadOnly, page: target, pageSize: NOTIFICATION_PAGE_SIZE },
          controller.signal,
        );
        if (!isCurrent()) return;
        setItems((prev) => (append ? [...prev, ...result.items] : result.items));
        setTotal(result.total);
        setPage(result.page || target);
        setExhausted(append && result.items.length === 0);
        setFailure(null);
        if (
          !append &&
          typeof result.unread === 'number' &&
          readGenAtStart === readGen.current
        ) {
          // 列表与未读数来自服务端同一次读取：以它为准。未读数轮询（30s）与写请求后的
          // 刷新都可能落在服务端异步分发之前，光靠它们会出现「列表有未读、铃铛没有红点」。
          onUnreadSync(result.unread);
          seenUnread.current = result.unread;
        }
      } catch (err) {
        if (isCurrent()) setFailure(err);
      } finally {
        if (isCurrent()) {
          // 请求落定（成功或失败）后清掉在途标记：滚动触底以它为同步依据判断能否续页。
          inflight.current = null;
          setLoading(false);
          setLoadingMore(false);
        }
      }
    },
    [unreadOnly, onUnreadSync],
  );

  // 滚动触底自动续页（替代「加载更多」按钮）。是否在途以 inflight 引用为准：
  // 它在发请求时同步写入，同一批滚动事件在重渲染前不会打出重复请求。
  const loadMore = useCallback(() => {
    if (inflight.current || exhausted) return;
    if (items.length >= total) return;
    setLoadingMore(true);
    void loadPage(page + 1, true);
  }, [exhausted, items.length, total, page, loadPage]);

  const handleListScroll = (event: React.UIEvent<HTMLDivElement>) => {
    const el = event.currentTarget;
    // 距底不足约一行（48px）就开始续页，滚到底时下一页往往已经就位。
    if (el.scrollHeight - el.scrollTop - el.clientHeight > 48) return;
    loadMore();
  };

  // 打开下拉、切换筛选或手动重试时回到第 1 页重新拉取；关闭或切换筛选时取消在途请求。
  useEffect(() => {
    if (!open) return undefined;
    setLoading(true);
    void loadPage(1, false);
    return () => {
      inflight.current?.abort();
      inflight.current = null;
    };
  }, [open, loadPage, reloadTick]);

  // 打开期间来了新通知（未读数变大）：回到第 1 页刷新；自己标记已读造成的减少不重拉。
  useEffect(() => {
    if (open && unread > seenUnread.current) {
      setLoading(true);
      void loadPage(1, false);
    }
    seenUnread.current = unread;
  }, [open, unread, loadPage]);

  // 列表高度变化（如数据加载完毕）后，若走 JS 定位回退则补一次边缘校验。
  useEffect(() => {
    if (open && !supportsAnchorArea()) {
      positionFallback();
    }
  }, [open, items.length, loading, failure, positionFallback]);

  // 角标还原成「点击前」的值，而不是把减掉的数加回去：等待期间轮询可能已经把角标刷回服务端的数。
  const restoreUnread = (before: number) => {
    seenUnread.current = before;
    onRead(before - unreadNow.current);
  };

  const openItem = async (item: NotificationDelivery) => {
    if (!item.readAt) {
      const stamp = new Date().toISOString();
      readGen.current += 1;
      setItems((prev) => prev.map((entry) => (entry.id === item.id ? { ...entry, readAt: stamp } : entry)));
      onRead(-1);
      setMarkingId(item.id);
      try {
        await notificationsApi.markRead([item.id]);
      } catch (err) {
        setItems((prev) =>
          prev.map((entry) => (entry.id === item.id && entry.readAt === stamp ? { ...entry, readAt: '' } : entry)),
        );
        restoreUnread(unread);
        setFailure(err);
        return;
      } finally {
        setMarkingId(null);
      }
    }
    // 等待标记期间用户已经关掉面板：不再跳转。
    if (item.link && openRef.current) {
      closePopover(false);
      navigate(item.link);
    }
  };

  const markAll = async () => {
    if (!unread) return;
    const stamp = new Date().toISOString();
    readGen.current += 1;
    const previousItems = items;
    const previousTotal = total;
    // 服务端标记的是「全部」未读（不只是当前筛选下已加载的那些），未读数直接归零。
    setItems((prev) => (unreadOnly ? [] : prev.map((entry) => (entry.readAt ? entry : { ...entry, readAt: stamp }))));
    if (unreadOnly) setTotal(0);
    onRead(-unread);
    try {
      await notificationsApi.markAllRead();
    } catch (err) {
      setItems((prev) => {
        if (unreadOnly) return prev.length === 0 ? previousItems : prev;
        return prev.map((entry) => (entry.readAt === stamp ? { ...entry, readAt: '' } : entry));
      });
      if (unreadOnly) setTotal(previousTotal);
      restoreUnread(unread);
      setFailure(err);
    }
  };

  const handleTriggerClick = () => {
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
        window.requestAnimationFrame(() => positionFallback());
      }
      return next;
    });
  };

  const aria = t.notificationsAria(unread);
  const error = failure ? describeNotificationError(failure, language) : null;
  const timeOf = (item: NotificationDelivery) =>
    formatRelativeTime(item.createdAt, language) ?? formatNotificationTs(item.createdAt, dateFormat);
  const extraMetaOf = (item: NotificationDelivery) => {
    const parts: string[] = [];
    if (typeof item.payload.groupLabel === 'string' && item.payload.groupLabel) parts.push(item.payload.groupLabel);
    if (item.repeatCount > 1) parts.push(t.notificationRepeated(item.repeatCount));
    return parts.join(' · ');
  };

  const hasPopover = supportsPopover();
  const triggerCommandAttrs = {
    commandfor: panelId,
    command: 'toggle-popover',
  } as unknown as React.ComponentProps<typeof Button>;
  const popoverAttrs = (
    hasPopover ? { popover: 'auto' } : {}
  ) as unknown as React.HTMLAttributes<HTMLDivElement>;

  return (
    <>
      <Button
        id={triggerId}
        ref={triggerRef}
        htmlType="button"
        aria-label={aria}
        title={aria}
        aria-expanded={open}
        aria-controls={panelId}
        onClick={handleTriggerClick}
        {...triggerCommandAttrs}
        variant='text'
      >
        <BellIcon />
        {unread > 0 ? <span className="ncn-unread-dot" aria-hidden="true" /> : null}
      </Button>

      <div
        id={panelId}
        ref={popoverRef}
        className="ncn-popover"
        role="region"
        aria-label={t.notificationsTitle}
        data-fallback-open={hasPopover ? undefined : open ? 'true' : 'false'}
        {...popoverAttrs}
      >
        <div className="ncn-head">
          <div className="ncn-head-left">
            <div className="ncn-filter" role="group" aria-label={t.notificationsTitle}>
              <Button
                htmlType="button"
                className={unreadOnly ? 'ncn-filter-pill' : 'ncn-filter-pill is-active'}
                aria-pressed={!unreadOnly}
                onClick={() => setUnreadOnly(false)}
              >
                {t.notificationsAll}
              </Button>
              <Button
                htmlType="button"
                className={unreadOnly ? 'ncn-filter-pill is-active' : 'ncn-filter-pill'}
                aria-pressed={unreadOnly}
                onClick={() => setUnreadOnly(true)}
              >
                <span>{t.notificationsUnreadOnly}</span>
                {unread > 0 ? <span className="ncn-filter-count">{unread > 99 ? '99+' : unread}</span> : null}
              </Button>
            </div>
          </div>
          <Button
            htmlType="button"
            className="ncn-read-all"
            onClick={() => void markAll()}
            disabled={!unread}
          >
            {t.markAllRead}
          </Button>
        </div>

        {error ? (
          <div className="callout callout--danger ncn-notice" role="alert">
            <span>{error.message}</span>
            <Button
              htmlType="button"
              className="inline-retry ncn-retry"
              onClick={() => setReloadTick((value) => value + 1)}
            >
              {t.retry}
            </Button>
          </div>
        ) : null}

        <div className="ncn-list-wrap" onScroll={handleListScroll}>
          {loading && items.length === 0 ? (
            <div className="ncn-state" role="status">
              {t.notificationsLoading}
            </div>
          ) : null}
          {!loading && !error && items.length === 0 ? (
            <div className="ncn-state">{unreadOnly ? t.noUnreadNotifications : t.noNotifications}</div>
          ) : null}
          {items.length > 0 ? (
            <ul className="ncn-list" aria-busy={loading || loadingMore}>
              {items.map((item) => {
                const extraMeta = extraMetaOf(item);
                return (
                  <li key={item.id} data-notification-id={item.id}>
                    <div
                      className={[
                        'ncn-item',
                        item.readAt ? '' : 'is-unread',
                        markingId === item.id ? 'is-disabled' : '',
                      ]
                        .filter(Boolean)
                        .join(' ')}
                      onClick={() => {
                        if (markingId !== item.id) void openItem(item);
                      }}
                      aria-disabled={markingId === item.id}
                      aria-busy={markingId === item.id}
                    >
                      <span className={dotClassOf(item)} aria-hidden="true" />
                      <span className="ncn-body">
                        <span className="ncn-title">{item.title}</span>
                        {item.body ? <span className="ncn-desc">{item.body}</span> : null}
                        {extraMeta ? <span className="ncn-submeta">{extraMeta}</span> : null}
                      </span>
                      <span className="ncn-time">{timeOf(item)}</span>
                    </div>
                  </li>
                );
              })}
            </ul>
          ) : null}
        </div>

        {/* 页脚只在还有下一页时占位（续页等待态在里面显隐，列表高度不跳）；全部加载完就不再渲染。
            下拉里没有设置类入口：个人通知设置在「账号设置」，通知管理在「系统管理」。 */}
        {items.length < total ? (
          <div className="ncn-foot">
            {loadingMore ? (
              <span className="ncn-foot-status" role="status">
                {t.notificationsLoading}
              </span>
            ) : null}
          </div>
        ) : null}
      </div>
    </>
  );
}
