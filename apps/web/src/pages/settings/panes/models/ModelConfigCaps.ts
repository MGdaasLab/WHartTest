/**
 * 模型池的按钮级能力位（docs/PERMISSION-ACTIONS.md §2「智能中心 · ai.model」，冻结清单，不得另起名字）。
 *
 * 前端只装配、不判权（CONTRACTS-v1 C1）：这里只把服务端下发的 uiCapabilities 读成布尔位来决定按钮显隐，
 * 写操作与连接测试的最终判定仍在服务端。旧模块级点 `ai.model.manage` 由服务端在角色加载 / 保存时换算成
 * 这些操作级点并发布，前端不再读别名。
 */
export interface ModelActionCaps {
  /** ai.model.create：新建模型。 */
  canCreate: boolean;
  /** ai.model.edit：编辑模型、启停、模块路由。 */
  canEdit: boolean;
  /** ai.model.delete：删除模型。 */
  canDelete: boolean;
  /** ai.model.test：连接测试（卡片「测试」、批量测试、弹窗「测试连接」）。 */
  canTest: boolean;
}

/** 能力位读取函数的形状（即 useComposition().can）。 */
export type CapabilityReader = (flag: string) => boolean;

export function modelActionCaps(can: CapabilityReader): ModelActionCaps {
  return {
    canCreate: can('ai.model.create'),
    canEdit: can('ai.model.edit'),
    canDelete: can('ai.model.delete'),
    canTest: can('ai.model.test'),
  };
}
