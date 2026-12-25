/**
 * 版本列表共享 store（host/versionStore.ts）的重拉规则：写成功事件去抖后只拉一次、在途请求早于写请求时落定后补拉一次、
 * 消费者挂载只订阅在途的那一次（不要求补拉，切换器与页面同时挂载不多发请求）、
 * 待触发的去抖重拉被摘掉时在途请求欠的那一次补拉不能丢（挂载订阅在途请求 / 使用者瞬时归零两种交错）、
 * 快照区分「空且成功过」与「从没成功过」（失败态下切换器据此保留新建入口）、
 * 首次加载失败置失败态、没有行时重拉失败同样按失败态（不算 stale）、有行时后台刷新失败给出 stale 信号且保留旧行、
 * 只读出网 POST 的路径不触发重拉。
 * 定时器与取数都注入：这里不依赖真实时间与网络。
 */
import assert from 'node:assert/strict';
import test from 'node:test';
import {
  REFETCH_DEBOUNCE_MS,
  affectsVersionList,
  createVersionStore,
} from '../src/host/versionStore.ts';

interface Deferred {
  projectId: string;
  resolve(value: { items: unknown[] }): void;
  reject(error: unknown): void;
}

/** 可控的取数：每次调用记一笔，由测试决定何时落定。 */
function controlledFetch() {
  const calls: Deferred[] = [];
  const fetchVersions = (projectId: string) =>
    new Promise<{ items: unknown[] }>((resolve, reject) => {
      calls.push({ projectId, resolve, reject });
    });
  return { fetchVersions, calls };
}

/** 让 promise 链（then / finally / catch）落定。 */
const flush = () => new Promise<void>((resolve) => setImmediate(resolve));

/** 可控的定时器：只在 advance 时触发，顺序按到期时间。 */
function fakeTimers() {
  let now = 0;
  let seq = 0;
  const pending = new Map<number, { at: number; run: () => void }>();
  return {
    timers: {
      setTimeout(run: () => void, ms: number) {
        seq += 1;
        pending.set(seq, { at: now + ms, run });
        return seq;
      },
      clearTimeout(handle: unknown) {
        pending.delete(handle as number);
      },
    },
    pendingCount: () => pending.size,
    async advance(ms: number) {
      const target = now + ms;
      for (;;) {
        const due = [...pending.entries()].filter(([, item]) => item.at <= target).sort((a, b) => a[1].at - b[1].at)[0];
        if (!due) break;
        pending.delete(due[0]);
        now = due[1].at;
        due[1].run();
        await flush();
      }
      now = target;
    },
  };
}

const version = (id: string, status = 'active') => ({
  id,
  name: id,
  note: '',
  status,
  anchors: [],
  createdBy: '',
  createdByName: '',
  createdAt: '',
  updatedAt: '',
  lockedAt: null,
  lockedByName: '',
  releasedAt: null,
  archivedAt: null,
});

const httpError = (status: number, code: string) => ({ status, code, message: `${code} (${status})` });

function setup() {
  const fetch = controlledFetch();
  const clock = fakeTimers();
  const store = createVersionStore({ fetchVersions: fetch.fetchVersions, timers: clock.timers });
  return { store, fetch, clock };
}

const WRITE = `/api/v1/projects/p1/versions`;

test('write under the project refetches once after the debounce; bursts collapse into one fetch', async () => {
  const { store, fetch, clock } = setup();
  const release = store.acquire('p1');
  const first = store.load('p1');
  fetch.calls[0].resolve({ items: [version('v1')] });
  await first;
  await flush();
  assert.equal(fetch.calls.length, 1);

  store.handleWriteSucceeded(`${WRITE}`);
  assert.equal(fetch.calls.length, 1, '写成功后不立刻拉');
  assert.equal(clock.pendingCount(), 1);
  await clock.advance(REFETCH_DEBOUNCE_MS - 1);
  assert.equal(fetch.calls.length, 1, '去抖窗口内不拉');
  await clock.advance(1);
  assert.equal(fetch.calls.length, 2, '窗口到了只拉一次');
  assert.equal(clock.pendingCount(), 0);
  fetch.calls[1].resolve({ items: [version('v1')] });
  await flush();

  // 窗口内的第二次写只是把去抖重置：仍然只拉一次。
  store.handleWriteSucceeded(`${WRITE}/v2/lock`);
  await clock.advance(100);
  store.handleWriteSucceeded(`${WRITE}/v2`);
  await clock.advance(REFETCH_DEBOUNCE_MS);
  assert.equal(fetch.calls.length, 3, '两次写只补一次拉取');
  release();
});

