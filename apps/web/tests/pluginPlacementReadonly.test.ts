/**
 * WHTEST-1109 回归：插件挂载位置只读展示，去掉编辑。
 *
 * 锁住三件事：展示行只取生效值（层级 / 菜单形态 / 目标分组 / 菜单名称），分组名按语言
 * 取 availableGroups 文案、菜单名缺省回落插件名；详情抽屉的挂载位置卡片不再渲染任何
 * 编辑控件（button / select / input），接口层也不再保留 placement 写入口；
 * 中英文案键对称。
 */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import {
  PLACEMENT_COPY,
  placementDisplayRows,
} from '../src/pages/plugin-market/PluginMarket.placementView.ts';
import type {
  PluginNavPlacementConfig,
  PluginPlacementBundle,
} from '../src/pages/plugin-market/PluginMarket.types.ts';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const marketDir = path.resolve(__dirname, '../src/pages/plugin-market');

function bundle(
  effective: Partial<PluginNavPlacementConfig> = {},
  override = false,
): PluginPlacementBundle {
  const eff: PluginNavPlacementConfig = {
    scope: 'platform',
    mode: 'standalone',
    groupKey: '',
    ...effective,
  };
  return {
    pluginId: 'com.acme.probe',
    defaultPlacement: { scope: 'platform', mode: 'standalone', groupKey: '' },
    override: override ? { ...eff, updatedBy: 'u1', updatedAt: '2026-12-01T00:00:00Z' } : null,
    effective: eff,
    availableGroups: {
      platform: [
        { key: 'plugins', labelZh: '插件', labelEn: 'Plugins' },
        { key: 'system', labelZh: '系统管理', labelEn: 'System' },
      ],
      project: [
        { key: 'project-plugins', labelZh: '插件', labelEn: 'Plugins' },
        { key: 'project-config', labelZh: '项目配置', labelEn: 'Project config' },
      ],
    },
  };
}

test('WHTEST-1109: standalone placement shows scope/mode/menu rows, no group row, menu falls back to plugin name', () => {
  const rows = placementDisplayRows(bundle(), 'UI 自动化', 'zh');
  assert.deepEqual(
    rows.map((row) => row.key),
    ['scope', 'mode', 'menu'],
  );
  assert.deepEqual(
    rows.map((row) => row.value),
    ['平台层', '独立一级菜单', 'UI 自动化'],
  );
});

test('WHTEST-1109: group placement resolves group label per language and trims custom menu label', () => {
  const placement = bundle({
    scope: 'project',
    mode: 'group',
    groupKey: 'project-config',
    label: '  用例中心  ',
  });
  const zh = placementDisplayRows(placement, 'UI 自动化', 'zh');
  assert.deepEqual(
    zh.map((row) => row.key),
    ['scope', 'mode', 'group', 'menu'],
  );
  assert.deepEqual(
    zh.map((row) => row.value),
    ['项目层', '归入分组子菜单', '项目配置', '用例中心'],
  );
  const en = placementDisplayRows(placement, 'UI Automation', 'en');
  assert.deepEqual(
    en.map((row) => row.value),
    ['Project', 'Group submenu', 'Project config', '用例中心'],
  );
});

test('WHTEST-1109: empty groupKey falls back to the first group of the effective scope', () => {
  const placement = bundle({ scope: 'project', mode: 'group', groupKey: '' });
  const zh = placementDisplayRows(placement, '探针', 'zh');
  assert.equal(zh.find((row) => row.key === 'group')?.value, '插件');
  const en = placementDisplayRows(placement, 'Probe', 'en');
  assert.equal(en.find((row) => row.key === 'group')?.value, 'Plugins');
});

test('WHTEST-1109: zh/en placement copy keys stay symmetric', () => {
  assert.deepEqual(Object.keys(PLACEMENT_COPY.zh).sort(), Object.keys(PLACEMENT_COPY.en).sort());
});

test('WHTEST-1109: placement card renders static text only and the write API is gone', () => {
  const view = fs.readFileSync(path.join(marketDir, 'PluginMarket.placement.tsx'), 'utf8');
  // 只读展示：不允许任何编辑控件与写接口调用残留。
  assert.doesNotMatch(view, /<button|<select|<input|<textarea/);
  assert.doesNotMatch(view, /pluginMarketApi/);
  assert.match(view, /pmk-placement-value/);
  assert.match(view, /placementDisplayRows/);

  const api = fs.readFileSync(path.join(marketDir, 'PluginMarket.api.ts'), 'utf8');
  assert.doesNotMatch(api, /savePlacement|resetPlacement/);

  const drawer = fs.readFileSync(path.join(marketDir, 'PluginMarket.drawer.tsx'), 'utf8');
  assert.match(drawer, /<PluginPlacementView/);
  assert.doesNotMatch(drawer, /onPlacementSaved|PluginPlacementEditor/);

  const page = fs.readFileSync(path.join(marketDir, 'PluginMarketPage.tsx'), 'utf8');
  assert.doesNotMatch(page, /onPlacementSaved/);

  const css = fs.readFileSync(path.join(marketDir, 'PluginMarket.drawer.css'), 'utf8');
  assert.match(css, /\.pmk-placement-value \{/);
  assert.doesNotMatch(css, /\.pmk-placement-actions|\.pmk-placement-control/);
});
