/**
 * 版本范围偏好（host/versionPreference.ts）的规定：键按「用户 × 项目」拼（值是版本 id 或「全部版本」的哨兵 '*'）、原文损坏视为空、
 * 生效版本的回落规则（存的版本已删除 / 从没选过 → 创建时间最新的非归档版本；已归档的版本在列表里就还算所选版本——归档不影响选择）、
 * 版本范围的解析（存的是列表里的版本 → 只看它的增量，其余——显式选了「全部版本」、从没选过、已删除——都是全部版本）、
 * 内存镜像按 key 隔离、写入以最新整表为基准，以及失效的 id 什么时候才能落库成「全部版本」（WHTEST-592 + 569：
 * 所选版本确实失效（已被删除，经重拉核对）才算，这个键仍是本页看到的那个失效值才写；
 * 没存过与显式的「全部版本」是默认值，不落库——新建的版本不会改变任何人的显式选择）。
 * node 里没有 localStorage：读取按失败处理（null → 空），写入只落在镜像上——正好验「storage 不可用时本次会话内仍然生效」；
 * 跨标签页的写入规则用一个假的 localStorage（WHTEST-569）：两个「标签页」共用同一张表，而 node 里没有 storage 事件，
 * 正好模拟「另一个标签页刚写、本页的镜像还没收到事件」。
 */
import assert from 'node:assert/strict';
import test from 'node:test';
import {
  ALL_VERSIONS,
  VERSION_PREFERENCE_KEY,
  createMissingVersionVerifier,
  parseVersionPreferences,
  pinCurrentFallback,
  preferencesSnapshot,
  resolveCurrentVersion,
  resolveVersionScope,
  storedVersionState,
  subscribePreferences,
  versionPreferenceKey,
  withPreference,
  writePreference,
} from '../src/host/versionPreference.ts';

const version = (id: string, status = 'active', createdAt = '2026-01-01T00:00:00Z') => ({
  id,
  name: id,
  note: '',
  status,
  anchors: [],
  createdBy: '',
  createdByName: '',
  createdAt,
  updatedAt: '',
  lockedAt: null,
  lockedByName: '',
  releasedAt: null,
  archivedAt: null,
});

test('the preference key is per user × project; missing user or project still gives a stable key', () => {
  // v2：v1 键作废——v1 里的值是旧逻辑下回落固定下来的版本 id，分不清是不是用户亲手选的；换键名后所有人从「全部版本」开始。
  assert.equal(VERSION_PREFERENCE_KEY, 'wharttest.project.version.v2');
  assert.equal(ALL_VERSIONS, '*', '「全部版本」的哨兵值不是版本 id（版本 id 是 UUID），不会被当成某个版本');
  assert.equal(versionPreferenceKey('u1', 'p1'), 'u1:p1');
  assert.notEqual(versionPreferenceKey('u1', 'p1'), versionPreferenceKey('u2', 'p1'), '同一项目不同账号不覆盖');
  assert.notEqual(versionPreferenceKey('u1', 'p1'), versionPreferenceKey('u1', 'p2'), '同一账号不同项目不覆盖');
  assert.equal(versionPreferenceKey(null, 'p1'), ':p1');
  assert.equal(versionPreferenceKey('u1', null), 'u1:');
});

test('a damaged or misshaped stored value counts as empty; only non-empty string values survive', () => {
  assert.deepEqual(parseVersionPreferences(null), {});
  assert.deepEqual(parseVersionPreferences(''), {});
  assert.deepEqual(parseVersionPreferences('{not json'), {});
  assert.deepEqual(parseVersionPreferences('42'), {}, '标量不是对象');
  assert.deepEqual(parseVersionPreferences('[{"u:p":"v"}]'), {}, '数组不是对象');
  assert.deepEqual(parseVersionPreferences('null'), {});
  assert.deepEqual(
    parseVersionPreferences(JSON.stringify({ 'u:p': 'v1', 'u:q': '', 'u:r': 7, 'u:s': null, 'u:t': 'v2' })),
    { 'u:p': 'v1', 'u:t': 'v2' },
  );
});

test('the stored version wins while it is still in the list', () => {
  const versions = [version('v3', 'active', '2026-03-01T00:00:00Z'), version('v2', 'locked', '2026-02-01T00:00:00Z'), version('v1')];
  assert.equal(resolveCurrentVersion(versions, 'v2')?.id, 'v2');
  assert.equal(resolveCurrentVersion(versions, 'v1')?.id, 'v1');
});

