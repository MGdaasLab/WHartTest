import { useId, useState } from 'react';
import { AppDialog } from '../../../host/AppDialog';
import { AppForm, AppFormItem } from '../../../components/form';
import type { Language } from '../../../host/i18n';
import { projectConfigApi } from '../shared/api';
import { configErrorMessage } from '../shared/configErrors';
import { ConfirmDialog } from '../shared/ConfirmDialog';
import type {
  DatabaseProbeResult,
  DatabaseType,
  Environment,
  EnvironmentGlobal,
  OutboundWarning,
  Secret,
} from '../shared/types';
import type { EnvironmentsCopy } from './EnvironmentsPage.copy';
import { outboundWarningLine } from './EnvironmentsPage.copy';
import {
  type AccountRow,
  type FunctionRow,
  type KvRow,
  AccountsEditor,
  accountsToRows,
  entriesToRows,
  functionsToRows,
  rowsToAccounts,
  rowsToEntries,
  rowsToFunctions,
  FunctionsEditor,
  KvEditor,
} from './EnvironmentsPage.parts';
import { Button, Checkbox, Input, Select, Switch } from 'antd';
import { AppIcon } from '../../../components/icon';
import { CircleCheck, CircleX } from 'lucide-react';


// Oracle / SQLServer 暂未适配（探测与数据库钩子都不支持），下拉暂不提供。
const DB_TYPES: DatabaseType[] = ['postgresql', 'mysql'];
const DEFAULT_PORTS: Record<DatabaseType, string> = {
  postgresql: '5432',
  mysql: '3306',
  oracle: '1521',
  sqlserver: '1433',
};

interface DatabaseForm {
  type: DatabaseType;
  host: string;
  port: string;
  database: string;
  schema: string;
  secretId: string;
  usernameKey: string;
  passwordKey: string;
}

const emptyDatabase = (): DatabaseForm => ({
  type: 'postgresql',
  host: '',
  port: DEFAULT_PORTS.postgresql,
  database: '',
  schema: '',
  secretId: '',
  usernameKey: 'username',
  passwordKey: 'password',
});

function seedDatabase(item: Environment | null): DatabaseForm {
  if (!item?.database) return emptyDatabase();
  return {
    type: item.database.type,
    host: item.database.host,
    port: String(item.database.port),
    database: item.database.database,
    schema: item.database.schema,
    secretId: item.database.secretId,
    usernameKey: item.database.usernameKey ?? 'username',
    passwordKey: item.database.passwordKey ?? 'password',
  };
}

