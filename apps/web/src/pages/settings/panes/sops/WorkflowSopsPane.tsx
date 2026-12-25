import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  Slot,
  ToastHost,
  useComposition,
  useTheme,
  useToasts,
  type Language,
} from "../../../../host";
import { AppDialog } from "../../../../host/AppDialog";
import {
  WORKFLOW_SOPS_CHANGED_EVENT,
  createSop,
  deleteSop,
  describeSopError,
  duplicateSop,
  fetchSops,
  setDefaultSop,
  updateSop,
  type SopToolAccess,
  type WorkflowSopRecord,
  type WorkflowSopStep,
} from "./WorkflowSops.api";
import { isSopReadOnly, sopActionCaps } from "./WorkflowSops.caps";
import { PaneErrorState } from "../shared/PaneStates";
import { AppSearch } from "../../../../components";
import { AppIcon } from "../../../../components/icon";
import { WorkflowSopsCanvas } from "./WorkflowSopsCanvas";
import "./WorkflowSopsPane.css";
import { Button, Card, Form, Input, Radio, Tag, type InputRef } from "antd";
import { DiagramFlowHorizontal, Plus } from "lucide-react";

interface SopDraft {
  id: string;
  name: string;
  nameEn: string;
  description: string;
  descriptionEn: string;
  instructions: string;
  /** 后端已不再使用执行模型；仅原样保留已存值，不再提供编辑入口。 */
  defaultModelId: string;
  builtin: boolean;
  isDefault: boolean;
  steps: WorkflowSopStep[];
}

interface PendingConfirm {
  kind: "delete" | "discard";
  targetSopId?: string | "new";
}

interface EditingStepState {
  mode: "create" | "edit";
  index: number;
  step: WorkflowSopStep;
  error: string | null;
}

const MAX_STEPS = 12;

const COPY: Record<
  Language,
  {
    title: string;
    newSop: string;
    newSopTitle: string;
    searchPlaceholder: string;
    noSopsMatch: string;
    builtinBadge: string;
    defaultBadge: string;
    unsavedBadge: string;
    builtinNotice: string;
    stepCount: (n: number) => string;
    setDefault: string;
    duplicate: string;
    save: string;
    createSave: string;
    saving: string;
    remove: string;
    basicSection: string;
    sopName: string;
    sopNamePlaceholder: string;
    sopDesc: string;
    sopDescPlaceholder: string;
    instructionsLabel: string;
    instructionsPlaceholder: string;
    addStep: string;
    movePrev: string;
    moveNext: string;
    stepView: string;
    stepEdit: string;
    stepDelete: string;
    stepRemoveBlocked: string;
    stepModalCreateTitle: string;
    stepModalEditTitle: string;
    stepModalViewTitle: string;
    stepSubject: string;
    stepSubjectPlaceholder: string;
    stepDesc: string;
    stepDescPlaceholder: string;
    /** toolAccess 在参考模式下只是「建议工具」，不再是硬性权限 */
    toolAccessLegend: string;
    toolAccessLabels: Record<SopToolAccess, string>;
    /** verifyCriteria 在参考模式下是「自检要点」，可选 */
    selfCheckLabel: string;
    selfCheckPlaceholder: string;
    selfCheckBadge: string;
    stepApply: string;
    stepAddConfirm: string;
    validationSopName: string;
    validationStepSubject: string;
    validationStepDesc: string;
    validationStepSubjectDup: string;
    deleteConfirmTitle: string;
    deleteConfirmDesc: (name: string) => string;
    discardConfirmTitle: string;
    discardConfirmDesc: string;
    confirmDelete: string;
    confirmDiscard: string;
    cancel: string;
    close: string;
    loadFailed: string;
    savedNotice: (name: string) => string;
    createdNotice: (name: string) => string;
    duplicatedNotice: (name: string) => string;
    defaultNotice: (name: string) => string;
    deletedNotice: (name: string) => string;
    starterName: string;
    starterDesc: string;
    starterSteps: WorkflowSopStep[];
    newStepDefaultTitle: (index: number) => string;
  }
