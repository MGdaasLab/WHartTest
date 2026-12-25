# 预装插件目录 (`bundled-plugins/`)

将需要随项目部署包默认携带的 T1/T2 插件放入此目录后，控制面启动时会自动扫描并注册到「插件中心」：

- **支持的放置形态**（二者皆可）：
  - 解压后的插件源码目录（内含 `wharttest.plugin.yaml` 或 `wharttest.plugin.yml`）
  - 打包好的离线插件压缩包（`.zip` / `.tar.gz` / `.tgz` / `.whl`）
- **默认状态**：首次部署自动进入「已安装 · 已启用（默认开启）」状态，管理员可在插件中心随时启用 / 停用。
- **卸载保护**：通过本目录预置的插件在插件中心与后端接口均禁止卸载与在线覆盖/回滚，随部署版本统一升级；从本目录移除后，下次重启即恢复为普通可卸载状态。
- **路径覆盖**：可通过环境变量 `WHARTTEST_BUNDLED_PLUGINS_DIR` 指向自定义挂载目录；设为 `none` / `off` / `disabled` / `0` 时跳过扫描。
- **纯净基座约定**：如需保持零内置部署，可将此目录清空或设为 `WHARTTEST_BUNDLED_PLUGINS_DIR=none`。当前仓库内置 `voice-input/`（语音输入插件 `com.wharttest.voice-input`）、`requirements/`（项目级需求管理插件 `com.wharttest.requirements`）、`test-cases/`（项目级测试用例插件 `com.wharttest.test-cases`）、`api-testing/`（项目级接口测试插件 `com.wharttest.api-testing`）与 `ui-automation/`（项目级 UI 自动化插件 `com.wharttest.ui-automation`）源码目录作为默认随项目部署的预置插件（默认开启，可随时在插件中心开启/关闭，不支持卸载）。

## 开发预置插件时的对接注意事项

这几点都是宿主的既有规则，新写插件时最容易踩；详细契约见 `docs/前端插件契约.md` 与 `docs/核心契约规范.md`，可运行的参照是 `test-cases/`、`api-testing/`（T1 worker + T2 iframe）。

**加载与后端 worker**

- 控制面**启动时**把每个插件目录整体拷进存储目录，之后按内容指纹比对：改了插件里的任何文件都要重启控制面才生效。插件只能用自己的文件，不能 import 兄弟插件；同目录的 Python 模块按顶层名 import，别与标准库 / 已装的包重名。
- worker 的 stdout 只能是 JSON-RPC 行（一行一个 JSON），日志打 stderr。环境变量是白名单，拿不到平台凭据；可写目录只有 `WHARTTEST_PLUGIN_DATA_DIR`。
- **单个响应最多 1 MiB**：超了宿主直接结束 worker 进程。大结果要分页、请求 / 响应预览要小、导出文件解码后控制在约 600 KB。
- 宿主对同一个插件的调用是**串行**的，单次超时是清单里的 `entry.timeout`（最长 120 秒）：批量任务必须「立即返回 + 后台线程 + 页面轮询」。
- `entry.actionPermissions` 是失败关闭的：每个 action 都要登记，没登记的一律要求 `plugin.manage`。
- 宿主会剥掉客户端传的 `_host` 再注入已认证的 `tenantId` / `projectId` / `userId`，worker 只信这一份。
- **后端 SDK**：`plugin-devkit/backend-sdk` 的 `wharttest_plugin_sdk` 封装了 T1 Worker 协议主循环（`PluginWorker`）、`_host` 上下文（身份 / `aiLimits` / `aiJob`）、通知队列（`NotificationQueue` / `ctx.notify`）、项目出网守卫、密封原语与数据目录。它以 `wharttest-plugin-sdk` 包随控制面安装（本地 `uv sync`、镜像 `uv pip install --system ./plugin-devkit/backend-sdk`），插件后端只声明依赖、从运行环境导入，不把 SDK 源码拷进插件目录（参照实现：`test-cases/backend`）。

