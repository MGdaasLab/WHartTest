/** 插件市场的写操作弹窗：安装 / 回滚 / 本地离线包上传安装。 */
import { useState } from 'react';
import { useTheme } from '../../host/ThemeProvider';
import { marketCopy } from './PluginMarket.i18n';
import { InteropConsumersWarning } from './PluginMarket.interop';
import { DialogError, ModalShell } from './PluginMarket.states';
import type { BatchAction, MarketPlugin } from './PluginMarket.types';
import { Agreement, Note, useDialogSubmit } from './PluginMarket.ui';
import { Button, Input, Tag, Upload } from 'antd';


export type MarketDialog =
  | { kind: 'offline' }
  | { kind: 'install'; item: MarketPlugin }
  | { kind: 'disable'; item: MarketPlugin }
  | { kind: 'rollback'; item: MarketPlugin; version: string }
  | { kind: 'uninstall'; item: MarketPlugin }
  | { kind: 'batch'; action: BatchAction; items: MarketPlugin[] }
  | { kind: 'project-optin'; pluginId: string; pluginName: string; initialAutoPrompt?: boolean };

function VersionArrow({ from, to }: { from: string; to: string }) {
  return (
    <div className="pmk-version-arrow">
      <span className="pmk-version-old">v{from}</span>
      <span className="pmk-version-arrow-icon" aria-hidden="true">
        →
      </span>
      <span className="pmk-version-new">v{to}</span>
    </div>
  );
}

export function InstallDialog({
  item,
  onClose,
  onConfirm,
}: {
  item: MarketPlugin;
  onClose: () => void;
  onConfirm: () => Promise<void>;
}) {
  const { language } = useTheme();
  const t = marketCopy(language);
  const [agree, setAgree] = useState(false);
  const { busy, error, submit } = useDialogSubmit(onConfirm, onClose);
  return (
    <ModalShell
      title={t.dialogs.installTitle(item.name)}
      subtitle={item.scope}
      size="md"
      busy={busy}
      onClose={onClose}
      footer={
        <>
          <Button className="btn" htmlType="button" onClick={onClose} disabled={busy}>
            {t.cancel}
          </Button>
          <Button className="btn btn-primary" htmlType="button" onClick={() => void submit()} disabled={!agree || busy} type="primary">
            {busy ? t.dialogs.installing : t.dialogs.installSubmit}
          </Button>
        </>
      }
    >
      <div className="pmk-dialog-grid">
        <div>
          <div className="field-label">{t.dialogs.installVersion}</div>
          <div className="pmk-readonly">{t.dialogs.versionCatalogNote(item.latest)}</div>
        </div>
        <div>
          <div className="field-label">{t.dialogs.trustLevel}</div>
          <div className="pmk-readonly">
            {item.trust} · {item.official ? t.dialogs.officialSigned : t.dialogs.thirdParty}
          </div>
        </div>
      </div>
      <div className="field-label pmk-field-gap">{t.dialogs.contributions}</div>
      <div className="pmk-tag-list">
        {item.tags.map((tag) => (
          <Tag color="default" className="pmk-code-tag" key={tag}>
            {tag}
          </Tag>
        ))}
      </div>
      <Agreement checked={agree} onChange={setAgree} disabled={busy}>
        {t.dialogs.installAgree}
      </Agreement>
      <DialogError message={error} />
    </ModalShell>
  );
}

