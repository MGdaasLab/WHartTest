/**
 * 项目层「版本范围」偏好的规定（设计稿 §8.1）：按「用户 × 项目」记在浏览器本地，不写服务端。
 *
 * 版本范围是「我正在看哪些版本」的视图偏好：显式选了某个版本就固定看它的增量（已归档的版本也可以选来看，归档不影响选择）；
 * 其余（显式选了「全部版本」、从没选过、所选版本已被删除）都是「全部版本」——跟随创建时间最新的非归档版本、各页面不按版本过滤。
 * 它不该每次切换都进操作日志，也不该做成全局单例（多设备不同步可接受）。后续任何服务端或 Agent 行为都不得直接采信它，需要版本上下文时必须显式传 versionId。
 *
 * 零运行时依赖的叶子模块（只用到 localStorage 与 storage 事件）：键的拼法、原文解析与回落规则是纯函数，
 * apps/web/tests 用 node:test 直接驱动；React 接线（useCurrentVersion）在 host/versionContext.ts。
 * 偏好按账号 id 分键，天然隔离——换账号时壳层按账号 id 重挂项目层，键随之改变，上一个账号的偏好既读不到也不会被改写。
 */
import type { Version } from '../pages/project/shared/types';

/** localStorage 键：JSON 对象 `{ "<userId>:<projectId>": "<versionId>" }`；值也可以是 ALL_VERSIONS（全部版本）。
 * v2：v1 键作废——v1 里的值是旧逻辑下回落固定下来的版本 id，分不清是不是用户亲手选的；换键名后所有人从「全部版本」开始。 */
export const VERSION_PREFERENCE_KEY = 'wharttest.project.version.v2';

/** 「全部版本」在偏好里存的值：不是版本 id（版本 id 是 UUID），不会被当成某个版本。 */
export const ALL_VERSIONS = '*';

/** 我正在看的版本范围：'all' = 全部版本（跟随最新的非归档版本，不按版本过滤）；'version' = 只看所选版本的增量。 */
export type VersionScope = 'all' | 'version';

export type VersionPreferences = Record<string, string>;

/** localStorage 的键由用户与项目拼成：同一浏览器多个账号、多个项目互不覆盖。 */
export function versionPreferenceKey(userId: string | null | undefined, projectId: string | null): string {
  return `${userId ?? ''}:${projectId ?? ''}`;
}

/** 解析本地偏好原文：JSON 损坏或形状不符（不是对象、值不是非空字符串）→ 视为空。 */
export function parseVersionPreferences(raw: string | null): VersionPreferences {
  if (!raw) return {};
  try {
    const parsed: unknown = JSON.parse(raw);
    if (typeof parsed !== 'object' || parsed === null || Array.isArray(parsed)) return {};
    const result: VersionPreferences = {};
    for (const [key, value] of Object.entries(parsed as Record<string, unknown>)) {
      if (typeof value === 'string' && value) result[key] = value;
    }
    return result;
  } catch {
    return {};
  }
}

/**
 * 生效版本的解析规则（§8.1 回落）：存的版本在列表里 → 它（已归档的也算——归档不影响选择，新建的内容跟着进它）；
 * 没存过、「全部版本」的 '*'（不是一个版本 id）或列表里找不到（已被删除）→ 创建时间最新的非归档版本；
 * 一个都没有 → null。解析本身不写（纯函数）；失效的 id 由接线方经 pinCurrentFallback 条件落库。
 */
export function resolveCurrentVersion(versions: readonly Version[], storedId: string | null): Version | null {
  if (storedId) {
    const stored = versions.find((item) => item.id === storedId);
    if (stored) return stored;
  }
  let newest: Version | null = null;
  let newestAt = Number.NEGATIVE_INFINITY;
  // 列表由服务端按创建时间降序给出；并列时保留靠前的那一个，所以只有严格更新才替换。
  for (const version of versions) {
    if (version.status === 'archived') continue;
    const at = Date.parse(version.createdAt);
    const time = Number.isNaN(at) ? Number.NEGATIVE_INFINITY : at;
    if (time > newestAt) {
      newest = version;
      newestAt = time;
    }
  }
  return newest;
}

/**
 * 我正在看的版本范围：存的是列表里的版本 → 'version'（只看它的增量，已归档的也算）；其余都是 'all'——
 * 显式选了「全部版本」、从没选过、所选版本已被删除（随后由接线方条件落库成「全部版本」）。
 */
