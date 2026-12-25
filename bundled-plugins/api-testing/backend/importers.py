"""Import parsing for the API Testing plugin: OpenAPI 3, Swagger 2, Postman Collection v2 and cURL commands.

Pure standard library; YAML documents additionally need PyYAML (checked at import time of the
file, never at worker start). Nothing here touches storage: parsing only produces the preview
items that ``apis/apply-import`` later stores.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import re
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit

from store import (
    MAX_IMPORT_MODELS,
    MAX_MODEL_FIELD_DEPTH,
    MAX_MODEL_FIELDS,
    StoreError,
    normalize_directory_path,
)

MAX_FILE_BYTES = 20 * 1024 * 1024
MAX_FILE_BASE64_CHARS = ((MAX_FILE_BYTES + 2) // 3) * 4 + 128
# YAML parses on the worker's single thread: without libyaml a large document blocks every call
# to the plugin for tens of seconds (WHTEST-830). JSON (fast stdlib) and cURL keep the 20 MB cap;
# YAML gets its own tighter one.
MAX_YAML_FILE_BYTES = 5 * 1024 * 1024
MAX_PREVIEW_ITEMS = 500
# Serialized budget of one preview (it is returned in a single 1 MiB RPC frame).
MAX_PREVIEW_BYTES = 700 * 1024
MAX_BODY_EXAMPLE_CHARS = 16384
MAX_DESCRIPTION_CHARS = 4000
MAX_EXAMPLE_DEPTH = 4
# 请求体字段说明：每个接口最多带走这么多行，嵌套最多展开两层（顶级 → 子对象 → 孙对象）。
MAX_BODY_FIELDS = 80
MAX_FIELD_DEPTH = 2
HTTP_METHODS = ("get", "put", "post", "delete", "options", "head", "patch", "trace")
_PARAM_LOCATIONS = ("query", "path", "header")
_JSON_MEDIA_TYPES = ("json", "+json")

_SKIP = object()
_STRING_FORMATS: dict[str, str] = {
    "date": "2026-01-01",
    "date-time": "2026-01-01T08:00:00Z",
    "time": "08:00:00",
    "email": "user@example.com",
    "hostname": "example.com",
    "uri": "https://example.com",
    "url": "https://example.com",
    "uuid": "00000000-0000-4000-8000-000000000001",
    "ipv4": "127.0.0.1",
    "ipv6": "::1",
    "password": "******",
    "binary": "",
}
_TYPE_DEFAULTS: dict[str, Any] = {
    "string": "string",
    "integer": 1,
    "number": 1,
    "boolean": True,
    "null": None,
}
# cURL options that take a separate argument but are irrelevant here: the argument must still be
# consumed so it is not mistaken for the URL.
_CURL_SKIPPED_VALUE_OPTIONS = {
    "-o", "--output", "-m", "--max-time", "--connect-timeout", "-u", "--user", "-b", "--cookie",
    "-A", "--user-agent", "-e", "--referer", "-w", "--write-out", "-c", "--cookie-jar",
    "-T", "--upload-file", "-x", "--proxy", "--cacert", "--cert", "--key", "--retry", "-F",
    "--form", "-E", "--cert-type", "--key-type", "--limit-rate", "-y", "--speed-time",
    "-Y", "--speed-limit", "--max-filesize",
}
_CURL_VALUE_OPTIONS = {
    "-X": "request", "--request": "request",
    "-H": "header", "--header": "header",
    "-d": "data", "--data": "data", "--data-raw": "data", "--data-binary": "data",
    "--data-ascii": "data", "--url": "url",
}
_CURL_FLAG_OPTIONS = {"-I": "head", "--head": "head", "-G": "get", "--get": "get"}
_URL_TOKEN_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*://\S+$")
# Version-prefix path segments ("v1.2") are not hostnames even though they carry a dot.
_VERSION_LIKE_RE = re.compile(r"^v?\d{1,3}(\.\d{1,3}){1,2}$")
# Bare IPv4 (WHTEST-1702): dotted all-numeric with octet-shaped groups — a host, not a version.
_IPV4_LIKE_RE = re.compile(r"^\d{1,3}(\.\d{1,3}){3}$")


def _looks_like_authority(first: str) -> bool:
    """Whether a schemeless URL's first segment is a host (``api.example.com``,
    ``localhost:8080``, ``192.168.1.5`` or ``192.168.1.5:8080``) rather than a relative
    path (``v1.2/users``). The port part is stripped before the shape checks (WHTEST-1708)."""
    if "." not in first:
        return ":" in first  # localhost:8080 — a port with no dots is still an authority
    host_part = first.split(":", 1)[0]
    if _VERSION_LIKE_RE.match(host_part):
        return False
    if _IPV4_LIKE_RE.match(host_part):
        return all(int(part) <= 255 for part in host_part.split("."))
    return any(char.isalpha() for char in first)
# Postman folder names join into one module path; the same cap as OpenAPI tags applies.
MAX_POSTMAN_WALK_ITEMS = 1000
# Postman raw-body language → the media type the plugin stores on the API.
_POSTMAN_LANG_MEDIA = {
    "json": "application/json",
    "xml": "application/xml",
    "html": "text/html",
    "javascript": "application/javascript",
}
# Path segments that only name a parameter: ``{id}``, ``:id`` or ``<id>``.
_PLACEHOLDER_RE = re.compile(r"^(\{[^/]*\}|:[^/]+|<[^/]*>)$")
_CURL_LINE_RE = re.compile(r"(?im)^\s*curl\s")


def decode_upload(name: str, content_base64: Any) -> bytes:
    """Decode the ``contentBase64`` of an import, enforcing the 20 MB limit."""
    text = str(content_base64 or "").strip()
    if not text:
        raise StoreError("invalid_input", "文件内容不能为空。")
    if text.startswith("data:") and "," in text:
        text = text.split(",", 1)[1]
    if len(text) > MAX_FILE_BASE64_CHARS:
        raise StoreError("file_too_large", "文件不能超过 20 MB。")
    try:
        raw = base64.b64decode(text, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise StoreError("parse_failed", "文件内容不是合法的 Base64 数据。") from exc
    if len(raw) > MAX_FILE_BYTES:
        raise StoreError("file_too_large", "文件不能超过 20 MB。")
    return raw


def _decode_text(raw: bytes) -> str:
    for encoding in ("utf-8-sig", "gbk"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


# ---------- cURL ----------


def _tokenize_shell(text: str) -> list[list[str]]:
    """Split shell-like text into commands (one per line / ``;``) of tokens."""
    commands: list[list[str]] = []
    tokens: list[str] = []
    current: list[str] = []
    quote: str | None = None
    started = False
    index = 0
    length = len(text)

    def flush() -> None:
        nonlocal current, started
        if started:
            tokens.append("".join(current))
        current = []
        started = False

    while index < length:
        char = text[index]
        if quote:
            if char == "\\" and quote == '"' and index + 1 < length:
                nxt = text[index + 1]
                if nxt == "\n":
                    index += 2
                    continue
                if nxt in '"\\$`':
                    current.append(nxt)
                    index += 2
                    continue
            if char == quote:
                quote = None
                index += 1
                continue
            current.append(char)
            index += 1
            continue
        if char in ("'", '"'):
            quote = char
            started = True
            index += 1
            continue
        if char == "\\" and index + 1 < length:
            if text[index + 1] == "\n":
                index += 2
                continue
            current.append(text[index + 1])
            started = True
            index += 2
            continue
        if char in (" ", "\t", "\r"):
            flush()
            index += 1
            continue
        if char in ("\n", ";"):
            flush()
            if tokens:
                commands.append(tokens)
                tokens = []
            index += 1
            continue
        if char == "#" and not started:
            while index < length and text[index] != "\n":
                index += 1
            continue
        current.append(char)
        started = True
        index += 1
    flush()
    if tokens:
        commands.append(tokens)
    return commands


def _name_from_url(url: str) -> str:
    segments = [part for part in urlsplit(url).path.split("/") if part]
    for segment in reversed(segments):
        if not _PLACEHOLDER_RE.fullmatch(segment):
            return re.sub(r"[{}]", "", segment)[:200]
    return (urlsplit(url).hostname or "request")[:200]


def _parse_curl_command(tokens: list[str]) -> dict[str, Any] | None:
    url: str | None = None
    method: str | None = None
    headers: list[tuple[str, str]] = []
    data: list[str] = []
    head = False
    index = 1
    while index < len(tokens):
        token = tokens[index]
        if not token.startswith("-"):
            if url is None and _URL_TOKEN_RE.match(token):
                url = token
            index += 1
            continue
        name, _, inline = token.partition("=")
        lowered = name.lower()
        if lowered in _CURL_VALUE_OPTIONS:
            if inline:
                value, step = inline, 0
            else:
                value, step = (tokens[index + 1] if index + 1 < len(tokens) else ""), 1
            kind = _CURL_VALUE_OPTIONS[lowered]
            if kind == "request":
                method = value.strip().upper()
            elif kind == "header":
                key, _, header_value = value.partition(":")
                if key.strip():
                    headers.append((key.strip(), header_value.strip()))
            elif kind == "data":
                data.append(value)
            elif url is None:
                url = value
            index += 1 + step
            continue
        if len(lowered) > 2 and lowered.startswith("-x") and not lowered.startswith("--"):
            method = token[2:].strip().upper()  # attached short form: -XPOST
            index += 1
            continue
        if lowered in _CURL_FLAG_OPTIONS:
            head = head or _CURL_FLAG_OPTIONS[lowered] == "head"
            index += 1
            continue
        # Unknown option: never let its argument be taken for the URL.
        index += 2 if (lowered in _CURL_SKIPPED_VALUE_OPTIONS and not inline) else 1
    if url is None:
        return None
    body = "&".join(item for item in data if item != "")
    content_type = next((v for k, v in headers if k.lower() == "content-type"), "")
    if not content_type and body:
        try:
            json.loads(body)
            content_type = "application/json"
        except ValueError:
            content_type = "application/x-www-form-urlencoded"
    return {
        "name": _name_from_url(url),
        "method": "HEAD" if head and not method else (method or ("POST" if data else "GET")),
        "path": url,
        "summary": "",
        "description": "",
        "params": [],
        "bodyExample": body or None,
        "contentType": content_type or None,
        "module": "",
        "source": "curl",
        "selected": True,
    }


def parse_curl(text: str) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for tokens in _tokenize_shell(text):
        if tokens and tokens[0].rsplit("/", 1)[-1].rsplit("\\", 1)[-1].removesuffix(".exe").lower() == "curl":
            item = _parse_curl_command(tokens)
            if item is not None:
                items.append(item)
    return items


# ---------- OpenAPI 3 / Swagger 2 ----------


class _Resolver:
    """Follows local ``$ref`` pointers (``#/components/schemas/Foo``) inside one document."""

    def __init__(self, doc: dict[str, Any]) -> None:
        self.doc = doc

    def _lookup(self, ref: str) -> Any:
        if not ref.startswith("#"):
            return None  # references into other files / URLs are not supported
        current: Any = self.doc
        for raw_part in ref[1:].split("/"):
            if not raw_part:
                continue
            part = raw_part.replace("~1", "/").replace("~0", "~")
            if isinstance(current, list):
                if not part.isdigit() or int(part) >= len(current):
                    return None
                current = current[int(part)]
            elif isinstance(current, dict):
                if part not in current:
                    return None
                current = current[part]
            else:
                return None
        return current

    def resolve(self, node: Any) -> Any:
        hops = 0
        while isinstance(node, dict) and isinstance(node.get("$ref"), str) and hops < 32:
            target = self._lookup(node["$ref"])
            if target is None or target is node:
                break
            node = target
            hops += 1
        return node


def _plain(value: Any) -> str:
    if value is None:
        return ""
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)


