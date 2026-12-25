import { readFileSync } from 'node:fs';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { describe, expect, it } from 'vitest';

/**
 * 回归（t-1306）：空态操作按钮组必须保留换行能力。0.7.0 前端重写把旧版
 * .at-empty-actions 的 flex-wrap: wrap 丢了，版本上下文三个按钮（新建接口 /
 * 导入接口 / 从其他版本复制）在 280–340px 的接口侧栏里放不下又不换行，
 * 整行溢出并被卡片 overflow:hidden 裁切。jsdom 不做布局，这里锁定规则本身。
 */
describe('EmptyData actions layout', () => {
  const css = readFileSync(resolve(dirname(fileURLToPath(import.meta.url)), 'EmptyData.css'), 'utf8');
  const rule = css.match(/\.empty-data__actions\s*\{[^}]*\}/);

  it('keeps .empty-data__actions rule defined', () => {
    expect(rule).not.toBeNull();
  });

  it('keeps flex-wrap so three buttons wrap inside the side card instead of overflowing', () => {
    expect(rule?.[0]).toContain('flex-wrap: wrap');
  });

  it('keeps the centered layout of the online (pre-rewrite) visual', () => {
    expect(rule?.[0]).toContain('justify-content: center');
  });
});
