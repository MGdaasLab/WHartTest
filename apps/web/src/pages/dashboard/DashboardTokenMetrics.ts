/**
 * 仪表盘 Token 构成计算（零运行时依赖叶子模块）：
 * 同步承载 `input` / `output` / `unsplit`（存量未拆分会话 Token），保证构成条与百分比同分母。
 */
export interface DashboardTokenBreakdownInput {
  total: number;
  input: number;
  output: number;
  unsplit: number;
  cacheRead: number;
}

export interface DashboardTokenComposition {
  uncachedInputTokens: number;
  cachedInputTokens: number;
  outputTokens: number;
  unsplitTokens: number;
  compSum: number;
  uncachedPct: number;
  cachePct: number;
  outPct: number;
  unsplitPct: number;
}

export function computeDashboardTokenComposition(
  tokens: DashboardTokenBreakdownInput | null | undefined,
): DashboardTokenComposition {
  if (!tokens) {
    return {
      uncachedInputTokens: 0,
      cachedInputTokens: 0,
      outputTokens: 0,
      unsplitTokens: 0,
      compSum: 0,
      uncachedPct: 0,
      cachePct: 0,
      outPct: 0,
      unsplitPct: 0,
    };
  }
  const input = Math.max(0, tokens.input);
  const output = Math.max(0, tokens.output);
  const cacheRead = Math.max(0, tokens.cacheRead);
  const uncachedInputTokens = Math.max(0, input - cacheRead);
  const cachedInputTokens = Math.min(cacheRead, input || cacheRead);
  const splitSum = uncachedInputTokens + cachedInputTokens + output;
  const unsplitTokens = Math.max(0, tokens.unsplit, Math.max(0, tokens.total - splitSum));
  const compSum = splitSum + unsplitTokens;
  if (compSum <= 0) {
    return {
      uncachedInputTokens,
      cachedInputTokens,
      outputTokens: output,
      unsplitTokens,
      compSum: 0,
      uncachedPct: 0,
      cachePct: 0,
      outPct: 0,
      unsplitPct: 0,
    };
  }
  return {
    uncachedInputTokens,
    cachedInputTokens,
    outputTokens: output,
    unsplitTokens,
    compSum,
    uncachedPct: (uncachedInputTokens / compSum) * 100,
    cachePct: (cachedInputTokens / compSum) * 100,
    outPct: (output / compSum) * 100,
    unsplitPct: (unsplitTokens / compSum) * 100,
  };
}
