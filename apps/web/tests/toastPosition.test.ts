/**
 * WHTEST-818 回归：全局提示统一使用 Ant Design Message。
 *
 * Message 由 AntdProvider 内的 AntdApp 提供上下文，可以吃到 ConfigProvider 的主题；
 * 位置保持在顶栏（--header-h，dev_ui 路线 42px）之下 16px 间距，并兼容宿主 useToasts 的 dismiss key。
 */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const webSrc = path.resolve(__dirname, '../src');

function sourceFiles(dir: string, extensions: readonly string[]): string[] {
  const out: string[] = [];
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) out.push(...sourceFiles(full, extensions));
    else if (extensions.some((extension) => entry.name.endsWith(extension))) out.push(full);
  }
  return out;
}

function cssFiles(dir: string): string[] {
  return sourceFiles(dir, ['.css']);
}

test('WHTEST-818: global toasts use Ant Design Message below the topbar (--header-h, 42px on the dev_ui route)', () => {
  const provider = fs.readFileSync(path.join(webSrc, 'host/AntdProvider.tsx'), 'utf8');
  const toast = fs.readFileSync(path.join(webSrc, 'host/Toast.tsx'), 'utf8');

  assert.ok(
    provider.includes(
      "<AntdApp component={false} message={{ top: 'calc(var(--header-h, 42px) + 16px)' }}>",
    ),
  );
  assert.match(toast, /AntdApp.useApp()/);
  assert.ok(toast.includes('message.open({'));
  assert.ok(toast.includes('key: id'));
  assert.ok(toast.includes('duration: ttlMs / 1000'));
  assert.ok(toast.includes("type: tone === 'danger' ? 'error' : tone"));
  assert.ok(toast.includes('message.destroy(id)'));

  const legacyToastCss = cssFiles(webSrc).filter((file) => {
    const css = fs.readFileSync(file, 'utf8');
    return (
      css.includes('.toast-host {') ||
      css.includes('.toast {') ||
      css.includes('@keyframes toast-in')
    );
  });
  assert.deepEqual(legacyToastCss, []);
});

test('Ant Design Button labels never insert a space between two Chinese characters', () => {
  const provider = fs.readFileSync(path.join(webSrc, 'host/AntdProvider.tsx'), 'utf8');
  assert.ok(provider.includes('button={{ autoInsertSpace: false }}'));

  const perButtonOverrides = sourceFiles(webSrc, ['.tsx', '.ts']).filter((file) =>
    fs.readFileSync(file, 'utf8').includes('autoInsertSpace={false}'),
  );
  assert.deepEqual(perButtonOverrides, []);
});
