/**
 * 流程参考（SOP 作为「地图」）在对话里的统一口径，快捷对话抽屉与完整对话页共用：
 * - 流程展示名与 id → 名称解析（自动命中的 usedSopId 只有 id，脚标名称按当前流程列表解析）；
 * - 消息脚标「参考：X」/ "Guide: X"：仅流程参考开启且有指定 / 自动命中的流程时显示；
 * - 旧「硬流程」执行遗留的步骤卡片（kind=sop_step）不再渲染，普通工具卡与子智能体卡照常展示。
 * 零依赖叶子（仅类型导入），便于单测复用。
 */
import type { Language } from '../../host/ThemeProvider';
import type { ChatMessage, ChatToolCall } from './ChatPage.types';

export interface GuideSopNameSource {
  id: string;
  name: string;
  nameEn?: string;
  builtin?: boolean;
}

/** 流程展示名：英文下内置流程优先 nameEn，其余用 name（配置胶囊与消息脚标同一规则）。 */
export function sopDisplayName(sop: GuideSopNameSource, language: Language): string {
  return language === 'en' && sop.builtin && sop.nameEn ? sop.nameEn : sop.name;
}

/** 按流程列表生成 id → 展示名 解析器；列表里找不到（已删除 / 尚未加载）时回落为 id 本身。 */
export function createSopNameResolver(
  sops: readonly GuideSopNameSource[],
  language: Language,
): (sopId: string) => string {
  const nameById = new Map(sops.map((sop) => [sop.id, sopDisplayName(sop, language)]));
  return (sopId) => nameById.get(sopId) ?? sopId;
}

export type GuideMessageFields = Pick<ChatMessage, 'sopMode' | 'sopId' | 'sopName' | 'usedSopId'>;

/** 脚标流程名：指定流程优先于自动命中；未开启或两者皆无时为 null（不显示脚标）。 */
export function resolveGuideName(
  message: GuideMessageFields,
  resolveSopName: (sopId: string) => string,
): string | null {
  if (!message.sopMode) return null;
  if (message.sopId) return message.sopName || resolveSopName(message.sopId);
  if (message.usedSopId) return resolveSopName(message.usedSopId);
  return null;
}

/** 消息脚标文案：「参考：X」/ "Guide: X" */
export function guideFootLabel(sopName: string, language: Language): string {
  return language === 'en' ? `Guide: ${sopName}` : `参考：${sopName}`;
}

export function visibleToolCalls(toolCalls: ChatToolCall[] | undefined): ChatToolCall[] {
  return (toolCalls ?? []).filter((call) => call.kind !== 'sop_step');
}

/** 判断工具调用列表里是否有成功落盘的 SOP 创建/修改动作（用于刷新流程设置与列表缓存）。 */
export function hasWorkflowSopWriteChange(
  toolCalls?: Array<Pick<ChatToolCall, 'name' | 'tool' | 'status' | 'output'>>,
): boolean {
  if (!toolCalls || toolCalls.length === 0) return false;
  return toolCalls.some((call) => {
    const key = call.tool || call.name;
    if (key !== 'wharttest__sop_save') return false;
    if (call.status && call.status !== 'done') return false;
    if (!call.output) return true;
    try {
      const parsed = JSON.parse(call.output) as { ok?: boolean };
      return parsed.ok !== false;
    } catch {
      return true;
    }
  });
}
