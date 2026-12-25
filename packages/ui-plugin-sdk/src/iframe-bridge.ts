/**
 * T2 Sandboxed Iframe postMessage RPC Bridge v2 (PLUGIN-ARCHITECTURE §5.7).
 * Enforces:
 *   1. Exact origin match (event.origin === pluginOrigin, no wildcards/endsWith)
 *   2. Exact source window match (event.source === expectedContentWindow)
 *   3. Capability allowlist (only methods in apiAllowlist are allowed)
 *   4. Zero credential sharing (sandbox="allow-scripts" without allow-same-origin)
 *   5. Out-of-band MessageChannel handshake (`bridge.init` v2) with per-frame sessionToken
 */

export const T2_BRIDGE_PROTOCOL_VERSION = 2 as const;
export const T2_BRIDGE_CAPABILITIES = ['message-channel', 'session-token'] as const;
export const T2_BRIDGE_HASH_PARAM = '__wharttest_bridge';

export interface T2RequestMessage {
  v: 1 | 2;
  kind: 'req';
  id: string;
  method: string;
  params?: Record<string, unknown>;
  token?: string;
}

export interface T2ResponseMessage {
  v: 1 | 2;
  kind: 'res';
  id: string;
  ok: boolean;
  result?: unknown;
  error?: { code: string; message: string };
}

export interface T2EventMessage {
  v: 1 | 2;
  kind: 'evt';
  topic: string;
  payload: unknown;
}

export interface T2ThemeMessage {
  v: 1 | 2;
  kind: 'theme';
  tokens: Record<string, string>;
  dark: boolean;
}

export interface T2BridgeInitMessage {
  v: 2;
  kind: 'bridge.init';
  token: string;
  capabilities?: readonly string[];
}

export type T2Message =
  | T2RequestMessage
  | T2ResponseMessage
  | T2EventMessage
  | T2ThemeMessage
  | T2BridgeInitMessage
  | { v: 1 | 2; kind: 'ready'; token?: string }
  | { v: 1 | 2; kind: 'resize'; height: number };

export interface T2BridgeOptions {
  pluginId: string;
  pluginOrigin: string;
  apiAllowlist: string[];
  expectedSource: unknown;
  sessionToken?: string;
  /** Explicitly opt in to legacy v1 wire messages under sandboxed/session mode. Default false. */
  allowLegacyV1?: boolean;
  hostHandler: (method: string, params: Record<string, unknown>) => Promise<unknown>;
}

const READ_ACTIONS = new Set([
  'list',
  'get',
  'count',
  'read',
  'query',
  'search',
  'summary',
  'stats',
  'status',
  'health',
  'context',
  'detail',
  'describe',
  'info',
  'export',
]);

/**
 * Check whether an incoming T2 iframe RPC method is permitted by `apiAllowlist`.
 *
 * Supports both:
 *   1. Exact method names (e.g. `host.context`, `projects.list`, `x.echo`)
 *   2. Documented capability scopes (`<domain>:read` / `<domain>:write`, PLUGIN-ARCHITECTURE §4.2 & 附录 C)
 *
 * Wildcards (`*`) are never accepted.
 */
