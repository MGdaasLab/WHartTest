import { useCallback, useEffect, useRef, useState } from 'react';
import { App, Button, Form, Input, Select } from 'antd';
import type { InputRef } from 'antd';
import { AppDialog, AppForm, AppFormItem } from '../../../components';
import { useHost } from '../../../hooks/useHost';
import { api } from '../api';
import type { RequirementDocument } from '../../../types';

export interface DocEditDialogProps {
  open: boolean;
  doc: RequirementDocument | null;
  onClose: () => void;
  /** 保存成功后回调：父级据此刷新文档列表。 */
  onSaved: () => void;
}

type FieldName = 'docVersion' | 'projectVersionId';

interface DocEditFormValues {
  docVersion: string;
  projectVersionId: string;
}

/** 版本号冲突 / 非空校验 → 文档版本号字段；其余 → 通用错误行（ImportDialog 同款映射）。 */
const EDIT_ERROR_FIELDS: Array<{ codes: string[]; field: FieldName }> = [
  { codes: ['duplicate_version', 'invalid_document_version'], field: 'docVersion' },
];

export function DocEditDialog({ open, doc, onClose, onSaved }: DocEditDialogProps) {
  const host = useHost();
  const copy = host.t;
  const { message } = App.useApp();
  const [form] = Form.useForm<DocEditFormValues>();
  const [generalError, setGeneralError] = useState('');
  const [submitting, setSubmitting] = useState(false);
  const docVersionRef = useRef<InputRef>(null);

  // 每次（重新）打开以当前行数据重置：换行不残留上一次的草稿与错误。
  useEffect(() => {
    if (!open || !doc) return;
    form.resetFields();
    form.setFieldsValue({
      docVersion: String(doc.currentVersion || ''),
      projectVersionId: String(doc.projectVersionId || ''),
    });
    setGeneralError('');
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, doc?.id, form]);

  const showError = useCallback(
    (msg: string, code = '') => {
      const text = String(msg || '').trim();
      setGeneralError('');
      if (!text) return;
      const field = EDIT_ERROR_FIELDS.find((f) => f.codes.includes(String(code || '')));
      if (field) form.setFields([{ name: field.field, errors: [text] }]);
      else setGeneralError(text);
      // 焦点落到出错字段：弹窗保持打开、已填内容不丢，改完直接重试
      window.setTimeout(() => docVersionRef.current?.focus({ preventScroll: true }), 0);
      message.error(text);
    },
    [form, message],
  );

  const submit = async (values: DocEditFormValues) => {
    if (!doc || submitting) return;
    const version = values.docVersion.trim();
    const projectVersionId = values.projectVersionId || '';
    setSubmitting(true);
    try {
      await api.updateDocument({
        id: doc.id,
        versionLabel: version,
        projectVersionId,
        projectVersionName: host.versionNames[projectVersionId] || '',
      });
      message.success(copy.docEditSavedOk);
      onClose();
      onSaved();
    } catch (err) {
      const e = err as Error & { code?: string };
      showError(e.message, e.code || '');
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <AppDialog
      open={open}
      title={copy.docEditDialogTitle}
      size="sm"
      busy={submitting}
      onClose={onClose}
      closeOnBackdrop={false}
      footer={[
        <Button key="cancel" onClick={onClose} disabled={submitting}>{copy.cancel}</Button>,
        <Button key="save" type="primary" loading={submitting} onClick={() => form.submit()}>
          {copy.save}
        </Button>,
      ]}
    >
      <AppForm
        form={form}
        layout="vertical"
        onFinish={(values) => void submit(values)}
        onFinishFailed={(errorInfo) => {
          if (errorInfo.errorFields?.length) message.error(copy.importDocVersionRequired);
        }}
      >
        <p className="dlg-error-line" role="alert" hidden={!generalError}>{generalError}</p>
        <AppFormItem
          className="field"
          name="docVersion"
          label={<span className="field-label"><span>{copy.docVersion}</span> <span className="req">*</span></span>}
          rules={[{ required: true, whitespace: true, message: copy.importDocVersionRequired }]}
          style={{ marginBottom: 0 }}
        >
          <Input
            ref={docVersionRef}
            className="mono"
            maxLength={32}
          />
        </AppFormItem>
        <AppFormItem
          className="field"
          name="projectVersionId"
          label={<span className="field-label">{copy.projectVersion}</span>}
          style={{ marginBottom: 0 }}
        >
          <Select
            options={host.versions.map((v) => ({ value: v.id, label: v.name }))}
            allowClear
            placeholder={copy.docEditPvPlaceholder}
            style={{ width: '100%' }}
          />
        </AppFormItem>
        {host.versions.length === 0 ? <p className="field-hint">{copy.noVersionHint}</p> : null}
      </AppForm>
    </AppDialog>
  );
}