test('a stored version that is gone falls back to the newest non-archived version; an archived one in the list still wins; nothing left → null', () => {
  const versions = [
    version('v3', 'active', '2026-03-01T00:00:00Z'),
    version('v2', 'archived', '2026-04-01T00:00:00Z'),
    version('v1', 'locked', '2026-02-01T00:00:00Z'),
  ];
  // 选的已归档但仍在列表里：就是它（归档不影响选择）；从没选过、选的不在列表里：回落到最新的非归档版本（v2 虽然更新但已归档）。
  assert.equal(resolveCurrentVersion(versions, 'v2')?.id, 'v2');
  assert.equal(resolveCurrentVersion(versions, null)?.id, 'v3');
  assert.equal(resolveCurrentVersion(versions, 'gone')?.id, 'v3');
  // 列表不按时间排（刷新后的乱序）也按 createdAt 取最新。
  assert.equal(resolveCurrentVersion([...versions].reverse(), null)?.id, 'v3');
  assert.equal(resolveCurrentVersion([version('a', 'archived')], null), null);
  assert.equal(resolveCurrentVersion([], 'x'), null);
  // 创建时间并列：保留靠前的那一个（只有严格更新才替换）。
  assert.equal(resolveCurrentVersion([version('a'), version('b')], null)?.id, 'a');
  // 创建时间解析不了：不把它当成最新。
  assert.equal(resolveCurrentVersion([version('bad', 'active', 'nope'), version('ok')], null)?.id, 'ok');
  // 存的是「全部版本」的哨兵值：它不是版本 id，自然回落到最新的非归档版本（生效版本照旧解析）。
  assert.equal(resolveCurrentVersion(versions, ALL_VERSIONS)?.id, 'v3');
});

/* ---------- 版本范围（WHTEST-944）：存的是列表里未归档的版本 → 只看它的增量，其余都是全部版本 ---------- */

test('the scope is only "version" when a version in the list is explicitly selected; everything else is "all"', () => {
  const versions = [
    version('v3', 'active', '2026-03-01T00:00:00Z'),
    version('v2', 'archived', '2026-02-01T00:00:00Z'),
    version('v1', 'locked'),
  ];
  assert.equal(resolveVersionScope(versions, 'v1'), 'version', '存的是列表里未归档的版本 → 只看它的增量');
  assert.equal(resolveVersionScope(versions, ALL_VERSIONS), 'all', '显式选了「全部版本」');
  assert.equal(resolveVersionScope(versions, null), 'all', '从没选过：默认就是全部版本');
  assert.equal(resolveVersionScope(versions, 'v2'), 'version', '已归档的也算：归档不影响选择');
  assert.equal(resolveVersionScope(versions, 'gone'), 'all', '所选版本不在列表里（已被删除）');
  // 「全部版本」不是某个版本：不参与「在不在列表里」的核对，也不算失效。
  assert.equal(storedVersionState(versions, ALL_VERSIONS), 'all');
});

test('the ALL_VERSIONS sentinel persists like a value: writePreference stores "*", pinCurrentFallback replaces a stale id with "*"', async () => {
  // 显式选「全部版本」也要落库（区别于从没选过的默认值，后者不写）；失效的 id 条件落库成 '*'。
  await withStorage({}, (table) => {
    writePreference('k:p', ALL_VERSIONS);
    assert.equal(preferencesSnapshot()['k:p'], ALL_VERSIONS, '镜像同步');
    assert.equal(stored(table)?.['k:p'], '*', '表里存的是哨兵值 "*"');
  });
  await withStorage({ [VERSION_PREFERENCE_KEY]: JSON.stringify({ 'k:p': 'v1', 'o:q': 'v9' }) }, (table) => {
    assert.equal(pinCurrentFallback('k:p', 'v1', ALL_VERSIONS), true, '失效的 id 换成「全部版本」');
    assert.deepEqual(stored(table), { 'k:p': '*', 'o:q': 'v9' }, '只改这一个键');
    assert.equal(preferencesSnapshot()['k:p'], ALL_VERSIONS, '镜像同步');
  });
});

