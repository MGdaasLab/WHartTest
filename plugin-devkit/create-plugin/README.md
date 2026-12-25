# create-wharttest-plugin

WHartTest 3.0 插件脚手架:交互式生成前后端俱全的插件项目,并把项目打成可离线安装的 zip。

```bash
npm create wharttest-plugin            # 发布后;仓内开发用 node bin.mjs
create-wharttest-plugin my-plugin      # create-vue 式:问 ID、名称,多选功能(后端 / 概览卡片)
create-wharttest-plugin pack           # 在生成的项目根目录:构建前端 + 打 release/*.zip
```

- 生成物遵循 `bundled-plugins/test-cases` 的目录结构(清单 + frontend/ + backend/),
  示例页与后端 `tasks/*` 动作开箱即通。
- 模板单一事实源在本仓 `plugin-devkit/frontend-scaffold/` 与 `backend-template/`,
  `npm run sync` 收进 `templates/`;`tests/test_plugin_scaffold_consistency.py` 防漂移。
- 面向外部社区开发者的发布形态是公网 npm 包 `create-wharttest-plugin`;发布前置条件
  (npm 上架、`wharttest-plugin-sdk` 上 PyPI、对外文档)见 devkit README 与发布清单。
