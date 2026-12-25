# Git 出站（Git Outbound）

> 状态：**库已交付，调用方是项目配置的服务层**（2026-11-26 交付库；2026-11-27 代码仓库与版本控制后端接入）。本片只有纯库：
> 地址规范化、Smart HTTP 引用通告读取、协议级取提交与文件变更（§11）、出站策略与出站纪律（专用执行器、出站名额、冷却与熔断）；数据表、服务层
> （`wharttest_services.project_config`，出站前复核在 `CoreProjectConfigService._credentials`）与 HTTP 路由
> （`/api/v1/projects/{project_id}/{repos,versions}`）在项目配置的切片里交付，见 `docs/项目配置规范.md`。
> 平台对 Git 的全部访问——创建 / 编辑仓库、版本级同步（`POST /versions/{id}/sync`，手动入口在版本控制页）、Webhook 触发的版本同步、`/repos/refs`、锚点的保存 / 锁定 / 实时解析——都经这里的 `Outbound`，
> 没有第二个出站口。触发方式有手动（版本行内的「同步」）与被动（版本 Webhook——挂在「版本 × 仓库」上，见 `docs/项目配置规范.md` §5「Webhook 同步」）两种，走的是同一条解析路径与同一套冷却 / 熔断。
> 版本变更集与版本对比详情的取数（`fetch_changes`，`docs/项目配置规范.md` §12）同样经这里的 `Outbound.fetch_changes`：同一条出站前复核链，自己的名额 / 执行器 / 熔断表（§6）。
> 取某引用最近的提交（`fetch_commits`，`docs/项目配置规范.md` §4 的 `/repos/commits`）走同一条第二档出站路径（§12）。
> 本文是实现说明与契约摘要；与代码冲突时以代码为准。

## 1. 模块

| 模块 | 职责 |
| --- | --- |
| `wharttest_services.git_url` | 仓库地址与密钥 origin 的校验与规范化（纯函数）：`normalize_repo_url`、`normalize_origin`、`UrlValidationError` |
| `wharttest_services.git_refs` | 引用通告读取的门面：错误码与静态文案（`GIT_REMOTE_MESSAGES`）、pkt-line 解析、Smart HTTP 传输、出站前复核与错误分类（`resolve`）、协议级取提交与文件变更的公开入口（`fetch_changes`，§11）与取某引用最近的提交（`fetch_commits`，§12）、`MAX_COMMIT_DEPTH`；`git_url` 与 `git_policy` 的公开名由它原样再导出，**调用方一律从 `git_refs` 导入** |
| `wharttest_services.git_policy` | 出站策略的定义（`git_refs` 按职责分出的内部实现）：环境开关、`OutboundPolicy`、白名单清洗与黑名单规则；不出站、不抛错，按策略做出的站前复核在 `git_refs` |
| `wharttest_services.git_pack` | packfile 与 side-band 解析（建在 `git_refs` 的传输原语之上）：两次 fetch POST、解 zlib、OFS_DELTA / REF_DELTA、提交与目录树解析、两个提交之间的提交清单与根目录树净变化（§11）、浅克隆式取某引用最近的提交（`fetch_commits`，§12） |
| `wharttest_services.project_config.remote` | 出站纪律：`Outbound`（专用执行器、出站名额、预算、批内分组与去重）与 `Breaker`（冷却 / 主机暂停 / 有界表）；取提交与文件变更的出站路径 `Outbound.fetch_changes` 与取最近提交的 `Outbound.fetch_commits`（第二档预算，名额 / 执行器 / 熔断与引用解析分开，两条取数路径共用同一套） |

`git_refs.resolve`、`git_refs.fetch_changes` 与 `git_refs.fetch_commits` 是库层的三个出站入口：给定仓库地址与可选 Basic 凭据，
第一个取一次引用通告（分支 / 标签名与提交 SHA），第二个按协议取两个提交之间的提交清单与文件变更（§11），第三个浅克隆式取某提交起
最近 `depth` 层的提交清单（§12）。三者共用同一套地址校验、出站前复核、Client 构造与错误分类；不持久化、不碰服务状态；
只依赖 httpx 与标准库，**不用 git 二进制、不起子进程**。

## 2. 仓库地址与 origin

