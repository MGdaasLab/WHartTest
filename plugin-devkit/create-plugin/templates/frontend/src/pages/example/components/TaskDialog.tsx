import { useEffect, useState } from 'react';
import { Button, Form, Input, Select } from 'antd';
import { AppDialog, AppForm, AppFormItem } from '../../../components';
import { pickCopy } from '../../../i18n';
import type { Language, ScaffoldTask } from '../../../types';

export interface TaskFormValues {
  title: string;
  owner: string;
  status: ScaffoldTask['status'];
}

export interface TaskDialogProps {
  open: boolean;
  task: ScaffoldTask | null;
  lang: Language;
  busy: boolean;
  canWrite: boolean;
  onClose: () => void;
  onSubmit: (values: TaskFormValues) => void;
}

const COPY: Record<Language, {
  title: string;
  editTitle: string;
  titleLabel: string;
  ownerLabel: string;
  statusLabel: string;
  statusTodo: string;
  statusDoing: string;
  statusDone: string;
  titleRequired: string;
  ownerRequired: string;
  cancel: string;
  save: string;
  readOnly: string;
}> = {
  zh: {
    title: '新建任务',
    editTitle: '编辑任务',
    titleLabel: '标题',
    ownerLabel: '负责人',
    statusLabel: '状态',
    statusTodo: '待处理',
    statusDoing: '进行中',
    statusDone: '已完成',
    titleRequired: '请输入标题',
    ownerRequired: '请输入负责人',
    cancel: '取消',
    save: '保存',
    readOnly: '当前上下文为只读',
  },
  en: {
    title: 'Create task',
    editTitle: 'Edit task',
    titleLabel: 'Title',
    ownerLabel: 'Owner',
    statusLabel: 'Status',
    statusTodo: 'To do',
    statusDoing: 'Doing',
    statusDone: 'Done',
    titleRequired: 'Enter a title',
    ownerRequired: 'Enter an owner',
    cancel: 'Cancel',
    save: 'Save',
    readOnly: 'The current context is read-only',
  },
};

export function TaskDialog({ open, task, lang, busy, canWrite, onClose, onSubmit }: TaskDialogProps) {
  const [form] = Form.useForm<TaskFormValues>();
  const t = pickCopy(lang, COPY);

  useEffect(() => {
    if (!open) return;
    form.setFieldsValue({
      title: task?.title ?? '',
      owner: task?.owner ?? '',
      status: task?.status ?? 'todo',
    });
  }, [form, open, task]);

  return (
    <AppDialog
      open={open}
      onClose={onClose}
      title={task ? t.editTitle : t.title}
      size="md"
      busy={busy}
      footer={(
        <>
          <Button data-autofocus onClick={onClose}>
            {t.cancel}
          </Button>
          <Button type="primary" disabled={!canWrite || busy} onClick={() => form.submit()}>
            {t.save}
          </Button>
        </>
      )}
    >
      <AppForm form={form} onFinish={onSubmit}>
        <AppFormItem name="title" label={t.titleLabel} rules={[{ required: true, message: t.titleRequired }]}>
          <Input disabled={!canWrite || busy} maxLength={80} />
        </AppFormItem>
        <AppFormItem name="owner" label={t.ownerLabel} rules={[{ required: true, message: t.ownerRequired }]}>
          <Input disabled={!canWrite || busy} maxLength={40} />
        </AppFormItem>
        <AppFormItem name="status" label={t.statusLabel}>
          <Select
            disabled={!canWrite || busy}
            options={[
              { value: 'todo', label: t.statusTodo },
              { value: 'doing', label: t.statusDoing },
              { value: 'done', label: t.statusDone },
            ]}
          />
        </AppFormItem>
        {!canWrite ? <div className="ant-form-item-extra">{t.readOnly}</div> : null}
      </AppForm>
    </AppDialog>
  );
}
