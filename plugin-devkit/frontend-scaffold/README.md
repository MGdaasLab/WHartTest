# WHartTest 插件前端脚手架

这是 T2 插件前端的可运行模板：React 18 + TypeScript + Vite + Ant Design。它沿用测试用例插件已整理出的前端结构，内置宿主桥接、主题接入、通用组件、双语示例页和概览卡片。

## 结构

```text
frontend-scaffold/
├── index.html
├── plugin.template.yaml          # T2 插件清单模板
├── public/
│   ├── bridge.js                 # 每个插件独立携带的 T2 桥客户端
│   └── theme-fallbacks.css       # 宿主 Token 的离线兜底
└── src/
    ├── api.ts                    # plugin.invoke / read / write / bridge 错误工具
    ├── App.tsx                   # ConfigProvider + antd App 装配
    ├── components/               # AppDialog、AppTable、AppPagination、AppForm 等通用件
    ├── hooks/
    │   ├── useHost.tsx           # 宿主握手、语言/主题/项目/版本/导航上下文
    │   └── usePluginModalMask.ts # 弹窗最大化信号；蒙版仍留在插件 iframe 内
    ├── i18n/                     # Language 与通用弹窗文案
    ├── pages/example/            # 业务示例：页面表格 + 卡片概览
    ├── styles.css                # scaffold 页面布局
    ├── _ant.scss                 # antd 覆盖样式
    ├── _base.scss                # 基础 reset / 滚动条 / 字体
    ├── _common.scss              # 通用工具样式
    └── theme/
        ├── antdTheme.ts          # theme.json → antd ThemeConfig
        └── theme.json            # 品牌色与 antd 组件 Token
```

## 本地开发

```bash
pnpm install
pnpm -C plugin-devkit/frontend-scaffold run dev
pnpm -C plugin-devkit/frontend-scaffold run typecheck
pnpm -C plugin-devkit/frontend-scaffold run test
pnpm -C plugin-devkit/frontend-scaffold run build
```

`pnpm dev` 只渲染示例页面，适合调 UI；完整宿主上下文仍要在 WHartTest 项目页的插件 iframe 中验收。

已安装插件的热更新构建：

```powershell
$env:WHARTTEST_PLUGIN_DEV_UI_TARGET="data/storage/plugins/<plugin-id>/versions/<version>/frontend/dist"
pnpm -C plugin-devkit/frontend-scaffold exec vite build --watch
```

构建完成后刷新插件页。这个变量只用于本地联调，不设置时是普通构建。

## 接入为新插件

1. 复制 `frontend-scaffold/` 到插件目录，例如 `bundled-plugins/<your-plugin>/frontend/`。
2. 在根目录 `pnpm-workspace.yaml` 的 `packages` 中加入该 frontend 路径，再执行 `pnpm install`。
3. 复制并重命名 `plugin.template.yaml` 为 `wharttest.plugin.yaml`；替换插件 id、名称、菜单文案和 `/scaffold` 路由，并按发布流程更新 `source` 元数据与 checksum。
4. 替换 `src/pages/example/` 为业务页面；保留 `src/components/`、`src/hooks/`、`src/i18n/dialog.ts`、`src/theme/`、`public/bridge.js` 和 `public/theme-fallbacks.css`。
5. 有 T1 后端时，把 `src/pages/example/hooks/useTasks.ts` 里的 `USE_PLUGIN_BACKEND` 改为 `true`，并实现：
   - `tasks/list`（GET，返回 `{ items, total }`）
   - `tasks/create`（POST）
   - `tasks/update`（POST）
   - `tasks/delete`（POST）
6. 页面请求统一走 `src/api.ts` 的 `read` / `write`；用户可见文案使用 `Record<Language, ...>` 成对维护中文和英文。

## 已内置的基础能力

- T2 桥握手与 `host.context` 上下文同步。
- 宿主主题 Token 注入、浅/深兜底与 antd 主题。
- 页面 / 卡片双 surface。
- 搜索、表格、独立分页、新建/编辑弹窗、删除确认。
- 插件自身弹窗蒙版保持在 iframe 内；`host.modal.mask` 让宿主补全局壳层蒙版，最大化时再抬升 iframe。
- 只读上下文的按钮禁用；实际写权限仍以后端/服务端校验为准。
- 中英双语示例。
- `tasks/*` action 的 API 调用形状；未接后端时自动使用内存示例数据。

## 红线

- T2 插件颜色只使用宿主推送 Token 或 `theme.json` 的 antd Token，不要在业务 CSS 里写品牌色。
- 不修改 `sandbox` 行为；不引入 `allow-same-origin`。
- `host.*` 能力必须在清单 `apiAllowlist` 中精确声明。
- `AppDialog`、`AppTable`、`AppPagination` 等通用件随插件复制使用，不从其他插件或宿主跨包导入。
