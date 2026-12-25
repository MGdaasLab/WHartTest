/**
 * API 密钥页的纯逻辑（pages/settings/panes/apikeys/ApiKeyManagement.types.ts 与 ApiKeyManagement.copy.ts，零运行时依赖）：
 * 响应归一化、范围树的全选 / 半选 / 单选归约、列表状态按时间判过期、按服务端键查表只认自有键。
 * 弹窗、Toast 与列表重拉的接线在仓外冒烟里验；这里跑的是它们依据的纯函数 / 纯数据。
 */
import assert from 'node:assert/strict';
import test from 'node:test';
import {
  APIKEY_EXPIRY_OPTIONS,
  apikeyDisplayStatus,
  apikeyGroupState,
  groupApikeyScopes,
  normalizeApikeyCreated,
  normalizeApikeyList,
  normalizeApikeyRecord,
  normalizeApikeyScopes,
  ownValue,
  toggleApikeyScope,
  toggleApikeyScopeGroup,
} from '../src/pages/settings/panes/apikeys/ApiKeyManagement.types.ts';
import {
  apikeysCopy,
  scopeDescription,
  scopeMenuLabel,
} from '../src/pages/settings/panes/apikeys/ApiKeyManagement.copy.ts';

/**
 * 与 packages/contracts 的 API_KEY_GRANTABLE_SCOPES 同一份（按钮级权限：目录只给操作级点，旧的模块级
 * project.write 由它的换算结果取代）：前端必须给每个范围都有分组名与说明。
 */
const BACKEND_SCOPES = [
  'project.view',
  'project.create',
  'project.edit',
  'project.archive',
  'project.delete',
  'project.repo.view',
  'project.repo.manage',
  'project.secret.view',
  'project.secret.manage',
  'project.version.manage',
  'project.environment.view',
  'project.environment.manage',
  // WHTEST-1349: 项目管理域按权限矩阵补齐成员与策略操作级点。
  'project.member.view',
  'project.member.manage',
  'project.version.view',
  'project.policy.view',
  'project.policy.manage',
  'chat.prompt.view',
  'chat.prompt.create',
  'chat.prompt.edit',
  'chat.prompt.delete',
  'node.exec',
  'approval.view',
  'audit.view',
  'oplog.read',
  'llmlog.read',
];

const PROTOTYPE_KEYS = ['constructor', '__proto__', 'toString', 'hasOwnProperty'];

const RECORD = {
  id: 'ak-001',
  tenantId: 't1',
  name: 'CI',
  prefix: 'wtk_live_abc123...',
  scopes: ['project.view', 7, 'project.write'],
  createdBy: 'u1',
  createdAt: '2026-11-29T00:00:00+00:00',
  expiresAt: '2027-02-27T00:00:00+00:00',
  lastUsedAt: null,
  status: 'active',
};

test('normalizeApikeyRecord keeps the camelCase fields, drops non-string scopes and defaults unknown status to active', () => {
  const record = normalizeApikeyRecord(RECORD);
  assert.equal(record.id, 'ak-001');
  assert.equal(record.name, 'CI');
  assert.equal(record.prefix, 'wtk_live_abc123...');
  assert.deepEqual(record.scopes, ['project.view', 'project.write']);
  assert.equal(record.createdBy, 'u1');
  assert.equal(record.lastUsedAt, null);
  assert.equal(record.status, 'active');
  assert.equal(normalizeApikeyRecord({ ...RECORD, status: 'weird' }).status, 'active');
  assert.equal(normalizeApikeyRecord({ ...RECORD, lastUsedAt: '2026-11-30T00:00:00Z' }).lastUsedAt, '2026-11-30T00:00:00Z');
  // 缺 name 时回落到 id，缺 status / 时间时给空串而不是 undefined。
  const bare = normalizeApikeyRecord({ id: 'ak-002' });
  assert.equal(bare.name, 'ak-002');
  assert.equal(bare.expiresAt, '');
});

test('normalizeApikeyList reads items and drops rows without an id (they are React keys)', () => {
  const items = normalizeApikeyList({ items: [RECORD, { name: 'no id' }, 'junk'], total: 3 });
  assert.equal(items.length, 1);
  assert.equal(items[0].id, 'ak-001');
  assert.deepEqual(normalizeApikeyList({}), []);
  assert.deepEqual(normalizeApikeyList({ items: 'nope' }), []);
  assert.deepEqual(normalizeApikeyList(null), []);
});

