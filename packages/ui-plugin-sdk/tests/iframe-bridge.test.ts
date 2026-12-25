import test from 'node:test';
import assert from 'node:assert/strict';
import {
  T2_BRIDGE_CAPABILITIES,
  T2_BRIDGE_HASH_PARAM,
  T2_BRIDGE_PROTOCOL_VERSION,
  appendT2BridgeTokenToUrl,
  consumeT2BridgeTokenFromLocation,
  createT2BridgeClient,
  isT2MethodAllowed,
  readT2BridgeTokenFromHash,
  validateAndHandleT2Message,
} from '../src/iframe-bridge.ts';

test('isT2MethodAllowed supports both exact names and documented <domain>:read/write scopes', () => {
  // Exact allowlist matches still work
  assert.equal(isT2MethodAllowed('host.context', ['host.context', 'x.echo']), true);
  assert.equal(isT2MethodAllowed('x.echo', ['host.context', 'x.echo']), true);
  assert.equal(isT2MethodAllowed('projects.list', ['host.context', 'x.echo']), false);

  // Documented <domain>:read / <domain>:write scopes
  assert.equal(isT2MethodAllowed('requirements.list', ['requirements:read']), true);
  assert.equal(isT2MethodAllowed('requirements.get', ['requirements:read']), true);
  assert.equal(isT2MethodAllowed('requirements.create', ['requirements:read']), false);
  assert.equal(isT2MethodAllowed('requirements.create', ['requirements:write']), true);
  assert.equal(isT2MethodAllowed('projects.list', ['projects:read']), true);
  assert.equal(isT2MethodAllowed('projects.count', ['projects:read']), true);
  assert.equal(isT2MethodAllowed('host.context', ['host:read']), true);

  // plugin.invoke distinguishes GET/HEAD vs mutations
  assert.equal(
    isT2MethodAllowed('plugin.invoke', ['plugin:read'], { action: 'stats', method: 'GET' }),
    true,
  );
  assert.equal(
    isT2MethodAllowed('plugin.invoke', ['plugin:read'], { action: 'sync', method: 'POST' }),
    false,
  );
  assert.equal(
    isT2MethodAllowed('plugin.invoke', ['plugin:write'], { action: 'sync', method: 'POST' }),
    true,
  );

  // x.* shortcuts always dispatch POST, so x:read never permits them; x:write permits them
  assert.equal(isT2MethodAllowed('x.stats', ['x:read']), false);
  assert.equal(isT2MethodAllowed('x.stats', ['x:write']), true);

  // Microphone capture methods require exact names or explicit audio:read / host:audio
  assert.equal(isT2MethodAllowed('host.audio.start', ['host.audio.start']), true);
  assert.equal(isT2MethodAllowed('host.audio.start', ['audio:read']), true);
  assert.equal(isT2MethodAllowed('host.audio.stop', ['audio:read']), true);
  assert.equal(isT2MethodAllowed('host.audio.cancel', ['host:audio']), true);
  assert.equal(isT2MethodAllowed('host.audio.start', ['host:read']), false);
  assert.equal(isT2MethodAllowed('host.audio.start', ['host:write']), false);

  // Plugin dependency setup methods require exact names only
  assert.equal(isT2MethodAllowed('host.plugin.setup', ['host.plugin.setup']), true);
  assert.equal(isT2MethodAllowed('host.plugin.retrySetup', ['host.plugin.retrySetup']), true);
  assert.equal(isT2MethodAllowed('host.plugin.setup', ['host:read']), false);
  assert.equal(isT2MethodAllowed('host.plugin.retrySetup', ['host:write']), false);

  // Host-mediated file download requires exact name only (never granted by host:read / host:write)
  assert.equal(isT2MethodAllowed('host.download', ['host.download']), true);
  assert.equal(isT2MethodAllowed('host.download', ['host:read']), false);
  assert.equal(isT2MethodAllowed('host.download', ['host:write']), false);

  // Cross-plugin interop methods require exact names only (never granted by host:read/write or plugin:read/write)
  assert.equal(isT2MethodAllowed('host.plugin.call', ['host.plugin.call']), true);
  assert.equal(isT2MethodAllowed('host.plugin.listAvailable', ['host.plugin.listAvailable']), true);
  assert.equal(isT2MethodAllowed('host.plugin.call', ['host:read', 'host:write', 'plugin:read', 'plugin:write']), false);
  assert.equal(isT2MethodAllowed('host.plugin.listAvailable', ['host:read', 'host:write', 'plugin:read', 'plugin:write']), false);

  // Plugin page deep links require exact names only (docs/FRONTEND-PLUGIN-CONTRACT.md §5):
  // the host rewrites the app route on the plugin's behalf, so no scope implies host.navigate.
  assert.equal(isT2MethodAllowed('host.navigate', ['host.navigate']), true);
  assert.equal(isT2MethodAllowed('host.navigate', ['host:read', 'host:write', 'plugin:read', 'plugin:write']), false);

  // Chat handoff requires exact name only (WHTEST-1363): host:read / host:write and any other
  // scope must never implicitly grant host.openChat — the host navigates the user to /app/chat.
  assert.equal(isT2MethodAllowed('host.openChat', ['host.openChat']), true);
  assert.equal(isT2MethodAllowed('host.openChat', ['host:read']), false);
  assert.equal(isT2MethodAllowed('host.openChat', ['host:write']), false);
  assert.equal(isT2MethodAllowed('host.openChat', ['host:read', 'host:write', 'ai:write', 'plugin:write']), false);

  // Project version changeset & change-doc methods require exact names only
  assert.equal(isT2MethodAllowed('host.project.changeset', ['host.project.changeset']), true);
  assert.equal(isT2MethodAllowed('host.project.changeDoc', ['host.project.changeDoc']), true);
  assert.equal(isT2MethodAllowed('host.project.changeset', ['host:read', 'host:write', 'project:read']), false);
  assert.equal(isT2MethodAllowed('host.project.changeDoc', ['host:read', 'host:write', 'project:read']), false);

  // Wildcards are never honored
  assert.equal(isT2MethodAllowed('projects.list', ['*', 'projects:*']), false);
  assert.equal(isT2MethodAllowed('*', ['*']), false);
});