**密封原语（secret 落盘加密，WHTEST-827）**

需要把 secret 值落盘的插件用这套宿主原语，不要自己明文存、也不要自己造加密：

- **变量**：宿主给每个 T1 worker 注入环境变量 `WHARTTEST_PLUGIN_SEAL_KEY`——主密钥按插件派生的数据密钥（`HKDF-SHA256(主密钥, salt=plugin_id, info="plugin-seal-v1")` → 32 字节 → base64）。不同插件派生不同的钥：一个插件的 worker 解不开另一个插件落库的密文；worker 拿到的永远只是派生钥，主密钥不出宿主进程。
- **格式**：密文存 `enc:v1:` + base64(nonce ‖ ciphertext‖tag)（AES-256-GCM，随机 12 字节 nonce，`cryptography` 库的 `AESGCM`）。读的时候只对带 `enc:v1:` 前缀的值解密；不带前缀的按旧明文原样返回——存量数据一次性兼容，不做迁移脚本。解密失败同样按原样返回，绝不抛错打断读路径。
- **失败关闭**：缺 `cryptography` 库、或没拿到注入密钥（主密钥不可得的部署不注入）时，保存**新 secret 值**直接报错（错误码 `seal_unavailable`，文案说明缺少加密组件），绝不静默回退明文；「留空 = 保持原值」的既有语义不受影响——保持原样走的是存量字节，不需要密封原语。参照实现：SDK 的 `wharttest_plugin_sdk.seal`（`plugin-devkit/backend-sdk`）+ `api-testing/backend/store.py`。
- 依赖声明：插件清单 `requires.packages` 写 `cryptography>=44`（宿主 plugin-venv 继承基座依赖，通常已满足，无需联网安装）。
- 密钥不进日志、不进操作日志、不进任何 API 响应；测试需要断言时只断言存在性与摘要（SHA-256 前缀），不回显原值。

**前端页面**

