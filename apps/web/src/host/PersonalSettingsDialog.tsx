/**
 * 账号设置弹窗（右上角头像菜单 →「账号设置」）：居中的模态弹窗，左边一列分区菜单，右边是所选分区的
 * 设置内容，分区的保存 / 刷新等动作放弹窗底部——
 * - 外观与语言：主题 / 界面语言 / 日期格式 / 界面密度（按账号存的服务端偏好）；
 * - 对话形象：快捷对话的入口位置与形象（当前账号的快捷对话配置）；
 * - 通知设置：个人提醒方式与订阅（本人收哪些通知）；
 * - 修改密码：当前账号自助改密（登录即可）；
 * - API 密钥 / MCP 服务器 / 工具默认权限：原独立页面与账户菜单条目收编进来的个人资源分区，
 *   登录即可（不设权限点）；MCP 服务器分区内部的服务启停与对外工具开关是全局配置，
 *   由分区自己按 ai.mcp.view / ai.mcp.edit 显隐。
 * 所有分区都只属于当前登录账号；平台级的设置不在这里
 * （通知管理的通道 / 策略 / 发送记录仍在「系统管理」子菜单）。
 *
 * 弹窗基座是 AppDialog（拖动 / 最大化 / Esc / 点遮罩关闭 / 焦点归位都由它管）；打开 / 收起走
 * personalSettings 的请求通道（头像菜单、命令面板、旧页面深链、新手指引都从那里进来）。
 *
 * 分区本体按需加载：对话形象带着千行的形象编辑器，管理类分区也各自带表格与弹窗，
 * 没打开账号设置的人不必为它们付出首屏代价（个人偏好四区在壳层空闲时预取，管理三区首次点开才拉）。
 * 收起与切走分区前先问对话形象一句——它有未保存的改动时要弹「离开」确认。
 */
import { Component, lazy, Suspense, useCallback, useEffect, useRef, useState } from 'react';
import type { ErrorInfo, ReactNode } from 'react';
import { Button } from 'antd';
import { Bell, KeyRound, KeySquare, Palette, Server, ShieldCheck, Zap } from 'lucide-react';
import { AppIcon, AppMenu } from '../components';
import { toRoutePath, useLocationPath } from '../router';
import { ROUTE_BY_ID, ROUTE_BY_PATH } from '../routes';
import { AppDialog } from './AppDialog';
import { routeLabel, type Language } from './i18n';
import {
  notifyPersonalSettingsClosed,
  notifyPersonalSettingsOpened,
  personalSettingsSectionOfRoute,
  subscribePersonalSettings,
  type PersonalSettingsSection,
} from './personalSettings';
import { useTheme } from './ThemeProvider';
import type { QuickChatLeaveGuard } from '../pages/settings/panes/quickchat/QuickChatPane';
import { getChatReturnPath } from '../pages/chat/chatReturnTarget';
import './PersonalSettingsDialog.css';

const AppearancePane = lazy(() =>
  import('../pages/settings/panes/appearance/AppearancePane').then((module) => ({
    default: module.AppearancePane,
  })),
);
const QuickChatPane = lazy(() =>
  import('../pages/settings/panes/quickchat/QuickChatPane').then((module) => ({
    default: module.QuickChatPane,
  })),
);
const NotificationSettingsPanel = lazy(() =>
  import('./NotificationSettingsPanel').then((module) => ({
    default: module.NotificationSettingsPanel,
  })),
);
const PasswordPane = lazy(() =>
  import('../pages/personal-settings/PasswordPane').then((module) => ({
    default: module.PasswordPane,
  })),
);
const ApiKeyManagementPane = lazy(() =>
  import('../pages/settings/panes/apikeys/ApiKeyManagementPane').then((module) => ({
    default: module.ApiKeyManagementPane,
  })),
);
const McpServerPane = lazy(() =>
  import('../pages/settings/panes/mcp/McpServerPane').then((module) => ({
    default: module.McpServerPane,
  })),
);
const ToolApprovalPane = lazy(() =>
  import('../pages/settings/panes/approvals/ToolApprovalPane').then((module) => ({
    default: module.ToolApprovalPane,
  })),
);

interface SectionBoundaryProps {
  children: ReactNode;
  fallback: ReactNode;
}

/**
 * 分区本体的错误边界。分区按需加载：页面开着的时候平台发了新版本，旧页面要的分区文件可能已经不在（404），
 * 或者分区自己渲染时抛了错——只让这一格显示「加载失败」，不把整个弹窗拖成白屏。
 * 加载失败的分区模块没法原地重试（浏览器已缓存那次失败），所以出口是刷新页面。
 */
