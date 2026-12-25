/**
 * 抽屉拖拽调宽纯数学工具（零依赖叶子模块，便于单测）：
 * - 统一全平台所有抽屉的最大宽度上限为当前视口宽度的 2/3；
 * - 无偏好时的默认宽度为视口 40%（随屏幕缩放，触底最小宽）；
 * - 负责最小/最大边界收敛、指针左边缘拖拽增量计算与键盘分步调整。
 */

export const DRAWER_MAX_VIEWPORT_RATIO = 2 / 3;
export const DRAWER_DEFAULT_VIEWPORT_RATIO = 0.4;
export const DRAWER_DEFAULT_MIN_WIDTH = 360;
export const DRAWER_MOBILE_BREAKPOINT = 640;
export const DRAWER_KEYBOARD_STEP = 24;
export const DRAWER_KEYBOARD_LARGE_STEP = 64;

export function computeDrawerMaxWidth(
  viewportWidth: number,
  minWidth = DRAWER_DEFAULT_MIN_WIDTH,
): number {
  const safeMin = Number.isFinite(minWidth) && minWidth > 0 ? Math.round(minWidth) : DRAWER_DEFAULT_MIN_WIDTH;
  const safeViewport = Number.isFinite(viewportWidth) && viewportWidth > 0 ? viewportWidth : 1440;
  return Math.max(safeMin, Math.floor(safeViewport * DRAWER_MAX_VIEWPORT_RATIO));
}

/** 无存储偏好时的默认宽度 = 视口 40%，触底最小宽（1920 → 768、1440 → 576）。 */
export function computeDrawerDefaultWidth(viewportWidth: number, minWidth: number): number {
  const safeMin = Number.isFinite(minWidth) && minWidth > 0 ? Math.round(minWidth) : DRAWER_DEFAULT_MIN_WIDTH;
  const safeViewport = Number.isFinite(viewportWidth) && viewportWidth > 0 ? viewportWidth : 1440;
  return Math.max(safeMin, Math.round(safeViewport * DRAWER_DEFAULT_VIEWPORT_RATIO));
}

export function clampDrawerWidthValue(
  value: number,
  minWidth: number,
  viewportWidth: number,
): number {
  const safeMin = Number.isFinite(minWidth) && minWidth > 0 ? Math.round(minWidth) : DRAWER_DEFAULT_MIN_WIDTH;
  const maxWidth = computeDrawerMaxWidth(viewportWidth, safeMin);
  const safeVal = Number.isFinite(value) ? Math.round(value) : safeMin;
  return Math.min(Math.max(safeVal, safeMin), maxWidth);
}

/** 右侧抽屉向左拖（clientX 减小）变宽、向右拖变窄。 */
export function computeDraggedDrawerWidth(
  startWidth: number,
  startX: number,
  clientX: number,
  minWidth: number,
  viewportWidth: number,
): number {
  return clampDrawerWidthValue(startWidth + (startX - clientX), minWidth, viewportWidth);
}

/** 键盘调整：ArrowLeft 加宽、ArrowRight 变窄（Shift 大步）、Home 最小、End 最大、Enter/Space 还原默认。 */
export function computeKeyboardDrawerWidth(
  key: string,
  shiftKey: boolean,
  currentWidth: number,
  defaultWidth: number,
  minWidth: number,
  viewportWidth: number,
): number | null {
  const step = shiftKey ? DRAWER_KEYBOARD_LARGE_STEP : DRAWER_KEYBOARD_STEP;
  switch (key) {
    case 'ArrowLeft':
      return clampDrawerWidthValue(currentWidth + step, minWidth, viewportWidth);
    case 'ArrowRight':
      return clampDrawerWidthValue(currentWidth - step, minWidth, viewportWidth);
    case 'Home':
      return clampDrawerWidthValue(minWidth, minWidth, viewportWidth);
    case 'End':
      return computeDrawerMaxWidth(viewportWidth, minWidth);
    case 'Enter':
    case ' ':
      return clampDrawerWidthValue(defaultWidth, minWidth, viewportWidth);
    default:
      return null;
  }
}
