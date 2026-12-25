import React, { useState, useEffect, useCallback, useMemo } from 'react';
import {
  Empty, Form, Input, Select, Button, Space, Tag,
  Divider, Alert, Spin, Tooltip, App as AntdApp, TreeSelect, type TreeSelectProps,
} from 'antd';
import { AppDialog, AppForm, AppFormItem, AppIcon } from '../../../components';
import { PlusOutlined, DeleteOutlined } from '@ant-design/icons';
import { GripVertical } from 'lucide-react';
import { read, write, resolveError, notifyCaseChange } from '../../../api';
import type {
  TestCase, CaseStep, ReqSnapshot, Language, RequirementDocCatalog,
} from '../../../types';
import type { Copy } from '../../../i18n';
import { AiImproveFooter, AiImprovePanel, AiImproveTitle, AiImproveTrigger } from './AiImprove';
import { useAiImprove } from '../hooks/useAiImprove';
import { toCaseSteps } from '../utils/steps';
import { countAppliedChanges } from '../utils/improve';
import {
  buildModuleTreeSelectData,
  collectModulePoints,
  keepSingleDirectory,
  matchModuleTreeNode,
  moduleSelection,
  moduleSelectionOf,
  moduleSelectionPayload,
  moduleTreeHasMatch,
  sameModuleSelection,
} from '../utils/moduleTree';

interface SavedOptions {
  close?: boolean;
  resetToReview?: boolean;
}

interface Props {
  open: boolean;
  caseItem: TestCase | null;
  /** Existing module names of the current scope: the module field's dropdown candidates. */
  modules: string[];
  /** Requirement documents + functional modules with their requirement points (Requirements
   * Management, optional). */
  moduleDocs?: RequirementDocCatalog[];
  lang: Language;
  t: Copy;
  canWrite: boolean;
  onClose: () => void;
  onSaved: (item?: TestCase, options?: SavedOptions) => void;
}

interface SaveResult {
  item: TestCase | null;
  resetToReview: boolean;
}

function parseTags(value: unknown): string[] {
  if (Array.isArray(value)) {
    return value.map((item) => String(item).trim()).filter(Boolean);
  }
  return String(value ?? '')
    .split(/[,，]/)
    .map((item) => item.trim())
    .filter(Boolean);
}

/** Send linked snapshots (coordinates included) so saving never drops document/module grouping. */
function requirementPayload(refs: ReqSnapshot[]): ReqSnapshot[] {
  return refs.map((ref) => {
    const out: ReqSnapshot = {
      id: ref.id,
      code: ref.code || '',
      title: ref.title || '',
    };
    for (const key of ['documentId', 'documentName', 'moduleId', 'moduleName'] as const) {
      const value = ref[key];
      if (typeof value === 'string' && value) out[key] = value;
    }
    return out;
  });
}

/** The exact semantic payload the dialog would persist; used for dirty-only AI pre-save. The
 * module field compares as its tree-select selection (see `moduleSelectionOf`), order aside —
 * the component reports the rows in tree order, which a search can rearrange. */
function editorPayload(
  values: Record<string, unknown>,
  steps: CaseStep[],
  moduleSelectionValue: readonly string[],
) {
  return {
    title: String(values.title || '').trim(),
    module: [...moduleSelectionValue].sort(),
    priority: values.priority || 'P1',
    preconditions: String(values.preconditions || '').trim(),
    steps: steps
      .map((step) => ({ action: step.action.trim(), expected: step.expected.trim() }))
      .filter((step) => step.action || step.expected),
    tags: parseTags(values.tags),
    remark: String(values.remark || '').trim(),
  };
}

/** Popup content for a typed search that matches no row: antd's empty illustration, the one the
 * dropdown also shows when there is nothing to pick. A tree whose rows are all filtered out
 * would render as a blank panel instead. */
const renderNoMatch = () => <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} />;

