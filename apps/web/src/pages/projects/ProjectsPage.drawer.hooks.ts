/**
 * 项目配置抽屉（平台层「项目管理」页的新建 / 编辑）与项目层三个配置页（基本信息 / 成员与角色 / 策略配置）共用的草稿逻辑。
 * 两处编辑的是同一份数据源——项目详情、成员、策略、项目私有模型——「草稿 ↔ 服务端 ↔ 同步 / 更新」的编排只在这里写一遍，
 * 弹框与页面各自只负责摆放分栏面板（ProjectsPage.drawer.panes.tsx）、弹窗与保存条。
 *
 * - useProjectMembersDraft：成员草稿 ↔ GET members（晚到的响应不覆盖已改动的草稿）↔ 标脏。
 * - useProjectPolicyDraft：策略草稿；记脏的变更（保存时整份提交）与不记脏的修正（只同步显示）分开。
 * - useProjectModels：项目私有自定义模型的全部状态机（列表 / 添加供应商（WHTEST-1264）/ 编辑 / 启停 / 测试 / 删除）；弹窗由调用方渲染。
 * 本模块不渲染任何东西。错误文案的翻译由调用方注入（模块级函数，引用稳定）：抽屉用 ProjectsPage.api 的 describeError，
 * 页面用 pages/project/shared/configErrors 的 configErrorMessage。
 */
import { useCallback, useEffect, useMemo, useRef, useState, type MutableRefObject } from 'react';
import type { Language } from '../../host/ThemeProvider';
import {
  draftFromModel,
  emptyDraft,
  type AiModelDraft,
  type AiModelRecord,
  type FetchModelsResult,
  type ModelTestResult,
} from '../settings/panes/models/ModelConfigApi';
import type { ProviderDraft, ProviderRemoteModel } from '../settings/panes/models/ProviderApi';
import { providerFetchDraft, providerModelDrafts } from './ProjectModels.provider';
import { notifyProjectChanged, projectsApi } from './ProjectsPage.api';
import { projectModelsApi } from './ProjectModels.api';
import {
  cloneProjectPolicy,
  type Project,
  type ProjectMember,
  type ProjectMemberDraft,
  type ProjectPolicy,
  type ProjectPolicyOptions,
} from './ProjectsPage.types';

export type ProjectErrorTranslate = (error: unknown, language: Language) => string;

/* ---------- 成员草稿 ---------- */

export interface ProjectMembersDraft {
  members: ProjectMemberDraft[];
  /** 草稿是否被改过（页面的保存条据此启用「保存 / 重置」）。 */
  dirty: boolean;
  /** 最新脏标记（提交回调里读，不受闭包陈旧影响）。 */
  dirtyRef: MutableRefObject<boolean>;
  loading: boolean;
  /** 最近一次拉取失败的原因（原始错误，调用方按各自的文案口径翻译；抽屉不展示——列表页已有成员快照）。 */
  error: unknown;
  /** 改草稿并记脏。 */
  setMembers: (next: ProjectMemberDraft[]) => void;
  /** 以服务端返回为准回到干净态（保存成功后）。 */
  accept: (items: readonly ProjectMember[]) => void;
  /**
   * 重拉服务端成员。草稿未脏时才覆盖（初次加载晚到、重拉期间又改了，都不冲掉正在编辑的成员）；
   * force（页面的「重置」）为真时丢弃草稿、以服务端为准。失败时 error 置值、草稿原样保留。
   */
  reload: (force?: boolean) => Promise<void>;
}

/**
 * 成员草稿：挂载（与换项目）时拉一次 GET /api/v1/projects/{id}/members；拉取失败不阻断编辑（抽屉的口径），
 * 错误交给调用方决定是否展示。同步由调用方按 dirty 决定（PUT members，整份替换）。
 * enabled 按成员能力位传入（WHTEST-728）：无 project.member.manage 的调用方（如仅改策略的抽屉）不发这次必 403 的取数。
 */
