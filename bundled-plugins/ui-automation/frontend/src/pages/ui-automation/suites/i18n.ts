import type { Language } from "../../../types";

/**
 * 测试套件切片独占文案（zh / en 强类型成对）。
 *
 * 列表列头 / 空态 / 编辑弹窗主文案 / 统一列表搜索与空提示 / 失败即停与删除确认
 * （newSuite、suiteCreateTitle、suiteCasesHeading、suitePickEmpty、confirmDeleteSuite…）
 * 已随公共层迁入 src/i18n 的 Copy；这里只补共享层没有的键。
 */
export interface SuitesSliceCopy {
  /** 统一列表已选行的执行顺序号提示（旧 UI 只显示数字，React 化后补可读名称）。 */
  orderBadge: (n: number) => string;
  /** 树形勾选清单的兜底分组名（t-1285，与 AI 生成导入页签同口径）。 */
  noDocumentGroup: string;
  unassignedGroup: string;
  /** 已选顺序列表为空的提示。 */
  pickedEmpty: string;
}

const zh: SuitesSliceCopy = {
  orderBadge: (n) => `执行顺序 ${n}`,
  noDocumentGroup: '未关联文档',
  unassignedGroup: '未分配',
  pickedEmpty: '尚未勾选用例：在上方树中勾选即按顺序加入。',
};

const en: SuitesSliceCopy = {
  orderBadge: (n) => `Execution order ${n}`,
  noDocumentGroup: 'No document',
  unassignedGroup: 'Unassigned',
  pickedEmpty: 'No cases selected yet: check cases in the tree above to add them in order.',
};

export const SUITES_SLICE_COPY: Record<Language, SuitesSliceCopy> = { zh, en };

export function suitesCopy(lang: Language): SuitesSliceCopy {
  return SUITES_SLICE_COPY[lang] || zh;
}