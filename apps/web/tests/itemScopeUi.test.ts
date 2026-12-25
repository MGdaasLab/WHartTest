/**
 * 公共 / 私有（严格私有：管理员也看不到他人私有项）—— Skills / 外部 MCP / 执行节点三页的 UI 契约回归。
 *
 * 后端契约：列表 GET 带 scope=all|public|private，记录带 scope / ownerUserId；创建 / 更新 body 可带 scope，
 * 未传时服务端按「有管理权限默认 public、否则 private」；无管理权限建 / 改公共 → 403 public_item_forbidden，
 * 他人私有 → 404。前端只装配：页面列表不传 scope 过滤（默认展示当前用户全部可见数据：公共 + 本人私有），
 * 顶部工具条不再放公共 / 私有切换控件；弹窗带「可见范围」单选（不能新建公共项时只剩「私有」并给说明）；
 * 每一行在独立的「私有」列里放与「启用」同款的 switch 开关（打开=私有、关闭=公共，直接切换该条目的可见范围：
 * POST …/skills/{id}/scope、PUT …/mcp/external/{id}、POST …/nodes/{id}/scope；没有对应动作点的行禁用并提示，
 * 失败走各页 describeXxxScopeError）；无管理权限也能看到「新建」入口并改 / 删 / 开关自己的私有项。
 *
 * 按钮级权限（docs/PERMISSION-ACTIONS.md §2）：Skills / 外部 MCP 的管理动作已从 ai.*.manage 拆成
 * create / edit / delete / test，判定在各自的 *.caps.ts（McpServers.caps.ts / Skills.caps.ts，纯函数另有单测），
 * 这里锁住页面接线：公共项按动作点、私有项自助；执行节点同样按动作点（接入 = node.create、范围切换 = node.edit，
 * 判定在 Nodes.caps.ts）。
 *
 * 这里沿用仓库里读源码做断言的写法；文案词典则 strip 类型后直接求值，校验 zh / en 键形一致。
 */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import { stripTypeScriptTypes } from 'node:module';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const webSrc = path.resolve(__dirname, '../src');

const read = (rel: string): string => fs.readFileSync(path.join(webSrc, rel), 'utf8');

const skillsApi = read('pages/settings/panes/skills/SkillsApi.ts');
const skillsCatalog = read('pages/settings/panes/skills/SkillsCatalog.ts');
const skillsCopy = read('pages/settings/panes/skills/Skills.copy.ts');
const skillsPane = read('pages/settings/panes/skills/SkillsPane.tsx');
const skillsDrawer = read('pages/settings/panes/skills/SkillsDetailDrawer.tsx');
const skillsImport = read('pages/settings/panes/skills/SkillsImportDialog.tsx');
const skillsCss = read('pages/settings/panes/skills/SkillsPane.css');

const mcpApi = read('pages/settings/panes/mcp/McpServers.api.ts');
const mcpTypes = read('pages/settings/panes/mcp/McpServers.types.ts');
const mcpHooks = read('pages/settings/panes/mcp/McpServers.hooks.ts');
const mcpPanel = read('pages/settings/panes/mcp/McpServers.ExternalPanel.tsx');
const mcpPane = read('pages/settings/panes/mcp/McpServersPane.tsx');
const mcpDialog = read('pages/settings/panes/mcp/McpServers.AddServerDialog.tsx');
const mcpCss = read('pages/settings/panes/mcp/McpServersPane.css');

const nodesApi = read('pages/nodes/Nodes.api.ts');
const nodesTypes = read('pages/nodes/Nodes.types.ts');
const nodesCopySrc = read('pages/nodes/Nodes.copy.ts');
const nodesPane = read('pages/nodes/NodesPane.tsx');
const nodesDialog = read('pages/nodes/ConnectNodeDialog.tsx');
const nodesCss = read('pages/nodes/NodesPane.css');

const themeCss = read('styles/_theme.scss');

/* ---------- 文案词典求值（strip 类型后直接运行，zh / en 键形必须一致） ---------- */

type Dict = { [key: string]: unknown };

function evalModule(src: string, exported: string): unknown {
  // 去掉行首 export（const / function），把模块改写成可求值的函数体。
  const js = stripTypeScriptTypes(src).replace(/^export /gm, '');
  return new Function(js + '\nreturn ' + exported + ';')();
}

function keyShape(value: unknown, prefix = ''): string[] {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return [prefix];
  const obj = value as Dict;
  return Object.keys(obj)
    .sort()
    .flatMap((key) => keyShape(obj[key], prefix ? prefix + '.' + key : key));
}

const SKILLS_COPY = evalModule(skillsCopy, 'SKILLS_COPY') as Record<'zh' | 'en', Dict>;
const NODES_COPY = evalModule(nodesCopySrc, 'NODES_COPY') as Record<'zh' | 'en', Dict>;

// MCP_SCOPE_COPY 的结尾现在是 `} satisfies Record<Language, {...}>`（多行类型注解）：
// 与下面 evalConst 同一截取口径（对象字面量本身可求值，satisfies 子句由 strip 类型处理）。
const MCP_SCOPE_COPY = evalConst(mcpPanel, 'MCP_SCOPE_COPY') as unknown as Record<'zh' | 'en', Dict>;

