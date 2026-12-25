/**
 * `host.files.upload` / `host.files.delete` 校验叶子（零依赖，可由 node --test 直接运行）。
 *
 * 插件页面只能经 T2 桥调用基座文件服务：上传内容用 base64（与 `host.download` 同一条
 * 序列化方式），大小上限与基座 `MAX_FILE_BYTES`（8 MiB）一致。这里只做轻量形状校验，
 * 真正的归属 / 项目可见性 / 内容校验仍在服务端桥路由完成（fail-closed）。
 */

export type PluginFileUploadErrorCode =
  | 'file_upload_filename_invalid'
  | 'file_upload_content_invalid'
  | 'file_upload_too_large';

export class PluginFileUploadError extends Error {
  readonly code: PluginFileUploadErrorCode;

  constructor(code: PluginFileUploadErrorCode, message: string) {
    super(message);
    this.name = 'PluginFileUploadError';
    this.code = code;
  }
}

export interface PluginFileUploadFailure {
  code?: string;
}

export interface BridgeReplyLike {
  ok: boolean;
  error?: { code: string; message: string };
}

export const PLUGIN_FILE_UPLOAD_MAX_BYTES = 8 * 1024 * 1024;
export const PLUGIN_FILE_UPLOAD_MAX_FILENAME_CHARS = 200;
const BASE64_MAX_CHARS = Math.ceil(PLUGIN_FILE_UPLOAD_MAX_BYTES / 3) * 4;
const BASE64_ALPHABET = /^[A-Za-z0-9+/]*={0,2}$/;
const BASE64_WHITESPACE = /[\t\n\f\r ]/g;

export interface PreparedPluginFileUpload {
  filename: string;
  mimeType: string;
  contentBase64: string;
  purpose?: string;
}

export function preparePluginFileUpload(
  params: Record<string, unknown>,
): PreparedPluginFileUpload {
  const rawName = params.filename;
  if (typeof rawName !== 'string') {
    throw new PluginFileUploadError('file_upload_filename_invalid', 'filename must be a string');
  }
  const filename = rawName.trim();
  if (!filename || [...filename].length > PLUGIN_FILE_UPLOAD_MAX_FILENAME_CHARS) {
    throw new PluginFileUploadError(
      'file_upload_filename_invalid',
      `filename must be 1-${PLUGIN_FILE_UPLOAD_MAX_FILENAME_CHARS} characters`,
    );
  }
  const rawMime = params.mimeType ?? params.contentType;
  if (rawMime !== undefined && rawMime !== null && typeof rawMime !== 'string') {
    throw new PluginFileUploadError('file_upload_content_invalid', 'mimeType must be a string');
  }
  const mimeType =
    typeof rawMime === 'string' && rawMime.trim()
      ? rawMime.trim().slice(0, 120)
      : 'application/octet-stream';
  const rawContent = params.contentBase64;
  if (typeof rawContent !== 'string') {
    throw new PluginFileUploadError('file_upload_content_invalid', 'contentBase64 must be a string');
  }
  const contentBase64 = rawContent.replace(BASE64_WHITESPACE, '');
  if (!contentBase64) {
    throw new PluginFileUploadError('file_upload_content_invalid', 'content must not be empty');
  }
  if (contentBase64.length > BASE64_MAX_CHARS) {
    throw new PluginFileUploadError(
      'file_upload_too_large',
      `file exceeds the ${PLUGIN_FILE_UPLOAD_MAX_BYTES / 1024 / 1024} MiB limit`,
    );
  }
  if (!BASE64_ALPHABET.test(contentBase64) || contentBase64.length % 4 !== 0) {
    throw new PluginFileUploadError('file_upload_content_invalid', 'contentBase64 is not valid base64');
  }
  const purposeRaw = params.purpose;
  const purpose =
    typeof purposeRaw === 'string' && purposeRaw.trim()
      ? purposeRaw.trim().slice(0, 40)
      : undefined;
  return {
    filename,
    mimeType,
    contentBase64,
    ...(purpose ? { purpose } : {}),
  };
}

export function restorePluginFileUploadErrorCode<TReply extends BridgeReplyLike>(
  reply: TReply | null,
  failure: PluginFileUploadFailure,
): TReply | null {
  if (!reply || reply.ok || !reply.error || !failure.code) return reply;
  return { ...reply, error: { ...reply.error, code: failure.code } };
}