export function EnvironmentDialog({
  open,
  environment,
  projectId,
  secrets,
  secretsError,
  copy,
  language,
  onClose,
  onSaved,
}: {
  open: boolean;
  environment: Environment | null;
  projectId: string;
  secrets: Secret[];
  secretsError: unknown;
  copy: EnvironmentsCopy;
  language: Language;
  onClose: () => void;
  onSaved: (saved: Environment, created: boolean, warnings?: OutboundWarning[]) => void;
}) {
  const formId = useId();
  const [name, setName] = useState(environment?.name ?? '');
  const [baseUrl, setBaseUrl] = useState(environment?.baseUrl ?? '');
  const [isDefault, setIsDefault] = useState(false);
  const [skipTlsVerify, setSkipTlsVerify] = useState(Boolean(environment?.insecureSkipVerify));
  // 出网白名单提示：编辑打开即带出存量提示（null = 无提示不显示）；保存成功即关弹框，由父级 toast 接管警示。
  const [saveWarnings] = useState<OutboundWarning[] | null>(
    environment?.outboundWarnings ?? null,
  );
  const [variables, setVariables] = useState<KvRow[]>(() => entriesToRows(environment?.variables ?? []));
  const [headers, setHeaders] = useState<KvRow[]>(() => entriesToRows(environment?.headers ?? []));
  const [functions, setFunctions] = useState<FunctionRow[]>(() =>
    functionsToRows(environment?.functions ?? []),
  );
  const [accounts, setAccounts] = useState<AccountRow[]>(() => accountsToRows(environment?.testAccounts ?? []));
  const [databaseEnabled, setDatabaseEnabled] = useState(Boolean(environment?.database));
  const [database, setDatabase] = useState<DatabaseForm>(() => seedDatabase(environment));
  const [testing, setTesting] = useState(false);
  const [probe, setProbe] = useState<DatabaseProbeResult | null>(null);
  const [busy, setBusy] = useState(false);
  const [failure, setFailure] = useState<string | null>(null);

  // 数据库凭证下拉：只列数据库凭证；编辑旧环境时，若它仍引用键值对密钥（skv-），把当前引用也作为一项保留。
  const databaseOptions = secrets.filter((secret) => secret.kind === 'database');
  const legacyName =
    secrets.find((secret) => secret.id === database.secretId)?.name ||
    (environment?.database?.secretId === database.secretId ? environment.database.secretName : '') ||
    database.secretId;
  const legacyOption = database.secretId.startsWith('skv-')
    ? { id: database.secretId, name: legacyName }
    : null;
  const hasDatabaseOptions = databaseOptions.length > 0 || legacyOption !== null;

  // 任何数据库字段变化都作废上一轮「测试连接」结论：结论只对当时的配置有效。
  const setDb = (patch: Partial<DatabaseForm>) => {
    setDatabase((prev) => ({ ...prev, ...patch }));
    setProbe(null);
  };

  /** 数据库配置的请求体（保存与测试连接同一条形状，secretId 前缀决定是否带取值键名）。 */
  const databasePayload = () => ({
    type: database.type,
    host: database.host.trim(),
    port: Number(database.port),
    database: database.database.trim(),
    schema: database.schema.trim(),
    secretId: database.secretId,
    ...(database.secretId.startsWith('skv-')
      ? {
          usernameKey: database.usernameKey.trim() || 'username',
          passwordKey: database.passwordKey.trim() || 'password',
        }
      : {}),
  });

  const portNumber = Number(database.port);
  const dbReady = Boolean(
    database.secretId &&
      database.host.trim() &&
      database.database.trim() &&
      Number.isInteger(portNumber) &&
      portNumber >= 1 &&
      portNumber <= 65535,
  );
  // 与服务端探测同一口径：只有 PG / MySQL 可测。
  const probeSupported = database.type === 'postgresql' || database.type === 'mysql';

  const testDatabase = async () => {
    if (testing || busy || !dbReady) return;
    setFailure(null);
    setTesting(true);
    try {
      setProbe(await projectConfigApi.testEnvironmentDatabase(projectId, databasePayload()));
    } catch (err) {
      // 业务错误（形状 400 / 凭据 409 / 归档 400）折叠成兜底档，与探测结论共用同一块展示区。
      setProbe({ ok: false, latencyMs: null, reason: 'error', detail: configErrorMessage(err, language) });
    } finally {
      setTesting(false);
    }
  };

  const pickSecret = (secretId: string) => {
    const next = secrets.find((secret) => secret.id === secretId) ?? null;
    if (next?.kind === 'kv') {
      const keys = next.keys ?? [];
      setDb({
        secretId,
        usernameKey: keys.includes('username') ? 'username' : keys[0] ?? 'username',
        passwordKey: keys.includes('password') ? 'password' : keys[1] ?? 'password',
      });
      return;
    }
    setDb({ secretId, usernameKey: '', passwordKey: '' });
  };

  const submit = async () => {
    if (busy) return;
    setFailure(null);
    const trimmedName = name.trim();
    const trimmedUrl = baseUrl.trim();
    if (!trimmedName || !trimmedUrl) {
      setFailure(copy.required);
      return;
    }
    if (databaseEnabled) {
      const port = Number(database.port);
      if (
        !database.secretId ||
        !database.host.trim() ||
        !database.database.trim() ||
        !Number.isInteger(port) ||
        port < 1 ||
        port > 65535
      ) {
        setFailure(copy.form.databaseRequired);
        return;
      }
    }
    setBusy(true);
    try {
      const input = {
        name: trimmedName,
        baseUrl: trimmedUrl,
        ...(environment ? {} : { isDefault }),
        insecureSkipVerify: skipTlsVerify,
        variables: rowsToEntries(variables),
        headers: rowsToEntries(headers),
        functions: rowsToFunctions(functions),
        testAccounts: rowsToAccounts(accounts),
        database: databaseEnabled ? databasePayload() : null,
      };
      const saved = environment
        ? await projectConfigApi.updateEnvironment(projectId, environment.id, input)
        : await projectConfigApi.createEnvironment(projectId, input);
      // 保存成功一律关弹框（含带出网提示的保存）：提示交给父级警示 toast 与列表行常驻图标。
      onSaved(saved, !environment, saved.outboundWarnings ?? []);
    } catch (err) {
      setFailure(configErrorMessage(err, language));
    } finally {
      setBusy(false);
    }
  };

  const editingTitle = environment ? copy.envEditTitle : copy.envCreateTitle;

  return (
    <AppDialog
      open={open}
      onClose={onClose}
      title={editingTitle}
      size="lg"
      busy={busy}
      className="envs-dialog"
      footer={
        <>
          <Button htmlType="button" className="btn" onClick={onClose} disabled={busy}>
            {copy.form.cancel}
          </Button>
          <Button htmlType="submit" form={formId} className="btn btn-primary" disabled={busy} type="primary">
            {busy ? copy.form.saving : copy.form.save}
          </Button>
        </>
      }
    >
      <AppForm id={formId} noValidate onFinish={() => void submit()}>
        <div className="envs-grid">
          <AppFormItem id={`${formId}-name`} htmlFor={`${formId}-name`} label={copy.form.name} required>
            <Input
              id={`${formId}-name`}
              value={name}
              data-autofocus
              placeholder={copy.form.namePlaceholder}
              autoComplete="off"
              onChange={(event) => setName(event.target.value)}
              disabled={busy}
            />
          </AppFormItem>
          <AppFormItem id={`${formId}-url`} htmlFor={`${formId}-url`} label={copy.form.baseUrl} required>
            <Input
              id={`${formId}-url`}
              className="pc-mono"
              value={baseUrl}
              placeholder={copy.form.baseUrlPlaceholder}
              autoComplete="off"
              spellCheck={false}
              onChange={(event) => setBaseUrl(event.target.value)}
              disabled={busy}
            />
          </AppFormItem>
        </div>
        {environment ? null : (
          <div className="envs-check-row">
            <Checkbox
              checked={isDefault}
              onChange={(event) => setIsDefault(event.target.checked)}
              disabled={busy}
            >
              {copy.form.isDefault}
            </Checkbox>
          </div>
        )}

        <section className="envs-section">
          <div className="envs-section-head">
            <h3>{copy.form.variables}</h3>
            <span>{copy.form.variablesHint}</span>
          </div>
          <KvEditor
            rows={variables}
            onChange={setVariables}
            copy={copy}
            addLabel={copy.form.addVariable}
            keyLabel={copy.form.key}
            valueLabel={copy.form.value}
          />
        </section>

        <section className="envs-section">
          <div className="envs-section-head">
            <h3>{copy.form.headers}</h3>
            <span>{copy.form.headersHint}</span>
          </div>
          <KvEditor
            rows={headers}
            onChange={setHeaders}
            copy={copy}
            addLabel={copy.form.addHeader}
            keyLabel={copy.form.key}
            valueLabel={copy.form.value}
          />
        </section>

        <section className="envs-section">
          <div className="envs-section-head">
            <h3>{copy.form.functions}</h3>
            <span>{copy.form.functionsHint}</span>
          </div>
          <FunctionsEditor rows={functions} onChange={setFunctions} copy={copy} />
        </section>

        <section className="envs-section">
          <div className="envs-section-head">
            <h3>{copy.form.accounts}</h3>
            <span>{copy.form.accountsHint}</span>
          </div>
          <AccountsEditor rows={accounts} onChange={setAccounts} copy={copy} />
        </section>

        <section className="envs-section">
          <div className="envs-section-head">
            <h3>{copy.form.database}</h3>
            <Switch
              checked={databaseEnabled}
              aria-label={copy.form.databaseEnabled}
              onChange={(checked) => setDatabaseEnabled(checked)}
              disabled={busy}
            />
          </div>
          {databaseEnabled ? (
            <>
              {secretsError ? (
                <div className="callout callout--danger" role="alert">
                  {configErrorMessage(secretsError, language)}
                </div>
              ) : null}
              <div className="envs-db-grid">
                {/* 连接目标一行：类型 / 主机 / 端口像地址一样连着排，端口紧贴主机。 */}
                <div className="envs-db-row envs-db-row--target">
                  <AppFormItem id={`${formId}-db-type`} htmlFor={`${formId}-db-type`} label={copy.form.databaseType}>
                    <Select
                      id={`${formId}-db-type`}
                      value={database.type}
                      onChange={(value) => {
                        const type = value as DatabaseType;
                        setDb({ type, port: DEFAULT_PORTS[type] });
                      }}
                      disabled={busy}
                    >
                      {DB_TYPES.map((type) => (
                        <Select.Option value={type} key={type}>
                          {type}
                        </Select.Option>
                      ))}
                    </Select>
                  </AppFormItem>
                  <AppFormItem id={`${formId}-db-host`} htmlFor={`${formId}-db-host`} label={copy.form.databaseHost} required>
                    <Input
                      id={`${formId}-db-host`}
                      className="pc-mono"
                      value={database.host}
                      onChange={(event) => setDb({ host: event.target.value })}
                      disabled={busy}
                    />
                  </AppFormItem>
                  <AppFormItem id={`${formId}-db-port`} htmlFor={`${formId}-db-port`} label={copy.form.databasePort} required>
                    <Input
                      id={`${formId}-db-port`}
                      inputMode="numeric"
                      value={database.port}
                      onChange={(event) => setDb({ port: event.target.value })}
                      disabled={busy}
                    />
                  </AppFormItem>
                </div>
                <div className="envs-db-row envs-db-row--name">
                  <AppFormItem id={`${formId}-db-name`} htmlFor={`${formId}-db-name`} label={copy.form.databaseName} required>
                    <Input
                      id={`${formId}-db-name`}
                      value={database.database}
                      onChange={(event) => setDb({ database: event.target.value })}
                      disabled={busy}
                    />
                  </AppFormItem>
                  <AppFormItem id={`${formId}-db-schema`} htmlFor={`${formId}-db-schema`} label={copy.form.databaseSchema}>
                    <Input
                      id={`${formId}-db-schema`}
                      value={database.schema}
                      onChange={(event) => setDb({ schema: event.target.value })}
                      disabled={busy}
                    />
                  </AppFormItem>
                </div>
                <AppFormItem
                  id={`${formId}-db-secret`}
                  htmlFor={`${formId}-db-secret`}
                  label={copy.form.databaseSecret}
                  required
                  extra={hasDatabaseOptions ? copy.form.databaseSecretHint : undefined}
                >
                  {!hasDatabaseOptions ? (
                    <div className="envs-muted">{copy.form.databaseSecretEmpty}</div>
                  ) : (
                    <Select
                      id={`${formId}-db-secret`}
                      value={database.secretId || undefined}
                      placeholder={copy.form.databaseSecretPlaceholder}
                      allowClear
                      onChange={(value) => pickSecret(value ?? '')}
                      disabled={busy}
                    >
                      {databaseOptions.map((secret) => (
                        <Select.Option value={secret.id} key={secret.id}>
                          {secret.name}
                        </Select.Option>
                      ))}
                      {legacyOption ? (
                        <Select.Option value={legacyOption.id} key={legacyOption.id}>
                          {`${legacyOption.name || legacyOption.id} ${copy.form.databaseSecretLegacy}`}
                        </Select.Option>
                      ) : null}
                    </Select>
                  )}
                </AppFormItem>
                {/* 测试连接：真实连接一次（凭据由服务端从密钥解出）；改动任意字段后结论作废。 */}
                <div className="envs-db-test">
                  <Button
                    htmlType="button"
                    onClick={() => void testDatabase()}
                    disabled={busy || !dbReady || !probeSupported}
                    loading={testing}
                    title={
                      !dbReady
                        ? copy.form.databaseTestIncomplete
                        : probeSupported
                          ? undefined
                          : copy.form.databaseTestReason.unsupported
                    }
                  >
                    {copy.form.databaseTest}
                  </Button>
                  {probe ? (
                    probe.ok ? (
                      <span className="envs-db-test-result envs-db-test-ok" role="status">
                        <AppIcon icon={CircleCheck} size={14} />
                        {copy.form.databaseTestOk(probe.latencyMs ?? 0)}
                      </span>
                    ) : (
                      <span className="envs-db-test-result envs-db-test-fail" role="alert">
                        <AppIcon icon={CircleX} size={14} />
                        <span className="envs-db-test-text">
                          {copy.form.databaseTestReason[probe.reason ?? 'error']}
                          {probe.reason === 'error' && probe.detail ? (
                            <span className="envs-db-test-detail">
                              {copy.form.databaseTestDetailLead(probe.detail)}
                            </span>
                          ) : null}
                        </span>
                      </span>
                    )
                  ) : null}
                </div>
              </div>
            </>
          ) : null}
        </section>

        {/* 与数据库区同一形态：区头标题 + 右侧开关；说明只留在悬停提示里，不占版面。 */}
        <section className="envs-section">
          <div className="envs-section-head">
            <h3>{copy.form.skipTlsVerify}</h3>
            <Switch
              checked={skipTlsVerify}
              aria-label={copy.form.skipTlsVerify}
              title={copy.form.skipTlsVerifyTitle}
              onChange={(checked) => setSkipTlsVerify(checked)}
              disabled={busy}
            />
          </div>
        </section>
      </AppForm>
      {saveWarnings?.length ? (
        <div className="callout callout--warning envs-alert envs-warn" role="status">
          <strong>{copy.outboundWarning.openLead}</strong>
          <div className="envs-warn-lines">
            {saveWarnings.map((warning) => (
              <p key={warning.code}>{outboundWarningLine(copy, warning)}</p>
            ))}
          </div>
        </div>
      ) : null}
      {failure ? (
        <div className="callout callout--danger envs-alert" role="alert">
          {failure}
        </div>
      ) : null}
    </AppDialog>
  );
}

