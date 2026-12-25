import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import { selectableInviteOrganizations } from '../src/pages/settings/panes/users/InviteUserDialog.orgOptions.ts';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const webSrc = path.resolve(__dirname, '../src');

/** 构造最小组织记录（默认启用、无上级）。 */
function org(id: string, name: string, parentId: string | null = null, status = '启用') {
  return { id, name, parentId, status };
}

test('WHTEST-742: 自身停用的组织不进入新建用户选项，启用组织保留且顺序不变', () => {
  const items = [
    org('ORG-ROOT', '质量工程部'),
    org('ORG-A', '研发部'),
    org('ORG-B', '测试部', null, '停用'),
    org('ORG-C', '运维部'),
  ];
  assert.deepEqual(
    selectableInviteOrganizations(items).map((o) => o.id),
    ['ORG-ROOT', 'ORG-A', 'ORG-C'],
  );
  assert.deepEqual(selectableInviteOrganizations([]), []);
});

test('WHTEST-742: 上级被停用时，自身仍「启用」的子组织与孙组织一并隐藏', () => {
  const items = [
    org('ORG-ROOT', '质量工程部'),
    org('ORG-P', '研发部', 'ORG-ROOT', '停用'),
    org('ORG-C1', '研发一组', 'ORG-P'),
    org('ORG-C2', '研发二组', 'ORG-P'),
    org('ORG-G', '前端小组', 'ORG-C1'),
    org('ORG-OK', '测试部', 'ORG-ROOT'),
  ];
  assert.deepEqual(
    selectableInviteOrganizations(items).map((o) => o.id),
    ['ORG-ROOT', 'ORG-OK'],
  );
});

test('WHTEST-742: 上级重新启用后子组织恢复可选（纯函数按当次列表判定）', () => {
  const disabled = [
    org('ORG-P', '研发部', null, '停用'),
    org('ORG-C', '研发一组', 'ORG-P'),
  ];
  assert.deepEqual(selectableInviteOrganizations(disabled).map((o) => o.id), []);
  const reEnabled = [
    org('ORG-P', '研发部', null, '启用'),
    org('ORG-C', '研发一组', 'ORG-P'),
  ];
  assert.deepEqual(
    selectableInviteOrganizations(reEnabled).map((o) => o.id),
    ['ORG-P', 'ORG-C'],
  );
});

test('WHTEST-742: 上级不在列表或 parentId 成环时按可用兜底，与后端口径一致且不死循环', () => {
  const missingParent = [org('ORG-C', '研发一组', 'ORG-MISSING')];
  assert.deepEqual(
    selectableInviteOrganizations(missingParent).map((o) => o.id),
    ['ORG-C'],
  );
  const cycle = [org('ORG-X', '甲', 'ORG-Y'), org('ORG-Y', '乙', 'ORG-X')];
  assert.deepEqual(
    selectableInviteOrganizations(cycle).map((o) => o.id),
    ['ORG-X', 'ORG-Y'],
  );
  // 环上挂一个停用组织：沿链能走到停用组织的仍要隐藏。
  const cycleWithDisabled = [
    org('ORG-X', '甲', 'ORG-Y'),
    org('ORG-Y', '乙', 'ORG-Z'),
    org('ORG-Z', '丙', 'ORG-X', '停用'),
  ];
  assert.deepEqual(selectableInviteOrganizations(cycleWithDisabled), []);
});

test('WHTEST-742: 新建用户弹窗组织下拉接入过滤；列表筛选与编辑成员弹窗不受影响', () => {
  const inviteDialog = fs.readFileSync(
    path.join(webSrc, 'pages/settings/panes/users/InviteUserDialog.tsx'),
    'utf8',
  );
  const pane = fs.readFileSync(
    path.join(webSrc, 'pages/settings/panes/users/UserManagementPane.tsx'),
    'utf8',
  );
  const editDialog = fs.readFileSync(
    path.join(webSrc, 'pages/settings/panes/users/EditUserDialog.tsx'),
    'utf8',
  );

  assert.match(inviteDialog, /selectableInviteOrganizations\(organizations\)/);
  assert.match(inviteDialog, /\{orgOptions\.map\(\(item\)/);
  assert.doesNotMatch(inviteDialog, /\{organizations\.map\(/);
  // 「暂不分配」选项保留。
  assert.match(inviteDialog, /<Select\.Option value="">\{copy\.unassignedOrg\}<\/Select\.Option>/);
  // 存量成员仍可能挂在停用组织下：列表筛选与编辑弹窗继续用完整组织列表。
  assert.match(pane, /\{organizations\.map\(\(org\)/);
  assert.match(editDialog, /\{organizations\.map\(\(item\)/);
});