test('the in-memory mirror is keyed per user × project, notifies subscribers, and works without localStorage', () => {
  let notified = 0;
  const unsubscribe = subscribePreferences(() => {
    notified += 1;
  });
  const before = preferencesSnapshot();
  writePreference('u1:p1', 'v1');
  writePreference('u2:p1', 'v2');
  assert.equal(notified, 2, '每次写入通知一次');
  const after = preferencesSnapshot();
  assert.equal(after['u1:p1'], 'v1');
  assert.equal(after['u2:p1'], 'v2', '另一个账号的偏好不受影响');
  assert.notEqual(after, before, '写入产生新的快照对象（useSyncExternalStore 靠引用变化重渲染）');
  writePreference('u1:p1', 'v9');
  assert.equal(preferencesSnapshot()['u1:p1'], 'v9');
  unsubscribe();
  writePreference('u1:p1', 'v1');
  assert.equal(notified, 3, '退订后不再通知');
});

/* ---------- WHTEST-569：跨标签页的写入以最新整表为基准；回落值条件落库 ---------- */

/** 假的 localStorage：两个「标签页」共用同一张表，记下每次写入。 */
function fakeStorage(initial: Record<string, string> = {}): { storage: Storage; table: Map<string, string>; writes: { key: string; value: string }[] } {
  const table = new Map(Object.entries(initial));
  const writes: { key: string; value: string }[] = [];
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
      writes.push({ key, value });
    },
  } satisfies Storage;
  return { storage, table, writes };
}

/** 换上假的 localStorage 跑一段，跑完摘掉（后面的用例回到「没有 localStorage」）。 */
async function withStorage<T>(initial: Record<string, string>, run: (table: Map<string, string>) => Promise<T> | T): Promise<T> {
  const { storage, table } = fakeStorage(initial);
  Object.defineProperty(globalThis, 'localStorage', { value: storage, configurable: true, writable: true });
  try {
    return await run(table);
  } finally {
    Reflect.deleteProperty(globalThis, 'localStorage');
  }
}

const stored = (table: Map<string, string>) => JSON.parse(table.get(VERSION_PREFERENCE_KEY) ?? 'null') as Record<string, string>;

test('a write re-reads the latest table and changes only its own key: what another tab just wrote to another key survives', async () => {
  // 569b：偏好整表存一个 localStorage 键。修前 writePreference 以内存镜像为基准整表写回——镜像落后于别的标签页刚写的项
  // （storage 事件还没到），那些项就被这次写丢掉。
  await withStorage({}, (table) => {
    writePreference('ta:p', 'v1'); // 本页的镜像从此带着 {ta:p: v1}
    // 另一个标签页在同一张表上写了另一个键；本页还没收到 storage 事件。
    localStorage.setItem(VERSION_PREFERENCE_KEY, JSON.stringify({ 'ta:p': 'v1', 'tb:q': 'v2' }));
    assert.equal(preferencesSnapshot()['tb:q'], undefined, '前提：本页的镜像里没有另一个标签页刚写的 tb:q（node 里没有 storage 事件）');
    writePreference('ta:p', 'v9');
    assert.deepEqual(stored(table), { 'ta:p': 'v9', 'tb:q': 'v2' }, 'tb:q 不能被本页的写入丢掉');
    assert.deepEqual(preferencesSnapshot(), { 'ta:p': 'v9', 'tb:q': 'v2' }, '写入后镜像与整表一致');
    // 同一个键后写者胜：另一个标签页把 ta:p 改成 theirs 之后，本页写别的键不能把自己镜像里的旧值写回去。
    localStorage.setItem(VERSION_PREFERENCE_KEY, JSON.stringify({ 'ta:p': 'theirs', 'tb:q': 'v2' }));
    writePreference('tb:q', 'v3');
    assert.deepEqual(stored(table), { 'ta:p': 'theirs', 'tb:q': 'v3' }, '同一个键后写者胜，本页镜像里的旧值不覆盖别人刚写的');
  });
});

test('resolving the fallback is read-only: it never writes to the table and never notifies', async () => {
  // 解析是纯函数：所选版本被删除时「生效版本」按回落规则解析，已归档的仍在列表里就还是所选版本（归档不影响选择）——
  // 解析本身不写表、不通知。失效 id 的落库另走 pinCurrentFallback 的条件写入（见下面的用例），用户显式切换走 writePreference。
  await withStorage({ [VERSION_PREFERENCE_KEY]: JSON.stringify({ 'fu:p': 'v1' }) }, (table) => {
    let notified = 0;
    const unsubscribe = subscribePreferences(() => {
      notified += 1;
    });
    const versions = [version('v2', 'active', '2026-03-01T00:00:00Z'), version('v1', 'archived')];
    assert.equal(resolveCurrentVersion(versions, 'v1')?.id, 'v1', '已归档但在列表里：就是它（归档不影响选择）');
    assert.equal(resolveCurrentVersion(versions, 'gone')?.id, 'v2', '被删除 → 回落到最新的非归档版本');
    assert.deepEqual(stored(table), { 'fu:p': 'v1' }, '解析不写表：表里仍是用户的选择');
    assert.equal(notified, 0);
    unsubscribe();
    // 用户显式切换才写。
    writePreference('fu:p', 'v2');
    assert.deepEqual(stored(table), { 'fu:p': 'v2' });
  });
});

