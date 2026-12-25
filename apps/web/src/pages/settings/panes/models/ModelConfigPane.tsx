import { useCallback, useMemo, useState } from "react";
import {
  Slot,
  ToastHost,
  useComposition,
  useToasts,
  useTheme,
} from "../../../../host";
import {
  saveModuleRouting,
  type AiModelRecord,
  type DeleteModelResult,
  type ModelTestResult,
} from "./ModelConfigApi";
import { ModelConfigConfirmDialog } from "./ModelConfigConfirmDialog";
import { modelActionCaps } from "./ModelConfigCaps";
import { ModelConfigPlusIcon, ModelConfigPlayIcon } from "./ModelConfigIcons";
import { ModelConfigRoutingPanel } from "./ModelConfigRoutingPanel";
import {
  ModelConfigBanner,
  ModelConfigEmptyPool,
  ModelConfigErrorState,
  ModelConfigGridSkeleton,
  ModelConfigTableSkeleton,
} from "./ModelConfigStates";
import { ProviderAddModelsDialog } from "./ProviderAddModelsDialog";
import { ProviderBatchDeleteDialog } from "./ProviderBatchDeleteDialog";
import { fetchDraftProviderModels } from "./ProviderDraftModels";
import { ProviderCard } from "./ProviderCard";
import { ProviderDialog } from "./ProviderDialog";
import { PROVIDER_COPY, PROVIDER_PRESETS, localizedModuleRoutingSummary } from "./ProviderCopy";
import {
  addProviderModels,
  createProvider,
  deleteProvider,
  deleteProviderModel,
  fetchProviderModels,
  groupModelsByProvider,
  providerErrorOf,
  setProviderEnabled,
  resolveBatchGroups,
  setProviderModelDefault,
  setProviderModelEnabled,
  testProvider,
  testProviderModel,
  testProviderModelTools,
  updateProvider,
  updateProviderModel,
  type AiProviderRecord,
  type ModelGroup,
  type ProviderBatchDefaults,
  type ProviderBatchResult,
  type ProviderDraft,
  type ProviderModelDraft,
  type ProviderRemoteModel,
} from "./ProviderApi";
import {
  batchAddNotice,
  routingModelLabel,
  sortModelsDefaultFirst,
  type SkippedBatchModel,
} from "./ProviderPool";
import { useProviderPool } from "./ProviderUsePool";
import "./ModelConfigPane.css";
import { Button } from "antd";
import { RefreshCcw } from "lucide-react";

type ToastTone = "success" | "danger" | "warning";

type ConfirmKind =
  | "provider-toggle"
  | "provider-delete"
  | "model-toggle"
  | "model-delete"
  | "routing-save"
  | "routing-reset";

interface ConfirmState {
  kind: ConfirmKind;
  provider?: AiProviderRecord;
  model?: AiModelRecord;
  changes?: Record<string, string | null>;
  detail?: string;
}

interface ProviderDialogState {
  open: boolean;
  mode: "create" | "edit";
  initial: AiProviderRecord | null;
}

interface AddModelsState {
  open: boolean;
  provider: AiProviderRecord | null;
}

/**
 * 模型配置（settings-models）：服务商 → 模型两级模型池 + 基座模块路由，全部由 /api/v1/ai 真实接口驱动。
 * 页面只装配不判权：按钮按操作级能力位显隐（新建服务商 / 添加模型 = ai.model.create，编辑 / 启停 / 行内保存 /
 * 设为默认 / 模块路由 = ai.model.edit，删除 = ai.model.delete，探测 / 连通性测试 = ai.model.test，docs/PERMISSION-ACTIONS.md §2），
 * 影响可用性的写操作经二次确认后交给服务端裁决；停用服务商时其下模型一律不可用。
 * 默认模型与它所属的服务商在池里高亮（WHTEST-1229）：默认按模型类型（对话 / 向量）各一个，由服务端保证唯一。
 */
