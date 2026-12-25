import type { Language } from '../types';

type CopyFn = (...args: string[]) => string;
type NumberCopyFn = (n: number | string) => string;
type SecondsCopyFn = (seconds: number) => string;

export interface Copy {
  pageTitle: string;
  searchCases: string;
  searchRequirements: string;
  allVersions: string;
  versionRequired: string;
  statsBoardLabel: string;
  statsApproved: string;
  statsRejected: string;
  statsPending: string;
  statsApprovedTip: string;
  statsRejectedTip: string;
  statsPendingTip: string;
  newCase: string;
  editCase: string;
  aiGenerate: string;
  syncChanged: string;
  syncChangedTitle: string;
  syncConfirm: string;
  syncAlreadyRunning: string;
  syncBusySame: string;
  syncBusyReplace: string;
  syncScopeIntro: NumberCopyFn;
  syncNoChanges: string;
  syncResult: CopyFn;
  syncFallbackReason: string;
  reqChangeNew: string;
  reqChangeNewTip: string;
  reqChangeChangedTip: string;
  exportCases: string;
  importCases: string;
  colCode: string;
  colTitle: string;
  colPriority: string;
  colStatus: string;
  colCreator: string;
  colUpdated: string;
  colVersion: string;
  colActions: string;
  actionEdit: string;
  actionReview: string;
  actionDelete: string;
  confirm: string;
  cancel: string;
  close: string;
  save: string;
  delete: string;
  retry: string;
  loading: string;
  emptyCases: string;
  selectedCount: CopyFn;
  clearSelection: string;
  generateUiAuto: string;
  generateUiAutoTip: string;
  uiAutoPartial: CopyFn;
  submitReview: string;
  approve: string;
  reject: string;
  batchDelete: string;
  statusLabels: Record<string, string>;
  fieldTitle: string;
  fieldModule: string;
  modulePlaceholder: string;
  fieldPriority: string;
  fieldPreconditions: string;
  fieldSteps: string;
  fieldRemark: string;
  fieldTags: string;
  tagsPlaceholder: string;
  fieldRequirements: string;
  addStep: string;
  stepDrag: string;
  stepActionPlaceholder: string;
  stepExpectedPlaceholder: string;
  stepRemove: string;
  reviewTitle: string;
  deleteCaseTitle: string;
  deleteCaseMsg: CopyFn;
  savedOk: string;
  deletedOk: string;
  exportedOk: string;
  reviewApprovedOk: string;
  reviewRejectedOk: string;
  reviewSubmittedOk: string;
  batchApprovedOk: CopyFn;
  batchRejectedOk: CopyFn;
  batchDeleteTitle: string;
  batchDeleteMsg: CopyFn;
  batchDeleteAck: string;
  batchDeletedOk: CopyFn;
  batchNothingApprovable: string;
  batchNothingRejectable: string;
  errTitleRequired: string;
  errUnknown: string;
  loadFailed: string;
  aiGenerateTitle: string;
  pickRequirements: string;
  startGenerate: string;
  aiGenerating: string;
  aiCancelRun: string;
  aiCancelling: string;
  aiCancelled: string;
  aiContinueRun: string;
  aiRetryFailed: NumberCopyFn;
  repick: string;
  aiSavedToast: NumberCopyFn;
  aiSavedExisting: string;
  aiSavedNone: string;
  aiPausedTitle: string;
  aiPartial: string;
  aiResultHint: string;
  aiTruncatedNotice: string;
  aiProgress: CopyFn;
  aiPickedCount: CopyFn;
  reqPickerEmpty: string;
  reqPickerUnavailable: string;
  /** Right-side badge on requirement rows: how many cases already link the requirement. */
  reqCaseCount: NumberCopyFn;
  reqCaseCountTip: NumberCopyFn;
  /** 全部版本范围下需求行未分配项目版本的标签（版本范围挑选口径）。 */
  reqNoVersion: string;
  reqPickerCapped: CopyFn;
  loadMore: string;
  aiImprove: string;
  aiImproveTitle: string;
  aiImproveCount: NumberCopyFn;
  aiImproveRunning: string;
  aiImproveFailed: string;
  aiImproveNoSuggestions: string;
  aiImproveReadyToast: NumberCopyFn;
  aiImproveReady: NumberCopyFn;
  aiImproveCanLeave: string;
  aiImproveStale: string;
  aiDiffBefore: string;
  aiDiffAfter: string;
  aiSelectAll: string;
  aiAdoptSuggestion: CopyFn;
  aiSuggestionsDropped: CopyFn;
  aiBackToEdit: string;
  aiBackToDetail: string;
  aiDiffAdoptHint: CopyFn;
  aiRegenerate: string;
  adoptAll: string;
  adoptSelected: NumberCopyFn;
  improveAppliedOk: NumberCopyFn;
  improveAppliedReset: NumberCopyFn;
  aiImproveSaveFailed: string;
  aiImproveChatTitle: CopyFn;
  aiApplyError: string;
  aiWaited: SecondsCopyFn;
  aiStoppedInChat: string;
  aiImproveCancelled: string;
  aiModelConfigHint: string;
  aiFailedWith: CopyFn;
  chatUserPrompt: string;
  chatSystemPrompt: string;
  suggestionLabels: Record<string, string>;
  suggestionEmpty: string;
  savedResetToReview: string;
  errStepActionRequired: string;
  importTitle: string;
  downloadTemplate: string;
  importStart: string;
  importParsing: string;
  importDone: CopyFn;
  importDoneSkipped: CopyFn;
  importPreviewStats: CopyFn;
  importNoData: string;
  importAllInvalid: string;
  deleteConfirm: string;
  noSteps: string;
  noHistory: string;
  treeLabel: string;
  treeSearchPlaceholder: string;
  unlinkedRequirements: string;
  newModule: string;
  newSubmodule: string;
  renameModuleTitle: string;
  moduleNameLabel: string;
  moduleNamePlaceholder: string;
  parentModuleLabel: string;
  parentModuleRoot: string;
  moduleCreated: string;
  actionRename: string;
  deleteModuleTitle: string;
  deleteModuleMsg: (name: string, count: number, allVersions: boolean) => string;
  deletedModuleOk: (count: number) => string;
  nameRequired: string;
  moreActions: string;
  unclassified: string;
  allCases: string;
  treeEmpty: string;
  placeholderEmptyTitle: CopyFn;
  placeholderEmptyDesc: string;
  noDocument: string;
  noModule: string;
  treeTruncated: string;
  allPriorities: string;
  totalRows: CopyFn;
  cardCases: string;
  cardPending: string;
  cardApproved: string;
  cardRejected: string;
  cardVersionScope: string;
  copy: string;
  copiedOk: string;
  stepAction: string;
  stepExpected: string;
  stepNum: CopyFn;
  errorCodes: Record<string, string>;
  warnings: Record<string, string | CopyFn>;
  listTruncated: CopyFn;
  listTruncatedUnknown: string;
  importRowErrors: Record<string, string | CopyFn>;
  importRowLabel: CopyFn;
  importErrorsTitle: CopyFn;
  importErrorsMore: string;
  checkAll: string;
  historyActions: Record<string, string>;
  sourceLabels: Record<string, string>;
  aiNoRequirements: string;
  reqChangeChanged: string;
  editResetsToReview: string;
  perPageLabel: string;
}

