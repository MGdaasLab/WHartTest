"""项目配置（凭据配置 / 代码仓库 / 版本控制 / 项目概览）的服务层、存储层与出站执行器。

模块划分：

- ``service``：``CoreProjectConfigService`` 门面——装配、出站前复核、共享的内部方法与删除项目的清表 / 补偿。
- ``service_base`` / ``service_secrets`` / ``service_repos`` / ``service_versions`` / ``service_overview`` / ``service_hooks`` /
  ``service_changesets`` / ``service_change_docs``：校验辅助、入口装饰器、与项目删除的互斥；密钥 / 仓库 / 版本三个面的公开方法
  （mixin）、项目概览的汇总与布局、仓库 Webhook 的开关与触发、版本变更集（相对上一版，或相对显式的起始版本）的基线选取与取数、
  版本差异说明的生成与过期判定（纯函数在 ``change_doc_plan``：切主线步、按周归段、缓存键、提示词、指纹）。
- ``store``：对外门面——``ConfigStore`` 协议与 ``MemoryConfigStore`` / ``PgConfigStore`` 两个实现。
- ``store_base`` / ``store_secrets`` / ``store_repos`` / ``store_versions`` / ``store_layouts`` / ``store_hooks`` /
  ``store_changesets`` / ``store_changeset_pairs`` / ``store_change_docs``：行存储的公共底座与十张表各自的读写。
- ``secretbox``：令牌值的 AES-256-GCM 加解密与主密钥的惰性确定（进程内单例；未绑定来源的实例拒绝加解密）。
- ``remote``：出站解析的调用纪律——专用执行器、出站名额、熔断、批内分组与去重、出站前复核的调用点；取提交与
  文件变更（``fetch_changes``）另有自己的名额 / 执行器 / 熔断表。

全部直写表、不进 pickle 快照；密钥值只以密文落库。令牌只发往与密钥 origin 三元组相同的仓库地址。
"""

from .service import CoreProjectConfigService
from .store import ConfigStore, MemoryConfigStore, PgConfigStore

__all__ = ["ConfigStore", "CoreProjectConfigService", "MemoryConfigStore", "PgConfigStore"]
