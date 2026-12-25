import type { Language } from '../../../host/i18n';
import type { DatabaseProbeReason, OutboundWarning } from '../shared/types';

export interface EnvironmentsCopy {
  title: string;
  create: string;
  loading: string;
  globalTitle: string;
  globalHint: string;
  editGlobal: string;
  globalVariables: string;
  globalHeaders: string;
  columns: {
    name: string;
    baseUrl: string;
    variables: string;
    headers: string;
    functions: string;
    testAccounts: string;
    database: string;
    actions: string;
  };
  defaultBadge: string;
  setDefault: string;
  alreadyDefault: string;
  edit: string;
  remove: string;
  none: string;
  databaseNone: string;
  databaseCount: (type: string, host: string) => string;
  emptyTitle: string;
  emptyHint: string;
  error: string;
  retry: string;
  saved: (name: string) => string;
  created: (name: string) => string;
  deleted: (name: string) => string;
  globalSaved: string;
  defaultSet: (name: string) => string;
  removeTitle: (name: string) => string;
  removeMessage: string;
  removeConfirm: string;
  globalDialogTitle: string;
  envCreateTitle: string;
  envEditTitle: string;
  form: {
    name: string;
    namePlaceholder: string;
    baseUrl: string;
    baseUrlPlaceholder: string;
    isDefault: string;
    skipTlsVerify: string;
    skipTlsVerifyTitle: string;
    variables: string;
    variablesHint: string;
    headers: string;
    headersHint: string;
    functions: string;
    functionsHint: string;
    functionName: string;
    functionDescription: string;
    functionCode: string;
    addVariable: string;
    addHeader: string;
    addFunction: string;
    key: string;
    value: string;
    database: string;
    databaseEnabled: string;
    databaseType: string;
    databaseHost: string;
    databasePort: string;
    databaseName: string;
    databaseSchema: string;
    databaseSecret: string;
    databaseSecretHint: string;
    databaseSecretPlaceholder: string;
    databaseSecretEmpty: string;
    /** 环境仍引用旧键值对密钥时，在下拉里保留它并标注。 */
    databaseSecretLegacy: string;
    /** 数据库配置不完整时的本地校验提示。 */
    databaseRequired: string;
    /** 数据库区「测试连接」按钮（PG / MySQL 可测；Oracle / SQLServer 与后端同一口径不支持）。 */
    databaseTest: string;
    /** 必填未填齐时按钮的禁用原因（title）。 */
    databaseTestIncomplete: string;
    databaseTestOk: (latencyMs: number) => string;
    /** 探测失败按 reason 的档位文案。 */
    databaseTestReason: Record<DatabaseProbeReason, string>;
    /** 兜底档（reason === 'error'）下一行附驱动原文。 */
    databaseTestDetailLead: (detail: string) => string;
    accounts: string;
    accountsHint: string;
    account: string;
    password: string;
    role: string;
    addAccount: string;
    save: string;
    saving: string;
    cancel: string;
  };
  required: string;
  /** 出网白名单提示（配置时判定）：每种判定一行自足文案，弹窗与列表行共用。 */
  outboundWarning: {
    openLead: string;
    targetBlocked: (host: string) => string;
    targetNotAllowed: (host: string) => string;
    targetNotListed: (host: string) => string;
    /** 保存成功的警示 toast：短句点名出网白名单的配置位置。 */
    savedToastBlocked: (name: string, host: string) => string;
    savedToastNotAllowed: (name: string, host: string) => string;
    savedToastNotListed: (name: string, host: string) => string;
  };
}

/** 按 code 取对应文案；未知 code 回退到确定性拒绝那一档。 */
export function outboundWarningLine(copy: EnvironmentsCopy, warning: OutboundWarning): string {
  if (warning.code === 'target_blocked') return copy.outboundWarning.targetBlocked(warning.host);
  if (warning.code === 'target_not_listed') return copy.outboundWarning.targetNotListed(warning.host);
  return copy.outboundWarning.targetNotAllowed(warning.host);
}