export function useProjectMembersDraft(
  project: Project | null,
  initial: ProjectMemberDraft[],
  enabled = true,
): ProjectMembersDraft {
  const [members, setMembersState] = useState<ProjectMemberDraft[]>(initial);
  const [dirty, setDirty] = useState(false);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const dirtyRef = useRef(false);
  const ticketRef = useRef(0);

  const reload = useCallback(
    async (force = false) => {
      if (!project || !enabled) return;
      const ticket = ++ticketRef.current;
      setLoading(true);
      setError(null);
      try {
        const payload = await projectsApi.members(project.id);
        if (ticket !== ticketRef.current) return;
        if (dirtyRef.current && !force) return;
        dirtyRef.current = false;
        setDirty(false);
        setMembersState(payload.items.map((item) => ({ ...item })));
      } catch (err) {
        if (ticket !== ticketRef.current) return;
        setError(err);
      } finally {
        if (ticket === ticketRef.current) setLoading(false);
      }
    },
    [project, enabled],
  );

  useEffect(() => {
    void reload();
    // 卸载（含换账号重挂）后晚到的响应作废。
    return () => {
      ticketRef.current += 1;
    };
  }, [reload]);

  const setMembers = (next: ProjectMemberDraft[]) => {
    dirtyRef.current = true;
    setDirty(true);
    setMembersState(next);
  };

  const accept = (items: readonly ProjectMember[]) => {
    dirtyRef.current = false;
    setDirty(false);
    setError(null);
    setMembersState(items.map((item) => ({ ...item })));
  };

  return { members, dirty, dirtyRef, loading, error, setMembers, accept, reload };
}

/* ---------- 策略草稿 ---------- */

export interface ProjectPolicyDraft {
  policy: ProjectPolicy;
  /** 记脏的变更是否存在（页面的保存条据此启用「保存 / 重置」）。 */
  dirty: boolean;
  /** 最新脏标记（提交回调里读，不受闭包陈旧影响）。 */
  dirtyRef: MutableRefObject<boolean>;
  /** 记脏的变更：保存时整份提交（PUT policy）。 */
  changePolicy: (next: ProjectPolicy) => void;
  /** 不记脏的修正：只同步草稿显示（如删掉项目默认模型后清掉指向它的默认值——服务端删除时已自行回退）。 */
  amendPolicy: (updater: (prev: ProjectPolicy) => ProjectPolicy) => void;
  /** 保存成功后以服务端返回的策略为新基线，回到干净态。 */
  acceptPolicy: (next: ProjectPolicy) => void;
  /** 丢弃草稿，回到上一次接受的策略。 */
  resetPolicy: () => void;
}

/** 策略草稿：基线取自项目当前策略（新建项目取默认值），所有分栏面板改的是同一份草稿。 */
export function useProjectPolicyDraft(initial: () => ProjectPolicy): ProjectPolicyDraft {
  const [policy, setPolicy] = useState<ProjectPolicy>(initial);
  const [dirty, setDirty] = useState(false);
  const dirtyRef = useRef(false);
  const baselineRef = useRef<ProjectPolicy>(cloneProjectPolicy(initial()));

  const changePolicy = (next: ProjectPolicy) => {
    dirtyRef.current = true;
    setDirty(true);
    setPolicy(next);
  };

  const amendPolicy = (updater: (prev: ProjectPolicy) => ProjectPolicy) => {
    setPolicy((prev) => updater(prev));
  };

  const acceptPolicy = (next: ProjectPolicy) => {
    const accepted = cloneProjectPolicy(next);
    baselineRef.current = accepted;
    dirtyRef.current = false;
    setDirty(false);
    setPolicy(accepted);
  };

  const resetPolicy = () => {
    dirtyRef.current = false;
    setDirty(false);
    setPolicy(cloneProjectPolicy(baselineRef.current));
  };

  return { policy, dirty, dirtyRef, changePolicy, amendPolicy, acceptPolicy, resetPolicy };
}

