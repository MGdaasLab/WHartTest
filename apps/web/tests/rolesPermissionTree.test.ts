/**
 * 角色权限树（t-761 波1 S4）：操作级权限点的三级渲染与勾选模型回归。
 * 渲染层是 Ant Design Tree（dev_ui 样式）：受控勾选与 onCheck 翻译必须仍走这里的纯函数模型，
 * 面板按钮按 role.create / role.edit / role.delete 各自的操作级点显隐。
 *
 * 契约：docs/PERMISSION-ACTIONS.md（冻结清单 §2 = 7 个菜单 / 29 个资源 / 80 个操作级点；
 * 过渡别名 §3 = 13 个带 replacedBy 的旧模块级点）。权限树只渲染 menu → resource → actions，
 * 别名与未归入菜单的点不进树；全选 / 清空只动树上的点，不清掉角色已持有的隐藏授权。
 */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import test from 'node:test';
import {
  actionDescription,
  buildPermissionTree,
  checkState,
  isLegacyAlias,
  setPoints,
  togglePoint,
  treeKeyScope,
  treePoints,
} from '../src/pages/settings/panes/roles/permissionTree.ts';
import {
  MENU_LABELS,
  RESOURCE_LABELS,
  deriveModuleTags,
  menuLabel,
  permissionSavePayload,
  resourceLabel,
} from '../src/pages/settings/panes/roles/types.ts';
import type { PermissionRow } from '../src/pages/settings/panes/roles/types.ts';

/* ---------- 冻结清单镜像（§2：menu → resource → actions，顺序即注册表顺序） ---------- */

const FROZEN: Record<string, Record<string, string[]>> = {
  'project-management': {
    project: ['view', 'create', 'edit', 'archive', 'delete'],
    'project.repo': ['manage', 'view'],
    'project.secret': ['manage', 'view'],
    'project.version': ['manage', 'view'],
    'project.environment': ['manage', 'view'],
    'project.overview': ['manage'],
    'plugin.data': ['write'],
    'project.member': ['view', 'manage'],
    'project.policy': ['view', 'manage'],
  },
  ai: {
    approval: ['view', 'decide'],
    'ai.model': ['view', 'create', 'edit', 'delete', 'test'],
    'ai.mcp': ['view', 'create', 'edit', 'delete', 'test'],
    'ai.mcp.grant': ['view'],
    'ai.skill': ['view', 'create', 'edit', 'delete', 'test'],
    // ai.approval（view / edit）已于 2026-12-23 退役：审批偏好登录即可，树里不再提供。
    sop: ['view', 'create', 'edit', 'delete'],
    'chat.prompt': ['view', 'create', 'edit', 'delete'],
  },
  nodes: { node: ['view', 'create', 'edit', 'delete', 'exec'], 'node.package': ['manage'] },
  'plugin-market': { plugin: ['view', 'install', 'edit', 'delete'], license: ['view', 'edit'] },
  'user-management': {
    user: ['view', 'create', 'edit', 'export', 'delete'],
    org: ['view', 'create', 'edit', 'export', 'delete'],
    role: ['view', 'create', 'edit', 'delete'],
    // apikey（view / create / delete）已于 2026-12-23 退役：API Key 是个人凭据，登录即可。
  },
  notifications: { notification: ['view', 'edit'] },
  'system-management': {
    audit: ['view'],
    oplog: ['read'],
    llmlog: ['read'],
    sso: ['view', 'edit'],
    'system.config': ['view', 'edit'],
  },
};

/** §3 的 13 个过渡别名（replacedBy 仅示意首项，前端只看它非空；apikey.manage / ai.approval.manage 已随目标点退役）。 */
const ALIASES: Record<string, string[]> = {
  'project.write': ['project.create', 'project.edit'],
  'ai.model.manage': ['ai.model.view'],
  'ai.mcp.manage': ['ai.mcp.view'],
  'ai.skill.manage': ['ai.skill.view'],
  'node.manage': ['node.view'],
  'plugin.manage': ['plugin.view'],
  'license.manage': ['license.view'],
  'user.manage': ['user.view'],
  'org.manage': ['org.view'],
  'role.manage': ['role.view'],
  'notification.manage': ['notification.view'],
  'sso.manage': ['sso.view'],
  'system.config.manage': ['system.config.view'],
};

