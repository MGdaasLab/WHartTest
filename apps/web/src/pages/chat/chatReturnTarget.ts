/**
 * 完整对话页（/app/chat）返回目标记录（零依赖叶子模块）：
 *
 * - 记录进入完整对话页前的最后一个站内非对话、非登录路径（含查询串与项目层路径）；
 * - 同步写入 sessionStorage，刷新完整对话页后仍能返回进入前页面；
 * - 账号切换或登出时由宿主调用 clearChatReturnPath 清空，避免跨账号误跳。
 */

const APP_BASE = '/app';
const STORAGE_KEY = 'wharttest.chat.returnTo';
const FALLBACK_PATH = '/projects';

let lastReturnPath: string | null = null;

function hasBase(path: string): boolean {
  return path === APP_BASE || path.startsWith(`${APP_BASE}/`);
}

function normalizeAppPath(raw: string): string {
  const input = (raw || '/').trim();
  const hashAt = input.indexOf('#');
  const head = hashAt >= 0 ? input.slice(0, hashAt) : input;
  const hashTail = hashAt >= 0 ? input.slice(hashAt + 1) : '';
  const target = hashTail.startsWith('/') ? hashTail : head;
  const queryAt = target.indexOf('?');
  const rawPath = (queryAt >= 0 ? target.slice(0, queryAt) : target) || '/';
  const search = queryAt >= 0 ? target.slice(queryAt) : '';
  const withBase = hasBase(rawPath) ? rawPath : `${APP_BASE}${rawPath.startsWith('/') ? rawPath : `/${rawPath}`}`;
  const path = withBase.replace(/\/+$/, '') || APP_BASE;
  return `${path}${search === '?' ? '' : search}`;
}

function bareRoutePath(raw: string): string {
  const clean = (raw.split('?')[0].split('#')[0] || '/').replace(/\/+$/, '') || '/';
  const bare =
    clean === APP_BASE || clean.startsWith(`${APP_BASE}/`)
      ? clean.slice(APP_BASE.length) || '/'
      : clean;
  return bare.startsWith('/') ? bare : `/${bare}`;
}

/** 判断给定路径是否指向完整对话页（含旧别名 /langgraph-chat）。 */
export function isChatRoutePath(raw: string): boolean {
  const bare = bareRoutePath(raw);
  return bare === '/chat' || bare === '/langgraph-chat' || bare.startsWith('/langgraph-chat/');
}

/** 仅允许站内非登录、非对话路径作为返回目标，拒绝协议相对或外站地址。 */
export function isReturnableAppPath(raw: string): boolean {
  const trimmed = (raw || '').trim();
  if (!trimmed) return false;
  if (/^[a-z][a-z0-9+.-]*:/i.test(trimmed) || trimmed.startsWith('//')) return false;
  const bare = bareRoutePath(trimmed);
  if (bare === '/login' || isChatRoutePath(bare)) return false;
  const normalized = normalizeAppPath(trimmed);
  return normalized === APP_BASE || normalized.startsWith(`${APP_BASE}/`);
}

function readStoredPath(): string | null {
  if (typeof window === 'undefined') return null;
  try {
    const stored = window.sessionStorage.getItem(STORAGE_KEY);
    return stored && isReturnableAppPath(stored) ? normalizeAppPath(stored) : null;
  } catch {
    return null;
  }
}

function writeStoredPath(value: string | null): void {
  if (typeof window === 'undefined') return;
  try {
    if (value) window.sessionStorage.setItem(STORAGE_KEY, value);
    else window.sessionStorage.removeItem(STORAGE_KEY);
  } catch {
    /* 无痕或受限存储环境下仅保留内存记录 */
  }
}

/** 在路由停留在非对话页面时记录返回目标；传入对话页或登录页时忽略并保留既有目标。 */
export function rememberChatReturnPath(raw: string): boolean {
  if (!isReturnableAppPath(raw)) return false;
  const normalized = normalizeAppPath(raw);
  lastReturnPath = normalized;
  writeStoredPath(normalized);
  return true;
}

/** 读取进入完整对话前的返回地址；若无记录（例如新标签页直链进入）则回落到默认工作台页。 */
export function getChatReturnPath(fallback = FALLBACK_PATH): string {
  if (lastReturnPath && isReturnableAppPath(lastReturnPath)) {
    return lastReturnPath;
  }
  const stored = readStoredPath();
  if (stored) {
    lastReturnPath = stored;
    return stored;
  }
  return normalizeAppPath(fallback);
}

/** 清空返回目标（登出 / 切换账号时由宿主触发）。 */
export function clearChatReturnPath(): void {
  lastReturnPath = null;
  writeStoredPath(null);
}
