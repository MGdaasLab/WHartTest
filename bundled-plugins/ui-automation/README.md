# UI 自动化预置插件（`com.wharttest.ui-automation`）

WHartTest 3.0 官方项目级预置插件（T1 Python JSON-RPC Worker + T2 沙箱 iframe 前端）：面向 Web 应用的混合模式 UI 自动化测试插件，以结构化步骤编排与页面对象库为核心，结合 Playwright 真实执行、截图取证与 AI 生成 / 智能定位 / 失败诊断。

## 目录结构

- `frontend/`：Vite + React + TypeScript 前端项目（源码 `frontend/src`，构建产物 `frontend/dist`，清单 `client.entry` 指向 `frontend/dist/index.html`）。
- `backend/`：Python 3.12 T1 JSON-RPC Worker 后端（`backend/worker.py` 与 `store.py`、`browser_engine.py` 等同级模块同目录，清单 `entry.command` 指向 `backend/worker.py`）。
- `wharttest.plugin.yaml`：插件清单。

前端构建与本地校验：`frontend/dist` 不随源码入库（镜像构建时在 web 阶段生成，见根目录 `Dockerfile`）。新克隆或拉取合并后本地没有 dist，插件页面要正常展示需先构建一次：

```bash
pnpm run build:ui-automation-ui
pnpm -C bundled-plugins/ui-automation/frontend run typecheck
pnpm -C bundled-plugins/ui-automation/frontend run test
```

## 核心能力

- **项目环境与执行节点（不自带环境配置）**：被测系统在哪与在哪里跑是两件事。地址与变量来自基座的「项目配置 › 环境」（`docs/项目配置规范.md` §15）：页面经 `host.project.environments` 只读选项（名称 + 环境地址），执行时把所选 `environmentId` 交给宿主解析（清单能力位 `environment:read`，宿主注入 `_host.environment`），worker 只取地址与变量——请求头、函数与数据库凭据在入口处即被丢弃，不进插件的状态、存储与响应。**在哪里跑**取基座的「执行节点」（清单能力位 `node:read`）：宿主按公共 ∪ 本人私有可见性与 `node.exec` 校验后注入 `_host.executionNode(s)`，只含节点公开档案（id / 名称 / 在线状态 / 系统与架构），节点凭据不出基座；发起执行必须显式选一个在线节点，执行记录留节点名称快照。浏览器类型（Chromium）与是否无头、是否跳过 HTTPS 证书校验是运行选项；视口 / 超时 / 慢动作沿用固定默认值（1440×900 / 15s / 0ms）。项目环境里的变量没有显式 `secret` 标记，脱敏靠命名启发式（中英文关键词，如 `password` / 密码 / 口令 / 密钥 / 令牌，WHTEST-964）：**敏感值请放在基座的密钥配置里，不要写进环境变量**。导出脚本前仍会按已知 secret 值（含 URL 编码形态）复查步骤里手填的明文与普通变量，命中即改写为环境变量读取（WHTEST-959 / 1145）。
- **页面对象与元素库（POM）**：按项目版本管理页面对象与多策略定位器（`testid` / `role` / `label` / `placeholder` / `text` / `css` / `xpath`）及备选定位器链；支持 **URL 一键抓取页面可交互元素**，由真实 Playwright 打开目标页并自动生成推荐主定位器与备选链，预览勾选后入库。
- **UI 用例编排**：可视化步骤编辑器（导航、点击、双击、填充、逐字输入、清空、上传文件、按键、下拉选择、勾选、悬停、滚动、等待、截图、变量提取、13 种页面/元素断言、`ai_hint` 混合意图步骤），支持引用页面元素库或内联定位器、`{{变量}}` 替换、复制与跨版本复制。上传文件步骤（`upload`）通过 `host.files.upload` 把测试文件持久化到基座文件服务（单文件 ≤ 8 MiB），步骤只保存 `fileId` / `fileName` 与文件输入框定位器；执行时宿主把文件下发到执行节点后由托管 Playwright 引擎 `setInputFiles` 上传。
- **测试套件**：多用例有序串联，共享提取变量上下文，支持「失败即停」策略。
- **用例目录树（插件自有）**：用例页左侧树只渲染插件自己的目录实体（`ui_modules`，层级 `parentId`），不镜像测试用例侧的需求树——根节点「全部用例」与顶级目录平级（顶级目录默认可见、各自收起，点目录行按「节点 + 全部子孙」筛选用例）。目录的新增 / 重命名 / 删除都收在这棵树上（根节点加号新建顶级目录，目录行三点菜单新建子目录 / 重命名 / 删除；新建子目录后自动展开其上级，新目录立刻可见），用例编辑器只从同一批目录里选「所属目录」（树形下拉，按目录 id 归属，清空 = 未分组）。名称只在**同一上级下**唯一——不同文档下的同名功能模块可以并存，列表「模块」列显示完整路径。
- **按测试用例生成时复制目录结构**：「AI 生成用例 › 从「测试用例」导入」转交时，数据段带本批参考条目 `sources`（编号 + 标题 | caseId）；模型保存用例时回传 `sourceCaseId`，服务端读该测试用例的坐标（需求文档 → 功能模块；未关联需求的用例取自己的模块路径；旧快照只存了需求 id 时经需求插件 `requirements/get` 回补）拼出目录链，按链逐级复用 / 创建目录并把用例归到末级（`cases/apply-ai` 的 `modulePath`）。来源用例未分类时落未分组；查不到参考用例（测试用例插件停用 / 用例已删）不阻断保存，回落模型给的模块名。
- **真实 Playwright 执行与截图**：后台线程执行 + 页面实时轮询进度 + 随时取消；自动探测本机 Chrome / Chromium 或 Playwright 缓存浏览器；主定位器超时时自动尝试备选定位器链并记录自愈提示；步骤截图与失败自动截图按需加载、落盘在 `WHARTTEST_PLUGIN_DATA_DIR/artifacts/`，不超出 T1 单帧 1 MiB 上限。**每个执行过的步骤必留一张截图**（WHTEST-2238）：节点托管 runner 逐步截 JPEG（体积远小于 PNG，稳定落进产物库单文件上限；超重页面逐级降质、Playwright 截图管线超时改走 CDP 取当前帧、失败重试），截不到或回流入库缺了那一张时在步骤消息里明示「截图失败 / 截图保存失败」，不静默少图；回流上限对齐平台最大步数（步骤用例 ≤ 100 步、goal ≤ 200 步）。
- **AI 辅助（经宿主 `host.ai.complete`）**：
  - 按自然语言场景描述，或通过跨插件互操作导入「测试用例 / 需求管理」条目，转交对话里的节点交互浏览器工具（`wharttest__ui_browser_open / step / save_case`）在真实页面上「操作一步、看一步结果」并只按实际通过轨迹落库用例；「AI 生成用例」弹窗可另附测试文件（经 `host.files.upload` 持久化），AI 用 `wharttest__ui_browser_step` 的 `action="upload"` + `fileId` 真实上传并录制 upload 步骤，保存的用例持久引用该文件；
  - 结合页面快照给出 AI 智能定位推荐（隐藏的原生 `input[type=file]` 输入框也会被抓取进元素列表与探页快照，供上传步骤定位）；
  - 对失败步骤执行 **AI 失败诊断与定位修复** / 对话编辑用例，既有 upload 步骤原样保留、不允许 AI 新建或更换上传文件。
