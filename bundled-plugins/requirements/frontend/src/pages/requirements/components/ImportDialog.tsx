import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { App, Button, Checkbox, Form, Input, Segmented, Select, Tag } from 'antd';
import type { FormProps, InputRef } from 'antd';
import { AppDialog, AppForm, AppFormItem } from '../../../components';
import { useHost } from '../../../hooks/useHost';
import { formatSize } from '../utils/format';
import { notifyTestCaseRequirementChange } from '../utils/notify';
import { api, type ImportPreviewResult } from '../api';
import type { RequirementDocument } from '../../../types';

export interface ImportDialogProps {
  open: boolean;
  mode: 'new' | 'version';
  presetDocId?: string;
  documents: RequirementDocument[];
  onClose: () => void;
  /** 导入成功后回调：targetDocId 与建议切换到的主视图。 */
  onImported: (targetDocId: string, nextView: 'docs' | 'reqs') => void;
}

interface PickedFile {
  filename: string;
  size: number;
  base64: string;
}

interface ImportFormValues {
  importMode: 'new' | 'version';
  projectVersionId?: string;
  docName: string;
  targetDocId: string;
  docVersion: string;
  changeNote: string;
  autoSplit: boolean;
}

type FieldName = 'docVersion' | 'projectVersionId' | 'docName';

/** 版本号冲突 → 文档版本号字段；文档重名 → 文档名称字段；其余 → 通用错误行（WHTEST-1195）。 */
const IMPORT_ERROR_FIELDS: Array<{ codes: string[]; field: FieldName }> = [
  { codes: ['duplicate_version', 'missing_doc_version'], field: 'docVersion' },
  { codes: ['missing_project_version'], field: 'projectVersionId' },
  { codes: ['duplicate_document_name', 'invalid_document_name'], field: 'docName' },
];

const FORM_FIELD_NAMES: FieldName[] = ['docVersion', 'projectVersionId', 'docName'];

function readFileAsBase64(file: File): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => {
      const res = String(reader.result || '');
      const idx = res.indexOf(',');
      resolve(idx >= 0 ? res.slice(idx + 1) : res);
    };
    reader.onerror = () => reject(new Error('Failed to read file'));
    reader.readAsDataURL(file);
  });
}

