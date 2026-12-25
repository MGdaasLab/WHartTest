/**
 * 统一转交对话执行助手（t-1209，ui-automation 前端共享）：
 * - buildHandoff：跨页预检 → 服务端原子占位（acquire + 页面自生成的 handoffId + handoffPending）
 *   → openChat 自动发送（ref=同一条引用）；宿主在承接会话时登记 handoffId → 会话
 *   聚焦映射（apps/web host/pluginChatHandoffSessions），插件侧只持 handoffId 做「打开会话」入口。
 * - pollHandoffResult：轮询占位行的 progress 终态——对话工具把生成结果回填 progress.result
 *   （status=done）或失败说明（status=error）供页面取回；页面消费后删行，busy 防护随之解除。
 * - 两个纯生成流程的范围钥匙（ui-goal-suggest:* / ui-locator-suggest:*）由页面按自身状态
 *   派生（djb2 与对话工具 _djb2_hex 同一算法）；工具按占位内容匹配认领，不依赖模型转述钥匙。
 * 与「AI 生成用例」（cases/aiHandoff.ts）同一套口径：数据段围栏 / 清洗 / 防重入闸门沿用
 * aiHandoff，这里只收口「占位生命周期」这一段，页面组装提示词并消费结果。
 */
import { deletePageRun, openChat, pageRuns, savePageRun, type PageRunRow } from '../../api';
import { djb2Hex, sanitizeValue } from './cases/aiHandoff';

/** t-1209 两个纯生成流程的占位 kind（与 packages/ai 工具、store PAGE_RUN_KINDS 同名同源）。 */
export const GOAL_SUGGEST_PAGE_RUN_KIND = 'goal_suggest_job';
export const LOCATOR_SUGGEST_PAGE_RUN_KIND = 'locator_suggest_job';

/** 占位 busy（预检命中 / 原子 acquire 撞上存活行）：调用方映射成各自的双语拒绝文案。 */
export class HandoffBusyError extends Error {
  readonly code = 'handoff_busy';
}

export function isHandoffBusy(err: unknown): boolean {
  return err instanceof HandoffBusyError;
}

export interface ChatHandoffOptions {
  /** 占位 kind（casegen_job / repair_job / goal_suggest_job / locator_suggest_job …）。 */
  kind: string;
  runKey: string;
  /** 完整转交指令（数据段围栏由调用方经 aiHandoff.buildPrompt 组装）。 */
  prompt: string;
  /** 占位创建时的附加 progress 键（handoffPending 由助手统一加）。 */
  progress?: Record<string, unknown>;
  /** openChat 附加参数（如探索会话的 nodeId）。 */
  nodeId?: string;
  /** 系统执行会话标题（缺省回落服务端「插件任务」）。 */
  title?: string;
  /** 任务级工具白名单（只挂任务声明的工具）。 */
  tools?: string[];
}

export interface ChatHandoffResult {
  runKey: string;
  handoffId: string;
}

/**
 * 统一转交三步（t-1208 在 RunDetail 已按此行为落地，t-1209 收口为共享助手）：
 * 预检命中或原子 acquire 撞上存活占位抛 HandoffBusyError（调用方给双语拒绝文案）；
 * openChat 失败如实抛错并撤掉占位；成功返回转交引用。
 * 转交引用页面自生成、登记占位时就写进 progress.handoffId 并随 openChat 的 ref 传给宿主
 * （会话 handoffRef）：占位行与会话从出生起就是同一条链接，停止 / 出错 / 没执行就结束时
 * 平台回合结束的收口按引用必然找得到这一行，不再依赖 openChat 之后的最佳努力回写
 * （回写失败 / 回退跳页时占位行会成为收不了口的孤儿，阻塞同范围重新发起整整一个租期）。
 */
