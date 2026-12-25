/**
 * 插件 `host.ai.complete` 外部流的停止回调登记表（零依赖叶子）：
 * `apps/web/tests/chatExternalStops.test.ts` 由 node --test 直接执行本文件。
 *
 * 同一会话可能同时有多条插件调用（第三方插件复用 sessionId）。停止键要一次停掉这个会话的
 * 全部在途调用；同时每条调用结束时只能摘掉自己的回调，不能把别人的回调一起删掉（WHTEST-1240）。
 */
export type ExternalStop = () => void;

export class ChatExternalStopRegistry {
  private bySession = new Map<string, Map<string, ExternalStop>>();

  /** 登记一条调用的停止回调；sessionId / callId 为空时忽略（没有可停止的关联）。 */
  register(sessionId: string, callId: string, stop: ExternalStop): void {
    if (!sessionId || !callId) return;
    let calls = this.bySession.get(sessionId);
    if (!calls) {
      calls = new Map();
      this.bySession.set(sessionId, calls);
    }
    calls.set(callId, stop);
  }

  /** 只摘掉这一条调用的回调；callId 为空时保守地清掉整个会话的回调。 */
  release(sessionId: string, callId: string): void {
    const calls = this.bySession.get(sessionId);
    if (!calls) return;
    if (callId) calls.delete(callId);
    else calls.clear();
    if (calls.size === 0) this.bySession.delete(sessionId);
  }

  /** 这个会话是否还有在途调用（还有别的调用时，收尾不能把共享的流式气泡抹掉）。 */
  has(sessionId: string): boolean {
    const calls = this.bySession.get(sessionId);
    return Boolean(calls && calls.size > 0);
  }

  /** 停掉一个会话的全部在途调用；没有任何登记时返回 false。单个回调失败不影响其余回调。 */
  stopSession(sessionId: string): boolean {
    const calls = this.bySession.get(sessionId);
    if (!calls || calls.size === 0) return false;
    this.bySession.delete(sessionId);
    for (const stop of calls.values()) {
      try {
        stop();
      } catch {
        /* 一个插件的取消失败不能挡住同一会话里其它调用的停止 */
      }
    }
    return true;
  }

  /** 账号切换 / 整页重置：停掉所有会话的所有在途调用。 */
  stopAll(): void {
    const sessions = [...this.bySession.values()];
    this.bySession.clear();
    for (const calls of sessions) {
      for (const stop of calls.values()) {
        try {
          stop();
        } catch {
          /* 清理阶段单个回调失败不影响其余清理 */
        }
      }
    }
  }
}
