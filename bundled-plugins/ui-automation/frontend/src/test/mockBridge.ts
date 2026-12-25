import { vi } from 'vitest';
import type { RecordKeyMap } from './mockTypes';

export interface BridgeFixture {
  /* Reading/Writing .context re-reads the holder, so tests may replace the whole object. */
  context: Record<string, unknown> | null;
  handlers: RecordKeyMap;
  rpcHandlers: RecordKeyMap;
  /** 跨插件调用（host.plugin.call）桩：键 = `${pluginId}|${exportName}`，未命中返回 {}。 */
  pluginCallHandlers: RecordKeyMap;
  pluginCall: ReturnType<typeof vi.fn>;
  downloads: { filename: string; mimeType?: string; contentBase64: string }[];
  rpc: ReturnType<typeof vi.fn>;
  invoke: ReturnType<typeof vi.fn>;
  download: ReturnType<typeof vi.fn>;
  /** 转交对话（host.openChat）桩：默认返回固定 handoffId，用例可覆写或断言入参。 */
  openChat: ReturnType<typeof vi.fn>;
  /** 会话聚焦（host.openChatSession）桩。 */
  openChatSession: ReturnType<typeof vi.fn>;
  listeners: Record<string, ((payload: unknown) => void)[]>;
}

export function installBridge(opts: {
  context?: Record<string, unknown> | null;
  handlers?: RecordKeyMap;
  rpcHandlers?: RecordKeyMap;
  pluginCallHandlers?: RecordKeyMap;
} = {}): BridgeFixture {
  const handlers = opts.handlers || {};
  const rpcHandlers = opts.rpcHandlers || {};
  const pluginCallHandlers = opts.pluginCallHandlers || {};
  const contextHolder: { current: Record<string, unknown> | null } = {
    current: opts.context === undefined ? defaultContext() : opts.context,
  };
  const downloads: BridgeFixture['downloads'] = [];

  const invoke = vi.fn(async (action: string, _method: string, payload?: Record<string, unknown>) => {
    const handler = handlers[action];
    if (!handler) return {};
    return handler(payload || {});
  });
  const rpc = vi.fn(async (method: string, params?: Record<string, unknown>) => {
    const handler = rpcHandlers[method];
    if (!handler) {
      if (method === 'host.context') return contextHolder.current || {};
      return {};
    }
    return handler(params || {});
  });
  const download = vi.fn(async (params: { filename: string; mimeType?: string; contentBase64: string }) => {
    downloads.push(params);
  });
  const pluginCall = vi.fn(async (pluginId: string, exportName: string, params?: Record<string, unknown>) => {
    const handler = pluginCallHandlers[pluginId + '|' + exportName];
    if (!handler) return {};
    return handler(params || {});
  });
  // 现行契约：页面自生成转交引用随 openChat 的 ref 传入，宿主用它作 handoff.ref；应答回显同一
  // 引用（旧宿主无 ref 时回落固定值，兼容仍读应答 handoffId 的旧路径）。
  const openChat = vi.fn(async (payload?: { ref?: string }) => ({
    handoffId: payload?.ref || 'handoff-test-1',
  }));
  const openChatSession = vi.fn(async () => ({}));

  type Listener = (payload: unknown) => void;
  const listeners: Record<string, Listener[]> = {
    theme: [],
    context: [],
    data: [],
  };
  window.PLUGIN_BRIDGE = {
    startHandshake: () => undefined,
    rpc: rpc as never,
    invoke: invoke as never,
    pluginCall: pluginCall as never,
    download: download as never,
    openChat: openChat as never,
    openChatSession: openChatSession as never,
    listAvailable: async () => [],
    onTheme: (cb: Listener) => {
      listeners.theme.push(cb);
      return () => {
        listeners.theme = listeners.theme.filter((fn) => fn !== cb);
      };
    },
    onContextChanged: (cb: Listener) => {
      listeners.context.push(cb);
      return () => {
        listeners.context = listeners.context.filter((fn) => fn !== cb);
      };
    },
    onDataChanged: (cb: Listener) => {
      listeners.data.push(cb);
      return () => {
        listeners.data = listeners.data.filter((fn) => fn !== cb);
      };
    },
    getContext: () => contextHolder.current,
  } as never;

  const fixture: BridgeFixture = {
    handlers,
    rpcHandlers,
    pluginCallHandlers,
    pluginCall,
    context: contextHolder.current,
    downloads,
    rpc,
    invoke,
    download,
    openChat,
    openChatSession,
    listeners,
  };
  Object.defineProperty(fixture, 'context', {
    get: () => contextHolder.current,
    set: (value: Record<string, unknown> | null) => { contextHolder.current = value; },
  });
  return fixture;
}

export function defaultContext(): Record<string, unknown> {
  return {
    surface: 'page',
    mode: 'light',
    language: 'zh',
    project: { id: 'p-1', name: '演示项目' },
    user: { id: 'u-1', displayName: '测试用户' },
    version: { id: 'pv-1', name: 'v1.0.0', status: 'active' },
    versionId: 'pv-1',
    versionScope: 'current',
    versions: [
      { id: 'pv-1', name: 'v1.0.0', status: 'active' },
      { id: 'pv-0', name: 'v0.9.0', status: 'archived' },
    ],
  };
}

export function removeBridge(): void {
  delete (window as { PLUGIN_BRIDGE?: unknown }).PLUGIN_BRIDGE;
}