/*
 * 全站用户操作指引目录（遵循 docs/用户操作指引规范.md，零依赖纯模块，供宿主与 node:test 单测共用）。
 *
 * - 固定 4 大任务域：快速上手 / AI 能力配置 / 项目与研发协作 / 系统与权限治理；
 * - 共 15 条指引：3 条核心流程（llmModel / quickchatEntry / projectCreation）继续走既有 OnboardingGuide 引擎，
 *   其余 12 条为声明式操作指引，统一由 OperationGuideTour 通用执行；
 * - 偏好键沿用 core_user_ui_prefs 的 onboarding 记录（steps: { [guideId]: 'completed' | 'skipped' }），
 *   零额外表结构改动，远小于 16 KiB 上限；
 * - 本文件保持零相对值导入，兼容 node --experimental-strip-types 与 tsc --noEmit。
 */

export type OperationGuideCategory = 'quickstart' | 'ai' | 'project' | 'governance';
export type OperationGuideLayer = 'platform' | 'project';
export type OperationGuideEngine = 'core' | 'declarative';
export type OperationGuideStatus = 'todo' | 'completed' | 'skipped';
export type OperationGuidePlacement =
  | 'left'
  | 'leftTop'
  | 'leftBottom'
  | 'right'
  | 'rightTop'
  | 'rightBottom'
  | 'top'
  | 'topLeft'
  | 'topRight'
  | 'bottom'
  | 'bottomLeft'
  | 'bottomRight'
  | 'center';

export type OperationGuideId =
  | 'llmModel'
  | 'quickchatEntry'
  | 'firstChat'
  | 'mcpSetup'
  | 'skillsImport'
  | 'sopAuthor'
  | 'nodeConnect'
  | 'approvalRules'
  | 'projectCreation'
  | 'projectRepos'
  | 'projectVersions'
  | 'projectPolicy'
  | 'pluginEnable'
  | 'notificationSetup'
  | 'rbacSetup';

export interface GuideLocalizedText {
  zh: string;
  en: string;
}

export interface OperationGuideStepSpec {
  id: string;
  /** 目标 DOM 选择器（留空或找不到时自动退回居中展示，不会卡死）。 */
  target: string | null;
  /** 进入本步时自动导航的目标路径（项目层支持 :projectId 占位符）。 */
  path?: string;
  /** 可选宿主动作：openQuickChatDrawer 表示打开右侧快捷对话抽屉（不跳全屏对话页）。 */
  action?: 'openQuickChatDrawer';
  /** 进入步骤时自动打开快捷对话抽屉并把本段文案预填进输入框（不自动发送）。 */
  draftPrompt?: GuideLocalizedText;
  /** 末步完成时触发高亮目标点击（如发送按钮），用户直接点目标也视为完成。 */
  triggerTargetOnComplete?: boolean;
  /** 可选气泡相对目标的位置（对齐 antd Tour placement）；缺省时沿用 antd 默认位置。 */
  placement?: OperationGuidePlacement;
  /** 目标选择器出现时自动推进到下一步（例如用户直接点击高亮按钮打开抽屉）。 */
  advanceOnAppear?: string;
  /** 点击高亮目标内的按钮/链接（不阻止原生动作）后推进到下一步或完成指引。 */
  advanceOnClick?: boolean;
  /** 已找到过目标后目标消失（如保存成功关闭弹窗）时自动推进到下一步或完成指引。 */
  advanceOnDisappear?: boolean;
  /** 声明后本步为必填输入：目标输入框为空时阻止「下一步」并显示这段双语提示。 */
  requiredInput?: GuideLocalizedText;
  title: GuideLocalizedText;
  description: GuideLocalizedText;
  primaryLabel?: GuideLocalizedText;
}

export interface OperationGuideSpec {
  id: OperationGuideId;
  category: OperationGuideCategory;
  layer: OperationGuideLayer;
  engine: OperationGuideEngine;
  /** 入口路径模板（项目层使用 :projectId）。 */
  entryPath: string;
  /** 所需操作级能力点：all 表示全部具备，any 表示具备任一；空数组表示登录即可。 */
  requiresAll?: readonly string[];
  requiresAny?: readonly string[];
  title: GuideLocalizedText;
  summary: GuideLocalizedText;
  keywords: string;
  prerequisite?: GuideLocalizedText;
  completionNote?: GuideLocalizedText;
  /** 完成后的 1–2 个推荐下一步指引 ID。 */
  nextGuides?: readonly OperationGuideId[];
  /** 核心 3 条走 OnboardingGuide 原生步骤，其余声明在此处由 OperationGuideTour 通用渲染。 */
  steps: readonly OperationGuideStepSpec[];
}

export const GUIDE_CATEGORY_ORDER: readonly OperationGuideCategory[] = [
  'quickstart',
  'ai',
  'project',
  'governance',
] as const;

export const GUIDE_CATEGORY_LABELS: Readonly<Record<OperationGuideCategory, GuideLocalizedText>> = {
  quickstart: { zh: '快速上手', en: 'Quick start' },
  ai: { zh: 'AI 能力配置', en: 'AI capabilities' },
  project: { zh: '项目与研发协作', en: 'Projects & delivery' },
  governance: { zh: '系统与权限治理', en: 'Governance & access' },
};

/** 图标名沿用 CommandPalette 既有 NavIcon 键，确保零新增未注册图标。 */
export const GUIDE_ICONS: Readonly<Record<OperationGuideId, string>> = {
  llmModel: 'settings-models',
  quickchatEntry: 'settings-quickchat',
  firstChat: 'langgraph-chat',
  mcpSetup: 'settings-mcp',
  skillsImport: 'settings-skills',
  sopAuthor: 'settings-sops',
  nodeConnect: 'nodes',
  approvalRules: 'settings-approvals',
  projectCreation: 'projects',
  projectRepos: 'project-repos',
  projectVersions: 'project-versions',
  projectPolicy: 'project-policy-tools',
  pluginEnable: 'plugin-market',
  notificationSetup: 'notifications',
  rbacSetup: 'settings-roles',
};

/** 核心主线 3 项（仍由 OnboardingGuide 原生流程运行）。 */
export const CORE_OPERATION_GUIDE_IDS: ReadonlySet<OperationGuideId> = new Set([
  'llmModel',
  'quickchatEntry',
  'projectCreation',
]);

export function isCoreOperationGuideId(id: string): id is 'llmModel' | 'quickchatEntry' | 'projectCreation' {
  return CORE_OPERATION_GUIDE_IDS.has(id as OperationGuideId);
}

/** 解析路径模板中的 :projectId（非项目层或缺少 projectId 时返回 null）。 */
export function resolveGuidePath(template: string, projectId: string | null | undefined): string | null {
  if (!template.includes(':projectId')) return template;
  if (!projectId) return null;
  return template.replace(':projectId', encodeURIComponent(projectId));
}

