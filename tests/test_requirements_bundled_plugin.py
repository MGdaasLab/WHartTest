"""Unit & end-to-end integration tests for bundled `com.wharttest.requirements` plugin."""

from __future__ import annotations

import asyncio
import base64
import importlib.util
import io
import json
import os
import re
import sqlite3
import sys
import zipfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient
from wharttest_ai.domain_plugin_common import DomainDeps
from wharttest_ai.requirement_tools import (
    REQUIREMENT_REVIEW_GENERATE_TOOL_NAME,
    RequirementReviewGenerateInput,
    build_requirement_tools,
)
from wharttest_ai.tools import PLATFORM_TOOL_REGISTRY
from wharttest_contracts import EntrySpec, PluginManifest, SourceSpec
from wharttest_kernel.context import Contribution
from wharttest_server.app import create_app
from wharttest_server.plugin_bridge_routes import resolve_bridge_ai_limits
from wharttest_server.runtime import PlatformRuntime

pytestmark = pytest.mark.heavy

REPO_ROOT = Path(__file__).resolve().parents[1]
REQ_PLUGIN_DIR = REPO_ROOT / "bundled-plugins" / "requirements"
REQ_BACKEND_DIR = REQ_PLUGIN_DIR / "backend"
PLUGIN_ID = "com.wharttest.requirements"


def _load_plugin_modules():
    plugin_path = str(REQ_BACKEND_DIR)
    if plugin_path not in sys.path:
        sys.path.insert(0, plugin_path)
    import ai_prompts  # type: ignore[import-not-found]
    import diff_engine  # type: ignore[import-not-found]
    import parser  # type: ignore[import-not-found]
    import store  # type: ignore[import-not-found]

    return parser, diff_engine, ai_prompts, store


def _load_worker_module():
    plugin_path = str(REQ_BACKEND_DIR)
    if plugin_path not in sys.path:
        sys.path.insert(0, plugin_path)
    mod_name = "_wharttest_requirements_worker"
    cached = sys.modules.get(mod_name)
    if cached is not None:
        return cached
    spec = importlib.util.spec_from_file_location(mod_name, REQ_BACKEND_DIR / "worker.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


def _make_sample_docx_bytes(
    *,
    title: str = "用户中心 2.0 PRD",
    heading_mod: str = "登录鉴权",
    req_title: str = "手机号 + 验证码登录支持国际区号",
    extra_bullet: str = "支持 +86 / +1 / +852 国际区号选择与格式校验",
) -> bytes:
    """Construct a real, standards-compliant OOXML .docx archive in memory."""
    styles_xml = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<w:styles xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
  <w:style w:type="paragraph" w:styleId="Heading1"><w:name w:val="heading 1"/><w:pPr><w:outlineLvl w:val="0"/></w:pPr></w:style>
  <w:style w:type="paragraph" w:styleId="Heading2"><w:name w:val="heading 2"/><w:pPr><w:outlineLvl w:val="1"/></w:pPr></w:style>
  <w:style w:type="paragraph" w:styleId="Heading3"><w:name w:val="heading 3"/><w:pPr><w:outlineLvl w:val="2"/></w:pPr></w:style>
</w:styles>
"""
    document_xml = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
  <w:body>
    <w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr><w:r><w:t>{title}</w:t></w:r></w:p>
    <w:p><w:pPr><w:pStyle w:val="Heading2"/></w:pPr><w:r><w:t>{heading_mod}</w:t></w:r></w:p>
    <w:p><w:pPr><w:pStyle w:val="Heading3"/></w:pPr><w:r><w:t>{req_title} P0</w:t></w:r></w:p>
    <w:p><w:r><w:t>支持全球主流国际区号通过短信验证码完成登录与注册。</w:t></w:r></w:p>
    <w:p><w:pPr><w:numPr><w:ilvl w:val="0"/><w:numId w:val="1"/></w:numPr></w:pPr><w:r><w:t>{extra_bullet}</w:t></w:r></w:p>
    <w:p><w:pPr><w:numPr><w:ilvl w:val="0"/><w:numId w:val="1"/></w:numPr></w:pPr><w:r><w:t>连续 5 次输入错误验证码后触发 15 分钟风控锁定</w:t></w:r></w:p>
    <w:tbl>
      <w:tr><w:tc><w:p><w:r><w:t>字段</w:t></w:r></w:p></w:tc><w:tc><w:p><w:r><w:t>规则</w:t></w:r></w:p></w:tc></w:tr>
      <w:tr><w:tc><w:p><w:r><w:t>countryCode</w:t></w:r></w:p></w:tc><w:tc><w:p><w:r><w:t>E.164 前缀</w:t></w:r></w:p></w:tc></w:tr>
    </w:tbl>
    <w:p><w:pPr><w:pStyle w:val="Heading2"/></w:pPr><w:r><w:t>账号安全</w:t></w:r></w:p>
    <w:p><w:pPr><w:pStyle w:val="Heading3"/></w:pPr><w:r><w:t>异地登录风险提示</w:t></w:r></w:p>
    <w:p><w:r><w:t>检测到非常用城市登录时发送站内信与邮件提醒。</w:t></w:r></w:p>
  </w:body>
</w:document>
"""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        zf.writestr("word/styles.xml", styles_xml)
        zf.writestr("word/document.xml", document_xml)
    return buf.getvalue()


def _make_sample_pdf_bytes(lines: list[str]) -> bytes:
    """Create a minimal valid single-page PDF with real extractable text."""
    escaped = [ln.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)") for ln in lines]
    stream_ops = ["BT", "/F1 12 Tf", "72 720 Td"]
    for idx, txt in enumerate(escaped):
        if idx > 0:
            stream_ops.append("0 -18 Td")
        stream_ops.append(f"({txt}) Tj")
    stream_ops.append("ET")
    stream = "\n".join(stream_ops).encode("latin-1")

    objects = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n",
        b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>\nendobj\n",
        b"4 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n",
        f"5 0 obj\n<< /Length {len(stream)} >>\nstream\n".encode("ascii") + stream + b"\nendstream\nendobj\n",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets: list[int] = [0]
    for obj in objects:
        offsets.append(len(out))
        out.extend(obj)
    xref_pos = len(out)
    out.extend(f"xref\n0 {len(offsets)}\n0000000000 65535 f \n".encode("ascii"))
    for off in offsets[1:]:
        out.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    out.extend(
        f"trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("ascii")
    )
    return bytes(out)


# ---------- Unit Tests: Parser, Diff, AI Prompts ----------


def test_real_parsers_docx_pdf_markdown_and_txt() -> None:
    parser, _, _, _ = _load_plugin_modules()

    # 1. Real .docx with headings, list items, and table
    docx_raw = _make_sample_docx_bytes()
    parsed_docx = parser.parse_document_bytes("user-center.docx", docx_raw)
    assert parsed_docx.ext == ".docx"
    assert "# 用户中心 2.0 PRD" in parsed_docx.text
    assert "## 登录鉴权" in parsed_docx.text
    assert "| countryCode | E.164 前缀 |" in parsed_docx.text
    assert parsed_docx.stats["tables"] == 1
    assert len(parsed_docx.modules) == 2
    assert parsed_docx.modules[0]["name"] == "登录鉴权"
    req0 = parsed_docx.modules[0]["requirements"][0]
    assert req0["priority"] == "P0"
    assert len(req0["acceptanceCriteria"]) >= 2

    # 2. Real .pdf
    pdf_raw = _make_sample_pdf_bytes(
        [
            "1. Payment Gateway",
            "1.1 Order Timeout Auto Cancel",
            "- Cancel unpaid order after 15 minutes",
        ]
    )
    parsed_pdf = parser.parse_document_bytes("payment-spec.pdf", pdf_raw)
    assert parsed_pdf.ext == ".pdf"
    assert "Payment Gateway" in parsed_pdf.text
    assert "Order Timeout Auto Cancel" in parsed_pdf.text
    assert parsed_pdf.stats["pages"] == 1

    # 3. Real .md (ignores fenced headings)
    md_raw = (
        "# 订单系统\n\n## 购物车\n\n### 满减计算\n"
        "```markdown\n# 这不是标题\n```\n"
        "- 支持跨店满减叠加\n- 优惠券不可重复使用\n"
    ).encode()
    parsed_md = parser.parse_document_bytes("orders.md", md_raw)
    assert all(s["title"] != "这不是标题" for s in parsed_md.sections)
    assert len(parsed_md.modules) == 1
    assert parsed_md.modules[0]["name"] == "购物车"
    assert len(parsed_md.modules[0]["requirements"]) == 1

    # 4. Real .txt with Chinese chapter numbering
    txt_raw = "第1章 营销活动\n1.1 优惠券发放\n支持按用户标签批量发券。\n".encode()
    parsed_txt = parser.parse_document_bytes("marketing.txt", txt_raw)
    assert len(parsed_txt.sections) >= 2

    # 5. Rejection cases
    with pytest.raises(parser.DocumentParseError) as exc_ext:
        parser.parse_document_bytes("malware.exe", b"MZ...")
    assert exc_ext.value.code == "unsupported_file_type"

    with pytest.raises(parser.DocumentParseError) as exc_docx:
        parser.parse_document_bytes("broken.docx", b"not-a-zip")
    assert exc_docx.value.code == "invalid_docx"


def test_real_diff_engine_thresholds_and_sections() -> None:
    _, diff_engine, _, _ = _load_plugin_modules()

    old_doc = "# PRD\n## 登录\n支持手机号登录\n## 资料\n支持修改昵称\n"
    minor_doc = "# PRD\n## 登录\n支持手机号和国际区号登录\n## 资料\n支持修改昵称\n"
    minor_diff = diff_engine.compute_text_diff(old_doc, minor_doc)
    assert 0 < minor_diff["changeRatio"] <= 80.0
    assert minor_diff["changeKind"] == "bug_fix"
    assert minor_diff["suggestedVersionBump"] == "minor"
    assert "登录" in minor_diff["sectionChanges"]["modified"]
    assert len(minor_diff["sideBySide"]) > 0
    assert len(minor_diff["unified"]) > 0

    major_doc = "# 新支付中心\n## 跨境结算\n全新多币种清分\n## 税务合规\n自动生成电子发票\n## 风控拦截\n实时反欺诈规则\n"
    major_diff = diff_engine.compute_text_diff(old_doc, major_doc)
    assert major_diff["changeRatio"] > 80.0
    assert major_diff["changeKind"] == "new_feature"
    assert major_diff["suggestedVersionBump"] == "major"
    assert "跨境结算" in major_diff["sectionChanges"]["added"]


def test_document_versions_move_in_whole_numbers() -> None:
    _, _, _, store = _load_plugin_modules()

    # New documents start at V1 and every revision is the next whole number: the size of the
    # change no longer matters, legacy vX.Y labels continue from their major number.
    bump = store._bump_doc_version
    assert bump("V1") == "V2"
    assert bump("V2") == "V3"
    assert bump("v1.0") == "V2"
    assert bump("v1.3") == "V2"
    # Labels that are not V-numbers cannot be continued: count from the first whole number and skip
    # the labels this document already used, so a free-text label never makes the next revision collide.
    next_label = store._next_doc_version_label
    assert next_label({"v1"}, "") == "V2"
    assert next_label({"v1", "v2"}, "草稿") == "V3"
    assert next_label(set(), "2.0.1") == "V1"
    assert bump("草稿") == "V1"
    assert bump("") == "V1"


def test_ai_prompt_extractors_and_validators() -> None:
    _, _, ai_prompts, _ = _load_plugin_modules()

    fenced_split = (
        "Here is the result:\n```json\n"
        '{"modules":[{"name":"支付网关","description":"处理收单","confidence":92,"advice":"create",'
        '"requirements":[{"title":"超时关单","description":"15分钟未支付关单","priority":"P0",'
        '"acceptanceCriteria":["超15分钟状态变为已关闭"]}]}]}\n```'
    )
    mods = ai_prompts.parse_split_ai_response(fenced_split)
    assert len(mods) == 1
    assert mods[0]["name"] == "支付网关"
    assert mods[0]["requirements"][0]["priority"] == "P0"

    review_json = (
        '{"conclusion":"pass_with_issues","summary":"整体完整，需补非功能指标",'
        '"checklist":[{"item":"文档结构完整性","result":"pass","note":"章节清晰"}],'
        '"issues":[{"title":"缺少限流阈值","location":"登录鉴权","severity":"high",'
        '"description":"未定义短信发送频率","suggestion":"补充单手机号60秒1次","checkItem":"非功能与性能"}]}'
    )
    rev = ai_prompts.parse_doc_review_ai_response(review_json)
    assert rev["conclusion"] == "pass_with_issues"
    assert len(rev["checklist"]) == 1
    assert len(rev["issues"]) == 1

    with pytest.raises(ai_prompts.AiResponseParseError):
        ai_prompts.parse_doc_review_ai_response("not json at all")


def test_extract_json_object_tail_repair_fences_and_errors() -> None:
    _, _, ai_prompts, _ = _load_plugin_modules()

    # 1. Missing trailing closing brackets `]}` in raw JSON and fenced JSON
    missing_tail = (
        '{"modules":[{"name":"交付门禁","description":"全量校验","confidence":90,"advice":"create",'
        '"requirements":[{"title":"交付门禁（DoD）","description":"后端与前端全过","priority":"P1",'
        '"acceptanceCriteria":["全部测试通过"]}]}'
    )
    mods_raw = ai_prompts.parse_split_ai_response(missing_tail)
    assert len(mods_raw) == 1
    assert mods_raw[0]["name"] == "交付门禁"
    assert mods_raw[0]["requirements"][0]["title"] == "交付门禁（DoD）"

    mods_fenced = ai_prompts.parse_split_ai_response(f"```json\n{missing_tail}\n```")
    assert len(mods_fenced) == 1
    assert mods_fenced[0]["requirements"][0]["acceptanceCriteria"] == ["全部测试通过"]

    # 2. Outer ```json ... ``` fence with embedded ``` inside JSON string values
    embedded_ticks = (
        "结果如下：\n```json\n"
        '{"modules":[{"name":"代码解析","description":"支持 ```python 示例``` 片段","confidence":88,'
        '"advice":"create","requirements":[{"title":"解析代码块","description":"保留 ```json 内容",'
        '"priority":"P1","acceptanceCriteria":["输出不截断"]}]}]}\n```'
    )
    mods_ticks = ai_prompts.parse_split_ai_response(embedded_ticks)
    assert len(mods_ticks) == 1
    assert "```python 示例```" in mods_ticks[0]["description"]

    # 3. Odd unescaped ASCII double quote in the middle -> report syntax error with location
    broken_quote = (
        '{"modules":[{"name":"安全边界","description":"sandbox="allow-scripts" 且禁止写盘",'
        '"confidence":95,"advice":"create","requirements":[]}]}'
    )
    with pytest.raises(ai_prompts.AiResponseParseError) as err_syntax:
        ai_prompts.extract_json_object(broken_quote)
    assert "语法无效" in str(err_syntax.value)

    # 4. Real mid-stream truncation -> still rejected as unclosed
    for truncated in (
        '{"modules":[{"name":"未写完',
        '{"modules":[{"name":"登录",',
        '{"modules":[{"name":',
    ):
        with pytest.raises(ai_prompts.AiResponseParseError) as err_trunc:
            ai_prompts.extract_json_object(truncated)
        assert "未完整闭合" in str(err_trunc.value)


def _extract_json_example_block(prompt: str, marker: str) -> str:
    """提取 marker 之后第一个括号配平的 JSON 对象（字符串感知扫描），供骨架合法性断言使用."""
    idx = prompt.index(marker)
    start = prompt.index("{", idx)
    depth = 0
    in_string = False
    escape = False
    for pos in range(start, len(prompt)):
        ch = prompt[pos]
        if in_string:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return prompt[start : pos + 1]
    raise AssertionError("未在提示词中找到完整的 JSON 示例块")


def test_build_split_prompt_json_example_is_valid_json() -> None:
    """WHTEST-t-1104：zh/en 的 JSON 输出示例骨架本身必须是严格合法 JSON（可直接 json.loads）。"""
    _, _, ai_prompts, _ = _load_plugin_modules()

    for language, marker in (
        ("zh", "请严格输出以下 JSON 结构"),
        ("en", "Return JSON ONLY with this exact structure:"),
    ):
        prompt = ai_prompts.build_split_prompt(
            doc_name="示例需求文档",
            doc_type="PRD",
            text="普通正文内容",
            existing_modules=[],
            language=language,
        )["prompt"]
        example = _extract_json_example_block(prompt, marker)
        parsed = json.loads(example)  # 骨架非法（如含 "a" | "b" 写法）会在此直接失败
        assert isinstance(parsed, dict)
        modules = parsed["modules"]
        assert isinstance(modules, list) and modules
        module = modules[0]
        assert module["advice"] in ("create", "review")
        assert module["requirements"][0]["priority"] in ("P0", "P1", "P2")
        assert " | " not in example


def test_build_split_prompt_output_discipline_and_enum_notes() -> None:
    """WHTEST-t-1104：提示词包含输出纪律文案与枚举取值说明（zh/en）。"""
    _, _, ai_prompts, _ = _load_plugin_modules()

    zh = ai_prompts.build_split_prompt(
        doc_name="示例需求文档", doc_type="PRD", text="正文", existing_modules=[], language="zh"
    )["prompt"]
    assert "输出必须是严格合法 JSON" in zh
    assert "严禁出现未转义的半角双引号" in zh
    assert "全角引号『』" in zh
    assert "不要 markdown 代码围栏" in zh
    assert 'advice 取 "create" / "review" 之一' in zh
    assert 'priority 取 "P0" / "P1" / "P2" 之一' in zh

    en = ai_prompts.build_split_prompt(
        doc_name="sample doc", doc_type="PRD", text="body", existing_modules=[], language="en"
    )["prompt"]
    assert "strictly valid JSON" in en
    assert "unescaped ASCII double quotes" in en
    assert "full-width quotes" in en
    assert "markdown code fences" in en
    assert 'advice takes one of "create" / "review"' in en
    assert 'priority takes one of "P0" / "P1" / "P2"' in en


def test_other_prompt_json_skeletons_are_valid_json() -> None:
    """WHTEST-t-1104：同款非法写法（changeType / conclusion / result / severity）一并修复为合法 JSON。"""
    _, _, ai_prompts, _ = _load_plugin_modules()

    cases: list[tuple[str, str, str]] = []
    for lang in ("zh", "en"):
        incr = ai_prompts.build_incremental_split_prompt(
            doc_name="文档",
            doc_type="PRD",
            from_version="V1",
            to_version="V2",
            base_pv_name="PV-1",
            target_pv_name="PV-2",
            doc_diff={"addedLines": 1, "removedLines": 0},
            changed_sections_text="",
            existing_modules=[],
            language=lang,
        )["prompt"]
        incr_marker = (
            "请严格输出以下 JSON 结构（简体中文）"
            if lang == "zh"
            else "Return ONLY JSON matching this schema:"
        )
        cases.append((f"incremental-{lang}", incr, incr_marker))

        review = ai_prompts.build_doc_review_prompt(
            doc_name="文档",
            doc_type="PRD",
            version_label="V1",
            text="正文",
            module_count=1,
            req_count=1,
            language=lang,
        )["prompt"]
        review_marker = "严格输出以下 JSON 结构" if lang == "zh" else "Return JSON ONLY:"
        cases.append((f"doc-review-{lang}", review, review_marker))

        single = ai_prompts.build_single_dim_review_prompt(
            doc_name="文档",
            doc_type="PRD",
            version_label="V1",
            text="正文",
            module_count=1,
            req_count=1,
            dimension={"name": "完整性"},
            language=lang,
        )["prompt"]
        single_marker = (
            "请严格输出以下 JSON 结构（issues 最多 8 条"
            if lang == "zh"
            else "Return JSON ONLY with this exact structure (at most 8 issues):"
        )
        cases.append((f"single-dim-{lang}", single, single_marker))

    for label, prompt, marker in cases:
        example = _extract_json_example_block(prompt, marker)
        parsed = json.loads(example)
        assert isinstance(parsed, dict), label
        assert " | " not in example, label


def test_extract_json_object_repairs_cjk_adjacent_quotes() -> None:
    """WHTEST-t-1104：字符串值内 CJK 邻接的裸半角双引号受控修复后可正常解析，并带 jsonRepaired 打标。"""
    _, _, ai_prompts, _ = _load_plugin_modules()

    bad = (
        '{"modules":[{"name":"登录","description":"支持"记住我"功能","confidence":92,'
        '"advice":"create","requirements":[{"title":"记住登录态",'
        '"description":"勾选后"7天"内免登录","priority":"P1","acceptanceCriteria":[]}]}]}'
    )
    obj, truncated_repaired = ai_prompts.extract_json_object_ex(bad)
    assert truncated_repaired is False
    assert obj.get("jsonRepaired") is True
    assert obj["modules"][0]["description"] == '支持"记住我"功能'

    mods = ai_prompts.parse_split_ai_response(bad)
    assert len(mods) == 1
    assert mods[0]["name"] == "登录"
    assert mods[0]["requirements"][0]["description"] == '勾选后"7天"内免登录'


def test_extract_json_object_keeps_unrepairable_json_invalid() -> None:
    """WHTEST-t-1104：不可修复的非法 JSON 仍按 ai_response_invalid_json 原语义报错。"""
    _, _, ai_prompts, _ = _load_plugin_modules()

    # 纯 ASCII 上下文的裸引号不属于受控修复范围，保持原语法错误语义
    ascii_quotes = (
        '{"modules":[{"name":"安全边界","description":"sandbox="allow-scripts" 且禁止写盘",'
        '"confidence":95,"advice":"create","requirements":[]}]}'
    )
    with pytest.raises(ai_prompts.AiResponseParseError) as err_ascii:
        ai_prompts.extract_json_object_ex(ascii_quotes)
    assert err_ascii.value.code == "ai_response_invalid_json"
    assert "语法无效" in str(err_ascii.value)

    # 修复后仍无法闭合的 CJK 裸引号：保留原错误码与语义
    unclosed = '{"modules":[{"name":"登录","description":"中文"未闭合}'
    with pytest.raises(ai_prompts.AiResponseParseError) as err_unclosed:
        ai_prompts.extract_json_object_ex(unclosed)
    assert err_unclosed.value.code == "ai_response_invalid_json"


# ---------- End-to-End Integration with PlatformRuntime & T1 Subprocess ----------


def _bootstrap_project_with_requirements(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[PlatformRuntime, TestClient, str, str, str]:
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))

    rt = PlatformRuntime(
        plugins_dir=tmp_path / "plugins",
        bundled_plugins_dir=REPO_ROOT / "bundled-plugins",
    )
    assert PLUGIN_ID in rt.bundled_plugin_ids

    client = TestClient(create_app(rt, require_auth=True))
    client.__enter__()
    admin_login = client.post(
        "/api/v1/auth/login",
        json={
            "email": "admin@admin.com",
            "password": os.environ.get("WHARTTEST_ADMIN_PASSWORD", "123456"),
        },
    )
    assert admin_login.status_code == 200, admin_login.text

    # 1. Bundled defaults: installed, disabled, cannot uninstall
    market = client.get("/api/v1/market/plugins?view=market")
    assert market.status_code == 200
    items = {i["pluginId"]: i for i in market.json()["items"]}
    assert PLUGIN_ID in items
    assert items[PLUGIN_ID]["bundled"] is True
    assert items[PLUGIN_ID]["installed"] is True
    assert items[PLUGIN_ID]["enabled"] is True
    assert items[PLUGIN_ID]["canUninstall"] is False

    un = client.post(f"/api/v1/plugins/{PLUGIN_ID}/uninstall", json={"retention": "keep"})
    assert un.status_code == 400 and un.json()["code"] == "bundled_uninstall_forbidden"

    # 2. Enable plugin
    en = client.post(f"/api/v1/plugins/{PLUGIN_ID}/enable")
    assert en.status_code == 200, en.text
    assert en.json()["state"] == "active"

    # 3. Create project + opt-in requirements plugin + create 2 real project versions
    proj_resp = client.post("/api/v1/projects", json={"name": "电商中台", "key": "ecom-req"})
    assert proj_resp.status_code == 200, proj_resp.text
    proj_id = proj_resp.json()["id"]

    sel_resp = client.post(f"/api/v1/projects/{proj_id}/select")
    assert sel_resp.status_code == 200

    pol_resp = client.put(
        f"/api/v1/projects/{proj_id}/policy",
        json={
            "plugins": {
                "mode": "all",
                "pluginRules": {PLUGIN_ID: {"enabled": True, "access": "full"}},
            }
        },
    )
    assert pol_resp.status_code == 200, pol_resp.text

    v1_resp = client.post(f"/api/v1/projects/{proj_id}/versions", json={"name": "v1.0.0"})
    v2_resp = client.post(f"/api/v1/projects/{proj_id}/versions", json={"name": "v2.0.0"})
    assert v1_resp.status_code == 201, v1_resp.text
    assert v2_resp.status_code == 201, v2_resp.text
    v1_body = v1_resp.json()
    v2_body = v2_resp.json()
    v1_id = (v1_body.get("item") or v1_body)["id"]
    v2_id = (v2_body.get("item") or v2_body)["id"]

    return rt, client, proj_id, v1_id, v2_id


def test_requirements_plugin_e2e_lifecycle_versions_diff_reviews_and_security(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rt, client, proj_id, v1_id, v2_id = _bootstrap_project_with_requirements(tmp_path, monkeypatch)
    try:
        # 1. Verify composition emits project slots; the overview card slot is retired
        # (概览改由基座绘制图表卡，插件经 overview.metrics 供数——前端插件契约 §4.2 / §9)
        comp = client.get(f"/api/ui/composition?projectId={proj_id}")
        assert comp.status_code == 200, comp.text
        slots = comp.json()["slots"]
        nav_ids = [s["id"] for s in slots.get("project.nav.item", [])]
        page_ids = [s["id"] for s in slots.get("project.page.route", [])]
        assert f"{PLUGIN_ID}.nav" in nav_ids
        assert f"{PLUGIN_ID}.page" in page_ids
        assert "project.overview.card" not in slots

        # Verify AgentScope read-only aiTools registered
        tool_names = {entry["name"] for entry in PLATFORM_TOOL_REGISTRY.as_entries()}
        assert "wharttest__plugin_com_wharttest_requirements__list_requirements" in tool_names
        assert "wharttest__plugin_com_wharttest_requirements__list_requirement_documents" in tool_names
        assert "wharttest__plugin_com_wharttest_requirements__get_requirement_detail" in tool_names

        # Verify UI assets served
        asset = client.get(f"/api/v1/plugin-assets/{PLUGIN_ID}/0.1.0/frontend/index.html")
        assert asset.status_code == 200 and 'id="root"' in asset.text

        # 2. Import real .docx bound to project version v1.0.0
        docx_v1 = _make_sample_docx_bytes()
        imp1 = client.post(
            f"/api/v1/x/{PLUGIN_ID}/documents/import",
            json={
                "filename": "user-center-v1.docx",
                "fileBase64": base64.b64encode(docx_v1).decode("ascii"),
                "name": "用户中心 2.0",
                "docType": "PRD",
                "versionLabel": "v1.0",
                "projectVersionId": v1_id,
                "projectVersionName": "v1.0.0",
                "autoSplitModules": True,
                "autoSplitRequirements": True,
            },
        )
        assert imp1.status_code == 200, imp1.text
        imp1_data = imp1.json()
        assert imp1_data["ok"] is True
        assert imp1_data["createdModules"] == 2
        assert imp1_data["createdRequirements"] == 2
        doc1_id = imp1_data["document"]["id"]

        # 3. Import real .md bound to project version v2.0.0
        md_v2 = "# 支付中心\n## 退款流程\n### 原路退回 P0\n- 7天内原路退回至支付渠道\n".encode()
        imp2 = client.post(
            f"/api/v1/x/{PLUGIN_ID}/documents/import",
            json={
                "filename": "pay.md",
                "fileBase64": base64.b64encode(md_v2).decode("ascii"),
                "name": "支付中心",
                "docType": "SRS",
                "versionLabel": "v1.0",
                "projectVersionId": v2_id,
                "projectVersionName": "v2.0.0",
            },
        )
        assert imp2.status_code == 200 and imp2.json()["ok"] is True

        # 4. Verify strict projectVersionId scoping
        docs_v1 = client.post(
            f"/api/v1/x/{PLUGIN_ID}/documents/list", json={"projectVersionId": v1_id}
        ).json()
        docs_v2 = client.post(
            f"/api/v1/x/{PLUGIN_ID}/documents/list", json={"projectVersionId": v2_id}
        ).json()
        docs_all = client.post(f"/api/v1/x/{PLUGIN_ID}/documents/list", json={}).json()
        assert [d["name"] for d in docs_v1["items"]] == ["用户中心 2.0"]
        assert [d["name"] for d in docs_v2["items"]] == ["支付中心"]
        assert docs_all["total"] == 2

        reqs_v1 = client.post(
            f"/api/v1/x/{PLUGIN_ID}/requirements/list", json={"projectVersionId": v1_id}
        ).json()
        assert reqs_v1["total"] == 2
        first_req_id = reqs_v1["items"][0]["id"]

        # 5. Upload new .docx version & verify real diff + byte-exact chunked download
        docx_v2 = _make_sample_docx_bytes(
            extra_bullet="支持 +86 / +1 / +852 / +44 国际区号与短信通道降级重试"
        )
        up = client.post(
            f"/api/v1/x/{PLUGIN_ID}/documents/upload-version",
            json={
                "documentId": doc1_id,
                "filename": "user-center-v1.1.docx",
                "fileBase64": base64.b64encode(docx_v2).decode("ascii"),
                "versionLabel": "v1.1",
                "changeNote": "补充英国区号与通道降级",
            },
        )
        assert up.status_code == 200, up.text
        assert up.json()["ok"] is True
        assert up.json()["versionLabel"] == "v1.1"
        assert up.json()["changeRatio"] > 0

        diff_res = client.post(
            f"/api/v1/x/{PLUGIN_ID}/documents/diff", json={"documentId": doc1_id}
        ).json()
        assert diff_res["ok"] is True
        assert diff_res["diff"]["addedLines"] > 0

        # Chunked download matches uploaded docx_v2 byte-for-byte
        dl = client.post(
            f"/api/v1/x/{PLUGIN_ID}/documents/download",
            json={"documentId": doc1_id, "offset": 0, "chunkBytes": 128 * 1024},
        ).json()
        assert dl["ok"] is True and dl["eof"] is True
        assert base64.b64decode(dl["dataBase64"]) == docx_v2

        # 6. Document AI review apply (finishes as reviewed, no human confirm step) -> issue convert to requirement
        prep_rev = client.post(
            f"/api/v1/x/{PLUGIN_ID}/ai/prepare-doc-review",
            json={"documentId": doc1_id, "language": "zh"},
        ).json()
        assert prep_rev["ok"] is True and "用户中心 2.0" in prep_rev["prompt"]

        apply_rev = client.post(
            f"/api/v1/x/{PLUGIN_ID}/documents/review/apply-ai",
            json={
                "documentId": doc1_id,
                "model": "deepseek-chat",
                "rawText": (
                    '{"conclusion":"pass_with_issues","summary":"发现1项安全缺口",'
                    '"checklist":[{"item":"权限与安全","result":"warn","note":"缺限流"}],'
                    '"issues":[{"title":"补充短信限流策略","location":"登录鉴权","severity":"high",'
                    '"description":"缺少单IP限流","suggestion":"每分钟不超过10次","checkItem":"权限与安全"}]}'
                ),
            },
        ).json()
        assert apply_rev["ok"] is True
        # WHTEST-1198: 人工确认流程已移除，AI 评审落库即「已评审」，不再有待确认中间态。
        assert apply_rev["document"]["reviewStatus"] == "approved"
        issue_id = apply_rev["issues"][0]["id"]

        conv = client.post(
            f"/api/v1/x/{PLUGIN_ID}/documents/review/issue-to-req",
            json={"issueId": issue_id},
        ).json()
        assert conv["ok"] is True
        assert conv["requirement"]["title"] == "补充短信限流策略"

        # 7. Requirement update, batch assign_version, archive/restore, overview
        upd = client.post(
            f"/api/v1/x/{PLUGIN_ID}/requirements/update",
            json={"id": first_req_id, "priority": "P0", "reviewStatus": "approved"},
        ).json()
        assert upd["ok"] is True and len(upd["requirement"]["history"]) >= 2

        batch_v2 = client.post(
            f"/api/v1/x/{PLUGIN_ID}/requirements/batch",
            json={
                "ids": [first_req_id],
                "batchAction": "assign_version",
                "projectVersionId": v2_id,
                "projectVersionName": "v2.0.0",
            },
        ).json()
        assert batch_v2["ok"] is True and batch_v2["affected"] == 1
        got_v2 = client.get(
            f"/api/v1/x/{PLUGIN_ID}/requirements/get", params={"id": first_req_id}
        ).json()["requirement"]
        assert got_v2["projectVersionId"] == v2_id and got_v2["projectVersionName"] == "v2.0.0"

        # Restore back to v1_id for the v1 overview check below
        batch_v1 = client.post(
            f"/api/v1/x/{PLUGIN_ID}/requirements/batch",
            json={
                "ids": [first_req_id],
                "batchAction": "assign_version",
                "projectVersionId": v1_id,
                "projectVersionName": "v1.0.0",
            },
        ).json()
        assert batch_v1["ok"] is True and batch_v1["affected"] == 1

        ov = client.post(
            f"/api/v1/x/{PLUGIN_ID}/overview", json={"projectVersionId": v1_id}
        ).json()
        assert ov["ok"] is True and ov["documentCount"] == 1 and ov["requirements"]["activeTotal"] == 3
        assert ov["approvedDocCount"] == 1 and ov["docReviewRate"] == 100

        # 8. Security: forged `_host.projectId` cannot escape active project scope!
        forged = client.post(
            f"/api/v1/x/{PLUGIN_ID}/documents/list",
            json={"_host": {"tenantId": "t-1", "projectId": "other-project-999"}},
        ).json()
        assert forged["ok"] is True
        assert forged["total"] == 2  # still current proj_id, forged _host stripped!

        # 9. Verify GET query-param read path & project readonly policy
        get_reqs = client.get(
            f"/api/v1/x/{PLUGIN_ID}/requirements/list",
            params={"projectVersionId": v1_id, "archived": "0", "page": "1", "pageSize": "10"},
        )
        assert get_reqs.status_code == 200 and get_reqs.json()["total"] == 3

        client.put(
            f"/api/v1/projects/{proj_id}/policy",
            json={
                "plugins": {
                    "mode": "all",
                    "pluginRules": {PLUGIN_ID: {"enabled": True, "access": "readonly"}},
                }
            },
        )
        assert client.get(f"/api/v1/x/{PLUGIN_ID}/documents/list").status_code == 200
        # WHTEST-1470：读写档位下线——legacy readonly 规则收敛为 full，写放行；
        # 未勾选（enabled=false / deny）才是禁用通道（下方 RBAC 用例覆盖）。
        assert (
            client.post(f"/api/v1/x/{PLUGIN_ID}/requirements/create", json={"title": "只读已收敛为读写"}).status_code
            == 200
        )
        # Restore full access for RBAC check below
        client.put(
            f"/api/v1/projects/{proj_id}/policy",
            json={
                "plugins": {
                    "mode": "all",
                    "pluginRules": {PLUGIN_ID: {"enabled": True, "access": "full"}},
                }
            },
        )

        # 10. Security: read-only member (`project.view` only) can read, denied 403 on write!
        role_resp = client.post(
            "/api/v1/roles",
            json={"name": "需求只读", "code": "req_viewer", "permissions": ["project.view"]},
        )
        assert role_resp.status_code == 200, role_resp.text
        invited = client.post(
            "/api/v1/users/invite",
            json={
                "displayName": "Viewer",
                "email": "req-viewer@example.com",
                "role": "req_viewer",
                "initialPassword": "ViewerPassword@2026",
            },
        )
        assert invited.status_code == 200, invited.text
        viewer_uid = invited.json()["id"]
        add_mem = client.post(
            f"/api/v1/projects/{proj_id}/members",
            json={
                "userId": viewer_uid,
                "name": "Viewer",
                "email": "req-viewer@example.com",
                "role": "req_viewer",
            },
        )
        assert add_mem.status_code == 200, add_mem.text

        # Switch session on the same ASGI event loop to verify RBAC for read-only member
        login_res = client.post(
            "/api/v1/auth/login",
            json={"email": "req-viewer@example.com", "password": "ViewerPassword@2026"},
        )
        assert login_res.status_code == 200, login_res.text
        assert client.post(f"/api/v1/projects/{proj_id}/select").status_code == 200
        assert client.get(f"/api/v1/x/{PLUGIN_ID}/documents/list").status_code == 200
        denied_write = client.post(
            f"/api/v1/x/{PLUGIN_ID}/requirements/create",
            json={"title": "越权创建"},
        )
        assert denied_write.status_code == 403, denied_write.text

        # Switch back to admin session
        assert (
            client.post(
                "/api/v1/auth/login",
                json={"email": "admin@admin.com", "password": os.environ.get("WHARTTEST_ADMIN_PASSWORD", "123456")},
            ).status_code
            == 200
        )

        # 11. Bridge AI limits are model-driven (WHTEST-848) and stay generous for long PRDs
        monkeypatch.delenv("WHARTTEST_BRIDGE_AI_MAX_PROMPT_CHARS", raising=False)
        limits = resolve_bridge_ai_limits({"contextWindow": "128K"})
        assert limits.max_prompt_chars >= 32000
        assert limits.max_output_tokens >= 4096

        # 12. Disable cleanly removes plugin & aiTools
        dis = client.post(f"/api/v1/plugins/{PLUGIN_ID}/disable")
        assert dis.status_code == 200 and dis.json()["state"] == "disabled"
        tool_names_after = {entry["name"] for entry in PLATFORM_TOOL_REGISTRY.as_entries()}
        assert "wharttest__plugin_com_wharttest_requirements__list_requirements" not in tool_names_after
    finally:
        client.__exit__(None, None, None)


def test_import_heading_level_preview_and_selective_module_import(tmp_path: Path) -> None:
    """Verify multi-level SRS heading-level switching, boilerplate tagging, and selective import."""
    parser_mod, _diff_mod, _ai_mod, store_mod = _load_plugin_modules()
    worker_mod = _load_worker_module()

    def _build_docx(paragraphs: list[tuple[str | None, str]]) -> bytes:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr(
                "[Content_Types].xml",
                '<?xml version="1.0" encoding="UTF-8"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="xml" ContentType="application/xml"/></Types>',
            )
            zf.writestr(
                "word/styles.xml",
                '<?xml version="1.0" encoding="UTF-8"?><w:styles xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:style w:type="paragraph" w:styleId="Heading1"><w:name w:val="heading 1"/></w:style><w:style w:type="paragraph" w:styleId="Heading2"><w:name w:val="heading 2"/></w:style><w:style w:type="paragraph" w:styleId="Heading3"><w:name w:val="heading 3"/></w:style></w:styles>',
            )
            body = []
            for style, text in paragraphs:
                ppr = f'<w:pPr><w:pStyle w:val="{style}"/></w:pPr>' if style else ""
                body.append(f"<w:p>{ppr}<w:r><w:t>{text}</w:t></w:r></w:p>")
            zf.writestr(
                "word/document.xml",
                '<?xml version="1.0" encoding="UTF-8"?><w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body>'
                + "".join(body)
                + "</w:body></w:document>",
            )
        return buf.getvalue()

    srs_docx = _build_docx(
        [
            ("Heading1", "1 引言"),
            (None, "本文档描述系统需求规格说明书的编写目的。"),
            ("Heading1", "2 术语与缩写"),
            (None, "- SRS：软件需求规格说明书"),
            ("Heading1", "3 功能需求"),
            ("Heading2", "3.1 登录鉴权"),
            ("Heading3", "3.1.1 手机号验证码登录 P0"),
            (None, "- 支持国际区号校验"),
            (None, "- 验证码 60 秒冷却"),
            ("Heading3", "3.1.2 登录失败锁定 P1"),
            (None, "- 连续失败 5 次锁定 15 分钟"),
            ("Heading2", "3.2 订单中心"),
            ("Heading3", "3.2.1 订单超时自动关单 P0"),
            (None, "- 15 分钟未支付自动关单并释放库存"),
        ]
    )

    # Smart auto-level: 1 functional H1 (3 功能需求) + 2 H2 -> automatically picks H2!
    parsed_auto = parser_mod.parse_document_bytes("需求规格说明书V1.0.0.docx", srs_docx)
    assert parsed_auto.stats["activeModuleLevel"] == 2
    assert parsed_auto.stats["headingLevels"] == [
        {"level": 1, "count": 3},
        {"level": 2, "count": 2},
        {"level": 3, "count": 3},
    ]
    assert [m["name"] for m in parsed_auto.modules] == ["3.1 登录鉴权", "3.2 订单中心"]

    # Explicit module_level=1 still surfaces H1 chapters with boilerplate flagged on 引言 / 术语
    parsed_h1 = parser_mod.parse_document_bytes("需求规格说明书V1.0.0.docx", srs_docx, module_level=1)
    assert parsed_h1.stats["activeModuleLevel"] == 1
    assert [m["boilerplate"] for m in parsed_h1.modules] == [True, True, False]

    # Explicit module_level=2 splits directly into 3.1 登录鉴权 (2 reqs) & 3.2 订单中心 (1 req)
    parsed_h2 = parser_mod.parse_document_bytes("需求规格说明书V1.0.0.docx", srs_docx, module_level=2)
    assert parsed_h2.stats["activeModuleLevel"] == 2
    assert [m["name"] for m in parsed_h2.modules] == ["3.1 登录鉴权", "3.2 订单中心"]
    assert [r["title"] for r in parsed_h2.modules[0]["requirements"]] == [
        "3.1.1 手机号验证码登录",
        "3.1.2 登录失败锁定",
    ]

    # End-to-end through RequirementsRuntime: preview -> import only module 0 req 0
    rt = worker_mod.RequirementsRuntime(store_mod.RequirementsStore(tmp_path / "req-select"))
    b64 = base64.b64encode(srs_docx).decode("ascii")
    host = {"tenantId": "t-1", "projectId": "p-srs", "userId": "u-1", "userDisplayName": "Tester"}

    preview = rt.handle_invoke(
        "documents/detect-preview",
        {"_host": host, "filename": "srs.docx", "fileBase64": b64, "moduleLevel": 2},
    )
    assert preview["ok"] is True
    assert preview["activeModuleLevel"] == 2
    assert len(preview["detectedModules"]) == 2
    assert len(preview["detectedModules"][0]["requirements"]) == 2
    assert preview["suggestedVersion"] == "V1"

    imported = rt.handle_invoke(
        "documents/import",
        {
            "_host": host,
            "filename": "srs.docx",
            "fileBase64": b64,
            "name": "需求规格说明书V1.0.0",
            "moduleLevel": 2,
            "selectedModules": [{"moduleIndex": 0, "reqIndices": [0]}],
        },
    )
    assert imported["ok"] is True
    assert imported["createdModules"] == 1
    assert imported["createdRequirements"] == 1
    # No explicit label -> the document starts at V1
    assert imported["document"]["currentVersion"] == "V1"

    # A new revision of that document is suggested as the next whole number, whatever the diff
    revision_preview = rt.handle_invoke(
        "documents/detect-preview",
        {
            "_host": host,
            "filename": "srs.docx",
            "fileBase64": b64,
            "documentId": imported["document"]["id"],
        },
    )
    assert revision_preview["baseVersionLabel"] == "V1"
    assert revision_preview["suggestedVersion"] == "V2"

    reqs = rt.handle_invoke("requirements/list", {"_host": host})
    assert reqs["total"] == 1
    assert reqs["items"][0]["title"] == "3.1.1 手机号验证码登录"
    assert reqs["items"][0]["moduleName"] == "3.1 登录鉴权"
    # Full document outline sections remain intact for Document Viewer
    doc_detail = rt.handle_invoke(
        "documents/get", {"_host": host, "id": imported["document"]["id"]}
    )["document"]
    assert len(doc_detail["activeVersion"]["outline"]["sections"]) == 8


def test_import_dialog_drops_doc_type_and_functional_marker_ui() -> None:
    """导入弹窗不再有「文档类型」下拉与「非功能」标记（用户裁决）。

    字段、徽标、灰化样式与孤儿键全部下线；模块默认全选，全选 / 清空与已选计数保留。
    解析层（parser.py）与数据层的 boilerplate 标记原样保留，只是 UI 不再展示与筛选。
    """
    # legacy DOM 控制器已 React 化：导入弹窗在 ImportDialog.tsx（页面壳 RequirementsApp.tsx 挂载），
    # 样式迁到 styles/requirements.css。
    app_tsx = (REQ_PLUGIN_DIR / "frontend" / "src" / "pages" / "requirements" / "RequirementsApp.tsx").read_text(encoding="utf-8")
    import_tsx = (REQ_PLUGIN_DIR / "frontend" / "src" / "pages" / "requirements" / "components" / "ImportDialog.tsx").read_text(encoding="utf-8")
    ui_i18n = (REQ_PLUGIN_DIR / "frontend" / "src" / "i18n" / "copies.js").read_text(encoding="utf-8")
    ui_css = (REQ_PLUGIN_DIR / "frontend" / "src" / "styles" / "requirements.css").read_text(encoding="utf-8")

    assert "<ImportDialog" in app_tsx
    for gone in (
        "importDocType",
        "hasFunctional",
        "onlyFunctional",
        "hasBoilerplate",
        "importBoilerplateTag",
        "importSelectFunctional",
        "is-muted",
    ):
        assert gone not in import_tsx
    for gone in ("docTypes:", "docType:", "importSelectFunctional:", "importBoilerplateTag:"):
        assert gone not in ui_i18n
    assert ".imp-mod-name.is-muted" not in ui_css
    # 模块勾选、全选 / 清空与已选计数保留（默认全选）
    assert "imp-mod-name" in import_tsx
    assert "importSelectSummary(" in import_tsx
    assert "importSelectAll:" in ui_i18n and "importSelectNone:" in ui_i18n


def test_h4_split_keeps_functional_headings_that_merely_contain_boilerplate_words(tmp_path: Path) -> None:
    """ONES WHTEST-910: deep (H4) functional modules must not be tagged 非功能 by a bare keyword match."""
    parser_mod, _diff_mod, _ai_mod, store_mod = _load_plugin_modules()
    worker_mod = _load_worker_module()

    # 1. Boilerplate detection compares the whole (number-stripped) heading, not substrings
    for title in (
        "1 引言",
        "2 术语与缩写",
        "修订记录",
        "目录",
        "1.1 项目背景",
        "第3章 术语",
        "一、前言",
        "附录A 数据字典",
        "目的与范围",
        "Table of Contents",
        # WHTEST-1101: generic suffixes / background qualifiers are still whole-heading boilerplate
        "修订记录表",
        "版本历史记录",
        "变更记录说明",
        "参考资料清单",
        "1.2 行业背景",
        "公司背景",
        "技术背景",
    ):
        assert parser_mod._is_boilerplate_heading(title) is True, title
    for title in (
        "3 功能需求",
        "2.1.2 背景音乐设置",
        "2.1.3 流程定义",
        "自定义流程",
        "2.2.2 商品目录浏览",
        "数据目录",
        "指标定义",
        "术语管理",
        "版本历史对比",
        "登录背景图上传",
    ):
        assert parser_mod._is_boilerplate_heading(title) is False, title

    # 2. Splitting a 5-level document at H4 keeps every functional H4 module selected
    md = (
        "# 需求规格说明书\n\n"
        "## 1 引言\n\n编写目的说明。\n\n"
        "## 1.1 术语与缩写\n\n- SRS：软件需求规格说明书\n\n"
        "## 2 功能需求\n\n概述。\n\n"
        "### 2.1 用户中心\n\n模块概述。\n\n"
        "#### 2.1.1 用户信息管理\n\n- 支持修改头像\n- 支持修改昵称\n\n"
        "#### 2.1.2 背景音乐设置\n\n- 支持选择背景音乐\n- 支持音量调节\n\n"
        "#### 2.1.3 流程定义\n\n##### 2.1.3.1 自定义流程\n\n- 拖拽编排节点\n\n"
        "##### 2.1.3.2 流程发布\n\n- 发布后生效\n\n"
        "### 2.2 订单中心\n\n订单概述。\n\n"
        "#### 2.2.1 订单创建\n\n- 支持购物车结算\n- 支持优惠券\n\n"
        "#### 2.2.2 商品目录浏览\n\n- 按分类浏览\n"
    ).encode()

    parsed_h2 = parser_mod.parse_document_bytes("需求规格说明书.md", md, module_level=2)
    # True boilerplate chapters are still flagged at shallow levels
    assert [m["boilerplate"] for m in parsed_h2.modules] == [True, True, False]

    parsed_h4 = parser_mod.parse_document_bytes("需求规格说明书.md", md, module_level=4)
    assert parsed_h4.stats["activeModuleLevel"] == 4
    assert [lv["level"] for lv in parsed_h4.stats["headingLevels"]] == [1, 2, 3, 4, 5]
    assert [m["name"] for m in parsed_h4.modules] == [
        "2.1.1 用户信息管理",
        "2.1.2 背景音乐设置",
        "2.1.3 流程定义",
        "2.2.1 订单创建",
        "2.2.2 商品目录浏览",
    ]
    assert [m["boilerplate"] for m in parsed_h4.modules] == [False] * 5
    assert [r["title"] for r in parsed_h4.modules[2]["requirements"]] == ["2.1.3.1 自定义流程", "2.1.3.2 流程发布"]

    # 3. The import preview the UI consumes reports the same, so every H4 module is pre-selected
    rt = worker_mod.RequirementsRuntime(store_mod.RequirementsStore(tmp_path / "req-h4-split"))
    host = {"tenantId": "t-1", "projectId": "p-h4", "userId": "u-1", "userDisplayName": "Tester"}
    b64 = base64.b64encode(md).decode("ascii")
    preview = rt.handle_invoke(
        "documents/detect-preview",
        {"_host": host, "filename": "需求规格说明书.md", "fileBase64": b64, "moduleLevel": 4},
    )
    assert preview["activeModuleLevel"] == 4
    assert len(preview["detectedModules"]) == 5
    assert [m["boilerplate"] for m in preview["detectedModules"]] == [False] * 5
    assert [m["name"] for m in preview["detectedModules"]] == [m["name"] for m in parsed_h4.modules]

    imported = rt.handle_invoke(
        "documents/import",
        {
            "_host": host,
            "filename": "需求规格说明书.md",
            "fileBase64": b64,
            "name": "需求规格说明书",
            "moduleLevel": 4,
            "autoSplitRequirements": False,
            "selectedModules": [{"moduleIndex": i} for i in range(5)],
        },
    )
    assert imported["createdModules"] == 5
    mods = imported["document"]["modules"]
    assert [m["name"] for m in mods] == ["2.1.1 用户信息管理", "2.1.2 背景音乐设置", "2.1.3 流程定义", "2.2.1 订单创建", "2.2.2 商品目录浏览"]


def test_duplicate_deep_headings_split_into_parent_prefixed_modules(tmp_path: Path) -> None:
    """ONES WHTEST-910: same-named deep headings are all kept, told apart by their parent heading path."""
    parser_mod, _diff_mod, _ai_mod, store_mod = _load_plugin_modules()
    worker_mod = _load_worker_module()

    md = (
        "# 系统需求规格说明书\n\n"
        "## 2 功能需求\n\n概述。\n\n"
        "### 用户信息管理\n\n"
        "#### 功能描述\n\n支持修改头像与昵称。\n\n"
        "#### 业务规则\n\n- 昵称 2-20 字\n- 头像不超过 2MB\n\n"
        "### 背景音乐设置\n\n"
        "#### 功能描述\n\n支持选择登录背景音乐。\n\n"
        "#### 业务规则\n\n- 背景音乐默认关闭\n- 仅移动端生效\n\n"
        "### 用户信息管理\n\n"
        "#### 功能描述\n\n支持批量导入用户信息。\n\n"
        "## 3 数据需求\n\n"
        "### 用户信息管理\n\n"
        "#### 功能描述\n\n用户信息数据字典说明。\n\n"
        "#### 验收标准\n\n- 字段完整率 100%\n"
    ).encode()

    parsed = parser_mod.parse_document_bytes("需求规格说明书.md", md, module_level=4)
    assert parsed.stats["activeModuleLevel"] == 4
    # 7 H4 headings -> 7 modules (none dropped): the first same-named heading keeps its bare name, the
    # repeats get their parent path (widened while still clashing); unique headings stay bare.
    assert [m["name"] for m in parsed.modules] == [
        "功能描述",
        "业务规则",
        "背景音乐设置 / 功能描述",
        "背景音乐设置 / 业务规则",
        "2 功能需求 / 用户信息管理 / 功能描述",
        "3 数据需求 / 用户信息管理 / 功能描述",
        "验收标准",
    ]
    # Each module keeps its own chapter: line ranges and extracted requirements stay per-section
    assert [m["lineStart"] for m in parsed.modules] == sorted(m["lineStart"] for m in parsed.modules)
    assert parsed.modules[2]["requirements"][0]["description"] == "支持选择登录背景音乐。"
    assert [r["title"] for r in parsed.modules[3]["requirements"]] == ["背景音乐默认关闭", "仅移动端生效"]
    assert parsed.modules[4]["requirements"][0]["description"] == "支持批量导入用户信息。"

    rt = worker_mod.RequirementsRuntime(store_mod.RequirementsStore(tmp_path / "req-dup-h4"))
    host = {"tenantId": "t-1", "projectId": "p-dup", "userId": "u-1", "userDisplayName": "Tester"}
    b64 = base64.b64encode(md).decode("ascii")

    preview = rt.handle_invoke(
        "documents/detect-preview",
        {"_host": host, "filename": "需求规格说明书.md", "fileBase64": b64, "moduleLevel": 4},
    )
    assert len(preview["detectedModules"]) == 7
    assert [m["name"] for m in preview["detectedModules"]] == [m["name"] for m in parsed.modules]

    imported = rt.handle_invoke(
        "documents/import",
        {
            "_host": host,
            "filename": "需求规格说明书.md",
            "fileBase64": b64,
            "name": "需求规格说明书",
            "moduleLevel": 4,
            "autoSplitRequirements": False,
            "selectedModules": [{"moduleIndex": i} for i in range(7)],
        },
    )
    assert imported["createdModules"] == 7
    mods = imported["document"]["modules"]
    assert [m["name"] for m in mods] == [m["name"] for m in parsed.modules]

    # AI split scoped to one parent-prefixed module slices only that module's chapter (not the first
    # same-named heading), and the all-modules scope covers every duplicated module
    bg_mod = mods[2]
    assert bg_mod["name"] == "背景音乐设置 / 功能描述"
    prep_one = rt.handle_invoke(
        "ai/prepare-split",
        {"_host": host, "documentId": imported["document"]["id"], "moduleId": bg_mod["id"], "language": "zh"},
    )
    assert prep_one["targetModules"] == ["背景音乐设置 / 功能描述"]
    assert "支持选择登录背景音乐" in prep_one["prompt"]
    assert "支持修改头像与昵称" not in prep_one["prompt"]
    assert "支持批量导入用户信息" not in prep_one["prompt"]

    prep_all = rt.handle_invoke(
        "ai/prepare-split",
        {"_host": host, "documentId": imported["document"]["id"], "language": "zh"},
    )
    assert prep_all["targetModules"] == [m["name"] for m in mods]
    for snippet in ("支持修改头像与昵称", "支持选择登录背景音乐", "支持批量导入用户信息", "用户信息数据字典说明"):
        assert snippet in prep_all["prompt"], snippet

    # Incremental (new version) split for the same module also stays inside its chapter
    md_v2 = md + "\n#### 业务规则\n\n- 背景音乐音量可调节\n".encode()
    up = rt.handle_invoke(
        "documents/upload-version",
        {
            "_host": host,
            "documentId": imported["document"]["id"],
            "filename": "需求规格说明书-v2.md",
            "fileBase64": base64.b64encode(md_v2).decode("ascii"),
            "versionLabel": "v1.1",
            "moduleLevel": 4,
            "autoSplitNewModules": True,
            "autoSplitRequirements": False,
        },
    )
    assert up["ok"] is True
    # Only the genuinely new heading is added; the 7 same-named modules keep their names, nothing is duplicated
    assert up["addedModules"] == 1
    assert [m["name"] for m in up["document"]["modules"]][-1] == "用户信息管理 / 业务规则"
    assert [m["name"] for m in up["document"]["modules"]][:7] == [m["name"] for m in mods]

    bg_mod_v2 = next(m for m in up["document"]["modules"] if m["name"] == "背景音乐设置 / 功能描述")
    prep_inc = rt.handle_invoke(
        "ai/prepare-split",
        {
            "_host": host,
            "documentId": imported["document"]["id"],
            "moduleId": bg_mod_v2["id"],
            "mode": "incremental",
            "language": "zh",
        },
    )
    assert prep_inc["mode"] == "incremental"
    assert prep_inc["targetModules"] == ["背景音乐设置 / 功能描述"]


def test_docx_skips_toc_extracts_embedded_images_and_table_ac(tmp_path: Path) -> None:
    """Verify Word TOC entries are excluded, embedded PNGs are saved project-scoped, and table AC is clean."""
    parser_mod, _diff_mod, _ai_mod, store_mod = _load_plugin_modules()
    worker_mod = _load_worker_module()

    tiny_png = (
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
        b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc```\x00\x00"
        b"\x00\x04\x00\x01\xf6\x178U\x00\x00\x00\x00IEND\xaeB`\x82"
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(
            "[Content_Types].xml",
            '<?xml version="1.0" encoding="UTF-8"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="xml" ContentType="application/xml"/><Default Extension="png" ContentType="image/png"/></Types>',
        )
        zf.writestr(
            "word/styles.xml",
            '<?xml version="1.0" encoding="UTF-8"?><w:styles xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            '<w:style w:type="paragraph" w:styleId="2"><w:name w:val="heading 1"/><w:pPr><w:outlineLvl w:val="0"/></w:pPr></w:style>'
            '<w:style w:type="paragraph" w:styleId="3"><w:name w:val="heading 2"/><w:pPr><w:outlineLvl w:val="1"/></w:pPr></w:style>'
            '<w:style w:type="paragraph" w:styleId="4"><w:name w:val="heading 3"/><w:pPr><w:outlineLvl w:val="2"/></w:pPr></w:style>'
            '<w:style w:type="paragraph" w:styleId="17"><w:name w:val="toc 3"/></w:style>'
            "</w:styles>",
        )
        zf.writestr(
            "word/_rels/document.xml.rels",
            '<?xml version="1.0" encoding="UTF-8"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId5" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" Target="media/image1.png"/>'
            "</Relationships>",
        )
        zf.writestr("word/media/image1.png", tiny_png)
        zf.writestr(
            "word/document.xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
            'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><w:body>'
            '<w:p><w:r><w:t>目录</w:t></w:r></w:p>'
            '<w:p><w:pPr><w:pStyle w:val="17"/></w:pPr><w:r><w:instrText>PAGEREF _Toc1 \\h</w:instrText></w:r><w:r><w:t>5.1.1 注册账号 5</w:t></w:r></w:p>'
            '<w:p><w:pPr><w:pStyle w:val="2"/></w:pPr><w:r><w:t>目的</w:t></w:r></w:p>'
            '<w:p><w:r><w:t>说明目的</w:t></w:r></w:p>'
            '<w:p><w:pPr><w:pStyle w:val="2"/></w:pPr><w:r><w:t>系统设计方案</w:t></w:r></w:p>'
            '<w:p><w:pPr><w:pStyle w:val="3"/></w:pPr><w:r><w:t>用户注册</w:t></w:r></w:p>'
            '<w:p><w:pPr><w:pStyle w:val="4"/></w:pPr><w:r><w:t>注册账号</w:t></w:r></w:p>'
            '<w:tbl>'
            '<w:tr><w:tc><w:p><w:r><w:t>名称</w:t></w:r></w:p></w:tc><w:tc><w:p><w:r><w:t>注册用户</w:t></w:r></w:p></w:tc></w:tr>'
            '<w:tr><w:tc><w:p><w:r><w:t>输入</w:t></w:r></w:p></w:tc><w:tc><w:p><w:r><w:t>用户名、手机号、验证码</w:t></w:r></w:p></w:tc></w:tr>'
            '<w:tr><w:tc><w:p><w:r><w:t>输出</w:t></w:r></w:p></w:tc><w:tc><w:p><w:r><w:t>注册成功</w:t></w:r></w:p></w:tc></w:tr>'
            '<w:tr><w:tc><w:p><w:r><w:t>备注说明</w:t></w:r></w:p></w:tc><w:tc><w:p><w:r><w:t>无</w:t></w:r></w:p></w:tc></w:tr>'
            '</w:tbl>'
            '<w:p><w:r><w:drawing><a:blip r:embed="rId5"/></w:drawing></w:r></w:p>'
            '<w:p><w:pPr><w:pStyle w:val="3"/></w:pPr><w:r><w:t>用户登录</w:t></w:r></w:p>'
            '<w:p><w:pPr><w:pStyle w:val="4"/></w:pPr><w:r><w:t>账号登录</w:t></w:r></w:p>'
            '<w:p><w:r><w:t>支持手机号和密码登录校验</w:t></w:r></w:p>'
            "</w:body></w:document>",
        )
    docx_bytes = buf.getvalue()

    parsed = parser_mod.parse_document_bytes("srs.docx", docx_bytes)
    assert parsed.stats["skippedToc"] == 1
    assert parsed.stats["images"] == 1
    assert "5.1.1 注册账号 5" not in parsed.text
    assert [m["name"] for m in parsed.modules] == ["用户注册", "用户登录"]
    req0 = parsed.modules[0]["requirements"][0]
    assert req0["title"] == "注册账号"
    assert "plugin-media://" in req0["description"]
    assert any("用户名、手机号、验证码" in ac for ac in req0["acceptanceCriteria"])
    assert not any(ac.startswith("#") or ac == "无" for ac in req0["acceptanceCriteria"])

    rt = worker_mod.RequirementsRuntime(store_mod.RequirementsStore(tmp_path / "req-media"))
    host_a = {"tenantId": "t-1", "projectId": "p-a", "userId": "u-1", "userDisplayName": "A"}
    host_b = {"tenantId": "t-1", "projectId": "p-b", "userId": "u-1", "userDisplayName": "A"}
    imp = rt.handle_invoke(
        "documents/import",
        {"_host": host_a, "filename": "srs.docx", "fileBase64": base64.b64encode(docx_bytes).decode("ascii")},
    )
    assert imp["ok"] is True and imp["createdModules"] == 2 and imp["createdRequirements"] == 2

    sha = parsed.media[0]["sha256"]
    ok_media = rt.handle_invoke("documents/media", {"_host": host_a, "sha256": sha})
    assert ok_media["ok"] is True and ok_media["mimeType"] == "image/png"
    assert base64.b64decode(ok_media["dataBase64"]) == tiny_png

    # Cross-project isolation: project p-b cannot read p-a's image blob
    denied_media = rt.handle_invoke("documents/media", {"_host": host_b, "sha256": sha})
    assert denied_media["ok"] is False and denied_media["code"] == "media_not_found"


def test_modules_only_import_and_module_scoped_ai_split(tmp_path: Path) -> None:
    """Import creates only selected modules (0 reqs); AI split slices module chapters & appends reqs cleanly."""
    _parser_mod, _diff_mod, _ai_mod, store_mod = _load_plugin_modules()
    worker_mod = _load_worker_module()

    md_v1 = (
        "# 修订记录\n"
        "2026-01-01 初稿\n\n"
        "# 用户注册\n"
        "支持手机号和短信验证码注册，同一手机号 60 秒内限发一次。\n\n"
        "# 用户登录\n"
        "支持账号密码与 SSO 单点登录，连续 5 次错误锁定 15 分钟。\n"
    ).encode()

    rt = worker_mod.RequirementsRuntime(store_mod.RequirementsStore(tmp_path / "req-mod-split"))
    host = {"tenantId": "t-1", "projectId": "p-1", "userId": "u-1", "userDisplayName": "Tester"}

    # 1. Import selecting only the 2 functional modules with autoSplitRequirements=False
    imp = rt.handle_invoke(
        "documents/import",
        {
            "_host": host,
            "filename": "spec.md",
            "fileBase64": base64.b64encode(md_v1).decode("ascii"),
            "autoSplitModules": True,
            "autoSplitRequirements": False,
            "selectedModules": [{"moduleIndex": 1}, {"moduleIndex": 2}],
        },
    )
    assert imp["ok"] is True
    assert imp["createdModules"] == 2
    assert imp["createdRequirements"] == 0

    doc_id = imp["document"]["id"]
    doc_detail = rt.handle_invoke("documents/get", {"_host": host, "id": doc_id})["document"]
    mods = doc_detail["modules"]
    assert [m["name"] for m in mods] == ["用户注册", "用户登录"]
    assert all(m["requirementCount"] == 0 for m in mods)

    # 2. AI prepare-split scoped to ALL split modules excludes unchecked boilerplate ("修订记录")
    prep_all = rt.handle_invoke(
        "ai/prepare-split",
        {"_host": host, "documentId": doc_id, "language": "zh"},
    )
    assert prep_all["ok"] is True
    assert prep_all["targetModules"] == ["用户注册", "用户登录"]
    assert "用户注册" in prep_all["prompt"]
    assert "用户登录" in prep_all["prompt"]
    assert "2026-01-01 初稿" not in prep_all["prompt"]

    # 3. AI prepare-split scoped to a SINGLE module slices ONLY that module's chapter text
    reg_mod_id = mods[0]["id"]
    prep_one = rt.handle_invoke(
        "ai/prepare-split",
        {"_host": host, "documentId": doc_id, "moduleId": reg_mod_id, "language": "zh"},
    )
    assert prep_one["ok"] is True
    assert prep_one["targetModules"] == ["用户注册"]
    assert "60 秒内限发一次" in prep_one["prompt"]
    assert "SSO 单点登录" not in prep_one["prompt"]

    # 4. Parse AI output & apply to existing module -> appends requirements without duplicating module
    raw_ai = (
        '{"modules":[{"name":"用户注册","description":"注册流程","confidence":94,"advice":"create",'
        '"requirements":['
        '{"changeType":"added","title":"手机号短信验证码注册","description":"校验手机号格式并下发短信验证码","priority":"P0","acceptanceCriteria":["合法手机号可收到验证码"]},'
        '{"changeType":"added","title":"验证码发送频率限制","description":"单手机号60秒内不可重复发送","priority":"P1","acceptanceCriteria":["60秒内重发返回限流提示"]}'
        "]}]}"
    )
    parsed = rt.handle_invoke(
        "ai/prepare-split",
        {"_host": host, "documentId": doc_id, "moduleId": reg_mod_id, "parseRawText": raw_ai},
    )
    assert parsed["ok"] is True
    assert len(parsed["candidates"]) == 1
    assert parsed["candidates"][0]["alreadyExists"] is True
    assert len(parsed["candidates"][0]["requirements"]) == 2

    applied = rt.handle_invoke(
        "modules/apply-ai-split",
        {"_host": host, "documentId": doc_id, "modules": parsed["candidates"], "createRequirements": True},
    )
    assert applied["ok"] is True
    assert applied["createdModuleCount"] == 0
    assert applied["createdRequirementCount"] == 2

    # 5. Upload new version with autoSplitRequirements=False adds only new module, 0 rule-guessed reqs
    md_v2 = md_v1 + "\n# 审计日志\n记录用户关键操作。\n".encode()
    up = rt.handle_invoke(
        "documents/upload-version",
        {
            "_host": host,
            "documentId": doc_id,
            "filename": "spec-v2.md",
            "fileBase64": base64.b64encode(md_v2).decode("ascii"),
            "versionLabel": "v1.1",
            "autoSplitNewModules": True,
            "autoSplitRequirements": False,
        },
    )
    assert up["ok"] is True
    assert up["addedModules"] >= 1
    assert up["addedRequirements"] == 0


def test_plugin_ai_complete_records_into_platform_chat_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Calling host.ai.complete records a readable chat session (with thinking + formatted JSON + tokens)."""
    from types import SimpleNamespace

    rt, client, proj_id, _v1_id, _v2_id = _bootstrap_project_with_requirements(tmp_path, monkeypatch)
    try:
        # Stub AgentScope runner & default chat model so no external network call is made
        class _FakeSession:
            async def run_turn(self, _turn_input):
                yield SimpleNamespace(type="thinking.delta", data={"delta": "先分析用户注册章节的输入校验规则。"})
                yield SimpleNamespace(
                    type="text.delta",
                    data={
                        "delta": (
                            '{"modules":[{"name":"用户注册","description":"注册流程","confidence":95,'
                            '"advice":"create","requirements":[{"title":"手机号注册","description":"校验手机号",'
                            '"priority":"P0","acceptanceCriteria":["手机号格式合法时发送验证码"]}]}]}'
                        )
                    },
                )
                yield SimpleNamespace(
                    type="usage",
                    data={"inputTokens": 420, "outputTokens": 180, "totalTokens": 600},
                )

            async def close(self):
                return None

        captured_meta: list[dict[str, object]] = []

        async def _fake_create_session(inp):
            captured_meta.append(dict(inp.metadata or {}))
            return _FakeSession()

        monkeypatch.setattr(rt.agent_runner, "create_session", _fake_create_session)
        monkeypatch.setattr(
            rt.core.ai_gateway,
            "resolve_chat_model",
            lambda *_a, **_kw: {"id": "m-qwen", "name": "qwen-test", "modelId": "qwen-plus"},
        )

        # Obtain a valid T2 bridge token from composition
        comp = client.get(f"/api/ui/composition?projectId={proj_id}")
        assert comp.status_code == 200, comp.text
        page_slot = next(
            s
            for s in comp.json()["slots"].get("project.page.route", [])
            if s["id"] == f"{PLUGIN_ID}.page"
        )
        slot_data = page_slot.get("data") or {}
        bridge_token = slot_data.get("bridgeToken") or (slot_data.get("client") or {}).get("bridgeToken") or ""
        assert bridge_token

        # 1. Default recordToChat=True writes a visible chat session with thinking + formatted JSON
        resp = client.post(
            f"/api/v1/plugins/{PLUGIN_ID}/bridge/ai/complete",
            headers={"X-Wharttest-T2-Bridge": bridge_token},
            json={
                "prompt": "RAW_FULL_PROMPT_WITH_SCHEMA",
                "systemPrompt": "SYS",
                "sessionTitle": "需求拆解 · 需求规格说明书V1.0.0 · 用户注册",
                "userMessage": "请基于文档《需求规格说明书V1.0.0》的模块「用户注册」拆解可测试的需求条目与验收标准。",
            },
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["ok"] is True
        assert captured_meta and captured_meta[0].get("stream") is True
        assert body["text"].startswith('{"modules":')
        chat_sid = body["chatSessionId"]
        assert chat_sid

        # Appears at top of GET /api/v1/chat/sessions with full turn details
        sess_list = client.get("/api/v1/chat/sessions")
        assert sess_list.status_code == 200, sess_list.text
        items = sess_list.json()["items"]
        assert items and items[0]["id"] == chat_sid
        top = items[0]
        assert top["title"] == "需求拆解 · 需求规格说明书V1.0.0 · 用户注册"
        assert top["layer"] == "project"
        assert top["projectId"] == proj_id
        assert top["messageCount"] == 2
        assert top["stats"]["tokenTotal"] == 600
        assert top["messages"][0]["role"] == "user"
        assert "模块「用户注册」" in top["messages"][0]["content"]
        assert top["messages"][1]["role"] == "assistant"
        assert top["messages"][1]["thinking"] == "先分析用户注册章节的输入校验规则。"
        assert top["messages"][1]["content"].startswith("```json\n")
        assert '"用户注册"' in top["messages"][1]["content"]
        assert top["messages"][1]["tokens"] == 600

        # 2. recordToChat=False opts out cleanly without creating another session
        before_count = len(items)
        opt_out = client.post(
            f"/api/v1/plugins/{PLUGIN_ID}/bridge/ai/complete",
            headers={"X-Wharttest-T2-Bridge": bridge_token},
            json={"prompt": "EPHEMERAL_PROMPT", "recordToChat": False},
        )
        assert opt_out.status_code == 200, opt_out.text
        assert opt_out.json()["chatSessionId"] is None
        after_list = client.get("/api/v1/chat/sessions").json()["items"]
        assert len(after_list) == before_count
    finally:
        client.__exit__(None, None, None)


def test_document_read_tools_scoping_and_tool_cards_in_chat_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify outline/search/read-section tools, fail-closed project isolation, and chat toolCards recording."""
    from types import SimpleNamespace

    from wharttest_ai import plugin_tool_host_context
    from wharttest_ai.tools import get_platform_tool

    rt, client, proj_id, _v1_id, _v2_id = _bootstrap_project_with_requirements(tmp_path, monkeypatch)
    try:
        # 1. Verify all 6 read-only aiTools registered in AgentScope tool registry
        tool_names = {entry["name"] for entry in PLATFORM_TOOL_REGISTRY.as_entries()}
        for expected in (
            "wharttest__plugin_com_wharttest_requirements__get_document_outline",
            "wharttest__plugin_com_wharttest_requirements__search_document_content",
            "wharttest__plugin_com_wharttest_requirements__read_document_section",
        ):
            assert expected in tool_names

        # 2. Import multi-section doc with cross-module references
        md_cross = (
            "# 公共规则\n"
            "所有短信验证码有效期为 5 分钟，单手机号 60 秒内限发 1 次。\n\n"
            "# 用户注册\n"
            "用户输入手机号与短信验证码完成注册，验证码规则见公共规则章节。\n\n"
            "# 用户登录\n"
            "支持账号密码登录，连续 5 次密码错误锁定 15 分钟。\n"
        ).encode()
        imp = client.post(
            f"/api/v1/x/{PLUGIN_ID}/documents/import",
            json={
                "filename": "cross-ref.md",
                "fileBase64": base64.b64encode(md_cross).decode("ascii"),
                "name": "跨模块参考文档",
                "autoSplitModules": True,
                "autoSplitRequirements": False,
                "selectedModules": [{"moduleIndex": 1}, {"moduleIndex": 2}],
            },
        )
        assert imp.status_code == 200, imp.text
        doc_id = imp.json()["document"]["id"]
        reg_mod_id = next(m["id"] for m in imp.json()["document"]["modules"] if m["name"] == "用户注册")

        # 3. Single-module ai/prepare-split includes compact outline + documentId (no fake tool prompt when tools are off)
        prep = client.post(
            f"/api/v1/x/{PLUGIN_ID}/ai/prepare-split",
            json={"documentId": doc_id, "moduleId": reg_mod_id, "language": "zh"},
        ).json()
        assert prep["ok"] is True
        assert doc_id in prep["prompt"]
        assert "公共规则" in prep["prompt"]  # present in outline map!
        assert "有效期为 5 分钟" not in prep["prompt"]  # full text not dumped into single-module slice

        # 4. Invoke registered AgentScope aiTools directly with pinned host context (forged _host stripped!)
        outline_tool = get_platform_tool("wharttest__plugin_com_wharttest_requirements__get_document_outline")
        search_tool = get_platform_tool("wharttest__plugin_com_wharttest_requirements__search_document_content")
        read_tool = get_platform_tool("wharttest__plugin_com_wharttest_requirements__read_document_section")
        assert outline_tool and search_tool and read_tool

        async def _call_tools() -> tuple[dict, dict, dict, dict]:
            with plugin_tool_host_context({"tenantId": "t-1", "projectId": proj_id, "userId": "u-admin"}):
                o_res = await outline_tool.handler(
                    outline_tool.input_model.model_validate(
                        {"documentId": doc_id, "_host": {"projectId": "forged-other-proj"}}
                    )
                )
                s_res = await search_tool.handler(
                    search_tool.input_model.model_validate({"documentId": doc_id, "query": "验证码 5 分钟"})
                )
                r_res = await read_tool.handler(
                    read_tool.input_model.model_validate({"documentId": doc_id, "sectionTitle": "公共规则"})
                )
            with plugin_tool_host_context({"tenantId": "t-1", "projectId": "other-proj", "userId": "u-admin"}):
                denied = await read_tool.handler(
                    read_tool.input_model.model_validate({"documentId": doc_id, "sectionTitle": "公共规则"})
                )
            return o_res, s_res, r_res, denied

        assert client.portal is not None
        o_res, s_res, r_res, denied = client.portal.call(_call_tools)
        assert o_res["ok"] is True and len(o_res["sections"]) == 3
        assert s_res["ok"] is True and s_res["matchCount"] >= 1
        assert any(m["sectionTitle"] == "公共规则" and "5 分钟" in m["snippet"] for m in s_res["matches"])
        assert r_res["ok"] is True and "60 秒内限发 1 次" in r_res["content"]
        assert denied["ok"] is False and denied["code"] == "document_not_found"

        # 5. Bridge `enablePluginReadTools=True` passes ONLY plugin read tools + records toolCalls into chat
        captured_inputs: list = []

        class _FakeToolSession:
            async def run_turn(self, _ti):
                yield SimpleNamespace(
                    type="tool.result",
                    data={
                        "tool": "wharttest__plugin_com_wharttest_requirements__read_document_section",
                        "displayName": "read_document_section",
                        "status": "done",
                        "output": '{"sectionTitle":"公共规则","content":"所有短信验证码有效期为 5 分钟"}',
                    },
                )
                yield SimpleNamespace(
                    type="text.delta",
                    data={"delta": '{"modules":[{"name":"用户注册","confidence":96,"requirements":[]}]}'},
                )
                yield SimpleNamespace(type="usage", data={"inputTokens": 300, "outputTokens": 120, "totalTokens": 420})

            async def close(self):
                return None

        async def _capture_create_session(inp):
            captured_inputs.append(inp)
            return _FakeToolSession()

        monkeypatch.setattr(rt.agent_runner, "create_session", _capture_create_session)
        monkeypatch.setattr(
            rt.core.ai_gateway,
            "resolve_chat_model",
            lambda *_a, **_kw: {"id": "m-qwen", "name": "qwen-plus", "modelId": "qwen-plus"},
        )

        comp = client.get(f"/api/ui/composition?projectId={proj_id}").json()
        page_slot = next(s for s in comp["slots"]["project.page.route"] if s["id"] == f"{PLUGIN_ID}.page")
        slot_data = page_slot.get("data") or {}
        bridge_token = slot_data.get("bridgeToken") or (slot_data.get("client") or {}).get("bridgeToken")

        # With enablePluginReadTools=True -> scoped to this plugin's read tools only, skills disabled
        res_on = client.post(
            f"/api/v1/plugins/{PLUGIN_ID}/bridge/ai/complete",
            headers={"X-Wharttest-T2-Bridge": bridge_token},
            json={
                "prompt": prep["prompt"],
                "systemPrompt": prep["systemPrompt"],
                "sessionTitle": "需求拆解 · 跨模块参考文档 · 用户注册",
                "enablePluginReadTools": True,
            },
        )
        assert res_on.status_code == 200, res_on.text
        on_body = res_on.json()
        assert len(on_body["toolCalls"]) == 1
        assert captured_inputs[0].metadata["disableTools"] is False
        assert captured_inputs[0].metadata["disableSkills"] is True
        assert all(t.startswith("wharttest__plugin_com_wharttest_requirements__") for t in captured_inputs[0].mcp_tools)
        assert "wharttest__plugin_com_wharttest_requirements__read_document_section" in captured_inputs[0].mcp_tools
        assert (
            "wharttest__plugin_com_wharttest_requirements__read_document_section"
            in captured_inputs[0].metadata["systemPrompt"]
        )

        # Chat history session recorded the toolCall card & stats.toolCalls
        chat_sess = client.get(f"/api/v1/chat/sessions/{on_body['chatSessionId']}").json()
        assert chat_sess["stats"]["toolCalls"] == 1
        assert len(chat_sess["messages"][1]["toolCalls"]) == 1
        assert chat_sess["messages"][1]["toolCalls"][0]["name"] == "read_document_section"

        # Default (enablePluginReadTools omitted) -> fail-closed disableTools=True and no tool instructions leaked
        res_off = client.post(
            f"/api/v1/plugins/{PLUGIN_ID}/bridge/ai/complete",
            headers={"X-Wharttest-T2-Bridge": bridge_token},
            json={"prompt": "plain", "recordToChat": False},
        )
        assert res_off.status_code == 200
        assert captured_inputs[1].metadata["disableTools"] is True
        assert captured_inputs[1].mcp_tools == []
        assert "read_document_section" not in captured_inputs[1].metadata["systemPrompt"]
    finally:
        client.__exit__(None, None, None)


def test_review_dimensions_crud_and_prompt_injection(tmp_path: Path) -> None:
    """Project review dimensions seed 8 QA defaults, support CRUD + reset, and steer doc review prompts."""
    _parser, _diff, ai_prompts, store_mod = _load_plugin_modules()
    worker_mod = _load_worker_module()

    rt = worker_mod.RequirementsRuntime(store_mod.RequirementsStore(tmp_path / "req-dims"))
    host = {"tenantId": "t-1", "projectId": "p-dims", "userId": "u-1", "userDisplayName": "QA Lead"}

    def call(action: str, body: dict | None = None) -> dict:
        return rt.handle_invoke(action, {"_host": host, **(body or {})})

    # 1. Lazy seed of the 8 practical QA default dimensions
    listed = call("review-dimensions/list", {"language": "zh"})
    assert listed["ok"] is True
    assert len(listed["items"]) == 8
    names = [d["name"] for d in listed["items"]]
    assert "异常流程与边界条件" in names
    assert "业务规则与字段约束" in names
    assert "重复与冲突" in names
    assert names.index("重复与冲突") == len(names) - 1

    # 2. Create custom dimension & reject duplicate name (case-insensitive)
    created = call(
        "review-dimensions/create",
        {
            "name": "接口契约与幂等性",
            "description": "明确请求参数、错误码与重试幂等规则",
            "enabled": True,
        },
    )
    assert created["ok"] is True
    custom_dim = created["dimension"]
    assert custom_dim["name"] == "接口契约与幂等性"
    assert len(created["items"]) == 9

    dup = call("review-dimensions/create", {"name": "接口契约与幂等性"})
    assert dup["ok"] is False and dup["code"] == "duplicate_dimension_name"

    # 3. Update custom dimension name/description & disable one default dimension
    updated = call(
        "review-dimensions/update",
        {
            "id": custom_dim["id"],
            "name": "接口契约完整性",
            "description": "检查字段类型、错误码及超时重试",
        },
    )
    assert updated["ok"] is True
    assert updated["dimension"]["name"] == "接口契约完整性"

    disabled_dim = listed["items"][-1]
    tog = call("review-dimensions/update", {"id": disabled_dim["id"], "enabled": False})
    assert tog["ok"] is True and tog["dimension"]["enabled"] is False

    # 4. Import a doc and verify ai/prepare-doc-review uses only enabled dimensions + custom description
    md_bytes = "# 支付中心\n## 发起支付\n支持微信与支付宝下单，金额上限 50000 元。\n".encode()
    imp = call(
        "documents/import",
        {
            "name": "支付中心 PRD",
            "docType": "PRD",
            "versionLabel": "v1.0",
            "filename": "pay.md",
            "fileBase64": base64.b64encode(md_bytes).decode("ascii"),
            "autoSplitModules": True,
            "autoSplitRequirements": False,
        },
    )
    assert imp["ok"] is True
    doc_id = imp["document"]["id"]

    prep = call("ai/prepare-doc-review", {"documentId": doc_id, "language": "zh"})
    assert prep["ok"] is True
    assert len(prep["dimensions"]) == 8  # 9 total - 1 disabled
    assert "接口契约完整性" in prep["prompt"]
    assert "检查字段类型、错误码及超时重试" in prep["prompt"]
    assert disabled_dim["name"] not in prep["prompt"]

    # 5. Parse response including `na` checklist result
    parsed = ai_prompts.parse_doc_review_ai_response(
        '{"conclusion":"pass","summary":"整体清晰",'
        '"checklist":[{"item":"接口契约完整性","result":"pass","note":"完整"},'
        '{"item":"非功能与兼容性","result":"na","note":"纯内部配置不涉及"}],'
        '"issues":[]}'
    )
    assert [c["result"] for c in parsed["checklist"]] == ["pass", "na"]

    # 6. Delete custom dimension & enforce cannot-delete-last guard
    deleted = call("review-dimensions/delete", {"id": custom_dim["id"]})
    assert deleted["ok"] is True and len(deleted["items"]) == 8

    for item in deleted["items"][1:]:
        res_del = call("review-dimensions/delete", {"id": item["id"]})
        assert res_del["ok"] is True
    last_id = deleted["items"][0]["id"]
    cannot_del = call("review-dimensions/delete", {"id": last_id})
    assert cannot_del["ok"] is False and cannot_del["code"] == "cannot_delete_last_dimension"

    # Disabling the last remaining dimension blocks ai/prepare-doc-review fail-closed
    call("review-dimensions/update", {"id": last_id, "enabled": False})
    blocked = call("ai/prepare-doc-review", {"documentId": doc_id, "language": "zh"})
    assert blocked["ok"] is False and blocked["code"] == "no_enabled_dimensions"

    # 7. Reset restores the 8 clean defaults
    reset_res = call("review-dimensions/reset", {"language": "zh"})
    assert reset_res["ok"] is True and len(reset_res["items"]) == 8
    assert all(d["enabled"] for d in reset_res["items"])


def test_doc_review_default_dimensions_include_duplication_conflicts() -> None:
    """t-1127：默认评审维度清单 zh/en 各 8 项，末位新增「重复与冲突」且既有 7 项语义不变。"""
    _parser, _diff, ai_prompts, _store_mod = _load_plugin_modules()

    zh = ai_prompts.DEFAULT_DOC_REVIEW_DIMENSIONS_ZH
    en = ai_prompts.DEFAULT_DOC_REVIEW_DIMENSIONS_EN
    assert len(zh) == 8 and len(en) == 8
    assert ai_prompts.DOC_REVIEW_CHECKLIST_ZH[-1] == "重复与冲突"
    assert ai_prompts.DOC_REVIEW_CHECKLIST_EN[-1] == "Duplication & Conflicts"
    assert "重复" in zh[-1]["description"] and "冲突" in zh[-1]["description"]
    assert "duplicat" in en[-1]["description"].lower()

    # 只追加第 8 项：既有 7 个维度名称与顺序保持不变（不改变既有提示词语义）
    assert ai_prompts.DOC_REVIEW_CHECKLIST_ZH[:7] == (
        "需求清晰度与完整性",
        "业务规则与字段约束",
        "异常流程与边界条件",
        "逻辑与口径一致性",
        "可测试性与验收标准",
        "权限与数据安全",
        "非功能与兼容性",
    )
    assert ai_prompts.DOC_REVIEW_CHECKLIST_EN[:7] == (
        "Requirement Clarity & Completeness",
        "Business Rules & Field Constraints",
        "Exception Flows & Edge Cases",
        "Logic & Terminology Consistency",
        "Testability & Acceptance Criteria",
        "Permissions & Data Security",
        "Non-Functional & Compatibility",
    )

    # 默认（未自定义维度时）评审提示词按 8 个维度注入，含新维度
    zh_pack = ai_prompts.build_doc_review_prompt(
        doc_name="支付中心 PRD",
        doc_type="PRD",
        version_label="v1.0",
        text="正文",
        module_count=1,
        req_count=1,
        language="zh",
    )
    assert "重复与冲突" in zh_pack["prompt"]
    assert "8 个检查维度" in zh_pack["prompt"]
    en_pack = ai_prompts.build_doc_review_prompt(
        doc_name="Payment PRD",
        doc_type="PRD",
        version_label="v1.0",
        text="body",
        module_count=1,
        req_count=1,
        language="en",
    )
    assert "Duplication & Conflicts" in en_pack["prompt"]
    assert "all 8 checklist items" in en_pack["prompt"]


def test_doc_review_parse_covers_duplication_conflicts_dimension() -> None:
    """t-1127：报告解析对新维度「重复与冲突」通用适配——整报告解析 / 单维度解析与合并均含该维度产出。"""
    _parser, _diff, ai_prompts, _store_mod = _load_plugin_modules()

    raw = json.dumps(
        {
            "conclusion": "pass_with_issues",
            "summary": "整体可行，但存在重复与冲突问题",
            "checklist": [
                {"item": "需求清晰度与完整性", "result": "pass", "score": 88, "note": "清晰"},
                {"item": "重复与冲突", "result": "fail", "score": 40, "note": "登录功能在两处重复定义"},
            ],
            "issues": [
                {
                    "title": "登录功能重复定义",
                    "location": "4.1 与 4.3",
                    "severity": "high",
                    "description": "同一登录功能在用户管理与安全模块重复定义且规则不一致",
                    "suggestion": "合并为单一章节并统一规则",
                    "checkItem": "重复与冲突",
                },
            ],
        },
        ensure_ascii=False,
    )
    parsed = ai_prompts.parse_doc_review_ai_response(raw, language="zh")
    dup_rows = [c for c in parsed["checklist"] if c["item"] == "重复与冲突"]
    assert len(dup_rows) == 1 and dup_rows[0]["result"] == "fail" and dup_rows[0]["score"] == 40
    assert parsed["issues"][0]["checkItem"] == "重复与冲突"

    # 单维度专项评审解析 → 末位合并：新维度与其它维度一样进入统一报告
    single = ai_prompts.parse_single_dim_review_ai_response(
        json.dumps(
            {
                "item": "重复与冲突",
                "result": "warn",
                "score": 70,
                "note": "存在口径冲突",
                "issues": [
                    {
                        "title": "验收标准互相矛盾",
                        "location": "第 5 章",
                        "severity": "medium",
                        "description": "响应时长上限两处口径不一致",
                        "suggestion": "统一为同一阈值",
                    },
                ],
            },
            ensure_ascii=False,
        ),
        dimension_name="重复与冲突",
        dimension_id="dim-dup",
    )
    assert single["check"]["item"] == "重复与冲突"
    assert single["check"]["dimensionId"] == "dim-dup"
    merged = ai_prompts.merge_dimension_review_results([single], language="zh")
    assert any(c["item"] == "重复与冲突" for c in merged["checklist"])
    assert any(i["checkItem"] == "重复与冲突" for i in merged["issues"])


def test_review_concurrency_single_dim_prompt_and_merge_apply(tmp_path: Path) -> None:
    """Concurrency config validates 1..6; single-dimension prepare + multi-dimension merge preserve partial wins."""
    _parser, _diff, _ai_prompts, store_mod = _load_plugin_modules()
    worker_mod = _load_worker_module()

    rt = worker_mod.RequirementsRuntime(store_mod.RequirementsStore(tmp_path / "req-dim-merge"))
    host = {"tenantId": "t-1", "projectId": "p-merge", "userId": "u-1", "userDisplayName": "QA Lead"}

    def call(action: str, body: dict | None = None) -> dict:
        return rt.handle_invoke(action, {"_host": host, **(body or {})})

    # 1. Concurrency defaults to 3 and validates range 1..6
    listed = call("review-dimensions/list", {"language": "zh"})
    assert listed["ok"] is True
    assert listed["concurrency"] == 3
    dims = listed["items"]

    assert call("review-dimensions/set-config", {"concurrency": 0})["ok"] is False
    assert call("review-dimensions/set-config", {"concurrency": 7})["ok"] is False
    assert call("review-dimensions/set-config", {"concurrency": True})["ok"] is False
    assert call("review-dimensions/set-config", {"concurrency": "bad"})["ok"] is False

    upd = call("review-dimensions/set-config", {"concurrency": 5})
    assert upd["ok"] is True and upd["concurrency"] == 5
    assert call("review-dimensions/list", {"language": "zh"})["concurrency"] == 5
    reset_after = call("review-dimensions/reset", {"language": "zh"})
    assert reset_after["concurrency"] == 5
    dims = reset_after["items"]

    # 2. Import doc & prepare single-dimension prompt
    md_bytes = "# 用户登录\n支持账号密码登录，未定义错误锁定与超时规则。\n".encode()
    imp = call(
        "documents/import",
        {
            "name": "登录规范V1",
            "docType": "SRS",
            "versionLabel": "v1.0",
            "filename": "login.md",
            "fileBase64": base64.b64encode(md_bytes).decode("ascii"),
            "autoSplitModules": True,
            "autoSplitRequirements": False,
        },
    )
    assert imp["ok"] is True
    doc_id = imp["document"]["id"]

    dim0, dim1, dim2, dim3 = dims[0], dims[1], dims[2], dims[3]
    prep_single = call(
        "ai/prepare-doc-review",
        {"documentId": doc_id, "dimensionId": dim2["id"], "language": "zh"},
    )
    assert prep_single["ok"] is True
    assert prep_single["dimension"]["id"] == dim2["id"]
    assert len(prep_single["dimensions"]) == 1
    assert dim2["name"] in prep_single["prompt"]
    assert dim0["name"] not in prep_single["prompt"]

    missing_dim = call(
        "ai/prepare-doc-review",
        {"documentId": doc_id, "dimensionId": "dim-missing", "language": "zh"},
    )
    assert missing_dim["ok"] is False and missing_dim["code"] == "dimension_not_found"

    # 3. Apply multi-dimension results (3 succeeded + 1 failed) -> merges, scores 0-100, deduplicates, sorts by severity
    dim_results = [
        {
            "dimensionId": dim0["id"],
            "dimensionName": dim0["name"],
            "rawText": json.dumps(
                {
                    "item": dim0["name"],
                    "result": "pass",
                    "score": 92,
                    "note": "主流程清晰",
                    "issues": [
                        {
                            "title": "缺少登录入口路径",
                            "location": "用户登录",
                            "severity": "low",
                            "description": "未说明具体路由入口",
                            "suggestion": "补充页面路由与入口按钮说明",
                        }
                    ],
                },
                ensure_ascii=False,
            ),
        },
        {
            "dimensionId": dim1["id"],
            "dimensionName": dim1["name"],
            "rawText": json.dumps(
                {
                    "item": dim1["name"],
                    "result": "warn",
                    "score": 74,
                    "note": "字段长度未明确",
                    "issues": [
                        {
                            "title": "缺少登录入口路径",
                            "location": "用户登录",
                            "severity": "medium",
                            "description": "重复条目应被去重",
                            "suggestion": "去重测试",
                        },
                        {
                            "title": "密码复杂度规则缺失",
                            "location": "用户登录",
                            "severity": "medium",
                            "description": "未明确最小长度与字符类型要求",
                            "suggestion": "补充 8-32 位含字母数字规则",
                        },
                    ],
                },
                ensure_ascii=False,
            ),
        },
        {
            "dimensionId": dim2["id"],
            "dimensionName": dim2["name"],
            "rawText": json.dumps(
                {
                    "item": dim2["name"],
                    "result": "fail",
                    "score": 38,
                    "note": "缺少连续失败锁定与超时提示",
                    "issues": [
                        {
                            "title": "缺少防暴力破解锁定策略",
                            "location": "用户登录",
                            "severity": "high",
                            "description": "连续输入错误密码无次数限制与冷却机制",
                            "suggestion": "增加连续 5 次失败锁定 15 分钟规则",
                        }
                    ],
                },
                ensure_ascii=False,
            ),
        },
        {
            "dimensionId": dim3["id"],
            "dimensionName": dim3["name"],
            "rawText": "",
            "error": "上游限流超时",
        },
    ]

    applied = call(
        "documents/review/apply-ai",
        {
            "documentId": doc_id,
            "model": "qwen4-max",
            "language": "zh",
            "dimensionResults": dim_results,
        },
    )
    assert applied["ok"] is True
    assert applied["review"]["aiConclusion"] == "reject"
    # Average of applicable dimensions: round((92 + 74 + 38) / 3) = 68; failed dim excluded (score=None)
    assert applied["review"]["score"] == 68
    assert [c["score"] for c in applied["review"]["checklist"]] == [92, 74, 38, None]
    assert "68/100" in applied["review"]["aiSummary"]
    assert applied["history"][0]["score"] == 68
    assert len(applied["review"]["checklist"]) == 4
    assert [c["item"] for c in applied["review"]["checklist"]] == [
        dim0["name"],
        dim1["name"],
        dim2["name"],
        dim3["name"],
    ]
    assert applied["review"]["checklist"][3]["result"] == "warn"
    assert "上游限流超时" in applied["review"]["checklist"][3]["note"]
    assert len(applied["failedDimensions"]) == 1
    assert applied["failedDimensions"][0]["name"] == dim3["name"]

    # Legacy DB row with NULL score + unscored checklist items auto-hydrates coherent 0-100 score on read
    with rt.store._connect() as conn:
        legacy_checks = [{"item": dim0["name"], "result": "fail", "note": "缺失"}]
        conn.execute(
            "UPDATE document_reviews SET score = NULL, checklist_json = ? WHERE id = ?",
            (json.dumps(legacy_checks, ensure_ascii=False), applied["review"]["id"]),
        )
    hydrated = call("documents/review/get", {"documentId": doc_id})
    assert hydrated["ok"] is True
    assert isinstance(hydrated["review"]["score"], int)
    assert 0 <= hydrated["review"]["score"] <= 68
    assert hydrated["review"]["checklist"][0]["score"] == hydrated["review"]["score"]

    # Deduplicated (3 unique issues instead of 4) and sorted high -> medium -> low
    issues = applied["issues"]
    assert len(issues) == 3
    assert [i["severity"] for i in issues] == ["high", "medium", "low"]
    assert issues[0]["checkItem"] == dim2["name"]

    # 4. All dimensions failing returns clean parse error
    all_bad = call(
        "documents/review/apply-ai",
        {
            "documentId": doc_id,
            "dimensionResults": [
                {"dimensionName": dim0["name"], "rawText": "{truncated"},
            ],
        },
    )
    assert all_bad["ok"] is False and all_bad["code"] == "ai_response_invalid_json"


def test_bridge_ai_complete_sse_creates_session_before_deltas(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SSE bridge/ai/complete immediately persists the chat session on start and streams live deltas to completion."""
    rt, client, proj_id, _v1_id, _v2_id = _bootstrap_project_with_requirements(tmp_path, monkeypatch)
    try:
        comp = client.get(f"/api/ui/composition?projectId={proj_id}").json()
        page_slot = next(s for s in comp["slots"]["project.page.route"] if s["id"] == f"{PLUGIN_ID}.page")
        slot_data = page_slot.get("data") or {}
        bridge_token = slot_data.get("bridgeToken") or (slot_data.get("client") or {}).get("bridgeToken")
        assert bridge_token

        in_flight_seen: dict[str, object] = {}

        class _FakeStreamingSession:
            async def run_turn(self, _ti):
                # Session must ALREADY exist in CoreChatService before the very first model delta arrives!
                owner_uid = getattr(rt.core.identity, "current_user_id", None) or "u-1"
                sessions_resp = rt.core.chat.list_sessions(owner_user_id=owner_uid, tenant_id="t-1")
                sessions_now = sessions_resp["items"] if isinstance(sessions_resp, dict) else list(sessions_resp)
                in_flight_seen["count"] = len(sessions_now)
                in_flight_seen["topTitle"] = sessions_now[0]["title"] if sessions_now else ""
                in_flight_seen["topMsgCount"] = sessions_now[0]["messageCount"] if sessions_now else 0
                yield SimpleNamespace(type="thinking.delta", data={"delta": "先检查异常处理边界"})
                yield SimpleNamespace(
                    type="tool.start",
                    data={"toolCallId": "tc-1", "tool": "read_document_section", "displayName": "read_document_section"},
                )
                yield SimpleNamespace(
                    type="tool.result",
                    data={
                        "toolCallId": "tc-1",
                        "tool": "read_document_section",
                        "displayName": "read_document_section",
                        "status": "done",
                        "output": "ok",
                    },
                )
                yield SimpleNamespace(type="text.delta", data={"delta": '{"item":"异常流程与边界条件",'})
                yield SimpleNamespace(type="text.delta", data={"delta": '"result":"pass","note":"完整","issues":[]}'})
                yield SimpleNamespace(type="usage", data={"inputTokens": 200, "outputTokens": 80, "totalTokens": 280})

            async def close(self):
                return None

        async def _fake_create_session(_inp):
            return _FakeStreamingSession()

        monkeypatch.setattr(rt.agent_runner, "create_session", _fake_create_session)
        monkeypatch.setattr(
            rt.core.ai_gateway,
            "resolve_chat_model",
            lambda *_a, **_kw: {"id": "m-qwen", "name": "qwen4-max", "modelId": "qwen4-max"},
        )

        events: list[dict] = []
        with client.stream(
            "POST",
            f"/api/v1/plugins/{PLUGIN_ID}/bridge/ai/complete",
            headers={
                "X-Wharttest-T2-Bridge": bridge_token,
                "Accept": "text/event-stream",
            },
            json={
                "prompt": "review exception flows",
                "systemPrompt": "return json",
                "sessionTitle": "文档评审 · 需求规格说明书V1.0.0 · 异常流程与边界条件",
                "userMessage": "请围绕维度「异常流程与边界条件」审查文档。",
                "stream": True,
            },
        ) as resp:
            assert resp.status_code == 200
            assert "text/event-stream" in (resp.headers.get("content-type") or "").lower()
            for raw_line in resp.iter_lines():
                if raw_line.startswith("data:"):
                    events.append(json.loads(raw_line[5:].strip()))

        assert events[0]["type"] == "start"
        chat_sid = events[0]["chatSessionId"]
        assert chat_sid
        assert events[0]["userMessage"]["role"] == "user"
        assert events[0]["assistantMessage"]["role"] == "assistant"

        # Confirmed session was visible BEFORE the model produced any token
        assert in_flight_seen["topTitle"] == "文档评审 · 需求规格说明书V1.0.0 · 异常流程与边界条件"
        assert in_flight_seen["topMsgCount"] == 1

        event_types = [e["type"] for e in events]
        assert "delta" in event_types
        assert "tool_call" in event_types
        assert events[-1]["type"] == "done"
        assert events[-1]["ok"] is True
        assert '"result":"pass"' in events[-1]["text"]
        assert events[-1]["session"]["messageCount"] == 2

        # Persisted chat session contains formatted JSON reply, thinking, and tool call card
        persisted = client.get(f"/api/v1/chat/sessions/{chat_sid}")
        assert persisted.status_code == 200
        sess_body = persisted.json()
        assert sess_body["title"] == "文档评审 · 需求规格说明书V1.0.0 · 异常流程与边界条件"
        assert sess_body["messageCount"] == 2
        assert sess_body["messages"][1]["thinking"] == "先检查异常处理边界"
        assert "```json" in sess_body["messages"][1]["content"]
        assert len(sess_body["messages"][1]["toolCalls"]) == 1
    finally:
        client.__exit__(None, None, None)


def test_document_review_export_html_md_csv_and_security(tmp_path: Path) -> None:
    """Exporting a document review supports HTML/Markdown/CSV (zh/en) with XSS & CSV formula protection."""
    import csv

    import yaml

    _parser, _diff, _ai_prompts, store_mod = _load_plugin_modules()
    worker_mod = _load_worker_module()

    # Manifest must grant read-only project.view for export and explicit host.download in apiAllowlist
    manifest = yaml.safe_load((REQ_PLUGIN_DIR / "wharttest.plugin.yaml").read_text(encoding="utf-8"))
    action_perms = manifest["entry"]["actionPermissions"]
    assert action_perms.get("documents/review/export") == "project.view"
    allowlist = manifest["client"]["apiAllowlist"]
    assert "host.download" in allowlist

    rt = worker_mod.RequirementsRuntime(store_mod.RequirementsStore(tmp_path / "req-export"))
    host = {"tenantId": "t-1", "projectId": "p-exp", "userId": "u-1", "userDisplayName": "QA Lead"}

    imp = rt.handle_invoke(
        "documents/import",
        {
            "_host": host,
            "filename": "spec-v1.md",
            "fileBase64": base64.b64encode("# 用户登录\n支持手机号登录。\n".encode()).decode("ascii"),
            "name": "登录规范<script>alert(1)</script>",
            "autoSplitModules": True,
            "autoSplitRequirements": False,
        },
    )
    assert imp["ok"] is True
    doc_id = imp["document"]["id"]

    # Unreviewed document fails closed with review_not_found
    missing = rt.handle_invoke(
        "documents/review/export",
        {"_host": host, "documentId": doc_id, "format": "html", "language": "zh"},
    )
    assert missing["ok"] is False and missing["code"] == "review_not_found"

    # Apply a merged multi-dimension review containing XSS + CSV formula payloads
    dims = rt.handle_invoke("review-dimensions/list", {"_host": host, "language": "zh"})["items"]
    dim0, dim1 = dims[0], dims[1]
    applied = rt.handle_invoke(
        "documents/review/apply-ai",
        {
            "_host": host,
            "documentId": doc_id,
            "model": "qwen4-max",
            "language": "zh",
            "dimensionResults": [
                {
                    "dimensionName": dim0["name"],
                    "rawText": json.dumps(
                        {
                            "item": dim0["name"],
                            "result": "fail",
                            "note": "存在 <b>XSS</b> | 竖线",
                            "issues": [
                                {
                                    "title": "=SUM(A1:A10)",
                                    "location": "+cmd|' /C calc'!A0",
                                    "severity": "high",
                                    "description": "<script>alert('xss')</script> 缺少校验",
                                    "suggestion": "@HYPERLINK(\"http://evil\") 改为白名单校验",
                                }
                            ],
                        },
                        ensure_ascii=False,
                    ),
                },
                {
                    "dimensionName": dim1["name"],
                    "rawText": json.dumps(
                        {
                            "item": dim1["name"],
                            "result": "pass",
                            "note": "约束完整",
                            "issues": [],
                        },
                        ensure_ascii=False,
                    ),
                },
            ],
        },
    )
    assert applied["ok"] is True
    score = applied["review"]["score"]
    assert 0 <= score <= 100

    # 1. HTML export (zh + en)
    exp_html = rt.handle_invoke(
        "documents/review/export",
        {"_host": host, "documentId": doc_id, "format": "html", "language": "zh"},
    )
    assert exp_html["ok"] is True
    assert exp_html["format"] == "html"
    assert exp_html["mimeType"] == "text/html; charset=utf-8"
    assert exp_html["filename"].endswith(".html")
    assert "<!doctype html>" in exp_html["content"]
    assert f'<span class="ring-num">{score}</span>' in exp_html["content"]
    assert "<script>alert" not in exp_html["content"]
    assert "&lt;script&gt;alert(" in exp_html["content"]
    assert dim0["name"] in exp_html["content"]
    assert "@media print" in exp_html["content"]

    exp_html_en = rt.handle_invoke(
        "documents/review/export",
        {"_host": host, "documentId": doc_id, "format": "html", "language": "en"},
    )
    assert exp_html_en["ok"] is True
    assert "Document Review Report" in exp_html_en["content"]
    assert "Dimension: </strong>" in exp_html_en["content"]

    # 2. Markdown export (zh + en)
    exp_md = rt.handle_invoke(
        "documents/review/export",
        {"_host": host, "documentId": doc_id, "format": "md", "language": "zh"},
    )
    assert exp_md["ok"] is True
    assert exp_md["format"] == "md"
    assert exp_md["mimeType"] == "text/markdown; charset=utf-8"
    assert exp_md["filename"].endswith(".md")
    assert "# 需求文档评审报告：" in exp_md["content"]
    assert f"**{score} / 100**" in exp_md["content"]
    assert "\\|" in exp_md["content"]  # pipe safely escaped inside table cell

    exp_md_en = rt.handle_invoke(
        "documents/review/export",
        {"_host": host, "documentId": doc_id, "format": "md", "language": "en"},
    )
    assert exp_md_en["ok"] is True
    assert "# Document Review Report:" in exp_md_en["content"]

    # 3. CSV export (UTF-8 BOM + RFC-4180 + formula injection neutralization)
    exp_csv = rt.handle_invoke(
        "documents/review/export",
        {"_host": host, "documentId": doc_id, "format": "csv", "language": "zh"},
    )
    assert exp_csv["ok"] is True
    assert exp_csv["format"] == "csv"
    assert exp_csv["mimeType"] == "text/csv; charset=utf-8"
    assert exp_csv["filename"].endswith(".csv")
    assert exp_csv["content"].startswith("\ufeff")
    rows = list(csv.reader(io.StringIO(exp_csv["content"].lstrip("\ufeff"))))
    assert len(rows) == 2
    # WHTEST-1198: CSV 问题清单不再带「状态」列，其后各列整体前移一位
    # t-919: 去重后清单导出新增「已合并来源」列（本 run 未去重时整列为空）
    assert rows[0] == [
        "编号",
        "问题标题",
        "严重度",
        "检查维度",
        "位置",
        "问题描述",
        "修改建议",
        "已合并来源",
        "负责人",
        "文档名称",
        "文档版本",
        "综合评分",
    ]
    assert rows[1][1] == "'=SUM(A1:A10)"
    assert rows[1][3] == dim0["name"]
    assert rows[1][4] == "'+cmd|' /C calc'!A0"
    assert rows[1][6].startswith("'@HYPERLINK(")
    assert rows[1][7] == ""
    assert rows[1][11] == f"{score}/100"

    # 4. Unsupported format fails closed
    bad_fmt = rt.handle_invoke(
        "documents/review/export",
        {"_host": host, "documentId": doc_id, "format": "pdf", "language": "zh"},
    )
    assert bad_fmt["ok"] is False and bad_fmt["code"] == "invalid_export_format"


def test_document_only_review_scope_and_removed_req_review_surfaces(tmp_path: Path) -> None:
    """Only full-document review remains active; requirement-level review actions and UI entry points are removed."""
    _parser, _diff, _ai_prompts, store_mod = _load_plugin_modules()
    worker_mod = _load_worker_module()

    removed_actions = (
        "requirements/review/get",
        "requirements/review/apply-ai",
        "requirements/review/confirm",
        "documents/review/confirm",
        "requirements/review/issue-update",
        "reviews/issues/apply-suggestion",
        "reviews/apply-module-ai",
        "reviews/approve-ready",
        "ai/prepare-module-review",
        "ai/prepare-req-review",
    )
    manifest_text = (REQ_PLUGIN_DIR / "wharttest.plugin.yaml").read_text(encoding="utf-8")
    for action in removed_actions:
        assert f"{action}:" not in manifest_text

    store = store_mod.RequirementsStore(tmp_path / "req-doc-only-rev")
    rt = worker_mod.RequirementsRuntime(store)
    host = {"tenantId": "t-1", "projectId": "p-doc-only", "userId": "u-1", "userDisplayName": "QA Owner"}

    for action in removed_actions:
        with pytest.raises(ValueError, match="Unknown action"):
            rt.handle_invoke(action, {"_host": host})

    md_doc = (
        "# 账号安全规范\n"
        "## 手机号验证码登录\n"
        "支持手机号加6位验证码登录，连续失败5次锁定15分钟。\n"
    ).encode()
    imp = rt.handle_invoke(
        "documents/import",
        {
            "_host": host,
            "filename": "auth-spec.md",
            "name": "账号安全规范",
            "fileBase64": base64.b64encode(md_doc).decode("ascii"),
            "autoSplitModules": True,
            "autoSplitRequirements": False,
        },
    )
    assert imp["ok"] is True
    doc_id = imp["document"]["id"]

    # Insert a legacy requirement-scoped issue directly into SQLite to verify scope="document" isolates stats & rows.
    req_created = rt.handle_invoke(
        "requirements/create",
        {"_host": host, "title": "旧需求点", "documentId": doc_id},
    )
    assert req_created["ok"] is True
    legacy_req_id = req_created["requirement"]["id"]
    with store._connect() as conn:
        conn.execute(
            """
            INSERT INTO review_issues (
                id, tenant_id, project_id, scope, document_id, requirement_id,
                code, title, location, severity, check_item, description, suggestion,
                state, resolution_note, owner, created_at, updated_at
            ) VALUES (?, ?, ?, 'requirement', ?, ?, 'ISS-999', '旧需求点问题', '验收标准', 'high', '', 'legacy', '', 'open', '', '', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')
            """,
            ("iss-legacy-req", "t-1", "p-doc-only", doc_id, legacy_req_id),
        )

    applied = rt.handle_invoke(
        "documents/review/apply-ai",
        {
            "_host": host,
            "documentId": doc_id,
            "model": "mock-llm",
            "language": "zh",
            "rawText": json.dumps(
                {
                    "conclusion": "pass_with_issues",
                    "summary": "缺少短信日发送上限约束。",
                    "checklist": [{"item": "权限与安全", "result": "warn", "note": "建议补充频控"}],
                    "issues": [
                        {
                            "title": "缺少短信日发送上限约束",
                            "location": "第2章 验证码登录",
                            "severity": "high",
                            "description": "未明确单手机号每日短信验证码发送次数上限。",
                            "suggestion": "补充单手机号每日最多发送10条短信验证码。",
                            "checkItem": "权限与安全",
                        }
                    ],
                },
                ensure_ascii=False,
            ),
        },
    )
    assert applied["ok"] is True

    # Document-scoped issue list excludes legacy requirement issues from both rows and stats
    doc_issues = rt.handle_invoke(
        "reviews/issues/list",
        {"_host": host, "scope": "document", "keyword": "验证码登录"},
    )
    assert doc_issues["ok"] is True
    assert doc_issues["total"] == 1
    assert doc_issues["stats"]["total"] == 1
    assert doc_issues["stats"]["open"] == 1
    assert doc_issues["stats"]["highOpen"] == 1
    doc_issue_id = doc_issues["items"][0]["id"]

    # Overview card KPIs: issue counts are aggregated server-side in the same version scope
    ov_card = rt.handle_invoke("overview", {"_host": host})
    assert ov_card["ok"] is True
    all_issues = rt.handle_invoke("reviews/issues/list", {"_host": host})
    assert ov_card["issues"] == all_issues["stats"]
    assert ov_card["issues"]["open"] >= 1 and ov_card["issues"]["highOpen"] >= 1

    by_doc_name = rt.handle_invoke(
        "reviews/issues/list",
        {"_host": host, "scope": "document", "keyword": "账号安全规范"},
    )
    assert by_doc_name["total"] == 1

    # 服务端的问题状态接口保持兼容（历史数据 / 其它调用方仍可用），WHTEST-1198 之后只是页面不再调用；
    # dismiss -> reopen -> resolve -> convert-to-req 在数据层照旧成立
    dismissed = rt.handle_invoke(
        "reviews/issues/update",
        {"_host": host, "issueId": doc_issue_id, "state": "dismissed", "resolutionNote": "下期处理"},
    )
    assert dismissed["ok"] is True and dismissed["issue"]["state"] == "dismissed"

    reopened = rt.handle_invoke(
        "reviews/issues/update",
        {"_host": host, "issueId": doc_issue_id, "state": "open"},
    )
    assert reopened["ok"] is True and reopened["issue"]["state"] == "open"

    converted = rt.handle_invoke(
        "documents/review/issue-to-req",
        {"_host": host, "issueId": doc_issue_id},
    )
    assert converted["ok"] is True
    assert converted["requirement"]["title"] == "缺少短信日发送上限约束"

    # Frontend UI keeps document review and drops requirement-level review UI surfaces
    # （legacy DOM 控制器已 React 化：入口在 RequirementsApp.tsx，评审视图与维度选择在
    #   DocReviewView.tsx / DimensionPickDialog.tsx，需求列表在 RequirementsWorkbench.tsx）
    app_tsx = (REQ_PLUGIN_DIR / "frontend" / "src" / "pages" / "requirements" / "RequirementsApp.tsx").read_text(encoding="utf-8")
    review_tsx = (REQ_PLUGIN_DIR / "frontend" / "src" / "pages" / "requirements" / "components" / "DocReviewView.tsx").read_text(encoding="utf-8")
    workbench_tsx = (REQ_PLUGIN_DIR / "frontend" / "src" / "pages" / "requirements" / "components" / "RequirementsWorkbench.tsx").read_text(encoding="utf-8")
    api_ts = (REQ_PLUGIN_DIR / "frontend" / "src" / "pages" / "requirements" / "api.ts").read_text(encoding="utf-8")
    react_ui = app_tsx + review_tsx + workbench_tsx + api_ts
    assert "<DocReviewView" in app_tsx
    assert "copy.docReview" in app_tsx
    assert "<DimensionPickDialog" in review_tsx
    for forbidden in (
        "reqReviewDialog",
        "batchReviewDialog",
        "btnBatchReview",
        "btnBatchApprove",
        "dtab-review",
        "issueScopeFilter",
        "btnIssuesApproveReady",
        "btnIssueApplyOpen",
        # WHTEST-1198: manual confirm/return flow removed entirely
        "docConfirmDialog",
        "btnDocApprove",
        "btnDocReject",
        "btnSubmitDocConfirm",
        # WHTEST-1198: 问题清单没有处理流程——状态筛选与 解决 / 忽略 / 重新打开 一并去掉（转需求入口也已下线）
        "issueStateFilter",
        "btnIssueResolve",
        "btnIssueDismissOpen",
        "btnIssueReopen",
    ):
        assert forbidden not in react_ui
    assert "data-row-review" not in workbench_tsx
    assert "openReqReviewDialog" not in react_ui
    assert "openBatchReviewDrawer" not in react_ui
    assert "documents/review/confirm" not in react_ui
    # WHTEST-1198: 页面不再改问题状态（reviews/issues/update 服务端保留兼容）；「转需求」前端
    # 入口与调用点也已整体下线（服务端 issue-to-req 保留兼容）
    assert "reviews/issues/update" not in react_ui
    assert "documents/review/issue-to-req" not in api_ts
    assert "api.issueToRequirement(" not in review_tsx
    # Manual confirm / issue processing copy must be gone from both language packs
    ui_i18n = (REQ_PLUGIN_DIR / "frontend" / "src" / "i18n" / "copies.js").read_text(encoding="utf-8")
    for forbidden_text in (
        "待人工确认",
        "已退回",
        "确认通过",
        "退回修改",
        "人工确认意见",
        "待处理",
        "已忽略",
        "标记已处理",
    ):
        assert forbidden_text not in ui_i18n


def test_legacy_pending_confirm_documents_count_as_reviewed(tmp_path: Path) -> None:
    """WHTEST-1198: 人工确认流程移除后，遗留 pending_confirm/rejected 文档按已评审统计与展示。

    AI 评审完成即「已评审」；历史库里的待确认/已退回行不得阻塞评审率，也不再有确认入口。
    """
    _parser, _diff, _ai_prompts, store_mod = _load_plugin_modules()
    worker_mod = _load_worker_module()
    store = store_mod.RequirementsStore(tmp_path / "req-legacy-review")
    rt = worker_mod.RequirementsRuntime(store)
    host = {"tenantId": "t-1", "projectId": "p-legacy", "userId": "u-1", "userDisplayName": "QA Lead"}

    imp = rt.handle_invoke(
        "documents/import",
        {
            "_host": host,
            "filename": "legacy-spec.md",
            "fileBase64": base64.b64encode("# 登录规范\n支持手机号登录。\n".encode()).decode("ascii"),
            "name": "登录规范",
            "autoSplitModules": False,
            "autoSplitRequirements": False,
        },
    )
    assert imp["ok"] is True
    doc_id = imp["document"]["id"]
    assert imp["document"]["reviewStatus"] == "unreviewed"

    for legacy_status in ("pending_confirm", "rejected"):
        with store._connect() as conn:
            conn.execute(
                "UPDATE documents SET review_status = ? WHERE id = ?",
                (legacy_status, doc_id),
            )
        ov = store.get_overview("t-1", "p-legacy")
        assert ov["documentCount"] == 1
        assert ov["approvedDocCount"] == 1
        assert ov["docReviewRate"] == 100
        assert "pendingDocConfirmCount" not in ov

    # The confirm action is gone from the worker surface as well.
    with pytest.raises(ValueError, match="Unknown action"):
        rt.handle_invoke(
            "documents/review/confirm",
            {"_host": host, "documentId": doc_id, "decision": "approved", "note": ""},
        )


def test_whtest1198_issue_flow_removed_from_ui_and_exports(tmp_path: Path) -> None:
    """WHTEST-1198：评审报告去掉人工确认与问题处理流程——页面、文案、导出三处一致。

    AI 审核完成即「已评审」；问题清单没有状态列 / 状态筛选 / 解决·忽略·重新打开，「转为需求」入口也已下线，问题只读展示；
    HTML / Markdown / CSV 导出不再带问题状态与确认意见。服务端的状态字段与更新接口保持兼容（历史数据原样保留）。
    """
    import csv
    import re
    import shutil
    import subprocess

    _parser, _diff, _ai_prompts, store_mod = _load_plugin_modules()
    worker_mod = _load_worker_module()
    # legacy DOM 控制器已 React 化：评审视图 DocReviewView.tsx、问题详情抽屉 review/IssueDetailDrawer.tsx、
    # 文档列表 DocsView.tsx、页面壳 RequirementsApp.tsx，接口层 pages/requirements/api.ts。
    front_dir = REQ_PLUGIN_DIR / "frontend"
    ui_dir = front_dir / "src"
    app_tsx = (ui_dir / "pages" / "requirements" / "RequirementsApp.tsx").read_text(encoding="utf-8")
    review_tsx = (ui_dir / "pages" / "requirements" / "components" / "DocReviewView.tsx").read_text(encoding="utf-8")
    issue_drawer = (ui_dir / "pages" / "requirements" / "components" / "review" / "IssueDetailDrawer.tsx").read_text(encoding="utf-8")
    docs_tsx = (ui_dir / "pages" / "requirements" / "components" / "DocsView.tsx").read_text(encoding="utf-8")
    format_ts = (ui_dir / "pages" / "requirements" / "utils" / "format.ts").read_text(encoding="utf-8")
    api_ts = (ui_dir / "pages" / "requirements" / "api.ts").read_text(encoding="utf-8")
    ui_i18n = (ui_dir / "i18n" / "copies.js").read_text(encoding="utf-8")
    ui_css = (ui_dir / "styles" / "requirements.css").read_text(encoding="utf-8")
    react_ui = app_tsx + review_tsx + issue_drawer + docs_tsx + api_ts

    # 1. 报告页：没有步骤条与 确认通过 / 退回修改，操作只剩 评审维度 / 导出报告 / 重新 AI 审核
    assert "{copy.manageReviewDims}" in review_tsx
    assert "{copy.exportReport}" in review_tsx
    assert "{runLabel}" in review_tsx  # 主操作按钮（发起 / 重审）
    for removed in (
        "docConfirmDialog",
        "btnDocApprove",
        "btnDocReject",
        "btnSubmitDocConfirm",
        "stepper",
        "step-card",
    ):
        assert removed not in react_ui
    assert ".stepper {" not in ui_css and ".step-card" not in ui_css
    # 部分维度失败仍如实显示并可重试：去掉确认不等于隐藏失败
    assert "copy.docReviewPartialBannerTitle(failedChecks.length)" in review_tsx
    assert "copy.retryFailedDimsBtn(failedDims.length)" in review_tsx

    # 2. 文档列表：评审状态只有 未评审 / AI 审核中 / 已评审，没有「待人工确认」这一档
    sel_start = docs_tsx.index("aria-label={copy.ariaDocStatusFilter}")
    doc_filter = docs_tsx[sel_start : docs_tsx.index("req-toolbar-right", sel_start)]
    assert doc_filter.count("value:") == 4
    for status in ("unreviewed", "reviewing", "approved"):
        assert f"value: '{status}'" in doc_filter
    assert "pending_confirm" not in doc_filter and "rejected" not in doc_filter
    # 历史库里的 pending_confirm / rejected 行按已评审展示（别名归一化，不新增筛选档）
    assert "pending_confirm: 'approved'" in format_ts and "rejected: 'approved'" in format_ts

    # 3. 「问题报告」页签已整体移除（用户裁决功能冗余）：页签按钮、工作台面板、工作台专属
    #    取数与状态全部下线；评审问题只在「文档评审」弹窗里产生与查看，详情抽屉只读展示
    for removed in (
        "tabMainIssues",
        "mainIssuesBadge",
        "mainIssuesPane",
        "issueFilterKeyword",
        "issueSeverityFilter",
        "btnIssuesManageDims",
        "btnIssuesDocReport",
        "unifiedIssuesTable",
        "unifiedIssuesBody",
        "issuesPagerPages",
    ):
        assert removed not in react_ui
    for obsolete in ("refreshUnifiedIssues", "renderUnifiedIssuesView", "ISSUE_LIST_STATE", "state.issuesView"):
        assert obsolete not in react_ui
    # 主视图切换不再接受 issues：MainView 域只剩 docs / reqs / compare（只锁语义，不锁引号
    # 风格——仓库历史格式化已把源码统一为双引号字面量）
    assert 'MainView = "docs" | "reqs" | "compare"' in app_tsx
    assert "'issues'" not in app_tsx
    assert "mainTabIssues" not in ui_i18n and "lblIssue:" not in ui_i18n
    # 「转需求」前端入口已下线：抽屉只剩只读展示与关闭，页面不再有转换调用
    for gone in ("canConvert", "copy.convertToReq", "scope === 'document'"):
        assert gone not in issue_drawer
    assert "documents/review/issue-to-req" not in api_ts
    assert "api.issueToRequirement(" not in review_tsx
    # 问题详情里不再有「状态」属性与「处理说明」
    for obsolete in ("状态", "lblState", "issueStates", "resolutionNote"):
        assert obsolete not in issue_drawer
    assert "reviews/issues/update" not in react_ui and "documents/review/issue-update" not in react_ui
    assert "documents/review/confirm" not in react_ui
    # 报告页「发现问题清单」只剩 5 列（编号 / 标题 / 维度 / 位置 / 严重度），状态列已收掉
    issue_cols = review_tsx[review_tsx.index("const issueColumns") : review_tsx.index("const renderReport")]
    assert issue_cols.count("title: copy.") == 5
    for obsolete in ("issueStates", "lblState", "col-ui-state", "col-issue-state", "issue-inline-panel"):
        for src in (react_ui, ui_i18n, ui_css):
            assert obsolete not in src, f"{obsolete} 不应残留在插件页面"

    # 4. 文案中英成对：旧口径两个语言包都不出现，新口径两边都有
    for obsolete_text in (
        "待人工确认",
        "已退回",
        "确认通过",
        "退回修改",
        "人工确认意见",
        "待处理",
        "已处理",
        "已忽略",
        "标记已处理",
        "处理说明",
        "Mark Resolved",
        "Confirm Dismiss",
        "Pending Confirmation",
    ):
        assert obsolete_text not in ui_i18n
    node = shutil.which("node")
    assert node, "node is required to check the plugin UI dictionaries"
    script = r"""
globalThis.window = {};
const _fs = require('fs'); const _path = require('path'); new Function('window', _fs.readFileSync(_path.join(process.argv[1], 'i18n', 'copies.js'), 'utf8').replace(/export default COPIES;?/, 'window.REQ_I18N = COPIES;'))(window);
const I = window.REQ_I18N;
const zhKeys = Object.keys(I.zh).sort(), enKeys = Object.keys(I.en).sort();
console.log(JSON.stringify({
  symmetric: JSON.stringify(zhKeys) === JSON.stringify(enKeys),
  cardIssuesGone: !("cardIssues" in I.zh) && !("cardIssues" in I.en),
  noMeta: !("cardIssuesMeta" in I.zh) && !("cardIssuesMeta" in I.en),
  docStatuses: [Object.keys(I.zh.docStatusLabels).join(","), Object.keys(I.en.docStatusLabels).join(",")],
}));
"""
    proc = subprocess.run(
        [node, "-e", script, str(ui_dir)], capture_output=True, text=True, check=True
    )
    copy = json.loads(proc.stdout.strip())
    assert copy["symmetric"] is True
    assert copy["cardIssuesGone"] is True
    assert copy["docStatuses"] == ["unreviewed,reviewing,approved"] * 2
    # 概览卡已随「插件只供指标」下架（前端插件契约 §4.2 / §9）：React 卡组件删除，评审问题只留在文档评审弹窗
    assert copy["noMeta"] is True
    assert not (ui_dir / "pages" / "requirements" / "components" / "OverviewCard.tsx").exists()

    # 5. 数据层：AI 审核完成即已评审；状态字段与更新接口保持兼容；页面口径的列表只列尚未转需求的问题
    store = store_mod.RequirementsStore(tmp_path / "req-1198-export")
    rt = worker_mod.RequirementsRuntime(store)
    host = {"tenantId": "t-1", "projectId": "p-1198", "userId": "u-1", "userDisplayName": "QA Lead"}
    imp = rt.handle_invoke(
        "documents/import",
        {
            "_host": host,
            "filename": "pay-spec.md",
            "fileBase64": base64.b64encode("# 支付规范\n支持余额支付。\n".encode()).decode("ascii"),
            "name": "支付规范",
            "autoSplitModules": False,
            "autoSplitRequirements": False,
        },
    )
    assert imp["ok"] is True
    doc_id = imp["document"]["id"]
    applied = rt.handle_invoke(
        "documents/review/apply-ai",
        {
            "_host": host,
            "documentId": doc_id,
            "model": "mock",
            "language": "zh",
            "rawText": json.dumps(
                {
                    "conclusion": "pass_with_issues",
                    "summary": "发现 3 处缺口",
                    "checklist": [{"item": "业务规则与字段约束", "result": "warn", "note": "缺限额"}],
                    "issues": [
                        {
                            "title": "缺少单笔支付限额",
                            "location": "第2章 余额支付",
                            "severity": "high",
                            "description": "未定义单笔上限",
                            "suggestion": "补充单笔 5 万元上限",
                        },
                        {
                            "title": "缺少退款时效说明",
                            "location": "第3章 退款",
                            "severity": "medium",
                            "description": "未说明退款到账时效",
                            "suggestion": "补充 T+1 到账",
                        },
                        {
                            "title": "缺少对账文件字段定义",
                            "location": "第4章 对账",
                            "severity": "low",
                            "description": "对账文件字段未定义",
                            "suggestion": "补充对账字段表",
                        },
                    ],
                },
                ensure_ascii=False,
            ),
        },
    )
    assert applied["ok"] is True
    # 没有「待人工确认」中间态：审核一落库就是已评审
    assert applied["document"]["reviewStatus"] == "approved"
    assert applied["review"]["status"] == "approved"
    issue_open, issue_resolved, issue_dismissed = applied["issues"]

    # 历史数据里的状态字段原样保留、不用迁移：更新接口仍可用（页面不再调用）
    legacy_notes = ("历史处理备注", "历史忽略备注")
    for issue, legacy_state, note in zip(
        (issue_resolved, issue_dismissed), ("resolved", "dismissed"), legacy_notes, strict=True
    ):
        changed = rt.handle_invoke(
            "reviews/issues/update",
            {"_host": host, "issueId": issue["id"], "state": legacy_state, "resolutionNote": note},
        )
        assert changed["ok"] is True and changed["issue"]["state"] == legacy_state
    detail = rt.handle_invoke("documents/review/get", {"_host": host, "documentId": doc_id})
    assert [i["state"] for i in detail["issues"]] == ["open", "resolved", "dismissed"]

    # 页面口径的列表只列尚未转需求的问题：历史 已处理 / 已忽略 的行不会重新出现
    def open_issue_total() -> int:
        return int(
            rt.handle_invoke(
                "reviews/issues/list", {"_host": host, "scope": "document", "state": "open"}
            )["total"]
        )

    assert open_issue_total() == 1
    # 「转需求」服务端动作保留兼容：转完即离开问题列表（前端入口已下线，此处只走数据面校验）
    converted = rt.handle_invoke(
        "documents/review/issue-to-req", {"_host": host, "issueId": issue_open["id"]}
    )
    assert converted["ok"] is True and converted["issue"]["state"] == "converted"
    assert open_issue_total() == 0
    assert "const canConvert" not in issue_drawer

    # 6. 导出（HTML / Markdown / CSV × 中英）：问题清单仍完整，但不带问题状态、处理备注与确认意见
    titles = ("缺少单笔支付限额", "缺少退款时效说明", "缺少对账文件字段定义")
    for fmt in ("html", "md", "csv"):
        for lang in ("zh", "en"):
            exported = rt.handle_invoke(
                "documents/review/export",
                {"_host": host, "documentId": doc_id, "format": fmt, "language": lang},
            )
            assert exported["ok"] is True, (fmt, lang)
            content = exported["content"]
            for title in titles:
                assert title in content, (fmt, lang, title)
            for leaked in ("待处理", "已处理", "已忽略", *legacy_notes, "state-pill", "人工确认意见"):
                assert leaked not in content, (fmt, lang, leaked)
            for leaked_en in ("Resolved", "Dismissed", "Pending Confirmation", "Reviewer Confirmation Note"):
                assert leaked_en not in content, (fmt, lang, leaked_en)
            assert re.search(r"\bOpen\b", content) is None, (fmt, lang)
            # 报告头部的文档评审状态仍在（CSV 只有问题行），且是新口径（已评审 / Reviewed）
            if fmt != "csv":
                assert ("已评审" if lang == "zh" else "Reviewed") in content, (fmt, lang)
    csv_export = rt.handle_invoke(
        "documents/review/export",
        {"_host": host, "documentId": doc_id, "format": "csv", "language": "zh"},
    )
    csv_rows = list(csv.reader(io.StringIO(csv_export["content"].lstrip("\ufeff"))))
    # t-919: CSV 新增「已合并来源」列（本 run 未去重时整列为空）
    assert csv_rows[0] == [
        "编号",
        "问题标题",
        "严重度",
        "检查维度",
        "位置",
        "问题描述",
        "修改建议",
        "已合并来源",
        "负责人",
        "文档名称",
        "文档版本",
        "综合评分",
    ]
    assert len(csv_rows) == 4


def test_apply_issue_suggestion_strips_only_true_list_prefixes(tmp_path: Path) -> None:
    """Applying a suggestion into acceptance criteria strips only real list prefixes (WHTEST-845).

    ``str.lstrip`` semantics ate every leading digit plus whatever followed ("2FA 必须…" → "FA 必须…",
    "2024 年前…" → "年前…"); body lines that merely start with a number must land verbatim.
    """
    _parser, _diff, _ai_prompts, store_mod = _load_plugin_modules()
    store = store_mod.RequirementsStore(tmp_path / "req-apply-sugg")
    tenant_id, project_id = "t-1", "p-845"

    req = store.create_requirement(
        tenant_id=tenant_id,
        project_id=project_id,
        title="登录安全基线",
        description="登录链路的安全要求。",
        acceptance_criteria=["验证码60秒内不可重复发送"],
        actor="QA Owner",
    )
    with store._connect() as conn:
        conn.execute(
            """
            INSERT INTO review_issues (
                id, tenant_id, project_id, scope, document_id, requirement_id,
                code, title, location, severity, check_item, description, suggestion,
                state, resolution_note, owner, created_at, updated_at
            ) VALUES (?, ?, ?, 'requirement', NULL, ?, 'ISS-845', '缺少 2FA 与整改期限条款', '验收标准', 'high', '', '', ?, 'open', '', '', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')
            """,
            (
                "iss-845",
                tenant_id,
                project_id,
                req["id"],
                (
                    "2FA 必须在登录后 30 秒内完成\n"
                    "2024 年前完成整改\n"
                    "1. 风控判定须留痕\n"
                    "- 1.5 秒内完成风控判定"
                ),
            ),
        )

    res = store.apply_issue_suggestion(
        tenant_id, project_id, "iss-845", requirement_id=req["id"], target="acceptance_criteria"
    )

    # Digit-leading body lines survive verbatim; only genuine ordinal/bullet prefixes are stripped.
    assert res["requirement"]["acceptanceCriteria"] == [
        "验证码60秒内不可重复发送",
        "2FA 必须在登录后 30 秒内完成",
        "2024 年前完成整改",
        "风控判定须留痕",
        "1.5 秒内完成风控判定",
    ]
    assert res["issue"]["state"] == "resolved"


def test_bridge_ai_limits_scale_with_model_context_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Bridge prompt/output caps scale dynamically with active model contextWindow & maxOutput, not hardcoded 32K."""
    from wharttest_server.plugin_bridge_routes import resolve_bridge_ai_limits

    monkeypatch.delenv("WHARTTEST_BRIDGE_AI_MAX_PROMPT_CHARS", raising=False)

    small = resolve_bridge_ai_limits({"contextWindow": "16K", "maxOutput": 4096})
    medium = resolve_bridge_ai_limits({"contextWindow": "128K", "maxOutput": 8192})
    large = resolve_bridge_ai_limits({"contextWindow": "1M", "maxOutput": 65536})

    assert small.context_window_tokens == 16_000
    assert 10_000 < small.max_prompt_chars < 20_000
    assert small.max_output_tokens == 4096

    assert medium.context_window_tokens == 128_000
    assert medium.max_prompt_chars > 100_000
    assert medium.max_output_tokens == 8192

    assert large.context_window_tokens == 1_000_000
    assert large.max_prompt_chars > 1_000_000
    assert large.max_output_tokens == 65_536
    assert large.default_output_tokens == 65_536
    assert large.max_system_chars > small.max_system_chars

    # Operator env override caps ceiling fail-closed
    monkeypatch.setenv("WHARTTEST_BRIDGE_AI_MAX_PROMPT_CHARS", "50000")
    capped = resolve_bridge_ai_limits({"contextWindow": "1M", "maxOutput": 65536})
    assert capped.max_prompt_chars == 50_000
    monkeypatch.delenv("WHARTTEST_BRIDGE_AI_MAX_PROMPT_CHARS", raising=False)

    # Requirements worker honors host-injected aiLimits instead of truncating at 20K
    _parser, _diff, _ai_prompts, store_mod = _load_plugin_modules()
    worker_mod = _load_worker_module()
    rt = worker_mod.RequirementsRuntime(store_mod.RequirementsStore(tmp_path / "req-dyn-limit"))

    long_tail_marker = "TAIL_RULE_UNIQUE_9981"
    long_doc = (
        "# 第一章 概述\n"
        + ("这是业务详细规则描述内容。" * 2500)
        + f"\n# 第二章 尾部约束\n最终关键约束：{long_tail_marker}\n"
    ).encode("utf-8")
    assert len(long_doc.decode("utf-8")) > 30_000

    host_128k = {
        "tenantId": "t-1",
        "projectId": "p-dyn",
        "userId": "u-1",
        "userDisplayName": "Tester",
        "aiLimits": {
            "contextWindowTokens": medium.context_window_tokens,
            "maxPromptChars": medium.max_prompt_chars,
            "maxSystemChars": medium.max_system_chars,
            "maxOutputTokens": medium.max_output_tokens,
        },
    }
    imp = rt.handle_invoke(
        "documents/import",
        {
            "_host": host_128k,
            "filename": "long_prd.md",
            "fileBase64": base64.b64encode(long_doc).decode("ascii"),
            "autoSplitModules": True,
            "autoSplitRequirements": False,
        },
    )
    assert imp["ok"] is True
    doc_id = imp["document"]["id"]

    prep = rt.handle_invoke(
        "ai/prepare-doc-review",
        {"_host": host_128k, "documentId": doc_id, "language": "zh"},
    )
    assert prep["ok"] is True
    assert prep["maxTokens"] == medium.max_output_tokens
    assert long_tail_marker in prep["prompt"]
    assert "已截断中间" not in prep["prompt"]
    assert f"文档 ID：{doc_id}" in prep["prompt"]
    assert "文档完整章节目录" in prep["prompt"]


def test_t1_dispatch_caches_host_ai_limits_per_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T1 `_host.aiLimits` hits PG once per (tenant, project) per TTL instead of once per call (WHTEST-846)."""
    from wharttest_server.plugin_bridge_routes import resolve_bridge_ai_limits
    from wharttest_server.runtime import install_dispatch

    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    monkeypatch.delenv("WHARTTEST_BRIDGE_AI_MAX_PROMPT_CHARS", raising=False)

    rt = PlatformRuntime()
    rt.host = type("FakeHost", (), {})()
    seen_limits: list[dict[str, int]] = []

    class _FakeT1Client:
        async def invoke(
            self,
            action: str,
            payload: dict[str, Any] | None = None,
            *,
            tenant: str = "t-1",
            timeout: float = 5.0,
        ) -> dict[str, Any]:
            assert payload is not None
            seen_limits.append(dict(payload["_host"]["aiLimits"]))
            return {"ok": True}

    manifest = PluginManifest(
        id="com.acme.poller",
        name="Poller",
        kind="integration",
        tier="T1",
        distribution="source",
        source=SourceSpec(repo="https://example.com/r", ref="v1", checksum="sha256:00"),
        permissions=["project.view"],
        entry=EntrySpec(transport="jsonrpc", command=["python", "-u", "backend/worker.py"]),
    )
    rt.registry["com.acme.poller"] = type("P", (), {"manifest": manifest})()  # type: ignore[assignment]
    rt.host.entries = [
        type("E", (), {"id": "com.acme.poller", "state": "active", "manifest": manifest})()
    ]
    rt.host.contributions = [
        Contribution(
            plugin_id="com.acme.poller",
            point="t1.client",
            id="c",
            label="Poller",
            value=_FakeT1Client(),
        )
    ]
    rt._record_event = lambda *_args, **_kwargs: None  # type: ignore[method-assign]

    calls: list[str] = []
    fail_next = False

    async def _list_models(tenant_id: str, project_id: str) -> list[dict[str, Any]]:
        calls.append(f"{tenant_id}:{project_id}")
        # Yield so concurrent dispatches pile up on the same in-flight lookup instead of racing PG.
        await asyncio.sleep(0)
        if fail_next:
            raise RuntimeError("pg unavailable")
        return [
            {
                "id": "pmdl-ctx",
                "modelType": "chat",
                "enabled": True,
                "apiKey": "k",
                "contextWindow": "128K",
                "maxOutput": 8192,
            }
        ]

    monkeypatch.setattr(rt.core.project_config, "list_project_models_runtime", _list_models)

    def _as_dict(limits: Any) -> dict[str, int]:
        return {
            "contextWindowTokens": limits.context_window_tokens,
            "maxPromptChars": limits.max_prompt_chars,
            "maxSystemChars": limits.max_system_chars,
            "maxOutputTokens": limits.max_output_tokens,
            "concurrency": limits.concurrency,
        }

    expected = _as_dict(resolve_bridge_ai_limits({"contextWindow": "128K", "maxOutput": 8192}))
    fallback = _as_dict(resolve_bridge_ai_limits(None))

    async def _dispatch(project_id: str) -> dict[str, int]:
        await rt.dispatch_plugin_http(
            "com.acme.poller",
            "POST",
            "documents/list",
            query={},
            body={},
            headers={},
            project_id=project_id,
        )
        return seen_limits[-1]

    def _expire(project_id: str) -> None:
        stamp, cached = rt._t1_ai_limits_cache[("t-1", project_id)]
        rt._t1_ai_limits_cache[("t-1", project_id)] = (
            stamp - install_dispatch._T1_AI_LIMITS_TTL_SECONDS - 1,
            cached,
        )

    async def _scenario() -> None:
        nonlocal fail_next

        # A page refresh fans out 3 concurrent T1 calls: one shared lookup, not three.
        burst = await asyncio.gather(*(_dispatch("p-cache") for _ in range(3)))
        assert burst == [expected] * 3
        assert calls == ["t-1:p-cache"]
        # Read / poll calls inside the TTL never touch PG again.
        assert await _dispatch("p-cache") == expected
        assert calls == ["t-1:p-cache"]
        # Another project is another cache entry.
        assert await _dispatch("p-other") == expected
        assert calls == ["t-1:p-cache", "t-1:p-other"]
        # Past the TTL the entry is recomputed.
        _expire("p-cache")
        assert await _dispatch("p-cache") == expected
        assert calls == ["t-1:p-cache", "t-1:p-other", "t-1:p-cache"]
        # A failed lookup falls back to default budgets and is not cached: the next call retries.
        fail_next = True
        _expire("p-cache")
        assert await _dispatch("p-cache") == fallback
        assert len(calls) == 4
        fail_next = False
        assert await _dispatch("p-cache") == expected
        assert len(calls) == 5
        assert rt._t1_ai_limits_inflight == {}

    asyncio.run(_scenario())


def test_doc_review_incremental_retry_merges_only_failed_dimension(tmp_path: Path) -> None:
    """Retrying only the failed dimension merges into the latest review without wiping other dimensions or triaged issues."""
    _parser, _diff, _ai_prompts, store_mod = _load_plugin_modules()
    worker_mod = _load_worker_module()
    rt = worker_mod.RequirementsRuntime(store_mod.RequirementsStore(tmp_path / "req-partial-merge"))
    host = {"tenantId": "t-1", "projectId": "p-merge", "userId": "u-1", "userDisplayName": "QA Lead"}

    md_bytes = "# 登录模块\n用户通过手机号 + 验证码登录。\n# 权限安全\n普通用户不可访问管理端。\n".encode()
    imp = rt.handle_invoke(
        "documents/import",
        {
            "_host": host,
            "filename": "auth_spec.md",
            "fileBase64": base64.b64encode(md_bytes).decode("ascii"),
            "autoSplitModules": True,
            "autoSplitRequirements": False,
        },
    )
    assert imp["ok"] is True
    doc_id = imp["document"]["id"]
    dims = rt.handle_invoke("review-dimensions/list", {"_host": host, "language": "zh"})["items"][:3]
    assert len(dims) == 3
    d0, d1, d2 = dims[0], dims[1], dims[2]

    # Step 1: Initial 3-dimension review where d0 & d1 succeed and d2 fails
    first = rt.handle_invoke(
        "documents/review/apply-ai",
        {
            "_host": host,
            "documentId": doc_id,
            "model": "glm-5.3-flash",
            "language": "zh",
            "dimensionResults": [
                {
                    "dimensionId": d0["id"],
                    "dimensionName": d0["name"],
                    "rawText": json.dumps(
                        {
                            "item": d0["name"],
                            "result": "pass",
                            "score": 92,
                            "note": "结构清晰完整",
                            "issues": [],
                        },
                        ensure_ascii=False,
                    ),
                },
                {
                    "dimensionId": d1["id"],
                    "dimensionName": d1["name"],
                    "rawText": json.dumps(
                        {
                            "item": d1["name"],
                            "result": "warn",
                            "score": 76,
                            "note": "验证码规则缺少频率限制",
                            "issues": [
                                {
                                    "title": "缺少验证码发送频率上限",
                                    "location": "登录模块",
                                    "severity": "medium",
                                    "description": "未定义同手机号每分钟最多发送次数",
                                    "suggestion": "限制 60 秒 1 次、每日 10 次",
                                }
                            ],
                        },
                        ensure_ascii=False,
                    ),
                },
                {
                    "dimensionId": d2["id"],
                    "dimensionName": d2["name"],
                    "rawText": "",
                    "error": "upstream timeout",
                },
            ],
        },
    )
    assert first["ok"] is True
    review_id_1 = first["review"]["id"]
    assert len(first["failedDimensions"]) == 1
    assert first["failedDimensions"][0]["name"] == d2["name"]
    checks_1 = first["review"]["checklist"]
    assert len(checks_1) == 3
    assert checks_1[2].get("failed") is True
    assert checks_1[2]["score"] is None
    assert len(first["issues"]) == 1
    d1_issue_id = first["issues"][0]["id"]

    # User resolves d1's issue before retrying d2
    upd = rt.handle_invoke(
        "documents/review/issue-update",
        {
            "_host": host,
            "issueId": d1_issue_id,
            "state": "resolved",
            "resolutionNote": "已在规范 2.3 节补齐频控",
        },
    )
    assert upd["ok"] is True and upd["issue"]["state"] == "resolved"

    # Step 2: Retry ONLY d2 with mergeExisting=True
    merged = rt.handle_invoke(
        "documents/review/apply-ai",
        {
            "_host": host,
            "documentId": doc_id,
            "model": "glm-5.3-flash",
            "language": "zh",
            "mergeExisting": True,
            "dimensionResults": [
                {
                    "dimensionId": d2["id"],
                    "dimensionName": d2["name"],
                    "rawText": json.dumps(
                        {
                            "item": d2["name"],
                            "result": "warn",
                            "score": 80,
                            "note": "异常超时提示需补充",
                            "issues": [
                                {
                                    "title": "登录接口超时缺少降级提示",
                                    "location": "登录模块",
                                    "severity": "low",
                                    "description": "网络异常时未说明重试指引",
                                    "suggestion": "补充 5 秒超时提示与重发按钮",
                                }
                            ],
                        },
                        ensure_ascii=False,
                    ),
                }
            ],
        },
    )
    assert merged["ok"] is True
    assert merged["merged"] is True
    assert merged["failedDimensions"] == []
    # Merged in-place on the same review_id; d0 & d1 preserved, d2 updated with real score
    assert merged["review"]["id"] == review_id_1
    checks_2 = merged["review"]["checklist"]
    assert [c["item"] for c in checks_2] == [d0["name"], d1["name"], d2["name"]]
    assert checks_2[0]["score"] == 92
    assert checks_2[1]["score"] == 76
    assert checks_2[2]["score"] == 80
    assert not checks_2[2].get("failed")
    assert merged["review"]["score"] == round((92 + 76 + 80) / 3)
    assert "未完成审核" not in merged["review"]["aiSummary"]

    # Both d1's resolved issue (state intact!) and d2's newly found issue are present, no duplicates
    issues_2 = {i["title"]: i for i in merged["issues"]}
    assert len(issues_2) == 2
    assert issues_2["缺少验证码发送频率上限"]["id"] == d1_issue_id
    assert issues_2["缺少验证码发送频率上限"]["state"] == "resolved"
    assert issues_2["缺少验证码发送频率上限"]["resolutionNote"] == "已在规范 2.3 节补齐频控"
    assert issues_2["登录接口超时缺少降级提示"]["state"] == "open"
    assert issues_2["登录接口超时缺少降级提示"]["checkItem"] == d2["name"]

    # Step 3: Re-auditing d2 again replaces only d2's stale open issue (does not duplicate or wipe d1)
    re_merged = rt.handle_invoke(
        "documents/review/apply-ai",
        {
            "_host": host,
            "documentId": doc_id,
            "model": "glm-5.3-flash",
            "language": "zh",
            "mergeExisting": True,
            "dimensionResults": [
                {
                    "dimensionId": d2["id"],
                    "dimensionName": d2["name"],
                    "rawText": json.dumps(
                        {
                            "item": d2["name"],
                            "result": "pass",
                            "score": 95,
                            "note": "异常与降级均已完善",
                            "issues": [],
                        },
                        ensure_ascii=False,
                    ),
                }
            ],
        },
    )
    assert re_merged["ok"] is True
    assert re_merged["review"]["checklist"][2]["score"] == 95
    assert [i["title"] for i in re_merged["issues"]] == ["缺少验证码发送频率上限"]
    assert re_merged["issues"][0]["state"] == "resolved"


def test_doc_review_dimension_merge_without_existing_review_creates_fresh_row(tmp_path: Path) -> None:
    """merge 路径在文档尚无任何评审行时优雅落为新评审行（t-1212 回归）。

    对话侧逐维度评审每维度单独走 merge 载荷：首个维度落库时还没有评审行，
    merge_document_ai_review_dimensions 必须兜底建新行（而不是报错），后续维度合并进同一行。
    """
    _parser, _diff, _ai_prompts, store_mod = _load_plugin_modules()
    worker_mod = _load_worker_module()
    rt = worker_mod.RequirementsRuntime(store_mod.RequirementsStore(tmp_path / "req-merge-fresh"))
    host = {"tenantId": "t-1", "projectId": "p-merge-fresh", "userId": "u-1", "userDisplayName": "QA Lead"}

    md_bytes = "# 登录模块\n用户通过手机号 + 验证码登录。\n".encode()
    imp = rt.handle_invoke(
        "documents/import",
        {
            "_host": host,
            "filename": "auth_merge_fresh.md",
            "fileBase64": base64.b64encode(md_bytes).decode("ascii"),
            "autoSplitModules": True,
            "autoSplitRequirements": False,
        },
    )
    assert imp["ok"] is True
    doc_id = imp["document"]["id"]
    dims = rt.handle_invoke("review-dimensions/list", {"_host": host, "language": "zh"})["items"][:2]
    d0, d1 = dims[0], dims[1]

    def dim_raw(dim: dict[str, Any], result: str, score: int, issue_title: str | None = None) -> str:
        body: dict[str, Any] = {"item": dim["name"], "result": result, "score": score, "note": "", "issues": []}
        if issue_title:
            body["issues"] = [
                {
                    "title": issue_title,
                    "location": "登录模块",
                    "severity": "medium",
                    "description": issue_title,
                    "suggestion": "建议补充",
                }
            ]
        return json.dumps(body, ensure_ascii=False)

    def merge_payload(dim: dict[str, Any], raw: str) -> dict[str, Any]:
        # 与对话侧工具（requirement_tools 单维度路径）同构的 apply 载荷
        return {
            "_host": host,
            "documentId": doc_id,
            "model": "glm-5.3-flash",
            "language": "zh",
            "mergeExisting": True,
            "dimensionResults": [
                {"dimensionId": dim["id"], "dimensionName": dim["name"], "rawText": raw}
            ],
        }

    # Step 1: 首个维度走 merge 路径且文档尚无评审行 —— 兜底为新评审行而不是报错
    first = rt.handle_invoke("documents/review/apply-ai", merge_payload(d0, dim_raw(d0, "warn", 76, "缺少验证码频率上限")))
    assert first["ok"] is True
    assert first["merged"] is True
    review_id_1 = first["review"]["id"]
    assert [c["item"] for c in first["review"]["checklist"]] == [d0["name"]]
    assert first["review"]["checklist"][0]["score"] == 76
    assert [i["title"] for i in first["issues"]] == ["缺少验证码频率上限"]

    # Step 2: 第二个维度合并进同一评审行 —— dim1 检查项与问题全部保留，总分按合并后重算
    second = rt.handle_invoke("documents/review/apply-ai", merge_payload(d1, dim_raw(d1, "fail", 40, "权限模型缺失")))
    assert second["ok"] is True
    assert second["review"]["id"] == review_id_1
    assert [c["item"] for c in second["review"]["checklist"]] == [d0["name"], d1["name"]]
    assert [c["score"] for c in second["review"]["checklist"]] == [76, 40]
    assert {i["title"] for i in second["issues"]} == {"缺少验证码频率上限", "权限模型缺失"}
    assert second["review"]["score"] == round((76 + 40) / 2)

    # Step 3: dim2 重跑替换同维度旧项 —— dim1 问题不动，不产生重复行
    rerun = rt.handle_invoke("documents/review/apply-ai", merge_payload(d1, dim_raw(d1, "pass", 95)))
    assert rerun["ok"] is True
    assert rerun["review"]["id"] == review_id_1
    assert rerun["review"]["checklist"][1]["score"] == 95
    assert [i["title"] for i in rerun["issues"]] == ["缺少验证码频率上限"]
    assert rerun["review"]["score"] == round((76 + 95) / 2)
    assert len(rerun["history"]) == 1


def test_conversation_review_tool_single_dimensions_end_to_end_keep_all_dimensions(tmp_path: Path) -> None:
    """端到端口径（t-1212）：对话工具 dim1 → dim2 → 评审视图同时含两维度 issues，总分重算。

    工具链路用真实 RequirementsRuntime 承接（documents/review/apply-ai 等动作直派插件 worker），
    一次性模型出口按脚本返回各维度 JSON；断言最终评审视图不丢前序维度。
    """
    _parser, _diff, _ai_prompts, store_mod = _load_plugin_modules()
    worker_mod = _load_worker_module()
    rt = worker_mod.RequirementsRuntime(store_mod.RequirementsStore(tmp_path / "req-e2e-dims"))
    host = {"tenantId": "t-1", "projectId": "p-e2e-dims", "userId": "u-1", "userDisplayName": "QA Lead"}

    md_bytes = "# 登录模块\n用户通过手机号 + 验证码登录。\n# 权限安全\n普通用户不可访问管理端。\n".encode()
    imp = rt.handle_invoke(
        "documents/import",
        {
            "_host": host,
            "filename": "auth_e2e.md",
            "fileBase64": base64.b64encode(md_bytes).decode("ascii"),
            "autoSplitModules": True,
            "autoSplitRequirements": False,
        },
    )
    assert imp["ok"] is True
    doc_id = imp["document"]["id"]
    dims = rt.handle_invoke("review-dimensions/list", {"_host": host, "language": "zh"})["items"][:2]
    d0, d1 = dims[0], dims[1]

    def dim_raw(dim: dict[str, Any], result: str, score: int, issue_title: str) -> str:
        return json.dumps(
            {
                "item": dim["name"],
                "result": result,
                "score": score,
                "note": "",
                "issues": [
                    {
                        "title": issue_title,
                        "location": "登录模块",
                        "severity": "medium",
                        "description": issue_title,
                        "suggestion": "建议补充",
                    }
                ],
            },
            ensure_ascii=False,
        )

    class ScriptedOneShot:
        """按脚本顺序返回各维度 / 去重输出的一次性模型桩。"""

        def __init__(self, outputs: list[str]) -> None:
            self._outputs = list(outputs)

        def model_key(self) -> str:
            return "mock-model-id"

        async def __call__(self, input: Any) -> Any:  # noqa: A002 - 契约形参名
            return SimpleNamespace(text=self._outputs.pop(0), model_name="mock-model", model_id="mock-model-id")

    async def _invoke(plugin_id: str, action: str, payload: dict[str, Any], *, project_id: str, method: str = "POST") -> dict[str, Any]:
        return rt.handle_invoke(action, {"_host": host, **payload})

    one_shot = ScriptedOneShot(
        [
            dim_raw(d0, "warn", 76, "缺少验证码频率上限"),
            dim_raw(d1, "fail", 40, "权限模型缺失"),
            json.dumps({"groups": []}, ensure_ascii=False),
        ]
    )

    async def _one_shot_factory(tenant_id: str, project_id: str) -> ScriptedOneShot:
        return one_shot

    deps = DomainDeps(
        resolve_project_context=lambda requested=None: (host["tenantId"], host["projectId"], "演示项目"),
        invoke_plugin_action=_invoke,
        one_shot_factory=_one_shot_factory,
    )
    tool = next(t for t in build_requirement_tools(deps=deps) if t.name == REQUIREMENT_REVIEW_GENERATE_TOOL_NAME)

    loop = asyncio.new_event_loop()
    try:
        run_dim1 = tool.handler(RequirementReviewGenerateInput(documentId=doc_id, dimensionId=d0["id"]))
        run_dim2 = tool.handler(RequirementReviewGenerateInput(documentId=doc_id, dimensionId=d1["id"]))
        r1 = loop.run_until_complete(run_dim1)
        r2 = loop.run_until_complete(run_dim2)
    finally:
        loop.close()
    assert r1["ok"] is True and r2["ok"] is True

    # 评审视图（documents/review/get 同页面口径）同时含两维度的检查项与 issues
    view = rt.handle_invoke("documents/review/get", {"_host": host, "documentId": doc_id})
    assert view["ok"] is True
    assert [c["item"] for c in view["review"]["checklist"]] == [d0["name"], d1["name"]]
    assert [c["score"] for c in view["review"]["checklist"]] == [76, 40]
    assert {i["title"] for i in view["issues"]} == {"缺少验证码频率上限", "权限模型缺失"}
    # 总分按合并后重算；全程只有一份评审行（合并，而不是被最后一个维度顶掉）
    assert view["review"]["score"] == round((76 + 40) / 2)
    assert len(view["history"]) == 1


def test_review_issues_list_supports_server_pagination_and_clamps_page(tmp_path: Path) -> None:
    """reviews/issues/list paginates filtered issues, clamps out-of-range page, and keeps limit-only compatibility."""
    _parser, _diff, _ai_prompts, store_mod = _load_plugin_modules()
    worker_mod = _load_worker_module()
    rt = worker_mod.RequirementsRuntime(store_mod.RequirementsStore(tmp_path / "req-issues-pager"))
    host = {"tenantId": "t-1", "projectId": "p-pager", "userId": "u-1", "userDisplayName": "QA Lead"}

    imp = rt.handle_invoke(
        "documents/import",
        {
            "_host": host,
            "filename": "pager_prd.md",
            "fileBase64": base64.b64encode("# 用户管理\n支持分页查询与导出。\n".encode()).decode("ascii"),
            "autoSplitModules": True,
            "autoSplitRequirements": False,
        },
    )
    assert imp["ok"] is True
    doc_id = imp["document"]["id"]

    dims = rt.handle_invoke("review-dimensions/list", {"_host": host, "language": "zh"})["items"][:3]
    severities = ["high"] * 11 + ["medium"] * 9 + ["low"] * 5
    raw_issues = [
        {
            "title": f"分页测试问题-{idx:02d}",
            "severity": sev,
            "description": f"描述 {idx}",
            "suggestion": f"建议 {idx}",
        }
        for idx, sev in enumerate(severities, start=1)
    ]
    buckets = [raw_issues[:9], raw_issues[9:18], raw_issues[18:]]
    applied = rt.handle_invoke(
        "documents/review/apply-ai",
        {
            "_host": host,
            "documentId": doc_id,
            "model": "test-model",
            "language": "zh",
            "dimensionResults": [
                {
                    "dimensionId": dim["id"],
                    "dimensionName": dim["name"],
                    "rawText": json.dumps(
                        {
                            "item": dim["name"],
                            "result": "fail",
                            "score": 40,
                            "note": "存在多处待补齐问题",
                            "issues": bucket,
                        },
                        ensure_ascii=False,
                    ),
                }
                for dim, bucket in zip(dims, buckets, strict=True)
            ],
        },
    )
    assert applied["ok"] is True

    p1 = rt.handle_invoke(
        "reviews/issues/list",
        {"_host": host, "documentId": doc_id, "state": "open", "page": 1, "pageSize": 10},
    )
    p2 = rt.handle_invoke(
        "reviews/issues/list",
        {"_host": host, "documentId": doc_id, "state": "open", "page": 2, "pageSize": 10},
    )
    p3 = rt.handle_invoke(
        "reviews/issues/list",
        {"_host": host, "documentId": doc_id, "state": "open", "page": 3, "pageSize": 10},
    )
    assert p1["total"] == 25
    assert p1["page"] == 1
    assert p1["pageSize"] == 10
    assert p1["totalPages"] == 3
    assert len(p1["items"]) == 10
    assert len(p2["items"]) == 10
    assert len(p3["items"]) == 5

    all_ids = [item["id"] for item in p1["items"] + p2["items"] + p3["items"]]
    assert len(all_ids) == 25
    assert len(set(all_ids)) == 25

    # Out-of-range page clamps back to the last valid page
    clamped = rt.handle_invoke(
        "reviews/issues/list",
        {"_host": host, "documentId": doc_id, "state": "open", "page": 99, "pageSize": 10},
    )
    assert clamped["page"] == 3
    assert clamped["totalPages"] == 3
    assert [i["id"] for i in clamped["items"]] == [i["id"] for i in p3["items"]]

    # Filtered pagination counts only matching rows while stats keeps unscoped totals
    high_p1 = rt.handle_invoke(
        "reviews/issues/list",
        {"_host": host, "documentId": doc_id, "state": "open", "severity": "high", "page": 1, "pageSize": 5},
    )
    assert high_p1["total"] == 11
    assert high_p1["totalPages"] == 3
    assert len(high_p1["items"]) == 5
    assert all(i["severity"] == "high" for i in high_p1["items"])
    assert high_p1["stats"]["total"] == 25
    assert high_p1["stats"]["highOpen"] == 11

    # Legacy callers without page/pageSize still receive up to `limit` items
    legacy = rt.handle_invoke("reviews/issues/list", {"_host": host, "documentId": doc_id, "limit": 100})
    assert legacy["total"] == 25
    assert legacy["page"] == 1
    assert legacy["pageSize"] == 100
    assert legacy["totalPages"] == 1
    assert len(legacy["items"]) == 25


def test_reopen_or_apply_issue_keeps_human_approved_requirement_status(tmp_path: Path) -> None:
    """WHTEST-852: reopening/applying issues never downgrades a human-approved requirement.

    Only `pending -> needs_improvement` (open issues appear) and `needs_improvement -> pending`
    (all issues handled) auto-flow; `approved` is a human sign-off and is left untouched.
    """
    _parser, _diff, _ai_prompts, store_mod = _load_plugin_modules()
    worker_mod = _load_worker_module()
    store = store_mod.RequirementsStore(tmp_path / "req-approved-guard")
    rt = worker_mod.RequirementsRuntime(store)
    host = {"tenantId": "t-1", "projectId": "p-approved", "userId": "u-1", "userDisplayName": "QA Lead"}
    tenant_id, project_id = host["tenantId"], host["projectId"]

    imp = rt.handle_invoke(
        "documents/import",
        {
            "_host": host,
            "filename": "approved_prd.md",
            "fileBase64": base64.b64encode(
                "# 支付中心\n## 退款流程\n### 原路退回 P0\n- 7天内原路退回至支付渠道\n".encode()
            ).decode("ascii"),
            "autoSplitModules": True,
            "autoSplitRequirements": True,
        },
    )
    assert imp["ok"] is True
    req_id = rt.handle_invoke("requirements/list", {"_host": host})["items"][0]["id"]

    def _status() -> str:
        return str(rt.handle_invoke("requirements/get", {"_host": host, "id": req_id})["requirement"]["reviewStatus"])

    def _set_issue_state(issue_id: str, state: str) -> None:
        res = rt.handle_invoke(
            "reviews/issues/update",
            {"_host": host, "issueId": issue_id, "state": state, "resolutionNote": "人工处理"},
        )
        assert res["ok"] is True

    def _set_status(status: str) -> None:
        res = rt.handle_invoke("requirements/update", {"_host": host, "id": req_id, "reviewStatus": status})
        assert res["ok"] is True

    # Seed two open issues on the requirement via the requirement-level AI review.
    store.save_requirement_ai_review(
        tenant_id,
        project_id,
        req_id,
        conclusion="needs_improvement",
        summary="发现 2 项待修订",
        ai_suggestion="",
        model_name="test-model",
        checklist=[],
        issues=[
            {"title": "缺少退款时限", "severity": "high", "description": "未说明时限", "suggestion": "7 天内原路退回"},
            {"title": "缺少对账说明", "severity": "medium", "description": "未说明对账", "suggestion": "按日对账"},
        ],
        actor="AI Reviewer",
    )
    assert _status() == "needs_improvement"
    issues = rt.handle_invoke("reviews/issues/list", {"_host": host, "requirementId": req_id})["items"]
    assert len(issues) == 2 and all(i["state"] == "open" for i in issues)
    issue_a = next(i["id"] for i in issues if i["title"] == "缺少退款时限")
    issue_b = next(i["id"] for i in issues if i["title"] == "缺少对账说明")

    # Existing auto-flows stay intact: one handled -> still needs work; all handled -> back to pending.
    _set_issue_state(issue_a, "dismissed")
    assert _status() == "needs_improvement"
    _set_issue_state(issue_b, "dismissed")
    assert _status() == "pending"

    # Human signs off while issues are dismissed, then reopens one: must stay approved.
    _set_status("approved")
    _set_issue_state(issue_a, "open")
    assert _status() == "approved"
    _set_issue_state(issue_b, "open")
    assert _status() == "approved"

    # Applying a suggestion resolves one issue but another stays open: still must stay approved.
    applied = store.apply_issue_suggestion(
        tenant_id, project_id, issue_a, requirement_id=req_id, target="description", actor="QA Lead"
    )
    assert applied["issue"]["state"] == "resolved"
    assert applied["requirement"]["reviewStatus"] == "approved"
    assert _status() == "approved"

    # Resolving the last issue does not move an approved requirement anywhere either.
    _set_issue_state(issue_b, "resolved")
    assert _status() == "approved"

    # Guard against over-correction: a pending requirement still auto-flows when an issue is reopened.
    _set_status("pending")
    _set_issue_state(issue_b, "open")
    assert _status() == "needs_improvement"


def test_requirement_single_and_batch_delete_cascades_resets_converted_issue_and_isolates_scope(
    tmp_path: Path,
) -> None:
    """单条与批量删除需求：校验权限声明、跨项目隔离、级联清理以及重置已转需求的评审问题状态。"""
    _parser, _diff, _ai_prompts, store_mod = _load_plugin_modules()
    worker_mod = _load_worker_module()

    store = store_mod.RequirementsStore(tmp_path / "req-delete")
    rt = worker_mod.RequirementsRuntime(store)
    host_a = {"tenantId": "t-1", "projectId": "proj-a", "userId": "u-1", "userDisplayName": "Alice"}
    host_b = {"tenantId": "t-1", "projectId": "proj-b", "userId": "u-2", "userDisplayName": "Bob"}

    # 1. 清单声明 requirements/delete 受 plugin.data.write 保护（WHTEST-1319 专用点），UI 包含行内/详情/批量删除入口
    manifest_text = (REQ_PLUGIN_DIR / "wharttest.plugin.yaml").read_text(encoding="utf-8")
    assert "requirements/delete: plugin.data.write" in manifest_text
    # legacy DOM 控制器已 React 化：行内删除在 RequirementsWorkbench.tsx 的行操作、详情删除在
    # ReqDetail.tsx（onDelete）、批量删除在批量操作条（handleBatchDelete），接口层 api.ts。
    api_ts = (REQ_PLUGIN_DIR / "frontend" / "src" / "pages" / "requirements" / "api.ts").read_text(encoding="utf-8")
    workbench_tsx = (REQ_PLUGIN_DIR / "frontend" / "src" / "pages" / "requirements" / "components" / "RequirementsWorkbench.tsx").read_text(encoding="utf-8")
    detail_tsx = (REQ_PLUGIN_DIR / "frontend" / "src" / "pages" / "requirements" / "components" / "requirements" / "ReqDetail.tsx").read_text(encoding="utf-8")
    assert "handleRowDelete(r)" in workbench_tsx
    assert "onClick={onDelete}" in detail_tsx
    assert "onClick={handleBatchDelete}" in workbench_tsx
    assert "'requirements/delete'" in api_ts
    assert "api.deleteRequirement(req.id)" in workbench_tsx
    assert re.search(r"batchAction:\s*([\'\"])delete\1", workbench_tsx), "批量删除动作必须接线"

    # 2. 准备文档 + 评审问题转需求 + 多个需求（含另一个项目的需求）
    md_bytes = "# 用户注册\n支持手机号注册。\n".encode()
    imp = rt.handle_invoke(
        "documents/import",
        {
            "_host": host_a,
            "name": "需求规格说明书V1.0.0",
            "docType": "SRS",
            "versionLabel": "v1.0",
            "filename": "srs.md",
            "fileBase64": base64.b64encode(md_bytes).decode("ascii"),
            "autoSplitModules": True,
            "autoSplitRequirements": False,
        },
    )
    assert imp["ok"] is True
    doc_id = imp["document"]["id"]
    rev = rt.handle_invoke(
        "documents/review/apply-ai",
        {
            "_host": host_a,
            "documentId": doc_id,
            "model": "mock",
            "rawText": (
                '{"conclusion":"pass_with_issues","summary":"发现 1 项缺失",'
                '"checklist":[],"issues":[{"title":"系统范围与核心业务功能缺失",'
                '"location":"1.1","severity":"high","description":"缺少范围定义","suggestion":"补充核心范围"}]}'
            ),
        },
    )
    assert rev["ok"] is True
    issue_id = rev["issues"][0]["id"]
    conv = rt.handle_invoke(
        "documents/review/issue-to-req",
        {"_host": host_a, "issueId": issue_id, "priority": "P0"},
    )
    assert conv["ok"] is True
    converted_req_id = conv["requirement"]["id"]

    r2 = rt.handle_invoke(
        "requirements/create",
        {"_host": host_a, "title": "批量待删需求 1", "priority": "P1"},
    )["requirement"]["id"]
    r3 = rt.handle_invoke(
        "requirements/create",
        {"_host": host_a, "title": "批量待删需求 2", "priority": "P2"},
    )["requirement"]["id"]
    r_other = rt.handle_invoke(
        "requirements/create",
        {"_host": host_b, "title": "其他项目需求不可越权删除", "priority": "P1"},
    )["requirement"]["id"]

    # 3. 越权跨项目删除被拒绝（requirement_not_found）
    cross_del = rt.handle_invoke("requirements/delete", {"_host": host_b, "id": converted_req_id})
    assert cross_del["ok"] is False
    assert cross_del["code"] == "requirement_not_found"

    # 4. 单条删除：成功删除并重置来源评审问题的 converted 状态回 open，且清空 convertedReqId
    del_res = rt.handle_invoke("requirements/delete", {"_host": host_a, "id": converted_req_id})
    assert del_res["ok"] is True
    assert del_res["deleted"] == converted_req_id
    assert (
        rt.handle_invoke("requirements/get", {"_host": host_a, "id": converted_req_id})["ok"]
        is False
    )
    issues_after = rt.handle_invoke(
        "reviews/issues/list", {"_host": host_a, "documentId": doc_id, "limit": 20}
    )["items"]
    src_issue = next(i for i in issues_after if i["id"] == issue_id)
    assert src_issue["state"] == "open"
    assert src_issue["convertedReqId"] == ""

    # 5. 批量删除：删除 proj-a 的两条需求，忽略夹带的 proj-b 需求 id
    batch_res = rt.handle_invoke(
        "requirements/batch",
        {"_host": host_a, "ids": [r2, r3, r_other], "batchAction": "delete"},
    )
    assert batch_res["ok"] is True
    assert batch_res["affected"] == 2
    assert rt.handle_invoke("requirements/list", {"_host": host_a})["total"] == 0
    assert rt.handle_invoke("requirements/get", {"_host": host_b, "id": r_other})["ok"] is True


def test_cross_project_version_document_snapshots_and_requirements_preserved(tmp_path: Path) -> None:
    """Uploading a doc revision under a new project version preserves earlier version's requirements & snapshot."""
    _parser, _diff, _ai_prompts, store_mod = _load_plugin_modules()
    worker_mod = _load_worker_module()

    store = store_mod.RequirementsStore(tmp_path / "req-cross-pv")
    rt = worker_mod.RequirementsRuntime(store)
    host = {"tenantId": "t-1", "projectId": "proj-pv", "userId": "u-1", "userDisplayName": "Alice"}

    md_v1 = "# 登录\n支持账号密码登录。\n".encode()
    imp = rt.handle_invoke(
        "documents/import",
        {
            "_host": host,
            "name": "主需求文档",
            "docType": "PRD",
            "versionLabel": "v1.0",
            "projectVersionId": "pv-1",
            "projectVersionName": "v1.0.0",
            "filename": "prd-v1.md",
            "fileBase64": base64.b64encode(md_v1).decode("ascii"),
            "autoSplitModules": True,
            "autoSplitRequirements": False,
        },
    )
    assert imp["ok"] is True
    doc_id = imp["document"]["id"]
    mod_id = imp["document"]["modules"][0]["id"]

    req_res = rt.handle_invoke(
        "requirements/create",
        {
            "_host": host,
            "title": "账号密码登录",
            "documentId": doc_id,
            "moduleId": mod_id,
            "projectVersionId": "pv-1",
            "projectVersionName": "v1.0.0",
            "priority": "P0",
        },
    )
    assert req_res["ok"] is True
    req_id = req_res["requirement"]["id"]

    md_v2 = "# 登录\n支持账号密码与 SSO 单点登录。\n\n# 审计日志\n记录敏感操作。\n".encode()
    up = rt.handle_invoke(
        "documents/upload-version",
        {
            "_host": host,
            "documentId": doc_id,
            "filename": "prd-v2.md",
            "fileBase64": base64.b64encode(md_v2).decode("ascii"),
            "versionLabel": "v2.0",
            "projectVersionId": "pv-2",
            "projectVersionName": "v2.0.0",
            "autoSplitNewModules": False,
            "autoSplitRequirements": False,
        },
    )
    assert up["ok"] is True

    # Requirement belonging to pv-1 must NOT be reassigned or forced to modified
    old_req = rt.handle_invoke("requirements/get", {"_host": host, "id": req_id})["requirement"]
    assert old_req["projectVersionId"] == "pv-1"
    assert old_req["changeTag"] != "modified"

    # Querying pv-1 surfaces the v1.0 revision snapshot while advertising latestVersion v2.0
    pv1_docs = rt.handle_invoke("documents/list", {"_host": host, "projectVersionId": "pv-1"})["items"]
    assert len(pv1_docs) == 1
    assert pv1_docs[0]["currentVersion"] == "v1.0"
    assert pv1_docs[0]["latestVersion"] == "v2.0"
    assert pv1_docs[0]["matchedVersionId"]

    # Querying pv-2 surfaces the v2.0 revision snapshot
    pv2_docs = rt.handle_invoke("documents/list", {"_host": host, "projectVersionId": "pv-2"})["items"]
    assert len(pv2_docs) == 1
    assert pv2_docs[0]["currentVersion"] == "v2.0"
    assert pv2_docs[0]["latestVersion"] == "v2.0"
    assert pv1_docs[0]["matchedVersionId"] != pv2_docs[0]["matchedVersionId"]


def test_prepare_req_code_compare_prompt_and_parse(tmp_path: Path) -> None:
    """Verify ai/prepare-req-code-compare builds sanitized prompts and validates AI JSON outputs."""
    _parser, _diff, _ai_prompts, store_mod = _load_plugin_modules()
    worker_mod = _load_worker_module()

    store = store_mod.RequirementsStore(tmp_path / "req-compare-ai")
    rt = worker_mod.RequirementsRuntime(store)
    host = {"tenantId": "t-1", "projectId": "proj-cmp", "userId": "u-1", "userDisplayName": "Alice"}

    imp = rt.handle_invoke(
        "documents/import",
        {
            "_host": host,
            "name": "需求对齐测试",
            "docType": "PRD",
            "versionLabel": "v1.0",
            "projectVersionId": "pv-1",
            "projectVersionName": "v1.0",
            "filename": "cmp-v1.md",
            "fileBase64": base64.b64encode("# 登录\n支持密码登录。\n".encode()).decode("ascii"),
            "autoSplitModules": False,
            "autoSplitRequirements": False,
        },
    )
    doc_id = imp["document"]["id"]
    rt.handle_invoke(
        "documents/upload-version",
        {
            "_host": host,
            "documentId": doc_id,
            "filename": "cmp-v2.md",
            "fileBase64": base64.b64encode(
                "# 登录\n支持密码登录与 MFA。\n\n# 导出报表\n新增 Excel 导出。\n".encode()
            ).decode("ascii"),
            "versionLabel": "v2.0",
            "projectVersionId": "pv-2",
            "projectVersionName": "v2.0",
            "autoSplitNewModules": False,
            "autoSplitRequirements": False,
        },
    )

    prep = rt.handle_invoke(
        "ai/prepare-req-code-compare",
        {
            "_host": host,
            "documentId": doc_id,
            "baseProjectVersionName": "v1.0",
            "targetProjectVersionName": "v2.0",
            "codeChangeset": {
                "commits": [
                    {
                        "sha": "abc1234567",
                        "summary": "feat(auth): add MFA verification",
                        "repoName": "backend-api",
                        "authorEmail": "secret@example.com",
                    }
                ],
                "files": [
                    {"path": "apps/server/auth/mfa.py", "status": "added", "repoName": "backend-api"}
                ],
            },
            "codeChangeDoc": "本版本新增了 MFA 二次验证流程。",
            "language": "zh",
        },
    )
    assert prep["ok"] is True
    assert "导出报表" in prep["prompt"]
    assert "feat(auth): add MFA verification" in prep["prompt"]
    assert "apps/server/auth/mfa.py" in prep["prompt"]
    assert "secret@example.com" not in prep["prompt"]

    raw_valid = (
        '{"summary":"MFA 已完成实现，Excel 导出尚未提交代码。","coverageRate":50,'
        '"matched":[{"requirementChange":"支持 MFA","codeEvidence":"feat(auth): add MFA verification","risk":"low","testFocus":"校验码验证"}],'
        '"missingInCode":[{"requirementChange":"新增 Excel 导出","reason":"变更文件未见导出模块","severity":"high","action":"与研发确认是否延期"}],'
        '"extraInCode":[{"codeChange":"顺带重构 auth middleware","impact":"登录鉴权路径","severity":"medium","testAdvice":"回归既有登录态"}]}'
    )
    parsed = rt.handle_invoke(
        "ai/prepare-req-code-compare",
        {"_host": host, "documentId": doc_id, "parseRawText": raw_valid, "language": "zh"},
    )
    assert parsed["ok"] is True
    rpt = parsed["report"]
    assert rpt["coverageRate"] == 50
    assert len(rpt["matched"]) == 1
    assert len(rpt["missingInCode"]) == 1
    assert len(rpt["extraInCode"]) == 1

    bad = rt.handle_invoke(
        "ai/prepare-req-code-compare",
        {"_host": host, "documentId": doc_id, "parseRawText": "not json at all", "language": "zh"},
    )
    assert bad["ok"] is False


def test_req_code_compare_persistence_and_isolation(tmp_path: Path) -> None:
    """Saved PRD-vs-Code alignment reports persist across sessions, upsert cleanly, isolate by project, and cascade delete."""
    _parser, _diff, _ai_prompts, store_mod = _load_plugin_modules()
    worker_mod = _load_worker_module()

    store = store_mod.RequirementsStore(tmp_path / "req-compare-persist")
    rt = worker_mod.RequirementsRuntime(store)
    host_a = {"tenantId": "t-1", "projectId": "proj-a", "userId": "u-1", "userDisplayName": "Alice"}
    host_b = {"tenantId": "t-1", "projectId": "proj-b", "userId": "u-2", "userDisplayName": "Bob"}

    imp = rt.handle_invoke(
        "documents/import",
        {
            "_host": host_a,
            "name": "持久化测试文档",
            "docType": "PRD",
            "versionLabel": "v1.0",
            "projectVersionId": "pv-1",
            "projectVersionName": "v1.0",
            "filename": "p1.md",
            "fileBase64": base64.b64encode("# 登录\n账号密码登录。\n".encode()).decode("ascii"),
            "autoSplitModules": False,
            "autoSplitRequirements": False,
        },
    )
    assert imp["ok"] is True
    doc_id = imp["document"]["id"]
    v1_id = imp["document"]["versions"][0]["id"]

    up = rt.handle_invoke(
        "documents/upload-version",
        {
            "_host": host_a,
            "documentId": doc_id,
            "filename": "p2.md",
            "fileBase64": base64.b64encode("# 登录\n账号密码登录与 MFA。\n".encode()).decode("ascii"),
            "versionLabel": "v2.0",
            "projectVersionId": "pv-2",
            "projectVersionName": "v2.0",
            "autoSplitNewModules": False,
            "autoSplitRequirements": False,
        },
    )
    assert up["ok"] is True
    v2_id = up["versionId"]

    raw_v1 = (
        '{"summary":"初次分析结论","coverageRate":80,'
        '"matched":[{"requirementChange":"增加 MFA","codeEvidence":"add mfa","risk":"low","testFocus":"校验 TOTP"}],'
        '"missingInCode":[],"extraInCode":[]}'
    )
    saved1 = rt.handle_invoke(
        "compare/align/save",
        {
            "_host": host_a,
            "documentId": doc_id,
            "fromVersionId": v1_id,
            "toVersionId": v2_id,
            "baseProjectVersionId": "pv-1",
            "targetProjectVersionId": "pv-2",
            "baseProjectVersionName": "v1.0",
            "targetProjectVersionName": "v2.0",
            "language": "zh",
            "model": "qwen-plus",
            "rawText": raw_v1,
        },
    )
    assert saved1["ok"] is True
    cmp_id = saved1["comparison"]["id"]
    assert saved1["report"]["coverageRate"] == 80
    assert saved1["comparison"]["model"] == "qwen-plus"

    # Exact lookup restores the saved comparison
    got = rt.handle_invoke(
        "compare/align/get",
        {
            "_host": host_a,
            "documentId": doc_id,
            "fromVersionId": v1_id,
            "toVersionId": v2_id,
            "baseProjectVersionId": "pv-1",
            "targetProjectVersionId": "pv-2",
        },
    )
    assert got["ok"] is True
    assert got["comparison"]["id"] == cmp_id
    assert got["comparison"]["report"]["summary"] == "初次分析结论"

    # Latest lookup works without specifying document/version IDs
    latest = rt.handle_invoke("compare/align/get", {"_host": host_a, "latest": "1"})
    assert latest["ok"] is True
    assert latest["comparison"]["id"] == cmp_id

    # Upserting the same tuple updates report & model while preserving comparison ID
    raw_v2 = (
        '{"summary":"二次更新结论","coverageRate":95,'
        '"matched":[{"requirementChange":"增加 MFA","codeEvidence":"add mfa","risk":"low","testFocus":"校验 TOTP"}],'
        '"missingInCode":[],"extraInCode":[]}'
    )
    saved2 = rt.handle_invoke(
        "compare/align/save",
        {
            "_host": host_a,
            "documentId": doc_id,
            "fromVersionId": v1_id,
            "toVersionId": v2_id,
            "baseProjectVersionId": "pv-1",
            "targetProjectVersionId": "pv-2",
            "baseProjectVersionName": "v1.0",
            "targetProjectVersionName": "v2.0",
            "language": "zh",
            "model": "deepseek-v3",
            "rawText": raw_v2,
        },
    )
    assert saved2["ok"] is True
    assert saved2["comparison"]["id"] == cmp_id
    assert saved2["comparison"]["model"] == "deepseek-v3"
    assert saved2["report"]["coverageRate"] == 95

    # Cross-project isolation
    other_got = rt.handle_invoke("compare/align/get", {"_host": host_b, "latest": "1"})
    assert other_got["ok"] is True
    assert other_got["comparison"] is None
    other_save = rt.handle_invoke(
        "compare/align/save",
        {
            "_host": host_b,
            "documentId": doc_id,
            "fromVersionId": v1_id,
            "toVersionId": v2_id,
            "rawText": raw_v2,
        },
    )
    assert other_save["ok"] is False
    assert other_save["code"] == "document_not_found"

    # Deleting document cascades and cleans saved comparisons
    del_res = rt.handle_invoke("documents/delete", {"_host": host_a, "id": doc_id})
    assert del_res["ok"] is True
    after_del = rt.handle_invoke("compare/align/get", {"_host": host_a, "latest": "1"})
    assert after_del["ok"] is True
    assert after_del["comparison"] is None


def test_incremental_split_impact_cross_pv_and_same_pv(tmp_path: Path) -> None:
    """Verify revision-selectable splitting, unchanged-section pruning, same-PV updates, cross-PV branching, and archival."""
    _parser, _diff, _ai_prompts, store_mod = _load_plugin_modules()
    worker_mod = _load_worker_module()

    store = store_mod.RequirementsStore(tmp_path / "req-inc-split")
    rt = worker_mod.RequirementsRuntime(store)
    host = {"tenantId": "t-1", "projectId": "proj-inc", "userId": "u-1", "userDisplayName": "Alice"}

    # 1. Import PRD v1.0 under pv-1 with 3 sections (Login, Forgot Password, System Notice)
    md_v1 = (
        "# 用户登录\n"
        "支持账号密码登录。\n\n"
        "# 短信找回密码\n"
        "通过短信验证码重置密码。\n\n"
        "# 系统公告\n"
        "首页顶部展示公告横幅，支持关闭。\n"
    ).encode()
    imp = rt.handle_invoke(
        "documents/import",
        {
            "_host": host,
            "name": "主产品PRD",
            "docType": "PRD",
            "versionLabel": "v1.0",
            "projectVersionId": "pv-1",
            "projectVersionName": "v1.0",
            "filename": "prd-v1.md",
            "fileBase64": base64.b64encode(md_v1).decode("ascii"),
            "autoSplitModules": True,
            "autoSplitRequirements": False,
        },
    )
    assert imp["ok"] is True
    doc_id = imp["document"]["id"]
    v1_id = imp["document"]["versions"][0]["id"]

    # Create baseline v1.0 requirements under pv-1
    r1 = rt.handle_invoke(
        "modules/apply-ai-split",
        {
            "_host": host,
            "documentId": doc_id,
            "versionId": v1_id,
            "modules": [
                {
                    "name": "用户登录",
                    "confidence": 95,
                    "requirements": [
                        {
                            "changeType": "added",
                            "title": "账号密码登录",
                            "description": "输入账号密码校验通过后登录",
                            "priority": "P0",
                            "acceptanceCriteria": ["正确凭据登录成功"],
                        }
                    ],
                },
                {
                    "name": "短信找回密码",
                    "confidence": 92,
                    "requirements": [
                        {
                            "changeType": "added",
                            "title": "短信验证码找回密码",
                            "description": "输入手机号接收验证码重置密码",
                            "priority": "P1",
                            "acceptanceCriteria": ["验证码正确可重置密码"],
                        }
                    ],
                },
            ],
            "createRequirements": True,
        },
    )
    assert r1["createdRequirementCount"] == 2
    pv1_reqs = rt.handle_invoke(
        "requirements/list", {"_host": host, "documentId": doc_id, "projectVersionId": "pv-1"}
    )["items"]
    login_req = next(x for x in pv1_reqs if x["title"] == "账号密码登录")
    reset_req = next(x for x in pv1_reqs if x["title"] == "短信验证码找回密码")
    assert login_req["docVersionId"] == v1_id

    # 2. Upload v1.1 under SAME pv-1 modifying only 用户登录 (系统公告 unchanged)
    md_v11 = (
        "# 用户登录\n"
        "支持账号密码登录，连续输错 5 次锁定 15 分钟。\n\n"
        "# 短信找回密码\n"
        "通过短信验证码重置密码。\n\n"
        "# 系统公告\n"
        "首页顶部展示公告横幅，支持关闭。\n"
    ).encode()
    up11 = rt.handle_invoke(
        "documents/upload-version",
        {
            "_host": host,
            "documentId": doc_id,
            "filename": "prd-v11.md",
            "fileBase64": base64.b64encode(md_v11).decode("ascii"),
            "versionLabel": "v1.1",
            "projectVersionId": "pv-1",
            "projectVersionName": "v1.0",
            "autoSplitNewModules": False,
            "autoSplitRequirements": False,
        },
    )
    assert up11["ok"] is True
    v11_id = up11["versionId"]
    # Same-version document update reports the requirements it tagged modified so the page can
    # notify Test Cases (id / code / title snapshot used for the change mark).
    assert {item["id"] for item in up11["changedRequirements"]} == {
        login_req["id"],
        reset_req["id"],
    }
    assert all(item["code"] and item["title"] for item in up11["changedRequirements"])

    prep11 = rt.handle_invoke(
        "ai/prepare-split",
        {"_host": host, "documentId": doc_id, "versionId": v11_id, "mode": "incremental", "language": "zh"},
    )
    assert prep11["ok"] is True
    assert prep11["mode"] == "incremental"
    assert prep11["baseVersionId"] == v1_id
    assert login_req["code"] in prep11["prompt"]
    assert "首页顶部展示公告横幅" not in prep11["prompt"]

    raw_v11_ai = (
        '{"summary":"登录增加错误锁定规则。","modules":[{"name":"用户登录","confidence":96,"advice":"create","requirements":['
        '{"changeType":"modified","impactedReqCode":"' + login_req["code"] + '",'
        '"changeSummary":"增加连续 5 次输错锁定 15 分钟规则","title":"账号密码登录（含失败锁定）",'
        '"description":"输入账号密码登录，连续输错5次锁定15分钟","priority":"P0","acceptanceCriteria":["输错5次锁定15分钟"]}'
        ']}],"removedRequirements":[]}'
    )
    parsed11 = rt.handle_invoke(
        "ai/prepare-split",
        {
            "_host": host,
            "documentId": doc_id,
            "versionId": v11_id,
            "mode": "incremental",
            "parseRawText": raw_v11_ai,
        },
    )
    assert parsed11["ok"] is True
    assert parsed11["candidates"][0]["requirements"][0]["impactedReqId"] == login_req["id"]

    applied11 = rt.handle_invoke(
        "modules/apply-ai-split",
        {
            "_host": host,
            "documentId": doc_id,
            "versionId": v11_id,
            "modules": parsed11["candidates"],
            "createRequirements": True,
        },
    )
    assert applied11["ok"] is True
    assert applied11["createdRequirementCount"] == 0
    assert applied11["updatedRequirementCount"] == 1
    login_after_v11 = rt.handle_invoke("requirements/get", {"_host": host, "id": login_req["id"]})["requirement"]
    assert login_after_v11["title"] == "账号密码登录（含失败锁定）"
    assert login_after_v11["changeTag"] == "modified"
    assert login_after_v11["docVersionId"] == v11_id

    # 3. Upload v2.0 under NEW pv-2: modifies 登录, adds 审计日志, removes 短信找回密码
    md_v2 = (
        "# 用户登录\n"
        "支持账号密码登录（5 次锁定）与 MFA 二次验证。\n\n"
        "# 审计日志\n"
        "记录所有用户登录与权限变更操作。\n\n"
        "# 系统公告\n"
        "首页顶部展示公告横幅，支持关闭。\n"
    ).encode()
    up2 = rt.handle_invoke(
        "documents/upload-version",
        {
            "_host": host,
            "documentId": doc_id,
            "filename": "prd-v2.md",
            "fileBase64": base64.b64encode(md_v2).decode("ascii"),
            "versionLabel": "v2.0",
            "projectVersionId": "pv-2",
            "projectVersionName": "v2.0",
            "autoSplitNewModules": False,
            "autoSplitRequirements": False,
        },
    )
    assert up2["ok"] is True
    v2_id = up2["versionId"]

    raw_v2_ai = (
        '{"summary":"登录新增 MFA；新增审计日志；移除短信找回密码。","modules":['
        '{"name":"用户登录","confidence":95,"advice":"create","requirements":['
        '{"changeType":"modified","impactedReqCode":"' + login_req["code"] + '",'
        '"changeSummary":"新增 MFA 二次验证流程","title":"账号密码登录与 MFA 验证",'
        '"description":"账号密码通过后校验 TOTP MFA","priority":"P0","acceptanceCriteria":["MFA 验证通过才发会话"]}'
        ']},'
        '{"name":"审计日志","confidence":94,"advice":"create","requirements":['
        '{"changeType":"added","impactedReqCode":"","changeSummary":"","title":"记录登录与权限变更审计",'
        '"description":"关键安全操作写入审计表","priority":"P1","acceptanceCriteria":["登录成功后生成审计记录"]}'
        ']}],"removedRequirements":[{"reqCode":"' + reset_req["code"] + '","reason":"2.0 版本已下线短信找回流程"}]}'
    )
    parsed2 = rt.handle_invoke(
        "ai/prepare-split",
        {
            "_host": host,
            "documentId": doc_id,
            "versionId": v2_id,
            "mode": "incremental",
            "parseRawText": raw_v2_ai,
        },
    )
    assert parsed2["ok"] is True
    assert len(parsed2["removedRequirements"]) == 1
    assert parsed2["removedRequirements"][0]["reqId"] == reset_req["id"]

    applied2 = rt.handle_invoke(
        "modules/apply-ai-split",
        {
            "_host": host,
            "documentId": doc_id,
            "versionId": v2_id,
            "modules": parsed2["candidates"],
            "removedReqIds": [reset_req["id"]],
            "createRequirements": True,
        },
    )
    assert applied2["ok"] is True
    assert applied2["createdRequirementCount"] == 2
    assert applied2["archivedRequirementCount"] == 1

    # pv-1 baseline must remain completely untouched
    login_v1_still = rt.handle_invoke("requirements/get", {"_host": host, "id": login_req["id"]})["requirement"]
    assert login_v1_still["projectVersionId"] == "pv-1"
    assert login_v1_still["title"] == "账号密码登录（含失败锁定）"

    # pv-2 contains only v2.0 delta items with lineage link back to pv-1 req
    pv2_reqs = rt.handle_invoke(
        "requirements/list", {"_host": host, "documentId": doc_id, "projectVersionId": "pv-2"}
    )["items"]
    assert len(pv2_reqs) == 2
    branched_login = next(x for x in pv2_reqs if x["title"] == "账号密码登录与 MFA 验证")
    assert branched_login["changeTag"] == "modified"
    assert branched_login["originReqId"] == login_req["id"]
    assert branched_login["originReqCode"] == login_req["code"]
    assert branched_login["docVersionId"] == v2_id
    added_audit = next(x for x in pv2_reqs if x["title"] == "记录登录与权限变更审计")
    assert added_audit["changeTag"] == "new"
    assert added_audit["docVersionId"] == v2_id

    # Deprecated requirement was archived
    archived_reset = rt.handle_invoke("requirements/get", {"_host": host, "id": reset_req["id"]})["requirement"]
    assert archived_reset["archived"] is True

    # 4. Can still explicitly split an old revision (v1.0) using v1.0 text, not v2.0 text
    prep_old = rt.handle_invoke(
        "ai/prepare-split",
        {"_host": host, "documentId": doc_id, "versionId": v1_id, "mode": "full", "language": "zh"},
    )
    assert prep_old["ok"] is True
    assert prep_old["versionId"] == v1_id
    assert "通过短信验证码重置密码" in prep_old["prompt"]
    assert "MFA 二次验证" not in prep_old["prompt"]


def test_version_apply_retags_and_keeps_deleted_requirements_visible(tmp_path: Path) -> None:
    """t-1013：新版本结构写入先清旧变更标记再按本次 diff 打标；被删除的需求打「已删除」标记

    保留在默认列表可见（存档口径不变：树计数 / 统计 / 拆解取数仍排除它）；清除范围只限
    本次写入的文档名下，其它文档不受影响。
    """
    _parser, _diff, _ai_prompts, store_mod = _load_plugin_modules()
    worker_mod = _load_worker_module()

    store = store_mod.RequirementsStore(tmp_path / "req-t1013")
    rt = worker_mod.RequirementsRuntime(store)
    host = {"tenantId": "t-1", "projectId": "proj-1013", "userId": "u-1", "userDisplayName": "Alice"}

    # 另一个文档的需求带 new 标：验证清除范围只限本次更新的文档
    imp_other = rt.handle_invoke(
        "documents/import",
        {
            "_host": host,
            "name": "其它文档",
            "docType": "PRD",
            "versionLabel": "v1.0",
            "projectVersionId": "pv-9",
            "projectVersionName": "v1.0",
            "filename": "other.md",
            "fileBase64": base64.b64encode("# 其它模块\n其它内容。\n".encode()).decode("ascii"),
            "autoSplitModules": True,
            "autoSplitRequirements": True,
        },
    )
    assert imp_other["ok"] is True

    md_v1 = (
        "# 用户登录\n"
        "支持账号密码登录。\n\n"
        "# 短信找回密码\n"
        "通过短信验证码重置密码。\n"
    ).encode()
    imp = rt.handle_invoke(
        "documents/import",
        {
            "_host": host,
            "name": "主产品PRD",
            "docType": "PRD",
            "versionLabel": "v1.0",
            "projectVersionId": "pv-1",
            "projectVersionName": "v1.0",
            "filename": "prd-v1.md",
            "fileBase64": base64.b64encode(md_v1).decode("ascii"),
            "autoSplitModules": True,
            "autoSplitRequirements": False,
        },
    )
    assert imp["ok"] is True
    doc_id = imp["document"]["id"]
    v1_id = imp["document"]["versions"][0]["id"]

    # 第一轮结构写入：登录 / 短信两条需求都打 new
    applied1 = rt.handle_invoke(
        "modules/apply-ai-split",
        {
            "_host": host,
            "documentId": doc_id,
            "versionId": v1_id,
            "modules": [
                {
                    "name": "用户登录",
                    "confidence": 95,
                    "requirements": [
                        {"changeType": "added", "title": "账号密码登录", "description": "输入账号密码校验通过后登录", "priority": "P0", "acceptanceCriteria": ["正确凭据登录成功"]},
                    ],
                },
                {
                    "name": "短信找回密码",
                    "confidence": 92,
                    "requirements": [
                        {"changeType": "added", "title": "短信验证码找回密码", "description": "输入手机号接收验证码重置密码", "priority": "P1", "acceptanceCriteria": ["验证码正确可重置密码"]},
                    ],
                },
            ],
            "createRequirements": True,
        },
    )
    assert applied1["ok"] is True
    list1 = rt.handle_invoke("requirements/list", {"_host": host, "documentId": doc_id})["items"]
    assert {x["changeTag"] for x in list1} == {"new"}
    login_id = next(x["id"] for x in list1 if x["title"] == "账号密码登录")
    removed_id = next(x["id"] for x in list1 if x["title"] == "短信验证码找回密码")

    # 上传 v2.0（新 pv-2），新结构：修改登录、新增审计日志；短信找回密码被删除
    md_v2 = (
        "# 用户登录\n"
        "支持账号密码登录与 MFA。\n\n"
        "# 审计日志\n"
        "记录登录与权限变更。\n"
    ).encode()
    up2 = rt.handle_invoke(
        "documents/upload-version",
        {
            "_host": host,
            "documentId": doc_id,
            "filename": "prd-v2.md",
            "fileBase64": base64.b64encode(md_v2).decode("ascii"),
            "versionLabel": "v2.0",
            "projectVersionId": "pv-2",
            "projectVersionName": "v2.0",
            "autoSplitNewModules": False,
            "autoSplitRequirements": False,
        },
    )
    assert up2["ok"] is True
    v2_id = up2["versionId"]

    applied2 = rt.handle_invoke(
        "modules/apply-ai-split",
        {
            "_host": host,
            "documentId": doc_id,
            "versionId": v2_id,
            "modules": [
                {
                    "name": "用户登录",
                    "confidence": 95,
                    "requirements": [
                        {"changeType": "modified", "impactedReqId": login_id, "title": "账号密码登录与 MFA", "description": "账号密码通过后校验 TOTP", "priority": "P0", "acceptanceCriteria": ["MFA 验证通过"]},
                    ],
                },
                {
                    "name": "审计日志",
                    "confidence": 94,
                    "requirements": [
                        {"changeType": "added", "title": "记录登录与权限变更审计", "description": "关键操作写入审计表", "priority": "P1", "acceptanceCriteria": ["生成审计记录"]},
                    ],
                },
            ],
            "removedReqIds": [removed_id],
            "createRequirements": True,
        },
    )
    assert applied2["ok"] is True
    assert applied2["archivedRequirementCount"] == 1

    # ② 被删除的需求：存档 + 「已删除」标记，默认列表仍可见，变更筛选可单独命中
    removed_row = rt.handle_invoke("requirements/get", {"_host": host, "id": removed_id})["requirement"]
    assert removed_row["archived"] is True
    assert removed_row["changeTag"] == "deleted"
    default_items = rt.handle_invoke("requirements/list", {"_host": host})["items"]
    deleted_in_list = [x for x in default_items if x["id"] == removed_id]
    assert len(deleted_in_list) == 1 and deleted_in_list[0]["changeTag"] == "deleted"
    by_deleted = rt.handle_invoke("requirements/list", {"_host": host, "changeTag": "deleted"})["items"]
    assert [x["id"] for x in by_deleted] == [removed_id]
    assert any(x["id"] == removed_id for x in rt.handle_invoke("requirements/list", {"_host": host, "archived": "1"})["items"])

    # ① 清旧打新：本次 diff 只标 登录=modified / 审计=new；未进新结构的基线行旧徽标被清掉
    baseline_login = rt.handle_invoke("requirements/get", {"_host": host, "id": login_id})["requirement"]
    assert baseline_login['changeTag'] == '', '旧 new 徽标应被清除（本次 diff 未触及基线行）'
    pv2_items = rt.handle_invoke("requirements/list", {"_host": host, "projectVersionId": "pv-2"})["items"]
    assert {x["title"]: x["changeTag"] for x in pv2_items} == {
        "账号密码登录与 MFA": "modified",
        "记录登录与权限变更审计": "new",
    }
    # 清除范围只限本文档：其它文档的 new 标保持不变
    other_items = rt.handle_invoke(
        "requirements/list", {"_host": host, "documentId": imp_other["document"]["id"]}
    )["items"]
    assert other_items and all(x["changeTag"] == "new" for x in other_items)


def test_requirements_list_ids_batch_reads_like_a_batched_get(tmp_path: Path) -> None:
    """`requirements/list` + `ids` is the batched form of `requirements/get`.

    The test-cases one-click sync used one `requirements.get@1` call per changed requirement and
    tripped the interop gateway's read window (60 a minute) on any scope past that; a batch of ids
    costs one call per 50 requirements and keeps `get`'s own reading rules.
    """
    _parser, _diff, _ai_prompts, store_mod = _load_plugin_modules()
    worker_mod = _load_worker_module()

    store = store_mod.RequirementsStore(tmp_path / "req-list-ids")
    rt = worker_mod.RequirementsRuntime(store)
    host = {"tenantId": "t-1", "projectId": "proj-ids", "userId": "u-1", "userDisplayName": "Alice"}
    host_other = {**host, "projectId": "proj-other"}

    def create(title: str, h: dict[str, str] = host) -> str:
        res = rt.handle_invoke(
            "requirements/create",
            {"_host": h, "title": title, "priority": "P1", "description": f"desc {title}"},
        )
        assert res["ok"] is True, res
        return res["requirement"]["id"]

    a, b, c = create("需求 A"), create("需求 B"), create("需求 C")
    other = create("别的项目的需求", host_other)

    def list_ids(ids: Any, **extra: Any) -> dict[str, Any]:
        return rt.handle_invoke("requirements/list", {"_host": host, "ids": ids, **extra})

    # Unknown ids, another project's ids and repeats cost nothing: only this project's rows come back.
    listed = list_ids([c, "req-missing", a, other, a, "  "], pageSize=50)
    assert listed["ok"] is True
    assert sorted(x["id"] for x in listed["items"]) == [a, c]
    assert listed["total"] == 2
    assert "desc 需求 A" in listed["items"][0]["description"] + listed["items"][1]["description"]

    # ids intersect with the other filters, and paging still applies (which rows make the page is
    # up to the list's own order, so only the shape is asserted here).
    assert [x["id"] for x in list_ids([a, b], keyword="需求 B")["items"]] == [b]
    paged = list_ids([a, b, c], pageSize=2)
    assert paged["total"] == 3 and len(paged["items"]) == 2
    assert {x["id"] for x in paged["items"]} <= {a, b, c}

    # A batched read sees an archived row the way `get` does, where the default list hides it.
    assert rt.handle_invoke("requirements/archive", {"_host": host, "id": b})["ok"] is True
    assert rt.handle_invoke("requirements/get", {"_host": host, "id": b})["requirement"]["archived"] is True
    assert all(x["id"] != b for x in rt.handle_invoke("requirements/list", {"_host": host})["items"])
    archived_rows = [x for x in list_ids([a, b], pageSize=50)["items"] if x["id"] == b]
    assert len(archived_rows) == 1 and archived_rows[0]["archived"] is True

    # A bad batch is a business error, never a silently unfiltered list.
    assert list_ids("abc")["code"] == "invalid_ids"
    assert list_ids([f"r{i}" for i in range(101)])["code"] == "invalid_ids"
    assert list_ids([])["total"] == 2  # no ids at all is the default view: a and c (b is archived)


def test_requirement_doc_version_binding_filtering_and_backfill(tmp_path: Path) -> None:
    """Verify explicit docVersionId bind/update, list filtering by docVersionId/changeTag, and legacy backfill."""
    _parser, _diff, _ai_prompts, store_mod = _load_plugin_modules()
    worker_mod = _load_worker_module()

    data_dir = tmp_path / "req-docver-filter"
    store = store_mod.RequirementsStore(data_dir)
    rt = worker_mod.RequirementsRuntime(store)
    host = {"tenantId": "t-1", "projectId": "proj-dv", "userId": "u-1", "userDisplayName": "Alice"}

    imp = rt.handle_invoke(
        "documents/import",
        {
            "_host": host,
            "name": "文档A",
            "docType": "PRD",
            "versionLabel": "v1.0",
            "projectVersionId": "pv-1",
            "projectVersionName": "v1.0",
            "filename": "a1.md",
            "fileBase64": base64.b64encode("# 模块A\n内容1\n".encode()).decode("ascii"),
            "autoSplitModules": True,
            "autoSplitRequirements": False,
        },
    )
    doc_id = imp["document"]["id"]
    v1_id = imp["document"]["versions"][0]["id"]

    up = rt.handle_invoke(
        "documents/upload-version",
        {
            "_host": host,
            "documentId": doc_id,
            "filename": "a2.md",
            "fileBase64": base64.b64encode("# 模块A\n内容2\n".encode()).decode("ascii"),
            "versionLabel": "v2.0",
            "projectVersionId": "pv-2",
            "projectVersionName": "v2.0",
            "autoSplitNewModules": False,
            "autoSplitRequirements": False,
        },
    )
    v2_id = up["versionId"]

    # Create requirement explicitly bound to v1_id even though doc latest is v2_id
    r1 = rt.handle_invoke(
        "requirements/create",
        {
            "_host": host,
            "title": "手建需求绑定 v1.0",
            "documentId": doc_id,
            "docVersionId": v1_id,
            "priority": "P0",
        },
    )
    assert r1["ok"] is True
    assert r1["requirement"]["docVersionId"] == v1_id
    assert r1["requirement"]["documentVersion"] == "v1.0"
    assert r1["requirement"]["projectVersionId"] == "pv-1"

    # Reject bogus docVersionId
    bad_create = rt.handle_invoke(
        "requirements/create",
        {
            "_host": host,
            "title": "无效修订",
            "documentId": doc_id,
            "docVersionId": "ver-missing",
        },
    )
    assert bad_create["ok"] is False
    assert bad_create["code"] == "version_not_found"

    # Rebind to v2_id via update
    upd = rt.handle_invoke(
        "requirements/update",
        {"_host": host, "id": r1["requirement"]["id"], "docVersionId": v2_id},
    )
    assert upd["ok"] is True
    assert upd["requirement"]["docVersionId"] == v2_id
    assert upd["requirement"]["documentVersion"] == "v2.0"

    # Filter list by docVersionId & changeTag
    r2 = rt.handle_invoke(
        "requirements/create",
        {"_host": host, "title": "手建需求绑定 v1.0 第二条", "documentId": doc_id, "docVersionId": v1_id},
    )
    assert r2["ok"] is True

    by_v2 = rt.handle_invoke("requirements/list", {"_host": host, "docVersionId": v2_id})
    assert by_v2["total"] == 1
    assert by_v2["items"][0]["id"] == r1["requirement"]["id"]

    by_new = rt.handle_invoke("requirements/list", {"_host": host, "changeTag": "new"})
    assert by_new["total"] == 2
    by_mod = rt.handle_invoke("requirements/list", {"_host": host, "changeTag": "modified"})
    assert by_mod["total"] == 0

    # Simulate legacy row with empty doc_version_id -> re-opening Store backfills automatically
    with store._connect() as conn:
        conn.execute(
            "UPDATE requirements SET doc_version_id = '' WHERE id = ?",
            (r2["requirement"]["id"],),
        )
    reopened = store_mod.RequirementsStore(data_dir)
    migrated = reopened.get_requirement("t-1", "proj-dv", req_id=r2["requirement"]["id"])
    assert migrated["docVersionId"] == v1_id
    assert migrated["documentVersion"] == "v1.0"


def test_document_edit_updates_version_label_and_project_version(tmp_path: Path) -> None:
    """文档行内「编辑」：documents/update 一次提交文档版本号 + 关联项目版本。

    - 版本号改的是最新修订版的标签：document_versions 与 documents.current_version 镜像同步，
      历史修订版与绑定在旧修订版的需求点不受影响；
    - 项目版本更新级联到文档下的需求点；传空串清空 = 未关联；
    - 非空校验（invalid_document_version）与文档内大小写不敏感去重（duplicate_version）fail-closed；
    - 不带这两个键的调用保持部分更新语义。
    """
    _parser, _diff, _ai_prompts, store_mod = _load_plugin_modules()
    worker_mod = _load_worker_module()

    data_dir = tmp_path / "req-doc-edit"
    store = store_mod.RequirementsStore(data_dir)
    rt = worker_mod.RequirementsRuntime(store)
    host = {"tenantId": "t-1", "projectId": "proj-edit", "userId": "u-1", "userDisplayName": "Alice"}

    imp = rt.handle_invoke(
        "documents/import",
        {
            "_host": host,
            "name": "文档A",
            "docType": "PRD",
            "versionLabel": "v1.0",
            "projectVersionId": "pv-1",
            "projectVersionName": "V1",
            "filename": "a1.md",
            "fileBase64": base64.b64encode("# 模块A\n内容1\n".encode()).decode("ascii"),
            "autoSplitModules": True,
            "autoSplitRequirements": False,
        },
    )
    assert imp["ok"] is True
    doc_id = imp["document"]["id"]
    v1_id = imp["document"]["versions"][0]["id"]

    # 上传 v2.0（同关联 pv-1）后再建一个绑定最新修订版的需求点
    up = rt.handle_invoke(
        "documents/upload-version",
        {
            "_host": host,
            "documentId": doc_id,
            "filename": "a2.md",
            "fileBase64": base64.b64encode("# 模块A\n内容2\n".encode()).decode("ascii"),
            "versionLabel": "v2.0",
            "projectVersionId": "pv-1",
            "projectVersionName": "V1",
            "autoSplitNewModules": False,
            "autoSplitRequirements": False,
        },
    )
    assert up["ok"] is True
    v2_id = up["versionId"]

    req_old = rt.handle_invoke(
        "requirements/create",
        {"_host": host, "title": "旧修订需求", "documentId": doc_id, "docVersionId": v1_id},
    )
    assert req_old["ok"] is True
    req_new = rt.handle_invoke(
        "requirements/create",
        {"_host": host, "title": "最新修订需求", "documentId": doc_id},
    )
    assert req_new["ok"] is True
    assert req_new["requirement"]["docVersionId"] == v2_id

    # 一次提交两个字段：最新修订版改名 v2.1 + 换关联项目版本 pv-2
    edit = rt.handle_invoke(
        "documents/update",
        {
            "_host": host,
            "id": doc_id,
            "versionLabel": "v2.1",
            "projectVersionId": "pv-2",
            "projectVersionName": "V2",
        },
    )
    assert edit["ok"] is True
    doc = edit["document"]
    assert doc["currentVersion"] == "v2.1"
    assert doc["projectVersionId"] == "pv-2"
    labels = {v["id"]: v["versionLabel"] for v in doc["versions"]}
    assert labels[v2_id] == "v2.1"
    assert labels[v1_id] == "v1.0"

    # 文档列表行与需求点可见新版本号 / 新项目版本；旧修订绑定不受影响
    docs = rt.handle_invoke("documents/list", {"_host": host})
    row = next(d for d in docs["items"] if d["id"] == doc_id)
    assert row["currentVersion"] == "v2.1"
    assert row["projectVersionName"] == "V2"
    lst = rt.handle_invoke("requirements/list", {"_host": host})
    by_title = {r["title"]: r for r in lst["items"]}
    assert by_title["最新修订需求"]["documentVersion"] == "v2.1"
    assert by_title["最新修订需求"]["projectVersionId"] == "pv-2"
    assert by_title["旧修订需求"]["documentVersion"] == "v1.0"
    assert by_title["旧修订需求"]["projectVersionId"] == "pv-2"

    # 不带 versionLabel / projectVersionId 键的调用保持部分更新语义
    partial = rt.handle_invoke("documents/update", {"_host": host, "id": doc_id, "name": "文档A"})
    assert partial["ok"] is True
    assert partial["document"]["currentVersion"] == "v2.1"
    assert partial["document"]["projectVersionId"] == "pv-2"

    # 文档版本号非空校验
    empty = rt.handle_invoke(
        "documents/update",
        {"_host": host, "id": doc_id, "versionLabel": "   "},
    )
    assert empty["ok"] is False
    assert empty["code"] == "invalid_document_version"

    # 文档内大小写不敏感去重（与历史修订版 v1.0 冲突）
    dup = rt.handle_invoke(
        "documents/update",
        {"_host": host, "id": doc_id, "versionLabel": "V1.0"},
    )
    assert dup["ok"] is False
    assert dup["code"] == "duplicate_version"

    # 项目版本清空 = 未关联：文档与需求点的关联一并清除
    clear = rt.handle_invoke(
        "documents/update",
        {
            "_host": host,
            "id": doc_id,
            "versionLabel": "v2.1",
            "projectVersionId": "",
            "projectVersionName": "",
        },
    )
    assert clear["ok"] is True
    assert clear["document"]["projectVersionId"] == ""
    lst2 = rt.handle_invoke("requirements/list", {"_host": host})
    assert all(r["projectVersionId"] == "" for r in lst2["items"])


def test_code_only_impact_analysis_and_req_point_persistence(tmp_path: Path) -> None:
    """Verify code-only change impact analysis against existing requirements and req-level persistence."""
    _parser, _diff, _ai_prompts, store_mod = _load_plugin_modules()
    worker_mod = _load_worker_module()

    data_dir = tmp_path / "req-code-impact"
    store = store_mod.RequirementsStore(data_dir)
    rt = worker_mod.RequirementsRuntime(store)
    host = {"tenantId": "t-1", "projectId": "proj-impact", "userId": "u-1", "userDisplayName": "Alice"}

    # Upload single-revision PRD (no 2-revision PRD diff) and create two active requirements
    imp = rt.handle_invoke(
        "documents/import",
        {
            "_host": host,
            "name": "单版需求基准",
            "docType": "PRD",
            "versionLabel": "v1.0",
            "projectVersionId": "pv-1",
            "projectVersionName": "v1.0",
            "filename": "base-v1.md",
            "fileBase64": base64.b64encode("# 认证与导出\n支持账号密码登录与旧版 CSV 导出。\n".encode()).decode("ascii"),
            "autoSplitModules": False,
            "autoSplitRequirements": False,
        },
    )
    assert imp["ok"] is True
    doc_id = imp["document"]["id"]
    v1_id = imp["document"]["versions"][0]["id"]

    req_login = rt.handle_invoke(
        "requirements/create",
        {
            "_host": host,
            "documentId": doc_id,
            "docVersionId": v1_id,
            "title": "账号密码登录校验",
            "description": "输入账号和密码校验登录态。",
            "priority": "P1",
        },
    )["requirement"]
    req_csv = rt.handle_invoke(
        "requirements/create",
        {
            "_host": host,
            "documentId": doc_id,
            "docVersionId": v1_id,
            "title": "旧版 CSV 异步导出",
            "description": "生成并下载旧版 CSV 报表。",
            "priority": "P2",
        },
    )["requirement"]

    # 1. Single-revision PRD prepares code_only prompt with existing REQ-xxx and sanitized commits
    prep = rt.handle_invoke(
        "ai/prepare-req-code-compare",
        {
            "_host": host,
            "documentId": doc_id,
            "fromVersionId": v1_id,
            "toVersionId": v1_id,
            "baseProjectVersionId": "pv-1",
            "targetProjectVersionId": "pv-2",
            "baseProjectVersionName": "v1.0",
            "targetProjectVersionName": "v1.1",
            "codeChangeset": {
                "commits": [
                    {
                        "sha": "def7890123",
                        "summary": "feat(auth): enforce MFA token after password check",
                        "repoName": "core-api",
                        "authorEmail": "dev-hidden@example.com",
                    },
                    {
                        "sha": "ghi4567890",
                        "summary": "chore(export): remove legacy csv exporter and add oauth callback",
                        "repoName": "core-api",
                    },
                ],
                "files": [
                    {"path": "apps/server/auth/login.py", "status": "modified", "repoName": "core-api"},
                    {"path": "apps/server/auth/oauth.py", "status": "added", "repoName": "core-api"},
                    {"path": "apps/server/export/legacy_csv.py", "status": "deleted", "repoName": "core-api"},
                ],
            },
            "language": "zh",
        },
    )
    assert prep["ok"] is True
    assert prep["analysisScope"] == "code_only"
    assert prep["existingReqCount"] == 2
    assert req_login["code"] in prep["prompt"]
    assert req_csv["code"] in prep["prompt"]
    assert "feat(auth): enforce MFA token" in prep["prompt"]
    assert "dev-hidden@example.com" not in prep["prompt"]

    # Empty changeset without PRD diff returns ok=False
    empty_prep = rt.handle_invoke(
        "ai/prepare-req-code-compare",
        {
            "_host": host,
            "documentId": doc_id,
            "baseProjectVersionName": "v1.0",
            "targetProjectVersionName": "v1.1",
            "codeChangeset": {"commits": [], "files": []},
            "language": "zh",
        },
    )
    assert empty_prep["ok"] is False

    # 2. Save report: hydrates real reqIds, filters hallucinated REQ-999, persists single-doc code_only
    raw_impact = json.dumps(
        {
            "summary": "登录校验受 MFA 改造影响，新增 OAuth 回调需求，旧版 CSV 导出已从代码移除。",
            "coverageRate": 75,
            "impactedRequirements": [
                {
                    "reqCode": req_login["code"],
                    "title": req_login["title"],
                    "codeEvidence": "apps/server/auth/login.py",
                    "impactSummary": "密码校验后强制要求 MFA Token",
                    "risk": "high",
                    "testFocus": "验证开启/关闭 MFA 用户的登录链路",
                },
                {
                    "reqCode": "REQ-999",
                    "title": "幻觉需求应被过滤",
                    "codeEvidence": "fake.py",
                    "impactSummary": "hallucinated",
                    "risk": "low",
                },
            ],
            "addedByCode": [
                {
                    "title": "第三方 OAuth 回调登录",
                    "description": "新增 OAuth 回调接口并签发会话令牌",
                    "codeEvidence": "apps/server/auth/oauth.py",
                    "priority": "P1",
                    "testFocus": "验证 state 校验与回调失败兜底",
                }
            ],
            "removedByCode": [
                {
                    "reqCode": req_csv["code"],
                    "title": req_csv["title"],
                    "codeEvidence": "apps/server/export/legacy_csv.py",
                    "reason": "旧版 CSV 导出模块已被删除",
                    "severity": "medium",
                    "action": "确认下线后归档该需求",
                },
                {
                    "reqCode": "REQ-998",
                    "title": "不存在的废弃需求",
                    "codeEvidence": "fake_del.py",
                    "reason": "hallucinated",
                    "severity": "low",
                },
            ],
        },
        ensure_ascii=False,
    )
    saved = rt.handle_invoke(
        "compare/align/save",
        {
            "_host": host,
            "documentId": doc_id,
            "fromVersionId": "",
            "toVersionId": "",
            "baseProjectVersionId": "pv-1",
            "targetProjectVersionId": "pv-2",
            "baseProjectVersionName": "v1.0",
            "targetProjectVersionName": "v1.1",
            "language": "zh",
            "model": "gpt-test",
            "rawText": raw_impact,
        },
    )
    assert saved["ok"] is True
    assert saved["comparison"]["documentId"] == doc_id
    assert saved["comparison"]["fromVersionId"] == ""
    assert saved["comparison"]["toVersionId"] == ""
    rpt = saved["report"]
    assert len(rpt["impactedRequirements"]) == 1
    assert rpt["impactedRequirements"][0]["reqId"] == req_login["id"]
    assert rpt["impactedRequirements"][0]["reqCode"] == req_login["code"]
    assert len(rpt["addedByCode"]) == 1
    assert rpt["addedByCode"][0]["title"] == "第三方 OAuth 回调登录"
    assert len(rpt["removedByCode"]) == 1
    assert rpt["removedByCode"][0]["reqId"] == req_csv["id"]

    # Re-opening store restores single-doc code_only report
    rt_reopened = worker_mod.RequirementsRuntime(store_mod.RequirementsStore(data_dir))
    restored = rt_reopened.handle_invoke(
        "compare/align/get",
        {
            "_host": host,
            "documentId": doc_id,
            "baseProjectVersionId": "pv-1",
            "targetProjectVersionId": "pv-2",
        },
    )
    assert restored["ok"] is True
    assert restored["comparison"] is not None
    assert restored["comparison"]["report"]["impactedRequirements"][0]["reqId"] == req_login["id"]

    # 3. Document-less pure project code-only comparison (documentId == "") persists across reopen
    docless_saved = rt_reopened.handle_invoke(
        "compare/align/save",
        {
            "_host": host,
            "documentId": "",
            "baseProjectVersionId": "pv-2",
            "targetProjectVersionId": "pv-3",
            "baseProjectVersionName": "v1.1",
            "targetProjectVersionName": "v1.2",
            "language": "zh",
            "model": "gpt-test",
            "report": {
                "summary": "无 PRD 文档纯代码影响分析",
                "coverageRate": 90,
                "impactedRequirements": [
                    {
                        "reqCode": req_login["code"],
                        "title": req_login["title"],
                        "codeEvidence": "auth.py",
                        "impactSummary": "调整会话超时",
                        "risk": "low",
                        "testFocus": "验证超时重登",
                    }
                ],
                "addedByCode": [],
                "removedByCode": [],
            },
        },
    )
    assert docless_saved["ok"] is True
    assert docless_saved["comparison"]["documentId"] == ""

    docless_got = rt_reopened.handle_invoke(
        "compare/align/get",
        {
            "_host": host,
            "documentId": "",
            "baseProjectVersionId": "pv-2",
            "targetProjectVersionId": "pv-3",
        },
    )
    assert docless_got["ok"] is True
    assert docless_got["comparison"]["documentId"] == ""
    assert docless_got["comparison"]["report"]["impactedRequirements"][0]["reqId"] == req_login["id"]

def test_download_original_every_importable_extension_reaches_host_download() -> None:
    """「下载原文」把文件交给宿主写盘（`host.download`），宿主只认白名单里的 MIME（WHTEST-942）。

    插件页面在 `sandbox="allow-scripts"` 里自己触发的 `<a download>` 会被浏览器拦掉、也没有报错，
    所以 `ui/bridge.js` 的扩展名 → MIME 对照表必须覆盖每一种可导入的扩展名，且 MIME 必须在宿主
    `pluginDownload.ts` 的白名单里；缺任何一项，用户看到的就是「点下载原文没反应」。
    """
    import re

    parser, _diff, _ai_prompts, _store = _load_plugin_modules()
    bridge_src = (REQ_PLUGIN_DIR / "frontend" / "public" / "bridge.js").read_text(encoding="utf-8")
    host_src = (REPO_ROOT / "apps" / "web" / "src" / "host" / "pluginDownload.ts").read_text(
        encoding="utf-8"
    )

    bridge_block = re.search(r"const DOWNLOAD_MIME_BY_EXT = \{(.*?)\n  \};", bridge_src, re.S)
    assert bridge_block is not None, "ui/bridge.js 没有 DOWNLOAD_MIME_BY_EXT 对照表"
    plugin_map = dict(re.findall(r"^\s*([a-z0-9]+):\s*'([^']+)'", bridge_block.group(1), re.M))

    host_block = re.search(
        r"DOWNLOAD_MIME_EXTENSIONS[^=]*= new Map\(\[(.*?)\n\]\);", host_src, re.S
    )
    assert host_block is not None, "pluginDownload.ts 没有 DOWNLOAD_MIME_EXTENSIONS 白名单"
    host_mimes = set(re.findall(r"\[\s*'([^']+)',\s*\[", host_block.group(1)))
    assert "application/pdf" in host_mimes

    for ext in sorted(parser.ALLOWED_EXTENSIONS):
        mime = plugin_map.get(ext.lstrip("."))
        assert mime, (
            f"ui/bridge.js 的 DOWNLOAD_MIME_BY_EXT 缺少可导入扩展名 {ext}："
            "下载会落到沙箱 iframe 里的 <a download>，被浏览器拦掉且没有报错"
        )
        assert mime in host_mimes, f"{ext} 的 MIME {mime} 不在宿主 host.download 白名单里"

    # 需求文档最常见的就是 Word：只放开不含宏的 .docx。
    assert (
        plugin_map["docx"]
        == "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    )


def test_prepare_generate_cases_prompt_parse_and_guards(tmp_path: Path) -> None:
    """ai/prepare-generate-cases renders the selected requirement points, maps drafts back to
    them, and fails closed on bad selections or unusable model output."""
    _parser, _diff, ai_prompts, store_mod = _load_plugin_modules()
    worker_mod = _load_worker_module()

    store = store_mod.RequirementsStore(tmp_path / "req-gen-cases")
    rt = worker_mod.RequirementsRuntime(store)
    host = {"tenantId": "t-1", "projectId": "proj-gen", "userId": "u-1", "userDisplayName": "Alice"}

    imp = rt.handle_invoke(
        "documents/import",
        {
            "_host": host,
            "name": "生成用例需求文档",
            "docType": "PRD",
            "versionLabel": "v1.0",
            "projectVersionId": "pv-1",
            "projectVersionName": "v1.0",
            "filename": "gen-v1.md",
            "fileBase64": base64.b64encode("# 登录鉴权\n支持密码登录。\n".encode()).decode("ascii"),
            "autoSplitModules": False,
            "autoSplitRequirements": False,
        },
    )
    assert imp["ok"] is True
    doc_id = imp["document"]["id"]
    mod = rt.handle_invoke(
        "modules/create", {"_host": host, "documentId": doc_id, "name": "登录鉴权"}
    )
    assert mod["ok"] is True
    module_id = mod["module"]["id"]

    login_req = rt.handle_invoke(
        "requirements/create",
        {
            "_host": host,
            "title": "账号密码登录",
            "description": "用户可用邮箱与密码登录。",
            "acceptanceCriteria": ["正确凭据登录成功", "密码连续错误 3 次锁定账号"],
            "priority": "P0",
            "documentId": doc_id,
            "moduleId": module_id,
        },
    )["requirement"]
    export_req = rt.handle_invoke(
        "requirements/create",
        {"_host": host, "title": "报表导出", "description": "支持导出 Excel 报表。", "priority": "P2"},
    )["requirement"]

    prep = rt.handle_invoke(
        "ai/prepare-generate-cases",
        {"_host": host, "requirementIds": [login_req["id"]], "language": "zh"},
    )
    assert prep["ok"] is True
    assert prep["requirements"] == [
        {"id": login_req["id"], "code": login_req["code"], "title": "账号密码登录"}
    ]
    assert login_req["code"] in prep["prompt"]
    assert "用户可用邮箱与密码登录。" in prep["prompt"]
    assert "密码连续错误 3 次锁定账号" in prep["prompt"]
    assert "登录鉴权" in prep["prompt"]
    assert "用例" in prep["systemPrompt"]

    raw = json.dumps(
        {
            "cases": [
                {
                    "requirementCode": login_req["code"],
                    "title": "正确凭据登录成功",
                    "priority": "P0",
                    "preconditions": "账号已注册并激活",
                    "steps": [{"action": "输入正确邮箱与密码", "expected": "进入工作台首页"}],
                    "remark": "",
                },
                {
                    "requirementCode": export_req["code"],
                    "title": "导出 Excel 报表",
                    "steps": [{"action": "点击导出", "expected": "下载 xlsx 文件"}],
                },
                {"requirementCode": login_req["code"], "title": "", "steps": [{"action": "空标题"}]},
                {"requirementCode": login_req["code"], "title": "无步骤草稿", "steps": []},
                {
                    "requirementCode": login_req["code"],
                    "title": "正确凭据登录成功",
                    "steps": [{"action": "重复标题"}],
                },
                {"requirementCode": "REQ-9999", "title": "无法归属的草稿", "steps": [{"action": "x"}]},
            ]
        },
        ensure_ascii=False,
    )
    parsed = rt.handle_invoke(
        "ai/prepare-generate-cases",
        {
            "_host": host,
            "requirementIds": [login_req["id"], export_req["id"]],
            "parseRawText": raw,
        },
    )
    assert parsed["ok"] is True
    assert parsed["warnings"] == []
    assert [c["title"] for c in parsed["cases"]] == ["正确凭据登录成功", "导出 Excel 报表"]
    first = parsed["cases"][0]
    assert first["module"] == "登录鉴权"
    assert first["priority"] == "P0"
    assert first["preconditions"] == "账号已注册并激活"
    assert first["steps"] == [{"action": "输入正确邮箱与密码", "expected": "进入工作台首页"}]
    assert first["requirement"] == {
        "id": login_req["id"],
        "code": login_req["code"],
        "title": "账号密码登录",
    }
    assert parsed["cases"][1]["priority"] == "P2"
    rejected = {item["reason"] for item in parsed["rejected"]}
    assert {"missing_title", "missing_steps", "duplicate_title", "unknown_requirement"} <= rejected

    partial = rt.handle_invoke(
        "ai/prepare-generate-cases",
        {
            "_host": host,
            "requirementIds": [login_req["id"], export_req["id"]],
            "parseRawText": json.dumps({"cases": [{"requirementCode": login_req["code"], "title": "只覆盖登录", "steps": [{"action": "a", "expected": "b"}]}]}, ensure_ascii=False),
        },
    )
    assert partial["ok"] is True
    assert partial["warnings"] == [f"需求 {export_req['code']} 未生成可用用例。"]

    empty_sel = rt.handle_invoke(
        "ai/prepare-generate-cases", {"_host": host, "requirementIds": []}
    )
    assert empty_sel["ok"] is False
    assert empty_sel["code"] == "invalid_request"
    too_many = rt.handle_invoke(
        "ai/prepare-generate-cases",
        {
            "_host": host,
            "requirementIds": [f"req-{i}" for i in range(ai_prompts.MAX_GENERATE_REQUIREMENTS + 1)],
        },
    )
    assert too_many["ok"] is False
    assert too_many["code"] == "too_many_requirements"
    unknown = rt.handle_invoke(
        "ai/prepare-generate-cases", {"_host": host, "requirementIds": ["req-missing"]}
    )
    assert unknown["ok"] is False
    assert unknown["code"] == "requirement_not_found"
    cross_project = rt.handle_invoke(
        "ai/prepare-generate-cases",
        {
            "_host": {"tenantId": "t-1", "projectId": "proj-other", "userId": "u-9"},
            "requirementIds": [login_req["id"]],
        },
    )
    assert cross_project["ok"] is False
    assert cross_project["code"] == "requirement_not_found"
    unusable = rt.handle_invoke(
        "ai/prepare-generate-cases",
        {"_host": host, "requirementIds": [login_req["id"]], "parseRawText": "not json at all"},
    )
    assert unusable["ok"] is False
    assert unusable["code"] == "ai_response_invalid_json"

    rt.handle_invoke("requirements/archive", {"_host": host, "id": export_req["id"]})
    archived = rt.handle_invoke(
        "ai/prepare-generate-cases", {"_host": host, "requirementIds": [export_req["id"]]}
    )
    assert archived["ok"] is False
    assert archived["code"] == "requirement_archived"



def test_requirement_list_shows_linked_cases() -> None:
    """The requirement list and detail view show which cases were generated from / linked to each
    requirement. Cases are written into Test Cases (which owns the links), so the page reads them
    back through the gateway in one batched call per page; a missing provider only hides the column."""
    import shutil
    import subprocess

    import yaml

    # Manifest: a weak read dependency next to the write one (the plugin keeps working without
    # Test Cases), reached only through the exact allowlist entries.
    manifest = yaml.safe_load((REQ_PLUGIN_DIR / "wharttest.plugin.yaml").read_text(encoding="utf-8"))
    model = PluginManifest.model_validate(manifest)
    assert not model.consumes
    assert [(c.plugin_id, c.export, c.mode) for c in model.optional_consumes] == [
        ("com.wharttest.test-cases", "cases.create@1", "write"),
        ("com.wharttest.test-cases", "cases.list_by_requirements@1", "read"),
        ("com.wharttest.test-cases", "cases.notify_requirement_change@1", "write"),
        ("com.wharttest.ui-automation", "cases.list@1", "read"),
    ]
    linked = model.optional_consumes[1]
    assert linked.reason and linked.reason_en
    allowlist = manifest["client"]["apiAllowlist"]
    assert "host.plugin.listAvailable" in allowlist and "host.plugin.call" in allowlist
    # Clicking a case name opens that case in Test Cases: the page only asks the host to navigate.
    assert "host.navigate" in allowlist
    bridge_js = (REQ_PLUGIN_DIR / "frontend" / "public" / "bridge.js").read_text(encoding="utf-8")
    assert "rpc('host.navigate', { pluginId, query }" in bridge_js
    assert "navigateToPlugin," in bridge_js

    # legacy DOM 控制器已 React 化：需求列表在 RequirementsWorkbench.tsx（列表胶囊 + 详情卡片），
    # 取数与归一化在 requirements/linkedCases.ts + requirements/shared.ts，跳转在 shared.ts，
    # 变更通知在 utils/notify.ts，接口层 api.ts。
    workbench_tsx = (REQ_PLUGIN_DIR / "frontend" / "src" / "pages" / "requirements" / "components" / "RequirementsWorkbench.tsx").read_text(encoding="utf-8")
    detail_tsx = (REQ_PLUGIN_DIR / "frontend" / "src" / "pages" / "requirements" / "components" / "requirements" / "ReqDetail.tsx").read_text(encoding="utf-8")
    # 组件实际文件名为 ReqEditorDialog.tsx（Drawer 为迁移期旧名，文件不存在）
    editor_tsx = (REQ_PLUGIN_DIR / "frontend" / "src" / "pages" / "requirements" / "components" / "requirements" / "ReqEditorDialog.tsx").read_text(encoding="utf-8")
    linked_ts = (REQ_PLUGIN_DIR / "frontend" / "src" / "pages" / "requirements" / "components" / "requirements" / "linkedCases.ts").read_text(encoding="utf-8")
    shared_ts = (REQ_PLUGIN_DIR / "frontend" / "src" / "pages" / "requirements" / "components" / "requirements" / "shared.ts").read_text(encoding="utf-8")
    api_ts = (REQ_PLUGIN_DIR / "frontend" / "src" / "pages" / "requirements" / "api.ts").read_text(encoding="utf-8")
    notify_ts = (REQ_PLUGIN_DIR / "frontend" / "src" / "pages" / "requirements" / "utils" / "notify.ts").read_text(encoding="utf-8")
    ui_css = (REQ_PLUGIN_DIR / "frontend" / "src" / "styles" / "requirements.css").read_text(encoding="utf-8")

    # React 列表带「关联用例」列头（copy.colCases）；工具条批量归档 / 批量生成入口已下线，
    # 生成入口已整体下线（data-casegen-trigger 这类 DOM 触发器随 DOM 渲染层一起下线）。
    assert "title: copy.colCases," in workbench_tsx
    assert "btnGenerateCases" not in workbench_tsx and "btnBatchArchive" not in workbench_tsx
    assert "data-casegen-trigger" not in workbench_tsx

    # Page wiring: the list loads one batch after every refresh, the detail view loads its own
    # requirement when the page has not, a written case drops the stale count before the refresh,
    # and the row trigger jumps straight into Test Cases (no inline expansion, so it never opens
    # the detail view).
    assert "CASES_LIST_EXPORT = 'cases.list_by_requirements@1'" in api_ts
    # Editing / deleting a requirement or updating its document notifies Test Cases (weak write
    # dependency; the call swallows failures so the requirement side keeps working).
    assert "REQUIREMENT_CHANGE_EXPORT = 'cases.notify_requirement_change@1'" in api_ts
    assert "export async function notifyTestCaseRequirementChange(" in notify_ts
    notify_calls = workbench_tsx.count("notifyTestCaseRequirementChange(") + editor_tsx.count("notifyTestCaseRequirementChange(")
    # 本地样式裁决：优先级改为只读标签，不再提供行内改优先级；其余编辑 + 单删 / 批删共 3 处。
    assert notify_calls >= 3, f"需求侧的删除 / 修改通知调用点数量不足: {notify_calls}"
    assert "'cases.list@1'" not in linked_ts  # one call per page, never one per row (60 reads / minute)
    # 列表就绪后按当前页 id 批量补齐关联用例（ensure 幂等，列表渲染不逐行取数）
    assert "const linked = useLinkedCases(" in workbench_tsx
    assert re.search(
        r"const\s+reqIdsKey\s*=\s*useMemo\(\s*\(\)\s*=>\s*requirements\.map\(\(r\)\s*=>\s*r\.id\)\.join\(([\'\"]),\1\)\s*,\s*\[requirements\],?\s*\);",
        workbench_tsx,
    )
    assert re.search(r"linked\.ensure\(reqIdsKey\.split\(([\'\"]),\1\)\);", workbench_tsx)
    # 详情打开时补齐该需求的关联用例
    assert "linkedRef.current.ensure([reqId]);" in workbench_tsx
    # 「生成用例」入口已整体下线：CaseGenModal / openCaseGen / 批量与详情卡片生成按钮一并移除，
    # 页面不再有任何生成转交链路；关联用例展示（列 / 卡 / cases.list 探测）原样保留。
    for gone in ("openCaseGen", "CaseGenModal", "CASES_CREATE_EXPORT", "handleCasesWritten"):
        assert gone not in workbench_tsx
    assert "onGenerateCases" not in detail_tsx
    # 取数：跨插件读 test-cases，按需带上顶栏版本；unavailable 是结局态不是错误
    assert "pluginCall<unknown>(TEST_CASES_PLUGIN_ID, CASES_LIST_EXPORT, {" in linked_ts
    assert "requirementIds: wanted," in linked_ts
    assert "projectVersionId: pvId || undefined," in linked_ts
    assert "LINKED_CASES_UNAVAILABLE_CODES" in linked_ts and "unavailable" in linked_ts
    assert "probePluginExport(CASES_LIST_EXPORT, copy)" in linked_ts
    # 行内胶囊只做跳转（无行内展开）：点了经 host.navigate 去 Test Cases
    assert 'className="tag tag-btn req-cases-pill"' in workbench_tsx
    assert "e.stopPropagation();" in workbench_tsx
    assert "void openLinkedCasesForReq(req.id);" in workbench_tsx
    assert "navigateToTestCases({ reqId });" in workbench_tsx
    assert "navigateToTestCases({ caseId });" in workbench_tsx
    jump = shared_ts[shared_ts.index("export async function navigateToTestCases(") :]
    assert "navigateToPlugin(TEST_CASES_PLUGIN_ID, query)" in jump
    # The inline expansion is gone for good: no expanded-row state, no toggle handler, and the
    # detail card carries no expand row / aria wiring anymore.
    for gone in ("expandedCaseRows", "toggleLinkedCasesRow(", "renderLinkedCasesRow", "req-cases-row", "aria-expanded", "aria-controls"):
        assert gone not in workbench_tsx
        assert gone not in detail_tsx
        assert gone not in linked_ts
    assert "linkedCasesToggle" not in (REQ_PLUGIN_DIR / "frontend" / "src" / "i18n" / "copies.js").read_text(encoding="utf-8")
    assert "openCaseGen" not in workbench_tsx  # 生成入口已整体下线
    # Test Cases is the React frontend now; its navigation contract still carries the case/requirement
    # query keys through host.context.navigation (the old string-based guards belong to its legacy UI).
    tc_host = (REPO_ROOT / "bundled-plugins" / "test-cases" / "frontend" / "src" / "hooks" / "useHost.tsx").read_text(encoding="utf-8")
    assert "navigation" in tc_host
    assert ".req-case-open" in ui_css
    # CSS 只锁语义（选择器 + display:none），不锁格式化后的换行风格
    hide_rule = re.sub(r"\s+", " ", ui_css[ui_css.index(".req-table--hide-cases") :])
    assert ".req-table--hide-cases .col-cases { display: none; }" in hide_rule
    assert ".status-pill--draft" not in ui_css

    # legacy renderers.js 已随 DOM 控制器删除；关联用例的归一化现在收口在
    # requirements/shared.ts，React 渲染由 RequirementsWorkbench / ReqDetail 承接。
    # 这里改为直接断言归一化的源码边界（每个入参 id 都有结果、total 不小于已返回条数、
    # 非法 priority / status / stepsCount 回落到 P1 / pending / 0），渲染层不再有任何
    # dangerouslySetInnerHTML——标题里的 HTML 由 React 转义。
    norm = shared_ts[shared_ts.index("export function normalizeLinkedCasesResponse(") :]
    norm = norm[: norm.index("/* ---------- 跨插件互操作的结局码")]
    assert "for (const id of ids)" in norm, "每个传入的需求 ID 都要有一项"
    assert "Math.max(cases.length, Number(entry.total) || 0)" in norm, "total 不会小于已返回条数"
    case_norm = shared_ts[
        shared_ts.index("export function normalizeLinkedCase(") : shared_ts.index("/** 每个传入的需求 ID")
    ]
    assert "o.priority === 'P0' || o.priority === 'P2' ? o.priority : 'P1'" in case_norm
    assert "(CASE_STATUSES as readonly string[]).includes(status)" in case_norm
    assert ": 'pending'" in case_norm, "非法 status 回落 pending"
    assert "Math.max(0, Number(o.stepsCount) || 0)" in case_norm
    for src in (detail_tsx, workbench_tsx):
        assert "dangerouslySetInnerHTML" not in src, "用例标题必须走 React 转义"

    # 文案中英成对：词典对称 + 条目规模由真实 copies.js 在 node 里核对（只读 i18n，不跑渲染器）。
    node = shutil.which("node")
    assert node, "node is required to check the plugin UI dictionaries"
    script = r"""
globalThis.window = {};
const dir = process.argv[1];
new Function('window', require('fs').readFileSync(dir + '/i18n/copies.js', 'utf8').replace(/export default COPIES;?/, 'window.REQ_I18N = COPIES;'))(window);
const I = window.REQ_I18N;
const zh = Object.keys(I.zh).sort(), en = Object.keys(I.en).sort();
console.log(JSON.stringify({ i18nSymmetric: JSON.stringify(zh) === JSON.stringify(en), i18nCount: zh.length }));
"""
    proc = subprocess.run(
        [node, "-e", script, str(REQ_PLUGIN_DIR / "frontend" / "src")], capture_output=True, text=True, check=True
    )
    dict_check = json.loads(proc.stdout.strip())
    assert dict_check["i18nSymmetric"] is True and dict_check["i18nCount"] > 500


def test_requirement_linked_cases_group_ui_automation() -> None:
    """「关联用例」扩展展示 UI 自动化用例（t-1295）。

    第二组数据源走 ui-automation 的 cases.list@1（requirementIds 批量筛选，一页一次），
    独立探测、静默降级：提供方未装 / 停用 / 项目未授权或取数失败时只隐藏 UI 组，
    功能用例组与整列可用性不受影响；两组都有数据时分组展示并带来源标题。
    """
    import yaml

    manifest = yaml.safe_load((REQ_PLUGIN_DIR / "wharttest.plugin.yaml").read_text(encoding="utf-8"))
    model = PluginManifest.model_validate(manifest)
    # 声明存在性：弱消费 ui-automation cases.list@1（read），reason / reasonEn 双语成对；
    # 桥接白名单沿用既有 host.plugin.call / host.plugin.listAvailable，不新增方法。
    ui_decl = next(c for c in model.optional_consumes if c.plugin_id == "com.wharttest.ui-automation")
    assert (ui_decl.export, ui_decl.mode) == ("cases.list@1", "read")
    assert ui_decl.reason and ui_decl.reason_en
    assert not model.consumes
    allowlist = manifest["client"]["apiAllowlist"]
    assert "host.plugin.call" in allowlist and "host.plugin.listAvailable" in allowlist
    # 提供方接口确实存在且口径匹配（read / project.view / 项目作用域；目标插件只读不改）
    ui_manifest = yaml.safe_load(
        (REPO_ROOT / "bundled-plugins" / "ui-automation" / "wharttest.plugin.yaml").read_text(encoding="utf-8")
    )
    ui_export = next(e for e in ui_manifest["exports"] if e["name"] == "cases.list@1")
    assert ui_export["mode"] == ui_decl.mode and ui_export["kind"] == "data"
    assert ui_export["permission"] == "project.view" and ui_export["scope"] == "project"

    # 接口层：常量声明与清单一致；linkedCases.ts 不出现接口字面量（走常量，一次批量调用）
    api_ts = (REQ_PLUGIN_DIR / "frontend" / "src" / "pages" / "requirements" / "api.ts").read_text(encoding="utf-8")
    assert "UI_AUTOMATION_PLUGIN_ID = 'com.wharttest.ui-automation'" in api_ts
    assert "UI_CASES_LIST_EXPORT = 'cases.list@1'" in api_ts
    assert ui_decl.export in api_ts
    linked_ts = (REQ_PLUGIN_DIR / "frontend" / "src" / "pages" / "requirements" / "components" / "requirements" / "linkedCases.ts").read_text(encoding="utf-8")
    assert "'cases.list@1'" not in linked_ts  # 接口名走常量；取数仍是一页一次、不逐条
    assert "probePluginExportFor(UI_AUTOMATION_PLUGIN_ID, UI_CASES_LIST_EXPORT, copy)" in linked_ts
    ui_block = linked_ts[linked_ts.index("// 第二组：UI 自动化用例") : linked_ts.index("}, [scopeKey, pvId, copy, reset, setStatusBoth]);")]
    assert "requirementIds: wanted," in ui_block
    assert "projectVersionId: pvId || undefined," in ui_block
    assert "pageSize: 200," in ui_block
    # 降级：UI 组的探测不可用与取数失败都只清空 uiByReq，绝不触碰功能用例组的 status / reason
    assert "setStatusBoth" not in ui_block and "setReason" not in ui_block
    assert ui_block.count('setUiByReq((prev) => (prev.size ? new Map<string, UiCasesBucket>() : prev));') == 2
    assert "normalizeUiLinkedCasesResponse(res, wanted)" in ui_block
    # 范围重置与失效同口径覆盖两组
    assert "setUiByReq(new Map());" in linked_ts

    # 归一化：扁平分页按用例自带需求快照拆回每组；每个传入 ID 都有一项（0 条 = 空组）
    shared_ts = (REQ_PLUGIN_DIR / "frontend" / "src" / "pages" / "requirements" / "components" / "requirements" / "shared.ts").read_text(encoding="utf-8")
    assert "export function normalizeUiLinkedCasesResponse(" in shared_ts
    assert "for (const id of ids) out.set(id, { total: 0, cases: [] });" in shared_ts
    assert "wanted.has(rid)" in shared_ts
    case_norm = shared_ts[shared_ts.index("export function normalizeUiLinkedCase(") : shared_ts.index("/**\n * cases.list@1")]
    assert "title: asText(o.name)," in case_norm  # ui-automation 用例名是 name
    assert "stepsCount: Math.max(0, Number(o.stepCount) || 0)," in case_norm
    assert "priority: o.priority === 'P0' || o.priority === 'P2' ? o.priority : 'P1'," in case_norm
    assert "(o.latestExec && typeof o.latestExec === 'object'" in case_norm
    # probe 抽出 pluginId 参数，原探测入口保持向后兼容
    assert "export async function probePluginExportFor(" in shared_ts
    assert "return probePluginExportFor(TEST_CASES_PLUGIN_ID, exportName, copy);" in shared_ts

    # 展示：列表胶囊汇总两组；详情分组展示并带来源标题（功能用例组 / UI 自动化用例组）
    workbench_tsx = (REQ_PLUGIN_DIR / "frontend" / "src" / "pages" / "requirements" / "components" / "RequirementsWorkbench.tsx").read_text(encoding="utf-8")
    detail_tsx = (REQ_PLUGIN_DIR / "frontend" / "src" / "pages" / "requirements" / "components" / "requirements" / "ReqDetail.tsx").read_text(encoding="utf-8")
    assert "const uiTotal = Number(linked.uiByReq.get(req.id)?.total) || 0;" in workbench_tsx
    assert "const count = (Number(entry.total) || 0) + uiTotal;" in workbench_tsx
    assert re.search(
        r"const\s+detailUiCasesEntry\s*=\s*detail\s*\?\s*linked\.uiByReq\.get\(detail\.id\)\s*\|\|\s*null\s*:\s*null;",
        workbench_tsx,
    ), "详情 UI 用例组入口必须接线"
    assert "uiCasesEntry={detailUiCasesEntry}" in workbench_tsx
    assert "copy.linkedCasesGroupFunctional" in detail_tsx
    assert "copy.linkedCasesGroupUi" in detail_tsx
    assert "(Number(casesEntry.total) || 0) + (uiCasesEntry ? Number(uiCasesEntry.total) || 0 : 0)" in detail_tsx
    assert "'status-pill status-pill--' + c.execStatus" in detail_tsx
    assert "(copy.uiExecLabels as Record<string, string>)[status] || status" in detail_tsx
    # UI 组行是纯展示（用例名不可点、不跳转）：详情行内没有打开入口，也没有空组头
    ui_group = detail_tsx[detail_tsx.index("const uiGroup = uiCases.length ? (") :]
    ui_group = ui_group[: ui_group.index("if (!(functionalTotal > 0)) return uiGroup;")]
    assert "onOpenCase" not in ui_group and "req-case-open" not in ui_group
    assert "functionalTotal + uiTotal <= 0" in detail_tsx  # 两组全空才出空态提示
    # 降级行为与拆组口径在前端单测里钉住（hook + 纯函数）
    hook_test = (REQ_PLUGIN_DIR / "frontend" / "src" / "pages" / "requirements" / "components" / "requirements" / "linkedCases.test.ts")
    assert hook_test.exists()
    assert "expect(result.current.uiByReq.size).toBe(0);" in hook_test.read_text(encoding="utf-8")
    assert "normalizeUiLinkedCasesResponse" in (REQ_PLUGIN_DIR / "frontend" / "src" / "pages" / "requirements" / "components" / "requirements" / "shared.test.ts").read_text(encoding="utf-8")

    # i18n 双语成对：三个新键在 zh / en 各出现一次；样式提供分组标题与执行结局药丸
    copies_js = (REQ_PLUGIN_DIR / "frontend" / "src" / "i18n" / "copies.js").read_text(encoding="utf-8")
    for key in ("linkedCasesGroupFunctional:", "linkedCasesGroupUi:", "uiExecLabels: {"):
        assert copies_js.count(key) == 2, f"{key} 应在 zh / en 各出现一次"
    ui_css = (REQ_PLUGIN_DIR / "frontend" / "src" / "styles" / "requirements.css").read_text(encoding="utf-8")
    assert ".req-cases-group-title {" in ui_css
    for pill in (".status-pill--passed {", ".status-pill--failed {", ".status-pill--error {"):
        assert pill in ui_css


def test_requirement_archive_entries_removed() -> None:
    """用户裁决：需求列表不再提供归档 / 恢复 / 批量生成用例入口。

    移除范围：行内「归档/恢复」按钮、详情视图「归档/恢复」按钮、工具条「批量归档」与
    「生成用例」按钮、侧栏「已归档」节点及其筛选状态。后端 requirements/archive、
    requirements/restore 与批量 archive 动作原样保留（对照流程 archiveRemovedCodeRequirement、
    文档更新自动废弃、cmp-archive-req 都在用），统计口径也不动。
    """
    # legacy DOM 控制器已 React 化：需求列表在 RequirementsWorkbench.tsx、详情卡在 ReqDetail.tsx、
    # 树在 ReqTree.tsx、对照流程在 CompareWorkbench.tsx，接口层 api.ts。
    workbench_tsx = (REQ_PLUGIN_DIR / "frontend" / "src" / "pages" / "requirements" / "components" / "RequirementsWorkbench.tsx").read_text(encoding="utf-8")
    detail_tsx = (REQ_PLUGIN_DIR / "frontend" / "src" / "pages" / "requirements" / "components" / "requirements" / "ReqDetail.tsx").read_text(encoding="utf-8")
    tree_tsx = (REQ_PLUGIN_DIR / "frontend" / "src" / "pages" / "requirements" / "components" / "requirements" / "ReqTree.tsx").read_text(encoding="utf-8")
    compare_tsx = (REQ_PLUGIN_DIR / "frontend" / "src" / "pages" / "requirements" / "components" / "CompareWorkbench.tsx").read_text(encoding="utf-8")
    api_ts = (REQ_PLUGIN_DIR / "frontend" / "src" / "pages" / "requirements" / "api.ts").read_text(encoding="utf-8")
    i18n_js = (REQ_PLUGIN_DIR / "frontend" / "src" / "i18n" / "copies.js").read_text(encoding="utf-8")

    # 行内 / 详情 / 批量 / 侧栏入口全部移除：归档、恢复、已归档筛选与批量生成用例
    for needle in (
        "data-row-archive",
        "data-row-restore",
        "btnDetailArchive",
        "btnBatchArchive",
        "btnGenerateCases",
        "data-tree-status",
        "filterArchived",
    ):
        assert needle not in workbench_tsx
        assert needle not in detail_tsx
        assert needle not in tree_tsx
    assert "batchAction: 'archive'" not in workbench_tsx
    assert "data-casegen-trigger" not in workbench_tsx
    # 「生成用例」入口已整体下线：详情卡片与工具条的生成按钮一并移除
    assert "onGenerateCases" not in detail_tsx
    assert "batchGenerateCases" not in detail_tsx
    assert "openCaseGen" not in workbench_tsx
    # 对照流程的后端归档调用保留（这里的 'requirements/archive' 不算 UI 入口残留）
    assert "const archiveRemoved" in compare_tsx
    assert "api.archiveRequirement(" in compare_tsx
    assert "'requirements/archive'" in api_ts
    # 孤儿 i18n 键成对删除；对照流程与详情卡片在用的键保留
    assert "batchArchive:" not in i18n_js and "actionRestore:" not in i18n_js
    assert "actionArchive:" in i18n_js and "confirmArchiveTitle:" in i18n_js
    assert "batchGenerateCases:" not in i18n_js and "statusLabels:" in i18n_js


def test_manifest_action_permissions_cover_every_worker_dispatch_action() -> None:
    """WHTEST-1144: every action the worker dispatches on must be declared in the manifest.

    The T1 dispatcher (install_dispatch.py) is fail-closed for plugins that declare
    per-action permissions: an undeclared action falls back to `plugin.manage`, so a
    missing entry silently 403s ordinary users. This guards against new worker actions
    shipping without a matching `actionPermissions` entry.
    """
    import ast

    import yaml

    worker_src = (REQ_BACKEND_DIR / "worker.py").read_text(encoding="utf-8")
    tree = ast.parse(worker_src)

    worker_actions: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Compare) or not node.comparators:
            continue
        left = node.left
        if not (isinstance(left, ast.Name) and left.id == "norm"):
            continue
        for op, comparator in zip(node.ops, node.comparators, strict=True):
            if isinstance(op, ast.Eq):
                if isinstance(comparator, ast.Constant) and isinstance(comparator.value, str):
                    worker_actions.add(comparator.value.strip().strip("/").lower())
            elif isinstance(op, ast.In):
                if isinstance(comparator, (ast.Tuple, ast.List)):
                    for elt in comparator.elts:
                        if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                            worker_actions.add(elt.value.strip().strip("/").lower())
    worker_actions.discard("")  # `norm in ("", ...)` is the implicit index/status alias
    assert worker_actions, "no dispatch actions found in worker.py; test is broken"

    manifest = yaml.safe_load((REQ_PLUGIN_DIR / "wharttest.plugin.yaml").read_text(encoding="utf-8"))
    action_perms = manifest["entry"]["actionPermissions"]
    declared = {
        str(k).strip().strip("/").lower(): str(v).strip()
        for k, v in action_perms.items()
        if str(v).strip()
    }

    undeclared = sorted(worker_actions - set(declared))
    assert not undeclared, (
        f"worker.py dispatches actions missing from manifest actionPermissions "
        f"(would fail closed to plugin.manage): {undeclared}"
    )

    # Regression for WHTEST-1144 specifically: the read-only diff-analysis preparation
    # must be declared at project.view (same level as ai/prepare-req-code-compare),
    # otherwise non-admin users get 403 on the "AI 差异分析" button.
    assert declared.get("ai/prepare-doc-diff-analysis") == "project.view"


def test_requirement_source_text_export_locates_original_sections(tmp_path: Path) -> None:
    """requirements/source-text: batched original-document excerpts for the Test Cases plugin.

    Every excerpt is the requirement's own section (not the whole document), manual / unknown
    requirements land in `missing`, clips respect maxCharsPerRequirement, and duplicate module
    headings resolve to their own range instead of the first same-named section.
    """
    worker_mod = _load_worker_module()
    store_mod = _load_plugin_modules()[3]
    rt = worker_mod.RequirementsRuntime(store_mod.RequirementsStore(tmp_path / "req-source"))
    host = {"tenantId": "t-1", "projectId": "p-src", "userId": "u-1", "userDisplayName": "Tester"}
    long_body = "支持国际区号，验证码 5 分钟有效。" + "规则说明：按 E.164 校验号码格式。" * 60
    md = (
        "# 用户中心 PRD\n\n## 登录鉴权\n\n### 手机号验证码登录\n\n"
        f"{long_body}\n\n### 登录失败锁定\n\n连续 5 次失败锁定 15 分钟。\n\n"
        "## 订单中心\n\n### 超时关单\n\n未支付订单 15 分钟后自动关闭。\n"
    )
    imported = rt.handle_invoke(
        "documents/import",
        {
            "_host": host,
            "filename": "prd.md",
            "fileBase64": base64.b64encode(md.encode()).decode(),
            "name": "用户中心 PRD",
            "autoSplitModules": True,
            "autoSplitRequirements": True,
        },
    )
    assert imported["ok"] is True
    reqs = rt.handle_invoke("requirements/list", {"_host": host, "pageSize": 50})["items"]
    by_title = {req["title"]: req for req in reqs}
    assert set(by_title) == {"手机号验证码登录", "登录失败锁定", "超时关单"}
    manual = rt.handle_invoke(
        "requirements/create", {"_host": host, "title": "手工需求"}
    )["requirement"]

    res = rt.handle_invoke(
        "requirements/source-text",
        {
            "_host": host,
            "requirementIds": [req["id"] for req in reqs] + [manual["id"], "req-missing"],
        },
    )
    assert res["ok"] is True
    assert res["missing"] == [manual["id"], "req-missing"]
    by_req = {item["requirementId"]: item for item in res["items"]}
    login = by_req[by_title["手机号验证码登录"]["id"]]
    assert login["documentName"] == "用户中心 PRD"
    assert login["documentVersion"].startswith("V")
    assert login["sectionTitle"] == "手机号验证码登录"
    assert "支持国际区号，验证码 5 分钟有效。" in login["content"]
    assert "登录失败锁定" not in login["content"]  # its own section, not the whole document
    assert login["truncated"] is False and login["lineStart"] < login["lineEnd"]
    assert "未支付订单 15 分钟后自动关闭。" in by_req[by_title["超时关单"]["id"]]["content"]

    # maxCharsPerRequirement clips the excerpt and flags it; values clamp to [300, 6000].
    clipped = rt.handle_invoke(
        "requirements/source-text",
        {
            "_host": host,
            "requirementIds": [by_title["手机号验证码登录"]["id"]],
            "maxCharsPerRequirement": 300,
        },
    )["items"][0]
    assert clipped["truncated"] is True and len(clipped["content"]) == 300
    tiny = rt.handle_invoke(
        "requirements/source-text",
        {
            "_host": host,
            "requirementIds": [by_title["手机号验证码登录"]["id"]],
            "maxCharsPerRequirement": 1,
        },
    )["items"][0]
    assert len(tiny["content"]) == 300  # clamped up to the schema minimum

    # Cross-project ids fail closed as missing, never as another project's text.
    other_project = rt.handle_invoke(
        "requirements/source-text",
        {"_host": {**host, "projectId": "p-other"}, "requirementIds": [login["requirementId"]]},
    )
    assert other_project["items"] == [] and other_project["missing"] == [login["requirementId"]]

    too_many = rt.handle_invoke(
        "requirements/source-text",
        {"_host": host, "requirementIds": [f"req-{i}" for i in range(51)]},
    )
    assert too_many["code"] == "too_many_requirements" and too_many["message"]
    empty = rt.handle_invoke("requirements/source-text", {"_host": host, "requirementIds": []})
    assert empty["code"] == "invalid_request" and empty["message"]

    # Duplicate module headings: bullet requirements have no line ref, so the module range must
    # still resolve to each module's own section (rank within same-named headings).
    dup_md = (
        "# PRD\n\n## 功能描述\n\n- 规则 A1：支持退款\n- 规则 A2：拒绝重复退款\n\n"
        "## 功能描述\n\n- 规则 B1：支持换货\n- 规则 B2：换货需补差价\n"
    )
    dup_host = {**host, "projectId": "p-dup"}
    dup_import = rt.handle_invoke(
        "documents/import",
        {
            "_host": dup_host,
            "filename": "dup.md",
            "fileBase64": base64.b64encode(dup_md.encode()).decode(),
            "name": "重复标题文档",
            "autoSplitModules": True,
            "autoSplitRequirements": True,
        },
    )
    assert dup_import["ok"] is True
    dup_reqs = rt.handle_invoke("requirements/list", {"_host": dup_host, "pageSize": 50})["items"]
    assert all(req["sourceRef"].rsplit(" · ", 1)[-1].startswith("#") for req in dup_reqs)
    dup_res = rt.handle_invoke(
        "requirements/source-text",
        {"_host": dup_host, "requirementIds": [req["id"] for req in dup_reqs]},
    )
    dup_by_req = {item["requirementId"]: item["content"] for item in dup_res["items"]}
    refund = next(req for req in dup_reqs if req["title"] == "规则 A1")
    exchange = next(req for req in dup_reqs if req["title"] == "规则 B1")
    assert "规则 A1" in dup_by_req[refund["id"]] and "规则 A2" in dup_by_req[refund["id"]]
    assert "规则 B1" not in dup_by_req[refund["id"]]
    assert "规则 B1" in dup_by_req[exchange["id"]] and "规则 B2" in dup_by_req[exchange["id"]]
    assert "规则 A1" not in dup_by_req[exchange["id"]]


def test_requirement_coords_export_answers_document_and_module_in_one_batch(tmp_path: Path) -> None:
    """requirements/coords: the Test Cases plugin's document → module → requirement tree.

    One batch read gives each requirement's document / module ids and names; manual requirements
    carry empty coordinates, unknown or cross-project ids come back in `missing` in request order.
    """
    worker_mod = _load_worker_module()
    store_mod = _load_plugin_modules()[3]
    rt = worker_mod.RequirementsRuntime(store_mod.RequirementsStore(tmp_path / "req-coords"))
    host = {"tenantId": "t-1", "projectId": "p-coords", "userId": "u-1", "userDisplayName": "Tester"}
    md = (
        "# 用户中心 PRD\n\n## 登录鉴权\n\n### 手机号验证码登录\n\n支持国际区号。\n\n"
        "### 登录失败锁定\n\n连续 5 次失败锁定 15 分钟。\n\n"
        "## 订单中心\n\n### 超时关单\n\n未支付订单 15 分钟后自动关闭。\n"
    )
    imported = rt.handle_invoke(
        "documents/import",
        {
            "_host": host,
            "filename": "prd.md",
            "fileBase64": base64.b64encode(md.encode()).decode(),
            "name": "用户中心 PRD",
            "autoSplitModules": True,
            "autoSplitRequirements": True,
        },
    )
    assert imported["ok"] is True
    reqs = rt.handle_invoke("requirements/list", {"_host": host, "pageSize": 50})["items"]
    manual = rt.handle_invoke(
        "requirements/create", {"_host": host, "title": "手工需求"}
    )["requirement"]

    # Request order (with duplicates and the manual / unknown ids) is preserved; one call answers
    # the whole batch.
    ids = [req["id"] for req in reqs] + [manual["id"], "req-missing", reqs[0]["id"]]
    res = rt.handle_invoke("requirements/coords", {"_host": host, "requirementIds": ids})
    assert res["ok"] is True
    assert res["missing"] == ["req-missing"]
    assert [item["id"] for item in res["items"]] == [req["id"] for req in reqs] + [manual["id"]]
    by_id = {item["id"]: item for item in res["items"]}
    manual_coords = by_id[manual["id"]]
    assert (manual_coords["documentId"], manual_coords["moduleId"]) == ("", "")
    assert manual_coords["changeTag"] == "new"
    for req in reqs:
        item = by_id[req["id"]]
        assert item["documentId"] == req["documentId"] and item["documentId"]
        assert item["documentName"] == req["documentName"] == "用户中心 PRD"
        assert item["moduleId"] == req["moduleId"] and item["moduleId"]
        assert item["moduleName"] == req["moduleName"]
        assert item["archived"] is False
        assert item["changeTag"] in ("", "new", "modified", "deleted")
    # Module coordinates really point at the document's modules (not a global name lookup).
    module_names = {item["moduleName"] for item in res["items"] if item["id"] != manual["id"]}
    assert module_names == {"登录鉴权", "订单中心"}

    # Cross-project ids fail closed as missing, never as another project's coordinates.
    other = rt.handle_invoke(
        "requirements/coords",
        {"_host": {**host, "projectId": "p-other"}, "requirementIds": [reqs[0]["id"], "req-missing"]},
    )
    assert other["items"] == [] and other["missing"] == [reqs[0]["id"], "req-missing"]

    too_many = rt.handle_invoke(
        "requirements/coords", {"_host": host, "requirementIds": [f"req-{i}" for i in range(201)]}
    )
    assert too_many["code"] == "too_many_requirements" and too_many["message"]
    empty = rt.handle_invoke("requirements/coords", {"_host": host, "requirementIds": []})
    assert empty["code"] == "invalid_request" and empty["message"]





def test_page_run_store_accepts_split_kind_for_split_concurrency_guard(tmp_path: Path) -> None:
    """WHTEST-1385：kind=split_job 进 page-runs 通道——拆解跨页并发占位可落库 / 查询 / 删除。"""

    _parser, _diff_engine, _ai_prompts, store_mod = _load_plugin_modules()
    store = store_mod.RequirementsStore(tmp_path / "split-page-run-store.db")
    saved = store.save_page_run(
        "t-1",
        "p-1",
        "u-1",
        kind="split_job",
        run_key="doc-1:ver-1:all",
        progress={"docName": "支付 PRD"},
    )
    assert saved["kind"] == "split_job" and saved["status"] == "running"
    assert saved["progress"] == {"docName": "支付 PRD"}
    rows = store.list_page_runs("t-1", "p-1", "u-1", kind="split_job")
    assert [row["runKey"] for row in rows] == ["doc-1:ver-1:all"]
    assert store.delete_page_run("t-1", "p-1", "u-1", kind="split_job", run_key="doc-1:ver-1:all") is True
    assert store.list_page_runs("t-1", "p-1", "u-1", kind="split_job") == []
    # 未知 kind 一律拒绝（fail-closed 口径不变，只是白名单里多了 split）
    with pytest.raises(store_mod.StoreError):
        store.save_page_run("t-1", "p-1", "u-1", kind="nope", run_key="k")

def _age_page_run_row(db_path, run_key, updated_at):
    """把占位行的 updated_at 改成旧时间：模拟租期已过的孤儿行（绕过 store 的时钟）。"""

    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("UPDATE ai_page_runs SET updated_at = ? WHERE run_key = ?", (updated_at, run_key))
        conn.commit()
    finally:
        conn.close()


def test_acquire_page_run_is_atomic_first_writer_wins(tmp_path: Path) -> None:
    """WHTEST-1402：原子占位——同范围并发只允许一方 created=True，另一方 busy 且行原样保留。

    busy 一方不续租、不覆盖、不删行：那行属于对方的「进行中」展示，动了会破坏
    另一页面 / 对话的 AI 拆解中恢复（WHTEST-1326 同链路）。
    """

    _parser, _diff_engine, _ai_prompts, store_mod = _load_plugin_modules()
    store = store_mod.RequirementsStore(tmp_path / "acquire-store.db")

    first = store.acquire_page_run(
        "t-1", "p-1", "u-1", kind="split_job", run_key="doc-1:ver-1:all", progress={"docName": "A PRD"}
    )
    assert first["created"] is True and first["busy"] is False
    assert first["run"]["status"] == "running"

    row_before = store.list_page_runs("t-1", "p-1", "u-1", kind="split_job")[0]
    second = store.acquire_page_run(
        "t-1", "p-1", "u-1", kind="split_job", run_key="doc-1:ver-1:all", progress={"docName": "B PRD"}
    )
    assert second["created"] is False and second["busy"] is True
    assert second["run"]["id"] == row_before["id"]
    assert second["run"]["progress"] == {"docName": "A PRD"}, "busy 一方绝不覆盖对方的占位进度"
    row_after = store.list_page_runs("t-1", "p-1", "u-1", kind="split_job")[0]
    assert row_after["updatedAt"] == row_before["updatedAt"], "busy 一方不续租对方的行"
    assert row_after["startedAt"] == row_before["startedAt"]

    renewed = store.save_page_run(
        "t-1", "p-1", "u-1", kind="split_job", run_key="doc-1:ver-1:all", progress={"docName": "A PRD"}
    )
    assert renewed["startedAt"] == row_before["startedAt"]


def test_acquire_page_run_takes_over_expired_row(tmp_path: Path) -> None:
    """WHTEST-1402：租期已过的孤儿行视同可接管——重置 started_at 重新占位，不永久挡住发起

    （与「无人审批时占位按租期自然过期，不会永久挡住后续发起」的既有口径一致）。
    """

    _parser, _diff_engine, _ai_prompts, store_mod = _load_plugin_modules()
    store = store_mod.RequirementsStore(tmp_path / "acquire-expired.db")
    db_path = tmp_path / "acquire-expired.db" / "requirements.sqlite3"

    first = store.acquire_page_run(
        "t-1", "p-1", "u-1", kind="split_job", run_key="doc-1:ver-1:all", progress={"docName": "旧"}
    )
    old_id = first["run"]["id"]
    _age_page_run_row(db_path, "doc-1:ver-1:all", "2020-01-01T00:00:00Z")

    takeover = store.acquire_page_run(
        "t-1", "p-1", "u-1", kind="split_job", run_key="doc-1:ver-1:all", progress={"docName": "新"}
    )
    assert takeover["created"] is True and takeover["busy"] is False
    assert takeover["run"]["id"] == old_id
    assert takeover["run"]["progress"] == {"docName": "新"}
    assert takeover["run"]["startedAt"] > "2026-01-01T00:00:00Z", "接管重置 started_at"




def test_store_migrates_legacy_db_filename_and_keeps_data(tmp_path: Path) -> None:
    """库文件统一 <插件域名>.sqlite3：存量 requirements.db 启动时原子改名，数据原样可读。"""

    _parser, _diff_engine, _ai_prompts, store_mod = _load_plugin_modules()
    data_dir = tmp_path / "migrate-legacy"
    data_dir.mkdir()
    legacy_path = data_dir / "requirements.db"
    conn = sqlite3.connect(str(legacy_path))
    conn.executescript(store_mod.SCHEMA_SQL)
    conn.execute(
        "INSERT INTO requirements (id, tenant_id, project_id, code, title, created_at, updated_at)"
        " VALUES ('req-legacy', 't-1', 'p-1', 'R-001', '存量需求', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')"
    )
    conn.commit()
    conn.close()

    store = store_mod.RequirementsStore(data_dir)

    new_path = data_dir / "requirements.sqlite3"
    assert store.db_path == new_path
    assert new_path.exists() and not legacy_path.exists(), "迁移后旧名不残留"
    items = store.list_requirements("t-1", "p-1")["items"]
    assert [item["id"] for item in items] == ["req-legacy"], "迁移必须原样保留数据"


def test_store_migration_moves_wal_sidecars(tmp_path: Path) -> None:
    """迁移时 -wal/-shm 伴生文件随主库一并改名，未 checkpoint 的 WAL 帧不丢。"""

    _parser, _diff_engine, _ai_prompts, store_mod = _load_plugin_modules()
    data_dir = tmp_path / "migrate-sidecars"
    data_dir.mkdir()
    legacy_path = data_dir / "requirements.db"
    conn = sqlite3.connect(str(legacy_path))
    conn.executescript(store_mod.SCHEMA_SQL)
    conn.commit()
    conn.close()
    # 0 字节伴生文件是 WAL 模式的合法形态（上次连接正常关闭后的残留）；这里只验证
    # 「存在即随主库改名」，WAL 帧回放本身由 SQLite 的恢复机制保证。
    (data_dir / "requirements.db-wal").touch()
    (data_dir / "requirements.db-shm").touch()

    store = object.__new__(store_mod.RequirementsStore)
    store.data_dir = data_dir
    store.db_path = data_dir / "requirements.sqlite3"
    store._migrate_legacy_db()

    assert (data_dir / "requirements.sqlite3-wal").exists()
    assert (data_dir / "requirements.sqlite3-shm").exists()
    assert not (data_dir / "requirements.db-wal").exists()
    assert not (data_dir / "requirements.db-shm").exists()
    assert (data_dir / "requirements.sqlite3").exists() and not legacy_path.exists()


def test_store_migration_skipped_when_new_db_already_exists(tmp_path: Path, capsys, caplog) -> None:
    """新名已存在时不迁移不覆盖：旧名与新名并存时以新名库为准，旧文件原样保留。

    并存跳过必须留日志（logging WARNING，J1dwnddMQ6JYq2jZ）：历史库里的存量数据此时在
    页面上不可见，静默跳过会让数据"消失"得无从排查；诊断走 logging、不得污染
    stdout（T1 JSON-RPC 协议通道）。
    """

    _parser, _diff_engine, _ai_prompts, store_mod = _load_plugin_modules()
    data_dir = tmp_path / "migrate-both-exist"
    data_dir.mkdir()
    legacy_path = data_dir / "requirements.db"
    new_path = data_dir / "requirements.sqlite3"
    for path, req_id in ((legacy_path, "req-in-legacy"), (new_path, "req-in-new")):
        conn = sqlite3.connect(str(path))
        conn.executescript(store_mod.SCHEMA_SQL)
        conn.execute(
            "INSERT INTO requirements (id, tenant_id, project_id, code, title, created_at, updated_at)"
            f" VALUES ('{req_id}', 't-1', 'p-1', 'R-001', 'x', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')"
        )
        conn.commit()
        conn.close()

    store = store_mod.RequirementsStore(data_dir)

    assert store.db_path == new_path
    assert legacy_path.exists(), "旧文件必须原样保留，绝不覆盖新名库"
    items = store.list_requirements("t-1", "p-1")["items"]
    assert [item["id"] for item in items] == ["req-in-new"], "两库并存时以新名库为准"

    # 告警改经 store._LOG.warning 发出（与 test_store_migration_coexistence_and_success_are_logged
    # 同一口径）：这里用 caplog 核对同一次建库确实留下含两个库路径与处置方式的 WARNING。
    import logging

    logger_name = "wharttest.plugins.requirements.store"
    warning = " \n".join(
        record.getMessage()
        for record in caplog.records
        if record.name == logger_name and record.levelno >= logging.WARNING
    )
    assert str(legacy_path) in warning and str(new_path) in warning, "并存告警必须给出两个库文件路径"
    assert "存量数据不可见" in warning and "手动合并" in warning, "告警要说明处置方式与数据不可见"
    captured = capsys.readouterr()
    assert "迁移跳过" not in captured.out, "诊断不得进 stdout（协议通道）"


def test_store_migration_coexistence_and_success_are_logged(caplog, tmp_path: Path) -> None:
    """J1dwnddMQ6JYq2jZ 回归：改名迁移不再静默——两库并存跳过时留 WARNING，
    成功改名时留 INFO，存量数据「不可见」至少有迹可循。"""
    import logging

    _parser, _diff_engine, _ai_prompts, store_mod = _load_plugin_modules()
    logger_name = "wharttest.plugins.requirements.store"

    # ① 两库并存：按新名库为准的既定语义不变，但必须留下指路告警。
    both_dir = tmp_path / "migrate-both-exist-log"
    both_dir.mkdir()
    for name in ("requirements.db", "requirements.sqlite3"):
        conn = sqlite3.connect(str(both_dir / name))
        conn.executescript(store_mod.SCHEMA_SQL)
        conn.commit()
        conn.close()
    with caplog.at_level(logging.WARNING, logger=logger_name):
        store = store_mod.RequirementsStore(both_dir)
    warnings = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert any("requirements.db" in msg and "存量数据不可见" in msg for msg in warnings), warnings
    assert store.db_path == both_dir / "requirements.sqlite3"
    assert (both_dir / "requirements.db").exists(), "并存跳过时旧文件原样保留"

    # ② 仅旧库：改名迁移成功后留一条 INFO 指明去向。
    legacy_dir = tmp_path / "migrate-success-log"
    legacy_dir.mkdir()
    conn = sqlite3.connect(str(legacy_dir / "requirements.db"))
    conn.executescript(store_mod.SCHEMA_SQL)
    conn.commit()
    conn.close()
    caplog.clear()
    with caplog.at_level(logging.INFO, logger=logger_name):
        store_mod.RequirementsStore(legacy_dir)
    infos = [r.getMessage() for r in caplog.records if r.levelno >= logging.INFO]
    assert any("已迁移" in msg and "requirements.sqlite3" in msg for msg in infos), infos
    assert (legacy_dir / "requirements.sqlite3").exists()
    assert not (legacy_dir / "requirements.db").exists()


def test_store_fresh_dir_creates_sqlite3_db_directly(tmp_path: Path) -> None:
    """旧名新名都不存在时直接在新名建库，不产生旧名文件。"""

    _parser, _diff_engine, _ai_prompts, store_mod = _load_plugin_modules()
    data_dir = tmp_path / "fresh"

    store = store_mod.RequirementsStore(data_dir)

    assert store.db_path == data_dir / "requirements.sqlite3"
    assert store.db_path.exists()
    assert not (data_dir / "requirements.db").exists()


def test_worker_page_run_save_acquire_returns_busy_for_live_row(tmp_path: Path) -> None:
    """worker ai/page-run-save：acquire=true 原子占位、busy 原样透出；不带 acquire 保持 save 语义。"""


    _parser, _diff_engine, _ai_prompts, store_mod = _load_plugin_modules()
    worker_mod = _load_worker_module()
    store = store_mod.RequirementsStore(tmp_path / "acquire-worker.db")
    rt = worker_mod.RequirementsRuntime(store)
    host = {"tenantId": "t-1", "projectId": "p-1", "userId": "u-1", "userDisplayName": "QA"}

    created = rt.handle_invoke(
        "ai/page-run-save",
        {"_host": host, "kind": "split_job", "runKey": "doc-1:ver-1:all", "progress": {"docName": "A"}, "acquire": True},
    )
    assert created["ok"] is True and created["created"] is True and created["busy"] is False

    busy = rt.handle_invoke(
        "ai/page-run-save",
        {"_host": host, "kind": "split_job", "runKey": "doc-1:ver-1:all", "progress": {"docName": "B"}, "acquire": True},
    )
    assert busy["ok"] is True and busy["busy"] is True and busy["created"] is False
    assert busy["run"]["progress"] == {"docName": "A"}

    plain = rt.handle_invoke(
        "ai/page-run-save", {"_host": host, "kind": "split_job", "runKey": "doc-1:ver-1:all", "progress": {"docName": "C"}}
    )
    assert plain["ok"] is True and "busy" not in plain and "created" not in plain, "不带 acquire 保持原应答形状"
    assert plain["run"]["progress"] == {"docName": "C"}


def test_acquire_page_run_adopts_page_handoff_placeholder(tmp_path: Path) -> None:
    """页面转交占位（handoffPending）由工具首触 acquire 原子认领：split_in_progress 卡死修复。

    页面转交拆解时 acquire 占位并打 handoffPending 标记；对话侧工具首触 acquire 带
    adopt_handoff=True 时同一锁区间认领（清标记 + 刷新租期 + 合并 progress）；并发第二个
    acquire 因标记已清自然 busy；没有标记的普通存活行照旧 busy（双开保护不降级）。
    """

    _parser, _diff_engine, _ai_prompts, store_mod = _load_plugin_modules()
    store = store_mod.RequirementsStore(tmp_path / "acquire-handoff.db")

    # 页面转交：占位 + handoffPending 标记（页面 persistPageRun acquire 一次）
    page = store.acquire_page_run(
        "t-1", "p-1", "u-1",
        kind="split_job",
        run_key="doc-1:ver-1:all",
        progress={"docName": "支付 PRD", "verLabel": "v1.0.0", "handoffPending": True},
    )
    assert page["created"] is True and page["busy"] is False
    assert page["run"]["progress"]["handoffPending"] is True

    # 工具首触：同一行存活且带标记 → 原子认领（不是 busy），progress 合并且标记被清
    claim = store.acquire_page_run(
        "t-1", "p-1", "u-1",
        kind="split_job",
        run_key="doc-1:ver-1:all",
        progress={"docName": "支付 PRD"},
        adopt_handoff=True,
    )
    assert claim["created"] is True and claim["busy"] is False
    assert claim["run"]["id"] == page["run"]["id"], "认领接管的是同一行，不是新占位"
    assert claim["run"]["status"] == "running"
    assert claim["run"]["progress"] == {"docName": "支付 PRD", "verLabel": "v1.0.0"}, "合并 progress 并清掉 handoffPending"
    assert claim["run"]["startedAt"] >= page["run"]["startedAt"], "认领刷新租期起点"
    assert claim["run"]["updatedAt"] >= page["run"]["updatedAt"]

    # 并发第二个 acquire：标记已清 → busy，行原样保留（不续租、不覆盖）
    second = store.acquire_page_run(
        "t-1", "p-1", "u-1",
        kind="split_job",
        run_key="doc-1:ver-1:all",
        progress={"docName": "另一个页面"},
        adopt_handoff=True,
    )
    assert second["created"] is False and second["busy"] is True
    assert second["run"]["id"] == page["run"]["id"]
    assert second["run"]["progress"] == {"docName": "支付 PRD", "verLabel": "v1.0.0"}, "busy 一方不覆盖认领后的进度"
    assert second["run"]["updatedAt"] == claim["run"]["updatedAt"], "busy 一方不续租对方的行"

    # 没有标记的普通存活行：即使 adopt_handoff=True 也照旧 busy
    other = store.acquire_page_run(
        "t-1", "p-1", "u-2",
        kind="split_job",
        run_key="doc-2:ver-1:all",
        progress={"docName": "普通占位"},
    )
    assert other["created"] is True and other["busy"] is False
    plain_busy = store.acquire_page_run(
        "t-1", "p-1", "u-2",
        kind="split_job",
        run_key="doc-2:ver-1:all",
        progress={"docName": "后来者"},
        adopt_handoff=True,
    )
    assert plain_busy["created"] is False and plain_busy["busy"] is True
    assert plain_busy["run"]["progress"] == {"docName": "普通占位"}, "无标记存活行的 busy 语义一字不动"


def test_worker_page_run_save_adopt_handoff_claims_placeholder(tmp_path: Path) -> None:
    """worker ai/page-run-save：adoptHandoff=true 透传认领页面转交占位；缺省 False 维持 busy。"""

    _parser, _diff_engine, _ai_prompts, store_mod = _load_plugin_modules()
    worker_mod = _load_worker_module()
    store = store_mod.RequirementsStore(tmp_path / "acquire-adopt-worker.db")
    rt = worker_mod.RequirementsRuntime(store)
    host = {"tenantId": "t-1", "projectId": "p-1", "userId": "u-1", "userDisplayName": "QA"}

    # 页面转交占位（handoffPending）
    rt.handle_invoke(
        "ai/page-run-save",
        {
            "_host": host,
            "kind": "split_job",
            "runKey": "doc-1:ver-1:all",
            "progress": {"docName": "支付 PRD", "handoffPending": True},
            "acquire": True,
        },
    )
    # 工具首触漏带 adoptHandoff：缺省 False，照旧 busy（透传缺省语义不变）
    busy = rt.handle_invoke(
        "ai/page-run-save",
        {"_host": host, "kind": "split_job", "runKey": "doc-1:ver-1:all", "progress": {"docName": "支付 PRD"}, "acquire": True},
    )
    assert busy["ok"] is True and busy["busy"] is True and busy["created"] is False
    # adoptHandoff=true：原子认领成功、标记被清
    claimed = rt.handle_invoke(
        "ai/page-run-save",
        {
            "_host": host,
            "kind": "split_job",
            "runKey": "doc-1:ver-1:all",
            "progress": {"docName": "支付 PRD"},
            "acquire": True,
            "adoptHandoff": True,
        },
    )
    assert claimed["ok"] is True and claimed["created"] is True and claimed["busy"] is False
    assert claimed["run"]["status"] == "running"
    assert "handoffPending" not in (claimed["run"]["progress"] or {})
    # 认领后同款调用回到 busy：双开保护不降级
    again = rt.handle_invoke(
        "ai/page-run-save",
        {
            "_host": host,
            "kind": "split_job",
            "runKey": "doc-1:ver-1:all",
            "progress": {"docName": "支付 PRD"},
            "acquire": True,
            "adoptHandoff": True,
        },
    )
    assert again["busy"] is True and again["created"] is False
    assert again["run"]["progress"] == claimed["run"]["progress"], "busy 一方不覆盖认领后的进度"


def test_split_handoff_placeholder_marks_handoff_pending() -> None:
    """页面占位 progress 带 handoffPending、工具首触带 adoptHandoff：两端接线钉死（防再断）。"""

    # 页面侧已 React 化：转交收口在 SplitHandoffDialog.tsx 的 handoff()（占位 acquire 带 handoffPending）
    handoff_tsx = (REQ_PLUGIN_DIR / "frontend" / "src" / "pages" / "requirements" / "components" / "SplitHandoffDialog.tsx").read_text(encoding="utf-8")
    acquire_src = handoff_tsx[
        handoff_tsx.index("const saved = await api.savePageRun({") : handoff_tsx.index("if (saved &&")
    ]
    assert "handoffPending: true" in acquire_src, "页面占位必须带 handoffPending 标记"
    assert "acquire: true" in acquire_src, "占位必须用服务端原子 acquire 收口竞态"

    tools_src = (REPO_ROOT / "packages" / "ai" / "src" / "wharttest_ai" / "requirement_tools.py").read_text(
        encoding="utf-8"
    )
    assert 'first_touch_busy = await _split_lock_touch(acquire=True, adopt_handoff=True)' in tools_src
    assert '"adoptHandoff": bool(adopt_handoff)' in tools_src, "工具侧把 adoptHandoff 透传给 ai/page-run-save"
    assert 'row_progress.get("handoffPending")' in tools_src, "首触前预检查对转交占位跳过拒绝"
    worker_src = (REQ_BACKEND_DIR / "worker.py").read_text(encoding="utf-8")
    assert 'adopt_handoff=payload.get("adoptHandoff") is True' in worker_src


def test_split_handoff_badge_and_progress_merge(tmp_path: Path) -> None:
    """t-990 切片1：拆解占位 progress 合并语义 + handoffId 回写 + 「AI 拆解中」徽标接线。

    store 的 save/acquire UPDATE 分支改为合并——工具续租 {docName} 不冲掉占位上的
    handoffPending / verLabel / handoffId；页面 openChat 成功后回写 handoffId；徽标按
    handoffId 经 host.openChatSession 回宿主对话，无 handoffId 不可点（树上降级为静态徽标）。
    """

    _parser, _diff_engine, _ai_prompts, store_mod = _load_plugin_modules()
    store = store_mod.RequirementsStore(tmp_path / "handoff-merge.db")

    # 页面占位：acquire 同时带 handoffPending 标记与 handoffId 映射（两个键都在 progress 里）
    page = store.acquire_page_run(
        "t-1", "p-1", "u-1",
        kind="split_job",
        run_key="doc-1:ver-1:all",
        progress={"docName": "支付 PRD", "verLabel": "v1.0.0", "handoffPending": True, "handoffId": "handoff-1"},
    )
    assert page["created"] is True and page["busy"] is False
    assert page["run"]["progress"] == {
        "docName": "支付 PRD",
        "verLabel": "v1.0.0",
        "handoffPending": True,
        "handoffId": "handoff-1",
    }
    # 工具续租只带 {docName}：合并语义下 handoffPending / verLabel / handoffId 原样保留
    renewed = store.save_page_run(
        "t-1", "p-1", "u-1", kind="split_job", run_key="doc-1:ver-1:all", progress={"docName": "支付 PRD"}
    )
    assert renewed["progress"] == page["run"]["progress"], "整列覆盖会让 handoffId / handoffPending 丢失"
    # progress=None 的续租视作空增量：既有 progress 不被清掉
    kept = store.save_page_run("t-1", "p-1", "u-1", kind="split_job", run_key="doc-1:ver-1:all")
    assert kept["progress"] == renewed["progress"]
    # 工具认领清掉 handoffPending 后，handoffId 留在场字段里（徽标仍可点）
    claimed = store.acquire_page_run(
        "t-1", "p-1", "u-1",
        kind="split_job",
        run_key="doc-1:ver-1:all",
        progress={"docName": "支付 PRD"},
        adopt_handoff=True,
    )
    assert claimed["busy"] is False
    assert "handoffPending" not in (claimed["run"]["progress"] or {})
    assert claimed["run"]["progress"]["handoffId"] == "handoff-1"

    # 页面 / 桥 / 清单接线（源码级）：
    front_dir = REQ_PLUGIN_DIR / "frontend"
    ui_dir = front_dir / "src"
    # 页面侧已 React 化：转交与 handoffId 回写在 SplitHandoffDialog.tsx，徽标在 ReqTree.tsx，
    # 徽标点击回宿主对话在 RequirementsWorkbench.tsx 的 openSplitChat。
    handoff_tsx = (ui_dir / "pages" / "requirements" / "components" / "SplitHandoffDialog.tsx").read_text(encoding="utf-8")
    tree_tsx = (ui_dir / "pages" / "requirements" / "components" / "requirements" / "ReqTree.tsx").read_text(encoding="utf-8")
    workbench_tsx = (ui_dir / "pages" / "requirements" / "components" / "RequirementsWorkbench.tsx").read_text(encoding="utf-8")
    bridge_js = (front_dir / "public" / "bridge.js").read_text(encoding="utf-8")
    i18n_js = (ui_dir / "i18n" / "copies.js").read_text(encoding="utf-8")
    manifest_text = (REQ_PLUGIN_DIR / "wharttest.plugin.yaml").read_text(encoding="utf-8")
    handoff_src = handoff_tsx[handoff_tsx.index("opened = await openChat(") : handoff_tsx.index("onClose();")]
    assert "opened = await openChat(prompt, true, {" in handoff_src
    assert "wharttest__requirement_generate" in handoff_src, "转交声明任务工具白名单"
    assert "?.handoffId || ''" in handoff_src, "openChat 结果里的 handoffId 要回写"
    assert "api.savePageRun({" in handoff_src, "回写走 page-run 合并语义的普通 save"
    assert "handoffId," in handoff_src
    # 徽标接线：树上可点徽标走 onOpenSplitChat，点击统一走 openSplitChatSession
    assert "onOpenSplitChat(doc.id)" in tree_tsx
    assert "await openChatSession(handoffId);" in workbench_tsx
    # 树上：无 handoffId 用不可点的静态徽标 + 降级文案
    assert "req-tree-icon-btn" in tree_tsx
    assert "splitHandoffOpenChatTitle" in tree_tsx and "splitHandoffNotFromPage" in tree_tsx
    assert "splitHandoffOpenChatTitle" in i18n_js and "splitHandoffNotFromPage" in i18n_js
    assert "该拆解不是从页面转交发起，无法定位对应对话" in i18n_js
    assert "Open the linked split conversation" in i18n_js
    # 桥方法与清单白名单成对出现
    assert "rpc('host.openChatSession', { handoffId }, timeoutMs)" in bridge_js
    assert "host.openChatSession" in manifest_text


# ---------- t-1112：「AI 拆解中」残留清理（孤儿自愈 / 启动恢复扫描 / 终止路径清状态） ----------


def _age_split_run_row(store: Any, run_key: str, *, age_seconds: int) -> None:
    """把一条 page-run 行的 updated_at 直接改老（模拟工具收尾失败 / 进程死亡留下的残行）。

    与上方既有的 ``_age_page_run_row``（db_path + 固定时间戳）职责相同、签名不同：
    这里按秒龄改老，避免覆盖既有名字导致既有用例解析到错误签名。
    """

    aged = (datetime.now(UTC) - timedelta(seconds=age_seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")
    with sqlite3.connect(store.db_path) as conn:
        conn.execute("UPDATE ai_page_runs SET updated_at = ? WHERE run_key = ?", (aged, run_key))


def _corrupt_page_run_row(store: Any, run_key: str) -> None:
    """把一条 page-run 行的 updated_at 改成坏值（判活一律按不存活处理）。"""

    with sqlite3.connect(store.db_path) as conn:
        conn.execute("UPDATE ai_page_runs SET updated_at = 'not-a-timestamp' WHERE run_key = ?", (run_key,))


def _split_tool_env(tmp_path: Path, name: str) -> dict[str, Any]:
    """真实 worker + 真实 store + 两模块 markdown 文档；invoke_action 假体直接走 worker 真分发。

    拆解工具的占位续租 / 释放（ai/page-run-save / -delete）因此打在真库上：终止路径
    （成功 / 失败 / 被取消）清状态的断言覆盖的是「页面转交与对话直发」同一条真实链路。
    """

    _parser, _diff, _ai, store_mod = _load_plugin_modules()
    worker_mod = _load_worker_module()
    store = store_mod.RequirementsStore(tmp_path / name)
    rt = worker_mod.RequirementsRuntime(store)
    host = {"tenantId": "t-1", "projectId": "p-1", "userId": "u-1", "userDisplayName": "QA"}
    md = (
        "# 修订记录\n2026-01-01 初稿\n\n"
        "# 用户注册\n支持手机号和短信验证码注册，注册成功后发送欢迎邮件。\n\n"
        "# 运维监控\n提供主机 CPU / 内存 / 磁盘阈值告警与巡检报告。\n"
    ).encode()
    imp = rt.handle_invoke(
        "documents/import",
        {
            "_host": host,
            "filename": "spec-t1112.md",
            "fileBase64": base64.b64encode(md).decode("ascii"),
            "autoSplitModules": True,
            "autoSplitRequirements": False,
            "selectedModules": [{"moduleIndex": 1}, {"moduleIndex": 2}],
        },
    )
    assert imp["ok"] is True
    doc_id = str(imp["document"]["id"])
    mods = rt.handle_invoke("documents/get", {"_host": host, "id": doc_id})["document"]["modules"]
    assert len(mods) >= 2

    calls: list[str] = []

    async def fake_invoke_action(
        _deps: Any, _plugin: str, action: str, payload: dict[str, Any], **_kw: Any
    ) -> dict[str, Any]:
        calls.append(action)
        return rt.handle_invoke(action, {**payload, "_host": host})

    return {
        "store_mod": store_mod,
        "store": store,
        "rt": rt,
        "host": host,
        "doc_id": doc_id,
        "mods": mods,
        "fake_invoke_action": fake_invoke_action,
        "calls": calls,
    }


def _split_model_payload(mods: list[dict[str, Any]]) -> str:
    """与真实模块名对齐的全量模型输出：每批 parse 按范围过滤后各自命中本批模块。"""

    return json.dumps(
        {
            "modules": [
                {
                    "name": str(m["name"]),
                    "description": str(m.get("description") or m["name"]),
                    "confidence": 90,
                    "requirements": [
                        {
                            "title": f"{m['name']}需求点",
                            "description": "支持相关能力。",
                            "priority": "P1",
                            "acceptanceCriteria": ["验收通过"],
                            "changeType": "added",
                        }
                    ],
                }
                for m in mods
            ]
        },
        ensure_ascii=False,
    )


def _run_split(tool_env: dict[str, Any]) -> Any:
    return _load_worktree_requirement_tools()


def _split_kwargs(tool_env: dict[str, Any]) -> dict[str, Any]:
    return {
        "tenant_id": "t-1",
        "project_id": "p-1",
        "document_id": tool_env["doc_id"],
        "version_id": "",
        "module_ids": [],
        "language": "zh",
    }


def test_list_page_runs_sweeps_orphan_split_placeholder(tmp_path: Path) -> None:
    """t-1112 孤儿自愈：超租期 / 坏时间戳的 split_job 行在读取时就地删除。

    进行中的行（租期内）绝不被误清；其它类型的在途行（评审恢复展示）不受影响。
    """

    _parser, _diff, _ai, store_mod = _load_plugin_modules()
    store = store_mod.RequirementsStore(tmp_path / "t1112-sweep")

    live = store.acquire_page_run(
        "t-1", "p-1", "u-1", kind="split_job", run_key="doc-1:v-1:all", progress={"docName": "进行中"}
    )
    assert live["created"] is True and live["busy"] is False
    orphan = store.acquire_page_run(
        "t-1", "p-1", "u-1", kind="split_job", run_key="doc-2:v-1:all", progress={"docName": "残行"}
    )
    assert orphan["created"] is True
    review = store.save_page_run("t-1", "p-1", "u-1", kind="doc_review", run_key="doc-2", progress={})
    assert review["status"] == "running"

    _age_split_run_row(store, "doc-2:v-1:all", age_seconds=999)
    runs = store.list_page_runs("t-1", "p-1", "u-1", kind="split_job")
    assert [r["runKey"] for r in runs] == ["doc-1:v-1:all"], "超租期残行必须从读取结果里消失"
    with sqlite3.connect(store.db_path) as conn:
        left = conn.execute(
            "SELECT COUNT(*) FROM ai_page_runs WHERE run_key = 'doc-2:v-1:all'"
        ).fetchone()[0]
    assert left == 0, "残行必须就地删除，而不是只在响应里过滤"

    # 坏时间戳行按不存活处理，同样清掉；读取方本就不会判它存活，清理只改变残骸存留。
    store.acquire_page_run(
        "t-1", "p-1", "u-1", kind="split_job", run_key="doc-3:v-1:all", progress={}
    )
    _corrupt_page_run_row(store, "doc-3:v-1:all")
    assert [r["runKey"] for r in store.list_page_runs("t-1", "p-1", "u-1", kind="split_job")] == [
        "doc-1:v-1:all"
    ]

    # fail-safe：租期内的进行中行绝不被误清；其它类型（评审恢复）不扫。
    assert [r["runKey"] for r in store.list_page_runs("t-1", "p-1", "u-1", kind="split_job")] == [
        "doc-1:v-1:all"
    ]
    assert [r["runKey"] for r in store.list_page_runs("t-1", "p-1", "u-1", kind="doc_review")] == [
        "doc-2"
    ]


def test_stale_split_placeholder_unlocks_new_split(tmp_path: Path) -> None:
    """t-1112 自愈解锁：卡死文档的下一次发起按「无任务」处理，占位可重建（busy=False）。"""

    _parser, _diff, _ai, store_mod = _load_plugin_modules()
    store = store_mod.RequirementsStore(tmp_path / "t1112-unlock")
    store.acquire_page_run(
        "t-1", "p-1", "u-1", kind="split_job", run_key="doc-1:v-1:all", progress={"docName": "卡住"}
    )
    _age_split_run_row(store, "doc-1:v-1:all", age_seconds=999)

    # 转交弹窗预检路径：先读（触发自愈清扫）再发起
    assert store.list_page_runs("t-1", "p-1", "u-1", kind="split_job") == []
    again = store.acquire_page_run(
        "t-1", "p-1", "u-1", kind="split_job", run_key="doc-1:v-1:all", progress={"docName": "重新发起"}
    )
    assert again["busy"] is False and again["created"] is True, "清扫后必须能立即重新占位"

    # 对话工具路径：不先 list、直接对超租期行 acquire，同样接管（既有孤儿接管语义不回退）
    store.acquire_page_run(
        "t-1", "p-1", "u-1", kind="split_job", run_key="doc-1:v-1:all", progress={"docName": "卡住2"}
    )
    _age_split_run_row(store, "doc-1:v-1:all", age_seconds=999)
    direct = store.acquire_page_run(
        "t-1", "p-1", "u-1", kind="split_job", run_key="doc-1:v-1:all", progress={"docName": "工具发起"}
    )
    assert direct["busy"] is False and direct["created"] is True


def test_store_boot_sweep_clears_split_placeholders_only(tmp_path: Path) -> None:
    """t-1112 启动恢复扫描：worker 进程刚启动时库里不可能有存活拆解——split_job 占位全清。

    其它类型（评审 / 对照的恢复展示行）原样保留：只清本修复负责的拆解占位。
    """

    _parser, _diff, _ai, store_mod = _load_plugin_modules()
    db_dir = tmp_path / "t1112-boot"
    store = store_mod.RequirementsStore(db_dir)
    store.acquire_page_run(
        "t-1", "p-1", "u-1", kind="split_job", run_key="doc-1:v-1:all", progress={"docName": "重启前残行"}
    )
    store.save_page_run("t-1", "p-1", "u-1", kind="doc_review", run_key="doc-1", progress={})

    restarted = store_mod.RequirementsStore(db_dir)
    assert restarted.list_page_runs("t-1", "p-1", "u-1", kind="split_job") == [], (
        "启动恢复扫描必须清掉上一进程的拆解占位残行"
    )
    assert [r["runKey"] for r in restarted.list_page_runs("t-1", "p-1", "u-1", kind="doc_review")] == [
        "doc-1"
    ], "非 split_job 的在途行不得误清"


def test_split_tool_success_clears_placeholder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """t-1112 正常完成路径不回归：拆解成功落库后占位删行，文档不留「AI 拆解中」。"""

    env = _split_tool_env(tmp_path, "t1112-ok")
    rt_mod = _load_worktree_requirement_tools()
    payload = _split_model_payload(env["mods"])

    async def ok_model(*_a: Any, **_k: Any) -> tuple[str, str]:
        return payload, "fake-model"

    monkeypatch.setattr(rt_mod, "invoke_action", env["fake_invoke_action"])
    monkeypatch.setattr(rt_mod, "run_one_shot", ok_model)
    result = asyncio.run(rt_mod._split_existing_document(SimpleNamespace(), **_split_kwargs(env)))
    assert result["ok"] is True
    assert int(result.get("createdRequirementCount") or 0) >= 1, "成功路径必须真实落库"
    assert env["calls"].count("ai/page-run-save") >= 1, "发起即原子占位"
    assert "ai/page-run-delete" in env["calls"], "收尾必须删占位"
    assert env["store"].list_page_runs("t-1", "p-1", "u-1", kind="split_job") == [], (
        "完成后文档不得残留「AI 拆解中」占位"
    )


def test_split_tool_failure_clears_placeholder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """t-1112 失败路径：批次模型失败中止拆解，占位必须被清掉（文档立即解锁）。"""

    env = _split_tool_env(tmp_path, "t1112-fail")
    rt_mod = _load_worktree_requirement_tools()

    async def failing_model(*_a: Any, **_k: Any) -> tuple[str, str]:
        raise rt_mod.DomainActionError("model_unavailable", "模型不可用")

    monkeypatch.setattr(rt_mod, "invoke_action", env["fake_invoke_action"])
    monkeypatch.setattr(rt_mod, "run_one_shot", failing_model)
    with pytest.raises(rt_mod.DomainActionError):
        asyncio.run(rt_mod._split_existing_document(SimpleNamespace(), **_split_kwargs(env)))
    assert env["calls"].count("ai/page-run-save") >= 1, "失败前确曾占位（先占位后失败才构成残留风险）"
    assert env["store"].list_page_runs("t-1", "p-1", "u-1", kind="split_job") == [], (
        "失败收尾必须清掉「AI 拆解中」占位"
    )


def test_split_tool_user_stop_clears_placeholder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """t-1112 用户停止路径：对话「停止」（回合取消）打断拆解，占位必须被清掉。

    复刻 ChatTurnHub.stop 的取消传播：工具在模型调用途中被 cancel，收尾 finally 释放占位。
    """

    env = _split_tool_env(tmp_path, "t1112-stop")
    rt_mod = _load_worktree_requirement_tools()
    in_model = asyncio.Event()

    async def hanging_model(*_a: Any, **_k: Any) -> tuple[str, str]:
        in_model.set()
        await asyncio.Event().wait()  # 一直挂起，直到被取消
        raise AssertionError("unreachable")  # pragma: no cover

    async def scenario() -> None:
        task = asyncio.create_task(rt_mod._split_existing_document(SimpleNamespace(), **_split_kwargs(env)))
        await asyncio.wait_for(in_model.wait(), 5)
        task.cancel()  # 等价 POST /chat/sessions/{id}/stop 的取消传播
        with pytest.raises(asyncio.CancelledError):
            await task
        assert env["store"].list_page_runs("t-1", "p-1", "u-1", kind="split_job") == [], (
            "停止后收尾 finally 必须清掉「AI 拆解中」占位"
        )

    monkeypatch.setattr(rt_mod, "invoke_action", env["fake_invoke_action"])
    monkeypatch.setattr(rt_mod, "run_one_shot", hanging_model)
    asyncio.run(scenario())


def _load_worktree_requirement_tools():
    """按工作树文件路径加载 requirement_tools 子模块。

    可编辑安装的 ``wharttest_ai`` 指向主仓检出，直接 import 拿不到本工作树的修改；
    这里像加载插件 worker 一样按文件路径显式加载（相对导入经包上下文解析）。
    """

    mod_name = "wharttest_ai._requirement_tools_worktree"
    cached = sys.modules.get(mod_name)
    if cached is not None:
        return cached
    src_dir = REPO_ROOT / "packages" / "ai" / "src"
    sys.path.insert(0, str(src_dir))
    try:
        # 名字落在 wharttest_ai 命名空间下：spec.parent 自动为包名，相对导入按包上下文解析
        spec = importlib.util.spec_from_file_location(
            mod_name,
            REPO_ROOT / "packages" / "ai" / "src" / "wharttest_ai" / "requirement_tools.py",
        )
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        sys.modules[mod_name] = mod
        spec.loader.exec_module(mod)
        return mod
    finally:
        if str(src_dir) in sys.path:
            sys.path.remove(str(src_dir))


def test_requirement_tools_split_guard_helpers_match_page_lease_semantics() -> None:
    """对话侧并发占位的钥匙与租期判定：与页面 splitRunKey / 150 秒租期同口径（WHTEST-1385）。"""

    rt_mod = _load_worktree_requirement_tools()
    _page_run_is_live = rt_mod._page_run_is_live
    _page_run_updated_at_ms = rt_mod._page_run_updated_at_ms
    _split_run_key = rt_mod._split_run_key

    assert _split_run_key("doc-1", "ver-1", []) == "doc-1:ver-1:all"
    assert _split_run_key("doc-1", "ver-1", ["m3", "m1", "m3"]) == "doc-1:ver-1:m1,m3"

    iso = "2026-12-12T01:00:00Z"
    updated_ms = _page_run_updated_at_ms({"updatedAt": iso})
    assert updated_ms > 0
    # 秒级 / 毫秒级数字同样能读
    assert _page_run_updated_at_ms({"updatedAt": updated_ms / 1000}) == updated_ms
    assert _page_run_updated_at_ms({"updatedAt": updated_ms}) == updated_ms

    within = updated_ms + 100 * 1000  # 租期（150 秒）内
    assert _page_run_is_live({"status": "running", "updatedAt": iso}, within) is True
    past = updated_ms + 151 * 1000  # 超租期 = 孤儿行
    assert _page_run_is_live({"status": "running", "updatedAt": iso}, past) is False
    assert _page_run_is_live({"status": "done", "updatedAt": iso}, within) is False
    assert _page_run_is_live({"status": "running", "updatedAt": ""}, within) is False
    # nowMs 缺省时回落本机时钟：刚更新的行判 live，两小时前的判过期
    assert _page_run_is_live({"status": "running", "updatedAt": iso}, 0) is False


def test_requirement_generate_lists_documents_without_version_filter() -> None:
    """WHTEST-1366：_generate 的 documents/list 不再带 projectVersionId——

    《AI 生成需求》按名称全版本查找命中即复用；带版本过滤会在用户切换项目版本后
    找不到既有文档，再 import 就撞文档名唯一约束。
    """

    source = (REPO_ROOT / "packages" / "ai" / "src" / "wharttest_ai" / "requirement_tools.py").read_text(
        encoding="utf-8"
    )
    generate_start = source.index("async def _generate(")
    generate_src = source[generate_start:source.index("async def _view(", generate_start)]
    listed_call = generate_src[generate_src.index('"documents/list"') :]
    payload_slice = listed_call[listed_call.index("{") : listed_call.index("}", listed_call.index("{")) + 1]
    assert "projectVersionId" not in payload_slice, (
        "documents/list in requirement_generate must not filter by projectVersionId (WHTEST-1366)"
    )
    # WHTEST-1403：单次工具调用批数护栏回来了（12 批），超出部分在 warnings 如实说明续跑方式
    assert "_MAX_SPLIT_BATCHES = 12" in source


def test_requirement_generate_split_batches_capped_with_truncation_warning(monkeypatch: pytest.MonkeyPatch) -> None:
    """WHTEST-1403：requirement_generate 单次调用批数护栏（12 批）。

    13 个模块的分批计划只跑前 12 批（每批各一次 prepare / 模型 / parse），第 13 个模块
    不发起任何模型调用；结果 warnings 如实说明截断、剩余模块与续跑方式。
    """

    rt_mod = _load_worktree_requirement_tools()

    calls = {"prepare": 0, "parse": 0}
    ran_modules: list[str] = []
    plan = [{"moduleId": f"m-{i}", "name": f"模块{i}"} for i in range(13)]
    name_by_id = {b["moduleId"]: b["name"] for b in plan}

    async def fake_invoke_action(_deps: Any, _plugin: str, action: str, payload: dict[str, Any], **_kw: Any) -> dict[str, Any]:
        assert action == "ai/prepare-split"
        if "parseRawText" in payload:
            calls["parse"] += 1
            return {
                "ok": True,
                "candidates": [
                    {
                        "name": payload["moduleId"],
                        "confidence": 90,
                        "requirements": [
                            {
                                "title": f"{payload['moduleId']} 需求",
                                "description": "d",
                                "priority": "P1",
                                "acceptanceCriteria": ["a"],
                                "changeType": "added",
                            }
                        ],
                    }
                ],
            }
        calls["prepare"] += 1
        ran_modules.append(payload["moduleId"])
        return {
            "ok": True,
            "targetModules": [name_by_id[payload["moduleId"]]],
            "systemPrompt": "s",
            "prompt": "p",
            "versionId": "v-1",
            "mode": "full",
        }

    async def fake_run_one_shot(_deps: Any, **_kw: Any) -> tuple[str, str]:
        return "{}", "fake-model"

    monkeypatch.setattr(rt_mod, "invoke_action", fake_invoke_action)
    monkeypatch.setattr(rt_mod, "run_one_shot", fake_run_one_shot)

    outcome = asyncio.run(
        rt_mod._run_split_batches(
            SimpleNamespace(),
            tenant_id="t-1",
            project_id="p-1",
            doc_id="doc-1",
            prep={},
            plan=plan,
            language="zh",
        )
    )

    assert ran_modules == [f"m-{i}" for i in range(12)], "只跑前 12 批"
    assert calls["prepare"] == 12 and calls["parse"] == 12
    assert len(outcome.candidates) == 12
    assert len(outcome.warnings) == 1
    assert "最多拆 12 个模块" in outcome.warnings[0]
    assert "模块12" in outcome.warnings[0], "warnings 点名未拆的剩余模块"
    assert "续跑" in outcome.warnings[0]
    assert outcome.removed_suggestions == []


def test_requirement_generate_split_batches_no_warning_under_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    """护栏只挡超限计划：12 个模块以内滚动全量跑完、无截断告警（WHTEST-1378 口径保留）。"""

    rt_mod = _load_worktree_requirement_tools()

    plan = [{"moduleId": f"m-{i}", "name": f"模块{i}"} for i in range(12)]
    name_by_id = {b["moduleId"]: b["name"] for b in plan}

    async def fake_invoke_action(_deps: Any, _plugin: str, action: str, payload: dict[str, Any], **_kw: Any) -> dict[str, Any]:
        assert action == "ai/prepare-split"
        if "parseRawText" in payload:
            return {"ok": True, "candidates": []}
        return {
            "ok": True,
            "targetModules": [name_by_id[payload["moduleId"]]],
            "systemPrompt": "s",
            "prompt": "p",
            "versionId": "v-1",
            "mode": "full",
        }

    async def fake_run_one_shot(_deps: Any, **_kw: Any) -> tuple[str, str]:
        return "{}", "fake-model"

    monkeypatch.setattr(rt_mod, "invoke_action", fake_invoke_action)
    monkeypatch.setattr(rt_mod, "run_one_shot", fake_run_one_shot)
    outcome = asyncio.run(
        rt_mod._run_split_batches(
            SimpleNamespace(),
            tenant_id="t-1",
            project_id="p-1",
            doc_id="doc-1",
            prep={},
            plan=plan,
            language="zh",
        )
    )
    assert outcome.warnings == [f"第 {i}/12 批（模块「模块{i - 1}」）没有拆出需求候选。" for i in range(1, 13)]



def _import_doc_with_empty_module(tmp_path: Path, name: str) -> tuple[Any, Any, dict[str, str], list[dict[str, Any]]]:
    """两模块文档：模块 1 有正文、模块 2 只有标题没有正文（WHTEST-1347 场景）。"""

    _parser, _diff, _ai, store_mod = _load_plugin_modules()
    worker_mod = _load_worker_module()
    store = store_mod.RequirementsStore(tmp_path / name)
    rt = worker_mod.RequirementsRuntime(store)
    host = {"tenantId": "t-1", "projectId": "p-1", "userId": "u-1", "userDisplayName": "QA"}
    md = (
        "# 修订记录\n"
        "2026-01-01 初稿\n\n"
        "# 用户注册\n"
        "支持手机号和短信验证码注册，注册成功后发送欢迎邮件。\n\n"
        "# 运维监控\n"
    ).encode()
    imp = rt.handle_invoke(
        "documents/import",
        {
            "_host": host,
            "filename": "spec-empty.md",
            "fileBase64": base64.b64encode(md).decode("ascii"),
            "autoSplitModules": True,
            "autoSplitRequirements": False,
            "selectedModules": [{"moduleIndex": 1}, {"moduleIndex": 2}],
        },
    )
    assert imp["ok"] is True
    doc_id = str(imp["document"]["id"])
    mods = rt.handle_invoke("documents/get", {"_host": host, "id": doc_id})["document"]["modules"]
    return rt, host, {"docId": doc_id}, mods


def test_prepare_split_empty_module_section_does_not_leak_full_text(tmp_path: Path) -> None:
    """WHTEST-1347：模块章节定位失败 / 正文为空时不再回退整份文档。

    整份正文 + 单模块目标会让模型把别的模块内容拆进本模块（实际该模块无需求点却拆出了需求点）。
    提示词必须如实声明该模块没有可拆解的章节正文，且不得携带其它模块的正文。
    """

    rt, host, ids, mods = _import_doc_with_empty_module(tmp_path, "w1347-empty")
    empty_mod = next(m for m in mods if m["name"] == "运维监控")
    full_mod = next(m for m in mods if m["name"] == "用户注册")

    prep_empty = rt.handle_invoke(
        "ai/prepare-split",
        {"_host": host, "documentId": ids["docId"], "moduleId": empty_mod["id"], "language": "zh"},
    )
    assert prep_empty["ok"] is True
    assert prep_empty["targetModules"] == ["运维监控"]
    assert "没有可拆解的章节正文" in prep_empty["prompt"], "空章节必须在提示词里如实声明"
    assert "手机号和短信验证码" not in prep_empty["prompt"], "不得携带其它模块正文（范围泄漏）"

    prep_full = rt.handle_invoke(
        "ai/prepare-split",
        {"_host": host, "documentId": ids["docId"], "moduleId": full_mod["id"], "language": "zh"},
    )
    assert "手机号和短信验证码" in prep_full["prompt"], "正常章节定位不受影响"
    assert "requirements 必须是空数组" in prep_full["systemPrompt"], "禁编造防线与正常批次共存"


def test_prepare_split_parse_filters_candidates_to_scoped_module(tmp_path: Path) -> None:
    """WHTEST-1347：模块批次的 parse 范围校验——混进其它模块名的候选一律丢弃。"""

    rt, host, ids, mods = _import_doc_with_empty_module(tmp_path, "w1347-parse")
    full_mod = next(m for m in mods if m["name"] == "用户注册")

    raw = json.dumps(
        {
            "modules": [
                {
                    "name": "用户注册",
                    "description": "注册能力",
                    "confidence": 90,
                    "requirements": [
                        {
                            "title": "手机号注册",
                            "description": "支持手机号注册",
                            "priority": "P1",
                            "acceptanceCriteria": ["可发送验证码"],
                        }
                    ],
                },
                {
                    "name": "混进来的模块",
                    "description": "模型借壳输出的其它模块",
                    "confidence": 90,
                    "requirements": [
                        {"title": "不该存在", "description": "x", "priority": "P1", "acceptanceCriteria": []}
                    ],
                },
            ]
        },
        ensure_ascii=False,
    )
    parsed = rt.handle_invoke(
        "ai/prepare-split",
        {
            "_host": host,
            "documentId": ids["docId"],
            "moduleId": full_mod["id"],
            "parseRawText": raw,
            "language": "zh",
        },
    )
    assert parsed["ok"] is True
    assert [c["name"] for c in parsed["candidates"]] == ["用户注册"], "范围外候选必须被 parse 丢弃"

    # 不带 moduleId 的整份解析不受影响：两个模块候选都保留
    parsed_all = rt.handle_invoke(
        "ai/prepare-split", {"_host": host, "documentId": ids["docId"], "parseRawText": raw, "language": "zh"}
    )
    assert [c["name"] for c in parsed_all["candidates"]] == ["用户注册", "混进来的模块"]



def test_module_update_and_delete_roundtrip(tmp_path: Path) -> None:
    """WHTEST-1345：模块行编辑 / 删除整链——store 改名冲突与删除解除归属、worker 动作、UI 入口。"""

    _parser, _diff, _ai, store_mod = _load_plugin_modules()
    worker_mod = _load_worker_module()
    store = store_mod.RequirementsStore(tmp_path / "w1345-modules.db")
    rt = worker_mod.RequirementsRuntime(store)
    host = {"tenantId": "t-1", "projectId": "p-1", "userId": "u-1", "userDisplayName": "QA"}
    md = (
        "# 修订记录\n2026-01-01 初稿\n\n"
        "# 用户注册\n支持手机号和短信验证码注册。\n\n"
        "# 用户登录\n支持账号密码与 SSO 单点登录。\n"
    ).encode()
    imp = rt.handle_invoke(
        "documents/import",
        {
            "_host": host,
            "filename": "spec-1345.md",
            "fileBase64": base64.b64encode(md).decode("ascii"),
            "autoSplitModules": True,
            "autoSplitRequirements": False,
            "selectedModules": [{"moduleIndex": 1}, {"moduleIndex": 2}],
        },
    )
    doc_id = str(imp["document"]["id"])
    mods = rt.handle_invoke("documents/get", {"_host": host, "id": doc_id})["document"]["modules"]
    login_mod = next(m for m in mods if m["name"] == "用户登录")

    # --- update：改名 + 描述 ---
    upd = rt.handle_invoke(
        "modules/update",
        {"_host": host, "id": login_mod["id"], "name": "登录与鉴权", "description": "账号登录相关"},
    )
    assert upd["ok"] is True and upd["module"]["name"] == "登录与鉴权"
    # --- update：同名冲突可读报错 ---
    # 同名目标必须真实存在（存在性先于冲突判定），这里只消费查找副作用。
    next(m for m in mods if m["name"] == "用户注册")
    with pytest.raises(store_mod.StoreError) as conflict:
        store.update_module("t-1", "p-1", login_mod["id"], name="用户注册")
    assert conflict.value.code == "module_name_conflict"
    # --- update：空名 / 未知模块 / 无字段 ---
    with pytest.raises(store_mod.StoreError) as empty_name:
        store.update_module("t-1", "p-1", login_mod["id"], name="  ")
    assert empty_name.value.code == "invalid_module_name"
    with pytest.raises(store_mod.StoreError) as missing:
        store.update_module("t-1", "p-1", "mod-none", name="X")
    assert missing.value.code == "module_not_found"
    with pytest.raises(store_mod.StoreError) as noop:
        store.update_module("t-1", "p-1", login_mod["id"])
    assert noop.value.code == "invalid_request"

    # --- delete：需求解除归属但需求本身保留（FK ON DELETE SET NULL） ---
    req = rt.handle_invoke(
        "requirements/create",
        {"_host": host, "documentId": doc_id, "moduleId": login_mod["id"], "title": "单点登录", "priority": "P1"},
    )
    assert req["ok"] is True
    req_id = str(req["requirement"]["id"])
    deleted = rt.handle_invoke("modules/delete", {"_host": host, "id": login_mod["id"]})
    assert deleted["ok"] is True
    assert deleted["deleted"]["name"] == "登录与鉴权"
    assert deleted["deleted"]["detachedRequirementCount"] >= 1
    detail = rt.handle_invoke("requirements/get", {"_host": host, "id": req_id})
    assert detail["ok"] is True
    assert not detail["requirement"].get("moduleId"), "删除模块后需求不再归属该模块"
    # worker handle_invoke 把 StoreError 转成 {ok: False, code, message}（不向外抛）
    gone = rt.handle_invoke("modules/delete", {"_host": host, "id": login_mod["id"]})
    assert gone["ok"] is False and gone["code"] == "module_not_found"


def test_module_edit_delete_ui_and_permissions_wired() -> None:
    """WHTEST-1345：模块行编辑 / 删除的入口、动作与权限声明必须成套存在。"""

    # legacy DOM 控制器已 React 化：模块行入口在 ReqTree.tsx，编辑 / 删除动作与弹窗在
    # RequirementsWorkbench.tsx（api.updateModule / api.deleteModule）。
    tree_src = (REQ_PLUGIN_DIR / "frontend" / "src" / "pages" / "requirements" / "components" / "requirements" / "ReqTree.tsx").read_text(encoding="utf-8")
    workbench_src = (REQ_PLUGIN_DIR / "frontend" / "src" / "pages" / "requirements" / "components" / "RequirementsWorkbench.tsx").read_text(encoding="utf-8")
    api_src = (REQ_PLUGIN_DIR / "frontend" / "src" / "pages" / "requirements" / "api.ts").read_text(encoding="utf-8")
    i18n_src = (REQ_PLUGIN_DIR / "frontend" / "src" / "i18n" / "copies.js").read_text(encoding="utf-8")
    worker_src = (REQ_BACKEND_DIR / "worker.py").read_text(encoding="utf-8")
    yaml_src = (REQ_PLUGIN_DIR / "wharttest.plugin.yaml").read_text(encoding="utf-8")

    assert "onEditModule(doc.id, mod.id)" in tree_src and "onDeleteModule(doc.id, mod.id)" in tree_src, "模块行必须有编辑 / 删除入口"
    for gone in ("modules/update", "modules/delete"):
        assert gone in api_src, f"api 层必须提供 {gone}"
        assert gone in worker_src, f"worker 必须提供 {gone}"
    assert "modules/update: plugin.data.write" in yaml_src
    assert "modules/delete: plugin.data.write" in yaml_src
    assert "api.updateModule(" in workbench_src and "api.deleteModule(" in workbench_src
    assert "open={Boolean(moduleEdit)}" in workbench_src and "void submitModuleEdit()" in workbench_src
    for key in ("moduleEditTitle", "lblModDesc", "moduleNameRequiredHint", "moduleDeleteConfirmTitle", "moduleDeleteConfirmMsg"):
        assert len(re.findall(rf"^\s+{key}:", i18n_src, re.MULTILINE)) == 2, f"{key} 中英两份文案必须各一份"



def test_requirement_generate_result_carries_editable_ids() -> None:
    """WHTEST-1329：generate 结果必须带 id / code 与修改指引——对话里才能用 edit 工具改内容。

    根因：apply-ai-split 只回计数，工具结果不含入库条目的 id，用户在对话里指出问题时
    模型没有更新句柄，只能重新拆解（覆盖不了「只改某条」的诉求）。
    """

    source = (REPO_ROOT / "packages" / "ai" / "src" / "wharttest_ai" / "requirement_tools.py").read_text(
        encoding="utf-8"
    )
    helper_start = source.index("def _backfilled_requirement_lines(")
    helper_src = source[helper_start:source.index("async def _run_split_batches(", helper_start)]
    assert '"id": ref.get("id", "")' in helper_src, "结果条目必须回填入库后的 id"
    assert '"code": ref.get("code", "")' in helper_src, "结果条目必须回填入库后的编号"
    assert "requirements/list" in helper_src, "落库后必须回读清单对回 id"
    # 两条生成路径（文档范围 / content 导入）都必须走回填并带修改指引
    assert source.count("requirement_lines = await _backfilled_requirement_lines(") == 2, "两条路径都要回填"
    assert source.count('result["editHint"]') == 2, "两条结果都要带修改指引"
    assert "wharttest__requirement_edit" in source



def test_split_running_restore_display_wired() -> None:
    """WHTEST-1326：重进页面要能恢复「AI 拆解中」——page-runs(split_job) 恢复、到点核对与展示成套。"""

    # legacy DOM 控制器已 React 化：page-runs 恢复在 RequirementsWorkbench.tsx 的恢复 effect，
    # 展示在 ReqTree.tsx（树）与 DocsView.tsx（文档列表状态列）。
    workbench_src = (REQ_PLUGIN_DIR / "frontend" / "src" / "pages" / "requirements" / "components" / "RequirementsWorkbench.tsx").read_text(encoding="utf-8")
    tree_src = (REQ_PLUGIN_DIR / "frontend" / "src" / "pages" / "requirements" / "components" / "requirements" / "ReqTree.tsx").read_text(encoding="utf-8")
    docs_src = (REQ_PLUGIN_DIR / "frontend" / "src" / "pages" / "requirements" / "components" / "DocsView.tsx").read_text(encoding="utf-8")
    i18n_src = (REQ_PLUGIN_DIR / "frontend" / "src" / "i18n" / "copies.js").read_text(encoding="utf-8")

    # 恢复：page-runs 恢复 effect 处理 split_job 并按 docId 建恢复条目 + 到点（60s 周期）重查
    assert re.search(r"run\.kind\s*===\s*([\'\"])split_job\1", workbench_src), "page-runs 恢复必须处理拆解占位"
    assert "restoredSplits" in workbench_src and "splitRuns={restoredSplits}" in workbench_src
    assert "window.setInterval(() => void load(), 60000)" in workbench_src, "恢复条目到点（周期）重查 page-runs"
    # 展示：树上拆分入口与文档列表状态列都按恢复条目展示「AI 拆解中」
    assert "docSplitRunningLabel" in tree_src and "docSplitRunningLabel" in docs_src
    assert len(re.findall(r"^\s+docSplitRunningLabel:", i18n_src, re.MULTILINE)) == 2, "中英两份文案各一份"


def test_full_mode_split_parser_rejects_deleted_marker() -> None:
    """t-1025 fail-closed：全量首拆（无更早修订版基线）里模型输出 deleted 的条目直接拒绝。

    全量模式没有基线清单可核对编号，deleted 无从验证——宁可不落库也不能误删。
    """
    _parser, _diff, prompts_mod, _store = _load_plugin_modules()
    raw = json.dumps(
        {
            "modules": [
                {
                    "name": "登录",
                    "confidence": 90,
                    "requirements": [
                        {
                            "changeType": "deleted",
                            "impactedReqCode": "REQ-1",
                            "title": "被删除标记",
                            "description": "x",
                            "priority": "P1",
                        },
                        {"title": "正常新增", "description": "x", "priority": "P1"},
                    ],
                }
            ]
        }
    )
    out = prompts_mod.parse_split_ai_response(raw)
    assert [r["title"] for r in out[0]["requirements"]] == ["正常新增"]


def test_parse_incremental_split_deleted_channel_and_dedup() -> None:
    """t-1025：deleted 通道解析——命中带回 reqId；未命中进 unmatchedDeleted；
    removedRequirements 旧通道对已指向（deleted / modified）的需求不再重复应用。"""
    _parser, _diff, prompts_mod, _store = _load_plugin_modules()
    baseline = {
        "REQ-5": {
            "id": "req-5",
            "code": "REQ-5",
            "title": "短信找回",
            "projectVersionId": "pv-1",
            "projectVersionName": "V1",
        },
        "REQ-9": {
            "id": "req-9",
            "code": "REQ-9",
            "title": "回收站",
            "projectVersionId": "pv-1",
            "projectVersionName": "V1",
        },
    }
    raw = json.dumps(
        {
            "modules": [
                {
                    "name": "登录",
                    "confidence": 90,
                    "requirements": [
                        {
                            "changeType": "deleted",
                            "impactedReqCode": "REQ-5",
                            "changeSummary": "下线",
                            "title": "短信找回",
                        },
                        {
                            "changeType": "deleted",
                            "impactedReqCode": "REQ-404",
                            "changeSummary": "编号写错",
                            "title": "幽灵需求",
                        },
                        {
                            "changeType": "modified",
                            "impactedReqCode": "REQ-9",
                            "changeSummary": "改规则",
                            "title": "回收站改7天",
                        },
                    ],
                }
            ],
            "removedRequirements": [
                {"reqCode": "REQ-5", "reason": "重复通道"},
                {"reqCode": "REQ-9", "reason": "与 modified 冲突"},
                {"reqCode": "REQ-77", "reason": "未知编号"},
            ],
        }
    )
    parsed = prompts_mod.parse_incremental_split_ai_response(
        raw, existing_reqs_by_code=baseline, language="zh"
    )
    reqs = parsed["candidates"][0]["requirements"]
    deleted = [r for r in reqs if r["changeType"] == "deleted"]
    assert [r["impactedReqId"] for r in deleted] == ["req-5"]
    modified = [r for r in reqs if r["changeType"] == "modified"]
    assert [r["impactedReqId"] for r in modified] == ["req-9"]
    # 未命中编号不再吞成 added：跳过并如实上报
    assert all(r["title"] != "幽灵需求" for r in reqs)
    assert parsed["unmatchedDeleted"] and parsed["unmatchedDeleted"][0]["reqCode"] == "REQ-404"
    # REQ-5 已在 modules 标记 deleted、REQ-9 已被 modified 指向：旧通道全部不再重复应用
    assert parsed["removedRequirements"] == []


def test_incremental_split_deleted_soft_delete_and_baseline_exclusion(tmp_path: Path) -> None:
    """t-1025 端到端：增量拆解 deleted 走软删口径。

    - deleted 命中活跃基线：apply 后列表默认视图保留该行（change_tag=deleted / archived=1），
      history 不清理（软删，不再物理删除）；
    - added / modified 同批候选不回归；
    - 后续增量拆解基线（active_only）不再含已删除行——prepare 提示词不再列它。
    """
    _parser, _diff, _prompts, store_mod = _load_plugin_modules()
    worker_mod = _load_worker_module()

    store = store_mod.RequirementsStore(tmp_path / "req-del-split")
    rt = worker_mod.RequirementsRuntime(store)
    host = {"tenantId": "t-1", "projectId": "proj-del", "userId": "u-1", "userDisplayName": "Alice"}

    md_v1 = (
        "# 用户登录\n支持账号密码登录。\n\n"
        "# 短信找回密码\n通过短信验证码重置密码。\n"
    ).encode()
    imp = rt.handle_invoke(
        "documents/import",
        {
            "_host": host,
            "name": "删除口径PRD",
            "docType": "PRD",
            "versionLabel": "v1.0",
            "projectVersionId": "pv-1",
            "projectVersionName": "v1.0",
            "filename": "prd-v1.md",
            "fileBase64": base64.b64encode(md_v1).decode("ascii"),
            "autoSplitModules": True,
            "autoSplitRequirements": False,
        },
    )
    assert imp["ok"] is True
    doc_id = imp["document"]["id"]
    v1_id = imp["document"]["versions"][0]["id"]

    r1 = rt.handle_invoke(
        "modules/apply-ai-split",
        {
            "_host": host,
            "documentId": doc_id,
            "versionId": v1_id,
            "modules": [
                {
                    "name": "用户登录",
                    "confidence": 95,
                    "requirements": [
                        {
                            "changeType": "added",
                            "title": "账号密码登录",
                            "description": "输入账号密码校验通过后登录",
                            "priority": "P0",
                            "acceptanceCriteria": ["正确凭据登录成功"],
                        }
                    ],
                },
                {
                    "name": "短信找回密码",
                    "confidence": 92,
                    "requirements": [
                        {
                            "changeType": "added",
                            "title": "短信验证码找回密码",
                            "description": "输入手机号接收验证码重置密码",
                            "priority": "P1",
                            "acceptanceCriteria": ["验证码正确可重置密码"],
                        }
                    ],
                },
            ],
            "createRequirements": True,
        },
    )
    assert r1["createdRequirementCount"] == 2
    pv1_reqs = rt.handle_invoke(
        "requirements/list", {"_host": host, "documentId": doc_id, "projectVersionId": "pv-1"}
    )["items"]
    sms_req = next(x for x in pv1_reqs if x["title"] == "短信验证码找回密码")
    login_req = next(x for x in pv1_reqs if x["title"] == "账号密码登录")

    # v1.1 明确去掉「短信找回密码」章节：模型以 changeType=deleted 标记 + 一个写错的编号
    md_v11 = "# 用户登录\n支持账号密码登录与 MFA。\n".encode()
    up11 = rt.handle_invoke(
        "documents/upload-version",
        {
            "_host": host,
            "documentId": doc_id,
            "filename": "prd-v11.md",
            "fileBase64": base64.b64encode(md_v11).decode("ascii"),
            "versionLabel": "v1.1",
            "autoSplitNewModules": False,
            "autoSplitRequirements": False,
        },
    )
    assert up11["ok"] is True
    v11_id = up11["versionId"]

    prep11 = rt.handle_invoke(
        "ai/prepare-split",
        {"_host": host, "documentId": doc_id, "versionId": v11_id, "mode": "incremental", "language": "zh"},
    )
    assert prep11["ok"] is True
    assert prep11["mode"] == "incremental"
    # 增量提示词教 deleted（JSON 示例 + 安全口径）
    assert "deleted" in prep11["prompt"]

    raw_v11 = (
        '{"summary":"下线短信找回；登录补 MFA。","modules":[{"name":"用户登录","confidence":96,"advice":"create","requirements":['
        '{"changeType":"modified","impactedReqCode":"' + login_req["code"] + '",'
        '"changeSummary":"新增 MFA 二次验证","title":"账号密码登录与 MFA",'
        '"description":"账号密码通过后校验 TOTP","priority":"P0","acceptanceCriteria":["MFA 验证通过"]},'
        '{"changeType":"deleted","impactedReqCode":"' + sms_req["code"] + '",'
        '"changeSummary":"v1.1 明确不再包含短信找回","title":"短信验证码找回密码"},'
        '{"changeType":"deleted","impactedReqCode":"REQ-404",'
        '"changeSummary":"编号写错了","title":"不存在的能力"}'
        ']}],"removedRequirements":[]}'
    )
    parsed11 = rt.handle_invoke(
        "ai/prepare-split",
        {
            "_host": host,
            "documentId": doc_id,
            "versionId": v11_id,
            "mode": "incremental",
            "parseRawText": raw_v11,
        },
    )
    assert parsed11["ok"] is True
    flat = [r for c in parsed11["candidates"] for r in c["requirements"]]
    deleted = [r for r in flat if r["changeType"] == "deleted"]
    assert len(deleted) == 1 and deleted[0]["impactedReqId"] == sms_req["id"]
    # added / modified 不回归
    modified = [r for r in flat if r["changeType"] == "modified"]
    assert len(modified) == 1 and modified[0]["impactedReqId"] == login_req["id"]
    # 未命中：跳过 + 如实上报（宁漏勿错删）
    assert parsed11["unmatchedDeleted"] and parsed11["unmatchedDeleted"][0]["reqCode"] == "REQ-404"

    # AI 层会把 deleted 从 modules 抽到 removedReqIds——按同口径传给 apply
    apply_modules = [
        {**c, "requirements": [r for r in c["requirements"] if r["changeType"] != "deleted"]}
        for c in parsed11["candidates"]
    ]
    applied11 = rt.handle_invoke(
        "modules/apply-ai-split",
        {
            "_host": host,
            "documentId": doc_id,
            "versionId": v11_id,
            "modules": apply_modules,
            "removedReqIds": [deleted[0]["impactedReqId"]],
            "createRequirements": True,
        },
    )
    assert applied11["ok"] is True
    assert applied11["updatedRequirementCount"] == 1
    assert applied11["archivedRequirementCount"] == 1

    # 软删口径：列表默认视图保留该行，change_tag=deleted、archived=1
    after = rt.handle_invoke(
        "requirements/list", {"_host": host, "documentId": doc_id, "projectVersionId": "pv-1"}
    )["items"]
    sms_after = next(x for x in after if x["id"] == sms_req["id"])
    assert sms_after["changeTag"] == "deleted"
    assert sms_after["archived"] is True
    # history 不清理（软删保留变更历史）
    detail = rt.handle_invoke("requirements/get", {"_host": host, "id": sms_req["id"]})["requirement"]
    assert any("标记已删除" in str(h.get("summary") or "") for h in detail["history"])

    # 后续增量拆解基线（active_only）不再含已删除行：prepare 提示词不再列它
    prep_next = rt.handle_invoke(
        "ai/prepare-split",
        {"_host": host, "documentId": doc_id, "versionId": v11_id, "mode": "incremental", "language": "zh"},
    )
    assert sms_req["code"] not in prep_next["prompt"]
    assert login_req["code"] in prep_next["prompt"]


def test_apply_ai_split_change_tags_three_types_and_repeat_apply_keeps_badges(tmp_path: Path) -> None:
    """t-1119 回归：拆解入库三类徽标齐全，同一修订版内重复 apply 不再互相清徽。

    线上现象根因：apply 开头按文档全量清 change_tag，同一文档修订版内的第二次 apply
    （对话续跑补拆 / 页面与对话先后落库）会把上一批写的 new / modified 徽标抹掉
    （deleted 行 archived=1 幸免）——修复后清除只针对上一轮修订版（doc_version_id != 目标）。
    """
    _parser, _diff, _ai_prompts, store_mod = _load_plugin_modules()
    worker_mod = _load_worker_module()

    store = store_mod.RequirementsStore(tmp_path / "req-tag-survival")
    rt = worker_mod.RequirementsRuntime(store)
    host = {"tenantId": "t-1", "projectId": "proj-tag", "userId": "u-1", "userDisplayName": "Alice"}

    imp = rt.handle_invoke(
        "documents/import",
        {
            "_host": host,
            "name": "徽标PRD",
            "docType": "PRD",
            "versionLabel": "v1.0",
            "projectVersionId": "pv-1",
            "projectVersionName": "v1.0",
            "filename": "prd-v1.md",
            "fileBase64": base64.b64encode("# 用户登录\n支持账号密码登录。\n".encode()).decode("ascii"),
            "autoSplitModules": True,
            "autoSplitRequirements": False,
        },
    )
    assert imp["ok"] is True
    doc_id = imp["document"]["id"]
    v1_id = imp["document"]["versions"][0]["id"]

    # V1 基线：显式 added 声明 → new 徽标
    r1 = rt.handle_invoke(
        "modules/apply-ai-split",
        {
            "_host": host,
            "documentId": doc_id,
            "versionId": v1_id,
            "modules": [
                {
                    "name": "用户登录",
                    "confidence": 95,
                    "requirements": [
                        {"changeType": "added", "title": "账号密码登录", "description": "账号密码登录", "priority": "P0", "acceptanceCriteria": ["正确凭据登录成功"]},
                    ],
                },
                {
                    "name": "短信找回密码",
                    "confidence": 92,
                    "requirements": [
                        {"changeType": "added", "title": "短信验证码找回密码", "description": "短信重置密码", "priority": "P1", "acceptanceCriteria": ["验证码正确可重置密码"]},
                    ],
                },
            ],
            "createRequirements": True,
        },
    )
    assert r1["ok"] is True
    baseline = {x["title"]: x for x in rt.handle_invoke("requirements/list", {"_host": host, "documentId": doc_id})["items"]}
    login_id = baseline["账号密码登录"]["id"]
    reset_id = baseline["短信验证码找回密码"]["id"]
    assert all(x["changeTag"] == "new" for x in baseline.values())

    # v1.1（同 pv-1）：modified 原地更新 + added 新增 + removedReqIds 软删 → 三类徽标齐全
    up11 = rt.handle_invoke(
        "documents/upload-version",
        {
            "_host": host,
            "documentId": doc_id,
            "filename": "prd-v11.md",
            "fileBase64": base64.b64encode("# 用户登录\n支持账号密码登录与 MFA。\n".encode()).decode("ascii"),
            "versionLabel": "v1.1",
            "projectVersionId": "pv-1",
            "projectVersionName": "v1.0",
            "autoSplitNewModules": False,
            "autoSplitRequirements": False,
        },
    )
    assert up11["ok"] is True
    v11_id = up11["versionId"]

    applied11 = rt.handle_invoke(
        "modules/apply-ai-split",
        {
            "_host": host,
            "documentId": doc_id,
            "versionId": v11_id,
            "modules": [
                {
                    "name": "用户登录",
                    "confidence": 95,
                    "requirements": [
                        {"changeType": "modified", "impactedReqId": login_id, "title": "账号密码登录（MFA）", "description": "支持 MFA", "priority": "P0", "acceptanceCriteria": ["MFA 验证通过"]},
                    ],
                },
                {
                    "name": "系统公告",
                    "confidence": 90,
                    "requirements": [
                        {"changeType": "added", "title": "首页公告横幅", "description": "展示公告", "priority": "P2", "acceptanceCriteria": ["可关闭"]},
                    ],
                },
            ],
            "removedReqIds": [reset_id],
            "createRequirements": True,
        },
    )
    assert applied11["ok"] is True

    def tag_of(req_id: str) -> str:
        return rt.handle_invoke("requirements/get", {"_host": host, "id": req_id})["requirement"]["changeTag"]

    assert tag_of(login_id) == "modified"
    reset_row = rt.handle_invoke("requirements/get", {"_host": host, "id": reset_id})["requirement"]
    assert reset_row["changeTag"] == "deleted" and reset_row["archived"] is True
    notice_id = next(
        x["id"]
        for x in rt.handle_invoke("requirements/list", {"_host": host, "documentId": doc_id})["items"]
        if x["title"] == "首页公告横幅"
    )
    assert tag_of(notice_id) == "new"

    # 同一修订版（v1.1）内第二次 apply：上一批三类徽标必须原样保留（根因回归点）
    applied11b = rt.handle_invoke(
        "modules/apply-ai-split",
        {
            "_host": host,
            "documentId": doc_id,
            "versionId": v11_id,
            "modules": [
                {
                    "name": "系统公告",
                    "confidence": 90,
                    "requirements": [
                        {"changeType": "added", "title": "公告轮播位", "description": "轮播公告", "priority": "P2", "acceptanceCriteria": ["自动轮播"]},
                    ],
                },
            ],
            "createRequirements": True,
        },
    )
    assert applied11b["ok"] is True
    assert tag_of(login_id) == "modified", "原地更新行 modified 徽标不得被第二次 apply 清掉"
    assert tag_of(notice_id) == "new", "上一批新增行 new 徽标不得被第二次 apply 清掉"
    assert tag_of(reset_id) == "deleted", "已删除行徽标保持不变"

    # 跨修订版旧徽标仍清除（t-1013 口径不回退）：upload v2.0（新 pv-2）后 apply 只写公告模块
    up2 = rt.handle_invoke(
        "documents/upload-version",
        {
            "_host": host,
            "documentId": doc_id,
            "filename": "prd-v2.md",
            "fileBase64": base64.b64encode("# 系统公告\n公告中心。\n".encode()).decode("ascii"),
            "versionLabel": "v2.0",
            "projectVersionId": "pv-2",
            "projectVersionName": "v2.0",
            "autoSplitNewModules": False,
            "autoSplitRequirements": False,
        },
    )
    assert up2["ok"] is True
    v2_id = up2["versionId"]
    applied2 = rt.handle_invoke(
        "modules/apply-ai-split",
        {
            "_host": host,
            "documentId": doc_id,
            "versionId": v2_id,
            "modules": [
                {
                    "name": "系统公告",
                    "confidence": 90,
                    "requirements": [
                        {"changeType": "added", "title": "公告中心页", "description": "公告聚合页", "priority": "P1", "acceptanceCriteria": ["分类展示"]},
                    ],
                },
            ],
            "createRequirements": True,
        },
    )
    assert applied2["ok"] is True
    # J1dwnddMTtG7gWiH：本批只写「系统公告」模块——用户登录模块的需求不在本次范围，
    # 其上一轮修订版的 modified 徽标不得被误清（t-1013 的清除口径收窄到本次写入模块）。
    assert tag_of(login_id) == "modified", "未进本批的模块需求旧徽标保留，不得被误清"
    assert tag_of(notice_id) == "", "本次写入模块需求的旧徽标仍随本次 apply 清除"
    assert tag_of(reset_id) == "deleted", "已删除行不受清除影响"
    new_notice = next(
        x for x in rt.handle_invoke("requirements/list", {"_host": host, "documentId": doc_id})["items"]
        if x["title"] == "公告中心页"
    )
    assert new_notice["changeTag"] == "new"

    # 创建声明缺省 / 非法 → invalid_input（失败 apply 回滚，不落任何数据）
    missing = rt.handle_invoke(
        "modules/apply-ai-split",
        {
            "_host": host,
            "documentId": doc_id,
            "versionId": v11_id,
            "modules": [
                {
                    "name": "系统公告",
                    "confidence": 90,
                    "requirements": [
                        {"title": "缺声明的需求", "description": "x", "priority": "P1", "acceptanceCriteria": []},
                    ],
                },
            ],
            "createRequirements": True,
        },
    )
    assert missing["ok"] is False
    assert missing["code"] == "invalid_input"
    bogus = rt.handle_invoke(
        "modules/apply-ai-split",
        {
            "_host": host,
            "documentId": doc_id,
            "versionId": v11_id,
            "modules": [
                {
                    "name": "系统公告",
                    "confidence": 90,
                    "requirements": [
                        {"changeType": "deleted", "title": "创建不得声明删除", "description": "x", "priority": "P1", "acceptanceCriteria": []},
                    ],
                },
            ],
            "createRequirements": True,
        },
    )
    assert bogus["ok"] is False
    assert bogus["code"] == "invalid_input"
    assert tag_of(login_id) == "modified" and tag_of(notice_id) == "", "失败 apply 不得改动任何徽标"


def test_restore_deleted_requirement_clears_deleted_change_tag(tmp_path: Path) -> None:
    """J1dwnddM7p6iZB4P 回归：恢复「已删除」需求后不得残留 change_tag='deleted' 徽标。

    拆解入库把消失需求软删（archived=1 + change_tag='deleted'，默认列表保留可见）；
    用户恢复后该行重新成为活跃需求——单条恢复（requirements/restore）与批量恢复
    （requirements/batch action=restore）都必须清掉 deleted 标，否则列表仍显示「已删除」。
    """
    _parser, _diff, _ai_prompts, store_mod = _load_plugin_modules()
    worker_mod = _load_worker_module()

    store = store_mod.RequirementsStore(tmp_path / "req-restore-tag")
    rt = worker_mod.RequirementsRuntime(store)
    host = {"tenantId": "t-1", "projectId": "proj-restore-tag", "userId": "u-1", "userDisplayName": "Alice"}

    md_v1 = (
        "# 用户登录\n"
        "支持账号密码登录。\n\n"
        "# 短信找回密码\n"
        "通过短信验证码重置密码。\n"
    ).encode()
    imp = rt.handle_invoke(
        "documents/import",
        {
            "_host": host,
            "name": "恢复PRD",
            "docType": "PRD",
            "versionLabel": "v1.0",
            "projectVersionId": "pv-1",
            "projectVersionName": "v1.0",
            "filename": "prd-v1.md",
            "fileBase64": base64.b64encode(md_v1).decode("ascii"),
            "autoSplitModules": True,
            "autoSplitRequirements": False,
        },
    )
    assert imp["ok"] is True
    doc_id = imp["document"]["id"]
    v1_id = imp["document"]["versions"][0]["id"]
    applied = rt.handle_invoke(
        "modules/apply-ai-split",
        {
            "_host": host,
            "documentId": doc_id,
            "versionId": v1_id,
            "modules": [
                {
                    "name": "用户登录",
                    "confidence": 95,
                    "requirements": [
                        {"changeType": "added", "title": "账号密码登录", "priority": "P0", "acceptanceCriteria": ["登录成功"]},
                    ],
                },
                {
                    "name": "短信找回密码",
                    "confidence": 92,
                    "requirements": [
                        {"changeType": "added", "title": "短信验证码找回密码", "priority": "P1", "acceptanceCriteria": ["重置成功"]},
                    ],
                },
            ],
            "createRequirements": True,
        },
    )
    assert applied["ok"] is True
    items = rt.handle_invoke("requirements/list", {"_host": host, "documentId": doc_id})["items"]
    login_id = next(x["id"] for x in items if x["title"] == "账号密码登录")
    reset_id = next(x["id"] for x in items if x["title"] == "短信验证码找回密码")

    # v1.1（同 pv-1）：登录原地更新打 modified、短信被删（软删 + deleted 标）
    up11 = rt.handle_invoke(
        "documents/upload-version",
        {
            "_host": host,
            "documentId": doc_id,
            "filename": "prd-v11.md",
            "fileBase64": base64.b64encode("# 用户登录\n支持账号密码登录与 MFA。\n".encode()).decode("ascii"),
            "versionLabel": "v1.1",
            "projectVersionId": "pv-1",
            "projectVersionName": "v1.0",
            "autoSplitNewModules": False,
            "autoSplitRequirements": False,
        },
    )
    assert up11["ok"] is True
    v11_id = up11["versionId"]
    applied11 = rt.handle_invoke(
        "modules/apply-ai-split",
        {
            "_host": host,
            "documentId": doc_id,
            "versionId": v11_id,
            "modules": [
                {
                    "name": "用户登录",
                    "confidence": 95,
                    "requirements": [
                        {"changeType": "modified", "impactedReqId": login_id, "title": "账号密码登录（MFA）", "priority": "P0", "acceptanceCriteria": ["MFA 通过"]},
                    ],
                },
            ],
            "removedReqIds": [reset_id],
            "createRequirements": True,
        },
    )
    assert applied11["ok"] is True

    def row_of(req_id: str) -> dict:
        return rt.handle_invoke("requirements/get", {"_host": host, "id": req_id})["requirement"]

    deleted_row = row_of(reset_id)
    assert deleted_row["archived"] is True and deleted_row["changeTag"] == "deleted"

    # ① 单条恢复：archived 复位 + deleted 标清除（活跃需求不再挂「已删除」徽标）
    restored = rt.handle_invoke("requirements/restore", {"_host": host, "id": reset_id})
    assert restored["ok"] is True
    row = row_of(reset_id)
    assert row["archived"] is False and row["changeTag"] == "", row

    # ② 再次软删后走批量恢复：同一口径清 deleted 标
    rt.handle_invoke("requirements/archive", {"_host": host, "id": reset_id})
    assert row_of(reset_id)["archived"] is True
    batch = rt.handle_invoke(
        "requirements/batch", {"_host": host, "ids": [reset_id], "batchAction": "restore"}
    )
    assert batch["ok"] is True and batch["affected"] == 1
    row2 = row_of(reset_id)
    assert row2["archived"] is False and row2["changeTag"] == "", row2


def test_requirement_create_and_update_change_tag_contract(tmp_path: Path) -> None:
    """t-1119：创建 / 更新动作的 changeTag 契约（页面与既有调用不带该字段时兼容不变）。"""
    _parser, _diff, _ai_prompts, store_mod = _load_plugin_modules()
    worker_mod = _load_worker_module()

    store = store_mod.RequirementsStore(tmp_path / "req-tag-crud")
    rt = worker_mod.RequirementsRuntime(store)
    host = {"tenantId": "t-1", "projectId": "proj-tag-crud", "userId": "u-1", "userDisplayName": "Alice"}

    created = rt.handle_invoke(
        "requirements/create",
        {"_host": host, "title": "默认创建", "description": "不带 changeTag 的既有调用"},
    )["requirement"]
    assert created["changeTag"] == "new", "页面 / 既有调用缺省仍按 new，兼容不变"

    modified = rt.handle_invoke(
        "requirements/create",
        {"_host": host, "title": "显式修改声明", "changeTag": "modified"},
    )["requirement"]
    assert modified["changeTag"] == "modified"

    bogus = rt.handle_invoke(
        "requirements/create",
        {"_host": host, "title": "非法标记", "changeTag": "bogus"},
    )
    assert bogus["ok"] is False
    assert bogus["code"] == "invalid_input"

    deleted_decl = rt.handle_invoke(
        "requirements/create",
        {"_host": host, "title": "创建声明删除", "changeTag": "deleted"},
    )
    assert deleted_decl["ok"] is False
    assert deleted_decl["code"] == "invalid_input"

    # 更新：设置 / 清除 / 非法值域；显式声明优先于「空徽标自动翻 modified」的页面默认口径
    set_deleted = rt.handle_invoke(
        "requirements/update",
        {"_host": host, "id": created["id"], "changeTag": "deleted"},
    )["requirement"]
    assert set_deleted["changeTag"] == "deleted"

    cleared = rt.handle_invoke(
        "requirements/update",
        {"_host": host, "id": created["id"], "changeTag": ""},
    )["requirement"]
    assert cleared["changeTag"] == "", "空串 = 显式清除变更标记"

    edited_clear = rt.handle_invoke(
        "requirements/update",
        {"_host": host, "id": created["id"], "title": "改标题且清除", "changeTag": ""},
    )["requirement"]
    assert edited_clear["changeTag"] == "", "显式清除优先：内容变更不得把徽标翻回 modified"

    auto_flip = rt.handle_invoke(
        "requirements/update",
        {"_host": host, "id": created["id"], "title": "页面路径改标题"},
    )["requirement"]
    assert auto_flip["changeTag"] == "modified", "不带 changeTag 的页面路径维持空徽标自动翻 modified"

    bad_update = rt.handle_invoke(
        "requirements/update",
        {"_host": host, "id": created["id"], "changeTag": "bogus"},
    )
    assert bad_update["ok"] is False
    assert bad_update["code"] == "invalid_input"


def test_split_parse_propagates_missing_change_type() -> None:
    """t-1119：解析层不再把缺省 changeType 吞成 added——原样透传空串，交上层判 invalid_input。"""
    _, _, ai_prompts, _ = _load_plugin_modules()

    raw = (
        '{"modules":[{"name":"登录","confidence":90,'
        '"requirements":[{"title":"支持手机号登录","priority":"P1"}]}]}'
    )
    mods = ai_prompts.parse_split_ai_response(raw)
    assert mods[0]["requirements"][0]["changeType"] == ""

    baseline = {
        "REQ-1": {
            "id": "req-1",
            "code": "REQ-1",
            "title": "登录",
            "projectVersionId": "pv-1",
            "projectVersionName": "v1",
        }
    }
    inc = ai_prompts.parse_incremental_split_ai_response(
        '{"modules":[{"name":"登录","confidence":90,"requirements":[{"title":"登录","priority":"P1"}]}]}',
        existing_reqs_by_code=baseline,
        language="zh",
    )
    assert inc["candidates"][0]["requirements"][0]["changeType"] == ""


def test_save_page_run_terminal_write_and_heartbeat_no_resurrect(tmp_path: Path) -> None:
    """t-1135：占位行支持终态回写（done/failed/cancelled + 结果引用），running 心跳不复活终态行。

    对话侧评审工具收尾把 review_job 占位置终态后，发起页与工具收尾之间存在至多一个心跳周期的
    竞态——存储层收口：终态行被后续 running 写静默保留，读到终态的一方照常收敛。
    非法状态一律 invalid_request（fail-closed）。
    """

    _parser, _diff_engine, _ai_prompts, store_mod = _load_plugin_modules()
    store = store_mod.RequirementsStore(tmp_path / "terminal-store.db")
    key = "review:doc-1:dimA_dimB"
    page = store.save_page_run(
        "t-1",
        "p-1",
        "u-1",
        kind="review_job",
        run_key=key,
        progress={"docId": "doc-1", "dimensionIds": ["dimA", "dimB"], "handoffPending": True},
    )
    assert page["status"] == "running"

    done = store.save_page_run(
        "t-1",
        "p-1",
        "u-1",
        kind="review_job",
        run_key=key,
        progress={"docId": "doc-1", "result": {"reviewId": "rev-1", "issueCount": 3}, "finishedAt": "2026-01-01T00:00:05Z"},
        status="done",
    )
    assert done["status"] == "done"
    assert done["progress"]["result"]["reviewId"] == "rev-1"
    assert done["progress"]["handoffPending"] is True, "终态写按合并语义保留场字段（handoffId 仍可点）"

    beat = store.save_page_run(
        "t-1", "p-1", "u-1", kind="review_job", run_key=key, progress={"docId": "doc-1"},
    )
    assert beat["status"] == "done", "running 心跳不得复活终态行"
    assert beat["progress"]["result"]["reviewId"] == "rev-1", "心跳静默保留原行，进度不被冲掉"

    failed = store.save_page_run(
        "t-1",
        "p-1",
        "u-1",
        kind="review_job",
        run_key="review:doc-2:all",
        progress={"docId": "doc-2", "error": "文档评审失败，请稍后重试。"},
        status="failed",
    )
    assert failed["status"] == "failed" and failed["progress"]["error"]

    with pytest.raises(store_mod.StoreError) as exc:
        store.save_page_run(
            "t-1", "p-1", "u-1", kind="review_job", run_key=key, progress=None, status="bogus",
        )
    assert exc.value.code == "invalid_request"


def test_acquire_page_run_resets_terminal_row_for_new_run(tmp_path: Path) -> None:
    """t-1135：终态行不是存活行——新一轮转交 acquire 接管时重置 running 并剥掉上一轮终态键。

    同一范围重新发起评审时 runKey 相同：上一轮 done 行若残留 result / error 会污染新一轮
    的恢复展示，UPSERT 接管分支按既有孤儿行口径重置 started_at，并额外剥掉终态键。
    """

    _parser, _diff_engine, _ai_prompts, store_mod = _load_plugin_modules()
    store = store_mod.RequirementsStore(tmp_path / "terminal-takeover.db")
    key = "review:doc-1:dimA_dimB"
    store.save_page_run(
        "t-1",
        "p-1",
        "u-1",
        kind="review_job",
        run_key=key,
        progress={"docId": "doc-1", "result": {"reviewId": "old"}, "error": "旧错误"},
        status="done",
    )
    takeover = store.acquire_page_run(
        "t-1",
        "p-1",
        "u-1",
        kind="review_job",
        run_key=key,
        progress={"docId": "doc-1", "dimensionIds": ["dimA", "dimB"], "handoffPending": True},
    )
    assert takeover["created"] is True and takeover["busy"] is False
    assert takeover["run"]["status"] == "running"
    assert "result" not in takeover["run"]["progress"], "上一轮 result 不残留"
    assert "error" not in takeover["run"]["progress"], "上一轮 error 不残留"
    assert takeover["run"]["progress"]["handoffPending"] is True, "新转交标记保留（等工具认领）"


def test_list_page_runs_keeps_terminal_rows_but_sweeps_orphan_split(tmp_path: Path) -> None:
    """t-1135：孤儿自愈只清判不出存活的 split_job 行；review_job / doc_review 终态行不被误清。

    终态行（done / failed / cancelled）天然不满足「running 且租期内」，若按残骸清理口径
    顺删，页面就读不到工具回写的终态了——本用例钉死「不误清终态行」这条边界。
    """

    _parser, _diff_engine, _ai_prompts, store_mod = _load_plugin_modules()
    store = store_mod.RequirementsStore(tmp_path / "terminal-sweep.db")

    store.save_page_run(
        "t-1",
        "p-1",
        "u-1",
        kind="review_job",
        run_key="review:doc-1:all",
        progress={"docId": "doc-1", "result": {"reviewId": "rev-1"}},
        status="done",
    )
    store.save_page_run(
        "t-1",
        "p-1",
        "u-1",
        kind="doc_review",
        run_key="doc-1",
        progress={"tasks": [{"id": "dimA", "name": "完整性", "status": "queued"}], "concurrency": 3},
    )
    store.save_page_run(
        "t-1", "p-1", "u-1", kind="split_job", run_key="doc-1:v1:all", progress={"docName": "旧"},
    )
    _age_split_run_row(store, "doc-1:v1:all", age_seconds=10 * 60)

    rows = store.list_page_runs("t-1", "p-1", "u-1")
    by_kind = {row["kind"]: row["status"] for row in rows}
    assert by_kind.get("review_job") == "done", "终态 review_job 行不被孤儿自愈误清（页面要读它收敛）"
    assert by_kind.get("doc_review") == "running"
    assert "split_job" not in by_kind, "超租期的 split_job 孤儿行照旧被清"


def test_worker_page_run_save_writes_terminal_status(tmp_path: Path) -> None:
    """worker ai/page-run-save：status 透传终态（done / cancelled），心跳写不复活终态行。

    非法状态统一 invalid_request 错误应答（不抛栈）。
    """

    _parser, _diff_engine, _ai_prompts, store_mod = _load_plugin_modules()
    worker_mod = _load_worker_module()
    store = store_mod.RequirementsStore(tmp_path / "terminal-worker.db")
    rt = worker_mod.RequirementsRuntime(store)
    host = {"tenantId": "t-1", "projectId": "p-1", "userId": "u-1", "userDisplayName": "QA"}
    payload = {"_host": host, "kind": "review_job", "runKey": "review:doc-1:all"}

    rt.handle_invoke("ai/page-run-save", {**payload, "progress": {"docId": "doc-1"}, "acquire": True})
    done = rt.handle_invoke(
        "ai/page-run-save",
        {**payload, "status": "done", "progress": {"docId": "doc-1", "result": {"reviewId": "rev-9"}}},
    )
    assert done["ok"] is True and done["run"]["status"] == "done"

    beat = rt.handle_invoke("ai/page-run-save", {**payload, "progress": {"docId": "doc-1"}})
    assert beat["run"]["status"] == "done", "无 status 的续租 / 心跳写不复活终态行"

    cancelled = rt.handle_invoke("ai/page-run-save", {**payload, "status": "cancelled"})
    assert cancelled["run"]["status"] == "cancelled", "页面停止评审回写 cancelled 终态"

    bad = rt.handle_invoke("ai/page-run-save", {**payload, "status": "weird"})
    assert bad["ok"] is False and bad["code"] == "invalid_request"


def test_delete_document_returns_requirement_ids_for_change_notify(tmp_path: Path) -> None:
    """文档删除随响应交回其需求 id（外键级联删行，id 在删除前取好）：页面据此经
    cases.notify_requirement_change@1 按需求 id 发「已删除」通知测试用例插件——通知按
    需求 id 寻址，旧实现发文档 id 匹配不到任何关联快照，等于没通知。"""
    _parser, _diff, _ai_prompts, store_mod = _load_plugin_modules()
    worker_mod = _load_worker_module()

    store = store_mod.RequirementsStore(tmp_path / "req-doc-delete-ids")
    rt = worker_mod.RequirementsRuntime(store)
    host_a = {"tenantId": "t-1", "projectId": "proj-a", "userId": "u-1", "userDisplayName": "Alice"}
    host_b = {"tenantId": "t-1", "projectId": "proj-b", "userId": "u-2", "userDisplayName": "Bob"}

    imp = rt.handle_invoke(
        "documents/import",
        {
            "_host": host_a,
            "name": "待删文档",
            "docType": "SRS",
            "versionLabel": "v1.0",
            "filename": "srs.md",
            "fileBase64": base64.b64encode("# 登录\n账号密码登录。\n".encode()).decode("ascii"),
            "autoSplitModules": False,
            "autoSplitRequirements": False,
        },
    )
    assert imp["ok"] is True
    doc_id = imp["document"]["id"]

    r1 = rt.handle_invoke(
        "requirements/create", {"_host": host_a, "title": "文档下需求 A", "documentId": doc_id}
    )["requirement"]["id"]
    r2 = rt.handle_invoke(
        "requirements/create", {"_host": host_a, "title": "文档下需求 B", "documentId": doc_id}
    )["requirement"]["id"]
    # 归档需求随文档一并级联删除，同样出现在回传名单里（用例侧按事实打 deleted 标记）
    r3 = rt.handle_invoke(
        "requirements/create", {"_host": host_a, "title": "已归档需求", "documentId": doc_id}
    )["requirement"]["id"]
    assert rt.handle_invoke("requirements/archive", {"_host": host_a, "id": r3})["ok"] is True
    # 没有需求的手工需求（无文档）不受影响；别的项目的文档不串
    manual = rt.handle_invoke(
        "requirements/create", {"_host": host_a, "title": "无文档手工需求"}
    )["requirement"]["id"]
    other = rt.handle_invoke(
        "documents/import",
        {
            "_host": host_b,
            "name": "他项目文档",
            "docType": "SRS",
            "versionLabel": "v1.0",
            "filename": "other.md",
            "fileBase64": base64.b64encode("# 其他\n内容。\n".encode()).decode("ascii"),
            "autoSplitModules": False,
            "autoSplitRequirements": False,
        },
    )
    assert other["ok"] is True

    del_res = rt.handle_invoke("documents/delete", {"_host": host_a, "id": doc_id})
    assert del_res["ok"] is True
    assert sorted(del_res["requirementIds"]) == sorted([r1, r2, r3])

    # 需求行已随外键级联删除；无文档的手工需求不受影响；同一文档不能删两次
    gone = rt.handle_invoke("requirements/get", {"_host": host_a, "id": r1})
    assert gone["ok"] is False and gone["code"] == "requirement_not_found"
    kept = rt.handle_invoke("requirements/get", {"_host": host_a, "id": manual})
    assert kept["ok"] is True and kept["requirement"]["id"] == manual
    assert rt.handle_invoke("documents/delete", {"_host": host_a, "id": doc_id})["ok"] is False


def test_overview_metric_serves_declared_ids(tmp_path: Path) -> None:
    """worker 动作 ``overview/metric``（前端插件契约 §9）：声明的三条指标按格式供数，未声明的 id 报 metric_not_found。

    概览卡已下架：指标是插件参与项目概览的唯一方式，宿主统一绘制图表卡。
    """
    _, _, _, store = _load_plugin_modules()
    rt = _load_worker_module().RequirementsRuntime(store.RequirementsStore(tmp_path / "req-metric"))
    host = {"tenantId": "t-1", "projectId": "p-metric", "userId": "u-1", "userDisplayName": "Tester"}

    total = rt.handle_invoke("overview/metric", {"_host": host, "metric": "requirements-total"})
    assert total == {"ok": True, "format": "number", "value": 0, "total": None}

    series = rt.handle_invoke("overview/metric", {"_host": host, "metric": "requirements-by-version"})
    assert series == {"ok": True, "format": "series", "points": []}

    rate = rt.handle_invoke("overview/metric", {"_host": host, "metric": "requirement-change-rate"})
    assert rate == {"ok": True, "format": "number", "value": 0, "total": None}

    missing = rt.handle_invoke("overview/metric", {"_host": host, "metric": "nope"})
    assert missing["ok"] is False

def test_overview_quality_metrics_count_change_rate_and_version_series(tmp_path: Path) -> None:
    """概览质量指标（docs/前端插件契约.md §9；《质量指标》§3 / §4 / §6）的取数口径与载荷形状。

    - 需求总数 = 全部版本活跃需求点（归档行不计）；需求变更率（每版本口径）= 范围内仍带变更标记
      （新增 / 修改 / 已删除）的需求点 ÷ **全部版本**活跃需求点总数（分母不随版本范围收窄）；
      评审与恢复不是内容变更，不计。
    - 每个版本的需求数是跨版本 series：宿主注入 ``_host.projectVersions``（从旧到新）时按它出点、
      清单外版本的需求并进「其它版本」；没注入清单（单测直调）时以版本 id 作标签。
    - 清单声明的指标与 worker 供数表一一对应（漂移即红），每条指标的载荷格式与声明一致。
    """
    import yaml

    _parser, _diff, _ai_prompts, store_mod = _load_plugin_modules()
    worker_mod = _load_worker_module()
    store = store_mod.RequirementsStore(tmp_path / "req-quality")
    rt = worker_mod.RequirementsRuntime(store)
    host = {"tenantId": "t-1", "projectId": "p-quality", "userId": "u-1", "userDisplayName": "Tester"}

    # 清单 ↔ worker：声明的每条指标都有供数分支
    manifest = yaml.safe_load((REQ_PLUGIN_DIR / "wharttest.plugin.yaml").read_text(encoding="utf-8"))
    declared = {metric["id"]: metric for metric in manifest["overview"]["metrics"]}
    assert set(declared) == set(worker_mod._OVERVIEW_METRICS)
    # 「数据来源」分组名对齐《质量指标》的类型列（需求）
    assert manifest["overview"]["name"] == "需求"
    # 逐指标适配图表：计数只给数字卡；离散版本序列不含面积图；比率给仪表盘 / 进度条
    assert {mid: m["charts"] for mid, m in declared.items()} == {
        "requirements-total": ["stat"],
        "requirements-by-version": ["column", "bar", "line"],
        "requirement-change-rate": ["stat", "gauge", "progress"],
    }

    def metric(
        metric_id: str, version: str | None = "pv-quality", host_ctx: dict[str, Any] = host
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"_host": host_ctx, "metric": metric_id}
        if version:
            payload["projectVersionId"] = version
        return rt.handle_invoke("overview/metric", payload)

    # 空库：计数为 0、比率没有分母（total = null）、序列没有点
    assert metric("requirements-total") == {"ok": True, "format": "number", "value": 0, "total": None}
    assert metric("requirement-change-rate") == {"ok": True, "format": "number", "value": 0, "total": None}
    assert metric("requirements-by-version") == {"ok": True, "format": "series", "points": []}

    def create(title: str, priority: str, version: str = "pv-quality") -> str:
        return store.create_requirement(
            tenant_id="t-1",
            project_id="p-quality",
            title=title,
            priority=priority,
            project_version_id=version,
            actor="u-1",
        )["id"]

    r1 = create("用户登录", "P0")
    create("找回密码", "P1")  # 变更率的「新增」分子
    r3 = create("导出报表", "P2")
    other = create("别的版本的需求", "P1", version="pv-other")
    orphan = create("清单外版本的需求", "P1", version="pv-orphan")
    # r1：变更标记确认（已生成用例）——活跃且无标记
    store.acknowledge_changes("t-1", "p-quality", [r1])
    # r3：直接归档（归档不打「已删除」标记；带「修改」标记的归档行在变更率里按变更计）
    store.batch_update_requirements("t-1", "p-quality", ids=[r3], action="archive", actor="u-1")
    # `other`：一条带「已删除」修订标记的归档行（文档升版对账打的那种标记；归档操作本身不打它）
    with store._lock, store._connect() as conn:  # noqa: SLF001 - 夹具：直接落一条带标记的行
        conn.execute("UPDATE requirements SET change_tag = 'deleted' WHERE id = ?", (other,))
        conn.execute("UPDATE requirements SET archived = 1 WHERE id = ?", (other,))

    # 需求总数：活跃需求点，归档行（r3 / other）不计；versionId 收窄范围
    assert metric("requirements-total") == {"ok": True, "format": "number", "value": 2, "total": None}
    assert metric("requirements-total", version=None)["value"] == 3  # + 孤儿版本 1 条
    assert metric("requirements-total", version="pv-other")["value"] == 0

    # 需求变更率：分子 = 范围内仍带变更标记的需求点（pv-quality：r2 新增；pv-other：other 已删除）；
    # 分母恒为全部版本活跃需求点总数（3），不随版本范围收窄
    assert metric("requirement-change-rate") == {"ok": True, "format": "number", "value": 33, "total": 100}
    # 全部版本：新增 2（r2 + 孤儿）+ 已删除 1（other）= 3 ÷ 活跃 3
    assert metric("requirement-change-rate", version=None)["value"] == 100
    assert metric("requirement-change-rate", version="pv-other") == {
        "ok": True,
        "format": "number",
        "value": 33,
        "total": 100,
    }

    # 每个版本的需求数（跨版本 series）：没注入版本清单时以版本 id 作标签（单测直调形态）；
    # worker 没有版本注册表，只出「有活跃需求行的版本」——空版本 0 点靠宿主清单给
    series = metric("requirements-by-version", version=None)
    assert series["format"] == "series"
    assert {(point["label"], point["value"]) for point in series["points"]} == {
        ("pv-quality", 2),
        ("pv-orphan", 1),  # pv-other 唯一需求已归档：无活跃行、无清单时不出 0 点
    }
    # 注入清单：按宿主顺序出点、版本名作标签；清单外（pv-orphan）并进「其它版本」，合计仍等于总数
    host_versions = {
        **host,
        "projectVersions": [
            {"id": "pv-quality", "name": "V1.0"},
            {"id": "pv-other", "name": "V2.0"},
        ],
    }
    assert metric("requirements-by-version", version=None, host_ctx=host_versions)["points"] == [
        {"label": "V1.0", "value": 2},
        {"label": "V2.0", "value": 0},
        {"label": "其它版本", "labelEn": "Other versions", "value": 1},
    ]
    # 宿主清单里多出的空版本（还没有需求）也占一个 0 点，顺序照抄宿主
    host_versions_full = {
        **host,
        "projectVersions": [
            {"id": "pv-other", "name": "V2.0"},
            {"id": "pv-quality", "name": "V1.0"},
            {"id": "pv-empty", "name": "V3.0"},
        ],
    }
    assert metric("requirements-by-version", version=None, host_ctx=host_versions_full)["points"] == [
        {"label": "V2.0", "value": 0},
        {"label": "V1.0", "value": 2},
        {"label": "V3.0", "value": 0},
        {"label": "其它版本", "labelEn": "Other versions", "value": 1},
    ]
    assert orphan  # 孤儿需求已计入上面的「其它版本」

    # 每条声明指标的载荷格式与清单一致；带分母的比率只回分子（total = null），由宿主合成
    for metric_id, spec in declared.items():
        payload = metric(metric_id)
        assert payload["format"] == spec["format"], metric_id
        if spec["format"] == "number":
            assert isinstance(payload["value"], int) and payload["total"] in (None, 100), metric_id
        elif spec["format"] == "series":
            assert payload["points"] and all({"label", "value"} <= set(point) for point in payload["points"])

def test_requirements_list_server_sort_whitelist_directions_and_pagination(tmp_path: Path) -> None:
    """requirements/list 服务端排序：白名单、双向、默认回落与跨页稳定（含 tiebreaker）。"""
    _parser, _diff, _ai_prompts, store_mod = _load_plugin_modules()
    worker_mod = _load_worker_module()
    store = store_mod.RequirementsStore(tmp_path / "req-sort")
    rt = worker_mod.RequirementsRuntime(store)
    host = {"tenantId": "t-1", "projectId": "p-sort", "userId": "u-1", "userDisplayName": "Tester"}

    def add(title: str, priority: str, owner: str, pv_name: str) -> dict[str, Any]:
        return store.create_requirement(
            tenant_id="t-1",
            project_id="p-sort",
            title=title,
            priority=priority,
            owner=owner,
            project_version_name=pv_name,
            actor="u",
        )

    r1 = add("Zeta", "P2", "zoe", "v2")
    r2 = add("alpha", "P0", "amy", "v3")
    r3 = add("middle", "P1", "bob", "v1")
    r4 = add("alpha", "P0", "carol", "v4")
    r5 = add("delta", "P2", "dave", "v5")
    rows = [r1, r2, r3, r4, r5]
    with sqlite3.connect(store.db_path) as conn:
        for index, row in enumerate(rows, start=1):
            updated = f"2026-01-{6 - index:02d}T00:00:00Z"
            created = f"2026-01-{index:02d}T00:00:00Z"
            conn.execute(
                "UPDATE requirements SET updated_at = ?, created_at = ? WHERE id = ?",
                (updated, created, row["id"]),
            )
        conn.commit()

    def ids(**payload: Any) -> list[str]:
        res = rt.handle_invoke("requirements/list", {"_host": host, "pageSize": 50, **payload})
        assert res["ok"] is True, res
        return [item["id"] for item in res["items"]]

    default_ids = [row["id"] for row in rows]
    title_asc = sorted(rows, key=lambda r: (str(r["title"]).lower(), r["id"]))
    title_desc = sorted(
        rows, key=lambda r: (str(r["title"]).lower(), r["id"]), reverse=True
    )
    assert ids() == default_ids
    # 白名单外的字段 / 非法方向回落默认排序（updated_at 倒序）。
    assert ids(sortBy="not_a_column", sortDir="asc") == default_ids
    assert ids(sortBy="title; DROP TABLE requirements", sortDir="desc") == default_ids
    assert ids(sortBy="title", sortDir="sideways") == [row["id"] for row in title_desc]
    assert ids(sortBy="title", sortDir="asc") == [row["id"] for row in title_asc]
    assert ids(sortBy="title", sortDir="desc") == [row["id"] for row in title_desc]
    assert ids(sortBy="priority", sortDir="asc") == [
        row["id"] for row in sorted(rows, key=lambda r: (str(r["priority"]), r["id"]))
    ]
    assert ids(sortBy="priority", sortDir="desc") == [
        row["id"]
        for row in sorted(
            rows, key=lambda r: (str(r["priority"]), r["id"]), reverse=True
        )
    ]
    assert ids(sortBy="owner", sortDir="asc") == [
        row["id"] for row in sorted(rows, key=lambda r: (str(r["owner"]).lower(), r["id"]))
    ]
    assert ids(sortBy="ver", sortDir="asc") == [
        row["id"]
        for row in sorted(
            rows, key=lambda r: (str(r["projectVersionName"]).lower(), r["id"])
        )
    ]
    assert ids(sortBy="updated", sortDir="asc") == [r5["id"], r4["id"], r3["id"], r2["id"], r1["id"]]
    assert ids(sortBy="updated", sortDir="desc") == default_ids
    assert ids(sortBy="code", sortDir="desc") == list(reversed(default_ids))

    # 排序发生在 LIMIT/OFFSET 之前：逐页拼接等于整表顺序，重复同名行由 id tiebreaker 稳定分页。
    expected = [row["id"] for row in title_asc]
    collected: list[str] = []
    for page in (1, 2, 3):
        res = rt.handle_invoke(
            "requirements/list",
            {"_host": host, "sortBy": "title", "sortDir": "asc", "page": page, "pageSize": 2},
        )
        assert res["ok"] is True and res["total"] == 5
        collected.extend(item["id"] for item in res["items"])
    assert collected == expected and len(set(collected)) == 5


# ---------- batch module counts (host project list, WHTEST-2504) ----------


def test_overview_counts_matches_overview_and_trusts_only_the_host_list(tmp_path: Path) -> None:
    """批量模块数（项目列表取数）：与逐项目 ``overview`` 的 moduleCount 同口径（全部项目版本、未删除模块）；
    项目清单只认宿主经 ``_host.projectIds`` 注入的那一份。"""
    import yaml

    _parser, _diff, _ai_prompts, store_mod = _load_plugin_modules()
    worker_mod = _load_worker_module()
    store = store_mod.RequirementsStore(tmp_path / "req-counts")
    rt = worker_mod.RequirementsRuntime(store)

    def host(project_id: str, tenant_id: str = "t-1") -> dict[str, Any]:
        return {"tenantId": tenant_id, "projectId": project_id, "userId": "u-1", "userDisplayName": "Tester"}

    def import_doc(project_id: str, name: str, tenant_id: str = "t-1") -> str:
        res = rt.handle_invoke(
            "documents/import",
            {
                "_host": host(project_id, tenant_id),
                "filename": f"{name}.md",
                "fileBase64": base64.b64encode(f"# {name}\n正文。\n".encode()).decode("ascii"),
                "name": name,
                "autoSplitModules": False,
                "autoSplitRequirements": False,
            },
        )
        assert res["ok"] is True, res
        return res["document"]["id"]

    def add_modules(doc_id: str, project_id: str, tenant_id: str, *, live: int, deleted: int) -> None:
        now = datetime.now(UTC).isoformat(timespec="seconds")
        rows = [
            (
                f"mod-{doc_id}-{index}", tenant_id, project_id, doc_id, f"模块 {index}", "", index,
                "parsed", 100, "", "", "", 1 if index >= live else 0, "", now, now,
            )
            for index in range(live + deleted)
        ]
        with store._connect() as conn:
            conn.executemany(
                "INSERT INTO modules (id, tenant_id, project_id, document_id, name, description, sort_order, "
                "source, confidence, doc_version_id, project_version_id, first_doc_version_id, deleted, "
                "deleted_at_doc_version_id, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                rows,
            )

    doc_a1 = import_doc("p-counts-a", "A1")
    doc_a2 = import_doc("p-counts-a", "A2")
    import_doc("p-counts-b", "B1")  # 有文档、没有模块
    other_tenant_doc = import_doc("p-counts-a", "other", tenant_id="t-2")
    add_modules(doc_a1, "p-counts-a", "t-1", live=3, deleted=1)
    add_modules(doc_a2, "p-counts-a", "t-1", live=2, deleted=0)
    add_modules(other_tenant_doc, "p-counts-a", "t-2", live=9, deleted=0)

    assert store.get_overview("t-1", "p-counts-a")["moduleCount"] == 5
    assert rt.handle_invoke("overview", {"_host": host("p-counts-a")})["moduleCount"] == 5
    assert store.module_counts("t-1", ["p-counts-a", "p-counts-b", "p-missing"]) == {
        "p-counts-a": 5,
        "p-counts-b": 0,
        "p-missing": 0,
    }
    assert store.module_counts("t-1", []) == {}
    assert store.module_counts("t-2", ["p-counts-a"]) == {"p-counts-a": 9}

    # 清单去空白、去重；没有文档的项目答 0。
    listed = rt.handle_invoke(
        "overview/counts",
        {
            "_host": {
                **host("p-counts-a"),
                "projectIds": ["p-counts-b", " p-counts-a ", "p-counts-a", "", "p-missing"],
            }
        },
    )
    assert listed == {"ok": True, "counts": {"p-counts-b": 0, "p-counts-a": 5, "p-missing": 0}}
    # 空清单就是没有项目：不回落到当前项目（那个项目可能正是没被授权的）。
    assert rt.handle_invoke("overview/counts", {"_host": {**host("p-counts-a"), "projectIds": []}}) == {
        "ok": True,
        "counts": {},
    }
    # 页面直调没有清单：按当前项目作答；业务载荷里的 projectIds 不是鉴权来源，不认。
    assert rt.handle_invoke("overview/counts", {"_host": host("p-counts-b")}) == {
        "ok": True,
        "counts": {"p-counts-b": 0},
    }
    forged = rt.handle_invoke(
        "overview/counts", {"_host": host("p-counts-b"), "projectIds": ["p-counts-a"]}
    )
    assert forged == {"ok": True, "counts": {"p-counts-b": 0}}
    # 没有项目上下文也没有清单：与其它动作一样拒绝。
    refused = rt.handle_invoke("overview/counts", {"_host": {"tenantId": "t-1", "projectId": ""}})
    assert refused == {"ok": False, "code": "project_required", "message": "缺少有效的项目上下文。"}
    # 超过单次上限：按输入错误拒绝（宿主按同一上限分批）。
    too_many = rt.handle_invoke(
        "overview/counts",
        {"_host": {**host("p-counts-a"), "projectIds": [f"p-{i}" for i in range(worker_mod.MAX_COUNT_PROJECTS + 1)]}},
    )
    assert too_many["ok"] is False and too_many["code"] == "too_many_projects"

    assert "overview/counts" in worker_mod.REGISTERED_ACTIONS
    manifest = yaml.safe_load((REQ_PLUGIN_DIR / "wharttest.plugin.yaml").read_text(encoding="utf-8"))
    assert manifest["entry"]["actionPermissions"]["overview/counts"] == "project.view"