- **改了前端源码必须重建 dist 才生效**：插件页面加载的是 `frontend/dist` 构建产物（控制面启动时把插件目录整体拷入存储副本，运行中服务静态托管该副本）——改了 `src` 源码后必须重新构建（`vite build`），并让存储副本拿到新产物（重启控制面重拷，或按 dev 同步流程更新副本），再刷新页面；宿主 apps/web 同理（改源码后 `pnpm build:web` 重建 `apps/web/dist`）。排查「改动不生效」先查 dist 是否重建与副本是否同步。
- 页面跑在 `sandbox="allow-scripts"` 的 iframe 里（没有 `allow-same-origin` / `allow-forms` / `allow-downloads`，都是红线）：不能 `fetch`；**表单的 submit 事件不会触发**——保存 / 提交按钮一律 `type="button"` + click，回车用 keydown 自己接；**不能自己触发下载**，导出文件走桥接方法 `host.download`（清单 `client.apiAllowlist` 精确声明）。
- 颜色只用宿主经 `theme` 消息推送的设计变量（`_theme.scss` 的实时值，按原名，如 `var(--surface)` / `var(--border)`），不自己写一套明暗色值。`plugin-devkit/frontend-scaffold/public/` 的 `bridge.js`（桥客户端）与 `theme-fallbacks.css`（从 `_theme.scss` 导出的回退表）每个插件随自身复制一份，可以直接拷用；api-testing 的 `frontend/` 与 test-cases 的 `frontend/` 都是这套脚手架的实例。
- 输入框 / 多行输入照宿主 `_theme.scss` 的 `.input` / `.textarea`：一律 32 高、6px 圆角，静止 `--input-border` + `--input-bg`、悬浮 `--border-strong`、聚焦 `--accent` + `0 0 0 3px var(--accent-soft)`（用 `:focus`）；能输入的东西（含表格单元格里的）静止时就要有描边和输入底色，只读展示才用淡边 + 次级底。
- 下拉框是自绘组件，不用原生 `<select>` 的样子：每个插件带一份逐字相同的 `ui/dropdown.js`（`<script src="dropdown.js" data-prefix="at">`，前缀各插件自己给），它把页面里的原生 `<select>` 换成宿主顶栏「版本切换」同款的「触发器 + 浮层菜单」——原生 select 留在 DOM 里当数据源（取值、改选项、`change` 都照旧），紧跟着插入一个带同样类名的 `<button>` 当触发器，业务代码不用改；样式对齐 `app.scss` 的 `.select-shell` / `.project-dropdown` / `.project-option`（`--border` 描边 + 卡片底与阴影，展开品牌描边 + 浅底环，浮层 8px 圆角，选中项品牌浅底 + 圆点）。新写的下拉照常写 `<select class="x-select">` 就会自动接上；不要给原生 select 自己画箭头，也不要假设它可见（量尺寸、做定位请找它后面的触发器）。
- worker 调不了模型：短调用由页面经 `host.ai.complete` 发起（清单声明），长任务交给服务端 `aiJobs.driver = server` 的 runner；worker 负责准备提示词（含给模型的工具）与收尾。页面调用不要传 `maxTokens`。一次 40 秒到 2 分钟很正常，等待态要有计时和提示。
- 面向模型的工具走清单顶层 `aiTools`（`name` / `action` / `mode: read | write` / `inputSchema`）：注册成平台工具 `wharttest__plugin_<id>__<name>` 后，平台 AI 对话可直接调用；服务端生成任务可以声明 `aiJobs.tools`（只能列本插件 `aiTools` 里的工具）与 `maxToolIters`：runner 逐条校验声明、注册归属、发起人动作权限、项目写策略与工具审批规则，通过后把这些工具挂进回合，并在回合内只免去「默认策略」造成的审批（管理员显式的禁止 / 需审批照常生效）；回合按非交互运行，出现被拒绝的工具调用整批失败。模型经 `aiTools` 调 worker 不经过 HTTP 动作门，宿主用注入的 `action_authorizer` 在调用前复核同一套动作权限。消费方在 `consumes` / `optionalConsumes` 里声明 `aiTools: true` 时，还能把提供方的只读工具挂进自己的 AI 回合。注册后的工具同平台内置工具一样出现在「MCP 服务器」清单里，外部 agent 经 `/mcp` 调用时受 MCP 授权范围与平台工具审批策略约束（写工具需写范围）。参考：接口测试开放 10 个（6 读 4 写），测试用例开放 4 个（2 读 2 写，生成任务与平台对话共用；消费方只能挂它的只读那两个）。
- 宿主级的失败（缺权限 403、项目未授权、模型未配置等）到页面时是 `err.code === 'INTERNAL_ERROR'`、只带 message。

**插件之间有关联但不要强关联**

- 跨插件数据互通走 `docs/插件互操作契约.md` 的开放接口：提供方在清单顶层 `exports`（`kind: data` / `action`、入参出参 Schema、映射到自己的 action），消费方声明 `optionalConsumes`（弱依赖，推荐默认）——提供方未装 / 停用 / 项目未授权时消费方照常工作，入口自己藏掉。参考实现：需求管理导出 `requirements.list@1` / `requirements.source_text@1`（AI 生成时按需求批量取来源文档原文）等；测试用例经它选需求做用例的关联与 AI 生成（「关联需求」与 AI 生成的选需求入口只在 `host.plugin.listAvailable` 探测到可用时出现）并导出 `cases.list@1` / `cases.create@1` / `cases.list_by_requirements@1` 等；需求管理经 `cases.create@1` 写回生成的需求点用例、经 `cases.list_by_requirements@1` 按需求批量读回关联用例（需求列表 / 详情的「关联用例」），需求被删除 / 变动后可经 `cases.notify_requirement_change@1` 通知测试用例给关联用例打上变更标记；接口测试导出 `apis.list@1` / `tests.list@1` / `scenarios.list@1` / `runs.list@1`，并可选消费测试用例插件的 `cases.list@1`（页面选中用例后只关联编号 / 标题 / 模块 / 优先级 / 状态快照，提供方不可用时「关联测试用例」入口隐藏、其余功能照常）；接口测试还导出一条写接口 `links.notify_change@1`，测试用例的页面在用例被改 / 被删之后调用它，让接口测试里关联了这些用例的测试项 / 场景打上变更标记（反方向的「上游变了，下游标出来」，同样是弱依赖）。
- T2 页面调用前要在 `client.apiAllowlist` 精确声明 `host.plugin.call` / `host.plugin.listAvailable`（不与其它方法互相隐含）；未声明的消费关系在网关第二道门就被拒（`plugin_interop_not_declared`），`ok: false` 归一成 `plugin_interop_target_error`。
- 跨实例迁移、离线归档这类文件场景，页面上不提供文件导入 / 导出入口，要面向用户开放时放在数据源头插件（如需求管理）身上做。

