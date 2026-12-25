/**
 * 修改密码（账号设置弹窗 →「修改密码」分区）：当前登录账号自助改密，登录即可、不设权限点。
 *
 * 表单沿用原「个人资料」弹窗里的改密口径：当前密码 + 新密码（至少 8 位）+ 确认新密码，
 * 提交到 POST /api/v1/auth/change-password。原「个人资料」弹窗已随账号设置收编下线，
 * 修改密码作为独立分区住在这里；成功后清空表单并提示，弹窗保持打开。
 * 「保存」经 actionsHost 渲染到弹窗底部，与其他分区同款。
 */
import { useCallback, useState } from 'react';
import { createPortal } from 'react-dom';
import { Button, Input } from 'antd';
import { Save } from 'lucide-react';
import { ApiError, apiRequest } from '../../lib/api';
import { shellCopy } from '../../host/i18n';
import { useTheme } from '../../host/ThemeProvider';

export interface PasswordPaneProps {
  /** 弹窗底部的动作位：保存按钮经 portal 渲染到这里（账号设置弹窗挂载后才有值）。 */
  actionsHost?: HTMLElement | null;
}

export function PasswordPane({ actionsHost }: PasswordPaneProps) {
  const { language } = useTheme();
  const t = shellCopy(language);

  const [curPwd, setCurPwd] = useState('');
  const [newPwd, setNewPwd] = useState('');
  const [confirmPwd, setConfirmPwd] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [done, setDone] = useState(false);

  const change = (setter: (value: string) => void) => (value: string) => {
    setter(value);
    // 再次输入即清掉上一次的结果提示：错误与成功都不跨输入残留。
    setError(null);
    setDone(false);
  };

  const submit = useCallback(async () => {
    if (busy) return;
    if (newPwd.trim().length < 8) {
      setError(t.passwordMinLength);
      return;
    }
    if (newPwd !== confirmPwd) {
      setError(t.passwordMismatch);
      return;
    }
    setBusy(true);
    setError(null);
    try {
      await apiRequest('/api/v1/auth/change-password', {
        method: 'POST',
        json: { currentPassword: curPwd, newPassword: newPwd },
      });
      setDone(true);
      setCurPwd('');
      setNewPwd('');
      setConfirmPwd('');
    } catch (err) {
      setError(err instanceof ApiError ? err.message : t.passwordChangeFailed);
    } finally {
      setBusy(false);
    }
  }, [busy, confirmPwd, curPwd, newPwd, t.passwordChangeFailed, t.passwordMinLength, t.passwordMismatch]);

  const saveButton = (
    <Button
      htmlType="button"
      type="primary"
      loading={busy}
      disabled={!curPwd || !newPwd || !confirmPwd}
      onClick={() => void submit()}
    >
      {!busy ? <Save size={15} /> : null}
      {busy ? t.saving : t.save}
    </Button>
  );

  return (
    <div className="ps-rows" data-page="account-password">
      <div className="ps-row">
        <span className="ps-row-label">{t.currentPassword}</span>
        <span className="ps-row-control">
          <Input.Password
            className="input ps-pwd-input"
            value={curPwd}
            onChange={(e) => change(setCurPwd)(e.target.value)}
            autoComplete="current-password"
            disabled={busy}
          />
        </span>
      </div>
      <div className="ps-row">
        <span className="ps-row-label">{t.newPassword}</span>
        <span className="ps-row-control">
          <Input.Password
            className="input ps-pwd-input"
            value={newPwd}
            onChange={(e) => change(setNewPwd)(e.target.value)}
            autoComplete="new-password"
            disabled={busy}
          />
        </span>
      </div>
      <div className="ps-row">
        <span className="ps-row-label">{t.confirmPassword}</span>
        <span className="ps-row-control">
          <Input.Password
            className="input ps-pwd-input"
            value={confirmPwd}
            onChange={(e) => change(setConfirmPwd)(e.target.value)}
            autoComplete="new-password"
            disabled={busy}
          />
        </span>
      </div>
      {error ? (
        <div className="callout callout--danger" role="alert">
          <span>{error}</span>
        </div>
      ) : null}
      {done ? (
        <div className="callout" role="status">
          <span>{t.passwordChanged}</span>
        </div>
      ) : null}
      {actionsHost ? createPortal(saveButton, actionsHost) : null}
    </div>
  );
}