export function canStartOperationGuide(
  guide: OperationGuideSpec,
  can: (point: string) => boolean,
  layer: OperationGuideLayer,
  projectId: string | null | undefined,
): boolean {
  // 平台层与项目层各展示当前层指引；项目层还需 projectId 解析动态路径。
  if (guide.layer !== layer) return false;
  if (guide.layer === 'project' && !projectId) return false;
  if (guide.requiresAll?.some((point) => !can(point))) return false;
  if (guide.requiresAny && guide.requiresAny.length > 0 && !guide.requiresAny.some((point) => can(point))) {
    return false;
  }
  return true;
}

/** 按当前层与权限过滤可用指引；处于项目层时自动把「项目与研发协作」排在最前。 */
export function orderedCategoriesForLayer(layer: OperationGuideLayer): OperationGuideCategory[] {
  if (layer === 'project') {
    return ['project', 'quickstart', 'ai', 'governance'];
  }
  return [...GUIDE_CATEGORY_ORDER];
}

export function filterAvailableOperationGuides(
  can: (point: string) => boolean,
  layer: OperationGuideLayer,
  projectId: string | null | undefined,
): OperationGuideSpec[] {
  const categoryOrder = orderedCategoriesForLayer(layer);
  const rank = (category: OperationGuideCategory) => categoryOrder.indexOf(category);
  return OPERATION_GUIDES.filter((guide) =>
    canStartOperationGuide(guide, can, layer, projectId),
  ).sort((a, b) => rank(a.category) - rank(b.category));
}

export function getOperationGuide(id: string): OperationGuideSpec | null {
  return OPERATION_GUIDES.find((guide) => guide.id === id) ?? null;
}

/** 完整指引模式下，从可用队列中找出首个未完成项；全部完成则从头开始。 */
export function resolveFullOperationStartGuide(
  guides: readonly OperationGuideSpec[],
  steps: Readonly<Record<string, string | undefined>>,
): OperationGuideId | null {
  if (guides.length === 0) return null;
  const firstPending = guides.find((guide) => steps[guide.id] !== 'completed');
  return (firstPending ?? guides[0]).id;
}

/** 完整指引模式下，返回当前项在可用队列中的下一项；已在末尾返回 null。 */
export function nextOperationGuideInQueue(
  guides: readonly OperationGuideSpec[],
  currentId: OperationGuideId,
): OperationGuideId | null {
  const index = guides.findIndex((guide) => guide.id === currentId);
  if (index < 0) return null;
  return guides[index + 1]?.id ?? null;
}

/**
 * 全站 15 条用户操作指引注册表（遵循《用户操作指引规范》五要素与文案字数预算）。
 */
