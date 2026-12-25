import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const webSrc = path.resolve(__dirname, '../src');
const source = fs.readFileSync(path.join(webSrc, 'components/empty/EmptyData.tsx'), 'utf8');
const css = fs.readFileSync(path.join(webSrc, 'components/empty/EmptyData.css'), 'utf8');

function routeIds(relPath: string): string[] {
  const file = fs.readFileSync(path.join(webSrc, relPath), 'utf8');
  return [...file.matchAll(/\bid: '([^']+)'/g)].map((match) => match[1]);
}

test('EmptyData maps every navigable module route to a Lucide icon', () => {
  const routeIdSet = new Set([
    ...routeIds('routes.ts'),
    ...routeIds('projectRoutes.ts'),
  ]);
  routeIdSet.delete('login');

  const moduleIconBlock = source.match(
    /const MODULE_ICONS: Record<KnownEmptyDataModule, LucideIcon> = \{([\s\S]*?)\n\};/,
  );
  assert.ok(moduleIconBlock, 'MODULE_ICONS should have one typed mapping block');
  const mappedIds = new Set(
    [...moduleIconBlock[1].matchAll(/^\s*(?:'([^']+)'|([A-Za-z0-9-]+)):/gm)].map(
      (match) => match[1] ?? match[2],
    ),
  );

  assert.deepEqual([...routeIdSet].filter((id) => !mappedIds.has(id)).sort(), []);
  assert.deepEqual([...mappedIds].filter((id) => !routeIdSet.has(id)).sort(), ['default']);
});

test('EmptyData resolves the current module and renders icons through AppIcon', () => {
  assert.match(source, /import \{ AppIcon \} from '..\/icon\/AppIcon';/);
  assert.match(source, /const \{ language \} = useTheme\(\);/);
  assert.match(source, /const page = usePageContract\(\);/);
  assert.match(source, /const resolvedModule = module \?\? page\?\.pageId \?\? 'default';/);
  assert.match(source, /<AppIcon icon=\{Icon\} size=\{20\} \/>/);
  assert.doesNotMatch(source, /<svg[\s>]/i);
});

test('EmptyData default copy follows the single global language source', () => {
  assert.match(source, /const COPY: Record<Language, \{ title: string; description: string \}>/);
  assert.match(source, /title: '暂无数据'/);
  assert.match(source, /description: '当前暂无相关数据，请在创建或添加数据后查看。'/);
  assert.match(source, /title: 'No data yet'/);
  assert.match(
    source,
    /description: 'There is no relevant data yet\. Create or add data to view it here\.'/,
  );
});

test('EmptyData styling uses semantic tokens in both themes without page-level literals', () => {
  assert.match(css, /\.empty-data__icon-wrap\s*\{[^}]*background:\s*var\(--surface-soft\);/s);
  assert.match(css, /\.empty-data__icon\s*\{[^}]*color:\s*var\(--text-ph\);/s);
  assert.match(css, /\.empty-data__title\s*\{[^}]*font-weight:\s*700;/s);
  assert.doesNotMatch(css, /#[0-9a-f]{3,8}\b/i);
  assert.doesNotMatch(css, /--wt-|--brand-|rgba?\(/i);
});

test('runtime dependency table empty states consume the shared component', () => {
  const pane = fs.readFileSync(
    path.join(webSrc, 'pages/settings/panes/runtime/RuntimeEnvPane.tsx'),
    'utf8',
  );
  assert.match(pane, /import \{ EmptyData \} from ['"]\.\.\/\.\.\/\.\.\/\.\.\/components\/empty['"];/);
  assert.match(pane, /<EmptyData variant="plain" title=\{copy\.emptyCustom\} description="" \/>/);
  assert.match(pane, /<EmptyData variant="plain" title=\{copy\.emptyBaseMatch\} description="" \/>/);
  assert.match(pane, /<EmptyData variant="plain" title=\{copy\.emptyJobs\} description="" \/>/);
  const css = fs.readFileSync(
    path.join(webSrc, 'pages/settings/panes/runtime/RuntimeEnv.css'),
    'utf8',
  );
  assert.doesNotMatch(css, /\.rtenv-empty/);
});
test('organization empty state consumes the shared module-aware component', () => {
  const orgTree = fs.readFileSync(
    path.join(webSrc, 'pages/settings/panes/orgs/OrgTree.tsx'),
    'utf8',
  );
  assert.match(orgTree, /import \{ EmptyData \} from ['"]\.\.\/\.\.\/\.\.\/\.\.\/components\/empty['"];/);
  assert.match(orgTree, /<EmptyData\s+variant="plain"/);
  assert.doesNotMatch(orgTree, /className="empty empty--compact"/);
});
