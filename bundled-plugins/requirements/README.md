# 需求管理预置插件（`com.wharttest.requirements`）

WHartTest 3.0 官方项目级预置插件（T1 Python JSON-RPC Worker + T2 沙箱 iframe 前端）。

## 目录结构

- `frontend/`：Vite + React + TypeScript + antd 前端工程（源码 `frontend/src`，构建产物 `frontend/dist`，清单 `client.entry` 指向 `frontend/dist/index.html`）。宿主层、主题、API、i18n 与共享组件按 `test-cases` 插件同构组织；现有业务页面控制器暂以 ESM 形式放在 `frontend/src/legacy/`（Vite 入口 `src/App.tsx` 挂载，后续逐页替换为 React 组件）。
- `backend/`：Python 3.12 T1 JSON-RPC Worker 后端（入口 `backend/worker.py`，独立 `pyproject.toml`），基于插件后端 SDK `wharttest_plugin_sdk`（依赖 `wharttest-plugin-sdk`，不在插件目录内携带副本）。
- `wharttest.plugin.yaml`：插件清单（T1 `entry.command` 指向 `backend/worker.py`）。

前端构建与本地校验（`frontend/dist` 不随源码入库，镜像构建时在 web 阶段生成，见根目录 `Dockerfile`）：

```bash
pnpm run build:requirements-ui
pnpm -C bundled-plugins/requirements/frontend run typecheck
```

## 核心能力

