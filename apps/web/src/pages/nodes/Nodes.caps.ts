/**
 * 执行节点页的能力位（docs/PERMISSION-ACTIONS.md §2「执行节点」）。
 *
 * - 列表 / 在线状态：节点列表读接口是 any 口径（node.view ∪ 管理类动作 ∪ node.exec），逐点列出、不靠蕴含推断；
 * - 接入节点 = 签发连接令牌：公共节点需 node.create，私有令牌只需 node.exec；
 * - 切换可见范围 = node.edit；吊销（删除节点）= node.delete —— 本人可见的私有节点是自助能力，由调用方另行放行。
 * 前端只读服务端 uiCapabilities、不判权（CONTRACTS-v1 C1）。
 */
import { CAP, holds, holdsAny, type CapabilityReader } from '../../host/capabilities';

export interface NodeCaps {
  canView: boolean;
  canCreate: boolean;
  canEdit: boolean;
  canDelete: boolean;
  canExec: boolean;
  canPackageManage: boolean;
}

export function nodeCaps(can: CapabilityReader): NodeCaps {
  return {
    canView: holdsAny(
      can,
      CAP.node.view,
      CAP.node.create,
      CAP.node.edit,
      CAP.node.delete,
      CAP.node.exec,
    ),
    canCreate: holds(can, CAP.node.create),
    canEdit: holds(can, CAP.node.edit),
    canDelete: holds(can, CAP.node.delete),
    canExec: holds(can, CAP.node.exec),
    canPackageManage: holds(can, CAP.node.packageManage),
  };
}