/* ---------- WHTEST-592：回落值条件落库（同时守住 569） ---------- */

test('the fallback is pinned when this key was never set, or still holds the stale value this tab saw', async () => {
  // 592：修前回落只在读取时生效、不落库，从没选过（或所选已被删除）的用户新建版本时「当前」会被新版本抢走。
  await withStorage({}, (table) => {
    let notified = 0;
    const unsubscribe = subscribePreferences(() => {
      notified += 1;
    });
    assert.equal(pinCurrentFallback('np:p', null, 'v1'), true, '从没选过 → 回落值落库');
    assert.deepEqual(stored(table), { 'np:p': 'v1' }, '落库之后存的版本仍有效，新建的版本不会再抢走「当前」');
    assert.equal(preferencesSnapshot()['np:p'], 'v1', '镜像同步');
    assert.equal(notified, 1);
    assert.equal(pinCurrentFallback('np:p', null, 'v2'), false, '这个键已经不是「没存过」→ 不动（两个消费者各跑一次，第二次不重写）');
    assert.deepEqual(stored(table), { 'np:p': 'v1' });
    assert.equal(notified, 1, '没写就不通知');
    unsubscribe();
  });
  await withStorage({ [VERSION_PREFERENCE_KEY]: JSON.stringify({ 'sp:p': 'v1', 'o:q': 'v9' }) }, (table) => {
    assert.equal(pinCurrentFallback('sp:p', 'v1', 'v3'), true, '这个键仍是我看到的那个已失效的版本 → 换成回落值');
    assert.deepEqual(stored(table), { 'sp:p': 'v3', 'o:q': 'v9' }, '只改这一个键');
    assert.equal(preferencesSnapshot()['o:q'], 'v9', '镜像与整表一致（带上别的标签页写进表里的项）');
  });
});

test('the fallback is not pinned when another tab changed this key meanwhile: nothing written, nobody notified', async () => {
  // 569：另一个标签页刚把这个键改成它选的版本，本页的镜像还没收到 storage 事件——回落不能把它盖掉。
  await withStorage({ [VERSION_PREFERENCE_KEY]: JSON.stringify({ 'ct:p': 'v1' }) }, (table) => {
    writePreference('ct:p', 'v1'); // 本页的镜像：ct:p = v1（之后 v1 被删除，本页算出回落值 v3）
    localStorage.setItem(VERSION_PREFERENCE_KEY, JSON.stringify({ 'ct:p': 'theirs' })); // 另一个标签页刚写的
    let notified = 0;
    const unsubscribe = subscribePreferences(() => {
      notified += 1;
    });
    assert.equal(pinCurrentFallback('ct:p', 'v1', 'v3'), false);
    assert.deepEqual(stored(table), { 'ct:p': 'theirs' }, '别的标签页刚选的版本不被回落覆盖');
    assert.equal(preferencesSnapshot()['ct:p'], 'v1', '没写就不动镜像（storage 事件到达时再刷新）');
    assert.equal(notified, 0);
    unsubscribe();
  });
  // 从没选过的那一侧同理：本页看到的是「没存过」，别的标签页刚选了。
  await withStorage({}, (table) => {
    assert.equal(preferencesSnapshot()['ct2:p'], undefined);
    localStorage.setItem(VERSION_PREFERENCE_KEY, JSON.stringify({ 'ct2:p': 'theirs' }));
    assert.equal(pinCurrentFallback('ct2:p', null, 'v3'), false);
    assert.deepEqual(stored(table), { 'ct2:p': 'theirs' });
  });
});

