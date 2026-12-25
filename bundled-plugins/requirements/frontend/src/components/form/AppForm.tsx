import type { ReactNode } from 'react';
import { Form, type FormItemProps, type FormProps } from 'antd';

export type AppFormProps = Omit<FormProps, 'children'> & { children?: ReactNode };
export type AppFormItemProps = FormItemProps;

/** 统一表单封装：默认纵向布局、32px 控件。 */
export function AppForm({ size = 'middle', layout = 'vertical', ...props }: AppFormProps) {
  return <Form {...props} size={size} layout={layout} />;
}

export function AppFormItem(props: AppFormItemProps) {
  return <Form.Item {...props} />;
}
