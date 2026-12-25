/**
 * 用户头像零依赖工具（WHTEST-738：默认头像改为名字文字）：
 * - 名字文字头像缩写：含中日韩文字的名字取后两位（只有一位则取一位），纯英文名取首字母；
 * - 基于 FNV-1a 哈希的确定性身份色调映射（同一用户底色稳定，不依赖外网请求）。
 */

export type AvatarTone = 'blue' | 'indigo' | 'purple' | 'teal' | 'emerald' | 'rose';

export interface AvatarMonogram {
  text: string;
  isWide: boolean;
}

export interface AvatarSeedInput {
  avatarSeed?: string | null;
  userId?: string | null;
  email?: string | null;
  displayName?: string | null;
}

export const AVATAR_TONES: readonly AvatarTone[] = [
  'blue',
  'indigo',
  'purple',
  'teal',
  'emerald',
  'rose',
];

const CJK_SCRIPT_RE = /[\p{Script=Han}\p{Script=Hiragana}\p{Script=Katakana}\p{Script=Hangul}]/u;
const ASCII_TOKEN_RE = /^[A-Za-z0-9]+$/;

function resolveSourceLabel(displayName: string, email?: string): string {
  const cleanName = displayName.trim();
  if (cleanName) return cleanName;
  const cleanEmail = (email ?? '').trim();
  if (!cleanEmail) return '';
  const atIdx = cleanEmail.indexOf('@');
  return atIdx > 0 ? cleanEmail.slice(0, atIdx).trim() : cleanEmail;
}

/**
 * 提取用户头像内的展示字符与紧凑排印标记。
 * 规则：名字含 CJK 字符时取最后两个 CJK 字符（不足两个取全部），保证「段香纯 → 香纯」；
 * 纯 ASCII 至少两个词组时取首尾词首字母；其余回落首码点大写。
 */
export function formatAvatarMonogram(displayName: string, email?: string): AvatarMonogram {
  const source = resolveSourceLabel(displayName, email);
  const chars = Array.from(source);
  const firstChar = chars[0];
  if (!firstChar) {
    return { text: 'U', isWide: false };
  }
  if (CJK_SCRIPT_RE.test(source)) {
    const tail = chars.filter((ch) => CJK_SCRIPT_RE.test(ch)).slice(-2);
    return { text: tail.join(''), isWide: tail.length > 1 };
  }
  const tokens = source.split(/[\s._-]+/).filter(Boolean);
  if (tokens.length >= 2) {
    const firstToken = tokens[0];
    const lastToken = tokens[tokens.length - 1];
    if (ASCII_TOKEN_RE.test(firstToken) && ASCII_TOKEN_RE.test(lastToken)) {
      return {
        text: `${firstToken[0].toUpperCase()}${lastToken[0].toUpperCase()}`,
        isWide: true,
      };
    }
  }
  return { text: firstChar.toUpperCase(), isWide: false };
}

/** 根据稳定用户标识（userId / email / displayName）映射确定的头像色调。 */
export function resolveAvatarTone(seed: string): AvatarTone {
  const normalized = seed.trim().toLowerCase();
  if (!normalized) return 'blue';
  let hash = 0x811c9dc5;
  for (let i = 0; i < normalized.length; i += 1) {
    hash ^= normalized.charCodeAt(i);
    hash = Math.imul(hash, 0x01000193);
  }
  return AVATAR_TONES[(hash >>> 0) % AVATAR_TONES.length];
}

/** 解析用于确定头像色调的稳定种子（优先级：avatarSeed → userId → email → displayName）。 */
export function resolveAvatarSeed(input: AvatarSeedInput): string {
  const candidates = [input.avatarSeed, input.userId, input.email, input.displayName];
  for (const raw of candidates) {
    const cleaned = (raw ?? '').trim();
    if (cleaned) return cleaned;
  }
  return 'user';
}
