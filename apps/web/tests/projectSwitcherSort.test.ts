/**
 * 顶栏项目选择器排序跟随项目管理列表（t-1317）：
 * - 选择器读同一份按用户的排序偏好、用列表页同款排序纯函数（都在 ProjectsPage.listing.ts：
 *   readProjectSort / sortProjects，白名单复用、不重复实现排序逻辑）；过滤口径不变（只列进行中项目）；
 * - 页面接线用源码文本守卫：ProjectsPage 的 sort 从偏好初始化、账号变化重读，
 *   changeSort / resetFilters 同步写偏好。
 */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import {
  DEFAULT_PROJECT_SORT,
  sortProjects,
  PROJECT_SORT_PREFERENCE_KEY,
  readProjectSort,
  writeProjectSort,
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

function stubStorage(): Record<string, string> {
  const bag: Record<string, string> = {};
  (globalThis as Record<string, unknown>).localStorage = {
    getItem: (key: string) => (Object.prototype.hasOwnProperty.call(bag, key) ? bag[key] : null),
    setItem: (key: string, value: string) => {
      bag[key] = value;
    },
  };
  return bag;
}

test('排序跟随：选择器读同一份偏好，sortProjects 结果与列表页排序完全一致', () => {
  const bag = stubStorage();
  const items = [
    row('p1', 'beta', '2026-01-01T00:00:00Z'),
    row('p2', 'Alpha', '2026-01-02T00:00:00Z'),
    row('p3', '中文', '2026-01-03T00:00:00Z'),
  ];
  // 没存过偏好：复合默认（t-1319：状态优先 + 创建时间倒序）；选择器只列进行中项目，状态层恒为恒等。
  assert.deepEqual(sortProjects(items, readProjectSort('u1')).map((r) => r.id), ['p3', 'p2', 'p1']);
  // 用户在列表里切了「名称升序」→ 选择器下拉同序。
  writeProjectSort('u1', { key: 'name', dir: 'asc' });
  const switcherOrder = sortProjects(items, readProjectSort('u1')).map((r) => r.id);
  assert.deepEqual(switcherOrder, ['p2', 'p1', 'p3'], '下拉顺序跟随列表排序');
  // 列表页同一调用的结果一致（同一函数、同一偏好）。
  assert.deepEqual(switcherOrder, sortProjects(items, { key: 'name', dir: 'asc' }).map((r) => r.id));
  // 状态分层防御（t-1319）：正常数据被 status:'active' 过滤不会出现已归档行，
  // 即便混入也沉到下拉末尾——同一份 sortProjects，与列表口径一致。
  assert.deepEqual(
    sortProjects([row('p9', 'aaa', '2026-01-05T00:00:00Z', 'archived'), ...items], readProjectSort('u1')).map(
      (r) => r.id,
    ),
    ['p2', 'p1', 'p3', 'p9'],
    '混入的已归档项目垫底，不进入进行中项目的相对顺序',
  );
  // 换账号：u2 未存过偏好回落默认。
  assert.deepEqual(readProjectSort('u2'), DEFAULT_PROJECT_SORT);
  assert.ok(bag[PROJECT_SORT_PREFERENCE_KEY]);
});

test('选择器接线：复用 sortProjects + 同一份偏好读取，不重复实现排序逻辑', () => {
  const src = read('host/ProjectSwitcher.tsx');
  assert.match(
    src,
    /import \{ readProjectSort, sortProjects \} from '\.\.\/pages\/projects\/ProjectsPage\.listing';/,
    '排序纯函数与同一份偏好读取复用 ProjectsPage.listing（白名单不重复实现）',
  );
  assert.match(
    src,
    /sortProjects\(list\.items, readProjectSort\(user\?\.id\)\)/,
    '下拉 items 用列表同款排序（按用户偏好）',
  );
  assert.match(src, /const \{ user \} = useAuth\(\);/, '偏好键按账号 id 取');
  assert.doesNotMatch(src, /\.sort\(/, '不另写排序（白名单复用，禁止重复实现）');
  assert.match(
    src,
    /projectsApi\s*\.list\(\{ status: 'active', keyword: '' \}\)/,
    '过滤口径不变：只列进行中项目',
  );
});

test('页面接线：sort 从偏好初始化、账号变化重读、changeSort 同步写偏好', () => {
  const page = read('pages/projects/ProjectsPage.tsx');
  assert.match(
    page,
    /import \{[\s\S]*?readProjectSort,[\s\S]*?writeProjectSort,[\s\S]*?\} from '\.\/ProjectsPage\.listing';/,
    '偏好读写与排序同源（ProjectsPage.listing），无第二份实现',
  );
  assert.match(
    page,
    /const \[sort, setSort\] = useState<ProjectSort>\(\(\) => readProjectSort\(user\?\.id\)\);/,
    '首帧同步读偏好，损坏 / 白名单外回落默认',
  );
  assert.match(
    page,
    /useEffect\(\(\) => \{\s*setSort\(readProjectSort\(user\?\.id\)\);\s*\}, \[user\?\.id\]\);/,
    '账号 id 变化后按新账号重读',
  );
  assert.match(
    page,
    /const changeSort = useCallback\(\(next: ProjectSort\) => \{\s*setSort\(next\);\s*setPage\(1\);[\s\S]*?writeProjectSort\(user\?\.id, next\);/,
    '切换排序即按用户写本地偏好',
  );
});

test('页面接线：resetFilters 重置排序回默认并同步写偏好', () => {
  const page = read('pages/projects/ProjectsPage.tsx');
  const at = page.indexOf('const resetFilters =');
  assert.ok(at >= 0, 'resetFilters 存在');
  const body = page.slice(at, at + 400);
  assert.match(body, /setSort\(DEFAULT_PROJECT_SORT\)/, '重置含排序：回默认');
  assert.match(body, /writeProjectSort\(user\?\.id, DEFAULT_PROJECT_SORT\)/, '同步写偏好，选择器跟随回默认序');
});
