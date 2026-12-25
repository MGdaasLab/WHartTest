import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  App as AntdApp,
  Button,
  Form,
  Input,
  Select,
  Space,
  Table,
  Tag,
} from "antd";
import { AppDialog } from "../../../components/AppDialog";
import { EmptyData } from "../../../components/empty";
import { AppPagination, DEFAULT_PAGE_SIZE } from "../../../components/pagination";
import {
  sortDirFromTableOrder,
  tableSortOrder,
  type TableSortDir,
} from "../../../components/table";
import type { ColumnsType } from "antd/es/table";
import { Search, Sparkles } from "lucide-react";
import { errMsg, openChatSession } from "../../../api";
import { useHost } from "../../../hooks/useHost";
import type {
  Requirement,
  RequirementDocument,
  RequirementListStats,
  RequirementModule,
  RequirementSortKey,
} from "../../../types";
import { api } from "../api";
import {
  effectiveProjectVersionId,
  formatTime,
  versionScopedDocs,
} from "../utils/format";
import PR from "../utils/pageRuns.js";
import { notifyTestCaseRequirementChange } from "../utils/notify";
import { useConfirmDialog } from "./ConfirmDialog";
import {
  docVersionSummaries,
  interopErrText,
  navigateToTestCases,
  splitHandoffIdOf,
  type SplitRunEntry,
} from "./requirements/shared";
import { useLinkedCases } from "./requirements/linkedCases";
import { ReqTree } from "./requirements/ReqTree";
import { ReqDetail } from "./requirements/ReqDetail";
import { ReqEditorDialog } from "./requirements/ReqEditorDialog";

export interface RequirementsWorkbenchProps {
  docs: RequirementDocument[];
  filterDocId: string;
  filterModuleId: string;
  onFilterChange: (docId: string, moduleId: string) => void;
  onDocView: (docId: string, versionId?: string) => void;
  onDocReview: (docId: string) => void;
  onDocSplit: (
    docId?: string,
    moduleId?: string,
    docVersionId?: string,
  ) => void;
  /** 可选：列表「文档版本」筛选变化即上报（App 记引用，头部「AI 拆分需求」入口用它预选弹窗修订版，t-1343）。 */
  onDocVersionFilterChange?: (docVersionId: string) => void;
  onDocsChanged: () => void;
  newRequirementSignal: number;
  /** AI 工具写需求数据的信号（父级订阅 host.dataChanged 递增）：变化即静默重拉列表（首帧不触发）。 */
  dataChangeSignal: number;
  /** 可选：父级评审视图在跑的文档 id（与本页从 page-runs 恢复的进行中状态合并展示）。 */
  runningReviewIds?: Set<string>;
  /** 可选：宿主 navigation 带来的需求 id（跨插件深链 / 对照报告编号链接）：变化即打开该需求详情。 */
  navigationReqId?: string;
}


/** 修订版条目关联的项目版本 id（shared 的 DocVersionSummary 不带该字段，按原始 versionsSummary 读）。 */
function docVersionProjectVersionId(doc: RequirementDocument, docVersionId: string): string {
  const hit = (doc.versionsSummary || []).find((item) => String(item.id || '') === docVersionId);
  return hit ? String(hit.projectVersionId || '') : '';
}

const SORT_DIRECTIONS: Array<"ascend" | "descend"> = ["ascend", "descend"];

/**
 * 需求工作台（React + antd）：左侧文档 / 模块树、需求列表（筛选 / 分页 / 批量 / 行内优先级）、
 * 需求详情（概览 / 变更记录 / 需求属性 + 关联用例卡）与新建编辑抽屉。
 */
