<div align="center">

<img src="./apps/web/src/assets/logo.svg" alt="WHartTest" width="96" />

# WHartTest

**AI 智能验证与质量保障平台 · 原生 MCP**

*把每一次 AI 编码，都验证到可交付*

[English](./README.md) | 简体中文

[![Version](https://img.shields.io/badge/Version-3.0.0-0187e2)](./pyproject.toml)
[![License](https://img.shields.io/badge/License-WHartTest%20OSS%20(Apache%202.0%20%2B%20附加商业条款)-0187e2)](./LICENSE)
[![Python](https://img.shields.io/badge/Python-3.12-14d071)](./pyproject.toml)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.115-14d071)](./apps/server/pyproject.toml)
[![React](https://img.shields.io/badge/React-18%20%2B%20TypeScript-0187e2)](./apps/web/package.json)
[![MCP](https://img.shields.io/badge/MCP-OAuth%202.1%20%2B%20PAT-00a896)](./skills/wharttest-mcp/README.md)

[核心定位](#核心定位) · [验证闭环](#验证闭环) · [核心能力](#核心能力) · [架构与安全](#架构与安全) · [版本能力边界](#版本能力边界) · [快速开始](#快速开始) · [常见问题](#常见问题) · [开源许可与商业授权](#开源许可与商业授权)

</div>

<div align="center">

<img src="./docs/images/wharttest-3.0-promo.gif" alt="WHartTest 3.0 产品介绍动图预览" width="840" />

</div>

---

## 核心定位

**WHartTest —— 面向 AI Coding 时代的开源质量工程平台**：以 AI 智能体为协同核心，把**需求、用例、接口与 UI 自动化**连成可审计的验证闭环。

每条 AI 代码提交，自动对齐需求基线、跑通回归验证、留下可审计的证据链——**每一次变更都可验证，每一次交付都可信任**。

> **开源 & 私有化部署**：社区版开源免费，可部署在本地或企业内网服务器，数据、模型、密钥与证据链全部自主可控。

---

## 解决的核心问题

| 常见痛点 | WHartTest 的解法 |
| --- | --- |
| **需求漂移**：迭代快，需求基线与实际代码很快对不上 | 集成 Git 变更集与**需码对照**，增量识别受影响需求，经团队确认后补录或归档 |
| **资产断层**：需求、用例、接口、UI 脚本分散在多处 | 以 `REQ` 编号串联需求 → 功能用例 → 接口场景 → UI 自动化的完整追溯链 |
| **工具孤岛**：AI 编程工具写完代码仍需人工切工作台回归 | 通过**双向 MCP** 互联：AI Coding 工具直接发起验证，失败归因与证据自动回写修复重跑 |
| **结果难审**：AI 直接改用例、静默报错、缺少可复核证据 | 统一「待评审闸门」与逐字段采纳；失败留存截图与 DOM 快照，沉淀可审计报告 |

---

## 验证闭环

```text
  AI Coding 工具 / 外部智能体
            │  ▲
   双向 MCP │  │ 失败归因 / 证据回写
            ▼  │
  WHartTest 质量验证中枢（调度用例 · 执行门禁 · 归档证据）
            │
            ▼ 反向 WebSocket（零入站端口）
  wharttest-node 执行节点（Web 应用 / API 服务 / 本地策略锁定）
            │
            ▼
  HTML 报告 · 截图与 DOM 快照 · pytest 工程导出 · 追溯链入库
```

1. **MCP 调用**：AI Coding 工具通过双向 MCP 发起验证请求，无需切换工作台；
2. **平台验证**：质量验证中枢按需求基线调度用例，通过 `wharttest-node` 在隔离上下文中执行 Web 与 API 回归；
3. **打回重做**：门禁未通过时保留失败截图、DOM 快照与根因分析，将失败原因打回智能体修复并重跑；
4. **证据回写**：验证通过后归档单文件报告、用例与追溯链，全程可审计。

---

## 核心能力

功能即插件——平台默认预置面向质量工程的 **4 大业务插件**（另附语音输入辅助插件），可按需启用或停用：

| 业务插件 | 核心能力 |
| --- | --- |
| **需求管理** | 支持 `.docx` / `.pdf` / `.md` / `.txt` 导入解析、行级 Diff 对比版本升版影响、AI 增量拆解与多维评审（输出 0–100 综合评分与确定性结论）；支持 **需码对照**、Git 变更集周段差异说明与只读主动唤醒，经团队确认后补录或归档需求 |
| **测试用例** | 关联 `REQ` 编号的用例库、AI 批量生成草稿；统一先入「待评审」闸门，编辑时提供优化建议与逐字段采纳；支持 Excel 导入导出与跨版本带引用复用 |
| **接口测试** | 解析 OpenAPI 3 / Swagger 2 / cURL 构建接口测试项；支持多步场景变量串联、CSV 数据驱动、在线调试与后台顺序回归，结果可分页查询；支持经执行节点访问内网或本机服务 |
| **UI 自动化** | 支持自然语言起草、节点真实浏览器探索录制与步骤编排（含 `upload` 文件上传）；基于 Playwright（Chromium）独立上下文执行，支持「主备定位器链」自动自愈、失败截图与 DOM 快照归档、AI 根因诊断与一键确认回写，可导出零外链单文件 HTML 报告与标准 **`pytest`** 工程 |
| **语音输入** | 本机录音转文字辅助输入（首次使用按指引安装依赖） |

> 除预置插件外，支持**插件自主开发**：既可在对话中开启「插件开发模式」由 AI 协助按需创建插件，也可通过 [`plugin-devkit/`](./plugin-devkit/README.md) 脚手架自行研发与接入。

---

## 架构与安全

- **工程基座 + 功能即插件**：底层提供 RBAC、Git、凭据、执行节点，智能体执行层基于阿里开源的 **AgentScope** 构建；业务插件独立运行，支持 **T0 签名二进制 / T1 独立进程 / T2 沙箱 `iframe`** 三级隔离。
- **插件自主开发（AI 辅助 + 开发套件）**：
  - **对话式创建**：在对话输入框左下角点击 `+` 开启**「插件开发模式」**，描述想要的页面、工具、统计指标或外部系统连接，由 AI 在受控边界内生成并挂载新插件；
  - **工程化自研**：基于仓库自带的 [`plugin-devkit/`](./plugin-devkit/README.md)（前端脚手架、Python T1 后端模板、SDK 与 `create-wharttest-plugin` CLI）深度开发；
  - **安全互操作与指标集成**：新插件支持按 6 重门控开放/消费跨插件接口（`exports` / `consumes`），也可通过 `overview.metrics` 将指标直接接入项目概览自由网格图表卡；停用或卸载均不破坏核心主数据。
- **开放协议**：
  - 向内扩展：支持远程 HTTP / SSE MCP 接入与 OpenAI 兼容多模型协议；
  - 向外开放：提供平台对外 MCP Server，AI Coding 客户端可按 [`skills/wharttest-mcp/`](./skills/wharttest-mcp/README.md) 快速接入。
- **单文件执行节点（`wharttest-node`）**：
  - 零参数启动、通过**反向 WebSocket** 接入控制面，**无需开放入站端口**；
  - 在节点本地锁定目录白名单、只读 / Shell 开关与高危命令黑名单，控制面无法远程放宽；运行中的任务可随时取消；
  - 覆盖 `linux`（`amd64` / `arm64` / `loong64`）、`darwin`（`amd64` / `arm64`）、`windows`（`amd64` / `arm64`）。
- **默认拒绝与全链路安全**：
  - 默认拒绝、出网白名单放行、云元数据网段拦截、防 DNS 重绑定；
  - 严格 Origin 校验、凭据加密「只写不读」、全链路脱敏；
  - 支持 SSO、操作审计日志（`oplogs`）与模型请求日志。
- **可观测与通知**：项目概览支持 **12 列方形格自由网格**仪表盘；内置站内信、邮件与 Webhook 多渠道反馈通知，仓库与版本事件可触发只读主动唤醒。

---

## 版本能力边界

以下为当前版本（3.0.0）已核对仓库实现的边界说明：

| 能力维度 | 当前支持 | 暂不支持 |
| --- | --- | --- |
| 代码仓库读取 | Git Smart HTTP、多仓库锚点、变更集与单提交 diff | SSH 传输、代理出站 |
| 文档导入 | `.docx` / `.pdf`（含文本层）/ `.md` / `.txt` | 扫描件 OCR、旧版 `.doc` |
| 外部 MCP 接入 | 远程 HTTP / SSE、平台对外 MCP Server | 本地 `stdio` |
| UI 自动化执行 | Chromium 后台顺序执行；同项目限 1 个活跃任务；跨项目默认并发 **4**（`WHARTTEST_UI_MAX_CONCURRENT_RUNS` 可配 `1–8`） | 定时执行、单任务内用例级并行 |
| UI 自动化交互 | 丰富动作（含 `upload` 文件上传，单文件 ≤ 8 MiB）与 13 种断言、主备定位器自愈、步骤截图与 Trace 分块回放 | 复杂拖拽 / 原生系统弹窗等 |
| AI 生成 UI 用例 | `wharttest__ui_case_generate` 探页 + **异步**浏览器实操验证（默认 `300s`，可配 `10–600s`），单批参考 ≤ 20、单次生成 ≤ 20 | 需执行节点在线且目标地址在出网白名单内 |

---

## 快速开始

使用 Docker Compose 即可在本地或内网服务器完成部署：

```bash
git clone https://github.com/MGdaasLab/WHartTest.git
cd WHartTest
cp .env.example .env
docker compose up -d --build
```

启动完成后访问 **http://localhost:8080**（团队部署请把 `localhost` 替换为服务器 IP 或域名）：

- 默认管理员账号：`admin@admin.com`
- 默认密码：`123456`

> **安全提醒**：首次登录后请立即修改管理员密码。

### 登录后建议先做 3 件事

1. **修改默认密码**并按需邀请团队成员、分配项目角色；
2. **接入大模型**：在「智能 → 模型配置」添加云端 OpenAI 兼容模型或内网私有模型；
3. **接入执行节点与 MCP**（按需）：启动 `wharttest-node` 接入执行机，并按 [`skills/wharttest-mcp/`](./skills/wharttest-mcp/README.md) 连接你的 AI Coding 工具。

### 常用维护命令

```bash
# 停止服务（保留数据）
docker compose down

# 拉取新版本并重建启动
git pull && docker compose up -d --build
```

---

## 常见问题

<details>
<summary><b>1. WHartTest 与 AI Coding 工具如何协同？</b></summary>
<br />
通过平台内置的对外 MCP Server 与配套技能 <a href="./skills/wharttest-mcp/README.md"><code>skills/wharttest-mcp/</code></a>，AI Coding 工具在编码过程中即可读取需求验收标准、同步接口与变更集、触发回归验证，并把失败原因带回修复重跑。
</details>

<details>
<summary><b>2. 没有现成需求文档也能用吗？</b></summary>
<br />
可以。使用内置的「全量探索式自动化测试」流程，提供登录地址、账号和密码后，AI 可操作真实浏览器探索页面、捕获接口、生成各层用例、分层执行并交付报告。
</details>

<details>
<summary><b>3. 数据、接口和凭据安全吗？</b></summary>
<br />
社区版支持完全私有化部署，数据与证据保存在自有服务器上。敏感凭据加密存储且「只写不读」，出网受默认拒绝与项目白名单管控，节点在本地锁定安全策略，全链路脱敏并记录审计日志。
</details>

<details>
<summary><b>4. 页面打不开或插件无响应怎么办？</b></summary>
<br />
请确认 Docker 服务正常运行且 8080 端口未被占用。首次启动会自动初始化数据库与预置插件，请等待约一两分钟后刷新；若仍异常，请在 Issue 中附上页面提示或启动日志。
</details>

---

## 参与开源与反馈

- 遇到问题或有改进建议，欢迎提交 **Issue**（附截图或复现步骤更佳）。
- 欢迎通过 **Pull Request** 贡献代码、文档或插件。
- 相关文档：[`docs/`](./docs) · [`plugin-devkit/`](./plugin-devkit/README.md) · [`bundled-plugins/ui-automation/README.md`](./bundled-plugins/ui-automation/README.md) · [`skills/wharttest-mcp/`](./skills/wharttest-mcp/README.md)

---

## 开源许可与商业授权

WHartTest 主仓库采用 **[WHartTest 开源许可协议](./LICENSE)**（中英双语，基于 **Apache License 2.0** 并附带附加商业条款）：

1. **规模门槛内免费使用**：个人使用及非商业研究（学术研究、基准测试、评测与教学）不受规模限制；企业或组织在自身及关联方合并口径下，只要**累计融资总额**与**年度总收入**均不超过 **1,000,000 美元**，即可免费内部使用或向第三方提供产品与服务。
2. **超出规模门槛需商业许可**：如合并口径下的累计融资总额或年度总收入任一项超过 **1,000,000 美元**，无论内部使用或向第三方提供服务，均须事先向**山东麦港数据系统有限公司**取得书面商业许可。
3. **标识义务**：未另行取得商业许可而向第三方提供产品或服务时，须显著展示“Powered by WHartTest”并链接至 `https://github.com/MGdaasLab/WHartTest`；若产品或服务无用户界面，则在公开可访问的文档、关于页面、API 文档或交付物 / 服务协议中展示。

再分发 WHartTest 或其衍生作品时，须同时附上本附加条款与 Apache License 2.0；单独标明适用其他许可的第三方组件仍受各自许可约束。完整内容请见 [`LICENSE`](./LICENSE)，Apache License 2.0 全文见 [apache.org/licenses/LICENSE-2.0](https://www.apache.org/licenses/LICENSE-2.0)。

如需咨询商业许可或商业授权，欢迎通过官方仓库渠道联系**山东麦港数据系统有限公司**维护团队。

<sub>本仓库提及的第三方产品名称、标识与商标均归各自权利人所有，仅用于识别与互操作说明。</sub>

---

## Star 增长曲线

<div align="center">

<a href="https://star-history.com/#MGdaasLab/WHartTest&Date">
  <img src="https://api.star-history.com/svg?repos=MGdaasLab/WHartTest&type=Date" alt="Star 增长曲线" width="1024" />
</a>

</div>