> = {
  zh: {
    title: "流程 SOP",
    newSop: "新建流程",
    newSopTitle: "新建流程 SOP",
    searchPlaceholder: "搜索流程名称或说明…",
    noSopsMatch: "未找到匹配的流程 SOP",
    builtinBadge: "内置",
    defaultBadge: "默认",
    unsavedBadge: "未保存",
    builtinNotice: "系统内置模板只读，可点击「复制」创建自定义流程并调整步骤。",
    stepCount: (n) => `${n} 步`,
    setDefault: "设为默认",
    duplicate: "复制",
    save: "保存",
    createSave: "创建并保存",
    saving: "保存中…",
    remove: "删除",
    basicSection: "基本信息",
    sopName: "流程名称",
    sopNamePlaceholder: "例如：接口变更评审流程",
    sopDesc: "适用场景说明",
    sopDescPlaceholder: "简述该流程适合处理的任务类型",
    instructionsLabel: "全局补充规范",
    instructionsPlaceholder:
      "可选：对所有步骤生效的统一口径、输出格式或约束要求",
    addStep: "添加步骤",
    movePrev: "前移步骤",
    moveNext: "后移步骤",
    stepView: "查看",
    stepEdit: "编辑",
    stepDelete: "移除",
    stepRemoveBlocked: "流程至少保留 1 个步骤",
    stepModalCreateTitle: "添加步骤",
    stepModalEditTitle: "编辑步骤",
    stepModalViewTitle: "步骤详情",
    stepSubject: "步骤标题",
    stepSubjectPlaceholder: "例如：需求边界核查",
    stepDesc: "步骤目标与说明",
    stepDescPlaceholder:
      "说明这一步要达成的目标，以及可供后续步骤参考的关键结论或做法",
    toolAccessLegend: "建议工具",
    toolAccessLabels: {
      none: "仅文本",
      readonly: "只读工具",
      full: "全部工具",
    },
    selfCheckLabel: "自检要点",
    selfCheckPlaceholder: "这一步完成后自查什么",
    selfCheckBadge: "含自检",
    stepApply: "应用修改",
    stepAddConfirm: "确认添加",
    validationSopName: "请填写流程名称",
    validationStepSubject: "请填写步骤标题",
    validationStepDesc: "请填写步骤目标与说明",
    validationStepSubjectDup: "步骤名称与其他步骤重复，请换个名称",
    deleteConfirmTitle: "删除流程 SOP",
    deleteConfirmDesc: (name) => `确定删除「${name}」吗？删除后无法恢复。`,
    discardConfirmTitle: "放弃未保存的修改？",
    discardConfirmDesc: "当前流程有尚未保存的更改，切换将丢失这些更改。",
    confirmDelete: "确认删除",
    confirmDiscard: "放弃更改",
    cancel: "取消",
    close: "关闭",
    loadFailed: "加载流程 SOP 失败",
    savedNotice: (name) => `已保存流程「${name}」`,
    createdNotice: (name) => `已创建流程「${name}」`,
    duplicatedNotice: (name) => `已复制生成「${name}」`,
    defaultNotice: (name) => `已将「${name}」设为默认流程`,
    deletedNotice: (name) => `已删除流程「${name}」`,
    starterName: "自定义处理流程",
    starterDesc: "为任务提供参考步骤与自检要点，AI 按需参考",
    starterSteps: [
      {
        id: "step-1",
        subject: "事实核查与方案拆解",
        subjectEn: "Fact Check & Plan",
        description:
          "结合可用只读工具查证事实，梳理任务目标、关键边界与执行清单供后续步骤参考。",
        descriptionEn:
          "Verify facts with read-only tools and outline goals, key boundaries, and a checklist for later steps.",
        toolAccess: "readonly",
        modelId: null,
        verifyEnabled: false,
        verifyCriteria: "",
        maxAttempts: 2,
      },
      {
        id: "step-2",
        subject: "执行与结果交付",
        subjectEn: "Execute & Deliver",
        description:
          "按参考方案完成执行或产出，整理为结论先行、可直接采纳的最终结果。",
        descriptionEn:
          "Execute or produce per the reference plan and deliver a conclusion-first, adoptable final result.",
        toolAccess: "full",
        modelId: null,
        verifyEnabled: true,
        verifyCriteria:
          "结论有真实依据支撑，无明显缺漏或自相矛盾，结构清晰可直接采纳。",
        maxAttempts: 2,
      },
    ],
    newStepDefaultTitle: (index) => `步骤 ${index}`,
  },
  en: {
    title: "Workflows",
    newSop: "New SOP",
    newSopTitle: "New workflow SOP",
    searchPlaceholder: "Filter SOPs by name or description…",
    noSopsMatch: "No matching workflow SOPs",
    builtinBadge: "Built-in",
    defaultBadge: "Default",
    unsavedBadge: "Unsaved",
    builtinNotice:
      "Built-in template is read-only. Duplicate it to customize steps.",
    stepCount: (n) => `${n} ${n === 1 ? "step" : "steps"}`,
    setDefault: "Set default",
    duplicate: "Duplicate",
    save: "Save",
    createSave: "Create & save",
    saving: "Saving…",
    remove: "Delete",
    basicSection: "Overview",
    sopName: "SOP name",
    sopNamePlaceholder: "e.g. API Change Review SOP",
    sopDesc: "Use case",
    sopDescPlaceholder: "Describe when to apply this workflow",
    instructionsLabel: "Global instructions",
    instructionsPlaceholder:
      "Optional rules or output conventions applied across all steps",
    addStep: "Add step",
    movePrev: "Move step earlier",
    moveNext: "Move step later",
    stepView: "View",
    stepEdit: "Edit",
    stepDelete: "Remove",
    stepRemoveBlocked: "At least 1 step is required",
    stepModalCreateTitle: "Add step",
    stepModalEditTitle: "Edit step",
    stepModalViewTitle: "Step details",
    stepSubject: "Step title",
    stepSubjectPlaceholder: "e.g. Verify scope and facts",
    stepDesc: "Goal & notes",
    stepDescPlaceholder:
      "Describe what this step should accomplish and what later steps can draw on",
    toolAccessLegend: "Suggested tools",
    toolAccessLabels: {
      none: "Text only",
      readonly: "Read-only tools",
      full: "All tools",
    },
    selfCheckLabel: "Self-check",
    selfCheckPlaceholder: "What to self-check once this step is done",
    selfCheckBadge: "Self-check",
    stepApply: "Apply",
    stepAddConfirm: "Add step",
    validationSopName: "Enter a workflow SOP name",
    validationStepSubject: "Enter a step title",
    validationStepDesc: "Enter the step goal and notes",
    validationStepSubjectDup: "This step title duplicates another step; pick another name",
    deleteConfirmTitle: "Delete workflow SOP",
    deleteConfirmDesc: (name) =>
      `Delete "${name}"? This action cannot be undone.`,
    discardConfirmTitle: "Discard unsaved changes?",
    discardConfirmDesc: "Switching now will discard your unsaved edits.",
    confirmDelete: "Delete",
    confirmDiscard: "Discard",
    cancel: "Cancel",
    close: "Close",
    loadFailed: "Failed to load workflow SOPs",
    savedNotice: (name) => `Saved SOP "${name}"`,
    createdNotice: (name) => `Created SOP "${name}"`,
    duplicatedNotice: (name) => `Duplicated "${name}"`,
    defaultNotice: (name) => `Set "${name}" as default SOP`,
    deletedNotice: (name) => `Deleted SOP "${name}"`,
    starterName: "Custom Workflow SOP",
    starterDesc: "Reference steps and self-checks the AI follows when relevant",
    starterSteps: [
      {
        id: "step-1",
        subject: "Fact Check & Plan",
        subjectEn: "Fact Check & Plan",
        description:
          "Verify key facts using read-only tools and outline goals, boundaries, and a plan for later steps.",
        descriptionEn:
          "Verify key facts using read-only tools and outline goals, boundaries, and a plan for later steps.",
        toolAccess: "readonly",
        modelId: null,
        verifyEnabled: false,
        verifyCriteria: "",
        maxAttempts: 2,
      },
      {
        id: "step-2",
        subject: "Execute & Deliver",
        subjectEn: "Execute & Deliver",
        description:
          "Follow the reference plan to execute work and deliver a concise, actionable final answer.",
        descriptionEn:
          "Follow the reference plan to execute work and deliver a concise, actionable final answer.",
        toolAccess: "full",
        modelId: null,
        verifyEnabled: true,
        verifyCriteria:
          "Grounded in observed facts, complete, and clearly structured.",
        maxAttempts: 2,
      },
    ],
    newStepDefaultTitle: (index) => `Step ${index}`,
  },
};

