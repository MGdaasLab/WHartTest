import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import { formatCreatedAt, sortUsersByCreatedAtDesc } from '../src/pages/settings/panes/users/userCreatedAt.ts';
import type { UserRecord } from '../src/pages/settings/panes/users/usersApi.ts';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const webSrc = path.resolve(__dirname, '../src');
const paneDir = path.join(webSrc, 'pages/settings/panes/users');
const userTable = fs.readFileSync(path.join(paneDir, 'UserTable.tsx'), 'utf8');
const hook = fs.readFileSync(path.join(paneDir, 'useUserDirectory.ts'), 'utf8');

/** 构造最小成员记录（只带排序 / 展示用到的字段）。 */
function user(id: string, createdAt: string): UserRecord {
  return {
    id,
    tenantId: 't-1',
    email: `${id}@example.com`,
    displayName: id,
    role: 'tester',
    roleLabel: '测试工程师',
    orgId: '',
    orgName: '',
    status: 'active',
    presence: '离线',
    lastActiveLabel: '',
    lastLoginAt: '',
    createdAt,
  };
}

test('创建时间列：格式化为本地「YYYY-MM-DD HH:mm」，缺失 / 非法时间显示为空（列内兜底「—」）', () => {
  // 用本地时区构造，断言与时区无关。
  const local = new Date(2026, 10, 17, 10, 20); // 月份 0 基：10 = 11 月。
  assert.equal(formatCreatedAt(local.toISOString()), '2026-11-17 10:20');
  assert.equal(formatCreatedAt(''), '');
  assert.equal(formatCreatedAt('not-a-timestamp'), '');
});

test('列表默认按创建时间倒序：最新在前，缺失 / 非法时间排最后，同值保持稳定', () => {
  const items = [
    user('u-old', '2026-11-17T00:00:00+08:00'),
    user('u-new', '2026-12-19T11:00:00+08:00'),
    user('u-missing', ''),
    user('u-mid', '2026-12-01T08:30:00+08:00'),
    user('u-broken', 'not-a-timestamp'),
  ];
  const sorted = sortUsersByCreatedAtDesc(items);
  assert.deepEqual(sorted.map((u) => u.id), [
    'u-new',
    'u-mid',
    'u-old',
    'u-missing',
    'u-broken',
  ], '新创建在前，缺失与非法时间兜底在最后');
  // 纯函数：不改入参顺序。
  assert.equal(items[0].id, 'u-old');
  // 两个缺失时间的成员保持原有相对顺序（稳定排序）。
  const ties = sortUsersByCreatedAtDesc([user('u-a', ''), user('u-b', '')]);
  assert.deepEqual(ties.map((u) => u.id), ['u-a', 'u-b']);
  assert.deepEqual(sortUsersByCreatedAtDesc([]), []);
});

test('成员表格有「创建时间」列：双语列头、复用后端 createdAt，样式对齐「最近登录」列', () => {
  assert.match(userTable, /title: copy\.colCreatedAt,/, '「创建时间」列头定义存在');
  assert.match(userTable, /key: 'createdAt',/, '列 key 为 createdAt');
  assert.match(userTable, /formatCreatedAt\(user\.createdAt\) \|\| '—'/, '单元格复用 formatCreatedAt，空值兜底「—」');
  assert.match(userTable, /colCreatedAt: '创建时间',/, '中文列头');
  assert.match(userTable, /colCreatedAt: 'Created',/, '英文列头');
  assert.match(userTable, /scroll=\{\{ x: 1400,/, '横向滚动宽度随新列扩展');
});

test('成员列表取数后默认按创建时间倒序（前端纯函数兜底）', () => {
  assert.match(hook, /sortUsersByCreatedAtDesc\(result\.items\)/, '取数结果经 sortUsersByCreatedAtDesc 排序');
  assert.match(hook, /import \{ sortUsersByCreatedAtDesc \} from '\.\/userCreatedAt';/, '排序来自零依赖叶子模块');
});
