import { useEffect, useState } from 'react';

/** React 工作台挂载在 <APP_BASE> 下（FastAPI 托管 apps/web/dist）。 */
export const APP_BASE = '/app';

/** 路径是否已带 /app 前缀（按路径段判断，避免 /approvals 被误判成已带前缀）。 */
export function hasBase(path: string): boolean {
  return path === APP_BASE || path.startsWith(`${APP_BASE}/`);
}

/**
 * 把任意 URL / 路径 / hash 深链归一化为「带 base 的路径 + 查询串」（路径去尾斜杠，查询串原样保留）。
 * - `/settings/users?tab=invite` → `/app/settings/users?tab=invite`
 * - `#/plugin-market?view=installed`（旧 hash 深链）→ `/app/plugin-market?view=installed`
 * - 普通锚点（`/app/settings/users#members`）不进入路径，直接丢弃。
 */
export function normalizePath(raw: string): string {
  const input = (raw || '/').trim();
  const hashAt = input.indexOf('#');
  const head = hashAt >= 0 ? input.slice(0, hashAt) : input;
  const hashTail = hashAt >= 0 ? input.slice(hashAt + 1) : '';
  // 纯 hash 深链以 hash 段作为路径；普通锚点忽略。
  const target = hashTail.startsWith('/') ? hashTail : head;
  const queryAt = target.indexOf('?');
  const rawPath = (queryAt >= 0 ? target.slice(0, queryAt) : target) || '/';
  const search = queryAt >= 0 ? target.slice(queryAt) : '';
  const withBase = hasBase(rawPath) ? rawPath : `${APP_BASE}${rawPath.startsWith('/') ? rawPath : `/${rawPath}`}`;
  const path = withBase.replace(/\/+$/, '') || APP_BASE;
  return `${path}${search === '?' ? '' : search}`;
}

/**
 * 路由路径归一化：去掉 /app 基址、query/hash、尾斜杠；空路径视为根（routes.ts 的 toRoutePath 从这里转出）。
 * 定义在本模块（零依赖）：项目层门控（host/ProjectLayer.tsx）只需要它，不必 import 整张路由表——
 * 路由表登记着页面组件，页面组件的导入链又会绕回门控。
 */
export function toRoutePath(raw: string): string {
  const clean = (raw.split('?')[0].split('#')[0] || '/').replace(/\/+$/, '') || '/';
  const bare =
    clean === APP_BASE || clean.startsWith(APP_BASE + '/')
      ? clean.slice(APP_BASE.length) || '/'
      : clean;
  return bare.startsWith('/') ? bare : '/' + bare;
}

/**
 * 站内路径里的查询参数（配合 useLocationPath 使用）；没有该参数返回空串。
 * 路径既可以是 normalizePath 产出的 `/app/x?a=1`，也可以是未归一化的 `/x?a=1`。
 */
export function readQueryParam(path: string, name: string): string {
  const queryAt = path.indexOf('?');
  if (queryAt < 0) return '';
  return new URLSearchParams(path.slice(queryAt + 1)).get(name) ?? '';
}

/** 当前地址（history 主路径 + 查询串；兼容 #/plugin-market?view=installed 这类旧 hash 深链）。 */
export function currentPath(): string {
  if (typeof window === 'undefined') return APP_BASE;
  const { hash, pathname, search } = window.location;
  if (hash.startsWith('#/')) return normalizePath(hash.slice(1));
  return normalizePath(`${pathname}${search}`);
}

const listeners = new Set<() => void>();

type LeaveGuard = (next: string, current: string) => boolean;
const leaveGuards = new Set<LeaveGuard>();

/** 注册站内跳转拦截（如未保存表单）；守卫返回 false 时取消本次跳转。 */
export function registerLeaveGuard(guard: LeaveGuard): () => void {
  leaveGuards.add(guard);
  return () => {
    leaveGuards.delete(guard);
  };
}

function canLeave(next: string, current: string): boolean {
  for (const guard of leaveGuards) {
    if (!guard(next, current)) return false;
  }
  return true;
}

let lastLocationPath = typeof window === 'undefined' ? APP_BASE : currentPath();

if (typeof window !== 'undefined') {
  // 浏览器前进/后退已改地址栏：被拦截时还原地址并阻止订阅者看到新路径。
  window.addEventListener('popstate', (event) => {
    const next = currentPath();
    if (next === lastLocationPath) return;
    if (!canLeave(next, lastLocationPath)) {
      window.history.pushState(null, '', lastLocationPath);
      event.stopImmediatePropagation();
      return;
    }
    lastLocationPath = next;
  });
}

/**
 * 客户端跳转：pushState / replaceState + 通知订阅者（前进后退走 popstate）。
 * `to` 可带查询串（`/settings/users?tab=invite`），查询串会原样写进地址栏并原样读回。
 */
export function navigate(to: string, replace = false): void {
  if (typeof window === 'undefined') return;
  const next = normalizePath(to);
  const current = currentPath();
  if (next === current) return;
  if (!canLeave(next, current)) return;
  if (replace) window.history.replaceState(null, '', next);
  else window.history.pushState(null, '', next);
  lastLocationPath = next;
  listeners.forEach((fn) => fn());
}

export function useLocationPath(): string {
  const [path, setPath] = useState(currentPath);
  useEffect(() => {
    const sync = () => setPath(currentPath());
    listeners.add(sync);
    window.addEventListener('popstate', sync);
    window.addEventListener('hashchange', sync);
    return () => {
      listeners.delete(sync);
      window.removeEventListener('popstate', sync);
      window.removeEventListener('hashchange', sync);
    };
  }, []);
  return path;
}
