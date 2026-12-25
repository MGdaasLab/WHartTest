import { describe, expect, it } from 'vitest';
import {
  DEFAULT_TABLE_SORT,
  serverSorter,
  sortParams,
  tableSortFromChange,
} from './sorters';

describe('controlled server table sorting helpers', () => {
  it('marks only the active column with the controlled sortOrder and keeps server sorting on', () => {
    const active = serverSorter('name', { key: 'name', dir: 'desc' });
    expect(active).toMatchObject({
      key: 'name',
      sorter: true,
      sortDirections: ['ascend', 'descend'],
      sortOrder: 'descend',
    });
    expect(serverSorter('code', { key: 'name', dir: 'desc' }).sortOrder).toBeNull();
    expect(serverSorter('code', DEFAULT_TABLE_SORT).sortOrder).toBeNull();
  });

  it('maps antd sorter changes to asc/desc and resets to the default when cancelled', () => {
    expect(tableSortFromChange({ columnKey: 'name', order: 'ascend' })).toEqual({
      key: 'name',
      dir: 'asc',
    });
    expect(tableSortFromChange([{ columnKey: 'name', order: 'descend' }])).toEqual({
      key: 'name',
      dir: 'desc',
    });
    expect(tableSortFromChange({ field: 'createdAt', order: 'descend' })).toEqual({
      key: 'createdAt',
      dir: 'desc',
    });
    expect(tableSortFromChange({ columnKey: 'name', order: undefined })).toEqual(DEFAULT_TABLE_SORT);
    expect(tableSortFromChange(undefined)).toEqual(DEFAULT_TABLE_SORT);
  });

  it('sends sort params only when a sort key is active', () => {
    expect(sortParams(DEFAULT_TABLE_SORT)).toEqual({});
    expect(sortParams({ key: 'name', dir: 'desc' })).toEqual({ sortBy: 'name', sortDir: 'desc' });
  });
});
