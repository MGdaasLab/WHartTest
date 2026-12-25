/**
 * 项目配置模块（密钥 / 代码仓库 / 版本控制）的 wire 类型，与设计稿 §2 一一对应。
 *
 * 约定（§7.0）：camelCase；时间 = ISO 8601（`2026-11-25T15:55:35.932858+00:00`），日期 = `YYYY-MM-DD`；
 * 数组 / 对象 / 布尔永不出现在「缺省」状态——空数组给 `[]`，可空给 `null`，可清空的文本给 `""`。
 */

export type VersionStatus = 'active' | 'locked' | 'released' | 'archived';
export type SyncStatus = 'ok' | 'failed';
export type ExpireState = 'none' | 'ok' | 'soon' | 'expired';

/** 密钥与仓库共用的审计字段。 */
export interface Audit {
  createdBy: string;
  createdByName: string;
  createdAt: string;
  updatedBy: string;
  updatedByName: string;
  updatedAt: string;
}

/**
 * 错误载体：行内错误（`syncError` / 逐行结果 / `data.unresolved[]`）与接口错误共用同一形状。
 * `data` 是结构化补充，只在少数码上出现（§6.4、§6.2）：远端码带 `retryAfter` / `status` / `location`，
 * 行内 `repo_url_invalid` 带 `field` / `reason`；其余码没有这个键。
 */
export interface ConfigError {
  code: string;
  message: string;
  data?: Record<string, unknown>;
}

// ---- 密钥（§2.1）----

/**
 * 三类密文：`token` 供代码仓库出站，`kv` 是若干「键 / 值」条目（只做存取，底座不消费；
 * 环境里旧的数据库账号密码引用仍兼容它），`database` 是数据库登录凭证（用户名 + 密码，供环境数据库配置直接选择）。
 */
export type SecretKind = 'token' | 'kv' | 'database';

/** 三类密文共有的部分；按 `kind` 收窄到 `TokenSecret` / `KvSecret` / `DatabaseSecret`。 */
interface SecretBase extends Audit {
  id: string;
  name: string;
  kind: SecretKind;
  description: string;
  /** 密文的 kid 等于当前主密钥的 kid。 */
  decryptable: boolean;
  /** 只有键名。键值对类解不开密文时为 null；令牌 / 数据库凭证恒为 []。 */
  keys: string[] | null;
  /** 条目数；令牌 / 数据库凭证为 null。 */
  itemCount: number | null;
}

/** 令牌：用户名 + 令牌，绑定仓库地址。 */
export interface TokenSecret extends SecretBase {
  kind: 'token';
  /** `scheme://主机[:端口]`；令牌只会被发往与它三元组完全相同的仓库地址。 */
  origin: string;
  username: string;
  expiresOn: string | null;
  /** 服务端派生，不落库。 */
  expireState: ExpireState;
  daysLeft: number | null;
  keys: string[];
  itemCount: null;
  /** 被引用：引用它的仓库。 */
  referencedBy: { repoId: string; repoName: string }[];
}

/** 键值对：令牌专用字段恒为 null。 */
export interface KvSecret extends SecretBase {
  kind: 'kv';
  origin: null;
  username: null;
  expiresOn: null;
  expireState: 'none';
  daysLeft: null;
  referencedBy: { repoId: string; repoName: string }[];
}

/** 数据库凭证：用户名可见、密码只写不读；被引用时 `referencedBy` 是环境名列表。 */
export interface DatabaseSecret extends SecretBase {
  kind: 'database';
  origin: null;
  username: string;
  expiresOn: null;
  expireState: 'none';
  daysLeft: null;
  keys: [];
  itemCount: null;
  referencedBy: string[];
}

export type Secret = TokenSecret | KvSecret | DatabaseSecret;

/** 新建 / 编辑数据库凭证的请求体：密码字段名沿用 `secret`（操作日志的键名脱敏双保险）；编辑留空 = 保留原值。 */
export interface DatabaseSecretInput {
  name: string;
  kind?: 'database';
  username: string;
  secret?: string | null;
}

/** 新建 / 编辑数据库凭证的编辑请求体（部分合并）。 */
export interface DatabaseSecretUpdateInput {
  name?: string;
  kind?: 'database';
  username?: string;
  secret?: string | null;
}

