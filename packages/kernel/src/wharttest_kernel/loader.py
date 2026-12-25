from __future__ import annotations

import hashlib
import importlib
import importlib.machinery
import importlib.metadata
import logging
import re
import shutil
import sys
import zipfile
from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

import yaml
from wharttest_contracts import EntrySpec, PluginManifest, Profile

from .compose import compose_profile
from .errors import ManifestError
from .host import Plugin


@dataclass
class DoctorFinding:
    plugin_id: str
    severity: str  # "error" | "warning" | "info"
    code: str
    message: str


@dataclass
class DoctorReport:
    healthy: bool
    findings: list[DoctorFinding] = field(default_factory=list)
    service_providers: dict[str, str] = field(default_factory=dict)
    dependency_cycles: list[list[str]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "healthy": self.healthy,
            "serviceProviders": self.service_providers,
            "dependencyCycles": self.dependency_cycles,
            "findings": [
                {
                    "pluginId": f.plugin_id,
                    "severity": f.severity,
                    "code": f.code,
                    "message": f.message,
                }
                for f in self.findings
            ],
        }


_FORBIDDEN_BINARY_SOURCE_SUFFIXES = (".py", ".pyi", ".map", ".pyc", ".pyo")
_T2_SDK_V2_RE = re.compile(r"^(?:\^|~|>=)?\s*2(?:\.(?:\d+|x|\*)){0,2}(?:\s|$|-|<)")


def _is_supported_t2_sdk_spec(spec: str) -> bool:
    return bool(_T2_SDK_V2_RE.match(str(spec or "").strip()))

logger = logging.getLogger(__name__)


class _NoAliasSafeLoader(yaml.SafeLoader):
    """Safe YAML loader that rejects anchor aliases to mitigate alias-expansion bombs."""

    def compose_node(self, parent: Any, index: Any) -> Any:
        if self.check_event(yaml.AliasEvent):
            event = self.get_event()
            raise yaml.YAMLError(
                f"YAML aliases (*{event.anchor}) are not allowed in plugin manifests"
            )
        return super().compose_node(parent, index)


def _validate_client_entry(plugin_id: str, entry: str) -> bool:
    """Validate `client.entry` and return True when it is an external http(s) URL."""
    stripped = str(entry or "").strip()
    if (
        not stripped
        or any(ord(ch) < 32 for ch in stripped)
        or "\\" in stripped
        or stripped.startswith("//")
    ):
        raise ManifestError(
            f"Invalid T2 client.entry {entry!r}",
            plugin_id=plugin_id,
        )
    lower = stripped.lower()
    if lower.startswith(("http://", "https://")):
        parsed = urlsplit(stripped)
        if not parsed.netloc:
            raise ManifestError(
                f"Invalid external T2 client.entry URL {entry!r}",
                plugin_id=plugin_id,
            )
        return True
    prefix = stripped.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0]
    if ":" in prefix:
        raise ManifestError(
            f"Unsupported URL scheme in T2 client.entry {entry!r}",
            plugin_id=plugin_id,
        )
    decoded_full = unquote(stripped)
    if any(ord(ch) < 32 for ch in decoded_full) or "\\" in decoded_full or decoded_full.startswith("//"):
        raise ManifestError(
            f"Invalid T2 client.entry {entry!r}",
            plugin_id=plugin_id,
        )
    path_only = stripped.split("#", 1)[0].split("?", 1)[0]
    segments = [unquote(seg) for seg in path_only.split("/") if seg]
    if not segments or any(seg in (".", "..") or "\\" in seg or "\x00" in seg for seg in segments):
        raise ManifestError(
            f"Invalid relative T2 client.entry path {entry!r}",
            plugin_id=plugin_id,
        )
    return False


def _validate_entry_module_name(plugin_id: str, mod_name: str) -> None:
    """T0 `entry.python` must name a plain Python module inside the plugin directory.

    Rejects empty/absolute/traversal forms (`../x`, `/abs/x`, `a..b`, `a/b`, `.a`, `a.`)
    before any filesystem path is assembled from the manifest value.
    """
    invalid = (
        not mod_name
        or ".." in mod_name
        or "\\" in mod_name
        or "/" in mod_name
        or mod_name.startswith(".")
        or mod_name.endswith(".")
        or any(not segment.isidentifier() for segment in mod_name.split("."))
    )
    if invalid:
        raise ManifestError(
            f"Invalid T0 entry module {mod_name!r}: expected a dotted Python module name "
            "inside the plugin directory",
            plugin_id=plugin_id,
        )