class PersonalSettingsSectionBoundary extends Component<SectionBoundaryProps, { failed: boolean }> {
  state = { failed: false };

  static getDerivedStateFromError(): { failed: boolean } {
    return { failed: true };
  }

  componentDidCatch(error: Error, info: ErrorInfo): void {
    console.error('[account-settings] 分区加载 / 渲染失败', error, info.componentStack);
  }

  render(): ReactNode {
    return this.state.failed ? this.props.fallback : this.props.children;
  }
}

/** 空闲时预取个人偏好四区（轻量、登录即可用）：等用户真的点开账号设置时不必再看「加载中」。
 *  管理类三区（API 密钥 / MCP 服务器 / 工具默认权限）按能力位显隐且体积大，首次点开才拉。 */
export function preloadPersonalSettingsSections(): void {
  void import('../pages/settings/panes/appearance/AppearancePane');
  void import('../pages/settings/panes/quickchat/QuickChatPane');
  void import('./NotificationSettingsPanel');
  void import('../pages/personal-settings/PasswordPane');
}

/**
 * 壳层眼里的当前地址。账号设置的深链落点（/settings/appearance、/settings/quickchat、
 * /settings/apikeys、/settings/mcp-server、/settings/approvals）不是页面：
 * 命中时按「进来前那一页」算——侧栏高亮、子菜单、层（平台 / 项目）都不为它跳一下；
 * 落点组件随后把地址换回那一页并打开账号设置弹窗（见 pages/personal-settings/PersonalSettingsEntry.tsx）。
 */
export function useShellPath(): string {
  const rawPath = useLocationPath();
  const route = ROUTE_BY_PATH[toRoutePath(rawPath)];
  return route && personalSettingsSectionOfRoute(route.id) ? getChatReturnPath() : rawPath;
}

const SECTION_ORDER: readonly PersonalSettingsSection[] = [
  'appearance',
  'quickchat',
  'notifications',
  'password',
  'apikeys',
  'mcpserver',
  'approvals',
];

/** 有页面路由的分区：分区名沿用路由标签（zh 原文 / en ROUTE_LABELS_EN），单一来源。 */
const SECTION_ROUTE_IDS: Readonly<Partial<Record<PersonalSettingsSection, string>>> = {
  appearance: 'settings-appearance',
  quickchat: 'settings-quickchat',
  apikeys: 'settings-apikeys',
  mcpserver: 'settings-mcp-server',
  approvals: 'settings-approvals',
};

interface DialogCopy {
  title: string;
  menuAria: string;
  loading: string;
  /** 分区本体加载 / 渲染失败时的提示与出口（刷新页面）。 */
  loadFailed: string;
  reload: string;
  /** 左侧菜单里无页面路由的分区名：修改密码；通知设置英文取短词，免得在菜单列里被截成省略号。 */
  passwordLabel: string;
  notificationsLabel: string;
}

const COPY: Record<Language, DialogCopy> = {
  zh: {
    title: '账号设置',
    menuAria: '账号设置分区',
    loading: '加载中…',
    loadFailed: '这一项设置加载失败，请刷新页面后重试',
    reload: '刷新页面',
    passwordLabel: '修改密码',
    notificationsLabel: '通知设置',
  },
  en: {
    title: 'Account settings',
    menuAria: 'Account settings sections',
    loading: 'Loading…',
    loadFailed: 'Could not load this section. Reload the page and try again.',
    reload: 'Reload page',
    passwordLabel: 'Password',
    notificationsLabel: 'Notifications',
  },
};

function sectionLabel(section: PersonalSettingsSection, language: Language): string {
  if (section === 'notifications') return COPY[language].notificationsLabel;
  if (section === 'password') return COPY[language].passwordLabel;
  const routeId = SECTION_ROUTE_IDS[section];
  const route = routeId ? ROUTE_BY_ID[routeId] : undefined;
  return route ? routeLabel(language, route.id, route.label) : section;
}

function sectionIcon(section: PersonalSettingsSection) {
  if (section === 'appearance') return Palette;
  if (section === 'quickchat') return Zap;
  if (section === 'password') return KeyRound;
  if (section === 'apikeys') return KeySquare;
  if (section === 'mcpserver') return Server;
  if (section === 'approvals') return ShieldCheck;
  return Bell;
}

