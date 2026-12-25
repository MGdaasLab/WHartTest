'use strict';

  // 单次提交影响分析的纯逻辑（不依赖 DOM）：行键、文件证据口径（逐提交取数 / 按变更集归属 / 退回）、
  // 请求投影、行级状态机、请求链（含分批与汇总的进度）与复制。
  // （apps/web/tests/requirementsCommitImpact.test.ts）。缓存键与过期口径在服务端 commit_impact.py。

  const SHORT_SHA_LEN = 7;
  const STATUSES = ['added', 'modified', 'deleted'];
  // 基座逐提交接口的状态枚举（A / M / D / R）→ 清单口径的词
  const STATUS_ALIASES = { a: 'added', m: 'modified', d: 'deleted', r: 'renamed' };
  // 分页取数：每页 80 个文件、至多 500 页（4 万个文件兜底，正常提交远用不到）；游标不前进即视为异常退回
  const PAGE_SIZE = 80;
  const MAX_PAGES = 500;

  function str(value) {
    return value === undefined || value === null ? '' : String(value);
  }

  // 仓库标识：已解除关联（repoId 为空）的仓库只剩名称。fork 共享历史时同一个提交会出现在多个仓库下，
  // 所以行键必须带仓库，不能只用 SHA。
  function repoKeyOf(commit) {
    const id = str(commit && commit.repoId).trim();
    return id ? 'id:' + id : 'name:' + str(commit && commit.repoName).trim();
  }

  /** 行键 = 仓库 × 完整提交 SHA（服务端缓存键的仓库 / 提交两维与之相同）。 */
  function keyOf(commit) {
    return repoKeyOf(commit) + '@' + str(commit && commit.sha).trim().toLowerCase();
  }

  function shortSha(sha) {
    return str(sha).trim().toLowerCase().slice(0, SHORT_SHA_LEN);
  }

  /** 提交时间是 epoch 秒（1970 年前的提交是负数）；拿不到或超出 Date 能表示的范围时返回空串。 */
  function commitIsoTime(commit) {
    const raw = commit && commit.commitTime;
    if (raw === undefined || raw === null || raw === '' || !Number.isFinite(Number(raw))) return '';
    const date = new Date(Number(raw) * 1000);
    return Number.isNaN(date.getTime()) ? '' : date.toISOString();
  }

  /**
   * 按版本变更集归属的文件证据（退回口径）：版本变更集的 files 是整个版本范围的净变化、不带提交归属
   * （docs/PROJECT-CONFIG.md §12）：
   * - basis 'commit'：变更集没有截断，且该仓库在这个范围里只有这一条提交 → 这些文件就是本次提交的改动；
   * - basis 'range'：范围内还有别的提交（或变更集被截断、条数不可信）→ 文件无法归属，一条都不给，
   *   免得把别的提交的改动算到这一次头上。
   */
  function fileEvidence(changeset, commit) {
    const cs = changeset && typeof changeset === 'object' ? changeset : {};
    const repoKey = repoKeyOf(commit);
    const sameRepo = (item) => Boolean(item) && repoKeyOf(item) === repoKey;
    const siblings = (Array.isArray(cs.commits) ? cs.commits : []).filter(sameRepo);
    const attributable = !cs.truncated && siblings.length === 1;
    const files = attributable
      ? (Array.isArray(cs.files) ? cs.files : [])
          .filter((f) => f && typeof f === 'object' && sameRepo(f))
          .map((f) => ({
            path: str(f.path),
            status: STATUSES.includes(f.status) ? f.status : 'modified',
          }))
      : [];
    return {
      basis: attributable ? 'commit' : 'range',
      commitCount: siblings.length,
      files,
      truncated: Boolean(cs.truncated),
    };
  }

  /** 基座逐提交接口的文件条目 → 允许下发的形态：路径 / 改动类型 / 增删行数 / 二进制 / 代码改动原文。 */
  function normalizeChangeFile(item) {
    if (!item || typeof item !== 'object') return null;
    const path = str(item.path).trim();
    if (!path) return null;
    const status = STATUS_ALIASES[str(item.status).trim().toLowerCase()] || 'modified';
    const count = (value) => {
      const n = Number(value);
      return Number.isFinite(n) && n >= 0 ? Math.trunc(n) : 0;
    };
    const patch = typeof item.patch === 'string' ? item.patch : '';
    // 二进制（含 NUL 字节）没有可做行级 diff 的文本内容：只给路径、改动类型与增删行数——物理事实，不是限制
    const binary = item.binary === true || patch.indexOf('\u0000') !== -1;
    const file = {
      path,
      status,
      additions: count(item.additions),
      deletions: count(item.deletions),
      binary,
      patch: binary ? '' : patch,
    };
    if (item.previousPath) file.previousPath = str(item.previousPath).trim();
    if (item.patchTruncated === true) file.patchTruncated = true;
    return file;
  }

  /**
   * 经宿主桥按游标取全「本次提交的文件改动」：GET …/repos/{repoId}/commits/{sha}/changes，
   * offset / limit 按文件分页、响应带 nextOffset 与 totals；单个超大文件的 diff 还会按 patchOffset
   * 字节游标切页（响应带 nextPatchOffset、nextOffset 停在同一文件）：续页请求带同一 offset + patchOffset，
   * 把 patch 片段拼回同一条记录，片段取完才按 nextOffset 翻到下一个文件。分页只是为了过通道，
   * 取完所有页再分析，不丢内容（2026-12-10 用户裁决：直接全部发送，提交里是什么就是什么）。
   * 桥不支持（宿主没实现 commitSha）或任何一步失败 → { ok: false, code, reason }，按退回口径继续，
   * 不改 成失败：原因随请求走、结果里写明。
   */
  async function fetchCommitChanges(bridge, commit, { lang = 'zh' } = {}) {
    const B = bridge || null;
    const sha = str(commit && commit.sha).trim().toLowerCase();
    const repoId = str(commit && commit.repoId).trim();
    if (!B || (typeof B.getCommitChanges !== 'function' && typeof B.rpc !== 'function')) {
      return {
        ok: false,
        code: 'unsupported',
        reason:
          lang === 'en'
            ? "the host bridge does not support fetching a single commit's changes"
            : '宿主桥不支持按提交取文件改动',
      };
    }
    if (!sha || !repoId) {
      return {
        ok: false,
        code: 'invalid',
        reason: lang === 'en' ? 'missing commit SHA or repository id' : '缺少提交 SHA 或仓库 ID',
      };
    }
    const files = [];
    let truncated = false;
    let truncationReason = '';
    let filesTotal = null;
    let offset = 0;
    // 单个超大文件的 diff 基座会按 patchOffset 字节游标切成多页（单页 JSON ≤ 1 MiB）：
    // 此时 nextOffset 停在同一文件序号，必须带 nextPatchOffset 续页、把 patch 片段拼回同一条记录；
    // 只按 nextOffset 前进时才视为翻到下一个文件，所以这里不按路径去重、按游标推进判断。
    let patchOffset = 0;
    for (let page = 0; page < MAX_PAGES; page += 1) {
      let res;
      try {
        const params = { repoId, commitSha: sha, offset, limit: PAGE_SIZE };
        if (patchOffset > 0) params.patchOffset = patchOffset;
        res = await B.getCommitChanges(params);
      } catch (err) {
        const message = str((err && err.message) || err);
        // 宿主页面没实现这条桥方法（旧宿主 / 桥不支持 commitSha）：按「不支持」退回，而不是当成取数失败
        if (message.indexOf('Unsupported host RPC method') !== -1) {
          return {
            ok: false,
            code: 'unsupported',
            reason:
              lang === 'en'
                ? "the host bridge does not support fetching a single commit's changes"
                : '宿主桥不支持按提交取文件改动',
          };
        }
        return {
          ok: false,
          code: 'failed',
          reason: (lang === 'en' ? 'fetching failed: ' : '取数失败：') + message,
        };
      }
      if (!res || typeof res !== 'object' || !Array.isArray(res.files)) {
        return {
          ok: false,
          code: 'invalid',
          reason: lang === 'en' ? 'the changes response was malformed' : '文件改动响应格式不正确',
        };
      }
      if (filesTotal === null && res.totals && Number.isFinite(Number(res.totals.files))) {
        filesTotal = Math.trunc(Number(res.totals.files));
      }
      if (res.truncated === true) {
        truncated = true;
        truncationReason = str(res.truncationReason).slice(0, 200);
      }
      for (const item of res.files) {
        const file = normalizeChangeFile(item);
        if (!file) continue;
        const last = files.length > 0 ? files[files.length - 1] : null;
        if (patchOffset > 0 && last && file.path === last.path) {
          // 同一文件的 patch 续页：片段按到达顺序拼回这一条记录，元数据以首页为准
          last.patch += file.patch;
          if (file.patchTruncated === true) last.patchTruncated = true;
          continue;
        }
        files.push(file);
      }
      const nextPatchOffset = Number(res.nextPatchOffset);
      if (Number.isFinite(nextPatchOffset) && nextPatchOffset > 0) {
        // 还没取完当前文件的 diff：offset 停在同一文件，只推进 patchOffset（此时 nextOffset 不前进是正常的）
        patchOffset = Math.trunc(nextPatchOffset);
        continue;
      }
      patchOffset = 0;
      const next = res.nextOffset;
      if (next === undefined || next === null || next === '') break;
      const nextOffset = Number(next);
      if (!Number.isFinite(nextOffset) || nextOffset <= offset) {
        return {
          ok: false,
          code: 'cursor',
          reason:
            lang === 'en'
              ? 'the changes cursor did not advance, so not every page could be fetched'
              : '文件改动的分页游标没有前进，未能取全',
        };
      }
      offset = Math.trunc(nextOffset);
    }
    return { ok: true, files, truncated, truncationReason, filesTotal };
  }

  /**
   * 发给 worker 的基础请求：逐字段白名单投影。作者 / 提交者姓名与邮箱、父提交 SHA 一律不带；
   * 文件证据（逐提交的代码改动或按变更集归属的路径清单）由 analyze 在请求前合并进来。
   * commitCountInRepo 取自变更集里同仓库的提交数（服务端退回口径按它判定文件能否归属）。
   */
  function buildRequest({
    commit,
    changeset,
    basePvId,
    targetPvId,
    basePvName,
    targetPvName,
    lang = 'zh',
    force = false,
  } = {}) {
    const legacy = fileEvidence(changeset, commit);
    const commitTime = commit && commit.commitTime;
    const time =
      commitTime !== undefined && commitTime !== null && commitTime !== '' && Number.isFinite(Number(commitTime))
        ? Math.trunc(Number(commitTime))
        : null;
    const request = {
      commitSha: str(commit && commit.sha).trim().toLowerCase(),
      repoId: str(commit && commit.repoId).trim(),
      repoName: str(commit && commit.repoName).trim(),
      commitSummary: str(commit && commit.summary),
      commitTime: time,
      // 父提交只用来判断是不是合并提交（按第一个父提交比较），SHA 本身不下发
      parentCount: commit && Array.isArray(commit.parents) ? commit.parents.length : 0,
      commitCountInRepo: legacy.commitCount,
      files: legacy.files,
      baseProjectVersionId: str(basePvId).trim(),
      targetProjectVersionId: str(targetPvId).trim(),
      baseProjectVersionName: str(basePvName).trim(),
      targetProjectVersionName: str(targetPvName).trim(),
      language: lang === 'en' ? 'en' : 'zh',
      force: Boolean(force),
    };
    if (legacy.basis === 'commit' && legacy.truncated) request.filesTruncated = true;
    return request;
  }

  // ---------- 行级状态 ----------
  // rows：行键 → { open, status: 'loading' | 'ready' | 'error', startedAt, analysis, error, failure, progress, seq }
  // failure 只在失败时挂上（见 describeFailure）：哪一步、什么性质、宿主或服务端给的码与原话，页面照实展示。
  // progress 在多批 / 汇总期间更新（第几步 / 共几步），页面据此显示进度。
  // seq：每次发起分析加一，迟到的回包（已被重新分析 / 范围切换作废的那一次）不覆盖当前状态。

  function createState() {
    return { scope: '', seq: 0, rows: new Map() };
  }

  /** 缓存键含版本对与语言：范围一变，旧行状态全部作废（同一提交在不同范围下的分析不是同一份）。 */
  function syncScope(state, scope) {
    const next = str(scope);
    if (!state || state.scope === next) return false;
    state.scope = next;
    state.rows.clear();
    return true;
  }

  function row(state, key) {
    return (state && state.rows.get(str(key))) || null;
  }

  function isOpen(state, key) {
    const entry = row(state, key);
    return Boolean(entry && entry.open);
  }

  /** 开 / 收起该行，返回是否发生了变化。 */
  function setOpen(state, key, open) {
    const entry = row(state, key);
    const next = Boolean(open);
    if (entry) {
      if (entry.open === next) return false;
      entry.open = next;
      return true;
    }
    if (!next) return false;
    state.rows.set(str(key), {
      open: true,
      status: 'idle',
      startedAt: 0,
      analysis: null,
      error: '',
      seq: state.seq,
    });
    return true;
  }

  /** 变更集重载后，不在清单里的提交（以及别的版本范围的行）不再保留状态。返回清掉的条数。 */
  function prune(state, keys) {
    const keep = new Set((Array.isArray(keys) ? keys : []).map(str));
    let removed = 0;
    for (const key of Array.from(state.rows.keys())) {
      if (!keep.has(key)) {
        state.rows.delete(key);
        removed += 1;
      }
    }
    return removed;
  }

  /** 发起一次分析：该行进入加载态，返回这次的序号（回包时用 isCurrent 核对）。 */
  function begin(state, key, startedAt) {
    const entry = row(state, key);
    const seq = state.seq + 1;
    state.seq = seq;
    state.rows.set(str(key), {
      open: entry ? entry.open : true,
      status: 'loading',
      startedAt: Number(startedAt) || 0,
      analysis: null,
      error: '',
      seq,
    });
    return seq;
  }

  function isCurrent(state, key, token) {
    const entry = row(state, key);
    return Boolean(entry) && entry.seq === token;
  }

  /** 回包落定：只有仍是当前这次（seq 相同）才写入，返回是否写入。 */
  function settle(state, key, token, patch) {
    if (!isCurrent(state, key, token)) return false;
    Object.assign(row(state, key), patch);
    return true;
  }

  /** 多批 / 汇总期间更新进度：只有仍是当前这次才写入，返回是否写入（调用方据此重画那一行）。 */
  function setProgress(state, key, token, progress) {
    if (!isCurrent(state, key, token)) return false;
    row(state, key).progress = progress && typeof progress === 'object' ? { ...progress } : null;
    return true;
  }

  /** prepare 的响应是「命中缓存的结果」还是要接着调模型的「提示词包」。 */
  function resolvePrepare(res) {
    return res && res.cached && res.analysis ? 'cached' : 'prompt';
  }

  /** 新口径的提示词包带分析计划：多批（逐批摘录 + 汇总）时 batchCount > 1；旧口径（无 plan）按单次调用。 */
  function resolvePlan(prep) {
    const plan = prep && prep.plan && typeof prep.plan === 'object' ? prep.plan : null;
    const batchCount = Number(prep && prep.batchCount);
    if (!plan || plan.single === true || !Number.isFinite(batchCount) || batchCount <= 1) return null;
    const steps = Array.isArray(plan.steps)
      ? plan.steps.filter((step) => step && typeof step === 'object' && Array.isArray(step.units))
      : [];
    if (!steps.length) return null;
    return { batchCount: Math.trunc(batchCount), steps };
  }

  // ---------- 失败归因 ----------
  // 请求链三步：prepare（取提示词 / 命中缓存）→ model（经宿主调模型）→ save（收口落库）。
  // 失败时除了格式化文案，把「哪一步、什么性质、宿主或服务端给的码与原话」也落到行上：页面照实展示，
  // 不把所有失败都压成一句浏览器文案，排查的人一眼能看出卡在哪一步、该去哪儿看。
  // 取「本次提交的文件改动」失败不在此列：那是设计好的退回口径，不改成失败（原因随请求走、结果里写明）。

  const STEP_ACTIONS = {
    prepare: 'ai/prepare-commit-impact',
    model: 'host.ai.complete',
    save: 'code/commit-impact/save',
  };

  // 宿主页面里的 fetch 在网络层失败（连接被拒 / 被重置 / 被浏览器扩展或调试器拦下）时浏览器只抛一句
  // TypeError：没有状态码、没有响应体，请求没有拿到服务器的应答。宿主把它原样回成 INTERNAL_ERROR + 这句话。
  // 各内核的文案不同，按原文精确匹配（不模糊匹配，免得把服务端 / 模型返回的正文误判成网络失败）。
  const NETWORK_MESSAGES = new Set([
    'failed to fetch', // Chromium
    'networkerror when attempting to fetch resource.', // Firefox
    'load failed', // Safari
    'fetch failed', // Node / undici
    'network request failed',
  ]);
  // 这几个码说明错误不是服务端按业务码回的：宿主处理器抛出的异常 / 桥自己的失败
  const UNTYPED_CODES = new Set(['', 'internal_error', 'rpc_error']);

  /** 失败性质：network（没拿到服务器应答）/ timeout（桥等不到宿主应答）/ other（宿主、服务端或模型给的错误）。 */
  function failureKind(err) {
    if (err && err.code === 'timeout') return 'timeout';
    const untyped = UNTYPED_CODES.has(str(err && err.code).trim().toLowerCase());
    if (untyped && NETWORK_MESSAGES.has(str(err && err.message).trim().toLowerCase())) return 'network';
    return 'other';
  }

  /** 失败明细（挂在行状态 failure 上）：step + 对应动作 + 性质 + 宿主 / 服务端给的码与原话。 */
  function describeFailure(err, step) {
    const known = step === 'model' || step === 'save' ? step : 'prepare';
    return {
      step: known,
      action: STEP_ACTIONS[known],
      kind: failureKind(err),
      code: str(err && err.code),
      message: str(err && err.message),
    };
  }

  /** 复制用的纯文本：分析对象逐行（标签：值）+ 空行 + Markdown 正文。 */
  function composeCopyText(subjectLines, content) {
    const head = (Array.isArray(subjectLines) ? subjectLines : [])
      .map((line) => str(line).trim())
      .filter(Boolean);
    const body = str(content).trim();
    return [head.join('\n'), body].filter(Boolean).join('\n\n');
  }

  /**
   * 写剪贴板：优先 Clipboard API，不可用或被拒（沙箱 iframe 没授权）时退回隐藏 textarea + execCommand。
   * 两条路都不通返回 false，由调用方提示手动复制。
   */
  async function copyText(text, deps = {}) {
    const value = str(text);
    if (!value) return false;
    const nav = deps.navigator || (typeof navigator !== 'undefined' ? navigator : null);
    const doc = deps.document || (typeof document !== 'undefined' ? document : null);
    const writeText =
      nav && nav.clipboard && typeof nav.clipboard.writeText === 'function'
        ? nav.clipboard.writeText.bind(nav.clipboard)
        : null;
    if (writeText) {
      try {
        await writeText(value);
        return true;
      } catch {
        // Clipboard API 被权限策略拦下：退回 execCommand
      }
    }
    if (!doc || !doc.body || typeof doc.createElement !== 'function' || typeof doc.execCommand !== 'function') {
      return false;
    }
    const area = doc.createElement('textarea');
    area.value = value;
    area.setAttribute('readonly', '');
    area.className = 'cmp-impact-copy-buffer';
    doc.body.appendChild(area);
    let ok = false;
    try {
      area.select();
      area.setSelectionRange(0, value.length);
      ok = Boolean(doc.execCommand('copy'));
    } catch {
      ok = false;
    } finally {
      area.remove();
    }
    return ok;
  }

  async function callModel(aiComplete, pack) {
    return aiComplete({
      systemPrompt: pack.systemPrompt,
      prompt: pack.prompt,
      maxTokens: pack.maxTokens,
      sessionTitle: pack.sessionTitle,
      userMessage: pack.userMessage,
      recordToChat: true,
      enablePluginReadTools: false,
    });
  }

  /**
   * 一次分析的请求链：经宿主桥取「本次提交的文件改动」（按游标取全；失败按退回口径继续）→
   * prepare（命中缓存直接回结果）→ 多批时逐批「取提示词 → 调模型」摘录要点、再逐轮汇总 → save。
   * 结果只落在仍是当前这一次的行上：等待期间被重新分析（序号变了）或换了范围（syncScope 清空）时
   * 返回 'stale'，迟到的回包不覆盖当前状态。
   * 调用方给 fetch(commit)（经宿主桥取逐提交文件改动，可缺省）/ invoke(action, method, payload) /
   * aiComplete(params) / formatError(err) / failedMessage() / onProgress(info)。
   * 调用后同步执行到第一个 await：返回前该行已进入加载态。
   * 失败时行上除格式化文案外还挂 failure（哪一步 / 什么性质 / 原始码与原话），见 describeFailure。
   */
  async function analyze(state, key, options) {
    const {
      request,
      fetch,
      invoke,
      aiComplete,
      formatError,
      failedMessage,
      onProgress,
      now = Date.now,
    } = options;
    const token = begin(state, key, now());
    const scopeAtStart = state.scope;
    const current = () => state.scope === scopeAtStart && isCurrent(state, key, token);
    const progress = (info) => {
      if (setProgress(state, key, token, info) && typeof onProgress === 'function') onProgress(info);
    };
    // 正在等哪一步的应答：失败归因用
    let step = 'prepare';
    try {
      let fullRequest = request;
      if (typeof fetch === 'function') {
        const evidence = await fetch({ sha: request.commitSha, repoId: request.repoId });
        if (!current()) return 'stale';
        if (evidence && evidence.ok) {
          fullRequest = {
            ...request,
            fileBasis: 'commit',
            evidence: 'changeset',
            files: evidence.files,
            filesTruncated: Boolean(evidence.truncated),
          };
          if (Number.isFinite(Number(evidence.filesTotal))) {
            fullRequest.filesTotal = Math.trunc(Number(evidence.filesTotal));
          }
          if (evidence.truncationReason) {
            fullRequest.truncationReason = str(evidence.truncationReason).slice(0, 200);
          }
        } else if (evidence && evidence.code) {
          // 退回口径：原因随请求走，服务端在结果里写明；基础请求里的文件（按变更集归属）原样保留
          fullRequest = {
            ...request,
            fallbackCode: evidence.code,
            fallbackReason: str(evidence.reason).slice(0, 200),
          };
        }
      }
      const prep = await invoke(STEP_ACTIONS.prepare, 'POST', fullRequest);
      if (!current()) return 'stale';
      let analysis = null;
      if (resolvePrepare(prep) === 'cached') {
        analysis = prep.analysis;
      } else {
        const plan = resolvePlan(prep);
        const stepOutputs = [];
        let rawText = '';
        let model = '';
        if (plan) {
          // 大提交：逐批「取提示词 → 调模型」摘录要点，再逐轮汇总成一份；没有文件会被静默丢掉
          let done = 0;
          let total = plan.batchCount + 1;
          let notes = [];
          for (const planStep of plan.steps) {
            step = 'prepare';
            const pack = await invoke(STEP_ACTIONS.prepare, 'POST', {
              ...fullRequest,
              step: planStep.group,
              batchCount: plan.batchCount,
              units: planStep.units,
            });
            if (!current()) return 'stale';
            step = 'model';
            const res = await callModel(aiComplete, pack);
            if (!current()) return 'stale';
            const note = {
              round: 0,
              group: planStep.group,
              kind: 'batch',
              units: planStep.units,
              text: str(res && res.text),
            };
            stepOutputs.push(note);
            notes.push(note);
            model = str(res && res.model) || model;
            done += 1;
            progress({ done, total, phase: 'batch' });
          }
          // 汇总：放得下的并成一组，直到只剩一组（最终汇总）；分组由服务端按同一批结论重算
          for (let round = 1; round <= 64; round += 1) {
            step = 'prepare';
            const probe = await invoke(STEP_ACTIONS.prepare, 'POST', {
              ...fullRequest,
              step: { round, group: 0 },
              notes,
            });
            if (!current()) return 'stale';
            const info = probe && typeof probe.step === 'object' ? probe.step : { kind: 'merge' };
            if (info.kind !== 'reduce') {
              step = 'model';
              const res = await callModel(aiComplete, probe);
              if (!current()) return 'stale';
              rawText = str(res && res.text);
              model = str(res && res.model) || model;
              done += 1;
              progress({ done, total, phase: 'merge' });
              break;
            }
            const groups = Math.max(1, Number(info.groups) || 1);
            const merged = [];
            for (let group = 0; group < groups; group += 1) {
              const pack =
                group === 0
                  ? probe
                  : await invoke(STEP_ACTIONS.prepare, 'POST', {
                      ...fullRequest,
                      step: { round, group },
                      notes,
                    });
              if (!current()) return 'stale';
              step = 'model';
              const res = await callModel(aiComplete, pack);
              if (!current()) return 'stale';
              const sources =
                pack && typeof pack.step === 'object' && Array.isArray(pack.step.sources) ? pack.step.sources : [];
              const note = { round, group, kind: 'reduce', sources, text: str(res && res.text) };
              stepOutputs.push(note);
              merged.push(note);
              done += 1;
              total = done + 1;
              progress({ done, total, phase: 'reduce' });
            }
            notes = merged;
          }
        } else {
          step = 'model';
          const res = await callModel(aiComplete, prep);
          if (!current()) return 'stale';
          rawText = str(res && res.text);
          model = str(res && res.model);
          progress({ done: 1, total: 2, phase: 'single' });
        }
        step = 'save';
        // 空输出等异常由保存接口统一判定（empty_ai_response）：口径只在服务端一处，失败不落缓存；
        // 分批的中间结论随保存上交，服务端按同一份文件改动重算计划并逐步核对，对不上就拒绝
        const savePayload = {
          ...fullRequest,
          docSetFingerprint: prep.docSetFingerprint,
          evidenceKey: prep.evidenceKey,
          rawText,
          model,
        };
        if (plan) savePayload.steps = stepOutputs;
        const saved = await invoke(STEP_ACTIONS.save, 'POST', savePayload);
        if (!current()) return 'stale';
        analysis = (saved && saved.analysis) || null;
      }
      if (!analysis || !analysis.content) throw new Error(failedMessage());
      settle(state, key, token, { status: 'ready', analysis, error: '', progress: null });
      return 'ready';
    } catch (err) {
      settle(state, key, token, {
        status: 'error',
        error: formatError(err),
        failure: describeFailure(err, step),
        progress: null,
      });
      return 'error';
    }
  }

  /**
   * WHTEST-1524 收尾回读（对照页转交占位自动核对）：只读已落库的分析——按 force=false 调
   * prepare，命中缓存即原样返回响应（cached: true + analysis）；未落库 / 响应形状不符 /
   * 请求失败一律返回 null，由调用方保持占位（宁可多等一轮）。
   * 不取文件证据、不调模型、不落库：产物由对话侧工具（wharttest__requirement_commit_impact）
   * 落库，页面只核对缓存产物——prepare 端点与请求拼装都收在本模块，工作台不直接持有。
   */
  async function readLandedAnalysis(options = {}) {
    const { commit, changeset, basePvId, targetPvId, basePvName, targetPvName, lang = 'zh', invoke } = options || {};
    if (typeof invoke !== 'function') return null;
    if (!commit || !str(basePvId).trim() || !str(targetPvId).trim()) return null;
    const request = buildRequest({
      commit,
      changeset,
      basePvId,
      targetPvId,
      basePvName,
      targetPvName,
      lang,
      force: false,
    });
    if (!request.commitSha || !request.repoId) return null;
    try {
      const prep = await invoke(STEP_ACTIONS.prepare, 'POST', request);
      return prep && typeof prep === 'object' && !Array.isArray(prep) ? prep : null;
    } catch (err) {
      return null; // 回读失败：占位保持，等下一次信号或租期收敛
    }
  }

  const api = {
    SHORT_SHA_LEN,
    PAGE_SIZE,
    MAX_PAGES,
    repoKeyOf,
    keyOf,
    shortSha,
    commitIsoTime,
    fileEvidence,
    normalizeChangeFile,
    fetchCommitChanges,
    buildRequest,
    createState,
    syncScope,
    row,
    isOpen,
    setOpen,
    prune,
    begin,
    isCurrent,
    settle,
    setProgress,
    resolvePrepare,
    resolvePlan,
    STEP_ACTIONS,
    failureKind,
    describeFailure,
    analyze,
    readLandedAnalysis,
    composeCopyText,
    copyText,
  };

export default api;