def _example_for(schema: Any, resolver: _Resolver, depth: int = 0, stack: tuple[int, ...] = ()) -> Any:
    """One example value for a schema: explicit example/default/enum first, then type defaults.

    Property and item recursion is bounded by ``depth``; ``stack`` only guards the composition
    keywords (allOf / oneOf / anyOf), which recurse without going any deeper.
    """
    node = resolver.resolve(schema)
    if not isinstance(node, dict):
        return _SKIP
    if "example" in node:
        return node["example"]
    if "default" in node:
        return node["default"]
    enum = node.get("enum")
    if isinstance(enum, list) and enum:
        return enum[0]
    if id(node) in stack:
        return _SKIP
    inner = (*stack, id(node))
    all_of = node.get("allOf")
    if isinstance(all_of, list) and all_of:
        merged: dict[str, Any] = {}
        for part in all_of:
            value = _example_for(part, resolver, depth, inner)
            if isinstance(value, dict):
                merged.update(value)
        own = _example_for({k: v for k, v in node.items() if k != "allOf"}, resolver, depth, stack)
        return {**merged, **own} if isinstance(own, dict) else (merged or own)
    for keyword in ("oneOf", "anyOf"):
        options = node.get(keyword)
        if isinstance(options, list) and options:
            return _example_for(options[0], resolver, depth, inner)

    kind = node.get("type")
    if isinstance(kind, list):
        kind = kind[0] if kind else None
    if kind is None:
        if "properties" in node:
            kind = "object"
        elif "items" in node:
            kind = "array"
        else:
            return None
    if kind == "object":
        properties = resolver.resolve(node.get("properties"))
        required = {str(name) for name in node.get("required") or []}
        result: dict[str, Any] = {}
        if isinstance(properties, dict) and depth < MAX_EXAMPLE_DEPTH:
            for key, sub in list(properties.items())[:50]:
                # Deep levels only carry required fields, so the example stays readable.
                if depth >= 3 and key not in required:
                    continue
                value = _example_for(sub, resolver, depth + 1, stack)
                if value is not _SKIP:
                    result[key] = value
        return result
    if kind == "array":
        if depth >= MAX_EXAMPLE_DEPTH:
            return _SKIP
        items = node.get("items")
        if isinstance(items, list):
            items = items[0] if items else None
        value = _example_for(items, resolver, depth + 1, stack) if items is not None else None
        return [] if value is _SKIP else [value]  # never leak the "too deep" marker into a body
    if kind == "string":
        return _STRING_FORMATS.get(str(node.get("format") or ""), _TYPE_DEFAULTS["string"])
    return _TYPE_DEFAULTS.get(kind)


