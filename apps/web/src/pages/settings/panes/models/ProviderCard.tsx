import { useTheme } from '../../../../host';
import { ModelConfigPlayIcon, ModelConfigPlusIcon } from './ModelConfigIcons';
import { PROVIDER_COPY } from './ProviderCopy';
import type { AiProviderRecord, AiProviderRecord as ProviderRecord, ModelGroup } from './ProviderApi';
import { probeState } from './ProviderApi';
import { isDefaultProviderGroup } from './ProviderPool';
import { ProviderModelRow } from './ProviderModelRow';
import type { ProviderModelDraft } from './ProviderApi';
import type { AiModelRecord, ModelTestResult } from './ModelConfigApi';
import { Button, Dropdown, Tag, type MenuProps } from 'antd';
import { AppIcon } from '../../../../components/icon';
import { EmptyData } from '../../../../components/empty';
import { Edit, Ellipsis, Power, Trash2 } from 'lucide-react';

export interface ProviderCardProps {
  provider: AiProviderRecord;
  group: ModelGroup;
  allModels: AiModelRecord[];
  /** 操作级能力位（composition.uiCapabilities）：添加模型 = ai.model.create，编辑 / 启停 = ai.model.edit，
   *  删除 = ai.model.delete，探测 = ai.model.test（docs/PERMISSION-ACTIONS.md §2；前端只装配不判权）。 */
  canCreate: boolean;
  canEdit: boolean;
  canDelete: boolean;
  canTest: boolean;
  expanded: boolean;
  probing: boolean;
  toggling: boolean;
  expandedRows: ReadonlySet<string>;
  testingModelId: string | null;
  /** 「测试工具调用」进行中的模型 id（ai.model.test）。 */
  toolsTestingId: string | null;
  savingModelId: string | null;
  rowErrors: Record<string, string | null>;
  results: Record<string, ModelTestResult>;
  onToggleExpand: () => void;
  onProbe: (provider: ProviderRecord) => void;
  onEdit: (provider: ProviderRecord) => void;
  onDelete: (provider: ProviderRecord) => void;
  onToggleEnabled: (provider: ProviderRecord, enabled: boolean) => void;
  onAddModel: (provider: ProviderRecord) => void;
  /** WHTEST-1323: 批量删除该服务商下的模型（ai.model.delete，二次确认在弹窗内完成）。 */
  onBatchDelete: (provider: ProviderRecord) => void;
  onToggleRow: (modelId: string) => void;
  onTestModel: (model: AiModelRecord) => void;
  onTestModelTools: (model: AiModelRecord) => void;
  onToggleModel: (model: AiModelRecord, enabled: boolean) => void;
  onDeleteModel: (model: AiModelRecord) => void;
  onSaveModel: (model: AiModelRecord, draft: ProviderModelDraft) => void;
  /** 行头「设为默认」（ai.model.edit，WHTEST-1229）：进行中的模型 id 与回调，透传给每个模型行。 */
  settingDefaultId: string | null;
  onSetDefault: (model: AiModelRecord) => void;
}

/**
 * 服务商卡片：头部是可观测事实（协议 / 地址 / 掩码密钥 / 启用状态 / 探测徽标），下面是可展开的模型行。
 * 旗下有默认模型的服务商用品牌描边 + 实底「默认服务商」标记高亮（WHTEST-1229）。
 */
