import React, { useState, useCallback, useEffect, useMemo, useRef } from "react";
import {
  App as AntdApp,
  Button,
  Select,
  Alert,
  Space,
  Checkbox,
  Typography,
} from "antd";
import {
  PlusOutlined,
  DownloadOutlined,
  UploadOutlined,
  ThunderboltOutlined,
  SyncOutlined,
  ApiOutlined,
} from "@ant-design/icons";
import { AppSearch, ConfirmDialog, EmptyData } from '../../components';
import { useHost } from '../../hooks/useHost';
import { usePluginModalMask } from '../../hooks/usePluginModalMask';
import {
  useCaseList,
  batchReview,
  batchDelete,
  deleteCase,
  deleteModule,
} from './hooks/useCases';
import {
  read,
  downloadFile,
  resolveError,
  requirementsAvailable,
  fetchRequirementsByIds,
  resetRequirementCoords,
  uiAutomationAvailable,
  navigateToPlugin,
  prepare,
  UI_AUTOMATION_PLUGIN_ID,
} from '../../api';
import { CaseTree } from './components/CaseTree';
import {
  ModuleDirectoryDialog,
  type ModulePromptRequest,
  type ModulePromptResult,
} from './components/ModuleDialogs';
import { CaseTable } from "./components/CaseTable";
import { CaseEditor } from "./components/CaseEditor";
import { ReviewModal } from "./components/ReviewModal";
import { ImportModal } from "./components/ImportModal";
import { AiGenerate } from "./components/AiGenerate";
import { CaseStatsBar } from "./components/CaseStatsBar";
import type {
  TestCase,
  RequirementCandidate,
  TreeReqIndexNode,
} from '../../types';
import { buildModuleDirTree, flattenModulePaths, subtreeCaseCount } from './utils/moduleTree';
interface SyncRequest {
  candidates: RequirementCandidate[];
}

/** 更新用例确认框的范围分组（WHTEST-2415）：需求点按「文档 → 模块」挂回层级展示，
 * 不再平铺。入参即左树顺序，分组保持首次出现的顺序；模块键带上文档 id 防跨文档重名。 */
interface SyncScopeModuleGroup {
  id: string;
  name: string;
  nodes: TreeReqIndexNode[];
}

interface SyncScopeDocGroup {
  id: string;
  name: string;
  modules: SyncScopeModuleGroup[];
}

function groupSyncScope(nodes: TreeReqIndexNode[]): SyncScopeDocGroup[] {
  const docs: SyncScopeDocGroup[] = [];
  const docById = new Map<string, SyncScopeDocGroup>();
  const modByKey = new Map<string, SyncScopeModuleGroup>();
  for (const node of nodes) {
    let doc = docById.get(node.documentId);
    if (!doc) {
      doc = { id: node.documentId, name: node.documentName, modules: [] };
      docById.set(doc.id, doc);
      docs.push(doc);
    }
    const modKey = `${node.documentId}/${node.moduleId}`;
    let mod = modByKey.get(modKey);
    if (!mod) {
      mod = { id: modKey, name: node.moduleName, nodes: [] };
      modByKey.set(modKey, mod);
      doc.modules.push(mod);
    }
    mod.nodes.push(node);
  }
  return docs;
}

/** host.navigate 的参数值限 200 字符（冻结契约）：单次跳转按此容量携带用例 id。 */
const UIAUTO_HANDOFF_PARAM_CHARS = 200;

type Host = ReturnType<typeof useHost>;

