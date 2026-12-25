/**
 * 工具审批（settings-approvals，契约 settings.approvals@1）的类型与响应归一化。
 *
 * 真实数据来源：
 *   GET/PUT /api/v1/ai/tool-approval-rules  审批默认策略、显式规则与真实调用时间
 *   GET     /api/v1/ai/mcp/platform         平台注册表暴露的 MCP 工具
 *   GET     /api/v1/ai/mcp/external         已添加的远程 MCP 服务及其 tools/list 清单
 *   GET     /api/v1/ai/skills               已安装的 Skill 清单
 */
import type { Language } from '../../../../host';

export type ToolPolicy = '自动通过' | '需审批' | '禁止';
export type ToolSource = 'builtin' | 'external_mcp' | 'platform_mcp' | 'skill' | 'custom';

export const TOOL_POLICY_OPTIONS: ToolPolicy[] = ['自动通过', '需审批', '禁止'];

export const TOOL_POLICY_LABELS: Record<Language, Record<ToolPolicy, string>> = {
  zh: { 自动通过: '自动通过', 需审批: '需审批', 禁止: '禁止' },
  en: { 自动通过: 'Allow', 需审批: 'Ask', 禁止: 'Deny' },
};

/** 自动审批（AI 评审）与完全权限（全放行，切换前需确认）的默认策略值。 */
export const AUTO_APPROVAL_POLICY = '自动审批';
export const FULL_ACCESS_POLICY = '全部自动通过';

export const DEFAULT_POLICY_OPTIONS: string[] = [
  '全部需审批',
  '写操作需审批',
  AUTO_APPROVAL_POLICY,
  FULL_ACCESS_POLICY,
];

export const DEFAULT_POLICY_LABELS: Record<Language, Record<string, string>> = {
  zh: {
    全部需审批: '每次询问',
    写操作需审批: '写入需确认',
    // 旧存储值「只读自动通过」与「写操作需审批」运行时同口径，展示同用「写入需确认」。
    只读自动通过: '写入需确认',
    自动审批: '自动审批',
    全部自动通过: '完全权限',
  },
  en: {
    全部需审批: 'Ask every time',
    写操作需审批: 'Confirm writes',
    只读自动通过: 'Confirm writes',
    自动审批: 'Auto-approve',
    全部自动通过: 'Full access',
  },
};

export const DEFAULT_POLICY_DESCRIPTIONS: Record<Language, Record<string, string>> = {
  zh: {
    全部需审批: '每次工具调用都需要人工确认后才能执行。',
    写操作需审批: '只读操作自动放行，写操作需要人工确认。',
    只读自动通过: '只读操作自动放行，写操作需要人工确认。',
    自动审批: '需要确认的调用先由 AI 评估：低风险自动放行，高风险自动拦截，无法确认时转人工审批。',
    全部自动通过: '所有工具调用自动放行，无需人工确认。',
  },
  en: {
    全部需审批: 'Ask for approval before every tool call.',
    写操作需审批: 'Read-only calls run automatically; write calls need approval.',
    只读自动通过: 'Read-only calls run automatically; write calls need approval.',
    自动审批:
      'AI reviews calls that need approval: low-risk runs, high-risk is blocked, uncertain ones still ask a human.',
    全部自动通过: 'Run every tool call without asking for approval.',
  },
};

export function formatDefaultPolicy(value: string, language: Language): string {
  return DEFAULT_POLICY_LABELS[language][value] || value;
}

export function formatDefaultPolicyDescription(value: string, language: Language): string {
  return DEFAULT_POLICY_DESCRIPTIONS[language][value] || '';
}

/** 旧值兼容：旧版还提供「只读自动通过」，运行时语义与「写操作需审批」完全一致，读入即归并。 */
export function normalizeDefaultPolicyValue(raw: string): string {
  const value = raw.trim() || '写操作需审批';
  return value === '只读自动通过' ? '写操作需审批' : value;
}

export function formatToolPolicy(policy: ToolPolicy, language: Language): string {
  return TOOL_POLICY_LABELS[language][policy] || policy;
}