- 只接受 `http(s)://<host>[:<port>]/<path>/<repo>[.git]`。规范化：scheme 与主机小写、去主机尾点、去默认端口、去路径尾斜杠、只剥小写 `.git`；非 ASCII（IDN）主机转成 A 标签；存储规范化结果，请求时补回 `.git`。
- SSH 形态（`ssh://`、`git@host:path`）、`git://`、无 scheme、本地路径 → `repo_unsupported_url`（「仅支持 HTTP(S) 仓库地址」），不做归一回填，不出站。启用「仅 SSH」协议策略的 GitLab 实例因此无法接入。
- userinfo、查询串、片段、空白 / 控制字符、主机之外的非 ASCII、反斜杠、`%`、空路径、端口不在 1–65535、长度 > 2048 → `repo_url_invalid`，`reason` 给原因（`userinfo` / `query` / `fragment` / `control_chars` / `non_ascii` / `backslash` / `percent` / `dot_segment` / `double_slash` / `empty_path` / `bad_host` / `bad_port` / `too_long` / `empty_name`）。路径含 `//`、`.` / `..` 段一律拒绝而不归一。
- 主机名严格校验（`bad_host`）：按点分标签，标签 1–63 字符、仅字母 / 数字 / 连字符、首尾不能是连字符；主机不超过 253 字符；空标签（连续的点、首尾的点）拒绝，DNS 根的一个尾点除外；非 ASCII 主机按 IDNA 转成 A 标签（与 httpx 构造请求地址用的是同一个调用），转换失败或 `xn--` 后面不是合法 punycode 一律拒绝；IP 字面量（含 IPv6 方括号形式）按 IP 判定。httpx 自己不校验 ASCII 主机，所以必须在这里拦下——不合规的地址不会出站，不会被归成 `remote_unreachable`（否则会让同主机、同令牌的组合连坐冷却），也不会抛出未捕获的 `UnicodeError`；规范化与请求 URL 构造里残留的 `UnicodeError`（idna / 编码）一律按 `bad_host` 处理。
- 规范化结果的 `name_hint` 是地址末段（去 `.git`）；末段推导不出名称 → `repo_url_invalid` / `empty_name`。
- 密钥的绑定地址 `origin` 是 `scheme://主机[:端口]`（`normalize_origin`：小写、去尾点、去默认端口，只写主机时按 https 解释），与仓库地址的 `origin` 是同一写法。出站前比对的是 origin **三元组**（scheme、主机、端口）。
- 同一主机同一路径的 http 与 https 是两个仓库（按规范化 URL 查重）。

## 3. 传输

- Smart HTTP，纯 httpx。出站只会请求两个端点：`GET <仓库>.git/info/refs?service=git-upload-pack` 与 `POST <仓库>.git/git-upload-pack`（协议 v2：`Git-Protocol: version=2` + ls-refs；通告里没有 `version 2` 时不带该头重发 GET、直接解析 v0 通告）。部分服务端给了前缀后不返回 HEAD 时追加一次只带 `ref-prefix HEAD` 的 POST。`fetch_changes`（§11）用的是同两个端点：一次 GET 取能力通告，再两次 POST `command=fetch`。
- 每个阶段只请求一次、不重试（协议步骤不算重试）。请求头 `User-Agent: git/2.47.0 (wharttest-git-refs/3.0)`、`Accept-Encoding: identity`。
- 鉴权只用 `Authorization: Basic base64(username:secret)`（UTF-8）；`username` 为空时用 `git`；无凭据不带 `Authorization`。带凭据的明文 `http://` 地址默认不出站（§4 的明文凭据开关）。
- 响应必须是 pkt-line：长度非十六进制 / 越界 / Content-Type 不对 → `remote_protocol_error`。oid 按位置切（40 或 64 位小写十六进制），远端给的任何字符串（含引用名）先按 `git check-ref-format` 校验再使用，不直接进结果；响应体永不回显、不落库。
- 附注标签取剥离后的提交。SHA-256 仓库只保证解析器接受 64 位 oid。

## 4. 出站策略

企业自建 GitLab 就在私网，所以不是「默认拒绝私网」，而是「拒绝肯定不该去的地方 + 可选白名单」：

| 手段 | 行为 |
| --- | --- |
| 黑名单（恒生效） | 解析主机名得到全部 IP 逐个检查，任一命中即 `remote_host_blocked`：回环（`127.0.0.0/8`、`::1`）、未指定（`0.0.0.0/8`、`::`）、链路本地（`169.254.0.0/16`、`fe80::/10`，含云元数据 `169.254.169.254`）、多播、保留地址、`100.100.100.200/32`（阿里云 ECS 元数据）、`fd00:ec2::254/128`（AWS IMDS 的 IPv6 端点）；IPv4-mapped IPv6 先还原成 IPv4 再判。**私网段（RFC1918、`fc00::/7`）与 CGNAT（`100.64.0.0/10`）放行** |
| 回环开关 `WHARTTEST_GIT_ALLOW_LOOPBACK` | 默认关。设为 `1` / `true` / `yes` / `on`（不分大小写）时放开回环地址，其余规则不变。**仅开发联调用**（本地起 Gitea、离线验收），等于让平台能访问自己所在主机的端口 |
| 白名单 `WHARTTEST_GIT_ALLOWED_HOSTS` | 逗号分隔的 `host[:port]`，不分大小写。设置后只有清单内的主机可访问，其余 `remote_host_blocked`（不做 DNS 解析）。不带端口的条目匹配该主机的任意端口；带端口的条目只匹配实际端口（地址一侧已去掉默认端口，所以 `host:443` 匹配 `https://host/x`）。空白条目跳过；部分条目非法时保留合法条目，非法条目记 warning 日志并忽略；未设置、空串或整体为空白视为未设置（不限制主机）。**设置了但没有任何合法条目（全是非法条目，或只有分隔符）时按全部拒绝处理**：任何主机都回 `remote_host_blocked`（`data.reason = allowlist_invalid`）且不出站，并记一条 error 日志，不会退化成不限制主机。**清单解不开回环与元数据地址**（清单内的主机仍要过黑名单）。给严格部署用 |
| CA 文件 `WHARTTEST_GIT_CA_FILE` | PEM bundle，仅对 https 出站生效，供自签 / 企业 CA 的 HTTPS Git 主机使用。设置后经 `ssl.create_default_context(cafile=…)` 作为 httpx 的 `verify`：**信任根只有这个文件里的证书，不再使用系统根证书**——同一部署还要访问公网 Git 主机时，把公网根证书也并进这个文件。文件读不出来或格式错 → 该次解析按 `remote_tls_error` 失败并记 warning。路径按服务进程所在的环境解析，容器部署时 PEM 必须在容器内可见（§7）。**没有关闭证书校验的开关** |
| 重定向 | 不跟随：3xx → `remote_redirect_rejected`，`data.location` 是脱敏后的目标地址（去 userinfo 与片段，查询参数的值一律掩码；解析不了只给 `***`）。http→https 是最常见的重定向；带凭据的 http 地址默认根本不出站（见下一行） |
| 明文凭据开关 `WHARTTEST_GIT_ALLOW_PLAINTEXT_CREDENTIALS` | **默认关（fail-closed）**：地址是 `http://` 且带了凭据（用户名 / 令牌任一非空）时不出站，直接回 `remote_insecure_transport`（`data.reason = plaintext_credentials`），判定在解析主机名之前。设为 `1` / `true` 才放开——Basic 凭据只是 base64，开启后令牌与通告内容在链路上明文传输，**只适用于隔离内网里只能走 http 的托管平台**；不做按主机放开的细粒度配置。不带凭据的 http（匿名公开仓库）不受影响 |
| 代理 | 不支持：`httpx.Client(trust_env=False)`，`HTTP_PROXY` / `HTTPS_PROXY` / `SSL_CERT_FILE` 等不改变实际连接目标与信任根（经代理出站时 IP 检查形同虚设） |
| 超时 | 连接 5 秒、单次 socket 读 10 秒；每次解析有 20 秒绝对截止时间（GET、POST、流式读取共享，每收到一块就检查），超时即断开并归类 `remote_unreachable` |
| 上限 | 响应体 16 MiB、引用 100,000 条（只计 `refs/heads/*` 与 `refs/tags/*`），超出 → `remote_too_large` |
| 第二档预算（只给 `fetch_changes`，§11） | 60 秒绝对截止时间、单个 fetch 回包 32 MiB（`FETCH_DEADLINE_S` / `MAX_PACK_BYTES`，与上面两行并列而不是替换）；pack 内部的对象数、单对象解压、解压总量、delta 链深、varint 字节数上限见 §11 |