**项目级插件**

- `client.scope: project` 的插件除了在插件市场启用，还必须在**项目管理里对本项目显式授权**才可用（默认拒绝）；授权成「只读」时宿主拦掉所有非 GET 请求。
- 版本范围只认宿主：顶栏版本切换器选「全部版本」时 `host.context.versionScope` 是 `'all'`（列表不按版本过滤），选了某个版本时是 `'version'`（只看 `versionId` 这一个版本的增量）。插件页面**不自带**「当前版本 / 全部版本」开关；旧宿主不带 `versionScope` 时按 `'version'` 处理。
- 页面调后端时读操作按范围带参数（当前版本范围带 `projectVersionId`，取自 `host.context.versionId`；全部版本不带或按各自 worker 的写法带 `allVersions`），写操作恒带 `projectVersionId`——「全部版本」下它是创建时间最新的非归档版本，新建的内容进它。项目可能没有版本，这时写入口置灰并提示先建版本。

**测试**

- 照 `tests/test_test_cases_bundled_plugin.py` 的写法：测试里加载插件模块要给每个插件用独立的模块名（几个插件都有 `store.py`）；`conftest` 默认把预置目录设成 `none`，端到端用例要显式传 `bundled_plugins_dir`，并在启用后、调用前给测试项目授权。
- 页面自测用的假宿主，沙箱属性必须是真实的 `sandbox="allow-scripts"`，给宽了就测不出上面这些问题。

**项目概览指标（`overview.metrics`）**

四个项目级插件在清单顶层声明指标，项目概览的「添加图表组件」按目录列出、由基座统一画图（契约见 `docs/前端插件契约.md` §9）。
全部指标都认 `projectVersionId`（不带 = 全部版本）。2026-12-23 起目录按《质量指标》收口为 22 条（系统 2 条 + 插件 20 条，
对照表见 `docs/项目配置规范.md` §11）；插件侧口径：

