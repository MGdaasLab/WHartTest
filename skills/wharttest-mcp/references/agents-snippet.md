# 项目接入片段

把下面这段放进**被测项目**仓库根目录的 `AGENTS.md`（Claude Code 用 `CLAUDE.md`），智能体每次进入这个仓库都会读到，并在开发过程中按 `wharttest-mcp` 技能使用平台。把尖括号里的内容换成真实值：`projectId` 在 WHartTest 项目页地址或 `wharttest__projects_list` 的返回里可以找到。

```markdown
## WHartTest 测试平台

- 本仓库对应 WHartTest 项目：<项目名称>（WHartTest projectId: <project-id>）。
- 已接入平台 MCP（服务名 `wharttest`）。开发时按 `wharttest-mcp` 技能使用：
  - 开始做需求前，用 `wharttest__requirement_view` 读验收标准，用 `wharttest__test_case_list` 看已有用例；
  - 开启新小迭代时，优先用 `wharttest__project_version_create` 建小版本归集本期需求与用例，保持变更集与需码对照粒度紧凑；
  - 修复 UI 自动化失败前，先用 `wharttest__ui_run_report` 看失败步骤；
  - 开发功能 / 接口时，通过 MCP 把对应需求、接口定义、用例、场景、套件等资产按「需求 → 功能用例 → 接口/UI 用例」建全关联并自动保存到当前项目 / 版本（已有先查重更新）；开发规划规范、需求验收标准提到接口 / UI 测试时直接执行并保存结果（不必等用户再单独说执行）；
  - 提交前用 `wharttest__traceability_matrix` 核对涉及需求的覆盖情况；改动属于公共底层且无对应单条需求时，如实列出波及的模块 / 接口 / 页面范围并建议冒烟，结果写进总结。
  - 汇报测试结果必须基于真实工具返回：没有实际执行测试就明确写“未执行”和原因，不得把创建资产说成测试通过。
- 需求编号格式：<如 REQ-123>；用例编号格式：<如 TC-456>。提交信息里请带上需求编号。
- 删除 / 覆盖已有平台资产、切换项目等高风险操作前先问我。
```

只写 projectId 不写令牌：访问令牌放在 MCP 客户端配置或环境变量里，不进仓库。
