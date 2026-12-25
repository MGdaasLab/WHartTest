import { useCallback, useEffect, useMemo, useState } from 'react';
import { isUnavailableAction, read, write } from '../../../api';
import type { ScaffoldTask, TaskListResult } from '../../../types';

const USE_PLUGIN_BACKEND = false;

const DEMO_TASKS: ScaffoldTask[] = [
  { id: 'task-1', title: '接入宿主上下文', owner: 'Alice', status: 'done', updatedAt: '2026-01-01 10:00' },
  { id: 'task-2', title: '替换插件 action', owner: 'Bob', status: 'doing', updatedAt: '2026-01-02 11:30' },
  { id: 'task-3', title: '发布插件版本', owner: 'Carol', status: 'todo', updatedAt: '2026-01-03 14:20' },
];

function asTaskList(value: unknown): TaskListResult | null {
  if (!value || typeof value !== 'object') return null;
  const record = value as { items?: unknown; total?: unknown };
  if (!Array.isArray(record.items)) return null;
  const items = record.items.filter((item): item is ScaffoldTask => {
    if (!item || typeof item !== 'object') return false;
    const candidate = item as Partial<ScaffoldTask>;
    return typeof candidate.id === 'string'
      && typeof candidate.title === 'string'
      && typeof candidate.owner === 'string'
      && ['todo', 'doing', 'done'].includes(String(candidate.status));
  }) as ScaffoldTask[];
  return { items, total: typeof record.total === 'number' ? record.total : items.length, source: 'plugin' };
}

/**
 * The example first calls conventional `tasks/*` plugin actions. If the scaffold has not been
 * connected to a backend yet, it degrades to an in-memory demo so the UI remains runnable.
 */
export function useTasks(enabled: boolean) {
  const [tasks, setTasks] = useState<ScaffoldTask[]>(DEMO_TASKS);
  const [source, setSource] = useState<TaskListResult['source']>('demo');
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');
  const [reloadToken, setReloadToken] = useState(0);

  const refresh = useCallback(() => setReloadToken((value) => value + 1), []);

  useEffect(() => {
    if (!enabled || !USE_PLUGIN_BACKEND) {
      setSource('demo');
      return;
    }
    let cancelled = false;
    const load = async () => {
      setLoading(true);
      setError('');
      try {
        const result = asTaskList(await read('tasks/list', { page: 1, pageSize: 100 }));
        if (!result) throw Object.assign(new Error('Invalid tasks/list response'), { code: 'invalid_response' });
        if (!cancelled) {
          setTasks(result.items);
          setSource('plugin');
        }
      } catch (loadError) {
        if (!cancelled && !isUnavailableAction(loadError)) setError(loadError instanceof Error ? loadError.message : String(loadError));
        if (!cancelled) setSource('demo');
      } finally {
        if (!cancelled) setLoading(false);
      }
    };
    void load();
    return () => {
      cancelled = true;
    };
  }, [enabled, reloadToken]);

  const createTask = useCallback(async (input: Omit<ScaffoldTask, 'id' | 'updatedAt'>) => {
    if (source === 'plugin') {
      await write('tasks/create', input);
      refresh();
      return;
    }
    setTasks((prev) => [{
      ...input,
      id: `task-${Date.now()}`,
      updatedAt: new Date().toLocaleString(),
    }, ...prev]);
  }, [refresh, source]);

  const updateTask = useCallback(async (id: string, input: Omit<ScaffoldTask, 'id' | 'updatedAt'>) => {
    if (source === 'plugin') {
      await write('tasks/update', { ...input, id });
      refresh();
      return;
    }
    setTasks((prev) => prev.map((task) => (
      task.id === id ? { ...task, ...input, updatedAt: new Date().toLocaleString() } : task
    )));
  }, [refresh, source]);

  const deleteTask = useCallback(async (id: string) => {
    if (source === 'plugin') {
      await write('tasks/delete', { id });
      refresh();
      return;
    }
    setTasks((prev) => prev.filter((task) => task.id !== id));
  }, [refresh, source]);

  const stats = useMemo(() => ({
    total: tasks.length,
    doing: tasks.filter((task) => task.status === 'doing').length,
    done: tasks.filter((task) => task.status === 'done').length,
  }), [tasks]);

  return { tasks, source, stats, loading, error, refresh, createTask, updateTask, deleteTask };
}