def _ensure_within_plugin_dir(plugin_id: str, candidate: Path, directory: Path) -> Path:
    """Resolve `candidate` and reject anything escaping `directory` (e.g. via symlink)."""
    resolved = candidate.resolve()
    if not resolved.is_relative_to(directory):
        raise ManifestError(
            f"T0 entry {candidate.name!r} resolves outside the plugin directory {directory}",
            plugin_id=plugin_id,
        )
    return resolved


def _plugin_owner_root(directory: Path) -> Path:
    """Ownership root of a loaded plugin: plugins/<pid> (covers every versions/<v>)."""
    resolved = directory.resolve()
    if resolved.parent.name == "versions":
        return resolved.parent.parent
    return resolved


def _module_owned_by_plugin(
    module: Any,
    directory: Path,
) -> bool:
    """Whether a loaded module belongs to the plugin rooted at `directory`.

    Used before evicting a name from `sys.modules`: modules of another plugin (or of the
    host / Python stdlib builtins) must never be removed by name matching.
    """
    module_file = getattr(module, "__file__", None)
    if module_file:
        try:
            return Path(module_file).resolve().is_relative_to(directory)
        except (OSError, ValueError):
            return False
    # For PEP 420 namespace packages (__file__ is None), trust only if every search location
    # resides strictly inside `directory`. Built-ins/stdlib modules have no __path__ and return False.
    spec = getattr(module, "__spec__", None)
    locations = getattr(module, "__path__", None)
    if locations is None and spec is not None:
        locations = getattr(spec, "submodule_search_locations", None)
    if not locations:
        return False
    resolved_locs: list[Path] = []
    try:
        for loc in list(locations):
            resolved_locs.append(Path(str(loc)).resolve())
    except (OSError, TypeError, ValueError):
        return False
    return bool(resolved_locs) and all(loc.is_relative_to(directory) for loc in resolved_locs)


def _synthetic_plugin_prefix(plugin_id: str) -> str:
    """Return a collision-free sys.modules prefix for single-file T0 plugins."""
    safe_id = re.sub(r"[^a-zA-Z0-9_]", "_", plugin_id)
    digest = hashlib.sha256(plugin_id.encode("utf-8")).hexdigest()[:8]
    return f"_wharttest_plugin_{safe_id}_{digest}_"


def _prepare_t0_module_names(
    plugin_id: str,
    module_names: list[str],
    directory: Path,
    *,
    owner_root: Path | None = None,
) -> None:
    """Enforce fail-closed isolation before importing a T0 plugin's module names.

    Same-plugin modules from an earlier version/load are evicted so reloads pick up
    fresh code. Modules already registered by *another* plugin or the host fail
    immediately with ManifestError rather than mutating or corrupting sys.modules.
    """
    effective_root = owner_root or directory
    conflicts: list[str] = []
    same_owner: list[str] = []
    for name in module_names:
        module = sys.modules.get(name)
        if module is None:
            continue
        if _module_owned_by_plugin(module, effective_root):
            same_owner.append(name)
        else:
            conflicts.append(name)
    if conflicts:
        raise ManifestError(
            f"T0 top-level module {conflicts[0]!r} conflicts with an already-loaded module "
            "from another plugin or host",
            plugin_id=plugin_id,
        )
    for name in same_owner:
        sys.modules.pop(name, None)


_T1_SCRIPT_SUFFIXES = (".py", ".js", ".mjs", ".cjs", ".ts", ".sh")