# _schema_type 跟随 $ref 的兜底跳数：真正把自引用链断开的是沿路径的节点 id 环检测，
# 这个深度上限只是第二道保险（超深的有限链退化成裸 array 显示，WHTEST-1827）。
MAX_TYPE_REF_HOPS = 12


def _schema_type(
    node: Any, resolver: _Resolver | None = None, depth: int = 0, seen: frozenset[int] = frozenset()
) -> str:
    """One schema node's type for display: ``string`` / ``integer`` / ``array<string>`` / ``object``.

    Formats ride along in parentheses (``string(date-time)``) because they tell the tester what the
    value looks like; a nullable type union uses its first non-null member. A ``$ref`` is followed
    when a resolver is handed in — an ``items: {$ref: Tag}`` then reads as ``array<string>``
    instead of a bare ``array``. Following is cycle-guarded by the ``seen`` set of node ids
    (WHTEST-1827): a self- or mutually-referential array schema cuts the chain instead of
    recursing forever, and finite chains of any depth still display.
    """
    if depth > MAX_TYPE_REF_HOPS:
        return ""
    if isinstance(node, dict) and resolver is not None:
        node = resolver.resolve(node)
    if not isinstance(node, dict):
        return ""
    if id(node) in seen:
        return ""
    kind = node.get("type")
    if isinstance(kind, list):
        kind = next((str(item) for item in kind if str(item) != "null"), "")
    kind = str(kind or "").strip()
    if not kind:
        if isinstance(node.get("properties"), dict):
            kind = "object"
        elif node.get("items") is not None:
            kind = "array"
        else:
            return ""
    if kind == "array":
        items = node.get("items")
        if isinstance(items, list):
            items = items[0] if items else None
        inner = (
            _schema_type(items, resolver, depth + 1, seen | {id(node)}) if isinstance(items, dict) else ""
        )
        return f"array<{inner}>" if inner else "array"
    fmt = str(node.get("format") or "").strip()
    return f"{kind}({fmt})" if fmt else kind


def _object_members(
    node: Any, resolver: _Resolver, stack: tuple[int, ...]
) -> tuple[dict[str, Any], set[str]]:
    """Properties and required names of one schema, merged through allOf / the first oneOf."""
    node = resolver.resolve(node)
    if not isinstance(node, dict) or id(node) in stack:
        return {}, set()
    stack = (*stack, id(node))
    props: dict[str, Any] = {}
    required: set[str] = set()
    all_of = node.get("allOf")
    if isinstance(all_of, list):
        for part in all_of:
            sub_props, sub_required = _object_members(part, resolver, stack)
            props.update(sub_props)
            required |= sub_required
    own = node.get("properties")
    if isinstance(own, dict):
        props.update(own)
    required |= {str(name) for name in node.get("required") or [] if str(name)}
    for keyword in ("oneOf", "anyOf"):
        options = node.get(keyword)
        if isinstance(options, list) and options:
            sub_props, sub_required = _object_members(options[0], resolver, stack)
            for key, value in sub_props.items():
                props.setdefault(key, value)
            required |= sub_required
    return props, required


def _ref_target_name(node: Any) -> str:
    """本地 ``$ref`` 指向的定义名（``#/definitions/Tag`` / ``#/components/schemas/Tag`` → ``Tag``）；
    外部文件 / 远程引用返回空。名字是导入侧的引用币种：模型落库后由 apply-import 换成 id。"""
    if not isinstance(node, dict):
        return ""
    ref = node.get("$ref")
    if not isinstance(ref, str) or not ref.startswith("#"):
        return ""
    return ref.rstrip("/").rsplit("/", 1)[-1][:200]


def _root_model_row(schema: Any, resolver: _Resolver) -> list[dict[str, Any]] | None:
    """请求体整体就是一个本地定义（body schema 为 ``$ref``）时的文档表：一行以定义命名的
    引用行，嵌套结构由模型持有——导入后模型改名 / 改字段，文档视图随取随新。"""
    name = _ref_target_name(schema)
    if not name:
        return None
    target = resolver.resolve(schema)
    description = str(target.get("description") or "") if isinstance(target, dict) else ""
    return [
        {
            "name": name,
            "type": "object",
            "required": True,
            "description": description[:500],
            "ref": name,
        }
    ]


