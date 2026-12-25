import { api } from '../../lib/api';
import type {
  DailyTrendPoint,
  DashboardOverview,
  ModelUsageItem,
  RecentProjectItem,
  RecentSessionItem,
  ToolSourceKind,
  TopToolItem,
} from './Dashboard.types';

function asRecord(raw: unknown): Record<string, unknown> {
  return raw && typeof raw === 'object' && !Array.isArray(raw) ? (raw as Record<string, unknown>) : {};
}

function asNonNegInt(raw: unknown): number {
  return typeof raw === 'number' && Number.isFinite(raw) && raw >= 0 ? Math.floor(raw) : 0;
}

function asNonNegFloat(raw: unknown): number {
  return typeof raw === 'number' && Number.isFinite(raw) && raw >= 0 ? raw : 0;
}

function asText(raw: unknown): string {
  return typeof raw === 'string' ? raw : '';
}

function normalizeSource(raw: unknown): ToolSourceKind {
  if (raw === 'builtin' || raw === 'platform_mcp' || raw === 'external_mcp' || raw === 'skill') {
    return raw;
  }
  return 'builtin';
}

export function fallbackSevenDays(): DailyTrendPoint[] {
  const out: DailyTrendPoint[] = [];
  const now = new Date();
  for (let i = 6; i >= 0; i -= 1) {
    const d = new Date(now);
    d.setDate(now.getDate() - i);
    const mm = String(d.getMonth() + 1).padStart(2, '0');
    const dd = String(d.getDate()).padStart(2, '0');
    out.push({
      date: `${d.getFullYear()}-${mm}-${dd}`,
      label: `${mm}-${dd}`,
      aiCalls: 0,
      toolCalls: 0,
      tokens: 0,
      inputTokens: 0,
      outputTokens: 0,
      cacheReadTokens: 0,
      cacheWriteTokens: 0,
    });
  }
  return out;
}

