"""Shared constants, solution pack registry, manifest helpers, and HTTP route invoker for PlatformRuntime."""

from __future__ import annotations

import asyncio
import inspect
import logging
import os
from pathlib import Path
from typing import Any

from wharttest_contracts import PluginManifest, ServiceError, resolve_repo_root

logger = logging.getLogger("wharttest_server.runtime")

# 仓库根走 wharttest_contracts.paths 的共享解析（显式环境变量 → 包文件/CWD 标记探测 →
# 部署根 /app → 旧 parents[N] 兜底）。这里只给一个旧写法深度：runtime/common.py 位于
# apps/server/src/wharttest_server/runtime/，旧表达式是 parents[5]。
MONOREPO_ROOT = resolve_repo_root(package_file=__file__, editable_parents=5)
PACKS_DIR = MONOREPO_ROOT / "packs"
BUNDLED_PLUGINS_DIR_ENV = "WHARTTEST_BUNDLED_PLUGINS_DIR"
_CONTAINER_APP_DIR = Path("/app")


def resolve_default_bundled_plugins_dir(
    *,
    monorepo_root: Path | None = None,
    cwd: Path | None = None,
    app_dir: Path | None = None,
) -> Path:
    """Discover bundled-plugins across editable monorepo and wheel/container layouts.

    In non-editable wheel installs (e.g. Docker `uv pip install --system`),
    `MONOREPO_ROOT` resolves to `/usr/local` rather than `/app`. Probe candidate
    locations in deterministic priority order so pre-installed plugins work out of
    the box even without `WHARTTEST_BUNDLED_PLUGINS_DIR`.
    """
    repo_root = monorepo_root if monorepo_root is not None else MONOREPO_ROOT
    working_dir = cwd if cwd is not None else Path.cwd()
    container_root = app_dir if app_dir is not None else _CONTAINER_APP_DIR
    candidates = (
        repo_root / "bundled-plugins",
        working_dir / "bundled-plugins",
        container_root / "bundled-plugins",
    )
    for candidate in candidates:
        try:
            if candidate.is_dir():
                return candidate.resolve()
        except OSError:
            continue
    return repo_root / "bundled-plugins"


BUNDLED_PLUGINS_DIR = resolve_default_bundled_plugins_dir()

# Host-level fallback permission point for plugin HTTP routes whose plugin declares no
# permission at all. Read on every request so operators can change it without a restart.
PLUGIN_ROUTE_FALLBACK_PERMISSION_ENV = "WHARTTEST_PLUGIN_ROUTE_FALLBACK_PERMISSION"


def _plugin_route_fallback_permission() -> str | None:
    """Return the configured host-level fallback permission for undeclared plugin routes."""
    value = str(os.environ.get(PLUGIN_ROUTE_FALLBACK_PERMISSION_ENV, "") or "").strip()
    return value or None


PACK_FILES: dict[str, Path] = {
    "pack-base": PACKS_DIR / "pack-base" / "wharttest.pack.yml",
    "pack-default": PACKS_DIR / "pack-default" / "wharttest.pack.yml",
    "pack-security": PACKS_DIR / "pack-security" / "wharttest.pack.yml",
    "pack-enterprise": PACKS_DIR / "pack-enterprise" / "wharttest.pack.yml",
    # Convenient short aliases
    "base": PACKS_DIR / "pack-base" / "wharttest.pack.yml",
    "default": PACKS_DIR / "pack-default" / "wharttest.pack.yml",
    "security": PACKS_DIR / "pack-security" / "wharttest.pack.yml",
    "enterprise": PACKS_DIR / "pack-enterprise" / "wharttest.pack.yml",
}

PACK_LABELS: dict[str, str] = {
    "pack-base": "基础底座包 (pack-base · 模块默认关闭)",
    "pack-default": "默认方案包 (pack-default)",
    "pack-security": "安全方案包 (pack-security)",
    "pack-enterprise": "企业全量包 (pack-enterprise)",
}


