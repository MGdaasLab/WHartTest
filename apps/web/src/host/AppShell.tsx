import React, { useEffect, useRef, useState } from "react";
import { useAuth } from "./AuthProvider";
import { useComposition } from "./CompositionProvider";
import { useTheme } from "./ThemeProvider";
import { NavIcon } from "./NavIcon";
import {
  QuickChatFloatingHost,
  QuickChatPanelProvider,
  QuickChatTopbarTrigger,
  useQuickChatEntry,
} from "./quickchat/QuickChatWidget";
import { openChatSessionPanel } from "./quickChatPanelContext";
import {
  PersonalSettingsDialog,
  preloadPersonalSettingsSections,
  useShellPath,
} from "./PersonalSettingsDialog";
import { requestPersonalSettings } from "./personalSettings";
import { groupLabel, groupShortLabel, routeLabel, shellCopy } from "./i18n";
import "./SubnavSection.css";
import { CommandPalette } from "./CommandPalette";
import {
  OnboardingGuide,
  requestOnboardingFullGuide,
  requestOnboardingGuide,
  requestOnboardingHub,
} from "./onboarding/OnboardingGuide";
import { filterAvailableOperationGuides } from "./onboarding/operationGuides";
import { canUseOnboardingForAccount } from "./onboarding/onboarding";
import { AppDialog } from "./AppDialog";
import { AppMenu } from "../components";
import { NotificationCenter } from "./NotificationCenter";
import { GithubOutlined, GlobalOutlined } from "@ant-design/icons";
import { GITHUB_URL, OFFICIAL_SITE_URL } from "./officialLinks";
import { NodeStatusPopover } from "./NodeStatusPopover";
import { useNodeStatusSummary } from "./nodeStatus";
import {
  ProjectGate,
  ProjectLayerProvider,
  useProjectLayer,
} from "./ProjectLayer";
import { ProjectSwitcher } from "./ProjectSwitcher";
import { switchProject } from "./currentProjectSync";
import { bindNavOrderSync } from "./navOrderSync";
import { UserMenu } from "./UserMenu";
import { VersionSwitcher } from "./VersionSwitcher";
import "./SiderWatermark.css";
import { APP_BASE, currentPath, navigate } from "../router";
import { onAccountCleared } from "./accountScope";
import {
  PRODUCT_VERSION_PLACEHOLDER,
  readProductVersion,
} from "./productVersion";
import { ApiError, apiRequest } from "../lib/api";
import {
  clearChatReturnPath,
  rememberChatReturnPath,
} from "../pages/chat/chatReturnTarget";
import { subscribeProjectChanged } from "../pages/projects/ProjectsPage.api";
import {
  DEFAULT_ROUTE,
  PLATFORM_NAV_GROUPS,
  PLUGIN_NAV_GROUP_LABEL,
  ROUTE_BY_ID,
  ROUTE_BY_PATH,
  buildPluginNavEntries,
  buildProjectPluginNavEntries,
  matchStaticRoute,
  resolvePluginNavItemKey,
  routeCapabilityHeld,
  toRoutePath,
} from "../routes";
import type { AppRoute, NavGroupSection, NavTier, PluginNavEntry } from "../routes";
import {
  PROJECT_NAV_GROUPS,
  PROJECT_ROUTE_BY_ID,
  PROJECTS_PATH,
  parseProjectLayerPath,
  projectPath,
} from "../projectRoutes";
import type { ProjectModuleId } from "../projectRoutes";
import {
  NAV_SIDER_MIN,
  NAV_SUBNAV_DEFAULT,
  NAV_SUBNAV_MAX,
  NAV_SUBNAV_MIN,
  clampWidth,
  hideDragGuide,
  normalizeOrder,
  readNavItemOrder,
  readNavOrder,
  readNavWidths,
  showDragGuide,
  writeNavItemOrder,
  writeNavOrder,
  writeNavWidths,
} from "./navLayout";
import type { NavLayer, NavWidths } from "./navLayout";
import logoUrl from "../assets/logo.svg";
import { Button, Tooltip } from "antd";
import { ChevronsRight, PanelRightClose, PanelRightOpen } from "lucide-react";
/** composition 追加的「插件」分组 key（平台层与项目层默认收纳分组）。 */
const PLUGIN_GROUP_KEY = "plugins";
const PROJECT_PLUGIN_GROUP_KEY = "project-plugins";
onAccountCleared(
  clearChatReturnPath,
); /** * 将插件导航条目按其 `placement`（`standalone` 独立一级菜单 / `group` 归入指定分组子菜单） * 合并到当前层侧栏分组列表中。平台层与项目层共享同一套规则。 */
function mergePluginEntriesIntoGroups(
  baseGroups: ShellNavGroup[],
  entries: PluginNavEntry[],
  layer: NavLayer,
  language: "zh" | "en",
): ShellNavGroup[] {
  if (entries.length === 0) return baseGroups;
  const groups = baseGroups.map((group) => ({
    ...group,
    items: [...group.items],
  }));
  const groupByKey = new Map(groups.map((group) => [group.key, group]));
  const standaloneGroups = new Map<string, ShellNavGroup>();
  const fallbackItems: ShellNavItem[] = [];
  const fallbackKey =
    layer === "project" ? PROJECT_PLUGIN_GROUP_KEY : PLUGIN_GROUP_KEY;
  for (const entry of entries) {
    const staticRoute =
      layer === "platform" ? ROUTE_BY_PATH[entry.path] : undefined;
    const localizedFallback =
      language === "en" && entry.labelEn ? entry.labelEn : entry.label;
    const label = staticRoute
      ? routeLabel(language, staticRoute.id, localizedFallback)
      : localizedFallback;
    const navItem: ShellNavItem = {
      id: resolvePluginNavItemKey(entry),
      path: entry.path, // 与 standalone 分支同口径：未声明图标的插件用通用插件图标，不拿 page id 当图标 id（必然回落成默认圆点）。
      icon: entry.placement.icon || "package",
      pluginId: entry.pluginId,
      label,
    };
    const { mode, groupKey } = entry.placement;
    if (
      mode === "group" &&
      groupKey &&
      groupKey !== fallbackKey &&
      groupByKey.has(groupKey)
    ) {
      groupByKey.get(groupKey)!.items.push(navItem);
      continue;
    }
    if (mode === "standalone") {
      const sKey = `plugin:${entry.pluginId}`;
      const existing = standaloneGroups.get(sKey);
      if (existing) {
        existing.items.push(navItem);
      } else {
        const title =
          language === "en" && entry.labelEn
            ? entry.labelEn
            : entry.placement.label || label;
        const shortLabel =
          language === "en" && entry.shortLabelEn
            ? entry.shortLabelEn
            : groupShortLabel(language, title);
        standaloneGroups.set(sKey, {
          key: sKey,
          label: title,
          shortLabel,
          icon: entry.placement.icon || "package",
          items: [navItem],
        });
      }
      continue;
    }
    fallbackItems.push(navItem);
  }
  const pluginGroups: ShellNavGroup[] = [...standaloneGroups.values()];
  if (fallbackItems.length > 0) {
    // 只有一个插件时以插件自身的图标与名称展示（同宿主单条目分组与 standalone 分支）：
    // 单条目分组不渲染子菜单、点击直达，通用「插件」分组会让它在图标栏与「插件市场」同图标同名（WHTEST-694）。
    const single = fallbackItems.length === 1 ? fallbackItems[0] : null;
    const groupTitle = single ? single.label : PLUGIN_NAV_GROUP_LABEL;
    pluginGroups.push({
      key: fallbackKey,
      label: single
        ? single.label
        : groupLabel(language, PLUGIN_NAV_GROUP_LABEL),
      shortLabel: groupShortLabel(language, groupTitle),
      icon: single ? single.icon : "package",
      items: fallbackItems,
    });
  }
  if (pluginGroups.length === 0) return groups;
  // 项目层左侧菜单按要求使用线性字形：插件声明的 mic 只在项目层换用线性别名，平台层继续保留面型。
  const renderedPluginGroups =
    layer === "project"
      ? pluginGroups.map((group) => ({
          ...group,
          icon: group.icon === "mic" ? "project-mic" : group.icon,
          items: group.items.map((item) => ({
            ...item,
            icon: item.icon === "mic" ? "project-mic" : item.icon,
          })),
        }))
      : pluginGroups;
  if (layer === "project") {
    // 项目层默认排在「项目概览」之后、其余业务分组（环境 / 项目配置）之前（用户仍可拖拽调整顺序）；
    // 锚定概览而非某个业务分组，业务分组默认顺序调整时插件菜单始终紧跟概览。
    const overviewIndex = groups.findIndex(
      (group) => group.key === "project-overview",
    );
    if (overviewIndex >= 0) {
      return [
        ...groups.slice(0, overviewIndex + 1),
        ...renderedPluginGroups,
        ...groups.slice(overviewIndex + 1),
      ];
    }
    const configIndex = groups.findIndex(
      (group) => group.key === "project-config",
    );
    if (configIndex >= 0) {
      return [
        ...groups.slice(0, configIndex),
        ...renderedPluginGroups,
        ...groups.slice(configIndex),
      ];
    }
  }
  return [...groups, ...renderedPluginGroups];
}
function SidebarToggleIcon({ collapsed }: { collapsed: boolean }) {
  return collapsed ? <PanelRightClose className="collapse-icon" size={15} /> : <PanelRightOpen className="collapse-icon" size={15} />;
}
interface ShellNavItem {
  id: string;
  path: string;
  label: string;
  icon: string;
  badge?: string;
  pluginId?: string;
}
interface ShellNavGroup {
  key: string;
  label: string /** 58px 图标 rail 下的分组短标：与 label 一并按分组名原文（短标表的键）解析，不用翻译后的 label 去查。 */;
  shortLabel: string;
  icon: string;
  items: ShellNavItem[];
  tier?: NavTier /** 声明后即使只有一个条目也常驻右列子菜单。 */;
  alwaysShowSubnav?: boolean;
  /** 右列子菜单内的展示型小节（纯视觉父级，见 SubnavSection.css）：不参与顺序记忆 / 高亮 / 命令面板。 */
  sections?: readonly NavGroupSection[];
}
interface AppShellProps {
  children: React.ReactNode;
} /** 分组表的读取形态：平台层是 routes.ts 的 NavGroup[]，项目层是 projectRoutes.ts 的 as const 表。 */
interface NavGroupSource {
  key: string;
  label: string;
  icon: string;
  items: readonly string[];
  tier?: NavTier;
  alwaysShowSubnav?: boolean;
  sections?: readonly NavGroupSection[];
} /** * 壳层外壳：层（平台 / 项目）只在这里由 URL 解析一次，项目 id 经 ProjectLayerContext 交给页面与门控组件； * 登录账号 id 也经同一个上下文交给按「用户 × 项目」记状态的项目层模块（当前版本偏好）。 * AppShellInner 是 Provider 下常驻的唯一子树，切层不重挂。 * ProjectLayerProvider 以登录账号 id 为 key：账号变了（登出 / 会话失效 / /auth/me 换了账号）门控连同下面的页面状态整体 * 重新挂载——不靠下一次重校验才纠正，上一个账号的项目缓存与「当前项目」认知已由 AuthProvider 清掉。 */
export function AppShell({ children }: AppShellProps) {
  // 壳层两处都用 useShellPath：账号设置的深链落点不是页面，按「进来前那一页」解析层与分组。
  const path = useShellPath();
  const { user } = useAuth();
  const parsedProject = parseProjectLayerPath(toRoutePath(path));
  const projectId = parsedProject?.projectId ?? null;
  const projectModuleId = parsedProject?.moduleId;
  const projectPluginSlug = parsedProject?.pluginSlug;
  return (
    <ProjectLayerProvider
      key={user?.id ?? ""}
      projectId={projectId}
      userId={user?.id ?? null}
    >
      {" "}
      <AppShellInner
        projectId={projectId}
        projectModuleId={projectModuleId}
        projectPluginSlug={projectPluginSlug}
      >
        {" "}
        {children}{" "}
      </AppShellInner>{" "}
    </ProjectLayerProvider>
  );
} /** * 42px 无卡片顶栏 + 固定 58px 图标主菜单 + 贴合内容区的分栏子菜单，平台层与项目层共用同一实例： * - 左列恒保持 58px 图标主菜单（不再支持展开），支持拖拽或 Alt+↑/↓ 调整分组顺序； * - 多条目分组的子菜单贴合右侧内容区共处同一圆角卡片（1px 竖线分隔），可收起/拖拽调宽； * - 顶栏正中提供全局搜索入口（Ctrl+K / ⌘K），右上角收纳通知、快捷对话与账号菜单； * - 宽度与分组顺序按层（platform / project）分桶持久化在 localStorage。 */
function AppShellInner({
  children,
  projectId,
  projectModuleId,
  projectPluginSlug,
}: AppShellProps & {
  projectId: string | null;
  projectModuleId: ProjectModuleId | undefined;
  projectPluginSlug: string | undefined;
}) {
  const {
    composition,
    can,
    isHostRouteEnabled,
    refresh: refreshComposition,
  } = useComposition();
  const { user, logout } = useAuth();
  const { language, mode, setThemeChoice, setLanguage } = useTheme();
  const { project: layerProject, status: layerProjectStatus } =
    useProjectLayer();
  const t = shellCopy(language);
  const path = useShellPath();
  const activePath = toRoutePath(path);
  const activeRoute =
    matchStaticRoute(
      path,
    ); /** 记录进入完整对话前的最后一个非对话站内路径，便于完整对话页一键返回原页面。 */
  useEffect(() => {
    rememberChatReturnPath(path);
  }, [
    path,
  ]); /** 层由 URL 派生（projectId 已在 AppShell 解析）：决定侧栏分组与宽度 / 顺序记忆用哪个桶。 */
  const layer: NavLayer = projectId
    ? "project"
    : "platform"; /** composition 下发的当前层插件导航（平台层 / 项目层统一模型，支持独立一级菜单与任意分组子菜单）。 */
  const layerPluginEntries =
    layer === "project" && projectId
      ? buildProjectPluginNavEntries(composition, projectId)
      : buildPluginNavEntries(composition);
  const activeProjectPlugin = projectPluginSlug
    ? layerPluginEntries.find((entry) => entry.slug === projectPluginSlug)
    : undefined; /**   * 按层记忆的三份 state（宽度 / 分组顺序 / 当前分组）都写成「当前层 + 值」的派生 state：   * 首帧同步读 localStorage；层变化时在 render 期间同步重读（React 的 derived-state 重置写法），   * 当帧生效、无首帧闪烁，也不必用 key 重挂壳层（那会丢通知角标、快捷对话入口与草稿）。   */
  const [widthsBox, setWidthsBox] = useState(() => ({
    layer,
    value: readNavWidths(layer),
  }));
  if (widthsBox.layer !== layer)
    setWidthsBox({ layer, value: readNavWidths(layer) });
  const widths = widthsBox.value;
  const setWidths = (next: NavWidths) => setWidthsBox({ layer, value: next });
  const [aboutOpen, setAboutOpen] = useState(false);
  const [logoutConfirmOpen, setLogoutConfirmOpen] = useState(false);
  const [logoutBusy, setLogoutBusy] =
    useState(
      false,
    ); /**   * 产品版本读服务端 `GET /api/health`（WHTEST-815）：前端不再写死，服务端升级后账户菜单徽章与「关于」弹窗同步。   * 壳层挂载后读一次即可；读不到就保持占位符，不影响壳层其余功能。这是公开端点，不因它触发 401 回登录页。   */
  const [productVersion, setProductVersion] = useState(
    PRODUCT_VERSION_PLACEHOLDER,
  );
  useEffect(() => {
    let cancelled = false;
    apiRequest<unknown>("/api/health", { authRedirect: false })
      .then((health) => {
        if (!cancelled) setProductVersion(readProductVersion(health));
      })
      .catch(() => {});
    return () => {
      cancelled = true;
    };
  }, []);
  // 个人设置的分区按需加载：壳层挂载后空闲时预取，用户点开时不必再看「加载中」。
  useEffect(() => {
    const timer = window.setTimeout(preloadPersonalSettingsSections, 2500);
    return () => window.clearTimeout(timer);
  }, []);
  const confirmLogout = async () => {
    if (logoutBusy) return;
    setLogoutBusy(true);
    try {
      await logout();
      setLogoutConfirmOpen(false);
      navigate(ROUTE_BY_ID.login.path, true);
    } finally {
      setLogoutBusy(false);
    }
  };
  // 修改密码已收进账号设置弹窗的「修改密码」分区（PasswordPane）：命令面板的改密动作经请求通道打开对应分区。
  /* ---------- 侧栏数据：平台层与项目层统一将静态分组与 composition 插件导航按 placement 合并 ---------- */ // 菜单显隐统一口径（WHTEST-722 / WHTEST-727 / WHTEST-1076）：模块插件门控 + 能力位门控。
  // 能力位对齐页面实际可读权限——无权限不展示菜单；智能中心 / 系统管理收口 manage / view 点，
  // 仅 project.view 的只读用户不展示这些越权菜单（WHTEST-1076）；前端只读能力位、不判权（C1）。
  const isVisible = (route: AppRoute) =>
    isHostRouteEnabled(route.path, route.pluginId) &&
    routeCapabilityHeld(route, can);
  const sourceGroups: readonly NavGroupSource[] =
    layer === "project" ? PROJECT_NAV_GROUPS : PLATFORM_NAV_GROUPS;
  const routeById: Readonly<Record<string, AppRoute>> =
    layer === "project" ? PROJECT_ROUTE_BY_ID : ROUTE_BY_ID;
  const staticNavGroups: ShellNavGroup[] = sourceGroups
    .map((group) => ({
      key: group.key,
      label: groupLabel(language, group.label),
      shortLabel: groupShortLabel(language, group.label),
      icon: group.icon,
      tier: group.tier,
      alwaysShowSubnav: group.alwaysShowSubnav,
      sections: group.sections,
      items: group.items
        .map((id) => routeById[id])
        .filter(
          (route): route is AppRoute =>
            Boolean(route) && !route.hidden && isVisible(route),
        )
        .map((route) => ({
          id: route.id, // 项目层条目路径带当前项目 id，现算；平台层直接用路由登记的 path。
          path: projectId
            ? projectPath(projectId, route.id as ProjectModuleId)
            : route.path,
          label: routeLabel(language, route.id, route.label),
          icon: route.navIcon ?? route.id,
          badge: route.badge,
          pluginId: route.pluginId,
        })),
    }))
    .filter((group) => group.items.length > 0);
  const navGroups = mergePluginEntriesIntoGroups(
    staticNavGroups,
    layerPluginEntries,
    layer,
    language,
  ); /** 当前页面所属分组：直链进入时右列跟随路由，高亮对应分组（同时匹配静态路由与插件路径）。 */
  const activeRouteId = activeRoute?.id ?? null;
  const isChatPage = activeRouteId === "langgraph-chat";
  const isStandalonePage = Boolean(activeRoute?.hidden);
  const canQuickChat = can("ai.chat");
  const quickChatCtrl = useQuickChatEntry(canQuickChat, isChatPage);
  const routeGroupKey =
    navGroups.find((group) =>
      group.items.some(
        (item) =>
          (activeRouteId !== null && item.id === activeRouteId) ||
          item.path === activePath,
      ),
    )?.key ?? null;
  const groupSignature = navGroups.map((group) => group.key).join("|");
  const navGroupKeys = navGroups.map((group) => group.key);
  const [orderBox, setOrderBox] = useState(() => ({
    layer,
    value: readNavOrder(navGroupKeys, layer),
  }));
  if (orderBox.layer !== layer)
    setOrderBox({ layer, value: readNavOrder(navGroupKeys, layer) });
  const groupOrder = orderBox.value;
  const setGroupOrder = (next: string[]) =>
    setOrderBox({
      layer,
      value: next,
    }); /** 右列条目顺序：按分组分桶、只在所属分组内换序；拖拽 / Alt+↑↓ 落位后写回 state 与 navLayout 的 Items 桶。 */
  const readItemOrders = (): Record<string, string[]> =>
    Object.fromEntries(
      navGroups.map((group) => [
        group.key,
        readNavItemOrder(
          group.key,
          group.items.map((item) => item.id),
          layer,
        ),
      ]),
    );
  const [itemOrderBox, setItemOrderBox] = useState(() => ({
    layer,
    value: readItemOrders(),
  }));
  if (itemOrderBox.layer !== layer)
    setItemOrderBox({ layer, value: readItemOrders() }); // composition 晚于首帧到达的插件分组：补读它们的记忆顺序，否则会被当成默认顺序渲染、直到下次会话才恢复。
  const unreadGroups = navGroups.filter(
    (group) => itemOrderBox.value[group.key] === undefined,
  );
  if (unreadGroups.length > 0) {
    setItemOrderBox((box) => ({
      layer,
      value: {
        ...box.value,
        ...Object.fromEntries(
          unreadGroups.map((group) => [
            group.key,
            readNavItemOrder(
              group.key,
              group.items.map((item) => item.id),
              layer,
            ),
          ]),
        ),
      },
    }));
  }
  const setItemOrder = (groupKey: string, next: string[]) => {
    setItemOrderBox((box) => ({
      layer,
      value: { ...box.value, [groupKey]: next },
    }));
    writeNavItemOrder(next, groupKey, layer);
  }; /* ---------- 侧栏菜单顺序按账号同步服务端（navOrderSync）：服务端值落地后按当前层重读顺序 state ---------- */
  const refreshNavOrderFromStore = () => {
    setOrderBox({ layer, value: readNavOrder(navGroupKeys, layer) });
    setItemOrderBox({ layer, value: readItemOrders() });
  };
  const navOrderApplyRef = useRef(refreshNavOrderFromStore);
  useEffect(() => {
    navOrderApplyRef.current = refreshNavOrderFromStore;
  });
  useEffect(
    () => bindNavOrderSync(user?.id ?? null, () => navOrderApplyRef.current()),
    [user?.id],
  ); /** 右列当前展示的分组：点击分组即切换，路由变化时跟随页面所属组。 */
  const [activeGroupBox, setActiveGroupBox] = useState<{
    layer: NavLayer;
    value: string | null;
  }>(() => ({ layer, value: routeGroupKey ?? navGroups[0]?.key ?? null }));
  if (activeGroupBox.layer !== layer) {
    setActiveGroupBox({
      layer,
      value: routeGroupKey ?? navGroups[0]?.key ?? null,
    });
  }
  const activeGroupKey = activeGroupBox.value;
  const setActiveGroupKey = (
    next: string | null | ((current: string | null) => string | null),
  ) =>
    setActiveGroupBox((box) => ({
      layer,
      value: typeof next === "function" ? next(box.value) : next,
    }));
  const [draggingKey, setDraggingKey] = useState<string | null>(null);
  const [placeholderIndex, setPlaceholderIndex] = useState<number | null>(null);
  const [placeholderHeight, setPlaceholderHeight] = useState(30);
  const placeholderIndexRef = useRef<number | null>(null);
  const groupDrag = useRef<{
    key: string;
    startY: number;
    started: boolean;
  } | null>(
    null,
  ); /** 拖拽结束后的 click 是拖拽副产物：短时间内不切分组（与原型 navDragRecent 一致）。 */
  const suppressGroupClickUntil = useRef(0);
  const groupEls = useRef(
    new Map<string, HTMLDivElement | null>(),
  ); /* ---------- 右列条目拖拽排序：与分组拖拽同一套手感，只在所属分组内换序 ---------- */
  const [draggingItem, setDraggingItem] = useState<{
    id: string;
    groupKey: string;
  } | null>(null);
  const [itemPlaceholderIndex, setItemPlaceholderIndex] = useState<
    number | null
  >(null);
  const [itemPlaceholderHeight, setItemPlaceholderHeight] =
    useState(
      36,
    ); /** 被拖条目（脱离文档流）的 top：列表内容坐标，由指针纵向位移推进。 */
  const [dragTop, setDragTop] = useState(0);
  const itemPlaceholderIndexRef = useRef<number | null>(null);
  const itemDrag = useRef<{
    id: string;
    groupKey: string;
    startY: number;
    started: boolean;
    top: number;
    height: number;
  } | null>(
    null,
  ); /** 拖拽结束后的 click 是拖拽副产物：短时间内不导航（与分组一致）。 */
  const suppressItemClickUntil = useRef(0);
  const itemEls = useRef(new Map<string, HTMLAnchorElement | null>());
  const subnavListRef = useRef<HTMLDivElement | null>(null);
  const layoutRef = useRef<HTMLDivElement | null>(null);
  const subnavCollapseBtnRef = useRef<HTMLButtonElement | null>(null);
  const subnavExpandBtnRef = useRef<HTMLButtonElement | null>(null); /** 键盘微调列宽的收尾定时器：连按期间只更新状态，停手后一次落盘并撤过渡。 */
  const subnavKeyResizeTimer = useRef(0);
  const subnavHiddenByUser = widths.subnavHidden || isStandalonePage;
  const shellStyle = {
    "--sider-w": `${NAV_SIDER_MIN}px`,
    "--subnav-w": `${widths.subnav}px`,
  } as React.CSSProperties; /** 当前项目变化（项目管理页「进入」把它设为当前项目）→ 强制刷新 composition，页面数据随后跟进。 */
  useEffect(
    () => subscribeProjectChanged(() => void refreshComposition()),
    [refreshComposition],
  ); /* ---------- 右列分组：跟随路由；分组被插件门控下线时回退到首个可见组 ---------- */
  useEffect(() => {
    if (routeGroupKey) {
      setActiveGroupKey(routeGroupKey);
      return;
    }
    setActiveGroupKey((current) =>
      current && navGroups.some((group) => group.key === current)
        ? current
        : (navGroups[0]?.key ?? null),
    ); // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [routeGroupKey, groupSignature]);
  const groupByKey = new Map(navGroups.map((group) => [group.key, group]));
  const defaultKeys = navGroups.map((group) => group.key);
  const orderedKeys = normalizeOrder(groupOrder, defaultKeys);
  const isDefaultGroupOrder =
    orderedKeys.length === defaultKeys.length &&
    orderedKeys.every((key, idx) => key === defaultKeys[idx]);
  const orderedGroups = orderedKeys
    .map((key) => groupByKey.get(key))
    .filter((group): group is ShellNavGroup => Boolean(group));
  const activeGroup =
    orderedGroups.find((group) => group.key === activeGroupKey) ??
    orderedGroups[0] ??
    null; /** 各分组内的条目按记忆顺序渲染（缺失补位、下线忽略）；右列与命令面板共用，两处顺序一致。 */
  const itemById = new Map(
    navGroups.flatMap((group) =>
      group.items.map((item) => [item.id, item] as const),
    ),
  );
  const orderedItemsByGroup = new Map(
    navGroups.map((group) => {
      const saved = itemOrderBox.value[group.key];
      const ids = normalizeOrder(
        Array.isArray(saved) ? saved : [],
        group.items.map((item) => item.id),
      );
      return [
        group.key,
        ids
          .map((id) => itemById.get(id))
          .filter((item): item is ShellNavItem => Boolean(item)),
      ] as const;
    }),
  );
  const activeItems = activeGroup
    ? (orderedItemsByGroup.get(activeGroup.key) ?? activeGroup.items)
    : []; /** 单条目分组换序没有意义：不渲染拖拽面语义，也不启动拖拽。 */
  const itemReorderable = activeItems.length > 1;
  const activeGroupViewKey = isStandalonePage
    ? null
    : (activeGroup?.key ??
      null); /**   * 只有一个条目且未声明 alwaysShowSubnav 的分组（仪表盘 / 项目管理 / 执行节点 / 插件市场 / 项目概览）   * 不渲染子菜单：点击分组直接进入该条目；多条目分组（或声明 alwaysShowSubnav）在右侧内容卡左缘贴合展示子菜单。   */
  const hasSubnav =
    !isStandalonePage &&
    ((activeGroup?.items.length ?? 0) > 1 ||
      Boolean(activeGroup?.alwaysShowSubnav));
  const subnavHidden =
    !hasSubnav ||
    subnavHiddenByUser; /* ---------- 宽度：按层持久化 + 子菜单收展/拖拽 ---------- */
  const applyWidths = (next: NavWidths) => {
    setWidths(next);
    writeNavWidths(next, layer);
  };
  const focusActiveGroupButton = () => {
    if (!activeGroupViewKey) return;
    groupEls.current
      .get(activeGroupViewKey)
      ?.querySelector<HTMLButtonElement>("button")
      ?.focus();
  };
  const hideSubnav = () => {
    applyWidths({ ...widths, subnavHidden: true });
    window.requestAnimationFrame(() => {
      if (subnavExpandBtnRef.current) {
        subnavExpandBtnRef.current.focus();
      } else {
        focusActiveGroupButton();
      }
    });
  };
  const showSubnav = () => {
    applyWidths({ ...widths, subnavHidden: false });
    window.requestAnimationFrame(() => {
      if (subnavCollapseBtnRef.current) {
        subnavCollapseBtnRef.current.focus();
      } else {
        focusActiveGroupButton();
      }
    });
  };
  const resetSubnavWidth = () => {
    applyWidths({ ...widths, subnav: NAV_SUBNAV_DEFAULT, subnavHidden: false });
  };
  useEffect(
    () => () => {
      window.clearTimeout(subnavKeyResizeTimer.current);
      document.body.classList.remove("nav-key-resizing");
    },
    [],
  ); /**
   * 键盘微调子菜单宽度：←/→ ±8px（Shift ±32px），与指针拖拽共用 156–320 clamp；
   * 连按期间只更新状态 + 开启 body.nav-key-resizing 列宽过渡，停手 200ms 后一次落盘。
   */
  const onSubnavResizerKeyDown = (event: React.KeyboardEvent<HTMLElement>) => {
    if (event.key !== "ArrowLeft" && event.key !== "ArrowRight") return;
    event.preventDefault();
    const step = event.shiftKey ? 32 : 8;
    const next = clampWidth(
      widths.subnav + (event.key === "ArrowLeft" ? -step : step),
      NAV_SUBNAV_MIN,
      NAV_SUBNAV_MAX,
    );
    if (next === widths.subnav) return;
    setWidths({ ...widths, subnav: next });
    document.body.classList.add("nav-key-resizing");
    window.clearTimeout(subnavKeyResizeTimer.current);
    subnavKeyResizeTimer.current = window.setTimeout(() => {
      document.body.classList.remove("nav-key-resizing");
      applyWidths({ ...widths, subnav: next });
    }, 200);
  }; /**   * 分组点击：主菜单恒保持 58px 收起态不展开；多条目分组同步恢复被收起的子菜单；   * 点的就是当前分组时只恢复子菜单、不跳转回首项。   */
  const selectGroup = (group: ShellNavGroup) => {
    if (Date.now() < suppressGroupClickUntil.current) return;
    setActiveGroupKey(group.key);
    if (widths.subnavHidden) {
      applyWidths({ ...widths, subnavHidden: false });
    }
    if (group.key === routeGroupKey) return;
    const first = group.items[0];
    if (first) navigate(first.path);
  };
  const beginSubnavDrag = (event: React.PointerEvent<HTMLElement>) => {
    if (event.button !== 0) return;
    event.preventDefault();
    // WHTEST-1431：指针拖拽接管时先撤销未落盘的键盘微调定时器与列宽过渡类，
    // 否则 200ms 后的落盘回调会用键盘时刻的旧宽度覆写拖拽结果。
    window.clearTimeout(subnavKeyResizeTimer.current);
    document.body.classList.remove("nav-key-resizing");
    const startX = event.clientX;
    const startWidth = widths.subnavHidden ? NAV_SUBNAV_MIN : widths.subnav;
    const layoutRect = layoutRef.current?.getBoundingClientRect();
    const guideTop = layoutRect?.top ?? 0;
    const guideHeight = layoutRect?.height ?? window.innerHeight;
    let current = widths;
    let raw = startWidth;
    document.body.classList.add("is-resizing");
    showDragGuide(
      startX,
      guideTop,
      guideHeight,
      startWidth,
      widths.subnavHidden,
      NAV_SUBNAV_MIN,
      t.dragHintHide,
      event.clientY,
    );
    const onMove = (moveEvent: PointerEvent) => {
      raw = startWidth + (moveEvent.clientX - startX);
      const hidden = raw < NAV_SUBNAV_MIN;
      current = {
        ...current,
        subnavHidden: hidden,
        subnav: hidden
          ? current.subnav
          : clampWidth(raw, NAV_SUBNAV_MIN, NAV_SUBNAV_MAX),
      };
      setWidths(current);
      showDragGuide(
        moveEvent.clientX,
        guideTop,
        guideHeight,
        hidden ? 0 : raw,
        hidden,
        NAV_SUBNAV_MIN,
        t.dragHintHide,
        moveEvent.clientY,
      );
    };
    const finish = () => {
      window.removeEventListener("pointermove", onMove);
      window.removeEventListener("pointerup", finish);
      window.removeEventListener("pointercancel", finish);
      document.body.classList.remove("is-resizing");
      hideDragGuide();
      applyWidths(current);
    };
    window.addEventListener("pointermove", onMove);
    window.addEventListener("pointerup", finish);
    window.addEventListener("pointercancel", finish);
  }; /* ---------- 分组拖拽排序（只换分组顺序，不改条目与选中态） ---------- */
  const finishGroupDrag = () => {
    const drag = groupDrag.current;
    groupDrag.current = null;
    window.removeEventListener("pointermove", onGroupPointerMove);
    window.removeEventListener("pointerup", finishGroupDrag);
    window.removeEventListener("pointercancel", finishGroupDrag);
    document.body.classList.remove("is-nav-dragging");
    setDraggingKey(null);
    setPlaceholderIndex(null);
    if (!drag || !drag.started) return;
    const others = orderedGroups
      .filter((group) => group.key !== drag.key)
      .map((group) => group.key);
    const rawIndex = placeholderIndexRef.current ?? others.length;
    const index = Math.max(0, Math.min(rawIndex, others.length));
    const next = [...others.slice(0, index), drag.key, ...others.slice(index)];
    placeholderIndexRef.current = null;
    setGroupOrder(next);
    writeNavOrder(next, layer);
    suppressGroupClickUntil.current = Date.now() + 300;
  };
  const onGroupPointerMove = (event: PointerEvent) => {
    const drag = groupDrag.current;
    if (!drag) return;
    if (!drag.started) {
      if (Math.abs(event.clientY - drag.startY) < 5) return;
      drag.started = true;
      setPlaceholderHeight(
        groupEls.current.get(drag.key)?.getBoundingClientRect().height ?? 30,
      );
      setDraggingKey(drag.key);
      document.body.classList.add("is-nav-dragging");
    }
    const others = orderedGroups.filter((group) => group.key !== drag.key);
    let index = others.length;
    for (let i = 0; i < others.length; i += 1) {
      const el = groupEls.current.get(others[i].key);
      if (!el) continue;
      const rect = el.getBoundingClientRect();
      if (event.clientY < rect.top + rect.height / 2) {
        index = i;
        break;
      }
    }
    placeholderIndexRef.current = index;
    setPlaceholderIndex(index);
    if (event.cancelable) event.preventDefault();
  };
  const beginGroupDrag = (
    event: React.PointerEvent<HTMLElement>,
    key: string,
  ) => {
    if (event.button !== 0) return;
    groupDrag.current = { key, startY: event.clientY, started: false };
    window.addEventListener("pointermove", onGroupPointerMove);
    window.addEventListener("pointerup", finishGroupDrag);
    window.addEventListener("pointercancel", finishGroupDrag);
  };
  const onGroupKeyDown = (
    event: React.KeyboardEvent<HTMLElement>,
    key: string,
  ) => {
    if (!event.altKey || (event.key !== "ArrowUp" && event.key !== "ArrowDown"))
      return;
    const index = orderedKeys.indexOf(key);
    const target = event.key === "ArrowUp" ? index - 1 : index + 1;
    if (index < 0 || target < 0 || target >= orderedKeys.length) return;
    event.preventDefault();
    const next = [...orderedKeys];
    next.splice(index, 1);
    next.splice(target, 0, key);
    setGroupOrder(next);
    writeNavOrder(next, layer);
    window.requestAnimationFrame(() =>
      groupEls.current.get(key)?.querySelector("button")?.focus(),
    );
  }; /* ---------- 右列条目拖拽排序：位移 ≥5px 才开始，落点按其它条目的中点算，松手落位并持久化 ---------- */
  const finishItemDrag = () => {
    const drag = itemDrag.current;
    itemDrag.current = null;
    window.removeEventListener("pointermove", onItemPointerMove);
    window.removeEventListener("pointerup", finishItemDrag);
    window.removeEventListener("pointercancel", cancelItemDrag);
    document.body.classList.remove("is-subnav-dragging");
    setDraggingItem(null);
    setItemPlaceholderIndex(null); // 拖拽途中分组被切换 / 下线：条目已不属于当前分组，不落位。
    if (!drag || !drag.started || activeGroup?.key !== drag.groupKey) {
      itemPlaceholderIndexRef.current = null;
      return;
    }
    const others = activeItems
      .filter((item) => item.id !== drag.id)
      .map((item) => item.id);
    const rawIndex = itemPlaceholderIndexRef.current ?? others.length;
    const index = Math.max(0, Math.min(rawIndex, others.length));
    itemPlaceholderIndexRef.current = null;
    setItemOrder(drag.groupKey, [
      ...others.slice(0, index),
      drag.id,
      ...others.slice(index),
    ]);
    suppressItemClickUntil.current = Date.now() + 300;
  }; /** 浏览器接管手势（触摸滚动、原生拖放等）时取消：不落位。 */
  const cancelItemDrag = () => {
    itemDrag.current = null;
    itemPlaceholderIndexRef.current = null;
    window.removeEventListener("pointermove", onItemPointerMove);
    window.removeEventListener("pointerup", finishItemDrag);
    window.removeEventListener("pointercancel", cancelItemDrag);
    document.body.classList.remove("is-subnav-dragging");
    setDraggingItem(null);
    setItemPlaceholderIndex(null);
  };
  const onItemPointerMove = (event: PointerEvent) => {
    const drag = itemDrag.current;
    if (!drag || activeGroup?.key !== drag.groupKey) return;
    if (!drag.started) {
      if (Math.abs(event.clientY - drag.startY) < 5) return;
      const el = itemEls.current.get(drag.id);
      const list = subnavListRef.current;
      if (!el || !list) {
        itemDrag.current = null;
        return;
      }
      const rect = el.getBoundingClientRect();
      drag.started = true; // 脱离文档流后以列表为定位基准：top 取列表内容坐标（含滚动偏移），被拖条目像被拿起来一样跟着指针走。
      drag.top = rect.top - list.getBoundingClientRect().top + list.scrollTop;
      drag.height = rect.height;
      setItemPlaceholderHeight(rect.height);
      setDragTop(drag.top);
      setDraggingItem({ id: drag.id, groupKey: drag.groupKey });
      document.body.classList.add("is-subnav-dragging");
    }
    const others = activeItems.filter((item) => item.id !== drag.id);
    let index = others.length;
    for (let i = 0; i < others.length; i += 1) {
      const rect = itemEls.current.get(others[i].id)?.getBoundingClientRect();
      if (rect && event.clientY < rect.top + rect.height / 2) {
        index = i;
        break;
      }
    }
    itemPlaceholderIndexRef.current = index;
    setItemPlaceholderIndex(index);
    const list = subnavListRef.current;
    if (list) {
      // 幽灵夹在列表可视范围内，不越过上下边缘。
      const min = list.scrollTop;
      const max = Math.max(
        min,
        list.scrollTop + list.clientHeight - drag.height,
      );
      setDragTop(
        Math.min(Math.max(drag.top + (event.clientY - drag.startY), min), max),
      );
    }
    if (event.cancelable) event.preventDefault();
  };
  const beginItemDrag = (
    event: React.PointerEvent<HTMLAnchorElement>,
    id: string,
  ) => {
    if (event.button !== 0 || event.pointerType === "touch" || !itemReorderable)
      return;
    itemDrag.current = {
      id,
      groupKey: activeGroup?.key ?? "",
      startY: event.clientY,
      started: false,
      top: 0,
      height: 0,
    };
    window.addEventListener("pointermove", onItemPointerMove);
    window.addEventListener("pointerup", finishItemDrag);
    window.addEventListener("pointercancel", cancelItemDrag);
  }; /** Alt+↑ / Alt+↓ 在所属分组内换序，焦点留在同一条目上。 */
  const onItemKeyDown = (
    event: React.KeyboardEvent<HTMLAnchorElement>,
    id: string,
  ) => {
    if (!event.altKey || (event.key !== "ArrowUp" && event.key !== "ArrowDown"))
      return;
    const ids = activeItems.map((item) => item.id);
    const index = ids.indexOf(id);
    const target = event.key === "ArrowUp" ? index - 1 : index + 1;
    if (!activeGroup || index < 0 || target < 0 || target >= ids.length) return;
    event.preventDefault();
    const next = [...ids];
    next.splice(index, 1);
    next.splice(target, 0, id);
    setItemOrder(activeGroup.key, next); // 重排会移动 DOM 节点导致失焦，下一帧把焦点还给同一条目。
    window.requestAnimationFrame(() => itemEls.current.get(id)?.focus());
  }; /* 右列条目拖拽：被拖条目退出文档流成幽灵，落点由等高的虚线占位块标出 */
  const itemDragActive =
    draggingItem !== null && draggingItem.groupKey === activeGroup?.key;
  const renderedItems =
    itemDragActive && draggingItem
      ? activeItems.filter((item) => item.id !== draggingItem.id)
      : activeItems;
  const ghostItem =
    itemDragActive && draggingItem
      ? (activeItems.find((item) => item.id === draggingItem.id) ?? null)
      : null;
  const itemPlaceholderAt =
    itemDragActive && itemPlaceholderIndex !== null
      ? Math.min(itemPlaceholderIndex, renderedItems.length)
      : -1; /* 右列子菜单内的展示型小节（如系统管理的「运维管理」）：标题插在小节条目当前排序的最前面一条之前、小节条目统一缩进；标题不可点击、不参与顺序记忆 / 高亮 / 命令面板，换序 / 拖拽后仍跟随小节块。 */
  const sectionTitleByItem = new Map<string, string>();
  const indentedItemIds = new Set<string>();
  if (activeGroup?.sections) {
    const ids = renderedItems.map((item) => item.id);
    for (const section of activeGroup.sections) {
      const memberIndexes = section.items
        .map((id) => ids.indexOf(id))
        .filter((index) => index >= 0);
      if (memberIndexes.length > 0) {
        sectionTitleByItem.set(ids[Math.min(...memberIndexes)], section.label);
      }
      for (const id of section.items) indentedItemIds.add(id);
    }
  }
  const renderSubnavItem = (item: ShellNavItem, ghost: boolean) => {
    const selected = item.id === activeRouteId || item.path === activePath;
    return (
      <a
        href={`${APP_BASE}${item.path}`}
        className={`menu-item${selected ? " selected" : ""}${ghost ? " is-dragging" : ""}${indentedItemIds.has(item.id) ? " is-indented" : ""}`}
        style={ghost ? { top: dragTop } : undefined}
        draggable={false}
        data-nav={item.id}
        data-module-plugin={item.pluginId}
        aria-current={selected ? "page" : undefined}
        aria-roledescription={itemReorderable ? t.draggableItemAria : undefined}
        title={item.label}
        ref={(el) => {
          if (el) itemEls.current.set(item.id, el);
          else itemEls.current.delete(item.id);
        }}
        onPointerDown={(ev) => beginItemDrag(ev, item.id)}
        onKeyDown={(ev) => onItemKeyDown(ev, item.id)}
        onClick={(ev) => {
          ev.preventDefault();
          if (Date.now() < suppressItemClickUntil.current) return;
          navigate(item.path);
        }}
      >
        {" "}
        <NavIcon id={item.icon} />{" "}
        <span className="menu-label">{item.label}</span>{" "}
        {item.badge ? (
          <span className="menu-badge">{item.badge}</span>
        ) : null}{" "}
      </a>
    );
  }; /* 拖拽时被拖分组退出文档流，落点由虚线占位块标出（最小可用视觉反馈） */
  const renderedGroups = draggingKey
    ? orderedGroups.filter((group) => group.key !== draggingKey)
    : orderedGroups;
  const placeholderAt =
    draggingKey !== null && placeholderIndex !== null
      ? Math.min(placeholderIndex, renderedGroups.length)
      : -1;
  // API 密钥 / MCP 服务器 / 工具默认权限都收进账号设置弹窗：命令面板条目收进账户组，
  // 指向保留的深链落点——选了就停在当前页并打开弹窗的对应分区（登录即可，不设能力位）。
  const mcpServerRoute = ROUTE_BY_ID["settings-mcp-server"];
  const apiKeysRoute = ROUTE_BY_ID["settings-apikeys"];
  const approvalsRoute = ROUTE_BY_ID["settings-approvals"];
  // 项目层侧栏底部的节点页快捷入口与平台层菜单同门控：页面不可读就不渲染入口。
  const canViewNodes = isVisible(ROUTE_BY_ID.nodes);
  // 底部节点入口的在线状态：仅项目层且入口可见时取数（复用 nodesApi.list 与既有订阅口径，不新增轮询）。
  const nodeStatus = useNodeStatusSummary(layer === "project" && canViewNodes);
  const [nodesStatusOpen, setNodesStatusOpen] = useState(false);
  useEffect(() => {
    // 节点全部离线时收回浮层状态：入口回落为直接跳转，避免重新在线后残留「已打开」状态。
    if (!nodeStatus.online) setNodesStatusOpen(false);
  }, [nodeStatus.online]);
  const paletteItems = orderedGroups.flatMap((group) => {
    const standalone =
      group.items.length === 1 && group.items[0].label === group.label; // 面板顺序与侧栏一致：分组内条目沿用右列的条目顺序。
    return (orderedItemsByGroup.get(group.key) ?? group.items).map((item) => ({
      id: item.id,
      path: item.path,
      label: item.label,
      icon: item.icon,
      groupKey: group.key,
      groupLabel: group.label,
      standalone,
    }));
  });
  if (layer === "platform" && mcpServerRoute) {
    paletteItems.push({
      id: mcpServerRoute.id,
      path: mcpServerRoute.path,
      label: routeLabel(language, mcpServerRoute.id, mcpServerRoute.label),
      icon: mcpServerRoute.navIcon ?? mcpServerRoute.id,
      groupKey: "account",
      groupLabel: t.account,
      standalone: true,
    });
  }
  // API 密钥已收进账号设置弹窗：命令面板条目收进账户组，指向深链落点——选了就停在当前页并打开弹窗的对应分区。
  if (layer === "platform" && apiKeysRoute) {
    paletteItems.push({
      id: apiKeysRoute.id,
      path: apiKeysRoute.path,
      label: routeLabel(language, apiKeysRoute.id, apiKeysRoute.label),
      icon: apiKeysRoute.navIcon ?? apiKeysRoute.id,
      groupKey: "account",
      groupLabel: t.account,
      standalone: true,
    });
  }
  // 工具默认权限已收进账号设置弹窗：命令面板条目同样收进账户组，指向深链落点。
  if (layer === "platform" && approvalsRoute) {
    paletteItems.push({
      id: approvalsRoute.id,
      path: approvalsRoute.path,
      label: routeLabel(language, approvalsRoute.id, approvalsRoute.label),
      icon: approvalsRoute.navIcon ?? approvalsRoute.id,
      groupKey: "account",
      groupLabel: t.account,
      standalone: true,
    });
  }
  // 外观与语言 / 对话形象住进账号设置弹窗：命令面板同样收进账户组，
  // 指向保留下来的两条深链落点——选了就停在当前页并打开弹窗的对应分区。登录即可，不设能力位，两个层都给。
  for (const personalRoute of [ROUTE_BY_ID["settings-appearance"], ROUTE_BY_ID["settings-quickchat"]]) {
    if (!personalRoute) continue;
    paletteItems.push({
      id: personalRoute.id,
      path: personalRoute.path,
      label: routeLabel(language, personalRoute.id, personalRoute.label),
      icon: personalRoute.navIcon ?? personalRoute.id,
      groupKey: "account",
      groupLabel: t.account,
      standalone: true,
    });
  }
  const canOpenChat = isHostRouteEnabled(ROUTE_BY_ID["langgraph-chat"].path);
  // 主题 / 语言是当前账号的个人偏好：账户菜单与命令面板的快捷切换一律写回自己的偏好，不需要任何权限点。
  // 用户操作指引（命令面板「指引」标签 + 快捷命令）：平台层与项目层均按当前权限与所在层过滤。
  const onboardingGuides = filterAvailableOperationGuides(
    can,
    layer,
    projectId,
  );
  const initialAccount = user?.isInitialAccount === true;
  const canUseOnboarding =
    canUseOnboardingForAccount(initialAccount) && onboardingGuides.length > 0;
  const hasFullOnboarding = canUseOnboarding;
  const returnToPlatform =
    layer === "project" ? () => navigate(DEFAULT_ROUTE.path) : undefined;
  const activeCrumbMatch = orderedGroups
    .flatMap((group) => group.items.map((item) => ({ group, item })))
    .find(
      ({ item }) =>
        activePath === item.path || activePath.startsWith(`${item.path}/`),
    );
  const platformGroupLabel =
    activeCrumbMatch &&
    activeCrumbMatch.group.label !== activeCrumbMatch.item.label
      ? activeCrumbMatch.group.label
      : "";
  const platformContextLabel =
    activeCrumbMatch?.item.label ??
    (activeRoute
      ? routeLabel(language, activeRoute.id, activeRoute.label)
      : "");
  const userDisplayName =
    user?.name || composition?.user?.displayName || t.account; // 角色展示用角色名（WHTEST-985）：会话里的 role 是角色 id，只有 admin 保留原有固定文案。
  const userRoleLabel =
    user?.role === "admin" ? t.roleAdmin : user?.roleName || user?.role || "";
  return (
    <main
      className="main-layout app-shell sidebar-collapsed is-menu-compact"
      id="app"
      style={shellStyle}
      data-menu-bar="compact"
      data-language={language}
      data-layer={layer}
    >
      {" "}
      <header className="header">
        {" "}
        <div className="left-section">
          {" "}
          <a
            className="logo"
            href={`${APP_BASE}${DEFAULT_ROUTE.path}`}
            aria-label={t.brandAria}
            title={t.brandAria}
            onClick={(ev) => {
              ev.preventDefault();
              navigate(DEFAULT_ROUTE.path);
            }}
          >
            {" "}
            <img className="logo-icon" src={logoUrl} alt="" />{" "}
          </a>{" "}
          {layer === "platform" ? (
            <div className="header-context">
              {" "}
              <span className="header-brand-name">WHartTest</span>{" "}
              {platformGroupLabel ? (
                <>
                  {" "}
                  <span className="header-crumb-sep" aria-hidden="true">
                    {" "}
                    /{" "}
                  </span>{" "}
                  <span className="header-crumb-group">
                    {platformGroupLabel}
                  </span>{" "}
                </>
              ) : null}{" "}
              {platformContextLabel ? (
                <>
                  {" "}
                  <span className="header-crumb-sep" aria-hidden="true">
                    {" "}
                    /{" "}
                  </span>{" "}
                  <span className="header-crumb-current">
                    {platformContextLabel}
                  </span>{" "}
                </>
              ) : null}{" "}
            </div>
          ) : (
            <div className="header-context">
              {" "}
              <span className="header-brand-name">WHartTest</span>{" "}
            </div>
          )}{" "}
          <ProjectSwitcher
            moduleId={projectModuleId}
            pluginSlug={projectPluginSlug}
            activePluginId={activeProjectPlugin?.pluginId}
          />{" "}
          {/* 版本切换器仅项目层渲染，与项目切换器并排（.left-section 的 14px 间距自动生效）；平台层它自己返回 null。 */}{" "}
          <VersionSwitcher />{" "}
        </div>{" "}
        <div className="header-center">
          {" "}
          <CommandPalette
            items={paletteItems}
            activePath={activePath}
            userId={user?.id}
            layer={layer}
            projectId={projectId}
            onNavigate={(targetPath) => navigate(targetPath)}
            onSelectProject={(target) => {
              const dest = projectPath(target.id, "project-overview");
              if (target.status === "archived") {
                navigate(dest);
                return;
              }
              const fromPath = currentPath();
              void switchProject(
                { id: target.id, name: target.name },
                {
                  stayed: () => currentPath() === fromPath,
                  origin:
                    layerProjectStatus === "ready" && layerProject
                      ? layerProject.id
                      : undefined,
                  go: () => navigate(dest),
                },
              ).then((res) => {
                if (
                  res.outcome === "failed" &&
                  !res.moved &&
                  res.error instanceof ApiError &&
                  res.error.code === "project_archived"
                ) {
                  navigate(dest);
                }
              });
            }}
            onOpenSession={
              canOpenChat
                ? (sessionId) => {
                    // WHTEST-2576：命令面板选会话（含「最近会话」）与插件 AI 生成落同一个右侧对话抽屉，
                    // 不再跳全屏对话页；抽屉不可用（未启用 / 配置未就绪 / 已在完整对话页）保持原跳页回退。
                    openChatSessionPanel(
                      quickChatCtrl.visible,
                      quickChatCtrl.focusSession,
                      sessionId,
                      () => {
                        rememberChatReturnPath(currentPath());
                        navigate(
                          `${ROUTE_BY_ID["langgraph-chat"].path}?session=${encodeURIComponent(sessionId)}`,
                        );
                      },
                    );
                  }
                : undefined
            }
            onChangePassword={() => requestPersonalSettings("password")}
            onOpenOnboarding={
              canUseOnboarding ? requestOnboardingHub : undefined
            }
            onboardingGuideIds={
              canUseOnboarding
                ? onboardingGuides.map((guide) => guide.id)
                : undefined
            }
            onStartFullOnboarding={
              hasFullOnboarding ? requestOnboardingFullGuide : undefined
            }
            onStartOnboardingGuide={
              canUseOnboarding ? requestOnboardingGuide : undefined
            }
            onOpenChat={
              canOpenChat
                ? () => {
                    rememberChatReturnPath(currentPath());
                    navigate(ROUTE_BY_ID["langgraph-chat"].path);
                  }
                : undefined
            }
            onOpenQuickChat={
              quickChatCtrl.visible
                ? () => quickChatCtrl.setPanelOpen(true)
                : undefined
            }
            onAskQuickChat={
              quickChatCtrl.visible
                ? (prompt) => quickChatCtrl.openWithPrompt(prompt)
                : undefined
            }
            onReturnPlatform={returnToPlatform}
            onRefreshComposition={() => void refreshComposition()}
          />
          <QuickChatTopbarTrigger ctrl={quickChatCtrl} />
        </div>
        <div className="header-right">
          <div className="user-info">
           
            <a
              className="header-external-link"
              href={OFFICIAL_SITE_URL}
              target="_blank"
              rel="noopener noreferrer"
              aria-label={t.officialSite}
              title={t.officialSite}
            >
              <GlobalOutlined />
            </a>
            <a
              className="header-external-link"
              href={GITHUB_URL}
              target="_blank"
              rel="noopener noreferrer"
              aria-label="GitHub"
              title="GitHub"
            >
              <GithubOutlined />
            </a>
            <NotificationCenter />
            <UserMenu
              userId={user?.id}
              displayName={userDisplayName}
              roleLabel={userRoleLabel}
              email={user?.email}
              avatarUrl={user?.avatarUrl}
              avatarSeed={user?.avatarSeed}
              themeMode={mode}
              language={language}
              version={productVersion}
              copy={{
                menuAriaLabel: t.accountMenuAria,
                themeLabel: t.themeLabel,
                themeLight: t.themeLight,
                themeDark: t.themeDark,
                languageLabel: t.languageLabel,
                langZhShort: t.langZhShort,
                langEnShort: t.langEnShort,
                accountSettings: t.accountSettings,
                aboutProduct: t.aboutProduct,
                logout: t.logout,
              }}
              onSelectTheme={(nextMode) => setThemeChoice(nextMode)}
              onSelectLanguage={(nextLang) => setLanguage(nextLang)}
              onOpenAccountSettings={() => requestPersonalSettings("appearance")}
              onOpenAbout={() => setAboutOpen(true)}
              onLogout={() => setLogoutConfirmOpen(true)}
            />{" "}
            {/* 账号设置是居中的模态弹窗（AppDialog），打开 / 收起走 personalSettings 的请求通道。 */}
            <PersonalSettingsDialog />{" "}
          </div>{" "}
        </div>{" "}
      </header>{" "}
      <div
        className={`inner-layout${subnavHidden ? " subnav-hidden" : ""}`}
        ref={layoutRef}
      >
        {" "}
        <aside className="sider" data-nav-drag="custom">
          {" "}
          <nav className="menu" aria-label={t.navAria}>
            {" "}
            <AppMenu variant="nav">
              {" "}
              {renderedGroups.map((group, index) => {
                const groupActive = group.key === activeGroupViewKey;
                const groupHasSubnav =
                  !isStandalonePage &&
                  (group.items.length > 1 || Boolean(group.alwaysShowSubnav));
                const controlsRenderedSubnav =
                  groupActive && groupHasSubnav && !subnavHidden;
                const prevGroup = index > 0 ? renderedGroups[index - 1] : null;
                const showTierDivider =
                  isDefaultGroupOrder &&
                  draggingKey === null &&
                  prevGroup !== null &&
                  prevGroup.tier !== group.tier;
                return (
                  <React.Fragment key={group.key}>
                    {" "}
                    {showTierDivider ? (
                      <div
                        className="menu-tier-divider"
                        role="separator"
                        aria-hidden="true"
                      />
                    ) : null}{" "}
                    {index === placeholderAt ? (
                      <div
                        className="menu-section-placeholder"
                        style={{ height: placeholderHeight }}
                        aria-hidden="true"
                      />
                    ) : null}{" "}
                    <div
                      className={`menu-section${groupActive ? " is-active" : ""}${group.key === draggingKey ? " is-dragging" : ""}`}
                      data-section={group.key}
                      ref={(el) => {
                        if (el) groupEls.current.set(group.key, el);
                        else groupEls.current.delete(group.key);
                      }}
                    >
                      <div
                        className="menu-section-head"
                        data-nav-group={group.key}
                        aria-controls={
                          controlsRenderedSubnav ? "shellSubnav" : undefined
                        }
                        aria-expanded={
                          groupActive && groupHasSubnav
                            ? !subnavHidden
                            : undefined
                        }
                        aria-current={groupActive ? "true" : undefined}
                        aria-roledescription={t.draggableGroupAria}
                        title={group.label}
                        onPointerDown={(ev) => beginGroupDrag(ev, group.key)}
                        onKeyDown={(ev) => onGroupKeyDown(ev, group.key)}
                        onClick={() => selectGroup(group)}
                      >
                        <NavIcon id={group.icon} />
                        <span className="menu-section-label">
                          {group.shortLabel}
                        </span>
                      </div>
                    </div>
                  </React.Fragment>
                );
              })}{" "}
              {placeholderAt === renderedGroups.length ? (
                <div
                  className="menu-section-placeholder"
                  style={{ height: placeholderHeight }}
                  aria-hidden="true"
                />
              ) : null}{" "}
            </AppMenu>{" "}
          </nav>{" "}
          {layer === "project" ? (
            <div className="sider-footer">
              {" "}
              {/* 项目层底部先给节点页图标入口（按平台层同一路由能力位显隐），其下才是平台层返回。 */}{" "}
              {canViewNodes && nodeStatus.online ? (
                /* 有在线节点：亮绿点，点击弹节点状态浮层（不跳页）；「管理节点」入口在浮层内跳节点页。 */
                <NodeStatusPopover
                  open={nodesStatusOpen}
                  onOpenChange={setNodesStatusOpen}
                  summary={nodeStatus}
                  copy={{
                    summary: t.nodesStatusSummary,
                    online: t.nodesStatusOnline,
                    offline: t.nodesStatusOffline,
                    manage: t.manageNodes,
                  }}
                  onManage={() => {
                    setNodesStatusOpen(false);
                    navigate(ROUTE_BY_ID.nodes.path);
                  }}
                >
                  <a
                    className="layer-back layer-back--icon"
                    href={`${APP_BASE}${ROUTE_BY_ID.nodes.path}`}
                    aria-label={t.nodesStatusAria(nodeStatus.onlineCount)}
                    title={t.nodesOnlineTitle(nodeStatus.onlineCount)}
                    onClick={(ev) => {
                      ev.preventDefault();
                    }}
                  >
                    {" "}
                    <NavIcon id="project-nodes" />{" "}
                    <span className="nodes-online-dot" aria-hidden="true" />{" "}
                  </a>
                </NodeStatusPopover>
              ) : canViewNodes ? (
                /* 无在线节点：保持既有直接跳转行为不变。 */
                <Tooltip title={t.returnToNodes} placement="right" arrow={false}>
                  <a
                    className="layer-back layer-back--icon"
                    href={`${APP_BASE}${ROUTE_BY_ID.nodes.path}`}
                    aria-label={t.returnToNodes}
                    onClick={(ev) => {
                      ev.preventDefault();
                      navigate(ROUTE_BY_ID.nodes.path);
                    }}
                  >
                    {" "}
                    <NavIcon id="project-nodes" />{" "}
                  </a>
                </Tooltip>
              ) : null}{" "}
              {/* 层级入口放在侧栏底部：项目层提供「平台层」返回，平台层不渲染。 */}{" "}
              <Tooltip title={t.returnToPlatform} placement="right" arrow={false}>
                <a
                  className="layer-back"
                  href={`${APP_BASE}${PROJECTS_PATH}`}
                  aria-label={t.returnToPlatform}
                  onClick={(ev) => {
                    ev.preventDefault();
                    navigate(PROJECTS_PATH);
                  }}
                >
                  {" "}
                  <svg
                    className="ic"
                    viewBox="0 0 24 24"
                    aria-hidden="true"
                    focusable="false"
                  >
                    {" "}
                    <polygon points="12 2 2 7 12 12 22 7 12 2" />{" "}
                    <polyline points="2 17 12 22 22 17" />{" "}
                    <polyline points="2 12 12 17 22 12" />{" "}
                  </svg>{" "}
                  <span className="layer-back-label">{t.platformLayer}</span>{" "}
                </a>
              </Tooltip>{" "}
            </div>
          ) : (
            <div
              className="sider-footer sider-footer--watermark"
              aria-hidden="true"
            >
              {" "}
              {/* 平台层侧栏底部品牌水印：仅平台层展示，项目层不渲染。 */}{" "}
              <div className="sider-watermark">
                {" "}
                <svg
                  className="sider-watermark-logo"
                  width="19"
                  height="20"
                  viewBox="0 0 100.55 107.54"
                  fill="currentColor"
                  aria-hidden="true"
                  focusable="false"
                >
                  {" "}
                  <path
                    fillRule="evenodd"
                    d="M90.93,58.25c-.8-1.36-1.24-2.91-1.27-4.49,0-2.93,1.27-4.49,1.27-4.49,0,0,7.16-8.11,7.88-9.15,1.93-2.47,2.27-5.82.9-8.63-.5-1.17-7.07-12.42-7.07-12.42-.9-1.33-2.16-2.38-3.63-3.02-1.49-.58-3.12-.72-4.69-.41-1.3.21-8.92,2.39-10.54,2.86,0,0-2.61.58-5.54-1.38-1.06-.71-1.88-1.73-2.34-2.93,0,0-2.64-8-3.15-9.15-.59-1.39-1.53-2.61-2.73-3.53-1.23-.87-2.67-1.4-4.17-1.52h-13.77c-1.5.13-2.93.65-4.16,1.52-1.2.92-2.14,2.14-2.73,3.54-.52,1.14-3.16,9.15-3.16,9.15-.25.63-.6,1.22-1.04,1.73l27.89,18.55c5.68,3.78,9.15,10.36,9.29,17.6.14,7.28-3.1,14.03-8.66,18.06l-29.03,21.01c.58.69,1.1,1.42,1.55,2.19,0,0,2.64,8,3.15,9.15.59,1.39,1.53,2.61,2.73,3.53h0c1.23.87,2.67,1.39,4.16,1.52h13.78c1.5-.13,2.93-.65,4.16-1.52,1.21-.92,2.15-2.14,2.73-3.54.52-1.14,3.16-9.15,3.16-9.15,0,0,1.29-2.21,2.34-2.93,2.08-1.38,4.17-1.68,5.53-1.38,0,0,9.24,2.65,10.54,2.85,1.57.31,3.19.17,4.69-.4,1.47-.65,2.73-1.69,3.64-3.02l7.06-12.42c1.38-2.81,1.03-6.16-.9-8.63-.72-1.04-6.83-7.95-7.88-9.15Z"
                  />{" "}
                  <path
                    fillRule="evenodd"
                    d="M51.06,46.61c4.12,2.74,4.22,9.93.19,12.85l-42.16,30.51c-.88.66-1.95,1.03-3.05,1.04-3.15,0-6.04-3.08-6.04-7.4V25.07c0-4.3,2.88-7.4,6.03-7.4,1.03,0,2.02.32,2.87.91l42.16,28.03Z"
                  />{" "}
                  <path
                    fillRule="evenodd"
                    d="M89.01,91.47c1.47-.65,2.73-1.69,3.64-3.02l7.06-12.42c1.38-2.81,1.03-6.16-.9-8.63-.72-1.04-6.83-7.95-7.88-9.15-.8-1.36-1.24-2.91-1.27-4.49,0-2.8,1.16-4.34,1.26-4.47-2.55,2.54-6.3,5.86-11.27,9.17-12.17,8.1-20.33,12.1-20.33,12.1l-28.7,20.76c.52.63.99,1.3,1.41,2.01,0,0,2.64,8,3.15,9.15.59,1.39,1.53,2.61,2.73,3.53h0c1.23.87,2.67,1.39,4.16,1.52h13.78c1.5-.13,2.93-.65,4.16-1.52,1.21-.92,2.15-2.14,2.73-3.54.52-1.14,3.16-9.15,3.16-9.15,0,0,1.29-2.21,2.34-2.93,2.08-1.38,4.17-1.68,5.53-1.38,0,0,9.24,2.65,10.54,2.85,1.57.31,3.19.17,4.69-.4Z"
                  />{" "}
                  <path
                    fillRule="evenodd"
                    d="M51.06,46.61l-7.34-4.88C20.88,44.71,2.85,63,.31,85.98c.83,3.03,3.19,5.03,5.72,5.03,1.1-.01,2.17-.37,3.05-1.04l42.16-30.51c4.03-2.92,3.93-10.12-.19-12.85Z"
                  />{" "}
                </svg>{" "}
              </div>{" "}
            </div>
          )}
        </aside>{" "}
        <div
          className={`workspace-surface${subnavHidden ? " is-subnav-hidden" : ""}`}
        >
          {" "}
          {!subnavHidden ? (
            <nav
              className="subnav"
              id="shellSubnav"
              aria-label={t.subnavAria}
              data-subnav-group={activeGroupViewKey ?? undefined}
            >
              {" "}
              <div className="subnav-head">
                {" "}
                <span className="subnav-title">{activeGroup?.label}</span>{" "}
                <Button
                  ref={subnavCollapseBtnRef}
                  className="subnav-collapse-btn"
                  type="text"
                  onClick={hideSubnav}
                  aria-label={t.collapseSubnav}
                  title={t.collapseSubnav}
                >
                  <SidebarToggleIcon collapsed={false} />
                </Button>
              </div>
              <div
                className="subnav-list"
                ref={subnavListRef}
                data-subnav-reorderable={itemReorderable ? "true" : undefined}
              >
                <AppMenu variant="nav">
                  {renderedItems.map((item, index) => (
                    <React.Fragment key={item.id}>
                      {index === itemPlaceholderAt ? (
                        <div
                          className="subnav-item-placeholder"
                          style={{ height: itemPlaceholderHeight }}
                          aria-hidden="true"
                        />
                      ) : null}
                      {sectionTitleByItem.has(item.id) ? (
                        <div className="subnav-section-title">
                          {groupLabel(
                            language,
                            sectionTitleByItem.get(item.id) ?? "",
                          )}
                        </div>
                      ) : null}
                      {renderSubnavItem(item, false)}
                    </React.Fragment>
                  ))}
                  {itemPlaceholderAt === renderedItems.length ? (
                    <div
                      className="subnav-item-placeholder"
                      style={{ height: itemPlaceholderHeight }}
                      aria-hidden="true"
                    />
                  ) : null}{" "}
                  {/* 被拖条目脱离文档流半透明地跟着指针走（top 由 onItemPointerMove 写入），落点由占位块标出 */}{" "}
                  {ghostItem ? renderSubnavItem(ghostItem, true) : null}{" "}
                </AppMenu>{" "}
              </div>{" "}
            </nav>
          ) : null}{" "}
          {!subnavHidden ? (
            <div
              className="nav-resizer nav-resizer--subnav"
              role="separator"
              aria-orientation="vertical"
              tabIndex={0}
              aria-label={t.resizeSubnav}
              title={t.resizeSubnav}
              onPointerDown={beginSubnavDrag}
              onDoubleClick={resetSubnavWidth}
              onKeyDown={onSubnavResizerKeyDown}
            />
          ) : hasSubnav ? (
            <Button
              ref={subnavExpandBtnRef}
              className="subnav-edge-expand"
              htmlType="button"
              onClick={showSubnav}
              aria-label={t.expandSubnav}
              title={t.expandSubnav}
            >
              <ChevronsRight size={15} />
            </Button>
          ) : null}{" "}
          <section className="content">
            {" "}
            <QuickChatPanelProvider ctrl={quickChatCtrl}>
              <ProjectGate>{children}</ProjectGate>
            </QuickChatPanelProvider>{" "}
          </section>{" "}
        </div>{" "}
      </div>{" "}
      <QuickChatFloatingHost
        ctrl={quickChatCtrl}
        currentRouteId={activeRouteId || "projects"}
        onOpenFullChat={(sessionId, modelId, pluginBuilderMode, nodeId) => {
          rememberChatReturnPath(currentPath());
          const params = new URLSearchParams();
          if (sessionId) params.set("session", sessionId);
          if (modelId) params.set("model", modelId);
          if (nodeId) params.set("nodeId", nodeId);
          if (pluginBuilderMode) {
            params.set("pluginBuilder", "1");
          }
          const qs = params.toString();
          const base = ROUTE_BY_ID["langgraph-chat"].path;
          navigate(qs ? `${base}?${qs}` : base);
        }}
      />{" "}
      <OnboardingGuide
        key={user?.id ?? ""}
        layer={layer}
        path={activePath}
        projectId={projectId}
        initialAccount={initialAccount}
        onOpenQuickChat={
          quickChatCtrl.visible
            ? () => quickChatCtrl.setPanelOpen(true)
            : undefined
        }
        onFillQuickChatDraft={
          quickChatCtrl.visible
            ? (prompt) => quickChatCtrl.openWithDraft(prompt)
            : undefined
        }
      />
      <AppDialog
        open={aboutOpen}
        onClose={() => setAboutOpen(false)}
        size="sm"
        title={t.aboutProduct}
        footer={
          <>
            {" "}
            <Button
              htmlType="button"
              className="btn btn-primary"
              onClick={() => setAboutOpen(false)}
              type="primary"
            >
              {" "}
              {t.close}{" "}
            </Button>{" "}
          </>
        }
      >
        {" "}
        <div className="um-dialog-head">
          {" "}
          <img className="um-dialog-logo" src={logoUrl} alt="" />{" "}
          <div className="um-dialog-meta">
            {" "}
            <div className="um-dialog-title-row">
              {" "}
              <span className="um-dialog-name">WHartTest</span>{" "}
              <span className="um-role-badge">{productVersion}</span>{" "}
            </div>{" "}
            <span className="um-dialog-sub">{t.aboutSummary}</span>{" "}
          </div>{" "}
        </div>{" "}
        <dl className="um-dialog-dl">
          {" "}
          <dt>{t.aboutVersionLabel}</dt>{" "}
          <dd className="um-dialog-mono">{productVersion}</dd>{" "}
        </dl>{" "}
      </AppDialog>{" "}
      <AppDialog
        open={logoutConfirmOpen}
        onClose={() => setLogoutConfirmOpen(false)}
        busy={logoutBusy}
        size="sm"
        title={t.logout}
        footer={
          <>
            {" "}
            <Button
              htmlType="button"
              className="btn"
              data-autofocus
              disabled={logoutBusy}
              onClick={() => setLogoutConfirmOpen(false)}
            >
              {" "}
              {t.cancel}{" "}
            </Button>{" "}
            <Button
              htmlType="button"
              className="btn btn-danger"
              disabled={logoutBusy}
              onClick={() => void confirmLogout()}
              danger
            >
              {" "}
              {t.logout}{" "}
            </Button>{" "}
          </>
        }
      >
        {" "}
        <p className="um-logout-desc">{t.logoutConfirmDesc}</p>{" "}
      </AppDialog>{" "}
    </main>
  );
}