/** 新建 / 编辑令牌的请求体；编辑是部分合并，`secret` 缺省或 `""` = 保留原值，`null` → 400。 */
export interface TokenSecretInput {
  name: string;
  description?: string;
  origin: string;
  username?: string;
  secret?: string | null;
  expiresOn?: string | null;
}

/** 新建 / 编辑键值对时的一条条目（值只写不读）。 */
export interface KvItemInput {
  key: string;
  value: string;
}

/** 新建键值对的请求体：`items` 1–50 条，键在密文内唯一。 */
export interface KvCreateInput {
  name: string;
  kind: 'kv';
  items: KvItemInput[];
}

/** 编辑键值对的请求体：`items` 是新增或覆盖的条目，`removeKeys` 是要删除的键；同一个键不能既在 `items` 又在 `removeKeys`，至少给一样。 */
export interface KvUpdateInput {
  name?: string;
  items?: KvItemInput[];
  removeKeys?: string[];
}

/** 新建密钥的请求体（三类之一；`kind` 缺省即令牌）。 */
export type SecretInput = TokenSecretInput | KvCreateInput | DatabaseSecretInput;
/** 编辑密钥的请求体（三类之一；类别由路径 id 决定）。 */
export type SecretUpdateInput = TokenSecretInput | KvUpdateInput | DatabaseSecretUpdateInput;

// ---- 环境 ----

/** 一条环境变量或请求头；同名覆盖顺序由服务端在运行时解析（环境覆盖全局，请求头大小写不敏感）。 */
export interface EnvironmentEntry {
  key: string;
  value: string;
}

/** 环境函数：底座只存名称、说明与代码，执行由依赖环境的插件负责。 */
export interface EnvironmentFunction {
  name: string;
  description: string;
  code: string;
}

export type DatabaseType = 'postgresql' | 'mysql' | 'oracle' | 'sqlserver';

/**
 * 环境测试账号：有意明文维护的低敏感测试凭据（登录 / 权限类用例的测试数据），
 * 不走凭据配置；AI 生成与插件执行按环境取用。
 */
export interface EnvironmentTestAccount {
  account: string;
  password: string;
  role: string;
}

/**
 * 数据库连接：账号密码不在这里，只引用一个数据库凭证（`sdb-`，服务端取用户名与密码）；
 * 旧环境仍可能引用键值对密钥（`skv-`），此时另带取值的键名（默认 username / password）。
 * `secretName` / `hasSecret` 是服务端派生的展示字段。
 */
export interface EnvironmentDatabase {
  type: DatabaseType;
  host: string;
  port: number;
  database: string;
  schema: string;
  secretId: string;
  secretName: string;
  /** 仅旧键值对引用有值。 */
  usernameKey?: string;
  passwordKey?: string;
  hasSecret: boolean;
}

/**
 * 环境出网白名单提示（配置时判定，不联网）：运行时守卫在真正发送请求时按解析地址放行，
 * 这里的判定是它的静态镜像（`wharttest_plugin_sdk.outbound.preflight_url`）。
 * - `target_blocked`：主机是受限网段字面量，任何白名单条目都放不开；
 * - `target_not_allowed`：主机名不在白名单且白名单无 IP / 网段条目，调用必然被拒；
 * - `target_not_listed`：主机名不在白名单但白名单含 IP / 网段条目，能否放行取决于实际解析地址。
 */
export interface OutboundWarning {
  code: 'target_blocked' | 'target_not_allowed' | 'target_not_listed';
  host: string;
}

export interface Environment extends Audit {
  id: string;
  name: string;
  baseUrl: string;
  isDefault: boolean;
  variables: EnvironmentEntry[];
  headers: EnvironmentEntry[];
  functions: EnvironmentFunction[];
  database: EnvironmentDatabase | null;
  testAccounts: EnvironmentTestAccount[];
  /** 跳过 TLS 证书校验：接口调试 / 批量执行 / URL 导入随环境统一取用。 */
  insecureSkipVerify: boolean;
  outboundWarnings?: OutboundWarning[];
}

export interface EnvironmentGlobal {
  variables: EnvironmentEntry[];
  headers: EnvironmentEntry[];
  updatedBy: string;
  updatedByName: string;
  updatedAt: string;
}

