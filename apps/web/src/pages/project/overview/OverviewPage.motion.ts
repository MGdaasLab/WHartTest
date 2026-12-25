/**
 * 项目概览自定义态的动效（React 接线；几何与 FLIP 的账在零依赖的 OverviewPage.geom.ts）：FLIP、自由网格里的拖动与缩放，
 * 页面只调 useGridMotion。
 *
 * - FLIP：布局（layout 对象）一变，提交后量一遍每张卡片的新旧格子——旧→新用 transform 过渡（flipDelta），新出现的卡片放大淡入。
 *   `grid-column` / `grid-row` 本身不能过渡，所以只能在布局落定后反向位移再放开：布局只变一次，不先跳一下。
 *   过渡没放完又变一次：以卡片此刻看到的位置为起点，不跳。窗口 / 侧栏改宽（栅格尺寸变）只刷新起点，不做动画。
 *   布局对象没变的提交（拿起 / 松手、保存状态、卡片数据到货……的重渲染）不停在途的过渡，让位的卡片照常滑完。
 * - 拖动：按下手柄（或卡片上按住不动 LONG_PRESS_MS）拿起——放大到 LIFT_SCALE、跟指针走；卡片左上角按指针位置吸附到最近
 *   的格子（snapPlacement）→ onPlace → 草稿改位置 → 上面的 FLIP 把让位的卡片滑到新位置（卡片不允许重叠：撞到的卡片按阅读
 *   顺序向下让开，手势期间从起点重算，拖开就回到原位）。拿起 / 松手还经 onGrab / onRelease 记下 / 丢掉手势起点。
 *   松手从指针处滑回格子。不用原生 HTML5 拖放，指针事件挂在 window 上。
 *   拖动中 / 落位中的卡片带 `data-dragging`：FLIP 不给它做过渡（它在跟指针 / 落位动画在放），但它的格子照样进基线——
 *   落位动画放完只摘标记、不触发重渲染，基线若在松手那一次提交漏了它，下一次布局变化会把它当成新出现的卡片淡入。
 * - 缩放：右边缘 / 下边缘 / 右下角的手柄按下即开始（不用长按），宽高按指针位置吸附到格子（snapSize），不小于这张卡的最小
 *   尺寸；卡片自己随草稿变大变小，FLIP 同样跳过它。
 * - 用户开了「减少动效」就不做过渡（CSS 那边 theme.css 已把 transition / animation 压到 0.01ms，这里管 Web Animations 的部分）。
 */
import {
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
  type MouseEvent as ReactMouseEvent,
  type MutableRefObject,
  type PointerEvent as ReactPointerEvent,
  type RefObject,
} from 'react';
import {
  cellMetricsOf,
  EASE_OUT,
  FlipBook,
  FLIP_MS,
  LIFT_SCALE,
  LONG_PRESS_MS,
  LONG_PRESS_SLOP,
  snapPlacement,
  snapSize,
  type Box,
  type FlipEnv,
  type FlipSlot,
  type Point,
} from './OverviewPage.geom';
import type { Placement } from './OverviewPage.layout';

/** 用户开了「减少动效」就不做过渡。 */
function reducedMotion(): boolean {
  return typeof matchMedia === 'function' && matchMedia('(prefers-reduced-motion: reduce)').matches;
}

const FLIP_OPTIONS = { duration: FLIP_MS, easing: EASE_OUT };

/** FLIP 的 DOM 部分：量在途动画此刻的位置、放一段过渡（哪次提交停 / 起哪些在 OverviewPage.geom.ts 的 FlipBook）。 */
function flipEnv(grid: HTMLElement): FlipEnv<HTMLElement, Animation> {
  return {
    visual: (el) => visualBox(el, grid),
    play: (move) => {
      if (move.enter) {
        // 新出现的卡片（添加）：在末尾放大淡入。
        return move.el.animate([{ opacity: 0, transform: 'scale(0.92)' }, { opacity: 1, transform: 'none' }], FLIP_OPTIONS);
      }
      const { dx, dy, sx, sy } = move.delta;
      const transform = `translate(${dx}px, ${dy}px) scale(${sx}, ${sy})`;
      return move.el.animate(
        [{ transform, transformOrigin: 'top left' }, { transform: 'none', transformOrigin: 'top left' }],
        FLIP_OPTIONS,
      );
    },
  };
}

