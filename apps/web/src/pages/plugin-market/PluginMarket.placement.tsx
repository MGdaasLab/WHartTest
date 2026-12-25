/**
 * 插件菜单与挂载位置只读展示卡片（嵌入 PluginMarket 详情抽屉概览页签）。
 *
 * WHTEST-1109：挂载位置由插件清单与服务端装配决定，页面只展示生效值，
 * 不再提供编辑入口——层级 / 菜单形态 / 目标分组 / 菜单名称均为静态文本，
 * 无保存 / 恢复默认等写操作。行文案与取值规则在零依赖叶子 PluginMarket.placementView.ts。
 */
import { Card, Tag } from 'antd';
import type { Language } from '../../host/i18n';
import type { PluginPlacementBundle } from './PluginMarket.types';
import { PLACEMENT_COPY, placementDisplayRows } from './PluginMarket.placementView';

export interface PluginPlacementViewProps {
  pluginId: string;
  pluginName: string;
  placement: PluginPlacementBundle;
  language: Language;
}

export function PluginPlacementView({
  pluginId,
  pluginName,
  placement,
  language,
}: PluginPlacementViewProps) {
  const t = PLACEMENT_COPY[language] ?? PLACEMENT_COPY.zh;
  const rows = placementDisplayRows(placement, pluginName, language);

  return (
    <section className="pmk-section pmk-placement" data-plugin-placement={pluginId}>
      <h4 className="pmk-section-title">
        <span>{t.sectionTitle}</span>
        {placement.override ? <Tag color="processing" className="tag tag--accent">{t.customizedTag}</Tag> : null}
      </h4>

      <Card className="pmk-placement-card">
        {rows.map((row) => (
          <div className="pmk-placement-row" key={row.key}>
            <span className="pmk-placement-label">{row.label}</span>
            <span className="pmk-placement-value">{row.value}</span>
          </div>
        ))}
      </Card>
    </section>
  );
}
