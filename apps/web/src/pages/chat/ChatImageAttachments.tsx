/**
 * 对话图片附件共享模块（完整对话页 + 快捷对话抽屉共用）：
 * - 剪贴板粘贴 / 拖拽 / 选择图片文件读取与校验（仅 PNG/JPEG/WebP/GIF，单张 ≤ 5MB，单条 ≤ 6 张）；
 * - 输入框顶部缩略图预览条与工具栏上传按钮；
 * - 消息气泡内图片渲染与 Ant Design Modal 点击放大预览。
 */
import type React from 'react';
import { useState } from 'react';
import type { Language } from '../../host/ThemeProvider';
import type { ChatImageAttachment } from './ChatPage.types';
import {
  CHAT_IMAGE_ACCEPT,
  CHAT_IMAGE_COPY,
  CHAT_IMAGE_LIMIT,
  CHAT_IMAGE_MAX_BYTES,
  CHAT_IMAGES_TOTAL_MAX_BYTES,
  estimateAttachmentBytes,
  hasValidImageMagicBytes,
  inferImageType,
  readImageFiles,
} from './ChatImageAttachments.validation';
import './ChatImageAttachments.css';
import { Button, Modal, Upload } from 'antd';
import { Image } from 'lucide-react';


export {
  CHAT_IMAGE_ACCEPT,
  CHAT_IMAGE_COPY,
  CHAT_IMAGE_LIMIT,
  CHAT_IMAGE_MAX_BYTES,
  CHAT_IMAGES_TOTAL_MAX_BYTES,
  estimateAttachmentBytes,
  hasValidImageMagicBytes,
  readImageFiles,
};

/** 从 ClipboardEvent 提取所有图片文件（兼容截图直接 Ctrl+V 与文件复制粘贴）。 */
export function extractClipboardImages(event: React.ClipboardEvent): File[] {
  const dt = event.clipboardData;
  if (!dt) return [];
  const files: File[] = [];
  if (dt.items && dt.items.length > 0) {
    for (let i = 0; i < dt.items.length; i += 1) {
      const item = dt.items[i];
      if (item.kind !== 'file') continue;
      const file = item.getAsFile();
      if (!file) continue;
      if (item.type.startsWith('image/') || inferImageType(file).startsWith('image/')) {
        files.push(file);
      }
    }
  }
  if (files.length === 0 && dt.files && dt.files.length > 0) {
    for (let i = 0; i < dt.files.length; i += 1) {
      const file = dt.files[i];
      if (inferImageType(file).startsWith('image/')) files.push(file);
    }
  }
  return files;
}

/** 从 DragEvent 提取拖入的图片文件。 */
export function extractDroppedImages(event: React.DragEvent): File[] {
  const list = event.dataTransfer?.files;
  if (!list || list.length === 0) return [];
  const files: File[] = [];
  for (let i = 0; i < list.length; i += 1) {
    const file = list[i];
    if (inferImageType(file).startsWith('image/')) files.push(file);
  }
  return files;
}

export function ChatImageUploadButton({
  disabled,
  language,
  onPickFiles,
  /** 当前模型不支持视觉时的兜底入口（WHTEST-1370）：上传按钮常显，点击给出解释而不是凭空消失。 */
  onBlockedPick,
}: {
  disabled?: boolean;
  language: Language;
  onPickFiles: (files: File[]) => void;
  onBlockedPick?: () => void;
}) {
  const copy = CHAT_IMAGE_COPY[language] ?? CHAT_IMAGE_COPY.zh;
  const buttonProps = {
    htmlType: 'button' as const,
    className: 'chat-toolbar-btn chat-toolbar-btn--icon chat-img-upload-btn',
    title: copy.uploadTitle,
    ariaLabel: copy.uploadAria,
    disabled: !!disabled,
  };

  if (onBlockedPick) {
    return (
      <Button {...buttonProps} onClick={onBlockedPick} variant="text">
        <Image />
      </Button>
    );
  }

  return (
    <Upload
      accept={CHAT_IMAGE_ACCEPT}
      multiple
      showUploadList={false}
      fileList={[]}
      disabled={disabled}
      beforeUpload={(file, fileList) => {
        if (file.uid === fileList[fileList.length - 1]?.uid) onPickFiles(fileList);
        return false;
      }}
    >
      <Button {...buttonProps}>
        <Image />
      </Button>
    </Upload>
  );
}

