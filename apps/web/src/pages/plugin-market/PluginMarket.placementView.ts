/**
 * 插件菜单与挂载位置的只读展示规则（零依赖叶子，WHTEST-1109）。
 *
 * 挂载位置由插件清单与服务端装配决定，详情抽屉只展示生效值、不提供编辑入口：
 * 行顺序固定为 所属层级 → 菜单形态 → 目标分组（仅归入分组时）→ 菜单名称；
 * 分组名按当前语言取 availableGroups 文案，菜单名缺省回落到插件名。
 */
import type { Language } from '../../host/i18n';
import type { PluginNavScope, PluginPlacementBundle } from './PluginMarket.types';

export interface PlacementCopy {
  sectionTitle: string;
  customizedTag: string;
  scopeLabel: string;
  scopePlatform: string;
  scopeProject: string;
  modeLabel: string;
  modeStandalone: string;
  modeGroup: string;
  groupLabel: string;
  menuLabel: string;
}

export const PLACEMENT_COPY: Record<Language, PlacementCopy> = {
  zh: {
    sectionTitle: '菜单与挂载位置',
    customizedTag: '已自定义',
    scopeLabel: '所属层级',
    scopePlatform: '平台层',
    scopeProject: '项目层',
    modeLabel: '菜单形态',
    modeStandalone: '独立一级菜单',
    modeGroup: '归入分组子菜单',
    groupLabel: '目标分组',
    menuLabel: '菜单名称',
  },
  en: {
    sectionTitle: 'Navigation Placement',
    customizedTag: 'Customized',
    scopeLabel: 'Layer scope',
    scopePlatform: 'Platform',
    scopeProject: 'Project',
    modeLabel: 'Menu style',
    modeStandalone: 'Standalone top-level',
    modeGroup: 'Group submenu',
    groupLabel: 'Target group',
    menuLabel: 'Menu name',
  },
};

export interface PlacementDisplayRow {
  key: 'scope' | 'mode' | 'group' | 'menu';
  label: string;
  value: string;
}

export function defaultGroupFor(
  scope: PluginNavScope,
  groups: PluginPlacementBundle['availableGroups'],
): string {
  const list = scope === 'project' ? groups.project : groups.platform;
  return list[0]?.key ?? (scope === 'project' ? 'project-plugins' : 'plugins');
}

export function placementDisplayRows(
  placement: PluginPlacementBundle,
  pluginName: string,
  language: Language,
): PlacementDisplayRow[] {
  const t = PLACEMENT_COPY[language] ?? PLACEMENT_COPY.zh;
  const eff = placement.effective;
  const rows: PlacementDisplayRow[] = [
    {
      key: 'scope',
      label: t.scopeLabel,
      value: eff.scope === 'project' ? t.scopeProject : t.scopePlatform,
    },
    {
      key: 'mode',
      label: t.modeLabel,
      value: eff.mode === 'group' ? t.modeGroup : t.modeStandalone,
    },
  ];
  if (eff.mode === 'group') {
    const options =
      eff.scope === 'project' ? placement.availableGroups.project : placement.availableGroups.platform;
    const groupKey = eff.groupKey || defaultGroupFor(eff.scope, placement.availableGroups);
    const option = options.find((group) => group.key === groupKey);
    rows.push({
      key: 'group',
      label: t.groupLabel,
      value: option ? (language === 'en' ? option.labelEn : option.labelZh) : groupKey,
    });
  }
  rows.push({ key: 'menu', label: t.menuLabel, value: eff.label?.trim() || pluginName });
  return rows;
}
