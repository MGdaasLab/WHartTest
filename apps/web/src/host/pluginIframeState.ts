export const SIGNED_ASSET_PREFIX = '/api/v1/plugin-assets/s/';
export const LOCAL_ASSET_PREFIX = '/api/v1/plugin-assets/';
export const SIGNED_DRAFT_ASSET_PREFIX = '/api/v1/plugin-studio/drafts/s/';
export const ASSET_TOKEN_REFRESH_MARGIN_MS = 60_000;
export const ASSET_TOKEN_PROACTIVE_LEAD_MS = 5 * 60_000;

export function isLocalPluginAssetUrl(url: string): boolean {
  const matchedPrefix = url.startsWith(LOCAL_ASSET_PREFIX)
    ? LOCAL_ASSET_PREFIX
    : url.startsWith(SIGNED_DRAFT_ASSET_PREFIX)
      ? SIGNED_DRAFT_ASSET_PREFIX
      : null;
  if (!matchedPrefix || url.startsWith('//') || url.includes('\\')) {
    return false;
  }
  const pathOnly = url.split('#', 1)[0].split('?', 1)[0];
  const segments = pathOnly.slice(matchedPrefix.length).split('/');
  return !segments.some((seg) => {
    try {
      const decoded = decodeURIComponent(seg);
      return decoded === '.' || decoded === '..';
    } catch {
      return true;
    }
  });
}

export function parseSignedAssetExpiryMs(url: string): number | null {
  const prefix = url.startsWith(SIGNED_ASSET_PREFIX)
    ? SIGNED_ASSET_PREFIX
    : url.startsWith(SIGNED_DRAFT_ASSET_PREFIX)
      ? SIGNED_DRAFT_ASSET_PREFIX
      : null;
  if (!prefix) return null;
  const tokenPart = url.slice(prefix.length).split('/', 1)[0];
  const expStr = tokenPart.split('.', 1)[0];
  if (!/^\d+$/.test(expStr)) return null;
  const expSec = Number(expStr);
  return Number.isFinite(expSec) ? expSec * 1000 : null;
}

export function stripSignedAssetToken(url: string): string {
  if (url.startsWith(SIGNED_DRAFT_ASSET_PREFIX)) {
    const rest = url.slice(SIGNED_DRAFT_ASSET_PREFIX.length);
    const slashIdx = rest.indexOf('/');
    if (slashIdx < 0) return url;
    return `/api/v1/plugin-studio/drafts/${rest.slice(slashIdx + 1)}`;
  }
  if (!url.startsWith(SIGNED_ASSET_PREFIX)) return url;
  const rest = url.slice(SIGNED_ASSET_PREFIX.length);
  const slashIdx = rest.indexOf('/');
  if (slashIdx < 0) return url;
  return `/api/v1/plugin-assets/${rest.slice(slashIdx + 1)}`;
}

export function isTokenNearExpiry(
  url: string,
  marginMs = ASSET_TOKEN_REFRESH_MARGIN_MS,
  nowMs = Date.now(),
): boolean {
  const expMs = parseSignedAssetExpiryMs(url);
  return expMs !== null && expMs <= nowMs + marginMs;
}

export function shouldRotateReadyFrame(params: {
  currentSrc: string | null;
  nextSrc: string;
  currentBridgeToken: string | undefined;
  nextBridgeToken: string | undefined;
  nowMs?: number;
}): boolean {
  const { currentSrc, nextSrc, currentBridgeToken, nextBridgeToken, nowMs = Date.now() } = params;
  if (!currentSrc || stripSignedAssetToken(currentSrc) !== stripSignedAssetToken(nextSrc)) {
    return false;
  }
  if (nextBridgeToken !== currentBridgeToken) {
    return true;
  }
  if (currentSrc === nextSrc) {
    return false;
  }
  if (isTokenNearExpiry(currentSrc, ASSET_TOKEN_PROACTIVE_LEAD_MS + 5_000, nowMs)) {
    return true;
  }
  const currentExp = parseSignedAssetExpiryMs(currentSrc);
  const nextExp = parseSignedAssetExpiryMs(nextSrc);
  if (currentExp !== null && nextExp !== null && nextExp > currentExp) {
    return true;
  }
  if (currentExp !== null && nextExp === null) {
    return true;
  }
  return false;
}

export interface NextRefreshStep {
  action: 'wait_proactive' | 'wait_expiry_guard' | 'expire_now';
  delayMs: number;
}

