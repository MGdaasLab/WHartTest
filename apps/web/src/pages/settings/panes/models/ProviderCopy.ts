import type { Language } from '../../../../host';

/** 服务商（模型池上层实体）的文案与错误码映射：零依赖，apps/web/tests 在 node 里直接驱动。 */
export type ProviderProtocol = 'openai-completions' | 'openai-responses' | 'anthropic';

export const PROVIDER_PROTOCOLS: ProviderProtocol[] = [
  'openai-completions',
  'openai-responses',
  'anthropic',
];

/**
 * 新建服务商时的预设：只预填协议 / 地址 / 档位，全部可改。
 * `key` 是稳定的英文标识（接口里的 providerKey），`name` 只用于预填服务商名称；
 * 界面上的展示名一律经 providerKeyLabel 取（WHTEST-1230：custom 显示成「自定义」）。
 */
export interface ProviderPreset {
  key: string;
  name: string;
  protocol: ProviderProtocol;
  baseUrl: string;
  contextWindow: string;
  levels: string[];
}

export const PROVIDER_PRESETS: ProviderPreset[] = [
  {
    key: 'DeepSeek',
    name: 'DeepSeek',
    protocol: 'openai-completions',
    baseUrl: 'https://api.deepseek.com/v1',
    contextWindow: '128K',
    levels: ['off', 'low', 'medium', 'high'],
  },
  {
    key: 'OpenAI',
    name: 'OpenAI',
    protocol: 'openai-responses',
    baseUrl: 'https://api.openai.com/v1',
    contextWindow: '256K',
    levels: ['minimal', 'low', 'medium', 'high'],
  },
  {
    key: 'Anthropic',
    name: 'Anthropic',
    protocol: 'anthropic',
    baseUrl: 'https://api.anthropic.com/v1',
    contextWindow: '200K',
    levels: ['off', 'low', 'medium', 'high', 'xhigh'],
  },
  {
    key: 'custom',
    name: 'custom',
    protocol: 'openai-completions',
    baseUrl: '',
    contextWindow: '128K',
    levels: ['off', 'low', 'medium', 'high'],
  },
];

/**
 * 内置供应商标识的展示名（WHTEST-1230）：接口里的值保持稳定的英文 key 不变，只换界面文案。
 * DeepSeek / OpenAI / Anthropic 是品牌名、中英同形，不需要登记；自定义是唯一的普通词。
 */
const PROVIDER_KEY_LABELS: Record<string, Record<Language, string>> = {
  custom: { zh: '自定义', en: 'Custom' },
};

/** 供应商标识 → 当前语言的展示名；没登记的标识（用户自填的 GLM / Qwen 等）原样返回。 */
export function providerKeyLabel(key: string, language: Language): string {
  const raw = String(key || '');
  // 用表内自有键查询：标识来自服务端数据，'constructor' / 'toString' 这类原型成员不能被当成文案。
  const normalized = raw.trim().toLowerCase();
  if (Object.prototype.hasOwnProperty.call(PROVIDER_KEY_LABELS, normalized)) {
    return PROVIDER_KEY_LABELS[normalized][language];
  }
  return raw;
}