test('validateAndHandleT2Message dispatches documented scoped RPC and enforces origin/source/session', async () => {
  const win = { tag: 'iframe-window' };
  const calls: Array<{ method: string; params: Record<string, unknown> }> = [];
  const sessionToken = 'bridge-tok-1:nonce-1';

  const okReply = await validateAndHandleT2Message(
    {
      origin: 'null',
      source: win,
      data: {
        v: 2,
        kind: 'req',
        id: 'r-1',
        method: 'projects.list',
        params: { limit: 10 },
        token: sessionToken,
      },
    },
    {
      pluginId: 'com.acme.board',
      pluginOrigin: 'null',
      apiAllowlist: ['projects:read'],
      expectedSource: win,
      sessionToken,
      hostHandler: async (method, params) => {
        calls.push({ method, params });
        return { items: [] };
      },
    },
  );
  assert.deepEqual(okReply, { v: 2, kind: 'res', id: 'r-1', ok: true, result: { items: [] } });
  assert.deepEqual(calls, [{ method: 'projects.list', params: { limit: 10 } }]);

  const deniedReply = await validateAndHandleT2Message(
    {
      origin: 'null',
      source: win,
      data: {
        v: 2,
        kind: 'req',
        id: 'r-2',
        method: 'projects.create',
        params: {},
        token: sessionToken,
      },
    },
    {
      pluginId: 'com.acme.board',
      pluginOrigin: 'null',
      apiAllowlist: ['projects:read'],
      expectedSource: win,
      sessionToken,
      hostHandler: async () => ({ ok: true }),
    },
  );
  assert.equal(deniedReply?.ok, false);
  assert.equal(deniedReply?.error?.code, 'FORBIDDEN');

  const badOriginReply = await validateAndHandleT2Message(
    {
      origin: 'https://evil.example',
      source: win,
      data: { v: 2, kind: 'req', id: 'r-3', method: 'projects.list', params: {}, token: sessionToken },
    },
    {
      pluginId: 'com.acme.board',
      pluginOrigin: 'null',
      apiAllowlist: ['projects:read'],
      expectedSource: win,
      sessionToken,
      hostHandler: async () => ({ ok: true }),
    },
  );
  assert.equal(badOriginReply?.error?.code, 'ORIGIN_MISMATCH');

  const badSourceReply = await validateAndHandleT2Message(
    {
      origin: 'null',
      source: { tag: 'other-window' },
      data: { v: 2, kind: 'req', id: 'r-4', method: 'projects.list', params: {}, token: sessionToken },
    },
    {
      pluginId: 'com.acme.board',
      pluginOrigin: 'null',
      apiAllowlist: ['projects:read'],
      expectedSource: win,
      sessionToken,
      hostHandler: async () => ({ ok: true }),
    },
  );
  assert.equal(badSourceReply?.error?.code, 'SOURCE_MISMATCH');
});

