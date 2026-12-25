import type { Language } from '../i18n';
import type { LlmModelGuideStep, OnboardingGuideId } from './onboarding';

export interface OnboardingStepCopy {
  title: string;
  description: string;
}

export interface OnboardingGuideSummaryCopy {
  title: string;
  summary: string;
}

export interface OnboardingCopy {
  entryLabel: string;
  chooserTitle: string;
  chooserDescription: string;
  chooserNovice: string;
  chooserVeteran: string;
  chooserBrowse: string;
  veteranHintTitle: string;
  veteranHintDescription: string;
  hubTitle: string;
  hubDescription: string;
  hubProgress: (completed: number, total: number) => string;
  hubStartFull: string;
  hubContinueFull: string;
  hubRestartFull: string;
  hubSectionLabel: string;
  hubEmpty: string;
  statusCompleted: string;
  statusSkipped: string;
  statusTodo: string;
  actionStart: string;
  actionReplay: string;
  guides: Record<OnboardingGuideId, OnboardingGuideSummaryCopy>;
  gotIt: string;
  skip: string;
  prev: string;
  next: string;
  goAdd: string;
  fetchModels: string;
  createProvider: string;
  goSave: string;
  confirmSave: string;
  createProject: string;
  requiredHints: Record<'projectName' | 'providerName' | 'providerBaseUrl', string>;
  finish: string;
  steps: Record<LlmModelGuideStep, OnboardingStepCopy>;
}

