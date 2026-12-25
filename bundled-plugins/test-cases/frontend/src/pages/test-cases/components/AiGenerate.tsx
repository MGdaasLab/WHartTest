import React, {
  useState,
  useEffect,
  useRef,
  useCallback,
  useMemo,
} from "react";
import {
  Button,
  List,
  Typography,
  Alert,
  Spin,
  Space,
  Progress,
  App as AntdApp,
} from "antd";
import { AppDialog, AppSearch } from "../../../components";
import { ReloadOutlined, PlayCircleOutlined } from "@ant-design/icons";
import { AiReqTree } from "./AiReqTree";
import {
  requirementsAvailable,
  createPickerSession,
  pickerLoadTree,
  attachRequirementSources,
  notifyCaseChanges,
  acknowledgeRequirementChanges,
  acknowledgeRequirementTags,
  prepare,
  resolveError,
  resolveWarning,
  pickerVersionLabel,
  openChatSession,
  currentScopeVersionId,
} from "../../../api";
import type { PickerSession } from "../../../api";
import type {
  RequirementCandidate,
  AiJobChatSession,
  AiJobView,
  Language,
} from "../../../types";
import type { Copy } from "../../../i18n";

interface Props {
  open: boolean;
  lang: Language;
  t: Copy;
  versionId: string;
  /** One-click sync: preset candidates (with changeReason) to generate without the picker. */
  syncRequest?: { candidates: RequirementCandidate[] } | null;
  onClose: () => void;
  onDone: () => void;
  /** 发起即关弹窗（统一其他插件口径）后，宿主 AI 对话面板打不开时请宿主把监视弹窗带回来。 */
  onHandoffFailed?: () => void;
}

type Step = "select" | "running" | "paused" | "result";

const POLL_MS = 2000;
/** 系统会话在批次开跑时才建（通常建任务后几百毫秒内）：出现之前对话面板开不出来，这段时间加密轮询。 */
const CHAT_WAIT_POLL_MS = 300;
/** 加密轮询的上限：任务迟迟没有产出会话（排队 / 冷却）时回到常规节奏，会话出现时照样打开面板。 */
const CHAT_WAIT_FAST_MS = 10000;
/** 任务读取（恢复 / 轮询 / 取全量）统一带的标记：服务端据此认出「服务端驱动」的页面——发现 running
 *  任务却没有执行器（执行器异常退出 / 重启前遗留）时重新拉起执行器，页面不会永远停在「生成中」。 */
const SERVER_DRIVER = { driver: "server" };

/** The worker always returns `{ ok, job }` (and may trim the job with `truncated`). */
function normalizeJob(raw: unknown): AiJobView | null {
  if (!raw || typeof raw !== "object") return null;
  const job = raw as AiJobView;
  if (!job.id) return null;
  return {
    ...job,
    batches: Array.isArray(job.batches)
      ? job.batches.map((batch) => ({
          ...batch,
          index: Number(batch.index) || 0,
        }))
      : [],
    chatSessions: readChatSessions(job.chatSessions),
    requirements: Array.isArray(job.requirements) ? job.requirements : [],
    items: Array.isArray(job.items) ? job.items : [],
    rejected: Array.isArray(job.rejected) ? job.rejected : [],
    warnings: Array.isArray(job.warnings) ? job.warnings : [],
    progress:
      job.progress && typeof job.progress === "object" ? job.progress : {},
  };
}

/** Only well-formed entries survive; batch order decides which session the conversation opens on. */
function readChatSessions(raw: unknown): AiJobChatSession[] {
  if (!Array.isArray(raw)) return [];
  return raw
    .filter(
      (item): item is AiJobChatSession =>
        Boolean(item) &&
        typeof item === "object" &&
        typeof (item as AiJobChatSession).sessionId === "string" &&
        Boolean((item as AiJobChatSession).sessionId.trim()),
    )
    .map((item) => ({
      batchIndex: Number(item.batchIndex) || 0,
      sessionId: item.sessionId.trim(),
    }))
    .sort((a, b) => a.batchIndex - b.batchIndex);
}

function readJob(response: unknown): AiJobView | null {
  const record =
    response && typeof response === "object"
      ? (response as { job?: unknown; truncated?: boolean })
      : null;
  const job = normalizeJob(record?.job);
  if (job && record?.truncated === true) job.truncated = true;
  return job;
}

function failedBatchCount(job: AiJobView | null): number {
  if (!job) return 0;
  const fromProgress = Number(job.progress?.failedBatches);
  if (Number.isFinite(fromProgress) && fromProgress > 0) return fromProgress;
  return (job.batches || []).filter((batch) => batch.status === "failed")
    .length;
}

function batchCounts(job: AiJobView | null) {
  const progress = job?.progress || {};
  const total = Number(progress.batchCount ?? job?.batches?.length ?? 0) || 0;
  const done = Number(progress.doneBatches ?? 0) || 0;
  const failed = Number(progress.failedBatches ?? 0) || 0;
  const generated = Number(progress.itemCount ?? job?.items?.length ?? 0) || 0;
  return { total, done, failed, generated };
}

