/**
 * 项目层插件导航与路由 slug 装配（零运行时依赖叶子模块）：
 * 供 `routes.ts` 与 `apps/web/tests/projectPluginSlugs.test.ts` 直接复用。
 */
import type { CompositionResponse, SlotItem } from '@wharttest/ui-plugin-sdk';

/** 贡献项 id 形如 插件id.名称（PLUGIN-ARCHITECTURE 5.4），取首段作为插件归属。 */
export function pluginIdOfContribution(contributionId: string): string {
  const idx = contributionId.indexOf('.');
  return (idx > 0 ? contributionId.slice(0, idx) : contributionId).trim();
}

/** 插件导航位置元信息（由服务端 composition 下发，前端只装配）。 */
export interface PluginNavPlacement {
  scope: 'platform' | 'project';
  mode: 'standalone' | 'group';
  groupKey: string;
  label?: string;
  icon?: string;
  order?: number;
}

/** 由 composition 下发的插件页面（本地静态路由优先，宿主拥有同名路径）。 */
export interface PluginNavEntry {
  /** 路由 id：优先用服务端 page id（如 jira.page）。 */
  id: string;
  label: string;
  /** 可选英文显示名（由插件 slot.data.labelEn 提供，宿主在英文模式下优先显示）。 */
  labelEn?: string;
  /** 可选英文短标（由插件 slot.data.shortLabelEn 提供，58px 图标栏使用）。 */
  shortLabelEn?: string;
  path: string;
  /** 插件归属：优先 data.pluginId，否则贡献项 id 首段。 */
  pluginId: string;
  /** 服务端 page id（composition.routes[].page 或 project.page.route id）。 */
  page: string;
  /** 页面契约：composition.routes[].contract（page.route@1 / project.page.route@1）。 */
  contract: string;
  order: number;
  /** 所属层级：平台层或项目层。 */
  scope: 'platform' | 'project';
  /** 项目层插件页的 URL slug（对应 `/projects/:projectId/p/<slug>`）。 */
  slug?: string;
  /** 生效菜单位置（独立一级菜单或归入指定分组子菜单）。 */
  placement: PluginNavPlacement;
}

export function readPathValue(value: unknown): string {
  return typeof value === 'string' ? value : '';
}

export function normalizePluginSlugClient(raw: string, fallback: string): string {
  const clean = raw
    .split('?')[0]
    .split('#')[0]
    .replace(/^\/+|\/+$/g, '')
    .split('/')
    .pop()
    ?.toLowerCase()
    .replace(/[^a-z0-9._-]+/g, '-')
    .replace(/^[.-]+|[.-]+$/g, '');
  if (clean && clean !== '.' && clean !== '..') return clean.slice(0, 64);
  const fb = fallback
    .toLowerCase()
    .replace(/[^a-z0-9._-]+/g, '-')
    .replace(/^[.-]+|[.-]+$/g, '');
  return (fb || 'plugin').slice(0, 64);
}

export function readPlacement(
  primaryData: Record<string, unknown> | undefined,
  fallbackData: Record<string, unknown> | undefined,
  defaultScope: 'platform' | 'project',
): PluginNavPlacement {
  const raw =
    (primaryData?.placement && typeof primaryData.placement === 'object'
      ? (primaryData.placement as Record<string, unknown>)
      : null) ??
    (fallbackData?.placement && typeof fallbackData.placement === 'object'
      ? (fallbackData.placement as Record<string, unknown>)
      : null);
  const scope = raw?.scope === 'project' || raw?.scope === 'platform' ? raw.scope : defaultScope;
  const defaultMode = scope === 'project' ? 'standalone' : 'group';
  const mode = raw?.mode === 'standalone' || raw?.mode === 'group' ? raw.mode : defaultMode;
  const defaultGroup = scope === 'project' ? 'project-plugins' : 'plugins';
  const groupKey =
    mode === 'group'
      ? typeof raw?.groupKey === 'string' && raw.groupKey.trim()
        ? raw.groupKey.trim()
        : defaultGroup
      : '';
  const label = typeof raw?.label === 'string' && raw.label.trim() ? raw.label.trim() : undefined;
  const icon = typeof raw?.icon === 'string' && raw.icon.trim() ? raw.icon.trim() : undefined;
  const order = typeof raw?.order === 'number' && Number.isFinite(raw.order) ? raw.order : undefined;
  return { scope, mode, groupKey, label, icon, order };
}