const str = (dict: Dict, key: string): string => {
  const value = dict[key];
  assert.equal(typeof value, 'string', '文案 ' + key + ' 应为字符串');
  return value as string;
};

/** 从 api 文件里抠出 `export const X = {…} satisfies Record<Language, string>` 求值（整个模块依赖 lib/api，不能整体运行）。 */
function evalConst(src: string, name: string): Record<'zh' | 'en', string> {
  const start = src.indexOf('export const ' + name + ' = {');
  assert.ok(start >= 0, '找不到 ' + name);
  const end = src.indexOf('} satisfies', start) + 1;
  return evalModule(src.slice(start, end), name) as Record<'zh' | 'en', string>;
}

const SKILL_SCOPE_FORBIDDEN = evalConst(skillsApi, 'SKILL_SCOPE_FORBIDDEN_COPY');
const MCP_SCOPE_FORBIDDEN = evalConst(mcpApi, 'MCP_SCOPE_FORBIDDEN_COPY');

/** 行内可见范围开关的权限提示：禁用态 title 与 403 public_item_forbidden 共用这一句。 */
const SCOPE_FORBIDDEN = {
  zh: '仅管理员可修改可见范围',
  en: 'Only administrators can change visibility',
} as const;

const SCOPE_WORDS = {
  zh: { visibility: '可见范围', public: '公共', private: '私有', onlyAdmins: '仅管理员可创建公共项' },
  en: { visibility: 'Visibility', public: 'Public', private: 'Private', onlyAdmins: 'Only administrators can create public items' },
} as const;

test('文案词典 zh / en 键形一致（漏配英文即失败）', () => {
  const dicts: Array<[string, Record<'zh' | 'en', Dict>]> = [
    ['SKILLS_COPY', SKILLS_COPY],
    ['NODES_COPY', NODES_COPY],
    ['MCP_SCOPE_COPY', MCP_SCOPE_COPY],
  ];
  for (const [name, dict] of dicts) {
    assert.deepEqual(keyShape(dict.en), keyShape(dict.zh), name + ' 的 en 键与 zh 不一致');
  }
});

test('Skills：表格列 / 详情抽屉徽标 / 弹窗单选 / 管理员说明的文案 zh、en 齐全', () => {
  for (const lang of ['zh', 'en'] as const) {
    const words = SCOPE_WORDS[lang];
    const scope = SKILLS_COPY[lang].scope as Dict;
    assert.equal('all' in scope, false, 'Skills 胶囊不再有「全部」档文案');
    assert.equal(str(scope, 'label'), words.visibility);
    assert.equal(str(scope, 'public'), words.public);
    assert.equal(str(scope, 'private'), words.private);
    assert.equal(str(scope, 'privateBadge'), words.private);
    const table = SKILLS_COPY[lang].table as Dict;
    assert.equal(str(table, 'visibility'), words.private);
    const dialog = SKILLS_COPY[lang].importDialog as Dict;
    assert.equal(str(dialog, 'scopeLabel'), lang === 'zh' ? '可见范围' : 'Visibility');
    assert.equal(str(dialog, 'scopePublic'), words.public);
    assert.equal(str(dialog, 'scopePrivate'), words.private);
    assert.equal(str(dialog, 'scopePublicOnlyAdmins'), words.onlyAdmins);
  }
});

