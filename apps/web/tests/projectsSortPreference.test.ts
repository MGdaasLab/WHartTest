/**
 * 项目管理页「排序」偏好（零依赖叶子 ProjectsPage.listing.ts，node:test 直接驱动纯函数）：
 * - 按用户记 localStorage（键带账号 id），顶栏项目选择器读同一份让下拉顺序跟随列表排序；
 * - JSON 损坏 / 形状不符 / 白名单外的 key 与 dir 一律回落默认（t-1319 复合默认：状态优先 + 创建时间倒序）；
 * - 写入只改当前账号一个键，别的账号 / 标签页刚写的项原样保留（后写者胜）；
 * - 偏好键版本化（t-1319）：v1 → v2，旧 v1 键不读不写不迁移，存量用户重置为新默认。
 * 偏好存储与排序纯函数同在零依赖叶子 ProjectsPage.listing.ts（白名单与默认值不重复实现）。
 */
import assert from 'node:assert/strict';
import test from 'node:test';
import {
  DEFAULT_PROJECT_SORT,
  PROJECT_SORT_DIRECTIONS,
  PROJECT_SORT_KEYS,
  parseProjectSortPreferences,
  projectSortKey,
  readProjectSort,
  resolveProjectSort,
  withProjectSort,
  writeProjectSort,
  PROJECT_SORT_PREFERENCE_KEY,
  type ProjectSort,
} from '../src/pages/projects/ProjectsPage.listing.ts';

/* ---------- 解析与回落：纯函数 ---------- */

test('排序偏好解析：JSON 损坏 / 形状不符 / 白名单外的值都视为空，合法值原样保留', () => {
  assert.deepEqual(parseProjectSortPreferences(null), {});
  assert.deepEqual(parseProjectSortPreferences(''), {});
  assert.deepEqual(parseProjectSortPreferences('not json'), {});
  assert.deepEqual(parseProjectSortPreferences('[]'), {}, '数组不是合法形状');
  assert.deepEqual(parseProjectSortPreferences('"name"'), {}, '裸字符串不是合法形状');
  assert.deepEqual(
    parseProjectSortPreferences(JSON.stringify({ u1: { key: 'name', dir: 'asc' } })),
    { u1: { key: 'name', dir: 'asc' } },
  );
  assert.deepEqual(
    parseProjectSortPreferences(
      JSON.stringify({ u1: { key: 'owner', dir: 'asc' }, u2: { key: 'name', dir: 'up' }, u3: 'name' }),
    ),
    {},
    '白名单外的 key / dir / 非对象值一律丢弃',
  );
});

test('排序回落：没存过 / 缺字段 / 白名单外都回默认（复合默认：状态优先 + 创建时间降序）', () => {
  assert.deepEqual(DEFAULT_PROJECT_SORT, { key: 'createdAt', dir: 'desc' });
  assert.deepEqual(resolveProjectSort({}, 'u1'), DEFAULT_PROJECT_SORT);
  assert.deepEqual(resolveProjectSort({ u1: { key: 'name', dir: 'asc' } }, 'u1'), { key: 'name', dir: 'asc' });
  const missingDir = { key: 'name' } as unknown as ProjectSort;
  assert.deepEqual(resolveProjectSort({ u1: missingDir }, 'u1'), DEFAULT_PROJECT_SORT, '缺 dir 不信任');
  const bogusKey = { key: 'owner', dir: 'asc' } as unknown as ProjectSort;
  assert.deepEqual(resolveProjectSort({ u1: bogusKey }, 'u1'), DEFAULT_PROJECT_SORT, '解析层不该出现这种值，防御性回落');
  for (const key of PROJECT_SORT_KEYS) {
    assert.ok(key === 'createdAt' || key === 'updatedAt' || key === 'name');
  }
  for (const dir of PROJECT_SORT_DIRECTIONS) {
    assert.ok(dir === 'asc' || dir === 'desc');
  }
});

test('偏好键按账号分：不同账号互不覆盖，没拿到账号时归空键', () => {
  assert.equal(projectSortKey('u1'), 'u1');
  assert.equal(projectSortKey(null), '');
  assert.equal(projectSortKey(undefined), '');
});

test('withProjectSort：只改一个键，别的账号刚写的项原样保留（后写者胜）；写入值白名单归一', () => {
  const raw = JSON.stringify({ u1: { key: 'updatedAt', dir: 'desc' }, u2: { key: 'name', dir: 'desc' } });
  const next = withProjectSort(raw, 'u1', { key: 'name', dir: 'asc' });
  assert.deepEqual(next, { u1: { key: 'name', dir: 'asc' }, u2: { key: 'name', dir: 'desc' } });
  const fromCorrupt = withProjectSort('broken{', 'u1', { key: 'name', dir: 'desc' });
  assert.deepEqual(fromCorrupt, { u1: { key: 'name', dir: 'desc' } }, '原文损坏按空表起算');
  const laundered = withProjectSort(JSON.stringify({ u1: { key: 'owner' } }), 'u2', DEFAULT_PROJECT_SORT);
  assert.deepEqual(laundered, { u2: DEFAULT_PROJECT_SORT }, '别的键里的白名单外值不保留');
});

