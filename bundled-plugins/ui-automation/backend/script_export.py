"""Exporters for WHartTest UI Automation:
- Runnable Playwright Python (``pytest``) script preview & ``.zip`` bundle (never leaks raw secrets)
- UTF-8 BOM CSV of UI cases (with spreadsheet formula-injection neutralization)
- Self-contained HTML execution report (inline CSS, zero external assets/scripts): every screenshot
  is a ``wht-shot:`` placeholder resolved by the T2 page (originals or size-adaptive thumbnails)
"""

from __future__ import annotations

import csv
import html
import io
import re
import zipfile
from collections.abc import Callable
from typing import Any
from urllib.parse import quote, quote_plus

from browser_engine import resolve_locator_chain
from redact import MASK, is_sensitive_name

MAX_REPORT_BYTES = 580 * 1024
_TEMPLATE_RE = re.compile(r"\{\{\s*([A-Za-z_][A-Za-z0-9_.-]{0,63})\s*\}\}")
# How the exported script reproduces a matched form of a secret at run time: the raw value
# needs nothing, a URL-encoded form names the urllib.parse function that produced it.
_RUNTIME_ENCODERS = {"quote": "quote({value}, safe='')", "quote_plus": "quote_plus({value})"}


# ---------- Playwright Python pytest script generator ----------


def _slug(text: str, fallback: str = "case") -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9]+", "_", str(text or "")).strip("_").lower()
    if not cleaned:
        return fallback
    if cleaned[0].isdigit():
        cleaned = f"t_{cleaned}"
    return cleaned[:48]


def _classify_variables(environment: dict[str, Any] | None) -> tuple[set[str], dict[str, str], dict[str, str]]:
    """Split environment variables into secret keys, secret values and plain variables.

    ``secret_values`` maps each known secret value to the env key holding it. When several
    keys share one value the shortest key wins (alphabetically first among equals), so the
    generated ``{{KEY}}`` references stay compact and deterministic. Values are only used to
    *detect* manually typed credentials in step text — they are never emitted into the
    exported script (WHTEST-959). A "plain" variable whose value contains a known secret
    (raw or URL-encoded, WHTEST-1202) is promoted to a secret key as well.
    """
    variables = [v for v in (environment or {}).get("variables") or [] if isinstance(v, dict)]
    secret_keys: set[str] = set()
    secret_values: dict[str, str] = {}
    plain_vars: dict[str, str] = {}
    # Alphabetical keeps the DEFAULT_VARS output stable; which key holds a duplicated value is
    # decided by key length below (WHTEST-1163).
    for var in sorted(variables, key=lambda v: str(v.get("key") or "")):
        key = str(var.get("key") or "").strip()
        if not key:
            continue
        value = str(var.get("value") or "")
        if var.get("secret") or is_sensitive_name(key):
            secret_keys.add(key)
            # MASK placeholders (masked environments) and 1-char values are not sweepable.
            if len(value) >= 2 and value != MASK:
                holder = secret_values.get(value)
                if holder is None or len(key) < len(holder):
                    secret_values[value] = key
        else:
            plain_vars[key] = value
    # Same detection standard as the step-text side: the URL-encoded forms of a secret must
    # promote a plain variable too, or the encoded credential lands verbatim in DEFAULT_VARS
    # (WHTEST-1202 — URL encoding is reversible, so it is the credential itself).
    variant_forms = _secret_variant_map(secret_values)
    for key in list(plain_vars):
        if any(form in plain_vars[key] for form in variant_forms):
            secret_keys.add(key)
            del plain_vars[key]
    return secret_keys, secret_values, plain_vars


def _secret_variant_map(secret_values: dict[str, str]) -> dict[str, str]:
    """Map every literal form a known secret can take in step text back to its raw value.

    Mirrors `redact.sweep_secrets`: `quote` / `quote_plus` forms of a credential must be
    caught too, otherwise encoded secrets (`p%40ss`, `%20`, ...) survive into the exported
    file (WHTEST-1145). Longest secrets first so a variant of a shorter secret never shadows a
    longer one; the first mapping for a form wins, keeping the result deterministic.
    """
    variants: dict[str, str] = {}
    for value in sorted(secret_values, key=len, reverse=True):
        for form in (value, quote(value, safe=""), quote_plus(value)):
            if form:
                variants.setdefault(form, value)
    return variants


def _variant_encoding(form: str, raw: str) -> str:
    """The `_RUNTIME_ENCODERS` key that turns `raw` back into the matched `form`.

    `""` for the raw value itself: a secret without characters to encode has identical raw
    and encoded forms, and the raw form is registered first.
    """
    if form == raw:
        return ""
    if form == quote(raw, safe=""):
        return "quote"
    return "quote_plus"


def _rewrite_segments(raw: str, secret_values: dict[str, str]) -> list[tuple[str, str, str]]:
    """Split `raw` into `(kind, text, encoding)` segments.

    `kind` is `lit` for literal text, `var` for a `{{var}}` token the author wrote (left
    untouched: a secret value that happens to be a substring of a variable name must not
    corrupt the token) and `secret` for a known secret value replaced by its environment key,
    with `encoding` naming the URL-encoding form it was matched in. Longest values first so a
    shorter secret cannot partially break a longer one — same order as `sweep_secrets`, whose
    encoded variants are covered too (WHTEST-1145).
    """
    segments: list[tuple[str, str, str]] = []
    variant_map = _secret_variant_map(secret_values)
    pattern = (
        re.compile("|".join(re.escape(form) for form in sorted(variant_map, key=len, reverse=True)))
        if variant_map
        else None
    )

    def _literal(text: str) -> None:
        if not text:
            return
        if pattern is None:
            segments.append(("lit", text, ""))
            return
        pos = 0
        # Single pass over the original text: inserted placeholders are never re-scanned, so a
        # secret value that is a substring of another secret's key cannot corrupt it.
        for match in pattern.finditer(text):
            if match.start() > pos:
                segments.append(("lit", text[pos : match.start()], ""))
            form = match.group(0)
            raw_value = variant_map[form]
            segments.append(("secret", secret_values[raw_value], _variant_encoding(form, raw_value)))
            pos = match.end()
        if pos < len(text):
            segments.append(("lit", text[pos:], ""))

    pos = 0
    for match in _TEMPLATE_RE.finditer(raw):
        _literal(raw[pos : match.start()])
        segments.append(("var", match.group(1), ""))
        pos = match.end()
    _literal(raw[pos:])
    return segments


def _has_secret_hit(text: str, secret_values: dict[str, str]) -> bool:
    if not text:
        return False
    return any(form in text for form in _secret_variant_map(secret_values))


def _mask_known_secrets(text: str, secret_values: dict[str, str]) -> str:
    """Mask secret occurrences in display-only text (titles, comments, file names).

    Covers the URL-encoded variants too (WHTEST-1145), matching `sweep_secrets`.
    """
    if not text or not secret_values:
        return str(text or "")
    variants = _secret_variant_map(secret_values)
    pattern = re.compile("|".join(re.escape(v) for v in sorted(variants, key=len, reverse=True)))
    return pattern.sub(MASK, str(text))


def _is_plain_literal(text: str, secret_values: dict[str, str]) -> bool:
    """True when `text` can be emitted as a plain string literal: no template, no credential."""
    return "{{" not in text and not _has_secret_hit(text, secret_values)