出站策略是 `OutboundPolicy`（上面的白名单 / 回环开关 / 明文凭据开关 / CA 文件四项）。`resolve(policy=None)` 用模块级默认值：首次使用时
`OutboundPolicy.from_env()` 读一次环境变量并缓存；显式传 `policy` 时不读环境变量（测试一律显式传）。`fetch_changes` 的凭据、策略与
明文凭据开关与 `resolve` 完全相同（同一个 Client 构造）。

## 5. 错误分类（`remote_*` 的唯一定义处）

错误码集合 `GIT_REMOTE_ERROR_CODES` 与静态中文文案 `GIT_REMOTE_MESSAGES` 定义在 `git_refs`，是全平台 `remote_*` 的唯一来源；
前端按 `code` 映射双语。文案不拼接任何远端返回的字节，也不替用户下结论（401 与 404 都区分不了「无权限」）。
调用方把 `GitRemoteError` 映射成整单失败（HTTP 502；`remote_busy` 为 503）或行内错误（`{code, message[, data]}`）。

| 情形 | code | `data` |
| --- | --- | --- |
| 连接失败 / 超时 / 截止时间到 | `remote_unreachable` | — |
| TLS 握手失败、证书校验失败 | `remote_tls_error` | — |
| 401，未带凭据 | `remote_auth_required` | — |
| 401，带了凭据 | `remote_auth_failed` | — |
| 403 | `remote_forbidden` | — |
| 429 | `remote_rate_limited` | `retryAfter`（`Retry-After` 秒数，缺省 60） |
| 404 | `remote_not_found` | — |
| 其它 4xx / 5xx | `remote_client_error` / `remote_server_error` | `status` |
| 3xx | `remote_redirect_rejected` | `location` |
| 2xx 但 Content-Type 不对、非 pkt-line、解析失败 | `remote_protocol_error` | — |
| 超过体积或条数上限 | `remote_too_large` | — |
| 主机命中黑名单 / 不在白名单 | `remote_host_blocked` | — |
| 白名单设置了但没有任何合法条目（§4） | `remote_host_blocked` | `reason`（恒为 `allowlist_invalid`；文案不变，按它区分「白名单全部非法」与「不在清单」） |
| 明文 `http://` 地址带了凭据，且未开启明文凭据开关（§4） | `remote_insecure_transport` | `reason`（恒为 `plaintext_credentials`；零出站） |
| 通告成功但调用方要的引用不存在（调用方据 `Advertisement.resolve()` 为 `None` 判定，不由 `resolve` 抛出） | `remote_ref_missing` | — |
| 主机已被暂停出站（§6） | `remote_auth_suspended` | — |
| 排队超过 25 秒拿不到出站名额，或批量预算用尽 | `remote_busy` | — |
| `fetch_changes`：远端不是协议 v2、`fetch` 能力里没有 `filter` 或 `shallow`、object-format 不是 sha1，或 `have` / `want` 是 64 位（SHA-256 仓库）的提交（§11） | `remote_fetch_unsupported` | — |
| `fetch_changes`：回包里 `ERR` 开头的明文行（服务端拒绝请求，如 want 不是它引用可达的对象；文本不回显） | `remote_client_error` | — |

「认证类失败」= `remote_auth_failed`、`remote_forbidden`、`remote_rate_limited`。地址不合法是另一类：`UrlValidationError`
（`repo_url_invalid` / `repo_unsupported_url` / `invalid_origin`，调用方映射为 400）。反向范围同理、不是 `remote_*`：
`RangeReversedError`（`changes_range_reversed`，§11）。

