import assert from 'node:assert/strict';
import test from 'node:test';
import {
  builtinDisplayName,
  builtinOrgDescription,
  builtinOrgName,
  builtinRoleName,
} from '../src/pages/settings/panes/orgs/builtinIdentityLabels.ts';

/**
 * 身份域内置种子数据的按语言显示映射（WHTEST-2580）。
 * 角色名走「角色 id + 种子值」双匹配（identity/base.py 播种的 admin 角色在界面上可改名，
 * 也可能被建出同名自定义角色，单按值匹配会误标——WHTEST-2603 的教训不在角色上重演）。
 */

test('内置管理员角色：id 与种子名同时命中才映射英文，中文界面原样', () => {
  assert.equal(builtinRoleName('admin', '平台管理员', 'en'), 'Platform Administrator');
  assert.equal(builtinRoleName('admin', '平台管理员', 'zh'), '平台管理员');
  // 管理员改过内置角色名：按用户数据展示，不再映射。
  assert.equal(builtinRoleName('admin', '超级管理员', 'en'), '超级管理员');
  // 同名自定义角色（id 不是 admin）：不命中映射。
  assert.equal(builtinRoleName('role_51a014', '平台管理员', 'en'), '平台管理员');
  // 自定义角色任何取值都原样返回。
  assert.equal(builtinRoleName('role_f621e4', '测试工程师', 'en'), '测试工程师');
});

test('内置组织与内置管理员显示名：按种子值精确匹配映射英文，其余原样', () => {
  assert.equal(builtinOrgName('默认组织', 'en'), 'Default Organization');
  assert.equal(builtinOrgName('默认组织', 'zh'), '默认组织');
  assert.equal(builtinOrgName('研发部', 'en'), '研发部');
  assert.equal(builtinOrgDescription('平台默认组织，内置管理员归属于此', 'en'), 'Platform default organization; the built-in admin belongs to it.');
  // 现行种子值「管理员」与旧种子值「段先生」（存量库未改名）都映射英文 Admin。
  assert.equal(builtinDisplayName('管理员', 'en'), 'Admin');
  assert.equal(builtinDisplayName('管理员', 'zh'), '管理员');
  assert.equal(builtinDisplayName('段先生', 'en'), 'Admin');
  assert.equal(builtinDisplayName('张三', 'en'), '张三');
});
