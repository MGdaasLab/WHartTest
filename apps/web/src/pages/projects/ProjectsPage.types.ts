/**
 * 项目管理页的数据契约与归一化。
 *
 * 字段以真实接口返回为准（GET /api/v1/projects、/api/v1/projects/options、
 * GET /api/v1/projects/{id}/members），所有响应先经过 normalize* 收敛类型。
 */

export type ProjectStatus = 'active' | 'archived';
export type ProjectStatusFilter = 'all' | ProjectStatus;
export type ProjectDialogTab = 'basic' | 'members' | 'tools' | 'plugins' | 'models' | 'outbound';

export interface ProjectMcpServerRule {
  enabled: boolean;
  toolMode: 'all' | 'allowlist';
  allowedTools: string[];
}

export interface ProjectMcpPolicy {
  mode: 'all' | 'custom';
  serverRules: Record<string, ProjectMcpServerRule>;
  platformToolMode: 'all' | 'allowlist' | 'none';
  allowedPlatformTools: string[];
}

export interface ProjectSkillPolicy {
  mode: 'all' | 'custom';
  allowedSkillIds: string[];
}

export interface ProjectPluginRule {
  enabled: boolean;
  access: 'full' | 'readonly';
}

export interface ProjectPluginPolicy {
  mode: 'all' | 'custom';
  pluginRules: Record<string, ProjectPluginRule>;
}

export interface ProjectModelPolicy {
  mode: 'all' | 'custom';
  allowedModelIds: string[];
  defaultModelId: string;
}

export interface ProjectNodePolicy {
  allowedNodeIds: string[];
}

/** 出网目标白名单（WHTEST-826）：条目为 IP / CIDR / 主机名，空数组 = 全部拒绝（fail-closed）。 */
export interface ProjectOutboundPolicy {
  allowedTargets: string[];
}

export interface ProjectPolicy {
  mcp: ProjectMcpPolicy;
  skills: ProjectSkillPolicy;
  plugins: ProjectPluginPolicy;
  models: ProjectModelPolicy;
  nodes: ProjectNodePolicy;
  outbound: ProjectOutboundPolicy;
}

export interface Project {
  id: string;
  name: string;
  description: string;
  status: ProjectStatus;
  modulesCount: number;
  casesCount: number;
  membersCount: number;
  /** 项目创建时间（t-1319 链路）：契约缺省 / 存量旧数据回退 updatedAt，保证始终有可排序值。 */
  createdAt: string;
  updatedAt: string;
  template: string;
  owner: string;
  ownerUserId?: string;
  ownerAvatarUrl?: string | null;
  ownerAvatarSeed?: string;
  policy: ProjectPolicy;
}

export interface ProjectMember {
  name: string;
  userId: string;
  systemRole: string;
  owner: boolean;
  avatarUrl?: string | null;
  avatarSeed?: string;
}

export interface ProjectMemberDraft {
  name: string;
  userId?: string;
  systemRole: string;
  owner: boolean;
  avatarUrl?: string | null;
  avatarSeed?: string;
}

export interface ProjectMemberCandidate {
  id: string;
  displayName: string;
  email: string;
  roleId: string;
  roleName: string;
  orgName: string;
  status: string;
}

export interface ProjectModelOption {
  id: string;
  name: string;
  provider: string;
  modelId: string;
  modelType: string;
  enabled: boolean;
  isDefault: boolean;
  /** 服务商身份（WHTEST-1321/1322）：默认对话模型两级选择与指定模型树按它分组，与模型配置页一致。 */
  providerId?: string | null;
  providerName?: string | null;
}

export interface ProjectMcpToolOption {
  name: string;
  description: string;
}

export interface ProjectMcpServerOption {
  id: string;
  name: string;
  transport: string;
  status: string;
  enabled: boolean;
  tools: ProjectMcpToolOption[];
}

export interface ProjectPlatformToolOption {
  name: string;
  description: string;
  mode: string;
  exposed: boolean;
}

export interface ProjectSkillOption {
  id: string;
  name: string;
  category: string;
  categoryLabel: string;
  version: string;
  description: string;
  enabled: boolean;
}

