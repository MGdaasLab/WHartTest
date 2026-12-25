/**
 * 「AI 修复并重试」转交对话执行的共享链路（t-1378，从 RunDetail 提取；执行详情与执行记录
 * 列表行共用同一实现，提示词文案不复制）：
 * - REPAIR_PAGE_RUN_KIND / repairRunKey：占位 kind 与范围钥匙（与对话工具
 *   wharttest__ui_case_repair 同构，t-1208 原口径原样迁出）；
 * - collectFailedCases / runHasFailures / canStartRunRepair：失败用例收集与入口能力判定
 *   （详情页同口径：whart-ui 引擎不提供 AI 修复入口；存在失败用例——详情结果优先，
 *   缺结果时回落结果汇总的失败 / 异常计数——才显示）；
 * - buildRepairPairs：失败上下文要点（运行编号 / 失败步骤 / 定位器 / 最后页面）收进
 *   aiHandoff 数据段围栏；
 * - startCaseRepair：组装提示词（复用宿主 i18n 的 diagnoseHandoffPrompt 模板）→ 统一转交
 *   助手（t-1209 buildHandoff：预检 / 原子占位 / openChat 自动发送 / handoffId 回写）→
 *   轻量 toast 收尾（t-1219 口径，成功提示附「打开会话」）；busy（同范围已有存活占位）与
 *   宿主拒绝分别映射回详情页同款可读文案，不向上抛错。
 * 调用方只负责防重入闸门（createGate）与失败用例的选取。
 */
import { Button } from 'antd';
import type { ReactNode } from 'react';
import { errorMessage, openChatSession } from '../../../api';
import type { Copy as CopyDict } from '../../../i18n';
import type { Language, Run, RunCaseResult } from '../../../types';
import { buildPrompt, sanitizeValue } from '../cases/aiHandoff';
import { buildHandoff, isHandoffBusy } from '../chatHandoff';
import { runDetailSliceCopy } from './i18nDetail';

/** AI 修复占位的 page-run kind（与对话工具 wharttest__ui_case_repair 同构，t-1208）。 */
export const REPAIR_PAGE_RUN_KIND = 'repair_job';

/** 修复占位的范围钥匙：runId × caseId（详情页与列表行同一把钥匙，防并发重复转交）。 */
export const repairRunKey = (runId: string, caseId: string): string => 'ui-repair:' + runId + ':' + caseId;

/** 用例级失败判定（详情页 caseFailed 同口径）。 */
export function isCaseFailed(status: unknown): boolean {
  return status === 'failed' || status === 'error';
}

/** 收集执行详情里的失败用例（列表行数据不带 results 时为空数组）。 */
export function collectFailedCases(run: Run | null): RunCaseResult[] {
  return (run?.results || []).filter((c) => isCaseFailed(c.status));
}

/** 存在失败用例：详情结果优先，缺结果时回落结果汇总的失败 / 异常计数。 */
export function runHasFailures(run: Run | null): boolean {
  if (!run) return false;
  if (collectFailedCases(run).length > 0) return true;
  return (Number(run.failed) || 0) + (Number(run.error) || 0) > 0;
}

/**
 * 「AI 修复并重试」入口能力判定（与详情页同口径）：whart-ui 引擎无步骤上下文、详情页本就
 * 不展示修复入口，列表行同样不给；存在失败用例才显示。
 */
export function canStartRunRepair(run: Run | null): boolean {
  return !!run && run.engine !== 'whart-ui' && runHasFailures(run);
}

/** 按用例 ID 找详情结果里的失败用例（未找到返回 null）。 */
function findFailedCase(run: Run | null, caseId: string): RunCaseResult | null {
  return (run?.results || []).find((c) => c.caseId === caseId) || null;
}

/**
 * 组装修复转交的数据段参数（t-1208 原口径，从 RunDetail 原样迁出）：转交提示词只引用
 * 失败上下文要点，真正的上下文聚合、模型分析与修复落库都由对话工具 wharttest__ui_case_repair
 * 完成；stepNo 为 0 表示自动取第一个失败步骤。
 */