def _schema_fields(
    schema: Any,
    resolver: _Resolver,
    *,
    prefix: str = "",
    depth: int = 0,
    limit: int = MAX_BODY_FIELDS,
    depth_limit: int = MAX_FIELD_DEPTH,
) -> list[dict[str, Any]]:
    """Flatten one schema into the documented fields the page can display.

    Each row is ``{name, type, required, description}``; nested names carry their path
    (``category.id``) and array items add ``[]`` (``tags[]``), so one flat table stays readable.
    Depth and count are bounded: this is a preview, not a full schema browser. Request bodies use
    the tight default budget; data models pass the wider model budget (a browser shows the whole
    shape).
    A row whose schema (or array items schema) is a direct local ``$ref`` additionally carries
    ``ref`` (the definition name): the importer keeps the inlined type as a readable fallback,
    but apply-import swaps the name for a model id so the doc view / example builder expand the
    referenced model live instead of a frozen copy. Referenced rows do not inline their children
    — the model owns the nested display once the reference exists.
    """
    props, required = _object_members(schema, resolver, ())
    fields: list[dict[str, Any]] = []
    for raw_name, raw in props.items():
        if len(fields) >= limit:
            break
        prop = resolver.resolve(raw)
        if not isinstance(prop, dict):
            continue
        name = f"{prefix}{raw_name}"[:200]
        ref_name = _ref_target_name(raw)
        if not ref_name:
            # 数组项引用模型（items: {$ref: Tag}）：引用同样记在行上，展开与示例按数组项处理。
            ref_name = _ref_target_name(prop.get("items"))
        row: dict[str, Any] = {
            "name": name,
            "type": _schema_type(prop, resolver)[:60],
            "required": str(raw_name) in required,
            "description": str(prop.get("description") or "")[:500],
        }
        if ref_name:
            row["ref"] = ref_name
            fields.append(row)
            continue
        fields.append(row)
        if depth >= depth_limit or len(fields) >= limit:
            continue
        sub_props, _ = _object_members(prop, resolver, ())
        if sub_props:
            fields.extend(
                _schema_fields(
                    prop, resolver, prefix=f"{name}.", depth=depth + 1, limit=limit, depth_limit=depth_limit
                )
            )
            continue
        items = prop.get("items")
        if isinstance(items, list):
            items = items[0] if items else None
        item_props, _ = _object_members(items, resolver, ())
        if item_props:
            fields.extend(
                _schema_fields(
                    items, resolver, prefix=f"{name}[].", depth=depth + 1, limit=limit, depth_limit=depth_limit
                )
            )
    return fields[:limit]


def _media_example(media: Any, resolver: _Resolver) -> Any:
    """The example carried by one media-type entry, or generated from its schema."""
    if not isinstance(media, dict):
        return None
    if "example" in media:
        return media["example"]
    examples = resolver.resolve(media.get("examples"))
    if isinstance(examples, dict) and examples:
        first = resolver.resolve(next(iter(examples.values())))
        if isinstance(first, dict) and "value" in first:
            return first["value"]
    return _example_for(media.get("schema"), resolver)


def _is_json_media(media_type: str) -> bool:
    subtype = media_type.split(";", 1)[0].strip().lower()
    return any(marker in subtype for marker in _JSON_MEDIA_TYPES)


def _is_multipart_media(media_type: str) -> bool:
    return "multipart/form-data" in str(media_type or "").split(";", 1)[0].strip().lower()


def _multipart_parts_json(parts: list[dict[str, Any]]) -> str:
    return json.dumps(parts[:MAX_BODY_FIELDS], ensure_ascii=False, separators=(",", ":"))


def _schema_is_file(node: Any, resolver: _Resolver) -> bool:
    prop = resolver.resolve(node)
    if not isinstance(prop, dict):
        return False
    kind = str(prop.get("type") or "").strip().lower()
    fmt = str(prop.get("format") or "").strip().lower()
    return kind == "file" or (kind == "string" and fmt == "binary")


def _multipart_parts_from_schema(
    schema: Any, media: Any, resolver: _Resolver
) -> list[dict[str, Any]]:
    """Top-level multipart fields of an OpenAPI ``multipart/form-data`` schema as body parts.

    ``string(binary)`` fields become file parts (the tester picks the local file in the editor);
    the rest keep their example / generated example as text values.
    """
    media_example = _media_example(media, resolver) if isinstance(media, dict) else None
    example_map = media_example if isinstance(media_example, dict) else {}
    props, _required = _object_members(schema, resolver, ())
    parts: list[dict[str, Any]] = []
    for raw_name, raw in props.items():
        if len(parts) >= MAX_BODY_FIELDS:
            break
        key = str(raw_name).strip()
        if not key:
            continue
        if _schema_is_file(raw, resolver):
            filename = ""
            src = example_map.get(key)
            if isinstance(src, str):
                filename = src.replace("\\", "/").rsplit("/", 1)[-1][:200]
            parts.append({"key": key[:200], "type": "file", "filename": filename})
            continue
        value: Any = example_map.get(key)
        if value is None:
            value = _example_for(raw, resolver)
        parts.append({"key": key[:200], "type": "text", "value": _plain(value if value is not _SKIP else "")})
    if not parts and isinstance(media_example, dict):
        for key, value in list(media_example.items())[:MAX_BODY_FIELDS]:
            clean_key = str(key).strip()
            if clean_key:
                parts.append({"key": clean_key[:200], "type": "text", "value": _plain(value)})
    return parts


def _serialize_body(example: Any, media_type: str) -> str | None:
    if example is None or example is _SKIP:
        return None
    if isinstance(example, str):
        text = example
    elif isinstance(example, dict) and "x-www-form-urlencoded" in media_type:
        text = urlencode({str(k): _plain(v) for k, v in example.items()})
    elif isinstance(example, (dict, list)):
        text = json.dumps(example, ensure_ascii=False, indent=2)
    else:
        text = _plain(example)
    return text[:MAX_BODY_EXAMPLE_CHARS] or None


def _body_from_request_body(
    request_body: Any, resolver: _Resolver
) -> tuple[str | None, str | None, list[dict[str, Any]]]:
    node = resolver.resolve(request_body)
    content = resolver.resolve(node.get("content")) if isinstance(node, dict) else None
    if not isinstance(content, dict) or not content:
        return None, None, []
    media_type = next(
        (key for key in content if _is_json_media(str(key))),
        next(iter(content)),
    )
    media = resolver.resolve(content.get(media_type))
    schema = media.get("schema") if isinstance(media, dict) else None
    if _is_multipart_media(str(media_type)):
        parts = _multipart_parts_from_schema(schema, media, resolver)
        return (
            str(media_type),
            _multipart_parts_json(parts) if parts else None,
            _schema_fields(schema, resolver),
        )
    example = _serialize_body(_media_example(media, resolver), str(media_type))
    root_row = _root_model_row(schema, resolver)
    return str(media_type), example, root_row if root_row is not None else _schema_fields(schema, resolver)