export interface ProjectPluginOption {
  id: string;
  name: string;
  /** 清单声明的英文名 / 描述（内置插件清单自带 nameEn / descriptionEn）：英文界面优先显示。 */
  nameEn: string;
  version: string;
  kind: string;
  trust: string;
  enabled: boolean;
  description: string;
  descriptionEn: string;
  entry: string;
  scope: 'platform' | 'project';
}

export interface ProjectNodeOption {
  id: string;
  name: string;
  osName: string;
  distro: string;
  arch: string;
  status: string;
  readOnly: boolean;
}

export interface ProjectPolicyOptions {
  users: ProjectMemberCandidate[];
  models: ProjectModelOption[];
  mcpServers: ProjectMcpServerOption[];
  platformTools: ProjectPlatformToolOption[];
  skills: ProjectSkillOption[];
  plugins: ProjectPluginOption[];
  nodes: ProjectNodeOption[];
}

export interface ProjectSummary {
  totalProjects: number;
  activeProjects: number;
  archivedProjects: number;
  totalModules: number;
  totalCases: number;
  uniqueMembers: number;
}

export interface ProjectListPayload {
  items: Project[];
  total: number;
  currentProjectId: string;
  summary: ProjectSummary;
  membersByProject: Record<string, ProjectMember[]>;
}

export interface ProjectMembersPayload {
  projectId: string;
  projectName: string;
  items: ProjectMember[];
  total: number;
  ownerCount: number;
}

export interface DeletedProject {
  id: string;
  name: string;
}

export interface ProjectCreateDraft {
  name: string;
  key: string;
  description: string;
  members?: ProjectMemberDraft[];
  policy?: ProjectPolicy;
}

export interface ProjectEditDraft {
  name: string;
  description: string;
  status: ProjectStatus;
  members?: ProjectMemberDraft[];
  policy?: ProjectPolicy;
}

/** 后端成员接口接受的 systemRole 取值。 */
export const SYSTEM_ROLES = ['管理员', '成员'];

export function defaultProjectPolicy(): ProjectPolicy {
  return {
    mcp: {
      mode: 'all',
      serverRules: {},
      platformToolMode: 'all',
      allowedPlatformTools: [],
    },
    skills: {
      mode: 'all',
      allowedSkillIds: [],
    },
    // WHTEST-1361: 项目插件授权不再默认继承平台层，新项目按显式授权（custom）起步。
    plugins: {
      mode: 'custom',
      pluginRules: {},
    },
    models: {
      mode: 'all',
      allowedModelIds: [],
      defaultModelId: '',
    },
    nodes: {
      allowedNodeIds: [],
    },
    outbound: {
      allowedTargets: [],
    },
  };
}

/**
 * 新建项目抽屉的插件启用默认值（用户口径：创建项目时默认全部勾选）：
 * 返回把 candidateIds 里草稿还没有规则的插件补成「勾选启用」所需的增量条目。
 * 草稿里已有的条目（含用户手动取消的 enabled:false）一律不覆盖；清单为空或已全部覆盖时返回
 * null，调用方据此不动草稿、也不记脏。
 */
export function missingEnabledPluginRules(
  policy: ProjectPolicy,
  candidateIds: readonly string[],
): Record<string, ProjectPluginRule> | null {
  const additions: Record<string, ProjectPluginRule> = {};
  for (const pid of candidateIds) {
    if (!(pid in policy.plugins.pluginRules)) {
      additions[pid] = { enabled: true, access: 'full' };
    }
  }
  return Object.keys(additions).length > 0 ? additions : null;
}

