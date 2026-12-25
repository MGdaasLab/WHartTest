/**
 * API 密钥页的两个弹窗：新建令牌（表单 → 「令牌只显示这一次」态）与撤销确认（撤销即删除，没有单独的删除）。
 *
 * 新建弹窗同一 AppDialog 两态（照节点接入弹窗）：提交成功后切到已签发态展示明文 + 复制，关闭即清空明文；
 * 已签发态的明文只显示这一次，遮罩点击不关闭（closeOnBackdrop={!issued}，避免误触后再也拿不到），Esc / × / 完成仍可关。
 * 明文只存在本组件的 state 里，只经 onCreated 把 record 交给页面刷新列表，页面拿不到 rawToken。
 * 失败显示在弹窗内：本地必填校验落在字段下，服务端错误进底部 callout。
 * 弹窗都一直挂载、用 open 切换：关闭时 AppDialog 才能把焦点还给触发按钮。
 */
import { useEffect, useId, useRef, useState } from 'react';
import { copyText } from '../../../../lib/clipboard';
import { AppDialog } from '../../../../host/AppDialog';
import { shellCopy } from '../../../../host/i18n';
import { useTheme } from '../../../../host/ThemeProvider';
import { formatOperationTs } from '../../../security/OperationLogs.api';
import { describeApikeyError, apikeyApi } from './ApiKeyManagement.api';
import { apikeysCopy } from './ApiKeyManagement.copy';
import { ApikeyScopes } from './ApiKeyScopes';
import {
  APIKEY_DEFAULT_EXPIRY_DAYS,
  APIKEY_EXPIRY_OPTIONS,
  groupApikeyScopes,
} from './ApiKeyManagement.types';
import type { ApikeyCreated, ApikeyRecord, ApikeyScope } from './ApiKeyManagement.types';
import { Button, Form, Input, Radio } from 'antd';


/* ---------- 新建令牌 ---------- */

export interface ApiKeyCreateDialogProps {
  open: boolean;
  onClose: () => void;
  /** 签发成功：页面据此刷新列表并提示；弹窗留在已签发态，直到用户关闭。 */
  onCreated: (created: ApikeyCreated) => void;
}

type FieldName = 'name' | 'scopes';

