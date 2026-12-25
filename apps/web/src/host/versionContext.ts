/**
 * 项目层版本列表的共享状态与「版本范围」偏好（设计稿 §8.1）的 React 接线。
 *
 * 版本列表由单个共享 store 持有，按项目做内存缓存：项目层页面挂载时取一次 GET /versions（顶栏切换器与页面同一份数据），
 * 不各自发请求；该项目下会改变版本列表的写请求成功后（300ms 去抖）重拉。消费者有四个：顶栏版本切换器、版本控制页、
 * 项目概览页与插件 iframe（host/PluginIframe.tsx 经 host.context 把版本上下文推给插件）。
 *
 * 规定都在零运行时依赖的叶子模块里（可被 node:test 直接驱动），这里只做接线：
 * - ./versionStore：缓存、去抖与在途合并；取数走 pages/project/shared/api.ts，写成功事件取 lib/api.ts 的 WRITE_SUCCEEDED_EVENT，
 *   账号变化经 ./accountScope 清空。
 * - ./versionPreference：版本范围（全部版本 / 只看所选版本的增量）按用户 × 项目记在浏览器本地，不写服务端（不该每次切换都进操作日志，
 *   也不该做成全局单例；多设备不同步可接受）。后续任何服务端或 Agent 行为都不得直接采信它，需要版本上下文时必须显式传 versionId。
 *
 * 模块边界：当前项目、门控状态与登录账号 id 只从叶子模块 ./projectLayerContext 取——不 import ./ProjectLayer（它依赖路由表，
 * 路由表登记着页面组件，页面模块又 import 本模块），也不 import ./AuthProvider（它的导入链经 pages/ChatStreamStore 绕回壳层桶文件，
 * 会成环）。
 * 缓存是账号级状态：登录账号变化时经 ./accountScope 清空，上一个账号的在途结果不再落回缓存；偏好按账号 id 分键，天然隔离。
 */
import { useCallback, useEffect, useSyncExternalStore } from 'react';
import { WRITE_SUCCEEDED_EVENT } from '../lib/api';
import { projectConfigApi } from '../pages/project/shared/api';
import type { Version } from '../pages/project/shared/types';
import { onAccountCleared } from './accountScope';
import { useProjectLayer } from './projectLayerContext';
import {
  ALL_VERSIONS,
  createMissingVersionVerifier,
  pinCurrentFallback,
  preferencesSnapshot,
  resolveCurrentVersion,
  resolveVersionScope,
  storedVersionState,
  subscribePreferences,
  versionPreferenceKey,
  writePreference,
  type VersionScope,
} from './versionPreference';
import { createVersionStore, IDLE_VERSIONS_SNAPSHOT, type VersionsSnapshot } from './versionStore';

export { affectsVersionList } from './versionStore';

const store = createVersionStore({
  fetchVersions: (projectId) => projectConfigApi.listVersions(projectId),
});

/** 写成功事件的监听按订阅者计数装卸：第一个订阅者装上，最后一个离开时摘掉——没有消费者时不为任何项目排重拉。 */
let subscribers = 0;
function onWriteSucceeded(event: Event): void {
  const path = String((event as CustomEvent<{ path?: string }>).detail?.path ?? '');
  store.handleWriteSucceeded(path);
}
function acquire(projectId: string): () => void {
  const release = store.acquire(projectId);
  if (subscribers === 0) window.addEventListener(WRITE_SUCCEEDED_EVENT, onWriteSucceeded);
  subscribers += 1;
  return () => {
    release();
    subscribers = Math.max(0, subscribers - 1);
    if (subscribers === 0) window.removeEventListener(WRITE_SUCCEEDED_EVENT, onWriteSucceeded);
  };
}

/**
 * 登录账号变化时清空：缓存里是上一个登录用户看到的项目版本，SPA 内不刷新页面；连同待触发的去抖重拉一起摘掉。
 * 仍挂着的消费者随后由壳层按账号 id 重挂，重新订阅、重新拉取。
 */
onAccountCleared(() => store.clear());

/** 「列表里找不到所选版本」时的核对记录：顶栏切换器与版本页共用（规则见 createMissingVersionVerifier）。 */
const missing = createMissingVersionVerifier();
onAccountCleared(() => missing.clear());

/**
 * 当前项目的版本列表（全部状态，含归档）。
 * 平台层、或项目信息尚未就绪 / 不存在 / 加载失败时不发请求；已归档项目读接口照常可用，照常拉。
 * refresh() 是主动刷新：带 `again`——在途请求早于这次刷新发出时，落定后补拉一次；挂载只订阅在途的那一次。
 * lastSuccessEmpty：上一次成功的结果是空的（失败态下也为真）——顶栏切换器据此在重拉失败时仍给「新建版本」入口。
 */
