/**
 * 凭据配置页的两个弹窗：新建 / 编辑令牌（SecretDialog）与删除确认（SecretDeleteDialog）。
 *
 * SecretDialog **只管令牌类**（键值对类在 SecretsPage.kv.tsx），同时供代码仓库页嵌套使用，props 即设计稿 §12.2 的签名：
 * - `secret` 有值 = 编辑。密码留空 = 保留原值；密码留空时 Origin 输入禁用（令牌与 origin 是一对，§2.1），
 *   改了 Origin 就清空密码框并要求重填；提交体在密码为空时不带 `secret`（`null` 是 400，永不发送）。
 * - `originLocked`：Origin 只读，显示「将发送到 <origin>」（仓库弹窗按仓库地址预填）。
 * - 项目 id 取自 useProjectLayer()，调用方不用传；保存成功只回调 onSaved，由调用方把 open 置 false
 *   （AppDialog 据此关闭并把焦点还给触发按钮）。
 * - 保存失败显示在弹窗内：服务端按字段报的错（`invalid_<field>` 且 `data.field` 是表单字段）落在字段下，
 *   其余进底部 callout；本地必填校验同样落在字段下并把焦点移过去。出错字段一经修改就清掉它下面的错误
 *   （下一次提交再校验），与仓库弹窗同一做法。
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
import type { Secret, TokenSecret, TokenSecretInput } from '../shared/types';
import { secretsCopy } from './SecretsPage.copy';
import '../shared/shared.css';
import './SecretsPage.css';
import { Button, DatePicker, Input } from 'antd';
import dayjs from 'dayjs';


/* ---------- 新建 / 编辑（令牌） ---------- */

export interface SecretDialogProps {
  /** 是否打开。 */
  open: boolean;
  /** 有值 = 编辑。 */
  secret?: TokenSecret | null;
  /** 从仓库弹窗打开时预填的 origin。 */
  presetOrigin?: string;
  /** true 时 Origin 只读，显示「将发送到 <origin>」。 */
  originLocked?: boolean;
  /** 用户关闭（取消 / Esc / 遮罩 / 右上角）。 */
  onClose: () => void;
  /** 保存成功：调用方据此把 open 置 false 并刷新自己的列表。 */
  onSaved: (secret: TokenSecret) => void;
}

type FieldName = 'name' | 'origin' | 'username' | 'secret' | 'expiresOn' | 'description';
const FIELD_NAMES: readonly FieldName[] = ['name', 'origin', 'username', 'secret', 'expiresOn', 'description'];

interface SecretForm {
  name: string;
  description: string;
  origin: string;
  username: string;
  secret: string;
  /** `<input type="date">` 的值：`YYYY-MM-DD`，空串 = 未填。 */
  expiresOn: string;
}

interface Failure {
  /** 落在哪个字段下；null = 显示在弹窗底部的 callout。 */
  field: FieldName | null;
  message: string;
}

function initialForm(secret: TokenSecret | null | undefined, presetOrigin: string | undefined): SecretForm {
  if (secret) {
    return {
      name: secret.name,
      description: secret.description,
      origin: secret.origin,
      username: secret.username,
      // 密码永不回显：编辑态留空，提交时缺省 = 保留原值。
      secret: '',
      expiresOn: secret.expiresOn ?? '',
    };
  }
  return { name: '', description: '', origin: presetOrigin ?? '', username: '', secret: '', expiresOn: '' };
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
  return (FIELD_NAMES as readonly string[]).includes(camel) ? (camel as FieldName) : null;
}

/** 本地只查「必填是否为空」；格式以服务端为准（它按字段报错）。 */
function missingField(form: SecretForm, editing: boolean, originalOrigin: string): FieldName | null {
  if (!form.name.trim()) return 'name';
  if (!form.origin.trim()) return 'origin';
  if (form.secret.trim()) return null;
  if (!editing) return 'secret';
  // 编辑：留空 = 保留原值，但换了 origin 就必须重填（§2.1 secret_origin_requires_value）。
  return form.origin.trim() !== originalOrigin ? 'secret' : null;
}

