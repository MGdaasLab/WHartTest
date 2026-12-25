import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));

function readSkillsFile(relPath: string): string {
  return fs.readFileSync(path.join(__dirname, '../src/pages/settings/panes/skills', relPath), 'utf8');
}

function assertAntd6TabLayout(css: string, root: string): void {
  const bodyRoot = new RegExp(
    String.raw`\.${root} \.ant-tabs-body-holder,\s*\n\.${root} \.ant-tabs-body\s*\{[^}]*display:\s*flex;[^}]*min-height:\s*0;[^}]*\}`,
  );
  assert.match(css, bodyRoot);

  const activePane = new RegExp(
    String.raw`\.${root} \.ant-tabs-content:not\(\.ant-tabs-content-hidden\)\s*\{[^}]*display:\s*flex;[^}]*min-height:\s*0;[^}]*\}`,
  );
  assert.match(css, activePane);

  const hiddenPane = new RegExp(
    String.raw`\.${root} \.ant-tabs-content-hidden\s*\{\s*display:\s*none;\s*\}`,
  );
  assert.match(css, hiddenPane);

  assert.doesNotMatch(css, new RegExp(String.raw`\.${root} \.ant-tabs-content-holder`));
  assert.doesNotMatch(css, new RegExp(String.raw`\.${root} \.ant-tabs-tabpane`));
}

test('Skills page uses a single active Segmented pane and keeps the drawer in AntD Tabs', () => {
  const css = readSkillsFile('SkillsPane.css');
  const commonCss = fs.readFileSync(path.join(__dirname, '../src/styles/_common.scss'), 'utf8');
  const pane = readSkillsFile('SkillsPane.tsx');
  assert.match(css, /\.skl-seg-row\s*\{[^}]*display:\s*flex;/s);
  assert.match(commonCss, /\.page-panel\s*\{[^}]*display:\s*flex;[^}]*flex-direction:\s*column;[^}]*min-height:\s*0;[^}]*overflow:\s*hidden;/s);
  assert.match(pane, /className="page-panel skl-pane"/);
  assert.match(pane, /className="panel page-panel skl-panel"/);
  assert.doesNotMatch(css, /\.skl-pane\s*\{/);
  assert.doesNotMatch(css, /\.skl-main-tabs/);

  assertAntd6TabLayout(css, 'skl-drawer-tabs');
});

test('Skills page and drawer tabs remain controlled by local state', () => {
  const pane = readSkillsFile('SkillsPane.tsx');
  assert.match(pane, /className="skl-segmented"/);
  assert.match(pane, /value=\{tab\}/);
  assert.match(pane, /onChange=\{\(next\) => setTab\(next\)\}/);
  assert.match(pane, /renderTabContent\(tab\)/);
  assert.doesNotMatch(pane, /skl-main-tabs|activeKey=\{tab\}/);

  const drawer = readSkillsFile('SkillsDetailDrawer.tsx');
  assert.match(drawer, /className="skl-drawer-tabs"/);
  assert.match(drawer, /activeKey=\{tab\}/);
  assert.match(drawer, /onChange=\{\(key\) => setTab\(key as DrawerTab\)\}/);
});
