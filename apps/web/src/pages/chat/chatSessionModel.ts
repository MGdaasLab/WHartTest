/**
 * 思考等级随所选模型对齐的规则（WHTEST-716，零依赖叶子模块）。
 *
 * 模型的选择、保存与恢复不在这一份里——收口在 chatModelSelection.ts（按会话保存与恢复，WHTEST-707）。
 * 思考等级是 composer 级用户设置、服务端不按会话持久化：跨会话切换恢复模型时保留用户已设等级
 * （须在恢复模型合法列表内），刷新/首次同步/项目切换仍按模型默认对齐。
 */

/**
 * 恢复会话模型时是否保留用户已设的思考等级（WHTEST-716）——单一决定点。
 *
 * 等级是 composer 级用户设置、服务端不按会话持久化：真正的跨会话切换（sessionSwitch）
 * 且用户等级在恢复模型合法列表 levels 内时保留，否则回落模型默认等级 fallbackLevel。
 * 刷新/首次同步/项目切换由调用方传 sessionSwitch=false，一律按默认对齐。
 */
export function resolveSessionThinkingLevel(
  levels: readonly string[],
  fallbackLevel: string,
  currentLevel: string,
  sessionSwitch: boolean,
): string {
  return sessionSwitch && levels.includes(currentLevel) ? currentLevel : fallbackLevel;
}
