import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));

function readNotificationFile(relPath: string): string {
  return fs.readFileSync(path.join(__dirname, '../src/pages/notifications', relPath), 'utf8');
}

test('notification views use AntD Segmented and keep only the active pane in the flex chain', () => {
  const tsx = readNotificationFile('NotificationsPane.tsx');
  const css = readNotificationFile('NotificationsPane.css');

  assert.ok(tsx.includes("import { Segmented } from 'antd';"));
  assert.ok(tsx.includes('<Segmented<TabKey>'));
  assert.ok(tsx.includes('className="ntf-segmented"'));
  assert.ok(tsx.includes('value={tab}'));
  assert.ok(tsx.includes('onChange={(next) => selectTab(next)}'));
  assert.ok(!tsx.includes('activeKey={tab}'));
  assert.ok(!tsx.includes("className: 'ntf-tabpanel'"));

  const activePane =
    /\.ntf-pane\s*\{[^}]*display:\s*flex;[^}]*flex:\s*1 1 auto;[^}]*min-height:\s*0;\s*\}/;
  assert.match(css, activePane);
  assert.match(css, /\.ntf-segmented\.ant-segmented\s*\{[^}]*align-self:\s*flex-start;[^}]*\}/);
  assert.match(css, /\.ntf--flow > \*\s*\{[^}]*flex:\s*0 0 auto;[^}]*\}/);
  assert.doesNotMatch(css, /\.ntf--flow \.ntf-pane\s*\{\s*display:\s*contents;\s*\}/);
  assert.doesNotMatch(css, /\.ntf-tabs \.ant-tabs-/);
});

test('notification segmented views are wired to the controlled tab key', () => {
  const tsx = readNotificationFile('NotificationsPane.tsx');
  assert.match(tsx, /options=\{TAB_KEYS\.map\(\(key\) => \(\{ value: key, label: copy\.tabs\[key\] \}\)\)\}/);
  assert.match(tsx, /value=\{tab\}/);
  assert.match(tsx, /onChange=\{\(next\) => selectTab\(next\)\}/);
});

test('notification view route replacement keeps the current app route', () => {
  const tsx = readNotificationFile('NotificationsPane.tsx');

  assert.match(
    tsx,
    /const url = `\$\{window\.location\.pathname\}\$\{window\.location\.search\}\$\{next === DEFAULT_TAB \? '' : `#\$\{next\}`\}`/,
  );
  assert.match(tsx, /replaceState\(window\.history\.state,\s*['"]["'],\s*url\)/);
  assert.doesNotMatch(tsx, /replaceState\([^\n]*,\s*['"]["'],\s*['"`]#/);
});
test('notification switches consume AntD instead of a local Notifications.ui control', () => {
  const files = ['ChannelsTab.tsx', 'PolicyTab.tsx', 'ChannelDialog.tsx', 'RuleDialog.tsx'] as const;

  for (const file of files) {
    const tsx = readNotificationFile(file);
    assert.match(
      tsx,
      /import\s*\{[^}]*\bSwitch\b[^}]*\}\s*from\s*['"]antd['"];/,
      `${file} should import AntD Switch`,
    );
    assert.match(tsx, /<Switch/, `${file} should render AntD Switch`);
    assert.doesNotMatch(
      tsx,
      /function\s+Switch|const\s+Switch|role="switch"/,
      `${file} should not define a local Switch`,
    );
  }

  const sharedUi = readNotificationFile('Notifications.ui.tsx');
  assert.doesNotMatch(sharedUi, /\bSwitch\b/, 'Notifications.ui should not own Switch');
});