test('sandboxed null-origin bridge rejects missing/mismatched sessionToken and un-upgraded v1 requests', async () => {
  const win = { tag: 'iframe-window' };
  const sessionToken = 'bridge-tok-2:nonce-2';
  const handler = async () => ({ ok: true });

  // Un-upgraded v1 request on sandboxed origin is rejected with PROTOCOL_VERSION_MISMATCH by default.
  const legacyV1Rejected = await validateAndHandleT2Message(
    {
      origin: 'null',
      source: win,
      data: { v: 1, kind: 'req', id: 'legacy-1', method: 'host.context', params: {}, token: sessionToken },
    },
    {
      pluginId: 'com.acme.board',
      pluginOrigin: 'null',
      apiAllowlist: ['host.context'],
      expectedSource: win,
      sessionToken,
      hostHandler: handler,
    },
  );
  assert.equal(legacyV1Rejected?.v, 2);
  assert.equal(legacyV1Rejected?.ok, false);
  assert.equal(legacyV1Rejected?.error?.code, 'PROTOCOL_VERSION_MISMATCH');

  // Explicit allowLegacyV1 opt-in allows v1 caller that also carries sessionToken.
  const legacyV1OptIn = await validateAndHandleT2Message(
    {
      origin: 'null',
      source: win,
      data: { v: 1, kind: 'req', id: 'legacy-2', method: 'host.context', params: {}, token: sessionToken },
    },
    {
      pluginId: 'com.acme.board',
      pluginOrigin: 'null',
      apiAllowlist: ['host.context'],
      expectedSource: win,
      sessionToken,
      allowLegacyV1: true,
      hostHandler: handler,
    },
  );
  assert.deepEqual(legacyV1OptIn, { v: 1, kind: 'res', id: 'legacy-2', ok: true, result: { ok: true } });

  // Non-sandboxed explicit origin without sessionToken continues supporting v1 clients.
  const nonSandboxedV1 = await validateAndHandleT2Message(
    {
      origin: 'https://plugin.example.com',
      source: win,
      data: { v: 1, kind: 'req', id: 'ext-1', method: 'host.context', params: {} },
    },
    {
      pluginId: 'com.acme.ext',
      pluginOrigin: 'https://plugin.example.com',
      apiAllowlist: ['host.context'],
      expectedSource: win,
      hostHandler: handler,
    },
  );
  assert.deepEqual(nonSandboxedV1, { v: 1, kind: 'res', id: 'ext-1', ok: true, result: { ok: true } });

  // No sessionToken configured (e.g. external entry or navigated away) -> SESSION_REQUIRED
  for (const method of ['host.context', 'projects.list', 'x.echo']) {
    const res = await validateAndHandleT2Message(
      {
        origin: 'null',
        source: win,
        data: { v: 2, kind: 'req', id: `req-${method}`, method, params: {} },
      },
      {
        pluginId: 'com.acme.board',
        pluginOrigin: 'null',
        apiAllowlist: ['host.context', 'projects:read', 'x.echo'],
        expectedSource: win,
        hostHandler: handler,
      },
    );
    assert.equal(res?.ok, false);
    assert.equal(res?.error?.code, 'SESSION_REQUIRED');
  }

  // Wrong or missing msg.token -> SESSION_MISMATCH (even for read methods)
  for (const badToken of [undefined, '', 'wrong-token']) {
    for (const method of ['host.context', 'projects.list', 'x.echo']) {
      const res = await validateAndHandleT2Message(
        {
          origin: 'null',
          source: win,
          data: {
            v: 2,
            kind: 'req',
            id: `bad-${method}`,
            method,
            params: {},
            ...(badToken !== undefined ? { token: badToken } : {}),
          },
        },
        {
          pluginId: 'com.acme.board',
          pluginOrigin: 'null',
          apiAllowlist: ['host.context', 'projects:read', 'x.echo'],
          expectedSource: win,
          sessionToken,
          hostHandler: handler,
        },
      );
      assert.equal(res?.ok, false);
      assert.equal(res?.error?.code, 'SESSION_MISMATCH');
    }
  }
});