test('normalizeApikeyCreated reads record + rawToken; rawToken is a string even when the server omits it', () => {
  const created = normalizeApikeyCreated({ record: RECORD, rawToken: 'wtk_live_secret' });
  assert.equal(created.rawToken, 'wtk_live_secret');
  assert.equal(created.record.id, 'ak-001');
  assert.equal(normalizeApikeyCreated({ record: RECORD }).rawToken, '');
});

test('normalizeApikeyScopes reads point / domain / menu and drops entries without a point', () => {
  const scopes = normalizeApikeyScopes({
    scopes: [
      { point: 'project.view', domain: 'project', menu: 'project-management' },
      { point: 'audit.view', domain: 'platform', menu: 'system-management' },
      { domain: 'x' },
    ],
  });
  assert.deepEqual(scopes, [
    { point: 'project.view', domain: 'project', menu: 'project-management' },
    { point: 'audit.view', domain: 'platform', menu: 'system-management' },
  ]);
  assert.deepEqual(normalizeApikeyScopes({ scopes: [] }), []);
  assert.deepEqual(normalizeApikeyScopes('nope'), []);
});

test('groupApikeyScopes groups by menu in server order without reordering or merging', () => {
  const scopes = [
    { point: 'project.view', domain: 'project', menu: 'project-management' },
    { point: 'node.exec', domain: 'platform', menu: 'nodes' },
    { point: 'project.write', domain: 'project', menu: 'project-management' },
    { point: 'audit.view', domain: 'platform', menu: 'system-management' },
  ];
  const groups = groupApikeyScopes(scopes);
  assert.deepEqual(
    groups.map((group) => [group.menu, group.rows.map((row) => row.point)]),
    [
      ['project-management', ['project.view', 'project.write']],
      ['nodes', ['node.exec']],
      ['system-management', ['audit.view']],
    ],
  );
  // 原数组不被改动。
  assert.equal(scopes.length, 4);
  assert.deepEqual(groupApikeyScopes([]), []);
});

test('toggleApikeyScope adds an unselected point and removes a selected one, returning a new array', () => {
  const selected = ['project.view'];
  const next = toggleApikeyScope(selected, 'node.exec');
  assert.deepEqual(next, ['project.view', 'node.exec']);
  assert.equal(selected.length, 1, '原数组不变');
  assert.deepEqual(toggleApikeyScope(next, 'project.view'), ['node.exec']);
  // 重复点击同一个点不会重复加入。
  assert.deepEqual(toggleApikeyScope(next, 'node.exec'), ['project.view']);
});

test('toggleApikeyScopeGroup clears the whole group when every point is selected, otherwise adds every point', () => {
  const points = ['project.view', 'project.write'];
  assert.deepEqual(toggleApikeyScopeGroup(['project.view', 'node.exec'], points), ['project.view', 'node.exec', 'project.write']);
  assert.deepEqual(toggleApikeyScopeGroup(['project.view', 'project.write', 'node.exec'], points), ['node.exec']);
  assert.deepEqual(toggleApikeyScopeGroup([], points), ['project.view', 'project.write']);
  // 空组原样返回副本。
  assert.deepEqual(toggleApikeyScopeGroup(['a'], []), ['a']);
  assert.notEqual(toggleApikeyScopeGroup(['a'], []), ['a']);
});

test('apikeyGroupState reports all / some / count for a group header', () => {
  const points = ['a', 'b', 'c'];
  assert.deepEqual(apikeyGroupState([], points), { all: false, some: false, count: 0 });
  assert.deepEqual(apikeyGroupState(['a'], points), { all: false, some: true, count: 1 });
  assert.deepEqual(apikeyGroupState(['a', 'b', 'c', 'zzz'], points), { all: true, some: false, count: 3 });
  assert.deepEqual(apikeyGroupState(['a'], []), { all: false, some: false, count: 0 });
});

test('apikeyDisplayStatus: revoked stays revoked; active turns expired once expiresAt has passed', () => {
  const now = Date.parse('2026-12-01T00:00:00Z');
  const base = normalizeApikeyRecord(RECORD); // expiresAt 2027-02-27
  assert.equal(apikeyDisplayStatus(base, now), 'active');
  assert.equal(apikeyDisplayStatus({ ...base, status: 'revoked' }, now), 'revoked');
  assert.equal(apikeyDisplayStatus({ ...base, status: 'expired' }, now), 'expired');
  assert.equal(
    apikeyDisplayStatus({ ...base, expiresAt: '2026-11-01T00:00:00Z' }, now),
    'expired',
    '服务端仍标 active 但已过期的行按时间判',
  );
  // 过期时间解析不了：交给服务端口径，不臆断为过期。
  assert.equal(apikeyDisplayStatus({ ...base, expiresAt: '' }, now), 'active');
});

