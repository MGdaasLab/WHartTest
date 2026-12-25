/**
 * 向下展开的绝对定位按钮浮层（默认 left: 50%; translate: -50% 居中）的零依赖水平视口夹紧计算。
 * 当浮层居中后仍在视口安全区内时返回 0；贴近左/右视口边缘时返回最小水平微调像素，确保不裁切、不产生横向滚动。
 */
export function computeHorizontalViewportShift(
  left: number,
  right: number,
  viewportWidth: number,
  edge = 16,
): number {
  if (!Number.isFinite(left) || !Number.isFinite(right) || !Number.isFinite(viewportWidth)) {
    return 0;
  }
  const width = Math.max(0, right - left);
  const safeSpan = viewportWidth - edge * 2;
  if (safeSpan <= 0 || width >= safeSpan) {
    return Math.round((viewportWidth - width) / 2 - left);
  }
  if (left < edge) {
    return Math.round(edge - left);
  }
  if (right > viewportWidth - edge) {
    return Math.round(viewportWidth - edge - right);
  }
  return 0;
}
