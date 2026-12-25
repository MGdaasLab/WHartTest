/**
 * 对话页与快捷对话共用的按钮级能力位（docs/PERMISSION-ACTIONS.md §2，冻结清单，不得另起名字）。
 *
 * 前端只装配、不判权（CONTRACTS-v1 C1）：这里只把服务端下发的 uiCapabilities 读成布尔位来决定按钮显隐，
 * 写操作的最终判定仍在服务端。会话的查看 / 新建 / 发送随 project.view，不设 `chat.*` 点（清单 §5），
 * 所以这个表里没有它们；主会话专属提示词的编辑 / 恢复默认同样是登录用户的自助能力（服务端按 project.view 放行）。
 */
export interface ChatActionCaps {
  /** chat.prompt.create：新建 / 复制提示词模板。 */
  canCreatePrompt: boolean;
  /** chat.prompt.edit：编辑提示词模板。 */
  canEditPrompt: boolean;
  /** chat.prompt.delete：删除提示词模板。 */
  canDeletePrompt: boolean;
  /** approval.decide：对话内审批的「允许执行 / 拒绝」。 */
  canDecideApproval: boolean;
  /** plugin.edit：对话里的插件工坊模式、插件草稿卡与语音入口的插件管理动作。 */
  canBuildPlugin: boolean;
}

/** 能力位读取函数的形状（即 useComposition().can）。 */
export type CapabilityReader = (flag: string) => boolean;

export function chatActionCaps(can: CapabilityReader): ChatActionCaps {
  return {
    canCreatePrompt: can('chat.prompt.create'),
    canEditPrompt: can('chat.prompt.edit'),
    canDeletePrompt: can('chat.prompt.delete'),
    canDecideApproval: can('approval.decide'),
    canBuildPlugin: can('plugin.edit'),
  };
}

/**
 * 对话内审批动作（允许 / 拒绝 / 重签）是否展示（WHTEST-1270）。
 *
 * 口径：持审批裁决能力位（approval.decide）或当前查看者就是会话主人。对话会话按主人隔离可见，
 * 主人裁决的是自己这轮对话的工具调用——普通角色没有治理点也必须有审批出口；别人的会话仍由
 * 服务端按 approval.decide 强校验（前端只装配）。
 */
export function canDecideInChatApproval(input: {
  hasDecideCap: boolean;
  isSessionOwner: boolean;
}): boolean {
  return input.hasDecideCap || input.isSessionOwner;
}