test('ownValue hands back nothing for keys that exist only on the prototype', () => {
  const table = { known: 'value' };
  assert.equal(ownValue(table, 'known'), 'value');
  assert.equal(ownValue(table, 'missing'), undefined);
  for (const key of PROTOTYPE_KEYS) assert.equal(ownValue(table, key), undefined, key);
});

test('scope label lookups fall back to the raw key and never return a prototype member', () => {
  assert.equal(scopeMenuLabel('project-management', 'zh'), '项目管理');
  assert.equal(scopeMenuLabel('project-management', 'en'), 'Projects');
  assert.equal(scopeMenuLabel('brand-new-menu', 'zh'), 'brand-new-menu');
  assert.equal(
    scopeDescription('project.view', 'zh'),
    '查看项目列表、详情与项目概览（只读；成员与配置模块随对应管理点开放）',
  );
  assert.equal(scopeDescription('some.new_point', 'en'), 'some.new_point');
  for (const key of PROTOTYPE_KEYS) {
    assert.equal(scopeMenuLabel(key, 'zh'), key);
    assert.equal(scopeDescription(key, 'en'), key);
  }
});

test('every backend grantable scope has a group label and a description in both languages', () => {
  const menus = new Set(['project-management', 'nodes', 'ai', 'system-management']);
  for (const point of BACKEND_SCOPES) {
    const zh = scopeDescription(point, 'zh');
    const en = scopeDescription(point, 'en');
    assert.notEqual(zh, point, `zh 缺说明：${point}`);
    assert.notEqual(en, point, `en 缺说明：${point}`);
    assert.notEqual(zh, en, `zh / en 不应是同一份文案：${point}`);
    assert.ok(!/[\u3400-\u9fff]/.test(en), `en 说明不含中文：${point}`);
  }
  for (const menu of menus) {
    assert.notEqual(scopeMenuLabel(menu, 'zh'), menu, `缺分组名：${menu}`);
    assert.notEqual(scopeMenuLabel(menu, 'en'), menu, `缺英文分组名：${menu}`);
  }
  // 旧的模块级 project.write 不再是可授予范围（由换算出的操作级点取代）。
  assert.equal(BACKEND_SCOPES.includes('project.write'), false);
});

test('the zh and en copy tables are key-symmetric and the expiry options are the fixed five', () => {
  const sameShape = (a: unknown, b: unknown, path: string): void => {
    if (typeof a === 'function') {
      assert.equal(typeof b, 'function', path);
      return;
    }
    if (a && typeof a === 'object') {
      assert.ok(b && typeof b === 'object', path);
      const left = a as Record<string, unknown>;
      const right = b as Record<string, unknown>;
      assert.deepEqual(Object.keys(left).sort(), Object.keys(right).sort(), path);
      for (const key of Object.keys(left)) sameShape(left[key], right[key], `${path}.${key}`);
      return;
    }
    assert.equal(typeof b, typeof a, path);
  };
  sameShape(apikeysCopy('zh'), apikeysCopy('en'), 'copy');
  assert.deepEqual(APIKEY_EXPIRY_OPTIONS, [7, 30, 60, 90, 365]);
  assert.deepEqual(Object.keys(apikeysCopy('zh').status).sort(), ['active', 'expired', 'revoked']);
});

test('revoking is the only row action: its copy exists in both languages and there is no separate delete copy', () => {
  for (const language of ['zh', 'en'] as const) {
    const copy = apikeysCopy(language);
    assert.ok(copy.revoke, `${language} 缺撤销动作文案`);
    assert.ok(copy.remove.title, `${language} 缺撤销弹窗标题`);
    assert.ok(copy.remove.desc('CI token').includes('CI token'), language);
    assert.ok(copy.revoked('CI token').includes('CI token'), language);
    // 撤销即删除（同 GitLab 令牌）：不再有单独的删除动作 / 弹窗 / 提示。
    assert.equal('delete' in copy, false, language);
    assert.equal('deleteConfirm' in copy, false, language);
    assert.equal('deleted' in copy, false, language);
  }
});
