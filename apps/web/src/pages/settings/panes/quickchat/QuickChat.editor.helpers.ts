/**
 * 快捷对话自定义形象编辑器的纯函数：代码智能识别（自动去 Markdown 代码块围栏、区分 SVG / HTML / 图片）、
 * 客户端即时校验（与后端规则一致，避免提交后才发现外链或超限）与字节统计。
 */
import type { Language } from '../../../../host';
import type { QuickChatRenderType, QuickChatShape } from './QuickChat.api';
import { isSafeAvatarImageUrl, sanitizeSvgToNode } from './QuickChat.sandbox';

export const MAX_AVATAR_CODE_BYTES = 2 * 1024 * 1024;
export const MAX_AVATAR_CODE_LABEL = '2 MB';
export const MAX_AVATAR_IMAGE_URL_BYTES = 524_288;
export const MIN_AVATAR_PX = 24;

export const AVATAR_ICON_OPTIONS = [
  'sparkles',
  'bot',
  'brain',
  'message',
  'zap',
  'wand',
  'shield-check',
] as const;

/**
 * 头像默认色 = 品牌主色：运行时读 theme.css 的 `--btn-primary-bg`，读不到（如测试环境）才回落静态值。
 * 这是全项目唯一允许回落品牌色的静态字面量，避免出现第二处会漂移的品牌蓝事实源。
 */
export function defaultAvatarColor(): string {
  return readTokenColor('--btn-primary-bg') ?? '#00AAF7';
}

