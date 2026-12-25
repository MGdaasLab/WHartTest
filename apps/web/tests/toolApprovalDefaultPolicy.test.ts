/**
 * 工具审批页纯逻辑回归：
 * - 默认策略四种模式（每次询问 / 写入需确认 / 自动审批 / 完全权限）的标签与说明齐全；
 * - 「只读自动通过」旧存储值读入归并为「写操作需审批」，且与运行时同口径（读放行、写审批）；
 * - 「自动审批」底层仍是写操作需审批，读放行、写走审批；
 * - 工具行策略优先于默认策略（回归守护，防再次回退）。
 */
import assert from 'node:assert/strict';
import test from 'node:test';
import {
  DEFAULT_POLICY_DESCRIPTIONS,
  DEFAULT_POLICY_LABELS,
  DEFAULT_POLICY_OPTIONS,
  normalizeApprovalConfig,
  normalizeDefaultPolicyValue,
  resolveEffectivePolicy,
  type ToolCatalogItem,
} from '../src/pages/settings/panes/approvals/ToolApproval.types.ts';

function item(overrides: Partial<ToolCatalogItem> = {}): ToolCatalogItem {
  return {
    key: 'wharttest__demo_tool',
    label: 'demo_tool',
    source: 'builtin',
    category: '内置工具',
    risk: '低风险',
    description: 'demo',
    enabled: true,
    lastCalled: '',
    ...overrides,
  } as ToolCatalogItem;
}

test('默认策略提供通用四模式，旧「只读自动通过」不再作为独立选项', () => {
  assert.deepEqual(DEFAULT_POLICY_OPTIONS, ['全部需审批', '写操作需审批', '自动审批', '全部自动通过']);
  assert.ok(!DEFAULT_POLICY_OPTIONS.includes('只读自动通过'));
  for (const option of DEFAULT_POLICY_OPTIONS) {
    assert.ok(DEFAULT_POLICY_LABELS.zh[option]);
    assert.ok(DEFAULT_POLICY_LABELS.en[option]);
    assert.ok(DEFAULT_POLICY_DESCRIPTIONS.zh[option]);
    assert.ok(DEFAULT_POLICY_DESCRIPTIONS.en[option]);
  }
});

test('「只读自动通过」旧值归并为「写操作需审批」，读工具自动通过、写工具需审批', () => {
  assert.equal(normalizeDefaultPolicyValue('只读自动通过'), '写操作需审批');
  assert.equal(normalizeDefaultPolicyValue(' 自动审批 '), '自动审批');
  const readTool = item({ mode: '读' });
  const writeTool = item({ mode: '写' });
  const platformWrite = item({ source: 'platform_mcp', category: '写', mode: '读' });
  assert.equal(
    resolveEffectivePolicy(readTool, '', '只读自动通过'),
    '自动通过',
  );
  assert.equal(resolveEffectivePolicy(writeTool, '', '只读自动通过'), '需审批');
  assert.equal(resolveEffectivePolicy(platformWrite, '', '只读自动通过'), '需审批');
});

test('「写操作需审批」与「自动审批」口径保持不变（回归守护）', () => {
  assert.equal(resolveEffectivePolicy(item({ mode: '写' }), '', '写操作需审批'), '需审批');
  assert.equal(resolveEffectivePolicy(item({ mode: '读' }), '', '写操作需审批'), '自动通过');
  assert.equal(resolveEffectivePolicy(item({ mode: '写' }), '', '自动审批'), '需审批');
  assert.equal(resolveEffectivePolicy(item({ mode: '读' }), '', '自动审批'), '自动通过');
  assert.equal(resolveEffectivePolicy(item({ mode: '读' }), '', '全部需审批'), '需审批');
  assert.equal(resolveEffectivePolicy(item({ mode: '读' }), '', '全部自动通过'), '自动通过');
  assert.equal(resolveEffectivePolicy(item({ mode: '写' }), '', '全部自动通过'), '自动通过');
});

test('工具行策略优先于默认策略（回归守护）', () => {
  assert.equal(
    resolveEffectivePolicy(item({ mode: '读' }), '禁止', '写操作需审批'),
    '禁止',
  );
});

test('审批配置归一化：旧只读策略归并、自动审批保留，不再携带独立开关与模型字段', () => {
  const legacy = normalizeApprovalConfig({ defaultPolicy: '只读自动通过', rules: [] });
  assert.equal(legacy.defaultPolicy, '写操作需审批');
  assert.equal('aiAutoApproval' in legacy, false);
  assert.equal('aiAutoApprovalModelId' in legacy, false);
  const configured = normalizeApprovalConfig({
    defaultPolicy: ' 自动审批 ',
    rules: [],
  });
  assert.equal(configured.defaultPolicy, '自动审批');
  const missing = normalizeApprovalConfig({ rules: [] });
  assert.equal(missing.defaultPolicy, '写操作需审批');
});
