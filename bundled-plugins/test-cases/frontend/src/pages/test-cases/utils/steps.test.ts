import { describe, expect, it } from 'vitest';
import { toCaseStep, toCaseSteps } from './steps';

describe('case step normalization', () => {
  it('reads the canonical expected field and tolerates legacy expect', () => {
    expect(toCaseStep({ no: 1, action: 'Click', expected: 'Opens' }))
      .toEqual({ action: 'Click', expected: 'Opens' });
    expect(toCaseStep({ action: 'Click', expect: 'Opens' }))
      .toEqual({ action: 'Click', expected: 'Opens' });
    expect(toCaseSteps([
      { action: 'A', expected: 'B' },
      { action: 'C', expect: 'D' },
      { action: '', expected: '' },
    ])).toEqual([
      { action: 'A', expected: 'B' },
      { action: 'C', expected: 'D' },
    ]);
  });
});
