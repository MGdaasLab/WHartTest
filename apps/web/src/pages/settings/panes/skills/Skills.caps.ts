import type { ItemScope, SkillRecord } from './SkillsApi';

/**
 * 技能的按钮级能力位（docs/PERMISSION-ACTIONS.md §2「智能中心 · ai.skill」，冻结清单，不得另起名字）。
 *
 * 前端只装配、不判权（CONTRACTS-v1 C1）：这里只把服务端下发的 uiCapabilities 读成布尔位来决定按钮显隐，
 * 写操作与连接测试的最终判定仍在服务端。旧模块级点 `ai.skill.manage` 由服务端在角色加载 / 保存时换算成
 * 这些操作级点并发布，前端不再读别名。
 *
 * 私有项是登录用户的自助能力（AGENTS §3.10，不设点）：严格私有，列表里看得到的私有项必然是本人的，
 * 所以对私有项的修改 / 启停 / 卸载 / 从 SkillHub 安装一律放行；公共项才按动作点收口。
 */
export interface SkillActionCaps {
  /** ai.skill.create：新建 / 导入、从 SkillHub 安装。把私有项改为公共等于新建公共项，同样需要它。 */
  canCreate: boolean;
  /** ai.skill.edit：修改、启停、调整范围、更新包、配置 SkillHub。 */
  canEdit: boolean;
  /** ai.skill.delete：删除 / 卸载。 */
  canDelete: boolean;
  /** ai.skill.test：SkillHub 连接测试。 */
  canTest: boolean;
}

/** 能力位读取函数的形状（即 useComposition().can）。 */
export type CapabilityReader = (flag: string) => boolean;

export function skillActionCaps(can: CapabilityReader): SkillActionCaps {
  return {
    canCreate: can('ai.skill.create'),
    canEdit: can('ai.skill.edit'),
    canDelete: can('ai.skill.delete'),
    canTest: can('ai.skill.test'),
  };
}

function ownPrivate(item: Pick<SkillRecord, 'scope'>): boolean {
  return item.scope === 'private';
}

/** 修改、启停、更新包。 */
export function canEditSkill(skill: Pick<SkillRecord, 'scope'>, caps: SkillActionCaps): boolean {
  return ownPrivate(skill) || caps.canEdit;
}

/** 删除 / 卸载。 */
export function canDeleteSkill(skill: Pick<SkillRecord, 'scope'>, caps: SkillActionCaps): boolean {
  return ownPrivate(skill) || caps.canDelete;
}

/**
 * 行内可见范围开关：私有改公共等于新建公共项（ai.skill.create），公共改私有是调整范围（ai.skill.edit）。
 * 私有项的所有者也不能自行把项改成公共（公共项需管理点，口径同服务端 public_item_forbidden）。
 */
export function canSwitchSkillScope(skill: Pick<SkillRecord, 'scope'>, caps: SkillActionCaps): boolean {
  return skill.scope === 'private' ? caps.canCreate : caps.canEdit;
}

/**
 * 弹窗里的可见范围单选：更新已有技能时始终保留它当前的范围（不然无法原样保存），
 * 「公共」只在可新建公共项（ai.skill.create）时提供；没有时只剩「私有」，提交也只会带 private。
 */
export function skillScopeOptions(canCreate: boolean, current?: ItemScope | null): ItemScope[] {
  const options: ItemScope[] = [];
  if (canCreate || current === 'public') options.push('public');
  options.push('private');
  return options;
}
