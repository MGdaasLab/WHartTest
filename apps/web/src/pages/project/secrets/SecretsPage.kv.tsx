/**
 * 键值对密文的两个弹窗：新建密钥时先选类型（SecretKindDialog）与新建 / 编辑键值对（KvSecretDialog）。
 *
 * - 令牌的新建 / 编辑仍是 SecretsPage.dialogs.tsx 的 SecretDialog（代码仓库页嵌套的也是它，只管令牌）。
 * - SecretKindDialog 只做选择：点一个选项就关掉自己、由页面打开对应的表单弹窗；在页面里排在两个表单弹窗之前渲染，
 *   让它的关闭（焦点回到「新建密钥」按钮）先于表单弹窗的打开（焦点落到表单的第一个控件）。
 * - KvSecretDialog 的表单状态与请求体拼装在零依赖的 SecretsPage.form.ts：新建态全是新增行；编辑态已有键的键名只读、
 *   值框留空 = 保留原值、可标记删除（不需要输入旧值），没有任何改动时保存不可用。值默认是密码框，每行可切成多行文本框
 *   （证书、私钥）。保存失败显示在弹窗内：本地校验落在出错的那一行（或名称）下并把焦点移过去，服务端的错进底部 callout。
 * - 密文解不开（`keys` 为 null）的键值对：编辑态没有行可列，只给改名，并说明只能删除后重建。
 */
import { useEffect, useId, useRef, useState } from 'react';
import { AppDialog } from '../../../host/AppDialog';
import { AppForm, AppFormItem } from '../../../components/form';
import { shellCopy } from '../../../host/i18n';
import { useProjectLayer } from '../../../host/projectLayerContext';
import { useTheme } from '../../../host/ThemeProvider';
import { projectConfigApi } from '../shared/api';
import { configErrorMessage } from '../shared/configErrors';
import type { KvSecret, KvUpdateInput, Secret, SecretKind } from '../shared/types';
import { secretsCopy } from './SecretsPage.copy';
import {
  KV_MAX_ROWS,
  kvAddRow,
  kvCreateForm,
  kvCreateRequest,
  kvEditForm,
  kvEditRequest,
  kvPatchRow,
  kvRemoveRow,
  kvSetName,
  type KvForm,
  type KvFormError,
  type KvFormResult,
  type KvRow,
} from './SecretsPage.form';
import '../shared/shared.css';
import './SecretsPage.css';
import { Button, Input } from 'antd';
import { Plus } from 'lucide-react';


/* ---------- 新建：先选类型 ---------- */

export interface SecretKindDialogProps {
  /** 是否打开。 */
  open: boolean;
  /** 用户选了类型：页面据此关掉它、打开对应的表单弹窗。 */
  onPick: (kind: SecretKind) => void;
  onClose: () => void;
}

export function SecretKindDialog({ open, onPick, onClose }: SecretKindDialogProps): JSX.Element | null {
  const { language } = useTheme();
  const copy = secretsCopy(language);
  const t = shellCopy(language);
  return (
    <AppDialog
      open={open}
      onClose={onClose}
      title={copy.create}
      size="sm"
      className="secrets-dialog"
      footer={
        <Button htmlType="button" className="btn" onClick={onClose}>
          {t.cancel}
        </Button>
      }
    >
      <div className="secrets-kind-list" role="group" aria-label={copy.create} data-onboarding="secret-kind-list">
        <div className="secrets-kind-option" onClick={() => onPick('token')} data-autofocus>
          <span className="secrets-kind-title">{copy.kindToken}</span>
          <span className="secrets-kind-desc">{copy.pick.tokenDesc}</span>
        </div>
        <div className="secrets-kind-option" onClick={() => onPick('kv')}>
          <span className="secrets-kind-title">{copy.kindKv}</span>
          <span className="secrets-kind-desc">{copy.pick.kvDesc}</span>
        </div>
        <div className="secrets-kind-option" onClick={() => onPick('database')}>
          <span className="secrets-kind-title">{copy.kindDatabase}</span>
          <span className="secrets-kind-desc">{copy.pick.databaseDesc}</span>
        </div>
      </div>
    </AppDialog>
  );
}

