import { useEffect, useRef, useState } from 'react';
import { AppDialog } from '../../../../host/AppDialog';
import { useTheme, type Language } from '../../../../host';
import {
  DEFAULT_STORE_BASE_URL,
  describeSkillError,
  saveStoreSettings,
  testStoreConnection,
  type SkillStoreSettings,
  type SkillStoreSettingsInput,
} from './SkillsApi';
import { Button, Input } from 'antd';

/** 弹窗文案双语（WHTEST-2580）：错误正文走 describeSkillError（按语言返回）。 */
const HUB_COPY: Record<Language, {
  title: string;
  test: string;
  testing: string;
  cancel: string;
  save: string;
  saving: string;
  baseLabel: string;
  tokenLabel: string;
  tokenClearing: string;
  tokenSaved: string;
  tokenPlaceholder: string;
  undoClear: string;
  clearToken: string;
  testOk: (name: string, skills: number) => string;
  errBaseRequired: string;
}> = {
  zh: {
    title: 'SkillHub 连接',
    test: '测试连接',
    testing: '测试中…',
    cancel: '取消',
    save: '保存',
    saving: '保存中…',
    baseLabel: '服务地址',
    tokenLabel: '访问令牌',
    tokenClearing: '保存后清除已存令牌',
    tokenSaved: '已保存令牌',
    tokenPlaceholder: '去 SkillHub 生成后粘贴',
    undoClear: '撤销清除',
    clearToken: '清除令牌',
    testOk: (name, skills) => `连接正常 · ${name} · ${skills} 个技能`,
    errBaseRequired: '请填写服务地址。',
  },
  en: {
    title: 'SkillHub connection',
    test: 'Test connection',
    testing: 'Testing…',
    cancel: 'Cancel',
    save: 'Save',
    saving: 'Saving…',
    baseLabel: 'Service URL',
    tokenLabel: 'Access token',
    tokenClearing: 'Clears the saved token on save',
    tokenSaved: 'Saved token',
    tokenPlaceholder: 'Generate one on SkillHub and paste it here',
    undoClear: 'Undo clear',
    clearToken: 'Clear token',
    testOk: (name, skills) => `Connected · ${name} · ${skills} skills`,
    errBaseRequired: 'Enter the service URL.',
  },
};


export interface SkillsHubSettingsProps {
  open: boolean;
  /** 当前连接状态；null 表示还没拿到，输入框留空走占位默认值。 */
  settings: SkillStoreSettings | null;
  /** ai.skill.test：是否展示「测试连接」（SkillHub 连接测试）；弹窗本身只对 ai.skill.edit 持有者打开。 */
  canTest?: boolean;
  onClose: () => void;
  /** 保存成功：上层用返回值刷新状态，并重新拉市场列表。 */
  onSaved: (next: SkillStoreSettings) => void;
}

interface TestResult {
  tone: 'success' | 'danger';
  text: string;
}

/**
 * SkillHub 连接配置：服务地址 + 访问令牌，先测后存。
 * 令牌留空=不修改已存令牌，「清除令牌」=保存时发空串清除。
 */