test('paths that cannot change the version list never trigger a refetch', async () => {
  const { store, fetch, clock } = setup();
  const release = store.acquire('p1');
  for (const path of [
    `/api/v1/projects/p1/versions/v1/anchors`,
    `/api/v1/projects/p1/repos/refs`,
    `/api/v1/projects/p1/select`,
    `/api/v1/projects/other/versions`,
    `/api/v1/projects/p10/versions`,
    `/api/v1/system/config`,
  ]) {
    assert.equal(affectsVersionList(path, 'p1'), false, path);
    store.handleWriteSucceeded(path);
  }
  assert.equal(clock.pendingCount(), 0);
  await clock.advance(REFETCH_DEBOUNCE_MS * 2);
  assert.equal(fetch.calls.length, 0, '只读出网 POST / 门控同步 / 别的项目的写都不拉');
  for (const path of [`${WRITE}`, `${WRITE}/v1`, `/api/v1/projects/p1/repos`, `/api/v1/projects/p1/repos/r1/unlink`]) {
    assert.equal(affectsVersionList(path, 'p1'), true, path);
  }
  release();
});

test('no subscriber, no refetch: writes only schedule reloads for projects with a consumer', async () => {
  const { store, fetch, clock } = setup();
  store.handleWriteSucceeded(`${WRITE}`);
  await clock.advance(REFETCH_DEBOUNCE_MS * 2);
  assert.equal(fetch.calls.length, 0);

  // 最后一个消费者离开时，还没触发的去抖重拉取消。
  const release = store.acquire('p1');
  store.handleWriteSucceeded(`${WRITE}`);
  assert.equal(clock.pendingCount(), 1);
  release();
  assert.equal(clock.pendingCount(), 0, '归零时取消待触发的重拉');
  await clock.advance(REFETCH_DEBOUNCE_MS * 2);
  assert.equal(fetch.calls.length, 0);
});

test('a consumer refresh cancels the pending debounced reload: one write, one fetch', async () => {
  const { store, fetch, clock } = setup();
  const release = store.acquire('p1');
  // apiRequest 先派发写成功事件，调用方的 await 才落定并调用 refresh()。
  store.handleWriteSucceeded(`${WRITE}`);
  void store.load('p1', true);
  assert.equal(fetch.calls.length, 1, 'refresh 立刻拉');
  assert.equal(clock.pendingCount(), 0, '去抖重拉被取消');
  await clock.advance(REFETCH_DEBOUNCE_MS * 2);
  assert.equal(fetch.calls.length, 1, '不再补拉第二次');
  release();
});

test('an in-flight request older than the write is followed by exactly one more fetch', async () => {
  const { store, fetch } = setup();
  const release = store.acquire('p1');
  const first = store.load('p1');
  assert.equal(fetch.calls.length, 1);
  // 在途期间有人主动刷新（带 again）：不另起请求，只记一个「再拉一次」。
  const second = store.load('p1', true);
  assert.equal(second, first, '共享在途请求');
  assert.equal(fetch.calls.length, 1);
  store.load('p1', true);
  assert.equal(fetch.calls.length, 1, '多次刷新仍只记一次');

  fetch.calls[0].resolve({ items: [] });
  await first;
  await flush();
  assert.equal(fetch.calls.length, 2, '落定后恰好补拉一次');
  fetch.calls[1].resolve({ items: [version('v1')] });
  await flush();
  assert.equal(fetch.calls.length, 2, '没有第三次');
  assert.deepEqual(store.getSnapshot('p1').versions.map((item) => item.id), ['v1']);
  release();
});

