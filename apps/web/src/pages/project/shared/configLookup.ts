/**
 * 项目配置模块错误文案的表与查表（设计稿 §6.4、§7.0 的错误码总表）：零运行时依赖，apps/web/tests 在 node 里直接驱动；
 * 挑哪条文案（configErrorMessage）在 configErrors.ts，从这里取。
 *
 * 三组键：按码（byCode）、按字段（byField，`invalid_<field>`）、按远端码（remote，`remote_*`）；
 * 带 `data` 的码另有一层 special（按 `data` 里的字段出文案，如 `repo_url_invalid` 的 `reason`）。
 *
 * 码的出处：服务层 `project_config/service_base._MESSAGES`、出站 `git_refs.GIT_REMOTE_MESSAGES`、反向范围
 * `git_refs.RangeReversedError`（changes_range_reversed）、地址校验 `git_url.URL_INVALID_REASONS`、
 * 差异说明服务的 `change_doc_*`、成员校验 `identity/projects._resolve_member_identity`；后端新增码或原因时在这里同步补中英文案。
 */
import type { Language } from '../../../host/i18n';

export type ErrorData = Record<string, unknown> | undefined;
export type Message = (data: ErrorData) => string;

export interface ConfigErrorCopy {
  byCode: Record<string, string>;
  byField: Record<string, string>;
  remote: Record<string, string>;
  /**
   * `repo_url_invalid` 的 `data.reason`（§6.2），即后端 `git_url.URL_INVALID_REASONS` 的全部原因。
   * `path_not_allowed` / `unsupported_scheme` 只出现在密钥的 `invalid_origin` 上：密钥页按字段出通用文案
   * （M6 的验收口径），所以这里只登记原因，不为 `invalid_origin` 接 special。
   */
  urlReason: Record<string, string>;
  /** 带 `data` 的码：`retryAfter` / `status` / `location` / `field` / `reason` / `configRestored`。 */
  special: Record<string, Message>;
  forbidden: string;
  unauthorized: string;
  notFound: string;
  serverError: (status: number) => string;
  requestFailed: (status: number) => string;
  network: string;
}

/**
 * 表里自有键对应的值；表外的键与原型上的成员（`constructor` / `__proto__` / `toString` …）一样取不到。
 * 码来自服务端响应，用中括号直接查普通对象会把原型成员（函数或对象，不是文案）返回出去，页面渲染时抛错。
 * 不用 `Object.hasOwn`：Vite 6 的默认构建目标（Chrome 87 / Safari 14）里没有这个内置，构建工具不补内置。
 */
export function ownValue<T>(table: Readonly<Record<string, T>>, key: string): T | undefined {
  return Object.prototype.hasOwnProperty.call(table, key) ? table[key] : undefined;
}

