# 平台 MCP 工具清单

按 WHartTest 内置注册表整理，实际可用工具以客户端看到的工具列表为准；写操作会真实落库，开发 / 测试任务中的资产落库按 SKILL.md §2 / §3 自动执行，高风险操作先确认。`*` 表示必填参数；除特别说明外内置工具都接受可选 `projectId`（省略时作用于用户当前工作区）。开发功能 / 接口或做测试时，除调用查询工具外，还要按 SKILL.md §2 把对应的需求、接口、用例、场景、套件和执行结果保存到平台。

**汇报真实**：创建资产不等于执行测试；只有实际调用了执行工具并返回结果才能写通过或失败，未执行就明确写「未执行」及原因。

**新增前先查重**：需求用 `requirement_view`；接口按 method + path（`api_testing_import_apis` 自动按此去重，插件用 `list_apis` / `get_api`）；功能用例用 `test_case_list`（插件用 `list_test_cases` / `get_test_case`）；接口用例 / 场景用 `list_test_items` / `list_scenarios`；UI 用例 / 套件用 `list_ui_cases` / `list_ui_suites`。已有则复用或更新，确认不存在再新建。

另外，已安装插件会经清单 `aiTools` 动态登记工具，名字形如 `wharttest__plugin_<插件id>__<动作>`（例如测试用例插件的 `…__create_test_case`、接口测试插件的 `…__run_cases`、`…__save_scenario`），以客户端实际看到的工具列表和描述为准。**插件动态工具的三点差异**：
- **项目作用域**：读取**当前 MCP 会话工作区**（与 Web 端当前项目解耦），不认入参里传的 `projectId`——调用前先确认当前会话工作区是目标项目，否则用 `wharttest__projects_switch` 切换。
- **版本参数**：宿主不自动填充默认版本，写工具（如 `create_test_case`）须显式传 `projectVersionId`（取自 `wharttest__project_versions_list` 的 `defaultVersionId`），否则报 `version_required`。
- **任务上下文限制与缺失删除**：部分工具描述里注明「仅在某生成/更新任务内可用」（如测试用例插件的 `delete_test_case`），MCP 直接调用会被拒；写操作落库后不一定有对应的 MCP 删除工具，写入前务必确认。


## 项目上下文

| 工具 | 读写 | 关键参数 | 用途 |
| --- | --- | --- | --- |
| `wharttest__projects_list` | 读 | `keyword` | 列出可访问项目，标出当前工作区 |
| `wharttest__projects_switch` | 写 | `*projectId` | 切换用户的当前工作区；只在工具不支持 `projectId` 时使用 |
| `wharttest__project_create` | 写 | `*name`、`key`、`description`、`testingNotes`、`template` | 创建新的空白项目（返回真实 `projectId`；创建后如需切到新项目再调 `projects_switch`） |
| `wharttest__nodes_list` | 读 | `status`（all/online/offline）、`keyword` | 列出当前账号可见的执行节点（含 `nodeId` / 在线状态 / `capabilities`），供接口 `run_cases` 与 UI 工具选节点；**平台级、无 `projectId`** |
| `wharttest__project_versions_list` | 读 | `includeArchived` | 版本列表与 `defaultVersionId` |
| `wharttest__project_version_create` | 写 | `*name`、`note` | 新建进行中版本（解除生成 / 落库的版本前置） |
| `wharttest__project_repos_list` | 读 | — | 项目关联的代码仓库（ID / URL / 同步状态），用于绑定本地仓库 |
| `wharttest__project_repo_tree` | 读 | `*repoId`、`ref`、`pathPrefix`、`keyword`、`offset`、`limit` | 浏览 / 搜索平台侧仓库目录 |
| `wharttest__project_repo_read_file` | 读 | `*repoId`、`*path`、`ref`、`startLine`、`maxLines` | 读平台侧仓库文件片段（本地有的仓库直接读本地） |
| `wharttest__project_version_changeset` | 读 | `versionId`、`baseVersionId`、`repoId`、`maxCommits`、`maxFiles` | 查询项目版本变更集（提交清单 + 改动文件路径清单），用于分析代码变更影响面 |
| `wharttest__project_commit_changes` | 读 | `*repoId`、`*sha`、`maxFiles` | 读取指定仓库单条提交的文件改动与代码 diff，用于精确识别受影响模块与接口 |
| `wharttest__project_environment_save` | 写 | `environmentId`（不传为新建）、`name`、`baseUrl`、`variables`、`mergeVariables`、`testAccounts` | 新建 / 更新执行环境 |
| `wharttest__project_environment_delete` | 写·高危 | `*environmentId` | 删除执行环境 |
| `wharttest__project_outbound_allowlist_add` | 写·高危 | `*targets` | 追加项目出网白名单（主机名 / IP / CIDR） |

## 需求

