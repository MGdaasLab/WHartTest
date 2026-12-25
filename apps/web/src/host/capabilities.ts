/**
 * 操作级能力位（docs/PERMISSION-ACTIONS.md §2 冻结清单）与能力判定的小工具 —— 前端按钮显隐的唯一取值来源。
 *
 * - 只收操作级点，不收过渡别名（project.write / plugin.manage 等，见 §3）：别名过渡期只在「完整持有全部操作级点」时
 *   才由服务端双发，新角色只拿单个按钮的点时不下发，按钮显隐一律读操作级点；
 * - 前端只读服务端 uiCapabilities、不判权（CONTRACTS-v1 C1）：本模块不做任何角色 / 许可推断，`can` 由
 *   CompositionProvider 提供（composition 未下发时恒为 false，fail-closed）；
 * - 点名与冻结清单一一对应，tests/capabilityPoints.test.ts 对着契约文档锁定；要改权限点先改文档；
 * - 零依赖叶子：页面里的能力判定收口成「传入 can 的纯函数」才能在 node 测试里直接验证。
 */

export const CAP = {
  /* ---- 项目管理（menu project-management） ---- */
  project: {
    view: 'project.view',
    create: 'project.create',
    edit: 'project.edit',
    archive: 'project.archive',
    delete: 'project.delete',
  },
  projectMember: { view: 'project.member.view', manage: 'project.member.manage' },
  projectPolicy: { view: 'project.policy.view', manage: 'project.policy.manage' },
  projectRepo: { view: 'project.repo.view', manage: 'project.repo.manage' },
  projectSecret: { view: 'project.secret.view', manage: 'project.secret.manage' },
  projectVersion: { view: 'project.version.view', manage: 'project.version.manage' },
  projectEnvironment: { view: 'project.environment.view', manage: 'project.environment.manage' },
  /** 概览卡片集合：项目级共享文档（图表卡添加 / 删除）。项目负责人 / 成员系统角色「管理员」由服务端按项目下发（composition 带项目上下文）。 */
  projectOverview: { manage: 'project.overview.manage' },
  pluginData: { write: 'plugin.data.write' },

  /* ---- 智能中心（menu ai） ---- */
  approval: { view: 'approval.view', decide: 'approval.decide' },
  aiModel: {
    view: 'ai.model.view',
    create: 'ai.model.create',
    edit: 'ai.model.edit',
    delete: 'ai.model.delete',
    test: 'ai.model.test',
  },
  aiMcp: {
    view: 'ai.mcp.view',
    create: 'ai.mcp.create',
    edit: 'ai.mcp.edit',
    delete: 'ai.mcp.delete',
    test: 'ai.mcp.test',
  },
  aiMcpGrant: { view: 'ai.mcp.grant.view' },
  aiSkill: {
    view: 'ai.skill.view',
    create: 'ai.skill.create',
    edit: 'ai.skill.edit',
    delete: 'ai.skill.delete',
    test: 'ai.skill.test',
  },
  sop: { view: 'sop.view', create: 'sop.create', edit: 'sop.edit', delete: 'sop.delete' },
  chatPrompt: {
    view: 'chat.prompt.view',
    create: 'chat.prompt.create',
    edit: 'chat.prompt.edit',
    delete: 'chat.prompt.delete',
  },

  /* ---- 执行节点（menu nodes） ---- */
  node: {
    view: 'node.view',
    create: 'node.create',
    edit: 'node.edit',
    delete: 'node.delete',
    exec: 'node.exec',
    packageManage: 'node.package.manage',
  },

  /* ---- 插件市场（menu plugin-market） ---- */
  plugin: {
    view: 'plugin.view',
    install: 'plugin.install',
    edit: 'plugin.edit',
    delete: 'plugin.delete',
  },
  license: { view: 'license.view', edit: 'license.edit' },

  /* ---- 用户管理（menu user-management） ---- */
  user: {
    view: 'user.view',
    create: 'user.create',
    edit: 'user.edit',
    export: 'user.export',
    delete: 'user.delete',
  },
  org: {
    view: 'org.view',
    create: 'org.create',
    edit: 'org.edit',
    export: 'org.export',
    delete: 'org.delete',
  },
  role: { view: 'role.view', create: 'role.create', edit: 'role.edit', delete: 'role.delete' },

  /* ---- 通知管理（menu notifications） ---- */
  notification: { view: 'notification.view', edit: 'notification.edit' },

  /* ---- 系统管理（menu system-management） ---- */
  audit: { view: 'audit.view' },
  oplog: { read: 'oplog.read' },
  llmlog: { read: 'llmlog.read' },
  sso: { view: 'sso.view', edit: 'sso.edit' },
  systemConfig: { view: 'system.config.view', edit: 'system.config.edit' },
} as const;

type PointValues<T> = T extends string ? T : { [K in keyof T]: PointValues<T[K]> }[keyof T];

/** 冻结清单里的操作级权限点（字面量联合）：能力判定的入参只认这些点，写错或自创点名即编译错误。 */
export type CapabilityPoint = PointValues<typeof CAP>;

/** 全部操作级点（注册表顺序），供守卫测试对着契约文档逐点核对。 */
export const CAPABILITY_POINTS: readonly CapabilityPoint[] = Object.values(CAP).flatMap(
  (group: Record<string, CapabilityPoint>) => Object.values(group),
);

/** 读服务端 uiCapabilities 的函数形态（CompositionProvider 的 can）。 */
export type CapabilityReader = (flag: string) => boolean;

/** 是否持有某个操作级能力位。 */
export function holds(can: CapabilityReader, point: CapabilityPoint): boolean {
  return can(point);
}

/**
 * 任一能力位持有即为真，用于对齐路由的 any 口径（如节点列表 = node.view ∪ 管理类动作 ∪ node.exec）。
 * 一个都不传恒为 false（fail-closed）。
 */
export function holdsAny(can: CapabilityReader, ...points: readonly CapabilityPoint[]): boolean {
  return points.some((point) => can(point));
}
