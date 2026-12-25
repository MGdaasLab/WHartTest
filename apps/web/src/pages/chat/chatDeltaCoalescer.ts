/**
 * 流式增量的合并通知调度器（WHTEST-1261，零依赖叶子模块）。
 *
 * 大模型按 token 产流，SSE delta 可能一秒几十条：每条都触发一次全量消息列表重渲染
 * （Markdown 全文重排）就是渲染风暴，10 个会话并发时页面明显卡顿。这里把「内容追加」类
 * 状态更新合并成每帧最多通知一次（浏览器用 requestAnimationFrame，其它环境退化为
 * 定时器）；任何非增量事件（开始 / 工具卡 / 终态 / 错误）立即冲刷，交互与终态不受影响。
 *
 * 调度函数可注入：node 测试用假时钟直接驱动，不依赖真实帧率。
 */

export type ScheduleFlush = (flush: () => void) => () => void;

/** 浏览器：requestAnimationFrame；SSR / 测试等无帧回调环境：setTimeout 一帧近似（16ms）。 */
export const defaultScheduleFlush: ScheduleFlush = (flush) => {
  if (typeof requestAnimationFrame === 'function') {
    const handle = requestAnimationFrame(() => flush());
    return () => cancelAnimationFrame(handle);
  }
  const handle = setTimeout(flush, 16);
  return () => clearTimeout(handle);
};

export class DeltaCoalescer {
  private dirty = new Set<string>();
  private cancelScheduled: (() => void) | null = null;
  private schedule: ScheduleFlush;

  constructor(schedule: ScheduleFlush = defaultScheduleFlush) {
    this.schedule = schedule;
  }

  /** 标记一个会话有未通知的增量；首个脏会话出现时排一次统一冲刷。 */
  markDirty(sessionId: string): void {
    this.dirty.add(sessionId);
    if (this.cancelScheduled !== null) return;
    this.cancelScheduled = this.schedule(() => this.flush());
  }

  /** 立即冲刷全部脏会话（非增量事件 / 终态前调用）；无脏会话时是空操作。 */
  flush(): void {
    if (this.cancelScheduled !== null) {
      this.cancelScheduled();
      this.cancelScheduled = null;
    }
    if (this.dirty.size === 0) return;
    const ids = [...this.dirty];
    this.dirty.clear();
    for (const id of ids) {
      this.notify(id);
    }
  }

  hasDirty(): boolean {
    return this.dirty.size > 0;
  }

  /** 会话被移除 / 终态后不再需要通知：清掉它的脏标记。 */
  clear(sessionId: string): void {
    this.dirty.delete(sessionId);
  }

  /** 注入每个会话的通知动作（由宿主提供；这里不知道监听器长什么样）。 */
  notify: (sessionId: string) => void = () => undefined;
}