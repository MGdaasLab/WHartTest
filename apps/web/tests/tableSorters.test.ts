import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import {
  compareSortNumber,
  compareSortText,
  compareSortTimestamp,
  numberSorter,
  sortDirFromTableOrder,
  tableSortOrder,
  textSorter,
  timestampSorter,
} from '../src/components/table/sorters.ts';

test('shared table sorters order text, numbers and timestamps consistently', () => {
  assert.ok(compareSortText('a', 'b') < 0);
  assert.ok(compareSortText('item2', 'item10') < 0);
  assert.equal(compareSortText(null, ''), 0);

  assert.ok(compareSortNumber(1, 2) < 0);
  assert.ok(compareSortNumber(10, 2) > 0);
  assert.ok(compareSortNumber(null, 1) > 0);
  assert.equal(compareSortNumber(Number.NaN, null), 0);

  assert.ok(compareSortTimestamp('2026-01-01T00:00:00Z', '2026-01-02T00:00:00Z') < 0);
  assert.ok(compareSortTimestamp('bad-date', '2026-01-01T00:00:00Z') > 0);

  const rows = [
    { name: 'b', count: 2, at: '2026-01-02T00:00:00Z' },
    { name: 'a', count: 10, at: '2026-01-01T00:00:00Z' },
  ];
  assert.deepEqual([...rows].sort(textSorter((row) => row.name)).map((row) => row.name), ['a', 'b']);
  assert.deepEqual([...rows].sort(numberSorter((row) => row.count)).map((row) => row.count), [2, 10]);
  assert.deepEqual(
    [...rows].sort(timestampSorter((row) => row.at)).map((row) => row.name),
    ['a', 'b'],
  );
});

test('antd sort helpers map controlled sort orders both ways', () => {
  assert.equal(sortDirFromTableOrder('ascend'), 'asc');
  assert.equal(sortDirFromTableOrder('descend'), 'desc');
  assert.equal(sortDirFromTableOrder(null), null);
  assert.equal(sortDirFromTableOrder(undefined), null);
  assert.equal(tableSortOrder('name', 'name', 'asc'), 'ascend');
  assert.equal(tableSortOrder('name', 'name', 'desc'), 'descend');
  assert.equal(tableSortOrder('name', 'createdAt', 'asc'), null);
});

test('table sort indicators hug column titles in host and plugin styles', () => {
  const repoRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../../..');
  const styleFiles = [
    'apps/web/src/styles/_ant.scss',
    'bundled-plugins/api-testing/frontend/src/_ant.scss',
    'bundled-plugins/requirements/frontend/src/_ant.scss',
    'bundled-plugins/test-cases/frontend/src/_ant.scss',
    'bundled-plugins/ui-automation/frontend/src/_ant.scss',
  ];
  for (const rel of styleFiles) {
    const css = fs.readFileSync(path.join(repoRoot, rel), 'utf8');
    assert.match(
      css,
      /\.ant-table-thead\s*>\s*tr\s*>\s*th\s+\.ant-table-column-sorters\s*\{[^}]*justify-content:\s*flex-start;/,
      rel,
    );
    assert.match(
      css,
      /\.ant-table-column-sorters\s+\.ant-table-column-title\s*\{[^}]*flex:\s*0 1 auto;/,
      rel,
    );
    assert.match(
      css,
      /\.ant-table-column-sorters\s+\.ant-table-column-sorter\s*\{[^}]*flex:\s*0 0 auto;/,
      rel,
    );
    assert.match(
      css,
      /\.ant-table-thead\s*>\s*tr\s*>\s*th[\s\S]*?\.ant-table-column-title\s*\{[^}]*white-space:\s*nowrap;/,
      rel,
    );
  }
});
