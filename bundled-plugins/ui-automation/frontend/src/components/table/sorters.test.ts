import { describe, expect, it } from 'vitest';
import { sorterChange, TABLE_SORT_DIRECTIONS, tableSortOrder } from './sorters';

const KEYS: Record<string, string> = {
  name: 'name',
  duration: 'durationMs',
  version: 'versionId',
};

describe('controlled server table sorting helpers', () => {
  it('only shows the controlled sortOrder on the active column', () => {
    expect(tableSortOrder('name', 'name', 'asc')).toBe('ascend');
    expect(tableSortOrder('name', 'name', 'desc')).toBe('descend');
    expect(tableSortOrder('code', 'name', 'desc')).toBeNull();
    expect(TABLE_SORT_DIRECTIONS).toEqual(['ascend', 'descend']);
  });

  it('maps antd sorter changes through the column key whitelist', () => {
    expect(sorterChange({ columnKey: 'name', order: 'ascend' }, KEYS)).toEqual({
      sortBy: 'name',
      sortDir: 'asc',
    });
    expect(sorterChange([{ field: 'duration', order: 'descend' }], KEYS)).toEqual({
      sortBy: 'durationMs',
      sortDir: 'desc',
    });
    expect(sorterChange({ column: { key: 'version' }, order: 'descend' }, KEYS)).toEqual({
      sortBy: 'versionId',
      sortDir: 'desc',
    });
  });

  it('ignores cleared or unknown sorter changes', () => {
    expect(sorterChange({ columnKey: 'name', order: null }, KEYS)).toBeNull();
    expect(sorterChange(undefined, KEYS)).toBeNull();
    expect(sorterChange({ columnKey: 'actions', order: 'ascend' }, KEYS)).toBeNull();
  });
});
