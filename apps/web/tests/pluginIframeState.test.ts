import assert from 'node:assert/strict';
import test from 'node:test';
import {
  ASSET_TOKEN_PROACTIVE_LEAD_MS,
  ASSET_TOKEN_REFRESH_MARGIN_MS,
  computeNextRefreshStep,
  isLocalPluginAssetUrl,
  isTokenNearExpiry,
  parseSignedAssetExpiryMs,
  shouldRotateReadyFrame,
  stripSignedAssetToken,
} from '../src/host/pluginIframeState.ts';

function signedUrl(expSec: number, tag = 'sig1'): string {
  return `/api/v1/plugin-assets/s/${expSec}.claims.${tag}/com.acme.board/1.0.0/index.html`;
}

test('shouldRotateReadyFrame adopts fresher signed URL even before 60s expiry window', () => {
  const nowMs = 1_700_000_000_000;
  const currentExpSec = Math.floor((nowMs + 10 * 60_000) / 1000); // 10 min left (>5m proactive lead)
  const nextExpSec = Math.floor((nowMs + 25 * 60_000) / 1000); // fresher bucket
  const currentSrc = signedUrl(currentExpSec, 'sig1');
  const nextSrc = signedUrl(nextExpSec, 'sig2');

  // Even when bridgeToken is identical, a fresher signed asset bucket MUST rotate ready frame.
  assert.equal(
    shouldRotateReadyFrame({
      currentSrc,
      nextSrc,
      currentBridgeToken: 'tok-same',
      nextBridgeToken: 'tok-same',
      nowMs,
    }),
    true,
  );

  // Same URL + same bridgeToken stays idle without pointless reload.
  assert.equal(
    shouldRotateReadyFrame({
      currentSrc,
      nextSrc: currentSrc,
      currentBridgeToken: 'tok-same',
      nextBridgeToken: 'tok-same',
      nowMs,
    }),
    false,
  );

  // Rotated bridgeToken always rotates ready frame even if asset URL stayed in same bucket.
  assert.equal(
    shouldRotateReadyFrame({
      currentSrc,
      nextSrc: currentSrc,
      currentBridgeToken: 'tok-old',
      nextBridgeToken: 'tok-new',
      nowMs,
    }),
    true,
  );

  // Different plugin asset identity never counts as ready-frame rotation.
  assert.equal(
    shouldRotateReadyFrame({
      currentSrc,
      nextSrc: '/api/v1/plugin-assets/s/1700001500.c.s/com.acme.other/1.0.0/index.html',
      currentBridgeToken: 'tok-old',
      nextBridgeToken: 'tok-new',
      nowMs,
    }),
    false,
  );
});

test('computeNextRefreshStep covers proactive 5m trigger and 60s expiry guard interval', () => {
  const expSec = 1_700_001_800;
  const expMs = expSec * 1000;
  const src = signedUrl(expSec);

  assert.equal(parseSignedAssetExpiryMs(src), expMs);
  assert.equal(
    stripSignedAssetToken(src),
    '/api/v1/plugin-assets/com.acme.board/1.0.0/index.html',
  );

  // 10 min before exp -> schedule proactive composition refresh at exp - 5m.
  const far = computeNextRefreshStep({ activeSrc: src, nowMs: expMs - 10 * 60_000 });
  assert.deepEqual(far, {
    action: 'wait_proactive',
    delayMs: 10 * 60_000 - ASSET_TOKEN_PROACTIVE_LEAD_MS,
  });

  // 3 min before exp (after proactive lead, before 60s expiry margin) -> schedule guard at exp - 60s.
  const mid = computeNextRefreshStep({ activeSrc: src, nowMs: expMs - 3 * 60_000 });
  assert.deepEqual(mid, {
    action: 'wait_expiry_guard',
    delayMs: 3 * 60_000 - ASSET_TOKEN_REFRESH_MARGIN_MS,
  });

  // Within 60s of expiry -> expire_now immediately.
  const near = computeNextRefreshStep({ activeSrc: src, nowMs: expMs - 30_000 });
  assert.deepEqual(near, { action: 'expire_now', delayMs: 0 });
  assert.equal(isTokenNearExpiry(src, ASSET_TOKEN_REFRESH_MARGIN_MS, expMs - 30_000), true);

  // Unsigned external URL has no refresh timer.
  assert.equal(computeNextRefreshStep({ activeSrc: 'https://example.com/plugin', nowMs: expMs }), null);
});

test('isLocalPluginAssetUrl validates local prefixes and blocks traversal/external entries', () => {
  assert.equal(isLocalPluginAssetUrl('/api/v1/plugin-assets/s/1700001800.a.b/com.a.b/1.0.0/index.html'), true);
  assert.equal(isLocalPluginAssetUrl('/api/v1/plugin-assets/com.a.b/1.0.0/index.html'), true);
  assert.equal(isLocalPluginAssetUrl('/api/v1/plugin-assets/com.a.b/../../meta.json'), false);
  assert.equal(isLocalPluginAssetUrl('/api/v1/plugin-assets/com.a.b/%2e%2e/meta.json'), false);
  assert.equal(isLocalPluginAssetUrl('/api/v1/plugin-assets/com.a.b\\index.html'), false);
  assert.equal(isLocalPluginAssetUrl('https://evil.example/plugin.html'), false);
});
