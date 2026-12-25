import { describe, expect, it } from 'vitest';
import {
  TABLE_AUTO_ELLIPSIS_CLASS,
  TABLE_AUTO_ELLIPSIS_MAX_WIDTH,
  withAutoColumnEllipsis,
} from './columns';

describe('withAutoColumnEllipsis', () => {
  it('caps an unwrapped test-case title column at 450px', () => {
    const columns = withAutoColumnEllipsis([
      {
        title: '标题',
        dataIndex: 'title',
        key: 'title',
        ellipsis: true,
        render: (_: unknown, row: { title: string }) => row.title,
      },
      { title: '编码', dataIndex: 'code', key: 'code', width: 100 },
    ]);

    expect(TABLE_AUTO_ELLIPSIS_MAX_WIDTH).toBe(450);
    expect(columns?.[0].className).toBe(TABLE_AUTO_ELLIPSIS_CLASS);
    expect(columns?.[0].ellipsis).toBe(true);
    expect(columns?.[1].className).toBeUndefined();
  });
});
