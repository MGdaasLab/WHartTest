"""Regression tests for WHTEST-572 (runtime package exports & import consistency)
and WHTEST-573 (restored security/lock-ordering docstrings, inline comments & BLE001 reasons).
"""

from __future__ import annotations

import ast
import io
import tokenize
from pathlib import Path

import pytest
import wharttest_server
import wharttest_server.runtime as runtime_mod
from wharttest_server.runtime import (
    ACTIVE_VERSION_HMAC_FIELD,
    MARKET_CATALOG_METADATA,
    MARKET_ID_TO_PLUGIN_ID,
    MONOREPO_ROOT,
    PACK_FILES,
    PACK_LABELS,
    PACKS_DIR,
    PLUGIN_ASSET_TOKEN_BUCKET_SECONDS,
    PLUGIN_ID_RE,
    PLUGIN_ID_TO_MARKET_ID,
    PLUGIN_ROUTE_FALLBACK_PERMISSION_ENV,
    InstallFileLock,
    PlatformRuntime,
    _collect_manifest_tags,
    _extract_manifest_entry_route,
    _invoke_http_route_handler,
    _plugin_route_fallback_permission,
    _precheck_raw_manifest,
    build_official_plugins,
    cleanup_orphan_rollback_dirs,
    commit_replaced_version,
    compute_directory_tree_sha256,
    default_plugins_dir,
    derive_install_record_key,
    extract_and_validate_plugin_package,
    inspect_plugin_package_id,
    is_newer_version,
    list_local_package_metas,
    load_local_package_meta,
    load_trusted_plugin_pubkeys,
    logger,
    peek_plugin_package_id,
    plugin_root_dir,
    plugin_version_dir,
    remove_local_package_files,
    restore_replaced_version,
    scan_directory_links,
    select_install_record,
    sign_plugin_asset_token,
    sign_t2_bridge_token,
    switch_local_package_version,
    update_local_package_meta,
    verify_active_version_anchor,
    verify_install_record,
    verify_plugin_asset_token_claims,
    verify_plugin_package_signature,
    verify_t2_bridge_token,
    write_local_package_meta,
)
from wharttest_server.runtime import install_dispatch as install_dispatch_mod

RUNTIME_DIR = Path(wharttest_server.__file__).resolve().parent / "runtime"


