/**
 * HTML 执行报告截图嵌入的 DOM 实现（WHTEST-2238）：取图（artifacts/get）、canvas 缩略图、
 * 占位图与 base64 ↔ UTF-8 转换。纯逻辑（预算 / 选档 / 填充）在 reportExport.ts。
 *
 * 缩略图在 T2 沙箱 iframe（`sandbox="allow-scripts"`，opaque origin）里用 canvas 生成：截图以
 * data URL 装进 <img> 再画到 canvas 不会污染画布，`toDataURL` 可用（2026-12-23 实测）。
 */
import { projectRead } from '../../../../api';
import type { Artifact } from '../../../../types';
import { b64ToBytes } from './trace';
import type { ReportShotDeps, ThumbPreset } from './reportExport';

export function base64ToUtf8(base64: string): string {
  return new TextDecoder('utf-8').decode(b64ToBytes(base64));
}

export function utf8ByteLength(text: string): number {
  return new TextEncoder().encode(text).byteLength;
}

/** 取一张截图的 data URL；取不到 / 装不进单帧（截图产物恒 ≤ 550 KB，理论不会）回 null。 */
export async function loadShotDataUrl(artifactId: string): Promise<string | null> {
  const art = await projectRead<Artifact>('artifacts/get', { artifactId });
  const data = typeof art?.dataBase64 === 'string' ? art.dataBase64 : '';
  if (!data) return null;
  return 'data:' + (art.mimeType || 'image/jpeg') + ';base64,' + data;
}

function loadImage(dataUrl: string): Promise<HTMLImageElement> {
  return new Promise((resolve, reject) => {
    const img = new Image();
    img.onload = () => resolve(img);
    img.onerror = () => reject(new Error('image decode failed'));
    img.src = dataUrl;
  });
}

/** 原图等比缩到不超过 preset.width 宽，编成 JPEG data URL。 */
export async function jpegThumb(sourceDataUrl: string, preset: ThumbPreset): Promise<string> {
  const img = await loadImage(sourceDataUrl);
  if (!img.naturalWidth || !img.naturalHeight) throw new Error('image has no intrinsic size');
  const scale = Math.min(1, preset.width / img.naturalWidth);
  const canvas = document.createElement('canvas');
  canvas.width = Math.max(1, Math.round(img.naturalWidth * scale));
  canvas.height = Math.max(1, Math.round(img.naturalHeight * scale));
  const ctx = canvas.getContext('2d');
  if (!ctx) throw new Error('canvas 2d context unavailable');
  // JPEG 没有 alpha：先铺白底，透明像素才不会变黑。
  ctx.fillStyle = '#ffffff';
  ctx.fillRect(0, 0, canvas.width, canvas.height);
  ctx.imageSmoothingEnabled = true;
  ctx.imageSmoothingQuality = 'high';
  ctx.drawImage(img, 0, 0, canvas.width, canvas.height);
  const dataUrl = canvas.toDataURL('image/jpeg', preset.quality);
  // JPEG 恒以 SOI（FF D8 FF）开头、base64 即 `/9j/`：画布为零尺寸 / 编码失败时 toDataURL 回空串。
  if (!dataUrl.startsWith('data:image/jpeg;base64,/9j/')) throw new Error('thumbnail encoding failed');
  return dataUrl;
}

const XML_ENTITIES: Record<string, string> = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' };

function escapeXml(text: string): string {
  return text.replace(/[&<>"]/g, (ch) => XML_ENTITIES[ch] || ch);
}

/** 取不到 / 嵌不进的截图占位图：与其它缩略图同一宽高比（1440×900）的灰底框 + 文案。 */
export function shotPlaceholderImage(label: string): string {
  const svg =
    '<svg xmlns="http://www.w3.org/2000/svg" width="704" height="440" viewBox="0 0 704 440">' +
    '<rect width="704" height="440" fill="#f3f5f8"/>' +
    '<rect x="0.5" y="0.5" width="703" height="439" fill="none" stroke="#e6e9ee"/>' +
    '<text x="352" y="224" text-anchor="middle" dominant-baseline="middle" font-family="sans-serif" font-size="16" fill="#86909c">' +
    escapeXml(label) +
    '</text></svg>';
  return 'data:image/svg+xml;charset=utf-8,' + encodeURIComponent(svg);
}

export function reportShotDeps(placeholderLabel: string): ReportShotDeps {
  return {
    load: async (artifactId) => {
      try {
        return await loadShotDataUrl(artifactId);
      } catch {
        // 取不到的那一张由 composeRunReport 用占位图顶上，不让整份导出失败。
        return null;
      }
    },
    thumb: jpegThumb,
    byteLength: utf8ByteLength,
    placeholder: shotPlaceholderImage(placeholderLabel),
  };
}