export interface ProviderCopy {
  pageTitle: string;
  refresh: string;
  refreshing: string;
  batchTest: string;
  batchRunning: (done: number, total: number) => string;
  newProvider: string;
  poolTitle: string;
  poolCount: (count: number) => string;
  poolLoading: string;
  /** 未归属任何服务商的历史模型分组的名字。 */
  unassignedProvider: string;
  unassignedHint: string;
  retry: string;
  loadFailed: string;
  emptyTitle: string;
  emptyDesc: string;
  // 服务商卡片
  providerActions: string;
  protocolLabel: (protocol: ProviderProtocol) => string;
  modelCount: (count: number) => string;
  probeNever: string;
  probeOk: (latency: number) => string;
  probeFail: string;
  testProvider: string;
  testingProvider: string;
  addModel: string;
  editProvider: string;
  deleteProvider: string;
  expandModels: string;
  collapseModels: string;
  providerDisabled: string;
  providerDisabledHint: string;
  noModelsYet: string;
  noModelsYetHint: string;
  clearKey: string;
  clearKeyHint: (masked: string) => string;
  // 模型行
  defaultTag: string;
  /** WHTEST-1229：默认模型所属的服务商（旗下有默认模型）在卡片标题旁的实底标记。 */
  defaultProviderTag: string;
  disabledTag: string;
  chatTag: string;
  embeddingTag: string;
  modelSummaryContext: (ctx: string) => string;
  modelSummaryOutput: (out: string) => string;
  modelSummaryVision: string;
  modelSummaryTools: string;
  modelSummaryReasoning: (count: number) => string;
  modelNotTested: string;
  modelTestOk: (latency: number) => string;
  modelTestFail: string;
  testModel: string;
  testingModel: string;
  /** 「测试工具调用」：带 1 个 dummy tool 的最小请求，验证网关是否支持 tools 参数。 */
  testModelTools: string;
  testingModelTools: string;
  openModel: string;
  closeModel: string;
  name: string;
  namePlaceholder: string;
  modelId: string;
  modelIdPlaceholder: string;
  contextWindow: string;
  contextWindowPlaceholder: string;
  maxOutput: string;
  maxOutputHint: (limit: string) => string;
  /** WHTEST-816：配置的最大输出超出 models.dev 推荐值（只是提示，不拦截）。 */
  maxOutputOverflow: (configured: string, recommended: string) => string;
  supportsVision: string;
  supportsTools: string;
  reasoningLevels: string;
  defaultLevel: string;
  defaultLevelAria: string;
  levelMapping: string;
  levelMappingHint: string;
  levelMappingPlaceholder: string;
  levelMappingAria: (level: string) => string;
  samplingLegend: string;
  temperature: string;
  topP: string;
  maxIters: string;
  maxItersPlaceholder: (def: number) => string;
  timeout: string;
  concurrency: string;
  stream: string;
  fallbackLegend: string;
  fallbackEnabled: string;
  fallbackModel: string;
  fallbackPlaceholder: string;
  fallbackEmpty: string;
  runtimeLegend: string;
  /** WHTEST-1051：向量模型没有「每轮最大步数」，运行时分组标题不得含「步数」。 */
  runtimeLegendEmbedding: string;
  systemPrompt: string;
  systemPromptPlaceholder: string;
  status: string;
  enabled: string;
  setDefault: string;
  /** 行头「设为默认」请求进行中的按钮文案。 */
  setDefaultBusy: string;
  save: string;
  saving: string;
  cancel: string;
  unsavedHint: string;
  /** 只读用户展开模型行：参数可看不可改。 */
  readOnlyHint: string;
  close: string;
  /** 批量添加模型：默认参数优先取 models.dev 推荐（WHTEST-1015），未命中用服务商预设。 */
  catalogDefaultsHint: string;
  deleteModel: string;
  // 服务商弹窗
  createProviderTitle: string;
  editProviderTitle: string;
  preset: string;
  providerName: string;
  providerNamePlaceholder: string;
  providerKey: string;
  providerKeyHint: string;
  protocol: string;
  baseUrl: string;
  apiKey: string;
  apiKeyPlaceholderNew: string;
  apiKeyPlaceholderEdit: string;
  apiKeyHintEdit: (masked: string) => string;
  showKey: string;
  hideKey: string;
  customHeaders: string;
  addHeader: string;
  headerKeyPlaceholder: string;
  headerValuePlaceholder: string;
  headerValueSavedPlaceholder: (masked: string) => string;
  removeHeader: string;
  fetchModels: string;
  fetchingModels: string;
  remoteLegend: string;
  remoteHint: (count: number) => string;
  remoteEmpty: string;
  selectAll: string;
  clearSelection: string;
  selectedCount: (count: number) => string;
  /** WHTEST-1264：createRequiresModels 时一个模型都没勾的占位提示（平台页不传该开关，不出现）。 */
  createNeedsModels: string;
  createProviderAction: string;
  saveProviderAction: string;
  errProviderName: string;
  errBaseUrl: string;
  errHeaderKey: (key: string) => string;
  errHeaderDuplicate: (key: string) => string;
  errHeaderValue: (key: string) => string;
  errName: string;
  errModelId: string;
  errReasoningLevels: string;
  errTemperature: string;
  errTopP: string;
  errMaxOutput: string;
  errMaxOutputExceedsContext: (ctx: string) => string;
  errMaxIters: string;
  errTimeout: string;
  errConcurrency: string;
  errFallbackModel: string;
  errSystemPromptLength: string;
  // 添加模型弹窗
  addModelsTitle: (provider: string) => string;
  addModelsHint: string;
  addModelsManual: string;
  addModelsManualPlaceholder: string;
  addModelsManualAdd: string;
  addModelsAction: string;
  addModelsEmpty: string;
  // 确认框
  deleteProviderTitle: string;
  deleteProviderBody: (name: string, count: number) => string;
  deleteModelTitle: string;
  deleteModelBody: (name: string) => string;
  toggleProviderTitle: (enabled: boolean) => string;
  toggleProviderBody: (name: string, enabled: boolean) => string;
  toggleModelTitle: (enabled: boolean) => string;
  toggleModelBody: (name: string, enabled: boolean) => string;
  confirmDelete: string;
  confirmDisable: string;
  confirmEnable: string;
  // 提示
  toastProviderCreated: (name: string) => string;
  toastProviderUpdated: (name: string) => string;
  toastProviderDeleted: (name: string) => string;
  toastProviderToggled: (name: string, enabled: boolean) => string;
  toastProbe: (message: string) => string;
  toastModelSaved: (name: string) => string;
  toastModelToggled: (name: string, enabled: boolean) => string;
  toastModelSetDefault: (name: string) => string;
  /** 服务端没把默认位落下来（已停用的模型不落默认、也不报错）时的提示。 */
  toastModelSetDefaultFailed: string;
  toastModelDeleted: (name: string) => string;
  /** WHTEST-1323: 批量删除模型的入口、二次确认与结果提示。 */
  batchDeleteBtn: string;
  batchDeleteAria: (provider: string) => string;
  toastModelsDeleted: (count: number) => string;
  batchDeletePartial: (deleted: number, notes: string) => string;
  /** WHTEST-1324: 模型池还没有该类型默认模型时，批量添加的第一个模型自动设为默认的提示。 */
  toastFirstModelDefaulted: (name: string) => string;
  /** 批量添加的结果提示（WHTEST-1242）：跳过的条目逐条列出模型 ID 与原因，不静默吞掉。 */
  toastModelsAdded: (created: number) => string;
  toastModelsSkipped: (created: number, notes: string) => string;
  /** 把「模型 ID 列表 + 原因」拼成一段说明：括号与分隔符中英文不同，交给文案。 */
  skipNotes: (groups: { ids: string[]; reason: string }[]) => string;
  /** 批量添加的跳过原因：同一服务商下已有同一个模型 ID（唯一性按「服务商 × 模型 ID」判）。 */
  skipReasonUpstream: string;
  /** 存量库里残留的旧名称唯一索引造成的冲突。 */
  skipReasonName: string;
  skipReasonOther: (code: string) => string;
  toastBatchTests: (passed: number, failed: number) => string;
  toastNoEnabledModels: string;
  // 按模块分配
  routingTitle: string;
  routingCount: (count: number) => string;
  routingFollowAll: string;
  routingSaving: string;
  routingSave: (count: number) => string;
  routingSaveIdle: string;
  routingColModule: string;
  routingColPurpose: string;
  routingColModel: string;
  routingColSource: string;
  routingColLast: string;
  routingFollowChat: string;
  routingFollowEmbedding: string;
  routingDisabledSuffix: string;
  routingModelAria: (name: string) => string;
  /** 同名模型并存的存量路由（WHTEST-1293）：绑定已固化不漂移，提示管理员重新选择确认归属。 */
  routingAmbiguousHint: string;
  routingSaveTitle: string;
  routingSaveBody: string;
  routingResetTitle: string;
  routingResetBody: string;
  // 迁移提示
  migrationTitle: (providers: number, models: number) => string;
  /** 迁移告警列表：服务端只给 {modelId, reason}，这里按原因码本地化。 */
  migrationWarnings: (warnings: { modelId?: string; reason?: string }[]) => string;
  migrationDetail: string;
  dismiss: string;
  // 错误码
  errProviderNotFound: string;
  errProviderAmbiguous: string;
  errProviderNameConflict: string;
  errModelNameConflict: string;
  errModelUpstreamConflict: string;
  errInvalidBaseUrl: string;
  errInvalidModelParam: string;
  errModelNotFound: string;
  errSecretKeyUnavailable: string;
  errPermissionDenied: string;
  errFallback: string;
}

