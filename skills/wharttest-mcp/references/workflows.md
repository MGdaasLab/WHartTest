# 开发流程配方

每个配方都假设已按 SKILL.md §1 拿到 `projectId`，需要版本时拿到了 `projectVersionId`。调用 `wharttest__traceability_matrix` 或任意插件动态工具（`wharttest__plugin_*`）前，先确认**当前工作区**已指向目标项目；插件写工具须显式带 `projectVersionId`。开发 / 测试任务中「写」步骤按配方自动落库（见 SKILL.md §2）；删除、覆盖或切换项目等高风险操作仍先征得用户同意；被拒绝时按 SKILL.md §3 处理，不要重试。开发规划规范、需求 / 验收标准或任务说明明确列出的测试类型（接口、UI 自动化、冒烟 / 回归等）视为已授权，直接执行对应测试工具，不必等用户再单独说「执行」。没有实际调用 `run_cases`、`ui_run_start` 等执行工具时，汇报必须写「未执行」和原因，不能把资产落库说成测试通过（见 SKILL.md §3 第 6 条）。

## A. 按需求实现功能

触发：「实现 REQ-012」「做一下导出报表功能」「按 PRD 第 3 节开发」。

1. `wharttest__requirement_view(projectId, code="REQ-012")`；只有功能名时用 `keyword` 搜，结果多于一条就列出来让用户确认。
2. 平台没有对应需求点时，用（写）`wharttest__requirement_generate(projectId, projectVersionId, content=<功能 / PRD 描述>)` 生成需求并保存到当前项目 / 版本；已有需求则沿用，必要时用 `wharttest__requirement_edit` 更新，避免重复创建。
3. 把**验收标准**整理成实现清单，写在计划或回复开头。需求的 `changeTag` 是 `modified` 时，提醒用户这是变更需求，注意兼容旧行为。
4. `wharttest__test_case_list(projectId, requirementId=<需求 id>)`，挑与实现相关的 1–3 条用 `wharttest__test_case_get` 读步骤，把「操作 → 预期」当作行为规格，必要时据此写单元 / 集成测试。
5. 编码、跑本地测试。
6. 收尾：把验收标准逐条标为已满足 / 未满足，按 SKILL.md §5 汇报。平台上没有用例时，用（写）`wharttest__test_case_generate(requirementIds=[…])` 生成并保存用例，并按配方 F 轮询。

## B. 修复 UI 自动化失败

触发：「回归挂了」「RUN-0042 失败了帮我看看」。

1. `wharttest__ui_run_report(projectId, runCode="RUN-0042" 或 "latest", includeSteps=true)`。
2. 对每个失败用例，根据失败步骤、定位器、报错和最终 URL 判断：
   - **产品缺陷**（接口报错、页面逻辑错、数据不对）：在本地代码里定位并修复，回复里写明对应的用例编号；
   - **用例过时**（页面结构按预期改了，定位器 / 文案失效）：不要改产品代码迁就用例，向用户说明，并按需调用（写）`wharttest__ui_case_repair(runId, caseId, stepNo)` 或 `wharttest__ui_locator_fix`，把修复后的用例保存回平台。
3. 需要重跑时调用（写）`wharttest__ui_run_start(caseCodes=[…])`；返回多个在线节点时把清单给用户选，不要自己挑。

## C. 改动接口、页面或公共底层后的影响评估

触发：本次 diff 改了路由、请求 / 响应字段、校验规则、错误码、页面结构/文案，或鉴权、拦截器、公共组件等底层代码。

1. 需要对照平台版本变更时，先调 `wharttest__project_version_changeset` / `wharttest__project_commit_changes` 拉取提交与 diff（本地已有代码也可直接看本地 diff）；若做需码对照，调 `wharttest__requirement_code_compare` 直接拿 `impactedReqCodes` / `impactedRequirementIds` 明细。随后用 `wharttest__traceability_matrix(projectVersionId, requirementCodes=[…], includeOrphans=true)` 一步查出受影响的功能用例、接口/场景用例、UI 用例，以及未关联需求的存量盲区。
2. 发现接口定义新增或变化时，用（写）`wharttest__api_testing_import_apis` 把接口同步到当前项目 / 版本（按 method + path 去重，`updateExisting` 按需更新）；插件工具可用时再同步对应的接口资产。
3. 涉及具体接口或页面但未挂需求时，辅以 `wharttest__test_case_list(projectId, keyword=…)` 与插件读工具 `list_apis` / `list_ui_cases` 补查，并在汇报里提示用内置 SOP「存量测试资产迁移与追溯回填」（`builtin-traceability-backfill`）补齐关联。
4. 若改动属于公共底层（无直接对应的单条业务需求），**不要硬凑需求也不要报 0 影响**，在总结里如实列出波及的模块 / 接口 / 页面范围，并建议执行核心冒烟套件。
5. 在总结里列出「建议回归的用例」。新增接口需要补接口用例时，调用（写）`wharttest__api_testing_generate`（`mode="apis"` 传 `apiIds` 生成单接口用例，`mode="cases"` 传 `caseIds` + `apiIds` 生成场景用例），按配方 F 轮询；用户要求或规划提到执行接口测试时，用插件 `run_cases` 或对应执行工具运行并保存结果。

