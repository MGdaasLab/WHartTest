import { useEffect, useMemo, useState } from 'react';
import type { HTMLAttributes } from 'react';
import type { AiModelRecord, ModuleRoutingSnapshot } from './ModelConfigApi';
import { ModelConfigCpuIcon, ModelConfigRefreshIcon } from './ModelConfigIcons';
import { routeModelGroups } from './ProviderApi';
import { routingModelLabel, routingModelValue, routingSelectionValue } from './ProviderPool';
import { PROVIDER_COPY, localizedModuleRoutingDescription, localizedModuleRoutingLastCalled, localizedModuleRoutingName, localizedModuleRoutingSource, providerKeyLabel } from './ProviderCopy';
import { useTheme } from '../../../../host';
import { Button, Select, Tag, type TableProps } from 'antd';
import { AppTable as Table, textSorter } from "../../../../components/table";

type RoutingRow = NonNullable<ModuleRoutingSnapshot['items'][number]>;

export interface ModelConfigRoutingPanelProps {
  routing: ModuleRoutingSnapshot | null;
  models: AiModelRecord[];
  /** ai.model.edit：模块路由的写能力位（只读用户看得到路由表，下拉与保存不可用）。 */
  canEdit: boolean;
  saving: boolean;
  onSave: (changes: Record<string, string | null>) => void;
  onReset: () => void;
}

/**
 * 待保存的路由改动：草稿值与服务端已存选择（换成下拉选项值之后）不同的模块。
 * 已存选择按「记录 ID → 名称 / 模型 ID」折成选项值再比，旧数据按模型名存的路由不会凭空变成一个待保存改动。
 */
export function routingChanges(
  routing: ModuleRoutingSnapshot,
  draft: Record<string, string>,
  current: Readonly<Record<string, string>>,
): Record<string, string | null> {
  const changes: Record<string, string | null> = {};
  routing.items.forEach((row) => {
    const next = (draft[row.module] || '').trim();
    if (next !== (current[row.module] || '')) changes[row.module] = next || null;
  });
  return changes;
}