const zh: Copy = {
  pageTitle: '测试用例',
  searchCases: '搜索用例',
  searchRequirements: '搜索模块',
  allVersions: '全部版本',
  versionRequired: '请先在顶栏选择或创建项目版本',
  statsBoardLabel: '用例评审统计',
  statsApproved: '已通过',
  statsRejected: '已驳回',
  statsPending: '待评审',
  statsApprovedTip: '已通过评审的用例，点击筛选',
  statsRejectedTip: '已驳回的用例，点击筛选',
  statsPendingTip: '待评审用例，点击筛选',
  newCase: '新建用例',
  editCase: '编辑用例',
  aiGenerate: 'AI 生成',
  syncChanged: '更新用例',
  syncChangedTitle: '更新用例',
  syncConfirm: '开始更新',
  syncAlreadyRunning: '更新用例任务仍在进行或已暂停，可在 AI 对话面板查看进度。',
  syncBusySame: '已有一个更新用例任务正在生成这批需求，可在 AI 对话面板查看进度。',
  syncBusyReplace: '已有一个更新用例任务在途，开始更新将替换它（在途回合会停止）。',
  syncScopeIntro: (n) => `本次将用 AI 更新以下 ${n} 条需求点对应的测试用例（修改后需重新评审）：`,
  syncNoChanges: '没有需要更新的新增 / 变更需求',
  syncResult: (n) => `更新完成，共生成 / 更新 ${n} 条用例`,
  syncFallbackReason: '需求内容已变更（未提供变更说明）',
  reqChangeNew: '新增',
  reqChangeNewTip: '该需求点为本次文档更新新增',
  reqChangeChangedTip: '该需求内容已修改，请核对关联测试用例',
  exportCases: '导出用例',
  importCases: '导入用例',
  colCode: '编号',
  colTitle: '标题',
  colPriority: '优先级',
  colStatus: '状态',
  colCreator: '创建人',
  colUpdated: '更新时间',
  colVersion: '版本',
  colActions: '操作',
  actionEdit: '编辑',
  actionReview: '评审',
  actionDelete: '删除',
  confirm: '确定',
  cancel: '取消',
  close: '关闭',
  save: '保存',
  delete: '删除',
  retry: '重试',
  loading: '加载中…',
  emptyCases: '暂无用例',
  selectedCount: (n) => `已选 ${n} 条`,
  clearSelection: '取消选择',
  generateUiAuto: '生成UI自动化',
  generateUiAutoTip: '把勾选的用例带到「UI 自动化」生成自动化脚本；超出单次携带上限的部分在对端弹窗内继续勾选',
  uiAutoPartial: (carried, total) => `已带前 ${carried} 条，其余 ${total} 条请在 UI 自动化生成弹窗内继续勾选`,
  submitReview: '提交评审',
  approve: '通过',
  reject: '驳回',
  batchDelete: '批量删除',
  statusLabels: { pending: '待评审', approved: '已通过', rejected: '已驳回' },
  fieldTitle: '标题',
  fieldModule: '模块',
  modulePlaceholder: '选择需求点或目录',
  fieldPriority: '优先级',
  fieldPreconditions: '前置条件',
  fieldSteps: '步骤',
  fieldRemark: '备注',
  fieldTags: '标签',
  tagsPlaceholder: '逗号分隔',
  fieldRequirements: '关联需求',
  addStep: '添加步骤',
  stepDrag: '拖动排序；也可按 Alt+↑ / ↓ 移动',
  stepActionPlaceholder: '操作',
  stepExpectedPlaceholder: '预期',
  stepRemove: '删除步骤',
  reviewTitle: '评审用例',
  deleteCaseTitle: '删除用例',
  deleteCaseMsg: (c) => `确定删除用例 ${c}？此操作不可恢复。`,
  savedOk: '已保存',
  deletedOk: '已删除',
  exportedOk: '已导出',
  reviewApprovedOk: '评审通过',
  reviewRejectedOk: '已驳回',
  reviewSubmittedOk: '已提交评审',
  batchApprovedOk: (n) => `已通过 ${n} 条`,
  batchRejectedOk: (n) => `已驳回 ${n} 条`,
  batchDeleteTitle: '批量删除用例',
  batchDeleteMsg: (n) => `确定删除选中的 ${n} 条用例？此操作不可恢复。`,
  batchDeleteAck: '我已知晓此操作不可恢复',
  batchDeletedOk: (d, s) => { const n = Number(s) || 0; return `已删除 ${d} 条${n > 0 ? `，跳过 ${s} 条` : ""}`; },
  batchNothingApprovable: '选中的用例中没有待评审的条目',
  batchNothingRejectable: '选中的用例中没有可驳回的待评审条目',
  errTitleRequired: '请填写标题',
  errUnknown: '操作失败，请重试',
  loadFailed: '加载失败',
  aiGenerateTitle: 'AI 生成用例',
  pickRequirements: '选择需求',
  startGenerate: '开始生成',
  aiGenerating: '生成中…',
  aiCancelRun: '取消生成',
  aiCancelling: '正在取消…',
  aiCancelled: '已取消',
  aiContinueRun: '继续生成',
  aiRetryFailed: (n) => `重试失败的 ${n} 批`,
  repick: '重新选择需求',
  aiSavedToast: (n) => `AI 已生成并保存 ${n} 条用例（待评审）`,
  aiSavedExisting: 'AI 生成的结果已保存在用例中（待评审）',
  aiSavedNone: '模型没有生成可用的用例',
  aiPausedTitle: '生成已中断，可继续生成或重新选择需求。',
  aiPartial: '部分批次失败，可重试失败批或重新选择需求。',
  aiResultHint: '结果已直接写入待评审用例，关闭后可在列表查看。',
  aiTruncatedNotice: '结果过大，仅保存了可见部分；任务已保留。',
  aiProgress: (done, total, items) => `已完成 ${done}/${total} 批 · 已生成 ${items} 条`,
  aiWaited: (sec) => {
    const m = Math.floor(sec / 60);
    const s = sec % 60;
    return m ? `已等待 ${m} 分 ${String(s).padStart(2, '0')} 秒` : `已等待 ${s} 秒`;
  },
  aiStoppedInChat: '已在 AI 对话中停止生成',
  aiImproveCancelled: '已取消本次 AI 优化',
  aiModelConfigHint: '（请先在「平台层 › 系统设置 › 模型配置」里启用默认模型）',
  aiFailedWith: (raw) => `AI 调用没有完成：${raw}`,
  chatUserPrompt: '提示词',
  chatSystemPrompt: '系统提示词',
  aiPickedCount: (n) => `已选 ${n} 条需求`,
  reqPickerEmpty: '没有匹配的需求',
  reqPickerUnavailable: '需求管理插件不可用',
  reqCaseCount: (n) => `${n} 条`,
  reqCaseCountTip: (n) => `已生成 ${n} 条用例`,
  reqNoVersion: '未分配版本',
  reqPickerCapped: (loaded, total) => `需求较多，仅显示前 ${loaded} 条（共 ${total} 条）`,
  loadMore: '加载更多',
  aiImprove: 'AI 优化',
  aiImproveTitle: '优化建议',
  aiImproveCount: (n) => `${n} 条建议`,
  aiImproveRunning: 'AI 正在分析这张用例…',
  aiImproveFailed: 'AI 优化未完成',
  aiImproveNoSuggestions: 'AI 没有给出优化建议',
  aiImproveReadyToast: (n) => `AI 已给出 ${n} 条优化建议，打开这条用例可以采纳`,
  aiImproveReady: (n) => `AI 已给出 ${n} 条优化建议`,
  aiImproveCanLeave: '可以返回编辑，生成完成后建议会保留。',
  aiImproveStale: '用例内容在生成期间已修改，请重新生成。',
  aiDiffBefore: '当前',
  aiDiffAfter: '优化后',
  aiSelectAll: '全选',
  aiAdoptSuggestion: (label) => `采纳「${label}」的建议`,
  aiSuggestionsDropped: (n) => `已忽略 ${n} 条无效建议`,
  aiBackToEdit: '返回编辑',
  aiBackToDetail: '返回详情',
  aiDiffAdoptHint: (picked, total) => `采纳 ${picked} / ${total} 条建议`,
  aiRegenerate: '重新生成',
  adoptAll: '全部采纳',
  adoptSelected: (n) => `采纳所选（${n}）`,
  improveAppliedOk: (n) => `已采纳 ${n} 条建议`,
  improveAppliedReset: (n) => `已采纳 ${n} 条建议；修改后状态已回到待评审，需要重新评审`,
  aiImproveSaveFailed: '建议已生成，但保存失败（刷新后会丢失）：',
  aiImproveChatTitle: (code) => `AI 优化用例 · ${code}`,
  aiApplyError: '用例已生成，但保存失败：',
  importTitle: '导入用例',
  downloadTemplate: '下载模板',
  importStart: '开始导入',
  importParsing: '解析中…',
  importDone: (n) => `已导入 ${n} 条用例`,
  importDoneSkipped: (n, m) => `已导入 ${n} 条用例；跳过 ${m} 条与已有用例重复`,
  importPreviewStats: (total, valid, invalid) => `共 ${total} 行：有效 ${valid}，无效 ${invalid}`,
  importNoData: '文件中没有数据行',
  importAllInvalid: '所有行都无效，无法导入',
  deleteConfirm: '确定删除？',
  noSteps: '没有步骤',
  noHistory: '暂无历史',
  treeLabel: '用例导航',
  treeSearchPlaceholder: '搜索目录',
  unlinkedRequirements: '未关联需求',
  newModule: '新建模块',
  newSubmodule: '新建子模块',
  renameModuleTitle: '重命名模块',
  moduleNameLabel: '模块名称',
  moduleNamePlaceholder: '例如：登录',
  parentModuleLabel: '上级模块',
  parentModuleRoot: '顶层',
  moduleCreated: '模块已创建',
  actionRename: '重命名',
  deleteModuleTitle: '删除模块',
  deleteModuleMsg: (name, count, allVersions) => allVersions
    ? `删除模块「${name}」及其子模块？全部版本中该模块下的 ${count} 条用例将一并删除，此操作不可恢复。`
    : `删除模块「${name}」及其子模块？本版本内该模块下的 ${count} 条用例将一并删除，此操作不可恢复。`,
  deletedModuleOk: (n) => `已删除模块及 ${n} 条用例`,
  nameRequired: '名称不能为空',
  moreActions: '更多操作',
  unclassified: '未分类',
  allCases: '全部用例',
  treeEmpty: '暂无关联需求',
  placeholderEmptyTitle: (label) => `「${label}」下还没有已关联的测试用例`,
  placeholderEmptyDesc: '把测试用例关联到该节点下的需求后，会显示在这里',
  noDocument: '未关联文档',
  noModule: '未分配模块',
  treeTruncated: '需求较多，左侧只列出了一部分',
  allPriorities: '全部优先级',
  totalRows: (n) => `共 ${n} 条`,
  cardCases: '用例总数',
  cardPending: '待评审',
  cardApproved: '已通过',
  cardRejected: '已驳回',
  cardVersionScope: '版本',
  copy: '复制',
  copiedOk: '已复制',
  stepAction: '操作',
  stepExpected: '预期',
  stepNum: (n) => `步骤 ${n}`,
  editResetsToReview: '编辑已通过的用例会重置为待评审',
  suggestionLabels: {
    title: '标题', priority: '优先级', preconditions: '前置条件', steps: '步骤', remark: '备注',
  },
  suggestionEmpty: '（空）',
  savedResetToReview: '已保存：修改后状态已回到待评审，需要重新评审',
  errStepActionRequired: '每一步都要填「操作」',
  perPageLabel: '条 / 页',
  aiNoRequirements: '请先选择需求',
  reqChangeChanged: '修改',
  errorCodes: {
    project_required: '项目上下文缺失',
    version_required: '请先选择项目版本',
    not_found: '条目不存在',
    duplicate_name: '模块已存在',
    invalid_input: '输入不合法',
    invalid_transition: '状态流转不合法',
    version_not_empty: '版本不为空',
    unsupported_file: '不支持的文件类型',
    file_too_large: '文件太大',
    parse_failed: '解析失败',
    template_invalid: '模板不合法',
    nothing_to_import: '没有可导入的行',
    too_many_rows: '行数超出上限',
    ai_output_invalid: 'AI 输出不合法',
    empty_ai_output: 'AI 没有返回内容',
    too_many_requirements: '关联需求超出上限',
    job_not_found: '生成任务不存在',
    job_replaced: '生成任务已被新的生成任务替换或已不存在；仍在进行的生成可在 AI 对话面板查看。',
    job_superseded: '任务已被其它页面接管',
    job_cancelled: '任务已取消',
    timeout: '请求超时',
    FORBIDDEN: '没有权限',
    INTERNAL_ERROR: '内部错误',
    permission_denied: '没有权限执行此操作',
    plugin_readonly_in_project: '当前项目中此插件只读',
    plugin_denied_by_project: '当前项目未启用此插件',
    empty_export: '没有可导出的用例',
    response_too_large: '应答过大',
    read_file_failed: '读取文件失败',
    unknown: '操作失败，请重试',
  },
  warnings: {
    truncated: (n) => `应答被截断，只返回了 ${n} 条`,
    duplicates: (n) => `${n} 条重复用例被跳过`,
    descriptions_clipped: '部分描述被截断',
    ai_output_truncated: 'AI 输出被截断',
    suggestions_dropped: '部分建议被丢弃',
    no_writes: '批次结束时模型没有写入任何用例，可能被上游截断',
  },
  listTruncated: (n) => `列表被截断，只显示前 ${n} 条`,
  listTruncatedUnknown: '列表被截断，结果不完整',
  importRowErrors: {
    title_required: '标题不能为空',
    title_too_long: '标题超出长度限制',
    module_too_long: '模块名超出长度限制',
    priority_invalid: '优先级只能是 P0 / P1 / P2',
    preconditions_too_long: '前置条件超出长度限制',
    remark_too_long: '备注超出长度限制',
    too_many_tags: '标签数量超出上限',
    tag_too_long: '标签超出长度限制',
    too_many_steps: '步骤数量超出上限',
    step_too_long: '步骤内容超出长度限制',
    step_action_missing: '步骤缺少操作',
    step_no_duplicate: '步骤重复',
    title_duplicate: (code) => `标题与已有用例 ${code} 重复`,
  },
  importRowLabel: (row) => `第 ${row} 行`,
  importErrorsTitle: (n) => `${n} 行有问题：`,
  importErrorsMore: '还有更多错误未列出',
  checkAll: '全选',
  historyActions: { create: '创建', update: '修改', submit: '提交评审', approve: '通过', reject: '驳回', improve: 'AI 优化' },
  sourceLabels: { manual: '手工', ai: 'AI' },
};