## 6. 调用纪律、冷却与熔断

- **出站只走 `Outbound`**：一律经专用执行器（`ThreadPoolExecutor`，4 线程），**永不进 asyncio 默认执行器**（那个池被操作日志落库、通知 PG IO、SMTP 投递共用）；内存模式也不在事件循环上同步执行。
- **出站名额**：进程内最多 4 个出站在飞，其余协程排队；排队超过 25 秒 → `remote_busy`（「出站排队已满」）。
- **批内分组与去重**：`resolve_batch(targets)` 按 `(origin, secret_id)` 分组：组间并发、组内串行；同一 `key` 在批内只解析一次。同令牌认证类失败后，本组其余仓库不再出站（`message` 注明「同令牌已失败，未请求」）；`remote_unreachable` / `remote_tls_error` / `remote_auth_suspended` 按主机同理短路（「同主机已失败，未请求」）。
- **预算**：`budget_s` 是这一批的总预算（版本级同步 `SYNC_ALL_BUDGET_S` = 60 秒，其余批量解析 `BATCH_BUDGET_S` = 25 秒）；到点后尚未出站的行直接 `remote_busy`（「本次解析预算已用完，请重试」），已在途的跑到各自的截止时间。
- **取提交与文件变更（`Outbound.fetch_changes`，版本变更集用）是第二条出站路径**：同一注入的 `credentials` 复核链、同一策略与传输，截止时间换成片 C 的第二档预算（`FETCH_DEADLINE_S` = 60 秒）；但名额（`FETCH_CONCURRENCY` = 2）、专用执行器（`wharttest-git-fetch`，`FETCH_EXECUTOR_WORKERS` = 2 线程）与熔断表（另一个 `Breaker` 实例）都**与引用解析分开**——一次几十秒的取数占着取数名额时，`/anchors`、`/repos/refs` 的引用解析照样立刻出站；取数失败（含 `remote_unreachable` 超时）只让同组合随后的**取数**进冷却，引用解析不受连累，反之亦然。取数的排队同样受 `OUTBOUND_QUEUE_TIMEOUT_S`（25 秒）约束；`explicit=True`（用户点了重试）每个冷却期允许穿透一次，与版本级的手动同步同口径。`reset()` / `forget_secret()` 两条路径一起清。
- **熔断**（`Breaker`：进程内字典，挂在 `Outbound` 实例上，不落库、不进快照，重启即清）：
  - 组合冷却：同一 `(origin, secret_id)` 认证类失败或 `remote_unreachable` 之后 **60 秒**内不再出站，直接返回同一错误码（`message` 注明「此前失败，60 秒内不再重试」）。
  - 主机暂停：同一 origin **60 秒窗口内认证类失败达到 6 次** → 该 origin **300 秒**内不出站，返回 `remote_auth_suspended`。防的是多个不同的过期令牌在同一分钟内各失败一次，把平台出口 IP 刷进 GitLab 的认证失败封禁。
  - 显式的手动同步（版本控制页的「同步」，`explicit` 里的 key）每个冷却期允许穿透一次（用户轮换令牌后要立刻验证）；穿透后仍失败不延长冷却。主机级暂停不穿透。
  - `Outbound.cooling(target)` 只看不改：该组合此刻在冷却期、或该 origin 被暂停即返回真，不出站、登记表也不动——显式同步那一次穿透不会被它消耗。Webhook 触发的同步排队前先问它：冷却中就回 `coalesced`、不排队（Webhook 不穿透冷却，版本上的手动同步才穿）；后台任务本身以非显式身份（`sync_version(source="webhook", only_repo=仓库 id)` → `explicit` 为空）过 `admit`，预检之后才进入的冷却同样被闸门短路、不出站、不置 `penetrated`。
  - 密钥值被更新或密钥被删除时，调用方执行 `Outbound.forget_secret(secret_id)` 清除该密钥的全部组合冷却（主机级暂停不受影响）。
  - `remote_ref_missing`、`remote_not_found`、`remote_protocol_error`、`remote_too_large`、`remote_host_blocked`、`remote_insecure_transport` 是确定性答案，不触发冷却。
  - 表有界：组合冷却、主机暂停、认证失败窗口三张表合计最多 4096 条（`MAX_BREAKER_ENTRIES`）。登记新条目之前合计达到上限时，先删已过窗口的条目，仍满则丢时间戳最早的一条；被丢掉记录的组合至多多出站一次。