def _parameters(path_item: dict[str, Any], operation: dict[str, Any], resolver: _Resolver) -> list[dict[str, Any]]:
    merged: dict[tuple[str, str], dict[str, Any]] = {}
    for raw in [*(path_item.get("parameters") or []), *(operation.get("parameters") or [])]:
        param = resolver.resolve(raw)
        if not isinstance(param, dict) or not param.get("name"):
            continue
        location = str(param.get("in") or "query")
        if location not in _PARAM_LOCATIONS:
            continue  # body / formData parameters are handled with the request body
        schema = resolver.resolve(param.get("schema")) if isinstance(param.get("schema"), (dict, str)) else param
        example = param.get("example")
        if example is None and isinstance(schema, dict):
            example = schema.get("example", schema.get("default"))
            if example is None and isinstance(schema.get("enum"), list) and schema["enum"]:
                example = schema["enum"][0]
        if example is None and isinstance(schema, dict) and schema is not param:
            example = _example_for(schema, resolver)
        merged[(str(param["name"]).lower(), location)] = {
            "name": str(param["name"])[:200],
            "in": location,
            "required": bool(param.get("required")),
            "example": _plain(example)[:2000],
            "description": str(param.get("description") or "")[:2000],
            # Swagger 2 keeps type/format on the parameter itself; OpenAPI 3 on its schema.
            "type": _schema_type(schema if isinstance(schema, dict) else param, resolver)[:60],
        }
    return list(merged.values())


def _body_from_swagger_parameters(
    operation: dict[str, Any], doc: dict[str, Any], resolver: _Resolver
) -> tuple[str | None, str | None, list[dict[str, Any]]]:
    """Swagger 2 keeps the body in parameters (``in: body`` / ``in: formData``)."""
    consumes = operation.get("consumes") or doc.get("consumes") or ["application/json"]
    media_type = str(consumes[0] if isinstance(consumes, list) and consumes else consumes)
    form: list[tuple[str, str]] = []
    multipart_parts: list[dict[str, Any]] = []
    has_file_part = False
    fields: list[dict[str, Any]] = []
    for raw in operation.get("parameters") or []:
        param = resolver.resolve(raw)
        if not isinstance(param, dict) or not param.get("name"):
            continue
        if param.get("in") == "body":
            raw_schema = param.get("schema")
            schema = resolver.resolve(raw_schema)
            example = param.get("example")
            if example is None:
                example = _example_for(schema, resolver)
            root_row = _root_model_row(raw_schema, resolver)
            return (
                media_type,
                _serialize_body(example, media_type),
                root_row if root_row is not None else _schema_fields(schema, resolver),
            )
        if param.get("in") == "formData":
            name = str(param["name"]).strip()
            file_param = _schema_is_file(param, resolver)
            if file_param:
                has_file_part = True
                multipart_parts.append({"key": name[:200], "type": "file", "filename": ""})
            else:
                value = _plain(_example_for(param, resolver))
                form.append((name, value))
                multipart_parts.append({"key": name[:200], "type": "text", "value": value})
            if len(fields) < MAX_BODY_FIELDS:
                fields.append(
                    {
                        "name": name[:200],
                        "type": _schema_type(param)[:60],
                        "required": bool(param.get("required")),
                        "description": str(param.get("description") or "")[:500],
                    }
                )
    if form or has_file_part:
        if _is_multipart_media(media_type) or has_file_part:
            return (
                "multipart/form-data",
                _multipart_parts_json(multipart_parts) if multipart_parts else None,
                fields,
            )
        text = urlencode(form)
        return "application/x-www-form-urlencoded", text[:MAX_BODY_EXAMPLE_CHARS], fields
    return None, None, []


def parse_openapi(doc: Any) -> list[dict[str, Any]]:
    """One item per ``paths`` × method; raises ``StoreError`` when this is not an API document.

    A document that only carries data models (``definitions`` / ``components.schemas`` without
    ``paths``) parses to an empty item list so the models can still be imported (WHTEST-1837);
    the caller decides what an empty item list means.
    """
    if not isinstance(doc, dict):
        raise StoreError(
            "unsupported_file",
            "无法识别的文件：仅支持 OpenAPI 3 / Swagger 2（JSON、YAML）、Postman Collection（JSON）与 cURL 命令。",
        )
    components = doc.get("components")
    has_models = isinstance(doc.get("definitions"), dict) or (
        isinstance(components, dict) and isinstance(components.get("schemas"), dict)
    )
    if not isinstance(doc.get("paths"), dict) and not has_models:
        raise StoreError(
            "unsupported_file",
            "无法识别的文件：仅支持 OpenAPI 3 / Swagger 2（JSON、YAML）、Postman Collection（JSON）与 cURL 命令。",
        )
    resolver = _Resolver(doc)
    is_swagger = str(doc.get("swagger") or "").startswith("2")
    items: list[dict[str, Any]] = []
    paths = doc.get("paths") if isinstance(doc.get("paths"), dict) else {}
    for path, raw_path_item in paths.items():
        path_item = resolver.resolve(raw_path_item)
        if not isinstance(path_item, dict):
            continue
        for method in HTTP_METHODS:
            operation = resolver.resolve(path_item.get(method))
            if not isinstance(operation, dict):
                continue
            if is_swagger:
                content_type, body_example, body_fields = _body_from_swagger_parameters(
                    operation, doc, resolver
                )
            else:
                content_type, body_example, body_fields = _body_from_request_body(
                    operation.get("requestBody"), resolver
                )
            summary = str(operation.get("summary") or "")[:500]
            tags = operation.get("tags") or path_item.get("tags") or []
            # 第一个标签即目录：标签里带 /（YApi、showdoc、Eolink 等工具的导出习惯）时按
            # 目录路径拆成多级（与 store.normalize_directory_path 同一口径），不是截断在一级。
            module = normalize_directory_path(tags[0]) if isinstance(tags, list) and tags else ""
            items.append(
                {
                    # summary 是人读的接口名，优先取它：YApi / Apifox / knife4j 这类工具导出的
                    # operationId 往往是自动生成的 add / list，中文名只在 summary 里。
                    "name": (
                        summary.strip()
                        or str(operation.get("operationId") or "").strip()
                        or f"{method.upper()} {path}"
                    )[:200],
                    "method": method.upper(),
                    "path": str(path),
                    "summary": summary,
                    "description": str(operation.get("description") or "")[:MAX_DESCRIPTION_CHARS],
                    "params": _parameters(path_item, operation, resolver),
                    "bodyExample": body_example,
                    "bodyFields": body_fields,
                    "contentType": content_type,
                    "module": module,
                    "source": "openapi",
                    "selected": True,
                }
            )
    return items


# ---------- data models (Swagger 2 ``definitions`` / OpenAPI 3 ``components.schemas``) ----------

# 数据模型是给「浏览」用的：字段展平比请求体预览放宽（上限值归 store 管，两边同源）。
MAX_MODEL_DESCRIPTION_CHARS = 2000
# Serialized budget of the model list inside one preview: the API items and the models SHARE one
# frame budget, so a 700 KB item list cannot stack with a full model list past the frame ceiling
# (WHTEST-1858); models beyond the shared budget are cut with a warning like any other overflow.
MAX_MODELS_PREVIEW_BYTES = 200 * 1024
MAX_PREVIEW_TOTAL_BYTES = 720 * 1024


