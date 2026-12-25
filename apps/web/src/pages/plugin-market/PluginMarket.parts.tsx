/** 插件市场的页头、工具条、批量条与卡片网格（纯展示组件）。 */
import { useTheme } from "../../host/ThemeProvider";
import { marketCopy } from "./PluginMarket.i18n";
import {
  formatInstalls,
  kindLabel,
  monogram,
  resolvePluginStatus,
  statusColor,
  statusTone,
  tintOf,
  trustLabel,
  type KindFilter,
  type MarketPlugin,
  type MarketView,
  type PluginToggleDirection,
  type SortBy,
} from "./PluginMarket.types";

import { Button, Card, Checkbox, Input, Segmented, Select, Spin, Switch, Tag } from "antd";
import { ListChecks, RefreshCcw, Search, Upload } from 'lucide-react';

export function MarketHead({
  canInstall,
  canBulk,
  refreshing,
  onRefresh,
  onInstallOffline,
  bulkMode,
  onToggleBulk,
}: {
  /** 安装（plugin.install）持有者才出「从文件安装」。 */
  canInstall: boolean;
  /** 任一写能力持有者可进批量处理。 */
  canBulk: boolean;
  refreshing: boolean;
  onRefresh: () => void;
  onInstallOffline: () => void;
  bulkMode: boolean;
  onToggleBulk: () => void;
}) {
  const { language } = useTheme();
  const t = marketCopy(language);
  return (
    <header className="page-head">
      <div>
        <h1 className="page-title">{t.pageTitle}</h1>
      </div>
      <div className="page-actions">
        <Button
          htmlType="button"
          onClick={onRefresh}
          disabled={refreshing}
        >
          <RefreshCcw size={15} /> {refreshing ? t.refreshing : t.refresh}
        </Button>
        {canBulk ? (
          <Button
            className={`pmk-bulk-toggle${bulkMode ? " is-active" : ""}`}
            htmlType="button"
            aria-pressed={bulkMode}
            onClick={onToggleBulk}
          >
            <ListChecks size={15} />
            {t.bulkManage}
          </Button>
        ) : null}
        {canInstall ? (
          <Button
            htmlType="button"
            data-onboarding="plugin-install-file"
            onClick={onInstallOffline}
            type="primary"
          >
            <Upload size={15} /> {t.installFromFile}
          </Button>
        ) : null}
      </div>
    </header>
  );
}

export interface ToolbarProps {
  view: MarketView;
  kind: KindFilter;
  keyword: string;
  sortBy: SortBy;
  total: number;
  counts: { market: number; installed: number; updatable: number };
  /** 批量处理模式下的「全选当前」入口（WHTEST-1028/1489）：仅可批量处理者可见，选中范围 = 当前筛选结果。 */
  bulkMode: boolean;
  canBulk: boolean;
  allSelected: boolean;
  onToggleAll: () => void;
  onView: (view: MarketView) => void;
  onKind: (kind: KindFilter) => void;
  onKeyword: (keyword: string) => void;
  onSort: (sort: SortBy) => void;
}

export function MarketToolbar({
  view,
  kind,
  keyword,
  sortBy,
  total,
  counts,
  bulkMode,
  canBulk,
  allSelected,
  onToggleAll,
  onView,
  onKind,
  onKeyword,
  onSort,
}: ToolbarProps) {
  const { language } = useTheme();
  const t = marketCopy(language);
  const viewItems: Array<{ value: MarketView; label: string }> = [
    { value: "market", label: t.views.market },
    { value: "installed", label: t.views.installed },
    { value: "updates", label: t.views.updates },
  ];
  const viewCount: Record<MarketView, number> = {
    market: counts.market,
    installed: counts.installed,
    updates: counts.updatable,
  };
  const kindItems: KindFilter[] = ["all", "functional", "integration"];
  return (
    <>
      <div className="pmk-tabs-row">
        <Segmented<MarketView>
          className="pmk-segmented"
          aria-label={t.pageTitle}
          value={view}
          options={viewItems.map((item) => ({
            value: item.value,
            label: (
              <>
                <span>{item.label}</span>
                <span className="segmented-count pmk-seg-cnt">{viewCount[item.value]}</span>
              </>
            ),
          }))}
          onChange={(next) => onView(next)}
        />
        <div className="pmk-tabs-meta">
          {canBulk && bulkMode ? (
            <label className="checkbox pmk-select-all">
              <Checkbox
                checked={allSelected}
                disabled={total === 0}
                onChange={onToggleAll}
                aria-label={t.selectAll}
              />
              {t.selectAll}
            </label>
          ) : null}
        </div>
      </div>

      <div className="pmk-toolbar">
        <div className="pmk-chips" role="group" aria-label={t.kindAria}>
          {kindItems.map((value) => (
            <Button
              key={value}
              htmlType="button"
              className={`pmk-chip${kind === value ? " active" : ""}`}
              aria-pressed={kind === value}
              onClick={() => onKind(value)}
            >
              {t.kinds[value]}
            </Button>
          ))}
        </div>
        <div className="pmk-ctrls">
          <Input
            className="input pmk-search"
            type="search"
            prefix={<Search size={15} style={{ color: "var(--text-ph)" }} />}
            value={keyword}
            placeholder={t.searchPlaceholder}
            aria-label={t.searchAria}
            onChange={(event) => onKeyword(event.target.value)}
          />
          <div className="pmk-sort">
            <Select
              className="select"
              value={sortBy}
              aria-label={t.sortAria}
              onChange={(value) => onSort(value as SortBy)}
            >
              <Select.Option value="recommend">
                {t.sortOptions.recommend}
              </Select.Option>
              <Select.Option value="installs">
                {t.sortOptions.installs}
              </Select.Option>
              <Select.Option value="rating">
                {t.sortOptions.rating}
              </Select.Option>
            </Select>
          </div>
        </div>
      </div>
    </>
  );
}