export async function buildHandoff(opts: ChatHandoffOptions): Promise<ChatHandoffResult> {
  try {
    const res = await pageRuns(opts.kind);
    if (res.runs.some((row) => row.kind === opts.kind && row.runKey === opts.runKey)) {
      throw new HandoffBusyError();
    }
  } catch (err) {
    if (isHandoffBusy(err)) throw err;
    // page-runs 瞬时失败不中断转交：竞态由服务端原子 acquire 收口。
  }
  const handoffId = newHandoffRef();
  const saved = await savePageRun({
    kind: opts.kind,
    runKey: opts.runKey,
    progress: { ...(opts.progress || {}), handoffId, handoffPending: true },
    acquire: true,
  }).catch(() => null);
  if (saved && saved.busy === true) {
    // 原子占位 busy：对方刚抢先占位（预检与写入之间的竞态窗口由此收口）。
    throw new HandoffBusyError();
  }
  const openOptions: { nodeId?: string; title?: string; tools?: string[]; ref?: string } = {
    ref: handoffId,
  };
  if (opts.nodeId) openOptions.nodeId = opts.nodeId;
  if (opts.title) openOptions.title = opts.title;
  if (opts.tools?.length) openOptions.tools = opts.tools;
  try {
    await openChat(opts.prompt, true, openOptions);
  } catch (err) {
    // 宿主拒绝（apiAllowlist 未生效 / 旧宿主）时如实抛错，不本地兜底；转交未成功撤掉占位。
    void deletePageRun(opts.kind, opts.runKey).catch(() => null);
    throw err;
  }
  return { runKey: opts.runKey, handoffId };
}

/** 页面自生成的转交引用（与宿主 pluginChatHandoff.newPluginChatHandoffId 同形状）；
 * 「AI 生成用例」弹窗的多批次转交同用这一份口径。 */
export function newHandoffRef(): string {
  const cryptoObj = typeof crypto !== 'undefined' ? crypto : undefined;
  if (cryptoObj && typeof cryptoObj.randomUUID === 'function') {
    return `handoff-${cryptoObj.randomUUID()}`;
  }
  return `handoff-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`;
}

/** 转交占位轮询的终态：done=工具已回填结果；error=工具回填的可读失败；gone=行已消失
 * （对话侧崩溃未回填 / 租期过期）；timeout=超出总预算；cancelled=调用方取消（静默）。 */
export type HandoffPollState<T> =
  | { state: 'done'; result: T }
  | { state: 'error'; message: string }
  | { state: 'gone' }
  | { state: 'timeout' }
  | { state: 'cancelled' };

export interface HandoffPollOptions<T> {
  kind: string;
  runKey: string;
  /** 从 progress 取结果的纯函数：返回 null 视为结果缺失（按可读失败收敛）。 */
  pick: (progress: Record<string, unknown>) => T | null;
  /** 轮询间隔（默认 1500ms）与总预算（默认 180s：模型生成 10–60s + 对话审批等待余量）。 */
  pollMs?: number;
  timeoutMs?: number;
  /** 组件卸载 / 弹窗关闭 / 切换会话时置 true：轮询立即以 cancelled 收敛。 */
  cancelled?: () => boolean;
  /** 注入等待函数（单测用）；默认 setTimeout。 */
  sleep?: (ms: number) => Promise<void>;
}

/**
 * 纯函数：按一次 page-runs 快照求值（单测口径）。返回 done=false 表示还在进行中；
 * 终态由调用方负责删行（统一在 pollHandoffResult 收口）。
 */
export function evaluateHandoffRuns<T>(
  rows: PageRunRow[],
  runKey: string,
  pick: (progress: Record<string, unknown>) => T | null,
): { done: boolean; outcome?: HandoffPollState<T> } {
  const row = rows.find((item) => item.runKey === runKey);
  if (!row) return { done: true, outcome: { state: 'gone' } };
  const progress = (row.progress || {}) as Record<string, unknown>;
  const status = String(progress.status || '');
  if (status === 'done') {
    const result = pick(progress);
    if (result !== null) return { done: true, outcome: { state: 'done', result } };
    return { done: true, outcome: { state: 'error', message: '' } };
  }
  if (status === 'error') {
    return { done: true, outcome: { state: 'error', message: String(progress.error || '') } };
  }
  return { done: false };
}