def parse_openapi_models(doc: Any) -> list[dict[str, Any]]:
    """One model per ``definitions`` (Swagger 2) / ``components.schemas`` (OpenAPI 3) entry.

    Fields reuse the flat documented-field rows of request bodies with the wider model budget;
    circular ``$ref`` chains are cut by the depth cap, and a non-object schema (``string``…)
    still becomes a browsable model with an empty field table.
    """
    if not isinstance(doc, dict):
        return []
    raw: Any = None
    if str(doc.get("swagger") or "").startswith("2"):
        raw = doc.get("definitions")
    else:
        components = doc.get("components")
        if isinstance(components, dict):
            raw = components.get("schemas")
        # 宽松兜底：转换器导出的 OpenAPI 3 文档偶尔仍带 Swagger 2 的 definitions。
        if not isinstance(raw, dict):
            raw = doc.get("definitions")
    if not isinstance(raw, dict):
        return []
    resolver = _Resolver(doc)
    models: list[dict[str, Any]] = []
    for name, schema in raw.items():
        if len(models) >= MAX_IMPORT_MODELS:
            break
        node = resolver.resolve(schema)
        if not isinstance(node, dict):
            continue
        models.append(
            {
                "name": str(name).strip()[:200],
                "description": str(node.get("description") or "")[:MAX_MODEL_DESCRIPTION_CHARS],
                "fields": _schema_fields(
                    node,
                    resolver,
                    limit=MAX_MODEL_FIELDS,
                    depth_limit=MAX_MODEL_FIELD_DEPTH,
                ),
                "source": "openapi",
                "selected": True,
            }
        )
    return models


# ---------- Postman Collection v2 ----------


def _postman_text(value: Any) -> str:
    return value if isinstance(value, str) else ("" if value is None else str(value))


def _postman_description(raw: Any) -> str:
    """Flatten a Postman description (string or content-block list) to one plain string."""
    if isinstance(raw, str):
        return raw.strip()
    if isinstance(raw, dict):
        content = raw.get("content")
        return content.strip() if isinstance(content, str) else ""
    if isinstance(raw, list):
        parts = []
        for block in raw:
            if isinstance(block, dict) and isinstance(block.get("text"), str) and block["text"].strip():
                parts.append(block["text"].strip())
        return "\n".join(parts)
    return ""


def _looks_like_postman(doc: Any) -> bool:
    """Postman collections carry ``info`` + ``item``; the OpenAPI keys must be absent.

    OpenAPI documents also have an ``info`` object, so the ``item``/``paths`` distinction is
    what actually tells the two formats apart.
    """
    if not isinstance(doc, dict) or not isinstance(doc.get("item"), list) or not isinstance(doc.get("info"), dict):
        return False
    return not any(key in doc for key in ("openapi", "swagger", "paths"))


def _split_postman_url(text: str) -> tuple[str, list[tuple[str, str, bool, str]]]:
    """Path and query rows of a raw Postman URL string (WHTEST-1685/1686).

    Without a scheme the first segment is an authority when it looks like a host
    (``api.example.com/users``) — urlsplit would otherwise swallow the domain into the path;
    a bare relative path just gains its leading slash. Version-like first segments
    (``v1.2/users``) are paths, not hosts.
    """
    raw = text.strip()
    if raw and not _URL_TOKEN_RE.match(raw):
        if _looks_like_authority(raw.split("/", 1)[0]):
            raw = "//" + raw
    parts = urlsplit(raw)
    path = parts.path or "/"
    if not path.startswith("/"):
        path = "/" + path
    rows = [
        (key[:200], value[:2000], False, "")
        for key, value in parse_qsl(parts.query, keep_blank_values=True)
    ]
    return path, rows


def _postman_url_parts(url: Any) -> tuple[str, list[tuple[str, str, bool, str]], dict[str, str]]:
    """Return ``(path, query rows, path-variable descriptions)`` of a Postman URL.

    ``url`` is either a raw string (query included) or the structured v2 object whose
    ``path``/``query``/``variable`` carry the same information plus descriptions. A structured
    object without path segments falls back to its ``raw`` string — real collections often
    carry only ``raw`` (WHTEST-1685); the raw query fills in when the query list is absent.
    """
    if isinstance(url, str):
        path, rows = _split_postman_url(url)
        return path, rows, {}
    if not isinstance(url, dict):
        return "/", [], {}
    segments = [_postman_text(seg).strip() for seg in url.get("path") or []]
    segments = [seg for seg in segments if seg]
    raw = _postman_text(url.get("raw")).strip()
    rows: list[tuple[str, str, bool, str]] = []
    for entry in url.get("query") or []:
        if not isinstance(entry, dict):
            continue
        key = _postman_text(entry.get("key")).strip()
        if not key:
            continue
        rows.append(
            (
                key[:200],
                _postman_text(entry.get("value"))[:2000],
                bool(entry.get("disabled")),
                _postman_description(entry.get("description"))[:2000],
            )
        )
    variables: dict[str, str] = {}
    for entry in url.get("variable") or []:
        if not isinstance(entry, dict):
            continue
        name = _postman_text(entry.get("id") or entry.get("key")).strip()
        if name:
            variables[name] = _postman_description(entry.get("description"))[:500]
    if segments:
        if not rows and raw:
            path, raw_rows = _split_postman_url(raw)
            rows = raw_rows
        else:
            path = "/" + "/".join(segments)
        return path[:2000], rows, variables
    if raw:
        path, raw_rows = _split_postman_url(raw)
        return path, rows or raw_rows, variables
    return "/", rows, variables


def _postman_normalize_path(path: str) -> tuple[str, list[str]]:
    """``:id`` path segments become ``{id}`` (the plugin's placeholder form); names returned."""
    segments = path.split("/")
    names: list[str] = []
    out: list[str] = []
    for segment in segments:
        if segment.startswith(":") and len(segment) > 1:
            name = segment[1:]
            out.append("{" + name + "}")
            names.append(name)
        else:
            out.append(segment)
    return "/".join(out), names


