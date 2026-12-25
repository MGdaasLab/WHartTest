/**
 * 项目管理页「排序 + 前端分页」（零依赖叶子 ProjectsPage.listing.ts，node:test 直接驱动纯函数）：
 * - 排序键 / 方向是白名单内的纯函数，列定义外的输入一律回默认（默认是复合排序：状态优先 + 创建时间倒序）；
 * - 分页在排序之后切片，页码越界自动回落；两视图共用同一份页码，页大小按视图分开；
 * - 页面接线与样式用源码文本守卫：筛选 / 搜索 / 排序变化回第 1 页、共用分页条、表头吸顶。
 */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import { PROJECTS_COPY } from '../src/pages/projects/ProjectsPage.i18n.ts';
import {
  DEFAULT_PROJECT_SORT,
  PROJECT_CARD_PAGE_SIZE,
  PROJECT_CARD_PAGE_SIZE_OPTIONS,
  PROJECT_PAGE_SIZE,
  PROJECT_SORT_KEYS,
  compareProjects,
  normalizeProjectSort,
  paginateProjects,
  projectSortFromTableSorter,
  resolveSafePage,
  sortProjects,
} from '../src/pages/projects/ProjectsPage.listing.ts';

const webSrc = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../src');
const read = (rel: string) => fs.readFileSync(path.join(webSrc, rel), 'utf8');

interface Row {
  id: string;
  name: string;
  createdAt: string;
  updatedAt: string;
  status: 'active' | 'archived';
}
const row = (
  id: string,
  name: string,
  updatedAt: string,
  status: 'active' | 'archived' = 'active',
  createdAt: string = updatedAt,
): Row => ({ id, name, createdAt, updatedAt, status });

/* ---------- 排序纯函数：白名单与默认 ---------- */

test('排序状态白名单：列定义外的输入一律回默认（默认 = 复合排序：状态优先 + 创建时间降序）', () => {
  assert.deepEqual(DEFAULT_PROJECT_SORT, { key: 'createdAt', dir: 'desc' });
  assert.deepEqual(normalizeProjectSort(undefined), DEFAULT_PROJECT_SORT);
  assert.deepEqual(normalizeProjectSort(null), DEFAULT_PROJECT_SORT);
  assert.deepEqual(normalizeProjectSort('name'), DEFAULT_PROJECT_SORT, '非对象不信任');
  assert.deepEqual(normalizeProjectSort({ key: 'owner', dir: 'asc' }), DEFAULT_PROJECT_SORT, '列定义外的 key 不信任');
  assert.deepEqual(normalizeProjectSort({ key: 'name', dir: 'up' }), DEFAULT_PROJECT_SORT, '非法方向不信任');
  assert.deepEqual(normalizeProjectSort({ key: 'name', dir: 'asc' }), { key: 'name', dir: 'asc' });
  assert.deepEqual(normalizeProjectSort({ key: 'updatedAt', dir: 'desc' }), { key: 'updatedAt', dir: 'desc' });
  assert.deepEqual(normalizeProjectSort({ key: 'createdAt', dir: 'desc' }), DEFAULT_PROJECT_SORT);
  for (const key of PROJECT_SORT_KEYS) {
    assert.ok(key === 'createdAt' || key === 'updatedAt' || key === 'name');
  }
});

test('antd 表头点击 → 排序状态：ascend / descend 映射，清除与未知输入回默认', () => {
  assert.deepEqual(projectSortFromTableSorter('name', 'ascend'), { key: 'name', dir: 'asc' });
  assert.deepEqual(projectSortFromTableSorter('name', 'descend'), { key: 'name', dir: 'desc' });
  assert.deepEqual(projectSortFromTableSorter('updatedAt', 'ascend'), { key: 'updatedAt', dir: 'asc' });
  assert.deepEqual(projectSortFromTableSorter('updatedAt', 'descend'), { key: 'updatedAt', dir: 'desc' }, 'dataIndex 传入的降序正确归一（t-1272）');
  assert.deepEqual(projectSortFromTableSorter('updatedAt', undefined), DEFAULT_PROJECT_SORT, '清除排序回默认');
  assert.deepEqual(projectSortFromTableSorter('description', 'ascend'), DEFAULT_PROJECT_SORT, '未知列不信任');
  assert.deepEqual(projectSortFromTableSorter(undefined, 'ascend'), DEFAULT_PROJECT_SORT);
});

