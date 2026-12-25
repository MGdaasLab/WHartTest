import type { Language } from '../../host/ThemeProvider';
import type { NodeEnvComponent, NodeEnvComponentName, NodeStatusFilter } from './Nodes.types';

export interface NodesCopy {
  title: string;
  connectBtn: string;
  refreshBtn: string;
  refreshing: string;
  searchLabel: string;
  searchPlaceholder: string;
  permissionDenied: string;
  loadError: string;
  retry: string;
  dismiss: string;
  filters: Record<NodeStatusFilter, string>;
  tableCaption: string;
  /** 分页脚摘要：总数 / 当前页 / 总页数（与服务端分页页脚同款文案）。 */
  pageSummary: (total: number, page: number, totalPages: number) => string;
  cols: {
    node: string;
    status: string;
    env: string;
    /** 环境异常列：缺失组件 / 未检测占位。 */
    envIssue: string;
    workspace: string;
    lastSeen: string;
    visibility: string;
    actions: string;
  };
  statusOnline: string;
  statusOffline: string;
  readOnlyTag: string;
  env: {
    /** 组件展示名（封闭集合；未知名字回退原值）。 */
    components: Record<NodeEnvComponentName, string>;
    browserKinds: Record<string, string>;
    notProbed: string;
    probedAtTitle: (ts: string) => string;
    missingLabel: (component: string) => string;
    reprobeBtn: string;
    reprobeAria: (name: string) => string;
    probing: string;
    probeDoneToast: string;
  };
  envInit: {
    manageBtn: string;
    initBtn: string;
    initBtnAria: (name: string) => string;
    dialogTitle: (name: string) => string;
    missingTitle: string;
    noMissing: string;
    pickTitle: string;
    noPackages: string;
    initRun: string;
    initRunning: string;
    /** footer 主按钮的短文案（长提示放正文 hint）。 */
    initRunningBtn: string;
    initTimeout: string;
    pollBroken: string;
    resultsTitle: string;
    uploadTitle: string;
    /** 包库空列表占位。 */
    libraryEmpty: string;
    /** 包库表格「平台」列名。 */
    platformCol: string;
    fileLabel: string;
    /** 上传入口按钮（选中文件由 antd Upload 列表展示）。 */
    filePickBtn: string;
    componentLabel: string;
    osLabel: string;
    archLabel: string;
    versionLabel: string;
    noteLabel: string;
    uploadBtn: string;
    uploading: string;
    deleteBtn: string;
    deleteAria: (filename: string) => string;
  };
  makePrivateAria: (name: string) => string;
  makePublicAria: (name: string) => string;
  revokeBtn: string;
  revokeAria: (name: string) => string;
  neverSeen: string;
  emptyTitle: string;
  emptyDesc: string;
  filteredEmptyTitle: string;
  filteredEmptyDesc: string;
  revokedNotice: (name: string) => string;
  copiedOk: string;
  copiedFailed: string;
  connectDialog: {
    title: string;
    formAria: string;
    labelField: string;
    labelPlaceholder: string;
    ttlLegend: string;
    ttlOptions: ReadonlyArray<{ value: number; label: string }>;
    scopeLegend: string;
    scopePublic: string;
    scopePrivate: string;
    scopePublicOnlyAdmins: string;
    cancel: string;
    generate: string;
    generating: string;
    done: string;
    regenerate: string;
    tokenLabel: string;
    osLegend: string;
    osOptions: {
      windows: string;
      posix: string;
    };
    commandLabel: string;
    copyTokenAria: string;
    copyCommandAria: string;
    expiresAt: (ts: string) => string;
  };
  revokeDialog: {
    title: string;
    description: (name: string, id: string) => string;
    cancel: string;
    confirm: string;
    confirming: string;
  };
  errors: {
    fallback: string;
    network: string;
    codes: Record<string, string>;
    /** 行内可见范围开关被拒（403 public_item_forbidden）与无管理权限那一行的禁用 title 共用这一句。 */
    scopeForbidden: string;
  };
}

