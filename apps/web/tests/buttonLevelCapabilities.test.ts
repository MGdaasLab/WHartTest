/**
 * 按钮级权限接线（t-761 波1 S3：项目层与智能中心，契约见 docs/PERMISSION-ACTIONS.md）。
 *
 * 前端只装配、不判权（CONTRACTS-v1 C1）：页面把服务端下发的 uiCapabilities（操作级权限点本身）读成布尔位来决定
 * 按钮显隐，写操作的最终判定仍在服务端。这里锁住三件事：
 * 1. 各域的能力位读取函数只读冻结清单里的点（§2），不发明新点、不读旧模块级别名（§3）；
 * 2. 公共 / 私有项的判定口径：公共项按各自动作点，私有项是登录用户的自助能力（AGENTS §3.10）；
 * 3. 本片写域内的页面确实按这些点接线，且写域里不再出现 `.manage` / `project.write` / `plugin.manage` 别名读取。
 *
 * 能力位读取函数与判定都是零依赖纯函数，直接 import 求值；页面组件依赖 React，沿用仓库里读源码做断言的写法。
 */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import { chatActionCaps } from '../src/pages/chat/chatActionCaps.ts';
import { modelActionCaps } from '../src/pages/settings/panes/models/ModelConfigCaps.ts';
import {
  canDeleteExternalServer,
  canEditExternalServer,
  canSwitchExternalScope,
  canTestExternalServer,
  externalScopeOptions,
  mcpActionCaps,
} from '../src/pages/settings/panes/mcp/McpServers.caps.ts';
import {
  canDeleteSkill,
  canEditSkill,
  canSwitchSkillScope,
  skillActionCaps,
  skillScopeOptions,
} from '../src/pages/settings/panes/skills/Skills.caps.ts';
import { isSopReadOnly, sopActionCaps } from '../src/pages/settings/panes/sops/WorkflowSops.caps.ts';

const webSrc = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../src');
const read = (rel: string): string => fs.readFileSync(path.join(webSrc, rel), 'utf8');

/** 本片写域（与任务纪律一致）；这些目录里的每一个 can('…') 都必须是冻结清单里的点。 */
const WRITE_DOMAIN = [
  'pages/project',
  'pages/chat',
  'pages/security',
  'pages/oauth',
  'host/quickchat',
  'pages/settings/panes/models',
  'pages/settings/panes/mcp',
  'pages/settings/panes/skills',
  'pages/settings/panes/sops',
  'pages/settings/panes/approvals',
];

/**
 * 冻结清单（docs/PERMISSION-ACTIONS.md §2）里与本片写域相关的操作级点，逐字照抄。
 * 清单变更时这里必须同步改：它就是「页面只许引用这些点」的白名单。
 */
const FROZEN = new Set([
  // 项目管理
  'project.view', 'project.create', 'project.edit', 'project.archive', 'project.delete',
  'project.member.view', 'project.member.manage',
  'project.policy.view', 'project.policy.manage',
  'project.repo.view', 'project.repo.manage',
  'project.secret.view', 'project.secret.manage',
  'project.version.view', 'project.version.manage',
  'project.environment.view', 'project.environment.manage',
  'project.overview.manage',
  // 智能中心
  'approval.view', 'approval.decide',
  'ai.model.view', 'ai.model.create', 'ai.model.edit', 'ai.model.delete', 'ai.model.test',
  'ai.mcp.view', 'ai.mcp.create', 'ai.mcp.edit', 'ai.mcp.delete', 'ai.mcp.test',
  'ai.skill.view', 'ai.skill.create', 'ai.skill.edit', 'ai.skill.delete', 'ai.skill.test',
  // ai.approval.view / edit 已于 2026-12-23 退役（审批偏好登录即可，不再是按钮依据）。
  'sop.view', 'sop.create', 'sop.edit', 'sop.delete',
  'chat.prompt.view', 'chat.prompt.create', 'chat.prompt.edit', 'chat.prompt.delete',
  // 对话里按清单 §4 一并接线的插件工坊与节点点（写域内的文件，别的片改不到）
  'plugin.view', 'plugin.install', 'plugin.edit', 'plugin.delete',
  'node.view', 'node.create', 'node.edit', 'node.delete', 'node.exec',
  // 只读查看点（不拆导出，清单 §5）
  'audit.view', 'oplog.read', 'llmlog.read',
]);

/**
 * 允许出现在写域里的非清单读取，逐条写明原因：
 * - ai.chat：服务端发布的历史展示能力位（不是权限点），决定对话入口；
 * - node.manage：执行节点的旧模块级点，节点不在本片的拆分范围；完整持有它必然含 node.exec，
 *   对话里只是作为「可用节点」的或条件保留，节点页自身的迁移由节点片处理。
 */
const ALLOWED_NON_FROZEN = new Set(['ai.chat', 'node.manage']);