const ZH_PROTOCOL: Record<ProviderProtocol, string> = {
  'openai-completions': 'OpenAI 兼容',
  'openai-responses': 'OpenAI Responses',
  anthropic: 'Anthropic Messages',
};

const EN_PROTOCOL: Record<ProviderProtocol, string> = {
  'openai-completions': 'OpenAI Compatible',
  'openai-responses': 'OpenAI Responses',
  anthropic: 'Anthropic Messages',
};

/** 迁移告警的原因码（服务端 model_pool/migration.py 的 WARN_*）→ 本地文案。 */
const MIGRATION_REASON_COPY: Record<string, Record<Language, string>> = {
  dangling_fallback: {
    zh: '备用模型已不存在，已清空并关闭降级',
    en: 'Fallback model no longer exists; cleared and failover disabled',
  },
  unknown_protocol: {
    zh: '协议未知，已按 OpenAI 兼容处理',
    en: 'Unknown protocol; treated as OpenAI compatible',
  },
  skipped_record: {
    zh: '记录重复或格式非法，已跳过',
    en: 'Duplicate or malformed record; skipped',
  },
};

function migrationReasonText(reason: string | undefined, language: Language): string {
  const key = String(reason || '');
  const entry = MIGRATION_REASON_COPY[key];
  if (entry) return entry[language];
  return language === 'en' ? 'migration warning' : '迁移告警';
}

