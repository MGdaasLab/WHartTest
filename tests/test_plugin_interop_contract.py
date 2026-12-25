"""Slice 1 unit tests: cross-plugin interop manifest contracts, schema limits, payload validation, and conformance."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError
from wharttest_contracts import (
    PluginManifest,
    generate_mock_from_schema,
    is_read_only_permission,
    load_permission_registry,
    validate_export_permissions_against_registry,
    validate_payload_against_schema,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _base_t1_manifest(**overrides: Any) -> dict[str, Any]:
    raw: dict[str, Any] = {
        "manifestVersion": 1,
        "id": "custom.provider-a",
        "name": "Provider A",
        "version": "0.1.0",
        "apiVersion": "1.x",
        "kind": "module",
        "tier": "T1",
        "distribution": "source",
        "source": {
            "repo": "https://example.com/a",
            "ref": "v0.1.0",
            "lockfile": "uv.lock",
            "build": "source",
            "license": "Apache-2.0",
            "checksum": "sha256:" + "0" * 64,
        },
        "entry": {
            "transport": "jsonrpc",
            "command": ["python", "-u", "worker.py"],
            "actionPermissions": {
                "items/list": "project.view",
                "items/create": "project.write",
                "logs/read": "oplog.read",
            },
        },
        "permissions": ["project.view", "project.write"],
        "data": {"class": "none"},
    }
    raw.update(overrides)
    return raw


def _sample_export(**overrides: Any) -> dict[str, Any]:
    exp: dict[str, Any] = {
        "name": "items.list@1",
        "kind": "data",
        "mode": "read",
        "title": "查询条目",
        "titleEn": "List Items",
        "description": "分页查询条目列表",
        "descriptionEn": "List items with pagination",
        "action": "items/list",
        "permission": "project.view",
        "scope": "project",
        "inputSchema": {
            "type": "object",
            "properties": {
                "page": {"type": "integer", "minimum": 1},
                "pageSize": {"type": "integer", "minimum": 1, "maximum": 100},
            },
        },
        "outputSchema": {
            "type": "object",
            "required": ["ok", "items", "total"],
            "properties": {
                "ok": {"type": "boolean"},
                "items": {"type": "array"},
                "total": {"type": "integer"},
            },
        },
    }
    exp.update(overrides)
    return exp


def test_requirements_bundled_manifest_exports_pass_contract_and_registry_validation() -> None:
    raw = yaml.safe_load(
        (REPO_ROOT / "bundled-plugins" / "requirements" / "wharttest.plugin.yaml").read_text(
            encoding="utf-8"
        )
    )
    manifest = PluginManifest.model_validate(raw)
    assert len(manifest.exports) == 9
    assert [e.name for e in manifest.exports] == [
        "documents.list@1",
        "documents.outline@1",
        "documents.read_section@1",
        "requirements.list@1",
        "requirements.get@1",
        "requirements.source_text@1",
        "requirements.coords@1",
        "requirements.acknowledge_changes@1",
        "requirements.create@1",
    ]
    assert all(e.title_en and e.description_en for e in manifest.exports)
    reg = load_permission_registry()
    assert validate_export_permissions_against_registry(manifest, reg) == []


def test_manifest_export_validation_fail_closed_cases() -> None:
    # Valid baseline
    ok_m = PluginManifest.model_validate(_base_t1_manifest(exports=[_sample_export()]))
    assert ok_m.exports[0].scope == "project"

    # Invalid export name formats (missing version, @0, double dot, wildcard)
    for bad_name in ("items.list", "items.list@0", "items.a..b@1", "items.*@1", "items.a.@1"):
        with pytest.raises(ValidationError):
            PluginManifest.model_validate(_base_t1_manifest(exports=[_sample_export(name=bad_name)]))

    # kind=data + mode=write rejected
    with pytest.raises(ValidationError, match="kind='data'"):
        PluginManifest.model_validate(
            _base_t1_manifest(
                exports=[_sample_export(kind="data", mode="write", action="items/create", permission="project.write")]
            )
        )

    # write export with read-only permission rejected (both *.view and oplog.read)
    for ro_perm, act in (("project.view", "items/list"), ("oplog.read", "logs/read")):
        assert is_read_only_permission(ro_perm) is True
        with pytest.raises(ValidationError):
            PluginManifest.model_validate(
                _base_t1_manifest(
                    exports=[_sample_export(kind="action", mode="write", action=act, permission=ro_perm)]
                )
            )

    # Anti-downgrade: actionPermissions is project.write, export.permission tries project.view
    with pytest.raises(ValidationError, match="downgrade"):
        PluginManifest.model_validate(
            _base_t1_manifest(
                exports=[_sample_export(action="items/create", permission="project.view")]
            )
        )

    # Action missing from entry.actionPermissions
    with pytest.raises(ValidationError, match="actionPermissions"):
        PluginManifest.model_validate(
            _base_t1_manifest(exports=[_sample_export(action="items/secret")])
        )

    # Tier T2 forbidden from declaring exports
    t2_raw = _base_t1_manifest(tier="T2", entry=None, exports=[_sample_export()])
    with pytest.raises(ValidationError, match="tier='T1'"):
        PluginManifest.model_validate(t2_raw)

    # Schema security: $ref forbidden, > 8 KiB forbidden, depth > 6 forbidden, Bidi stripped
    with pytest.raises(ValidationError, match=r"\$ref"):
        PluginManifest.model_validate(
            _base_t1_manifest(
                exports=[
                    _sample_export(
                        inputSchema={"type": "object", "properties": {"a": {"$ref": "https://evil.test/x"}}}
                    )
                ]
            )
        )

    big_props = {f"k{i}": {"type": "string", "description": "x" * 200} for i in range(60)}
    with pytest.raises(ValidationError, match="8192"):
        PluginManifest.model_validate(
            _base_t1_manifest(
                exports=[_sample_export(inputSchema={"type": "object", "properties": big_props})]
            )
        )

    deep: dict[str, Any] = {"type": "string"}
    for _ in range(8):
        deep = {"type": "object", "properties": {"n": deep}}
    with pytest.raises(ValidationError, match="nesting depth"):
        PluginManifest.model_validate(_base_t1_manifest(exports=[_sample_export(inputSchema=deep)]))

    # Control / Bidi chars sanitized out of title & description
    bidi_m = PluginManifest.model_validate(
        _base_t1_manifest(
            exports=[_sample_export(title="正常\u202e标题\x07", description="说明\u2066文本")]
        )
    )
    assert bidi_m.exports[0].title == "正常标题"
    assert bidi_m.exports[0].description == "说明文本"


def test_manifest_consume_validation_and_registry_checks() -> None:
    # Self-consume forbidden
    with pytest.raises(ValidationError, match="own export"):
        PluginManifest.model_validate(
            _base_t1_manifest(
                optionalConsumes=[{"pluginId": "custom.provider-a", "export": "items.list@1"}]
            )
        )

    # Wildcard pluginId / export forbidden
    with pytest.raises(ValidationError):
        PluginManifest.model_validate(
            _base_t1_manifest(consumes=[{"pluginId": "custom.*", "export": "items.list@1"}])
        )

    # Duplicate across consumes + optionalConsumes forbidden
    with pytest.raises(ValidationError, match="Duplicate"):
        PluginManifest.model_validate(
            _base_t1_manifest(
                consumes=[{"pluginId": "com.wharttest.requirements", "export": "requirements.list@1"}],
                optionalConsumes=[{"pluginId": "com.wharttest.requirements", "export": "requirements.list@1"}],
            )
        )

    # Layer-2 permission registry check catches unknown and deprecated permissions
    # （plugin.view 自按钮级权限起是在册点，未登记样例改用一个明显不存在的点。）
    reg = load_permission_registry()
    bad_unknown = PluginManifest.model_validate(
        _base_t1_manifest(
            entry={
                "transport": "jsonrpc",
                "command": ["python", "-u", "worker.py"],
                "actionPermissions": {"items/list": "plugin.not_registered"},
            },
            exports=[_sample_export(permission="plugin.not_registered", scope="platform")],
        )
    )
    errs_unknown = validate_export_permissions_against_registry(bad_unknown, reg)
    assert any("not registered" in e for e in errs_unknown)

    bad_deprecated = PluginManifest.model_validate(
        _base_t1_manifest(
            entry={
                "transport": "jsonrpc",
                "command": ["python", "-u", "worker.py"],
                "actionPermissions": {"items/list": "requirement.view"},
            },
            exports=[_sample_export(permission="requirement.view", scope="platform")],
        )
    )
    errs_dep = validate_export_permissions_against_registry(bad_deprecated, reg)
    assert any("deprecated" in e for e in errs_dep)


def test_runtime_payload_schema_validator_and_mock_generator() -> None:
    schema = {
        "type": "object",
        "anyOf": [{"required": ["id"]}, {"required": ["code"]}],
        "properties": {
            "id": {"type": "string", "minLength": 1},
            "code": {"type": "string", "minLength": 1},
            "limit": {"type": "integer", "minimum": 1, "maximum": 50},
            "tags": {"type": "array", "items": {"type": "string"}},
        },
        "additionalProperties": False,
    }
    assert validate_payload_against_schema({"id": "req-1", "limit": 20, "tags": ["a"]}, schema) == []
    assert validate_payload_against_schema({"code": "REQ-1"}, schema) == []
    # bool must NOT match integer
    assert validate_payload_against_schema({"id": "req-1", "limit": True}, schema)
    # missing both id and code violates anyOf
    assert validate_payload_against_schema({"limit": 10}, schema)
    # unknown key rejected when additionalProperties=False
    assert validate_payload_against_schema({"id": "req-1", "extra": 1}, schema)

    mock = generate_mock_from_schema(
        {
            "type": "object",
            "properties": {
                "ok": {"type": "boolean"},
                "items": {"type": "array", "items": {"type": "object", "properties": {"id": {"type": "string"}}}},
                "total": {"type": "integer", "minimum": 1},
            },
        }
    )
    assert mock["_mock"] is True
    assert mock["ok"] is True
    assert mock["total"] == 1
    assert isinstance(mock["items"], list) and mock["items"][0]["id"] == "mock_id"
