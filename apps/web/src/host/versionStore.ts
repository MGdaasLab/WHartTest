/**
 * 项目层版本列表的共享 store（设计稿 §8.1）：按项目做内存缓存，单个项目同一时刻只有一个请求在途，
 * 写请求成功后去抖重拉。
 *
 * 零运行时依赖的叶子模块：取数与定时器由调用方注入——host/versionContext.ts 接上 projectConfigApi、
 * 写成功事件与 React；apps/web/tests 用 node:test 直接驱动这里的规定。
 *
 * - load：调用方主动刷新时取消写成功事件留下的去抖重拉（一次写只重拉一次）；在途请求期间又要刷新，只记一个
 *   「再拉一次」，等在途的落定后补一次——在途的请求可能早于刚完成的写请求发出，结果不含那次写。`again` 只在
 *   主动刷新与写成功后的重拉时为真：消费者挂载时不带它，只是订阅在途的那一次（顶栏切换器与版本页同时挂载不多发请求）。
 * - 待触发的去抖重拉被摘掉时（挂载订阅在途请求、最后一个消费者离开），若还有请求在途，就记下「再拉一次」：
 *   那次重拉代表一次在途请求发出之后才落库的写，摘掉定时器不能把这次补拉一起丢掉。
 * - handleWriteSucceeded：落在某个有订阅者的项目下、且会改变版本列表的写，去抖后重拉一次。
 * - clear：登录账号变化时清空（缓存里是上一个用户看到的项目版本）；清空之后才落定的在途结果不通知、不补拉。
 */
import type { Version } from '../pages/project/shared/types';

/** 写请求成功后重拉版本列表的去抖（与通知中心同一节奏）。 */
export const REFETCH_DEBOUNCE_MS = 300;

export interface VersionsSnapshot {
  versions: Version[];
  /** 首次加载（尚无任何结果）且请求在途；已有数据时的后台刷新不置位。 */
  loading: boolean;
  /** 最近一次已结束的拉取失败，且手里没有可显示的行（从没成功过，或上次成功的结果是空的）。 */
  failed: boolean;
  /** 最近一次失败的原因（failed 或 stale 为真时有值；configErrorMessage 翻译）；没有则为 null。 */
  failure: unknown;
  /** 首次加载之后有请求在途（手动刷新、写成功后的重拉）：已有数据的表格不卸载，只让刷新按钮给进行态。 */
  refreshing: boolean;
  /** 手里有可显示的行，但最近一次重拉失败：显示的可能不是最新的。不进失败态、不动旧行，由页面给一条不打断使用的提示。 */
  stale: boolean;
  /** 上一次成功的结果是空的（现在没有可显示的行也不是因为失败）：失败态下切换器据此保留「新建版本」入口；有行、从没成功过或还没结果时为假。 */
  lastSuccessEmpty: boolean;
}

interface Entry {
  /** 最近一次成功的结果（含归档）；null = 尚未成功过。 */
  data: Version[] | null;
  /** 首次拉取是否已结束。 */
  settled: boolean;
  /** 最近一次已结束的拉取是否失败。 */
  lastFailed: boolean;
  failure: unknown;
  inflight: Promise<void> | null;
  /** 在途请求欠的一次补拉：在途期间来了主动刷新（带 `again` 的 load），或写成功后的去抖重拉在请求在途时被摘掉——等它落定后再拉一次（在途的那个可能早于刚完成的写请求，结果不含它）。 */
  again: boolean;
  /** 挂着的消费者数量：归零时取消还没触发的去抖重拉（请求在途时换成 again），写成功事件不再为它排重拉。 */
  users: number;
  /** 写成功后待触发的去抖重拉；消费者自己刷新（load 起一次新请求）时取消它，一次写只重拉一次。 */
  timer: unknown;
  snapshot: VersionsSnapshot;
}

export interface VersionStoreTimers {
  setTimeout(callback: () => void, ms: number): unknown;
  clearTimeout(handle: unknown): void;
}

const defaultTimers: VersionStoreTimers = {
  setTimeout: (callback, ms) => setTimeout(callback, ms),
  clearTimeout: (handle) => clearTimeout(handle as number),
};

export interface VersionStoreOptions {
  /** 取某项目的版本列表（实现走 projectConfigApi.listVersions）；`items` 不是数组时按空列表处理。 */
  fetchVersions(projectId: string): Promise<{ items?: Version[] }>;
  /** 测试注入可控时钟；缺省用全局定时器。 */
  timers?: VersionStoreTimers;
  /** 写成功后的去抖毫秒；缺省 REFETCH_DEBOUNCE_MS。 */
  debounceMs?: number;
}