## D. 提交 / 合并前自检

触发：准备 commit、开 PR，或用户问「都改完了吗」。

1. 汇总这次涉及的需求 id（来自配方 A 或提交信息里的需求编号）。
2. `wharttest__traceability_matrix(projectVersionId, requirementIds=[…])`：看每条需求是否 covered，列出未覆盖的需求和缺失的层级（功能用例 / 接口用例 / UI 用例）。
3. 把结论写进 PR 描述草稿或回复；已确认的覆盖缺口按本次任务需要在平台补齐或列给用户确认。

## E. 准备发版 / 切分小版本迭代

触发：「准备发 v1.3」「开一个小版本做这期需求」「写一下这个版本改了什么」「提测前检查一下」。

1. `wharttest__project_versions_list(projectId)` 确认目标版本和基线版本的 ID。
   - **小版本迭代策略**：新开迭代或当前进行中版本已累积较多无关提交时，用（写）`wharttest__project_version_create(name="v1.3.1", note=…)` 建一个小版本，把本期新增的需求、用例与接口归入该版本，保持后续变更集与需码对照窗口紧凑。
2. `wharttest__traceability_matrix(projectVersionId)` 看整体覆盖与未覆盖需求；`wharttest__ui_run_report(runCode="latest")` 看最近一次回归结果。
3. 需要版本差异说明时提议（写）`wharttest__requirement_code_doc(versionId=<目标>, base=<基线>)`（已有未过期文档会直接复用）；需要逐提交影响分析时提议（写）`wharttest__requirement_commit_impact(targetProjectVersionId, baseProjectVersionId)`（单次最多 10 个提交）。
4. 需要冒烟执行时提议（写）`wharttest__ui_run_start(suiteCodes=[…])`。

## F. 轮询异步生成任务

用于 `wharttest__test_case_generate` 与 `wharttest__api_testing_generate` 在 MCP 通道返回的 `{accepted: true, jobId, projectVersionId, jobs}`。

1. 记下每个 `jobs[]` 里的 `jobId` 与 `projectVersionId`（按版本分组时会有多个）。
2. 每隔 **15–30 秒**调一次 `wharttest__test_case_job_get(jobId, projectVersionId)` 或 `wharttest__api_testing_job_get(projectVersionId, jobId)`，最多轮询约 20 次；期间可以继续做别的事，不要空转。
3. 到 `done` / `partial` / `cancelled` 停止：`partial` 说明部分批次失败，告诉用户可以在平台插件页面重试失败批次；超过次数仍未结束时，告诉用户任务仍在平台后台运行。
4. `wharttest__test_case_job_get` 查不到任务（全部成功后记录会被清理）时，用 `wharttest__test_case_list(requirementId=…)` 核对生成结果。

## G. 探索页面并录制 UI 用例（需要执行节点）

触发：用户明确要求「去页面上点一遍并存成用例」。整条链路按 SKILL.md §2 / §3 直接执行，并把用例保存到平台。

1. `wharttest__nodes_list(status="online")` 获取真实在线 `nodeId`，再调 `wharttest__ui_browser_open(environmentId, nodeId)` 拿 `exploreSessionId` 和可交互元素清单。
2. 用 `wharttest__ui_browser_step`（多个字段填写 + 提交 + 断言尽量放进一个 `steps` 数组）一步步操作，每步看返回的现场再决定下一步；定位器只用返回里出现过的，不要编造。
3. `wharttest__ui_browser_save_case(exploreSessionId, name, stepIndices)` 保存，用 `stepIndices` 剔除试错步骤。
4. 无论成功失败，最后都调 `wharttest__ui_browser_close(exploreSessionId)` 释放节点资源。

## H. 接口测试 / UI 自动化测试资产沉淀

触发：「给我测一下这几个接口」「把这个页面流程录成 UI 用例并保存」「回归一下这个功能」。

