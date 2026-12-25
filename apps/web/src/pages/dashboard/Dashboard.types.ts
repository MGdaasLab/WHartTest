export type ToolSourceKind = 'builtin' | 'platform_mcp' | 'external_mcp' | 'skill';
export type TrendMode = 'tokens' | 'aiCalls' | 'toolCalls';
export type TokenSegmentKey = 'in' | 'cache' | 'out';

export interface TopToolItem {
  key: string;
  label: string;
  source: ToolSourceKind;
  count: number;
}

export interface ModelUsageItem {
  name: string;
  calls: number;
  inputTokens: number;
  outputTokens: number;
  cacheReadTokens: number;
  totalTokens: number;
  cacheHitRate: number;
}

export interface DailyTrendPoint {
  date: string;
  label: string;
  aiCalls: number;
  toolCalls: number;
  tokens: number;
  inputTokens: number;
  outputTokens: number;
  cacheReadTokens: number;
  cacheWriteTokens: number;
}

export interface RecentProjectItem {
  id: string;
  name: string;
  status: string;
  membersCount: number;
  updatedAt: string;
  isCurrent: boolean;
}

export interface RecentSessionItem {
  id: string;
  title: string;
  /** 服务端按查看者时区派生的时间分档，供仪表盘复用对话列表分组。 */
  group?: string;
  updatedAt: string;
  tokens: number;
  toolCalls: number;
}

export interface NodesOverview {
  total: number;
  online: number;
  offline: number;
  readOnly: number;
  public: number;
  private: number;
  projectAllowed?: number;
}

export interface NotificationsOverview {
  channelsTotal: number;
  channelsEnabled: number;
  rulesTotal: number;
  rulesEnabled: number;
  sentToday: number;
  pending: number;
  failed: number;
  degraded: boolean;
}

export interface OplogsOverview {
  total24h: number;
  failed24h: number;
  degraded: boolean;
}

export interface SopsOverview {
  total: number;
  stepsTotal: number;
  defaultSopName: string;
}

export interface DashboardDateRangeInfo {
  startDate: string;
  endDate: string;
  days: number;
}

export interface DashboardOverview {
  dateRange: DashboardDateRangeInfo | null;
  projects: { total: number; active: number; archived: number; currentName: string };
  tools: {
    total: number;
    builtin: number;
    platformMcp: number;
    externalMcp: number;
    skills: number;
    skillsEnabled: number;
    mcpServers: number;
    mcpServersConnected: number;
    mcpAvgLatencyMs: number | null;
  };
  plugins: { installed: number; enabled: number; disabled: number };
  toolCalls: {
    total: number;
    activeTools: number;
    topTools: TopToolItem[];
    approvalRulesCount: number;
    defaultPolicy: string;
    breakdownIncomplete: boolean;
  };
  nodes: NodesOverview | null;
  notifications: NotificationsOverview | null;
  oplogs: OplogsOverview | null;
  sops: SopsOverview;
  ai: {
    totalCalls: number;
    chatCalls: number;
    summaryCalls: number;
    modelsTotal: number;
    modelsEnabled: number;
    defaultModel: string;
    sessions: number;
    modelUsage: ModelUsageItem[];
    modelUsageIncomplete: boolean;
  };
  tokens: {
    total: number;
    input: number;
    output: number;
    unsplit: number;
    cacheRead: number;
    cacheWrite: number;
    cacheHitRate: number;
    inputRatio: number;
    outputRatio: number;
    unsplitRatio: number;
    avgTokensPerCall: number;
  };
  organization: {
    usersTotal: number;
    usersActive: number;
    orgsTotal: number;
    rolesTotal: number;
  } | null;
  dailyTrend: DailyTrendPoint[];
  recentProjects: RecentProjectItem[];
  recentSessions: RecentSessionItem[];
}


export type IconId =
  | 'tokens'
  | 'aiCalls'
  | 'toolCalls'
  | 'workspace'
  | 'nodes'
  | 'notifications'
  | 'oplogs'
  | 'sops'
  | 'mcp'
  | 'skills'
  | 'plugins';


export const SOURCE_COLOR: Record<ToolSourceKind, string> = {
  external_mcp: 'var(--dash-blue, var(--accent))',
  platform_mcp: 'var(--dash-azure, var(--accent-active))',
  builtin: 'var(--dash-slate, var(--text-3))',
  skill: 'var(--dash-spring, var(--success))',
};

export const SOURCE_BAR_BG: Record<ToolSourceKind, string> = {
  external_mcp: 'var(--dash-grad-blue, var(--viz-grad-1))',
  platform_mcp: 'var(--dash-grad-azure, var(--viz-grad-1))',
  builtin: 'var(--dash-grad-slate, var(--viz-grad-1))',
  skill: 'var(--dash-grad-green, var(--viz-grad-2))',
};