export interface EnvironmentList {
  items: Environment[];
  total: number;
  global: EnvironmentGlobal;
}

/** 新建 / 编辑环境的请求体（编辑是部分合并；`database: null` 表示不配置数据库）。 */
export interface EnvironmentInput {
  name?: string;
  baseUrl?: string;
  isDefault?: boolean;
  variables?: EnvironmentEntry[];
  headers?: EnvironmentEntry[];
  functions?: EnvironmentFunction[];
  database?: Omit<EnvironmentDatabase, 'secretName' | 'hasSecret'> | null;
  testAccounts?: EnvironmentTestAccount[];
  insecureSkipVerify?: boolean;
}

/** 数据库「测试连接」的失败档位（服务端 db_probe 的 reason；200 返回，失败是结论不是业务错误）。 */
export type DatabaseProbeReason =
  | 'unsupported'
  | 'driver_missing'
  | 'timeout'
  | 'dns'
  | 'connect'
  | 'auth'
  | 'error';

/**
 * 「测试连接」的探测结论：服务端按环境数据库配置真实连接一次（`POST …/environments/database/test`）。
 * 失败时 `reason` 给档位、`detail` 是驱动原文（只在兜底档展示）；引用的凭据不可用走 409 业务错误。
 */
export interface DatabaseProbeResult {
  ok: boolean;
  latencyMs: number | null;
  reason: DatabaseProbeReason | null;
  detail: string | null;
}


export interface EnvironmentGlobalInput {
  variables?: EnvironmentEntry[];
  headers?: EnvironmentEntry[];
}

// ---- 代码仓库（§2.2）----

export interface Repo extends Audit {
  id: string;
  /** 规范化后的存储值。 */
  url: string;
  name: string;
  description: string;
  credential: { id: string; name: string; username: string } | null;
  syncStatus: SyncStatus;
  /** 仅 failed 时有值。 */
  syncError: ConfigError | null;
  /** 最近一次成功解析的时间；同步失败保留上次成功值（仓库页不展示，概览卡用）。 */
  syncedAt: string | null;
  /** 派生：含全部状态的版本，按版本排序。 */
  anchoredBy: { versionId: string; versionName: string; status: VersionStatus }[];
}

/** 关联 / 编辑仓库的请求体（部分合并）；`secretId: null` = 不使用凭据。 */
export interface RepoInput {
  url?: string;
  name?: string;
  description?: string;
  secretId?: string | null;
}

// ---- 版本 × 仓库的 Webhook（§5「Webhook 同步」）----

/** `POST /versions/{id}/hooks/{repo_id}` 响应里的 `hook`：`url` 是站内根相对路径，客户端按自己的访问源拼成完整地址。 */
export interface VersionHook {
  enabled: boolean;
  url: string;
  createdAt: string;
}

/** 开启 / 重新生成 Webhook 的响应：`secret` 是明文令牌，只在这一个响应里出现一次（库里只存 SHA-256）。 */
export interface VersionHookResult {
  hook: VersionHook;
  secret: string;
}

// ---- 版本（§2.3）----

export interface Anchor {
  /** 仓库解除关联后，非进行中版本的锚点为 null。 */
  repoId: string | null;
  repoName: string;
  repoUrl: string;
  /** 完整引用名 `refs/heads/<x>` 或 `refs/tags/<y>`。 */
  ref: string;
  /** 完整提交 SHA。 */
  sha: string;
  /** 这个「版本 × 仓库」的 Webhook 是否开启；后端只在进行中版本的锚点里给。 */
  hookEnabled?: boolean;
  /** Webhook 通知地址（站内根相对路径）；没开为 null。 */
  hookUrl?: string | null;
}

/**
 * 版本不继承 Audit：版本表没有 updated_by / updated_by_name，只记 lockedByName（§2.3）。
 * 未发生的时间戳为 null，`lockedByName` 为 `""`。
 */