export function BatchBar({
  items,
  canEdit,
  canDelete,
  onAction,
  onClear,
}: {
  items: MarketPlugin[];
  /** 批量启用 / 停用按 plugin.edit 显隐。 */
  canEdit: boolean;
  /** 批量卸载按 plugin.delete 显隐。 */
  canDelete: boolean;
  onAction: (action: 'enable' | 'disable' | 'uninstall') => void;
  onClear: () => void;
}) {
  const { language } = useTheme();
  const t = marketCopy(language);
  const installed = items.filter((item) => item.installed);
  const canEnable = installed.some((item) => !item.enabled);
  const canDisable = installed.some((item) => item.enabled);
  const removable = installed.filter((item) => item.canUninstall !== false);
  return (
    <div className="pmk-batchbar" role="group" aria-label={t.batchAria}>
      <span className="pmk-batch-count">
        <b>{t.batchSelected(items.length)}</b>
      </span>
      <span className="pmk-batch-spacer" />
      {canEdit ? (
        <Button
          className="btn btn-sm"
          htmlType="button"
          disabled={!canEnable}
          onClick={() => onAction('enable')}
          size="small"
        >
          {t.batchEnable}
        </Button>
      ) : null}
      {canEdit ? (
        <Button
          className="btn btn-sm"
          htmlType="button"
          disabled={!canDisable}
          onClick={() => onAction('disable')}
          size="small"
        >
          {t.batchDisable}
        </Button>
      ) : null}
      {canDelete ? (
        <Button
          className="btn btn-sm btn-danger"
          htmlType="button"
          disabled={removable.length === 0}
          onClick={() => onAction('uninstall')}
          danger
          size="small"
        >
          {t.batchUninstall}
        </Button>
      ) : null}
      <Button
        className="btn btn-sm btn-ghost"
        htmlType="button"
        onClick={onClear}
        type="text"
        size="small"
      >
        {t.batchClear}
      </Button>
    </div>
  );
}

function cardMeta(item: MarketPlugin, language: "zh" | "en"): string {
  const t = marketCopy(language);
  const parts: string[] = [];
  if (item.installed) {
    parts.push(
      item.hasUpdate
        ? `v${item.version} → v${item.latest}`
        : `v${item.version}`,
    );
  } else {
    parts.push(item.pending ? `v${item.version}` : t.latestPrefix(item.latest));
  }
  parts.push(trustLabel(item.trust, language));
  if (item.rating > 0) parts.push(`★ ${item.rating}`);
  if (item.installs > 0)
    parts.push(t.installsCount(formatInstalls(item.installs)));
  return parts.join(" · ");
}