/**
 * 某个工具当前生效的策略，与运行时判定同口径：工具行策略优先；没有才按全局默认策略推。
 */
export function resolveEffectivePolicy(
  item: ToolCatalogItem,
  own: ToolPolicy | '',
  defaultPolicy: string,
): ToolPolicy {
  if (own) return own;
  if (item.approval === 'always' && defaultPolicy !== '全部自动通过') return '需审批';
  if (defaultPolicy === '全部自动通过') return '自动通过';
  if (defaultPolicy === '全部需审批') return '需审批';
  if (
    defaultPolicy === '写操作需审批' ||
    defaultPolicy === '只读自动通过' ||
    defaultPolicy === AUTO_APPROVAL_POLICY
  ) {
    // WHTEST-1348: 『只读自动通过』与运行时同口径——读自动通过、写仍需审批（旧存储值）。
    // 『自动审批』底层仍是写操作需审批，只是待审批的调用先交给 AI 评审。
    const isWrite = item.mode === '写' || (item.source === 'platform_mcp' && item.category === '写');
    return isWrite ? '需审批' : '自动通过';
  }
  return '自动通过';
}

export function formatLastCalled(raw: string, language: Language): string {
  const text = (raw || '').trim();
  if (!text || text === '暂无调用') {
    return language === 'en' ? 'Never' : '暂无调用';
  }
  if (language === 'en' && text.startsWith('今天 ')) {
    return `Today ${text.slice(3)}`;
  }
  return text;
}

const META_KEY_PREFIX = '__meta__:';
// 前缀规则（prefix:* / prefix-off:*）已随 WHTEST-1348 下线：存量规则行在归一化时直接忽略，
// 不再解析成策略，也不允许它们伪装成工具行出现在清单里。
const PREFIX_KEY = 'prefix:';
const PREFIX_OFF_KEY = 'prefix-off:';
const LEGACY_KEY_PREFIX = 'cmd:';
const NODE_BARE_TOOL_NAMES = new Set(['Read', 'NodeListDir', 'Write', 'Edit', 'Bash', 'PowerShell']);

export interface ToolRule {
  tool: string;
  category: string;
  risk: string;
  policy: ToolPolicy;
  lastCalled: string;
  callCount: number;
}

export interface BuiltinToolInfo {
  key: string;
  label: string;
  labelEn?: string;
  mode: string;
  approval: 'always' | 'never';
  category: string;
  risk: string;
  description: string;
  descriptionEn?: string;
}

export interface ApprovalConfig {
  defaultPolicy: string;
  toolRules: ToolRule[];
  lastCalledMap: Record<string, string>;
  callCountMap: Record<string, number>;
  builtinTools: BuiltinToolInfo[];
}

export interface PlatformToolInfo {
  key: string;
  label: string;
  mode: string;
  description: string;
  exposed: boolean;
}

export interface ExternalMcpToolInfo {
  serverId: string;
  serverName: string;
  toolName: string;
  key: string;
  description: string;
  enabled: boolean;
}

export interface SkillInfo {
  id: string;
  name: string;
  description: string;
  enabled: boolean;
  calls: number;
}

export interface ToolCatalogItem {
  key: string;
  label: string;
  labelEn?: string;
  source: ToolSource;
  mode?: string;
  category: string;
  risk: string;
  approval?: 'always' | 'never';
  description: string;
  descriptionEn?: string;
  enabled: boolean;
  lastCalled: string;
  callCount: number;
}

const POLICY_SET: ToolPolicy[] = TOOL_POLICY_OPTIONS;

export function asRecord(value: unknown): Record<string, unknown> {
  return value && typeof value === 'object' && !Array.isArray(value) ? (value as Record<string, unknown>) : {};
}

export function asString(value: unknown): string {
  return typeof value === 'string' ? value : '';
}

function asBool(value: unknown, fallback: boolean): boolean {
  return typeof value === 'boolean' ? value : fallback;
}

