/**
 * 项目概览自定义态的动效几何（零依赖叶子模块：apps/web/tests/overviewMotion.test.ts 由 node --test 直接执行）：
 * FLIP 的位移计算（flipDelta）与账（FlipBook：哪次提交停 / 起哪些过渡）、自由网格的吸附（cellMetricsOf / snapPlacement /
 * snapSize）与时长 / 缓动常量。页面与样式都从这里取时长，不各写一份。
 */

/** 一个盒子（栅格坐标，原点是栅格左上角）。 */
export interface Box {
  left: number;
  top: number;
  width: number;
  height: number;
}

export interface Point {
  x: number;
  y: number;
}

/** 隐藏 / 添加 / 改尺寸 / 换位的过渡时长，拖动落位同一时长（毫秒）。 */
export const FLIP_MS = 200;
/** 在卡片上（不是手柄）按住多久算拿起（毫秒）。 */
export const LONG_PRESS_MS = 250;
/** 按住后移动超过这个距离就不算长按（是在滚动 / 划选，像素）。 */
export const LONG_PRESS_SLOP = 6;
/** 拿起后的放大比例（手机小组件的观感）。 */
export const LIFT_SCALE = 1.04;
/** 快出慢收。 */
export const EASE_OUT = 'cubic-bezier(0.22, 1, 0.36, 1)';

/** FLIP 的 Invert：先反向位移多少（dx / dy）、缩放多少（sx / sy）。 */
export interface FlipDelta {
  dx: number;
  dy: number;
  sx: number;
  sy: number;
}

/**
 * FLIP 的 Invert：卡片从 `first`（旧位置 / 旧尺寸）到 `last`（新位置 / 新尺寸）要先反向位移多少、缩放多少，
 * 只动 transform（原点取左上角）。两者完全一致返回 null（不用动画）。
 */
export function flipDelta(first: Box, last: Box): FlipDelta | null {
  const dx = first.left - last.left;
  const dy = first.top - last.top;
  const sx = last.width > 0 ? first.width / last.width : 1;
  const sy = last.height > 0 ? first.height / last.height : 1;
  if (dx === 0 && dy === 0 && sx === 1 && sy === 1) return null;
  return { dx, dy, sx, sy };
}

/* ---------- FLIP 的账：哪次提交停 / 起哪些过渡（不碰 DOM；量与放由 OverviewPage.motion.ts 以回调交进来） ---------- */

/** FLIP 起的动画：账只需要「放完了没有」与「停」。 */
export interface Playback {
  readonly playState: string;
  cancel(): void;
}

/** 栅格里一张卡片的元素与格子（按布局量，不含 transform）。 */
export interface FlipSlot<E> {
  el: E;
  box: Box;
  /** 在跟指针 / 落位中（元素带 `data-dragging`）。 */
  dragging: boolean;
}

/** 一段过渡：新出现的卡片放大淡入；否则按 Invert 的结果从旧位置 / 旧尺寸滑到新的。 */
export type FlipMove<E> = { el: E; enter: true } | { el: E; enter: false; delta: FlipDelta };

export interface FlipEnv<E, A> {
  /** 一张还在放的卡片此刻看到的位置（含没放完的动画）。只对在途的问。 */
  visual: (el: E) => Box;
  /** 放一段过渡。 */
  play: (move: FlipMove<E>) => A;
}

/**
 * FLIP 的账：记着上一次提交时的布局对象、各卡片的格子和上次起的动画；页面每次提交后调一次 `commit`。
 *
 * - **布局对象换了一个**（隐藏 / 添加 / 改尺寸 / 换位 / 恢复默认）才算一次布局变化：停掉上一次的动画，卡片从旧格子滑到新格子，
 *   新出现的卡片放大淡入。上一次的过渡没放完：以卡片此刻看到的位置为起点，不跳。
 * - **布局对象没变的提交**（拿起 / 松手、保存状态、卡片数据到货、提示……引起的重渲染）只换基线：在途的过渡照常放完。
 *   在这里停掉它们又不重起，让位的卡片会中途跳到终点。
 * - **在跟指针 / 落位中的卡片**（`dragging`）永远不做过渡：它的位移与落位动画是直接写在元素上的，会被过渡盖住。
 *   但它的格子照样进基线——落位动画放完只摘标记、不触发重渲染，基线若在松手那一次提交漏了它，
 *   下一次布局变化会把它当成新出现的卡片淡入。
 * - FLIP 只管这次量到的卡片：上次起的过渡落在了这回量不到的卡片上（已卸载），就停掉那一段。
 */
export class FlipBook<E, A extends Playback> {
  private layout: unknown;
  private boxes = new Map<string, Box>();
  private running = new Map<string, { el: E; anim: A }>();

  /** 栅格改宽（窗口 / 侧栏）让卡片挪位：只刷新起点，不做动画。 */
  rebase(slots: ReadonlyMap<string, FlipSlot<E>>): void {
    this.boxes = boxesOf(slots);
  }

  /** 停掉全部在途过渡（卸载时）。 */
  stop(): void {
    for (const { anim } of this.running.values()) anim.cancel();
    this.running.clear();
  }