/** 别名在平铺列表里的菜单归属：取其 replacedBy 首项所在的菜单。 */
function aliasMenu(alias: string): string {
  for (const [menu, resources] of Object.entries(FROZEN)) {
    for (const [resource, actions] of Object.entries(resources)) {
      if (actions.some((action) => `${resource}.${action}` === ALIASES[alias][0])) return menu;
    }
  }
  throw new Error(`别名 ${alias} 的 replacedBy 首项不在冻结清单里`);
}

function row(point: string, menu: string | null, description: string, extra: Partial<PermissionRow> = {}): PermissionRow {
  const cut = point.lastIndexOf('.');
  return {
    point,
    domain: 'test',
    menu,
    description,
    owner: 'wharttest.test',
    grants: {},
    resource: point.slice(0, cut),
    action: point.slice(cut + 1),
    ...extra,
  };
}

function frozenRows(): PermissionRow[] {
  const rows: PermissionRow[] = [];
  for (const [menu, resources] of Object.entries(FROZEN)) {
    for (const [resource, actions] of Object.entries(resources)) {
      for (const action of actions) {
        rows.push(row(`${resource}.${action}`, menu, `说明 ${resource}.${action}`));
      }
    }
    // 别名夹在本菜单的操作级点之后，模拟服务端「平铺列表保留别名、树只收操作级点」的下发形态。
    for (const [alias, replacedBy] of Object.entries(ALIASES)) {
      if (aliasMenu(alias) === menu) rows.push(row(alias, menu, `（过渡别名）${alias}`, { replacedBy }));
    }
  }
  // 已下线业务域的保留点：menu 为 null，前端隐藏但不清除授权。
  rows.push(row('case.write', null, '对话内采纳生成用例', { deprecated: true }));
  return rows;
}

// 树上的全部操作级点直接用源码里的 treePoints（与组件同一份实现）。

test('三级树按 menu → resource → actions 聚合冻结清单：7 个菜单 / 29 个资源 / 80 个操作级点', () => {
  const tree = buildPermissionTree(frozenRows());
  assert.deepEqual(
    tree.map((menu) => menu.key),
    Object.keys(FROZEN).map((menu) => `menu:${menu}`),
  );
  assert.equal(tree.reduce((sum, menu) => sum + menu.resources.length, 0), 29);
  assert.equal(treePoints(tree).length, 80);
  for (const menu of tree) {
    assert.deepEqual(
      menu.resources.map((resource) => resource.resource),
      Object.keys(FROZEN[menu.menu]),
      menu.menu + ' 的资源顺序应保持注册表顺序',
    );
    for (const resource of menu.resources) {
      assert.equal(resource.key, `${menu.menu}/${resource.resource}`);
      assert.deepEqual(
        resource.actions.map((action) => action.point),
        FROZEN[menu.menu][resource.resource].map((action) => `${resource.resource}.${action}`),
      );
    }
  }
});

test('旧模块级别名（带 replacedBy）与未归入菜单的点不进树', () => {
  const rows = frozenRows();
  const tree = buildPermissionTree(rows);
  const rendered = new Set(treePoints(tree));
  for (const alias of Object.keys(ALIASES)) {
    assert.equal(rendered.has(alias), false, alias + ' 不应单独渲染');
  }
  assert.equal(rendered.has('case.write'), false, 'menu 为 null 的点不展示');
  // 平铺列表里确实带着这些行（15 行），树只是不收。
  assert.equal(rows.length, 80 + Object.keys(ALIASES).length + 1);
  assert.equal(isLegacyAlias(row('role.manage', 'user-management', '', { replacedBy: ['role.view'] })), true);
  assert.equal(isLegacyAlias(row('role.view', 'user-management', '')), false);
  assert.equal(isLegacyAlias(row('role.view', 'user-management', '', { replacedBy: [] })), false);
});

