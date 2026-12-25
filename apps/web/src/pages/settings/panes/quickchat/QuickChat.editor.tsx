/**
 * 快捷对话入口形象编辑器弹窗（新建 / 编辑自定义形象）。
 *
 * 支持直接粘贴或导入 SVG 矢量动画、自包含 HTML/CSS 3D/Canvas/WebGL 代码、图片地址或预设图标，
 * 内置 Markdown 代码块自动解包、类型识别与沙箱实时预览。
 */
import React, { useEffect, useId, useMemo, useRef, useState } from 'react';
import { useTheme, type Language } from '../../../../host';
import { AppDialog } from '../../../../host/AppDialog';
import { copyText } from '../../../../lib/clipboard';
import {
  describeQuickChatError,
  quickChatApi,
  type QuickChatAvatar,
  type QuickChatAvatarInput,
  type QuickChatAvatarMutationResult,
  type QuickChatRenderType,
  type QuickChatShape,
} from './QuickChat.api';
import { QuickChatAvatarArt, QuickChatEntryChip } from './QuickChat.avatar';
import { QuickChatGlyph } from './QuickChat.icons';
import {
  AVATAR_ICON_OPTIONS,
  MAX_AVATAR_CODE_BYTES,
  MAX_AVATAR_CODE_LABEL,
  MAX_AVATAR_IMAGE_URL_BYTES,
  MIN_AVATAR_PX,
  PRESET_SHAPES,
  RICH_SHAPES,
  avatarColorSwatches,
  defaultAvatarColor,
  defaultShapeForRenderType,
  defaultSizeForRenderType,
  detectPastedAvatarContent,
  formatByteSize,
  parsePositiveDim,
  utf8ByteLength,
  validateAvatarCode,
  validateAvatarImageUrl,
} from './QuickChat.editor.helpers';
import { isSafeAvatarImageUrl, sanitizeSvgToNode } from './QuickChat.sandbox';
import './QuickChat.editor.css';
import { Card, Button, Checkbox, ColorPicker, Form, Input, Radio, Select, Tag, Upload, type InputRef } from 'antd';
type TextAreaRef = React.ComponentRef<typeof Input.TextArea>;


interface EditorCopy {
  createTitle: string;
  editTitle: string;
  nameLabel: string;
  namePlaceholder: string;
  nameRequired: string;
  typeLegend: string;
  types: Record<QuickChatRenderType, string>;
  codeLabelSvg: string;
  codeLabelHtml: string;
  codePlaceholderSvg: string;
  codePlaceholderHtml: string;
  copyBtn: string;
  copiedBtn: string;
  importFileBtn: string;
  switchToHtmlBtn: string;
  imageLabel: string;
  imagePlaceholder: string;
  uploadImageBtn: string;
  uploadTooLarge: string;
  uploadInvalid: string;
  shapeLabel: string;
  shapes: Record<QuickChatShape, string>;
  widthLabel: string;
  heightLabel: string;
  dimError: string;
  iconLabel: string;
  colorLabel: string;
  descLabel: string;
  descPlaceholder: string;
  previewTitle: string;
  previewFloating: string;
  previewCompact: string;
  previewReplay: string;
  previewEmpty: string;
  previewInvalidSvg: string;
  previewInvalidImg: string;
  activateLabel: string;
  cancelBtn: string;
  createBtn: string;
  saveBtn: string;
  savingBtn: string;
  detectedSvg: string;
  detectedHtml: string;
  detectedSvgScript: string;
  detectedImage: string;
  unwrappedSuffix: string;
}

