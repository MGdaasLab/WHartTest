import type { SlotItem } from '@wharttest/ui-plugin-sdk';
import { useMemo } from 'react';
import {
  PageContractProvider,
  useComposition,
} from './CompositionProvider';
import { PluginBoundary } from './PluginBoundary';
import { PluginIframe } from './PluginIframe';
import { readPluginNavigation } from './pluginNavigate';
import {
  Slot,
  apiAllowlistOf,
  bridgeTokenOf,
  iframeUrlOf,
  pluginIdFromSlotItem,
  pluginIdOfContribution,
} from './SlotRenderer';
import { useTheme } from './ThemeProvider';
import { useLocationPath } from '../router';
import type { PluginNavEntry } from '../routes';

interface PluginPageProps {
  /** 由 routes.ts 的 matchPluginRoute() 或 matchProjectPluginRoute() 解析出的插件页面。 */
  pluginRoute: PluginNavEntry;
  /** 项目层插件页对应的项目 id；平台层省略。 */
  projectId?: string | null;
}

function findPageContribution(
  items: SlotItem[] | undefined,
  route: PluginNavEntry,
): SlotItem | undefined {
  if (!items) return undefined;
  return (
    items.find((item) => item.id === route.page) ??
    items.find((item) => route.slug && item.data?.slug === route.slug) ??
    items.find((item) => item.path && item.path === route.path)
  );
}

/**
 * 插件页面宿主（PLUGIN-ARCHITECTURE §5.4 & §5.7）：
 * - 平台层路由来自 composition.routes（`page.route`），项目层路由来自 `project.page.route`（`/projects/:projectId/p/<slug>`）；
 * - 页面整体包在 <PluginBoundary /> 内，单插件崩溃不影响宿主壳层；
 * - client.runtime === 'iframe' / data.iframeUrl 时用沙箱 T2 iframe + postMessage RPC 渲染；
 * - 否则给出可读占位。
 */
export function PluginPage({ pluginRoute, projectId }: PluginPageProps) {
  const { composition } = useComposition();
  const { language } = useTheme();
  const locationPath = useLocationPath();
  // 路由上的深链参数（`?caseId=…`）交给目标插件的 host.context.navigation；换参数就重算。
  const navigation = useMemo(() => readPluginNavigation(locationPath), [locationPath]);
  const isProject = Boolean(projectId) || pluginRoute.scope === 'project';
  const slotId = isProject ? 'project.page.route' : 'page.route';
  const contribution = findPageContribution(composition?.slots?.[slotId], pluginRoute);
  const iframeUrl = contribution ? iframeUrlOf(contribution) : null;
  const pluginId =
    (contribution ? pluginIdFromSlotItem(contribution) : '') ||
    pluginRoute.pluginId ||
    pluginIdOfContribution(pluginRoute.page);

  const isEn = language === 'en';

  return (
    <div
      className={iframeUrl ? 'page page--flush' : 'page'}
      data-plugin-page={pluginRoute.page}
      data-plugin-scope={isProject ? 'project' : 'platform'}
      data-contract={pluginRoute.contract}
    >
      {!iframeUrl ? (
        <header className="page-head">
          <h1 className="page-title">{pluginRoute.label || pluginRoute.page}</h1>
        </header>
      ) : null}
      <PageContractProvider contract={pluginRoute.contract} pageId={pluginRoute.page}>
        <PluginBoundary pluginId={pluginId} slotId={slotId}>
          {iframeUrl ? (
            <PluginIframe
              pluginId={pluginId}
              src={iframeUrl}
              title={pluginRoute.label || pluginRoute.page}
              apiAllowlist={apiAllowlistOf(contribution)}
              bridgeToken={bridgeTokenOf(contribution)}
              navigation={navigation}
              fillHeight
            />
          ) : (
            <div className="empty" data-plugin-placeholder={pluginRoute.page}>
              <div className="empty-title">
                {isEn
                  ? `Plugin ${pluginId} has no frontend UI artifact.`
                  : `插件 ${pluginId} 暂未提供前端页面`}
              </div>
            </div>
          )}
        </PluginBoundary>
        {isProject ? (
          <Slot id="project.page.tab" contextData={{ page: pluginRoute.page, projectId: projectId ?? '' }} />
        ) : (
          <Slot id="page.tab" contextData={{ page: pluginRoute.page }} />
        )}
      </PageContractProvider>
    </div>
  );
}