function sopDisplayName(sop: WorkflowSopRecord, language: Language): string {
  return language === "en" ? sop.nameEn || sop.name : sop.name;
}

function sopDisplayDesc(sop: WorkflowSopRecord, language: Language): string {
  return language === "en"
    ? sop.descriptionEn || sop.description
    : sop.description;
}

function stepDisplaySubject(
  step: WorkflowSopStep,
  language: Language,
  builtin: boolean,
): string {
  if (builtin && language === "en" && step.subjectEn) {
    return step.subjectEn;
  }
  return step.subject;
}

/** 步骤说明的显示口径与 subject 一致：内置模板在英文画布用 descriptionEn（WHTEST-2580）。 */
export function stepDisplayDescription(
  step: WorkflowSopStep,
  language: Language,
  builtin: boolean,
): string {
  if (builtin && language === "en" && step.descriptionEn) {
    return step.descriptionEn;
  }
  return step.description;
}

function hasSelfCheck(step: WorkflowSopStep): boolean {
  return Boolean(step.verifyCriteria.trim());
}

function recordToDraft(rec: WorkflowSopRecord): SopDraft {
  return {
    id: rec.id,
    name: rec.name,
    nameEn: rec.nameEn,
    description: rec.description,
    descriptionEn: rec.descriptionEn,
    instructions: rec.instructions,
    defaultModelId: rec.defaultModelId || "",
    builtin: rec.builtin,
    isDefault: rec.isDefault,
    steps: rec.steps.map((s) => ({ ...s })),
  };
}

function serializeDraft(draft: SopDraft | null): string {
  if (!draft) return "";
  return JSON.stringify({
    name: draft.name,
    description: draft.description,
    instructions: draft.instructions,
    defaultModelId: draft.defaultModelId,
    steps: draft.steps,
  });
}

function nextStepId(steps: WorkflowSopStep[]): string {
  const existing = new Set(steps.map((s) => s.id.toLowerCase()));
  let idx = steps.length + 1;
  while (existing.has(`step-${idx}`)) {
    idx += 1;
  }
  return `step-${idx}`;
}