def _postman_body(request: dict[str, Any]) -> tuple[str, str | None, list[dict[str, Any]]]:
    """One Postman body mode → ``(media type, example text, documented fields)``.

    ``raw`` defers to the request's Content-Type header, so its media type here is only the
    fallback derived from the editor language. ``formdata`` becomes a multipart body: text
    entries carry their values, file entries become file placeholders the tester picks a local
    file for in the editor (``disabled`` entries stay in the body marked disabled).
    """
    body = request.get("body")
    if not isinstance(body, dict):
        return "", None, []
    mode = str(body.get("mode") or "").strip().lower()
    if mode == "raw":
        text = body.get("raw")
        if isinstance(text, (dict, list)):
            text = json.dumps(text, ensure_ascii=False, indent=2)
        example = _postman_text(text)[:MAX_BODY_EXAMPLE_CHARS] or None
        language = ""
        options = body.get("options")
        if isinstance(options, dict) and isinstance(options.get("raw"), dict):
            language = str(options["raw"].get("language") or "").strip().lower()
        return _POSTMAN_LANG_MEDIA.get(language, "text/plain"), example, []
    if mode == "urlencoded":
        fields: list[dict[str, Any]] = []
        pairs: list[tuple[str, str]] = []
        for entry in body.get("urlencoded") or []:
            if not isinstance(entry, dict) or len(fields) >= MAX_BODY_FIELDS:
                continue
            key = _postman_text(entry.get("key")).strip()
            if not key:
                continue
            fields.append(
                {
                    "name": key[:200],
                    "type": "string",
                    "required": not bool(entry.get("disabled")),
                    "description": _postman_description(entry.get("description"))[:500],
                }
            )
            if not entry.get("disabled"):
                pairs.append((key, _postman_text(entry.get("value"))))
        example = urlencode(pairs)[:MAX_BODY_EXAMPLE_CHARS] if pairs else None
        return "application/x-www-form-urlencoded", example, fields
    if mode == "formdata":
        fields: list[dict[str, Any]] = []
        parts: list[dict[str, Any]] = []
        for entry in body.get("formdata") or []:
            if not isinstance(entry, dict):
                continue
            key = _postman_text(entry.get("key")).strip()
            if not key:
                continue
            disabled = bool(entry.get("disabled"))
            kind = "file" if str(entry.get("type") or "").strip().lower() == "file" else "string"
            if len(fields) < MAX_BODY_FIELDS:
                fields.append(
                    {
                        "name": key[:200],
                        "type": kind,
                        "required": not disabled,
                        "description": _postman_description(entry.get("description"))[:500],
                    }
                )
            if len(parts) >= MAX_BODY_FIELDS:
                continue
            if kind == "file":
                src = entry.get("src")
                if isinstance(src, list):
                    src = src[0] if src else ""
                filename = _postman_text(src).replace("\\", "/").rsplit("/", 1)[-1][:200]
                part: dict[str, Any] = {"key": key[:200], "type": "file", "filename": filename}
            else:
                part = {"key": key[:200], "type": "text", "value": _postman_text(entry.get("value"))}
            if disabled:
                part["enabled"] = False
            parts.append(part)
        return (
            "multipart/form-data",
            _multipart_parts_json(parts) if parts else None,
            fields,
        )
    if mode == "graphql":
        definition = body.get("graphql")
        if isinstance(definition, dict) and isinstance(definition.get("query"), str) and definition["query"].strip():
            payload: dict[str, Any] = {"query": definition["query"]}
            if isinstance(definition.get("variables"), dict):
                payload["variables"] = definition["variables"]
            return "application/json", json.dumps(payload, ensure_ascii=False, indent=2)[:MAX_BODY_EXAMPLE_CHARS], []
        return "application/json", None, []
    return "", None, []


def parse_postman(doc: dict[str, Any]) -> list[dict[str, Any]]:
    """One item per Postman request; folder names join into ``/``-separated module paths.

    Collection examples (``response``), scripts and collection-level variables are not
    carried over — the plugin stores one request definition per API.
    """
    items: list[dict[str, Any]] = []

    def walk(nodes: Any, module: str) -> None:
        if not isinstance(nodes, list) or len(items) >= MAX_POSTMAN_WALK_ITEMS:
            return
        for node in nodes:
            # A malformed entry must not cut off the rest of the list (WHTEST-1688): skip it
            # and keep walking; only the hard walk cap ends the traversal.
            if len(items) >= MAX_POSTMAN_WALK_ITEMS:
                return
            if not isinstance(node, dict):
                continue
            name = str(node.get("name") or "").strip()[:100]
            request = node.get("request")
            if isinstance(request, (dict, str)):
                items.append(_postman_item(name, request, module))
            children = node.get("item")
            if isinstance(children, list):
                walk(children, (f"{module}/{name}" if module else name)[:100])

    walk(doc.get("item"), "")
    return items


def _postman_item(name: str, request: Any, module: str) -> dict[str, Any]:
    if isinstance(request, str):
        url_obj: Any = request
        method = "GET"
        header_rows: list[Any] = []
        body_request: dict[str, Any] = {}
        description = ""
    else:
        url_obj = request.get("url")
        method = str(request.get("method") or "GET").strip().upper() or "GET"
        header_rows = [row for row in request.get("header") or [] if isinstance(row, dict)]
        body_request = request
        description = _postman_description(request.get("description"))[:MAX_DESCRIPTION_CHARS]
    raw_path, query_rows, path_desc = _postman_url_parts(url_obj)
    path, path_names = _postman_normalize_path(raw_path)
    media_type, example, body_fields = _postman_body(body_request)
    # A body mode the plugin cannot represent (``file``…) leaves no trace at all: its
    # Content-Type header stays an ordinary header instead of being consumed for nothing.
    has_body = isinstance(body_request.get("body"), dict) and (
        bool(media_type) or example is not None or bool(body_fields)
    )
    content_type = ""
    params: list[dict[str, Any]] = []

    def add_param(row: dict[str, Any]) -> None:
        if len(params) < MAX_BODY_FIELDS * 2:
            params.append(row)

    for key, value, disabled, desc in query_rows:
        add_param({"name": key, "in": "query", "required": not disabled, "example": value, "description": desc})
    for header in header_rows:
        key = _postman_text(header.get("key")).strip()
        if not key:
            continue
        if key.lower() == "content-type" and has_body:
            # With a body the body section owns Content-Type; without one it is just a header.
            if not content_type:
                content_type = _postman_text(header.get("value")).split(";", 1)[0].strip()
            continue
        add_param(
            {
                "name": key[:200],
                "in": "header",
                "required": not bool(header.get("disabled")),
                "example": _postman_text(header.get("value"))[:2000],
                "description": _postman_description(header.get("description"))[:500],
            }
        )
    for segment_name in path_names:
        add_param(
            {
                "name": segment_name[:200],
                "in": "path",
                "required": True,
                "example": "",
                "description": path_desc.get(segment_name, ""),
            }
        )
    if has_body and media_type == "text/plain":
        # raw: a Content-Type header says more about the payload than the editor language.
        media_type = content_type or media_type
    return {
        "name": (name or f"{method} {path}")[:200],
        "method": method,
        "path": path,
        "summary": "",
        "description": description,
        "params": params,
        "bodyExample": example,
        "bodyFields": body_fields,
        "contentType": media_type or None,
        "module": module,
        "source": "postman",
        "selected": True,
    }


