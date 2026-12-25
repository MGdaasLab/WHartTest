"""接口测试 AI 弹窗「关闭即丢弃」的回归（WHTEST-1342 / WHTEST-1343）——已迁移到前端 vitest。

本文件原来的 7 个用例在 ``node --test`` 的 ``vm`` 沙箱里驱动真实的 ``ui/ai.js`` 与桩桥，钉住：

- 全成功且已保存的任务随关闭 / 换版本丢弃，请求按视图捕获的任务版本走，只丢一次；
- 换项目够不着旧项目的任务就不发丢弃，回到该项目仍能在结果页丢掉它；
- 丢弃失败不留标记，下次打开仍回到结果页且能从那里再丢；
- 在途的丢弃落定即清，重开时先等它们落定再取任务；
- 不是全成功的任务（部分失败 / 保存失败 / 结果被裁 / 已取消）关闭与切换都不丢。

接口测试插件前端重写为 React（``bundled-plugins/api-testing/frontend/``）并随本 MR 删除
``ui/`` 目录后，这套语义对着 ``frontend/src/pages/api-testing/components/AiDialog.tsx`` 的
真实实现钉在 ``frontend/src/pages/api-testing/components/AiDialog.test.tsx``（桩桥 +
jsdom 渲染，服务端任务按「项目 / 版本」各存一条，丢弃可拒绝或挂起）。本文件不再承载用例。
"""
