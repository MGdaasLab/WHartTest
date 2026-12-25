/**
 * LLM 对话页（/app/chat，route id: langgraph-chat）的数据结构。
 * 字段全部来自 curl 实测的 /api/v1/chat/* 响应，不做任何猜测性扩展。
 */

export type ChatRole = 'user' | 'assistant';
export type ChatLayer = 'platform' | 'project';
/** main = 每用户唯一常驻主会话；system = 主动唤醒多次运行归并成的系统执行会话；topic / 缺省 = 普通专题会话。 */
export type ChatSessionKind = 'main' | 'topic' | 'system';
/** 会话来源：system = 系统执行（主动唤醒、插件 AI 调用等非用户主动新建会话）；user / 缺省 = 用户对话。 */
export type ChatSessionOrigin = 'user' | 'system';

export interface ChatToolCall {
  name: string;
  badge?: string;
  status?: string;
  output?: string;
  /** 工具执行期最新一条进度文本（tool_progress 事件挂到运行中的工具卡上，完成后被结果替代）。 */
  progressText?: string;
  approvalId?: string;
  toolCallId?: string;
  agent?: string;
  kind?: string;
  tool?: string;
  arguments?: Record<string, unknown>;
  /** 工具卡携带的截图（服务端执行类工具下发，如测试用例智能体执行的逐步截图）。 */
  images?: ChatImageAttachment[];
  /** Server-side ISO-8601 UTC timestamp when the card/session snapshot was produced. */
  serverNow?: string;
  /** ISO-8601 UTC expiration timestamp for pending tool approval. */
  expiresAt?: string;
  /** Approval validity duration in seconds when requested. */
  ttlSeconds?: number;
  /** Server-calculated remaining validity duration in seconds at snapshot time. */
  remainingSeconds?: number;
  /** Approval decision source: "ai" when decided by the AI auto-approval judge. */
  approvalSource?: string;
  approvalDecision?: string;
  approvalReason?: string;
  approvalRisk?: string;
  approvalModel?: string;
}

export interface ChatActivityThinkingStep {
  kind: 'thinking';
  text: string;
}

export interface ChatActivityToolStep {
  kind: 'tool';
  toolCallId?: string;
  approvalId?: string;
}

/** 工具调用前的一段中间正文输出（不是最终回答；最终回答只放 message.content）。 */
export interface ChatActivityTextStep {
  kind: 'text';
  text: string;
}

/** 本轮执行过程的有序步骤（思考片段、工具调用与中间输出按真实发生顺序交错；工具卡本体仍在 toolCalls）。 */
export type ChatActivityStep = ChatActivityThinkingStep | ChatActivityToolStep | ChatActivityTextStep;

export interface ChatGeneratedCase {
  title: string;
  scenario?: string;
  priority?: string;
}

export interface ChatImageAttachment {
  id: string;
  name?: string;
  mediaType: string;
  bytes?: number;
  url?: string;
  dataUrl?: string;
}

/** 对话文档附件（Word `.docx` / Markdown；文件本体由基座文件服务持久化，消息只存轻量元数据）。 */
export interface ChatDocumentAttachment {
  id: string;
  fileId: string;
  name: string;
  kind: 'docx' | 'markdown' | string;
  mediaType?: string;
  bytes?: number;
  chars?: number;
  truncated?: boolean;
}