def _py_expr_for_template(
    raw: str,
    secret_values: dict[str, str],
    rewritten_keys: set[str],
    encoded_keys: set[str],
) -> str:
    """Emit a safe Python expression rendering `{{var}}` from `ctx` / `os.environ`.

    Manually typed credentials (plain text matching a known environment secret value, raw or
    URL-encoded) are rewritten to the same environment-variable reads as `{{var}}` references,
    so they can never be embedded verbatim into the exported file (WHTEST-959). A URL-encoded
    match is re-encoded with the function that produced it, so the text the browser sees at run
    time is byte-for-byte the one the author wrote — a raw read would turn `p%40ss%20word%21`
    into a bare space and `s3cret%26admin%3D1` into an extra query parameter (WHTEST-1177).
    """
    segments = _rewrite_segments(raw, secret_values)
    rewritten_keys.update(key for kind, key, _encoding in segments if kind == "secret")
    if not any(kind == "secret" and encoding for kind, _key, encoding in segments):
        # No encoded form involved: one template (or a bare env read) keeps the script readable.
        rewritten = "".join(text if kind == "lit" else "{{" + text + "}}" for kind, text, _e in segments)
        matches = list(_TEMPLATE_RE.finditer(rewritten))
        if len(matches) == 1 and matches[0].span() == (0, len(rewritten)):
            return f"_var(ctx, {matches[0].group(1)!r})"
        if not matches:
            return repr(rewritten)
        return f"_render({rewritten!r}, ctx)"
    encoded_keys.update(key for kind, key, encoding in segments if kind == "secret" and encoding)
    parts: list[str] = []
    for kind, text, encoding in segments:
        if kind == "lit":
            parts.append(repr(text))
        elif encoding:
            parts.append(_RUNTIME_ENCODERS[encoding].format(value=f"_var(ctx, {text!r})"))
        else:
            parts.append(f"_var(ctx, {text!r})")
    return " + ".join(parts)


def _base_url_default_expr(
    base_url: str,
    secret_values: dict[str, str],
    rewritten_keys: set[str],
    encoded_keys: set[str],
) -> str:
    """The inline default of ``BASE_URL``, every credential form swapped for an env read.

    Module scope runs before ``ctx``/``_var`` exist, so secret segments read ``os.environ``
    directly — for secret keys that is the same value ``_init_ctx`` puts into ``ctx``; an
    encoded match is re-encoded with the function that produced it, never emitted verbatim
    (WHTEST-1202). ``{{var}}`` tokens keep the legacy literal rendering of the default.
    """
    if _is_plain_literal(base_url, secret_values):
        return repr(base_url)
    parts: list[str] = []
    for kind, text, encoding in _rewrite_segments(base_url, secret_values):
        if kind == "secret":
            read = f"os.environ.get({text!r}, '')"
            parts.append(_RUNTIME_ENCODERS[encoding].format(value=read) if encoding else read)
            rewritten_keys.add(text)
            if encoding:
                encoded_keys.add(text)
        else:
            parts.append(repr(text if kind == "lit" else "{{" + text + "}}"))
    return " + ".join(parts)


def _locator_code(
    loc: dict[str, str],
    secret_values: dict[str, str],
    rewritten_keys: set[str],
    encoded_keys: set[str],
) -> str:
    strategy = str(loc.get("strategy") or "css").lower()
    val = str(loc.get("value") or "")
    expr = _py_expr_for_template(val, secret_values, rewritten_keys, encoded_keys)
    if strategy == "testid":
        return f"page.get_by_test_id({expr})"
    if strategy == "text":
        return f"page.get_by_text({expr})"
    if strategy == "label":
        return f"page.get_by_label({expr})"
    if strategy == "placeholder":
        return f"page.get_by_placeholder({expr})"
    if strategy == "role":
        r_name, _, acc = val.partition(":")
        role = r_name.strip()
        # The role is free text in the editor (normally an enum such as button / link): a
        # credential typed in front of the colon is rewritten like the accessible name after
        # it, never emitted as a string literal (WHTEST-1156).
        role_expr = (
            repr(role)
            if _is_plain_literal(role, secret_values)
            else _py_expr_for_template(role, secret_values, rewritten_keys, encoded_keys)
        )
        if not acc.strip():
            return f"page.get_by_role({role_expr})"
        acc = acc.strip()
        acc_expr = (
            repr(acc)
            if _is_plain_literal(acc, secret_values)
            else _py_expr_for_template(acc, secret_values, rewritten_keys, encoded_keys)
        )
        return f"page.get_by_role({role_expr}, name={acc_expr})"
    if strategy == "xpath":
        if _is_plain_literal(val, secret_values):
            pref = val if val.startswith("xpath=") else f"xpath={val}"
            return f"page.locator({pref!r})"
        return f"page.locator('xpath=' + {expr})"
    return f"page.locator({expr})"


def _pom_ref(step: dict[str, Any]) -> str:
    """The pageId:elementId reference a legacy POM step points at (display only)."""
    page_id = str(step.get("pageId") or "").strip()
    el_id = str(step.get("elementId") or "").strip()
    return f"{page_id}:{el_id}"


def _references_missing_element(
    step: dict[str, Any], element_map: dict[str, dict[str, Any]]
) -> bool:
    """True for a step that only resolves through a now-missing element-library entry.

    元素库已下线（t-1094）：存量用例的 pageId+elementId 在映射表里查不到、又没有内联定位器
    时，导出无法给出可执行定位器——这类步骤必须显式报错而不是静默变成注释。
    """
    page_id = str(step.get("pageId") or "").strip()
    el_id = str(step.get("elementId") or "").strip()
    if not page_id or not el_id:
        return False
    if element_map.get(f"{page_id}:{el_id}"):
        return False
    inline = step.get("locator")
    return not (isinstance(inline, dict) and str(inline.get("value") or "").strip())


def pom_export_warnings(
    cases: list[dict[str, Any]], element_map: dict[str, dict[str, Any]]
) -> list[dict[str, Any]]:
    """List the steps an export degrades because their element-library entries are gone.

    返回给调用方（preview / zip 响应的 warnings）让前端能明示「导出的脚本少了哪些步骤」；
    脚本本体里对应步骤会生成显式失败的 AssertionError（见 _emit_step_lines），绝不静默跳过。
    """
    warnings: list[dict[str, Any]] = []
    for case in cases:
        if not isinstance(case, dict):
            continue
        for step in case.get("steps") or []:
            if not isinstance(step, dict):
                continue
            if resolve_locator_chain(step, element_map)[0]:
                continue
            if not _references_missing_element(step, element_map):
                continue
            warnings.append(
                {
                    "caseCode": str(case.get("code") or ""),
                    "caseName": str(case.get("name") or ""),
                    "stepNo": step.get("no", ""),
                    "stepName": str(step.get("name") or ""),
                    "elementRef": _pom_ref(step),
                }
            )
            if len(warnings) >= 50:
                return warnings
    return warnings


_UPLOAD_UNSAFE_RE = re.compile(r'[\\/:*?"<>|\x00-\x1f\x7f]+')
_UPLOAD_ID_UNSAFE_RE = re.compile(r"[^A-Za-z0-9._-]+")


def collect_upload_files(cases: list[dict[str, Any]]) -> list[dict[str, str]]:
    """Unique upload-step file references in first-seen order (fileId → original fileName)."""
    seen: set[str] = set()
    refs: list[dict[str, str]] = []
    for case in cases:
        if not isinstance(case, dict):
            continue
        for step in case.get("steps") or []:
            if not isinstance(step, dict) or str(step.get("action") or "").strip() != "upload":
                continue
            file_id = str(step.get("fileId") or "").strip()
            if not file_id or file_id in seen:
                continue
            seen.add(file_id)
            refs.append(
                {
                    "fileId": file_id,
                    "fileName": str(step.get("fileName") or "file").strip() or "file",
                }
            )
    return refs


