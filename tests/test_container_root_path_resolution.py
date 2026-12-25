"""回归：容器 / 非 editable 安装下的仓库根解析（profile_not_found 与前端失效的根因）。

原缺陷：`runtime/common.py` 用 `Path(__file__).resolve().parents[5]` 推仓库根，`app.py`
用 `parents[3] / "web"`、`registries.py` 用 `parents[4] / "docs"`。这些启发式只在 editable
安装（包文件落在源码树里）时成立；Dockerfile 里 `uv pip install --system` 把包装进
site-packages 后，它们分别指到 `/usr/local`、`/usr/local/lib/python3.12/web`、
`/usr/local/docs`，于是 PACKS_DIR 找不到 → 启动报 profile_not_found，前端 dist 与 docs
注册表也一起失联。

用例按真实容器形态复现：代码复制到 site-packages、资产放在 /app 样式目录，断言解析结果
落在部署根上，并断言「没有显式环境变量、又不在 editable 布局」时绝不再返回 site-packages
的上一级目录。
"""

from __future__ import annotations

import importlib.util
import logging
import shutil
from pathlib import Path
from types import ModuleType

import pytest
from wharttest_contracts.paths import (
    DOCS_DIR_ENV,
    ROOT_ENV,
    WEB_DIST_DIR_ENV,
    RootPathError,
    resolve_docs_dir,
    resolve_repo_root,
    resolve_web_dist_dir,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
SERVER_SRC = REPO_ROOT / "apps" / "server" / "src" / "wharttest_server"
CONTRACTS_SRC = REPO_ROOT / "packages" / "contracts" / "src" / "wharttest_contracts"
_CONTAINER_PACK_MARKER = Path("packs") / "pack-base" / "wharttest.pack.yml"
_CONTAINER_DOCS_MARKER = Path("docs") / "PERMISSION-REGISTRY.yaml"


def _write(path: Path, text: str = "x\n") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _container_root(tmp_path: Path) -> Path:
    """/app 样式部署根：packs / docs / apps/web/dist 全在根下。"""
    app = tmp_path / "app"
    _write(app / "packs" / "pack-base" / "wharttest.pack.yml", "id: pack-base\n")
    _write(app / "packs" / "pack-default" / "wharttest.pack.yml", "id: pack-default\n")
    _write(app / "docs" / "PERMISSION-REGISTRY.yaml", "schemaVersion: 1\npermissions: []\n")
    _write(app / "docs" / "SERVICE-REGISTRY.yaml", "schemaVersion: 1\nservices: []\n")
    _write(app / "apps" / "web" / "dist" / "app.html", "<!doctype html><div id=root></div>\n")
    (app / "apps" / "web" / "dist" / "assets").mkdir(parents=True, exist_ok=True)
    return app


def _site_packages(tmp_path: Path) -> Path:
    """模拟 `uv pip install --system` 的安装位置：代码在 site-packages，旁边没有任何仓库资产。"""
    site_packages = tmp_path / "usr" / "local" / "lib" / "python3.12" / "site-packages"
    site_packages.mkdir(parents=True, exist_ok=True)
    ignore = shutil.ignore_patterns("__pycache__", "*.pyc")
    shutil.copytree(SERVER_SRC, site_packages / "wharttest_server", ignore=ignore)
    shutil.copytree(CONTRACTS_SRC, site_packages / "wharttest_contracts", ignore=ignore)
    return site_packages


def test_container_layout_resolves_packs_docs_and_web_dist(tmp_path: Path) -> None:
    """非 editable 安装 + /app 布局：根、packs、docs、前端 dist 都落在部署根上。"""
    app = _container_root(tmp_path)
    site_packages = _site_packages(tmp_path)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()

    common_file = site_packages / "wharttest_server" / "runtime" / "common.py"
    registries_file = site_packages / "wharttest_contracts" / "registries.py"

    root = resolve_repo_root(
        package_file=common_file,
        # runtime/common.py 的旧表达式深度
        editable_parents=5,
        cwd=elsewhere,
        environ={},
        deploy_roots=(app,),
    )
    assert root == app.resolve()
    assert resolve_docs_dir(root, environ={}) == (app / "docs").resolve()
    web_dist = resolve_web_dist_dir(root, environ={})
    assert web_dist == (app / "apps" / "web" / "dist").resolve()
    assert (web_dist / "app.html").is_file()

    # contracts 侧（旧 parents[4]）走同一套解析，同样落在部署根，而不是 site-packages 上层。
    assert (
        resolve_repo_root(
            package_file=registries_file,
            editable_parents=4,
            cwd=elsewhere,
            environ={},
            deploy_roots=(app,),
        )
        == app.resolve()
    )

    # 缺陷形态：旧写法数出来的父目录根本不是部署根（这就是 /usr/local/packs 的来源）。
    assert common_file.resolve().parents[5] != app.resolve()
    assert registries_file.resolve().parents[4] != app.resolve()


def test_copied_server_module_resolves_via_workdir_markers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """端到端：site-packages 里的 common.py 在 WORKDIR=/app 下能自己找回部署根。"""
    app = _container_root(tmp_path)
    site_packages = _site_packages(tmp_path)
    common_file = site_packages / "wharttest_server" / "runtime" / "common.py"

    monkeypatch.chdir(app)  # 容器里 WORKDIR /app
    monkeypatch.delenv(ROOT_ENV, raising=False)
    monkeypatch.delenv(WEB_DIST_DIR_ENV, raising=False)
    monkeypatch.delenv(DOCS_DIR_ENV, raising=False)

    module = _load_module("t589_common_under_test", common_file)
    assert module.MONOREPO_ROOT == app.resolve()
    assert module.PACKS_DIR == (app / "packs").resolve()
    assert (module.PACKS_DIR / "pack-base" / "wharttest.pack.yml").is_file()


def test_non_editable_layout_without_env_never_falls_back_to_site_packages(
    tmp_path: Path,
) -> None:
    """没有 WHARTTEST_ROOT、也不在 editable 布局时：报明确错误，不静默用 site-packages 上层。"""
    site_packages = _site_packages(tmp_path)
    common_file = site_packages / "wharttest_server" / "runtime" / "common.py"
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()

    legacy_root = common_file.resolve().parents[5]
    assert not (legacy_root / _CONTAINER_PACK_MARKER).is_file()

    with pytest.raises(RootPathError) as excinfo:
        resolve_repo_root(
            package_file=common_file,
            editable_parents=5,
            cwd=elsewhere,
            environ={},
            deploy_roots=(),
        )
    message = str(excinfo.value)
    assert ROOT_ENV in message
    # 不是「拿 parents[5] 当根继续跑」，而是明确告诉运维去哪配根。
    assert "无法定位" in message


def test_explicit_root_env_wins_and_rejects_broken_values(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    app = _container_root(tmp_path)
    site_packages = _site_packages(tmp_path)
    common_file = site_packages / "wharttest_server" / "runtime" / "common.py"

    # 1) 显式环境变量优先于包文件 / CWD 探测
    other_repo = tmp_path / "other-repo"
    _write(other_repo / _CONTAINER_PACK_MARKER)
    _write(other_repo / _CONTAINER_DOCS_MARKER)
    assert (
        resolve_repo_root(
            package_file=common_file,
            editable_parents=5,
            cwd=other_repo,
            environ={ROOT_ENV: str(app)},
            deploy_roots=(),
        )
        == app.resolve()
    )

    # 2) 指向不存在的目录：明确报错，不回落到别的路径
    with pytest.raises(RootPathError, match=ROOT_ENV):
        resolve_repo_root(
            package_file=common_file,
            editable_parents=5,
            cwd=tmp_path,
            environ={ROOT_ENV: str(tmp_path / "missing")},
            deploy_roots=(),
        )

    # 3) 目录存在但缺方案包：同样是明确报错（这正是 profile_not_found 的成因）
    partial = tmp_path / "partial"
    partial.mkdir()
    with pytest.raises(RootPathError, match="pack-base"):
        resolve_repo_root(
            package_file=common_file,
            editable_parents=5,
            cwd=tmp_path,
            environ={ROOT_ENV: str(partial)},
            deploy_roots=(),
        )

    # 4) 只有 packs、docs 单独挂载：告警但不阻断启动
    pack_only = tmp_path / "pack-only"
    _write(pack_only / _CONTAINER_PACK_MARKER)
    with caplog.at_level(logging.WARNING, logger="wharttest.paths"):
        resolved = resolve_repo_root(
            package_file=common_file,
            editable_parents=5,
            cwd=tmp_path,
            environ={ROOT_ENV: str(pack_only)},
            deploy_roots=(),
        )
    assert resolved == pack_only.resolve()
    assert DOCS_DIR_ENV in caplog.text


def test_docs_and_web_dist_dir_env_overrides(tmp_path: Path) -> None:
    app = _container_root(tmp_path)

    mounted_docs = tmp_path / "mounted-docs"
    mounted_docs.mkdir()
    assert resolve_docs_dir(app, environ={DOCS_DIR_ENV: str(mounted_docs)}) == mounted_docs.resolve()
    with pytest.raises(RootPathError, match=DOCS_DIR_ENV):
        resolve_docs_dir(app, environ={DOCS_DIR_ENV: str(tmp_path / "missing-docs")})

    dist_elsewhere = tmp_path / "dist-elsewhere"
    dist_elsewhere.mkdir()
    assert (
        resolve_web_dist_dir(app, environ={WEB_DIST_DIR_ENV: str(dist_elsewhere)})
        == dist_elsewhere.resolve()
    )
    with pytest.raises(RootPathError, match=WEB_DIST_DIR_ENV):
        resolve_web_dist_dir(app, environ={WEB_DIST_DIR_ENV: str(tmp_path / "missing-dist")})


def test_source_checkout_defaults_still_point_at_repo_assets() -> None:
    """editable / 源码运行形态不回归：默认 docs 就是仓库里的 docs/。"""
    from wharttest_contracts.registries import default_docs_dir

    assert (REPO_ROOT / _CONTAINER_PACK_MARKER).is_file()
    assert default_docs_dir().resolve() == (REPO_ROOT / "docs").resolve()
    assert (default_docs_dir() / "PERMISSION-REGISTRY.yaml").is_file()


def test_dockerfile_declares_explicit_root_and_ships_built_web_dist() -> None:
    """Dockerfile 必须显式声明镜像根，并自带可用的前端产物（不再赌构建机先跑过 pnpm build）。"""
    dockerfile_text = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "WHARTTEST_ROOT=/app" in dockerfile_text
    assert "WHARTTEST_BUNDLED_PLUGINS_DIR=/app/bundled-plugins" in dockerfile_text
    for required in ("COPY packs ./packs", "COPY docs ./docs", "COPY apps ./apps"):
        assert required in dockerfile_text

    # 前端：镜像内构建 + 校验入口存在，避免静默产出没有前端的镜像。
    # 基础镜像经构建参数选取（CI 换成内网仓库里的同版本镜像），默认值仍钉在官方镜像上。
    assert "ARG NODE_IMAGE=node:22-slim" in dockerfile_text
    assert "ARG PYTHON_IMAGE=python:3.12-slim" in dockerfile_text
    assert "FROM ${NODE_IMAGE} AS web" in dockerfile_text
    assert "FROM ${PYTHON_IMAGE} AS base" in dockerfile_text
    assert "--filter @wharttest/web run build" in dockerfile_text
    assert "test -f apps/web/dist/app.html" in dockerfile_text
    assert "COPY --from=web /build/apps/web/dist ./apps/web/dist" in dockerfile_text

    # .dockerignore 不能把运行必需内容排掉
    dockerignore = (REPO_ROOT / ".dockerignore").read_text(encoding="utf-8")
    excluded = {
        line.strip()
        for line in dockerignore.splitlines()
        if line.strip() and not line.strip().startswith("#")
    }
    for required_asset in ("packs", "docs", "apps", "migrations", "bundled-plugins"):
        assert required_asset not in excluded
        assert f"/{required_asset}" not in excluded


def _load_module(name: str, path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module
