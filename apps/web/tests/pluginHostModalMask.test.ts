/**
 * T2 plugin modal regression: the plugin keeps its mask inside its iframe; the host must not add
 * another host mask. Only a maximized plugin modal may lift the iframe to the host viewport.
 */
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';

const src = readFileSync(new URL('../src/host/PluginIframe.tsx', import.meta.url), 'utf8');
const css = readFileSync(new URL('../src/styles/app.scss', import.meta.url), 'utf8');

test('plugin modal mask stays inside the iframe without a host mask', () => {
  assert.doesNotMatch(src, /hostModalMaskOpen/);
  assert.doesNotMatch(src, /plugin-frame-host-mask/);
  assert.doesNotMatch(src, /plugin-frame-shell--host-modal-open/);
  // host.modal.mask 升级为 open/width/expanded 三态（快捷对话层级/宽度参考）：
  // open 只标记插件内浮层，expanded 抬升以 open 为前提（插件侧契约 expanded = open && maximized）。
  assert.match(src, /const overlayOpen = Boolean\(params\.open\);/);
  assert.match(src, /setHostFrameExpanded\(overlayOpen && Boolean\(params\.expanded\)\);/);
  assert.match(src, /data-plugin-overlay-open=\{hostOverlayOpen \? 'true' : undefined\}/);
  assert.match(src, /data-plugin-overlay-width=\{hostOverlayWidth > 0 \? String\(hostOverlayWidth\) : undefined\}/);
  assert.doesNotMatch(css, /\.plugin-frame-host-mask/);
  assert.doesNotMatch(css, /\.plugin-frame-shell--host-modal-open/);
  assert.match(css, /\.plugin-frame-shell--host-fullscreen \{/);
  assert.match(css, /z-index: calc\(var\(--z-plugin-mask\) \+ 1\);/);
});

test('fullscreen state resets on frame transitions and internal navigation', () => {
  const transitionAt = src.indexOf('const transitionFrame');
  assert.ok(transitionAt > 0, 'transitionFrame must exist');
  const transitionBody = src.slice(transitionAt, src.indexOf('[closeBridgePort],', transitionAt));
  assert.match(transitionBody, /setHostFrameExpanded\(false\);/);

  const loadAt = src.indexOf('const handleFrameLoad');
  assert.ok(loadAt > 0, 'handleFrameLoad must exist');
  const revokeAt = src.indexOf("setRecoveryState('revoked')", loadAt);
  assert.ok(revokeAt > loadAt, 'internal navigation branch must revoke the bridge');
  const beforeRevoke = src.slice(loadAt, revokeAt);
  assert.match(beforeRevoke, /setHostFrameExpanded\(false\);/);
});
