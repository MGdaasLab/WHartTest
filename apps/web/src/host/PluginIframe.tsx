import { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react';
import {
  WHARTTEST_TOKENS,
  collectPluginThemeTokens,
  getT2IframeSandboxAttr,
  type T2_PLUGIN_THEME_TOKENS,
} from '@wharttest/ui-kit';
import {
  T2_BRIDGE_CAPABILITIES,
  T2_BRIDGE_PROTOCOL_VERSION,
  validateAndHandleT2Message,
} from '@wharttest/ui-plugin-sdk';
import { ApiError, api, getToken, type ApiRequestInit } from '../lib/api';
import { navigate } from '../router';
import { VoiceRecorderController } from '../lib/audioCapture';
import type { ChatMessage, ChatSessionDetail, ChatToolCall } from '../pages/chat/ChatPage.types';
import { chatStreamStore } from '../pages/chat/ChatStreamStore';
import {
  createPluginSetupDeadline,
  localizePluginSetup,
  pluginSetupRpcTimeoutMessage,
  type PluginSetupStatus,
} from '../pages/plugin-market/PluginMarket.setup';
import { PluginIframeAudioBridge } from './pluginIframeAudio';
import {
  PLUGIN_AI_CANCEL_ID_LIMIT,
  PLUGIN_AI_IDLE_TIMEOUT_MS,
  normalizePluginAiCallId,
  restorePluginAiErrorCode,
  type PluginAiFailure,
} from './pluginAiBridge';
import {
  DOWNLOAD_REVOKE_DELAY_MS,
  PluginDownloadError,
  PluginDownloadRateLimiter,
  preparePluginDownload,
  restorePluginDownloadErrorCode,
  type PluginDownloadFailure,
  type PreparedPluginDownload,
} from './pluginDownload';
import {
  PluginFileUploadError,
  preparePluginFileUpload,
  restorePluginFileUploadErrorCode,
  type PluginFileUploadFailure,
} from './pluginFileUpload';
import {
  PluginInteropClientError,
  buildPluginInteropAvailableUrl,
  buildPluginInteropCallBody,
  isPluginInteropErrorCode,
  restorePluginInteropErrorCode,
  type PluginInteropFailure,
} from './pluginInterop';
import { buildPluginNavTarget, pluginNavigationKey } from './pluginNavigate';
import { onPluginDataChanged } from './pluginDataChanges';
import {
  dispatchPluginChatHandoffEvent,
  preparePluginChatHandoff,
  stagePluginChatHandoff,
} from './pluginChatHandoff';
import {
  dispatchQuickChatFocusSessionEvent,
  resolvePluginChatHandoffSession,
} from './pluginChatHandoffSessions';
import { buildProjectPluginNavEntries } from './projectPluginSlugs';
import { useComposition } from './CompositionProvider';
import { useProjectLayer } from './projectLayerContext';
import { useTheme, type Language } from './ThemeProvider';
import { useCurrentVersion, useProjectVersions } from './versionContext';
import {
  ASSET_TOKEN_REFRESH_MARGIN_MS,
  buildDraftPreviewUnavailableError,
  computeNextRefreshStep,
  isDraftBridgeBasePath,
  isLocalPluginAssetUrl,
  isTokenNearExpiry,
  parseSignedAssetExpiryMs,
  resolveIframeSessionRefreshResult,
  shouldRotateReadyFrame,
  stripSignedAssetToken,
  type PluginIframeSessionTokens,
} from './pluginIframeState';
import { Button } from 'antd';
import { PageLoading } from './PageLoading';


export {
  isLocalPluginAssetUrl,
  parseSignedAssetExpiryMs,
  stripSignedAssetToken,
  type PluginIframeSessionTokens,
};

export interface PluginIframeProps {
  pluginId: string;
  src: string;
  title: string;
  apiAllowlist?: string[];
  bridgeToken?: string;
  /** 可选自定义桥接 API 基址（草稿实时预览指向 /api/v1/plugin-studio/drafts/:id/bridge）。 */
  bridgeBasePath?: string;
  /** 可选会话续签回调（草稿实时预览在临近过期或令牌失效时拉取草稿详情换取新 previewUrl/bridgeToken）。 */
  onRefreshSession?: () => Promise<boolean | PluginIframeSessionTokens | null>;
  minHeight?: number;
  /** 整页插件 / 固定画布模式：铺满父容器 100% 宽高，由插件自身掌控布局与滚动；此时插件报的 resize 不生效（画布由宿主定）。 */
  fillHeight?: boolean;
  /**
   * 页面深链参数（`/projects/<id>/p/<slug>?caseId=…` 里的查询串，由 `PluginPage` 从路由读出）。
   * 只进 `host.context` 的 `navigation`，不拼进插件资产 URL；插件在启动时读一次（刷新 / 前进后退都成立），
   * 页面已经开着时参数变了会经 `host.context.changed` 再推一次（路由只换查询串、页面不重挂）。
   */
  navigation?: Readonly<Record<string, string>> | null;
}

const PLUGIN_FRAME_LOADING: Record<Language, string> = {
  zh: '正在加载插件…',
  en: 'Loading plugin…',
};

function clampHeight(value: unknown, minHeight: number): number | null {
  if (typeof value !== 'number' || !Number.isFinite(value)) return null;
  return Math.max(minHeight, Math.min(2400, Math.round(value)));
}

interface FrameState {
  src: string | null;
  bridgeToken: string | undefined;
  nonce: string;
  epoch: number;
}

function generateFrameNonce(): string {
  return typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function'
    ? crypto.randomUUID()
    : `${Date.now().toString(36)}-${Math.random().toString(36).slice(2)}`;
}

const ALLOWED_INVOKE_METHODS = new Set(['GET', 'POST', 'PUT', 'PATCH', 'DELETE']);

/**
 * `plugin.ai.progress` 的转发节流：同一 callId 两次转发至少间隔 5 秒（首个进度立即发）。
 * 插件桥拿它给自己的静默计时器续期——「还在输出就不判超时」；事件只表达流活着，不携带任何输出内容。
 */
const PLUGIN_AI_PROGRESS_MIN_INTERVAL_MS = 5000;

function sanitizeSubpath(raw: string): string {
  const segments = raw.replace(/^\/+/, '').split('/').filter(Boolean);
  if (segments.length === 0 || segments.some((seg) => seg === '.' || seg === '..')) {
    throw new Error('Invalid plugin action path');
  }
  return segments.map((seg) => encodeURIComponent(seg)).join('/');
}

/**
 * 宿主页面替沙箱里的插件把文件写到用户磁盘上（插件自己触发的 `<a download>` 会被 `allow-scripts` 沙箱拦掉）。
 * 入参已过 `preparePluginDownload` 的全部校验，这里只负责触发浏览器的下载。
 */
function savePluginFile({ filename, mimeType, bytes }: PreparedPluginDownload): number {
  const url = URL.createObjectURL(new Blob([bytes], { type: mimeType }));
  const anchor = document.createElement('a');
  anchor.href = url;
  anchor.download = filename;
  document.body.appendChild(anchor);
  anchor.click();
  anchor.remove();
  // 不能立刻 revoke：部分浏览器要到下一轮任务才去读 Blob，立即释放会下到空文件。
  window.setTimeout(() => URL.revokeObjectURL(url), DOWNLOAD_REVOKE_DELAY_MS);
  return bytes.byteLength;
}

/**
 * 旧调色板的 6 个键各自对应哪个 theme.css 设计变量。
 * 这 6 个键名只为兼容既有插件而保留，值不再取旧调色板，而是对应设计变量的实时值——只用旧键名的插件（如语音输入）
 * 也和宿主一致。类型约束两头：左列必须覆盖 `WHARTTEST_TOKENS` 的每个键，右列必须是推送清单里的变量。
 */
const LEGACY_PLUGIN_THEME_KEYS = [
  ['--primary-6', '--accent'],
  ['--bg-workspace', '--bg'],
  ['--surface', '--surface'],
  ['--border', '--border'],
  ['--text-1', '--text'],
  ['--text-2', '--text-secondary'],
] as const satisfies ReadonlyArray<
  readonly [keyof typeof WHARTTEST_TOKENS.light, (typeof T2_PLUGIN_THEME_TOKENS)[number]]
>;

/**
 * 推给插件的主题变量：6 个旧键名在前（值是对应设计变量的实时值），设计变量本身在后、按原名。
 * 每次发送都现读、不缓存：主题一变，读到的就是新值。
 * 只有读不到样式时（没有 document 的测试环境，或某个变量在当前主题里没有声明）旧键才回落到 `WHARTTEST_TOKENS` 的旧值。
 */
function buildPluginThemeTokens(mode: keyof typeof WHARTTEST_TOKENS): Record<string, string> {
  const live = collectPluginThemeTokens();
  const legacy = WHARTTEST_TOKENS[mode];
  const tokens: Record<string, string> = {};
  for (const [legacyKey, source] of LEGACY_PLUGIN_THEME_KEYS) {
    tokens[legacyKey] = live[source] ?? legacy[legacyKey];
  }
  return { ...tokens, ...live };
}

/**
 * Sandboxed T2 plugin iframe host with postMessage RPC bridge (PLUGIN-ARCHITECTURE §5.7).
 *
 * Security invariants:
 * - Always renders `sandbox="allow-scripts"` without `allow-same-origin` (opaque `null` origin).
 * - Never sends session cookies / Authorization headers inside the iframe.
 * - Verifies `event.source === iframeRef.current?.contentWindow`, `event.origin === 'null'`,
 *   per-frame handshake sessionToken (`bridgeToken:nonce`), navigation revocation, and strict `apiAllowlist` checks.
 */
export function PluginIframe({
  pluginId,
  src,
  title,
  apiAllowlist = [],
  bridgeToken,
  bridgeBasePath,
  onRefreshSession,
  minHeight = 260,
  fillHeight = false,
  navigation = null,
}: PluginIframeProps) {
  const iframeRef = useRef<HTMLIFrameElement | null>(null);
  const { mode, language } = useTheme();
  const { composition, refresh } = useComposition();
  const projectLayer = useProjectLayer();
  const { versions: projectVersions } = useProjectVersions();
  const { current: currentVersion, scope: versionScope } = useCurrentVersion();
  const [frameHeight, setFrameHeight] = useState<number>(minHeight);
  // 插件 Modal/Drawer 蒙版只画在 iframe 内；宿主不补全局蒙版。
  // 最大化插件弹窗时，插件经 host.modal.mask(expanded) 请求把 iframe 本体抬到宿主视口全屏。
  const [hostFrameExpanded, setHostFrameExpanded] = useState(false);
  // 插件内 Modal/Drawer 是否打开：只作为宿主浮层（如快捷对话）的层级/宽度参考，不补蒙版。
  const [hostOverlayOpen, setHostOverlayOpen] = useState(false);
  const [hostOverlayWidth, setHostOverlayWidth] = useState(0);
  // iframe 先挂载才能完成 load + ready 握手；loading 只做遮罩，不能延迟挂载。
  const [frameReady, setFrameReady] = useState(false);

  const assetIdentity = stripSignedAssetToken(src);
  const [frameState, setFrameState] = useState<FrameState>(() => {
    if (isTokenNearExpiry(src)) {
      return { src: null, bridgeToken: undefined, nonce: '', epoch: 0 };
    }
    const pairedToken =
      isLocalPluginAssetUrl(src) && typeof bridgeToken === 'string' && bridgeToken.length > 0
        ? bridgeToken
        : undefined;
    return {
      src,
      bridgeToken: pairedToken,
      nonce: pairedToken ? generateFrameNonce() : '',
      epoch: 1,
    };
  });

  // 新 iframe 不会知道旧实例发过的全屏状态；资源周期轮换 / 恢复时先清掉，避免宿主残留全屏壳。
  useEffect(() => {
    setHostFrameExpanded(false);
    setHostOverlayOpen(false);
    setHostOverlayWidth(0);
    setFrameReady(false);
  }, [frameState.epoch]);
  const [recoveryState, setRecoveryState] = useState<'idle' | 'refreshing' | 'expired' | 'revoked'>(() =>
    isTokenNearExpiry(src) ? 'refreshing' : 'idle',
  );
  const isReadyRef = useRef(false);
  const handshakeOkRef = useRef(false);
  const revokedRef = useRef(false);
  const loadCountRef = useRef(0);
  const pendingReadyRef = useRef<Window | null>(null);
  const portRef = useRef<MessagePort | null>(null);
  const portIssuedRef = useRef(false);
  const mountedRef = useRef(true);
  const audioBridgeRef = useRef<PluginIframeAudioBridge | null>(null);
  /**
   * 本 iframe 实例在途的 `host.ai.complete`：插件可按 callId 取消（`host.ai.cancel`），
   * AI 对话里点「停止」时也经同一个 controller 断开 HTTP 流，让服务端按断连收尾。
   */
  const aiCallsRef = useRef(
    new Map<
      string,
      {
        controller: AbortController;
        callState: { reason: '' | 'stopped' | 'cancelled' | 'disposed' | 'timeout' };
      }
    >(),
  );
  /** 没带 callId 的老插件也给它一个稳定的流键：停止回调按「会话 × 流键」登记（WHTEST-1240）。 */
  const aiCallSeqRef = useRef(0);
  /** `host.download` 的限频：随这个插件 iframe 实例（重载、换令牌都不重置），卸载时一起丢掉。 */
  const downloadLimiterRef = useRef<PluginDownloadRateLimiter | null>(null);
  /** `plugin.ai.progress` 的按调用节流：callId → 上次转发时间；调用结束（finally）即清。 */
  const aiProgressSentAtRef = useRef(new Map<string, number>());
  const getAudioBridge = useCallback((): PluginIframeAudioBridge => {
    if (!audioBridgeRef.current) {
      audioBridgeRef.current = new PluginIframeAudioBridge({
        createRecorder: () => new VoiceRecorderController(),
        isBridgeActive: () => mountedRef.current && !revokedRef.current && portRef.current !== null,
        postEvent: (evt) => {
          portRef.current?.postMessage({
            v: T2_BRIDGE_PROTOCOL_VERSION,
            kind: 'evt',
            topic: evt.topic,
            payload: evt.payload,
          });
        },
      });
    }
    return audioBridgeRef.current;
  }, []);
  const pendingReloadRef = useRef(false);
  const bridgeRefreshPromiseRef = useRef<Promise<boolean> | null>(null);
  const onRefreshSessionRef = useRef(onRefreshSession);
  const latestSrcRef = useRef(src);
  const latestBridgeTokenRef = useRef(bridgeToken);
  const modeRef = useRef(mode);
  const languageRef = useRef(language);
  const compositionRef = useRef(composition);
  const fillHeightRef = useRef(fillHeight);
  const projectLayerRef = useRef(projectLayer);
  const projectVersionsRef = useRef(projectVersions);
  const currentVersionRef = useRef(currentVersion);
  const versionScopeRef = useRef(versionScope);
  const navigationRef = useRef<Readonly<Record<string, string>> | null>(null);
  navigationRef.current =
    navigation && typeof navigation === 'object' && Object.keys(navigation).length > 0 ? navigation : null;
  onRefreshSessionRef.current = onRefreshSession;
  latestSrcRef.current = src;
  latestBridgeTokenRef.current = bridgeToken;
  modeRef.current = mode;
  languageRef.current = language;
  compositionRef.current = composition;
  fillHeightRef.current = fillHeight;
  projectLayerRef.current = projectLayer;
  projectVersionsRef.current = projectVersions;
  currentVersionRef.current = currentVersion;
  versionScopeRef.current = versionScope;

  const buildHostContextSnapshot = useCallback(() => {
    const comp = compositionRef.current;
    const compUser = comp?.user;
    const layer = projectLayerRef.current;
    const resolvedProject = layer.project
      ? { id: layer.project.id, name: layer.project.name, status: layer.project.status }
      : layer.projectId
        ? {
            id: layer.projectId,
            name: comp?.project?.id === layer.projectId ? comp.project.name : layer.projectId,
          }
        : comp?.project ?? null;
    const curVer = currentVersionRef.current;
    const compactVersion = curVer
      ? { id: curVer.id, name: curVer.name, status: curVer.status }
      : null;
    const compactVersions = (projectVersionsRef.current ?? []).map((v) => ({
      id: v.id,
      name: v.name,
      status: v.status,
      ...(v.createdAt ? { createdAt: v.createdAt } : {}),
    }));
    return {
      surface: fillHeightRef.current ? 'page' : 'card',
      mode: modeRef.current,
      language: languageRef.current,
      project: resolvedProject,
      tenant: comp?.tenant ?? null,
      user: compUser
        ? { id: compUser.id, displayName: compUser.displayName ?? compUser.id }
        : null,
      version: compactVersion,
      versionId: compactVersion?.id ?? null,
      // 版本范围：'all' = 用户正在看全部版本（跟随最新，列表不按版本过滤）；'version' = 只看 versionId 这一个版本的增量。
      // version / versionId 在两种范围下都是「所选版本或最新的非归档版本」：新建的数据落进它。
      versionScope: versionScopeRef.current,
      versions: compactVersions,
      // 深链参数只给这一页读（宿主路由的查询串），不是权限信息（C1）。
      ...(navigationRef.current ? { navigation: { ...navigationRef.current } } : {}),
    };
  }, []);

  const lastIdentityRef = useRef(assetIdentity);
  const recoveryAttemptsRef = useRef(0);
  const watchdogTimerRef = useRef<number | null>(null);
  const frameStateRef = useRef<FrameState>(frameState);

  const activeSrc = frameState.src;
  const activeBridgeToken = frameState.bridgeToken;
  const isLocalAsset = Boolean(activeSrc && isLocalPluginAssetUrl(activeSrc));
  const canBridgeRpc = Boolean(
    isLocalAsset && typeof activeBridgeToken === 'string' && activeBridgeToken.length > 0,
  );
  const sessionToken =
    canBridgeRpc && activeBridgeToken && frameState.nonce
      ? `${activeBridgeToken}:${frameState.nonce}`
      : undefined;
  const iframeSrc = activeSrc;

  useEffect(() => {
    frameStateRef.current = frameState;
  }, [frameState]);

  const closeBridgePort = useCallback(() => {
    audioBridgeRef.current?.cancel();
    const port = portRef.current;
    if (port) {
      port.onmessage = null;
      port.close();
      portRef.current = null;
    }
    portIssuedRef.current = false;
  }, []);

  const transitionFrame = useCallback(
    (nextSrc: string | null, nextToken?: string) => {
      // 换帧后旧 iframe 的 RPC 应答已经没有接收方：先断开它留下的 AI 流，避免模型白跑。
      // 页面导航/卸载不在这里（closeBridgePort 的 unmount 收尾也不 abort）：流要留给 AI 对话
      // 里显示与「停止」，插件页面重新加载后由插件把遗留任务标记为已中断。
      for (const entry of aiCallsRef.current.values()) {
        entry.callState.reason = 'disposed';
        entry.controller.abort();
      }
      aiCallsRef.current.clear();
      closeBridgePort();
      pendingReadyRef.current = null;
      handshakeOkRef.current = false;
      revokedRef.current = false;
      loadCountRef.current = 0;
      pendingReloadRef.current = false;
      // 新帧重置恢复预算：上一帧用掉的会话刷新次数不连坐到这一帧——否则快速连刷下第一帧耗掉
      // 唯一一次恢复后，换帧若再丢一次 ready 握手就再也没有看门狗兜底，插件页永久停在加载中。
      recoveryAttemptsRef.current = 0;
      const pairedToken =
        nextSrc &&
        isLocalPluginAssetUrl(nextSrc) &&
        typeof nextToken === 'string' &&
        nextToken.length > 0
          ? nextToken
          : undefined;
      const nextState: FrameState = {
        src: nextSrc,
        bridgeToken: pairedToken,
        nonce: pairedToken ? generateFrameNonce() : '',
        epoch: nextSrc ? frameStateRef.current.epoch + 1 : frameStateRef.current.epoch,
      };
      frameStateRef.current = nextState;
      setFrameState(nextState);
      // 新文档尚未请求过弹窗：清掉上一文档经 host.modal.mask 请求的全屏抬升。
      // 否则重载 / 刷新会话换帧后全屏 shell 会残留。
      setHostFrameExpanded(false);
      setHostOverlayOpen(false);
      setHostOverlayWidth(0);
    },
    [closeBridgePort],
  );

  const clearWatchdog = useCallback(() => {
    if (watchdogTimerRef.current !== null) {
      window.clearTimeout(watchdogTimerRef.current);
      watchdogTimerRef.current = null;
    }
  }, []);

  const runSessionRefresh = useCallback((): Promise<boolean> => {
    if (bridgeRefreshPromiseRef.current) {
      return bridgeRefreshPromiseRef.current;
    }
    const customRefresh = onRefreshSessionRef.current;
    const task = (customRefresh ? customRefresh() : refresh(true))
      .then((outcome) => {
        const resolved = resolveIframeSessionRefreshResult(
          outcome,
          latestSrcRef.current,
          latestBridgeTokenRef.current,
        );
        if (resolved.ok) {
          latestSrcRef.current = resolved.src;
          latestBridgeTokenRef.current = resolved.bridgeToken;
        }
        return resolved.ok;
      })
      .catch(() => false)
      .finally(() => {
        if (bridgeRefreshPromiseRef.current === task) {
          bridgeRefreshPromiseRef.current = null;
        }
      });
    bridgeRefreshPromiseRef.current = task;
    return task;
  }, [refresh]);

  const allowlistKey = apiAllowlist.join('\0');
  const allowlistRef = useRef<string[]>(apiAllowlist);
  allowlistRef.current = apiAllowlist;

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      // 在途的 host.ai.complete 不在这里 abort：离开插件页后它仍要在「AI 对话」里显示进度并可停止；
      // 停止回调登记在 chatStreamStore，页面卸载不影响它。整页刷新/退出时由浏览器连带断开。
      mountedRef.current = false;
      pendingReadyRef.current = null;
      pendingReloadRef.current = false;
      clearWatchdog();
      closeBridgePort();
    };
  }, [clearWatchdog, closeBridgePort]);

  useEffect(() => {
    setFrameHeight(minHeight);
  }, [assetIdentity, minHeight]);

  useEffect(() => {
    if (recoveryState !== 'refreshing') return undefined;
    const fallbackTimer = window.setTimeout(() => {
      pendingReloadRef.current = false;
      setRecoveryState((curr) => (curr === 'refreshing' ? 'expired' : curr));
    }, 6000);
    return () => window.clearTimeout(fallbackTimer);
  }, [recoveryState]);

  useEffect(() => {
    if (!activeSrc || recoveryState !== 'idle') return undefined;
    if (parseSignedAssetExpiryMs(activeSrc) === null) return undefined;
    let cancelled = false;
    let timerId: number | null = null;

    const scheduleNext = () => {
      if (cancelled) return;
      const step = computeNextRefreshStep({ activeSrc });
      if (!step) return;
      if (step.action === 'wait_proactive') {
        timerId = window.setTimeout(() => {
          void runSessionRefresh().finally(() => {
            // 若刷新失败或后端仍在同一令牌桶内未轮换，继续排期到 exp-60s 兜底刷新/提示。
            if (!cancelled && frameStateRef.current.src === activeSrc) {
              scheduleNext();
            }
          });
        }, step.delayMs);
        return;
      }
      timerId = window.setTimeout(() => {
        if (!cancelled) {
          triggerSessionRefreshRef.current(activeSrc, frameStateRef.current.bridgeToken);
        }
      }, step.delayMs);
    };

    scheduleNext();
    return () => {
      cancelled = true;
      if (timerId !== null) window.clearTimeout(timerId);
    };
  }, [activeSrc, recoveryState, runSessionRefresh]);

  useEffect(() => {
    let cancelled = false;
    if (lastIdentityRef.current !== assetIdentity) {
      lastIdentityRef.current = assetIdentity;
      revokedRef.current = false;
      isReadyRef.current = false;
      recoveryAttemptsRef.current = 0;
      clearWatchdog();
    }

    const currentFrame = frameStateRef.current;
    const currentSrc = currentFrame.src;
    const pairedToken =
      isLocalPluginAssetUrl(src) && typeof bridgeToken === 'string' && bridgeToken.length > 0
        ? bridgeToken
        : undefined;

    if (isTokenNearExpiry(src)) {
      if (currentSrc !== null || currentFrame.bridgeToken !== undefined) {
        transitionFrame(null);
      }
      if (recoveryAttemptsRef.current < 2) {
        recoveryAttemptsRef.current += 1;
        setRecoveryState('refreshing');
        void runSessionRefresh().finally(() => {
          if (cancelled) return;
          window.setTimeout(() => {
            if (!cancelled) {
              setRecoveryState((curr) => (curr === 'refreshing' ? 'expired' : curr));
            }
          }, 500);
        });
      } else {
        setRecoveryState('expired');
      }
      return () => {
        cancelled = true;
      };
    }

    if (revokedRef.current) {
      return () => {
        cancelled = true;
      };
    }

    setRecoveryState('idle');

    if (
      shouldRotateReadyFrame({
        currentSrc,
        nextSrc: src,
        currentBridgeToken: currentFrame.bridgeToken,
        nextBridgeToken: pairedToken,
      })
    ) {
      // 已加载的 iframe 在获得更新周期的签名 URL（即使旧链接尚未进入 60 秒过期窗口）
      // 或 bridgeToken 轮转时立即整帧换新，保留当前高度不闪烁，防止到期后子资源 401 / RPC 403 卡死。
      isReadyRef.current = false;
      recoveryAttemptsRef.current = 0;
      transitionFrame(src, pairedToken);
      return () => {
        cancelled = true;
      };
    }

    if (!currentSrc || stripSignedAssetToken(currentSrc) !== assetIdentity) {
      recoveryAttemptsRef.current = 0;
      transitionFrame(src, pairedToken);
    } else if (!isReadyRef.current) {
      if (currentSrc !== src || (!currentFrame.bridgeToken && pairedToken)) {
        transitionFrame(src, pairedToken);
      }
    }
    return () => {
      cancelled = true;
    };
  }, [src, assetIdentity, bridgeToken, runSessionRefresh, clearWatchdog, transitionFrame]);

  useEffect(() => () => clearWatchdog(), [clearWatchdog]);

  useEffect(() => {
    // ThemeProvider 要到它自己的 passive effect 里才把 data-theme 写到 <html> 上，而 React 18 的 passive effect 是
    // 子组件先于父组件执行：在这里同步读样式，读到的是切换前的旧值。所以推迟到下一个宏任务（本次提交的所有 effect 都已
    // 跑完）再读、再推。顶栏切换与跟随系统时的系统主题变化走的是同一条路：mode 变 → 这个 effect 重跑 → 现读新值。
    const timer = window.setTimeout(() => {
      const themePayload = {
        v: T2_BRIDGE_PROTOCOL_VERSION,
        kind: 'theme',
        tokens: buildPluginThemeTokens(mode),
        dark: mode === 'dark',
      };
      if (portRef.current) {
        portRef.current.postMessage(themePayload);
        return;
      }
      const win = iframeRef.current?.contentWindow;
      if (win) win.postMessage(themePayload, '*');
    }, 0);
    return () => window.clearTimeout(timer);
  }, [mode]);

  const versionsDigest = projectVersions.map((v) => `${v.id}:${v.name}:${v.status}`).join('|');
  // 深链参数变了要补推一次：插件页已经开着时路由只换了查询串（点通知、跳到本页的 host.navigate），
  // 页面不会重挂，不推就收不到新的定位参数。参数没变时键不变，不产生多余的推送。
  const navigationDigest = pluginNavigationKey(navigation);

  useEffect(() => {
    if (!portRef.current || revokedRef.current || !handshakeOkRef.current) return;
    portRef.current.postMessage({
      v: T2_BRIDGE_PROTOCOL_VERSION,
      kind: 'evt',
      topic: 'host.context.changed',
      payload: buildHostContextSnapshot(),
    });
  }, [
    mode,
    language,
    fillHeight,
    projectLayer.projectId,
    projectLayer.project?.name,
    currentVersion?.id,
    currentVersion?.name,
    currentVersion?.status,
    versionScope,
    versionsDigest,
    navigationDigest,
    buildHostContextSnapshot,
  ]);

  // AI 工具写本插件数据的单向弱通知（t-1174）：只认准本 pluginId 的事件经桥推 host.dataChanged，
  // 插件收到后静默重拉自己的数据。桥没建好就不推——弱通知不补投，丢失即等下一次触发；
  // 推送通道与主题事件同款（MessageChannel port 优先、window 消息兜底）。
  useEffect(() => {
    return onPluginDataChanged(pluginId, (payload) => {
      if (!isReadyRef.current) return;
      const message = {
        v: T2_BRIDGE_PROTOCOL_VERSION,
        kind: 'evt',
        topic: 'host.dataChanged',
        payload,
      };
      const port = portRef.current;
      if (port) port.postMessage(message);
      else iframeRef.current?.contentWindow?.postMessage(message, '*');
    });
  }, [pluginId]);

  const triggerSessionRefreshRef = useRef<
    (rejectedSrc?: string | null, rejectedBridge?: string) => void
  >(() => {});
  const dispatchBridgeRpcRef = useRef<
    (reqData: unknown, origin: string, expectedSource: unknown) => Promise<unknown>
  >(async () => null);

  dispatchBridgeRpcRef.current = (reqData, origin, expectedSource) => {
    const allowedMethods = Array.from(new Set<string>(allowlistRef.current));
    const bridgeHeaders =
      canBridgeRpc && activeBridgeToken
        ? { 'X-Wharttest-T2-Bridge': activeBridgeToken }
        : undefined;
    const activeSessionToken =
      canBridgeRpc && handshakeOkRef.current && !revokedRef.current && sessionToken
        ? sessionToken
        : '';
    const activeAllowlist =
      canBridgeRpc && handshakeOkRef.current && !revokedRef.current ? allowedMethods : [];

    const requestWithBridgeAuth = async <T = unknown>(
      path: string,
      init: Omit<ApiRequestInit, 'authRedirect'>,
    ): Promise<T> => {
      try {
        return await api.request<T>(path, { ...init, authRedirect: false });
      } catch (err) {
        if (!(err instanceof ApiError) || err.code !== 'invalid_t2_bridge_token') {
          throw err;
        }
        // 并发 RPC 共用同一次会话续签（composition 或草稿详情续签），拿到新 bridgeToken 后重试一次；
        // 若刷新后令牌未变化或重试仍失败，切回可见重载态并重排帧。
        const refreshed = await runSessionRefresh();
        await new Promise((resolve) => window.setTimeout(resolve, 0));
        if (!mountedRef.current) throw err;

        const nextSrc = latestSrcRef.current;
        const freshBridge = latestBridgeTokenRef.current;
        if (
          refreshed &&
          typeof freshBridge === 'string' &&
          freshBridge.length > 0 &&
          freshBridge !== activeBridgeToken &&
          isLocalPluginAssetUrl(nextSrc)
        ) {
          try {
            const retried = await api.request<T>(path, {
              ...init,
              headers: {
                ...((init.headers as Record<string, string> | undefined) ?? {}),
                'X-Wharttest-T2-Bridge': freshBridge,
              },
              authRedirect: false,
            });
            if (
              mountedRef.current &&
              (frameStateRef.current.bridgeToken !== freshBridge || frameStateRef.current.src !== nextSrc)
            ) {
              isReadyRef.current = false;
              transitionFrame(nextSrc, freshBridge);
            }
            return retried;
          } catch (retryErr) {
            if (retryErr instanceof ApiError && retryErr.code === 'invalid_t2_bridge_token') {
              if (!pendingReloadRef.current) {
                triggerSessionRefreshRef.current(nextSrc, freshBridge);
              }
            }
            throw retryErr;
          }
        }
        if (!pendingReloadRef.current) {
          triggerSessionRefreshRef.current(activeSrc, activeBridgeToken);
        }
        throw err;
      }
    };

    // host.plugin.setup / retrySetup：宿主自己给一个受理上限，不让桥的 RPC 一直挂着（WHTEST-904）。
    // 服务端已把依赖探测挪出 setup-retry 的请求路径，正常不到一秒就回；到点还没回说明服务端确实
    // 没来得及受理，回一句带下一步的双语文案，比插件页面自己的「RPC timeout」有用。
    const requestPluginSetup = async <T = unknown>(
      path: string,
      init: Omit<ApiRequestInit, 'authRedirect'>,
      method: string,
    ): Promise<T> => {
      const deadline = createPluginSetupDeadline();
      try {
        return await requestWithBridgeAuth<T>(path, { ...init, signal: deadline.signal });
      } catch (err) {
        if (deadline.expired()) {
          throw new ApiError(
            pluginSetupRpcTimeoutMessage(method, languageRef.current),
            408,
            null,
            'plugin_setup_rpc_timeout',
          );
        }
        throw err;
      } finally {
        deadline.dispose();
      }
    };

    // 只属于这一次 RPC：host.download / host.files.* 与 host.plugin.call/listAvailable 的白名单错误码随应答回到插件。
    const downloadFailure: PluginDownloadFailure = {};
    const fileUploadFailure: PluginFileUploadFailure = {};
    const interopFailure: PluginInteropFailure = {};
    // 插件 AI 调用被用户停止时同样要把停止码（而不是 INTERNAL_ERROR）带回插件，供它收口生成任务。
    const aiFailure: PluginAiFailure = {};

    return validateAndHandleT2Message(
      {
        origin,
        source: expectedSource,
        data: reqData,
      },
      {
        pluginId,
        pluginOrigin: 'null',
        apiAllowlist: activeAllowlist,
        expectedSource,
        sessionToken: activeSessionToken,
        hostHandler: async (method, params) => {
          const bridgeRoot = (
            bridgeBasePath || `/api/v1/plugins/${encodeURIComponent(pluginId)}/bridge`
          ).replace(/\/+$/, '');
          if (method === 'host.context') {
            return buildHostContextSnapshot();
          }
          if (method === 'host.modal.mask') {
            // 宿主不补全局蒙版；open 只标记插件内浮层，expanded 才把 iframe 抬升到宿主视口全屏。
            const overlayOpen = Boolean(params.open);
            const reportedWidth = Number(params.width);
            const hasReportedWidth = Number.isFinite(reportedWidth) && reportedWidth > 0;
            const overlayWidth = overlayOpen && hasReportedWidth ? Math.round(reportedWidth) : 0;
            setHostOverlayOpen(overlayOpen);
            setHostOverlayWidth(overlayWidth);
            setHostFrameExpanded(overlayOpen && Boolean(params.expanded));
            return { ok: true };
          }
          if (method === 'plugin.store.get') {
            const ns = encodeURIComponent(String(params.namespace ?? 'default'));
            const key = encodeURIComponent(String(params.key ?? ''));
            return requestWithBridgeAuth(`${bridgeRoot}/store/item?namespace=${ns}&key=${key}`, {
              method: 'GET',
              headers: bridgeHeaders,
            });
          }
          if (method === 'plugin.store.list') {
            const ns = encodeURIComponent(String(params.namespace ?? 'default'));
            return requestWithBridgeAuth(`${bridgeRoot}/store/keys?namespace=${ns}`, {
              method: 'GET',
              headers: bridgeHeaders,
            });
          }
          if (method === 'plugin.store.put') {
            return requestWithBridgeAuth(`${bridgeRoot}/store/item`, {
              method: 'PUT',
              headers: bridgeHeaders,
              json: {
                namespace: String(params.namespace ?? 'default'),
                key: String(params.key ?? ''),
                value: params.value && typeof params.value === 'object' ? params.value : { value: params.value },
              },
            });
          }
          if (method === 'plugin.store.delete') {
            const ns = encodeURIComponent(String(params.namespace ?? 'default'));
            const key = encodeURIComponent(String(params.key ?? ''));
            return requestWithBridgeAuth(`${bridgeRoot}/store/item?namespace=${ns}&key=${key}`, {
              method: 'DELETE',
              headers: bridgeHeaders,
            });
          }
          if (method === 'host.notify') {
            return requestWithBridgeAuth(`${bridgeRoot}/notify`, {
              method: 'POST',
              headers: bridgeHeaders,
              json: {
                title: String(params.title ?? ''),
                body: String(params.body ?? params.message ?? ''),
                level: String(params.level ?? 'info'),
              },
            });
          }
          if (method === 'host.ai.cancel') {
            // 只停这个 iframe 自己发起的调用：控制器都登记在 aiCallsRef，别的插件/页面够不到。
            const rawIds = params.callIds;
            const explicitIds = Array.isArray(rawIds);
            const ids = explicitIds
              ? rawIds
                  .slice(0, PLUGIN_AI_CANCEL_ID_LIMIT)
                  .map((value) => normalizePluginAiCallId(value))
                  .filter(Boolean)
              : [];
            let cancelled = 0;
            const stopOne = (entry: {
              controller: AbortController;
              callState: { reason: '' | 'stopped' | 'cancelled' | 'disposed' | 'timeout' };
            }) => {
              entry.callState.reason = 'cancelled';
              entry.controller.abort();
              cancelled += 1;
            };
            if (explicitIds) {
              // 给了 callIds 就只停这些（非法 id 归一为空串后忽略），绝不能扩成「全部」。
              for (const id of ids) {
                const entry = aiCallsRef.current.get(id);
                if (entry) stopOne(entry);
              }
            } else {
              // 省略 callIds = 停掉本 iframe 的全部在途调用（插件取消整轮生成 / 本页超时兜底）
              for (const entry of aiCallsRef.current.values()) stopOne(entry);
            }
            return { ok: true, cancelled };
          }
          if (method === 'host.ai.complete') {
            const callId = normalizePluginAiCallId(params.callId);
            // 停止回调按「会话 × 流键」登记：callId 合法就用它，老插件没有就补一个本 iframe 内的唯一键。
            const streamKey = callId || `anon-${++aiCallSeqRef.current}`;
            const controller = new AbortController();
            const callState: {
              reason: '' | 'stopped' | 'cancelled' | 'disposed' | 'timeout';
            } = { reason: '' };
            if (callId) aiCallsRef.current.set(callId, { controller, callState });
            // 模型侧阻塞时不能永远占着一条 SSE：迟迟没有任何数据就主动断开，插件按可重试失败处理。
            let idleTimer: number | null = null;
            const resetIdleTimer = () => {
              if (idleTimer !== null) window.clearTimeout(idleTimer);
              idleTimer = window.setTimeout(() => {
                callState.reason = 'timeout';
                controller.abort();
              }, PLUGIN_AI_IDLE_TIMEOUT_MS);
            };
            const abortError = (): ApiError => {
              if (callState.reason === 'stopped') {
                aiFailure.code = 'plugin_ai_stopped';
                return new ApiError('已在 AI 对话中停止生成。', 499, null, 'plugin_ai_stopped');
              }
              if (callState.reason === 'cancelled') {
                aiFailure.code = 'plugin_ai_cancelled';
                return new ApiError('已取消生成。', 499, null, 'plugin_ai_cancelled');
              }
              if (callState.reason === 'timeout') {
                return new ApiError(
                  '模型调用超时（长时间没有响应）。',
                  504,
                  null,
                  'plugin_ai_timeout',
                );
              }
              return new ApiError('插件 AI 调用已中断。', 499, null, 'plugin_ai_aborted');
            };
            resetIdleTimer();
            try {
              const aiPayload = {
                prompt: String(params.prompt ?? ''),
                systemPrompt: typeof params.systemPrompt === 'string' ? params.systemPrompt : undefined,
                maxTokens: typeof params.maxTokens === 'number' ? params.maxTokens : undefined,
                sessionTitle: typeof params.sessionTitle === 'string' ? params.sessionTitle : undefined,
                sessionId: typeof params.sessionId === 'string' ? params.sessionId : undefined,
                userMessage: typeof params.userMessage === 'string' ? params.userMessage : undefined,
                recordToChat: typeof params.recordToChat === 'boolean' ? params.recordToChat : undefined,
                enablePluginReadTools:
                  typeof params.enablePluginReadTools === 'boolean'
                    ? params.enablePluginReadTools
                    : undefined,
                // 宿主只透传与夹取（1–12），不写策略；缺省交给服务端按 6/2 口径回落
                maxIters:
                  typeof params.maxIters === 'number' && Number.isFinite(params.maxIters)
                    ? Math.min(12, Math.max(1, Math.round(params.maxIters)))
                    : undefined,
                stream: true,
              };
              const url = `${bridgeRoot}/ai/complete`;
              const openStream = async (bridgeTok: string | undefined): Promise<Response> => {
                const hdrs = new Headers({
                  'Content-Type': 'application/json',
                  Accept: 'text/event-stream, application/json',
                });
                const authToken = getToken();
                if (authToken) hdrs.set('Authorization', `Bearer ${authToken}`);
                if (bridgeTok) hdrs.set('X-Wharttest-T2-Bridge', bridgeTok);
                return fetch(url, {
                  method: 'POST',
                  credentials: 'include',
                  headers: hdrs,
                  body: JSON.stringify(aiPayload),
                  signal: controller.signal,
                });
              };
              const parseErrorFromResponse = async (resp: Response): Promise<ApiError> => {
                const raw = await resp.text().catch(() => '');
                let code = `http_${resp.status}`;
                let message = raw || resp.statusText || 'Request failed';
                let parsedPayload: unknown = null;
                try {
                  const parsed = JSON.parse(raw) as {
                    code?: string;
                    message?: string;
                    detail?: { code?: string; message?: string } | string;
                  };
                  parsedPayload = parsed;
                  if (typeof parsed.code === 'string' && parsed.code) code = parsed.code;
                  if (typeof parsed.message === 'string' && parsed.message) message = parsed.message;
                  else if (parsed.detail && typeof parsed.detail === 'object') {
                    if (parsed.detail.code) code = parsed.detail.code;
                    if (parsed.detail.message) message = parsed.detail.message;
                  } else if (typeof parsed.detail === 'string' && parsed.detail) {
                    message = parsed.detail;
                  }
                } catch {
                  /* keep raw error text */
                }
                return new ApiError(message, resp.status, parsedPayload, code);
              };

              let resp: Response;
              try {
                resp = await openStream(activeBridgeToken || undefined);
              } catch (err) {
                if (callState.reason) throw abortError();
                throw err;
              }
              if (!resp.ok) {
                const firstErr = await parseErrorFromResponse(resp);
                if (firstErr.code !== 'invalid_t2_bridge_token') {
                  throw firstErr;
                }
                const refreshed = await runSessionRefresh();
                await new Promise((resolve) => window.setTimeout(resolve, 0));
                if (callState.reason) throw abortError();
                if (!mountedRef.current) throw firstErr;
                const nextSrc = latestSrcRef.current;
                const freshBridge = latestBridgeTokenRef.current;
                if (
                  refreshed &&
                  typeof freshBridge === 'string' &&
                  freshBridge.length > 0 &&
                  freshBridge !== activeBridgeToken &&
                  isLocalPluginAssetUrl(nextSrc)
                ) {
                  try {
                    resp = await openStream(freshBridge);
                  } catch (err) {
                    if (callState.reason) throw abortError();
                    throw err;
                  }
                  if (!resp.ok) {
                    const retryErr = await parseErrorFromResponse(resp);
                    if (retryErr.code === 'invalid_t2_bridge_token' && !pendingReloadRef.current) {
                      triggerSessionRefreshRef.current(nextSrc, freshBridge);
                    }
                    throw retryErr;
                  }
                  if (
                    mountedRef.current &&
                    (frameStateRef.current.bridgeToken !== freshBridge || frameStateRef.current.src !== nextSrc)
                  ) {
                    isReadyRef.current = false;
                    transitionFrame(nextSrc, freshBridge);
                  }
                } else {
                  if (!pendingReloadRef.current) {
                    triggerSessionRefreshRef.current(activeSrc, activeBridgeToken);
                  }
                  throw firstErr;
                }
              }

              const contentType = (resp.headers.get('content-type') || '').toLowerCase();
              if (!contentType.includes('text/event-stream') || !resp.body) {
                if (callState.reason) throw abortError();
                const result = (await resp.json()) as { chatSessionId?: string | null };
                if (result && typeof result.chatSessionId === 'string' && result.chatSessionId) {
                  chatStreamStore.notifySessionListChanged();
                }
                return result;
              }

              const reader = resp.body.getReader();
              const decoder = new TextDecoder();
              let buffer = '';
              let liveSessionId = '';
              let finalPayload: Record<string, unknown> | null = null;
              let streamError: ApiError | null = null;
              let settled = false;

              const handleSsePayload = (rawJson: string) => {
                let evt: Record<string, unknown>;
                try {
                  evt = JSON.parse(rawJson) as Record<string, unknown>;
                } catch {
                  return;
                }
                const evType = String(evt.type || '');
                if (callId && (evType === 'start' || evType === 'delta' || evType === 'tool_call')) {
                  // 流还活着就按 callId 告诉插件：插件的静默计时器靠它续期，不再按「总时长一到就判失败」；
                  // 非流式 JSON 应答不走这里，由插件的总兜底负责。payload 只带 callId，不带任何模型输出。
                  const now = Date.now();
                  const lastSentAt = aiProgressSentAtRef.current.get(callId);
                  if (
                    lastSentAt === undefined ||
                    now - lastSentAt >= PLUGIN_AI_PROGRESS_MIN_INTERVAL_MS
                  ) {
                    aiProgressSentAtRef.current.set(callId, now);
                    portRef.current?.postMessage({
                      v: T2_BRIDGE_PROTOCOL_VERSION,
                      kind: 'evt',
                      topic: 'plugin.ai.progress',
                      payload: { callId },
                    });
                  }
                }
                if (evType === 'start') {
                  const sid = typeof evt.chatSessionId === 'string' ? evt.chatSessionId : '';
                  if (sid) {
                    liveSessionId = sid;
                    chatStreamStore.beginExternalStream(
                      sid,
                      (evt.userMessage as ChatMessage | undefined) ?? null,
                      (evt.assistantMessage as ChatMessage | undefined) ?? null,
                      {
                        callId: streamKey,
                        onStop: () => {
                          // AI 对话里点「停止」：断开插件发起的 HTTP 流，服务端按普通对话停止收尾；
                          // 插件侧随后会收到 plugin_ai_stopped 并取消自己的生成任务。
                          callState.reason = 'stopped';
                          controller.abort();
                        },
                      },
                    );
                  }
                } else if (evType === 'delta') {
                  if (liveSessionId) {
                    chatStreamStore.appendExternalDelta(
                      liveSessionId,
                      typeof evt.content === 'string' ? evt.content : '',
                      typeof evt.thinking === 'string' ? evt.thinking : '',
                    );
                  }
                } else if (evType === 'tool_call' && evt.toolCall && typeof evt.toolCall === 'object') {
                  if (liveSessionId) {
                    chatStreamStore.upsertExternalToolCall(liveSessionId, evt.toolCall as ChatToolCall);
                  }
                } else if (evType === 'done') {
                  settled = true;
                  const sid =
                    (typeof evt.chatSessionId === 'string' && evt.chatSessionId) || liveSessionId;
                  if (sid) {
                    chatStreamStore.finishExternalStream(
                      sid,
                      (evt.session as ChatSessionDetail | undefined) ?? null,
                      null,
                      false,
                      streamKey,
                    );
                  }
                  finalPayload = {
                    ok: true,
                    pluginId: evt.pluginId,
                    model: evt.model,
                    text: evt.text,
                    usage: evt.usage,
                    toolCalls: evt.toolCalls,
                    chatSessionId: sid || null,
                  };
                } else if (evType === 'error') {
                  settled = true;
                  const errCode = typeof evt.code === 'string' ? evt.code : 'plugin_ai_failed';
                  const errMsg = typeof evt.message === 'string' ? evt.message : '大模型调用失败';
                  const sid =
                    (typeof evt.chatSessionId === 'string' && evt.chatSessionId) || liveSessionId;
                  if (sid) {
                    chatStreamStore.finishExternalStream(
                      sid,
                      (evt.session as ChatSessionDetail | undefined) ?? null,
                      errMsg,
                      false,
                      streamKey,
                    );
                  }
                  streamError = new ApiError(errMsg, 502, evt, errCode);
                }
              };

              const flushFrames = (finalFlush = false) => {
                buffer = buffer.replace(/\r\n/g, '\n');
                let sep = buffer.indexOf('\n\n');
                while (sep >= 0) {
                  const block = buffer.slice(0, sep);
                  buffer = buffer.slice(sep + 2);
                  const dataLines: string[] = [];
                  for (const line of block.split('\n')) {
                    if (line.startsWith('data:')) dataLines.push(line.slice(5).trimStart());
                  }
                  if (dataLines.length > 0) handleSsePayload(dataLines.join('\n'));
                  sep = buffer.indexOf('\n\n');
                }
                if (finalFlush && buffer.trim()) {
                  const dataLines: string[] = [];
                  for (const line of buffer.split('\n')) {
                    if (line.startsWith('data:')) dataLines.push(line.slice(5).trimStart());
                  }
                  buffer = '';
                  if (dataLines.length > 0) handleSsePayload(dataLines.join('\n'));
                }
              };

              try {
                while (true) {
                  const { done, value } = await reader.read();
                  resetIdleTimer();
                  if (done) {
                    buffer += decoder.decode();
                    flushFrames(true);
                    break;
                  }
                  buffer += decoder.decode(value, { stream: true });
                  flushFrames(false);
                }
              } catch (readErr) {
                if (callState.reason || controller.signal.aborted) {
                  throw abortError();
                }
                if (liveSessionId && !settled) {
                  chatStreamStore.finishExternalStream(
                    liveSessionId,
                    null,
                    readErr instanceof Error ? readErr.message : String(readErr),
                    false,
                    streamKey,
                  );
                }
                throw readErr;
              } finally {
                if (liveSessionId && !settled) {
                  // WHTEST-1239：看门狗超时不是用户停止，按错误态收尾；只有停止 / 取消才打「已停止」。
                  chatStreamStore.finishExternalStream(
                    liveSessionId,
                    null,
                    callState.reason === 'timeout' ? '模型调用超时（长时间没有响应）。' : null,
                    callState.reason === 'stopped' || callState.reason === 'cancelled',
                    streamKey,
                  );
                }
              }

              if (callState.reason) throw abortError();
              if (streamError) throw streamError;
              if (!finalPayload) {
                throw new ApiError('大模型流式响应异常中断。', 502, null, 'plugin_ai_stream_ended');
              }
              return finalPayload;
            } finally {
              if (idleTimer !== null) window.clearTimeout(idleTimer);
              if (callId) {
                aiCallsRef.current.delete(callId);
                aiProgressSentAtRef.current.delete(callId);
              }
            }
          }
          if (method === 'projects.list' || method === 'projects.count') {
            const action = method.split('.')[1];
            return requestWithBridgeAuth(`/api/services/projects/${action}`, {
              method: 'POST',
              headers: bridgeHeaders,
              json: { payload: params },
            });
          }
          if (method === 'plugin.invoke') {
            if (isDraftBridgeBasePath(bridgeRoot)) {
              throw new Error(buildDraftPreviewUnavailableError('plugin.invoke', languageRef.current));
            }
            const encodedPath = sanitizeSubpath(String(params.action || ''));
            const httpMethod = String(params.method || 'POST').toUpperCase();
            if (!ALLOWED_INVOKE_METHODS.has(httpMethod)) {
              throw new Error(`Unsupported HTTP method: ${httpMethod}`);
            }
            let targetUrl = `/api/v1/x/${encodeURIComponent(pluginId)}/${encodedPath}`;
            if (httpMethod === 'GET') {
              const rawQuery =
                (params.query && typeof params.query === 'object' ? params.query : params.payload) as
                  | Record<string, unknown>
                  | undefined;
              if (rawQuery && typeof rawQuery === 'object') {
                const qs = new URLSearchParams();
                for (const [k, v] of Object.entries(rawQuery)) {
                  if (v === undefined || v === null || v === '') continue;
                  if (typeof v === 'string' || typeof v === 'number' || typeof v === 'boolean') {
                    qs.set(k, String(v));
                  }
                }
                const encodedQs = qs.toString();
                if (encodedQs) targetUrl = `${targetUrl}?${encodedQs}`;
              }
            }
            return requestWithBridgeAuth(targetUrl, {
              method: httpMethod,
              headers: bridgeHeaders,
              json: httpMethod === 'GET' ? undefined : (params.payload ?? {}),
            });
          }
          if (method.startsWith('x.')) {
            if (isDraftBridgeBasePath(bridgeRoot)) {
              throw new Error(buildDraftPreviewUnavailableError(method, languageRef.current));
            }
            const encodedPath = sanitizeSubpath(method.slice(2).replace(/\./g, '/'));
            return requestWithBridgeAuth(
              `/api/v1/x/${encodeURIComponent(pluginId)}/${encodedPath}`,
              {
                method: 'POST',
                headers: bridgeHeaders,
                json: params,
              },
            );
          }
          if (method === 'host.audio.start') {
            return getAudioBridge().start(params);
          }
          if (method === 'host.audio.stop') {
            return getAudioBridge().stop();
          }
          if (method === 'host.audio.cancel') {
            return getAudioBridge().cancel();
          }
          if (method === 'host.plugin.setup') {
            if (isDraftBridgeBasePath(bridgeRoot)) {
              return { pluginId, state: 'idle', packages: [], missing: [] };
            }
            const status = await requestPluginSetup<PluginSetupStatus>(
              `/api/v1/plugins/${encodeURIComponent(pluginId)}/setup-status`,
              { method: 'GET', headers: bridgeHeaders },
              method,
            );
            // 结论 + 下一步由宿主按当前语言给出（reason / hint），服务端原句留在 *Detail。
            return localizePluginSetup(status, languageRef.current);
          }
          if (method === 'host.plugin.retrySetup') {
            if (isDraftBridgeBasePath(bridgeRoot)) {
              throw new Error(buildDraftPreviewUnavailableError(method, languageRef.current));
            }
            // 受理即返回（进行中 / 已有任务在跑），安装进度由页面轮询 host.plugin.setup。
            const result = await requestPluginSetup<{ setup?: PluginSetupStatus }>(
              `/api/v1/plugins/${encodeURIComponent(pluginId)}/setup-retry`,
              { method: 'POST', headers: bridgeHeaders },
              method,
            );
            return result && typeof result === 'object'
              ? { ...result, setup: localizePluginSetup(result.setup, languageRef.current) }
              : result;
          }
          if (method === 'host.plugin.listAvailable') {
            try {
              const targetUrl = buildPluginInteropAvailableUrl(bridgeRoot, params);
              return await requestWithBridgeAuth(targetUrl, {
                method: 'GET',
                headers: bridgeHeaders,
              });
            } catch (err) {
              if (err instanceof ApiError && isPluginInteropErrorCode(err.code)) {
                interopFailure.code = err.code;
              }
              throw err;
            }
          }
          if (method === 'host.plugin.call') {
            try {
              const body = buildPluginInteropCallBody(params);
              return await requestWithBridgeAuth(`${bridgeRoot}/call`, {
                method: 'POST',
                headers: bridgeHeaders,
                json: body,
              });
            } catch (err) {
              if (err instanceof PluginInteropClientError) {
                interopFailure.code = err.code;
              } else if (err instanceof ApiError && isPluginInteropErrorCode(err.code)) {
                interopFailure.code = err.code;
              }
              throw err;
            }
          }
          if (method === 'host.project.environments') {
            const layer = projectLayerRef.current;
            const resolvedPid =
              layer.project?.id ?? layer.projectId ?? compositionRef.current?.project?.id ?? '';
            if (!resolvedPid) {
              throw new Error('Project context is required');
            }
            return api.request(
              `/api/v1/projects/${encodeURIComponent(resolvedPid)}/environments/options`,
              { method: 'GET', authRedirect: false },
            );
          }
          if (method === 'host.project.changeset' || method === 'host.project.changeDoc') {
            if (isDraftBridgeBasePath(bridgeRoot)) {
              throw new Error(buildDraftPreviewUnavailableError(method, languageRef.current));
            }
            const layer = projectLayerRef.current;
            const resolvedPid =
              layer.project?.id ?? layer.projectId ?? compositionRef.current?.project?.id ?? '';
            if (!resolvedPid) {
              throw new Error('Project context is required');
            }
            const versionId =
              typeof params.versionId === 'string' ? params.versionId.trim() : '';
            if (!versionId) {
              throw new Error('versionId is required');
            }
            const encodedPid = encodeURIComponent(resolvedPid);
            const encodedVid = encodeURIComponent(versionId);
            if (method === 'host.project.changeset') {
              const qs = new URLSearchParams();
              // 单提交改动（提交影响分析）：带 commitSha + repoId 走「按单条提交取改动」接口，分页参数透传；
              // 不带 commitSha 的行为不变（版本变更集）。项目 id 由宿主强制取当前挂靠上下文，插件不能指定。
              const commitSha = typeof params.commitSha === 'string' ? params.commitSha.trim() : '';
              const repoId = typeof params.repoId === 'string' ? params.repoId.trim() : '';
              if (commitSha) {
                if (!repoId) {
                  throw new Error('repoId is required with commitSha');
                }
                const offset = Number(params.offset);
                if (params.offset !== undefined && Number.isFinite(offset) && offset >= 0) {
                  qs.set('offset', String(Math.floor(offset)));
                }
                const limit = Number(params.limit);
                if (params.limit !== undefined && Number.isFinite(limit) && limit >= 1) {
                  qs.set('limit', String(Math.floor(limit)));
                }
                if (params.refresh === true) qs.set('refresh', 'true');
                const suffix = qs.toString() ? `?${qs.toString()}` : '';
                return api.request(
                  `/api/v1/projects/${encodedPid}/repos/${encodeURIComponent(repoId)}/commits/${encodeURIComponent(commitSha)}/changes${suffix}`,
                  { method: 'GET', authRedirect: false },
                );
              }
              const base = typeof params.base === 'string' ? params.base.trim() : '';
              if (base) qs.set('base', base);
              if (params.refresh === true) qs.set('refresh', 'true');
              const suffix = qs.toString() ? `?${qs.toString()}` : '';
              return api.request(
                `/api/v1/projects/${encodedPid}/versions/${encodedVid}/changeset${suffix}`,
                { method: 'GET', authRedirect: false },
              );
            }
            const base = typeof params.base === 'string' ? params.base.trim() : '';
            if (!base) {
              throw new Error('base versionId is required');
            }
            const lang = params.lang === 'en' ? 'en' : 'zh';
            if (params.generate === true) {
              return api.request(
                `/api/v1/projects/${encodedPid}/versions/${encodedVid}/changeset/doc`,
                {
                  method: 'POST',
                  authRedirect: false,
                  json: {
                    base,
                    lang,
                    regenerate: Boolean(params.regenerate),
                  },
                },
              );
            }
            const qs = new URLSearchParams({ base, lang });
            return api.request(
              `/api/v1/projects/${encodedPid}/versions/${encodedVid}/changeset/doc?${qs.toString()}`,
              { method: 'GET', authRedirect: false },
            );
          }
          if (method === 'host.navigate') {
            // 只做宿主页面内的路由跳转，不发任何请求；目标必须是当前项目 composition 已下发的插件页，
            // 插件不能凭这个接口跳到任意站内路由。参数经 host.context 的 navigation 交给目标页。
            if (isDraftBridgeBasePath(bridgeRoot)) {
              throw new Error(buildDraftPreviewUnavailableError(method, languageRef.current));
            }
            const layer = projectLayerRef.current;
            const pid =
              layer.project?.id ?? layer.projectId ?? compositionRef.current?.project?.id ?? '';
            if (!pid) {
              throw new Error('Project context is required');
            }
            const target = buildPluginNavTarget(
              buildProjectPluginNavEntries(compositionRef.current, pid),
              params.pluginId,
              params.query,
            );
            if (!target) {
              throw new Error('Plugin page is not available');
            }
            // 先让应答回到插件：切页面会卸载当前页面的 iframe（在途应答就丢了）。
            window.setTimeout(() => navigate(target.href, params.replace === true), 0);
            return { ok: true, href: target.href };
          }
          if (method === 'host.openChat') {
            // 插件把一条预填指令转交宿主对话执行（t-915，prompt 参数化通用能力）。
            // fail-closed 三道闸：manifest apiAllowlist（SDK 校验 + 服务端桥路由复核）、
            // 服务端桥路由校验通过并留痕（oplog）、prompt 清洗限长。然后入待发队列并优先交给
            // 右侧快捷对话抽屉承接（不整页跳转）；抽屉不可用时回退跳 /app/chat?chatHandoff=<id>，
            // ChatPage 一次性取出自动发送。prompt 不进 URL。
            if (isDraftBridgeBasePath(bridgeRoot)) {
              throw new Error(buildDraftPreviewUnavailableError(method, languageRef.current));
            }
            const prepared = preparePluginChatHandoff(params, pluginId);
            if (!prepared) {
              throw new Error('A non-empty prompt is required for host.openChat');
            }
            // 服务端是 allowlist / 令牌 / 留痕的权威闸门：拒绝则整个调用失败，不跳转。
            const reply = await requestWithBridgeAuth(`${bridgeRoot}/chat-handoff`, {
              method: 'POST',
              headers: bridgeHeaders,
              json: {
                prompt: prepared.prompt,
                autoSend: prepared.autoSend,
                ...(prepared.title ? { title: prepared.title } : {}),
                ...(prepared.tools ? { tools: prepared.tools } : {}),
              },
            });
            const staged = stagePluginChatHandoff({
              // 插件页自生成的转交引用（可选）：占位行登记时已把它写进 progress.handoffId，
              // 会话 handoffRef 与占位行从出生起就是同一条链接，回合结束的收口不再依赖
              // openChat 之后的回写；没传时宿主照旧自行生成（旧插件兼容）。
              ...(prepared.ref ? { id: prepared.ref } : {}),
              pluginId,
              prompt: prepared.prompt,
              autoSend: prepared.autoSend,
              ...(prepared.nodeId ? { nodeId: prepared.nodeId } : {}),
              ...(prepared.title ? { title: prepared.title } : {}),
              ...(prepared.tools ? { tools: prepared.tools } : {}),
            });
            // 同步派发可取消的 handoff 事件：useQuickChatEntry 在抽屉可用时取出队列并打开抽屉
            // （preventDefault = 已承接）；没人认领（未启用 / 无 ai.chat 权限 / 配置未就绪 /
            // 正在完整对话页）时保持旧跳页回退，队列原样留给 ChatPage 按 id 消费。
            const claimedByQuickChat = dispatchPluginChatHandoffEvent(staged.id);
            if (!claimedByQuickChat) {
              window.setTimeout(() => navigate(`/app/chat?chatHandoff=${staged.id}`), 0);
            }
            return {
              ok: true,
              handoffId: staged.id,
              autoSend: staged.autoSend,
              serverAck: reply && typeof reply === 'object' ? reply : null,
            };
          }
          if (method === 'host.openChatSession') {
            // 插件回宿主聚焦会话。两种入参：
            // ① handoffId（t-990）：handoffId → sessionId 映射在两条消费路径建会话成功处补记，
            //    localStorage 有界 20 条 + 24h TTL；
            // ② sessionId 直传：会话 id 已知的场景（如测试用例智能体执行的「查看 AI 对话」，
    //    执行记录里带 chatSessionId），跳过映射直接聚焦。可见性由对话页自己判定
            //    （非本人 / 已删会话按不存在处理），这里不做归属校验。
            // 纯宿主页面处理，不发任何 HTTP 请求（与 host.download / host.navigate 同类）。
            if (isDraftBridgeBasePath(bridgeRoot)) {
              throw new Error(buildDraftPreviewUnavailableError(method, languageRef.current));
            }
            const handoffId = typeof params.handoffId === 'string' ? params.handoffId.trim() : '';
            const directSessionId =
              typeof params.sessionId === 'string' ? params.sessionId.trim() : '';
            if (!handoffId && !directSessionId) {
              throw new Error('handoffId or sessionId is required for host.openChatSession');
            }
            let mappedSessionId = directSessionId;
            if (!mappedSessionId) {
              mappedSessionId = resolvePluginChatHandoffSession(handoffId) ?? '';
            }
            if (!mappedSessionId) {
              // 映射过期（24h）/ 会话已删 / 未知 handoffId：可读错误，插件端降级 toast，不做兜底跳页。
              throw new Error(
                'The chat session for this handoff is no longer available (unknown or expired handoffId)',
              );
            }
            // 与 host.openChat 同一套抽屉可用判定：同步派发可取消的聚焦事件，useQuickChatEntry 在
            // 抽屉可用时认领（preventDefault）并聚焦该会话；没人认领时回退跳完整对话页深链。
            const claimedByQuickChat = dispatchQuickChatFocusSessionEvent(mappedSessionId);
            if (!claimedByQuickChat) {
              // drawerOnly（生成任务把过程交给对话面板）：抽屉不可用时不把人从插件页带走，交回
              // drawer:false，插件页自己留在原地（弹窗继续当进度监视）。
              if (params.drawerOnly === true) {
                return { ok: false, sessionId: mappedSessionId, drawer: false };
              }
              window.setTimeout(
                () => navigate(`/app/chat?session=${encodeURIComponent(mappedSessionId)}`),
                0,
              );
            }
            return { ok: true, sessionId: mappedSessionId, drawer: claimedByQuickChat };
          }
          if (method === 'host.download') {
            // 完全在宿主页面里处理，不走服务端。先占限频名额再校验：这次调用合不合法都算一次。
            downloadLimiterRef.current ??= new PluginDownloadRateLimiter();
            try {
              downloadLimiterRef.current.acquire();
              const prepared = preparePluginDownload(params);
              return { ok: true, filename: prepared.filename, bytes: savePluginFile(prepared) };
            } catch (err) {
              if (err instanceof PluginDownloadError) downloadFailure.code = err.code;
              throw err;
            }
          }
          if (method === 'host.files.upload') {
            if (isDraftBridgeBasePath(bridgeRoot)) {
              throw new Error(buildDraftPreviewUnavailableError(method, languageRef.current));
            }
            let prepared;
            try {
              prepared = preparePluginFileUpload(params);
            } catch (err) {
              if (err instanceof PluginFileUploadError) fileUploadFailure.code = err.code;
              throw err;
            }
            try {
              return await requestWithBridgeAuth(`${bridgeRoot}/files/upload`, {
                method: 'POST',
                headers: bridgeHeaders,
                json: prepared,
              });
            } catch (err) {
              if (err instanceof ApiError && typeof err.code === 'string' && err.code) {
                fileUploadFailure.code = err.code;
              }
              throw err;
            }
          }
          if (method === 'host.files.delete') {
            if (isDraftBridgeBasePath(bridgeRoot)) {
              throw new Error(buildDraftPreviewUnavailableError(method, languageRef.current));
            }
            const fileId = typeof params.fileId === 'string' ? params.fileId.trim() : '';
            if (!fileId) {
              throw new Error('fileId is required');
            }
            try {
              return await requestWithBridgeAuth(`${bridgeRoot}/files/delete`, {
                method: 'POST',
                headers: bridgeHeaders,
                json: { fileId },
              });
            } catch (err) {
              if (err instanceof ApiError && typeof err.code === 'string' && err.code) {
                fileUploadFailure.code = err.code;
              }
              throw err;
            }
          }
          throw new Error(`Unsupported host RPC method: ${method}`);
        },
      },
    ).then((reply) =>
      restorePluginAiErrorCode(
        restorePluginInteropErrorCode(
          restorePluginDownloadErrorCode(
            restorePluginFileUploadErrorCode(reply, fileUploadFailure),
            downloadFailure,
          ),
          interopFailure,
        ),
        aiFailure,
      ),
    );
  };

  const completeBridgeInit = useCallback(
    (targetWindow: Window) => {
      if (revokedRef.current || loadCountRef.current !== 1) return;
      const currentMode = modeRef.current;
      const themePayload = {
        v: T2_BRIDGE_PROTOCOL_VERSION,
        kind: 'theme',
        tokens: buildPluginThemeTokens(currentMode),
        dark: currentMode === 'dark',
      };
      if (!canBridgeRpc) {
        isReadyRef.current = true;
        setFrameReady(true);
        recoveryAttemptsRef.current = 0;
        clearWatchdog();
        setRecoveryState('idle');
        targetWindow.postMessage(themePayload, '*');
        return;
      }
      if (portIssuedRef.current || !sessionToken) return;
      const channel = new MessageChannel();
      portRef.current = channel.port1;
      portIssuedRef.current = true;
      handshakeOkRef.current = true;
      channel.port1.onmessage = (portEvent: MessageEvent) => {
        if (revokedRef.current || iframeRef.current?.contentWindow !== targetWindow) return;
        const portData = portEvent.data as Record<string, unknown> | null;
        if (!portData || portData.v !== T2_BRIDGE_PROTOCOL_VERSION) return;
        if (portData.kind === 'resize') {
          // 固定画布：高度由宿主定，插件报的尺寸不采纳（也不为它重渲染）。
          if (!fillHeightRef.current) {
            const nextHeight = clampHeight(portData.height, minHeight);
            if (nextHeight !== null) setFrameHeight(nextHeight);
          }
          return;
        }
        if (portData.kind !== 'req') return;
        void dispatchBridgeRpcRef.current(portData, 'null', targetWindow).then((reply) => {
          if (reply && portRef.current === channel.port1) {
            channel.port1.postMessage(reply);
          }
        });
      };
      channel.port1.start();
      isReadyRef.current = true;
      setFrameReady(true);
      recoveryAttemptsRef.current = 0;
      clearWatchdog();
      setRecoveryState('idle');
      targetWindow.postMessage(
        {
          v: T2_BRIDGE_PROTOCOL_VERSION,
          kind: 'bridge.init',
          token: sessionToken,
          capabilities: [...T2_BRIDGE_CAPABILITIES],
        },
        '*',
        [channel.port2],
      );
      channel.port1.postMessage(themePayload);
    },
    [canBridgeRpc, clearWatchdog, minHeight, sessionToken],
  );

  // 桥消息监听必须在布局阶段挂上（连刷后一直「加载中」的根因修复）：插件 bridge.js 在脚本求值
  // 末尾立刻 postMessage(ready)，而新插入 iframe 的内容解析运行在子任务里——passive effect 可能
  // 晚于它执行，首拍 ready 会被丢掉且桥不会重发，插件所有 RPC 从此挂在握手 promise 上，页面永远
  // 停在加载中。useLayoutEffect 与 DOM 插入同一任务，保证监听先于任何插件脚本执行。
  useLayoutEffect(() => {
    const handleWindowMessage = (event: MessageEvent) => {
      const targetWindow = iframeRef.current?.contentWindow;
      if (!targetWindow || event.source !== targetWindow) return;
      if (event.origin !== 'null') return;

      const data = event.data as Record<string, unknown> | null;
      if (!data) return;

      if (data.v === 1 && data.kind === 'req' && typeof data.id === 'string') {
        targetWindow.postMessage(
          {
            v: 1,
            kind: 'res',
            id: data.id,
            ok: false,
            error: {
              code: 'PROTOCOL_VERSION_MISMATCH',
              message:
                'T2 bridge v1 is unsupported in sandboxed iframes; upgrade to protocol v2 (@wharttest/ui-plugin-sdk ^2.0)',
            },
          },
          '*',
        );
        return;
      }

      if (data.v !== T2_BRIDGE_PROTOCOL_VERSION) return;

      if (data.kind === 'resize') {
        // 固定画布：高度由宿主定，插件报的尺寸不采纳。
        if (revokedRef.current || fillHeightRef.current) return;
        const nextHeight = clampHeight(data.height, minHeight);
        if (nextHeight !== null) setFrameHeight(nextHeight);
        return;
      }

      if (data.kind === 'ready') {
        if (revokedRef.current || loadCountRef.current > 1) return;
        if (loadCountRef.current === 0) {
          // Wait for initial iframe load before issuing MessagePort so pre-load navigation cannot capture it.
          pendingReadyRef.current = targetWindow;
          return;
        }
        completeBridgeInit(targetWindow);
        return;
      }

      if (data.kind !== 'req' || typeof data.id !== 'string') return;
      targetWindow.postMessage(
        {
          v: T2_BRIDGE_PROTOCOL_VERSION,
          kind: 'res',
          id: data.id,
          ok: false,
          error: {
            code: canBridgeRpc ? 'SESSION_MISMATCH' : 'SESSION_REQUIRED',
            message: canBridgeRpc
              ? 'T2 RPC requests must use the initialized MessageChannel port'
              : 'Sandboxed T2 bridge RPC is disabled for external entries',
          },
        },
        '*',
      );
    };

    window.addEventListener('message', handleWindowMessage);
    return () => window.removeEventListener('message', handleWindowMessage);
  }, [activeSrc, canBridgeRpc, sessionToken, allowlistKey, minHeight, clearWatchdog, completeBridgeInit]);

  const triggerSessionRefresh = useCallback(
    (rejectedSrc?: string | null, rejectedBridge?: string) => {
      pendingReloadRef.current = true;
      setRecoveryState('refreshing');
      void runSessionRefresh().then((ok) => {
        window.setTimeout(() => {
          if (!mountedRef.current || !pendingReloadRef.current) return;
          pendingReloadRef.current = false;
          if (!ok) {
            setRecoveryState('expired');
            return;
          }
          const nextSrc = latestSrcRef.current;
          const nextBridge = latestBridgeTokenRef.current;
          const sameRejectedToken =
            rejectedSrc !== undefined &&
            nextSrc === rejectedSrc &&
            nextBridge === rejectedBridge;
          if (isTokenNearExpiry(nextSrc, ASSET_TOKEN_REFRESH_MARGIN_MS) || sameRejectedToken) {
            setRecoveryState('expired');
            return;
          }
          transitionFrame(nextSrc, nextBridge);
          setRecoveryState('idle');
        }, 0);
      });
    },
    [runSessionRefresh, transitionFrame],
  );
  triggerSessionRefreshRef.current = triggerSessionRefresh;

  const handleFrameLoad = useCallback(() => {
    loadCountRef.current += 1;
    if (loadCountRef.current > 1) {
      // Subsequent load inside the same sandboxed iframe indicates internal navigation:
      // revoke bridge RPC access immediately and surface visible recovery controls.
      closeBridgePort();
      pendingReadyRef.current = null;
      handshakeOkRef.current = false;
      revokedRef.current = true;
      isReadyRef.current = false;
      clearWatchdog();
      // 内部导航即旧文档已死：同步清掉它请求的全屏抬升，避免残留。
      setHostFrameExpanded(false);
      setHostOverlayOpen(false);
      setHostOverlayWidth(0);
      setRecoveryState('revoked');
      return;
    }
    const targetWindow = iframeRef.current?.contentWindow ?? null;
    if (targetWindow && pendingReadyRef.current === targetWindow) {
      pendingReadyRef.current = null;
      completeBridgeInit(targetWindow);
      return;
    }
    if (isReadyRef.current || !activeSrc) return;
    if (parseSignedAssetExpiryMs(activeSrc) === null) return;
    if (recoveryAttemptsRef.current >= 1) return;

    if (isTokenNearExpiry(activeSrc)) {
      recoveryAttemptsRef.current += 1;
      transitionFrame(null);
      triggerSessionRefresh();
      return;
    }

    clearWatchdog();
    watchdogTimerRef.current = window.setTimeout(() => {
      if (!isReadyRef.current && recoveryAttemptsRef.current < 1) {
        recoveryAttemptsRef.current += 1;
        void runSessionRefresh();
      }
    }, 2500);
  }, [activeSrc, runSessionRefresh, clearWatchdog, closeBridgePort, completeBridgeInit, transitionFrame, triggerSessionRefresh]);

  const handleManualReload = useCallback(() => {
    recoveryAttemptsRef.current = 0;
    isReadyRef.current = false;
    clearWatchdog();
    triggerSessionRefresh();
  }, [clearWatchdog, triggerSessionRefresh]);

  if (!iframeSrc || recoveryState !== 'idle') {
    const isEn = language === 'en';
    const message =
      recoveryState === 'revoked'
        ? isEn
          ? 'Plugin frame navigated; bridge session revoked.'
          : '插件页面发生内部跳转，桥接会话已吊销。'
        : recoveryState === 'expired'
          ? isEn
            ? 'Plugin asset session expired.'
            : '插件页面访问令牌已过期。'
          : isEn
            ? 'Refreshing plugin session…'
            : '正在刷新插件访问令牌…';
    const actionLabel = isEn ? 'Reload' : '重新加载';
    return (
      <div
        className={fillHeight ? undefined : 'panel'}
        style={{
          ...(fillHeight
            ? { width: '100%', height: '100%', flex: '1 1 auto', minHeight: 0 }
            : { minHeight }),
          display: 'flex',
          flexDirection: 'column',
          alignItems: 'center',
          justifyContent: 'center',
          gap: 12,
          padding: '24px 16px',
          color: 'var(--text-2)',
          fontSize: 'var(--fs-sm)',
        }}
      >
        <span>{message}</span>
        {recoveryState === 'expired' || recoveryState === 'revoked' ? (
          <Button htmlType="button" className="btn btn-sm btn-primary" onClick={handleManualReload} type="primary" size="small">
            {actionLabel}
          </Button>
        ) : null}
      </div>
    );
  }

  return (
    <>
      <div
        className={[
          fillHeight ? 'plugin-frame-shell plugin-frame-shell--fill' : 'plugin-frame-shell',
          hostFrameExpanded ? 'plugin-frame-shell--host-fullscreen' : '',
        ]
          .filter(Boolean)
          .join(' ')
        }
        data-plugin-overlay-open={hostOverlayOpen ? 'true' : undefined}
        data-plugin-overlay-width={hostOverlayWidth > 0 ? String(hostOverlayWidth) : undefined}
        style={
          hostFrameExpanded
            ? { width: '100%', height: '100dvh', minHeight: 0 }
            : fillHeight
            ? { width: '100%', height: '100%', flex: '1 1 auto', minHeight: 0 }
            : { height: frameHeight, minHeight }
        }
      >
        <iframe
          key={frameState.epoch}
          ref={iframeRef}
          title={title}
          src={iframeSrc}
          onLoad={handleFrameLoad}
          sandbox={getT2IframeSandboxAttr()}
          className={undefined}
          style={
            fillHeight
              ? {
                  width: '100%',
                  height: '100%',
                  minHeight: 0,
                  border: 0,
                  display: 'block',
                  background: 'transparent',
                }
              : {
                  width: '100%',
                  height: '100%',
                  minHeight,
                  border: 0,
                  display: 'block',
                  background: 'transparent',
                }
          }
        />
        {!frameReady ? (
          <PageLoading
            className="plugin-frame-loading"
            label={PLUGIN_FRAME_LOADING[language]}
          />
        ) : null}
      </div>
    </>
  );
}