export const OPERATION_GUIDES: readonly OperationGuideSpec[] = [
  /* ---------------- A. 快速上手 ---------------- */
  {
    id: 'llmModel',
    category: 'quickstart',
    layer: 'platform',
    engine: 'core',
    entryPath: '/settings/models',
    requiresAll: ['ai.model.view', 'ai.model.create'],
    title: { zh: '配置大模型服务商并启用模型', en: 'Configure an LLM provider' },
    summary: {
      zh: '添加服务商，填写地址与密钥，拉取并启用可用模型',
      en: 'Add a provider, enter its URL and key, and enable models',
    },
    keywords: '模型 大模型 服务商 api key base url deepseek openai llm model provider onboarding',
    nextGuides: ['firstChat', 'mcpSetup'],
    steps: [],
  },
  {
    id: 'quickchatEntry',
    category: 'quickstart',
    layer: 'platform',
    engine: 'core',
    entryPath: '/settings/quickchat',
    title: { zh: '设置快捷对话入口位置', en: 'Set up Quick Chat entry' },
    summary: {
      zh: '选择快捷对话显示在悬浮按钮还是顶栏入口并保存',
      en: 'Choose floating button or top bar for Quick Chat and save',
    },
    keywords: '快捷对话 对话形象 悬浮 顶栏 quick chat widget avatar entry',
    nextGuides: ['firstChat'],
    steps: [],
  },
  {
    id: 'firstChat',
    category: 'quickstart',
    layer: 'platform',
    engine: 'declarative',
    entryPath: '/dashboard',
    title: { zh: '发起第一次 LLM 对话', en: 'Start your first LLM chat' },
    summary: {
      zh: '在右侧对话抽屉里切换会话并发送消息，无需跳转全屏页面',
      en: 'Open the side chat drawer, pick a session, and send your first prompt',
    },
    keywords: '对话 聊天 抽屉 快捷助手 提问 会话 主会话 专题 sop chat drawer llm first',
    prerequisite: {
      zh: '前置条件：模型池中至少有 1 个已启用的大模型。',
      en: 'Prerequisite: At least one enabled LLM in the model pool.',
    },
    completionNote: {
      zh: '对话抽屉已就绪，以后在任意页面点入口都能直接提问协作。',
      en: 'The chat drawer is ready—open it from any page to ask and collaborate.',
    },
    nextGuides: ['sopAuthor', 'mcpSetup'],
    steps: [
      {
        id: 'chat-entry',
        target: '[data-onboarding="quickchat-topbar-entry"], [data-onboarding="quickchat-floating-entry"]',
        advanceOnAppear: '.qc-popover',
        title: { zh: '打开对话抽屉', en: 'Open the chat drawer' },
        description: {
          zh: '点击高亮的快捷对话入口即可打开右侧抽屉，无需跳转到全屏对话页。',
          en: 'Click the highlighted entry to open the side chat drawer without leaving the page.',
        },
        primaryLabel: { zh: '打开抽屉', en: 'Open drawer' },
      },
      {
        id: 'chat-sessions',
        target: '[data-onboarding="quickchat-main-session"]',
        action: 'openQuickChatDrawer',
        placement: 'leftTop',
        title: { zh: '认识抽屉与会话', en: 'Know the chat drawer' },
        description: {
          zh: '左侧会话列表可切换主会话与专题会话；系统执行会话接收定时/事件结果。',
          en: 'The left session list switches main and topic sessions; system run sessions collect scheduled and event results.',
        },
      },
      {
        id: 'chat-composer',
        target: '[data-onboarding="quickchat-composer"]',
        draftPrompt: { zh: '你好，介绍一下你能做什么', en: 'Hi, tell me what you can do.' },
        placement: 'top',
        requiredInput: {
          zh: '请先输入消息内容后再继续',
          en: 'Please enter a message before continuing.',
        },
        title: { zh: '输入示例消息', en: 'Enter a sample message' },
        description: {
          zh: '已自动填入示例提问「你好，介绍一下你能做什么」，可直接修改；下一步将指引发送。',
          en: 'A sample prompt has been filled in—edit it if you like. Next, we will guide you to send it.',
        },
        primaryLabel: { zh: '下一步', en: 'Next' },
      },
      {
        id: 'chat-send',
        target: '.qc-popover .chat-send-circle-btn',
        action: 'openQuickChatDrawer',
        placement: 'top',
        triggerTargetOnComplete: true,
        title: { zh: '发送消息', en: 'Send the message' },
        description: {
          zh: '点击高亮发送按钮（或按 Enter）；模型会协同可用模型、MCP 工具与 SOP 参考完成任务。',
          en: 'Click the highlighted send button (or press Enter); models, MCP tools, and SOP guides complete the task.',
        },
        primaryLabel: { zh: '发送', en: 'Send' },
      },
    ],
  },

  /* ---------------- B. AI 能力配置 ---------------- */
  {
    id: 'mcpSetup',
    category: 'ai',
    layer: 'platform',
    engine: 'declarative',
    entryPath: '/settings/mcp',
    requiresAll: ['ai.mcp.view', 'ai.mcp.create'],
    title: { zh: '接入外部 MCP 工具服务', en: 'Connect an external MCP server' },
    summary: {
      zh: '添加 HTTP/SSE 远程 MCP 服务并确认公共或私有可见性',
      en: 'Add an HTTP/SSE remote MCP server and set public or private scope',
    },
    keywords: 'mcp 外部工具 远程服务 sse http 公共 私有 external tools',
    completionNote: {
      zh: '接入后记得测试连通性，启用服务才会在对话工具列表中出现。',
      en: 'Test connectivity after adding; only enabled servers appear in chat tools.',
    },
    nextGuides: ['approvalRules', 'skillsImport'],
    steps: [
      {
        id: 'mcp-head',
        target: '[data-nav="settings-mcp"]',
        advanceOnClick: true,
        path: '/settings/mcp',
        title: { zh: '进入 MCP 管理页', en: 'Open MCP servers' },
        description: {
          zh: '这里集中管理远程工具服务，仅支持 HTTP/SSE 协议，不支持 stdio。',
          en: 'Manage remote tool servers here. Only HTTP/SSE is supported (no stdio).',
        },
      },
      {
        id: 'mcp-add',
        target: '[data-page="settings-mcp"] .page-head .ant-btn-primary',
        advanceOnClick: true,
        path: '/settings/mcp',
        title: { zh: '新增 MCP 服务', en: 'Add an MCP server' },
        description: {
          zh: '填写地址与鉴权信息，并按需选择「公共」或仅本人可见的「私有」。',
          en: 'Enter the endpoint and auth details, then choose Public or Private visibility.',
        },
      },
      {
        id: 'mcp-name',
        target: '[data-onboarding="mcp-add-name-field"]',
        requiredInput: {
          zh: '请先填写服务名称后再继续',
          en: 'Please enter a server name before continuing.',
        },
        title: { zh: '填写服务名称', en: 'Name the server' },
        description: {
          zh: '名称用于工具列表与项目授权辨认，例如 gitlab；必填且建议简短唯一。',
          en: 'The name identifies this server in tool lists and project grants, e.g. gitlab; required and best kept short and unique.',
        },
      },
      {
        id: 'mcp-transport',
        target: '[data-onboarding="mcp-add-transport-field"]',
        title: { zh: '选择传输方式', en: 'Choose the transport' },
        description: {
          zh: '仅支持远程 HTTP/SSE：通常选 streamable-http，旧服务可选 sse；不支持 stdio 本地进程。',
          en: 'Only remote HTTP/SSE is supported: usually streamable-http, or sse for legacy servers; stdio local processes are not supported.',
        },
      },
      {
        id: 'mcp-url',
        target: '[data-onboarding="mcp-add-url-field"]',
        requiredInput: {
          zh: '请先填写服务 URL 后再继续',
          en: 'Please enter the server URL before continuing.',
        },
        title: { zh: '填写服务 URL', en: 'Enter the server URL' },
        description: {
          zh: '填写以 http(s):// 开头的服务地址，例如 https://mcp.example.com/mcp。',
          en: 'Enter the server URL starting with http(s)://, e.g. https://mcp.example.com/mcp.',
        },
      },
      {
        id: 'mcp-token',
        target: '[data-onboarding="mcp-add-token-field"]',
        title: { zh: '配置访问令牌', en: 'Set the access token' },
        description: {
          zh: '需要认证时填写 Bearer Token；公开或本地服务可留空，保存后不会明文显示。',
          en: 'Enter a Bearer Token when auth is required; leave empty for public or local servers. It is not shown in plain text after saving.',
        },
      },
      {
        id: 'mcp-scope',
        target: '[data-onboarding="mcp-add-scope-field"]',
        title: { zh: '选择可见范围', en: 'Choose visibility' },
        description: {
          zh: '公共对所有用户可见可用（需管理权限）；私有仅创建者本人可见可用。',
          en: 'Public is visible to all users (requires admin permission); Private is visible only to its creator.',
        },
      },
      {
        id: 'mcp-save',
        target: '[data-onboarding="mcp-add-save"]',
        advanceOnDisappear: true,
        title: { zh: '保存并测试连接', en: 'Save and test connection' },
        description: {
          zh: '确认信息后点击「保存」创建服务；暂无可保存的服务时直接点「完成」结束指引。',
          en: 'Confirm and click Save to create the service; if you have no server to save, just click Done to finish.',
        },
        primaryLabel: { zh: '完成', en: 'Done' },
      },
    ],
  },
  {
    id: 'skillsImport',
    category: 'ai',
    layer: 'platform',
    engine: 'declarative',
    entryPath: '/settings/skills',
    requiresAll: ['ai.skill.view', 'ai.skill.create'],
    title: { zh: '导入并启用 Skills 技能', en: 'Import and enable Skills' },
    summary: {
      zh: '导入压缩包、目录或 Markdown 技能并设置可见性',
      en: 'Import archive, folder, or Markdown skills and set visibility',
    },
    keywords: 'skills 技能 技能包 导入 markdown skillhub 公共 私有',
    completionNote: {
      zh: '启用的 Skill 会在对话运行期自动按可见性与项目策略装配。',
      en: 'Enabled skills are assembled at runtime by visibility and project policy.',
    },
    nextGuides: ['sopAuthor', 'firstChat'],
    steps: [
      {
        id: 'skills-page',
        target: '[data-nav="settings-skills"]',
        advanceOnClick: true,
        path: '/settings/skills',
        title: { zh: '进入 Skills 列表', en: 'Open Skills library' },
        description: {
          zh: 'Skills 用于沉淀可复用的操作指令与脚本，支持公共与私有两类范围。',
          en: 'Skills package reusable instructions and scripts in Public or Private scope.',
        },
      },
      {
        id: 'skills-import',
        target: '[data-page="settings-skills"] .ant-btn-primary',
        advanceOnClick: true,
        path: '/settings/skills',
        title: { zh: '导入或新建技能', en: 'Import or create a skill' },
        description: {
          zh: '支持压缩包、文件夹或 Markdown 导入，覆盖已有技能前请先确认 ID。',
          en: 'Import from archive, folder, or Markdown; confirm the ID before overwriting.',
        },
      },
      {
        id: 'skills-mode',
        target: '.skl-import-tabs .ant-tabs-nav',
        title: { zh: '选择导入方式', en: 'Choose the import mode' },
        description: {
          zh: '压缩包支持 .zip/.tar.gz/.tgz 且 ≤50MB；技能文件夹须含 SKILL.md；单文件可粘贴或上传 SKILL.md。',
          en: 'Archives support .zip/.tar.gz/.tgz up to 50MB; folders must contain SKILL.md; single-file mode accepts pasted or uploaded SKILL.md.',
        },
      },
      {
        id: 'skills-upload',
        target: '.skl-import-tabs .ant-tabs-body-holder',
        title: { zh: '上传或填写技能', en: 'Upload or enter the skill' },
        description: {
          zh: '按所选方式拖入/选择压缩包、选择技能文件夹或粘贴 SKILL.md，解析结果会显示在下方。',
          en: 'Drag/select an archive, pick a skill folder, or paste SKILL.md for the chosen mode; parse results appear below.',
        },
      },
      {
        id: 'skills-options',
        target: '[data-onboarding="skills-import-options"]',
        title: { zh: '设置可见范围', en: 'Set visibility and options' },
        description: {
          zh: '可填 Skill ID（留空自动生成），同名已安装时勾选覆盖更新；公共需管理权限，私有仅本人可见。',
          en: 'Optionally set a Skill ID (auto-generated if blank) and tick overwrite for an installed ID; Public requires admin permission, Private stays personal.',
        },
      },
      {
        id: 'skills-submit',
        target: '[data-onboarding="skills-import-submit"]',
        advanceOnDisappear: true,
        title: { zh: '导入并验证生效', en: 'Import and verify' },
        description: {
          zh: '选择文件/填写内容后点击「导入」即可；暂不导入也可直接点「完成」结束指引。',
          en: 'Pick a file or fill in the content, then click Import; if you are not importing now, just click Done to finish.',
        },
        primaryLabel: { zh: '完成', en: 'Done' },
      },
    ],
  },
  {
    id: 'sopAuthor',
    category: 'ai',
    layer: 'platform',
    engine: 'declarative',
    entryPath: '/settings/sops',
    requiresAll: ['sop.view', 'sop.create'],
    title: { zh: '编写流程 SOP 参考地图', en: 'Author a workflow SOP' },
    summary: {
      zh: '沉淀供模型参考的任务步骤与自检要点（非强制审批流）',
      en: 'Define reference steps and checks for the model (not a rigid workflow)',
    },
    keywords: 'sop 流程 工作流 参考地图 步骤 验收 workflow procedure',
    completionNote: {
      zh: '对话时模型会先判断是否匹配 SOP 地图，再按需读取并灵活执行。',
      en: 'During chat, the model matches relevant SOPs and reads them on demand.',
    },
    nextGuides: ['firstChat'],
    steps: [
      {
        id: 'sop-head',
        target: '[data-nav="settings-sops"]',
        advanceOnClick: true,
        path: '/settings/sops',
        title: { zh: '理解 SOP 定位', en: 'Understand SOPs' },
        description: {
          zh: 'SOP 是给模型看的任务参考地图，不是强制流程引擎，模型可按实际取舍。',
          en: 'SOPs are reference maps for the model—not mandatory approval gates.',
        },
      },
      {
        id: 'sop-create',
        target: '[data-page="settings-sops"] .sops-create-btn',
        advanceOnClick: true,
        path: '/settings/sops',
        title: { zh: '新建流程 SOP', en: 'Create an SOP' },
        description: {
          zh: '写清适用目标、建议步骤、推荐工具和自检要点，保持简洁易读。',
          en: 'Outline the goal, suggested steps, tools, and self-check points concisely.',
        },
      },
      {
        id: 'sop-meta',
        target: '[data-onboarding="sops-meta-row"]',
        requiredInput: {
          zh: '请先填写流程名称后再继续',
          en: 'Please enter an SOP name before continuing.',
        },
        title: { zh: '填写流程信息', en: 'Fill in SOP details' },
        description: {
          zh: '填写流程名称与说明，说明可帮助模型判断何时匹配使用；步骤在下方画布编排。',
          en: 'Enter the SOP name and description so the model knows when to use it; edit steps on the canvas below.',
        },
      },
      {
        id: 'sop-canvas',
        target: '[data-onboarding="sops-add-step"]',
        title: { zh: '编排流程步骤', en: 'Build the steps' },
        description: {
          zh: '在画布上点击添加步骤，写清步骤目标、工具权限与自检要点，可按需调整顺序。',
          en: 'Use Add step on the canvas to define each step, its tool access, and self-checks; reorder as needed.',
        },
      },
      {
        id: 'sop-save',
        target: '[data-onboarding="sops-save"]',
        title: { zh: '创建并保存', en: 'Create and save' },
        description: {
          zh: '确认名称、步骤与自检要点后点「创建并保存」；暂不保存也可直接点「完成」。',
          en: 'Confirm the name, steps, and self-checks, then click Create and save; or click Done to finish without saving.',
        },
        primaryLabel: { zh: '完成', en: 'Done' },
      },
    ],
  },
  {
    id: 'nodeConnect',
    category: 'ai',
    layer: 'platform',
    engine: 'declarative',
    entryPath: '/nodes',
    requiresAll: ['node.view', 'node.create'],
    title: { zh: '接入并验证执行节点', en: 'Connect an execution node' },
    summary: {
      zh: '创建节点令牌并在远端启动 wharttest-node 后核对在线状态',
      en: 'Create a node token, start wharttest-node remotely, and check status',
    },
    keywords: '节点 执行节点 令牌 在线 wharttest-node node runner token connect',
    prerequisite: {
      zh: '前置条件：目标机器可运行 wharttest-node 并访问控制面地址。',
      en: 'Prerequisite: Target host can run wharttest-node and reach this server.',
    },
    completionNote: {
      zh: '节点显示「在线」后即可在对话或任务中显式指定使用。',
      en: 'Once online, the node can be selected explicitly as an execution target.',
    },
    nextGuides: ['approvalRules'],
    steps: [
      {
        id: 'nodes-head',
        target: '[data-nav-group="nodes"]',
        advanceOnClick: true,
        path: '/nodes',
        title: { zh: '进入执行节点页', en: 'Open execution nodes' },
        description: {
          zh: '执行节点按「公共 / 私有」可见性控制使用范围，不再绑定具体项目。',
          en: 'Node access follows Public/Private scope rather than project bindings.',
        },
      },
      {
        id: 'nodes-action',
        target: '[data-page="nodes"] .page-head .ant-btn-primary',
        advanceOnClick: true,
        path: '/nodes',
        title: { zh: '创建并获取接入命令', en: 'Create and copy token' },
        description: {
          zh: '点击主按钮新建节点并保存接入令牌，在远端机器启动 wharttest-node。',
          en: 'Create the node, save the token, and start wharttest-node on your host.',
        },
      },
      {
        id: 'nodes-name',
        target: '[data-onboarding="node-connect-label-field"]',
        title: { zh: '填写节点名称', en: 'Name the node' },
        description: {
          zh: '为节点起个易辨认的名称，便于在列表与对话中选择执行节点；可留空。',
          en: 'Give the node a recognizable name for lists and execution targets; optional.',
        },
      },
      {
        id: 'nodes-ttl',
        target: '[data-onboarding="node-connect-ttl-field"]',
        title: { zh: '设置令牌有效期', en: 'Set token expiry' },
        description: {
          zh: '令牌过期后需重新接入；按目标机器的部署时间选择有效期即可。',
          en: 'Tokens expire and require reconnecting; choose an expiry that fits your deployment.',
        },
      },
      {
        id: 'nodes-scope',
        target: '[data-onboarding="node-connect-scope-field"]',
        title: { zh: '选择可见范围', en: 'Choose visibility' },
        description: {
          zh: '公共节点所有用户可见可用（需管理权限）；私有仅创建者本人可见可用。',
          en: 'Public nodes are visible to all users (requires admin permission); Private nodes stay with the creator.',
        },
      },
      {
        id: 'nodes-submit',
        target: '[data-onboarding="node-connect-submit"]',
        advanceOnDisappear: true,
        title: { zh: '生成接入令牌', en: 'Generate the token' },
        description: {
          zh: '确认后点「生成」获取令牌与启动命令；暂不生成也可直接点「完成」结束指引。',
          en: 'Click Generate to get the token and launch command; if you are not generating now, click Done to finish.',
        },
        primaryLabel: { zh: '完成', en: 'Done' },
      },
    ],
  },
  {
    id: 'approvalRules',
    category: 'ai',
    layer: 'platform',
    engine: 'declarative',
    entryPath: '/settings/approvals',
    // 审批偏好是当前账号的个人配置：登录即可配置，不设权限点。
    title: { zh: '配置工具默认权限与审批规则', en: 'Configure tool approval rules' },
    summary: {
      zh: '按放行、需审批或拦截三档管理高危工具调用策略',
      en: 'Control risky tool calls with allow, approve, or deny policies',
    },
    keywords: '工具 审批 默认权限 高危 拦截 放行 规则 approval policy guard',
    completionNote: {
      zh: '保存后新发起的工具调用将即时按最新规则判定。',
      en: 'New tool calls immediately follow the updated approval policy.',
    },
    nextGuides: ['mcpSetup'],
    steps: [
      {
        id: 'approvals-entry',
        target: '[data-nav="account-menu"]',
        placement: 'leftTop',
        advanceOnClick: true,
        title: { zh: '打开账户菜单', en: 'Open the account menu' },
        description: {
          zh: '工具默认权限住在右上角头像的账户菜单里：点击头像展开菜单。',
          en: 'Tool permissions live in the account menu behind your avatar: click your avatar to open it.',
        },
      },
      {
        id: 'approvals-open',
        target: '[data-nav="account-settings"]',
        placement: 'left',
        advanceOnClick: true,
        title: { zh: '打开账号设置', en: 'Open account settings' },
        description: {
          zh: '点击「账号设置」打开居中的设置弹窗。',
          en: 'Click Account settings to open the settings dialog.',
        },
      },
      {
        id: 'approvals-section',
        target: '[data-ps-section="approvals"]',
        advanceOnClick: true,
        title: { zh: '切到「工具默认权限」', en: 'Switch to Tool permissions' },
        description: {
          zh: '在弹窗左侧的分区菜单点「工具默认权限」，统一设定平台内置工具与外部 MCP 工具的默认放行或审批级别。',
          en: 'Click Tool permissions in the section menu to set default allow, approval, or block levels for built-in and MCP tools.',
        },
        primaryLabel: { zh: '完成', en: 'Done' },
      },
    ],
  },

  /* ---------------- C. 项目与研发协作 ---------------- */
  {
    id: 'projectCreation',
    category: 'project',
    layer: 'platform',
    engine: 'core',
    entryPath: '/projects',
    requiresAll: ['project.create'],
    title: { zh: '创建第一个项目', en: 'Create your first project' },
    summary: {
      zh: '新建项目并依次了解资料、成员、工具、插件、模型与访问名单',
      en: 'Create a project and walk through its six configuration tabs',
    },
    keywords: '项目 新建 创建 成员 插件 模型 访问名单 project create new',
    nextGuides: ['pluginEnable', 'rbacSetup'],
    steps: [],
  },
  {
    id: 'projectRepos',
    category: 'project',
    layer: 'project',
    engine: 'declarative',
    entryPath: '/projects/:projectId/secrets',
    requiresAll: ['project.secret.view', 'project.repo.view'],
    title: { zh: '配置凭据并关联代码仓库', en: 'Add credentials & Git repos' },
    summary: {
      zh: '先录入同 origin 访问令牌，再添加代码仓库并验证引用读取',
      en: 'Store an origin-matched token first, then connect the Git repository',
    },
    keywords: '仓库 代码仓库 git 凭据 密钥 令牌 origin secret repo repository token',
    prerequisite: {
      zh: '前置条件：目标私有仓库的访问令牌（公开仓库可直接跳至仓库页）。',
      en: 'Prerequisite: Access token for private repos (public repos can skip secrets).',
    },
    completionNote: {
      zh: '仓库关联成功后，即可继续创建版本并同步提交与差异。',
      en: 'Once connected, create versions to sync commits and compare changes.',
    },
    nextGuides: ['projectVersions'],
    steps: [
      {
        id: 'repo-secrets-head',
        target: '[data-nav="project-secrets"]',
        advanceOnClick: true,
        path: '/projects/:projectId/secrets',
        title: { zh: '先配置访问凭据', en: 'Start with credentials' },
        description: {
          zh: '私有仓库需先录入令牌凭据。令牌只写不读，且须与仓库 origin 完全一致。',
          en: 'Store a token for private repos. Tokens are write-only and must match the exact origin.',
        },
      },
      {
        id: 'repo-secrets-add',
        target: '[data-page="project-secrets"] .page-head .ant-btn-primary',
        advanceOnClick: true,
        path: '/projects/:projectId/secrets',
        title: { zh: '新建凭据', en: 'Create a credential' },
        description: {
          zh: '点击新建凭据（或键值对）；协议、域名、端口必须与仓库地址完全匹配。',
          en: 'Create a token (or key-value secret); scheme, host, and port must match exactly.',
        },
      },
      {
        id: 'repo-kind',
        target: '[data-onboarding="secret-kind-list"]',
        advanceOnDisappear: true,
        title: { zh: '选择凭据类型', en: 'Choose the secret type' },
        description: {
          zh: '令牌用于仓库访问；键值对保存多组密钥；数据库凭证存账号密码供环境引用。',
          en: 'Tokens secure repo access; key-value stores multiple secrets; database credentials hold account passwords.',
        },
      },
      {
        id: 'repo-secret-name',
        target: '[data-onboarding="secret-name-input"]',
        requiredInput: {
          zh: '请先填写凭据名称后再继续',
          en: 'Please enter a credential name before continuing.',
        },
        title: { zh: '填写凭据信息', en: 'Fill in credential details' },
        description: {
          zh: '按所选类型填写名称与令牌、键值或数据库账号密码；令牌与密码只写不读。',
          en: 'Fill in the name and token, key-value pairs, or database account per type; secrets are write-only.',
        },
      },
      {
        id: 'repo-secret-submit',
        target: '[data-onboarding="secret-submit"]',
        advanceOnDisappear: true,
        title: { zh: '保存凭据', en: 'Save the credential' },
        description: {
          zh: '确认后点「保存」创建凭据；也可直接点「下一步」前往代码仓库页。',
          en: 'Click Save to create the credential; or click Next to continue to the Repositories page.',
        },
      },
      {
        id: 'repo-page',
        target: '[data-nav="project-repos"]',
        advanceOnClick: true,
        path: '/projects/:projectId/repos',
        title: { zh: '前往代码仓库', en: 'Switch to Repositories' },
        description: {
          zh: '切换到代码仓库页，把刚才配置的令牌绑定到目标 Git 仓库。',
          en: 'Open Repositories to attach your credential to the target Git repo.',
        },
        primaryLabel: { zh: '前往代码仓库', en: 'Go to Repositories' },
      },
      {
        id: 'repo-add',
        target: '[data-page="project-repos"] .page-head .ant-btn-primary',
        advanceOnClick: true,
        path: '/projects/:projectId/repos',
        title: { zh: '添加并验证仓库', en: 'Add and verify repo' },
        description: {
          zh: '点击主按钮打开仓库表单，填入仓库地址并绑定凭据后保存验证。',
          en: 'Click the primary button to open the repo form, enter the URL, pick a credential, and save to verify.',
        },
      },
      {
        id: 'repo-url',
        target: '[data-onboarding="repo-url-input"]',
        requiredInput: {
          zh: '请先填写仓库地址后再继续',
          en: 'Please enter the repository URL before continuing.',
        },
        title: { zh: '填写仓库地址', en: 'Enter the repo URL' },
        description: {
          zh: '填写 Git 仓库地址，保存时服务端会解析远端引用并校验连通性与凭据。',
          en: 'Enter the Git repo URL; saving resolves remote refs and verifies connectivity and credentials.',
        },
      },
      {
        id: 'repo-name',
        target: '[data-onboarding="repo-name-input"]',
        requiredInput: {
          zh: '请先填写仓库名称后再继续',
          en: 'Please enter a repository name before continuing.',
        },
        title: { zh: '设置仓库名称', en: 'Name the repository' },
        description: {
          zh: '必填，用于版本锚点与项目内展示；建议按仓库用途或地址简短命名。',
          en: 'Required for version anchors and project display; keep it short and recognizable.',
        },
      },
      {
        id: 'repo-credential',
        target: '[data-onboarding="repo-credential-select"]',
        title: { zh: '绑定访问凭据', en: 'Attach a credential' },
        description: {
          zh: '私有仓库需选择同 origin 的令牌凭据；公开仓库可选「不使用凭据」。',
          en: 'Pick a same-origin token for private repos; public repos can choose no credential.',
        },
      },
      {
        id: 'repo-submit',
        target: '[data-onboarding="repo-submit"]',
        advanceOnDisappear: true,
        title: { zh: '保存并关联', en: 'Save and connect' },
        description: {
          zh: '点击「保存」会解析远端并关联仓库；暂不保存也可直接点「完成」结束指引。',
          en: 'Click Save to resolve the remote and connect the repo; click Done to finish without saving.',
        },
        primaryLabel: { zh: '完成', en: 'Done' },
      },
    ],
  },
  {
    id: 'projectVersions',
    category: 'project',
    layer: 'project',
    engine: 'declarative',
    entryPath: '/projects/:projectId/versions',
    requiresAll: ['project.version.view'],
    title: { zh: '管理版本、锁定与差异对比', en: 'Manage versions & diffs' },
    summary: {
      zh: '新建版本、同步仓库引用、锁定锚点并查看跨版本差异说明',
      en: 'Create versions, sync refs, lock anchors, and compare changes',
    },
    keywords: '版本 迭代 锁定 锚点 对比 差异说明 webhook sync lock compare version',
    prerequisite: {
      zh: '前置条件：项目内至少关联 1 个代码仓库。',
      en: 'Prerequisite: At least one connected repository in this project.',
    },
    completionNote: {
      zh: '可在对比弹窗里按仓库展开提交/文件，并一键生成差异说明。',
      en: 'Open Compare to inspect commits/files per repo and generate a diff summary.',
    },
    steps: [
      {
        id: 'ver-head',
        target: '[data-nav="project-versions"]',
        advanceOnClick: true,
        path: '/projects/:projectId/versions',
        title: { zh: '进入版本控制', en: 'Open Versions' },
        description: {
          zh: '版本记录各仓库的锚点位置，支持同步、锁定、对比与 Webhook 自动触发。',
          en: 'Track repo anchors per version with sync, lock, compare, and webhooks.',
        },
      },
      {
        id: 'ver-create',
        target: '[data-page="project-versions"] .page-head .ant-btn-primary',
        advanceOnClick: true,
        path: '/projects/:projectId/versions',
        title: { zh: '新建并同步版本', en: 'Create and sync a version' },
        description: {
          zh: '新建版本后可按需同步仓库引用；Webhook 令牌仅在生成时展示一次。',
          en: 'Create a version and sync refs; webhook tokens are shown only once on creation.',
        },
      },
      {
        id: 'ver-name',
        target: '[data-onboarding="version-name-input"]',
        requiredInput: {
          zh: '请先填写版本名称后再继续',
          en: 'Please enter a version name before continuing.',
        },
        title: { zh: '填写版本名称', en: 'Name the version' },
        description: {
          zh: '版本名称用于区分迭代，必填；例如 v1.0 或 2026-Q1。',
          en: 'The version name distinguishes releases and is required, e.g. v1.0 or 2026-Q1.',
        },
      },
      {
        id: 'ver-note',
        target: '[data-onboarding="version-note-input"]',
        title: { zh: '补充版本说明', en: 'Add version notes' },
        description: {
          zh: '可选填写本次迭代目标或范围，便于团队在版本详情中辨认。',
          en: 'Optionally describe this release goal or scope for the version detail view.',
        },
      },
      {
        id: 'ver-anchors',
        target: '[data-onboarding="version-anchors-section"]',
        title: { zh: '选择仓库与引用', en: 'Pick repos and refs' },
        description: {
          zh: '勾选需要纳入的仓库并填写分支或标签，保存时会解析并记录引用对应锚点。',
          en: 'Check repos and enter branches or tags; saving resolves and records each ref anchor.',
        },
      },
      {
        id: 'ver-save',
        target: '[data-onboarding="version-save"]',
        advanceOnDisappear: true,
        title: { zh: '保存版本', en: 'Save the version' },
        description: {
          zh: '确认名称、说明与仓库引用后点「保存」；暂不保存也可直接点「完成」结束指引。',
          en: 'Click Save to create the version; if you are not saving now, click Done to finish.',
        },
        primaryLabel: { zh: '完成', en: 'Done' },
      },
    ],
  },
  {
    id: 'projectPolicy',
    category: 'project',
    layer: 'project',
    engine: 'declarative',
    entryPath: '/projects/:projectId/policy/tools',
    requiresAll: ['project.policy.view'],
    title: { zh: '配置项目授权策略与访问名单', en: 'Configure project policies' },
    summary: {
      zh: '按项目控制 MCP/Skill、插件启用、可用模型与出网白名单',
      en: 'Scope MCP/Skills, plugins, models, and outbound allowlist per project',
    },
    keywords: '策略 工具 插件 模型 访问名单 出网 白名单 policy outbound plugins models tools',
    completionNote: {
      zh: '四个策略子页改动保存后仅影响当前项目，不影响平台默认设置。',
      en: 'Changes across the four policy pages apply only to this project.',
    },
    nextGuides: ['projectRepos'],
    steps: [
      {
        id: 'pol-tools',
        target: '[data-page="project-policy-tools"] .page-head, .prj-pane-stack',
        path: '/projects/:projectId/policy/tools',
        title: { zh: 'MCP/Skill 授权', en: 'MCP & Skill access' },
        description: {
          zh: '可选择继承平台全部，或切换按项目精确勾选允许的工具与技能。',
          en: 'Inherit all platform tools or pick specific MCP servers and skills.',
        },
      },
      {
        id: 'pol-plugins',
        target: '[data-page="project-policy-plugins"] .page-head, .prj-pane-stack',
        path: '/projects/:projectId/policy/plugins',
        title: { zh: '插件显式授权', en: 'Explicit plugin enablement' },
        description: {
          zh: '只有在这里勾选的已启用插件才会在本项目生效，未勾选默认关闭。',
          en: 'Only plugins checked here are active inside this project.',
        },
      },
      {
        id: 'pol-outbound',
        target: '[data-page="project-policy-outbound"] .page-head, .prj-pane-stack',
        path: '/projects/:projectId/policy/outbound',
        title: { zh: '插件访问名单', en: 'Outbound allowlist' },
        description: {
          zh: '白名单为空时插件全部出网请求都会被拒绝，请按 IP/CIDR 或主机名精确添加。',
          en: 'An empty allowlist blocks all plugin outbound requests. Add exact hosts or CIDRs.',
        },
        primaryLabel: { zh: '完成', en: 'Done' },
      },
    ],
  },

  /* ---------------- D. 系统与权限治理 ---------------- */
  {
    id: 'pluginEnable',
    category: 'governance',
    layer: 'platform',
    engine: 'declarative',
    entryPath: '/plugin-market',
    requiresAll: ['plugin.view', 'plugin.install'],
    title: { zh: '安装插件并授权到项目', en: 'Install & authorize plugins' },
    summary: {
      zh: '在插件市场完成安装与启用，再到项目策略勾选生效',
      en: 'Install and enable plugins here, then check them in each project',
    },
    keywords: '插件 插件市场 安装 启用 授权 项目 license plugin market',
    completionNote: {
      zh: '平台安装启用后，别忘了进入目标项目的「插件管理」勾选该插件。',
      en: 'After enabling here, also enable the plugin in each project’s Plugins policy.',
    },
    nextGuides: ['projectCreation'],
    steps: [
      {
        id: 'plugin-head',
        target: '[data-nav-group="plugin-market"]',
        advanceOnClick: true,
        path: '/plugin-market',
        title: { zh: '进入插件市场', en: 'Open Plugin Market' },
        description: {
          zh: '这里管理平台级插件的安装、升级、启停与自校验商业授权（.lic）。',
          en: 'Install, upgrade, toggle, and license (.lic) platform plugins here.',
        },
      },
      {
        id: 'plugin-install',
        target: '[data-onboarding="plugin-install-file"]',
        advanceOnClick: true,
        path: '/plugin-market',
        title: { zh: '安装或启用插件', en: 'Install or enable plugin' },
        description: {
          zh: '支持离线安装插件包；涉及跨插件开放接口的插件可在详情抽屉查看依赖。',
          en: 'Install packages offline; inspect interop exports and dependencies in the drawer.',
        },
      },
      {
        id: 'plugin-upload',
        target: '[data-onboarding="plugin-install-upload"]',
        title: { zh: '上传插件包', en: 'Upload the package' },
        description: {
          zh: '拖入或选择 .whl/.tar.gz/.tgz/.zip 插件包（≤50MB），包内须含 wharttest.plugin.yaml。',
          en: 'Drop or choose a .whl, .tar.gz, .tgz, or .zip package (max 50MB) containing wharttest.plugin.yaml.',
        },
      },
      {
        id: 'plugin-meta',
        target: '[data-onboarding="plugin-install-meta"]',
        title: { zh: '核对插件信息', en: 'Verify plugin metadata' },
        description: {
          zh: '可选填插件 ID 与版本进行校验，留空则自动读取包内 wharttest.plugin.yaml。',
          en: 'Optionally enter plugin ID and version to verify; leave blank to read wharttest.plugin.yaml.',
        },
      },
      {
        id: 'plugin-auto-enable',
        target: '[data-onboarding="plugin-install-auto-enable"]',
        title: { zh: '选择是否启用', en: 'Choose whether to enable' },
        description: {
          zh: '默认保持停用（fail-closed）；确认插件包来源可信后再勾选安装后立即启用。',
          en: 'Disabled by default (fail-closed); enable immediately only after confirming the package source is trusted.',
        },
      },
      {
        id: 'plugin-submit',
        target: '[data-onboarding="plugin-install-submit"]',
        advanceOnDisappear: true,
        title: { zh: '上传并安装', en: 'Upload and install' },
        description: {
          zh: '点击「上传并安装」；安装成功关闭弹窗即结束，暂不安装也可直接点「完成」。',
          en: 'Click Upload & install; closing the dialog finishes the guide, or click Done to finish without installing.',
        },
        primaryLabel: { zh: '完成', en: 'Done' },
      },
    ],
  },
  {
    id: 'notificationSetup',
    category: 'governance',
    layer: 'platform',
    engine: 'declarative',
    entryPath: '/notifications',
    requiresAll: ['notification.view', 'notification.edit'],
    title: { zh: '配置通知渠道与触发策略', en: 'Set up notifications' },
    summary: {
      zh: '配置站内信、SMTP 邮件或 Webhook 渠道与规则触发条件',
      en: 'Configure in-app, SMTP email, or Webhook channels and trigger rules',
    },
    keywords: '通知 邮件 smtp webhook 策略 规则 告警 站内信 notification alert',
    completionNote: {
      zh: '触发规则可在「策略」页签配置；邮件与 Webhook 会异步投递，可在「投递记录」追踪状态。',
      en: 'Configure trigger rules on the Policy tab; email and Webhook deliveries run asynchronously—check Delivery logs.',
    },
    steps: [
      {
        id: 'ntf-head',
        target: '[data-nav="notifications"]',
        advanceOnClick: true,
        path: '/notifications',
        title: { zh: '打开通知管理', en: 'Open Notifications' },
        description: {
          zh: '在这里统一管理通知渠道、策略规则以及历史投递状态。',
          en: 'Manage channels, trigger rules, and delivery history in one place.',
        },
      },
      {
        id: 'ntf-action',
        target: '[data-onboarding="ntf-add-channel"]',
        advanceOnClick: true,
        path: '/notifications',
        title: { zh: '新增渠道或规则', en: 'Add channel or rule' },
        description: {
          zh: '先配置 SMTP 或 Webhook 渠道，再新增触发策略绑定事件与接收人。',
          en: 'Set up an SMTP or Webhook channel first, then bind rules to recipients.',
        },
      },
      {
        id: 'ntf-kind',
        target: '[data-onboarding="ntf-channel-kind-field"]',
        title: { zh: '选择渠道类型', en: 'Choose the channel type' },
        description: {
          zh: '可选邮件 SMTP、Webhook 或站内信；不同类型对应不同配置项，按需填写。',
          en: 'Choose SMTP email, Webhook, or in-app; each type shows its own configuration fields.',
        },
      },
      {
        id: 'ntf-name',
        target: '[data-onboarding="ntf-channel-name-field"]',
        requiredInput: {
          zh: '请先填写渠道名称后再继续',
          en: 'Please enter a channel name before continuing.',
        },
        title: { zh: '填写渠道名称', en: 'Name the channel' },
        description: {
          zh: '名称用于策略选择与投递记录辨认，必填；建议写清用途与目标环境。',
          en: 'The name identifies this channel in rules and delivery logs; required and best kept descriptive.',
        },
      },
      {
        id: 'ntf-config',
        target: '[data-onboarding="ntf-channel-config"]',
        title: { zh: '填写连接配置', en: 'Enter connection settings' },
        description: {
          zh: 'SMTP 填主机/端口/发件人/账号等；Webhook 填地址/密钥/请求头/模板。',
          en: 'For SMTP, set host, port, sender, and credentials; for Webhook, set URL, secret, headers, and template.',
        },
      },
      {
        id: 'ntf-enabled',
        target: '[data-onboarding="ntf-channel-enabled"]',
        title: { zh: '启用并测试', en: 'Enable and test' },
        description: {
          zh: '可先点「测试」验证连通性，再打开此开关启用渠道；保存前不会生效。',
          en: 'Use Test to check connectivity, then toggle this switch to enable the channel; it takes effect after saving.',
        },
      },
      {
        id: 'ntf-save',
        target: '[data-onboarding="ntf-channel-save"]',
        advanceOnDisappear: true,
        title: { zh: '保存渠道', en: 'Save the channel' },
        description: {
          zh: '确认后点「保存」；保存成功关闭弹窗即结束，暂不保存也可直接点「完成」。',
          en: 'Click Save to finish; closing the dialog ends the guide, or click Done to finish without saving.',
        },
        primaryLabel: { zh: '完成', en: 'Done' },
      },
    ],
  },
  {
    id: 'rbacSetup',
    category: 'governance',
    layer: 'platform',
    engine: 'declarative',
    entryPath: '/settings/users',
    requiresAll: ['user.view', 'role.view'],
    title: { zh: '配置用户、组织与角色权限', en: 'Manage users & roles' },
    summary: {
      zh: '区分平台级权限点与项目内角色，完成成员邀请与授权',
      en: 'Invite users and configure platform RBAC roles versus project roles',
    },
    keywords: '用户 组织 角色 权限 邀请 rbac user org role permission',
    completionNote: {
      zh: '角色权限改动后即时生效，用户刷新权限即可看到新菜单。',
      en: 'Role changes take effect immediately; users see updated menus on refresh.',
    },
    steps: [
      {
        id: 'rbac-users',
        target: '[data-nav="settings-users"]',
        advanceOnClick: true,
        path: '/settings/users',
        title: { zh: '邀请或管理用户', en: 'Invite or manage users' },
        description: {
          zh: '先在用户管理创建或邀请成员，并归属到对应组织架构。',
          en: 'Invite or create users here and assign them to the right organization.',
        },
      },
      {
        id: 'rbac-roles',
        target: '[data-nav="settings-roles"]',
        advanceOnClick: true,
        path: '/settings/roles',
        title: { zh: '配置平台角色权限', en: 'Configure platform roles' },
        description: {
          zh: '平台角色控制全局功能与菜单权限点；项目内「管理员/成员」在项目中单独分配。',
          en: 'Platform roles grant global capabilities; project Admin/Member roles live inside each project.',
        },
        primaryLabel: { zh: '前往角色权限', en: 'Go to Roles' },
      },
      {
        id: 'rbac-done',
        target: null,
        title: { zh: '完成权限治理', en: 'Access setup complete' },
        description: {
          zh: '建议按最小权限原则分配操作级权限点，避免给普通成员授予管理权限。',
          en: 'Follow least privilege by granting only the action-level points each role needs.',
        },
        primaryLabel: { zh: '完成', en: 'Done' },
      },
    ],
  },
];
