"""Runtime bootstrap, lifecycle (start/stop/reload/persist), and local plugin disk verification/loading."""

from __future__ import annotations

import asyncio
import copy
import hashlib
import math
import os
import re
import secrets
import shutil
import tempfile
import threading
import time
from collections.abc import Callable
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from wharttest_ai import (
    DEFAULT_ONE_SHOT_OUTPUT_CHARS,
    DefaultAgentScopeRunner,
    agentscope_version,
    ensure_domain_plugin_tools_registered,
    ensure_node_discovery_tools_registered,
    ensure_project_context_tools_registered,
    ensure_project_setup_tools_registered,
    platform_tool_bus,
    register_active_plugin_ai_tools,
)
from wharttest_ai.tools import (
    bind_platform_tool_contributions,
    current_mcp_session_project_id,
    platform_tool_owner_scope,
    rebind_direct_tool_owner,
    reconcile_platform_tools,
    set_mcp_session_project_id,
    unregister_platform_tools_for_owner,
)
from wharttest_contracts import (
    JobStatusResponse,
    Patch,
    PatchRow,
    PluginManifest,
    Profile,
    ProjectCreateRequest,
    ServiceError,
)
from wharttest_kernel import (
    Host,
    MigrationRunner,
    OpenPlatformEntitlement,
    Plugin,
    PluginLoader,
    T1Supervisor,
    explain_composition,
    load_profile,
)
from wharttest_licensing import (
    LicClaims,
    LicenseContext,
    PluginSelfLicenseManager,
)
from wharttest_plugins import (
    MARKET_CATALOG_METADATA,
    build_official_plugins,
)
from wharttest_services import (
    CoreServicesContainer,
    DatabasePersistenceManager,
    ModelCatalogService,
    NodeGatewayService,
    PgPluginNavPlacementStore,
    PluginRuntimeEnvService,
    build_core_plugins,
    plugin_seal_key_provider,
)
from wharttest_services.chat.one_shot import ONE_SHOT_MODULE

from ..chat_scope import current_chat_turn_project_id
from ..plugin_ai_host_tools import invoke_host_plugin_action
from ..plugin_ai_service import enrich_plugin_ai_tool_host_scope, resolve_bridge_ai_limits
from ..plugin_notifications import PluginNotificationIngestor
from ..plugin_packages import (
    ACTIVE_VERSION_HMAC_FIELD,
    InstallFileLock,
    _precheck_raw_manifest,
    cleanup_orphan_rollback_dirs,
    compute_directory_tree_sha256,
    default_plugins_dir,
    derive_install_record_key,
    list_bundled_plugin_entries,
    list_local_package_metas,
    load_local_package_meta,
    load_trusted_plugin_pubkeys,
    plugin_version_dir,
    scan_directory_links,
    select_install_record,
    sync_bundled_entry,
    verify_active_version_anchor,
    verify_install_record,
    verify_plugin_package_signature,
)
from .common import (
    BUNDLED_PLUGINS_DIR_ENV,
    PACK_FILES,
    logger,
    resolve_default_bundled_plugins_dir,
)
from .dep_provisioner import PluginDependencyProvisioner

# 领域工具的「按单条提交取改动」分页口径（页面 utils/commitImpact.js 同款）：每页 80 个文件、
# 至多 500 页（4 万文件兜底），超大文件的 diff 按 patchOffset 字节游标续页、把片段拼回同一条记录。
_COMMIT_CHANGES_PAGE_SIZE = 80
_COMMIT_CHANGES_MAX_PAGES = 500

# 模型元数据目录源（models.dev 镜像）的运维开关：未设置 / 空串保持内置默认镜像；
# off / none / 0 / false / disabled 彻底关闭远端同步（离线 / 内网部署）；其余值视为源地址。
# 禁用标记与非法地址的解析语义都收敛在 ModelCatalogService._resolve_catalog_url，
# 这里只负责区分「未设置」（不传参、走内置默认）与「显式传入」。
MODEL_CATALOG_URL_ENV = "WHARTTEST_MODEL_CATALOG_URL"


def model_catalog_source_kwargs() -> dict[str, Any]:
    """Return ModelCatalogService kwargs for the WHARTTEST_MODEL_CATALOG_URL ops switch.

    未设置 / 空串返回 {}（服务端参数缺省值即内置镜像地址）；设置了值就原样透传 source_url，
    由服务端把禁用标记解析为「无远端」、把非法地址告警后禁用——绝不在这里静默吞配置。
    """
    raw = os.environ.get(MODEL_CATALOG_URL_ENV, "").strip()
    if not raw:
        return {}
    return {"source_url": raw}

# 快照落盘重试与告警（WHTEST-1158 / WHTEST-1167）。重试只为「pickle 采集期间 L1 容器被事件循环并发改动」
# 这一类竞态：CPython 遍历 dict / set / deque 时撞上改容器，抛的就是这几种 RuntimeError。其余
# RuntimeError 是程序错误，原样重试只会再失败；PG 写失败是 ServiceError，本就不在重试里。
_SNAPSHOT_RACE_MARKERS: tuple[str, ...] = (
    "changed size during iteration",
    "mutated during iteration",
)
# 每次重试前的短暂退避（秒）：让正在改容器的一侧先做完，重采才有意义。等待发生在落盘线程锁内，
# 总量必须很小。尝试次数 = 退避档数 + 1，两者不会漂移。
_SNAPSHOT_PERSIST_RETRY_BACKOFF_SECONDS: tuple[float, ...] = (0.02, 0.05)
_SNAPSHOT_PERSIST_MAX_ATTEMPTS = len(_SNAPSHOT_PERSIST_RETRY_BACKOFF_SECONDS) + 1
# 落盘失败的告警通道（WHTEST-1167）：各入口按「不伤主流程」降级为 warning（WHTEST-1002/1003），
# 但状态只留在内存、重启即丢，不能因此静默。稳定码供日志告警规则匹配；事件进 rt.events
# （/api/state 的 events 诊断流）。两者都只带异常类型与稳定码，不带异常原文。
_PERSIST_ALERT_CODE = "[persistence.state_unsaved]"
_PERSIST_RECOVERY_CODE = "[persistence.state_saved]"
_PERSIST_STATE_UNSAVED_EVENT = "persistence.state_unsaved"
_PERSIST_STATE_SAVED_EVENT = "persistence.state_saved"
# 全量快照（only=None）的登记名：只有同样是一次全量成功写入才能清账，单个命名空间成功不算。
_PERSIST_FULL_SCOPE = "all"


def _is_snapshot_iteration_race(exc: BaseException) -> bool:
    return isinstance(exc, RuntimeError) and any(m in str(exc) for m in _SNAPSHOT_RACE_MARKERS)