export function RollbackDialog({
  item,
  version,
  onClose,
  onConfirm,
}: {
  item: MarketPlugin;
  version: string;
  onClose: () => void;
  onConfirm: () => Promise<void>;
}) {
  const { language } = useTheme();
  const t = marketCopy(language);
  const [agree, setAgree] = useState(false);
  const { busy, error, submit } = useDialogSubmit(onConfirm, onClose);
  return (
    <ModalShell
      title={t.dialogs.rollbackTitle(item.name)}
      subtitle={item.pluginId}
      busy={busy}
      onClose={onClose}
      footer={
        <>
          <Button className="btn" htmlType="button" onClick={onClose} disabled={busy}>
            {t.cancel}
          </Button>
          <Button className="btn btn-primary" htmlType="button" onClick={() => void submit()} disabled={!agree || busy} type="primary">
            {busy ? t.dialogs.rollingBack : t.dialogs.rollbackSubmit(version)}
          </Button>
        </>
      }
    >
      <VersionArrow from={item.version} to={version} />
      <Note tone="danger">{t.dialogs.rollbackWarn}</Note>
      <Agreement checked={agree} onChange={setAgree} disabled={busy}>
        {t.dialogs.rollbackAgree(version)}
      </Agreement>
      <DialogError message={error} />
    </ModalShell>
  );
}

const OFFLINE_SUFFIXES = ['.whl', '.tar.gz', '.tgz', '.zip'];
const MAX_UPLOAD_BYTES = 50 * 1024 * 1024;

export interface OfflineInstallPayload {
  file: File;
  pluginId?: string;
  version?: string;
  autoEnable?: boolean;
}

function formatBytes(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
}

/**
 * 从本地压缩包上传安装插件（.whl / .tar.gz / .tgz / .zip）。
 * 后端安全解压并解析 wharttest.plugin.yaml，支持升级同 ID 插件并保留版本快照。
 */
export function OfflineInstallDialog({
  onClose,
  onConfirm,
}: {
  onClose: () => void;
  onConfirm: (payload: OfflineInstallPayload) => Promise<void>;
}) {
  const { language } = useTheme();
  const t = marketCopy(language);
  const [selectedFile, setSelectedFile] = useState<File | null>(null);
  const [dragging, setDragging] = useState(false);
  const [pluginId, setPluginId] = useState('');
  const [version, setVersion] = useState('');
  // Fail-closed: offline packages stay disabled until the operator explicitly confirms enabling.
  const [autoEnable, setAutoEnable] = useState(false);

  const { busy, error, submit } = useDialogSubmit(
    async () => {
      if (!selectedFile) return;
      await onConfirm({
        file: selectedFile,
        pluginId: pluginId.trim() || undefined,
        version: version.trim() || undefined,
        autoEnable,
      });
    },
    onClose,
  );

  const fileName = selectedFile?.name ?? '';
  const supported = selectedFile
    ? OFFLINE_SUFFIXES.some((suffix) => fileName.toLowerCase().endsWith(suffix))
    : false;
  const tooLarge = selectedFile ? selectedFile.size > MAX_UPLOAD_BYTES : false;
  const versionValid = !version.trim() || /^\d+(\.\d+)*([-+][0-9A-Za-z.-]+)?$/.test(version.trim());
  const valid = Boolean(selectedFile && supported && !tooLarge && versionValid);

  return (
    <ModalShell
      title={t.dialogs.offlineTitle}
      busy={busy}
      onClose={onClose}
      footer={
        <>
          <Button className="btn" htmlType="button" onClick={onClose} disabled={busy}>
            {t.cancel}
          </Button>
          <Button className="btn btn-primary" htmlType="button" data-onboarding="plugin-install-submit" onClick={() => void submit()} disabled={!valid || busy} type="primary">
            {busy ? t.dialogs.installing : t.dialogs.offlineInstallSubmit}
          </Button>
        </>
      }
    >
      <div
        className={`pmk-dropzone${dragging ? ' is-drag' : ''}`}
        data-onboarding="plugin-install-upload"
        onDragOver={(event) => {
          event.preventDefault();
          if (!busy) setDragging(true);
        }}
        onDragLeave={() => setDragging(false)}
        onDrop={(event) => {
          event.preventDefault();
          setDragging(false);
          if (busy) return;
          const file = event.dataTransfer.files?.[0];
          if (file) setSelectedFile(file);
        }}
      >
        <div className="pmk-drop-hint">{t.dialogs.offlineDropHint}</div>
        <Upload
          accept=".whl,.tar.gz,.tgz,.zip"
          showUploadList={false}
          disabled={busy}
          beforeUpload={(file) => {
            setSelectedFile(file);
            return false;
          }}
        >
          <Button className="btn btn-sm pmk-file-pick" htmlType="button" disabled={busy}>
            {t.dialogs.offlineChooseFile}
          </Button>
        </Upload>
      </div>
      {selectedFile ? (
        <div className="pmk-file-meta">
          <span className="pmk-mono">{selectedFile.name}</span>
          <span className="pmk-muted">{formatBytes(selectedFile.size)}</span>
        </div>
      ) : (
        <div className="pmk-readonly pmk-field-gap">{t.dialogs.offlineNoFile}</div>
      )}
      {selectedFile && !supported ? (
        <div className="pmk-muted pmk-field-gap">{t.dialogs.offlineBadFormat}</div>
      ) : null}
      {selectedFile && tooLarge ? (
        <div className="pmk-muted pmk-field-gap">{t.dialogs.offlineTooLarge}</div>
      ) : null}
      {version.trim() && !versionValid ? (
        <div className="pmk-muted pmk-field-gap">{t.dialogs.offlineBadVersion}</div>
      ) : null}
      <div className="pmk-dialog-grid pmk-field-gap" data-onboarding="plugin-install-meta">
        <div>
          <div className="field-label">{t.dialogs.offlinePluginIdOpt}</div>
          <Input
            className="input"
            value={pluginId}
            disabled={busy}
            placeholder={t.dialogs.offlinePluginIdPlaceholder}
            onChange={(event) => setPluginId(event.target.value)}
          />
        </div>
        <div>
          <div className="field-label">{t.dialogs.offlineVersionOpt}</div>
          <Input
            className="input"
            value={version}
            disabled={busy}
            placeholder={t.dialogs.offlineVersionPlaceholder}
            onChange={(event) => setVersion(event.target.value)}
          />
        </div>
      </div>
      <Agreement checked={autoEnable} onChange={setAutoEnable} disabled={busy} dataOnboarding="plugin-install-auto-enable">
        {t.dialogs.offlineAutoEnable}
      </Agreement>
      <DialogError message={error} />
    </ModalShell>
  );
}

