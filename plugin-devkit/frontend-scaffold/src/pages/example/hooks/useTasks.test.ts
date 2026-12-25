import { describe, expect, it } from 'vitest';
import { act, renderHook, waitFor } from '@testing-library/react';
import { useTasks } from './useTasks';

describe('useTasks', () => {
  it('starts in runnable demo mode when no plugin backend is connected', async () => {
    const { result } = renderHook(() => useTasks(true));

    await waitFor(() => {
      expect(result.current.loading).toBe(false);
    });

    expect(result.current.source).toBe('demo');
    expect(result.current.stats.total).toBeGreaterThan(0);

    act(() => {
      void result.current.createTask({ title: 'New task', owner: 'Test', status: 'todo' });
    });

    expect(result.current.tasks[0].title).toBe('New task');
  });
});
