import { describe, expect, it } from 'vitest';
import { getCopy } from './index';
import type { Copy } from './index';

/** Every zh copy must have an en counterpart with the same shape (zh/en 成对断言). */
function copyKeys(copy: Copy, prefix: string): string[] {
  const keys: string[] = [];
  for (const [key, value] of Object.entries(copy)) {
    const full = prefix ? `${prefix}.${key}` : key;
    if (value && typeof value === 'object') keys.push(...copyKeys(value as Copy, full));
    else keys.push(full);
  }
  return keys.sort();
}

describe('i18n zh/en pairs', () => {
  it('exposes identical key sets for zh and en', () => {
    expect(copyKeys(getCopy('zh'), '')).toEqual(copyKeys(getCopy('en'), ''));
  });

  it('keeps zh and en non-empty for every leaf', () => {
    for (const lang of ['zh', 'en'] as const) {
      const copy = getCopy(lang);
      for (const [key, value] of Object.entries(copy)) {
        if (typeof value === 'string') expect(value.trim().length, `${lang}.${key}`).toBeGreaterThan(0);
        else if (typeof value === 'function') {
          expect(String(value(1, 1)).length, `${lang}.${key}`).toBeGreaterThan(0);
        }
      }
    }
  });

  it('renders provider badges in both languages', () => {
    expect(getCopy('zh').activeProviderBadge('sensevoice')).toContain('SenseVoice');
    expect(getCopy('en').activeProviderBadge('openai')).toContain('OpenAI');
  });

  it('labels silence options bilingually', () => {
    expect(getCopy('zh').silenceOptionLabel(1500)).toBe('1.5 秒（推荐）');
    expect(getCopy('en').silenceOptionLabel(1500)).toBe('1.5 s (Recommended)');
  });
});
