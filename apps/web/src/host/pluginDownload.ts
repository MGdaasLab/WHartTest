/**
 * `host.download`（插件页面经 T2 桥接导出文件）的校验叶子，零依赖：
 * `apps/web/tests/pluginDownloadBridge.test.ts` 由 node --test 直接执行本文件。
 *
 * 插件页面跑在 `sandbox="allow-scripts"` 的 iframe 里，它自己触发的 `<a download>` 会被浏览器拦掉；沙箱属性是红线，
 * 也不能加 `allow-downloads`，所以文件只能由宿主页面替插件写到用户磁盘上。文件名、MIME、内容全部来自不可信的插件，
 * 落盘之前在这里逐项过一遍：任何一项不满足就整次拒绝（失败关闭），不替插件猜着改（截断超长内容、换成别的类型之类）。
 * 这里不碰 DOM：Blob、ObjectURL、`<a download>` 在 `PluginIframe.tsx` 的 handler 里。
 */

export type PluginDownloadErrorCode =
  | 'download_filename_invalid'
  | 'download_mime_not_allowed'
  | 'download_content_invalid'
  | 'download_too_large'
  | 'download_rate_limited';

export class PluginDownloadError extends Error {
  readonly code: PluginDownloadErrorCode;

  constructor(code: PluginDownloadErrorCode, message: string) {
    super(message);
    this.name = 'PluginDownloadError';
    this.code = code;
  }
}

/** 桥的应答里与错误有关的那部分形状（SDK 的 `T2ResponseMessage` 满足它；叶子不 import SDK）。 */
export interface BridgeReplyLike {
  ok: boolean;
  error?: { code: string; message: string };
}

/** 一次 `host.download` 调用失败时的错误码；宿主处理器抛了 `PluginDownloadError` 才有。 */
export interface PluginDownloadFailure {
  code?: PluginDownloadErrorCode;
}

/**
 * 把 `host.download` 的失败码补回桥的应答。
 *
 * SDK 的 `validateAndHandleT2Message` 把宿主处理器抛出的一切错误都记成 `INTERNAL_ERROR`，插件只凭它分不清
 * 「稍后再试」（限频）和「缩小导出范围」（超限）。所以在应答发回去之前把真实的错误码写回 `error.code`；
 * 只有 `PluginDownloadError` 带这样的码，DOM 之类的意外错误照旧留在 `INTERNAL_ERROR`。
 */
export function restorePluginDownloadErrorCode<TReply extends BridgeReplyLike>(
  reply: TReply | null,
  failure: PluginDownloadFailure,
): TReply | null {
  if (!reply || reply.ok || !reply.error || !failure.code) return reply;
  return { ...reply, error: { ...reply.error, code: failure.code } };
}

/** 解码后的内容上限：20 MiB。 */
export const DOWNLOAD_MAX_BYTES = 20 * 1024 * 1024;
/** 文件名长度上限（按 Unicode 码点计，含补上的默认扩展名）。 */
export const DOWNLOAD_MAX_FILENAME_CHARS = 120;
/** 同一个插件 iframe 实例在窗口期内最多触发这么多次，超出即拒绝。 */
export const DOWNLOAD_RATE_LIMIT = 20;
export const DOWNLOAD_RATE_WINDOW_MS = 60_000;
/** 插件没给 `mimeType`（或给了空串）时按纯文本落盘。 */
export const DOWNLOAD_DEFAULT_MIME = 'text/plain';
/** 点了 `<a download>` 之后不能立刻 `revokeObjectURL`：部分浏览器要到下一轮任务才去读 Blob，立即释放会下到空文件。 */
export const DOWNLOAD_REVOKE_DELAY_MS = 1000;

/**
 * 认得的 MIME（这就是白名单）→ 它接受的文件扩展名（小写、不带点）。
 *
 * 文件名带扩展名时，扩展名（不分大小写）必须在这个集合里：声明成 CSV 的下载不能落成别的类型，声明成 `text/csv` 的也不接受 `.txt`。
 * 没给扩展名时补第一项。
 */
