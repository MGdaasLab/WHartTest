/**
 * 凭据配置页键值对弹窗的表单归约（pages/project/secrets/SecretsPage.form.ts，零依赖）：行的新增 / 移除 / 标记删除，
 * 新建与编辑的请求体拼装与本地必填校验——键必填且精确去重、新增行的值必填、1–50 行；编辑态已有键留空 = 保留原值、
 * 标记删除进 removeKeys（不需要输入旧值）、名称没改且没有任何有值的行与删除 = 没有改动（保存禁用的依据）；
 * 已有行的 id 带 `existing:` 前缀——键名叫 r1 / name 也不与新增行的 id、名称字段落在同一个 id 空间（按 id 改 / 删只动一行）。
 * 弹窗本身的接线（焦点、失败落点、与页面的开关）在仓外浏览器冒烟里验；这里跑的是它们依据的纯函数。
 */
import assert from 'node:assert/strict';
import test from 'node:test';
import {
  KV_MAX_ROWS,
  kvAddRow,
  kvCreateForm,
  kvCreateRequest,
  kvEditForm,
  kvEditRequest,
  kvPatchRow,
  kvRemoveRow,
  kvRestoreRow,
  kvSetName,
  type KvForm,
  type KvRow,
} from '../src/pages/project/secrets/SecretsPage.form.ts';
import type { KvSecret } from '../src/pages/project/shared/types.ts';

function kvSecret(overrides: Partial<KvSecret> = {}): KvSecret {
  return {
    id: 'skv-1',
    name: 'db',
    kind: 'kv',
    description: '',
    decryptable: true,
    referencedBy: [],
    keys: ['host', 'password'],
    itemCount: 2,
    origin: null,
    username: null,
    expiresOn: null,
    expireState: 'none',
    daysLeft: null,
    createdBy: 'u1',
    createdByName: 'alice',
    createdAt: '2026-11-30T00:00:00Z',
    updatedBy: 'u1',
    updatedByName: 'alice',
    updatedAt: '2026-11-30T00:00:00Z',
    ...overrides,
  };
}

function row(overrides: Partial<KvRow> & Pick<KvRow, 'id'>): KvRow {
  return { existing: false, key: '', value: '', multiline: false, removed: false, ...overrides };
}

const form = (name: string, rows: KvRow[]): KvForm => ({ name, rows });

test('a fresh create form starts with one empty new row; add appends new rows with the given id', () => {
  const initial = kvCreateForm();
  assert.equal(initial.name, '');
  assert.deepEqual(initial.rows, [row({ id: 'r0' })]);
  const added = kvAddRow(initial, 'r1');
  assert.deepEqual(added.rows, [row({ id: 'r0' }), row({ id: 'r1' })]);
  assert.equal(initial.rows.length, 1, '输入不被修改');
});

test('create: name is required, at least one row, keys are required / trimmed / exactly unique, new-row values are required', () => {
  assert.deepEqual(kvCreateRequest(form('  ', [row({ id: 'a', key: 'k', value: 'v' })])), {
    ok: false,
    error: { kind: 'nameRequired' },
  });
  assert.deepEqual(kvCreateRequest(form('db', [])), { ok: false, error: { kind: 'noRows' } });
  assert.deepEqual(kvCreateRequest(form('db', [row({ id: 'a', value: 'v' })])), {
    ok: false,
    error: { kind: 'keyRequired', rowId: 'a' },
  });
  assert.deepEqual(kvCreateRequest(form('db', [row({ id: 'a', key: 'k', value: '  ' })])), {
    ok: false,
    error: { kind: 'valueRequired', rowId: 'a' },
  });
  // 精确去重：大小写不同是两个键；首尾空白去掉后相同才是重复
  const distinct = kvCreateRequest(
    form('db', [row({ id: 'a', key: 'Host', value: '1' }), row({ id: 'b', key: 'host', value: '2' })]),
  );
  assert.equal(distinct.ok, true);
  assert.deepEqual(kvCreateRequest(form('db', [row({ id: 'a', key: ' k ', value: '1' }), row({ id: 'b', key: 'k', value: '2' })])), {
    ok: false,
    error: { kind: 'keyDuplicate', rowId: 'b' },
  });
  // 第一条错误先报：键为空的行排在重复之前
  assert.deepEqual(
    kvCreateRequest(form('db', [row({ id: 'a', key: 'k', value: '1' }), row({ id: 'b', key: '', value: '2' })])),
    { ok: false, error: { kind: 'keyRequired', rowId: 'b' } },
  );
});

