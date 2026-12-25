/**
 * 数据模型编辑对话框（WHTEST-2402）：按 ``models/update`` 改名称 / 说明并整体替换字段表。
 * 字段行与接口文档编辑器同一形状（名称 / 类型 / 必填 / 说明，at-docedit--fields 网格），
 * 类型词表对齐文档字段词表——存量值不在词表时作额外选项回显（WHTEST-2095 同款）；
 * 模型互引不做，所以没有文档编辑器的「数据模型」分组。
 */
import React, { useEffect, useRef, useState } from 'react';
import { App as AntdApp, Button, Checkbox, Form, Input, Select } from 'antd';
import { Plus, X } from 'lucide-react';
import { AppDialog } from '../../../components/AppDialog';
import { AppForm, AppFormItem } from '../../../components/form';
import { AppIcon } from '../../../components/icon/AppIcon';
import { canWriteLibrary, codedError, read, resolveError, write } from '../../../api';
import { useHost } from '../../../hooks/useHost';
import { usePluginModalMask } from '../../../hooks/usePluginModalMask';
import { getCopy } from '../../../i18n';
import { strText } from './apiTreeModel';

/** 文档字段类型词表（RequestEditor 的 DOC_FIELD_TYPES 同一张表；模型字段不引用其它模型）。 */
const MODEL_FIELD_TYPES: readonly string[] = ['string', 'integer', 'boolean', 'number', 'array', 'object', 'file'];

interface ModelFieldRow {
  name: string;
  type: string;
  required: boolean;
  description: string;
}

export interface ModelDialogProps {
  open: boolean;
  /** 要编辑的模型 id；null = 关闭态。 */
  modelId: string;
  onClose: () => void;
  /** 保存成功后回传更新后的模型行（models/update 的 item）。 */
  onSaved: (item: Record<string, unknown> | null) => void;
}

function rowsOfFields(raw: unknown): ModelFieldRow[] {
  if (!Array.isArray(raw)) return [];
  return raw
    .filter((row): row is Record<string, unknown> => Boolean(row) && typeof row === 'object')
    .map((row) => ({
      name: strText(row.name),
      type: strText(row.type),
      required: row.required === true,
      description: strText(row.description),
    }));
}

function typeOptions(current: string): Array<{ value: string; label: string }> {
  const options = MODEL_FIELD_TYPES.map((type) => ({ value: type, label: type }));
  if (current && !MODEL_FIELD_TYPES.includes(current)) options.push({ value: current, label: current });
  return options;
}

const NON_TEXT_INPUT_TYPES = new Set([
  'button', 'submit', 'reset', 'checkbox', 'radio', 'file', 'image', 'range', 'color',
]);

