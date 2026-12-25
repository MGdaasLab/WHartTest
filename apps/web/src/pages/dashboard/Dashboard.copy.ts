import type { Language } from '../../host/ThemeProvider';
import type { ToolSourceKind, TrendMode } from './Dashboard.types';

export interface DashboardCopy {
  pageTitle: string;
  dateFilterAria: string;
  datePresetLabels: Record<'all' | 'today' | '7d' | '30d', string>;
  dateStartAria: string;
  dateEndAria: string;
  dateClearAria: string;
  policyLabels: Record<string, string>;
  kpiAria: string;
  errorPrefix: string;
  kpiTokenTotal: string;
  kpiTokenMeta: (hitRate: string, avg: string) => string;
  kpiAiCalls: string;
  kpiAiSub: (chat: number, summary: number, sessions: number) => string;
  kpiToolCalls: string;
  kpiToolSub: (totalTools: number, activeTools: number, rules: number) => string;
  kpiNodes: string;
  kpiNodesSub: (pub: number, priv: number, readOnly: number) => string;
  kpiNodesEmpty: string;
  kpiNodesOfflinePill: (n: number) => string;
  kpiNotifications: string;
  kpiNotificationsRange: string;
  kpiNotificationsSub: (rulesEnabled: number, rulesTotal: number, pending: number) => string;
  kpiOplogs: string;
  kpiOplogsToday: string;
  kpiOplogsRange: string;
  kpiOplogsSub: (ok: number, failed: number) => string;
  kpiFailedPill: (n: number) => string;
  kpiDegradedMeta: string;
  kpiWorkspace: string;
  kpiWorkspaceSub: (activeProj: number, enabledPlug: number) => string;
  usagePanelTitle: string;
  gotoModels: string;
  tokenBreakdownTitle: string;
  tooltipTotal: string;
  uncachedInput: string;
  cacheRead: string;
  cacheWriteLabel: string;
  cacheWriteInline: (val: string) => string;
  unsplitTokensLabel: string;
  unsplitInline: (val: string, pct: string) => string;
  tokenInput: string;
  tokenOutput: string;
  modelUsageTitle: string;
  noModelUsage: string;
  modelUsageIncompleteNote: string;
  callsUnit: (n: number) => string;
  hitShort: (rate: string) => string;
  trendModeAria: string;
  trendModeLabels: Record<TrendMode, string>;
  trendToday: string;
  trendSelectedDay: string;
  trendEndDay: (label: string) => string;
  trendTotal7d: string;
  trendTotalRange: (days: number) => string;
  trendDailyAvg: string;
  trendDailyAvgRange: (days: number) => string;
  toolsPanelTitle: string;
  gotoApprovals: string;
  toolsUnit: string;
  mcpLatencyLabel: (ms: number) => string;
  approvalRulesMeta: (explicit: number) => string;
  topToolsTitle: string;
  noToolCalls: string;
  topToolsIncompleteNote: string;
  sourceLabels: Record<ToolSourceKind, string>;
  modulesPanelTitle: string;
  modModels: string;
  modSops: string;
  modMcp: string;
  modSkills: string;
  modNodes: string;
  modProjects: string;
  modPlugins: string;
  sopsStepsUnit: (n: number) => string;
  readyUnits: {
    models: string;
    sops: string;
    mcp: string;
    skills: string;
    nodes: string;
    projects: string;
    plugins: string;
  };
  orgTitle: string;
  orgUsers: string;
  orgUsersSub: (active: number) => string;
  orgOrgs: string;
  orgRoles: string;
  projectsPanelTitle: string;
  chatsPanelTitle: string;
  viewAll: string;
  archivedTag: string;
  memberCount: (n: number) => string;
  noProjects: string;
  noSessions: string;
  untitledSession: string;
}