test('create: the request body is {name, kind: kv, items} with trimmed names and keys, values untouched; at most 50 rows', () => {
  const result = kvCreateRequest(
    form('  db  ', [row({ id: 'a', key: ' password ', value: '  p@ss  ' }), row({ id: 'b', key: 'key', value: 'a\nb' })]),
  );
  assert.deepEqual(result, {
    ok: true,
    input: {
      name: 'db',
      kind: 'kv',
      items: [
        { key: 'password', value: '  p@ss  ' },
        { key: 'key', value: 'a\nb' },
      ],
    },
  });
  const many = Array.from({ length: KV_MAX_ROWS + 1 }, (_, index) => row({ id: `r${index}`, key: `k${index}`, value: 'v' }));
  assert.deepEqual(kvCreateRequest(form('db', many)), { ok: false, error: { kind: 'tooManyRows' } });
  assert.equal(kvCreateRequest(form('db', many.slice(0, KV_MAX_ROWS))).ok, true);
});

test('edit form lists the server keys as existing rows with empty values (write-only) and no removed flags', () => {
  const edit = kvEditForm(kvSecret());
  assert.equal(edit.name, 'db');
  // 行 id 带命名空间（existing:），不直接用键名：键名是任意文本，可能与新增行的 id 撞车（见文末三条用例）
  assert.deepEqual(
    edit.rows,
    [
      { id: 'existing:host', existing: true, key: 'host', value: '', multiline: false, removed: false },
      { id: 'existing:password', existing: true, key: 'password', value: '', multiline: false, removed: false },
    ],
  );
  // 解不开（keys 为 null）：没有行可列
  assert.deepEqual(kvEditForm(kvSecret({ keys: null, itemCount: null, decryptable: false })), { name: 'db', rows: [] });
});

test('edit: nothing changed is reported as noChange — same name, no values typed, nothing removed (even with only unknown keys typed then cleared)', () => {
  const edit = kvEditForm(kvSecret());
  assert.deepEqual(kvEditRequest(edit, 'db'), { ok: false, error: { kind: 'noChange' } });
  const toggled = kvRestoreRow(kvRemoveRow(edit, 'existing:host'), 'existing:host');
  assert.deepEqual(kvEditRequest(toggled, 'db'), { ok: false, error: { kind: 'noChange' } });
  // 新增了一行又清空：也不算改动
  const cleared = kvPatchRow(kvAddRow(edit, 'r1'), 'r1', { key: '  ', value: '' });
  assert.deepEqual(kvEditRequest(cleared, 'db'), { ok: false, error: { kind: 'noChange' } });
  // 名称只改了首尾空白：也不算
  assert.deepEqual(kvEditRequest(kvSetName(edit, '  db '), 'db'), { ok: false, error: { kind: 'noChange' } });
  assert.deepEqual(kvEditRequest(kvSetName(edit, ''), 'db'), { ok: false, error: { kind: 'nameRequired' } });
});