test('排序：默认（全部进行中时即 createdAt 降序），解析失败（—）按最旧，同刻按 id 稳定收尾', () => {
  const items = [
    row('p3', 'c', '2026-01-03T00:00:00Z'),
    row('p1', 'a', '2026-01-02T00:00:00Z'),
    row('p2', 'b', '2026-01-01T00:00:00Z'),
    row('p4', 'd', '—'),
  ];
  assert.deepEqual(sortProjects(items, DEFAULT_PROJECT_SORT).map((r) => r.id), ['p3', 'p1', 'p2', 'p4'], '解析失败的时间按最旧垫底');
  const tie = [row('p2', 'x', '2026-01-01T00:00:00Z'), row('p1', 'x', '2026-01-01T00:00:00Z')];
  assert.deepEqual(sortProjects(tie, DEFAULT_PROJECT_SORT).map((r) => r.id), ['p1', 'p2'], '同刻按 id 升序收尾');
  assert.deepEqual(sortProjects([tie[1], tie[0]], DEFAULT_PROJECT_SORT).map((r) => r.id), ['p1', 'p2'], '输入顺序不影响结果');
});

test('排序：名称按码点字典序且升 / 降对称（id 收尾恒升序），不修改入参', () => {
  const items = [
    row('p1', 'beta', '2026-01-01T00:00:00Z'),
    row('p2', 'Alpha', '2026-01-02T00:00:00Z'),
    row('p3', '中文', '2026-01-03T00:00:00Z'),
  ];
  const asc = sortProjects(items, { key: 'name', dir: 'asc' });
  assert.deepEqual(asc.map((r) => r.id), ['p2', 'p1', 'p3'], '码点序：Alpha < beta < 中文');
  const desc = sortProjects(items, { key: 'name', dir: 'desc' });
  assert.deepEqual(desc.map((r) => r.id), [...asc].reverse().map((r) => r.id), '名称唯一时升降对称');
  assert.deepEqual(items.map((r) => r.id), ['p1', 'p2', 'p3'], '入参数组不被修改');
  assert.equal(compareProjects(row('a', 'x', '1'), row('b', 'x', '1'), { key: 'name', dir: 'asc' }), -1, '同值按 id 收尾');
});

test('复合默认排序（t-1319）：状态优先（进行中在前、已归档垫底），组内创建时间倒序、同刻 id 收尾', () => {
  const items = [
    row('a1', '旧-归档', '2026-01-01T00:00:00Z', 'archived'),
    row('a2', '新-进行', '2026-01-03T00:00:00Z'),
    row('a3', '旧-进行', '2026-01-02T00:00:00Z'),
    row('a4', '新-归档', '2026-01-04T00:00:00Z', 'archived'),
  ];
  assert.deepEqual(
    sortProjects(items, DEFAULT_PROJECT_SORT).map((r) => r.id),
    ['a2', 'a3', 'a4', 'a1'],
    '进行中按创建时间倒序在前，已归档垫底（组内仍创建时间倒序）',
  );
  const tie = [
    row('p2', 'x', '2026-01-01T00:00:00Z'),
    row('p1', 'x', '2026-01-01T00:00:00Z'),
    row('a1', 'y', '2026-01-01T00:00:00Z', 'archived'),
    row('a2', 'z', '2026-01-01T00:00:00Z', 'archived'),
  ];
  assert.deepEqual(
    sortProjects(tie, DEFAULT_PROJECT_SORT).map((r) => r.id),
    ['p1', 'p2', 'a1', 'a2'],
    '同刻并列按 id 升序稳定收尾，状态层不破坏并列序',
  );
  assert.deepEqual(
    sortProjects([...tie].reverse(), DEFAULT_PROJECT_SORT).map((r) => r.id),
    ['p1', 'p2', 'a1', 'a2'],
    '输入顺序不影响结果（纯函数稳定）',
  );
  assert.equal(
    compareProjects(row('x1', 'x', '1'), row('x2', 'x', '1', 'archived'), DEFAULT_PROJECT_SORT),
    -1,
    '状态层在列排序比较器中同样生效',
  );
});

test('复合排序对用户选择的列排序同样生效：名称升序下已归档仍垫底', () => {
  const items = [
    row('a2', 'beta', '2026-01-02T00:00:00Z', 'archived'),
    row('a1', 'zeta', '2026-01-01T00:00:00Z'),
  ];
  assert.deepEqual(sortProjects(items, { key: 'name', dir: 'asc' }).map((r) => r.id), ['a1', 'a2']);
});

test('默认排序按创建时间（createdAt）而非更新时间（updatedAt）倒序', () => {
  // b 创建最早但最近被编辑过；创建时间倒序应仍以创建时刻为准，b 在最前。
  const items = [
    row('a', '甲', '2026-03-01T00:00:00Z', 'active', '2026-02-01T00:00:00Z'),
    row('b', '乙', '2026-01-01T00:00:00Z', 'active', '2026-03-01T00:00:00Z'),
  ];
  assert.deepEqual(
    sortProjects(items, DEFAULT_PROJECT_SORT).map((r) => r.id),
    ['b', 'a'],
    '创建时间倒序看 createdAt，被编辑过的项目不因 updatedAt 变新而排前',
  );
  assert.deepEqual(
    sortProjects(items, { key: 'updatedAt', dir: 'desc' }).map((r) => r.id),
    ['a', 'b'],
    '显式选更新时间列时仍按 updatedAt 排',
  );
});