/** Page body runs inside `<AntdApp>` so `useApp()` provides the live message / modal instances. */
export function TestCasesPage({ host }: { host: Host }) {
  const { t, lang, surface, versionId, versionName, versionNames, canWrite } = host;
  const cases = useCaseList(lang, t, versionId, surface === "page", host.scopePref);

  // Modal states
  const [editorOpen, setEditorOpen] = useState(false);
  const [editorCase, setEditorCase] = useState<TestCase | null>(null);
  const [reviewOpen, setReviewOpen] = useState(false);
  const [reviewCaseItem, setReviewCaseItem] = useState<TestCase | null>(null);
  const [importOpen, setImportOpen] = useState(false);
  const [aiGenOpen, setAiGenOpen] = useState(false);
  const [syncRequest, setSyncRequest] = useState<SyncRequest | null>(null);
  const [aiReady, setAiReady] = useState(false);
  // 「生成UI自动化」：UI 自动化插件在位时勾选用例可带参跳转过去预填其 AI 生成（闭环）。
  const [uiAutoReady, setUiAutoReady] = useState(false);
  // 确认框状态：单条删除 / 批量删除（勾选确认）/ 需求同步范围确认。declarative 持有目标，
  // 关闭动作只清状态；提交中的错误处置与原 modal.confirm 相同（调用方 Toast）。
  const [deleteTarget, setDeleteTarget] = useState<TestCase | null>(null);
  const [batchDeleteOpen, setBatchDeleteOpen] = useState(false);
  const [batchDeleteAck, setBatchDeleteAck] = useState(false);
  const [syncConfirmNodes, setSyncConfirmNodes] = useState<TreeReqIndexNode[] | null>(null);
  /** 确认框打开时探测到的在途任务：sameSet = 在跑的正是这批需求（禁用开始按钮防顶行）。 */
  const [syncBusy, setSyncBusy] = useState<{ sameSet: boolean } | null>(null);
  // Module directory dialogs (the 未关联需求 layer of the combined left tree).
  const [modulePrompt, setModulePrompt] = useState<ModulePromptRequest | null>(null);
  const [deleteModuleTarget, setDeleteModuleTarget] = useState<string | null>(null);
  const { message } = AntdApp.useApp();

  // Any visible antd Modal (AppDialog or App.confirm) also asks the host to mask the shell outside the iframe.
  usePluginModalMask(host.ready && surface === "page");

  useEffect(() => {
    if (host.ready && surface === "page") {
      void requirementsAvailable().then(setAiReady);
      void uiAutomationAvailable().then(setUiAutoReady);
    }
  }, [host.ready, surface]);

  // 重新进入页面时丢弃需求坐标缓存（WHTEST-2228）：缓存在模块级存活，页面打开期间需求
  // 侧的变更（页面编辑 / 文档重解析不经对话工具）不派发 host.dataChanged，旧坐标与旧标记
  // 会一直盖住树上最新的「新增 / 修改」。挂载重置后本次挂载的列表加载会全量重解析实时值。
  useEffect(() => {
    if (!host.ready || surface !== "page") return;
    resetRequirementCoords();
    // Only on mount: a later dataChanged already resets the cache through its own subscription.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [host.ready, surface]);

  /* --- Host deep links (host.navigate → host.context.navigation): Requirements Management
   * jumps here with `caseId` (open that case's editor — the row is not necessarily on the
   * current filtered/paged list, so the read is by id) or `reqId` (filter the list to that
   * requirement's cases). Each distinct target is consumed once per arrival. --- */
  const navigation = host.navigation;
  const navTokenRef = useRef("");
  useEffect(() => {
    if (!host.ready || surface !== "page" || !navigation) return;
    const caseId = typeof navigation.caseId === "string" ? navigation.caseId.trim() : "";
    const reqId = typeof navigation.reqId === "string" ? navigation.reqId.trim() : "";
    if (!caseId && !reqId) return;
    const token = caseId + "|" + reqId;
    if (navTokenRef.current === token) return;
    navTokenRef.current = token;
    if (caseId) {
      void (async () => {
        try {
          const res = (await read("cases/get", { id: caseId })) as { item?: TestCase };
          const item = res?.item;
          if (!item?.id) throw new Error(t.errorCodes.not_found);
          setEditorCase(item);
          setEditorOpen(true);
        } catch (e) {
          message.error(resolveError(e, t.errorCodes, lang));
        }
      })();
    } else {
      cases.selectRequirements([reqId]);
    }
  }, [navigation, host.ready, surface, cases.selectRequirements, message, t, lang]);

  // AI 对话工具改了需求后的静默刷新（host.dataChanged 弱通知，at-most-once）：宿主经桥把
  // 事件推到这里；先丢掉需求坐标缓存（changeTag / 归档态 / 文档模块归属都可能是旧值）
  // 再重拉列表与树，不打扰（不弹消息）。快照变更标记仍以需求侧的显式互操作通知为准。
  useEffect(() => {
    return host.onDataChanged(() => {
      resetRequirementCoords();
      cases.refresh();
    });
  }, [host.onDataChanged, cases.refresh]);

  // The host top bar owns the version scope: all versions or only the selected version.
  const allScope = host.scopePref !== "current" || !versionId;
  const modulePaths = useMemo(
    () => flattenModulePaths(buildModuleDirTree(cases.moduleTree?.modules, lang)),
    [cases.moduleTree, lang],
  );

  const openCreateModule = useCallback((parent: string) => {
    setModulePrompt({ kind: 'create', parent });
  }, []);

  const openRenameModule = useCallback((path: string) => {
    const idx = path.lastIndexOf(' / ');
    const parent = idx >= 0 ? path.slice(0, idx) : '';
    const leaf = idx >= 0 ? path.slice(idx + 3) : path;
    setModulePrompt({ kind: 'rename', target: path, parent, leaf });
  }, []);

  const handleModuleDone = useCallback((result: ModulePromptResult) => {
    const filter = cases.moduleFilter;
    if (
      result.kind === 'rename' &&
      result.from &&
      filter?.kind === 'subtree' &&
      (filter.path === result.from || filter.path.startsWith(`${result.from} / `))
    ) {
      cases.selectModule({
        kind: 'subtree',
        path: result.path + filter.path.slice(result.from.length),
      });
      return;
    }
    cases.refresh();
  }, [cases]);

  const moduleDeleteCount = deleteModuleTarget
    ? subtreeCaseCount(cases.moduleTree?.modules, deleteModuleTarget)
    : 0;

  const confirmDeleteModule = useCallback(async () => {
    const target = deleteModuleTarget;
    if (!target) return;
    try {
      const res = await deleteModule(target, allScope);
      message.success(t.deletedModuleOk(res.removedCases));
      const filter = cases.moduleFilter;
      if (
        filter?.kind === 'subtree' &&
        (filter.path === target || filter.path.startsWith(`${target} / `))
      ) {
        cases.selectModule(null);
      } else {
        cases.refresh();
      }
    } catch (e) {
      message.error(resolveError(e, t.errorCodes, lang));
    }
  }, [deleteModuleTarget, allScope, cases, message, t, lang]);
  // The version column belongs to the all-versions scope only (matches the worker's versionId rows).
  const showVersion = allScope;

  useEffect(() => {
    document.title =
      lang === "zh" ? "测试用例 · WHartTest" : "Test Cases · WHartTest";
  }, [lang]);

  const handleNew = () => {
    setEditorCase(null);
    setEditorOpen(true);
  };
  const handleEdit = useCallback((item: TestCase) => {
    setEditorCase(item);
    setEditorOpen(true);
  }, []);
  const handleReview = useCallback((item: TestCase) => {
    setReviewCaseItem(item);
    setReviewOpen(true);
  }, []);

  const handleDelete = useCallback((item: TestCase) => {
    setDeleteTarget(item);
  }, []);

  /** 「生成UI自动化」：把勾选的用例 id 经 host.navigate 带参跳到 UI 自动化插件，
   * 那边打开 AI 生成弹窗并预选（用例内容由对端按 id 经 cases.get@1 自取，不进 URL）。
   * 勾选不限量：超出的部分按参数契约容量（200 字符）带上前缀，其余在对端弹窗里继续勾选。 */
  const handleGenerateUiAuto = useCallback(() => {
    const ids = Array.from(cases.selectedIds);
    if (!ids.length) return;
    let carried = ids;
    while (carried.length > 1 && carried.join(",").length > UIAUTO_HANDOFF_PARAM_CHARS) {
      carried = carried.slice(0, -1);
    }
    if (carried.length < ids.length) {
      message.info(t.uiAutoPartial(String(carried.length), String(ids.length)));
    }
    void navigateToPlugin(UI_AUTOMATION_PLUGIN_ID, {
      source: "tc",
      caseIds: carried.join(","),
    });
  }, [cases.selectedIds, message, t]);

  const confirmDelete = useCallback(async () => {
    const item = deleteTarget;
    if (!item) return;
    try {
      await deleteCase(item.id);
      message.success(t.deletedOk);
      cases.refresh();
    } catch (e) {
      message.error(resolveError(e, t.errorCodes, lang));
    }
  }, [deleteTarget, t, lang, message, cases]);

  const handleBatchApprove = async () => {
    const ids = Array.from(cases.selectedIds).filter((id) => {
      const item = cases.items.find((it) => it.id === id);
      return item && item.status === "pending";
    });
    if (!ids.length) {
      message.info(t.batchNothingApprovable);
      return;
    }
    try {
      const res = await batchReview(ids, "approve");
      message.success(t.batchApprovedOk(String(ids.length - res.skipped)));
      cases.clearSelection();
      cases.refresh();
    } catch (e) {
      message.error(resolveError(e, t.errorCodes, lang));
    }
  };

  const handleBatchReject = async () => {
    const ids = Array.from(cases.selectedIds).filter((id) => {
      const item = cases.items.find((it) => it.id === id);
      return item && item.status === "pending";
    });
    if (!ids.length) {
      message.info(t.batchNothingRejectable);
      return;
    }
    try {
      const res = await batchReview(ids, "reject");
      message.success(t.batchRejectedOk(String(ids.length - res.skipped)));
      cases.clearSelection();
      cases.refresh();
    } catch (e) {
      message.error(resolveError(e, t.errorCodes, lang));
    }
  };

  const handleBatchDelete = () => {
    if (!cases.selectedIds.size) return;
    setBatchDeleteAck(false);
    setBatchDeleteOpen(true);
  };

  const confirmBatchDelete = async () => {
    const ids = Array.from(cases.selectedIds);
    if (!ids.length || !batchDeleteAck) return;
    try {
      const res = await batchDelete(ids);
      message.success(t.batchDeletedOk(String(res.deleted), String(res.skipped)));
      cases.clearSelection();
      cases.refresh();
    } catch (e) {
      message.error(resolveError(e, t.errorCodes, lang));
    }
  };

  const handleExport = async () => {
    try {
      // Export answers the same filters the list query sends, so the downloaded file matches
      // what the page shows.
      const params: Record<string, unknown> = {};
      if (cases.keyword.trim()) params.keyword = cases.keyword.trim();
      if (cases.priorities.length) params.priorities = cases.priorities;
      if (cases.statuses.length) params.statuses = cases.statuses;
      if (cases.requirementIds.length) params.requirementIds = cases.requirementIds;
      if (cases.moduleFilter?.kind === 'subtree') params.moduleSubtree = cases.moduleFilter.path;
      if (cases.moduleFilter?.kind === 'unclassified') params.unclassified = true;
      if (!allScope && versionName) params.versionName = versionName;
      const res = (await read("exports/cases", params)) as {
        filename?: string;
        mimeType?: string;
        contentBase64?: string;
      };
      if (res?.contentBase64) {
        await downloadFile(
          res.filename || "test-cases.xlsx",
          res.mimeType ||
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
          res.contentBase64,
        );
        message.success(t.exportedOk);
      }
    } catch (e) {
      message.error(resolveError(e, t.errorCodes, lang));
    }
  };

  /** Update Cases: collect every requirement the left tree marks as needing rework — the change
   * notice carried on linked cases (`change`) or the Requirements plugin's revision tag
   * (`changeTag`, which also flags points no case links yet, the only signal a newly added point
   * has) — confirm the scope (the requirement points themselves, not just a count), then hand
   * their latest content (with the change reason) to an AI job that reworks their test cases.
   * Reads the page's own seeded tree, so the scope is exactly the rows the user sees tagged. */
  const handleSyncChanged = useCallback(() => {
    const changed: TreeReqIndexNode[] = [];
    const seen = new Set<string>();
    for (const doc of cases.tree) {
      for (const mod of doc.modules) {
        for (const node of mod.requirements) {
          if (seen.has(node.requirementId)) continue;
          const tagged = node.changeTag === "new" || node.changeTag === "modified";
          if (node.change !== "changed" && !tagged) continue;
          seen.add(node.requirementId);
          changed.push({
            id: node.requirementId,
            code: node.code,
            title: node.title,
            documentId: doc.documentId,
            documentName: doc.documentName,
            moduleId: mod.moduleId,
            moduleName: mod.moduleName,
            count: node.caseCount,
            change: node.change,
            ...(node.changeReason ? { changeReason: node.changeReason } : {}),
            ...(node.changeTag ? { changeTag: node.changeTag } : {}),
          });
        }
      }
    }
    if (!changed.length) {
      message.info(t.syncNoChanges);
      return;
    }
    setSyncConfirmNodes(changed);
    // 后台有任务在途时确认框要有感知（否则看起来和没有任务一样）：读当前版本的任务行——
    // 在跑且正是这批需求就禁用「开始更新」（防顶行），在跑别的批则提示将替换在途任务。
    void (async () => {
      try {
        const res = await prepare("ai/job-get", { summary: true, driver: "server" });
        const job = (res as { job?: { status?: string; requirements?: Array<{ id?: string }> } | null })
          ?.job ?? null;
        if (!job || (job.status !== "running" && job.status !== "pending")) {
          setSyncBusy(null);
          return;
        }
        const jobIds = new Set((job.requirements ?? []).map((r) => String(r.id)));
        const sameSet = changed.length === jobIds.size && changed.every((n) => jobIds.has(n.id));
        setSyncBusy({ sameSet });
      } catch {
        setSyncBusy(null);
      }
    })();
  }, [cases.tree, t, message]);

  /** 同步范围确认后的动作：取最新需求内容（带变更原因）交给 AI 任务重做用例。 */
  const confirmSyncChanged = useCallback(async () => {
    const changed = syncConfirmNodes ?? [];
    try {
      const nodesById = new Map(changed.map((node) => [node.id, node]));
      const candidates = await fetchRequirementsByIds(
        changed.map((node) => node.id),
      );
      if (!candidates.length) {
        message.warning(t.syncNoChanges);
        return;
      }
      const prepared = candidates.map((item) => {
        const node = nodesById.get(item.id);
        const isNew = node?.changeTag === "new";
        // The prompt quotes this as the change note; a requirement notified without one still
        // tells the model the content changed, so it checks the existing cases. A newly added
        // point has nothing to update yet — no note keeps it on the generation path unless a
        // change notice actually carried a reason.
        return {
          ...item,
          changeReason:
            node?.changeReason || (isNew ? "" : t.syncFallbackReason),
        };
      });
      // 统一其他插件的口径：确认后不开本页弹窗，直接后台发起——过程交给宿主的 AI 对话面板
      //（首个系统会话出现时弹出）；面板打不开时由 onHandoffFailed 把监视弹窗带回来。
      setSyncRequest({ candidates: prepared });
    } catch (e) {
      message.error(resolveError(e, t.errorCodes, lang));
    }
  }, [syncConfirmNodes, t, lang, message]);

  const closeAiGenerate = useCallback(() => {
    setAiGenOpen(false);
    setSyncRequest(null);
  }, []);

  /** 面板交接失败时的回退：把 AiGenerate 弹窗作为进度监视带回来（任务仍由后台轮询盯着）。 */
  const reopenAiGenerate = useCallback(() => setAiGenOpen(true), []);

  /* --- Stat chips: each chip toggles the matching filter, and lights up while its status is in
   * the filter (chips answer the whole scope, so counts stay put while a filter is on; they are
   * the only status filter now — the toolbar has no status dropdown). --- */
  const approvedActive = cases.statuses.includes("approved");
  const rejectedActive = cases.statuses.includes("rejected");
  const pendingActive = cases.statuses.includes("pending");

  const toggleStatusFilter = useCallback((status: string) => {
    cases.setStatuses(
      cases.statuses.includes(status)
        ? cases.statuses.filter((item) => item !== status)
        : [...cases.statuses, status],
    );
  }, [cases]);
  const toggleApproved = useCallback(() => toggleStatusFilter("approved"), [toggleStatusFilter]);
  const toggleRejected = useCallback(() => toggleStatusFilter("rejected"), [toggleStatusFilter]);
  const togglePending = useCallback(() => toggleStatusFilter("pending"), [toggleStatusFilter]);

  /* --- Page mode --- */
  const showBatch = cases.selectedIds.size > 0;

  return (
    <div className="tc-app">
          <div className="tc-page">
            <div className="tc-header">
              <h1 className="page-title">{t.pageTitle}</h1>
              <div className="tc-header-actions">
                {aiReady && canWrite && (
                  <>
                    <Button
                      icon={<SyncOutlined />}
                      onClick={() => void handleSyncChanged()}
                    >
                      {t.syncChanged}
                    </Button>
                    <Button
                      icon={<ThunderboltOutlined />}
                      onClick={() => {
                        setSyncRequest(null);
                        setAiGenOpen(true);
                      }}
                    >
                      {t.aiGenerate}
                    </Button>
                  </>
                )}
                <Button
                  icon={<UploadOutlined />}
                  onClick={() => setImportOpen(true)}
                  disabled={!canWrite}
                >
                  {t.importCases}
                </Button>
                <Button icon={<DownloadOutlined />} onClick={handleExport}>
                  {t.exportCases}
                </Button>
                <Button
                  type="primary"
                  icon={<PlusOutlined />}
                  onClick={handleNew}
                  disabled={!canWrite}
                >
                  {t.newCase}
                </Button>
              </div>
            </div>

            {!versionId && (
              <Alert
                type="warning"
                message={t.versionRequired}
                showIcon
                className="tc-scope-notice"
              />
            )}
            <div className="tc-body">
              <aside className="tc-tree" aria-label={t.treeLabel}>
                <CaseTree
                  tree={cases.tree}
                  activeRequirementIds={cases.requirementIds}
                  activeRequirementModule={cases.activeRequirementModule}
                  onRequirementSelect={(id) => cases.selectRequirements([id])}
                  onRequirementModuleSelect={(moduleName, reqIds) =>
                    cases.selectRequirements(reqIds, moduleName)}
                  onClearSelect={() => cases.selectModule(null)}
                  onGroupSelect={cases.selectRequirements}
                  placeholderKey={cases.placeholder?.key ?? null}
                  onPlaceholderSelect={cases.selectPlaceholder}
                  t={t}
                  truncated={cases.treeTruncated}
                  moduleTree={cases.moduleTree}
                  activeModuleFilter={cases.moduleFilter}
                  onModuleSelect={cases.selectModule}
                  onModuleCreate={openCreateModule}
                  onModuleRename={openRenameModule}
                  onModuleDelete={setDeleteModuleTarget}
                  canWrite={canWrite}
                  lang={lang}
                />
              </aside>

              <div className="panel tc-main">
                <div className="search-toolbar">
                  <div className="search-box">
                    <AppSearch
                      width={200}
                      placeholder={t.searchCases}
                      value={cases.keyword}
                      onChange={(e) =>
                        cases.setKeywordDebounced(e.target.value)
                      }
                      style={{ width: 200 }}
                    />
                    <Select
                      allowClear
                      mode="multiple"
                      placeholder={t.allPriorities}
                      value={
                        cases.priorities.length ? cases.priorities : undefined
                      }
                      onChange={(v) => cases.setPriorities(v || [])}
                      style={{ minWidth: 120, maxWidth: 200 }}
                      options={[
                        { value: "P0", label: "P0" },
                        { value: "P1", label: "P1" },
                        { value: "P2", label: "P2" },
                      ]}
                    />
                  </div>
                  <div className="search-actions">
                    {cases.stats && (
                      <CaseStatsBar
                        t={t}
                        stats={cases.stats}
                        approvedActive={approvedActive}
                        rejectedActive={rejectedActive}
                        pendingActive={pendingActive}
                        onToggleApproved={toggleApproved}
                        onToggleRejected={toggleRejected}
                        onTogglePending={togglePending}
                      />
                    )}
                  </div>
                </div>

                {showBatch && (
                  <div className="tc-batch-bar">
                    <Space size={8}>
                      <span>
                        {t.selectedCount(String(cases.selectedIds.size))}
                      </span>
                      <Button
                        type="primary"
                        onClick={handleBatchApprove}
                        disabled={!canWrite}
                      >
                        {t.approve}
                      </Button>
                      <Button
                        danger
                        onClick={handleBatchReject}
                        disabled={!canWrite}
                      >
                        {t.reject}
                      </Button>
                      <Button danger disabled={!canWrite} onClick={handleBatchDelete}>
                        {t.batchDelete}
                      </Button>
                      {uiAutoReady && (
                        <Button
                          icon={<ApiOutlined />}
                          onClick={handleGenerateUiAuto}
                          title={t.generateUiAutoTip}
                        >
                          {t.generateUiAuto}
                        </Button>
                      )}
                      <Button type="text" onClick={cases.clearSelection}>
                        {t.clearSelection}
                      </Button>
                    </Space>
                  </div>
                )}

                {cases.error && (
                  <Alert type="error" message={cases.error} showIcon closable />
                )}

                {cases.placeholder ? (
                  <EmptyData
                    module="test-cases"
                    variant="plain"
                    title={t.placeholderEmptyTitle(cases.placeholder.label)}
                    description={t.placeholderEmptyDesc}
                  />
                ) : (
                  <CaseTable
                    items={cases.items}
                    loading={cases.loading}
                    total={cases.total}
                    lang={lang}
                    t={t}
                    selectedIds={cases.selectedIds}
                    canWrite={canWrite}
                    showVersion={showVersion}
                    versionNames={versionNames}
                    sortBy={cases.sortBy}
                    sortDir={cases.sortDir}
                    onSortChange={cases.changeSort}
                    onToggleSelect={cases.toggleSelect}
                    onSelectAll={cases.selectAll}
                    onEdit={handleEdit}
                    onReview={handleReview}
                    onDelete={handleDelete}
                    page={cases.page}
                    pageSize={cases.pageSize}
                    onPageChange={cases.changePage}
                    onPageSizeChange={cases.changePageSize}
                  />
                )}
              </div>
            </div>
          </div>

          <ConfirmDialog
            open={deleteTarget !== null}
            title={t.deleteCaseTitle}
            message={deleteTarget ? t.deleteCaseMsg(deleteTarget.code || deleteTarget.title) : undefined}
            confirmLabel={t.confirm}
            cancelLabel={t.cancel}
            onConfirm={confirmDelete}
            onClose={() => setDeleteTarget(null)}
          />
          <ConfirmDialog
            open={batchDeleteOpen}
            title={t.batchDeleteTitle}
            message={
              <div>
                <p style={{ marginBottom: 8 }}>
                  {t.batchDeleteMsg(String(cases.selectedIds.size))}
                </p>
                <Checkbox
                  checked={batchDeleteAck}
                  onChange={(event) => setBatchDeleteAck(event.target.checked)}
                >
                  {t.batchDeleteAck}
                </Checkbox>
              </div>
            }
            confirmLabel={t.confirm}
            cancelLabel={t.cancel}
            confirmDisabled={!batchDeleteAck}
            onConfirm={confirmBatchDelete}
            onClose={() => setBatchDeleteOpen(false)}
          />
          <ConfirmDialog
            open={syncConfirmNodes !== null}
            title={t.syncChangedTitle}
            tone="primary"
            message={
              <div className="tc-sync-scope">
                <Typography.Paragraph type="secondary" style={{ marginBottom: 8 }}>
                  {t.syncScopeIntro(String(syncConfirmNodes?.length ?? 0))}
                </Typography.Paragraph>
                {syncBusy && (
                  <Alert
                    type={syncBusy.sameSet ? "info" : "warning"}
                    showIcon
                    style={{ marginBottom: 8 }}
                    message={syncBusy.sameSet ? t.syncBusySame : t.syncBusyReplace}
                  />
                )}
                <div className="tc-sync-scope-list">
                  {groupSyncScope(syncConfirmNodes ?? []).map((doc) => (
                    <div key={doc.id} className="tc-sync-scope-doc">
                      <div className="tc-sync-scope-doc-name" title={doc.name || doc.id}>
                        {doc.name || doc.id}
                      </div>
                      {doc.modules.map((mod) => (
                        <div key={mod.id} className="tc-sync-scope-mod">
                          <div className="tc-sync-scope-mod-name" title={mod.name || mod.id}>
                            {mod.name || mod.id}
                          </div>
                          <ul className="tc-sync-scope-points">
                            {mod.nodes.map((node) => (
                              <li key={node.id}>
                                <span className="tc-sync-scope-title" title={node.title || node.id}>
                                  {node.title || node.id}
                                </span>
                                {node.changeTag === "new" ? (
                                  <span className="tc-req-change-tag tc-req-change-tag--accent">
                                    {t.reqChangeNew}
                                  </span>
                                ) : (
                                  <span className="tc-req-change-tag tc-req-change-tag--warning">
                                    {t.reqChangeChanged}
                                  </span>
                                )}
                                {node.changeReason && (
                                  <span className="tc-sync-scope-reason" title={node.changeReason}>
                                    {node.changeReason}
                                  </span>
                                )}
                              </li>
                            ))}
                          </ul>
                        </div>
                      ))}
                    </div>
                  ))}
                </div>
              </div>
            }
            confirmLabel={t.syncConfirm}
            cancelLabel={t.cancel}
            confirmDisabled={Boolean(syncBusy?.sameSet)}
            onConfirm={confirmSyncChanged}
            onClose={() => {
              setSyncConfirmNodes(null);
              setSyncBusy(null);
            }}
          />
          <ModuleDirectoryDialog
            request={modulePrompt}
            paths={modulePaths}
            lang={lang}
            t={t}
            onClose={() => setModulePrompt(null)}
            onDone={handleModuleDone}
          />
          <ConfirmDialog
            open={deleteModuleTarget !== null}
            title={t.deleteModuleTitle}
            message={
              deleteModuleTarget
                ? t.deleteModuleMsg(deleteModuleTarget, moduleDeleteCount, allScope)
                : undefined
            }
            confirmLabel={t.confirm}
            cancelLabel={t.cancel}
            onConfirm={confirmDeleteModule}
            onClose={() => setDeleteModuleTarget(null)}
          />
          <CaseEditor
            open={editorOpen}
            caseItem={editorCase}
            // Every directory of the scope (the sidebar tree's index), not the filtered list's
            // `modules`: a keyword or status filter on the page must not thin out where a case
            // can be filed.
            modules={modulePaths}
            moduleDocs={cases.moduleDocs}
            lang={lang}
            t={t}
            canWrite={canWrite}
            onClose={() => {
              setEditorOpen(false);
              setEditorCase(null);
            }}
            onSaved={() => {
              cases.refresh();
            }}
          />
          <ReviewModal
            open={reviewOpen}
            caseItem={reviewCaseItem}
            lang={lang}
            t={t}
            canWrite={canWrite}
            onClose={() => {
              setReviewOpen(false);
              setReviewCaseItem(null);
            }}
            onDone={() => {
              message.success(t.savedOk);
              cases.refresh();
            }}
            onCaseChanged={() => {
              cases.refresh();
            }}
          />
          <ImportModal
            open={importOpen}
            lang={lang}
            t={t}
            onClose={() => setImportOpen(false)}
            onImported={() => {
              message.success(t.savedOk);
              cases.refresh();
            }}
          />
          {aiReady && (
            <AiGenerate
              open={aiGenOpen}
              lang={lang}
              t={t}
              versionId={versionId}
              syncRequest={syncRequest}
              onClose={closeAiGenerate}
              onDone={() => cases.refresh()}
              onHandoffFailed={reopenAiGenerate}
            />
          )}
        </div>
  );
}