/** 取贡献项的归属插件 ID：优先读服务端写入的 data.pluginId，否则回落到 id 首段。 */
export function pluginOwnerOf(id: string, data?: Record<string, unknown>): string {
  const raw = data?.pluginId;
  if (typeof raw === 'string' && raw.trim()) return raw.trim();
  return pluginIdOfContribution(id);
}

function sortItems(items: SlotItem[]): SlotItem[] {
  return [...items].sort((a, b) => {
    const orderDiff = (a.order ?? 100) - (b.order ?? 100);
    if (orderDiff !== 0) return orderDiff;
    return a.id.localeCompare(b.id);
  });
}

function formatProjectPluginPath(projectId: string, slug: string): string {
  return `/projects/${encodeURIComponent(projectId)}/p/${encodeURIComponent(slug)}`;
}

/** 生成侧栏导航项稳定唯一 id（用于 React `key` 与 `data-nav`）：单入口保持 page id，同页多入口保证互不冲突。 */
export function resolvePluginNavItemKey(entry: Pick<PluginNavEntry, 'id' | 'page' | 'slug' | 'path'>): string {
  return entry.id || (entry.slug ? `${entry.page}#${entry.slug}` : entry.page || entry.path);
}

/**
 * 把 composition 的项目层插件贡献（`project.nav.item` / `project.page.route`）组装为当前项目的侧栏与路由条目：
 * 路径统一落在 `/projects/:projectId/p/<slug>`，只渲染服务端已按项目白名单下发的插件。
 */