function asNonNegInt(value: unknown): number {
  return typeof value === 'number' && Number.isFinite(value) && value >= 0 ? Math.floor(value) : 0;
}

export function normalizePolicy(value: string): ToolPolicy {
  const hit = POLICY_SET.find((policy) => policy === value);
  return hit ?? '需审批';
}

export function normalizeApprovalConfig(payload: unknown): ApprovalConfig {
  const body = asRecord(payload);
  const rulesRaw = Array.isArray(body.rules) ? body.rules : [];
  const toolRules: ToolRule[] = [];

  const lastCalledMap: Record<string, string> = {};
  const rawLastMap = asRecord(body.lastCalledMap);
  for (const [k, v] of Object.entries(rawLastMap)) {
    const cleanKey = k.trim();
    const cleanVal = asString(v).trim();
    if (cleanKey && cleanVal && cleanVal !== '暂无调用') {
      lastCalledMap[cleanKey] = cleanVal;
    }
  }

  const callCountMap: Record<string, number> = {};
  const rawCountMap = asRecord(body.callCountMap);
  for (const [k, v] of Object.entries(rawCountMap)) {
    const cleanKey = k.trim();
    const count = asNonNegInt(v);
    if (cleanKey && count > 0) {
      callCountMap[cleanKey] = count;
    }
  }

  for (const item of rulesRaw) {
    const rec = asRecord(item);
    const key = asString(rec.tool).trim();
    if (!key) continue;
    if (key.startsWith(META_KEY_PREFIX)) continue;
    if (key.startsWith(PREFIX_OFF_KEY)) continue;
    if (key.startsWith(PREFIX_KEY)) continue;
    if (key.startsWith(LEGACY_KEY_PREFIX)) continue;
    const category = asString(rec.category) || '';
    const normalizedKey =
      category === '执行节点' && NODE_BARE_TOOL_NAMES.has(key) ? `node:${key}` : key;
    const called = asString(rec.lastCalled).trim();
    toolRules.push({
      tool: normalizedKey,
      category,
      risk: asString(rec.risk) || '',
      policy: normalizePolicy(asString(rec.policy)),
      lastCalled: called && called !== '暂无调用' ? called : '',
      callCount: asNonNegInt(rec.callCount),
    });
  }

  const builtinTools = normalizeBuiltinTools(body.builtinTools);

  return {
    defaultPolicy: normalizeDefaultPolicyValue(asString(body.defaultPolicy)),
    toolRules,
    lastCalledMap,
    callCountMap,
    builtinTools,
  };
}

export function normalizeBuiltinTools(payload: unknown): BuiltinToolInfo[] {
  const list = Array.isArray(payload) ? payload : [];
  return list
    .map((item) => {
      const rec = asRecord(item);
      const name = asString(rec.name).trim();
      const key = asString(rec.key).trim() || name;
      if (!key) return null;
      const labelEn = asString(rec.labelEn).trim();
      const descriptionEn = asString(rec.descriptionEn).trim();
      return {
        key,
        label: asString(rec.label).trim() || name || key,
        ...(labelEn ? { labelEn } : {}),
        mode: asString(rec.mode).trim() || '读',
        approval: asString(rec.approval).trim() === 'always' ? 'always' : 'never',
        category: asString(rec.category).trim() || '内置工具',
        risk: asString(rec.risk).trim() || '',
        description: asString(rec.description).trim(),
        ...(descriptionEn ? { descriptionEn } : {}),
      } satisfies BuiltinToolInfo;
    })
    .filter((item): item is BuiltinToolInfo => item !== null);
}

export function normalizePlatformTools(payload: unknown): PlatformToolInfo[] {
  const body = asRecord(payload);
  const tools = Array.isArray(body.tools) ? body.tools : [];
  return tools
    .map((item) => {
      const rec = asRecord(item);
      const key = asString(rec.mcpName) || asString(rec.name);
      if (!key) return null;
      return {
        key,
        label: asString(rec.name) || key,
        mode: asString(rec.mode) || '读',
        description: asString(rec.description),
        exposed: asBool(rec.exposed, true),
      } satisfies PlatformToolInfo;
    })
    .filter((item): item is PlatformToolInfo => item !== null);
}

