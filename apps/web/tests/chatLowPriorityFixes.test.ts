import assert from 'node:assert/strict';
import test from 'node:test';

import {
  computeCalibratedRemainingSeconds,
  computeServerClockOffsetMs,
  formatCountdown,
  recordServerClockSample,
  recordSessionClockSamples,
  resetServerClockOffsetForTests,
  resolveCardClockOffsetMs,
} from '../src/pages/chat/approvalClock.ts';
import {
  resolveSessionDetailBuilderSync,
  stripPluginBuilderQueryParams,
} from '../src/pages/chat/chatSessionSync.ts';
import {
  THINKING_LEVEL_LABELS,
  THINKING_LEVEL_LABELS_EN,
} from '../src/pages/chat/thinkingLevels.ts';

const EXPECTED_REASONING_LEVELS = [
  'off',
  'minimal',
  'low',
  'medium',
  'high',
  'xhigh',
  'max',
] as const;

test('WHTEST-529: full chat and quick chat provide Chinese and English labels for all reasoning levels including max', () => {
  assert.equal(THINKING_LEVEL_LABELS.max, '最高');
  assert.equal(THINKING_LEVEL_LABELS_EN.max, 'Max');

  for (const level of EXPECTED_REASONING_LEVELS) {
    assert.ok(THINKING_LEVEL_LABELS[level], `missing zh label for ${level}`);
    assert.notEqual(THINKING_LEVEL_LABELS[level], level, `zh label fell back to raw key ${level}`);
    assert.ok(THINKING_LEVEL_LABELS_EN[level], `missing en label for ${level}`);
    assert.notEqual(THINKING_LEVEL_LABELS_EN[level], level, `en label fell back to raw key ${level}`);
  }
});

test('WHTEST-524: clock skew calibration prevents false immediate expiry when client clock is ahead or behind server', () => {
  resetServerClockOffsetForTests();

  const serverBaseMs = Date.parse('2026-11-29T10:00:00.000Z');
  const serverNowIso = new Date(serverBaseMs).toISOString();
  const expiresAtIso = new Date(serverBaseMs + 300_000).toISOString();

  // Client local clock is +10 minutes fast (exceeding 5-minute TTL!)
  const fastClientNowMs = serverBaseMs + 600_000;
  const offsetFast = computeServerClockOffsetMs(
    { serverNow: serverNowIso, expiresAt: expiresAtIso },
    fastClientNowMs,
  );
  assert.equal(offsetFast, -600_000);

  const card = {
    status: 'pending_approval',
    approvalId: 'apr-skew-fast',
    serverNow: serverNowIso,
    expiresAt: expiresAtIso,
  };

  // Without calibration, fast client would compute 0s; with calibration, full 300s (05:00) remains
  assert.equal(computeCalibratedRemainingSeconds(card, fastClientNowMs, 0), 0);
  const remAtReceipt = computeCalibratedRemainingSeconds(card, fastClientNowMs, offsetFast);
  assert.equal(remAtReceipt, 300);
  assert.equal(formatCountdown(remAtReceipt ?? 0), '05:00');

  // Record sample at receipt and verify countdown ticks down monotonically as local clock advances
  recordServerClockSample(card, fastClientNowMs);
  assert.equal(
    computeCalibratedRemainingSeconds(
      card,
      fastClientNowMs + 60_000,
      resolveCardClockOffsetMs(card, fastClientNowMs + 60_000),
    ),
    240,
  );
  assert.equal(
    computeCalibratedRemainingSeconds(
      card,
      fastClientNowMs + 300_000,
      resolveCardClockOffsetMs(card, fastClientNowMs + 300_000),
    ),
    0,
  );

  // Client local clock is -10 minutes slow: starts at 300s (not 900s) and hits 0s after 300s
  resetServerClockOffsetForTests();
  const slowClientNowMs = serverBaseMs - 600_000;
  recordSessionClockSamples(
    {
      serverNow: serverNowIso,
      messages: [{ toolCalls: [card] }],
    },
    slowClientNowMs,
  );
  const slowOffset = resolveCardClockOffsetMs(card, slowClientNowMs);
  assert.equal(slowOffset, 600_000);
  assert.equal(computeCalibratedRemainingSeconds(card, slowClientNowMs, slowOffset), 300);
  assert.equal(computeCalibratedRemainingSeconds(card, slowClientNowMs + 300_000, slowOffset), 0);

  // Fallback via `remainingSeconds` when `serverNow` is omitted
  resetServerClockOffsetForTests();
  const remOnlyOffset = computeServerClockOffsetMs(
    { expiresAt: expiresAtIso, remainingSeconds: 180 },
    fastClientNowMs,
  );
  assert.equal(
    computeCalibratedRemainingSeconds(
      { status: 'pending_approval', approvalId: 'apr-rem-only', expiresAt: expiresAtIso },
      fastClientNowMs,
      remOnlyOffset,
    ),
    180,
  );

  // Backwards compatibility: legacy card without `serverNow` or `remainingSeconds` falls back to offset 0
  resetServerClockOffsetForTests();
  const legacyCard = {
    status: 'pending_approval',
    approvalId: 'apr-legacy',
    expiresAt: new Date(serverBaseMs + 120_000).toISOString(),
  };
  assert.equal(resolveCardClockOffsetMs(legacyCard, serverBaseMs), 0);
  assert.equal(computeCalibratedRemainingSeconds(legacyCard, serverBaseMs, 0), 120);

  resetServerClockOffsetForTests();
});