export function buildProjectPluginNavEntries(
  composition: CompositionResponse | null | undefined,
  projectId: string | null | undefined,
): PluginNavEntry[] {
  if (!composition || !projectId) return [];
  const navItems = sortItems(composition.slots?.['project.nav.item'] ?? []);
  const routeItems = sortItems(composition.slots?.['project.page.route'] ?? []);

  const routeBySlug = new Map<string, (typeof routeItems)[number]>();
  const routeByOwner = new Map<string, (typeof routeItems)[number]>();
  const routeByOwnerSlug = new Map<string, (typeof routeItems)[number]>();
  for (const item of routeItems) {
    const owner = pluginOwnerOf(item.id, item.data);
    if (!routeByOwner.has(owner)) routeByOwner.set(owner, item);
    const rawSlug =
      readPathValue(item.data?.slug) ||
      readPathValue(item.path) ||
      readPathValue(item.data?.path);
    const slug = normalizePluginSlugClient(rawSlug, item.id);
    if (!routeBySlug.has(slug)) routeBySlug.set(slug, item);
    const ownerSlugKey = `${owner}::${slug}`;
    if (!routeByOwnerSlug.has(ownerSlugKey)) routeByOwnerSlug.set(ownerSlugKey, item);
  }

  const entries: PluginNavEntry[] = [];
  const slugOwner = new Map<string, string>();
  const seenOwnerSlugs = new Set<string>();
  const coveredRouteIds = new Set<string>();
  const usedEntryIds = new Set<string>();

  const allocateClientSlug = (baseSlug: string, pluginId: string, fallbackId: string): string => {
    const existingOwner = slugOwner.get(baseSlug);
    if (!existingOwner || existingOwner === pluginId) return baseSlug;
    const shortOwner = pluginId.split('.').pop() || pluginId;
    const prefixed = normalizePluginSlugClient(`${shortOwner}-${baseSlug}`, fallbackId);
    if (!slugOwner.has(prefixed) || slugOwner.get(prefixed) === pluginId) return prefixed;
    let index = 2;
    while (slugOwner.has(`${prefixed}-${index}`) && slugOwner.get(`${prefixed}-${index}`) !== pluginId) {
      index += 1;
    }
    return `${prefixed}-${index}`;
  };

  const pushEntry = (entry: PluginNavEntry, fallbackEntryId: string) => {
    if (!entry.slug) return;
    const ownerRawKey = `${entry.pluginId}::${entry.slug}`;
    if (seenOwnerSlugs.has(ownerRawKey)) return;
    const uniqueSlug = allocateClientSlug(entry.slug, entry.pluginId, fallbackEntryId);
    const ownerFinalKey = `${entry.pluginId}::${uniqueSlug}`;
    if (seenOwnerSlugs.has(ownerFinalKey)) return;
    seenOwnerSlugs.add(ownerRawKey);
    seenOwnerSlugs.add(ownerFinalKey);
    slugOwner.set(uniqueSlug, entry.pluginId);
    coveredRouteIds.add(entry.page);

    let entryId = entry.id;
    if (usedEntryIds.has(entryId)) {
      entryId = !usedEntryIds.has(fallbackEntryId) ? fallbackEntryId : `${entry.id}:${uniqueSlug}`;
    }
    usedEntryIds.add(entryId);

    entries.push({
      ...entry,
      id: entryId,
      slug: uniqueSlug,
      path: formatProjectPluginPath(projectId, uniqueSlug),
    });
  };

  for (const item of navItems) {
    const owner = pluginOwnerOf(item.id, item.data);
    const rawExplicit =
      readPathValue(item.data?.slug) ||
      readPathValue(item.path) ||
      readPathValue(item.data?.path);
    const candidateSlug = rawExplicit ? normalizePluginSlugClient(rawExplicit, item.id) : '';
    const routeItem =
      (candidateSlug ? routeByOwnerSlug.get(`${owner}::${candidateSlug}`) : undefined) ??
      routeByOwner.get(owner) ??
      (candidateSlug ? routeBySlug.get(candidateSlug) : undefined);
    const slug =
      candidateSlug ||
      (routeItem
        ? normalizePluginSlugClient(
            readPathValue(routeItem.data?.slug) ||
              readPathValue(routeItem.path) ||
              readPathValue(routeItem.data?.path),
            routeItem.id,
          )
        : normalizePluginSlugClient('', item.id));
    const placement = readPlacement(item.data, routeItem?.data, 'project');
    const labelEn =
      readPathValue(item.data?.labelEn).trim() ||
      readPathValue(routeItem?.data?.labelEn).trim() ||
      undefined;
    const shortLabelEn =
      readPathValue(item.data?.shortLabelEn).trim() ||
      readPathValue(routeItem?.data?.shortLabelEn).trim() ||
      undefined;
    pushEntry(
      {
        id: routeItem?.id || item.id,
        label: item.label || routeItem?.label || item.id,
        labelEn,
        shortLabelEn,
        path: formatProjectPluginPath(projectId, slug),
        pluginId: owner,
        page: routeItem?.id || item.id,
        contract: routeItem?.contract || item.contract || 'project.page.route@1',
        order: typeof item.order === 'number' ? item.order : 100,
        scope: 'project',
        slug,
        placement,
      },
      item.id,
    );
  }

  // 兜底：只声明了 project.page.route（未被任何 project.nav.item 覆盖）的项目级插件也要可达。
  for (const routeItem of routeItems) {
    if (coveredRouteIds.has(routeItem.id)) continue;
    const owner = pluginOwnerOf(routeItem.id, routeItem.data);
    const slug = normalizePluginSlugClient(
      readPathValue(routeItem.data?.slug) ||
        readPathValue(routeItem.path) ||
        readPathValue(routeItem.data?.path),
      routeItem.id,
    );
    const placement = readPlacement(routeItem.data, undefined, 'project');
    const labelEn = readPathValue(routeItem.data?.labelEn).trim() || undefined;
    const shortLabelEn = readPathValue(routeItem.data?.shortLabelEn).trim() || undefined;
    pushEntry(
      {
        id: routeItem.id,
        label: routeItem.label || routeItem.id,
        labelEn,
        shortLabelEn,
        path: formatProjectPluginPath(projectId, slug),
        pluginId: owner,
        page: routeItem.id,
        contract: routeItem.contract || 'project.page.route@1',
        order: typeof routeItem.order === 'number' ? routeItem.order : 100,
        scope: 'project',
        slug,
        placement,
      },
      routeItem.id,
    );
  }

  return entries.sort((a, b) => {
    const orderDiff = a.order - b.order;
    if (orderDiff !== 0) return orderDiff;
    return a.id.localeCompare(b.id);
  });
}