const NODES_COPY: Record<Language, NodesCopy> = {
  zh: {
    title: '执行节点',
    connectBtn: '接入节点',
    refreshBtn: '刷新',
    refreshing: '刷新中…',
    searchLabel: '搜索执行节点',
    searchPlaceholder: '搜索名称、ID、系统或目录…',
    permissionDenied: '当前账号没有执行节点的查看权限，请联系管理员。',
    loadError: '节点列表加载失败',
    retry: '重试',
    dismiss: '关闭提示',
    filters: {
      all: '全部',
      online: '在线',
      offline: '离线',
    },
    tableCaption: '执行节点列表',
    pageSummary: (total, page, totalPages) =>
      `共 ${total.toLocaleString()} 条 · 第 ${page} / ${totalPages} 页`,
    cols: {
      node: '节点',
      status: '状态',
      env: '环境',
      envIssue: '环境异常',
      workspace: '工作区',
      lastSeen: '最近活跃',
      visibility: '私有',
      actions: '操作',
    },
    statusOnline: '在线',
    statusOffline: '离线',
    readOnlyTag: '只读',
    env: {
      components: { nodejs: 'Node.js', playwright: 'Playwright', browser: '浏览器' },
      browserKinds: {
        chrome: 'Chrome',
        edge: 'Edge',
        chromium: 'Chromium',
        'playwright-chromium': 'Playwright 内置',
      },
      notProbed: '尚未检测环境',
      probedAtTitle: (ts) => `检测时间：${ts}`,
      missingLabel: (component) => `缺 ${component}`,
      reprobeBtn: '重新检测',
      reprobeAria: (name) => `重新检测节点 ${name} 的环境`,
      probing: '检测中…',
      probeDoneToast: '已更新环境快照',
    },
    envInit: {
      manageBtn: '环境初始化包',
      initBtn: '初始化环境',
      initBtnAria: (name) => `初始化节点 ${name} 的浏览器执行环境`,
      dialogTitle: (name) => `环境初始化 · ${name}`,
      missingTitle: '待补齐组件',
      noMissing: '环境已就绪，无需初始化。',
      pickTitle: '匹配的安装包',
      noPackages: '包库暂无与本节点平台匹配的安装包，请先上传。',
      initRun: '开始初始化',
      initRunning: '初始化中…（大包需数分钟，可关闭对话框稍后回来看结果）',
      initRunningBtn: '初始化中…',
      initTimeout: '初始化超时：服务端批次仍未完成，请稍后用「重新检测」查看环境状态。',
      pollBroken: '初始化进度查询持续失败：批次可能仍在服务端执行，请稍后用「重新检测」查看环境状态。',
      resultsTitle: '初始化结果',
      uploadTitle: '上传安装包',
      libraryEmpty: '包库暂无安装包。',
      platformCol: '平台',
      fileLabel: '安装包文件',
      filePickBtn: '选择文件',
      componentLabel: '组件',
      osLabel: '目标系统',
      archLabel: '架构',
      versionLabel: '版本',
      noteLabel: '备注',
      uploadBtn: '上传',
      uploading: '上传中…',
      deleteBtn: '删除',
      deleteAria: (filename) => `删除安装包 ${filename}`,
    },
    makePrivateAria: (name) => `设为私有 ${name}`,
    makePublicAria: (name) => `设为公共 ${name}`,
    revokeBtn: '移除',
    revokeAria: (name) => `移除节点 ${name}`,
    neverSeen: '—',
    emptyTitle: '暂无执行节点',
    emptyDesc: '点击「接入节点」生成一次性注册令牌，并在目标主机运行接入命令。',
    filteredEmptyTitle: '没有匹配的节点',
    filteredEmptyDesc: '调整状态筛选或清空搜索关键词后再试。',
    revokedNotice: (name) => `已移除节点「${name}」`,
    copiedOk: '已复制',
    copiedFailed: '复制失败',
    connectDialog: {
      title: '接入执行节点',
      formAria: '生成节点注册令牌',
      labelField: '节点名称',
      labelPlaceholder: '例如：win-build-01',
      ttlLegend: '令牌有效期',
      ttlOptions: [
        { value: 900, label: '15 分钟' },
        { value: 1800, label: '30 分钟' },
        { value: 3600, label: '60 分钟' },
      ],
      scopeLegend: '可见范围',
      scopePublic: '公共',
      scopePrivate: '私有',
      scopePublicOnlyAdmins: '仅管理员可创建公共项',
      cancel: '取消',
      generate: '生成令牌',
      generating: '生成中…',
      done: '完成',
      regenerate: '重新生成',
      tokenLabel: '一次性注册令牌',
      osLegend: '目标系统',
      osOptions: {
        windows: 'Windows',
        posix: 'Linux / macOS',
      },
      commandLabel: '启动命令',
      copyTokenAria: '复制注册令牌',
      copyCommandAria: '复制启动命令',
      expiresAt: (ts) => `有效期至 ${ts}`,
    },
    revokeDialog: {
      title: '移除节点',
      description: (name, id) => `确定移除「${name}」（${id}）吗？活跃隧道会立即断开，且无法再使用原凭证重连。`,
      cancel: '取消',
      confirm: '确认移除',
      confirming: '移除中…',
    },
    errors: {
      fallback: '操作失败，请稍后重试',
      network: '网络请求失败，请检查控制面连接',
      codes: {
        permission_denied: '当前账号缺少所需节点权限',
        public_item_forbidden: '仅管理员可接入或修改公共节点，请改为私有',
        node_not_found: '节点不存在或已被移除',
        node_offline: '目标节点当前不在线',
        node_not_allowed_in_project: '当前项目未绑定该执行节点，请在项目编辑中授权后使用',
        invalid_execution_target: '执行目标无效，必须显式指定目标节点',
        project_not_found: '关联项目不存在或当前账号不可访问',
        invalid_node_registration_token: '注册令牌无效或已过期',
        node_store_unavailable: '节点持久化存储（PostgreSQL）暂不可用',
        node_env_report_invalid: '节点返回的环境快照无效，请稍后重试',
        node_rpc_timeout: '节点响应超时，请稍后重试',
        node_disconnected: '节点连接已断开，请确认执行节点在线',
      },
      scopeForbidden: '仅管理员可修改可见范围',
    },
  },
  en: {
    title: 'Execution Nodes',
    connectBtn: 'Connect Node',
    refreshBtn: 'Refresh',
    refreshing: 'Refreshing…',
    searchLabel: 'Search execution nodes',
    searchPlaceholder: 'Search name, ID, OS, or workspace…',
    permissionDenied: 'You do not have permission to view execution nodes. Ask an administrator.',
    loadError: 'Failed to load execution nodes',
    retry: 'Retry',
    dismiss: 'Dismiss',
    filters: {
      all: 'All',
      online: 'Online',
      offline: 'Offline',
    },
    tableCaption: 'Execution nodes table',
    pageSummary: (total, page, totalPages) =>
      `${total.toLocaleString()} items · Page ${page} / ${totalPages}`,
    cols: {
      node: 'Node',
      status: 'Status',
      env: 'Environment',
      envIssue: 'Env issues',
      workspace: 'Workspace',
      lastSeen: 'Last seen',
      visibility: 'Private',
      actions: 'Actions',
    },
    statusOnline: 'Online',
    statusOffline: 'Offline',
    readOnlyTag: 'Read-only',
    env: {
      components: { nodejs: 'Node.js', playwright: 'Playwright', browser: 'Browser' },
      browserKinds: {
        chrome: 'Chrome',
        edge: 'Edge',
        chromium: 'Chromium',
        'playwright-chromium': 'Playwright-managed',
      },
      notProbed: 'Environment not probed yet',
      probedAtTitle: (ts) => `Probed at ${ts}`,
      missingLabel: (component) => `Missing ${component}`,
      reprobeBtn: 'Re-probe',
      reprobeAria: (name) => `Re-probe environment of ${name}`,
      probing: 'Probing…',
      probeDoneToast: 'Environment snapshot updated',
    },
    envInit: {
      manageBtn: 'Environment packages',
      initBtn: 'Initialize',
      initBtnAria: (name) => `Initialize browser runtime for ${name}`,
      dialogTitle: (name) => `Environment provisioning · ${name}`,
      missingTitle: 'Missing components',
      noMissing: 'Environment is ready. Nothing to initialize.',
      pickTitle: 'Matching packages',
      noPackages: 'No package in the library matches this node yet. Upload one first.',
      initRun: 'Initialize',
      initRunning: 'Initializing… (large packages take minutes; you can close this dialog and re-probe later)',
      initRunningBtn: 'Initializing…',
      initTimeout: 'Initialization timed out: the server-side batch is still running. Use "Re-probe" later to check.',
      pollBroken: 'Progress polling keeps failing: the batch may still be running server-side. Use "Re-probe" later to check.',

      resultsTitle: 'Initialization results',
      uploadTitle: 'Upload package',
      libraryEmpty: 'The package library is empty.',
      platformCol: 'Platform',
      fileLabel: 'Package file',
      filePickBtn: 'Choose file',
      componentLabel: 'Component',
      osLabel: 'Target OS',
      archLabel: 'Architecture',
      versionLabel: 'Version',
      noteLabel: 'Note',
      uploadBtn: 'Upload',
      uploading: 'Uploading…',
      deleteBtn: 'Delete',
      deleteAria: (filename) => `Delete package ${filename}`,
    },
    makePrivateAria: (name) => `Make ${name} private`,
    makePublicAria: (name) => `Make ${name} public`,
    revokeBtn: 'Remove',
    revokeAria: (name) => `Remove node ${name}`,
    neverSeen: '—',
    emptyTitle: 'No execution nodes',
    emptyDesc: 'Generate a one-time registration token to connect a host machine.',
    filteredEmptyTitle: 'No matching nodes',
    filteredEmptyDesc: 'Adjust the status filter or clear the search query.',
    revokedNotice: (name) => `Removed node "${name}"`,
    copiedOk: 'Copied',
    copiedFailed: 'Copy failed',
    connectDialog: {
      title: 'Connect Execution Node',
      formAria: 'Issue node registration token',
      labelField: 'Node label',
      labelPlaceholder: 'e.g. win-build-01',
      ttlLegend: 'Token TTL',
      ttlOptions: [
        { value: 900, label: '15 min' },
        { value: 1800, label: '30 min' },
        { value: 3600, label: '60 min' },
      ],
      scopeLegend: 'Visibility',
      scopePublic: 'Public',
      scopePrivate: 'Private',
      scopePublicOnlyAdmins: 'Only administrators can create public items',
      cancel: 'Cancel',
      generate: 'Generate token',
      generating: 'Generating…',
      done: 'Done',
      regenerate: 'Generate another',
      tokenLabel: 'One-time registration token',
      osLegend: 'Target OS',
      osOptions: {
        windows: 'Windows',
        posix: 'Linux / macOS',
      },
      commandLabel: 'Launch command',
      copyTokenAria: 'Copy registration token',
      copyCommandAria: 'Copy launch command',
      expiresAt: (ts) => `Expires ${ts}`,
    },
    revokeDialog: {
      title: 'Remove Node',
      description: (name, id) => `Remove "${name}" (${id})? Any active tunnel disconnects immediately and its credential cannot reconnect.`,
      cancel: 'Cancel',
      confirm: 'Remove',
      confirming: 'Removing…',
    },
    errors: {
      fallback: 'Operation failed, please retry',
      network: 'Network error while reaching the control plane',
      codes: {
        permission_denied: 'Missing required node permission',
        public_item_forbidden: 'Only administrators can connect or modify public nodes. Choose Private instead',
        node_not_found: 'Node was not found or already removed',
        node_offline: 'Target node is currently offline',
        node_not_allowed_in_project: 'Node is not bound to the current project policy',
        invalid_execution_target: 'Invalid execution target: explicit nodeId is required',
        project_not_found: 'Project not found or inaccessible',
        invalid_node_registration_token: 'Registration token is invalid or expired',
        node_store_unavailable: 'PostgreSQL node store is currently unavailable',
        node_env_report_invalid: 'The node returned an invalid environment snapshot',
        node_rpc_timeout: 'The node did not respond in time. Retry later',
        node_disconnected: 'Node connection was lost. Check that the executor is online',
      },
      scopeForbidden: 'Only administrators can change visibility',
    },
  },
};

export function nodesCopy(language: Language): NodesCopy {
  return NODES_COPY[language] ?? NODES_COPY.zh;
}

/** 环境组件展示名（browser 带类型后缀；未知名字回退原值——服务端词表扩充前不会出现）。列表与初始化弹窗共用。 */
export function envComponentLabel(comp: NodeEnvComponent, envCopy: NodesCopy['env']): string {
  if (comp.name === 'browser') {
    const kind = comp.kind ? envCopy.browserKinds[comp.kind] : undefined;
    return kind ? `${envCopy.components.browser} · ${kind}` : envCopy.components.browser;
  }
  return envCopy.components[comp.name as NodeEnvComponentName] ?? comp.name;
}