export interface ChatMessage {
  id: string;
  role: ChatRole;
  sender?: string;
  time?: string;
  /** 服务端创建 / 落盘时间（ISO-8601，用于计算本轮耗时；旧消息可能缺省）。 */
  timestamp?: string;
  content: string;
  images?: ChatImageAttachment[];
  documents?: ChatDocumentAttachment[];
  /** assistant 消息本次调用的 token 用量（数值；0 / 缺省表示不可用）。 */
  tokens?: number;
  /** 语义状态标签（如「未配置 API Key」「调用异常」「已停止」），不再承载模型名与 token 文案。 */
  tag?: string;
  /**
   * 生成状态：stopped 表示这一轮没有完整结束、保留 partial 内容——用户点了「停止」，
   * 或者被自动停止（步数到顶 / 模型中途出错 / 超时，此时带 stopReason）。
   */
  status?: string;
  /** 自动停止的原因（服务端下发）：max_iters 步数到顶 / error 模型中途出错 / timeout 超过回合时限；用户停止与网络断流不带。 */
  stopReason?: string;
  /** 给界面用的短数据（服务端下发）：max_iters 为步数上限、timeout 为预算秒数、error 为错误摘要。 */
  stopDetail?: string;
  /** 流程参考开关：SOP 只作指导（地图），AI 有匹配指导就参考、没有就自由发挥。 */
  sopMode?: boolean;
  /** 用户指定的流程；为空表示自动匹配。 */
  sopId?: string;
  /** 指定流程的名称快照（服务端下发）。 */
  sopName?: string;
  /** 自动匹配命中的流程 id（服务端在 sopId 为空且命中时下发；名称由前端按 SOP 列表解析）。 */
  usedSopId?: string;
  thinking?: string | null;
  toolCalls?: ChatToolCall[];
  /** 有序执行步骤（思考片段与工具调用按实际顺序交错）；旧消息缺省时按 thinking + toolCalls 回退展示。 */
  activitySteps?: ChatActivityStep[];
  /**
   * 纯前端瞬态字段：回合在模型并发闸门外排队时前面还有几个回合（queued 流事件写入，首个输出到达即清除）。
   * 只活在流式消息上，不发给服务端、不落库。
   */
  queueAhead?: number;
  generatedCases?: ChatGeneratedCase[];
  citations?: string[];
  riskCallout?: string;
  realLlm?: boolean;
  /** 主动唤醒（系统执行会话）消息的标记与元信息。 */
  proactive?: boolean;
  wakeupId?: string;
  wakeupName?: string;
  triggerType?: WakeupTriggerType | string;
  triggerSummary?: string;
}

export interface ChatSessionStats {
  tokens?: string;
  tokenTotal?: number;
  toolCalls?: number;
  generatedCases?: number;
  pendingReview?: number;
}

export interface ChatExecutionTarget {
  mode: 'node';
  nodeId: string;
}

/**
 * 会话所属项目的当前状态（WHTEST-1250，服务端随会话详情 / 流式收尾 / 上下文接口下发；旧服务端缺省）。
 * 会话以自己保存的项目为准：项目已删除 → 不再绑定项目、按平台层续跑；已无权 → 续聊与审批被拒。
 */
export type ChatProjectContextState = 'active' | 'archived' | 'deleted' | 'revoked';

export interface ChatProjectContext {
  state: ChatProjectContextState;
  /** 仅在项目仍有效时下发；已删除 / 已无权时不再下发失效的项目 id。 */
  projectId?: string;
}

