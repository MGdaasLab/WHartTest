import type { ReactNode } from 'react';
import {
  Bell,
  Boxes,
  Building2,
  ClipboardCheck,
  Cpu,
  Database,
  FileCheck,
  FolderOpen,
  Gauge,
  GitBranch,
  GitFork,
  Inbox,
  KeyRound,
  LayoutDashboard,
  ListChecks,
  MessageSquare,
  Package,
  Palette,
  ScrollText,
  Server,
  Settings,
  ShieldCheck,
  Sparkles,
  UserCog,
  Users,
  Zap,
  type LucideIcon,
} from 'lucide-react';
import { usePageContract } from '../../host/CompositionProvider';
import type { Language } from '../../host/i18n';
import { useTheme } from '../../host/ThemeProvider';
import { AppIcon } from '../icon/AppIcon';
import './EmptyData.css';

/** 宿主已知模块 id；插件页可用任意 page id，未命中时回落 Inbox。 */
export type KnownEmptyDataModule =
  | 'default'
  | 'dashboard'
  | 'projects'
  | 'langgraph-chat'
  | 'plugin-market'
  | 'notifications'
  | 'nodes'
  | 'settings-users'
  | 'settings-orgs'
  | 'settings-roles'
  | 'settings-apikeys'
  | 'settings-models'
  | 'settings-mcp'
  | 'settings-mcp-server'
  | 'settings-skills'
  | 'settings-approvals'
  | 'settings-sops'
  | 'settings-quickchat'
  | 'settings-appearance'
  | 'settings-storage'
  | 'settings-runtime'
  | 'security-oplogs'
  | 'security-llmlogs'
  | 'oauth-authorize'
  | 'project-overview'
  | 'project-versions'
  | 'project-repos'
  | 'project-secrets'
  | 'project-environments'
  | 'project-settings'
  | 'project-members'
  | 'project-policy-tools'
  | 'project-policy-plugins'
  | 'project-policy-models'
  | 'project-policy-outbound'
  | 'project-policy';

/** 允许插件页 id 透传，同时保留已知模块 id 的自动补全。 */
export type EmptyDataModule = KnownEmptyDataModule | (string & Record<never, never>);

const MODULE_ICONS: Record<KnownEmptyDataModule, LucideIcon> = {
  default: Inbox,
  dashboard: Gauge,
  projects: FolderOpen,
  'langgraph-chat': MessageSquare,
  'plugin-market': Package,
  notifications: Bell,
  nodes: Server,
  'settings-users': Users,
  'settings-orgs': Building2,
  'settings-roles': ShieldCheck,
  'settings-apikeys': KeyRound,
  'settings-models': Cpu,
  'settings-mcp': Boxes,
  'settings-mcp-server': Server,
  'settings-skills': Sparkles,
  'settings-approvals': ClipboardCheck,
  'settings-sops': ListChecks,
  'settings-quickchat': Zap,
  'settings-appearance': Palette,
  'settings-storage': Database,
  'settings-runtime': Boxes,
  'security-oplogs': ScrollText,
  'security-llmlogs': MessageSquare,
  'oauth-authorize': UserCog,
  'project-overview': LayoutDashboard,
  'project-versions': GitBranch,
  'project-repos': GitFork,
  'project-secrets': KeyRound,
  'project-environments': Boxes,
  'project-settings': Settings,
  'project-members': Users,
  // 策略配置四个子页（工具 / 插件 / 大模型 / 出网白名单）与旧单页各一枚：与侧栏字形语义同源。
  'project-policy-tools': ClipboardCheck,
  'project-policy-plugins': Package,
  'project-policy-models': Cpu,
  'project-policy-outbound': Boxes,
  'project-policy': FileCheck,
};

const COPY: Record<Language, { title: string; description: string }> = {
  zh: {
    title: '暂无数据',
    description: '当前暂无相关数据，请在创建或添加数据后查看。',
  },
  en: {
    title: 'No data yet',
    description: 'There is no relevant data yet. Create or add data to view it here.',
  },
};

export function resolveEmptyDataIcon(module?: string): LucideIcon {
  return MODULE_ICONS[module as KnownEmptyDataModule] ?? MODULE_ICONS.default;
}

export interface EmptyDataProps {
  /** 指定子模块图标；缺省时读取 PageContractProvider 的当前 pageId。 */
  module?: EmptyDataModule;
  title?: ReactNode;
  description?: ReactNode;
  /** `card` 适合独立空态，`plain` 适合表格 / 面板内部，避免双层边框。 */
  variant?: 'card' | 'plain';
  className?: string;
  children?: ReactNode;
}

/** 统一空数据态：模块图标由当前路由自动匹配，文案默认跟随全局语言。 */
export function EmptyData({
  module,
  title,
  description,
  variant = 'card',
  className,
  children,
}: EmptyDataProps) {
  const { language } = useTheme();
  const page = usePageContract();
  const resolvedModule = module ?? page?.pageId ?? 'default';
  const Icon = resolveEmptyDataIcon(resolvedModule);
  const copy = COPY[language];
  const descriptionContent = description !== undefined ? description : copy.description;
  const classes = [
    'empty-data',
    variant === 'plain' && 'empty-data--plain',
    className,
  ]
    .filter(Boolean)
    .join(' ');

  return (
    <section className={classes} data-empty-module={resolvedModule}>
      <div className="empty-data__body">
        <div className="empty-data__icon-wrap" aria-hidden="true">
          <span className="empty-data__icon">
            <AppIcon icon={Icon} size={20} />
          </span>
          <span className="empty-data__dot" />
        </div>
        <div className="empty-data__title">{title ?? copy.title}</div>
        {descriptionContent ? <div className="empty-data__desc">{descriptionContent}</div> : null}
        {children ? <div className="empty-data__actions">{children}</div> : null}
      </div>
    </section>
  );
}