- **出站前复核**：`Outbound` 在工作线程里、每次出站前调用注入的 `credentials(tenant_id, project_id, target)`（必填构造参数，没有「不复核」的默认实现）。调用方在其中重新读取密钥、校验它的 `origin` 与仓库地址的 origin 三元组相等并解密：不相等返回行内错误 `secret_origin_mismatch`，解不开返回 `secret_undecryptable`，两者都不出站；主密钥不可用、密钥不存在、存储不可用则抛出，整批失败（不带密钥的仓库也不出站）。写时校验只用于给出友好报错，请求前复核才是安全边界。密钥的读取与解密由调用方（项目配置服务）实现并注入，本库不认识存储与密钥盒。
- **`Target.origin` 由 `url` 派生**：`Target(key, url, secret_id)` 与 `target_for(...)` 都不接受 origin，它在构造时由 `normalize_repo_url(url)` 得出，`url` 不合法则构造即抛 `UrlValidationError`。出站前复核、熔断与批内短路用的 origin 因此恒等于实际请求地址的 origin——「声明的 origin 与 url 不一致、密钥按声明放行、令牌却发往另一个主机」的目标构造不出来。密钥绑定的 origin 与目标 origin 的最终核对由服务层注入的 `CredentialLookup`（`CoreProjectConfigService._credentials`）在每次出站前做：重新读取密钥行、比对 origin、解密，不等不出站。
- **残留的 `UnicodeError` 不外泄**：地址规范化阶段（idna / 编码）一律归到 `repo_url_invalid` / `bad_host`；凭据含无法编码成 UTF-8 的字符、或传输层本地处理不了的编码错误归 `remote_protocol_error`；执行器里解析器抛出的残留 `UnicodeError` 归成本行的行内错误 `remote_protocol_error`。任何情况下都不会以未捕获异常拖垮整批解析。
- **凭据不出现在文案与日志里**：错误文案与日志只出现规范化地址、主机与错误码（连接类异常只记类型名）。

## 7. 环境变量

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `WHARTTEST_GIT_ALLOWED_HOSTS` | 未设置（不限制主机；留空或全是空白等同未设置） | 出站白名单，逗号分隔的 `host[:port]`（§4）；设置了但没有任何合法条目时全部拒绝，不退化成不限制主机 |
| `WHARTTEST_GIT_CA_FILE` | 未设置（系统信任根） | HTTPS Git 主机的 PEM bundle；设置后信任根只有这个文件（§4）；容器部署时是容器内的路径（见下） |
| `WHARTTEST_GIT_ALLOW_LOOPBACK` | 关 | 放开回环地址，**仅开发联调**；不透传进容器 |
| `WHARTTEST_GIT_ALLOW_PLAINTEXT_CREDENTIALS` | 关（只认 `1` / `true`） | 允许向明文 `http://` 地址发送凭据（§4）：**令牌在链路上明文传输**，只给隔离内网里只能走 http 的托管平台用；透传进容器，留空即关 |

- 四个变量在进程内只读一次并缓存（首次出站解析时），改了要重启。容器部署时由 `docker-compose.yml` 透传白名单、CA 文件与明文凭据开关（留空即默认值），说明见 `.env.example`；回环开关只在本机进程里设。
- 本地起 Gitea 之类走 `http://127.0.0.1:端口` 且带令牌联调时，除了回环开关还要设 `WHARTTEST_GIT_ALLOW_PLAINTEXT_CREDENTIALS=1`（否则是 `remote_insecure_transport`）；本地也能用 https 的话不要开。
- 容器部署时 `WHARTTEST_GIT_CA_FILE` 是**容器内**的路径，不是主机路径：compose 只挂了存储卷、镜像里也没有证书。PEM 要放进这个卷（如 `WHARTTEST_GIT_CA_FILE=/var/lib/wharttest/storage/git-ca.pem`），或自行给 `docker-compose.yml` 加一条只读 bind mount；容器里看不到这个文件时，https 仓库一律 `remote_tls_error`。

## 8. 已知边界

- **http 明文**：默认不对明文 http 发送任何凭据（带凭据的 http 地址回 `remote_insecure_transport`，§4）。管理员显式开启 `WHARTTEST_GIT_ALLOW_PLAINTEXT_CREDENTIALS` 之后，Basic 凭据与通告内容在该链路上明文传输。http→https 的重定向不跟随，内网 GitLab 请直接写 `https://` 地址。
- **盲探测与 DNS 重绑定**：出站只会请求上述两个端点，响应体永不回显；但错误码能区分拒绝 / 超时 / 404 / 403 / 非协议响应，耗时能区分端口开放与关闭——能配置仓库地址的人可以借此盲探测平台所在内网的端口与服务。校验解析与连接解析是两次，本轮不做 IP 钉死；重绑定只比私网放行多出回环端口的盲探测。NAT64 / 6to4 地址里嵌入的 IPv4 没有单独展开判定（NAT64 段整体落在保留段里被拦；6to4 `2002::/16` 按普通地址放行）。
- **GitLab 认证失败封禁**：GitLab 的认证失败封禁（Rack Attack）开启时默认同一 IP 一分钟内 10 次认证失败即返回 403 一小时，封的是平台出口 IP，会连坐全部项目与同一出口下的员工。平台的熔断只约束本进程，多实例或同出口的其它客户端仍可能触发。
- 主机名解析（`socket.getaddrinfo`）是阻塞调用且没有超时参数，解析很慢时只能在返回后才发现超过截止时间。
- 熔断与出站名额是单进程语义，多副本部署下各副本各自计数。
- **fetch 回包在内存里整体解析**：`fetch_changes` 把每个回包（≤ 32 MiB）读进内存后解 zlib、还原 delta，解压总量另有 128 MiB 上限（§11）；这些都跑在 `Outbound` 取数专用的线程池（`wharttest-git-fetch`，2 线程）里，不与引用解析共用线程，不在事件循环上执行。

## 9. 不交付