export interface ChatSessionSummary {
  /** 所属项目的当前状态（WHTEST-1250；缺省 = 旧服务端，按原行为处理）。 */
  projectContext?: ChatProjectContext;
  id: string;
  title: string;
  /** 会话类型：main 为每用户唯一不可删除的常驻主会话；system 为主动唤醒运行归并的系统执行会话；topic / 缺省为普通专题会话。 */
  kind?: ChatSessionKind;
  /** 会话来源（缺省 user）：决定「按触发方式」分组与「用户对话 / 系统执行」筛选（含主动唤醒与插件 AI 调用）。 */
  origin?: ChatSessionOrigin;
  /** 来源插件 ID（由插件 AI 桥接创建的会话携带）。 */
  sourcePlugin?: string;
  /** 会话主人（服务端按主人隔离可见；WHTEST-1270 对话内审批按它判断查看者是否可裁决）。 */
  ownerUserId?: string | null;
  /** 服务端声明是否允许删除（主会话恒为 false）。 */
  deletable?: boolean;
  /** 后台消息未读计数（系统执行会话每次运行落消息后递增）。 */
  unreadCount?: number;
  group?: string;
  updatedAt?: string;
  /** 创建时间（ISO-8601 或 epoch 毫秒）；旧会话可能缺省，排序时回落 updatedAt。 */
  createdAt?: string | number;
  messageCount?: number;
  status?: string;
  /** 服务端出站标记：这一会话此刻有回合在后台生成（WHTEST-994）；不落库，刷新后的页面据此续订阅。 */
  turnInProgress?: boolean;
  requirement?: string;
  referencedFilesCount?: number;
  autoTitle?: boolean;
  /** 最近一轮对话或主动唤醒的清洗标题摘要，用于主会话卡片自动随对话内容更新。 */
  latestTurnTitle?: string;
  /** 会话持久化的选中模型 id（WHTEST-707 方案A，发送时服务端写入）；旧会话缺省。 */
  model?: string;
  /**
   * 会话自己记住的专题提示词 id（WHTEST-1241）：切换只影响当前会话，刷新后仍是该会话所选。
   * 主会话与系统执行会话不带（沿用主会话提示词 / 全局缺省）；旧会话首次读到时由服务端补上当时的缺省。
   */
  promptId?: string;
  sopMode?: boolean;
  sopId?: string;
  usedSopId?: string;
  pluginBuilderMode?: boolean;
  layer?: ChatLayer;
  projectId?: string;
  /** 会话归属项目的名称快照（服务端下发；无项目为 null，缺 projectName 时回落 projectId）。 */
  projectName?: string | null;
  /** 系统执行会话的唤醒来源（同一唤醒的多次运行归并成一个会话）。 */
  wakeupId?: string;
  wakeupName?: string;
  triggerType?: WakeupTriggerType | string;
  executionTarget?: ChatExecutionTarget | null;
  /** 会话级覆盖的工具审批策略（为空表示跟随全局默认）。 */
  approvalPolicy?: string;
  /** 服务端出站附带的全局默认审批策略（审批偏好是个人配置，出站不查任何权限点）。 */
  defaultApprovalPolicy?: string;
  /** 当前会话实际生效的审批策略（approvalPolicy || defaultApprovalPolicy）。 */
  effectiveApprovalPolicy?: string;
  stats?: ChatSessionStats;
  serverNow?: string;
}

export type ChatTurnKind = 'turn' | 'proactive';

export interface ChatTurnIndexItem {
  /** 锚点消息 id（普通轮次为用户提问 id，主动唤醒为主动推送消息 id）。 */
  id: string;
  /** 配对的 AI 回复消息 id（尚未回复时为 null）。 */
  replyId?: string | null;
  /** 1-based 全量会话轮次序号。 */
  index: number;
  kind: ChatTurnKind;
  /** 用户提问摘要或主动唤醒名称。 */
  title: string;
  /** AI 回复正文摘要。 */
  preview: string;
  /** 时间展示标签（如 01:31）。 */
  time?: string;
  /** 用户消息附带图片数量（仅大于 0 时存在）。 */
  imageCount?: number;
}

export interface ChatSessionDetail extends ChatSessionSummary {
  messages: ChatMessage[];
  /** 是否还有更早的历史消息未加载（游标分页返回）。 */
  hasMore?: boolean;
  /** 当前已返回片段中最早一条消息的 id，用于作为下一次向上翻页的 before_id 游标。 */
  oldestMessageId?: string | null;
  /** 该会话在服务端保存的历史消息总数。 */
  totalMessages?: number;
  /** 全量对话轮次轻索引（按历史顺序，供左侧轮次导轨直接渲染与跨页跳转）。 */
  turnIndex?: ChatTurnIndexItem[];
  /** 该会话全量轮次总数。 */
  totalTurns?: number;
}

export interface ChatSessionsResponse {
  items: ChatSessionDetail[];
  total: number;
  serverNow?: string;
}

export interface SendMessageResponse {
  userMessage: ChatMessage;
  assistantMessage: ChatMessage;
  session: ChatSessionDetail;
  needsTitleSummary?: boolean;
  autoCompacted?: boolean;
}

