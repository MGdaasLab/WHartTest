/**
 * 侧栏右列「条目顺序」桶：与分组数组并存于同一个 localStorage.wharttest.navOrder。
 *
 * 回归：写入后读取一致、缺失条目按默认顺序补位、已下线条目忽略、分组之间互不影响、
 * 平台层 / 项目层互不影响、老格式（只有分组数组）读取不报错，且两类写入互不覆盖。
 */
import assert from 'node:assert/strict';
import test from 'node:test';
import {
  NAV_ORDER_KEY,
  importNavOrderStore,
  readNavItemOrder,
  readNavOrder,
  readRawNavOrderStore,
  setNavOrderWriteListener,
  writeNavItemOrder,
  writeNavOrder,
} from '../src/host/navLayout.ts';

/** node 里没有 localStorage：换上假的跑一段，跑完摘掉（与 versionPreference.test.ts 同一做法）。 */
async function withStorage<T>(
  initial: Record<string, string>,
  run: (table: Map<string, string>) => Promise<T> | T,
): Promise<T> {
  const table = new Map(Object.entries(initial));
  const storage = {
    get length() {
      return table.size;
    },
    clear: () => table.clear(),
    getItem: (key: string) => table.get(key) ?? null,
    key: (index: number) => [...table.keys()][index] ?? null,
    removeItem: (key: string) => {
      table.delete(key);
    },
    setItem: (key: string, value: string) => {
      table.set(key, value);
    },
  } satisfies Storage;
  Object.defineProperty(globalThis, 'localStorage', { value: storage, configurable: true, writable: true });
  try {
    return await run(table);
  } finally {
    Reflect.deleteProperty(globalThis, 'localStorage');
  }
}

const IDS = ['dashboard', 'projects', 'nodes', 'notifications'] as const;

test('write → read round trip: the saved order comes back unchanged on the same layer', async () => {
  await withStorage({}, () => {
    writeNavItemOrder(['notifications', 'dashboard', 'nodes', 'projects'], 'g1', 'platform');
    assert.deepEqual(readNavItemOrder('g1', IDS, 'platform'), [
      'notifications',
      'dashboard',
      'nodes',
      'projects',
    ]);
    // 同一存储里多个分组各自记忆
    writeNavItemOrder(['nodes', 'dashboard', 'notifications', 'projects'], 'g2', 'platform');
    assert.deepEqual(readNavItemOrder('g2', IDS, 'platform'), ['nodes', 'dashboard', 'notifications', 'projects']);
    assert.deepEqual(readNavItemOrder('g1', IDS, 'platform'), [
      'notifications',
      'dashboard',
      'nodes',
      'projects',
    ]);
  });
});

test('missing items are filled before the first default successor present in the saved order (else appended)', async () => {
  await withStorage({}, () => {
    // 新增条目 projects 的默认后继 nodes 在记忆顺序里：补在 nodes 之前，而不是追加到末尾；
    // 默认顺序里排在最后、没有任何后继在场的 notifications 追加到末尾
    writeNavItemOrder(['nodes', 'dashboard'], 'g1', 'platform');
    assert.deepEqual(readNavItemOrder('g1', IDS, 'platform'), ['projects', 'nodes', 'dashboard', 'notifications']);
    // 只记了一条：其余全部按默认顺序补位 → 回到默认顺序
    writeNavItemOrder(['notifications'], 'g1');
    assert.deepEqual(readNavItemOrder('g1', IDS, 'platform'), ['dashboard', 'projects', 'nodes', 'notifications']);
    // 默认首位 dashboard 缺失：补在它的默认后继 projects 之前，哪怕 projects 已被挪到中间
    writeNavItemOrder(['notifications', 'projects', 'nodes'], 'g1', 'platform');
    assert.deepEqual(readNavItemOrder('g1', IDS, 'platform'), ['notifications', 'dashboard', 'projects', 'nodes']);
  });
});

test('retired / unknown items are ignored and duplicates collapse', async () => {
  await withStorage({}, () => {
    writeNavItemOrder(['nodes', 'retired-page', 'nodes', 'dashboard'], 'g1', 'platform');
    assert.deepEqual(readNavItemOrder('g1', IDS, 'platform'), ['projects', 'nodes', 'dashboard', 'notifications']);
  });
});