export function cloneProjectPolicy(policy?: ProjectPolicy | null): ProjectPolicy {
  const src = policy ?? defaultProjectPolicy();
  const serverRules: Record<string, ProjectMcpServerRule> = {};
  for (const [sid, rule] of Object.entries(src.mcp.serverRules)) {
    serverRules[sid] = {
      enabled: rule.enabled,
      toolMode: rule.toolMode,
      allowedTools: [...rule.allowedTools],
    };
  }
  const pluginRules: Record<string, ProjectPluginRule> = {};
  for (const [pid, rule] of Object.entries(src.plugins.pluginRules)) {
    pluginRules[pid] = { enabled: rule.enabled, access: rule.access };
  }
  return {
    mcp: {
      mode: src.mcp.mode,
      serverRules,
      platformToolMode: src.mcp.platformToolMode,
      allowedPlatformTools: [...src.mcp.allowedPlatformTools],
    },
    skills: {
      mode: src.skills.mode,
      allowedSkillIds: [...src.skills.allowedSkillIds],
    },
    plugins: {
      mode: src.plugins.mode,
      pluginRules,
    },
    models: {
      mode: src.models.mode,
      allowedModelIds: [...src.models.allowedModelIds],
      defaultModelId: src.models.defaultModelId,
    },
    nodes: {
      allowedNodeIds: [...src.nodes.allowedNodeIds],
    },
    outbound: {
      allowedTargets: [...src.outbound.allowedTargets],
    },
  };
}

/** theme.css 的 .status--* 语义色：进行中为成功色，已归档为中性色。 */
export function statusToneClass(status: ProjectStatus): string {
  return status === 'archived' ? 'status--idle' : 'status--success';
}

function asRecord(value: unknown): Record<string, unknown> {
  return value && typeof value === 'object' ? (value as Record<string, unknown>) : {};
}

function asText(value: unknown, fallback = ''): string {
  if (typeof value === 'string') return value;
  if (typeof value === 'number') return String(value);
  return fallback;
}

function asNumber(value: unknown, fallback = 0): number {
  return typeof value === 'number' && Number.isFinite(value) ? value : fallback;
}

function asStringArray(value: unknown): string[] {
  if (!Array.isArray(value)) return [];
  return Array.from(
    new Set(value.map((item) => asText(item).trim()).filter(Boolean)),
  );
}

/**
 * 出网白名单条目校验（WHTEST-826），与后端 `_is_valid_outbound_target` 同一条规则：
 * IP 字面量、CIDR 网段（带主机位按其所指网段接受）、或点分主机名（单标签与尾根点都可）。
 * 只在输入时给即时反馈，真正的裁决在服务端写路由。
 */
const OUTBOUND_HOSTNAME_LABEL = '[A-Za-z0-9_](?:[A-Za-z0-9_-]{0,61}[A-Za-z0-9_])?';
const OUTBOUND_HOSTNAME_RE = new RegExp(
  `^(?=.{1,253}(?:\\.|$))${OUTBOUND_HOSTNAME_LABEL}(?:\\.${OUTBOUND_HOSTNAME_LABEL})*\\.?$`,
);

function isValidIpv4(text: string): boolean {
  const parts = text.split('.');
  return (
    parts.length === 4 &&
    parts.every((part) => /^\d{1,3}$/.test(part) && Number(part) <= 255)
  );
}

export function isValidOutboundTarget(raw: string): boolean {
  const text = raw.trim();
  if (!text || /\s/.test(text)) return false;
  if (text.includes('/')) {
    const slash = text.indexOf('/');
    const addr = text.slice(0, slash);
    const prefix = text.slice(slash + 1);
    if (!/^\d{1,3}$/.test(prefix)) return false;
    const bits = Number(prefix);
    if (!Number.isInteger(bits) || bits < 0) return false;
    // 前缀按地址族判：IPv4 上限 32（如 10.0.0.0/33 该拒），IPv6 上限 128；
    // IPv6 字面量本身维持宽松字符集检查（浏览器无 ipaddress 库），严格裁决仍以服务端为准。
    if (isValidIpv4(addr)) return bits <= 32;
    return bits <= 128 && /^[0-9A-Fa-f:.]+$/.test(addr);
  }
  if (text.includes(':')) {
    // 裸 IPv6 字面量只做宽松检查（合法集合 + 至少一个冒号），严格解析交给服务端 ipaddress。
    return /^[0-9A-Fa-f:.]+$/.test(text);
  }
  return OUTBOUND_HOSTNAME_RE.test(text);
}