export interface ContextFragment {
  id: string;
  name: string;
  desc?: string;
  tokens?: number;
  locked?: boolean;
  enabled?: boolean;
  icon?: string;
}

export interface ContextGroup {
  id: string;
  label: string;
  color?: string;
  icon?: string;
  action?: string;
  compress?: boolean;
  groupTokensK?: number;
  items: ContextFragment[];
}

export interface ChatContextTelemetryCall {
  ts?: string;
  modelName?: string;
  status?: 'ok' | 'error' | string;
  inputTokens: number;
  uncachedInputTokens: number;
  outputTokens: number;
  cacheReadTokens: number;
  cacheWriteTokens: number;
  totalTokens: number;
  cacheHitRate: number;
  ttftMs: number | null;
  durationMs: number;
  outputTps: number | null;
}

export interface ChatContextTelemetry {
  requests: number;
  okRequests: number;
  errorRequests: number;
  inputTokens: number;
  uncachedInputTokens: number;
  outputTokens: number;
  cacheReadTokens: number;
  cacheWriteTokens: number;
  totalTokens: number;
  cacheHitRate: number;
  avgDurationMs: number | null;
  avgTtftMs: number | null;
  avgOutputTps: number | null;
  lastCall: ChatContextTelemetryCall | null;
  toolCalls?: number;
}

export interface ChatContextWindow {
  capacityK: number;
  capacityLabel?: string;
  usedTokensK: number;
  percent: number;
  enabledCount: number;
  totalCount: number;
  historyCompressed: boolean;
  compressedMessages?: number;
  activeMessages?: number;
  autoCompactThresholdPercent?: number;
  autoTrim: boolean;
  groups: ContextGroup[];
  releasedTokensK?: number;
  telemetry?: ChatContextTelemetry | null;
  /** 所属项目的当前状态（WHTEST-1250；缺省 = 旧服务端）。 */
  projectContext?: ChatProjectContext;
}

/** SSE 流式单步 `usage` 事件负载：主会话调用附带实时上下文窗口占用，子智能体仅计入 token 累计。 */
export interface ChatStreamUsageEvent {
  source?: 'main' | 'subagent' | string;
  inputTokens: number;
  outputTokens: number;
  cacheReadTokens?: number;
  cacheWriteTokens?: number;
  totalTokens?: number;
  contextUsedTokens?: number;
  contextUsedTokensK?: number;
  contextCapacityK?: number;
  contextCapacityLabel?: string;
  contextPercent?: number;
}

/** 回合运行期间的实时 token 与主会话上下文占用聚合状态。 */
export interface ChatLiveUsage {
  requests: number;
  inputTokens: number;
  outputTokens: number;
  cacheReadTokens: number;
  cacheWriteTokens: number;
  totalTokens: number;
  contextUsedTokensK?: number;
  contextCapacityK?: number;
  contextCapacityLabel?: string;
  contextPercent?: number;
}

export type CanonicalMemoryType = 'user' | 'feedback' | 'project' | 'reference';
export type MemoryType = CanonicalMemoryType | 'fact' | 'pref';

/** 长期记忆严格按用户隔离：只属于当前登录用户，不存在跨用户共享的范围。 */
export interface ChatMemory {
  id: string;
  type: MemoryType;
  memType?: CanonicalMemoryType;
  filename?: string;
  title?: string;
  description?: string;
  content?: string;
  text: string;
  source?: string;
  time?: string;
  updatedAt?: string;
  createdAt?: string;
  expiresAt?: string;
  recalls?: number;
  score?: number;
  pinned?: boolean;
  isNew?: boolean;
}

export interface MemoryDraft {
  title: string;
  content: string;
  description?: string;
  memType: CanonicalMemoryType;
  filename?: string;
  pinned?: boolean;
}

export interface MemoryMarkdownResponse {
  markdown: string;
  total: number;
}

