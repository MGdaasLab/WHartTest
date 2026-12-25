# wharttest-mcp 技能

让外部编码智能体（Claude Code、Cursor、Antigravity 等）在开发过程中自动使用 WHartTest 平台 MCP：读需求和用例、把开发出的接口 / 需求 / 测试资产落库到项目、执行接口与 UI 测试并保存结果。

| 文件 | 内容 |
| --- | --- |
| [SKILL.md](SKILL.md) | 主体：何时使用、项目绑定、写操作规则、数据边界 |
| [references/tools.md](references/tools.md) | 平台内置工具的读写属性、关键参数与常见错误（以客户端实际返回为准） |
| [references/workflows.md](references/workflows.md) | 按开发时刻整理的配方（实现需求、修回归、影响评估、提交自检、发版/切小版本、异步轮询、录制 UI 用例、接口/UI 资产沉淀、存量老项目本地扫描上传） |
| [references/agents-snippet.md](references/agents-snippet.md) | 放进被测项目 `AGENTS.md` / `CLAUDE.md` 的接入片段 |

## 1. 接入平台 MCP

在 WHartTest 右上角个人菜单打开「MCP 服务器」，确认服务器已开启，复制端点（形如 `http://<host>:8080/mcp`）。两种认证方式任选其一：

**OAuth（推荐）**：只配端点，客户端首次连接时会打开浏览器登录授权；按页面提示完成确认即可。

```json
{
  "mcpServers": {
    "wharttest": {
      "type": "streamable-http",
      "url": "http://<host>:8080/mcp"
    }
  }
}
```

**访问令牌**：在「MCP 服务器」页点「重新生成」拿到个人令牌（`wht_live_…`，明文只在生成时显示），放进请求头。不要把它提交进仓库。

```json
{
  "mcpServers": {
    "wharttest": {
      "type": "streamable-http",
      "url": "http://<host>:8080/mcp",
      "headers": { "Authorization": "Bearer <你的访问令牌>" }
    }
  }
}
```

不同客户端的配置文件位置和字段名略有差异（例如有的用 `"type": "http"`），以各客户端文档为准。服务名建议保持 `wharttest`，技能里的示例按这个名字写。

## 2. 安装技能

把整个 `wharttest-mcp/` 目录复制到客户端的技能目录，例如：

| 客户端 | 用户级（所有项目） | 项目级（随仓库） |
| --- | --- | --- |
| Claude Code | `~/.claude/skills/wharttest-mcp/` | `.claude/skills/wharttest-mcp/` |
| Antigravity | `~/.gemini/config/skills/wharttest-mcp/` | — |

不支持 Agent Skills（`SKILL.md`）的客户端，把 `SKILL.md` 的正文放进它的规则 / 指令文件即可。

## 3. 让它在开发中自动生效

- 在被测项目的 `AGENTS.md` / `CLAUDE.md` 里加入 [references/agents-snippet.md](references/agents-snippet.md) 的片段，写明对应的 WHartTest `projectId`，智能体就不必每次按仓库地址去匹配项目。
- 开发功能 / 接口或做测试时，技能会引导智能体自动把对应需求、接口、用例、场景、套件和执行结果沉淀到当前项目；新增前会先查重，已有资产复用或更新，避免重复录入；删除、覆盖已有资产或切换项目等高风险操作仍会先向你确认。
- 实际可用工具以客户端看到的工具列表为准。
- 汇报必须基于真实工具返回；没有实际执行测试就明确写「未执行」和原因，不能把创建资产说成测试通过。
- 开发规划规范 / 需求验收标准指定了接口或 UI 测试类型时，技能会直接执行对应测试，不需要用户再单独说「执行」。
