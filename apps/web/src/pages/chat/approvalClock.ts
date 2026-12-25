/**
 * 工具审批倒计时时钟偏移校正（零依赖纯函数叶子模块）：
 * - 记录服务端 `serverNow`（或 `expiresAt - remainingSeconds`）与本地 `Date.now()` 的时钟偏移；
 * - 用校正后的服务端当前时间计算剩余秒数，避免客户端时钟偏快时新审批立即误判「已失效」、
 *   或客户端时钟偏慢时倒计时虚高导致点击触发 409；
 * - 兼容不含 `serverNow` / `remainingSeconds` 的旧版审批卡片（偏移回退为 0）。
 */

export interface ApprovalClockSample {
  serverNow?: string | null;
  expiresAt?: string | null;
  remainingSeconds?: number | null;
}

export interface ApprovalCountdownTarget extends ApprovalClockSample {
  status?: string | null;
  approvalId?: string | null;
}

const MAX_CACHED_CARD_SAMPLES = 128;
let latestClockOffsetMs: number | null = null;
const cardSampleOffsets = new Map<string, number>();

export function parseIsoTimestampMs(value?: string | null): number | null {
  if (!value) return null;
  const parsed = Date.parse(value);
  return Number.isFinite(parsed) ? parsed : null;
}

/**
 * 计算「服务端时间 - 本地接收时间」的毫秒偏移量（即 `estimatedServerNowMs = localNowMs + offsetMs`）。
 * 无有效服务端时间线索时返回 `null`。
 */
export function computeServerClockOffsetMs(
  sample: ApprovalClockSample | null | undefined,
  localReceivedAtMs: number = Date.now(),
): number | null {
  if (!sample || !Number.isFinite(localReceivedAtMs)) return null;
  const serverNowMs = parseIsoTimestampMs(sample.serverNow);
  if (serverNowMs !== null) {
    return serverNowMs - localReceivedAtMs;
  }
  const expiresAtMs = parseIsoTimestampMs(sample.expiresAt);
  if (
    expiresAtMs !== null &&
    typeof sample.remainingSeconds === 'number' &&
    Number.isFinite(sample.remainingSeconds) &&
    sample.remainingSeconds >= 0
  ) {
    const impliedServerNowMs = expiresAtMs - sample.remainingSeconds * 1000;
    return impliedServerNowMs - localReceivedAtMs;
  }
  return null;
}

/**
 * 基于已校正的时钟偏移计算待审批卡片剩余秒数；非待审批卡片或缺少有效 `expiresAt` 时返回 `null`。
 */
export function computeCalibratedRemainingSeconds(
  card: Pick<ApprovalCountdownTarget, 'status' | 'approvalId' | 'expiresAt'>,
  localNowMs: number = Date.now(),
  clockOffsetMs: number | null = null,
): number | null {
  if (card.status !== 'pending_approval' || !card.approvalId) {
    return null;
  }
  const expiresAtMs = parseIsoTimestampMs(card.expiresAt);
  if (expiresAtMs === null) {
    return null;
  }
  const effectiveServerNowMs = localNowMs + (clockOffsetMs ?? 0);
  return Math.max(0, Math.ceil((expiresAtMs - effectiveServerNowMs) / 1000));
}

export function formatCountdown(totalSeconds: number): string {
  const clamped = Math.max(0, Math.floor(totalSeconds));
  const mins = Math.floor(clamped / 60);
  const secs = clamped % 60;
  return `${String(mins).padStart(2, '0')}:${String(secs).padStart(2, '0')}`;
}

function makeCardSampleKey(sample: ApprovalCountdownTarget): string | null {
  const hasServerClue =
    Boolean(sample.serverNow) ||
    (typeof sample.remainingSeconds === 'number' && Number.isFinite(sample.remainingSeconds));
  if (!hasServerClue) return null;
  return `${sample.approvalId ?? ''}|${sample.expiresAt ?? ''}|${sample.serverNow ?? ''}|${sample.remainingSeconds ?? ''}`;
}

function cacheCardOffset(key: string, offsetMs: number): void {
  cardSampleOffsets.delete(key);
  cardSampleOffsets.set(key, offsetMs);
  while (cardSampleOffsets.size > MAX_CACHED_CARD_SAMPLES) {
    const oldest = cardSampleOffsets.keys().next().value;
    if (oldest === undefined) break;
    cardSampleOffsets.delete(oldest);
  }
}

export function recordServerClockSample(
  sample: ApprovalCountdownTarget | null | undefined,
  localReceivedAtMs: number = Date.now(),
): number | null {
  const offset = computeServerClockOffsetMs(sample, localReceivedAtMs);
  if (offset === null) return null;
  latestClockOffsetMs = offset;
  if (sample) {
    const key = makeCardSampleKey(sample);
    if (key) cacheCardOffset(key, offset);
  }
  return offset;
}

export function recordSessionClockSamples(
  session:
    | {
        serverNow?: string | null;
        messages?: Array<{
          toolCalls?: ApprovalCountdownTarget[];
        }>;
      }
    | null
    | undefined,
  localReceivedAtMs: number = Date.now(),
): number | null {
  if (!session) return null;
  let recorded = recordServerClockSample({ serverNow: session.serverNow }, localReceivedAtMs);
  for (const msg of session.messages ?? []) {
    for (const tc of msg.toolCalls ?? []) {
      const cardOffset = recordServerClockSample(tc, localReceivedAtMs);
      if (cardOffset !== null) {
        recorded = cardOffset;
      }
    }
  }
  return recorded;
}

export function getServerClockOffsetMs(): number | null {
  return latestClockOffsetMs;
}

export function resolveCardClockOffsetMs(
  card: ApprovalCountdownTarget,
  localNowMs: number = Date.now(),
): number {
  const key = makeCardSampleKey(card);
  if (key && cardSampleOffsets.has(key)) {
    return cardSampleOffsets.get(key) ?? 0;
  }
  if (key) {
    const computed = recordServerClockSample(card, localNowMs);
    if (computed !== null) return computed;
  }
  return latestClockOffsetMs ?? 0;
}

export function resetServerClockOffsetForTests(): void {
  latestClockOffsetMs = null;
  cardSampleOffsets.clear();
}
