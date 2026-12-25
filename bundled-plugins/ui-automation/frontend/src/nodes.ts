/*
 * Execution nodes = where cases run. Options come from the host's execution-nodes/list action
 * (public + own private nodes visible to the current user, gated by node permissions); only the
 * public profile (id / name / online status / OS / arch) leaves the host.
 *
 * A run must explicitly pick an online node. The last chosen node is remembered per user through
 * plugin prefs and reused next time while it is still online.
 */
import type { ExecutionNode } from './types';

export function onlineNodes(items: ExecutionNode[]): ExecutionNode[] {
  return (Array.isArray(items) ? items : []).filter((node) => node && node.status === 'online');
}

export function isNodeOnline(items: ExecutionNode[], nodeId: string): boolean {
  return Boolean(nodeId) && onlineNodes(items).some((node) => node.nodeId === nodeId);
}

/** Default selection: keep the current one while online; else the still-online remembered id; else first online. */
export function restoreNodeSelection(items: ExecutionNode[], selectedId: string, savedId?: string): string {
  if (isNodeOnline(items, selectedId)) return selectedId;
  if (savedId && isNodeOnline(items, savedId)) return savedId;
  return (onlineNodes(items)[0] || {}).nodeId || '';
}

/** Dropdown label: name · online/offline (· OS/arch). */
export function nodeOptionLabel(
  node: ExecutionNode,
  copy: { nodeOnline: string; nodeOffline: string },
): string {
  const status = node.status === 'online' ? copy.nodeOnline : copy.nodeOffline;
  const meta = [String(node.osName || ''), String(node.arch || '')].filter(Boolean).join('/');
  return (node.name || node.nodeId) + ' · ' + status + (meta ? ' · ' + meta : '');
}
