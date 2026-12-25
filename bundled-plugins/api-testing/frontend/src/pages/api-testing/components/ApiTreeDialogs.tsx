/**
 * 接口树的目录 / 选择接口对话框：
 * - GroupPromptDialog：新建目录（可带上级）、重命名目录（上级下拉排除自身子树）；
 * - PickApiDialog：新建接口用例前先选定归属接口。
 */
import React, { useEffect, useMemo, useRef, useState } from 'react';
import { App as AntdApp, Button, Form, type FormProps, Input, Select } from 'antd';
import { canWriteLibrary, resolveError, write } from '../../../api';
import { AppDialog } from '../../../components/AppDialog';
import { AppForm, AppFormItem } from '../../../components/form';
import { MethodBadge } from '../../../components/badges';
import { useHost } from '../../../hooks/useHost';
import { usePluginModalMask } from '../../../hooks/usePluginModalMask';
import { getCopy } from '../../../i18n';
import { normalizeDirPath, strText, type ApiRow } from './apiTreeModel';
import { buildApiPickTree } from './picktree/pickTreeModel';
import { PickTree } from './picktree/PickTree';

export type GroupPromptRequest =
  | { kind: 'create'; parent?: string }
  | { kind: 'rename'; target: string; parent?: string };

interface GroupPromptFormValues {
  parent?: string;
  name: string;
}

export interface GroupPromptDialogProps {
  request: GroupPromptRequest | null;
  paths: string[];
  onClose: () => void;
  onDone: () => void;
}

export function GroupPromptDialog({ request, paths, onClose, onDone }: GroupPromptDialogProps) {
  const host = useHost();
  const t = getCopy(host.lang);
  const { message } = AntdApp.useApp();
  usePluginModalMask(Boolean(request));

  const [form] = Form.useForm<GroupPromptFormValues>();
  const [busy, setBusy] = useState(false);

  const inputRef = useRef<{ focus: () => void } | null>(null);
  const kind = request?.kind || '';
  const isDir = kind === 'create' || kind === 'rename';

  useEffect(() => {
    if (!request) return;
    form.resetFields();
    form.setFieldsValue({
      name: '',
      parent: strText(request.parent),
    });
    setBusy(false);
  }, [form, request]);

  const submit = async (values: GroupPromptFormValues) => {
    if (!request || busy) return;
    const trimmed = values.name.trim();
    if (!canWriteLibrary()) {
      message.error(t.versionRequired);
      return;
    }
    let directoryTarget = '';
    if (request.kind === 'create' || request.kind === 'rename') {
      const leaf = normalizeDirPath(trimmed);
      if (!leaf) {
        inputRef.current?.focus();
        message.error(t.nameRequired);
        return;
      }
      directoryTarget = values.parent ? `${values.parent}/${leaf}` : leaf;
      if (request.kind === 'rename' && directoryTarget === request.target) {
        onClose();
        return;
      }
    }
    setBusy(true);
    try {
      if (request.kind === 'create') {
        await write('modules/create', { name: directoryTarget });
        message.success(t.groupCreated);
        onDone();
      } else {
        await write('modules/rename', { from: request.target, to: directoryTarget });
        message.success(t.saved);
        onDone();
      }
      onClose();
    } catch (err) {
      form.setFields([{ name: 'name', errors: [resolveError(err) || t.nameRequired] }]);
      inputRef.current?.focus();
      const msg = resolveError(err);
      if (msg) message.error(msg);
    } finally {
      setBusy(false);
    }
  };

  const onFinishFailed: NonNullable<FormProps<GroupPromptFormValues>['onFinishFailed']> = () => {
    message.error(t.nameRequired);
    inputRef.current?.focus();
  };

  const parentOptions = [
    { value: '', label: t.parentDirectoryRoot },
    ...paths.map((name) => ({ value: name, label: name })),
  ];

  const titles: Record<string, string> = {
    create: t.newGroupTitle,
    rename: t.renameGroupTitle,
  };
  const labels: Record<string, string> = {
    create: t.groupNameLabel,
    rename: t.groupNameLabel,
  };
  const okLabels: Record<string, string> = {
    create: t.actionCreate,
    rename: t.save,
  };

  return (
    <AppDialog
      open={Boolean(request)}
      onClose={onClose}
      title={titles[kind] || ''}
      size="sm"
      busy={busy}
      footer={
        <div className="at-dlg-foot">
          <Button onClick={onClose}>{t.cancel}</Button>
          <Button type="primary" loading={busy} disabled={busy} onClick={() => form.submit()}>
            {okLabels[kind] || t.save}
          </Button>
        </div>
      }
    >
      <AppForm
        form={form}
        component={false}
        onFinish={(values) => void submit(values)}
        onFinishFailed={onFinishFailed}
      >
        {isDir ? (
          <AppFormItem name="parent" className="at-prompt-parent">
            <Select
              id="at-prompt-parent"
              options={parentOptions}
              aria-label={t.parentDirectoryLabel}
            />
          </AppFormItem>
        ) : null}
        <AppFormItem
          name="name"
          noStyle
          rules={[{ required: true, whitespace: true, message: t.nameRequired }]}
        >
          <Input
            id="at-prompt-input"
            ref={(el) => {
              inputRef.current = el;
            }}
            maxLength={100}
            autoComplete="off"
            data-autofocus
            placeholder={isDir ? t.groupNamePlaceholder : ''}
            aria-label={labels[kind] || ''}
            onKeyDown={(e) => {
              if (e.key !== 'Enter' || e.nativeEvent.isComposing || e.nativeEvent.keyCode === 229) return;
              e.preventDefault();
              form.submit();
            }}
          />
        </AppFormItem>
      </AppForm>
    </AppDialog>
  );
}