| 项 | 原因 | 将来怎么接 |
| --- | --- | --- |
| SSH 传输、SSH 私钥类密钥 | 要先定主机密钥信任策略与私钥 / 口令处理（传输层可用纯 Python 实现，并不是缺 git 二进制） | 先定信任与私钥处理，再引入传输实现 |
| 连接钉死到已校验的 IP（防 DNS 重绑定） | 依赖未验证的 httpcore 扩展，收益只是堵住回环端口的盲探测 | 列为残余风险；需要时先做技术验证 |
| 代理出站 | `trust_env=False`，无显式代理配置 | 有需求时加独立环境变量 |
| SHA-256 仓库的完整支持 | 引用解析器只保证接受 64 位 oid；`fetch_changes` 对 64 位提交直接回 `remote_fetch_unsupported` | 有实例后补端到端用例 |
| 行级 diff、文件内容、重命名识别 | 提交标题 / 作者 / 文件变更清单已由协议级取数交付（§11）；再往下要拉 blob 内容，与「只读、不落对象」的边界冲突 | 需要时另立切片（blob 过滤改成按路径取，或接提供商 REST） |
| 协议 v0 服务端上的提交 / 文件变更取数 | v0 的 stateless-rpc fetch 是另一套编码；引用解析仍回退 v0，`fetch_changes` 不回退 | 真遇到只支持 v0 的托管平台再做 |

## 10. 测试

全部不联网（`httpx.MockTransport`；主机名解析一律假解析器，或直接用私网 IP 字面量）：

- `tests/test_git_refs.py`：地址 / origin 规范化（含主机名严格校验与 IDN）、出站策略（含明文凭据开关）、pkt-line、v2 / v0、错误分类；pkt-line 夹具是真实录制件（`tests/fixtures/git_refs/`，见其 README）；`fetch_commits` 的 oid / 深度校验（零出站）与 MockTransport 往返。
- `tests/test_project_remote.py`：`Outbound` 的执行器、出站名额与排队超时、预算、批内分组与去重、冷却与主机暂停、`Breaker` 的有界表，以及 `Target.origin` 由 url 派生、明文凭据在执行器这一层被拒、残留 `UnicodeError` 归行内错误；取提交与文件变更的出站路径（复核链、第二档截止时间、名额 / 执行器 / 熔断与引用解析分开、排队超时、显式重试穿透一次）与取某引用最近的提交（`Outbound.fetch_commits`：同一条复核链、注入点 `_commit_lister`、只登记取数自己的熔断表）。
- `tests/test_project_changesets.py`：版本变更集经 `Outbound.fetch_changes` 取数（注入假 fetcher），另有经 `httpx.MockTransport` 走真实 `fetch_changes` 的端到端用例（片 C 的 fetch 回包夹具，见 `docs/项目配置规范.md` §12）。版本对比详情（带 `base`）在同一文件，含遇到反向范围时由服务层调换 `have` / `want` 再取一次的回退。版本差异说明（`docs/项目配置规范.md` §13）在 `tests/test_project_change_docs.py`：它不新增出站路径，只经 `version_changeset(base=…)` 取变更集。
- `tests/test_git_pack.py`：`fetch_changes` 的协议交换（请求体、头、认证）、四组离线生成的 fetch 回包夹具逐项等于 `git log` / `git diff --name-status`（含 OFS_DELTA 与 REF_DELTA）、分段与进度行、远端错误、协议协商、预算与坏包；夹具与生成脚本在 `tests/fixtures/git_refs/packs/`。`fetch_commits` 的请求体（`deepen <depth>`、无 `have`）、新到旧、浅边界 `truncated`、能力协商零 POST 与 `depth` 越界零出站也在这个文件。
- `tests/test_project_version_webhooks.py`：`Breaker.cooling()` 只看不改（不消耗显式同步的穿透、主机暂停也算冷却、按组合与 origin 隔离），以及 Webhook 触发的同步在冷却中合并、冷却过后恢复出站。

## 11. 协议级取提交与文件变更（`fetch_changes`）

```python
from wharttest_services.git_refs import Commit, FileChange, RangeChanges, fetch_changes

def fetch_changes(
    url: str, *, have: str, want: str, username: str = "", secret: str = "",
    policy: OutboundPolicy | None = None, transport: httpx.Transport | None = None,
    deadline: float | None = None,
) -> RangeChanges
```

- **语义**：对任何支持 Smart HTTP 协议 v2 的 Git 服务，取「`want` 可达而 `have` 不可达」的提交清单，以及 `have` 与 `want` 两个提交的根目录树之间的净变化。只读；不拉文件内容、不做行级 diff、不识别重命名（重命名表现为一删一增）；不装 git 二进制、不起子进程。`have` / `want` 是 `resolve()` 给出的 40 位提交 SHA。
- **凭据、策略、`transport`、`deadline`** 与 `resolve` 相同（§2、§4）：`policy=None` 用模块级默认策略，测试显式传；明文 http 带凭据同样零出站；`deadline` 是 `time.monotonic()` 绝对值，缺省 now + `FETCH_DEADLINE_S`（60 秒），能力通告、两次 POST 与 pack 解析共享。每次调用新建并关闭一个 Client。
- **协议**（只走 v2，不回退）：先 `GET info/refs`（`Git-Protocol: version=2`）取能力通告——没有 `version 2`、`fetch` 能力里没有 `filter` 或 `shallow`、或 `object-format` 不是 sha1 → `remote_fetch_unsupported`，不再发请求（基线请求的 `deepen 1` 依赖 `shallow`：不协商就发，不支持的 v2 服务端会以 `ERR` 拒绝，被误报成 `remote_client_error`）。然后两次 `POST git-upload-pack`（`Git-Protocol: version=2`，`Content-Type: application/x-git-upload-pack-request`）：
  - 基线：`command=fetch`、`want <have>`、`deepen 1`、`filter blob:none`、`no-progress`、`done` → 拿到 `have` 的提交、根目录树及其全部子树（不带 blob）；回包带 `shallow-info` 段。
  - 范围：`command=fetch`、`want <want>`、`have <have>`、`filter blob:none`、`no-progress`、`done` → 拿到范围内全部提交与变化的树。不请求 `thin-pack`（包自洽，不需要包外基对象），也不请求 `ofs-delta`（git 服务端因此回 REF_DELTA；OFS_DELTA 与 REF_DELTA 都能解）。
  - 回包按 side-band-64k 多路复用：band 1 拼成 packfile，band 2（进度）丢弃，band 3 是远端错误 → `remote_protocol_error`（文本不进异常与日志）；段头（`shallow-info` / `wanted-refs` / `packfile`）与段间的 delim 在 side-band 开始前跳过，flush 结束。`ERR` 开头的明文行 → `remote_client_error`（如 `have` 不是服务端引用可达的对象）。