export interface Version {
  createdBy: string;
  createdByName: string;
  createdAt: string;
  updatedAt: string;
  id: string;
  name: string;
  note: string;
  status: VersionStatus;
  anchors: Anchor[];
  lockedAt: string | null;
  lockedByName: string;
  releasedAt: string | null;
  archivedAt: string | null;
  /** 修订号：每次写该行 + 1。编辑保存原样带回（`VersionInput.rev`），服务端据此拒绝覆盖别人刚保存的内容（409 `version_stale`）。 */
  rev: number;
}

/**
 * 新建 / 编辑版本的请求体（部分合并；只有带 `anchors` 才实时解析）。
 * 锚点每项可带可选 `sha`（40 位小写十六进制）：显式指定锚定的提交（下拉里选的），不带 = 取引用的最新提交；
 * 服务端确认远端有这个提交（没有 → 400 `version_anchors_unresolved`，行内 `remote_commit_missing`）。
 * 编辑带 `rev`（打开编辑那一刻版本项里的修订号）：与库里当前的不一致 → 409 `version_stale`，不会覆盖别人的保存；不带照旧最后写入者胜。
 */
export interface VersionInput {
  name?: string;
  note?: string;
  anchors?: { repoId: string; ref: string; sha?: string }[];
  rev?: number;
}

// ---- 逐行结果（§7.0）----

/** `POST /versions/{id}/anchors` 与 `data.unresolved[]` 的行：`ok` 为真当且仅当 `error` 为 null 且 `sha` 非空。 */
export interface AnchorRow {
  repoId: string | null;
  repoName: string;
  ref: string;
  sha: string | null;
  ok: boolean;
  error: ConfigError | null;
}

/** 版本级同步（`POST /versions/{id}/sync`）的逐行结果：版本每个锚点一行（仓库已解除关联时 `repoId` 为 null）。 */
export interface VersionSyncRow {
  repoId: string | null;
  repoName: string;
  ref: string;
  /** 同步前的锚点提交。 */
  previousSha: string | null;
  /** 同步后的锚点提交；有行内错误时不动。 */
  sha: string | null;
  /** 锚点被这次同步前移。 */
  moved: boolean;
  /** 行内失败（解析失败等不算请求失败，请求仍是 200）。 */
  error: ConfigError | null;
}

/** 版本级同步的响应：`failed` 是带行内错误的行数；解析失败不失败整个请求。 */
export interface VersionSyncResult {
  item: Version;
  results: VersionSyncRow[];
  failed: number;
}

/** `POST /repos/refs` 建议里的一个引用在远端的当前提交（附注标签取剥离后的提交）；`ref` 是完整引用名。 */
export interface RefCommit {
  ref: string;
  sha: string;
}

/** `POST /repos/commits` 的请求体：`ref` 是短名或完整名（同名分支与标签并存时取分支）；`offset` / `limit` 缺省 0 / 50。 */
export interface RepoCommitsInput {
  repoId: string;
  ref: string;
  offset?: number;
  limit?: number;
  /** 穿透一次组合冷却（给「重试」用）。 */
  refresh?: boolean;
}

/** `POST /repos/commits` 的一页（新建 / 编辑弹窗的「锚点」下拉取数）：`items` 新到旧，`nextOffset` 为 null 表示后面没有了（历史取尽或到浅克隆边界）。 */
export interface CommitPage {
  repoId: string;
  /** 回显解析出的完整引用名。 */
  ref: string;
  /** 该引用此刻的顶端提交。 */
  tipSha: string;
  items: CommitPageItem[];
  nextOffset: number | null;
}

/** 提交清单里的一条（与变更集不同，只有标题与作者；时间是 epoch 秒）。 */
export interface CommitPageItem {
  sha: string;
  summary: string;
  authorName: string;
  authorTime: number;
}

/**
 * `POST /repos/refs` 的行：另带远端 HEAD 所指分支、HEAD、分支 / 标签建议（各最多 500 条）与每个建议引用的当前提交。
 * `defaultBranch` / `headSha` 是 HEAD 所指分支的短名与顶端提交（HEAD 不指向分支、空仓库或分支不在通告里时为 null），
 * 版本弹窗新建行拿它当默认引用。
 */
export interface RefsRow extends AnchorRow {
  defaultBranch: string | null;
  headSha: string | null;
  branches: string[];
  tags: string[];
  truncated: boolean;
  /** 与 `branches` / `tags` 一一对应、同上限；行不可达时为空。行的 `sha` 是默认分支的，别的引用从这里取。 */
  commits: RefCommit[];
}