test('groups do not affect each other', async () => {
  await withStorage({}, () => {
    writeNavItemOrder(['notifications', 'dashboard'], 'g1', 'platform');
    assert.deepEqual(readNavItemOrder('g2', IDS, 'platform'), [...IDS]);
    writeNavItemOrder(['nodes', 'dashboard'], 'g2', 'platform');
    assert.deepEqual(readNavItemOrder('g1', IDS, 'platform'), ['projects', 'nodes', 'notifications', 'dashboard']);
    assert.deepEqual(readNavItemOrder('g2', IDS, 'platform'), ['projects', 'nodes', 'dashboard', 'notifications']);
  });
});

test('platform and project layers keep separate item orders under separate buckets', async () => {
  await withStorage({}, (table) => {
    writeNavItemOrder(['notifications', 'dashboard'], 'config', 'platform');
    writeNavItemOrder(['nodes', 'dashboard'], 'config', 'project');
    assert.deepEqual(readNavItemOrder('config', IDS, 'platform'), ['projects', 'nodes', 'notifications', 'dashboard']);
    assert.deepEqual(readNavItemOrder('config', IDS, 'project'), ['projects', 'nodes', 'dashboard', 'notifications']);
    const stored = JSON.parse(table.get(NAV_ORDER_KEY) ?? '{}') as Record<string, unknown>;
    assert.deepEqual(stored.platformItems, { config: ['notifications', 'dashboard'] });
    assert.deepEqual(stored.projectItems, { config: ['nodes', 'dashboard'] });
  });
});

test('legacy format (group arrays only) reads without throwing and falls back to the default item order', async () => {
  const legacy = JSON.stringify({ platform: ['g2', 'g1'], project: ['g1'] });
  await withStorage({ [NAV_ORDER_KEY]: legacy }, (table) => {
    assert.deepEqual(readNavItemOrder('g1', IDS, 'platform'), [...IDS]);
    assert.deepEqual(readNavItemOrder('g1', IDS, 'project'), [...IDS]);
    // 分组数组仍按原样读出：老数据不受条目桶影响
    assert.deepEqual(readNavOrder(['g1', 'g2'], 'platform'), ['g2', 'g1']);
    assert.deepEqual(readNavOrder(['g1', 'g2'], 'project'), ['g1', 'g2']);

    // 写条目顺序不覆盖分组数组
    writeNavItemOrder(['nodes', 'dashboard'], 'g1', 'platform');
    const afterItems = JSON.parse(table.get(NAV_ORDER_KEY) ?? '{}') as Record<string, unknown>;
    assert.deepEqual(afterItems.platform, ['g2', 'g1']);
    assert.deepEqual(afterItems.project, ['g1']);
    assert.deepEqual(afterItems.platformItems, { g1: ['nodes', 'dashboard'] });

    // 写分组顺序也不覆盖条目桶
    writeNavOrder(['g1', 'g2'], 'platform');
    const afterGroups = JSON.parse(table.get(NAV_ORDER_KEY) ?? '{}') as Record<string, unknown>;
    assert.deepEqual(afterGroups.platform, ['g1', 'g2']);
    assert.deepEqual(afterGroups.platformItems, { g1: ['nodes', 'dashboard'] });
    assert.deepEqual(readNavItemOrder('g1', IDS, 'platform'), ['projects', 'nodes', 'dashboard', 'notifications']);
  });
});

test('corrupt payloads and unavailable storage never throw: the default order is used', async () => {
  await withStorage({ [NAV_ORDER_KEY]: '{not json' }, () => {
    assert.deepEqual(readNavItemOrder('g1', IDS), [...IDS]);
    writeNavItemOrder(['nodes', 'dashboard'], 'g1', 'platform');
    assert.deepEqual(readNavItemOrder('g1', IDS, 'platform'), ['projects', 'nodes', 'dashboard', 'notifications']);
  });
  await withStorage({ [NAV_ORDER_KEY]: JSON.stringify({ platformItems: ['not', 'an', 'object'], projectItems: 'x' }) }, () => {
    assert.deepEqual(readNavItemOrder('g1', IDS, 'platform'), [...IDS]);
    assert.deepEqual(readNavItemOrder('g1', IDS, 'project'), [...IDS]);
  });
  await withStorage({ [NAV_ORDER_KEY]: JSON.stringify({ platformItems: { g1: 'nope', g2: [1, '', null, 'nodes'] } }) }, () => {
    // 非字符串项被丢弃，只剩合法 id
    assert.deepEqual(readNavItemOrder('g2', IDS, 'platform'), ['dashboard', 'projects', 'nodes', 'notifications']);
    assert.deepEqual(readNavItemOrder('g1', IDS, 'platform'), [...IDS]);
  });

  // 没有 localStorage（node 默认）：读成默认顺序、写入不抛
  Reflect.deleteProperty(globalThis, 'localStorage');
  assert.deepEqual(readNavItemOrder('g1', IDS, 'platform'), [...IDS]);
  assert.doesNotThrow(() => writeNavItemOrder(['nodes'], 'g1', 'platform'));

  // getItem / setItem 抛错（隐私模式 / 配额）：同样只影响记忆
  Object.defineProperty(globalThis, 'localStorage', {
    value: {
      getItem: () => {
        throw new Error('blocked');
      },
      setItem: () => {
        throw new Error('QuotaExceededError');
      },
    },
    configurable: true,
    writable: true,
  });
  try {
    assert.deepEqual(readNavItemOrder('g1', IDS, 'platform'), [...IDS]);
    assert.doesNotThrow(() => writeNavItemOrder(['nodes'], 'g1', 'platform'));
  } finally {
    Reflect.deleteProperty(globalThis, 'localStorage');
  }
});