export function normalizeProjectPolicy(raw: unknown): ProjectPolicy {
  const src = asRecord(raw);
  const mcpRaw = asRecord(src.mcp);
  const serverRulesRaw = asRecord(mcpRaw.serverRules ?? mcpRaw.server_rules);
  const serverRules: Record<string, ProjectMcpServerRule> = {};
  for (const [sid, rawRule] of Object.entries(serverRulesRaw)) {
    const cleanSid = sid.trim();
    if (!cleanSid) continue;
    const ruleRec = asRecord(rawRule);
    const toolMode =
      asText(ruleRec.toolMode ?? ruleRec.tool_mode) === 'allowlist' ? 'allowlist' : 'all';
    serverRules[cleanSid] = {
      enabled: ruleRec.enabled !== false,
      toolMode,
      allowedTools: asStringArray(ruleRec.allowedTools ?? ruleRec.allowed_tools),
    };
  }
  const rawPlatformMode = asText(mcpRaw.platformToolMode ?? mcpRaw.platform_tool_mode);
  const platformToolMode =
    rawPlatformMode === 'none' || rawPlatformMode === 'allowlist' ? rawPlatformMode : 'all';

  const skillsRaw = asRecord(src.skills);
  const pluginsRaw = asRecord(src.plugins);
  const pluginRulesRaw = asRecord(pluginsRaw.pluginRules ?? pluginsRaw.plugin_rules);
  const pluginRules: Record<string, ProjectPluginRule> = {};
  for (const [pid, rawRule] of Object.entries(pluginRulesRaw)) {
    const cleanPid = pid.trim();
    if (!cleanPid) continue;
    const ruleRec = asRecord(rawRule);
    pluginRules[cleanPid] = {
      enabled: ruleRec.enabled !== false,
      // WHTEST-1470: 插件权限收口为「勾选启用/禁用」，读写档位已从界面移除——存量 readonly
      // 规则读入即按 full 呈现，下次保存策略随整份回写落库；服务端 deny（未勾选）口径不变。
      access: 'full',
    };
  }

  const modelsRaw = asRecord(src.models);
  const modelMode = asText(modelsRaw.mode) === 'custom' ? 'custom' : 'all';
  const allowedModelIds = asStringArray(modelsRaw.allowedModelIds ?? modelsRaw.allowed_model_ids);
  let defaultModelId = asText(modelsRaw.defaultModelId ?? modelsRaw.default_model_id).trim();
  if (modelMode === 'custom' && defaultModelId && !allowedModelIds.includes(defaultModelId)) {
    defaultModelId = '';
  }

  const nodesRaw = asRecord(src.nodes);
  const allowedNodeIds = asStringArray(nodesRaw.allowedNodeIds ?? nodesRaw.allowed_node_ids);

  const outboundRaw = asRecord(src.outbound);

  return {
    mcp: {
      mode: asText(mcpRaw.mode) === 'custom' ? 'custom' : 'all',
      serverRules,
      platformToolMode,
      allowedPlatformTools: asStringArray(
        mcpRaw.allowedPlatformTools ?? mcpRaw.allowed_platform_tools,
      ),
    },
    skills: {
      mode: asText(skillsRaw.mode) === 'custom' ? 'custom' : 'all',
      allowedSkillIds: asStringArray(skillsRaw.allowedSkillIds ?? skillsRaw.allowed_skill_ids),
    },
    // WHTEST-1361: 继承平台插件的 all 口径已下线，存量 all 策略读入即按显式授权（custom）呈现。
    plugins: {
      mode: 'custom',
      pluginRules,
    },
    models: {
      mode: modelMode,
      allowedModelIds,
      defaultModelId,
    },
    nodes: {
      allowedNodeIds,
    },
    outbound: {
      allowedTargets: asStringArray(outboundRaw.allowedTargets ?? outboundRaw.allowed_targets),
    },
  };
}

