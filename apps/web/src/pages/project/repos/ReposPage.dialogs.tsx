/**
 * 代码仓库页的两个弹窗：关联 / 编辑仓库（RepoDialog）与解除关联确认（UnlinkDialog）（设计稿 §8.4）。
 *
 * RepoDialog 没有「验证」按钮，保存即解析远端：
 * - 解析期间弹窗 busy，按钮显示「解析远端…」；失败（400 / 409 / 502 / 503，含 remote_*）留在弹窗内显示原因；
 *   成功只回调 onSaved，由调用方把 state 置 null（AppDialog 据此关闭并把焦点还给触发按钮），不再追加同步请求。
 * - 名称预填地址末段（去小写 .git），用户改过名称后不再跟随；编辑态从不自动改名（改地址不自动改名，§2.2）。
 * - 凭据下拉只列 origin 与当前地址一致的密钥。已选的密钥换了地址后不同源时仍留在选项里——如实显示当前选择，
 *   提交由服务端报 secret_origin_mismatch，不静默摘除（§7.2）。有 project.secret.manage 时末项是「新建密钥…」，
 *   打开嵌套的 SecretDialog（Origin 只读、预填当前地址的 origin），创建成功后自动选中。它与外层弹窗平级渲染，
 *   不做外层 AppDialog 的 React 后代（原因见渲染处的注释）。
 */
import React, { useEffect, useId, useRef, useState } from 'react';
import { ApiError } from '../../../lib/api';
import { AppDialog } from '../../../host/AppDialog';
import { AppForm, AppFormItem } from '../../../components/form';
import { shellCopy, type Language } from '../../../host/i18n';
import { useProjectLayer } from '../../../host/projectLayerContext';
import { useTheme } from '../../../host/ThemeProvider';
import { projectConfigApi } from '../shared/api';
import { configErrorMessage } from '../shared/configErrors';
import { ConfirmDialog } from '../shared/ConfirmDialog';
import type { Repo, RepoInput, Secret } from '../shared/types';
import { SecretDialog } from '../secrets/SecretsPage.dialogs';
import { reposCopy } from './ReposPage.copy';
import { Button, Input, Select } from 'antd';


/* ---------- 关联 / 编辑 ---------- */

export type RepoDialogState = { mode: 'create' } | { mode: 'edit'; repo: Repo };

type FieldName = 'url' | 'name' | 'description';
const FIELD_NAMES: readonly FieldName[] = ['url', 'name', 'description'];

interface RepoForm {
  url: string;
  name: string;
  /** 所选密钥 id；空串 = 不使用凭据。 */
  secretId: string;
  description: string;
}

interface Failure {
  /** 落在哪个字段下；null = 显示在弹窗底部的 callout。 */
  field: FieldName | null;
  message: string;
}

/** 凭据下拉的一项：密钥，或编辑时行里带的凭据（密钥列表到货前先用它占位，没有 origin 也不参与同源匹配）。 */
interface CredentialOption {
  id: string;
  name: string;
  origin?: string;
}

/** 下拉里两个动作项的值（密钥 id 是 `sec-<uuid>`，不会撞）。 */
const NO_SECRET = '';
const NEW_SECRET = '__new__';

const EMPTY_FORM: RepoForm = { url: '', name: '', secretId: '', description: '' };

function formOf(repo: Repo): RepoForm {
  return {
    url: repo.url,
    name: repo.name,
    secretId: repo.credential?.id ?? '',
    description: repo.description,
  };
}

/** 地址末段（去小写 .git 与尾斜杠）：名称预填值，与服务端的推导规则一致（§2.2）；解析不出地址时为空串。 */
function nameHintOf(raw: string): string {
  let path: string;
  try {
    path = new URL(raw.trim()).pathname;
  } catch {
    return '';
  }
  path = path.replace(/\/+$/, '');
  return path.slice(path.lastIndexOf('/') + 1).replace(/\.git$/, '');
}