export const DOWNLOAD_MIME_EXTENSIONS: ReadonlyMap<string, readonly string[]> = new Map([
  ['text/plain', ['txt', 'log']],
  ['text/csv', ['csv']],
  ['text/markdown', ['md', 'markdown']],
  ['text/html', ['html', 'htm']],
  ['application/json', ['json', 'jsonl', 'ndjson']],
  ['application/xml', ['xml']],
  ['text/xml', ['xml']],
  ['application/pdf', ['pdf']],
  ['application/zip', ['zip']],
  ['application/vnd.openxmlformats-officedocument.spreadsheetml.sheet', ['xlsx']],
  ['application/vnd.openxmlformats-officedocument.wordprocessingml.document', ['docx']],
  ['application/vnd.ms-excel', ['xls']],
]);

/**
 * 落盘后会被系统直接执行、或被当成脚本 / 快捷方式 / 注册表脚本打开的扩展名。
 * 上面的对照表已经把它们全挡在外面（没有任何一种 MIME 接受它们），这份名单留作纵深防御：对照表以后加条目时，它仍是那道明确的禁令。
 * 比对的是最后一个 `.` 之后的那一段，不分大小写。
 */
export const DOWNLOAD_DANGEROUS_EXTENSIONS: ReadonlySet<string> = new Set([
  'exe',
  'bat',
  'cmd',
  'com',
  'msi',
  'scr',
  'js',
  'mso',
  'vbs',
  'vbe',
  'jse',
  'ws',
  'wsf',
  'ps1',
  'psm1',
  'sh',
  'hta',
  'jar',
  'lnk',
  'reg',
  'inf',
]);

