import { useState } from 'react';
import { useTheme, type Language } from '../../../../host';
import { AppDialog } from '../../../../host/AppDialog';
import { describeRoleError } from './roleApi';
import type { RoleMetaSubmit, RoleRecord } from './types';
import { Button, Form, Input } from 'antd';


const ROLE_FORM_COPY: Record<
  Language,
  {
    createTitle: string;
    editTitle: string;
    close: string;
    nameRequired: string;
    codePatternError: string;
    nameLabel: string;
    namePlaceholder: string;
    codeLabel: string;
    codePlaceholder: string;
    cancel: string;
    saving: string;
    save: string;
  }
> = {
  zh: {
    createTitle: '新建角色',
    editTitle: '编辑角色信息',
    close: '关闭',
    nameRequired: '请填写角色名称。',
    codePatternError: '角色编码仅支持 2-40 位字母、数字、下划线或连字符。',
    nameLabel: '角色名称',
    namePlaceholder: '输入角色名称',
    codeLabel: '角色编码',
    codePlaceholder: '可选，如 role_reviewer',
    cancel: '取消',
    saving: '保存中…',
    save: '保存',
  },
  en: {
    createTitle: 'New Role',
    editTitle: 'Edit Role Info',
    close: 'Close',
    nameRequired: 'Role name is required.',
    codePatternError: 'Role code must be 2–40 characters (letters, digits, _ or -).',
    nameLabel: 'Role Name',
    namePlaceholder: 'Role name',
    codeLabel: 'Role Code',
    codePlaceholder: 'Optional, e.g. role_reviewer',
    cancel: 'Cancel',
    saving: 'Saving…',
    save: 'Save',
  },
};

interface RoleFormDialogProps {
  mode: 'create' | 'edit';
  role?: RoleRecord;
  onClose: () => void;
  onSubmit: (values: RoleMetaSubmit) => Promise<void>;
}

export function RoleFormDialog({ mode, role, onClose, onSubmit }: RoleFormDialogProps) {
  const { language } = useTheme();
  const copy = ROLE_FORM_COPY[language];

  const [name, setName] = useState(role?.name ?? '');
  const [code, setCode] = useState(role?.code ?? '');
  const [error, setError] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);

  const handleSubmit = async () => {
        const trimmedName = name.trim();
    const trimmedCode = code.trim();
    if (!trimmedName) {
      setError(copy.nameRequired);
      return;
    }
    if (mode === 'create' && trimmedCode && !/^[A-Za-z0-9_-]{2,40}$/.test(trimmedCode)) {
      setError(copy.codePatternError);
      return;
    }
    setError(null);
    setSubmitting(true);
    try {
      await onSubmit({
        name: trimmedName,
        code: mode === 'create' ? trimmedCode : (role?.code ?? ''),
      });
    } catch (err) {
      setError(describeRoleError(err, language));
      setSubmitting(false);
    }
  };

  return (
    <AppDialog
      open
      onClose={onClose}
      busy={submitting}
      title={mode === 'create' ? copy.createTitle : copy.editTitle}
      footer={
        <>
          <Button htmlType="button" className="btn" onClick={onClose} disabled={submitting}>
            {copy.cancel}
          </Button>
          <Button htmlType="submit" form="role-meta-form" className="btn btn-primary" disabled={submitting} type="primary">
            {submitting ? copy.saving : copy.save}
          </Button>
        </>
      }
    >
      <Form id="role-meta-form" onFinish={handleSubmit} className="role-form">
        {error ? (
          <div className="role-form-error" role="alert">
            {error}
          </div>
        ) : null}
        <div className="form-grid">
          <label className="field">
            <span className="field-label">
              {copy.nameLabel} <span className="req">*</span>
            </span>
            <Input
              className="input"
              value={name}
              onChange={(ev) => setName(ev.target.value)}
              placeholder={copy.namePlaceholder}
              data-autofocus=""
            />
          </label>
          <label className="field">
            <span className="field-label">{copy.codeLabel}</span>
            <Input
              className="input mono-sm"
              value={code}
              onChange={(ev) => setCode(ev.target.value)}
              placeholder={copy.codePlaceholder}
              readOnly={mode === 'edit'}
            />
          </label>
        </div>
      </Form>
    </AppDialog>
  );
}
