# WHartTest 插件后端 SDK（Python）

`wharttest-plugin-sdk`（导入名 `wharttest_plugin_sdk`）是 WHartTest 3.0 T1 插件后端的 Python SDK：把基座对 T1 Worker 开放的能力封装成零样板、零第三方运行依赖（`cryptography` 仅用于可选密封原语）的 API，避免每个插件重复实现 Worker 主循环与宿主对接。

## 安装与使用方式

- 以普通 Python 包安装（`pip install ./plugin-devkit/backend-sdk` / 在 monorepo 中由 `uv sync` 安装 workspace 依赖）；插件后端在 `pyproject.toml` 的 `dependencies` 里声明 `wharttest-plugin-sdk`，不要把源码逐文件拷贝进插件目录。
- 宿主（控制面镜像 / 本地 venv）已随服务安装 `wharttest-plugin-sdk`，T1 Worker 从运行环境 site-packages 导入；插件清单 `requires.packages` 只需按需声明 `cryptography>=44`（仅使用密封原语时需要；基座 plugin-venv 通常已满足）。
- 仓库内参考实现：`bundled-plugins/test-cases/backend/` 由 `PluginWorker` 驱动，后端目录不携带 SDK 副本（`tests/test_test_cases_backend_sdk.py` 校验导入的是安装的包）。
- 要求 Python `>=3.12`。

## 快速开始

```python
from __future__ import annotations

from wharttest_plugin_sdk import (
    ActionContext,
    PluginError,
    PluginWorker,
    plugin_data_dir,
    seal_secret,
    unseal_secret,
)

worker = PluginWorker("com.example.demo", "0.1.0")


@worker.action("items/list")
def items_list(ctx: ActionContext) -> dict:
    # 宿主剥离客户端伪造的 _host 后按调用注入：项目、当前用户、模型预算、出网白名单等
    return {
        "ok": True,
        "projectId": ctx.project_id,
        "items": [],
        "promptBudget": ctx.host.ai_limits.max_prompt_chars if ctx.host.ai_limits else None,
    }


@worker.action("items/fetch")
def items_fetch(ctx: ActionContext) -> dict:
    url = str(ctx.payload.get("url") or "")
    try:
        # 只在 _host.outboundTargets（清单能力 outbound:http）白名单内出网；空白名单一律拒绝
        response = ctx.outbound.request("GET", url, timeout=10)
    except Exception as exc:
        code = getattr(exc, "code", "request_error")
        raise PluginError(code, str(exc)) from exc
    return {"ok": True, "item": response}


@worker.action("items/run")
def items_run(ctx: ActionContext) -> dict:
    # 先写自己的数据目录；secret 值用基座注射的每插件密钥密封后落库
    data_dir = plugin_data_dir()
    sealed_value = seal_secret("secret-token")
    assert unseal_secret(sealed_value) == "secret-token"
    # 上报清单 notifications.events 里声明的事件，宿主按固定间隔经 notifications/drain 拉取
    ctx.notify(
        "run.finished",
        instance_key=f"run:{ctx.payload.get('id', 'r-1')}",
        target_id=str(ctx.payload.get("id") or ""),
        target_name="回归冒烟",
        link_query="?run=RUN-1",
        facts={"status": "done", "passed": 3},
    )
    ctx.log(f"artifacts dir: {data_dir}")  # 诊断只写 stderr，stdout 只走 JSON-RPC 帧
    return {"ok": True}


if __name__ == "__main__":
    worker.run()
```

`PluginError(code, message, details=...)` 会转成宿主约定的业务失败信封 `{"ok": false, "code", "message", ...}`；未预期异常只在 stderr 留诊断，对宿主返回静态 JSON-RPC `-32603`；未知 action 返回 `-32601`。handler 可以是同步函数，也可以是 `async def`。

## 封装内容

### 1. Worker 运行时（`PluginWorker` / `ActionContext` / `RpcErrorCode`）

自动处理 T1 JSON-RPC 2.0 over stdio 协议（`CONTRACTS-v1` C11）：

| 方法 | 行为 |
|---|---|
| `hello` | 协商 `wharttest.rpc/1`（兼容 `wharttest.rpc/0`）；不支持的版本回 `status: deny` 与 `protocol_version_mismatch`；记录能力令牌与能力清单 |
| `health` / `ping` | 返回 `ok`、`pid`、`transport`、`protocolVersion`、`hasToken`、`pluginId`、`pluginVersion` |
| `invoke` | 归一 action 名（去首尾 `/`、转小写）、解析 `_host`、调用注册的 handler、更新随调用续传的令牌 |
| `renew` | 更新宿主推送的新能力令牌 |
| `notifications/drain` | 交出内存通知队列里的事件与 `dropped` 计数（`enable_notifications=False` 时不声明） |
| `shutdown` | 应答 `{"ok": true}` 并退出主循环 |