export const PROVIDER_COPY: Record<Language, ProviderCopy> = {
  zh: {
    pageTitle: '模型配置',
    refresh: '刷新',
    refreshing: '刷新中…',
    batchTest: '批量测试',
    batchRunning: (done, total) => ''.concat('测试中 ', String(done), '/', String(total)),
    newProvider: '新建服务商',
    poolTitle: '模型池',
    poolCount: (count) => ''.concat(String(count), ' 个服务商'),
    poolLoading: '加载中',
    unassignedProvider: '未归属服务商',
    unassignedHint: '这些模型还没挂到任何服务商（旧数据），只能查看与测试；请到对应服务商下重新添加。',
    retry: '重试',
    loadFailed: '模型配置加载失败',
    emptyTitle: '尚未配置模型服务商',
    emptyDesc: '新建服务商并填入 Base URL 与 API Key，再从它的模型列表里挑模型。',
    providerActions: '更多操作',
    protocolLabel: (protocol) => ZH_PROTOCOL[protocol],
    modelCount: (count) => ''.concat(String(count), ' 个模型'),
    probeNever: '尚未探测',
    probeOk: (latency) => ''.concat(String(latency), ' ms'),
    probeFail: '不可达',
    testProvider: '测试服务商',
    testingProvider: '探测中…',
    addModel: '添加模型',
    editProvider: '编辑',
    deleteProvider: '删除',
    expandModels: '展开模型',
    collapseModels: '收起模型',
    providerDisabled: '已停用',
    providerDisabledHint: '服务商停用后，其下模型一律不可用。',
    noModelsYet: '还没有模型',
    noModelsYetHint: '从「添加模型」按远端列表多选，或手动填模型 ID。',
    clearKey: '清除已存密钥',
    clearKeyHint: (masked) => ''.concat('当前密钥：', masked, '（留空沿用）'),
    defaultTag: '默认',
    defaultProviderTag: '默认服务商',
    disabledTag: '已停用',
    chatTag: '对话',
    embeddingTag: '向量',
    modelSummaryContext: (ctx) => ''.concat(ctx, ' 上下文'),
    modelSummaryOutput: (out) => ''.concat(out, ' 输出'),
    modelSummaryVision: '视觉',
    modelSummaryTools: '工具',
    modelSummaryReasoning: (count) => ''.concat(String(count), ' 档推理'),
    modelNotTested: '尚未测试',
    modelTestOk: (latency) => ''.concat('连通 ', String(latency), ' ms'),
    modelTestFail: '不可用',
    testModel: '测试',
    testingModel: '测试中…',
    testModelTools: '测试工具',
    testingModelTools: '测试中…',
    openModel: '展开配置',
    closeModel: '收起配置',
    name: '名称',
    namePlaceholder: '如 DeepSeek-V4',
    modelId: '模型 ID',
    modelIdPlaceholder: '如 deepseek-chat',
    contextWindow: '上下文窗口',
    contextWindowPlaceholder: '如 128K / 1M',
    maxOutput: '最大输出 Token',
    maxOutputHint: (limit) => ''.concat('上限 ', limit),
  maxOutputOverflow: (configured, recommended) =>
    ''.concat('最大输出 ', configured, ' 超出 models.dev 推荐值 ', recommended, '：按配置原样发往上游，可在下方「应用推荐值」。'),
    supportsVision: '支持视觉 / 多模态',
    supportsTools: '支持工具调用',
    reasoningLevels: '推理档位',
    defaultLevel: '默认档位',
    defaultLevelAria: '默认推理档位',
    levelMapping: '档位映射',
    levelMappingHint: '留空则沿用内置映射（平台档位 → 上游 reasoning_effort）。',
    levelMappingPlaceholder: '同档位',
    levelMappingAria: (level) => ''.concat(level, ' 档位的上游取值'),
    samplingLegend: '采样与输出',
    temperature: '温度 (Temperature)',
    topP: 'Top-P',
    maxIters: '每轮最大步数',
    maxItersPlaceholder: (def) => ''.concat('默认 ', String(def)),
    timeout: '超时时间（秒）',
    concurrency: '并发上限',
    stream: '流式输出',
    fallbackLegend: '失败降级',
    fallbackEnabled: '调用失败时自动降级到备用模型',
    fallbackModel: '备用模型',
    fallbackPlaceholder: '选择同类型备用模型…',
    fallbackEmpty: '模型池中暂无其他同类型模型可选',
    runtimeLegend: '步数、超时与并发',
  runtimeLegendEmbedding: '超时与并发',
    systemPrompt: '系统提示词',
    systemPromptPlaceholder: '可选：覆盖默认系统提示词',
    status: '状态',
    enabled: '启用',
    setDefault: '设为默认',
    setDefaultBusy: '设置中…',
    save: '保存',
    saving: '保存中…',
    cancel: '取消',
    unsavedHint: '改动只在点「保存」后落库。',
  readOnlyHint: '只读：当前账号没有编辑模型的权限，参数可查看不可修改。',
  close: '收起',
  catalogDefaultsHint: '默认参数优先取 models.dev 推荐，未命中时用服务商预设。',
    deleteModel: '删除模型',
    createProviderTitle: '新建服务商',
    editProviderTitle: '编辑服务商',
    preset: '预设',
    providerName: '名称',
    providerNamePlaceholder: '如 OpenAI 生产',
    providerKey: '服务商标识',
    providerKeyHint: '用于模型记录与请求日志（保持英文）；默认跟随名称自动生成，可手动修改。',
    protocol: '协议',
    baseUrl: 'Base URL',
    apiKey: 'API Key',
    apiKeyPlaceholderNew: '未配置可留空（本地免密端点）',
    apiKeyPlaceholderEdit: '留空沿用已存密钥',
    apiKeyHintEdit: (masked) => ''.concat('当前密钥：', masked),
    showKey: '显示密钥',
    hideKey: '隐藏密钥',
    customHeaders: '自定义请求头',
    addHeader: '添加请求头',
    headerKeyPlaceholder: 'Header 名称，如 X-Org-Id',
    headerValuePlaceholder: 'Header 值',
    headerValueSavedPlaceholder: (masked) => ''.concat('已存：', masked, '（留空沿用）'),
    removeHeader: '移除请求头',
    fetchModels: '拉取模型列表',
    fetchingModels: '拉取中…',
    remoteLegend: '从远端列表多选',
    remoteHint: (count) => ''.concat('拉到 ', String(count), ' 个模型，勾选后随服务商一起创建。'),
    remoteEmpty: '远端没有返回模型，可先创建服务商，再手动添加模型。',
    selectAll: '全选',
    clearSelection: '清空',
    selectedCount: (count) => ''.concat('已选 ', String(count)),
    createNeedsModels: '请先「拉取列表」并至少勾选一个模型，再创建供应商',
    createProviderAction: '创建服务商',
    saveProviderAction: '保存服务商',
    errProviderName: '请填写服务商名称。',
    errBaseUrl: 'Base URL 必须以 http:// 或 https:// 开头。',
    errHeaderKey: (key) => ''.concat('请求头名称「', key, '」格式无效，仅允许 HTTP Token 字符。'),
    errHeaderDuplicate: (key) => ''.concat('自定义请求头「', key, '」重复。'),
    errHeaderValue: (key) => ''.concat('请填写请求头「', key, '」的值。'),
    errName: '请填写模型名称。',
    errModelId: '请填写模型 ID（服务商侧的 model 名称）。',
    errReasoningLevels: '请至少勾选一个推理档位。',
    errTemperature: '温度（Temperature）须在 0 到 2 之间。',
    errTopP: 'Top-P 须大于 0 且不超过 1。',
    errMaxOutput: '最大输出 Token 须为 1 – 10,000,000 的整数（支持 K / M 简写）。',
    errMaxOutputExceedsContext: (ctx) => ''.concat('最大输出 Token 不能超过上下文窗口（', ctx, '）。'),
    errMaxIters: '每轮最大步数须为 1 – 100,000 的整数，留空则用默认值。',
    errTimeout: '超时时间须为 5 – 3,600 秒的整数。',
    errConcurrency: '并发上限须为 1 – 1,024 的整数。',
    errFallbackModel: '启用失败降级时请选择备用模型。',
    errSystemPromptLength: '系统提示词不能超过 100,000 字符。',
    addModelsTitle: (provider) => ''.concat('为 ', provider, ' 添加模型'),
    addModelsHint: '勾选远端模型批量添加，或手动填模型 ID 后回车。',
    addModelsManual: '模型 ID',
    addModelsManualPlaceholder: '如 gpt-5-mini',
    addModelsManualAdd: '加入',
    addModelsAction: '添加所选',
    addModelsEmpty: '还没有选择任何模型。',
    deleteProviderTitle: '删除服务商',
    deleteProviderBody: (name, count) =>
      count > 0
        ? ''.concat(
            '删除服务商「',
            name,
            '」将同时删除该服务商下的 ',
            String(count),
            ' 个模型，不可恢复；其密钥与请求头会一并移除。',
          )
        : ''.concat('删除服务商「', name, '」后不可恢复，其密钥与请求头会一并移除。'),
    deleteModelTitle: '删除模型',
    deleteModelBody: (name) => ''.concat('删除后不可恢复：模型「', name, '」的配置会被永久移除。'),
    toggleProviderTitle: (enabled) => (enabled ? '启用服务商' : '停用服务商'),
    toggleProviderBody: (name, enabled) =>
      enabled
        ? ''.concat('确认启用「', name, '」？其下模型将恢复可用。')
        : ''.concat('停用「', name, '」后，其下模型一律不参与对话与模块路由。'),
    toggleModelTitle: (enabled) => (enabled ? '启用模型' : '停用模型'),
    toggleModelBody: (name, enabled) =>
      enabled
        ? ''.concat('确认启用模型「', name, '」？')
        : ''.concat('停用「', name, '」后它不再参与对话与模块路由。'),
    confirmDelete: '删除',
    confirmDisable: '停用',
    confirmEnable: '启用',
    toastProviderCreated: (name) => ''.concat('已创建服务商 ', name),
    toastProviderUpdated: (name) => ''.concat('已保存服务商 ', name),
    toastProviderDeleted: (name) => ''.concat('已删除服务商 ', name),
    toastProviderToggled: (name, enabled) => ''.concat(enabled ? '已启用 ' : '已停用 ', name),
    toastProbe: (message) => message,
    toastModelSaved: (name) => ''.concat('已保存模型 ', name),
    toastModelToggled: (name, enabled) => ''.concat(enabled ? '已启用 ' : '已停用 ', name),
    toastModelSetDefault: (name) => ''.concat('已将 ', name, ' 设为默认模型'),
    toastModelSetDefaultFailed: '设为默认未生效：请确认该模型及其服务商均已启用',
    toastModelDeleted: (name) => ''.concat('已删除模型 ', name),
    batchDeleteBtn: '批量删除',
    batchDeleteAria: (provider) => ''.concat('批量删除服务商 ', provider, ' 下的模型'),
    toastModelsDeleted: (count) => ''.concat('已删除 ', String(count), ' 个模型'),
    batchDeletePartial: (deleted, notes) =>
      ''.concat('已删除 ', String(deleted), ' 个模型；失败：', notes),
    toastFirstModelDefaulted: (name) => ''.concat('首个模型已自动设为默认：', name),
    toastModelsAdded: (created) => ''.concat('已添加 ', String(created), ' 个模型'),
    toastModelsSkipped: (created, notes) => ''.concat('已添加 ', String(created), ' 个模型；未添加：', notes),
    skipNotes: (groups) =>
      groups.map((group) => ''.concat(group.ids.join('、'), '（', group.reason, '）')).join('；'),
    skipReasonUpstream: '该服务商下已存在',
    skipReasonName: '名称已被其他模型占用',
    skipReasonOther: (code) => ''.concat('未添加（', code, '）'),
    toastBatchTests: (passed, failed) =>
      failed
        ? ''.concat('批量测试完成：', String(passed), ' 个通过，', String(failed), ' 个不可用')
        : ''.concat('批量测试完成：', String(passed), ' 个模型全部连通'),
    toastNoEnabledModels: '没有已启用的模型可测试，请先启用模型。',
    routingTitle: '按模块分配模型',
    routingCount: (count) => ''.concat(String(count), ' 个模块'),
    routingFollowAll: '全部跟随默认',
    routingSaving: '保存中…',
    routingSave: (count) => ''.concat('保存路由（', String(count), '）'),
    routingSaveIdle: '保存路由',
    routingColModule: '模块',
    routingColPurpose: '用途',
    routingColModel: '模型',
    routingColSource: '来源',
    routingColLast: '最近调用',
    routingFollowChat: '跟随默认模型',
    routingFollowEmbedding: '跟随默认向量模型',
    routingDisabledSuffix: '（已停用）',
    routingModelAria: (name) => ''.concat(name, ' 模型'),
    routingAmbiguousHint: '存在同名模型：绑定已固定到当前解析的记录，请重新选择以确认归属',
    routingSaveTitle: '保存模块路由',
    routingSaveBody: '确认把以下模块的模型选择写回服务端？',
    routingResetTitle: '全部跟随默认',
    routingResetBody: '将清除全部模块的独立配置，所有模块恢复继承默认模型。',
    migrationTitle: (providers, models) =>
      ''.concat('已迁移 ', String(providers), ' 个服务商 / ', String(models), ' 个模型'),
    migrationWarnings: (warnings) =>
      warnings
        .map((item) => {
          const reason = migrationReasonText(item.reason, 'zh');
          const modelId = item.modelId ? item.modelId : '';
          return modelId ? ''.concat(modelId, '：', reason) : reason;
        })
        .join('；'),
    migrationDetail: '查看详情',
    dismiss: '关闭提示',
    errProviderNotFound: '服务商不存在或已被删除，请刷新后重试',
    errProviderAmbiguous: '同名同地址的服务商不止一个，请指定服务商后重试',
    errProviderNameConflict: '已有同名服务商',
    errModelNameConflict: '已有同名模型',
    errModelUpstreamConflict: '该服务商下已存在相同的模型 ID，请编辑已有模型或换一个 ID。',
    errInvalidBaseUrl: 'Base URL 格式不正确，必须以 http:// 或 https:// 开头',
    errInvalidModelParam: '模型参数不合法',
    errModelNotFound: '模型不存在或已被删除，请刷新后重试',
    errSecretKeyUnavailable: '主密钥不可用，请联系管理员',
    errPermissionDenied: '没有权限执行该操作',
    errFallback: '操作失败，请稍后重试',
  },
  en: {
    pageTitle: 'Model settings',
    refresh: 'Refresh',
    refreshing: 'Refreshing…',
    batchTest: 'Test all',
    batchRunning: (done, total) => ''.concat('Testing ', String(done), '/', String(total)),
    newProvider: 'New provider',
    poolTitle: 'Model pool',
    poolCount: (count) => ''.concat(String(count), count === 1 ? ' provider' : ' providers'),
    poolLoading: 'Loading',
    unassignedProvider: 'Unassigned',
    unassignedHint: 'These models are not attached to any provider (legacy data). Read and test only; re-add them under a provider.',
    retry: 'Retry',
    loadFailed: 'Failed to load model settings',
    emptyTitle: 'No provider configured yet',
    emptyDesc: 'Create a provider with its Base URL and API key, then pick models from its list.',
    providerActions: 'More actions',
    protocolLabel: (protocol) => EN_PROTOCOL[protocol],
    modelCount: (count) => ''.concat(String(count), count === 1 ? ' model' : ' models'),
    probeNever: 'Not probed',
    probeOk: (latency) => ''.concat(String(latency), ' ms'),
    probeFail: 'Unreachable',
    testProvider: 'Test provider',
    testingProvider: 'Probing…',
    addModel: 'Add model',
    editProvider: 'Edit',
    deleteProvider: 'Delete',
    expandModels: 'Expand models',
    collapseModels: 'Collapse models',
    providerDisabled: 'Disabled',
    providerDisabledHint: 'While a provider is disabled, none of its models are usable.',
    noModelsYet: 'No models yet',
    noModelsYetHint: 'Add models from the remote list, or type a model ID manually.',
    clearKey: 'Clear stored key',
    clearKeyHint: (masked) => ''.concat('Stored key: ', masked, ' (blank to keep)'),
    defaultTag: 'Default',
    defaultProviderTag: 'Default provider',
    disabledTag: 'Disabled',
    chatTag: 'Chat',
    embeddingTag: 'Embedding',
    modelSummaryContext: (ctx) => ''.concat(ctx, ' context'),
    modelSummaryOutput: (out) => ''.concat(out, ' output'),
    modelSummaryVision: 'vision',
    modelSummaryTools: 'tools',
    modelSummaryReasoning: (count) => ''.concat(String(count), ' levels'),
    modelNotTested: 'Not tested',
    modelTestOk: (latency) => ''.concat('OK ', String(latency), ' ms'),
    modelTestFail: 'Unavailable',
    testModel: 'Test',
    testingModel: 'Testing…',
    testModelTools: 'Test tools',
    testingModelTools: 'Testing…',
    openModel: 'Expand settings',
    closeModel: 'Collapse settings',
    name: 'Name',
    namePlaceholder: 'e.g. DeepSeek-V4',
    modelId: 'Model ID',
    modelIdPlaceholder: 'e.g. deepseek-chat',
    contextWindow: 'Context window',
    contextWindowPlaceholder: 'e.g. 128K / 1M',
    maxOutput: 'Max output tokens',
    maxOutputHint: (limit) => ''.concat('Max ', limit),
  maxOutputOverflow: (configured, recommended) =>
    ''.concat('Max output ', configured, ' exceeds the models.dev recommendation ', recommended, '. It is sent as configured; use "Apply recommended" below.'),
    supportsVision: 'Vision / multimodal',
    supportsTools: 'Tool calling',
    reasoningLevels: 'Reasoning levels',
    defaultLevel: 'Default level',
    defaultLevelAria: 'Default reasoning level',
    levelMapping: 'Level mapping',
    levelMappingHint: 'Leave blank to use the built-in mapping (platform level to upstream reasoning_effort).',
    levelMappingPlaceholder: 'same',
    levelMappingAria: (level) => ''.concat('Upstream value for the ', level, ' level'),
    samplingLegend: 'Sampling & output',
    temperature: 'Temperature',
    topP: 'Top-P',
    maxIters: 'Max steps per turn',
    maxItersPlaceholder: (def) => ''.concat('Default ', String(def)),
    timeout: 'Timeout (s)',
    concurrency: 'Concurrency limit',
    stream: 'Streaming output',
    fallbackLegend: 'Failover fallback',
    fallbackEnabled: 'Auto-fallback to backup model on error',
    fallbackModel: 'Fallback model',
    fallbackPlaceholder: 'Select backup model of same type…',
    fallbackEmpty: 'No other model of the same type available',
    runtimeLegend: 'Steps, timeout & concurrency',
  runtimeLegendEmbedding: 'Timeout & concurrency',
    systemPrompt: 'System prompt',
    systemPromptPlaceholder: 'Optional: override default system prompt',
    status: 'Status',
    enabled: 'Enabled',
    setDefault: 'Set as default',
    setDefaultBusy: 'Setting…',
    save: 'Save',
    saving: 'Saving…',
    cancel: 'Cancel',
    unsavedHint: 'Changes are saved only when you click Save.',
  readOnlyHint: 'Read-only: your account cannot edit models. Parameters are shown for reference only.',
  close: 'Collapse',
  catalogDefaultsHint: 'Defaults come from the models.dev catalog when available, otherwise from the provider preset.',
    deleteModel: 'Delete model',
    createProviderTitle: 'New provider',
    editProviderTitle: 'Edit provider',
    preset: 'Preset',
    providerName: 'Name',
    providerNamePlaceholder: 'e.g. OpenAI production',
    providerKey: 'Provider key',
    providerKeyHint: 'Used in model records and request logs (keep it in English); generated from the name by default, and editable.',
    protocol: 'Protocol',
    baseUrl: 'Base URL',
    apiKey: 'API Key',
    apiKeyPlaceholderNew: 'Optional for keyless endpoints',
    apiKeyPlaceholderEdit: 'Leave blank to keep stored key',
    apiKeyHintEdit: (masked) => ''.concat('Stored key: ', masked),
    showKey: 'Show key',
    hideKey: 'Hide key',
    customHeaders: 'Custom headers',
    addHeader: 'Add header',
    headerKeyPlaceholder: 'Header name, e.g. X-Org-Id',
    headerValuePlaceholder: 'Header value',
    headerValueSavedPlaceholder: (masked) => ''.concat('Stored: ', masked, ' (blank to keep)'),
    removeHeader: 'Remove header',
    fetchModels: 'Fetch models',
    fetchingModels: 'Fetching…',
    remoteLegend: 'Pick from the remote list',
    remoteHint: (count) => ''.concat('Found ', String(count), ' models; the checked ones are created with the provider.'),
    remoteEmpty: 'The upstream returned no models. Create the provider first, then add models manually.',
    selectAll: 'Select all',
    clearSelection: 'Clear',
    selectedCount: (count) => ''.concat(String(count), ' selected'),
    createNeedsModels: 'Fetch the model list and select at least one model before creating the provider',
    createProviderAction: 'Create provider',
    saveProviderAction: 'Save provider',
    errProviderName: 'Please enter a provider name.',
    errBaseUrl: 'Base URL must start with http:// or https://.',
    errHeaderKey: (key) => ''.concat('Invalid header name "', key, '". Use valid HTTP token characters.'),
    errHeaderDuplicate: (key) => ''.concat('Duplicate custom header "', key, '".'),
    errHeaderValue: (key) => ''.concat('Enter a value for header "', key, '".'),
    errName: 'Please enter a model name.',
    errModelId: 'Please enter the model ID.',
    errReasoningLevels: 'Select at least one reasoning level.',
    errTemperature: 'Temperature must be between 0 and 2.',
    errTopP: 'Top-P must be greater than 0 and at most 1.',
    errMaxOutput: 'Max output tokens must be an integer between 1 and 10,000,000 (supports K / M shorthand).',
    errMaxOutputExceedsContext: (ctx) => ''.concat('Max output tokens cannot exceed context window (', ctx, ').'),
    errMaxIters: 'Max steps per turn must be an integer between 1 and 100,000; leave blank for the default.',
    errTimeout: 'Timeout must be an integer between 5 and 3,600 seconds.',
    errConcurrency: 'Concurrency limit must be an integer between 1 and 1,024.',
    errFallbackModel: 'Select a fallback model when auto-fallback is enabled.',
    errSystemPromptLength: 'System prompt cannot exceed 100,000 characters.',
    addModelsTitle: (provider) => ''.concat('Add models to ', provider),
    addModelsHint: 'Check models from the remote list, or type a model ID and press Enter.',
    addModelsManual: 'Model ID',
    addModelsManualPlaceholder: 'e.g. gpt-5-mini',
    addModelsManualAdd: 'Add',
    addModelsAction: 'Add selected',
    addModelsEmpty: 'Nothing selected yet.',
    deleteProviderTitle: 'Delete provider',
    deleteProviderBody: (name, count) =>
      count > 0
        ? ''.concat(
            'Deleting provider "',
            name,
            '" also removes its ',
            String(count),
            ' models. This cannot be undone; its key and headers are removed.',
          )
        : ''.concat('Deleting provider "', name, '" cannot be undone; its key and headers are removed.'),
    deleteModelTitle: 'Delete model',
    deleteModelBody: (name) => ''.concat('This cannot be undone: model "', name, '" will be removed permanently.'),
    toggleProviderTitle: (enabled) => (enabled ? 'Enable provider' : 'Disable provider'),
    toggleProviderBody: (name, enabled) =>
      enabled
        ? ''.concat('Enable "', name, '"? Its models become available again.')
        : ''.concat('While "', name, '" is disabled, none of its models take part in chat or module routing.'),
    toggleModelTitle: (enabled) => (enabled ? 'Enable model' : 'Disable model'),
    toggleModelBody: (name, enabled) =>
      enabled
        ? ''.concat('Enable model "', name, '"?')
        : ''.concat('While "', name, '" is disabled it takes no part in chat or module routing.'),
    confirmDelete: 'Delete',
    confirmDisable: 'Disable',
    confirmEnable: 'Enable',
    toastProviderCreated: (name) => ''.concat('Created provider ', name),
    toastProviderUpdated: (name) => ''.concat('Saved provider ', name),
    toastProviderDeleted: (name) => ''.concat('Deleted provider ', name),
    toastProviderToggled: (name, enabled) => ''.concat(enabled ? 'Enabled ' : 'Disabled ', name),
    toastProbe: (message) => message,
    toastModelSaved: (name) => ''.concat('Saved model ', name),
    toastModelToggled: (name, enabled) => ''.concat(enabled ? 'Enabled ' : 'Disabled ', name),
    toastModelSetDefault: (name) => ''.concat('Set ', name, ' as the default model'),
    toastModelSetDefaultFailed:
      'Setting the default did not take effect: make sure the model and its provider are enabled',
    toastModelDeleted: (name) => ''.concat('Deleted model ', name),
    batchDeleteBtn: 'Delete Models',
    batchDeleteAria: (provider) => ''.concat('Batch delete models under ', provider),
    toastModelsDeleted: (count) => ''.concat('Deleted ', String(count), ' model(s)'),
    batchDeletePartial: (deleted, notes) =>
      ''.concat('Deleted ', String(deleted), ' model(s); failed: ', notes),
    toastFirstModelDefaulted: (name) => ''.concat('First model set as default automatically: ', name),
    toastModelsAdded: (created) => ''.concat('Added ', String(created), created === 1 ? ' model' : ' models'),
    toastModelsSkipped: (created, notes) =>
      ''.concat('Added ', String(created), created === 1 ? ' model' : ' models', '; not added: ', notes),
    skipNotes: (groups) =>
      groups.map((group) => ''.concat(group.ids.join(', '), ' (', group.reason, ')')).join('; '),
    skipReasonUpstream: 'already exists under this provider',
    skipReasonName: 'name already used by another model',
    skipReasonOther: (code) => ''.concat('not added (', code, ')'),
    toastBatchTests: (passed, failed) =>
      failed
        ? ''.concat('Batch test finished: ', String(passed), ' passed, ', String(failed), ' unavailable')
        : ''.concat('Batch test finished: all ', String(passed), ' models reachable'),
    toastNoEnabledModels: 'No enabled model to test. Enable a model first.',
    routingTitle: 'Model per module',
    routingCount: (count) => ''.concat(String(count), count === 1 ? ' module' : ' modules'),
    routingFollowAll: 'Follow default everywhere',
    routingSaving: 'Saving…',
    routingSave: (count) => ''.concat('Save routing (', String(count), ')'),
    routingSaveIdle: 'Save routing',
    routingColModule: 'Module',
    routingColPurpose: 'Purpose',
    routingColModel: 'Model',
    routingColSource: 'Source',
    routingColLast: 'Last called',
    routingFollowChat: 'Follow default model',
    routingFollowEmbedding: 'Follow default embedding model',
    routingDisabledSuffix: ' (disabled)',
    routingModelAria: (name) => ''.concat(name, ' model'),
    routingAmbiguousHint:
      'Another model shares this name; the binding is pinned to the currently resolved record. Re-select to confirm',
    routingSaveTitle: 'Save module routing',
    routingSaveBody: 'Write the model choices below back to the server?',
    routingResetTitle: 'Follow default everywhere',
    routingResetBody: 'Clears every module override so all modules inherit the default model again.',
    migrationTitle: (providers, models) =>
      ''.concat('Migrated ', String(providers), ' providers / ', String(models), ' models'),
    migrationWarnings: (warnings) =>
      warnings
        .map((item) => {
          const reason = migrationReasonText(item.reason, 'en');
          const modelId = item.modelId ? item.modelId : '';
          return modelId ? ''.concat(modelId, ': ', reason) : reason;
        })
        .join('; '),
    migrationDetail: 'View details',
    dismiss: 'Dismiss',
    errProviderNotFound: 'Provider not found. Refresh and try again.',
    errProviderAmbiguous: 'More than one provider matches this endpoint. Pick a provider and retry.',
    errProviderNameConflict: 'A provider with this name already exists',
    errModelNameConflict: 'A model with this name already exists',
    errModelUpstreamConflict:
      'This provider already has a model with this ID. Edit the existing model or use another ID.',
    errInvalidBaseUrl: 'Invalid Base URL; it must start with http:// or https://',
    errInvalidModelParam: 'Invalid model parameters',
    errModelNotFound: 'Model not found. Refresh and try again.',
    errSecretKeyUnavailable: 'The master key is unavailable; contact your administrator',
    errPermissionDenied: 'You do not have permission for this action',
    errFallback: 'Action failed. Please try again later.',
  },
};

