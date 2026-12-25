import assert from 'node:assert/strict';
import test from 'node:test';
import {
  TABLE_AUTO_ELLIPSIS_CLASS,
  withAutoColumnEllipsis,
} from '../src/components/table/columns.ts';

test('adds 450px ellipsis behavior to columns without explicit width', () => {
  const columns = withAutoColumnEllipsis([
    { title: 'Name', dataIndex: 'name' },
    { title: 'Status', dataIndex: 'status', width: 84 },
  ]);

  assert.deepEqual(columns?.[0].ellipsis, { showTitle: true });
  assert.equal(columns?.[0].className, TABLE_AUTO_ELLIPSIS_CLASS);
  assert.equal(columns?.[1].ellipsis, undefined);
  assert.equal(columns?.[1].className, undefined);
});

test('keeps an explicit ellipsis decision and merges existing classes', () => {
  const columns = withAutoColumnEllipsis([
    { title: 'Note', dataIndex: 'note', ellipsis: false, className: 'note-col' },
  ]);

  assert.equal(columns?.[0].ellipsis, false);
  assert.equal(columns?.[0].className, 'note-col');
});

test('normalizes grouped columns and keeps action columns interactive', () => {
  const columns = withAutoColumnEllipsis([
    {
      title: 'Group',
      children: [
        { title: 'Long text', dataIndex: 'longText' },
        { title: 'Actions', key: 'row-actions' },
      ],
    },
  ]);

  assert.deepEqual(columns?.[0].children?.[0].ellipsis, { showTitle: true });
  assert.equal(columns?.[0].children?.[1].ellipsis, undefined);
  assert.equal(columns?.[0].children?.[1].className, undefined);
});