/** 停用含活跃跨插件消费方的插件时，弹出非阻塞确认弹窗列出受影响的消费方。 */
export function DisableDialog({
  item,
  onClose,
  onConfirm,
}: {
  item: MarketPlugin;
  onClose: () => void;
  onConfirm: () => Promise<void>;
}) {
  const { language } = useTheme();
  const t = marketCopy(language);
  const [agree, setAgree] = useState(false);
  const { busy, error, submit } = useDialogSubmit(onConfirm, onClose);
  const consumers = item.interopConsumers ?? [];
  const activeCount = consumers.filter((c) => c.enabled).length;

  return (
    <ModalShell
      title={t.dialogs.disableTitle(item.name)}
      subtitle={item.pluginId}
      busy={busy}
      onClose={onClose}
      footer={
        <>
          <Button className="btn" htmlType="button" onClick={onClose} disabled={busy}>
            {t.cancel}
          </Button>
          <Button className="btn btn-danger" htmlType="button" onClick={() => void submit()} disabled={!agree || busy} danger>
            {busy ? t.dialogs.disabling : t.dialogs.disableSubmit}
          </Button>
        </>
      }
    >
      <Note tone="warning">{t.dialogs.disableWarn(activeCount || consumers.length)}</Note>
      <InteropConsumersWarning consumers={consumers} />
      <Agreement checked={agree} onChange={setAgree} disabled={busy}>
        {t.dialogs.disableAgree}
      </Agreement>
      <DialogError message={error} />
    </ModalShell>
  );
}