test('readRawNavOrderStore / importNavOrderStore: the whole store round-trips for per-account sync', async () => {
  await withStorage({}, () => {
    const storage = globalThis.localStorage as Storage;
    // 空存储读回 null（服务端同步据此判断「本地还没有任何顺序」）
    assert.equal(readRawNavOrderStore(), null);

    writeNavOrder(['g2', 'g1'], 'platform');
    writeNavItemOrder(['nodes', 'dashboard'], 'g1', 'project');
    const raw = readRawNavOrderStore() as Record<string, unknown>;
    assert.deepEqual(raw.platform, ['g2', 'g1']);
    assert.deepEqual(raw.projectItems, { g1: ['nodes', 'dashboard'] });

    // 清空后整体导入：读回一致，且两种写入互相保留
    storage.removeItem(NAV_ORDER_KEY);
    assert.equal(readRawNavOrderStore(), null);
    assert.equal(importNavOrderStore(raw), true);
    assert.deepEqual(readNavOrder(['g1', 'g2'], 'platform'), ['g2', 'g1']);
    assert.deepEqual(readNavItemOrder('g1', ['dashboard', 'nodes'], 'project'), ['nodes', 'dashboard']);
  });
});

test('importNavOrderStore keeps only known buckets and rejects non-object payloads', async () => {
  await withStorage({}, () => {
    const storage = globalThis.localStorage as Storage;
    // 未知桶与非法条目被丢弃；合法桶保留
    assert.equal(
      importNavOrderStore({
        platform: ['g1', 2, ''],
        platformItems: { g1: ['nodes', ''] },
        project: 'not-a-list',
        legacy: { keep: 'me' },
      }),
      true,
    );
    const stored = JSON.parse(storage.getItem(NAV_ORDER_KEY) ?? 'null') as Record<string, unknown>;
    assert.deepEqual(Object.keys(stored).sort(), ['platform', 'platformItems']);
    assert.deepEqual(stored.platform, ['g1']);
    assert.deepEqual(stored.platformItems, { g1: ['nodes'] });

    // 全部非法 → 不写入（保留原存储）、回 false
    storage.setItem(NAV_ORDER_KEY, JSON.stringify({ platform: ['g9'] }));
    assert.equal(importNavOrderStore({ garbage: [1, 2] }), false);
    assert.deepEqual(JSON.parse(storage.getItem(NAV_ORDER_KEY) ?? '{}').platform, ['g9']);

    // 非对象整体拒绝
    assert.equal(importNavOrderStore(null), false);
    assert.equal(importNavOrderStore(['platform']), false);
    assert.equal(importNavOrderStore('x'), false);
  });
});

test('writes notify the sync listener; server imports do not (no push-back loop)', async () => {
  await withStorage({}, () => {
    let writes = 0;
    setNavOrderWriteListener(() => {
      writes += 1;
    });
    try {
      writeNavOrder(['g2', 'g1'], 'platform');
      writeNavItemOrder(['nodes', 'dashboard'], 'g1', 'platform');
      assert.equal(writes, 2);

      // 服务端回灌（import）不算本地改动：不触发监听，避免把刚下发的值再 PUT 回去
      importNavOrderStore({ platform: ['g1', 'g2'] });
      assert.equal(writes, 2);

      // 监听抛错不影响写入本身（每次被调用仍会计数）
      setNavOrderWriteListener(() => {
        writes += 1;
        throw new Error('sync down');
      });
      assert.doesNotThrow(() => writeNavOrder(['g1', 'g2'], 'platform'));
    } finally {
      setNavOrderWriteListener(null);
    }
    assert.equal(writes, 3);
  });
});