export function resolveVersionScope(versions: readonly Version[], storedId: string | null): VersionScope {
  return storedVersionState(versions, storedId) === 'valid' ? 'version' : 'all';
}

/** null = 尚未读取；读取后镜像当前值，供同页重渲染（useSyncExternalStore 的快照）。 */
let mirror: VersionPreferences | null = null;
const listeners = new Set<() => void>();

/** 读取失败（禁用站点数据 / 隐私模式抛错、没有 localStorage）→ null，与「读出来是空的」区分开。 */
function readPreferences(): VersionPreferences | null {
  try {
    return parseVersionPreferences(localStorage.getItem(VERSION_PREFERENCE_KEY));
  } catch {
    return null;
  }
}

export function preferencesSnapshot(): VersionPreferences {
  if (mirror === null) mirror = readPreferences() ?? {};
  return mirror;
}

export function subscribePreferences(listener: () => void): () => void {
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
  };
}

/**
 * 「读最新 → 改一键」的纯部分：在最新整表上只改这一个键——别的标签页刚写的项原样保留，同一个键后写者胜。
 * 原文损坏或形状不符按空表起算（parseVersionPreferences）。
 */
export function withPreference(raw: string | null, key: string, versionId: string): VersionPreferences {
  return { ...parseVersionPreferences(raw), [key]: versionId };
}

/**
 * 用户显式切换版本范围（选某个版本，或选「全部版本」）：同一个同步块里「重读 localStorage 的最新整表 → 只改这一个键 → 写回」（withPreference），
 * 不以内存镜像为写入基准——镜像可能落后于别的标签页刚写的项（storage 事件还没到），拿它当基准会把那些项写丢（WHTEST-569）。
 * 写失败（配额 / 隐私模式 / 没有 localStorage）不抛：只改镜像，本次会话内仍然生效。
 */
export function writePreference(key: string, versionId: string): void {
  let next: VersionPreferences | null = null;
  try {
    next = withPreference(localStorage.getItem(VERSION_PREFERENCE_KEY), key, versionId);
    localStorage.setItem(VERSION_PREFERENCE_KEY, JSON.stringify(next));
  } catch {
    next = null; // storage 不可用：本次会话内仍然生效
  }
  mirror = next ?? { ...preferencesSnapshot(), [key]: versionId };
  for (const listener of listeners) listener();
}

/**
 * 失效的 id（确认已删除）条件落库（WHTEST-592，同时守住 569）：这个键此刻仍是我看到的那个值（observedId；null = 当时没存过）时，
 * 才把失效的 id 换成 fallbackId（「全部版本」的 ALL_VERSIONS）。
 * - 失效的 id 换成「全部版本」之后不再参与「在不在列表里」的核对；默认值（从没选过）不落库——默认就是全部版本范围，
 *   新建的版本不会改变任何人的显式选择。
 * - 别的标签页在我算出回落值之后改过这个键（storage 事件还没到）→ 不动：回落是我这个标签页算出来的视图，不能盖掉别人刚做的选择（WHTEST-569）。
 *   随后 storage 事件到达，按别人选的那个版本重新解析。
 * 调用方只在所选版本确实失效时调用（storedVersionState）：经 createMissingVersionVerifier 核对确认已被删除——
 * 列表里找不到不算失效，这里的核对挡不住「storage 事件已到、本页列表落后」的那一种。
 * 同一个同步块里「重读 localStorage 的最新整表 → 核对 → 只改这一个键 → 写回」，不以可能落后的镜像为基准。
 * 返回是否生效。storage 不可用（禁用站点数据 / 隐私模式 / 配额）时只改镜像：没有跨标签页这回事，按本页的镜像核对，本次会话内仍然生效。
 */
export function pinCurrentFallback(key: string, observedId: string | null, fallbackId: string): boolean {
  let next: VersionPreferences;
  try {
    const latest = parseVersionPreferences(localStorage.getItem(VERSION_PREFERENCE_KEY));
    if ((latest[key] ?? null) !== observedId) return false;
    next = { ...latest, [key]: fallbackId };
    localStorage.setItem(VERSION_PREFERENCE_KEY, JSON.stringify(next));
  } catch {
    if ((preferencesSnapshot()[key] ?? null) !== observedId) return false;
    next = { ...preferencesSnapshot(), [key]: fallbackId };
  }
  mirror = next;
  for (const listener of listeners) listener();
  return true;
}