def _bundle_file_path(file_id: str, file_name: str) -> str:
    """Zip-relative path for one upload file (safe on Windows / Linux, unique per fileId)."""
    safe_id = _UPLOAD_ID_UNSAFE_RE.sub("_", str(file_id or "")).strip("._")[:80] or "file"
    base = str(file_name or "file").replace("\\", "/").rsplit("/", 1)[-1]
    cleaned = _UPLOAD_UNSAFE_RE.sub("_", base).strip(" ._")[:120] or "file"
    return f"files/{safe_id}-{cleaned}"


def upload_bundle_paths(cases: list[dict[str, Any]]) -> dict[str, str]:
    """fileId → zip-relative bundled path (deterministic across preview and zip export)."""
    paths: dict[str, str] = {}
    used: set[str] = set()
    for ref in collect_upload_files(cases):
        file_id = ref["fileId"]
        base = _bundle_file_path(file_id, ref["fileName"])
        candidate = base
        seq = 2
        while candidate.lower() in used:
            candidate = f"{base}-{seq}"
            seq += 1
        used.add(candidate.lower())
        paths[file_id] = candidate
    return paths


def upload_export_warnings(
    cases: list[dict[str, Any]], available_upload_ids: set[str]
) -> list[dict[str, Any]]:
    """Upload steps whose referenced base file is missing (exported script fails loudly)."""
    warnings: list[dict[str, Any]] = []
    for case in cases:
        if not isinstance(case, dict):
            continue
        for step in case.get("steps") or []:
            if not isinstance(step, dict) or str(step.get("action") or "").strip() != "upload":
                continue
            file_id = str(step.get("fileId") or "").strip()
            if file_id and file_id in available_upload_ids:
                continue
            warnings.append(
                {
                    "caseCode": str(case.get("code") or ""),
                    "caseName": str(case.get("name") or ""),
                    "stepNo": step.get("no", ""),
                    "stepName": str(step.get("name") or ""),
                    "fileId": file_id,
                    "fileName": str(step.get("fileName") or ""),
                }
            )
            if len(warnings) >= 50:
                return warnings
    return warnings


def _emit_step_lines(
    step: dict[str, Any],
    element_map: dict[str, dict[str, Any]],
    secret_values: dict[str, str],
    rewritten_keys: set[str],
    encoded_keys: set[str],
    upload_paths: dict[str, str] | None = None,
    available_upload_ids: set[str] | None = None,
) -> list[str]:
    lines: list[str] = []
    no = step.get("no", "")
    title = _mask_known_secrets(step.get("name") or step.get("action"), secret_values)
    lines.append(f"    # Step {no}: {title}")
    if step.get("disabled"):
        lines.append("    # (disabled step skipped)")
        return lines

    action = str(step.get("action") or "")
    chain, _label = resolve_locator_chain(step, element_map)
    val_expr = _py_expr_for_template(
        str(step.get("value") or ""), secret_values, rewritten_keys, encoded_keys
    )
    exp_expr = _py_expr_for_template(
        str(step.get("expected") or ""), secret_values, rewritten_keys, encoded_keys
    )
    loc_expr = (
        _locator_code(chain[0], secret_values, rewritten_keys, encoded_keys) + ".first" if chain else None
    )

    if action == "goto":
        lines.append(f"    page.goto(_join_url(BASE_URL, {val_expr}), wait_until='domcontentloaded')")
    elif action == "click" and loc_expr:
        lines.append(f"    {loc_expr}.click()")
    elif action == "dblclick" and loc_expr:
        lines.append(f"    {loc_expr}.dblclick()")
    elif action == "fill" and loc_expr:
        lines.append(f"    {loc_expr}.fill({val_expr})")
    elif action == "type" and loc_expr:
        lines.append(f"    {loc_expr}.press_sequentially({val_expr})")
    elif action == "clear" and loc_expr:
        lines.append(f"    {loc_expr}.clear()")
    elif action == "upload":
        file_id = str(step.get("fileId") or "").strip()
        rel_path = (upload_paths or {}).get(file_id)
        if not loc_expr:
            lines.append(
                f"    raise AssertionError('步骤 {no} 为上传步骤但缺少文件输入框定位器，请在用例编辑器中补齐定位器后重新导出。')"
            )
        elif not file_id or not rel_path:
            lines.append(
                f"    raise AssertionError('步骤 {no} 为上传步骤但缺少已保存的文件引用，请在用例编辑器中重新选择文件后导出。')"
            )
        elif available_upload_ids is not None and file_id not in available_upload_ids:
            lines.append(
                f"    raise AssertionError('步骤 {no} 引用的上传文件（{file_id}）不存在或已被删除，请重新上传后导出。')"
            )
        else:
            lines.append(f"    {loc_expr}.set_input_files(os.path.join(_SCRIPT_DIR, {rel_path!r}))")
    elif action == "press":
        if loc_expr:
            lines.append(f"    {loc_expr}.press({val_expr} or 'Enter')")
        else:
            lines.append(f"    page.keyboard.press({val_expr} or 'Enter')")
    elif action == "select" and loc_expr:
        lines.append(f"    {loc_expr}.select_option({val_expr})")
    elif action == "check" and loc_expr:
        lines.append(f"    {loc_expr}.check()")
    elif action == "uncheck" and loc_expr:
        lines.append(f"    {loc_expr}.uncheck()")
    elif action == "hover" and loc_expr:
        lines.append(f"    {loc_expr}.hover()")
    elif action == "scroll":
        if loc_expr:
            lines.append(f"    {loc_expr}.scroll_into_view_if_needed()")
        else:
            lines.append("    page.mouse.wheel(0, 500)")
    elif action == "wait":
        if loc_expr:
            st = step.get("value") if step.get("value") in ("visible", "hidden", "attached", "detached") else "visible"
            lines.append(f"    {loc_expr}.wait_for(state={st!r})")
        else:
            ms = int(step["value"]) if str(step.get("value") or "").isdigit() else 1000
            lines.append(f"    page.wait_for_timeout({ms})")
    elif action == "screenshot":
        lines.append(f"    page.screenshot(path='step_{no}.jpg', type='jpeg', quality=75)")
    elif action == "extract":
        src = str(step.get("extractSource") or "text")
        var_name = str(step.get("extractVar") or "val")
        if src == "url":
            lines.append(f"    ctx[{var_name!r}] = page.url")
        elif src == "title":
            lines.append(f"    ctx[{var_name!r}] = page.title()")
        elif src == "count" and chain:
            lines.append(
                f"    ctx[{var_name!r}] = str("
                f"{_locator_code(chain[0], secret_values, rewritten_keys, encoded_keys)}.count())"
            )
        elif src == "value" and loc_expr:
            lines.append(f"    ctx[{var_name!r}] = {loc_expr}.input_value()")
        elif src == "attr" and loc_expr:
            attr_expr = _py_expr_for_template(
                str(step.get("attrName") or "href"), secret_values, rewritten_keys, encoded_keys
            )
            lines.append(f"    ctx[{var_name!r}] = {loc_expr}.get_attribute({attr_expr}) or ''")
        elif loc_expr:
            lines.append(f"    ctx[{var_name!r}] = {loc_expr}.inner_text().strip()")
    elif action == "assert":
        atype = str(step.get("assertType") or "visible")
        if atype == "urlContains":
            lines.append(f"    assert {exp_expr} in page.url")
        elif atype == "urlEquals":
            lines.append(f"    assert page.url == {exp_expr}")
        elif atype == "titleContains":
            lines.append(f"    assert {exp_expr} in page.title()")
        elif atype == "visible" and loc_expr:
            lines.append(f"    expect({loc_expr}).to_be_visible()")
        elif atype == "hidden" and loc_expr:
            lines.append(f"    expect({loc_expr}).to_be_hidden()")
        elif atype == "enabled" and loc_expr:
            lines.append(f"    expect({loc_expr}).to_be_enabled()")
        elif atype == "disabled" and loc_expr:
            lines.append(f"    expect({loc_expr}).to_be_disabled()")
        elif atype == "checked" and loc_expr:
            lines.append(f"    expect({loc_expr}).to_be_checked()")
        elif atype == "textContains" and loc_expr:
            lines.append(f"    expect({loc_expr}).to_contain_text({exp_expr})")
        elif atype == "textEquals" and loc_expr:
            lines.append(f"    expect({loc_expr}).to_have_text({exp_expr})")
        elif atype == "valueEquals" and loc_expr:
            lines.append(f"    expect({loc_expr}).to_have_value({exp_expr})")
        elif atype == "attrEquals" and loc_expr:
            attr_expr = _py_expr_for_template(
                str(step.get("attrName") or "value"), secret_values, rewritten_keys, encoded_keys
            )
            lines.append(f"    expect({loc_expr}).to_have_attribute({attr_expr}, {exp_expr})")
        elif atype == "countEquals" and chain:
            cnt = int(step["expected"]) if str(step.get("expected") or "").isdigit() else 1
            lines.append(
                f"    expect({_locator_code(chain[0], secret_values, rewritten_keys, encoded_keys)})"
                f".to_have_count({cnt})"
            )
    elif action == "ai_hint":
        if loc_expr:
            if str(step.get("value") or ""):
                lines.append(f"    {loc_expr}.fill({val_expr})")
            else:
                lines.append(f"    {loc_expr}.click()")
        else:
            hint_text = _mask_known_secrets(step.get("name") or step.get("note") or "bind locator", secret_values)
            lines.append(f"    # TODO(ai_hint): {hint_text}")
    elif _references_missing_element(step, element_map):
        # 存量用例引用已下线的元素库（POM）条目且自身没有内联定位器：绝不静默降级成注释——
        # 那会让导出脚本悄悄少执行一步还照常断言通过。这里生成会显式失败的断言，跑导出脚本
        # 时立刻在缺失步骤上报错，提醒补齐定位器后重新导出。
        ref = _pom_ref(step)
        reason = _mask_known_secrets(
            f"步骤 {no}（{title}）引用的元素库条目 {ref} 已不存在（元素库已下线），"
            "无法生成可执行定位器：请在用例编辑器中为该步骤补齐定位器后重新导出。",
            secret_values,
        )
        lines.append(f"    raise AssertionError({reason!r})")
    else:
        lines.append(f"    # Unbound step: action={action}")

    if step.get("screenshot") and action != "screenshot":
        lines.append(f"    page.screenshot(path='step_{no}.jpg', type='jpeg', quality=75)")
    return lines


