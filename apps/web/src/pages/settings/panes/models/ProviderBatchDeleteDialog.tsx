/**
 * 服务商下的批量删除模型弹窗（WHTEST-1323）：勾选要删除的模型、二次确认后逐条走既有删除接口。
 * 纯展示 + 勾选状态；删除执行与结果提示由 ModelConfigPane 接线（与单条删除同一链路与权限点）。
 */
import { useEffect, useMemo, useState } from 'react';
import { Checkbox } from 'antd';
import { AppDialog } from '../../../../host/AppDialog';
import { useTheme, type Language } from '../../../../host';
import { shellCopy } from '../../../../host/i18n';
import type { AiModelRecord } from './ModelConfigApi';
import type { AiProviderRecord } from './ProviderApi';

const COPY: Record<
  Language,
  {
    title: string;
    providerLabel: (name: string) => string;
    hint: string;
    selectAll: string;
    clearAll: string;
    empty: string;
    countSummary: (selected: number, total: number) => string;
    rowAria: (name: string) => string;
    confirm: (count: number) => string;
    busy: string;
    chatTag: string;
    embeddingTag: string;
    defaultTag: string;
    disabledTag: string;
  }
> = {
  zh: {
    title: '批量删除模型',
    providerLabel: (name) => ''.concat('服务商：', name),
    hint: '删除后无法恢复；默认模型删除后由服务端自动提升同类型下一个已启用模型。',
    selectAll: '全选',
    clearAll: '清空',
    empty: '该服务商下暂无模型。',
    countSummary: (selected, total) => ''.concat('已选 ', String(selected), ' / ', String(total), ' 个模型'),
    rowAria: (name) => ''.concat('选择删除模型 ', name),
    confirm: (count) => ''.concat('删除所选（', String(count), '）'),
    busy: '删除中…',
    chatTag: '对话',
    embeddingTag: '向量',
    defaultTag: '默认',
    disabledTag: '已停用',
  },
  en: {
    title: 'Batch Delete Models',
    providerLabel: (name) => ''.concat('Provider: ', name),
    hint: 'Deletion cannot be undone; when the default model is removed the server promotes the next enabled model of the same type.',
    selectAll: 'Select all',
    clearAll: 'Clear',
    empty: 'No models under this provider.',
    countSummary: (selected, total) => ''.concat(String(selected), ' / ', String(total), ' selected'),
    rowAria: (name) => ''.concat('Select model ', name, ' for deletion'),
    confirm: (count) => ''.concat('Delete selected (', String(count), ')'),
    busy: 'Deleting…',
    chatTag: 'Chat',
    embeddingTag: 'Embedding',
    defaultTag: 'Default',
    disabledTag: 'Disabled',
  },
};

export interface ProviderBatchDeleteDialogProps {
  open: boolean;
  provider: AiProviderRecord | null;
  models: AiModelRecord[];
  busy?: boolean;
  error?: string | null;
  onConfirm: (selected: AiModelRecord[]) => void;
  onClose: () => void;
}

export function ProviderBatchDeleteDialog({
  open,
  provider,
  models,
  busy = false,
  error = null,
  onConfirm,
  onClose,
}: ProviderBatchDeleteDialogProps) {
  const { language } = useTheme();
  const copy = COPY[language];
  const t = shellCopy(language);
  const [selected, setSelected] = useState<ReadonlySet<string>>(() => new Set());

  // 弹窗每次打开 / 服务商切换时清空勾选：删除是破坏性动作，默认一个都不选。
  useEffect(() => {
    if (open) setSelected(new Set());
  }, [open, provider?.id]);

  const selectedModels = useMemo(
    () => models.filter((model) => selected.has(model.id)),
    [models, selected],
  );

  const toggle = (modelId: string, checked: boolean) => {
    setSelected((prev) => {
      const next = new Set(prev);
      if (checked) next.add(modelId);
      else next.delete(modelId);
      return next;
    });
  };

  const toggleAll = () => {
    setSelected((prev) => (prev.size === models.length ? new Set() : new Set(models.map((m) => m.id))));
  };

  return (
    <AppDialog
      open={open}
      onClose={onClose}
      busy={busy}
      size="sm"
      title={copy.title}
      footer={
        <>
          <button type="button" className="btn" onClick={onClose} disabled={busy} data-autofocus>
            {t.cancel}
          </button>
          <button
            type="button"
            className="btn btn-danger"
            onClick={() => onConfirm(selectedModels)}
            disabled={busy || selectedModels.length === 0}
          >
            {busy ? copy.busy : copy.confirm(selectedModels.length)}
          </button>
        </>
      }
    >
      {provider ? <p className="mcfg-batch-provider">{copy.providerLabel(provider.name)}</p> : null}
      <p className="mcfg-batch-hint">{copy.hint}</p>
      {models.length === 0 ? (
        <div className="mcfg-batch-empty">{copy.empty}</div>
      ) : (
        <>
          <div className="mcfg-batch-toolbar">
            <Checkbox
              checked={selected.size === models.length && models.length > 0}
              indeterminate={selected.size > 0 && selected.size < models.length}
              disabled={busy}
              onChange={toggleAll}
            >
              {selected.size === models.length ? copy.clearAll : copy.selectAll}
            </Checkbox>
            <span className="mcfg-batch-count">{copy.countSummary(selected.size, models.length)}</span>
          </div>
          <div className="mcfg-batch-rows">
            {models.map((model) => (
              <label
                key={model.id}
                className={model.enabled ? 'mcfg-batch-row' : 'mcfg-batch-row is-off'}
              >
                <Checkbox
                  checked={selected.has(model.id)}
                  disabled={busy}
                  aria-label={copy.rowAria(model.name)}
                  onChange={(event) => toggle(model.id, event.target.checked)}
                />
                <span className="mcfg-batch-copy">
                  <span className="mcfg-batch-title">
                    <span>{model.name}</span>
                    <span className="tag">{model.modelType === 'embedding' ? copy.embeddingTag : copy.chatTag}</span>
                    {model.isDefault ? <span className="tag tag--accent">{copy.defaultTag}</span> : null}
                    {!model.enabled ? <span className="tag tag--warning">{copy.disabledTag}</span> : null}
                  </span>
                  <span className="mcfg-batch-sub mono-sm">{model.modelId}</span>
                </span>
              </label>
            ))}
          </div>
        </>
      )}
      {error ? (
        <div className="callout callout--danger mcfg-batch-error" role="alert">
          <span>{error}</span>
        </div>
      ) : null}
    </AppDialog>
  );
}