export interface VersionStore {
  /**
   * 拉取（或安排一次拉取）某项目的版本列表；同一项目同一时刻只有一个请求在途。
   * `again`（主动刷新 / 写成功后的重拉传 true）：这次调用必须有一次在它之后发出的拉取——在途请求落定后补拉一次；
   * 缺省（消费者挂载）只订阅在途的那一次，不要求补拉。
   */
  load(projectId: string, again?: boolean): Promise<void>;
  subscribe(listener: () => void): () => void;
  /** 纯读：没见过的项目按「加载中」给，不建条目（useSyncExternalStore 的 getSnapshot 不能有副作用）。 */
  getSnapshot(projectId: string): VersionsSnapshot;
  /** 记一个挂着的消费者：第一个到来时起，该项目下的写成功事件会为它排重拉；返回的函数减回去，归零时取消待触发的重拉（请求在途时换成一次补拉）。 */
  acquire(projectId: string): () => void;
  /** 写请求成功（path = 请求路径）：为每个有订阅者、且路径会改变其版本列表的项目去抖重拉一次。 */
  handleWriteSucceeded(path: string): void;
  /** 清空全部缓存与待触发的重拉（登录账号变化）。 */
  clear(): void;
}

const NO_VERSIONS: Version[] = [];
/** 还没有结果时的快照：首次渲染即按加载中处理，不先闪一帧「还没有版本」。 */
export const LOADING_VERSIONS_SNAPSHOT: VersionsSnapshot = {
  versions: NO_VERSIONS,
  loading: true,
  failed: false,
  failure: null,
  refreshing: false,
  stale: false,
  lastSuccessEmpty: false,
};
/** 没有当前项目（平台层 / 项目信息未就绪）时的快照。 */
export const IDLE_VERSIONS_SNAPSHOT: VersionsSnapshot = {
  versions: NO_VERSIONS,
  loading: false,
  failed: false,
  failure: null,
  refreshing: false,
  stale: false,
  lastSuccessEmpty: false,
};

/**
 * 写请求路径是否会让当前项目的版本列表变化：落在该项目下，且不是三个与版本无关的 POST——
 * 只读的实时解析（/anchors、/repos/refs 结尾）不落库，进入项目层时门控的视图同步（/select 结尾）每次都发生。
 * 版本同步与解除关联会推进 / 移除进行中版本的锚点，所以不限于 /versions 路径。
 */
export function affectsVersionList(path: string, projectId: string): boolean {
  if (!path.startsWith(`/api/v1/projects/${projectId}/`)) return false;
  return !path.endsWith('/anchors') && !path.endsWith('/repos/refs') && !path.endsWith('/select');
}

/**
 * 由 entry 的当前状态推出对外快照。手里有可显示的行时，后台刷新的成败都不再改变 loading / failed：
 * 失败只置 stale（手里的是上一次成功的数据，可能已过时），成功清掉它。
 * 没有可显示的行（从没成功过，或上次成功的结果是空的）时，最近一次拉取失败按失败态处理、不算 stale——
 * 否则页面同时出现「可能不是最新」与空态，把没加载到说成还没有。
 * lastSuccessEmpty 只在没有行时有意义：上一次成功的结果是空的（data 是 []）为真，从没成功过（data 为 null）为假。
 */
function snapshotOf(entry: Entry): VersionsSnapshot {
  if (entry.data?.length) {
    return {
      versions: entry.data,
      loading: false,
      failed: false,
      failure: entry.lastFailed ? entry.failure : null,
      refreshing: entry.inflight !== null,
      stale: entry.lastFailed,
      lastSuccessEmpty: false,
    };
  }
  if (!entry.settled) return LOADING_VERSIONS_SNAPSHOT;
  const lastSuccessEmpty = entry.data !== null;
  if (entry.lastFailed) {
    // 没有可显示的行且最近一次拉取失败：失败态。重试在途时 failed 不变（不闪成空列表），只有 refreshing 说明有一次拉取在进行。
    return {
      versions: NO_VERSIONS,
      loading: false,
      failed: true,
      failure: entry.failure,
      refreshing: entry.inflight !== null,
      stale: false,
      lastSuccessEmpty,
    };
  }
  // 没有行、最近一次拉取成功、后台重拉在进行中：空态照常，只让刷新按钮给进行态。
  return entry.inflight !== null
    ? { ...IDLE_VERSIONS_SNAPSHOT, refreshing: true, lastSuccessEmpty }
    : { ...IDLE_VERSIONS_SNAPSHOT, lastSuccessEmpty };
}