export function ChatComposerImageStrip({
  images,
  disabled,
  language,
  onRemove,
}: {
  images: ChatImageAttachment[];
  disabled?: boolean;
  language: Language;
  onRemove: (id: string) => void;
}) {
  const copy = CHAT_IMAGE_COPY[language] ?? CHAT_IMAGE_COPY.zh;
  const [brokenStripIds, setBrokenStripIds] = useState<Record<string, boolean>>({});
  if (images.length === 0) return null;
  const usedBytes = images.reduce((sum, item) => sum + estimateAttachmentBytes(item), 0);
  const remainingBytes = Math.max(0, CHAT_IMAGES_TOTAL_MAX_BYTES - usedBytes);

  return (
    <div className="chat-img-strip" role="list" aria-label={copy.uploadAria}>
      {images.map((img) => {
        const src = img.dataUrl || img.url || '';
        const isBroken = !src || Boolean(brokenStripIds[img.id]);
        return (
          <div className="chat-img-thumb" key={img.id} role="listitem">
            {isBroken ? (
              <span className="chat-img-fallback" title={img.name || copy.uploadAria}>
                {img.name || 'IMG'}
              </span>
            ) : (
              <img
                src={src}
                alt={img.name || copy.uploadAria}
                onError={() => setBrokenStripIds((prev) => ({ ...prev, [img.id]: true }))}
              />
            )}
            <Button
              htmlType="button"
              className="chat-img-remove"
              aria-label={`${copy.removeAria} ${img.name || ''}`.trim()}
              title={copy.removeAria}
              disabled={disabled}
              onClick={() => onRemove(img.id)}
            >
              ×
            </Button>
          </div>
        );
      })}
      <span className="chat-img-quota">{copy.quotaHint(images.length, usedBytes, remainingBytes)}</span>
    </div>
  );
}

export function ChatMessageImages({
  images,
  language,
  compact = false,
}: {
  images?: ChatImageAttachment[];
  language: Language;
  compact?: boolean;
}) {
  const copy = CHAT_IMAGE_COPY[language] ?? CHAT_IMAGE_COPY.zh;
  const [preview, setPreview] = useState<ChatImageAttachment | null>(null);
  const [brokenIds, setBrokenIds] = useState<Record<string, boolean>>({});

  if (!images || images.length === 0) return null;

  return (
    <>
      <div className={`chat-msg-images${compact ? ' is-compact' : ''}`}>
        {images.map((img, idx) => {
          const itemKey = img.id || `${idx}`;
          const src = img.url || img.dataUrl || '';
          const isBroken = !src || Boolean(brokenIds[itemKey]);
          if (isBroken) {
            return (
              <span
                key={itemKey}
                className="chat-msg-img-fallback"
                title={img.name || copy.uploadAria}
              >
                {img.name || copy.uploadAria}
              </span>
            );
          }
          return (
            <Button
              key={itemKey}
              htmlType="button"
              className="chat-msg-img-btn"
              aria-label={copy.previewAria}
              title={img.name || copy.previewAria}
              onClick={() => setPreview(img)}
            >
              <img
                src={src}
                alt={img.name || copy.uploadAria}
                loading="lazy"
                onError={() => setBrokenIds((prev) => ({ ...prev, [itemKey]: true }))}
              />
            </Button>
          );
        })}
      </div>
      <Modal
        open={Boolean(preview)}
        title={<span className="chat-img-lightbox-title">{preview?.name || copy.previewAria}</span>}
        className="chat-img-lightbox"
        width="auto"
        centered
        closable={false}
        footer={null}
        destroyOnHidden
        onCancel={() => setPreview(null)}
        classNames={{
          header: 'chat-img-lightbox-header',
          title: 'chat-img-lightbox-title',
          body: 'chat-img-lightbox-body',
          container: 'chat-img-lightbox-container',
          mask: 'chat-img-lightbox-mask',
        }}
      >
        {preview ? (
          <div className="chat-img-lightbox-frame">
            <Button
              htmlType="button"
              className="chat-img-lightbox-close"
              aria-label={copy.closePreview}
              onClick={() => setPreview(null)}
            >
              ×
            </Button>
            <img src={preview.url || preview.dataUrl || ''} alt={preview.name || copy.uploadAria} />
          </div>
        ) : null}
      </Modal>
    </>
  );
}
