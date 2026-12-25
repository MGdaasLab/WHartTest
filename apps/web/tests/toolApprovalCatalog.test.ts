import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import {
  buildToolCatalog,
  normalizeApprovalConfig,
  type BuiltinToolInfo,
  type PlatformToolInfo,
  type SkillInfo,
  type ToolRule,
} from '../src/pages/settings/panes/approvals/ToolApproval.types.ts';

/**
 * WHTEST-1348：参数/命令前缀规则（prefix:* / prefix-off:*）已下线。
 * 存量规则行在归一化时必须被忽略：既不解析成策略，也不能伪装成工具行出现在清单里。
 */

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const approvalsDir = path.resolve(__dirname, '../src/pages/settings/panes/approvals');

test('legacy prefix rules are ignored, never surfaced as tool rules', () => {
  const config = normalizeApprovalConfig({
    defaultPolicy: '全部自动通过',
    rules: [
      // 与旧版页面 buildSavePlan 生成的载荷同形。
      { tool: 'prefix:k0x1:list_accessible_projects', ruleKind: 'prefix', pattern: 'list_accessible_projects', policy: '需审批', lastCalled: '暂无调用' },
      // 老数据：没有 pattern 字段，关键词在 key 里。
      { tool: 'prefix:DROP TABLE', policy: '禁止' },
      // 空关键词（旧页面禁止添加，接口可能收到）。
      { tool: 'prefix:k0x2:', ruleKind: 'prefix', pattern: '', policy: '禁止' },
      // 移除标记（prefix-off）同样忽略。
      { tool: 'prefix-off:k0x3:list_accessible_projects', ruleKind: 'prefix-off', pattern: 'list_accessible_projects', policy: '需审批' },
      // 更早的 cmd: 命名空间照旧忽略。
      { tool: 'cmd:prod', policy: '需审批' },
    ],
  });
  assert.equal('prefixRules' in config, false);
  assert.deepEqual(config.toolRules, []);

  // 忽略也不许变形：这些行不能以「自定义规则」身份混进工具清单。
  const items = buildToolCatalog(config.toolRules, [], [], [], {}, []);
  assert.equal(items.length, 0);
});

test('page keeps no prefix-rule UI seam (button, dialog, draft fields are gone)', () => {
  const pane = fs.readFileSync(path.join(approvalsDir, 'ToolApprovalPane.tsx'), 'utf8');
  assert.ok(!pane.includes('prefixRules'));
  assert.ok(!fs.existsSync(path.join(approvalsDir, 'ToolApproval.RiskRules.tsx')));

  const table = fs.readFileSync(path.join(approvalsDir, 'ToolApproval.ToolTable.tsx'), 'utf8');
  assert.ok(!table.includes('wholeToolRuleFor'));
  assert.ok(!table.includes('prefixRuleHint'));

  const hooks = fs.readFileSync(path.join(approvalsDir, 'ToolApproval.hooks.ts'), 'utf8');
  assert.ok(!hooks.includes('addPrefixRule'));
});

test('installed Skill entries share the built-in AI skill tools category (Skills, not Skill)', () => {
  const skills: SkillInfo[] = [
    { id: 'wharttest-design-system', name: 'wharttest-design-system', description: 'd', enabled: true, calls: 0 },
    { id: 'whart-ui', name: 'whart-ui', description: 'd', enabled: false, calls: 3 },
  ];
  const builtinTools: BuiltinToolInfo[] = [
    {
      key: 'wharttest__skill_read_file',
      label: 'skill_read_file',
      mode: '读',
      approval: 'never',
      category: 'Skills',
      risk: '低风险',
      description: '',
    },
  ];
  // 页面按「来源 + category」分组：写成单数 'Skill' 会与 packages/ai 内置 Skill 工具的
  // 'Skills' 组并列出「Skills · N / Skill · M」两个疑似重复的分组（用户报告）。
  const items = buildToolCatalog([], [], [], skills, {}, builtinTools);
  const skillRows = items.filter((item) => item.source === 'skill');
  assert.equal(skillRows.length, skills.length);
  assert.deepEqual([...new Set(skillRows.map((row) => row.category))], ['Skills']);
  // 内置侧也带 'Skills'：同域只有一个分类名，不会出现单复数两个组名。
  const builtinSkillRows = items.filter((item) => item.source === 'builtin');
  assert.deepEqual([...new Set(builtinSkillRows.map((row) => row.category))], ['Skills']);
});

test('同名内置工具与平台 MCP 工具合并为唯一内置行，启用状态跟随平台 exposed', () => {
  const builtinTools: BuiltinToolInfo[] = [
    {
      key: 'wharttest__req_list',
      label: 'req_list',
      mode: '读',
      approval: 'never',
      category: '需求管理',
      risk: '低风险',
      description: 'builtin req_list',
    },
    {
      key: 'wharttest__req_get',
      label: 'req_get',
      mode: '读',
      approval: 'never',
      category: '需求管理',
      risk: '低风险',
      description: 'builtin req_get',
    },
  ];
  const platformTools: PlatformToolInfo[] = [
    { key: 'wharttest__req_list', label: 'req_list', mode: '读', description: 'platform req_list', exposed: false },
    { key: 'wharttest__req_get', label: 'req_get', mode: '读', description: 'platform req_get', exposed: true },
    { key: 'wharttest__plugin_extra', label: 'plugin_extra', mode: '写', description: 'platform only', exposed: true },
  ];
  const rules: ToolRule[] = [
    { tool: 'wharttest__req_list', category: '需求管理', risk: '高风险', policy: '需审批', lastCalled: '今天 10:00', callCount: 5 },
  ];
  const items = buildToolCatalog(
    rules,
    platformTools,
    [],
    [],
    { wharttest__req_list: '今天 10:00' },
    builtinTools,
    { wharttest__req_list: 5 },
  );
  assert.equal(items.length, 3, '同名工具不得重复出现，平台独有工具仍保留');
  assert.equal(new Set(items.map((item) => item.key)).size, items.length, '目录 key 必须唯一');
  const byKey = new Map(items.map((item) => [item.key, item]));
  const merged = byKey.get('wharttest__req_list');
  assert.ok(merged);
  assert.equal(merged.source, 'builtin');
  assert.equal(merged.label, 'req_list');
  assert.equal(merged.category, '需求管理');
  assert.equal(merged.enabled, false, '平台 exposed=false 时该内置行禁用');
  assert.equal(merged.risk, '高风险');
  assert.equal(merged.lastCalled, '今天 10:00');
  assert.equal(merged.callCount, 5);
  const enabledMerged = byKey.get('wharttest__req_get');
  assert.ok(enabledMerged);
  assert.equal(enabledMerged.source, 'builtin');
  assert.equal(enabledMerged.enabled, true, '平台 exposed=true 时该内置行启用');
  const platformOnly = byKey.get('wharttest__plugin_extra');
  assert.ok(platformOnly);
  assert.equal(platformOnly.source, 'platform_mcp');
  assert.equal(platformOnly.mode, '写');
  assert.equal(platformOnly.enabled, true);
  assert.equal(items.some((item) => item.source === 'custom'), false, '已合并的规则不得再混成自定义行');
});