/**
 * 弹窗表单项：label 与必填星号走 AppFormItem（antd 纵向表单，AppDialog 的 portal 面板自带 .secrets-dialog 作用域）；
 * 逐字段的错误提示沿用弹窗自己的 id 关联（aria-describedby 与焦点迁移都指向 `${id}-error`），
 * 渲染在控件下方、同一 Form.Item 的内容区里。
 */
function DialogItem({
  id,
  label,
  required,
  error,
  labelled = true,
  children,
}: {
  id?: string;
  label: string;
  required?: boolean;
  error?: string | null;
  /** 只读展示（不是可标注的控件）时不写 id（label 的 htmlFor 由 AppFormItem 按 id 输出）。 */
  labelled?: boolean;
  children: ReactNode;
}) {
  return (
    <AppFormItem id={labelled ? id : undefined} htmlFor={labelled ? id : undefined} label={label} required={required}>
      {children}
      {error ? (
        <div className="secrets-field-error" id={`${id}-error`} role="alert">
          {error}
        </div>
      ) : null}
    </AppFormItem>
  );
}

export function SecretDialog({
  open,
  secret = null,
  presetOrigin,
  originLocked = false,
  onClose,
  onSaved,
}: SecretDialogProps): JSX.Element | null {
  const { language } = useTheme();
  const { projectId } = useProjectLayer();
  const copy = secretsCopy(language);
  const t = shellCopy(language);
  const uid = useId();
  const formId = `${uid}-form`;
  const editing = secret !== null;
  const originalOrigin = secret?.origin ?? '';

  const [form, setForm] = useState<SecretForm>(() => initialForm(secret, presetOrigin));
  const [busy, setBusy] = useState(false);
  const [failure, setFailure] = useState<Failure | null>(null);
  // 打开（或换了一个 secret / 预填 origin）时重置：render 期间同步派生，首帧就是新表单，不闪上一次的值。
  // 关闭时不重置——否则保存成功后的那一帧，编辑弹窗会先变成一张空的「新建密钥」再消失；只清掉令牌明文，
  // 不让它一直留在 state 里（密码框是 type="password"，那一帧清空看不出来）。
  const [opened, setOpened] = useState({ open, secret, presetOrigin });
  if (opened.open !== open || opened.secret !== secret || opened.presetOrigin !== presetOrigin) {
    setOpened({ open, secret, presetOrigin });
    if (open) {
      setForm(initialForm(secret, presetOrigin));
      setBusy(false);
      setFailure(null);
    } else {
      setForm((prev) => (prev.secret ? { ...prev, secret: '' } : prev));
    }
  }

  // 提交途中父组件一重渲染就会换掉回调：以 ref 取最新值。
  const onSavedRef = useRef(onSaved);
  onSavedRef.current = onSaved;

  /** 出错的字段一经修改，就清掉它下面的错误（下一次提交再校验）。 */
  const clearErrorOf = (field: keyof SecretForm) => {
    if (failure?.field === field) setFailure(null);
  };

  const set = <K extends keyof SecretForm>(key: K, value: SecretForm[K]) => {
    setForm((prev) => ({ ...prev, [key]: value }));
    clearErrorOf(key);
  };

  /** 编辑态改 Origin：令牌与 origin 是一对，换了 origin 就清空密码框、要求重填。 */
  const changeOrigin = (value: string) => {
    setForm((prev) =>
      editing && prev.secret && value.trim() !== originalOrigin
        ? { ...prev, origin: value, secret: '' }
        : { ...prev, origin: value },
    );
    clearErrorOf('origin');
  };

  // 密码留空（= 保留原值）时 Origin 不可改；已经改过的 Origin 保持可编辑，否则每敲一个字符都会被锁住。
  const originDisabled = editing && !form.secret.trim() && form.origin.trim() === originalOrigin;
  const originChanged = editing && form.origin.trim() !== originalOrigin;
  const tokenRequired = !editing || originChanged;

  const idOf = (field: FieldName) => `${uid}-${field}`;
  const errorOf = (field: FieldName) => (failure?.field === field ? failure.message : null);
  const invalid = (field: FieldName) => (failure?.field === field ? true : undefined);
  const describedBy = (field: FieldName) => (failure?.field === field ? `${idOf(field)}-error` : undefined);
  const messageFor = (field: FieldName): string =>
    field === 'name'
      ? copy.errors.nameRequired
      : field === 'origin'
        ? copy.errors.originRequired
        : originChanged
          ? copy.errors.originRequiresValue
          : copy.errors.tokenRequired;

  // 错误落在字段下时把焦点移过去：提交途中控件是 disabled 的，等这次提交状态渲染完再移才生效。
  useEffect(() => {
    if (!failure?.field) return;
    document.getElementById(idOf(failure.field))?.focus();
  }, [failure]);

  const submit = async () => {
        if (busy || !projectId) return;
    const missing = missingField(form, editing, originalOrigin);
    if (missing) {
      setFailure({ field: missing, message: messageFor(missing) });
      return;
    }
    setBusy(true);
    setFailure(null);
    const input: TokenSecretInput = {
      name: form.name.trim(),
      description: form.description.trim(),
      origin: form.origin.trim(),
      username: form.username.trim(),
      expiresOn: form.expiresOn || null,
      ...(form.secret.trim() ? { secret: form.secret } : {}),
    };
    try {
      const saved = secret
        ? await projectConfigApi.updateSecret(projectId, secret.id, input)
        : await projectConfigApi.createSecret(projectId, input);
      // 列表接口按请求体回令牌类的 item：在边界处收窄再交给调用方（键值对走 KvSecretDialog）。
      if (saved.kind !== 'token') throw new Error('unexpected secret kind in the response');
      onSavedRef.current(saved);
    } catch (err) {
      const field = fieldOf(err);
      setFailure({ field, message: configErrorMessage(err, language) });
    } finally {
      setBusy(false);
    }
  };

  const d = copy.dialog;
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
          <Button htmlType="submit" form={formId} className="btn btn-primary" data-onboarding="secret-submit" disabled={busy} type="primary">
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
            aria-invalid={invalid('name')}
            aria-describedby={describedBy('name')}
          />
        </DialogItem>

        <DialogItem id={idOf('origin')} label={d.origin} required error={errorOf('origin')} labelled={!originLocked}>
          {originLocked ? (
            <div className="secrets-readonly" id={idOf('origin')} title={form.origin}>
              <span className="pc-mono secrets-readonly-value">{form.origin}</span>
            </div>
          ) : (
            <Input
              id={idOf('origin')}
              type="text"
              className="pc-mono"
              autoComplete="off"
              spellCheck={false}
              placeholder={d.originPlaceholder}
              value={form.origin}
              onChange={(event) => changeOrigin(event.target.value)}
              disabled={busy || originDisabled}
              aria-required="true"
              aria-invalid={invalid('origin')}
              aria-describedby={describedBy('origin')}
            />
          )}
        </DialogItem>

        <div className="secrets-grid">
          <DialogItem id={idOf('username')} label={d.username} error={errorOf('username')}>
            <Input
              id={idOf('username')}
              type="text"
              autoComplete="off"
              spellCheck={false}
              placeholder={d.usernamePlaceholder}
              value={form.username}
              onChange={(event) => set('username', event.target.value)}
              disabled={busy}
              aria-invalid={invalid('username')}
              aria-describedby={describedBy('username')}
            />
          </DialogItem>

          <DialogItem id={idOf('expiresOn')} label={d.expiry} error={errorOf('expiresOn')}>
            <DatePicker
              id={idOf('expiresOn')}
              value={form.expiresOn ? dayjs(form.expiresOn) : null}
              onChange={(date) => set('expiresOn', date ? date.format('YYYY-MM-DD') : '')}
              disabled={busy}
              aria-invalid={invalid('expiresOn')}
              aria-describedby={describedBy('expiresOn')}
            />
          </DialogItem>
        </div>

        <DialogItem id={idOf('secret')} label={d.token} required={tokenRequired} error={errorOf('secret')}>
          <Input.Password
            id={idOf('secret')}
            autoComplete="new-password"
            spellCheck={false}
            /* 留空保留原值只对「Origin 未改」成立：换了 Origin 之后令牌是必填，不再提示可以留空。 */
            placeholder={editing && !originChanged ? d.tokenKeepPlaceholder : undefined}
            value={form.secret}
            onChange={(event) => set('secret', event.target.value)}
            disabled={busy}
            aria-required={tokenRequired ? 'true' : undefined}
            aria-invalid={invalid('secret')}
            aria-describedby={describedBy('secret')}
          />
        </DialogItem>

        <DialogItem id={idOf('description')} label={d.description} error={errorOf('description')}>
          <Input.TextArea
            id={idOf('description')}
            rows={3}
            value={form.description}
            onChange={(event) => set('description', event.target.value)}
            disabled={busy}
            aria-invalid={invalid('description')}
            aria-describedby={describedBy('description')}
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

/* ---------- 删除确认 ---------- */

export interface SecretDeleteDialogProps {
  /** 是否打开。 */
  open: boolean;
  /** 待删除的密钥；关闭后传 null。 */
  secret: Secret | null;
  /** 用户关闭（取消 / Esc / 遮罩 / 右上角），以及确认成功之后。 */
  onClose: () => void;
  /** 点确认（只在未被引用时可点）：resolve 后自动关闭；reject 则留在弹窗内显示原因。 */
  onConfirm: () => Promise<void>;
}

export function SecretDeleteDialog({ open, secret, onClose, onConfirm }: SecretDeleteDialogProps): JSX.Element | null {
  const { language } = useTheme();
  const copy = secretsCopy(language);
  const t = shellCopy(language);
  const [running, setRunning] = useState(false);
  const [failure, setFailure] = useState<string | null>(null);
  const errorId = useId();
  const onCloseRef = useRef(onClose);
  const onConfirmRef = useRef(onConfirm);
  onCloseRef.current = onClose;
  onConfirmRef.current = onConfirm;

  // 只在「打开」时重置，不在提交过程中清掉提交中状态与错误提示。
  useEffect(() => {
    if (open) {
      setRunning(false);
      setFailure(null);
    }
  }, [open]);

  // 关闭的那一帧 secret 已是 null：沿用最后一份，标题与正文不在弹窗消失前闪空。
  const [lastSeen, setLastSeen] = useState(secret);
  if (secret && secret !== lastSeen) setLastSeen(secret);
  const shown = secret ?? lastSeen;

  const busy = running;
  // 被引用时按钮禁用并列出引用方名称（令牌列出仓库、数据库凭证列出环境；服务端仍强校验 409 secret_in_use）。
  const referenced =
    shown?.kind === 'database'
      ? shown.referencedBy.map((name) => ({ key: name, name }))
      : (shown?.kind === 'token' ? shown.referencedBy : []).map((repo) => ({
          key: repo.repoId,
          name: repo.repoName,
        }));
  const blocked = referenced.length > 0;

  const cancel = () => {
    if (!busy) onCloseRef.current();
  };

  const confirm = async () => {
    if (busy || blocked) return;
    setRunning(true);
    setFailure(null);
    try {
      await onConfirmRef.current();
      onCloseRef.current();
    } catch (err) {
      setFailure(configErrorMessage(err, language));
    } finally {
      setRunning(false);
    }
  };

  return (
    <AppDialog
      open={open}
      onClose={cancel}
      title={shown ? copy.remove.title(shown.name) : ''}
      size="sm"
      busy={busy}
      className="secrets-dialog"
      footer={
        <>
          <Button htmlType="button" className="btn" onClick={cancel} disabled={busy} data-autofocus>
            {t.cancel}
          </Button>
          <Button
            htmlType="button"
            className="btn btn-danger"
            onClick={() => void confirm()}
            disabled={busy || blocked}
            aria-describedby={failure ? errorId : undefined}
           danger>
            {running ? `${copy.remove.confirm}…` : copy.remove.confirm}
          </Button>
        </>
      }
    >
      {shown ? (
        <div className="dialog-text dialog-text--wrap">
          {blocked ? copy.remove.referenced : copy.remove.message}
          {blocked ? (
            <ul>
              {referenced.map((item) => (
                <li key={item.key}>{item.name}</li>
              ))}
            </ul>
          ) : null}
        </div>
      ) : null}
      {failure ? (
        <div className="callout callout--danger pc-dialog-alert" id={errorId} role="alert">
          <span>{failure}</span>
        </div>
      ) : null}
    </AppDialog>
  );
}