export function PluginCard({
  item,
  selected,
  busy,
  loading,
  canInstall,
  canEdit,
  canBulk,
  bulkMode,
  onOpen,
  onSelect,
  onToggle,
  onInstall,
}: {
  item: MarketPlugin;
  selected: boolean;
  busy: boolean;
  /** 启停请求都叠加卡片内 loading；多卡并行时各自独立。 */
  loading: boolean;
  /** 未安装插件的「安装」按 plugin.install 显隐。 */
  canInstall: boolean;
  /** 启停开关按 plugin.edit 显隐。 */
  canEdit: boolean;
  canBulk: boolean;
  bulkMode: boolean;
  onOpen: () => void;
  onSelect: (next: boolean) => void;
  onToggle: (next: boolean) => void;
  onInstall: () => void;
}) {
  const { language } = useTheme();
  const t = marketCopy(language);
  const statusCode = resolvePluginStatus(item);
  const tone = statusTone(statusCode);
  const statusText = t.statusNames[statusCode] || item.statusLabel;
  /** 批量模式下点击卡片 = 切换选中（不打开详情），对齐参考原型 bulk-mode 行为。 */
  const activate = () => {
    if (bulkMode) onSelect(!selected);
    else onOpen();
  };
  return (
    <Card
      className={`pmk-card${item.installed && !item.enabled ? " is-off" : ""}${selected ? " is-selected" : ""}${loading ? " is-loading" : ""}`}
      aria-busy={loading || undefined}
      tabIndex={0}
      role="button"
      aria-label={
        bulkMode ? t.selectAria(item.name) : t.viewDetailAria(item.name)
      }
      onClick={activate}
      onKeyDown={(event) => {
        if (event.key === "Enter" || event.key === " ") {
          event.preventDefault();
          activate();
        }
      }}
    >
      {loading ? (
        <Spin className="pmk-card-spin" size="small" description={t.loadingText} />
      ) : null}
      {canBulk && bulkMode ? (
        <label
          className="pmk-card-select"
          onClick={(event) => event.stopPropagation()}
        >
          <Checkbox
            checked={selected}
            onChange={(event) => onSelect(event.target.checked)}
            aria-label={t.selectAria(item.name)}
          />
        </label>
      ) : null}
      <div className="pmk-card-head">
        <span
          className={`pmk-card-icon ${tintOf(item.marketId)}`}
          aria-hidden="true"
        >
          {monogram(item.name)}
        </span>
        <div className="pmk-card-copy">
          <div className="pmk-card-title">
            <span className="pmk-card-name">{item.name}</span>
            {item.bundled ? (
              <Tag color="default" className="tag tag--outline">{t.bundledBadge}</Tag>
            ) : null}
            <Tag color={statusColor(statusCode)} className={`status status--${tone}`}>{statusText}</Tag>
          </div>
          <div className="pmk-card-scope">{item.scope}</div>
        </div>
        <div
          className="pmk-card-side"
          onClick={(event) => event.stopPropagation()}
        >
          {item.installed ? (
            canEdit ? (
              <Switch
                checked={item.enabled}
                aria-label={item.enabled ? t.disableAria(item.name) : t.enableAria(item.name)}
                disabled={busy}
                onChange={(checked) => onToggle(checked)}
              />
            ) : null
          ) : item.compatible ? (
            canInstall ? (
              <Button
                className="btn btn-sm btn-soft pmk-card-install"
                htmlType="button"
                disabled={busy}
                onClick={onInstall}
                size="small"
              >
                {t.installBtn}
              </Button>
            ) : null
          ) : (
            <Tag color="error" className="tag tag--danger">{t.incompatible}</Tag>
          )}
        </div>
      </div>
      <div className="pmk-card-meta">
        <span className="pmk-card-meta-text">{cardMeta(item, language)}</span>
        <span className="pmk-card-kind">{kindLabel(item.kind, language)}</span>
      </div>
    </Card>
  );
}

export function PluginGrid({
  items,
  selectedIds,
  busyByPlugin,
  canInstall,
  canEdit,
  canBulk,
  bulkMode,
  onOpen,
  onSelect,
  onToggle,
  onInstall,
}: {
  items: MarketPlugin[];
  selectedIds: string[];
  /** 启停都展示卡片内 loading；key 是 pluginId，支持多张卡片并行等待。 */
  busyByPlugin: Record<string, PluginToggleDirection>;
  canInstall: boolean;
  canEdit: boolean;
  canBulk: boolean;
  bulkMode: boolean;
  onOpen: (item: MarketPlugin) => void;
  onSelect: (item: MarketPlugin, next: boolean) => void;
  onToggle: (item: MarketPlugin, next: boolean) => void;
  onInstall: (item: MarketPlugin) => void;
}) {
  return (
    <div className="pmk-grid" aria-live="polite">
      {items.map((item) => {
        const busy = Boolean(busyByPlugin[item.pluginId]);
        return (
          <PluginCard
            key={item.marketId}
            item={item}
            selected={selectedIds.includes(item.marketId)}
            busy={busy}
            loading={busy}
            canInstall={canInstall}
            canEdit={canEdit}
            canBulk={canBulk}
            bulkMode={bulkMode}
            onOpen={() => onOpen(item)}
            onSelect={(next) => onSelect(item, next)}
            onToggle={(next) => onToggle(item, next)}
            onInstall={() => onInstall(item)}
          />
        );
      })}
    </div>
  );
}