| 工具 | 读写 | 关键参数 | 用途 |
| --- | --- | --- | --- |
| `wharttest__requirement_view` | 读 | `id` / `code` 取单条；或 `keyword`、`moduleId`、`priority`、`reviewStatus`、`projectVersionId`、`page`、`pageSize`(≤50) | 需求详情（描述 / 验收标准 / 标签）或分页搜索，带 `changeTag` 变更徽标 |
| `wharttest__requirement_review_view` | 读 | `*documentId` | 需求文档已有的 AI 评审报告 |
| `wharttest__requirement_generate` | 写 | `content` 或 `documentId`、`projectVersionId` | 从 PRD / 描述拆解需求并落库 |
| `wharttest__requirement_document_import` | 写 | `content` 或 `*fileBase64` + `filename`，可选 `name`、`docType`、`versionLabel`、`projectVersionId` | 导入一份新的需求文档并落库（返回 `documentId` / `versionId`，不调用模型拆解） |
| `wharttest__requirement_document_upload_version` | 写 | `*documentId`、`content` 或 `*fileBase64` + `filename`，可选 `versionLabel`、`changeNote` | 给已有需求文档上传新修订版 |
| `wharttest__requirement_edit` | 写 | `*id`、`*changeTag`（new / modified / deleted / ""）及要改的字段 | 更新需求条目 |
| `wharttest__requirement_delete` | 写·不可恢复 | `*requirementIds`（1–100） | 永久删除需求 |
| `wharttest__requirement_review_generate` | 写 | `*documentId`、`dimensionId` | 对需求文档做 AI 评审并保存报告 |
| `wharttest__requirement_doc_dedupe` | 写 | `*documentId` | 评审问题清单查重合并 |
| `wharttest__requirement_diff_analysis` | 写 | `*documentId`、`fromVersionId`、`toVersionId` | 需求文档两个修订版的差异分析 |
| `wharttest__requirement_code_compare` | 写 | `mode`、`documentId`、修订对 / 版本对 | 需码对照报告并落库，返回 `impactedReqCodes` / `impactedRequirementIds` 与受影响需求明细 |
| `wharttest__requirement_commit_impact` | 写 | `*targetProjectVersionId`、`baseProjectVersionId`、`repoId`、`sha` | 逐提交代码变更影响分析并落库（单次 ≤10 个提交） |
| `wharttest__requirement_code_doc` | 写 | `*versionId`、`*base` | 两个项目版本间的代码差异说明（已有未过期文档会直接复用） |

开发新功能时，平台没有对应需求点就用 `wharttest__requirement_generate` 落库；已有需求先查再更新，避免重复。

## 功能测试用例与追溯

| 工具 | 读写 | 关键参数 | 用途 |
| --- | --- | --- | --- |
| `wharttest__test_case_list` | 读 | `keyword`、`module`、`priority`、`status`、`requirementId`、`projectVersionId`、`page`、`pageSize` | 搜索用例（编号 / 标题 / 步骤数） |
| `wharttest__test_case_get` | 读 | `caseId` 或 `caseCode` | 用例完整详情（前置条件 / 全部步骤 / 关联需求） |
| `wharttest__test_case_generate` | 写·异步 | `*requirementIds`、`projectVersionId` | 按需求生成功能用例；MCP 通道立即返回任务句柄 |
| `wharttest__test_case_job_get` | 读 | `*jobId`、`projectVersionId` | 轮询用例生成任务 |
| `wharttest__test_case_update` | 写 | `caseId` 或 `caseCode`，及 `title` / `steps`（整套替换）/ `requirementId`（合并关联）等 | 修改既有用例 |
| `wharttest__traceability_matrix` | 读 | `projectVersionId`、`requirementIds`、`requirementCodes`、`keyword`、`includeOrphans`、`maxRequirements` | 需求 → 功能用例 → 接口用例 → UI 用例四层追溯与覆盖缺口（支持直接传 `requirementCodes` 与 `includeOrphans=true` 盘点未关联存量用例）；**没有 `projectId` 参数**，作用于当前工作区 |

## 接口测试

| 工具 | 读写 | 关键参数 | 用途 |
| --- | --- | --- | --- |
| `wharttest__api_testing_import_apis` | 写 | `*items`、`projectVersionId`、`updateExisting` | 批量导入接口定义（按 method + path 去重） |
| `wharttest__api_testing_generate` | 写·异步 | `*mode`（apis / cases）、`apiIds`、`caseIds`、`environmentId` | 生成接口 / 场景用例并自测；MCP 通道立即返回任务句柄 |
| `wharttest__api_testing_job_get` | 读 | `projectVersionId`、`jobId` | 轮询接口用例生成任务 |