/**
 * 地址的 origin（`scheme://主机[:端口]`，默认端口省略）——与密钥的 origin 同一写法（§2.1、§6.2），
 * 凭据下拉据此筛同源密钥；不是 HTTP(S) 或解析不了时为 null。
 */
function originOf(raw: string): string | null {
  let url: URL;
  try {
    url = new URL(raw.trim());
  } catch {
    return null;
  }
  if (url.protocol !== 'http:' && url.protocol !== 'https:') return null;
  const host = url.hostname.replace(/\.+$/, '');
  return `${url.protocol}//${host}${url.port ? `:${url.port}` : ''}`;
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

/** 保存失败的文案：已知错误码走本地双语；改地址被进行中版本的锚点挡住（repo_in_use）时列出这些版本（`data.anchoredBy`）。 */
function describeSaveError(error: unknown, language: Language): string {
  const message = configErrorMessage(error, language);
  if (!(error instanceof ApiError) || error.code !== 'repo_in_use') return message;
  const payload: unknown = error.payload;
  const data = payload && typeof payload === 'object' ? (payload as { data?: unknown }).data : undefined;
  const anchored = data && typeof data === 'object' ? (data as { anchoredBy?: unknown }).anchoredBy : undefined;
  const names = (Array.isArray(anchored) ? anchored : [])
    .map((item) =>
      item && typeof item === 'object' ? (item as { versionName?: unknown }).versionName : undefined,
    )
    .filter((name): name is string => typeof name === 'string');
  return names.length ? reposCopy(language).dialog.inUseVersions(message, names) : message;
}

/**
 * 弹窗表单项：label 与必填星号走 AppFormItem（antd 纵向表单，AppDialog 的 portal 面板自带 .repos-dialog 作用域）；
 * antd 6 无 name 的表单项不自动关联 label，显式传 htmlFor。逐字段的错误提示沿用弹窗自己的 id 关联
 * （aria-describedby 与焦点迁移都指向 `${id}-error`），渲染在控件下方、同一 Form.Item 的内容区里。
 */
function DialogItem({
  id,
  label,
  required = false,
  error,
  children,
}: {
  id: string;
  label: string;
  required?: boolean;
  error?: string | null;
  children: React.ReactNode;
}) {
  return (
    <AppFormItem id={id} htmlFor={id} label={label} required={required}>
      {children}
      {error ? (
        <div className="repos-field-error" id={`${id}-error`} role="alert">
          {error}
        </div>
      ) : null}
    </AppFormItem>
  );
}

export interface RepoDialogProps {
  /** null = 关闭。 */
  state: RepoDialogState | null;
  /** 有 project.secret.manage：凭据下拉末项给「新建密钥…」。 */
  canSecret: boolean;
  /** 用户关闭（取消 / Esc / 遮罩 / 右上角）。 */
  onClose: () => void;
  /** 保存成功（远端已解析并落库）：调用方据此把 state 置 null 并更新列表。 */
  onSaved: (repo: Repo, mode: 'create' | 'edit') => void;
}

export function RepoDialog({ state, canSecret, onClose, onSaved }: RepoDialogProps) {
  const { language } = useTheme();
  const { projectId } = useProjectLayer();
  const copy = reposCopy(language);
  const t = shellCopy(language);
  const d = copy.dialog;
  const uid = useId();
  const formId = `${uid}-form`;
  const idOf = (field: FieldName | 'credential') => `${uid}-${field}`;
  const editing = state?.mode === 'edit' ? state.repo : null;

  const [form, setForm] = useState<RepoForm>(EMPTY_FORM);
  /** 用户改过名称后，地址变化不再重设预填值；编辑态一打开就是 true（改地址不自动改名）。 */
  const [nameEdited, setNameEdited] = useState(false);
  const [busy, setBusy] = useState(false);
  const [failure, setFailure] = useState<Failure | null>(null);
  const [secrets, setSecrets] = useState<Secret[] | null>(null);
  const [secretsFailure, setSecretsFailure] = useState<string | null>(null);
  const [secretsTick, setSecretsTick] = useState(0);
  const [secretOpen, setSecretOpen] = useState(false);

  // 打开（或换了一个仓库）时重置：render 期间同步派生，首帧就是新表单，不闪上一次的值。
  const [opened, setOpened] = useState(state);
  if (opened !== state) {
    setOpened(state);
    setForm(editing ? formOf(editing) : EMPTY_FORM);
    setNameEdited(editing !== null);
    setBusy(false);
    setFailure(null);
    setSecrets(null);
    setSecretsFailure(null);
    setSecretOpen(false);
  }

  // 提交途中父组件一重渲染就会换掉回调：以 ref 取最新值。
  const onCloseRef = useRef(onClose);
  const onSavedRef = useRef(onSaved);
  onCloseRef.current = onClose;
  onSavedRef.current = onSaved;

  // 弹窗打开时拉密钥列表（凭据下拉要用）：先渲染表单，结果到货再填。在途请求缓存在组件实例的 ref 里：
  // 开发态 StrictMode 把 effect 调两次时共用同一个请求，不重复发。ref 随实例走（页面本体按项目重挂、
  // 换账号随壳层重挂），不做模块级 / 进程级的共享缓存。
  const secretsRequest = useRef<Promise<Secret[]> | null>(null);
  useEffect(() => {
    if (!state || !projectId) return undefined;
    let alive = true;
    let request = secretsRequest.current;
    if (!request) {
      request = projectConfigApi
        .listSecrets(projectId)
        .then((result) => (Array.isArray(result?.items) ? result.items : []))
        .finally(() => {
          if (secretsRequest.current === request) secretsRequest.current = null;
        });
      secretsRequest.current = request;
    }
    request.then(
      (items) => {
        if (alive) setSecrets(items);
      },
      (err: unknown) => {
        if (alive) setSecretsFailure(configErrorMessage(err, language));
      },
    );
    return () => {
      alive = false;
    };
    // language 只用来翻译失败原因，不作为依赖：弹窗开着时切换语言不该重拉列表。
  }, [state, projectId, secretsTick]);

  /** 出错的字段一经修改，就清掉它下面的错误（下一次提交再校验）。 */
  const clearErrorOf = (field: keyof RepoForm) => {
    if (failure?.field === field) setFailure(null);
  };

  const set = <K extends keyof RepoForm>(key: K, value: RepoForm[K]) => {
    setForm((prev) => ({ ...prev, [key]: value }));
    clearErrorOf(key);
  };

  const changeUrl = (value: string) => {
    setForm((prev) =>
      nameEdited ? { ...prev, url: value } : { ...prev, url: value, name: nameHintOf(value) },
    );
    clearErrorOf('url');
  };

  const origin = originOf(form.url);
  // 密钥列表还没到货时，编辑态先用行里带的凭据占位，下拉如实显示当前选择。
  const pool: CredentialOption[] = [...(secrets ?? []).filter((item) => item.kind === 'token')];
  const current = editing?.credential ?? null;
  if (current && !pool.some((item) => item.id === current.id)) pool.push(current);
  const matching = origin ? pool.filter((item) => item.origin === origin) : [];
  const selected = pool.find((item) => item.id === form.secretId);
  const options = selected && !matching.some((item) => item.id === selected.id) ? [...matching, selected] : matching;
  const secretsLoading = state !== null && secrets === null && secretsFailure === null;

  const changeCredential = (next: string) => {
    // 「新建密钥…」只是动作项：受控值不变（下拉选回原来的项），打开嵌套弹窗。
    if (next === NEW_SECRET) setSecretOpen(true);
    else set('secretId', next);
  };

  const errorOf = (field: FieldName) => (failure?.field === field ? failure.message : null);
  const invalid = (field: FieldName) => (failure?.field === field ? true : undefined);
  const describedBy = (field: FieldName) => (failure?.field === field ? `${idOf(field)}-error` : undefined);

  // 字段级错误一出现就把焦点移过去（本地必填校验与服务端按字段报的错一视同仁）。放在 effect 里是因为提交中
  // 输入框是禁用的：要等 busy 解除后的那一次提交再移，提交回调里直接 focus 会被忽略。
  useEffect(() => {
    if (failure?.field) document.getElementById(idOf(failure.field))?.focus();
  }, [failure]);

  const submit = async () => {
        if (busy || !state || !projectId) return;
    const url = form.url.trim();
    const name = form.name.trim();
    if (!url) {
      setFailure({ field: 'url', message: copy.errors.urlRequired });
      return;
    }
    if (!name) {
      setFailure({ field: 'name', message: copy.errors.nameRequired });
      return;
    }
    setBusy(true);
    setFailure(null);
    // 文本一律给出（"" = 清空）。创建时不使用凭据就缺省 secretId；编辑是部分合并，null = 清空凭据。
    const base: RepoInput = {
      url,
      name,
      description: form.description.trim(),
    };
    const input: RepoInput =
      state.mode === 'edit'
        ? { ...base, secretId: form.secretId || null }
        : { ...base, ...(form.secretId ? { secretId: form.secretId } : {}) };
    try {
      const saved =
        state.mode === 'edit'
          ? await projectConfigApi.updateRepo(projectId, state.repo.id, input)
          : await projectConfigApi.createRepo(projectId, input);
      onSavedRef.current(saved, state.mode);
    } catch (err) {
      setFailure({ field: fieldOf(err), message: describeSaveError(err, language) });
    } finally {
      setBusy(false);
    }
  };

  return (
    <>
      <AppDialog
        open={state !== null}
        onClose={() => onCloseRef.current()}
        title={editing ? d.editTitle : d.createTitle}
        busy={busy}
        className="repos-dialog"
        footer={
          <>
            <Button htmlType="button" className="btn" onClick={() => onCloseRef.current()} disabled={busy}>
              {t.cancel}
            </Button>
            {/* 页脚在 <Form> 之外，用 form 属性关联：输入框里按回车即可提交。 */}
            <Button htmlType="submit" form={formId} className="btn btn-primary" data-onboarding="repo-submit" disabled={busy} type="primary">
              {busy ? d.submitting : editing ? t.save : d.submitCreate}
            </Button>
          </>
        }
      >
        <AppForm id={formId} noValidate onFinish={() => void submit()}>
          <DialogItem id={idOf('url')} label={d.url} required error={errorOf('url')}>
            <Input
              className="input pc-mono"
              id={idOf('url')}
              type="url"
              data-onboarding="repo-url-input"
              autoComplete="off"
              spellCheck={false}
              placeholder={d.urlPlaceholder}
              maxLength={2048}
              value={form.url}
              onChange={(event) => changeUrl(event.target.value)}
              disabled={busy}
              data-autofocus
              aria-required="true"
              aria-invalid={invalid('url')}
              aria-describedby={describedBy('url')}
            />
          </DialogItem>

          <DialogItem id={idOf('name')} label={d.name} required error={errorOf('name')}>
            <Input
              className="input"
              id={idOf('name')}
              type="text"
              data-onboarding="repo-name-input"
              autoComplete="off"
              maxLength={64}
              value={form.name}
              onChange={(event) => {
                setNameEdited(true);
                set('name', event.target.value);
              }}
              disabled={busy}
              aria-required="true"
              aria-invalid={invalid('name')}
              aria-describedby={describedBy('name')}
            />
          </DialogItem>

          <DialogItem id={idOf('credential')} label={d.credential}>
            <div className="repos-select" data-onboarding="repo-credential-select">
              <Select
                className="select"
                id={idOf('credential')}
                value={form.secretId}
                disabled={busy || secretsLoading}
                onChange={changeCredential}
              >
                <Select.Option value={NO_SECRET}>{d.noCredential}</Select.Option>
                {options.map((item) => (
                  <Select.Option key={item.id} value={item.id}>
                    {item.name}
                  </Select.Option>
                ))}
                {/* 地址解析不出 origin 时不知道令牌会发往哪里：动作项禁用。 */}
                {canSecret ? (
                  <Select.Option value={NEW_SECRET} disabled={!origin}>
                    {d.newSecret}
                  </Select.Option>
                ) : null}
              </Select>
            </div>
          </DialogItem>

          <DialogItem id={idOf('description')} label={d.description} error={errorOf('description')}>
            <Input.TextArea
              className="textarea"
              id={idOf('description')}
              rows={3}
              maxLength={200}
              value={form.description}
              onChange={(event) => set('description', event.target.value)}
              disabled={busy}
              aria-invalid={invalid('description')}
              aria-describedby={describedBy('description')}
            />
          </DialogItem>
        </AppForm>

        {secretsFailure ? (
          <div className="callout callout--danger pc-dialog-alert repos-alert" role="alert">
            <span>{d.secretsLoadFailed(secretsFailure)}</span>
            <Button
              htmlType="button"
              className="btn btn-sm"
              onClick={() => {
                setSecretsFailure(null);
                setSecretsTick((value) => value + 1);
              }}
             size="small">
              {copy.retry}
            </Button>
          </div>
        ) : null}
        {failure && !failure.field ? (
          <div className="callout callout--danger pc-dialog-alert" role="alert">
            <span>{failure.message}</span>
          </div>
        ) : null}
      </AppDialog>

      {/*
       * 新建密钥弹窗与外层 AppDialog 平级渲染，不做它的 React 后代（与设计稿 §8.2「嵌套弹窗渲染在外层弹窗的
       * children 里」相反，实测如下）：嵌套模态的事件与层级容易互相干扰；平级渲染让两个 AppDialog 保持独立，
       * 后渲染的内层弹窗仍开在外层之上。保存成功后自动选中新建的密钥。
       */}
      <SecretDialog
        open={secretOpen}
        presetOrigin={origin ?? undefined}
        originLocked
        onClose={() => setSecretOpen(false)}
        onSaved={(secret) => {
          setSecrets((prev) => (prev?.some((item) => item.id === secret.id) ? prev : [...(prev ?? []), secret]));
          set('secretId', secret.id);
          setSecretOpen(false);
        }}
      />
    </>
  );
}

/* ---------- 解除关联 ---------- */

export interface UnlinkDialogProps {
  /** 待解除关联的仓库；关闭后传 null。 */
  repo: Repo | null;
  /** 用户关闭（取消 / Esc / 遮罩 / 右上角），以及确认成功之后。 */
  onClose: () => void;
  /** 点确认：resolve 后自动关闭；reject 则留在弹窗内显示原因。 */
  onConfirm: (repo: Repo) => Promise<void>;
}

/** 解除关联确认框：列出将受影响的进行中版本（列表项 anchoredBy 里 status === 'active' 的），确认后一次完成（§7.2）。 */
export function UnlinkDialog({ repo, onClose, onConfirm }: UnlinkDialogProps) {
  const { language } = useTheme();
  const copy = reposCopy(language);
  const t = shellCopy(language);
  // 关闭的那一帧 repo 已是 null：沿用最后一份，标题与正文不在弹窗消失前闪空。
  const [lastSeen, setLastSeen] = useState(repo);
  if (repo && repo !== lastSeen) setLastSeen(repo);
  const shown = repo ?? lastSeen;
  const active = (shown?.anchoredBy ?? []).filter((item) => item.status === 'active');

  return (
    <ConfirmDialog
      open={repo !== null}
      title={shown ? copy.unlink.title(shown.name) : ''}
      message={
        shown && active.length > 0 ? (
          <>
            {copy.unlink.affected(active.length)}
            <ul>
              {active.map((item) => (
                <li key={item.versionId}>{item.versionName}</li>
              ))}
            </ul>
          </>
        ) : (
          copy.unlink.message
        )
      }
      confirmLabel={copy.unlink.confirm}
      cancelLabel={t.cancel}
      tone="danger"
      className="repos-dialog"
      onConfirm={() => (shown ? onConfirm(shown) : Promise.resolve())}
      onClose={onClose}
    />
  );
}
