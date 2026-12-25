import { useMemo, useState } from 'react';
import { App as AntdApp, Button, Form, Input, Select, Switch, Tag, Typography } from 'antd';
import { AppDialog, AppForm, AppFormItem } from '../../../../components';
import { DeleteOutlined, EditOutlined, ReloadOutlined } from '@ant-design/icons';
import { useHost } from '../../../../hooks/useHost';
import { useConfirmAction } from '../../../../components/ConfirmDialog';
import {
  addDimension,
  dimensionsSnapshot,
  removeDimension,
  resetDimensions,
  saveDimensionEdit,
  setConcurrency,
  toggleDimension,
  useReviewStoreVersion,
  type UiBridge,
} from './runStore';

const DIM_MAX = 20;
const CONCURRENCY_OPTIONS = [1, 2, 3, 4, 5, 6];

interface Props {
  open: boolean;
  onClose: () => void;
}

interface DimensionFormValues {
  name: string;
  description: string;
}

/**
 * Review-dimension management dialog: toggle / add / edit / delete dimensions, restore the
 * default set and change the per-dimension AI concurrency (review-dimensions/* actions).
 */
export function ReviewDimensionsDialog({ open, onClose }: Props) {
  const host = useHost();
  const copy = host.t;
  const { message } = AntdApp.useApp();
  const { dialog: confirmDialog, ask: confirmAsk } = useConfirmAction();
  useReviewStoreVersion();
  const { dims, concurrency } = dimensionsSnapshot();

  const [editingId, setEditingId] = useState('');
  const [adding, setAdding] = useState(false);
  const [addForm] = Form.useForm<DimensionFormValues>();
  const [editForm] = Form.useForm<DimensionFormValues>();

  const ui = useMemo<Pick<UiBridge, 'toast' | 'copy'>>(() => ({
    copy,
    toast: (msg, tone) => message[tone](msg),
  }), [copy, message]);

  const startEdit = (id: string, name: string, description: string) => {
    setEditingId(id);
    editForm.setFieldsValue({ name, description });
  };

  const submitEdit = async (values: DimensionFormValues) => {
    const name = values.name.trim();
    if (!name) {
      message.error(copy.dimNameRequired);
      return;
    }
    const ok = await saveDimensionEdit(editingId, name, values.description.trim(), ui);
    if (ok) setEditingId('');
  };

  const submitAdd = async (values: DimensionFormValues) => {
    const name = values.name.trim();
    if (!name) {
      message.error(copy.dimNameRequired);
      return;
    }
    setAdding(true);
    try {
      const ok = await addDimension(name, values.description.trim(), host.lang, ui);
      if (ok) addForm.resetFields();
    } finally {
      setAdding(false);
    }
  };

  const confirmReset = () => {
    void confirmAsk({
      title: copy.dimResetConfirmTitle,
      message: copy.dimResetConfirmMsg,
      confirmLabel: copy.resetReviewDims,
      cancelLabel: copy.cancel,
      tone: 'primary',
    }).then((ok) => {
      // resetDimensions 内部自兜错误并 toast， picked 即执行（与原 onOk 语义一致）。
      if (ok) void resetDimensions(host.lang, ui);
    });
  };

  const canDelete = dims.length > 1;

  return (
    <>
      {confirmDialog}
      <AppDialog
        open={open}
        onClose={onClose}
        size="lg"
      title={(
        <span>
          {copy.reviewDimsTitle}
          <Tag style={{ marginLeft: 8 }}>{copy.dimCountMeta(dims.length, DIM_MAX)}</Tag>
        </span>
      )}
      footer={(
        <div style={{ flex: 1, display: 'flex', justifyContent: 'space-between' }}>
          <Button icon={<ReloadOutlined />} onClick={confirmReset}>{copy.resetReviewDims}</Button>
          <Button type="primary" onClick={onClose}>{copy.done}</Button>
        </div>
      )}
    >
      <div style={{ display: 'flex', alignItems: 'flex-start', gap: 12, marginBottom: 12 }}>
        <div style={{ flex: 1 }}>
          <Typography.Text strong>{copy.reviewConcurrencyLabel}</Typography.Text>
          <div>
            <Typography.Text type="secondary" style={{ fontSize: 12 }}>{copy.reviewConcurrencyHint}</Typography.Text>
          </div>
        </div>
        <Select
          aria-label={copy.reviewConcurrencyLabel}
          style={{ width: 130 }}
          value={concurrency}
          onChange={(v) => void setConcurrency(Number(v), ui)}
          options={CONCURRENCY_OPTIONS.map((n) => ({ value: n, label: copy.reviewConcurrencyOption(n) }))}
        />
      </div>

      <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
        {dims.map((d) => {
          if (editingId === d.id) {
            return (
              <div key={d.id} style={{ border: '1px solid var(--border)', borderRadius: 6, padding: 8 }}>
                <AppForm
                  form={editForm}
                  component={false}
                  onFinish={(values) => void submitEdit(values)}
                  onFinishFailed={({ errorFields }) => {
                    const text = errorFields[0]?.errors?.[0];
                    if (text) message.error(text);
                  }}
                >
                  <AppFormItem name="name" noStyle rules={[{ required: true, message: copy.dimNameRequired }]}>
                    <Input
                      maxLength={60}
                      placeholder={copy.dimNamePlaceholder}
                      onKeyDown={(e) => {
                        if (e.key === 'Enter') {
                          e.preventDefault();
                          editForm.submit();
                        } else if (e.key === 'Escape') {
                          e.preventDefault();
                          setEditingId('');
                        }
                      }}
                    />
                  </AppFormItem>
                  <AppFormItem name="description" noStyle>
                    <Input
                      maxLength={300}
                      style={{ marginTop: 8 }}
                      placeholder={copy.dimDescPlaceholder}
                      onKeyDown={(e) => {
                        if (e.key === 'Enter') {
                          e.preventDefault();
                          editForm.submit();
                        } else if (e.key === 'Escape') {
                          e.preventDefault();
                          setEditingId('');
                        }
                      }}
                    />
                  </AppFormItem>
                  <div style={{ marginTop: 8, display: 'flex', gap: 8, justifyContent: 'flex-end' }}>
                    <Button onClick={() => setEditingId('')}>{copy.cancel}</Button>
                    <Button type="primary" onClick={() => editForm.submit()}>{copy.save}</Button>
                  </div>
                </AppForm>
              </div>
            );
          }
          return (
            <div
              key={d.id}
              style={{
                display: 'flex',
                alignItems: 'center',
                justifyContent: 'space-between',
                gap: 12,
                padding: '6px 8px',
                borderRadius: 6,
                opacity: d.enabled ? 1 : 0.55,
              }}
            >
              <div style={{ display: 'flex', alignItems: 'center', gap: 10, minWidth: 0 }}>
                <Switch
                  checked={d.enabled}
                  aria-label={d.name}
                  onChange={(checked) => void toggleDimension(d.id, checked, ui)}
                />
                <div style={{ minWidth: 0 }}>
                  <div style={{ fontWeight: 500 }}>{d.name}</div>
                  {d.description ? (
                    <Typography.Text type="secondary" style={{ fontSize: 12, wordBreak: 'break-all' }}>
                      {d.description}
                    </Typography.Text>
                  ) : null}
                </div>
              </div>
              <div style={{ display: 'flex', gap: 4, flexShrink: 0 }}>
                <Button
                  type="text"
                  icon={<EditOutlined />}
                  onClick={() => startEdit(d.id, d.name, d.description)}
                >
                  {copy.actionEdit}
                </Button>
                <Button
                  type="text"
                  danger
                  icon={<DeleteOutlined />}
                  disabled={!canDelete}
                  title={!canDelete ? copy.dimLastDeleteHint : undefined}
                  onClick={() => {
                    void removeDimension(d.id, ui);
                    if (editingId === d.id) setEditingId('');
                  }}
                >
                  {copy.actionDelete}
                </Button>
              </div>
            </div>
          );
        })}
      </div>

      <div
        style={{
          marginTop: 12,
          paddingTop: 12,
          borderTop: '1px solid var(--border)',
          display: 'flex',
          flexDirection: 'column',
          gap: 8,
        }}
      >
        <AppForm
          form={addForm}
          component={false}
          onFinish={(values) => void submitAdd(values)}
          onFinishFailed={({ errorFields }) => {
            const text = errorFields[0]?.errors?.[0];
            if (text) message.error(text);
          }}
        >
          <div style={{ display: 'flex', gap: 8 }}>
            <AppFormItem name="name" noStyle rules={[{ required: true, message: copy.dimNameRequired }]}>
              <Input
                maxLength={60}
                placeholder={copy.dimNamePlaceholder}
                onKeyDown={(e) => {
                  if (e.key === 'Enter') {
                    e.preventDefault();
                    addForm.submit();
                  }
                }}
              />
            </AppFormItem>
            <Button type="primary" loading={adding} onClick={() => addForm.submit()}>{copy.addReviewDim}</Button>
          </div>
          <AppFormItem name="description" noStyle>
            <Input
              maxLength={300}
              style={{ marginTop: 8 }}
              placeholder={copy.dimDescPlaceholder}
              onKeyDown={(e) => {
                if (e.key === 'Enter') {
                  e.preventDefault();
                  addForm.submit();
                }
              }}
            />
          </AppFormItem>
        </AppForm>
      </div>
      </AppDialog>
    </>
  );
}
