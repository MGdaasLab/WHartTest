"""Zero-dependency plugin interop schema security, runtime payload validator, and mock generator.

Implements `docs/PLUGIN-INTEROP-CONTRACT.md` (v2) §2.1, §2.3, §3.2:
- Schema definition bounds (<= 8 KiB serialized, depth <= 6, <= 64 properties, no `$ref`)
- Control character & Unicode Bidi override sanitization (anti-Prompt Injection)
- Formal read-only permission checks & registry cross-validation
- Constrained JSON Schema runtime payload validation (no external `jsonschema` dependency)
- Deterministic desensitized mock data generation for Plugin Studio draft preview
"""

from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .manifest import PluginManifest
    from .registries import PermissionRegistry

MAX_INTEROP_EXPORTS = 32
MAX_INTEROP_CONSUMES = 32
MAX_INTEROP_SCHEMA_BYTES = 8 * 1024
MAX_INTEROP_SCHEMA_DEPTH = 6
MAX_INTEROP_SCHEMA_PROPERTIES = 64

# Strict export name: `<domain>.<resource>[.<sub|-sub>]{0,2}@<major>=1+`, no `..`, no leading/trailing `.`
PLUGIN_EXPORT_NAME_RE = re.compile(
    r"^[a-z][a-z0-9-]{0,31}\.[a-z][a-z0-9_]{0,31}(?:[.-][a-z0-9_]{1,16}){0,2}@[1-9][0-9]*\Z"
)

# Matches platform plugin id format: lowercase alnum segments separated by `.` or `-`, no underscores or wildcards
PLUGIN_ID_INTEROP_RE = re.compile(
    r"^[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?)*\Z"
)

# Explicit non-`.view` read-only permissions from docs/PERMISSION-REGISTRY.yaml
READ_ONLY_PERMISSIONS_EXPLICIT = frozenset({"oplog.read", "llmlog.read"})

# ASCII control chars + Unicode bidirectional control / override characters
_UNSAFE_TEXT_CHARS_RE = re.compile(
    r"[\x00-\x1f\x7f\u200e\u200f\u061c\u202a-\u202e\u2066-\u2069]"
)


def sanitize_interop_text(value: Any, *, max_len: int) -> str:
    """Strip control characters and Unicode Bidi overrides, trim whitespace, and enforce max length."""
    cleaned = _UNSAFE_TEXT_CHARS_RE.sub("", str(value or "")).strip()
    if len(cleaned) > max_len:
        raise ValueError(f"Text exceeds maximum length of {max_len} characters")
    return cleaned


def is_read_only_permission(permission: str) -> bool:
    """Formal read-only permission predicate aligned with docs/PERMISSION-REGISTRY.yaml."""
    clean = str(permission or "").strip()
    if not clean:
        return False
    return clean.endswith(".view") or clean in READ_ONLY_PERMISSIONS_EXPLICIT


def _sanitize_schema_node(node: Any, *, depth: int, field_label: str) -> Any:
    if depth > MAX_INTEROP_SCHEMA_DEPTH:
        raise ValueError(
            f"{field_label} exceeds maximum nesting depth of {MAX_INTEROP_SCHEMA_DEPTH}"
        )
    if isinstance(node, dict):
        out: dict[str, Any] = {}
        for raw_k, raw_v in node.items():
            k = _UNSAFE_TEXT_CHARS_RE.sub("", str(raw_k))
            if k == "$ref":
                raise ValueError(f"{field_label} must not contain '$ref'")
            if k == "properties":
                if not isinstance(raw_v, dict):
                    raise ValueError(f"{field_label}.properties must be a JSON object")
                if len(raw_v) > MAX_INTEROP_SCHEMA_PROPERTIES:
                    raise ValueError(
                        f"{field_label}.properties exceeds limit of {MAX_INTEROP_SCHEMA_PROPERTIES} keys"
                    )
            out[k] = _sanitize_schema_node(raw_v, depth=depth + 1, field_label=field_label)
        return out
    if isinstance(node, list):
        if len(node) > MAX_INTEROP_SCHEMA_PROPERTIES:
            raise ValueError(
                f"{field_label} array exceeds limit of {MAX_INTEROP_SCHEMA_PROPERTIES} items"
            )
        return [_sanitize_schema_node(item, depth=depth + 1, field_label=field_label) for item in node]
    if isinstance(node, str):
        return _UNSAFE_TEXT_CHARS_RE.sub("", node)
    return node


