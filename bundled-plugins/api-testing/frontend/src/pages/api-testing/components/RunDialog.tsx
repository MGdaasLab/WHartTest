/**
 * 立即执行弹窗（契约 §7 `runs/start`）：上下文发起（接口用例行 / 场景用例行的「运行」）。
 * 只确认执行对象、名称与环境，然后直接发起一次执行；批量挑选用例 / 场景并复用执行配置
 * 属于「测试套件」页的职责，这里不再放挑选列表。
 */
import React, { useEffect, useMemo, useState } from 'react';
import { App as AntdApp, Alert, Button, Form, Input, Select } from 'antd';
import { AppDialog } from '../../../components/AppDialog';
import { AppForm, AppFormItem } from '../../../components/form';
import { canWriteLibrary, resolveError, write } from '../../../api';
import { useEnvs } from '../../../hooks/useEnvs';
import { useHost } from '../../../hooks/useHost';
import { usePluginModalMask } from '../../../hooks/usePluginModalMask';
import { getCopy } from '../../../i18n';

/** 上下文带进立即执行弹窗的目标（接口用例 id 列表或场景用例 id 列表）与预填名称。 */
export interface RunDialogPreset {
  itemIds?: string[];
  scenarioIds?: string[];
  name?: string;
}

export interface RunDialogProps {
  open: boolean;
  onClose: () => void;
  /** 要执行的接口用例 id。 */
  presetItemIds?: string[];
  /** 要执行的场景用例 id。 */
  presetScenarioIds?: string[];
  /** 预填的执行名称（截断到 200 字）。 */
  presetName?: string;
  /** runs/start 成功后回调（宿主据此切到执行记录页签并打开详情）。 */
  onStarted: (runId: string) => void;
}

interface RunFormValues {
  name: string;
  envId: string;
  nodeId: string;
}

