/**
 * 圆形发送按钮外圈上下文进度环的零依赖计算、遥测格式化与定位辅助函数。
 */
import type { ChatContextTelemetry, ChatContextWindow, ChatLiveUsage } from './ChatPage.types';

export type ContextRingTone = 'normal' | 'warn' | 'danger';

export interface ContextRingSummary {
  hasContext: boolean;
  percent: number;
  tone: ContextRingTone;
  usedLabel: string;
  capacityLabel: string;
  ratioText: string;
}

export interface TelemetrySnapshot {
  visible: boolean;
  requests: number;
  toolCalls: number;
  speedPrimary: string;
  speedAvg: number | null;
  cacheRateText: string;
  cacheHit: boolean;
  cacheReadText: string | null;
  cacheWriteText: string | null;
  ttftText: string;
  durationText: string | null;
  inOutText: string;
  totalTokensText: string;
  uncachedTokensText: string | null;
}

export interface HoverCardAnchorRect {
  top: number;
  right: number;
  bottom: number;
  left: number;
}

export interface HoverCardPosition {
  top: number;
  left: number;
}

export function clampContextPercent(percent: number | null | undefined): number {
  if (typeof percent !== 'number' || !Number.isFinite(percent)) return 0;
  return Math.max(0, Math.min(100, Math.round(percent)));
}

export function resolveContextRingTone(percent: number): ContextRingTone {
  if (percent >= 85) return 'danger';
  if (percent >= 70) return 'warn';
  return 'normal';
}

export function formatContextSummary(context: ChatContextWindow | null | undefined): ContextRingSummary {
  if (!context) {
    return {
      hasContext: false,
      percent: 0,
      tone: 'normal',
      usedLabel: '0K',
      capacityLabel: '—',
      ratioText: '—',
    };
  }
  const percent = clampContextPercent(context.percent);
  const usedLabel = `${context.usedTokensK}K`;
  const capacityLabel = context.capacityLabel || `${context.capacityK}K`;
  return {
    hasContext: true,
    percent,
    tone: resolveContextRingTone(percent),
    usedLabel,
    capacityLabel,
    ratioText: `${usedLabel} / ${capacityLabel}`,
  };
}

/**
 * 将流式回合中实时收到的 usage 增量合并进当前上下文窗口快照：
 * - 主会话实时 `contextUsedTokensK` 立即刷新外圈占比环（不再等到整轮结束才重拉）；
 * - 本轮累计调用次数与 token 实时叠加到悬浮卡遥测。
 */