| 质量指标 | 指标 id（插件） | 口径 |
|---|---|---|
| 需求总数 / 每个版本的需求数 / 需求变更率 | `requirements-total` / `requirements-by-version` / `requirement-change-rate`（需求管理） | 总数 = 全部版本活跃需求点；每版本数是跨版本 series（宿主注入版本清单出点）；变更率 = 范围内仍带变更标记（新增 / 修改 / 已删除）的需求点 ÷ 全部版本活跃需求点总数（每版本口径） |
| 需求覆盖率 | `requirement-coverage`（测试用例） | 被用例关联的需求点数（去重，带「已删除」标记的不计）÷ 活跃需求点数（分母 = 需求管理 `requirements-total`） |
| 用例总数 / 每个版本的用例数 / 优先级分布 / 评审覆盖率 / 采纳率 | `cases-total` / `cases-by-version` / `cases-by-priority` / `case-review-coverage` / `case-adoption-rate`（测试用例） | 每版本数是跨版本 series；采纳率 = AI 生成用例里评审通过的比例（尚未评审的算未采纳） |
| 接口总数 / 单接口用例总数 / 平均每单接口用例数 / 单接口用例覆盖率 / 场景用例总数 / 接口场景用例覆盖率 | `apis-total` / `api-cases-single-total` / `api-cases-per-api` / `api-single-case-coverage` / `api-cases-scenario-total` / `api-automation-coverage`（接口测试） | 平均每单接口用例数 = 单接口用例数 ÷ 接口总数（计数均值，非百分比）；单接口用例覆盖率 = 已有单接口用例的接口数 ÷ 接口总数；接口场景用例覆盖率的公式是「接口自动化用例数（单接口 + 场景）÷ 功能用例数」（分母 = 测试用例 `cases-total`） |
| 执行通过率（接口单接口 / 接口场景 / UI 自动化） | `api-single-run-pass-rate` / `api-scenario-run-pass-rate` / `ui-run-pass-rate` | 已结束执行里的通过 ÷ 已执行（通过 + 失败 + 错误）；排队 / 运行中的没有结论、被跳过的没有执行，都不计；接口侧按条目类型（item / scenario）分开统计，两类加权即合并口径 |
| UI 自动化用例总数 / 覆盖率 | `cases-total` / `ui-automation-coverage`（UI 自动化） | 覆盖率分母 = 测试用例 `cases-total` |

- **「数据来源」分组名对齐《质量指标》的类型列**：系统来源在前端显示为「项目」，四个插件经清单
  `overview.name` 声明为 需求 / 用例 / 接口自动化 / UI自动化（缺省回落插件本名，`docs/前端插件契约.md` §9.1）。
- **分子分母跨插件的比率**在清单里声明 `denominator`：本插件 worker 只回分子，宿主按同一版本范围向对方插件取分母后合成
  ——T1 worker 之间不互通，不要为了算比率去读别的插件的数据。分母插件在本项目不可用时该指标不列出。
- **比率类指标回「`value` = 百分比、`total` = 100」**，分母为 0 时 `total` 回 `null`（仪表盘 / 进度条回落数字卡）；计数类 `total` 恒 `null`。
- **跨版本 series 指标**（`*-by-version`）按宿主注入的 `_host.projectVersions`（从旧到新）逐版本出点；
  不在清单里的版本（已删、超出注入上限）的需求 / 用例并进末尾「其它版本」点，序列合计仍等于总数。
- 没有提供的质量指标及原因：功能正确性、用例通过率、测试用例执行覆盖率（功能用例没有执行记录）；冒烟测试成功率
  （套件 / 执行记录没有「冒烟」标记）；测试计划按期完成率、测试进度偏差率（没有测试计划）；测试覆盖率（没有代码覆盖率
  数据）；自动化发现缺陷占比（没有缺陷模块）。
- 新增指标三处成对：清单 `overview.metrics` 声明、worker 供数表（各插件 `worker.py` 的 `_OVERVIEW_METRICS`）、
  取数口径的单测；各插件测试里有「清单 ↔ worker」漂移断言。

## 通知事件（任务结束提醒）

后台任务跑完 / 生成结束要提醒发起人时用这套：worker 把事件攒在**自己的内存队列**里，宿主每
`WHARTTEST_PLUGIN_NOTIFY_POLL_SECONDS` 秒（默认 3，见 `.env.example`）经可选方法
`notifications/drain` 来拉，过宿主的接入闸后走平台的通知链路（站内信 / 邮件，通知管理规范.md §11）。
插件**页面**自己要给当前用户发一条站内信，仍走 T2 桥的 `host.notify`——两者互不替代。

清单顶层 `notifications.events[]` 声明事件（只有 T1 可声明；参照 `api-testing/wharttest.plugin.yaml`）：

