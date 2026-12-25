/**
 * 项目配置模块的错误文案映射：接口错误（ApiError）与行内错误（`syncError` / 逐行结果的 `error`）都经这里
 * 翻译成当前语言的可读文案（设计稿 §6.4、§7.0 的错误码总表）。
 *
 * 文案表与查表（只认表里的自有键）在零依赖的 configLookup.ts；这里只负责挑：已知码优先用本地双语；
 * 未知码回退服务端 `message`；连可读 message 都没有时按 HTTP 状态兜底（AGENTS.md §5）。
 */
import { ApiError } from '../../../lib/api';
import type { Language } from '../../../host/i18n';
import { configErrorCopy, localMessage, ownValue, type ErrorData } from './configLookup';

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null;
}

/** 错误码：接口错误（ApiError）与行内错误（`{code, message}`）都认。 */
export function configErrorCode(error: unknown): string | undefined {
  if (error instanceof ApiError) return error.code;
  return isRecord(error) && typeof error.code === 'string' ? error.code : undefined;
}

function messageOf(error: unknown): string {
  if (error instanceof ApiError) {
    // lib/api 在响应没有可读 message 时的兜底串「HTTP 503」不携带信息，不当作服务端文案展示。
    return error.message !== `HTTP ${error.status}` ? error.message : '';
  }
  if (isRecord(error) && typeof error.message === 'string') return error.message;
  if (error instanceof Error) return error.message;
  return '';
}

function dataOf(error: unknown): ErrorData {
  if (error instanceof ApiError) {
    const payload: unknown = error.payload;
    if (!isRecord(payload)) return undefined;
    const data: unknown = payload.data;
    return isRecord(data) ? data : undefined;
  }
  return isRecord(error) && isRecord(error.data) ? error.data : undefined;
}

/** 把接口异常或行内错误翻译成当前语言的可读文案。 */
export function configErrorMessage(error: unknown, language: Language): string {
  const copy = configErrorCopy(language);
  const code = configErrorCode(error);
  if (code) {
    const withData = ownValue(copy.special, code);
    if (withData) return withData(dataOf(error));
    const local = localMessage(copy, code);
    if (local) return local;
  }
  const detail = messageOf(error);
  if (detail) return detail;
  if (error instanceof ApiError) {
    if (error.status === 403) return copy.forbidden;
    if (error.status === 401) return copy.unauthorized;
    if (error.status === 404) return copy.notFound;
    if (error.status >= 500) return copy.serverError(error.status);
    return copy.requestFailed(error.status);
  }
  return copy.network;
}
