import { useMemo, useState } from 'react';
import { useTheme, type Language } from '../../../../host';
import { AppDialog } from '../../../../host/AppDialog';
import { describeApiError, type Organization } from './orgApi';
import type { OrgFormValues } from './orgUtils';
import { Button, Form, Input, Select } from 'antd';


const ORG_FORM_COPY: Record<
  Language,
  {
    createTitle: string;
    editTitle: (name: string) => string;
    close: string;
    nameRequired: string;
    codeRequired: string;
    nameLabel: string;
    namePlaceholder: string;
    codeLabel: string;
    codeCreatePlaceholder: string;
    codeEditPlaceholder: string;
    parentLabel: string;
    rootReadonly: string;
    noParent: string;
    leaderLabel: string;
    leaderPlaceholder: string;
    descLabel: string;
    descPlaceholder: string;
    cancel: string;
    processing: string;
    createBtn: string;
    saveBtn: string;
  }
> = {
  zh: {
    createTitle: '新建组织',
    editTitle: (name) => `编辑组织 · ${name}`,
    close: '关闭',
    nameRequired: '请填写组织名称',
    codeRequired: '组织编码不能为空',
    nameLabel: '组织名称',
    namePlaceholder: '输入组织名称',
    codeLabel: '组织编码',
    codeCreatePlaceholder: '留空自动生成 ORG-XXXX',
    codeEditPlaceholder: 'ORG-XXXX',
    parentLabel: '上级组织',
    rootReadonly: '根组织（不可调整上级）',
    noParent: '不指定上级',
    leaderLabel: '负责人',
    leaderPlaceholder: '输入负责人姓名',
    descLabel: '组织说明',
    descPlaceholder: '说明职责范围或业务边界',
    cancel: '取消',
    processing: '处理中…',
    createBtn: '创建组织',
    saveBtn: '保存修改',
  },
  en: {
    createTitle: 'New Organization',
    editTitle: (name) => `Edit Organization · ${name}`,
    close: 'Close',
    nameRequired: 'Organization name is required',
    codeRequired: 'Organization code is required',
    nameLabel: 'Name',
    namePlaceholder: 'Organization name',
    codeLabel: 'Code',
    codeCreatePlaceholder: 'Auto-generated if blank',
    codeEditPlaceholder: 'ORG-XXXX',
    parentLabel: 'Parent Organization',
    rootReadonly: 'Root organization (immutable)',
    noParent: 'None',
    leaderLabel: 'Leader',
    leaderPlaceholder: 'Leader name',
    descLabel: 'Description',
    descPlaceholder: 'Scope or team description',
    cancel: 'Cancel',
    processing: 'Processing…',
    createBtn: 'Create Organization',
    saveBtn: 'Save Changes',
  },
};

export interface OrgFormProps {
  mode: 'create' | 'edit';
  /** 编辑时的原始组织（新建为 null）。 */
  initial: Organization | null;
  /** 可选的上级组织来源（当前筛选结果）。 */
  organizations: Organization[];
  /** 新建时的默认上级组织 ID。 */
  defaultParentId?: string;
  onSubmit: (values: OrgFormValues) => Promise<void>;
  onCancel: () => void;
}

const emptyValues = (parentId: string): OrgFormValues => ({
  name: '',
  code: '',
  parentId,
  leader: '',
  description: '',
});

