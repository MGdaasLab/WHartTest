# __PLUGIN_NAME__(WHartTest 插件)

由 `create-wharttest-plugin` 生成的 WHartTest 3.0 插件项目。

- 插件 ID:`__PLUGIN_ID__`
- 路由前缀:`/__PLUGIN_SLUG__`
- 形态:T2 iframe 前端(React + antd + Vite)+ T1 JSON-RPC Worker 后端(Python)

## 目录结构

```text
.
├── wharttest.plugin.yaml   # 插件清单:与宿主的唯一契约(ID / 动作权限 / 页面挂载点)
├── frontend/               # T2 前端(构建产物 dist/ 会打进离线安装包)
│   ├── public/bridge.js    # T2 桥客户端(每个插件独立携带,不要修改)
│   └── src/
│       ├── api.ts          # read / write:经宿主桥调用后端动作的唯一入口
│       ├── pages/example/  # 示例任务页(演示 tasks/* 闭环,替换成你的业务)
│       ├── components/     # AppDialog / AppTable / AppPagination 等通用件
│       └── theme/          # 宿主主题 Token → antd 主题(不要自己写死色值)
├── backend/                # T1 后端(worker.py:status + tasks/* 内存示例)
└── docs/DEVELOPMENT.md     # 开发文档(开发循环 / 契约 / 打包安装 / 清单字段速查)
```

## 快速开始

```bash
# 1. 安装依赖
cd frontend && npm install && cd ..
cd backend && uv sync && cd ..        # 无后端形态跳过

# 2. 本地构建 + 打包离线安装包
npx create-wharttest-plugin pack      # 产出 release/<插件ID>-<版本>.zip

# 3. 安装到 WHartTest 实例
#    插件市场「离线安装」上传 release/ 下的 zip,
#    或 curl -X POST '<实例>/api/v1/plugins/install-offline' -F 'file=@release/xxx.zip'
```

安装启用后,在任意项目的左侧导航即可看到本插件页面。

## 常用命令

| 目录 | 命令 | 用途 |
| --- | --- | --- |
| frontend | `npm run dev` | 纯 UI 本地预览(无宿主上下文) |
| frontend | `npm run typecheck` / `npm run test` / `npm run build` | 类型检查 / 单测 / 构建 |
| backend | `uv run pytest` | 动作直测(无需宿主) |
| 根目录 | `npx create-wharttest-plugin pack` | 构建 + 打离线安装包 |

## 下一步

- 改业务:示例页在 `frontend/src/pages/example/`,后端动作在 `backend/worker.py`,改造路径见
  `docs/DEVELOPMENT.md`。
- 用 AI 开发:把 `AGENTS.md` 喂给你的 AI 编码助手,它已包含本项目的结构、红线与常见任务手册。