test('consumeT2BridgeTokenFromLocation reads hash token and strips it via replaceState', () => {
  assert.equal(readT2BridgeTokenFromHash(`#${T2_BRIDGE_HASH_PARAM}=tok-123%3An-1`), 'tok-123:n-1');
  assert.equal(readT2BridgeTokenFromHash('#other=1'), null);

  let replacedUrl: string | null | undefined;
  const fakeWin = {
    location: {
      pathname: '/api/v1/plugin-assets/s/abc/com.acme.board/1.0.0/index.html',
      search: '',
      hash: `#foo=1&${T2_BRIDGE_HASH_PARAM}=tok-123%3An-1`,
    },
    history: {
      replaceState(_data: unknown, _unused: string, url?: string | null) {
        replacedUrl = url;
      },
    },
  };
  const token = consumeT2BridgeTokenFromLocation(fakeWin);
  assert.equal(token, 'tok-123:n-1');
  assert.equal(
    replacedUrl,
    '/api/v1/plugin-assets/s/abc/com.acme.board/1.0.0/index.html#foo=1',
  );

  // Preserve SPA route fragments such as #/board verbatim without URLSearchParams mangling.
  const spaBase = '/api/v1/plugin-assets/s/abc/com.acme.board/1.0.0/index.html#/board';
  const signedSpa = appendT2BridgeTokenToUrl(spaBase, 'tok-123:n-2');
  assert.equal(
    signedSpa,
    `/api/v1/plugin-assets/s/abc/com.acme.board/1.0.0/index.html#/board&${T2_BRIDGE_HASH_PARAM}=tok-123%3An-2`,
  );
  // Replacing an existing bridge param should not accumulate duplicates.
  assert.equal(
    appendT2BridgeTokenToUrl(signedSpa, 'tok-123:n-3'),
    `/api/v1/plugin-assets/s/abc/com.acme.board/1.0.0/index.html#/board&${T2_BRIDGE_HASH_PARAM}=tok-123%3An-3`,
  );

  let spaReplacedUrl: string | null | undefined;
  const spaWin = {
    location: {
      pathname: '/api/v1/plugin-assets/s/abc/com.acme.board/1.0.0/index.html',
      search: '',
      hash: `#/board&${T2_BRIDGE_HASH_PARAM}=tok-123%3An-2`,
    },
    history: {
      replaceState(_data: unknown, _unused: string, url?: string | null) {
        spaReplacedUrl = url;
      },
    },
  };
  assert.equal(consumeT2BridgeTokenFromLocation(spaWin), 'tok-123:n-2');
  assert.equal(
    spaReplacedUrl,
    '/api/v1/plugin-assets/s/abc/com.acme.board/1.0.0/index.html#/board',
  );

  // Plain URL with only bridge hash strips back to pathname+search without dangling '#'
  let plainReplacedUrl: string | null | undefined;
  const plainWin = {
    location: {
      pathname: '/api/v1/plugin-assets/s/abc/com.acme.board/1.0.0/index.html',
      search: '?v=1',
      hash: `#${T2_BRIDGE_HASH_PARAM}=tok-123%3An-3`,
    },
    history: {
      replaceState(_data: unknown, _unused: string, url?: string | null) {
        plainReplacedUrl = url;
      },
    },
  };
  assert.equal(consumeT2BridgeTokenFromLocation(plainWin), 'tok-123:n-3');
  assert.equal(
    plainReplacedUrl,
    '/api/v1/plugin-assets/s/abc/com.acme.board/1.0.0/index.html?v=1',
  );
});

