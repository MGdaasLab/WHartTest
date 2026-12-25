/**
 * 版本控制页（/app/projects/:projectId/versions）的双语文案：页头、表格、空态 / 加载 / 错误态、
 * 新建与编辑、锁定前的锚点核对、详情、对比（含对比详情与差异说明）、确认框与 Toast。
 *
 * 以 zh 的结构作为类型，en 必须逐键对齐（由 TypeScript 保证中英文完全对称）；带变量的一律走参数化模板。
 * 取消 / 保存 / 关闭等通用按钮文案取 shellCopy（host/i18n.ts），这里不重复定义。
 * 版本状态的文案不在这里定义：与顶栏切换器共用 host/i18n.ts 的 shellCopy.versionStatus（设计稿 §8.1）。
 */

import type { Language } from '../../../host/i18n';

/** 对比结果（§8.5）：`sha` 或 `ref` 任一不同即「已变化」。 */
export type CompareKind = 'same' | 'changed' | 'onlyFrom' | 'onlyTo';

/** 差异说明元信息行里的「依据」：按多少提交 / 文件、归成几段生成的。 */
const DOC_BASIS_ZH = (commits: number, files: number, chunks: number) => `依据 ${commits} 个提交、${files} 个文件、${chunks} 个周段`;
const DOC_BASIS_EN = (commits: number, files: number, chunks: number) =>
  `Based on ${commits} ${commits === 1 ? 'commit' : 'commits'}, ${files} ${files === 1 ? 'file' : 'files'} and ${chunks} ${chunks === 1 ? 'weekly segment' : 'weekly segments'}`;

