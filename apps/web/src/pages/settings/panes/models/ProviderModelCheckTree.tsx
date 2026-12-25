import { useMemo, useState } from 'react';
import { Checkbox } from 'antd';
import { useTheme } from '../../../../host';
import { PROVIDER_COPY, providerKeyLabel } from './ProviderCopy';
import { groupModelsByProviderIdentity } from './ProviderPool';
import './ModelConfigPane.css';

/**
 * 树的行数据：只取分组与勾选展示需要的字段——项目资源目录的模型选项（ProjectModelOption）
 * 与模型池的完整记录（AiModelRecord）都满足这个形状。
 */
export interface ProviderCheckModel {
  id: string;
  name: string;
  provider: string;
  /** 服务商身份（WHTEST-1322）：providerId 优先分组，旧记录缺省回落 providerName / provider。 */
  providerId?: string | null;
  providerName?: string | null;
  modelId: string;
  modelType: string;
  enabled: boolean;
  isDefault: boolean;
}

export interface ProviderModelCheckTreeProps {
  /** 扁平模型记录（带 provider 字符串）：按服务商分组、二级是可勾选的模型行。 */
  models: readonly ProviderCheckModel[];
  /** 当前勾选中的模型记录 id。 */
  selectedIds: ReadonlySet<string>;
  /** 整棵树只读（没有策略管理点或保存进行中）。 */
  disabled?: boolean;
  /** 勾选 / 取消一个模型。 */
  onToggle: (modelId: string, checked: boolean) => void;
}

/**
 * 服务商分组的模型勾选树（WHTEST-1264）：项目编辑页「可用大模型范围 · 指定可用模型」与模型配置页
 * 同款——一级是服务商（providerKeyLabel 显示名，收起 / 展开二级），二级是带标签与状态的模型勾选行。
 * 纯展示组件：分组用 ProviderPool 的纯规则，样式沿用模型池的 .mcfg-pvdr 卡片与现有 Token。
 */
export function ProviderModelCheckTree({
  models,
  selectedIds,
  disabled = false,
  onToggle,
}: ProviderModelCheckTreeProps) {
  const { language } = useTheme();
  const copy = PROVIDER_COPY[language] ?? PROVIDER_COPY.zh;
  const [expandedKeys, setExpandedKeys] = useState<ReadonlySet<string>>(() => new Set());
  const groups = useMemo(
    // WHTEST-1322: 按服务商身份（providerId 优先）分组，不再按 provider 字符串聚合——
    // 同一 providerKey 下的多个服务商此前会被并进一组，指定模型列表分类错误。
    () => groupModelsByProviderIdentity(models, copy.unassignedProvider),
    [models, copy.unassignedProvider],
  );

  const toggleGroup = (key: string) => {
    setExpandedKeys((prev) => {
      const next = new Set(prev);
      if (next.has(key)) {
        next.delete(key);
      } else {
        next.add(key);
      }
      return next;
    });
  };

  return (
    <div className="mcfg-check-tree">
      {groups.map((group) => {
        const open = expandedKeys.has(group.providerId);
        return (
          <article
            key={group.providerId}
            className={open ? 'mcfg-pvdr is-open mcfg-check-group' : 'mcfg-pvdr mcfg-check-group'}
            data-provider-key={group.providerId}
          >
            <div className="mcfg-pvdr-head">
              <button
                type="button"
                className="mcfg-pvdr-toggle"
                aria-expanded={open}
                title={open ? copy.collapseModels : copy.expandModels}
                onClick={() => toggleGroup(group.providerId)}
              >
                <span className="mcfg-row-chevron" aria-hidden="true" />
                <span className="mcfg-pvdr-name">{providerKeyLabel(group.providerName, language)}</span>
              </button>
              <div className="mcfg-pvdr-facts">
                <span className="panel-badge">{copy.modelCount(group.models.length)}</span>
              </div>
            </div>
            {open ? (
              <div className="mcfg-pvdr-body">
                <div className="mcfg-check-rows">
                  {group.models.map((model) => (
                    <label key={model.id} className={model.enabled ? 'mcfg-check-row' : 'mcfg-check-row is-off'}>
                      <Checkbox
                        checked={selectedIds.has(model.id)}
                        disabled={disabled}
                        onChange={(event) => onToggle(model.id, event.target.checked)}
                      />
                      <span className="mcfg-check-copy">
                        <span className="mcfg-check-title">
                          <span className="mcfg-check-name">{model.name}</span>
                          <span className="tag">
                            {model.modelType === 'embedding' ? copy.embeddingTag : copy.chatTag}
                          </span>
                          {model.isDefault ? <span className="tag tag--accent">{copy.defaultTag}</span> : null}
                          {!model.enabled ? <span className="tag tag--warning">{copy.disabledTag}</span> : null}
                        </span>
                        <span className="mcfg-check-sub">
                          {(model.providerName || model.provider)
                            ? ''.concat(model.providerName || model.provider, ' · ')
                            : ''}
                          <span className="mono-sm">{model.modelId}</span>
                        </span>
                      </span>
                    </label>
                  ))}
                </div>
              </div>
            ) : null}
          </article>
        );
      })}
    </div>
  );
}