export function normalizeProjectPolicyOptions(raw: unknown): ProjectPolicyOptions {
  const payload = asRecord(raw);
  const users: ProjectMemberCandidate[] = Array.isArray(payload.users)
    ? payload.users
        .map((item) => {
          const rec = asRecord(item);
          return {
            id: asText(rec.id),
            displayName: asText(rec.displayName),
            email: asText(rec.email),
            roleId: asText(rec.roleId),
            roleName: asText(rec.roleName),
            orgName: asText(rec.orgName),
            status: asText(rec.status, 'active'),
          };
        })
        .filter((u) => Boolean(u.id || u.displayName))
    : [];

  const models: ProjectModelOption[] = Array.isArray(payload.models)
    ? payload.models
        .map((item) => {
          const rec = asRecord(item);
          return {
            id: asText(rec.id),
            name: asText(rec.name),
            provider: asText(rec.provider),
            providerId: asText(rec.providerId),
            providerName: asText(rec.providerName),
            modelId: asText(rec.modelId),
            modelType: asText(rec.modelType, 'chat'),
            enabled: rec.enabled !== false,
            isDefault: rec.isDefault === true,
          };
        })
        .filter((m) => Boolean(m.id))
    : [];

  const mcpServers: ProjectMcpServerOption[] = Array.isArray(payload.mcpServers)
    ? payload.mcpServers
        .map((item) => {
          const rec = asRecord(item);
          const tools: ProjectMcpToolOption[] = Array.isArray(rec.tools)
            ? rec.tools
                .map((tool) => {
                  const toolRec = asRecord(tool);
                  return {
                    name: asText(toolRec.name),
                    description: asText(toolRec.description),
                  };
                })
                .filter((t) => Boolean(t.name))
            : [];
          return {
            id: asText(rec.id),
            name: asText(rec.name),
            transport: asText(rec.transport, 'HTTP'),
            status: asText(rec.status),
            enabled: rec.enabled === true,
            tools,
          };
        })
        .filter((s) => Boolean(s.id))
    : [];

  const platformTools: ProjectPlatformToolOption[] = Array.isArray(payload.platformTools)
    ? payload.platformTools
        .map((item) => {
          const rec = asRecord(item);
          return {
            name: asText(rec.name),
            description: asText(rec.description),
            mode: asText(rec.mode, '读'),
            exposed: rec.exposed !== false,
          };
        })
        .filter((t) => Boolean(t.name))
    : [];

  const skills: ProjectSkillOption[] = Array.isArray(payload.skills)
    ? payload.skills
        .map((item) => {
          const rec = asRecord(item);
          return {
            id: asText(rec.id),
            name: asText(rec.name),
            category: asText(rec.category, 'other'),
            categoryLabel: asText(rec.categoryLabel),
            version: asText(rec.version, '1.0.0'),
            description: asText(rec.description),
            enabled: rec.enabled !== false,
          };
        })
        .filter((s) => Boolean(s.id))
    : [];

  const plugins: ProjectPluginOption[] = Array.isArray(payload.plugins)
    ? payload.plugins
        .map((item) => {
          const rec = asRecord(item);
          return {
            id: asText(rec.id),
            name: asText(rec.name),
            nameEn: asText(rec.nameEn),
            version: asText(rec.version),
            kind: asText(rec.kind, 'functional'),
            trust: asText(rec.trust),
            enabled: rec.enabled === true,
            description: asText(rec.description),
            descriptionEn: asText(rec.descriptionEn),
            entry: asText(rec.entry),
            scope: asText(rec.scope) === 'project' ? ('project' as const) : ('platform' as const),
          };
        })
        .filter((p) => Boolean(p.id))
    : [];

  const nodes: ProjectNodeOption[] = Array.isArray(payload.nodes)
    ? payload.nodes
        .map((item) => {
          const rec = asRecord(item);
          return {
            id: asText(rec.id),
            name: asText(rec.name),
            osName: asText(rec.osName, 'posix'),
            distro: asText(rec.distro),
            arch: asText(rec.arch),
            status: asText(rec.status, 'offline'),
            readOnly: rec.readOnly === true,
          };
        })
        .filter((n) => Boolean(n.id))
    : [];

  return { users, models, mcpServers, platformTools, skills, plugins, nodes };
}