export function normalizeExternalMcpTools(payload: unknown): ExternalMcpToolInfo[] {
  const body = asRecord(payload);
  const servers = Array.isArray(body.items) ? body.items : [];
  const results: ExternalMcpToolInfo[] = [];

  for (const srvRaw of servers) {
    const srv = asRecord(srvRaw);
    const serverId = asString(srv.id).trim();
    if (!serverId) continue;
    const serverName = asString(srv.name).trim() || serverId;
    const enabled = asBool(srv.enabled, true) && asString(srv.status) === '已连接';
    const tools = Array.isArray(srv.tools) ? srv.tools : [];
    for (const toolRaw of tools) {
      const rec = asRecord(toolRaw);
      const toolName = asString(rec.name).trim();
      if (!toolName) continue;
      results.push({
        serverId,
        serverName,
        toolName,
        key: `${serverId}:${toolName}`,
        description: asString(rec.description).trim(),
        enabled,
      });
    }
  }
  return results;
}

export function normalizeSkills(payload: unknown): SkillInfo[] {
  const body = asRecord(payload);
  const items = Array.isArray(body.items) ? body.items : [];
  return items
    .map((item) => {
      const rec = asRecord(item);
      const id = asString(rec.id);
      if (!id) return null;
      return {
        id,
        name: asString(rec.name) || id,
        description: asString(rec.description),
        enabled: asBool(rec.enabled, true),
        calls: asNonNegInt(rec.calls),
      } satisfies SkillInfo;
    })
    .filter((item): item is SkillInfo => item !== null);
}

const SOURCE_ORDER: Record<ToolSource, number> = {
  builtin: 0,
  external_mcp: 1,
  platform_mcp: 2,
  skill: 3,
  custom: 4,
};

function pickLastCalled(
  keys: string[],
  rule: ToolRule | undefined,
  lastCalledMap: Record<string, string>,
): string {
  for (const key of keys) {
    const mapped = lastCalledMap[key];
    if (mapped) return mapped;
  }
  return rule?.lastCalled || '';
}

function pickCallCount(
  keys: string[],
  rule: ToolRule | undefined,
  callCountMap: Record<string, number>,
): number {
  for (const key of keys) {
    const mapped = callCountMap[key];
    if (typeof mapped === 'number' && mapped > 0) return mapped;
  }
  return rule?.callCount ?? 0;
}

/**
 * 汇总真实工具目录：内置工具 + 远程 MCP + 平台 MCP + 已安装 Skill + 已有自定义规则。
 * 同一工具名同时出现在内置清单与平台 MCP 清单时只保留内置行（元数据更完整），
 * 并用平台 MCP 的 exposed 更新该行的启用状态。
 */