/** 列表接口：不分页，`total === items.length`。 */
export interface ListResponse<T> {
  items: T[];
  total: number;
}

// ---- 项目概览（`docs/PROJECT-CONFIG.md` §11）----

/** 卡片在自由网格里的矩形：`x` / `y` 是格子坐标（0 起），`w` / `h` 是跨格数。 */
export interface CardRect {
  x: number;
  y: number;
  w: number;
  h: number;
}

/**
 * 概览的布局模型：`items` 是可见卡片（自由网格里的位置与大小），`hidden` 是隐藏的卡片 id。
 * 卡片 id 由客户端定（底座卡 `versions` / `repos` / `changes`，插件卡用贡献的 `id`），服务端不解释。
 * 画布列数由前端按窗口宽度决定（标准画布 12 列、窄屏 2 / 1 列只影响显示），保存的是 12 列画布上的格子坐标。
 * `v` 是布局模型版本：当前 2（12 列方形格）；没有 `v` 的存档是旧版 3 列 / 240px 行高，读取时按比例放大。
 * `charts` 只属于 v2：图表卡的样式按 id 对应 `items` / `hidden` 里的卡片。
 */
export type OverviewChartType =
  | 'stat'
  | 'line'
  | 'area'
  | 'column'
  | 'bar'
  | 'pie'
  | 'donut'
  | 'scatter'
  | 'radar'
  | 'gauge'
  | 'progress';

export type OverviewChartVariant =
  | 'stat-basic'
  | 'line-basic'
  | 'line-smooth'
  | 'line-square'
  | 'line-filled'
  | 'area-basic'
  | 'area-gradient'
  | 'area-percent'
  | 'area-stack'
  | 'column-basic'
  | 'column-background'
  | 'column-value'
  | 'column-stack'
  | 'bar-basic'
  | 'bar-background'
  | 'bar-shadow'
  | 'bar-spacing'
  | 'pie-basic'
  | 'pie-label'
  | 'pie-quarter'
  | 'pie-pattern'
  | 'donut-basic'
  | 'donut-thick'
  | 'donut-half'
  | 'donut-label'
  | 'scatter-basic'
  | 'scatter-bubble'
  | 'scatter-soft'
  | 'scatter-grid'
  | 'radar-basic'
  | 'radar-points'
  | 'radar-filled'
  | 'radar-smooth'
  | 'gauge-basic'
  | 'gauge-segment'
  | 'gauge-gradient'
  | 'gauge-thick'
  | 'progress-bar'
  | 'progress-ring'
  | 'progress-area'
  | 'progress-column';

/** 指标的数据格式：决定可选的图表类型（前端插件契约 §9.3）。 */
export type OverviewMetricFormat = 'number' | 'series' | 'distribution';

/** 一条指标（系统或插件）的目录项；`key` 是稳定标识 `system:<id>` / `plugin:<pluginId>:<id>`。
 *  `charts` 可选：该指标声明的适配图表（前端插件契约 §9.1），缺省按 `format` 的默认集合。 */
export interface OverviewMetricMeta {
  key: string;
  format: OverviewMetricFormat;
  name: string;
  nameEn?: string;
  charts?: OverviewChartType[];
}

/** 指标目录：系统部分来自底座注册表，插件部分按启用插件的清单装配（本项目不可用的插件不列出）。 */
export interface OverviewMetricsMeta {
  system: OverviewMetricMeta[];
  plugins: { pluginId: string; name: string; nameEn?: string; metrics: OverviewMetricMeta[] }[];
}

/** 序列指标的一个点；`series` 缺省视为单序列，`labelEn` / `seriesEn` 是英文界面下的显示名。 */
export interface OverviewMetricPoint {
  label: string;
  labelEn?: string;
  value: number;
  series?: string;
  seriesEn?: string;
}

/** 分布指标的一项；`labelEn` 是英文界面下的显示名。 */
export interface OverviewMetricItem {
  label: string;
  labelEn?: string;
  value: number;
}