export function mergeLiveUsageIntoContext(
  context: ChatContextWindow | null,
  liveUsage: ChatLiveUsage | null | undefined,
): ChatContextWindow | null {
  if (!liveUsage) return context;
  const hasLiveCtx =
    typeof liveUsage.contextUsedTokensK === 'number' &&
    Number.isFinite(liveUsage.contextUsedTokensK) &&
    liveUsage.contextUsedTokensK > 0;
  if (!context && !hasLiveCtx) return null;

  const capacityK =
    typeof liveUsage.contextCapacityK === 'number' &&
    Number.isFinite(liveUsage.contextCapacityK) &&
    liveUsage.contextCapacityK > 0
      ? liveUsage.contextCapacityK
      : (context?.capacityK ?? 128);
  const capacityLabel =
    liveUsage.contextCapacityLabel || context?.capacityLabel || `${capacityK}K`;
  const usedTokensK = hasLiveCtx
    ? liveUsage.contextUsedTokensK!
    : (context?.usedTokensK ?? 0);
  const percent =
    capacityK > 0
      ? clampContextPercent((usedTokensK / capacityK) * 100)
      : clampContextPercent(liveUsage.contextPercent ?? context?.percent ?? 0);

  const baseTel = context?.telemetry ?? null;
  const inTok = (baseTel?.inputTokens ?? 0) + liveUsage.inputTokens;
  const outTok = (baseTel?.outputTokens ?? 0) + liveUsage.outputTokens;
  const crTok = (baseTel?.cacheReadTokens ?? 0) + liveUsage.cacheReadTokens;
  const cwTok = (baseTel?.cacheWriteTokens ?? 0) + liveUsage.cacheWriteTokens;
  const totTok = (baseTel?.totalTokens ?? 0) + liveUsage.totalTokens;
  const requests = (baseTel?.requests ?? 0) + liveUsage.requests;
  const mergedTelemetry: ChatContextTelemetry | null =
    requests > 0 || totTok > 0 || inTok > 0 || outTok > 0
      ? {
          requests,
          okRequests: (baseTel?.okRequests ?? 0) + liveUsage.requests,
          errorRequests: baseTel?.errorRequests ?? 0,
          inputTokens: inTok,
          uncachedInputTokens: Math.max(0, inTok - crTok),
          outputTokens: outTok,
          cacheReadTokens: crTok,
          cacheWriteTokens: cwTok,
          totalTokens: totTok,
          cacheHitRate: inTok > 0 ? Math.round((crTok / inTok) * 1000) / 10 : 0,
          avgDurationMs: baseTel?.avgDurationMs ?? null,
          avgTtftMs: baseTel?.avgTtftMs ?? null,
          avgOutputTps: baseTel?.avgOutputTps ?? null,
          lastCall: baseTel?.lastCall ?? null,
          toolCalls: baseTel?.toolCalls ?? 0,
        }
      : baseTel;

  if (!context) {
    return {
      capacityK,
      capacityLabel,
      usedTokensK,
      percent,
      enabledCount: 0,
      totalCount: 0,
      historyCompressed: false,
      autoTrim: true,
      groups: [],
      telemetry: mergedTelemetry,
    };
  }
  return {
    ...context,
    capacityK,
    capacityLabel,
    usedTokensK,
    percent,
    telemetry: mergedTelemetry,
  };
}

export function formatCompactTokens(tokens: number | null | undefined): string {
  if (typeof tokens !== 'number' || !Number.isFinite(tokens) || tokens <= 0) return '0';
  const n = Math.round(tokens);
  if (n < 1000) return String(n);
  if (n < 999_950) {
    const k = Math.round(n / 100) / 10;
    return k >= 100 ? `${Math.round(k)}K` : `${Number.isInteger(k) ? k : k.toFixed(1)}K`;
  }
  const m = n / 1_000_000;
  return `${m.toFixed(2).replace(/\.?0+$/, '')}M`;
}

export function formatTokenSpeed(tps: number | null | undefined): string {
  if (typeof tps !== 'number' || !Number.isFinite(tps) || tps <= 0) return '—';
  const val = tps >= 100 ? String(Math.round(tps)) : tps.toFixed(1);
  return `${val} tok/s`;
}

export function formatDurationMs(ms: number | null | undefined): string {
  if (typeof ms !== 'number' || !Number.isFinite(ms) || ms < 0) return '—';
  if (ms < 1000) return `${Math.round(ms)} ms`;
  const sec = ms / 1000;
  if (sec < 60) return `${sec.toFixed(1)} s`;
  const mins = Math.floor(sec / 60);
  const rem = Math.round(sec % 60);
  return rem > 0 ? `${mins}m ${rem}s` : `${mins}m`;
}

export function formatCacheRate(rate: number | null | undefined): string {
  if (typeof rate !== 'number' || !Number.isFinite(rate) || rate < 0) return '—';
  const clamped = Math.min(100, rate);
  if (clamped === 0) return '0%';
  if (clamped === 100) return '100%';
  const rounded = Math.round(clamped * 10) / 10;
  return Number.isInteger(rounded) ? `${rounded}%` : `${rounded.toFixed(1)}%`;
}

