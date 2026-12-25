import { useEffect, useRef } from 'react';
import { getBridge } from '../api';

function isModalVisible(element: HTMLElement): boolean {
  const style = window.getComputedStyle(element);
  return (
    element.getClientRects().length > 0 &&
    style.display !== 'none' &&
    style.visibility !== 'hidden' &&
    element.getAttribute('aria-hidden') !== 'true'
  );
}

function hasVisibleModal(): boolean {
  if (typeof document === 'undefined') return false;
  // antd Drawer renders no .ant-modal-wrap; the plugin's drawers extend the host mask too.
  const modalOpen = Array.from(document.querySelectorAll<HTMLElement>('.ant-modal-wrap')).some(isModalVisible);
  const drawerOpen = Array.from(document.querySelectorAll<HTMLElement>('.ant-drawer-open')).some(isModalVisible);
  return modalOpen || drawerOpen;
}

function getVisibleDrawerWidth(): number {
  if (typeof document === 'undefined') return 0;
  return Array.from(
    document.querySelectorAll<HTMLElement>('.ant-drawer-content-wrapper'),
  ).reduce((width, element) => {
    if (element.closest('.ant-drawer-open') === null || !isModalVisible(element)) return width;
    return Math.max(width, Math.round(element.getBoundingClientRect().width));
  }, 0);
}

function hasMaximizedModal(): boolean {
  if (typeof document === 'undefined') return false;
  return Array.from(
    document.querySelectorAll<HTMLElement>('.ant-modal.app-dialog.is-maximized'),
  ).some(isModalVisible);
}

/**
 * The T2 plugin draws its in-iframe modal mask while the host draws the complementary mask over
 * its own shell. When a modal asks to maximize, report `expanded` so the host can lift this
 * iframe to the browser viewport and make "100vh" mean the full host viewport instead of the slot.
 */
export function usePluginModalMask(enabled: boolean): void {
  const surfaceRef = useRef({ open: false, expanded: false, width: 0 });
  const timerRef = useRef<number | null>(null);

  useEffect(() => {
    if (!enabled || typeof MutationObserver === 'undefined' || !document.body) return undefined;

    const send = (open: boolean, expanded: boolean, width = 0) => {
      surfaceRef.current = { open, expanded, width };
      try {
        void getBridge()
          .rpc('host.modal.mask', { open, expanded, width }, 2000)
          .catch(() => {
            // The plugin still works when connected to an older host without expanded support.
          });
      } catch {
        // Bridge is unavailable in tests / early lifecycle; the in-iframe modal still works.
      }
    };

    const sync = () => {
      if (timerRef.current !== null) window.clearTimeout(timerRef.current);
      timerRef.current = window.setTimeout(() => {
        timerRef.current = null;
        const open = hasVisibleModal();
        const expanded = open && hasMaximizedModal();
        const width = open ? getVisibleDrawerWidth() : 0;
        const prev = surfaceRef.current;
        if (open !== prev.open || expanded !== prev.expanded || width !== prev.width) {
          send(open, expanded, width);
        }
      }, 0);
    };

    sync();
    const observer = new MutationObserver(sync);
    observer.observe(document.body, {
      childList: true,
      subtree: true,
      attributes: true,
      attributeFilter: ['style', 'class', 'aria-hidden'],
    });
    window.addEventListener('resize', sync);

    return () => {
      observer.disconnect();
      window.removeEventListener('resize', sync);
      if (timerRef.current !== null) {
        window.clearTimeout(timerRef.current);
        timerRef.current = null;
      }
      // Never leave a stale fullscreen iframe behind after leaving the page / reload.
      if (surfaceRef.current.open || surfaceRef.current.expanded) send(false, false, 0);
    };
  }, [enabled]);
}