- **解析**（`git_pack.parse_pack`）：先验 `PACK` 头（版本 2 / 3）与尾校验和（SHA-1），再按头部条数逐对象流式解 zlib、严格按声明长度截断、算 SHA-1；delta 的基对象必须已在包里且先于 delta 出现（git 打包保证），就地还原后再算 SHA-1。blob 只识别类型、不保留内容。提交取 `sha`、`parents`、作者 / 提交者的名字、邮箱、时间（epoch 秒）与时区偏移（分钟）、消息首行（截到 300 字符）。
- **预算**（对不可信字节处处设界，超出即失败、不截断）：回包 32 MiB（`remote_too_large`）、对象总数 100,000（`MAX_PACK_OBJECTS`）、单个对象解压后 4 MiB（`MAX_OBJECT_BYTES`）、单个包解压总量 128 MiB（`MAX_EXPANDED_BYTES`，防 zlib 炸弹）、文件变更条数 100,000（`MAX_RANGE_FILES`：结果对象的条数不受解压总量约束——同一棵子树可以被多个条目引用，每引用一次整棵重记一遍）、delta 链深 50（`MAX_DELTA_DEPTH`，与 git 打包默认一致）、目录树嵌套 64 层、varint（对象头 / OFS_DELTA 偏移 / delta 长度）最多 8 字节（`_MAX_VARINT_BYTES`，防长头平方级耗时占死出站线程）；截止时间一到即 `remote_unreachable`。
- **截断**：范围内提交数超过 `MAX_RANGE_COMMITS`（10,000）时只保留从 `want` 起按父提交广度优先的前 N 条并置 `truncated=True`，**不报错**——`have` 不是 `want` 的祖先（rebase / 强推后分叉太远）或 `have` 对服务端不可达时，服务端会回 `want` 的大部分历史，就靠这个口径兜住；`files` 不随提交截断、始终完整（根目录树的比较不依赖提交数），条数只受预算里的 `MAX_RANGE_FILES` 约束。
- **结果**（`RangeChanges`）：`commits` 从 `want` 起按父提交广度优先（新到旧，顺序不保证与 `git log` 一致，调用方自行排序）；`files` 按路径排序，`status` ∈ `added` / `modified` / `deleted`（两个根目录树相同时为空）；`truncated`。字段是 Python 内部写法（`snake_case`），对外 JSON 的 camelCase 由调用方映射。
- **提交时间戳**：作者 / 提交者行末尾的 epoch 秒是「可选的前导 `-` + 1–19 位十进制」，量级不超过 8 640 000 000 000 秒（`_MAX_EPOCH_SECONDS`：前端把秒乘 1000 交给 JS 的 `Date`，它只表示得了 ±8.64e15 毫秒）——1970 年前的提交是负数，照常返回；不是这个形态（含超过 19 位的数字串）或量级超出 → `remote_protocol_error`（不钳制：钳出来的假时间会随变更集落缓存），不抛其它异常、不触发冷却。
- **失败口径**：地址不合法 → `UrlValidationError`（400）；`have` / `want` 不是 40 位小写十六进制 → `ValueError`（调用方的错，零出站），64 位 → `remote_fetch_unsupported`；其余全部是 `GitRemoteError`（§5），每个阶段只请求一次、不重试。`have` 与 `want` 是同一个提交时服务端认为客户端已有 `want`、范围包是空包（0 个对象）——这是「没有变化」，回空的 `RangeChanges`（`commits` / `files` 为空、`truncated=False`），**不是错误**。基线包里没有 `have`、`want` 的提交在基线包与范围包里都找不到、或 diff 需要的树不在两个包里（服务端没按 `deepen 1` / `filter` 回包）→ `remote_protocol_error`。目录树条目（`mode SP name NUL <20 字节 sha>`）结构非法——缺分隔符、名字为空 / 含 `/` / 重复、sha 不是 20 字节——同样 → `remote_protocol_error`，不产出文件变更。
- **调用方**：库层只有这一条协议能力。业务侧的唯一调用方是 `project_config.remote.Outbound.fetch_changes`（出站前复核、取数自己的名额 / 专用执行器 / 熔断表，§6），服务层不得直接调用 `fetch_changes`；业务是版本变更集与版本对比详情（相对上一版 / 相对显式的起始版本，`docs/项目配置规范.md` §12）。版本差异说明（`docs/项目配置规范.md` §13）不自己取数：它经同一个 `version_changeset(base=…)` 拿变更集，所以它的 GET 也可能触发取数，留痕口径与变更集的 GET 相同。`Outbound` 与库层都不重试、不调换比较方向：对比详情遇到反向范围时由服务层调换 `have` / `want` 再调一次。
- **空范围包（0 个对象）是合法应答，不是协议错**，分两种：`have` 与 `want` 是同一个提交——服务端认为客户端已有 `want`，这就是「没有变化」，回空的 `RangeChanges`（`commits` / `files` 为空、`truncated=False`），**不是错误**；两端不同——`want` 在 `have` 的历史里（引用被回退后再比较），远端同样没有出错，但两个包里都没有 `want` 的目录树、算不出文件变化，抛 `RangeReversedError`（`ValueError` 的子类、不是 `GitRemoteError`，`code` = `changes_range_reversed`，文案静态；`Outbound` 映射成行内错误，不登记熔断）。调用方拿到这个码后可以调换 `have` / `want` 再调一次——换过的方向是正向范围（版本对比详情这么做，`docs/项目配置规范.md` §12）。基线包里没有 `have`、范围包里有对象却没有 `want` 的提交、或 diff 需要的树不在两个包里（服务端没按 `deepen 1` / `filter` 回包）→ `remote_protocol_error`。