const PROVIDER_ERROR_CODE_KEYS: Record<string, keyof ProviderCopy> = {
  provider_not_found: 'errProviderNotFound',
  provider_ambiguous: 'errProviderAmbiguous',
  provider_name_conflict: 'errProviderNameConflict',
  model_name_conflict: 'errModelNameConflict',
  model_upstream_conflict: 'errModelUpstreamConflict',
  invalid_base_url: 'errInvalidBaseUrl',
  invalid_model_param: 'errInvalidModelParam',
  model_not_found: 'errModelNotFound',
  secret_key_unavailable: 'errSecretKeyUnavailable',
  permission_denied: 'errPermissionDenied',
};

/**
 * 服务商 / 模型池的错误文案：已知码用本地双语，未知码回退服务端 message，再回退通用兜底（AGENTS.md §5）。
 * 码来自服务端响应，用表内自有键查询，避免原型成员被当成文案渲染。
 */
export function providerErrorText(code: string | undefined, fallback: string, language: Language): string {
  const copy = PROVIDER_COPY[language] ?? PROVIDER_COPY.zh;
  if (code && Object.prototype.hasOwnProperty.call(PROVIDER_ERROR_CODE_KEYS, code)) {
    const key = PROVIDER_ERROR_CODE_KEYS[code];
    const text = copy[key];
    if (typeof text === 'string') return text;
  }
  return fallback || copy.errFallback;
}