/* ---------- 项目私有自定义模型 ---------- */

export interface ProjectModelsOptions {
  /** 编辑中的项目；null（新建项目）不加载，列表为空。 */
  project: Project | null;
  language: Language;
  /** 平台资源目录（useProjectPolicyOptions）：其中的平台模型与项目私有模型合成编辑器的候选池。 */
  options: ProjectPolicyOptions | null;
  policy: ProjectPolicy;
  /** 关掉正被设为项目默认的模型后清掉默认值——这是一次策略变更，记脏后随保存一并提交。 */
  onPolicyChange: (next: ProjectPolicy) => void;
  /** 删除后的同一条修正不记脏（服务端删除时已自行回退），只同步草稿显示。 */
  amendPolicy: (updater: (prev: ProjectPolicy) => ProjectPolicy) => void;
  /** 错误翻译（模块级函数，引用稳定）。 */
  describeError: ProjectErrorTranslate;
}

export type ProjectModelTestOutcome = ModelTestResult | { ok: false; message: string };

export interface ProjectModels {
  projectModels: AiModelRecord[];
  modelProviders: string[];
  projectModelsLoading: boolean;
  projectModelsError: string | null;
  modelEditorOpen: boolean;
  modelEditorMode: 'create' | 'edit';
  editingModel: AiModelRecord | null;
  modelDraftInitial: AiModelDraft;
  modelEditorSaving: boolean;
  modelEditorError: string | null;
  togglingModelId: string | null;
  testingModelId: string | null;
  testResultsById: Record<string, ProjectModelTestOutcome>;
  deletingModel: AiModelRecord | null;
  deletingModelBusy: boolean;
  deletingModelError: string | null;
  reloadProjectModels: () => Promise<void>;
  /** 编辑器的候选池：项目私有模型 + 平台模型（按记录形态铺开）。 */
  fallbackPoolModels: AiModelRecord[];
  /* ---- 添加供应商（WHTEST-1264）：模型配置页同款表单，提交时拆成 N 条项目模型 ---- */
  providerDialogOpen: boolean;
  providerDialogSaving: boolean;
  providerDialogError: string | null;
  /** 供应商草稿的远端模型拉取；没有项目（新建）时为 undefined，弹窗也不渲染。 */
  fetchProviderRemoteModels: ((draft: ProviderDraft) => Promise<ProviderRemoteModel[]>) | undefined;
  openCreateProjectProvider: () => void;
  closeProviderDialog: () => void;
  /** 勾选中的远端模型逐条落成项目模型；部分成功时已建的留在列表里、弹窗展示失败原因。 */
  submitProjectProvider: (draft: ProviderDraft, selectedModels: readonly ProviderRemoteModel[]) => Promise<void>;
  openEditProjectModel: (record: AiModelRecord) => void;
  submitProjectModel: (draft: AiModelDraft) => Promise<void>;
  toggleProjectModel: (record: AiModelRecord, enabled: boolean) => Promise<void>;
  testProjectModel: (record: AiModelRecord) => Promise<void>;
  requestDeleteProjectModel: (record: AiModelRecord) => void;
  cancelDeleteProjectModel: () => void;
  confirmDeleteProjectModel: () => Promise<void>;
  /** 关闭编辑弹窗；保存进行中忽略（AppDialog 把焦点还给触发按钮的前提是父组件在保存落定后才把 open 置 false）。 */
  closeModelEditor: () => void;
  /** 草稿连通性探测与远端模型拉取；没有项目（新建）时为 undefined，编辑器也不渲染。 */
  testDraftProjectModel: ((draft: AiModelDraft) => Promise<ModelTestResult>) | undefined;
  fetchRemoteProjectModels: ((draft: AiModelDraft) => Promise<FetchModelsResult>) | undefined;
}

