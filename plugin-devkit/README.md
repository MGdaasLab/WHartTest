# WHartTest 插件开发套件(`plugin-devkit/`)

放置插件开发所需的脚手架、模板与 SDK 源码:

```text
plugin-devkit/
├── frontend-scaffold/   # 插件前端模板源(React + antd,T2)
├── backend-template/    # 插件后端模板源(Python T1 worker,基于 SDK 的 tasks/* 最小闭环)
├── create-plugin/       # 脚手架 CLI(npm 包 create-wharttest-plugin:交互式生成 + pack 打包)
└── backend-sdk/         # 插件后端 SDK(Python,wharttest-plugin-sdk)
```

- 前端模板与后端 SDK 分目录维护,互不混淆。
- 后端 SDK 当前只提供 Python 版本:`wharttest-plugin-sdk`(导入名 `wharttest_plugin_sdk`),零运行时依赖,`cryptography` 仅用于可选的密封原语。它以普通 Python 包随控制面安装(`uv sync` / 镜像内 `uv pip install ./plugin-devkit/backend-sdk`),插件后端只声明依赖、不拷贝源码。它封装基座对 T1 插件后端开放的能力:JSON-RPC Worker 运行时、`_host` 上下文、项目出网白名单与安全 HTTP 客户端、secret 密封原语、通知事件队列、插件数据目录。
- `create-plugin` 是给插件开发者的入口:`npm create wharttest-plugin`(发布后)或仓内
  `node plugin-devkit/create-plugin/bin.mjs` 交互式生成插件项目(可选 T1 后端 / 概览卡片),
  `... pack` 子命令把项目打成 `install-offline` 可装的离线包。`templates/` 由
  `npm run sync` 从上面两个模板源收进包里,`tests/test_plugin_scaffold_consistency.py`
  保证两边不漂移——改模板先改 `frontend-scaffold` / `backend-template`,再同步。
- 使用说明与示例见 [`backend-sdk/README.md`](backend-sdk/README.md)、
  [`frontend-scaffold/README.md`](frontend-scaffold/README.md) 与
  [`create-plugin/README.md`](create-plugin/README.md)。
