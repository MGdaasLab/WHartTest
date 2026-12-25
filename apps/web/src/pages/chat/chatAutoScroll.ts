/**
 * 零依赖流式对话吸底自动滚动状态机（主对话页 / 快捷对话抽屉 / 思考过程面板共用）。
 *
 * 设计目标（解决流式输出期间无法上滑、一直被拉回底部的竞态）：
 * 1. 用户一旦有向上意图（滚轮 deltaY < 0、触摸下滑、键盘上翻或拖动滚动条使 scrollTop 减小），
 *    立即解除吸底（sticky = false），哪怕距底部只有几像素也不会被下一帧 token 拉回。
 * 2. 程序化置底（el.scrollTop = target）后浏览器异步派发的 scroll 事件，不能覆盖用户在其间
 *    已经触发的向上意图——解除吸底后，仅当用户实际「向下滚动」回到底部阈值内才恢复跟随。
 * 3. 内容高度收缩（例如思考面板自动折叠导致 scrollHeight 变小、scrollTop 被浏览器钳制减小）
 *    不误判为用户上滑，继续保持吸底跟随正文输出。
 */

export const SCROLL_REATTACH_THRESHOLD_PX = 16;
export const SCROLL_DIRECTION_EPSILON_PX = 1;

export interface ScrollMetrics {
  scrollTop: number;
  scrollHeight: number;
  clientHeight: number;
}

export interface StickyScrollState {
  sticky: boolean;
  lastScrollTop: number;
  lastScrollHeight: number;
  /** 最近一次程序化置底写入的目标 scrollTop，用于识别并吸收紧随其后的异步 scroll 事件。 */
  programmaticTargetTop: number | null;
}

export function createStickyScrollState(initialSticky = true): StickyScrollState {
  return {
    sticky: initialSticky,
    lastScrollTop: 0,
    lastScrollHeight: 0,
    programmaticTargetTop: null,
  };
}

export function distanceToBottom(metrics: ScrollMetrics): number {
  const maxScrollTop = Math.max(0, metrics.scrollHeight - metrics.clientHeight);
  return Math.max(0, maxScrollTop - metrics.scrollTop);
}

/** 用户显式向上滚轮 / 触摸 / 键盘上翻时调用：无视当前距底距离，立即解除吸底。 */
export function onUserUpwardIntent(state: StickyScrollState): StickyScrollState {
  if (!state.sticky && state.programmaticTargetTop === null) return state;
  return {
    ...state,
    sticky: false,
    programmaticTargetTop: null,
  };
}

/** 用户显式向下滚轮且已处于底部区域时恢复跟随（处理轻微误触上滚后又下滚的场景）。 */
export function onUserDownwardIntent(
  state: StickyScrollState,
  metrics: ScrollMetrics,
): StickyScrollState {
  if (state.sticky) return state;
  if (distanceToBottom(metrics) <= SCROLL_REATTACH_THRESHOLD_PX) {
    return {
      ...state,
      sticky: true,
      lastScrollTop: metrics.scrollTop,
      lastScrollHeight: metrics.scrollHeight,
      programmaticTargetTop: null,
    };
  }
  return state;
}

/** 会话切换、发出新一轮消息、重新打开抽屉等显式动作：恢复吸底。 */
export function onForcePin(state: StickyScrollState): StickyScrollState {
  return {
    ...state,
    sticky: true,
    programmaticTargetTop: null,
  };
}

/** 容器 onScroll 回调驱动的状态转移。 */
export function onContainerScroll(
  state: StickyScrollState,
  metrics: ScrollMetrics,
): StickyScrollState {
  const maxScrollTop = Math.max(0, metrics.scrollHeight - metrics.clientHeight);
  const dist = Math.max(0, maxScrollTop - metrics.scrollTop);

  // 内容尚未溢出时没有可上滑空间，维持吸底态即可。
  if (maxScrollTop <= SCROLL_DIRECTION_EPSILON_PX) {
    return {
      sticky: true,
      lastScrollTop: metrics.scrollTop,
      lastScrollHeight: metrics.scrollHeight,
      programmaticTargetTop: null,
    };
  }

  // 吸收我们自己刚刚写入 scrollTop 产生的异步 scroll 事件。
  if (state.programmaticTargetTop !== null) {
    const landedAtTarget = metrics.scrollTop >= state.programmaticTargetTop - 2;
    if (landedAtTarget) {
      return {
        sticky: state.sticky,
        lastScrollTop: metrics.scrollTop,
        lastScrollHeight: metrics.scrollHeight,
        programmaticTargetTop: null,
      };
    }
    // 事件到达时 scrollTop 已经明显小于程序化目标：说明用户抢先上滑，立刻放手。
    return {
      sticky: false,
      lastScrollTop: metrics.scrollTop,
      lastScrollHeight: metrics.scrollHeight,
      programmaticTargetTop: null,
    };
  }

  const movedUp = metrics.scrollTop < state.lastScrollTop - SCROLL_DIRECTION_EPSILON_PX;
  const movedDown = metrics.scrollTop > state.lastScrollTop + SCROLL_DIRECTION_EPSILON_PX;
  const contentShrank = metrics.scrollHeight < state.lastScrollHeight - SCROLL_DIRECTION_EPSILON_PX;

  // 内容未收缩而 scrollTop 减小（拖动滚动条 / 滚轮 / 惯性上滑）：立即解除吸底，绝不因距底很近而吸回。
  if (movedUp && !contentShrank) {
    return {
      sticky: false,
      lastScrollTop: metrics.scrollTop,
      lastScrollHeight: metrics.scrollHeight,
      programmaticTargetTop: null,
    };
  }

  // 已解除吸底时，只有用户实际向下滚回底部阈值内才重新吸底（屏蔽迟到的同位 scroll 事件误吸回）。
  if (!state.sticky) {
    const reattach = movedDown && dist <= SCROLL_REATTACH_THRESHOLD_PX;
    return {
      sticky: reattach,
      lastScrollTop: metrics.scrollTop,
      lastScrollHeight: metrics.scrollHeight,
      programmaticTargetTop: null,
    };
  }

  // 当前处于吸底态：若不在底部阈值内则解除吸底；内容收缩导致的 clamp 且仍在底部时保持吸底。
  return {
    sticky: dist <= SCROLL_REATTACH_THRESHOLD_PX,
    lastScrollTop: metrics.scrollTop,
    lastScrollHeight: metrics.scrollHeight,
    programmaticTargetTop: null,
  };
}

/** 流式更新或新消息提交后决定是否执行程序化置底。 */
export function computePinScroll(
  state: StickyScrollState,
  metrics: ScrollMetrics,
): { shouldScroll: boolean; targetTop: number; nextState: StickyScrollState } {
  if (!state.sticky) {
    return {
      shouldScroll: false,
      targetTop: metrics.scrollTop,
      nextState: {
        ...state,
        lastScrollHeight: metrics.scrollHeight,
      },
    };
  }

  const targetTop = Math.max(0, metrics.scrollHeight - metrics.clientHeight);
  if (Math.abs(metrics.scrollTop - targetTop) <= SCROLL_DIRECTION_EPSILON_PX) {
    return {
      shouldScroll: false,
      targetTop,
      nextState: {
        sticky: true,
        lastScrollTop: metrics.scrollTop,
        lastScrollHeight: metrics.scrollHeight,
        programmaticTargetTop: null,
      },
    };
  }

  return {
    shouldScroll: true,
    targetTop,
    nextState: {
      sticky: true,
      lastScrollTop: targetTop,
      lastScrollHeight: metrics.scrollHeight,
      programmaticTargetTop: targetTop,
    },
  };
}