# ---------- entry point ----------


def _load_structured(text: str) -> Any:
    stripped = text.lstrip()
    if stripped[:1] in ("{", "["):
        try:
            return json.loads(text)
        except (ValueError, RecursionError) as exc:
            raise StoreError("parse_failed", "JSON 解析失败，请检查文件格式。") from exc
    try:
        import yaml
    except ImportError as exc:
        raise StoreError(
            "unsupported_file", "当前运行环境没有安装 PyYAML，无法解析 YAML 文件，请改用 JSON。"
        ) from exc
    try:
        # libyaml's C loader when the wheel ships it: a 20 MB document must not outlive the call.
        return yaml.load(text, Loader=getattr(yaml, "CSafeLoader", yaml.SafeLoader))
    except RecursionError as exc:
        raise StoreError("parse_failed", "YAML 嵌套层级过深。") from exc
    except yaml.YAMLError as exc:
        raise StoreError("parse_failed", "YAML 解析失败，请检查文件格式。") from exc


def parse_bytes(
    name: str,
    raw: bytes,
    *,
    existing: set[tuple[str, str]] | None = None,
    existing_models: set[str] | None = None,
    source_ref_prefix: str = "upload",
) -> dict[str, Any]:
    """Parse an already decoded document (file upload and URL import share this path).

    ``existing`` holds the ``(METHOD, path)`` pairs the target version already has: those items
    come back with ``duplicate: true`` and ``selected: false`` (a suggestion, the page may re-check).
    ``existing_models`` does the same for data model names.
    """
    if len(raw) > MAX_FILE_BYTES:
        raise StoreError("file_too_large", "文件不能超过 20 MB。")
    text = _decode_text(raw)
    if text.lstrip()[:1] not in ("{", "[") and len(raw) > MAX_YAML_FILE_BYTES:
        raise StoreError(
            "file_too_large",
            "YAML / cURL 导入文件不能超过 5 MB（JSON 可到 20 MB）：更大的文档请转成 JSON 或拆分后导入。",
        )
    models: list[dict[str, Any]] = []
    if _CURL_LINE_RE.search(text):
        items = parse_curl(text)
    else:
        doc = _load_structured(text)
        if _looks_like_postman(doc):
            items = parse_postman(doc)
        else:
            items = parse_openapi(doc)
            models = parse_openapi_models(doc)
    # 纯 schema 文档（只有数据模型、没有接口）也放行：接口为空但模型非空时照常出预览（WHTEST-1837）。
    if not items and not models:
        raise StoreError("parse_failed", "文件里没有可导入的接口。")
    for item in items:
        if existing and (str(item["method"]).upper(), str(item["path"])) in existing:
            item["duplicate"] = True
            item["selected"] = False
    for model in models:
        if existing_models and str(model["name"]) in existing_models:
            model["duplicate"] = True
            model["selected"] = False
    warnings: list[str] = []
    if len(items) > MAX_PREVIEW_ITEMS:
        warnings.append(
            f"文件包含 {len(items)} 个接口，本次只处理前 {MAX_PREVIEW_ITEMS} 个。"
        )
        items = items[:MAX_PREVIEW_ITEMS]
    if len(models) > MAX_IMPORT_MODELS:
        warnings.append(
            f"文件包含 {len(models)} 个数据模型，本次只处理前 {MAX_IMPORT_MODELS} 个。"
        )
        models = models[:MAX_IMPORT_MODELS]
    # The whole preview travels in one RPC frame (1 MiB): hand out what fits and say so.
    kept: list[dict[str, Any]] = []
    used = 0
    for item in items:
        size = len(json.dumps(item, ensure_ascii=False).encode("utf-8"))
        if kept and used + size > MAX_PREVIEW_BYTES:
            break
        kept.append(item)
        used += size
    if len(kept) < len(items):
        warnings.append(
            f"接口定义较多，本次只预览前 {len(kept)} 个（共 {len(items)} 个）；其余请拆分文件后分批导入。"
        )
    kept_models: list[dict[str, Any]] = []
    model_used = 0
    for model in models:
        size = len(json.dumps(model, ensure_ascii=False).encode("utf-8"))
        # 预算对第一条同样生效：超大单模型整条放下会挤掉接口预览行（WHTEST-1865），放不下就不带。
        if model_used + size > MAX_MODELS_PREVIEW_BYTES:
            break
        if used + model_used + size > MAX_PREVIEW_TOTAL_BYTES:
            break
        kept_models.append(model)
        model_used += size
    if len(kept_models) < len(models):
        warnings.append(
            f"数据模型较多，本次只预览前 {len(kept_models)} 个（共 {len(models)} 个）；其余请拆分文件后分批导入。"
        )
    return {
        "sourceName": str(name or "").strip() or "import",
        # An opaque fingerprint of the upload / download; the page hands it back to
        # apis/apply-import (the prefix says where it came from, never the URL itself).
        "sourceRef": f"{source_ref_prefix}-{hashlib.sha256(raw).hexdigest()[:16]}",
        "items": kept,
        "models": kept_models,
        "itemsTruncated": len(kept) < len(items),
        # The same markers every degraded reply carries (see worker._fit_frame).
        "truncated": len(kept) < len(items),
        "returned": len(kept),
        "itemsTotal": len(items),
        "warnings": warnings,
    }


def parse_import(
    name: str,
    content_base64: Any,
    *,
    existing: set[tuple[str, str]] | None = None,
    existing_models: set[str] | None = None,
) -> dict[str, Any]:
    """``apis/import-preview``: parse an uploaded file into selectable API items (nothing stored)."""
    return parse_bytes(
        name, decode_upload(name, content_base64), existing=existing, existing_models=existing_models
    )


def _document_name(url: str) -> str:
    """The file name a downloaded document is called by: its last path segment, else the host."""
    parts = urlsplit(url)
    name = parts.path.rstrip("/").rsplit("/", 1)[-1].strip()
    return name[:200] or (parts.hostname or "import")


def parse_fetched(
    url: str,
    raw: bytes,
    *,
    existing: set[tuple[str, str]] | None = None,
    existing_models: set[str] | None = None,
) -> dict[str, Any]:
    """``apis/import-preview-url``: parse a document already downloaded from ``url``."""
    return parse_bytes(
        _document_name(url), raw, existing=existing, existing_models=existing_models, source_ref_prefix="url"
    )