function defaultSleep(ms: number): Promise<void> {
  return new Promise((resolve) => {
    window.setTimeout(resolve, ms);
  });
}

/** 占位结果轮询（t-1209）：每 pollMs 查一次 ai/page-runs，直到工具回填终态 / 行消失 /
 * 超预算 / 调用方取消。终态（done / error / gone）消费后删占位；单次通道失败不收敛。
 */
export async function pollHandoffResult<T>(opts: HandoffPollOptions<T>): Promise<HandoffPollState<T>> {
  const pollMs = opts.pollMs ?? 1000; // 与执行详情活动 run 的 1s 轮询同口径。
  const timeoutMs = opts.timeoutMs ?? 180000;
  const sleep = opts.sleep ?? defaultSleep;
  const deadline = Date.now() + timeoutMs;
  for (;;) {
    if (opts.cancelled?.()) return { state: 'cancelled' };
    if (Date.now() >= deadline) return { state: 'timeout' };
    await sleep(pollMs);
    if (opts.cancelled?.()) return { state: 'cancelled' };
    let rows: PageRunRow[] = [];
    try {
      rows = (await pageRuns(opts.kind)).runs;
    } catch {
      continue; // 单次轮询通道失败不收敛，下一轮再试。
    }
    const evaluated = evaluateHandoffRuns(rows, opts.runKey, opts.pick);
    if (evaluated.done && evaluated.outcome) {
      void deletePageRun(opts.kind, opts.runKey).catch(() => null);
      return evaluated.outcome;
    }
  }
}

/* ---------- t-1209 两个纯生成流程的范围钥匙与占位载荷 ---------- */

/** 页面写进占位 progress.draft 的编辑器内容（工具认领后转 ai/prepare-goal 的 draft 入参）。 */
export interface GoalDraftContent {
  name?: string;
  description?: string;
  preconditions?: string;
  steps?: ({ name?: string; action?: string; value?: string; expected?: string; disabled?: boolean } | null)[] | null;
}

/** 草稿指纹：字段清洗单行后按固定顺序拼接（跨语言只作页面自身钥匙，不与工具比对）。 */
export function goalDraftFingerprint(draft: GoalDraftContent): string {
  const parts = [
    sanitizeValue(draft.name || '', 200),
    sanitizeValue(draft.description || '', 200),
    sanitizeValue(draft.preconditions || '', 200),
  ];
  for (const step of Array.isArray(draft.steps) ? draft.steps : []) {
    if (!step) continue;
    parts.push(
      [
        step.disabled ? '1' : '0',
        sanitizeValue(step.name || '', 120),
        sanitizeValue(step.action || '', 40),
        sanitizeValue(step.value || '', 200),
        sanitizeValue(step.expected || '', 200),
      ].join('|'),
    );
  }
  return parts.join('\n');
}

/** 目标建议占位钥匙：已存用例按 caseId；未保存草稿按编辑器内容指纹（djb2）。 */
export function goalSuggestRunKey(caseId: string, draft: GoalDraftContent): string {
  if (caseId) return `ui-goal-suggest:${caseId}`;
  return `ui-goal-suggest:draft:${djb2Hex(goalDraftFingerprint(draft))}`;
}

/** 定位推荐占位钥匙：意图 + DOM 快照指纹（同输入同钥匙，天然去重；快照只取前 400 字）。 */
export function locatorSuggestRunKey(intent: string, domSnapshot: string): string {
  return `ui-locator-suggest:${djb2Hex(`${sanitizeValue(intent, 200)}|${sanitizeValue(domSnapshot, 400)}`)}`;
}