test('叶子说明取注册表 description / descriptionEn（单一事实源）：英文界面用 descriptionEn，未登记回落 description', () => {
  const rows = frozenRows().map((r, index) =>
    index % 2 === 0 ? { ...r, descriptionEn: `Description of ${r.point}` } : r,
  );
  const tree = buildPermissionTree(rows);
  const byPoint = new Map(rows.map((r) => [r.point, r]));
  const leaves = tree.flatMap((menu) => menu.resources).flatMap((resource) => resource.actions);
  for (const point of treePoints(tree)) {
    const leaf = leaves.find((action) => action.point === point);
    const row = byPoint.get(point);
    assert.equal(leaf?.description, row?.description);
    assert.equal(leaf?.descriptionEn, row?.descriptionEn ?? '', '老后端未下发 descriptionEn 时为空串');
    assert.equal(actionDescription(leaf!, 'zh'), row?.description, '中文界面仍展示 description');
    assert.equal(
      actionDescription(leaf!, 'en'),
      row?.descriptionEn ?? row?.description,
      '英文界面优先 descriptionEn，未登记回落 description',
    );
  }
  // description 也缺省时回落 point；空白 descriptionEn 视同未登记。
  assert.equal(actionDescription({ point: 'a.b', description: '', descriptionEn: '' }, 'en'), 'a.b');
  assert.equal(actionDescription({ point: 'a.b', description: '中文', descriptionEn: '   ' }, 'en'), '中文');
  // 组件按界面语言取说明，不再直接读 action.description。
  assert.match(
    fs.readFileSync(
      new URL('../src/pages/settings/panes/roles/RolePermissionTree.tsx', import.meta.url),
      'utf8',
    ),
    /\{actionDescription\(action, language\)\}/,
  );
});

test('资源与菜单标签 zh / en 对称，覆盖全部 29 个冻结资源，未登记资源回落原键', () => {
  const resources = new Set(Object.values(FROZEN).flatMap((menu) => Object.keys(menu)));
  assert.equal(resources.size, 29);
  assert.deepEqual(Object.keys(RESOURCE_LABELS).sort(), [...resources].sort());
  for (const [resource, labels] of Object.entries(RESOURCE_LABELS)) {
    assert.ok(labels.zh.trim().length > 0, resource + ' 缺中文标签');
    assert.ok(labels.en.trim().length > 0, resource + ' 缺英文标签');
    assert.notEqual(labels.zh, labels.en, resource + ' 中英文标签不应是同一份文案');
    assert.equal(resourceLabel(resource, 'zh'), labels.zh);
    assert.equal(resourceLabel(resource, 'en'), labels.en);
  }
  assert.equal(resourceLabel('brand.new', 'en'), 'brand.new');
  assert.deepEqual(Object.keys(MENU_LABELS), Object.keys(FROZEN));
  // 父子行不同名：资源标签不与其所属菜单的标签撞名（zh / en 各自检查）。
  for (const [menu, resources] of Object.entries(FROZEN)) {
    for (const resource of Object.keys(resources)) {
      for (const language of ['zh', 'en'] as const) {
        assert.notEqual(resourceLabel(resource, language), menuLabel(menu, language), `${menu} › ${resource}（${language}）标签撞名`);
      }
    }
  }
  assert.equal(menuLabel('project-management', 'zh'), '项目管理');
  assert.equal(menuLabel('project-management', 'en'), 'Projects');
});

test('老后端未下发 resource / replacedBy 时按 point 前缀回退聚合', () => {
  const rows: PermissionRow[] = [
    { point: 'project.view', domain: 'project', menu: 'project-management', description: '查看项目', owner: 'o', grants: {} },
    { point: 'project.repo.manage', domain: 'project', menu: 'project-management', description: '管理仓库', owner: 'o', grants: {} },
    { point: 'project.repo.view', domain: 'project', menu: 'project-management', description: '查看仓库', owner: 'o', grants: {} },
  ];
  const tree = buildPermissionTree(rows);
  assert.equal(tree.length, 1);
  assert.deepEqual(
    tree[0].resources.map((resource) => [resource.key, resource.actions.map((action) => action.point)]),
    [
      ['project-management/project', ['project.view']],
      ['project-management/project.repo', ['project.repo.manage', 'project.repo.view']],
    ],
  );
});

/* ---------- 勾选模型 ---------- */

test('checkState 三态：未选 / 半选 / 全选，空组恒为未选', () => {
  const points = ['project.repo.view', 'project.repo.manage'];
  assert.deepEqual(checkState(new Set(), points), { checked: false, indeterminate: false, count: 0, total: 2 });
  assert.deepEqual(checkState(new Set(['project.repo.view']), points), { checked: false, indeterminate: true, count: 1, total: 2 });
  assert.deepEqual(checkState(new Set(points), points), { checked: true, indeterminate: false, count: 2, total: 2 });
  assert.deepEqual(checkState(new Set(['x']), []), { checked: false, indeterminate: false, count: 0, total: 0 });
});

