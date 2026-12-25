/**
 * 流式请求收尾判定（零依赖叶子模块，apps/web/tests 用 node:test 直接驱动）。
 *
 * 一次流式请求（`sendMessageStream` 与审批续跑 `resumeApprovalStream` 同一口径）落定后，前端要回答的
 * 只有一个问题：这是哪一种结束？
 * - completed：服务端给了 done，回合完整；
 * - stopped：用户点了「停止」（AbortController.signal 已 aborted）；
 * - unloading：文档正在卸载（刷新 / 整页跳转 / 开发服务器整页重载），浏览器连带中断了在途请求；
 * - interrupted：页面还在，但连接被中途截断（代理 / 网络断流、服务端提前收尾），已收到的输出仍有价值；
 * - failed：真正的请求失败（HTTP 错误、尚未收到任何输出就断掉）。
 *
 * 把判定从 ChatStreamStore 里拆出来，是因为「浏览器在卸载时以 AbortError 中断 fetch、且 signal 并未
 * aborted」这一形态此前被当成用户停止处理：在途标记被顺手清掉，刷新后 WHTEST-994 的「继续生成」
 * 永远不会出现——用户看到的就是回复莫名停在半截。
 */

export type StreamSettlement = 'completed' | 'stopped' | 'unloading' | 'interrupted' | 'failed';

export interface StreamSettlementInput {
  /** onDone 已触发（服务端已给出完整会话）。 */
  completed: boolean;
  /** 用户显式「停止」：AbortController.signal 已 aborted。 */
  signalAborted: boolean;
  /** 文档正在卸载（pagehide 已触发）。 */
  documentUnloading: boolean;
  /** 本回合是否已收到过输出（正文 / 思考 / 工具卡）。 */
  receivedOutput: boolean;
  /** 请求抛出的异常；读尽而未抛错为 null。 */
  error: unknown;
}

/** 浏览器中止 fetch 的 AbortError（DOMException 不继承 Error，按 name 判定）。 */
export function isAbortErrorName(err: unknown): boolean {
  return Boolean(err && typeof err === 'object' && (err as { name?: string }).name === 'AbortError');
}

/** 传输层中断：浏览器中止（AbortError）或 fetch 网络错误（TypeError: Failed to fetch）。 */
export function isTransportInterruption(err: unknown): boolean {
  return isAbortErrorName(err) || err instanceof TypeError;
}

export function resolveStreamSettlement(input: StreamSettlementInput): StreamSettlement {
  const { completed, signalAborted, documentUnloading, receivedOutput, error } = input;
  if (completed) return 'completed';
  // 只有 signal 已 aborted 才是用户点了「停止」：浏览器在文档卸载时同样以 AbortError 中断 fetch。
  if (signalAborted) return 'stopped';
  if (documentUnloading) return 'unloading';
  // 已有输出的传输中断不是失败：内容保留并按「已停止」与服务端对齐，且不清在途标记（可续跑）。
  if (receivedOutput && (error === null || isTransportInterruption(error))) return 'interrupted';
  return 'failed';
}