class RuntimeLifecycleLoaderMixin:
    """Control-plane runtime initialization, persistence, reload/stop lifecycle, and disk plugin loader."""

    INSTALL_RECORD_SECRET_ENV = "WHARTTEST_INSTALL_RECORD_SECRET"
    _OFFLINE_PACKAGE_SUFFIXES = (".whl", ".tar.gz", ".tgz", ".zip")
    _PLUGIN_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]*(\.[a-z0-9][a-z0-9-]*)+$")
    _VERSION_RE = re.compile(r"^\d+(\.\d+)*([-+][0-9A-Za-z.-]+)?$")

    if TYPE_CHECKING:
        def resolve_plugin_id(self, plugin_id: str) -> str: ...
        def effective_project_id(self) -> str: ...
        def project_scoped_plugin_ids(self, tenant_id: str | None = None) -> set[str]: ...

    def __init__(
        self,
        database_url: str | None = None,
        *,
        plugins_dir: Path | None = None,
        bundled_plugins_dir: Path | None = None,
    ) -> None:
        self.profile_name: str = "pack-default"
        self.deployment_fingerprint: str = (
            os.environ.get("WHARTTEST_DEPLOYMENT_FINGERPRINT") or "sha256:wharttest-local-instance"
        )
        self.core: CoreServicesContainer = CoreServicesContainer.create()
        self.persistence: DatabasePersistenceManager = DatabasePersistenceManager(
            database_url=database_url
        )
        # 操作日志直写 core_operation_logs 表：只要配置了 PG 就逐条落库（启动期不可达时
        # 缓冲并显式降级，恢复后补写）；显式内存模式保持有界缓冲。
        # 服务不进 SERVICE_NAMES，永不参与 pickle 快照。
        self.core.oplogs.bind_persistence(self.persistence)
        # 留存天数跟随「设置 → 存储」里的审计日志保留（运行时可改）；
        # 环境变量 WHARTTEST_OPLOG_RETENTION_DAYS 显式设置时以部署配置为准。
        self.core.oplogs.bind_retention_provider(self._configured_log_retention_days)
        # 大模型请求明细直写 core_llm_request_logs 表（同操作日志口径，不进 L1 pickle 快照）。
        self.core.llm_logs.bind_persistence(self.persistence)
        self.core.llm_logs.bind_retention_provider(self._configured_log_retention_days)
        self._bg_llm_log_tasks: set[asyncio.Task[Any]] = set()
        # 通知渠道 / 规则 / 投递记录直写 core_notification_* 表：与操作日志同一口径（只看是否配置了 PG，
        # 不看此刻是否连得上）。服务同样不进 SERVICE_NAMES，永不参与 pickle 快照。
        self.core.notifications.bind_persistence(self.persistence)
        # 项目配置（密钥）直写 core_project_* 表，口径同上：只看是否配置了 PG，不看此刻是否连得上。
        # 同步、不做 IO；主密钥来源在此刻登记，首次使用时才求值。
        self.core.project_config.bind_persistence(self.persistence)
        # 平台模型池（服务商 → 模型）直写 core_ai_providers / core_ai_models，不进 L1 pickle 快照：
        # 主密钥复用项目配置持有的那一个实例（部署级单例，不新造）。同步、不做 IO。
        self.core.ai_gateway.bind_model_pool_persistence(
            self.persistence, secret_box=self.core.project_config.secret_box
        )
        # 平台 MCP OAuth 2.1 授权服务直写 core_mcp_oauth_* 表（不进 L1 pickle 快照）。
        self.core.mcp_oauth.bind_persistence(self.persistence)
        # 外部 MCP 会话级工作区绑定直写 core_mcp_session_projects 表（与 Web UI 当前项目解耦）。
        self.core.mcp_workspaces.bind_persistence(self.persistence)
        # Agent 长期记忆直写 core_agent_memories / core_agent_memory_prefs 表（不进 L1 pickle 快照）。
        self.core.agent_memory.bind_persistence(self.persistence)
        self._bg_memory_tasks: set[asyncio.Task[Any]] = set()
        # Agent 主动唤醒直写 core_agent_wakeups / core_agent_wakeup_runs 表（不进 L1 pickle 快照）。
        self.core.agent_wakeups.bind_persistence(self.persistence)
        # 流程 SOP 定义直写 core_ai_sops 表（不进 L1 pickle 快照）。
        self.core.sops.bind_persistence(self.persistence)
        # 用户级 UI 偏好（侧栏菜单顺序等）直写 core_user_ui_prefs 表（不进 L1 pickle 快照）。
        self.core.user_ui_prefs.bind_persistence(self.persistence)
        # 基座统一文件管理：元数据直写 core_files、字节落数据目录 files/（不进 L1 pickle 快照）。
        self.core.files.bind_persistence(self.persistence)
        # 会话级 AgentScope 任务看板直写 core_chat_session_tasks 表（不进 L1 pickle 快照）。
        self.core.chat_session_tasks.bind_persistence(self.persistence)
        # 会话级子智能体运行记录与内部对话直写 core_chat_subagent_runs 表（不进 L1 pickle 快照）。
        self.core.chat_subagent_runs.bind_persistence(self.persistence)
        from ..proactive_runtime import ChatEventHub, ProactiveWakeupRunner

        self.chat_events: ChatEventHub = ChatEventHub()
        self.proactive_runner: ProactiveWakeupRunner = ProactiveWakeupRunner(
            self,  # type: ignore[arg-type]
            self.chat_events,
        )
        self.core.project_config.set_event_listener(self.proactive_runner.schedule_project_event)
        # 插件 KV 存储直写 plugin_kv_store 表（不进 pickle 快照，PG 不可用时 fail-closed）。
        self.core.data_store.bind_persistence(self.persistence)
        # API Key 直写 core_api_keys 表（只存 SHA-256 哈希，不进 pickle 快照）。
        self.core.identity.bind_api_key_persistence(self.persistence)

        self._temp_plugins_dir: Path | None = None
        if plugins_dir is not None:
            self.plugins_dir: Path | None = Path(plugins_dir).resolve()
        elif os.environ.get("WHARTTEST_STORAGE_DIR", "").strip():
            self.plugins_dir = (
                Path(os.environ["WHARTTEST_STORAGE_DIR"]).expanduser().resolve() / "plugins"
            )
        elif not self.persistence.memory_only:
            self.plugins_dir = default_plugins_dir()
        else:
            # Explicit memory-only mode without WHARTTEST_STORAGE_DIR stays isolated from host storage
            self.plugins_dir = None

        if bundled_plugins_dir is not None:
            self.bundled_plugins_dir: Path | None = Path(bundled_plugins_dir).resolve()
        elif BUNDLED_PLUGINS_DIR_ENV in os.environ:
            raw_bundled = os.environ[BUNDLED_PLUGINS_DIR_ENV].strip()
            if not raw_bundled or raw_bundled.lower() in ("none", "off", "disabled", "0"):
                self.bundled_plugins_dir = None
            else:
                self.bundled_plugins_dir = Path(raw_bundled).expanduser().resolve()
        elif not self.persistence.memory_only:
            self.bundled_plugins_dir = resolve_default_bundled_plugins_dir()
        else:
            # Explicit memory-only mode keeps unit tests isolated from host bundled-plugins/
            self.bundled_plugins_dir = None
        self.bundled_plugin_ids: set[str] = set()

        runtime_env_storage = self.plugins_dir.parent if self.plugins_dir is not None else None
        self.plugin_runtime_env: PluginRuntimeEnvService = PluginRuntimeEnvService(
            storage_root=runtime_env_storage
        )
        self.plugin_runtime_env.bind_persistence(self.persistence)
        # models.dev 开源模型元数据目录：仅提供配置自动填充推荐值，不进 L1 pickle 快照；
        # 显式内存模式（单测）默认关闭外网同步，避免测试依赖外网。
        # 非内存模式默认开启后台同步（查询只读本地缓存、绝不阻塞请求）；默认目录源是内置的
        # 国内可达 GitHub 镜像（见 model_catalog.DEFAULT_MODEL_CATALOG_URL），并保留运维开关：
        # WHARTTEST_MODEL_CATALOG_URL 可指向内网 / 自建镜像，off / none / 0 / false / disabled
        # 彻底关闭远端同步（离线 / 内网部署），未设置或空串保持内置默认（J1dwnddMKqVt5FGg）。
        catalog_cache_path = (
            runtime_env_storage / "cache" / "models-dev-catalog.json"
            if runtime_env_storage is not None
            else None
        )
        self.model_catalog: ModelCatalogService = ModelCatalogService(
            cache_path=catalog_cache_path,
            enable_remote=not self.persistence.memory_only,
            **model_catalog_source_kwargs(),
        )
        self.dep_provisioner: PluginDependencyProvisioner = PluginDependencyProvisioner()

        # 密封原语（WHTEST-827）：给每个 T1 worker 注入按插件派生的数据密钥，插件据此把
        # secret 值以 AES-256-GCM 加密落盘。主密钥不可得时解析器返回 None、不注入，
        # 插件按「密封不可用」失败关闭（见 bundled-plugins/README.md 的「密封原语」）。
        self.plugin_seal_key_resolver = plugin_seal_key_provider(self.core.project_config.secret_box)
        self.supervisor: T1Supervisor = T1Supervisor(
            data_store=self.core.data_store,
            python_resolver=self.plugin_runtime_env.python_executable,
            plugin_data_dir_resolver=self._resolve_plugin_data_dir,
            seal_key_resolver=self.plugin_seal_key_resolver,
            host_rpc_handler=self._handle_plugin_host_rpc,
        )
        # 插件事件接入（NOTIFICATIONS.md §11）：拉取 worker 攒下的事件并过闸后交给通知服务。
        self.plugin_notifications: PluginNotificationIngestor = PluginNotificationIngestor(self)
        self.migrations: MigrationRunner = MigrationRunner()
        self.loader: PluginLoader = PluginLoader()
        raw_asset_secret = os.environ.get("WHARTTEST_ASSET_TOKEN_SECRET", "").strip()
        self._asset_token_secret: bytes = (
            raw_asset_secret.encode("utf-8") if raw_asset_secret else secrets.token_bytes(32)
        )
        self._asset_secret_fp: str = hashlib.sha256(self._asset_token_secret).hexdigest()[:8]

        # A clean base ships zero bundled module/integration plugins: only the 3
        # L1 core services are registered here, everything else arrives through
        # the market install APIs. Official plugins are module-level singletons,
        # so deep-copy them to keep an upgrade/rollback in one runtime from
        # leaking into another runtime or the shared package definitions.
        self.registry: dict[str, Plugin] = {
            **build_core_plugins(self.core),
            **copy.deepcopy(build_official_plugins()),
        }
        # Plugin ids shipped with the platform. Their manifests are authoritative
        # and must never be replaced by an external install payload.
        self.builtin_plugin_ids: set[str] = set(self.registry)

        # Plugin self-check license managers & imported .lic store (2026-11-17 spec)
        self.default_lic_blob: bytes | None = None
        self.imported_licenses: dict[str, LicClaims] = {}
        self.imported_lic_blobs: list[bytes] = []
        # Commercial plugins bring their own self-check license manager when they
        # are installed; with no bundled plugins this map starts empty and gets
        # populated by `POST /api/v1/licenses/import` (one manager per .lic claim).
        self.plugin_license_managers: dict[str, PluginSelfLicenseManager] = {}

        self.tenant_patches: dict[str, Patch] = {}
        self.project_patches: dict[tuple[str, str], Patch] = {}
        self.runtime_overrides: dict[str, bool] = {}
        self.installed_packages: dict[str, dict[str, Any]] = {}
        self.jobs: dict[str, JobStatusResponse] = {}
        self.events: list[dict[str, Any]] = []
        self.ui_storage: dict[str, str] = {}
        self.host: Host | None = None
        self._has_reloaded_once: bool = False
        self._reload_generation: int = 0
        self._reloading: bool = False
        self._reload_incomplete: bool = False
        self.lock = asyncio.Lock()
        # 落盘临界区（WHTEST-995 / WHTEST-998）：采集 + 写库 + 提交必须整体互斥，且不得在事件循环
        # 线程上同步采集。锁序固定为 lock → _persist_thread_lock；线程锁只在工作线程 / 同步调用线程
        # 内持有，持锁期间绝不 await，任何路径不得反向获取。
        self._persist_thread_lock = threading.Lock()
        # 未落盘范围登记（WHTEST-1167）：scope（命名空间名，全量为 all）→ 连续失败次数。只在
        # _persist_thread_lock 内改动；不进快照——重启后本就没有「未落盘」这回事可继承。
        self._persist_unsaved: dict[str, int] = {}
        # 离线安装串行化：整个安装事务（读快照 → 解压/验签/落盘 → 内存状态 → reload）都在这把锁
        # 内执行，两个并发上传同一插件时不会交错 swap 版本目录或互相覆盖 meta.json。
        # 锁顺序固定为 _install_lock → lock；任何路径都不得反向获取（self.lock 内不再等这把锁）。
        self._install_lock = asyncio.Lock()
        # 按插件 ID 的安装锁（进程内）；跨进程用旁侧 .plugins-locks/<pid>.lock。
        self._install_locks: dict[str, asyncio.Lock] = {}
        # T1 `_host.aiLimits` 的短 TTL 缓存与同 key 在途去重（见 install_dispatch._resolve_t1_ai_limits）。
        self._t1_ai_limits_cache: dict[tuple[str, str], tuple[float, Any]] = {}
        self._t1_ai_limits_inflight: dict[tuple[str, str], asyncio.Task[Any]] = {}
        try:
            parsed_timeout = float(
                os.environ.get("WHARTTEST_INSTALL_LOCK_TIMEOUT", "10") or 10
            )
            self._install_lock_timeout = (
                parsed_timeout if math.isfinite(parsed_timeout) and parsed_timeout > 0 else 10.0
            )
        except ValueError:
            self._install_lock_timeout = 10.0

        # Market state tracking for the catalog records (AGENTS.md §7). With no
        # bundled plugins both maps start empty; installs fill them in.
        self.market_last_sync: str = ""
        self.market_snapshots: dict[str, list[str]] = {}
        self.market_state: dict[str, dict[str, Any]] = {}
        for meta in MARKET_CATALOG_METADATA:
            pid = meta["pluginId"]
            self.market_state[pid] = {
                "installed": bool(meta["defaultInstalled"]),
                "enabled": False,
                "pending": False,
                "unsigned": False,
                "version": meta["version"],
                "latest": meta["latest"],
            }
            self.market_snapshots[pid] = [meta["version"]]

        if self.persistence.enabled:
            restored = self.persistence.load_into_runtime(self)
            bundled_changed = self._sync_bundled_plugins_from_dir()
            self._load_local_plugins_from_disk()
            if not restored or bundled_changed:
                self.persistence.save_from_runtime(self)
        else:
            self._sync_bundled_plugins_from_dir()
            self._load_local_plugins_from_disk()

        # 旧快照的 _models 是模型池的一次性迁移源：恢复完成后立即迁进池（幂等、单事务，先备份后校验），
        # 运行态的 _models 从此只是池的投影。失败不阻断启动：_models 仍是旧快照那一份（落盘写回的
        # 也还是它，回退旧版本时模型池不会是空的），读按它运行、写返回 503，之后在后台按间隔重试。
        pool_boot = self.core.ai_gateway.bootstrap_model_pool()
        if pool_boot.get("migrated"):
            logger.info("模型池迁移结果：%s", pool_boot["migrated"])

        # Kept on PlatformRuntime (never on L1 CoreServices) so DatabasePersistenceManager
        # never tries to pickle AgentScope models, clients, WebSockets, or asyncio state.
        self.agentscope_version: str = agentscope_version()
        from wharttest_ai.plugin_builder_tools import build_plugin_builder_tools

        from ..plugin_studio import PluginStudioService

        self.plugin_studio: PluginStudioService = PluginStudioService(self)
        self.plugin_studio.bind_persistence(self.persistence)
        self.plugin_nav_store: PgPluginNavPlacementStore = PgPluginNavPlacementStore()
        self.plugin_nav_store.bind_persistence(self.persistence)
        self.node_gateway: NodeGatewayService = NodeGatewayService()
        self.node_gateway.bind_persistence(self.persistence)
        self.node_gateway.bind_rpc_auditor(self._audit_node_rpc)
        # 节点环境初始化包库（离线派发）：文件落 WHARTTEST_STORAGE_DIR/node-env-packages/，
        # 元数据走 PG；持有互斥连接与文件 IO，与 node_gateway 同样留在 PlatformRuntime 不进 L1 快照。
        from wharttest_services.node_env_packages import NodeEnvPackageService

        self.node_env_packages: NodeEnvPackageService = NodeEnvPackageService()
        self.node_env_packages.bind_persistence(self.persistence)
        self.agent_runner: DefaultAgentScopeRunner = DefaultAgentScopeRunner(
            tool_bus=platform_tool_bus(),
            approvals=self.core.approvals,
            ai_gateway=self.core.ai_gateway,
            current_user_resolver=lambda: self.core.identity.current_user_id,
            # 与 skills_routes._can_manage_skills 同一口径：公共技能的安装 / 卸载需技能管理权限。
            can_manage_skills_resolver=lambda: bool(
                self.core.identity.allowed("ai.skill.manage")
                or self.core.identity.allowed("plugin.manage")
            ),
            node_gateway=self.node_gateway,
            plugin_builder_tools_provider=lambda tenant_id, user_id, session_id: build_plugin_builder_tools(
                studio=self.plugin_studio,
                runtime=self,
                tenant_id=tenant_id,
                user_id=user_id,
                session_id=session_id,
            ),
            project_scoped_plugins_resolver=self.project_scoped_plugin_ids,
            on_model_call=self._record_llm_call,
            agent_memory=self.core.agent_memory,
            agent_wakeups=self.core.agent_wakeups,
            chat_session_tasks=self.core.chat_session_tasks,
            chat_subagent_runs=self.core.chat_subagent_runs,
            wakeup_project_checker=self._check_wakeup_target_project,
            # 项目环境只读工具（wharttest__project_environments）：数据走服务层脱敏摘要，
            # 权限走当前用户 RBAC（manage 蕴含 view；API Key 范围收窄后仍可显式持 manage）。
            environments_provider=self._describe_project_environments_for_ai,
            environment_view_resolver=lambda: bool(
                self.core.identity.allowed("project.environment.view")
                or self.core.identity.allowed("project.environment.manage")
            ),
        )
        # 领域插件内置工具（UI 自动化 / 需求管理 / 测试用例）：一次性注册进平台 MCP 工具注册表，
        # 主会话 / 快捷对话经工具总线装配，平台 MCP 与审批清单读同一注册表；
        # 依赖（插件派发 / 一次性模型出口 / 项目上下文 / aiJobs 任务钩子）全部在调用时按当前
        # 请求身份解析。
        ensure_domain_plugin_tools_registered(
            invoke_plugin_action=self._invoke_domain_plugin_action,
            one_shot_factory=self._domain_one_shot_factory,
            resolve_output_char_budget=self._domain_one_shot_output_char_budget,
            resolve_project_context=self._resolve_domain_project_context,
            default_project_version=self._domain_default_project_version,
            notify_plugin_action=self._notify_plugin_ai_action,
            current_user_id=lambda: self.core.identity.current_user_id,
            fetch_project_changeset=self._domain_fetch_project_changeset,
            fetch_project_change_doc=self._domain_fetch_project_change_doc,
            generate_project_change_doc=self._domain_generate_project_change_doc,
            fetch_commit_changes=self._domain_fetch_commit_changes,
            list_project_versions=self._domain_list_project_versions,
            node_gateway=self.node_gateway,
            resolve_execution_node=self._domain_resolve_execution_node,
            resolve_project_environment=self._domain_resolve_project_environment,
            list_project_files=self._domain_list_project_files,
            read_project_file=self._domain_read_project_file,
        )
        # 项目上下文导航工具（wharttest__projects_list / switch，平台 MCP 通道专供，WHTEST-2425）：
        # 外部客户端此前看不到可访问项目、也无法切换工作区。依赖全部在调用时按当前请求身份解析：
        # 在 /mcp 会话工作区上下文内，读写只作用于独立的 MCP 会话绑定（core_mcp_session_projects），
        # 与 Web UI 的 identity.current_project_id 彻底解耦；不可见 404 不泄露存在性、已归档 400。
        ensure_project_context_tools_registered(
            list_projects=self._list_projects_for_context_tools,
            effective_project_id=self._effective_project_id_for_context_tools,
            switch_project=self._switch_project_for_context_tools,
        )
        # 项目版本与环境内置工具（wharttest__project_versions_list / version_create / environment_save）：
        # 同时服务对话与平台 MCP；每次调用按当前请求身份强校验 RBAC（project.view / project.version.manage /
        # project.environment.manage）、项目可见性与未归档状态，环境返回只给脱敏 AI 视图与出网预检告警。
        ensure_project_setup_tools_registered(
            create_project=self._create_project_for_setup_tools,
            list_versions=self._list_project_versions_for_setup_tools,
            create_version=self._create_project_version_for_setup_tools,
            save_environment=self._save_project_environment_for_setup_tools,
            delete_environment=self._delete_project_environment_for_setup_tools,
            add_outbound_targets=self._add_project_outbound_targets_for_setup_tools,
            list_repos=self._list_project_repos_for_setup_tools,
            repo_tree=self._get_project_repo_tree_for_setup_tools,
            repo_read_file=self._read_project_repo_file_for_setup_tools,
            fetch_version_changeset=self._fetch_version_changeset_for_setup_tools,
            fetch_commit_changes=self._fetch_commit_changes_for_setup_tools,
        )
        # 执行节点只读发现工具（wharttest__nodes_list，同时服务对话与外部平台 MCP）：
        # 权限与 GET /api/v1/nodes 对齐（NODE_LIST_READ），可见性走 filter_visible_items（公共 ∪ 本人私有）。
        ensure_node_discovery_tools_registered(
            list_nodes=self._list_nodes_for_discovery_tool,
        )
        self._title_summary_tasks: dict[str, asyncio.Task[dict[str, Any]]] = {}

    def _check_wakeup_target_project(self, project_id: str) -> None:
        proj = self.core.identity.get_project(project_id)
        if getattr(proj, "status", "active") == "archived":
            raise ServiceError("project_archived", "目标项目已归档，无法绑定主动唤醒", http_status=400)

    def _notify_plugin_ai_action(
        self,
        plugin_id: str,
        action: str,
        payload: dict[str, Any],
        result: Any,
        *,
        tenant_id: str,
        user_id: str,
        project_id: str,
    ) -> None:
        """领域工具走 aiJobs 的钩子：与 /api/v1/plugins 路由同一 on_plugin_action 契约。

        钩子内部吞掉自身异常——插件动作本身已成功，认领失败只意味着任务留待下一次
        轮询或 runner 启动恢复接手。
        """
        from ..plugin_ai_jobs import on_plugin_action

        on_plugin_action(
            self,
            plugin_id=plugin_id,
            action=action,
            payload=payload,
            result=result,
            tenant_id=tenant_id,
            user_id=user_id,
            project_id=project_id,
        )

    def _invoke_domain_plugin_action(
        self,
        plugin_id: str,
        action: str,
        payload: dict[str, Any],
        *,
        project_id: str,
        method: str = "POST",
    ) -> Any:
        """领域工具的插件动作派发：内部直调 T1 RPC worker（不走 HTTP 自调用）。

        dispatch_plugin_http 内部完成插件启用校验、项目插件策略
        （check_project_plugin_access_async）与动作权限点（project.view / project.write）校验，
        并注入服务端已鉴权的 _host 上下文；project_id 恒传当前会话所属项目。
        """
        return self.dispatch_plugin_http(
            plugin_id,
            method,
            action,
            query={},
            body=payload if isinstance(payload, dict) else {},
            headers={},
            project_id=project_id,
        )

    async def _domain_one_shot_factory(self, tenant_id: str, project_id: str) -> Any:
        """领域工具的一次性模型出口（CONTRACTS-v1 C9）：绑定此刻运行时 / 网关 / 项目策略。

        只返回 OneShotGenerator 协议对象（一次性会话、禁用工具、不落对话记录）；
        项目级模型覆盖读不到时按全局模型池口径解析（list 失败不阻断）。
        """
        project_models = None
        project_config = getattr(self.core, "project_config", None)
        if project_config is not None and hasattr(project_config, "list_project_models_runtime"):
            try:
                project_models = await project_config.list_project_models_runtime(tenant_id, project_id)
            except ServiceError:
                project_models = None
        return self.core.chat.one_shot_generator(
            runner=self.agent_runner,
            ai_gateway=self.core.ai_gateway,
            project_policy=self.core.identity.get_project_policy(project_id),
            tenant_id=tenant_id,
            project_id=project_id,
            project_models=project_models,
        )

    async def _domain_one_shot_output_char_budget(self, tenant_id: str, project_id: str) -> int:
        """领域工具一次性模型输出的字符预算：按与 _domain_one_shot_factory 同源的模型配置派生。

        项目级模型覆盖 → 全局模型池（resolve_module_model("llm_chat")，与一次性出口同一条解析
        路径），再取 resolve_bridge_ai_limits(cfg).max_output_chars（maxOutput 的保守字符换算）。
        读不到模型配置或任何一步异常按 DEFAULT_ONE_SHOT_OUTPUT_CHARS（200_000）防御兜底，
        绝不阻断一次性出口。
        """
        try:
            project_models = None
            project_config = getattr(self.core, "project_config", None)
            if project_config is not None and hasattr(project_config, "list_project_models_runtime"):
                try:
                    project_models = await project_config.list_project_models_runtime(tenant_id, project_id)
                except ServiceError:
                    project_models = None
            model_cfg = None
            gateway = self.core.ai_gateway
            if hasattr(gateway, "resolve_module_model"):
                model_cfg = gateway.resolve_module_model(
                    ONE_SHOT_MODULE,
                    project_policy=self.core.identity.get_project_policy(project_id),
                    project_models=project_models,
                )
            elif hasattr(gateway, "resolve_chat_model"):
                model_cfg = gateway.resolve_chat_model(
                    None,
                    project_policy=self.core.identity.get_project_policy(project_id),
                    project_models=project_models,
                )
            if isinstance(model_cfg, dict) and model_cfg:
                return resolve_bridge_ai_limits(model_cfg).max_output_chars
        except Exception as exc:  # noqa: BLE001 - 预算是防御性信息：任何失败都按兜底值放行
            logger.warning("解析一次性输出字符预算失败，按兜底值处理：%s", type(exc).__name__)
        return DEFAULT_ONE_SHOT_OUTPUT_CHARS

    def _resolve_domain_project_context(
        self, requested_project_id: str | None = None
    ) -> tuple[str, str, str]:
        """领域工具的项目上下文：(tenant_id, project_id, project_name)。

        显式 projectId 必须对当前用户可见（404 语义不泄露存在性）；缺省用当前会话所属项目
        ——本轮对话钉住的绑定项目优先（会话钉住创建时项目，切换当前项目不带动进行中会话，
        t-1011），无钉住值（存量无绑定会话 / 平台 MCP 直调）回落服务端当前有效项目的动态
        解析；平台层会话无项目时报 project_required 的可读错误，不猜第一个可见项目当写目标。
        """
        # 项目解析优先级：显式 projectId（对当前用户可见，模型传了就按它）>
        # 本轮对话钉住的会话绑定项目（t-1011：会话钉住创建时项目，切换当前项目不带动进行中会话）>
        # 外部 MCP 会话绑定的工作区项目（与 Web UI 当前项目彻底解耦；若已被删/撤权则 fail-closed 404，不静默漂移）>
        # 服务端当前有效项目（存量无绑定会话 / 尚未在 MCP 会话内 switch 过的兼容回落）。
        pid = str(requested_project_id or "").strip()
        if not pid:
            pid = current_chat_turn_project_id()
        if not pid:
            pid = current_mcp_session_project_id()
        if not pid:
            pid = self.effective_project_id()
        if not pid:
            raise ServiceError(
                "project_required",
                "当前会话没有所属项目：请先进入项目，或在调用参数里显式提供 projectId。",
                http_status=400,
            )
        try:
            project = self.core.identity.get_project(pid)
        except ServiceError as exc:
            if exc.code == "project_not_found":
                raise ServiceError(
                    "project_not_found",
                    "项目不存在或当前账号无权访问，已拒绝执行。",
                    http_status=404,
                ) from None
            raise
        tenant_id = self.core.identity.current_tenant_id or "t-1"
        return tenant_id, project.id, str(project.name or "")

    def _require_project_view_for_context_tools(self) -> None:
        # 与 POST /projects/{id}/select、GET /projects 列表路由同口径：切换 / 列出项目先过
        # project.view（不持有即 403，消息与身份服务 _require_service_permission 同款）。
        if not self.core.identity.allowed("project.view"):
            raise ServiceError(
                "permission_denied",
                "permission denied: project.view",
                http_status=403,
            )

    def _list_projects_for_context_tools(self) -> list[Any]:
        """wharttest__projects_list 的取数：可见项目（含归档）按当前请求身份过滤。"""
        self._require_project_view_for_context_tools()
        return list(self.core.identity.list_projects())

    def _effective_project_id_for_context_tools(self) -> str:
        """wharttest__projects_list 的当前工作区：MCP 会话已有绑定时优先使用绑定（不随 Web UI 漂移）。"""
        bound_pid = current_mcp_session_project_id()
        if bound_pid:
            try:
                self.core.identity.get_project(bound_pid)
            except ServiceError:
                return ""
            return bound_pid
        return self.effective_project_id()

    def _switch_project_for_context_tools(self, project_id: str) -> Any:
        """wharttest__projects_switch 的落点：MCP 会话内只写独立工作区绑定，绝不改动 Web UI 当前项目。"""
        self._require_project_view_for_context_tools()
        proj = self.core.identity.get_project(project_id)
        if proj.status == "archived":
            raise ServiceError(
                "project_archived", "已归档项目不可直接设为当前工作区，请先恢复项目", http_status=400
            )
        if set_mcp_session_project_id(proj.id):
            return proj
        return self.core.identity.select_project(proj.id)

    async def _list_nodes_for_discovery_tool(self) -> list[dict[str, Any]]:
        """wharttest__nodes_list 的取数：按 NODE_LIST_READ RBAC 与公共/私有可见性过滤。"""
        from wharttest_services.item_scope import filter_visible_items

        from .plugin_host_nodes import NODE_LIST_READ

        if not any(self.allowed(point) for point in NODE_LIST_READ):
            raise ServiceError(
                "permission_denied",
                f"缺少查看执行节点的权限（需任一：{', '.join(NODE_LIST_READ)}）。",
                http_status=403,
            )
        tenant_id = self.core.identity.current_tenant_id
        user_id = self.core.identity.current_user_id
        items = await self.node_gateway.list_nodes_async(tenant_id=tenant_id)
        return list(filter_visible_items(items, user_id=user_id))

    async def _domain_default_project_version(self, tenant_id: str, project_id: str) -> str:
        """当前项目的默认版本 id：与版本切换器同口径——创建时间最新的未归档版本；无版本返回空串。"""
        project_config = getattr(self.core, "project_config", None)
        if project_config is None or not hasattr(project_config, "list_versions"):
            return ""
        try:
            versions = await project_config.list_versions(tenant_id, project_id)
        except ServiceError:
            return ""
        for item in versions if isinstance(versions, list) else []:
            if not isinstance(item, dict) or item.get("archivedAt"):
                continue
            version_id = str(item.get("id") or "").strip()
            if version_id:
                return version_id
        return ""

    async def _domain_fetch_project_changeset(
        self,
        tenant_id: str,
        project_id: str,
        version_id: str,
        base_version_id: str | None = None,
    ) -> dict[str, Any]:
        """领域工具的版本变更集取数：与 GET /versions/{id}/changeset 同一条服务层方法
        （CoreProjectConfigService.version_changeset，Outbound 专用取数车道），不经 HTTP 自调用。
        ``base_version_id`` 是对比详情的显式起始版本（工具侧恒传显式基线）；只读，失败由工具层
        转成可读错误。
        """
        service = getattr(self.core, "project_config", None)
        if service is None or not hasattr(service, "version_changeset"):
            raise ServiceError("changeset_unavailable", "版本变更集取数能力当前不可用。", http_status=503)
        return await service.version_changeset(tenant_id, project_id, version_id, base=base_version_id or None)

    async def _domain_fetch_project_change_doc(
        self,
        tenant_id: str,
        project_id: str,
        version_id: str,
        base_version_id: str | None,
        lang: str = "zh",
    ) -> dict[str, Any]:
        """领域工具的版本差异说明只读（GET 侧同一条服务层方法，``generate=None``）：不调模型、
        不落盘——工具层把它当增强输入，取不到就空串继续。"""
        service = getattr(self.core, "project_config", None)
        if service is None or not hasattr(service, "change_doc"):
            raise ServiceError("change_doc_unavailable", "版本差异说明读取能力当前不可用。", http_status=503)
        return await service.change_doc(
            tenant_id, project_id, version_id, base=base_version_id or None, lang=lang
        )

    async def _domain_generate_project_change_doc(
        self,
        tenant_id: str,
        project_id: str,
        version_id: str,
        base_version_id: str | None,
        lang: str = "zh",
        regenerate: bool = False,
    ) -> dict[str, Any]:
        """领域工具的版本差异说明生成（POST 侧同一条服务层方法）：权限与页面同口径（project.view，
        与差异说明路由同一 RBAC 判定），一次性模型出口与路由同一装配（项目策略 + 项目级模型覆盖）。
        服务层自带按周段缓存与在途生成去重：regenerate=False 时已有未过期文档直接返回（工具侧
        缓存命中路径根本不会走到这里）。失败按服务层统一错误码上抛（change_doc_empty /
        change_doc_model_unavailable / …），工具层原样透传不吞码。"""
        if not self.allowed("project.view"):
            raise ServiceError("permission_denied", "permission denied: project.view", http_status=403)
        service = getattr(self.core, "project_config", None)
        if service is None or not hasattr(service, "change_doc"):
            raise ServiceError("change_doc_unavailable", "版本差异说明生成能力当前不可用。", http_status=503)
        project_models = None
        if hasattr(service, "list_project_models_runtime"):
            try:
                project_models = await service.list_project_models_runtime(tenant_id, project_id)
            except ServiceError:
                project_models = None
        identity = self.core.identity
        return await service.change_doc(
            tenant_id,
            project_id,
            version_id,
            base=base_version_id or None,
            lang=lang,
            regenerate=regenerate,
            generate=self.core.chat.one_shot_generator(
                runner=self.agent_runner,
                ai_gateway=self.core.ai_gateway,
                project_policy=identity.get_project_policy(project_id),
                tenant_id=tenant_id,
                project_id=project_id,
                project_models=project_models,
            ),
            actor=(identity.current_user_id, identity.current_display_name),
        )

    async def _domain_fetch_commit_changes(
        self,
        tenant_id: str,
        project_id: str,
        repo_id: str,
        sha: str,
    ) -> dict[str, Any]:
        """领域工具的「按单条提交取改动」：与 GET /repos/{id}/commits/{sha}/changes 同一条服务层
        方法（CoreProjectConfigService.repo_commit_changes，Outbound 专用取数车道）。这里按游标
        取全再交工具层：文件分页（offset / limit）+ 单文件超大 diff 的 patchOffset 续页把片段拼回
        同一条记录——与页面 fetchCommitChanges 同口径，任何文件都不丢。diff 正文只进工具返回，
        不进日志（2026-12-10 用户裁决：提交影响分析的代码改动原样发给模型）。
        """
        service = getattr(self.core, "project_config", None)
        if service is None or not hasattr(service, "repo_commit_changes"):
            raise ServiceError("commit_changes_unavailable", "单提交改动取数能力当前不可用。", http_status=503)
        files: list[dict[str, Any]] = []
        truncated = False
        truncation_reason = ""
        files_total: int | None = None
        offset = 0
        patch_offset = 0
        last: dict[str, Any] | None = None
        exhausted = True
        for _page in range(_COMMIT_CHANGES_MAX_PAGES):
            res = await service.repo_commit_changes(
                tenant_id, project_id, repo_id, sha, offset=offset, limit=_COMMIT_CHANGES_PAGE_SIZE
            )
            if not isinstance(res, dict) or not isinstance(res.get("files"), list):
                raise ServiceError("commit_changes_invalid", "单提交改动响应格式不正确。", http_status=502)
            if files_total is None:
                totals = res.get("totals")
                raw_total = totals.get("files") if isinstance(totals, dict) else None
                if isinstance(raw_total, int) and not isinstance(raw_total, bool):
                    files_total = raw_total
            reason = res.get("truncationReason")
            if reason:
                # 单页因传输预算提前切断：其余文件在 nextOffset 起，整份取完前按截断口径标注。
                truncated = True
                truncation_reason = str(reason)[:200]
            for item in res["files"]:
                if not isinstance(item, dict):
                    continue
                if patch_offset > 0 and last is not None and item.get("path") == last.get("path"):
                    # 同一文件的 patch 续页：片段按到达顺序拼回这一条记录，元数据以首页为准
                    last["patch"] = str(last.get("patch") or "") + str(item.get("patch") or "")
                    if item.get("patchTruncated") is True:
                        last["patchTruncated"] = True
                    continue
                files.append(dict(item))
                last = files[-1]
            next_patch = res.get("nextPatchOffset")
            if isinstance(next_patch, int) and not isinstance(next_patch, bool) and next_patch > 0:
                # 还没取完当前文件的 diff：offset 停在同一文件，只推进 patchOffset
                patch_offset = next_patch
                continue
            patch_offset = 0
            next_offset = res.get("nextOffset")
            if next_offset is None:
                exhausted = False
                break
            if not isinstance(next_offset, int) or next_offset <= offset:
                raise ServiceError(
                    "commit_changes_cursor", "单提交改动的分页游标没有前进，未能取全。", http_status=502
                )
            offset = next_offset
        if exhausted:
            # 页数兜底（正常提交远用不到）：不静默丢尾部文件，按截断口径如实标注。
            truncated = True
            truncation_reason = truncation_reason or "page_limit"
        result: dict[str, Any] = {
            "ok": True,
            "files": files,
            "truncated": truncated,
            "filesTotal": files_total,
        }
        if truncation_reason:
            result["truncationReason"] = truncation_reason
        return result

    async def _domain_list_project_versions(self, tenant_id: str, project_id: str) -> list[dict[str, Any]]:
        """领域工具的项目版本清单：与 GET /versions 同一条服务层方法（含归档、最新在前）。"""
        service = getattr(self.core, "project_config", None)
        if service is None or not hasattr(service, "list_versions"):
            raise ServiceError("versions_unavailable", "项目版本清单当前不可用。", http_status=503)
        return await service.list_versions(tenant_id, project_id)

    def _project_setup_write_recheck(self, project_id: str, fallback_tenant_id: str) -> Callable[[], str]:
        """写版本/环境前的可见性与归档复查（与 project_config_routes._config_recheck 同口径）。"""

        def _recheck() -> str:
            try:
                project = self.core.identity.get_project(project_id)
            except ServiceError as exc:
                if exc.code == "project_not_found":
                    raise ServiceError(
                        "project_not_found",
                        "项目不存在或当前账号无权访问，已拒绝执行。",
                        http_status=404,
                    ) from None
                raise
            if getattr(project, "status", "active") == "archived":
                raise ServiceError("project_archived", "项目已归档，恢复后才能修改", http_status=400)
            return self.core.identity.current_tenant_id or fallback_tenant_id

        return _recheck

    async def _list_project_versions_for_setup_tools(
        self, requested_project_id: str | None = None
    ) -> dict[str, Any]:
        """wharttest__project_versions_list：校验 project.view + 项目可见性后读版本清单。"""
        if not self.core.identity.allowed("project.view"):
            raise ServiceError(
                "permission_denied",
                "当前账号缺少查看项目的权限（project.view），已拒绝查询项目版本。",
                http_status=403,
            )
        tenant_id, project_id, project_name = self._resolve_domain_project_context(requested_project_id)
        versions = await self._domain_list_project_versions(tenant_id, project_id)
        return {
            "projectId": project_id,
            "projectName": project_name,
            "versions": versions,
        }

    async def _create_project_version_for_setup_tools(
        self, requested_project_id: str | None, body: dict[str, Any]
    ) -> dict[str, Any]:
        """wharttest__project_version_create：校验 project.version.manage + 可见/未归档后直调服务层建版。"""
        if not self.core.identity.allowed("project.version.manage"):
            raise ServiceError(
                "permission_denied",
                "当前账号缺少管理项目版本的权限（project.version.manage），已拒绝创建版本。",
                http_status=403,
            )
        tenant_id, project_id, project_name = self._resolve_domain_project_context(requested_project_id)
        recheck = self._project_setup_write_recheck(project_id, tenant_id)
        recheck()
        service = getattr(self.core, "project_config", None)
        if service is None or not hasattr(service, "create_version"):
            raise ServiceError("versions_unavailable", "项目版本服务当前不可用。", http_status=503)
        actor = (self.core.identity.current_user_id, self.core.identity.current_display_name)
        created = await service.create_version(tenant_id, project_id, actor, body, recheck=recheck)
        return {
            "projectId": project_id,
            "projectName": project_name,
            "version": created,
        }

    async def _create_project_for_setup_tools(self, body: dict[str, Any]) -> dict[str, Any]:
        """wharttest__project_create：校验 project.create 后直调身份域服务建项目。"""
        if not self.core.identity.allowed("project.create"):
            raise ServiceError(
                "permission_denied",
                "当前账号缺少创建项目的权限（project.create），已拒绝创建项目。",
                http_status=403,
            )
        try:
            req = ProjectCreateRequest(**body)
        except Exception as exc:  # noqa: BLE001 - 入参形状错误收敛成可读业务错误
            raise ServiceError("invalid_project_input", "创建项目入参无效，请检查名称 / 标识 / 描述。", http_status=400) from exc
        project = self.core.identity.create_project(req)
        return {"project": project.model_dump(by_alias=True)}

    async def _save_project_environment_for_setup_tools(
        self,
        requested_project_id: str | None,
        environment_id: str | None,
        body: dict[str, Any],
        set_default: bool | None,
    ) -> dict[str, Any]:
        """wharttest__project_environment_save：校验 project.environment.manage 后保存并返回脱敏 AI 视图。"""
        from wharttest_plugin_sdk.outbound import preflight_url

        if not self.core.identity.allowed("project.environment.manage"):
            raise ServiceError(
                "permission_denied",
                "当前账号缺少管理项目环境的权限（project.environment.manage），已拒绝保存环境。",
                http_status=403,
            )
        tenant_id, project_id, project_name = self._resolve_domain_project_context(requested_project_id)
        recheck = self._project_setup_write_recheck(project_id, tenant_id)
        recheck()
        service = getattr(self.core, "project_config", None)
        if service is None or not hasattr(service, "create_environment"):
            raise ServiceError("environments_unavailable", "项目环境服务当前不可用。", http_status=503)
        actor = (self.core.identity.current_user_id, self.core.identity.current_display_name)
        write_body = dict(body)
        merge_vars = bool(write_body.pop("_mergeVariables", False))
        if environment_id:
            if merge_vars and isinstance(write_body.get("variables"), list):
                existing_list = await service.list_environments(tenant_id, project_id)
                existing_env = next(
                    (
                        item
                        for item in (existing_list.get("items") or [])
                        if isinstance(item, dict) and str(item.get("id") or "") == environment_id
                    ),
                    None,
                )
                if existing_env is not None:
                    merged_vars: dict[str, dict[str, str]] = {}
                    for entry in existing_env.get("variables") or []:
                        if isinstance(entry, dict) and str(entry.get("key") or "").strip():
                            k = str(entry["key"]).strip()
                            merged_vars[k] = {"key": k, "value": str(entry.get("value") or "")}
                    for entry in write_body["variables"]:
                        if isinstance(entry, dict) and str(entry.get("key") or "").strip():
                            k = str(entry["key"]).strip()
                            merged_vars[k] = {"key": k, "value": str(entry.get("value") or "")}
                    write_body["variables"] = list(merged_vars.values())
            saved = await service.update_environment(
                tenant_id, project_id, actor, environment_id, write_body, recheck=recheck
            )
            if set_default is True and not saved.get("isDefault"):
                saved = await service.set_default_environment(
                    tenant_id, project_id, environment_id, recheck=recheck
                )
        else:
            saved = await service.create_environment(
                tenant_id, project_id, actor, write_body, recheck=recheck
            )

        # AI 视图严格脱敏：剥离请求头值、函数脚本源码与数据库主机/端口，绝不把敏感原文带回模型上下文。
        raw_headers = saved.get("headers") if isinstance(saved.get("headers"), list) else []
        raw_functions = saved.get("functions") if isinstance(saved.get("functions"), list) else []
        raw_db = saved.get("database") if isinstance(saved.get("database"), dict) else None
        safe_db: dict[str, Any] | None = None
        if raw_db:
            safe_db = {
                "secretId": str(raw_db.get("secretId") or ""),
                "secretName": str(raw_db.get("secretName") or ""),
                "hasSecret": bool(raw_db.get("hasSecret")),
            }
            if "usernameKey" in raw_db:
                safe_db["usernameKey"] = str(raw_db.get("usernameKey") or "")
            if "passwordKey" in raw_db:
                safe_db["passwordKey"] = str(raw_db.get("passwordKey") or "")
        safe_env: dict[str, Any] = {
            "id": str(saved.get("id") or ""),
            "name": str(saved.get("name") or ""),
            "baseUrl": str(saved.get("baseUrl") or ""),
            "isDefault": bool(saved.get("isDefault")),
            "insecureSkipVerify": bool(saved.get("insecureSkipVerify")),
            "variables": saved.get("variables") if isinstance(saved.get("variables"), list) else [],
            "headerNames": [
                str(item.get("key") or "").strip()
                for item in raw_headers
                if isinstance(item, dict) and str(item.get("key") or "").strip()
            ],
            "functionNames": [
                str(item.get("name") or "").strip()
                for item in raw_functions
                if isinstance(item, dict) and str(item.get("name") or "").strip()
            ],
            "database": safe_db,
            "testAccounts": saved.get("testAccounts") if isinstance(saved.get("testAccounts"), list) else [],
        }
        outbound_warnings: list[dict[str, Any]] = []
        base_url = safe_env["baseUrl"].strip()
        if base_url:
            try:
                targets = self.core.identity.get_project_policy(project_id).outbound.allowed_targets
                verdict = preflight_url(base_url, allowed=targets)
                if verdict is not None:
                    outbound_warnings.append(verdict)
                elif (
                    base_url.lower().startswith("https://")
                    and not safe_env["insecureSkipVerify"]
                ):
                    tls_warning = await asyncio.to_thread(
                        self._probe_environment_tls_warning,
                        base_url,
                        allowed_targets=targets,
                    )
                    if tls_warning is not None:
                        outbound_warnings.append(tls_warning)
            except Exception as exc:  # noqa: BLE001 - 预检告警失败不影响已落库的环境结果
                logger.warning(
                    "项目环境保存后出网/TLS 预检失败（已忽略，不影响保存结果）：%s: %s",
                    type(exc).__name__,
                    exc,
                )
        return {
            "projectId": project_id,
            "projectName": project_name,
            "environment": safe_env,
            "outboundWarnings": outbound_warnings,
        }

    async def _delete_project_environment_for_setup_tools(
        self,
        requested_project_id: str | None,
        environment_id: str,
    ) -> dict[str, Any]:
        """wharttest__project_environment_delete：校验 project.environment.manage 后删除项目环境。"""
        if not self.core.identity.allowed("project.environment.manage"):
            raise ServiceError(
                "permission_denied",
                "当前账号缺少管理项目环境的权限（project.environment.manage），已拒绝删除环境。",
                http_status=403,
            )
        tenant_id, project_id, project_name = self._resolve_domain_project_context(requested_project_id)
        recheck = self._project_setup_write_recheck(project_id, tenant_id)
        recheck()
        service = getattr(self.core, "project_config", None)
        if service is None or not hasattr(service, "delete_environment"):
            raise ServiceError("environments_unavailable", "项目环境服务当前不可用。", http_status=503)
        deleted = await service.delete_environment(tenant_id, project_id, environment_id, recheck=recheck)
        return {
            "projectId": project_id,
            "projectName": project_name,
            "deleted": deleted.get("deleted") or environment_id,
            "name": deleted.get("name") or "",
            "remainingTotal": int(deleted.get("remainingTotal") or 0),
        }

    @staticmethod
    def _probe_environment_tls_warning(
        base_url: str,
        *,
        allowed_targets: Any,
        timeout_seconds: float = 2.5,
    ) -> dict[str, str] | None:
        """Short-timeout TLS handshake check for allowlisted HTTPS environments (non-blocking warning only)."""
        import socket
        import ssl
        from urllib.parse import urlsplit

        from wharttest_plugin_sdk.outbound import OutboundError, resolve_target

        try:
            target = resolve_target(base_url, allowed=allowed_targets)
        except OutboundError as exc:
            return {"code": str(exc.code or "target_not_allowed"), "message": str(exc.message or ""), "host": ""}
        if target.scheme != "https" or not target.addresses:
            return None
        host = target.hostname
        port = target.port or urlsplit(base_url).port or 443
        addr = str(target.addresses[0])
        ctx = ssl.create_default_context()
        try:
            with socket.create_connection((addr, port), timeout=timeout_seconds) as raw_sock:
                with ctx.wrap_socket(raw_sock, server_hostname=host):
                    return None
        except ssl.SSLCertVerificationError as exc:
            reason = str(getattr(exc, "verify_message", "") or exc).strip()
            low = reason.lower()
            if "expired" in low:
                return {
                    "code": "tls_cert_expired",
                    "host": host,
                    "message": f"目标站点 {host} 的 TLS 证书已过期（{reason[:120]}）：请续期证书或在环境配置中开启 insecureSkipVerify。",
                }
            return {
                "code": "tls_cert_untrusted",
                "host": host,
                "message": f"目标站点 {host} 的 TLS 证书校验未通过（{reason[:120]}）：若为内网自签证书，可在环境配置中开启 insecureSkipVerify。",
            }
        except (OSError, ssl.SSLError) as exc:
            return {
                "code": "tls_handshake_failed",
                "host": host,
                "message": f"目标站点 {host}:{port} TLS 握手探测失败（{type(exc).__name__}），请确认网络连通性与证书状态。",
            }

    async def _add_project_outbound_targets_for_setup_tools(
        self, requested_project_id: str | None, targets: list[str]
    ) -> dict[str, Any]:
        """wharttest__project_outbound_allowlist_add：校验 project.policy.manage 后增量追加白名单。"""
        from ..project_routes import _is_valid_outbound_target

        if not self.core.identity.allowed("project.policy.manage"):
            raise ServiceError(
                "permission_denied",
                "当前账号缺少管理项目策略的权限（project.policy.manage），已拒绝修改出网访问名单。",
                http_status=403,
            )
        tenant_id, project_id, project_name = self._resolve_domain_project_context(requested_project_id)
        recheck = self._project_setup_write_recheck(project_id, tenant_id)
        recheck()
        invalid = [entry for entry in targets if not _is_valid_outbound_target(entry)]
        if invalid:
            shown = ", ".join(re.sub(r"\s+", " ", str(entry)).strip()[:60] for entry in invalid[:10])
            raise ServiceError(
                "outbound_target_invalid",
                (
                    f"出网白名单条目不合法：{shown}。"
                    "条目必须是 IP 地址（如 10.0.0.5）、CIDR 网段（如 10.0.0.0/8）或主机名（如 api.example.com）。"
                ),
                http_status=400,
            )
        policy = self.core.identity.get_project_policy(project_id)
        existing = [str(t).strip() for t in (policy.outbound.allowed_targets or []) if str(t).strip()]
        seen = {t.lower() for t in existing}
        added: list[str] = []
        for entry in targets:
            clean = str(entry).strip()
            if clean and clean.lower() not in seen:
                seen.add(clean.lower())
                existing.append(clean)
                added.append(clean)
        policy.outbound.allowed_targets = existing
        self.core.identity.update_project_policy(project_id, policy)
        return {
            "projectId": project_id,
            "projectName": project_name,
            "added": added,
            "allowedTargets": list(existing),
        }

    async def _list_project_repos_for_setup_tools(self, requested_project_id: str | None) -> dict[str, Any]:
        """wharttest__project_repos_list：校验 project.view 后列出项目已配置代码仓库。"""
        if not self.core.identity.allowed("project.view"):
            raise ServiceError(
                "permission_denied",
                "当前账号缺少查看项目的权限（project.view），已拒绝查询代码仓库。",
                http_status=403,
            )
        tenant_id, project_id, project_name = self._resolve_domain_project_context(requested_project_id)
        service = getattr(self.core, "project_config", None)
        if service is None or not hasattr(service, "list_repos"):
            raise ServiceError("repos_unavailable", "代码仓库服务当前不可用。", http_status=503)
        repos = await service.list_repos(tenant_id, project_id)
        return {
            "projectId": project_id,
            "projectName": project_name,
            "repos": repos if isinstance(repos, list) else [],
        }

    async def _get_project_repo_tree_for_setup_tools(
        self,
        requested_project_id: str | None,
        repo_id: str,
        ref: str | None,
        path_prefix: str,
        keyword: str,
        offset: int,
        limit: int,
        refresh: bool,
    ) -> dict[str, Any]:
        """wharttest__project_repo_tree：校验 project.view 后经 Outbound 只读获取仓库目录树。"""
        if not self.core.identity.allowed("project.view"):
            raise ServiceError(
                "permission_denied",
                "当前账号缺少查看项目的权限（project.view），已拒绝读取代码仓库目录树。",
                http_status=403,
            )
        tenant_id, project_id, _project_name = self._resolve_domain_project_context(requested_project_id)
        service = getattr(self.core, "project_config", None)
        if service is None or not hasattr(service, "repo_tree"):
            raise ServiceError("repos_unavailable", "代码仓库目录树服务当前不可用。", http_status=503)
        data = await service.repo_tree(
            tenant_id,
            project_id,
            repo_id,
            ref=ref,
            path_prefix=path_prefix,
            keyword=keyword,
            offset=offset,
            limit=limit,
            refresh=refresh,
        )
        return {"projectId": project_id, **data}

    async def _read_project_repo_file_for_setup_tools(
        self,
        requested_project_id: str | None,
        repo_id: str,
        path: str,
        ref: str | None,
        start_line: int,
        max_lines: int,
        refresh: bool,
    ) -> dict[str, Any]:
        """wharttest__project_repo_read_file：校验 project.view 后经 Outbound 只读获取源码片段。"""
        if not self.core.identity.allowed("project.view"):
            raise ServiceError(
                "permission_denied",
                "当前账号缺少查看项目的权限（project.view），已拒绝读取代码仓库文件。",
                http_status=403,
            )
        tenant_id, project_id, _project_name = self._resolve_domain_project_context(requested_project_id)
        service = getattr(self.core, "project_config", None)
        if service is None or not hasattr(service, "repo_read_file"):
            raise ServiceError("repos_unavailable", "代码仓库文件读取服务当前不可用。", http_status=503)
        data = await service.repo_read_file(
            tenant_id,
            project_id,
            repo_id,
            path,
            ref=ref,
            start_line=start_line,
            max_lines=max_lines,
            refresh=refresh,
        )
        return {"projectId": project_id, **data}

    async def _fetch_version_changeset_for_setup_tools(
        self,
        requested_project_id: str | None,
        version_id: str | None,
        base_version_id: str | None,
    ) -> dict[str, Any]:
        """wharttest__project_version_changeset：校验 project.view 后只读读取版本变更集。"""
        if not self.core.identity.allowed("project.view"):
            raise ServiceError(
                "permission_denied",
                "当前账号缺少查看项目的权限（project.view），已拒绝查询版本变更集。",
                http_status=403,
            )
        tenant_id, project_id, _project_name = self._resolve_domain_project_context(requested_project_id)
        target_vid = str(version_id or "").strip()
        if not target_vid:
            target_vid = await self._default_project_version_for_domain_tools(tenant_id, project_id)
            if not target_vid:
                raise ServiceError(
                    "version_not_found",
                    "当前项目暂无可用版本，请先创建项目版本或显式传入 versionId。",
                    http_status=404,
                )
        data = await self._domain_fetch_project_changeset(
            tenant_id, project_id, target_vid, base_version_id
        )
        return {"projectId": project_id, "versionId": target_vid, **data}

    async def _fetch_commit_changes_for_setup_tools(
        self,
        requested_project_id: str | None,
        repo_id: str,
        sha: str,
    ) -> dict[str, Any]:
        """wharttest__project_commit_changes：校验 project.view 后经 Outbound 只读获取单提交文件改动与 diff。"""
        if not self.core.identity.allowed("project.view"):
            raise ServiceError(
                "permission_denied",
                "当前账号缺少查看项目的权限（project.view），已拒绝读取单提交改动。",
                http_status=403,
            )
        tenant_id, project_id, _project_name = self._resolve_domain_project_context(requested_project_id)
        data = await self._domain_fetch_commit_changes(tenant_id, project_id, repo_id, sha)
        return {"projectId": project_id, "repoId": repo_id, "sha": sha, **data}

    async def _describe_project_environments_for_ai(self, tenant_id: str, project_id: str) -> dict[str, Any]:
        """AI 环境只读工具的数据源：服务层脱敏摘要（请求头 / 函数只列名称，密钥只列引用）。"""
        return await self.core.project_config.describe_environments_for_ai(tenant_id, project_id)

    async def _domain_resolve_execution_node(
        self,
        tenant_id: str,
        user_id: str,
        node_id: str | None,
    ) -> dict[str, Any]:
        """领域工具的执行节点解析与鉴权（fail-closed：node.exec + item_scope 可见性 + 在线校验）。"""
        from wharttest_services.item_scope import filter_visible_items, is_item_visible_to
        from wharttest_services.node_gateway import NODE_NOT_FOUND_CODE, node_not_found_message

        from .plugin_host_nodes import public_node_profile

        if not self.core.identity.allowed("node.exec"):
            raise ServiceError(
                "permission_denied",
                "缺少执行节点权限（node.exec），无法在执行节点上操作浏览器。",
                http_status=403,
            )
        clean_id = str(node_id or "").strip()
        if clean_id:
            node = await self.node_gateway.find_node_async(clean_id, tenant_id=tenant_id)
            if node is None or not is_item_visible_to(node, user_id=user_id):
                raise ServiceError(
                    NODE_NOT_FOUND_CODE,
                    node_not_found_message(clean_id),
                    http_status=404,
                )
            profile = public_node_profile(node)
            if profile.get("status") != "online":
                raise ServiceError(
                    "node_offline",
                    f"执行节点「{profile.get('name') or clean_id}」当前离线，请先确认节点已连接。",
                    http_status=503,
                )
            return {"node": profile}

        items = await self.node_gateway.list_nodes_async(tenant_id=tenant_id)
        visible_online = [
            public_node_profile(item)
            for item in filter_visible_items(items, user_id=user_id)
            if str(item.get("status") or "") == "online"
        ]
        if not visible_online:
            raise ServiceError(
                "no_online_node",
                "当前没有可用的在线执行节点，请先启动并连接至少一台执行节点。",
                http_status=400,
            )
        if len(visible_online) == 1:
            return {"node": visible_online[0]}
        return {"candidates": visible_online}

    async def _domain_resolve_project_environment(
        self,
        tenant_id: str,
        project_id: str,
        environment_id: str | None,
    ) -> dict[str, Any]:
        """领域工具的运行时环境解析（返回环境明文配置与项目出站白名单）。"""
        outbound_targets: list[str] = []
        try:
            policy = self.core.identity.get_project_policy(project_id)
            outbound_targets = [
                str(t).strip()
                for t in (getattr(getattr(policy, "outbound", None), "allowed_targets", None) or [])
                if str(t).strip()
            ]
        except Exception:  # noqa: BLE001
            outbound_targets = []

        clean_env_id = str(environment_id or "").strip()
        if not clean_env_id:
            listed = await self.core.project_config.list_environments(tenant_id, project_id)
            items = listed.get("items") if isinstance(listed, dict) else []
            default_item = next(
                (it for it in items if isinstance(it, dict) and it.get("isDefault")),
                items[0] if isinstance(items, list) and len(items) == 1 and isinstance(items[0], dict) else None,
            )
            if default_item is None:
                return {"environment": None, "outboundTargets": outbound_targets}
            clean_env_id = str(default_item.get("id") or "").strip()
            if not clean_env_id:
                return {"environment": None, "outboundTargets": outbound_targets}

        resolved = await self.core.project_config.resolve_environment_runtime(
            tenant_id, project_id, clean_env_id
        )
        return {"environment": resolved, "outboundTargets": outbound_targets}

    async def _domain_list_project_files(
        self, tenant_id: str, project_id: str, limit: int = 30
    ) -> list[dict[str, Any]]:
        """UI 探索工具可用上传文件清单（元数据只读，按当前项目收口）。"""
        items = await asyncio.to_thread(
            self.core.files.list_files,
            tenant_id=tenant_id,
            project_id=project_id,
            limit=max(1, min(200, int(limit or 30))),
        )
        return [dict(item) for item in items if isinstance(item, dict)]

    async def _domain_read_project_file(
        self, tenant_id: str, project_id: str, file_id: str
    ) -> dict[str, Any] | None:
        """UI 探索上传步骤的取文件字节入口：只放行属于当前项目的文件（跨项目 / 不存在返回 None）。"""
        meta = await asyncio.to_thread(self.core.files.get_meta, file_id, tenant_id=tenant_id)
        if meta is None or str(meta.get("projectId") or "") != project_id:
            return None
        loaded = await asyncio.to_thread(self.core.files.read_file, file_id, tenant_id=tenant_id)
        if loaded is None:
            return None
        _meta, raw = loaded
        return {**dict(meta), "content": raw}

    def _record_llm_call(self, payload: dict[str, Any]) -> None:
        """AgentScope 每次底层 LLM 调用结束时回调：补齐操作人/项目显示名后异步直写 core_llm_request_logs。"""
        enriched = dict(payload)
        actor_id = str(enriched.get("actor") or "").strip()
        if actor_id and not enriched.get("actorName"):
            user_rec = self.core.identity._users.get(actor_id)
            if isinstance(user_rec, dict):
                enriched["actorName"] = str(user_rec.get("displayName") or user_rec.get("email") or actor_id)
        proj_id = str(enriched.get("projectId") or "").strip()
        if proj_id and not enriched.get("projectName"):
            proj_obj = self.core.identity._projects.get(proj_id)
            if proj_obj is not None:
                enriched["projectName"] = str(getattr(proj_obj, "name", "") or proj_id)
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self.core.llm_logs.record(enriched)
            return
        task = loop.create_task(self.core.llm_logs.record_async(enriched))
        self._bg_llm_log_tasks.add(task)
        task.add_done_callback(self._bg_llm_log_tasks.discard)

    async def _audit_node_rpc(
        self,
        *,
        node_id: str,
        tenant_id: str,
        method: str,
        ok: bool,
        status_code: int,
        detail: dict[str, Any],
    ) -> None:
        actor = self.core.identity.current_user_id or "system"
        actor_name = self.core.identity.current_display_name or actor
        await self.core.oplogs.record_async(
            action=f"node.{method}",
            actor=actor,
            actor_name=actor_name,
            module="nodes",
            path=f"/api/ws/nodes/{node_id}/{method}",
            status="success" if ok else "failure",
            status_code=status_code,
            detail=detail,
            tenant_id=tenant_id or self.core.identity.current_tenant_id,
        )

    def _install_record_key_path(self) -> Path:
        base = self.plugins_dir or default_plugins_dir()
        return base.parent / ".install-record.key"

    @property
    def install_record_key(self) -> bytes:
        """平台侧安装记录 HMAC 密钥（惰性派生，按存储目录缓存）。"""
        cached = getattr(self, "_install_record_key_cache", None)
        if isinstance(cached, bytes) and cached:
            return cached
        key = self._derive_install_record_key()
        self._install_record_key_cache = key
        return key

    @staticmethod
    def _parse_install_record_key_file(raw: bytes) -> bytes | None:
        try:
            text = raw.decode("ascii").strip()
        except UnicodeDecodeError:
            text = ""
        if len(text) == 64:
            try:
                decoded = bytes.fromhex(text)
            except ValueError:
                return None
            return decoded if len(decoded) == 32 else None
        # 兼容早期直接写 32 原始字节的文件
        return raw if len(raw) == 32 else None

    def _derive_install_record_key(self) -> bytes:
        """installRecord 的 HMAC 密钥：强制独立于可轮换的 WHARTTEST_ASSET_TOKEN_SECRET。

        生产部署应显式设置 WHARTTEST_INSTALL_RECORD_SECRET，并与插件目录分开保管；
        绝不回退到用于短寿命静态资源链接的 WHARTTEST_ASSET_TOKEN_SECRET（防止轮换静态资源
        密钥时使全部已安装插件锚点失效）。未配置时在存储根目录生成 0600 密钥文件，保证重启后
        仍能复验，但只能防「只改插件目录」的篡改，防不了能读整个存储卷的攻击者。
        """
        raw = os.environ.get(self.INSTALL_RECORD_SECRET_ENV, "").strip()
        if raw:
            return derive_install_record_key(raw)
        if self.plugins_dir is None:
            # 仅内存模式（未指定持久化目录）绝不在共享 /tmp 落可预测密钥文件：
            # 直接在进程内存保留随机临时密钥，避免符号链接与路径抢占风险。
            return secrets.token_bytes(32)
        key_path = self._install_record_key_path()
        try:
            corrupt_existing = False
            if key_path.is_symlink():
                logger.error("安装记录密钥路径异常（拒绝符号链接 %s），本次进程使用临时密钥", key_path)
                return secrets.token_bytes(32)
            if key_path.is_file():
                raw = key_path.read_bytes()
                existing = self._parse_install_record_key_file(raw)
                if existing is not None:
                    return existing
                corrupt_existing = True
                # 密钥文件被改坏：重新生成会让磁盘上的 installRecord 全部失配，本地插件
                # 会按 T0 失败关闭直到重新安装——必须显式告警，不能静默。
                logger.error(
                    "安装记录密钥文件损坏（%s），已重新生成；本地插件需重新安装后才能装载",
                    key_path,
                )
            key = secrets.token_bytes(32)
            key_path.parent.mkdir(parents=True, exist_ok=True)
            # O_CREAT | O_EXCL 配合 0600 与硬链接竞争发布：多进程冷启动不会互覆彼此密钥。
            tmp_key_path = key_path.with_name(f".install-record.key.{uuid4().hex[:8]}.tmp")
            fd = os.open(tmp_key_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                with os.fdopen(fd, "wb") as handle:
                    # hex 文本：避免 read_bytes().strip() 把随机字节里的空白字节吃掉导致密钥漂移。
                    handle.write(key.hex().encode("ascii"))
                if not corrupt_existing:
                    try:
                        os.link(tmp_key_path, key_path)
                        return key
                    except FileExistsError:
                        existing = self._parse_install_record_key_file(key_path.read_bytes())
                        if existing is not None:
                            return existing
                        os.replace(tmp_key_path, key_path)
                        return key
                os.replace(tmp_key_path, key_path)
                return key
            finally:
                tmp_key_path.unlink(missing_ok=True)
        except OSError as exc:  # pragma: no cover - 存储不可写
            logger.warning(
                "安装记录密钥不可持久化（%s），本次进程使用临时密钥；重启后本地插件会按 T0 失败关闭",
                exc,
            )
            return secrets.token_bytes(32)

    @asynccontextmanager
    async def _plugin_install_guard(self, plugin_id: str) -> Any:
        """按插件 ID 串行安装：进程内 asyncio 锁 + 跨进程旁侧 .plugins-locks/<pid>.lock。

        锁文件存放在 `plugins_dir` 同级且永不被 purge/回滚删除的 `.plugins-locks/` 目录下，
        既保持 `plugins/` 目录纯净又避免 `rmtree` 破坏 POSIX flock 互斥；支持 `cancel_event`。
        """
        lock = self._install_locks.get(plugin_id)
        if lock is None:
            lock = asyncio.Lock()
            self._install_locks[plugin_id] = lock
        plugins_root = self._ensure_plugins_dir()
        async with lock:
            cancel_event = threading.Event()
            file_lock = InstallFileLock(
                plugins_root,
                plugin_id,
                timeout=self._install_lock_timeout,
                allow_non_package_id=True,
                cancel_event=cancel_event,
            )
            try:
                await asyncio.to_thread(file_lock.acquire)
            except BaseException:
                cancel_event.set()
                file_lock.release()
                raise
            try:
                yield
            finally:
                file_lock.release()

    def plugin_admin_guard(self, plugin_id: str) -> Any:
        """按插件安装锁（与安装/回滚/卸载同一把），供 enable/disable/toggle 使用。

        锁序固定为：按插件文件锁 → self.lock。路由层必须先取这把锁再取 rt.lock，
        不允许反过来（否则与安装事务形成反向锁序）。
        """
        return self._plugin_install_guard(plugin_id)

    def _resolve_plugin_data_dir(self, plugin_id: str) -> Path | None:
        """Resolve a plugin's managed writable data directory under platform storage."""
        safe_pid = re.sub(r"[^A-Za-z0-9._-]+", "_", str(plugin_id or "").strip()).strip("._")
        if not safe_pid:
            return None
        if plugin_id == "com.wharttest.voice-input":
            voice_override = os.environ.get("WHARTTEST_VOICE_DATA_DIR", "").strip()
            if voice_override:
                return Path(voice_override).expanduser().resolve()
        if self._temp_plugins_dir is not None and self.plugins_dir == self._temp_plugins_dir:
            return self._temp_plugins_dir / ".plugin-data" / safe_pid
        if self.plugins_dir is not None:
            return self.plugins_dir.parent / "plugin-data" / safe_pid
        return None

    async def _handle_plugin_host_rpc(
        self,
        plugin_id: str,
        method: str,
        params: dict[str, Any],
        scope: dict[str, Any],
    ) -> dict[str, Any]:
        """Reverse RPC from a T1 worker (``ctx.files`` / ``ctx.node_http``)."""
        if method.startswith("host.node."):
            from ..host_node_http_rpc import handle_host_node_http_rpc

            return await handle_host_node_http_rpc(self, plugin_id, method, params, scope)
        from ..host_file_rpc import handle_host_file_rpc

        return await handle_host_file_rpc(self, plugin_id, method, params, scope)

    def _on_plugin_ai_tool_result(
        self,
        plugin_id: str,
        _action: str,
        result: Any,
        host_scope: dict[str, Any],
    ) -> None:
        """Start detached API node-run orchestration when a plugin AI tool launches a node run."""
        project_id = str(host_scope.get("projectId") or "").strip()
        if not project_id:
            return
        manifest = None
        for entry in getattr(self.host, "entries", None) or ():
            if str(getattr(entry, "id", "")) == plugin_id and getattr(entry, "state", "") == "active":
                manifest = getattr(entry, "manifest", None)
                break
        if manifest is None:
            return
        from wharttest_services.identity import current_request_context

        from .api_node_run import maybe_start_api_node_run

        maybe_start_api_node_run(
            self,
            plugin_id=plugin_id,
            manifest=manifest,
            result=result,
            tenant_id=str(host_scope.get("tenantId") or "t-1"),
            project_id=project_id,
            user_id=str(host_scope.get("userId") or ""),
            user_display_name=str(host_scope.get("userDisplayName") or ""),
            identity_ctx=current_request_context(),
        )

    def _ensure_plugins_dir(self) -> Path:
        if self.plugins_dir is None:
            self._temp_plugins_dir = Path(tempfile.mkdtemp(prefix="wharttest-mem-plugins-"))
            self.plugins_dir = self._temp_plugins_dir
        self.plugins_dir.mkdir(parents=True, exist_ok=True)
        return self.plugins_dir

    def _verify_local_package_before_load(
        self,
        pid: str,
        version_dir: Path,
        meta: dict[str, Any],
        *,
        trusted_pubkeys: dict[str, bytes] | None,
    ) -> dict[str, Any]:
        """Re-run the install gates on a package that is already on disk.

        Returns the platform-anchored record (installRecords[activeVersion]); callers must
        use it for tier / distribution / signed instead of the display-only top-level meta.

        事实来源是**平台 HMAC 签发的 installRecord**：tier / distribution / signed 一律取
        安装时锚定的记录，包内 manifest 与 meta.json 的未签名字段只做交叉核对——改
        manifest、改 meta、删或改 installRecord 都会在这里失败关闭。
        安装 / 升级时的源码扫描与 T0 验签只在写入那一刻成立；共享卷、备份恢复或人为
        改动都可能在停机期间替换插件代码，所以装载前必须再校验一次。校验失败只跳过该
        插件（抛 ServiceError，由调用方记事件并继续），绝不阻断整个启动。
        """
        # 平台侧锚点优先：tier / distribution / signed 一律取安装时由平台 HMAC 签发的
        # installRecord，包内 manifest 与 meta.json 的未签名字段只做交叉核对。否则只改
        # manifest+meta 就能把 T0 包「降级」成 T1，绕过 T0 的验签与进程内信任边界。
        anchored = verify_install_record(
            self.install_record_key,
            select_install_record(meta, version_dir.name),
        )
        if anchored is None:
            raise ServiceError(
                "local_package_install_record_invalid",
                (
                    "本地插件缺少平台签发的安装记录，或 installRecord 的 HMAC 校验失败"
                    "（meta.json / 包内清单被改动过），按 T0 失败关闭"
                ),
                http_status=400,
            )

        # 目录完整性必须在打开任何包内文件之前执行（阻止软链接 / FIFO / 设备文件）。
        offenders = scan_directory_links(version_dir)
        if offenders:
            raise ServiceError(
                "local_package_unsafe_directory",
                f"本地插件目录包含符号链接 / 硬链接 / 越界条目，已拒绝装载: {', '.join(offenders[:5])}",
                http_status=400,
            )

        raw_manifest = _precheck_raw_manifest(version_dir)
        manifest_id = str(raw_manifest.get("id") or "").strip()
        manifest_version = str(raw_manifest.get("version") or "").strip()
        manifest_tier = str(raw_manifest.get("tier") or "T0").strip()
        manifest_dist = str(raw_manifest.get("distribution") or "binary").strip()

        # 信任判断只比「锚点 vs 目录名 / 包内 manifest」：这两个是安装时被签名与 HMAC
        # 一起覆盖的事实。顶层 meta 字段没有 HMAC，只是展示与审计副本（回滚后可能一时
        # 还是旧版本的值），因此绝不参与失败判定，只在漂移时告警。
        mismatch: list[str] = []
        if anchored["pluginId"] != pid or anchored["pluginId"] != manifest_id:
            mismatch.append(
                f"pluginId（锚点={anchored['pluginId']!r}、目录={pid!r}、manifest={manifest_id!r}）"
            )
        if anchored["version"] != version_dir.name or anchored["version"] != manifest_version:
            mismatch.append(
                f"version（锚点={anchored['version']!r}、目录={version_dir.name!r}、manifest={manifest_version!r}）"
            )
        if anchored["tier"] != manifest_tier:
            mismatch.append(f"tier（锚点={anchored['tier']!r}、manifest={manifest_tier!r}）")
        if anchored["distribution"] != manifest_dist:
            mismatch.append(f"distribution（锚点={anchored['distribution']!r}、manifest={manifest_dist!r}）")
        if mismatch:
            raise ServiceError(
                "local_package_install_record_mismatch",
                "本地插件与平台安装记录不一致，按 T0 失败关闭：" + "；".join(mismatch[:5]),
                http_status=400,
            )

        stale_display = [
            name
            for name, meta_value, anchored_value in (
                ("pluginId", str(meta.get("pluginId") or "").strip(), anchored["pluginId"]),
                ("activeVersion", str(meta.get("activeVersion") or "").strip(), anchored["version"]),
                ("tier", str(meta.get("tier") or "").strip(), anchored["tier"]),
                ("distribution", str(meta.get("distribution") or "").strip(), anchored["distribution"]),
                ("sha256", str(meta.get("sha256") or "").strip(), anchored["packageSha256"]),
            )
            if meta_value and meta_value != anchored_value
        ]
        if bool(meta.get("signed", False)) != bool(anchored["signed"]):
            stale_display.append("signed")
        if stale_display:
            logger.warning(
                "本地插件 %s@%s 的顶层 meta 展示字段与安装记录不一致（仅审计，不影响装载）：%s",
                pid,
                version_dir.name,
                ", ".join(stale_display),
            )

        anchored_tier = str(anchored["tier"])
        anchored_dist = str(anchored["distribution"])
        meta_signed = bool(anchored["signed"])

        if anchored_dist == "binary":
            clean_binary, forbidden = self.loader.scan_directory_no_source(version_dir)
            if not clean_binary:
                raise ServiceError(
                    "binary_contains_source",
                    f"Binary 插件包检测到源码或调试映射文件: {', '.join(forbidden[:5])}",
                    http_status=400,
                )
        if anchored_tier != "T0":
            self._assert_local_package_content(pid, version_dir, anchored)
            return anchored
        try:
            verified = verify_plugin_package_signature(
                version_dir,
                raw_manifest,
                trusted_pubkeys=trusted_pubkeys,
            )
        except ServiceError as exc:
            raise ServiceError(
                "signature_changed_since_install" if meta_signed else "signature_invalid",
                f"T0 插件包签名校验未通过（{exc.message}）：安装后内容被改动或可信公钥变更，已拒绝装载",
                http_status=400,
            ) from exc
        if not verified:
            raise ServiceError(
                "signature_changed_since_install" if meta_signed else "signature_invalid",
                "T0 插件包签名校验未通过（安装后内容被改动或可信公钥变更），已拒绝装载",
                http_status=400,
            )
        if not meta_signed:
            raise ServiceError(
                "signature_changed_since_install",
                "安装记录标记为未验签，但磁盘上的包现在带有可验证签名；状态不一致，已拒绝装载",
                http_status=400,
            )

        self._assert_local_package_content(pid, version_dir, anchored)
        return anchored

    def _assert_local_package_content(
        self, pid: str, version_dir: Path, anchored: dict[str, Any]
    ) -> None:
        """Re-verify the directory content fingerprint recorded at install time (all tiers).

        放在链接扫描 / 源码扫描 / T0 验签之后：既有回归仍能看到各自更具体的错误码，
        而 T1/T2 这类没有包签名的插件也能发现「只改目录内容」的篡改。
        """
        expected_tree = str(anchored.get("directorySha256") or "")
        if not expected_tree:
            raise ServiceError(
                "local_package_content_mismatch",
                "安装记录缺少目录内容指纹（旧格式），请重新上传插件包",
                http_status=400,
            )
        actual_tree = compute_directory_tree_sha256(version_dir)
        if expected_tree != actual_tree:
            logger.error(
                "本地插件 %s@%s 目录内容指纹不一致（记录=%s 实际=%s）",
                pid,
                version_dir.name,
                expected_tree,
                actual_tree,
            )
            raise ServiceError(
                "local_package_content_mismatch",
                "插件目录内容与安装时的指纹不一致（共享卷被改动或备份恢复），已跳过装载",
                http_status=400,
            )

    def _set_plugin_enabled_patch(self, pid: str, enabled: bool) -> None:
        """Keep `tenant_patches[pid]` synchronized across enable/disable/toggle and profile switches."""
        in_profile = any(b.id == pid for b in self.get_profile(self.profile_name).bundles)
        if in_profile:
            self.tenant_patches[pid] = Patch(id=pid, disabled=not enabled, layer="tenant_policy")
        else:
            self.tenant_patches[pid] = Patch(
                insert=[PatchRow(id=pid, disabled=not enabled)],
                layer="tenant_policy",
            )

    def _is_local_package_enabled(self, pid: str, meta: dict[str, Any]) -> bool:
        """Determine whether a local package should be active on startup/reload (fail-closed)."""
        market = self.market_state.get(pid)
        if isinstance(market, dict) and market.get("uninstalled", False):
            return False
        # Matches `compose_profile`: Layer 5 runtime_overrides win over Layer 3 tenant_patches.
        if pid in self.runtime_overrides:
            return not bool(self.runtime_overrides[pid])
        patch = self.tenant_patches.get(pid)
        if patch is not None:
            if getattr(patch, "id", None) == pid and getattr(patch, "disabled", None) is not None:
                return not bool(patch.disabled)
            rows = getattr(patch, "insert", None)
            if isinstance(rows, list):
                for row in rows:
                    rid = row.get("id") if isinstance(row, dict) else getattr(row, "id", None)
                    if rid != pid:
                        continue
                    disabled = row.get("disabled") if isinstance(row, dict) else getattr(row, "disabled", None)
                    if disabled is not None:
                        return not bool(disabled)
        if isinstance(market, dict) and "enabled" in market:
            return bool(market["enabled"])
        persisted = self.installed_packages.get(pid)
        if isinstance(persisted, dict) and "enabled" in persisted:
            return bool(persisted["enabled"])
        return bool(meta.get("enabled", False))

    def _prepare_local_package_load_target(self, pid: str) -> tuple[str, Path, dict[str, Any]] | None:
        if self.plugins_dir is None or pid not in self.installed_packages:
            return None
        existing = self.registry.get(pid)
        pkg = self.installed_packages.get(pid) or {}
        if existing is not None and not getattr(existing, "_deferred_entry", False):
            return None
        meta = load_local_package_meta(self.plugins_dir, pid) or {}
        ver = str(pkg.get("activeVersion") or meta.get("activeVersion") or "").strip()
        if not ver or not self._VERSION_RE.match(ver):
            raise ServiceError(
                "plugin_not_loaded",
                f"插件 {pid!r} 的激活版本缺失或不合法，无法装载",
                http_status=400,
            )
        ver_dir = plugin_version_dir(self.plugins_dir, pid, ver)
        if not ver_dir.is_dir():
            raise ServiceError(
                "plugin_not_loaded",
                f"插件 {pid!r} 的版本目录不存在（v{ver}），请重新上传插件包",
                http_status=400,
            )
        return ver, ver_dir, meta

    def _commit_loaded_local_package(self, pid: str, ver: str, ver_dir: Path) -> None:
        try:
            with platform_tool_owner_scope(pid):
                plugin_obj = self.loader.load_from_directory(
                    ver_dir,
                    asset_base_url=f"/api/v1/plugin-assets/{pid}/{ver}",
                    defer_entry=False,
                )
        except ServiceError:
            raise
        except Exception as exc:  # noqa: BLE001 - 延迟加载本地包入口抛任意异常统一收敛为 400 plugin_activation_failed
            raise ServiceError(
                "plugin_activation_failed",
                f"插件 {pid!r}@{ver} 加载失败：{exc}",
                http_status=400,
            ) from exc
        self.registry[pid] = plugin_obj
        pkg = self.installed_packages.get(pid)
        if isinstance(pkg, dict):
            for field in ("status", "loadError"):
                pkg.pop(field, None)
        market = self.market_state.get(pid)
        if isinstance(market, dict):
            for field in ("status", "statusLabel", "loadError"):
                market.pop(field, None)

    async def ensure_local_package_loaded_async(self, plugin_id: str) -> None:
        """Async variant that runs disk SHA-256 + Ed25519 verification on a worker thread."""
        pid = self.resolve_plugin_id(plugin_id)
        prepared = self._prepare_local_package_load_target(pid)
        if prepared is None:
            return
        ver, ver_dir, meta = prepared
        try:
            await asyncio.to_thread(
                self._verify_local_package_before_load,
                pid,
                ver_dir,
                {**meta, "activeVersion": ver},
                trusted_pubkeys=load_trusted_plugin_pubkeys(),
            )
        except ServiceError as exc:
            raise ServiceError(
                "plugin_activation_failed",
                f"插件 {pid!r}@{ver} 校验未通过（{exc.code}），请修复或重新上传插件包",
                http_status=400,
            ) from exc
        self._commit_loaded_local_package(pid, ver, ver_dir)

    def _demote_local_t0_to_deferred(self, plugin_id: str) -> None:
        """Evict loaded Python modules and replace active T0 plugin with a deferred manifest stub."""
        if self.plugins_dir is None or plugin_id not in self.installed_packages:
            return
        existing = self.registry.get(plugin_id)
        if existing is None or getattr(existing.manifest, "tier", "") != "T0":
            return
        pkg = self.installed_packages.get(plugin_id) or {}
        ver = str(pkg.get("activeVersion") or getattr(existing.manifest, "version", "") or "").strip()
        if not ver or not self._VERSION_RE.match(ver):
            return
        ver_dir = plugin_version_dir(self.plugins_dir, plugin_id, ver)
        if not ver_dir.is_dir():
            return
        self.loader.evict_plugin_modules(ver_dir, existing.manifest)
        try:
            self.registry[plugin_id] = self.loader.load_from_directory(
                ver_dir,
                asset_base_url=f"/api/v1/plugin-assets/{plugin_id}/{ver}",
                defer_entry=True,
            )
        except Exception as exc:  # noqa: BLE001 - 停用降级构造延迟桩失败时安全移出 registry，不阻断停用或卸载
            logger.warning("降级本地 T0 插件 %s@%s 为延迟加载失败: %s", plugin_id, ver, exc)
            self.registry.pop(plugin_id, None)

    def _skip_local_package(self, pid: str, version: str, reason: str, detail: str) -> None:
        """Skip one unreadable / illegal local package without touching its neighbours.

        对外只暴露稳定 code（plugin_verify_failed），原始异常与绝对路径只进服务端日志。
        """
        logger.error("本地插件 %s@%s 跳过装载（%s）：%s", pid, version, reason, detail)
        self._record_event(
            {"event": "plugin.load.skipped", "plugin": pid, "version": version, "reason": reason}
        )
        stable = "plugin_verify_failed"
        self.runtime_overrides[pid] = True
        self.installed_packages[pid] = {
            **(self.installed_packages.get(pid) or {}),
            "enabled": False,
            "status": "verify_failed",
            "loadError": stable,
        }
        market = self.market_state.setdefault(
            pid,
            {
                "installed": True,
                "enabled": False,
                "pending": False,
                "unsigned": False,
                "version": version,
                "latest": version,
                "uninstalled": False,
            },
        )
        if not market.get("uninstalled", False):
            market["installed"] = True
            market["enabled"] = False
        market["status"] = "verify_failed"
        market["statusLabel"] = "校验未通过"
        market["loadError"] = stable

    def _sync_bundled_plugins_from_dir(self) -> bool:
        """Scan `bundled-plugins/` and sync source dirs or archives into `plugins_dir`.

        Always registers discovered plugins in `self.bundled_plugin_ids`, defaults new
        deployments to enabled (`enabled=True`), preserves prior enable/disable choice across
        upgrades/restarts, and isolates any invalid/malicious entry so startup never fails.
        """
        self.bundled_plugin_ids.clear()
        if self.bundled_plugins_dir is None or not self.bundled_plugins_dir.is_dir():
            return False
        entries = list_bundled_plugin_entries(self.bundled_plugins_dir)
        if not entries:
            return False

        plugins_root = self._ensure_plugins_dir()
        trusted_pubkeys = load_trusted_plugin_pubkeys()
        seen_pids: set[str] = set()
        synced_any = False

        def _resolve_prior_enabled(pid: str, existing_meta: dict[str, Any] | None) -> bool:
            has_prior = (
                pid in self.market_state
                or pid in self.installed_packages
                or pid in self.tenant_patches
                or pid in self.runtime_overrides
                or existing_meta is not None
            )
            if not has_prior:
                return True
            if (self.market_state.get(pid) or {}).get("uninstalled", False):
                return False
            return self._is_local_package_enabled(pid, existing_meta or {})

        for entry in entries:
            try:
                synced = sync_bundled_entry(
                    plugins_root,
                    entry,
                    loader=self.loader,
                    builtin_plugin_ids=self.builtin_plugin_ids,
                    trusted_pubkeys=trusted_pubkeys,
                    install_record_key=self.install_record_key,
                    resolve_prior_enabled=_resolve_prior_enabled,
                    seen_plugin_ids=seen_pids,
                )
            except ServiceError as exc:
                logger.error("预置插件 %s 同步失败，已跳过（%s）：%s", entry.name, exc.code, exc.message)
                self._record_event(
                    {"event": "plugin.bundled.skipped", "entry": entry.name, "reason": exc.code}
                )
                continue
            except Exception as exc:  # noqa: BLE001 - 单个预置插件异常绝不阻断控制面启动
                logger.exception("预置插件 %s 同步出现未预期错误，已跳过", entry.name)
                self._record_event(
                    {
                        "event": "plugin.bundled.skipped",
                        "entry": entry.name,
                        "reason": type(exc).__name__,
                    }
                )
                continue

            pid = str(synced["pluginId"])
            if synced.get("duplicate") or pid in seen_pids:
                logger.warning("预置插件目录存在重复插件 ID %s（忽略 %s）", pid, entry.name)
                continue
            seen_pids.add(pid)
            self.bundled_plugin_ids.add(pid)

            ver = str(synced["version"])
            meta = synced["meta"]
            changed = bool(synced.get("changed", False))
            prior_enabled = bool(synced.get("enabled", False))
            if pid in self.installed_packages:
                cur_pkg = self.installed_packages[pid]
                cur_pkg["bundled"] = True
                if changed or str(cur_pkg.get("activeVersion") or "") != ver:
                    cur_pkg["activeVersion"] = ver
                    cur_pkg["versions"] = list(meta.get("versions") or [ver])
            if pid in self.market_state:
                st = self.market_state[pid]
                st["uninstalled"] = False
                st["installed"] = True
                if changed or str(st.get("version") or "") != ver:
                    st["version"] = ver
                    st["latest"] = ver
                    st["enabled"] = prior_enabled
            if changed:
                synced_any = True
        return synced_any

    def _load_local_plugins_from_disk(self) -> None:
        """Discover installed plugins from local storage directory and Python entry points."""
        try:
            discovered = self.loader.discover_entry_points(
                "wharttest.plugins",
                load_scope=lambda ep_key: platform_tool_owner_scope(f"__ep__:{ep_key}"),
                on_loaded=lambda ep_key, plugin_obj: rebind_direct_tool_owner(
                    f"__ep__:{ep_key}", plugin_obj.manifest.id
                ),
                on_load_failed=lambda ep_key: unregister_platform_tools_for_owner(
                    f"__ep__:{ep_key}"
                ),
            )
        except Exception as exc:  # noqa: BLE001 - 第三方 entry_points 扫描异常只记告警，不阻断控制面启动
            logger.warning("扫描 Python entry_points 插件失败，已忽略: %s", exc)
            discovered = {}
        for pid, plugin_obj in discovered.items():
            if pid in self.builtin_plugin_ids:
                continue
            self.registry.setdefault(pid, plugin_obj)

        if self.plugins_dir is None or not self.plugins_dir.is_dir():
            return

        # 启动自愈：清理上次进程中断留下的 .staging-* / versions/.rollback-*，
        # 否则它们会永久滞留并把磁盘上的 activeVersion 目录名占住。只告警不抛错。
        try:
            cleanup_orphan_rollback_dirs(self.plugins_dir)
        except Exception as exc:  # noqa: BLE001 - 自愈失败不影响启动
            logger.warning("清理插件安装遗留目录失败: %s", exc)

        trusted_pubkeys = load_trusted_plugin_pubkeys()
        try:
            local_metas = list_local_package_metas(self.plugins_dir)
        except PermissionError as exc:
            # 共享卷 / 容器 uid 不匹配时目录可能不可读：跳过本地插件但绝不阻断启动。
            logger.error("插件目录不可读（%s），本次启动跳过本地插件扫描: %s", self.plugins_dir, exc)
            self._record_event(
                {
                    "event": "plugin.load.skipped",
                    "plugin": "",
                    "version": "",
                    "reason": "plugins_dir_unreadable",
                }
            )
            return
        for meta in local_metas:
            pid = str(meta.get("pluginId") or "").strip()
            if not pid or pid in self.builtin_plugin_ids:
                continue
            # meta.json 是磁盘上的外部输入：插件 ID / 版本号必须先按安装期正则校验，
            # 再进路径解析；非法值只跳过该插件，绝不让整个启动失败（例如 pluginId
            # 写成 ../../evil 时 plugin_version_dir 会抛错）。
            if not self._PLUGIN_ID_RE.match(pid):
                self._skip_local_package(pid, "", "invalid_local_package_meta", f"pluginId 非法: {pid!r}")
                continue
            persisted_raw = self.installed_packages.get(pid)
            persisted_pkg = persisted_raw if isinstance(persisted_raw, dict) else {}
            db_ver = str(persisted_pkg.get("activeVersion") or "").strip()
            preferred_ver = db_ver
            ver_dir: Path | None = None
            try:
                if db_ver:
                    if not self._VERSION_RE.match(db_ver):
                        raise ValueError(f"activeVersion 非法: {db_ver!r}")
                    ver_dir = plugin_version_dir(self.plugins_dir, pid, db_ver)
                    if not ver_dir.is_dir():
                        self._skip_local_package(
                            pid,
                            db_ver,
                            "active_version_missing",
                            f"持久化激活版本目录缺失: v{db_ver}",
                        )
                        continue
                else:
                    disk_ver = str(meta.get("activeVersion") or "").strip()
                    preferred_ver = disk_ver
                    if disk_ver and not self._VERSION_RE.match(disk_ver):
                        raise ValueError(f"activeVersion 非法: {disk_ver!r}")
                    ver_dir = (
                        plugin_version_dir(self.plugins_dir, pid, disk_ver)
                        if disk_ver
                        else None
                    )
                    if ver_dir is not None and ver_dir.is_dir():
                        records_map = meta.get("installRecords")
                        has_ver_anchor = ACTIVE_VERSION_HMAC_FIELD in meta
                        multi_versions = isinstance(records_map, dict) and len(records_map) > 1
                        if has_ver_anchor or multi_versions:
                            if not verify_active_version_anchor(
                                self.install_record_key,
                                pid,
                                disk_ver,
                                meta.get(ACTIVE_VERSION_HMAC_FIELD),
                            ):
                                self._skip_local_package(
                                    pid,
                                    disk_ver,
                                    "active_version_hmac_invalid",
                                    "meta.json activeVersion HMAC 校验失败",
                                )
                                continue
            except Exception as exc:  # noqa: BLE001 - 单个坏 meta 只跳过它自己
                self._skip_local_package(
                    pid, preferred_ver, "invalid_local_package_meta", f"版本目录解析失败: {exc}"
                )
                continue
            if ver_dir is None or not ver_dir.is_dir():
                logger.warning("本地插件 %s 缺少激活版本目录，已跳过加载", pid)
                continue

            # 重启复验：共享卷可能在停机期间被改动，装载前重跑安装门禁；
            # 单个插件校验失败只跳过它自己，绝不让整个启动失败。
            try:
                active_record = self._verify_local_package_before_load(
                    pid, ver_dir, meta, trusted_pubkeys=trusted_pubkeys
                )
            except ServiceError as exc:
                logger.error(
                    "本地插件 %s@%s 重启复验未通过，已跳过装载（reason=%s）：%s",
                    pid,
                    preferred_ver,
                    exc.code,
                    exc.message,
                )
                self._record_event(
                    {
                        "event": "plugin.load.skipped",
                        "plugin": pid,
                        "version": preferred_ver,
                        "reason": exc.code,
                    }
                )
                self.runtime_overrides[pid] = True
                # 对外只给稳定 code：原始 reason / 异常细节只进日志与事件 reason。
                verify_error = "plugin_verify_failed"
                failed_market = self.market_state.setdefault(
                    pid,
                    {
                        "installed": True,
                        "enabled": False,
                        "pending": False,
                        "unsigned": bool(meta.get("signed") is not True),
                        "version": preferred_ver,
                        "latest": preferred_ver,
                        "uninstalled": False,
                    },
                )
                if not failed_market.get("uninstalled", False):
                    failed_market["installed"] = True
                    failed_market["enabled"] = False
                failed_market["status"] = "verify_failed"
                failed_market["statusLabel"] = f"校验未通过（{exc.code}）"
                failed_market["loadError"] = verify_error
                self.installed_packages[pid] = {
                    **meta,
                    "activeVersion": preferred_ver,
                    "enabled": False,
                    "status": "verify_failed",
                    "loadError": verify_error,
                }
                continue
            except Exception as exc:  # noqa: BLE001 - 任何意外都只跳过该插件
                logger.exception("本地插件 %s@%s 复验时出现未预期错误，已跳过", pid, preferred_ver)
                self._record_event(
                    {
                        "event": "plugin.load.skipped",
                        "plugin": pid,
                        "version": preferred_ver,
                        "reason": "verify_error",
                        "error": type(exc).__name__,
                    }
                )
                self.runtime_overrides[pid] = True
                unexpected = "plugin_verify_failed"
                failed_market = self.market_state.setdefault(
                    pid,
                    {
                        "installed": True,
                        "enabled": False,
                        "pending": False,
                        "unsigned": bool(meta.get("signed") is not True),
                        "version": preferred_ver,
                        "latest": preferred_ver,
                        "uninstalled": False,
                    },
                )
                if not failed_market.get("uninstalled", False):
                    failed_market["installed"] = True
                    failed_market["enabled"] = False
                failed_market["status"] = "verify_error"
                failed_market["statusLabel"] = "校验异常"
                failed_market["loadError"] = unexpected
                self.installed_packages[pid] = {
                    **meta,
                    "activeVersion": preferred_ver,
                    "enabled": False,
                    "status": "verify_error",
                    "loadError": unexpected,
                }
                continue

            # 停用 / 保留卸载的 T0 插件不 import 顶层代码（停用必须停止执行），
            # 仍通过 defer_entry=True 解析 manifest 保留诊断/市场视图，启用时才懒加载。
            should_defer_t0 = str(active_record.get("tier") or "") == "T0" and not self._is_local_package_enabled(
                pid, meta
            )
            try:
                with platform_tool_owner_scope(pid):
                    plugin_obj = self.loader.load_from_directory(
                        ver_dir,
                        asset_base_url=f"/api/v1/plugin-assets/{pid}/{preferred_ver}",
                        defer_entry=should_defer_t0,
                    )
            except Exception as exc:  # noqa: BLE001 - 单个坏插件不阻断启动
                logger.warning("加载本地插件 %s@%s 失败: %s", pid, preferred_ver, exc)
                self._record_event(
                    {
                        "event": "plugin.load.skipped",
                        "plugin": pid,
                        "version": preferred_ver,
                        "reason": "load_failed",
                        "error": type(exc).__name__,
                    }
                )
                self.installed_packages[pid] = {
                    **meta,
                    "activeVersion": preferred_ver,
                    "enabled": False,
                    "status": "load_failed",
                    "loadError": "plugin_load_failed",
                }
                self.runtime_overrides[pid] = True
                failed_market = self.market_state.setdefault(
                    pid,
                    {
                        "installed": True,
                        "enabled": False,
                        "pending": False,
                        "unsigned": not bool(active_record.get("signed", False)),
                        "version": preferred_ver,
                        "latest": preferred_ver,
                        "uninstalled": False,
                    },
                )
                failed_market["installed"] = True
                failed_market["enabled"] = False
                failed_market["status"] = "load_failed"
                failed_market["statusLabel"] = f"装载失败（{type(exc).__name__}）"
                continue
            if should_defer_t0:
                self._record_event(
                    {
                        "event": "plugin.load.deferred",
                        "plugin": pid,
                        "version": preferred_ver,
                        "reason": "plugin_disabled",
                    }
                )
            self.registry[pid] = plugin_obj
            disk_versions = [str(v) for v in meta.get("versions", []) if v]
            existing_snaps = [str(v) for v in self.market_snapshots.get(pid, []) if v]
            merged_snaps = list(dict.fromkeys([*disk_versions, *existing_snaps, preferred_ver]))
            self.market_snapshots[pid] = merged_snaps

            anchored_signed = bool(active_record.get("signed", False))
            resolved_enabled = self._is_local_package_enabled(pid, meta)
            is_bundled = pid in self.bundled_plugin_ids
            merged_meta = {
                **meta,
                "activeVersion": preferred_ver,
                "versions": merged_snaps,
                "enabled": resolved_enabled,
                "signed": anchored_signed,
                "bundled": is_bundled,
                "tier": str(active_record.get("tier") or ""),
                "distribution": str(active_record.get("distribution") or ""),
                "sha256": str(active_record.get("packageSha256") or ""),
                "keyId": str(active_record.get("keyId") or ""),
            }
            if not is_bundled:
                for stale_key in (
                    "bundledSource",
                    "bundledSourceKind",
                    "bundledFingerprint",
                ):
                    merged_meta.pop(stale_key, None)
            self.installed_packages[pid] = merged_meta

            if pid not in self.market_state:
                self.market_state[pid] = {
                    "installed": True,
                    "enabled": resolved_enabled,
                    "pending": False,
                    "unsigned": not anchored_signed,
                    "version": preferred_ver,
                    "latest": preferred_ver,
                    "uninstalled": False,
                }
            else:
                self.market_state[pid].setdefault("version", preferred_ver)
                self.market_state[pid].setdefault("latest", preferred_ver)
                self.market_state[pid]["unsigned"] = not anchored_signed
                if is_bundled:
                    self.market_state[pid]["uninstalled"] = False
                if not self.market_state[pid].get("uninstalled", False):
                    self.market_state[pid]["installed"] = True
                    self.market_state[pid]["version"] = preferred_ver
                    self.market_state[pid]["enabled"] = resolved_enabled

            st = self.market_state[pid]
            if not st.get("uninstalled", False):
                enabled_flag = bool(st.get("enabled", False))
                existing_patch = self.tenant_patches.get(pid)
                if existing_patch is None or not existing_patch.insert:
                    self._set_plugin_enabled_patch(pid, enabled_flag)
                if pid not in self.runtime_overrides:
                    self.runtime_overrides[pid] = not enabled_flag

    def _manifest_view(self, plugin_id: str) -> PluginManifest | None:
        """返回插件 manifest；未装载（不在 registry）的本地包返回 None。"""
        plugin_obj = self.registry.get(plugin_id)
        if plugin_obj is not None:
            return getattr(plugin_obj, "manifest", None)
        return None

    def _plugin_kind(self, plugin_id: str) -> str:
        """插件 kind：优先取已加载 manifest，未装载时回退 installed_packages 元数据。"""
        manifest = self._manifest_view(plugin_id)
        if manifest is not None:
            return str(getattr(manifest, "kind", "") or "")
        pkg = self.installed_packages.get(plugin_id)
        if isinstance(pkg, dict):
            return str(pkg.get("kind") or "")
        return ""

    def _plugin_or_disk_view(self, plugin_id: str) -> Any:
        """返回已加载插件对象；装载失败的本地包退化为仅含磁盘清单的视图（不执行代码）。

        卸载/诊断需要完整 manifest（数据处置、依赖重叠等），这里只解析 YAML 清单，
        不触发 entry import —— 装载失败的包同样能被卸载/诊断。
        """
        plugin_obj = self.registry.get(plugin_id)
        if plugin_obj is not None:
            return plugin_obj
        pkg = self.installed_packages.get(plugin_id)
        ver = str(pkg.get("activeVersion") or "").strip() if isinstance(pkg, dict) else ""
        if self.plugins_dir is not None and ver:
            try:
                ver_dir = plugin_version_dir(self.plugins_dir, plugin_id, ver)
                manifest_path = ver_dir / "wharttest.plugin.yaml"
                if not manifest_path.is_file():
                    manifest_path = ver_dir / "wharttest.plugin.yml"
                if manifest_path.is_file():
                    manifest_obj = self.loader.load_manifest_file(manifest_path)
                    return SimpleNamespace(id=plugin_id, manifest=manifest_obj)
            except Exception as exc:  # noqa: BLE001 - 磁盘清单损坏或不可读时降级为 409 plugin_not_loaded
                logger.warning("读取未装载插件 %s@%s 清单失败: %s", plugin_id, ver, exc)
        raise ServiceError(
            "plugin_not_loaded",
            f"插件 {plugin_id!r} 未装载（装载失败或包已不可读），且磁盘清单不可读",
            http_status=409,
        )

    def persist_state(self, *, only: str | None = None) -> None:
        if self.persistence.enabled:
            self._persist_snapshot_locked(only=only)

    def _note_persist_failure(self, only: str | None, exc: BaseException) -> None:
        """落盘最终失败：登记未落盘范围并告警（调用方仍在 _persist_thread_lock 内，之后原样上抛）。"""
        scope = _PERSIST_FULL_SCOPE if only is None else only
        failures = self._persist_unsaved.get(scope, 0) + 1
        self._persist_unsaved[scope] = failures
        if failures > 1:
            # PG 故障期间每个写请求都会走到这里：同一范围只留带次数的 warning，不刷 ERROR。
            logger.warning(
                "%s 状态仍未落盘（scope=%s，连续第 %d 次失败，error=%s）",
                _PERSIST_ALERT_CODE,
                scope,
                failures,
                type(exc).__name__,
            )
            return
        code = exc.code if isinstance(exc, ServiceError) else ""
        logger.error(
            "%s 状态落盘失败（scope=%s，error=%s%s）：这部分状态只留在内存，进程重启会丢失"
            "（审批重签等需用户重做）。修复数据库后下一次成功写入会自动补齐，期间请勿重启服务。",
            _PERSIST_ALERT_CODE,
            scope,
            type(exc).__name__,
            f"，code={code}" if code else "",
        )
        self._record_event(
            {
                "at": datetime.now().strftime("%H:%M:%S"),
                "event": _PERSIST_STATE_UNSAVED_EVENT,
                "scope": scope,
                "error": type(exc).__name__,
                "code": code,
            }
        )

    def _note_persist_saved(self, only: str | None) -> None:
        """一次成功写入：清掉它覆盖的未落盘范围（全量成功覆盖全部，命名空间成功只覆盖它自己）。"""
        if not self._persist_unsaved:
            return
        covered = list(self._persist_unsaved) if only is None else [only]
        recovered = [
            scope for scope in covered if self._persist_unsaved.pop(scope, None) is not None
        ]
        if not recovered:
            return
        logger.info(
            "%s 此前未落盘的状态已补齐（scope=%s）",
            _PERSIST_RECOVERY_CODE,
            ", ".join(sorted(recovered)),
        )
        self._record_event(
            {
                "at": datetime.now().strftime("%H:%M:%S"),
                "event": _PERSIST_STATE_SAVED_EVENT,
                "scopes": sorted(recovered),
            }
        )

    def _persist_snapshot_locked(self, *, only: str | None = None) -> None:
        """采集 + 写库在同一线程临界区内完成（WHTEST-995 / WHTEST-998）。

        线程锁保证任意两条落盘路径（异步入口的工作线程、同步入口的调用线程）之间
        `采集 → 写库 → 提交` 不交错：`ON CONFLICT` 按最后提交者获胜，旧快照晚提交
        会覆盖新快照，`only="audit"` 与全量快照交错时刚记录的审计事件也会被回滚。

        采集在工作线程执行期间，事件循环可能正在并发改动 L1 容器：只有 pickle 撞上
        `… changed size during iteration` 一类竞态 RuntimeError 才短暂退避后重采（WHTEST-1158），
        仍失败则抛给调用方按「落盘失败不伤主流程」降级；其余异常一次即抛。最终失败在这里
        按未落盘范围告警（WHTEST-1167），下一次覆盖该范围的成功写入会补齐并清账。
        """
        with self._persist_thread_lock:
            for attempt in range(1, _SNAPSHOT_PERSIST_MAX_ATTEMPTS + 1):
                try:
                    self.persistence.save_from_runtime(self, only=only)
                except Exception as exc:  # noqa: BLE001 - 只登记告警后原样上抛，是否降级由调用方决定
                    retryable = (
                        _is_snapshot_iteration_race(exc)
                        and attempt < _SNAPSHOT_PERSIST_MAX_ATTEMPTS
                    )
                    if not retryable:
                        self._note_persist_failure(only, exc)
                        raise
                    logger.warning(
                        "状态落盘撞上并发改动（第 %d/%d 次，%s），短暂退避后重采",
                        attempt,
                        _SNAPSHOT_PERSIST_MAX_ATTEMPTS,
                        type(exc).__name__,
                    )
                    time.sleep(_SNAPSHOT_PERSIST_RETRY_BACKOFF_SECONDS[attempt - 1])
                    continue
                self._note_persist_saved(only)
                return

    async def persist_state_async(self, *, only: str | None = None) -> None:
        """Capture and persist runtime state to PostgreSQL off the event loop, under `self.lock`.

        采集与写库必须在同一临界区内串行（WHTEST-995），且整个临界区都在工作线程执行
        （WHTEST-998）：整份 L1 快照的 pickle 与 list_users 不得在事件循环线程上同步
        执行，否则每个写请求都会阻塞事件循环数十至数百毫秒。线程锁同时保证与同步入口
        `persist_state` 交错时提交顺序仍与采集顺序一致。

        `only` narrows the write to one snapshot namespace
        (see `DatabasePersistenceManager.save_from_runtime`).
        """
        if not self.persistence.enabled:
            return
        async with self.lock:
            await asyncio.to_thread(self._persist_snapshot_locked, only=only)

    @property
    def role(self) -> str:
        return self.core.identity.current_role

    @role.setter
    def role(self, value: str) -> None:
        self.core.identity.set_role(value)

    def allowed(self, permission: str | None) -> bool:
        return self.core.identity.allowed(permission)

    def _record_event(self, event: dict[str, Any]) -> None:
        self.events.append(event)
        self.events = self.events[-120:]

    def build_license_context(self, plugin_id: str) -> LicenseContext:
        return LicenseContext(
            tenant_id=self.core.identity.current_tenant_id,
            user_id=self.core.identity.current_user_id,
            deployment_fingerprint=self.deployment_fingerprint,
            license_blob=self.default_lic_blob,
        )

    def get_profile(self, name: str | None = None) -> Profile:
        target = name or self.profile_name
        path = PACK_FILES.get(target)
        if not path or not path.exists():
            raise ServiceError("profile_not_found", f"Unknown solution pack: {target!r}", http_status=404)
        return load_profile(path)

    async def _ensure_host_consistent_locked(self) -> None:
        """Self-heal host state under `self.lock` if a previous reload aborted mid-flight."""
        if self._reload_incomplete:
            await self.reload()

    async def reload(self) -> None:
        self._reloading = True
        try:
            self._reload_incomplete = True
            profile = self.get_profile(self.profile_name)
            t_patches = tuple(self.tenant_patches.values())
            active_pid = self.effective_project_id()
            p_patches = tuple(
                patch
                for (proj_id, _), patch in self.project_patches.items()
                if proj_id == active_pid
            )
            r_patches = tuple(
                Patch(id=pid, disabled=disabled, layer="runtime_override")
                for pid, disabled in self.runtime_overrides.items()
            )

            if self.host is None:
                self.host = Host(
                    self.registry,
                    entitlements=OpenPlatformEntitlement(),
                    event_sink=self._record_event,
                    license_context_factory=self.build_license_context,
                )
                # 平台 MCP 工具注册表订阅内核的 mcp.tool 贡献点：内核只做贡献点广播，
                # 具体的工具注册逻辑收敛到 AI 层（避免 kernel 反向依赖 wharttest_ai）。
                bind_platform_tool_contributions(self.host)
            # Provide T1 supervisor in host services so T1 plugins can use it
            self.host.services["t1.supervisor"] = self.supervisor
            self.host.service_owners["t1.supervisor"] = "wharttest.kernel"

            # 增量重载：只停用 / 激活真正变化的插件，未受影响的 T1 worker 保持存活。
            await self.host.reconcile(
                profile,
                r_patches,
                tenant_patches=t_patches,
                project_patches=p_patches,
            )
            def _plugin_tool_host_scope() -> dict[str, Any]:
                # 与 _resolve_domain_project_context 同源解析优先级：
                # 本轮对话钉住项目 > 外部 MCP 会话绑定的工作区项目 > Web UI 当前有效项目。
                # 绑定项目已被删除或无权访问时标记 projectMissing=True 并置空 projectId，
                # 由 plugin_tool_project_access_allowed fail-closed 404，绝不静默漂移到 Web 当前项目。
                uid = self.core.identity.current_user_id or "u-admin"
                pinned_pid = current_chat_turn_project_id() or current_mcp_session_project_id()
                project_missing = False
                if pinned_pid:
                    try:
                        project_id = self.core.identity.get_project(pinned_pid).id
                    except ServiceError:
                        project_id = ""
                        project_missing = True
                else:
                    project_id = self.effective_project_id() or ""
                scope: dict[str, Any] = {
                    "tenantId": self.core.identity.current_tenant_id or "t-1",
                    "projectId": project_id,
                    "userId": uid,
                    "userDisplayName": self.core.identity.current_display_name or uid,
                }
                if project_missing:
                    scope["projectMissing"] = True
                return scope

            register_active_plugin_ai_tools(
                self.host,
                # A model tool call reaches the worker without the HTTP gate: the host answers the
                # same permission question here, for the identity of whoever is calling.
                action_authorizer=self.plugin_tool_action_allowed,
                tenant_resolver=lambda: self.core.identity.current_tenant_id,
                host_context_resolver=_plugin_tool_host_scope,
                # aiTool 调用不经 dispatch（WHTEST-2289）：页面动作由 dispatch_plugin_http 注入
                # 项目出网白名单与按 environmentId 解析的项目环境，模型工具调用在这里按同一
                # 口径富化 `_host`——任务回合 / 桥回合 / 平台对话 / MCP 里的自测才有与页面
                # 一致的执行前提（run_cases 否则会「环境不存在」且每条请求被守卫全拒）。
                host_scope_enricher=lambda plugin_id, scope, body: enrich_plugin_ai_tool_host_scope(
                    self, plugin_id, scope, body
                ),
                # provider: host 的清单工具（写核心主数据、T1 worker 无回写通道）落到宿主实现：
                # 同一道权限门，写路径在 plugin_ai_host_tools（与项目配置页面写路由同源）。
                host_action_invoker=lambda plugin_id, action, payload, host_scope: invoke_host_plugin_action(
                    self, plugin_id, action, payload, host_scope
                ),
                project_access_authorizer=self.plugin_tool_project_access_allowed,
                post_invoke_hook=lambda plugin_id, action, result, host_scope: self._on_plugin_ai_tool_result(
                    plugin_id, action, result, host_scope
                ),
            )
            active_ids = {
                entry.id
                for entry in (self.host.entries if self.host else [])
                if entry.state == "active"
            }
            # 已不再活跃的插件若仍残留 worker（异常 / 回滚路径），这里兜底回收。
            for orphan_pid in [
                pid for pid in list(self.supervisor.clients) if pid not in active_ids
            ]:
                try:
                    await self.supervisor.stop_plugin(orphan_pid)
                except Exception as exc:  # noqa: BLE001 - 兜底回收失败不能阻断启停事务
                    logger.warning("回收孤立 T1 worker 失败（已忽略）%s: %s", orphan_pid, exc)
            reconcile_platform_tools(active_ids, drop_unowned=self._has_reloaded_once)
            self._has_reloaded_once = True
            self._reload_generation += 1
            self._reload_incomplete = False
            # 启停 / 卸载插件的接口马上要返回：通知策略、规则编辑器、个人设置读的事件目录在这里就对齐到最终态，
            # 不等轮询节拍（那还要再等两拍注销宽限）。
            self.plugin_notifications.align_after_reload()
            await self.core.outbox.dispatch_pending()
            self._record_event(
                {
                    "at": datetime.now().strftime("%H:%M:%S"),
                    "event": "runtime.reload",
                    "profile": profile.name,
                    "overrides": len(self.runtime_overrides),
                }
            )
        finally:
            self._reloading = False

    async def start(self) -> None:
        await self.reload()
        # 记忆严格按用户隔离（WHTEST-943）：历史「项目共享记忆」先迁回作者个人名下（WHTEST-1059，
        # 内容不丢、同名冲突保留作者已有个人版本），无法归属作者的残余行再清理；幂等；失败只告警、下次启动重试。
        try:
            migrated = await self.core.agent_memory.migrate_project_scope_to_authors_async()
            if migrated:
                logger.info(
                    "已把 %d 条历史项目共享记忆迁回作者个人名下（记忆改为严格按用户隔离）", migrated
                )
            purged = await self.core.agent_memory.purge_non_user_scope_async()
            if purged:
                logger.warning(
                    "已清理 %d 条无法归属作者（created_by 为空）的历史非本人作用域记忆", purged
                )
        except Exception as exc:  # noqa: BLE001 - 历史数据迁移/清理失败不得阻断启动
            logger.warning("历史项目共享记忆迁移/清理失败（下次启动重试）：%s", type(exc).__name__)
        # 后台投递 worker：认领 pending 的邮件 / Webhook 投递并按退避重试（幂等，可重复调用）。
        await self.core.notifications.start()
        # 插件事件轮询：在通知服务就绪之后启动（事件过闸后要交给它分发）。
        await self.plugin_notifications.start()
        # 后台定时同步 models.dev 模型元数据目录（纯推荐值缓存，不阻塞启动、离线自动降级）。
        await self.model_catalog.start()
        # 平台 MCP OAuth：启动时清一次过期授权码（历史存量），失败只告警。
        await self.core.mcp_oauth.start()
        # 外部 MCP 会话工作区绑定：启动时清一次过期行，失败只告警。
        await self.core.mcp_workspaces.start()
        # 后台主动唤醒定时调度器（Cron 轮询；显式内存测试模式默认不启循环，可由 poll_once 确定性驱动）。
        await self.proactive_runner.start()

    async def schedule_plugin_setup_async(
        self,
        plugin_id: str,
        *,
        actor: str = "u-admin",
        force: bool = False,
    ) -> dict[str, Any]:
        pid = self.resolve_plugin_id(plugin_id)
        return await self.dep_provisioner.schedule(self, pid, actor=actor, force=force)  # type: ignore[arg-type]

    async def get_plugin_setup_status_async(self, plugin_id: str) -> dict[str, Any]:
        pid = self.resolve_plugin_id(plugin_id)
        return await self.dep_provisioner.get_status_with_probe(self, pid)  # type: ignore[arg-type]

    async def stop(self) -> None:
        try:
            # 插件事件轮询必须先停：它要调 worker，而下面马上会关掉全部 worker。
            try:
                await self.plugin_notifications.stop()
            except Exception as exc:  # noqa: BLE001 - 停机路径上的收尾失败只告警
                logger.warning("插件事件轮询停机失败（已忽略）：%s", exc)
            await self.proactive_runner.stop()
            await self.model_catalog.stop()
            await self.dep_provisioner.cancel_all()
            pending_titles = list(self._title_summary_tasks.values())
            self._title_summary_tasks.clear()
            pending_mem = list(getattr(self, "_memory_bg_tasks", ()) or ())
            if hasattr(self, "_memory_bg_tasks") and isinstance(self._memory_bg_tasks, set):
                self._memory_bg_tasks.clear()
            for task in (*pending_titles, *pending_mem):
                task.cancel()
            if pending_titles or pending_mem:
                await asyncio.gather(*pending_titles, *pending_mem, return_exceptions=True)
            await self.agent_runner.close_all()
            await self.node_gateway.close_all()
            if self.host:
                await self.host.stop()
                self.host = None
            reconcile_platform_tools(set(), drop_unowned=True)
            await self.supervisor.stop_all()
        finally:
            # 先补写操作日志缓冲（同步、毫秒级）：通知 worker 的停机排空最多 35 秒，审计日志的
            # 补写不能排在它后面——容器 grace period 到点被 SIGKILL 时，这批审计记录就丢了。
            self.core.oplogs.close()
            self.core.llm_logs.close()
            self.core.data_store.close()
            self.core.mcp_oauth.close()
            self.core.identity.close_api_key_store()
            self.plugin_runtime_env.close()
            self.plugin_studio.close()
            self.plugin_nav_store.close()
            if self._temp_plugins_dir is not None and self._temp_plugins_dir.exists():
                shutil.rmtree(self._temp_plugins_dir, ignore_errors=True)
            try:
                # 通知 worker 的收尾单独兜底：上面任何一步抛错或被取消，它都必须走完自己的停机流程
                # （让进行中的那一条发完或放回队列、把去重计数落库），否则那条投递会卡在「发送中」，
                # 重启后被僵尸巡检重复发送。
                await self.core.notifications.stop()
            except Exception as exc:  # noqa: BLE001 - 停机路径上的收尾失败只告警
                logger.warning("通知服务停机收尾失败（已忽略）：%s", exc)
            finally:
                # 通知缓冲同理：补写投递记录并释放常驻连接（失败只告警，绝不抛错）。
                self.core.notifications.close()

    def _configured_log_retention_days(self) -> int | None:
        """「审计日志保留」对操作日志生效：安全 · 操作日志是平台里唯一带自动留存清理的日志表。"""
        try:
            return self.core.identity.get_system_config().audit_retention_days
        except Exception:  # noqa: BLE001 - 读不到配置时按默认留存
            return None

    def explain(self, pack_name: str | None = None) -> dict[str, Any]:
        profile = self.get_profile(pack_name or self.profile_name)
        t_patches = tuple(self.tenant_patches.values())
        active_pid = self.effective_project_id()
        p_patches = tuple(
            patch
            for (proj_id, _), patch in self.project_patches.items()
            if proj_id == active_pid
        )
        r_patches = tuple(
            Patch(id=pid, disabled=disabled, layer="runtime_override")
            for pid, disabled in self.runtime_overrides.items()
        )
        return explain_composition(
            profile,
            r_patches,
            tenant_patches=t_patches,
            project_patches=p_patches,
        )
