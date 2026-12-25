import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const webSrc = path.resolve(__dirname, '../src');

test('AntdProvider enables content-sized table horizontal scrolling', () => {
  const source = fs.readFileSync(path.join(webSrc, 'host/AntdProvider.tsx'), 'utf8');

  assert.match(
    source,
    /table=\{\{\s*scroll:\s*\{\s*x:\s*'max-content'\s*\}\s*\}\}/,
    'ConfigProvider must default Antd Table scroll.x to max-content',
  );
});

test('Antd table scroll containers restore horizontal scrolling only', () => {
  const source = fs.readFileSync(path.join(webSrc, 'styles/_ant.scss'), 'utf8');

  assert.match(
    source,
    /@supports selector\(::-webkit-scrollbar\)\s*\{\s*\.ant-table-wrapper \.ant-table-content,\s*\n\s*\.ant-table-wrapper \.ant-table-body\s*\{/,
    'both Antd table scroll containers must be covered by the Chromium branch',
  );
  // Chromium ignores axis-specific WebKit scrollbar rules while a standard
  // scrollbar-width/scrollbar-color is active, so keep WebKit styling as the
  // single source on Chromium and leave the standard property unset.
  assert.doesNotMatch(source, /scrollbar-color:\s*var\(--border-strong\)\s*transparent;/);
  assert.doesNotMatch(source, /scrollbar-width:\s*auto;/);
  assert.match(
    source,
    /&::-webkit-scrollbar:horizontal\s*\{\s*display:\s*block;\s*height:\s*8px;/,
  );
  assert.match(source, /&::-webkit-scrollbar-track:horizontal\s*\{\s*background:\s*transparent;/);
  assert.match(source, /&::-webkit-scrollbar-thumb:horizontal\s*\{[\s\S]*?background-color:\s*var\(--border-strong\);/);
  assert.match(source, /&::-webkit-scrollbar-thumb:horizontal:hover\s*\{\s*background-color:\s*var\(--text-ph\);/);
  // rc-table measures the body scrollbar once on mount. A visible vertical bar
  // consumes table width and desynchronizes fixed-header cells from the body.
  assert.match(
    source,
    /&::-webkit-scrollbar:vertical\s*\{[\s\S]*?width:\s*0;[\s\S]*?display:\s*none;\s*\}/,
  );
});

test('global scrollbar reset keeps Chromium WebKit-only and Firefox standard branches', () => {
  const theme = fs.readFileSync(path.join(webSrc, 'styles/_theme.scss'), 'utf8');

  // Chromium must not receive `scrollbar-width: none`; it would disable the
  // axis-specific pseudo rules that restore table horizontal scrollbars.
  assert.match(
    theme,
    /\*\s*\{\s*&::-webkit-scrollbar\s*\{\s*display:\s*none;\s*width:\s*0;\s*height:\s*0;/,
  );
  const firefoxBranchIndex = theme.indexOf(
    '@supports (-moz-appearance: none) and (not selector(::-webkit-scrollbar))',
  );
  assert.ok(firefoxBranchIndex >= 0, 'Firefox-only scrollbar reset branch is required');
  const chromiumSource = theme.slice(0, firefoxBranchIndex);
  assert.doesNotMatch(chromiumSource, /scrollbar-width:/);
  assert.match(theme, /@supports \(-moz-appearance: none\) and \(not selector\(::-webkit-scrollbar\)\)[\s\S]*?\*\s*\{\s*scrollbar-width:\s*none;/);
});

test('explicit Antd table scroll configs keep horizontal scrolling enabled', () => {
  // AntD merges ConfigProvider defaults per component, but a local `scroll` object
  // replaces `table.scroll` entirely. Keep `x` local whenever `scroll` is explicit.
  const pagesDir = path.join(webSrc, 'pages');
  const files = fs
    .readdirSync(pagesDir, { recursive: true, withFileTypes: true })
    .filter((entry) => entry.isFile() && entry.name.endsWith('.tsx'))
    .map((entry) => path.join(entry.parentPath ?? entry.path, entry.name));

  assert.ok(files.length > 0);

  for (const file of files) {
    const source = fs.readFileSync(file, 'utf8');
    const scrollMatches = [...source.matchAll(/scroll=\{\{([\s\S]*?)\}\}/g)];

    for (const match of scrollMatches) {
      assert.match(
        match[1],
        /(?:^|[,{\s])x\s*:/,
        `${path.relative(webSrc, file)} explicitly configures scroll without x`,
      );
    }
  }
});