export interface MemoriesResponse {
  items: ChatMemory[];
  total: number;
  allTotal: number;
  autoMemory: boolean;
  stats?: { sessionRelated?: number; monthlyRecalls?: number; hitRate?: string };
}

export interface ExtractMemoryResponse {
  extracted: ChatMemory;
  extractedItems?: ChatMemory[];
  total: number;
}

export type PromptType = 'case' | 'review' | 'defect' | 'security' | 'general';

export interface ChatPrompt {
  id: string;
  name: string;
  type: PromptType;
  desc?: string;
  content: string;
  isDefault?: boolean;
  isMain?: boolean;
  customized?: boolean;
  enabled?: boolean;
  updated?: string;
  tokens?: number;
}

export interface PromptsResponse {
  items: ChatPrompt[];
  total: number;
  enabledCount: number;
  activePromptId: string;
  activePrompt: ChatPrompt;
  mainPrompt?: ChatPrompt;
}

export interface PromptDraft {
  name: string;
  type: PromptType;
  desc?: string;
  content: string;
  isDefault?: boolean;
}

export interface AcceptCasesResponse {
  sessionId: string;
  acceptedCount: number;
  pendingReview: number;
  message: string;
}

export const PROMPT_TYPE_LABELS: Record<PromptType, string> = {
  case: '用例生成',
  review: '用例评审',
  defect: '缺陷分析',
  security: '安全测试',
  general: '通用对话',
};

export const MEMORY_TYPE_LABELS: Record<MemoryType, string> = {
  user: '偏好',
  feedback: '习惯',
  project: '项目',
  reference: '参考',
  fact: '参考',
  pref: '偏好',
};

export const MEMORY_TYPE_LABELS_EN: Record<MemoryType, string> = {
  user: 'Profile',
  feedback: 'Habit',
  project: 'Project',
  reference: 'Ref',
  fact: 'Ref',
  pref: 'Profile',
};

export interface ChatModelOption {
  id: string;
  name: string;
  provider: string;
  modelId: string;
  modelType: string;
  enabled: boolean;
  isDefault: boolean;
  scope?: 'platform' | 'project';
  projectId?: string;
  reasoningLevels?: string[];
  defaultReasoningLevel?: string | null;
  supportsVision?: boolean;
  supportsTools?: boolean;
  /** 模型池归属的服务商（WHTEST-1235：选模型器按服务商分组；服务商上线前的历史记录为空）。 */
  providerId?: string | null;
  providerName?: string | null;
}

/** 项目策略挡在可选范围之外的已启用对话模型摘要（服务端下发，只含标识与归属，不含连接信息）。 */
export interface ChatPolicyRestrictedModel {
  id: string;
  name: string;
  modelId?: string;
  providerId?: string;
  providerName?: string;
}

/**
 * 当前项目的大模型策略口径（WHTEST-1235）：可用与否由服务端判定并下发，前端只装配。
 * mode = custom 且 restrictedModels 非空时，选模型器说明「策略只开放了这些」并给出策略配置入口。
 */
export interface ChatModelPolicy {
  mode: 'all' | 'custom';
  restrictedModels: ChatPolicyRestrictedModel[];
}

export interface ChatModelsResponse {
  items: ChatModelOption[];
  defaultChatModel?: string;
  /** 仅项目范围口径（?project_scope=true）下发。 */
  projectPolicy?: ChatModelPolicy;
}

export {
  DEFAULT_THINKING_LEVELS,
  THINKING_LEVEL_LABELS,
  THINKING_LEVEL_LABELS_EN,
} from './thinkingLevels';

export const MEMORY_TYPE_FILTERS: Array<{ value: 'all' | CanonicalMemoryType; label: string; labelEn: string }> = [
  { value: 'all', label: '全部', labelEn: 'All' },
  { value: 'user', label: '偏好', labelEn: 'Profile' },
  { value: 'feedback', label: '习惯', labelEn: 'Habit' },
  { value: 'project', label: '项目', labelEn: 'Project' },
  { value: 'reference', label: '参考', labelEn: 'Ref' },
];

