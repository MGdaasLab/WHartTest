/**
 * `host.ai.complete` / `host.ai.cancel`（插件页面经 T2 桥接调用默认对话模型）的零依赖叶子：
 * `apps/web/tests/pluginAiBridge.test.ts` 由 node --test 直接执行本文件。
 *
 * SDK 的 `validateAndHandleT2Message` 默认把宿主处理器抛出的一切异常改写为 `INTERNAL_ERROR`；
 * 插件需要区分「用户在哪一侧停止了这次调用」才能收口自己的生成任务，所以在应答发回 iframe 之前，
 * 仅按白名单把这两种停止码补回 `error.code`。
 */

import type { BridgeReplyLike } from './pluginDownload';

export const PLUGIN_AI_ERROR_CODES = ['plugin_ai_stopped', 'plugin_ai_cancelled'] as const;
export type PluginAiErrorCode = (typeof PLUGIN_AI_ERROR_CODES)[number];

const AI_CODE_SET: ReadonlySet<string> = new Set(PLUGIN_AI_ERROR_CODES);

export function isPluginAiErrorCode(code: unknown): code is PluginAiErrorCode {
  return typeof code === 'string' && AI_CODE_SET.has(code);
}

export interface PluginAiFailure {
  code?: PluginAiErrorCode;
}

/** 仅对白名单内的停止码补回 `reply.error.code`；其余未知/内部异常保持 `INTERNAL_ERROR`。 */
export function restorePluginAiErrorCode<TReply extends BridgeReplyLike>(
  reply: TReply | null,
  failure: PluginAiFailure,
): TReply | null {
  if (!reply || reply.ok || !reply.error || !failure.code) return reply;
  if (!isPluginAiErrorCode(failure.code)) return reply;
  return { ...reply, error: { ...reply.error, code: failure.code } };
}

/** 一次 AI 调用的关联 id 上限：插件每发起一次 `host.ai.complete` 自带一个。 */
export const PLUGIN_AI_CALL_ID_MAX_CHARS = 64;
const CALL_ID_PATTERN = /^[A-Za-z0-9_-]+$/;

/** `host.ai.cancel` 一次最多接受多少个 callId：插件并发通常不超过 12，超出部分直接忽略。 */
export const PLUGIN_AI_CANCEL_ID_LIMIT = 64;

/**
 * 流式调用长时间没有任何数据（含等待响应头）就断开：模型侧阻塞时不能永远占着一条 SSE，
 * 插件那边的 RPC 也会超时。180 秒足够覆盖推理模型的首 token 等待，又不会把「卡死」留成常态。
 */
export const PLUGIN_AI_IDLE_TIMEOUT_MS = 180_000;

/**
 * 归一 `host.ai.cancel` / `host.ai.complete` 的 callId。
 *
 * 缺失或格式不合法时返回空串：老版本插件没有 callId，仍可正常发起调用，只是不能按 id 单独取消
 * （`host.ai.cancel` 省略 callIds 时会停掉该 iframe 的全部在途调用）。
 */
export function normalizePluginAiCallId(raw: unknown): string {
  if (typeof raw !== 'string') return '';
  const value = raw.trim();
  if (!value || value.length > PLUGIN_AI_CALL_ID_MAX_CHARS) return '';
  return CALL_ID_PATTERN.test(value) ? value : '';
}