const EDITOR_COPY: Record<Language, EditorCopy> = {
  zh: {
    createTitle: '新建对话形象',
    editTitle: '编辑对话形象',
    nameLabel: '形象名称',
    namePlaceholder: '例如：赛博小猫 · 助手',
    nameRequired: '请填写形象名称',
    typeLegend: '渲染方式',
    types: {
      html: 'HTML / 3D',
      svg: 'SVG 矢量',
      image: '图片',
      preset: '预设图标',
    },
    codeLabelSvg: 'SVG 代码',
    codeLabelHtml: 'HTML / CSS / JS 代码',
    codePlaceholderSvg: '直接粘贴 <svg viewBox="0 0 100 100">...</svg> 代码（自动识别 Markdown 代码块）',
    codePlaceholderHtml: '直接粘贴 HTML / CSS / Canvas / WebGL 代码（透明背景、无外链 CDN，支持自动识别 SVG）',
    copyBtn: '复制代码',
    copiedBtn: '已复制',
    importFileBtn: '导入文件',
    switchToHtmlBtn: '切换为 HTML 沙箱模式',
    imageLabel: '图片地址 / Data URI',
    imagePlaceholder: 'https://example.com/avatar.png 或上传本地图片',
    uploadImageBtn: '上传图片',
    uploadTooLarge: '图片编码后超过 512 KB 上限，请压缩后再试',
    uploadInvalid: '仅支持 PNG、JPG、GIF、WebP、AVIF 或 SVG 图片',
    shapeLabel: '外框形状',
    shapes: {
      free: '无框',
      circle: '圆形',
      cube: '方块',
      capsule: '胶囊',
      bubble: '气泡',
      badge: '徽章',
    },
    widthLabel: '宽 (px)',
    heightLabel: '高 (px)',
    dimError: `尺寸需为不少于 ${MIN_AVATAR_PX} 的整数`,
    iconLabel: '图标',
    colorLabel: '主色',
    descLabel: '简介（可选）',
    descPlaceholder: '用于卡片悬停提示，例如：会眨眼的透明背景 2D 小猫',
    previewTitle: '实时预览',
    previewFloating: '悬浮效果',
    previewCompact: '顶栏 / 列表缩略',
    previewReplay: '重播预览',
    previewEmpty: '粘贴或输入代码后将在此实时预览',
    previewInvalidSvg: 'SVG 暂无法解析，请检查标签闭合',
    previewInvalidImg: '请输入有效的图片链接或上传图片',
    activateLabel: '保存后立即设为当前形象',
    cancelBtn: '取消',
    createBtn: '创建形象',
    saveBtn: '保存修改',
    savingBtn: '保存中…',
    detectedSvg: '已自动识别为 SVG 矢量代码',
    detectedHtml: '已自动识别为 HTML / 3D 动态代码',
    detectedSvgScript: '检测到脚本/事件，已自动切至 HTML 沙箱模式安全运行',
    detectedImage: '已自动识别为图片地址',
    unwrappedSuffix: '（已去除 Markdown 代码块标记）',
  },
  en: {
    createTitle: 'New chat avatar',
    editTitle: 'Edit chat avatar',
    nameLabel: 'Name',
    namePlaceholder: 'e.g. Cyber Cat Assistant',
    nameRequired: 'Enter an avatar name',
    typeLegend: 'Render type',
    types: {
      html: 'HTML / 3D',
      svg: 'SVG Vector',
      image: 'Image',
      preset: 'Preset',
    },
    codeLabelSvg: 'SVG markup',
    codeLabelHtml: 'HTML / CSS / JS code',
    codePlaceholderSvg: 'Paste <svg viewBox="0 0 100 100">...</svg> directly (Markdown fences auto-stripped)',
    codePlaceholderHtml: 'Paste self-contained HTML / CSS / Canvas / WebGL code (transparent background, no external CDN)',
    copyBtn: 'Copy',
    copiedBtn: 'Copied',
    importFileBtn: 'Import file',
    switchToHtmlBtn: 'Switch to HTML sandbox',
    imageLabel: 'Image URL / Data URI',
    imagePlaceholder: 'https://example.com/avatar.png or upload a local image',
    uploadImageBtn: 'Upload image',
    uploadTooLarge: 'Encoded image exceeds the 512 KB limit; please compress it first',
    uploadInvalid: 'Only PNG, JPG, GIF, WebP, AVIF, or SVG images are supported',
    shapeLabel: 'Frame shape',
    shapes: {
      free: 'Frameless',
      circle: 'Circle',
      cube: 'Square',
      capsule: 'Capsule',
      bubble: 'Bubble',
      badge: 'Badge',
    },
    widthLabel: 'Width (px)',
    heightLabel: 'Height (px)',
    dimError: `Enter an integer of at least ${MIN_AVATAR_PX} px`,
    iconLabel: 'Icon',
    colorLabel: 'Accent color',
    descLabel: 'Description (optional)',
    descPlaceholder: 'Shown on hover, e.g. Animated transparent 2D cat',
    previewTitle: 'Live preview',
    previewFloating: 'Floating entry',
    previewCompact: 'Top bar / list',
    previewReplay: 'Reload preview',
    previewEmpty: 'Paste or type code to preview live',
    previewInvalidSvg: 'SVG cannot be parsed yet; check tag syntax',
    previewInvalidImg: 'Enter a valid image URL or upload an image',
    activateLabel: 'Use as active avatar after saving',
    cancelBtn: 'Cancel',
    createBtn: 'Create avatar',
    saveBtn: 'Save changes',
    savingBtn: 'Saving…',
    detectedSvg: 'Auto-detected SVG vector code',
    detectedHtml: 'Auto-detected HTML / 3D code',
    detectedSvgScript: 'Detected script/events; switched to HTML sandbox mode',
    detectedImage: 'Auto-detected image URL',
    unwrappedSuffix: ' (unwrapped Markdown fence)',
  },
};

const RENDER_TYPE_ORDER: readonly QuickChatRenderType[] = ['html', 'svg', 'image', 'preset'];

export interface QuickChatAvatarEditorDialogProps {
  open: boolean;
  mode: 'create' | 'edit';
  avatar?: QuickChatAvatar | null;
  isCurrentlyActive?: boolean;
  onClose: () => void;
  onSaved: (result: QuickChatAvatarMutationResult, mode: 'create' | 'edit') => void;
}

interface FieldErrors {
  name?: string;
  code?: string;
  suggestHtmlSandbox?: boolean;
  imageUrl?: string;
  width?: string;
  height?: string;
}

