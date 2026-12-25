import React, { useEffect, useState } from 'react';
import { App as AntdApp, Button, Form, Input, Select } from 'antd';
import { AppDialog, AppForm, AppFormItem } from '../../../components';
import { resolveError } from '../../../api';
import { createModule, renameModule } from '../hooks/useCases';
import { normalizeModulePath } from '../utils/moduleTree';
import type { Language } from '../../../types';
import type { Copy } from '../../../i18n';

export type ModulePromptRequest =
  | { kind: 'create'; parent: string }
  | { kind: 'rename'; target: string; leaf: string; parent: string };

export interface ModulePromptResult {
  kind: 'create' | 'rename';
  path: string;
  from?: string;
}

interface ModuleFormValues {
  name: string;
  parent: string;
}

interface Props {
  request: ModulePromptRequest | null;
  /** All directory paths (implicit parents included) for the parent picker. */
  paths: string[];
  lang: Language;
  t: Copy;
  onClose: () => void;
  onDone: (result: ModulePromptResult) => void;
}

/** Create / rename module directory dialog: parent directory select + leaf name input. */
export function ModuleDirectoryDialog({ request, paths, lang, t, onClose, onDone }: Props) {
  const { message } = AntdApp.useApp();
  const [form] = Form.useForm<ModuleFormValues>();
  const [busy, setBusy] = useState(false);
  const kind = request?.kind || 'create';

  useEffect(() => {
    if (!request) return;
    form.resetFields();
    form.setFieldsValue({
      name: request.kind === 'rename' ? request.leaf : '',
      parent: request.parent,
    });
    setBusy(false);
  }, [request, form]);

  const parentOptions = [
    { value: '', label: t.parentModuleRoot },
    ...(request?.kind === 'rename'
      ? paths.filter(
          (path) => path !== request.target && !path.startsWith(`${request.target} / `),
        )
      : paths
    ).map((path) => ({ value: path, label: path })),
  ];

  const submit = async (values: ModuleFormValues) => {
    if (!request || busy) return;
    const leaf = normalizeModulePath(values.name.trim());
    if (!leaf) return;
    const target = values.parent ? `${values.parent} / ${leaf}` : leaf;
    if (request.kind === 'rename' && target === request.target) {
      onClose();
      return;
    }
    setBusy(true);
    try {
      if (request.kind === 'create') {
        await createModule(target);
        message.success(t.moduleCreated);
        onDone({ kind: 'create', path: target });
      } else {
        await renameModule(request.target, target);
        message.success(t.savedOk);
        onDone({ kind: 'rename', from: request.target, path: target });
      }
      onClose();
    } catch (err) {
      const text = resolveError(err, t.errorCodes, lang);
      form.setFields([{ name: 'name', errors: [text] }]);
      message.error(text);
    } finally {
      setBusy(false);
    }
  };

  return (
    <AppDialog
      open={Boolean(request)}
      onClose={onClose}
      title={kind === 'rename' ? t.renameModuleTitle : t.newModule}
      size="sm"
      busy={busy}
      footer={
        <>
          <Button htmlType="button" onClick={onClose} disabled={busy}>
            {t.cancel}
          </Button>
          <Button
            htmlType="button"
            type="primary"
            loading={busy}
            disabled={busy}
            onClick={() => form.submit()}
          >
            {kind === 'rename' ? t.save : t.confirm}
          </Button>
        </>
      }
    >
      <AppForm
        key={request ? request.kind + ':' + (request.kind === 'rename' ? request.target : request.parent) : 'idle'}
        initialValues={
          request
            ? {
                name: request.kind === 'rename' ? request.leaf : '',
                parent: request.parent,
              }
            : { name: '', parent: '' }
        }
        form={form}
        layout="vertical"
        onFinish={(values) => void submit(values)}
        onFinishFailed={(errorInfo) => {
          if (errorInfo.errorFields?.length) message.error(t.nameRequired);
        }}
      >
        <AppFormItem name="parent" label={t.parentModuleLabel} style={{ marginBottom: 12 }}>
          <Select
            id="tc-module-parent"
            options={parentOptions}
            aria-label={t.parentModuleLabel}
          />
        </AppFormItem>
        <AppFormItem name="name" label={t.moduleNameLabel} style={{ marginBottom: 0 }} rules={[{ required: true, whitespace: true, message: t.nameRequired }]}>
          <Input
            id="tc-module-name"
            maxLength={100}
            autoComplete="off"
            data-autofocus
            placeholder={t.moduleNamePlaceholder}
            aria-label={t.moduleNameLabel}
            onKeyDown={(event) => {
              if (
                event.key !== 'Enter' ||
                event.nativeEvent.isComposing ||
                event.nativeEvent.keyCode === 229
              ) {
                return;
              }
              event.preventDefault();
              event.stopPropagation();
              form.submit();
            }}
          />
        </AppFormItem>
      </AppForm>
    </AppDialog>
  );
}