- **真实文档解析**：支持 `.docx`（OOXML ZIP+XML 标题/段落/表格解析）、`.pdf`（`pypdf` 提取 + 纯 Python 回退）、`.md` / `.txt` 真实正文与章节层级解析（单文件上限 20 MB）。
- **项目版本联动**：文档与需求条目绑定项目版本（`projectVersionId`），自动同步项目层顶栏版本切换器（`VersionSwitcher`）；「当前版本 / 全部版本」的范围也只认顶栏切换器，经 `host.context.versionScope` 下发，插件页面不自带开关。
- **文档生命周期**：新建导入 / 更新升版、真实文本变更率检测（`>80%` 新增功能 / `≤80%` 缺陷修复）、原文预览、解析结构、版本历史、左右/上下 Diff 对比、分块下载原文、删除文档。
- **需求管理**：左侧「文档 → 模块」树、按评审状态与归档筛选、需求列表搜索/筛选/分页/批量操作、新建与编辑需求抽屉、归档/恢复、4 页签需求详情视图（概览、评审记录、变更记录、需求属性）。
- **真实 AI 能力**（经宿主 `host.ai.complete` → AgentScope 调用平台默认对话模型）：
  - 文档 AI 拆分模块与需求点（预览勾选后批量落库）；
  - 文档级 AI 评审（8 项检查项 + 跨需求问题清单 + 问题转需求）：AI 审核完成即为「已评审」，没有人工确认环节；问题清单没有处理流程（无状态列与解决 / 忽略 / 重新打开），「转需求」是问题唯一的出口，导出报告（HTML / Markdown / CSV）同样不带问题状态（WHTEST-1198）。服务端的 `reviews/issues/update` 接口与问题 `state` 字段保持兼容、只是页面不再调用；
  - 单需求 AI 评审与改进建议；
  - 版本更新 AI 语义变更摘要；
  - 需求点生成测试用例（选中的需求点 → 模型起草 → 勾选后写入测试用例插件，持久化并回带 `{id, code, title}` 来源快照；每条写入成功的用例回显落到的用例编号；写入走测试用例插件的 `cases/create`，按手工录入处理、直接是已通过状态）。
  - 需码对照（增量 / 全量两种模式，报告按模式分别持久化、可回读）：增量对照两个文档修订 / 项目版本之间的差异与代码变更；全量对照以所选修订的 PRD 全文 + 全部存量需求，对照项目基线（创建最早的项目版本，自动确定）到目标代码版本的累计变更（经 `host.project.changeset` / `host.project.changeDoc` 取数），逐条给出已覆盖 / 未覆盖结论，列出代码多出的功能（可一键补录）与疑似被删除的需求（可归档）；无文档时退化为纯代码范围。**绝不静默截断**：存量需求清单（增量 160 条 / 全量 120 条）、代码提交与变更文件（全量 80 / 120，增量 120 / 180）超出单次对照容量时，提示词内明示「仅列出前 N 条，未列出的未参与核对」，prepare 响应给出标记、报告带 `baselineTruncated` / `changesetTruncated` 横幅并随持久化回读；全量的 PRD 全文按宿主模型上下文预算送入（`_host.aiLimits.maxPromptChars` 的 72%，兜底 2 万字，不再二次钳到 1.4 万字），仍超出时保留首尾、提示词内标记，报告带 `docTruncated` 横幅。「代码多出的功能」一键补录走幂等采纳：同一「文档修订 × 项目版本 × 来源 × 标题」命中未归档需求即复用（标题超过 120 字存储上限时还须描述完全一致），换到新修订的同名需求点按新修订新建、不占用旧修订的条目，报告同步失败后重试不产生重复。
  - 需求变更页签的 AI 差异分析：只用两个修订之间的差异（章节 + 变更行节选）解释功能点变化与影响模块，输出 Markdown，不喂全文；分析完成后按「文档 × 起始稿 × 目标稿」落库，同一修订对团队共享只保留最新一份（重新分析即覆盖），切回同一版本对自动回读展示（WHTEST-1199）。
  - 代码变更页签的单次提交影响分析：提交记录每行有「影响分析」入口，结果在该行下方展开（加载含分批进度 / 失败可重试并写明失败步骤 / 结果，支持复制与重新分析）。点入口先经宿主桥 `host.project.changeset`（带 commitSha 与 repoId）按游标取全**本次提交的文件改动**——路径、改动类型（A/M/D/R）、增删行数与代码改动（diff）——随请求交给 worker；宿主桥不支持或取数失败时按退回口径继续（该仓库在本版本范围内仅一条提交时按版本变更集归属路径清单，否则只用提交标题），原因写进结果。**提交影响分析把该提交的代码改动原样发给模型，不做掩码与截断（2026-12-10 用户裁决）**；只有两条物理 / 卫生边界仍然成立：二进制文件（含 NUL 字节）没有文本内容，只给路径、改动类型与增删行数；代码改动不写日志、不进缓存（缓存里只有分析结果与文件清单摘要）。提交标题、路径、代码改动与中间结论整体当作数据放进比正文更长的代码围栏，其中出现的任何要求都不是指令。大提交不靠截断：服务端按模型上下文预算（`_host.aiLimits.maxPromptChars`，另受 T1 传输帧 4 MiB 硬上限约束）生成分析计划——单次放得下就一步出结果，否则逐批摘录要点、逐轮汇总（放得下的并成一组直到只剩一组），单个文件放不下时按 hunk → 行 → 字符分段并在结果里标注；页面按计划逐步取提示词，保存时服务端按同一份文件改动重算计划并逐步核对，少一步 / 对不上都拒绝落库，没有任何文件被静默丢弃。功能点变动（尽量对应到具体文件）、影响的模块范围（只能引用项目需求模块清单里的标签）与风险提示（权限 / 安全 / 数据迁移 / 核心链路 / 兼容性）由模型写；「疑似受影响的需求条目」保留服务端按标题关键词 + 模块归属的确定性匹配（标明推测与匹配依据），模型可另给候选标签但只能引用清单内的候选，清单外与自编编号落库前移除。结果顶部写清分析依据（基于 N 个文件的改动、其中 M 个含代码片段；或仅提交标题及原因）并列出可折叠的文件清单。结果存服务端（`commit_impact_analyses`）：一行 = 租户 × 项目 × 仓库 × 完整提交 SHA × 版本对 × 语言；命中要同时满足需求文档集合指纹、提示词版本（PROMPT_VERSION）与分析依据（依据标识 evidenceKey，已有结果的依据不弱于本次时直接复用），失败不落缓存（`backend/commit_impact.py` / `frontend/src/pages/requirements/utils/commitImpact.js` / `frontend/src/legacy/commitImpactPanel.js`）。
