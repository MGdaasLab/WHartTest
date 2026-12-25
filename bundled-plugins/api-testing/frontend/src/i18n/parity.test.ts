/**
 * i18n parity pins, migrated from the node scripts that required the vanilla `ui/i18n.js` in
 * tests/test_api_testing_bundled_plugin.py and tests/test_api_testing_ai_tools.py:
 *
 * - zh / en stay key-deep identical (same keys, same shapes, same template arity);
 * - `errorCodes` is a non-empty mapping in both languages;
 * - every refusal reason the worker can file under a generation job
 *   (`bundled-plugins/api-testing/backend/worker.py` `_REFUSAL_REASONS`, copied here as a
 *   literal — the python suite pins that the worker set still equals it) has zh + en copy and
 *   nothing is left over from the one-shot JSON pipeline (WHTEST-1337);
 * - URL-import failures keep their specific reason (WHTEST-1103): zh shows the worker message
 *   verbatim, en maps the known reasons, and the generic copy no longer blames the whitelist;
 * - the tool-mode result copy keys exist in both languages and the one-shot pipeline copy is
 *   gone (`aiIntro` / `aiResultChatHint` name the platform AI chat).
 */
import { describe, expect, it } from 'vitest';
import { OPERATORS } from '../constants';
import { zh } from './zh';
import { en } from './en';

type Table = Record<string, unknown>;

/** Recursively compare key sets, value shapes and template arity between zh and en. */
function compareKeys(zhValue: unknown, enValue: unknown, path: string): void {
  if (typeof zhValue === 'function' || typeof enValue === 'function') {
    expect(typeof zhValue === 'function' && typeof enValue === 'function', path).toBe(true);
    expect((zhValue as (...args: unknown[]) => unknown).length, path).toBe(
      (enValue as (...args: unknown[]) => unknown).length,
    );
    return;
  }
  if (
    zhValue && enValue
    && typeof zhValue === 'object' && typeof enValue === 'object'
  ) {
    const zhKeys = Object.keys(zhValue).sort();
    const enKeys = Object.keys(enValue).sort();
    expect(enKeys, path).toEqual(zhKeys);
    for (const key of zhKeys) {
      compareKeys((zhValue as Table)[key], (enValue as Table)[key], `${path}.${key}`);
    }
    return;
  }
  expect(typeof zhValue === 'string' && typeof enValue === 'string', path).toBe(true);
  expect(String(zhValue).length > 0, path).toBe(true);
  expect(String(enValue).length > 0, path).toBe(true);
}

/** `_REFUSAL_REASONS` of bundled-plugins/api-testing/backend/worker.py, as a literal. */
const WORKER_REFUSAL_REASONS = [
  'duplicate_scenario',
  'duplicate_item',
  'duplicate_name',
  'test_case_already_linked',
] as const;

describe('zh/en copy tables', () => {
  it('stay key-deep identical with non-empty values', () => {    compareKeys(zh, en, 'copy');
  });

  it('labels every assertion operator code in both languages', () => {
    const codes = [...new Set(Object.values(OPERATORS).flat())].sort();
    for (const table of [zh.operatorLabels, en.operatorLabels]) {
      const labels = table as Record<string, string>;
      expect(Object.keys(labels).sort()).toEqual(codes);
      for (const code of codes) {
        expect(String(labels[code] || '').trim(), code).not.toBe('');
      }
    }
  });

  it('map every error code to non-empty copy in both languages', () => {
    expect(Object.keys(zh.errorCodes).length).toBeGreaterThan(0);
    expect(Object.keys(en.errorCodes).length).toBeGreaterThan(0);
    for (const [code, text] of Object.entries(zh.errorCodes)) {
      expect(text.trim(), code).not.toBe('');
      expect((en.errorCodes as Record<string, string>)[code]?.trim() || '', code).not.toBe('');
    }
  });

  it('label every refusal reason the worker can file (WHTEST-1337)', () => {
    for (const table of [zh.aiRejectReasons, en.aiRejectReasons]) {
      const labels = table as Record<string, string>;
      const missing = WORKER_REFUSAL_REASONS.filter((code) => !(labels[code] || '').trim());
      expect(missing).toEqual([]);
      expect((labels.other || '').trim()).not.toBe('');
      // Nothing is left over from the one-shot JSON pipeline.
      for (const gone of ['unknown_case', 'unknown_api', 'empty_scenario', 'invalid_case_snapshot']) {
        expect(gone in labels).toBe(false);
      }
    }
  });

  it('labels every case-change field the api-testing whitelist accepts', () => {
    // `bundled-plugins/api-testing/backend/store.py` CASE_CHANGE_FIELDS, copied here as a
    // literal — the python suite (test_test_cases_bundled_plugin.py) pins that the worker
    // whitelist still equals it and that the test-cases plugin only ever sends these names.
    const CASE_CHANGE_FIELDS = [
      'title', 'preconditions', 'steps', 'priority', 'module', 'requirementIds', 'tags', 'remark',
    ];
    for (const table of [zh.caseChangeFields, en.caseChangeFields]) {
      const labels = table as Record<string, string>;
      const missing = CASE_CHANGE_FIELDS.filter((field) => !(labels[field] || '').trim());
      expect(missing).toEqual([]);
      expect(Object.keys(labels).sort()).toEqual([...CASE_CHANGE_FIELDS].sort());
    }
  });

  it('keeps the specific reason of a URL-import failure reachable (WHTEST-1103)', () => {
    const missing = '下载接口文档失败：目标返回了空内容。';
    // zh shows the worker's message verbatim; en maps the known reasons.
    expect(zh.fetchFailedDetail(missing)).toBe(missing);
    expect(en.fetchFailedDetail('下载接口文档失败：目标返回 HTTP 404。')).toContain('HTTP 404');
    expect(en.fetchFailedDetail('下载接口文档失败：重定向次数过多。')).toContain('too many redirects');
    expect(en.fetchFailedDetail('下载接口文档失败：响应不完整（连接提前关闭）。'))
      .toContain('connection closed early');
    expect(en.fetchFailedDetail('下载接口文档失败：请求超时（超过 5 秒）。')).toContain('timed out');
    // The generic fallback no longer blames the outbound whitelist — a whitelist denial is its
    // own `target_blocked` code.
    expect(zh.errorCodes.fetch_failed).not.toContain('白名单');
    expect(en.errorCodes.fetch_failed.toLowerCase()).not.toContain('whitelist');
  });

  it('carries the tool-mode result copy and dropped the one-shot pipeline copy', () => {
    const keys = [
      'aiIntro', 'aiResultReused', 'aiResultNothing', 'aiResultRejected', 'aiResultModelNotes',
      'aiResultChatHint', 'aiRetrySave', 'aiSettleStuck', 'aiRestartMsg',
    ] as const;
    for (const key of keys) {
      expect(String(zh[key] || '').trim(), key).not.toBe('');
      expect(String(en[key] || '').trim(), key).not.toBe('');
    }
    for (const gone of ['aiViewTrimmed', 'aiWarnings', 'aiResultApplied']) {
      expect(gone in zh).toBe(false);
      expect(gone in en).toBe(false);
    }
    expect(en.aiIntro).toContain('platform AI chat');
    expect(en.aiResultChatHint).toContain('platform AI chat');
  });
});
