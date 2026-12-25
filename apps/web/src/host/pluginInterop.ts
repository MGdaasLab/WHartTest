/**
 * `host.plugin.call` / `host.plugin.listAvailable`（跨插件开放接口桥接）的零依赖校验与错误码透传叶子。
 *
 * 与 `pluginDownload.ts` 同构：`apps/web/tests/pluginInteropBridge.test.ts` 由 `node --test` 直接执行。
 * SDK 的 `validateAndHandleT2Message` 默认把宿主处理器抛出的一切异常改写为 `INTERNAL_ERROR`；
 * 本叶子在应答发回 iframe 之前，仅按白名单把 `docs/PLUGIN-INTEROP-CONTRACT.md` §3.3 的 14 个标准错误码补回。
 */

import type { BridgeReplyLike } from './pluginDownload';

export const PLUGIN_INTEROP_ERROR_CODES = [
  'plugin_interop_not_declared',
  'plugin_interop_mode_mismatch',
  'plugin_interop_readonly_in_project',
  'plugin_interop_permission_denied',
  'draft_write_interop_forbidden',
  'plugin_interop_scope_mismatch',
  'plugin_interop_invalid_payload',
  'plugin_interop_export_not_found',
  'plugin_interop_cycle_detected',
  'plugin_interop_payload_too_large',
  'plugin_interop_target_error',
  'plugin_interop_rate_limited',
  'plugin_interop_target_unavailable',
  'plugin_interop_timeout',
] as const;

export type PluginInteropErrorCode = (typeof PLUGIN_INTEROP_ERROR_CODES)[number];

const INTEROP_CODE_SET: ReadonlySet<string> = new Set(PLUGIN_INTEROP_ERROR_CODES);

export function isPluginInteropErrorCode(code: unknown): code is PluginInteropErrorCode {
  return typeof code === 'string' && INTEROP_CODE_SET.has(code);
}

export class PluginInteropClientError extends Error {
  readonly code: PluginInteropErrorCode;

  constructor(code: PluginInteropErrorCode, message: string) {
    super(message);
    this.name = 'PluginInteropClientError';
    this.code = code;
  }
}

export interface PluginInteropFailure {
  code?: PluginInteropErrorCode;
}

/**
 * 仅对白名单内的 14 个跨插件错误码补回 `reply.error.code`；其余未知/内部异常保持 `INTERNAL_ERROR`。
 */
export function restorePluginInteropErrorCode<TReply extends BridgeReplyLike>(
  reply: TReply | null,
  failure: PluginInteropFailure,
): TReply | null {
  if (!reply || reply.ok || !reply.error || !failure.code) return reply;
  if (!isPluginInteropErrorCode(failure.code)) return reply;
  return { ...reply, error: { ...reply.error, code: failure.code } };
}

export interface PreparedPluginInteropCall {
  pluginId: string;
  export: string;
  payload: Record<string, unknown>;
}

/**
 * 校验并整理 `host.plugin.call` 的前端参数；不合法直接抛 `PluginInteropClientError('plugin_interop_invalid_payload')`。
 */
export function buildPluginInteropCallBody(params: Record<string, unknown>): PreparedPluginInteropCall {
  const pluginId = typeof params.pluginId === 'string' ? params.pluginId.trim() : '';
  const exportName = typeof params.export === 'string' ? params.export.trim() : '';
  if (!pluginId || !exportName) {
    throw new PluginInteropClientError(
      'plugin_interop_invalid_payload',
      'host.plugin.call requires non-empty pluginId and export',
    );
  }
  const rawPayload = params.payload;
  if (rawPayload !== undefined && rawPayload !== null && (typeof rawPayload !== 'object' || Array.isArray(rawPayload))) {
    throw new PluginInteropClientError(
      'plugin_interop_invalid_payload',
      'host.plugin.call payload must be a JSON object',
    );
  }
  return {
    pluginId,
    export: exportName,
    payload: rawPayload && typeof rawPayload === 'object' ? (rawPayload as Record<string, unknown>) : {},
  };
}

/**
 * 组装 `host.plugin.listAvailable` 的目标 URL（可选 `pluginId` 过滤参数）。
 */
export function buildPluginInteropAvailableUrl(
  bridgeRoot: string,
  params: Record<string, unknown>,
): string {
  const base = `${bridgeRoot.replace(/\/+$/, '')}/available`;
  const filterPid = typeof params.pluginId === 'string' ? params.pluginId.trim() : '';
  if (!filterPid) return base;
  return `${base}?pluginId=${encodeURIComponent(filterPid)}`;
}