def generate_playwright_script(
    cases: list[dict[str, Any]],
    *,
    environment: dict[str, Any] | None,
    element_map: dict[str, dict[str, Any]],
    suite: dict[str, Any] | None = None,
    upload_paths: dict[str, str] | None = None,
    available_upload_ids: set[str] | None = None,
) -> tuple[str, str]:
    """Generate a standalone runnable Playwright pytest Python file. Secrets read from env vars.

    The environment may be unmasked: secret *values* are only used to detect manually typed
    credentials in step text (raw or URL-encoded) and rewrite them to environment-variable
    reads (WHTEST-959); they are never emitted into the script, the preview or the zip. An
    encoded match is re-encoded at run time with the function that produced it, so the text
    the browser sees is unchanged (WHTEST-1177).
    """
    base_url = str((environment or {}).get("baseUrl") or "")
    secret_keys, secret_values, plain_vars = _classify_variables(environment)
    rewritten_keys: set[str] = set()
    encoded_keys: set[str] = set()
    base_url_default = _base_url_default_expr(base_url, secret_values, rewritten_keys, encoded_keys)
    resolved_upload_paths = upload_paths if upload_paths is not None else upload_bundle_paths(cases)

    header_title = _mask_known_secrets(
        f"Suite {suite['code']} - {suite['name']}"
        if suite
        else (f"{cases[0]['code']} - {cases[0]['name']}" if len(cases) == 1 else f"{len(cases)} UI Cases"),
        secret_values,
    )
    filename = (
        f"test_{_slug(_mask_known_secrets(suite['code'] + '_' + suite['name'], secret_values), 'suite')}.py"
        if suite
        else (
            f"test_{_slug(_mask_known_secrets(cases[0]['code'] + '_' + cases[0]['name'], secret_values), 'ui_case')}.py"
            if len(cases) == 1
            else "test_ui_automation.py"
        )
    )

    body: list[str] = []
    used_fn_names: set[str] = set()
    for idx, case in enumerate(cases, start=1):
        case_label = _mask_known_secrets(case.get("code", "") + "_" + case.get("name", ""), secret_values)
        fn = f"test_{_slug(case_label, f'case_{idx}')}"
        if fn in used_fn_names:
            fn = f"{fn}_{idx}"
        used_fn_names.add(fn)
        body.append("")
        body.append(f"def {fn}(page: Page) -> None:")
        doc_label = _mask_known_secrets(f"{case.get('code', '')}: {case.get('name', '')}", secret_values)
        body.append(f"    \"\"\"{doc_label}\"\"\"")
        body.append("    ctx = _init_ctx()")
        steps = case.get("steps") or []
        if not steps:
            body.append("    pass")
        else:
            for step in steps:
                body.extend(
                    _emit_step_lines(
                        step,
                        element_map,
                        secret_values,
                        rewritten_keys,
                        encoded_keys,
                        upload_paths=resolved_upload_paths,
                        available_upload_ids=available_upload_ids,
                    )
                )
        body.append("")

    lines: list[str] = [
        f'"""Auto-generated by WHartTest UI Automation ({header_title})."""',
        "",
        "from __future__ import annotations",
        "",
        "import os",
        "import re",
        # Only a script that re-encodes a matched credential form needs the urllib functions.
        f"from urllib.parse import {'quote, quote_plus, ' if encoded_keys else ''}urljoin",
        "",
        "from playwright.sync_api import Page, expect",
        "",
        f"BASE_URL = os.environ.get('WHARTTEST_BASE_URL', {base_url_default})",
        "_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))",
        f"DEFAULT_VARS: dict[str, str] = {plain_vars!r}",
        f"SECRET_VAR_KEYS: tuple[str, ...] = {tuple(sorted(secret_keys))!r}",
        "",
        "_TEMPLATE_RE = re.compile(r'\\{\\{\\s*([A-Za-z_][A-Za-z0-9_.-]{0,63})\\s*\\}\\}')",
        "",
        "",
        "def _init_ctx() -> dict[str, str]:",
        "    ctx = dict(DEFAULT_VARS)",
        "    for key in SECRET_VAR_KEYS:",
        "        ctx[key] = os.environ.get(key, '')",
        "    return ctx",
        "",
        "",
        "def _var(ctx: dict[str, str], key: str) -> str:",
        "    return ctx.get(key, os.environ.get(key, ''))",
        "",
        "",
        "def _render(template: str, ctx: dict[str, str]) -> str:",
        "    return _TEMPLATE_RE.sub(lambda m: _var(ctx, m.group(1)), template)",
        "",
        "",
        "def _join_url(base: str, target: str) -> str:",
        "    if '://' in target:",
        "        return target",
        "    return urljoin(base.rstrip('/') + '/', target.lstrip('/')) if base else target",
        "",
    ]

    lines.extend(body)

    if rewritten_keys:
        keys_text = ", ".join(sorted(rewritten_keys))
        note_zh = (
            f"# 安全提示：{len(rewritten_keys)} 个手填明文凭据已改写为环境变量读取（{keys_text}）；"
            "运行前请先 export 对应变量，切勿把凭据写回脚本。"
        )
        note_en = (
            f"# SECURITY: {len(rewritten_keys)} manually typed credential value(s) were rewritten to "
            f"environment-variable reads ({keys_text}); export them before running."
        )
        notes = [note_zh, note_en]
        if encoded_keys:
            enc_text = ", ".join(sorted(encoded_keys))
            notes = [
                note_zh,
                f"# URL 编码形态的凭据（{enc_text}）在运行时按原编码形态（quote / quote_plus）还原，"
                "URL 结构保持不变。",
                note_en,
                f"# URL-encoded credentials ({enc_text}) are re-encoded with their original form "
                "(quote / quote_plus) at run time.",
            ]
        lines[1:1] = notes

    return filename, "\n".join(lines).rstrip() + "\n"