def _extract_manifest_entry_route(manifest: PluginManifest) -> tuple[str | None, str]:
    """Derive primary SPA route and label from manifest.client.slots if declared."""
    if not manifest.client or not manifest.client.slots:
        return None, ""
    for slot_name in ("page.route", "project.page.route", "nav.item", "project.nav.item"):
        for slot in manifest.client.slots:
            if slot.slot == slot_name and slot.path:
                return slot.path, slot.label or manifest.name
    return None, ""


def _collect_manifest_tags(manifest: PluginManifest) -> list[str]:
    tags: list[str] = []
    if manifest.client:
        for slot in manifest.client.slots:
            tag = f"{slot.slot}:{slot.id}"
            if tag not in tags:
                tags.append(tag)
    for item in [*manifest.provides, *manifest.capabilities]:
        if item not in tags:
            tags.append(item)
    return tags


async def _invoke_http_route_handler(handler: Any, req_ctx: dict[str, Any]) -> Any:
    """Call a plugin HTTP handler exactly once, choosing the supported call shape up front.

    签名探测只决定「怎么传参」，绝不包住调用本身：handler 自身抛错（包括 ValueError）
    必须原样上抛，不能在 except 分支里再调一次。支持的调用形态：

    - 无参数 -> handler()
    - 有位置参数（含 *args）-> handler(req_ctx)
    - 只有 **kwargs -> handler(req_ctx=req_ctx)
    - 单个关键字参数且名为 ctx / context / req_ctx -> handler(<name>=req_ctx)

    其余形态（位置参数与必填关键字混用、多个关键字参数等）无法安全推断，抛 501 明确报错，
    而不是等到运行期变成 500。编译扩展 / 内建函数无法内省签名，按宿主约定以单参调用。
    """

    def _call(*args: Any, **kwargs: Any) -> Any:
        # 同步 handler 一律丢到工作线程：插件里的阻塞实现（time.sleep / 同步 IO）不得
        # 卡住整个事件循环；async handler 保持直接 await。
        if inspect.iscoroutinefunction(handler):
            return handler(*args, **kwargs)
        return asyncio.to_thread(handler, *args, **kwargs)

    try:
        sig: inspect.Signature | None = inspect.signature(handler)
    except (TypeError, ValueError):
        result = _call(req_ctx)
        return await result if inspect.isawaitable(result) else result

    def _unsupported() -> ServiceError:
        name = getattr(handler, "__qualname__", None) or repr(handler)
        return ServiceError(
            "plugin_route_call_unsupported",
            (
                f"插件路由 handler {name} 的调用签名不受支持："
                "请声明 (req_ctx)、(ctx: dict)、(**kwargs) 或 () 之一"
            ),
            http_status=501,
        )

    params = list(sig.parameters.values())
    positional = [
        param
        for param in params
        if param.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    has_var_positional = any(param.kind is inspect.Parameter.VAR_POSITIONAL for param in params)
    has_var_keyword = any(param.kind is inspect.Parameter.VAR_KEYWORD for param in params)
    keyword_only = [param for param in params if param.kind is inspect.Parameter.KEYWORD_ONLY]

    if positional or has_var_positional:
        # 只支持「无参」或「单个位置参数收 req_ctx」；多个位置参数（且没有 *args）
        # 无法安全推断，明确 501 而不是运行期 500。
        if keyword_only or (len(positional) > 1 and not has_var_positional):
            raise _unsupported()
        result = _call(req_ctx)
    elif keyword_only:
        if (
            len(keyword_only) == 1
            and not has_var_keyword
            and keyword_only[0].name in ("ctx", "context", "req_ctx")
        ):
            result = _call(**{keyword_only[0].name: req_ctx})
        else:
            raise _unsupported()
    elif has_var_keyword:
        result = _call(req_ctx=req_ctx)
    else:
        result = _call()
    return await result if inspect.isawaitable(result) else result
