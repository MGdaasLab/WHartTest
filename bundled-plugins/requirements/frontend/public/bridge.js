/*
 * Host bridge client for WHartTest project-level bundled plugins (T2 sandboxed iframe).
 *
 * Protocol v2: the page posts `ready`, the host answers `bridge.init` with a session token and a
 * MessagePort; every RPC afterwards travels on that port as { v: 2, kind: 'req', id, method, params, token }.
 * Exposed as window.PLUGIN_BRIDGE. Each plugin ships its own copy (plugins cannot import each other).
 */
(() => {
  'use strict';

  let port = null;
  let sessionToken = '';
  let seq = 0;
  let readyResolve = null;
  const readyPromise = new Promise((resolve) => {
    readyResolve = resolve;
  });
  const pending = new Map();
  const themeListeners = new Set();
  const contextListeners = new Set();
  const slotListeners = new Set();
  const dataListeners = new Set();
  const aiProgressListeners = new Map();
  let lastContext = null;

  // The host pushes its live design tokens (_theme.scss custom properties, ui-kit T2_PLUGIN_THEME_TOKENS) under
  // their own names, so plugin CSS can write var(--surface) / var(--border) exactly like host CSS and stays in
  // step with every theme change. An older host only sends a six-entry legacy palette; that is mapped onto the
  // plugin variables only when no real tokens arrive (real tokens are recognised by `--bg`).
  const LEGACY_THEME_VAR_MAP = {
    '--primary-6': '--accent',
    '--bg-workspace': '--bg-app',
    '--surface': '--bg-surface',
    '--border': '--border',
    '--text-1': '--text-primary',
    '--text-2': '--text-secondary',
  };
  const LEGACY_ONLY_TOKENS = new Set(['--primary-6', '--bg-workspace', '--text-1', '--text-2']);
  // Requirements' existing stylesheet names the palette --bg-surface / --text-primary / …; mirror the
  // host's modern tokens onto those names (and expose --host-* for explicit lookups) while pages are
  // migrated to the shared design tokens.
  const LEGACY_ROLE_ALIASES = {
    '--bg': '--bg-app',
    '--surface': '--bg-surface',
    '--surface-soft': '--bg-subtle',
    '--text': '--text-primary',
    '--text-secondary': '--text-secondary',
    '--text-tertiary': '--text-tertiary',
    '--border': '--border',
    '--border-strong': '--border-strong',
    '--accent': '--accent',
    '--success': '--success',
    '--warning': '--warning',
    '--danger': '--danger',
    '--overlay-scrim': '--overlay-scrim',
  };

  function applyHostTheme(dark, tokens) {
    const html = document.documentElement;
    html.dataset.theme = dark ? 'dark' : 'light';
    html.style.colorScheme = dark ? 'dark' : 'light';
    if (tokens && typeof tokens === 'object') {
      const hasHostTokens = typeof tokens['--bg'] === 'string' && tokens['--bg'].trim() !== '';
      if (hasHostTokens) {
        for (const [name, value] of Object.entries(tokens)) {
          if (typeof value !== 'string' || value.trim() === '') continue;
          if (!name.startsWith('--') || LEGACY_ONLY_TOKENS.has(name)) continue;
          const next = value.trim();
          html.style.setProperty(name, next);
          html.style.setProperty('--host-' + name.slice(2), next);
        }
        for (const [name, legacy] of Object.entries(LEGACY_ROLE_ALIASES)) {
          const value = tokens[name];
          if (typeof value === 'string' && value.trim()) html.style.setProperty(legacy, value.trim());
        }
      } else {
        for (const [token, cssVar] of Object.entries(LEGACY_THEME_VAR_MAP)) {
          const value = tokens[token];
          if (typeof value === 'string' && value) html.style.setProperty(cssVar, value);
        }
      }
    }
    for (const fn of themeListeners) {
      try {
        fn({ dark: Boolean(dark), tokens: tokens || null });
      } catch {
        /* a listener must not break the bridge */
      }
    }
  }

  function settle(msg) {
    if (msg.kind !== 'res' || typeof msg.id !== 'string') return;
    const entry = pending.get(msg.id);
    if (!entry) return;
    pending.delete(msg.id);
    window.clearTimeout(entry.timer);
    if (msg.ok) {
      entry.resolve(msg.result);
      return;
    }
    const info = msg.error || {};
    const err = new Error(info.message || info.code || 'Host RPC failed');
    err.code = info.code || 'rpc_error';
    entry.reject(err);
  }

  function handlePortMessage(event) {
    const msg = event.data;
    if (!msg || typeof msg !== 'object') return;
    if (msg.kind === 'theme') {
      applyHostTheme(Boolean(msg.dark), msg.tokens);
      return;
    }
    if (msg.kind === 'evt' && msg.topic === 'plugin.ai.progress') {
      // 静默计时器的续期信号（payload 只带 callId）：「还在输出」就续期，停止输出后由静默上限收口。
      const handler = aiProgressListeners.get(String((msg.payload || {}).callId || ''));
      if (handler) handler();
      return;
    }
    if (msg.kind === 'evt' && msg.topic === 'host.context.changed') {
      lastContext = { ...(lastContext || {}), ...(msg.payload || {}) };
      const mode = (msg.payload || {}).mode;
      if (mode === 'dark' || mode === 'light') applyHostTheme(mode === 'dark', null);
      for (const fn of contextListeners) {
        try {
          fn(lastContext);
        } catch {
          /* ignore listener errors */
        }
      }
      return;
    }
    if (msg.kind === 'evt' && msg.topic === 'host.slot') {
      // Payload carries scope keys only, e.g. { slot: 'project.overview.card', w, h } (grid spans).
      for (const fn of slotListeners) {
        try {
          fn(msg.payload || {});
        } catch {
          /* ignore listener errors */
        }
      }
      return;
    }
    if (msg.kind === 'evt' && msg.topic === 'host.dataChanged') {
      // Host → plugin one-way notice that AI tools changed this plugin's data;
      // listeners re-fetch their lists on demand (at-most-once, no retries).
      for (const fn of dataListeners) {
        try {
          fn(msg.payload || {});
        } catch {
          /* ignore listener errors */
        }
      }
      return;
    }
    settle(msg);
  }

  window.addEventListener('message', (event) => {
    if (event.source !== window.parent) return;
    const msg = event.data;
    if (!msg || typeof msg !== 'object') return;
    if (msg.v === 2 && msg.kind === 'bridge.init' && event.ports && event.ports[0]) {
      sessionToken = String(msg.token || '');
      port = event.ports[0];
      port.onmessage = handlePortMessage;
      port.start();
      if (readyResolve) {
        readyResolve();
        readyResolve = null;
      }
      return;
    }
    if (msg.v === 2 && msg.kind === 'theme') {
      applyHostTheme(Boolean(msg.dark), msg.tokens);
    }
  });

  async function rpc(method, params = {}, timeoutMs = 60000) {
    await readyPromise;
    if (!port) throw new Error('Bridge not initialized');
    const id = `req-${++seq}-${Date.now().toString(36)}`;
    return new Promise((resolve, reject) => {
      const timer = window.setTimeout(() => {
        pending.delete(id);
        const err = new Error(`RPC timeout: ${method}`);
        err.code = 'timeout';
        reject(err);
      }, timeoutMs);
      pending.set(id, { resolve, reject, timer });
      port.postMessage({ v: 2, kind: 'req', id, method, params, token: sessionToken });
    });
  }

  /** Call this plugin's own T1 worker. GET params become the query string, so keep them scalar. */
  async function invoke(action, method = 'POST', payload = {}, timeoutMs = 60000) {
    const res = await rpc('plugin.invoke', { action, method, payload }, timeoutMs);
    if (res && res.ok === false) {
      const err = new Error(res.message || res.code || 'Request failed');
      err.code = res.code || 'plugin_error';
      err.details = res;
      throw err;
    }
    return res;
  }

  let aiCallSeq = 0;
  const activeAiCalls = new Set();

  /** 取消本页在途 `host.ai.complete`（可只取消指定的几个）：宿主断开 HTTP 流，模型调用随之中止。 */
  async function cancelAiCalls(callIds) {
    // 显式传数组（哪怕是空数组）就只取消这些 callId；不传才是「本页全部在途调用」。
    const explicit = Array.isArray(callIds);
    const ids = explicit ? callIds.filter(Boolean) : [...activeAiCalls];
    const payload = explicit ? { callIds: ids } : (ids.length > 0 ? { callIds: ids } : {});
    try {
      await rpc('host.ai.cancel', payload, 15000);
    } catch (_) {
      // 老宿主没有 host.ai.cancel：忽略；worker 侧的 ai/job-cancel 仍会把任务收口。
    }
  }

  // host.ai.complete 的等待语义（docs/FRONTEND-PLUGIN-CONTRACT.md：evt topic `plugin.ai.progress`）——超时只看「还在不在输出」：
  // - 宿主每收到一段流式数据（start / delta / tool_call）就按 callId 转发一次 `plugin.ai.progress`
  //   （同一 callId 两次至少间隔 5 秒，首个进度立即发；非流式 JSON 应答不发）。插件收到首个进度后才启用
  //   静默计时器，每收到一次进度就续期；连续 AI_COMPLETE_IDLE_MS 没有任何新进度才判超时。取 240 秒 =
  //   宿主静默看门狗（PLUGIN_AI_IDLE_TIMEOUT_MS，180 秒）+ 余量：真卡死的调用让宿主先按 plugin_ai_timeout
  //   收口，错误码更准。
  // - 首个进度事件到来前不启用静默计时器（兼容旧宿主与非流式路径）：只有 AI_COMPLETE_MAX_WAIT_MS = 30 * 60 * 1000
  //   的总兜底（= 服务端缺省回合预算 WHARTTEST_TURN_TIMEOUT_SECONDS 900 秒的 2 倍）。这不是「生成多久算失败」，
  //   只兜底「桥的应答一直没回来」；运维把回合预算调到 30 分钟以上时需同步调大这里。
  // - 本地等待上限到点按 code='timeout' reject，并调 host.ai.cancel([callId]) 断掉宿主侧还在跑的流——页面已经
  //   失败，不能再让生成暗跑。结局靠 error.code 区分：plugin_ai_stopped（在 AI 对话里被停止）、
  //   plugin_ai_cancelled（被取消）、timeout（本地等待上限到点）；页面按这三种码给出说法一致的失败原因。
  const AI_COMPLETE_MAX_WAIT_MS = 30 * 60 * 1000;
  const AI_COMPLETE_IDLE_MS = 240 * 1000;

  /** 静默计时器的续期信号登记（宿主按 callId 推 `plugin.ai.progress`）；配对 offAiProgress 解绑。 */
  function onAiProgress(callId, fn) {
    aiProgressListeners.set(String(callId), fn);
  }

  function offAiProgress(callId) {
    aiProgressListeners.delete(String(callId));
  }

  /** One-shot model call through the host (platform default chat model). Returns { text, model, ... }. */
  async function aiComplete({
    systemPrompt,
    prompt,
    sessionTitle,
    sessionId,
    userMessage,
    enablePluginReadTools = false,
    recordToChat = true,
    maxTokens,
    callId: providedCallId,
  }) {
    const callId = typeof providedCallId === 'string' && providedCallId
      ? providedCallId
      : `ai-${++aiCallSeq}-${Date.now().toString(36)}`;
    activeAiCalls.add(callId);
    const params = { prompt, recordToChat, callId, enablePluginReadTools };
    if (systemPrompt) params.systemPrompt = systemPrompt;
    if (sessionTitle) params.sessionTitle = sessionTitle;
    if (sessionId) params.sessionId = sessionId;
    if (userMessage) params.userMessage = userMessage;
    if (typeof maxTokens === 'number' && Number.isFinite(maxTokens) && maxTokens > 0) {
      params.maxTokens = maxTokens;
    }
    // 静默计时器：首个进度事件到来才启用，每收到一次进度续期一次（旧宿主没有进度 → 只有总兜底在跑）。
    let idleTimer = null;
    const idlePromise = new Promise((_, reject) => {
      onAiProgress(callId, () => {
        if (idleTimer !== null) window.clearTimeout(idleTimer);
        idleTimer = window.setTimeout(() => {
          const err = new Error(
            `RPC timeout: host.ai.complete（连续 ${Math.round(AI_COMPLETE_IDLE_MS / 1000)} 秒没有新的生成进度）`,
          );
          err.code = 'timeout';
          reject(err);
        }, AI_COMPLETE_IDLE_MS);
      });
    });
    try {
      const res = await Promise.race([
        rpc('host.ai.complete', params, AI_COMPLETE_MAX_WAIT_MS),
        idlePromise,
      ]);
      if (!res || typeof res.text !== 'string') {
        const err = new Error('Model returned no text');
        err.code = 'empty_ai_output';
        throw err;
      }
      return res;
    } catch (err) {
      // 本页先超时了：让宿主也把这次 HTTP 流断掉，别留一条没人接收的模型调用在后台跑。
      if (err && typeof err === 'object' && err.code === 'timeout') {
        void cancelAiCalls([callId]);
      }
      throw err;
    } finally {
      activeAiCalls.delete(callId);
      if (idleTimer !== null) window.clearTimeout(idleTimer);
      offAiProgress(callId);
    }
  }

  /**
   * Ask the host page to save a file (the sandbox cannot trigger downloads itself).
   * mimeType is optional; when omitted the host defaults to text/plain.
   */
  async function download({ filename, mimeType, contentBase64 }) {
    const params = { filename, contentBase64 };
    if (mimeType) params.mimeType = mimeType;
    return rpc('host.download', params, 30000);
  }

  /**
   * Probe the cross-plugin interfaces declared in this plugin's consumes / optionalConsumes.
   * items only ever contains declared entries; `available` collapses every failure mode
   * (not installed / disabled / not enabled in this project / missing export / mode drift).
   */
  async function listAvailable(pluginId, timeoutMs = 15000) {
    const res = await rpc('host.plugin.listAvailable', pluginId ? { pluginId } : {}, timeoutMs);
    return Array.isArray(res && res.items) ? res.items : [];
  }

  /**
   * Call another plugin's exported interface (docs/PLUGIN-INTEROP-CONTRACT.md). The call must be
   * declared in consumes / optionalConsumes; the host forwards the payload to the target worker
   * with a normalized error for business failures (err.code = plugin_interop_*).
   */
  async function pluginCall(pluginId, exportName, payload = {}, timeoutMs = 20000) {
    return rpc('host.plugin.call', { pluginId, export: exportName, payload }, timeoutMs);
  }

  async function downloadFile({ filename, mimeType = 'text/plain', content, contentBase64 }) {
    const payload = { filename, mimeType };
    if (typeof content === 'string') payload.content = content;
    else if (typeof contentBase64 === 'string') payload.contentBase64 = contentBase64;
    else throw new Error('downloadFile requires content or contentBase64');
    return rpc('host.download', payload, 60000);
  }

  function uint8ChunksToBase64(chunks) {
    let total = 0;
    for (const chunk of chunks) total += chunk.length;
    const merged = new Uint8Array(total);
    let offset = 0;
    for (const chunk of chunks) {
      merged.set(chunk, offset);
      offset += chunk.length;
    }
    const parts = [];
    const step = 0x8000;
    for (let i = 0; i < merged.length; i += step) {
      parts.push(String.fromCharCode.apply(null, merged.subarray(i, i + step)));
    }
    return window.btoa(parts.join(''));
  }

  const DOWNLOAD_MIME_BY_EXT = {
    txt: 'text/plain',
    log: 'text/plain',
    csv: 'text/csv',
    md: 'text/markdown',
    markdown: 'text/markdown',
    html: 'text/html',
    htm: 'text/html',
    json: 'application/json',
    xml: 'application/xml',
    pdf: 'application/pdf',
    zip: 'application/zip',
    xls: 'application/vnd.ms-excel',
    xlsx: 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    docx: 'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
  };

  function inferDownloadMime(filename) {
    const clean = String(filename || '').trim().toLowerCase();
    const dot = clean.lastIndexOf('.');
    if (dot <= 0 || dot === clean.length - 1) return '';
    return DOWNLOAD_MIME_BY_EXT[clean.slice(dot + 1)] || '';
  }

  async function downloadDocumentOriginal(documentId, versionId) {
    const chunks = [];
    let offset = 0;
    let filename = 'document';
    let guard = 0;
    while (guard < 200) {
      guard += 1;
      const res = await invoke('documents/download', 'GET', {
        documentId, versionId: versionId || undefined, offset, chunkBytes: 384 * 1024,
      });
      filename = res.filename || filename;
      const b64 = String(res.dataBase64 || '');
      if (b64) {
        const bin = window.atob(b64);
        const bytes = new Uint8Array(bin.length);
        for (let i = 0; i < bin.length; i += 1) bytes[i] = bin.charCodeAt(i);
        chunks.push(bytes);
      }
      if (res.eof || !res.chunkBytes) break;
      offset = Number(res.nextOffset || offset + res.chunkBytes);
    }
    const inferredMime = inferDownloadMime(filename);
    if (inferredMime) {
      await downloadFile({ filename, mimeType: inferredMime, contentBase64: uint8ChunksToBase64(chunks) });
      return;
    }
    const blob = new Blob(chunks, { type: 'application/octet-stream' });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    a.remove();
    window.setTimeout(() => URL.revokeObjectURL(url), 1000);
  }

  const mediaUrlCache = new Map();

  async function loadMediaUrl(sha256) {
    const clean = String(sha256 || '').trim().toLowerCase();
    if (!/^[0-9a-f]{64}$/.test(clean)) throw new Error('Invalid media id');
    if (mediaUrlCache.has(clean)) return mediaUrlCache.get(clean);
    const task = (async () => {
      const chunks = [];
      let offset = 0;
      let mimeType = 'image/png';
      let guard = 0;
      while (guard < 40) {
        guard += 1;
        const res = await invoke('documents/media', 'GET', { sha256: clean, offset, chunkBytes: 384 * 1024 });
        if (res.mimeType) mimeType = res.mimeType;
        const b64 = String(res.dataBase64 || '');
        if (b64) {
          const bin = window.atob(b64);
          const bytes = new Uint8Array(bin.length);
          for (let i = 0; i < bin.length; i += 1) bytes[i] = bin.charCodeAt(i);
          chunks.push(bytes);
        }
        if (res.eof || !res.chunkBytes) break;
        offset = Number(res.nextOffset || offset + res.chunkBytes);
      }
      const blob = new Blob(chunks, { type: mimeType });
      return URL.createObjectURL(blob);
    })();
    mediaUrlCache.set(clean, task);
    task.catch(() => mediaUrlCache.delete(clean));
    return task;
  }

  async function getProjectChangeset({ versionId, base = '', refresh = false } = {}) {
    return rpc('host.project.changeset', {
      versionId: String(versionId || '').trim(),
      base: String(base || '').trim() || undefined,
      refresh: Boolean(refresh),
    }, 60000);
  }

  async function getProjectChangeDoc({ versionId, base, lang = 'zh', generate = false, regenerate = false } = {}) {
    return rpc('host.project.changeDoc', {
      versionId: String(versionId || '').trim(),
      base: String(base || '').trim(),
      lang: lang === 'en' ? 'en' : 'zh',
      generate: Boolean(generate),
      regenerate: Boolean(regenerate),
    }, 120000);
  }

  /** Navigate to another plugin page; parameters ride host.context.navigation. */
  async function navigateToPlugin(pluginId, query = {}, timeoutMs = 15000) {
    return rpc('host.navigate', { pluginId, query }, timeoutMs);
  }

  /** Hand a prefilled prompt to the host chat (requires host.openChat in apiAllowlist). */
  async function openChat({ prompt, autoSend = true, title, tools, ref } = {}, timeoutMs = 15000) {
    const payload = { prompt, autoSend };
    if (typeof title === 'string' && title.trim()) payload.title = title.trim();
    if (Array.isArray(tools) && tools.length) payload.tools = tools;
    if (typeof ref === 'string' && ref.trim()) payload.ref = ref.trim();
    return rpc('host.openChat', payload, timeoutMs);
  }

  /** Focus the chat session created for a split handoff (requires host.openChatSession). */
  async function openChatSession(handoffId, timeoutMs = 15000) {
    return rpc('host.openChatSession', { handoffId }, timeoutMs);
  }

  function reportHeight(height) {
    const h = Math.max(140, Math.min(2400, Math.ceil(Number(height) || 200)));
    const payload = { v: 2, kind: 'resize', height: h };
    if (port) {
      port.postMessage(payload);
    } else {
      window.parent.postMessage(payload, '*');
    }
  }

  function startHandshake() {
    window.parent.postMessage({ v: 2, kind: 'ready' }, '*');
  }

  function onTheme(fn) {
    themeListeners.add(fn);
    return () => themeListeners.delete(fn);
  }

  function onContextChanged(fn) {
    contextListeners.add(fn);
    return () => contextListeners.delete(fn);
  }

  /** fn({ slot, size }) — the host pushes the overview card's current size; it is fixed-canvas. */
  function onSlot(fn) {
    slotListeners.add(fn);
    return () => slotListeners.delete(fn);
  }

  /**
   * fn({ pluginId, reason }) — the host says this plugin's data changed (e.g. AI tools wrote
   * requirements); listeners should silently re-fetch. Weak notice: a lost event is not replayed.
   */
  function onDataChanged(fn) {
    dataListeners.add(fn);
    return () => dataListeners.delete(fn);
  }

  function getContext() {
    return lastContext;
  }

  function utf8ToBase64(text) {
    const bytes = new TextEncoder().encode(String(text ?? ''));
    let binary = '';
    const CHUNK = 0x8000;
    for (let i = 0; i < bytes.length; i += CHUNK) {
      binary += String.fromCharCode.apply(null, bytes.subarray(i, i + CHUNK));
    }
    return window.btoa(binary);
  }

  window.PLUGIN_BRIDGE = {
    startHandshake,
    rpc,
    invoke,
    aiComplete,
    cancelAiCalls,
    download,
    downloadFile,
    downloadDocumentOriginal,
    loadMediaUrl,
    listAvailable,
    pluginCall,
    navigateToPlugin,
    openChat,
    openChatSession,
    getProjectChangeset,
    getProjectChangeDoc,
    reportHeight,
    onTheme,
    onContextChanged,
    onSlot,
    onSlotChanged: onSlot,
    onDataChanged,
    getContext,
    utf8ToBase64,
  };
  // Compatibility name used by the legacy requirements controller and its unit tests.
  window.REQ_BRIDGE = window.PLUGIN_BRIDGE;
})();