export function createVersionStore(options: VersionStoreOptions): VersionStore {
  const timers = options.timers ?? defaultTimers;
  const debounceMs = options.debounceMs ?? REFETCH_DEBOUNCE_MS;
  const entries = new Map<string, Entry>();
  const listeners = new Set<() => void>();

  function ensure(projectId: string): Entry {
    let entry = entries.get(projectId);
    if (!entry) {
      entry = {
        data: null,
        settled: false,
        lastFailed: false,
        failure: null,
        inflight: null,
        again: false,
        users: 0,
        timer: undefined,
        snapshot: LOADING_VERSIONS_SNAPSHOT,
      };
      entries.set(projectId, entry);
    }
    return entry;
  }

  function publish(entry: Entry): void {
    entry.snapshot = snapshotOf(entry);
    for (const listener of listeners) listener();
  }

  /**
   * 摘掉还没触发的去抖重拉。它排在一次写成功之后，而在途的请求可能早于那次写发出：有请求在途时，被摘掉的那次重拉
   * 代表一次「落定后还要再拉」，记到 again 上——挂载订阅在途请求、使用者瞬时归零再回来，都不会把写后的那次补拉弄丢。
   * 没有在途请求时没什么可补（下一次 load 本身就晚于那次写）。
   */
  function cancelPendingReload(entry: Entry): void {
    if (entry.timer === undefined) return;
    timers.clearTimeout(entry.timer);
    entry.timer = undefined;
    if (entry.inflight) entry.again = true;
  }

  function scheduleReload(projectId: string, entry: Entry): void {
    cancelPendingReload(entry);
    entry.timer = timers.setTimeout(() => {
      entry.timer = undefined;
      void load(projectId, true);
    }, debounceMs);
  }

  /**
   * 调用方主动刷新时取消写成功事件留下的去抖重拉（apiRequest 先派发事件、调用方的 await 才落定），一次写只重拉一次。
   * 同一项目同一时刻只有一个请求在途。`again` = 这次调用必须有一次在它之后发出的拉取（主动刷新、写成功后的重拉）：
   * 在途的请求可能早于刚完成的写请求发出、结果不含那次写，所以等它落定后补拉一次。消费者挂载时不带 `again`——
   * 只是订阅已在途的那一次（顶栏切换器与版本页同时挂载，否则会各自要求补拉、平白多发一次请求）；
   * 挂载摘掉的待触发的去抖重拉若撞上在途请求，由 cancelPendingReload 记成 `again`：挂载仍不多发请求，写后的那次补拉也不丢。
   */
  function load(projectId: string, again = false): Promise<void> {
    const entry = ensure(projectId);
    cancelPendingReload(entry);
    if (entry.inflight) {
      if (again) entry.again = true;
      return entry.inflight;
    }
    const request: Promise<void> = options
      .fetchVersions(projectId)
      .then(
        (res) => {
          entry.data = Array.isArray(res?.items) ? res.items : NO_VERSIONS;
          entry.lastFailed = false;
          entry.failure = null;
        },
        (err: unknown) => {
          // 失败保留上一次成功的数据：手里有行只置 stale，没有行（从没成功过或上次是空的）才呈现失败态。
          entry.lastFailed = true;
          entry.failure = err;
        },
      )
      .finally(() => {
        entry.settled = true;
        if (entry.inflight === request) entry.inflight = null;
        // 账号变了之后这个 entry 已被整体丢弃（不在表里）：结果只落在旧对象上，不通知、不补拉、不进新账号的缓存。
        if (entries.get(projectId) !== entry) return;
        publish(entry);
        if (entry.again) {
          entry.again = false;
          void load(projectId);
        }
      });
    entry.inflight = request;
    publish(entry);
    return request;
  }

  return {
    load,
    subscribe(listener) {
      listeners.add(listener);
      return () => {
        listeners.delete(listener);
      };
    },
    getSnapshot(projectId) {
      return entries.get(projectId)?.snapshot ?? LOADING_VERSIONS_SNAPSHOT;
    },
    acquire(projectId) {
      const entry = ensure(projectId);
      entry.users += 1;
      return () => {
        entry.users = Math.max(0, entry.users - 1);
        if (entry.users === 0) cancelPendingReload(entry);
      };
    },
    handleWriteSucceeded(path) {
      for (const [projectId, entry] of entries) {
        if (entry.users > 0 && affectsVersionList(path, projectId)) scheduleReload(projectId, entry);
      }
    },
    clear() {
      for (const entry of entries.values()) cancelPendingReload(entry);
      entries.clear();
    },
  };
}