const zh = {
  title: '版本控制',
  compareAction: '对比',
  /** 页头与空态的主操作。 */
  newVersion: '新建版本',
  /** 列表区的 landmark 名：加载骨架、空态、表格三处共用。 */
  listAria: '版本列表',
  loading: '正在加载版本列表…',
  loadFailed: '版本列表加载失败',
  retry: '重试',
  /** 页头的刷新：任何时候都能手动重拉；进行中换文案并禁用。 */
  refresh: '刷新',
  refreshing: '刷新中…',
  /** 有数据但最近一次重拉失败：不打断使用的内联提示，附原因与重试。 */
  stale: '版本列表可能不是最新',
  copied: '已复制',
  copyFailed: '复制失败，请手动选择',
  noAnchors: '没有锚点',
  resolving: '正在解析…',

  /** 提交表 / 文件表的列头与文件状态：对比详情用（VersionsPage.changesetTables.tsx）。 */
  changeset: {
    commitColumns: { commit: '提交', author: '作者', time: '时间' },
    fileColumns: { path: '文件', status: '变更' },
    fileStatus: { added: '新增', modified: '修改', deleted: '删除' },
  },

  table: {
    columns: {
      version: '版本',
      status: '状态',
      anchors: '锚点',
      created: '创建',
      actions: '操作',
    },
    detail: '详情',
    edit: '编辑',
    sync: '同步',
    lock: '封版',
    unlock: '解封',
    release: '发布',
    archive: '归档',
    delete: '删除',
  },

  empty: '还没有版本',

  form: {
    createTitle: '新建版本',
    editTitle: '编辑版本',
    name: '版本号',
    namePlaceholder: '例如：v1.8.0',
    nameRequired: '请填写版本号',
    note: '备注',
    anchors: '锚点',
    columns: { anchor: '锚定', repo: '仓库', ref: '分支', pick: '锚点', commit: '当前提交' },
    anchorLabel: (repo: string) => `锚定 ${repo}`,
    refLabel: (repo: string) => `${repo} 的分支`,
    refBranches: '分支',
    refTags: '标签',
    /** 输入的关键字过滤不到任何分支。 */
    refNoMatch: '没有匹配的分支',
    /** 服务端每类建议有上限：列不全时提示可直接输入完整名称。 */
    refTruncated: '分支较多，只列出一部分，可直接输入完整名称',
    /** 「锚点」下拉的可访问名称。 */
    pickLabel: (repo: string) => `${repo} 锚定的提交`,
    /** 下拉第一项（value 为空串）：新建是「分支最新提交」；编辑且该仓库已是锚点时是「保持当前锚点 abc1234」。 */
    pickTipLatest: '分支最新提交',
    pickTipKeep: (sha: string) => `保持当前锚点 ${sha}`,
    /** 编辑时实时解析给出了该引用的当前提交、且与锚点里存的不同：紧跟第一项的「重新取最新」项。 */
    pickTipNewest: (sha: string) => `分支最新提交 ${sha}`,
    /** 最近的提交清单里的一项：短 SHA · 标题（客户端截到约 40 字）· 日期（MM-DD）。 */
    commitOption: (sha: string, summary: string, date: string) => `${sha} · ${summary} · ${date}`,
    /** 第一页还没到时下拉显示的文字；追加下一页时显示在清单底部。 */
    pickLoading: '读取中…',
    noRepos: '项目还没有关联仓库',
    reposFailed: '仓库列表加载失败',
    refsFailed: '仓库分支解析失败',
    refRequired: '请填写已锚定仓库的分支',
    /** 404 repo_not_found 后点名被解除关联的仓库：仓名在前，这句在后。 */
    anchorDetached: '仓库已解除关联，它的锚点已移出',
    /** 编辑保存撞 409 version_stale（版本已被别人修改）后的两个动作：「载入最新内容」用最新版本重建表单（已填的内容被替换）；「保留我的修改」以最新修订号为基线、表单原样保留，再点保存就是用自己这份覆盖。 */
    reloadLatest: '载入最新内容',
    keepMine: '保留我的修改',
    /** 到货的最新版本已不在进行中（被锁定 / 发布 / 归档）：不能再编辑，提示里只给「查看详情」（打开只读详情）。 */
    stateChanged: '这个版本已不在进行中，不能再编辑',
    viewDetail: '查看详情',
  },

  /** 版本详情里的「版本 × 仓库」Webhook 弹窗（VersionsPage.hook.tsx）：未开启 → 说明 + 开启；开启后 → 地址、调用方式、重新生成、关闭。 */
  hook: {
    title: (repo: string) => `「${repo}」的 Webhook`,
    /** 未开启时的一句说明：开了能做什么（只同步这个版本里这个仓库的锚点）。 */
    off: '开启后，托管平台的推送 Webhook 或 CI/CD 流水线调用通知地址，就会按与手动同步相同的方式同步这个版本里这个仓库的锚点。',
    enable: '开启',
    /** 开启 / 重新生成进行中。 */
    submitting: '处理中…',
    address: '通知地址',
    copyAddress: '复制地址',
    copied: '已复制',
    copyFailed: '复制失败',
    /** 刚开启 / 重新生成时的明文令牌。 */
    token: '令牌',
    copyToken: '复制令牌',
    /** 明文只显示这一次。 */
    tokenOnce: '令牌只显示这一次，请现在复制保存；之后只能重新生成。',
    usage: '调用方式',
    /** GitLab 原生 Webhook：URL 填通知地址，Secret token 填令牌。 */
    gitlab: 'GitLab 原生 Webhook：URL 填通知地址，Secret token 填令牌。',
    /** CI/CD 流水线的引导句，下一行是 curl 示例。 */
    pipeline: 'CI/CD 流水线：',
    /** 流水线里的 curl 示例；令牌用占位符，地址是真实的通知地址。 */
    curl: (address: string) => `curl -X POST -H "X-Webhook-Token: <令牌>" ${address}`,
    regenerate: '重新生成令牌',
    /** 重新生成会换新的地址与令牌，旧的立即失效。 */
    regenerateHint: '重新生成会换新的地址与令牌，旧的立即失效。',
    disable: '关闭 Webhook',
    disabling: '关闭中…',
    done: '完成',
  },

  lock: {
    title: (name: string) => `封版「${name}」`,
    /** 列：仓库 · 分支 · 当前锚点（将固化，恒为版本里存的那个）· 远端现状。 */
    columns: { repo: '仓库', ref: '分支', current: '当前锚点（将固化）', remote: '远端现状' },
    copySha: '复制将固化的提交 SHA',
    empty: '版本没有锚点，不能封版',
    confirm: '封版',
    confirming: '封版中…',
    anchorsFailed: '锚点解析失败',
    remoteSame: '一致',
    remoteAhead: '已前移',
    /** 有行「已前移」时表格下方的一句：封版固定的是当前锚点。 */
    movedHint: '封版不会前移锚点；要包含最新提交请先同步',
    /** 行内锚点的提交已不在远端（force push 抹掉了它，WHTEST-1081）：短标签 + 表格下方的提示，确认锁定禁用。 */
    commitMissing: '提交已不在远端',
    missingHint: '该锚点的提交已不在远端，可能是分支被改写；请先同步或在编辑里重新选择提交',
    /** 确认封版撞 409 version_stale（打开之后版本被别人改过）：锚点已按最新内容重新核对，再看一遍才封版。 */
    stale: '这个版本已被别人修改，锚点已按最新内容重新核对，请确认后再封版',
  },

  detail: {
    note: '备注',
    timeline: { created: '创建', locked: '封版', released: '发布', archived: '归档' },
    columns: { repo: '仓库', ref: '分支', commit: '固化提交', remote: '远端现状' },
    remote: { same: '一致', ahead: '已前移', refMissing: '分支已不存在', unlinked: '仓库已解除关联' },
    /** 进行中版本的锚点行尾的「Webhook」文字按钮：打开这个「版本 × 仓库」的 Webhook 弹窗。 */
    webhook: 'Webhook',
    /** 按钮的可访问名称：每行同名，带上仓库名读屏器才分得清是哪一行。 */
    webhookAria: (repo: string) => `${repo} 的 Webhook`,
    copySha: '复制提交 SHA',
    copyAll: '复制全部',
    anchorsFailed: '锚点解析失败',
  },

  confirm: {
    unlock: {
      title: (name: string) => `解封「${name}」`,
      message: '解封后版本回到进行中，锚点将随同步前移。',
      confirmLabel: '解封',
    },
    release: {
      title: (name: string) => `发布「${name}」`,
      message: '发布后版本不可再编辑或解封。',
      confirmLabel: '发布',
    },
    archive: {
      title: (name: string) => `归档「${name}」`,
      message: '归档后不可再编辑或解封；仍可在顶栏切换器中选中查看。',
      confirmLabel: '归档',
    },
    delete: {
      title: (name: string) => `删除「${name}」`,
      message: '删除后不可恢复。',
      confirmLabel: '删除',
    },
    /** 解锁 / 发布 / 归档撞 409 version_stale（打开之后版本被别人改过：迁移的条件写入撞上并发的编辑 / 同步前移）：确认框里没有「保存」，只说被改过、刷新后再试。 */
    stale: '这个版本已被别人修改，请刷新后重试',
  },

  toast: {
    created: (name: string) => `已创建版本「${name}」`,
    saved: (name: string) => `已保存「${name}」`,
    locked: (name: string) => `已封版「${name}」`,
    unlocked: (name: string) => `已解封「${name}」`,
    released: (name: string) => `已发布「${name}」`,
    archived: (name: string) => `已归档「${name}」`,
    deleted: (name: string) => `已删除「${name}」`,
    /** 版本级同步：全部成功且没有锚点前移。 */
    syncFresh: (name: string) => `${name} 已是最新`,
    /** 版本级同步：有锚点被前移。 */
    syncMoved: (name: string, count: number) => `${name} 已同步，${count} 个锚点已前移`,
    /** 版本级同步：有仓库带行内错误（count 是失败的仓库数，reason 是第一条原因，configErrorMessage 翻译）。 */
    syncFailed: (name: string, count: number, reason: string) => `${name} 有 ${count} 个仓库同步失败：${reason}`,
    /** 目标已不在（404）时弹窗关闭后的提示；reason 是 configErrorMessage 的文案。 */
    notCompleted: (reason: string) => `操作未完成：${reason}`,
    /** 编辑保存撞 409 后列表重拉到货，版本已不在列表里（被删除）：关闭弹窗后的提示。 */
    versionDeleted: (name: string) => `版本「${name}」已被删除`,
    /** Webhook 弹窗开着期间列表重拉到货，版本已不在进行中（被锁定 / 发布 / 归档）：收起弹窗时的提示。 */
    hookStateChanged: (name: string) => `版本「${name}」已不在进行中，Webhook 管理已收起`,
  },

  compare: {
    title: '对比版本',
    from: '起始版本',
    to: '目标版本',
    columns: { repo: '仓库', from: '起始', to: '目标', diff: '差异' },
    diff: { same: '相同', changed: '已变化', onlyFrom: '仅起始版本', onlyTo: '仅目标版本' },
    pickTwo: '请选择两个不同的版本',
    bothEmpty: '两个版本都没有锚点',
    /** 以下是对比详情（VersionsPage.compareDetails.tsx）。合计行的名目： */
    total: '合计',
    commits: '提交',
    files: '文件',
    contributors: '参与人',
    loading: '正在加载变更…',
    loadFailed: '变更加载失败',
    unavailable: '没能取到变更',
    /** 部分仓库没取到：合计照常显示，附这句与没取到的仓库清单。 */
    partial: (n: number) => `${n} 个仓库没取到变更`,
    /** 提示里逐个点名没取到的仓库：「仓库 · 引用」后面接原因。 */
    failedLine: (item: string, reason: string) => (reason ? `${item}：${reason}` : item),
    truncated: '变更太多，只显示了前一部分',
    /** 「差异」列：取到数的行在标签后面跟的一句。 */
    counts: (commits: number, files: number) => `${commits} 提交 · ${files} 文件`,
    /** 两端锚点都在、提交相同、只有引用不同：没有可取数的范围。 */
    sameCommit: '提交相同',
    /** 这一对没取到。 */
    notFetched: '未取到',
    /** 按反向取到数的仓库（目标版本在这个仓库上落后于起始版本）在「差异」列的标签。 */
    reversed: '已回退',
    /** 回退的仓库展开后顶部的一句说明。 */
    reversedNote: '目标版本在这个仓库上落后于起始版本，以下提交在起始版本里有、目标版本里没有',
    noChanges: '两个版本在这个仓库上没有变化',
    /** 展开按钮的 aria-label。 */
    expand: (repo: string) => `展开或收起 ${repo} 的变更`,
  },

  /** 对比详情下方的「差异说明」（VersionsPage.changeDocSection.tsx）：AI 按这一对的提交标题与文件路径生成的说明。 */
  changeDoc: {
    /** 区块的名目：标题与无障碍名称。 */
    title: '差异说明',
    /** 顶部标签。 */
    aiTag: 'AI 生成',
    /** 还没有说明时的那句范围说明。 */
    scope: '只依据提交标题与文件路径',
    generate: '生成差异说明',
    /** 取状态在途。 */
    loading: '正在加载…',
    loadFailed: '差异说明加载失败',
    /** 生成在途：按钮的加载态。 */
    generating: '正在生成…',
    generateFailed: '差异说明生成失败',
    regenerate: '重新生成',
    /** 复制按钮的 title 与 aria-label。 */
    copy: '复制差异说明',
    /** 有文档，但这一对的输入变了（如进行中版本又进了提交）。 */
    stale: '变更已更新，这份说明可能过期',
    /** 底部元信息行里的「依据」。 */
    basis: DOC_BASIS_ZH,
    /** 同上；提交 / 文件清单超过了变更集的上限时点明只依据了前一部分。 */
    basisTruncated: (commits: number, files: number, chunks: number) => `${DOC_BASIS_ZH(commits, files, chunks)}（变更太多，只依据前一部分）`,
  },
};

