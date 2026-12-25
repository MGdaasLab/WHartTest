"""Tool name & JSON Schema sanitization for strict LLM tool-calling gateways.

Strict providers (e.g. Zhipu BigModel, OpenAI, Anthropic) reject the entire
request with HTTP 400 if *any* mounted tool violates JSON Schema / naming rules:
- tool name outside ``^[a-zA-Z0-9_-]{1,64}$`` (especially long MCP / plugin names);
- non-string ``description`` or ``title`` (such as a Python trailing-comma tuple
  serialized by Pydantic into a JSON array);
- unresolved ``$defs`` / ``definitions`` / ``$ref`` pointers (only AgentScope's
  ``OpenAIChatModel`` flattens them; DeepSeek / DashScope / Anthropic / Responses
  pass them through verbatim);
- ``type: "array"`` without an ``items`` schema dict, or ``required`` referencing
  keys absent from ``properties``.

Keeping sanitization in one zero-dependency leaf module lets platform tools,
T1 plugin ``aiTools`` and external MCP tools share identical guarantees.
"""

from __future__ import annotations

import copy
import hashlib
import re
from typing import Any

TOOL_NAME_MAX_LEN = 64
_TOOL_NAME_RE = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")
_ILLEGAL_NAME_CHAR_RE = re.compile(r"[^a-zA-Z0-9_-]")
# JSON Schema keywords whose dict keys are user property/definition names rather
# than schema metadata keywords (e.g. a property literally named "description").
_SCHEMA_MAP_KEYS = frozenset({"properties", "$defs", "definitions", "patternProperties"})
# 结构判断而非键名判断：只有站在「schema 节点」上、且键是 map 类关键字时，其值才是
# 「名字 → schema」映射（键是用户起的属性名 / 定义名 / 正则）；再往下一层永远是 schema。
# 否则属性名恰好叫 definitions / $defs / patternProperties 时，其子树会被误当成映射层，
# description/required/items 清洗与 $ref 内联全部漏做，严格网关直接 400。


def _child_is_schema_map(in_schema_map: bool, key: str) -> bool:
    """Return whether recursing into ``key``'s value enters a name→schema map level."""
    return (not in_schema_map) and (key in _SCHEMA_MAP_KEYS)


def sanitize_tool_name(name: str, *, max_len: int = TOOL_NAME_MAX_LEN) -> str:
    """Return a deterministic LLM-safe tool name matching ``^[a-zA-Z0-9_-]{1,max_len}$``.

    Names that are already valid and within ``max_len`` are returned unchanged so
    existing tool identifiers, approval rules and audit logs stay identical.
    Overlong names keep a readable prefix plus an 8-char SHA-256 suffix.
    """
    raw = str(name or "").strip()
    cleaned = _ILLEGAL_NAME_CHAR_RE.sub("_", raw) or "tool"
    limit = max(16, int(max_len))
    if len(cleaned) <= limit:
        return cleaned
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:8]
    prefix_len = max(1, limit - 1 - len(digest))
    prefix = cleaned[:prefix_len].rstrip("_-") or cleaned[:prefix_len]
    return f"{prefix}_{digest}"


def sanitize_tool_description(description: Any, *, fallback: str = "Tool") -> str:
    """Coerce a tool or field description into a non-empty string."""
    text = _coerce_text(description)
    return text if text else fallback


def _coerce_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, (list, tuple)):
        parts = [str(item).strip() for item in value if item is not None and str(item).strip()]
        return " ".join(parts)
    return str(value)


def _resolve_local_ref(ref: str, root: dict[str, Any]) -> Any | None:
    if not isinstance(ref, str) or not ref.startswith("#/"):
        return None
    parts = ref[2:].split("/")
    cur: Any = root
    for raw_part in parts:
        part = raw_part.replace("~1", "/").replace("~0", "~")
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        else:
            return None
    return cur


def _inline_refs(
    node: Any,
    root: dict[str, Any],
    seen: frozenset[str],
    *,
    in_schema_map: bool = False,
) -> Any:
    if isinstance(node, list):
        return [_inline_refs(item, root, seen) for item in node]
    if not isinstance(node, dict):
        return node

    if not in_schema_map and "$ref" in node and isinstance(node["$ref"], str):
        ref = node["$ref"]
        if ref not in seen:
            target = _resolve_local_ref(ref, root)
            if isinstance(target, dict):
                resolved = _inline_refs(copy.deepcopy(target), root, seen | {ref})
                siblings = {
                    k: _inline_refs(v, root, seen, in_schema_map=_child_is_schema_map(in_schema_map, k))
                    for k, v in node.items()
                    if k != "$ref"
                }
                if isinstance(resolved, dict):
                    merged = dict(resolved)
                    merged.update(siblings)
                    return merged
                return resolved
        # Unresolvable or cyclic ref: drop $ref so strict gateways do not 400 on dangling pointers.
        fallback = {
            k: _inline_refs(v, root, seen, in_schema_map=_child_is_schema_map(in_schema_map, k))
            for k, v in node.items()
            if k != "$ref"
        }
        fallback.setdefault("type", "object")
        return fallback

    out: dict[str, Any] = {}
    for k, v in node.items():
        if not in_schema_map and k in ("$defs", "definitions", "$schema"):
            continue
        out[k] = _inline_refs(v, root, seen, in_schema_map=_child_is_schema_map(in_schema_map, k))
    return out