// `/` 与 `\` 都当路径分隔符：Windows 与 POSIX 的路径都不许带进来。
const PATH_SEPARATORS = /[\\/]/;
// 控制字符（Cc）与不可见的格式字符（Cf，如双向覆盖 U+202E、零宽字符）：肉眼看不出来的字符留在文件名里，
// 磁盘上的名字就会和用户看到的不一样；再加上 Windows / POSIX 文件名里非法的字符。
const FORBIDDEN_FILENAME_CHARS = /[\p{Cc}\p{Cf}<>:"|?*]/gu;
// 末尾的点与空白：Windows 建文件时会把它们去掉，`report.exe.` 落盘就是 `report.exe`，所以按落盘后的样子校验。
const TRAILING_DOTS_AND_SPACE = /[.\s]+$/;
// atob 认的空白（制表、换行、换页、回车、空格）：按行折开的 base64 仍然合法。
const BASE64_WHITESPACE = /[\t\n\f\r ]/g;
// 标准 base64 字母表，填充只能补在末尾（`btoa` 与 Python `base64.b64encode` 的输出都是这个形态）。
const BASE64_ALPHABET = /^[A-Za-z0-9+/]*={0,2}$/;
// 20 MiB 编成 base64 之后的长度上限：超过它的不用解码就能判超限。
const BASE64_MAX_CHARS = Math.ceil(DOWNLOAD_MAX_BYTES / 3) * 4;

// 错误消息回到插件后可能被直接显示给用户或写进日志，所以只拼本文件里的常量，不带宿主内部信息（栈、路径），也不回显文件名和内容。
// 唯一带出的入参是文件名里那个被拒的扩展名：它已经清洗过（控制字符、不可见字符都去掉了），再截到 20 个字符——
// 不说清楚是哪个扩展名不被接受，插件开发者没法改。
const ECHO_MAX_CHARS = 20;

function clip(value: string): string {
  return JSON.stringify(value.length > ECHO_MAX_CHARS ? `${value.slice(0, ECHO_MAX_CHARS)}…` : value);
}

function filenameInvalid(reason: string): PluginDownloadError {
  return new PluginDownloadError('download_filename_invalid', `filename ${reason}`);
}

function mimeNotAllowed(): PluginDownloadError {
  return new PluginDownloadError(
    'download_mime_not_allowed',
    `mimeType must be one of: ${[...DOWNLOAD_MIME_EXTENSIONS.keys()].join(', ')}`,
  );
}

function tooLarge(): PluginDownloadError {
  return new PluginDownloadError(
    'download_too_large',
    `content exceeds the ${DOWNLOAD_MAX_BYTES / 1024 / 1024} MiB limit`,
  );
}

function assertWithinSizeLimit(byteLength: number): void {
  if (byteLength > DOWNLOAD_MAX_BYTES) throw tooLarge();
}

/**
 * 把插件给的文件名洗成能直接落盘的名字。
 *
 * 只取最后一段路径；去掉控制字符、不可见格式字符和 `<>:"|?*`；折叠空白；去掉末尾的点与空白。
 * 扩展名必须与 `mimeType`（`resolveDownloadMimeType` 的返回值）对应，否则拒绝；没有扩展名的补该 MIME 的默认后缀。
 *
 * @throws {PluginDownloadError} `download_filename_invalid` / `download_mime_not_allowed`（`mimeType` 不在白名单时）
 */
export function sanitizeDownloadFilename(raw: unknown, mimeType: string): string {
  if (typeof raw !== 'string') throw filenameInvalid('must be a string');
  // 没有对照表的类型不接受任何文件名，也不替它猜默认后缀。
  const accepted = DOWNLOAD_MIME_EXTENSIONS.get(mimeType);
  if (!accepted) throw mimeNotAllowed();

  const segments = raw.split(PATH_SEPARATORS);
  let name = (segments[segments.length - 1] ?? '')
    .replace(/\s+/g, ' ')
    .replace(FORBIDDEN_FILENAME_CHARS, '')
    .trim()
    .replace(TRAILING_DOTS_AND_SPACE, '');
  if (!name) throw filenameInvalid('is empty after removing the path and invalid characters');

  // 开头那个点不算扩展名分隔符（`.gitignore` 是没有扩展名的隐藏文件），所以要点前面还有字符才算。
  const dot = name.lastIndexOf('.');
  if (dot > 0) {
    const extension = name.slice(dot + 1).toLowerCase();
    if (DOWNLOAD_DANGEROUS_EXTENSIONS.has(extension)) {
      throw filenameInvalid(
        `must not end with a dangerous extension (${[...DOWNLOAD_DANGEROUS_EXTENSIONS].join(', ')})`,
      );
    }
    if (!accepted.includes(extension)) {
      throw filenameInvalid(
        `extension ${clip(extension)} is not accepted for ${mimeType}; accepted: ${accepted.join(', ')}`,
      );
    }
  } else {
    name += `.${accepted[0]}`;
  }

  if ([...name].length > DOWNLOAD_MAX_FILENAME_CHARS) {
    throw filenameInvalid(`must be at most ${DOWNLOAD_MAX_FILENAME_CHARS} characters`);
  }
  return name;
}

/**
 * 把插件给的 `mimeType` 归一成白名单里的类型。
 *
 * 没给（或给了空串）按 `text/plain`；比较前去掉 `;` 之后的参数并转小写，所以 `text/csv; charset=utf-8` 认作 `text/csv`。
 *
 * @throws {PluginDownloadError} `download_mime_not_allowed`
 */
export function resolveDownloadMimeType(raw: unknown): string {
  if (raw === undefined || raw === null) return DOWNLOAD_DEFAULT_MIME;
  if (typeof raw !== 'string') throw mimeNotAllowed();
  const essence = raw.split(';', 1)[0].trim().toLowerCase();
  const mimeType = essence || DOWNLOAD_DEFAULT_MIME;
  if (!DOWNLOAD_MIME_EXTENSIONS.has(mimeType)) throw mimeNotAllowed();
  return mimeType;
}

/**
 * 解码要写进文件的字节：`contentBase64`（标准 base64）与 `content`（按 UTF-8 编码的文本）必须二选一。
 * 空串是合法的（导出一个空文件），解码后最多 `DOWNLOAD_MAX_BYTES`。
 *
 * @throws {PluginDownloadError} `download_content_invalid` / `download_too_large`
 */
export function decodeDownloadBytes(params: Record<string, unknown>): Uint8Array<ArrayBuffer> {
  const invalid = (reason: string): PluginDownloadError =>
    new PluginDownloadError('download_content_invalid', reason);
  const base64 = params.contentBase64;
  const text = params.content;
  const hasBase64 = base64 !== undefined && base64 !== null;
  const hasText = text !== undefined && text !== null;
  if (hasBase64 === hasText) throw invalid('pass exactly one of contentBase64 or content');

  if (hasText) {
    if (typeof text !== 'string') throw invalid('content must be a string');
    const textBytes = new TextEncoder().encode(text);
    assertWithinSizeLimit(textBytes.byteLength);
    return textBytes;
  }
  if (typeof base64 !== 'string') throw invalid('contentBase64 must be a base64 string');

  const compact = base64.replace(BASE64_WHITESPACE, '');
  // 超限的按长度就挡掉，不去解码它：解码会原样再分配一份内存。
  if (compact.length > BASE64_MAX_CHARS) throw tooLarge();
  if (compact.length % 4 !== 0 || !BASE64_ALPHABET.test(compact)) {
    throw invalid('contentBase64 is not valid base64');
  }
  // 走到这里的内容已经逐字符校验过，atob 只当解码器用。
  const binary = atob(compact);
  const bytes = new Uint8Array(binary.length);
  for (let i = 0; i < binary.length; i += 1) bytes[i] = binary.charCodeAt(i);
  assertWithinSizeLimit(bytes.byteLength);
  return bytes;
}

export interface PreparedPluginDownload {
  /** 清洗后的文件名：一定带扩展名，长度一定在上限内。 */
  filename: string;
  /** 白名单里的类型（已归一），直接作为 Blob 的 type。 */
  mimeType: string;
  /** 要写进文件的字节，不超过 `DOWNLOAD_MAX_BYTES`；底层是独占的 `ArrayBuffer`，可以直接交给 Blob。 */
  bytes: Uint8Array<ArrayBuffer>;
}

/** `host.download` 的 params → 可以直接交给 Blob 的三样东西；任何一项不合法都抛 `PluginDownloadError`。 */
export function preparePluginDownload(params: Record<string, unknown>): PreparedPluginDownload {
  const mimeType = resolveDownloadMimeType(params.mimeType);
  return {
    filename: sanitizeDownloadFilename(params.filename, mimeType),
    mimeType,
    bytes: decodeDownloadBytes(params),
  };
}

/**
 * 每个插件 iframe 实例一个的滑动窗口限频。调用本身先占名额：这次请求合不合法都算一次，
 * 否则插件可以零成本地反复发非法请求。
 */
export class PluginDownloadRateLimiter {
  private readonly timestamps: number[] = [];
  private readonly now: () => number;

  constructor(options: { now?: () => number } = {}) {
    // 单调时钟：系统时间被改动不会让窗口突然清空，也不会突然锁死。
    this.now = options.now ?? (() => performance.now());
  }

  /** @throws {PluginDownloadError} `download_rate_limited` */
  acquire(): void {
    const now = this.now();
    const windowStart = now - DOWNLOAD_RATE_WINDOW_MS;
    while (this.timestamps.length > 0 && this.timestamps[0] <= windowStart) this.timestamps.shift();
    if (this.timestamps.length >= DOWNLOAD_RATE_LIMIT) {
      throw new PluginDownloadError(
        'download_rate_limited',
        `at most ${DOWNLOAD_RATE_LIMIT} downloads per ${DOWNLOAD_RATE_WINDOW_MS / 1000} seconds`,
      );
    }
    this.timestamps.push(now);
  }
}
