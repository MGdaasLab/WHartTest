import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Alert, App, Button, Segmented } from "antd";
import {
  CheckCircle2,
  ClipboardCheck,
  FilePlus2,
  Sparkles,
  Upload,
} from "lucide-react";
import { useHost } from "../../hooks/useHost";
import { api } from "./api";
import { DocsView } from "./components/DocsView";
import { RequirementsWorkbench } from "./components/RequirementsWorkbench";
import { CompareWorkbench } from "./components/CompareWorkbench";
import { DocReviewView } from "./components/DocReviewView";
import { ImportDialog } from "./components/ImportDialog";
import { DocEditDialog } from "./components/DocEditDialog";
import { DocViewerDrawer } from "./components/DocViewerDrawer";
import { SplitHandoffDialog } from "./components/SplitHandoffDialog";
import { useConfirmDialog } from "./components/ConfirmDialog";
import {
  listRunningDocReviewIds,
  refreshHandoffRuns,
  restorePageRuns,
  useReviewStoreVersion,
} from "./components/review/runStore";
import { notifyTestCaseRequirementChange } from "./utils/notify";
import pageRuns from "./utils/pageRuns";
import type { RequirementDocument } from "../../types";

type MainView = "docs" | "reqs" | "compare";

interface ViewerState {
  docId: string;
  versionId?: string;
}

interface ImportState {
  mode: "new" | "version";
  presetDocId?: string;
}

/** 从 split_job 的 runKey（docId:verId:moduleId）取文档 id。 */
function docIdOfSplitRunKey(runKey: string): string {
  return String(runKey || "").split(":")[0] || "";
}

/**
 * 需求管理 React 工作台壳：主视图切换（文档管理 / 需求列表 / 变更对照）、头部动作、
 * 文档级弹窗编排（导入 / 预览 / 拆解转交）与评审视图路由。需求列表与详情在
 * RequirementsWorkbench 内部自治；评审运行状态经 review 的模块级 runStore 跨视图存活。
 */