def _clean_schema_node(node: Any, *, in_schema_map: bool = False) -> Any:
    if isinstance(node, list):
        return [_clean_schema_node(item) for item in node]
    if isinstance(node, tuple):
        return [_clean_schema_node(item) for item in node]
    if not isinstance(node, dict):
        return node

    cleaned: dict[str, Any] = {}
    for k, v in node.items():
        if not in_schema_map and k in ("description", "title"):
            if v is None:
                continue
            cleaned[k] = _coerce_text(v)
            continue
        cleaned[k] = _clean_schema_node(v, in_schema_map=_child_is_schema_map(in_schema_map, k))

    if not in_schema_map:
        if cleaned.get("type") == "array" and not isinstance(cleaned.get("items"), dict):
            cleaned["items"] = {}

        if "required" in cleaned:
            raw_req = cleaned["required"]
            props = cleaned.get("properties") if isinstance(cleaned.get("properties"), dict) else None
            if isinstance(raw_req, (list, tuple)):
                deduped: list[str] = []
                seen_req: set[str] = set()
                for item in raw_req:
                    if not isinstance(item, str) or not item or item in seen_req:
                        continue
                    if props is not None and item not in props:
                        continue
                    seen_req.add(item)
                    deduped.append(item)
                cleaned["required"] = deduped
            else:
                cleaned.pop("required", None)

    return cleaned


def sanitize_tool_schema(schema: Any) -> dict[str, Any]:
    """Return a self-contained, strict-gateway-safe JSON Schema object for a tool."""
    if not isinstance(schema, dict):
        return {"type": "object", "properties": {}}
    cloned = copy.deepcopy(schema)
    inlined = _inline_refs(cloned, cloned, frozenset())
    cleaned = _clean_schema_node(inlined)
    if not isinstance(cleaned, dict):
        cleaned = {}
    cleaned["type"] = "object"
    if not isinstance(cleaned.get("properties"), dict):
        cleaned["properties"] = {}
    return cleaned


def validate_tool_schema(tool_schema: dict[str, Any]) -> list[str]:
    """Validate an AgentScope/OpenAI wire-format tool schema and return all violations."""
    violations: list[str] = []
    if not isinstance(tool_schema, dict):
        return ["tool schema must be a dict"]
    fn = tool_schema.get("function") if isinstance(tool_schema.get("function"), dict) else tool_schema
    name = fn.get("name")
    if not isinstance(name, str) or not _TOOL_NAME_RE.match(name):
        violations.append(f"invalid tool name: {name!r} (len={len(str(name or ''))})")
    desc = fn.get("description")
    if not isinstance(desc, str) or not desc.strip():
        violations.append(f"{name}: tool description must be a non-empty str, got {type(desc).__name__}")
    params = fn.get("parameters") if "parameters" in fn else fn.get("input_schema")
    if not isinstance(params, dict) or params.get("type") != "object":
        violations.append(f"{name}: parameters root must be object schema")
        return violations
    if not isinstance(params.get("properties"), dict):
        violations.append(f"{name}: parameters.properties must be a dict")

    def _walk(node: Any, path: str, *, in_map: bool = False) -> None:
        if isinstance(node, dict):
            if not in_map:
                for text_key in ("description", "title"):
                    if text_key in node and node[text_key] is not None and not isinstance(node[text_key], str):
                        violations.append(
                            f"{path}.{text_key} must be str, got {type(node[text_key]).__name__}"
                        )
                for ref_key in ("$ref", "$defs", "definitions"):
                    if ref_key in node:
                        violations.append(f"{path} contains unresolved {ref_key}")
                if node.get("type") == "array" and not isinstance(node.get("items"), dict):
                    violations.append(f"{path}: array schema missing dict items")
                if "required" in node:
                    req = node["required"]
                    props = node.get("properties") if isinstance(node.get("properties"), dict) else None
                    if not isinstance(req, list) or not all(isinstance(x, str) for x in req):
                        violations.append(f"{path}.required must be list[str]")
                    elif props is not None:
                        missing = [x for x in req if x not in props]
                        if missing:
                            violations.append(f"{path}.required references unknown properties: {missing}")
            for k, v in node.items():
                _walk(v, f"{path}.{k}", in_map=_child_is_schema_map(in_map, k))
        elif isinstance(node, (list, tuple)):
            for idx, item in enumerate(node):
                _walk(item, f"{path}[{idx}]")

    _walk(params, str(name or "<unnamed>"))
    return violations