export function computeNextRefreshStep(params: {
  activeSrc: string;
  nowMs?: number;
}): NextRefreshStep | null {
  const { activeSrc, nowMs = Date.now() } = params;
  const expMs = parseSignedAssetExpiryMs(activeSrc);
  if (expMs === null) {
    return null;
  }
  if (nowMs >= expMs - ASSET_TOKEN_REFRESH_MARGIN_MS) {
    return { action: 'expire_now', delayMs: 0 };
  }
  if (nowMs >= expMs - ASSET_TOKEN_PROACTIVE_LEAD_MS) {
    return {
      action: 'wait_expiry_guard',
      delayMs: Math.max(0, expMs - ASSET_TOKEN_REFRESH_MARGIN_MS - nowMs),
    };
  }
  return {
    action: 'wait_proactive',
    delayMs: Math.max(0, expMs - ASSET_TOKEN_PROACTIVE_LEAD_MS - nowMs),
  };
}

export interface PluginIframeSessionTokens {
  src: string;
  bridgeToken?: string;
}

export const DRAFT_BRIDGE_PREFIX = '/api/v1/plugin-studio/drafts/';

export function isDraftBridgeBasePath(bridgeBasePath?: string | null): boolean {
  if (!bridgeBasePath) return false;
  return bridgeBasePath.replace(/\/+$/, '').startsWith(DRAFT_BRIDGE_PREFIX);
}

const DRAFT_PREVIEW_INVOKE_MESSAGES: Record<'zh' | 'en', (method: string) => string> = {
  zh: (method) =>
    `草稿实时预览阶段尚未安装并启动常驻 T1 worker，${method} 仅在安装并启用插件后可用（草稿阶段可通过 smokeAction 冒烟测试后端动作）。`,
  en: (method) =>
    `${method} is unavailable in draft live preview because the persistent T1 worker is not installed yet; validate with smokeAction or install and enable the plugin first.`,
};

export function buildDraftPreviewUnavailableError(
  method: string,
  language: 'zh' | 'en',
): string {
  const formatter = DRAFT_PREVIEW_INVOKE_MESSAGES[language] ?? DRAFT_PREVIEW_INVOKE_MESSAGES.zh;
  return formatter(method);
}

export function resolveIframeSessionRefreshResult(
  outcome: boolean | PluginIframeSessionTokens | null | undefined,
  fallbackSrc: string,
  fallbackBridgeToken: string | undefined,
): { ok: boolean; src: string; bridgeToken: string | undefined } {
  if (!outcome) {
    return { ok: false, src: fallbackSrc, bridgeToken: fallbackBridgeToken };
  }
  if (typeof outcome === 'object') {
    const nextSrc = typeof outcome.src === 'string' && outcome.src.length > 0 ? outcome.src : fallbackSrc;
    const nextToken =
      typeof outcome.bridgeToken === 'string' && outcome.bridgeToken.length > 0
        ? outcome.bridgeToken
        : fallbackBridgeToken;
    return { ok: Boolean(nextSrc), src: nextSrc, bridgeToken: nextToken };
  }
  return { ok: true, src: fallbackSrc, bridgeToken: fallbackBridgeToken };
}

export function mergeDraftLiveTokens(params: {
  currentPreviewUrl: string;
  currentBridgeToken: string;
  incomingPreviewUrl?: string;
  incomingBridgeToken?: string;
  forceRenew?: boolean;
  nowMs?: number;
}): { previewUrl: string; bridgeToken: string } {
  const {
    currentPreviewUrl,
    currentBridgeToken,
    incomingPreviewUrl = '',
    incomingBridgeToken = '',
    forceRenew = false,
    nowMs = Date.now(),
  } = params;

  const cleanIncomingUrl = incomingPreviewUrl.trim();
  const cleanIncomingToken = incomingBridgeToken.trim();
  if (!cleanIncomingUrl) {
    return {
      previewUrl: currentPreviewUrl,
      bridgeToken: currentBridgeToken,
    };
  }
  if (forceRenew || !currentPreviewUrl || !currentBridgeToken) {
    return {
      previewUrl: cleanIncomingUrl,
      bridgeToken: cleanIncomingToken || currentBridgeToken,
    };
  }
  // 被动状态同步（挂载或 wh:pluginschange）时，若当前草稿预览令牌尚未进入 5 分钟续签窗口，
  // 保留当前令牌以避免已就绪 iframe 在挂载瞬间发生无意义的二次重载闪烁（WHTEST-513）。
  if (isTokenNearExpiry(currentPreviewUrl, ASSET_TOKEN_PROACTIVE_LEAD_MS, nowMs)) {
    return {
      previewUrl: cleanIncomingUrl,
      bridgeToken: cleanIncomingToken || currentBridgeToken,
    };
  }
  return {
    previewUrl: currentPreviewUrl,
    bridgeToken: currentBridgeToken,
  };
}