test('without localStorage the fallback is pinned on the in-memory mirror only, checked against that same mirror', () => {
  assert.equal(pinCurrentFallback('ns:p', null, 'v1'), true, 'storage 不可用：只改镜像，本次会话内生效');
  assert.equal(preferencesSnapshot()['ns:p'], 'v1');
  assert.equal(pinCurrentFallback('ns:p', null, 'v2'), false, '镜像里已经不是「没存过」');
  assert.equal(preferencesSnapshot()['ns:p'], 'v1');
});

test('"read the latest, change one key" is a pure function over the raw table: other keys survive, the same key is replaced', () => {
  // 空表 / 损坏原文 → 只有这一个键；表里别的键原样保留；同一个键被新值替换。
  assert.deepEqual(withPreference(null, 'u:p', 'v1'), { 'u:p': 'v1' });
  assert.deepEqual(withPreference('', 'u:p', 'v1'), { 'u:p': 'v1' });
  assert.deepEqual(withPreference('{not json', 'u:p', 'v1'), { 'u:p': 'v1' });
  assert.deepEqual(withPreference(JSON.stringify({ 'u:q': 'v2', 'bad': 7 }), 'u:p', 'v1'), { 'u:q': 'v2', 'u:p': 'v1' });
  assert.deepEqual(withPreference(JSON.stringify({ 'u:p': 'old', 'u:q': 'v2' }), 'u:p', 'new'), { 'u:p': 'new', 'u:q': 'v2' });
  // 不改入参：原文解析出来的对象是新的。
  const raw = JSON.stringify({ 'u:q': 'v2' });
  const next = withPreference(raw, 'u:p', 'v1');
  next['u:q'] = 'mutated';
  assert.deepEqual(withPreference(raw, 'u:p', 'v1'), { 'u:q': 'v2', 'u:p': 'v1' });
});

/* ---------- 回落值什么时候才能落库：所选版本确实失效才算（WHTEST-569 + 592） ---------- */

test('the stored version is none / valid / missing relative to the list', () => {
  const versions = [
    version('v3', 'active', '2026-03-01T00:00:00Z'),
    version('v2', 'archived', '2026-02-01T00:00:00Z'),
    version('v1', 'locked'),
  ];
  assert.equal(storedVersionState(versions, null), 'none');
  assert.equal(storedVersionState(versions, 'v1'), 'valid');
  assert.equal(storedVersionState(versions, 'v2'), 'valid', '已归档的也算：归档不影响选择，在列表里就算有效');
  assert.equal(storedVersionState(versions, 'v5'), 'missing', '列表里找不到：可能是别的标签页刚建并选了它，这里的列表还没拉到');
});

test('a stored version missing from the list is verified by one re-fetch before anything can be pinned', () => {
  const verifier = createMissingVersionVerifier();
  const stale = [version('v2'), version('v1')];
  // 别的标签页刚建了 v5 并选了它：storage 事件到了，本页的列表还没有 v5。第一次看到：要求重拉，不下结论。
  assert.equal(verifier.check('k', 'v5', stale, false), 'refresh');
  // 重拉在途（同一份列表）：等。顶栏切换器与版本页两个消费者同时挂载也是问同一份列表：只要求重拉一次。
  assert.equal(verifier.check('k', 'v5', stale, true), 'wait');
  assert.equal(verifier.check('k', 'v5', stale, false), 'wait');
  // 那次重拉到货，列表里有了 v5：它是有效的当前版本，调用方不再来问。这里接着验「到货后仍找不到」的那一支。
  const landed = [version('v2'), version('v1')];
  assert.equal(verifier.check('k', 'v5', landed, false), 'pin', '晚于看到 v5 之后发出的那次拉取到货，仍然找不到 → 已被删除');
  assert.equal(verifier.check('k', 'v5', landed, false), 'pin', '另一个消费者随后问同一份列表：同一个结论（落库本身核对不过就不重写）');
  // 看到的值换了：从头核对，不沿用上一个值的结论。
  assert.equal(verifier.check('k', 'v6', landed, false), 'refresh');
});

test('a value confirmed deleted stays deleted: another tab selecting it back from a stale list pins right away', () => {
  const verifier = createMissingVersionVerifier();
  const l0 = [version('v2'), version('v1')];
  assert.equal(verifier.check('k', 'v5', l0, false), 'refresh');
  const l1 = [version('v2'), version('v1')];
  assert.equal(verifier.check('k', 'v5', l1, false), 'pin');
  // 另一个标签页的切换器还列着 v5（它的列表落后），用户点了它：本页收到的值又是 v5，列表没换。版本删了不会回来：不再核对。
  assert.equal(verifier.check('k', 'v5', l1, false), 'pin');
  assert.equal(verifier.check('k', 'v5', l1, true), 'pin');
  const l2 = [version('v2'), version('v1')];
  assert.equal(verifier.check('k', 'v5', l2, false), 'pin', '列表换了一份也一样');
});

