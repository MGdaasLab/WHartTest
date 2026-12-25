import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import { buildOrgTree, type OrgBranch } from '../src/pages/settings/panes/orgs/orgUtils.ts';
import { selectableInviteOrganizations } from '../src/pages/settings/panes/users/InviteUserDialog.orgOptions.ts';
import { orgOptionLabel, orgTreeOptions } from '../src/pages/settings/panes/users/orgTreeOptions.ts';
import { builtinOrgName } from '../src/pages/settings/panes/orgs/builtinIdentityLabels.ts';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const webSrc = path.resolve(__dirname, '../src');

/** 构造最小组织记录（默认非根、无上级）。 */
function org(id: string, name: string, parentId: string | null = null, isRoot = false) {
  return { id, name, parentId, isRoot };
}

/** 组织管理页的树展开成「id + 深度」序列，用于核对两处口径一致。 */
function flattenBranches(branches: OrgBranch[], depth = 0): Array<{ id: string; depth: number }> {
  const rows: Array<{ id: string; depth: number }> = [];
  for (const branch of branches) {
    rows.push({ id: branch.org.id, depth });
    rows.push(...flattenBranches(branch.children, depth + 1));
  }
  return rows;
}

test('WHTEST-748: 所属组织选项按组织树排序——根置顶、子组织深度优先紧随上级，并给出层级', () => {
  // 接口返回顺序是打乱的，排树后必须是层级顺序。
  const items = [
    org('ORG-C1', '研发一组', 'ORG-P'),
    org('ORG-OK', '测试部', 'ORG-ROOT'),
    org('ORG-G', '前端小组', 'ORG-C1'),
    org('ORG-ROOT', '质量工程部', null, true),
    org('ORG-P', '研发部', 'ORG-ROOT'),
    org('ORG-C2', '研发二组', 'ORG-P'),
  ];
  const options = orgTreeOptions(items);
  // 同级兄弟保持接口返回顺序（与组织管理页一致）：测试部先于研发部返回。
  assert.deepEqual(
    options.map((option) => [option.org.id, option.depth]),
    [
      ['ORG-ROOT', 0],
      ['ORG-OK', 1],
      ['ORG-P', 1],
      ['ORG-C1', 2],
      ['ORG-G', 3],
      ['ORG-C2', 2],
    ],
  );
  assert.deepEqual(orgTreeOptions([]), []);
});

test('WHTEST-748: 树序与组织管理页 buildOrgTree 完全同口径（含深链 / 成环 / 缺失上级 / 重名）', () => {
  const deepChain = Array.from({ length: 9 }, (_, index) =>
    org(`ORG-L${index}`, `第${index}层`, index === 0 ? null : `ORG-L${index - 1}`, index === 0),
  );
  const fixtures = [
    [org('ORG-ROOT', '质量工程部', null, true), org('ORG-A', '研发部', 'ORG-ROOT')],
    // 超过 6 层：与组织管理页一样回到顶层兜底。
    deepChain,
    // 成环：两个组织都补到顶层，不死循环。
    [org('ORG-X', '甲', 'ORG-Y'), org('ORG-Y', '乙', 'ORG-X')],
    // 上级缺失 / 自环 / isRoot 优先。
    [org('ORG-C', '研发一组', 'ORG-MISSING')],
    [org('ORG-S', '自环组', 'ORG-S')],
    [org('ORG-R', '根组', 'ORG-ROOT', true), org('ORG-ROOT', '质量工程部', null, true)],
    // 重名组织：按 parentId 挂到指定组织，不受名称相同影响。
    [org('ORG-D1', '研发部'), org('ORG-D2', '研发部'), org('ORG-C', '研发一组', 'ORG-D2')],
  ];
  for (const items of fixtures) {
    assert.deepEqual(
      orgTreeOptions(items).map((option) => ({ id: option.org.id, depth: option.depth })),
      flattenBranches(buildOrgTree(items)),
    );
    // 每个组织恰好出现一次。
    const ids = orgTreeOptions(items).map((option) => option.org.id);
    assert.equal(new Set(ids).size, items.length);
  }
  // 父子关系只认 parentId：重名组织不会把子节点吸到第一个同名组织下。
  const duplicateNames = [
    org('ORG-D1', '研发部'),
    org('ORG-D2', '研发部'),
    org('ORG-C', '研发一组', 'ORG-D2'),
  ];
  assert.deepEqual(flattenBranches(buildOrgTree(duplicateNames)), [
    { id: 'ORG-D1', depth: 0 },
    { id: 'ORG-D2', depth: 0 },
    { id: 'ORG-C', depth: 1 },
  ]);
  assert.deepEqual(
    orgTreeOptions(duplicateNames).map((option) => ({ id: option.org.id, depth: option.depth })),
    flattenBranches(buildOrgTree(duplicateNames)),
  );
});