/** 新建 / 编辑组织弹窗：Ant Design Modal 模态框，提交失败就地展示错误并保留输入。 */
export function OrgForm({
  mode,
  initial,
  organizations,
  defaultParentId = '',
  onSubmit,
  onCancel,
}: OrgFormProps) {
  const { language } = useTheme();
  const copy = ORG_FORM_COPY[language];
  const [values, setValues] = useState<OrgFormValues>(() =>
    initial
      ? {
          name: initial.name,
          code: initial.code,
          parentId: initial.parentId ?? '',
          leader: initial.leader,
          description: initial.description,
        }
      : emptyValues(defaultParentId),
  );
  const [error, setError] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);

  const isRoot = Boolean(initial?.isRoot);
  const parentOptions = useMemo(
    () => organizations.filter((org) => org.id !== initial?.id),
    [organizations, initial],
  );

  const update = (patch: Partial<OrgFormValues>) => {
    setValues((prev) => ({ ...prev, ...patch }));
    setError(null);
  };

  const handleSubmit = async () => {
        if (!values.name.trim()) {
      setError(copy.nameRequired);
      return;
    }
    if (mode === 'edit' && !values.code.trim()) {
      setError(copy.codeRequired);
      return;
    }
    setError(null);
    setSubmitting(true);
    try {
      await onSubmit({
        name: values.name.trim(),
        code: values.code.trim(),
        parentId: values.parentId,
        leader: values.leader.trim(),
        description: values.description.trim(),
      });
    } catch (err) {
      setError(describeApiError(err, language));
      setSubmitting(false);
    }
  };

  return (
    <AppDialog
      open
      onClose={onCancel}
      busy={submitting}
      title={mode === 'create' ? copy.createTitle : copy.editTitle(initial?.name ?? '')}
      footer={
        <>
          <Button className="btn" htmlType="button" onClick={onCancel} disabled={submitting}>
            {copy.cancel}
          </Button>
          <Button className="btn btn-primary" htmlType="submit" form="org-edit-form" disabled={submitting} type="primary">
            {submitting ? copy.processing : mode === 'create' ? copy.createBtn : copy.saveBtn}
          </Button>
        </>
      }
    >
      <Form id="org-edit-form" className="org-dialog-form" onFinish={() => void handleSubmit()} noValidate>
        <div className="form-grid">
          <div className="field">
            <label className="field-label" htmlFor="org-form-name">
              {copy.nameLabel} <span className="req">*</span>
            </label>
            <Input
              id="org-form-name"
              className="input"
              type="text"
              data-autofocus=""
              value={values.name}
              placeholder={copy.namePlaceholder}
              autoComplete="off"
              disabled={submitting}
              onChange={(event) => update({ name: event.target.value })}
            />
          </div>
          <div className="field">
            <label className="field-label" htmlFor="org-form-code">
              {copy.codeLabel}
            </label>
            <Input
              id="org-form-code"
              className="input mono-sm"
              type="text"
              value={values.code}
              placeholder={mode === 'create' ? copy.codeCreatePlaceholder : copy.codeEditPlaceholder}
              autoComplete="off"
              disabled={submitting}
              onChange={(event) => update({ code: event.target.value })}
            />
          </div>
          <div className="field">
            <label className="field-label" htmlFor="org-form-parent">
              {copy.parentLabel}
            </label>
            {isRoot ? (
              <Input className="input" type="text" value={copy.rootReadonly} readOnly />
            ) : (
                <Select
                  id="org-form-parent"
                  className="select"
                  value={values.parentId}
                  disabled={submitting}
                  onChange={(value) => update({ parentId: value })}
                >
                  <Select.Option value="">{copy.noParent}</Select.Option>
                  {parentOptions.map((org) => (
                    <Select.Option key={org.id} value={org.id}>
                      {org.name}
                    </Select.Option>
                  ))}
                </Select>
            )}
          </div>
          <div className="field">
            <label className="field-label" htmlFor="org-form-leader">
              {copy.leaderLabel}
            </label>
            <Input
              id="org-form-leader"
              className="input"
              type="text"
              value={values.leader}
              placeholder={copy.leaderPlaceholder}
              autoComplete="off"
              disabled={submitting}
              onChange={(event) => update({ leader: event.target.value })}
            />
          </div>
          <div className="field col-span-2">
            <label className="field-label" htmlFor="org-form-desc">
              {copy.descLabel}
            </label>
            <Input.TextArea
              id="org-form-desc"
              className="textarea"
              rows={2}
              value={values.description}
              placeholder={copy.descPlaceholder}
              disabled={submitting}
              onChange={(event) => update({ description: event.target.value })}
            />
          </div>
        </div>
        {error ? (
          <p className="org-form-error" role="alert">
            {error}
          </p>
        ) : null}
      </Form>
    </AppDialog>
  );
}