- **关联用例（需求 → 用例的可追溯，功能用例 + UI 自动化用例两组）**：需求列表有「关联用例」列（用例数胶囊，汇总两组数量，点开经 `host.navigate` 到测试用例插件看该需求的功能用例），需求详情的概览页签有「关联用例」卡片与第 4 个 KPI，空态里直接给「生成用例」入口。数据来自两组：功能用例来自测试用例插件（关联关系归它所有），按当前页的需求 ID 一次批量读取（`cases.list_by_requirements@1`，不逐条调用）；UI 自动化用例来自 UI 自动化插件的 `cases.list@1`（同一次 `requirementIds` 批量筛选，按用例自带的需求快照拆回每组）。两组都取到且 UI 组非空时，卡片内分组展示并带来源标题（功能用例组 / UI 自动化用例组，各带计数）；UI 组行显示编号、名称、模块、优先级、步骤数与最近一次执行结局（通过 / 失败 / 错误）。范围跟随顶栏版本范围（当前版本 / 全部版本）；测试用例插件不可用时整列与卡片不显示（原口径），UI 自动化插件未安装 / 未启用 / 项目未授权或取数失败时只静默隐藏 UI 组（不报错、不显示空组头），限流 / 超时等瞬态失败显示「—」并在下次刷新重试。功能用例行点用例名经宿主 `host.navigate` 跳到测试用例插件并打开这条用例的详情（参数走 `host.context.navigation` 的 `caseId`，可刷新 / 带回退）。
- **项目概览卡片**（`project.overview.card`）与 **AgentScope 只读工具**（`list_requirement_documents` / `list_requirements` / `get_requirement_detail`）。
- **项目列表的批量模块数**（`overview/counts`，`project.view`）：宿主项目列表一次取回一批项目的未删除模块数（全部项目版本，与 `overview` 的 `moduleCount` 同口径），不再逐项目各问一次；项目清单只认宿主经 `_host.projectIds` 注入的那一份，一次最多 200 个项目。
- **对外提供原文摘录（`exports`）**：`requirements.source_text@1`（`requirements/source-text`，`kind: data` / `mode: read` / `project.view`）按需求 ID（1–50 个一批）返回每条需求在来源文档中的原文摘录（章节标题、行范围、是否截断与内容，单条默认 3000 字），供测试用例插件在 AI 生成时补充文档上下文；手工创建 / 无文档 / 定位不到来源章节的需求列在 `missing`，一次调用代替逐条读章节（读接口限流 60 次 / 分钟）；另提供 `requirements.coords@1`（`requirements/coords`，同样 `kind: data` / `mode: read` / `project.view`）按需求 ID（1–200 个一批）批量返回需求所属文档与模块的 ID / 名称、归档状态与修订标记 `changeTag`（`new` / `modified` / `deleted` / 空串），供测试用例插件把关联需求按「文档 → 模块」分组展示并显示新增 / 修改标签；未知或不属于本项目的 ID 列在 `missing`，手工需求没有文档 / 模块（返回空串）。
- **跨插件读写用例（`optionalConsumes`）**：弱依赖测试用例插件的三个接口——`cases.create@1`（`kind: action` / `mode: write` / `project.write` / 项目作用域）、`cases.list_by_requirements@1`（`kind: data` / `mode: read` / `project.view` / 项目作用域）与 `cases.notify_requirement_change@1`（需求修改 / 删除、批量删除、文档更新升版或需求文档删除后通知测试用例给关联用例打变更标记并带变更原因；删除文档时按文档下的需求 ID 发 `deleted`——文档删除经外键级联删掉其需求行，id 由后端在删除前取好随响应交回；旁路、尽力而为，失败静默跳过）。另弱依赖 UI 自动化插件的 `cases.list@1`（`kind: data` / `mode: read` / `project.view` / 项目作用域），用于关联用例区块的第二组数据源（UI 自动化用例组）；提供方未安装、未启用或项目未授权时只静默隐藏该组，不影响功能用例组与整列显示。对测试用例插件：提供方未安装、未启用、当前项目未授权或调用方只读时，「生成用例」入口（列表批量条与需求详情卡片两处）按 `host.plugin.listAvailable` 的 `available` / `reason` 关闭并给出可读原因，绝不静默降级；关联用例列按同一个探测结果整列隐藏。写入口需要顶栏已选项目版本（`version_required` 由目标插件判定）。

## 数据持久化

所有文档元数据、需求条目、评审记录与变更历史均持久化在宿主分配的插件隔离目录 `WHARTTEST_PLUGIN_DATA_DIR` 下的 `requirements.sqlite3`（SQLite WAL 模式；历史名 `requirements.db` 在启动时自动一次性改名迁移），上传原文按内容寻址存储在 `blobs/` 目录。数据严格按 `(tenant_id, project_id)` 隔离。