const zh: ConfigErrorCopy = {
  byCode: {
    permission_denied: '没有权限执行该操作',
    project_not_found: '项目不存在或无权访问',
    project_archived: '项目已归档，恢复后才能修改',
    secret_not_found: '凭据不存在或不属于本项目',
    repo_not_found: '仓库不存在或不属于本项目',
    version_not_found: '版本不存在或不属于本项目',
    invalid_body: '请求格式不正确',
    repo_unsupported_url: '仅支持 HTTP(S) 仓库地址',
    repo_url_invalid: '仓库地址不合法',
    secret_origin_requires_value: '更换绑定地址需要重新输入令牌',
    secret_origin_mismatch: '凭据的绑定地址与仓库地址不一致',
    secret_name_conflict: '已有同名凭据',
    repo_url_conflict: '该仓库已关联',
    repo_name_conflict: '已有同名仓库',
    version_name_conflict: '已有同名版本',
    secret_in_use: '凭据正被仓库或环境引用，不能删除或更换绑定地址',
    repo_in_use: '进行中的版本锚定了此仓库的分支，新地址上不存在',
    repo_address_changed: '仓库地址刚被修改，请刷新后重试',
    version_state_conflict: '版本状态已变化，请刷新后重试',
    version_stale: '这个版本已被别人修改，请载入最新内容后再保存',
    sync_in_progress: '版本正在同步中',
    hook_repo_not_anchored: '这个仓库不是该版本的锚点',
    sync_result_discarded: '仓库刚被并发修改，这次同步结果没有写入，请重试',
    version_anchors_empty: '版本没有锚点，不能封版',
    version_anchors_unresolved: '有锚点的分支无法解析',
    version_lock_unresolved: '有锚点无法解析，不能封版',
    repo_limit_reached: '仓库数量已达上限（50）',
    secret_limit_reached: '凭据数量已达上限（100）',
    version_limit_reached: '版本数量已达上限（200）',
    project_config_invalid: '数据未通过校验',
    member_user_not_found: '有成员不是平台的在用用户，请将其移除后重新从候选列表中添加',
    member_user_disabled: '有成员已被停用，无法保留在项目中',
    secret_undecryptable: '凭据无法解密，请重新录入',
    repo_unlinked: '仓库已解除关联',
    changes_range_reversed: '目标提交在基准提交的历史里（分支被回退过），暂不支持反向比较',
    // 差异说明（对比详情下方那一块，POST …/changeset/doc）：没有可描述的变更 / 没配可用模型或不在项目可用范围 / 模型调用失败或输出不可用。
    change_doc_empty: '两个版本之间没有可描述的变更',
    change_doc_model_unavailable: '没有可用的模型，请联系管理员配置',
    change_doc_failed: '模型调用失败或没有返回可用的内容，请稍后重试',
    agent_runner_unavailable: 'AI 运行时尚未就绪，请稍后重试',
    secret_key_unavailable: '主密钥不可用，请联系管理员',
    project_config_unavailable: '配置存储暂不可用，请稍后重试',
    project_delete_failed: '项目删除未完成，数据没有变化，请稍后重试',
    environment_not_found: '环境不存在或不属于本项目',
    environment_name_conflict: '已有同名环境',
    environment_limit_reached: '环境数量已达上限（50）',
    environment_secret_unavailable: '环境引用的数据库凭据不可用，请到凭据配置检查',
    invalid_base_url: 'Base URL 不合法，必须以 http:// 或 https:// 开头',
    invalid_variables: '变量配置不合法：键必填且不能重复',
    invalid_headers: '请求头配置不合法：名称与值必填，且不能重复',
    invalid_functions: '函数配置不合法：名称必填且不能重复',
    invalid_database: '数据库配置不合法，请检查连接信息与数据库凭证',
    invalid_test_accounts: '测试账号不合法：账号必填，每环境最多 20 个，长度不超限',
    // 概览布局：旧缓存页面按旧口径（v1）保存，而已存的是 v2 布局（写回会写坏坐标）。
    layout_version_conflict: '布局已按新版保存，请刷新页面后重新编辑',
    // 概览卡片集合（项目级共享文档，PUT …/overview/cards）：形状不合法 / 乐观锁冲突（别人刚改过）。
    invalid_cards: '概览卡片集合不合法',
    cards_version_conflict: '卡片集合刚被其他管理员修改，请刷新后重试',
    // 概览指标：图表卡绑定的指标目录 / 取数（docs/项目配置规范.md §11）。
    invalid_metric: '指标标识不合法',
    invalid_version_id: '版本标识不合法',
    metric_not_found: '指标不存在或当前项目不可用',
    metric_data_invalid: '指标数据格式不正确（插件返回的载荷未通过校验）',
  },
  byField: {
    invalid_name: '名称必填，且不超过 64 个字符',
    invalid_description: '描述不超过 200 个字符',
    invalid_note: '备注不超过 200 个字符',
    invalid_origin: '绑定地址格式不正确，例如 https://gitlab.example.com',
    invalid_url: '仓库地址不合法',
    invalid_username: '用户名不超过 128 个字符，且不能包含冒号',
    invalid_secret: '密码或令牌长度需在 1 到 8192 个字符之间',
    invalid_expires_on: '有效期必须是真实存在的日期（YYYY-MM-DD）',
    invalid_ref: '分支名不合法',
    invalid_secret_id: '所选密钥不合法',
    invalid_anchors: '锚点不合法：同一仓库在一个版本里只能出现一次',
    invalid_anchor_sha: '锚点的提交必须是 40 位小写十六进制',
    invalid_rev: '修订号必须是不小于 0 的整数',
    invalid_base: '起始版本与目标版本不能相同',
    invalid_lang: '语言只能是中文或英文',
    invalid_kind: '凭据类型只能是令牌（token）、键值对（kv）或数据库凭证（database）',
    invalid_items: '条目不合法：1–50 条，键必填且不重复，值必填且不超限，编辑时至少改动一处',
    // POST …/repos/commits 的分页参数（offset 0–950、limit 1–100、offset + limit ≤ 1000）不是整数或越界。
    invalid_commit_page: '提交列表的分页参数不合法',
    invalid_insecure_skip_verify: '跳过 TLS 证书校验只能是布尔值',
  },
  remote: {
    remote_unreachable: '远端不可达或响应超时',
    remote_tls_error: '证书校验失败：自签或企业 CA 需配置信任',
    remote_auth_required: '远端要求认证，请配置凭据',
    remote_auth_failed: '认证失败，请检查用户名与令牌',
    remote_forbidden: '远端拒绝访问（403），请检查令牌权限',
    remote_rate_limited: '请求过于频繁',
    remote_not_found: '远端返回 404：仓库不存在，或令牌无权访问',
    remote_client_error: '远端返回错误响应',
    remote_server_error: '远端服务异常',
    remote_redirect_rejected: '远端要求重定向，已拒绝',
    remote_protocol_error: '远端响应不是有效的 Git 协议',
    remote_too_large: '远端分支列表超过上限',
    remote_host_blocked: '平台不允许访问该主机',
    remote_ref_missing: '分支在远端不存在',
    // 锚点显式指定的提交在远端没有（取到了通告但里面没有它，或远端拒绝这次 want）。
    remote_commit_missing: '远端没有这个提交',
    remote_auth_suspended: '该主机认证失败次数过多，访问已暂停',
    remote_busy: '出站解析排队已满，请稍后重试',
    // 明文 http 上带了凭据，零出站（部署级开关才放开；原因恒为 plaintext_credentials，不另设 special）。
    remote_insecure_transport: '明文 HTTP 不发送凭据，请改用 HTTPS，或由管理员显式开启',
  },
  urlReason: {
    userinfo: '含用户名或密码',
    query: '含查询参数',
    fragment: '含 # 片段',
    control_chars: '含控制字符或空白',
    non_ascii: '含非 ASCII 字符',
    backslash: '含反斜杠',
    percent: '含 %',
    dot_segment: '含 . 或 .. 路径段',
    double_slash: '含连续斜杠',
    empty_path: '缺少仓库路径',
    bad_host: '主机名不合法',
    bad_port: '端口须在 1 到 65535 之间',
    too_long: '超过 2048 个字符',
    empty_name: '无法推导仓库名，请填写名称',
    path_not_allowed: '只能包含协议、主机与端口',
    unsupported_scheme: '仅支持 HTTP(S)',
  },
  special: {
    repo_url_invalid: (data) => {
      const code = typeof data?.reason === 'string' ? data.reason : '';
      const reason = code ? ownValue(zh.urlReason, code) ?? code : '';
      return reason ? `仓库地址不合法（${reason}）` : '仓库地址不合法';
    },
    secret_not_found: (data) =>
      data?.field === 'secretId' ? '所选凭据不存在或不属于本项目' : '凭据不存在或不属于本项目',
    repo_not_found: (data) =>
      data?.field === 'anchors' ? '锚点里有仓库不存在或不属于本项目' : '仓库不存在或不属于本项目',
    remote_rate_limited: (data) => {
      const retryAfter = typeof data?.retryAfter === 'number' ? data.retryAfter : 60;
      return `请求过于频繁，${retryAfter} 秒后重试`;
    },
    remote_client_error: (data) =>
      typeof data?.status === 'number' ? `远端返回 ${data.status}` : '远端返回错误响应',
    remote_server_error: (data) =>
      typeof data?.status === 'number' ? `远端服务异常（${data.status}）` : '远端服务异常',
    remote_redirect_rejected: (data) =>
      typeof data?.location === 'string'
        ? `远端要求重定向到 ${data.location}，已拒绝`
        : '远端要求重定向，已拒绝',
    remote_host_blocked: (data) =>
      data?.reason === 'allowlist_invalid'
        ? '出站白名单没有有效主机，已全部拒绝，请联系管理员'
        : '平台不允许访问该主机',
    project_delete_failed: (data) =>
      data?.configRestored === false
        ? '项目删除未完成，且该项目的版本、仓库、密钥未能恢复，请联系管理员'
        : '项目删除未完成，数据没有变化，请稍后重试',
  },
  forbidden: '没有权限执行该操作',
  unauthorized: '登录状态已失效，请重新登录',
  notFound: '目标不存在',
  serverError: (status) => `服务端异常（${status}），请稍后重试`,
  requestFailed: (status) => `请求失败（${status}）`,
  network: '请求失败，请检查网络后重试',
};