/** 卡片的格子（栅格坐标，不含 transform）：offset* 相对 position: relative 的栅格。 */
function boxOf(el: HTMLElement): Box {
  return { left: el.offsetLeft, top: el.offsetTop, width: el.offsetWidth, height: el.offsetHeight };
}

/** 卡片此刻看到的位置（含 transform 与没放完的动画），换成栅格坐标。 */
function visualBox(el: HTMLElement, grid: HTMLElement): Box {
  const rect = el.getBoundingClientRect();
  const origin = grid.getBoundingClientRect();
  return { left: rect.left - origin.left, top: rect.top - origin.top, width: rect.width, height: rect.height };
}

/**
 * 栅格里正在显示的卡片（淡出中的不算）：元素、格子，以及是否在拖动 / 缩放中（`data-dragging`）。
 * 拖动 / 缩放中的也量：格子是它的槽位（offset* 不含 transform），FLIP 的基线要它；做不做过渡由 FlipBook 按 dragging 分。
 */
function measure(grid: HTMLElement): Map<string, FlipSlot<HTMLElement>> {
  const out = new Map<string, FlipSlot<HTMLElement>>();
  for (const el of grid.querySelectorAll<HTMLElement>('[data-card-id]')) {
    const id = el.dataset.cardId;
    if (!id || el.hasAttribute('data-leaving')) continue;
    out.set(id, { el, box: boxOf(el), dragging: el.hasAttribute('data-dragging') });
  }
  return out;
}

/** 栅格里某张可见卡片的元素（淡出中的不算）；页面隐藏卡片前量它最后的格子用。 */
export function findCard(grid: HTMLElement | null, id: string): HTMLElement | null {
  if (!grid) return null;
  for (const el of grid.querySelectorAll<HTMLElement>('[data-card-id]')) {
    if (el.dataset.cardId === id && !el.hasAttribute('data-leaving')) return el;
  }
  return null;
}

/** 栅格里某张可见卡片此刻的格子（找不到为 null）。 */
export function cardBox(grid: HTMLElement | null, id: string): Box | null {
  const el = findCard(grid, id);
  return el ? boxOf(el) : null;
}

/** 缩放的手柄：右边缘 / 下边缘 / 右下角。 */
export type ResizeEdge = 'e' | 's' | 'se';

interface Drag {
  id: string;
  el: HTMLElement;
  pointerId: number;
  /** 拖动（跟指针走）或缩放（改宽高）。 */
  mode: 'move' | 'resize';
  edge: ResizeEdge | null;
  /** 按下时指针相对卡片格子的偏移：卡片跟指针走时保持这个抓点。 */
  grab: Point;
  pointer: Point;
  /** 格子间距（px）：从栅格的 computed style 读一次，整次拖动都用它换算。 */
  gap: number;
  /** 还没拿起（拖动的长按阶段）。 */
  lifted: boolean;
  timer: number | null;
  startX: number;
  startY: number;
}

export interface GridMotion {
  /** 正在拖动 / 缩放的卡片 id（null = 没有）；卡片据此拿抬起的阴影、页面据此显示落点预览。 */
  dragId: string | null;
  onHandlePointerDown: (event: ReactPointerEvent<HTMLElement>, id: string) => void;
  onCardPointerDown: (event: ReactPointerEvent<HTMLElement>, id: string) => void;
  onResizePointerDown: (event: ReactPointerEvent<HTMLElement>, id: string, edge: ResizeEdge) => void;
  /** 长按拿起后紧跟着的那次 click 不能落到卡片里的按钮上。 */
  onCardClickCapture: (event: ReactMouseEvent<HTMLElement>) => void;
}

/**
 * 一次拖动 / 缩放的全部可变状态都在这个闭包里（只建一次）：事件监听的挂 / 摘必须是同一组函数，所以不随渲染重建。
 * 卡片当前的矩形从 `placementsRef` 现取（拖动每落一格草稿就变，矩形跟着变）。
 */