test('edit: rename only, value on an existing key (override), removal, and a new entry each land in the right part of the body', () => {
  const edit = kvEditForm(kvSecret());
  assert.deepEqual(kvEditRequest(kvSetName(edit, 'prod-db'), 'db'), { ok: true, input: { name: 'prod-db' } });
  // 已有键输入新值 = 覆盖（items），其余已有键留空 = 保留
  const overridden = kvPatchRow(edit, 'existing:password', { value: 'new-pass' });
  assert.deepEqual(kvEditRequest(overridden, 'db'), {
    ok: true,
    input: { items: [{ key: 'password', value: 'new-pass' }] },
  });
  // 删除已有键不需要输入旧值：进 removeKeys，即使那一行之前输过值
  const removed = kvRemoveRow(kvPatchRow(edit, 'existing:host', { value: 'ignored' }), 'existing:host');
  assert.equal(removed.rows[0].removed, true);
  assert.deepEqual(kvEditRequest(removed, 'db'), { ok: true, input: { removeKeys: ['host'] } });
  // 新增条目
  const added = kvPatchRow(kvAddRow(edit, 'r1'), 'r1', { key: ' port ', value: '5432', multiline: true });
  assert.deepEqual(kvEditRequest(added, 'db'), { ok: true, input: { items: [{ key: 'port', value: '5432' }] } });
  // 全部一起：name + items（覆盖在前、新增在后）+ removeKeys
  const everything = kvRemoveRow(overridden, 'existing:host');
  const all = kvPatchRow(kvAddRow(everything, 'r1'), 'r1', { key: 'user', value: 'alice' });
  assert.deepEqual(kvEditRequest(kvSetName(all, 'prod'), 'db'), {
    ok: true,
    input: {
      name: 'prod',
      items: [
        { key: 'password', value: 'new-pass' },
        { key: 'user', value: 'alice' },
      ],
      removeKeys: ['host'],
    },
  });
});

test('edit: a new row cannot reuse an existing key (removed or not), and still needs a key and a value', () => {
  const edit = kvEditForm(kvSecret());
  const clash = kvPatchRow(kvAddRow(edit, 'r1'), 'r1', { key: 'host', value: 'x' });
  assert.deepEqual(kvEditRequest(clash, 'db'), { ok: false, error: { kind: 'keyDuplicate', rowId: 'r1' } });
  // 已有键被标记删除后，新行也不能用同一个键（要改值就在它那一行输入新值）
  const clashAfterRemove = kvPatchRow(kvAddRow(kvRemoveRow(edit, 'existing:host'), 'r1'), 'r1', { key: 'host', value: 'x' });
  assert.deepEqual(kvEditRequest(clashAfterRemove, 'db'), { ok: false, error: { kind: 'keyDuplicate', rowId: 'r1' } });
  assert.deepEqual(
    kvEditRequest(kvPatchRow(kvAddRow(edit, 'r1'), 'r1', { key: 'port' }), 'db'),
    { ok: false, error: { kind: 'valueRequired', rowId: 'r1' } },
  );
  // 两个新行互相重复；只填了值没填键的新行要报键必填（键值都空的新行被忽略，见上一条用例）
  const twice = kvPatchRow(kvPatchRow(kvAddRow(kvAddRow(edit, 'r1'), 'r2'), 'r1', { key: 'x', value: '1' }), 'r2', {
    key: 'x',
    value: '2',
  });
  assert.deepEqual(kvEditRequest(twice, 'db'), { ok: false, error: { kind: 'keyDuplicate', rowId: 'r2' } });
  assert.deepEqual(
    kvEditRequest(kvPatchRow(kvAddRow(edit, 'r1'), 'r1', { value: 'only value' }), 'db'),
    { ok: false, error: { kind: 'keyRequired', rowId: 'r1' } },
  );
});

test('edit: more than 50 active rows is tooManyRows; removed rows do not count', () => {
  const keys = Array.from({ length: KV_MAX_ROWS }, (_, index) => `k${index}`);
  const full = kvEditForm(kvSecret({ keys, itemCount: keys.length }));
  const oneMore = kvPatchRow(kvAddRow(full, 'new'), 'new', { key: 'new', value: 'v' });
  assert.deepEqual(kvEditRequest(oneMore, 'db'), { ok: false, error: { kind: 'tooManyRows' } });
  // 删掉一行再加一行：活跃行仍是 50
  const swapped = kvPatchRow(kvAddRow(kvRemoveRow(full, 'existing:k0'), 'new'), 'new', { key: 'new', value: 'v' });
  const result = kvEditRequest(swapped, 'db');
  assert.equal(result.ok, true);
  assert.deepEqual(result.ok && result.input, { items: [{ key: 'new', value: 'v' }], removeKeys: ['k0'] });
});