export function GlobalEnvironmentDialog({
  open,
  global,
  projectId,
  copy,
  language,
  onClose,
  onSaved,
}: {
  open: boolean;
  global: EnvironmentGlobal;
  projectId: string;
  copy: EnvironmentsCopy;
  language: Language;
  onClose: () => void;
  onSaved: () => void;
}) {
  const formId = useId();
  const [variables, setVariables] = useState<KvRow[]>(() => entriesToRows(global.variables));
  const [headers, setHeaders] = useState<KvRow[]>(() => entriesToRows(global.headers));
  const [busy, setBusy] = useState(false);
  const [failure, setFailure] = useState<string | null>(null);

  const submit = async () => {
    if (busy) return;
    setFailure(null);
    setBusy(true);
    try {
      await projectConfigApi.updateEnvironmentGlobal(projectId, {
        variables: rowsToEntries(variables),
        headers: rowsToEntries(headers),
      });
      onSaved();
    } catch (err) {
      setFailure(configErrorMessage(err, language));
    } finally {
      setBusy(false);
    }
  };

  return (
    <AppDialog
      open={open}
      onClose={onClose}
      title={copy.globalDialogTitle}
      size="lg"
      busy={busy}
      className="envs-dialog"
      footer={
        <>
          <Button htmlType="button" className="btn" onClick={onClose} disabled={busy}>
            {copy.form.cancel}
          </Button>
          <Button htmlType="submit" form={formId} className="btn btn-primary" disabled={busy} type="primary">
            {busy ? copy.form.saving : copy.form.save}
          </Button>
        </>
      }
    >
      <AppForm id={formId} noValidate onFinish={() => void submit()}>
        <section className="envs-section">
          <div className="envs-section-head">
            <h3>{copy.form.variables}</h3>
            <span>{copy.form.variablesHint}</span>
          </div>
          <KvEditor
            rows={variables}
            onChange={setVariables}
            copy={copy}
            addLabel={copy.form.addVariable}
            keyLabel={copy.form.key}
            valueLabel={copy.form.value}
          />
        </section>
        <section className="envs-section">
          <div className="envs-section-head">
            <h3>{copy.form.headers}</h3>
            <span>{copy.form.headersHint}</span>
          </div>
          <KvEditor
            rows={headers}
            onChange={setHeaders}
            copy={copy}
            addLabel={copy.form.addHeader}
            keyLabel={copy.form.key}
            valueLabel={copy.form.value}
          />
        </section>
      </AppForm>
      {failure ? (
        <div className="callout callout--danger envs-alert" role="alert">
          {failure}
        </div>
      ) : null}
    </AppDialog>
  );
}

export function RemoveEnvironmentDialog({
  environment,
  copy,
  cancelLabel,
  onClose,
  onConfirm,
}: {
  environment: Environment | null;
  copy: EnvironmentsCopy;
  cancelLabel: string;
  onClose: () => void;
  onConfirm: () => Promise<void>;
}) {
  return (
    <ConfirmDialog
      open={environment !== null}
      title={environment ? copy.removeTitle(environment.name) : ''}
      message={copy.removeMessage}
      confirmLabel={copy.removeConfirm}
      cancelLabel={cancelLabel}
      tone="danger"
      className="envs-dialog"
      onConfirm={onConfirm}
      onClose={onClose}
    />
  );
}
