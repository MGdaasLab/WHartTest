/**
 * 流程 SOP 右侧画布的纯几何与自动布局计算（零运行时依赖，便于单测）。
 *
 * 布局规则：
 * - 起止节点（任务输入 / 参考完成）尺寸紧凑，步骤节点统一卡片尺寸；
 * - 步骤数 <= 4 时单行从左到右一字排开；步骤数 > 4 时按每行 3 步折行排列，避免横向过长；
 * - 折行连线采用双段 S 形贝塞尔绕行到行间通道，避免穿过中间卡片。
 */

export const START_NODE_ID = '__start__';
export const END_NODE_ID = '__end__';

export interface CanvasPoint {
  x: number;
  y: number;
}

export interface CanvasSize {
  width: number;
  height: number;
}

export interface CanvasNodeBox extends CanvasPoint, CanvasSize {
  id: string;
}

export interface CanvasViewport {
  panX: number;
  panY: number;
  zoom: number;
}

export interface CanvasEdgeGeometry {
  id: string;
  fromId: string;
  toId: string;
  path: string;
  midX: number;
  midY: number;
  insertIndex: number | null;
}

export const TERMINAL_NODE_SIZE: CanvasSize = { width: 148, height: 68 };
export const STEP_NODE_SIZE: CanvasSize = { width: 272, height: 148 };

export const CANVAS_GAP_X = 68;
export const CANVAS_GAP_Y = 58;
export const CANVAS_PAD = 44;
export const MIN_ZOOM = 0.5;
export const MAX_ZOOM = 1.5;

export function clampZoom(value: number): number {
  if (!Number.isFinite(value)) return 1;
  return Math.min(MAX_ZOOM, Math.max(MIN_ZOOM, Math.round(value * 100) / 100));
}

/** 根据步骤 id 列表计算起止节点与各步骤节点的默认画布位置。 */
export function computeCanvasAutoLayout(stepIds: readonly string[]): Record<string, CanvasPoint> {
  const positions: Record<string, CanvasPoint> = {};
  const count = stepIds.length;
  const maxPerRow = count <= 4 ? Math.max(1, count) : 3;

  const startX = CANVAS_PAD;
  const stepStartX = startX + TERMINAL_NODE_SIZE.width + CANVAS_GAP_X;
  const firstRowY = CANVAS_PAD;

  positions[START_NODE_ID] = {
    x: startX,
    y: firstRowY + Math.round((STEP_NODE_SIZE.height - TERMINAL_NODE_SIZE.height) / 2),
  };

  let lastX = startX + TERMINAL_NODE_SIZE.width;
  let lastY = firstRowY;
  let lastCol = -1;

  for (let i = 0; i < count; i += 1) {
    const col = i % maxPerRow;
    const row = Math.floor(i / maxPerRow);
    const x = stepStartX + col * (STEP_NODE_SIZE.width + CANVAS_GAP_X);
    const y = firstRowY + row * (STEP_NODE_SIZE.height + CANVAS_GAP_Y);
    positions[stepIds[i]] = { x, y };
    lastX = x;
    lastY = y;
    lastCol = col;
  }

  const endFitsSameRow = count === 0 || lastCol < maxPerRow - 1 || count <= 4;
  if (endFitsSameRow) {
    const baseLeft = count === 0 ? startX + TERMINAL_NODE_SIZE.width : lastX + STEP_NODE_SIZE.width;
    positions[END_NODE_ID] = {
      x: baseLeft + CANVAS_GAP_X,
      y: lastY + Math.round((STEP_NODE_SIZE.height - TERMINAL_NODE_SIZE.height) / 2),
    };
  } else {
    const nextRow = Math.floor((count - 1) / maxPerRow) + 1;
    positions[END_NODE_ID] = {
      x: stepStartX,
      y:
        firstRowY +
        nextRow * (STEP_NODE_SIZE.height + CANVAS_GAP_Y) +
        Math.round((STEP_NODE_SIZE.height - TERMINAL_NODE_SIZE.height) / 2),
    };
  }

  return positions;
}

/** 计算节点 A 右端口到节点 B 左端口的 SVG 贝塞尔路径与中点坐标。 */
export function buildEdgeGeometry(
  id: string,
  fromBox: CanvasNodeBox,
  toBox: CanvasNodeBox,
  insertIndex: number | null,
): CanvasEdgeGeometry {
  const ax = fromBox.x + fromBox.width;
  const ay = fromBox.y + fromBox.height / 2;
  const bx = toBox.x;
  const by = toBox.y + toBox.height / 2;

  if (bx >= ax + 24) {
    const dx = Math.max(36, Math.round((bx - ax) * 0.48));
    const path = `M ${ax} ${ay} C ${ax + dx} ${ay}, ${bx - dx} ${by}, ${bx} ${by}`;
    return {
      id,
      fromId: fromBox.id,
      toId: toBox.id,
      path,
      midX: (ax + bx) / 2,
      midY: (ay + by) / 2,
      insertIndex,
    };
  }

  // 折行或回绕时经行间通道做 S 形平滑连接，避免穿过卡片本体。
  const midX = (ax + bx) / 2;
  const verticalSpan = Math.abs(by - ay);
  const midY =
    verticalSpan >= 60
      ? (ay + by) / 2
      : Math.max(fromBox.y + fromBox.height, toBox.y + toBox.height) + 28;
  const turn = 48;
  const path = [
    `M ${ax} ${ay}`,
    `C ${ax + turn} ${ay}, ${ax + turn} ${midY}, ${midX} ${midY}`,
    `C ${bx - turn} ${midY}, ${bx - turn} ${by}, ${bx} ${by}`,
  ].join(' ');

  return {
    id,
    fromId: fromBox.id,
    toId: toBox.id,
    path,
    midX,
    midY,
    insertIndex,
  };
}

/** 根据全部节点的包围盒计算居中且适配当前视口的 pan / zoom。 */
export function computeFitViewport(
  boxes: readonly CanvasNodeBox[],
  viewportWidth: number,
  viewportHeight: number,
): CanvasViewport {
  if (boxes.length === 0 || viewportWidth <= 0 || viewportHeight <= 0) {
    return { panX: 0, panY: 0, zoom: 1 };
  }
  let minX = Infinity;
  let minY = Infinity;
  let maxX = -Infinity;
  let maxY = -Infinity;
  for (const box of boxes) {
    if (box.x < minX) minX = box.x;
    if (box.y < minY) minY = box.y;
    if (box.x + box.width > maxX) maxX = box.x + box.width;
    if (box.y + box.height > maxY) maxY = box.y + box.height;
  }
  const contentW = Math.max(1, maxX - minX);
  const contentH = Math.max(1, maxY - minY);
  const pad = 40;
  const availW = Math.max(120, viewportWidth - pad * 2);
  const availH = Math.max(120, viewportHeight - pad * 2);
  const rawZoom = Math.min(availW / contentW, availH / contentH, 1);
  const zoom = clampZoom(rawZoom);
  const scaledW = contentW * zoom;
  const scaledH = contentH * zoom;
  const panX = Math.round((viewportWidth - scaledW) / 2 - minX * zoom);
  const panY = Math.round((viewportHeight - scaledH) / 2 - minY * zoom);
  return { panX, panY, zoom };
}