test('remove drops a new row but only marks an existing one; restore clears the mark; every reducer leaves its input alone', () => {
  const edit = kvAddRow(kvEditForm(kvSecret()), 'r1');
  const snapshot = JSON.stringify(edit);
  const removedExisting = kvRemoveRow(edit, 'existing:host');
  assert.deepEqual(
    removedExisting.rows.map((r) => [r.id, r.removed]),
    [['existing:host', true], ['existing:password', false], ['r1', false]],
  );
  const removedNew = kvRemoveRow(edit, 'r1');
  assert.deepEqual(removedNew.rows.map((r) => r.id), ['existing:host', 'existing:password']);
  assert.deepEqual(kvRestoreRow(removedExisting, 'existing:host').rows.map((r) => r.removed), [false, false, false]);
  assert.deepEqual(kvPatchRow(edit, 'r1', { key: 'a', value: 'b', multiline: true }).rows[2], {
    id: 'r1',
    existing: false,
    key: 'a',
    value: 'b',
    multiline: true,
    removed: false,
  });
  assert.equal(kvSetName(edit, 'x').name, 'x');
  assert.equal(JSON.stringify(edit), snapshot, '输入不被修改');
});

// 弹窗给新增行的 id 是 `r${seq}`（seq 从 1 起），键名却是用户起的任意文本：已有键恰好叫 r1 时，新增行与它是同一个 id
const clash = () => kvAddRow(kvEditForm(kvSecret({ keys: ['r1'], itemCount: 1 })), 'r1');

test('edit: a new row whose id is also an existing key (r1) — typing in it does not rewrite the existing key', () => {
  const typed = kvPatchRow(kvPatchRow(clash(), 'r1', { key: 'host' }), 'r1', { value: 'x' });
  // 只有新增行变，已有键 r1 的键名 / 值 / 删除标记原样
  assert.deepEqual([typed.rows[0].key, typed.rows[0].value, typed.rows[0].removed], ['r1', '', false]);
  assert.deepEqual(typed.rows[1], {
    id: 'r1',
    existing: false,
    key: 'host',
    value: 'x',
    multiline: false,
    removed: false,
  });
  // 保存体里只有新增的这一条（已有键被连带改写时，新行与它重复，保存会被 keyDuplicate 拦住）
  assert.deepEqual(kvEditRequest(typed, 'db'), { ok: true, input: { items: [{ key: 'host', value: 'x' }] } });
});

test('edit: a new row whose id is also an existing key (r1) — removing it does not mark the existing key removed', () => {
  const removedNew = kvRemoveRow(clash(), 'r1');
  // 已有键还在、没被标记删除：表单回到打开时的样子，也就不会发出 removeKeys: ['r1']
  assert.deepEqual(removedNew.rows.map((r) => [r.key, r.existing, r.removed]), [['r1', true, false]]);
  assert.deepEqual(kvEditRequest(removedNew, 'db'), { ok: false, error: { kind: 'noChange' } });
});

test('edit: existing rows carry a namespaced id, so no key name (r1, name) shares an id with a new row (r${seq}) or the name field', () => {
  // 名称必填的失败落点在弹窗里用哨兵 name 与行 id 区分：已有键叫 name 时，行 id 不能就是 name
  const edit = kvEditForm(kvSecret({ keys: ['r1', 'r2', 'name'], itemCount: 3 }));
  assert.deepEqual(edit.rows.map((r) => r.id), ['existing:r1', 'existing:r2', 'existing:name']);
  // 连加两行：新增行的 id 与已有行、彼此之间都不重合（React key 与行内控件的 id 都按行 id 定位）
  const twice = kvAddRow(kvAddRow(edit, 'r1'), 'r2');
  const ids = twice.rows.map((r) => r.id);
  assert.equal(new Set(ids).size, ids.length);
  // 反过来：按 id 改 / 删已有键也只动它自己那一行
  const removed = kvRemoveRow(twice, 'existing:r2');
  assert.deepEqual(
    removed.rows.map((r) => [r.id, r.existing, r.removed]),
    [
      ['existing:r1', true, false],
      ['existing:r2', true, true],
      ['existing:name', true, false],
      ['r1', false, false],
      ['r2', false, false],
    ],
  );
  assert.deepEqual(kvEditRequest(removed, 'db'), { ok: true, input: { removeKeys: ['r2'] } });
  const overridden = kvPatchRow(twice, 'existing:name', { value: 'v' });
  assert.deepEqual(overridden.rows.map((r) => r.value), ['', '', 'v', '', '']);
});
