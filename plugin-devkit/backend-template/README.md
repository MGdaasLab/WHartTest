# 插件后端模板(T1 JSON-RPC Worker)

`create-wharttest-plugin` 生成的后端起点,基于 `wharttest-plugin-sdk`:

```text
backend/
├── pyproject.toml      # 依赖 wharttest-plugin-sdk;uv sync 安装
├── conftest.py         # 让 tests/ 能直接 import worker
├── worker.py           # 动作处理器:status + tasks/*(内存示例数据)
└── tests/
    └── test_worker.py  # 直测示例:对 worker.handle_request 发 JSON-RPC 帧,不需要宿主
```

## 常用命令

```bash
uv sync                 # 安装依赖(含 dev 组的 pytest)
uv run pytest           # 跑动作直测
uv run ruff check .     # 静态检查(可选,配置已就位)
```

## 加一个新动作

1. `worker.py` 里加 `@worker.action("<域>/<动作>")` 处理器,返回 `{"ok": True, ...}` 或抛
   `PluginError(code, message)`。
2. 清单 `wharttest.plugin.yaml` 的 `entry.actionPermissions` 里登记该动作的权限点
   (读 = `project.view`,写 = `plugin.data.write`);清单里没登记的动作宿主会拒绝调用。
3. 前端用 `src/api.ts` 的 `read("<域>/<动作>", params)` / `write(...)` 调用。

更多约定(stdout 纪律、单帧上限、宿主上下文字段)见 `worker.py` 模块注释与项目根的
`docs/DEVELOPMENT.md`。