test('a consumer mounting during an in-flight request only subscribes to it: no extra fetch', async () => {
  const { store, fetch } = setup();
  const release = store.acquire('p1');
  const first = store.load('p1');
  // 顶栏切换器与版本页同时挂载：第二个消费者挂载时请求已在途，它只订阅这一次（不带 again），不要求落定后补拉。
  const second = store.load('p1');
  assert.equal(second, first, '共享在途请求');
  assert.equal(fetch.calls.length, 1);
  fetch.calls[0].resolve({ items: [version('v1')] });
  await first;
  await flush();
  assert.equal(fetch.calls.length, 1, '挂载不是刷新：落定后不补拉');
  assert.deepEqual(store.getSnapshot('p1').versions.map((item) => item.id), ['v1']);

  // 挂载之后再来一次主动刷新：照常一次拉取。
  const refresh = store.load('p1', true);
  assert.equal(fetch.calls.length, 2);
  fetch.calls[1].resolve({ items: [version('v1'), version('v2')] });
  await refresh;
  await flush();
  assert.equal(fetch.calls.length, 2);
  release();
});

test('a refresh that arrives during a mount-started request still gets its own fetch after it settles', async () => {
  const { store, fetch } = setup();
  const release = store.acquire('p1');
  // 页面挂载发出请求（不带 again）；在途期间用户点了刷新或写成功事件触发了重拉（带 again）。
  const first = store.load('p1');
  store.load('p1');
  store.load('p1', true);
  assert.equal(fetch.calls.length, 1, '在途期间不另起请求');
  fetch.calls[0].resolve({ items: [] });
  await first;
  await flush();
  assert.equal(fetch.calls.length, 2, '带 again 的那一次要求落定后补拉，恰好一次');
  fetch.calls[1].resolve({ items: [version('v1')] });
  await flush();
  assert.equal(fetch.calls.length, 2);
  release();
});

test('mounting during an in-flight request does not drop the reload a write just scheduled', async () => {
  const { store, fetch, clock } = setup();
  // 交错：版本页点「同步」（慢）期间点开顶栏切换器 → refresh() 发出 R1（早于同步落库）；同步成功 → 写成功事件 → 去抖重拉排上；
  // 不到 300ms 用户点侧栏「版本控制」→ 版本页挂载（load 不带 again）。
  const releaseSwitcher = store.acquire('p1');
  const r1 = store.load('p1', true);
  assert.equal(fetch.calls.length, 1);
  store.handleWriteSucceeded('/api/v1/projects/p1/versions/v1/sync');
  assert.equal(clock.pendingCount(), 1, '写成功后排上一次去抖重拉');
  const releasePage = store.acquire('p1');
  const mounted = store.load('p1');
  assert.equal(mounted, r1, '挂载只订阅在途的那一次');
  assert.equal(fetch.calls.length, 1, '挂载不另起请求（切换器与页面同时挂载只发一次）');
  assert.equal(clock.pendingCount(), 0, '去抖重拉被挂载摘掉');
  await clock.advance(REFETCH_DEBOUNCE_MS * 2);
  assert.equal(fetch.calls.length, 1, '没有新的取数');
  // R1 以同步之前的锚点落定：它早于那次写，落定后必须补拉一次——被摘掉的那次去抖重拉代表的正是这次补拉。
  fetch.calls[0].resolve({ items: [] });
  await r1;
  await flush();
  assert.equal(fetch.calls.length, 2, '在途请求落定后补拉一次（不能停在同步之前的锚点）');
  assert.equal(clock.pendingCount(), 0);
  fetch.calls[1].resolve({ items: [version('v1')] });
  await flush();
  assert.equal(fetch.calls.length, 2, '只补一次');
  assert.deepEqual(store.getSnapshot('p1').versions.map((item) => item.id), ['v1']);
  releasePage();
  releaseSwitcher();
});