export function RunDialog({ open, onClose, presetItemIds, presetScenarioIds, presetName, onStarted }: RunDialogProps) {
  const host = useHost();
  const t = getCopy(host.lang);
  const { message } = AntdApp.useApp();
  const [form] = Form.useForm<RunFormValues>();
  const envs = useEnvs();
  const { envs: envList } = envs;
  // 普通弹窗蒙版留在 iframe 内；最大化弹窗经桥请求宿主抬升 iframe。
  usePluginModalMask(open);

  const [starting, setStarting] = useState(false);

  // 写按钮门控只用 host.canWrite 与「有无当前版本」（canWriteLibrary）
  const writable = Boolean(host.canWrite && canWriteLibrary());
  const itemIds = useMemo(
    () => [...new Set((presetItemIds || []).map((id) => String(id)).filter(Boolean))],
    [presetItemIds],
  );
  const scenarioIds = useMemo(
    () => [...new Set((presetScenarioIds || []).map((id) => String(id)).filter(Boolean))],
    [presetScenarioIds],
  );

  /** 执行必须选一个环境；调试台选了「不使用环境」时，这里回退到项目的默认 / 第一个环境。 */
  const defaultEnv = useMemo(
    () => envs.selectedEnv || envList.find((e) => e && e.isDefault) || envList[0] || null,
    [envs.selectedEnv, envList],
  );

  // 每次打开都重置（照原生 openDialog）
  useEffect(() => {
    if (!open) return;
    form.setFieldsValue({
      name: String(presetName || '').slice(0, 200),
      nodeId: envs.selectedNodeId || '',
    });
    setStarting(false);
  }, [open, presetName, envs.selectedNodeId]);

  // 打开与开着期间环境列表变化（新建、切换默认）时按默认重置环境下拉
  useEffect(() => {
    if (!open) return;
    form.setFieldsValue({ envId: defaultEnv ? defaultEnv.id : '' });
  }, [open, defaultEnv]);

  const envId = Form.useWatch('envId', form) || '';
  const selectedEnv = envList.find((e) => e && e.id === envId) || null;
  const startDisabled = Boolean(
    starting || !writable || (!itemIds.length && !scenarioIds.length) || !selectedEnv,
  );

  async function start(values: RunFormValues): Promise<void> {
    if (starting) return;
    if (!writable) {
      message.error(t.versionRequired);
      return;
    }
    const env = envList.find((e) => e && e.id === values.envId) || null;
    if (!env) {
      message.error(t.runNoEnv);
      return;
    }
    if (!itemIds.length && !scenarioIds.length) {
      message.error(t.runNeedSelection);
      return;
    }
    setStarting(true);
    try {
      const res = (await write('runs/start', {
        name: values.name.trim(),
        itemIds,
        scenarioIds,
        environmentId: env.id,
        ...(values.nodeId ? { nodeId: values.nodeId } : {}),
      })) as { item?: { id?: unknown; code?: unknown } } | null;
      const runId = res?.item && res.item.id ? String(res.item.id) : '';
      const code = res?.item && res.item.code ? String(res.item.code) : '';
      onClose();
      message.success(t.runStarted(code));
      onStarted(runId);
    } catch (err) {
      message.error(resolveError(err) || t.errUnknown);
    } finally {
      setStarting(false);
    }
  }

  const targetText = String(presetName || '').trim() || t.runSelection(itemIds.length, scenarioIds.length);

  return (
    <AppDialog
      open={open}
      onClose={onClose}
      title={t.runDialogTitle}
      size="md"
      busy={starting}
      className="at-run-dlg"
      footer={
        <div className="at-run-dlg-foot">
          <div className="at-run-dlg-summary">
            <span className="at-muted">{t.runSelection(itemIds.length, scenarioIds.length)}</span>
          </div>
          <div className="at-row">
            <Button onClick={onClose} disabled={starting}>
              {t.cancel}
            </Button>
            <Button type="primary" loading={starting} disabled={startDisabled} onClick={() => form.submit()}>
              {t.runStart}
            </Button>
          </div>
        </div>
      }
    >
      <div className="at-stack">
        <div className="at-run-target">
          <span className="at-muted">{t.runTargetLabel}</span>
          <span className="at-ellipsis" title={targetText}>
            {targetText}
          </span>
        </div>
        <AppForm form={form} layout="vertical" onFinish={(values) => void start(values)}>
          <div className="at-grid at-grid--2">
            <AppFormItem name="name" label={t.runNameLabel} style={{ marginBottom: 0 }}>
              <Input
                id="at-run-name"
                maxLength={200}
                autoComplete="off"
                data-autofocus
                placeholder={t.runNamePlaceholder}
                aria-label={t.runNameLabel}
              />
            </AppFormItem>
            <AppFormItem name="envId" label={t.runEnvLabel} style={{ marginBottom: 0 }} rules={[{ required: true, message: t.runNoEnv }]}>
              <Select
                id="at-run-env"
                style={{ width: '100%' }}
                placeholder={t.envNoDefault}
                options={envList.map((env) => ({ value: env.id, label: env.name }))}
                aria-label={t.runEnvLabel}
              />
            </AppFormItem>
          </div>
          {envs.nodes.length > 0 ? (
            <AppFormItem name="nodeId" label={t.runNodeLabel} style={{ marginTop: 12, marginBottom: 0 }}>
              <Select
                id="at-run-node"
                style={{ width: '100%' }}
                options={[
                  { value: '', label: t.nodeServerDefault },
                  ...envs.nodes.map((node) => ({
                    value: node.nodeId,
                    label:
                      node.status === 'online'
                        ? node.name || node.nodeId
                        : `${node.name || node.nodeId} (${t.nodeOfflineTag})`,
                    disabled: node.status !== 'online',
                  })),
                ]}
                aria-label={t.runNodeLabel}
              />
            </AppFormItem>
          ) : null}
        </AppForm>
        {envList.length === 0 ? <Alert type="warning" showIcon message={t.runNoEnv} /> : null}
      </div>
    </AppDialog>
  );
}