  /**
   * 每次提交后调一次：`layout` 是现在显示的布局对象，`slots` 是这次提交后栅格里量到的卡片
   * （淡出中的不在里面；在跟指针 / 落位中的在里面，带 `dragging`）。
   */
  commit(layout: unknown, slots: ReadonlyMap<string, FlipSlot<E>>, env: FlipEnv<E, A>, reduced: boolean): void {
    const changed = this.layout !== undefined && this.layout !== layout;
    const first = this.boxes;
    this.layout = layout;
    this.boxes = boxesOf(slots);
    if (!changed) {
      // 布局对象没变：在途的过渡照常放完，这里只换基线。要停的只有不再归 FLIP 管的那几段：落在这回量不到的卡片上，
      // 或者落在被拿起来拖的卡片上——它要跟指针走，不能被没放完的过渡按住。
      for (const [id, { el, anim }] of this.running) {
        const slot = slots.get(id);
        if (slot?.el === el && !slot.dragging) continue;
        anim.cancel();
        this.running.delete(id);
      }
      return;
    }
    // 上一次过渡没放完：以卡片此刻看到的位置为起点，再停掉旧动画（同一帧里接上新动画，不跳）。
    // 只有还在放（running / pending）的才算「没放完」：已结束的动画不再起作用，此刻量到的就是布局落定后的新位置，
    // 若拿它当起点，下一次布局变化会从新位置「动画」到新位置——等于没有过渡，卡片直接跳过去。
    const inflight = new Map<string, Box>();
    for (const [id, { el, anim }] of this.running) {
      if (anim.playState !== 'finished' && anim.playState !== 'idle') inflight.set(id, env.visual(el));
      anim.cancel();
    }
    this.running.clear();
    if (reduced) return;
    for (const [id, { el, box, dragging }] of slots) {
      // 在跟指针 / 落位中的卡片不做过渡；它的格子已经进了基线。
      if (dragging) continue;
      const from = inflight.get(id) ?? first.get(id);
      if (!from) {
        // 新出现的卡片（添加）：在末尾放大淡入。
        this.running.set(id, { el, anim: env.play({ el, enter: true }) });
        continue;
      }
      const delta = flipDelta(from, box);
      if (!delta) continue;
      this.running.set(id, { el, anim: env.play({ el, enter: false, delta }) });
    }
  }
}

function boxesOf<E>(slots: ReadonlyMap<string, FlipSlot<E>>): Map<string, Box> {
  return new Map([...slots].map(([id, { box }]) => [id, box]));
}

/** 一个格子的尺寸（px）：列宽、行高与间距（所有卡片共用同一组）。 */
export interface CellMetrics {
  cellW: number;
  rowH: number;
  gap: number;
}

/** 格子坐标的上限（与服务端 `MAX_GRID_POS` 一致）：拖动不把卡片扔到荒谬的远处。 */
const MAX_GRID_Y = 999;

/**
 * 从一张卡的盒子与它的跨格数反推格子尺寸：盒子 = 跨格数 × 格子 + (跨格数 - 1) × 间距。
 * 所有卡片都在同一张画布上，所以从被拖的那张反推就对；拖动 / 缩放全程用它换算吸附位置。
 */
export function cellMetricsOf(box: Box, w: number, h: number, gap: number): CellMetrics {
  const spanW = Math.max(1, w);
  const spanH = Math.max(1, h);
  return {
    cellW: (box.width - gap * (spanW - 1)) / spanW,
    rowH: (box.height - gap * (spanH - 1)) / spanH,
    gap,
  };
}

/**
 * 拖动落格：卡片左上角的视觉位置（不含 transform 的格子坐标 + 位移）吸附到最近的格子。
 * 横坐标钳到 `0..cols - w`（整张卡留在画布内），纵坐标钳到 `0..MAX_GRID_Y`（允许摆到当前卡片下方的新行）。
 * 这里只算被拖的那一张落在哪；撞到的卡片由布局规则（OverviewPage.layout.ts 的 `settleAround`）向下让开。
 */
export function snapPlacement(args: {
  left: number;
  top: number;
  w: number;
  cols: number;
  metrics: CellMetrics;
}): { x: number; y: number } {
  const { cellW, rowH, gap } = args.metrics;
  const x = Math.round(args.left / (cellW + gap));
  const y = Math.round(args.top / (rowH + gap));
  const maxX = Math.max(0, args.cols - Math.max(1, args.w));
  return { x: Math.max(0, Math.min(maxX, x)), y: Math.max(0, Math.min(MAX_GRID_Y, y)) };
}

/**
 * 缩放手柄落格：把指针决定的宽 / 高（px）换算成跨格数——`宽 = 跨格数 × 格子 + (跨格数 - 1) × 间距`，四舍五入；
 * 不小于这张卡的最小尺寸，宽不超过画布剩余的列数。
 */
export function snapSize(args: {
  width: number;
  height: number;
  minW: number;
  minH: number;
  maxW: number;
  metrics: CellMetrics;
}): { w: number; h: number } {
  const { cellW, rowH, gap } = args.metrics;
  const w = Math.round((args.width + gap) / (cellW + gap));
  const h = Math.round((args.height + gap) / (rowH + gap));
  return {
    w: Math.max(args.minW, Math.min(Math.max(args.minW, args.maxW), w)),
    h: Math.max(args.minH, Math.min(99, h)),
  };
}
