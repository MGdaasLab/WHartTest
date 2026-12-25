/** 项目管理页双语词典（zh / en 键对称）。 */
import type { Language } from '../../host/ThemeProvider';
import type { ProjectDialogTab, ProjectStatus, ProjectStatusFilter } from './ProjectsPage.types';
import type { ProjectViewMode } from './ProjectsPage.viewPreference';

export interface ProjectsCopy {
  pageTitle: string;
  projectsListAria: string;
  refresh: string;
  refreshing: string;
  createProject: string;
  close: string;
  closeToast: string;
  cancel: string;
  retry: string;
  saveChanges: string;
  createSubmit: string;
  saving: string;
  searchPlaceholder: string;
  searchAria: string;
  statusFilterAria: string;
  viewSwitchAria: string;
  /** 列表视图表头排序的 aria-label（antd 表头按钮内是列名文本本身，这里补语义说明）。 */
  sortNameAria: string;
  sortCreatedAtAria: string;
  sortUpdatedAtAria: string;
  /** 两视图共用的分页条总数文案（口径对齐用户管理）。 */
  paginationTotal: (from: number, to: number, total: number) => string;
  viewLabels: Record<ProjectViewMode, string>;
  filterLabels: Record<ProjectStatusFilter, string>;
  statusLabels: Record<ProjectStatus, string>;
  roleLabels: Record<string, string>;
  table: {
    project: string;
    status: string;
    modules: string;
    cases: string;
    members: string;
    owner: string;
    createdAt: string;
    updatedAt: string;
    actions: string;
    moduleUnit: string;
    caseUnit: string;
    memberCount: (count: number) => string;
    manageMembersTitle: (name: string) => string;
    enterTitle: (name: string) => string;
    edit: string;
    membersBtn: string;
    archive: string;
    restore: string;
  };
  states: {
    loadingList: string;
    loadFailedTitle: string;
    emptyFilteredTitle: string;
    emptyTitle: string;
    emptyFilteredDesc: string;
    emptyDesc: string;
    clearFilters: string;
  };
  confirm: {
    processing: string;
    archiveTitle: (name: string) => string;
    archiveDesc: string;
    archiveLabel: string;
    restoreTitle: (name: string) => string;
    restoreDesc: string;
    restoreLabel: string;
  };
  toasts: {
    created: (name: string) => string;
    updated: (name: string) => string;
    membersSaved: (name: string) => string;
    /** 策略保存成功：策略配置页与项目管理页编辑抽屉共用（与页面同名「策略配置」，WHTEST-1236）。 */
    policySaved: (name: string) => string;
    archived: (name: string) => string;
    restored: (name: string) => string;
  };
  errors: {
    forbidden: (detail?: string) => string;
    unauthorized: string;
    notFound: string;
    /** WHTEST-1478：保存时项目已不在服务端（重启 / 快照回放丢失或被他人删除）——列表会自动刷新。 */
    projectMissing: string;
    server: (status: number) => string;
    requestFailed: (status: number) => string;
    network: string;
    projectNameRequired: string;
    invalidProjectKey: string;
    /** 服务端拒绝保留字（reserved_project_key）：项目标识不能与 /api/v1/projects/ 下的静态路径段重名。 */
    reservedProjectKey: string;
    optionsLoadFailed: string;
    /** 服务端拒绝非法条目（outbound_target_invalid）：出网白名单只收 IP / CIDR / 主机名。 */
    outboundTargetInvalid: string;
    /** 成员保存被服务端拒绝（identity/projects._resolve_member_identity 的两个成员校验码）。 */
    memberUserNotFound: string;
    memberUserDisabled: string;
  };
  drawer: {
    createTitle: string;
    editTitle: (name: string) => string;
    tabsAria: string;
    tabs: Record<ProjectDialogTab, string>;
    optionsLoading: string;
    optionsError: string;
    readonlyProjectHint: string;
    readonlyMembersHint: string;
    readonlyPolicyHint: string;
    readonlyBasicForPolicyHint: string;
    basic: {
      nameLabel: string;
      namePlaceholder: string;
      keyLabel: string;
      keyPlaceholder: string;
      keyHint: string;
      descLabel: string;
      descPlaceholder: string;
      statusLabel: string;
    };
    members: {
      countSummary: (total: number, owners: number) => string;
      empty: string;
      ownerTag: string;
      setOwner: string;
      remove: string;
      removeBlockedOwner: string;
      removeBlockedLast: string;
      pickPlaceholder: string;
      searchLabel: string;
      notFound: string;
      ambiguous: string;
      roleLabel: string;
      addBtn: string;
      alreadyAdded: string;
    };
    tools: {
      mcpTitle: string;
      mcpModeAria: string;
      inheritAll: string;
      customAllow: string;
      mcpSearchPlaceholder: string;
      mcpEmpty: string;
      allTools: string;
      allowlistTools: string;
      toolCount: (selected: number, total: number) => string;
      selectAll: string;
      clearAll: string;
      noDiscoveredTools: string;
      platformToolsTitle: string;
      platformModeAll: string;
      platformModeAllowlist: string;
      platformModeNone: string;
      skillsTitle: string;
      skillModeAria: string;
      skillSearchPlaceholder: string;
      skillsEmpty: string;
      enabledTag: string;
      disabledTag: string;
    };
    plugins: {
      note: string;
      customEmpty: string;
      searchPlaceholder: string;
      scopeProjectTag: string;
      scopePlatformTag: string;
      countSummary: (selected: number, total: number) => string;
      selectAll: string;
      clearAll: string;
    };
    models: {
      title: string;
      modeAria: string;
      inheritAll: string;
      customAllow: string;
      customEmpty: string;
      defaultModelLabel: string;
      followGlobalDefault: string;
      embeddingTag: string;
      chatTag: string;
      defaultGlobalTag: string;
      customTitle: string;
      addProviderBtn: string;
      editModalTitle: string;
      customSectionEmpty: string;
      customCreateHint: string;
      archivedHint: string;
      projectPrivateTag: string;
      enabledToggleAria: (name: string) => string;
      testBtn: string;
      testingBtn: string;
      editBtn: string;
      deleteBtn: string;
      deleteConfirmTitle: (name: string) => string;
      deleteConfirmDesc: string;
      deleteConfirmAction: string;
      loadFailed: string;
      keyConfigured: (masked: string) => string;
      keyUnconfigured: string;
      undecryptableTag: string;
      defaultOptGroupProject: string;
      defaultOptGroupPlatform: string;
      /** WHTEST-1321: 默认对话模型两级选择里，找不到服务商身份的模型的分组名。 */
      unassignedProvider: string;
    };
    outbound: {
      hint: string;
      emptyWhitelistNote: string;
      inputPlaceholder: string;
      inputAria: string;
      addBtn: string;
      empty: string;
      removeAria: (target: string) => string;
      invalidEntry: string;
    };
  };
}

