import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import * as ts from 'typescript';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const webSrc = path.resolve(__dirname, '../src');

function walkTsx(dir: string, files: string[] = []): string[] {
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    const filePath = path.join(dir, entry.name);
    if (entry.isDirectory()) walkTsx(filePath, files);
    else if (entry.isFile() && entry.name.endsWith('.tsx')) files.push(filePath);
  }
  return files;
}

function attrText(node: ts.JsxOpeningElement | ts.JsxSelfClosingElement, name: string): string {
  const attr = node.attributes.properties.find(
    (item): item is ts.JsxAttribute => ts.isJsxAttribute(item) && item.name.getText() === name,
  );
  return attr?.initializer?.getText() ?? '';
}

test('Lucide icons use the AppIcon wrapper contract', () => {
  const icon = fs.readFileSync(path.join(webSrc, 'components/icon/AppIcon.tsx'), 'utf8');
  assert.match(icon, /from 'lucide-react'/);
  assert.match(icon, /size = 16/);
  assert.match(icon, /strokeWidth=\{1\.5\}/);
  assert.match(icon, /aria-hidden="true"/);
  assert.match(icon, /focusable=\{false\}/);
});

test('ordinary search inputs use the user-management prefix icon', () => {
  const failures: string[] = [];

  for (const file of walkTsx(webSrc)) {
    const relative = path.relative(webSrc, file).replaceAll(path.sep, '/');
    // The command palette is a global trigger with its own external icon, not a page search input.
    if (relative === 'host/CommandPalette.tsx') continue;

    const source = fs.readFileSync(file, 'utf8');
    const sourceFile = ts.createSourceFile(
      file,
      source,
      ts.ScriptTarget.Latest,
      true,
      ts.ScriptKind.TSX,
    );

    const visit = (node: ts.Node): void => {
      if (ts.isJsxOpeningElement(node) || ts.isJsxSelfClosingElement(node)) {
        const tagName = node.tagName.getText(sourceFile);
        const type = attrText(node, 'type');
        const placeholder = attrText(node, 'placeholder');
        const ariaLabel = attrText(node, 'aria-label');
        const isSearchInput =
          (tagName === 'Input' || tagName === 'Input.Search') &&
          (type.replace(/['"`]/g, '') === 'search' ||
            /search|filter|keyword/i.test(`${placeholder} ${ariaLabel}`));

        if (isSearchInput) {
          const prefix = attrText(node, 'prefix');
          const hasContract =
            prefix.includes('<Search') && prefix.includes('size={15}') && prefix.includes('var(--text-ph)') && !prefix.includes('SearchOutlined');
          if (!hasContract) {
            const line = sourceFile.getLineAndCharacterOfPosition(node.getStart(sourceFile)).line + 1;
            failures.push(`${relative}:${line}`);
          }
        }
      }
      ts.forEachChild(node, visit);
    };
    visit(sourceFile);
  }

  assert.deepEqual(failures, [], 'Search inputs must use lucide-react Search (size 15) with --text-ph');
});

test('选中 / 完成态对号统一走共享 AppCheckMark，不在业务里另写字符或 SVG', () => {
  const shared = fs.readFileSync(path.join(webSrc, 'components/icon/AppCheckMark.tsx'), 'utf8');
  assert.match(shared, /from 'lucide-react'/);
  assert.match(shared, /strokeWidth=\{2\.2\}/);
  assert.match(shared, /aria-hidden="true"/);
  const targets: ReadonlyArray<[string, RegExp]> = [
    ['pages/chat/ChatPage.sessions.tsx', /<AppCheckMark \/>/],
    ['pages/chat/ChatApprovalPolicyPicker.tsx', /<AppCheckMark \/>/],
    ['pages/chat/ChatConfigPopover.tsx', /<AppCheckMark \/>/],
    ['pages/chat/ChatComposerAddMenu.tsx', /<AppCheckMark \/>/],
    ['pages/chat/ChatNodePicker.tsx', /<AppCheckMark \/>/],
    ['pages/settings/panes/models/ModelConfigLevelPicker.tsx', /<AppCheckMark /],
    ['host/onboarding/OnboardingHubDialog.tsx', /<AppCheckMark /],
    ['pages/nodes/ConnectNodeDialog.tsx', /<AppCheckMark /],
    ['pages/project/overview/OverviewPage.tsx', /<AppCheckMark /],
    ['pages/project/overview/quality-board/QualityBoard.tsx', /<AppCheckMark /],
    ['pages/chat/ChatPage.messages.tsx', /<AppCheckMark \/>/],
    ['host/quickchat/QuickChatWidget.messages.tsx', /<AppCheckMark \/>/],
  ];
  for (const [relative, pattern] of targets) {
    const source = fs.readFileSync(path.join(webSrc, relative), 'utf8');
    assert.match(source, /from '(?:.*\/)?components'/, `${relative} must import AppCheckMark from shared components`);
    assert.match(source, pattern, `${relative} must render AppCheckMark`);
    assert.doesNotMatch(source, /✓/, `${relative} must not use a text tick`);
  }
  const sessions = fs.readFileSync(path.join(webSrc, 'pages/chat/ChatPage.sessions.tsx'), 'utf8');
  assert.doesNotMatch(sessions, /✓/, 'session view options must not use a text tick');
});
