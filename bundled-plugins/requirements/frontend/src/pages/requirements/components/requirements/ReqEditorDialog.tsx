import { useEffect, useMemo, useRef, useState } from 'react';
import { Alert, App as AntdApp, Button, Form, Input, Select } from 'antd';
import { AppDialog, AppForm, AppFormItem } from '../../../../components';
import type { Copy } from '../../../../i18n';
import type { HostVersion } from '../../../../hooks/useHost';
import type { Requirement, RequirementDocument } from '../../../../types';
import { errMsg } from '../../../../api';
import { api } from '../../api';
import { notifyTestCaseRequirementChange } from '../../utils/notify';
import { docVersionSummaries, modulesOf, requirementContentChanged } from './shared';

interface ReqFormValues {
  title: string;
  documentId?: string;
  docVersionId: string;
  moduleId?: string;
  priority: string;
  owner: string;
  projectVersionId: string;
  description: string;
  acceptance: string;
  tags: string;
}

export interface ReqEditorDialogProps {
  open: boolean;
  editing: Requirement | null;
  docs: RequirementDocument[];
  versions: HostVersion[];
  versionNames: Record<string, string>;
  /** 新建时的预填：当前树 / 筛选范围与顶栏版本、默认负责人。 */
  defaults: {
    docId: string;
    moduleId: string;
    docVersionId: string;
    projectVersionId: string;
    owner: string;
  };
  copy: Copy;
  onClose: () => void;
  onSaved: (saved: Requirement, isNew: boolean) => void;
}

function defaultDocVersionId(doc: RequirementDocument | null, preferId: string): string {
  const vers = docVersionSummaries(doc);
  if (!vers.length) return '';
  if (preferId && vers.some((v) => v.id === preferId)) return preferId;
  const matched = doc ? String((doc as Record<string, unknown>).matchedVersionId || '') : '';
  if (matched && vers.some((v) => v.id === matched)) return matched;
  return vers[0].id;
}