/** 读取根元素上的颜色 token，非法或不可用时返回 null（SSR/测试环境兜底）。 */
function readTokenColor(tokenName: string): string | null {
  if (typeof document !== 'undefined' && typeof getComputedStyle === 'function') {
    const value = getComputedStyle(document.documentElement).getPropertyValue(tokenName).trim();
    if (/^#[0-9a-f]{6}$/i.test(value)) return value;
  }
  return null;
}

/**
 * 用户可选预设色板（用户内容数据，非 UI Token；首项「品牌主色」由 avatarColorSwatches() 动态注入）。
 * 色值已收编为 theme.css 的 `--avatar-swatch-1..5`，读不到时回落同值字面量——数据值不变，仅来源入册。
 */
const AVATAR_COLOR_PRESET_TOKENS = [
  '--avatar-swatch-1',
  '--avatar-swatch-2',
  '--avatar-swatch-3',
  '--avatar-swatch-4',
  '--avatar-swatch-5',
] as const;

const AVATAR_COLOR_PRESET_FALLBACKS = ['#722ed1', '#00b42a', '#ff7d00', '#13c2c2', '#eb2f96'] as const;

export function avatarColorSwatches(): string[] {
  return [
    defaultAvatarColor(),
    ...AVATAR_COLOR_PRESET_TOKENS.map((token, index) => readTokenColor(token) ?? AVATAR_COLOR_PRESET_FALLBACKS[index]),
  ];
}

export const RICH_SHAPES: readonly QuickChatShape[] = [
  'free',
  'circle',
  'cube',
  'capsule',
  'bubble',
  'badge',
];

export const PRESET_SHAPES: readonly QuickChatShape[] = [
  'capsule',
  'circle',
  'cube',
  'bubble',
  'badge',
];

const FENCE_RE = /^```([a-zA-Z0-9_-]*)\r?\n([\s\S]*?)\r?\n?```$/;
const SVG_DANGEROUS_TAG_RE = /<\s*(?:script|foreignobject|iframe|object|embed|applet|meta|base)\b/i;
const SVG_EVENT_ATTR_RE = /(?:^|[\s/])on[a-z]+\s*=/i;
const SVG_DANGEROUS_SCHEME_RE = /(?:javascript|vbscript)\s*:|data\s*:\s*text\/html/i;
const SVG_EXTERNAL_REF_RE = /(?:xlink:)?href\s*=\s*(?:["']\s*(?:https?:|\/\/)|(?:https?:|\/\/))/i;
const SVG_EXTERNAL_CSS_RE = /@import\b|expression\s*\(|url\(\s*["']?\s*(?:https?:|\/\/)/i;

const HTML_EXTERNAL_SRC_RE = /<\s*script\b[^>]*\bsrc\s*=/i;
const HTML_EXTERNAL_ATTR_RE = /\b(?:href|src|action|formaction|poster)\s*=\s*["']?\s*(?:https?:|\/\/|ftp:)/i;
const HTML_EXTERNAL_CSS_RE = /@import\b|url\(\s*["']?\s*(?:https?:|\/\/)/i;

const SVG_ONLY_START_RE = /^(?:<\?xml[\s\S]*?\?>\s*)?(?:<!--[\s\S]*?-->\s*)*<svg\b/i;
const SVG_END_RE = /<\/svg\s*>\s*$/i;
const HTML_MARKER_RE = /<!doctype\s+html|<html\b|<head\b|<body\b|<canvas\b|<script\b|<style\b|<div\b/i;
const TITLE_TAG_RE = /<title\b[^>]*>([^<]{1,40})<\/title>/i;

const encoder = typeof TextEncoder !== 'undefined' ? new TextEncoder() : null;

export function utf8ByteLength(text: string): number {
  if (!text) return 0;
  return encoder ? encoder.encode(text).length : text.length;
}

export function formatByteSize(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  return `${(bytes / 1024).toFixed(bytes >= 10_240 ? 0 : 1)} KB`;
}

export function defaultSizeForRenderType(renderType: QuickChatRenderType): number {
  if (renderType === 'html') return 120;
  if (renderType === 'svg') return 68;
  if (renderType === 'image') return 64;
  return 40;
}

export function defaultShapeForRenderType(renderType: QuickChatRenderType): QuickChatShape {
  if (renderType === 'svg' || renderType === 'html') return 'free';
  if (renderType === 'image') return 'circle';
  return 'capsule';
}

export function unwrapMarkdownCodeFence(raw: string): {
  code: string;
  fenceLang: string | null;
  unwrapped: boolean;
} {
  const trimmed = raw.trim();
  const match = FENCE_RE.exec(trimmed);
  if (!match) return { code: raw, fenceLang: null, unwrapped: false };
  return {
    code: match[2].trim(),
    fenceLang: match[1] ? match[1].toLowerCase() : null,
    unwrapped: true,
  };
}

export interface DetectedPaste {
  renderType: QuickChatRenderType;
  value: string;
  unwrappedFence: boolean;
  hasScriptInSvg: boolean;
  suggestedName?: string;
}

function extractSuggestedTitle(markup: string): string | undefined {
  const m = TITLE_TAG_RE.exec(markup);
  const text = m?.[1]?.trim();
  return text ? text.slice(0, 32) : undefined;
}

export function detectPastedAvatarContent(raw: string): DetectedPaste | null {
  const trimmed = raw.trim();
  if (!trimmed) return null;

  const { code: unwrappedText, fenceLang, unwrapped } = unwrapMarkdownCodeFence(trimmed);
  const body = unwrapped ? unwrappedText : trimmed;
  if (!body) return null;

  // 单行图片地址或 base64 图片
  if (!body.includes('\n') && isSafeAvatarImageUrl(body)) {
    return {
      renderType: 'image',
      value: body,
      unwrappedFence: unwrapped,
      hasScriptInSvg: false,
    };
  }

  // 纯 <svg>...</svg>
  if (SVG_ONLY_START_RE.test(body) && SVG_END_RE.test(body)) {
    const hasScript = SVG_DANGEROUS_TAG_RE.test(body) || SVG_EVENT_ATTR_RE.test(body);
    return {
      renderType: hasScript ? 'html' : 'svg',
      value: body,
      unwrappedFence: unwrapped,
      hasScriptInSvg: hasScript,
      suggestedName: extractSuggestedTitle(body),
    };
  }

  // HTML / Canvas / CSS 3D / WebGL 代码
  if (fenceLang === 'html' || fenceLang === 'htm' || HTML_MARKER_RE.test(body)) {
    return {
      renderType: 'html',
      value: body,
      unwrappedFence: unwrapped,
      hasScriptInSvg: false,
      suggestedName: extractSuggestedTitle(body),
    };
  }

  if (unwrapped && (fenceLang === 'svg' || fenceLang === 'xml')) {
    const hasScript = SVG_DANGEROUS_TAG_RE.test(body) || SVG_EVENT_ATTR_RE.test(body);
    return {
      renderType: hasScript ? 'html' : 'svg',
      value: body,
      unwrappedFence: true,
      hasScriptInSvg: hasScript,
      suggestedName: extractSuggestedTitle(body),
    };
  }

  return null;
}

export interface CodeValidationResult {
  error: string | null;
  suggestHtmlSandbox?: boolean;
}

export function validateAvatarCode(
  renderType: 'svg' | 'html',
  raw: string,
  language: Language,
): CodeValidationResult {
  const en = language === 'en';
  const code = raw.trim();
  if (!code) {
    return {
      error:
        renderType === 'svg'
          ? en
            ? 'Paste complete <svg>...</svg> code'
            : '请粘贴完整的 <svg>...</svg> 代码'
          : en
            ? 'Paste HTML / CSS / JS code'
            : '请粘贴 HTML / CSS / JS 代码',
    };
  }

  const bytes = utf8ByteLength(code);
  if (bytes > MAX_AVATAR_CODE_BYTES) {
    return {
      error: en
        ? `Code exceeds the ${MAX_AVATAR_CODE_LABEL} limit (${formatByteSize(bytes)})`
        : `代码体积超过 ${MAX_AVATAR_CODE_LABEL} 上限（当前 ${formatByteSize(bytes)}）`,
    };
  }

  if (renderType === 'svg') {
    const lower = code.toLowerCase();
    if (!lower.includes('<svg') || !lower.includes('</svg')) {
      return {
        error: en
          ? 'SVG code must include both <svg> and </svg>'
          : '请提供完整的 <svg>...</svg> 矢量代码',
      };
    }
    if (SVG_DANGEROUS_TAG_RE.test(code) || SVG_EVENT_ATTR_RE.test(code)) {
      return {
        error: en
          ? 'SVG mode disallows <script> or inline event handlers; switch to HTML sandbox to run scripts safely'
          : 'SVG 模式不支持 <script> 或事件属性；若包含交互脚本，可切换为 HTML / 3D 沙箱模式',
        suggestHtmlSandbox: true,
      };
    }
    if (
      SVG_DANGEROUS_SCHEME_RE.test(code) ||
      SVG_EXTERNAL_REF_RE.test(code) ||
      SVG_EXTERNAL_CSS_RE.test(code)
    ) {
      return {
        error: en
          ? 'SVG avatars cannot reference external URLs or unsafe schemes'
          : 'SVG 形象禁止包含外链资源或不安全协议',
      };
    }
    if (typeof DOMParser !== 'undefined' && !sanitizeSvgToNode(code)) {
      return {
        error: en
          ? 'SVG markup could not be parsed; check that tags and attributes are well-formed'
          : 'SVG 语法解析失败，请检查标签闭合与属性格式',
      };
    }
    return { error: null };
  }

  if (
    HTML_EXTERNAL_SRC_RE.test(code) ||
    HTML_EXTERNAL_ATTR_RE.test(code) ||
    HTML_EXTERNAL_CSS_RE.test(code)
  ) {
    return {
      error: en
        ? 'HTML avatars must be self-contained offline code with no external script/CSS/resource URLs'
        : 'HTML 形象必须为离线自包含代码，禁止加载外部脚本或外链资源',
    };
  }
  return { error: null };
}

export function validateAvatarImageUrl(raw: string, language: Language): string | null {
  const en = language === 'en';
  const url = raw.trim();
  if (!url) {
    return en ? 'Enter an image URL or upload an image' : '请输入图片地址或上传本地图片';
  }
  const bytes = utf8ByteLength(url);
  if (bytes > MAX_AVATAR_IMAGE_URL_BYTES) {
    return en
      ? `Image data exceeds 512 KB (${formatByteSize(bytes)})`
      : `图片数据超过 512 KB 上限（当前 ${formatByteSize(bytes)}）`;
  }
  if (!isSafeAvatarImageUrl(url)) {
    return en
      ? 'Only http/https image URLs or base64 data:image URIs are supported'
      : '仅支持 http/https 图片链接或 base64 图片数据';
  }
  return null;
}

export function parsePositiveDim(raw: string): number | null {
  const trimmed = raw.trim();
  if (!trimmed) return null;
  if (!/^\d+$/.test(trimmed)) return null;
  const num = Number.parseInt(trimmed, 10);
  if (!Number.isFinite(num) || num < MIN_AVATAR_PX) return null;
  return num;
}