test('外部 MCP：筛选 / 弹窗单选 / 管理员说明的文案 zh、en 齐全', () => {
  for (const lang of ['zh', 'en'] as const) {
    const words = SCOPE_WORDS[lang];
    const scope = MCP_SCOPE_COPY[lang];
    assert.equal('all' in scope, false, '外部 MCP 胶囊不再有「全部」档文案');
    assert.equal(str(scope, 'label'), words.visibility);
    assert.equal(str(scope, 'public'), words.public);
    assert.equal(str(scope, 'private'), words.private);
    assert.equal('privateBadge' in scope, false, '行内徽标已换成胶囊开关，不再有徽标文案');
    assert.equal(str(scope, 'scopeLabel'), lang === 'zh' ? '可见范围' : 'Visibility');
    assert.equal(str(scope, 'scopePublic'), words.public);
    assert.equal(str(scope, 'scopePrivate'), words.private);
    assert.equal(str(scope, 'scopePublicOnlyAdmins'), words.onlyAdmins);
    assert.equal(str(scope, 'dismiss'), lang === 'zh' ? '关闭' : 'Dismiss');
  }
  assert.match(mcpPanel, /satisfies Record<\s*Language,\s*\{/);
});

test('执行节点：表格列 / 弹窗单选 / 管理员说明的文案 zh、en 齐全', () => {
  for (const lang of ['zh', 'en'] as const) {
    const words = SCOPE_WORDS[lang];
    const cols = NODES_COPY[lang].cols as Dict;
    assert.equal(str(cols, 'visibility'), words.private);
    const dialog = NODES_COPY[lang].connectDialog as Dict;
    assert.equal(str(dialog, 'scopeLegend'), lang === 'zh' ? '可见范围' : 'Visibility');
    assert.equal(str(dialog, 'scopePublic'), words.public);
    assert.equal(str(dialog, 'scopePrivate'), words.private);
    assert.equal(str(dialog, 'scopePublicOnlyAdmins'), words.onlyAdmins);
  }
  assert.match(nodesCopySrc, /Record<Language, NodesCopy>/);
  assert.match(skillsCopy, /Record<Language, SkillsCopy>/);
});

/* ---------- 列表：筛选参数随请求下发 ---------- */

test('三页列表请求默认不带 scope 过滤（展示公共 + 本人私有全部可见数据）；API 仍支持 scope 参数', () => {
  assert.match(skillsApi, /if \(query\.scope && query\.scope !== 'all'\) params\.set\('scope', query\.scope\);/);
  assert.match(skillsApi, /\/api\/v1\/ai\/skills\$\{buildQuery\(query\)\}/);
  assert.match(skillsCatalog, /fetchSkills\(\{ category, keyword \}\)/);

  assert.match(mcpApi, /if \(query\.scope && query\.scope !== 'all'\) params\.set\('scope', query\.scope\);/);
  assert.match(mcpApi, /listExternal\(query: ExternalMcpQuery\)/);
  assert.match(mcpHooks, /listExternal\(query\)/);

  assert.match(nodesApi, /if \(options\.scope && options\.scope !== 'all'\) params\.set\('scope', options\.scope\);/);
  assert.match(nodesPane, /nodesApi\.list\(\)/);
  // 既有调用方（对话节点选择器）不受影响。
  assert.match(nodesApi, /nodesApi\s*\n\s*\.list\(\{ onlineOnly: true, chatScope: true \}\)/);
});

test('三页顶部工具条已移除公共 / 私有控件，列表直接展示全部可见数据', () => {
  assert.doesNotMatch(skillsPane, /ScopeCapsule|skl-scope-filter/);
  assert.doesNotMatch(skillsCatalog, /setScope/);

  assert.doesNotMatch(mcpPanel, /ScopeCapsule|mcp-scope-filter/);
  assert.doesNotMatch(mcpHooks, /setScope/);

  assert.doesNotMatch(nodesPane, /ScopeCapsule|nodes-scope-filter/);
  assert.doesNotMatch(nodesPane, /scopeFilter|setScopeFilter/);

  // 旧的三档分段控件与「全部」文案在各页彻底移除。
  for (const src of [skillsPane, mcpPanel, nodesPane]) {
    assert.doesNotMatch(src, /SCOPE_FILTERS/);
    assert.doesNotMatch(src, /segmented (skl|mcp|nodes)-scope-filter/);
    assert.doesNotMatch(src, /scope\.(filterLabel|filters\[|all\b)/);
  }
  assert.equal(fs.existsSync(path.join(webSrc, 'pages/settings/panes/shared/ScopeCapsule.tsx')), false);
  assert.doesNotMatch(themeCss, /\.scope-capsule\b/);
  // ItemScopeFilter 仍保留 'all' 只为接口兼容：请求侧的 all 不下发守卫原样保留。
  assert.match(skillsApi, /export type ItemScopeFilter = 'all' \| ItemScope;/);
  assert.match(mcpTypes, /export type ItemScopeFilter = 'all' \| ItemScope;/);
  assert.match(nodesTypes, /export type ItemScopeFilter = 'all' \| ItemScope;/);
});

test('执行节点页的过滤栏带语义 search 地标：带 aria-label 的原生 <search> 容器只包搜索输入', () => {
  assert.match(nodesPane, /<search className="search-box" aria-label=\{copy\.searchLabel\}>/);
  assert.match(nodesPane, /<label htmlFor=\{searchId\} className="sr-only">\s*\{copy\.searchLabel\}\s*<\/label>\s*<Input\s+id=\{searchId\}/);
  // 状态筛选（Segmented）留在地标外：search 地标只承载搜索控件。
  assert.match(nodesPane, /\/>\s*<search className="search-box"/);
});

/* ---------- 行内：「私有」switch 开关（打开=私有、关闭=公共） ---------- */

/**
 * 行内可见范围开关（antd Switch，dev_ui 样式；打开=私有、关闭=公共）：禁用态与 title 按各自动作点门控
 * （Skills / 外部 MCP：私有改公共 = ai.*.create、公共改私有 = ai.*.edit；执行节点 = node.edit；判定见各自 *.caps.ts）；提交中该行禁用。
 */
const ROW_SWITCH = {
  skills:
    // WHTEST-1430 同款口径：prettier 引号重排后对引号与 title 折行稳健（语义不变：开=私有、按动作点门控）。
    /<Switch\s+checked=\{skill\.scope === ['"]private['"]\}\s+disabled=\{!canSwitchScope \|\| scopeBusyId === skill\.id\}\s+aria-label=\{[\s\S]*?\}\s+title=\{\s*canSwitchScope \? undefined : SKILL_SCOPE_FORBIDDEN_COPY\[language\]\s*\}\s+onChange=\{\(checked\) =>\s*void changeSkillScope\(skill, checked \? ['"]private['"] : ['"]public['"]\)\s*\}\s*\/>/,
  mcp:
    /<Switch\s+checked=\{server\.scope === "private"\}\s+aria-label=\{[\s\S]*?\}\s+disabled=\{!canSwitchScope \|\| rowDisabled \|\| scopeBusyId === server\.id\}\s+title=\{canSwitchScope \? undefined : MCP_SCOPE_FORBIDDEN_COPY\[language\]\}\s+onChange=\{\(checked\) =>\s*void changeScope\(server, checked \? "private" : "public"\)\s*\}\s*\/>/,
  nodes:
    // WHTEST-1430：对 prettier 的引号风格与 onChange 折行稳健（语义断言不变：开=私有、按 node.edit 门控）。
    /<Switch\s+checked=\{node\.scope === ['"]private['"]\}\s+aria-label=\{[\s\S]*?\}\s+disabled=\{!canEdit \|\| scopeBusyId === node\.nodeId\}\s+title=\{canEdit \? undefined : copy\.errors\.scopeForbidden\}\s+onChange=\{\(checked\) =>\s*void changeNodeScope\(node, checked \? ['"]private['"] : ['"]public['"]\)\s*\}\s*\/>/,
};