export function normalizeProject(raw: unknown): Project {
  const item = asRecord(raw);
  const id = asText(item.id);
  const ownerAvatarUrlRaw = item.ownerAvatarUrl ?? item.owner_avatar_url;
  return {
    id,
    name: asText(item.name, id || '未命名项目'),
    description: asText(item.description),
    status: asText(item.status) === 'archived' ? 'archived' : 'active',
    modulesCount: asNumber(item.modulesCount),
    casesCount: asNumber(item.casesCount),
    membersCount: asNumber(item.membersCount),
    // 存量旧后端 / 旧快照没有 createdAt 时回退 updatedAt（t-1319：至少有值可排序、可展示）。
    createdAt: asText(item.createdAt) || asText(item.updatedAt, '—'),
    updatedAt: asText(item.updatedAt, '—'),
    template: asText(item.template, '空白项目'),
    owner: asText(item.owner),
    ownerUserId: asText(item.ownerUserId ?? item.owner_user_id),
    ownerAvatarUrl:
      typeof ownerAvatarUrlRaw === 'string' && ownerAvatarUrlRaw.trim() ? ownerAvatarUrlRaw : null,
    ownerAvatarSeed: asText(item.ownerAvatarSeed ?? item.owner_avatar_seed),
    policy: normalizeProjectPolicy(item.policy),
  };
}

export function normalizeMember(raw: unknown): ProjectMember {
  const item = asRecord(raw);
  const avatarUrlRaw = item.avatarUrl ?? item.avatar_url;
  return {
    name: asText(item.name),
    userId: asText(item.userId ?? item.user_id),
    systemRole: asText(item.systemRole, '成员'),
    owner: item.owner === true,
    avatarUrl: typeof avatarUrlRaw === 'string' && avatarUrlRaw.trim() ? avatarUrlRaw : null,
    avatarSeed: asText(item.avatarSeed ?? item.avatar_seed),
  };
}

export function normalizeProjectList(raw: unknown): ProjectListPayload {
  const payload = asRecord(raw);
  const items = Array.isArray(payload.items) ? payload.items.map(normalizeProject) : [];
  const summaryRaw = asRecord(payload.summary);
  const membersRaw = asRecord(payload.membersByProject);
  const membersByProject: Record<string, ProjectMember[]> = {};
  for (const projectId of Object.keys(membersRaw)) {
    const list = membersRaw[projectId];
    if (Array.isArray(list)) membersByProject[projectId] = list.map(normalizeMember);
  }
  return {
    items,
    total: asNumber(payload.total, items.length),
    currentProjectId: asText(payload.currentProjectId),
    summary: {
      totalProjects: asNumber(
        summaryRaw.totalProjects,
        items.filter((item) => item.status === 'active').length + items.filter((item) => item.status === 'archived').length,
      ),
      activeProjects: asNumber(summaryRaw.activeProjects, items.filter((item) => item.status === 'active').length),
      archivedProjects: asNumber(summaryRaw.archivedProjects, items.filter((item) => item.status === 'archived').length),
      totalModules: asNumber(summaryRaw.totalModules),
      totalCases: asNumber(summaryRaw.totalCases),
      uniqueMembers: asNumber(summaryRaw.uniqueMembers),
    },
    membersByProject,
  };
}

/** DELETE /api/v1/projects/{id} 返回 { deleted, name }。 */
export function normalizeDeletedProject(raw: unknown): DeletedProject {
  const item = asRecord(raw);
  const id = asText(item.deleted);
  return { id, name: asText(item.name, id) };
}

export function normalizeProjectMembers(raw: unknown): ProjectMembersPayload {
  const payload = asRecord(raw);
  const items = Array.isArray(payload.items) ? payload.items.map(normalizeMember) : [];
  return {
    projectId: asText(payload.projectId),
    projectName: asText(payload.projectName),
    items,
    total: asNumber(payload.total, items.length),
    ownerCount: asNumber(payload.ownerCount, items.filter((item) => item.owner).length),
  };
}
