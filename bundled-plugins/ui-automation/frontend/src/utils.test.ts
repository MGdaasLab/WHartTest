import { describe, expect, it } from 'vitest';
import {
  formatDurationSec,
  formatTime,
  num,
  versionNameOf,
} from './utils';

describe('utils', () => {
  it('formatTime renders local YYYY-MM-DD HH:mm and tolerates bad input', () => {
    const d = new Date(2026, 0, 2, 3, 4);
    expect(formatTime(d.toISOString())).toBe('2026-01-02 03:04');
    expect(formatTime('')).toBe('—');
    expect(formatTime(undefined)).toBe('—');
    expect(formatTime('not-a-date-xxxxxxxx')).toBe('not-a-date-xxxxx');
  });

  it('formatDurationSec converts milliseconds to one-decimal seconds', () => {
    expect(formatDurationSec(17547)).toBe('17.5');
    expect(formatDurationSec(5112)).toBe('5.1');
    expect(formatDurationSec(900)).toBe('0.9');
    expect(formatDurationSec(0)).toBe('0.0');
    expect(formatDurationSec(Number.NaN)).toBe('0.0');
    expect(formatDurationSec('abc')).toBe('0.0');
  });

  it('num renders non-negative integers and falls back to 0', () => {
    expect(num(3)).toBe('3');
    expect(num('7')).toBe('7');
    expect(num(-2)).toBe('0');
    expect(num(null)).toBe('0');
    expect(num('x')).toBe('0');
  });

  it('versionNameOf resolves names from the host snapshot', () => {
    const source = {
      versionId: 'v2',
      versionName: 'v2 名称',
      versions: [
        { id: 'v1', name: 'v1 名称', status: 'active' },
        { id: 'v2', name: 'v2 名称', status: 'active' },
      ],
    };
    expect(versionNameOf('', source)).toBe('');
    expect(versionNameOf('v2', source)).toBe('v2 名称');
    expect(versionNameOf('v1', source)).toBe('v1 名称');
    expect(versionNameOf('gone', source)).toBe('gone');
  });
});