export const PROJECTS_COPY: Record<Language, ProjectsCopy> = {
  zh: {
    pageTitle: '项目管理',
    projectsListAria: '项目列表',
    refresh: '刷新',
    refreshing: '刷新中…',
    createProject: '新建项目',
    close: '关闭',
    closeToast: '关闭提示',
    cancel: '取消',
    retry: '重试',
    saveChanges: '保存更改',
    createSubmit: '创建项目',
    saving: '保存中…',
    searchPlaceholder: '搜索项目名称、描述或负责人',
    searchAria: '搜索项目',
    statusFilterAria: '按项目状态筛选',
    viewSwitchAria: '切换项目视图',
    sortNameAria: '按项目名称排序',
    sortCreatedAtAria: '按创建时间排序',
    sortUpdatedAtAria: '按更新时间排序',
    paginationTotal: (from, to, total) => `第 ${from}-${to} 条 / 共 ${total} 条`,
    viewLabels: {
      cards: '卡片',
      list: '列表',
    },
    filterLabels: {
      all: '全部',
      active: '进行中',
      archived: '已归档',
    },
    statusLabels: {
      active: '进行中',
      archived: '已归档',
    },
    roleLabels: {
      管理员: '管理员',
      成员: '成员',
      测试工程师: '成员',
    },
    table: {
      project: '项目',
      status: '状态',
      modules: '模块',
      cases: '用例',
      members: '成员',
      owner: '负责人',
      createdAt: '创建时间',
      updatedAt: '更新时间',
      actions: '操作',
      moduleUnit: '个',
      caseUnit: '条',
      memberCount: (count) => `${count} 位`,
      manageMembersTitle: (name) => `管理「${name}」的项目成员`,
      enterTitle: (name) => `进入「${name}」工作区`,
      edit: '编辑',
      membersBtn: '成员',
      archive: '归档',
      restore: '恢复',
    },
    states: {
      loadingList: '正在加载项目列表…',
      loadFailedTitle: '项目数据加载失败',
      emptyFilteredTitle: '没有匹配的项目',
      emptyTitle: '还没有项目',
      emptyFilteredDesc: '换一个关键词，或把状态筛选切回「全部」再试。',
      emptyDesc: '新建第一个项目后，即可配置成员与工具、插件、大模型范围。',
      clearFilters: '清空筛选',
    },
    confirm: {
      processing: '处理中…',
      archiveTitle: (name) => `归档项目「${name}」`,
      archiveDesc: '归档后成员与配置保留，可在「已归档」筛选中恢复。',
      archiveLabel: '归档项目',
      restoreTitle: (name) => `恢复项目「${name}」`,
      restoreDesc: '确认是否恢复项目至进行中。',
      restoreLabel: '恢复项目',
    },
    toasts: {
      created: (name) => `已创建项目「${name}」`,
      updated: (name) => `已保存「${name}」的更改`,
      membersSaved: (name) => `已更新「${name}」的项目成员`,
      policySaved: (name) => `已更新「${name}」的策略配置`,
      archived: (name) => `「${name}」已归档`,
      restored: (name) => `「${name}」已恢复为进行中`,
    },
    errors: {
      forbidden: (detail) =>
        `没有权限执行该操作${detail ? `（${detail}）` : ''}，请联系项目管理员`,
      unauthorized: '登录状态已失效，请重新登录后再试',
      notFound: '目标项目或成员不存在',
      projectMissing: '项目不存在或已被删除（可能因服务重启或被其他成员删除），项目列表已刷新，请重试。',
      server: (status) => `服务端异常（${status}），请稍后重试`,
      requestFailed: (status) => `请求失败（${status}）`,
      network: '请求失败，请检查网络后重试',
      projectNameRequired: '请填写项目名称',
      invalidProjectKey: '项目标识只能包含小写字母、数字和连字符',
      reservedProjectKey: '项目标识与系统保留字重名，请换一个',
      optionsLoadFailed: '可选项加载失败',
      outboundTargetInvalid: '出网白名单条目不合法：只允许 IP 地址、CIDR 网段或主机名，请检查后重试',
      memberUserNotFound: '有成员不是平台的在用用户，请将其移除后重新从候选列表中添加',
      memberUserDisabled: '有成员已被停用，无法保留在项目中',
    },
    drawer: {
      createTitle: '新建项目',
      editTitle: (name) => `编辑项目 · ${name}`,
      tabsAria: '项目配置分栏',
      tabs: {
        basic: '基本信息',
        members: '成员管理',
        tools: 'MCP与skill',
        plugins: '插件管理',
        models: '模型控制',
        outbound: '访问名单',
      },
      optionsLoading: '正在加载平台资源目录…',
      optionsError: '加载可选资源失败，可重试后配置细分范围。',
      readonlyProjectHint: '当前账号无项目配置写入权限，仅成员调整会生效。',
      readonlyMembersHint: '当前账号无成员管理权限，成员列表为只读。',
      readonlyPolicyHint: '当前账号无策略配置管理权限，工具/插件/大模型与出网白名单策略为只读。',
      readonlyBasicForPolicyHint: '当前账号仅可调整策略配置，基本信息为只读。',
      basic: {
        nameLabel: '项目名称',
        namePlaceholder: '例如：电商平台核心项目',
        keyLabel: '项目标识',
        keyPlaceholder: '小写字母、数字和连字符，留空自动生成',
        keyHint: '创建后不可修改',
        descLabel: '项目描述',
        descPlaceholder: '项目范围、质量目标或协作约定',
        statusLabel: '项目状态',
      },
      members: {
        countSummary: (total, owners) => `共 ${total} 位成员 · ${owners} 位负责人`,
        empty: '暂未添加项目成员，可在下方从平台用户中选择添加。',
        ownerTag: '负责人',
        setOwner: '设为负责人',
        remove: '移除',
        removeBlockedOwner: '更换负责人后可移除',
        removeBlockedLast: '项目至少保留 1 名成员',
        pickPlaceholder: '搜索平台成员',
        searchLabel: '搜索平台成员',
        notFound: '没有找到该平台用户，请从候选列表中选择',
        ambiguous: '有多个同名用户，请按邮箱选择',
        roleLabel: '项目角色',
        addBtn: '添加',
        alreadyAdded: '该成员已在列表中',
      },
      tools: {
        mcpTitle: 'MCP 工具权限',
        mcpModeAria: 'MCP 权限模式',
        inheritAll: '继承平台全部',
        customAllow: '按项目授权',
        mcpSearchPlaceholder: '筛选 MCP 服务',
        mcpEmpty: '平台暂未配置外部 MCP 服务',
        allTools: '全部工具',
        allowlistTools: '指定工具',
        toolCount: (selected, total) => `${selected} / ${total}`,
        selectAll: '全选',
        clearAll: '清空',
        noDiscoveredTools: '该服务尚未探测到工具清单，请先在 智能中心 › MCP 中测试连接。',
        platformToolsTitle: '平台 MCP 内置工具',
        platformModeAll: '全部放行',
        platformModeAllowlist: '仅勾选工具',
        platformModeNone: '全部禁用',
        skillsTitle: 'Skill 技能权限',
        skillModeAria: 'Skill 权限模式',
        skillSearchPlaceholder: '搜索技能名称或分类',
        skillsEmpty: '平台暂未安装任何 Skill',
        enabledTag: '已启用',
        disabledTag: '已停用',
      },
      plugins: {
        note: '项目插件按下方显式授权生效：勾选才启用。',
        customEmpty: '暂无可配置的插件，请先前往插件市场安装。',
        searchPlaceholder: '搜索插件名称或 ID',
        scopeProjectTag: '项目',
        scopePlatformTag: '平台',
        countSummary: (selected, total) => `已启用 ${selected} / ${total} 个插件`,
        selectAll: '全选',
        clearAll: '清空',
      },
      models: {
        title: '可用大模型范围',
        modeAria: '大模型范围模式',
        inheritAll: '全部已启用模型',
        customAllow: '指定可用模型',
        customEmpty: '平台暂未配置可用模型，请先前往 智能中心 › 模型配置添加。',
        defaultModelLabel: '项目默认对话模型',
        followGlobalDefault: '跟随平台默认',
        embeddingTag: '向量',
        chatTag: '对话',
        defaultGlobalTag: '全局默认',
        customTitle: '项目自定义模型',
        addProviderBtn: '添加供应商',
        editModalTitle: '编辑项目自定义模型',
        customSectionEmpty: '暂无项目自定义模型',
        customCreateHint: '创建项目后，可在此添加仅本项目可见可用的自定义模型。',
        archivedHint: '项目已归档，恢复后可管理自定义模型。',
        projectPrivateTag: '项目私有',
        enabledToggleAria: (name) => `启用或停用模型 ${name}`,
        testBtn: '测试',
        testingBtn: '测试中…',
        editBtn: '编辑',
        deleteBtn: '删除',
        deleteConfirmTitle: (name) => `删除项目模型「${name}」`,
        deleteConfirmDesc:
          '删除后不可恢复，仅影响当前项目；若项目默认对话模型指向该模型，将自动回退为跟随平台默认。',
        deleteConfirmAction: '确认删除',
        loadFailed: '加载项目自定义模型失败',
        keyConfigured: (masked) => `密钥 ${masked}`,
        keyUnconfigured: '未配置密钥',
        undecryptableTag: '凭据不可解',
        defaultOptGroupProject: '项目私有模型',
        unassignedProvider: '未归属服务商',
        defaultOptGroupPlatform: '平台模型',
      },
      outbound: {
        hint: '插件的出网请求只会访问清单内的目标。支持 IP 地址（10.0.0.5）、CIDR 网段（10.0.0.0/8）与主机名（api.example.com，精确匹配）。',
        emptyWhitelistNote: '白名单为空时，插件的所有出网请求都会被拒绝。',
        inputPlaceholder: '例如 10.0.0.0/8 或 api.example.com',
        inputAria: '输入出网白名单条目',
        addBtn: '添加',
        empty: '还没有白名单条目。',
        removeAria: (target) => `删除白名单条目 ${target}`,
        invalidEntry: '条目格式不合法：只允许 IP 地址、CIDR 网段或主机名',
      },
    },
  },
  en: {
    pageTitle: 'Projects',
    projectsListAria: 'Projects list',
    refresh: 'Refresh',
    refreshing: 'Refreshing…',
    createProject: 'New Project',
    close: 'Close',
    closeToast: 'Dismiss',
    cancel: 'Cancel',
    retry: 'Retry',
    saveChanges: 'Save Changes',
    createSubmit: 'Create Project',
    saving: 'Saving…',
    searchPlaceholder: 'Search name, description, or owner',
    searchAria: 'Search projects',
    statusFilterAria: 'Filter by project status',
    viewSwitchAria: 'Switch project view',
    sortNameAria: 'Sort by project name',
    sortCreatedAtAria: 'Sort by created time',
    sortUpdatedAtAria: 'Sort by updated time',
    paginationTotal: (from, to, total) => `${from}-${to} of ${total} projects`,
    viewLabels: {
      cards: 'Cards',
      list: 'List',
    },
    filterLabels: {
      all: 'All',
      active: 'Active',
      archived: 'Archived',
    },
    statusLabels: {
      active: 'Active',
      archived: 'Archived',
    },
    roleLabels: {
      管理员: 'Admin',
      成员: 'Member',
      测试工程师: 'Member',
    },
    table: {
      project: 'Project',
      status: 'Status',
      modules: 'Modules',
      cases: 'Cases',
      members: 'Members',
      owner: 'Owner',
      createdAt: 'Created',
      updatedAt: 'Updated',
      actions: 'Actions',
      moduleUnit: '',
      caseUnit: '',
      memberCount: (count) => `${count}`,
      manageMembersTitle: (name) => `Manage members of "${name}"`,
      enterTitle: (name) => `Switch workspace to "${name}"`,
      edit: 'Edit',
      membersBtn: 'Members',
      archive: 'Archive',
      restore: 'Restore',
    },
    states: {
      loadingList: 'Loading projects…',
      loadFailedTitle: 'Failed to load projects',
      emptyFilteredTitle: 'No matching projects',
      emptyTitle: 'No projects yet',
      emptyFilteredDesc: 'Try a different keyword or switch the status filter back to All.',
      emptyDesc: 'Create your first project to configure members, tools, plugins, and LLM scope.',
      clearFilters: 'Clear filters',
    },
    confirm: {
      processing: 'Working…',
      archiveTitle: (name) => `Archive "${name}"`,
      archiveDesc: 'Members and settings are preserved; you can restore the project from the "Archived" filter.',
      archiveLabel: 'Archive',
      restoreTitle: (name) => `Restore "${name}"`,
      restoreDesc: 'Confirm restoring the project to active?',
      restoreLabel: 'Restore',
    },
    toasts: {
      created: (name) => `Created "${name}"`,
      updated: (name) => `Saved changes to "${name}"`,
      membersSaved: (name) => `Updated members of "${name}"`,
      policySaved: (name) => `Updated policy configuration for "${name}"`,
      archived: (name) => `Archived "${name}"`,
      restored: (name) => `Restored "${name}"`,
    },
    errors: {
      forbidden: (detail) => `Permission denied${detail ? ` (${detail})` : ''}`,
      unauthorized: 'Session expired. Please sign in again.',
      notFound: 'Target project or member not found.',
      projectMissing: 'Project not found or already deleted (e.g. after a server restart or by another member). The project list has been refreshed — please retry.',
      server: (status) => `Server error (${status}). Please try again later.`,
      requestFailed: (status) => `Request failed (${status})`,
      network: 'Network error. Please retry.',
      projectNameRequired: 'Project name is required',
      invalidProjectKey: 'Key may only contain lowercase letters, digits, and hyphens',
      reservedProjectKey: 'This key is reserved by the system. Choose another key',
      optionsLoadFailed: 'Failed to load options',
      outboundTargetInvalid:
        'Invalid outbound whitelist entry: only IP addresses, CIDR networks, or hostnames are accepted',
      memberUserNotFound:
        'A member is not an active platform user. Remove them and add them again from the list.',
      memberUserDisabled: 'A member has been disabled and can no longer stay in this project.',
    },
    drawer: {
      createTitle: 'New Project',
      editTitle: (name) => `Edit Project · ${name}`,
      tabsAria: 'Project configuration tabs',
      tabs: {
        basic: 'Basic',
        members: 'Members',
        tools: 'MCP & Skills',
        plugins: 'Plugins',
        models: 'Model Control',
        outbound: 'Access List',
      },
      optionsLoading: 'Loading workspace resources…',
      optionsError: 'Failed to load resource options. Retry to edit fine-grained rules.',
      readonlyProjectHint: 'Read-only project settings; only member changes can be saved.',
      readonlyMembersHint: 'Member list is read-only without member management permission.',
      readonlyPolicyHint: 'Policy configuration is read-only without policy management permission.',
      readonlyBasicForPolicyHint: 'Basic project info is read-only; only policy configuration changes can be saved.',
      basic: {
        nameLabel: 'Project Name',
        namePlaceholder: 'e.g. Core Checkout Platform',
        keyLabel: 'Project Key',
        keyPlaceholder: 'Lowercase letters, digits, hyphens (auto if empty)',
        keyHint: 'Immutable after creation',
        descLabel: 'Description',
        descPlaceholder: 'Scope, quality goals, or team notes',
        statusLabel: 'Status',
      },
      members: {
        countSummary: (total, owners) => `${total} members · ${owners} owner`,
        empty: 'No members yet. Pick a platform user below.',
        ownerTag: 'Owner',
        setOwner: 'Make owner',
        remove: 'Remove',
        removeBlockedOwner: 'Transfer ownership before removing',
        removeBlockedLast: 'Project must keep at least 1 member',
        pickPlaceholder: 'Search platform members',
        searchLabel: 'Search platform members',
        notFound: 'No matching platform user. Pick one from the list.',
        ambiguous: 'Several users share this name. Pick one by email.',
        roleLabel: 'Role',
        addBtn: 'Add',
        alreadyAdded: 'Member already added',
      },
      tools: {
        mcpTitle: 'MCP Permissions',
        mcpModeAria: 'MCP permission mode',
        inheritAll: 'Inherit All',
        customAllow: 'Custom Allowlist',
        mcpSearchPlaceholder: 'Filter MCP servers',
        mcpEmpty: 'No external MCP servers configured',
        allTools: 'All Tools',
        allowlistTools: 'Selected Tools',
        toolCount: (selected, total) => `${selected} / ${total}`,
        selectAll: 'All',
        clearAll: 'Clear',
        noDiscoveredTools: 'No discovered tools yet. Run connection test under AI Hub › MCP.',
        platformToolsTitle: 'Platform MCP Tools',
        platformModeAll: 'Allow all',
        platformModeAllowlist: 'Selected only',
        platformModeNone: 'Disable all',
        skillsTitle: 'Skill Permissions',
        skillModeAria: 'Skill permission mode',
        skillSearchPlaceholder: 'Search skills',
        skillsEmpty: 'No Skills installed',
        enabledTag: 'Enabled',
        disabledTag: 'Disabled',
      },
      plugins: {
        note: 'Project plugins take effect only via explicit grants below: enable per plugin.',
        customEmpty: 'No configurable plugins installed yet.',
        searchPlaceholder: 'Search plugins by name or ID',
        scopeProjectTag: 'Project',
        scopePlatformTag: 'Platform',
        countSummary: (selected, total) => `${selected} / ${total} enabled`,
        selectAll: 'Select all',
        clearAll: 'Clear',
      },
      models: {
        title: 'Available Models Scope',
        modeAria: 'Model scope mode',
        inheritAll: 'All Enabled Models',
        customAllow: 'Restricted Set',
        customEmpty: 'No models configured under AI Hub › Models.',
        defaultModelLabel: 'Project Default Chat Model',
        followGlobalDefault: 'Follow global default',
        embeddingTag: 'Embedding',
        chatTag: 'Chat',
        defaultGlobalTag: 'Global Default',
        customTitle: 'Project Custom Models',
        addProviderBtn: 'Add Provider',
        editModalTitle: 'Edit Project Custom Model',
        customSectionEmpty: 'No project custom models yet',
        customCreateHint: 'Create this project first to add models private to this project.',
        archivedHint: 'Restore this archived project to manage custom models.',
        projectPrivateTag: 'Project-only',
        enabledToggleAria: (name) => `Toggle model ${name}`,
        testBtn: 'Test',
        testingBtn: 'Testing…',
        editBtn: 'Edit',
        deleteBtn: 'Delete',
        deleteConfirmTitle: (name) => `Delete project model "${name}"`,
        deleteConfirmDesc:
          'This cannot be undone and affects only this project. If set as the project default chat model, it resets to follow the global default.',
        deleteConfirmAction: 'Delete',
        loadFailed: 'Failed to load project custom models',
        keyConfigured: (masked) => `Key ${masked}`,
        keyUnconfigured: 'No key',
        undecryptableTag: 'Key unreadable',
        defaultOptGroupProject: 'Project-only Models',
        unassignedProvider: 'Unassigned provider',
        defaultOptGroupPlatform: 'Platform Models',
      },
      outbound: {
        hint: 'Plugins may only reach targets on this list for outbound requests. Entries accept an IP address (10.0.0.5), a CIDR network (10.0.0.0/8), or a hostname (api.example.com, exact match).',
        emptyWhitelistNote: 'With an empty list, every outbound request from the plugin is denied.',
        inputPlaceholder: 'e.g. 10.0.0.0/8 or api.example.com',
        inputAria: 'Enter an outbound whitelist entry',
        addBtn: 'Add',
        empty: 'No whitelist entries yet.',
        removeAria: (target) => `Remove whitelist entry ${target}`,
        invalidEntry: 'Invalid entry: only IP addresses, CIDR networks, or hostnames are accepted',
      },
    },
  },
};