test('consumers dropping to zero and coming back during an in-flight request do not lose the reload a write scheduled', async () => {
  const { store, fetch, clock } = setup();
  // 交错：四个消费者挂着，R1 在途（切换器点开时的刷新）；同步成功 → 去抖重拉排上；项目状态由就绪变归档 →
  // 四个消费者的 effect 先全部释放（使用者归零，待触发的去抖被取消）再全部重跑（只订阅在途的 R1）。
  const releases = [store.acquire('p1'), store.acquire('p1'), store.acquire('p1'), store.acquire('p1')];
  const r1 = store.load('p1', true);
  store.handleWriteSucceeded('/api/v1/projects/p1/versions/v1/sync');
  assert.equal(clock.pendingCount(), 1);
  for (const release of releases) release();
  assert.equal(clock.pendingCount(), 0, '归零时取消待触发的去抖重拉（既有规则）');
  const again = [store.acquire('p1'), store.acquire('p1'), store.acquire('p1'), store.acquire('p1')];
  for (let i = 0; i < 4; i += 1) assert.equal(store.load('p1'), r1);
  assert.equal(fetch.calls.length, 1, '重新挂载不另起请求');
  await clock.advance(REFETCH_DEBOUNCE_MS * 2);
  assert.equal(fetch.calls.length, 1);
  fetch.calls[0].resolve({ items: [] });
  await r1;
  await flush();
  assert.equal(fetch.calls.length, 2, '归零取消的那次重拉代表一次在途请求之后落库的写：R1 落定后补一次');
  fetch.calls[1].resolve({ items: [version('v1')] });
  await flush();
  assert.equal(fetch.calls.length, 2, '只补一次');
  assert.deepEqual(store.getSnapshot('p1').versions.map((item) => item.id), ['v1']);
  for (const release of again) release();
});

test('first load failure is the failed state with the reason; a later success clears it', async () => {
  const { store, fetch } = setup();
  const release = store.acquire('p1');
  const snapshot = store.getSnapshot('p1');
  assert.equal(snapshot.loading, true, '还没有结果时按加载中给');
  assert.equal(snapshot.failed, false);

  const first = store.load('p1');
  assert.equal(store.getSnapshot('p1').loading, true);
  const error = httpError(503, 'project_config_unavailable');
  fetch.calls[0].reject(error);
  await first;
  await flush();
  const failed = store.getSnapshot('p1');
  assert.equal(failed.loading, false);
  assert.equal(failed.failed, true);
  assert.equal(failed.versions.length, 0);
  assert.equal(failed.failure, error, '带原因对象');
  assert.equal(failed.stale, false, '没有数据时不算 stale');

  const retry = store.load('p1', true);
  assert.equal(store.getSnapshot('p1').failed, true, '重试在途时仍显示失败态，不闪成空列表');
  assert.equal(store.getSnapshot('p1').refreshing, true, '重试在途给进行态（刷新按钮用）');
  fetch.calls[1].resolve({ items: [version('v1')] });
  await retry;
  await flush();
  const ok = store.getSnapshot('p1');
  assert.equal(ok.failed, false);
  assert.equal(ok.failure, null);
  assert.equal(ok.refreshing, false);
  assert.equal(ok.versions.length, 1);
  release();
});