/* ---------- 分页纯函数 ---------- */

test('分页：排序后的全量切片、总数与页数、越界页码回落', () => {
  assert.equal(PROJECT_PAGE_SIZE, 20, '口径：每页 20 条');
  const items = Array.from({ length: 45 }, (_, i) =>
    row(`p${i}`, `n${String(i).padStart(2, '0')}`, `2026-01-01T00:00:${String(i).padStart(2, '0')}Z`),
  );
  const page1 = paginateProjects(items, 1);
  assert.equal(page1.total, 45);
  assert.equal(page1.pageCount, 3);
  assert.equal(page1.items.length, PROJECT_PAGE_SIZE);
  assert.deepEqual(page1.items.map((r) => r.id), items.slice(0, 20).map((r) => r.id));
  const page3 = paginateProjects(items, 3);
  assert.equal(page3.items.length, 5);
  assert.equal(page3.page, 3);
  const page99 = paginateProjects(items, 99);
  assert.equal(page99.page, 3, '越界页码回落最后一页');
  assert.deepEqual(page99.items, page3.items);
  const empty = paginateProjects([], 1);
  assert.deepEqual(empty, { items: [], total: 0, page: 1, pageSize: PROJECT_PAGE_SIZE, pageCount: 1 });
});

test('resolveSafePage：非法与越界输入分别回第 1 页与最后一页', () => {
  assert.equal(resolveSafePage(0, 45), 1);
  assert.equal(resolveSafePage(-3, 45), 1);
  assert.equal(resolveSafePage(Number.NaN, 45), 1);
  assert.equal(resolveSafePage(2, 45), 2);
  assert.equal(resolveSafePage(3, 45), 3);
  assert.equal(resolveSafePage(4, 45), 3);
  assert.equal(resolveSafePage(2, 0), 1);
});

/* ---------- 页面接线与双语 / 样式守卫 ---------- */

test('页面接线：两视图共用同一份排序与页码，筛选 / 搜索 / 排序变化回第 1 页', () => {
  const pageSrc = read('pages/projects/ProjectsPage.tsx');
  assert.ok(pageSrc.includes('sortProjects(projects, sort)'), '排序作用于全量列表');
  assert.ok(pageSrc.includes('paginateProjects(sorted, page, activePageSize)'), '分页切片在排序之后并读取当前视图页大小');
  for (const handler of ['changeStatus', 'changeKeyword', 'changeSort'] as const) {
    const at = pageSrc.indexOf(`const ${handler} =`);
    assert.ok(at >= 0, `${handler} 存在`);
    assert.ok(pageSrc.slice(at, at + 220).includes('setPage(1)'), `${handler} 把页码拨回第 1 页`);
  }
  assert.equal(pageSrc.split('projects={projectPage.items}').length, 3, '卡片 / 列表两视图拿同一份切片');
  assert.ok(pageSrc.includes('setPage(nextPage)'), '分页控件翻页写回页面状态');
});

