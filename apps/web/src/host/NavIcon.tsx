import type { ComponentType } from 'react';
import {
  IconAdjustments,
  IconAdjustmentsFilled,
  IconAffiliate,
  IconBell,
  IconBolt,
  IconBuildings,
  IconChartLine,
  IconCheckbox,
  IconCircle,
  IconDatabase,
  IconClipboardCheck,
  IconDeviceDesktop,
  IconDeviceDesktopFilled,
  IconFileText,
  IconFileTextFilled,
  IconFolderCode,
  IconFolderFilled,
  IconGitBranch,
  IconKey,
  IconKeyboard,
  IconLayoutDashboard,
  IconLayoutDashboardFilled,
  IconLayoutGrid,
  IconListCheckFilled,
  IconListDetails,
  IconMessage2Filled,
  IconMicrophone,
  IconMicrophoneFilled,
  IconPackage,
  IconPackageFilled,
  IconPalette,
  IconPlug,
  IconRotate2,
  IconServer,
  IconShieldLock,
  IconSitemap,
  IconSparkles,
  IconSparklesFilled,
  IconStack3,
  IconUserFilled,
  IconUsers,
  IconWorld,
  type IconProps,
} from '@tabler/icons-react';

/** 官方 Tabler 图标组件（@tabler/icons-react）；线性键统一 1.75 描边，面型键用 filled 变体。 */
type NavGlyph = ComponentType<IconProps>;

/**
 * Tabler filled：sparkles。星形本身留白多，整体放大 1.22 倍与其他面型图标光学尺寸对齐
 * （延续 2026-12-08 D25 落地的既有校准）。
 */
const SparklesGlyph: NavGlyph = ({ style, ...props }) => (
  <IconSparklesFilled
    {...props}
    style={{ ...style, transform: 'scale(1.22)', transformOrigin: 'center' }}
  />
);

/**
 * 宿主侧栏图标（紧凑 / 收起态只显示图标）。统一 24×24 viewBox（官方组件内建）；
 * 一级导航类目图标为 Tabler filled 面型（2026-12-04 用户确认、2026-12-08 D25 裁决），
 * 二级菜单 / 设置组与无面型字形的键（plug、monitor）保留线性描边；尺寸由 .menu-icon 控制。
 * 图标名与 https://tabler.io/icons 一致：filled 变体即站上面型的官方组件。
 */
const ICONS: Record<string, NavGlyph> = {
  /* 概览（仪表盘）：Tabler filled layout-dashboard 实心四宫格，与项目概览同族同光学尺寸。 */
  dashboard: IconLayoutDashboardFilled,
  gauge: IconLayoutDashboardFilled,
  /* Tabler filled：folder */
  projects: IconFolderFilled,
  /* Tabler filled：message-2（带文本线的对话气泡） */
  'langgraph-chat': IconMessage2Filled,
  /* Tabler filled：package */
  'plugin-market': IconPackageFilled,
  /* 设置组二级菜单图标：保持线性描边（面型统一仅针对一级导航，2026-12-04 用户确认）。 */
  'settings-users': IconUsers,
  'settings-orgs': IconBuildings,
  'settings-roles': IconShieldLock,
  /* 与项目层「凭据配置」同一把钥匙：一个管平台访问令牌，一个管项目凭据 */
  'settings-apikeys': IconKey,
  'settings-models': IconKeyboard,
  'settings-mcp': IconAffiliate,
  'settings-mcp-server': IconServer,
  'settings-skills': IconSparkles,
  'settings-approvals': IconCheckbox,
  'settings-sops': IconSitemap,
  'settings-quickchat': IconBolt,
  'settings-appearance': IconPalette,
  'settings-storage': IconDatabase,
  'settings-runtime': IconStack3,
  /* 命令面板「刷新权限」动作复用的旋转箭头（原为已下线的版本更新菜单字形）。 */
  refresh: IconRotate2,
  'security-oplogs': IconListDetails,
  'security-llmlogs': IconChartLine,
  /* Tabler：bell（通知管理在系统管理子菜单内，随二级菜单保持线性） */
  notifications: IconBell,
  /* 项目层导航按用户裁决改用线性字形；平台层一级导航仍保持 filled。
     project-overview 与 project-config 分别是项目层「概览」「配置」分组图标；
     平台层 settings 分组继续复用 filled sliders。 */
  'project-config': IconAdjustments,
  'project-overview': IconLayoutDashboard,
  'project-mic': IconMicrophone,
  'project-nodes': IconDeviceDesktop,
  'project-versions': IconGitBranch,
  'project-repos': IconFolderCode,
  'project-secrets': IconKey,
  /* 「项目配置」下按能力位显隐的条目，各复用一个平台层已有字形：基本信息 = 文档（file-text）、
      成员管理 = 成员（users）；策略配置四个子页 = 审批勾（checkbox）/ 插件插头（plug）/
      星芒（sparkles）/ 全球（world），与平台层工具默认权限、插件市场、智能中心、环境的字形同源；
      旧 /policy 单页（深链重定向，不进侧栏）保留权限盾。 */
  'project-environments': IconWorld,
  'project-settings': IconFileText,
  'project-members': IconUsers,
  'project-policy-tools': IconCheckbox,
  'project-policy-plugins': IconPlug,
  'project-policy-models': IconSparkles,
  'project-policy-outbound': IconWorld,
  'project-policy': IconShieldLock,
  /* Tabler filled：device-desktop */
  nodes: IconDeviceDesktopFilled,
  /* Tabler filled：microphone */
  mic: IconMicrophoneFilled,
  /* 预置测试插件声明的菜单图标：list-checks（带勾选的清单，测试用例，Tabler filled 面型）、
     plug（插头，接口测试）、monitor（显示器，UI 自动化）——后两者官方无面型字形，保留线性描边。 */
  'list-checks': IconListCheckFilled,
  plug: IconPlug,
  monitor: IconDeviceDesktop,
  /* 分组主菜单图标（与原型 PLATFORM_NAV[].icon 对应：grid / package / sparkles / users / sliders） */
  grid: IconLayoutGrid,
  package: IconPackage,
  sparkles: SparklesGlyph,
  /* Tabler filled：user */
  users: IconUserFilled,
  /* Tabler filled：adjustments */
  sliders: IconAdjustmentsFilled,
  /* Tabler filled：file-text */
  'file-text': IconFileTextFilled,
  'clipboard-check': IconClipboardCheck,
  __default: IconCircle,
};

export function NavIcon({ id }: { id: string }) {
  const Glyph = ICONS[id] ?? ICONS.__default;
  return (
    <Glyph
      className="menu-icon"
      strokeWidth={1.75}
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
      focusable={false}
    />
  );
}
