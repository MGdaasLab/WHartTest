"""仓库根与运行期资产目录（packs / docs / web dist）的唯一解析入口。

为什么不再用 `Path(__file__).resolve().parents[N]`：

    那是「相对包文件往上数父目录」的启发式，只在 editable 安装（包文件就落在源码树里）时
    成立。非 editable 安装（Dockerfile 里的 `uv pip install --system`）中包文件落在
    site-packages，同一个表达式指到 `/usr/local`：packs 全部找不到（启动报
    profile_not_found）、前端 dist 与 docs 注册表同样指到不存在的路径。根目录必须由显式
    约定（环境变量 / 标记文件 / 部署根）确定，不能靠安装位置猜。

`resolve_repo_root` 的解析优先级（前者命中即返回）：

    1. `WHARTTEST_ROOT`：显式覆盖，运维口径最高。目录不存在、或缺少方案包目录
       （`packs/pack-base/wharttest.pack.yml`）时直接抛 `RootPathError` —— 配错了必须
       立刻可见，不能悄悄回落到别的路径后变成「进程起来了但少了东西」。
    2. 从调用方包文件位置向上探测：只有同时存在 `packs/pack-base/wharttest.pack.yml` 与
       `docs/PERMISSION-REGISTRY.yaml` 的目录才算仓库根（editable / 源码运行形态）。
    3. 从 CWD 向上探测同一组标记：容器里 WORKDIR=/app、包却在 site-packages 时由这一步命中。
    4. 常见部署根（默认 `/app`）：镜像里显式声明的根目录。
    5. 旧 `parents[N]` 兜底：仅当它确实带标记（editable 源码树）时采用。非 editable 安装下
       它正是 site-packages 的上一级，标记缺失 → 抛 `RootPathError`，绝不再拿它当根。

docs 目录与前端 dist 支持独立环境变量覆盖（`WHARTTEST_DOCS_DIR` / `WHARTTEST_WEB_DIST_DIR`）：
镜像可以把 docs 单独挂载，前端产物也可以来自不同的构建阶段。
"""

from __future__ import annotations

import logging
import os
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path

logger = logging.getLogger("wharttest.paths")

ROOT_ENV = "WHARTTEST_ROOT"
DOCS_DIR_ENV = "WHARTTEST_DOCS_DIR"
WEB_DIST_DIR_ENV = "WHARTTEST_WEB_DIST_DIR"

# 仓库根标记：方案包与权限注册表同时存在才算（只认目录名容易被同名的无关目录骗过）。
PACK_ROOT_MARKER = Path("packs") / "pack-base" / "wharttest.pack.yml"
DOCS_ROOT_MARKER = Path("docs") / "PERMISSION-REGISTRY.yaml"

DEFAULT_DEPLOY_ROOTS: tuple[Path, ...] = (Path("/app"),)
_WEB_DIST_RELATIVE_CANDIDATES = (Path("apps") / "web" / "dist", Path("web") / "dist")


class RootPathError(RuntimeError):
    """根目录 / 资产目录无法确定或显式配置不可用（消息里带可操作的下一步）。"""


def looks_like_root(candidate: Path) -> bool:
    """判断目录是否是仓库根：packs 方案包与 docs 注册表同时存在。"""
    try:
        return (candidate / PACK_ROOT_MARKER).is_file() and (
            candidate / DOCS_ROOT_MARKER
        ).is_file()
    except OSError:
        return False


def _ancestors(start: Path) -> Iterable[Path]:
    """从 start（目录或文件）开始，依次给出自己与全部父目录。"""
    try:
        current = start.resolve()
    except OSError:
        return
    if current.is_file():
        current = current.parent
    yield current
    yield from current.parents


def _env_path(environ: Mapping[str, str], name: str) -> Path | None:
    raw = str(environ.get(name, "") or "").strip()
    return Path(raw).expanduser() if raw else None


def _explicit_dir(environ: Mapping[str, str], name: str) -> Path | None:
    """读取显式目录环境变量；目录不存在时抛错而不是静默忽略。"""
    path = _env_path(environ, name)
    if path is None:
        return None
    if not path.is_dir():
        raise RootPathError(f"{name}={path} 不存在或不是目录：请检查挂载路径，或删掉该环境变量改用自动探测")
    return path.resolve()


