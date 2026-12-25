/**
 * 配合 CSS `left: 50%; translate: calc(-50% + var(--popover-shift-x, 0px)) 0` 使用的居中下拉防溢出 Hook：
 * 优先以触发按钮水平居中显示；仅当面板靠近左右视口边缘时，在绘制前写入最小水平偏移 `--popover-shift-x` 避免裁切。
 */
import { useLayoutEffect, type RefObject } from 'react';
import { computeHorizontalViewportShift } from './dropdownPosition';

export function useCenteredDropdownClamp(
  open: boolean,
  panelRef: RefObject<HTMLElement>,
  edge = 16,
): void {
  useLayoutEffect(() => {
    if (!open) return;
    const panel = panelRef.current;
    if (!panel) return;

    const clamp = () => {
      const el = panelRef.current;
      if (!el) return;
      el.style.setProperty('--popover-shift-x', '0px');
      const rect = el.getBoundingClientRect();
      const shift = computeHorizontalViewportShift(rect.left, rect.right, window.innerWidth, edge);
      el.style.setProperty('--popover-shift-x', `${shift}px`);
    };

    clamp();
    const raf = window.requestAnimationFrame(clamp);
    window.addEventListener('resize', clamp);
    let observer: ResizeObserver | null = null;
    if (typeof ResizeObserver !== 'undefined') {
      observer = new ResizeObserver(clamp);
      observer.observe(panel);
    }
    return () => {
      window.cancelAnimationFrame(raf);
      window.removeEventListener('resize', clamp);
      observer?.disconnect();
    };
  }, [open, panelRef, edge]);
}
