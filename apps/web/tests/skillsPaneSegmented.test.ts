import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));

function readSkillsFile(relPath: string): string {
  return fs.readFileSync(path.join(__dirname, '../src/pages/settings/panes/skills', relPath), 'utf8');
}

test('skills page view tabs use the project management Segmented pattern', () => {
  const pane = readSkillsFile('SkillsPane.tsx');
  const css = readSkillsFile('SkillsPane.css');
  const copy = readSkillsFile('Skills.copy.ts');
  // 计数徽标的样式统一在全局 .segmented-count（styles/_common.scss），模块前缀类只是挂钩防丢。
  const common = fs.readFileSync(path.join(__dirname, '../src/styles/_common.scss'), 'utf8');

  assert.ok(pane.includes('<Segmented<TabKey>'));
  assert.ok(pane.includes('className="skl-segmented"'));
  assert.ok(pane.includes('value={tab}'));
  assert.ok(pane.includes('className="segmented-count skl-seg-cnt"'));
  assert.ok(pane.includes('onChange={(next) => setTab(next)}'));
  assert.ok(!pane.includes('<Tabs'));

  assert.match(css, /\.skl-seg-row\s*\{[^}]*display:\s*flex;[^}]*\}/);
  assert.match(css, /\.skl-seg-row \.skl-segmented\.ant-segmented\s*\{[^}]*align-self:\s*flex-start;[^}]*\}/);
  assert.match(common, /\.segmented-count\s*\{[^}]*font-variant-numeric:\s*tabular-nums;[^}]*\}/);
  assert.ok(!css.includes('.skl-main-tabs'));

  assert.ok(copy.includes('tabInstalled: string;'));
  assert.ok(copy.includes('tabStore: string;'));
});
