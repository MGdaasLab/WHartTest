"""项目级内置插件的版本范围只认宿主（ONES WHTEST-944）：页面不自带「当前版本 / 全部版本」开关，
范围取自 T2 桥 host.context 的 versionScope（'all' / 'version'；旧宿主不带这个字段时按 'version'）。

接口测试插件（api-testing）已重写为 React（frontend/），没有 ui/ 目录：静态钉子改扫
frontend/index.html 与 frontend/src 下的 TS/TSX 源码（React 页面不渲染任何旧的作用域切换
id），versionScope 由 frontend/src/hooks/useHost.tsx 从宿主上下文读入。
"""
from __future__ import annotations

from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
PLUGINS = ("requirements", "test-cases", "api-testing", "ui-automation")
REMOVED_IDS = (
    'id="scopeSwitch"',
    'id="versionScopeSwitch"',
    'id="scopeCurrentBtn"',
    'id="scopeAllBtn"',
    'id="docVersionScopeSwitch"',
    'id="docScopeCurrentBtn"',
    'id="docScopeAllBtn"',
)
REMOVED_REFS = (
    "scopeSwitch",
    "versionScopeSwitch",
    "scopeCurrentBtn",
    "scopeAllBtn",
    "scopeVersionName",
    "docVersionScopeSwitch",
    "docScopeCurrentBtn",
    "docScopeAllBtn",
    "switchVersionScope",
)


def _page_dir(plugin: str) -> Path:
    plugin_dir = REPO_ROOT / "bundled-plugins" / plugin
    if plugin == "test-cases":
        return plugin_dir / "frontend" / "dist"
    if plugin == "api-testing":
        # React 重写后源码即钉子：入口 HTML 在 frontend/，逻辑在 frontend/src。
        return plugin_dir / "frontend" / "src"
    if plugin == "requirements":
        return plugin_dir / "frontend"
    if plugin == "ui-automation":
        # 重构后的 React 前端：入口读构建产物 dist/index.html（本地 / 镜像 web 阶段构建），
        # 版本范围逻辑在源码 frontend/src/hooks/useHost.tsx。
        return plugin_dir / "frontend" / "dist"
    return plugin_dir / "ui"


def _html(plugin: str) -> str:
    if plugin == "api-testing":
        return (REPO_ROOT / "bundled-plugins" / plugin / "frontend" / "index.html").read_text(
            encoding="utf-8"
        )
    return (_page_dir(plugin) / "index.html").read_text(encoding="utf-8")


def _scripts(plugin: str) -> str:
    directory = _page_dir(plugin)
    if plugin == "api-testing":
        return "\n".join(
            path.read_text(encoding="utf-8")
            for path in sorted(directory.glob("**/*.ts*"))
        )
    return "\n".join(
        path.read_text(encoding="utf-8") for path in sorted(directory.glob("*.js"))
    )


@pytest.mark.parametrize("plugin", PLUGINS)
def test_bundled_project_plugins_take_the_version_scope_from_the_host(plugin: str) -> None:
    html = _html(plugin)
    for gone in REMOVED_IDS:
        assert gone not in html, (plugin, gone)
    scripts = _scripts(plugin)
    for gone in REMOVED_REFS:
        assert gone not in scripts, (plugin, gone)
    app_path = _page_dir(plugin) / "app.js"
    version_source = (
        app_path.read_text(encoding="utf-8")
        if app_path.exists()
        else (
            REPO_ROOT / "bundled-plugins" / plugin / "frontend" / "src" / "hooks" / "useHost.tsx"
        ).read_text(encoding="utf-8")
    )
    assert "versionScope" in version_source, plugin
