import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import {
  ASSET_TOKEN_PROACTIVE_LEAD_MS,
  buildDraftPreviewUnavailableError,
  computeNextRefreshStep,
  isDraftBridgeBasePath,
  mergeDraftLiveTokens,
  resolveIframeSessionRefreshResult,
  shouldRotateReadyFrame,
} from '../src/host/pluginIframeState.ts';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const webSrc = path.resolve(__dirname, '../src');

function draftPreviewUrl(expSec: number, sig = 'sig1', draftId = 'draft-abc12345'): string {
  return `/api/v1/plugin-studio/drafts/s/${expSec}.${sig}/${draftId}/ui/index.html`;
}

test('WHTEST-513: mergeDraftLiveTokens keeps healthy initial token on passive mount sync to avoid ready-frame flicker', () => {
  const nowMs = 1_700_000_000_000;
  const freshExpSec = Math.floor((nowMs + 19 * 60_000) / 1000); // 19m remaining (>5m proactive lead)
  const oneSecNewerExp = freshExpSec + 1;

  const initialUrl = draftPreviewUrl(freshExpSec, 'sigA');
  const initialTok = `${freshExpSec}.bridgeA`;
  const mountUrl = draftPreviewUrl(oneSecNewerExp, 'sigB');
  const mountTok = `${oneSecNewerExp}.bridgeB`;

  const passiveMerged = mergeDraftLiveTokens({
    currentPreviewUrl: initialUrl,
    currentBridgeToken: initialTok,
    incomingPreviewUrl: mountUrl,
    incomingBridgeToken: mountTok,
    forceRenew: false,
    nowMs,
  });
  assert.deepEqual(passiveMerged, {
    previewUrl: initialUrl,
    bridgeToken: initialTok,
  });
});

test('WHTEST-513: mergeDraftLiveTokens renews expired or near-expiry draft tokens on both passive and forced renewal', () => {
  const nowMs = 1_700_000_000_000;
  const nearExpSec = Math.floor((nowMs + 4 * 60_000) / 1000); // 4m remaining (<= 5m proactive lead)
  const renewedExpSec = Math.floor((nowMs + 20 * 60_000) / 1000);

  const oldUrl = draftPreviewUrl(nearExpSec, 'oldSig');
  const oldTok = `${nearExpSec}.oldBridge`;
  const renewedUrl = draftPreviewUrl(renewedExpSec, 'newSig');
  const renewedTok = `${renewedExpSec}.newBridge`;

  // 1) Passive sync when reopening historical or near-expiry message adopts renewed tokens
  assert.deepEqual(
    mergeDraftLiveTokens({
      currentPreviewUrl: oldUrl,
      currentBridgeToken: oldTok,
      incomingPreviewUrl: renewedUrl,
      incomingBridgeToken: renewedTok,
      forceRenew: false,
      nowMs,
    }),
    {
      previewUrl: renewedUrl,
      bridgeToken: renewedTok,
    },
  );

  // 2) Proactive timer at exp - 5m triggers forced renewal on long-lived mounted card
  const initialExpSec = Math.floor((nowMs + 20 * 60_000) / 1000);
  const initialUrl = draftPreviewUrl(initialExpSec, 'initSig');
  const initialTok = `${initialExpSec}.initBridge`;

  const step = computeNextRefreshStep({ activeSrc: initialUrl, nowMs });
  assert.deepEqual(step, {
    action: 'wait_proactive',
    delayMs: 20 * 60_000 - ASSET_TOKEN_PROACTIVE_LEAD_MS,
  });

  const proactiveNowMs = nowMs + step!.delayMs;
  const reissuedExpSec = Math.floor((proactiveNowMs + 20 * 60_000) / 1000);
  const reissuedUrl = draftPreviewUrl(reissuedExpSec, 'reissuedSig');
  const reissuedTok = `${reissuedExpSec}.reissuedBridge`;

  const forcedMerged = mergeDraftLiveTokens({
    currentPreviewUrl: initialUrl,
    currentBridgeToken: initialTok,
    incomingPreviewUrl: reissuedUrl,
    incomingBridgeToken: reissuedTok,
    forceRenew: true,
    nowMs: proactiveNowMs,
  });
  assert.deepEqual(forcedMerged, {
    previewUrl: reissuedUrl,
    bridgeToken: reissuedTok,
  });

  // Ready iframe rotates cleanly to the reissued draft preview URL and bridgeToken
  assert.equal(
    shouldRotateReadyFrame({
      currentSrc: initialUrl,
      nextSrc: forcedMerged.previewUrl,
      currentBridgeToken: initialTok,
      nextBridgeToken: forcedMerged.bridgeToken,
      nowMs: proactiveNowMs,
    }),
    true,
  );
});