export function normalizeOverview(raw: unknown): DashboardOverview {
  const payload = asRecord(raw);
  const projects = asRecord(payload.projects);
  const tools = asRecord(payload.tools);
  const plugins = asRecord(payload.plugins);
  const toolCalls = asRecord(payload.toolCalls);
  const ai = asRecord(payload.ai);
  const tokens = asRecord(payload.tokens);
  const org = payload.organization != null ? asRecord(payload.organization) : null;
  const nodesRaw = payload.nodes != null ? asRecord(payload.nodes) : null;
  const notifRaw = payload.notifications != null ? asRecord(payload.notifications) : null;
  const oplogsRaw = payload.oplogs != null ? asRecord(payload.oplogs) : null;
  const sopsRaw = asRecord(payload.sops);

  const topRaw = Array.isArray(toolCalls.topTools) ? toolCalls.topTools : [];
  const modelUsageRaw = Array.isArray(ai.modelUsage) ? ai.modelUsage : [];
  const trendRaw = Array.isArray(payload.dailyTrend) ? payload.dailyTrend : [];
  const projRaw = Array.isArray(payload.recentProjects) ? payload.recentProjects : [];
  const sessRaw = Array.isArray(payload.recentSessions) ? payload.recentSessions : [];

  const dailyTrend =
    trendRaw.length > 0
      ? trendRaw.map((item) => {
          const rec = asRecord(item);
          return {
            date: asText(rec.date),
            label: asText(rec.label) || asText(rec.date).slice(5),
            aiCalls: asNonNegInt(rec.aiCalls),
            toolCalls: asNonNegInt(rec.toolCalls),
            tokens: asNonNegInt(rec.tokens),
            inputTokens: asNonNegInt(rec.inputTokens),
            outputTokens: asNonNegInt(rec.outputTokens),
            cacheReadTokens: asNonNegInt(rec.cacheReadTokens),
            cacheWriteTokens: asNonNegInt(rec.cacheWriteTokens),
          };
        })
      : fallbackSevenDays();

  const dateRangeRaw = asRecord(payload.dateRange);
  const dateRange =
    typeof dateRangeRaw.startDate === 'string' &&
    dateRangeRaw.startDate.trim() &&
    typeof dateRangeRaw.endDate === 'string' &&
    dateRangeRaw.endDate.trim()
      ? {
          startDate: dateRangeRaw.startDate.trim(),
          endDate: dateRangeRaw.endDate.trim(),
          days: Math.max(1, asNonNegInt(dateRangeRaw.days)),
        }
      : null;

  return {
    dateRange,
    projects: {
      total: asNonNegInt(projects.total),
      active: asNonNegInt(projects.active),
      archived: asNonNegInt(projects.archived),
      currentName: asText(projects.currentName).trim(),
    },
    tools: {
      total: asNonNegInt(tools.total),
      builtin: asNonNegInt(tools.builtin),
      platformMcp: asNonNegInt(tools.platformMcp),
      externalMcp: asNonNegInt(tools.externalMcp),
      skills: asNonNegInt(tools.skills),
      skillsEnabled: asNonNegInt(tools.skillsEnabled),
      mcpServers: asNonNegInt(tools.mcpServers),
      mcpServersConnected: asNonNegInt(tools.mcpServersConnected),
      mcpAvgLatencyMs:
        typeof tools.mcpAvgLatencyMs === 'number' && Number.isFinite(tools.mcpAvgLatencyMs)
          ? Math.max(0, Math.round(tools.mcpAvgLatencyMs))
          : null,
    },
    plugins: {
      installed: asNonNegInt(plugins.installed),
      enabled: asNonNegInt(plugins.enabled),
      disabled: asNonNegInt(plugins.disabled),
    },
    toolCalls: {
      total: asNonNegInt(toolCalls.total),
      activeTools: asNonNegInt(toolCalls.activeTools),
      approvalRulesCount: asNonNegInt(toolCalls.approvalRulesCount),
      defaultPolicy: asText(toolCalls.defaultPolicy).trim(),
      breakdownIncomplete: toolCalls.breakdownIncomplete === true,
      topTools: topRaw
        .map((item) => {
          const rec = asRecord(item);
          const key = asText(rec.key).trim();
          const label = asText(rec.label).trim() || key;
          const count = asNonNegInt(rec.count);
          if (!key || count <= 0) return null;
          return { key, label, source: normalizeSource(rec.source), count };
        })
        .filter((item): item is TopToolItem => item !== null),
    },
    nodes: nodesRaw
      ? {
          total: asNonNegInt(nodesRaw.total),
          online: asNonNegInt(nodesRaw.online),
          offline: asNonNegInt(nodesRaw.offline),
          readOnly: asNonNegInt(nodesRaw.readOnly),
          public: asNonNegInt(nodesRaw.public),
          private: asNonNegInt(nodesRaw.private),
          projectAllowed: asNonNegInt(nodesRaw.projectAllowed),
        }
      : null,
    notifications: notifRaw
      ? {
          channelsTotal: asNonNegInt(notifRaw.channelsTotal),
          channelsEnabled: asNonNegInt(notifRaw.channelsEnabled),
          rulesTotal: asNonNegInt(notifRaw.rulesTotal),
          rulesEnabled: asNonNegInt(notifRaw.rulesEnabled),
          sentToday: asNonNegInt(notifRaw.sentToday),
          pending: asNonNegInt(notifRaw.pending),
          failed: asNonNegInt(notifRaw.failed),
          degraded: notifRaw.degraded === true,
        }
      : null,
    oplogs: oplogsRaw
      ? {
          total24h: asNonNegInt(oplogsRaw.total24h),
          failed24h: asNonNegInt(oplogsRaw.failed24h),
          degraded: oplogsRaw.degraded === true,
        }
      : null,
    sops: {
      total: asNonNegInt(sopsRaw.total),
      stepsTotal: asNonNegInt(sopsRaw.stepsTotal),
      defaultSopName: asText(sopsRaw.defaultSopName).trim(),
    },
    ai: {
      totalCalls: asNonNegInt(ai.totalCalls),
      chatCalls: asNonNegInt(ai.chatCalls),
      summaryCalls: asNonNegInt(ai.summaryCalls),
      modelsTotal: asNonNegInt(ai.modelsTotal),
      modelsEnabled: asNonNegInt(ai.modelsEnabled),
      defaultModel: asText(ai.defaultModel).trim(),
      sessions: asNonNegInt(ai.sessions),
      modelUsageIncomplete: ai.modelUsageIncomplete === true,
      modelUsage: modelUsageRaw
        .map((item) => {
          const rec = asRecord(item);
          const name = asText(rec.name).trim();
          if (!name) return null;
          return {
            name,
            calls: asNonNegInt(rec.calls),
            inputTokens: asNonNegInt(rec.inputTokens),
            outputTokens: asNonNegInt(rec.outputTokens),
            cacheReadTokens: asNonNegInt(rec.cacheReadTokens),
            totalTokens: asNonNegInt(rec.totalTokens),
            cacheHitRate: asNonNegFloat(rec.cacheHitRate),
          };
        })
        .filter((item): item is ModelUsageItem => item !== null),
    },
    tokens: {
      total: asNonNegInt(tokens.total),
      input: asNonNegInt(tokens.input),
      output: asNonNegInt(tokens.output),
      unsplit: asNonNegInt(tokens.unsplit),
      cacheRead: asNonNegInt(tokens.cacheRead),
      cacheWrite: asNonNegInt(tokens.cacheWrite),
      cacheHitRate: asNonNegFloat(tokens.cacheHitRate),
      inputRatio: asNonNegFloat(tokens.inputRatio),
      outputRatio: asNonNegFloat(tokens.outputRatio),
      unsplitRatio: asNonNegFloat(tokens.unsplitRatio),
      avgTokensPerCall: asNonNegInt(tokens.avgTokensPerCall),
    },
    organization: org
      ? {
          usersTotal: asNonNegInt(org.usersTotal),
          usersActive: asNonNegInt(org.usersActive),
          orgsTotal: asNonNegInt(org.orgsTotal),
          rolesTotal: asNonNegInt(org.rolesTotal),
        }
      : null,
    dailyTrend,
    recentProjects: projRaw
      .map((item) => {
        const rec = asRecord(item);
        const id = asText(rec.id).trim();
        if (!id) return null;
        return {
          id,
          name: asText(rec.name).trim() || id,
          status: asText(rec.status).trim() || 'active',
          membersCount: asNonNegInt(rec.membersCount),
          updatedAt: asText(rec.updatedAt).trim(),
          isCurrent: rec.isCurrent === true,
        };
      })
      .filter((item): item is RecentProjectItem => item !== null),
    recentSessions: sessRaw
      .map((item): RecentSessionItem | null => {
        const rec = asRecord(item);
        const id = asText(rec.id).trim();
        if (!id) return null;
        return {
          id,
          title: asText(rec.title).trim() || id,
          group: asText(rec.group).trim(),
          updatedAt: asText(rec.updatedAt).trim(),
          tokens: asNonNegInt(rec.tokens),
          toolCalls: asNonNegInt(rec.toolCalls),
        };
      })
      .filter((item): item is RecentSessionItem => item !== null),
  };
}