export function ModelConfigPane() {
  const { language } = useTheme();
  const copy = PROVIDER_COPY[language] ?? PROVIDER_COPY.zh;
  const { can } = useComposition();
  const caps = modelActionCaps(can);
  const {
    pool,
    routing,
    loading,
    refreshing,
    error,
    reload,
    applyRouting,
    providers,
    providersLoading,
    migration,
    dismissMigration,
  } = useProviderPool();

  const { items: toasts, push: pushToast, dismiss: dismissToast } = useToasts();
  const notify = useCallback(
    (tone: ToastTone, text: string) => {
      pushToast(text, tone);
    },
    [pushToast],
  );

  const models = pool?.items || [];
  const [results, setResults] = useState<Record<string, ModelTestResult>>({});
  const [testingModelId, setTestingModelId] = useState<string | null>(null);
  const [toolsTestingId, setToolsTestingId] = useState<string | null>(null);
  const [probingId, setProbingId] = useState<string | null>(null);
  const [batch, setBatch] = useState({ running: false, done: 0, total: 0 });
  const [expandedProviders, setExpandedProviders] = useState<
    ReadonlySet<string>
  >(new Set<string>());
  const [expandedRowId, setExpandedRowId] = useState<string | null>(null);
  const [savingModelId, setSavingModelId] = useState<string | null>(null);
  const [settingDefaultId, setSettingDefaultId] = useState<string | null>(null);
  const [rowErrors, setRowErrors] = useState<Record<string, string | null>>({});
  const [confirm, setConfirm] = useState<ConfirmState | null>(null);
  const [confirmBusy, setConfirmBusy] = useState(false);
  const [confirmError, setConfirmError] = useState<string | null>(null);
  const [dialog, setDialog] = useState<ProviderDialogState>({
    open: false,
    mode: "create",
    initial: null,
  });
  const [dialogSaving, setDialogSaving] = useState(false);
  const [dialogError, setDialogError] = useState<string | null>(null);
  const [addModels, setAddModels] = useState<AddModelsState>({
    open: false,
    provider: null,
  });
  const [addBusy, setAddBusy] = useState(false);
  const [addError, setAddError] = useState<string | null>(null);
  // WHTEST-1323: 服务商下批量删除模型（弹窗内勾选，逐条走既有删除接口，结果汇总提示）。
  const [batchDelete, setBatchDelete] = useState<{
    open: boolean;
    provider: AiProviderRecord | null;
  }>({ open: false, provider: null });
  const [batchDeleteBusy, setBatchDeleteBusy] = useState(false);
  const [batchDeleteError, setBatchDeleteError] = useState<string | null>(null);

  // WHTEST-1324: 进入模型配置页默认不展开供应商的模型列表——用户点开的卡片才展开。

  const groupsByProvider = useMemo(() => {
    const map = new Map<string, ModelGroup>();
    // WHTEST-1324: 组内默认模型排第一。
    groupModelsByProvider(models, providers, copy.unassignedProvider).forEach((group) => {
      map.set(group.providerId, { ...group, models: sortModelsDefaultFirst(group.models) });
    });
    return map;
  }, [models, providers, copy.unassignedProvider]);

  const knownProviderIds = useMemo(
    () => new Set(providers.map((item) => item.id)),
    [providers],
  );
  // 没有归属服务商的记录（旧数据，或服务商列表读取失败）单独成组：只读展示，不对其做写入。
  const orphans = useMemo(
    () =>
      models.filter(
        (model) => !model.providerId || !knownProviderIds.has(model.providerId),
      ),
    [models, knownProviderIds],
  );

  const expandedRows = useMemo(
    () => new Set<string>(expandedRowId ? [expandedRowId] : []),
    [expandedRowId],
  );

  const toggleProviderExpand = (providerId: string) => {
    setExpandedProviders((prev) => {
      const next = new Set(prev);
      if (next.has(providerId)) next.delete(providerId);
      else next.add(providerId);
      return next;
    });
  };

  const openCreateProvider = () => {
    setDialogError(null);
    setDialog({ open: true, mode: "create", initial: null });
  };

  /** 批量添加的结果提示：有跳过的条目时逐条列出模型 ID 与原因（警示色），不静默吞掉。 */
  const notifyBatchAdded = (created: number, skipped: SkippedBatchModel[]) => {
    const notice = batchAddNotice(created, skipped, copy);
    notify(notice.tone, notice.text);
  };

  /**
   * WHTEST-1324: 模型池还没有某个类型的默认模型时，批量添加进来的第一个（已启用）模型自动设为默认——
   * 与单模型保存路径的服务端自动默认口径一致；失败只提示，不阻断已完成的添加。
   */
  const ensureFirstModelDefault = async (
    providerId: string,
    created: AiModelRecord[],
  ) => {
    const isEmbedding = (model: AiModelRecord) =>
      model.modelType === "embedding";
    const firstOf = (type: "chat" | "embedding"): AiModelRecord | undefined =>
      created.find(
        (model) =>
          (type === "embedding" ? isEmbedding(model) : !isEmbedding(model)) &&
          model.enabled !== false &&
          Boolean(model.providerId),
      );
    for (const type of ["chat", "embedding"] as const) {
      const poolHasDefault = models.some(
        (model) =>
          (type === "embedding" ? isEmbedding(model) : !isEmbedding(model)) &&
          model.enabled &&
          model.isDefault,
      );
      if (poolHasDefault) continue;
      const first = firstOf(type);
      if (!first || first.isDefault || !first.providerId) continue;
      try {
        const updated = await setProviderModelDefault(providerId, first);
        if (updated.isDefault)
          notify("success", copy.toastFirstModelDefaulted(first.name));
      } catch (err) {
        notify("danger", providerErrorOf(err, language));
      }
    }
  };

  const openEditProvider = (provider: AiProviderRecord) => {
    setDialogError(null);
    setDialog({ open: true, mode: "edit", initial: provider });
  };

  const openAddModels = (provider: AiProviderRecord) => {
    setAddError(null);
    setAddModels({ open: true, provider });
  };

  /** 服务商预设给的批量默认值（上下文 / 档位）；models.dev 命中时逐模型覆盖（WHTEST-1015）。 */
  const presetDefaults = (
    providerKey: string,
  ): ProviderBatchDefaults | undefined => {
    const preset = PROVIDER_PRESETS.find((item) => item.key === providerKey);
    if (!preset) return undefined;
    return {
      contextWindow: preset.contextWindow,
      reasoningLevels: preset.levels,
      defaultReasoningLevel: preset.levels[0] || undefined,
    };
  };

  const fetchModelsForDraft = async (
    draft: ProviderDraft,
  ): Promise<ProviderRemoteModel[]> => {
    const list = draft.id
      ? await fetchProviderModels(draft.id)
      : await fetchDraftProviderModels(draft);
    return list.items;
  };

  /** 批量添加：默认值优先取 models.dev 推荐（WHTEST-1015），按默认值分组各发一次批量请求（服务端仍按上游 ID 去重）。 */
  const addModelsWithCatalogDefaults = async (
    providerId: string,
    providerKey: string,
    modelIds: string[],
  ) => {
    const { groups } = await resolveBatchGroups(
      modelIds,
      providerKey,
      presetDefaults(providerKey),
    );
    const merged: ProviderBatchResult = { created: [], skipped: [] };
    for (const group of groups) {
      const part = await addProviderModels(
        providerId,
        group.modelIds,
        group.defaults,
      );
      merged.created.push(...part.created);
      merged.skipped.push(...part.skipped);
    }
    return merged;
  };

  const submitProvider = async (
    draft: ProviderDraft,
    selectedModelIds: string[],
  ) => {
    setDialogSaving(true);
    setDialogError(null);
    try {
      if (dialog.mode === "edit" && dialog.initial) {
        const updated = await updateProvider(dialog.initial.id, draft);
        notify("success", copy.toastProviderUpdated(updated.name));
      } else {
        // 服务商与其下模型分两步落库：先建服务商（第一组模型随建），其余分组按 models.dev 默认值补齐。
        const { groups } = selectedModelIds.length
          ? await resolveBatchGroups(
              selectedModelIds,
              draft.providerKey,
              presetDefaults(draft.providerKey),
            )
          : { groups: [] };
        const first = groups[0];
        const result = await createProvider(
          draft,
          first ? first.modelIds : [],
          first ? first.defaults : undefined,
        );
        for (const group of groups.slice(1)) {
          const part = await addProviderModels(
            result.provider.id,
            group.modelIds,
            group.defaults,
          );
          result.created.push(...part.created);
          result.skipped.push(...part.skipped);
        }
        // WHTEST-1324: 模型池此前为空（或该类型还没有默认）时，第一个模型自动设为默认。
        if (result.created.length)
          await ensureFirstModelDefault(result.provider.id, result.created);
        notify("success", copy.toastProviderCreated(result.provider.name));
        // 顺手批量加的模型可能有被跳过的条目（同一服务商下已有的模型 ID）：说明是哪几个、为什么，不让用户以为全成功了。
        notifyBatchAdded(result.created.length, result.skipped);
      }
      setDialog((prev) => ({ ...prev, open: false }));
      reload();
    } catch (err) {
      setDialogError(providerErrorOf(err, language));
    } finally {
      setDialogSaving(false);
    }
  };

  const submitAddModels = async (
    provider: AiProviderRecord,
    modelIds: string[],
  ) => {
    if (modelIds.length === 0) return;
    setAddBusy(true);
    setAddError(null);
    try {
      const result = await addModelsWithCatalogDefaults(
        provider.id,
        provider.providerKey,
        modelIds,
      );
      // WHTEST-1324: 模型池此前为空（或该类型还没有默认）时，第一个模型自动设为默认。
      if (result.created.length)
        await ensureFirstModelDefault(provider.id, result.created);
      notifyBatchAdded(result.created.length, result.skipped);
      setAddModels((prev) => ({ ...prev, open: false }));
      setExpandedProviders((prev) => new Set([...prev, provider.id]));
      reload();
    } catch (err) {
      setAddError(providerErrorOf(err, language));
    } finally {
      setAddBusy(false);
    }
  };

  const runProviderProbe = async (provider: AiProviderRecord) => {
    setProbingId(provider.id);
    try {
      const result = await testProvider(provider.id);
      notify(
        result.ok ? "success" : "danger",
        result.message
          ? copy.toastProbe(result.message)
          : copy.probeOk(result.latencyMs || 0),
      );
      reload();
    } catch (err) {
      notify("danger", providerErrorOf(err, language));
    } finally {
      setProbingId(null);
    }
  };

  const runModelTest = async (model: AiModelRecord) => {
    setTestingModelId(model.id);
    try {
      const result = await testProviderModel(model.id);
      setResults((prev) => ({ ...prev, [model.id]: result }));
      notify(
        result.ok ? "success" : "danger",
        result.message || copy.modelTestFail,
      );
    } catch (err) {
      notify("danger", providerErrorOf(err, language));
    } finally {
      setTestingModelId(null);
    }
  };

  // 「测试工具调用」：带 1 个 dummy tool 的最小请求，结果（成功=网关支持 tools；
  // 400=上游响应体）经 toast 原样回显，不复用行内的连通性状态注记。
  const runModelToolsTest = async (model: AiModelRecord) => {
    setToolsTestingId(model.id);
    try {
      const result = await testProviderModelTools(model.id);
      notify(
        result.ok ? "success" : "danger",
        result.message || copy.modelTestFail,
      );
    } catch (err) {
      notify("danger", providerErrorOf(err, language));
    } finally {
      setToolsTestingId(null);
    }
  };

  const runAllTests = async () => {
    const targets = models.filter((model) => model.enabled);
    if (targets.length === 0) {
      notify("danger", copy.toastNoEnabledModels);
      return;
    }
    setBatch({ running: true, done: 0, total: targets.length });
    let failed = 0;
    for (const model of targets) {
      try {
        const result = await testProviderModel(model.id);
        setResults((prev) => ({ ...prev, [model.id]: result }));
        if (!result.ok) failed += 1;
      } catch (err) {
        failed += 1;
        setResults((prev) => ({
          ...prev,
          [model.id]: {
            ok: false,
            model: model.name,
            baseUrl: "",
            latencyMs: 0,
            message: providerErrorOf(err, language),
          },
        }));
      }
      setBatch((prev) => ({
        running: true,
        done: prev.done + 1,
        total: prev.total,
      }));
    }
    setBatch({ running: false, done: targets.length, total: targets.length });
    notify(
      failed ? "danger" : "success",
      copy.toastBatchTests(targets.length - failed, failed),
    );
  };

  const saveModelRow = async (
    model: AiModelRecord,
    draft: ProviderModelDraft,
  ) => {
    if (!model.providerId) return;
    setSavingModelId(model.id);
    setRowErrors((prev) => ({ ...prev, [model.id]: null }));
    try {
      const updated = await updateProviderModel(
        model.providerId,
        model.id,
        draft,
      );
      notify("success", copy.toastModelSaved(updated.name));
      setExpandedRowId(null);
      reload();
    } catch (err) {
      setRowErrors((prev) => ({
        ...prev,
        [model.id]: providerErrorOf(err, language),
      }));
    } finally {
      setSavingModelId(null);
    }
  };

  /**
   * 设为默认（WHTEST-1229）：一键、不经二次确认（可逆、不影响可用性）。默认位由服务端保证同类型唯一，
   * 写完重新拉取模型池与服务商列表——上一个默认的标记与两处高亮随同一次刷新一起更新。
   */
  const runSetDefault = async (model: AiModelRecord) => {
    if (!model.providerId) {
      notify("danger", copy.errProviderNotFound);
      return;
    }
    setSettingDefaultId(model.id);
    try {
      const updated = await setProviderModelDefault(model.providerId, model);
      // 服务端对已停用的模型不落默认位、也不报错：按返回记录的真实标记提示，不让用户以为切换成功。
      if (updated.isDefault)
        notify("success", copy.toastModelSetDefault(updated.name));
      else notify("danger", copy.toastModelSetDefaultFailed);
      reload();
    } catch (err) {
      notify("danger", providerErrorOf(err, language));
    } finally {
      setSettingDefaultId(null);
    }
  };

  const requestProviderToggle = (provider: AiProviderRecord) => {
    setConfirmError(null);
    setConfirm({ kind: "provider-toggle", provider });
  };

  const requestProviderDelete = (provider: AiProviderRecord) => {
    setConfirmError(null);
    setConfirm({ kind: "provider-delete", provider });
  };

  const requestModelToggle = (model: AiModelRecord, _enabled: boolean) => {
    setConfirmError(null);
    setConfirm({ kind: "model-toggle", model });
  };

  const requestModelDelete = (model: AiModelRecord) => {
    setConfirmError(null);
    setConfirm({ kind: "model-delete", model });
  };

  const requestRoutingSave = (changes: Record<string, string | null>) => {
    if (!routing) return;
    const detail = Object.entries(changes)
      .map(([moduleKey, value]) => {
        const row = routing.items.find((item) => item.module === moduleKey);
        // 路由值是模型名或记录 ID（同名模型并存时）：确认文案里一律显示模型名。
        return (
          (row ? row.name : moduleKey) +
          " → " +
          (value ? routingModelLabel(value, models) : "-")
        );
      })
      .join("\n");
    setConfirmError(null);
    setConfirm({ kind: "routing-save", changes, detail });
  };

  const requestRoutingReset = () => {
    if (!routing) return;
    const detail = routing.items
      .filter((row) => row.selectedModel)
      .map((row) => row.name + " → -")
      .join("\n");
    setConfirmError(null);
    setConfirm({ kind: "routing-reset", detail });
  };

  const requestBatchModelDelete = (provider: AiProviderRecord) => {
    setBatchDeleteError(null);
    setBatchDelete({ open: true, provider });
  };

  const runBatchModelDelete = async (selected: AiModelRecord[]) => {
    if (selected.length === 0) return;
    setBatchDeleteBusy(true);
    setBatchDeleteError(null);
    let deleted = 0;
    const failures: string[] = [];
    for (const model of selected) {
      try {
        const result = await deleteProviderModel(model.id);
        deleted += 1;
        setResults((prev) => {
          const next = { ...prev };
          delete next[model.id];
          return next;
        });
        if (expandedRowId === model.id) setExpandedRowId(null);
        if (result.wasDefault && result.promotedDefaultModel) {
          notify("success", deletedModelText(result));
        }
      } catch (err) {
        failures.push(
          "".concat(model.name, "：", providerErrorOf(err, language)),
        );
      }
    }
    setBatchDeleteBusy(false);
    reload();
    if (failures.length) {
      setBatchDeleteError(
        copy.batchDeletePartial(deleted, failures.join("；")),
      );
      return;
    }
    notify("success", copy.toastModelsDeleted(deleted));
    setBatchDelete((prev) => ({ ...prev, open: false }));
  };

  const deletedModelText = (result: DeleteModelResult): string => {
    const base = copy.toastModelDeleted(result.name);
    if (!result.wasDefault || !result.promotedDefaultModel) return base;
    return base + " · " + result.promotedDefaultModel;
  };

  const runConfirm = async () => {
    if (!confirm) return;
    setConfirmBusy(true);
    setConfirmError(null);
    try {
      if (confirm.kind === "provider-toggle" && confirm.provider) {
        const provider = confirm.provider;
        const updated = await setProviderEnabled(provider, !provider.enabled);
        notify(
          "success",
          copy.toastProviderToggled(updated.name, updated.enabled),
        );
        reload();
      } else if (confirm.kind === "provider-delete" && confirm.provider) {
        const provider = confirm.provider;
        await deleteProvider(provider.id);
        notify("success", copy.toastProviderDeleted(provider.name));
        reload();
      } else if (confirm.kind === "model-toggle" && confirm.model) {
        const model = confirm.model;
        if (!model.providerId) {
          setConfirmError(copy.errProviderNotFound);
          return;
        }
        const updated = await setProviderModelEnabled(
          model.providerId,
          model,
          !model.enabled,
        );
        notify(
          "success",
          copy.toastModelToggled(updated.name, updated.enabled),
        );
        reload();
      } else if (confirm.kind === "model-delete" && confirm.model) {
        const model = confirm.model;
        const result = await deleteProviderModel(model.id);
        notify("success", deletedModelText(result));
        setResults((prev) => {
          const next = { ...prev };
          delete next[model.id];
          return next;
        });
        if (expandedRowId === model.id) setExpandedRowId(null);
        reload();
      } else if (confirm.kind === "routing-save" && confirm.changes) {
        const snapshot = await saveModuleRouting(confirm.changes);
        applyRouting(snapshot);
        notify("success", localizedModuleRoutingSummary(snapshot.independentCount, snapshot.inheritedCount, language));
      } else if (confirm.kind === "routing-reset" && routing) {
        const all: Record<string, string | null> = {};
        routing.items.forEach((row) => {
          all[row.module] = null;
        });
        const snapshot = await saveModuleRouting(all);
        applyRouting(snapshot);
        notify("success", localizedModuleRoutingSummary(snapshot.independentCount, snapshot.inheritedCount, language));
      }
      setConfirm(null);
    } catch (err) {
      setConfirmError(providerErrorOf(err, language));
    } finally {
      setConfirmBusy(false);
    }
  };

  const confirmTone = (): "primary" | "danger" => {
    if (!confirm) return "primary";
    if (confirm.kind === "provider-delete" || confirm.kind === "model-delete")
      return "danger";
    if (confirm.kind === "routing-reset") return "danger";
    if (confirm.kind === "provider-toggle")
      return confirm.provider?.enabled ? "danger" : "primary";
    if (confirm.kind === "model-toggle")
      return confirm.model?.enabled ? "danger" : "primary";
    return "primary";
  };

  const confirmTitle = (): string => {
    if (!confirm) return "";
    if (confirm.kind === "provider-delete") return copy.deleteProviderTitle;
    if (confirm.kind === "provider-toggle")
      return copy.toggleProviderTitle(!confirm.provider?.enabled);
    if (confirm.kind === "model-delete") return copy.deleteModelTitle;
    if (confirm.kind === "model-toggle")
      return copy.toggleModelTitle(!confirm.model?.enabled);
    if (confirm.kind === "routing-save") return copy.routingSaveTitle;
    if (confirm.kind === "routing-reset") return copy.routingResetTitle;
    return copy.save;
  };

  const confirmDescription = (): string => {
    if (!confirm) return "";
    if (confirm.kind === "provider-delete" && confirm.provider) {
      return copy.deleteProviderBody(
        confirm.provider.name,
        confirm.provider.modelCount || 0,
      );
    }
    if (confirm.kind === "provider-toggle" && confirm.provider) {
      return copy.toggleProviderBody(
        confirm.provider.name,
        !confirm.provider.enabled,
      );
    }
    if (confirm.kind === "model-delete" && confirm.model)
      return copy.deleteModelBody(confirm.model.name);
    if (confirm.kind === "model-toggle" && confirm.model) {
      return copy.toggleModelBody(confirm.model.name, !confirm.model.enabled);
    }
    if (confirm.kind === "routing-save") return copy.routingSaveBody;
    if (confirm.kind === "routing-reset") return copy.routingResetBody;
    return copy.save;
  };

  const confirmLabel = (): string => {
    if (!confirm) return copy.save;
    if (confirm.kind === "provider-delete" || confirm.kind === "model-delete")
      return copy.confirmDelete;
    if (confirm.kind === "provider-toggle")
      return confirm.provider?.enabled
        ? copy.confirmDisable
        : copy.confirmEnable;
    if (confirm.kind === "model-toggle")
      return confirm.model?.enabled ? copy.confirmDisable : copy.confirmEnable;
    return copy.save;
  };

  const showPoolSkeleton =
    (loading && !pool) || (providersLoading && providers.length === 0);
  const poolError = error;

  return (
    <div className="page mcfg" data-page="settings-models">
      <header className="page-head">
        <div>
          <h1 className="page-title">{copy.pageTitle}</h1>
        </div>
        <div className="page-actions">
          <Button onClick={reload} disabled={refreshing || loading}>
            <RefreshCcw size={15} />
            {refreshing ? copy.refreshing : copy.refresh}
          </Button>
          {caps.canTest ? (
            <Button
              onClick={() => void runAllTests()}
              disabled={batch.running || loading || models.length === 0}
            >
              <ModelConfigPlayIcon />
              {batch.running
                ? copy.batchRunning(batch.done, batch.total)
                : copy.batchTest}
            </Button>
          ) : null}
          {caps.canCreate ? (
            <Button
              data-onboarding="model-header-new-provider"
              onClick={openCreateProvider}
              type="primary"
            >
              <ModelConfigPlusIcon />
              {copy.newProvider}
            </Button>
          ) : null}
        </div>
      </header>

      {migration ? (
        <div className="callout mcfg-feedback flex align-center" role="status">
          <span>
            {copy.migrationTitle(migration.providers, migration.models)}
            {migration.warnings && migration.warnings.length
              ? " · " + copy.migrationWarnings(migration.warnings)
              : ""}
          </span>
          <Button
            className="btn btn-sm btn-ghost"
            htmlType="button"
            onClick={dismissMigration}
            type="text"
            size="small"
          >
            {copy.dismiss}
          </Button>
        </div>
      ) : null}

      {poolError && models.length > 0 ? (
        <ModelConfigBanner tone="danger" text={poolError} onRetry={reload} />
      ) : null}

      <section className="panel mcfg-pool">
        <div className="panel-header">
          <span className="panel-title">
            {copy.poolTitle}
            <span className="panel-badge">
              {pool
                ? copy.poolCount(providers.length) +
                  " · " +
                  copy.modelCount(models.length)
                : copy.poolLoading}
            </span>
          </span>
        </div>
        <div className="panel-body">
          {showPoolSkeleton ? (
            <ModelConfigGridSkeleton cards={2} />
          ) : error && !pool ? (
            <ModelConfigErrorState message={error} onRetry={reload} />
          ) : providers.length === 0 && models.length === 0 ? (
            <ModelConfigEmptyPool
              title={copy.emptyTitle}
              desc={copy.emptyDesc}
              actionLabel={copy.newProvider}
              canCreate={caps.canCreate}
              onCreate={openCreateProvider}
            />
          ) : (
            <div className="mcfg-pvdr-list">
              {providers.map((provider) => (
                <ProviderCard
                  key={provider.id}
                  provider={provider}
                  group={
                    groupsByProvider.get(provider.id) || {
                      providerId: provider.id,
                      providerName: provider.name,
                      models: [],
                    }
                  }
                  allModels={models}
                  canCreate={caps.canCreate}
                  canEdit={caps.canEdit}
                  canDelete={caps.canDelete}
                  canTest={caps.canTest}
                  expanded={expandedProviders.has(provider.id)}
                  probing={probingId === provider.id}
                  toggling={
                    confirmBusy && confirm?.provider?.id === provider.id
                  }
                  expandedRows={expandedRows}
                  testingModelId={testingModelId}
                  toolsTestingId={toolsTestingId}
                  savingModelId={savingModelId}
                  rowErrors={rowErrors}
                  results={results}
                  settingDefaultId={settingDefaultId}
                  onSetDefault={(model) => void runSetDefault(model)}
                  onToggleExpand={() => toggleProviderExpand(provider.id)}
                  onProbe={(target) => void runProviderProbe(target)}
                  onEdit={openEditProvider}
                  onDelete={requestProviderDelete}
                  onToggleEnabled={requestProviderToggle}
                  onAddModel={openAddModels}
                  onBatchDelete={requestBatchModelDelete}
                  onToggleRow={(modelId) =>
                    setExpandedRowId((prev) =>
                      prev === modelId ? null : modelId,
                    )
                  }
                  onTestModel={(model) => void runModelTest(model)}
                  onTestModelTools={(model) => void runModelToolsTest(model)}
                  onToggleModel={requestModelToggle}
                  onDeleteModel={requestModelDelete}
                  onSaveModel={(model, draft) =>
                    void saveModelRow(model, draft)
                  }
                />
              ))}

              {orphans.length ? (
                <article className="mcfg-pvdr is-off mcfg-pvdr--orphan">
                  <div className="mcfg-pvdr-head">
                    <span className="mcfg-pvdr-name">
                      {copy.unassignedProvider}
                    </span>
                    <div className="mcfg-pvdr-facts">
                      <span className="panel-badge">
                        {copy.modelCount(orphans.length)}
                      </span>
                    </div>
                  </div>
                  <p className="mcfg-pvdr-offline">{copy.unassignedHint}</p>
                  <div className="mcfg-pvdr-body">
                    <div className="mcfg-rows">
                      {orphans.map((model) => (
                        <ProviderModelRowLite
                          key={model.id}
                          model={model}
                          copy={copy}
                          testing={testingModelId === model.id}
                          result={results[model.id]}
                          canTest={caps.canTest}
                          onTest={(target) => void runModelTest(target)}
                        />
                      ))}
                    </div>
                  </div>
                </article>
              ) : null}
            </div>
          )}
        </div>
      </section>

      {loading && !routing ? (
        <section className="panel">
          <ModelConfigTableSkeleton rows={6} />
        </section>
      ) : routing ? (
        <ModelConfigRoutingPanel
          routing={routing}
          models={models}
          canEdit={caps.canEdit}
          saving={
            confirmBusy &&
            (confirm?.kind === "routing-save" ||
              confirm?.kind === "routing-reset")
          }
          onSave={requestRoutingSave}
          onReset={requestRoutingReset}
        />
      ) : error ? (
        <section className="panel">
          <ModelConfigErrorState message={error} onRetry={reload} />
        </section>
      ) : null}

      <Slot id="settings.section" contextData={{ scope: "models" }} />

      <ProviderDialog
        open={dialog.open}
        mode={dialog.mode}
        initial={dialog.initial}
        saving={dialogSaving}
        error={dialogError}
        onFetchModels={fetchModelsForDraft}
        onSubmit={(draft, selectedModelIds) =>
          void submitProvider(draft, selectedModelIds)
        }
        onClose={() => {
          if (dialogSaving) return;
          setDialog((prev) => ({ ...prev, open: false }));
          setDialogError(null);
        }}
      />

      <ProviderAddModelsDialog
        open={addModels.open}
        provider={addModels.provider}
        busy={addBusy}
        error={addError}
        onFetchModels={async (provider) =>
          (await fetchProviderModels(provider.id)).items
        }
        onSubmit={(provider, modelIds) =>
          void submitAddModels(provider, modelIds)
        }
        onClose={() => {
          if (addBusy) return;
          setAddModels((prev) => ({ ...prev, open: false }));
          setAddError(null);
        }}
      />

      <ModelConfigConfirmDialog
        open={Boolean(confirm)}
        title={confirmTitle()}
        description={confirmDescription()}
        detail={confirm?.detail}
        confirmLabel={confirmLabel()}
        tone={confirmTone()}
        busy={confirmBusy}
        error={confirmError}
        onConfirm={() => void runConfirm()}
        onClose={() => {
          if (confirmBusy) return;
          setConfirm(null);
          setConfirmError(null);
        }}
      />

      <ProviderBatchDeleteDialog
        open={batchDelete.open}
        provider={batchDelete.provider}
        models={
          batchDelete.provider
            ? (groupsByProvider.get(batchDelete.provider.id)?.models ?? [])
            : []
        }
        busy={batchDeleteBusy}
        error={batchDeleteError}
        onConfirm={(selected) => void runBatchModelDelete(selected)}
        onClose={() => {
          if (batchDeleteBusy) return;
          setBatchDelete((prev) => ({ ...prev, open: false }));
          setBatchDeleteError(null);
        }}
      />

      <ToastHost items={toasts} onDismiss={dismissToast} />
    </div>
  );
}

