/**
 * 接口新建 / 编辑对话框（AppDialog）：只管身份字段（名称 ≤200 / 方法 / 目录下拉选择 / 路径 ≤4096）；
 * 目录从已有目录（注册目录 ∪ 接口目录，父组件传入）里选，「新建目录…」时用内联输入框补名字（≤100），
 * 与「移动到目录」弹窗同一口径（WHTEST-1569）。参数、Body 示例与字段说明的文档在调试台的「文档」
 * 分段里维护。编辑时先 `apis/get`，标题下 meta 显示编号 + 来源 tag + 状态 pill，页脚显示更新时间。
 * 新建成功回传接口行，父组件自动选中进调试台。
 */
import React, { useEffect, useRef, useState } from 'react';
import { App as AntdApp, Button, Form, Input, Select } from 'antd';
import { AppDialog } from '../../../components/AppDialog';
import { AppForm, AppFormItem } from '../../../components/form';
import { MethodBadge, ApiStatusPill } from '../../../components/badges';
import { canWriteLibrary, codedError, read, resolveError, write } from '../../../api';
import { METHODS } from '../../../constants';
import { formatTime } from '../../../utils/format';
import { useHost } from '../../../hooks/useHost';
import { usePluginModalMask } from '../../../hooks/usePluginModalMask';
import { getCopy } from '../../../i18n';
import { NEW_DIR, normalizeDirPath, strText, type ApiRow } from './apiTreeModel';

const NON_TEXT_INPUT_TYPES = new Set([
  'button', 'submit', 'reset', 'checkbox', 'radio', 'file', 'image', 'range', 'color',
]);

export interface ApiDialogProps {
  open: boolean;
  /** 编辑已有接口传其 id；空串 = 新建。 */
  apiId: string;
  /** 新建时预填目录。 */
  prefillModule?: string;
  /** 现有目录路径全集（含祖先段），目录下拉的选项来源。 */
  paths: string[];
  onClose: () => void;
  onSaved: (item: ApiRow | null, isCreate: boolean) => void;
}

interface ApiFormValues {
  name: string;
  method: string;
  dir: string;
  newDir: string;
  path: string;
}