export function QuickChatAvatarEditorDialog({
  open,
  mode,
  avatar,
  isCurrentlyActive = false,
  onClose,
  onSaved,
}: QuickChatAvatarEditorDialogProps) {
  const { language } = useTheme();
  const t = EDITOR_COPY[language] ?? EDITOR_COPY.zh;

  const baseId = useId();
  const formId = `${baseId}-form`;
  const nameId = `${baseId}-name`;
  const nameErrId = `${baseId}-name-err`;
  const codeId = `${baseId}-code`;
  const codeErrId = `${baseId}-code-err`;
  const imgId = `${baseId}-img`;
  const imgErrId = `${baseId}-img-err`;
  const shapeId = `${baseId}-shape`;
  const widthId = `${baseId}-w`;
  const heightId = `${baseId}-h`;
  const dimErrId = `${baseId}-dim-err`;
  const colorId = `${baseId}-color`;
  const descId = `${baseId}-desc`;

  const nameInputRef = useRef<InputRef | null>(null);
  const codeInputRef = useRef<TextAreaRef | null>(null);
  const imgInputRef = useRef<InputRef | null>(null);
  const widthInputRef = useRef<InputRef | null>(null);
  const heightInputRef = useRef<InputRef | null>(null);
  const copyTimerRef = useRef<number | null>(null);

  const [name, setName] = useState('');
  const [renderType, setRenderType] = useState<QuickChatRenderType>('html');
  const [shape, setShape] = useState<QuickChatShape>('free');
  const [icon, setIcon] = useState('sparkles');
  const [color, setColor] = useState(defaultAvatarColor);
  const [widthText, setWidthText] = useState('120');
  const [heightText, setHeightText] = useState('120');
  const [code, setCode] = useState('');
  const [imageUrl, setImageUrl] = useState('');
  const [description, setDescription] = useState('');
  const [activate, setActivate] = useState(true);

  const [debouncedCode, setDebouncedCode] = useState('');
  const [debouncedImg, setDebouncedImg] = useState('');
  const [previewTick, setPreviewTick] = useState(0);

  const [pasteNotice, setPasteNotice] = useState<string | null>(null);
  const [copied, setCopied] = useState(false);
  const [fieldErrors, setFieldErrors] = useState<FieldErrors>({});
  const [submitError, setSubmitError] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);

  // 打开弹窗时初始化表单草稿
  useEffect(() => {
    if (!open) return;
    if (mode === 'edit' && avatar) {
      const base = avatar.size ?? defaultSizeForRenderType(avatar.renderType);
      const nextCode = avatar.code ?? '';
      const nextImg = avatar.imageUrl ?? '';
      setName(avatar.name);
      setRenderType(avatar.renderType);
      setShape(avatar.shape);
      setIcon(avatar.icon || 'sparkles');
      setColor(avatar.color || defaultAvatarColor());
      setWidthText(String(avatar.width ?? base));
      setHeightText(String(avatar.height ?? base));
      setCode(nextCode);
      setImageUrl(nextImg);
      setDebouncedCode(nextCode);
      setDebouncedImg(nextImg);
      setDescription(avatar.description ?? '');
      setActivate(isCurrentlyActive);
    } else {
      setName('');
      setRenderType('html');
      setShape('free');
      setIcon('sparkles');
      setColor(defaultAvatarColor());
      setWidthText('120');
      setHeightText('120');
      setCode('');
      setImageUrl('');
      setDebouncedCode('');
      setDebouncedImg('');
      setDescription('');
      setActivate(true);
    }
    setPasteNotice(null);
    setCopied(false);
    setFieldErrors({});
    setSubmitError(null);
    setSaving(false);
    setPreviewTick((v) => v + 1);
  }, [open, mode, avatar, isCurrentlyActive]);

  // 预览防抖：避免打字时每敲一个字符都重建沙箱 iframe
  useEffect(() => {
    const timer = window.setTimeout(() => {
      setDebouncedCode(code);
    }, 220);
    return () => window.clearTimeout(timer);
  }, [code]);

  useEffect(() => {
    const timer = window.setTimeout(() => {
      setDebouncedImg(imageUrl);
    }, 220);
    return () => window.clearTimeout(timer);
  }, [imageUrl]);

  useEffect(
    () => () => {
      if (copyTimerRef.current) window.clearTimeout(copyTimerRef.current);
    },
    [],
  );

  const codeBytes = useMemo(() => utf8ByteLength(code.trim()), [code]);
  const codeOverLimit = codeBytes > MAX_AVATAR_CODE_BYTES;

  const parsedW = parsePositiveDim(widthText) ?? defaultSizeForRenderType(renderType);
  const parsedH = parsePositiveDim(heightText) ?? defaultSizeForRenderType(renderType);

  const previewAvatar = useMemo<QuickChatAvatar>(() => {
    const square = parsedW === parsedH;
    return {
      id: avatar?.id || 'draft-preview',
      name: name.trim() || 'Preview',
      renderType,
      shape,
      icon,
      color: color.trim() || defaultAvatarColor(),
      size: Math.max(parsedW, parsedH),
      ...(square ? {} : { width: parsedW, height: parsedH }),
      builtin: false,
      ...(renderType === 'svg' || renderType === 'html' ? { code: debouncedCode.trim() } : {}),
      ...(renderType === 'image' ? { imageUrl: debouncedImg.trim() } : {}),
    };
  }, [avatar?.id, name, renderType, shape, icon, color, parsedW, parsedH, debouncedCode, debouncedImg]);

  const previewReady = useMemo(() => {
    if (renderType === 'preset') return { ok: true, hint: null as string | null };
    if (renderType === 'svg') {
      const trimmed = debouncedCode.trim();
      if (!trimmed) return { ok: false, hint: t.previewEmpty };
      if (typeof DOMParser !== 'undefined' && !sanitizeSvgToNode(trimmed)) {
        return { ok: false, hint: t.previewInvalidSvg };
      }
      return { ok: true, hint: null };
    }
    if (renderType === 'html') {
      if (!debouncedCode.trim()) return { ok: false, hint: t.previewEmpty };
      return { ok: true, hint: null };
    }
    const trimmedImg = debouncedImg.trim();
    if (!trimmedImg) return { ok: false, hint: t.previewInvalidImg };
    if (!isSafeAvatarImageUrl(trimmedImg)) return { ok: false, hint: t.previewInvalidImg };
    return { ok: true, hint: null };
  }, [renderType, debouncedCode, debouncedImg, t]);

  const previewStageScale = useMemo(() => {
    if (renderType === 'preset') return 1;
    const maxDim = Math.max(parsedW, parsedH);
    return maxDim > 164 ? 164 / maxDim : 1;
  }, [renderType, parsedW, parsedH]);

  const handleRenderTypeChange = (nextType: QuickChatRenderType) => {
    const prevDefaultSize = String(defaultSizeForRenderType(renderType));
    const nextDefaultSize = String(defaultSizeForRenderType(nextType));
    setRenderType(nextType);
    if (widthText === prevDefaultSize && heightText === prevDefaultSize) {
      setWidthText(nextDefaultSize);
      setHeightText(nextDefaultSize);
    }
    if (nextType === 'preset' && shape === 'free') {
      setShape('capsule');
    } else if ((nextType === 'svg' || nextType === 'html') && renderType === 'preset') {
      setShape('free');
    } else if (nextType === 'image' && renderType === 'preset') {
      setShape('circle');
    }
    setPasteNotice(null);
    setFieldErrors((prev) => ({
      ...prev,
      code: undefined,
      suggestHtmlSandbox: false,
      imageUrl: undefined,
    }));
  };

  const applyDetectedContent = (rawText: string, fallbackName?: string): boolean => {
    const detected = detectPastedAvatarContent(rawText);
    if (!detected) return false;
    const suffix = detected.unwrappedFence ? t.unwrappedSuffix : '';
    if (detected.renderType === 'image') {
      setRenderType('image');
      setImageUrl(detected.value);
      setDebouncedImg(detected.value);
      setPasteNotice(`${t.detectedImage}${suffix}`);
    } else {
      setRenderType(detected.renderType);
      setCode(detected.value);
      setDebouncedCode(detected.value);
      if (shape !== 'free' && renderType === 'preset') {
        setShape(defaultShapeForRenderType(detected.renderType));
      }
      if (detected.hasScriptInSvg) {
        setPasteNotice(`${t.detectedSvgScript}${suffix}`);
      } else if (detected.renderType === 'svg') {
        setPasteNotice(`${t.detectedSvg}${suffix}`);
      } else {
        setPasteNotice(`${t.detectedHtml}${suffix}`);
      }
    }
    if (!name.trim()) {
      const candidate = detected.suggestedName || fallbackName;
      if (candidate) setName(candidate.slice(0, 40));
    }
    setFieldErrors((prev) => ({
      ...prev,
      code: undefined,
      suggestHtmlSandbox: false,
      imageUrl: undefined,
    }));
    return true;
  };

  const handleCodePaste = (event: React.ClipboardEvent<HTMLTextAreaElement>) => {
    const pasted = event.clipboardData.getData('text');
    if (!pasted.trim()) return;
    const target = event.currentTarget;
    const replacingAll =
      !code.trim() || (target.selectionStart === 0 && target.selectionEnd === code.length);
    if (!replacingAll) return;
    if (applyDetectedContent(pasted)) {
      event.preventDefault();
    }
  };

  const handleCopyCode = async () => {
    const text = code.trim();
    if (!text) return;
    if (!(await copyText(text))) return;
    setCopied(true);
    if (copyTimerRef.current) window.clearTimeout(copyTimerRef.current);
    copyTimerRef.current = window.setTimeout(() => setCopied(false), 1800);
  };

  const handleImportCodeFile = async (file: File) => {
    if (!file) return;
    const stem = file.name.replace(/\.[^.]+$/, '').trim();
    const content = await file.text();
    if (!applyDetectedContent(content, stem)) {
      const isSvg = /\.svg$/i.test(file.name);
      const nextType: QuickChatRenderType = isSvg ? 'svg' : 'html';
      setRenderType(nextType);
      setCode(content);
      setDebouncedCode(content);
      if (!name.trim() && stem) setName(stem.slice(0, 40));
    }
  };

  const handleUploadImage = (file: File) => {
    if (!file) return;
    if (!/^image\/(png|jpeg|jpg|gif|webp|avif|svg\+xml)$/i.test(file.type)) {
      setFieldErrors((prev) => ({ ...prev, imageUrl: t.uploadInvalid }));
      return;
    }
    const stem = file.name.replace(/\.[^.]+$/, '').trim();
    const reader = new FileReader();
    reader.onload = () => {
      const dataUrl = typeof reader.result === 'string' ? reader.result : '';
      if (!dataUrl || !isSafeAvatarImageUrl(dataUrl)) {
        setFieldErrors((prev) => ({ ...prev, imageUrl: t.uploadInvalid }));
        return;
      }
      if (utf8ByteLength(dataUrl) > MAX_AVATAR_IMAGE_URL_BYTES) {
        setFieldErrors((prev) => ({ ...prev, imageUrl: t.uploadTooLarge }));
        return;
      }
      setImageUrl(dataUrl);
      setDebouncedImg(dataUrl);
      if (!name.trim() && stem) setName(stem.slice(0, 40));
      setFieldErrors((prev) => ({ ...prev, imageUrl: undefined }));
    };
    reader.readAsDataURL(file);
  };

  const validateNameField = (val: string): string | undefined =>
    val.trim() ? undefined : t.nameRequired;

  const validateCodeField = (rt: QuickChatRenderType, val: string): FieldErrors => {
    if (rt !== 'svg' && rt !== 'html') return {};
    const res = validateAvatarCode(rt, val, language);
    return {
      code: res.error ?? undefined,
      suggestHtmlSandbox: res.suggestHtmlSandbox,
    };
  };

  const validateDimFields = (wStr: string, hStr: string): Pick<FieldErrors, 'width' | 'height'> => {
    if (renderType === 'preset') return {};
    return {
      width: parsePositiveDim(wStr) === null ? t.dimError : undefined,
      height: parsePositiveDim(hStr) === null ? t.dimError : undefined,
    };
  };

  const handleSubmit = async () => {
        if (saving) return;

    const nextErrors: FieldErrors = {
      name: validateNameField(name),
      ...validateCodeField(renderType, code),
      imageUrl: renderType === 'image' ? (validateAvatarImageUrl(imageUrl, language) ?? undefined) : undefined,
      ...validateDimFields(widthText, heightText),
    };

    const hasError = Boolean(
      nextErrors.name || nextErrors.code || nextErrors.imageUrl || nextErrors.width || nextErrors.height,
    );
    setFieldErrors(nextErrors);
    setSubmitError(null);

    if (hasError) {
      // 提交失败时把焦点移动到第一个错误字段
      if (nextErrors.name) nameInputRef.current?.focus();
      else if (nextErrors.code) codeInputRef.current?.focus();
      else if (nextErrors.imageUrl) imgInputRef.current?.focus();
      else if (nextErrors.width) widthInputRef.current?.focus();
      else if (nextErrors.height) heightInputRef.current?.focus();
      return;
    }

    const wNum = parsePositiveDim(widthText);
    const hNum = parsePositiveDim(heightText);
    const isRich = renderType !== 'preset';
    const isSquare = !isRich || (wNum !== null && hNum !== null && wNum === hNum);

    const payload: QuickChatAvatarInput = {
      name: name.trim(),
      renderType,
      shape,
      icon,
      color: color.trim(),
      description: description.trim(),
      activate,
      ...(isRich
        ? isSquare
          ? { size: wNum ?? defaultSizeForRenderType(renderType), width: null, height: null }
          : { width: wNum, height: hNum, size: null }
        : { size: 40, width: null, height: null }),
      ...(renderType === 'svg' || renderType === 'html' ? { code: code.trim() } : {}),
      ...(renderType === 'image' ? { imageUrl: imageUrl.trim() } : {}),
    };

    setSaving(true);
    try {
      const result =
        mode === 'edit' && avatar
          ? await quickChatApi.updateAvatar(avatar.id, payload)
          : await quickChatApi.createAvatar(payload);
      onSaved(result, mode);
    } catch (err) {
      setSubmitError(describeQuickChatError(err, language));
      setSaving(false);
    }
  };

  const shapeChoices = renderType === 'preset' ? PRESET_SHAPES : RICH_SHAPES;
  const isCodeType = renderType === 'svg' || renderType === 'html';

  const footer = (
    <div className="qc-ed-footer">
      <label className="checkbox qc-ed-activate">
        <Checkbox

          checked={activate}
          disabled={saving || (mode === 'edit' && isCurrentlyActive)}
          onChange={(event) => setActivate(event.target.checked)}
        />
        <span>{t.activateLabel}</span>
      </label>
      <div className="qc-ed-footer-actions">
        <Button htmlType="button" className="btn" onClick={onClose} disabled={saving}>
          {t.cancelBtn}
        </Button>
        <Button htmlType="submit" form={formId} className="btn btn-primary" disabled={saving} type="primary">
          <QuickChatGlyph name="save" />
          {saving ? t.savingBtn : mode === 'edit' ? t.saveBtn : t.createBtn}
        </Button>
      </div>
    </div>
  );

  return (
    <AppDialog
      open={open}
      onClose={onClose}
      title={mode === 'edit' ? t.editTitle : t.createTitle}
      size="lg"
      busy={saving}
      footer={footer}
    >
      <Form id={formId} className="qc-ed-form" onFinish={() => void handleSubmit()} noValidate>
        {submitError ? (
          <div className="callout callout--danger qc-ed-alert" role="alert">
            {submitError}
          </div>
        ) : null}

        <div className="qc-ed-layout">
          <div className="qc-ed-main">
            <div className="field">
              <label className="field-label" htmlFor={nameId}>
                {t.nameLabel} <span className="req" aria-hidden="true">*</span>
              </label>
              <Input
                ref={nameInputRef}
                id={nameId}
                name="name"
                type="text"
                className={`input${fieldErrors.name ? ' is-invalid' : ''}`}
                maxLength={40}
                required
                data-autofocus
                placeholder={t.namePlaceholder}
                value={name}
                aria-invalid={fieldErrors.name ? 'true' : 'false'}
                aria-describedby={fieldErrors.name ? nameErrId : undefined}
                onChange={(event) => {
                  const val = event.target.value;
                  setName(val);
                  if (fieldErrors.name && val.trim()) {
                    setFieldErrors((prev) => ({ ...prev, name: undefined }));
                  }
                }}
                onBlur={() => {
                  if (name || fieldErrors.name) {
                    setFieldErrors((prev) => ({ ...prev, name: validateNameField(name) }));
                  }
                }}
              />
              {fieldErrors.name ? (
                <span id={nameErrId} className="qc-ed-field-err">
                  {fieldErrors.name}
                </span>
              ) : null}
            </div>

            <fieldset className="plain-fieldset qc-ed-fieldset">
              <legend className="field-label">{t.typeLegend}</legend>
              <Radio.Group
                className="qc-ed-type-grid"
                value={renderType}
                onChange={(event) => handleRenderTypeChange(event.target.value as QuickChatRenderType)}
              >
                {RENDER_TYPE_ORDER.map((rt) => (
                  <Radio
                    key={rt}
                    value={rt}
                    className={`qc-ed-type-pill${renderType === rt ? ' is-active' : ''}`}
                  >
                    {t.types[rt]}
                  </Radio>
                ))}
              </Radio.Group>
            </fieldset>

            {isCodeType ? (
              <div className="field">
                <div className="qc-ed-code-head">
                  <label className="field-label" htmlFor={codeId}>
                    {renderType === 'svg' ? t.codeLabelSvg : t.codeLabelHtml}
                    <span className="req" aria-hidden="true">*</span>
                  </label>
                  <div className="qc-ed-code-tools">
                    <span className={`qc-ed-bytes${codeOverLimit ? ' is-over' : ''}`}>
                      {formatByteSize(codeBytes)} / {MAX_AVATAR_CODE_LABEL}
                    </span>
                    <Upload
                      accept=".svg,.html,.htm,image/svg+xml,text/html"
                      showUploadList={false}
                      beforeUpload={(file) => {
                        void handleImportCodeFile(file);
                        return false;
                      }}
                    >
                      <Button
                        htmlType="button"
                        className="btn btn-sm btn-ghost"
                        disabled={saving}
                        type="text"
                        size="small"
                      >
                        <QuickChatGlyph name="upload" />
                        {t.importFileBtn}
                      </Button>
                    </Upload>
                    <Button
                      htmlType="button"
                      className="btn btn-sm btn-ghost"
                      onClick={() => void handleCopyCode()}
                      disabled={!code.trim()}
                     type="text" size="small">
                      <QuickChatGlyph name={copied ? 'check' : 'copy'} />
                      {copied ? t.copiedBtn : t.copyBtn}
                    </Button>
                  </div>
                </div>
                <Input.TextArea
                  ref={codeInputRef}
                  id={codeId}
                  name="code"
                  className={`textarea qc-ed-code${fieldErrors.code ? ' is-invalid' : ''}`}
                  rows={10}
                  required
                  spellCheck={false}
                  autoCorrect="off"
                  autoCapitalize="none"
                  placeholder={renderType === 'svg' ? t.codePlaceholderSvg : t.codePlaceholderHtml}
                  value={code}
                  aria-invalid={fieldErrors.code ? 'true' : 'false'}
                  aria-describedby={fieldErrors.code ? codeErrId : undefined}
                  onPaste={handleCodePaste}
                  onChange={(event) => {
                    const val = event.target.value;
                    setCode(val);
                    if (pasteNotice) setPasteNotice(null);
                    if (fieldErrors.code) {
                      const check = validateCodeField(renderType, val);
                      if (!check.code) {
                        setFieldErrors((prev) => ({
                          ...prev,
                          code: undefined,
                          suggestHtmlSandbox: false,
                        }));
                      }
                    }
                  }}
                  onBlur={() => {
                    if (code.trim() || fieldErrors.code) {
                      setFieldErrors((prev) => ({
                        ...prev,
                        ...validateCodeField(renderType, code),
                      }));
                    }
                  }}
                />
                {pasteNotice ? (
                  <span className="qc-ed-paste-notice" role="status">
                    {pasteNotice}
                  </span>
                ) : null}
                {fieldErrors.code ? (
                  <div id={codeErrId} className="qc-ed-field-err-row">
                    <span className="qc-ed-field-err">{fieldErrors.code}</span>
                    {fieldErrors.suggestHtmlSandbox ? (
                      <Button
                        htmlType="button"
                        className="btn btn-sm btn-soft"
                        onClick={() => handleRenderTypeChange('html')}
                       size="small">
                        {t.switchToHtmlBtn}
                      </Button>
                    ) : null}
                  </div>
                ) : null}
              </div>
            ) : null}

            {renderType === 'image' ? (
              <div className="field">
                <div className="qc-ed-code-head">
                  <label className="field-label" htmlFor={imgId}>
                    {t.imageLabel} <span className="req" aria-hidden="true">*</span>
                  </label>
                  <Upload
                    accept="image/png,image/jpeg,image/gif,image/webp,image/avif,image/svg+xml"
                    showUploadList={false}
                    beforeUpload={(file) => {
                      handleUploadImage(file);
                      return false;
                    }}
                  >
                    <Button
                      htmlType="button"
                      className="btn btn-sm btn-ghost"
                      disabled={saving}
                      type="text"
                      size="small"
                    >
                      <QuickChatGlyph name="upload" />
                      {t.uploadImageBtn}
                    </Button>
                  </Upload>
                </div>
                <Input
                  ref={imgInputRef}
                  id={imgId}
                  name="imageUrl"
                  type="text"
                  className={`input qc-ed-mono${fieldErrors.imageUrl ? ' is-invalid' : ''}`}
                  required
                  spellCheck={false}
                  autoCorrect="off"
                  autoCapitalize="none"
                  placeholder={t.imagePlaceholder}
                  value={imageUrl}
                  aria-invalid={fieldErrors.imageUrl ? 'true' : 'false'}
                  aria-describedby={fieldErrors.imageUrl ? imgErrId : undefined}
                  onChange={(event) => {
                    const val = event.target.value;
                    setImageUrl(val);
                    if (fieldErrors.imageUrl && !validateAvatarImageUrl(val, language)) {
                      setFieldErrors((prev) => ({ ...prev, imageUrl: undefined }));
                    }
                  }}
                  onBlur={() => {
                    if (imageUrl.trim() || fieldErrors.imageUrl) {
                      setFieldErrors((prev) => ({
                        ...prev,
                        imageUrl: validateAvatarImageUrl(imageUrl, language) ?? undefined,
                      }));
                    }
                  }}
                />
                {fieldErrors.imageUrl ? (
                  <span id={imgErrId} className="qc-ed-field-err">
                    {fieldErrors.imageUrl}
                  </span>
                ) : null}
              </div>
            ) : null}

            {renderType === 'preset' ? (
              <div className="qc-ed-preset-block">
                <div className="field">
                  <span className="field-label">{t.iconLabel}</span>
                  <Radio.Group
                    className="qc-ed-icon-grid"
                    value={icon}
                    aria-label={t.iconLabel}
                    onChange={(event) => setIcon(event.target.value)}
                  >
                    {AVATAR_ICON_OPTIONS.map((item) => {
                      const active = icon === item;
                      return (
                        <Radio
                          key={item}
                          value={item}
                          aria-label={item}
                          className={active ? 'qc-ed-icon-btn is-active' : 'qc-ed-icon-btn'}
                        >
                          <QuickChatGlyph name={item} />
                        </Radio>
                      );
                    })}
                  </Radio.Group>
                </div>
                <div className="field">
                  <label className="field-label" htmlFor={colorId}>
                    {t.colorLabel}
                  </label>
                  <div className="qc-ed-color-row">
                    <ColorPicker
                      className="qc-ed-color-picker"
                      aria-label={t.colorLabel}
                      value={/^#[0-9a-f]{6}$/i.test(color) ? color : defaultAvatarColor()}
                      onChange={(value) => setColor(value.toHexString())}
                      format="hex"
                      disabledAlpha
                    />
                    <Input
                      id={colorId}
                      name="color"
                      type="text"
                      className="input qc-ed-color-hex"
                      spellCheck={false}
                      autoCorrect="off"
                      autoCapitalize="none"
                      value={color}
                      onChange={(event) => setColor(event.target.value)}
                    />
                    <div className="qc-ed-swatches">
                      {avatarColorSwatches().map((swatch) => (
                        <Button
                          key={swatch}
                          htmlType="button"
                          className={`qc-ed-swatch${color.toLowerCase() === swatch ? ' is-active' : ''}`}
                          style={{ '--qc-swatch': swatch } as React.CSSProperties}
                          aria-label={swatch}
                          onClick={() => setColor(swatch)}
                        />
                      ))}
                    </div>
                  </div>
                </div>
              </div>
            ) : null}

            <div className={renderType === 'preset' ? 'qc-ed-meta-row qc-ed-meta-row--preset' : 'qc-ed-meta-row'}>
              <div className="field">
                <label className="field-label" htmlFor={shapeId}>
                  {t.shapeLabel}
                </label>
                  <Select
                    id={shapeId}
                    className="select"
                    value={shape}
                    onChange={(value) => setShape(value as QuickChatShape)}
                  >
                    {shapeChoices.map((s) => (
                      <Select.Option key={s} value={s}>
                        {t.shapes[s]}
                      </Select.Option>
                    ))}
                  </Select>
              </div>

              {renderType !== 'preset' ? (
                <>
                  <div className="field">
                    <label className="field-label" htmlFor={widthId}>
                      {t.widthLabel}
                    </label>
                    <Input
                      ref={widthInputRef}
                      id={widthId}
                      name="width"
                      type="text"
                      inputMode="numeric"
                      className={`input${fieldErrors.width ? ' is-invalid' : ''}`}
                      value={widthText}
                      aria-invalid={fieldErrors.width ? 'true' : 'false'}
                      aria-describedby={fieldErrors.width ? dimErrId : undefined}
                      onChange={(event) => {
                        const val = event.target.value;
                        setWidthText(val);
                        if (fieldErrors.width && parsePositiveDim(val) !== null) {
                          setFieldErrors((prev) => ({ ...prev, width: undefined }));
                        }
                      }}
                      onBlur={() => {
                        setFieldErrors((prev) => ({
                          ...prev,
                          width: parsePositiveDim(widthText) === null ? t.dimError : undefined,
                        }));
                      }}
                    />
                  </div>
                  <div className="field">
                    <label className="field-label" htmlFor={heightId}>
                      {t.heightLabel}
                    </label>
                    <Input
                      ref={heightInputRef}
                      id={heightId}
                      name="height"
                      type="text"
                      inputMode="numeric"
                      className={`input${fieldErrors.height ? ' is-invalid' : ''}`}
                      value={heightText}
                      aria-invalid={fieldErrors.height ? 'true' : 'false'}
                      aria-describedby={fieldErrors.height ? dimErrId : undefined}
                      onChange={(event) => {
                        const val = event.target.value;
                        setHeightText(val);
                        if (fieldErrors.height && parsePositiveDim(val) !== null) {
                          setFieldErrors((prev) => ({ ...prev, height: undefined }));
                        }
                      }}
                      onBlur={() => {
                        setFieldErrors((prev) => ({
                          ...prev,
                          height: parsePositiveDim(heightText) === null ? t.dimError : undefined,
                        }));
                      }}
                    />
                  </div>
                </>
              ) : null}
            </div>
            {fieldErrors.width || fieldErrors.height ? (
              <span id={dimErrId} className="qc-ed-field-err">
                {fieldErrors.width || fieldErrors.height}
              </span>
            ) : null}

            <div className="field">
              <label className="field-label" htmlFor={descId}>
                {t.descLabel}
              </label>
              <Input
                id={descId}
                name="description"
                type="text"
                className="input"
                maxLength={200}
                placeholder={t.descPlaceholder}
                value={description}
                onChange={(event) => setDescription(event.target.value)}
              />
            </div>
          </div>

          <aside className="qc-ed-preview" aria-label={t.previewTitle}>
            <div className="qc-ed-preview-head">
              <span>{t.previewTitle}</span>
              {renderType === 'html' ? (
                <Button
                  htmlType="button"
                  className="btn btn-sm btn-ghost"
                  onClick={() => setPreviewTick((v) => v + 1)}
                  disabled={!debouncedCode.trim()}
                 type="text" size="small">
                  <QuickChatGlyph name="refresh" />
                  {t.previewReplay}
                </Button>
              ) : null}
            </div>

            <div className="qc-ed-stage">
              {previewReady.ok ? (
                <div
                  key={previewTick}
                  className="qc-ed-stage-item"
                  style={
                    previewStageScale < 1
                      ? { transform: `scale(${previewStageScale})` }
                      : undefined
                  }
                >
                  <QuickChatEntryChip avatar={previewAvatar} size="md" />
                </div>
              ) : (
                <p className="qc-ed-stage-empty">{previewReady.hint}</p>
              )}
            </div>

            <div className="meta-row">
              <span>{t.previewFloating}</span>
              <Tag color="default" className="qc-ed-dim-tag">
                {renderType === 'preset'
                  ? '40 px'
                  : `${parsedW} × ${parsedH} px${previewStageScale < 1 ? ` · ${Math.round(previewStageScale * 100)}%` : ''}`}
              </Tag>
            </div>

            <Card className="qc-ed-compact-card">
              <span className="qc-ed-compact-label">{t.previewCompact}</span>
              <div className="qc-ed-compact-row">
                <QuickChatAvatarArt avatar={previewAvatar} size="sm" />
                <span className="ellipsis-title ellipsis-title--xs">{name.trim() || t.namePlaceholder}</span>
              </div>
            </Card>
          </aside>
        </div>
      </Form>
    </AppDialog>
  );
}