- **脚本与报告导出（经 `host.download`）**：
  - 预览并导出标准可运行 **Playwright Python (`pytest`)** 脚本压缩包（`.zip`，含 `test_*.py`、`conftest.py`、`requirements.txt`、`README.md`；upload 步骤生成 `set_input_files(...)`，引用的上传文件经 worker 反向 RPC `host.files.get` 取回、随压缩包打包到 `files/` 目录（脚本通过 `__file__` 定位，保持同级存放）；文件已被删除或宿主不支持基座文件服务时，响应的 `warnings` 列出缺失文件、脚本对应步骤生成显式失败的断言，不静默跳过；secret 变量自动改写为环境变量读取；步骤 value/expected/定位器里**手填的明文凭据**也会按环境密钥复查，命中即改写为环境变量读取并在预览顶部提示，不会原样写进导出文件；以 URL 编码形态（`quote` / `quote_plus`）手填的凭据同样改写，运行时按原编码形态还原，URL 结构与参数边界不变（WHTEST-1177）；`role` 定位器冒号前的角色名与可访问名称一样过密钥复查（WHTEST-1156））；
  - 导出用例 CSV（UTF-8 带 BOM，防公式注入）与自包含 HTML 执行报告（内联样式；**每一步的截图都嵌入**，WHTEST-2238）：worker 只出文本骨架（受 T1 单帧预算约束），每张截图以 `wht-shot:<artifactId>:<sizeBytes>` 占位，插件页面逐张取回后填充——原图合计在宿主 `host.download` 的 20 MiB 上限内就嵌原图，否则按张数均分预算、用 canvas 生成统一档位的 JPEG 缩略图（中途预算吃紧换更小档位接着编）；取不到 / 嵌不进的那张以占位图顶上，不留断图也不静默消失；文本骨架本身超预算时省略尾部用例并在报告顶部明示。截图的图注对回步骤：报告与执行详情里都写「步骤 N · 步骤描述」，不再是产物文件名（对不回步骤的沿用存储的展示名）。