test('三页每一行都在独立的「私有」列里渲染与启用同款的 switch（打开=私有、关闭=公共）', () => {
  assert.match(skillsPane, /title:\s*copy\.table\.visibility,\s*key:\s*["']scope["'],\s*className:\s*["']skl-col-scope["']/);
  assert.match(skillsPane, ROW_SWITCH.skills);
  assert.doesNotMatch(skillsPane, /skl-scope-badge|privateBadge/, 'Skills 行内徽标已移除（详情抽屉的只读徽标保留）');
  assert.match(skillsDrawer, /\{current\.scope === 'private' \? \(/);

  assert.match(mcpPanel, /title:\s*scopeCopy\.scopePrivate,\s*key:\s*"scope",\s*width:\s*68,\s*className:\s*"mcp-col-scope"/);
  assert.match(mcpPanel, ROW_SWITCH.mcp);
  assert.doesNotMatch(mcpPanel, /mcp-scope-badge|mcp-name-cell|privateBadge/, '外部 MCP 行内徽标与名称拼列已移除');

  assert.match(nodesPane, /title:\s*copy\.cols\.visibility,\s*key:\s*['"]visibility['"],\s*className:\s*['"]nodes-col-visibility nodes-cell-visibility['"]/);
  assert.match(nodesPane, ROW_SWITCH.nodes);
  // 操作列常显（「重新检测」是读面动作对可见行全员开放）；「移除」等写动作在 renderRowActions 里逐行裁剪（AntDesign.md §4.1：>3 收 Dropdown）。
  assert.match(nodesPane, /render: \(_, node\) => renderRowActions\(node\)/);
  // 键盘可达：可聚焦的表格区域（tabIndex=0 / role=region）始终有可达名称（caption 带 aria-labelledby 指向的 id）。
  assert.match(nodesPane, /tabIndex=\{0\}\s+role="region"\s+aria-labelledby=\{captionId\}/);
  assert.match(nodesPane, /caption=\{<span id=\{captionId\} className="sr-only">\{copy\.tableCaption\}<\/span>\}/);
  assert.doesNotMatch(nodesPane, /nodes-scope-badge|privateBadge/, '执行节点行内徽标已移除');
  assert.match(nodesCss, /\.nodes-table td\.nodes-cell-visibility::before/);
});

test('可见范围开关按动作点门控：canSwitchScope=false（私有项缺 ai.*.create、公共项缺 ai.*.edit）的行禁用并给「仅管理员可修改可见范围」title（不让用户点了才吃 403）；提交中该行也禁用', () => {
  assert.match(skillsPane, /const canSwitchScope = canSwitchSkillScope\(skill, caps\);/);
  // Skills 的 Switch 在 disabled 与 title 之间是 aria-label 表达式（antd 列定义里的属性顺序），两处都由 canSwitchScope 门控。
  assert.match(skillsPane, /disabled=\{!canSwitchScope \|\| scopeBusyId === skill\.id\}\s+aria-label=\{[\s\S]*?\}\s+title=\{\s*canSwitchScope \? undefined : SKILL_SCOPE_FORBIDDEN_COPY\[language\]\s*\}/);
  assert.match(mcpPanel, /const canSwitchScope = canSwitchExternalScope\(server, caps\);/);
  assert.match(mcpPanel, /disabled=\{!canSwitchScope \|\| rowDisabled \|\| scopeBusyId === server\.id\}\s+title=\{canSwitchScope \? undefined : MCP_SCOPE_FORBIDDEN_COPY\[language\]\}/);
  // 范围切换 = node.edit（docs/PERMISSION-ACTIONS.md §2），不再按模块级 node.manage。
  assert.match(nodesPane, /disabled=\{!canEdit \|\| scopeBusyId === node\.nodeId\}\s+title=\{canEdit \? undefined : copy\.errors\.scopeForbidden\}/);
  // 可见范围开关不再读旧的模块级管理点。
  for (const src of [skillsPane, mcpPanel, mcpDialog, skillsImport]) {
    assert.doesNotMatch(src, /ai\.(skill|mcp)\.manage/, '不得再读 ai.*.manage 别名');
  }
  for (const src of [skillsPane, mcpPanel, nodesPane]) {
    assert.doesNotMatch(src, /title=\{canModify \?/, '可见范围按管理权限而非 canModify* 门控');
  }
  // 列表行的徽标 / 名称行死样式已清；详情抽屉的 .skl-scope-badge 保留。
  assert.doesNotMatch(skillsCss, /\.skl-name-cell/);
  assert.doesNotMatch(mcpCss, /mcp-scope-badge|mcp-name-cell|mcp-name-text/);
  assert.doesNotMatch(nodesCss, /nodes-cell-title-row|nodes-scope-badge/);
  assert.match(skillsCss, /\.skl-scope-badge\s*\{/);
  assert.deepEqual(SKILL_SCOPE_FORBIDDEN, SCOPE_FORBIDDEN);
  assert.deepEqual(MCP_SCOPE_FORBIDDEN, SCOPE_FORBIDDEN);
  for (const lang of ['zh', 'en'] as const) {
    assert.equal(str(NODES_COPY[lang].errors as Dict, 'scopeForbidden'), SCOPE_FORBIDDEN[lang]);
  }
});

test('三条接口：Skill / 节点 POST …/{id}/scope，外部 MCP 复用 PUT …/external/{id}，body 都只有 { scope }', () => {
  assert.match(
    skillsApi,
    /export function setSkillScope\(skillId: string, scope: ItemScope\): Promise<SkillRecord> \{\s*return api\.request<SkillRecord>\(`\/api\/v1\/ai\/skills\/\$\{encodeURIComponent\(skillId\)\}\/scope`, \{\s*method: 'POST',\s*json: \{ scope \},\s*\}\);/,
  );
  assert.match(
    nodesApi,
    /setNodeScope\(nodeId: string, scope: ItemScope\): Promise<ExecutionNode> \{\s*return apiRequest<ExecutionNode>\(`\/api\/v1\/nodes\/\$\{encodeURIComponent\(nodeId\)\}\/scope`, \{\s*method: 'POST',\s*json: \{ scope \},\s*\}\);/,
  );
  assert.match(mcpApi, /const BASE = '\/api\/v1\/ai\/mcp';/);
  assert.match(
    mcpApi,
    /updateExternal\(serverId: string, draft: Partial<ExternalMcpDraft>\): Promise<ExternalMcpServer> \{\s*return api\s+\.request<unknown>\(`\$\{BASE\}\/external\/\$\{enc\(serverId\)\}`, \{ method: 'PUT', json: draft \}\)/,
  );
  assert.match(mcpPanel, /await mcpServersApi\.updateExternal\(server\.id, \{ scope: next \}\);/);
});

test('成功后就地更新（Skills / 外部 MCP 的列表由 hook 统一拉取 → 既有 reload；节点用返回记录更新该行），失败走 describeXxxScopeError', () => {
  assert.match(
    skillsPane,
    /if \(next === skill\.scope \|\| scopeBusyId !== null\) return;\s*setScopeBusyId\(skill\.id\);[\s\S]*?await setSkillScope\(skill\.id, next\);\s*catalog\.reload\(\);[\s\S]*?notify\(['"]danger['"], describeSkillScopeError\(err, language\)\.message\);/,
  );
  assert.match(
    mcpPanel,
    /if \(next === server\.scope \|\| scopeBusyId !== null\) return;\s*setScopeBusyId\(server\.id\);\s*setScopeError\(null\);\s*try \{\s*await mcpServersApi\.updateExternal\(server\.id, \{ scope: next \}\);\s*await reload\(\);\s*\} catch \(err\) \{\s*setScopeError\(describeMcpScopeError\(err, language\)\);/,
  );
  assert.match(
    mcpPanel,
    /\{scopeError \? \(\s*<div className="callout callout--danger inline-feedback mcp-feedback" role="alert">\s*<span>\{scopeError\}<\/span>\s*<Button\s+htmlType="button"\s+className="btn btn-sm btn-ghost"\s+onClick=\{\(\) => setScopeError\(null\)\}\s+type="text"\s+size="small"\s*>\s*\{scopeCopy\.dismiss\}/,
    '外部 MCP 的失败提示在面板内可关闭',
  );
  assert.match(
    nodesPane,
    // WHTEST-1430：prettier 会把 setItems 的三元 map 折成多行，这里只钉语义（就地更新该行 + notify + danger 提示）。
    /if \(next === node\.scope \|\| scopeBusyId !== null\) return;\s*setScopeBusyId\(node\.nodeId\);\s*try \{\s*const updated = await nodesApi\.setNodeScope\(node\.nodeId, next\);\s*setItems\(\(prev\) =>[\s\S]*?item\.nodeId === node\.nodeId \? \{ \.\.\.item, \.\.\.updated \} : item[\s\S]*?notifyNodesChanged\(\);\s*\} catch \(err\) \{\s*toast\(describeNodeScopeError\(err, language\), ['"]danger['"]\);/,
  );
  for (const src of [skillsPane, mcpPanel, nodesPane]) {
    assert.match(src, /finally \{\s*setScopeBusyId\(null\);\s*\}/, '无论成败都解除该行 busy');
  }
});

/* ---------- 记录字段归一化 ---------- */

test('记录带 scope / ownerUserId（MCP 在边界归一化，缺省按 public 只读处理）', () => {
  assert.match(skillsApi, /scope: ItemScope;\s*\/\*\* 私有项的创建者；公共项为 null。 \*\/\s*ownerUserId: string \| null;/);
  assert.match(mcpTypes, /export function asItemScope\(value: unknown\): ItemScope \{\s*return value === 'private' \? 'private' : 'public';/);
  assert.match(mcpTypes, /scope: asItemScope\(item\.scope\),\s*ownerUserId: asNullableString\(item\.ownerUserId\),/);
  assert.match(nodesTypes, /scope: ItemScope;\s*\/\*\* 私有项的创建者；公共项为 null。 \*\/\s*ownerUserId: string \| null;/);
});

/* ---------- 弹窗：可见范围单选 ---------- */

test('新建 / 编辑弹窗带「可见范围」单选；默认：可新建公共项（ai.*.create）公共、否则私有且只剩「私有」+ 一句说明；编辑态保留当前范围', () => {
  assert.match(skillsImport, /export interface SkillsImportDialogProps \{[\s\S]*?canCreate: boolean;/);
  assert.match(skillsImport, /const scopeOptions: ReadonlyArray<ItemScope> = skillScopeOptions\(canCreate, targetSkill\?\.scope \?\? null\);/);
  assert.match(skillsImport, /if \(targetSkill\) return targetSkill\.scope === 'private' \? 'private' : 'public';\s*return canCreate \? 'public' : 'private';/);
  assert.match(skillsImport, /import \{ skillScopeOptions \} from '\.\/Skills\.caps';/);
  assert.match(skillsImport, /<Radio\.Group[\s\S]*?value=\{scope\}[\s\S]*?<Radio key=\{option\} value=\{option\}>/);
  assert.match(skillsImport, /\{!canCreate \? <span className="field-hint">\{copy\.importDialog\.scopePublicOnlyAdmins\}<\/span> : null\}/);
  // 三种导入方式都把 scope 带给服务端。
  assert.match(skillsImport, /importSkillArchive\(\{[\s\S]*?scope,\s*\}\);/);
  assert.match(skillsImport, /importSkillFolder\(\{[\s\S]*?scope,\s*\}\);/);
  assert.match(skillsImport, /createSkill\(\{[\s\S]*?scope,\s*\}\);/);
  assert.equal(skillsApi.split("if (input.scope) form.set('scope', input.scope);").length - 1, 2, '压缩包与文件夹导入都带 scope');

  assert.match(mcpDialog, /canCreate\?: boolean;/);
  assert.match(mcpDialog, /const canCreate = canCreateProp \?\? can\('ai\.mcp\.create'\);/);
  assert.match(mcpDialog, /const scopeOptions: ReadonlyArray<ItemScope> = externalScopeOptions\(canCreate, server\?\.scope \?\? null\);/);
  assert.match(mcpDialog, /<Radio\.Group[\s\S]*?value=\{scope\}[\s\S]*?<Radio key=\{option\} value=\{option\}>/);
  assert.match(mcpDialog, /\{!canCreate \? <span className="field-hint">\{scopeCopy\.scopePublicOnlyAdmins\}<\/span> : null\}/);
  assert.match(mcpDialog, /updateExternal\(server\.id, \{[\s\S]*?scope,\s*\}\)/);
  assert.match(mcpDialog, /createExternal\(\{[\s\S]*?scope,\s*\}\)/);

  assert.match(nodesDialog, /canCreate\?: boolean;/);
  assert.match(nodesDialog, /const canCreate = canCreateProp \?\? holds\(can, CAP\.node\.create\);/);
  assert.match(nodesDialog, /return canCreate \? 'public' : 'private';/);
  assert.match(nodesDialog, /const scopeOptions: ReadonlyArray<ItemScope> = canCreate \? \['public', 'private'\] : \['private'\];/);
  assert.match(nodesDialog, /<Radio\.Group[\s\S]*?value=\{scope\}[\s\S]*?<Radio key=\{option\} value=\{option\}>/);
  assert.match(nodesDialog, /\{!canCreate \? <span className="field-hint">\{dc\.scopePublicOnlyAdmins\}<\/span> : null\}/);
  assert.match(nodesDialog, /mintToken\(\{[\s\S]*?ttlSeconds,\s*scope,\s*\}\)/);
  assert.match(nodesPane, /<ConnectNodeDialog\s+open=\{connectOpen\}\s+canCreate=\{canCreate\}/);
});

/* ---------- 入口与操作权限：普通用户可建私有项并管理自己的私有项 ---------- */

test('无管理权限也能看到「新建」入口（节点：node.create 或 node.exec）', () => {
  assert.doesNotMatch(skillsPane, /\{canManage \? \(\s*<button[\s\S]*?\{copy\.importBtn\}/);
  assert.match(
    skillsPane,
    /<div className="page-actions">\s*<Button\s+htmlType="button"\s+onClick=\{\(\) => \{\s*setUpdateTarget\(null\);\s*setImportOpen\(true\);\s*\}\}\s+type="primary"\s*>/,
  );
  assert.doesNotMatch(skillsPane, /className="btn btn-sm btn-primary"\s+type="button"\s+disabled=\{!canManage\}\s+onClick=\{\(\) => setPending\(\{ kind: 'install'/);

  // 外部 MCP 页头「添加服务」不再被 canManage 门控；管理权限只经 canManage 交给面板 / 弹窗决定可见范围默认值。
  assert.doesNotMatch(mcpPane, /\{canManage \? \(/);
  assert.match(
    mcpPane,
    /<div className="page-actions">\s*(?:\{\/\*[\s\S]*?\*\/\}\s*)?<Button\s+htmlType="button"\s+onClick=\{\(\) => \{\s*setEditingServer\(null\);\s*setAddOpen\(true\);\s*\}\}\s+type="primary">/,
  );
  assert.match(mcpPane, /<AddMcpServerDialog[\s\S]*?canCreate=\{caps\.canCreate\}/);

  assert.match(nodesPane, /const canConnect = canCreate \|\| canExec;/);
  assert.match(nodesPane, /\{canConnect \? \(\s*<Button\s+htmlType="button"[\s\S]*?onClick=\{\(\) => setConnectOpen\(true\)\}[\s\S]*?type="primary"/);
  // 空态按钮只在「服务端回空」时出现（本地筛选滤空不给接入入口）。
  assert.match(nodesPane, /const serverEmpty = \(items\?\.length \?\? 0\) === 0;/);
  assert.match(nodesPane, /\{serverEmpty && canConnect \? \(/);
  assert.doesNotMatch(nodesPane, /\{canCreate \? \(\s*<Button\s+htmlType="button"\s+className="btn btn-primary btn-sm"/);
});

test('改 / 删 / 开关 / 测试：公共项按各自动作点（edit / delete / test），普通用户只对自己的私有项（公共项保持只读）', () => {
  // Skills：开关（启停）与更新包 = ai.skill.edit，卸载 = ai.skill.delete；旧的单个 canManage 入参已移除。
  // dev_ui 后判定直接内联进 disabled（不再有 canEdit / canDelete 局部变量）。
  assert.doesNotMatch(skillsApi, /canModifySkill/);
  assert.equal(skillsPane.split('disabled={!canEditSkill(skill, caps)}').length - 1, 1, '启停开关按 canEditSkill 禁用');
  assert.equal(skillsPane.split('disabled={!canDeleteSkill(skill, caps)}').length - 1, 1, '卸载按 canDeleteSkill 禁用');
  assert.doesNotMatch(skillsPane, /disabled=\{!canManage\}\s+onClick=\{\(\) =>\s*setPending/);
  assert.match(skillsPane, /canEdit=\{Boolean\(\s*inspectingSkill && canEditSkill\(inspectingSkill, caps\),?\s*\)\}/);
  assert.match(skillsPane, /canDelete=\{Boolean\(\s*inspectingSkill && canDeleteSkill\(inspectingSkill, caps\),?\s*\)\}/);
  assert.match(skillsDrawer, /canEdit: boolean;/);
  assert.match(skillsDrawer, /canDelete: boolean;/);
  assert.match(skillsDrawer, /disabled=\{!canEdit\}/);
  assert.match(skillsDrawer, /\{canDelete \? \(/);
  assert.match(skillsDrawer, /\{canEdit \? \(/);
  assert.doesNotMatch(skillsDrawer, /canManage|canModify/);

  // 外部 MCP：编辑 / 启停 = ai.mcp.edit，删除 = ai.mcp.delete，测试 / OAuth = ai.mcp.test。
  assert.doesNotMatch(mcpTypes, /canModifyExternalServer/);
  assert.match(mcpPanel, /const canEdit = canEditExternalServer\(server, caps\);/);
  assert.match(mcpPanel, /const canDelete = canDeleteExternalServer\(server, caps\);/);
  assert.match(mcpPanel, /const canTest = canTestExternalServer\(server, caps\);/);
  assert.match(mcpPanel, /disabled=\{!canEdit \|\| rowDisabled\}/);
  // 行内平铺全部动作：编辑 / 测试 / OAuth / 删除逐项按能力位出现，不整体放行。
  // 测试与 OAuth 授权 = ai.mcp.test；启停 = ai.mcp.edit；删除 = ai.mcp.delete。
  assert.match(mcpPanel, /disabled=\{!canEdit \|\| rowDisabled\}/, '启停按 ai.mcp.edit');
  assert.match(mcpPanel, /\{canTest \? \(\s*<Button\s+key="authorize"[\s\S]*?onClick=\{\(\) => onAuthorize\(server\)\}/);
  assert.match(mcpPanel, /\{canTest \? \(\s*<Button\s+key="test"[\s\S]*?onClick=\{\(\) => onTest\(server\)\}/);
  assert.match(mcpPanel, /\{canEdit \? \(\s*<Button\s+key="edit"[\s\S]*?onClick=\{\(\) => onEdit\(server\)\}/);
  assert.match(mcpPanel, /\{canDelete \? \(\s*<Button\s+key="delete"[\s\S]*?danger\s+disabled=\{rowDisabled\}[\s\S]*?onClick=\{\(\) => onDelete\(server\)\}/);
  assert.doesNotMatch(mcpPanel, /<Dropdown|<Ellipsis/);
  // 空态里的「添加服务」不再只给管理者。
  assert.doesNotMatch(mcpPanel, /canManage \? \(\s*<button type="button" className="btn btn-sm btn-primary" onClick=\{onAdd\}>/);

  assert.match(nodesTypes, /return canDelete \|\| node\.scope === 'private';/);
  // 操作列常显后「移除」收进 renderRowActions：有 node.delete 或本人的私有节点才出现（危险项标 danger）。
  assert.match(nodesPane, /if \(canModifyNode\(node, canDelete\)\) \{\s*actions\.push\(\{\s*key: "remove",/);
  assert.match(nodesPane, /danger: true,\s*aria: copy\.revokeAria\(node\.name\)/, '移除按 node.delete（本人的私有节点自助）');
});

/* ---------- 错误文案 ---------- */

test('public_item_forbidden 与 404 的双语提示进了三页的错误映射', () => {
  assert.match(skillsApi, /if \(code === 'public_item_forbidden'\) \{/);
  assert.match(skillsApi, /satisfies Record<string, Record<Language, string>>/);
  assert.match(skillsApi, /if \(error\.status === 404\) \{\s*return \{ status: 404, message: SKILL_ERROR_COPY\.notFound\[language\], code \};/);

  assert.match(mcpApi, /if \(error\.code === 'public_item_forbidden'\) return MCP_ERROR_COPY\.publicItemForbidden\[language\];/);
  assert.match(mcpApi, /if \(error\.status === 404\) return MCP_ERROR_COPY\.notFound\[language\];/);
  assert.match(mcpApi, /export function describeMcpError\(error: unknown, language: Language = 'zh'\): string/);
  assert.match(mcpHooks, /describeMcpError\(err, language\)/);

  const zhCodes = (NODES_COPY.zh.errors as Dict).codes as Record<string, string>;
  const enCodes = (NODES_COPY.en.errors as Dict).codes as Record<string, string>;
  assert.match(zhCodes.public_item_forbidden ?? '', /仅管理员/);
  assert.match(enCodes.public_item_forbidden ?? '', /Only administrators/);
  assert.match(zhCodes.node_not_found ?? '', /不存在/);
  assert.match(enCodes.node_not_found ?? '', /not found/);
  assert.match(nodesApi, /if \(err\.code && copy\.codes\[err\.code\]\) return copy\.codes\[err\.code\];/);

  // 行内可见范围开关：同一错误码 public_item_forbidden 在切换语境下说「仅管理员可修改可见范围」（不带「请改为私有」），其余沿用各自的 describeXxxError。
  assert.match(skillsApi, /scopeForbidden: SKILL_SCOPE_FORBIDDEN_COPY,/);
  assert.match(skillsApi, /if \(error instanceof ApiError && error\.code === 'public_item_forbidden'\) \{\s*return \{ status: error\.status, message: SKILL_ERROR_COPY\.scopeForbidden\[language\], code: error\.code \};\s*\}\s*return describeSkillError\(error, language\);/);
  assert.match(mcpApi, /scopeForbidden: MCP_SCOPE_FORBIDDEN_COPY,/);
  assert.match(mcpApi, /if \(error instanceof ApiError && error\.code === 'public_item_forbidden'\) \{\s*return MCP_ERROR_COPY\.scopeForbidden\[language\];\s*\}\s*return describeMcpError\(error, language\);/);
  assert.match(nodesApi, /if \(err instanceof ApiError && err\.code === 'public_item_forbidden'\) return nodesCopy\(language\)\.errors\.scopeForbidden;\s*return describeNodeError\(err, language\);/);
  for (const lang of ['zh', 'en'] as const) {
    assert.equal(SKILL_SCOPE_FORBIDDEN[lang], SCOPE_FORBIDDEN[lang]);
    assert.equal(MCP_SCOPE_FORBIDDEN[lang], SCOPE_FORBIDDEN[lang]);
    assert.equal(str(NODES_COPY[lang].errors as Dict, 'scopeForbidden'), SCOPE_FORBIDDEN[lang]);
  }
});

/* ---------- 代码红线 ---------- */

test('改动文件里没有 any / @ts-ignore / @ts-expect-error', () => {
  const sources = [
    skillsApi, skillsCatalog, skillsCopy, skillsPane, skillsDrawer, skillsImport,
    mcpApi, mcpTypes, mcpHooks, mcpPanel, mcpPane, mcpDialog,
    nodesApi, nodesTypes, nodesCopySrc, nodesPane, nodesDialog,
  ];
  const forbidden = /(:\s*any\b|\bas any\b|<any>|@ts-ignore|@ts-expect-error|\bitsignore\b)/;
  for (const src of sources) {
    const hit = src.match(forbidden);
    assert.equal(hit, null, '不允许 any / ts-ignore：' + (hit ? hit[0] : ''));
  }
});

test('新增样式只用主题 token，不硬编码明暗色值', () => {
  for (const css of [skillsCss, mcpCss, nodesCss]) {
    const noComments = css.replace(/\/\*[\s\S]*?\*\//g, '');
    assert.doesNotMatch(noComments, /#[0-9a-fA-F]{3,8}\b/);
    assert.doesNotMatch(noComments, /\brgba?\s*\(/i);
  }
});
