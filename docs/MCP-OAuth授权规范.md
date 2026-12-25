# 远程 MCP 的 OAuth 授权（契约 v1）

> 面向实现者：本文是后端与前端并行开发时共同遵守的接口契约，字段名以本文为准。
> 依据 MCP 2025-03-26 授权规范（401 + WWW-Authenticate → 资源元数据 → 授权服务器元数据 → 动态客户端注册 → PKCE 授权码）。

## 1. 目标与降级

- **A 路径（callback 模式）**：平台能推导出浏览器可访问的回调地址时，走完整 OAuth：授权链接 → 浏览器登录 → 平台回调自动换 token → 测试连接直接通过。
- **B 路径（manual 模式，降级）**：拿不到回调地址、动态注册失败、或回调交换失败时，自动降级为「展示授权地址 + 复制」，用户在浏览器完成授权后，把回调 URL 里的 `code` 或服务端给的访问令牌粘贴回平台。
- 两条路径共用同一份存储与状态查询接口；前端不需要区分后端如何降级，只看 `mode` 字段。

## 2. 存储

外部 MCP 记录（`CoreAiGatewayService._external_mcp[sid]`）新增一个字典字段 `oauth`：

```json
{
  "mode": "callback | manual",
  "authorizationServer": "https://as.example.com",
  "resource": "https://mcp.example.com/mcp",
  "clientId": "...",
  "clientSecret": "..." | null,
  "redirectUri": "https://wharttest.example.com/api/v1/ai/mcp/oauth/callback" | null,
  "state": "...",
  "stateExpiresAt": "2026-11-23T03:10:00+00:00",
  "codeVerifier": "...",
  "accessToken": "...",
  "refreshToken": "..." | null,
  "expiresAt": "2026-11-23T04:10:00+00:00" | null,
  "updatedAt": "...",
  "lastError": "callback_unreachable | dynamic_registration_failed | token_exchange_failed | null",
  "initiatedBy": "u-admin" | null
}
```

约束：
- 该字典必须可 pickle 序列化（只有 str/None），不得挂运行时对象。
- 对外序列化一律脱敏：**绝不返回 accessToken / refreshToken / clientSecret / codeVerifier / state 原文**。
- `initiatedBy` 是发起授权的用户 id：回调是匿名 GET，操作日志靠它记录「谁发起的授权」。回调的完成与每一次失败都会写入操作日志（action `mcp.oauth_callback`，detail 只含 serverId / name / 发起人 / 错误码）；`/oauth/exchange` 与 `/oauth/token` 的请求体在操作日志里只记体积——授权码、state、令牌原文永不入库。
- 测试连接与工具调用时，若 `oauth.accessToken` 存在，优先用它注入 `Authorization: Bearer`（覆盖静态 authToken）；过期前 60 秒自动尝试 refresh。
- 对话链路（AgentScope MCPClient）挂载服务时复用同一套凭证；凭证不可用或拉取工具清单失败时，`status` 置为「连接失败」并写入 `lastError`，重新「测试连接」通过后才会再次挂载。

## 3. 外部 MCP 序列化新增字段

在原 `_serialize_external_mcp` 结果上增加：

```json
"oauth": {
  "authorized": true,
  "mode": "callback",
  "expiresAt": "2026-11-23T04:10:00+00:00",
  "hasRefreshToken": true,
  "authorizationServer": "https://as.example.com",
  "lastError": null
}
```

未配置过授权时该对象仍存在，`authorized=false`、其余为 null。
测试连接遇到 401/403 且服务端声明了 OAuth 时，`lastError` 置为可读文案，并保证 `oauth.authorized=false`，前端据此提示「需要授权」。

## 4. 端点契约

权限统一 `_require_any_permission("ai.mcp.manage", "plugin.manage")`，回调端点除外（见 4.2）。

### 4.1 POST /api/v1/ai/mcp/external/{serverId}/oauth/start

请求体：`{}`（或 `{"forceManual": true}`，调试用）

