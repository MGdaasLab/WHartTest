const HOST_ORIGIN = 'https://console.wharttest.local';
let bridgePort = null;
let bridgeToken = null;

function applyTheme(msg) {
  if (msg && (msg.v === 1 || msg.v === 2) && msg.kind === 'theme') {
    document.body.style.color = (msg.tokens && msg.tokens['--text-1']) || '#1d2a3a';
  }
}

window.addEventListener('message', (event) => {
  if (event.origin !== HOST_ORIGIN) return;
  const msg = event.data;
  if (!msg || (msg.v !== 1 && msg.v !== 2)) return;

  if (msg.v === 2 && msg.kind === 'bridge.init' && typeof msg.token === 'string' && !bridgePort) {
    bridgeToken = msg.token;
    bridgePort = (event.ports && event.ports[0]) || null;
    if (bridgePort) {
      bridgePort.onmessage = (portEvent) => applyTheme(portEvent.data);
      if (typeof bridgePort.start === 'function') bridgePort.start();
    }
    return;
  }

  applyTheme(msg);
});

function signalReady() {
  window.parent.postMessage({ v: 2, kind: 'ready' }, HOST_ORIGIN);
}

// 宿主在首次 load 事件后才接受 ready 并通过 v:2 bridge.init 下发 MessagePort 与一次性会话令牌；
// 外部 URL（http/https）不开放宿主 RPC，只接收 theme 同步。
if (document.readyState === 'complete') {
  signalReady();
} else {
  window.addEventListener('load', signalReady, { once: true });
}
