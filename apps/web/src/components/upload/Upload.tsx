import { Upload, type UploadProps } from 'antd';

export type AppUploadProps<T = any> = UploadProps<T>;

/** 统一上传封装，保持 Ant Design 原生行为与类型。 */
export function AppUpload<T = any>(props: AppUploadProps<T>) {
  return <Upload<T> {...props} />;
}
