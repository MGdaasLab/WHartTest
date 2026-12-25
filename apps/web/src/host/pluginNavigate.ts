/**
 * 插件页深链（`host.navigate`）的唯一实现：宿主路由查询串 ⇄ 目标插件页的参数。
 *
 * 用法：插件经 T2 桥请求 `host.navigate({ pluginId, query })`，宿主在当前项目的 composition 里按 pluginId
 * 找到项目层插件页，把 query 放进路由（`/projects/<id>/p/<slug>?k=v`）；目标页面从 `host.context` 的
 * `navigation` 拿到同一份参数（`PluginPage` 从路由读出、交给 `PluginIframe`）。这样深链可刷新、可前进后退，
 * 也不必把参数拼进插件静态资源 URL（那两种 URL 形态由服务端决定）。
 *
 * 零依赖叶子模块：只做参数清洗与路由拼装，供宿主与 node 测试共用。
 */
import type { PluginNavEntry } from './projectPluginSlugs';

export const PLUGIN_NAV_QUERY_MAX_KEYS = 8;
export const PLUGIN_NAV_QUERY_VALUE_MAX_CHARS = 200;
/** 参数名限定安全字符：目标插件按名字取值，不解析路径 / 表达式。 */
export const PLUGIN_NAV_QUERY_KEY_PATTERN = /^[a-zA-Z0-9_-]{1,40}$/;

/**
 * 只收标量参数：键名命中安全字符、值 trim 后非空且不超过 200 字符，最多 8 个键；
 * 其余（对象、数组、布尔、超长、空值）一律丢掉——深链参数是给插件读的 ID 之类，不做截断或改写。
 */
export function sanitizePluginNavigation(raw: unknown): Record<string, string> {
  const out: Record<string, string> = {};
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return out;
  for (const [key, value] of Object.entries(raw as Record<string, unknown>)) {
    if (Object.keys(out).length >= PLUGIN_NAV_QUERY_MAX_KEYS) break;
    if (!PLUGIN_NAV_QUERY_KEY_PATTERN.test(key)) continue;
    if (typeof value !== 'string' && typeof value !== 'number') continue;
    const text = String(value).trim();
    if (!text || text.length > PLUGIN_NAV_QUERY_VALUE_MAX_CHARS) continue;
    out[key] = text;
  }
  return out;
}

/** 宿主地址（可带 `/app` 前缀）里的查询串 → 交给目标插件页的 `navigation`（走同一套清洗）。 */
export function readPluginNavigation(path: string): Record<string, string> {
  const queryAt = (path || '').indexOf('?');
  if (queryAt < 0) return {};
  return sanitizePluginNavigation(Object.fromEntries(new URLSearchParams(path.slice(queryAt + 1))));
}

/**
 * 深链参数的稳定键（按键名排序后序列化）：路由每次重算出来的 `navigation` 都是新对象，
 * 宿主用它判断「参数是否真的变了」——变了才向已经开着的插件页补推一次 `host.context.changed`。
 * 没有参数（或参数全被清洗掉）时恒为空串。
 */
export function pluginNavigationKey(
  navigation: Readonly<Record<string, string>> | null | undefined,
): string {
  if (!navigation) return '';
  return JSON.stringify(Object.keys(navigation).sort().map((key) => [key, navigation[key]]));
}

/**
 * 按 pluginId 在当前项目的插件页里找目标并拼出深链；找不到（未装 / 未授权 / 不是项目层页面）返回 null。
 * 目标只能取自 composition 已经下发的页面，插件不能凭这个接口跳到任意路由。
 */
export function buildPluginNavTarget(
  entries: readonly Pick<PluginNavEntry, 'pluginId' | 'path'>[],
  pluginId: unknown,
  query: unknown,
): { href: string; navigation: Record<string, string>; pluginId: string } | null {
  const target = typeof pluginId === 'string' ? pluginId.trim() : '';
  if (!target) return null;
  const entry = entries.find((item) => item && item.pluginId === target && typeof item.path === 'string' && item.path);
  if (!entry) return null;
  const navigation = sanitizePluginNavigation(query);
  const qs = new URLSearchParams(navigation).toString();
  return { href: qs ? `${entry.path}?${qs}` : entry.path, navigation, pluginId: target };
}