test('togglePoint 勾 / 取消单个操作级点，不动其它点', () => {
  const base = ['project.view', 'case.write'];
  assert.deepEqual(togglePoint(base, 'project.repo.view'), ['project.view', 'case.write', 'project.repo.view']);
  assert.deepEqual(togglePoint(base, 'project.view'), ['case.write']);
});

test('资源节点全选 / 清空只动本组点：角色已持有的隐藏点与别名原样保留，全选不产生重复', () => {
  const rows = frozenRows();
  const tree = buildPermissionTree(rows);
  const repo = tree[0].resources.find((resource) => resource.resource === 'project.repo');
  assert.ok(repo);
  const repoPoints = repo.actions.map((action) => action.point);
  const held = ['case.write', 'project.write', 'project.view'];

  // 半选（只持 view）→ 全选：补上 manage，原有的隐藏点 / 别名不动。
  const some = ['case.write', 'project.repo.view'];
  assert.equal(checkState(new Set(some), repoPoints).indeterminate, true);
  const all = setPoints(some, repoPoints, true);
  assert.deepEqual([...all].sort(), ['case.write', 'project.repo.manage', 'project.repo.view']);
  assert.deepEqual(setPoints(all, repoPoints, true), all, '重复全选不产生重复点');

  // 清空：只移除本组点，角色已持有的隐藏点（menu 为 null）与别名不被清掉。
  assert.deepEqual(setPoints(all, repoPoints, false), ['case.write']);
  assert.deepEqual(setPoints(held, repoPoints, false), held);
});

test('菜单节点与「全部权限」节点的全选 / 清空覆盖跨资源的全部操作级点', () => {
  const rows = frozenRows();
  const tree = buildPermissionTree(rows);
  const ai = tree.find((menu) => menu.menu === 'ai');
  assert.ok(ai);
  const aiPoints = ai.resources.flatMap((resource) => resource.actions.map((action) => action.point));
  assert.equal(aiPoints.length, 26);

  const all = setPoints(['case.write'], aiPoints, true);
  assert.equal(all.length, 27);
  assert.equal(checkState(new Set(all), aiPoints).checked, true);
  // 只选一个资源时，菜单节点呈半选、资源节点全选。
  const model = ai.resources.find((resource) => resource.resource === 'ai.model');
  assert.ok(model);
  const modelPoints = model.actions.map((action) => action.point);
  const onlyModel = setPoints([], modelPoints, true);
  assert.equal(checkState(new Set(onlyModel), modelPoints).checked, true);
  assert.equal(checkState(new Set(onlyModel), aiPoints).indeterminate, true);

  const every = treePoints(tree);
  const full = setPoints(['case.write'], every, true);
  assert.equal(full.length, 81);
  assert.deepEqual(setPoints(full, every, false), ['case.write'], '清空全部权限后只剩不在树上的已持有点');
});

/* ---------- 保存载荷与概览标签 ---------- */

test('保存载荷提交的就是操作级点：草稿原样（含角色原有的隐藏点），平台管理员恒为 *', () => {
  const rows = frozenRows();
  const draft = ['case.write', 'project.view', 'project.repo.manage'];
  assert.deepEqual(permissionSavePayload(draft, { permissions: ['project.view'] }, rows), {
    permissions: draft,
    moduleTags: ['项目管理'],
  });
  assert.deepEqual(permissionSavePayload([], { permissions: ['*'] }, rows), {
    permissions: ['*'],
    moduleTags: ['全部权限'],
  });
  // 清空资源后保存：隐藏授权仍在载荷里，不会因前端清空而丢。
  const cleared = setPoints(draft, ['project.repo.manage'], false);
  assert.deepEqual(permissionSavePayload(cleared, { permissions: draft }, rows).permissions, ['case.write', 'project.view']);
});

test('deriveModuleTags 按所选点的菜单推导稳定中文键，隐藏点不产生标签', () => {
  const rows = frozenRows();
  assert.deepEqual(deriveModuleTags(['project.view'], rows), ['项目管理']);
  assert.deepEqual(deriveModuleTags(['project.view', 'node.exec', 'oplog.read'], rows), ['项目管理', '执行节点', '系统管理']);
  assert.deepEqual(deriveModuleTags(['project.view', 'project.repo.manage'], rows), ['项目管理'], '同菜单不重复');
  assert.deepEqual(deriveModuleTags(['case.write'], rows), []);
  assert.deepEqual(deriveModuleTags(['*'], rows), ['全部权限']);
});