/** 基座模块的模型路由绑定：下拉改草稿，确认后一次性写回。 */
export function ModelConfigRoutingPanel(props: ModelConfigRoutingPanelProps) {
  const { routing, models, canEdit, saving, onSave, onReset } = props;
  const { language } = useTheme();
  const copy = PROVIDER_COPY[language];
  const chatModels = useMemo(() => models.filter((model) => model.modelType !== 'embedding'), [models]);
  const embedModels = useMemo(() => models.filter((model) => model.modelType === 'embedding'), [models]);
  // 服务端已存的路由值（模型名 / 记录 ID）→ 下拉选项值；路由快照或它引用的模型变了，草稿随之重建。
  const selected = useMemo(() => {
    const next: Record<string, string> = {};
    (routing ? routing.items : []).forEach((row) => {
      next[row.module] = routingSelectionValue(row.selectedModel, row.vector ? embedModels : chatModels);
    });
    return next;
  }, [routing, chatModels, embedModels]);
  const [draft, setDraft] = useState<Record<string, string>>(selected);

  useEffect(() => {
    setDraft(selected);
  }, [selected]);

  const changes = useMemo(
    () => (routing ? routingChanges(routing, draft, selected) : {}),
    [routing, draft, selected],
  );
  const changeCount = Object.keys(changes).length;
  const chatGroups = useMemo(() => routeModelGroups(chatModels), [chatModels]);
  const embedGroups = useMemo(() => routeModelGroups(embedModels), [embedModels]);
  const writable = canEdit && Boolean(routing);

  /** 下拉选项：按服务商分组（分组名是服务商名；旧记录没有服务商名时回落到供应商标识，内置标识按语言展示 WHTEST-1230）。 */
  const routingOptions = (row: RoutingRow) => {
    const groups = row.vector ? embedGroups : chatGroups;
    const options = row.vector ? embedModels : chatModels;
    const fallbackLabel = row.vector ? copy.routingFollowEmbedding : copy.routingFollowChat;
    return [
      { value: '', label: fallbackLabel },
      ...groups.map((group) => ({
        label: group.provider ? providerKeyLabel(group.provider, language) : fallbackLabel,
        // 取值是模型名；同名模型并存时是记录 ID（WHTEST-1242），见 routingModelValue。
        options: group.models.map((model) => ({
          value: routingModelValue(model, options),
          label: model.name + (model.enabled ? '' : copy.routingDisabledSuffix),
          disabled: !model.enabled,
        })),
      })),
    ];
  };

  const routingColumns: TableProps<RoutingRow>['columns'] = [
    {
      title: copy.routingColModule,
      key: 'module',
      sorter: textSorter<RoutingRow>((row) => row.name),
      render: (_, row) => (
        <div className="cell-main">
          <span className="cell-text">
            <strong>{localizedModuleRoutingName(row.module, row.name, language)}</strong>
            <span className="mono-sm">{row.module}</span>
          </span>
        </div>
      ),
    },
    { title: copy.routingColPurpose, key: 'description', className: '', sorter: textSorter<RoutingRow>((row) => row.description), render: (_, row) => localizedModuleRoutingDescription(row.module, row.description, language) },
    {
      title: copy.routingColModel,
      key: 'model',
      sorter: textSorter<RoutingRow>((row) => draft[row.module] || ''),
      render: (_, row) => (
          <Select
            className="select"
            aria-label={copy.routingModelAria(row.name)}
            value={draft[row.module] || ''}
            disabled={!writable || saving || models.length === 0}
            onChange={(value) => setDraft((prev) => ({ ...prev, [row.module]: value }))}
            options={routingOptions(row)}
          />
      ),
    },
    {
      title: copy.routingColSource,
      key: 'source',
      sorter: textSorter<RoutingRow>((row) => row.source),
      render: (_, row) => (
        <Tag color={Boolean(row.selectedModel) ? 'processing' : 'default'} className={Boolean(row.selectedModel) ? 'status no-circle' : 'status no-circle'}>{localizedModuleRoutingSource(row.source, language)}</Tag>
      ),
    },
    {
      title: copy.routingColLast,
      key: 'lastCalled',
      sorter: textSorter<RoutingRow>((row) => (row.lastCalled === '暂无调用' ? '' : row.lastCalled)),
      className: 'num cell-sub',
      render: (_, row) => {
        const options = row.vector ? embedModels : chatModels;
        // 独立配置按路由值（模型名 / 记录 ID）回显：同名模型并存时 effectiveModel 只是模型名，分不出是哪一条。
        const effective = row.selectedModel || row.effectiveModel;
        return (
          <>
            <span className="mcfg-effective">{routingModelLabel(effective, options)}</span>
            {row.ambiguous ? (
              <span className="cell-sub mcfg-routing-ambiguous" title={copy.routingAmbiguousHint}>
                {copy.routingAmbiguousHint}
              </span>
            ) : null}
            <span className="mcfg-last-called">{localizedModuleRoutingLastCalled(row.lastCalled, language)}</span>
          </>
        );
      },
    },
  ];

  return (
    <article className="panel mcfg-routing">
      <div className="panel-header">
        <span className="panel-title">
          <ModelConfigCpuIcon />
          {copy.routingTitle}
          <span className="panel-badge">
            {routing ? copy.routingCount(routing.total) : copy.routingColModule}
          </span>
        </span>
        <div className="panel-actions">
          <Button
            className="btn btn-sm btn-ghost"
            htmlType="button"
            onClick={onReset}
            disabled={!writable || saving || (routing ? routing.independentCount === 0 : true)}
            type="text"
            size="small"
          >
            <ModelConfigRefreshIcon />
            {copy.routingFollowAll}
          </Button>
          <Button
            className="btn btn-sm btn-primary"
            htmlType="button"
            onClick={() => onSave(changes)}
            disabled={!writable || saving || changeCount === 0}
            type="primary"
            size="small"
          >
            {saving ? copy.routingSaving : changeCount ? copy.routingSave(changeCount) : copy.routingSaveIdle}
          </Button>
        </div>
      </div>
      <div className="panel-body panel-body--flush">
        <div className="table-wrap">
          <Table<RoutingRow>
            className="table table--compact table--auto mcfg-routing-table"
            rowKey="module"
            columns={routingColumns}
            dataSource={routing ? routing.items : []}
            pagination={false}
            tableLayout="fixed"
            scroll={{ x: 760 }}
            onRow={(row) => ({ 'data-module': row.module } as HTMLAttributes<HTMLElement>)}
          />
        </div>
      </div>
    </article>
  );
}
