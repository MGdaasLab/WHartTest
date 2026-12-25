import { useCallback, useRef, useState } from 'react';
import type { NodesState } from '../app/contracts';
import type { HostContextValue } from './useHost';
import { projectRead } from '../api';
import {
  isNodeOnline,
  nodeOptionLabel,
  onlineNodes,
  restoreNodeSelection,
} from '../nodes';
import * as prefs from '../prefs';
import type { ExecutionNode } from '../types';

export function useExecutionNodes(host: HostContextValue): NodesState {
  const [items, setItems] = useState<ExecutionNode[]>([]);
  const [loaded, setLoaded] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const [selectedId, setSelectedId] = useState('');
  const seq = useRef(0);
  const itemsRef = useRef<ExecutionNode[]>([]);
  const selectedIdRef = useRef('');

  const reload = useCallback(async () => {
    const my = ++seq.current;
    let nextItems: ExecutionNode[] = [];
    let nextError: unknown = null;
    try {
      const res = await projectRead<{ items?: unknown }>('execution-nodes/list', { listExecutionNodes: '1' });
      nextItems = Array.isArray(res && res.items) ? (res.items as ExecutionNode[]) : [];
    } catch (err) {
      // No node view permission / host unsupported: behave like no available nodes, keeping the reason.
      nextError = err;
    }
    if (my !== seq.current) return;
    const filtered = nextItems.filter((node) => Boolean(node && node.nodeId));
    itemsRef.current = filtered;
    setItems(filtered);
    setError(nextError);
    setLoaded(true);
    await prefs.ready();
    if (my !== seq.current) return;
    const savedRaw = prefs.get('nodeId');
    const saved = typeof savedRaw === 'string' ? savedRaw : '';
    const nextSelected = restoreNodeSelection(filtered, selectedIdRef.current, saved);
    selectedIdRef.current = nextSelected;
    setSelectedId(nextSelected);
  }, []);

  const remember = useCallback((nodeId: string) => {
    const next = String(nodeId || '');
    selectedIdRef.current = next;
    setSelectedId(next);
    prefs.set('nodeId', next);
  }, []);

  const online = useCallback(() => onlineNodes(items), [items]);
  const isOnline = useCallback((nodeId: string) => isNodeOnline(items, nodeId), [items]);
  const optionLabel = useCallback((node: ExecutionNode) => nodeOptionLabel(node, host.t), [host.t]);

  return {
    items,
    loaded,
    error,
    online,
    isOnline,
    selectedId,
    remember,
    reload,
    optionLabel,
  };
}