/* ---------- AntD Tree 接线：节点 key → 勾选模型 ---------- */

test('treeKeyScope：叶子是单点、菜单 / 资源是其下全部点；别名与未归入菜单的点不在树上', () => {
  const tree = buildPermissionTree(frozenRows());
  const ai = tree.find((menu) => menu.menu === 'ai');
  const model = ai?.resources.find((resource) => resource.resource === 'ai.model');
  assert.ok(ai && model);
  const modelPoints = ['ai.model.view', 'ai.model.create', 'ai.model.edit', 'ai.model.delete', 'ai.model.test'];

  assert.equal(treePoints(tree).length, 80);
  assert.deepEqual(treeKeyScope(tree, 'ai.model.create'), { kind: 'leaf', point: 'ai.model.create' });
  assert.deepEqual(treeKeyScope(tree, model.key), { kind: 'group', points: modelPoints });
  assert.equal(treeKeyScope(tree, ai.key)?.points.length, 26, '菜单节点覆盖它下面全部资源的点');
  // 过渡别名与 menu 为 null 的点不在树上：Tree 不会把它们当节点点回来，点了也不改动草稿。
  assert.equal(treeKeyScope(tree, 'ai.model.manage'), null);
  assert.equal(treeKeyScope(tree, 'case.write'), null);
});

test('被点的节点翻译成草稿操作后：叶子只动一个点，菜单 / 资源是三态，隐藏点与别名原样保留', () => {
  const tree = buildPermissionTree(frozenRows());
  const ai = tree.find((menu) => menu.menu === 'ai');
  const model = ai?.resources.find((resource) => resource.resource === 'ai.model');
  assert.ok(ai && model);
  const aiPoints = treeKeyScope(tree, ai.key)?.points ?? [];
  const modelPoints = treeKeyScope(tree, model.key)?.points ?? [];

  // 与 RolePermissionPanel 的 handleTogglePoint / handleTogglePoints 同一套判定。
  const apply = (draft: string[], key: string): string[] => {
    const scope = treeKeyScope(tree, key);
    if (!scope) return draft;
    if (scope.kind === 'leaf') return togglePoint(draft, scope.point);
    return setPoints(draft, scope.points, !checkState(new Set(draft), scope.points).checked);
  };

  // 叶子：只增删这一个点。
  const held = ['case.write', 'ai.model.manage', 'project.view'];
  assert.deepEqual(apply(held, 'project.create'), [...held, 'project.create']);
  assert.deepEqual(apply(['project.view', 'project.create'], 'project.create'), ['project.view']);

  // 资源：未全选 → 全选；已全选 → 清空这组点。角色已持有的隐藏点（menu 为 null）与别名不被清掉。
  const allModel = apply(held, model.key);
  assert.deepEqual([...allModel].sort(), [...held, ...modelPoints].sort());
  assert.deepEqual(apply(allModel, model.key), held);

  // 菜单：半选 → 全选整个菜单，别的菜单的点与隐藏点不动。
  const someAi = ['ai.model.view', 'case.write'];
  const allAi = apply(someAi, ai.key);
  assert.equal(checkState(new Set(allAi), aiPoints).checked, true);
  assert.deepEqual(allAi.filter((point) => !aiPoints.includes(point)), ['case.write']);

  // 不在树上的 key 不改动草稿。
  assert.deepEqual(apply(held, 'ai.model.manage'), held);
});