/** 记录读取函数读过的全部能力位，用来锁定「只读清单里的点」。 */
function recordingCan(held: readonly string[] = []): { can: (flag: string) => boolean; read: string[] } {
  const read: string[] = [];
  return {
    read,
    can: (flag) => {
      read.push(flag);
      return held.includes(flag);
    },
  };
}

function walk(rel: string, out: string[] = []): string[] {
  const abs = path.join(webSrc, rel);
  for (const entry of fs.readdirSync(abs, { withFileTypes: true })) {
    const child = rel + '/' + entry.name;
    if (entry.isDirectory()) walk(child, out);
    else if (/\.(ts|tsx)$/.test(entry.name) && !/\.d\.ts$/.test(entry.name)) out.push(child);
  }
  return out;
}

/* ---------- 1. 能力位读取函数：只读冻结清单里的点 ---------- */

test('模型 / MCP / 技能 / SOP / 对话的能力位读取函数只读冻结清单里的操作级点', () => {
  const cases: Array<[string, (can: (flag: string) => boolean) => unknown, string[]]> = [
    ['ai.model', modelActionCaps, ['ai.model.create', 'ai.model.edit', 'ai.model.delete', 'ai.model.test']],
    ['ai.mcp', mcpActionCaps, ['ai.mcp.create', 'ai.mcp.edit', 'ai.mcp.delete', 'ai.mcp.test']],
    ['ai.skill', skillActionCaps, ['ai.skill.create', 'ai.skill.edit', 'ai.skill.delete', 'ai.skill.test']],
    ['sop', sopActionCaps, ['sop.create', 'sop.edit', 'sop.delete']],
    [
      'chat',
      chatActionCaps,
      ['chat.prompt.create', 'chat.prompt.edit', 'chat.prompt.delete', 'approval.decide', 'plugin.edit'],
    ],
  ];
  for (const [name, build, expected] of cases) {
    const recorder = recordingCan(expected);
    const caps = build(recorder.can) as Record<string, boolean>;
    assert.deepEqual(recorder.read, expected, name + ' 读取的能力位应逐一对应冻结清单');
    for (const key of Object.keys(caps)) assert.equal(caps[key], true, name + '.' + key);
    for (const point of recorder.read) assert.ok(FROZEN.has(point), name + ' 读了清单外的点：' + point);
    // 一个点都没持有：全部 false（composition 未下发时同样 fail-closed）。
    const none = build(() => false) as Record<string, boolean>;
    for (const key of Object.keys(none)) assert.equal(none[key], false, name + '.' + key);
  }
});

/* ---------- 2. 公共 / 私有项的判定口径 ---------- */

const NO_CAPS = { canCreate: false, canEdit: false, canDelete: false, canTest: false };
const capsOf = (point: string) => ({ ...NO_CAPS, ['can' + point]: true });

test('外部 MCP：公共项按各自动作点，私有项自助；私有改公共需 ai.mcp.create、公共改私有需 ai.mcp.edit', () => {
  const publicServer = { scope: 'public' as const };
  const privateServer = { scope: 'private' as const };
  // 只持单个动作点的角色：只拿到那一个按钮。
  // 只持编辑点：只拿到「编辑」，删除与测试都不放行。
  assert.deepEqual(
    {
      edit: canEditExternalServer(publicServer, capsOf('Edit')),
      delete: canDeleteExternalServer(publicServer, capsOf('Edit')),
      test: canTestExternalServer(publicServer, capsOf('Edit')),
    },
    { edit: true, delete: false, test: false },
  );
  assert.equal(canDeleteExternalServer(publicServer, capsOf('Delete')), true);
  assert.equal(canTestExternalServer(publicServer, capsOf('Test')), true);
  assert.equal(canEditExternalServer(publicServer, capsOf('Test')), false, '测试点不蕴含编辑');
  // 没有任何动作点：公共项全只读；本人的私有项照常可改 / 删 / 测。
  for (const fn of [canEditExternalServer, canDeleteExternalServer, canTestExternalServer]) {
    assert.equal(fn(publicServer, NO_CAPS), false, fn.name);
    assert.equal(fn(privateServer, NO_CAPS), true, fn.name + ' 私有项自助');
  }
  // 可见范围开关。
  assert.equal(canSwitchExternalScope(privateServer, NO_CAPS), false, '私有项的所有者不能自行改成公共');
  assert.equal(canSwitchExternalScope(privateServer, capsOf('Create')), true);
  assert.equal(canSwitchExternalScope(privateServer, capsOf('Edit')), false, '编辑点不等于可新建公共项');
  assert.equal(canSwitchExternalScope(publicServer, capsOf('Edit')), true, '公共改私有是调整范围');
  assert.equal(canSwitchExternalScope(publicServer, capsOf('Create')), false);
});