export type VersionsCopy = typeof zh;

const en: VersionsCopy = {
  title: 'Versions',
  compareAction: 'Compare',
  newVersion: 'New version',
  listAria: 'Version list',
  loading: 'Loading versions…',
  loadFailed: "Couldn't load versions",
  retry: 'Retry',
  refresh: 'Refresh',
  refreshing: 'Refreshing…',
  stale: 'Versions may be out of date',
  copied: 'Copied',
  copyFailed: "Couldn't copy. Select the text and copy it manually",
  noAnchors: 'No anchors',
  resolving: 'Resolving…',

  changeset: {
    commitColumns: { commit: 'Commit', author: 'Author', time: 'Time' },
    fileColumns: { path: 'File', status: 'Change' },
    fileStatus: { added: 'Added', modified: 'Modified', deleted: 'Deleted' },
  },

  table: {
    columns: {
      version: 'Version',
      status: 'Status',
      anchors: 'Anchors',
      created: 'Created',
      actions: 'Actions',
    },
    detail: 'Details',
    edit: 'Edit',
    sync: 'Sync',
    lock: 'Freeze',
    unlock: 'Unfreeze',
    release: 'Release',
    archive: 'Archive',
    delete: 'Delete',
  },

  empty: 'No versions yet',

  form: {
    createTitle: 'New version',
    editTitle: 'Edit version',
    name: 'Version',
    namePlaceholder: 'e.g. v1.8.0',
    nameRequired: 'Version is required',
    note: 'Note',
    anchors: 'Anchors',
    columns: { anchor: 'Anchor', repo: 'Repository', ref: 'Branch', pick: 'Anchor commit', commit: 'Current commit' },
    anchorLabel: (repo: string) => `Anchor ${repo}`,
    refLabel: (repo: string) => `Branch of ${repo}`,
    refBranches: 'Branches',
    refTags: 'Tags',
    refNoMatch: 'No matching branches',
    refTruncated: 'Only some branches are listed — type the exact name to use another',
    pickLabel: (repo: string) => `Anchored commit of ${repo}`,
    pickTipLatest: 'Latest commit on the branch',
    pickTipKeep: (sha: string) => `Keep current anchor ${sha}`,
    pickTipNewest: (sha: string) => `Latest commit ${sha}`,
    commitOption: (sha: string, summary: string, date: string) => `${sha} · ${summary} · ${date}`,
    pickLoading: 'Loading…',
    noRepos: "This project has no linked repositories",
    reposFailed: "Couldn't load repositories",
    refsFailed: "Couldn't resolve repository branches",
    refRequired: 'Enter a branch for each anchored repository',
    anchorDetached: 'Repository unlinked; its anchor was removed',
    reloadLatest: 'Load latest',
    keepMine: 'Keep my changes',
    stateChanged: "This version is no longer active and can't be edited",
    viewDetail: 'View details',
  },

  hook: {
    title: (repo: string) => `Webhook for “${repo}”`,
    off: 'Once enabled, a push webhook from your Git host or a call from a CI/CD pipeline syncs this repository’s anchor in this version the same way as the manual sync.',
    enable: 'Enable',
    submitting: 'Working…',
    address: 'Webhook URL',
    copyAddress: 'Copy URL',
    copied: 'Copied',
    copyFailed: 'Copy failed',
    token: 'Token',
    copyToken: 'Copy token',
    tokenOnce: 'The token is shown only this once. Copy it now; afterwards you can only regenerate it.',
    usage: 'How to call',
    gitlab: 'GitLab webhook: set URL to the webhook URL and Secret token to the token.',
    pipeline: 'From a CI/CD pipeline:',
    curl: (address: string) => `curl -X POST -H "X-Webhook-Token: <token>" ${address}`,
    regenerate: 'Regenerate token',
    regenerateHint: 'Regenerating issues a new URL and token; the old ones stop working immediately.',
    disable: 'Disable webhook',
    disabling: 'Disabling…',
    done: 'Done',
  },

  lock: {
    title: (name: string) => `Freeze "${name}"`,
    columns: { repo: 'Repository', ref: 'Branch', current: 'Current anchor (to freeze)', remote: 'Remote now' },
    copySha: 'Copy the commit SHA to be frozen',
    empty: "This version has no anchors and can't be frozen",
    confirm: 'Freeze',
    confirming: 'Freezing…',
    anchorsFailed: "Couldn't resolve anchors",
    remoteSame: 'Unchanged',
    remoteAhead: 'Moved ahead',
    movedHint: 'Freezing keeps anchors where they are; sync first to include the latest commit',
    commitMissing: 'Commit is gone from the remote',
    missingHint:
      "The anchored commit is no longer on the remote — the branch may have been rewritten. Sync first, or pick the commit again in the edit dialog",
    stale: 'This version was changed by someone else. Anchors were re-checked against the latest content. Review them before freezing',
  },

  detail: {
    note: 'Note',
    timeline: { created: 'Created', locked: 'Frozen', released: 'Released', archived: 'Archived' },
    columns: { repo: 'Repository', ref: 'Branch', commit: 'Commit', remote: 'Remote now' },
    remote: { same: 'Up to date', ahead: 'Moved', refMissing: 'Branch is gone', unlinked: 'Repository unlinked' },
    webhook: 'Webhook',
    webhookAria: (repo: string) => `Webhook of ${repo}`,
    copySha: 'Copy commit SHA',
    copyAll: 'Copy all',
    anchorsFailed: "Couldn't resolve anchors",
  },

  confirm: {
    unlock: {
      title: (name: string) => `Unfreeze "${name}"`,
      message: 'After unfreezing, the version returns to active and its anchors follow syncs.',
      confirmLabel: 'Unfreeze',
    },
    release: {
      title: (name: string) => `Release "${name}"`,
      message: 'A released version can no longer be edited or unfrozen.',
      confirmLabel: 'Release',
    },
    archive: {
      title: (name: string) => `Archive "${name}"`,
      message: 'An archived version can no longer be edited or unfrozen; it can still be selected in the version switcher.',
      confirmLabel: 'Archive',
    },
    delete: {
      title: (name: string) => `Delete "${name}"`,
      message: "This can't be undone.",
      confirmLabel: 'Delete',
    },
    stale: 'This version was changed by someone else. Refresh and try again',
  },

  toast: {
    created: (name: string) => `Version "${name}" created`,
    saved: (name: string) => `Saved "${name}"`,
    locked: (name: string) => `Frozen "${name}"`,
    unlocked: (name: string) => `Unfrozen "${name}"`,
    released: (name: string) => `Released "${name}"`,
    archived: (name: string) => `Archived "${name}"`,
    deleted: (name: string) => `Deleted "${name}"`,
    syncFresh: (name: string) => `${name} is up to date`,
    syncMoved: (name: string, count: number) =>
      `${name} synced; ${count} ${count === 1 ? 'anchor' : 'anchors'} moved ahead`,
    syncFailed: (name: string, count: number, reason: string) =>
      `${name}: ${count} ${count === 1 ? 'repository' : 'repositories'} failed to sync: ${reason}`,
    notCompleted: (reason: string) => `Couldn't complete: ${reason}`,
    versionDeleted: (name: string) => `Version "${name}" was deleted`,
    hookStateChanged: (name: string) => `Version "${name}" is no longer active; Webhook settings were closed`,
  },

  compare: {
    title: 'Compare versions',
    from: 'From',
    to: 'To',
    columns: { repo: 'Repository', from: 'From', to: 'To', diff: 'Difference' },
    diff: { same: 'Same', changed: 'Changed', onlyFrom: 'From only', onlyTo: 'To only' },
    pickTwo: 'Pick two different versions',
    bothEmpty: 'Neither version has anchors',
    total: 'Total',
    commits: 'Commits',
    files: 'Files',
    contributors: 'Contributors',
    loading: 'Loading changes…',
    loadFailed: "Couldn't load changes",
    unavailable: "Couldn't fetch changes",
    partial: (n: number) => `${n} ${n === 1 ? 'repository' : 'repositories'} couldn't be fetched`,
    failedLine: (item: string, reason: string) => (reason ? `${item}: ${reason}` : item),
    truncated: 'Too many changes; only the first part is shown',
    counts: (commits: number, files: number) =>
      `${commits} ${commits === 1 ? 'commit' : 'commits'} · ${files} ${files === 1 ? 'file' : 'files'}`,
    sameCommit: 'Same commit',
    notFetched: 'Not fetched',
    reversed: 'Rolled back',
    reversedNote:
      'The target version is behind the starting version in this repository; these commits are in the starting version but not in the target',
    noChanges: 'No changes between the two versions in this repository',
    expand: (repo: string) => `Show or hide the changes in ${repo}`,
  },

  changeDoc: {
    title: 'Change notes',
    aiTag: 'AI generated',
    scope: 'Based on commit titles and file paths only',
    generate: 'Generate change notes',
    loading: 'Loading…',
    loadFailed: "Couldn't load the change notes",
    generating: 'Generating…',
    generateFailed: "Couldn't generate the change notes",
    regenerate: 'Regenerate',
    copy: 'Copy the change notes',
    stale: 'The changes were updated; these notes may be out of date',
    basis: DOC_BASIS_EN,
    basisTruncated: (commits: number, files: number, chunks: number) => `${DOC_BASIS_EN(commits, files, chunks)} (too many changes; based on the first part only)`,
  },
};

const COPY: Record<Language, VersionsCopy> = { zh, en };

export function versionsCopy(language: Language): VersionsCopy {
  return COPY[language] ?? COPY.zh;
}
