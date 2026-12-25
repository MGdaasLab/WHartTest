import AH from '../../utils/analysisHandoff.js';

/**
 * 变更对照「转交对话执行」占位的落库判定纯逻辑（WHTEST-1524 全量转交的收尾一块）：
 * 对话侧工具（wharttest__requirement_diff_analysis / _code_compare / _commit_impact）落库后，
 * 页面按 host.dataChanged 信号逐个重拉对应面板数据——产物已落库就清占位并回写 page-run 关闭
 * handoffPending，未落库保持占位。这里只做判定与键的拼拆，不发请求、不碰 DOM / i18n。
 */

/** 涉及转交占位的对照面板类别（与发起侧 savePageRun 的 kind 一致）。 */
export type HandoffKind = 'doc_diff' | 'compare_align' | 'commit_impact' | 'code_doc';

/**
 * 对照家族自己的 page-run kind 集合：占位行的终态回写与孤儿清理只归本家族的对账管，
 * 评审 / 拆解等其它视图的行（review_job / split_job / …）由它们自己的恢复流程消费，
 * 不能在这边顺手删（WHTEST-2399 / 2403 对账口径）。
 */
export const COMPARE_HANDOFF_KINDS: ReadonlySet<string> = new Set<HandoffKind>([
  'doc_diff',
  'compare_align',
  'commit_impact',
  'code_doc',
]);

export interface HandoffRunLike {
  status?: unknown;
  progress?: unknown;
}

export interface CommitImpactRunKey {
  /** CI.keyOf(commit)（仓库 × 完整 SHA）。 */
  commitKey: string;
  basePvId: string;
  targetPvId: string;
}

/**
 * 信号消费判定：只对真正变化的信号做出反应。
 * 首帧（上一值 === 当前值，含组件挂载初值）一律 false——恢复与直跑路径已有各自的加载行为。
 */
export function handoffSignalChanged(previous: number, signal: number): boolean {
  return Number(signal) !== Number(previous);
}

/**
 * 是否为等待收尾的转交占位行：running 且 progress 里带 handoffPending 真值。
 * 占位被认领 / 回写关闭（handoffPending: false）或行已终态后都返回 false。
 */
export function isHandoffRun(run: unknown): boolean {
  if (!run || typeof run !== 'object') return false;
  const rec = run as HandoffRunLike;
  if (String(rec.status || '') !== 'running') return false;
  const progress = rec.progress && typeof rec.progress === 'object' ? (rec.progress as Record<string, unknown>) : null;
  return Boolean(progress && progress.handoffPending);
}

/** 文档 × 修订对的差异分析转交占位键（与发起侧 AH.runKey('doc_diff', …) 同构）。 */
export function docDiffRunKey(documentId: string, fromVersionId: string, toVersionId: string): string {
  return AH.runKey('doc_diff', [documentId, fromVersionId, toVersionId]);
}

/** 项目版本对 × 语言的「AI 差异说明」转交占位键（与发起侧 AH.runKey('code_doc', …) 同构）：
 * 服务端按 版本对 × 语言 存一份文档，语言进键——切语言后不误判成同一次占位。 */
export function codeDocRunKey(targetPvId: string, basePvId: string, lang: string): string {
  return AH.runKey('code_doc', [targetPvId, basePvId, lang]);
}

/**
 * 拆提交影响分析的转交占位键（发起侧 `commit:${CI.keyOf(commit)}:${basePvId}->${targetPvId}`）：
 * 提交键里含 'id:' / 'name:' 前缀的冒号，所以版本对取最后一个冒号之后的段落；
 * 结构不符（旧格式 / 畸形键）返回 null，调用方照旧跳过、不猜。
 */
export function parseCommitImpactRunKey(runKey: unknown): CommitImpactRunKey | null {
  const raw = String(runKey || '');
  if (!raw.startsWith('commit:')) return null;
  const body = raw.slice('commit:'.length);
  const sep = body.lastIndexOf(':');
  if (sep <= 0) return null;
  const commitKey = body.slice(0, sep);
  const pair = body.slice(sep + 1);
  const arrow = pair.indexOf('->');
  if (arrow <= 0) return null;
  const basePvId = pair.slice(0, arrow);
  const targetPvId = pair.slice(arrow + 2);
  if (!commitKey || !basePvId || !targetPvId) return null;
  return { commitKey, basePvId, targetPvId };
}

