import assert from 'node:assert/strict';
import test from 'node:test';
import { formatCompactCount, formatTokenUsage } from '../src/lib/format.ts';

test('formatCompactCount formats invalid, small, and auto-carried compact units', () => {
  assert.equal(formatCompactCount(Number.NaN), '0');
  assert.equal(formatCompactCount(Number.POSITIVE_INFINITY), '0');
  assert.equal(formatCompactCount(-42), '0');
  assert.equal(formatCompactCount(0), '0');
  assert.equal(formatCompactCount(1), '1');
  assert.equal(formatCompactCount(523), '523');
  assert.equal(formatCompactCount(999), '999');

  assert.equal(formatCompactCount(1_000), '1K');
  assert.equal(formatCompactCount(1_049), '1K');
  assert.equal(formatCompactCount(1_050), '1.1K');
  assert.equal(formatCompactCount(19_077), '19.1K');
  assert.equal(formatCompactCount(99_949), '99.9K');
  assert.equal(formatCompactCount(99_950), '100K');
  assert.equal(formatCompactCount(999_949), '999.9K');
  // 999,950 rounds up to 1000.0K -> must auto-carry to 1M instead of rendering "1000K".
  assert.equal(formatCompactCount(999_950), '1M');
  assert.equal(formatCompactCount(999_999), '1M');

  assert.equal(formatCompactCount(1_000_000), '1M');
  assert.equal(formatCompactCount(1_280_000), '1.3M');
  assert.equal(formatCompactCount(999_949_999), '999.9M');
  assert.equal(formatCompactCount(999_950_000), '1B');

  assert.equal(formatCompactCount(1_234_567_890), '1.2B');
  assert.equal(formatCompactCount(999_950_000_000), '1T');
  assert.equal(formatCompactCount(1_500_000_000_000), '1.5T');
});

test('formatTokenUsage returns compact label and exact tooltip when scaled', () => {
  assert.equal(formatTokenUsage(undefined), null);
  assert.equal(formatTokenUsage(null), null);
  assert.equal(formatTokenUsage(0), null);
  assert.equal(formatTokenUsage(-10), null);
  assert.equal(formatTokenUsage('not-a-number'), null);

  assert.deepEqual(formatTokenUsage(1), { label: '1 token', title: undefined });
  assert.deepEqual(formatTokenUsage(523), { label: '523 tokens', title: undefined });
  assert.deepEqual(formatTokenUsage(999), { label: '999 tokens', title: undefined });

  const scaledK = formatTokenUsage(19_077);
  assert.equal(scaledK?.label, '19.1K tokens');
  assert.equal(scaledK?.title, `${(19_077).toLocaleString()} tokens`);

  const scaledM = formatTokenUsage(1_280_000);
  assert.equal(scaledM?.label, '1.3M tokens');
  assert.equal(scaledM?.title, `${(1_280_000).toLocaleString()} tokens`);
});
