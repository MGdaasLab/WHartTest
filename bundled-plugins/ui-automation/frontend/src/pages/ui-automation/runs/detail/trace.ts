/**
 * 执行详情的 Trace 能力（旧 ui/runs.js 的 React 版移植）：
 * - 下载：小产物一帧取回，大产物分块拼接（TRACE_CHUNK_BYTES 512KB、上限 20MiB）；
 * - 在线回放：trace/viewer-prepare 只回相对路径，前端拼 origin + viewerBase +
 *   index.html?trace=<encodeURIComponent(zipUrl)>（逐层编码）；
 * - 复制回放链接：clipboard 优先，textarea + execCommand 兜底。
 */
import { codedError, projectRead } from '../../../../api';

// 分块取回每片字节数（与 worker CHUNK_DEFAULT_BYTES 对齐；worker 侧上限 640KB 防单帧超限）。
export const TRACE_CHUNK_BYTES = 512 * 1024;
// 宿主 host.download 契约：解码后内容单次 ≤ 20 MiB（apps/web/src/host/pluginDownload.ts 的
// DOWNLOAD_MAX_BYTES）。更大的 trace 拼出来也过不了桥，服务端流式下载未立项（另行确认），
// 这里直接给出可读提示。
export const HOST_DOWNLOAD_MAX_BYTES = 20 * 1024 * 1024;
export const TRACE_DOWNLOAD_MAX_BYTES = HOST_DOWNLOAD_MAX_BYTES;

export function b64ToBytes(b64: string): Uint8Array {
  const bin = atob(b64);
  const out = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i += 1) out[i] = bin.charCodeAt(i);
  return out;
}

export function concatBytes(parts: Uint8Array[]): Uint8Array {
  const total = parts.reduce((n, p) => n + p.length, 0);
  const out = new Uint8Array(total);
  let at = 0;
  for (const part of parts) { out.set(part, at); at += part.length; }
  return out;
}

export function bytesToBase64(bytes: Uint8Array): string {
  // String.fromCharCode 一次吃不下几百 KB：按 32KB 块展开再 btoa，避免超长实参栈溢出。
  let out = '';
  for (let i = 0; i < bytes.length; i += 0x8000) {
    out += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
  }
  return btoa(out);
}

export interface TraceArtifactHead {
  filename?: string;
  mimeType?: string;
  dataBase64?: string;
  sizeBytes?: number;
  chunked?: boolean;
}

export interface TraceChunkResponse {
  contentBase64?: string;
  offset?: number;
  total?: number;
  done?: boolean;
}

export interface TraceContent {
  contentBase64: string;
  filename: string;
  mimeType: string;
}

/**
 * trace 内容取回：先探一次（不带分块参数）——≤640KB 直接回全量 dataBase64（旧路径），
 * 更大的只回元信息；再按 TRACE_CHUNK_BYTES 循环取回。分片边界不保证 3 字节对齐，
 * base64 不能直接拼：每片先还原字节，拼完整体重编。超 20MiB 抛 trace_too_large。
 */
export async function fetchTraceContentBase64(artifactId: string): Promise<TraceContent> {
  const head = await projectRead<TraceArtifactHead>('artifacts/get', { artifactId });
  let contentBase64 = typeof head.dataBase64 === 'string' ? head.dataBase64 : '';
  if (!contentBase64) {
    const total = Number(head.sizeBytes || 0);
    if (total > TRACE_DOWNLOAD_MAX_BYTES) {
      throw codedError('trace_too_large', 'Trace exceeds the host download limit (20 MiB).');
    }
    const chunks: Uint8Array[] = [];
    let offset = 0;
    while (offset < total) {
      const res = await projectRead<TraceChunkResponse>('artifacts/get', { artifactId, offset, limit: TRACE_CHUNK_BYTES });
      const piece = b64ToBytes(String(res.contentBase64 || ''));
      chunks.push(piece);
      offset += piece.length;
      if (res.done || offset >= Number(res.total || total)) break;
    }
    contentBase64 = bytesToBase64(concatBytes(chunks));
  }
  return {
    contentBase64,
    filename: head.filename || 'trace-' + artifactId + '.zip',
    mimeType: head.mimeType || 'application/zip',
  };
}

/**
 * T2 沙箱 iframe 的 self.origin 是 "null"，location.origin 在部分内核仍回真实源；
 * 两者都不是 http(s) 时退回解析 location.href（沙箱内它仍是宿主页真实地址），
 * 保证 trace/viewer-prepare 返回的相对路径能拼成可打开的回放地址。
 */
export function platformOrigin(): string {
  if (/^https?:/.test(window.location.origin || '')) return window.location.origin;
  try { return new URL(window.location.href).origin; } catch { return ''; }
}

/** viewer-prepare 相对路径 → 可打开的回放地址：zip 地址整体 encodeURIComponent（逐层编码）。 */
export function buildTraceReplayUrl(origin: string, viewerBase: string, traceUrl: string): string {
  const zipUrl = `${origin}${traceUrl}`;
  return `${origin}${viewerBase}index.html?trace=${encodeURIComponent(zipUrl)}`;
}

/**
 * navigator.clipboard 在沙箱不透明 origin 里大概率被拒：textarea + execCommand 兜底；
 * 两者都失败时由调用方聚焦并全选输入框，用户仍可 Ctrl+C 手动复制。
 */
export function legacyCopyText(text: string): boolean {
  const ta = document.createElement('textarea');
  ta.value = text;
  ta.setAttribute('readonly', '');
  ta.style.position = 'fixed';
  ta.style.opacity = '0';
  document.body.appendChild(ta);
  ta.select();
  let ok = false;
  try { ok = document.execCommand('copy'); } catch { ok = false; }
  ta.remove();
  return ok;
}

export async function copyReplayText(text: string): Promise<boolean> {
  try {
    await navigator.clipboard.writeText(text);
    return true;
  } catch {
    return legacyCopyText(text);
  }
}