function createDrag(
  gridRef: RefObject<HTMLElement>,
  placementsRef: MutableRefObject<ReadonlyMap<string, Placement>>,
  colsRef: MutableRefObject<number>,
  onPlaceRef: MutableRefObject<(id: string, x: number, y: number) => void>,
  onResizeRef: MutableRefObject<(id: string, w: number, h: number) => void>,
  setDragId: (id: string | null) => void,
  onGrabRef: MutableRefObject<(id: string) => void>,
  onReleaseRef: MutableRefObject<() => void>,
) {
  let drag: Drag | null = null;
  let suppressClick = false;

  /** 卡片当前的矩形；没有（刚卸载）就不动了。 */
  const placementOf = (id: string): Placement | null => placementsRef.current.get(id) ?? null;

  /** 拖动：把卡片放到指针下（格子 + 位移 = 指针 - 抓点），左上角吸附到最近的格子；缩放：宽高按指针吸附。 */
  const place = () => {
    const grid = gridRef.current;
    if (!drag || !drag.lifted || !grid) return;
    const placement = placementOf(drag.id);
    if (!placement) return;
    const box = boxOf(drag.el);
    if (drag.mode === 'move') {
      const metrics = cellMetricsOf(box, placement.w, placement.h, drag.gap);
      const dx = drag.pointer.x - drag.grab.x - box.left;
      const dy = drag.pointer.y - drag.grab.y - box.top;
      drag.el.style.transform = `translate(${dx}px, ${dy}px) scale(${LIFT_SCALE})`;
      const snapped = snapPlacement({
        left: box.left + dx,
        top: box.top + dy,
        w: placement.w,
        cols: colsRef.current,
        metrics,
      });
      if (snapped.x !== placement.x || snapped.y !== placement.y) onPlaceRef.current(drag.id, snapped.x, snapped.y);
      return;
    }
    // 缩放：右边缘 / 下边缘 / 右下角。卡片左上角不动，宽高按指针位置换算成跨格数。
    const edge = drag.edge ?? 'se';
    const metrics = cellMetricsOf(box, placement.w, placement.h, drag.gap);
    const wantW = edge === 's' ? placement.w : drag.pointer.x - box.left;
    const wantH = edge === 'e' ? placement.h : drag.pointer.y - box.top;
    const size = snapSize({
      width: wantW,
      height: wantH,
      minW: Math.max(1, placement.minW),
      minH: Math.max(1, placement.minH),
      maxW: Math.max(1, colsRef.current - placement.x),
      metrics,
    });
    if (size.w !== placement.w || size.h !== placement.h) onResizeRef.current(drag.id, size.w, size.h);
  };

  const detach = () => {
    window.removeEventListener('pointermove', onMove);
    window.removeEventListener('pointerup', onUp);
    window.removeEventListener('pointercancel', onCancel);
    window.removeEventListener('blur', onBlur);
    gridRef.current?.removeEventListener('touchmove', onTouchMove);
  };

  /** 松手（settle：从指针处滑回格子）或中断；没拿起只是清掉长按。 */
  const finish = (settle: boolean) => {
    const d = drag;
    drag = null;
    if (!d) return;
    if (d.timer !== null) window.clearTimeout(d.timer);
    detach();
    document.body.classList.remove('is-ov-dragging');
    suppressClick = d.lifted;
    setDragId(null);
    if (!d.lifted) return;
    // 手势结束：丢掉起点（草稿就是最终结果）。没拿起的长按取消没有开始过，不用发。
    onReleaseRef.current();
    if (d.mode === 'resize') {
      // 缩放没有跟指针的位移：草稿就是最终尺寸，摘掉标记即可。
      delete d.el.dataset.dragging;
      return;
    }
    const from = d.el.style.transform;
    d.el.style.transform = '';
    const done = () => {
      delete d.el.dataset.dragging;
    };
    if (settle && from && !reducedMotion()) {
      const anim = d.el.animate([{ transform: from }, { transform: 'none' }], { duration: FLIP_MS, easing: EASE_OUT });
      anim.onfinish = done;
      anim.oncancel = done;
    } else {
      done();
    }
  };

  /** 拿起（拖动 / 缩放共用）：记下格子间距、标记 dragging。 */
  const lift = () => {
    if (!drag) return;
    const grid = gridRef.current;
    if (!grid) return;
    if (drag.timer !== null) window.clearTimeout(drag.timer);
    drag.timer = null;
    drag.lifted = true;
    const style = getComputedStyle(grid);
    drag.gap = Number.parseFloat(style.columnGap || style.gap || '0') || 0;
    drag.el.dataset.dragging = '1';
    document.body.classList.add('is-ov-dragging');
    setDragId(drag.id);
    // 手势起点要先进 reducer，这一次（以及之后的）落格才从起点重算——顺序不能反。
    onGrabRef.current(drag.id);
    place();
  };

  function onMove(event: PointerEvent) {
    const grid = gridRef.current;
    if (!drag || !grid || event.pointerId !== drag.pointerId) return;
    const origin = grid.getBoundingClientRect();
    drag.pointer = { x: event.clientX - origin.left, y: event.clientY - origin.top };
    if (!drag.lifted) {
      // 还在等长按就动了：是在滚动 / 划选，不是拿起。
      if (Math.hypot(event.clientX - drag.startX, event.clientY - drag.startY) > LONG_PRESS_SLOP) finish(false);
      return;
    }
    place();
  }
  function onUp(event: PointerEvent) {
    if (drag && event.pointerId === drag.pointerId) finish(true);
  }
  function onCancel(event: PointerEvent) {
    if (drag && event.pointerId === drag.pointerId) finish(true);
  }
  // 窗口失焦（切窗口）后 pointerup 不会再来了：按松手处理，不留一个跟不了指针的拖动。
  function onBlur() {
    finish(true);
  }
  /**
   * 触屏 / 触控笔在卡身上长按拿起：卡身不声明 touch-action: none（那样自定义态里卡身划不动页面、插件卡里的内容也滚不了），
   * 拿起之后由这里取消 touchmove，把这次触摸留在自己手里——不取消，手指一移过浏览器的滑动阈值，浏览器就按滚动接管、
   * 发 pointercancel，拖动当场结束（只剩手柄能拖）。还没拿起时不取消：那是在划动，照常交给浏览器（长按由上面的位移阈值取消）。
   * React 的 onTouchMove 是被动监听、取消不了，所以挂原生的非被动监听；只在等长按的那次按下到结束之间挂在栅格上。
   */
  function onTouchMove(event: TouchEvent) {
    if (drag?.lifted && event.cancelable) event.preventDefault();
  }

  return {
    begin(
      event: ReactPointerEvent<HTMLElement>,
      id: string,
      mode: 'move' | 'resize',
      edge: ResizeEdge | null,
      longPress: boolean,
    ) {
      if (event.button !== 0 || drag) return;
      const el = findCard(gridRef.current, id);
      const grid = gridRef.current;
      if (!el || !grid) return;
      const origin = grid.getBoundingClientRect();
      const pointer = { x: event.clientX - origin.left, y: event.clientY - origin.top };
      const box = boxOf(el);
      drag = {
        id,
        el,
        pointerId: event.pointerId,
        mode,
        edge,
        gap: 0,
        grab: { x: pointer.x - box.left, y: pointer.y - box.top },
        pointer,
        lifted: false,
        timer: null,
        startX: event.clientX,
        startY: event.clientY,
      };
      window.addEventListener('pointermove', onMove);
      window.addEventListener('pointerup', onUp);
      window.addEventListener('pointercancel', onCancel);
      window.addEventListener('blur', onBlur);
      if (mode === 'resize' || !longPress) {
        // 缩放手柄 / 拖动手柄按下即开始：没有长按语义，触屏上也不让页面滚动抢走手势。
        if (mode === 'resize') event.preventDefault();
        lift();
        return;
      }
      drag.timer = window.setTimeout(lift, LONG_PRESS_MS);
      // 触屏 / 触控笔才有 touch 事件可取消；鼠标没有滚动手势来抢。
      if (event.pointerType !== 'mouse') grid.addEventListener('touchmove', onTouchMove, { passive: false });
    },
    /** 每次提交后：被拖的卡片换了格子（让位的卡片也会跟着草稿变，但拖动焦点始终在这张卡上），位移要按新格子重算。 */
    replace() {
      if (drag?.lifted && drag.mode === 'move') place();
    },
    /** 长按拿起后紧跟着的 click 吞掉（它落到的是按下时的位置，不是用户此刻想点的）。 */
    onClickCapture(event: ReactMouseEvent<HTMLElement>) {
      if (!suppressClick) return;
      suppressClick = false;
      event.preventDefault();
      event.stopPropagation();
    },
    /** 每次在卡片上按下都先清掉吞 click 的标记：上一次拖动若没有跟着 click（比如在窗口外松手），不能吞掉下一次真点。 */
    resetClick() {
      suppressClick = false;
    },
    dispose() {
      finish(false);
    },
  };
}

