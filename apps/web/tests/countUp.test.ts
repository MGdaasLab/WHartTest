import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import {
  computeCountUpDuration,
  DEFAULT_COUNT_UP_DURATION_MS,
  easeOutCubic,
  interpolateCount,
  isReducedMotionPreferred,
  normalizeCountTarget,
  shouldAnimateCount,
} from '../src/lib/countUp.ts';

const webSrc = path.resolve(import.meta.dirname, '../src');

test('easeOutCubic stays bounded in [0, 1] with smooth ease-out deceleration', () => {
  assert.equal(easeOutCubic(-0.2), 0);
  assert.equal(easeOutCubic(0), 0);
  assert.equal(easeOutCubic(1), 1);
  assert.equal(easeOutCubic(1.5), 1);
  assert.equal(easeOutCubic(Number.NaN), 0);
  assert.ok(easeOutCubic(0.5) > 0.8);
  assert.ok(easeOutCubic(0.25) < easeOutCubic(0.5));
  assert.ok(easeOutCubic(0.5) < easeOutCubic(0.75));
});

test('shouldAnimateCount respects reduced motion and skips tiny or unchanged values', () => {
  assert.equal(shouldAnimateCount(0, 1200, true), false);
  assert.equal(shouldAnimateCount(0, 0, false), false);
  assert.equal(shouldAnimateCount(0, 1, false), false);
  assert.equal(shouldAnimateCount(42, 42, false), false);
  assert.equal(shouldAnimateCount(0, Number.NaN, false), false);

  assert.equal(shouldAnimateCount(0, 2, false), true);
  assert.equal(shouldAnimateCount(0, 143200, false), true);
  // Date-range switch down from 100K to 12K also transitions smoothly from old -> new
  assert.equal(shouldAnimateCount(100_000, 12_000, false), true);
  assert.equal(shouldAnimateCount(10, 0, false), true);
});

test('computeCountUpDuration tightens duration for small deltas and caps at maxDurationMs', () => {
  assert.equal(computeCountUpDuration(0, 3), 220);
  assert.equal(computeCountUpDuration(10, 15), 220);
  assert.equal(computeCountUpDuration(0, 18), 300);
  assert.equal(computeCountUpDuration(0, 1500), DEFAULT_COUNT_UP_DURATION_MS);
  assert.equal(computeCountUpDuration(0, 1500, 340), 340);
  assert.equal(computeCountUpDuration(0, 3, 180), 180);
});

test('interpolateCount transitions smoothly and lands accurately on the exact target', () => {
  const start = interpolateCount(0, 1000, 0, 420);
  assert.deepEqual(start, { value: 0, done: false });

  const mid = interpolateCount(0, 1000, 210, 420);
  assert.equal(mid.done, false);
  assert.ok(mid.value > 800 && mid.value < 1000);

  const down = interpolateCount(1000, 200, 210, 420);
  assert.equal(down.done, false);
  assert.ok(down.value > 200 && down.value < 400);

  const end = interpolateCount(0, 143200, 420, 420);
  assert.deepEqual(end, { value: 143200, done: true });

  const over = interpolateCount(0, 143200, 999, 420);
  assert.deepEqual(over, { value: 143200, done: true });

  assert.equal(normalizeCountTarget(Number.POSITIVE_INFINITY), 0);
  assert.equal(normalizeCountTarget(42), 42);
});

test('isReducedMotionPreferred defaults to static when window/matchMedia is absent', () => {
  assert.equal(isReducedMotionPreferred(), true);
});

test('Dashboard KPI cards, trend summary, and Project Overview base cards wire AnimatedNumber', () => {
  const countUpSrc = fs.readFileSync(path.join(webSrc, 'lib/countUp.ts'), 'utf8');
  const animatedSrc = fs.readFileSync(path.join(webSrc, 'host/AnimatedNumber.tsx'), 'utf8');
  const dashSections = fs.readFileSync(path.join(webSrc, 'pages/dashboard/Dashboard.sections.tsx'), 'utf8');
  const dashPage = fs.readFileSync(path.join(webSrc, 'pages/dashboard/DashboardPage.tsx'), 'utf8');
  const ovCards = fs.readFileSync(path.join(webSrc, 'pages/project/overview/OverviewPage.cards.tsx'), 'utf8');

  assert.match(countUpSrc, /prefers-reduced-motion:\s*no-preference/);
  assert.doesNotMatch(animatedSrc, /aria-live\s*=/);
  assert.match(dashSections, /<AnimatedNumber\s+value=\{data\.tokens\.total\}\s+format=\{formatCompactCount\}\s*\/>/);
  assert.match(dashSections, /<AnimatedNumber\s+value=\{data\.ai\.totalCalls\}\s+format=\{formatCompactCount\}\s*\/>/);
  assert.match(dashSections, /<AnimatedNumber\s+value=\{data\.toolCalls\.total\}\s+format=\{formatCompactCount\}\s*\/>/);
  assert.match(dashPage, /<AnimatedNumber\s+value=\{trendSum\}\s+format=\{formatCompactCount\}\s+durationMs=\{340\}\s*\/>/);
  assert.match(ovCards, /typeof value === 'number'\s*\?\s*<AnimatedNumber\s+value=\{value\}\s*\/>/);
  assert.match(ovCards, /<span className="ov-big-value">\s*<AnimatedNumber\s+value=\{total\}\s*\/>\s*<\/span>/);
});
