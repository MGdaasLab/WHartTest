# wharttest-node (Go 单文件执行节点守护进程)

`wharttest-node` 是 WHartTest 3.0 异构宿主机执行节点客户端（对应 [执行节点架构.md](../../docs/执行节点架构.md) Phase 1），交叉编译为零依赖静态单文件，支持 Windows、Linux 及国产信创平台（`amd64` / `arm64` / `loong64`）。

## 构建与交叉编译

```bash
cd apps/node

# 运行单元测试与竞态检查
make vet && make test

# 编译本机可执行文件 -> dist/wharttest-node
make build

# 一次性交叉编译全平台单文件（输出到 dist/，已 gitignore）
make build-all
```

产物列表：
- `dist/wharttest-node-windows-amd64.exe`
- `dist/wharttest-node-windows-arm64.exe`
- `dist/wharttest-node-linux-amd64`
- `dist/wharttest-node-linux-arm64`
- `dist/wharttest-node-linux-loong64`
- `dist/wharttest-node-darwin-amd64`
- `dist/wharttest-node-darwin-arm64`

## 快速运行

### 方式一：零参数自适应启动（推荐）

直接双击 `wharttest-node.exe`（或运行 `./wharttest-node`）：
- **有桌面环境的电脑**（Windows / macOS / 带 `$DISPLAY` 或 `$WAYLAND_DISPLAY` 的 Linux）：自动在本机 `127.0.0.1` 随机端口启动配置页面并打开默认浏览器，可在页面里填写控制面地址、注册令牌、允许访问目录及安全开关，同时查看实时连接状态与日志（支持通过 `wharttest-node ui --no-browser` 仅输出带一次性鉴权令牌的本地访问链接）。
- **无图形界面的服务器终端**（SSH / 无桌面 Linux）：自动进入终端交互向导，按提示输入控制面地址、一次性注册令牌与工作目录后自动保存并连接；已有凭据时回车即可复用重连（也可显式执行 `wharttest-node cli`）。

### 方式二：无交互命令行模式（适合脚本与服务托管）

在平台 **执行节点** 点击 **接入节点** 获取一次性令牌，然后在目标机执行：

```powershell
# Windows
.\wharttest-node.exe join --server http://127.0.0.1:8080 --token wht_reg_... --root D:\work\demo-workspace
```

```bash
# Linux / macOS
./wharttest-node join --server http://127.0.0.1:8080 --token wht_reg_... --root /tmp/demo-workspace
```

`join` 会换取长期凭据并原子写入 `~/.wharttest-node/state.json`（权限 `0600`），随后建立反向 WebSocket 隧道并在项目中可用。

### 2. 重启后重连

```bash
./wharttest-node run --config ./node-policy.yaml
```

可通过 `init-policy` 生成本地策略模板（Path Jail、命令黑名单、最小环境变量白名单、`readOnly`、`allowShell`；本地策略不允许控制面远程放宽）：

```bash
./wharttest-node init-policy --root /tmp/demo-workspace --output ./node-policy.yaml
```
