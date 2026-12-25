import { describe, expect, it } from 'vitest';
import {
  matchLegacy,
  matchLegacyItem,
  normName,
  normUrl,
  optionLabel,
  pickEnvironment,
} from './environment';

const OPTIONS = [
  { id: 'env-prod', name: '生产', baseUrl: 'https://prod.example.test', isDefault: false },
  { id: 'env-test', name: 'Test', baseUrl: 'https://Test.Example.com/app/', isDefault: true },
];

describe('environment pure logic', () => {
  it('normName / normUrl normalize case, trailing slashes and default ports', () => {
    expect(normName('  Test ')).toBe('test');
    expect(normUrl('HTTPS://SUT.Example.com:443/app///')).toBe('https://sut.example.com/app');
    expect(normUrl('')).toBe('');
    expect(normUrl('not a url')).toBe('not a url');
  });

  it('picks remembered > legacy by name/url > default > first, none when empty', () => {
    expect(pickEnvironment({ options: OPTIONS, legacy: [], rememberedId: 'env-prod' })).toEqual({
      selectedId: 'env-prod',
      reason: 'remembered',
      missing: null,
    });
    expect(pickEnvironment({ options: OPTIONS, legacy: [{ name: 'test', baseUrl: 'https://old.test' }] }).reason).toBe('legacy-name');
    const byUrl = pickEnvironment({
      options: OPTIONS,
      legacy: [{ name: '旧测试', baseUrl: 'https://test.example.com/app' }],
    });
    expect(byUrl.selectedId).toBe('env-test');
    expect(byUrl.reason).toBe('legacy-url');
    expect(pickEnvironment({ options: OPTIONS, legacy: [] }).selectedId).toBe('env-test');
    expect(pickEnvironment({ options: OPTIONS, legacy: [], rememberedId: 'env-gone' }).reason).toBe('default');
    expect(pickEnvironment({ options: [{ id: 'a', name: 'A', baseUrl: '' }], legacy: [] }).reason).toBe('first');
    expect(pickEnvironment({ options: [], legacy: [] }).reason).toBe('none');
  });

  it('marks unmatched legacy environments missing instead of guessing a substitute', () => {
    const options = [{ id: 'env-prod', name: '生产', baseUrl: 'https://prod.example.test', isDefault: true }];
    expect(
      pickEnvironment({ options, legacy: [{ id: 'env-old', name: '预发布', baseUrl: 'https://pre.example.test', isDefault: true }] }),
    ).toEqual({
      selectedId: '',
      reason: 'missing',
      missing: { name: '预发布', baseUrl: 'https://pre.example.test' },
    });
    const forgotten = pickEnvironment({
      options,
      legacy: [{ name: '预发布', baseUrl: 'https://pre.example.test' }],
      rememberedId: 'env-deleted',
    });
    expect(forgotten.reason).toBe('missing');
    const defaultOfMany = pickEnvironment({
      options,
      legacy: [
        { name: '预发布', baseUrl: 'https://pre.example.test' },
        { name: '生产', baseUrl: 'https://x.test', isDefault: true },
      ],
    });
    expect(defaultOfMany.reason).toBe('legacy-name');
  });

  it('matches every legacy item and labels dropdown options', () => {
    const options = [{ id: 'env-test', name: '测试环境', baseUrl: 'https://sut.example.test', isDefault: false }];
    const mapped = matchLegacy(
      [
        { name: '测试环境', baseUrl: 'https://legacy.test' },
        { name: '预发布', baseUrl: 'https://pre.example.test' },
      ],
      options,
    );
    expect(mapped.map((item) => [item.name, item.match ? item.match.name : null])).toEqual([
      ['测试环境', '测试环境'],
      ['预发布', null],
    ]);
    expect(matchLegacyItem(null, options)).toBeNull();
    expect(optionLabel({ id: 'env-test', name: '测试环境', baseUrl: 'https://sut.example.test', isDefault: false })).toBe(
      '测试环境 · https://sut.example.test',
    );
    expect(optionLabel({ id: 'env-x', name: '无地址', baseUrl: '', isDefault: false })).toBe('无地址');
  });
});