export function isT2MethodAllowed(
  method: string,
  apiAllowlist: readonly string[],
  params?: Record<string, unknown>,
): boolean {
  if (!method || method.includes('*')) return false;
  if (apiAllowlist.includes(method)) return true;

  const dotIdx = method.indexOf('.');
  if (dotIdx <= 0 || dotIdx === method.length - 1) return false;

  const domain = method.slice(0, dotIdx);
  const action = method.slice(dotIdx + 1);
  const leafAction = action.includes('.') ? action.slice(action.lastIndexOf('.') + 1) : action;
  let requiredScope: 'read' | 'write' = 'write';

  if (method === 'plugin.invoke') {
    const httpMethod = String(params?.method ?? 'POST').toUpperCase();
    requiredScope = httpMethod === 'GET' || httpMethod === 'HEAD' ? 'read' : 'write';
  } else if (method.startsWith('plugin.store.')) {
    requiredScope = leafAction === 'get' || leafAction === 'list' ? 'read' : 'write';
    if (apiAllowlist.includes(`store:${requiredScope}`)) return true;
    if (apiAllowlist.includes(`data:store:${requiredScope}`)) return true;
  } else if (method === 'host.ai.complete' || method === 'host.ai.cancel') {
    requiredScope = 'write';
    if (apiAllowlist.includes('ai:write') || apiAllowlist.includes('host:ai')) return true;
  } else if (
    method === 'host.audio.start' ||
    method === 'host.audio.stop' ||
    method === 'host.audio.cancel'
  ) {
    // Microphone access is fail-closed: host:read must never authorize audio capture.
    return apiAllowlist.includes('audio:read') || apiAllowlist.includes('host:audio');
  } else if (method === 'host.plugin.setup' || method === 'host.plugin.retrySetup') {
    // Auto-provisioning controls are exact-match only; host:read/write must not implicitly grant them.
    return false;
  } else if (method === 'host.download') {
    // File export is exact-match only (fail-closed): the host page writes plugin-supplied bytes to the
    // user's disk on the plugin's behalf, so it must be an explicit opt-in. `download` is not a read action,
    // so without this branch the generic scope check below would let `host:write` imply it.
    return false;
  } else if (method === 'host.files.upload' || method === 'host.files.delete') {
    // Base file-service access is exact-match only (fail-closed): uploading / deleting project files
    // through the host bridge must be declared explicitly; host:read / host:write imply neither.
    return false;
  } else if (method === 'host.plugin.call' || method === 'host.plugin.listAvailable') {
    // Cross-plugin interop methods are exact-match only (fail-closed): host:read/write and plugin:read/write
    // must never implicitly grant cross-plugin invocation or availability probing.
    return false;
  } else if (method === 'host.openChat' || method === 'host.openChatSession') {
    // Chat handoff and session focus are exact-match only (fail-closed, WHTEST-1363 / t-990):
    // host:read / host:write and any other scope must never implicitly grant them — the host page
    // navigates the user to /app/chat or focuses a session on the plugin's behalf, so they are
    // explicit opt-ins per docs/FRONTEND-PLUGIN-CONTRACT.md.
    return false;
  } else if (method === 'host.navigate') {
    // Plugin page deep links are exact-match only (fail-closed, docs/FRONTEND-PLUGIN-CONTRACT.md §5):
    // the host rewrites the app route and re-publishes host.context on the plugin's behalf, and no
    // scope (host:read / host:write / plugin:read / plugin:write) implicitly grants it.
    return false;
  } else if (
    method === 'host.project.changeset' ||
    method === 'host.project.changeDoc' ||
    method === 'host.project.environments'
  ) {
    // Project version changeset / change-doc and environment options are exact-match only (fail-closed):
    // host:read/write and project:read must never implicitly grant them. `host.project.changeset`
    // dispatches on the host page: without `commitSha` it proxies the version changeset, with
    // `commitSha` (+ `repoId`, pagination) it proxies the per-commit changes endpoint — the allowlist
    // entry itself never changes.
    return false;
  } else if (domain === 'x') {
    // Host dispatches `x.*` RPCs via HTTP POST.
    requiredScope = 'write';
  } else if (READ_ACTIONS.has(action) || READ_ACTIONS.has(leafAction)) {
    requiredScope = 'read';
  }

  return apiAllowlist.includes(`${domain}:${requiredScope}`);
}

export function stripT2BridgeTokenFromHash(hash: string): string {
  if (!hash) return '';
  const raw = hash.startsWith('#') ? hash.slice(1) : hash;
  if (!raw) return '';
  const kept = raw
    .split('&')
    .filter(
      (seg) =>
        seg.length > 0 &&
        seg !== T2_BRIDGE_HASH_PARAM &&
        !seg.startsWith(`${T2_BRIDGE_HASH_PARAM}=`),
    );
  return kept.join('&');
}

export function appendT2BridgeTokenToUrl(url: string, token: string): string {
  const hashIdx = url.indexOf('#');
  const base = hashIdx >= 0 ? url.slice(0, hashIdx) : url;
  const rawHash = hashIdx >= 0 ? url.slice(hashIdx + 1) : '';
  const existingHash = stripT2BridgeTokenFromHash(rawHash);
  return `${base}#${existingHash ? `${existingHash}&` : ''}${T2_BRIDGE_HASH_PARAM}=${encodeURIComponent(token)}`;
}

export function readT2BridgeTokenFromHash(hash: string): string | null {
  if (!hash) return null;
  const raw = hash.startsWith('#') ? hash.slice(1) : hash;
  if (!raw) return null;
  const prefix = `${T2_BRIDGE_HASH_PARAM}=`;
  for (const seg of raw.split('&')) {
    if (!seg.startsWith(prefix)) continue;
    const encoded = seg.slice(prefix.length);
    if (!encoded) return null;
    try {
      const decoded = decodeURIComponent(encoded);
      return decoded.length > 0 ? decoded : null;
    } catch {
      return null;
    }
  }
  return null;
}

