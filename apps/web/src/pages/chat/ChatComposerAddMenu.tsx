/**
 * 对话输入区左下方「+」更多操作菜单（完整对话页 + 快捷对话抽屉共用）：
 * - 第一项：图片（复用 antd <Upload>，非视觉模型走 onBlockedPick 提示）；
 * - 第二项：插件开发模式开关（收拢原工具栏独立 Switch，菜单内呈现当前激活态）。
 * 弹层经 portal 挂到 body，避免被输入区或抽屉 overflow 裁剪。
 */
import { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { Button, Upload } from 'antd';
import { FileText, Image, Plus, Puzzle } from 'lucide-react';
import type { Language } from '../../host/ThemeProvider';
import { AppCheckMark } from '../../components';
import { CHAT_IMAGE_ACCEPT, CHAT_IMAGE_COPY } from './ChatImageAttachments.validation';
import {
  CHAT_DOCUMENT_ACCEPT,
  CHAT_DOCUMENT_COPY,
} from './ChatDocumentAttachments.validation';
import './ChatComposerAddMenu.css';

const ADD_MENU_COPY: Record<
  Language,
  {
    triggerAria: string;
    triggerTitle: string;
    head: string;
    imageLabel: string;
    imageDesc: string;
    builderDescOn: string;
    builderDescOff: string;
  }
> = {
  zh: {
    triggerAria: '添加内容或切换模式',
    triggerTitle: '添加',
    head: '添加',
    imageLabel: '图片',
    imageDesc: '上传、粘贴或拖拽',
    builderDescOn: '退出插件开发模式',
    builderDescOff: '进入插件开发模式',
  },
  en: {
    triggerAria: 'Add content or switch mode',
    triggerTitle: 'Add',
    head: 'Add',
    imageLabel: 'Image',
    imageDesc: 'Upload, paste or drop',
    builderDescOn: 'Exit plugin builder mode',
    builderDescOff: 'Enter plugin builder mode',
  },
};

export interface ChatComposerAddMenuProps {
  disabled?: boolean;
  language: Language;
  /** 图片上传回调；不传则不渲染「图片」菜单项。 */
  onPickFiles?: (files: File[]) => void;
  /** 文档上传回调（Word / Markdown）；不传则不渲染「文件」菜单项。 */
  onPickDocuments?: (files: File[]) => void;
  /** 当前模型不支持视觉时的兜底回调（WHTEST-1370）：入口常显，点击解释原因。 */
  onBlockedPick?: () => void;
  /** 是否有插件开发权限；为 false 时不渲染「插件开发模式」菜单项。 */
  canPluginBuilder?: boolean;
  builderActive?: boolean;
  builderLabel: string;
  onToggleBuilder?: (next: boolean) => void;
  /** 区分完整对话页与快捷对话抽屉的自动化选择器标记。 */
  builderToggleAttr?: 'page' | 'quickchat';
}

interface MenuPos {
  left: number;
  top: number;
  width: number;
}

export function ChatComposerAddMenu({
  disabled = false,
  language,
  onPickFiles,
  onPickDocuments,
  onBlockedPick,
  canPluginBuilder = false,
  builderActive = false,
  builderLabel,
  onToggleBuilder,
  builderToggleAttr = 'page',
}: ChatComposerAddMenuProps) {
  const copy = ADD_MENU_COPY[language] ?? ADD_MENU_COPY.zh;
  const imgCopy = CHAT_IMAGE_COPY[language] ?? CHAT_IMAGE_COPY.zh;
  const docCopy = CHAT_DOCUMENT_COPY[language] ?? CHAT_DOCUMENT_COPY.zh;
  const [open, setOpen] = useState(false);
  const [pos, setPos] = useState<MenuPos | null>(null);
  const triggerRef = useRef<HTMLButtonElement>(null);
  const menuRef = useRef<HTMLDivElement>(null);
  const uploadHostRef = useRef<HTMLSpanElement>(null);
  const docUploadHostRef = useRef<HTMLSpanElement>(null);

  const showImage = Boolean(onPickFiles);
  const showDocument = Boolean(onPickDocuments);
  const showBuilder = Boolean(canPluginBuilder);

  const close = useCallback((restoreFocus: boolean) => {
    setOpen(false);
    setPos(null);
    if (restoreFocus) triggerRef.current?.focus();
  }, []);

  const reposition = useCallback(() => {
    const trigger = triggerRef.current;
    const menu = menuRef.current;
    if (!trigger || !menu) return;
    const box = trigger.closest('.composer-box, .qc-composer-box');
    const anchorRect = (box ?? trigger).getBoundingClientRect();
    const vw = window.innerWidth;
    const vh = window.innerHeight;
    const edge = 16;
    const gap = 8;
    const maxW = Math.max(220, vw - edge * 2);
    const width = Math.min(Math.max(280, Math.min(380, anchorRect.width)), maxW);
    const rawLeft = anchorRect.left;
    const left = Math.max(edge, Math.min(rawLeft, vw - width - edge));
    const mh = menu.offsetHeight || 120;
    const spaceAbove = anchorRect.top - edge - gap;
    const top =
      mh <= spaceAbove || anchorRect.top > vh - anchorRect.bottom
        ? Math.max(edge, anchorRect.top - gap - mh)
        : Math.min(vh - edge - mh, anchorRect.bottom + gap);
    setPos((prev) =>
      prev && prev.top === top && prev.left === left && prev.width === width
        ? prev
        : { top, left, width },
    );
  }, []);

  useEffect(() => {
    if (!open) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        event.preventDefault();
        event.stopPropagation();
        close(true);
        return;
      }
      if (!menuRef.current) return;
      const items = Array.from(
        menuRef.current.querySelectorAll<HTMLButtonElement>('[role="menuitem"], [role="menuitemcheckbox"]'),
      );
      if (items.length === 0) return;
      const idx = items.indexOf(document.activeElement as HTMLButtonElement);
      if (event.key === 'ArrowDown') {
        event.preventDefault();
        items[(idx + 1 + items.length) % items.length]?.focus();
      } else if (event.key === 'ArrowUp') {
        event.preventDefault();
        items[(idx - 1 + items.length) % items.length]?.focus();
      } else if (event.key === 'Home') {
        event.preventDefault();
        items[0]?.focus();
      } else if (event.key === 'End') {
        event.preventDefault();
        items[items.length - 1]?.focus();
      }
    };
    const onPointerDown = (event: PointerEvent) => {
      const target = event.target instanceof Node ? event.target : null;
      if (!target) return;
      if (menuRef.current?.contains(target) || triggerRef.current?.contains(target)) return;
      close(false);
    };
    window.addEventListener('keydown', onKeyDown, true);
    document.addEventListener('pointerdown', onPointerDown, true);
    return () => {
      window.removeEventListener('keydown', onKeyDown, true);
      document.removeEventListener('pointerdown', onPointerDown, true);
    };
  }, [open, close]);

  useLayoutEffect(() => {
    if (!open) return;
    reposition();
    const raf = window.requestAnimationFrame(() => {
      reposition();
      const first = menuRef.current?.querySelector<HTMLButtonElement>(
        '[role="menuitem"], [role="menuitemcheckbox"]',
      );
      first?.focus();
    });
    return () => window.cancelAnimationFrame(raf);
  }, [open, reposition]);

  useEffect(() => {
    if (!open) return;
    const onReflow = () => reposition();
    window.addEventListener('resize', onReflow);
    window.addEventListener('scroll', onReflow, true);
    return () => {
      window.removeEventListener('resize', onReflow);
      window.removeEventListener('scroll', onReflow, true);
    };
  }, [open, reposition]);

  if (!showImage && !showDocument && !showBuilder) return null;

  const toggle = () => {
    if (disabled) return;
    if (open) {
      close(false);
    } else {
      setPos(null);
      setOpen(true);
    }
  };

  const handleImageClick = () => {
    if (disabled) return;
    if (onBlockedPick) {
      close(true);
      onBlockedPick();
      return;
    }
    // 保持 antd <Upload> 挂载在菜单外，在点击手势内同步唤起文件框后再收起菜单，
    // 避免弹层卸载导致 beforeUpload 不触发。
    const fileInput = uploadHostRef.current?.querySelector<HTMLInputElement>('input[type="file"]');
    fileInput?.click();
    close(false);
  };

  const handleDocumentClick = () => {
    if (disabled) return;
    const fileInput = docUploadHostRef.current?.querySelector<HTMLInputElement>('input[type="file"]');
    fileInput?.click();
    close(false);
  };

  const handleBuilderClick = () => {
    if (disabled) return;
    onToggleBuilder?.(!builderActive);
    close(true);
  };

  const builderDataAttr =
    builderToggleAttr === 'quickchat'
      ? { 'data-qc-plugin-builder-toggle': 'true' }
      : { 'data-plugin-builder-toggle': 'true' };

  return (
    <div className="chat-add-menu-wrap">
      {showImage && !onBlockedPick ? (
        <span ref={uploadHostRef} className="chat-add-menu-upload-host" aria-hidden="true">
          <Upload
            accept={CHAT_IMAGE_ACCEPT}
            multiple
            showUploadList={false}
            fileList={[]}
            disabled={disabled}
            beforeUpload={(file, fileList) => {
              if (file.uid === fileList[fileList.length - 1]?.uid) onPickFiles?.(fileList);
              return false;
            }}
          >
            <Button tabIndex={-1} htmlType="button" />
          </Upload>
        </span>
      ) : null}
      {showDocument ? (
        <span ref={docUploadHostRef} className="chat-add-menu-upload-host" aria-hidden="true">
          <Upload
            accept={CHAT_DOCUMENT_ACCEPT}
            multiple
            showUploadList={false}
            fileList={[]}
            disabled={disabled}
            beforeUpload={(file, fileList) => {
              if (file.uid === fileList[fileList.length - 1]?.uid) onPickDocuments?.(fileList);
              return false;
            }}
          >
            <Button tabIndex={-1} htmlType="button" />
          </Upload>
        </span>
      ) : null}

      <Button
        ref={triggerRef}
        htmlType="button"
        className={`chat-toolbar-btn chat-toolbar-btn--icon chat-add-menu-trigger${builderActive ? ' is-builder-active' : ''}`}
        aria-haspopup="menu"
        aria-expanded={open}
        aria-label={copy.triggerAria}
        title={copy.triggerTitle}
        disabled={disabled}
        onClick={toggle}
      >
        <span className="chat-tool-icon" aria-hidden="true">
          <Plus strokeWidth={1.9} />
        </span>
      </Button>

      {open
        ? createPortal(
            <div
              ref={menuRef}
              className="chat-add-menu"
              role="menu"
              aria-label={copy.triggerAria}
              style={{
                position: 'fixed',
                left: pos ? pos.left : 0,
                top: pos ? pos.top : 0,
                width: pos ? pos.width : undefined,
                zIndex: 'var(--z-inline-overlay)',
                visibility: pos ? 'visible' : 'hidden',
              }}
            >
              <div className="chat-add-menu-head">{copy.head}</div>
              <div className="chat-add-menu-list">
                {showImage ? (
                  <Button
                    htmlType="button"
                    role="menuitem"
                    className="chat-add-menu-item"
                    title={imgCopy.uploadTitle}
                    disabled={disabled}
                    onClick={handleImageClick}
                  >
                    <span className="chat-add-menu-item-icon" aria-hidden="true">
                      <Image size={16} strokeWidth={1.8} />
                    </span>
                    <span className="chat-add-menu-item-label">{copy.imageLabel}</span>
                    <span className="chat-add-menu-item-desc">{copy.imageDesc}</span>
                  </Button>
                ) : null}
                {showDocument ? (
                  <Button
                    htmlType="button"
                    role="menuitem"
                    className="chat-add-menu-item"
                    title={docCopy.uploadTitle}
                    disabled={disabled}
                    onClick={handleDocumentClick}
                  >
                    <span className="chat-add-menu-item-icon" aria-hidden="true">
                      <FileText size={16} strokeWidth={1.8} />
                    </span>
                    <span className="chat-add-menu-item-label">{docCopy.label}</span>
                    <span className="chat-add-menu-item-desc">{docCopy.desc}</span>
                  </Button>
                ) : null}
                {showBuilder ? (
                  <Button
                    htmlType="button"
                    role="menuitemcheckbox"
                    aria-checked={builderActive}
                    className={`chat-add-menu-item${builderActive ? ' is-selected' : ''}`}
                    title={builderLabel}
                    disabled={disabled}
                    {...builderDataAttr}
                    onClick={handleBuilderClick}
                  >
                    <span className="chat-add-menu-item-icon" aria-hidden="true">
                      <Puzzle size={16} strokeWidth={1.8} />
                    </span>
                    <span className="chat-add-menu-item-label">{builderLabel}</span>
                    <span className="chat-add-menu-item-desc">
                      {builderActive ? copy.builderDescOn : copy.builderDescOff}
                    </span>
                    {builderActive ? (
                      <span className="chat-add-menu-item-check" aria-hidden="true">
                        <AppCheckMark />
                      </span>
                    ) : null}
                  </Button>
                ) : null}
              </div>
            </div>,
            document.body,
          )
        : null}
    </div>
  );
}
