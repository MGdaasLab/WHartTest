/**
 * 数据库凭证的新建 / 编辑弹窗（凭据配置页三类之一）：名称 + 用户名 + 密码。
 *
 * - 密码只写不读：编辑态密码框留空 = 保留原值，提交体里不带 `secret`；新建时密码必填。
 * - 保存失败显示在弹窗内：服务端按字段报的错落在字段下，其余进底部 callout；出错字段一经修改就清掉它下面的错误。
 * - 弹窗关闭时只清掉密码明文，不重置整张表单（保存成功后的那一帧不会闪成空表单）。
 */
import { useEffect, useId, useRef, useState, type ReactNode } from 'react';
import { ApiError } from '../../../lib/api';
import { AppDialog } from '../../../host/AppDialog';
import { AppForm, AppFormItem } from '../../../components/form';
import { shellCopy } from '../../../host/i18n';
import { useProjectLayer } from '../../../host/projectLayerContext';
import { useTheme } from '../../../host/ThemeProvider';
import { projectConfigApi } from '../shared/api';
import { configErrorMessage } from '../shared/configErrors';
import type { DatabaseSecret, Secret } from '../shared/types';
import { secretsCopy } from './SecretsPage.copy';
import {
  databaseCreateInput,
  databaseUpdateInput,
  type DatabaseFormError,
  type DatabaseFormState,
} from './SecretsPage.databaseForm';
import '../shared/shared.css';
import './SecretsPage.css';
import { Button, Input } from 'antd';

export interface DatabaseSecretDialogProps {
  /** 是否打开。 */
  open: boolean;
  /** 有值 = 编辑。 */
  secret?: DatabaseSecret | null;
  onClose: () => void;
  /** 保存成功：调用方据此把 open 置 false 并刷新列表。 */
  onSaved: (secret: Secret) => void;
}

type FieldName = 'name' | 'username' | 'password';
const FIELD_NAMES: readonly FieldName[] = ['name', 'username', 'password'];

interface Failure {
  /** 落在哪个字段下；null = 显示在弹窗底部的 callout。 */
  field: FieldName | null;
  message: string;
}

function initialForm(secret: DatabaseSecret | null | undefined): DatabaseFormState {
  return {
    name: secret?.name ?? '',
    username: secret?.username ?? '',
    // 密码永不回显：编辑态留空，提交时缺省 = 保留原值。
    password: '',
  };
}

/** 服务端 `data.field` → 表单字段（兼容 snake_case）；不是表单字段返回 null。 */
function fieldOf(error: unknown): FieldName | null {
  if (!(error instanceof ApiError)) return null;
  const payload: unknown = error.payload;
  const data = payload && typeof payload === 'object' ? (payload as { data?: unknown }).data : undefined;
  if (!data || typeof data !== 'object') return null;
  const field = (data as { field?: unknown }).field;
  if (typeof field !== 'string') return null;
  const camel = field.replace(/_([a-z0-9])/g, (_, char: string) => char.toUpperCase());
  const mapped = camel === 'secret' ? 'password' : camel;
  return (FIELD_NAMES as readonly string[]).includes(mapped) ? (mapped as FieldName) : null;
}

function errorText(copy: ReturnType<typeof secretsCopy>, error: DatabaseFormError): string {
  switch (error) {
    case 'nameRequired':
      return copy.errors.nameRequired;
    case 'usernameRequired':
      return copy.errors.usernameRequired;
    case 'passwordRequired':
      return copy.errors.passwordRequired;
    default:
      return copy.errors.noChange;
  }
}

function DialogItem({
  id,
  label,
  required,
  error,
  children,
}: {
  id: string;
  label: string;
  required?: boolean;
  error?: string | null;
  children: ReactNode;
}) {
  return (
    <AppFormItem id={id} htmlFor={id} label={label} required={required}>
      {children}
      {error ? (
        <div className="secrets-field-error" id={`${id}-error`} role="alert">
          {error}
        </div>
      ) : null}
    </AppFormItem>
  );
}