export function resolveTelemetrySnapshot(
  telemetry: ChatContextTelemetry | null | undefined,
): TelemetrySnapshot {
  if (!telemetry) {
    return {
      visible: false,
      requests: 0,
      toolCalls: 0,
      speedPrimary: '—',
      speedAvg: null,
      cacheRateText: '—',
      cacheHit: false,
      cacheReadText: null,
      cacheWriteText: null,
      ttftText: '—',
      durationText: null,
      inOutText: '—',
      totalTokensText: '0',
      uncachedTokensText: null,
    };
  }
  const requests = Math.max(0, Math.round(telemetry.requests || 0));
  const toolCalls = Math.max(0, Math.round(telemetry.toolCalls || 0));
  const inTok = Math.max(0, Math.round(telemetry.inputTokens || 0));
  const outTok = Math.max(0, Math.round(telemetry.outputTokens || 0));
  const crTok = Math.max(0, Math.round(telemetry.cacheReadTokens || 0));
  const cwTok = Math.max(0, Math.round(telemetry.cacheWriteTokens || 0));
  const uncTok = Math.max(0, Math.round(telemetry.uncachedInputTokens ?? Math.max(0, inTok - crTok)));
  const totalTok = Math.max(0, Math.round(telemetry.totalTokens || inTok + outTok));
  const visible = requests > 0 || totalTok > 0 || inTok > 0 || outTok > 0;

  const last = telemetry.lastCall ?? null;
  const primaryTps =
    last && typeof last.outputTps === 'number' && last.outputTps > 0
      ? last.outputTps
      : telemetry.avgOutputTps;
  const avgTps =
    requests > 1 &&
    typeof telemetry.avgOutputTps === 'number' &&
    telemetry.avgOutputTps > 0 &&
    typeof primaryTps === 'number' &&
    Math.abs(telemetry.avgOutputTps - primaryTps) >= 0.5
      ? telemetry.avgOutputTps
      : null;

  const ttftMs = last && last.ttftMs !== null ? last.ttftMs : telemetry.avgTtftMs;
  const durMs = last && last.durationMs > 0 ? last.durationMs : telemetry.avgDurationMs;

  return {
    visible,
    requests,
    toolCalls,
    speedPrimary: formatTokenSpeed(primaryTps),
    speedAvg: avgTps,
    cacheRateText: inTok > 0 ? formatCacheRate(telemetry.cacheHitRate) : '—',
    cacheHit: crTok > 0,
    cacheReadText: crTok > 0 ? formatCompactTokens(crTok) : null,
    cacheWriteText: cwTok > 0 ? formatCompactTokens(cwTok) : null,
    ttftText: formatDurationMs(ttftMs),
    durationText: typeof durMs === 'number' && durMs > 0 ? formatDurationMs(durMs) : null,
    inOutText:
      inTok > 0 || outTok > 0
        ? `${formatCompactTokens(inTok)} / ${formatCompactTokens(outTok)}`
        : '—',
    totalTokensText: formatCompactTokens(totalTok),
    uncachedTokensText: crTok > 0 ? formatCompactTokens(uncTok) : null,
  };
}

/**
 * 计算锚定在按钮上的悬浮卡片 / 菜单在视口内的固定坐标：
 * 默认以触发器水平中心居中向上展开（与触发器间距 gap px），贴近视口边缘时保持至少 viewportEdge px 安全边距，
 * 上方空间不足时自动翻至下方。
 */
export function computeAnchoredPopoverPosition(
  anchor: HoverCardAnchorRect,
  panelWidth: number,
  panelHeight: number,
  viewportWidth: number,
  viewportHeight: number,
  gap = 10,
  viewportEdge = 16,
): HoverCardPosition {
  const safeW = Math.max(0, panelWidth);
  const safeH = Math.max(0, panelHeight);
  const edge = Math.max(0, viewportEdge);
  const maxLeft = Math.max(edge, viewportWidth - safeW - edge);
  const anchorCenterX = (anchor.left + anchor.right) / 2;
  const idealLeft = anchorCenterX - safeW / 2;
  const left = Math.round(Math.min(Math.max(idealLeft, edge), maxLeft));

  const maxTop = Math.max(edge, viewportHeight - safeH - edge);
  let top = anchor.top - gap - safeH;
  if (top < edge) {
    top = anchor.bottom + gap;
  }
  top = Math.round(Math.min(Math.max(top, edge), maxTop));
  return { top, left };
}

export const computeHoverCardPosition = computeAnchoredPopoverPosition;