/** 所选版本相对版本列表的位置：没存过 / 仍是有效的所选版本 / 列表里找不到 / 显式的「全部版本」。 */
export type StoredVersionState = 'none' | 'valid' | 'missing' | 'all';

/**
 * 所选版本相对列表的位置。已归档的版本也算有效（归档不影响选择：照样可以选中看它的增量）；
 * 只有「列表里找不到」才可能失效（即被删除），且失效的 id 要先经核对（createMissingVersionVerifier）才能落库——
 * 列表可能落后于别的标签页（它刚建了一个版本并选了它，这里的列表还没拉到）。
 * 「没存过」与「显式的全部版本」不参与落库：默认就是全部版本范围，新建的版本不会改变任何人的显式选择。
 */
export function storedVersionState(versions: readonly Version[], storedId: string | null): StoredVersionState {
  if (!storedId) return 'none';
  // 「全部版本」不是某个版本：不参与「在不在列表里」的核对。
  if (storedId === ALL_VERSIONS) return 'all';
  const stored = versions.find((item) => item.id === storedId);
  if (!stored) return 'missing';
  // 已归档的版本也可以选来看它的增量，在列表里就算有效；只有「列表里找不到」才可能失效（即被删除）。
  return 'valid';
}

/** check 的结论：refresh = 去重拉一次列表；wait = 还不能下结论，等列表或请求落定后再来；pin = 确认已被删除，回落值可以落库。 */
export type MissingVerdict = 'refresh' | 'wait' | 'pin';

export interface MissingVersionVerifier {
  /** 列表已就绪、所选版本在列表里找不到时调用；`refreshing` = 渲染那一刻是否有请求在途。 */
  check(key: string, storedId: string, list: readonly Version[], refreshing: boolean): MissingVerdict;
  /** 登录账号变化时清空（偏好键带着账号 id，旧账号的记录用不上）。 */
  clear(): void;
}

/**
 * 「列表里找不到所选版本」时的核对：先重拉一次，到货后仍然找不到才是真被删除，回落值才可以落库。
 * 不核对就落库会盖掉别的标签页刚做的选择：那边刚建了一个版本并选了它，storage 事件到了、这边的列表还没有它——
 * 这边回落到自己列表里的最新版本并落库，那边收到后同样回落落库，两边来回互相覆盖、不收敛。
 *
 * 判定只认「晚于看到这个值之后发出的那次拉取」：要求重拉时没有在途请求（有就等它落定再说，在途的那次早于这次看到），
 * 所以之后到货的每份列表都晚于这次看到；同一个值换了一份列表仍找不到 → 已被删除。看到的值变了就从头核对。
 * 确认已被删除的值记在案：别的标签页列表落后、又把这个值选了回来时不再核对，直接按回落落库（版本删了不会回来）。
 * 顶栏切换器与版本页共用同一笔记录：同一个值、同一份列表只要求重拉一次；落定后两个消费者都得到 pin，落库本身核对不过就不重写。
 * 重拉失败时列表不换，停在 wait，等下一次成功的拉取（页面的刷新按钮、挂载、写成功后的重拉）再判定，不自己重试成环。
 */
export function createMissingVersionVerifier(): MissingVersionVerifier {
  const lookups = new Map<string, { storedId: string; list: readonly Version[]; deleted: boolean }>();
  return {
    check(key, storedId, list, refreshing) {
      const lookup = lookups.get(key);
      if (lookup?.storedId === storedId) {
        if (lookup.deleted) return 'pin';
        if (lookup.list === list) return 'wait';
        lookups.set(key, { storedId, list, deleted: true });
        return 'pin';
      }
      if (refreshing) return 'wait';
      lookups.set(key, { storedId, list, deleted: false });
      return 'refresh';
    },
    clear() {
      lookups.clear();
    },
  };
}

if (typeof window !== 'undefined') {
  // storage 事件只在其它标签页改动时触发：重读整表刷新镜像，与其它标签页同步；本标签页的写入走上面的镜像。
  window.addEventListener('storage', (event) => {
    if (event.key !== VERSION_PREFERENCE_KEY && event.key !== null) return;
    const fresh = readPreferences();
    if (fresh === null) return;
    mirror = fresh;
    for (const listener of listeners) listener();
  });
}