export interface T2LocationLike {
  location?: { hash?: string; pathname?: string; search?: string };
  history?: { replaceState?: (data: unknown, unused: string, url?: string | null) => void };
}

/**
 * Compatibility helper retained for explicit hash-token callers. Sandboxed opaque-origin
 * iframes cannot call `history.replaceState` on `"null"` origins and instead receive the
 * per-frame token out of band via the `bridge.init` MessageChannel handshake.
 */
export function consumeT2BridgeTokenFromLocation(win?: T2LocationLike): string | null {
  const targetWin: T2LocationLike | undefined =
    win ?? (typeof window !== 'undefined' ? (window as unknown as T2LocationLike) : undefined);
  const hash = targetWin?.location?.hash ?? '';
  const token = readT2BridgeTokenFromHash(hash);
  if (!token) return null;
  const remaining = stripT2BridgeTokenFromHash(hash);
  const basePath = `${targetWin?.location?.pathname ?? ''}${targetWin?.location?.search ?? ''}`;
  const nextUrl = remaining ? `${basePath}#${remaining}` : basePath;
  try {
    targetWin?.history?.replaceState?.(null, '', nextUrl || '#');
  } catch {
    /* ignore in sandboxed/opaque contexts that disallow replaceState */
  }
  return token;
}

export interface T2PortLike {
  postMessage: (message: unknown) => void;
  onmessage?: ((event: MessageEvent) => void) | null;
  start?: () => void;
  close?: () => void;
}

export interface T2BridgeClient {
  readonly token: string | null;
  ready(): void;
  resize(height: number): void;
  request<T = unknown>(method: string, params?: Record<string, unknown>): Promise<T>;
  dispose(): void;
}