export function useProjectVersions(): VersionsSnapshot & { refresh(): void } {
  const { projectId, status } = useProjectLayer();
  const snapshot = useSyncExternalStore(
    store.subscribe,
    () => (projectId ? store.getSnapshot(projectId) : IDLE_VERSIONS_SNAPSHOT),
    () => IDLE_VERSIONS_SNAPSHOT,
  );
  const refresh = useCallback(() => {
    if (projectId) void store.load(projectId, true);
  }, [projectId]);

  // 每个消费者挂载时取一次（在途请求共享）；项目就绪或已归档才拉——归档项目读接口照常可用。
  // 切换器与版本页同时挂载：后来者只订阅在途的那一次，不各自要求补拉。
  useEffect(() => {
    if (!projectId || (status !== 'ready' && status !== 'archived')) return undefined;
    const release = acquire(projectId);
    void store.load(projectId);
    return release;
  }, [projectId, status]);

  return {
    versions: snapshot.versions,
    loading: snapshot.loading,
    failed: snapshot.failed,
    failure: snapshot.failure,
    refreshing: snapshot.refreshing,
    stale: snapshot.stale,
    lastSuccessEmpty: snapshot.lastSuccessEmpty,
    refresh,
  };
}

/**
 * 我正在看的版本范围与生效版本（解析规则见 resolveVersionScope / resolveCurrentVersion）。显式写偏好的只有 setCurrent 一处
 * （有 Python 测试锁着次数）：用户显式切换（选某个版本——已归档的也算，归档不影响选择，或选「全部版本」）。
 * 落库的只有一种情况：所选版本确实失效（重拉核对后确认已被删除）→ 范围回到「全部版本」，
 * 经 pinCurrentFallback 条件写入——这个键仍是本页看到的那个失效值才写，别的标签页刚改过就不动（WHTEST-569）。
 * 没存过与显式的「全部版本」已经是全部版本范围：默认值不需要固定，也不写——新建的版本不会改变任何人的显式选择。
 * 列表里找不到的先经 missing 核对（列表可能落后于别的标签页），到货后仍找不到才落库。
 * 列表没加载出来之前不动已存的偏好，也不报当前版本；范围按默认的「全部版本」报。
 * 账号 id 与项目 id 都取自项目层上下文：换账号时整层重挂、键随之改变，上一个账号的偏好既读不到也不会被改写。
 */
export function useCurrentVersion(): {
  /** 我正在看的版本范围：'version' = 只看 selectedId 那一个版本的增量；'all' = 全部版本（跟随最新）。 */
  scope: VersionScope;
  /** 生效版本的 id：范围是 'version' 时就是所选版本；是 'all' 时是创建时间最新的非归档版本（新建的数据落进它）。没有可用版本 → null。 */
  versionId: string | null;
  current: Version | null;
  /** 所选的那个版本（选中态只认它：切换器的高亮行、版本表的当前行浅底）；范围是 'all' 时为 null。 */
  selectedId: string | null;
  setCurrent(versionId: string): void;
  setAllVersions(): void;
} {
  const { projectId, userId } = useProjectLayer();
  const { versions, loading, failed, refreshing, refresh } = useProjectVersions();
  const key = versionPreferenceKey(userId, projectId);
  const stored = useSyncExternalStore(subscribePreferences, preferencesSnapshot)[key] ?? null;
  // 列表没加载出来之前不动已存的偏好，也不报当前版本。列表没就绪时无从判断所选版本还在不在：范围按默认的「全部版本」报
  // （切换器 / 版本页此时各自显示骨架或失败态，不用它定选中态）。
  const ready = Boolean(projectId) && !loading && !failed;
  const current = ready ? resolveCurrentVersion(versions, stored) : null;
  const scope: VersionScope = ready && resolveVersionScope(versions, stored) === 'version' ? 'version' : 'all';

  // 落库的只有一种情况：所选版本确实失效（重拉核对后确认已被删除）→ 范围回到「全部版本」。
  // 经 pinCurrentFallback 条件写入：这个键仍是本页看到的那个失效值才写，别的标签页刚改过就不动（WHTEST-569）。
  // 没存过与显式的「全部版本」已经是全部版本范围：默认值不需要固定，也不写——新建的版本不会改变任何人的显式选择。
  useEffect(() => {
    if (!current || stored === current.id) return;
    // 走到这里只有两种情况：没存过 / 显式的「全部版本」（默认值，不落库）；或所选版本在列表里找不到。
    // 找不到不直接落库（列表可能落后于别的标签页：它刚建并选了一个这里还没拉到的版本）：经共用的核对记录重拉一次，
    // 到货后仍找不到（已被删除）才落库成「全部版本」——条件写入，这个键仍是本页看到的那个失效值才写（WHTEST-569）。
    if (storedVersionState(versions, stored) !== 'missing') return;
    const verdict = missing.check(key, stored, versions, refreshing);
    if (verdict === 'refresh') refresh();
    else if (verdict === 'pin') pinCurrentFallback(key, stored, ALL_VERSIONS);
  }, [key, stored, current, versions, refreshing, refresh]);

  const setCurrent = useCallback(
    (versionId: string) => {
      writePreference(key, versionId);
    },
    [key],
  );
  // 显式写偏好的只有 setCurrent 一处（有 Python 测试锁着次数）。
  const setAllVersions = useCallback(() => {
    setCurrent(ALL_VERSIONS);
  }, [setCurrent]);

  return {
    scope,
    versionId: current?.id ?? null,
    current,
    selectedId: scope === 'version' ? (current?.id ?? null) : null,
    setCurrent,
    setAllVersions,
  };
}
