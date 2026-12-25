import assert from 'node:assert/strict';
import test from 'node:test';
import {
  computePinScroll,
  createStickyScrollState,
  onContainerScroll,
  onForcePin,
  onUserDownwardIntent,
  onUserUpwardIntent,
} from '../src/pages/chat/chatAutoScroll.ts';

test('gentle upward trackpad scroll inside old 32px gravity well immediately disengages auto-scroll', () => {
  let state = createStickyScrollState(true);

  // Streaming pins container to bottom (scrollHeight=2000, clientHeight=600 -> max=1400)
  let pin = computePinScroll(state, { scrollTop: 1360, scrollHeight: 2000, clientHeight: 600 });
  assert.equal(pin.shouldScroll, true);
  assert.equal(pin.targetTop, 1400);
  state = pin.nextState;

  // Browser delivers async scroll event for our programmatic pin
  state = onContainerScroll(state, { scrollTop: 1400, scrollHeight: 2000, clientHeight: 600 });
  assert.equal(state.sticky, true);

  // User rolls trackpad up slightly by only 8px (inside old 32px threshold!)
  state = onUserUpwardIntent(state);
  assert.equal(state.sticky, false);
  state = onContainerScroll(state, { scrollTop: 1392, scrollHeight: 2000, clientHeight: 600 });
  assert.equal(state.sticky, false);

  // Next streaming token arrives and grows scrollHeight -> MUST NOT snap back to bottom!
  pin = computePinScroll(state, { scrollTop: 1392, scrollHeight: 2060, clientHeight: 600 });
  assert.equal(pin.shouldScroll, false);
  assert.equal(pin.nextState.sticky, false);
});

test('stale async scroll event from previous programmatic pin cannot undo user upward wheel intent', () => {
  let state = createStickyScrollState(true);

  // t=0: programmatic pin to 1400
  const pin = computePinScroll(state, { scrollTop: 1320, scrollHeight: 2000, clientHeight: 600 });
  state = pin.nextState;

  // t=5: user scrolls wheel UP before browser fires async scroll event for t=0
  state = onUserUpwardIntent(state);
  assert.equal(state.sticky, false);

  // t=8: stale scroll event arrives still at scrollTop=1400 (distanceToBottom=0)
  state = onContainerScroll(state, { scrollTop: 1400, scrollHeight: 2000, clientHeight: 600 });
  assert.equal(state.sticky, false);

  // Next streaming delta does NOT yank back to bottom
  const nextPin = computePinScroll(state, { scrollTop: 1400, scrollHeight: 2100, clientHeight: 600 });
  assert.equal(nextPin.shouldScroll, false);
});

test('dragging scrollbar thumb upward even 5px without wheel event immediately disengages auto-scroll', () => {
  let state = createStickyScrollState(true);
  state = computePinScroll(state, { scrollTop: 0, scrollHeight: 1600, clientHeight: 600 }).nextState;
  state = onContainerScroll(state, { scrollTop: 1000, scrollHeight: 1600, clientHeight: 600 });
  assert.equal(state.sticky, true);

  // User drags scrollbar thumb upward 5px (no wheel event)
  state = onContainerScroll(state, { scrollTop: 995, scrollHeight: 1600, clientHeight: 600 });
  assert.equal(state.sticky, false);

  const pin = computePinScroll(state, { scrollTop: 995, scrollHeight: 1700, clientHeight: 600 });
  assert.equal(pin.shouldScroll, false);
});

test('scrolling back down into bottom zone re-engages auto-scroll', () => {
  let state = createStickyScrollState(true);
  state = onContainerScroll(state, { scrollTop: 1000, scrollHeight: 1600, clientHeight: 600 });
  state = onUserUpwardIntent(state);
  state = onContainerScroll(state, { scrollTop: 400, scrollHeight: 1600, clientHeight: 600 });
  assert.equal(state.sticky, false);

  // User scrolls downward partway (still far from bottom)
  state = onContainerScroll(state, { scrollTop: 800, scrollHeight: 1600, clientHeight: 600 });
  assert.equal(state.sticky, false);

  // User scrolls downward into bottom zone (within 16px)
  state = onContainerScroll(state, { scrollTop: 990, scrollHeight: 1600, clientHeight: 600 });
  assert.equal(state.sticky, true);

  const pin = computePinScroll(state, { scrollTop: 990, scrollHeight: 1720, clientHeight: 600 });
  assert.equal(pin.shouldScroll, true);
  assert.equal(pin.targetTop, 1120);
});

test('collapsing thinking block shrinks scrollHeight without falsely breaking sticky follow', () => {
  let state = createStickyScrollState(true);
  state = computePinScroll(state, { scrollTop: 0, scrollHeight: 1800, clientHeight: 600 }).nextState;
  state = onContainerScroll(state, { scrollTop: 1200, scrollHeight: 1800, clientHeight: 600 });
  assert.equal(state.sticky, true);

  // Thinking block collapses (-240px): browser clamps scrollTop from 1200 to 960
  state = onContainerScroll(state, { scrollTop: 960, scrollHeight: 1560, clientHeight: 600 });
  assert.equal(state.sticky, true);

  // Main content begins streaming -> stays pinned to bottom
  const pin = computePinScroll(state, { scrollTop: 960, scrollHeight: 1640, clientHeight: 600 });
  assert.equal(pin.shouldScroll, true);
  assert.equal(pin.targetTop, 1040);
});

test('downward wheel intent at bottom and explicit forcePin resume following', () => {
  let state = createStickyScrollState(true);
  state = onContainerScroll(state, { scrollTop: 1000, scrollHeight: 1600, clientHeight: 600 });
  state = onUserUpwardIntent(state);
  assert.equal(state.sticky, false);

  // Downward wheel while still at bottom re-attaches cleanly
  state = onUserDownwardIntent(state, { scrollTop: 1000, scrollHeight: 1600, clientHeight: 600 });
  assert.equal(state.sticky, true);

  // Explicit forcePin (e.g. switching session or starting new send turn) restores sticky even from top
  state = onUserUpwardIntent(state);
  state = onContainerScroll(state, { scrollTop: 50, scrollHeight: 1600, clientHeight: 600 });
  assert.equal(state.sticky, false);
  state = onForcePin(state);
  assert.equal(state.sticky, true);
});