export function PersonalSettingsDialog() {
  const { language } = useTheme();
  const copy = COPY[language];
  const path = useLocationPath();
  const [open, setOpen] = useState(false);
  const [section, setSection] = useState<PersonalSettingsSection>('appearance');
  /** 对话形象分区交上来的「有未保存改动先问一句」句柄；没有未保存改动时它是 null。 */
  const leaveGuardRef = useRef<QuickChatLeaveGuard | null>(null);
  /** 弹窗底部的动作位：各分区的保存 / 恢复默认经 portal 渲染到这里。 */
  const [actionsHost, setActionsHost] = useState<HTMLDivElement | null>(null);

  /** 收起弹窗：对话形象有未保存的改动时先弹「离开」确认，确认后才真的收起。 */
  const close = useCallback(() => {
    const proceed = () => setOpen(false);
    if (leaveGuardRef.current) leaveGuardRef.current(proceed);
    else proceed();
  }, []);

  /** 切换分区同理：离开对话形象前有未保存的改动要先问一句。 */
  const selectSection = useCallback(
    (next: PersonalSettingsSection) => {
      if (next === section) return;
      const proceed = () => setSection(next);
      if (leaveGuardRef.current) leaveGuardRef.current(proceed);
      else proceed();
    },
    [section],
  );

  // 请求通道的回调要始终拿到最新的 close / selectSection：经 ref 转一手，订阅只挂一次。
  const handlersRef = useRef({ close, selectSection });
  handlersRef.current = { close, selectSection };
  const openRef = useRef(false);
  openRef.current = open;

  useEffect(
    () =>
      subscribePersonalSettings((request) => {
        // 没打开时收到「收起」什么也不做。
        if (request.type === 'close') {
          if (openRef.current) handlersRef.current.close();
          return;
        }
        handlersRef.current.selectSection(request.section);
        setOpen(true);
      }),
    [],
  );

  // 页面切走了弹窗跟着收起。离开前的未保存确认已经由路由离开守卫问过，这里直接收起，不再问第二遍。
  const openedPathRef = useRef<string | null>(null);
  useEffect(() => {
    if (!open) {
      openedPathRef.current = null;
      return;
    }
    if (openedPathRef.current === null) {
      openedPathRef.current = path;
      return;
    }
    if (openedPathRef.current !== path) setOpen(false);
  }, [open, path]);

  // 发布「账号设置此刻停在哪个分区」（没打开为空）：新手指引据此从导航步骤推进到弹窗内的步骤。
  useEffect(() => {
    if (open) notifyPersonalSettingsOpened(section);
    else notifyPersonalSettingsClosed();
  }, [open, section]);

  const menuItems = SECTION_ORDER.map((key) => ({
    key,
    icon: <AppIcon icon={sectionIcon(key)} size={16} />,
    label: (
      <span data-ps-section={key}>{sectionLabel(key, language)}</span>
    ),
  }));

  return (
    <AppDialog
      open={open}
      onClose={close}
      size="lg"
      className="ps-dialog"
      title={copy.title}
      footer={<div className="ps-actions" ref={setActionsHost} />}
    >
      <div className="ps-body">
        <AppMenu
          className="ps-menu"
          aria-label={copy.menuAria}
          mode="inline"
          inlineIndent={12}
          selectedKeys={[section]}
          items={menuItems}
          onClick={({ key }) => selectSection(key as PersonalSettingsSection)}
        />
        <div className="ps-content">
          {/* 分区按 key 重挂：切回来时各分区从服务端重新读自己的那一份；某个分区坏了也只坏它自己这一格。 */}
          <PersonalSettingsSectionBoundary
            key={section}
            fallback={
              <div className="ps-state" role="alert">
                <div>{copy.loadFailed}</div>
                <Button
                  htmlType="button"
                  variant="text"
                  color="default"
                  onClick={() => window.location.reload()}
                >
                  {copy.reload}
                </Button>
              </div>
            }
          >
            <Suspense fallback={<div className="ps-state" role="status">{copy.loading}</div>}>
              {section === 'appearance' ? (
                <AppearancePane actionsHost={actionsHost} />
              ) : section === 'quickchat' ? (
                <QuickChatPane actionsHost={actionsHost} leaveGuardRef={leaveGuardRef} />
              ) : section === 'notifications' ? (
                <NotificationSettingsPanel actionsHost={actionsHost} onClose={close} />
              ) : section === 'password' ? (
                <PasswordPane actionsHost={actionsHost} />
              ) : section === 'apikeys' ? (
                <ApiKeyManagementPane actionsHost={actionsHost} />
              ) : section === 'mcpserver' ? (
                <McpServerPane actionsHost={actionsHost} />
              ) : (
                <ToolApprovalPane actionsHost={actionsHost} />
              )}
            </Suspense>
          </PersonalSettingsSectionBoundary>
        </div>
      </div>
    </AppDialog>
  );
}