export function ModelDialog({ open, modelId, onClose, onSaved }: ModelDialogProps) {
  const host = useHost();
  const t = getCopy(host.lang);
  const { message } = AntdApp.useApp();
  const [form] = Form.useForm<{ name: string; description: string }>();
  usePluginModalMask(open);

  const [fields, setFields] = useState<ModelFieldRow[]>([]);
  const [loading, setLoading] = useState(false);
  const [saving, setSaving] = useState(false);
  const [loadedName, setLoadedName] = useState('');

  const seqRef = useRef(0);

  useEffect(() => {
    if (!open) return undefined;
    const seq = ++seqRef.current;
    setLoading(false);
    setSaving(false);
    setLoadedName('');
    setFields([]);
    form.setFieldsValue({ name: '', description: '' });
    if (modelId) {
      setLoading(true);
      void (async () => {
        try {
          const res = (await read('models/get', { id: modelId })) as { item?: unknown } | null;
          if (seq !== seqRef.current) return;
          const item = res && typeof res.item === 'object' && res.item !== null ? res.item : null;
          if (!item) throw codedError('not_found', '');
          setLoadedName(strText((item as Record<string, unknown>).name));
          setFields(rowsOfFields((item as Record<string, unknown>).fields));
          form.setFieldsValue({
            name: strText((item as Record<string, unknown>).name),
            description: strText((item as Record<string, unknown>).description),
          });
        } catch (err) {
          if (seq !== seqRef.current) return;
          onClose();
          const msg = resolveError(err);
          if (msg) message.error(msg);
        } finally {
          if (seq === seqRef.current) setLoading(false);
        }
      })();
    }
    return () => {
      seqRef.current += 1;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, modelId]);

  const patchField = (idx: number, patch: Partial<ModelFieldRow>) => {
    setFields((cur) => cur.map((row, i) => (i === idx ? { ...row, ...patch } : row)));
  };

  const submit = async (values: { name: string; description: string }) => {
    if (saving) return;
    if (!canWriteLibrary()) {
      message.error(t.versionRequired);
      return;
    }
    const trimmedName = values.name.trim();
    if (!trimmedName) {
      message.error(t.nameRequired);
      return;
    }
    // 空名行不提交（与后端归一同口径）；名字去空白、说明与类型 / 说明按输入原样带上。
    const payloadFields = fields
      .map((row) => ({
        name: row.name.trim(),
        type: row.type.trim(),
        required: row.required,
        description: row.description,
      }))
      .filter((row) => row.name);
    setSaving(true);
    try {
      const res = (await write('models/update', {
        id: modelId,
        name: trimmedName,
        description: values.description.trim(),
        fields: payloadFields,
      })) as { item?: unknown } | null;
      message.success(t.saved);
      onClose();
      onSaved(((res?.item ?? null) as Record<string, unknown> | null) || null);
    } catch (err) {
      const msg = resolveError(err);
      if (msg) message.error(msg);
    } finally {
      setSaving(false);
    }
  };

  const onBodyKeyDown = (e: React.KeyboardEvent<HTMLElement>) => {
    if (e.key !== 'Enter' || e.nativeEvent.defaultPrevented || e.repeat || e.nativeEvent.isComposing || e.nativeEvent.keyCode === 229) return;
    const el = e.target as HTMLElement | null;
    if (!el || el.isContentEditable) return;
    if (el.tagName === 'TEXTAREA' || el.tagName === 'BUTTON') return;
    if (el.tagName !== 'INPUT' || e.ctrlKey || e.metaKey || e.altKey) return;
    if (NON_TEXT_INPUT_TYPES.has((el as HTMLInputElement).type || '')) return;
    e.preventDefault();
    e.stopPropagation();
    form.submit();
  };

  return (
    <AppDialog
      open={open}
      onClose={onClose}
      title={`${t.modelEditTitle}${loadedName ? `：${loadedName}` : ''}`}
      size="lg"
      busy={saving}
      footer={
        <div className="at-dlg-foot">
          <span className="at-muted at-ellipsis">{loading ? t.loading : ''}</span>
          <span className="at-spacer" />
          <Button onClick={onClose}>{t.cancel}</Button>
          <Button type="primary" loading={saving} disabled={saving || loading} onClick={() => form.submit()}>
            {t.save}
          </Button>
        </div>
      }
    >
      <div className="at-stack" onKeyDown={onBodyKeyDown}>
        <AppForm form={form} layout="vertical" onFinish={(values) => void submit(values)}>
          <div className="at-grid at-grid--2">
            <AppFormItem
              name="name"
              label={t.colName}
              required
              style={{ marginBottom: 12 }}
              rules={[{ required: true, whitespace: true, message: t.nameRequired }]}
            >
              <Input id="at-model-name" maxLength={200} autoComplete="off" data-autofocus aria-label={t.colName} />
            </AppFormItem>
            <AppFormItem name="description" label={t.colDescription} style={{ marginBottom: 12 }}>
              <Input id="at-model-description" maxLength={2000} autoComplete="off" aria-label={t.colDescription} />
            </AppFormItem>
          </div>
        </AppForm>
        <div className="at-pane-section">
          <div className="at-params-head">
            <span className="at-section-title">{t.modelFieldsSection}</span>
            {fields.length ? <span className="at-count">{fields.length}</span> : null}
          </div>
          {fields.length ? (
            <div className="at-docedit at-docedit--fields">
              <div className="at-docedit-head" role="row">
                <span>{t.colField}</span>
                <span>{t.colType}</span>
                <span>{t.colRequired}</span>
                <span>{t.colDescription}</span>
                <span aria-hidden="true" />
              </div>
              {fields.map((row, idx) => (
                <div key={idx} className="at-docedit-row" role="row" data-mfr={idx}>
                  <Input
                    className="at-mono"
                    data-mf="name"
                    value={row.name}
                    placeholder={t.colField}
                    aria-label={t.colField}
                    spellCheck={false}
                    autoComplete="off"
                    maxLength={200}
                    onChange={(e) => patchField(idx, { name: e.target.value })}
                  />
                  <Select
                    className="at-mono"
                    data-mf="type"
                    value={row.type}
                    options={typeOptions(row.type)}
                    allowClear
                    placeholder={t.colType}
                    aria-label={t.colType}
                    onChange={(next) => patchField(idx, { type: String(next ?? '') })}
                  />
                  <span className="at-docedit-check">
                    <Checkbox
                      data-mf="required"
                      checked={row.required}
                      aria-label={t.colRequired}
                      title={t.colRequired}
                      onChange={(e) => patchField(idx, { required: e.target.checked })}
                    />
                  </span>
                  <Input
                    data-mf="description"
                    value={row.description}
                    placeholder={t.colDescription}
                    aria-label={t.colDescription}
                    spellCheck={false}
                    autoComplete="off"
                    maxLength={500}
                    onChange={(e) => patchField(idx, { description: e.target.value })}
                  />
                  <Button
                    variant="text"
                    color="danger"
                    className="at-kv-del"
                    data-act="del-model-field"
                    icon={<AppIcon icon={X} size={14} />}
                    title={t.actionRemove}
                    aria-label={t.actionRemove}
                    onClick={() => setFields((cur) => cur.filter((_, i) => i !== idx))}
                  />
                </div>
              ))}
            </div>
          ) : (
            <div className="at-hint" data-label="modelFieldsEmpty">
              {t.modelFieldsEmpty}
            </div>
          )}
          <div className="at-pane-foot">
            <Button
              variant="text"
              color="default"
              data-act="add-model-field"
              icon={<AppIcon icon={Plus} size={14} />}
              onClick={() => setFields((cur) => [...cur, { name: '', type: 'string', required: false, description: '' }])}
            >
              {t.modelFieldAdd}
            </Button>
          </div>
        </div>
      </div>
    </AppDialog>
  );
}