test('createT2BridgeClient sends token on ready/req and resolves/rejects request promises', async () => {
  const sent: Array<Record<string, unknown>> = [];
  let listener: ((event: MessageEvent) => void) | undefined;
  const target = {
    postMessage(message: unknown) {
      sent.push(message as Record<string, unknown>);
    },
  };
  const eventSource = {
    addEventListener(_type: string, cb: (event: MessageEvent) => void) {
      listener = cb;
    },
    removeEventListener() {
      listener = undefined;
    },
  };

  const client = createT2BridgeClient({
    target,
    hostOrigin: 'https://host.example',
    token: 'bridge-tok:n-42',
    requestTimeoutMs: 5000,
    eventSource,
  });

  client.ready();
  assert.deepEqual(sent[0], { v: 2, kind: 'ready', token: 'bridge-tok:n-42' });

  const okPromise = client.request('host.context', {});
  assert.equal(sent[1]?.v, 2);
  assert.equal(sent[1]?.kind, 'req');
  assert.equal(sent[1]?.token, 'bridge-tok:n-42');
  const reqId1 = String(sent[1]?.id);
  listener?.({
    origin: 'https://host.example',
    source: target,
    data: { v: 2, kind: 'res', id: reqId1, ok: true, result: { mode: 'dark' } },
  } as unknown as MessageEvent);
  assert.deepEqual(await okPromise, { mode: 'dark' });

  const errPromise = client.request('x.fail', {});
  const reqId2 = String(sent[2]?.id);
  listener?.({
    origin: 'https://host.example',
    source: target,
    data: { v: 2, kind: 'res', id: reqId2, ok: false, error: { code: 'FORBIDDEN', message: 'denied' } },
  } as unknown as MessageEvent);
  await assert.rejects(errPromise, (err: Error & { code?: string }) => {
    assert.equal(err.message, 'denied');
    assert.equal(err.code, 'FORBIDDEN');
    return true;
  });

  client.dispose();
});

test('createT2BridgeClient supports zero-hash MessageChannel v2 handshake and flushes queued RPCs', async () => {
  assert.equal(T2_BRIDGE_PROTOCOL_VERSION, 2);
  assert.deepEqual(T2_BRIDGE_CAPABILITIES, ['message-channel', 'session-token']);

  const sentToHost: Array<Record<string, unknown>> = [];
  let winListener: ((event: MessageEvent) => void) | undefined;
  const target = {
    postMessage(message: unknown) {
      sentToHost.push(message as Record<string, unknown>);
    },
  };
  const eventSource = {
    addEventListener(_type: string, cb: (event: MessageEvent) => void) {
      winListener = cb;
    },
    removeEventListener() {
      winListener = undefined;
    },
  };

  // Explicit null token skips location.hash entirely and waits for v2 bridge.init + MessagePort.
  const client = createT2BridgeClient({
    target,
    hostOrigin: '*',
    token: null,
    requestTimeoutMs: 5000,
    eventSource,
  });

  client.ready();
  assert.deepEqual(sentToHost[0], { v: 2, kind: 'ready' });

  // Calls made before bridge.init wait instead of leaking over window or failing immediately.
  const ctxPromise = client.request('host.context', {});
  client.resize(420);
  assert.equal(sentToHost.length, 1);

  const portSent: Array<Record<string, unknown>> = [];
  let portListener: ((ev: MessageEvent) => void) | null = null;
  let started = false;
  let closed = false;
  const mockPort2 = {
    postMessage(msg: unknown) {
      portSent.push(msg as Record<string, unknown>);
    },
    set onmessage(cb: ((ev: MessageEvent) => void) | null) {
      portListener = cb;
    },
    get onmessage() {
      return portListener;
    },
    start() {
      started = true;
    },
    close() {
      closed = true;
    },
  };

  winListener?.({
    origin: 'https://host.example',
    source: target,
    data: {
      v: 2,
      kind: 'bridge.init',
      token: 'bridge-tok:mc-nonce-9',
      capabilities: [...T2_BRIDGE_CAPABILITIES],
    },
    ports: [mockPort2],
  } as unknown as MessageEvent);

  assert.equal(started, true);
  assert.equal(client.token, 'bridge-tok:mc-nonce-9');
  assert.equal(portSent.length, 2);
  assert.equal(portSent[0]?.v, 2);
  assert.equal(portSent[0]?.kind, 'req');
  assert.equal(portSent[0]?.token, 'bridge-tok:mc-nonce-9');
  assert.deepEqual(portSent[1], { v: 2, kind: 'resize', height: 420 });

  portListener?.({
    data: { v: 2, kind: 'res', id: portSent[0]?.id, ok: true, result: { tenant: 't-1' } },
  } as unknown as MessageEvent);
  assert.deepEqual(await ctxPromise, { tenant: 't-1' });

  client.dispose();
  assert.equal(closed, true);
});