export function ApiDialog({ open, apiId, prefillModule, paths, onClose, onSaved }: ApiDialogProps) {
  const host = useHost();
  const t = getCopy(host.lang);
  const { message } = AntdApp.useApp();
  const [form] = Form.useForm<ApiFormValues>();
  usePluginModalMask(open);

  const [detail, setDetail] = useState<ApiRow | null>(null);
  const [loading, setLoading] = useState(false);
  const [saving, setSaving] = useState(false);

  const seqRef = useRef(0);
  const readOnly = !canWriteLibrary();
  const dir = Form.useWatch('dir', form) || '';
  const method = Form.useWatch('method', form) || 'GET';
  const isNewDir = dir === NEW_DIR;


  useEffect(() => {
    if (!open) return undefined;
    const seq = ++seqRef.current;
    setDetail(null);
    setLoading(false);
    setSaving(false);
    form.setFieldsValue({
      name: '',
      method: 'GET',
      dir: normalizeDirPath(prefillModule),
      newDir: '',
      path: '',
    });
    if (apiId) {
      setLoading(true);
      void (async () => {
        try {
          const res = (await read('apis/get', { id: apiId })) as { item?: unknown } | null;
          if (seq !== seqRef.current) return;
          const item = ((res?.item ?? null) as ApiRow | null) || null;
          if (!item) throw codedError('not_found', '');
          setDetail(item);
          form.setFieldsValue({
            name: strText(item.name),
            method: strText(item.method).toUpperCase() || 'GET',
            dir: normalizeDirPath(item.module),
            path: strText(item.path),
          });
        } catch (err) {
          if (seq !== seqRef.current) return;
          onClose();
          const msg = resolveError(err);
          if (msg) message.error(msg);
        } finally {
          if (seq === seqRef.current) setLoading(false);
        }
      })();
    }
    return () => {
      seqRef.current += 1;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, apiId, prefillModule]);


  const submit = async (values: ApiFormValues) => {
    if (saving) return;
    if (!canWriteLibrary()) {
      message.error(t.versionRequired);
      return;
    }
    const trimmedName = values.name.trim();
    const trimmedPath = values.path.trim();
    let moduleValue = normalizeDirPath(values.dir);
    if (isNewDir) {
      moduleValue = normalizeDirPath(values.newDir);
      if (!moduleValue) return;
    }
    const payload = {
      name: trimmedName,
      method: values.method,
      path: trimmedPath,
      module: moduleValue,
    };
    setSaving(true);
    try {
      const res = (await write(apiId ? 'apis/update' : 'apis/create', apiId ? { id: apiId, ...payload } : payload)) as {
        item?: unknown;
      } | null;
      message.success(t.saved);
      onClose();
      onSaved(((res?.item ?? null) as ApiRow | null) || null, !apiId);
    } catch (err) {
      const msg = resolveError(err);
      if (msg) message.error(msg);
    } finally {
      setSaving(false);
    }
  };

  const onBodyKeyDown = (e: React.KeyboardEvent<HTMLElement>) => {
    if (readOnly) return;
    if (e.key !== 'Enter' || e.nativeEvent.defaultPrevented || e.repeat || e.nativeEvent.isComposing || e.nativeEvent.keyCode === 229) return;
    const el = e.target as HTMLElement | null;
    if (!el || el.isContentEditable) return;
    if (el.tagName === 'TEXTAREA' || el.tagName === 'BUTTON') return;
    if (el.tagName !== 'INPUT' || e.ctrlKey || e.metaKey || e.altKey) return;
    if (NON_TEXT_INPUT_TYPES.has((el as HTMLInputElement).type || '')) return;
    e.preventDefault();
    e.stopPropagation();
    form.submit();
  };

  const methodOptions = [...METHODS, ...(METHODS.includes(method as (typeof METHODS)[number]) ? [] : [method])]
    .filter(Boolean)
    .map((m) => ({ value: m, label: m }));

  const meta = detail ? (
    <span className="at-dlg-meta">
      <span className="at-code">{strText(detail.code)}</span>
      <span className="at-tag">
        {(t.apiSourceLabels as Record<string, string>)[strText(detail.source)] || strText(detail.source) || ''}
      </span>
      <ApiStatusPill status={strText(detail.status)} />
    </span>
  ) : null;

  return (
    <AppDialog
      open={open}
      onClose={onClose}
      title={apiId ? t.editApi : t.newApi}
      size="md"
      busy={saving}
      footer={
        <div className="at-dlg-foot">
          <span className="at-muted at-ellipsis">
            {loading ? t.loading : detail ? `${t.colUpdated} ${formatTime(detail.updatedAt)}` : ''}
          </span>
          <span className="at-spacer" />
          <Button onClick={onClose}>{readOnly ? t.close : t.cancel}</Button>
          {!readOnly ? (
            <Button type="primary" loading={saving} disabled={saving || loading} onClick={() => form.submit()}>
              {t.save}
            </Button>
          ) : null}
        </div>
      }
    >
      <div className="at-stack" onKeyDown={onBodyKeyDown}>
        {meta ? <div>{meta}</div> : null}
        <AppForm form={form} layout="vertical" onFinish={(values) => void submit(values)}>
          <AppFormItem name="name" label={t.colName} required style={{ marginBottom: 12 }} rules={[{ required: true, whitespace: true, message: t.nameRequired }]}>
            <Input
              id="at-api-name"
              maxLength={200}
              autoComplete="off"
              data-autofocus
              disabled={readOnly}
              aria-label={t.colName}
            />
          </AppFormItem>
          <div className="at-grid at-grid--2">
            <AppFormItem name="method" label={t.methodLabel} required style={{ marginBottom: 12 }}>
              <Select
                id="at-api-method"
                options={methodOptions}
                disabled={readOnly}
                aria-label={t.methodLabel}
                labelRender={(props) => <MethodBadge method={strText(props.label)} />}
                optionRender={(option) => <MethodBadge method={strText(option.value)} />}
              />
            </AppFormItem>
            <AppFormItem name="dir" label={t.colModule} style={{ marginBottom: 12 }}>
              <Select
                id="at-api-module"
                showSearch
                optionFilterProp="label"
                options={[
                  { value: '', label: t.noModule },
                  ...paths.map((name) => ({ value: name, label: name })),
                  { value: NEW_DIR, label: t.moveNewGroup },
                ]}
                disabled={readOnly}
                aria-label={t.colModule}
              />
            </AppFormItem>
          </div>
          {isNewDir ? (
            <AppFormItem name="newDir" label={t.newGroupName} style={{ marginBottom: 12 }} rules={[{ required: true, whitespace: true, message: t.nameRequired }]}>
              <Input
                id="at-api-module-new"
                maxLength={100}
                autoComplete="off"
                placeholder={t.groupNamePlaceholder}
                disabled={readOnly}
                aria-label={t.newGroupName}
              />
            </AppFormItem>
          ) : null}
          <AppFormItem name="path" label={t.pathLabel} required style={{ marginBottom: 8 }} rules={[{ required: true, whitespace: true, message: t.pathRequired }]}>
            <Input
              id="at-api-path"
              className="at-mono"
              maxLength={4096}
              autoComplete="off"
              spellCheck={false}
              placeholder="/api/…"
              disabled={readOnly}
              aria-label={t.pathLabel}
            />
          </AppFormItem>
        </AppForm>
        <p className="at-field-hint">{t.newApiHint}</p>
      </div>
    </AppDialog>
  );
}
