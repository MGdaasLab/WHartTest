/**
 * Antd 主题配置回归：theme.json 保留 light / dark 双档完整配置（原始结构），
 * 避免浅色兜底被压平、深色档丢失导致暗色模式 antd 组件白底深字（回归修复：压平已回滚）。
 */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const webSrc = path.resolve(__dirname, '../src');
const themeConfig = JSON.parse(
  fs.readFileSync(path.join(webSrc, 'theme/theme.json'), 'utf8'),
) as Record<string, unknown>;

test('theme.json keeps light/dark presets with full token and component overrides', () => {
  assert.deepEqual(Object.keys(themeConfig), ['light', 'dark']);

  const config = themeConfig as {
    light: {
      token: Record<string, unknown>;
      components: Record<string, unknown>;
    };
    dark: {
      token: Record<string, unknown>;
      components: Record<string, unknown>;
    };
  };
  assert.ok(
    config.light.components && typeof config.light.components === 'object',
    'light components must be an object',
  );
  assert.ok(
    config.dark.components && typeof config.dark.components === 'object',
    'dark components must be an object',
  );
  assert.equal(config.light.token.colorPrimary, '#00aaf7');
  assert.equal(config.light.token.colorPrimaryHover, '#00a0e9');
  assert.equal(config.light.token.colorPrimaryActive, '#0090dc');
  assert.equal(config.light.token.fontWeightStrong, 500);
  assert.deepEqual(config.light.components.Alert, { containerBorderRadius: 6 });

  assert.equal(config.dark.token.colorTextBase, '#e9eaed');
  assert.equal(config.dark.token.colorBgBase, '#111215');
  assert.equal(config.dark.token.colorBorder, '#25272e');
  assert.equal(config.dark.token.fontWeightStrong, 500);
  assert.deepEqual(
    Object.keys(config.light.components).filter((name) => !(name in config.dark.components)),
    [],
    'every light component override must have a dark override',
  );
  assert.deepEqual(config.dark.components.Alert, { containerBorderRadius: 6 });
  assert.deepEqual(config.dark.components.DatePicker, {
    colorBorder: 'rgb(37,39,46)',
    activeBorderColor: 'rgb(0,170,247)',
    colorBorderDisabled: 'rgb(37,39,46)',
  });
});

/**
 * 深色派生面统一：antd 暗色算法会从 colorBgBase 派生 layout / container / elevated / spotlight，
 * 深色基面自带轻微冷色相，派生时会被逐级放大成蓝紫面，与 _theme.scss 的曜石炭黑中性阶梯脱节。
 * 深色档必须把这四个派生面钉回中性曜石黑阶梯（#0b0c0e / #111215 / #17181d / #1e2026），
 * 宿主与全部插件 / 脚手架副本一起钉死防漂移。
 */
const DARK_DERIVED_BG_PINS: Record<string, string> = {
  colorBgLayout: '#0b0c0e',
  colorBgContainer: '#111215',
  colorBgElevated: '#17181d',
  colorBgSpotlight: '#1e2026',
};

const THEME_JSON_COPIES = [
  'apps/web/src/theme/theme.json',
  ...['api-testing', 'requirements', 'test-cases', 'ui-automation', 'voice-input'].map(
    (name) => `bundled-plugins/${name}/frontend/src/theme/theme.json`,
  ),
  'plugin-devkit/frontend-scaffold/src/theme/theme.json',
  'plugin-devkit/create-plugin/templates/frontend/src/theme/theme.json',
];

test('dark derived backgrounds stay pinned to the neutral ramp across host and all plugin copies', () => {
  const repoRoot = path.resolve(__dirname, '../../..');
  for (const rel of THEME_JSON_COPIES) {
    const config = JSON.parse(fs.readFileSync(path.join(repoRoot, rel), 'utf8')) as {
      dark?: { token?: Record<string, unknown> };
    };
    const token = config.dark?.token ?? {};
    for (const [key, value] of Object.entries(DARK_DERIVED_BG_PINS)) {
      assert.equal(
        token[key],
        value,
        `${rel} dark.${key} must pin to the neutral ramp (${value})`,
      );
    }
  }
});

test('sorted table columns keep transparent body and regular header background (indicator arrow only)', () => {
  const repoRoot = path.resolve(__dirname, '../../..');
  for (const rel of THEME_JSON_COPIES) {
    const config = JSON.parse(fs.readFileSync(path.join(repoRoot, rel), 'utf8')) as {
      light?: { components?: { Table?: Record<string, unknown> } };
      dark?: { components?: { Table?: Record<string, unknown> } };
    };
    for (const mode of ['light', 'dark'] as const) {
      const tbl = config[mode]?.components?.Table ?? {};
      assert.equal(tbl.bodySortBg, 'transparent', `${rel} ${mode}.Table.bodySortBg`);
      assert.equal(
        tbl.headerSortActiveBg,
        tbl.headerBg,
        `${rel} ${mode}.Table.headerSortActiveBg must match headerBg`,
      );
      assert.equal(
        tbl.fixedHeaderSortActiveBg,
        tbl.headerBg,
        `${rel} ${mode}.Table.fixedHeaderSortActiveBg must match headerBg`,
      );
    }
  }
});
