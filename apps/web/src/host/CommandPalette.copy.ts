import type { SearchScope } from './CommandPalette.model';
import type { Language } from './i18n';

/** 平台各设置与页面的中英文检索关键词，仅作元数据增强，不绕过服务端可见路由裁剪。 */
export const ROUTE_SEARCH_KEYWORDS: Record<string, string> = {
  dashboard: '仪表盘 概览 统计 趋势 token ai 调用 监控 dashboard overview metrics calls tools',
  projects: '项目 工作区 成员 策略 白名单 project workspace member policy',
  'settings-models':
    '模型 配置 模型池 默认模型 模块路由 api key base url openai deepseek llm model routing',
  'settings-mcp': 'mcp 远程工具 sse http 外部 external tools',
  'settings-mcp-server': 'mcp 服务器 平台 server endpoint token streamable http tools',
  'settings-skills': 'skills 技能 技能包 skillhub 启停',
  'settings-sops': '流程 sop 工作流 编排 步骤 验收 workflow procedure pipeline',
  'settings-quickchat': '对话形象 快捷对话 浮窗 悬浮 聊天 头像 chat avatar quick chat widget',
  'settings-approvals': '工具默认权限 审批 规则 高危 拦截 白名单 approval guard policy',
  nodes: '执行节点 节点 wharttest-node agent runner token node',
  'plugin-market': '插件 插件市场 安装 升级 授权 license plugin market',
  'settings-users': '用户 账号 成员 密码重置 管理员 user account member',
  'settings-orgs': '组织 部门 架构 org organization department',
  'settings-roles': '角色 权限 rbac 授权 role permission access',
  'settings-apikeys':
    'api key 令牌 访问令牌 密钥 scope 范围 撤销 签发 token personal access credential bearer',
  notifications:
    '通知 邮件 smtp webhook 通知策略 新增策略 规则 站内信 告警 notification policy rules alert',
  'settings-appearance':
    '外观 主题 浅色 深色 暗黑 语言 中文 英文 日期格式 密度 appearance theme dark light language density',
  'settings-storage': '存储 数据 数据库 postgresql 清理 备份 storage database data cleanup',
  'settings-runtime':
    '环境 依赖 python venv pip uv pypi 镜像 插件 运行环境 runtime dependencies packages mirror',
  'security-oplogs': '操作日志 审计 日志 安全 oplog audit activity log security',
  'security-llmlogs':
    '模型请求 大模型 调用记录 token 延迟 ttft tps 缓存 推理强度 llm model logs usage latency cache',
  'project-overview': '项目概览 概览 overview project home',
  'project-versions': '版本 迭代 release version',
  'project-repos': '代码仓库 仓库 git 分支 repo repository',
  'project-secrets': '凭据 密钥 凭据配置 数据库凭证 令牌 secret credential token database',
};

export interface PaletteCopy {
  triggerPlaceholder: string;
  triggerAria: string;
  dialogAria: string;
  inputLabel: string;
  scopeBarAria: string;
  clearSearch: string;
  clearRecents: string;
  emptyTitle: (query: string) => string;
  emptyHint: string;
  searching: string;
  copiedToast: string;
  currentBadge: string;
  defaultBadge: string;
  archivedBadge: string;
  disabledBadge: string;
  onlineBadge: string;
  offlineBadge: string;
  connectedBadge: string;
  activeBadge: string;
  syncFailedBadge: string;
  sopBadge: string;
  modelBadge: string;
  mcpBadge: string;
  skillBadge: string;
  pluginBadge: string;
  versionStatus: Record<string, string>;
  scopes: Record<SearchScope, string>;
  recentSection: string;
  workspaceSection: string;
  projectsSection: string;
  versionsSection: string;
  /** 版本节里的「全部版本」条目（与顶栏切换器的同名项一致，CommandPalette.tsx）。 */
  allVersions: string;
  reposSection: string;
  sessionsSection: string;
  aiSection: string;
  quickActionsSection: string;
  askAiSection: string;
  switchToDark: string;
  switchToLight: string;
  switchToEnglish: string;
  switchToChinese: string;
  changePassword: string;
  guidesTab: string;
  guidesFullSection: string;
  guidesSingleSection: string;
  guidesFullHint: string;
  guidesStartFull: string;
  guidesContinueFull: string;
  guidesRestartFull: string;
  guidesProgress: (completed: number, total: number) => string;
  guidesCompleted: string;
  guidesSkipped: string;
  openOnboarding: string;
  onboardingGuides: Record<'llmModel' | 'quickchatEntry' | 'projectCreation', { label: string; summary: string; keywords: string }>;
  openChat: string;
  openQuickChat: string;
  returnPlatform: string;
  refreshPermissions: string;
  copyPageLink: string;
  askQuickChatWith: (q: string) => string;
  askQuickChatEmpty: string;
  askQuickChatHint: string;
  askBadge: string;
  toolsCount: (n: number) => string;
  stepsCount: (n: number) => string;
  resultsSummary: (n: number) => string;
  footerNavigate: string;
  footerConfirm: string;
  footerScope: string;
  footerPrefixes: string;
  footerClose: string;
  prefixHints: Record<string, string>;
}