1. **接口测试**：先用 `wharttest__api_testing_import_apis` 同步接口定义；调用 `wharttest__api_testing_generate`（`mode='apis'` 传 `apiIds` 生成单接口用例，`mode='cases'` 传 `caseIds` + `apiIds` 按功能用例生成场景用例，传 `environmentId`），按配方 F 轮询；需要执行时用插件 `run_cases` 或平台对应的测试执行工具，并把用例、场景、执行结果留在平台。
2. **UI 自动化**：需要录制 / 探索页面时用配方 G（`ui_browser_open` → `step` → `save_case` → `close`），需要按用例生成 / 执行时用 `ui_case_generate`、`ui_run_start`、`ui_run_report`；失败用例用 `ui_case_repair`，套件用 `ui_suite_save`，确保用例、套件和结果都已落库。
3. 收尾汇报创建 / 更新的用例、场景、套件编号，以及执行结果和未覆盖项。
4. 新增前先查重：接口用例 / 场景先查 `list_test_items` / `list_scenarios`，UI 用例 / 套件先查 `list_ui_cases` / `list_ui_suites`；已有则复用或更新，确认不存在再新建。

## I. 存量 / 半途项目：本地扫代码沉淀测试资产

触发：「把这个老项目的测试资产上传到 WHartTest」「把现有旧代码里的需求、接口和用例同步到平台」。

原则：**由本地智能体把仓库扫透，按追溯链自顶向下落库并建全关联**（避免日后需码对照与回归选测断链）。

1. **定版本与存量基线**：调 `wharttest__project_versions_list`（需要隔离存量基线时用 `wharttest__project_version_create` 新建如 `baseline-v1.0`）；调 `wharttest__requirement_view`、`wharttest__test_case_list` 与插件读工具 `list_apis` / `list_ui_cases` 查重，建立已有基线。
2. **全面扫描本地仓库**（不要只靠黑盒 `scan_apis` 或远程翻文件）：
   - 后端：路由 / Controller、DTO 与校验规则、枚举、权限注解、业务错误码、已有 OpenAPI / Swagger 文档；
   - 前端：页面路由、核心表单 / 弹窗交互与状态流转；
   - 既有资产：README、PRD、已有 pytest / Jest / Playwright 测试代码；对光靠源码无法确定的隐性业务规则（权限矩阵、跨系统回调、历史兼容逻辑）显式列出，供用户审校。
3. **落需求（顶层）**：把梳理出的模块与验收标准整理为分级 Markdown，分批调（写）`wharttest__requirement_generate(content=…, projectVersionId=…)`（单次最多拆 12 个模块，超出分批续跑），记录入库后的 `requirementId`。
4. **落功能用例（挂需求）**：按模块分批调（写）`wharttest__test_case_generate(requirementIds=[…], projectVersionId=…)`（按配方 F 轮询），或对本地既有测试用插件 `create_test_case` 精准补录（**显式传 `projectVersionId` 并关联 `requirementId`**）。
5. **落接口定义与接口 / 场景用例（挂功能用例）**：
   - 分批调（写）`wharttest__api_testing_import_apis(items=[…], projectVersionId=…)`（单批 ≤300 条，按 method + path 去重）；
   - 调（写）`wharttest__api_testing_generate`（`mode="apis"` 按接口生成单接口用例，`mode="cases"` 传 `caseIds` + `apiIds` 按功能用例生成场景用例并建追溯，按配方 F 轮询），或用 `save_test_item` / `save_scenario` 补录并关联功能用例 ID。
   - **环境边界**：若同时需要执行接口自测，默认服务端发包要求环境 `baseUrl` 为服务端可达地址；若测开发者本机 `127.0.0.1`，先用 `wharttest__nodes_list(status="online")` 查在线私有 `wharttest-node`，白名单放行后在 `run_cases` 传 `nodeId`；暂无可达环境或节点时，只落库资产并在汇报里如实写「未执行」及原因。
6. **落 UI 自动化用例（默认覆盖全部 P0 功能用例、挂需求、禁盲猜定位器）**：不要纯靠静态源码编造 CSS/XPath 定位器，也**不要擅自缩水成几条冒烟**；先用 `wharttest__test_case_list(priority="P0")` 拉取 P0 功能用例清单作为基线，默认按 P0 全量分批沉淀（核心主干走配方 G `ui_browser_open` → `step` → `save_case` → `close`，其余 P0 按每批 ≤20 条调 `wharttest__ui_case_generate` 做真实探页与异步实操验证补齐；P1/P2 按需补充），并关联对应 `requirementIds`。若节点抖动或阻塞，如实汇报 `已完成 X / P0 总数 Y` 与未完成清单。暂无可用节点或环境时先沉淀到需求 / 功能 / 接口层，在汇报里注明 UI 层待补录。
7. **核对追溯完整性**：确认当前工作区指向目标项目后，调 `wharttest__traceability_matrix(projectVersionId=…, includeOrphans=true)` 核对各层覆盖与未挂接项（若存在未关联的历史用例，可按平台内置 SOP `builtin-traceability-backfill` 分批回填关联），按 SKILL.md §5 汇总交付。