export function RequirementsWorkbench({
  docs,
  filterDocId,
  filterModuleId,
  onFilterChange,
  onDocView,
  onDocReview,
  onDocSplit,
  onDocVersionFilterChange,
  onDocsChanged,
  newRequirementSignal,
  dataChangeSignal,
  runningReviewIds,
  navigationReqId,
}: RequirementsWorkbenchProps) {
  const host = useHost();
  const { message } = AntdApp.useApp();
  const copy = host.t;
  const pvId = effectiveProjectVersionId(host.scopePref, host.versionId);
  // WHTEST-1418 同款口径：树 / 筛选 / 空态只看当前版本范围内的文档（需求列表取数已按 pvId 过滤）
  const scopedDocs = useMemo(
    () => versionScopedDocs(docs, host.scopePref, host.versionId),
    [docs, host.scopePref, host.versionId],
  );

  const [requirements, setRequirements] = useState<Requirement[]>([]);
  const [total, setTotal] = useState(0);
  const [stats, setStats] = useState<RequirementListStats>({});
  const [loading, setLoading] = useState(false);
  const [keywordInput, setKeywordInput] = useState("");
  const [keyword, setKeyword] = useState("");
  const [priority, setPriority] = useState("");
  const [docVersionId, setDocVersionId] = useState("");
  const [changeTag, setChangeTag] = useState("");
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState(DEFAULT_PAGE_SIZE);
  const [sortBy, setSortBy] = useState<RequirementSortKey>("updated");
  const [sortDir, setSortDir] = useState<TableSortDir>("desc");
  const [selectedIds, setSelectedIds] = useState<Set<string>>(new Set());
  const [expanded, setExpanded] = useState<Set<string>>(new Set());
  const [reloadKey, setReloadKey] = useState(0);
  const [detail, setDetail] = useState<Requirement | null>(null);
  const [editorOpen, setEditorOpen] = useState(false);
  const [editingReq, setEditingReq] = useState<Requirement | null>(null);
  const [batchVersionOpen, setBatchVersionOpen] = useState(false);
  const [batchVersionId, setBatchVersionId] = useState("");
  const [moduleEdit, setModuleEdit] = useState<{
    docId: string;
    mod: RequirementModule;
  } | null>(null);
  const [restoredReviews, setRestoredReviews] = useState<Set<string>>(
    new Set(),
  );
  const [restoredSplits, setRestoredSplits] = useState<
    Map<string, SplitRunEntry>
  >(new Map());
  const [moduleForm] = Form.useForm<{ name: string; description: string }>();
  const linked = useLinkedCases(host.projectId + "|" + pvId, pvId, copy);
  const { confirm, dialog } = useConfirmDialog();

  const reload = useCallback(() => setReloadKey((k) => k + 1), []);
  const changeSort = useCallback(
    (nextSortBy: RequirementSortKey, nextSortDir: TableSortDir) => {
      setSortBy(nextSortBy);
      setSortDir(nextSortDir);
      setPage(1);
    },
    [],
  );
  const afterMutation = useCallback(() => {
    onDocsChanged();
    reload();
  }, [onDocsChanged, reload]);

  /* ---------- 关键词 220ms 防抖（与 legacy 同节奏） ---------- */
  useEffect(() => {
    const timer = window.setTimeout(() => {
      setKeyword(keywordInput.trim());
      setPage(1);
    }, 220);
    return () => window.clearTimeout(timer);
  }, [keywordInput]);

  /* ---------- 需求列表（按顶栏版本范围与树 / 筛选条件取数） ---------- */
  useEffect(() => {
    let cancelled = false;
    setLoading(true);
    void (async () => {
      try {
        const res = await api.listRequirements({
          projectVersionId: pvId || undefined,
          documentId: filterDocId || undefined,
          docVersionId: docVersionId || undefined,
          moduleId: filterModuleId || undefined,
          priority: priority || undefined,
          changeTag: changeTag || undefined,
          keyword: keyword || undefined,
          page,
          pageSize,
          sortBy,
          sortDir,
        });
        if (cancelled) return;
        const items = res.items || [];
        setRequirements(items);
        setTotal(Number(res.total || 0));
        setStats(res.stats || {});
        const validIds = new Set(items.map((r) => r.id));
        setSelectedIds((prev) => {
          const next = new Set<string>();
          for (const id of prev) if (validIds.has(id)) next.add(id);
          return next.size === prev.size ? prev : next;
        });
      } catch (err) {
        if (!cancelled) message.error(errMsg(err));
      } finally {
        if (!cancelled) setLoading(false);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [
    filterDocId,
    filterModuleId,
    keyword,
    priority,
    docVersionId,
    changeTag,
    page,
    pageSize,
    sortBy,
    sortDir,
    pvId,
    reloadKey,
    message,
  ]);

  // 列表就绪后批量补齐当前页的关联用例（列表胶囊与详情卡片共用同一份数据）
  const reqIdsKey = useMemo(
    () => requirements.map((r) => r.id).join(","),
    [requirements],
  );
  useEffect(() => {
    if (!reqIdsKey) return;
    linked.ensure(reqIdsKey.split(","));
    // eslint-disable-next-line react-hooks/exhaustive-deps
    // pvId（顶栏版本范围）变化会让 useLinkedCases 整体重置：列表 id 没变也要重取
  }, [reqIdsKey, pvId]);

  // 首份可见文档自动展开（当前版本范围内没有展开项时）
  useEffect(() => {
    if (!scopedDocs.length) return;
    setExpanded((prev) => {
      if (scopedDocs.some((d) => prev.has(d.id))) return prev;
      const next = new Set(prev);
      next.add(scopedDocs[0].id);
      return next;
    });
  }, [scopedDocs]);

  /* ---------- 文档版本筛选（跟文档列表下发版本摘要走） ---------- */
  const docVersionOptions = useMemo(() => {
    const targetDocs = filterDocId
      ? scopedDocs.filter((d) => d.id === filterDocId)
      : scopedDocs;
    const showDocName = targetDocs.length > 1;
    const opts: { value: string; label: string }[] = [];
    for (const d of targetDocs) {
      for (const v of docVersionSummaries(d)) {
        // 顶栏选中具体版本时只列关联该版本的修订版；「全部版本」保持列全部修订版
        if (pvId && docVersionProjectVersionId(d, v.id) !== pvId) continue;
        // 只显示文档版本自身；项目版本归属由左侧文档树与需求行内的版本列表达
        opts.push({
          value: v.id,
          label: (showDocName ? d.name + " · " : "") + v.versionLabel,
        });
      }
    }
    return opts;
  }, [scopedDocs, filterDocId, pvId]);
  // 用户手动改选过的标记：手动选了「全部文档版本」就尊重，不自动弹回最新修订版；
  // 版本范围 / 文档选择变化时重置（新范围内重新按默认口径落）。
  const docVerTouchedRef = useRef(false);
  useEffect(() => {
    docVerTouchedRef.current = false;
  }, [pvId, filterDocId]);
  useEffect(() => {
    if (
      docVersionId &&
      !docVersionOptions.some((o) => o.value === docVersionId)
    ) {
      docVerTouchedRef.current = false;
      setDocVersionId("");
    }
  }, [docVersionOptions, docVersionId]);
  // WHTEST-2369：顶栏选中具体项目版本且筛选来自同一份文档时，默认选中该项目版本下
  // 最新的文档修订版（versionsSummary 按 created_at DESC 下发，PV 过滤后首项即最新）——
  // 列表默认视图跟随当前版本，而不是停在「全部文档版本」混进旧修订版的拆解结果。
  // 多份文档时不默认：单个修订版值会把其它文档的需求整单藏掉，保持「全部文档版本」。
  const docVerTargetCount = useMemo(
    () => (filterDocId ? scopedDocs.filter((d) => d.id === filterDocId).length : scopedDocs.length),
    [scopedDocs, filterDocId],
  );
  useEffect(() => {
    if (!pvId || docVerTouchedRef.current) return;
    if (!docVersionOptions.length || docVerTargetCount !== 1) return;
    if (docVersionId !== docVersionOptions[0].value) {
      setDocVersionId(docVersionOptions[0].value);
    }
  }, [pvId, docVersionOptions, docVersionId, docVerTargetCount]);
  // 列表「文档版本」筛选值上报给 App：头部「AI 拆分需求」入口打开弹窗时用它预选修订版（t-1343）。
  useEffect(() => {
    onDocVersionFilterChange?.(docVersionId);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [docVersionId]);

  /* ---------- newRequirementSignal：宿主 / 父级要求打开新建抽屉 ---------- */
  const lastSignalRef = useRef(newRequirementSignal);
  useEffect(() => {
    const increased =
      newRequirementSignal > 0 &&
      newRequirementSignal !== lastSignalRef.current;
    lastSignalRef.current = newRequirementSignal;
    if (increased) {
      setEditingReq(null);
      setEditorOpen(true);
    }
  }, [newRequirementSignal]);

  /* ---------- dataChangeSignal：AI 工具写需求数据后静默重拉（复用 reload；首帧不触发） ---------- */
  const lastDataSignalRef = useRef(dataChangeSignal);
  useEffect(() => {
    const changed = dataChangeSignal !== lastDataSignalRef.current;
    lastDataSignalRef.current = dataChangeSignal;
    if (changed) reload();
  }, [dataChangeSignal, reload]);

  /* ---------- page-runs 恢复：树上「AI 审核中 / AI 拆解中」进行中状态 ----------
   * 挂载与每 60 秒重读一次；dataChangeSignal 变化也重读——转交回合结束时平台会收口占位行并
   * 唤醒本页，树上的「AI 拆解中」随会话停止即时消失，不等下一次轮询。 */
  useEffect(() => {
    let cancelled = false;
    const load = async () => {
      let rows: unknown[] = [];
      let serverNow = 0;
      try {
        const res = await api.pageRuns();
        rows = Array.isArray(res.runs) ? res.runs : [];
        serverNow = Number(res.serverNow || 0);
      } catch {
        return; // 尽力而为：拉不到就不恢复
      }
      if (cancelled) return;
      const now = serverNow > 0 ? serverNow : Date.now();
      const { live } = PR.partitionRuns(rows, now);
      const reviews = new Set<string>();
      const splits = new Map<string, SplitRunEntry>();
      for (const run of live) {
        if (run.kind === "doc_review") {
          reviews.add(String(run.runKey));
        } else if (run.kind === "split_job") {
          const docId = String(run.runKey || "").split(":")[0] || "";
          if (!docId) continue;
          const progress = (
            run.progress && typeof run.progress === "object" ? run.progress : {}
          ) as Record<string, unknown>;
          splits.set(docId, {
            docId,
            runKey: String(run.runKey),
            updatedAtMs: Number(run.updatedAtMs || 0),
            progress: { handoffId: String(progress.handoffId || "") },
          });
        }
      }
      setRestoredReviews(reviews);
      setRestoredSplits(splits);
    };
    void load();
    const timer = window.setInterval(() => void load(), 60000);
    return () => {
      cancelled = true;
      window.clearInterval(timer);
    };
  }, [dataChangeSignal]);

  const reviewRunningIds = useMemo(() => {
    const set = new Set(restoredReviews);
    if (runningReviewIds) for (const id of runningReviewIds) set.add(id);
    return set;
  }, [restoredReviews, runningReviewIds]);

  const findVersionName = useCallback(
    (id: string) => (id ? host.versionNames[id] || "" : ""),
    [host.versionNames],
  );

  /* ---------- 树选择 ---------- */
  const handleSelectAll = useCallback(() => {
    onFilterChange("", "");
    setDocVersionId("");
    setPage(1);
  }, [onFilterChange]);
  const handleSelectDoc = useCallback(
    (docId: string) => {
      // Clicking the selected document title also collapses it (aligned with the case tree);
      // selecting another document (or leaving a module filter) always reveals its children.
      if (filterDocId !== docId || filterModuleId) {
        setExpanded((prev) => new Set(prev).add(docId));
      }
      onFilterChange(docId, "");
      setDocVersionId("");
      setPage(1);
    },
    [filterDocId, filterModuleId, onFilterChange],
  );
  const handleSelectModule = useCallback(
    (docId: string, modId: string) => {
      if (filterDocId !== docId) setDocVersionId("");
      onFilterChange(docId, modId);
      setPage(1);
    },
    [filterDocId, onFilterChange],
  );
  const toggleExpand = useCallback((docId: string) => {
    setExpanded((prev) => {
      const next = new Set(prev);
      if (next.has(docId)) next.delete(docId);
      else next.add(docId);
      return next;
    });
  }, []);

  /* ---------- 模块编辑 / 删除 ---------- */
  const openModuleEdit = useCallback(
    (docId: string, modId: string) => {
      const doc = docs.find((d) => d.id === docId);
      const mod = (doc ? doc.modules || [] : []).find((m) => m.id === modId);
      if (!doc || !mod) return;
      setModuleEdit({ docId, mod });
    },
    [docs],
  );
  useEffect(() => {
    if (moduleEdit) {
      moduleForm.setFieldsValue({
        name: String(moduleEdit.mod.name || ""),
        description: String(moduleEdit.mod.description || ""),
      });
    }
  }, [moduleEdit, moduleForm]);
  const submitModuleEdit = async () => {
    if (!moduleEdit) return;
    const values = moduleForm.getFieldsValue();
    const name = String(values.name || "").trim();
    if (!name) {
      message.error(copy.moduleNameRequiredHint);
      return;
    }
    try {
      await api.updateModule({
        id: moduleEdit.mod.id,
        name,
        description: String(values.description || "").trim(),
      });
      setModuleEdit(null);
      message.success(copy.savedOk);
      afterMutation();
    } catch (err) {
      message.error(errMsg(err));
    }
  };
  const handleModuleDelete = (docId: string, modId: string) => {
    const doc = docs.find((d) => d.id === docId);
    const mod = (doc ? doc.modules || [] : []).find((m) => m.id === modId);
    if (!doc || !mod) return;
    confirm({
      title: copy.moduleDeleteConfirmTitle,
      message: copy.moduleDeleteConfirmMsg(
        String(mod.name || ""),
        Number(mod.requirementCount || 0),
      ),
      actionLabel: copy.actionDelete,
      onConfirm: async () => {
        await api.deleteModule(mod.id);
        if (filterModuleId === mod.id) onFilterChange("", "");
        message.success(copy.deletedOk);
        afterMutation();
      },
    });
  };

  /* ---------- 拆解徽标回宿主对话 ---------- */
  const openSplitChat = async (docId: string) => {
    const handoffId = splitHandoffIdOf(restoredSplits.get(docId));
    if (!handoffId) return;
    try {
      await openChatSession(handoffId);
    } catch {
      // 查不到映射（会话已删 / 旧宿主拒绝）：如实降级提示，不做本地兜底
      message.error(copy.splitHandoffNotFromPage);
    }
  };

  /* ---------- 详情 ---------- */
  const linkedRef = useRef(linked);
  linkedRef.current = linked;
  const openDetail = useCallback(
    async (reqId: string) => {
      try {
        const res = await api.getRequirement(reqId);
        setDetail(res.requirement);
        linkedRef.current.ensure([reqId]);
      } catch (err) {
        message.error(errMsg(err));
      }
    },
    [message],
  );
  // 跨插件深链（对照报告编号链接 / 宿主 navigation.reqId）：变化即打开对应需求详情。
  const handledNavRef = useRef("");
  useEffect(() => {
    const reqId = String(navigationReqId || "").trim();
    if (!reqId || handledNavRef.current === reqId) return;
    handledNavRef.current = reqId;
    void openDetail(reqId);
  }, [navigationReqId, openDetail]);
  const navInfo = useMemo(() => {
    if (!detail || !requirements.length) return null;
    const index = requirements.findIndex((r) => r.id === detail.id);
    return index < 0 ? null : { index, total: requirements.length };
  }, [detail, requirements]);
  const navigateDetail = useCallback(
    (delta: number) => {
      if (!detail || !requirements.length) return;
      const index = requirements.findIndex((r) => r.id === detail.id);
      if (index < 0) return;
      const nextIdx = index + delta;
      if (nextIdx < 0 || nextIdx >= requirements.length) return;
      void openDetail(requirements[nextIdx].id);
    },
    [detail, requirements, openDetail],
  );
  const overlaysOpen = editorOpen || batchVersionOpen || Boolean(moduleEdit);
  useEffect(() => {
    if (!detail || overlaysOpen) return;
    const onKey = (e: KeyboardEvent) => {
      const tag = document.activeElement ? document.activeElement.tagName : "";
      if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return;
      if (e.key === "Escape") {
        setDetail(null);
      } else if (e.key === "ArrowUp" || e.key === "k") {
        e.preventDefault();
        navigateDetail(-1);
      } else if (e.key === "ArrowDown" || e.key === "j") {
        e.preventDefault();
        navigateDetail(1);
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [detail, overlaysOpen, navigateDetail]);

  /* ---------- 行删除 ---------- */
  const handleRowDelete = (req: Requirement) => {
    confirm({
      title: copy.confirmDeleteReqTitle,
      message: copy.confirmDeleteReqMsg(String(req.code || ""), req.title),
      actionLabel: copy.actionDelete,
      onConfirm: async () => {
        await api.deleteRequirement(req.id);
        void notifyTestCaseRequirementChange({ deleted: [req.id] });
        setSelectedIds((prev) => {
          const next = new Set(prev);
          next.delete(req.id);
          return next;
        });
        if (requirements.length <= 1 && page > 1) setPage(page - 1);
        if (detail && detail.id === req.id) setDetail(null);
        message.success(copy.deletedOk);
        afterMutation();
      },
    });
  };

  /* ---------- 批量操作 ---------- */
  const requireBatchSelection = () => {
    if (selectedIds.size > 0) return true;
    message.error(copy.selectFirst);
    return false;
  };
  const handleBatchDelete = () => {
    if (!requireBatchSelection()) return;
    const ids = Array.from(selectedIds);
    confirm({
      title: copy.confirmBatchDeleteTitle,
      message: copy.confirmBatchDeleteMsg(ids.length),
      actionLabel: copy.actionDelete,
      requireAck: true,
      ackLabel: copy.confirmDeleteAck,
      onConfirm: async () => {
        await api.batchRequirements({ ids, batchAction: "delete" });
        void notifyTestCaseRequirementChange({ deleted: ids });
        setSelectedIds(new Set());
        if (requirements.length <= ids.length && page > 1) setPage(page - 1);
        message.success(copy.deletedOk);
        afterMutation();
      },
    });
  };
  const submitBatchVersion = async () => {
    const ids = Array.from(selectedIds);
    try {
      await api.batchRequirements({
        ids,
        batchAction: "assign_version",
        projectVersionId: batchVersionId,
        projectVersionName: findVersionName(batchVersionId),
      });
      setSelectedIds(new Set());
      setBatchVersionOpen(false);
      message.success(copy.savedOk);
      afterMutation();
    } catch (err) {
      message.error(errMsg(err));
    }
  };

  /* ---------- 关联用例跳转（路由和目标页由宿主决定） ---------- */
  const openLinkedCasesForReq = async (reqId: string) => {
    try {
      await navigateToTestCases({ reqId });
    } catch (err) {
      message.error(interopErrText(err, copy));
    }
  };
  const openLinkedCase = async (caseId: string) => {
    try {
      await navigateToTestCases({ caseId });
    } catch (err) {
      message.error(interopErrText(err, copy));
    }
  };

  /* ---------- 编辑抽屉 ---------- */
  const openEditor = useCallback((req: Requirement | null) => {
    setEditingReq(req);
    setEditorOpen(true);
  }, []);
  const editorDefaults = useMemo(
    () => ({
      docId: filterDocId,
      moduleId: filterModuleId,
      docVersionId,
      projectVersionId: pvId,
      owner: host.userDisplayName,
    }),
    [filterDocId, filterModuleId, docVersionId, pvId, host.userDisplayName],
  );
  const handleEditorSaved = useCallback(
    (saved: Requirement) => {
      setEditorOpen(false);
      setEditingReq(null);
      if (detail && detail.id === saved.id) setDetail(saved);
      afterMutation();
    },
    [detail, afterMutation],
  );

  const clearFilters = () => {
    setKeywordInput("");
    setKeyword("");
    setPriority("");
    setChangeTag("");
    setDocVersionId("");
    onFilterChange("", "");
    setPage(1);
  };

  const pages = Math.max(1, Math.ceil(total / pageSize));
  const currentPage = Math.min(Math.max(1, page), pages);
  const start = total === 0 ? 0 : (currentPage - 1) * pageSize + 1;
  const end = Math.min(total, currentPage * pageSize);

  const changeChip = (req: Requirement) => {
    const tag = String(req.changeTag || "");
    const label = (copy.changeTags as Record<string, string>)[tag];
    if (!tag || !label) return null;
    const cls =
      tag === "new"
        ? "tag--accent"
        : tag === "deleted"
          ? "tag--deleted"
          : "tag--warning";
    return <span className={"tag " + cls}>{label}</span>;
  };
  const originChip = (req: Requirement) => {
    const code = String(req.originReqCode || "");
    return code ? (
      <span className="tag mono req-origin-tag">
        {copy.splitOriginBadge(code)}
      </span>
    ) : null;
  };

  const casesCell = (req: Requirement) => {
    const entry = linked.byReq.get(req.id);
    if (!entry) {
      if (linked.status === "error") {
        return (
          <span
            className="req-cases-none"
            title={linked.reason || copy.linkedCasesLoadFailed}
          >
            —
          </span>
        );
      }
      // 加载中：占位与用例数胶囊同尺寸，数字到达时不跳版
      return (
        <span
          className="req-cases-skeleton"
          role="img"
          aria-label={copy.linkedCasesLoading}
        />
      );
    }
    // 胶囊汇总两组：功能用例（test-cases）+ UI 自动化用例（ui-automation，不可用时静默为 0）
    const uiTotal = Number(linked.uiByReq.get(req.id)?.total) || 0;
    const count = (Number(entry.total) || 0) + uiTotal;
    if (count <= 0) {
      return (
        <span className="req-cases-none" title={copy.linkedCasesNone}>
          —
        </span>
      );
    }
    // 有用例就是「跳转」入口：不在行内展开明细，点了经 host.navigate 过去
    return (
      <Button
        type="text"
        className="tag tag-btn req-cases-pill"
        title={copy.linkedCasesJump}
        onClick={(e) => {
          e.stopPropagation();
          void openLinkedCasesForReq(req.id);
        }}
      >
        {copy.linkedCasesCount(count)}
      </Button>
    );
  };

  const columns: ColumnsType<Requirement> = [
    {
      title: copy.colCode,
      key: "code",
      width: 110,
      sorter: true,
      sortOrder: tableSortOrder("code", sortBy, sortDir),
      sortDirections: SORT_DIRECTIONS,
      onCell: () => ({ className: "col-code" }),
      render: (_, r) => String(r.code || ""),
    },
    {
      title: copy.colTitle,
      key: "title",
      sorter: true,
      sortOrder: tableSortOrder("title", sortBy, sortDir),
      sortDirections: SORT_DIRECTIONS,
      render: (_, r) => (
        <div className="req-title-cell">
          <span className="req-title-text" title={r.title}>
            {r.title}
          </span>
          {changeChip(r)}
          {originChip(r)}
        </div>
      ),
    },
    {
      title: copy.colModule,
      key: "module",
      sorter: true,
      sortOrder: tableSortOrder("module", sortBy, sortDir),
      sortDirections: SORT_DIRECTIONS,
      render: (_, r) => (
        <span title={String(r.moduleName || "-")}>
          {String(r.moduleName || "-")}
        </span>
      ),
    },
    {
      title: copy.colPriority,
      key: "priority",
      width: 96,
      sorter: true,
      sortOrder: tableSortOrder("priority", sortBy, sortDir),
      sortDirections: SORT_DIRECTIONS,
      render: (_, r) => (
        <Tag
          color={
            r.priority === "P0"
              ? "error"
              : r.priority === "P1"
                ? "warning"
                : "processing"
          }
          style={{ fontWeight: 600, fontSize: 12 }}
        >
          {r.priority || "P1"}
        </Tag>
      ),
    },
    {
      title: copy.colCases,
      key: "cases",
      width: 110,
      // 关联用例数由 test-cases / ui-automation 跨插件汇总，无法在本插件 SQL 内排序。
      render: (_, r) => casesCell(r),
    },
    {
      title: copy.colOwner,
      key: "owner",
      sorter: true,
      sortOrder: tableSortOrder("owner", sortBy, sortDir),
      sortDirections: SORT_DIRECTIONS,
      render: (_, r) => String(r.owner || "-"),
    },
    {
      title: copy.colUpdated,
      key: "updated",
      sorter: true,
      sortOrder: tableSortOrder("updated", sortBy, sortDir),
      sortDirections: SORT_DIRECTIONS,
      render: (_, r) => (
        <span className="muted-sm">{formatTime(r.updatedAt)}</span>
      ),
    },
    {
      title: copy.colDocVer,
      key: "docver",
      sorter: true,
      sortOrder: tableSortOrder("docver", sortBy, sortDir),
      sortDirections: SORT_DIRECTIONS,
      render: (_, r) => {
        const v = String(r.documentVersion || "");
        return v ? (
          <span className="tag mono">{v}</span>
        ) : (
          <span className="muted-sm">-</span>
        );
      },
    },
    {
      title: copy.colVersion,
      key: "ver",
      sorter: true,
      sortOrder: tableSortOrder("ver", sortBy, sortDir),
      sortDirections: SORT_DIRECTIONS,
      render: (_, r) => {
        const v = String(r.projectVersionName || "");
        return v ? (
          <span className="tag mono">{v}</span>
        ) : (
          <span className="muted-sm">-</span>
        );
      },
    },
    {
      title: copy.colActions,
      key: "actions",
      width: 150,
      render: (_, r) => (
        <Space size={2} onClick={(e) => e.stopPropagation()}>
          <Button variant="text" color="primary" onClick={() => openEditor(r)}>
            {copy.actionEdit}
          </Button>
          <Button type="text" danger onClick={() => handleRowDelete(r)}>
            {copy.actionDelete}
          </Button>
        </Space>
      ),
    },
  ];
  const visibleColumns = linked.visible
    ? columns
    : columns.filter((c) => c.key !== "cases");

  const renderEmptyState = () => {
    const hasNarrowFilter = Boolean(
      keyword || priority || docVersionId || changeTag,
    );
    if (scopedDocs.length > 0 && !hasNarrowFilter) {
      let modName = "";
      if (filterModuleId) {
        for (const d of scopedDocs) {
          const hit = (d.modules || []).find((m) => m.id === filterModuleId);
          if (hit) {
            modName = hit.name;
            break;
          }
        }
      }
      return (
        <EmptyData
          variant="plain"
          module="requirements"
          title={
            modName
              ? copy.emptyNeedSplitModTitle(modName)
              : copy.emptyNeedSplitTitle
          }
          description={copy.emptyNeedSplitDesc}
        >
          <Button
            type="primary"
            icon={<Sparkles size={13} />}
            onClick={() =>
              onDocSplit(filterDocId, filterModuleId, docVersionId)
            }
          >
            {copy.aiSplit}
          </Button>
          <Button onClick={() => onDocReview("")}>{copy.docReview}</Button>
          <Button onClick={() => openEditor(null)}>{copy.newReq}</Button>
        </EmptyData>
      );
    }
    if (
      hasNarrowFilter ||
      filterDocId ||
      filterModuleId ||
      (host.scopePref === "current" && host.versionId)
    ) {
      return (
        <EmptyData
          variant="plain"
          module="requirements"
          title={copy.emptyFilteredTitle}
          description={copy.emptyFilteredDesc}
        >
          <Button onClick={clearFilters}>{copy.clearFilters}</Button>
          <Button type="primary" onClick={() => openEditor(null)}>
            {copy.newReq}
          </Button>
        </EmptyData>
      );
    }
    return (
      <EmptyData
        variant="plain"
        module="requirements"
        title={copy.emptyTitle}
        description={copy.emptyDesc}
      >
        <Button
          type="primary"
          onClick={() => onDocSplit(undefined, undefined, docVersionId)}
        >
          {copy.aiSplit}
        </Button>
        <Button onClick={() => openEditor(null)}>{copy.newReq}</Button>
      </EmptyData>
    );
  };

  const detailCasesEntry = detail ? linked.byReq.get(detail.id) || null : null;
  const detailUiCasesEntry = detail
    ? linked.uiByReq.get(detail.id) || null
    : null;
  const dialogs = (
    <>
      {dialog}
      <ReqEditorDialog
        open={editorOpen}
        editing={editingReq}
        docs={docs}
        versions={host.versions}
        versionNames={host.versionNames}
        defaults={editorDefaults}
        copy={copy}
        onClose={() => {
          setEditorOpen(false);
          setEditingReq(null);
        }}
        onSaved={handleEditorSaved}
      />
      <AppDialog
        open={batchVersionOpen}
        size="md"
        onClose={() => setBatchVersionOpen(false)}
        footer={
          <>
            <Button onClick={() => setBatchVersionOpen(false)}>
              {copy.cancel}
            </Button>
            <Button type="primary" onClick={() => void submitBatchVersion()}>
              {copy.confirm}
            </Button>
          </>
        }
        title={copy.batchAssignVersionTitle}
      >
        <p className="confirm-msg">
          {copy.batchAssignVersionDesc(selectedIds.size)}
        </p>
        <div className="field mt-12">
          <div className="field-label">{copy.projectVersion}</div>
          <Select
            style={{ width: "100%", marginTop: 4 }}
            value={batchVersionId}
            onChange={(v) => setBatchVersionId(String(v))}
            options={[
              { value: "", label: copy.unassignedVersion },
              ...host.versions
                .filter(
                  (v) => v.status !== "archived" || v.id === batchVersionId,
                )
                .map((v) => ({ value: v.id, label: v.name })),
            ]}
          />
        </div>
      </AppDialog>
      <AppDialog
        open={Boolean(moduleEdit)}
        size="md"
        onClose={() => setModuleEdit(null)}
        footer={
          <>
            <Button onClick={() => setModuleEdit(null)}>{copy.cancel}</Button>
            <Button type="primary" onClick={() => void submitModuleEdit()}>
              {copy.save}
            </Button>
          </>
        }
        title={copy.moduleEditTitle}
      >
        <Form form={moduleForm} layout="vertical">
          <Form.Item
            name="name"
            label={copy.lblModName}
            rules={[{ required: true, message: copy.moduleNameRequiredHint }]}
          >
            <Input maxLength={60} />
          </Form.Item>
          <Form.Item name="description" label={copy.lblModDesc}>
            <Input maxLength={300} />
          </Form.Item>
        </Form>
      </AppDialog>
      {detail ? (
        <ReqDetail
          req={detail}
          navInfo={navInfo}
          copy={copy}
          casesVisible={linked.visible}
          casesEntry={detailCasesEntry}
          uiCasesEntry={detailUiCasesEntry}
          casesStatus={
            linked.status === "error"
              ? "error"
              : detailCasesEntry
                ? "ready"
                : "loading"
          }
          casesReason={linked.reason}
          showCaseVersion={!(host.scopePref === "current" && host.versionId)}
          versionName={findVersionName}
          onBack={() => setDetail(null)}
          onPrev={() => navigateDetail(-1)}
          onNext={() => navigateDetail(1)}
          onEdit={() => openEditor(detail)}
          onDelete={() => handleRowDelete(detail)}
          onOpenCase={(caseId) => void openLinkedCase(caseId)}
        />
      ) : null}
    </>
  );

  return (
    <div
      style={{
        height: "100%",
        minHeight: 0,
        display: "flex",
        flexDirection: "column",
      }}
    >
      <div className="req-split" style={{ flex: "1 1 auto", minHeight: 0 }}>
        <aside className="req-side">
          <div className="req-side-scroll">
            <ReqTree
              docs={scopedDocs}
              filterDocId={filterDocId}
              filterModuleId={filterModuleId}
              docVersionId={docVersionId}
              expanded={expanded}
              reviewRunningIds={reviewRunningIds}
              splitRuns={restoredSplits}
              copy={copy}
              onSelectAll={handleSelectAll}
              onSelectDoc={handleSelectDoc}
              onSelectModule={handleSelectModule}
              onToggleExpand={toggleExpand}
              onViewDoc={(docId) => onDocView(docId)}
              onReviewDoc={(docId) => onDocReview(docId)}
              onSplitDoc={(docId) => onDocSplit(docId, undefined, docVersionId)}
              onSplitModule={(docId, modId) =>
                onDocSplit(docId, modId, docVersionId)
              }
              onEditModule={openModuleEdit}
              onDeleteModule={handleModuleDelete}
              onOpenSplitChat={(docId) => void openSplitChat(docId)}
            />
          </div>
        </aside>
        <section
          className="req-main-pane"
          style={{
            display: "flex",
            flexDirection: "column",
            minWidth: 0,
            minHeight: 0,
          }}
        >
          <div className="req-toolbar">
            <div className="req-toolbar-left">
              <Input
                allowClear
                prefix={<Search size={13} aria-hidden="true" />}
                placeholder={copy.searchPlaceholder}
                aria-label={copy.searchPlaceholder}
                value={keywordInput}
                onChange={(e) => setKeywordInput(e.target.value)}
                style={{ width: 220 }}
              />
              <Select
                aria-label="priority"
                value={priority}
                onChange={(v) => {
                  setPriority(String(v));
                  setPage(1);
                }}
                style={{ width: 136 }}
                options={[
                  { value: "", label: copy.allPriorities },
                  ...["P0", "P1", "P2"].map((p) => ({ value: p, label: p })),
                ]}
              />
              {docVersionOptions.length ? (
                <Select
                  aria-label={copy.ariaDocVerFilter}
                  value={docVersionId}
                  onChange={(v) => {
                    docVerTouchedRef.current = true;
                    setDocVersionId(String(v));
                    setPage(1);
                  }}
                  style={{ width: 190 }}
                  options={[
                    { value: "", label: copy.allDocVersions },
                    ...docVersionOptions,
                  ]}
                />
              ) : null}
              <Select
                aria-label={copy.ariaChangeTagFilter}
                value={changeTag}
                onChange={(v) => {
                  setChangeTag(String(v));
                  setPage(1);
                }}
                style={{ width: 136 }}
                options={[
                  { value: "", label: copy.allChangeTags },
                  ...Object.entries(copy.changeTags).map(([k, v]) => ({
                    value: k,
                    label: v,
                  })),
                ]}
              />
            </div>
            <div className="req-toolbar-right">
              {/* 批量操作条常显：未勾选时点击只提示（requireBatchSelection） */}
              <div className="batch-bar">
                <Button
                  onClick={() => {
                    if (requireBatchSelection()) {
                      setBatchVersionId(pvId);
                      setBatchVersionOpen(true);
                    }
                  }}
                >
                  {copy.batchAssignVersion}
                </Button>
                <Button danger onClick={handleBatchDelete}>
                  {copy.batchDelete}
                </Button>
              </div>
              <span className="batch-count">
                {copy.selectedCount(selectedIds.size)}
              </span>
              <span className="req-total-label">{copy.totalRows(total)}</span>
            </div>
          </div>
          <div
            className="req-table-wrap"
            role="region"
            aria-label={copy.colTitle}
            style={{ flex: "1 1 auto", minHeight: 0 }}
          >
            <Table<Requirement>
              rowKey="id"
              size="middle"
              loading={loading}
              columns={visibleColumns}
              dataSource={requirements}
              scroll={{ x: 'max-content' }}
              pagination={false}
              rowSelection={{
                selectedRowKeys: Array.from(selectedIds),
                onChange: (keys) =>
                  setSelectedIds(new Set(keys.map((k) => String(k)))),
                columnWidth: 40,
              }}
              onChange={(_, __, sorter) => {
                const single = Array.isArray(sorter) ? sorter[0] : sorter;
                const nextDir = sortDirFromTableOrder(single?.order);
                if (!single?.order) {
                  changeSort(sortBy, sortDir === "asc" ? "desc" : "asc");
                  return;
                }
                const field = single?.columnKey ?? single?.field ?? single?.column?.key;
                const nextKey = String(field ?? "");
                if (!nextKey || !nextDir) return;
                changeSort(nextKey as RequirementSortKey, nextDir);
              }}
              onRow={(record) => ({
                onClick: (e) => {
                  const target = e.target as HTMLElement;
                  if (target.closest(".ant-table-selection-column")) return;
                  void openDetail(record.id);
                },
                style: { cursor: "pointer" },
              })}
              locale={{ emptyText: renderEmptyState() }}
            />
          </div>
          <div className="req-pager">
            <div className="pager-info">
              {total > 0
                ? copy.pagerSummary(start, end, total, currentPage, pages)
                : ""}
            </div>
            <div className="pager-controls">
              <AppPagination
                current={currentPage}
                pageSize={pageSize}
                total={total}
                showSizeChanger
                onChange={(nextPage, nextPageSize) => {
                  if (nextPageSize !== pageSize) {
                    setPageSize(nextPageSize);
                    setPage(1);
                  } else {
                    setPage(nextPage);
                  }
                }}
              />
            </div>
          </div>
        </section>
      </div>
      {dialogs}
    </div>
  );
}
