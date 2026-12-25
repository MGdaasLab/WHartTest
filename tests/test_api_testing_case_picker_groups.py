"""测试用例选择器的分组与评审状态过滤（接口测试插件）——已迁移到前端 vitest。

本文件原来的 7 个用例在 ``node`` 的 ``vm`` 沙箱里驱动真实的 ``ui/i18n.js`` /
``ui/casegroups.js`` / ``ui/casepicker.js``（WHTEST-1421 交付的分组选择器）。接口测试插件
前端重写为 React（``bundled-plugins/api-testing/frontend/``）并随本 MR 删除 ``ui/`` 目录后，
这些钉子按真实实现迁走：

- 分组纯函数（坐标解析去重批量、快照回退、兜底组排尾、双语组文案）→
  ``frontend/src/pages/api-testing/components/casepicker/caseGroups.test.ts``；
- 共享选择器的真实交互（只列 approved、浏览收起 / 搜索展开、组头勾选状态、exclude 禁选）→
  ``frontend/src/pages/api-testing/components/casepicker/CasePickerModal.test.tsx``。

本文件不再承载任何用例；钉子的语义清单见上述两个 vitest 文件的头注释。
"""