/**
 * 项目私有自定义模型（/api/v1/projects/{id}/models*）的状态机：列表在挂载与语言切换时拉取（错误文案随语言），
 * 「添加供应商」走模型配置页同款的 ProviderDialog（WHTEST-1264，勾选的远端模型逐条落成项目模型），
 * 编辑经 ModelConfigEditor，启停 / 测试 / 删除是即时动作（不经保存条），成功后广播项目变化让列表与门户刷新。
 */
export function useProjectModels({
  project,
  language,
  options,
  policy,
  onPolicyChange,
  amendPolicy,
  describeError,
}: ProjectModelsOptions): ProjectModels {
  const [projectModels, setProjectModels] = useState<AiModelRecord[]>([]);
  const [modelProviders, setModelProviders] = useState<string[]>([
    'DeepSeek',
    'Qwen',
    'OpenAI',
    'Anthropic',
  ]);
  const [projectModelsLoading, setProjectModelsLoading] = useState(false);
  const [projectModelsError, setProjectModelsError] = useState<string | null>(null);
  const [modelEditorOpen, setModelEditorOpen] = useState(false);
  const [modelEditorMode, setModelEditorMode] = useState<'create' | 'edit'>('create');
  const [editingModel, setEditingModel] = useState<AiModelRecord | null>(null);
  const [modelDraftInitial, setModelDraftInitial] = useState<AiModelDraft>(() => emptyDraft());
  const [modelEditorSaving, setModelEditorSaving] = useState(false);
  const [modelEditorError, setModelEditorError] = useState<string | null>(null);
  const [togglingModelId, setTogglingModelId] = useState<string | null>(null);
  const [testingModelId, setTestingModelId] = useState<string | null>(null);
  const [testResultsById, setTestResultsById] = useState<Record<string, ProjectModelTestOutcome>>({});
  const [deletingModel, setDeletingModel] = useState<AiModelRecord | null>(null);
  const [deletingModelBusy, setDeletingModelBusy] = useState(false);
  const [deletingModelError, setDeletingModelError] = useState<string | null>(null);
  // 添加供应商（WHTEST-1264）：模型配置页同款表单的弹窗状态；提交时按勾选逐条走项目模型创建接口。
  const [providerDialogOpen, setProviderDialogOpen] = useState(false);
  const [providerDialogSaving, setProviderDialogSaving] = useState(false);
  const [providerDialogError, setProviderDialogError] = useState<string | null>(null);
  const modelsReqSeqRef = useRef(0);

  const reloadProjectModels = useCallback(async () => {
    if (!project) {
      setProjectModels([]);
      setProjectModelsLoading(false);
      setProjectModelsError(null);
      return;
    }
    const seq = ++modelsReqSeqRef.current;
    setProjectModelsLoading(true);
    setProjectModelsError(null);
    try {
      const payload = await projectModelsApi.list(project.id);
      if (seq !== modelsReqSeqRef.current) return;
      setProjectModels(payload.items ?? []);
      if (Array.isArray(payload.providers) && payload.providers.length > 0) {
        setModelProviders(payload.providers);
      }
    } catch (err) {
      if (seq !== modelsReqSeqRef.current) return;
      setProjectModelsError(describeError(err, language));
    } finally {
      if (seq === modelsReqSeqRef.current) setProjectModelsLoading(false);
    }
  }, [project, language, describeError]);

  useEffect(() => {
    void reloadProjectModels();
  }, [reloadProjectModels]);

  const fallbackPoolModels = useMemo<AiModelRecord[]>(() => {
    const platformAsRecords: AiModelRecord[] = (options?.models ?? []).map((m) => ({
      id: m.id,
      name: m.name,
      provider: m.provider,
      providerId: m.providerId || null,
      providerName: m.providerName || null,
      modelId: m.modelId,
      modelType: m.modelType,
      baseUrl: '',
      contextWindow: '128K',
      enabled: m.enabled,
      isDefault: m.isDefault,
      scope: 'platform',
      reasoningLevels: [],
      defaultReasoningLevel: null,
      hasApiKey: true,
      apiKeyMasked: '',
    }));
    return [...projectModels, ...platformAsRecords];
  }, [projectModels, options?.models]);

  const openCreateProjectProvider = () => {
    setProviderDialogError(null);
    setProviderDialogOpen(true);
  };

  const closeProviderDialog = () => {
    // AppDialog 把焦点还给触发按钮的前提是父组件在保存落定后才把 open 置 false。
    if (!providerDialogSaving) setProviderDialogOpen(false);
  };

  /**
   * 添加供应商的提交（WHTEST-1264）：勾选中的远端模型逐条走项目模型创建接口（保存链路与既有接口不变）。
   * 逐条串行是为了报错定位——第 N 条失败时，前 N-1 条已落库的留在列表里，弹窗带着失败原因保持打开。
   */
  const submitProjectProvider = async (draft: ProviderDraft, selectedModels: readonly ProviderRemoteModel[]) => {
    if (!project) return;
    const drafts = providerModelDrafts(draft, selectedModels);
    if (drafts.length === 0) return;
    setProviderDialogSaving(true);
    setProviderDialogError(null);
    const created: AiModelRecord[] = [];
    try {
      for (const modelDraft of drafts) {
        created.push(await projectModelsApi.create(project.id, modelDraft));
      }
      setProjectModels((prev) => [...prev, ...created]);
      setProviderDialogOpen(false);
      notifyProjectChanged({ id: project.id, name: project.name });
    } catch (err) {
      if (created.length > 0) setProjectModels((prev) => [...prev, ...created]);
      setProviderDialogError(describeError(err, language));
    } finally {
      setProviderDialogSaving(false);
    }
  };

  const openEditProjectModel = (record: AiModelRecord) => {
    setModelEditorMode('edit');
    setEditingModel(record);
    setModelDraftInitial(draftFromModel(record));
    setModelEditorError(null);
    setModelEditorOpen(true);
  };

  const submitProjectModel = async (draft: AiModelDraft) => {
    if (!project) return;
    const editing = editingModel;
    // 编辑态只会经 openEditProjectModel 进入（带着记录）；没有记录就不是一次合法的编辑提交。
    if (modelEditorMode === 'edit' && !editing) return;
    setModelEditorSaving(true);
    setModelEditorError(null);
    try {
      const saved =
        modelEditorMode === 'create' || !editing
          ? await projectModelsApi.create(project.id, draft)
          : await projectModelsApi.update(project.id, editing.id, draft);
      setProjectModels((prev) =>
        modelEditorMode === 'create'
          ? [...prev, saved]
          : prev.map((item) => (item.id === saved.id ? saved : item)),
      );
      setTestResultsById((prev) => {
        if (!(saved.id in prev)) return prev;
        const next = { ...prev };
        delete next[saved.id];
        return next;
      });
      setModelEditorOpen(false);
      notifyProjectChanged({ id: project.id, name: project.name });
    } catch (err) {
      setModelEditorError(describeError(err, language));
    } finally {
      setModelEditorSaving(false);
    }
  };

  const toggleProjectModel = async (record: AiModelRecord, enabled: boolean) => {
    if (!project) return;
    setTogglingModelId(record.id);
    setProjectModelsError(null);
    try {
      const saved = await projectModelsApi.setEnabled(project.id, record.id, enabled);
      setProjectModels((prev) => prev.map((item) => (item.id === saved.id ? saved : item)));
      if (!enabled && policy.models.defaultModelId === record.id) {
        onPolicyChange({ ...policy, models: { ...policy.models, defaultModelId: '' } });
      }
      notifyProjectChanged({ id: project.id, name: project.name });
    } catch (err) {
      setProjectModelsError(describeError(err, language));
    } finally {
      setTogglingModelId(null);
    }
  };

  const testProjectModel = async (record: AiModelRecord) => {
    if (!project) return;
    setTestingModelId(record.id);
    try {
      const result = await projectModelsApi.testSaved(project.id, record.id);
      setTestResultsById((prev) => ({ ...prev, [record.id]: result }));
    } catch (err) {
      setTestResultsById((prev) => ({
        ...prev,
        [record.id]: { ok: false, message: describeError(err, language) },
      }));
    } finally {
      setTestingModelId(null);
    }
  };

  const requestDeleteProjectModel = (record: AiModelRecord) => {
    setDeletingModelError(null);
    setDeletingModel(record);
  };

  const cancelDeleteProjectModel = () => {
    if (!deletingModelBusy) setDeletingModel(null);
  };

  const confirmDeleteProjectModel = async () => {
    if (!project || !deletingModel) return;
    setDeletingModelBusy(true);
    setDeletingModelError(null);
    try {
      await projectModelsApi.remove(project.id, deletingModel.id);
      const removedId = deletingModel.id;
      setProjectModels((prev) => prev.filter((item) => item.id !== removedId));
      setTestResultsById((prev) => {
        if (!(removedId in prev)) return prev;
        const next = { ...prev };
        delete next[removedId];
        return next;
      });
      if (policy.models.defaultModelId === removedId) {
        amendPolicy((prev) => ({ ...prev, models: { ...prev.models, defaultModelId: '' } }));
      }
      setDeletingModel(null);
      notifyProjectChanged({ id: project.id, name: project.name });
    } catch (err) {
      setDeletingModelError(describeError(err, language));
    } finally {
      setDeletingModelBusy(false);
    }
  };

  const closeModelEditor = () => {
    if (!modelEditorSaving) setModelEditorOpen(false);
  };

  // 两个探测只在有项目时对外暴露（见返回值），所以这里的 projectId 不会以空串发出请求。
  const projectId = project?.id ?? '';
  const testDraftProjectModel = useCallback(
    (draft: AiModelDraft) => projectModelsApi.testDraft(projectId, draft),
    [projectId],
  );
  const fetchRemoteProjectModels = useCallback(
    (draft: AiModelDraft) => projectModelsApi.fetchRemoteModels(projectId, draft),
    [projectId],
  );
  // 供应商表单的远端模型拉取（WHTEST-1264）：同一项目接口，请求体由供应商草稿映射而来，列表归一成 {modelId, name?}。
  const fetchProviderRemoteModels = useCallback(
    async (draft: ProviderDraft): Promise<ProviderRemoteModel[]> => {
      const result = await projectModelsApi.fetchRemoteModels(projectId, providerFetchDraft(draft));
      return (result.models ?? []).map((modelId) => ({ modelId }));
    },
    [projectId],
  );

  return {
    projectModels,
    modelProviders,
    projectModelsLoading,
    projectModelsError,
    modelEditorOpen,
    modelEditorMode,
    editingModel,
    modelDraftInitial,
    modelEditorSaving,
    modelEditorError,
    togglingModelId,
    testingModelId,
    testResultsById,
    deletingModel,
    deletingModelBusy,
    deletingModelError,
    reloadProjectModels,
    fallbackPoolModels,
    providerDialogOpen,
    providerDialogSaving,
    providerDialogError,
    openCreateProjectProvider,
    closeProviderDialog,
    submitProjectProvider,
    openEditProjectModel,
    submitProjectModel,
    toggleProjectModel,
    testProjectModel,
    requestDeleteProjectModel,
    cancelDeleteProjectModel,
    confirmDeleteProjectModel,
    closeModelEditor,
    testDraftProjectModel: project ? testDraftProjectModel : undefined,
    fetchRemoteProjectModels: project ? fetchRemoteProjectModels : undefined,
    fetchProviderRemoteModels: project ? fetchProviderRemoteModels : undefined,
  };
}