test('外部 MCP 弹窗的可见范围单选：编辑态保留当前范围，「公共」只在可新建公共项时提供', () => {
  assert.deepEqual(externalScopeOptions(true), ['public', 'private']);
  assert.deepEqual(externalScopeOptions(false), ['private']);
  assert.deepEqual(externalScopeOptions(false, 'public'), ['public', 'private'], '编辑公共项时不能把它弄成无选中项');
  assert.deepEqual(externalScopeOptions(false, 'private'), ['private']);
  assert.deepEqual(externalScopeOptions(true, 'private'), ['public', 'private']);
});

test('技能：公共项按各自动作点，私有项自助；范围开关与弹单单选同 MCP 口径', () => {
  const publicSkill = { scope: 'public' as const };
  const privateSkill = { scope: 'private' as const };
  assert.equal(canEditSkill(publicSkill, capsOf('Edit')), true);
  assert.equal(canDeleteSkill(publicSkill, capsOf('Edit')), false, '编辑点不蕴含卸载');
  assert.equal(canDeleteSkill(publicSkill, capsOf('Delete')), true);
  for (const fn of [canEditSkill, canDeleteSkill]) {
    assert.equal(fn(publicSkill, NO_CAPS), false, fn.name);
    assert.equal(fn(privateSkill, NO_CAPS), true, fn.name + ' 私有项自助');
  }
  assert.equal(canSwitchSkillScope(privateSkill, NO_CAPS), false);
  assert.equal(canSwitchSkillScope(privateSkill, capsOf('Create')), true);
  assert.equal(canSwitchSkillScope(publicSkill, capsOf('Edit')), true);
  assert.deepEqual(skillScopeOptions(false), ['private']);
  assert.deepEqual(skillScopeOptions(false, 'public'), ['public', 'private']);
  assert.deepEqual(skillScopeOptions(true, null), ['public', 'private']);
});

test('流程 SOP：新建随 sop.create、修改随 sop.edit，内置模板只读，删除随 sop.delete', () => {
  const none = { canCreate: false, canEdit: false, canDelete: false };
  assert.equal(isSopReadOnly(none, null, true), true, '没有 sop.create 不能新建');
  assert.equal(isSopReadOnly({ ...none, canCreate: true }, null, true), false);
  assert.equal(isSopReadOnly(none, { builtin: false }, false), true, '没有 sop.edit 不能改');
  assert.equal(isSopReadOnly({ ...none, canEdit: true }, { builtin: false }, false), false);
  assert.equal(isSopReadOnly({ canCreate: true, canEdit: true, canDelete: true }, { builtin: true }, false), true, '内置模板任何人不可改');
  // 只有删除点时表单只读，但删除按钮要出现（由页面按 canDelete 单独判定）。
  assert.equal(sopActionCaps(recordingCan(['sop.delete']).can).canDelete, true);
});

/* ---------- 3. 写域接线 ---------- */

test('写域里的每一个能力位读取都是冻结清单里的点；不再读 .manage / project.write / plugin.manage 别名', () => {
  const files = WRITE_DOMAIN.flatMap((dir) => walk(dir));
  assert.ok(files.length > 100, '写域文件应被扫描到：' + files.length);
  const READ = /\bcan\(\s*'([a-z][a-z0-9.]*)'\s*\)|useCapability\(\s*'([a-z][a-z0-9.]*)'\s*\)/g;
  const seen = new Map<string, string[]>();
  for (const rel of files) {
    const source = read(rel);
    for (const match of source.matchAll(READ)) {
      const point = match[1] ?? match[2];
      const where = seen.get(point) ?? [];
      where.push(rel);
      seen.set(point, where);
    }
  }
  assert.ok(seen.size >= 30, '应读到足量的能力位：' + seen.size);
  for (const [point, where] of seen) {
    assert.ok(
      FROZEN.has(point) || ALLOWED_NON_FROZEN.has(point),
      point + ' 不在冻结清单里（docs/PERMISSION-ACTIONS.md §2）：' + where.join(', '),
    );
  }
  // 旧模块级点的别名读取在写域里清零。
  const legacy = [...seen.keys()].filter((point) =>
    /^ai\.(model|mcp|skill|approval)\.manage$/.test(point) ||
    point === 'project.write' ||
    point === 'plugin.manage',
  );
  assert.deepEqual(legacy, [], '写域不得再读旧模块级别名');
});