def resolve_repo_root(
    *,
    package_file: str | Path,
    editable_parents: int,
    cwd: Path | None = None,
    environ: Mapping[str, str] | None = None,
    deploy_roots: Sequence[Path] = DEFAULT_DEPLOY_ROOTS,
) -> Path:
    """按「显式环境变量 → 包文件向上 → CWD 向上 → 部署根 → 旧 parents[N]」定位仓库根。

    `editable_parents` 是旧 `Path(__file__).resolve().parents[N]` 的 N（server 侧 5、
    contracts 侧 4），只作为最后一档兜底，而且必须自己带标记才会被采用。
    """
    env = os.environ if environ is None else environ
    package_path = Path(package_file).resolve()

    explicit = _explicit_dir(env, ROOT_ENV)
    if explicit is not None:
        if not (explicit / PACK_ROOT_MARKER).is_file():
            raise RootPathError(
                f"{ROOT_ENV}={explicit} 下找不到方案包 {PACK_ROOT_MARKER.as_posix()}："
                "该目录不是有效仓库根（镜像里应指向 COPY 了 packs/ 的目录，例如 /app）"
            )
        if not (explicit / DOCS_ROOT_MARKER).is_file():
            # docs 允许单独挂载（WHARTTEST_DOCS_DIR），只告警不阻断启动。
            logger.warning(
                "%s=%s 下找不到 %s：docs 注册表可能单独挂载，必要时设置 %s",
                ROOT_ENV,
                explicit,
                DOCS_ROOT_MARKER.as_posix(),
                DOCS_DIR_ENV,
            )
        return explicit

    probe_starts = (package_path, Path.cwd() if cwd is None else cwd)
    for start in probe_starts:
        for candidate in _ancestors(start):
            if looks_like_root(candidate):
                return candidate

    for deploy_root in deploy_roots:
        try:
            if looks_like_root(deploy_root):
                return deploy_root.resolve()
        except OSError:
            continue

    # 旧行为兜底：editable 安装时这就是源码树根；非 editable 安装时是 site-packages
    # 的上一级，标记缺失，于是落到下面的显式报错，而不是把 /usr/local 当根。
    parents = package_path.parents
    if editable_parents < len(parents):
        legacy = parents[editable_parents]
        if looks_like_root(legacy):
            return legacy

    raise RootPathError(
        "无法定位 WHartTest 仓库根：没有设置 "
        f"{ROOT_ENV}，从包文件 {package_path} 与工作目录向上都找不到 "
        f"{PACK_ROOT_MARKER.as_posix()} + {DOCS_ROOT_MARKER.as_posix()}，"
        f"部署根 {', '.join(str(item) for item in deploy_roots) or '(空)'} 也不匹配。"
        f"容器部署请显式设置 {ROOT_ENV}=/app；源码运行请从仓库根启动。"
    )


def resolve_docs_dir(
    root: Path,
    *,
    environ: Mapping[str, str] | None = None,
) -> Path:
    """返回 docs 目录：`WHARTTEST_DOCS_DIR` 覆盖优先，否则用仓库根下的 docs/。"""
    env = os.environ if environ is None else environ
    explicit = _explicit_dir(env, DOCS_DIR_ENV)
    return explicit if explicit is not None else root / "docs"


def resolve_web_dist_dir(
    root: Path,
    *,
    environ: Mapping[str, str] | None = None,
) -> Path:
    """返回前端构建产物目录：`WHARTTEST_WEB_DIST_DIR` 覆盖优先，否则按仓库布局探测。

    默认布局是 `apps/web/dist`（Vite 输出）；`web/dist` 只为兼容旧布局。都没有时返回
    默认位置，由调用方决定「未构建时给构建提示页」（见 app.py 的 _spa_document）。
    """
    env = os.environ if environ is None else environ
    explicit = _explicit_dir(env, WEB_DIST_DIR_ENV)
    if explicit is not None:
        return explicit
    for relative in _WEB_DIST_RELATIVE_CANDIDATES:
        candidate = root / relative
        try:
            if candidate.is_dir():
                return candidate
        except OSError:
            continue
    return root / _WEB_DIST_RELATIVE_CANDIDATES[0]