/** 保存成功但带出网提示时的警示 toast 文案：按 code 取短句，未知 code 回退到确定性拒绝那一档。 */
export function savedWarningToast(
  copy: EnvironmentsCopy,
  name: string,
  warning: OutboundWarning,
): string {
  if (warning.code === 'target_blocked') {
    return copy.outboundWarning.savedToastBlocked(name, warning.host);
  }
  if (warning.code === 'target_not_listed') {
    return copy.outboundWarning.savedToastNotListed(name, warning.host);
  }
  return copy.outboundWarning.savedToastNotAllowed(name, warning.host);
}

const zh: EnvironmentsCopy = {
  title: '环境',
  create: '新建环境',
  loading: '正在加载环境',
  globalTitle: '全局变量与请求头',
  globalHint: '所有环境共享；环境里的同名变量与请求头优先。',
  editGlobal: '编辑全局配置',
  globalVariables: '全局变量',
  globalHeaders: '全局请求头',
  columns: {
    name: '环境',
    baseUrl: 'Base URL',
    variables: '变量',
    headers: '请求头',
    functions: '函数',
    testAccounts: '测试账号',
    database: '数据库',
    actions: '操作',
  },
  defaultBadge: '默认',
  setDefault: '设为默认',
  alreadyDefault: '默认环境',
  edit: '编辑',
  remove: '删除',
  none: '—',
  databaseNone: '未配置',
  databaseCount: (type, host) => `${type} · ${host}`,
  emptyTitle: '还没有环境',
  emptyHint: '新建一个环境，配置 URL、变量、请求头、函数、数据库账号与测试账号。',
  error: '环境加载失败',
  retry: '重试',
  saved: (name) => `环境「${name}」已保存`,
  created: (name) => `环境「${name}」已创建`,
  deleted: (name) => `环境「${name}」已删除`,
  globalSaved: '全局变量与请求头已保存',
  defaultSet: (name) => `「${name}」已设为默认环境`,
  removeTitle: (name) => `删除环境「${name}」？`,
  removeMessage: '删除后无法恢复；引用这个环境的执行记录会保留，但不再显示环境名。',
  removeConfirm: '删除',
  globalDialogTitle: '全局变量与请求头',
  envCreateTitle: '新建环境',
  envEditTitle: '编辑环境',
  form: {
    name: '名称',
    namePlaceholder: '例如：测试环境',
    baseUrl: 'Base URL',
    baseUrlPlaceholder: 'https://api.example.com',
    isDefault: '设为默认环境',
    skipTlsVerify: '跳过 TLS 证书校验',
    skipTlsVerifyTitle: '仅自签证书的测试环境需要开启',
    variables: '变量',
    variablesHint: '请求里的 {{name}} 会替换成这里的值。',
    headers: '请求头',
    headersHint: '同名请求头，环境优先于全局。',
    functions: '函数',
    functionsHint: '只保存名称与代码，由使用环境的插件执行。',
    functionName: '函数名',
    functionDescription: '说明',
    functionCode: '代码',
    addVariable: '添加变量',
    addHeader: '添加请求头',
    addFunction: '添加函数',
    key: '键',
    value: '值',
    database: '数据库',
    databaseEnabled: '配置数据库连接',
    databaseType: '类型',
    databaseHost: '主机',
    databasePort: '端口',
    databaseName: '数据库名',
    databaseSchema: 'Schema',
    databaseSecret: '数据库凭证',
    databaseSecretHint: '从凭据配置选择数据库登录凭证，用户名与密码不会显示。',
    databaseSecretPlaceholder: '选择数据库凭证',
    databaseSecretEmpty: '还没有数据库凭证，请先到「凭据配置」创建。',
    databaseSecretLegacy: '旧键值对',
    databaseRequired: '请选择数据库凭证，并填写合法的连接信息（主机、端口、数据库名）',
    databaseTest: '测试连接',
    databaseTestIncomplete: '填写主机、端口、数据库名并选择数据库凭证后可测试连接',
    databaseTestOk: (latencyMs) => `连接成功 · ${latencyMs} ms`,
    databaseTestReason: {
      unsupported: '该数据库类型暂不支持测试连接（当前支持 PostgreSQL 与 MySQL）',
      driver_missing: '服务器缺少 MySQL 驱动（PyMySQL），无法测试连接',
      timeout: '连接超时：请检查主机、端口与网络可达性',
      dns: '主机名无法解析：请检查主机名是否正确',
      connect: '无法建立连接：请检查主机与端口',
      auth: '认证失败：用户名或密码不正确',
      error: '连接失败',
    },
    databaseTestDetailLead: (detail) => `原因：${detail}`,
    accounts: '测试账号',
    accountsHint: '登录或权限类用例的测试数据，AI 生成与插件执行按环境取用。',
    account: '账号',
    password: '密码',
    role: '角色',
    addAccount: '添加测试账号',
    save: '保存',
    saving: '保存中…',
    cancel: '取消',
  },
  required: '必填',
  outboundWarning: {
    openLead: '出网白名单提示：',
    targetBlocked: (host) =>
      `主机「${host}」属于受限网段，任何白名单条目都无法放行，相关请求必然被拒绝。`,
    targetNotAllowed: (host) =>
      `主机「${host}」未列入项目出网白名单，使用该环境的请求将被拒绝；请联系管理员在 配置 › 访问名单 中添加该主机。`,
    targetNotListed: (host) =>
      `主机「${host}」未直接列入项目出网白名单（白名单只配置了 IP / 网段条目，能否放行取决于实际解析地址）；建议在 配置 › 访问名单 中添加该主机名。`,
    savedToastBlocked: (name, host) =>
      `环境「${name}」已保存，但「${host}」属受限网段，任何白名单条目都无法放行`,
    savedToastNotAllowed: (name, host) =>
      `环境「${name}」已保存，但「${host}」未列入出网白名单，可到 配置 › 访问名单 添加`,
    savedToastNotListed: (name, host) =>
      `环境「${name}」已保存，但「${host}」能否放行取决于解析地址，建议到 配置 › 访问名单 添加主机名`,
  },
};

