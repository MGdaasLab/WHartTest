import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import { resetNearestListScrollTop, resetNearestTableScrollTop } from '../src/components/table/scroll.ts';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const src = path.resolve(__dirname, '../src');

type FakeScroller = { scrollTop: number };
type FakeTable = {
  querySelectorAll: (selector: string) => FakeScroller[];
  scrollIntoView: (options: ScrollIntoViewOptions) => void;
};

function createTable(scrollTop = 180): { table: FakeTable; scroller: FakeScroller; scrollOptions: ScrollIntoViewOptions[] } {
  const scroller: FakeScroller = { scrollTop };
  const scrollOptions: ScrollIntoViewOptions[] = [];
  const table: FakeTable = {
    querySelectorAll: (selector) => (selector === '.ant-table-body, .ant-table-content' ? [scroller] : []),
    scrollIntoView: (options) => {
      scrollOptions.push(options);
    },
  };
  return { table, scroller, scrollOptions };
}

test('built-in pagination resets the table it is mounted inside', () => {
  const { table, scroller, scrollOptions } = createTable();
  const anchor = {
    closest: (selector: string) => (selector === '.ant-table-wrapper' ? table : null),
  } as unknown as Element;

  resetNearestTableScrollTop(anchor);

  assert.equal(scroller.scrollTop, 0);
  assert.deepEqual(scrollOptions, [{ block: 'start', inline: 'nearest', behavior: 'auto' }]);
});

test('standalone pagination finds the nearest preceding table without touching unrelated tables', () => {
  const { table, scroller, scrollOptions } = createTable();
  const unrelated = createTable();
  const previousSibling = {
    matches: (selector: string) => selector === '.ant-table-wrapper' && false,
    querySelector: (selector: string) => (selector === '.ant-table-wrapper' ? table : null),
  };
  const anchor = {
    closest: () => null,
    previousElementSibling: previousSibling,
    parentElement: { querySelector: () => unrelated.table },
  } as unknown as Element;

  resetNearestTableScrollTop(anchor);

  assert.equal(scroller.scrollTop, 0);
  assert.equal(unrelated.scroller.scrollTop, 180);
  assert.deepEqual(scrollOptions, [{ block: 'start', inline: 'nearest', behavior: 'auto' }]);
});

test('standalone pagination still finds its table through nested footer wrappers', () => {
  const { table, scroller, scrollOptions } = createTable();
  const unrelated = createTable();
  const tableArea = {
    matches: (selector: string) => selector === '.ant-table-wrapper' && false,
    querySelector: (selector: string) => (selector === '.ant-table-wrapper' ? table : null),
  };
  const pagerInfo = { matches: () => false, querySelector: () => null };
  const pagerControls = {
    querySelector: () => null,
    previousElementSibling: pagerInfo,
  };
  const footer = {
    querySelector: () => null,
    previousElementSibling: tableArea,
  };
  const anchor = {
    closest: () => null,
    previousElementSibling: null,
    parentElement: pagerControls,
  } as unknown as Element;

  // 模拟真实页脚：scope 在 controls 里，controls 和表格包裹层是 footer 的兄弟节点。
  (pagerControls as { parentElement?: Element }).parentElement = footer;

  resetNearestTableScrollTop(anchor);

  assert.equal(scroller.scrollTop, 0);
  assert.equal(unrelated.scroller.scrollTop, 180);
  assert.deepEqual(scrollOptions, [{ block: 'start', inline: 'nearest', behavior: 'auto' }]);
});

test('both pagination hosts use the shared table-top reset', () => {
  const pagination = fs.readFileSync(path.join(src, 'components/pagination/Pagination.tsx'), 'utf8');
  const table = fs.readFileSync(path.join(src, 'components/table/Table.tsx'), 'utf8');
  const css = fs.readFileSync(path.join(src, 'components/pagination/Pagination.css'), 'utf8');

  assert.match(pagination, /resetNearestListScrollTop\(paginationRef\.current\)/);
  assert.match(table, /resetNearestTableScrollTop\(tableRef\.current\?\.nativeElement/);
  assert.match(css, /\.app-pagination-scope\s*\{\s*display:\s*contents;/);
});

test('standalone pagination resets the nearest scrollable page for card views', () => {
  const scroller = { scrollTop: 260, scrollHeight: 920, clientHeight: 520, parentElement: null };
  const anchor = {
    closest: () => null,
    parentElement: scroller,
  } as unknown as Element;
  const priorWindow = (globalThis as { window?: unknown }).window;
  (globalThis as { window?: unknown }).window = {
    getComputedStyle: () => ({ overflowY: 'auto' }),
  };

  try {
    resetNearestListScrollTop(anchor);
  } finally {
    (globalThis as { window?: unknown }).window = priorWindow;
  }

  assert.equal(scroller.scrollTop, 0);
});

test('standalone pagination skips non-scrollable ancestors for card views', () => {
  const scroller = { scrollTop: 180, scrollHeight: 700, clientHeight: 420, parentElement: null };
  const inner = {
    scrollTop: 40,
    scrollHeight: 300,
    clientHeight: 200,
    parentElement: scroller,
  };
  const anchor = {
    closest: () => null,
    parentElement: inner,
  } as unknown as Element;
  const priorWindow = (globalThis as { window?: unknown }).window;
  (globalThis as { window?: unknown }).window = {
    getComputedStyle: (node: typeof inner) => ({ overflowY: node === inner ? 'visible' : 'auto' }),
  };

  try {
    resetNearestListScrollTop(anchor);
  } finally {
    (globalThis as { window?: unknown }).window = priorWindow;
  }

  assert.equal(inner.scrollTop, 40);
  assert.equal(scroller.scrollTop, 0);
});

test('standalone pagination falls back to the page scrolling element', () => {
  const scrollOptions: ScrollToOptions[] = [];
  const anchor = {
    closest: () => null,
    parentElement: null,
    ownerDocument: {
      scrollingElement: {
        scrollTo: (options: ScrollToOptions) => scrollOptions.push(options),
      },
    },
  } as unknown as Element;

  resetNearestListScrollTop(anchor);

  assert.deepEqual(scrollOptions, [{ top: 0, left: 0, behavior: 'auto' }]);
});