export function DatabaseSecretDialog({
  open,
  secret = null,
  onClose,
  onSaved,
}: DatabaseSecretDialogProps): JSX.Element | null {
  const { language } = useTheme();
  const { projectId } = useProjectLayer();
  const copy = secretsCopy(language);
  const t = shellCopy(language);
  const uid = useId();
  const formId = `${uid}-form`;
  const editing = secret !== null;
  const [form, setForm] = useState<DatabaseFormState>(() => initialForm(secret));
  const [busy, setBusy] = useState(false);
  const [failure, setFailure] = useState<Failure | null>(null);
  // 打开（或换了一个 secret）时重置：render 期间同步派生，首帧就是新表单；关闭时只清掉密码明文。
  const [opened, setOpened] = useState({ open, secret });
  if (opened.open !== open || opened.secret !== secret) {
    setOpened({ open, secret });
    if (open) {
      setForm(initialForm(secret));
      setBusy(false);
      setFailure(null);
    } else {
      setForm((prev) => ({ ...prev, password: '' }));
    }
  }

  const onSavedRef = useRef(onSaved);
  onSavedRef.current = onSaved;

  const set = <K extends keyof DatabaseFormState>(key: K, value: DatabaseFormState[K]) => {
    setForm((prev) => ({ ...prev, [key]: value }));
    if (failure?.field === key) setFailure(null);
  };

  const idOf = (field: FieldName) => `${uid}-${field}`;
  const errorOf = (field: FieldName) => (failure?.field === field ? failure.message : null);

  useEffect(() => {
    if (!failure?.field) return;
    document.getElementById(idOf(failure.field))?.focus();
  }, [failure]);

  // 编辑态没有任何改动时禁用保存（请求体为空 = noChange）。
  const unchanged =
    editing &&
    !failure &&
    form.name.trim() === secret.name &&
    form.username.trim() === secret.username &&
    !form.password.trim();

  const submit = async () => {
    if (busy || !projectId) return;
    const failWith = (error: DatabaseFormError) => {
      if (error === 'noChange') return;
      const field: FieldName =
        error === 'nameRequired'
          ? 'name'
          : error === 'usernameRequired'
            ? 'username'
            : 'password';
      setFailure({ field, message: errorText(copy, error) });
    };
    let request: () => Promise<Secret>;
    if (secret) {
      const result = databaseUpdateInput(form, secret);
      if (!result.ok) {
        failWith(result.error);
        return;
      }
      request = () => projectConfigApi.updateSecret(projectId, secret.id, result.input);
    } else {
      const result = databaseCreateInput(form);
      if (!result.ok) {
        failWith(result.error);
        return;
      }
      request = () => projectConfigApi.createSecret(projectId, result.input);
    }
    setBusy(true);
    setFailure(null);
    try {
      onSavedRef.current(await request());
    } catch (err) {
      setFailure({ field: fieldOf(err), message: configErrorMessage(err, language) });
    } finally {
      setBusy(false);
    }
  };

  const d = copy.database;
  return (
    <AppDialog
      open={open}
      onClose={onClose}
      title={editing ? d.editTitle : d.createTitle}
      size="sm"
      busy={busy}
      className="secrets-dialog"
      footer={
        <>
          <Button htmlType="button" className="btn" onClick={onClose} disabled={busy}>
            {t.cancel}
          </Button>
          {/* 页脚在 <Form> 之外，用 form 属性关联：输入框里按回车即可保存。 */}
          <Button
            htmlType="submit"
            form={formId}
            className="btn btn-primary"
            data-onboarding="secret-submit"
            disabled={busy || unchanged}
            type="primary"
          >
            {busy ? t.saving : t.save}
          </Button>
        </>
      }
    >
      <AppForm id={formId} noValidate onFinish={() => void submit()}>
        <DialogItem id={idOf('name')} label={d.name} required error={errorOf('name')}>
          <Input
            id={idOf('name')}
            type="text"
            autoComplete="off"
            data-onboarding="secret-name-input"
            value={form.name}
            onChange={(event) => set('name', event.target.value)}
            disabled={busy}
            data-autofocus
            aria-required="true"
            aria-invalid={failure?.field === 'name' ? true : undefined}
            aria-describedby={failure?.field === 'name' ? `${idOf('name')}-error` : undefined}
          />
        </DialogItem>

        <DialogItem id={idOf('username')} label={d.username} required error={errorOf('username')}>
          <Input
            id={idOf('username')}
            type="text"
            autoComplete="off"
            spellCheck={false}
            value={form.username}
            onChange={(event) => set('username', event.target.value)}
            disabled={busy}
            aria-required="true"
            aria-invalid={failure?.field === 'username' ? true : undefined}
            aria-describedby={failure?.field === 'username' ? `${idOf('username')}-error` : undefined}
          />
        </DialogItem>

        <DialogItem
          id={idOf('password')}
          label={d.password}
          required={!editing}
          error={errorOf('password')}
        >
          <Input.Password
            id={idOf('password')}
            autoComplete="new-password"
            spellCheck={false}
            placeholder={editing ? d.passwordKeepPlaceholder : undefined}
            value={form.password}
            onChange={(event) => set('password', event.target.value)}
            disabled={busy}
            aria-required={editing ? undefined : 'true'}
            aria-invalid={failure?.field === 'password' ? true : undefined}
            aria-describedby={failure?.field === 'password' ? `${idOf('password')}-error` : undefined}
          />
        </DialogItem>
      </AppForm>
      {failure && !failure.field ? (
        <div className="callout callout--danger pc-dialog-alert" role="alert">
          <span>{failure.message}</span>
        </div>
      ) : null}
    </AppDialog>
  );
}