/** 单条指标的当前值（`GET …/overview/metrics/data`），按 `format` 三选一。 */
export type OverviewMetricData =
  | { metric: string; format: 'number'; value: number; total: number | null }
  | { metric: string; format: 'series'; points: OverviewMetricPoint[] }
  | { metric: string; format: 'distribution'; items: OverviewMetricItem[] };

/** 图表卡的样式。样例数据固定在客户端；卡片位置与尺寸仍在 `items` / `hidden` 里。 */
export interface OverviewChartConfig {
  id: string;
  /** 绑定的指标 key；缺省 = 旧样例图（数据固定在前端，向后兼容）。 */
  metric?: string;
  type: OverviewChartType;
  /** 用户选中的示例变体；缺省是基础样式。 */
  variant?: OverviewChartVariant;
  title?: string;
  /** 兼容旧存档的单个 `#RRGGBB` 主色；新配置用 `colors`。 */
  color?: string;
  /** 按图例 / 分类顺序排列的 `#RRGGBB`；序列图 2 个，饼 / 环图 4 个，指标图 1 个。 */
  colors?: string[];
  smooth?: boolean;
  stack?: boolean;
  legend?: boolean;
  /** 线 / 面积描边 / 雷达线宽：1–8 px。 */
  lineWidth?: number;
  /** 柱 / 条宽度占一格宽的百分比：20–90。 */
  barWidth?: number;
  /** 散点半径：3–10 px。 */
  pointSize?: number;
  /** 环宽占半径百分比：15–70；缺省约 38（innerRadius 0.62）。 */
  ringWidth?: number;
  /** 仪表盘弧带厚度占半径百分比：10–40。 */
  gaugeWidth?: number;
  /** 进度条厚度占比：20–90。 */
  progressHeight?: number;
  /** 图表正文宽度占卡片宽度百分比：40–100。 */
  chartWidth?: number;
  /** 图表正文高度占卡片高度百分比：40–100。 */
  chartHeight?: number;
}

export interface OverviewLayout {
  v?: number;
  items: (CardRect & { id: string })[];
  hidden: string[];
}

/** 项目级卡片集合的文档（`GET/PUT …/overview/cards`）：底座两卡恒在、不在文档里；`charts` 是图表卡的定义清单，全项目成员共用同一套。 */
export interface OverviewCardSet {
  charts: OverviewChartConfig[];
}

/** `GET/PUT …/overview/cards`：从没存过时 `cards` 为 null（前端回落到底座两卡）。`version` 是乐观锁版本号，PUT 必须带上 GET 读到的那份。 */
export interface OverviewCardsResponse {
  cards: OverviewCardSet | null;
  version: number | null;
  updatedAt?: string | null;
}

/** `GET/PUT …/overview/layout`：从没存过时 `layout` 为 null（前端回落到默认布局）。 */
export interface OverviewLayoutResponse {
  layout: OverviewLayout | null;
  updatedAt?: string | null;
}

/** `GET …/overview`：数字全部从版本表 / 仓库表直接算，不出网。 */
export interface OverviewSummary {
  versions: { total: number; byStatus: Record<VersionStatus, number> };
  repos: {
    total: number;
    ok: number;
    failed: number;
    /** 进程内正在同步的仓库数，不计入 ok / failed。 */
    syncing: number;
    /** 各仓库最后一次成功同步时间的最大值；没有成功同步过为 null。 */
    lastSyncedAt: string | null;
    /** 同步失败的仓库，最多 5 条；`error` 与 `/repos` item 的 `syncError` 同一形状。 */
    failing: { id: string; name: string; error: ConfigError | null }[];
  };
}

// ---- 版本变更集（`GET …/versions/{id}/changeset`，docs/PROJECT-CONFIG.md §12）----

export type ChangesetStatus = 'ready' | 'unavailable' | 'no_baseline';
export type FileChangeStatus = 'added' | 'modified' | 'deleted';

export interface ChangesetCommit {
  sha: string;
  parents: string[];
  authorName: string;
  authorEmail: string;
  /** epoch 秒（不是 ISO 8601）：服务端原样给 Git 对象里的时间戳。 */
  authorTime: number;
  committerName: string;
  committerEmail: string;
  commitTime: number;
  /** 提交消息首行，服务端截到 300 字符。 */
  summary: string;
  /** 仓库解除关联后为 null（名称取锚点快照）；按仓库分组用 `repoId ?? repoName`。 */
  repoId: string | null;
  repoName: string;
}

