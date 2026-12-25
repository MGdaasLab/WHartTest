/**
 * API 密钥签发态的遮罩点击保护：明文只显示这一次，误触遮罩关掉就再也拿不到。
 * 接线事实：ApiKeyCreateDialog 在已签发态传 closeOnBackdrop={!issued}；AppDialog 基于
 * Ant Design Modal：mask.closable 只控制遮罩轻关闭，keyboard={!busy} 保留 Esc；busy 始终优先。真实交互在浏览器冒烟里验，这里锁静态接线。
 */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const webSrc = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../src');

test('AppDialog: closeOnBackdrop={false} keeps Esc and blocks only the mask light-dismiss path', () => {
  const appDialog = fs.readFileSync(path.join(webSrc, 'host/AppDialog.tsx'), 'utf8');

  assert.match(appDialog, /closeOnBackdrop\?: boolean/);
  assert.match(appDialog, /closeOnBackdrop = true/);
  // busy 最优先：提交中遮罩、Esc 与右上角关闭都不许关。
  assert.match(appDialog, /mask=\{\{ closable: !busy && closeOnBackdrop \}\}/);
  assert.match(appDialog, /keyboard=\{!busy\}/);
  // WHTEST-1430：右上角关闭随 dev_ui antd 化为 Button（lucide X），busy 门控不变。
  assert.match(appDialog, /<Button\s+aria-label=\{t\.close\}\s+title=\{t\.close\}\s+disabled=\{busy\}\s+onClick=\{requestClose\}\s+variant="text"\s*>\s*<X size=\{20\} \/>/);
  // closeOnBackdrop=false 只禁遮罩；Esc 仍由 keyboard 控制。
  assert.match(appDialog, /onCancel=\{requestClose\}/);
  // Ant Design Modal 在关闭后卸载内容并归还焦点；无需旧原生 closedby 兜底状态。
  assert.match(appDialog, /destroyOnHidden/);
  assert.match(appDialog, /afterOpenChange=\{\(nextOpen\) => \{/);
  assert.match(appDialog, /window\.requestAnimationFrame\(focusInitialControl\)/);
});

test('ApiKeyCreateDialog blocks backdrop dismiss only while the one-time token is on screen', () => {

  const dialogs = fs.readFileSync(
    path.join(webSrc, 'pages/settings/panes/apikeys/ApiKeyDialogs.tsx'),
    'utf8',
  );

  assert.match(dialogs, /busy=\{busy\}\s+closeOnBackdrop=\{!issued\}/);
  // 撤销确认可以重来，保持默认的遮罩关闭。
  const revoke = dialogs.slice(dialogs.indexOf('function ApikeyConfirmDialog'));
  assert.doesNotMatch(revoke, /closeOnBackdrop/);
});