export function ApiKeyCreateDialog({ open, onClose, onCreated }: ApiKeyCreateDialogProps) {
  const { language, dateFormat } = useTheme();
  const copy = apikeysCopy(language);
  const d = copy.dialog;
  const t = shellCopy(language);
  const uid = useId();
  const formId = `${uid}-form`;
  const nameId = `${uid}-name`;
  const nameErrorId = `${uid}-name-error`;
  const scopesErrorId = `${uid}-scopes-error`;
  const scopesRootId = `${uid}-scope-all`;
  const alertId = `${uid}-alert`;
  const tokenInputId = `${uid}-token`;
  const copyStateId = `${uid}-copy-state`;

  const [name, setName] = useState('');
  const [expiresDays, setExpiresDays] = useState<number>(APIKEY_DEFAULT_EXPIRY_DAYS);
  const [selected, setSelected] = useState<string[]>([]);
  const [scopes, setScopes] = useState<ApikeyScope[] | null>(null);
  const [scopesFailure, setScopesFailure] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  /** 落在哪个字段下；null = 显示在弹窗底部的 callout。 */
  const [fieldError, setFieldError] = useState<FieldName | null>(null);
  const [failure, setFailure] = useState<string | null>(null);
  const [issued, setIssued] = useState<ApikeyCreated | null>(null);
  const [copied, setCopied] = useState<'ok' | 'fail' | null>(null);

  // 打开时重置：render 期间同步派生，首帧就是新表单，不闪上一次的值。
  const [opened, setOpened] = useState(open);
  if (opened !== open) {
    setOpened(open);
    if (open) {
      setName('');
      setExpiresDays(APIKEY_DEFAULT_EXPIRY_DAYS);
      setSelected([]);
      setBusy(false);
      setFieldError(null);
      setFailure(null);
      setIssued(null);
      setCopied(null);
    }
  }

  // 关闭即清空明文。放在 effect 里等 Modal 关掉后再清，不在关闭那一帧闪回表单。
  useEffect(() => {
    if (!open) {
      setIssued(null);
      setCopied(null);
    }
  }, [open]);

  // 范围目录只在第一次打开时拉一次（服务端是一份常量）；拉失败留在弹窗里，下次打开再试。
  useEffect(() => {
    if (!open || scopes) return undefined;
    let alive = true;
    setScopesFailure(null);
    apikeyApi
      .scopes()
      .then((items) => {
        if (alive) setScopes(items);
      })
      .catch((err: unknown) => {
        if (alive) setScopesFailure(describeApikeyError(err, language));
      });
    return () => {
      alive = false;
    };
  }, [open, scopes, language]);

  useEffect(() => {
    if (!copied) return undefined;
    const timer = window.setTimeout(() => setCopied(null), 2000);
    return () => window.clearTimeout(timer);
  }, [copied]);

  // 字段级报错落在哪个字段下，就把焦点移过去：提交途中控件是 disabled 的，等这次提交状态渲染完再移才生效。
  useEffect(() => {
    if (fieldError === 'name') document.getElementById(nameId)?.focus();
    if (fieldError === 'scopes') document.getElementById(scopesRootId)?.focus();
  }, [fieldError, nameId, scopesRootId]);

  // 切到已签发态时 AppDialog 不会重新找初始焦点（它只在 open 时找一次）：把焦点放到令牌框并全选，Ctrl+C 即可复制。
  useEffect(() => {
    if (issued) document.getElementById(tokenInputId)?.focus();
  }, [issued, tokenInputId]);

  // 提交途中父组件一重渲染就会换掉回调：以 ref 取最新值。
  const onCreatedRef = useRef(onCreated);
  onCreatedRef.current = onCreated;

  const setField = (field: FieldName, value: string) => {
    setName(value);
    if (fieldError === field) setFieldError(null);
    if (failure) setFailure(null);
  };

  const changeScopes = (next: string[]) => {
    setSelected(next);
    if (fieldError === 'scopes') setFieldError(null);
    if (failure) setFailure(null);
  };

  // 本地只查必填是否为空；格式、范围合法性、数量上限以服务端为准（按错误码映射）。
  const submit = async () => {
        if (busy) return;
    const trimmed = name.trim();
    if (!trimmed) {
      setFieldError('name');
      return;
    }
    if (selected.length === 0) {
      setFieldError('scopes');
      return;
    }
    setFieldError(null);
    setFailure(null);
    setBusy(true);
    try {
      const created = await apikeyApi.create({ name: trimmed, scopes: selected, expiresDays });
      setIssued(created);
      onCreatedRef.current(created);
    } catch (err) {
      setFailure(describeApikeyError(err, language));
    } finally {
      setBusy(false);
    }
  };

  const copyToken = async () => {
    if (!issued) return;
    setCopied((await copyText(issued.rawToken)) ? 'ok' : 'fail');
  };

  const nameInvalid = fieldError === 'name';
  const scopesInvalid = fieldError === 'scopes';
  const dialogError = fieldError ? null : failure;
  const expiresAtLabel = issued
    ? formatOperationTs(issued.record.expiresAt, dateFormat) || issued.record.expiresAt
    : '';

  return (
    <AppDialog
      open={open}
      onClose={onClose}
      title={issued ? d.issuedTitle : d.createTitle}
      size={issued ? 'md' : 'lg'}
      busy={busy}
      closeOnBackdrop={!issued}
      footer={
        issued ? (
          <Button htmlType="button" className="btn btn-primary" onClick={onClose} data-autofocus type="primary">
            {d.done}
          </Button>
        ) : (
          <>
            <Button htmlType="button" className="btn" onClick={onClose} disabled={busy}>
              {t.cancel}
            </Button>
            {/* 页脚在 <Form> 之外，用 form 属性关联：输入框里按回车即可提交。 */}
            <Button htmlType="submit" form={formId} className="btn btn-primary" disabled={busy} type="primary">
              {busy ? t.saving : copy.create}
            </Button>
          </>
        )
      }
    >
      {issued ? (
        <div className="apikeys-issued">
          <div className="callout callout--warning" role="status">
            <span>{d.issuedNotice}</span>
          </div>
          <div className="field">
            <label className="field-label" htmlFor={tokenInputId}>
              {d.tokenLabel}
            </label>
            <div className="apikeys-token-box">
              {/* 只读输入框：可聚焦、可全选（onFocus），比 <code> 多一条键盘复制路径。 */}
              <Input
                id={tokenInputId}
                className="input apikeys-token-value"
                type="text"
                readOnly
                value={issued.rawToken}
                autoComplete="off"
                spellCheck={false}
                onFocus={(event) => event.currentTarget.select()}
              />
              <Button
                htmlType="button"
                className="btn btn-sm"
                onClick={() => void copyToken()}
                aria-label={d.copyAria}
                aria-describedby={copyStateId}
               size="small">
                {d.copy}
              </Button>
            </div>
            <span id={copyStateId} className="field-hint apikeys-copy-state" role="status">
              {copied === 'ok' ? d.copied : copied === 'fail' ? d.copyFailed : ''}
            </span>
            <span className="field-hint">{d.expiresAt(expiresAtLabel)}</span>
          </div>
        </div>
      ) : (
        <Form id={formId} className="apikeys-form" noValidate onFinish={() => void submit()}>
          <div className="field">
            <label className="field-label" htmlFor={nameId}>
              {d.name}
              <span className="req">*</span>
            </label>
            <Input
              id={nameId}
              className="input"
              type="text"
              autoComplete="off"
              maxLength={64}
              placeholder={d.namePlaceholder}
              value={name}
              onChange={(event) => setField('name', event.target.value)}
              disabled={busy}
              data-autofocus
              aria-required="true"
              aria-invalid={nameInvalid}
              aria-describedby={nameInvalid ? nameErrorId : undefined}
            />
            {nameInvalid ? (
              <div id={nameErrorId} className="apikeys-field-error" role="alert">
                {copy.errors.nameRequired}
              </div>
            ) : null}
          </div>

          <fieldset className="plain-fieldset apikeys-fieldset" disabled={busy}>
            <legend className="field-label">{d.expiry}</legend>
            <div className="apikeys-radio-row">
              {APIKEY_EXPIRY_OPTIONS.map((days) => {
                const optionId = `${uid}-expires-${days}`;
                return (
                  <span key={days} className="radio-item">
                    <Radio
                      id={optionId}
                      name={`${uid}-expires`}
                      value={days}
                      checked={expiresDays === days}
                      onChange={() => setExpiresDays(days)}
                    />
                    <label htmlFor={optionId}>{d.expiryOption(days)}</label>
                  </span>
                );
              })}
            </div>
          </fieldset>

          <div className="field">
            <span className="field-label" id={scopesErrorId}>
              {d.scopes}
              <span className="req">*</span>
            </span>
            {scopesFailure ? (
              <div className="callout callout--danger apikeys-form-alert" role="alert">
                <span>{d.scopesLoadFailed}：{scopesFailure}</span>
              </div>
            ) : scopes ? (
              <div
                role="group"
                aria-labelledby={scopesErrorId}
                aria-describedby={scopesInvalid ? `${scopesErrorId}-error` : undefined}
              >
                <ApikeyScopes
                  groups={groupApikeyScopes(scopes)}
                  selected={selected}
                  disabled={busy}
                  rootId={scopesRootId}
                  onChange={changeScopes}
                />
              </div>
            ) : (
              <div className="skeleton apikeys-tree-skeleton" aria-hidden="true" />
            )}
            {scopesInvalid ? (
              <div id={`${scopesErrorId}-error`} className="apikeys-field-error" role="alert">
                {copy.errors.scopesRequired}
              </div>
            ) : null}
          </div>
        </Form>
      )}
      {dialogError ? (
        <div id={alertId} className="callout callout--danger apikeys-form-alert" role="alert">
          <span>{dialogError}</span>
        </div>
      ) : null}
    </AppDialog>
  );
}

