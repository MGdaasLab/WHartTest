/**
 * Project environment options, shared by the header selector, the debug console and the run
 * dialog. Environments are owned by the project config: the plugin only reads the minimal
 * options (id / name / baseUrl / isDefault) through the host bridge; variables, headers,
 * functions and database credentials are resolved host-side per environmentId and injected
 * into the worker — the page never sees them and cannot manage them.
 *
 * Ported from the vanilla `ui/core.js` environment section.
 */
import React, { createContext, useCallback, useContext, useEffect, useMemo, useState } from 'react';
import { getBridge, read } from '../api';
import { ENV_NONE } from '../constants';
import type { EnvOption, NodeOption } from '../types';

interface EnvsContextValue {
  envs: EnvOption[];
  loaded: boolean;
  error: unknown;
  /** Currently selected env: the header choice, else the project default, else the first one. */
  selectedEnv: EnvOption | null;
  /** Value the header select shows: the selected env id, or ENV_NONE when explicitly none. */
  envChoice: string;
  selectEnv: (id: string) => void;
  /** Visible execution nodes (empty when none exist or caller lacks node view permission). */
  nodes: NodeOption[];
  /** Selected execution node id for HTTP sending; empty string means platform server (default). */
  selectedNodeId: string;
  selectNode: (nodeId: string) => void;
  reload: () => void;
  /** Forget everything (project switch). */
  reset: () => void;
}

const Context = createContext<EnvsContextValue>(null!);

export function EnvsProvider({ children }: { children: React.ReactNode }) {
  const [envs, setEnvs] = useState<EnvOption[]>([]);
  const [loaded, setLoaded] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const [selectedId, setSelectedId] = useState('');
  const [nodes, setNodes] = useState<NodeOption[]>([]);
  const [selectedNodeId, setSelectedNodeId] = useState('');
  const [reloadSeq, setReloadSeq] = useState(0);

  useEffect(() => {
    let stale = false;
    setLoaded(false);
    setError(null);
    getBridge()
      .rpc<{ items?: unknown }>('host.project.environments', {}, 15000)
      .then((res) => {
        if (stale) return;
        const items = Array.isArray(res && res.items)
          ? (res.items as unknown[]).filter((e): e is EnvOption => Boolean(e && typeof e === 'object' && (e as EnvOption).id))
          : [];
        setEnvs(items);
        setLoaded(true);
        setError(null);
        setSelectedId((current) => (current && current !== ENV_NONE && !items.some((e) => e.id === current) ? '' : current));
      })
      .catch((err: unknown) => {
        if (stale) return;
        // Keep the previous list; the page surfaces the error itself.
        setError(err);
        setLoaded(true);
      });
    read('nodes/list', { listExecutionNodes: true })
      .then((res) => {
        if (stale) return;
        const raw = (res as { items?: unknown } | null)?.items;
        const items = Array.isArray(raw)
          ? (raw as unknown[]).filter((n): n is NodeOption => Boolean(n && typeof n === 'object' && (n as NodeOption).nodeId))
          : [];
        setNodes(items);
        setSelectedNodeId((current) =>
          current && !items.some((n) => n.nodeId === current && n.status === 'online') ? '' : current,
        );
      })
      .catch(() => {
        if (stale) return;
        setNodes([]);
        setSelectedNodeId('');
      });
    return () => {
      stale = true;
    };
  }, [reloadSeq]);

  const envById = useCallback((id: string) => envs.find((e) => e && e.id === id) || null, [envs]);

  const selectedEnv = useMemo(() => {
    if (selectedId === ENV_NONE) return null;
    return envById(selectedId) || envs.find((e) => e && e.isDefault) || envs[0] || null;
  }, [envById, envs, selectedId]);

  const envChoice = selectedEnv ? selectedEnv.id : ENV_NONE;

  const selectEnv = useCallback(
    (id: string) => {
      if (id === ENV_NONE) {
        setSelectedId(ENV_NONE);
        return;
      }
      const next = envById(id);
      setSelectedId(next ? next.id : '');
    },
    [envById],
  );

  const selectNode = useCallback(
    (nodeId: string) => {
      const clean = String(nodeId || '').trim();
      if (!clean) {
        setSelectedNodeId('');
        return;
      }
      const match = nodes.find((n) => n.nodeId === clean && n.status === 'online');
      setSelectedNodeId(match ? match.nodeId : '');
    },
    [nodes],
  );

  const reload = useCallback(() => setReloadSeq((n) => n + 1), []);
  const reset = useCallback(() => {
    setEnvs([]);
    setLoaded(false);
    setError(null);
    setSelectedId('');
    setNodes([]);
    setSelectedNodeId('');
    setReloadSeq((n) => n + 1);
  }, []);

  const value: EnvsContextValue = {
    envs,
    loaded,
    error,
    selectedEnv,
    envChoice,
    selectEnv,
    nodes,
    selectedNodeId,
    selectNode,
    reload,
    reset,
  };
  return <Context.Provider value={value}>{children}</Context.Provider>;
}

export function useEnvs(): EnvsContextValue {
  return useContext(Context);
}