- **跨插件互操作与 AgentScope 工具**：
  - 弱依赖 `optionalConsumes` 消费 `com.wharttest.test-cases`（`cases.list@1`、`cases.get@1`）与 `com.wharttest.requirements`（`requirements.list@1`），提供方不可用时自身照常运行；
  - 对外 `exports`：`cases.list@1`、`cases.get@1`、`suites.list@1`、`runs.list@1`；
  - 注册 AgentScope 只读工具：`list_ui_cases`、`get_ui_case_detail`、`list_ui_suites`、`list_ui_runs`；
  - 项目概览卡片（`project.overview.card`，自由网格里最小 1×1，按宿主给的跨格数适配紧凑 / 常规两档）。

## 旧环境数据的兼容（升级）

- 环境页签与 `environments/*` 的增删改接口已下线。升级前建在插件库 `environments` 表里的记录原样保留、不再写入，也不再当作执行环境读取：调用带了 `environmentId` 而宿主没有注入环境（旧环境 id、已被删除的项目环境）时一律回 `environment_missing`，不回落；用例里有相对路径而没有环境时，发起执行在启动浏览器之前就被拒绝。
- 页面启动时只读一次旧环境的名称与地址（`migration/legacy-environments`，变量连查都不查），给一条可关闭的迁移提示（只列名称与地址）。旧环境按名称（不分大小写）、再按地址对应到项目环境；旧默认环境对不上就标「环境缺失」并指路「项目配置 › 环境」，不替用户挑别的环境，也不自动搬迁到基座（那需要基座的环境管理权限）。
- 旧执行记录里的环境名是当时插件环境的快照，执行节点一栏为空（那时还没有节点口径）。
- 页面偏好（上次选的执行节点 / 环境、迁移提示已读）按人记在插件自己的 KV 存储里（`plugin.store.*`，宿主按当前登录用户隔离命名空间、键按项目区分）；写不进去（只读项目、旧宿主）时退回本次页面会话的内存。
- **用例目录归属的升级**（启动时自动、幂等）：`ui_cases` 原地补 `module_id` 列，按模块名回填到同名目录行；`ui_modules` 的「项目内唯一」表约束重建为「同一上级下唯一」索引（目录行与 id 原样搬迁）。之后的每次启动只补极少数漏网行（滚动升级期间旧版本 worker 写入的只有模块名的行、`module_id` 指向已不存在目录的悬空行）。

## 数据隔离与安全边界

