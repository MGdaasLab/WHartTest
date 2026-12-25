import type { Language } from '../../../../host';

export interface ModelEditorCopy {
  createTitle: string;
  editTitle: string;
  protocol: string;
  provider: string;
  customProviderOption: string;
  customProviderAria: string;
  customProviderPlaceholder: string;
  providerHintBusy: string;
  providerHintFailed: string;
  name: string;
  namePlaceholder: string;
  defaultModelNameFallback: string;
  modelId: string;
  modelIdPlaceholder: string;
  fetchModels: string;
  fetchingModels: string;
  remoteSelectAria: string;
  remoteSelectPlaceholder: string;
  catalogAutoFilled: (summary: string) => string;
  catalogRecommended: (summary: string) => string;
  catalogApplyAction: string;
  catalogApplied: string;
  catalogContextSuffix: string;
  catalogOutputSuffix: string;
  catalogVisionTag: string;
  catalogToolsTag: string;
  catalogReasoningTag: string;
  catalogEmbeddingTag: string;
  baseUrl: string;
  apiKey: string;
  apiKeyPlaceholderEdit: string;
  apiKeyPlaceholderNew: string;
  apiKeyHintEdit: (masked: string) => string;
  showKey: string;
  hideKey: string;
  contextWindow: string;
  contextWindowPlaceholder: string;
  reasoningLevels: string;
  defaultLevel: string;
  defaultLevelAria: string;
  modelType: string;
  chatModel: string;
  embeddingModel: string;
  status: string;
  enabled: string;
  setDefault: string;
  advancedTitle: string;
  advancedCustomized: (count: number) => string;
  samplingLegend: string;
  temperature: string;
  topP: string;
  maxOutput: string;
  maxOutputHint: (limit: string) => string;
  maxIters: string;
  maxItersPlaceholder: (def: number) => string;
  timeout: string;
  runtimeLegend: string;
  /** 向量模型没有「每轮最大步数」字段，运行时分组标题不得含「步数」（WHTEST-1051）。 */
  runtimeLegendEmbedding: string;
  concurrency: string;
  capabilities: string;
  stream: string;
  supportsTools: string;
  supportsVision: string;
  fallbackLegend: string;
  fallbackEnabled: string;
  fallbackModel: string;
  fallbackPlaceholder: string;
  fallbackEmpty: string;
  disabledTag: string;
  systemPrompt: string;
  systemPromptPlaceholder: string;
  customHeaders: string;
  addHeader: string;
  headerKeyPlaceholder: string;
  headerValuePlaceholder: string;
  headerValueSavedPlaceholder: (masked: string) => string;
  removeHeader: string;
  testConnection: string;
  testingConnection: string;
  cancel: string;
  saving: string;
  createAction: string;
  saveAction: string;
  errCustomProvider: string;
  errName: string;
  errModelId: string;
  errBaseUrl: string;
  errReasoningLevels: string;
  errTemperature: string;
  errTopP: string;
  errMaxOutput: string;
  errMaxOutputExceedsContext: (ctx: string) => string;
  errMaxIters: string;
  errTimeout: string;
  errConcurrency: string;
  errFallbackModel: string;
  errHeaderKey: (key: string) => string;
  errHeaderDuplicate: (key: string) => string;
  errHeaderValue: (key: string) => string;
  errSystemPromptLength: string;
}