/* ---------- 新建 / 编辑键值对 ---------- */

export interface KvSecretDialogProps {
  /** 是否打开。 */
  open: boolean;
  /** 有值 = 编辑。 */
  secret?: KvSecret | null;
  onClose: () => void;
  /** 保存成功：调用方据此把 open 置 false 并刷新自己的列表。 */
  onSaved: (secret: Secret) => void;
}

interface Failure {
  /** 落在哪一行下（行的 id，或名称字段 NAME_FIELD）；null = 显示在弹窗底部的 callout。 */
  rowId: string | null;
  /** 行内出错的是哪个控件（键框 / 值框）：aria-invalid、aria-describedby 与焦点落在它上面；名称与 callout 为 null。 */
  field: 'key' | 'value' | null;
  message: string;
}

/** 本地校验的失败点：名称字段用这个哨兵，行用各自的 id。 */
const NAME_FIELD = 'name';

/** 编辑态的请求体为空（名称没改、没有有值的行、没有删除）= 没有任何改动。 */
function isNoChange(result: KvFormResult<KvUpdateInput>): boolean {
  return !result.ok && result.error.kind === 'noChange';
}

function errorText(copy: ReturnType<typeof secretsCopy>, error: KvFormError): string {
  switch (error.kind) {
    case 'nameRequired':
      return copy.errors.nameRequired;
    case 'keyRequired':
      return copy.errors.keyRequired;
    case 'keyDuplicate':
      return copy.errors.keyDuplicate;
    case 'valueRequired':
      return copy.errors.valueRequired;
    case 'tooManyRows':
      return copy.errors.tooManyRows;
    case 'noRows':
      return copy.errors.noRows;
    default:
      return copy.errors.noChange;
  }
}