```yaml
notifications:
  events:
    - key: run.finished            # 小写点分，插件内唯一；进目录后的键是 <插件 id>/<key>
      title: 执行结束               # 中文标题（必填，最长 60）
      titleEn: Run finished
      level: info                  # info / warning / critical
      link: /api-testing           # 事件落在哪个页面：本插件页面路由的 path（相对路径，不带协议 / 主机 / 查询串）
      facts:                       # 最多 12 个；上报时没声明的事实键会被宿主丢弃
        - key: status
          label: 状态
          labelEn: Status
```

worker 要做三件事：

1. **线程安全的有界队列**：后台线程只往队列里 `put`，**绝不写 stdout**（stdout 只由主循环写应答帧，
   别的线程抢写会被宿主当成错帧丢掉）；队列满了丢最旧的一条并把丢弃计数 +1。
2. 在 `hello` 应答的 `methods` 里声明可选方法 `notifications/drain`。
3. 主循环里应答 drain：`{"events": [...], "dropped": <累计丢弃数>}`，取走的丢弃计数清零。

事件字段与接入闸的要点（宿主默认拒绝，逐条复核）：

- `actorId` 用 `_host.userId`（宿主注入的已认证用户）：发起人是个人路由的默认收件人；留空也可以，
  但**必须是在册的在用成员**，否则整条事件被丢弃（插件不能冒充别人）。
- `instanceKey` 是幂等键（同一事件 24 小时内只分发一次），形如 `run:r-1024`；每个事件都要带。
- 链接由宿主拼：项目级插件是 `/app/projects/<projectId>/p/<slug>`、平台级是 `/app/<页面 path>`，后面只接
  `linkQuery` 里以 `?` 开头的查询串（锚点不进链接）；查询串会交给页面的 `host.context.navigation`，
  要定位到具体对象就传 id（如 `?runId=<执行 id>`）。项目级插件还要带 `projectId`，且该项目存在、未归档、
  对本插件授权。
- 事件键必须与清单声明一致；没声明的键、没声明的事实、超长文本都会被清洗 / 丢弃（值按单行短文本
  处理，120 字符）。

后端 SDK 的 `NotificationQueue` 与 `PluginWorker` 已实现下面三件事（`ctx.notify(...)` 直接入队、
`notifications/drain` 由 Worker 应答），推荐直接使用；下面是供不用 SDK 时理解宿主契约的最小实现
（`test-cases/backend/worker.py` 已改用 SDK）：

```python
import threading
from collections import deque


class _NotificationQueue:
    """插件事件的内存队列：宿主来拉之前只进不出；满了丢最旧的并计数。"""

    def __init__(self, capacity: int = 200) -> None:
        self._capacity = capacity
        self._items: deque[dict] = deque(maxlen=capacity)
        self._dropped = 0
        self._lock = threading.Lock()

    def put(self, item: dict) -> None:
        # 后台线程只调用这里；绝不碰 stdout。
        with self._lock:
            if len(self._items) >= self._capacity:
                self._dropped += 1
            self._items.append(item)

    def drain(self, limit: int = 100) -> tuple[list[dict], int]:
        with self._lock:
            taken: list[dict] = []
            while self._items and len(taken) < max(1, limit):
                taken.append(self._items.popleft())
            dropped = self._dropped
            self._dropped = 0
            return taken, dropped


_notifications = _NotificationQueue()


def notify_run_finished(project_id: str, actor_id: str, run_id: str, name: str) -> None:
    # 在后台线程里任务结束时调用。
    _notifications.put(
        {
            "event": "run.finished",
            "instanceKey": f"run:{run_id}",
            "projectId": project_id,
            "actorId": actor_id,
            "targetId": run_id,
            "targetName": name[:120],
            "linkQuery": f"?runId={run_id}",
            "facts": {"status": "passed"},
        }
    )


# main() 的请求分支里：
#     elif method == "notifications/drain":
#         events, dropped = _notifications.drain()
#         _reply({"jsonrpc": "2.0", "id": req_id,
#                 "result": {"events": events, "dropped": dropped}})
# hello 应答的 methods 里带上 "notifications/drain"。
```