test('createT2BridgeClient delivers theme and evt messages over MessagePort and fallback window', () => {
  const target = { postMessage() {} };
  const listeners = new Map<string, Set<(event: MessageEvent) => void>>();
  const eventSource = {
    addEventListener(type: string, listener: (event: MessageEvent) => void) {
      let set = listeners.get(type);
      if (!set) {
        set = new Set();
        listeners.set(type, set);
      }
      set.add(listener);
    },
    removeEventListener(type: string, listener: (event: MessageEvent) => void) {
      listeners.get(type)?.delete(listener);
    },
  };
  const themes: Array<{ dark: boolean; tokens: Record<string, string> }> = [];
  const events: Array<{ topic: string; payload: unknown }> = [];

  const client = createT2BridgeClient({
    target,
    hostOrigin: 'https://host.example',
    token: null,
    eventSource,
    onTheme: (msg) => themes.push({ dark: msg.dark, tokens: msg.tokens }),
    onEvent: (msg) => events.push({ topic: msg.topic, payload: msg.payload }),
  });

  const winListener = Array.from(listeners.get('message') ?? [])[0];
  // Window fallback message before MessagePort transfer
  winListener?.({
    origin: 'https://host.example',
    source: target,
    data: { v: 2, kind: 'evt', topic: 'plugin.ready', payload: { seq: 1 } },
  } as unknown as MessageEvent);

  let portListener: ((ev: MessageEvent) => void) | null = null;
  const mockPort2 = {
    postMessage() {},
    set onmessage(cb: ((ev: MessageEvent) => void) | null) {
      portListener = cb;
    },
    get onmessage() {
      return portListener;
    },
    start() {},
    close() {},
  };

  winListener?.({
    origin: 'https://host.example',
    source: target,
    data: {
      v: 2,
      kind: 'bridge.init',
      token: 'bridge-tok:evt-theme-1',
      capabilities: [...T2_BRIDGE_CAPABILITIES],
    },
    ports: [mockPort2],
  } as unknown as MessageEvent);

  // Port-delivered theme and evt messages must invoke callbacks rather than being dropped
  portListener?.({
    data: { v: 2, kind: 'theme', dark: true, tokens: { '--bg': '#111111' } },
  } as unknown as MessageEvent);
  portListener?.({
    data: { v: 2, kind: 'evt', topic: 'project.switched', payload: { projectId: 'p-2' } },
  } as unknown as MessageEvent);

  assert.deepEqual(themes, [{ dark: true, tokens: { '--bg': '#111111' } }]);
  assert.deepEqual(events, [
    { topic: 'plugin.ready', payload: { seq: 1 } },
    { topic: 'project.switched', payload: { projectId: 'p-2' } },
  ]);

  client.dispose();
});
