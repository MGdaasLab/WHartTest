/**
 * 流程 SOP 的按钮级能力位（docs/PERMISSION-ACTIONS.md §2「智能中心 · sop」，冻结清单，不得另起名字）。
 *
 * 前端只装配、不判权（CONTRACTS-v1 C1）：这里只把服务端下发的 uiCapabilities 读成布尔位来决定按钮显隐，
 * 写操作的最终判定仍在服务端。旧模块级点 `ai.model.manage` 由服务端在角色加载 / 保存时换算成这些操作级点
 * 并发布，前端不再读别名。
 *
 * 本页不区分公共 / 私有流程（记录没有范围字段），所以私有流程的自助只经对话工具，这里一律按动作点收口。
 */
export interface SopActionCaps {
  /** sop.create：新建 / 复制。 */
  canCreate: boolean;
  /** sop.edit：编辑、设为默认、调整范围。 */
  canEdit: boolean;
  /** sop.delete：删除。 */
  canDelete: boolean;
}

/** 能力位读取函数的形状（即 useComposition().can）。 */
export type CapabilityReader = (flag: string) => boolean;

export function sopActionCaps(can: CapabilityReader): SopActionCaps {
  return {
    canCreate: can('sop.create'),
    canEdit: can('sop.edit'),
    canDelete: can('sop.delete'),
  };
}

/**
 * 详情表单是否只读：新建随 sop.create、修改已有流程随 sop.edit；系统内置模板任何人都不可改。
 */
export function isSopReadOnly(
  caps: SopActionCaps,
  record: { builtin: boolean } | null,
  isCreating: boolean,
): boolean {
  if (isCreating) return !caps.canCreate;
  return record === null || record.builtin || !caps.canEdit;
}