interface ProviderModelRowLiteProps {
  model: AiModelRecord;
  copy: (typeof PROVIDER_COPY)["zh"];
  testing: boolean;
  result?: ModelTestResult;
  /** ai.model.test：连通性测试只对持有者渲染。 */
  canTest: boolean;
  onTest: (model: AiModelRecord) => void;
}

/** 未归属服务商的历史记录：只读展示 + 连通性测试（无法归属时不提供写操作）。 */
function ProviderModelRowLite({
  model,
  copy,
  testing,
  result,
  canTest,
  onTest,
}: ProviderModelRowLiteProps) {
  const tags: string[] = [
    model.modelType === "embedding" ? copy.embeddingTag : copy.chatTag,
  ];
  if (model.contextWindow)
    tags.push(copy.modelSummaryContext(model.contextWindow));
  const statusText = result
    ? result.ok
      ? copy.modelTestOk(result.latencyMs)
      : copy.modelTestFail
    : copy.modelNotTested;
  return (
    <div
      className={
        model.isDefault ? "mcfg-row is-off is-default" : "mcfg-row is-off"
      }
      data-model-id={model.id}
      data-model-name={model.name}
      data-default={model.isDefault ? "true" : undefined}
    >
      <div className="mcfg-row-head">
        <span className="mcfg-row-toggle is-static">
          <span className="mcfg-row-name">{model.name}</span>
          <span className="mcfg-row-id mono-sm">{model.modelId}</span>
        </span>
        <div className="mcfg-row-tags">
          {model.isDefault ? (
            <span className="tag mcfg-default-tag">{copy.defaultTag}</span>
          ) : null}
          {tags.map((tag) => (
            <span className="tag" key={tag}>
              {tag}
            </span>
          ))}
        </div>
        <div className="mcfg-row-actions">
          <span
            className={
              result
                ? result.ok
                  ? "mcfg-test-note mcfg-test-ok"
                  : "mcfg-test-note mcfg-test-fail"
                : "mcfg-test-note mcfg-test-idle"
            }
            role="status"
          >
            {statusText}
          </span>
          {canTest ? (
            <Button
              type="text"
              size="small"
              htmlType="button"
              className="btn btn-sm"
              onClick={() => onTest(model)}
              disabled={testing}
            >
              <ModelConfigPlayIcon />
              {testing ? copy.testingModel : copy.testModel}
            </Button>
          ) : null}
        </div>
      </div>
    </div>
  );
}