const en: Copy = {
  pageTitle: 'Test Cases',
  searchCases: 'Search cases',
  searchRequirements: 'Search modules',
  allVersions: 'All versions',
  versionRequired: 'Select or create a project version first',
  statsBoardLabel: 'Case review stats',
  statsApproved: 'Approved',
  statsRejected: 'Rejected',
  statsPending: 'Pending review',
  statsApprovedTip: 'Cases approved in review; click to filter',
  statsRejectedTip: 'Cases rejected in review; click to filter',
  statsPendingTip: 'Cases awaiting review; click to filter',
  newCase: 'New Case',
  editCase: 'Edit Case',
  aiGenerate: 'AI Generate',
  syncChanged: 'Update Cases',
  syncChangedTitle: 'Update Cases',
  syncConfirm: 'Start Update',
  syncAlreadyRunning:
    'An Update Cases job is still in progress or paused; follow it in the AI chat panel.',
  syncBusySame:
    'An Update Cases job is already generating these requirements; follow it in the AI chat panel.',
  syncBusyReplace:
    'An Update Cases job is already running; starting will replace it and its in-flight turns will stop.',
  syncScopeIntro: (n) => `AI will update the test cases of the ${n} changed requirement point(s) below (updates need re-review):`,
  syncNoChanges: 'No new or changed requirements to update',
  syncResult: (n) => `Update finished: ${n} case(s) generated / updated`,
  syncFallbackReason: 'Requirement content changed (no change note provided)',
  reqChangeNew: 'New',
  reqChangeNewTip: 'This requirement point is new in the document update',
  reqChangeChangedTip: 'This requirement changed — review its linked test cases',
  exportCases: 'Export',
  importCases: 'Import',
  colCode: 'Code',
  colTitle: 'Title',
  colPriority: 'Priority',
  colStatus: 'Status',
  colCreator: 'Creator',
  colUpdated: 'Updated',
  colVersion: 'Version',
  colActions: 'Actions',
  actionEdit: 'Edit',
  actionReview: 'Review',
  actionDelete: 'Delete',
  confirm: 'Confirm',
  cancel: 'Cancel',
  close: 'Close',
  save: 'Save',
  delete: 'Delete',
  retry: 'Retry',
  loading: 'Loading…',
  emptyCases: 'No test cases',
  selectedCount: (n) => `${n} selected`,
  clearSelection: 'Clear selection',
  generateUiAuto: 'Generate UI Automation',
  generateUiAutoTip: 'Hand the selected cases to UI Automation for script generation; selections beyond one handoff can be picked in the target dialog',
  uiAutoPartial: (carried, total) => `Carried the first ${carried} of ${total}; pick the rest in the UI Automation generate dialog`,
  submitReview: 'Submit for review',
  approve: 'Approve',
  reject: 'Reject',
  batchDelete: 'Delete',
  statusLabels: { pending: 'Pending', approved: 'Approved', rejected: 'Rejected' },
  fieldTitle: 'Title',
  fieldModule: 'Module',
  modulePlaceholder: 'Pick requirement points or directories',
  fieldPriority: 'Priority',
  fieldPreconditions: 'Preconditions',
  fieldSteps: 'Steps',
  fieldRemark: 'Remark',
  fieldTags: 'Tags',
  tagsPlaceholder: 'Comma separated',
  fieldRequirements: 'Linked requirements',
  addStep: 'Add step',
  stepDrag: 'Drag to reorder; or press Alt+↑ / ↓',
  stepActionPlaceholder: 'Action',
  stepExpectedPlaceholder: 'Expected result',
  stepRemove: 'Remove step',
  reviewTitle: 'Review Case',
  deleteCaseTitle: 'Delete Case',
  deleteCaseMsg: (c) => `Delete case ${c}? This cannot be undone.`,
  savedOk: 'Saved',
  deletedOk: 'Deleted',
  exportedOk: 'Exported',
  reviewApprovedOk: 'Approved',
  reviewRejectedOk: 'Rejected',
  reviewSubmittedOk: 'Submitted for review',
  batchApprovedOk: (n) => `Approved ${n} cases`,
  batchRejectedOk: (n) => `Rejected ${n} cases`,
  batchDeleteTitle: 'Delete Cases',
  batchDeleteMsg: (n) => `Delete ${n} selected cases? This cannot be undone.`,
  batchDeleteAck: 'I understand this cannot be undone',
  batchDeletedOk: (d, s) => { const n = Number(s) || 0; return `Deleted ${d} cases${n > 0 ? `, skipped ${s}` : ""}`; },
  batchNothingApprovable: 'None of the selected cases are pending review',
  batchNothingRejectable: 'None of the selected cases can be rejected',
  errTitleRequired: 'Title is required',
  errUnknown: 'Operation failed, please retry',
  loadFailed: 'Failed to load',
  aiGenerateTitle: 'AI Generate Cases',
  pickRequirements: 'Pick requirements',
  startGenerate: 'Start Generate',
  aiGenerating: 'Generating…',
  aiCancelRun: 'Cancel',
  aiCancelling: 'Cancelling…',
  aiCancelled: 'Cancelled',
  aiContinueRun: 'Continue generation',
  aiRetryFailed: (n) => `Retry ${n} failed batch(es)`,
  repick: 'Pick requirements again',
  aiSavedToast: (n) => `AI generated and saved ${n} case(s) awaiting review`,
  aiSavedExisting: 'The generated cases are already saved awaiting review',
  aiSavedNone: 'The model produced no usable cases',
  aiPausedTitle: 'Generation paused. Continue it or pick requirements again.',
  aiPartial: 'Some batches failed. Retry the failed batches or pick requirements again.',
  aiResultHint: 'Results were saved directly as pending cases; closing returns to the case list.',
  aiTruncatedNotice: 'The result was too large; only the visible part was saved and the job was kept.',
  aiProgress: (done, total, items) => `${done}/${total} batch(es) done · ${items} case(s) generated`,
  aiWaited: (sec) => {
    const m = Math.floor(sec / 60);
    const s = sec % 60;
    return m ? `Waited ${m}m ${String(s).padStart(2, '0')}s` : `Waited ${s}s`;
  },
  aiStoppedInChat: 'Generation stopped from the AI chat',
  aiImproveCancelled: 'AI improve cancelled',
  aiModelConfigHint: ' (Enable a default model under Platform › Settings › Model Config first.)',
  aiFailedWith: (raw) => `The AI call did not complete: ${raw}`,
  chatUserPrompt: 'Prompt',
  chatSystemPrompt: 'System prompt',
  aiPickedCount: (n) => `${n} requirements selected`,
  reqPickerEmpty: 'No matching requirements',
  reqPickerUnavailable: 'Requirements plugin unavailable',
  reqCaseCount: (n) => `${n}`,
  reqCaseCountTip: (n) => `${n} case(s) generated`,
  reqNoVersion: 'No version',
  reqPickerCapped: (loaded, total) => `Showing the first ${loaded} of ${total} requirements`,
  loadMore: 'Load more',
  aiImprove: 'AI Improve',
  aiImproveTitle: 'Improvement suggestions',
  aiImproveCount: (n) => `${n} suggestion(s)`,
  aiImproveRunning: 'AI is analyzing this case…',
  aiImproveFailed: 'AI improve did not complete',
  aiImproveNoSuggestions: 'AI has no suggestions for this case',
  aiImproveReadyToast: (n) => `AI has ${n} suggestion(s). Open this case to apply them.`,
  aiImproveReady: (n) => `AI returned ${n} suggestion(s)`,
  aiImproveCanLeave: 'You can go back to editing; suggestions are kept when ready.',
  aiImproveStale: 'The case changed while suggestions were being generated. Regenerate to review the new content.',
  aiDiffBefore: 'Current',
  aiDiffAfter: 'Suggested',
  aiSelectAll: 'Select all',
  aiAdoptSuggestion: (label) => `Adopt suggestion for ${label}`,
  aiSuggestionsDropped: (n) => `Ignored ${n} invalid suggestion(s)`,
  aiBackToEdit: 'Back to edit',
  aiBackToDetail: 'Back to details',
  aiDiffAdoptHint: (picked, total) => `${picked} of ${total} suggestion(s) selected`,
  aiRegenerate: 'Regenerate',
  adoptAll: 'Apply all',
  adoptSelected: (n) => `Apply selected (${n})`,
  improveAppliedOk: (n) => `Applied ${n} suggestion(s)`,
  improveAppliedReset: (n) => `Applied ${n} suggestion(s); the status is back in review because of the changes and needs a new review`,
  aiImproveSaveFailed: 'Suggestions were generated but could not be saved (they will be lost on refresh): ',
  aiImproveChatTitle: (code) => `AI improve case · ${code}`,
  aiApplyError: 'Cases were generated, but saving failed: ',
  importTitle: 'Import Cases',
  downloadTemplate: 'Download template',
  importStart: 'Import',
  importParsing: 'Parsing…',
  importDone: (n) => `Imported ${n} cases`,
  importDoneSkipped: (n, m) => `Imported ${n} cases; skipped ${m} duplicates of existing cases`,
  importPreviewStats: (total, valid, invalid) => `${total} rows: ${valid} valid, ${invalid} invalid`,
  importNoData: 'No data rows in file',
  importAllInvalid: 'All rows are invalid, cannot import',
  deleteConfirm: 'Confirm delete?',
  noSteps: 'No steps',
  noHistory: 'No history',
  treeLabel: 'Case navigation',
  treeSearchPlaceholder: 'Search directories',
  unlinkedRequirements: 'Unlinked requirements',
  newModule: 'New module',
  newSubmodule: 'New submodule',
  renameModuleTitle: 'Rename module',
  moduleNameLabel: 'Module name',
  moduleNamePlaceholder: 'e.g. Login',
  parentModuleLabel: 'Parent module',
  parentModuleRoot: 'Top level',
  moduleCreated: 'Module created',
  actionRename: 'Rename',
  deleteModuleTitle: 'Delete module',
  deleteModuleMsg: (name, count, allVersions) => allVersions
    ? `Delete module "${name}" and its submodules? All ${count} case(s) under it across all versions will be deleted. This cannot be undone.`
    : `Delete module "${name}" and its submodules? All ${count} case(s) under it in this version will be deleted. This cannot be undone.`,
  deletedModuleOk: (n) => `Module deleted with ${n} case(s)`,
  nameRequired: 'Name is required',
  moreActions: 'More actions',
  unclassified: 'Uncategorized',
  allCases: 'All cases',
  treeEmpty: 'No linked requirements',
  placeholderEmptyTitle: (label) => `No test cases linked under "${label}" yet`,
  placeholderEmptyDesc: 'Link test cases to requirements under this node and they will appear here',
  noDocument: 'No document',
  noModule: 'Unassigned module',
  treeTruncated: 'Many requirements — showing a subset',
  allPriorities: 'All priorities',
  totalRows: (n) => `${n} cases`,
  cardCases: 'Total cases',
  cardPending: 'Pending',
  cardApproved: 'Approved',
  cardRejected: 'Rejected',
  cardVersionScope: 'Version',
  copy: 'Copy',
  copiedOk: 'Copied',
  stepAction: 'Action',
  stepExpected: 'Expected',
  stepNum: (n) => `Step ${n}`,
  editResetsToReview: 'Editing an approved case resets it to pending',
  suggestionLabels: {
    title: 'Title', priority: 'Priority', preconditions: 'Preconditions', steps: 'Steps', remark: 'Remark',
  },
  suggestionEmpty: '(empty)',
  savedResetToReview: 'Saved: the status is back in review because of the changes and needs a new review',
  errStepActionRequired: 'Every step needs an action',
  perPageLabel: '/ page',
  aiNoRequirements: 'Select requirements first',
  reqChangeChanged: 'Modified',
  errorCodes: {
    project_required: 'Project context missing',
    version_required: 'Select a project version first',
    not_found: 'Not found',
    duplicate_name: 'Directory already exists',
    invalid_input: 'Invalid input',
    invalid_transition: 'Invalid transition',
    version_not_empty: 'Version is not empty',
    unsupported_file: 'Unsupported file type',
    file_too_large: 'File too large',
    parse_failed: 'Parse failed',
    template_invalid: 'Invalid template',
    nothing_to_import: 'Nothing to import',
    too_many_rows: 'Too many rows',
    ai_output_invalid: 'AI output invalid',
    empty_ai_output: 'AI returned no content',
    too_many_requirements: 'Too many linked requirements',
    job_not_found: 'Generation job not found',
    job_replaced:
      'The generation job was replaced by a newer one or no longer exists; an in-flight generation can be followed in the AI chat panel.',
    job_superseded: 'Job taken over by another page',
    job_cancelled: 'Job cancelled',
    timeout: 'Request timed out',
    FORBIDDEN: 'Forbidden',
    INTERNAL_ERROR: 'Internal error',
    permission_denied: 'Permission denied',
    plugin_readonly_in_project: 'This plugin is read-only in the current project',
    plugin_denied_by_project: 'This plugin is not enabled for the current project',
    empty_export: 'No cases to export',
    response_too_large: 'Response too large',
    read_file_failed: 'Failed to read file',
    unknown: 'Operation failed, please retry',
  },
  warnings: {
    truncated: (n) => `Response truncated, only ${n} returned`,
    duplicates: (n) => `${n} duplicate cases skipped`,
    descriptions_clipped: 'Some descriptions were clipped',
    ai_output_truncated: 'AI output truncated',
    suggestions_dropped: 'Some suggestions dropped',
    no_writes: 'The model wrote no cases before the batch ended (possibly truncated upstream)',
  },
  listTruncated: (n) => `List truncated, showing first ${n}`,
  listTruncatedUnknown: 'List truncated, results incomplete',
  importRowErrors: {
    title_required: 'Title is required',
    title_too_long: 'Title exceeds length limit',
    module_too_long: 'Module name exceeds length limit',
    priority_invalid: 'Priority must be P0 / P1 / P2',
    preconditions_too_long: 'Preconditions exceed length limit',
    remark_too_long: 'Remark exceeds length limit',
    too_many_tags: 'Too many tags',
    tag_too_long: 'Tag exceeds length limit',
    too_many_steps: 'Too many steps',
    step_too_long: 'Step exceeds length limit',
    step_action_missing: 'Step missing action',
    step_no_duplicate: 'Duplicate steps',
    title_duplicate: (code) => `Title duplicates existing case ${code}`,
  },
  importRowLabel: (row) => `Row ${row}`,
  importErrorsTitle: (n) => `${n} rows have issues:`,
  importErrorsMore: 'More errors not listed',
  checkAll: 'Select all',
  historyActions: { create: 'Created', update: 'Updated', submit: 'Submitted', approve: 'Approved', reject: 'Rejected', improve: 'AI improved' },
  sourceLabels: { manual: 'Manual', ai: 'AI' },
};

export const COPIES: Record<Language, Copy> = { zh, en };
export function getCopy(lang: Language): Copy { return COPIES[lang] || zh; }