export function buildToolCatalog(
  rules: ToolRule[],
  platformTools: PlatformToolInfo[],
  externalMcpTools: ExternalMcpToolInfo[],
  skills: SkillInfo[],
  lastCalledMap: Record<string, string> = {},
  builtinTools: BuiltinToolInfo[] = [],
  callCountMap: Record<string, number> = {},
): ToolCatalogItem[] {
  const ruleMap = new Map<string, ToolRule>();
  for (const r of rules) ruleMap.set(r.tool, r);

  const items: ToolCatalogItem[] = [];
  const itemByKey = new Map<string, ToolCatalogItem>();
  const consumedRuleKeys = new Set<string>();

  for (const builtin of builtinTools) {
    const rule = ruleMap.get(builtin.key);
    if (rule) consumedRuleKeys.add(builtin.key);
    const item: ToolCatalogItem = {
      key: builtin.key,
      label: builtin.label,
      ...(builtin.labelEn ? { labelEn: builtin.labelEn } : {}),
      source: 'builtin',
      mode: builtin.mode,
      category: builtin.category,
      risk: rule?.risk || builtin.risk || (builtin.mode === '写' ? '中风险' : '低风险'),
      approval: builtin.approval,
      description: builtin.description,
      ...(builtin.descriptionEn ? { descriptionEn: builtin.descriptionEn } : {}),
      enabled: true,
      lastCalled: pickLastCalled([builtin.key], rule, lastCalledMap),
      callCount: pickCallCount([builtin.key], rule, callCountMap),
    };
    items.push(item);
    itemByKey.set(item.key, item);
  }

  for (const ext of externalMcpTools) {
    const rule = ruleMap.get(ext.key);
    if (rule) consumedRuleKeys.add(ext.key);
    const item: ToolCatalogItem = {
      key: ext.key,
      label: ext.toolName,
      source: 'external_mcp',
      category: ext.serverName,
      risk: rule?.risk || '',
      description: ext.description,
      enabled: ext.enabled,
      lastCalled: pickLastCalled([ext.key], rule, lastCalledMap),
      // 只按服务维度 key 读取调用次数，避免不同远程 MCP 服务的同名工具串数。
      callCount: pickCallCount([ext.key], rule, callCountMap),
    };
    items.push(item);
    itemByKey.set(item.key, item);
  }

  for (const tool of platformTools) {
    const rule = ruleMap.get(tool.key);
    if (rule) consumedRuleKeys.add(tool.key);
    const existing = itemByKey.get(tool.key);
    if (existing) {
      // 同一工具名与内置工具重合：内置行保留更完整的元数据，只合并平台 MCP 的曝光开关。
      existing.enabled = tool.exposed;
      continue;
    }
    const item: ToolCatalogItem = {
      key: tool.key,
      label: tool.label,
      source: 'platform_mcp',
      mode: tool.mode,
      category: tool.mode,
      risk: rule?.risk || (tool.mode === '写' ? '中风险' : '低风险'),
      description: tool.description,
      enabled: tool.exposed,
      lastCalled: pickLastCalled([tool.key], rule, lastCalledMap),
      callCount: pickCallCount([tool.key], rule, callCountMap),
    };
    items.push(item);
    itemByKey.set(item.key, item);
  }

  for (const skill of skills) {
    const key = `skill:${skill.id}`;
    const rule = ruleMap.get(key);
    if (rule) consumedRuleKeys.add(key);
    items.push({
      key,
      label: skill.name,
      source: 'skill',
      // 分类必须与 packages/ai 内置 Skill 工具（skill_admin_tools.py / skill_bridge.py 的
      // SKILL_ADMIN_TOOL_SPECS / SKILL_RUNTIME_TOOL_SPECS）的 category 严格同名（'Skills'）：
      // 工具表按「来源 + category」分组展示，写成单数 'Skill' 会让用户看到「Skills · 5 / Skill · 1」
      // 两个疑似重复的分组。
      category: 'Skills',
      risk: rule?.risk || '低风险',
      description: skill.description,
      enabled: skill.enabled,
      lastCalled: pickLastCalled([key, skill.id], rule, lastCalledMap),
      callCount: Math.max(pickCallCount([key, skill.id], rule, callCountMap), skill.calls),
    });
  }

  for (const rule of rules) {
    if (consumedRuleKeys.has(rule.tool)) continue;
    items.push({
      key: rule.tool,
      label: rule.tool,
      source: 'custom',
      category: rule.category,
      risk: rule.risk,
      description: '',
      enabled: true,
      lastCalled: pickLastCalled([rule.tool], rule, lastCalledMap),
      callCount: pickCallCount([rule.tool], rule, callCountMap),
    });
  }

  return items.sort((left, right) => {
    const bySource = SOURCE_ORDER[left.source] - SOURCE_ORDER[right.source];
    if (bySource !== 0) return bySource;
    const byCat = left.category.localeCompare(right.category, 'zh-CN');
    if (byCat !== 0) return byCat;
    return left.label.localeCompare(right.label, 'zh-CN');
  });
}

export function withCurrent(current: string, options: string[]): string[] {
  return options.includes(current) ? options : [current, ...options];
}