export interface PickApiDialogProps {
  open: boolean;
  apis: ApiRow[];
  cappedTotal?: number;
  onClose: () => void;
  onPick: (apiId: string) => void;
}

/** 新建接口用例前的接口选择框：接口用例必须挂在接口下，先选定归属。
 * 目录树展示（WHTEST-2357，与接口页 / AI 生成同风格）：搜索过滤、点行选中、底部确认。 */
export function PickApiDialog({ open, apis, cappedTotal, onClose, onPick }: PickApiDialogProps) {
  const host = useHost();
  const t = getCopy(host.lang);
  usePluginModalMask(open);

  const [picked, setPicked] = useState('');

  useEffect(() => {
    if (!open) return;
    setPicked('');
  }, [open]);

  // 空目录不进选择树：注册表目录只在接口页主树里有意义，挑选时只按命中接口摊开。
  const tree = useMemo(
    () => buildApiPickTree(apis, [], '', host.lang, cappedTotal ?? 0),
    [apis, cappedTotal, host.lang],
  );

  const selected = picked ? apis.find((api) => api.id === picked) : null;

  // 行点击只对接口行生效（点行=选中）；目录行交给展开箭头。
  const onTreeSelect = (_keys: React.Key[], info: { node: { key: React.Key }; selected: boolean }): void => {
    const k = String(info.node.key);
    if (!k.startsWith('a:')) return;
    setPicked(info.selected ? k.slice(2) : '');
  };

  return (
    <AppDialog
      open={open}
      onClose={onClose}
      title={t.newTestPickTitle}
      size="sm"
      footer={
        <div className="at-dlg-foot">
          <Button onClick={onClose}>{t.cancel}</Button>
          <Button type="primary" disabled={!picked} onClick={() => picked && onPick(picked)}>
            {t.confirm}
          </Button>
        </div>
      }
    >
      <div className="at-stack">
        <div className="at-field">
          {apis.length ? (
            <PickTree
              className="app-tree at-pick-tree"
              nodes={tree.nodes}
              meta={tree.meta}
              t={t}
              countTitle={t.newTestPickLabel}
              showSearch
              searchPlaceholder={t.searchApiPlaceholder}
              aria-label={t.newTestPickLabel}
              selectedKeys={picked ? [`a:${picked}`] : []}
              onSelect={onTreeSelect}
            />
          ) : (
            <div className="at-hint">{t.emptyApis}</div>
          )}
        </div>
        {selected ? (
          <div className="at-pick-api-preview">
            <MethodBadge method={strText(selected.method)} />
            <span className="at-ellipsis" title={strText(selected.name)}>
              {strText(selected.name)}
            </span>
            <span className="at-muted at-mono at-ellipsis" title={strText(selected.path)}>
              {strText(selected.path)}
            </span>
          </div>
        ) : null}
      </div>
    </AppDialog>
  );
}