export function KvSecretDialog({ open, secret = null, onClose, onSaved }: KvSecretDialogProps): JSX.Element | null {
  const { language } = useTheme();
  const { projectId } = useProjectLayer();
  const copy = secretsCopy(language);
  const t = shellCopy(language);
  const uid = useId();
  const formId = `${uid}-form`;
  const editing = secret !== null;
  const originalName = secret?.name ?? '';
  // 密文解不开：没有键可列，只能改名。
  const sealed = editing && secret.keys === null;
  const seq = useRef(0);

  const [form, setForm] = useState<KvForm>(() => (secret ? kvEditForm(secret) : kvCreateForm()));
  const [busy, setBusy] = useState(false);
  const [failure, setFailure] = useState<Failure | null>(null);
  // 打开（或换了一个 secret）时重置：render 期间同步派生，首帧就是新表单。关闭时不重置整张表单（保存成功后的那一帧
  // 不要闪成空表单），只清掉各行值的明文，不让它留在 state 里。
  const [opened, setOpened] = useState({ open, secret });
  if (opened.open !== open || opened.secret !== secret) {
    setOpened({ open, secret });
    if (open) {
      setForm(secret ? kvEditForm(secret) : kvCreateForm());
      setBusy(false);
      setFailure(null);
    } else {
      setForm((prev) => ({ ...prev, rows: prev.rows.map((row) => (row.value ? { ...row, value: '' } : row)) }));
    }
  }

  // 提交途中父组件一重渲染就会换掉回调：以 ref 取最新值。
  const onSavedRef = useRef(onSaved);
  onSavedRef.current = onSaved;

  /** 编辑态：没有任何改动时保存不可用（请求体为空 = `noChange`）。 */
  const dirty = !editing || !isNoChange(kvEditRequest(form, originalName));

  const nameId = `${uid}-name`;
  /** 行的基 id：新增行是键框、已有键是值框（键名只读不是控件）；新增行的值框是 `${base}-value`。 */
  const rowInputId = (rowId: string) => {
    const index = form.rows.findIndex((row) => row.id === rowId);
    return index < 0 ? undefined : `${uid}-row-${index}`;
  };
  /** 行内某个控件（键 / 值）的 id。 */
  const rowControlId = (rowId: string, field: 'key' | 'value') => {
    const base = rowInputId(rowId);
    const row = form.rows.find((item) => item.id === rowId);
    if (!base) return undefined;
    return row?.existing || field === 'key' ? base : `${base}-value`;
  };
  const failureAt = (rowId: string) => (failure?.rowId === rowId ? failure.message : null);

  // 错误落在某一行（或名称）下时把焦点移到出错的那个控件：提交途中控件是 disabled 的，等这次提交状态渲染完再移才生效。
  useEffect(() => {
    if (!failure?.rowId) return;
    const id =
      failure.rowId === NAME_FIELD
        ? nameId
        : failure.field
          ? rowControlId(failure.rowId, failure.field)
          : rowInputId(failure.rowId);
    if (id) document.getElementById(id)?.focus();
  }, [failure]);

  const failWith = (error: KvFormError) =>
    setFailure({
      rowId: 'rowId' in error ? error.rowId : error.kind === 'nameRequired' ? NAME_FIELD : null,
      // 行内只有三种本地错误：键空 / 键重复落在键框，值空落在值框。
      field: 'rowId' in error ? (error.kind === 'valueRequired' ? 'value' : 'key') : null,
      message: errorText(copy, error),
    });

  /** 发请求：成功交给页面，失败留在弹窗里（服务端的错进底部 callout）。 */
  const save = async (request: Promise<Secret>) => {
    setBusy(true);
    setFailure(null);
    try {
      onSavedRef.current(await request);
    } catch (err) {
      setFailure({ rowId: null, field: null, message: configErrorMessage(err, language) });
    } finally {
      setBusy(false);
    }
  };

  const submit = async () => {
        if (busy || !projectId) return;
    if (secret) {
      const result = kvEditRequest(form, originalName);
      if (!result.ok) {
        failWith(result.error);
        return;
      }
      await save(projectConfigApi.updateSecret(projectId, secret.id, result.input));
      return;
    }
    const result = kvCreateRequest(form);
    if (!result.ok) {
      failWith(result.error);
      return;
    }
    await save(projectConfigApi.createSecret(projectId, result.input));
  };

  const patchRow = (rowId: string, patch: Partial<Omit<KvRow, 'id' | 'existing'>>) => {
    setForm((prev) => kvPatchRow(prev, rowId, patch));
    if (failure?.rowId === rowId) setFailure(null);
  };
  const nameError = failureAt(NAME_FIELD);
  const d = copy.kv;

  return (
    <AppDialog
      open={open}
      onClose={onClose}
      title={editing ? d.editTitle : d.createTitle}
      size="md"
      busy={busy}
      className="secrets-dialog"
      footer={
        <>
          <Button htmlType="button" className="btn" onClick={onClose} disabled={busy}>
            {t.cancel}
          </Button>
          {/* 页脚在 <Form> 之外，用 form 属性关联：输入框里按回车即可保存。 */}
          <Button htmlType="submit" form={formId} className="btn btn-primary" data-onboarding="secret-submit" disabled={busy || !dirty} type="primary">
            {busy ? t.saving : t.save}
          </Button>
        </>
      }
    >
      <AppForm id={formId} noValidate onFinish={() => void submit()}>
        <AppFormItem id={nameId} htmlFor={nameId} label={d.name} required>
          <Input
            id={nameId}
            type="text"
            autoComplete="off"
            data-onboarding="secret-name-input"
            value={form.name}
            onChange={(event) => {
              setForm((prev) => kvSetName(prev, event.target.value));
              if (failure?.rowId === NAME_FIELD) setFailure(null);
            }}
            disabled={busy}
            data-autofocus
            aria-required="true"
            aria-invalid={nameError ? true : undefined}
            aria-describedby={nameError ? `${nameId}-error` : undefined}
          />
          {nameError ? (
            <div className="secrets-field-error" id={`${nameId}-error`} role="alert">
              {nameError}
            </div>
          ) : null}
        </AppFormItem>

        {sealed ? (
          <div className="callout callout--warning secrets-kv-sealed" role="status">
            <span>{d.undecryptable}</span>
          </div>
        ) : (
          <div className="secrets-kv">
            <div className="secrets-kv-head" aria-hidden="true">
              <span>{d.key}</span>
              <span>{d.value}</span>
              <span />
              <span />
            </div>
            {form.rows.map((row) => {
              const base = rowInputId(row.id);
              const error = failureAt(row.id);
              // 行内错误标在出错的那个控件上（键空 / 重复 → 键框，值空 → 值框）。
              const errorOnValue = error !== null && failure?.field === 'value';
              return (
                <div
                  key={row.id}
                  className={`secrets-kv-row${row.removed ? ' secrets-kv-row--removed' : ''}`}
                  data-kv-row={row.key}
                >
                  {row.existing ? (
                    <div className="secrets-kv-existing" title={row.key}>
                      <span className="pc-mono secrets-ellipsis">{row.key}</span>
                    </div>
                  ) : (
                    <Input
                      className="pc-mono"
                      id={base}
                      type="text"
                      autoComplete="off"
                      spellCheck={false}
                      placeholder={d.key}
                      aria-label={d.key}
                      value={row.key}
                      onChange={(event) => patchRow(row.id, { key: event.target.value })}
                      disabled={busy}
                      aria-invalid={error && !errorOnValue ? true : undefined}
                      aria-describedby={error && !errorOnValue ? `${base}-error` : undefined}
                    />
                  )}
                  {row.multiline ? (
                    <Input.TextArea
                      id={row.existing ? base : `${base}-value`}
                      rows={3}
                      autoComplete="off"
                      spellCheck={false}
                      aria-label={d.value}
                      placeholder={row.existing ? d.configured : undefined}
                      value={row.value}
                      onChange={(event) => patchRow(row.id, { value: event.target.value })}
                      disabled={busy || row.removed}
                      aria-invalid={errorOnValue ? true : undefined}
                      aria-describedby={errorOnValue ? `${base}-error` : undefined}
                    />
                  ) : (
                    <Input.Password
                      id={row.existing ? base : `${base}-value`}
                      autoComplete="new-password"
                      spellCheck={false}
                      aria-label={d.value}
                      placeholder={row.existing ? d.configured : undefined}
                      value={row.value}
                      onChange={(event) => patchRow(row.id, { value: event.target.value })}
                      disabled={busy || row.removed}
                      aria-invalid={errorOnValue ? true : undefined}
                      aria-describedby={errorOnValue ? `${base}-error` : undefined}
                    />
                  )}
                  <Button
                    htmlType="button"
                    onClick={() => patchRow(row.id, { multiline: !row.multiline })}
                    disabled={busy || row.removed}
                    aria-pressed={row.multiline}
                    title={row.multiline ? d.singleline : d.multiline}
                    type="text"
                    size="small"
                  >
                    {row.multiline ? d.singleline : d.multiline}
                  </Button>
                  {row.existing && row.removed ? (
                    <Button
                      htmlType="button"
                      onClick={() => patchRow(row.id, { removed: false })}
                      disabled={busy}
                      type="text"
                      size="small"
                    >
                      {d.restoreRow}
                    </Button>
                  ) : (
                    <Button
                      htmlType="button"
                      className="secrets-delete"
                      onClick={() => {
                        setForm((prev) => kvRemoveRow(prev, row.id));
                        if (failure?.rowId === row.id) setFailure(null);
                      }}
                      disabled={busy}
                      type="text"
                      size="small"
                    >
                      {d.removeRow}
                    </Button>
                  )}
                  {error ? (
                    <div className="secrets-field-error secrets-kv-row-error" id={`${base}-error`} role="alert">
                      {error}
                    </div>
                  ) : null}
                </div>
              );
            })}
            <Button
              htmlType="button"
              type="dashed"
              block
              icon={<Plus size={14} />}
              onClick={() => {
                seq.current += 1;
                setForm((prev) => kvAddRow(prev, `r${seq.current}`));
              }}
              disabled={busy || form.rows.length >= KV_MAX_ROWS}
            >
              {d.addRow}
            </Button>
          </div>
        )}
      </AppForm>
      {failure && failure.rowId === null ? (
        <div className="callout callout--danger pc-dialog-alert" role="alert">
          <span>{failure.message}</span>
        </div>
      ) : null}
    </AppDialog>
  );
}
