# 语音输入插件 (`com.wharttest.voice-input`)

> 在本机使用 **SenseVoice**（`sherpa-onnx` ONNX 离线推理）将语音转写为文字，并可选切换 OpenAI 兼容 HTTPS 远程 STT 服务。

## 目录结构

```text
bundled-plugins/voice-input/
├── wharttest.plugin.yaml     # 插件清单（client.entry -> frontend/dist/index.html）
├── backend/                  # T1 Python 后端
│   ├── worker.py             # T1 JSON-RPC 2.0 stdio 工作进程（status / transcribe / config 等）
│   ├── sensevoice_engine.py  # SenseVoice 本地推理引擎（sherpa-onnx）
│   ├── openai_engine.py      # OpenAI 兼容远程 STT 引擎
│   └── stt_registry.py       # 受管配置存储（API Key 加密落盘）
└── frontend/                 # React 18 + TypeScript(strict) + Vite 6 + antd 6 前端
    ├── public/bridge.js      # 宿主桥客户端（每个插件独立携带）
    └── src/                  # api 桥封装 / hooks / i18n(zh/en) / theme / pages
```

## 前端构建

```bash
# 全量安装后从仓库根目录构建（Dockerfile 的 web 阶段同样执行）
pnpm install
pnpm run build:voice-input-ui
# 产物位于 bundled-plugins/voice-input/frontend/dist/

# 开发调试（可选）：dist 同步随 vite build(--watch) 生效（closeBundle 钩子），watch 模式每次
# 产出后自动覆盖到已安装插件目录，刷新插件页即可；vite dev server 不做同步。
WHARTTEST_PLUGIN_DEV_UI_TARGET=<已安装插件>/frontend/dist \
  pnpm -C bundled-plugins/voice-input/frontend run build -- --watch

# 质量门禁
cd bundled-plugins/voice-input/frontend && pnpm run typecheck && pnpm test
```

## 随部署预置与启用方式

本插件作为平台 **部署预置插件（bundled plugin）** 随代码仓库与官方镜像一起分发，位于 `bundled-plugins/voice-input/`（Docker 镜像内通过 `WHARTTEST_BUNDLED_PLUGINS_DIR=/app/bundled-plugins` 自动发现）。

- 首次部署后**默认已安装但处于停用状态**，且受预置插件保护（不支持在插件市场卸载或通过「从文件安装」上传同名压缩包覆盖）。
- 管理员（具备 `plugin.edit` 权限）只需打开 **「插件市场」**（`/app/plugin-market`），找到 **「语音输入」** 点击 **启用**。
- 启用后，基座会在受管隔离环境 `<WHARTTEST_STORAGE_DIR>/plugin-venv` 中自动安装 `sherpa-onnx` 并重启 T1 工作进程，随后自动按顺序从受信任镜像源（ModelScope 主镜像 → `hf-mirror.com` → ModelScope 备用镜像 → GitHub Release → HuggingFace，并校验 SHA-256 完整性）拉取 SenseVoice INT8 模型到受管插件数据目录：
  `<WHARTTEST_STORAGE_DIR>/plugin-data/com.wharttest.voice-input/models/sensevoice-int8`

## 离线 / 无外网环境部署模型

若生产环境无法访问公网模型源，可通过以下任一方式预置 SenseVoice INT8 模型权重（需包含 `model.int8.onnx` 与 `tokens.txt`）：

1. **随预置插件目录分发**：将 `model.int8.onnx` 与 `tokens.txt` 放入 `bundled-plugins/voice-input/models/`（或自定义构建镜像时打包进 `/app/bundled-plugins/voice-input/models/`），启用插件即可直接识别为内置模型。
2. **挂载受管插件数据目录**：将模型文件放置或挂载到 `<WHARTTEST_STORAGE_DIR>/plugin-data/com.wharttest.voice-input/models/sensevoice-int8`（也可在插件数据目录内新建子目录，并在插件设置页的「自定义本地模型目录」填写相对路径，如 `models/sensevoice-int8`；或通过环境变量 `WHARTTEST_VOICE_DATA_DIR` 指定独立持久化挂载目录）。

## 权限与安全说明

- **权限分级**：插件配置页（`/voice-input`）及启用/停用、配置更新、模型下载/删除、服务连通测试等管理动作需要操作级点 `plugin.edit`；普通成员具备 `project.view` 即可在对话输入栏使用麦克风录音与语音转写。
- **默认交互安全**：出厂默认关闭自动发送（`autoSend: false`）与持续语音对话（`continuous: false`），转写结果默认先填入输入框，管理员可按需在设置页调整。
- **传输与存储安全**：OpenAI 兼容远程 STT 端点强制使用 `https://` 且禁止自动跟随重定向；API Key 在受管插件数据目录中加密落盘，响应仅返回掩码；模型下载仅允许受信任源域名（`modelscope.cn`、`hf-mirror.com`、`huggingface.co`、`github.com`）并阻断内网地址、校验内置源 SHA-256 与防范解压炸弹。

## 包含的 4 个核心组件

| 组件 | 标识 | 职责 |
|---|---|---|
| 语音识别 | `speech-to-text` | 管理本地 / 远程语音识别服务并切换当前引擎 |
| SenseVoice 本地识别 | `speech-to-text-sensevoice` | 自动检出依赖、支持预置或受信任镜像源下载 SenseVoice INT8 模型并执行离线转写 |
| 语音转写接口 | `api-speech-to-text` | T1 JSON-RPC 2.0 后端服务，暴露 `/api/v1/x/com.wharttest.voice-input/transcribe` 与 `status` 等动作 |
| 录音输入 | `chat-voice-input` | 通过 `chat.composer.action` 在对话页与快捷对话输入栏提供麦克风采集与文本插入 |
