/**
 * 凭据配置页数据库凭证弹窗的表单归约（pages/project/secrets/SecretsPage.databaseForm.ts，零依赖）：
 * 新建必填名称 / 用户名 / 密码，密码字段名沿用 `secret`；编辑留空 = 保留原值、没改动即 noChange（保存禁用依据）；
 * 名称与用户名 trim 后提交，所有函数都不改输入。
 */
import assert from 'node:assert/strict';
import test from 'node:test';
import {
  databaseCreateInput,
  databaseUpdateInput,
  type DatabaseFormState,
} from '../src/pages/project/secrets/SecretsPage.databaseForm.ts';

const form = (overrides: Partial<DatabaseFormState> = {}): DatabaseFormState => ({
  name: 'pg-main',
  username: 'db-user',
  password: '',
  ...overrides,
});

test('create requires name, username, and password and builds the database secret input', () => {
  assert.deepEqual(databaseCreateInput(form()), { ok: false, error: 'passwordRequired' });
  assert.deepEqual(databaseCreateInput(form({ name: '   ', password: 'p' })), {
    ok: false,
    error: 'nameRequired',
  });
  assert.deepEqual(databaseCreateInput(form({ username: '', password: 'p' })), {
    ok: false,
    error: 'usernameRequired',
  });
  assert.deepEqual(databaseCreateInput(form({ password: '  ' })), { ok: false, error: 'passwordRequired' });
  const result = databaseCreateInput(form({ name: '  pg-main  ', username: ' db-user ', password: ' s3cr3t ' }));
  assert.deepEqual(result, {
    ok: true,
    input: {
      name: 'pg-main',
      kind: 'database',
      username: 'db-user',
      secret: ' s3cr3t ',
    },
  });
});

test('edit only sends changed fields; blank password keeps the stored one; nothing changed is noChange', () => {
  const original = { name: 'pg-main', username: 'db-user' };
  assert.deepEqual(databaseUpdateInput(form(), original), { ok: false, error: 'noChange' });
  assert.deepEqual(databaseUpdateInput(form({ password: '   ' }), original), {
    ok: false,
    error: 'noChange',
  });
  assert.deepEqual(databaseUpdateInput(form({ name: 'renamed', username: 'db-user' }), original), {
    ok: true,
    input: { name: 'renamed' },
  });
  assert.deepEqual(databaseUpdateInput(form({ username: 'ro' }), original), {
    ok: true,
    input: { username: 'ro' },
  });
  assert.deepEqual(databaseUpdateInput(form({ password: 'new-pass' }), original), {
    ok: true,
    input: { secret: 'new-pass' },
  });
  assert.deepEqual(
    databaseUpdateInput(form({ name: ' renamed ', username: ' ro ', password: ' new-pass ' }), original),
    { ok: true, input: { name: 'renamed', username: 'ro', secret: ' new-pass ' } },
  );
  // blank name / username still rejected on edit
  assert.deepEqual(databaseUpdateInput(form({ name: ' ' }), original), {
    ok: false,
    error: 'nameRequired',
  });
  assert.deepEqual(databaseUpdateInput(form({ username: '' }), original), {
    ok: false,
    error: 'usernameRequired',
  });
});

test('reductions do not mutate the form object', () => {
  const input = form({ name: ' pg ', username: ' u ', password: 'p' });
  const snapshot = { ...input };
  databaseCreateInput(input);
  databaseUpdateInput(input, { name: 'pg', username: 'u' });
  assert.deepEqual(input, snapshot);
});