export function RequirementsApp() {
  const host = useHost();
  const copy = host.t;
  const { message } = App.useApp();
  const { confirm, dialog } = useConfirmDialog();

  const [mainView, setMainView] = useState<MainView>("docs");
  const [documents, setDocuments] = useState<RequirementDocument[]>([]);
  const [docsLoading, setDocsLoading] = useState(true);
  const [filterDocId, setFilterDocId] = useState("");
  const [filterModuleId, setFilterModuleId] = useState("");
  const [newReqSignal, setNewReqSignal] = useState(0);
  const [dataChangeSignal, setDataChangeSignal] = useState(0);
  const [reviewDocId, setReviewDocId] = useState<string | null>(null);
  const [viewer, setViewer] = useState<ViewerState | null>(null);
  const [editDoc, setEditDoc] = useState<RequirementDocument | null>(null);
  const [importState, setImportState] = useState<ImportState | null>(null);
  const [splitPreset, setSplitPreset] = useState<{
    docId?: string;
    moduleId?: string;
    presetDocVersionId?: string;
  } | null>(null);
  const [compareFocusDocId, setCompareFocusDocId] = useState("");
  const [splitRunningIds, setSplitRunningIds] = useState<Set<string>>(
    () => new Set(),
  );
  const splitRefreshRef = useRef(0);
  const handledNavRef = useRef("");
  // 列表「文档版本」筛选的当前值（RequirementsWorkbench 经回调上报）：头部「AI 拆分需求」
  // 入口打开弹窗时用它预选修订版；没有筛选（空串）即回落弹窗原口径（t-1343）。
  const splitDocVersionRef = useRef("");

  /* ---------- 宿主 navigation 深链：对照报告「上传新版本」与跨插件需求跳转 ---------- */

  useEffect(() => {
    const nav = host.navigation;
    if (!nav) return;
    const key = JSON.stringify(nav);
    if (handledNavRef.current === key) return;
    handledNavRef.current = key;
    const documentId = String(nav.documentId || "").trim();
    if (documentId)
      setImportState({ mode: "version", presetDocId: documentId });
  }, [host.navigation]);

  const reviewStoreVersion = useReviewStoreVersion();
  const runningReviewIds = useMemo(
    () => new Set(listRunningDocReviewIds()),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [reviewStoreVersion],
  );

  const reloadDocuments = useCallback(async () => {
    setDocsLoading(true);
    try {
      const res = await api.listDocuments();
      setDocuments(res.items || []);
    } catch (err) {
      message.error(err instanceof Error ? err.message : String(err));
    } finally {
      setDocsLoading(false);
    }
  }, [message]);

  // 文档列表不跟随顶栏版本隔离（legacy 同口径）；项目 / 语言变化时重拉一次。
  useEffect(() => {
    if (!host.ready) return;
    void reloadDocuments();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [host.ready, host.projectId, host.lang]);

  // AI 工具写需求数据的静默刷新（t-1174）：宿主经桥推 host.dataChanged，这里重拉文档列表并
  // 递增信号驱动需求工作台重拉需求列表；弱通知不打扰（不弹 message），丢失即等下一次触发。
  useEffect(() => {
    return host.onDataChanged(() => {
      void reloadDocuments();
      setDataChangeSignal((n) => n + 1);
    });
  }, [host.onDataChanged, reloadDocuments]);

  /* ---------- 「评审中」徽标恢复（挂载 / 切项目回来不丢） ---------- */

  // 评审转交对话执行（WHTEST-1524）：发起页销毁（切项目回来 / iframe 重挂）时 runStore 内存
  // 条目与 doc_review 心跳一起丢失，文档列表徽标会回落成落库的「未评审」。挂载与 projectId
  // 变化时拉一次 page-runs，把租期内的心跳行与对话侧仍在续租的 review_job 转交占位恢复成
  // 运行条目（口径见 runStore.restorePageRuns）。尽力而为：拉取失败保持现状，徽标回落为
  // 落库状态，下次挂载 / 切换再试。
  useEffect(() => {
    if (!host.ready) return;
    void restorePageRuns();
  }, [host.ready, host.projectId]);

  /* ---------- AI 拆解进行中徽标（page-runs split_job，租期口径与 legacy 一致） ---------- */

  const refreshSplitRuns = useCallback(async () => {
    try {
      const res = await api.pageRuns({ kind: "split_job" });
      const now =
        Number(res.serverNow || 0) > 0
          ? Number(res.serverNow) + Math.max(0, Date.now() - Date.now())
          : Date.now();
      const rows = (res.runs || [])
        .map((r) => pageRuns.normRun(r))
        .filter(Boolean) as NonNullable<ReturnType<typeof pageRuns.normRun>>[];
      const { live } = pageRuns.partitionRuns(rows, now);
      const ids = new Set<string>();
      for (const run of live) {
        const docId = docIdOfSplitRunKey(run.runKey);
        if (docId) ids.add(docId);
      }
      setSplitRunningIds(ids);
    } catch {
      // 徽标是展示性的：拉取失败保持现状，下个周期再试
    }
  }, []);

  useEffect(() => {
    if (!host.ready || host.surface !== "page") return;
    void refreshSplitRuns();
    const timer = window.setInterval(() => void refreshSplitRuns(), 60_000);
    return () => window.clearInterval(timer);
  }, [host.ready, host.surface, refreshSplitRuns]);

  // 转交对话的回合一结束（AI 对话面板里停止 / 出错 / 没执行就结束），平台会收口它对应的占位行并
  // 经实时通道唤醒本页：立刻重读「AI 拆解中」与评审转交占位，不等 60 秒轮询 / 20 秒心跳。
  useEffect(() => {
    return host.onDataChanged(() => {
      void refreshSplitRuns();
      void refreshHandoffRuns();
    });
  }, [host.onDataChanged, refreshSplitRuns]);

  /* ---------- 文档动作 ---------- */

  const openReview = useCallback(
    (docId: string) => {
      const target =
        docId ||
        [...runningReviewIds][0] ||
        (filterDocId && documents.some((d) => d.id === filterDocId)
          ? filterDocId
          : "") ||
        documents[0]?.id ||
        "";
      if (!target) {
        message.error(copy.aiNoDoc);
        return;
      }
      setReviewDocId(target);
    },
    [copy.aiNoDoc, documents, filterDocId, message, runningReviewIds],
  );

  const handleDeleteDoc = useCallback(
    (doc: RequirementDocument) => {
      confirm({
        title: copy.confirmDeleteDocTitle,
        message: copy.confirmDeleteDocMsg(
          doc.name,
          Number(doc.moduleCount || 0),
          Number(doc.requirementCount || 0),
        ),
        actionLabel: copy.actionDelete,
        requireAck: true,
        ackLabel: copy.confirmDeleteAck,
        onConfirm: async () => {
          // 文档删除经外键级联删掉其需求行：后端在删除前取好的需求 id 随响应交回，按「已删除」
          // 通知 test-cases，关联用例及时打上删除标记（发 doc.id 匹配不到任何关联快照）。
          const res = await api.deleteDocument(doc.id);
          void notifyTestCaseRequirementChange({ deleted: res.requirementIds || [] });
          message.success(copy.savedOk);
          if (filterDocId === doc.id) {
            setFilterDocId("");
            setFilterModuleId("");
          }
          await reloadDocuments();
        },
      });
    },
    [confirm, copy, filterDocId, message, reloadDocuments],
  );

  const handleImported = useCallback(
    async (targetDocId: string, nextView: "docs" | "reqs") => {
      if (nextView === "reqs" && targetDocId) {
        setFilterDocId(targetDocId);
        setFilterModuleId("");
      }
      setMainView(nextView);
      await reloadDocuments();
    },
    [reloadDocuments],
  );

  const hasDocs = documents.length > 0;
  const runningReviewCount = runningReviewIds.size;
  const activeReviewVersion = useReviewStoreVersion();
  void activeReviewVersion;

  /* ---------- 渲染 ---------- */

  const headerAction = (
    icon: React.ReactNode,
    label: string,
    onClick: () => void,
    opts: {
      hidden?: boolean;
      disabled?: boolean;
      primary?: boolean;
      danger?: boolean;
      running?: boolean;
    } = {},
  ) => (
    <Button
      color={opts.danger ? "danger" : opts.primary ? "primary" : "default"}
      variant={opts.danger ? "text" : undefined}
      hidden={opts.hidden ?? false}
      disabled={opts.disabled ?? false}
      onClick={onClick}
    >
      {icon}
      <span>{label}</span>
    </Button>
  );

  return (
    <main className="req-app">
      <header className="req-head">
        <div className="req-head-left">
          <h1 className="page-title">{copy.pageTitle}</h1>
          <Segmented<MainView>
            className="req-view-switch"
            aria-label={copy.ariaMainViewSwitch}
            value={reviewDocId ? undefined : mainView}
            options={[
              { value: "docs", label: copy.mainTabDocs },
              { value: "reqs", label: copy.mainTabReqs },
              { value: "compare", label: copy.mainTabCompare },
            ]}
            onChange={(view) => {
              setMainView(view);
              setReviewDocId(null);
            }}
          />
        </div>
        <div className="req-head-actions">
          {headerAction(
            <CheckCircle2 size={15} />,
            runningReviewCount > 0
              ? copy.docReviewRunningHeader
              : copy.docReview,
            () => openReview(""),
            {
              hidden: runningReviewCount === 0,
              disabled: runningReviewCount === 0 && !hasDocs,
              running: runningReviewCount > 0,
            },
          )}
          {headerAction(
            <Sparkles size={15} />,
            copy.aiSplit,
            () =>
              setSplitPreset({
                presetDocVersionId: splitDocVersionRef.current || undefined,
              }),
            {
              hidden: mainView !== "reqs" || Boolean(reviewDocId),
              disabled: !hasDocs,
            },
          )}
          {headerAction(
            <FilePlus2 size={15} />,
            copy.newReq,
            () => setNewReqSignal((n) => n + 1),
            { hidden: mainView !== "reqs" || Boolean(reviewDocId) },
          )}
          {headerAction(
            <Upload size={15} />,
            copy.importDoc,
            () => setImportState({ mode: "new" }),
            {
              hidden: mainView !== "docs" || Boolean(reviewDocId),
              primary: true,
            },
          )}
        </div>
      </header>

      {/* WHTEST-2342：项目还没有可用版本时与用例管理 / UI 自动化同口径的提示条。
          纯提示不阻断——文档可先导入为「未关联」，建版后再批量归属（WHTEST-1483 同口径）。 */}
      {!host.versionId ? (
        <Alert
          className="req-scope-notice"
          type="warning"
          showIcon
          message={copy.versionRequired}
        />
      ) : null}

      {reviewDocId !== null ? (
        <DocReviewView
          docId={reviewDocId}
          documents={documents}
          onBack={() => setReviewDocId(null)}
          onDocsChanged={() => void reloadDocuments()}
        />
      ) : mainView === "docs" ? (
        <div className="req-split req-split--full">
          <section className="req-main">
            <div className="req-main-pane">
              <DocsView
                documents={documents}
                loading={docsLoading}
                runningReviewIds={runningReviewIds}
                splitRunningIds={splitRunningIds}
                onOpenViewer={(docId, versionId) =>
                  setViewer({ docId, versionId })
                }
                onEdit={setEditDoc}
                onUpdateVersion={(docId) =>
                  setImportState({ mode: "version", presetDocId: docId })
                }
                onSplit={(docId) => setSplitPreset({ docId })}
                onReview={(docId) => openReview(docId)}
                onDelete={handleDeleteDoc}
                onJumpRequirements={(docId) => {
                  setFilterDocId(docId);
                  setFilterModuleId("");
                  setMainView("reqs");
                }}
                onImport={() => setImportState({ mode: "new" })}
              />
            </div>
          </section>
        </div>
      ) : mainView === "reqs" ? (
        <RequirementsWorkbench
          docs={documents}
          filterDocId={filterDocId}
          filterModuleId={filterModuleId}
          onFilterChange={(docId, moduleId) => {
            setFilterDocId(docId);
            setFilterModuleId(moduleId);
          }}
          onDocView={(docId, versionId) => setViewer({ docId, versionId })}
          onDocReview={(docId) => openReview(docId)}
          onDocSplit={(docId, moduleId, docVersionId) =>
            setSplitPreset({ docId, moduleId, presetDocVersionId: docVersionId })
          }
          onDocVersionFilterChange={(docVersionId) => {
            splitDocVersionRef.current = docVersionId;
          }}
          onDocsChanged={() => void reloadDocuments()}
          newRequirementSignal={newReqSignal}
          dataChangeSignal={dataChangeSignal}
          runningReviewIds={runningReviewIds}
          navigationReqId={host.navigation?.reqId || ""}
        />
      ) : (
        <div className="req-split req-split--full">
          <section className="req-main">
            <div className="req-main-pane">
              <CompareWorkbench
                docs={documents}
                focusDocId={compareFocusDocId}
                onDocsChanged={() => void reloadDocuments()}
                dataChangeSignal={dataChangeSignal}
              />
            </div>
          </section>
        </div>
      )}

      <DocViewerDrawer
        open={viewer !== null}
        docId={viewer?.docId || ""}
        versionId={viewer?.versionId}
        documents={documents}
        onClose={() => {
          setViewer(null);
          void reloadDocuments();
        }}
        onUpdateVersion={(docId) =>
          setImportState({ mode: "version", presetDocId: docId })
        }
        onSplit={(docId) => setSplitPreset({ docId })}
        onReview={(docId) => openReview(docId)}
        onCompare={(docId) => {
          setViewer(null);
          setCompareFocusDocId(docId);
          setMainView("compare");
        }}
        runningReviewIds={runningReviewIds}
      />

      <DocEditDialog
        open={editDoc !== null}
        doc={editDoc}
        onClose={() => setEditDoc(null)}
        onSaved={() => void reloadDocuments()}
      />

      {importState ? (
        <ImportDialog
          open
          mode={importState.mode}
          presetDocId={importState.presetDocId}
          documents={documents}
          onClose={() => setImportState(null)}
          onImported={(targetDocId, nextView) =>
            void handleImported(targetDocId, nextView)
          }
        />
      ) : null}

      {splitPreset ? (
        <SplitHandoffDialog
          open
          documents={documents}
          presetDocId={splitPreset.docId}
          presetModuleId={splitPreset.moduleId}
          presetDocVersionId={splitPreset.presetDocVersionId}
          onClose={() => {
            setSplitPreset(null);
            splitRefreshRef.current += 1;
            void refreshSplitRuns();
          }}
        />
      ) : null}

      {dialog}
    </main>
  );
}