- `ActionContext`：`action` / `payload`（已剔除 `_host`）/ `tenant` / `host` / `notifications` / `request_id` / `deadline_ms` / `capability_token`；便捷属性 `tenant_id` / `project_id` / `user_id` / `display_name` / `outbound` / `host_files`（宿主宣告 `hostCapabilities: ["host.files"]` 时为 `HostFilesClient`，否则 `None`）/ `files`（不可用时抛 `PluginError("host_files_unavailable")`）；方法 `notify(...)` / `log(...)` / `host_call(method, params)`。
- **基座文件服务（`ctx.files` / `HostFilesClient`）**：经反向 JSON-RPC 调 `host.files.put` / `get` / `list` / `delete` / `createSampleDocument`（`put_bytes` / `metadata` / `get_bytes` / `list_files` / `delete` / `create_sample_document`）。仅能在处理的 `invoke` 同步期间调用（宿主正在等待本次应答）；作用域固定为宿主注入的当前项目 / 用户，不要传租户或路径。`HostRpcError` 携带宿主业务 `code`（如 `file_not_found` / `file_store_unavailable`），`metadata` / `get_bytes` / `delete` 对 `file_not_found` 返回 `None` / `False`。
- `PluginWorker(..., frame_budget_bytes=900_000)`：结果帧超过预算时替换为 `response_too_large` 业务失败，避免写出超长帧拖垮常驻 Worker；传 `None` 可关闭，由插件自行降级裁剪。
- `serve(stdin, stdout)` 可注入文本或二进制流，便于单测与嵌入。

### 2. 宿主上下文（`HostContext` / `AiLimits` / `AiJobContext`）

由 `_host` 解析而来，字段对应关系：

| `HostContext` 字段 | `_host` 来源 | 触发条件 |
|---|---|---|
| `tenant_id` / `project_id` / `user_id` / `user_display_name` | `tenantId` / `projectId` / `userId` / `userDisplayName` | 宿主每次调用注入；缺失时租户回落调用参数 / `t-1`，无 `_host` 时项目可回落 payload 顶层 `projectId` |
| `has_host` | `_host` 存在且非空 | 区分宿主注入的权威上下文与直连 / 单测调用（后者可回落 payload 的 `projectId` / `actor`） |
| `ai_limits` | `aiLimits`（`contextWindowTokens` / `maxPromptChars` / `maxSystemChars` / `maxOutputTokens` / `concurrency`） | 宿主按当前模型派生的预算，调用时注入；非正数 / 非法值读作 `None`；`concurrency_or()` 夹在 1–1024、缺省 8 |
| `ai_job` / `ai_job_invalid` | `aiJob`（`jobId` / `batchIndex` / `driverId`） | 服务端 `aiJobs` 任务回合里的工具调用；缺失或 `null` 为任务外（`ai_job=None`、`ai_job_invalid=False`），**存在但不完整 / 非法**时两者分别为 `None` / `True`，需要失败关闭的调用方据此报错而不是当作任务外调用 |
| `outbound_targets` / `outbound_allowlist` | `outboundTargets` | 清单声明 `capabilities: [outbound:http]` 且为项目级插件 |
| `environment` | `environment` | 清单声明 `environment:read` 且调用参数带 `environmentId`：宿主已解析的全局合并环境（含数据库密钥解出） |
| `execution_nodes` / `execution_node` | `executionNodes` / `executionNode` | 清单声明 `node:read` 且调用参数带 `listExecutionNodes` / `nodeId`；只含节点公开档案 |
| `caller_plugin_id` / `interop_export` | `callerPluginId` / `interopExport` | 跨插件开放接口调用目标 T1 Worker 时由宿主注入 |
| `raw` | 原始 `_host` 字典 | 前向兼容兜底 |

畸形可选值一律失败关闭：不可解析的白名单条目丢弃、非列表的白名单/节点读作空、缺失或不合法的 AI 任务坐标读作 `None`。

### 3. 出网守卫与安全 HTTP 客户端（`OutboundClient` / `OutboundAllowlist` / `resolve_target` / `send`）

