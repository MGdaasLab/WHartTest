import { describe, expect, it, vi } from 'vitest';
import { render, screen } from '@testing-library/react';
import App from './App';
import type { ScaffoldTask } from './types';

const hostState = {
  ready: true,
  lang: 'zh' as const,
  dark: false,
  surface: 'page' as 'page' | 'card',
  projectId: '1',
  projectName: 'Demo',
  versionId: 'v-1',
  versionName: 'V1',
  scopePref: 'all' as const,
  canWrite: true,
  readOnlyReasonKey: '',
  navigation: null,
  cardSize: 'medium' as const,
};

const tasksState = {
  tasks: [
    { id: '1', title: '接入宿主上下文', owner: 'Alice', status: 'done', updatedAt: '2026-01-01 10:00' },
  ] as ScaffoldTask[],
  source: 'demo' as const,
  stats: { total: 1, doing: 0, done: 1 },
  loading: false,
  error: '',
  refresh: vi.fn(),
  createTask: vi.fn(),
  updateTask: vi.fn(),
  deleteTask: vi.fn(),
};

vi.mock('./hooks/useHost', () => ({
  useHost: () => hostState,
}));

vi.mock('./pages/example/hooks/useTasks', () => ({
  useTasks: () => tasksState,
}));

vi.mock('./hooks/usePluginModalMask', () => ({
  usePluginModalMask: vi.fn(),
}));

describe('plugin frontend scaffold', () => {
  it('renders the page example through the antd app provider', () => {
    render(<App />);
    expect(screen.getByText('插件前端脚手架')).toBeTruthy();
    expect(screen.getByText('接入宿主上下文')).toBeTruthy();
    expect(screen.getByText('新建任务')).toBeTruthy();
  });

  it('renders the card surface through the current example page', () => {
    hostState.surface = 'card';
    render(<App />);
    expect(screen.getByText('插件前端脚手架')).toBeTruthy();
    expect(screen.getByText('接入宿主上下文')).toBeTruthy();
    expect(screen.getByText('已完成')).toBeTruthy();
    hostState.surface = 'page';
  });
});