const en: ConfigErrorCopy = {
  byCode: {
    permission_denied: "You don't have permission to do this",
    project_not_found: 'Project not found or no access',
    project_archived: 'Project is archived. Restore it to make changes',
    secret_not_found: 'Credential not found in this project',
    repo_not_found: 'Repository not found in this project',
    version_not_found: 'Version not found in this project',
    invalid_body: 'Malformed request',
    repo_unsupported_url: 'Only HTTP(S) repository URLs are supported',
    repo_url_invalid: 'Invalid repository URL',
    secret_origin_requires_value: 'Enter the token again to change the origin',
    secret_origin_mismatch: "The credential's origin doesn't match the repository URL",
    secret_name_conflict: 'A credential with this name already exists',
    repo_url_conflict: 'This repository is already linked',
    repo_name_conflict: 'A repository with this name already exists',
    version_name_conflict: 'A version with this name already exists',
    secret_in_use:
      'Credential is referenced by repositories or environments: it cannot be deleted and its origin cannot change',
    repo_in_use: "An active version anchors a branch that doesn't exist at the new address",
    repo_address_changed: 'The repository address was just changed. Refresh and try again.',
    version_state_conflict: "The version's state has changed. Refresh and try again",
    version_stale: 'This version was changed by someone else. Load the latest content before saving',
    sync_in_progress: 'This version is already syncing',
    hook_repo_not_anchored: "This repository isn't an anchor of the version",
    sync_result_discarded: 'The repository was just changed; this sync result was not written. Try again.',
    version_anchors_empty: 'The version has no anchors and cannot be frozen',
    version_anchors_unresolved: "Some anchors couldn't be resolved",
    version_lock_unresolved: "Some anchors couldn't be resolved, so the version can't be frozen",
    repo_limit_reached: 'Repository limit reached (50)',
    secret_limit_reached: 'Credential limit reached (100)',
    version_limit_reached: 'Version limit reached (200)',
    project_config_invalid: 'The data failed validation',
    member_user_not_found:
      'A member is not an active platform user. Remove them and add them again from the list.',
    member_user_disabled: 'A member has been disabled and can no longer stay in this project.',
    secret_undecryptable: "Credential can't be decrypted. Enter it again",
    repo_unlinked: 'Repository unlinked',
    changes_range_reversed:
      "The target commit is in the baseline commit's history (the branch was rolled back); reverse comparison isn't supported yet",
    change_doc_empty: "There's nothing to describe between the two versions",
    change_doc_model_unavailable: 'No model is available. Ask an administrator to configure one',
    change_doc_failed: "The model call failed or returned nothing usable. Try again later",
    agent_runner_unavailable: "The AI runtime isn't ready yet. Try again later",
    secret_key_unavailable: 'Master key unavailable. Contact an administrator',
    project_config_unavailable: 'Configuration storage is unavailable. Try again later',
    project_delete_failed: 'Project deletion did not complete. Nothing was changed. Try again later',
    environment_not_found: 'Environment not found in this project',
    environment_name_conflict: 'An environment with this name already exists',
    environment_limit_reached: 'Environment limit reached (50)',
    environment_secret_unavailable:
      'The database credential referenced by this environment is unavailable. Check Credentials',
    invalid_base_url: 'Invalid Base URL: it must start with http:// or https://',
    invalid_variables: 'Invalid variables: keys are required and must be unique',
    invalid_headers: 'Invalid headers: names and values are required and must be unique',
    invalid_functions: 'Invalid functions: names are required and must be unique',
    invalid_database: 'Invalid database configuration. Check the connection and database credential',
    invalid_test_accounts: 'Invalid test accounts: account is required, at most 20 per environment, within length limits',
    layout_version_conflict: 'This layout was saved by a newer version of the page. Refresh and edit it again.',
    invalid_cards: 'Invalid overview card set',
    cards_version_conflict: 'The card set was just changed by another admin. Refresh and try again.',
    invalid_metric: 'Invalid metric key',
    invalid_version_id: 'Invalid version id',
    metric_not_found: 'Metric not found or unavailable in this project',
    metric_data_invalid: 'Invalid metric data (the plugin payload failed validation)',
  },
  byField: {
    invalid_name: 'Name is required and must be at most 64 characters',
    invalid_description: 'Description must be at most 200 characters',
    invalid_note: 'Note must be at most 200 characters',
    invalid_origin: 'Invalid origin, e.g. https://gitlab.example.com',
    invalid_url: 'Invalid repository URL',
    invalid_username: 'Username must be at most 128 characters and cannot contain a colon',
    invalid_secret: 'The password or token must be between 1 and 8192 characters',
    invalid_expires_on: 'Expiry must be a real calendar date (YYYY-MM-DD)',
    invalid_ref: 'Invalid branch name',
    invalid_secret_id: "The selected secret isn't valid",
    invalid_anchors: 'Invalid anchors: a repository can appear only once in a version',
    invalid_anchor_sha: "The anchor commit must be 40 lowercase hex characters",
    invalid_rev: 'The revision must be an integer of at least 0',
    invalid_base: 'The starting version and the target version must be different',
    invalid_lang: 'Language must be Chinese or English',
    invalid_kind: 'Kind must be token, key-value, or database',
    invalid_items:
      'Invalid entries: 1–50 entries, keys are required and unique, values are required and within limits, and at least one change when editing',
    invalid_commit_page: 'Invalid paging parameters for the commit list',
    invalid_insecure_skip_verify: 'Skip TLS certificate verification must be a boolean',
  },
  remote: {
    remote_unreachable: 'Remote is unreachable or timed out',
    remote_tls_error: 'Certificate verification failed: self-signed or enterprise CAs must be trusted',
    remote_auth_required: 'Remote requires authentication. Configure a credential',
    remote_auth_failed: 'Authentication failed. Check the username and token',
    remote_forbidden: 'Remote denied access (403). Check the token scopes',
    remote_rate_limited: 'Too many requests',
    remote_not_found: 'Remote returned 404: repository not found, or the token has no access to it',
    remote_client_error: 'Remote returned an error response',
    remote_server_error: 'Remote server error',
    remote_redirect_rejected: 'Remote asked to redirect; refused',
    remote_protocol_error: "Remote response isn't a valid Git protocol response",
    remote_too_large: 'Remote branch list exceeds the size limit',
    remote_host_blocked: 'Access to this host is not allowed',
    remote_ref_missing: "The branch doesn't exist on the remote",
    remote_commit_missing: 'The remote has no such commit',
    remote_auth_suspended: 'Too many authentication failures on this host; access is paused',
    remote_busy: 'Outbound resolution is busy. Try again shortly',
    remote_insecure_transport: "Plain HTTP doesn't send credentials. Use HTTPS, or have an administrator explicitly allow it",
  },
  urlReason: {
    userinfo: 'contains a username or password',
    query: 'contains a query string',
    fragment: 'contains a # fragment',
    control_chars: 'contains control characters or whitespace',
    non_ascii: 'contains non-ASCII characters',
    backslash: 'contains a backslash',
    percent: 'contains %',
    dot_segment: 'contains . or .. path segments',
    double_slash: 'contains double slashes',
    empty_path: 'missing repository path',
    bad_host: 'invalid host name',
    bad_port: 'port must be between 1 and 65535',
    too_long: 'exceeds 2048 characters',
    empty_name: "name can't be derived from the URL, enter one",
    path_not_allowed: 'must contain only a scheme, host and port',
    unsupported_scheme: 'only HTTP(S) is supported',
  },
  special: {
    repo_url_invalid: (data) => {
      const code = typeof data?.reason === 'string' ? data.reason : '';
      const reason = code ? ownValue(en.urlReason, code) ?? code : '';
      return reason ? `Invalid repository URL (${reason})` : 'Invalid repository URL';
    },
    secret_not_found: (data) =>
      data?.field === 'secretId' ? "The selected credential isn't in this project" : 'Credential not found in this project',
    repo_not_found: (data) =>
      data?.field === 'anchors' ? "An anchored repository isn't in this project" : 'Repository not found in this project',
    remote_rate_limited: (data) => {
      const retryAfter = typeof data?.retryAfter === 'number' ? data.retryAfter : 60;
      return `Too many requests. Retry after ${retryAfter}s`;
    },
    remote_client_error: (data) =>
      typeof data?.status === 'number' ? `Remote returned ${data.status}` : 'Remote returned an error response',
    remote_server_error: (data) =>
      typeof data?.status === 'number' ? `Remote server error (${data.status})` : 'Remote server error',
    remote_redirect_rejected: (data) =>
      typeof data?.location === 'string'
        ? `Remote asked to redirect to ${data.location}; refused`
        : 'Remote asked to redirect; refused',
    remote_host_blocked: (data) =>
      data?.reason === 'allowlist_invalid'
        ? 'Outbound allowlist has no valid host: every host is refused. Contact an administrator'
        : 'Access to this host is not allowed',
    project_delete_failed: (data) =>
      data?.configRestored === false
        ? 'Project deletion did not complete, and its versions, repositories, and secrets could not be restored. Contact an administrator'
        : 'Project deletion did not complete. Nothing was changed. Try again later',
  },
  forbidden: "You don't have permission to do this",
  unauthorized: 'Your session has expired. Sign in again',
  notFound: 'Not found',
  serverError: (status) => `Server error (${status}). Try again later`,
  requestFailed: (status) => `Request failed (${status})`,
  network: 'Request failed. Check your connection and try again',
};

const COPY: Record<Language, ConfigErrorCopy> = { zh, en };

/** 当前语言的文案表。 */
export function configErrorCopy(language: Language): ConfigErrorCopy {
  return COPY[language] ?? COPY.zh;
}

const INVALID_PREFIX = 'invalid_';

/** 已知码的本地文案：按码 → 按 `invalid_<field>` 字段 → 按远端码；都没有时返回 undefined，由调用方回退服务端 message。 */
export function localMessage(copy: ConfigErrorCopy, code: string): string | undefined {
  return (
    ownValue(copy.byCode, code) ??
    (code.startsWith(INVALID_PREFIX) ? ownValue(copy.byField, code) : undefined) ??
    ownValue(copy.remote, code)
  );
}