export function createT2BridgeClient(options?: {
  target?: { postMessage: (message: unknown, targetOrigin: string) => void };
  hostOrigin?: string;
  token?: string | null;
  requestTimeoutMs?: number;
  onTheme?: (msg: T2ThemeMessage) => void;
  onEvent?: (msg: T2EventMessage) => void;
  eventSource?: {
    addEventListener?: (type: string, listener: (event: MessageEvent) => void) => void;
    removeEventListener?: (type: string, listener: (event: MessageEvent) => void) => void;
  };
}): T2BridgeClient {
  const target = options?.target ?? (typeof window !== 'undefined' ? window.parent : undefined);
  const hostOrigin = options?.hostOrigin ?? '*';
  let activeToken: string | null =
    options?.token !== undefined ? options.token : consumeT2BridgeTokenFromLocation();
  let port: T2PortLike | null = null;
  const timeoutMs = options?.requestTimeoutMs ?? 15_000;
  const eventSource =
    options?.eventSource ??
    (typeof window !== 'undefined' ? (window as unknown as NonNullable<typeof options>['eventSource']) : undefined);

  let seq = 0;
  const pending = new Map<
    string,
    {
      resolve: (value: unknown) => void;
      reject: (reason?: unknown) => void;
      timer: ReturnType<typeof setTimeout> | null;
    }
  >();
  const preInitQueue: Array<
    | { kind: 'req'; message: T2RequestMessage }
    | { kind: 'resize'; message: { v: 2; kind: 'resize'; height: number } }
  > = [];

  const handleInboundData = (raw: unknown) => {
    const msg = raw as Partial<T2Message> | null;
    if (!msg || (msg.v !== 1 && msg.v !== 2)) return;
    if (msg.kind === 'theme') {
      options?.onTheme?.(msg as T2ThemeMessage);
      return;
    }
    if (msg.kind === 'evt') {
      options?.onEvent?.(msg as T2EventMessage);
      return;
    }
    if (msg.kind !== 'res' || typeof msg.id !== 'string') return;
    const entry = pending.get(msg.id);
    if (!entry) return;
    pending.delete(msg.id);
    if (entry.timer !== null) clearTimeout(entry.timer);
    if (msg.ok) {
      entry.resolve(msg.result);
      return;
    }
    const err = new Error(msg.error?.message || 'T2 RPC request failed') as Error & { code?: string };
    if (msg.error?.code) err.code = msg.error.code;
    entry.reject(err);
  };

  const dispatchOutbound = (msg: T2RequestMessage | { v: 2; kind: 'resize'; height: number }) => {
    if (port) {
      port.postMessage(msg);
      return;
    }
    target?.postMessage(msg, hostOrigin);
  };

  const onMessage = (event: MessageEvent) => {
    if (target && event.source && event.source !== target) return;
    if (hostOrigin && hostOrigin !== '*' && event.origin !== hostOrigin) return;
    const data = event.data as Partial<T2Message> | null;
    if (!data || (data.v !== 1 && data.v !== 2)) return;

    if (
      data.v === 2 &&
      data.kind === 'bridge.init' &&
      typeof data.token === 'string' &&
      data.token.length > 0 &&
      !port
    ) {
      activeToken = data.token;
      const transferred = (event as MessageEvent & { ports?: readonly T2PortLike[] }).ports?.[0];
      if (transferred) {
        port = transferred;
        port.onmessage = (portEvent: MessageEvent) => handleInboundData(portEvent.data);
        port.start?.();
      }
      const queued = preInitQueue.splice(0);
      for (const item of queued) {
        if (item.kind === 'req') {
          dispatchOutbound({ ...item.message, token: activeToken });
        } else {
          dispatchOutbound(item.message);
        }
      }
      return;
    }

    handleInboundData(data);
  };

  eventSource?.addEventListener?.('message', onMessage);

  return {
    get token() {
      return activeToken;
    },
    ready() {
      if (!target) return;
      target.postMessage(
        activeToken
          ? { v: T2_BRIDGE_PROTOCOL_VERSION, kind: 'ready', token: activeToken }
          : { v: T2_BRIDGE_PROTOCOL_VERSION, kind: 'ready' },
        hostOrigin,
      );
    },
    resize(height: number) {
      const msg = { v: T2_BRIDGE_PROTOCOL_VERSION, kind: 'resize' as const, height };
      if (port || activeToken) {
        dispatchOutbound(msg);
        return;
      }
      preInitQueue.push({ kind: 'resize', message: msg });
    },
    request<T = unknown>(method: string, params?: Record<string, unknown>): Promise<T> {
      if (!target && !port) {
        return Promise.reject(new Error('T2 bridge target window unavailable'));
      }
      const id = `r-${++seq}`;
      return new Promise<T>((resolve, reject) => {
        const timer =
          timeoutMs > 0
            ? setTimeout(() => {
                pending.delete(id);
                const idx = preInitQueue.findIndex(
                  (item) => item.kind === 'req' && item.message.id === id,
                );
                if (idx >= 0) preInitQueue.splice(idx, 1);
                reject(new Error(`T2 RPC timeout: ${method}`));
              }, timeoutMs)
            : null;
        pending.set(id, {
          resolve: (value) => resolve(value as T),
          reject,
          timer,
        });
        const baseReq: T2RequestMessage = {
          v: T2_BRIDGE_PROTOCOL_VERSION,
          kind: 'req',
          id,
          method,
          params: params ?? {},
        };
        if (port && activeToken) {
          port.postMessage({ ...baseReq, token: activeToken });
        } else if (activeToken) {
          target?.postMessage({ ...baseReq, token: activeToken }, hostOrigin);
        } else {
          preInitQueue.push({ kind: 'req', message: baseReq });
        }
      });
    },
    dispose() {
      eventSource?.removeEventListener?.('message', onMessage);
      if (port) {
        port.onmessage = null;
        port.close?.();
        port = null;
      }
      preInitQueue.length = 0;
      for (const [id, entry] of pending.entries()) {
        pending.delete(id);
        if (entry.timer !== null) clearTimeout(entry.timer);
        entry.reject(new Error('T2 bridge client disposed'));
      }
    },
  };
}

