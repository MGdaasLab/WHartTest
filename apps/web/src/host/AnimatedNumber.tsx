/**
 * 克制平滑的 KPI 递增数字组件：
 * - 首次挂载从 0 递增到目标值；后续目标值变化时从当前显示值平滑过渡到新值（不归零重来）。
 * - 仅在 `prefers-reduced-motion: no-preference` 下启用 `requestAnimationFrame` 插值；否则直接显示终值。
 * - 不加 aria-live，避免读屏器在 400ms 内反复播报中间帧；动画结束或取消时精确落到目标值。
 */
import { useEffect, useRef, useState } from 'react';
import {
  computeCountUpDuration,
  DEFAULT_COUNT_UP_DURATION_MS,
  interpolateCount,
  isReducedMotionPreferred,
  normalizeCountTarget,
  shouldAnimateCount,
} from '../lib/countUp';

export interface AnimatedNumberProps {
  /** 目标数值。 */
  value: number;
  /** 格式化函数（如 `formatCompactCount`）；默认四舍五入输出整数。 */
  format?: (n: number) => string;
  /** 最大动画时长（毫秒），默认 420ms；小幅变化会自动缩短。 */
  durationMs?: number;
  className?: string;
}

function defaultFormat(n: number): string {
  return String(Math.round(n));
}

export function AnimatedNumber({
  value,
  format = defaultFormat,
  durationMs = DEFAULT_COUNT_UP_DURATION_MS,
  className,
}: AnimatedNumberProps) {
  const target = normalizeCountTarget(value);
  const initialReduced = isReducedMotionPreferred();
  const initialStart = shouldAnimateCount(0, target, initialReduced) ? 0 : target;

  const [displayed, setDisplayed] = useState<number>(initialStart);
  const displayedRef = useRef<number>(initialStart);
  const formatRef = useRef(format);
  formatRef.current = format;

  useEffect(() => {
    const from = displayedRef.current;
    const reduced =
      isReducedMotionPreferred() || typeof window.requestAnimationFrame !== 'function';

    if (!shouldAnimateCount(from, target, reduced)) {
      displayedRef.current = target;
      setDisplayed(target);
      return undefined;
    }

    const effectiveDuration = computeCountUpDuration(from, target, durationMs);
    let rafId = 0;
    let startTs: number | null = null;
    let lastRenderedText = formatRef.current(from);

    const step = (ts: number) => {
      if (startTs === null) startTs = ts;
      const { value: nextVal, done } = interpolateCount(from, target, ts - startTs, effectiveDuration);
      displayedRef.current = nextVal;
      const nextText = formatRef.current(nextVal);
      if (done || nextText !== lastRenderedText) {
        lastRenderedText = nextText;
        setDisplayed(nextVal);
      }
      if (!done) {
        rafId = window.requestAnimationFrame(step);
      }
    };

    rafId = window.requestAnimationFrame(step);
    return () => {
      if (rafId) window.cancelAnimationFrame(rafId);
    };
  }, [target, durationMs]);

  return <span className={className}>{format(displayed)}</span>;
}