/* ---------- localStorage 读写（node 里 stub globalThis.localStorage） ---------- */

/** 最小 localStorage 替身：可选地让读写抛错，模拟隐私模式 / 配额失败。 */
function stubStorage(options: { failGet?: boolean; failSet?: boolean } = {}): Record<string, string> {
  const bag: Record<string, string> = {};
  const fake = {
    getItem: (key: string) => {
      if (options.failGet) throw new Error('storage unavailable');
      return Object.prototype.hasOwnProperty.call(bag, key) ? bag[key] : null;
    },
    setItem: (key: string, value: string) => {
      if (options.failSet) throw new Error('storage unavailable');
      bag[key] = value;
    },
  };
  (globalThis as Record<string, unknown>).localStorage = fake;
  return bag;
}

test('排序偏好持久化：切换即写 localStorage，重读（模拟刷新后的新进程）保持一致', () => {
  const bag = stubStorage();
  assert.deepEqual(readProjectSort('u1'), DEFAULT_PROJECT_SORT, '没存过回复合默认（状态优先 + 创建时间倒序）');
  writeProjectSort('u1', { key: 'name', dir: 'asc' });
  assert.deepEqual(JSON.parse(bag[PROJECT_SORT_PREFERENCE_KEY]!), {
    u1: { key: 'name', dir: 'asc' },
  });
  assert.deepEqual(readProjectSort('u1'), { key: 'name', dir: 'asc' }, '重进页面按本地偏好恢复排序');
});

test('排序偏好按账号隔离：u2 没选过仍是默认，u1 的名称升序不影响别人', () => {
  stubStorage();
  writeProjectSort('u1', { key: 'name', dir: 'asc' });
  assert.deepEqual(readProjectSort('u2'), DEFAULT_PROJECT_SORT);
  assert.deepEqual(readProjectSort(null), DEFAULT_PROJECT_SORT);
});

test('storage 不可用（隐私模式 / 配额）：读回默认、写不抛，页面会话内由 setState 兜住', () => {
  stubStorage({ failGet: true, failSet: true });
  assert.deepEqual(readProjectSort('u1'), DEFAULT_PROJECT_SORT);
  assert.doesNotThrow(() => writeProjectSort('u1', { key: 'name', dir: 'asc' }));
});

test('损坏的存储原文：读回默认排序，下一次写入自动修复整表', () => {
  const bag = stubStorage();
  bag[PROJECT_SORT_PREFERENCE_KEY] = '{oops';
  assert.deepEqual(readProjectSort('u1'), DEFAULT_PROJECT_SORT);
  writeProjectSort('u1', { key: 'name', dir: 'desc' });
  assert.deepEqual(JSON.parse(bag[PROJECT_SORT_PREFERENCE_KEY]!), {
    u1: { key: 'name', dir: 'desc' },
  });
});

test('同账号后写者胜：两次切换只留最后一次，别的标签页写入的其它账号键不受影响', () => {
  const bag = stubStorage();
  writeProjectSort('u1', { key: 'name', dir: 'asc' });
  writeProjectSort('u2', { key: 'updatedAt', dir: 'asc' });
  writeProjectSort('u1', { key: 'createdAt', dir: 'desc' });
  assert.deepEqual(readProjectSort('u1'), DEFAULT_PROJECT_SORT);
  assert.deepEqual(readProjectSort('u2'), { key: 'updatedAt', dir: 'asc' });
});

test('偏好键版本化（t-1319）：v2 键名；旧 v1 键不读不写不迁移，存量用户重置为新默认', () => {
  assert.equal(PROJECT_SORT_PREFERENCE_KEY, 'wharttest.projects.sort.v2');
  const bag = stubStorage();
  // 存量用户：v1 键里存着旧语义偏好（旧默认 updatedAt 降序或自定义列排序）。
  bag['wharttest.projects.sort.v1'] = JSON.stringify({ u1: { key: 'name', dir: 'asc' } });
  assert.deepEqual(
    readProjectSort('u1'),
    DEFAULT_PROJECT_SORT,
    'v1 旧偏好不遮蔽新默认（复合排序：状态优先 + 时间倒序）',
  );
  writeProjectSort('u1', { key: 'name', dir: 'desc' });
  assert.deepEqual(
    JSON.parse(bag['wharttest.projects.sort.v1']!),
    { u1: { key: 'name', dir: 'asc' } },
    '旧 v1 键原样留在 storage（不清理、不改写）',
  );
  assert.deepEqual(
    JSON.parse(bag[PROJECT_SORT_PREFERENCE_KEY]!),
    { u1: { key: 'name', dir: 'desc' } },
    '新写入只落 v2 键，用户再自定义从 v2 生效',
  );
});