/* ---------- 撤销确认 ---------- */

export interface ApiKeyConfirmDialogProps {
  open: boolean;
  /** 待操作的令牌；关闭后传 null。 */
  record: ApikeyRecord | null;
  /** 用户关闭（取消 / Esc / 遮罩 / 右上角），以及确认成功之后。 */
  onClose: () => void;
  /** 点确认：resolve 后自动关闭；reject 则留在弹窗内显示原因。 */
  onConfirm: (record: ApikeyRecord) => Promise<void>;
}

interface ApikeyConfirmCopy {
  title: string;
  desc: (name: string) => string;
  confirm: string;
}

/** 确认弹窗骨架：文案由调用方按动作传入，失败留在弹窗内。 */
function ApikeyConfirmDialog({
  open,
  record,
  onClose,
  onConfirm,
  confirmCopy,
}: ApiKeyConfirmDialogProps & { confirmCopy: ApikeyConfirmCopy }) {
  const { language } = useTheme();
  const t = shellCopy(language);
  const errorId = useId();
  const [running, setRunning] = useState(false);
  const [failure, setFailure] = useState<string | null>(null);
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

  // 关闭的那一帧 record 已是 null：沿用最后一份，标题与正文不在弹窗消失前闪空。
  const [lastSeen, setLastSeen] = useState(record);
  if (record && record !== lastSeen) setLastSeen(record);
  const shown = record ?? lastSeen;

  const busy = running;
  const cancel = () => {
    if (!busy) onCloseRef.current();
  };

  const confirm = async () => {
    if (busy || !record) return;
    setRunning(true);
    setFailure(null);
    let succeeded = false;
    try {
      await onConfirmRef.current(record);
      succeeded = true;
    } catch (err) {
      setFailure(describeApikeyError(err, language));
    } finally {
      setRunning(false);
    }
    if (succeeded) onCloseRef.current();
  };

  return (
    <AppDialog
      open={open}
      onClose={cancel}
      title={confirmCopy.title}
      size="sm"
      busy={busy}
      footer={
        <>
          <Button htmlType="button" className="btn" onClick={cancel} disabled={busy} data-autofocus>
            {t.cancel}
          </Button>
          <Button
            htmlType="button"
            className="btn btn-danger"
            onClick={() => void confirm()}
            disabled={busy}
            aria-describedby={failure ? errorId : undefined}
           danger>
            {running ? `${confirmCopy.confirm}…` : confirmCopy.confirm}
          </Button>
        </>
      }
    >
      {shown ? <div className="dialog-text dialog-text--wrap">{confirmCopy.desc(shown.name)}</div> : null}
      {failure ? (
        <div className="callout callout--danger apikeys-form-alert" id={errorId} role="alert">
          <span>{failure}</span>
        </div>
      ) : null}
    </AppDialog>
  );
}

/** 撤销确认（撤销即删除）：失败留在弹窗内，比如这把令牌已被别处撤销时服务端回 404。 */
export function ApiKeyRevokeDialog(props: ApiKeyConfirmDialogProps) {
  const { language } = useTheme();
  return <ApikeyConfirmDialog {...props} confirmCopy={apikeysCopy(language).remove} />;
}
