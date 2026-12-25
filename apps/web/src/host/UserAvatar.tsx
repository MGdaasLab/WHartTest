/**
 * 统一用户头像组件：
 * - 优先展示用户在「用户管理」中上传的自定义头像（avatarUrl）；
 * - 未上传或图片加载失败时，展示名字文字头像（WHTEST-738）：中文名取后两位、英文名取首字母，
 *   底色按稳定种子确定性映射身份色调（纯本地渲染，零外网请求，文本经 React 转义输出）；
 * - 传入 role 时仅切换为「实心填充 + 白字 + 名字首字」的展示形态（白字走 --on-accent，D26），
 *   颜色仍按用户稳定种子取色（WHTEST-1169 / D28）：同一用户全站同色，不再随角色名或页面口径变化；
 *   实心底色走不随主题变浅的 --avatar-solid-* 色池（WHTEST-1184 / D29），深色主题白字对比 ≥3:1。
 */
import { useEffect, useState, type CSSProperties } from 'react';
import {
  formatAvatarMonogram,
  resolveAvatarSeed,
  resolveAvatarTone,
  type AvatarTone,
} from './userAvatarUtils';
import './UserAvatar.css';

export type UserAvatarSize = 'xs' | 'sm' | 'md' | 'lg' | 'xl';

export interface UserAvatarProps {
  avatarUrl?: string | null;
  avatarSeed?: string | null;
  userId?: string | null;
  displayName?: string | null;
  email?: string | null;
  /** 用户角色（显示名或系统键均可）：传入后切换实心填充 + 白字 + 首字形态；颜色仍按用户种子取色（WHTEST-1169） */
  role?: string | null;
  size?: UserAvatarSize;
  className?: string;
  alt?: string;
}

/** 身份色调 → theme.css 语义 token（浅/深主题各自取值，禁硬编码色值）。 */
const TONE_VARS: Record<AvatarTone, string> = {
  blue: 'var(--accent)',
  indigo: 'var(--indigo)',
  purple: 'var(--purple)',
  teal: 'var(--cyan)',
  emerald: 'var(--success)',
  rose: 'var(--rose)',
};

/** 实心头像专用色池（WHTEST-1184 / D29）：--avatar-solid-* 不随深色主题变浅，保证白字对比 ≥3:1。 */
const SOLID_TONE_VARS: Record<AvatarTone, string> = {
  blue: 'var(--avatar-solid-blue)',
  indigo: 'var(--avatar-solid-indigo)',
  purple: 'var(--avatar-solid-purple)',
  teal: 'var(--avatar-solid-teal)',
  emerald: 'var(--avatar-solid-emerald)',
  rose: 'var(--avatar-solid-rose)',
};

/** 角色头像首字：名字第一个码点（CJK 安全），空名字回落 email 首字符，再回落 U。 */
function roleInitial(displayName: string | null | undefined, email: string | null | undefined): string {
  const nameChars = Array.from((displayName ?? '').trim());
  if (nameChars.length > 0) return nameChars[0];
  const emailChars = Array.from((email ?? '').trim());
  return emailChars[0] ?? 'U';
}

export function UserAvatar({
  avatarUrl,
  avatarSeed,
  userId,
  displayName,
  email,
  role,
  size = 'md',
  className,
  alt = '',
}: UserAvatarProps) {
  const cleanUrl = (avatarUrl ?? '').trim();
  const [failedUrl, setFailedUrl] = useState<string | null>(null);

  useEffect(() => {
    if (!cleanUrl) {
      setFailedUrl(null);
    }
  }, [cleanUrl]);

  const showUploaded = Boolean(cleanUrl && failedUrl !== cleanUrl);
  const seed = resolveAvatarSeed({ avatarSeed, userId, email, displayName });
  const monogram = formatAvatarMonogram(displayName ?? '', email ?? undefined);
  const tone = resolveAvatarTone(seed);
  const toneStyle = {
    '--uav-tone': TONE_VARS[tone],
    '--uav-solid-tone': SOLID_TONE_VARS[tone],
  } as CSSProperties;
  const classes = className ? `uav uav--${size} ${className}` : `uav uav--${size}`;

  const effectiveRole = (role ?? '').trim();
  const roleMode = effectiveRole.length > 0;
  // WHTEST-1169 / D28：颜色一律取用户稳定种子的身份色调，role 只保留实心 + 白字 + 首字的形态差异。
  const avatarStyle = toneStyle;
  const avatarText = roleMode ? roleInitial(displayName, email) : monogram.text;
  const avatarTextWide = roleMode ? false : monogram.isWide;

  return (
    <span
      className={classes}
      data-avatar-kind={showUploaded ? 'uploaded' : 'monogram'}
      data-avatar-solid={roleMode && !showUploaded ? 'true' : undefined}
      style={showUploaded ? undefined : avatarStyle}
      aria-hidden={alt ? undefined : true}
    >
      {showUploaded ? (
        <img
          className="uav-img"
          src={cleanUrl}
          alt={alt}
          decoding="async"
          draggable={false}
          onError={() => {
            setFailedUrl(cleanUrl);
          }}
        />
      ) : (
        <span className={avatarTextWide ? 'uav-text uav-text--wide' : 'uav-text'}>
          {avatarText}
        </span>
      )}
    </span>
  );
}