export type WakeupTriggerType = 'once' | 'cron' | 'repo_sync' | 'version_changeset';
export type WakeupExecutionMode = 'readonly' | 'analyze' | 'controlled_exec';
export type WakeupExecCapability = 'api_run' | 'ui_run' | 'impact_analyze';

export interface AgentWakeup {
  id: string;
  tenantId: string;
  userId: string;
  projectId: string;
  name: string;
  triggerType: WakeupTriggerType;
  cronExpr: string;
  runAt?: string | null;
  timezone: string;
  prompt: string;
  enabled: boolean;
  cooldownSeconds: number;
  quietStart: string;
  quietEnd: string;
  executionMode?: WakeupExecutionMode;
  allowedExecTools?: WakeupExecCapability[];
  targetEnvironmentId?: string;
  targetNodeId?: string;
  nextRunAt: string | null;
  lastRunAt: string | null;
  lastStatus: string;
  lastSummary: string;
  lastError: string;
  createdAt: string;
  updatedAt: string;
}

export interface AgentWakeupDraft {
  name: string;
  triggerType: WakeupTriggerType;
  prompt: string;
  cronExpr?: string;
  runAt?: string;
  delayMinutes?: number;
  timezone?: string;
  projectId?: string;
  enabled?: boolean;
  cooldownSeconds?: number;
  quietStart?: string;
  quietEnd?: string;
  executionMode?: WakeupExecutionMode;
  allowedExecTools?: WakeupExecCapability[];
  targetEnvironmentId?: string;
  targetNodeId?: string;
}

export interface AgentWakeupTemplate {
  id: string;
  triggerType: WakeupTriggerType;
  cronExpr: string;
  delayMinutes?: number;
  timezone: string;
  cooldownSeconds: number;
  quietStart: string;
  quietEnd: string;
  executionMode?: WakeupExecutionMode;
  allowedExecTools?: WakeupExecCapability[];
  nameZh: string;
  nameEn: string;
  promptZh: string;
  promptEn: string;
}

export interface AgentWakeupsResponse {
  items: AgentWakeup[];
  total: number;
  enabledCount: number;
  templates: AgentWakeupTemplate[];
  mainSessionId?: string;
  unreadCount?: number;
}

export interface AgentWakeupRun {
  id: string;
  wakeupId: string;
  userId: string;
  projectId: string;
  triggerType: string;
  triggerSource: string;
  status: 'running' | 'succeeded' | 'failed' | 'skipped' | string;
  messageId: string;
  summary: string;
  errorMessage: string;
  startedAt: string;
  finishedAt: string | null;
}

export interface AgentWakeupRunsResponse {
  items: AgentWakeupRun[];
  total: number;
}

export interface RunWakeupNowResponse {
  status: 'succeeded' | 'failed' | 'skipped' | string;
  reason?: string;
  wakeupId: string;
  run?: AgentWakeupRun;
  message?: ChatMessage | null;
  session?: ChatSessionDetail | null;
}

export interface ChatLiveEvent {
  type:
    | 'connected'
    | 'proactive_message'
    | 'unread_updated'
    | 'wakeup_run_updated'
    | 'memories_updated'
    /** 服务端 AI 任务回合里的写工具落库：唤醒发起人打开着的插件页重拉（带 pluginId / tool）。 */
    | 'plugin_data_changed'
    | string;
  timestamp?: string;
  /** 事件落在哪个会话（唤醒运行事件必带）；旧事件没有时按主会话旧逻辑处理。 */
  sessionId?: string;
  /** `plugin_data_changed`：数据被写了的插件 id（与插件清单 pluginId 同形）。 */
  pluginId?: string;
  tool?: string;
  unreadCount?: number;
  message?: ChatMessage;
  wakeupId?: string;
  wakeupName?: string;
  triggerType?: string;
  run?: AgentWakeupRun;
  count?: number;
  source?: string;
}