开发接口或接口定义变化后，用 `wharttest__api_testing_import_apis` 将接口同步到项目 / 版本；有接口测试要求时，用 `wharttest__api_testing_generate(mode='cases', apiIds=…)` 生成并保存用例 / 场景，并执行、保存结果。客户端可见接口插件工具时，可用 `save_test_item`、`save_scenario`、`run_cases` 等对应工具。

## UI 自动化

| 工具 | 读写 | 关键参数 | 用途 |
| --- | --- | --- | --- |
| `wharttest__ui_run_report` | 读 | `runId` 或 `runCode`（都支持 `latest`）、`includeSteps` | 执行报告；`includeSteps=true` 附失败步骤明细 |
| `wharttest__ui_run_start` | 写·执行 | `caseCodes` / `suiteCodes`、`engine`（playwright / whart-ui）、`nodeId`、`environmentId` | 发起一次 UI 执行；多个在线节点时会返回节点清单让用户选 |
| `wharttest__ui_run_cancel` | 写 | `runId` 或 `runCode` | 取消进行中的执行 |
| `wharttest__ui_goal_run` | 写·执行 | `*goal`、`environmentId`、`nodeId`、`maxSteps` | 不建用例，按自然语言目标直接驱动浏览器实测 |
| `wharttest__ui_case_generate` | 写 | `*environmentId`、`*nodeId`、`goal` 或 `caseIds` | 探真实页面后生成 UI 用例并落库 |
| `wharttest__ui_case_repair` | 写 | `*runId`、`*caseId`、`stepNo`、`note` | 修复失败的 UI 用例并重跑验证 |
| `wharttest__ui_case_edit` | 写 | `caseId` 或 `caseCode`、`*instruction` | 按自然语言修改一条 UI 用例 |
| `wharttest__ui_case_duplicate` | 写 | `caseId` 或 `caseCode`、`newName` | 复制 UI 用例 |
| `wharttest__ui_suite_save` | 写 | `*name`、`*caseCodes` | 按名称新建 / 覆盖 UI 套件 |
| `wharttest__ui_locator_suggest` | 写（不落库） | `intent`、`domSnapshot`、`url` | 推荐 Playwright 定位器 |
| `wharttest__ui_locator_fix` | 写 | `*caseId`、`*intent`、`stepId` 或 `stepNo` | 生成定位器并写回用例步骤 |
| `wharttest__ui_goal_suggest` | 写（不落库） | `caseId` 或 `caseCode`、`instruction` | 生成 whart-ui 执行目标建议 |
| `wharttest__ui_goal_generate` | 写 | `caseId` 或 `caseCode`、`instruction` | 生成并保存 whart-ui 执行目标 |
| `wharttest__ui_browser_open` | 写 | `environmentId`、`nodeId`、`startUrl`、`headless` | 在执行节点上开探索浏览器，返回 `exploreSessionId` 与可交互元素 |
| `wharttest__ui_browser_step` | 写 | `*exploreSessionId`、`action` 或 `steps`（1–20 步） | 在探索会话里真实执行操作；`action="network"` 汇总抓到的接口 |
| `wharttest__ui_browser_save_case` | 写 | `*exploreSessionId`、`*name`、`stepIndices`、`stepNames` | 把实际执行成功的步骤保存为 UI 用例 |
| `wharttest__ui_browser_close` | 写 | `*exploreSessionId` | 关闭探索会话、释放节点资源（开了就一定要关） |

用户提出 UI 页面测试 / 自动化要求时，按需使用 `ui_case_generate`、`ui_browser_*` 保存用例，再用 `ui_run_start` 执行、`ui_run_report` 读取结果，套件用 `ui_suite_save` 保存；失败用例用 `ui_case_repair` 修复后落库。

## 常见错误

| 现象 | 含义 | 处理 |
| --- | --- | --- |
| 调用被拒绝或工具不可用 | 当前连接或工具状态不允许调用 | 不重试、不绕过；向用户说明需要平台侧确认的部分 |
| JSON-RPC 错误 `-32602`「not exposed or not found」 | 工具未暴露或名字错误 | 按工具列表核对名字，不要猜 |
| HTTP 429 / `mcp_rate_limited` | 触发未认证来源 IP 预限流（或旧版服务全局限流） | 核对令牌/OAuth 配置；若为旧版服务则降低频率稍后重试 |
| 「参数校验失败」类文案 | 入参不符合 Schema | 按工具 `inputSchema` 修正后重试一次 |
| `version_required` | 插件工具缺少 `projectVersionId`（不自动用默认版本） | 先调 `wharttest__project_versions_list` 取 `defaultVersionId` 后显式传入 |
| 返回 `duplicate: true` 并指回已有编号 | 触发去重保护（如同步骤用例已存在） | 复用或更新已有条目，不要反复新建 |
| 报错提示仅限特定任务内可用 | 该插件工具只供平台内部任务回合调用（如 `delete_test_case`） | 不要重试，告知用户在平台页面手动处理 |
