/**
 * 字号 / 文字颜色规范令牌层钉住（t-917）。
 * 唯一标准：根目录 AntDesign.md。
 * 本卡只落令牌层，不改组件样式；组件侧 --text-1..5 的切换属后续分批合规。
 *
 * 钉住内容：
 * 1. _theme.scss 浅色 --text-1..5/ph 六枚与 AntDesign.md 一.3 逐值一致（防止漂移）；
 * 2. _theme.scss 深色 --text-1..5 覆盖与 --text-ph 深色档与 AntDesign.md 一.3 逐值一致；
 * 3. 全局字体栈 --font-ui（← --apple-font-ui）与 AntDesign.md 一.1 逐字一致；
 * 4. antd 令牌层 theme/theme.json 的 colorTextBase 浅 / 深两档与 --text-1 同值（ConfigProvider 与 CSS 变量同源）；
 * 5. AntDesign.md 规范条目完整，且 apps/web/scripts/typography-audit.mjs 可正常输出四项普查表。
 */
import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const webRoot = path.resolve(__dirname, '..');
const repoRoot = path.resolve(webRoot, '../..');
const themeScss = fs.readFileSync(path.join(webRoot, 'src/styles/_theme.scss'), 'utf8');
const specDoc = fs.readFileSync(path.join(repoRoot, 'AntDesign.md'), 'utf8');
const themeJson = JSON.parse(fs.readFileSync(path.join(webRoot, 'src/theme/theme.json'), 'utf8')) as {
  light: { token: Record<string, string> };
  dark: { token: Record<string, string> };
};

/** 规范 §3 文字颜色令牌（小写归一后比对）。 */
const SPEC_TEXT: Record<string, { light: string; dark: string }> = {
  '--text-1': { light: '#1d2129', dark: '#e9eaed' },
  '--text-2': { light: '#4e5969', dark: '#c2c6cd' },
  '--text-3': { light: '#444444', dark: '#d4d7dd' },
  '--text-4': { light: '#888888', dark: '#9aa0ab' },
  '--text-5': { light: '#86909c', dark: '#8a909b' },
  '--text-ph': { light: '#a9aeb8', dark: '#6e7480' },
};

/** 主题块切分：dark 块从 &[data-theme="dark"] 起到文件尾（浅色块在其之前）。 */
const darkAt = themeScss.indexOf('&[data-theme="dark"]');
assert.ok(darkAt > 0, '_theme.scss must contain the dark theme block');
const lightBlock = themeScss.slice(0, darkAt);
const darkBlock = themeScss.slice(darkAt);

function tokenValues(block: string, token: string): string[] {
  const re = new RegExp(token.replace(/-/g, '\-') + '\s*:\s*([^;]+);', 'g');
  return [...block.matchAll(re)].map((m) => m[1].trim().toLowerCase());
}

test('浅色 --text-1..5/ph 与规范 §3 逐值一致（现状即一致，钉住防漂移）', () => {
  for (const [token, spec] of Object.entries(SPEC_TEXT)) {
    const values = tokenValues(lightBlock, token);
    assert.ok(values.length >= 1, token + ' must exist in the light block');
    assert.equal(values[0], spec.light, token + ' light value must match TYPOGRAPHY-SPEC §3');
  }
});

test('深色 --text-1..5 覆盖与 --text-ph 深色档与规范 §3 逐值一致（t-917 补齐）', () => {
  for (const [token, spec] of Object.entries(SPEC_TEXT)) {
    const values = tokenValues(darkBlock, token);
    assert.ok(values.length >= 1, token + ' must have a dark override in _theme.scss');
    assert.equal(values[values.length - 1], spec.dark, token + ' dark value must match TYPOGRAPHY-SPEC §3');
  }
});

test('全局字体栈 --font-ui 与规范 §1 逐字一致', () => {
  const stack = themeScss.match(/--apple-font-ui:\s*([\s\S]*?);/);
  assert.ok(stack, '--apple-font-ui must be defined');
  const normalized = stack[1].replace(/\s+/g, ' ').trim();
  assert.equal(
    normalized,
    '"Source Han Sans CN", "Noto Sans SC", "PingFang SC", "Microsoft YaHei", sans-serif',
  );
  assert.match(themeScss, /--font-ui:\s*var\(--apple-font-ui\);/);
});

test('antd 令牌层 theme.json 与 CSS 变量同源：colorTextBase 浅/深 = --text-1 浅/深', () => {
  assert.equal(themeJson.light.token.colorTextBase.toLowerCase(), SPEC_TEXT['--text-1'].light);
  assert.equal(themeJson.dark.token.colorTextBase.toLowerCase(), SPEC_TEXT['--text-1'].dark);
});

test('AntDesign.md 令牌表完整且存量普查脚本可正常执行', () => {
  for (const [token, spec] of Object.entries(SPEC_TEXT)) {
    assert.ok(specDoc.includes(token), 'AntDesign.md must document ' + token);
    assert.ok(specDoc.toLowerCase().includes(spec.light), 'AntDesign.md must document light value for ' + token);
    assert.ok(specDoc.toLowerCase().includes(spec.dark), 'AntDesign.md must document dark value for ' + token);
  }
  const scriptPath = path.join(webRoot, 'scripts/typography-audit.mjs');
  assert.ok(fs.existsSync(scriptPath), 'typography-audit.mjs must exist');
  const output = execFileSync(process.execPath, [scriptPath], { cwd: repoRoot, encoding: 'utf8' });
  for (const heading of ['### A. 字号普查', '### B. 文字颜色令牌使用普查', '### C. 组件代码字面色值普查', '### D. 全局字体栈比对']) {
    assert.ok(output.includes(heading), 'audit output must contain ' + heading);
  }
});