export function buildRepairPairs(
  runId: string,
  run: Run | null,
  caseId: string,
  stepNo: number,
): Array<[string, string]> {
  const failedCase = findFailedCase(run, caseId);
  const failedStep = (stepNo > 0 ? (failedCase?.steps || []).find((st) => st.no === stepNo) : null)
    || (failedCase?.steps || []).find((st) => isCaseFailed(st.status))
    || null;
  const pairs: Array<[string, string]> = [
    ['tool', 'wharttest__ui_case_repair'],
    ['runId', runId],
    ['caseId', caseId],
    ['runKey', repairRunKey(runId, caseId)],
    ['stepNo', String(stepNo || 0)],
    ['runCode', String(run?.code || '')],
    ['caseCode', String(failedCase?.code || '')],
    ['caseName', String(failedCase?.name || '')],
    ['engine', String(run?.engine || 'playwright')],
  ];
  if (failedStep) {
    pairs.push(['failedStepNo', String(failedStep.no)]);
    pairs.push(['failedMessage', String(failedStep.message || '').slice(0, 300)]);
    const used = failedStep.usedLocator;
    if (used && used.strategy && used.value) {
      pairs.push(['failedLocator', used.strategy + ': ' + used.value]);
    }
  }
  if (failedCase?.lastUrl) pairs.push(['lastUrl', String(failedCase.lastUrl)]);
  return pairs;
}

/** antd App.useApp() 的 message 最小结构面（转交结果 toast 与失败提示都经它）。 */
export interface CaseRepairMessenger {
  info(content: ReactNode): void;
  error(content: ReactNode): void;
}

export interface StartCaseRepairOptions {
  /** 失败执行的 runId（点击那一刻快照）。 */
  runId: string;
  /** 失败执行快照（含 results 详情数据；列表行入口先 runs/get 取详情再传入）。 */
  run: Run | null;
  /** 要修复的失败用例 ID。 */
  caseId: string;
  /** 失败步骤号（0 = 自动取第一个失败步骤，详情页与列表行同口径）。 */
  stepNo: number;
  /** AntdApp.useApp() 的 message。 */
  message: CaseRepairMessenger;
  /** 当前语言（errorMessage 与 toast 文案）。 */
  lang: Language;
  /** 宿主公共文案（diagnoseHandoffPrompt / diagnoseOpenSession / diagnoseHandoffBusy）。 */
  copy: CopyDict;
  /** 打开转交会话（host.openChatSession 按 handoffId 聚焦）。 */
  onOpenSession: (handoffId: string) => void;
}

/**
 * 单条失败用例的修复转交（t-1208 链路 + t-1219 toast 口径，详情页与列表行共用）：
 * 组装提示词（数据段围栏内带失败上下文要点）→ 统一转交助手（预检 / 原子占位 / openChat
 * 自动发送 / handoffId 回写）→ 轻量 toast 收尾；不再弹转交模态框（t-1219），拿得到
 * handoffId 时提示里附「打开会话」动作，入口不丢。
 */
export async function startCaseRepair(opts: StartCaseRepairOptions): Promise<void> {
  const { runId, run, caseId, stepNo, message, lang, copy, onOpenSession } = opts;
  const prompt = buildPrompt('ui_repair', buildRepairPairs(runId, run, caseId, stepNo), [], copy.diagnoseHandoffPrompt);
  const failedCase = findFailedCase(run, caseId);
  try {
    const handed = await buildHandoff({
      kind: REPAIR_PAGE_RUN_KIND,
      runKey: repairRunKey(runId, caseId),
      prompt,
      title: copy.diagnoseTitle,
      tools: ['wharttest__ui_case_repair'],
      progress: {
        runCode: String(run?.code || '').slice(0, 40),
        caseCode: String(failedCase?.code || '').slice(0, 40),
        caseName: sanitizeValue(failedCase?.name || '', 120),
      },
    });
    // 转交已在后台完成：只出轻量 toast（与详情页同一文案，t-1219）。
    const handoffId = handed.handoffId || '';
    message.info(
      <span>
        <span>{runDetailSliceCopy(lang).diagnoseHandoffToast}</span>
        {handoffId ? (
          <>
            {' '}
            <Button variant="text" color="default" onClick={() => onOpenSession(handoffId)}>
              {copy.diagnoseOpenSession}
            </Button>
          </>
        ) : null}
      </span>,
    );
  } catch (err) {
    // 同范围已有存活占位给详情页同款可读拒绝；其余宿主 / 通道错误如实透出。
    if (isHandoffBusy(err)) message.error(copy.diagnoseHandoffBusy);
    else message.error(errorMessage(err, lang));
  }
}
