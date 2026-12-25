import { useEffect, useId, useState } from 'react';
import { AppDialog } from '../../host/AppDialog';
import { AppCheckMark } from '../../components';
import { CAP, holds, useComposition } from '../../host';
import { useTheme } from '../../host/ThemeProvider';
import { copyText } from '../../lib/clipboard';
import { formatOperationTsFull } from '../security/OperationLogs.api';
import { describeNodeError, nodesApi } from './Nodes.api';
import { nodesCopy } from './Nodes.copy';
import type { ItemScope, MintNodeTokenResponse } from './Nodes.types';
import { Button, Form, Input, Radio } from 'antd';


const COPY_TIMERS = new WeakMap<HTMLButtonElement, number>();
let lastAnnouncement = '';

function reportCopyState(button: HTMLButtonElement, ok: boolean, okText: string, failText: string): void {
  const tip = button.nextElementSibling as HTMLElement | null;
  const prev = COPY_TIMERS.get(button);
  if (prev !== undefined) window.clearTimeout(prev);

  button.removeAttribute('data-copied');
  button.removeAttribute('data-failed');
  let message = ok ? okText : failText;
  if (message === lastAnnouncement) message += '\u00A0';
  lastAnnouncement = message;

  if (tip) tip.textContent = '';
  void button.offsetWidth;
  button.setAttribute(ok ? 'data-copied' : 'data-failed', '');
  if (tip) window.requestAnimationFrame(() => { tip.textContent = message; });

  const timer = window.setTimeout(() => {
    button.removeAttribute('data-copied');
    button.removeAttribute('data-failed');
    if (tip) tip.textContent = '';
  }, 2000);
  COPY_TIMERS.set(button, timer);
}

async function copyTargetElement(
  button: HTMLButtonElement,
  target: HTMLElement,
  okText: string,
  failText: string,
): Promise<void> {
  const text =
    target instanceof HTMLInputElement || target instanceof HTMLTextAreaElement
      ? target.value
      : target.innerText.trim();
  if (!text) return;
  reportCopyState(button, await copyText(text), okText, failText);
}

function CopyIcon() {
  return (
    <svg className="ic nodes-copy-svg nodes-copy-svg--idle" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.4" aria-hidden="true">
      <rect x="5" y="5" width="8" height="8" rx="1.5" />
      <path d="M3 11V3.8A1.3 1.3 0 0 1 4.3 2.5H11" strokeLinecap="round" />
    </svg>
  );
}

function CopyButton({
  targetId,
  ariaLabel,
  className = 'btn btn-sm nodes-copy-btn',
}: {
  targetId: string;
  ariaLabel: string;
  className?: string;
}) {
  return (
    <span className="nodes-copy-wrap">
      <Button
        htmlType="button"
        className={className}
        aria-label={ariaLabel}
        {...({ command: '--copy', commandfor: targetId } as Record<string, string>)}
      >
        <CopyIcon />
        <AppCheckMark size={16} className="ic nodes-copy-svg nodes-copy-svg--done" />
      </Button>
      <span className="nodes-copy-tip" role="status" />
    </span>
  );
}

/** 新建默认：能签发公共令牌 → 公共，否则私有。 */
function initialScope(canCreate: boolean): ItemScope {
  return canCreate ? 'public' : 'private';
}