成功 200：
```json
{
  "mode": "callback",
  "authorizeUrl": "https://as.example.com/authorize?...",
  "redirectUri": "https://wharttest/api/v1/ai/mcp/oauth/callback",
  "state": "…",
  "expiresAt": "2026-11-23T03:10:00+00:00",
  "authorizationServer": "https://as.example.com",
  "resource": "https://mcp.example.com/mcp",
  "reason": null
}
```

降级成功 200：`mode="manual"`，`redirectUri=null`，`reason` 为 `callback_unreachable` / `dynamic_registration_failed` 之一；`authorizeUrl` 仍必须可复制。

错误：
- 404 `mcp_not_found`
- 400 `mcp_oauth_unsupported`：目标服务未声明 OAuth 元数据，或拿不到可用 client_id（此时文案引导用户直接填写访问令牌）
- 502 `mcp_oauth_failed`：元数据请求或注册请求网络失败

### 4.2 GET /api/v1/ai/mcp/oauth/callback?code=&state=&error=

- 返回 `text/html; charset=utf-8` 的极简结果页（成功/失败各一种），不使用前端路由。
- 校验 state 存在且未过期、clientId 与当前记录匹配；失败返回 400 且页面说明原因。
- 成功后写入 token 并清除 state/verifier，页面提示「授权成功，可以关闭本页并回到平台」。
- **不需要登录态**（浏览器跳转），但必须校验 state 不可猜测且一次性。

### 4.3 POST /api/v1/ai/mcp/external/{serverId}/oauth/exchange

降级路径二：用户把回调 URL 原样或只把 code 粘回来。

```json
{ "code": "…", "redirectUri": "https://…/callback" }
```
成功 200：`{"ok": true, "oauth": {…同 §3…}}`
错误：400 `mcp_oauth_invalid_code`、409 `mcp_oauth_state_expired`、502 `mcp_oauth_token_failed`。
若请求体里是一个完整回调 URL，后端需自行解析出 code。

### 4.4 POST /api/v1/ai/mcp/external/{serverId}/oauth/token

降级路径一：直接粘贴访问令牌。

```json
{ "accessToken": "…", "refreshToken": "…", "expiresIn": 3600 }
```
成功 200：`{"ok": true, "oauth": {…}}`；400 `invalid_access_token`（空值）。
accessToken 只入存储，响应永不回显。

### 4.5 GET /api/v1/ai/mcp/external/{serverId}/oauth/status

200：`{"oauth": {…同 §3…}}`

### 4.6 POST /api/v1/ai/mcp/external/{serverId}/oauth/disconnect

清除 oauth 字段中的 token/state/verifier，保留 authorizationServer 便于再次授权。200：`{"ok": true, "oauth": {…authorized=false…}}`

## 5. 回调地址推导

优先级：
1. 环境变量 `WHARTTEST_PUBLIC_BASE_URL`（含协议与端口，如 `http://10.0.0.5:8080`）；
2. 请求头 `X-Forwarded-Proto` + `X-Forwarded-Host`；
3. 请求的 `Host`（仅当不是 `127.0.0.1`/`localhost` 时采用，否则视为不可达）。

都拿不到 → `mode="manual"`，`reason="callback_unreachable"`。

## 6. 前端要求

- 外部 MCP 列表行操作区新增「授权」入口（未授权时显示为强调态；已授权时显示「已授权」状态与「断开」）。
- 授权对话框内容：
  1. 状态行（已授权 / 需要授权 / 上次失败原因）；
  2. 授权地址：只读输入框 + **复制按钮**（`navigator.clipboard.writeText`，失败时回退到选区复制）+ 「在浏览器打开」；
  3. 降级提示：`mode=manual` 时说明「复制上面地址到浏览器完成登录，然后把回调地址里的 code 或访问令牌粘贴回来」；
  4. 两个粘贴入口：`code`（或整个回调 URL）与 `accessToken`；
  5. 授权成功后自动刷新列表状态。
- 全部中英双语，颜色只用主题 token，令牌输入框 `type="password"`、永不回显。
