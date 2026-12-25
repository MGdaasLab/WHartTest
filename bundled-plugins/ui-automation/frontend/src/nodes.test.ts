import { describe, expect, it } from 'vitest';
import {
  isNodeOnline,
  nodeOptionLabel,
  onlineNodes,
  restoreNodeSelection,
} from './nodes';
import type { ExecutionNode } from './types';

const NODES: ExecutionNode[] = [
  { nodeId: 'n1', name: '节点一', status: 'online', osName: 'linux', arch: 'amd64' },
  { nodeId: 'n2', name: '节点二', status: 'offline', osName: 'windows', arch: 'amd64' },
];

describe('execution nodes pure logic', () => {
  it('filters online nodes and answers online checks', () => {
    expect(onlineNodes(NODES).map((n) => n.nodeId)).toEqual(['n1']);
    expect(isNodeOnline(NODES, 'n1')).toBe(true);
    expect(isNodeOnline(NODES, 'n2')).toBe(false);
    expect(isNodeOnline(NODES, '')).toBe(false);
  });

  it('restores the remembered selection only while it is still online', () => {
    expect(restoreNodeSelection(NODES, 'n1', 'n2')).toBe('n1');
    expect(restoreNodeSelection(NODES, '', 'n1')).toBe('n1');
    expect(restoreNodeSelection(NODES, 'n2', 'n1')).toBe('n1');
    expect(restoreNodeSelection(NODES, 'n2', 'n2')).toBe('n1');
    expect(restoreNodeSelection([], '', '')).toBe('');
  });

  it('labels nodes with status and platform metadata', () => {
    const copy = { nodeOnline: '在线', nodeOffline: '离线' };
    expect(nodeOptionLabel(NODES[0], copy)).toBe('节点一 · 在线 · linux/amd64');
    expect(nodeOptionLabel(NODES[1], copy)).toBe('节点二 · 离线 · windows/amd64');
    expect(nodeOptionLabel({ nodeId: 'n3' }, copy)).toBe('n3 · 离线');
  });
});