def _resolve_t1_command(
    manifest: PluginManifest,
    directory: Path,
    *,
    python_executable: str | None = None,
) -> tuple[list[str], Path]:
    """Turn manifest.entry.command into a concrete argv spawned with cwd=plugin dir.

    T1 只允许按清单声明的 argv 起进程：解释器可以是 python / python3 / node 等（按 PATH
    解析，python 固定用当前解释器），脚本必须是插件目录内的相对路径；支持 -m 模块形态
    与任意附加参数。任何无法定位的可执行文件 / 脚本都抛 ManifestError（激活失败），
    不存在「注册占位服务就算成功」的兜底路径。
    """
    entry = manifest.entry
    raw_tokens = getattr(entry, "command", None) or []
    tokens = [str(token).strip() for token in raw_tokens if str(token).strip()]
    if not tokens:
        raise ManifestError(
            "T1 plugin must declare entry.command so the host can locate its worker",
            plugin_id=manifest.id,
        )
    root = directory.resolve()

    def _resolve_script(token: str) -> str:
        if token.startswith("/") or (len(token) >= 2 and token[1] == ":"):
            raise ManifestError(
                f"T1 entry.command 的脚本必须是插件目录内的相对路径: {token!r}",
                plugin_id=manifest.id,
            )
        candidate = (root / token).resolve()
        if not candidate.is_relative_to(root) or not candidate.is_file():
            raise ManifestError(
                f"T1 entry.command 指定的 worker 脚本不存在或越出插件目录: {token!r}",
                plugin_id=manifest.id,
            )
        return str(candidate)

    argv: list[str] = []
    program = tokens[0]
    if "/" in program or program.startswith(".") or program.endswith(_T1_SCRIPT_SUFFIXES):
        argv.append(_resolve_script(program))
    elif program in ("python", "python3") or program.startswith("python3."):
        argv.append(python_executable or sys.executable)
    else:
        located = shutil.which(program)
        if not located:
            raise ManifestError(
                f"T1 entry.command 指定的可执行文件不可用: {program!r}",
                plugin_id=manifest.id,
            )
        argv.append(located)

    expect_module = False
    for token in tokens[1:]:
        if token == "-m":
            argv.append(token)
            expect_module = True
            continue
        if expect_module:
            if not re.match(r"^[A-Za-z_][A-Za-z0-9_.]*$", token):
                raise ManifestError(
                    f"T1 entry.command 的 -m 模块名不合法: {token!r}",
                    plugin_id=manifest.id,
                )
            argv.append(token)
            expect_module = False
            continue
        if token.startswith("-"):
            argv.append(token)
            continue
        if token.endswith(_T1_SCRIPT_SUFFIXES) or "/" in token or token.startswith("."):
            argv.append(_resolve_script(token))
            continue
        argv.append(token)
    if expect_module:
        raise ManifestError("T1 entry.command 的 -m 缺少模块名", plugin_id=manifest.id)
    return argv, root


