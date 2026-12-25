"""AI Plugin Builder draft workspace, manifest/T1 validator, zip packager, and exporter.

Security & persistence invariants:
- Draft metadata persists directly to PostgreSQL table `plugin_builder_drafts` (never enters
  `pickle` snapshots; fail-closed `503` when PG is configured and unreachable; memory-only
  only when `_dsn is None`). All PG queries use `?` placeholders for `PostgresWireConnection`.
- Draft files live strictly under `<storage>/plugin-drafts/<draftId>/` with path-jail checks
  (no absolute paths, no `..`, no symlinks, bounded file count and total byte caps).
- AI-generated plugins are strictly limited to `tier in ("T1", "T2")` and `data.class == "none"`;
  `tier == "T0"` is always rejected.
- T1 smoke tests spawn an ephemeral `T1Supervisor` worker inside `plugin-venv` with the minimal
  environment allowlist and always terminate the worker in `finally`.
"""

from __future__ import annotations

import ast
import asyncio
import base64
import hashlib
import hmac
import io
import json
import logging
import re
import shutil
import tempfile
import threading
import time
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import uuid4

import yaml
from pydantic import ValidationError
from wharttest_contracts import (
    PluginManifest,
    ServiceError,
    load_permission_registry,
    validate_export_permissions_against_registry,
)
from wharttest_kernel import KernelError, T1Supervisor
from wharttest_services.oplogs import CoreOperationLogService
from wharttest_services.pg_driver import PostgresWireConnection

from .plugin_bridge_routes import is_t2_bridge_method_allowed
from .plugin_draft_sandbox import (
    evaluate_draft_trust_policy,
    prepare_t1_smoke_sandbox,
    resolve_draft_t1_python_target,
)
from .plugin_packages import (
    ALLOWED_STATIC_ASSET_EXTS,
    PLUGIN_ID_RE,
    _NoAliasSafeLoader,
    load_local_package_meta,
    plugin_version_dir,
)

if TYPE_CHECKING:
    from .runtime import PlatformRuntime

logger = logging.getLogger("wharttest_server.plugin_studio")

DRAFTS_TABLE = "plugin_builder_drafts"
MAX_DRAFT_FILES = 40
MAX_DRAFT_FILE_BYTES = 256 * 1024
MAX_DRAFT_TOTAL_BYTES = 2 * 1024 * 1024
MAX_READ_PREVIEW_CHARS = 32 * 1024
DRAFT_ASSET_TTL_SECONDS = 20 * 60
T1_SMOKE_TIMEOUT_SECONDS = 8.0

_PG_RETRY_BACKOFF_SECONDS = 30.0
_PG_CONNECT_TIMEOUT = 3.0
_PG_STATEMENT_TIMEOUT_MS = 5000

_DRAFT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{3,47}\Z")
_PATCH_VER_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)(.*)\Z")
_is_infra_error = CoreOperationLogService._is_infra_error

HOST_SLOTS_GUIDE: tuple[tuple[str, str], ...] = (
    # 平台层槽位（client.scope: platform，安装启用后直接出现在平台层）
    (
        "nav.item",
        "平台层侧栏导航条目（支持 placement: standalone 独立一级菜单，或 placement: group + groupKey 归入 system/ai/permissions/plugins 等任意平台分组）",
    ),
    ("page.route", "平台层独立插件页面（搭配 nav.item 使用）"),
    ("dashboard.card", "平台层仪表盘扩展卡片位（/dashboard）"),
    ("page.tab", "平台层页面标签页扩展位（可通过 data.page 指定 projects/chat/plugin-market/notifications/nodes）"),
    (
        "settings.section",
        "平台层设置页扩展区块（可通过 data.scope 指定 users/orgs/roles/models/mcp/skills/approvals/quickchat/sops/appearance/storage/security-oplogs/security-llmlogs）",
    ),
    (
        "chat.composer.status",
        "对话输入框上方状态栏扩展位（在完整对话页与快捷对话输入框正上方挂载；支持声明式状态条、statusAction 实时轮询状态或 renderMode: iframe 紧凑组件，可用 data.surface 限定 chat/quickchat）",
    ),
    (
        "chat.composer.action",
        "对话输入框工具栏动作扩展位（在完整对话页与快捷对话输入框底部操作列挂载，支持 voice-input / toggle / action / navigate 动作与可选 data.surface 限定 chat/quickchat）",
    ),
    # 项目层槽位（client.scope: project，在创建/编辑项目时勾选启用后，进入该项目层显示）
    (
        "project.nav.item",
        "项目层侧栏导航条目（默认独立一级菜单；也可设 placement: group + groupKey 归入 project-config/project-plugins/project-overview）",
    ),
    ("project.page.route", "项目层独立插件页面（宿主自动挂载到 /app/projects/:projectId/p/<slug>，经 ProjectGate 门控）"),
    # project.overview.card 已下线（概览改由基座绘制图表卡，插件经清单 overview.metrics 供数）。
    ("project.page.tab", "项目层模块页标签页扩展位（可通过 data.page 指定 project-overview/project-versions/project-repos/project-secrets）"),
    ("project.config.section", "项目配置模块扩展区块（可通过 data.scope 指定 versions/repos/secrets）"),
)


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _short(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}"[:300]