const en: EnvironmentsCopy = {
  title: 'Environments',
  create: 'New environment',
  loading: 'Loading environments',
  globalTitle: 'Global variables & headers',
  globalHint: 'Shared by every environment; same-name variables and headers in an environment win.',
  editGlobal: 'Edit global',
  globalVariables: 'Global variables',
  globalHeaders: 'Global headers',
  columns: {
    name: 'Environment',
    baseUrl: 'Base URL',
    variables: 'Variables',
    headers: 'Headers',
    functions: 'Functions',
    testAccounts: 'Test accounts',
    database: 'Database',
    actions: 'Actions',
  },
  defaultBadge: 'Default',
  setDefault: 'Set default',
  alreadyDefault: 'Default environment',
  edit: 'Edit',
  remove: 'Delete',
  none: '—',
  databaseNone: 'Not configured',
  databaseCount: (type, host) => `${type} · ${host}`,
  emptyTitle: 'No environments yet',
  emptyHint: 'Create one with a URL, variables, headers, functions, database credentials, and test accounts.',
  error: 'Failed to load environments',
  retry: 'Retry',
  saved: (name) => `Environment "${name}" saved`,
  created: (name) => `Environment "${name}" created`,
  deleted: (name) => `Environment "${name}" deleted`,
  globalSaved: 'Global variables and headers saved',
  defaultSet: (name) => `"${name}" is now the default environment`,
  removeTitle: (name) => `Delete environment "${name}"?`,
  removeMessage: 'This cannot be undone. Runs that used it are kept, but will no longer show its name.',
  removeConfirm: 'Delete',
  globalDialogTitle: 'Global variables & headers',
  envCreateTitle: 'New environment',
  envEditTitle: 'Edit environment',
  form: {
    name: 'Name',
    namePlaceholder: 'e.g. Staging',
    baseUrl: 'Base URL',
    baseUrlPlaceholder: 'https://api.example.com',
    isDefault: 'Set as default',
    skipTlsVerify: 'Skip TLS certificate verification',
    skipTlsVerifyTitle: 'Only needed for test environments with self-signed certificates',
    variables: 'Variables',
    variablesHint: '{{name}} in requests is replaced with these values.',
    headers: 'Headers',
    headersHint: 'Same-name headers: the environment wins over global.',
    functions: 'Functions',
    functionsHint: 'Only name and code are stored; the plugin using the environment executes them.',
    functionName: 'Name',
    functionDescription: 'Description',
    functionCode: 'Code',
    addVariable: 'Add variable',
    addHeader: 'Add header',
    addFunction: 'Add function',
    key: 'Key',
    value: 'Value',
    database: 'Database',
    databaseEnabled: 'Configure database connection',
    databaseType: 'Type',
    databaseHost: 'Host',
    databasePort: 'Port',
    databaseName: 'Database',
    databaseSchema: 'Schema',
    databaseSecret: 'Credential',
    databaseSecretHint: 'Pick a database credential from Credentials; username and password are never shown.',
    databaseSecretPlaceholder: 'Select a database credential',
    databaseSecretEmpty: 'No database credentials yet. Create one in Credentials first.',
    databaseSecretLegacy: 'Legacy key-value',
    databaseRequired: 'Select a database credential and fill in a valid host, port, and database name',
    databaseTest: 'Test connection',
    databaseTestIncomplete: 'Fill in the host, port, and database, and pick a credential to test the connection',
    databaseTestOk: (latencyMs) => `Connected · ${latencyMs} ms`,
    databaseTestReason: {
      unsupported: 'This database type is not supported (PostgreSQL and MySQL only)',
      driver_missing: 'The server is missing the MySQL driver (PyMySQL)',
      timeout: 'Timed out: check the host, port, and network reachability',
      dns: 'Hostname could not be resolved: check the spelling',
      connect: 'Could not connect: check the host and port',
      auth: 'Authentication failed: the username or password is wrong',
      error: 'Connection failed',
    },
    databaseTestDetailLead: (detail) => `Reason: ${detail}`,
    accounts: 'Test accounts',
    accountsHint: 'Test data for login and permission cases; AI generation and plugins pick them up per environment.',
    account: 'Account',
    password: 'Password',
    role: 'Role',
    addAccount: 'Add test account',
    save: 'Save',
    saving: 'Saving…',
    cancel: 'Cancel',
  },
  required: 'Required',
  outboundWarning: {
    openLead: 'Outbound allowlist notices:',
    targetBlocked: (host) =>
      `Host "${host}" is in a restricted range no allowlist entry can open; requests to it will always be rejected.`,
    targetNotAllowed: (host) =>
      `Host "${host}" is not in the project outbound allowlist, so requests using this environment will be rejected. Ask an admin to add it under Project › Config › Access List.`,
    targetNotListed: (host) =>
      `Host "${host}" is not listed directly in the outbound allowlist (it only carries IP/CIDR entries, so admission depends on resolved addresses). Consider adding the hostname under Project › Config › Access List.`,
    savedToastBlocked: (name, host) =>
      `Environment "${name}" saved, but "${host}" is in a restricted range no allowlist entry can open`,
    savedToastNotAllowed: (name, host) =>
      `Environment "${name}" saved, but "${host}" is not in the outbound allowlist. Add it under Project › Config › Access List`,
    savedToastNotListed: (name, host) =>
      `Environment "${name}" saved, but admission for "${host}" depends on resolved addresses. Consider adding the hostname under Project › Config › Access List`,
  },
};

const COPY: Record<Language, EnvironmentsCopy> = { zh, en };

export function environmentsCopy(language: Language): EnvironmentsCopy {
  return COPY[language] ?? COPY.zh;
}
