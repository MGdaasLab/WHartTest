/**
 * 仪表盘 KPI 数值递增插值的纯函数叶子模块（零依赖，便于单测）。
 * 设计约束：短促克制（默认 420ms ease-out）、小幅变化自适应缩短、严格遵循 prefers-reduced-motion。
 */

export const DEFAULT_COUNT_UP_DURATION_MS = 420;

/** 三次 ease-out：快起稳落、不回弹。 */
export function easeOutCubic(t: number): number {
  if (!Number.isFinite(t) || t <= 0) return 0;
  if (t >= 1) return 1;
  const inv = 1 - t;
  return 1 - inv * inv * inv;
}

/** 将输入归一化为有限数值（非有限值回落为 0）。 */
export function normalizeCountTarget(value: number): number {
  return Number.isFinite(value) ? value : 0;
}

/**
 * 判断本次数值变化是否需要执行递增动画：
 * - 开启减少动效（prefers-reduced-motion: reduce）或无运行环境时直接静态展示；
 * - 目标值未变或首次从 0 到 0/1 这类极小值不硬凑动画。
 */
export function shouldAnimateCount(from: number, to: number, reducedMotion: boolean): boolean {
  if (reducedMotion) return false;
  if (!Number.isFinite(from) || !Number.isFinite(to)) return false;
  if (Math.round(from) === Math.round(to)) return false;
  if (from === 0 && Math.abs(to) <= 1) return false;
  return true;
}

/** 按变化幅度自适应收紧时长，避免 0→3 这种小数字被拉得拖沓。 */
export function computeCountUpDuration(
  from: number,
  to: number,
  maxDurationMs: number = DEFAULT_COUNT_UP_DURATION_MS,
): number {
  const safeMax = Number.isFinite(maxDurationMs) && maxDurationMs > 0 ? maxDurationMs : DEFAULT_COUNT_UP_DURATION_MS;
  const delta = Math.abs(to - from);
  if (delta <= 5) return Math.min(safeMax, 220);
  if (delta <= 20) return Math.min(safeMax, 300);
  return safeMax;
}

/** 计算给定已过毫秒数对应的当前插值与是否结束；结束后精确落到目标值。 */
export function interpolateCount(
  from: number,
  to: number,
  elapsedMs: number,
  durationMs: number,
): { value: number; done: boolean } {
  if (!Number.isFinite(durationMs) || durationMs <= 0 || elapsedMs >= durationMs) {
    return { value: to, done: true };
  }
  if (!Number.isFinite(elapsedMs) || elapsedMs <= 0) {
    return { value: from, done: false };
  }
  const progress = easeOutCubic(elapsedMs / durationMs);
  return {
    value: from + (to - from) * progress,
    done: false,
  };
}

/**
 * 默认静态安全：无浏览器环境或开启减少动效时返回 true（禁用动画）。
 * 仅在浏览器显式处于 `prefers-reduced-motion: no-preference` 时启用递增动画。
 */
export function isReducedMotionPreferred(): boolean {
  if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') {
    return true;
  }
  return !window.matchMedia('(prefers-reduced-motion: no-preference)').matches;
}