class PluginLoader:
    """Dual-source plugin loader & validator (CONTRACTS-v1 C6 & PLUGIN-ARCHITECTURE §4.4)."""

    def __init__(self, supported_api_versions: tuple[str, ...] = ("1.x", "1.0", "0.x")):
        self.supported_api_versions = supported_api_versions

    def load_manifest_file(self, path: Path) -> PluginManifest:
        try:
            raw = yaml.load(path.read_text(encoding="utf-8"), Loader=_NoAliasSafeLoader)
            return PluginManifest.model_validate(raw)
        except Exception as exc:
            raise ManifestError(f"Failed to parse manifest at {path}: {exc}") from exc

    def validate_manifest(self, manifest: PluginManifest) -> None:
        if manifest.api_version not in self.supported_api_versions:
            raise ManifestError(
                f"Incompatible apiVersion {manifest.api_version!r}; supported: {self.supported_api_versions}",
                plugin_id=manifest.id,
            )
        if manifest.client and manifest.client.entry:
            _validate_client_entry(manifest.id, manifest.client.entry)
        if manifest.tier == "T2":
            if not manifest.client or not manifest.client.entry:
                raise ManifestError("T2 plugin must declare client.entry", plugin_id=manifest.id)
            if manifest.client.runtime == "iframe" and not _is_supported_t2_sdk_spec(manifest.client.sdk):
                raise ManifestError(
                    f"T2 iframe plugin requires client.sdk ^2.0 (protocol v2); got {manifest.client.sdk!r}",
                    plugin_id=manifest.id,
                )

    def verify_entry_point_consistency(
        self,
        manifest: PluginManifest,
        entry_point_name: str,
        entry_point_value: str,
    ) -> None:
        """D15: Entry point name must match the last segment of manifest.id (normalized),
        and entry point target must match manifest.entry.python.
        """
        last_segment = manifest.id.split(".")[-1].replace("-", "_")
        normalized_ep = entry_point_name.replace("-", "_")
        if normalized_ep != last_segment and entry_point_name != manifest.id:
            raise ManifestError(
                f"Entry point name {entry_point_name!r} does not match manifest id {manifest.id!r} (expected {last_segment!r})",
                plugin_id=manifest.id,
            )

        expected_target: str | None = None
        if isinstance(manifest.entry, str):
            expected_target = manifest.entry
        elif isinstance(manifest.entry, EntrySpec) and manifest.entry.python:
            expected_target = manifest.entry.python

        if expected_target and expected_target != entry_point_value:
            raise ManifestError(
                f"Entry point target {entry_point_value!r} does not match manifest entry.python {expected_target!r}",
                plugin_id=manifest.id,
            )

    def scan_wheel_no_source(self, wheel_path: Path) -> tuple[bool, list[str]]:
        """LICENSE-FILE-SPEC.md §2.4: Binary T0/T1 wheel must not contain .py, .pyi, or .map files."""
        forbidden: list[str] = []
        with zipfile.ZipFile(wheel_path, "r") as zf:
            for name in zf.namelist():
                if name.lower().endswith(_FORBIDDEN_BINARY_SOURCE_SUFFIXES):
                    forbidden.append(name)
        return len(forbidden) == 0, forbidden

    def scan_directory_no_source(self, directory: Path) -> tuple[bool, list[str]]:
        """LICENSE-FILE-SPEC.md §2.4: Reject any binary archive containing .py, .pyi, .map, or .pyc files."""
        root = directory.resolve()
        forbidden: list[str] = []
        for path in sorted(root.rglob("*")):
            if path.is_file() and path.name.lower().endswith(_FORBIDDEN_BINARY_SOURCE_SUFFIXES):
                forbidden.append(path.relative_to(root).as_posix())
        return len(forbidden) == 0, forbidden

    def discover_entry_points(
        self,
        group: str = "wharttest.plugins",
        *,
        load_scope: Callable[[str], AbstractContextManager[Any]] | None = None,
        on_loaded: Callable[[str, Plugin], None] | None = None,
        on_load_failed: Callable[[str], None] | None = None,
    ) -> dict[str, Plugin]:
        discovered: dict[str, Plugin] = {}
        eps = importlib.metadata.entry_points(group=group)
        for ep in eps:
            # A single broken entry point (import error, bad manifest, ...) must not abort the
            # whole discovery round; skip it and keep discovering the remaining plugins.
            ep_key = str(getattr(ep, "name", "") or getattr(ep, "value", "") or ep)
            try:
                scope_cm = load_scope(ep_key) if load_scope is not None else nullcontext()
                with scope_cm:
                    loaded = ep.load()
                    if isinstance(loaded, Plugin):
                        plugin = loaded
                    elif hasattr(loaded, "manifest") and hasattr(loaded, "setup"):
                        instance = loaded() if isinstance(loaded, type) else loaded
                        plugin = Plugin(manifest=instance.manifest, setup=instance.setup)
                    else:
                        if on_load_failed is not None:
                            try:
                                on_load_failed(ep_key)
                            except Exception as cb_exc:  # noqa: BLE001
                                logger.warning("Entry point cleanup callback failed for %r: %s", ep_key, cb_exc)
                        continue
                self.validate_manifest(plugin.manifest)
            except Exception as exc:
                if on_load_failed is not None:
                    try:
                        on_load_failed(ep_key)
                    except Exception as cb_exc:  # noqa: BLE001
                        logger.warning("Entry point cleanup callback failed for %r: %s", ep_key, cb_exc)
                logger.warning(
                    "Skipping plugin entry point %r in group %r: %s",
                    getattr(ep, "value", ep),
                    group,
                    exc,
                )
                continue
            if on_loaded is not None:
                try:
                    on_loaded(ep_key, plugin)
                except Exception as cb_exc:  # noqa: BLE001
                    logger.warning("Entry point loaded callback failed for %r: %s", ep_key, cb_exc)
            discovered[plugin.manifest.id] = plugin
        return discovered

    def _import_t0_entry_setup(self, directory: Path, manifest: PluginManifest) -> Any:
        """Import a T0 plugin's Python entry module and resolve its setup callable."""
        import importlib.util
        from uuid import uuid4

        target = (
            manifest.entry
            if isinstance(manifest.entry, str)
            else (manifest.entry.python if manifest.entry else "")
        )
        if not target or ":" not in target:
            return None
        mod_name, attr_name = target.split(":", 1)
        _validate_entry_module_name(manifest.id, mod_name)
        if not attr_name or not attr_name.isidentifier():
            raise ManifestError(
                f"Invalid T0 entry attribute {attr_name!r} in {target!r}",
                plugin_id=manifest.id,
            )
        resolved_dir = directory.resolve()
        owner_root = _plugin_owner_root(resolved_dir)
        dir_str = str(resolved_dir)
        added_path = False
        if dir_str not in sys.path:
            sys.path.insert(0, dir_str)
            added_path = True
        importlib.invalidate_caches()
        try:
            rel_parts = mod_name.split(".")
            single_py = resolved_dir / f"{mod_name}.py"
            single_ext = (
                next(
                    (
                        resolved_dir / f"{mod_name}{suf}"
                        for suf in importlib.machinery.EXTENSION_SUFFIXES
                        if (resolved_dir / f"{mod_name}{suf}").exists()
                        or (resolved_dir / f"{mod_name}{suf}").is_symlink()
                    ),
                    None,
                )
                if "." not in mod_name and not (single_py.exists() or single_py.is_symlink())
                else None
            )
            pkg_dir = resolved_dir / rel_parts[0]
            safe_ver = re.sub(r"[^a-zA-Z0-9_]", "_", manifest.version)
            if "." not in mod_name and (single_py.exists() or single_py.is_symlink()):
                single_py = _ensure_within_plugin_dir(manifest.id, single_py, resolved_dir)
                synth_name = (
                    f"{_synthetic_plugin_prefix(manifest.id)}{safe_ver}_{mod_name}_{uuid4().hex[:6]}"
                )
                spec = importlib.util.spec_from_file_location(synth_name, single_py)
                if spec is None or spec.loader is None:
                    raise ManifestError(
                        f"Unable to load plugin module {single_py}",
                        plugin_id=manifest.id,
                    )
                module = importlib.util.module_from_spec(spec)
                sys.modules[synth_name] = module
                try:
                    spec.loader.exec_module(module)
                except BaseException:
                    sys.modules.pop(synth_name, None)
                    raise
            elif single_ext is not None:
                single_ext = _ensure_within_plugin_dir(manifest.id, single_ext, resolved_dir)
                # Compiled extensions keep their real module name (PyInit_<name>); reject
                # cross-plugin collisions fail-closed rather than swapping sys.modules.
                _prepare_t0_module_names(
                    manifest.id,
                    [mod_name],
                    resolved_dir,
                    owner_root=owner_root,
                )
                spec = importlib.util.spec_from_file_location(mod_name, single_ext)
                if spec is None or spec.loader is None:
                    raise ManifestError(
                        f"Unable to load compiled plugin extension {single_ext}",
                        plugin_id=manifest.id,
                    )
                module = importlib.util.module_from_spec(spec)
                sys.modules[mod_name] = module
                try:
                    spec.loader.exec_module(module)
                except BaseException:
                    sys.modules.pop(mod_name, None)
                    raise
            else:
                if not pkg_dir.is_dir():
                    raise ManifestError(
                        f"T0 entry module {mod_name!r} not found inside plugin directory {resolved_dir}",
                        plugin_id=manifest.id,
                    )
                # Verify every prefix package directory and any __init__ module inside it
                # stays strictly inside `resolved_dir` before Python executes any package init.
                init_suffixes = [".py", *(f"{suf}" for suf in importlib.machinery.EXTENSION_SUFFIXES)]
                for idx in range(1, len(rel_parts)):
                    prefix_dir = resolved_dir.joinpath(*rel_parts[:idx])
                    _ensure_within_plugin_dir(manifest.id, prefix_dir, resolved_dir)
                    if not prefix_dir.is_dir():
                        raise ManifestError(
                            f"T0 entry module {mod_name!r} not found inside plugin directory {resolved_dir}",
                            plugin_id=manifest.id,
                        )
                    for init_suf in init_suffixes:
                        init_candidate = prefix_dir / f"__init__{init_suf}"
                        if init_candidate.exists() or init_candidate.is_symlink():
                            _ensure_within_plugin_dir(manifest.id, init_candidate, resolved_dir)

                leaf_parent = resolved_dir.joinpath(*rel_parts[:-1]) if len(rel_parts) > 1 else resolved_dir
                _ensure_within_plugin_dir(manifest.id, leaf_parent, resolved_dir)
                leaf_name = rel_parts[-1]
                leaf_candidates = [
                    leaf_parent / leaf_name,
                    leaf_parent / f"{leaf_name}.py",
                    *(leaf_parent / f"{leaf_name}{suf}" for suf in importlib.machinery.EXTENSION_SUFFIXES),
                ]
                resolved_leaf: Path | None = None
                for candidate in leaf_candidates:
                    if candidate.exists() or candidate.is_symlink():
                        checked = _ensure_within_plugin_dir(manifest.id, candidate, resolved_dir)
                        if resolved_leaf is None:
                            resolved_leaf = checked
                leaf_pkg_dir = leaf_parent / leaf_name
                if leaf_pkg_dir.is_dir():
                    for init_suf in init_suffixes:
                        init_candidate = leaf_pkg_dir / f"__init__{init_suf}"
                        if init_candidate.exists() or init_candidate.is_symlink():
                            _ensure_within_plugin_dir(manifest.id, init_candidate, resolved_dir)
                if resolved_leaf is None:
                    raise ManifestError(
                        f"T0 entry module {mod_name!r} not found inside plugin directory {resolved_dir}",
                        plugin_id=manifest.id,
                    )
                top_pkg = rel_parts[0]
                namespace = [
                    loaded_name
                    for loaded_name in list(sys.modules)
                    if loaded_name == top_pkg
                    or loaded_name.startswith(f"{top_pkg}.")
                ]
                _prepare_t0_module_names(
                    manifest.id,
                    namespace,
                    resolved_dir,
                    owner_root=owner_root,
                )
                pre_existing = set(sys.modules)
                try:
                    module = importlib.import_module(mod_name)
                except BaseException:
                    for loaded_name in list(sys.modules):
                        if loaded_name not in pre_existing and (
                            loaded_name == top_pkg or loaded_name.startswith(f"{top_pkg}.")
                        ):
                            sys.modules.pop(loaded_name, None)
                    raise
                mod_file = getattr(module, "__file__", None)
                if not mod_file:
                    for loaded_name in list(sys.modules):
                        if loaded_name not in pre_existing and (
                            loaded_name == top_pkg or loaded_name.startswith(f"{top_pkg}.")
                        ):
                            sys.modules.pop(loaded_name, None)
                    raise ManifestError(
                        f"T0 entry module {mod_name!r} resolved without file inside {resolved_dir}",
                        plugin_id=manifest.id,
                    )
                _ensure_within_plugin_dir(manifest.id, Path(mod_file), resolved_dir)
            obj = getattr(module, attr_name)
            instance = obj() if isinstance(obj, type) else obj
            setup_fn = instance.setup if hasattr(instance, "setup") else instance
            if not callable(setup_fn):
                raise ManifestError(
                    f"T0 entry {target!r} resolved to non-callable setup object {type(setup_fn).__name__}",
                    plugin_id=manifest.id,
                )
            return setup_fn
        finally:
            if added_path and dir_str in sys.path:
                sys.path.remove(dir_str)

    def evict_plugin_modules(self, directory: Path, manifest: PluginManifest) -> None:
        """Evict sys.modules entries owned by this plugin when disabling/uninstalling."""
        resolved_dir = directory.resolve()
        owner_root = _plugin_owner_root(resolved_dir)
        synth_prefix = _synthetic_plugin_prefix(manifest.id)
        for name in list(sys.modules):
            module = sys.modules.get(name)
            if module is None:
                continue
            if name.startswith(synth_prefix) or _module_owned_by_plugin(module, owner_root):
                sys.modules.pop(name, None)

    def load_from_directory(
        self,
        directory: Path,
        *,
        asset_base_url: str | None = None,
        defer_entry: bool = False,
    ) -> Plugin:
        """Load a plugin from a directory containing wharttest.plugin.yaml."""
        import inspect

        manifest_path = directory / "wharttest.plugin.yaml"
        if not manifest_path.exists():
            manifest_path = directory / "wharttest.plugin.yml"
        if not manifest_path.exists():
            raise ManifestError(f"Missing wharttest.plugin.yaml in {directory}")

        manifest = self.load_manifest_file(manifest_path)
        self.validate_manifest(manifest)

        base_setup: Any = None
        is_deferred = False
        if manifest.tier == "T0":
            target = (
                manifest.entry
                if isinstance(manifest.entry, str)
                else (manifest.entry.python if manifest.entry else "")
            )
            if manifest.entry is not None:
                if not target or ":" not in target:
                    raise ManifestError(
                        f"Invalid T0 entry {target!r}: expected 'module:attr'",
                        plugin_id=manifest.id,
                    )
                mod_name, attr_name = target.split(":", 1)
                _validate_entry_module_name(manifest.id, mod_name)
                if not attr_name or not attr_name.isidentifier():
                    raise ManifestError(
                        f"Invalid T0 entry attribute {attr_name!r} in {target!r}",
                        plugin_id=manifest.id,
                    )
            if defer_entry:
                is_deferred = True

                async def _deferred_t0_setup(_ctx: Any, _config: dict[str, Any]) -> None:
                    raise RuntimeError(
                        f"Deferred T0 plugin {manifest.id!r} cannot activate before verification and load"
                    )

                base_setup = _deferred_t0_setup
            elif target and ":" in target:
                base_setup = self._import_t0_entry_setup(directory, manifest)
            elif manifest.provides:
                raise ManifestError(
                    f"T0 plugin {manifest.id!r} requires entry.python in 'module:attr' format",
                    plugin_id=manifest.id,
                )

        if base_setup is None:

            async def _default_setup(ctx: Any, config: dict[str, Any]) -> None:
                if manifest.tier == "T1":
                    # T1 必须有真实 worker：严格按 manifest.entry.command 的 argv 起子进程。
                    # 解析失败 / 解释器或脚本找不到 → 直接激活失败，绝不注册占位服务假装
                    # 成功（否则 node worker.js 这种没有 .py worker 的包会「假 active」）。
                    if not ctx.has("t1.supervisor"):
                        raise ManifestError(
                            "T1 plugin requires the t1.supervisor service to spawn its worker",
                            plugin_id=manifest.id,
                        )
                    supervisor = ctx.get("t1.supervisor")
                    py_exec = (
                        supervisor.resolve_python()
                        if hasattr(supervisor, "resolve_python")
                        else None
                    )
                    command, workdir = _resolve_t1_command(
                        manifest,
                        directory,
                        python_executable=py_exec,
                    )
                    client = await supervisor.spawn_stdio_worker(
                        manifest.id,
                        command,
                        cwd=workdir,
                        capabilities=list(manifest.capabilities),
                        api_version=manifest.api_version,
                        plugin_version=manifest.version,
                    )
                    try:
                        async def _stop_worker() -> None:
                            await supervisor.stop_plugin(manifest.id)

                        ctx.effect(_stop_worker)
                        ctx.contribute(
                            "t1.client",
                            client,
                            id=f"{manifest.id}.t1",
                            label=manifest.name,
                        )
                        for svc in manifest.provides:
                            ctx.provide(svc, client)
                    except BaseException:
                        await supervisor.stop_plugin(manifest.id)
                        raise
                    return

                for svc in manifest.provides:
                    ctx.provide(svc, {"plugin": manifest.id, "service": svc, "config": config})

            base_setup = _default_setup

        async def _combined_setup(ctx: Any, config: dict[str, Any]) -> None:
            res = base_setup(ctx, config)
            if inspect.isawaitable(res):
                await res

            client_spec = manifest.client
            if not client_spec or not client_spec.slots:
                return

            iframe_url: str | None = None
            is_external_entry = False
            if client_spec.runtime == "iframe" and client_spec.entry:
                entry_ref = client_spec.entry.strip()
                is_external_entry = _validate_client_entry(manifest.id, entry_ref)
                if is_external_entry:
                    iframe_url = entry_ref
                else:
                    base = (
                        asset_base_url or f"/api/v1/plugin-assets/{manifest.id}/{manifest.version}"
                    ).rstrip("/")
                    iframe_url = f"{base}/{entry_ref.lstrip('/')}"

            existing = {
                (c.point, c.id)
                for c in ctx.host.contributions
                if c.plugin_id == manifest.id
            }
            for slot_spec in client_spec.slots:
                if (slot_spec.slot, slot_spec.id) in existing:
                    continue
                existing.add((slot_spec.slot, slot_spec.id))
                slot_data: dict[str, Any] = {}
                if isinstance(slot_spec.data, dict):
                    for dk, dv in slot_spec.data.items():
                        if not isinstance(dk, str) or dk.startswith("_"):
                            continue
                        if dk in (
                            "permission",
                            "when",
                            "pluginId",
                            "version",
                            "iframeUrl",
                            "client",
                            "bridgeToken",
                            "apiAllowlist",
                            "placement",
                            "slotPlacement",
                        ):
                            continue
                        slot_data[dk] = dv
                slot_data["pluginId"] = manifest.id
                slot_data["version"] = manifest.version
                if slot_spec.path:
                    slot_data["path"] = slot_spec.path
                slot_placement: dict[str, Any] = {}
                if slot_spec.scope:
                    slot_placement["scope"] = slot_spec.scope
                if slot_spec.placement:
                    slot_placement["mode"] = slot_spec.placement
                if slot_spec.group_key:
                    slot_placement["groupKey"] = slot_spec.group_key
                if slot_spec.icon:
                    slot_placement["icon"] = slot_spec.icon
                if slot_placement:
                    slot_data["slotPlacement"] = slot_placement
                if iframe_url:
                    slot_data["iframeUrl"] = iframe_url
                    slot_data["client"] = {
                        "runtime": "iframe",
                        "entry": iframe_url,
                        # External http(s) entries under sandbox="allow-scripts" share the opaque "null"
                        # origin with any navigated page and never receive host RPC capabilities.
                        "apiAllowlist": [] if is_external_entry else list(client_spec.api_allowlist),
                        **({"externalEntry": True} if is_external_entry else {}),
                    }
                ctx.contribute(
                    slot_spec.slot,
                    id=slot_spec.id,
                    label=slot_spec.label or manifest.name,
                    order=slot_spec.order,
                    permission=slot_spec.permission,
                    contract=slot_spec.contract,
                    data=slot_data,
                )

        return Plugin(manifest=manifest, setup=_combined_setup, _deferred_entry=is_deferred)

    def doctor(
        self,
        registry: dict[str, Plugin],
        profile: Profile | None = None,
    ) -> DoctorReport:
        """Comprehensive dependency, cycle, and compatibility diagnostics (PLUGIN-ARCHITECTURE §3.5)."""
        findings: list[DoctorFinding] = []
        providers: dict[str, str] = {}

        if profile:
            rows = compose_profile(profile)
            active_ids = [r.id for r in rows if not r.disabled]
        else:
            active_ids = list(registry.keys())

        # 1. Check missing plugins & duplicate provides
        for pid in active_ids:
            plugin = registry.get(pid)
            if not plugin:
                findings.append(
                    DoctorFinding(
                        plugin_id=pid,
                        severity="error",
                        code="plugin_missing",
                        message=f"Plugin {pid!r} is referenced in profile but missing from registry",
                    )
                )
                continue
            try:
                self.validate_manifest(plugin.manifest)
            except ManifestError as exc:
                findings.append(
                    DoctorFinding(
                        plugin_id=pid,
                        severity="error",
                        code="incompatible_api_version",
                        message=exc.message,
                    )
                )
            for svc in plugin.manifest.provides:
                if svc in providers and providers[svc] != pid:
                    findings.append(
                        DoctorFinding(
                            plugin_id=pid,
                            severity="error",
                            code="duplicate_provides",
                            message=f"Service {svc!r} is already provided by {providers[svc]!r}",
                        )
                    )
                else:
                    providers[svc] = pid

        # 2. Check dangling inject / optionalInject
        all_known_providers: dict[str, str] = {}
        for pid, plugin in registry.items():
            for svc in plugin.manifest.provides:
                all_known_providers.setdefault(svc, pid)

        for pid in active_ids:
            plugin = registry.get(pid)
            if not plugin:
                continue
            for req_svc in plugin.manifest.inject:
                if req_svc not in providers:
                    provider_id = all_known_providers.get(req_svc)
                    if provider_id:
                        findings.append(
                            DoctorFinding(
                                plugin_id=pid,
                                severity="error",
                                code="provider_disabled",
                                message=f"Requires service {req_svc!r} provided by {provider_id!r}, which is currently disabled",
                            )
                        )
                    else:
                        findings.append(
                            DoctorFinding(
                                plugin_id=pid,
                                severity="error",
                                code="dangling_inject",
                                message=f"Requires service {req_svc!r}, but no installed plugin provides it",
                            )
                        )
            for opt_svc in plugin.manifest.optional_inject:
                if opt_svc not in all_known_providers:
                    findings.append(
                        DoctorFinding(
                            plugin_id=pid,
                            severity="warning",
                            code="dangling_optional_inject",
                            message=f"Optional service {opt_svc!r} has no registered provider",
                        )
                    )

        # 3. Detect dependency cycles via DFS
        adj: dict[str, list[str]] = {}
        for pid in active_ids:
            plugin = registry.get(pid)
            if not plugin:
                continue
            deps: list[str] = []
            for req_svc in plugin.manifest.inject:
                prov = providers.get(req_svc)
                if prov:
                    deps.append(prov)
            adj[pid] = deps

        visited: dict[str, int] = {}  # 0=unvisited, 1=visiting, 2=done
        cycles: list[list[str]] = []
        path_stack: list[str] = []

        def dfs(node: str) -> None:
            visited[node] = 1
            path_stack.append(node)
            for nxt in adj.get(node, []):
                state = visited.get(nxt, 0)
                if state == 1:
                    idx = path_stack.index(nxt)
                    cycle = [*path_stack[idx:], nxt]
                    cycles.append(cycle)
                    findings.append(
                        DoctorFinding(
                            plugin_id=node,
                            severity="error",
                            code="inject_cycle",
                            message="Dependency cycle detected: " + " -> ".join(cycle),
                        )
                    )
                elif state == 0:
                    dfs(nxt)
            path_stack.pop()
            visited[node] = 2

        for pid in active_ids:
            if visited.get(pid, 0) == 0 and pid in adj:
                dfs(pid)

        has_errors = any(f.severity == "error" for f in findings)
        return DoctorReport(
            healthy=not has_errors,
            findings=findings,
            service_providers=providers,
            dependency_cycles=cycles,
        )
