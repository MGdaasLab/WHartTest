import type { Language } from '../../../types';

/**
 * 用例切片「AI 生成转交对话」流程的切片独占文案（zh / en 强类型成对；t-1122 + 导入来源恢复）：
 *
 * 弹窗主文案（aiGenTitle / aiGenSource* / aiGenGoalLabel / aiGenRun / aiGenHandoffNotice…）
 * 收敛在共享 Copy（src/i18n/index.ts）；这里只有「执行节点」标签、无在线节点提示、弹窗内
 * 参考清单的加载进度 / 勾选文案与导入清单树的兜底组名（未关联文档 / 未分配）；
 * 下拉占位与可用性提示复用共享 Copy 的 nodeNone / nodeAllOffline 系列。
 */
export interface CasesSliceCopy {
  /** 「执行节点」下拉标签（与发起执行弹窗 runNodeLabel 同词，转交参数来源之一）。 */
  aiGenNodeLabel: string;
  /** 没有在线执行节点：可读提示且不发起转交（探页参数缺节点）。 */
  aiGenNoNode: string;
  /** 弹窗内参考用例清单的加载进度（拉取中「已加载 X / N 条」，拉全后「共 N 条」；总量未知为空串）。 */
  loadedCount: (loaded: number, total: number) => string;
  /** 头部已选计数（t-1316 起无上限，仅显示条数）。 */
  selectedCount: (selected: number) => string;
  /** 分批转交进度（t-1316）：已发起 / 总批数。 */
  aiGenBatchProgress: (done: number, total: number) => string;
  /** 头部「全选」即全量条目（清单一次拉全，无部分加载态）。 */
  selectAll: string;
  fetchingList: string;
  /** 互操作来源没勾选条目就转交的可读提示。 */
  aiGenPickItems: string;
  /** 跨插件导入来源清单为空 / 提供方无条目（interop 通道）。 */
  interopEmpty: string;
  /** 导入清单树：无文档归属条目的兜底文档组（固定整树垫底）。 */
  noDocumentGroup: string;
  /** 导入清单树：有文档无模块条目的兜底模块组（组内固定垫底）。 */
  unassignedGroup: string;
  /** 全部版本范围下清单行未分配项目版本的标签（版本范围挑选口径）。 */
  noVersion: string;
}

const zh: CasesSliceCopy = {
  aiGenNodeLabel: '执行节点',
  aiGenNoNode: '没有在线的执行节点，无法探真实页面：请先在「执行节点」页面启动节点后再转交 AI 生成。',
  loadedCount: (loaded, total) => (total > 0 ? (loaded < total ? `已加载 ${loaded} / ${total} 条` : `共 ${total} 条`) : ''),
  selectedCount: (selected) => `已选 ${selected} 条`,
  aiGenBatchProgress: (done, total) => `已转交 ${done} / ${total} 批（未完成批次按模型并发排队执行）`,
  selectAll: '全选',
  fetchingList: '正在拉取列表…',
  aiGenPickItems: '请先勾选要参考的条目，再转交 AI 生成。',
  interopEmpty: '来源清单为空，没有可导入的条目。',
  noDocumentGroup: '未关联文档',
  unassignedGroup: '未分配',
  noVersion: '未分配版本',
};

const en: CasesSliceCopy = {
  aiGenNodeLabel: 'Execution node',
  aiGenNoNode: 'No online execution nodes to probe the real page: start a node on the Execution Nodes page first, then hand off to AI generation.',
  loadedCount: (loaded, total) => (total > 0 ? (loaded < total ? `Loaded ${loaded} / ${total}` : `${total} items`) : ''),
  selectedCount: (selected) => `Selected ${selected}`,
  aiGenBatchProgress: (done, total) => `Handed off ${done} / ${total} batches (pending batches queue by model concurrency)`,
  selectAll: 'Select all',
  fetchingList: 'Fetching list…',
  aiGenPickItems: 'Pick the items to reference before handing off.',
  interopEmpty: 'The source list is empty; nothing to import.',
  noDocumentGroup: 'No document',
  unassignedGroup: 'Unassigned',
  noVersion: 'No version',
};

export const casesSliceCopy: Record<Language, CasesSliceCopy> = { zh, en };