def validate_interop_schema_definition(schema: Any, *, field_label: str) -> dict[str, Any]:
    """Validate and sanitize an export inputSchema / outputSchema definition (fail-closed)."""
    if not isinstance(schema, dict):
        raise ValueError(f"{field_label} must be a JSON Schema object")
    schema_type = schema.get("type")
    if schema_type is not None and schema_type != "object":
        raise ValueError(f"{field_label}.type must be 'object'")
    normalized = dict(schema)
    if "type" not in normalized:
        normalized["type"] = "object"
    if "properties" not in normalized:
        normalized["properties"] = {}
    sanitized = _sanitize_schema_node(normalized, depth=0, field_label=field_label)
    try:
        encoded = json.dumps(sanitized, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field_label} is not JSON-serializable: {exc}") from exc
    if len(encoded) > MAX_INTEROP_SCHEMA_BYTES:
        raise ValueError(
            f"{field_label} serialized size ({len(encoded)} bytes) exceeds {MAX_INTEROP_SCHEMA_BYTES} byte limit"
        )
    return sanitized


def _matches_json_type(value: Any, expected_type: str) -> bool:
    if expected_type == "object":
        return isinstance(value, dict)
    if expected_type == "array":
        return isinstance(value, list)
    if expected_type == "string":
        return isinstance(value, str)
    if expected_type == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected_type == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if expected_type == "boolean":
        return isinstance(value, bool)
    if expected_type == "null":
        return value is None
    return True


def validate_payload_against_schema(
    payload: Any,
    schema: dict[str, Any],
    *,
    path: str = "$",
) -> list[str]:
    """Validate a runtime payload against our constrained JSON Schema subset.

    Supports: `type` (str or list[str]), `enum`, `required`, `properties`,
    `additionalProperties`, `minimum`, `maximum`, `minLength`, `maxLength`,
    `items`, and `anyOf`.
    """
    if not isinstance(schema, dict):
        return []
    errors: list[str] = []

    raw_type = schema.get("type")
    if isinstance(raw_type, str):
        if not _matches_json_type(payload, raw_type):
            return [f"{path}: expected type '{raw_type}'"]
    elif isinstance(raw_type, list) and raw_type:
        if not any(isinstance(t, str) and _matches_json_type(payload, t) for t in raw_type):
            return [f"{path}: expected one of types {raw_type}"]

    if "enum" in schema and isinstance(schema["enum"], list):
        if payload not in schema["enum"]:
            errors.append(f"{path}: value must be one of {schema['enum']}")

    if isinstance(payload, str):
        min_len = schema.get("minLength")
        if isinstance(min_len, int) and len(payload) < min_len:
            errors.append(f"{path}: length must be >= {min_len}")
        max_len = schema.get("maxLength")
        if isinstance(max_len, int) and len(payload) > max_len:
            errors.append(f"{path}: length must be <= {max_len}")

    if isinstance(payload, (int, float)) and not isinstance(payload, bool):
        minimum = schema.get("minimum")
        if isinstance(minimum, (int, float)) and not isinstance(minimum, bool) and payload < minimum:
            errors.append(f"{path}: must be >= {minimum}")
        maximum = schema.get("maximum")
        if isinstance(maximum, (int, float)) and not isinstance(maximum, bool) and payload > maximum:
            errors.append(f"{path}: must be <= {maximum}")

    if isinstance(payload, dict):
        required = schema.get("required")
        if isinstance(required, list):
            for req_key in required:
                if isinstance(req_key, str) and (req_key not in payload or payload[req_key] is None):
                    errors.append(f"{path}.{req_key}: field is required")
        props = schema.get("properties")
        prop_map = props if isinstance(props, dict) else {}
        for k, v in payload.items():
            if k in prop_map and isinstance(prop_map[k], dict):
                errors.extend(validate_payload_against_schema(v, prop_map[k], path=f"{path}.{k}"))
            else:
                add_props = schema.get("additionalProperties", True)
                if add_props is False:
                    errors.append(f"{path}.{k}: additional property is not allowed")
                elif isinstance(add_props, dict):
                    errors.extend(validate_payload_against_schema(v, add_props, path=f"{path}.{k}"))

    if isinstance(payload, list):
        items_schema = schema.get("items")
        if isinstance(items_schema, dict):
            for idx, item in enumerate(payload):
                errors.extend(
                    validate_payload_against_schema(item, items_schema, path=f"{path}[{idx}]")
                )

    any_of = schema.get("anyOf")
    if isinstance(any_of, list) and any_of:
        branch_ok = any(
            isinstance(sub, dict) and not validate_payload_against_schema(payload, sub, path=path)
            for sub in any_of
        )
        if not branch_ok:
            errors.append(f"{path}: does not satisfy anyOf schema constraint")

    return errors


