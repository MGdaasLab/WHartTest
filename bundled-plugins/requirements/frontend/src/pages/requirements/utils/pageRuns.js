'use strict';

  // 评审 / 需码对照「进行中」状态的纯逻辑（不依赖 DOM）：服务端运行行的租期判定、进度归一化，
  // 以及从落库行恢复出来的页面条目（WHTEST-1256 / 1260 / 1274）。

  // 与拆分任务同一租期（服务端 store.SPLIT_JOB_LEASE_SECONDS = 150 秒）：本页有进行中的评审 / 对照时
  // 每 HEARTBEAT_MS 重存一次 running 刷新 updated_at；超过租期的行是「上次离开页面被打断」的孤儿行
  // （页面切走后 iframe 被销毁，模型调用无人收尾，不可能再有结果）。后台标签页的定时器会被浏览器节流到
  // 约一分钟一拍，租期必须容得下被节流的心跳。
  const LEASE_MS = 150 * 1000;
  const HEARTBEAT_MS = 20 * 1000;
  // 转交占位（handoffPending）的更短存活窗：这类行合法的未认领期只有「会话首响应前」的一段
  // （工具认领后续租就接管了行）。认领前的行没有任何人续租——会话在工具认领前被停止 / 出错 /
  // 停在审批上时，那一行会卡住同范围的重新发起；90 秒足以覆盖最慢的模型首响应，超过即按孤儿
  // 收敛（对账删行 / 发起侧不再判 busy），不再等满 150 秒。
  const PENDING_HANDOFF_LEASE_MS = 90 * 1000;

  function str(value) {
    return value === undefined || value === null ? '' : String(value);
  }

  // 时间戳统一成毫秒：服务端行是 ISO 字符串（秒级）；无法解析按 0 处理（视作最旧，绝不误报「进行中」）。
  function toMillis(value) {
    if (typeof value === 'number') return Number.isFinite(value) ? value : 0;
    if (value instanceof Date) return value.getTime();
    const text = str(value).trim();
    if (!text) return 0;
    if (/^-?\d+(\.\d+)?$/.test(text)) return Number(text);
    const parsed = Date.parse(text);
    return Number.isFinite(parsed) ? parsed : 0;
  }

  // 服务端运行行归一化；畸形行（缺 kind / runKey）返回 null。
  function normRun(row) {
    if (!row || typeof row !== 'object') return null;
    const kind = str(row.kind);
    const runKey = str(row.runKey);
    if (!kind || !runKey) return null;
    return {
      kind,
      runKey,
      status: str(row.status) || 'running',
      progress: row.progress && typeof row.progress === 'object' ? row.progress : null,
      startedAt: str(row.startedAt),
      updatedAtMs: toMillis(row.updatedAt) || toMillis(row.startedAt),
    };
  }

  // 租期内的 running 算「进行中」（发起页的心跳续着）；超过租期的是孤儿行，按过期处理。
  // 未被认领的转交占位（handoffPending）按更短的 PENDING_HANDOFF_LEASE_MS 判活。
  function isLiveRun(run, nowMs, leaseMs = LEASE_MS) {
    if (!run || run.status !== 'running') return false;
    const pending = Boolean(run.progress && run.progress.handoffPending);
    const baseLease = pending ? Math.min(LEASE_MS, PENDING_HANDOFF_LEASE_MS) : LEASE_MS;
    const lease = Number.isFinite(Number(leaseMs)) && Number(leaseMs) >= 0 ? Number(leaseMs) : LEASE_MS;
    const effective = pending ? Math.min(baseLease, lease) : lease;
    const now = toMillis(nowMs) || Date.now();
    // 时间读不出来的行按最旧处理：宁可如实显示「上次未完成」，不误报进行中
    if (!run.updatedAtMs) return false;
    return now - run.updatedAtMs <= effective;
  }

  // 服务端运行行分拣：live 的恢复显示，stale 的孤儿行由调用方顺手删掉，别让它们一直躺在列表里。
  // terminal 是 stale 的子集视图（done / failed / cancelled 终态行，对话侧工具回写，t-1135）：
  // 调用方要先消费终态（成功回读产物 / 失败中断给可读原因）再清理，不能当孤儿盲删——
  // 「running 且超租期」才是真孤儿（WHTEST-2399 / 2403：占位行租期由对话侧工具续约后的对账口径）。
  function partitionRuns(rows, nowMs, leaseMs = LEASE_MS) {
    const live = [];
    const stale = [];
    const terminal = [];
    for (const raw of Array.isArray(rows) ? rows : []) {
      const run = normRun(raw);
      if (!run) continue;
      if (isLiveRun(run, nowMs, leaseMs)) {
        live.push(run);
      } else {
        stale.push(run);
        if (run.status !== 'running') terminal.push(run);
      }
    }
    return { live, stale, terminal };
  }

  const REVIEW_TASK_STATUSES = new Set(['queued', 'running', 'done', 'failed', 'stopped']);

  // 评审进度归一化（落库与恢复共用一份口径）：维度任务只留展示字段，状态出白名单按 queued 处理，
  // 任务 id 缺失的丢弃——恢复出来的进度条必须能对上维度 id，不能把脏数据画成进度。
  function reviewProgress(progress) {
    const rawTasks = progress && Array.isArray(progress.tasks) ? progress.tasks : [];
    const tasks = [];
    const seen = new Set();
    for (const t of rawTasks) {
      const id = str(t && t.id).trim();
      if (!id || seen.has(id)) continue;
      seen.add(id);
      const status = REVIEW_TASK_STATUSES.has(str(t && t.status)) ? str(t.status) : 'queued';
      tasks.push({
        id,
        name: str(t && t.name),
        description: str(t && t.description),
        status,
      });
    }
    const concurrencyRaw = Number(progress && progress.concurrency);
    return {
      tasks,
      merging: Boolean(progress && progress.merging),
      concurrency:
        Number.isFinite(concurrencyRaw) && concurrencyRaw >= 1 && concurrencyRaw <= 6
          ? Math.round(concurrencyRaw)
          : 0,
    };
  }

  // 内存里的评审运行条目 → 落库 progress（只存展示所需的字段，结果正文不进这份表）
  function reviewProgressPayload(runEntry) {
    const tasks = Array.isArray(runEntry && runEntry.tasks) ? runEntry.tasks : [];
    return {
      tasks: tasks.map((t) => ({
        id: str(t && t.id),
        name: str(t && t.name),
        description: str(t && t.description),
        status: REVIEW_TASK_STATUSES.has(str(t && t.status)) ? str(t.status) : 'queued',
      })),
      merging: Boolean(runEntry && runEntry.merging),
      concurrency: Number(runEntry && runEntry.concurrency) || 0,
    };
  }

  // 落库的评审运行行 → 页面内存里的恢复条目（renderDocReviewBody 的 running 分支直接可用）。
  // 只有还活着的运行才恢复；一个任务都没有的行恢复不出进度，返回 null（调用方顺手删掉它）。
  function restoredReviewEntry(run) {
    if (!run || run.kind !== 'doc_review' || run.status !== 'running') return null;
    const progress = reviewProgress(run.progress);
    if (!progress.tasks.length) return null;
    return {
      startedAt: toMillis(run.startedAt) || run.updatedAtMs || Date.now(),
      concurrency: progress.concurrency || 3,
      merging: progress.merging,
      stopRequested: false,
      tasks: progress.tasks,
      // 恢复条目不是本页在跑的：不能停（停止够不到发起页那次生成），到租期按孤儿行处理
      restored: true,
      persistedUpdatedAtMs: run.updatedAtMs,
    };
  }

  // 对照进度归一化：只带模式与文档，恢复时用来提示「哪一次对照在进行中」。
  function compareProgress(progress) {
    return {
      mode: progress && progress.mode === 'full' ? 'full' : 'incremental',
      documentId: str(progress && progress.documentId),
    };
  }

  // 拆解占位进度归一化：恢复条目只关心转交映射——handoffId 存在徽标才可点回宿主对话。
  function splitProgress(progress) {
    return { handoffId: str(progress && progress.handoffId) };
  }

  // 落库的对照运行行是否对应当前选择的对照键（恢复显示只在键对上时出现）
  function restoredAlignRun(rows, runKey, nowMs, leaseMs = LEASE_MS) {
    const key = str(runKey);
    if (!key) return null;
    const { live } = partitionRuns(rows, nowMs, leaseMs);
    return live.find((run) => run.kind === 'compare_align' && run.runKey === key) || null;
  }

  const api = {
    LEASE_MS,
    HEARTBEAT_MS,
    PENDING_HANDOFF_LEASE_MS,
    toMillis,
    normRun,
    isLiveRun,
    partitionRuns,
    reviewProgress,
    reviewProgressPayload,
    restoredReviewEntry,
    compareProgress,
    splitProgress,
    restoredAlignRun,
  };

export default api;
