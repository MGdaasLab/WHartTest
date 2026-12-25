import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const webSrc = path.resolve(__dirname, '../src');

test('AppShell renders WHartTest sidebar watermark only on platform layer and hides it on project layer', () => {
  const shell = fs.readFileSync(path.join(webSrc, 'host/AppShell.tsx'), 'utf8');
  const footerMatch = shell.match(
    /\{layer === ["']project["'] \? \(([\s\S]*?)\) : \(([\s\S]*?)\)\}\s*<\/aside>/,
  );
  assert.ok(footerMatch, 'Expected layer === "project" ternary inside <aside className="sider">');
  const [, projectBranch, platformBranch] = footerMatch;

  const nodeBackIndex = projectBranch.indexOf('className="layer-back layer-back--icon"');
  const platformBackIndex = projectBranch.indexOf('className="layer-back"', nodeBackIndex + 1);
  assert.ok(nodeBackIndex >= 0, 'Expected the nodes shortcut in the project sidebar footer');
  assert.ok(platformBackIndex > nodeBackIndex, 'Expected the nodes shortcut above the platform return');
  assert.match(projectBranch, /canViewNodes \? \(/);
  assert.match(projectBranch, /<Tooltip title=\{t\.returnToNodes\} placement="right" arrow=\{false\}>/);
  assert.match(projectBranch, /<Tooltip title=\{t\.returnToPlatform\} placement="right" arrow=\{false\}>/);
  assert.doesNotMatch(projectBranch, /\n\s+title=\{t\.returnTo/);
  assert.match(projectBranch, /ROUTE_BY_ID\.nodes\.path/);
  assert.doesNotMatch(projectBranch, /sider-watermark/);

  assert.match(platformBranch, /className="sider-footer sider-footer--watermark"/);
  assert.match(platformBranch, /aria-hidden="true"/);
  assert.match(platformBranch, /className="sider-watermark-logo"/);
  assert.match(platformBranch, /fill="currentColor"/);
  assert.doesNotMatch(platformBranch, /sider-watermark-text|>WHartTest</);
  assert.doesNotMatch(platformBranch, /className="layer-back"/);
});

test('sider watermark CSS uses theme tokens without hardcoded colors or filter hacks', () => {
  const shell = fs.readFileSync(path.join(webSrc, 'host/AppShell.tsx'), 'utf8');
  assert.match(shell, /import ["']\.\/SiderWatermark\.css["'];/);

  const css = fs.readFileSync(path.join(webSrc, 'host/SiderWatermark.css'), 'utf8');
  const cssNoComments = css.replace(/\/\*[\s\S]*?\*\//g, '');

  assert.match(cssNoComments, /\.sider-footer\.sider-footer--watermark/);
  assert.match(cssNoComments, /color:\s*var\(--text-1\)/);
  assert.match(cssNoComments, /pointer-events:\s*none/);
  assert.match(cssNoComments, /max-inline-size:\s*100%/);
  assert.doesNotMatch(cssNoComments, /#[0-9a-fA-F]{3,8}\b/);
  assert.doesNotMatch(cssNoComments, /\brgba?\s*\(/i);
  assert.doesNotMatch(cssNoComments, /\bfilter\s*:/i);
});