test('WHTEST-748: 选项文案按层级缩进（不换行空格），选项值仍是组织名', () => {
  const items = [
    org('ORG-ROOT', '质量工程部', null, true),
    org('ORG-P', '研发部', 'ORG-ROOT'),
    org('ORG-C', '研发一组', 'ORG-P'),
  ];
  const options = orgTreeOptions(items);
  assert.equal(orgOptionLabel(options[0]), '质量工程部');
  assert.equal(orgOptionLabel(options[1]), '\u00A0\u00A0\u00A0\u00A0研发部');
  assert.equal(orgOptionLabel(options[2]), '\u00A0\u00A0\u00A0\u00A0\u00A0\u00A0\u00A0\u00A0研发一组');
  // 缩进必须是不换行空格（U+00A0），普通空格会被浏览器折叠。
  assert.match(orgOptionLabel(options[2]), /^\u00A0{8}研发一组$/);
  // 文案只影响展示，提交用的组织名不变。
  assert.deepEqual(
    options.map((option) => option.org.name),
    ['质量工程部', '研发部', '研发一组'],
  );
});

test('WHTEST-2580: 内置种子组织在英文界面按语言映射显示名，缩进与选项值不变', () => {
  const options = orgTreeOptions([org('DEFAULT', '默认组织', null, true)]);
  // 弹窗调用形状：映射后的显示名作为 displayLabel 传入，缩进照常拼在前面。
  const en = orgOptionLabel(options[0], builtinOrgName(options[0].org.name, 'en'));
  assert.equal(en, 'Default Organization');
  assert.equal(orgOptionLabel(options[0], builtinOrgName(options[0].org.name, 'zh')), '默认组织');
  // 普通组织名原样返回（同名非内置数据的误映射归 WHTEST-2603，不在本断言范围）。
  const custom = orgTreeOptions([org('ORG-X', '研发部')]);
  assert.equal(orgOptionLabel(custom[0], builtinOrgName(custom[0].org.name, 'en')), '研发部');
});

test('WHTEST-748: 新建用户先过滤停用组织再排树（WHTEST-742 口径不变）', () => {
  const items = [
    org('ORG-C1', '研发一组', 'ORG-P'),
    org('ORG-ROOT', '质量工程部', null, true),
    org('ORG-P', '研发部', 'ORG-ROOT'),
    org('ORG-OK', '测试部', 'ORG-ROOT'),
  ];
  // 研发部停用：自身与子组织都不进选项，剩余组织仍按树序。
  const disabled = items.map((item) => (item.id === 'ORG-P' ? { ...item, status: '停用' } : { ...item, status: '启用' }));
  const options = orgTreeOptions(selectableInviteOrganizations(disabled));
  assert.deepEqual(
    options.map((option) => [option.org.id, option.depth]),
    [
      ['ORG-ROOT', 0],
      ['ORG-OK', 1],
    ],
  );
});

test('WHTEST-748: 新建 / 编辑成员弹窗的组织下拉接入树序展示，列表筛选不受影响', () => {
  const inviteDialog = fs.readFileSync(
    path.join(webSrc, 'pages/settings/panes/users/InviteUserDialog.tsx'),
    'utf8',
  );
  const editDialog = fs.readFileSync(
    path.join(webSrc, 'pages/settings/panes/users/EditUserDialog.tsx'),
    'utf8',
  );
  const pane = fs.readFileSync(
    path.join(webSrc, 'pages/settings/panes/users/UserManagementPane.tsx'),
    'utf8',
  );

  // 新建用户：停用过滤保留，过滤后再排树；「暂不分配」选项保留。
  assert.match(inviteDialog, /orgTreeOptions\(selectableInviteOrganizations\(organizations\)\)/);
  assert.match(inviteDialog, /\{orgOptions\.map\(\(item\)/);
  assert.match(inviteDialog, /<Select\.Option value="">\{copy\.unassignedOrg\}<\/Select\.Option>/);
  // 编辑成员：完整列表排树（不过滤停用组织），未知组织兜底选项保留。
  assert.match(editDialog, /orgTreeOptions\(organizationItems\)/);
  assert.match(editDialog, /\{organizations\.map\(\(item\)/);
  assert.match(editDialog, /!organizations\.some\(\(item\) => item\.org\.name === orgName\)/);
  // 两个弹窗的选项值仍是组织名（接口契约不变），文案走缩进标签并按语言映射内置组织。
  for (const content of [inviteDialog, editDialog]) {
    assert.match(content, /value=\{item\.org\.name\}/);
    assert.match(content, /\{orgOptionLabel\(item, builtinOrgName\(item\.org\.name, language\)\)\}/);
  }
  // 列表的组织筛选不在本缺陷范围，保持原样。
  assert.match(pane, /\{organizations\.map\(\(org\)/);
});