export interface ChangesetFile {
  path: string;
  status: FileChangeStatus;
  /** 同 `ChangesetCommit.repoId`。 */
  repoId: string | null;
  repoName: string;
}

export interface ChangesetContributor {
  name: string;
  email: string;
  commits: number;
}

/** 没取到变更的一对锚点；`repoId` 为 null 表示仓库已解除关联（名称取锚点快照），`error` 与同步错误同一形状。 */
export interface ChangesetFailed {
  repoId: string | null;
  repoName: string;
  ref: string;
  error: ConfigError;
}

/** 当前版本里有、基线版本里没有同仓库同引用的锚点：不参与对比。 */
export interface ChangesetWithoutBaseline {
  repoId: string | null;
  repoName: string;
  ref: string;
}

/**
 * 按反向取到数的一对（只在显式指定起始版本 `?base=` 时出现）：目标版本在该仓库上落后于起始版本。
 * 列出的提交是「起始版本里有、目标版本里没有」的，文件状态已换算成起始 → 目标方向（added ↔ deleted）。
 */
export interface ChangesetReversed {
  repoId: string | null;
  repoName: string;
  ref: string;
}

/**
 * 相对上一版的变更。`no_baseline` 时 `baseline` 为 null、三个清单为空、`computedAt` 为 null；
 * `unavailable`（全部锚点都没取到）时接口不带 reason，用 `failed[]` 说明。已固化的记录里基线版本被删后 `name` 为 `""`。
 */
export interface Changeset {
  versionId: string;
  status: ChangesetStatus;
  baseline: { versionId: string; name: string } | null;
  summary: { commits: number; files: number; contributors: number };
  commits: ChangesetCommit[];
  files: ChangesetFile[];
  contributors: ChangesetContributor[];
  failed: ChangesetFailed[];
  withoutBaseline: ChangesetWithoutBaseline[];
  /** 按反向取到数的那几对；相对自动上一版时恒为 `[]`。 */
  reversed: ChangesetReversed[];
  /** 提交超过 2000 条或文件超过 10000 条时只保留前一部分。 */
  truncated: boolean;
  computedAt: string | null;
}

// ---- 版本差异说明（`GET|POST …/versions/{id}/changeset/doc`，带 `base` 时比任意两个版本，挂在对比详情下方）----

/** 差异说明的语言：zh / en 各存一份，跟随界面语言。 */
export type ChangeDocLang = 'zh' | 'en';

/**
 * `none` 还没有文档；`ready` 有文档且这一对的输入没变；`stale` 有文档但输入变了（如进行中版本又进了提交），`doc` 照带；
 * `empty` 这一对没有可描述的变更；`unavailable` 这一对的变更本身没取到。
 */
export type ChangeDocStatus = 'none' | 'ready' | 'stale' | 'empty' | 'unavailable';

/** 生成这份说明时依据的范围。 */
export interface ChangeDocBasis {
  commits: number;
  files: number;
  /** 提交按「仓库 × 自然周」归成的段数。 */
  chunks: number;
  /** 提交 / 文件清单超过了变更集的上限：说明只依据前一部分。 */
  truncated: boolean;
  repos: number;
}

export interface ChangeDoc {
  /** Markdown：概览、功能点变动、影响的功能模块范围。 */
  content: string;
  lang: ChangeDocLang;
  /** 模型的显示名。 */
  model: string;
  /** ISO 8601。 */
  generatedAt: string;
  generatedByName: string;
  basis: ChangeDocBasis;
}

/** `GET|POST …/changeset/doc` 的响应：只有 `ready` / `stale` 带 `doc`，其余恒为 `null`。 */
export interface ChangeDocState {
  status: ChangeDocStatus;
  doc: ChangeDoc | null;
}

/** `POST …/changeset/doc` 的请求体：已有未过期的文档且 `regenerate` 为 false 时服务端不调模型、直接返回。 */
export interface ChangeDocInput {
  /** 起始版本；路径上的版本是目标。 */
  base: string;
  lang: ChangeDocLang;
  /** 强制重跑汇总（周段摘要仍走缓存）。 */
  regenerate: boolean;
}