test('模型池：新建 / 编辑·启停·模块路由 / 删除 / 测试 分别按 ai.model 的四个动作点显隐', () => {
  const pane = read('pages/settings/panes/models/ModelConfigPane.tsx');
  const providerCard = read('pages/settings/panes/models/ProviderCard.tsx');
  const modelRow = read('pages/settings/panes/models/ProviderModelRow.tsx');
  const routing = read('pages/settings/panes/models/ModelConfigRoutingPanel.tsx');
  const states = read('pages/settings/panes/models/ModelConfigStates.tsx');
  const editor = read('pages/settings/panes/models/ModelConfigEditor.tsx');

  // 页头：批量测试随 test，新建服务商随 create；空态的引导按钮同样随 create。
  // WHTEST-1430：prettier 统一双引号后断言改引号无关。
  assert.match(pane, /import \{ modelActionCaps \} from ['"]\.\/ModelConfigCaps['"]/);
  assert.match(pane, /const caps = modelActionCaps\(can\);/);
  // WHTEST-1430/1479：dev_ui 后按钮皮肤走 antd 主题（btn-sm 由皮肤接管），能力位门控不变。
  assert.match(pane, /\{caps\.canCreate \? \(\s*<Button\s+data-onboarding="model-header-new-provider"\s+onClick=\{openCreateProvider\}\s+type="primary"/);
  assert.match(pane, /\{caps\.canTest \? \(\s*<Button\s+onClick=\{\(\) => void runAllTests\(\)\}/);
  assert.match(pane, /actionLabel=\{copy\.newProvider\}\s+canCreate=\{caps\.canCreate\}/);
  assert.match(pane, /canCreate=\{caps\.canCreate\}\s+canEdit=\{caps\.canEdit\}\s+canDelete=\{caps\.canDelete\}\s+canTest=\{caps\.canTest\}/);
  assert.match(pane, /<ModelConfigRoutingPanel\s+routing=\{routing\}\s+models=\{models\}\s+canEdit=\{caps\.canEdit\}/);
  // 未归属服务商的历史记录只读展示：连通性测试仍随 test。
  assert.match(pane, /result=\{results\[model\.id\]\}\s+canTest=\{caps\.canTest\}/);

  // 服务商卡片：添加模型随 create，探测随 test；编辑 / 启停 / 删除收敛进更多菜单且仍逐项门控。
  assert.match(providerCard, /\{canCreate \? \([\s\S]*?onClick=\{\(\) => onAddModel\(provider\)\}/);
  assert.match(providerCard, /\{canTest \? \([\s\S]*?onClick=\{\(\) => onProbe\(provider\)\}/);
  assert.match(providerCard, /if \(canEdit\) \{\s*providerActionItems\.push\([\s\S]*?onClick: \(\) => onEdit\(provider\),[\s\S]*?disabled: toggling,[\s\S]*?onClick: \(\) => onToggleEnabled\(provider, !provider\.enabled\),/);
  assert.match(providerCard, /if \(canDelete\) \{\s*providerActionItems\.push\([\s\S]*?danger: true,[\s\S]*?onClick: \(\) => onDelete\(provider\),/);
  assert.match(providerCard, /<Dropdown menu=\{\{ items: providerActionItems \}\} trigger=\{\['click'\]\}>/);
  assert.doesNotMatch(providerCard, /canWrite/, '服务商卡片不再用单个 canWrite 包打天下');

  // 模型行：连通性测试随 test；停用 / 删除收敛进更多菜单且仍逐项门控；只读用户可展开查看但表单整体只读、没有保存。
  assert.match(modelRow, /\{canTest \? \([\s\S]*?onClick=\{\(\) => onTest\(model\)\}/);
  assert.match(modelRow, /if \(canEdit\) \{\s*modelActionItems\.push\([\s\S]*?onClick: \(\) => onToggleEnabled\(model, !model\.enabled\),/);
  assert.match(modelRow, /if \(canDelete\) \{\s*modelActionItems\.push\([\s\S]*?danger: true,[\s\S]*?onClick: \(\) => onDelete\(model\),/);
  assert.match(modelRow, /<Dropdown menu=\{\{ items: modelActionItems \}\} trigger=\{\['click'\]\}>/);
  assert.match(modelRow, /<fieldset className="mcfg-row-fields" disabled=\{!canEdit \|\| saving\}>/);
  // WHTEST-1430：prettier 把 JSX 属性折成每属性一行，断言改换行稳健（门控语义不变）。
  assert.match(modelRow, /\{canEdit \? \(\s*<button\s+type="submit"\s+className="btn btn-primary"\s+disabled=\{saving\}\s*>/, '保存只对 ai.model.edit 渲染');
  assert.doesNotMatch(modelRow, /canWrite/);

  assert.match(routing, /canEdit: boolean;/);
  assert.match(routing, /const writable = canEdit && Boolean\(routing\);/);
  assert.equal(routing.split('!writable').length - 1, 3, '跟随默认 / 保存 / 下拉三处写入口都按 canEdit');
  assert.doesNotMatch(routing, /canWrite/);

  assert.match(states, /canCreate: boolean;/);
  assert.match(states, /\{canCreate \? \(/);
  assert.match(editor, /canTest\?: boolean;/);
  assert.match(editor, /canTest = true,/);
  // dev_ui：编辑抽屉的连通性测试改 antd Button（门控不变）。
  assert.match(editor, /\{canTest \? \(\s*<Button\s+onClick=\{\(\) => void test\.run\(\)\}/);
});

// WHTEST-1429：ModelConfigPane 曾残留未使用的 ModelConfigRefreshIcon 导入卡死 tsc 门禁——
// 回归守卫：图标导入必须逐个在页内被渲染，禁止死导入。
test('ModelConfigPane icon imports are all rendered, no dead import (WHTEST-1429)', () => {
  const pane = read('pages/settings/panes/models/ModelConfigPane.tsx');
  const m = pane.match(/import \{([^}]*)\} from ['"]\.\/ModelConfigIcons['"]/);
  assert.ok(m, 'ModelConfigPane must import icons explicitly');
  const names = m[1].split(',').map((s) => s.trim()).filter(Boolean);
  assert.ok(names.length > 0);
  for (const name of names) {
    assert.match(pane, new RegExp(`<${name}[\\s/]`), `${name} must be rendered inside ModelConfigPane`);
  }
});

test('MCP：列表行 / 弹窗 / 工具清单 / 平台面板按 ai.mcp 的动作点显隐，私有项自助', () => {
  const pane = read('pages/settings/panes/mcp/McpServersPane.tsx');
  const panel = read('pages/settings/panes/mcp/McpServers.ExternalPanel.tsx');
  const dialog = read('pages/settings/panes/mcp/McpServers.AddServerDialog.tsx');
  const serverPane = read('pages/settings/panes/mcp/McpServerPane.tsx');
  const platform = read('pages/settings/panes/mcp/McpServers.PlatformPanel.tsx');

  assert.match(pane, /const caps = mcpActionCaps\(can\);/);
  assert.match(pane, /caps=\{caps\}/);
  assert.match(pane, /canCreate=\{caps\.canCreate\}/);
  // 工具清单弹窗页脚的「刷新工具」不再按 canTestExternalServer 显隐（dev_ui 起的产品口径，2026-12-23
  // 确认保留；公共项越权刷新由服务端按 ai.mcp.test 拒绝）；新增后的自动握手仍按同一口径放行。
  // 文案经 paneCopy.refreshTools 下发，正则锚按钮本体（onClick + 行忙 disabled + RefreshCcw 图标）。
  assert.match(
    pane,
    /<Button\s+htmlType="button"\s+onClick=\{\(\) => void testExternal\(inspectingServer\)\}\s+disabled=\{rowBusy\?\.id === inspectingServer\.id && rowBusy\.kind === 'test'\}\s*>\s*<RefreshCcw/,
  );
  assert.match(pane, /if \(!isEdit && canTestExternalServer\(saved, caps\)\) void testExternal\(saved\);/, '新建后的自动握手同属连接测试');
  // 「添加服务」入口不设点：私有 MCP 任何登录用户可自建（WHTEST-1430 antd 化后皮肤类名由主题接管）。
  assert.match(pane, /<Button\s+htmlType="button"\s+onClick=\{\(\) => \{\s*setEditingServer\(null\);\s*setAddOpen\(true\);/);

  assert.match(panel, /caps: McpActionCaps;/);
  assert.match(panel, /const canEdit = canEditExternalServer\(server, caps\);/);
  assert.match(panel, /const canDelete = canDeleteExternalServer\(server, caps\);/);
  assert.match(panel, /const canTest = canTestExternalServer\(server, caps\);/);
  // 行内动作（dev_ui 起为条件渲染的小按钮）：OAuth 授权 / 连接测试按 ai.mcp.test，
  // 编辑按 ai.mcp.edit，删除按 ai.mcp.delete；公共项越权仍由服务端逐条拒绝。
  assert.match(panel, /\{canTest \? \(\s*<Button\s+key="authorize"\s+htmlType="button"\s+disabled=\{rowDisabled\}\s+onClick=\{\(\) => onAuthorize\(server\)\}/, 'OAuth 授权按 ai.mcp.test');
  assert.match(panel, /\{canTest \? \(\s*<Button\s+key="test"\s+htmlType="button"\s+disabled=\{rowDisabled\}\s+onClick=\{\(\) => onTest\(server\)\}/);
  assert.match(panel, /\{canEdit \? \(\s*<Button\s+key="edit"\s+htmlType="button"\s+disabled=\{rowDisabled\}\s+onClick=\{\(\) => onEdit\(server\)\}/);
  assert.match(panel, /\{canDelete \? \(\s*<Button\s+key="delete"\s+htmlType="button"\s+danger\s+disabled=\{rowDisabled\}\s+onClick=\{\(\) => onDelete\(server\)\}/);

  assert.match(dialog, /canCreate = canCreateProp \?\? can\('ai\.mcp\.create'\);/);

  assert.match(serverPane, /const canEdit = can\('ai\.mcp\.edit'\);\s*const canTest = can\('ai\.mcp\.test'\);/);
  assert.match(serverPane, /canEdit=\{canEdit\}\s+canTest=\{canTest\}/);
  assert.match(platform, /disabled=\{!canEdit \|\| togglingPlatform\}/, '平台 MCP 启停 = ai.mcp.edit');
  // 令牌轮换 2026-12-23 起登录即可（个人令牌按用户隔离，WHTEST-1301），不再按 ai.mcp.edit 门控。
  assert.match(platform, /<Button\s+className="btn btn-ghost"\s+onClick=\{onRegenerate\}\s+disabled=\{regenerating\}/, '令牌轮换登录即可');
  assert.match(platform, /disabled=\{!canEdit \|\| busyTool === tool\.name/, '工具开关 = ai.mcp.edit（可叠加行忙 / 组忙条件）');
  assert.match(platform, /\{canTest \? \(\s*<Button\s+htmlType="button"\s+className="btn"\s+onClick=\{onTest\}\s+disabled=\{testing\}\s*>/, '测试调用 = ai.mcp.test');
});

test('技能：行内开关 / 卸载 / 更新包 / SkillHub 配置与测试按 ai.skill 的动作点显隐，私有项自助', () => {
  const pane = read('pages/settings/panes/skills/SkillsPane.tsx');
  const drawer = read('pages/settings/panes/skills/SkillsDetailDrawer.tsx');
  const hub = read('pages/settings/panes/skills/SkillsHubSettings.tsx');
  const dialog = read('pages/settings/panes/skills/SkillsImportDialog.tsx');

  assert.match(pane, /const caps = skillActionCaps\(can\);/);
  assert.match(pane, /disabled=\{!canSwitchScope \|\| scopeBusyId === skill\.id\}/);
  // dev_ui 后 disabled 直接内联 canDeleteSkill（同一 ai.skill.delete 判定）。
  assert.match(pane, /aria-label=\{copy\.table\.uninstallAction\(skill\.name\)\}\s+disabled=\{!canDeleteSkill\(skill, caps\)\}\s+onClick=\{\(\) => setPending\(\{ kind: ["']delete["'], skill \}\)\}/, '卸载 = ai.skill.delete');
  // 工具条「配置 SkillHub」与市场页加载失败后的「去配置」两处入口都是 ai.skill.edit。
  assert.equal(
    pane.split('disabled={!caps.canEdit}\n                onClick={() => setHubOpen(true)}').length - 1 +
      pane.split('disabled={!caps.canEdit}\n                  onClick={() => setHubOpen(true)}').length - 1,
    2,
    '配置 SkillHub 的两个入口 = ai.skill.edit',
  );
  assert.match(pane, /canTest=\{caps\.canTest\}/, 'SkillHub 连接测试 = ai.skill.test');
  assert.match(pane, /canCreate=\{caps\.canCreate\}/);
  // 「导入 / 新建」与市场「安装」入口不设点：私有技能任何登录用户可自建。
  assert.match(pane, /<div className="page-actions">\s*<Button\s+htmlType="button"\s+onClick=\{\(\) => \{\s*setUpdateTarget\(null\);\s*setImportOpen\(true\);/);
  assert.match(pane, /\{installedHere \? null : \(\s*<Button\s+className="btn btn-sm btn-primary"\s+htmlType="button"\s+onClick=\{\(\) => setPending\(\{ kind: ["']install["'], skill: item \}\)\}/);

  assert.match(drawer, /disabled=\{!canEdit\}/, '启停 = ai.skill.edit');
  assert.match(drawer, /\{canDelete \? \(\s*<Button[\s\S]*?onClick=\{\(\) => onDelete\(skill\)\}/);
  assert.match(drawer, /\{canEdit \? \(\s*<Button[\s\S]*?onClick=\{\(\) => onUpdatePackage\(skill\)\}/);
  assert.match(hub, /canTest\?: boolean;/);
  assert.match(hub, /\{canTest \? \(\s*<Button\s+className="btn btn-sm skl-hub-test"/);
  assert.match(dialog, /canCreate: boolean;/);
});

test('流程 SOP：新建 / 复制 = sop.create，编辑·设为默认 = sop.edit，删除 = sop.delete', () => {
  const pane = read('pages/settings/panes/sops/WorkflowSopsPane.tsx');
  assert.match(pane, /const caps = sopActionCaps\(can\);/);
  assert.match(pane, /const readOnly = isSopReadOnly\(caps, draft, isCreating\);/);
  // WHTEST-1492：prettier 把布尔表达式折行，断言改为换行稳健；按钮类名随 dev_ui 收敛（btn-sm 由皮肤接管）。
  // 专项内置模板不可直接设默认（后续追加的 !builtin 门槛）不在此钉，只钉 canEdit 门槛与既有四条件。
  assert.match(pane, /const canSetDefault =\s*caps\.canEdit\s*&&\s*!isCreating\s*&&\s*activeSop !== null\s*&&\s*!activeSop\.isDefault/);
  assert.match(pane, /const canDuplicate =\s*caps\.canCreate && !isCreating && activeSop !== null;/);
  assert.match(pane, /const canDelete =\s*caps\.canDelete && !isCreating && activeSop !== null && !activeSop\.builtin;/);
  assert.match(pane, /const showDetailActions =\s*canSetDefault \|\| canDuplicate \|\| canDelete \|\| !readOnly;/);
  assert.match(pane, /\{caps\.canCreate \? \(\s*<Button\s+htmlType="button"\s+className="btn btn-primary[^"]*sops-create-btn"/);
  assert.match(pane, /\{showDetailActions \? \(\s*<div className="sops-detail-actions">\s*\{canSetDefault \? \(/);
  assert.match(pane, /\{canDuplicate \? \(\s*<Button[\s\S]*?onClick=\{\(\) => void handleDuplicate\(\)\}/);
  assert.match(pane, /\{canDelete \? \(\s*<Button\s+htmlType="button"\s+className="btn btn-danger[^"]*"/);
  assert.match(pane, /if \(!activeSop \|\| activeSop\.builtin \|\| !caps\.canDelete \|\| busy\) return;/);
  assert.match(pane, /if \(!activeSop \|\| !caps\.canCreate \|\| busy\) return;/);
  assert.match(pane, /if \(!activeSop \|\| !caps\.canEdit \|\| busy \|\| activeSop\.isDefault\) return;/);
  assert.doesNotMatch(pane, /ai\.model\.manage/, 'SOP 不再借 ai.model.manage 判定');
});

test('工具审批规则：审批偏好登录即可（ai.approval.* 已退役），保存按钮不设能力位', () => {
  const pane = read('pages/settings/panes/approvals/ToolApprovalPane.tsx');
  assert.doesNotMatch(pane, /ai\.approval\.|useComposition|can\(/, '分区不再读任何能力位');
  assert.match(pane, /disabled=\{!dirty \|\| saving \|\| !base\}/);
});

test('对话与快捷对话：提示词模板按 chat.prompt.* 显隐，审批裁决按 approval.decide，插件工坊按 plugin.edit', () => {
  const drawer = read('pages/chat/ChatPage.prompts.tsx');
  const chatPage = read('pages/chat/ChatPage.tsx');
  const card = read('pages/chat/ChatApprovalActions.tsx');
  const quick = read('host/quickchat/QuickChatWidget.tsx');
  const quickMessages = read('host/quickchat/QuickChatWidget.messages.tsx');

  // 提示词抽屉：新建 / 复制 = create，编辑 = edit，删除 = delete；主会话专属提示词的编辑 / 恢复默认不设点。
  assert.match(drawer, /canCreate\?: boolean;[\s\S]*?canEdit\?: boolean;[\s\S]*?canDelete\?: boolean;/);
  // 提示词抽屉工具条的「新建提示词」不再按 canCreate 显隐（dev_ui 起的产品口径，2026-12-23 确认保留）；
  // 行内的复制 / 编辑 / 删除仍逐项按各自的能力位显隐。
  assert.match(drawer, /<Button htmlType="button" onClick=\{startCreate\} disabled=\{saving\} type="primary">/);
  assert.match(drawer, /\{canEdit \|\| canCreate \|\| canDelete \? \(\s*<div className="chat-prompt-row-actions">/);
  assert.match(drawer, /\{canEdit \? \(\s*<button\s+className="btn btn-sm btn-ghost"\s+type="button"\s+disabled=\{busy\}\s+onClick=\{\(\) => startEdit\(prompt\)\}/);
  assert.match(drawer, /\{canCreate \? \(\s*<button[\s\S]*?onClick=\{\(\) => void runAction\(\(\) => onDuplicate\(prompt\)\)\}/);
  assert.match(drawer, /\{canDelete \? \(\s*<button\s+className="btn btn-sm btn-ghost chat-danger-icon"/);
  assert.match(drawer, /onClick=\{\(\) => startEdit\(mainPrompt\)\}/, '主会话专属提示词的自助编辑保留');

  // 两处调用方都把能力位交给抽屉。
  for (const [name, source] of [
    ['ChatPage', chatPage],
    ['QuickChatWidget', quick],
  ] as const) {
    assert.match(source, /const caps = chatActionCaps\(can\);/, name);
    assert.match(source, /canCreate=\{caps\.canCreatePrompt\}\s+canEdit=\{caps\.canEditPrompt\}\s+canDelete=\{caps\.canDeletePrompt\}/, name);
    assert.match(source, /canPluginBuilder = caps\.canBuildPlugin;/, name + ' 插件工坊 = plugin.edit');
    // WHTEST-1270：对话内审批显隐收口在 canDecideInChatApproval（approval.decide 或会话主人）。
    assert.match(source, /const canDecideInChat = canDecideInChatApproval\(\{/, name + ' 用统一口径函数');
    assert.match(
      source,
      /onResolveApproval=\{\s*canDecideInChat\s*\? \(reqId, decision\) => void resolveApproval\(reqId, decision\)\s*: undefined\s*\}/,
      name + ' 裁决回调按统一口径传递',
    );
    assert.match(source, /onRe(?:initiate|issue)Approval=\{canDecideInChat \? re(?:issueApproval|approve) : undefined\}/, name + ' 重新发起审批同口径');
  }
  assert.match(quick, /import \{ canDecideInChatApproval, chatActionCaps \} from '\.\.\/\.\.\/pages\/chat\/chatActionCaps';/);
  assert.match(chatPage, /import \{ canDecideInChatApproval, chatActionCaps \} from '\.\/chatActionCaps';/);
  assert.match(quickMessages, /onResolveApproval\?: \(requestId: string, decision: 'allow' \| 'deny'\) => void;/);
  assert.equal(quickMessages.split('onReissueApproval?: (requestId: string) => void;').length - 1, 2, '快捷对话两处都把重新发起审批改成可选');

  // 审批卡片：没有裁决能力位时不渲染任何审批动作（裁决与「重新发起审批」同属 approval.decide）。
  assert.match(card, /canDecide\?: boolean;/);
  assert.match(card, /const decideAllowed = canDecide && Boolean\(onResolveApproval \|\| onReinitiateApproval\);/);
  assert.match(card, /const showActions = countdown\.isApprovalCard && decideAllowed;/);
  assert.match(card, /\{canDecide && onResolveApproval \? \(\s*<div className="chat-apr-btn-group">\s*<button\s+className="chat-apr-btn-disabled"/);

  // 对话里的插件工坊入口与草稿卡随 plugin.edit（清单 §4）。
  assert.match(read('pages/chat/ChatPluginDraftCard.tsx'), /const canManage = can\('plugin\.edit'\);/);
  const voice = read('pages/chat/ChatComposerVoiceAction.tsx');
  assert.equal(voice.split("can('plugin.edit')").length - 1, 2, '语音入口的两处读取都换成 plugin.edit');
});

test('项目层：四个列表页早已按 manage 点显隐；写域里不再读 project.write', () => {
  const caps = read('pages/project/shared/useConfigCaps.ts');
  for (const point of [
    'project.repo.manage',
    'project.secret.manage',
    'project.version.manage',
    'project.edit',
    'project.member.manage',
    'project.policy.manage',
  ]) {
    assert.ok(caps.includes("can('" + point + "')"), point);
  }
  assert.match(read('pages/project/environments/EnvironmentsPage.tsx'), /useCapability\('project\.environment\.manage'\)/);
});

/* ---------- 4. 角色面板「成员」入口（WHTEST-1204） ---------- */

test('角色面板成员入口：user.view 或任一治理写动作即可见（部分持有的新式角色不缺按钮，WHTEST-1204）', () => {
  // 治理写动作清单从 routes.ts 原样抽出（routes.ts 依赖 React 组件无法在 node 里直接 import）。
  const routesSrc = read('routes.ts');
  const govStart = routesSrc.indexOf('const GOVERNANCE_WRITE_POINTS = [');
  const govEnd = routesSrc.indexOf('] as const;', govStart);
  assert.ok(govStart >= 0 && govEnd > govStart, 'routes.ts 里找不到 GOVERNANCE_WRITE_POINTS');
  const points = new Function(
    'return ' + routesSrc.slice(govStart + 'const GOVERNANCE_WRITE_POINTS = '.length, govEnd + 1) + ';',
  )() as string[];

  const paneSrc = read('pages/settings/panes/roles/RoleManagementPane.tsx');
  // 与 routes.ts 侧栏菜单共用同一常量（对齐服务端 _USERS_READ_POINTS），不再读旧模块级别名。
  assert.match(paneSrc, /import \{ GOVERNANCE_WRITE_POINTS \} from '\.\.\/\.\.\/\.\.\/\.\.\/routes';/);
  assert.doesNotMatch(paneSrc, /can\('(?:org|role)\.manage'\)/, '角色面板不得再按 org.manage / role.manage 旧别名门控');

  // 抽出面板里真实的 canViewMembers 判定表达式求值，锁定「部分持有」场景。
  const start = paneSrc.indexOf('const canViewMembers = ');
  const end = paneSrc.indexOf(';', start);
  assert.ok(start >= 0 && end > start, '找不到 canViewMembers 判定');
  const canViewMembers = new Function(
    'can',
    'GOVERNANCE_WRITE_POINTS',
    'return (' + paneSrc.slice(start + 'const canViewMembers = '.length, end) + ');',
  ) as (can: (flag: string) => boolean, points: readonly string[]) => boolean;
  const held = (flags: string[]) => canViewMembers((flag) => flags.includes(flag), points);

  // 缺陷主场景：仅持任一治理写动作点（如仅 role.create，未持 user.view，也未完整持有旧别名）也放行。
  for (const point of points) {
    assert.equal(held([point]), true, '仅持 ' + point + ' 应能看到成员入口');
  }
  assert.equal(held(['user.view']), true, 'user.view 持有者照常可见');
  assert.equal(held(['user.view', 'role.create']), true, '组合持有同样可见');
  // WHTEST-730 口径不回退：只读角色 / 只读组织点仍不跨页看成员；无关点与未下发 composition 均不放行。
  assert.equal(held(['role.view']), false);
  assert.equal(held(['org.view']), false);
  assert.equal(held(['project.view']), false);
  assert.equal(held([]), false);
});
