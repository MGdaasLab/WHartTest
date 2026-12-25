/**
 * 生成中刷新恢复（WHTEST-994，零依赖叶子模块）。
 *
 * 后端在客户端断连（刷新）时把已生成内容按 status=stopped 落盘并结束本轮，不会继续生成。
 * 前端据此做三件事，保证刷新后回到原会话、看到已产出的结果、并能一键续跑：
 * 1. 按账号记住最近活跃会话（sessionStorage），刷新后回位而非回落主会话；
 * 2. 发送开始记「在途回合」标记，正常完成 / 用户停止 / 失败即清除；刷新后标记仍在
 *    即说明上一轮是被刷新 / 断连中断（而非用户主动停止）；
 * 3. 纯函数 resolveRefreshRecovery 依据会话详情判定中断形态，供页面给出「继续生成」。
 *
 * sessionStorage 全程守卫（SSR / 隐私模式不可用时静默降级，不影响主流程）。
 */

export interface InflightTurnMarker {
  userId: string;
  sessionId: string;
  content: string;
  startedAt: number;
}

const LAST_SESSION_KEY = 'wharttest.chat.lastSession.v1';
const INFLIGHT_KEY = 'wharttest.chat.inflight.v1';
/** 标记有效期：超过则视为陈旧，不再触发恢复（避免跨天误续跑）。 */
export const MAX_MARKER_AGE_MS = 30 * 60 * 1000;

function safeStorage(): Storage | null {
  try {
    if (typeof window === 'undefined' || !window.sessionStorage) return null;
    return window.sessionStorage;
  } catch {
    return null;
  }
}

export function rememberActiveSession(userId: string | null | undefined, sessionId: string | null): void {
  const store = safeStorage();
  if (!store || !userId) return;
  try {
    if (sessionId) store.setItem(LAST_SESSION_KEY, JSON.stringify({ userId, sessionId }));
    else store.removeItem(LAST_SESSION_KEY);
  } catch {
    /* 存储不可用：降级为不记忆 */
  }
}

export function readRememberedSession(userId: string | null | undefined): string | null {
  const store = safeStorage();
  if (!store || !userId) return null;
  try {
    const raw = store.getItem(LAST_SESSION_KEY);
    if (!raw) return null;
    const parsed = JSON.parse(raw) as { userId?: string; sessionId?: string };
    return parsed && parsed.userId === userId && typeof parsed.sessionId === 'string' && parsed.sessionId
      ? parsed.sessionId
      : null;
  } catch {
    return null;
  }
}

export function markInflightTurn(marker: InflightTurnMarker): void {
  const store = safeStorage();
  if (!store || !marker.userId || !marker.sessionId) return;
  try {
    store.setItem(INFLIGHT_KEY, JSON.stringify(marker));
  } catch {
    /* 存储不可用：降级为不标记 */
  }
}

export function readInflightTurn(userId: string | null | undefined): InflightTurnMarker | null {
  const store = safeStorage();
  if (!store || !userId) return null;
  try {
    const raw = store.getItem(INFLIGHT_KEY);
    if (!raw) return null;
    const parsed = JSON.parse(raw) as Partial<InflightTurnMarker>;
    if (
      parsed &&
      parsed.userId === userId &&
      typeof parsed.sessionId === 'string' &&
      typeof parsed.content === 'string' &&
      typeof parsed.startedAt === 'number'
    ) {
      return parsed as InflightTurnMarker;
    }
    return null;
  } catch {
    return null;
  }
}

/** 清除在途标记：给 sessionId 时仅清该会话，省略时清该账号全部。 */
export function clearInflightTurn(userId: string | null | undefined, sessionId?: string | null): void {
  const store = safeStorage();
  if (!store || !userId) return;
  try {
    if (!sessionId) {
      store.removeItem(INFLIGHT_KEY);
      return;
    }
    const current = readInflightTurn(userId);
    if (current && current.sessionId === sessionId) store.removeItem(INFLIGHT_KEY);
  } catch {
    /* 忽略 */
  }
}

export interface RefreshRecoveryDecision {
  recover: boolean;
  reason: 'stopped-reply' | 'dangling-question' | null;
}

/** 刷新恢复只认的消息字段：够判定「最后一轮是不是被打断的那一轮」。 */
export interface RefreshRecoveryMessage {
  id: string;
  role: string;
  status?: string;
  /** 系统自动停止（步数到顶 / 出错 / 超时）时服务端下发的原因；用户停止与刷新断流不带。 */
  stopReason?: string;
}

/** 系统自动停止的回复：带 stopReason（max_iters / error / timeout）。 */
export function isAutoStoppedReply(message: RefreshRecoveryMessage): boolean {
  return typeof message.stopReason === 'string' && message.stopReason.trim() !== '';
}

/**
 * 判定刷新后是否需要恢复：标记命中本会话且未过期，且最后一轮呈中断形态
 * （assistant 已停止 / 用户提问后无回复）。正常完成（最后为完整 assistant）不恢复。
 *
 * 「继续生成」是以原提问重发一轮，只给「被刷新打断」的回合：带 stopReason 的已停止回复是系统自动停止
 * （步数到顶 / 模型出错 / 超时），原因文案里已写明下一步，不属于被打断，不提供续跑。
 */
export function resolveRefreshRecovery(
  detail: { id: string; messages: readonly RefreshRecoveryMessage[] } | null | undefined,
  marker: InflightTurnMarker | null,
  now: number = Date.now(),
): RefreshRecoveryDecision {
  if (!detail || !marker) return { recover: false, reason: null };
  if (marker.sessionId !== detail.id) return { recover: false, reason: null };
  if (now - marker.startedAt > MAX_MARKER_AGE_MS) return { recover: false, reason: null };
  const last = detail.messages[detail.messages.length - 1];
  if (!last) return { recover: false, reason: null };
  if (last.role === 'user') return { recover: true, reason: 'dangling-question' };
  if (last.role === 'assistant' && last.status === 'stopped') {
    if (isAutoStoppedReply(last)) return { recover: false, reason: null };
    return { recover: true, reason: 'stopped-reply' };
  }
  return { recover: false, reason: null };
}