- 白名单条目支持三种形态：IP 字面量（精确地址）、CIDR（网段）、主机名（大小写不敏感、可带一个尾部根点、不支持通配/后缀）；无法解析的条目直接丢弃。
- 硬地板先于白名单生效：链路本地 / 云元数据（`169.254.0.0/16`、`100.100.100.200`、`fd00:ec2::254`）、`0.0.0.0/8`、组播、保留段 `240.0.0.0/4`、未指定地址，以及 IPv6 里内嵌 IPv4 的写法（`::ffff:169.254.169.254`、NAT64 等）一律 `target_blocked`，即使白名单写了也不放行。
- 主机名先在有界超时内解析；精确主机名条目直接放行该主机的解析结果，否则**每个**解析地址都要命中 IP / CIDR 条目；空或缺失白名单拒绝所有目标（fail-closed）。
- 连接固定到已校验的解析地址（防 DNS rebinding 二次解析）；HTTPS 仍用真实主机名做 SNI 与证书校验；可配 `insecure_skip_verify=True`。
- 请求侧校验头名/头值（拒绝 CR/LF/NUL、非法头名、超长值、非 latin-1）、请求体上限 5 MB、响应体上限默认 2 MiB（可逐次调低/调高）并支持 gzip / deflate 解压与截断标记。
- **不自动跟随重定向**：返回 3xx 与 `Location`，调用方须把下一跳重新交给同一个客户端校验，避免开放重定向绕过白名单。
- `OutboundClient.from_host(ctx.host)`（或 `ctx.outbound`）直接使用本次调用注入的白名单。
- 错误码：`invalid_url`、`target_blocked`、`target_not_allowed`、`dns_error`、`request_error`、`timeout`、`tls_error`、`connect_error`、`response_error`、`send_error`；成功响应字段为 camelCase：`statusCode`、`statusText`、`durationMs`、`size`、`headers`、`body`、`truncated`、`contentType`、`error`，`with_raw_body=True` 额外带 `bodyBytes`。

### 4. Secret 落盘密封（`seal_secret` / `unseal_secret` / `SealUnavailable`）

- 使用宿主注入的 `WHARTTEST_PLUGIN_SEAL_KEY`（按插件从平台主密钥派生的 32 字节密钥，标准 base64），AES-256-GCM 加密，存成 `enc:v1:<base64(nonce || ciphertext+tag)>`。
- 读路径永不抛错：旧明文原样返回；解不开的 `enc:v1:` 密文（换插件密钥、损坏、缺加密组件）按原样返回，绝不回退明文。
- 写路径失败关闭：缺 `cryptography`、缺密钥或密钥非法时，`seal_secret` 抛 `SealUnavailable`；`seal_available()` 可先探测。
- 密钥不进日志、导出或响应。

### 5. 通知事件（`NotificationQueue` / `NotificationEvent` / `ctx.notify`）

- 对应 `docs/通知管理规范.md` §11：插件在清单顶层 `notifications.events[]` 声明事件，Worker 只把事件放进有界内存队列（默认容量 200，满则丢最旧并累计 `dropped`），由宿主轮询 `notifications/drain` 拉取。
- `NotificationQueue.emit(event, instance_key, host=..., ...)` 或 `ctx.notify(...)` 默认用 `_host.projectId` / `_host.userId` 填 `projectId` / `actorId`；`NotificationEvent` 校验事件键（小写点分）、`instanceKey`（幂等键）、`linkQuery`（仅查询串 / 锚点）、字段长度与 `facts`（最多 12 个、键名 `^[a-z][a-z0-9_]{0,31}$`、标量转字符串并截到 120 字符、非法键/对象值丢弃）。
- `drain()` 单批最多 100 条并受序列化字节预算限制（默认 256 KiB），首条无条件交出；`dropped` 随下一次 drain 交出后清零。

### 6. 插件数据目录（`plugin_data_dir` / `ENV_DATA_DIR`）

- 优先读取宿主注入的 `WHARTTEST_PLUGIN_DATA_DIR`（Worker 唯一可写目录）；本地开发回落 `default` 或 `.wharttest_plugin_data`。
- `plugin_data_dir("artifacts", "run-1")` 自动创建子目录，并拒绝 `..`、绝对路径等越界分段。

## 测试

```bash
# 只跑 SDK 自身用例（SDK 目录内）
cd plugin-devkit/backend-sdk && python -m pytest

# 或在仓库根运行（根 pyproject 已通过 testpaths + pythonpath 纳入门禁）
pytest plugin-devkit/backend-sdk/tests -q -n 0
```

宿主联调用例在仓库根 `tests/test_plugin_backend_sdk_worker.py`（真实 `T1Supervisor` 拉起基于本 SDK 的 Worker，验证握手、`invoke`、`_host`、通知 drain 与 `renew`）。

## 当前范围

- 仅 Python 后端 SDK；前端脚手架在 `../frontend-scaffold/` 预留，后续开发。
- T1 → T1 跨插件后端互调尚未在基座交付；本 SDK 目前只通过 `_host.caller_plugin_id` / `_host.interop_export` 暴露宿主已注入的调用来源。