export function CaseEditor({
  open, caseItem, modules, moduleDocs = [], lang, t, canWrite, onClose, onSaved,
}: Props) {
  const { message } = AntdApp.useApp();
  const [form] = Form.useForm();
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState('');
  const [steps, setSteps] = useState<CaseStep[]>([{ action: '', expected: '' }]);
  const [dragIndex, setDragIndex] = useState<number | null>(null);
  const [fullCase, setFullCase] = useState<TestCase | null>(null);
  const [caseLoading, setCaseLoading] = useState(false);
  const [aiOpen, setAiOpen] = useState(false);
  const [moduleSearch, setModuleSearch] = useState('');
  /** Module-field selection as loaded from the stored case: a save that leaves it untouched
   * sends the stored module and links back unchanged. */
  const [loadedModule, setLoadedModule] = useState<string[]>([]);
  const isNew = !caseItem;
  const caseReady = isNew || Boolean(fullCase);

  const fillCase = useCallback((item: TestCase) => {
    const selection = moduleSelectionOf(item);
    setLoadedModule(selection);
    form.setFieldsValue({
      title: item.title || '',
      module: selection,
      priority: item.priority || 'P1',
      preconditions: item.preconditions || '',
      tags: (item.tags || []).join(', '),
      remark: item.remark || '',
    });
    const nextSteps = toCaseSteps(item.steps);
    setSteps(nextSteps.length ? nextSteps : [{ action: '', expected: '' }]);
  }, [form]);

  // The module field is a multi-select tree mirroring the sidebar hierarchy: requirement
  // documents → functional modules → requirement points (the only selectable rows there: a
  // selected point is linked to the case), then 未关联需求 with the module directories
  // (last-level rows only). Typing only narrows these rows: directories are created in the
  // sidebar tree, never from here, so a name that matches no row has nothing to pick.
  // Its label is 「关联需求」 (`fieldRequirements`), not 「模块」: linking requirements is what
  // the field is for, while the review dialog's detail keeps 「模块」 for the stored module.
  const { moduleTreeData, modulePoints } = useMemo(() => {
    const treeData = buildModuleTreeSelectData(
      modules, lang, moduleDocs, t.unlinkedRequirements,
      { linked: fullCase?.requirements, noDocument: t.noDocument, noModule: t.noModule },
    );
    return { moduleTreeData: treeData, modulePoints: collectModulePoints(treeData) };
  }, [modules, moduleDocs, lang, t, fullCase]);

  useEffect(() => {
    setAiOpen(false);
    if (!open) return;
    setError('');
    if (caseItem) {
      // The list view sends a brief row; show it immediately, then replace it with cases/get before
      // saving or asking AI to read the stored case.
      fillCase(caseItem);
      setFullCase(null);
      setCaseLoading(true);
      let cancelled = false;
      void (async () => {
        try {
          const res = await read('cases/get', { id: caseItem.id }) as { item?: TestCase };
          const item = res?.item;
          if (cancelled) return;
          if (!item?.id) throw new Error(t.errorCodes.not_found);
          setFullCase(item);
          fillCase(item);
        } catch (e) {
          if (!cancelled) setError(resolveError(e, t.errorCodes, lang));
        } finally {
          if (!cancelled) setCaseLoading(false);
        }
      })();
      return () => { cancelled = true; };
    }
    form.setFieldsValue({ title: '', module: [], priority: 'P1', preconditions: '', tags: '', remark: '' });
    setLoadedModule([]);
    setSteps([{ action: '', expected: '' }]);
    setFullCase(null);
    setCaseLoading(false);
  }, [open, caseItem, form, fillCase, lang, t]);

  /** Persist exactly what the dialog shows. Returns null for validation/write failure. */
  const saveForm = useCallback(async (): Promise<SaveResult | null> => {
    try {
      const values = await form.validateFields();
      const validSteps = steps
        .map((step) => ({ action: step.action.trim(), expected: step.expected.trim() }))
        .filter((step) => step.action || step.expected);
      if (!validSteps.length || validSteps.some((step) => !step.action)) {
        setError(t.errStepActionRequired);
        return null;
      }
      if (!isNew && !fullCase?.id) {
        setError(t.errorCodes.not_found);
        return null;
      }
      setSaving(true);
      setError('');
      // An untouched module selection goes back exactly as stored: re-deriving it would rewrite
      // stale snapshot coordinates or fill an empty module, turning a no-op save into an edit.
      const selection = moduleSelection(values.module);
      const untouched = !isNew && sameModuleSelection(selection, loadedModule);
      const stored = moduleSelectionPayload(selection, modulePoints);
      const payload = {
        title: String(values.title || '').trim(),
        module: untouched ? String(fullCase?.module ?? '') : stored.module,
        priority: values.priority || 'P1',
        preconditions: String(values.preconditions || '').trim(),
        steps: validSteps,
        tags: parseTags(values.tags),
        requirements: requirementPayload(
          untouched ? fullCase?.requirements || [] : stored.requirements,
        ),
        remark: String(values.remark || '').trim(),
      };
      const statusBefore = fullCase ? String(fullCase.status || '') : '';
      const res = isNew
        ? await write('cases/create', payload) as { item?: TestCase }
        : await write('cases/update', { id: fullCase?.id, ...payload }) as { item?: TestCase };
      const item = res?.item || null;
      if (item?.id) {
        setFullCase(item);
        fillCase(item);
      }
      if (!isNew) await notifyCaseChange(res);
      const resetToReview = !isNew && statusBefore === 'approved' && item?.status === 'pending';
      return { item, resetToReview };
    } catch (e) {
      if (!(e && typeof e === 'object' && 'errorFields' in e)) {
        setError(resolveError(e, t.errorCodes, lang));
      }
      return null;
    } finally {
      setSaving(false);
    }
  }, [form, steps, loadedModule, modulePoints, isNew, fullCase, fillCase, lang, t]);

  const handleSave = useCallback(async () => {
    const result = await saveForm();
    if (!result) return;
    message.info(result.resetToReview ? t.savedResetToReview : t.savedOk);
    onSaved(result.item || undefined, { close: true, resetToReview: result.resetToReview });
    onClose();
  }, [saveForm, message, t, onSaved, onClose]);

  /** AI reads and applies the stored case, so unsaved dialog edits are committed first. */
  const saveDirty = useCallback(async (): Promise<'unchanged' | 'saved' | 'failed'> => {
    if (!isNew && fullCase?.id) {
      const current = form.getFieldsValue(true) as Record<string, unknown>;
      const before = editorPayload(
        {
          title: fullCase.title,
          priority: fullCase.priority,
          preconditions: fullCase.preconditions,
          tags: fullCase.tags || [],
          remark: fullCase.remark,
        },
        toCaseSteps(fullCase.steps),
        moduleSelectionOf(fullCase),
      );
      const next = editorPayload(current, steps, moduleSelection(current.module));
      if (JSON.stringify(before) === JSON.stringify(next)) return 'unchanged';
    }
    const result = await saveForm();
    if (!result) return 'failed';
    message.info(result.resetToReview ? t.savedResetToReview : t.savedOk);
    onSaved(result.item || undefined, { close: false, resetToReview: result.resetToReview });
    return 'saved';
  }, [form, steps, isNew, fullCase, saveForm, message, t, onSaved]);

  const handleApplied = useCallback((item: TestCase, statusBefore: string) => {
    setFullCase(item);
    fillCase(item);
    const resetToReview = statusBefore === 'approved' && item.status === 'pending';
    message[resetToReview ? 'info' : 'success'](
      resetToReview ? t.improveAppliedReset(String(countAppliedChanges(item, fullCase))) : t.improveAppliedOk(String(countAppliedChanges(item, fullCase))),
    );
    onSaved(item, { close: false, resetToReview });
  }, [fillCase, message, t, onSaved, fullCase]);

  const ai = useAiImprove({
    active: open && Boolean(fullCase),
    open: aiOpen,
    caseItem: fullCase,
    lang,
    t,
    onApplied: handleApplied,
    onExit: () => setAiOpen(false),
    onReady: (count) => message.info(t.aiImproveReady(String(count))),
  });
  const resetAi = ai.reset;

  /** Enter the in-place comparison view; unsaved edits are saved (and stale advice dropped) first. */
  const openAiImprove = useCallback(async () => {
    if (!fullCase || !canWrite || !caseReady || saving) return;
    const outcome = await saveDirty();
    if (outcome === 'failed') return;
    if (outcome === 'saved') resetAi();
    setAiOpen(true);
  }, [fullCase, canWrite, caseReady, saving, saveDirty, resetAi]);

  const updateStep = (idx: number, field: 'action' | 'expected', value: string) => {
    setSteps((prev) => {
      const next = [...prev];
      next[idx] = { ...next[idx], [field]: value };
      return next;
    });
  };

  const moveStep = useCallback((from: number, to: number) => {
    setSteps((prev) => {
      if (from === to || from < 0 || to < 0 || from >= prev.length || to >= prev.length) return prev;
      const next = [...prev];
      const [moved] = next.splice(from, 1);
      next.splice(to, 0, moved);
      return next;
    });
  }, []);

  const handleGripKeyDown = (event: React.KeyboardEvent, idx: number) => {
    if (!event.altKey) return;
    if (event.key === 'ArrowUp' && idx > 0) {
      event.preventDefault();
      moveStep(idx, idx - 1);
    } else if (event.key === 'ArrowDown' && idx < steps.length - 1) {
      event.preventDefault();
      moveStep(idx, idx + 1);
    }
  };

  const addStep = () => setSteps((prev) => [...prev, { action: '', expected: '' }]);
  const removeStep = (idx: number) => setSteps((prev) => prev.filter((_, i) => i !== idx));

  /** Selected rows show as tags. A linked requirement the Requirements plugin flagged keeps the
   * red (deleted) / orange (changed) mark the linked-requirement chips used to carry. */
  const renderModuleTag = useCallback<NonNullable<TreeSelectProps['tagRender']>>(({
    label, value, closable, onClose,
  }) => {
    const state = modulePoints.get(String(value))?.change?.state;
    return (
      <Tag
        className={`tc-module-tag${state === 'deleted' ? ' tc-req-tag--deleted' : ''}`}
        color={state === 'deleted' ? 'red' : state === 'changed' ? 'orange' : undefined}
        closable={closable}
        onClose={onClose}
        onMouseDown={(event) => event.preventDefault()}
        title={typeof label === 'string' ? label : undefined}
      >
        <span className="tc-module-tag-text">{label}</span>
      </Tag>
    );
  }, [modulePoints]);

  return (
    <AppDialog
      title={aiOpen ? <AiImproveTitle ai={ai} t={t} /> : (isNew ? t.newCase : t.editCase)}
      open={open}
      onClose={onClose}
      size="lg"
      busy={saving || ai.applying}
      closeOnBackdrop={false}
      footer={aiOpen ? (
        <AiImproveFooter
          ai={ai}
          t={t}
          backLabel={t.aiBackToEdit}
          onBack={() => setAiOpen(false)}
        />
      ) : (
        <>
          <Button onClick={onClose}>{t.cancel}</Button>
          {!isNew && (
            <AiImproveTrigger
              t={t}
              running={ai.running}
              readyCount={ai.phase === 'ready' ? ai.suggestions.length : 0}
              loading={caseLoading}
              disabled={!caseReady || !canWrite || saving}
              onClick={() => void openAiImprove()}
            />
          )}
          <Button type="primary" onClick={handleSave} loading={saving} disabled={!open || !caseReady || !canWrite}>
            {t.save}
          </Button>
        </>
      )}
    >
      {aiOpen ? (
        <AiImprovePanel ai={ai} caseItem={fullCase} t={t} />
      ) : (
        <>
      {error && <Alert type="error" message={error} showIcon style={{ marginBottom: 16 }} />}
      {caseLoading && (
        <Alert
          type="info" showIcon style={{ marginBottom: 16 }}
          message={<Space size={8}><Spin />{t.loading}</Space>}
        />
      )}
      {caseItem && caseItem.status === 'approved' && (
        <Alert type="info" message={t.editResetsToReview} showIcon style={{ marginBottom: 16 }} />
      )}
      <AppForm form={form}>
        <AppFormItem name="title" label={t.fieldTitle}
          rules={[{ required: true, message: t.errTitleRequired }]}>
          <Input />
        </AppFormItem>
        <div className="tc-form-grid">
          <AppFormItem
            name="module" label={t.fieldRequirements} className="tc-form-grid-module" normalize={keepSingleDirectory}
          >
            <TreeSelect
              multiple
              treeData={moduleTreeData}
              treeNodeLabelProp="path"
              tagRender={renderModuleTag}
              placeholder={t.modulePlaceholder}
              allowClear
              showSearch={{
                searchValue: moduleSearch,
                onSearch: (value: string) => setModuleSearch(value || ''),
                filterTreeNode: matchModuleTreeNode,
                // The typed text stays while the dropdown is open so several matches can be
                // picked in a row; a controlled search is not cleared by the component itself.
                autoClearSearchValue: false,
              }}
              popupMatchSelectWidth={false}
              treeExpandAction="click"
              // A search that matches nothing swaps in the empty state the dropdown also has when
              // there is nothing to pick. The tree stays as it is: emptying it would strip the
              // rows already picked of their labels.
              popupRender={
                moduleTreeHasMatch(moduleTreeData, moduleSearch) ? undefined : renderNoMatch
              }
              onOpenChange={(nextOpen: boolean) => {
                if (!nextOpen) setModuleSearch('');
              }}
            />
          </AppFormItem>
          <AppFormItem name="priority" label={t.fieldPriority} className="tc-form-grid-priority">
            <Select options={[
              { value: 'P0', label: 'P0' },
              { value: 'P1', label: 'P1' },
              { value: 'P2', label: 'P2' },
            ]} />
          </AppFormItem>
        </div>
        <AppFormItem name="preconditions" label={t.fieldPreconditions}>
          <Input.TextArea autoSize={{ minRows: 2, maxRows: 6 }} />
        </AppFormItem>

        <Divider titlePlacement="start" plain>{t.fieldSteps}</Divider>
        <div className="tc-steps-editor">
          {steps.map((step, idx) => (
            <div
              key={idx}
              className="tc-step-row"
              onDragOver={(event) => {
                if (dragIndex !== null) event.preventDefault();
              }}
              onDrop={() => {
                if (dragIndex !== null) {
                  moveStep(dragIndex, idx);
                  setDragIndex(null);
                }
              }}
            >
              <Button
                type="text"
                className="tc-step-handle"
                icon={<AppIcon icon={GripVertical} size={14} />}
                aria-label={t.stepDrag}
                title={t.stepDrag}
                draggable
                onDragStart={(event) => {
                  setDragIndex(idx);
                  event.dataTransfer.effectAllowed = 'move';
                  event.dataTransfer.setData('text/plain', String(idx));
                }}
                onDragEnd={() => setDragIndex(null)}
                onKeyDown={(event) => handleGripKeyDown(event, idx)}
              />
              <span className="tc-step-num">{idx + 1}.</span>
              <Input placeholder={t.stepActionPlaceholder}
                value={step.action} onChange={(e) => updateStep(idx, 'action', e.target.value)}
                style={{ flex: 1 }} />
              <Input placeholder={t.stepExpectedPlaceholder}
                value={step.expected} onChange={(e) => updateStep(idx, 'expected', e.target.value)}
                style={{ flex: 1 }} />
              <Button type="text" danger icon={<DeleteOutlined />}
                onClick={() => removeStep(idx)} disabled={steps.length <= 1}
                aria-label={t.stepRemove} />
            </div>
          ))}
          <div className="tc-steps-add">
            <Tooltip title={t.addStep}>
              <Button
                type="dashed"
                shape="circle"
                icon={<PlusOutlined />}
                onClick={addStep}
                aria-label={t.addStep}
              />
            </Tooltip>
          </div>
        </div>

        <AppFormItem name="tags" label={t.fieldTags} style={{ marginTop: 12 }}>
          <Input placeholder={t.tagsPlaceholder} maxLength={400} />
        </AppFormItem>
        <AppFormItem name="remark" label={t.fieldRemark}>
          <Input.TextArea autoSize={{ minRows: 2, maxRows: 4 }} />
        </AppFormItem>
      </AppForm>
        </>
      )}
    </AppDialog>
  );
}