export const PALETTE_COPY: Record<Language, PaletteCopy> = {
  zh: {
    triggerPlaceholder: '搜索页面、项目、会话、AI 资源或输入 > 命令…',
    triggerAria: '全局搜索页面、项目、会话、AI 资源与快捷命令',
    dialogAria: '全局搜索结果',
    inputLabel: '全局搜索',
    scopeBarAria: '搜索分类筛选',
    clearSearch: '清空搜索',
    clearRecents: '清空',
    emptyTitle: (query) => `未找到与「${query}」匹配的内容`,
    emptyHint: '可切换顶部分类，或输入 ? 直接向快捷助手提问',
    searching: '正在检索…',
    copiedToast: '链接已复制',
    currentBadge: '当前',
    defaultBadge: '默认',
    archivedBadge: '已归档',
    disabledBadge: '已停用',
    onlineBadge: '在线',
    offlineBadge: '离线',
    connectedBadge: '已连接',
    activeBadge: '运行中',
    syncFailedBadge: '同步异常',
    sopBadge: 'SOP',
    modelBadge: '模型',
    mcpBadge: 'MCP',
    skillBadge: 'Skill',
    pluginBadge: '插件',
    versionStatus: {
      active: '进行中',
      locked: '已封版',
      released: '已发布',
      archived: '已归档',
    },
    scopes: {
      all: '全部',
      pages: '页面',
      projects: '项目',
      sessions: '会话',
      ai: 'AI 资源',
      commands: '命令',
    },
    recentSection: '最近访问',
    workspaceSection: '工作台',
    projectsSection: '项目',
    versionsSection: '当前项目版本',
    allVersions: '全部版本',
    reposSection: '代码仓库',
    sessionsSection: '最近会话',
    aiSection: 'AI 资源与节点',
    quickActionsSection: '快捷命令',
    askAiSection: 'AI 快捷问答',
    switchToDark: '切换为深色主题',
    switchToLight: '切换为浅色主题',
    switchToEnglish: '切换界面语言为 English',
    switchToChinese: '切换界面语言为 简体中文',
    changePassword: '修改当前账号密码',
    guidesTab: '指引',
    guidesFullSection: '完整指引',
    guidesSingleSection: '单项指引',
    guidesFullHint: '按顺序带你完成当前列表全部有权限的操作指引',
    guidesStartFull: '开始完整指引',
    guidesContinueFull: '继续完整指引',
    guidesRestartFull: '重走完整指引',
    guidesProgress: (completed, total) => `已完成 ${completed}/${total}`,
    guidesCompleted: '已完成',
    guidesSkipped: '已跳过',
    openOnboarding: '新手指引',
    onboardingGuides: {
      llmModel: {
        label: '配置大模型',
        summary: '添加模型服务商，填写地址与密钥，拉取并启用可用模型',
        keywords: '新手指引 单项指引 指引 教程 模型 服务商 llm model provider onboarding guide',
      },
      quickchatEntry: {
        label: '设置快捷对话入口',
        summary: '选择快捷对话显示在悬浮按钮还是顶栏入口并保存',
        keywords: '新手指引 单项指引 指引 教程 快捷对话 对话形象 悬浮 顶栏 quickchat onboarding guide',
      },
      projectCreation: {
        label: '创建第一个项目',
        summary: '新建项目并依次了解基本资料、成员、工具、插件、模型与访问名单',
        keywords: '新手指引 单项指引 指引 教程 新建项目 创建项目 项目 project onboarding guide',
      },
    },
    openChat: '打开 LLM 完整对话',
    openQuickChat: '打开快捷助手抽屉',
    returnPlatform: '返回平台层工作台',
    refreshPermissions: '刷新权限与菜单状态',
    copyPageLink: '复制当前页面链接',
    askQuickChatWith: (q) => `问快捷助手：「${q}」`,
    askQuickChatEmpty: '输入问题后按回车向快捷助手提问…',
    askQuickChatHint: '打开快捷助手并立即发起新对话',
    askBadge: '↵ 发送',
    toolsCount: (n) => `${n} 工具`,
    stepsCount: (n) => `${n} 步`,
    resultsSummary: (n) => `找到 ${n} 条结果`,
    footerNavigate: '选择',
    footerConfirm: '确认',
    footerScope: '切换分类',
    footerPrefixes: '> 命令  @ 项目  # 会话  ? 问 AI',
    footerClose: '关闭',
    prefixHints: {
      '>': '命令模式',
      '@': '项目模式',
      '/': '页面模式',
      '#': '会话模式',
      '?': 'AI 提问模式',
    },
  },
  en: {
    triggerPlaceholder: 'Search pages, projects, chats, AI or type > command…',
    triggerAria: 'Global search for pages, projects, chats, AI resources, and commands',
    dialogAria: 'Global search results',
    inputLabel: 'Global search',
    scopeBarAria: 'Filter search scope',
    clearSearch: 'Clear search',
    clearRecents: 'Clear',
    emptyTitle: (query) => `No matches for "${query}"`,
    emptyHint: 'Switch categories above, or type ? to ask Quick Chat directly',
    searching: 'Searching…',
    copiedToast: 'Link copied',
    currentBadge: 'Current',
    defaultBadge: 'Default',
    archivedBadge: 'Archived',
    disabledBadge: 'Disabled',
    onlineBadge: 'Online',
    offlineBadge: 'Offline',
    connectedBadge: 'Connected',
    activeBadge: 'Active',
    syncFailedBadge: 'Sync failed',
    sopBadge: 'SOP',
    modelBadge: 'Model',
    mcpBadge: 'MCP',
    skillBadge: 'Skill',
    pluginBadge: 'Plugin',
    versionStatus: {
      active: 'Active',
      locked: 'Frozen',
      released: 'Released',
      archived: 'Archived',
    },
    scopes: {
      all: 'All',
      pages: 'Pages',
      projects: 'Projects',
      sessions: 'Chats',
      ai: 'AI',
      commands: 'Commands',
    },
    recentSection: 'Recent',
    workspaceSection: 'Workspace',
    projectsSection: 'Projects',
    versionsSection: 'Project versions',
    allVersions: 'All versions',
    reposSection: 'Repositories',
    sessionsSection: 'Chat sessions',
    aiSection: 'AI resources & nodes',
    quickActionsSection: 'Commands',
    askAiSection: 'Ask AI',
    switchToDark: 'Switch to dark theme',
    switchToLight: 'Switch to light theme',
    switchToEnglish: 'Switch interface language to English',
    switchToChinese: 'Switch interface language to Chinese',
    changePassword: 'Change account password',
    guidesTab: 'Guides',
    guidesFullSection: 'Full guide',
    guidesSingleSection: 'Individual guides',
    guidesFullHint: 'Walk through every available operation guide in order',
    guidesStartFull: 'Start full guide',
    guidesContinueFull: 'Continue full guide',
    guidesRestartFull: 'Replay full guide',
    guidesProgress: (completed, total) => `${completed}/${total} done`,
    guidesCompleted: 'Completed',
    guidesSkipped: 'Skipped',
    openOnboarding: 'Onboarding guide',
    onboardingGuides: {
      llmModel: {
        label: 'Configure an LLM',
        summary: 'Add a model provider, enter its URL and API key, and enable models',
        keywords: 'onboarding guide tutorial llm model provider setup',
      },
      quickchatEntry: {
        label: 'Set up Quick Chat entry',
        summary: 'Choose whether Quick Chat appears as a floating button or in the top bar',
        keywords: 'onboarding guide tutorial quick chat floating topbar setup',
      },
      projectCreation: {
        label: 'Create your first project',
        summary: 'Create a project and walk through its six configuration tabs',
        keywords: 'onboarding guide tutorial new project create setup',
      },
    },
    openChat: 'Open AI chat',
    openQuickChat: 'Open Quick Chat drawer',
    returnPlatform: 'Return to platform layer',
    refreshPermissions: 'Refresh permissions & menu',
    copyPageLink: 'Copy current page URL',
    askQuickChatWith: (q) => `Ask Quick Chat: "${q}"`,
    askQuickChatEmpty: 'Type your question and press Enter to ask Quick Chat…',
    askQuickChatHint: 'Opens Quick Chat and sends immediately',
    askBadge: '↵ Send',
    toolsCount: (n) => `${n} tools`,
    stepsCount: (n) => `${n} steps`,
    resultsSummary: (n) => `${n} results available`,
    footerNavigate: 'Navigate',
    footerConfirm: 'Open',
    footerScope: 'Scope',
    footerPrefixes: '> Cmd  @ Project  # Chat  ? Ask AI',
    footerClose: 'Close',
    prefixHints: {
      '>': 'Commands',
      '@': 'Projects',
      '/': 'Pages',
      '#': 'Chats',
      '?': 'Ask AI',
    },
  },
};
