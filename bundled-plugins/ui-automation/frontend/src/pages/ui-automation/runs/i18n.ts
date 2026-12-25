import type { Language } from '../../../types';

/**
 * 执行记录列表 / 发起执行弹窗的切片文案。
 *
 * 旧 ui/i18n.js 里 runs 相关的键（列表列头、空态、发起执行表单、节点 / 环境 / 引擎提示、
 * 删除确认、发起成功 / 触发失败 toast 等）已随公共层迁入 src/i18n 的 Copy 接口，
 * 这里只补本切片新增、公共层没有的键；zh / en 强类型成对。
 */
export interface RunsCopy {
  /** 行操作「查看详情」的可读名称（旧版只有图标按钮）。 */
  viewDetail: string;
  /** 工具条「批量删除（N）」按钮文案（N = 当前页选中数，选中才出现）。 */
  batchDeleteLabel: (count: number) => string;
  /** 批量删除确认正文：含数量，声明连带截图 / trace 且不可恢复。 */
  confirmBatchDeleteRuns: (count: number) => string;
  /** 批量删除成功提示（含成功删除数量；已删除 / 不存在按成功计）。 */
  batchDeleted: (count: number) => string;
  /** 批量删除结束后的失败提示（含失败数量）。 */
  batchDeleteFailed: (count: number) => string;
  /** 「总数」列的悬浮口径（通过 / 失败 / 异常 / 总数，WHTEST-2413 与接口测试执行记录统一）。 */
  runRatioSummary: (passed: number, failed: number, error: number, total: number) => string;
  /** 名称列副行：本次执行选择的用例数（接口测试的组成副行同位）。 */
  runCasesSub: (count: number) => string;
  /** 行操作「AI 修复并重试」点了但详情里已无失败用例（执行被重跑覆盖等）的可读提示。 */
  runRepairNoFailedCase: string;
}

export const RUNS_COPIES: Record<Language, RunsCopy> = {
  zh: {
    viewDetail: '查看详情',
    batchDeleteLabel: (count) => `批量删除（${count}）`,
    confirmBatchDeleteRuns: (count) => `将永久删除 ${count} 条执行记录及其截图/trace，不可恢复。`,
    batchDeleted: (count) => `已删除 ${count} 条执行记录`,
    batchDeleteFailed: (count) => `${count} 条删除失败`,
    runRatioSummary: (passed, failed, error, total) => `通过 ${passed} · 失败 ${failed} · 异常 ${error} · 总数 ${total}`,
    runCasesSub: (count) => `${count} 个用例`,
    runRepairNoFailedCase: '该次执行当前没有失败用例，无需 AI 修复。',
  },
  en: {
    viewDetail: 'View detail',
    batchDeleteLabel: (count) => `Delete selected (${count})`,
    confirmBatchDeleteRuns: (count) => `This will permanently delete ${count} run(s) with their screenshots/traces. This cannot be undone.`,
    batchDeleted: (count) => `Deleted ${count} run(s)`,
    batchDeleteFailed: (count) => `Failed to delete ${count} run(s)`,
    runRatioSummary: (passed, failed, error, total) => `Passed ${passed} · Failed ${failed} · Error ${error} · Total ${total}`,
    runCasesSub: (count) => `${count} case(s)`,
    runRepairNoFailedCase: 'This run currently has no failed cases; nothing to repair with AI.',
  },
};

export function runsCopy(lang: Language): RunsCopy {
  return RUNS_COPIES[lang] || RUNS_COPIES.zh;
}