export function SkillsHubSettings({
  open,
  settings,
  canTest = true,
  onClose,
  onSaved,
}: SkillsHubSettingsProps) {
  const { language } = useTheme();
  const copy = HUB_COPY[language];
  const [baseUrl, setBaseUrl] = useState('');
  const [token, setToken] = useState('');
  const [clearToken, setClearToken] = useState(false);
  const [testing, setTesting] = useState(false);
  const [saving, setSaving] = useState(false);
  const [test, setTest] = useState<TestResult | null>(null);
  const [error, setError] = useState<string | null>(null);

  // 只在打开时按当时的状态初始化，避免状态异步刷新覆盖用户正在填的内容。
  const settingsRef = useRef(settings);
  settingsRef.current = settings;

  useEffect(() => {
    if (!open) return;
    setBaseUrl(settingsRef.current?.baseUrl ?? '');
    setToken('');
    setClearToken(false);
    setTesting(false);
    setSaving(false);
    setTest(null);
    setError(null);
  }, [open]);

  const busy = saving || testing;
  const trimmedBaseUrl = baseUrl.trim();
  const hasStoredToken = Boolean(settings?.hasToken);

  /** 要提交的令牌：输入优先；清除标记发空串；都没有则省略字段。 */
  const tokenPayload = (): string | undefined => {
    const typed = token.trim();
    if (typed) return typed;
    if (clearToken) return '';
    return undefined;
  };

  const pickPlaceholder = () => {
    if (clearToken) return copy.tokenClearing;
    if (hasStoredToken) return settings?.maskedToken || copy.tokenSaved;
    return copy.tokenPlaceholder;
  };

  const runTest = async () => {
    setTesting(true);
    setError(null);
    setTest(null);
    try {
      const payload: { baseUrl?: string; token?: string } = {};
      if (trimmedBaseUrl) payload.baseUrl = trimmedBaseUrl;
      const nextToken = tokenPayload();
      if (nextToken !== undefined) payload.token = nextToken;
      const result = await testStoreConnection(payload);
      setTest({
        tone: 'success',
        text: copy.testOk(result.displayName || result.baseUrl || trimmedBaseUrl, result.skills),
      });
    } catch (err) {
      setTest({ tone: 'danger', text: describeSkillError(err, language).message });
    } finally {
      setTesting(false);
    }
  };

  const submit = async () => {
    if (!trimmedBaseUrl) {
      setError(copy.errBaseRequired);
      return;
    }
    setSaving(true);
    setError(null);
    try {
      const payload: SkillStoreSettingsInput = { baseUrl: trimmedBaseUrl };
      const nextToken = tokenPayload();
      if (nextToken !== undefined) payload.token = nextToken;
      onSaved(await saveStoreSettings(payload));
    } catch (err) {
      setError(describeSkillError(err, language).message);
      setSaving(false);
    }
  };

  return (
    <AppDialog
      open={open}
      onClose={onClose}
      busy={busy}
      title={copy.title}
      footer={
        <>
          {canTest ? (
            <Button
              className="btn btn-sm skl-hub-test"
              htmlType="button"
              onClick={() => void runTest()}
              disabled={busy}
              size="small"
            >
              {testing ? copy.testing : copy.test}
            </Button>
          ) : null}
          <Button className="btn" htmlType="button" onClick={onClose} disabled={saving} data-autofocus>
            {copy.cancel}
          </Button>
          <Button
            className="btn btn-primary"
            htmlType="button"
            onClick={() => void submit()}
            disabled={busy}
           type="primary">
            {saving ? copy.saving : copy.save}
          </Button>
        </>
      }
    >
      <div className="field skl-hub-field">
        <label className="field-label" htmlFor="skl-hub-base">
          {copy.baseLabel}
        </label>
        <Input
          className="input skl-hub-mono"
          id="skl-hub-base"
          type="url"
          autoComplete="off"
          spellCheck={false}
          placeholder={DEFAULT_STORE_BASE_URL}
          value={baseUrl}
          onChange={(event) => {
            setBaseUrl(event.target.value);
            setError(null);
            setTest(null);
          }}
          disabled={busy}
        />
      </div>

      <div className="field skl-hub-field">
        <label className="field-label" htmlFor="skl-hub-token">
          {copy.tokenLabel}
        </label>
        <div className="input-group">
          <Input.Password
            className="input skl-hub-mono"
            id="skl-hub-token"

            autoComplete="new-password"
            spellCheck={false}
            placeholder={pickPlaceholder()}
            value={token}
            onChange={(event) => {
              setToken(event.target.value);
              setClearToken(false);
              setError(null);
              setTest(null);
            }}
            disabled={busy || clearToken}
          />
          {hasStoredToken ? (
            clearToken ? (
              <Button
                htmlType="button"
                onClick={() => {
                  setClearToken(false);
                  setTest(null);
                }}
                disabled={busy}
              >
                {copy.undoClear}
              </Button>
            ) : (
              <Button
                htmlType="button"
                onClick={() => {
                  setClearToken(true);
                  setToken('');
                  setError(null);
                  setTest(null);
                }}
                disabled={busy}
              >
                {copy.clearToken}
              </Button>
            )
          ) : null}
        </div>
      </div>

      {test ? (
        <div
          className={test.tone === 'danger' ? 'callout callout--danger skl-hub-alert' : 'callout skl-hub-alert'}
          role={test.tone === 'danger' ? 'alert' : 'status'}
        >
          <span>{test.text}</span>
        </div>
      ) : null}

      {error ? (
        <div className="callout callout--danger skl-hub-alert" role="alert">
          <span>{error}</span>
        </div>
      ) : null}
    </AppDialog>
  );
}
