/**
 * 对话图片附件纯函数校验与额度计算（无 DOM/CSS 依赖，供完整对话页、快捷对话与单元测试直接复用）。
 */
import type { Language } from '../../host/ThemeProvider';
import type { ChatImageAttachment } from './ChatPage.types';

export const CHAT_IMAGE_LIMIT = 6;
export const CHAT_IMAGE_MAX_BYTES = 5 * 1024 * 1024;
export const CHAT_IMAGES_TOTAL_MAX_BYTES = 16 * 1024 * 1024;
export const CHAT_IMAGE_ACCEPT = 'image/png,image/jpeg,image/webp,image/gif';

const ALLOWED_IMAGE_TYPES = new Set(['image/png', 'image/jpeg', 'image/jpg', 'image/webp', 'image/gif']);

let imageSeq = 0;

function nextImageId(): string {
  imageSeq += 1;
  return `img-${Date.now().toString(36)}-${imageSeq}`;
}

export function estimateAttachmentBytes(item: ChatImageAttachment): number {
  if (typeof item.bytes === 'number' && Number.isFinite(item.bytes) && item.bytes > 0) {
    return item.bytes;
  }
  const dataUrl = item.dataUrl ?? '';
  const commaIdx = dataUrl.indexOf(',');
  if (commaIdx < 0) return 0;
  const b64Len = dataUrl.length - commaIdx - 1;
  return Math.max(0, Math.floor((b64Len * 3) / 4));
}

export function formatImageMegabytes(bytes: number): string {
  const mb = Math.max(0, bytes) / (1024 * 1024);
  return `${mb >= 10 ? mb.toFixed(1) : mb.toFixed(2)} MB`;
}

export function hasValidImageMagicBytes(header: Uint8Array, mediaType: string): boolean {
  if (mediaType === 'image/png') {
    return (
      header.length >= 8 &&
      header[0] === 0x89 &&
      header[1] === 0x50 &&
      header[2] === 0x4e &&
      header[3] === 0x47 &&
      header[4] === 0x0d &&
      header[5] === 0x0a &&
      header[6] === 0x1a &&
      header[7] === 0x0a
    );
  }
  if (mediaType === 'image/jpeg') {
    return header.length >= 3 && header[0] === 0xff && header[1] === 0xd8 && header[2] === 0xff;
  }
  if (mediaType === 'image/gif') {
    return (
      header.length >= 6 &&
      header[0] === 0x47 &&
      header[1] === 0x49 &&
      header[2] === 0x46 &&
      header[3] === 0x38 &&
      (header[4] === 0x37 || header[4] === 0x39) &&
      header[5] === 0x61
    );
  }
  if (mediaType === 'image/webp') {
    return (
      header.length >= 12 &&
      header[0] === 0x52 &&
      header[1] === 0x49 &&
      header[2] === 0x46 &&
      header[3] === 0x46 &&
      header[8] === 0x57 &&
      header[9] === 0x45 &&
      header[10] === 0x42 &&
      header[11] === 0x50
    );
  }
  return false;
}

export function inferImageType(file: Pick<File, 'type' | 'name'>): string {
  const raw = (file.type || '').toLowerCase();
  if (raw) return raw === 'image/jpg' ? 'image/jpeg' : raw;
  const name = (file.name || '').toLowerCase();
  if (name.endsWith('.png')) return 'image/png';
  if (name.endsWith('.jpg') || name.endsWith('.jpeg')) return 'image/jpeg';
  if (name.endsWith('.webp')) return 'image/webp';
  if (name.endsWith('.gif')) return 'image/gif';
  return '';
}

export const CHAT_IMAGE_COPY: Record<
  Language,
  {
    uploadTitle: string;
    uploadAria: string;
    removeAria: string;
    previewAria: string;
    closePreview: string;
    visionDisabledPaste: string;
    visionSwitchedNotice: string;
    unsupportedType: string;
    invalidMagic: string;
    fileTooLarge: string;
    totalTooLarge: string;
    tooManyImages: string;
    readFailed: string;
    dropHint: string;
    quotaHint: (count: number, usedBytes: number, remainingBytes: number) => string;
  }