## 12. 取某引用最近的提交（`fetch_commits`）

版本控制要「指定锚点」：新建 / 编辑版本时从下拉里选该分支更早的一个提交当锚点。这条能力按协议列出某仓库某引用最近的提交：

```python
from wharttest_services.git_refs import fetch_commits

def fetch_commits(
    url: str, *, want: str, depth: int, username: str = "", secret: str = "",
    policy: OutboundPolicy | None = None, transport: httpx.Transport | None = None,
    deadline: float | None = None,
) -> RangeChanges
```

- **语义**：对支持 Smart HTTP 协议 v2 的 Git 服务，按 `deepen` 浅取 `want` 起最近 `depth` 层的提交清单：`filter blob:none` 只是不下 blob，树仍会随包下发，解析只取提交（`files` 恒为空）。只读；`depth` 上限 `MAX_COMMIT_DEPTH` = 1000（deepen 的最大层数；定义在 `git_refs`、`git_pack` 再导出），不是 1–1000 的整数（`bool` 不算）是调用方的错 → `ValueError`，零出站。
- **协议**（只走 v2，不回退）：能力协商与 §11 是同一套（共用 `git_pack._check_fetch_capabilities`）：没有 `version 2`、`fetch` 能力里没有 `filter` 或 `shallow`、object-format 不是 sha1 → `remote_fetch_unsupported`，不发 POST。然后**一次** `POST git-upload-pack`（`Git-Protocol: version=2`）：`command=fetch`、`want <want>`、`deepen <depth>`、`filter blob:none`、`no-progress`、`done`——没有 `have` 行。回包按 side-band-64k 多路复用（解析与 §11 相同）：band 1 拼成 packfile，`ERR` 开头的明文行 → `remote_client_error`（如 `want` 不是服务端可达的对象）。
- **结果**（`RangeChanges`）：`commits` 从 `want` 起按父提交广度优先（新到旧）；`files` 恒为空；`truncated` = 还有更早的历史没取——包里有提交引用了包外的父提交（浅克隆边界；到根提交为止的历史是 `False`），或超过 `MAX_RANGE_COMMITS`（10,000）软上限。分页由服务层在结果上切：一次取 `depth = offset + limit` 层，第 `offset` 条起的 `limit` 条就是那一页。
- **失败口径**：凭据、策略、明文开关与第二档预算（60 秒绝对截止时间、单个回包 32 MiB，§4）与 `fetch_changes` 完全相同。`want` 不是 40 位小写十六进制 → `ValueError`（零出站），64 位（SHA-256 仓库）→ `remote_fetch_unsupported`；包里没有 `want` 的提交（服务端没按 deepen / filter 回包）→ `remote_protocol_error`；其余全部是 `GitRemoteError`（§5），每个阶段只请求一次、不重试。
- **出站层**：业务侧唯一调用方是 `project_config.remote.Outbound.fetch_commits`——与 `Outbound.fetch_changes` 完全同构：同一条出站前复核链、同一个取数名额（`FETCH_CONCURRENCY` = 2）、同一个专用执行器（`wharttest-git-fetch`）与同一张取数熔断表；`_commit_lister` 是测试注入点（缺省 `git_refs.fetch_commits`）。服务层不得直接调用库层入口。服务方法 `repo_commits`（先 `resolve_batch` 拿通告解析 `ref` 得 tip，再取 `offset + limit` 层做服务端分页）与路由 `POST /api/v1/projects/{project_id}/repos/commits`（只读出网 POST：按版本写权限判、自动留痕、成功后不落 L1 快照）见 `docs/项目配置规范.md` §4。
- **测试**：`tests/test_git_pack.py`（请求体带 `deepen <depth>` 且无 `have`、顺序新到旧、浅边界 `truncated` / 到根提交 `False`、能力不全零 POST、`depth` 越界零出站）；`tests/test_git_refs.py`（oid / 深度校验零出站、`httpx.MockTransport` 往返）；`tests/test_project_remote.py`（`Outbound.fetch_commits` 的复核链、第二档截止时间、取数熔断表与注入点）；`tests/test_project_repos.py`（`repo_commits` 的分页、错误码与权限矩阵）。