export const COPY: Record<Language, DashboardCopy> = {
  zh: {
    pageTitle: '仪表盘',
    dateFilterAria: '按日期范围筛选仪表盘',
    datePresetLabels: {
      all: '全部',
      today: '今日',
      '7d': '近 7 天',
      '30d': '近 30 天',
    },
    dateStartAria: '开始时间',
    dateEndAria: '结束时间',
    dateClearAria: '清除日期筛选',
    policyLabels: {
      全部需审批: '每次询问',
      写操作需审批: '写入需确认',
      只读自动通过: '写入需确认',
      自动审批: '自动审批',
      全部自动通过: '完全权限',
    },
    kpiAria: '平台核心指标',
    errorPrefix: '统计加载失败：',
    kpiTokenTotal: 'Token 总消耗',
    kpiTokenMeta: (hitRate, avg) => `缓存命中 ${hitRate}% · 均耗 ${avg}/次`,
    kpiAiCalls: 'AI 调用次数',
    kpiAiSub: (chat, summary, sessions) => `对话 ${chat} · 摘要 ${summary} · 会话 ${sessions}`,
    kpiToolCalls: '工具调用次数',
    kpiToolSub: (totalTools, activeTools, rules) => `共 ${totalTools} 项 · 活跃 ${activeTools} · 规则 ${rules}`,
    kpiNodes: '执行节点',
    kpiNodesSub: (pub, priv, readOnly) =>
      `公共 ${pub} · 私有 ${priv}${readOnly > 0 ? ` · 只读 ${readOnly}` : ''}`,
    kpiNodesEmpty: '暂未接入主机节点',
    kpiNodesOfflinePill: (n) => `${n} 离线`,
    kpiNotifications: '今日通知投递',
    kpiNotificationsRange: '区间通知投递',
    kpiNotificationsSub: (rulesEnabled, rulesTotal, pending) =>
      `策略 ${rulesEnabled}/${rulesTotal} · 待重试 ${pending}`,
    kpiOplogs: '近 24h 操作日志',
    kpiOplogsToday: '今日操作日志',
    kpiOplogsRange: '区间操作日志',
    kpiOplogsSub: (ok, failed) => `成功 ${ok} · 失败 ${failed}`,
    kpiFailedPill: (n) => `${n} 失败`,
    kpiDegradedMeta: '降级缓存统计',
    kpiWorkspace: '项目与插件',
    kpiWorkspaceSub: (activeProj, enabledPlug) => `进行中项目 ${activeProj} · 启用插件 ${enabledPlug}`,
    usagePanelTitle: 'AI 消耗与趋势',
    gotoModels: '模型配置',
    tokenBreakdownTitle: '构成占比',
    tooltipTotal: '合计',
    uncachedInput: '未缓存输入',
    cacheRead: '缓存命中',
    cacheWriteLabel: '缓存写入',
    cacheWriteInline: (val) => `缓存写入 ${val}`,
    unsplitTokensLabel: '历史未拆分',
    unsplitInline: (val, pct) => `历史未拆分 ${val} (${pct}%)`,
    tokenInput: '输入 Token',
    tokenOutput: '输出 Token',
    modelUsageTitle: '按模型消耗分布',
    noModelUsage: '暂无模型调用明细',
    modelUsageIncompleteNote: '部分历史调用无模型明细，分布仅统计有明细部分',
    callsUnit: (n) => `${n} 次`,
    hitShort: (rate) => `命中 ${rate}%`,
    trendModeAria: '切换趋势维度',
    trendModeLabels: {
      tokens: 'Token 构成',
      aiCalls: 'AI 调用',
      toolCalls: '工具调用',
    },
    trendToday: '今日',
    trendSelectedDay: '当日合计',
    trendEndDay: (label) => `末日 (${label})`,
    trendTotal7d: '7 日累计',
    trendTotalRange: (days) => `${days} 日累计`,
    trendDailyAvg: '7 日日均',
    trendDailyAvgRange: (days) => `${days} 日日均`,
    toolsPanelTitle: '工具生态与高频排行',
    gotoApprovals: '工具默认权限',
    toolsUnit: '项工具',
    mcpLatencyLabel: (ms) => `MCP 均值 ${ms}ms`,
    approvalRulesMeta: (explicit) => `显式规则 ${explicit}`,
    topToolsTitle: '高频调用工具',
    noToolCalls: '暂无工具调用记录',
    topToolsIncompleteNote: '部分历史调用无工具明细，排行仅统计有明细部分',
    sourceLabels: {
      external_mcp: '远程 MCP',
      platform_mcp: '平台 MCP',
      builtin: '内置工具',
      skill: 'Skill',
    },
    modulesPanelTitle: '平台模块与组织治理',
    modModels: '模型池',
    modSops: '流程 SOP',
    modMcp: '远程 MCP',
    modSkills: 'Skills 技能',
    modNodes: '执行节点',
    modProjects: '项目管理',
    modPlugins: '插件市场',
    sopsStepsUnit: (n) => `${n} 个步骤`,
    readyUnits: {
      models: '已启用',
      sops: '套流程',
      mcp: '已连接',
      skills: '已启用',
      nodes: '在线',
      projects: '进行中',
      plugins: '已启用',
    },
    orgTitle: '组织与权限',
    orgUsers: '平台用户',
    orgUsersSub: (active) => `启用 ${active}`,
    orgOrgs: '组织架构',
    orgRoles: '角色权限',
    projectsPanelTitle: '活跃项目',
    chatsPanelTitle: '最近对话',
    viewAll: '查看全部',
    archivedTag: '已归档',
    memberCount: (n) => `${n} 位成员`,
    noProjects: '还没有项目',
    noSessions: '暂无对话记录',
    untitledSession: '未命名对话',
  },
  en: {
    pageTitle: 'Dashboard',
    dateFilterAria: 'Filter dashboard by date range',
    datePresetLabels: {
      all: 'All',
      today: 'Today',
      '7d': '7d',
      '30d': '30d',
    },
    dateStartAria: 'Start time',
    dateEndAria: 'End time',
    dateClearAria: 'Clear date filter',
    policyLabels: {
      全部需审批: 'Ask every time',
      写操作需审批: 'Confirm writes',
      只读自动通过: 'Confirm writes',
      自动审批: 'Auto-approve',
      全部自动通过: 'Full access',
    },
    kpiAria: 'Platform metrics',
    errorPrefix: 'Failed to load metrics: ',
    kpiTokenTotal: 'Total Tokens',
    kpiTokenMeta: (hitRate, avg) => `${hitRate}% hit · ${avg}/call`,
    kpiAiCalls: 'AI Calls',
    kpiAiSub: (chat, summary, sessions) => `${chat} chat · ${summary} summary · ${sessions} sessions`,
    kpiToolCalls: 'Tool Calls',
    kpiToolSub: (totalTools, activeTools, rules) => `${totalTools} tools · ${activeTools} used · ${rules} rules`,
    kpiNodes: 'Execution Nodes',
    kpiNodesSub: (pub, priv, readOnly) =>
      `${pub} public · ${priv} private${readOnly > 0 ? ` · ${readOnly} read-only` : ''}`,
    kpiNodesEmpty: 'No hosts connected',
    kpiNodesOfflinePill: (n) => `${n} offline`,
    kpiNotifications: 'Notifications Today',
    kpiNotificationsRange: 'Notifications',
    kpiNotificationsSub: (rulesEnabled, rulesTotal, pending) =>
      `Policies ${rulesEnabled}/${rulesTotal} · ${pending} pending`,
    kpiOplogs: '24h Activity Logs',
    kpiOplogsToday: 'Activity Logs Today',
    kpiOplogsRange: 'Activity Logs',
    kpiOplogsSub: (ok, failed) => `${ok} ok · ${failed} failed`,
    kpiFailedPill: (n) => `${n} failed`,
    kpiDegradedMeta: 'Degraded cache stats',
    kpiWorkspace: 'Projects & Plugins',
    kpiWorkspaceSub: (activeProj, enabledPlug) => `${activeProj} active projects · ${enabledPlug} enabled plugins`,
    usagePanelTitle: 'AI Usage & Trend',
    gotoModels: 'Models',
    tokenBreakdownTitle: 'Composition',
    tooltipTotal: 'Total',
    uncachedInput: 'Uncached Input',
    cacheRead: 'Cache Hit',
    cacheWriteLabel: 'Cache Write',
    cacheWriteInline: (val) => `Cache write ${val}`,
    unsplitTokensLabel: 'Legacy Unsplit',
    unsplitInline: (val, pct) => `Legacy unsplit ${val} (${pct}%)`,
    tokenInput: 'Input Tokens',
    tokenOutput: 'Output Tokens',
    modelUsageTitle: 'Usage by Model',
    noModelUsage: 'No model usage records yet',
    modelUsageIncompleteNote: 'Some historical calls lack model details; only recorded ones are shown',
    callsUnit: (n) => `${n} calls`,
    hitShort: (rate) => `${rate}% hit`,
    trendModeAria: 'Switch trend metric',
    trendModeLabels: {
      tokens: 'Tokens',
      aiCalls: 'AI Calls',
      toolCalls: 'Tool Calls',
    },
    trendToday: 'Today',
    trendSelectedDay: 'Selected Day',
    trendEndDay: (label) => `End (${label})`,
    trendTotal7d: '7d Total',
    trendTotalRange: (days) => `${days}d Total`,
    trendDailyAvg: '7d Daily Avg',
    trendDailyAvgRange: (days) => `${days}d Daily Avg`,
    toolsPanelTitle: 'Tools & Top Calls',
    gotoApprovals: 'Tool permissions',
    toolsUnit: 'tools',
    mcpLatencyLabel: (ms) => `MCP avg ${ms}ms`,
    approvalRulesMeta: (explicit) => `${explicit} tool rules`,
    topToolsTitle: 'Top Called Tools',
    noToolCalls: 'No tool calls yet',
    topToolsIncompleteNote: 'Some historical calls lack tool details; only recorded ones are shown',
    sourceLabels: {
      external_mcp: 'Remote MCP',
      platform_mcp: 'Platform MCP',
      builtin: 'Built-in',
      skill: 'Skill',
    },
    modulesPanelTitle: 'Modules & Governance',
    modModels: 'Model Pool',
    modSops: 'Workflows',
    modMcp: 'Remote MCP',
    modSkills: 'Skills',
    modNodes: 'Execution Nodes',
    modProjects: 'Projects',
    modPlugins: 'Plugin Market',
    sopsStepsUnit: (n) => `${n} steps`,
    readyUnits: {
      models: 'enabled',
      sops: 'SOPs',
      mcp: 'connected',
      skills: 'enabled',
      nodes: 'online',
      projects: 'active',
      plugins: 'enabled',
    },
    orgTitle: 'Organization & RBAC',
    orgUsers: 'Users',
    orgUsersSub: (active) => `${active} active`,
    orgOrgs: 'Organizations',
    orgRoles: 'Roles',
    projectsPanelTitle: 'Active Projects',
    chatsPanelTitle: 'Recent Chats',
    viewAll: 'View all',
    archivedTag: 'Archived',
    memberCount: (n) => `${n} members`,
    noProjects: 'No projects yet',
    noSessions: 'No conversations yet',
    untitledSession: 'Untitled chat',
  },
};