def test_whtest_572_runtime_reexports_legacy_top_level_symbols() -> None:
    """WHTEST-572: Legacy top-level helpers from pre-split `runtime.py` remain importable."""
    exported_objects = {
        "ACTIVE_VERSION_HMAC_FIELD": ACTIVE_VERSION_HMAC_FIELD,
        "InstallFileLock": InstallFileLock,
        "MARKET_CATALOG_METADATA": MARKET_CATALOG_METADATA,
        "MARKET_ID_TO_PLUGIN_ID": MARKET_ID_TO_PLUGIN_ID,
        "MONOREPO_ROOT": MONOREPO_ROOT,
        "PACKS_DIR": PACKS_DIR,
        "PACK_FILES": PACK_FILES,
        "PACK_LABELS": PACK_LABELS,
        "PLUGIN_ASSET_TOKEN_BUCKET_SECONDS": PLUGIN_ASSET_TOKEN_BUCKET_SECONDS,
        "PLUGIN_ID_RE": PLUGIN_ID_RE,
        "PLUGIN_ID_TO_MARKET_ID": PLUGIN_ID_TO_MARKET_ID,
        "PLUGIN_ROUTE_FALLBACK_PERMISSION_ENV": PLUGIN_ROUTE_FALLBACK_PERMISSION_ENV,
        "PlatformRuntime": PlatformRuntime,
        "_collect_manifest_tags": _collect_manifest_tags,
        "_extract_manifest_entry_route": _extract_manifest_entry_route,
        "_invoke_http_route_handler": _invoke_http_route_handler,
        "_plugin_route_fallback_permission": _plugin_route_fallback_permission,
        "_precheck_raw_manifest": _precheck_raw_manifest,
        "build_official_plugins": build_official_plugins,
        "cleanup_orphan_rollback_dirs": cleanup_orphan_rollback_dirs,
        "commit_replaced_version": commit_replaced_version,
        "compute_directory_tree_sha256": compute_directory_tree_sha256,
        "default_plugins_dir": default_plugins_dir,
        "derive_install_record_key": derive_install_record_key,
        "extract_and_validate_plugin_package": extract_and_validate_plugin_package,
        "inspect_plugin_package_id": inspect_plugin_package_id,
        "is_newer_version": is_newer_version,
        "list_local_package_metas": list_local_package_metas,
        "load_local_package_meta": load_local_package_meta,
        "load_trusted_plugin_pubkeys": load_trusted_plugin_pubkeys,
        "logger": logger,
        "peek_plugin_package_id": peek_plugin_package_id,
        "plugin_root_dir": plugin_root_dir,
        "plugin_version_dir": plugin_version_dir,
        "remove_local_package_files": remove_local_package_files,
        "restore_replaced_version": restore_replaced_version,
        "scan_directory_links": scan_directory_links,
        "select_install_record": select_install_record,
        "sign_plugin_asset_token": sign_plugin_asset_token,
        "sign_t2_bridge_token": sign_t2_bridge_token,
        "switch_local_package_version": switch_local_package_version,
        "update_local_package_meta": update_local_package_meta,
        "verify_active_version_anchor": verify_active_version_anchor,
        "verify_install_record": verify_install_record,
        "verify_plugin_asset_token_claims": verify_plugin_asset_token_claims,
        "verify_plugin_package_signature": verify_plugin_package_signature,
        "verify_t2_bridge_token": verify_t2_bridge_token,
        "write_local_package_meta": write_local_package_meta,
    }
    public_all = list(runtime_mod.__all__)
    assert len(public_all) == len(set(public_all)), "__all__ must not contain duplicate names"
    for name in public_all:
        assert hasattr(runtime_mod, name), f"{name!r} listed in __all__ is missing on runtime"

    for name, obj in exported_objects.items():
        assert name in runtime_mod.__all__, f"{name!r} missing from wharttest_server.runtime.__all__"
        assert getattr(runtime_mod, name) is obj

    # Package-level `time` attribute stays available for composition token-bucket tests.
    assert hasattr(runtime_mod, "time") and callable(runtime_mod.time.time)


def test_whtest_572_submodules_do_not_depend_on_package_root_reexports(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """WHTEST-572: Submodules use explicit source imports and survive package `__all__` trimming."""
    for py_path in sorted(RUNTIME_DIR.glob("*.py")):
        if py_path.name == "__init__.py":
            continue
        tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=str(py_path))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.level == 1 and node.module is None:
                imported = ", ".join(alias.name for alias in node.names)
                raise AssertionError(
                    f"{py_path.name}:{node.lineno} uses package-root `from . import {imported}`"
                )

    # 1. Default resolution returns the explicit `plugin_packages` implementation.
    assert (
        install_dispatch_mod._resolve_package_hook(
            "peek_plugin_package_id", install_dispatch_mod.peek_plugin_package_id
        )
        is peek_plugin_package_id
    )

    # 2. Monkeypatching `wharttest_server.runtime.<hook>` is honored by `install_dispatch`.
    def _stub_peek(filename: str, data: bytes) -> str:
        _ = (filename, data)
        return "com.stub.plugin"

    monkeypatch.setattr(runtime_mod, "peek_plugin_package_id", _stub_peek)
    assert (
        install_dispatch_mod._resolve_package_hook(
            "peek_plugin_package_id", install_dispatch_mod.peek_plugin_package_id
        )
        is _stub_peek
    )

    # 3. Even if the re-export is removed from `wharttest_server.runtime`, fallback still works.
    monkeypatch.delattr(runtime_mod, "peek_plugin_package_id")
    assert (
        install_dispatch_mod._resolve_package_hook(
            "peek_plugin_package_id", install_dispatch_mod.peek_plugin_package_id
        )
        is peek_plugin_package_id
    )