/** 新手指引全部可见文案（zh / en 对称，类型由 Record<Language, ...> 约束）。 */
export const ONBOARDING_COPY: Record<Language, OnboardingCopy> = {
  zh: {
    entryLabel: '新手指引',
    chooserTitle: '需要新手指引吗？',
    chooserDescription:
      '完整指引会按顺序带你完成模型配置、快捷对话入口与首个项目创建；也可以随时从顶部指引入口单独查看任意一项。',
    chooserNovice: '我是新手，需要指引',
    chooserVeteran: '我是老手，不用指引',
    chooserBrowse: '选择单项指引',
    veteranHintTitle: '以后想再看新手指引？',
    veteranHintDescription:
      '点击顶部搜索框并切换到「指引」标签，即可随时重看完整指引或单独查看任意操作指引。',
    hubTitle: '新手指引',
    hubDescription: '可按顺序走完整指引，也可单独启动任意一项操作指引。',
    hubProgress: (completed, total) => `已完成 ${completed} / ${total}`,
    hubStartFull: '开始完整指引',
    hubContinueFull: '继续完整指引',
    hubRestartFull: '重走完整指引',
    hubSectionLabel: '单项指引',
    hubEmpty: '当前账号暂无可用的操作指引。',
    statusCompleted: '已完成',
    statusSkipped: '已跳过',
    statusTodo: '未开始',
    actionStart: '开始',
    actionReplay: '重看',
    guides: {
      llmModel: {
        title: '配置大模型',
        summary: '添加模型服务商，填写地址与密钥，拉取并启用可用模型。',
      },
      quickchatEntry: {
        title: '设置快捷对话入口',
        summary: '选择快捷对话显示在悬浮按钮还是顶栏入口并保存。',
      },
      projectCreation: {
        title: '创建第一个项目',
        summary: '新建项目并依次了解基本资料、成员、工具、插件、模型与访问名单。',
      },
    },
    gotIt: '知道了',
    skip: '跳过',
    prev: '上一步',
    next: '下一步',
    goAdd: '去添加',
    fetchModels: '拉取模型列表',
    createProvider: '创建服务商',
    goSave: '去保存',
    confirmSave: '确认保存',
    createProject: '创建项目',
    requiredHints: {
      projectName: '请先填写项目名称后再继续',
      providerName: '请先填写服务商名称后再继续',
      providerBaseUrl: '请先填写 Base URL 后再继续',
    },
    finish: '完成',
    steps: {
      intro: {
        title: '先配置大模型',
        description: '进入智能中心，为平台配置可用的大模型。',
      },
      entry: {
        title: '模型配置入口',
        description: '这里是模型配置入口，管理模型服务商与模型池。',
      },
      create: {
        title: '添加模型服务商',
        description:
          '选择服务商预设，填写 Base URL 与 API Key，拉取并勾选模型后创建。',
      },
      providerPreset: {
        title: '选择服务商预设',
        description:
          '选择常用服务商预设（DeepSeek / OpenAI / Anthropic / 自定义），自动带出协议与 Base URL，也可自己改。',
      },
      providerName: {
        title: '填写服务商名称',
        description: '给服务商起个易识别的名称（如 DeepSeek 1）。',
      },
      providerProtocol: {
        title: '选择接口协议',
        description: '按服务商支持的接口协议选择（通常保持 OpenAI 兼容）。',
      },
      providerBaseUrl: {
        title: '填写 Base URL',
        description: '填写服务商 API 地址，预设会自动填好，可修改。',
      },
      providerApiKey: {
        title: '填写 API Key',
        description: '填写服务商密钥（只写不读；本地免密端点可留空）。',
      },
      providerFetch: {
        title: '拉取模型列表',
        description:
          '填好 Base URL 与 API Key 后点「拉取模型列表」，下面会出现可勾选的模型。',
      },
      providerModels: {
        title: '勾选模型',
        description: '在返回的列表里勾选要添加的模型（可多选），然后下一步。',
      },
      providerSubmit: {
        title: '创建服务商',
        description: '最后点击「创建服务商」，勾选的模型会一起加入模型池。',
      },
      done: {
        title: '模型配置完成',
        description: '模型已可用，下一步设置「快捷对话」的入口位置。',
      },
      quickchatIntro: {
        title: '设置快捷对话入口',
        description: '点击右上角头像，在账户菜单里进入「账号设置 → 对话形象」，选择快捷对话的入口位置。',
      },
      quickchatPosition: {
        title: '选择入口位置',
        description: '选择「悬浮入口」或「顶栏入口」，选好后会自动进入下一步。',
      },
      quickchatSave: {
        title: '保存入口设置',
        description: '点击「保存设置」，在确认弹窗中确认保存。',
      },
      quickchatConfirm: {
        title: '确认保存',
        description: '点击确认弹窗中的「保存」，完成快捷对话入口设置。',
      },
      quickchatDone: {
        title: '快捷对话入口已设置',
        description:
          '高亮处即已生效的快捷对话入口。下一步创建第一个项目，并逐项了解新建项目弹窗的六个配置页签。',
      },
      projectIntro: {
        title: '创建第一个项目',
        description:
          '项目用于组织版本、代码仓库与成员权限。点击高亮的分组进入「项目管理」，接着会带你新建第一个项目。',
      },
      projectCreateEntry: {
        title: '新建项目',
        description:
          '点击右上角「新建项目」打开创建弹窗。接下来会依次介绍弹窗里的六个配置页签：基本信息、成员管理、MCP与skill、插件管理、模型控制、访问名单。',
      },
      projectBasic: {
        title: '基本信息',
        description:
          '这里填写项目的基本信息：项目名称必填，最多 40 个字符；项目标识选填（最长 64 个字符），仅支持小写字母、数字和连字符，留空会自动生成，创建后不可修改；项目描述选填，最多 240 字。点击「下一步」会聚焦项目名称输入框，带你填写名称。',
      },
      projectName: {
        title: '填写项目名称',
        description:
          '在「项目名称」输入框填写项目名称（必填，最多 40 个字符，如「电商平台核心项目」）。项目标识选填，留空会自动生成，创建后不可修改；项目描述选填。填好后按回车或点「下一步」继续。',
      },
      projectMembers: {
        title: '成员管理',
        description:
          '在下方搜索并选择平台用户，设置项目角色（管理员 / 成员）后点击「添加」加入成员列表；列表中可把成员「设为负责人」或移除成员。新建项目已默认把创建者预填为负责人兼管理员；项目至少保留 1 名成员。',
      },
      projectTools: {
        title: 'MCP 与 Skill',
        description:
          '配置项目可用的 MCP 工具权限：默认「继承平台全部」，也可切换为「按项目授权」后勾选外部 MCP 服务、配置工具模式（全部工具 / 指定工具）以及平台内置 MCP 工具（全部放行 / 仅勾选工具 / 全部禁用）；下方 Skill 技能权限同样可选择继承全部或按项目勾选技能，列表均支持搜索筛选。',
      },
      projectPlugins: {
        title: '插件管理',
        description:
          '项目插件按下方勾选显式授权生效：只有勾选的插件才会在该项目启用；新建项目默认勾选平台所有已启用插件，可搜索、全选或清空进行调整。这里只展示平台已启用的插件。',
      },
      projectModels: {
        title: '模型控制',
        description:
          '「可用大模型范围」可选择全部已启用模型，或切换为「指定可用模型」后按服务商勾选可用模型；「项目默认对话模型」可设置指定模型（默认跟随平台默认）；「项目自定义模型」在创建项目后可添加仅本项目可见可用的模型。',
      },
      projectOutbound: {
        title: '访问名单',
        description:
          '插件出网白名单：只允许访问清单内的 IP、CIDR 网段或主机名（精确匹配）。在输入框填写目标后按回车或点「添加」加入清单，可删除已有条目；白名单为空时插件的所有出网请求都会被拒绝。',
      },
      projectSubmit: {
        title: '创建项目',
        description: '确认以上配置后点击「创建项目」提交；创建成功后即可进入项目工作区开始使用。',
      },
      projectDone: {
        title: '项目创建完成',
        description:
          '第一个项目已创建。点击「完成」结束新手指引；之后可在项目中继续调整成员、插件、模型与访问名单。',
      },
    },
  },
  en: {
    entryLabel: 'Onboarding guide',
    chooserTitle: 'Need a quick tour?',
    chooserDescription:
      'The full guide walks through model setup, quick chat placement, and creating your first project. You can also open any single guide anytime from the top bar.',
    chooserNovice: "I'm new — guide me",
    chooserVeteran: "I'm experienced — skip the guide",
    chooserBrowse: 'Pick a single guide',
    veteranHintTitle: 'Want the tour later?',
    veteranHintDescription:
      'Click the top search bar and switch to the "Guides" tab anytime to replay the full flow or any individual guide.',
    hubTitle: 'Onboarding guide',
    hubDescription: 'Run the full setup flow in order, or launch any guide on its own.',
    hubProgress: (completed, total) => `${completed} / ${total} completed`,
    hubStartFull: 'Start full guide',
    hubContinueFull: 'Continue full guide',
    hubRestartFull: 'Replay full guide',
    hubSectionLabel: 'Individual guides',
    hubEmpty: 'No guides are available for this account.',
    statusCompleted: 'Completed',
    statusSkipped: 'Skipped',
    statusTodo: 'Not started',
    actionStart: 'Start',
    actionReplay: 'Replay',
    guides: {
      llmModel: {
        title: 'Configure an LLM',
        summary: 'Add a model provider, enter its URL and API key, and enable models.',
      },
      quickchatEntry: {
        title: 'Set up Quick Chat entry',
        summary: 'Choose whether Quick Chat appears as a floating button or in the top bar.',
      },
      projectCreation: {
        title: 'Create your first project',
        summary: 'Create a project and walk through its six configuration tabs.',
      },
    },
    gotIt: 'Got it',
    skip: 'Skip',
    prev: 'Previous',
    next: 'Next',
    goAdd: 'Add now',
    fetchModels: 'Fetch models',
    createProvider: 'Create provider',
    goSave: 'Go to save',
    confirmSave: 'Confirm save',
    createProject: 'Create project',
    requiredHints: {
      projectName: 'Please enter a project name before continuing.',
      providerName: 'Please enter a provider name before continuing.',
      providerBaseUrl: 'Please enter a Base URL before continuing.',
    },
    finish: 'Done',
    steps: {
      intro: {
        title: 'Configure an LLM first',
        description: 'Open the AI Center to configure an available large model for the platform.',
      },
      entry: {
        title: 'Model configuration',
        description: 'Manage model providers and the model pool here.',
      },
      create: {
        title: 'Add a model provider',
        description:
          'Choose a provider preset, enter the Base URL and API key, fetch and select models, then create the provider.',
      },
      providerPreset: {
        title: 'Choose a provider preset',
        description:
          'Pick a common provider preset (DeepSeek / OpenAI / Anthropic / Custom) to auto-fill the protocol and Base URL; you can still edit them.',
      },
      providerName: {
        title: 'Name the provider',
        description: 'Give the provider an easy-to-recognize name (for example, DeepSeek 1).',
      },
      providerProtocol: {
        title: 'Choose the protocol',
        description:
          'Pick the API protocol the provider supports (usually keep the OpenAI-compatible option).',
      },
      providerBaseUrl: {
        title: 'Enter the Base URL',
        description:
          'Enter the provider API address. Presets fill it in automatically, and you can edit it.',
      },
      providerApiKey: {
        title: 'Enter the API key',
        description:
          "Enter the provider's API key (write-only; leave blank for local endpoints that need no key).",
      },
      providerFetch: {
        title: 'Fetch models',
        description:
          'After entering the Base URL and API key, click "Fetch models" to load the selectable model list below.',
      },
      providerModels: {
        title: 'Select models',
        description:
          'Check the models you want to add (multiple selections allowed), then click Next.',
      },
      providerSubmit: {
        title: 'Create the provider',
        description:
          'Click "Create provider" at last; the selected models will be added to the model pool together.',
      },
      done: {
        title: 'Model setup complete',
        description: 'Your model is ready. Next, choose where the quick chat entry appears.',
      },
      quickchatIntro: {
        title: 'Set up the quick chat entry',
        description: 'Click your avatar, open Account settings → Chat avatar, and choose where the quick chat entry appears.',
      },
      quickchatPosition: {
        title: 'Choose the entry position',
        description:
          'Pick Floating button or Top bar; the guide continues automatically after you choose.',
      },
      quickchatSave: {
        title: 'Save the entry setting',
        description: 'Click "Save settings" and confirm the save in the dialog.',
      },
      quickchatConfirm: {
        title: 'Confirm the save',
        description: 'Click "Save" in the confirmation dialog to finish the quick chat entry setup.',
      },
      quickchatDone: {
        title: 'Quick chat entry is ready',
        description:
          'The highlighted quick chat entry is now active. Next, create your first project and walk through the six tabs of the new-project dialog.',
      },
      projectIntro: {
        title: 'Create your first project',
        description:
          'Projects organize versions, repositories, and member permissions. Click the highlighted group to open Project Management, then create your first project.',
      },
      projectCreateEntry: {
        title: 'New project',
        description:
          'Click "New Project" in the top-right corner to open the dialog. The guide will then walk through its six tabs: Basic, Members, MCP & Skills, Plugins, Model Control, and Access List.',
      },
      projectBasic: {
        title: 'Basic info',
        description:
          'Fill in the project\'s basic info here: the project name is required (up to 40 characters); the project key is optional (up to 64 characters), accepts lowercase letters, digits, and hyphens only, is auto-generated when left blank, and cannot be changed after creation; the description is optional (up to 240 characters). Click "Next" to focus the project name field and enter a name.',
      },
      projectName: {
        title: 'Enter the project name',
        description:
          'Type a name in the Project Name field (required, up to 40 characters, e.g. "Core E-commerce Platform"). The project key is optional and auto-generated when left blank, and cannot be changed after creation; the description is optional. Press Enter or click "Next" to continue.',
      },
      projectMembers: {
        title: 'Members',
        description:
          'Search and pick platform users below, choose their project role (Admin or Member), then click "Add" to add them. In the list you can mark a member as owner or remove members. The creator is pre-filled as owner and admin; a project must keep at least one member.',
      },
      projectTools: {
        title: 'MCP & Skills',
        description:
          'Configure the project\'s MCP tool permissions: by default it inherits everything from the platform; switch to project-level authorization to check external MCP services, set their tool mode (all tools / selected tools), and choose built-in platform MCP tools (allow all / selected tools / disabled). The Skill section below can likewise inherit all skills or check specific skills; all lists are searchable.',
      },
      projectPlugins: {
        title: 'Plugins',
        description:
          'Project plugins take effect only when checked below: a plugin is enabled for this project only if it is checked. New projects check every platform-enabled plugin by default; use search, select all, or clear to adjust. Only platform-enabled plugins are listed.',
      },
      projectModels: {
        title: 'Model control',
        description:
          'Available models lets you use all enabled models or switch to specific models picked per provider. The project default chat model can be set to a specific model (following the platform default by default). Project custom models can be added after the project is created and are visible only to this project.',
      },
      projectOutbound: {
        title: 'Access list',
        description:
          'Plugin outbound allowlist: only IP addresses, CIDR ranges, or hostnames (exact match) in the list may be reached. Type a target and press Enter or click "Add" to include it; entries can be removed. When the list is empty, all plugin outbound requests are denied.',
      },
      projectSubmit: {
        title: 'Create the project',
        description:
          'After reviewing the settings, click "Create project" to submit. Once created, you can enter the project workspace and start using it.',
      },
      projectDone: {
        title: 'Project created',
        description:
          'Your first project is ready. Click "Done" to finish the onboarding guide; you can keep adjusting members, plugins, models, and the access list in the project later.',
      },
    },
  },
};