test('WHTEST-513: resolveIframeSessionRefreshResult normalizes custom draft renewal payloads and boolean outcomes', () => {
  const fallbackSrc = draftPreviewUrl(1_700_000_100, 'old');
  const freshSrc = draftPreviewUrl(1_700_001_300, 'fresh');

  assert.deepEqual(
    resolveIframeSessionRefreshResult(
      { src: freshSrc, bridgeToken: '1700001300.tok' },
      fallbackSrc,
      '1700000100.oldtok',
    ),
    {
      ok: true,
      src: freshSrc,
      bridgeToken: '1700001300.tok',
    },
  );
  assert.deepEqual(resolveIframeSessionRefreshResult(true, fallbackSrc, 'tok-1'), {
    ok: true,
    src: fallbackSrc,
    bridgeToken: 'tok-1',
  });
  assert.deepEqual(resolveIframeSessionRefreshResult(null, fallbackSrc, 'tok-1'), {
    ok: false,
    src: fallbackSrc,
    bridgeToken: 'tok-1',
  });
  assert.deepEqual(resolveIframeSessionRefreshResult(false, fallbackSrc, 'tok-1'), {
    ok: false,
    src: fallbackSrc,
    bridgeToken: 'tok-1',
  });
});

test('WHTEST-512: draft preview bridge detection and bilingual plugin.invoke guidance', () => {
  assert.equal(isDraftBridgeBasePath('/api/v1/plugin-studio/drafts/draft-1234abcd/bridge'), true);
  assert.equal(isDraftBridgeBasePath('/api/v1/plugin-studio/drafts/draft-1234abcd/bridge/'), true);
  assert.equal(isDraftBridgeBasePath('/api/v1/plugins/custom.demo/bridge'), false);
  assert.equal(isDraftBridgeBasePath(undefined), false);

  const zhMsg = buildDraftPreviewUnavailableError('plugin.invoke', 'zh');
  const enMsg = buildDraftPreviewUnavailableError('plugin.invoke', 'en');
  assert.match(zhMsg, /plugin\.invoke/);
  assert.match(zhMsg, /安装并启用/);
  assert.match(enMsg, /plugin\.invoke/);
  assert.match(enMsg, /install and enable/i);
});

test('WHTEST-513 & WHTEST-512: PluginIframe and ChatPluginDraftCard wire onRefreshSession and draft invoke guard', () => {
  const iframeSrc = fs.readFileSync(path.join(webSrc, 'host/PluginIframe.tsx'), 'utf-8');
  const cardSrc = fs.readFileSync(path.join(webSrc, 'pages/chat/ChatPluginDraftCard.tsx'), 'utf-8');

  assert.match(iframeSrc, /onRefreshSession\?:\s*\(\)\s*=>\s*Promise</);
  assert.match(iframeSrc, /const customRefresh = onRefreshSessionRef\.current/);
  assert.match(iframeSrc, /isDraftBridgeBasePath\(bridgeRoot\)/);
  // Ready-frame rotation must not reset frameHeight to minHeight (avoids layout jump/flicker)
  assert.doesNotMatch(
    iframeSrc,
    /shouldRotateReadyFrame\([\s\S]{0,260}?setFrameHeight\(minHeight\)/,
  );

  assert.match(cardSrc, /onRefreshSession=\{canManage \? handleRefreshDraftSession : undefined\}/);
  assert.match(cardSrc, /syncDraftDetail\(true\)/);
});