/**
 * 模块路由表的服务端中文展示值按语言映射（WHTEST-2580，口径同 QuickChat 的内置值映射）：
 * 模块名 / 用途按稳定的 module key 取双语；来源（「继承默认」「独立配置」）与最近调用
 * （「暂无调用」「今天 HH:MM」）按服务端固定格式改写；认不出的值原样返回（用户数据不误伤）。
 */
const MODULE_ROUTING_META: Record<Language, Record<string, { name: string; description: string }>> = {
  zh: {
    llm_chat: { name: 'LLM 对话', description: '多轮对话、工具调用与快捷问答' },
    chat_title_summary: { name: '对话标题总结', description: '会话标题、摘要与关键词提炼' },
  },
  en: {
    llm_chat: { name: 'LLM Chat', description: 'Multi-turn chat, tool calls, and quick Q&A' },
    chat_title_summary: { name: 'Chat title & summary', description: 'Session titles, summaries, and keyword extraction' },
  },
};

const MODULE_ROUTING_SOURCE_LABELS: Record<Language, Record<string, string>> = {
  zh: { 继承默认: '继承默认', 独立配置: '独立配置' },
  en: { 继承默认: 'Inherited', 独立配置: 'Custom' },
};

export function localizedModuleRoutingName(moduleKey: string, serverName: string, language: Language): string {
  return MODULE_ROUTING_META[language]?.[moduleKey]?.name ?? serverName;
}

export function localizedModuleRoutingDescription(
  moduleKey: string,
  serverDescription: string,
  language: Language,
): string {
  return MODULE_ROUTING_META[language]?.[moduleKey]?.description ?? serverDescription;
}

export function localizedModuleRoutingSource(serverSource: string, language: Language): string {
  const known = MODULE_ROUTING_SOURCE_LABELS[language][serverSource];
  return known ?? serverSource;
}

/** 最近调用：服务端固定写「今天 HH:MM」或「暂无调用」；其余格式（历史值）原样返回。 */
export function localizedModuleRoutingLastCalled(serverValue: string, language: Language): string {
  if (language !== 'en') return serverValue;
  if (serverValue === '暂无调用') return 'Never called';
  if (serverValue.startsWith('今天 ')) return `Today ${serverValue.slice('今天 '.length)}`;
  return serverValue;
}

/** 保存路由后的汇总提示：按计数本地重建，不再读服务端拼好的中文串。 */
export function localizedModuleRoutingSummary(
  independentCount: number,
  inheritedCount: number,
  language: Language,
): string {
  return language === 'en'
    ? `${independentCount} custom · ${inheritedCount} inherited`
    : `${independentCount} 个独立配置 · ${inheritedCount} 个继承默认`;
}