- 全部业务数据存储在 `WHARTTEST_PLUGIN_DATA_DIR/ui_automation.sqlite3`（SQLite WAL），截图存储在同级 `artifacts/` 目录；全部表按 `(tenant_id, project_id)` 严格隔离，页面/用例/套件/执行记录绑定 `project_version_id`。版本范围（当前版本 / 全部版本）由宿主顶栏的版本切换器统一管控、经 `host.context.versionScope` 下发，插件页面不自带开关：当前版本范围的读操作带 `projectVersionId`，「全部版本」带 `allVersions=1`。
- 出网守卫（`outbound.py` + `outbound_proxy.py`）受**项目出网白名单**管控（WHTEST-948，与接口测试插件 WHTEST-826 同一套语义）：清单声明 `outbound:http`，宿主转发调用时把项目策略的白名单注入 `_host.outboundTargets`（请求里伪造的 `_host` 会被宿主整键剥掉）。管控分三层：① URL 抓取与用例 `goto` 的导航目标先过 `validate_url`；② 页面发起的每个请求经 Context 上的 `context.route` 守卫；③ 浏览器全程经**本地强制代理**出网（仅绑定 127.0.0.1 临时端口、随引擎会话生灭、无 bypass——Playwright 默认 `<-loopback>` 覆盖使回环目标也走代理，另以 `--disable-quic` 封死 HTTP/3 / WebTransport 的 UDP 旁路）：Chromium 对服务器重定向（301/302/307/308）的后续请求不触发请求拦截、`page.route` 也不匹配 WebSocket，这两条路由守卫覆盖不到的链路由代理在 CONNECT / 绝对形式请求阶段逐一判定后才放行（WHTEST-1060 / 1061），且代理只连接**已判定过的地址**，判定与连接之间的 DNS 重绑定也无法放宽访问。条目为 IP / CIDR / 精确主机名，**白名单为空或未配置 = 一切浏览器访问被拒绝**（回 `target_not_allowed`，文案提示管理员去项目配置加白名单），回环与内网没有豁免。白名单之前另有一道禁区（`target_blocked`）：`169.254.0.0/16`（云元数据）、`100.100.100.200/32`、`fe80::/10` 等链路本地 / 多播 / 保留网段及其 IPv6 嵌入写法，任何白名单条目都放不开；其余约束不变——导航仅放行 `http://` / `https://`，禁止 `file://`、`javascript:` 等协议与内嵌凭据（`ws://` / `wss://` 按同一套主机规则判定）。批量执行的白名单按启动那一刻的策略取，执行中途改白名单不影响进行中的这一轮。
- 拦截可观测（WHTEST-1062）：守卫与代理的每次拒绝都经 `redact_url` 脱敏、按主机去重记入会话级拦截日志（首次拦截同步写 stderr），步骤 / 用例结果带 `blockedRequests`（主机、脱敏 URL、原因、次数）；步骤或用例失败时消息附「N 个请求被出网白名单拦截：<主机列表>；请联系管理员在项目配置的『出网白名单』中添加这些目标后重试」，`goto` 与 URL 抓取落在 `chrome-error://` 一律按失败处理，不再静默 passed（WHTEST-1062 / 1149）：有拦截记录时消息附上面的提示；只有后台遥测类拒绝或纯网络失败、没有可见拦截记录时，按「页面落在浏览器错误页，导航未成功」报失败。
- 代理资源上限（WHTEST-1150 / 1165）：强制代理按 64 KiB 分片流式转发，请求体与响应体无论何种分帧（Content-Length / chunked / 连接关闭终止）单条累计上限均为 256 MiB、单个 chunk 不超过 16 MiB，内存占用与 body 大小无关；声明超限的上传回 `413`（不接触上游）、声明超限的下载回 `502`（不带真实响应头），未声明长度的流超限即切断连接。并发连接最多 64 个（高于 Chromium 单代理 32 socket 的自有上限），超出直接回 `503` 而不是无限起线程。代理自身的这类拒绝带 `X-WhartTest-Proxy-Reason` 响应头、每种原因在 stderr 记一行；处理线程出现非预期异常时仍 fail-closed，只记一行结构化日志、不再打印 traceback（异常文本可能含请求数据）。
- 浏览器并发上限（WHTEST-965）：同一 worker 进程服务所有项目，「同项目单活跃 run」之外另有 **worker 级浏览器槽位上限**（默认 4，环境变量 `WHARTTEST_UI_MAX_CONCURRENT_RUNS` 可调 1–8）：超出上限的 run 保持 `queued` 排队（可随时取消），「检查 URL」等待至多 15 秒后回 `browser_busy` 提示稍后重试，避免多项目并发各起一个 Chromium 压垮宿主。无图形显示（DISPLAY / WAYLAND_DISPLAY 均未设置）的环境以有头模式（headless=false）启动会直接给出「请改用无头模式」的明确错误，不再抛难懂的 Chromium 异常。
- Chromium 沙箱（WHTEST-963）：浏览器加载的是不可信外部页面，**支持沙箱的环境默认启用 Chromium OS 沙箱**（非 root 且允许非特权用户命名空间的 Linux、Windows / macOS）；root 容器或内核禁用 userns 时沙箱无法运行，保留 `--no-sandbox`（探测认为可用但启动失败且错误指向沙箱时，也会自动回退一次并在 stderr 告警）。**部署取舍明示**：生产容器请以非特权用户运行 worker / 浏览器并启用用户命名空间，以恢复沙箱这层纵深防御；`WHARTTEST_UI_CHROMIUM_SANDBOX=1/0` 可强制开关。出网白名单与强制代理不受沙箱开关影响。
- 截图产物治理（WHTEST-962）：「检查 URL」的 inspect 截图没有可删除的 run 记录，按项目保留**最新 100 张且不超过 7 天**，每次 inspect 保存时自动裁剪（只动本项目的 inspect 产物；run 产物仍由删除执行记录联动清理）；写文件后插库失败会回滚已写文件，超过宽限期的无主孤儿文件一并清扫，artifacts 目录不再无限增长。
- DNS 判定缓存（WHTEST-1063）：子请求 / 代理的域名解析用 **1 秒**短超时（导航目标仍 5 秒），超时按拒绝处理；**失败结果也缓存 30 秒**，慢 / 无 DNS 环境下同一不可达主机只等一次，不会每个资源都等满超时拖死 `goto`；一次执行（全部用例 context）与强制代理共享同一份 DNS 缓存，同主机并发请求合并为一次解析。缓存只影响判定速度，不放宽任何白名单决策。
- 权限全部在 `wharttest.plugin.yaml` 的 `entry.actionPermissions` 中显式登记（`project.view` / `project.write` / `plugin.manage`）。
