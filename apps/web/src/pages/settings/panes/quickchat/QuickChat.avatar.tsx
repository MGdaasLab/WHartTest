/**
 * 快捷对话形象的可视化元件：支持预设形状、2D SVG 矢量动画、沙箱 HTML/3D 与图片形象；
 * 颜色来自接口数据（写成 --qc-tone），缺省回落到 theme.css 的 --accent。
 */
import React, { useEffect, useMemo, useRef } from 'react';
import { useTheme, type Language } from '../../../../host';
import { localizedAvatarName, type QuickChatAvatar, type QuickChatShape } from './QuickChat.api';
import { buildAvatarSandboxHtml, isSafeAvatarImageUrl, sanitizeSvgToNode } from './QuickChat.sandbox';
import { QuickChatGlyph } from './QuickChat.icons';
import './QuickChat.avatar.css';
import { Button, Radio } from 'antd';
import { AppCheckMark } from '../../../../components';


const SHAPE_CLASS: Record<QuickChatShape, string> = {
  capsule: 'pill',
  cube: 'tile',
  circle: 'orb',
  bubble: 'bubble',
  badge: 'badge',
  free: 'free',
};

const SHAPE_LABELS: Record<Language, Record<QuickChatShape, string>> = {
  zh: {
    capsule: '胶囊',
    cube: '方块',
    circle: '圆形',
    bubble: '气泡',
    badge: '徽章',
    free: '无框',
  },
  en: {
    capsule: 'Capsule',
    cube: 'Square',
    circle: 'Circle',
    bubble: 'Bubble',
    badge: 'Badge',
    free: 'Frameless',
  },
};

const AVATAR_COPY: Record<
  Language,
  {
    fallbackShape: string;
    builtinSub: (shape: string) => string;
    customSub: (shape: string) => string;
    svgSub: string;
    htmlSub: string;
    imageSub: string;
    editLabel: (name: string) => string;
    deleteLabel: (name: string) => string;
  }
> = {
  zh: {
    fallbackShape: '入口',
    builtinSub: (shape) => `${shape} · 内置形象`,
    customSub: (shape) => `自定义 · ${shape}`,
    svgSub: 'SVG 矢量动画',
    htmlSub: 'HTML / 3D 代码',
    imageSub: '图片形象',
    editLabel: (name) => `编辑形象「${name}」`,
    deleteLabel: (name) => `删除形象「${name}」`,
  },
  en: {
    fallbackShape: 'Entry',
    builtinSub: (shape) => `Built-in · ${shape}`,
    customSub: (shape) => `Custom · ${shape}`,
    svgSub: 'SVG Vector',
    htmlSub: 'HTML / 3D Code',
    imageSub: 'Image',
    editLabel: (name) => `Edit "${name}"`,
    deleteLabel: (name) => `Delete "${name}"`,
  },
};

function isRichAvatar(avatar: QuickChatAvatar): boolean {
  return avatar.renderType === 'svg' || avatar.renderType === 'html' || avatar.renderType === 'image';
}

/** 顶栏入口使用内置形象的精简头像代码（没有时沿用主形象）。 */
export function topbarAvatarOf(avatar: QuickChatAvatar): QuickChatAvatar {
  if (!avatar.topbarCode) return avatar;
  return {
    ...avatar,
    renderType: 'html',
    shape: 'free',
    code: avatar.topbarCode,
    width: undefined,
    height: undefined,
  };
}

const MIN_ENTRY_PX = 24;

function clampEntryPx(raw: number | undefined, fallback: number): number {
  const val = typeof raw === 'number' && Number.isFinite(raw) ? raw : fallback;
  return Math.max(MIN_ENTRY_PX, Math.round(val));
}

/** 把接口下发的形象色（及可选悬浮尺寸/宽高）写成 CSS 变量。 */
export function avatarToneStyle(
  avatar: QuickChatAvatar,
  size: 'sm' | 'md' | 'lg' = 'sm',
): React.CSSProperties {
  const style: Record<string, string> = {
    '--qc-tone': avatar.color || 'var(--accent)',
  };
  if (isRichAvatar(avatar) && size !== 'sm') {
    const fallback = avatar.renderType === 'html' ? 72 : 68;
    const baseSize = clampEntryPx(avatar.size, fallback);
    const width = clampEntryPx(avatar.width, baseSize);
    const height = clampEntryPx(avatar.height, baseSize);
    style['--qc-entry-size'] = `${baseSize}px`;
    style['--qc-entry-width'] = `${width}px`;
    style['--qc-entry-height'] = `${height}px`;
  }
  return style as unknown as React.CSSProperties;
}

function SvgAvatarSurface({ code, fallbackIcon }: { code: string; fallbackIcon: string }) {
  const hostRef = useRef<HTMLSpanElement | null>(null);
  const sanitized = useMemo(() => sanitizeSvgToNode(code), [code]);

  useEffect(() => {
    const host = hostRef.current;
    if (!host) return;
    if (!sanitized) {
      host.replaceChildren();
      return;
    }
    host.replaceChildren(document.importNode(sanitized, true));
  }, [sanitized]);

  if (!sanitized) {
    return <QuickChatGlyph name={fallbackIcon} className="ic qc-art-icon" />;
  }
  return <span ref={hostRef} className="qc-media-root" aria-hidden="true" />;
}

