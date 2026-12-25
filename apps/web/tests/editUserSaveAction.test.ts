/**
 * WHTEST-1104：编辑成员「保存」时填了新密码必须一并生效。
 * 根因：保存只提交姓名/角色/组织/状态，密码被静默丢弃。修复把「保存」动作裁决抽到零依赖叶子模块，
 * 这里回归裁决逻辑（填密码→连同资料走重置；弱密码先拦；其余分支不变）。
 */
import assert from 'node:assert/strict';
import test from 'node:test';
import {
  buildEditUserChanges,
  decideEditSaveAction,
  type EditSaveUserSnapshot,
} from '../src/pages/settings/panes/users/EditUserDialog.saveAction.ts';

const user: EditSaveUserSnapshot = {
  displayName: '张三',
  role: 'tester',
  orgName: '默认组织',
  status: 'active',
};

test('填了合法新密码点保存 → 走重置确认并携带资料改动（WHTEST-1104 核心）', () => {
  const action = decideEditSaveAction(user, {
    ...user,
    displayName: '张三改',
    password: 'NewPass#12345',
  });
  assert.equal(action.kind, 'reset');
  if (action.kind === 'reset') {
    assert.equal(action.customPassword, 'NewPass#12345');
    assert.deepEqual(action.profileChanges, { displayName: '张三改' });
  }
});

test('只填密码、资料未变 → 仍走重置（profileChanges 为空），密码不再被丢弃', () => {
  const action = decideEditSaveAction(user, { ...user, password: 'NewPass#12345' });
  assert.equal(action.kind, 'reset');
  if (action.kind === 'reset') {
    assert.equal(action.customPassword, 'NewPass#12345');
    assert.deepEqual(action.profileChanges, {});
  }
});

test('密码两侧空白被 trim；弱密码先拦', () => {
  const trimmed = decideEditSaveAction(user, { ...user, password: '  NewPass#12345  ' });
  assert.equal(trimmed.kind, 'reset');
  if (trimmed.kind === 'reset') assert.equal(trimmed.customPassword, 'NewPass#12345');
  const weak = decideEditSaveAction(user, { ...user, password: 'short' });
  assert.equal(weak.kind, 'weakPassword');
});

test('未填密码时沿用原有分支：无改动关闭 / 停用确认 / 资料保存', () => {
  assert.equal(decideEditSaveAction(user, { ...user, password: '' }).kind, 'close');
  const disable = decideEditSaveAction(user, { ...user, status: 'disabled', password: '' });
  assert.equal(disable.kind, 'disable');
  const apply = decideEditSaveAction(user, { ...user, displayName: '李四', password: '' });
  assert.equal(apply.kind, 'apply');
  if (apply.kind === 'apply') assert.deepEqual(apply.changes, { displayName: '李四' });
});

test('buildEditUserChanges 只提交真正变化的字段', () => {
  assert.deepEqual(buildEditUserChanges(user, user), {});
  assert.deepEqual(
    buildEditUserChanges(user, { ...user, role: 'lead', orgName: '' }),
    { role: 'lead', orgName: '' },
  );
});
