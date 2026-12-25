/**
 * 仪表盘各模块入口的可见性：它们都是跳转到对应页面的只读入口，与侧栏同一菜单的 capability 声明同口径
 * （routes.ts；docs/PERMISSION-ACTIONS.md §2。管理类动作在服务端已蕴含同资源 view，这里逐点列出 any 口径，不靠蕴含推断）。
 * 写入口不在这里——各页面按自己的操作级点显隐。前端只读服务端 uiCapabilities、不判权（CONTRACTS-v1 C1）。
 */
import { CAP, holds, holdsAny, type CapabilityReader } from '../../host/capabilities';

/**
 * 治理三页（成员 / 组织 / 角色）的读口径是 any：任一治理资源的写动作即放行全部三页的列表读接口，
 * 与服务端 _USERS_READ_POINTS / _ORGS_READ_POINTS / _ROLES_READ_POINTS 及 routes.ts 的同名常量逐点一致。
 * 本模块不能 import routes（那里装配着全部页面组件）：两处声明由 tests/dashboardGovernanceCards.test.ts 逐点对账。
 */
const GOVERNANCE_WRITE_POINTS = [
  CAP.user.create,
  CAP.user.edit,
  CAP.user.export,
  CAP.user.delete,
  CAP.org.create,
  CAP.org.edit,
  CAP.org.export,
  CAP.org.delete,
  CAP.role.create,
  CAP.role.edit,
  CAP.role.delete,
] as const;

export interface DashboardCaps {
  canChat: boolean;
  canProjects: boolean;
  canModels: boolean;
  canMcp: boolean;
  canSkills: boolean;
  canPlugins: boolean;
  canNodes: boolean;
  canNotifications: boolean;
  canOplogs: boolean;
  canUsers: boolean;
  canOrgs: boolean;
  canRoles: boolean;
}

export function dashboardCaps(can: CapabilityReader): DashboardCaps {
  return {
    // ai.chat 是服务端派生的历史展示能力位（随 project.view），不是权限点。
    canChat: can('ai.chat'),
    canProjects: holds(can, CAP.project.view),
    canModels: holds(can, CAP.aiModel.view),
    canMcp: holds(can, CAP.aiMcp.view),
    canSkills: holds(can, CAP.aiSkill.view),
    // 插件市场菜单按注册表归属认插件与授权两个资源：持其一即可进。
    canPlugins: holdsAny(can, CAP.plugin.view, CAP.license.view),
    canNodes: holdsAny(
      can,
      CAP.node.view,
      CAP.node.create,
      CAP.node.edit,
      CAP.node.delete,
      CAP.node.exec,
    ),
    canNotifications: holdsAny(can, CAP.notification.view, CAP.notification.edit),
    canOplogs: holds(can, CAP.oplog.read),
    // WHTEST-1207：治理三卡与侧栏菜单同口径（本模块 view ∪ 任一治理写点）——
    // 只持写点的细分角色侧栏有菜单，仪表盘就得有卡片入口。
    canUsers: holdsAny(can, CAP.user.view, ...GOVERNANCE_WRITE_POINTS),
    canOrgs: holdsAny(can, CAP.org.view, ...GOVERNANCE_WRITE_POINTS),
    canRoles: holdsAny(can, CAP.role.view, ...GOVERNANCE_WRITE_POINTS),
  };
}
