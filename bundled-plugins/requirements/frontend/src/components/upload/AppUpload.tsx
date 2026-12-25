import { Upload, type UploadProps } from 'antd';
import type { ReactNode } from 'react';

export type AppUploadProps<T = any> = UploadProps<T>;

function AppUploadWithoutDragger<T = any>(props: AppUploadProps<T>) {
  return <Upload<T> {...props} />;
}

type AppUploadComponent = (<T = any>(props: AppUploadProps<T>) => ReactNode) & {
  Dragger: typeof Upload.Dragger;
};

const AppUpload = AppUploadWithoutDragger as AppUploadComponent;
AppUpload.Dragger = Upload.Dragger;

export { AppUpload };