export function ImportDialog({ open, mode, presetDocId, documents, onClose, onImported }: ImportDialogProps) {
  const host = useHost();
  const copy = host.t;
  const { message } = App.useApp();
  const [form] = Form.useForm<ImportFormValues>();
  const watchedMode = Form.useWatch('importMode', form);
  const importMode = watchedMode || mode;
  const watchedAutoSplit = Form.useWatch('autoSplit', form);
  const autoSplit = watchedAutoSplit ?? true;
  const [file, setFile] = useState<PickedFile | null>(null);
  const [preview, setPreview] = useState<ImportPreviewResult | null>(null);
  const [previewLoading, setPreviewLoading] = useState(false);
  const [previewError, setPreviewError] = useState('');
  const [moduleLevel, setModuleLevel] = useState<number | null>(null);
  const [selection, setSelection] = useState<Set<number>>(new Set());
  const [generalError, setGeneralError] = useState('');
  const [submitting, setSubmitting] = useState(false);
  const fileInputRef = useRef<HTMLInputElement>(null);
  const docNameRef = useRef<InputRef>(null);
  const docVersionRef = useRef<InputRef>(null);
  const projectVersionSelectRef = useRef<HTMLDivElement>(null);

  // 每次（重新）打开重置全部状态：换文件 / 换模式不残留旧冲突（WHTEST-1195 同源口径）。
  useEffect(() => {
    if (!open) return;
    form.resetFields();
    form.setFieldsValue({
      importMode: mode,
      autoSplit: true,
      docName: '',
      docVersion: 'V1',
      changeNote: '',
      targetDocId: presetDocId || documents[0]?.id || '',
      projectVersionId: host.versionId,
    });
    setFile(null);
    setPreview(null);
    setPreviewLoading(false);
    setPreviewError('');
    setModuleLevel(null);
    setSelection(new Set());
    setGeneralError('');
    if (fileInputRef.current) fileInputRef.current.value = '';
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, mode, presetDocId]);

  const activeVersions = useMemo(
    () => host.versions.filter((v) => v.status !== 'archived'),
    [host.versions],
  );

  const clearErrors = useCallback(() => {
    setGeneralError('');
    form.setFields(FORM_FIELD_NAMES.map((name) => ({ name, errors: [] })));
  }, [form]);

  const focusField = useCallback((field: FieldName) => {
    window.setTimeout(() => {
      if (field === 'docName') docNameRef.current?.focus({ preventScroll: true });
      else if (field === 'docVersion') docVersionRef.current?.focus({ preventScroll: true });
      else if (field === 'projectVersionId') projectVersionSelectRef.current?.scrollIntoView({ block: 'nearest' });
    }, 0);
  }, []);

  const showError = useCallback((msg: string, code = '') => {
    const text = String(msg || '').trim();
    clearErrors();
    if (!text) return;
    const field = IMPORT_ERROR_FIELDS.find((f) => f.codes.includes(String(code || '')));
    if (field) form.setFields([{ name: field.field, errors: [text] }]);
    else setGeneralError(text);
    // 焦点落到出错字段：弹窗保持打开、已填内容不丢，改完直接重试
    if (field) focusField(field.field);
    message.error(text);
  }, [clearErrors, focusField, form, message]);

  const runImportPreview = useCallback(async (
    picked: PickedFile,
    forMode: 'new' | 'version',
    targetId: string,
    level: number | null,
    currentDocName: string,
  ) => {
    setPreviewLoading(true);
    setPreviewError('');
    setPreview(null);
    try {
      const res = await api.detectPreview({
        filename: picked.filename,
        fileBase64: picked.base64,
        documentId: forMode === 'version' ? targetId || undefined : undefined,
        moduleLevel: level || undefined,
      });
      setPreview(res);
      if (forMode === 'new' && !currentDocName.trim() && res.suggestedName) form.setFieldsValue({ docName: res.suggestedName });
      if (forMode === 'version' && res.suggestedVersion) form.setFieldsValue({ docVersion: res.suggestedVersion });
      const mods = res.detectedModules || [];
      setSelection(new Set(mods.map((m) => m.moduleIndex)));
    } catch (err) {
      setPreview(null);
      setPreviewError(err instanceof Error ? err.message : String(err));
    } finally {
      setPreviewLoading(false);
    }
  }, [form]);

  const handleFilePicked = useCallback(async (picked: File | null | undefined) => {
    clearErrors();
    if (!picked) return;
    if (picked.size > 20 * 1024 * 1024) {
      message.error(copy.errFileTooLarge);
      return;
    }
    try {
      const base64 = await readFileAsBase64(picked);
      const next: PickedFile = { filename: picked.name, size: picked.size, base64 };
      setFile(next);
      setModuleLevel(null);
      void runImportPreview(
        next,
        importMode,
        importMode === 'version' ? (presetDocId || form.getFieldValue('targetDocId') || '') : '',
        null,
        String(form.getFieldValue('docName') || ''),
      );
    } catch (err) {
      message.error(err instanceof Error ? err.message : String(err));
    }
  }, [clearErrors, copy.errFileTooLarge, form, importMode, message, presetDocId, runImportPreview]);

  // 切到「更新现有文档」且已选文件：按目标文档重跑预览（legacy updateImportModeUi 同语义）。
  useEffect(() => {
    if (!open || !file || importMode !== 'version') return;
    void runImportPreview(file, 'version', presetDocId || form.getFieldValue('targetDocId') || '', moduleLevel, String(form.getFieldValue('docName') || ''));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [importMode]);

  const changeModuleLevel = (level: number | null) => {
    setModuleLevel(level);
    if (file) void runImportPreview(file, importMode, importMode === 'version' ? form.getFieldValue('targetDocId') || '' : '', level, String(form.getFieldValue('docName') || ''));
  };

  const buildSelectedModulesPayload = () => {
    if (!preview || !Array.isArray(preview.detectedModules)) return undefined;
    return preview.detectedModules
      .filter((m) => selection.has(m.moduleIndex))
      .map((m) => ({ moduleIndex: m.moduleIndex }));
  };

  const submit = async (values: ImportFormValues) => {
    if (!file || submitting) return;
    const pvId = values.projectVersionId || '';
    const version = String(values.docVersion || '').trim();
    const docName = String(values.docName || '');
    const targetDocId = values.targetDocId || '';
    const changeNote = String(values.changeNote || '');
    setGeneralError('');
    // 「关联项目版本」可选（J1dwnddMRtiqJzEu）：留空 = 未关联导入——无版本项目 / 暂不归属
    // 都能先导入，建版后批量归属（noVersionHint 同一口径）；「文档版本号」仍必填（表单规则）。
    const pvName = host.versionNames[pvId] || '';
    const selectedModules = values.autoSplit ? buildSelectedModulesPayload() : undefined;
    const level = moduleLevel || undefined;
    setSubmitting(true);
    try {
      if (importMode === 'new') {
        const res = await api.importDocument({
          filename: file.filename,
          fileBase64: file.base64,
          name: docName.trim(),
          versionLabel: version,
          projectVersionId: pvId,
          projectVersionName: pvName,
          autoSplitModules: values.autoSplit,
          autoSplitRequirements: false,
          moduleLevel: level,
          selectedModules,
        });
        const docId = res.document?.id || '';
        message.success(copy.importedOk(Number(res.createdModules || 0), Number(res.createdRequirements || 0)));
        onClose();
        onImported(docId, 'reqs');
      } else {
        const docId = targetDocId;
        const res = await api.uploadDocumentVersion({
          documentId: docId,
          filename: file.filename,
          fileBase64: file.base64,
          versionLabel: version,
          projectVersionId: pvId,
          projectVersionName: pvName,
          changeNote: changeNote.trim(),
          autoSplitNewModules: values.autoSplit,
          autoSplitRequirements: false,
          moduleLevel: level,
          selectedModules,
        });
        const changed = Array.isArray(res.changedRequirements) ? res.changedRequirements : [];
        if (changed.length) {
          const nameOfDoc = documents.find((d) => d.id === docId)?.name || '';
          const reason = copy.reqChangedReasonDocUpdated(nameOfDoc, res.versionLabel || version, changeNote.trim());
          void notifyTestCaseRequirementChange({
            changed: changed.map((row) => ({ id: row.id, code: row.code, title: row.title, reason })),
          });
        }
        message.success(copy.versionUpdatedOk(res.versionLabel || version));
        onClose();
        onImported(docId, 'docs');
      }
    } catch (err) {
      const e = err as Error & { code?: string };
      showError(e.message, e.code || '');
    } finally {
      setSubmitting(false);
    }
  };

  const handleFinishFailed: NonNullable<FormProps<ImportFormValues>['onFinishFailed']> = ({ errorFields }) => {
    const first = errorFields[0];
    if (!first) return;
    const text = first.errors[0] || '';
    if (text) message.error(text);
    const name = first.name?.[0];
    if (name === 'docName') focusField('docName');
    else if (name === 'docVersion') focusField('docVersion');
    else if (name === 'projectVersionId') focusField('projectVersionId');
  };

  const stats = (preview?.stats || {}) as Record<string, unknown>;
  const levels = preview?.headingLevels || [];
  const mods = preview?.detectedModules || [];
  const selModCount = mods.filter((m) => selection.has(m.moduleIndex)).length;
  const detectedTotal = Number(stats.modules || 0);

  return (
    <AppDialog
      open={open}
      title={copy.importDoc}
      size="lg"
      busy={submitting}
      onClose={onClose}
      closeOnBackdrop={false}
      footer={[
        <Button key="cancel" onClick={onClose} disabled={submitting}>{copy.cancel}</Button>,
        <Button key="submit" type="primary" disabled={!file || previewLoading} loading={submitting} onClick={() => form.submit()}>
          {submitting ? copy.importing : copy.startImport}
        </Button>,
      ]}
    >
      <p className="dlg-error-line" role="alert" hidden={!generalError}>{generalError}</p>
      <label
        className="dropzone"
        onDragOver={(e) => e.preventDefault()}
        onDrop={(e) => {
          e.preventDefault();
          void handleFilePicked(e.dataTransfer.files?.[0]);
        }}
      >
        <input
          ref={fileInputRef}
          type="file"
          accept=".docx,.pdf,.md,.markdown,.txt"
          hidden
          onChange={(e) => void handleFilePicked(e.target.files?.[0])}
        />
        <span className="dropzone-title">{copy.dropTitle}</span>
        <span className="dropzone-hint">{copy.dropHint}</span>
      </label>
      {file ? (
        <div className="file-ready-row">
          <span className="file-ready-name">{file.filename}</span>
          <Tag color="success">{formatSize(file.size)}</Tag>
        </div>
      ) : null}

      {file ? (
        <div className="detect-box" hidden={false}>
          {previewLoading ? (
            <div className="muted-sm">{copy.detecting}</div>
          ) : previewError ? (
            <div style={{ color: 'var(--danger)' }}>{previewError}</div>
          ) : preview ? (
            <>
              <div className="detect-head">
                <strong>{copy.detectSummary(stats)}</strong>
                {autoSplit && levels.length > 1 ? (
                  <div className="detect-levels">
                    <span className="muted-sm">{copy.importLevelLabel}</span>
                    <Segmented
                      value={moduleLevel ?? preview.activeModuleLevel ?? levels[0]?.level}
                      onChange={(v) => changeModuleLevel(typeof v === 'number' ? v : null)}
                      options={levels.map((lv) => ({ value: lv.level, label: `H${lv.level} (${lv.count})` }))}
                    />
                  </div>
                ) : null}
              </div>
              {preview.warnings?.length ? (
                <Tag color="warning" style={{ marginTop: 12 }}>{preview.warnings.join(', ')}</Tag>
              ) : null}
              {preview.diff ? (
                <div style={{ marginTop: 12 }}>
                  <Tag color={preview.diff.changeKind === 'new_feature' ? 'warning' : 'success'}>
                    {preview.diff.changeKind === 'new_feature'
                      ? copy.detectDiffNew(Number(preview.diff.changeRatio || 0))
                      : copy.detectDiffFix(Number(preview.diff.changeRatio || 0))}
                  </Tag>
                  <span className="muted-sm" style={{ marginLeft: 8 }}>
                    +{preview.diff.addedLines ?? 0} / -{preview.diff.removedLines ?? 0}
                  </span>
                </div>
              ) : null}
              {!autoSplit ? (
                <div className="muted-sm" style={{ marginTop: 12 }}>{copy.importSplitOffHint}</div>
              ) : mods.length > 0 ? (
                <div className="imp-picker">
                  <div className="imp-picker-bar">
                    <span className="imp-picker-summary">{copy.importSelectSummary(selModCount, mods.length)}</span>
                    <div className="imp-picker-actions">
                      <Button type="text" onClick={() => setSelection(new Set(mods.map((m) => m.moduleIndex)))}>{copy.importSelectAll}</Button>
                      <Button type="text" onClick={() => setSelection(new Set())}>{copy.importSelectNone}</Button>
                    </div>
                  </div>
                  {detectedTotal > mods.length ? (
                    <Tag color="warning" style={{ marginTop: 8 }}>{copy.importTruncatedHint(mods.length, detectedTotal)}</Tag>
                  ) : null}
                  <div className="imp-picker-list">
                    {mods.map((m) => (
                      <Checkbox
                        key={m.moduleIndex}
                        className="imp-mod-row"
                        checked={selection.has(m.moduleIndex)}
                        onChange={(e) => {
                          const { checked } = e.target;
                          setSelection((prev) => {
                            const next = new Set(prev);
                            if (checked) next.add(m.moduleIndex);
                            else next.delete(m.moduleIndex);
                            return next;
                          });
                        }}
                      >
                        <span className="imp-mod-name" title={m.name}>{m.name}</span>
                      </Checkbox>
                    ))}
                  </div>
                </div>
              ) : null}
            </>
          ) : null}
        </div>
      ) : null}

      <AppForm form={form} onFinish={(values) => void submit(values)} onFinishFailed={handleFinishFailed}>
        {file ? (
          <div className="import-config-section">
            <div className="import-field-grid">
              <AppFormItem name="importMode" className="field" label={copy.importMode}>
                <Segmented
                  options={[
                    { value: 'new', label: copy.modeNew },
                    { value: 'version', label: copy.modeUpdate },
                  ]}
                />
              </AppFormItem>
              <div className="field" ref={projectVersionSelectRef}>
                <AppFormItem name="projectVersionId" label={copy.projectVersion}>
                  <Select
                    options={host.versions.map((v) => ({ value: v.id, label: v.name }))}
                    allowClear
                    placeholder={copy.importProjectVersionRequired}
                    style={{ width: '100%' }}
                  />
                </AppFormItem>
                {activeVersions.length === 0 ? <p className="field-hint">{copy.noVersionHint}</p> : null}
              </div>
              {importMode === 'new' ? (
                <AppFormItem name="docName" className="field" label={copy.docName} required>
                  <Input ref={docNameRef} maxLength={120} placeholder={copy.placeholderDocName} autoComplete="off" />
                </AppFormItem>
              ) : (
                <AppFormItem name="targetDocId" className="field" label={copy.targetDoc} required>
                  <Select
                    options={documents.map((d) => ({ value: d.id, label: `${d.name} (${d.currentVersion ?? ''})` }))}
                    showSearch
                    optionFilterProp="label"
                    style={{ width: '100%' }}
                  />
                </AppFormItem>
              )}
              <AppFormItem
                name="docVersion"
                className="field"
                label={copy.docVersion}
                rules={[{ required: true, message: copy.importDocVersionRequired }]}
              >
                <Input ref={docVersionRef} className="mono" maxLength={32} autoComplete="off" />
              </AppFormItem>
              {importMode === 'version' ? (
                <AppFormItem name="changeNote" className="field col-span-2" label={copy.changeNote}>
                  <Input maxLength={200} />
                </AppFormItem>
              ) : null}
            </div>
            <AppFormItem name="autoSplit" className="field" valuePropName="checked" label={copy.postUploadOpts}>
              <Checkbox>{copy.optAutoSplit}</Checkbox>
            </AppFormItem>
          </div>
        ) : null}
      </AppForm>
    </AppDialog>
  );
}