test('background refresh failure with data on hand signals stale and keeps the old rows', async () => {
  const { store, fetch, clock } = setup();
  const release = store.acquire('p1');
  const first = store.load('p1');
  fetch.calls[0].resolve({ items: [version('v1'), version('v2')] });
  await first;
  await flush();
  let snapshot = store.getSnapshot('p1');
  assert.equal(snapshot.stale, false);
  assert.equal(snapshot.refreshing, false);

  // 写成功 → 去抖重拉；这次重拉失败：旧行保留、不进失败态，但要给出 stale。
  store.handleWriteSucceeded(`${WRITE}`);
  await clock.advance(REFETCH_DEBOUNCE_MS);
  assert.equal(fetch.calls.length, 2);
  assert.equal(store.getSnapshot('p1').refreshing, true, '有数据时的后台重拉在进行中');
  fetch.calls[1].reject(httpError(503, 'project_config_unavailable'));
  await flush();
  snapshot = store.getSnapshot('p1');
  assert.equal(snapshot.stale, true, '不再静默忽略后台刷新失败');
  assert.equal(snapshot.failed, false, '手里有数据，不进失败态');
  assert.equal(snapshot.loading, false);
  assert.deepEqual(snapshot.versions.map((item) => item.id), ['v1', 'v2'], '旧行保留');
  assert.equal((snapshot.failure as { code: string }).code, 'project_config_unavailable', '带原因');
  assert.equal(snapshot.refreshing, false);

  // 手动重试成功：提示消失、换成新数据。
  const retry = store.load('p1', true);
  assert.equal(store.getSnapshot('p1').stale, true, '重试在途时提示还在');
  fetch.calls[2].resolve({ items: [version('v1'), version('v2'), version('v3')] });
  await retry;
  await flush();
  snapshot = store.getSnapshot('p1');
  assert.equal(snapshot.stale, false);
  assert.equal(snapshot.failure, null);
  assert.deepEqual(snapshot.versions.map((item) => item.id), ['v1', 'v2', 'v3']);
  release();
});

test('a failed refetch on an empty list is the failed state, never stale: no rows means nothing to show', async () => {
  const { store, fetch, clock } = setup();
  const release = store.acquire('p1');
  const first = store.load('p1');
  fetch.calls[0].resolve({ items: [] });
  await first;
  await flush();
  let snapshot = store.getSnapshot('p1');
  assert.equal(snapshot.failed, false, '空列表是一次成功的结果');
  assert.equal(snapshot.stale, false);

  // 建完第一个版本后的重拉撞 503：手里没有可显示的行 → 按失败态处理（页面给错误态 + 重试），不算 stale——
  // 否则页面同时出现「可能不是最新」与空态，把没加载到说成还没有。
  store.handleWriteSucceeded(`${WRITE}`);
  await clock.advance(REFETCH_DEBOUNCE_MS);
  assert.equal(fetch.calls.length, 2);
  assert.equal(store.getSnapshot('p1').refreshing, true, '重拉在进行中');
  const error = httpError(503, 'project_config_unavailable');
  fetch.calls[1].reject(error);
  await flush();
  snapshot = store.getSnapshot('p1');
  assert.equal(snapshot.stale, false, '没有行就不算 stale');
  assert.equal(snapshot.failed, true, '按失败态处理');
  assert.equal(snapshot.failure, error, '带原因对象');
  assert.equal(snapshot.loading, false);
  assert.equal(snapshot.versions.length, 0);
  assert.equal(snapshot.refreshing, false);

  // 重试在途仍是失败态；成功后换成新数据。
  const retry = store.load('p1', true);
  assert.equal(store.getSnapshot('p1').failed, true, '重试在途时仍是失败态');
  fetch.calls[2].resolve({ items: [version('v1')] });
  await retry;
  await flush();
  snapshot = store.getSnapshot('p1');
  assert.equal(snapshot.failed, false);
  assert.equal(snapshot.failure, null);
  assert.equal(snapshot.stale, false);
  assert.deepEqual(snapshot.versions.map((item) => item.id), ['v1']);
  release();
});