test('页面接线：共用分页条（列表全局页大小 + 卡片流专属页大小）与列表表头排序入口', () => {
  const pageSrc = read('pages/projects/ProjectsPage.tsx');
  assert.ok(pageSrc.includes('<AppPagination'), '分页条用 components 封装');
  assert.ok(pageSrc.includes('copy.paginationTotal('), '总数文案双语上屏');
  assert.ok(pageSrc.includes('showSizeChanger'), '每页条数下拉由通用分页封装开放');
  assert.ok(
    pageSrc.includes('const [listPageSize, setListPageSize] = useState(DEFAULT_PAGE_SIZE)'),
    '列表默认页大小走全局分页默认',
  );
  assert.ok(
    pageSrc.includes('const [cardPageSize, setCardPageSize] = useState(PROJECT_CARD_PAGE_SIZE)'),
    '卡片流默认页大小走专属默认',
  );
  assert.ok(
    pageSrc.includes('pageSizeOptions={isListView ? undefined : PROJECT_CARD_PAGE_SIZE_OPTIONS}'),
    '列表走全局选项，卡片流显式给专属选项',
  );
  assert.ok(pageSrc.includes('setListPageSize(nextPageSize)'), '列表切换每页条数写回列表分页状态');
  assert.ok(pageSrc.includes('setCardPageSize(nextPageSize)'), '卡片流切换每页条数写回卡片分页状态');
  const listingSrc = read('pages/projects/ProjectsPage.listing.ts');
  assert.deepEqual(PROJECT_CARD_PAGE_SIZE_OPTIONS, [9, 15, 30, 60, 90]);
  assert.equal(PROJECT_CARD_PAGE_SIZE, 15);
  assert.ok(listingSrc.includes('PROJECT_CARD_PAGE_SIZE = 15'), '卡片流专属默认收口在零依赖叶子');
  const listSrc = read('pages/projects/ProjectsPage.list.tsx');
  assert.ok(listSrc.includes('projectSortFromTableSorter('), 'antd 表头点击经白名单映射回页面');
  assert.ok(
    listSrc.includes('copy.sortNameAria') &&
      listSrc.includes('copy.sortUpdatedAtAria') &&
      listSrc.includes('copy.sortCreatedAtAria'),
    '表头排序 aria-label 双语（含创建时间列，t-1319）',
  );
  assert.ok(
    listSrc.includes('key: "createdAt"') && listSrc.includes('dataIndex: "createdAt"'),
    '「创建时间」列带 key + dataIndex（antd6 field 只取 dataIndex，t-1272 同因）',
  );
  assert.ok(
    listSrc.includes('compareProjects(a, b, { key: "createdAt", dir: "asc" })'),
    '创建时间列复用同一份比较器（含状态分层）',
  );
  assert.ok(
    listSrc.includes('formatShortTimestamp(project.createdAt)'),
    '创建时间与更新时间同一时间口径渲染',
  );
  assert.ok(listSrc.includes('sortOrder: tableSortOrder('), '受控排序方向只落在白名单列上');
  // t-1272：antd6 的 sorter.field 只取 dataIndex（不再回退 key），可排序列必须显式给 dataIndex，
  // 否则点击排序会静默回落默认、看起来「不好使」；handler 需带 columnKey / column.key 兜底。
  assert.ok(listSrc.includes('key: "name"') && listSrc.includes('dataIndex: "name"'), '「项目名称」列带 key + dataIndex');
  assert.ok(listSrc.includes('key: "updatedAt"') && listSrc.includes('dataIndex: "updatedAt"'), '「更新时间」列带 key + dataIndex');
  assert.ok(
    listSrc.includes('next?.field ?? next?.columnKey ?? next?.column?.key'),
    '排序取值两级兜底（field → columnKey → column.key）',
  );
  assert.ok(
    listSrc.includes('if (order === undefined) {'),
    'antd 的清除指令（order undefined）按「切换方向」处理，防默认列循环卡死（t-1272）',
  );
});

test('双语对称：排序 aria 与分页总数文案 zh / en 成对', () => {
  const zh = PROJECTS_COPY.zh;
  const en = PROJECTS_COPY.en;
  for (const key of ['sortNameAria', 'sortUpdatedAtAria'] as const) {
    assert.equal(typeof zh[key], 'string');
    assert.equal(typeof en[key], 'string');
    assert.ok(zh[key].length > 0 && en[key].length > 0);
  }
  assert.equal(typeof zh.paginationTotal(1, 20, 45), 'string');
  assert.equal(typeof en.paginationTotal(1, 20, 45), 'string');
  assert.ok(zh.paginationTotal(1, 20, 45).includes('45') && en.paginationTotal(1, 20, 45).includes('45'));
});

test('样式守卫：表头吸顶走 antd 官方 sticky，禁止纯 CSS th sticky（t-1266 根因防回退），分页条占位存在', () => {
  const list = read('pages/projects/ProjectsPage.list.tsx');
  assert.ok(list.includes('sticky={{ offsetHeader: 96 }}'), '吸顶用 antd sticky prop（吸在 .ant-table-header 容器 div 上）');
  assert.ok(list.includes('offsetHeader: 96'), '吸在工具条（64px + 32px）之下');
  const css = read('pages/projects/ProjectsPage.css');
  assert.doesNotMatch(
    css,
    /\.ant-table-thead\s*>\s*tr\s*>\s*th\s*\{[^}]*position:\s*sticky;/,
    '纯 CSS th sticky 在 antd6 / Chromium 下会位移 top 值（表头错位到数据行下方），禁止回退',
  );
  assert.match(css, /\.projects-pagination\s*\{[^}]*margin-top: 12px;/);
  // 排序图标紧跟字段名：本页覆盖 antd 的 space-between（宽列时图标会飘到列头最右侧）。
  const sorters = css.match(/\.projects-list-table \.ant-table-column-sorters\s*\{[^}]*\}/);
  assert.ok(sorters, '本页排序图标对齐覆盖存在');
  assert.match(sorters![0], /justify-content:\s*flex-start;/);
  assert.match(
    css,
    /\.projects-list-table \.ant-table-column-sorters \.ant-table-column-title\s*\{[^}]*flex:\s*none;/,
    '标题需收缩为内容宽（antd 默认 flex:1 会把图标推到列头最右侧），仅单改 justify-content 无效',
  );
});