def _mock_value_for_schema(schema: Any, *, key_name: str = "value", depth: int = 0) -> Any:
    if not isinstance(schema, dict) or depth > 5:
        return None
    if "default" in schema:
        return schema["default"]
    if isinstance(schema.get("enum"), list) and schema["enum"]:
        return schema["enum"][0]

    raw_type = schema.get("type")
    if isinstance(raw_type, list) and raw_type:
        # Prefer first non-null type
        expected = next((t for t in raw_type if t != "null"), "null")
    elif isinstance(raw_type, str):
        expected = raw_type
    elif "properties" in schema:
        expected = "object"
    else:
        expected = "string"

    if expected == "boolean":
        return True if key_name == "ok" else False
    if expected == "integer":
        minimum = schema.get("minimum")
        return int(minimum) if isinstance(minimum, (int, float)) and not isinstance(minimum, bool) else 0
    if expected == "number":
        minimum = schema.get("minimum")
        return float(minimum) if isinstance(minimum, (int, float)) and not isinstance(minimum, bool) else 0.0
    if expected == "string":
        return f"mock_{key_name}"
    if expected == "array":
        items_schema = schema.get("items")
        if isinstance(items_schema, dict) and depth < 4:
            return [_mock_value_for_schema(items_schema, key_name=f"{key_name}_item", depth=depth + 1)]
        return []
    if expected == "object":
        props = schema.get("properties")
        out: dict[str, Any] = {}
        if isinstance(props, dict):
            for k, sub in props.items():
                out[str(k)] = _mock_value_for_schema(sub, key_name=str(k), depth=depth + 1)
        return out
    return None


def generate_mock_from_schema(output_schema: dict[str, Any]) -> dict[str, Any]:
    """Generate a deterministic, desensitized mock object from an export's outputSchema."""
    mocked = _mock_value_for_schema(output_schema, key_name="result", depth=0)
    if not isinstance(mocked, dict):
        mocked = {"ok": True, "data": mocked}
    mocked["_mock"] = True
    return mocked


def validate_export_permissions_against_registry(
    manifest: PluginManifest,
    permission_registry: PermissionRegistry,
) -> list[str]:
    """Layer-2 check: verify export permissions exist in PERMISSION-REGISTRY.yaml, are active (non-deprecated),
    and satisfy read/write & anti-downgrade constraints.
    """
    errors: list[str] = []
    if not manifest.exports:
        return errors

    perm_entries = {entry.point: entry for entry in permission_registry.permissions}
    action_perms = (
        manifest.entry.action_permissions
        if manifest.entry is not None and not isinstance(manifest.entry, str)
        else {}
    )

    for exp in manifest.exports:
        act_key = exp.action.lower()
        act_perm = action_perms.get(act_key) or action_perms.get("*")
        if not act_perm:
            errors.append(
                f"export {exp.name!r}: action {exp.action!r} is missing from entry.actionPermissions"
            )
            continue

        eff_perm = exp.permission or act_perm
        for label, perm_val in (("actionPermissions", act_perm), ("export.permission", eff_perm)):
            entry = perm_entries.get(perm_val)
            if entry is None:
                errors.append(
                    f"export {exp.name!r}: {label} {perm_val!r} is not registered in PERMISSION-REGISTRY.yaml"
                )
            elif entry.deprecated:
                errors.append(
                    f"export {exp.name!r}: {label} {perm_val!r} is deprecated and forbidden for exports"
                )

        if exp.mode == "write":
            if is_read_only_permission(eff_perm) or is_read_only_permission(act_perm):
                errors.append(
                    f"export {exp.name!r}: write export cannot use read-only permission ({eff_perm!r} / {act_perm!r})"
                )
        if exp.permission and is_read_only_permission(exp.permission) and not is_read_only_permission(act_perm):
            errors.append(
                f"export {exp.name!r}: export.permission {exp.permission!r} downgrades entry.actionPermissions {act_perm!r}"
            )
        if eff_perm.startswith("project.") and exp.scope == "platform":
            errors.append(
                f"export {exp.name!r}: project permission {eff_perm!r} requires scope='project'"
            )

    return errors