export function ConnectNodeDialog({
  open,
  canCreate: canCreateProp,
  onClose,
}: {
  open: boolean;
  /** 能否签发公共注册令牌（node.create，composition.uiCapabilities）；未传时组件自行读取，决定默认可见范围与能否选「公共」。 */
  canCreate?: boolean;
  onClose: () => void;
}) {
  const { language, dateFormat } = useTheme();
  const { can } = useComposition();
  const canCreate = canCreateProp ?? holds(can, CAP.node.create);
  const copy = nodesCopy(language);
  const dc = copy.connectDialog;
  /** 不能签发公共令牌时只能接入私有节点：不渲染「公共」选项，签发令牌时也只会带 private。 */
  const scopeOptions: ReadonlyArray<ItemScope> = canCreate ? ['public', 'private'] : ['private'];

  const formId = useId();
  const labelId = useId();
  const errorId = useId();
  const tokenCodeId = useId();
  const commandCodeId = useId();

  const [label, setLabel] = useState('');
  const [ttlSeconds, setTtlSeconds] = useState(900);
  const [busy, setBusy] = useState(false);
  const [failure, setFailure] = useState<string | null>(null);
  const [issued, setIssued] = useState<MintNodeTokenResponse | null>(null);
  const [targetOs, setTargetOs] = useState<'windows' | 'posix'>('windows');
  const [scope, setScope] = useState<ItemScope>('private');

  useEffect(() => {
    if (!open) return;
    setLabel('');
    setTtlSeconds(900);
    setScope(initialScope(canCreate));
    setBusy(false);
    setFailure(null);
    setIssued(null);
  }, [open, canCreate]);

  useEffect(() => {
    if (!open || !issued) return undefined;
    const onCommand = (event: Event) => {
      const cmdEvent = event as Event & {
        command?: string;
        source?: Element | null;
        target?: Element | null;
      };
      if (!cmdEvent.command?.startsWith('--copy')) return;
      if (cmdEvent.source instanceof HTMLButtonElement && cmdEvent.target instanceof HTMLElement) {
        void copyTargetElement(cmdEvent.source, cmdEvent.target, copy.copiedOk, copy.copiedFailed);
      }
    };
    const onClick = (event: MouseEvent) => {
      if (event.defaultPrevented) return;
      const targetEl = event.target instanceof Element ? event.target : null;
      const button = targetEl?.closest<HTMLButtonElement>('button[command^="--copy"]');
      if (!button) return;
      const targetId = button.getAttribute('commandfor');
      const target = targetId ? document.getElementById(targetId) : null;
      if (target) void copyTargetElement(button, target, copy.copiedOk, copy.copiedFailed);
    };

    if ('CommandEvent' in window) {
      document.addEventListener('command', onCommand, true);
      return () => document.removeEventListener('command', onCommand, true);
    }
    document.addEventListener('click', onClick);
    return () => document.removeEventListener('click', onClick);
  }, [open, issued, copy.copiedOk, copy.copiedFailed]);

  const handleSubmit = async () => {
        if (busy) return;
    setBusy(true);
    setFailure(null);
    try {
      const res = await nodesApi.mintToken({
        label: label.trim() || undefined,
        ttlSeconds,
        scope,
      });
      setIssued(res);
    } catch (err) {
      setFailure(describeNodeError(err, language));
    } finally {
      setBusy(false);
    }
  };

  const originUrl = typeof window !== 'undefined' ? window.location.origin : 'http://127.0.0.1:8080';
  const launchCommand = issued
    ? targetOs === 'windows'
      ? `.\\wharttest-node.exe join --server ${originUrl} --token ${issued.registrationToken} --root D:\\work\\demo-workspace`
      : `./wharttest-node join --server ${originUrl} --token ${issued.registrationToken} --root /tmp/demo-workspace`
    : '';

  return (
    <AppDialog
      open={open}
      onClose={onClose}
      title={dc.title}
      size={issued ? 'lg' : 'md'}
      busy={busy}
      footer={
        issued ? (
          <>
            <Button
              htmlType="button"
              className="btn"
              onClick={() => {
                setIssued(null);
                setFailure(null);
              }}
            >
              {dc.regenerate}
            </Button>
            <Button htmlType="button" className="btn btn-primary" onClick={onClose} data-autofocus type="primary">
              {dc.done}
            </Button>
          </>
        ) : (
          <>
            <Button htmlType="button" className="btn" onClick={onClose} disabled={busy}>
              {dc.cancel}
            </Button>
            <Button
              htmlType="submit"
              form={formId}
              className="btn btn-primary"
              data-onboarding="node-connect-submit"
              disabled={busy}
              aria-describedby={failure ? errorId : undefined}
             type="primary">
              {busy ? dc.generating : dc.generate}
            </Button>
          </>
        )
      }
    >
      {issued ? (
        <div className="nodes-issued">
          <div className="field">
            <span className="field-label">{dc.tokenLabel}</span>
            <div className="nodes-token-box">
              <code id={tokenCodeId} className="nodes-token-value">
                {issued.registrationToken}
              </code>
              <CopyButton targetId={tokenCodeId} ariaLabel={dc.copyTokenAria} />
            </div>
            <span className="field-hint">
              {dc.expiresAt(formatOperationTsFull(issued.expiresAt, dateFormat) || issued.expiresAt)}
            </span>
          </div>

          <fieldset className="plain-fieldset nodes-fieldset">
            <legend className="field-label">{dc.osLegend}</legend>
            <div className="radio-option-list nodes-radio-row">
              <span className="radio-item">
                <Radio
                  id={`${formId}-os-win`}
                  name="targetOs"
                  value="windows"
                  checked={targetOs === 'windows'}
                  onChange={() => setTargetOs('windows')}
                />
                <label htmlFor={`${formId}-os-win`}>{dc.osOptions.windows}</label>
              </span>
              <span className="radio-item">
                <Radio
                  id={`${formId}-os-posix`}
                  name="targetOs"
                  value="posix"
                  checked={targetOs === 'posix'}
                  onChange={() => setTargetOs('posix')}
                />
                <label htmlFor={`${formId}-os-posix`}>{dc.osOptions.posix}</label>
              </span>
            </div>
          </fieldset>

          <div className="field">
            <span className="field-label">{dc.commandLabel}</span>
            <div className="copyable nodes-cmd-wrap">
              <pre tabIndex={0} className="nodes-cmd-pre">
                <code id={commandCodeId}>{launchCommand}</code>
              </pre>
              <CopyButton
                targetId={commandCodeId}
                ariaLabel={dc.copyCommandAria}
                className="btn btn-sm nodes-copy-btn nodes-cmd-copy"
              />
            </div>
          </div>
        </div>
      ) : (
        <Form id={formId} method="post" aria-label={dc.formAria} onFinish={handleSubmit} className="nodes-form">
          <div className="field" data-onboarding="node-connect-label-field">
            <label className="field-label" htmlFor={labelId}>
              {dc.labelField}
            </label>
            <Input
              id={labelId}
              name="label"
              type="text"
              className="input"
              value={label}
              placeholder={dc.labelPlaceholder}
              autoCorrect="off"
              autoCapitalize="none"
              spellCheck={false}
              data-autofocus
              onChange={(event) => setLabel(event.target.value)}
            />
          </div>

          <fieldset className="plain-fieldset nodes-fieldset" data-onboarding="node-connect-ttl-field">
            <legend className="field-label">{dc.ttlLegend}</legend>
            <div className="radio-option-list nodes-radio-row">
              {dc.ttlOptions.map((opt) => {
                const optId = `${formId}-ttl-${opt.value}`;
                return (
                  <span key={opt.value} className="radio-item">
                    <Radio
                      id={optId}
                      name="ttlSeconds"
                      value={opt.value}
                      checked={ttlSeconds === opt.value}
                      onChange={() => setTtlSeconds(opt.value)}
                    />
                    <label htmlFor={optId}>{opt.label}</label>
                  </span>
                );
              })}
            </div>
          </fieldset>

          <fieldset className="plain-fieldset nodes-fieldset" data-onboarding="node-connect-scope-field">
            <legend className="field-label">{dc.scopeLegend}</legend>
            <Radio.Group
              className="radio-option-list nodes-radio-row"
              value={scope}
              onChange={(event) => setScope(event.target.value as ItemScope)}
            >
              {scopeOptions.map((option) => (
                <Radio key={option} value={option}>
                  {option === 'public' ? dc.scopePublic : dc.scopePrivate}
                </Radio>
              ))}
            </Radio.Group>
            {!canCreate ? <span className="field-hint">{dc.scopePublicOnlyAdmins}</span> : null}
          </fieldset>

          {failure ? (
            <div id={errorId} className="callout callout--danger nodes-form-alert" role="alert">
              <span>{failure}</span>
            </div>
          ) : null}
        </Form>
      )}
    </AppDialog>
  );
}
