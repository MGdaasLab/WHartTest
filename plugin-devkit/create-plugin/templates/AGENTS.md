# AGENTS.md — 给 AI 编码助手的项目指南

本仓库是一个 **WHartTest 3.0 插件项目**(ID:`__PLUGIN_ID__`),由 `create-wharttest-plugin`
生成。架构一句话:T2 iframe 前端(React + antd + Vite)经宿主桥调用 T1 JSON-RPC Worker 后端
(Python,基于 `wharttest-plugin-sdk`),清单 `wharttest.plugin.yaml` 是插件与宿主的唯一契约。
纯前端形态没有 `backend/` 目录,示例页自动降级为内存数据。

## 目录地图

| 路径 | 职责 |
| --- | --- |
| `wharttest.plugin.yaml` | 清单:ID / 动作权限 / 页面挂载点 / 桥能力白名单,**改动作必改这里** |
| `frontend/src/api.ts` | `read` / `write`:前端调用后端动作的唯一入口;`isUnavailableAction` 判断动作缺失降级 |
| `frontend/src/pages/example/` | 示例任务页(tasks/* 闭环),是业务页面的样板;`hooks/useTasks.ts` 顶部的 `USE_PLUGIN_BACKEND` 开关控制是否真调后端 |
| `frontend/src/components/` | AppDialog / AppTable / AppPagination / AppForm 等通用件,复用它们,别另起炉灶 |
| `frontend/src/theme/` | 宿主主题 Token → antd 主题映射 |
| `frontend/public/bridge.js` | T2 桥客户端,**不要修改** |
| `backend/worker.py` | 动作处理器(`@worker.action`),内存示例数据在 `_TASKS` |
| `backend/tests/test_worker.py` | 动作直测样板(对 `worker.handle_request` 发 JSON-RPC 帧,无需宿主) |
| `docs/DEVELOPMENT.md` | 人读的开发文档(契约表 / 打包安装 / 字段速查) |

## 常用命令

```bash
cd backend  && uv sync && uv run pytest          # 后端动作直测
cd frontend && npm install                        # 前端首次
cd frontend && npm run typecheck && npm run test && npm run build
npx create-wharttest-plugin pack                  # 根目录执行:构建 + 打 release/*.zip
```

## 红线(违反会导致插件装不上或运行异常)

1. **动作与清单必须成对**:后端新增 `@worker.action("x/y")` 时,必须在清单
   `entry.actionPermissions` 登记权限点(读 = `project.view`,写 = `plugin.data.write`);
   没登记的动作普通用户调用返回 403,仅持 `plugin.manage` 的管理员可调。前端 `apiAllowlist` 不声明的能力一律不可用。
2. **stdout 纪律**:worker 的 stdout 只能承载 JSON-RPC 帧,任何 `print` 都会破坏协议;
   诊断一律 `ctx.log()`(stderr)。
3. **业务失败用 `PluginError(code, message)`**,不要抛裸异常或返回 200 包装;协议层会把它
   转成 `{ok: false, code, message}`。
4. **单帧 900KB 上限**:列表动作必须分页,超限结果会被替换为 `response_too_large`。
5. **前端不判权**:按钮显隐可以参考宿主下发的只读状态,真正的写权限校验在服务端 / 宿主;
   不要在页面里自建权限表。
6. **颜色只用主题 Token**(`theme/` 与宿主推送的设计变量),业务 CSS 不写死品牌色值。
7. **文案中英成对**:用户可见文案用 `Record<Language, string>` 同时给中文和英文。
8. **不加 `allow-same-origin`、不改 `sandbox`、不改 `public/bridge.js`**——T2 沙箱边界。
9. 动作名 / payload 字段与前端调用保持同源:改动 tasks/* 契约时,`worker.py`、
   `useTasks.ts`、`docs/DEVELOPMENT.md` 的契约表三处一起改。

## 常见任务手册

**新增动作**:worker.py 加处理器 → 清单 `actionPermissions` 登记 → 前端 `read`/`write` 调用
→ 补一条 `tests/test_worker.py` 直测。

**新增页面**:`frontend/src/pages/<name>/` 建页面并在 `App.tsx` 挂路由;要独立导航入口时,
在清单 `client.slots` 加 `project.nav.item` + `project.page.route` 一对,path 以
`/__PLUGIN_SLUG__/` 开头;路由建议带权限点声明(参考现有 slot 的 `permission` 字段,
纯前端形态按需补)。

**换掉示例数据**:`_TASKS` 的内存读写替换为真实存储(SQLite / 文件 / 经 `ctx.outbound`
访问白名单 HTTP 接口),动作契约与前端零改动。

**发新版本**:清单 `version`、`backend/pyproject.toml` 的 `version`、`worker.py` 的
`PLUGIN_VERSION` 三处同步改,然后 `pack` 重新打包上传(离线安装按版本叠加,市场里启用
新版本)。

## 完成定义(DoD)

- `uv run pytest`(backend/)全绿;
- `npm run typecheck && npm run test && npm run build`(frontend/)全绿;
- `npx create-wharttest-plugin pack` 能产出 zip,且内容含 `frontend/dist/index.html`;
- 用户可见文案中英成对,浅 / 深主题下无可读性问题。
