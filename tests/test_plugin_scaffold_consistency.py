"""create-plugin 包内模板与 devkit 模板源的一致性防漂移测试。

templates/ 随包提交进 git;同步动作在 create-plugin/scripts/sync-templates.mjs
(``npm run sync``)。任一侧改了模板而没同步,这里直接红——对齐两份排除清单时,
以 sync 脚本里的常量为准。
"""

from __future__ import annotations

import json
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
DEVKIT = REPO_ROOT / "plugin-devkit"
CREATE = DEVKIT / "create-plugin"

# 与 scripts/sync-templates.mjs 的 FRONTEND_EXCLUDES / BACKEND_EXCLUDES 保持一致
FRONTEND_EXCLUDES = {"README.md", "plugin.template.yaml", "node_modules", "dist", ".git"}
BACKEND_EXCLUDES = {"node_modules", ".venv", "__pycache__", ".pytest_cache", ".ruff_cache"}


def snapshot(root: Path, excludes: set[str]) -> dict[str, bytes]:
    output: dict[str, bytes] = {}
    if not root.is_dir():
        return output
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root)
        if any(part in excludes for part in rel.parts):
            continue
        if path.is_file():
            # 仓库统一存 LF;Windows 工作区的 devkit 源文件可能是 CRLF,比较前归一化,只抓内容漂移。
            output[rel.as_posix()] = path.read_bytes().replace(b"\r\n", b"\n")
    return output


def test_frontend_template_matches_scaffold() -> None:
    source = snapshot(DEVKIT / "frontend-scaffold", FRONTEND_EXCLUDES)
    packaged = snapshot(CREATE / "templates" / "frontend", FRONTEND_EXCLUDES)
    assert packaged == source, "templates/frontend 与 frontend-scaffold 漂移:跑 npm run sync"


def test_backend_template_matches_template_source() -> None:
    source = snapshot(DEVKIT / "backend-template", BACKEND_EXCLUDES)
    packaged = snapshot(CREATE / "templates" / "backend", BACKEND_EXCLUDES)
    assert packaged == source, "templates/backend 与 backend-template 漂移:跑 npm run sync"


def test_package_layout_is_complete() -> None:
    package = json.loads((CREATE / "package.json").read_text(encoding="utf-8"))
    assert package["bin"]["create-wharttest-plugin"]
    templates = CREATE / "templates"
    for name in ("README.md", "AGENTS.md", "docs/DEVELOPMENT.md", "gitignore", "frontend", "backend"):
        assert (templates / name).exists(), f"templates 缺少 {name}"
    # 模板里必须是占位符而不是某个真实插件 ID;替换只发生在生成时
    worker = (templates / "backend" / "worker.py").read_text(encoding="utf-8")
    assert "__PLUGIN_ID__" in worker
    assert "com.example" not in worker


def test_scaffold_source_has_no_leftover_scaffold_identity() -> None:
    """前端模板源不允许带 devkit 自己的插件身份(plugin.template.yaml 之外)。"""
    scaffold = DEVKIT / "frontend-scaffold"
    for path in (scaffold / "src").rglob("*"):
        if path.is_file() and path.suffix in {".ts", ".tsx", ".html", ".json"}:
            assert "com.example.scaffold" not in path.read_text(encoding="utf-8", errors="replace"), (
                f"{path} 里出现了脚手架清单专用 ID,前端代码不应依赖清单身份"
            )