def test_whtest_573_runtime_security_and_lock_order_docstrings_restored() -> None:
    """WHTEST-573: Truncated docstrings for key security boundaries & lock ordering are restored."""
    required_doc_markers: dict[str, dict[str, tuple[str, ...]]] = {
        "common.py": {
            "_invoke_http_route_handler": ("签名探测", "501"),
        },
        "lifecycle_loader.py": {
            "_derive_install_record_key": ("WHARTTEST_INSTALL_RECORD_SECRET", "0600"),
            "_plugin_install_guard": (".plugins-locks/", "cancel_event"),
            "plugin_admin_guard": ("按插件文件锁 → self.lock", "反向锁序"),
            "_verify_local_package_before_load": ("installRecord", "HMAC", "T0"),
            "_assert_local_package_content": ("链接扫描", "T1/T2"),
            "_skip_local_package": ("plugin_verify_failed",),
            "_plugin_or_disk_view": ("YAML 清单", "entry import"),
        },
        "market.py": {
            "_sync_market_state_from_host": ("uninstalled", "Host entries outlive uninstall"),
            "_market_records": ("empty catalog",),
        },
        "install_dispatch.py": {
            "_validate_offline_package": ("reverse-domain", "400"),
            "install_offline_archive": ("InstallFileLock", "meta.json"),
            "_rollback_offline_install": ("restore_replaced_version", "activeVersion"),
            "uninstall_plugin": ("按插件文件锁 → self.lock",),
            "_authorize_plugin_route": ("Order:", "default-deny"),
        },
    }

    for filename, func_markers in required_doc_markers.items():
        source = (RUNTIME_DIR / filename).read_text(encoding="utf-8")
        tree = ast.parse(source, filename=filename)
        docs_by_func = {
            node.name: (ast.get_docstring(node) or "")
            for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        for func_name, markers in func_markers.items():
            doc = docs_by_func.get(func_name, "")
            for marker in markers:
                assert marker in doc, (
                    f"{filename}:{func_name} docstring missing invariant marker {marker!r}"
                )


def test_whtest_573_inline_comments_and_noqa_ble001_reasons_complete() -> None:
    """WHTEST-573: Inline invariant comments exist in every submodule and zero bare BLE001 exist."""
    expected_submodules = (
        "common.py",
        "lifecycle_loader.py",
        "overview_policy.py",
        "composition_tokens.py",
        "market.py",
        "install_dispatch.py",
    )
    total_comment_tokens = 0
    for filename in expected_submodules:
        src = (RUNTIME_DIR / filename).read_text(encoding="utf-8")
        comment_tokens = [
            tok.string
            for tok in tokenize.generate_tokens(io.StringIO(src).readline)
            if tok.type == tokenize.COMMENT
            and not tok.string.lstrip("# ").startswith(("noqa", "type:", "pragma:"))
        ]
        assert len(comment_tokens) >= 4, (
            f"{filename} should retain explanatory inline `#` comments, got {len(comment_tokens)}"
        )
        total_comment_tokens += len(comment_tokens)

    assert total_comment_tokens >= 110, (
        f"Expected restored inline comments across runtime/, got only {total_comment_tokens}"
    )

    bare_ble001: list[str] = []
    missing_ble001_on_broad_except: list[str] = []
    ble001_count = 0

    for py_path in sorted(RUNTIME_DIR.glob("*.py")):
        source = py_path.read_text(encoding="utf-8")
        lines = source.splitlines()
        for lineno, line in enumerate(lines, start=1):
            if "BLE001" in line:
                ble001_count += 1
                after = line.split("BLE001", 1)[1]
                if "-" not in after or len(after.split("-", 1)[1].strip()) < 3:
                    bare_ble001.append(f"{py_path.name}:{lineno}: {line.strip()}")

        tree = ast.parse(source, filename=py_path.name)
        for node in ast.walk(tree):
            if not isinstance(node, ast.ExceptHandler):
                continue
            if isinstance(node.type, ast.Name) and node.type.id == "Exception":
                header_line = lines[node.lineno - 1]
                if "noqa: BLE001" not in header_line or "-" not in header_line.split("BLE001", 1)[1]:
                    missing_ble001_on_broad_except.append(
                        f"{py_path.name}:{node.lineno}: {header_line.strip()}"
                    )

    assert ble001_count >= 25
    assert bare_ble001 == [], f"Found bare `# noqa: BLE001` without reason: {bare_ble001}"
    assert missing_ble001_on_broad_except == [], (
        f"Broad `except Exception` missing `# noqa: BLE001 - <reason>`: {missing_ble001_on_broad_except}"
    )