test('the snapshot tells "empty, succeeded before" from "never succeeded": lastSuccessEmpty survives a failed refetch', async () => {
  const { store, fetch } = setup();
  const release = store.acquire('p1');
  assert.equal(store.getSnapshot('p1').lastSuccessEmpty, false, '还没有结果：为假');

  // 零版本项目：进入时列表成功为空。
  const first = store.load('p1');
  fetch.calls[0].resolve({ items: [] });
  await first;
  await flush();
  assert.equal(store.getSnapshot('p1').lastSuccessEmpty, true, '空列表是一次成功的结果');

  // 点开下拉的重拉撞 503：失败态，但「上一次成功是空的」保留——切换器据此仍给「新建版本」入口。
  const retry = store.load('p1', true);
  fetch.calls[1].reject(httpError(503, 'project_config_unavailable'));
  await retry;
  await flush();
  let snapshot = store.getSnapshot('p1');
  assert.equal(snapshot.failed, true);
  assert.equal(snapshot.lastSuccessEmpty, true, '失败态下仍记得上一次成功是空的');

  // 从没成功过就失败：不知道有没有版本，为假。
  const never = store.load('p2');
  fetch.calls[2].reject(httpError(503, 'project_config_unavailable'));
  await never;
  await flush();
  snapshot = store.getSnapshot('p2');
  assert.equal(snapshot.failed, true);
  assert.equal(snapshot.lastSuccessEmpty, false, '从没成功过：失败态下为假');

  // 重试成功、有了行：为假。
  const ok = store.load('p1', true);
  fetch.calls[3].resolve({ items: [version('v1')] });
  await ok;
  await flush();
  assert.equal(store.getSnapshot('p1').lastSuccessEmpty, false);
  release();
});

test('subscribers are notified when a reload starts and when it settles', async () => {
  const { store, fetch } = setup();
  const release = store.acquire('p1');
  let notified = 0;
  const unsubscribe = store.subscribe(() => {
    notified += 1;
  });
  const first = store.load('p1');
  assert.equal(notified, 1, '请求发出时通知一次');
  fetch.calls[0].resolve({ items: [version('v1')] });
  await first;
  await flush();
  assert.equal(notified, 2, '落定时通知一次');
  const second = store.load('p1');
  assert.equal(store.getSnapshot('p1').refreshing, true);
  fetch.calls[1].resolve({ items: [version('v1')] });
  await second;
  await flush();
  assert.equal(store.getSnapshot('p1').refreshing, false);
  unsubscribe();
  release();
});

test('clear drops the cache and pending reloads; a result settling afterwards is discarded', async () => {
  const { store, fetch, clock } = setup();
  const release = store.acquire('p1');
  const first = store.load('p1');
  fetch.calls[0].resolve({ items: [version('v1')] });
  await first;
  await flush();

  let notified = 0;
  store.subscribe(() => {
    notified += 1;
  });
  // 一次重拉在途（load 自己会取消待触发的去抖，所以它排在写成功事件之前）；随后一次写成功的去抖重拉真的在等触发。
  const inflight = store.load('p1');
  assert.equal(fetch.calls.length, 2);
  const beforeClear = notified; // load 在发出请求时通知了一次
  store.handleWriteSucceeded(`${WRITE}`);
  assert.equal(clock.pendingCount(), 1, '去抖重拉已排上、还没触发');

  store.clear();
  assert.equal(clock.pendingCount(), 0, '待触发的重拉取消');
  assert.equal(store.getSnapshot('p1').loading, true, '缓存已清：按没有结果给');
  await clock.advance(REFETCH_DEBOUNCE_MS * 2);
  assert.equal(fetch.calls.length, 2, '推进定时器后没有新的取数');

  fetch.calls[1].resolve({ items: [version('old-account')] });
  await inflight;
  await flush();
  assert.equal(notified, beforeClear, '清空后落定的旧账号结果不通知');
  assert.equal(store.getSnapshot('p1').loading, true, '也不落回缓存');
  release();
  // 消费者重新挂载：重新拉。
  const again = store.acquire('p1');
  void store.load('p1');
  assert.equal(fetch.calls.length, 3);
  again();
});

test('getSnapshot is a pure read: it never creates an entry', () => {
  const { store, fetch, clock } = setup();
  assert.equal(store.getSnapshot('never').loading, true);
  store.handleWriteSucceeded(`/api/v1/projects/never/versions`);
  assert.equal(clock.pendingCount(), 0, '没见过的项目不会被排重拉');
  assert.equal(fetch.calls.length, 0);
});