/**
 * 产物是否已落库：按类别核对各自回读接口的原始响应。
 *  - doc_diff：compare/doc-diff/get 回了非空分析文本；
 *  - compare_align：compare/align/get 回了带报告的对照记录；
 *  - commit_impact：ai/prepare-commit-impact 命中缓存（cached: true + 分析对象）。
 * 探测失败 / 响应形状不符一律按未落库（false）处理：占位保持，宁可多等一轮。
 */
export function isArtifactLanded(kind: string, probe: unknown): boolean {
  const res = probe && typeof probe === 'object' && !Array.isArray(probe) ? (probe as Record<string, unknown>) : null;
  if (!res) return false;
  if (kind === 'doc_diff') {
    const analysis = asRecord(res.analysis);
    return typeof analysis?.text === 'string' && analysis.text.trim().length > 0;
  }
  if (kind === 'compare_align') {
    const comparison = asRecord(res.comparison);
    const report = comparison ? comparison.report : null;
    return Boolean(report) && typeof report === 'object';
  }
  if (kind === 'commit_impact') {
    return res.cached === true && Boolean(asRecord(res.analysis));
  }
  if (kind === 'code_doc') {
    // 差异说明读路径（host.project.changeDoc generate:false）：status=ready 且正文非空才算落库
    // （none / stale / empty / unavailable 都不算——占位保持等下一次信号）。
    const doc = asRecord(res.doc);
    return (
      res.status === 'ready' && typeof doc?.content === 'string' && doc.content.trim().length > 0
    );
  }
  return false;
}

/**「该不该清」合并判定：行还是等待收尾的转交占位，且这次重拉的面板数据说明产物已落库。 */
export function shouldClearHandoff(kind: string, run: unknown, probe: unknown): boolean {
  if (!isHandoffRun(run) || !isArtifactLanded(kind, probe)) return false;
  if (kind === 'compare_align') {
    // 重新对照时库里已有旧报告：仅当落库时间不早于本次占位开始时间，才视为新报告已落库。
    const rec = run as HandoffRunLike & { startedAt?: unknown };
    const startedMs = parseIsoMs(rec.startedAt);
    const comparison = asRecord((probe as Record<string, unknown> | null)?.comparison);
    const updatedMs = parseIsoMs(comparison?.updatedAt);
    if (startedMs > 0 && updatedMs > 0 && updatedMs < startedMs) return false;
  }
  return true;
}

function parseIsoMs(value: unknown): number {
  if (typeof value !== 'string' || !value.trim()) return 0;
  const ms = Date.parse(value);
  return Number.isFinite(ms) ? ms : 0;
}

/**
 * 转交失败的显式失败态（需码对照失败仍显示「核对中」的修复）：
 * 对话侧工具失败时不落产物、也不派 dataChanged 信号，占位行若还活着面板就只能一直
 * 「进行中」。失败按行状态收敛：行已终态 failed（对话侧工具回写，t-1135 同款口径）时
 * 返回可读错误（progress.error 优先），调用方清占位并给「失败 + 重试」；
 * running / done / 畸形行返回空串（done 走已落库回读，不是失败）。
 */
export function handoffFailureReason(run: unknown): string {
  if (!run || typeof run !== 'object') return '';
  const rec = run as HandoffRunLike;
  if (String(rec.status || '') !== 'failed') return '';
  const progress = rec.progress && typeof rec.progress === 'object' ? (rec.progress as Record<string, unknown>) : null;
  return String(progress?.error ?? '').trim();
}

/**
 * 转交占位行的终态失败归类（WHTEST-2399 中断收敛）：failed 与 cancelled（回合被停止 /
 * 超时取消，工具回写）都算「没跑成」——返回行状态与可读原因（progress.error 优先，
 * 空时用调用方的默认文案；两类状态的既有默认文案本就是「对话执行已中断，请重新发起」），
 * 调用方清占位给「失败/已中断 + 重试」；running / done / 畸形行返回 null。
 */
export function handoffTerminalFailure(
  run: unknown,
  defaultReason: string,
): { status: 'failed' | 'cancelled'; reason: string } | null {
  if (!run || typeof run !== 'object') return null;
  const rec = run as HandoffRunLike;
  const status = String(rec.status || '');
  if (status !== 'failed' && status !== 'cancelled') return null;
  const progress = rec.progress && typeof rec.progress === 'object' ? (rec.progress as Record<string, unknown>) : null;
  const reason = String(progress?.error ?? '').trim() || defaultReason;
  return { status: status as 'failed' | 'cancelled', reason };
}

function asRecord(value: unknown): Record<string, unknown> | null {
  return value && typeof value === 'object' && !Array.isArray(value) ? (value as Record<string, unknown>) : null;
}
