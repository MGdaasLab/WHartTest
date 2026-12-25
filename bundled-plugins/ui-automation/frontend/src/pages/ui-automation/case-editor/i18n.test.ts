import { describe, expect, it } from 'vitest';
import { editorCopy } from './i18n';

/** 本切片独占文案：zh / en 键成对、非空、不同（AGENTS §5）。 */
describe('case editor local i18n', () => {
  it('zh / en 成对且不同', () => {
    const zh = editorCopy('zh');
    const en = editorCopy('en');
    expect(Object.keys(zh).sort()).toEqual(Object.keys(en).sort());
    for (const key of Object.keys(zh) as (keyof typeof zh)[]) {
      expect(String(zh[key]).trim()).not.toBe('');
      expect(String(en[key]).trim()).not.toBe('');
      expect(zh[key]).not.toBe(en[key]);
    }
  });

  it('未知语言回落中文', () => {
    expect(editorCopy('xx' as never)).toBe(editorCopy('zh'));
  });
});
