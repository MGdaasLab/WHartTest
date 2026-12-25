/**
 * 用户管理「创建时间」的展示与排序裁决（零依赖叶子模块，供单测直接导入）。
 * 时间一律来自后端 createdAt（ISO 字符串；旧快照恢复的存量用户由后端回填基线时间）。
 */

import type { UserRecord } from './usersApi';

/** 创建时间：ISO → 本地「YYYY-MM-DD HH:mm」，缺失或无法解析时返回空串（列内显示「—」）。 */
export function formatCreatedAt(iso: string): string {
  if (!iso) return '';
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return '';
  const pad = (value: number) => String(value).padStart(2, '0');
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}`;
}

function parseCreatedAt(iso: string): number | null {
  if (!iso) return null;
  const time = new Date(iso).getTime();
  return Number.isNaN(time) ? null : time;
}

/**
 * 成员列表默认排序：按创建时间倒序（最新创建在前）。
 * 纯函数、不改入参；缺失 / 无法解析创建时间的排最后，其余保持原有顺序（稳定排序）。
 */
export function sortUsersByCreatedAtDesc(users: UserRecord[]): UserRecord[] {
  return [...users].sort((a, b) => {
    const timeA = parseCreatedAt(a.createdAt);
    const timeB = parseCreatedAt(b.createdAt);
    if (timeA === null && timeB === null) return 0;
    if (timeA === null) return 1;
    if (timeB === null) return -1;
    return timeB - timeA;
  });
}