function HtmlAvatarSurface({ code, fallbackIcon }: { code: string; fallbackIcon: string }) {
  const srcDoc = useMemo(() => buildAvatarSandboxHtml(code), [code]);
  if (!srcDoc) {
    return <QuickChatGlyph name={fallbackIcon} className="ic qc-art-icon" />;
  }
  return (
    <iframe
      className="qc-media-frame"
      sandbox="allow-scripts"
      srcDoc={srcDoc}
      title=""
      aria-hidden="true"
      tabIndex={-1}
      referrerPolicy="no-referrer"
    />
  );
}

function QuickChatMediaView({ avatar }: { avatar: QuickChatAvatar }) {
  if (avatar.renderType === 'svg' && avatar.code) {
    return <SvgAvatarSurface code={avatar.code} fallbackIcon={avatar.icon} />;
  }
  if (avatar.renderType === 'html' && avatar.code) {
    return <HtmlAvatarSurface code={avatar.code} fallbackIcon={avatar.icon} />;
  }
  if (avatar.renderType === 'image' && avatar.imageUrl && isSafeAvatarImageUrl(avatar.imageUrl)) {
    return (
      <img
        className="qc-media-img"
        src={avatar.imageUrl}
        alt=""
        draggable={false}
        referrerPolicy="no-referrer"
      />
    );
  }
  return <QuickChatGlyph name={avatar.icon} className="ic qc-art-icon" />;
}

export function QuickChatAvatarArt({
  avatar,
  size = 'sm',
}: {
  avatar: QuickChatAvatar;
  size?: 'sm' | 'md' | 'lg';
}) {
  const rich = isRichAvatar(avatar);
  const resolvedShape = rich ? avatar.shape || 'free' : avatar.shape;
  const shape = SHAPE_CLASS[resolvedShape] ?? (rich ? 'free' : 'orb');
  return (
    <span
      className={`qc-art qc-art--${shape} qc-art--${size}${rich ? ' qc-art--rich' : ''}`}
      style={avatarToneStyle(avatar, size)}
      aria-hidden="true"
    >
      {rich ? <QuickChatMediaView avatar={avatar} /> : <QuickChatGlyph name={avatar.icon} className="ic qc-art-icon" />}
    </span>
  );
}

/** 入口图标：富媒体形象直接渲染 2D/3D 内容，预设形象只渲染圆形图标（不显示文字）。 */
export function QuickChatEntryChip({
  avatar,
  size = 'sm',
}: {
  avatar: QuickChatAvatar;
  size?: 'sm' | 'md' | 'lg';
}) {
  const rich = isRichAvatar(avatar);
  const resolvedShape = rich ? avatar.shape || 'free' : avatar.shape;
  const shape = SHAPE_CLASS[resolvedShape] ?? (rich ? 'free' : 'orb');

  return (
    <span
      className={`qc-art qc-art--${shape} qc-art--${size} qc-art--entry${rich ? ' qc-art--rich' : ''}`}
      style={avatarToneStyle(avatar, size)}
    >
      {rich ? <QuickChatMediaView avatar={avatar} /> : <QuickChatGlyph name={avatar.icon} className="ic qc-art-icon" />}
    </span>
  );
}

export function QuickChatAvatarOption({
  avatar,
  active,
  disabled,
  onEdit,
  onDelete,
}: {
  avatar: QuickChatAvatar;
  active: boolean;
  disabled?: boolean;
  onEdit?: () => void;
  onDelete?: () => void;
}) {
  const { language } = useTheme();
  const copy = AVATAR_COPY[language] ?? AVATAR_COPY.zh;
  const shapeLabels = SHAPE_LABELS[language] ?? SHAPE_LABELS.zh;
  const shape = shapeLabels[avatar.shape] ?? copy.fallbackShape;
  const sub = avatar.builtin
    ? copy.builtinSub(shape)
    : avatar.renderType === 'svg'
      ? copy.svgSub
      : avatar.renderType === 'html'
        ? copy.htmlSub
        : avatar.renderType === 'image'
          ? copy.imageSub
          : copy.customSub(shape);
  const hasActions = !avatar.builtin && Boolean(onEdit || onDelete);
  const displayName = localizedAvatarName(avatar, language);

  return (
    <div className={active ? 'qc-avatar-card is-active' : 'qc-avatar-card'}>
      <Radio
        value={avatar.id}
        disabled={disabled}
        className={`qc-avatar-option${active ? ' is-active' : ''}${hasActions ? ' qc-avatar-option--custom' : ''}`}
        title={avatar.builtin ? displayName : avatar.description || avatar.name}
      >
        <QuickChatAvatarArt avatar={avatar} />
        <span className="qc-avatar-copy">
          <strong className="ellipsis-title ellipsis-title--xs">{displayName}</strong>
          <small>{sub}</small>
        </span>
        <AppCheckMark size={16} className="qc-avatar-check" />
      </Radio>
      {hasActions ? (
        <span className="qc-avatar-actions">
          {onEdit ? (
            <Button
              htmlType="button"
              className="qc-avatar-action qc-avatar-edit"
              disabled={disabled}
              aria-label={copy.editLabel(avatar.name)}
              title={copy.editLabel(avatar.name)}
              onClick={(event) => {
                event.stopPropagation();
                onEdit();
              }}
            >
              <QuickChatGlyph name="edit" className="ic" />
            </Button>
          ) : null}
          {onDelete ? (
            <Button
              htmlType="button"
              className="qc-avatar-action qc-avatar-delete"
              disabled={disabled}
              aria-label={copy.deleteLabel(avatar.name)}
              title={copy.deleteLabel(avatar.name)}
              onClick={(event) => {
                event.stopPropagation();
                onDelete();
              }}
            >
              ×
            </Button>
          ) : null}
        </span>
      ) : null}
    </div>
  );
}