test('WHTEST-523: URL pluginBuilder=1 deep link into an unsent session is not overwritten by initial detail sync', () => {
  // 1. Entering `sess-1` from QuickChat with `pluginBuilder=1` while `detail.pluginBuilderMode` is still undefined/false
  const initialDeepLinkSync = resolveSessionDetailBuilderSync({
    canPluginBuilder: true,
    suppressAutoSelect: false,
    currentPluginBuilderMode: true,
    detailId: 'sess-1',
    detailPluginBuilderMode: undefined,
    requestedPluginBuilderSessionId: 'sess-1',
  });
  assert.deepEqual(initialDeepLinkSync, {
    pluginBuilderMode: true,
    preserveBuilderOverride: true,
  });

  // 2. Switching to a different session `sess-2` afterwards syncs `sess-2`'s server-stored mode normally
  const otherSessionSync = resolveSessionDetailBuilderSync({
    canPluginBuilder: true,
    suppressAutoSelect: false,
    currentPluginBuilderMode: true,
    detailId: 'sess-2',
    detailPluginBuilderMode: false,
    requestedPluginBuilderSessionId: null,
  });
  assert.deepEqual(otherSessionSync, {
    pluginBuilderMode: false,
    preserveBuilderOverride: false,
  });

  // 3. Fail-closed when user lacks `plugin.manage` (`canPluginBuilder === false`)
  const unauthorizedSync = resolveSessionDetailBuilderSync({
    canPluginBuilder: false,
    suppressAutoSelect: false,
    currentPluginBuilderMode: true,
    detailId: 'sess-1',
    detailPluginBuilderMode: true,
    requestedPluginBuilderSessionId: 'sess-1',
  });
  assert.deepEqual(unauthorizedSync, {
    pluginBuilderMode: false,
    preserveBuilderOverride: false,
  });
});

test('WHTEST-651: stripPluginBuilderQueryParams clears builder params via router and revisit does not override manual off', () => {
  assert.equal(
    stripPluginBuilderQueryParams('/app/chat?pluginBuilder=1&pluginId=demo-plugin&session=sess-1'),
    '/app/chat?session=sess-1',
  );
  assert.equal(
    stripPluginBuilderQueryParams('/app/chat?pluginBuilder=1'),
    '/app/chat',
  );
  assert.equal(
    stripPluginBuilderQueryParams('/app/projects/p1/chat?pluginBuilder=1&tab=main'),
    '/app/projects/p1/chat?tab=main',
  );
  assert.equal(
    stripPluginBuilderQueryParams('/app/chat?session=sess-1'),
    '/app/chat?session=sess-1',
  );

  // Initial sync consumes one-shot ref; after manual toggle off and switching sess-1 -> sess-2 -> sess-1,
  // detail sync must follow server state (false) rather than re-enabling builder mode.
  const firstSync = resolveSessionDetailBuilderSync({
    canPluginBuilder: true,
    suppressAutoSelect: false,
    currentPluginBuilderMode: true,
    detailId: 'sess-1',
    detailPluginBuilderMode: false,
    requestedPluginBuilderSessionId: 'sess-1',
  });
  assert.equal(firstSync.pluginBuilderMode, true);
  assert.equal(firstSync.preserveBuilderOverride, true);

  const revisitSync = resolveSessionDetailBuilderSync({
    canPluginBuilder: true,
    suppressAutoSelect: false,
    currentPluginBuilderMode: false,
    detailId: 'sess-1',
    detailPluginBuilderMode: false,
    requestedPluginBuilderSessionId: null,
  });
  assert.deepEqual(revisitSync, {
    pluginBuilderMode: false,
    preserveBuilderOverride: false,
  });
});
