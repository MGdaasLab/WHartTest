import { Button, type ButtonProps } from 'antd';

export type AppButtonProps = ButtonProps;

/** 统一按钮封装：直接透传 Ant Design `Button`。 */
export function AppButton(props: AppButtonProps) {
  return <Button {...props} />;
}
