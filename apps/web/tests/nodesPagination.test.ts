import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import { nodesCopy } from '../src/pages/nodes/Nodes.copy.ts';

const webSrc = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../src');
const read = (rel: string) => fs.readFileSync(path.join(webSrc, rel), 'utf8');

test('执行节点表格用 host/TablePagination 做客户端分页：每页 20 条、按 filtered 切片、表格自身 pagination=false', () => {
  const tsx = read('pages/nodes/NodesPane.tsx');
  const css = read('pages/nodes/NodesPane.css');

  assert.match(
    tsx,
    /import\s*\{[\s\S]*?\bTablePagination\b[\s\S]*?\}\s*from\s*["']\.\.\/\.\.\/host["'];/,
    '分页脚必须从 host 出口导入 TablePagination',
  );
  assert.match(tsx, /const PAGE_SIZE = 20;/);
  // 列表仍由 nodesApi.list() 一次拉全量，分页只在客户端切片。
  assert.match(tsx, /nodesApi\.list\(\)/);
  assert.match(tsx, /const totalPages = Math\.max\(1, Math\.ceil\(total \/ PAGE_SIZE\)\);/);
  assert.match(
    tsx,
    /filtered\.slice\(\(currentPage - 1\) \* PAGE_SIZE, currentPage \* PAGE_SIZE\)/,
  );
  assert.match(tsx, /dataSource=\{pageRows\}/);
  assert.match(tsx, /pagination=\{false\}/);

  // 总数为 0 不渲染分页脚；分页脚绑定当前页 / 总数 / 页大小。
  assert.match(tsx, /\{total > 0 \? \(\s*<TablePagination/);
  assert.match(
    tsx,
    /<TablePagination[\s\S]*?info=\{copy\.pageSummary\(total, currentPage, totalPages\)\}[\s\S]*?current=\{currentPage\}[\s\S]*?total=\{total\}[\s\S]*?pageSize=\{PAGE_SIZE\}[\s\S]*?disabled=\{loading \|\| refreshing\}/,
  );
  assert.match(tsx, /className="nodes-pagination"/);
  assert.match(css, /\.nodes-pagination\s*\{[^}]*flex:\s*0 0 auto;/);
});

test('筛选 / 搜索变化重置回第 1 页；数据变少时页码钳制在有效范围内', () => {
  const tsx = read('pages/nodes/NodesPane.tsx');

  assert.match(
    tsx,
    /const changeStatusFilter = \(next: NodeStatusFilter\) => \{\s*setStatusFilter\(next\);\s*setPage\(1\);\s*\};/,
  );
  assert.match(tsx, /onChange=\{changeStatusFilter\}/);
  assert.match(
    tsx,
    /const changeKeyword = \(next: string\) => \{\s*setKeyword\(next\);\s*setPage\(1\);\s*\};/,
  );
  assert.match(tsx, /onChange=\{\(event\) => changeKeyword\(event\.target\.value\)\}/);

  // 派生 currentPage 避免删除 / 刷新后渲染空页，并在状态里同步回落。
  assert.match(tsx, /const currentPage = Math\.min\(page, totalPages\);/);
  assert.match(tsx, /if \(page > totalPages\) setPage\(totalPages\);/);
  assert.match(tsx, /setPage\(Math\.min\(Math\.max\(1, next\), totalPages\)\)/);
});

test('Nodes.copy 双语 pageSummary 存在并输出包含条数与页码的摘要', () => {
  const copySrc = read('pages/nodes/Nodes.copy.ts');
  assert.match(copySrc, /Record<Language, NodesCopy>/);
  assert.match(copySrc, /pageSummary:\s*\(total: number, page: number, totalPages: number\) => string;/);

  for (const lang of ['zh', 'en'] as const) {
    const copy = nodesCopy(lang);
    assert.equal(typeof copy.pageSummary, 'function', `${lang} 必须提供 pageSummary`);
  }

  const zh = nodesCopy('zh').pageSummary(48, 2, 3);
  assert.equal(zh, '共 48 条 · 第 2 / 3 页');
  assert.match(zh, /48/);
  assert.match(zh, /2/);
  assert.match(zh, /3/);

  const en = nodesCopy('en').pageSummary(48, 2, 3);
  assert.equal(en, '48 items · Page 2 / 3');
  assert.match(en, /items/);

  // 摘要文案只走词典，不在 tsx 硬编码中英文。
  const tsx = read('pages/nodes/NodesPane.tsx');
  assert.doesNotMatch(tsx, /共\s*\$\{|items · Page/);
});
