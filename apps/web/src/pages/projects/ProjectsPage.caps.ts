/**
 * 项目管理页的写入口能力（docs/PERMISSION-ACTIONS.md §2「项目管理」）。
 *
 * 按操作级点拆开：新建 = project.create、编辑基本信息 = project.edit、归档 / 恢复 = project.archive、
 * 删除 = project.delete；成员与策略沿用各自的 manage 点（本就未拆）。只读入口随 project.view（页面本身的可见口径）。
 * 前端只读服务端 uiCapabilities、不判权（CONTRACTS-v1 C1）。
 */
import { CAP, holds, type CapabilityReader } from '../../host/capabilities';

export interface ProjectDisplayFlags {
  canCreate: boolean;
  canEdit: boolean;
  canArchive: boolean;
  canDelete: boolean;
  canManageMembers: boolean;
  canManagePolicy: boolean;
}

export function projectDisplayFlags(can: CapabilityReader): ProjectDisplayFlags {
  return {
    canCreate: holds(can, CAP.project.create),
    canEdit: holds(can, CAP.project.edit),
    canArchive: holds(can, CAP.project.archive),
    canDelete: holds(can, CAP.project.delete),
    canManageMembers: holds(can, CAP.projectMember.manage),
    canManagePolicy: holds(can, CAP.projectPolicy.manage),
  };
}