test('角色面板按 role.edit / role.create / role.delete 接线；只读时 AntD 权限树只禁用勾选框、仍可展开', () => {
  const rolesDir = '../src/pages/settings/panes/roles/';
  const pane = fs.readFileSync(new URL(rolesDir + 'RoleManagementPane.tsx', import.meta.url), 'utf8');
  const panel = fs.readFileSync(new URL(rolesDir + 'RolePermissionPanel.tsx', import.meta.url), 'utf8');
  const tree = fs.readFileSync(new URL(rolesDir + 'RolePermissionTree.tsx', import.meta.url), 'utf8');

  // 页头：保存权限矩阵 / 放弃修改 = role.edit，新建 = role.create；两个能力位分别交给列表与详情面板。
  assert.match(
    pane,
    /const canEditRole = can\('role\.edit'\);\s*const canCreateRole = can\('role\.create'\);\s*const canDeleteRole = can\('role\.delete'\);/,
  );
  assert.match(pane, /\{panelDirty && canEditRole \? \(/);
  assert.match(
    pane,
    /\{canEditRole \? \(\s*<Button\s+htmlType="button"\s+onClick=\{\(\) => panelActionsRef\.current\?\.save\(\)\}[\s\S]*?type="primary">/,
  );
  assert.match(pane, /canCreate=\{canCreateRole\}/);
  assert.match(pane, /<RolePermissionPanel[\s\S]*?canEdit=\{canEditRole\}\s+canDelete=\{canDeleteRole\}/);
  for (const src of [pane, panel, tree]) {
    assert.doesNotMatch(src, /canManage|role\.manage|org\.manage/, '角色页不再按模块级别名显隐');
  }

  // 面板：编辑信息随 role.edit、删除随 role.delete；保存入口自己再校验一次 role.edit。
  assert.match(panel, /canEdit: boolean;[\s\S]*?canDelete: boolean;/);
  assert.match(panel, /const editable = canEdit && !locked && !saving;/);
  assert.match(panel, /if \(!canEdit \|\| saving \|\| !isDirty\) return;/);
  assert.match(panel, /await onSave\(role\.id, permissionSavePayload\(permissions, role, permissionRows\)\);/);
  assert.equal(panel.split('{canEdit ? (').length - 1, 1, '编辑信息随 role.edit');
  assert.match(
    panel,
    /\{canDelete \? \(\s*<Button\s+htmlType="button"\s+className="btn(?: btn-sm)? btn-ghost role-danger-action"[\s\S]*?disabled=\{isProtected \|\| saving\}/,
  );
  assert.match(
    panel,
    /<RolePermissionTree\s+tree=\{tree\}\s+selected=\{selected\}\s+locked=\{locked\}\s+disabled=\{!editable\}\s+onTogglePoint=\{handleTogglePoint\}\s+onTogglePoints=\{handleTogglePoints\}/,
  );

  // AntD Tree：受控勾选只交树上的操作级点，onCheck 经 treeKeyScope 翻译，不采信 Tree 级联出的整份结果。
  assert.match(tree, /const allPoints = useMemo\(\(\) => treePoints\(tree\), \[tree\]\);/);
  assert.match(
    tree,
    /const checkedKeys = useMemo\(\s*\(\) => \(locked \? allPoints : allPoints\.filter\(\(point\) => selected\.has\(point\)\)\),/,
  );
  assert.match(tree, /checkedKeys=\{checkedKeys\}/);
  assert.match(tree, /treeData=\{treeData\}/);
  assert.match(
    tree,
    /if \(disabled\) return;[\s\S]*?const scope = treeKeyScope\(tree, String\(info\.node\.key\)\);\s*if \(!scope\) return;\s*if \(scope\.kind === 'leaf'\) onTogglePoint\(scope\.point\);\s*else onTogglePoints\(scope\.points\);/,
  );
  // 只读只禁用勾选框（菜单 / 资源 / 操作三级与「全部权限」），不整树 disabled：只读用户仍可展开浏览。
  assert.equal(tree.split('disableCheckbox: disabled,').length - 1, 3, '三级节点的勾选框都随只读禁用');
  assert.match(
    tree,
    /checked=\{locked \|\| allState\.checked\}\s+indeterminate=\{allState\.indeterminate\}\s+disabled=\{disabled\}/,
  );
  assert.doesNotMatch(tree, /<Tree\s[^>]*\sdisabled=\{/);
  // 三级结构与双语：菜单 → 资源 → 操作，叶子说明按界面语言取注册表文案。
  assert.match(tree, /menuLabel\(menu\.menu, language\)/);
  assert.match(tree, /resourceLabel\(resource\.resource, language\)/);
  assert.match(tree, /aria-label=\{copy\.treeAria\}/);
});

test('role list separators hide around the selected rounded item', () => {
  const css = fs.readFileSync(
    new URL('../src/pages/settings/panes/roles/RoleManagementPane.css', import.meta.url),
    'utf8',
  );

  assert.match(
    css,
    /\.role-sidebar-list \.role-item\.is-selected\s*\{[^}]*border-bottom:\s*1px solid transparent;/,
  );
  assert.match(
    css,
    /\.role-sidebar-list \.role-item:has\(\+ \.role-item\.is-selected\)\s*\{[^}]*border-bottom-color:\s*transparent;/,
  );
});
