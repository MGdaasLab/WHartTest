import { Checkbox, type CheckboxProps } from 'antd';

export type AppCheckboxProps = CheckboxProps;

/** 统一勾选框封装：直接透传 Ant Design `Checkbox`。 */
export function AppCheckbox(props: AppCheckboxProps) {
  return <Checkbox {...props} />;
}