/**
 * 浏览器本地相对 UTC 的偏移分钟数（东八区为 +480，西五区为 -300）。
 * `Date#getTimezoneOffset()` 返回「UTC 减本地」分钟数（东八区为 -480），需取反对齐后端 `day_start`。
 */
export function localTzOffsetMinutes(now: Date = new Date()): number {
  const raw = -now.getTimezoneOffset();
  return raw === 0 ? 0 : raw;
}

export interface FetchDashboardOverviewOptions {
  startDate?: string;
  endDate?: string;
}

export async function fetchDashboardOverview(
  options?: FetchDashboardOverviewOptions,
): Promise<DashboardOverview> {
  const tzOffsetMinutes = localTzOffsetMinutes();
  const baseUrl = `/api/v1/dashboard/overview?tzOffsetMinutes=${encodeURIComponent(String(tzOffsetMinutes))}`;
  const extra: string[] = [];
  const start = options?.startDate?.trim();
  const end = options?.endDate?.trim();
  if (start) extra.push(`startDate=${encodeURIComponent(start)}`);
  if (end) extra.push(`endDate=${encodeURIComponent(end)}`);
  const url = extra.length > 0 ? `${baseUrl}&${extra.join('&')}` : baseUrl;
  const payload = await api.request<unknown>(url);
  return normalizeOverview(payload);
}
