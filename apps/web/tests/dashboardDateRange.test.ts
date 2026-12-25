import assert from 'node:assert/strict';
import test from 'node:test';
import {
  buildPresetDateFilter,
  diffIsoDaysInclusive,
  isValidIsoDay,
  MAX_DASHBOARD_RANGE_DAYS,
  normalizeCustomDateFilter,
  shiftIsoDay,
} from '../src/pages/dashboard/DashboardDateRange.ts';

test('buildPresetDateFilter computes inclusive calendar windows accurately across month and leap boundaries', () => {
  assert.deepEqual(buildPresetDateFilter('all', '2026-12-01'), {
    preset: 'all',
    startDate: '',
    endDate: '',
  });
  assert.deepEqual(buildPresetDateFilter('today', '2026-12-01'), {
    preset: 'today',
    startDate: '2026-12-01',
    endDate: '2026-12-01',
  });
  assert.deepEqual(buildPresetDateFilter('7d', '2026-12-01'), {
    preset: '7d',
    startDate: '2026-11-25',
    endDate: '2026-12-01',
  });
  assert.deepEqual(buildPresetDateFilter('30d', '2026-12-01'), {
    preset: '30d',
    startDate: '2026-11-02',
    endDate: '2026-12-01',
  });
  // Leap year check: 2024-03-01 minus 1 day = 2024-02-29
  assert.equal(shiftIsoDay('2024-03-01', -1), '2024-02-29');
  assert.equal(diffIsoDaysInclusive('2026-11-25', '2026-12-01'), 7);
});

test('isValidIsoDay rejects malformed and non-existent calendar dates', () => {
  assert.equal(isValidIsoDay('2024-02-29'), true);
  assert.equal(isValidIsoDay('2026-02-29'), false);
  assert.equal(isValidIsoDay('2026-13-01'), false);
  assert.equal(isValidIsoDay('not-a-date'), false);
  assert.equal(isValidIsoDay(''), false);
});

test('normalizeCustomDateFilter swaps reversed bounds, clamps future dates & max span, and detects presets', () => {
  const today = '2026-12-01';

  // Reversed inputs swap automatically
  assert.deepEqual(normalizeCustomDateFilter('2026-11-28', '2026-11-20', today), {
    preset: 'custom',
    startDate: '2026-11-20',
    endDate: '2026-11-28',
  });

  // Future end date clamps to today
  assert.deepEqual(normalizeCustomDateFilter('2026-11-26', '2026-12-15', today), {
    preset: 'custom',
    startDate: '2026-11-26',
    endDate: '2026-12-01',
  });

  // Exceeding MAX_DASHBOARD_RANGE_DAYS clamps start forward
  const clamped = normalizeCustomDateFilter('2024-01-01', '2026-12-01', today);
  assert.equal(clamped.endDate, '2026-12-01');
  assert.equal(diffIsoDaysInclusive(clamped.startDate, clamped.endDate), MAX_DASHBOARD_RANGE_DAYS);

  // Matching a standard preset snaps preset key cleanly
  assert.equal(normalizeCustomDateFilter('2026-11-25', '2026-12-01', today).preset, '7d');
  assert.equal(normalizeCustomDateFilter('2026-12-01', '2026-12-01', today).preset, 'today');
  assert.equal(normalizeCustomDateFilter('', '', today).preset, 'all');
});
