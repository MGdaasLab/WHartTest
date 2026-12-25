import { Button } from 'antd';
/**
 * 开关（theme.css 的 `.switch`）：role="switch" 按钮，宿主与页面共用。
 * 原在 pages/notifications/Notifications.ui.tsx，个人通知设置弹窗（host/）也要用，
 * 宿主不能 import pages/（会成环），故上移至此；页面模块从本文件引入。
 */
export function Switch({
  on,
  label,
  disabled = false,
  onChange,
}: {
  on: boolean;
  label: string;
  disabled?: boolean;
  onChange: () => void;
}) {
  return (
    <Button
      htmlType="button"
      className={on ? 'switch on' : 'switch'}
      role="switch"
      aria-checked={on}
      aria-label={label}
      disabled={disabled}
      onClick={onChange}
    />
  );
}