export function WorkflowSopsPane() {
  const { language } = useTheme();
  const { can } = useComposition();
  const { toasts, push: pushToast, dismiss: dismissToast } = useToasts();
  const copy = COPY[language];
  /** 操作级能力位（docs/PERMISSION-ACTIONS.md §2）：新建 / 复制 = sop.create、编辑 / 设为默认 = sop.edit、删除 = sop.delete。 */
  const caps = sopActionCaps(can);

  const [sops, setSops] = useState<WorkflowSopRecord[]>([]);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [filter, setFilter] = useState("");

  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [isCreating, setIsCreating] = useState(false);
  const [draft, setDraft] = useState<SopDraft | null>(null);
  const [baselineSig, setBaselineSig] = useState("");
  const [formError, setFormError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [confirm, setConfirm] = useState<PendingConfirm | null>(null);
  const [editingStep, setEditingStep] = useState<EditingStepState | null>(null);
  const [instructionsOpen, setInstructionsOpen] = useState(false);

  const nameInputRef = useRef<InputRef | null>(null);
  const stepSubjectRef = useRef<InputRef | null>(null);

  const activeSop = useMemo(
    () =>
      !isCreating && selectedId
        ? (sops.find((s) => s.id === selectedId) ?? null)
        : null,
    [isCreating, selectedId, sops],
  );

  const isDirty = useMemo(() => {
    if (!draft) return false;
    if (isCreating) return true;
    if (draft.builtin) return false;
    return serializeDraft(draft) !== baselineSig;
  }, [baselineSig, draft, isCreating]);

  const applySelection = useCallback(
    (target: string | "new", sourceList?: WorkflowSopRecord[]) => {
      const list = sourceList ?? sops;
      setFormError(null);
      setConfirm(null);
      setInstructionsOpen(false);
      if (target === "new") {
        const fresh: SopDraft = {
          id: "",
          name: copy.starterName,
          nameEn: "",
          description: copy.starterDesc,
          descriptionEn: "",
          instructions: "",
          defaultModelId: "",
          builtin: false,
          isDefault: false,
          steps: copy.starterSteps.map((s) => ({ ...s })),
        };
        setIsCreating(true);
        setSelectedId(null);
        setDraft(fresh);
        setBaselineSig("");
        return;
      }
      const found = list.find((s) => s.id === target) ?? list[0] ?? null;
      setIsCreating(false);
      setSelectedId(found?.id ?? null);
      if (found) {
        const nextDraft = recordToDraft(found);
        setDraft(nextDraft);
        setBaselineSig(serializeDraft(nextDraft));
      } else {
        setDraft(null);
        setBaselineSig("");
      }
    },
    [copy.starterDesc, copy.starterName, copy.starterSteps, sops],
  );

  const loadData = useCallback(
    async (preferId?: string) => {
      setLoading(true);
      setLoadError(null);
      try {
        const sopRes = await fetchSops();
        const items = sopRes.items ?? [];
        setSops(items);
        const pickId =
          preferId && items.some((s) => s.id === preferId)
            ? preferId
            : selectedId && items.some((s) => s.id === selectedId)
              ? selectedId
              : sopRes.defaultSopId || items[0]?.id || null;
        if (pickId) {
          applySelection(pickId, items);
        } else {
          setSelectedId(null);
          setDraft(null);
          setBaselineSig("");
        }
      } catch (err) {
        setLoadError(describeSopError(err, language));
      } finally {
        setLoading(false);
      }
    },
    [applySelection, language, selectedId],
  );

  useEffect(() => {
    void loadData();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  useEffect(() => {
    const onExternalChange = () => {
      if (!isDirty && !busy) {
        void loadData();
      }
    };
    window.addEventListener(WORKFLOW_SOPS_CHANGED_EVENT, onExternalChange);
    return () =>
      window.removeEventListener(WORKFLOW_SOPS_CHANGED_EVENT, onExternalChange);
  }, [busy, isDirty, loadData]);

  const filteredSops = useMemo(() => {
    const q = filter.trim().toLowerCase();
    if (!q) return sops;
    return sops.filter((s) =>
      [s.name, s.nameEn, s.description, s.descriptionEn].some((v) =>
        (v || "").toLowerCase().includes(q),
      ),
    );
  }, [filter, sops]);

  const requestSwitch = (target: string | "new") => {
    if (target !== "new" && !isCreating && target === selectedId) return;
    if (isDirty) {
      setConfirm({ kind: "discard", targetSopId: target });
      return;
    }
    applySelection(target);
  };

  const readOnly = isSopReadOnly(caps, draft, isCreating);
  // 详情头的动作条：每个动作各按自己的能力位出现，全都没有时整条不渲染（只读视图）。
  // 专项内置模板（如 builtin-full-test）不直接设为全局默认，需先复制为自定义流程再设默认。
  const canSetDefault =
    caps.canEdit &&
    !isCreating &&
    activeSop !== null &&
    !activeSop.isDefault &&
    (!activeSop.builtin || activeSop.id === "builtin-default");
  const canDuplicate = caps.canCreate && !isCreating && activeSop !== null;
  const canDelete =
    caps.canDelete && !isCreating && activeSop !== null && !activeSop.builtin;
  const showDetailActions =
    canSetDefault || canDuplicate || canDelete || !readOnly;

  const handleSave = async () => {
    if (!draft || readOnly || busy) return;
    const cleanName = draft.name.trim();
    if (!cleanName) {
      setFormError(copy.validationSopName);
      nameInputRef.current?.focus();
      return;
    }
    setFormError(null);
    setBusy(true);
    try {
      const payload = {
        name: cleanName,
        nameEn: draft.nameEn.trim() || cleanName,
        description: draft.description.trim(),
        descriptionEn: draft.descriptionEn.trim() || draft.description.trim(),
        instructions: draft.instructions.trim(),
        defaultModelId: draft.defaultModelId.trim() || null,
        steps: draft.steps,
      };
      const saved = isCreating
        ? await createSop(payload)
        : await updateSop(draft.id, payload);
      pushToast(
        isCreating
          ? copy.createdNotice(saved.name)
          : copy.savedNotice(saved.name),
        "success",
      );
      await loadData(saved.id);
    } catch (err) {
      pushToast(describeSopError(err, language), "error");
    } finally {
      setBusy(false);
    }
  };

  const handleSetDefault = async () => {
    if (!activeSop || !caps.canEdit || busy || activeSop.isDefault) return;
    setBusy(true);
    try {
      const updated = await setDefaultSop(activeSop.id);
      pushToast(
        copy.defaultNotice(sopDisplayName(updated, language)),
        "success",
      );
      await loadData(updated.id);
    } catch (err) {
      pushToast(describeSopError(err, language), "error");
    } finally {
      setBusy(false);
    }
  };

  const handleDuplicate = async () => {
    if (!activeSop || !caps.canCreate || busy) return;
    setBusy(true);
    try {
      const created = await duplicateSop(activeSop.id);
      pushToast(copy.duplicatedNotice(created.name), "success");
      await loadData(created.id);
    } catch (err) {
      pushToast(describeSopError(err, language), "error");
    } finally {
      setBusy(false);
    }
  };

  const handleConfirmDelete = async () => {
    if (!activeSop || activeSop.builtin || !caps.canDelete || busy) return;
    setBusy(true);
    try {
      const deletedName = sopDisplayName(activeSop, language);
      const res = await deleteSop(activeSop.id);
      setConfirm(null);
      pushToast(copy.deletedNotice(deletedName), "success");
      await loadData(res.defaultSopId);
    } catch (err) {
      pushToast(describeSopError(err, language), "error");
    } finally {
      setBusy(false);
    }
  };

  const moveStep = (index: number, delta: -1 | 1) => {
    if (!draft || readOnly) return;
    const nextIdx = index + delta;
    if (nextIdx < 0 || nextIdx >= draft.steps.length) return;
    const next = draft.steps.slice();
    const [moved] = next.splice(index, 1);
    next.splice(nextIdx, 0, moved);
    setDraft({ ...draft, steps: next });
  };

  const removeStep = (index: number) => {
    if (!draft || readOnly) return;
    if (draft.steps.length <= 1) {
      pushToast(copy.stepRemoveBlocked, "info");
      return;
    }
    const next = draft.steps.filter((_, i) => i !== index);
    setDraft({ ...draft, steps: next });
  };

  const openCreateStep = (insertIndex?: number) => {
    if (!draft || readOnly || draft.steps.length >= MAX_STEPS) return;
    const clampedIndex =
      typeof insertIndex === "number"
        ? Math.max(0, Math.min(draft.steps.length, insertIndex))
        : draft.steps.length;
    const step: WorkflowSopStep = {
      id: nextStepId(draft.steps),
      subject: copy.newStepDefaultTitle(clampedIndex + 1),
      subjectEn: "",
      description: "",
      descriptionEn: "",
      toolAccess: "readonly",
      modelId: null,
      verifyEnabled: false,
      verifyCriteria: "",
      maxAttempts: 2,
    };
    setEditingStep({ mode: "create", index: clampedIndex, step, error: null });
  };

  const openEditStep = (index: number) => {
    if (!draft || !draft.steps[index]) return;
    setEditingStep({
      mode: "edit",
      index,
      step: { ...draft.steps[index] },
      error: null,
    });
  };

  const handleSubmitStep = () => {
    if (!editingStep || !draft || readOnly) return;
    const subject = editingStep.step.subject.trim();
    const description = editingStep.step.description.trim();
    if (!subject) {
      setEditingStep({ ...editingStep, error: copy.validationStepSubject });
      stepSubjectRef.current?.focus();
      return;
    }
    if (!description) {
      setEditingStep({ ...editingStep, error: copy.validationStepDesc });
      return;
    }
    // WHTEST-1617：步骤名称在保存前就地判重（去首尾空白、不分大小写），编辑态排除自身；
    // 后端 save_sop 会对同一 payload 再拦一道（duplicate_step_subject）。
    const subjectKey = subject.toLowerCase();
    const duplicated = draft.steps.some(
      (s, i) =>
        !(editingStep.mode === "edit" && i === editingStep.index) &&
        s.subject.trim().toLowerCase() === subjectKey,
    );
    if (duplicated) {
      setEditingStep({ ...editingStep, error: copy.validationStepSubjectDup });
      stepSubjectRef.current?.focus();
      return;
    }
    const selfCheck = editingStep.step.verifyCriteria.trim();
    const normalized: WorkflowSopStep = {
      ...editingStep.step,
      subject,
      subjectEn: editingStep.step.subjectEn.trim() || subject,
      description,
      // 自检要点留空即视为无自检；modelId / maxAttempts 沿用原值（后端已不读取）
      verifyCriteria: selfCheck,
      verifyEnabled: selfCheck !== "",
      maxAttempts: Math.min(5, Math.max(1, editingStep.step.maxAttempts || 2)),
    };
    const nextSteps = draft.steps.slice();
    if (editingStep.mode === "create") {
      const insertAt = Math.max(
        0,
        Math.min(nextSteps.length, editingStep.index),
      );
      nextSteps.splice(insertAt, 0, normalized);
    } else {
      nextSteps[editingStep.index] = normalized;
    }
    setDraft({ ...draft, steps: nextSteps });
    setEditingStep(null);
  };

  return (
    <div className="page page--fixed sops-page" data-page="settings-sops">
      <header className="page-head page-head--tight">
        <h1 className="page-title">{copy.title}</h1>
      </header>

      {loadError ? (
        <PaneErrorState
          message={`${copy.loadFailed}: ${loadError}`}
          onRetry={() => void loadData()}
        />
      ) : (
        <div className="sops-layout">
          <Card className="sops-list-card" aria-label={copy.title}>
            <div className="sops-list-search">
              <AppSearch
                block
                type="search"
                name="sop-filter"
                value={filter}
                onChange={(ev) => setFilter(ev.target.value)}
                placeholder={copy.searchPlaceholder}
                aria-label={copy.searchPlaceholder}
                autoCorrect="off"
                autoCapitalize="none"
                spellCheck={false}
                allowClear={false}
              />
              {caps.canCreate ? (
                <Button
                  htmlType="button"
                  className="btn btn-primary sops-create-btn"
                  onClick={() => requestSwitch("new")}
                  disabled={busy}
                  title={copy.newSopTitle}
                  type="primary"
                >
                  <Plus size={15} /> {copy.newSop}
                </Button>
              ) : null}
            </div>

            <div className="sops-list-items">
              {loading && sops.length === 0 ? (
                <div className="sops-empty-list" role="status">
                  …
                </div>
              ) : filteredSops.length === 0 ? (
                <div className="sops-empty-list" role="status">
                  {copy.noSopsMatch}
                </div>
              ) : (
                filteredSops.map((sop) => {
                  const active = !isCreating && sop.id === selectedId;
                  return (
                    <div
                      key={sop.id}
                      className={`sop-list-item${active ? " is-active" : ""}`}
                      onClick={() => requestSwitch(sop.id)}
                      aria-current={active ? "true" : undefined}
                    >
                      <div className="sop-list-item-top">
                        <span className="ellipsis-title ellipsis-title--md">
                          {sopDisplayName(sop, language)}
                        </span>
                        <span className="sop-list-badges">
                          {sop.isDefault ? (
                            <Tag color="default" className="sops-pill-mini sops-pill-mini--accent">
                              {copy.defaultBadge}
                            </Tag>
                          ) : null}
                          {sop.builtin ? (
                            <Tag color="default" className="sops-pill-mini sops-pill-mini--muted">
                              {copy.builtinBadge}
                            </Tag>
                          ) : null}
                        </span>
                      </div>
                      <div className="meta-row">
                        <span className="sop-list-desc">
                          {sopDisplayDesc(sop, language) || "—"}
                        </span>
                        <span className="sop-list-count">
                          <AppIcon
                            icon={DiagramFlowHorizontal}
                            size={12}
                            style={{ marginRight: 4 }}
                          />
                          {copy.stepCount(sop.steps.length)}
                        </span>
                      </div>
                    </div>
                  );
                })
              )}
            </div>
          </Card>

          <Card
            className="sops-detail-card"
            aria-labelledby="sop-detail-heading"
          >
            {draft ? (
              <>
                <div className="sops-detail-head">
                  <div className="sops-detail-title-wrap">
                    <h2 id="sop-detail-heading" className="sops-detail-title">
                      {isCreating
                        ? copy.newSopTitle
                        : activeSop
                          ? sopDisplayName(activeSop, language)
                          : draft.name}
                    </h2>
                    {draft.builtin ? (
                      <Tag color="default" className="sops-pill-mini sops-pill-mini--muted">
                        {copy.builtinBadge}
                      </Tag>
                    ) : null}
                    {draft.isDefault ? (
                      <Tag color="default" className="sops-pill-mini sops-pill-mini--accent">
                        {copy.defaultBadge}
                      </Tag>
                    ) : null}
                    {isDirty ? (
                      <Tag color="warning" className="sops-pill-mini sops-pill-mini--warn">
                        {copy.unsavedBadge}
                      </Tag>
                    ) : null}
                  </div>

                  {showDetailActions ? (
                    <div className="sops-detail-actions">
                      {canSetDefault ? (
                        <Button
                          htmlType="button"
                          className="btn btn-ghost"
                          onClick={() => void handleSetDefault()}
                          disabled={busy || isDirty}
                          type="text"
                        >
                          {copy.setDefault}
                        </Button>
                      ) : null}
                      {canDuplicate ? (
                        <Button
                          htmlType="button"
                          className="btn btn-ghost"
                          onClick={() => void handleDuplicate()}
                          disabled={busy}
                          type="text"
                        >
                          {copy.duplicate}
                        </Button>
                      ) : null}
                      {canDelete ? (
                        <Button
                          htmlType="button"
                          className="btn btn-danger"
                          onClick={() => setConfirm({ kind: "delete" })}
                          disabled={busy}
                          danger
                        >
                          {copy.remove}
                        </Button>
                      ) : null}
                      {!readOnly ? (
                        <Button
                          htmlType="submit"
                          form="sop-detail-form"
                          className="btn btn-primary"
                          data-onboarding="sops-save"
                          disabled={busy || (!isCreating && !isDirty)}
                          type="primary"
                        >
                          {busy
                            ? copy.saving
                            : isCreating
                              ? copy.createSave
                              : copy.save}
                        </Button>
                      ) : null}
                    </div>
                  ) : null}
                </div>

                <Form
                  id="sop-detail-form"
                  method="post"
                  className="sops-detail-body"
                  onFinish={() => void handleSave()}
                  aria-labelledby="sop-detail-heading"
                  noValidate
                >
                  <div className="sops-meta-bar">
                    {draft.builtin && caps.canCreate ? (
                      <div className="sops-builtin-note" role="status">
                        {copy.builtinNotice}
                      </div>
                    ) : null}

                    {formError ? (
                      <div className="sops-modal-error" role="alert">
                        {formError}
                      </div>
                    ) : null}

                    <div className="sops-meta-row" data-onboarding="sops-meta-row">
                      <div className="sops-meta-field sops-meta-field--name">
                        <label
                          htmlFor="sop-name-input"
                          className="sops-field-label"
                        >
                          {copy.sopName}
                          <span
                            className="sops-field-required"
                            aria-hidden="true"
                          >
                            *
                          </span>
                        </label>
                        <Input
                          ref={nameInputRef}
                          id="sop-name-input"
                          name="name"
                          type="text"
                          className="input"
                          required
                          maxLength={64}
                          disabled={readOnly}
                          aria-invalid={formError ? "true" : undefined}
                          placeholder={copy.sopNamePlaceholder}
                          value={
                            draft.builtin && activeSop
                              ? sopDisplayName(activeSop, language)
                              : draft.name
                          }
                          onChange={(ev) => {
                            if (formError) setFormError(null);
                            setDraft({ ...draft, name: ev.target.value });
                          }}
                        />
                      </div>

                      <div className="sops-meta-field sops-meta-field--desc">
                        <label
                          htmlFor="sop-desc-input"
                          className="sops-field-label"
                        >
                          {copy.sopDesc}
                        </label>
                        <Input
                          id="sop-desc-input"
                          name="description"
                          type="text"
                          className="input"
                          maxLength={240}
                          disabled={readOnly}
                          placeholder={copy.sopDescPlaceholder}
                          value={
                            draft.builtin && activeSop
                              ? sopDisplayDesc(activeSop, language)
                              : draft.description
                          }
                          onChange={(ev) =>
                            setDraft({ ...draft, description: ev.target.value })
                          }
                        />
                      </div>

                      <div className="sops-meta-field sops-meta-field--toggle">
                        <span
                          className="sops-field-label sops-field-label--ghost"
                          aria-hidden="true"
                        >
                          &nbsp;
                        </span>
                        <Button
                          htmlType="button"
                          className={`btn btn-secondary sops-instructions-toggle${
                            instructionsOpen ? " is-open" : ""
                          }`}
                          aria-expanded={instructionsOpen}
                          aria-controls="sop-instructions-drawer"
                          onClick={() => setInstructionsOpen((prev) => !prev)}
                        >
                          {draft.instructions.trim() ? (
                            <span
                              className="sops-instructions-dot"
                              aria-hidden="true"
                            />
                          ) : null}
                          <span>{copy.instructionsLabel}</span>
                        </Button>
                      </div>
                    </div>

                    {instructionsOpen ? (
                      <div
                        id="sop-instructions-drawer"
                        className="sops-instructions-drawer"
                      >
                        <label
                          htmlFor="sop-instructions-input"
                          className="sops-field-label"
                        >
                          {copy.instructionsLabel}
                        </label>
                        <Input.TextArea
                          id="sop-instructions-input"
                          name="instructions"
                          className="textarea"
                          maxLength={4000}
                          disabled={readOnly}
                          placeholder={copy.instructionsPlaceholder}
                          value={draft.instructions}
                          onChange={(ev) =>
                            setDraft({
                              ...draft,
                              instructions: ev.target.value,
                            })
                          }
                        />
                      </div>
                    ) : null}
                  </div>

                  <WorkflowSopsCanvas
                    sopKey={isCreating ? "new" : draft.id || "none"}
                    language={language}
                    steps={draft.steps}
                    builtin={draft.builtin}
                    readOnly={readOnly}
                    busy={busy}
                    maxSteps={MAX_STEPS}
                    toolAccessLabels={copy.toolAccessLabels}
                    selfCheckBadge={copy.selfCheckBadge}
                    addStepLabel={copy.addStep}
                    movePrevLabel={copy.movePrev}
                    moveNextLabel={copy.moveNext}
                    editLabel={copy.stepEdit}
                    viewLabel={copy.stepView}
                    deleteLabel={copy.stepDelete}
                    deleteBlockedTitle={copy.stepRemoveBlocked}
                    stepDisplaySubject={(step) =>
                      stepDisplaySubject(step, language, draft.builtin)
                    }
                    stepDisplayDescription={(step) =>
                      stepDisplayDescription(step, language, draft.builtin)
                    }
                    hasSelfCheck={hasSelfCheck}
                    onAddStep={openCreateStep}
                    onInspectStep={openEditStep}
                    onMoveStep={moveStep}
                    onRemoveStep={removeStep}
                  />
                </Form>
              </>
            ) : (
              <div className="sops-empty-list" role="status">
                {loading ? "…" : copy.noSopsMatch}
              </div>
            )}
          </Card>
        </div>
      )}

      {editingStep ? (
        <AppDialog
          open
          onClose={() => setEditingStep(null)}
          size="md"
          title={
            readOnly
              ? copy.stepModalViewTitle
              : editingStep.mode === "create"
                ? copy.stepModalCreateTitle
                : copy.stepModalEditTitle
          }
          footer={
            readOnly ? (
              <Button
                htmlType="button"
                className="btn btn-primary"
                onClick={() => setEditingStep(null)}
                type="primary"
              >
                {copy.close}
              </Button>
            ) : (
              <>
                <Button
                  htmlType="button"
                  className="btn btn-ghost"
                  onClick={() => setEditingStep(null)}
                  type="text"
                >
                  {copy.cancel}
                </Button>
                <Button
                  htmlType="submit"
                  form="sop-step-form"
                  className="btn btn-primary"
                  type="primary"
                >
                  {editingStep.mode === "create"
                    ? copy.stepAddConfirm
                    : copy.stepApply}
                </Button>
              </>
            )
          }
        >
          <Form
            id="sop-step-form"
            method="post"
            className="sops-modal-form"
            onFinish={handleSubmitStep}
            noValidate
          >
            <div className="sops-field">
              <label htmlFor="sop-step-subject" className="sops-field-label">
                {copy.stepSubject}
                <span className="sops-field-required" aria-hidden="true">
                  *
                </span>
              </label>
              <Input
                ref={stepSubjectRef}
                id="sop-step-subject"
                name="subject"
                type="text"
                className="input"
                required
                maxLength={64}
                disabled={readOnly}
                placeholder={copy.stepSubjectPlaceholder}
                value={editingStep.step.subject}
                onChange={(ev) =>
                  setEditingStep((prev) =>
                    prev
                      ? {
                          ...prev,
                          error: null,
                          step: { ...prev.step, subject: ev.target.value },
                        }
                      : prev,
                  )
                }
              />
            </div>

            <div className="sops-field">
              <label htmlFor="sop-step-desc" className="sops-field-label">
                {copy.stepDesc}
                <span className="sops-field-required" aria-hidden="true">
                  *
                </span>
              </label>
              <Input.TextArea
                id="sop-step-desc"
                name="description"
                className="textarea"
                required
                maxLength={1200}
                disabled={readOnly}
                placeholder={copy.stepDescPlaceholder}
                value={editingStep.step.description}
                onChange={(ev) =>
                  setEditingStep((prev) =>
                    prev
                      ? {
                          ...prev,
                          error: null,
                          step: { ...prev.step, description: ev.target.value },
                        }
                      : prev,
                  )
                }
              />
            </div>

            <fieldset className="sops-radio-fieldset" disabled={readOnly}>
              <legend className="sops-radio-legend">
                {copy.toolAccessLegend}
              </legend>
              <div className="sops-radio-group">
                {(["none", "readonly", "full"] as const).map((access) => {
                  const radioId = `sop-tool-access-${access}`;
                  return (
                    <div key={access} className="sops-radio-option">
                      <Radio
                        id={radioId}
                        name="toolAccess"
                        value={access}
                        checked={editingStep.step.toolAccess === access}
                        onChange={() =>
                          setEditingStep((prev) =>
                            prev
                              ? {
                                  ...prev,
                                  step: { ...prev.step, toolAccess: access },
                                }
                              : prev,
                          )
                        }
                      />
                      <label htmlFor={radioId}>
                        {copy.toolAccessLabels[access]}
                      </label>
                    </div>
                  );
                })}
              </div>
            </fieldset>

            <div className="sops-field">
              <label htmlFor="sop-self-check" className="sops-field-label">
                {copy.selfCheckLabel}
              </label>
              <Input.TextArea
                id="sop-self-check"
                name="verifyCriteria"
                className="textarea"
                maxLength={800}
                disabled={readOnly}
                placeholder={copy.selfCheckPlaceholder}
                value={editingStep.step.verifyCriteria}
                onChange={(ev) =>
                  setEditingStep((prev) =>
                    prev
                      ? {
                          ...prev,
                          error: null,
                          step: {
                            ...prev.step,
                            verifyCriteria: ev.target.value,
                          },
                        }
                      : prev,
                  )
                }
              />
            </div>

            {editingStep.error ? (
              <div className="sops-modal-error" role="alert">
                {editingStep.error}
              </div>
            ) : null}
          </Form>
        </AppDialog>
      ) : null}

      {confirm ? (
        <AppDialog
          open
          onClose={() => setConfirm(null)}
          busy={busy}
          size="sm"
          title={
            confirm.kind === "delete"
              ? copy.deleteConfirmTitle
              : copy.discardConfirmTitle
          }
          footer={
            <>
              <Button
                htmlType="button"
                className="btn btn-ghost"
                onClick={() => setConfirm(null)}
                disabled={busy}
                type="text"
              >
                {copy.cancel}
              </Button>
              <Button
                htmlType="button"
                className={`btn ${confirm.kind === "delete" ? "btn-danger" : "btn-primary"}`}
                disabled={busy}
                onClick={() => {
                  if (confirm.kind === "delete") {
                    void handleConfirmDelete();
                  } else if (confirm.targetSopId) {
                    applySelection(confirm.targetSopId);
                  }
                }}
                type="primary"
                danger
              >
                {confirm.kind === "delete"
                  ? copy.confirmDelete
                  : copy.confirmDiscard}
              </Button>
            </>
          }
        >
          <p className="sops-confirm-text">
            {confirm.kind === "delete" && activeSop
              ? copy.deleteConfirmDesc(sopDisplayName(activeSop, language))
              : copy.discardConfirmDesc}
          </p>
        </AppDialog>
      ) : null}

      <Slot id="settings.section" contextData={{ scope: "sops" }} />

      <ToastHost items={toasts} onDismiss={dismissToast} />
    </div>
  );
}