def build_script_zip(
    cases: list[dict[str, Any]],
    *,
    environment: dict[str, Any] | None,
    element_map: dict[str, dict[str, Any]],
    suite: dict[str, Any] | None = None,
    upload_contents: dict[str, bytes] | None = None,
    available_upload_ids: set[str] | None = None,
) -> tuple[str, bytes]:
    """Package generated pytest script + conftest + requirements + README into a ``.zip`` archive.

    ``upload_contents`` maps upload-step fileId → raw bytes; referenced files are bundled under
    ``files/`` next to the generated script so ``set_input_files`` can resolve them via ``__file__``.
    """
    upload_paths = upload_bundle_paths(cases)
    contents = {
        str(fid): bytes(raw)
        for fid, raw in (upload_contents or {}).items()
        if isinstance(raw, (bytes, bytearray))
    }
    available = set(available_upload_ids) if available_upload_ids is not None else set(contents)
    py_name, py_code = generate_playwright_script(
        cases,
        environment=environment,
        element_map=element_map,
        suite=suite,
        upload_paths=upload_paths,
        available_upload_ids=available,
    )
    vp_w = int((environment or {}).get("viewportWidth") or 1440)
    vp_h = int((environment or {}).get("viewportHeight") or 900)
    ignore_tls = bool((environment or {}).get("ignoreHttpsErrors"))
    conftest = (
        "import pytest\n\n"
        "@pytest.fixture(scope='session')\n"
        "def browser_context_args(browser_context_args):\n"
        "    return {\n"
        "        **browser_context_args,\n"
        f"        'viewport': {{'width': {vp_w}, 'height': {vp_h}}},\n"
        f"        'ignore_https_errors': {ignore_tls!r},\n"
        "    }\n"
    )
    requirements = "pytest>=8.0\npytest-playwright>=0.5\nplaywright>=1.48\n"
    secret_keys, _secret_values, _plain_vars = _classify_variables(environment)
    secret_lines = [f"export {key}='<your-secret>'" for key in sorted(secret_keys)]
    env_block = "\n".join(secret_lines) if secret_lines else "# No secret variables required"
    bundled = [
        (upload_paths[ref["fileId"]], ref["fileId"], ref["fileName"])
        for ref in collect_upload_files(cases)
        if ref["fileId"] in contents and ref["fileId"] in upload_paths
    ]
    upload_block = ""
    if bundled:
        upload_block = (
            "\n## Upload Files\n\n"
            "The upload steps reference files bundled under `files/` next to the test script "
            "(keep the `files/` folder alongside the script when running pytest):\n\n"
            + "\n".join(f"- `{rel}` ({name})" for rel, _fid, name in bundled)
            + "\n"
        )
    readme = (
        "# WHartTest UI Automation · Playwright Export\n\n"
        "## Quick Start\n\n"
        "```bash\n"
        "pip install -r requirements.txt\n"
        "playwright install chromium\n"
        f"{env_block}\n"
        f"pytest -v {py_name}\n"
        "```\n"
        + upload_block
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(py_name, py_code.encode("utf-8"))
        zf.writestr("conftest.py", conftest.encode("utf-8"))
        zf.writestr("requirements.txt", requirements.encode("utf-8"))
        zf.writestr("README.md", readme.encode("utf-8"))
        for rel, fid, _name in bundled:
            zf.writestr(rel, contents[fid])
    zip_name = py_name[:-3] + ".zip"
    return zip_name, buf.getvalue()


# ---------- CSV cases export ----------


def _csv_safe(value: Any) -> str:
    text = str(value if value is not None else "")
    if text and text[0] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + text
    return text


def build_cases_csv(cases: list[dict[str, Any]], *, language: str = "zh") -> str:
    is_en = language == "en"
    buf = io.StringIO()
    writer = csv.writer(buf)
    headers = (
        ["Code", "Name", "Module", "Priority", "Origin", "Steps", "Tags", "Description", "Updated At"]
        if is_en
        else ["编号", "名称", "模块", "优先级", "来源", "步骤数", "标签", "描述", "更新时间"]
    )
    writer.writerow(headers)
    for case in cases:
        writer.writerow(
            [
                _csv_safe(case.get("code")),
                _csv_safe(case.get("name")),
                _csv_safe(case.get("module")),
                _csv_safe(case.get("priority")),
                _csv_safe(case.get("origin")),
                _csv_safe(case.get("stepCount", len(case.get("steps") or []))),
                _csv_safe(", ".join(case.get("tags") or [])),
                _csv_safe(case.get("description")),
                _csv_safe(case.get("updatedAt")),
            ]
        )
    return "\ufeff" + buf.getvalue()


# ---------- Self-contained HTML execution report ----------


_RUN_STATUS_LABELS = {
    "zh": {"queued": "排队中", "running": "执行中", "done": "执行完成", "cancelled": "已取消", "failed": "执行失败"},
    "en": {"queued": "Queued", "running": "Running", "done": "Completed", "cancelled": "Cancelled", "failed": "Failed"},
}

_STEP_STATUS_LABELS = {
    "zh": {"passed": "通过", "failed": "失败", "error": "异常", "skipped": "跳过"},
    "en": {"passed": "Passed", "failed": "Failed", "error": "Error", "skipped": "Skipped"},
}


def _status_tone(status: str) -> str:
    if status in {"passed", "done", "approved"}:
        return "success"
    if status in {"queued", "running", "pending"}:
        return "warning"
    if status in {"failed", "error", "cancelled", "rejected"}:
        return "danger"
    return "default"


def _status_html(status: str, lang: str, *, circle: bool = True) -> str:
    esc = html.escape
    labels = _RUN_STATUS_LABELS if status in _RUN_STATUS_LABELS["zh"] else _STEP_STATUS_LABELS
    label = labels[lang].get(status, status)
    no_circle = "" if circle else " no-circle"
    return f'<span class="status status--{_status_tone(status)}{no_circle}">{esc(label)}</span>'


def _duration_sec(value: Any) -> str:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return "0.0"
    return f"{max(0.0, number / 1000):.1f}"


def _locator_value(step: dict[str, Any]) -> str:
    used = step.get("usedLocator")
    return str(used.get("value") or "").strip() if isinstance(used, dict) else ""


def _step_description(step: dict[str, Any], lang: str) -> str:
    """Mirror the readable label composed by RunDetail.stepDescLabel."""
    name = str(step.get("name") or "").strip()
    if name:
        return name
    target = str(step.get("target") or "").strip() or _locator_value(step)
    value = str(step.get("value") or "").strip()
    action = str(step.get("action") or "").strip()
    zh = lang == "zh"
    qt = f"「{target}」" if zh and target else f' "{target}"' if target else ""
    qv = f"「{value}」" if zh and value else f' "{value}"' if value else ""
    templates = {
        "click": ("点击" + qt, "Click" + qt),
        "dblclick": ("双击" + qt, "Double-click" + qt),
        "fill": (
            ("输入" + qv + "到" + qt) if target and value else ("输入到" + qt) if target else ("输入" + qv) if value else "输入",
            ("Fill" + qv + " into" + qt) if target and value else ("Fill into" + qt) if target else ("Fill" + qv) if value else "Fill",
        ),
        "type": (
            ("键入" + qv + "到" + qt) if target and value else ("键入到" + qt) if target else ("键入" + qv) if value else "键入",
            ("Type" + qv + " into" + qt) if target and value else ("Type into" + qt) if target else ("Type" + qv) if value else "Type",
        ),
        "clear": (("清空" + qt) if target else "清空输入", ("Clear" + qt) if target else "Clear input"),
        "press": (("按键" + qv) if value else "按键", ("Press" + qv) if value else "Press key"),
        "select": (
            ("在" + qt + "中选择" + qv) if target and value else ("在" + qt + "中选择") if target else ("选择" + qv) if value else "选择",
            ("Select" + qv + " in" + qt) if target and value else ("Select in" + qt) if target else ("Select" + qv) if value else "Select",
        ),
        "check": (("勾选" + qt) if target else "勾选", ("Check" + qt) if target else "Check"),
        "uncheck": (("取消勾选" + qt) if target else "取消勾选", ("Uncheck" + qt) if target else "Uncheck"),
        "hover": (("悬停" + qt) if target else "悬停", ("Hover over" + qt) if target else "Hover"),
        "scroll": ("滚动页面", "Scroll the page"),
    }
    fallback = templates.get(action)
    if fallback:
        return fallback[0 if zh else 1]
    if target:
        return target
    if str(step.get("message") or "").strip():
        return ""
    return f"步骤 {step.get('no')}" if zh else f"Step {step.get('no')}"


def _shot_caption(shot_id: str, steps: list[Any], stored: str, lang: str) -> str:
    """Figure caption of one screenshot: the step it belongs to, else the stored display name.

    WHTEST-2238：步骤行自带 screenshotId，截图对得回步骤时图注写「步骤 N · 步骤描述」，读者不用再按
    文件名（whart-ui-01-step-01.jpg）猜是哪一步；对不回步骤的（任务级行、旧记录）沿用
    ``screenshotNames``。与详情页 RunDetail.shotCaption 同一口径。
    """
    zh = lang == "zh"
    for step in steps:
        if not isinstance(step, dict) or not shot_id:
            continue
        if str(step.get("screenshotId") or "") != shot_id:
            continue
        bare = f"步骤 {step.get('no')}" if zh else f"Step {step.get('no')}"
        label = _step_description(step, lang)
        return f"{bare} · {label}" if label and label != bare else bare
    return stored


def _parse_whart_ui_task_log(message: Any) -> dict[str, Any]:
    """Port of parseWhartUiTaskLog: fixed-prefix slicing keeps report and drawer aligned."""
    result = {
        "command": "", "verdict": "", "stepsBlock": "", "stepsCount": 0,
        "finalUrl": "", "elapsedMs": "", "goal": "", "output": "",
        "notes": [], "fallback": False,
    }
    raw = message if isinstance(message, str) else ""
    if not raw.strip():
        result["fallback"] = True
        return result
    zone = ""
    saw_marker = False
    steps: list[str] = []
    goal: list[str] = []
    output: list[str] = []
    for line in raw.split("\n"):
        if not saw_marker and line.startswith("命令："):
            result["command"] = line[len("命令："):].strip()
            saw_marker = True
            continue
        if re.match(r"^whart-ui 执行(?:成功|失败|超时)", line):
            result["verdict"] = line
            zone = ""
            saw_marker = True
            continue
        if line.startswith("模型执行步骤"):
            match = re.search(r"（(\d+)\s*步）", line)
            result["stepsCount"] = int(match.group(1)) if match else 0
            zone = "steps"
            saw_marker = True
            continue
        if line.startswith("最终页面 URL："):
            result["finalUrl"] = line[len("最终页面 URL："):].strip()
            zone = ""
            saw_marker = True
            continue
        if line.startswith("模型侧耗时"):
            result["elapsedMs"] = line[len("模型侧耗时"):].strip()
            zone = ""
            saw_marker = True
            continue
        if line.startswith("目标："):
            result["goal"] = line[len("目标："):]
            zone = "goal"
            saw_marker = True
            continue
        if line.startswith("输出："):
            result["output"] = line[len("输出："):]
            zone = "output"
            saw_marker = True
            continue
        if not saw_marker:
            result["fallback"] = True
            return result
        if zone == "steps":
            steps.append(line)
        elif zone == "goal":
            goal.append(line)
        elif zone == "output":
            output.append(line)
        else:
            result["notes"].append(line)
    result["stepsBlock"] = "\n".join(steps).rstrip("\n")
    result["goal"] = (result["goal"] + ("\n" + "\n".join(goal) if goal else "")).rstrip("\n")
    result["output"] = (result["output"] + ("\n" + "\n".join(output) if output else "")).rstrip("\n")
    return result


def _case_shot_ids(row: dict[str, Any]) -> list[str]:
    shots = row.get("screenshotIds")
    if isinstance(shots, list) and shots:
        return [str(item or "") for item in shots if str(item or "")]
    fallback = str(row.get("screenshotId") or "")
    return [fallback] if fallback else []


def _whart_ui_log_html(parsed: dict[str, Any], lang: str) -> str:
    esc = html.escape
    zh = lang == "zh"
    sections: list[str] = []
    if parsed.get("command"):
        title = "Command" if not zh else "命令"
        sections.append(f'<section class="log-sec"><div class="log-title">{esc(title)}</div><div class="log-pre mono">{esc(parsed["command"])}</div></section>')
    verdict = str(parsed.get("verdict") or "")
    if verdict:
        status = "passed" if "执行成功" in verdict else "failed"
        sections.append(f'<section class="log-sec"><div class="step-line">{_status_html(status, lang)}<span class="muted">{esc(verdict)}</span></div></section>')
    if parsed.get("stepsBlock"):
        count = parsed.get("stepsCount") or 0
        title = f"Model steps ({count})" if not zh else f"模型执行步骤（{count} 步）"
        sections.append(f'<section class="log-sec"><div class="log-title">{esc(title)}</div><div class="log-pre">{esc(parsed["stepsBlock"])}</div></section>')
    if parsed.get("finalUrl") or parsed.get("elapsedMs") or parsed.get("notes"):
        title = "Final URL / Model time" if not zh else "最终页面 URL / 模型侧耗时"
        metas: list[str] = []
        if parsed.get("finalUrl"):
            label = "Final page URL" if not zh else "最终页面 URL"
            metas.append(f'<span>{esc(label)}：<b class="mono">{esc(parsed["finalUrl"])}</b></span>')
        if parsed.get("elapsedMs"):
            label = "Model time" if not zh else "模型侧耗时"
            metas.append(f'<span>{esc(label)}：<b>{esc(parsed["elapsedMs"])}</b></span>')
        metas.extend(f'<span class="muted">{esc(note)}</span>' for note in parsed["notes"])
        sections.append(f'<section class="log-sec"><div class="log-title">{esc(title)}</div><div class="run-meta">{"".join(metas)}</div></section>')
    if parsed.get("goal"):
        title = "Goal" if not zh else "目标"
        sections.append(f'<section class="log-sec"><div class="log-title">{esc(title)}</div><div class="log-pre">{esc(parsed["goal"])}</div></section>')
    title = "Output" if not zh else "输出"
    output_text = str(parsed.get("output") or ("No output" if not zh else "无输出"))
    sections.append(f'<section class="log-sec"><div class="log-title">{esc(title)}</div><div class="log-pre">{esc(output_text)}</div></section>')
    return "".join(sections)


# Screenshot placeholder scheme of the report skeleton (WHTEST-2238). ``exports/run`` has to fit one
# T1 frame, and the old single 340 KB image budget dropped every screenshot past the first case or
# two. The worker therefore no longer embeds image bytes: every figure carries
# ``src="wht-shot:<artifactId>:<sizeBytes>"`` and the T2 page resolves all of them — originals when
# they fit the 20 MiB host download limit, otherwise size-adaptive JPEG thumbnails.
SHOT_SRC_SCHEME = "wht-shot"


def shot_placeholder(artifact_id: str, size_bytes: int) -> str:
    """The ``src`` value ``build_run_report`` writes for one screenshot."""
    return f"{SHOT_SRC_SCHEME}:{artifact_id}:{max(0, int(size_bytes))}"


def build_run_report(
    run: dict[str, Any],
    *,
    project_name: str,
    version_name: str,
    artifact_loader: Callable[[str], dict[str, Any] | None],
    language: str = "zh",
) -> tuple[str, int, bool]:
    """Generate a drawer-aligned self-contained HTML report (inline CSS, screenshot placeholders).

    ``artifact_loader(artifact_id)`` returns the artifact's metadata (``sizeBytes``) or ``None``
    when it no longer exists; a missing artifact simply gets no figure. Returns
    ``(html, exported, truncated)``: ``truncated`` is True when trailing cases were omitted because
    the text alone exceeded ``MAX_REPORT_BYTES`` (the report then says so at the top).
    """
    is_en = language == "en"
    lang = "en" if is_en else "zh"
    esc = html.escape
    results = [r for r in run.get("results") or [] if isinstance(r, dict)]
    total = len(results)
    engine = "whart-ui" if str(run.get("engine") or "") == "whart-ui" else "playwright"

    def _render(items: list[dict[str, Any]]) -> str:
        cards: list[str] = []
        for row in items:
            status = str(row.get("status") or "error")
            steps = row.get("steps") if isinstance(row.get("steps"), list) else []
            shot_ids = _case_shot_ids(row)
            shot_names = row.get("screenshotNames") if isinstance(row.get("screenshotNames"), list) else []
            shots: list[str] = []
            for index, shot_id in enumerate(shot_ids):
                art = artifact_loader(shot_id)
                if not art:
                    continue
                caption = _shot_caption(
                    shot_id,
                    steps,
                    str((shot_names[index] if index < len(shot_names) else "") or ""),
                    lang,
                )
                alt = caption or ("View screenshot" if is_en else "查看截图")
                figure = f'<img src="{esc(shot_placeholder(shot_id, int(art.get("sizeBytes") or 0)))}" alt="{esc(alt)}">'
                if caption:
                    figure += f'<figcaption>{esc(caption)}</figcaption>'
                shots.append(f'<figure class="shot">{figure}</figure>')

            if engine == "whart-ui":
                parsed = _parse_whart_ui_task_log(row.get("message"))
                if parsed["fallback"]:
                    body = f'<div class="run-step"><div class="fallback">{esc(str(row.get("message") or "—"))}</div></div>'
                else:
                    body = _whart_ui_log_html(parsed, lang)
            elif steps:
                step_rows: list[str] = []
                for step in steps:
                    if not isinstance(step, dict):
                        continue
                    step_status = str(step.get("status") or "passed")
                    healed = ""
                    if step.get("locatorHealed"):
                        label = "Healed" if is_en else "备选定位器自愈"
                        healed = f'<span class="status no-circle status--warning">{esc(label)}</span>'
                    line = "".join([
                        f'<span class="step-no">{esc(str(step.get("no", "")))}</span>',
                        f'<span class="mono">{esc(str(step.get("action") or ""))}</span>',
                        f'<span>{esc(_step_description(step, lang))}</span>',
                        _status_html(step_status, lang),
                        healed,
                        f'<span class="duration">{esc(_duration_sec(step.get("durationMs")))} {"s" if is_en else "秒"}</span>',
                    ])
                    message = str(step.get("message") or "")
                    message_html = f'<div class="step-msg">{esc(message)}</div>' if message else ""
                    step_rows.append(f'<div class="run-step"><div class="step-main"><div class="step-line">{line}</div>{message_html}</div></div>')
                body = "".join(step_rows) or f'<div class="muted">{esc(str(row.get("message") or "—"))}</div>'
            else:
                body = f'<div class="muted">{esc(str(row.get("message") or "—"))}</div>'

            shots_html = ""
            if shots:
                title = "View screenshot" if is_en else "查看截图"
                shots_html = f'<div class="shots"><div class="log-title">{esc(title)}</div><div class="shots-row">{"".join(shots)}</div></div>'
            goal_badge = ""
            if row.get("goalBackfilled"):
                label = "Goal backfilled" if is_en else "执行目标已回填"
                goal_badge = f'<span class="status no-circle status--purple">{esc(label)}</span>'
            head = "".join([
                f'<span class="mono">{esc(str(row.get("code") or ""))}</span>',
                f"<strong>{esc(str(row.get('name') or ''))}</strong>",
                _status_html(status, lang),
                goal_badge,
                f'<span class="duration">{esc(_duration_sec(row.get("durationMs")))} {"s" if is_en else "秒"}</span>',
            ])
            cards.append(f'<section class="case"><div class="case-head">{head}</div><div class="case-body">{body}{shots_html}</div></section>')

        title = f"Execution Detail · {run.get('code', '')} {run.get('name', '')}" if is_en else f"执行详情 · {run.get('code', '')} {run.get('name', '')}"
        rate = f"{run.get('passRate')}%" if run.get("passRate") is not None else "—"
        labels = {
            "status": "Status" if is_en else "状态",
            "progress": "Summary" if is_en else "结果汇总",
            "rate": "Pass Rate" if is_en else "通过率",
            "duration": "Duration" if is_en else "耗时",
            "node": "Node" if is_en else "执行节点",
            "env": "Environment" if is_en else "项目环境",
            "engine": "Execution engine" if is_en else "执行引擎",
            "browser": "Browser" if is_en else "浏览器",
            "headless": "Headless" if is_en else "无头",
            "headed": "Headed" if is_en else "有头",
            "engineName": "whart-ui model-driven" if is_en else "whart-ui 模型驱动",
        }
        engine_name = labels["engineName"] if engine == "whart-ui" else ("Playwright step engine" if is_en else "Playwright 步骤引擎")
        colon = ":" if is_en else "："
        run_status = str(run.get("status") or "")
        duration_unit = "s" if is_en else "秒"
        kpis = "".join([
            f'<div class="kpi"><span class="kpi-value">{_status_html(run_status, lang)}</span><span class="kpi-label">{esc(labels["status"])}</span></div>',
            f'<div class="kpi"><span class="kpi-value">{esc(str(run.get("passed", 0)))} / {esc(str(run.get("total", 0)))}</span><span class="kpi-label">{esc(labels["progress"])}</span></div>',
            f'<div class="kpi"><span class="kpi-value">{esc(rate)}</span><span class="kpi-label">{esc(labels["rate"])}</span></div>',
            f'<div class="kpi"><span class="kpi-value">{esc(_duration_sec(run.get("durationMs")))} {duration_unit}</span><span class="kpi-label">{esc(labels["duration"])}</span></div>',
        ])
        browser = f"Chromium · {labels['headed'] if not run.get('headless') else labels['headless']}"
        meta_items = "".join([
            f"<span>{esc(labels['node'])}{colon}<b>{esc(str(run.get('nodeName') or '—'))}</b></span>",
            f"<span>{esc(labels['env'])}{colon}<b>{esc(str(run.get('environmentName') or '—'))}</b></span>",
            f"<span>{esc(labels['engine'])}{colon}<b>{esc(engine_name)}</b></span>",
            f"<span>{esc(labels['browser'])}{colon}<b>{esc(browser)}</b></span>",
        ])
        error_html = f'<div class="alert-danger" role="alert">{esc(str(run["errorMessage"]))}</div>' if run.get("errorMessage") else ""
        # 截图不占骨架体积，只有超大执行的文本本身才会超预算而省略尾部用例——省略了必须在报告里
        # 明示，不能让读到的人以为执行只有这些。
        omitted = total - len(items)
        notice_html = ""
        if omitted > 0:
            notice = (
                f"The report exceeds its size limit; the last {omitted} case(s) are omitted."
                if is_en
                else f"报告超出体积上限，已省略最后 {omitted} 条用例的结果。"
            )
            notice_html = f'<div class="alert-danger" role="alert">{esc(notice)}</div>'
        empty_html = '<div class="muted">No results recorded.</div>' if is_en else '<div class="muted">暂无执行结果。</div>'
        html_lang = "en" if is_en else "zh-CN"
        return f'''<!doctype html>
<html lang="{html_lang}">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="wharttest-project" content="{esc(project_name)}">
<meta name="wharttest-version" content="{esc(version_name)}">
<meta name="wharttest-created-at" content="{esc(str(run.get('createdAt') or ''))}">
<title>{esc(title)}</title>
<style>
body{{margin:0;background:#fff;color:#1d2129;font:14px/1.55 "Source Han Sans CN","Noto Sans SC","PingFang SC","Microsoft YaHei",sans-serif}}
.report{{max-width:900px;margin:0 auto;background:#fff;min-height:100vh}}
.view-head{{padding:10px 16px;border-bottom:1px solid #e6e9ee;background:#fff}}
.view-title{{margin:0;font-size:16px;line-height:24px;font-weight:600;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}}
.view-body{{padding:16px;display:flex}}
.inner{{width:100%;display:flex;flex-direction:column;gap:12px;min-width:0}}
.kpis{{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:8px}}
.kpi{{display:flex;flex-direction:column;gap:2px;padding:8px 10px;border-radius:8px;background:#f7f8fa;min-width:0}}
.kpi-value{{display:flex;align-items:center;gap:6px;flex-wrap:wrap;font-size:16px;font-weight:700;color:#1d2129;min-width:0}}
.kpi-label{{font-size:12px;color:#888888}}
.run-meta{{display:flex;flex-wrap:wrap;gap:6px 18px;color:#4e5969;font-size:13px;min-width:0}}
.run-meta span{{min-width:0;overflow-wrap:anywhere}}
.run-meta b{{color:#1d2129;font-weight:600}}
.alert-danger{{padding:7px 11px;border:1px solid rgba(229,83,75,.22);border-radius:6px;background:rgba(229,83,75,.1);color:#e5534b;font-size:13px}}
.case{{display:flex;flex-direction:column;border:1px solid #e6e9ee;border-radius:8px;background:#fff;min-width:0}}
.case-head{{display:flex;align-items:center;gap:8px;flex-wrap:wrap;padding:10px 12px;min-width:0}}
.case-body{{padding:8px 12px 12px;border-top:1px solid #eff1f4;display:flex;flex-direction:column;gap:8px;min-width:0}}
.duration{{color:#4e5969;font-size:13px;white-space:nowrap}}
.muted{{color:#4e5969;font-size:13px;overflow-wrap:anywhere}}
.mono{{font-family:"SF Mono",ui-monospace,SFMono-Regular,Menlo,Monaco,Consolas,monospace;font-size:13px;overflow-wrap:anywhere}}
.run-step{{display:flex;align-items:flex-start;gap:8px;padding:6px 0;border-top:1px solid #eff1f4;min-width:0}}
.run-step:first-child{{border-top:0}}
.step-main{{min-width:0;flex:1 1 auto;display:flex;flex-direction:column;gap:3px}}
.step-line{{display:flex;align-items:center;gap:6px;flex-wrap:wrap;min-width:0}}
.step-no{{display:inline-flex;align-items:center;justify-content:center;min-width:20px;height:20px;padding:0 5px;border-radius:999px;background:#f3f5f8;color:#4e5969;font-size:12px;font-weight:600;flex:0 0 auto}}
.step-msg{{color:#4e5969;font-size:13px;overflow-wrap:anywhere}}
.status{{display:inline-flex;align-items:center;gap:5px;height:22px;padding:0 8px;border:0;border-radius:5px;background:#f3f5f8;color:#4e5969;font-size:12px;font-weight:500;line-height:1;white-space:nowrap}}
.status::before{{content:"";width:8px;height:8px;border-radius:50%;background:currentColor;box-shadow:0 0 0 2px color-mix(in srgb,currentColor 15%,transparent);flex:0 0 auto}}
.status.no-circle::before{{display:none}}
.status--success{{background:rgba(31,180,106,.1);color:#047857}}
.status--warning{{background:rgba(245,158,11,.1);color:#c26d0b}}
.status--danger{{background:rgba(229,83,75,.1);color:#e5534b}}
.status--purple{{background:rgba(139,92,246,.12);color:#8b5cf6}}
.log-sec{{padding:8px 0;border-top:1px solid #eff1f4;min-width:0}}
.log-sec:first-child{{border-top:0}}
.log-title{{font-size:12px;font-weight:600;color:#4e5969;margin-bottom:4px}}
.log-pre{{white-space:pre-wrap;overflow-wrap:anywhere;color:#1d2129;font-size:13px;line-height:1.55}}
.fallback{{white-space:pre-wrap;overflow-wrap:anywhere;color:#4e5969;font-size:13px}}
.shots{{display:flex;flex-direction:column;gap:6px;min-width:0}}
.shots-row{{display:flex;flex-wrap:wrap;gap:10px;min-width:0}}
.shot{{margin:0;display:flex;flex-direction:column;gap:4px;max-width:100%}}
.shot img{{display:block;max-width:100%;height:auto;max-height:220px;border:1px solid #e6e9ee;border-radius:8px}}
.shot figcaption{{font-size:12px;color:#4e5969;overflow-wrap:anywhere}}
@media print{{.report{{max-width:none}}.view-body{{display:block}}}}
</style>
</head>
<body>
<div class="report">
  <header class="view-head"><h1 class="view-title">{esc(title)}</h1></header>
  <main class="view-body"><div class="inner">
    <div class="kpis">{kpis}</div>
    <div class="run-meta">{meta_items}</div>
    {error_html}
    {notice_html}
    {''.join(cards) or empty_html}
  </div></main>
</div>
</body>
</html>'''

    # The skeleton carries placeholders, never image bytes, so only the text of a huge run can exceed
    # the single-frame budget; trailing cases are then omitted (and the report says so).
    html_all = _render(results)
    if len(html_all.encode("utf-8")) <= MAX_REPORT_BYTES:
        return html_all, total, False
    kept = list(results)
    while kept:
        html_plain = _render(kept)
        if len(html_plain.encode("utf-8")) <= MAX_REPORT_BYTES or len(kept) == 1:
            return html_plain, len(kept), len(kept) < total
        kept = kept[: max(1, len(kept) * 7 // 10)]
    return _render([]), 0, total > 0