def _json_rows(conn: Any, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    rows = conn.execute(f"SELECT row_to_json(x) AS payload FROM ({sql}) x", params)
    out: list[dict[str, Any]] = []
    for item in rows:
        try:
            payload = json.loads(item["payload"])
        except (ValueError, TypeError, KeyError):
            continue
        if isinstance(payload, dict):
            out.append(payload)
    return out


def _validate_draft_id(raw: str) -> str:
    clean = str(raw or "").strip().lower()
    if not clean or not _DRAFT_ID_RE.match(clean):
        raise ServiceError("invalid_draft_id", f"非法草稿 ID：{raw!r}", http_status=400)
    return clean


def _safe_rel_path(raw: str) -> str:
    if not isinstance(raw, str):
        raise ServiceError("invalid_draft_path", "文件路径必须是字符串。", http_status=400)
    text = raw.strip().replace("\\", "/")
    if not text or len(text) > 160 or "\x00" in text:
        raise ServiceError("invalid_draft_path", f"非法草稿文件路径：{raw!r}", http_status=400)
    if text.startswith("/") or (len(text) >= 2 and text[1] == ":"):
        raise ServiceError("invalid_draft_path", f"草稿文件禁止使用绝对路径：{raw!r}", http_status=400)
    parts = [p for p in text.split("/") if p]
    if not parts or any(p in (".", "..") for p in parts):
        raise ServiceError("invalid_draft_path", f"草稿文件路径禁止穿越：{raw!r}", http_status=400)
    if any(p.startswith(".") for p in parts):
        raise ServiceError("invalid_draft_path", f"草稿文件禁止写入隐藏目录或文件：{raw!r}", http_status=400)
    return "/".join(parts)


def _bump_patch_version(version: str) -> str:
    match = _PATCH_VER_RE.match(version.strip())
    if not match:
        return "0.1.1"
    major, minor, patch, suffix = match.groups()
    return f"{major}.{minor}.{int(patch) + 1}{suffix}"


def _semver_sort_key(version: str) -> tuple[int, int, int, int, str]:
    match = _PATCH_VER_RE.match(str(version or "").strip())
    if not match:
        return (0, 0, 0, 0, str(version or ""))
    major, minor, patch, suffix = match.groups()
    return (int(major), int(minor), int(patch), 1 if not suffix else 0, suffix)


_DETECTED_BRIDGE_METHODS: tuple[str, ...] = (
    "plugin.store.get",
    "plugin.store.list",
    "plugin.store.put",
    "plugin.store.delete",
    "plugin.invoke",
    "host.notify",
    "host.ai.complete",
    "host.download",
    "host.plugin.call",
    "host.plugin.listAvailable",
    "host.project.changeset",
    "host.project.changeDoc",
    "host.project.environments",
)

# WHTEST-1514：内联脚本静态检测——平台给插件 HTML 下发 script-src 'self' 的 CSP，
# 内联 <script> 与 onclick 等内联事件属性安装后必被浏览器拦截（草稿预览沙箱放行内联，
# 预览正常、装上就废），所以在草稿校验期 fail-closed。
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_INLINE_SCRIPT_TAG_RE = re.compile(r"<script\b(?![^>]*\bsrc\s*=)[^>]*>", re.IGNORECASE)
_INLINE_EVENT_ATTR_RE = re.compile(r"<[a-zA-Z][^>]*?\son[a-zA-Z]+\s*=", re.IGNORECASE)


def _extract_mounts(manifest: PluginManifest) -> dict[str, Any]:
    pages: list[dict[str, Any]] = []
    slots: list[dict[str, Any]] = []
    if manifest.client:
        for slot_spec in manifest.client.slots:
            entry = {
                "slot": slot_spec.slot,
                "id": slot_spec.id,
                "label": slot_spec.label or slot_spec.id,
                "path": slot_spec.path or "",
                "contract": slot_spec.contract,
            }
            if slot_spec.slot in ("page.route", "project.page.route"):
                pages.append(entry)
            elif slot_spec.slot not in ("nav.item", "project.nav.item"):
                slots.append(entry)
    ai_tools = [
        {
            "name": tool.name,
            "action": tool.action,
            "mode": tool.mode,
            "description": tool.description,
        }
        for tool in manifest.ai_tools
    ]
    return {"pages": pages, "slots": slots, "aiTools": ai_tools}


def build_plugin_contract_guide() -> dict[str, Any]:
    """Return authoritative, minimal working templates for AI Plugin Builder."""
    from wharttest_services import available_nav_groups

    return {
        "rules": [
            "仅允许生成 tier: 'T2'（纯前端沙箱 iframe）或 tier: 'T1'（Python JSON-RPC 2.0 子进程 + 可选 T2 iframe）插件，严禁 T0。",
            "插件 id 必须符合正则 ^[a-z0-9][a-z0-9-]*(\\.[a-z0-9][a-z0-9-]+)+$（如 custom.json-tools，禁止下划线）。",
            "distribution 必须为 'source'，data.class 必须为 'none'。",
            "必须明确插件所属层级 client.scope：'project' 表示项目级插件（业务模块如需求/用例/测试计划/缺陷等，在新建/编辑项目勾选后出现在项目层侧栏，使用 project.nav.item + project.page.route）；'platform' 表示平台级插件（全局工具/系统增强，安装后直接出现在平台层侧栏，使用 nav.item + page.route）。",
            "菜单位置由 client.placement 控制（安装后管理员也可在插件市场随时修改）：mode='standalone' 为独立一级菜单；mode='group' + groupKey 归入指定分组子菜单（平台层如 system/ai/permissions/plugins，项目层如 project-config/project-plugins/project-overview）。",
            "T2 前端页面运行在 sandbox='allow-scripts'（无 allow-same-origin），必须自包含 HTML/CSS/JS（不依赖外网 CDN），通过 MessageChannel v2 与宿主通信；任何桥接调用（plugin.store.* / plugin.invoke / host.notify / host.ai.complete）均强制校验 X-Wharttest-T2-Bridge 令牌且必须在 client.apiAllowlist 中声明精确方法名或对应作用域（store:read|write、host:write、ai:write）；使用 plugin.store.* 还须声明 capabilities: [data:store:custom]。草稿实时预览阶段支持 host.context、plugin.store.*（隔离于 draft:<draftId>）、host.notify 与 host.ai.complete；plugin.invoke 依赖已安装启用的常驻 T1 worker，仅在正式安装并启用后可用（草稿期请用 validate 的 smokeAction 测试后端逻辑）。",
            "CSP 红线（WHTEST-1514）：插件 HTML 由 script-src 'self' 的 CSP 下发——严禁内联 <script>...</script> 块与 onclick= 等内联事件属性（草稿预览沙箱放行内联，安装到平台后被 CSP 拦截，按钮全部无效）；JS 一律拆成独立 .js 文件经 <script src=\"app.js\" defer></script> 外链引入，事件用 addEventListener 绑定；下方 t2BridgeSnippetJs 的桥接初始化代码同样要放进外链 js 文件，入口 HTML 只保留 HTML 骨架（骨架见 t2HtmlSkeletonHtml）。草稿校验会静态扫描内联脚本与内联事件属性，命中即校验失败。",
            "整页插件路由（page.route / project.page.route）由插件代码完全接管 100%×100% 页面画布（宿主不渲染额外页头或外层留白），请自行铺满全宽全高（如 html, body { margin: 0; width: 100%; height: 100%; }）、复用宿主注入的主题 CSS 变量并自行控制页头、布局与滚动，避免窄居中容器留出大块空白。",
            "T1 Python worker 通过 stdin/stdout 行分隔 JSON-RPC 2.0 通信，必须响应 hello / health / invoke / shutdown 四个方法，并在 plugin-venv 中运行。",
            "跨插件互操作（docs/PLUGIN-INTEROP-CONTRACT.md）：禁止使用 data:store:shared 或直调其他插件的 /api/v1/x/* 绕过网关；消费方开发联动前先调用 wharttest__plugin_list_exports 查阅已暴露接口与 Schema，声明 optionalConsumes（推荐优雅降级）或 consumes，并在 client.apiAllowlist 精确列出 host.plugin.listAvailable 与 host.plugin.call（不受 host:read / host:write 覆盖；草稿预览期默认返回 outputSchema Mock 且禁写）；提供方（仅限 tier: T1）在顶层声明 exports（含 kind、mode、permission、scope、中英双语标题/描述与 inputSchema/outputSchema，data+write 禁止；scope='project' 配 project.view/plugin.data.write（插件承载业务数据的写点，勿用项目管理的 project.write），scope='platform' 不可使用 project.* 权限而应使用平台级非废弃权限如 system.config.view）并同步在 entry.actionPermissions 声明对应 action 的权限基线且不得降权。",
            "写完草稿后必须调用 wharttest__plugin_draft_validate_and_test 完成清单校验与隔离沙箱冒烟测试（默认需用户审批确认），让用户在内联预览卡查看实时效果后再确认安装。",
        ],
        "hostSlots": [{"slot": s, "description": d} for s, d in HOST_SLOTS_GUIDE],
        "availableNavGroups": available_nav_groups(),
        "t2BridgeMethods": [
            "host.context (读取主题 mode/language/project/tenant/user；草稿预览与安装后均可用)",
            "plugin.store.get / plugin.store.list / plugin.store.put / plugin.store.delete (隔离 PG KV 存储；草稿预览写入 draft:<draftId> 独立作用域，安装后均可用)",
            "host.notify (发送站内信通知: {title, body, level}；草稿预览与安装后均可用)",
            "host.ai.complete (调用平台默认大模型: {prompt, systemPrompt?, maxTokens?}；草稿预览与安装后均可用)",
            "plugin.invoke (调用自身常驻 T1 worker action: {action, method: 'POST', payload}；仅在插件正式安装并启用后可用，草稿预览阶段调用会返回未安装提示)",
            "host.plugin.listAvailable (探测本插件在清单 consumes / optionalConsumes 中声明的跨插件开放接口当前可用状态；必须在 apiAllowlist 精确声明)",
            "host.plugin.call (经宿主网关调用其他插件声明的开放接口: {pluginId, export, payload}；必须在 apiAllowlist 精确声明；草稿预览默认返回 outputSchema 生成的 Mock 数据，禁止调用写接口)",
        ],
        "manifestExampleYaml": (
            "manifestVersion: 1\n"
            "id: custom.hello-tool\n"
            "name: 示例效率工具\n"
            "version: 0.1.0\n"
            "kind: module\n"
            "tier: T1\n"
            "distribution: source\n"
            "description: 演示平台层 T1 后端 + T2 页面 + AI 工具的最小插件\n"
            "source:\n"
            "  repo: local://plugin-builder\n"
            "  ref: draft\n"
            "  checksum: sha256:0000000000000000000000000000000000000000000000000000000000000000\n"
            "entry:\n"
            "  transport: jsonrpc\n"
            "  command: [python, worker.py]\n"
            "  actionPermissions:\n"
            "    text.format: system.config.view\n"
            "capabilities:\n"
            "  - data:store:custom\n"
            "data:\n"
            "  class: none\n"
            "client:\n"
            "  runtime: iframe\n"
            "  entry: ui/index.html\n"
            "  scope: platform\n"
            "  placement:\n"
            "    mode: group\n"
            "    groupKey: plugins\n"
            "  apiAllowlist:\n"
            "    - host.context\n"
            "    - plugin.invoke\n"
            "    - plugin.store.get\n"
            "    - plugin.store.put\n"
            "    - plugin.store.list\n"
            "    - plugin.store.delete\n"
            "    - host.notify\n"
            "    - host.ai.complete\n"
            "  slots:\n"
            "    - slot: nav.item\n"
            "      id: custom.hello-tool.nav\n"
            "      label: 示例工具\n"
            "      order: 60\n"
            "      contract: nav.item@1\n"
            "      path: /custom-hello-tool\n"
            "    - slot: page.route\n"
            "      id: custom.hello-tool.page\n"
            "      label: 示例工具\n"
            "      order: 60\n"
            "      contract: page.route@1\n"
            "      path: /custom-hello-tool\n"
            "exports:\n"
            "  - name: text.format@1\n"
            "    kind: data\n"
            "    mode: read\n"
            "    title: 格式化文本\n"
            "    titleEn: Format Text\n"
            "    description: 统计文本长度并返回大写结果\n"
            "    descriptionEn: Count text length and return upper-cased result\n"
            "    action: text.format\n"
            "    permission: system.config.view\n"
            "    scope: platform\n"
            "    inputSchema:\n"
            "      type: object\n"
            "      required: [text]\n"
            "      properties:\n"
            "        text: { type: string, minLength: 1 }\n"
            "    outputSchema:\n"
            "      type: object\n"
            "      required: [length, upper]\n"
            "      properties:\n"
            "        length: { type: integer }\n"
            "        upper: { type: string }\n"
            "aiTools:\n"
            "  - name: format_text\n"
            "    description: 格式化或统计输入文本\n"
            "    action: text.format\n"
            "    mode: read\n"
            "    inputSchema:\n"
            "      type: object\n"
            "      properties:\n"
            "        text:\n"
            "          type: string\n"
            "      required: [text]\n"
        ),
        "projectManifestExampleYaml": (
            "manifestVersion: 1\n"
            "id: custom.case-manager\n"
            "name: 用例管理\n"
            "version: 0.1.0\n"
            "kind: module\n"
            "tier: T2\n"
            "distribution: source\n"
            "description: 演示项目层业务模块插件与跨插件可选消费（创建/编辑项目勾选后出现在项目侧栏一级菜单）\n"
            "source:\n"
            "  repo: local://plugin-builder\n"
            "  ref: draft\n"
            "  checksum: sha256:0000000000000000000000000000000000000000000000000000000000000000\n"
            "capabilities:\n"
            "  - data:store:custom\n"
            "data:\n"
            "  class: none\n"
            "client:\n"
            "  runtime: iframe\n"
            "  entry: ui/index.html\n"
            "  scope: project\n"
            "  placement:\n"
            "    mode: standalone\n"
            "  apiAllowlist:\n"
            "    - host.context\n"
            "    - plugin.store.get\n"
            "    - plugin.store.put\n"
            "    - plugin.store.list\n"
            "    - plugin.store.delete\n"
            "    - host.plugin.listAvailable\n"
            "    - host.plugin.call\n"
            "  slots:\n"
            "    - slot: project.nav.item\n"
            "      id: custom.case-manager.nav\n"
            "      label: 用例管理\n"
            "      order: 30\n"
            "      contract: project.nav.item@1\n"
            "      path: /case-manager\n"
            "    - slot: project.page.route\n"
            "      id: custom.case-manager.page\n"
            "      label: 用例管理\n"
            "      order: 30\n"
            "      contract: project.page.route@1\n"
            "      path: /case-manager\n"
            "optionalConsumes:\n"
            "  - pluginId: com.wharttest.requirements\n"
            "    export: requirements.list@1\n"
            "    mode: read\n"
            "    reason: 从需求管理插件读取需求列表以辅助生成用例\n"
            "    reasonEn: Read requirements from the Requirements plugin to generate test cases\n"
        ),
        "t1WorkerExamplePy": (
            "import json, sys\n\n"
            "def handle(method, params):\n"
            "    if method == 'hello':\n"
            "        return {'status': 'accept', 'pluginVersion': '0.1.0'}\n"
            "    if method == 'health':\n"
            "        return {'status': 'ok'}\n"
            "    if method == 'invoke':\n"
            "        action = params.get('action', '')\n"
            "        payload = params.get('payload') or {}\n"
            "        if action == 'text.format':\n"
            "            text = str(payload.get('text', ''))\n"
            "            return {'length': len(text), 'upper': text.upper()}\n"
            "        return {'echo': payload, 'action': action}\n"
            "    return {'ok': True}\n\n"
            "for line in sys.stdin:\n"
            "    line = line.strip()\n"
            "    if not line:\n"
            "        continue\n"
            "    req = json.loads(line)\n"
            "    rid = req.get('id')\n"
            "    method = req.get('method')\n"
            "    try:\n"
            "        res = handle(method, req.get('params') or {})\n"
            "        print(json.dumps({'jsonrpc': '2.0', 'id': rid, 'result': res}, ensure_ascii=False), flush=True)\n"
            "    except Exception as exc:\n"
            "        print(json.dumps({'jsonrpc': '2.0', 'id': rid, 'error': {'code': -32000, 'message': str(exc)}}, ensure_ascii=False), flush=True)\n"
            "    if method == 'shutdown':\n"
            "        break\n"
        ),
        "t2BridgeSnippetJs": (
            "// 本片段请保存为独立文件（如 ui/app.js），并在 index.html 里以 <script src=\"app.js\" defer></script> 外链引入（平台 CSP script-src 'self' 禁止内联脚本与内联事件属性）。\n"
            "let port = null, token = null, seq = 0;\n"
            "const pending = new Map();\n"
            "function handleMsg(d) {\n"
            "  if (!d) return;\n"
            "  if (d.kind === 'theme' && d.tokens) {\n"
            "    Object.entries(d.tokens).forEach(([k, v]) => document.documentElement.style.setProperty(k, v));\n"
            "    document.documentElement.dataset.theme = d.dark ? 'dark' : 'light';\n"
            "  } else if (d.kind === 'res' && pending.has(d.id)) {\n"
            "    const {resolve, reject} = pending.get(d.id); pending.delete(d.id);\n"
            "    d.ok ? resolve(d.result) : reject(new Error(d.error?.message || 'RPC error'));\n"
            "  }\n"
            "}\n"
            "window.addEventListener('message', (e) => {\n"
            "  if (e.data?.v === 2 && e.data?.kind === 'bridge.init' && e.ports?.[0]) {\n"
            "    token = e.data.token; port = e.ports[0];\n"
            "    port.onmessage = (pe) => handleMsg(pe.data); port.start();\n"
            "  } else { handleMsg(e.data); }\n"
            "});\n"
            "function rpc(method, params = {}) {\n"
            "  return new Promise((resolve, reject) => {\n"
            "    const id = 'r-' + (++seq); pending.set(id, {resolve, reject});\n"
            "    if (!port) return reject(new Error('Bridge not ready'));\n"
            "    port.postMessage({v: 2, kind: 'req', id, method, params, token});\n"
            "  });\n"
            "}\n"
            "window.parent.postMessage({v: 2, kind: 'ready'}, '*');\n"
        ),
        "t2HtmlSkeletonHtml": (
            "<!doctype html>\n"
            "<html>\n"
            "<head><meta charset=\"utf-8\"><title>页面标题</title></head>\n"
            "<body>\n"
            "  <!-- 入口 HTML 只保留骨架：不写任何内联 <script> 块或 on* 事件属性（CSP script-src 'self' 禁止）。 -->\n"
            "  <div id=\"app\">加载中…</div>\n"
            "  <button id=\"main-action\" type=\"button\">开始</button>\n"
            "  <script src=\"app.js\" defer></script>\n"
            "</body>\n"
            "</html>\n"
        ),
        "interopCallSnippetJs": (
            "// 1. 初始化探测外部开放接口（未安装/停用/无权时优雅隐藏联动入口）\n"
            "const { items } = await rpc('host.plugin.listAvailable', { pluginId: 'com.wharttest.requirements' });\n"
            "const canImport = items.some((it) => it.export === 'requirements.list@1' && it.available);\n"
            "// 2. 调用目标开放接口（草稿预览期默认返回 outputSchema Mock 且含 _mock: true）\n"
            "if (canImport) {\n"
            "  const res = await rpc('host.plugin.call', {\n"
            "    pluginId: 'com.wharttest.requirements',\n"
            "    export: 'requirements.list@1',\n"
            "    payload: { page: 1, pageSize: 20 },\n"
            "  });\n"
            "}\n"
        ),
    }


def _normalize_draft_row(row: dict[str, Any]) -> dict[str, Any]:
    raw_val = row.get("validation_json")
    try:
        validation = json.loads(raw_val) if isinstance(raw_val, str) and raw_val.strip() else {}
    except ValueError:
        validation = {}
    if not isinstance(validation, dict):
        validation = {}
    return {
        "id": str(row.get("id") or ""),
        "tenantId": str(row.get("tenant_id") or "t-1"),
        "ownerUserId": str(row.get("owner_user_id") or ""),
        "sessionId": str(row.get("session_id") or ""),
        "pluginId": str(row.get("plugin_id") or ""),
        "name": str(row.get("name") or ""),
        "version": str(row.get("version") or "0.1.0"),
        "tier": str(row.get("tier") or "T2"),
        "status": str(row.get("status") or "draft"),
        "validation": validation,
        "createdAt": str(row.get("created_at") or ""),
        "updatedAt": str(row.get("updated_at") or ""),
    }


class PluginStudioService:
    """Manages AI Plugin Builder drafts, validation/smoke tests, live preview tokens, and packaging."""

    def __init__(self, runtime: PlatformRuntime) -> None:
        self._rt = runtime
        self._storage_root: Path | None = (
            runtime.plugins_dir.parent if runtime.plugins_dir is not None else None
        )
        self._ephemeral_root: Path | None = None
        self._dsn: str | None = None
        self._db_lock = threading.Lock()
        self._conn: PostgresWireConnection | None = None
        self._conn_dsn: str | None = None
        self._write_retry_after: float = 0.0
        self._read_retry_after: float = 0.0
        self._mem_drafts: dict[str, dict[str, Any]] = {}

    def bind_persistence(self, manager: Any) -> None:
        dsn = getattr(manager, "dsn", None)
        if getattr(manager, "memory_only", False):
            dsn = None
        dsn = dsn if isinstance(dsn, str) and dsn else None
        with self._db_lock:
            if dsn == self._dsn:
                return
            self._close_connection()
            self._dsn = dsn
            self._write_retry_after = 0.0
            self._read_retry_after = 0.0

    def close(self) -> None:
        with self._db_lock:
            self._close_connection()
        if self._ephemeral_root is not None and self._ephemeral_root.exists():
            shutil.rmtree(self._ephemeral_root, ignore_errors=True)
            self._ephemeral_root = None

    def _drafts_root(self) -> Path:
        if self._storage_root is not None:
            root = self._storage_root / "plugin-drafts"
            root.mkdir(parents=True, exist_ok=True)
            return root
        if self._ephemeral_root is None:
            self._ephemeral_root = Path(tempfile.mkdtemp(prefix="wharttest-plugin-drafts-"))
        return self._ephemeral_root

    def _draft_dir(self, draft_id: str) -> Path:
        clean = _validate_draft_id(draft_id)
        root = self._drafts_root().resolve()
        candidate = (root / clean).resolve()
        if not candidate.is_relative_to(root):
            raise ServiceError("invalid_draft_id", "草稿目录路径越界。", http_status=400)
        return candidate

    def _close_connection(self) -> None:
        conn, self._conn, self._conn_dsn = self._conn, None, None
        if conn is not None:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass

    def _connection(self) -> PostgresWireConnection:
        if self._conn is not None and self._conn_dsn == self._dsn:
            return self._conn
        self._close_connection()
        if not self._dsn:
            raise ServiceError("plugin_studio_unavailable", "草稿存储未绑定 PostgreSQL。", http_status=503)
        conn = PostgresWireConnection(self._dsn, timeout=_PG_CONNECT_TIMEOUT)
        try:
            conn.execute(f"SET statement_timeout = {_PG_STATEMENT_TIMEOUT_MS}")
        except Exception:
            conn.close()
            raise
        self._conn, self._conn_dsn = conn, self._dsn
        return conn

    def _run_locked(self, op: Any, *, retry: bool = True) -> Any:
        for attempt in ((1, 2) if retry else (1,)):
            conn = self._connection()
            try:
                return op(conn)
            except Exception as exc:
                self._close_connection()
                if attempt == 2 or isinstance(exc, TimeoutError) or not _is_infra_error(exc):
                    raise
        return None

    def _classify_locked(self, exc: BaseException, *, write: bool) -> None:
        if _is_infra_error(exc):
            now = time.monotonic()
            if write:
                self._write_retry_after = now + _PG_RETRY_BACKOFF_SECONDS
            self._read_retry_after = now + _PG_RETRY_BACKOFF_SECONDS
        logger.warning("插件草稿存储%s失败：%s", "写入" if write else "读取", _short(exc))

    def _read_pg(self, op: Any) -> Any:
        with self._db_lock:
            if time.monotonic() < self._read_retry_after:
                raise ServiceError("plugin_studio_unavailable", "草稿存储（PostgreSQL）暂不可用。", http_status=503)
            try:
                result = self._run_locked(op)
            except ServiceError:
                raise
            except Exception as exc:
                self._classify_locked(exc, write=False)
                raise ServiceError("plugin_studio_unavailable", "草稿存储（PostgreSQL）暂不可用。", http_status=503) from exc
            self._write_retry_after = 0.0
            self._read_retry_after = 0.0
            return result

    def _write_pg(self, op: Any, *, retry: bool = True) -> Any:
        with self._db_lock:
            if time.monotonic() < self._write_retry_after:
                raise ServiceError("plugin_studio_unavailable", "草稿存储（PostgreSQL）暂不可用。", http_status=503)
            try:
                result = self._run_locked(op, retry=retry)
            except ServiceError:
                raise
            except Exception as exc:
                self._classify_locked(exc, write=True)
                raise ServiceError("plugin_studio_unavailable", "草稿存储（PostgreSQL）暂不可用。", http_status=503) from exc
            self._write_retry_after = 0.0
            self._read_retry_after = 0.0
            return result

    # ------------------------------------------------------------------
    # Signed draft preview asset & bridge tokens
    # ------------------------------------------------------------------
    def _draft_hmac_key(self) -> bytes:
        return hmac.new(self._rt._asset_token_secret, b"plugin-studio-draft-v1", hashlib.sha256).digest()

    def issue_draft_asset_token(self, draft_id: str, *, ttl_seconds: int = DRAFT_ASSET_TTL_SECONDS) -> str:
        clean = _validate_draft_id(draft_id)
        exp = int(time.time()) + max(60, int(ttl_seconds))
        sig = hmac.new(self._draft_hmac_key(), f"asset:{clean}:{exp}".encode(), hashlib.sha256).hexdigest()[:32]
        return f"{exp}.{sig}"

    def verify_draft_asset_token(self, token: str, *, draft_id: str) -> None:
        clean = _validate_draft_id(draft_id)
        parts = str(token or "").split(".", 1)
        if len(parts) != 2 or not parts[0].isdigit():
            raise ServiceError("invalid_draft_asset_token", "草稿预览令牌格式无效。", http_status=401)
        exp = int(parts[0])
        if exp < int(time.time()):
            raise ServiceError("draft_asset_token_expired", "草稿预览令牌已过期，请重新校验草稿。", http_status=401)
        expected = hmac.new(self._draft_hmac_key(), f"asset:{clean}:{exp}".encode(), hashlib.sha256).hexdigest()[:32]
        if not hmac.compare_digest(parts[1], expected):
            raise ServiceError("invalid_draft_asset_token", "草稿预览令牌校验失败。", http_status=401)

    def verify_draft_asset_request_path(self, req_path: str) -> None:
        prefix = "/api/v1/plugin-studio/drafts/s/"
        if not req_path.startswith(prefix):
            raise ServiceError("invalid_draft_asset_token", "非法草稿预览路径。", http_status=401)
        parts = req_path[len(prefix) :].split("/", 2)
        if len(parts) != 3 or any(not p for p in parts):
            raise ServiceError("invalid_draft_asset_token", "非法草稿预览路径。", http_status=401)
        token, draft_id, _rel = parts
        self.verify_draft_asset_token(token, draft_id=draft_id)

    def issue_draft_bridge_token(
        self,
        draft_id: str,
        *,
        user_id: str,
        tenant_id: str,
        preview_project_id: str | None = None,
    ) -> str:
        clean = _validate_draft_id(draft_id)
        exp = int(time.time()) + DRAFT_ASSET_TTL_SECONDS
        proj = str(preview_project_id or "").strip()
        if proj:
            proj_b64 = base64.urlsafe_b64encode(proj.encode("utf-8")).decode("ascii").rstrip("=")
            payload = f"bridge:{clean}:{tenant_id}:{user_id}:{exp}:{proj}"
            sig = hmac.new(self._draft_hmac_key(), payload.encode(), hashlib.sha256).hexdigest()[:32]
            return f"{exp}.{proj_b64}.{sig}"
        payload = f"bridge:{clean}:{tenant_id}:{user_id}:{exp}"
        sig = hmac.new(self._draft_hmac_key(), payload.encode(), hashlib.sha256).hexdigest()[:32]
        return f"{exp}.{sig}"

    def verify_draft_bridge_token(
        self,
        token: str,
        *,
        draft_id: str,
        user_id: str,
        tenant_id: str,
    ) -> str | None:
        clean = _validate_draft_id(draft_id)
        parts = str(token or "").split(".")
        if len(parts) == 2:
            exp_s, sig_s = parts
            proj = None
        elif len(parts) == 3:
            exp_s, proj_b64, sig_s = parts
            try:
                padded = proj_b64 + "=" * (-len(proj_b64) % 4)
                proj = base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8").strip()
            except Exception as exc:  # noqa: BLE001
                raise ServiceError("invalid_t2_bridge_token", "草稿桥接令牌格式无效。", http_status=403) from exc
            if not proj:
                raise ServiceError("invalid_t2_bridge_token", "草稿桥接令牌格式无效。", http_status=403)
        else:
            raise ServiceError("invalid_t2_bridge_token", "草稿桥接令牌格式无效。", http_status=403)
        if not exp_s.isdigit():
            raise ServiceError("invalid_t2_bridge_token", "草稿桥接令牌格式无效。", http_status=403)
        exp = int(exp_s)
        if exp < int(time.time()):
            raise ServiceError("invalid_t2_bridge_token", "草稿桥接令牌已过期。", http_status=403)
        payload = (
            f"bridge:{clean}:{tenant_id}:{user_id}:{exp}:{proj}"
            if proj
            else f"bridge:{clean}:{tenant_id}:{user_id}:{exp}"
        )
        expected = hmac.new(self._draft_hmac_key(), payload.encode(), hashlib.sha256).hexdigest()[:32]
        if not hmac.compare_digest(sig_s, expected):
            raise ServiceError("invalid_t2_bridge_token", "草稿桥接令牌校验失败。", http_status=403)
        return proj

    def resolve_draft_asset_file(self, draft_id: str, asset_path: str) -> Path:
        draft_dir = self._draft_dir(draft_id)
        rel = _safe_rel_path(asset_path)
        target = (draft_dir / rel).resolve()
        if not target.is_relative_to(draft_dir) or not target.is_file() or target.is_symlink():
            raise ServiceError("draft_asset_not_found", f"草稿资源不存在：{rel}", http_status=404)
        if target.suffix.lower() not in ALLOWED_STATIC_ASSET_EXTS:
            raise ServiceError("draft_asset_forbidden", f"不支持作为前端静态资源返回：{target.suffix}", http_status=403)
        return target

    def _read_draft_bridge_policy_sync(
        self, draft_id: str
    ) -> tuple[list[str], list[str], list[Any], list[Any]]:
        draft_dir = self._draft_dir(draft_id)
        manifest_path = draft_dir / "wharttest.plugin.yaml"
        if not manifest_path.is_file():
            raise ServiceError("draft_not_validated", "草稿清单不存在，禁止调用预览桥。", http_status=403)
        try:
            raw = yaml.load(manifest_path.read_text(encoding="utf-8"), Loader=_NoAliasSafeLoader)
        except Exception as exc:  # noqa: BLE001 - 损坏清单统一按未通过校验拒绝
            raise ServiceError("draft_not_validated", "草稿清单无效，禁止调用预览桥。", http_status=403) from exc
        if not isinstance(raw, dict):
            raise ServiceError("draft_not_validated", "草稿清单无效，禁止调用预览桥。", http_status=403)
        normalized = dict(raw)
        normalized.setdefault("distribution", "source")
        if normalized.get("distribution") == "source" and not isinstance(normalized.get("source"), dict):
            normalized["source"] = {
                "repo": "local://plugin-builder",
                "ref": "draft",
                "checksum": "sha256:" + "0" * 64,
            }
        elif isinstance(normalized.get("source"), dict) and not normalized["source"].get("checksum"):
            normalized["source"] = {**normalized["source"], "checksum": "sha256:" + "0" * 64}
        try:
            parsed = PluginManifest.model_validate(normalized)
        except ValidationError as exc:
            raise ServiceError("draft_not_validated", "草稿清单未通过校验，禁止调用预览桥。", http_status=403) from exc
        allowlist = list(parsed.client.api_allowlist) if parsed.client is not None else []
        capabilities = [str(c) for c in (parsed.capabilities or [])]
        return allowlist, capabilities, list(parsed.consumes), list(parsed.optional_consumes)

    async def authorize_draft_bridge_async(
        self,
        draft_id: str,
        *,
        tenant_id: str,
        user_id: str,
        raw_bridge_token: str,
        http_method: str,
        bridge_method: str,
        require_store_cap: bool = False,
    ) -> dict[str, Any]:
        """Fail-closed authorization for draft preview bridge RPCs (WHTEST-512)."""
        token_clean = str(raw_bridge_token or "").strip()
        if not token_clean:
            raise ServiceError(
                "missing_t2_bridge_token",
                "草稿桥接请求必须携带有效的 X-Wharttest-T2-Bridge 令牌。",
                http_status=403,
            )
        preview_project_id = self.verify_draft_bridge_token(
            token_clean,
            draft_id=draft_id,
            user_id=user_id,
            tenant_id=tenant_id,
        )
        meta = await asyncio.to_thread(self._get_draft_meta_sync, draft_id, tenant_id=tenant_id)
        owner_uid = str(meta.get("ownerUserId") or "").strip()
        if owner_uid and owner_uid != user_id:
            raise ServiceError(
                "draft_owner_mismatch",
                "仅草稿创建者可调用该草稿的实时预览桥。",
                http_status=403,
            )
        validation = dict(meta.get("validation") or {})
        if not validation.get("valid"):
            raise ServiceError(
                "draft_not_validated",
                "草稿尚未通过校验，禁止调用实时预览桥。",
                http_status=403,
            )
        allowlist, capabilities, consumes, optional_consumes = await asyncio.to_thread(
            self._read_draft_bridge_policy_sync, meta["id"]
        )
        if not is_t2_bridge_method_allowed(bridge_method, allowlist, http_method=http_method):
            raise ServiceError(
                "plugin_bridge_method_denied",
                "草稿未在 client.apiAllowlist 中声明该桥接方法或对应作用域。",
                http_status=403,
            )
        if require_store_cap and not any(cap.startswith("data:store:") for cap in capabilities):
            raise ServiceError(
                "plugin_store_capability_denied",
                "草稿未声明 data:store:* 能力位，禁止访问 KV 存储。",
                http_status=403,
            )
        clean_id = str(meta["id"])
        return {
            "draftId": clean_id,
            "scopePluginId": f"draft:{clean_id}",
            "pluginId": str(meta.get("pluginId") or "").strip() or f"draft:{clean_id}",
            "tenantId": tenant_id,
            "userId": user_id,
            "previewProjectId": preview_project_id,
            "consumes": consumes,
            "optionalConsumes": optional_consumes,
        }

    # ------------------------------------------------------------------
    # Draft metadata CRUD
    # ------------------------------------------------------------------
    def _upsert_draft_meta_sync(self, row: dict[str, Any]) -> dict[str, Any]:
        if not self._dsn:
            with self._db_lock:
                self._mem_drafts[row["id"]] = dict(row)
                return _normalize_draft_row(row)

        def _op(conn: PostgresWireConnection) -> dict[str, Any]:
            conn.execute(
                f"INSERT INTO {DRAFTS_TABLE} "
                "(id, tenant_id, owner_user_id, session_id, plugin_id, name, version, tier, status, validation_json, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT (id) DO UPDATE SET "
                "session_id = EXCLUDED.session_id, "
                "plugin_id = EXCLUDED.plugin_id, "
                "name = EXCLUDED.name, "
                "version = EXCLUDED.version, "
                "tier = EXCLUDED.tier, "
                "status = EXCLUDED.status, "
                "validation_json = EXCLUDED.validation_json, "
                "updated_at = EXCLUDED.updated_at",
                (
                    row["id"],
                    row["tenant_id"],
                    row["owner_user_id"],
                    row["session_id"],
                    row["plugin_id"],
                    row["name"],
                    row["version"],
                    row["tier"],
                    row["status"],
                    row["validation_json"],
                    row["created_at"],
                    row["updated_at"],
                ),
            )
            return _normalize_draft_row(row)

        return self._write_pg(_op)

    def _get_draft_meta_sync(self, draft_id: str, *, tenant_id: str) -> dict[str, Any]:
        clean = _validate_draft_id(draft_id)
        if not self._dsn:
            with self._db_lock:
                row = self._mem_drafts.get(clean)
            if not row or row.get("tenant_id") != tenant_id:
                raise ServiceError("draft_not_found", f"草稿 {clean!r} 不存在。", http_status=404)
            return _normalize_draft_row(row)

        def _op(conn: PostgresWireConnection) -> dict[str, Any]:
            rows = _json_rows(
                conn,
                f"SELECT * FROM {DRAFTS_TABLE} WHERE id = ? AND tenant_id = ?",
                (clean, tenant_id),
            )
            if not rows:
                raise ServiceError("draft_not_found", f"草稿 {clean!r} 不存在。", http_status=404)
            return _normalize_draft_row(rows[0])

        return self._read_pg(_op)

    def _list_drafts_sync(self, *, tenant_id: str, session_id: str | None = None) -> list[dict[str, Any]]:
        if not self._dsn:
            with self._db_lock:
                rows = [
                    r
                    for r in self._mem_drafts.values()
                    if r.get("tenant_id") == tenant_id
                    and (not session_id or r.get("session_id") == session_id)
                ]
            rows.sort(key=lambda r: str(r.get("updated_at") or ""), reverse=True)
            return [_normalize_draft_row(r) for r in rows[:50]]

        def _op(conn: PostgresWireConnection) -> list[dict[str, Any]]:
            if session_id:
                rows = _json_rows(
                    conn,
                    f"SELECT * FROM {DRAFTS_TABLE} WHERE tenant_id = ? AND session_id = ? ORDER BY updated_at DESC LIMIT 50",
                    (tenant_id, session_id),
                )
            else:
                rows = _json_rows(
                    conn,
                    f"SELECT * FROM {DRAFTS_TABLE} WHERE tenant_id = ? ORDER BY updated_at DESC LIMIT 50",
                    (tenant_id,),
                )
            return [_normalize_draft_row(r) for r in rows]

        return self._read_pg(_op)

    def _delete_draft_sync(self, draft_id: str, *, tenant_id: str) -> bool:
        clean = _validate_draft_id(draft_id)
        if not self._dsn:
            with self._db_lock:
                row = self._mem_drafts.get(clean)
                if not row or row.get("tenant_id") != tenant_id:
                    return False
                del self._mem_drafts[clean]
            existed = True
        else:
            def _op(conn: PostgresWireConnection) -> bool:
                rows = conn.execute(
                    f"WITH deleted AS (DELETE FROM {DRAFTS_TABLE} WHERE id = ? AND tenant_id = ? RETURNING id) "
                    "SELECT COUNT(*)::int AS cnt FROM deleted",
                    (clean, tenant_id),
                )
                return bool(rows and int(rows[0].get("cnt", 0)) > 0)

            existed = bool(self._write_pg(_op))
        draft_dir = self._draft_dir(clean)
        if draft_dir.exists():
            shutil.rmtree(draft_dir, ignore_errors=True)
        return existed

    # ------------------------------------------------------------------
    # File tree helpers
    # ------------------------------------------------------------------
    def _list_dir_files(self, root: Path) -> list[dict[str, Any]]:
        if not root.is_dir():
            return []
        resolved_root = root.resolve()
        items: list[dict[str, Any]] = []
        for path in sorted(resolved_root.rglob("*")):
            if path.is_symlink() or not path.is_file():
                continue
            rel = path.relative_to(resolved_root).as_posix()
            if any(part.startswith(".") or part == "__pycache__" for part in rel.split("/")):
                continue
            items.append({"path": rel, "bytes": path.stat().st_size})
        return items

    def _read_dir_files(self, root: Path, paths: list[str] | None = None) -> dict[str, Any]:
        resolved_root = root.resolve()
        all_files = self._list_dir_files(resolved_root)
        target_paths = [_safe_rel_path(p) for p in paths] if paths else [item["path"] for item in all_files]
        contents: dict[str, str] = {}
        for rel in target_paths[:MAX_DRAFT_FILES]:
            target = (resolved_root / rel).resolve()
            if not target.is_relative_to(resolved_root) or not target.is_file() or target.is_symlink():
                continue
            raw = target.read_bytes()
            if b"\x00" in raw[:1024]:
                contents[rel] = f"<binary file: {len(raw)} bytes>"
            else:
                text = raw.decode("utf-8", errors="replace")
                contents[rel] = (
                    text[:MAX_READ_PREVIEW_CHARS] + "\n... [truncated]"
                    if len(text) > MAX_READ_PREVIEW_CHARS
                    else text
                )
        return {"files": all_files, "contents": contents}

    def _peek_manifest_summary(self, draft_dir: Path) -> tuple[str, str, str, str]:
        manifest_file = draft_dir / "wharttest.plugin.yaml"
        if not manifest_file.is_file():
            return "", "", "0.1.0", "T2"
        try:
            raw = yaml.load(manifest_file.read_text(encoding="utf-8"), Loader=_NoAliasSafeLoader)
        except Exception:  # noqa: BLE001
            return "", "", "0.1.0", "T2"
        if not isinstance(raw, dict):
            return "", "", "0.1.0", "T2"
        return (
            str(raw.get("id") or "").strip(),
            str(raw.get("name") or "").strip(),
            str(raw.get("version") or "0.1.0").strip(),
            str(raw.get("tier") or "T2").strip(),
        )

    def _resolve_installed_plugin_dir(self, plugin_id: str) -> tuple[str, str, Path]:
        pid = self._rt.resolve_plugin_id(plugin_id)
        pkg = self._rt.installed_packages.get(pid)
        if not pkg or self._rt.plugins_dir is None:
            raise ServiceError("plugin_not_installed", f"插件 {pid!r} 未作为本地插件安装。", http_status=404)
        ver = str(pkg.get("activeVersion") or "").strip()
        if not ver:
            raise ServiceError("plugin_not_installed", f"插件 {pid!r} 缺少活动版本。", http_status=404)
        root = self._rt.plugins_dir.resolve()
        target = plugin_version_dir(root, pid, ver).resolve()
        if not target.is_relative_to(root) or not target.is_dir():
            raise ServiceError("plugin_dir_missing", f"插件 {pid!r} 版本目录不存在。", http_status=404)
        return pid, ver, target

    # ------------------------------------------------------------------
    # Public async operations
    # ------------------------------------------------------------------
    async def list_drafts_async(self, *, tenant_id: str, session_id: str | None = None) -> list[dict[str, Any]]:
        return await asyncio.to_thread(self._list_drafts_sync, tenant_id=tenant_id, session_id=session_id)

    async def get_draft_detail_async(
        self,
        draft_id: str,
        *,
        tenant_id: str,
        user_id: str,
        include_contents: bool = True,
    ) -> dict[str, Any]:
        meta = await asyncio.to_thread(self._get_draft_meta_sync, draft_id, tenant_id=tenant_id)
        draft_dir = self._draft_dir(meta["id"])
        if include_contents:
            file_view = await asyncio.to_thread(self._read_dir_files, draft_dir)
            files = file_view["files"]
            contents: dict[str, str] | None = file_view["contents"]
        else:
            files = await asyncio.to_thread(self._list_dir_files, draft_dir)
            contents = None
        preview = await self._enrich_preview_payload_async(
            meta,
            files,
            user_id=user_id,
            tenant_id=tenant_id,
        )
        result: dict[str, Any] = {**meta, "files": files, "draftPreview": preview}
        if contents is not None:
            result["contents"] = contents
        return result

    async def delete_draft_async(self, draft_id: str, *, tenant_id: str) -> dict[str, Any]:
        clean_id = _validate_draft_id(draft_id)
        deleted = await asyncio.to_thread(self._delete_draft_sync, clean_id, tenant_id=tenant_id)
        if not deleted:
            raise ServiceError("draft_not_found", f"草稿 {draft_id!r} 不存在。", http_status=404)
        await self._rt.core.data_store.purge_plugin_async(f"draft:{clean_id}", tenant_id)
        return {"deleted": True, "draftId": clean_id}

    async def write_draft_files_async(
        self,
        *,
        draft_id: str | None,
        files: dict[str, str],
        delete_files: list[str] | None,
        tenant_id: str,
        owner_user_id: str,
        session_id: str = "",
    ) -> dict[str, Any]:
        if not isinstance(files, dict):
            raise ServiceError("invalid_draft_files", "files 必须是 {路径: 文本内容} 对象。", http_status=400)
        if not files and not delete_files:
            raise ServiceError("empty_draft_write", "至少需要写入或删除一个文件。", http_status=400)

        now = _now_iso()
        if draft_id:
            clean_id = _validate_draft_id(draft_id)
            try:
                existing = await asyncio.to_thread(self._get_draft_meta_sync, clean_id, tenant_id=tenant_id)
                created_at = existing["createdAt"] or now
                session_id = session_id or existing["sessionId"]
            except ServiceError as exc:
                if exc.code != "draft_not_found":
                    raise
                created_at = now
        else:
            clean_id = f"draft-{uuid4().hex[:10]}"
            created_at = now

        def _apply_disk() -> tuple[list[dict[str, Any]], tuple[str, str, str, str]]:
            draft_dir = self._draft_dir(clean_id)
            delete_set: set[str] = set()
            for rel_raw in delete_files or []:
                rel = _safe_rel_path(rel_raw)
                target = (draft_dir / rel).resolve()
                if not target.is_relative_to(draft_dir):
                    raise ServiceError("invalid_draft_path", "草稿文件路径越界。", http_status=400)
                delete_set.add(rel)

            pending_writes: dict[str, bytes] = {}
            for rel_raw, content in files.items():
                rel = _safe_rel_path(rel_raw)
                if any(part == "__pycache__" for part in rel.split("/")):
                    raise ServiceError("invalid_draft_path", "草稿文件禁止写入 __pycache__ 目录。", http_status=400)
                if not isinstance(content, str):
                    raise ServiceError("invalid_draft_content", "草稿文件内容必须是字符串。", http_status=400)
                encoded = content.encode("utf-8")
                if len(encoded) > MAX_DRAFT_FILE_BYTES:
                    raise ServiceError(
                        "draft_file_too_large",
                        f"单个草稿文件不能超过 {MAX_DRAFT_FILE_BYTES // 1024} KB。",
                        http_status=413,
                    )
                raw_target = draft_dir / rel
                target = raw_target.resolve()
                if not target.is_relative_to(draft_dir) or raw_target.is_symlink():
                    raise ServiceError("invalid_draft_path", "草稿文件路径越界。", http_status=400)
                pending_writes[rel] = encoded

            merged_sizes: dict[str, int] = {
                str(item["path"]): int(item["bytes"])
                for item in self._list_dir_files(draft_dir)
            }
            for rel in delete_set:
                merged_sizes.pop(rel, None)
            for rel, encoded in pending_writes.items():
                merged_sizes[rel] = len(encoded)

            if len(merged_sizes) > MAX_DRAFT_FILES:
                raise ServiceError(
                    "draft_too_many_files",
                    f"单个草稿最多包含 {MAX_DRAFT_FILES} 个文件。",
                    http_status=413,
                )
            if sum(merged_sizes.values()) > MAX_DRAFT_TOTAL_BYTES:
                raise ServiceError(
                    "draft_too_large",
                    f"单个草稿总大小不能超过 {MAX_DRAFT_TOTAL_BYTES // (1024 * 1024)} MB。",
                    http_status=413,
                )

            draft_dir.mkdir(parents=True, exist_ok=True)
            for rel in sorted(delete_set - set(pending_writes)):
                target = (draft_dir / rel).resolve()
                if target.is_relative_to(draft_dir) and target.is_file() and not target.is_symlink():
                    target.unlink()

            for rel, encoded in pending_writes.items():
                target = (draft_dir / rel).resolve()
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(encoded)

            listing = self._list_dir_files(draft_dir)
            return listing, self._peek_manifest_summary(draft_dir)

        listing, (pid, name, version, tier) = await asyncio.to_thread(_apply_disk)
        meta = await asyncio.to_thread(
            self._upsert_draft_meta_sync,
            {
                "id": clean_id,
                "tenant_id": tenant_id,
                "owner_user_id": owner_user_id,
                "session_id": session_id,
                "plugin_id": pid,
                "name": name or pid or clean_id,
                "version": version or "0.1.0",
                "tier": tier or "T2",
                "status": "draft",
                "validation_json": "{}",
                "created_at": created_at,
                "updated_at": now,
            },
        )
        return {
            "draftId": clean_id,
            "pluginId": meta["pluginId"],
            "name": meta["name"],
            "version": meta["version"],
            "tier": meta["tier"],
            "files": listing,
            "writtenFiles": sorted(_safe_rel_path(k) for k in files),
        }

    async def read_files_async(
        self,
        *,
        target_kind: str,
        target_id: str,
        paths: list[str] | None,
        tenant_id: str,
    ) -> dict[str, Any]:
        if target_kind == "draft":
            meta = await asyncio.to_thread(self._get_draft_meta_sync, target_id, tenant_id=tenant_id)
            root = self._draft_dir(meta["id"])
            view = await asyncio.to_thread(self._read_dir_files, root, paths)
            return {"targetKind": "draft", "targetId": meta["id"], "pluginId": meta["pluginId"], **view}
        if target_kind == "installed":
            pid, ver, root = self._resolve_installed_plugin_dir(target_id)
            view = await asyncio.to_thread(self._read_dir_files, root, paths)
            return {"targetKind": "installed", "targetId": pid, "pluginId": pid, "version": ver, **view}
        raise ServiceError("invalid_target_kind", "targetKind 仅支持 'draft' 或 'installed'。", http_status=400)

    async def import_installed_to_draft_async(
        self,
        plugin_id: str,
        *,
        tenant_id: str,
        owner_user_id: str,
        session_id: str = "",
    ) -> dict[str, Any]:
        pid, _ver, src_dir = self._resolve_installed_plugin_dir(plugin_id)
        view = await asyncio.to_thread(self._read_dir_files, src_dir, None)
        text_files = {
            rel: content
            for rel, content in view["contents"].items()
            if not content.startswith("<binary file:")
        }
        return await self.write_draft_files_async(
            draft_id=None,
            files=text_files,
            delete_files=None,
            tenant_id=tenant_id,
            owner_user_id=owner_user_id,
            session_id=session_id,
        )

    async def _enrich_preview_payload_async(
        self,
        meta: dict[str, Any],
        files: list[dict[str, Any]],
        *,
        user_id: str,
        tenant_id: str,
    ) -> dict[str, Any]:
        """预取菜单位置覆盖后再装配预览载荷，避免在事件循环线程执行同步 PG 查询。"""
        pid = str(meta.get("pluginId") or "").strip()
        nav_overrides: dict[str, dict[str, Any]] | None = None
        if pid and pid in self._rt.installed_packages:
            try:
                override = await self._rt.plugin_nav_store.get_async(tenant_id, pid)
                nav_overrides = {pid: override} if override is not None else {}
            except ServiceError:
                nav_overrides = {}
        return self._enrich_preview_payload(
            meta,
            files,
            user_id=user_id,
            tenant_id=tenant_id,
            nav_overrides=nav_overrides,
        )

    def _enrich_preview_payload(
        self,
        meta: dict[str, Any],
        files: list[dict[str, Any]],
        *,
        user_id: str,
        tenant_id: str,
        nav_overrides: dict[str, dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        validation = dict(meta.get("validation") or {})
        draft_id = meta["id"]
        entry_path = str(validation.get("clientEntry") or "").strip()
        preview_url = ""
        bridge_token = ""
        owner_uid = str(meta.get("ownerUserId") or "").strip()
        is_owner = not owner_uid or owner_uid == user_id
        if entry_path and validation.get("valid"):
            asset_tok = self.issue_draft_asset_token(draft_id)
            preview_url = f"/api/v1/plugin-studio/drafts/s/{asset_tok}/{draft_id}/{entry_path}"
            if is_owner:
                bridge_token = self.issue_draft_bridge_token(draft_id, user_id=user_id, tenant_id=tenant_id)
        pid = str(meta.get("pluginId") or "").strip()
        installed_pkg = self._rt.installed_packages.get(pid) if pid else None
        mounts = validation.get("mounts") or {"pages": [], "slots": [], "aiTools": []}
        has_project_mount = any(
            str(entry.get("slot") or "").startswith("project.")
            for entry in [*(mounts.get("pages") or []), *(mounts.get("slots") or [])]
            if isinstance(entry, dict)
        )
        if installed_pkg and pid:
            try:
                plugin_scope = str(
                    self._rt.resolve_plugin_placement(
                        pid,
                        tenant_id=tenant_id,
                        overrides=nav_overrides,
                    ).get("scope")
                    or "platform"
                )
            except ServiceError:
                plugin_scope = str(validation.get("pluginScope") or ("project" if has_project_mount else "platform"))
        else:
            plugin_scope = str(validation.get("pluginScope") or ("project" if has_project_mount else "platform"))
        draft_status = str(meta.get("status") or "draft")
        host_entry = (
            next((e for e in self._rt.host.entries if e.id == pid), None)
            if self._rt.host is not None and pid
            else None
        )
        pkg_enabled = bool(installed_pkg and installed_pkg.get("enabled", False))
        installed_enabled = bool(pkg_enabled and (host_entry is None or host_entry.state == "active"))
        installed_ver = str((installed_pkg or {}).get("activeVersion") or "")
        draft_ver = str(meta.get("version") or "0.1.0")
        return {
            "draftId": draft_id,
            "pluginId": pid,
            "name": meta.get("name") or pid or draft_id,
            "version": draft_ver,
            "tier": meta.get("tier") or "T2",
            "status": draft_status,
            "valid": bool(validation.get("valid", False)),
            "errors": list(validation.get("errors") or []),
            "warnings": list(validation.get("warnings") or []),
            "t1Smoke": validation.get("t1Smoke"),
            "mounts": mounts,
            "apiAllowlist": list(validation.get("apiAllowlist") or []),
            "previewUrl": preview_url,
            "bridgeToken": bridge_token,
            "bridgeBasePath": f"/api/v1/plugin-studio/drafts/{draft_id}/bridge",
            "files": files,
            "alreadyInstalled": bool(installed_pkg),
            "installedEnabled": installed_enabled,
            "installedVersion": installed_ver,
            "draftInstalled": bool(
                draft_status == "installed"
                and installed_pkg is not None
                and installed_enabled
                and (not installed_ver or installed_ver == draft_ver)
            ),
            "pluginScope": plugin_scope,
        }

    async def validate_and_test_draft_async(
        self,
        draft_id: str,
        *,
        tenant_id: str,
        user_id: str,
        smoke_action: str | None = None,
        smoke_payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        meta = await asyncio.to_thread(self._get_draft_meta_sync, draft_id, tenant_id=tenant_id)
        draft_dir = self._draft_dir(meta["id"])
        files = await asyncio.to_thread(self._list_dir_files, draft_dir)
        errors: list[str] = []
        warnings: list[str] = []
        manifest: PluginManifest | None = None
        client_entry = ""
        api_allowlist: list[str] = []

        def _static_check() -> tuple[
            PluginManifest | None, list[str], list[str], str, list[str], str
        ]:
            errs: list[str] = []
            warns: list[str] = []
            manifest_path = draft_dir / "wharttest.plugin.yaml"
            if not manifest_path.is_file():
                errs.append("缺少必需清单文件 wharttest.plugin.yaml。")
                return None, errs, warns, "", [], "manifest_missing"
            try:
                raw = yaml.load(manifest_path.read_text(encoding="utf-8"), Loader=_NoAliasSafeLoader)
            except Exception as exc:  # noqa: BLE001 - YAML 语法错误转为结构化校验提示，审计仅落静态码
                errs.append(f"wharttest.plugin.yaml YAML 解析失败：{exc}")
                return None, errs, warns, "", [], "manifest_yaml_invalid"
            if not isinstance(raw, dict):
                errs.append("wharttest.plugin.yaml 根节点必须是映射对象。")
                return None, errs, warns, "", [], "manifest_root_not_mapping"

            # Auto-fill placeholder source metadata if AI omitted checksum before packaging
            normalized = dict(raw)
            normalized.setdefault("distribution", "source")
            if normalized.get("distribution") == "source" and not isinstance(normalized.get("source"), dict):
                normalized["source"] = {
                    "repo": "local://plugin-builder",
                    "ref": "draft",
                    "checksum": "sha256:" + "0" * 64,
                }
            elif isinstance(normalized.get("source"), dict) and not normalized["source"].get("checksum"):
                normalized["source"] = {**normalized["source"], "checksum": "sha256:" + "0" * 64}

            try:
                parsed = PluginManifest.model_validate(normalized)
            except ValidationError as exc:
                for item in exc.errors():
                    loc = ".".join(str(p) for p in item.get("loc", ()))
                    errs.append(f"清单字段 {loc}: {item.get('msg')}")
                return None, errs, warns, "", [], "manifest_schema_invalid"

            errs.extend(
                evaluate_draft_trust_policy(
                    manifest=parsed,
                    plugin_id_re=PLUGIN_ID_RE,
                    builtin_plugin_ids=self._rt.builtin_plugin_ids,
                    installed_packages=self._rt.installed_packages,
                    market_state=self._rt.market_state,
                )
            )

            # Layer-2 interop validation: exports permissions against PERMISSION-REGISTRY.yaml & consumes cross-checks
            if parsed.exports:
                try:
                    perm_reg = load_permission_registry()
                    errs.extend(validate_export_permissions_against_registry(parsed, perm_reg))
                except Exception as exc:  # noqa: BLE001
                    warns.append(f"无法加载权限注册表校验 exports 权限：{exc}")
                act_perms = (
                    parsed.entry.action_permissions
                    if parsed.entry is not None and not isinstance(parsed.entry, str)
                    else {}
                )
                for exp in parsed.exports:
                    if exp.action.lower() not in act_perms and "*" in act_perms:
                        warns.append(
                            f"exports[{exp.name!r}] 仅通过 entry.actionPermissions['*'] 通配匹配，建议为 {exp.action!r} 单独声明精确权限点。"
                        )

            all_draft_consumes = [
                *[(c, False) for c in parsed.consumes],
                *[(c, True) for c in parsed.optional_consumes],
            ]
            if all_draft_consumes:
                host_entries = {
                    e.id: e for e in (self._rt.host.entries if self._rt.host else [])
                }
                for c_spec, is_opt in all_draft_consumes:
                    t_entry = host_entries.get(c_spec.plugin_id)
                    if t_entry is None:
                        msg = f"{'optionalConsumes' if is_opt else 'consumes'} 引用了尚未安装的插件 {c_spec.plugin_id!r}（{c_spec.export}）。"
                        warns.append(msg)
                        continue
                    t_manifest = getattr(t_entry, "manifest", None)
                    t_exp = next(
                        (e for e in (getattr(t_manifest, "exports", None) or ()) if e.name == c_spec.export),
                        None,
                    )
                    if t_exp is None:
                        warns.append(
                            f"目标插件 {c_spec.plugin_id!r} 当前未暴露接口 {c_spec.export!r}。"
                        )
                    else:
                        if c_spec.mode == "read" and t_exp.mode == "write":
                            errs.append(
                                f"消费声明 ({c_spec.plugin_id}, {c_spec.export}) 为 mode='read'，但目标接口实际为 mode='write'。"
                            )
                        if t_exp.deprecated:
                            warns.append(
                                f"所消费接口 {c_spec.plugin_id}:{c_spec.export} 已标记废弃：{t_exp.deprecated_reason or '建议迁移新版本'}"
                            )

            entry_rel = ""
            allowlist: list[str] = []
            if parsed.client is not None:
                allowlist = list(parsed.client.api_allowlist)
                if parsed.client.runtime == "iframe":
                    raw_entry = str(parsed.client.entry or "").strip()
                    if not raw_entry:
                        errs.append("client.runtime='iframe' 必须指定 client.entry 入口 HTML 文件。")
                    else:
                        try:
                            entry_rel = _safe_rel_path(raw_entry)
                            entry_file = (draft_dir / entry_rel).resolve()
                            if not entry_file.is_relative_to(draft_dir) or not entry_file.is_file():
                                errs.append(f"client.entry 指定文件不存在：{entry_rel}")
                                entry_rel = ""
                        except ServiceError as exc:
                            errs.append(exc.message)

            # Check syntax of all .py files in draft & scan T2 frontend files for undeclared bridge RPCs
            referenced_bridge_methods: set[str] = set()
            for item in files:
                rel_p = item["path"]
                if rel_p.endswith(".py"):
                    py_file = draft_dir / rel_p
                    try:
                        ast.parse(py_file.read_text(encoding="utf-8"), filename=rel_p)
                    except SyntaxError as exc:
                        errs.append(f"Python 语法错误 {rel_p}:{exc.lineno}: {exc.msg}")
                elif parsed.client is not None and rel_p.lower().endswith((".html", ".htm", ".js", ".mjs")):
                    ui_file = draft_dir / rel_p
                    try:
                        ui_src = ui_file.read_text(encoding="utf-8", errors="ignore")
                    except OSError:
                        ui_src = ""
                    for bm in _DETECTED_BRIDGE_METHODS:
                        if bm in ui_src:
                            referenced_bridge_methods.add(bm)

                    # WHTEST-1514：fail-closed 拦截内联脚本（见模块顶部的正则说明）。
                    # 先剥掉 HTML 注释再扫，避免把注释里的示例代码误报成内联脚本。
                    if rel_p.lower().endswith((".html", ".htm")):
                        ui_no_comments = _HTML_COMMENT_RE.sub("", ui_src)
                        if _INLINE_SCRIPT_TAG_RE.search(ui_no_comments):
                            errs.append(
                                f"{rel_p}: 检测到内联 <script> 代码块。平台以 CSP script-src 'self' 下发插件页面，"
                                "内联脚本安装后会被浏览器拦截（预览正常、装上无效）；请把 JS 拆到独立 .js 文件，"
                                '在 HTML 中以 <script src="app.js" defer></script> 外链引入。'
                            )
                        if _INLINE_EVENT_ATTR_RE.search(ui_no_comments):
                            errs.append(
                                f"{rel_p}: 检测到内联事件属性（on*）。CSP 禁止内联事件处理，安装后绑定会失效；"
                                "请在 .js 文件中改用 addEventListener 绑定事件。"
                            )

            if parsed.client is not None and referenced_bridge_methods:
                missing_methods = sorted(
                    bm
                    for bm in referenced_bridge_methods
                    if not is_t2_bridge_method_allowed(
                        bm,
                        allowlist,
                        http_method="GET" if bm in ("plugin.store.get", "plugin.store.list") else "POST",
                    )
                )
                if missing_methods:
                    warns.append(
                        "检测到前端代码引用了宿主桥接方法 "
                        + ", ".join(missing_methods)
                        + "，但未在 client.apiAllowlist 中声明对应方法或作用域，安装后调用将返回 403 plugin_bridge_method_denied。"
                    )
                if any(bm.startswith("plugin.store.") for bm in referenced_bridge_methods) and not any(
                    str(cap).startswith("data:store:") for cap in parsed.capabilities
                ):
                    warns.append(
                        "检测到前端代码调用 plugin.store.*，但清单未声明 capabilities: [data:store:custom]，安装后调用将返回 403 plugin_store_capability_denied。"
                    )

            if parsed.tier == "T1":
                try:
                    resolve_draft_t1_python_target(parsed, draft_dir)
                except KernelError as exc:
                    errs.append(exc.message)

            return parsed, errs, warns, entry_rel, allowlist, ""

        manifest, errors, warnings, client_entry, api_allowlist, static_audit_code = (
            await asyncio.to_thread(_static_check)
        )
        t1_smoke: dict[str, Any] | None = None

        if manifest is None:
            raw_pid = str(meta.get("pluginId") or "").strip()
            safe_pid = raw_pid if PLUGIN_ID_RE.match(raw_pid) else ""
            raw_tier = str(meta.get("tier") or "").strip()
            safe_tier = raw_tier if raw_tier in ("T0", "T1", "T2") else ""
            self._record_draft_security_audit(
                tenant_id=tenant_id,
                actor=user_id,
                draft_id=meta["id"],
                plugin_id=safe_pid,
                tier=safe_tier,
                stage="validate",
                decision="deny",
                reason=static_audit_code or "manifest_invalid",
            )
        elif errors:
            self._record_draft_security_audit(
                tenant_id=tenant_id,
                actor=user_id,
                draft_id=meta["id"],
                plugin_id=manifest.id,
                tier=manifest.tier,
                stage="validate",
                decision="deny",
                reason=errors[0],
            )
        elif manifest is not None and manifest.tier == "T1":
            t1_smoke = await self._run_t1_smoke_test(
                manifest,
                draft_dir,
                tenant_id=tenant_id,
                smoke_action=smoke_action,
                smoke_payload=smoke_payload,
            )
            smoke_ok = bool(t1_smoke.get("ok"))
            if not smoke_ok:
                errors.append(f"T1 冒烟测试失败：{t1_smoke.get('error') or 'worker handshake failed'}")
            self._record_draft_security_audit(
                tenant_id=tenant_id,
                actor=user_id,
                draft_id=meta["id"],
                plugin_id=manifest.id,
                tier=manifest.tier,
                stage="validate_t1_smoke",
                decision="allow" if smoke_ok else "deny",
                reason="t1_smoke_passed" if smoke_ok else str(t1_smoke.get("error") or "t1_smoke_failed"),
            )
        elif manifest is not None:
            self._record_draft_security_audit(
                tenant_id=tenant_id,
                actor=user_id,
                draft_id=meta["id"],
                plugin_id=manifest.id,
                tier=manifest.tier,
                stage="validate",
                decision="allow",
                reason="static_validated",
            )

        from wharttest_services import derive_manifest_nav_placement

        valid = manifest is not None and len(errors) == 0
        mounts = _extract_mounts(manifest) if manifest is not None else {"pages": [], "slots": [], "aiTools": []}
        plugin_scope = derive_manifest_nav_placement(manifest)["scope"] if manifest is not None else "platform"
        validation_record = {
            "valid": valid,
            "errors": errors,
            "warnings": warnings,
            "t1Smoke": t1_smoke,
            "clientEntry": client_entry,
            "apiAllowlist": api_allowlist,
            "mounts": mounts,
            "pluginScope": plugin_scope,
            "checkedAt": _now_iso(),
        }
        updated_meta = await asyncio.to_thread(
            self._upsert_draft_meta_sync,
            {
                "id": meta["id"],
                "tenant_id": meta["tenantId"],
                "owner_user_id": meta["ownerUserId"],
                "session_id": meta["sessionId"],
                "plugin_id": manifest.id if manifest else meta["pluginId"],
                "name": manifest.name if manifest else meta["name"],
                "version": manifest.version if manifest else meta["version"],
                "tier": manifest.tier if manifest else meta["tier"],
                "status": "validated" if valid else "invalid",
                "validation_json": json.dumps(validation_record, ensure_ascii=False),
                "created_at": meta["createdAt"],
                "updated_at": _now_iso(),
            },
        )
        preview = await self._enrich_preview_payload_async(
            updated_meta,
            files,
            user_id=user_id,
            tenant_id=tenant_id,
        )
        return {
            "ok": valid,
            "draftId": meta["id"],
            "valid": valid,
            "errors": errors,
            "warnings": warnings,
            "t1Smoke": t1_smoke,
            "draftPreview": preview,
        }

    def _record_draft_security_audit(
        self,
        *,
        tenant_id: str,
        actor: str,
        draft_id: str,
        plugin_id: str,
        tier: str,
        stage: str,
        decision: str,
        reason: str,
    ) -> None:
        """统一记录草稿校验/冒烟执行与安装的信任决策审计事件。"""
        clipped_reason = str(reason or "")[:240]
        clean_pid = str(plugin_id or "").strip()
        action_target = clean_pid or draft_id
        self._rt.core.audit.record(
            tenant_id=tenant_id,
            actor=actor,
            action=f"plugin.draft.{stage} {action_target}",
            resource=draft_id,
            plugin_id=clean_pid or None,
            decision=decision,
            reason=clipped_reason,
        )
        self._rt._record_event(
            {
                "event": f"plugin.draft.{stage}",
                "draftId": draft_id,
                "plugin": clean_pid,
                "tier": tier,
                "decision": decision,
                "reason": clipped_reason,
            }
        )

    async def _run_t1_smoke_test(
        self,
        manifest: PluginManifest,
        draft_dir: Path,
        *,
        tenant_id: str = "t-1",
        smoke_action: str | None = None,
        smoke_payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        # 草稿尚未安装授信：严禁接入线上 plugin_kv_store，且能力位固定为空列表。
        # 密封原语与线上 spawn 同一解析器：冒烟 worker 同样拿到按插件派生的密钥（WHTEST-827）。
        supervisor = T1Supervisor(
            data_store=None,
            python_resolver=self._rt.plugin_runtime_env.python_executable,
            seal_key_resolver=self._rt.plugin_seal_key_resolver,
        )
        sandbox_dir: tempfile.TemporaryDirectory[str] | None = None
        isolated_root: Path | None = None
        try:
            python_exec = supervisor.resolve_python()
            target_kind, target_value, extra_args = resolve_draft_t1_python_target(manifest, draft_dir)
            sandbox_dir, argv, isolated_root = prepare_t1_smoke_sandbox(
                python_executable=python_exec,
                draft_dir=draft_dir,
                target_kind=target_kind,
                target_value=target_value,
                extra_args=extra_args,
            )
            client = await asyncio.wait_for(
                supervisor.spawn_stdio_worker(
                    manifest.id,
                    argv,
                    cwd=draft_dir.resolve(),
                    capabilities=[],
                    tenant=tenant_id,
                    api_version=manifest.api_version,
                    plugin_version=manifest.version,
                    isolated_root=isolated_root,
                ),
                timeout=T1_SMOKE_TIMEOUT_SECONDS,
            )
            health_res = await asyncio.wait_for(client.health(), timeout=T1_SMOKE_TIMEOUT_SECONDS)
            invoke_res: Any = None
            if smoke_action:
                invoke_res = await asyncio.wait_for(
                    client.invoke(
                        smoke_action,
                        smoke_payload or {},
                        tenant=tenant_id,
                        timeout=T1_SMOKE_TIMEOUT_SECONDS,
                    ),
                    timeout=T1_SMOKE_TIMEOUT_SECONDS + 1.0,
                )
            return {
                "ok": True,
                "python": python_exec,
                "hello": client.hello_result.model_dump(by_alias=True) if client.hello_result else {},
                "health": health_res,
                "invoke": invoke_res,
            }
        except Exception as exc:  # noqa: BLE001 - 冒烟异常转换为结构化校验失败返回给调用方
            await supervisor.stop_all()
            stderr_summary = supervisor.last_stderr_summary(manifest.id)
            if stderr_summary:
                stderr_summary = stderr_summary.replace(str(draft_dir.resolve()), "<draft>")
                if isolated_root is not None:
                    stderr_summary = stderr_summary.replace(str(isolated_root), "<sandbox>")
            err_msg = _short(exc)
            if stderr_summary and stderr_summary not in err_msg:
                err_msg = f"{err_msg} (stderr: {stderr_summary})"[:500]
            out: dict[str, Any] = {"ok": False, "error": err_msg}
            if stderr_summary:
                out["stderr"] = stderr_summary
            return out
        finally:
            await supervisor.stop_all()
            if sandbox_dir is not None:
                sandbox_dir.cleanup()

    def _build_draft_zip_bytes(
        self,
        draft_dir: Path,
        *,
        override_version: str | None = None,
    ) -> tuple[str, str, bytes]:
        manifest_path = draft_dir / "wharttest.plugin.yaml"
        raw = yaml.load(manifest_path.read_text(encoding="utf-8"), Loader=_NoAliasSafeLoader)
        if not isinstance(raw, dict):
            raise ServiceError("invalid_manifest", "草稿清单格式无效。", http_status=400)
        normalized = dict(raw)
        normalized.setdefault("distribution", "source")
        if override_version:
            normalized["version"] = override_version

        files = self._list_dir_files(draft_dir)
        hasher = hashlib.sha256()
        for item in files:
            if item["path"] == "wharttest.plugin.yaml":
                continue
            hasher.update(item["path"].encode("utf-8"))
            hasher.update(b"\x00")
            hasher.update((draft_dir / item["path"]).read_bytes())
        checksum = f"sha256:{hasher.hexdigest()}"
        src_spec = dict(normalized.get("source") or {})
        src_spec.setdefault("repo", "local://plugin-builder")
        src_spec.setdefault("ref", "draft")
        src_spec["checksum"] = checksum
        normalized["source"] = src_spec

        manifest = PluginManifest.model_validate(normalized)
        manifest_yaml = yaml.safe_dump(normalized, allow_unicode=True, sort_keys=False).encode("utf-8")

        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("wharttest.plugin.yaml", manifest_yaml)
            for item in files:
                if item["path"] == "wharttest.plugin.yaml":
                    continue
                zf.writestr(item["path"], (draft_dir / item["path"]).read_bytes())
        return manifest.id, manifest.version, buf.getvalue()

    async def install_draft_async(
        self,
        draft_id: str,
        *,
        tenant_id: str,
        user_id: str,
        enable: bool = True,
    ) -> dict[str, Any]:
        validation = await self.validate_and_test_draft_async(
            draft_id,
            tenant_id=tenant_id,
            user_id=user_id,
        )
        if not validation["valid"]:
            raise ServiceError(
                "draft_validation_failed",
                "草稿未通过校验，无法安装：" + "; ".join(validation["errors"][:3]),
                data={"errors": validation["errors"]},
                http_status=400,
            )

        meta = await asyncio.to_thread(self._get_draft_meta_sync, draft_id, tenant_id=tenant_id)
        draft_dir = self._draft_dir(meta["id"])
        pid = str(meta["pluginId"])
        ver = str(meta["version"])
        existing_pkg = self._rt.installed_packages.get(pid)
        known_versions: set[str] = set()
        if existing_pkg:
            active_v = str(existing_pkg.get("activeVersion") or "").strip()
            if active_v:
                known_versions.add(active_v)
            for v_item in existing_pkg.get("versions") or []:
                if str(v_item or "").strip():
                    known_versions.add(str(v_item).strip())
        if self._rt.plugins_dir is not None:
            local_meta = await asyncio.to_thread(load_local_package_meta, self._rt.plugins_dir, pid)
            if isinstance(local_meta, dict):
                local_active = str(local_meta.get("activeVersion") or "").strip()
                if local_active:
                    known_versions.add(local_active)
                for v_item in local_meta.get("versions") or []:
                    if str(v_item or "").strip():
                        known_versions.add(str(v_item).strip())
        override_ver: str | None = None
        if known_versions:
            highest_ver = max(known_versions, key=_semver_sort_key)
            if _semver_sort_key(ver) <= _semver_sort_key(highest_ver) or ver in known_versions:
                base_ver = highest_ver if _semver_sort_key(ver) <= _semver_sort_key(highest_ver) else ver
                candidate_ver = _bump_patch_version(base_ver)
                while candidate_ver in known_versions or _semver_sort_key(candidate_ver) <= _semver_sort_key(highest_ver):
                    candidate_ver = _bump_patch_version(candidate_ver)
                override_ver = candidate_ver

        pid, final_ver, zip_bytes = await asyncio.to_thread(
            self._build_draft_zip_bytes,
            draft_dir,
            override_version=override_ver,
        )
        installed = await self._rt.install_offline_archive(
            f"{pid}-{final_ver}.zip",
            zip_bytes,
            plugin_id=pid,
            version=final_ver,
        )
        effective_enabled = bool(installed.get("enabled", False))
        if enable and not effective_enabled:
            # 复用官方市场启用事务（内含插件锁与 rt.lock，同步更新 meta.json、installed_packages、market_state 并在激活失败时回滚）
            enable_res = await self._rt.batch_operate_plugins("enable", [pid])
            if not enable_res.get("ok"):
                failures = enable_res.get("failed") or []
                reason = (
                    str(failures[0].get("reason") or "插件启用失败")
                    if failures and isinstance(failures[0], dict)
                    else "插件启用失败"
                )
                raise ServiceError("plugin_activation_failed", reason, http_status=400)
            effective_enabled = True
            installed = {**installed, "enabled": True}
            await self._rt.persist_state_async()
            self._record_draft_security_audit(
                tenant_id=tenant_id,
                actor=user_id,
                draft_id=meta["id"],
                plugin_id=pid,
                tier=str(meta["tier"] or "T2"),
                stage="enable_unsigned",
                decision="allow",
                reason=f"explicitly enabled unsigned source draft version={final_ver}",
            )
        else:
            await self._rt.persist_state_async()

        if final_ver != ver:
            def _sync_manifest_version() -> None:
                manifest_path = draft_dir / "wharttest.plugin.yaml"
                if not manifest_path.is_file():
                    return
                raw = yaml.load(manifest_path.read_text(encoding="utf-8"), Loader=_NoAliasSafeLoader)
                if isinstance(raw, dict):
                    raw["version"] = final_ver
                    manifest_path.write_text(
                        yaml.safe_dump(raw, allow_unicode=True, sort_keys=False),
                        encoding="utf-8",
                    )

            await asyncio.to_thread(_sync_manifest_version)

        await asyncio.to_thread(
            self._upsert_draft_meta_sync,
            {
                "id": meta["id"],
                "tenant_id": meta["tenantId"],
                "owner_user_id": meta["ownerUserId"],
                "session_id": meta["sessionId"],
                "plugin_id": pid,
                "name": meta["name"],
                "version": final_ver,
                "tier": meta["tier"],
                "status": "installed",
                "validation_json": json.dumps(meta["validation"], ensure_ascii=False),
                "created_at": meta["createdAt"],
                "updated_at": _now_iso(),
            },
        )
        self._record_draft_security_audit(
            tenant_id=tenant_id,
            actor=user_id,
            draft_id=meta["id"],
            plugin_id=pid,
            tier=str(meta["tier"] or "T2"),
            stage="install",
            decision="allow",
            reason=f"installed version={final_ver} enabled={effective_enabled}",
        )
        return {
            "ok": True,
            "draftId": meta["id"],
            "pluginId": pid,
            "version": final_ver,
            "enabled": effective_enabled,
            "upgraded": bool(existing_pkg),
            "installed": installed,
        }

    async def export_installed_plugin_zip_async(self, plugin_id: str) -> tuple[str, bytes]:
        pid, ver, target_dir = self._resolve_installed_plugin_dir(plugin_id)

        def _zip_dir() -> bytes:
            files = self._list_dir_files(target_dir)
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                for item in files:
                    zf.writestr(item["path"], (target_dir / item["path"]).read_bytes())
            return buf.getvalue()

        data = await asyncio.to_thread(_zip_dir)
        filename = f"{pid}-{ver}.zip"
        return filename, data
