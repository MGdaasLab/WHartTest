# __PLUGIN_NAME__ 开发文档

本插件由 `create-wharttest-plugin` 生成,形态为 WHartTest 3.0 的 T2 iframe 前端 + T1
JSON-RPC Worker 后端(纯前端形态没有 backend/)。本文覆盖日常开发要用的全部内容;给 AI
编码助手的项目指南见根目录 `AGENTS.md`。

## 前置要求

| 工具 | 版本 | 用途 |
| --- | --- | --- |
| Node.js | ≥ 18 | 前端构建与脚手架 CLI |
| Python | ≥ 3.12 | 插件后端 worker(宿主直接以子进程方式运行它) |
| uv | 任意近期版本 | 后端依赖管理(`uv sync` / `uv run`) |

WHartTest 实例:任意可访问的 WHartTest 3.0 环境,安装插件需要具备 `plugin.install` 权限。

## 本地开发循环

```bash
# 后端:装依赖 + 动作直测(不需要宿主)
cd backend
uv sync
uv run pytest

# 前端:装依赖 + 检查 + 构建
cd ../frontend
npm install
npm run typecheck     # tsc --noEmit
npm run test          # vitest
npm run build         # 产出 dist/
```

`npm run dev` 只渲染示例页,适合调样式;完整的宿主上下文(语言 / 主题 / 项目 / 版本 /
权限)只能在 WHartTest 项目页的插件 iframe 里验证。已安装插件的静默热更联调(可选进阶):
把构建目标指向实例已安装插件的数据目录后 `npx vite build --watch`:

```powershell
$env:WHARTTEST_PLUGIN_DEV_UI_TARGET="<实例数据目录>/storage/plugins/__PLUGIN_ID__/versions/<版本>/frontend/dist"
npx vite build --watch
```

## 前后端契约:tasks/* 动作

示例页演示的闭环就是本插件的默认契约。前端统一经 `src/api.ts` 的 `read` / `write` 调用
(它们把动作名、GET/POST 语义、项目 / 语言 / 版本上下文都组装好),后端每个动作在
`backend/worker.py` 用 `@worker.action("...")` 实现:

| 动作 | 语义 | 入参(payload) | 返回 | 权限点 |
| --- | --- | --- | --- | --- |
| `status` | GET | — | `{ok, plugin, version, tasks}` | `project.view` |
| `tasks/list` | GET | `page`, `pageSize` | `{ok, items, total, page, pageSize}`,item 含 `id/title/owner/status/updatedAt` | `project.view` |
| `tasks/create` | POST | `title`, `owner?`, `status?` | `{ok, item}` | `plugin.data.write` |
| `tasks/update` | POST | `id` + 要改的字段 | `{ok, item}` | `plugin.data.write` |
| `tasks/delete` | POST | `id` | `{ok, deleted}` | `plugin.data.write` |

约定:

- 业务失败抛 `PluginError(code, message)`,调用方收到 `{ok: false, code, message}`;
  未知动作由协议层回 -32601,不会崩 worker。
- `status` 是 todo / doing / done 三态。
- 后端示例数据在内存里(worker 常驻进程),接入真实存储时替换 `_TASKS` 的读写,契约不变。
- 纯前端形态(生成时未选后端)里,示例页走内存 demo 数据,`useTasks.ts` 的
  `USE_PLUGIN_BACKEND` 为 `false`;有后端形态为 `true`,加载失败自动降级回 demo。

## 打包与安装到实例

```bash
npx create-wharttest-plugin pack        # 在项目根目录执行:构建前端 + 打包 + 重算 checksum
```

- 产物:`release/<插件ID>-<版本>.zip`,内容为清单 + `backend/` 源码 + `frontend/dist`
  预构建产物 + 文档;不含 node_modules / .venv / release 自身。
- 安装:插件市场「离线安装」入口上传,或:

```bash
curl -X POST '<实例地址>/api/v1/plugins/install-offline' \
     -H 'Authorization: Bearer <token>' -F 'file=@release/<插件ID>-<版本>.zip'
```

- 安装后在插件市场里「启用」,再到项目左侧导航进入页面。升级 = 改版本号重新 pack 上传。

## 清单(wharttest.plugin.yaml)字段速查

| 字段 | 说明 |
| --- | --- |
| `id` | 反向域名(`com.<厂商>.<名称>`),全局唯一,**发布后不要改** |
| `kind` / `tier` | 有后端:`module` / `T1`;纯前端:`ui` / `T2` |
| `entry.command` | 宿主启动 worker 的命令,默认 `python -u backend/worker.py` |
| `entry.actionPermissions` | **动作 → 权限点映射;新增动作必须在这里登记,否则宿主拒绝调用** |
| `permissions` | 本插件声明要使用的平台权限点(`project.view` / `plugin.data.write`) |
| `client.apiAllowlist` | 前端可用的宿主桥能力;按需精确追加(如 `host.download`),不声明即拒绝 |
| `client.slots` | 页面挂载点:左侧导航(`project.nav.item`)+ 路由页(`project.page.route`);概览卡插件渲染已下线,插件以「指标」参与项目概览(T1 声明顶层 `overview.metrics` + worker 动作 `overview/metric`,见 docs/前端插件契约.md §9) |
| `source.checksum` | 包自证指纹,由 `pack` 重算,手工编辑清单后跑一次 pack 即可 |

## 常见改造

**新增一个动作**(以 `notes/list` 为例):

1. `backend/worker.py`:`@worker.action("notes/list")` 处理器,分页返回;
2. 清单 `entry.actionPermissions` 登记 `notes/list: project.view`;
3. 前端 `read('notes/list', { page: 1 })` 调用,页面代码照示例页组织。

**新增页面**:在 `frontend/src/pages/` 建目录,`App.tsx` 里挂路由;需要在左侧导航多一个入口
时,在清单 `client.slots` 增加一对 `project.nav.item` + `project.page.route`(path 以
`/__PLUGIN_SLUG__/` 开头)。

**改文案**:用户可见文案一律中文 + 英文成对(参考示例页 `Record<Language, …>` 的写法),
这是插件接入宿主 i18n 的硬要求。

**发新版本**:同步改三处版本号——清单 `version`、`backend/pyproject.toml`、
`backend/worker.py` 的 `PLUGIN_VERSION`——然后 `pack` + 上传。

## 常见问题

- **页面报「bridge not ready」**:iframe 没完成与宿主的握手。本地 `npm run dev` 没有
  宿主,属预期;装进实例仍报,检查清单 `client.apiAllowlist` 是否包含动作所需能力。
- **调用动作返回 -32601 / 未知动作**:后端没实现,或清单 `actionPermissions` 没登记。
- **动作返回被替换为 `response_too_large`**:单帧结果超过 900KB,给列表动作加分页。
- **安装后页面 404**:清单 `client.entry` 指向 `frontend/dist/index.html`,确认打包时
  已包含构建产物(pack 默认会构建)。