export const MODEL_EDITOR_COPY: Record<Language, ModelEditorCopy> = {
  zh: {
    createTitle: '新建模型',
    editTitle: '编辑模型',
    protocol: '协议',
    provider: '服务商',
    customProviderOption: '自定义…',
    customProviderAria: '自定义服务商名称',
    customProviderPlaceholder: '输入自定义服务商名称，如 LiteLLM / OneAPI',
    providerHintBusy: '正在拉取预设…',
    providerHintFailed: '服务商预设拉取失败',
    name: '名称',
    namePlaceholder: '如 DeepSeek-V4',
    defaultModelNameFallback: '新模型',
    modelId: '模型 ID',
    modelIdPlaceholder: '如 deepseek-chat',
    fetchModels: '拉取列表',
    fetchingModels: '拉取中…',
    remoteSelectAria: '从远端模型列表选择',
    remoteSelectPlaceholder: '选择远端模型…',
    catalogAutoFilled: (summary) => `已按 models.dev 自动填充：${summary}`,
    catalogRecommended: (summary) => `models.dev 推荐：${summary}`,
    catalogApplyAction: '应用推荐值',
    catalogApplied: '已应用 models.dev 推荐参数',
    catalogContextSuffix: '上下文',
    catalogOutputSuffix: '输出',
    catalogVisionTag: '视觉',
    catalogToolsTag: '工具',
    catalogReasoningTag: '推理',
    catalogEmbeddingTag: '向量',
    baseUrl: 'Base URL',
    apiKey: 'API Key',
    apiKeyPlaceholderEdit: '留空沿用已存密钥',
    apiKeyPlaceholderNew: '未配置可留空',
    apiKeyHintEdit: (masked) => `当前密钥：${masked}`,
    showKey: '显示密钥',
    hideKey: '隐藏密钥',
    contextWindow: '上下文窗口',
    contextWindowPlaceholder: '如 128K / 1M',
    reasoningLevels: '推理档位',
    defaultLevel: '默认档位',
    defaultLevelAria: '默认推理档位',
    modelType: '模型类型',
    chatModel: '对话模型',
    embeddingModel: '向量模型',
    status: '状态',
    enabled: '启用',
    setDefault: '设为默认',
    advancedTitle: '高级参数',
    advancedCustomized: (count) => `已自定义 ${count} 项`,
    samplingLegend: '采样与输出',
    temperature: '温度 (Temperature)',
    topP: 'Top-P',
    maxOutput: '最大输出 Token',
    maxOutputHint: (limit) => `上限 ${limit}`,
    maxIters: '每轮最大步数',
    maxItersPlaceholder: (def) => `默认 ${def}`,
    timeout: '超时时间（秒）',
    runtimeLegend: '步数、超时与并发',
    runtimeLegendEmbedding: '超时与并发',
    concurrency: '并发上限',
    capabilities: '模型能力',
    stream: '流式输出',
    supportsTools: '支持工具调用',
    supportsVision: '支持视觉 / 多模态',
    fallbackLegend: '失败降级',
    fallbackEnabled: '调用失败时自动降级到备用模型',
    fallbackModel: '备用模型',
    fallbackPlaceholder: '选择同类型备用模型…',
    fallbackEmpty: '模型池中暂无其他同类型模型可选',
    disabledTag: '已停用',
    systemPrompt: '系统提示词',
    systemPromptPlaceholder: '可选：覆盖默认系统提示词',
    customHeaders: '自定义请求头',
    addHeader: '添加请求头',
    headerKeyPlaceholder: 'Header 名称，如 X-Org-Id',
    headerValuePlaceholder: 'Header 值',
    headerValueSavedPlaceholder: (masked) => `已存：${masked}（留空沿用）`,
    removeHeader: '移除请求头',
    testConnection: '测试连接',
    testingConnection: '测试中…',
    cancel: '取消',
    saving: '保存中…',
    createAction: '创建模型',
    saveAction: '保存修改',
    errCustomProvider: '请输入自定义服务商名称。',
    errName: '请填写模型名称。',
    errModelId: '请填写模型 ID（服务商侧的 model 名称）。',
    errBaseUrl: 'Base URL 必须以 http:// 或 https:// 开头。',
    errReasoningLevels: '请至少勾选一个推理档位。',
    errTemperature: '温度（Temperature）须在 0 到 2 之间。',
    errTopP: 'Top-P 须大于 0 且不超过 1。',
    errMaxOutput: '最大输出 Token 须为 1 – 10,000,000 的整数（支持 K / M 简写）。',
    errMaxOutputExceedsContext: (ctx) => `最大输出 Token 不能超过上下文窗口（${ctx}）。`,
    errMaxIters: '每轮最大步数须为 1 – 100,000 的整数，留空则用默认值。',
    errTimeout: '超时时间须为 5 – 3,600 秒的整数。',
    errConcurrency: '并发上限须为 1 – 1,024 的整数。',
    errFallbackModel: '启用失败降级时请选择备用模型。',
    errHeaderKey: (key) => `请求头名称「${key}」格式无效，仅允许 HTTP Token 字符。`,
    errHeaderDuplicate: (key) => `自定义请求头「${key}」重复。`,
    errHeaderValue: (key) => `请填写请求头「${key}」的值。`,
    errSystemPromptLength: '系统提示词不能超过 100,000 字符。',
  },
  en: {
    createTitle: 'New model',
    editTitle: 'Edit model',
    protocol: 'Protocol',
    provider: 'Provider',
    customProviderOption: 'Custom…',
    customProviderAria: 'Custom provider name',
    customProviderPlaceholder: 'Enter custom provider, e.g. LiteLLM / OneAPI',
    providerHintBusy: 'Loading preset…',
    providerHintFailed: 'Failed to load provider preset',
    name: 'Name',
    namePlaceholder: 'e.g. DeepSeek-V4',
    defaultModelNameFallback: 'New Model',
    modelId: 'Model ID',
    modelIdPlaceholder: 'e.g. deepseek-chat',
    fetchModels: 'Fetch list',
    fetchingModels: 'Fetching…',
    remoteSelectAria: 'Choose from remote models',
    remoteSelectPlaceholder: 'Pick a remote model…',
    catalogAutoFilled: (summary) => `Auto-filled from models.dev: ${summary}`,
    catalogRecommended: (summary) => `models.dev spec: ${summary}`,
    catalogApplyAction: 'Apply recommended',
    catalogApplied: 'Applied recommended values from models.dev',
    catalogContextSuffix: 'context',
    catalogOutputSuffix: 'output',
    catalogVisionTag: 'vision',
    catalogToolsTag: 'tools',
    catalogReasoningTag: 'reasoning',
    catalogEmbeddingTag: 'embedding',
    baseUrl: 'Base URL',
    apiKey: 'API Key',
    apiKeyPlaceholderEdit: 'Leave blank to keep stored key',
    apiKeyPlaceholderNew: 'Optional if keyless endpoint',
    apiKeyHintEdit: (masked) => `Stored key: ${masked}`,
    showKey: 'Show key',
    hideKey: 'Hide key',
    contextWindow: 'Context window',
    contextWindowPlaceholder: 'e.g. 128K / 1M',
    reasoningLevels: 'Reasoning levels',
    defaultLevel: 'Default level',
    defaultLevelAria: 'Default reasoning level',
    modelType: 'Model type',
    chatModel: 'Chat model',
    embeddingModel: 'Embedding model',
    status: 'Status',
    enabled: 'Enabled',
    setDefault: 'Set as default',
    advancedTitle: 'Advanced settings',
    advancedCustomized: (count) => `${count} customized`,
    samplingLegend: 'Sampling & output',
    temperature: 'Temperature',
    topP: 'Top-P',
    maxOutput: 'Max output tokens',
    maxOutputHint: (limit) => `Max ${limit}`,
    maxIters: 'Max steps per turn',
    maxItersPlaceholder: (def) => `Default ${def}`,
    timeout: 'Timeout (s)',
    runtimeLegend: 'Steps, timeout & concurrency',
    runtimeLegendEmbedding: 'Timeout & concurrency',
    concurrency: 'Concurrency limit',
    capabilities: 'Capabilities',
    stream: 'Streaming output',
    supportsTools: 'Tool calling',
    supportsVision: 'Vision / multimodal',
    fallbackLegend: 'Failover fallback',
    fallbackEnabled: 'Auto-fallback to backup model on error',
    fallbackModel: 'Fallback model',
    fallbackPlaceholder: 'Select backup model of same type…',
    fallbackEmpty: 'No other model of the same type available',
    disabledTag: 'Disabled',
    systemPrompt: 'System prompt',
    systemPromptPlaceholder: 'Optional: override default system prompt',
    customHeaders: 'Custom headers',
    addHeader: 'Add header',
    headerKeyPlaceholder: 'Header name, e.g. X-Org-Id',
    headerValuePlaceholder: 'Header value',
    headerValueSavedPlaceholder: (masked) => `Stored: ${masked} (blank to keep)`,
    removeHeader: 'Remove header',
    testConnection: 'Test connection',
    testingConnection: 'Testing…',
    cancel: 'Cancel',
    saving: 'Saving…',
    createAction: 'Create model',
    saveAction: 'Save changes',
    errCustomProvider: 'Please enter a custom provider name.',
    errName: 'Please enter a model name.',
    errModelId: 'Please enter the model ID.',
    errBaseUrl: 'Base URL must start with http:// or https://.',
    errReasoningLevels: 'Select at least one reasoning level.',
    errTemperature: 'Temperature must be between 0 and 2.',
    errTopP: 'Top-P must be greater than 0 and at most 1.',
    errMaxOutput: 'Max output tokens must be an integer between 1 and 10,000,000 (supports K / M shorthand).',
    errMaxOutputExceedsContext: (ctx) => `Max output tokens cannot exceed context window (${ctx}).`,
    errMaxIters: 'Max steps per turn must be an integer between 1 and 100,000; leave blank for the default.',
    errTimeout: 'Timeout must be an integer between 5 and 3,600 seconds.',
    errConcurrency: 'Concurrency limit must be an integer between 1 and 1,024.',
    errFallbackModel: 'Select a fallback model when auto-fallback is enabled.',
    errHeaderKey: (key) => `Invalid header name "${key}". Use valid HTTP token characters.`,
    errHeaderDuplicate: (key) => `Duplicate custom header "${key}".`,
    errHeaderValue: (key) => `Enter a value for header "${key}".`,
    errSystemPromptLength: 'System prompt cannot exceed 100,000 characters.',
  },
};