> = {
  zh: {
    uploadTitle: '上传图片（支持粘贴或拖拽）',
    uploadAria: '上传图片',
    removeAria: '移除图片',
    previewAria: '查看大图',
    closePreview: '关闭预览',
    visionDisabledPaste: '当前模型未开启视觉能力，请切换支持视觉的模型或在「模型配置」中开启',
    visionSwitchedNotice: '当前模型不支持视觉，请移除图片或切换视觉模型',
    unsupportedType: '仅支持 PNG、JPEG、WebP 或 GIF 图片',
    invalidMagic: '图片内容与声明的格式不匹配',
    fileTooLarge: '单张图片大小不能超过 5 MB',
    totalTooLarge: '单条消息图片总大小不能超过 16 MB',
    tooManyImages: `单条消息最多附带 ${CHAT_IMAGE_LIMIT} 张图片`,
    readFailed: '图片读取失败，请重试',
    dropHint: '松开即可添加图片',
    quotaHint: (count, usedBytes, remainingBytes) =>
      `${count}/${CHAT_IMAGE_LIMIT} · 已用 ${formatImageMegabytes(usedBytes)} / 剩余 ${formatImageMegabytes(remainingBytes)}`,
  },
  en: {
    uploadTitle: 'Attach image (paste or drop supported)',
    uploadAria: 'Attach image',
    removeAria: 'Remove image',
    previewAria: 'View full image',
    closePreview: 'Close preview',
    visionDisabledPaste: 'Vision is off for the active model. Enable it in Model Config or switch models.',
    visionSwitchedNotice: 'Active model does not support Vision. Remove images or switch models.',
    unsupportedType: 'Only PNG, JPEG, WebP, or GIF images are supported',
    invalidMagic: 'Image content does not match its declared format',
    fileTooLarge: 'Each image must be 5 MB or smaller',
    totalTooLarge: 'Total image size per message cannot exceed 16 MB',
    tooManyImages: `Up to ${CHAT_IMAGE_LIMIT} images per message`,
    readFailed: 'Failed to read image file',
    dropHint: 'Drop images to attach',
    quotaHint: (count, usedBytes, remainingBytes) =>
      `${count}/${CHAT_IMAGE_LIMIT} · ${formatImageMegabytes(usedBytes)} used / ${formatImageMegabytes(remainingBytes)} left`,
  },
};

function readAsDataUrl(file: File): Promise<string> {
  if (typeof FileReader !== 'undefined') {
    return new Promise((resolve, reject) => {
      const reader = new FileReader();
      reader.onload = () => {
        if (typeof reader.result === 'string') resolve(reader.result);
        else reject(new Error('non-string'));
      };
      reader.onerror = () => reject(reader.error || new Error('read-error'));
      reader.readAsDataURL(file);
    });
  }
  return file.arrayBuffer().then((buf) => {
    const bytes = new Uint8Array(buf);
    const chunkSize = 0x8000;
    const parts: string[] = [];
    for (let i = 0; i < bytes.length; i += chunkSize) {
      parts.push(String.fromCharCode(...bytes.subarray(i, i + chunkSize)));
    }
    const mediaType = inferImageType(file) || 'application/octet-stream';
    return `data:${mediaType};base64,${btoa(parts.join(''))}`;
  });
}

export async function readImageFiles(
  files: File[],
  existing: readonly ChatImageAttachment[] | number,
  language: Language,
): Promise<{ added: ChatImageAttachment[]; error: string | null }> {
  const copy = CHAT_IMAGE_COPY[language] ?? CHAT_IMAGE_COPY.zh;
  const added: ChatImageAttachment[] = [];
  let error: string | null = null;
  const existingCount = typeof existing === 'number' ? existing : existing.length;
  let usedBytes =
    typeof existing === 'number'
      ? 0
      : existing.reduce((sum, item) => sum + estimateAttachmentBytes(item), 0);
  let remaining = Math.max(0, CHAT_IMAGE_LIMIT - existingCount);

  for (const file of files) {
    if (remaining <= 0) {
      error = copy.tooManyImages;
      break;
    }
    const rawMediaType = inferImageType(file);
    if (!ALLOWED_IMAGE_TYPES.has(rawMediaType)) {
      error = copy.unsupportedType;
      continue;
    }
    const mediaType = rawMediaType === 'image/jpg' ? 'image/jpeg' : rawMediaType;
    if (!file.size || file.size > CHAT_IMAGE_MAX_BYTES) {
      error = copy.fileTooLarge;
      continue;
    }
    if (usedBytes + file.size > CHAT_IMAGES_TOTAL_MAX_BYTES) {
      error = copy.totalTooLarge;
      continue;
    }
    try {
      const header = new Uint8Array(await file.slice(0, 12).arrayBuffer());
      if (!hasValidImageMagicBytes(header, mediaType)) {
        error = copy.invalidMagic;
        continue;
      }
      let dataUrl = await readAsDataUrl(file);
      const commaIdx = dataUrl.indexOf(',');
      if (commaIdx > 0 && !dataUrl.startsWith(`data:${mediaType};base64,`)) {
        dataUrl = `data:${mediaType};base64,${dataUrl.slice(commaIdx + 1)}`;
      }
      added.push({
        id: nextImageId(),
        name: file.name || `image-${existingCount + added.length + 1}.${mediaType.split('/')[1] || 'png'}`,
        mediaType,
        bytes: file.size,
        dataUrl,
      });
      usedBytes += file.size;
      remaining -= 1;
    } catch {
      error = copy.readFailed;
    }
  }
  return { added, error };
}