export function validateAndHandleT2Message(
  event: { origin: string; source: unknown; data: unknown },
  options: T2BridgeOptions,
): Promise<T2ResponseMessage | null> {
  // 1. Exact origin match (forbid wildcard or suffix match)
  if (!options.pluginOrigin || options.pluginOrigin.includes('*') || event.origin !== options.pluginOrigin) {
    return Promise.resolve({
      v: 1,
      kind: 'res',
      id: 'invalid-origin',
      ok: false,
      error: { code: 'ORIGIN_MISMATCH', message: `Origin ${event.origin} not allowed` },
    });
  }

  // 2. Exact window source match
  if (event.source !== options.expectedSource) {
    return Promise.resolve({
      v: 1,
      kind: 'res',
      id: 'invalid-source',
      ok: false,
      error: { code: 'SOURCE_MISMATCH', message: 'Untrusted message source window' },
    });
  }

  const msg = event.data as Partial<T2RequestMessage> | null;
  if (
    !msg ||
    (msg.v !== 1 && msg.v !== 2) ||
    msg.kind !== 'req' ||
    typeof msg.id !== 'string' ||
    typeof msg.method !== 'string'
  ) {
    return Promise.resolve(null);
  }

  const requiresSession = options.pluginOrigin === 'null' || options.sessionToken !== undefined;
  if (msg.v === 1 && requiresSession && options.allowLegacyV1 !== true) {
    return Promise.resolve({
      v: 2,
      kind: 'res',
      id: msg.id,
      ok: false,
      error: {
        code: 'PROTOCOL_VERSION_MISMATCH',
        message: 'Sandboxed T2 bridge requires protocol v2 (@wharttest/ui-plugin-sdk ^2.0)',
      },
    });
  }
  const replyVersion: 1 | 2 = msg.v;

  // 2.5 Sandboxed opaque ("null") origin session verification: every RPC (read and write)
  // must present the exact sessionToken established with the initial plugin document.
  if (requiresSession) {
    if (typeof options.sessionToken !== 'string' || options.sessionToken.length === 0) {
      return Promise.resolve({
        v: replyVersion,
        kind: 'res',
        id: msg.id,
        ok: false,
        error: {
          code: 'SESSION_REQUIRED',
          message: 'Sandboxed T2 iframe requires an active bridge session token',
        },
      });
    }
    const providedToken = (msg as Record<string, unknown>).token;
    if (typeof providedToken !== 'string' || providedToken !== options.sessionToken) {
      return Promise.resolve({
        v: replyVersion,
        kind: 'res',
        id: msg.id,
        ok: false,
        error: {
          code: 'SESSION_MISMATCH',
          message: 'Invalid or missing T2 bridge session token',
        },
      });
    }
  }

  // 3. Method allowlist check
  if (!isT2MethodAllowed(msg.method, options.apiAllowlist, msg.params)) {
    return Promise.resolve({
      v: replyVersion,
      kind: 'res',
      id: msg.id,
      ok: false,
      error: {
        code: 'FORBIDDEN',
        message: `Method ${msg.method} is not in apiAllowlist for ${options.pluginId}`,
      },
    });
  }

  return options
    .hostHandler(msg.method, msg.params ?? {})
    .then((result) => ({
      v: replyVersion,
      kind: 'res' as const,
      id: msg.id!,
      ok: true,
      result,
    }))
    .catch((err: unknown) => ({
      v: replyVersion,
      kind: 'res' as const,
      id: msg.id!,
      ok: false,
      error: {
        code: 'INTERNAL_ERROR',
        message: err instanceof Error ? err.message : String(err),
      },
    }));
}

/** `host.project.changeset` 的入参（docs/FRONTEND-PLUGIN-CONTRACT.md §5）：
 *  - 不带 `commitSha`：版本变更集（`versionId` 必填，`base` / `refresh` 可选）；
 *  - 带 `commitSha`（+ `repoId` 必填）：单条提交相对首父的文件改动，`offset` / `limit` / `refresh` 透传分页。 */
export interface ProjectChangesetParams {
  versionId?: string;
  base?: string;
  refresh?: boolean;
  commitSha?: string;
  repoId?: string;
  offset?: number;
  limit?: number;
}

/** 单提交改动里的一个文件：文本文件带 `patch` 与增删行数；二进制不出正文，只有前后大小（`sizeBefore` / `sizeAfter`）。 */
export interface ProjectCommitChangesFile {
  path: string;
  previousPath?: string;
  status: 'A' | 'M' | 'D' | 'R';
  additions: number;
  deletions: number;
  binary: boolean;
  sizeBefore?: number;
  sizeAfter?: number;
  patch?: string;
  patchTruncated: boolean;
}

/** `host.project.changeset` 带 `commitSha` 时的应答：按文件分页，`nextOffset` 为 null 表示取尽；
 *  产品层不截断、不掩码补丁（2026-12-10 用户裁决），`truncationReason: 'transport_limit'` 表示这一页因传输预算提前切断。 */
export interface ProjectCommitChangesResult {
  repo: { id: string; name: string };
  commit: {
    sha: string;
    shortSha: string;
    title: string;
    committedAt: number;
    parents: string[];
    firstParent?: string | null;
  };
  files: ProjectCommitChangesFile[];
  totals: { files: number };
  nextOffset: number | null;
  truncationReason?: string;
}