/** WHTEST-2348: failed / interrupted batches carry a concrete reason — show it instead of a bare
 * count. Same messages (the interrupt reason is identical on every batch) collapse into one line. */
function collectBatchErrors(
  job: AiJobView | null,
  status: "failed" | "interrupted",
): string[] {
  const seen = new Set<string>();
  for (const batch of job?.batches || []) {
    if (batch.status !== status) continue;
    const reason = (batch.error || "").trim();
    if (reason && !seen.has(reason) && seen.size < 5) seen.add(reason);
  }
  return Array.from(seen);
}

export function AiGenerate({
  open,
  lang,
  t,
  versionId,
  syncRequest = null,
  onClose,
  onDone,
  onHandoffFailed,
}: Props) {
  const { message } = AntdApp.useApp();
  const [reqAvailable, setReqAvailable] = useState(false);
  const [session, setSession] = useState(() => createPickerSession());
  const [picked, setPicked] = useState<Map<string, RequirementCandidate>>(
    new Map(),
  );
  const [step, setStep] = useState<Step>("select");
  const [job, setJob] = useState<AiJobView | null>(null);
  const [error, setError] = useState("");
  const [warnings, setWarnings] = useState<string[]>([]);
  const [starting, setStarting] = useState(false);
  const [cancelling, setCancelling] = useState(false);
  const [resuming, setResuming] = useState(false);
  const pollRef = useRef<ReturnType<typeof setInterval>>();
  const pollingRef = useRef(false);
  const settledJobIdRef = useRef("");
  const settledSyncAckRef = useRef("");
  const syncStartedRef = useRef("");
  const syncIdsRef = useRef<string[]>([]);
  /** 在途任务归属的项目版本：任务读取 / 取消 / 续跑 / 丢弃 / 变更确认都钉在它上面，不随宿主
   * 版本范围切换漂移——按实时作用域查询会在切版本后查不到任务，弹窗被静默打回初始态。 */
  const jobVersionRef = useRef("");
  /** 一键同步的版本组队列与累计结果（版本范围挑选口径）：勾选可跨版本，生成按需求自身版本分组
   * 顺序建任务（任务管线单版本），组内批次并发不变。 */
  const syncQueueRef = useRef<
    Array<{ versionId: string; candidates: RequirementCandidate[] }>
  >([]);
  const syncTotalsRef = useRef({
    applied: 0,
    failed: 0,
    truncated: false,
    error: "",
    warnings: [] as string[],
  });
  const startSyncGroupRef = useRef<
    (group: { versionId: string; candidates: RequirementCandidate[] }) => Promise<void>
  >(async () => {});
  /** True while this dialog drives a freshly launched job (manual generation or one-click sync):
   * finishJob then drains the remaining version groups through the queue instead of closing after
   * the first group. Restoring an older stored job (no queue) keeps the single-job branch. */
  const queueModeRef = useRef(false);
  /** 本次发起（手动生成 / 一键同步）是否要在首个系统会话出现时把过程交给宿主的 AI 对话面板；
   * 收养旧任务、继续 / 重试、面板打不开时为 false，弹窗自己当进度监视。 */
  const chatHandoffRef = useRef(false);
  const chatWaitStartedRef = useRef(0);
  /** 上次看到的已写入条数（每个任务从 0 记起，见 refreshOnNewItems）。 */
  const writtenRef = useRef(0);
  /** 弹窗是「交给对话面板」后自动关掉的（不是用户关的）：多版本组队列照常续跑。 */
  const handedOffRef = useRef(false);
  const pollOnceRef = useRef<() => Promise<void>>(async () => {});
  /** 回调经 ref 透传：宿主每次渲染传新内联函数，避免把它的引用写进回调依赖。 */
  const onHandoffFailedRef = useRef<(() => void) | undefined>(undefined);
  onHandoffFailedRef.current = onHandoffFailed;

  /** The picker helper mutates its session object; copy it into state around each await so the
   * tree actually re-renders (otherwise the first load finished after mount and stayed blank). */
  const loadTree = useCallback(
    async (target: PickerSession, keyword: string) => {
      const pending = pickerLoadTree(target, keyword, {
        noDocument: t.noDocument,
        noModule: t.noModule,
      });
      setSession({ ...target });
      await pending;
      setSession({ ...target });
      // The picker hides deleted requirements, so a pick made before the deletion would sit in the
      // map invisible and impossible to uncheck — drop it once the fresh candidates report it.
      setPicked((prev) => {
        let changed = false;
        const next = new Map(prev);
        for (const [id] of prev) {
          if (target.items.get(id)?.changeTag === "deleted") {
            next.delete(id);
            changed = true;
          }
        }
        return changed ? next : prev;
      });
    },
    [t.noDocument, t.noModule],
  );

  const stopPolling = useCallback(() => {
    if (pollRef.current) {
      clearInterval(pollRef.current);
      pollRef.current = undefined;
    }
  }, []);

  useEffect(() => () => stopPolling(), [stopPolling]);

  const discardJob = useCallback(async (jobId: string) => {
    if (!jobId) return;
    try {
      await prepare("ai/job-discard", {
        jobId,
        driver: "server",
        ...(jobVersionRef.current ? { projectVersionId: jobVersionRef.current } : {}),
      });
    } catch {
      // Discard is idempotent; a failed cleanup is replaced by the next job-create.
    }
  }, []);

  /** Tool-mode writes bypass the page save API; their change marks are forwarded once per job.
   * After a one-click sync settles, the done batches' requirements get their changed marks
   * cleared — both the snapshot marks on linked cases and the requirement-side revision tags
   * (WHTEST-2228: the tag is a to-handle hint; generated cases mean handled). */
  const forwardSettledJob = useCallback(async (view: AiJobView | null) => {
    if (!view?.id) return;
    const terminal =
      view.status === "done" ||
      view.status === "partial" ||
      view.status === "cancelled" ||
      view.status === "failed";
    if (!terminal) return;
    if (settledJobIdRef.current !== view.id) {
      settledJobIdRef.current = view.id;
      await notifyCaseChanges(view.caseChanges);
    }
    const syncIds = syncIdsRef.current;
    if (!syncIds.length) return;
    const doneIds = new Set<string>();
    for (const batch of view.batches || []) {
      if (batch.status !== "done") continue;
      for (const id of batch.requirementIds || []) doneIds.add(String(id));
    }
    const ackIds = syncIds.filter((id) => doneIds.has(id));
    if (!ackIds.length) return;
    const ackKey = `${view.id}:${ackIds.join("|")}`;
    if (settledSyncAckRef.current === ackKey) return;
    settledSyncAckRef.current = ackKey;
    await acknowledgeRequirementChanges(ackIds, jobVersionRef.current);
    await acknowledgeRequirementTags(ackIds);
  }, []);

  const finishJob = useCallback(
    async (view: AiJobView) => {
      stopPolling();
      const failed = failedBatchCount(view);
      const items = Array.isArray(view.items) ? view.items : [];
      const generated = Number(view.progress?.itemCount ?? items.length) || 0;
      const incomplete = view.truncated === true || generated > items.length;
      const terminal = {
        ...view,
        truncated: view.truncated === true || incomplete,
      };
      setJob(terminal);
      setWarnings(
        (terminal.warnings || []).map((warning) =>
          resolveWarning(warning, t.warnings),
        ),
      );
      // 任务已落定：之后的收尾（变更通知 / 需求侧确认 / 列表刷新）都是尽力而为，任何一步出错都
      // 不能把弹窗留在「生成中」——轮询已停，留着就再也走不出去；一步失败也不挡下一步。
      const bestEffort = async (step: () => void | Promise<void>) => {
        try {
          await step();
        } catch {
          // 通知与刷新下次保存 / 落库通知会补上。
        }
      };
      await bestEffort(() => forwardSettledJob(terminal));
      await bestEffort(() => onDone());

      const hardStop =
        terminal.applyError ||
        failed > 0 ||
        terminal.status === "cancelled" ||
        terminal.truncated ||
        terminal.status === "failed";

      // 版本组队列（手动生成 / 一键同步同一口径）：本组落定先记账，队列非空就续跑下一版本组；
      // 全部组结束才进收尾 UI（无失败聚合计数后关闭，有失败留在结果页——末组明细 + 累计提示）。
      if (queueModeRef.current) {
        const totals = syncTotalsRef.current;
        totals.applied += Number(terminal.appliedCount) || items.length;
        totals.failed += failed;
        totals.truncated = totals.truncated || terminal.truncated;
        if (terminal.applyError && !totals.error) totals.error = terminal.applyError;
        for (const warning of terminal.warnings || []) {
          if (!totals.warnings.includes(warning)) totals.warnings.push(warning);
        }
        if (terminal.status === "interrupted") {
          setStep("paused");
          return;
        }
        if (terminal.status === "cancelled") {
          syncQueueRef.current = [];
        } else if (!hardStop && terminal.id) {
          // 本版本组全成功：当场丢弃任务行（与单组成功收尾同一口径）。
          await discardJob(terminal.id);
        }
        const next = syncQueueRef.current.shift();
        if (next) {
          await startSyncGroupRef.current(next);
          return;
        }
        if (!hardStop && !totals.error && totals.failed === 0 && !totals.truncated) {
          setJob(null);
          setStep("select");
          setPicked(new Map());
          if (totals.applied > 0) message.success(t.aiSavedToast(String(totals.applied)));
          else message.info(t.aiSavedExisting);
          onClose();
          return;
        }
        setStep("result");
        return;
      }

      if (terminal.status === "interrupted") {
        setStep("paused");
        return;
      }
      if (hardStop) {
        setStep("result");
        return;
      }
      // Complete success: results are already persisted by the tool calls; discard the job and
      // close the dialog with a toast (WHTEST-1143 keeps incomplete / partial jobs on the page).
      if (terminal.id) await discardJob(terminal.id);
      const saved = Number(terminal.appliedCount) || items.length;
      setJob(null);
      setStep("select");
      setPicked(new Map());
      if (saved > 0) message.success(t.aiSavedToast(String(saved)));
      else message.info(t.aiSavedExisting);
      onClose();
    },
    [stopPolling, forwardSettledJob, onDone, discardJob, message, t, onClose],
  );

  const armPoll = useCallback(
    (intervalMs: number, immediate: boolean) => {
      stopPolling();
      pollRef.current = setInterval(() => {
        void pollOnceRef.current();
      }, intervalMs);
      if (immediate) void pollOnceRef.current();
    },
    [stopPolling],
  );

  /** 首个系统会话就绪：弹出宿主的 AI 对话面板并聚焦这条会话。弹窗已在发起时关闭（统一其他
   * 插件口径，见 startSyncGroup）；面板打不开（没有对话权限 / 旧宿主 / 正在完整对话页）时
   * 请宿主把监视弹窗带回来，在途任务继续由后台轮询盯着。 */
  const handoffToChat = useCallback(async (view: AiJobView) => {
    // 只在本次发起还没交接过时生效：交接后（或收养旧任务 / 继续 / 重试）不再重复打开、不抢焦点。
    if (!chatHandoffRef.current) return;
    const sessionId = view.chatSessions?.[0]?.sessionId || "";
    if (!sessionId) {
      // 任务没产出会话就离开了运行态（创建后被拒 / 被中断）：不再等。
      if (view.status !== "running" && view.status !== "pending") {
        chatHandoffRef.current = false;
      }
      return;
    }
    chatHandoffRef.current = false;
    if (!(await openChatSession(sessionId))) {
      onHandoffFailedRef.current?.();
    }
  }, []);

  /** 轮询看到已写入条数变了就刷新列表：写工具落库的即时刷新走宿主实时通道，这里是它没接上
   *  （断线重连的空档 / 没有实时通道）时的兜底，最多晚一个轮询间隔。 */
  const refreshOnNewItems = useCallback(
    (view: AiJobView) => {
      const written = Number(view.progress?.itemCount ?? 0) || 0;
      if (written === writtenRef.current) return;
      const grew = written > writtenRef.current;
      writtenRef.current = written;
      if (grew) onDone();
    },
    [onDone],
  );

  const pollOnce = useCallback(async () => {
    if (pollingRef.current) return;
    pollingRef.current = true;
    const waitingForChat = chatHandoffRef.current;
    // 任务读取钉住创建时的版本：宿主版本范围切换不改在途任务的归属。
    const pinnedVersion = jobVersionRef.current;
    const versionPin = pinnedVersion ? { projectVersionId: pinnedVersion } : {};
    try {
      const res = await prepare("ai/job-get", { summary: true, ...SERVER_DRIVER, ...versionPin });
      const next = readJob(res);
      if (!next) {
        // 行没了（被同版本的新生成替换 / 已失效）：停轮询回选择步，并说明原因——
        // 静默回初始会让「任务还在跑」与页面状态对不上；弹窗未打开时用 Toast 说。
        stopPolling();
        setJob(null);
        setStep("select");
        const gone = t.errorCodes.job_replaced || t.errorCodes.job_not_found || t.errUnknown;
        if (handedOffRef.current) message.error(gone);
        else setError(gone);
        return;
      }
      setJob((prev) => ({
        ...next,
        truncated: prev?.truncated === true || next.truncated === true,
      }));
      // 等首个系统会话的加密轮询期间不触发（那段时间没有批次在写）；常规节奏下才做兜底刷新。
      if (!waitingForChat) refreshOnNewItems(next);
      if (next.status === "running" || next.status === "pending") {
        await handoffToChat(next);
        return;
      }
      chatHandoffRef.current = false;
      if (next.status === "interrupted") {
        stopPolling();
        setStep("paused");
        return;
      }
      const fullRes = await prepare("ai/job-get", { ...SERVER_DRIVER, ...versionPin });
      const full = readJob(fullRes) || next;
      try {
        await finishJob(full);
      } catch {
        // 轮询已随落定停下：收尾途中出错就直接进结果页，不能留在「生成中」。
        setStep("result");
      }
    } catch {
      // Transient poll error: keep the interval running; the runner keeps making progress.
    } finally {
      pollingRef.current = false;
      // 首个系统会话已出现、或加密等待到点：回到常规轮询节奏（会话晚些出现时照样打开面板）。
      if (
        waitingForChat &&
        pollRef.current &&
        (!chatHandoffRef.current ||
          Date.now() - chatWaitStartedRef.current > CHAT_WAIT_FAST_MS)
      ) {
        armPoll(POLL_MS, false);
      }
    }
  }, [stopPolling, finishJob, t, handoffToChat, refreshOnNewItems, armPoll, message]);
  pollOnceRef.current = pollOnce;

  /** 队列里下一版本组的任务创建：组内需求取原文快照后按该组自身版本建任务（prepare 对
   * 显式 projectVersionId 不再覆盖），创建失败清空剩余队列并留在结果页。 */
  const startSyncGroup = useCallback(
    async (group: { versionId: string; candidates: RequirementCandidate[] }) => {
      setStarting(true);
      setError("");
      // 本组任务钉住自己的版本：创建后的轮询与收尾动作都不随宿主版本范围切换。
      jobVersionRef.current = group.versionId;
      try {
        syncIdsRef.current = group.candidates.map((item) => item.id);
        const requirements = await attachRequirementSources(group.candidates);
        const res = await prepare("ai/job-create", {
          driver: "server",
          requirements,
          projectVersionId: group.versionId,
        });
        const created = readJob(res);
        if (!created)
          throw new Error(t.errorCodes.job_not_found || t.errUnknown);
        setJob(created);
        setStep("running");
        writtenRef.current = 0;
        if (chatHandoffRef.current) {
          // 统一其他插件的口径：发起即离开本弹窗，不展示「生成中」阶段——首个系统会话出现时
          // 由后台轮询弹出宿主的 AI 对话面板；面板打不开时经 onHandoffFailed 把监视弹窗带回来。
          handedOffRef.current = true;
          onClose();
        }
        // 刚发起、还没打开对话面板：先加密轮询等首个系统会话；其余情况按常规节奏。
        armPoll(
          chatHandoffRef.current ? CHAT_WAIT_POLL_MS : POLL_MS,
          chatHandoffRef.current,
        );
      } catch (e) {
        chatHandoffRef.current = false;
        syncQueueRef.current = [];
        const text = resolveError(e, t.errorCodes, lang);
        if (handedOffRef.current) {
          // 一键同步不经弹窗（发起即交给系统会话面板）：失败只有 Toast 可达。
          message.error(text);
          setError(text);
          setStep("select");
        } else {
          setError(text);
          setStep("result");
        }
        setJob(null);
      } finally {
        setStarting(false);
      }
    },
    [attachRequirementSources, t, lang, armPoll, message, onClose],
  );
  startSyncGroupRef.current = startSyncGroup;

  /** 开始生成 / 一键同步入口：勾选需求按自身项目版本分组（行内字段优先、空回退当前生效版本），
   * 组序按首次出现，逐组建任务——落库版本跟随需求自身版本，不再一律落进生效版本。 */
  const launchGenerate = useCallback(
    async (candidates: RequirementCandidate[]) => {
      if (!candidates.length) {
        setError(t.aiNoRequirements);
        return;
      }
      queueModeRef.current = true;
      // 每次发起只打开一次对话面板：落在首个产出系统会话的任务上（多版本组的后续任务不抢焦点）。
      chatHandoffRef.current = true;
      chatWaitStartedRef.current = Date.now();
      jobVersionRef.current = "";
      const groups = new Map<string, RequirementCandidate[]>();
      for (const item of candidates) {
        const version = item.projectVersionId || versionId;
        const list = groups.get(version);
        if (list) list.push(item);
        else groups.set(version, [item]);
      }
      syncQueueRef.current = [...groups].map(([vid, group]) => ({
        versionId: vid,
        candidates: group,
      }));
      syncTotalsRef.current = {
        applied: 0,
        failed: 0,
        truncated: false,
        error: "",
        warnings: [],
      };
      const first = syncQueueRef.current.shift();
      if (first) await startSyncGroupRef.current(first);
    },
    [versionId, t],
  );

  const restoreJob = useCallback(async () => {
    jobVersionRef.current = "";
    try {
      const res = await prepare("ai/job-get", { ...SERVER_DRIVER });
      const existing = readJob(res);
      if (!existing) {
        setJob(null);
        setStep("select");
        return;
      }
      // 收养在途任务：已写入的条数算既有，不当作新增触发刷新。后续轮询钉住它自己的版本
      // （读取命中时作用域必钉了某个版本，全部版本范围下 worker 会拒绝读取、走不到这里）。
      jobVersionRef.current = currentScopeVersionId();
      setJob(existing);
      // 收养在途任务：已写入的条数算既有，不当作新增触发刷新。
      writtenRef.current = Number(existing.progress?.itemCount ?? 0) || 0;
      setWarnings(
        (existing.warnings || []).map((warning) =>
          resolveWarning(warning, t.warnings),
        ),
      );
      if (
        existing.status === "running" ||
        existing.status === "pending" ||
        (existing.status === "done" &&
          !existing.applied &&
          !existing.applyError)
      ) {
        setStep("running");
        armPoll(POLL_MS, false);
      } else if (existing.status === "interrupted") {
        stopPolling();
        setStep("paused");
      } else {
        await finishJob(existing);
      }
    } catch {
      // No stored job: stay on the selection step.
    }
  }, [stopPolling, armPoll, finishJob, t]);

  const restoreRef = useRef<() => Promise<void>>(async () => {});
  restoreRef.current = restoreJob;

  useEffect(() => {
    if (!open) {
      // 交给对话面板 / 一键同步的后台运行不算用户关掉：队列与请求令牌都保留——
      // 令牌防住「同批需求重复确认再建一个任务顶掉在途任务」；用户手动关闭才放行重置。
      if (handedOffRef.current) return;
      syncStartedRef.current = "";
      queueModeRef.current = false;
      return;
    }
    if (pollRef.current) {
      // 面板交接失败后请宿主带回的监视弹窗：后台轮询还在盯在途任务——不重置交接 / 队列状态，
      // 也不走恢复读取（正在跑的轮询本身就是任务状态的来源）。
      return;
    }
    setError("");
    setWarnings([]);
    queueModeRef.current = false;
    handedOffRef.current = false;
    chatHandoffRef.current = false;
    if (syncRequest) return;
    void requirementsAvailable().then(setReqAvailable);
    const s = createPickerSession();
    setSession(s);
    void loadTree(s, "");
    // Call through a ref: the parent passes fresh inline callbacks every render, and including
    // restoreJob in the deps would re-query the stored job on every parent render.
    void restoreRef.current();
  }, [open, versionId, syncRequest, loadTree]); // eslint-disable-line react-hooks/exhaustive-deps

  // One-click sync hands the candidates over without opening this dialog at all: launch once per
  // request token, watch in the background, and let the chat drawer take the process (统一口径).
  useEffect(() => {
    if (!syncRequest) return;
    const candidates = syncRequest.candidates || [];
    const token = candidates.map((item) => item.id).join("|");
    if (!token) return;
    if (syncStartedRef.current === token) {
      // 同一批需求的重复确认：任务还在后台盯就不重复建任务，提示去面板看进度。
      if (pollRef.current) message.info(t.syncAlreadyRunning);
      return;
    }
    syncStartedRef.current = token;
    // 弹窗不参与本次发起：按「已交给面板」语义后台跑，队列与轮询不被打开状态重置。
    handedOffRef.current = true;
    setError("");
    setWarnings([]);
    setJob(null);
    setStep("running");
    setReqAvailable(true);
    setPicked(new Map(candidates.map((item) => [item.id, item])));
    void launchGenerate(candidates);
  }, [syncRequest, launchGenerate, message, t]);

  const cancelGenerate = async () => {
    if (!job?.id || cancelling) return;
    setCancelling(true);
    try {
      const res = await prepare("ai/job-cancel", {
        jobId: job.id,
        driver: "server",
        ...(jobVersionRef.current ? { projectVersionId: jobVersionRef.current } : {}),
      });
      const next = readJob(res);
      if (next && next.status !== "running" && next.status !== "pending") {
        await finishJob(next);
        return;
      }
      if (next) setJob(next);
      armPoll(POLL_MS, false);
    } catch (e) {
      // The job may have settled or been replaced; keep polling for the final status.
      setError(resolveError(e, t.errorCodes, lang));
      armPoll(POLL_MS, false);
    } finally {
      setCancelling(false);
    }
  };

  const resumeJob = async (retryFailed: boolean) => {
    if (!job?.id || resuming) return;
    setResuming(true);
    setError("");
    if (retryFailed) setWarnings([]);
    try {
      const res = await prepare("ai/job-resume", {
        jobId: job.id,
        driver: "server",
        ...(jobVersionRef.current ? { projectVersionId: jobVersionRef.current } : {}),
        ...(retryFailed ? { retryFailed: true } : {}),
      });
      const next = readJob(res);
      if (!next) throw new Error(t.errorCodes.job_not_found || t.errUnknown);
      setJob(next);
      setStep("running");
      armPoll(POLL_MS, false);
    } catch (e) {
      setError(resolveError(e, t.errorCodes, lang));
    } finally {
      setResuming(false);
    }
  };

  const repick = async () => {
    if (starting || resuming) return;
    const current = job;
    stopPolling();
    try {
      if (current?.id) {
        if (current.status === "running" || current.status === "interrupted") {
          await prepare("ai/job-cancel", {
            jobId: current.id,
            driver: "server",
            ...(jobVersionRef.current ? { projectVersionId: jobVersionRef.current } : {}),
          });
        } else {
          await prepare("ai/job-discard", {
            jobId: current.id,
            driver: "server",
            ...(jobVersionRef.current ? { projectVersionId: jobVersionRef.current } : {}),
          });
        }
      }
    } catch {
      // Cancel / discard failures still return to the selection step; the next job replaces it.
    }
    jobVersionRef.current = "";
    setJob(null);
    setStep("select");
    setPicked(new Map());
    setError("");
    setWarnings([]);
    const s = createPickerSession();
    setSession(s);
    if (syncRequest) {
      onClose();
      return;
    }
    void loadTree(s, "");
  };

  /** 开始生成（系统执行）：直接创建服务端生成任务（ai/job-create driver=server），由服务端
   * 任务执行器逐条需求独立回合生成并落库——每批在 AI 对话里是一条「系统 · 用例生成」会话。
   * 首个会话一开跑，过程就交给宿主的 AI 对话面板（弹出并聚焦，思考 / 工具调用 / 结果都在那里
   * 看），弹窗自动关闭、后台继续盯任务收尾；面板打不开时弹窗自己当进度监视（切走页面 / 关弹窗
   * 任务照常继续，重开弹窗收养在途任务）。不经宿主主对话转交：不产生额外的用户会话，也不把
   * 通用对话提示词与 SOP 前置核查卷进生成。 */
  const startGenerate = async () => {
    if (starting) return;
    if (picked.size === 0) {
      setError(t.aiNoRequirements);
      return;
    }
    setError("");
    await launchGenerate(Array.from(picked.values()));
  };

  /** Tree check events cover every visible leaf (a parent check flips all of them); picks hidden
   * by the current keyword search stay untouched in the map. */
  const applyPick = useCallback(
    (ids: string[], checked: boolean) => {
      setPicked((prev) => {
        const next = new Map(prev);
        for (const id of ids) {
          if (checked) {
            const candidate = session.items.get(id);
            if (candidate) next.set(id, candidate);
          } else {
            next.delete(id);
          }
        }
        return next;
      });
    },
    [session.items],
  );

  const pickedIds = useMemo(() => new Set(picked.keys()), [picked]);

  /** 全部版本范围下勾选行的版本标签（当前版本范围返回空、不显示）：行自带展示名优先，
   * 回退宿主版本映射与原始 id，无版本显示「未分配版本」。 */
  const versionLabel = useCallback(
    (reqId: string) => {
      const item = session.items.get(reqId);
      return item ? pickerVersionLabel(item, t.reqNoVersion) : "";
    },
    [session.items, t.reqNoVersion],
  );

  const counts = batchCounts(job);
  const progressPct =
    counts.total > 0
      ? Math.round(((counts.done + counts.failed) / counts.total) * 100)
      : 0;
  const isSync = Boolean(syncRequest);
  const failed = failedBatchCount(job);
  const failedReasons = useMemo(() => collectBatchErrors(job, "failed"), [job]);
  const interruptedReasons = useMemo(
    () => collectBatchErrors(job, "interrupted"),
    [job],
  );

  /** WHTEST-2348: the concrete per-batch reasons, deduplicated, under the step's alert. */
  const renderReasons = (reasons: string[]) =>
    reasons.length > 0 ? (
      <ul style={{ margin: "4px 0 0", paddingLeft: 18, textAlign: "left" }}>
        {reasons.map((reason) => (
          <li key={reason}>
            <Typography.Text type="secondary" style={{ fontSize: 12 }}>
              {reason}
            </Typography.Text>
          </li>
        ))}
      </ul>
    ) : null;

  return (
    <AppDialog
      title={isSync ? t.syncChangedTitle : t.aiGenerateTitle}
      open={open}
      onClose={onClose}
      size="md"
      footer={
        step === "select" ? (
          <Space>
            <Button onClick={onClose}>{t.cancel}</Button>
            <Button
              type="primary"
              onClick={startGenerate}
              loading={starting}
              disabled={picked.size === 0}
            >
              {t.startGenerate}
            </Button>
          </Space>
        ) : step === "running" ? (
          <Space>
            <Button onClick={onClose} disabled={starting}>
              {t.close}
            </Button>
            <Button
              danger
              onClick={cancelGenerate}
              loading={cancelling}
              disabled={starting}
            >
              {cancelling ? t.aiCancelling : t.aiCancelRun}
            </Button>
          </Space>
        ) : step === "paused" ? (
          <Space>
            <Button onClick={repick} disabled={resuming}>
              {t.repick}
            </Button>
            <Button onClick={onClose}>{t.close}</Button>
            <Button
              type="primary"
              icon={<PlayCircleOutlined />}
              onClick={() => void resumeJob(false)}
              loading={resuming}
            >
              {t.aiContinueRun}
            </Button>
          </Space>
        ) : (
          <Space>
            <Button onClick={repick} disabled={resuming}>
              {t.repick}
            </Button>
            {failed > 0 && (
              <Button
                icon={<ReloadOutlined />}
                onClick={() => void resumeJob(true)}
                loading={resuming}
              >
                {t.aiRetryFailed(String(failed))}
              </Button>
            )}
            <Button type="primary" onClick={onClose}>
              {t.close}
            </Button>
          </Space>
        )
      }
    >
      {error && (
        <Alert
          type="error"
          message={error}
          showIcon
          style={{ marginBottom: 12 }}
        />
      )}
      {warnings.length > 0 && (
        <Alert
          type="warning"
          message={warnings.join("; ")}
          showIcon
          style={{ marginBottom: 12 }}
        />
      )}

      {!reqAvailable && step === "select" && !isSync && (
        <Alert type="warning" message={t.reqPickerUnavailable} showIcon />
      )}

      {step === "select" && reqAvailable && (
        <>
          <Typography.Text strong style={{ display: "block", marginBottom: 8 }}>
            {t.pickRequirements} ({t.aiPickedCount(String(picked.size))})
          </Typography.Text>
          <AppSearch
            allowClear
            placeholder={t.searchRequirements}
            onSearch={(kw) => {
              void loadTree(session, kw);
            }}
            style={{ marginBottom: 8 }}
          />
          <div
            style={{
              maxHeight: 300,
              overflow: "auto",
              border: "1px solid var(--border)",
              borderRadius: 6,
              padding: 8,
            }}
          >
            {session.loading && (
              <div style={{ textAlign: "center", padding: 12 }}>
                <Spin />
              </div>
            )}
            {session.error && (
              <Typography.Text type="danger" style={{ fontSize: 12 }}>
                {session.error}
              </Typography.Text>
            )}
            {!session.loading && !session.error && (
              <AiReqTree
                tree={session.tree}
                pickedIds={pickedIds}
                onToggle={applyPick}
                t={t}
                versionLabel={versionLabel}
              />
            )}
            {session.capped && (
              <Typography.Text
                type="secondary"
                style={{ fontSize: 12, display: "block", padding: "4px 8px" }}
              >
                {t.reqPickerCapped(
                  String(session.fetched),
                  String(session.total),
                )}
              </Typography.Text>
            )}
          </div>
        </>
      )}

      {step === "running" && (
        <div style={{ textAlign: "center", padding: 24 }}>
          {/* <PlayCircleOutlined style={{ fontSize: 32, color: 'var(--accent)', marginBottom: 8 }} /> */}
          <Spin />
          <Typography.Title level={5} style={{ marginBottom: 4 }}>
            {t.aiGenerating}
          </Typography.Title>
          <br />
          {counts.total > 0 && (
            <>
              {/* <Progress percent={progressPct} style={{ maxWidth: 300, margin: '8px auto' }} /> */}
              <Typography.Text type="secondary">
                {t.aiProgress(
                  String(counts.done + counts.failed),
                  String(counts.total),
                  String(counts.generated),
                )}
              </Typography.Text>
            </>
          )}
        </div>
      )}

      {step === "paused" && (
        <div style={{ textAlign: "center", padding: 24 }}>
          <Alert
            type="warning"
            showIcon
            message={t.aiPausedTitle}
            description={
              <>
                {counts.total > 0 && (
                  <div>
                    {t.aiProgress(
                      String(counts.done + counts.failed),
                      String(counts.total),
                      String(counts.generated),
                    )}
                  </div>
                )}
                {interruptedReasons.length > 0 &&
                  renderReasons(interruptedReasons)}
              </>
            }
          />
        </div>
      )}

      {step === "result" && (
        <div>
          <Alert
            type="warning"
            showIcon
            message={
              job?.applyError
                ? `${t.aiApplyError}${job.applyError}`
                : job?.status === "cancelled"
                  ? t.aiCancelled
                  : isSync
                    ? t.syncResult(String(job?.items?.length || 0))
                    : job?.status === "done" && !failed
                      ? t.aiSavedExisting
                      : t.aiPartial
            }
            description={
              <>
                {job?.truncated ? <div>{t.aiTruncatedNotice}</div> : null}
                {renderReasons(failedReasons)}
              </>
            }
            style={{ marginBottom: 12 }}
          />
          {/* WHTEST-2199：部分批次失败时只留失败提示与重试入口，不再罗列已成功生成的用例。 */}
          {failed > 0 ? null : job?.items && job.items.length > 0 ? (
            <List
              dataSource={job.items.slice(0, 20)}
              renderItem={(item) => (
                <List.Item>
                  <Typography.Text style={{ fontSize: 12 }} ellipsis>
                    {item.code} — {item.title}
                  </Typography.Text>
                </List.Item>
              )}
            />
          ) : (
            <Typography.Text type="secondary">{t.aiSavedNone}</Typography.Text>
          )}
          <Typography.Paragraph
            type="secondary"
            style={{ fontSize: 13, marginTop: 8, marginBottom: 0 }}
          >
            {t.aiResultHint}
          </Typography.Paragraph>
        </div>
      )}
    </AppDialog>
  );
}