test('a list fetched before the stored value was seen does not count as the verification', () => {
  const verifier = createMissingVersionVerifier();
  const l0 = [version('v2'), version('v1')];
  assert.equal(verifier.check('k', 'v5', l0, true), 'wait', '看到 v5 时已有请求在途（它早于这次看到）：等它落定');
  const l1 = [version('v2'), version('v1')];
  assert.equal(verifier.check('k', 'v5', l1, false), 'refresh', '那份列表早于看到 v5，不能据此下结论：要求一次新的拉取');
  assert.equal(verifier.check('k', 'v5', l1, true), 'wait');
  const l2 = [version('v2'), version('v1')];
  assert.equal(verifier.check('k', 'v5', l2, false), 'pin');
});

test('when the stored value changes while a verification is in flight, the pending fetch is not trusted for the new value', () => {
  const verifier = createMissingVersionVerifier();
  const m0 = [version('v2'), version('v1')];
  assert.equal(verifier.check('k', 'v5', m0, false), 'refresh');
  // 重拉在途时别的标签页又改了选择：为 v5 要求的那次拉取早于看到 v7。
  assert.equal(verifier.check('k', 'v7', m0, true), 'wait');
  const m1 = [version('v2'), version('v1')];
  assert.equal(verifier.check('k', 'v7', m1, false), 'refresh', '不能拿为 v5 拉的那份列表断定 v7 已被删除');
  assert.equal(verifier.check('k', 'v7', m1, true), 'wait');
  const m2 = [version('v2'), version('v1')];
  assert.equal(verifier.check('k', 'v7', m2, false), 'pin', '为 v7 拉的那次到货，仍然找不到');
});

test('a failed re-fetch leaves the list unchanged: wait for the next successful fetch instead of retrying in a loop', () => {
  const verifier = createMissingVersionVerifier();
  const f0 = [version('v2'), version('v1')];
  assert.equal(verifier.check('k', 'v5', f0, false), 'refresh');
  assert.equal(verifier.check('k', 'v5', f0, false), 'wait');
  assert.equal(verifier.check('k', 'v5', f0, false), 'wait', '不自己重试成环');
  const f1 = [version('v2'), version('v1')];
  assert.equal(verifier.check('k', 'v5', f1, false), 'pin', '页面刷新按钮等触发的成功拉取到货后再判定');
});

test('verifier records are per preference key and are dropped when the account changes', () => {
  const verifier = createMissingVersionVerifier();
  const list = [version('v2')];
  assert.equal(verifier.check('u:p1', 'v9', list, false), 'refresh');
  assert.equal(verifier.check('u:p2', 'v9', list, false), 'refresh', '另一个项目的键各记各的');
  assert.equal(verifier.check('u:p1', 'v9', list, false), 'wait');
  verifier.clear();
  assert.equal(verifier.check('u:p1', 'v9', list, false), 'refresh', '换账号清空后重新核对');
});

test('a tab whose list is behind another tab re-fetches instead of pinning its own fallback', () => {
  // 来回覆盖：A 的列表是 [v2, v1]；B 新建 v3、删除 v2（B 那边所选 v2 已被删除 → 回落 v3 并落库）。
  // A 收到 storage 事件，看到的值是 v3，而 A 的列表里没有 v3。只拿「这个键仍是我看到的值」核对挡不住：
  // A 会落库自己列表里的回落值 v2，B 收到后 v2 已不在又落库 v3，A 再落库 v2……不收敛。
  const tabA = createMissingVersionVerifier();
  const listA = [version('v2'), version('v1')];
  assert.equal(storedVersionState(listA, 'v3'), 'missing');
  assert.equal(tabA.check('t:p', 'v3', listA, false), 'refresh', '不落库自己列表里的回落值 v2：先重拉');
  assert.equal(tabA.check('t:p', 'v3', listA, true), 'wait');
  const landed = [version('v3', 'active', '2026-03-01T00:00:00Z'), version('v2', 'archived'), version('v1')];
  assert.equal(storedVersionState(landed, 'v3'), 'valid', '到货后 v3 是有效的当前版本：A 追上 B 的选择，一次都不写');
});
