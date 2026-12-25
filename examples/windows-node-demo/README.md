# Windows 本地环境执行最小 Demo

基于 [执行节点架构.md](../../docs/执行节点架构.md) 实现的最小可运行闭环：
Control Plane 端运行 AgentScope Agent Loop，通过反向 WebSocket 控制隧道（`/api/ws/nodes/connect`）直接调用本地 Windows 环境的 `PowerShell`、`Read`、`Write`、`Edit`、`NodeListDir` 工具，并接入 `CoreApprovalService` 人工审批与本地 Path Jail 护栏。

## 1. 一键运行独立 Demo（无需外部数据库或 API Key）

```powershell
# 自动启动内存模式 Control Plane + 接入本地 Windows Node + 跑通 PowerShell/Write/Read 审批闭环
.venv\Scripts\python.exe examples\windows-node-demo\run_demo.py --auto-approve
```

如果你配置了真实大模型（如 OpenAI / DeepSeek / Ollama），也可以直接让真实模型操作指定本地目录：

```powershell
.venv\Scripts\python.exe examples\windows-node-demo\run_demo.py `
  --workdir D:\tmp\win-sandbox `
  --base-url https://api.deepseek.com/v1 `
  --api-key sk-your-key `
  --model deepseek-chat `
  --prompt "查看当前 Windows 系统版本和工作区目录文件，并生成一份环境检查报告 env.md"
```

## 2. 对接正式运行中的 WHartTest Server

1. 启动控制面服务（如 `http://127.0.0.1:8080`）。
2. 调用接口签发一次性节点注册令牌：
   ```powershell
   curl -X POST http://127.0.0.1:8080/api/v1/nodes/tokens -H "Content-Type: application/json" -d '{"label":"my-win-pc"}'
   ```
3. 在本机启动 Windows Node 守护进程（严格限制只允许访问 `--root` 指定的目录）：
   ```powershell
   .venv\Scripts\python.exe examples\windows-node-demo\node_agent.py `
     --server http://127.0.0.1:8080 `
     --register-token wht_reg_... `
     --root D:\work\demo-workspace
   ```
4. 发起对话时在请求体传入 `executionTarget`:
   ```json
   {
     "content": "检查当前目录文件并运行 PowerShell 查看系统版本",
     "executionTarget": { "mode": "node", "nodeId": "node-..." }
   }
   ```