/**
 * 自定义态的两样动效。`layout` 是现在显示的布局对象（身份一变就算一次布局变化，触发 FLIP），
 * `placements` 是这次显示的卡片矩形（按 id），`cols` 是当前画布列数，`onPlace` / `onResize` 把结果写进草稿
 * （页面 dispatch place / resize）；`onGrab` / `onRelease` 通知手势开始与结束（页面记下 / 丢掉起点草稿）。
 */
export function useGridMotion(
  gridRef: RefObject<HTMLElement>,
  layout: unknown,
  placements: ReadonlyMap<string, Placement>,
  cols: number,
  onPlace: (id: string, x: number, y: number) => void,
  onResize: (id: string, w: number, h: number) => void,
  onGrab: (id: string) => void,
  onRelease: () => void,
): GridMotion {
  const [dragId, setDragId] = useState<string | null>(null);
  const placementsRef = useRef(placements);
  placementsRef.current = placements;
  const colsRef = useRef(cols);
  colsRef.current = cols;
  const onPlaceRef = useRef(onPlace);
  onPlaceRef.current = onPlace;
  const onResizeRef = useRef(onResize);
  onResizeRef.current = onResize;
  const onGrabRef = useRef(onGrab);
  onGrabRef.current = onGrab;
  const onReleaseRef = useRef(onRelease);
  onReleaseRef.current = onRelease;
  const dragRef = useRef<ReturnType<typeof createDrag> | null>(null);
  if (!dragRef.current) {
    dragRef.current = createDrag(
      gridRef,
      placementsRef,
      colsRef,
      onPlaceRef,
      onResizeRef,
      setDragId,
      onGrabRef,
      onReleaseRef,
    );
  }
  const drag = dragRef.current;

  /* ---------- FLIP：账在 OverviewPage.geom.ts 的 FlipBook，每次提交后交进去这次量到的卡片 ---------- */
  const book = useRef<FlipBook<HTMLElement, Animation> | null>(null);
  const observed = useRef<HTMLElement | null>(null);
  const observer = useRef<ResizeObserver | null>(null);

  useLayoutEffect(() => {
    const grid = gridRef.current;
    if (!grid) return;
    if (observed.current !== grid) {
      // 栅格刚挂上（布局落定才有）：观察它的尺寸，账清空。
      observer.current?.disconnect();
      observed.current = grid;
      book.current?.stop();
      book.current = new FlipBook();
      if (typeof ResizeObserver !== 'undefined') {
        // 窗口 / 侧栏改宽让卡片挪位：只刷新起点，不做动画（没放完的过渡按格子量，不受 transform 影响）。
        observer.current = new ResizeObserver(() => book.current?.rebase(measure(grid)));
        observer.current.observe(grid);
      }
    }
    book.current?.commit(layout, measure(grid), flipEnv(grid), reducedMotion());
  });

  useLayoutEffect(() => {
    drag.replace();
  });

  useEffect(
    () => () => {
      observer.current?.disconnect();
      book.current?.stop();
      drag.dispose();
    },
    [drag],
  );

  return {
    dragId,
    onHandlePointerDown: (event, id) => drag.begin(event, id, 'move', null, false),
    onCardPointerDown: (event, id) => {
      drag.resetClick();
      // 手柄有自己的路；按钮 / 链接 / 输入框按住是在用它们，不当长按；缩放手柄也不在该开始拖动的地方。
      const target = event.target;
      if (target instanceof Element && target.closest('button, a, input, select, textarea, .ov-card-handle, .ov-resize')) return;
      drag.begin(event, id, 'move', null, true);
    },
    onResizePointerDown: (event, id, edge) => drag.begin(event, id, 'resize', edge, false),
    onCardClickCapture: drag.onClickCapture,
  };
}
