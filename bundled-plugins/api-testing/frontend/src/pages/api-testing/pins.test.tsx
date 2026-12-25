/**
 * UI pins migrated from the vanilla-page node harnesses in tests/test_api_testing_bundled_plugin.py:
 *
 * - the linked-case change mark (tests/test_ui_renders_the_case_change_mark_with_an_explanation):
 *   unknown states never render, the ref class colors / strikes the linked name, and the mark's
 *   tooltip spells out what changed (known field names only), when and who — in both languages,
 *   with the save-clears-mark hint. The operator name is data: `caseChangeText` returns a plain
 *   string that React renders as a text node, so markup can no longer be smuggled in.
 *
 * The TLS-skip pin (tests/test_ui_api_toolbar_icons_and_tls_toggle_wiring) is retired with the
 * page-header toggle: skipping TLS certificate verification is configured per environment in the
 * project config, and the pinned request wiring moved into ImportDialog (selected env) and the
 * worker (debug send / runs read the host-injected environment field).
 *
 * The vanilla DOM-structure pins of those suites (toolbar icon markup, the popover tip region,
 * script load order, CSS selectors) are carried by the React components / antd instead and are
 * deliberately not re-pinned as source text.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, render, screen } from '@testing-library/react';
import { CaseChangeMark, caseChangeOf, caseChangeText, caseRefClass } from '../../components/badges';
import { HostProvider } from '../../hooks/useHost';
import { zh } from '../../i18n/zh';
import { en } from '../../i18n/en';
import type { CaseChange, LinkedTestCase } from '../../types';

const bridge = {
  startHandshake: vi.fn(),
  rpc: vi.fn(() => Promise.resolve({})),
  invoke: vi.fn(() => Promise.resolve({})),
  download: vi.fn(),
  listAvailable: vi.fn(() => Promise.resolve([])),
  pluginCall: vi.fn(() => Promise.resolve({})),
  onTheme: vi.fn(() => () => undefined),
  onContextChanged: vi.fn(() => () => undefined),
  onSlot: vi.fn(() => () => undefined),
  getContext: vi.fn(() => null),
  utf8ToBase64: vi.fn(),
};

window.PLUGIN_BRIDGE = bridge as unknown as typeof window.PLUGIN_BRIDGE;

function marked(state: 'deleted' | 'changed', extra: Partial<CaseChange> = {}): LinkedTestCase {
  return {
    id: 'tc-1',
    code: 'TC-0001',
    title: '登录成功',
    change: { state, at: '2026-12-11T02:20:30Z', fields: ['title', 'steps', 'bogus'], by: 'Zhang', ...extra },
  };
}

beforeEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe('the linked-case change mark', () => {
  it('ignores missing marks and unknown states', () => {
    expect(caseChangeOf(null)).toBeNull();
    expect(caseChangeOf({})).toBeNull();
    expect(caseChangeOf({ change: { state: 'gone' } })).toBeNull();
  });

  it('colors the linked name by the change state', () => {
    expect(caseRefClass(null, 'at-row')).toBe('at-row');
    expect(caseRefClass({ id: 'tc-1' }, 'at-row')).toBe('at-row');
    expect(caseRefClass(marked('deleted'), 'at-row')).toBe('at-row at-case-ref is-deleted');
    expect(caseRefClass(marked('changed'), '')).toBe('at-case-ref is-changed');
  });

  it('explains a change with known fields, time and operator (zh)', () => {
    const text = caseChangeText(marked('changed').change as CaseChange, zh.nounScenario, 'zh');
    expect(text).toContain('已变更：标题、步骤');
    expect(text).not.toContain('bogus');
    expect(text).toContain('操作人 Zhang');
    expect(text).toMatch(/\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}/);
    expect(text.endsWith('保存后标记清除。')).toBe(true);
    // Same facts in English.
    const enText = caseChangeText(marked('changed').change as CaseChange, en.nounScenario, 'en');
    expect(enText).toContain('changed: title, steps');
    expect(enText).toContain('by Zhang');
    expect(enText).toContain('saving clears this mark');
  });

  it('explains a deletion as a standalone record, in both languages', () => {
    const change = marked('deleted', { fields: [] }).change as CaseChange;
    const zhText = caseChangeText(change, zh.nounTest, 'zh');
    expect(zhText).toContain('已被删除');
    expect(zhText).toContain('操作人 Zhang');
    expect(zhText).toContain('独立的接口用例');
    expect(zhText).not.toContain('场景');
    const enText = caseChangeText(change, en.nounTest, 'en');
    expect(enText).toContain('was deleted');
    expect(enText).toContain('standalone API case');
  });

  it('keeps a field-only change free of an empty meta stamp', () => {
    const zhText = caseChangeText({ state: 'changed', at: '', fields: ['priority'] }, zh.nounScenario, 'zh');
    expect(zhText).toContain('已变更：优先级');
    expect(zhText).not.toContain('（');
    const enText = caseChangeText({ state: 'changed', at: '', fields: ['priority'] }, en.nounScenario, 'en');
    expect(enText).toContain('changed: priority');
    expect(enText).not.toContain('(');
  });

  it('treats the operator name as data, never as markup', () => {
    const change: CaseChange = { state: 'changed', at: '', fields: [], by: '\"><img src=x onerror=1>' };
    const text = caseChangeText(change, zh.nounScenario, 'zh');
    expect(text).toContain('\"><img src=x onerror=1>');
  });

  function mountMark(change: CaseChange | null) {
    return render(
      <HostProvider>
        <CaseChangeMark change={change} noun={zh.nounScenario} />
      </HostProvider>,
    );
  }

  it('renders the mark with an accessible name and the state class', async () => {
    mountMark(marked('changed').change as CaseChange);
    const mark = await screen.findByRole('img', { name: '用例已变更' });
    expect(mark.className).toContain('at-case-mark--changed');
    expect(mark.getAttribute('tabindex')).toBe('0');
    cleanup();

    mountMark(marked('deleted', { fields: [] }).change as CaseChange);
    const deleted = await screen.findByRole('img', { name: '用例已删除' });
    expect(deleted.className).toContain('at-case-mark--deleted');
    cleanup();

    mountMark(null);
    expect(document.querySelectorAll('.at-case-mark')).toHaveLength(0);
    cleanup();
  });
});