/** 新建 / 编辑需求弹框：字段齐全，保存调 requirements/create|update 并通知 test-cases 变更。 */
export function ReqEditorDialog({
  open,
  editing,
  docs,
  versions,
  versionNames,
  defaults,
  copy,
  onClose,
  onSaved,
}: ReqEditorDialogProps) {
  const { message } = AntdApp.useApp();
  const [form] = Form.useForm<ReqFormValues>();
  const [saving, setSaving] = useState(false);
  const [saveError, setSaveError] = useState('');
  const docId = Form.useWatch('documentId', form) || '';
  const projectVersionId = Form.useWatch('projectVersionId', form) || '';

  // docs / defaults 是父级派生的数组对象：身份每次渲染都可能变，收进 ref，
  // 预填只随「打开 / 切换编辑对象」发生，不吞掉用户编辑到一半的表单值。
  const docsRef = useRef(docs);
  docsRef.current = docs;
  const defaultsRef = useRef(defaults);
  defaultsRef.current = defaults;

  useEffect(() => {
    if (!open) return;
    setSaveError('');
    const initDocId = editing ? String(editing.documentId || '') : defaultsRef.current.docId;
    const doc = docsRef.current.find((d) => d.id === initDocId) || null;
    form.setFieldsValue({
      title: editing ? editing.title : '',
      documentId: initDocId || undefined,
      docVersionId: defaultDocVersionId(doc, editing ? String(editing.docVersionId || '') : defaultsRef.current.docVersionId),
      moduleId: editing ? (String(editing.moduleId || '') || undefined) : (defaultsRef.current.moduleId || undefined),
      priority: editing ? String(editing.priority || 'P1') : 'P1',
      owner: editing ? String(editing.owner || '') : defaultsRef.current.owner,
      projectVersionId: editing ? String(editing.projectVersionId || '') : defaultsRef.current.projectVersionId,
      description: editing ? String(editing.description || '') : '',
      acceptance: editing && Array.isArray(editing.acceptanceCriteria) ? editing.acceptanceCriteria.map((a) => String(a)).join('\n') : '',
      tags: editing && Array.isArray(editing.tags) ? editing.tags.map((t) => String(t)).join(', ') : '',
    });
  }, [open, editing, form]);

  const currentDoc = useMemo(() => docs.find((d) => d.id === docId) || null, [docs, docId]);
  const moduleOptions = useMemo(
    () => modulesOf(currentDoc).map((m) => ({ value: m.id, label: m.name })),
    [currentDoc],
  );
  const docVersionOptions = useMemo(
    () => docVersionSummaries(currentDoc).map((v) => ({
      value: v.id,
      label: v.projectVersionName ? v.versionLabel + ' · ' + v.projectVersionName : v.versionLabel,
    })),
    [currentDoc],
  );
  const pvOptions = useMemo(() => [
    { value: '', label: copy.unassignedVersion },
    ...versions
      .filter((v) => v.status !== 'archived' || v.id === projectVersionId)
      .map((v) => ({ value: v.id, label: v.name })),
  ], [versions, projectVersionId, copy]);

  const handleDocChange = (nextDocId: string) => {
    const doc = docs.find((d) => d.id === nextDocId) || null;
    const mods = modulesOf(doc);
    const wantedModule = form.getFieldValue('moduleId');
    form.setFieldsValue({
      moduleId: mods.some((m) => m.id === wantedModule) ? wantedModule || undefined : undefined,
      docVersionId: defaultDocVersionId(doc, ''),
    });
  };

  const handleFinish = async (values: ReqFormValues) => {
    const title = String(values.title || '').trim();
    if (!title) {
      message.error(copy.errTitleRequired);
      return;
    }
    const pvId = String(values.projectVersionId || '');
    const payload: Record<string, unknown> = {
      title,
      documentId: String(values.documentId || ''),
      docVersionId: String(values.docVersionId || ''),
      moduleId: String(values.moduleId || ''),
      priority: String(values.priority || 'P1'),
      owner: String(values.owner || '').trim(),
      projectVersionId: pvId,
      projectVersionName: pvId ? versionNames[pvId] || '' : '',
      description: String(values.description || '').trim(),
      acceptanceCriteria: String(values.acceptance || '')
        .split('\n')
        .map((s) => s.trim())
        .filter(Boolean),
      tags: String(values.tags || '')
        .split(/[,，]/)
        .map((s) => s.trim())
        .filter(Boolean),
    };
    setSaving(true);
    setSaveError('');
    try {
      const before = editing;
      let saved: Requirement;
      if (before) {
        payload.id = before.id;
        saved = (await api.updateRequirement(payload)).requirement;
      } else {
        saved = (await api.createRequirement(payload)).requirement;
      }
      if (before && saved && requirementContentChanged(before, saved)) {
        // 弱依赖旁路：不阻塞保存流程，失败静默
        void notifyTestCaseRequirementChange({
          changed: [{
            id: saved.id,
            code: saved.code || '',
            title: saved.title || '',
            reason: copy.reqChangedReasonEdited,
          }],
        });
      }
      message.success(copy.savedOk);
      onSaved(saved, !before);
    } catch (err) {
      // 保存失败的内联错误常驻在抽屉里，直到下一次提交或关闭（WHTEST-1317）
      setSaveError(errMsg(err));
    } finally {
      setSaving(false);
    }
  };

  return (
    <AppDialog
      open={open}
      onClose={onClose}
      title={editing ? copy.editReq : copy.createReq}
      size="md"
      busy={saving}
      footer={
        <div style={{ display: 'flex', justifyContent: 'flex-end', gap: 8 }}>
          <Button onClick={onClose}>{copy.cancel}</Button>
          <Button type="primary" loading={saving} onClick={() => form.submit()}>{copy.save}</Button>
        </div>
      }
    >
      {editing ? (
        <div className="drawer-meta" style={{ marginBottom: 12 }}>
          {String(editing.code || '')} · {String(editing.documentName || '-')}
        </div>
      ) : null}
      {saveError ? (
        <Alert
          type="error"
          showIcon
          role="alert"
          message={saveError}
          closable
          onClose={() => setSaveError('')}
          style={{ marginBottom: 12 }}
        />
      ) : null}
      <AppForm form={form} onFinish={handleFinish}>
        <AppFormItem
          name="title"
          label={copy.colTitle}
          required
          rules={[{ required: true, message: copy.errTitleRequired }]}
        >
          <Input maxLength={120} autoComplete="off" />
        </AppFormItem>
        <div className="form-grid">
          <AppFormItem name="documentId" label={copy.linkedDoc}>
            <Select
              allowClear
              placeholder={copy.placeholderLinkedDoc}
              options={docs.map((d) => ({ value: d.id, label: d.name }))}
              onChange={(v) => handleDocChange(String(v || ''))}
            />
          </AppFormItem>
          <AppFormItem name="docVersionId" label={copy.docVersion}>
            <Select
              allowClear
              disabled={!docId || docVersionOptions.length === 0}
              options={[{ value: '', label: copy.noDocVersionOpt }, ...docVersionOptions]}
            />
          </AppFormItem>
          <AppFormItem name="moduleId" label={copy.colModule}>
            <Select allowClear disabled={!docId || moduleOptions.length === 0} placeholder={copy.placeholderModule} options={moduleOptions} />
          </AppFormItem>
          <AppFormItem name="priority" label={copy.colPriority}>
            <Select options={['P0', 'P1', 'P2'].map((p) => ({ value: p, label: p }))} />
          </AppFormItem>
          <AppFormItem name="owner" label={copy.colOwner}>
            <Input maxLength={60} autoComplete="off" />
          </AppFormItem>
          <AppFormItem name="projectVersionId" label={copy.projectVersion}>
            <Select options={pvOptions} />
          </AppFormItem>
        </div>
        <AppFormItem name="description" label={copy.reqDescription}>
          <Input.TextArea rows={4} />
        </AppFormItem>
        <AppFormItem name="acceptance" label={copy.acceptanceCriteria}>
          <Input.TextArea rows={5} />
        </AppFormItem>
        <AppFormItem name="tags" label={copy.tagsLabel}>
          <Input maxLength={200} placeholder={copy.placeholderTags} autoComplete="off" />
        </AppFormItem>
      </AppForm>
    </AppDialog>
  );
}