export function ProviderCard(props: ProviderCardProps) {
  const {
    provider,
    group,
    allModels,
    canCreate,
    canEdit,
    canDelete,
    canTest,
    expanded,
    probing,
    toggling,
    expandedRows,
  } = props;
  const { testingModelId, toolsTestingId, savingModelId, rowErrors, results } = props;
  const { onToggleExpand, onProbe, onEdit, onDelete, onToggleEnabled, onAddModel, onBatchDelete } = props;
  const { onToggleRow, onTestModel, onTestModelTools, onToggleModel, onDeleteModel, onSaveModel } = props;
  const { settingDefaultId, onSetDefault } = props;
  const { language } = useTheme();
  const copy = PROVIDER_COPY[language] ?? PROVIDER_COPY.zh;
  const probe = probeState(provider);
  const models = group.models;
  const isDefaultProvider = isDefaultProviderGroup(models);

  // 编辑 / 启停 / 删除收敛进更多菜单；能力位仍逐项门控（前端只装配不判权）。
  const providerActionItems: NonNullable<MenuProps['items']> = [];
  if (canEdit) {
    providerActionItems.push(
      {
        key: 'edit-provider',
        label: copy.editProvider,
        icon: <AppIcon icon={Edit} size={14} />,
        onClick: () => onEdit(provider),
      },
      {
        key: 'toggle-provider',
        label: provider.enabled ? copy.confirmDisable : copy.confirmEnable,
        icon: <AppIcon icon={Power} size={14} />,
        disabled: toggling,
        onClick: () => onToggleEnabled(provider, !provider.enabled),
      },
    );
  }
  if (canDelete) {
    providerActionItems.push({
      key: 'delete-provider',
      label: copy.deleteProvider,
      icon: <AppIcon icon={Trash2} size={14} />,
      danger: true,
      onClick: () => onDelete(provider),
    });
  }

  return (
    <article
      className={[
        'mcfg-pvdr',
        expanded ? 'is-open' : '',
        provider.enabled ? '' : 'is-off',
        isDefaultProvider ? 'is-default' : '',
      ]
        .filter(Boolean)
        .join(' ')}
      data-provider-id={provider.id}
      data-provider-name={provider.name}
      data-default={isDefaultProvider ? 'true' : undefined}
    >
      <div className="mcfg-pvdr-head">
        <button
          type="button"
          className="mcfg-pvdr-toggle"
          aria-expanded={expanded}
          title={expanded ? copy.collapseModels : copy.expandModels}
          onClick={onToggleExpand}
        >
          <span className="mcfg-row-chevron" aria-hidden="true" />
          <span className="mcfg-pvdr-name">{provider.name}</span>
        </button>
        {/* 默认服务商标记紧跟名称：与模型行的「默认」同一套实底样式，收起时也看得到。 */}
        {isDefaultProvider ? <span className="tag mcfg-default-tag">{copy.defaultProviderTag}</span> : null}
        <div className="mcfg-pvdr-facts">
          <span className="tag">{copy.protocolLabel(provider.protocol)}</span>
          <span className="mcfg-pvdr-url" title={provider.baseUrl}>
            {provider.baseUrl}
          </span>
          <span className="mcfg-pvdr-key" title={provider.apiKeyMasked}>
            {provider.hasApiKey ? provider.apiKeyMasked || '****' : copy.apiKey}
          </span>
          <Tag className={provider.enabled ? 'status status--success' : 'status status--warning'} color={provider.enabled ? 'success': 'warning'}>
            {provider.enabled ? copy.enabled : copy.providerDisabled}
          </Tag>
          <span
            className={
              probe === 'ok'
                ? 'mcfg-pvdr-probe is-ok'
                : probe === 'error'
                  ? 'mcfg-pvdr-probe is-fail'
                  : 'mcfg-pvdr-probe'
            }
            role="status"
            title={provider.probeMessage || undefined}
          >
            <span className={probe === 'ok' ? 'dot dot--success' : probe === 'error' ? 'dot dot--danger' : 'dot'} />
            {probe === 'ok'
              ? copy.probeOk(provider.probeLatencyMs || 0)
              : probe === 'error'
                ? copy.probeFail
                : copy.probeNever}
          </span>
          <span className="panel-badge">{copy.modelCount(provider.modelCount || models.length)}</span>
        </div>
        <div className="mcfg-pvdr-actions">
          {canCreate ? (
            <button
              type="button"
              className="btn btn-sm btn-ghost"
              onClick={() => onAddModel(provider)}
              disabled={!provider.enabled && models.length === 0}
            >
              <ModelConfigPlusIcon />
              {copy.addModel}
            </button>
          ) : null}
          {canDelete && models.length > 0 ? (
            <Button
              className="btn-text-danger"
              aria-label={copy.batchDeleteAria(provider.name)}
              title={copy.batchDeleteAria(provider.name)}
              onClick={() => onBatchDelete(provider)}
              variant="text"
              color="default"
            >
              {copy.batchDeleteBtn}
            </Button>
          ) : null}
          {canTest ? (
            <button
              type="button"
              className="btn btn-sm btn-ghost"
              onClick={() => onProbe(provider)}
              disabled={probing}
            >
              <ModelConfigPlayIcon />
              {probing ? copy.testingProvider : copy.testProvider}
            </button>
          ) : null}
          {providerActionItems.length > 0 ? (
            <Dropdown menu={{ items: providerActionItems }} trigger={['click']}>
              <Button
                htmlType="button"
                aria-label={`${copy.providerActions}: ${provider.name}`}
                icon={<AppIcon icon={Ellipsis} size={14} />}
                type="text"
                size="small"
              />
            </Dropdown>
          ) : null}
        </div>
      </div>

      {provider.enabled ? null : <p className="mcfg-pvdr-offline">{copy.providerDisabledHint}</p>}

      {expanded ? (
        <div className="mcfg-pvdr-body">
          {models.length === 0 ? (
            <EmptyData variant="plain" title={copy.noModelsYet} description={copy.noModelsYetHint} />
          ) : (
            <div className="mcfg-rows">
              {models.map((model) => (
                <ProviderModelRow
                  key={model.id}
                  model={model}
                  provider={provider}
                  allModels={allModels}
                  canEdit={canEdit}
                  canDelete={canDelete}
                  canTest={canTest}
                  expanded={expandedRows.has(model.id)}
                  testing={testingModelId === model.id}
                  toolsTesting={toolsTestingId === model.id}
                  testResult={results[model.id]}
                  saving={savingModelId === model.id}
                  error={rowErrors[model.id] ?? null}
                  settingDefault={settingDefaultId === model.id}
                  onSetDefault={onSetDefault}
                  onToggleExpand={() => onToggleRow(model.id)}
                  onTest={onTestModel}
                  onTestTools={onTestModelTools}
                  onToggleEnabled={onToggleModel}
                  onDelete={onDeleteModel}
                  onSave={(draft) => onSaveModel(model, draft)}
                />
              ))}
            </div>
          )}
        </div>
      ) : null}
    </article>
  );
}
