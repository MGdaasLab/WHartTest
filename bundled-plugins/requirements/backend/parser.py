"""Real document parsers for .docx, .pdf, .md, and .txt requirement files."""

from __future__ import annotations

import hashlib
import io
import posixpath
import re
import xml.etree.ElementTree as ET
import zipfile
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

MAX_FILE_BYTES = 20 * 1024 * 1024  # 20 MB
MAX_XML_UNCOMPRESSED_BYTES = 30 * 1024 * 1024
MAX_ZIP_MEMBERS = 2000
MAX_PDF_PAGES = 500
MAX_MEDIA_IMAGES = 60
MAX_SINGLE_IMAGE_BYTES = 4 * 1024 * 1024
MAX_TOTAL_MEDIA_BYTES = 16 * 1024 * 1024
ALLOWED_EXTENSIONS = frozenset({".docx", ".pdf", ".md", ".markdown", ".txt"})

_W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_W = f"{{{_W_NS}}}"
_A_NS = "http://schemas.openxmlformats.org/drawingml/2006/main"
_A = f"{{{_A_NS}}}"
_R_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_R = f"{{{_R_NS}}}"
_V_NS = "urn:schemas-microsoft-com:vml"
_V = f"{{{_V_NS}}}"

_ATX_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")
_FENCE_RE = re.compile(r"^\s*(```|~~~)")
_BULLET_RE = re.compile(r"^\s*(?:[-*+•▪●]|\d+[.)、])\s+(.+)$")
_TXT_HEADING_PATTERNS: tuple[tuple[int, re.Pattern[str]], ...] = (
    (1, re.compile(r"^第[一二三四五六七八九十百0-9]+[章节部分篇]\s*[:：.\-—]?\s*(.+)$")),
    (1, re.compile(r"^[一二三四五六七八九十]+[、.]\s*(.+)$")),
    (3, re.compile(r"^(\d+\.\d+\.\d+)\s+(.+)$")),
    (2, re.compile(r"^(\d+\.\d+)\s+(.+)$")),
    (1, re.compile(r"^(\d+)[.、]\s+([^\d].+)$")),
)
_PRIORITY_P0_RE = re.compile(r"(?:\bP0\b|紧急|最高优先级|核心阻断)", re.IGNORECASE)
_PRIORITY_P2_RE = re.compile(r"(?:\bP2\b|低优先级|可选|后续优化)", re.IGNORECASE)
_AC_MARKER_RE = re.compile(r"^(?:验收标准|验收条件|预期结果|acceptance\s+criteria|ac)\s*[:：]?\s*$", re.IGNORECASE)


class DocumentParseError(Exception):
    """Structured document parsing failure."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass
class ParsedDocument:
    """Normalized parsing result shared across all supported formats."""

    filename: str
    ext: str
    file_size: int
    text: str
    sections: list[dict[str, Any]] = field(default_factory=list)
    modules: list[dict[str, Any]] = field(default_factory=list)
    stats: dict[str, Any] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    media: list[dict[str, Any]] = field(default_factory=list)

    def to_outline_dict(self) -> dict[str, Any]:
        return {
            "sections": self.sections,
            "modules": self.modules,
            "stats": self.stats,
            "warnings": self.warnings,
        }


def decode_text_bytes(raw: bytes) -> str:
    """Decode text bytes using UTF-8-SIG, UTF-8, GB18030, or Latin-1 fallback."""
    for enc in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            text = raw.decode(enc)
            return text.replace("\r\n", "\n").replace("\r", "\n")
        except UnicodeDecodeError:
            continue
    return raw.decode("latin-1", errors="replace").replace("\r\n", "\n").replace("\r", "\n")


def _clean_heading_text(raw: str) -> str:
    text = re.sub(r"\s+", " ", raw).strip()
    text = re.sub(r"^[*_`~]+|[*_`~]+$", "", text).strip()
    return text[:120]


def _detect_priority(text: str) -> str:
    if _PRIORITY_P0_RE.search(text):
        return "P0"
    if _PRIORITY_P2_RE.search(text):
        return "P2"
    return "P1"


_TRAILING_PRIORITY_RE = re.compile(r"(?:\s*[\[\(【（]?\bP[012]\b[\]\)】）]?)\s*$", re.IGNORECASE)
# Boilerplate (non-functional) chapters such as 修订记录 / 目录 / 引言 / 术语与缩写 / 项目背景.
# The short Chinese words (目录 / 背景 / 定义 …) must make up the *whole* heading (optionally prefixed by a
# generic qualifier like 项目 / 需求 and joined by 与 / 和): a bare substring match used to mis-flag deep
# functional headings such as "背景音乐设置" / "流程定义" / "商品目录浏览" as 非功能, which at H4 silently
# unchecked real modules on import (ONES WHTEST-910).
_BP_QUALIFIER = r"(?:项目|需求|业务|产品|系统|开发|建设|文档|相关|公共|编写|设计|测试|平台|方案|行业|公司|技术|客户|组织|本|该)"
_BP_TERM = r"(?:目录|术语|缩写|缩略语|词汇|名词|定义|背景|目的|范围|目标)(?:表|清单|列表)?"
_BP_WHOLE_RE = re.compile(
    rf"^{_BP_QUALIFIER}?{_BP_TERM}(?:[与和及、/\s]*{_BP_QUALIFIER}?{_BP_TERM})*$"
)
# Generic document suffixes (修订记录表 / 版本历史记录 / 变更记录说明 / 参考资料清单) and background
# qualifiers (行业 / 公司 / 技术背景) are still whole-heading matches, so functional headings such as
# 版本历史对比 stay functional (WHTEST-1101, the trade-off side of WHTEST-910).
_BP_EXACT_RE = re.compile(
    r"^(?:修订记录|修改记录|变更记录|版本历史|版本记录|版本演进|文档历史|文档说明|编写目的|名词解释|参考资料|参考文献)"
    r"(?:表|清单|说明|记录)?"
    r"(?:[（(][^()]*[)）])?$"
)
_BP_PREFIX_RE = re.compile(r"^(?:附录|致谢|前言|引言)")
_BP_EN_RE = re.compile(
    r"(?:revision|changelog|change\s+log|table\s+of\s+contents|glossary|abbreviations|references|appendix|preface|introduction|^purpose$|^scope$)",
    re.IGNORECASE,
)
_HEADING_NUM_PREFIX_RE = re.compile(
    r"^(?:第[一二三四五六七八九十百千0-9]+[章节部分篇]"
    r"|[（(][一二三四五六七八九十]+[)）]"
    r"|[一二三四五六七八九十]+[、.．]"
    r"|[（(]?\d+(?:[.．]\d+)*[)）]?[.、．]?)\s*[:：.\-—]?\s*"
)
_TOC_STYLE_RE = re.compile(r"^(?:toc(?:\s*\d|\s+heading|\s*标题|\s*\d+\s*字符|$)|目录\s*\d*$)", re.IGNORECASE)
_TRIVIAL_CELL_RE = re.compile(r"^(?:无|暂无|暂无内容|none|n/a|-|--|—|/|\\)$", re.IGNORECASE)
_MD_TABLE_SEP_RE = re.compile(r"^\|\s*:?-{2,}:?\s*(?:\|\s*:?-{2,}:?\s*)*\|?$")
_MD_IMAGE_RE = re.compile(r"^!\[[^\]]*\]\([^)]+\)$")


def _detect_image_mime(raw: bytes) -> str | None:
    """Validate raster image magic bytes (fail-closed against SVG/HTML/arbitrary binaries)."""
    if len(raw) < 12:
        return None
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if raw.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if raw.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp"
    return None


def _is_toc_style_name(name: str) -> bool:
    return bool(_TOC_STYLE_RE.match((name or "").strip()))


def _is_docx_toc_paragraph(p_el: ET.Element, style_name: str, style_id: str) -> bool:
    """Detect Word Table-of-Contents entries so page-number TOC rows never become fake headings."""
    if _is_toc_style_name(style_name) or _is_toc_style_name(style_id):
        return True
    for instr in p_el.findall(f".//{_W}instrText"):
        txt = (instr.text or "").upper()
        if "PAGEREF" in txt or "TOC " in txt or txt.strip() == "TOC":
            return True
    for fld in p_el.findall(f".//{_W}fldSimple"):
        instr_attr = (fld.attrib.get(f"{_W}instr") or "").upper()
        if "PAGEREF" in instr_attr or "TOC" in instr_attr:
            return True
    return False


def _strip_priority_tag(title: str) -> str:
    cleaned = _TRAILING_PRIORITY_RE.sub("", title).strip()
    return cleaned if len(cleaned) >= 2 else title


def _strip_heading_numbering(title: str) -> str:
    """Drop a leading chapter number ("1.2" / "第3章" / "一、") so level headings compare by wording."""
    text = (title or "").strip()
    stripped = _HEADING_NUM_PREFIX_RE.sub("", text, count=1).strip()
    return stripped or text


def _is_boilerplate_heading(title: str) -> bool:
    text = _strip_heading_numbering(title)
    return bool(
        _BP_PREFIX_RE.match(text)
        or _BP_EXACT_RE.match(text)
        or _BP_WHOLE_RE.match(text)
        or _BP_EN_RE.search(text)
    )


def _parse_docx_styles(zf: zipfile.ZipFile) -> dict[str, tuple[str, int]]:
    """Map OOXML styleId -> (styleName, headingLevel 0..6)."""
    mapping: dict[str, tuple[str, int]] = {}
    if "word/styles.xml" not in zf.namelist():
        return mapping
    raw = zf.read("word/styles.xml")
    if len(raw) > MAX_XML_UNCOMPRESSED_BYTES:
        raise DocumentParseError("docx_xml_too_large", "Word 样式文件体积过大，已拒绝解析。")
    try:
        root = ET.fromstring(raw)
    except ET.ParseError:
        return mapping

    for style in root.findall(f".//{_W}style"):
        sid = style.attrib.get(f"{_W}styleId", "").strip()
        if not sid:
            continue
        name_el = style.find(f"{_W}name")
        sname = name_el.attrib.get(f"{_W}val", "").strip() if name_el is not None else sid
        level = 0
        outline_el = style.find(f".//{_W}outlineLvl")
        if outline_el is not None:
            try:
                lvl = int(outline_el.attrib.get(f"{_W}val", "9"))
                if 0 <= lvl <= 5:
                    level = lvl + 1
            except ValueError:
                pass
        if level == 0:
            level = _heading_level_from_style_name(sname) or _heading_level_from_style_name(sid)
        mapping[sid] = (sname, level)
    return mapping


def _heading_level_from_style_name(name: str) -> int:
    low = name.strip().lower()
    if _is_toc_style_name(low):
        return 0
    if low in ("title", "标题"):
        return 1
    m = re.match(r"^(?:heading|标题)\s*([1-6])$", low)
    if m:
        return int(m.group(1))
    m2 = re.match(r"^heading([1-6])$", low)
    if m2:
        return int(m2.group(1))
    return 0


def _parse_docx_image_rels(zf: zipfile.ZipFile) -> dict[str, str]:
    """Map OOXML relationship Id -> safe zip path under word/ for embedded images."""
    rels_path = "word/_rels/document.xml.rels"
    if rels_path not in zf.namelist():
        return {}
    try:
        raw = zf.read(rels_path)
        if len(raw) > MAX_XML_UNCOMPRESSED_BYTES:
            return {}
        root = ET.fromstring(raw)
    except ET.ParseError:
        return {}

    names_set = set(zf.namelist())
    mapping: dict[str, str] = {}
    for rel in root:
        if not rel.tag.endswith("Relationship"):
            continue
        rel_type = rel.attrib.get("Type", "")
        if "image" not in rel_type.lower():
            continue
        rid = rel.attrib.get("Id", "").strip()
        target = rel.attrib.get("Target", "").strip()
        if not rid or not target or target.startswith(("http://", "https://", "file:", "/")):
            continue
        norm = posixpath.normpath(posixpath.join("word", target))
        if not norm.startswith("word/") or ".." in norm.split("/"):
            continue
        if norm in names_set:
            mapping[rid] = norm
    return mapping


def _extract_docx_paragraph_image_rids(el: ET.Element) -> list[str]:
    rids: list[str] = []
    for node in el.iter():
        if node.tag == f"{_A}blip":
            rid = node.attrib.get(f"{_R}embed", "").strip()
            if rid:
                rids.append(rid)
        elif node.tag == f"{_V}imagedata":
            rid = node.attrib.get(f"{_R}id", "").strip()
            if rid:
                rids.append(rid)
    return rids


def _extract_docx_paragraph_text(p_el: ET.Element) -> str:
    parts: list[str] = []
    for node in p_el.iter():
        tag = node.tag
        if tag == f"{_W}t":
            if node.text:
                parts.append(node.text)
        elif tag == f"{_W}tab":
            parts.append("    ")
        elif tag in (f"{_W}br", f"{_W}cr"):
            parts.append("\n")
    return "".join(parts).strip()


def _extract_docx_table_markdown(
    tbl_el: ET.Element,
    resolve_image: Any | None = None,
) -> tuple[list[str], list[str]]:
    rows: list[list[str]] = []
    table_images: list[str] = []
    for tr in tbl_el.findall(f"{_W}tr"):
        cells: list[str] = []
        for tc in tr.findall(f"{_W}tc"):
            cell_lines = [
                _extract_docx_paragraph_text(p)
                for p in tc.findall(f"{_W}p")
            ]
            if resolve_image is not None:
                for p in tc.findall(f"{_W}p"):
                    for rid in _extract_docx_paragraph_image_rids(p):
                        img_md = resolve_image(rid)
                        if img_md:
                            table_images.append(img_md)
            cell_text = " / ".join(line for line in cell_lines if line)
            cell_text = cell_text.replace("|", "\\|").replace("\n", " ").strip()
            cells.append(cell_text)
        if any(cells):
            rows.append(cells)
    if not rows:
        return [], table_images
    width = max(len(r) for r in rows)
    normalized = [r + [""] * (width - len(r)) for r in rows]
    out = [
        "| " + " | ".join(normalized[0]) + " |",
        "| " + " | ".join("---" for _ in range(width)) + " |",
    ]
    for row in normalized[1:]:
        out.append("| " + " | ".join(row) + " |")
    return out, table_images


def _parse_docx(raw: bytes) -> tuple[str, dict[str, Any], list[str], list[dict[str, Any]]]:
    if not zipfile.is_zipfile(io.BytesIO(raw)):
        raise DocumentParseError("invalid_docx", "文件不是有效的 .docx（OOXML ZIP）格式。")
    warnings: list[str] = []
    media_items: list[dict[str, Any]] = []
    media_by_sha: dict[str, dict[str, Any]] = {}
    rid_to_md: dict[str, str] = {}
    total_media_bytes = 0

    try:
        with zipfile.ZipFile(io.BytesIO(raw), "r") as zf:
            infos = zf.infolist()
            if len(infos) > MAX_ZIP_MEMBERS:
                raise DocumentParseError("docx_too_many_entries", "Word 文档内部文件数超出安全限制。")
            total_uncompressed = sum(max(0, info.file_size) for info in infos)
            if total_uncompressed > MAX_XML_UNCOMPRESSED_BYTES * 2:
                raise DocumentParseError("docx_decompressed_too_large", "Word 文档解压后体积超出安全限制。")
            if "word/document.xml" not in zf.namelist():
                raise DocumentParseError("invalid_docx", "Word 文档缺少 word/document.xml 正文。")
            doc_info = zf.getinfo("word/document.xml")
            if doc_info.file_size > MAX_XML_UNCOMPRESSED_BYTES:
                raise DocumentParseError("docx_xml_too_large", "Word 正文 XML 体积过大，已拒绝解析。")

            styles = _parse_docx_styles(zf)
            image_rels = _parse_docx_image_rels(zf)
            doc_xml = zf.read("word/document.xml")

            for rid, zip_path in image_rels.items():
                if len(media_items) >= MAX_MEDIA_IMAGES:
                    break
                info = zf.getinfo(zip_path)
                if info.file_size <= 0 or info.file_size > MAX_SINGLE_IMAGE_BYTES:
                    continue
                if total_media_bytes + info.file_size > MAX_TOTAL_MEDIA_BYTES:
                    continue
                img_bytes = zf.read(zip_path)
                mime = _detect_image_mime(img_bytes)
                if not mime:
                    continue
                sha = hashlib.sha256(img_bytes).hexdigest()
                fname = Path(zip_path).name
                if sha not in media_by_sha:
                    entry = {"sha256": sha, "mime": mime, "filename": fname, "bytes": img_bytes}
                    media_by_sha[sha] = entry
                    media_items.append(entry)
                    total_media_bytes += len(img_bytes)
                rid_to_md[rid] = f"![{fname}](plugin-media://{sha})"
    except zipfile.BadZipFile as exc:
        raise DocumentParseError("invalid_docx", "Word 文档已损坏，无法解压。") from exc

    try:
        root = ET.fromstring(doc_xml)
    except ET.ParseError as exc:
        raise DocumentParseError("invalid_docx_xml", "Word 正文 XML 格式损坏，无法解析。") from exc

    body = root.find(f"{_W}body")
    if body is None:
        return "", {"paragraphs": 0, "tables": 0, "headings": 0, "images": 0}, ["docx_empty_body"], []

    lines: list[str] = []
    paragraph_count = 0
    table_count = 0
    heading_count = 0
    skipped_toc = 0

    def _resolve_img(rid: str) -> str:
        return rid_to_md.get(rid, "")

    def _walk_blocks(parent: ET.Element) -> None:
        nonlocal paragraph_count, table_count, heading_count, skipped_toc
        for child in parent:
            if child.tag == f"{_W}sdt":
                gallery = child.find(f".//{_W}docPartGallery")
                if gallery is not None and "table of contents" in (gallery.attrib.get(f"{_W}val") or "").lower():
                    skipped_toc += 1
                    continue
                sdt_content = child.find(f"{_W}sdtContent")
                if sdt_content is not None:
                    _walk_blocks(sdt_content)
                continue

            if child.tag == f"{_W}p":
                sid = ""
                sname = ""
                level = 0
                is_list_item = False
                ppr = child.find(f"{_W}pPr")
                if ppr is not None:
                    pstyle = ppr.find(f"{_W}pStyle")
                    if pstyle is not None:
                        sid = pstyle.attrib.get(f"{_W}val", "").strip()
                        if sid in styles:
                            sname, level = styles[sid]
                        else:
                            sname = sid
                            level = _heading_level_from_style_name(sid)
                    if level == 0 and not _is_toc_style_name(sname):
                        outline = ppr.find(f"{_W}outlineLvl")
                        if outline is not None:
                            try:
                                lvl = int(outline.attrib.get(f"{_W}val", "9"))
                                if 0 <= lvl <= 5:
                                    level = lvl + 1
                            except ValueError:
                                pass
                    if ppr.find(f"{_W}numPr") is not None:
                        is_list_item = True

                if _is_docx_toc_paragraph(child, sname, sid):
                    skipped_toc += 1
                    continue

                text = _extract_docx_paragraph_text(child)
                img_mds = [md for rid in _extract_docx_paragraph_image_rids(child) if (md := _resolve_img(rid))]
                if not text and not img_mds:
                    continue

                if text:
                    # Drop standalone "目录" label right before TOC entries
                    if text.replace(" ", "") == "目录" and level == 0:
                        continue
                    paragraph_count += 1
                    if level > 0:
                        heading_count += 1
                        lines.append("")
                        lines.append(f"{'#' * min(level, 6)} {text.replace(chr(10), ' ')}")
                    elif is_list_item and not _BULLET_RE.match(text):
                        lines.append(f"- {text}")
                    else:
                        lines.append(text)
                if img_mds:
                    lines.append("")
                    lines.extend(img_mds)
                    lines.append("")
            elif child.tag == f"{_W}tbl":
                tbl_lines, tbl_imgs = _extract_docx_table_markdown(child, _resolve_img)
                if tbl_lines:
                    table_count += 1
                    lines.append("")
                    lines.extend(tbl_lines)
                    lines.append("")
                if tbl_imgs:
                    lines.extend(tbl_imgs)
                    lines.append("")

    _walk_blocks(body)

    rendered = "\n".join(lines).strip()
    if not rendered:
        warnings.append("empty_content")
    return rendered, {
        "paragraphs": paragraph_count,
        "tables": table_count,
        "headings": heading_count,
        "images": len(media_items),
        "skippedToc": skipped_toc,
    }, warnings, media_items


def _decode_pdf_literal(token: bytes) -> str:
    """Decode a PDF literal string `(...)` handling basic escapes."""
    out = bytearray()
    i = 0
    n = len(token)
    while i < n:
        ch = token[i]
        if ch == 92 and i + 1 < n:  # backslash
            nxt = token[i + 1]
            escapes = {ord("n"): 10, ord("r"): 13, ord("t"): 9, ord("b"): 8, ord("f"): 12}
            if nxt in escapes:
                out.append(escapes[nxt])
                i += 2
                continue
            if 48 <= nxt <= 55:
                oct_digits = token[i + 1 : i + 4]
                m = re.match(rb"^[0-7]{1,3}", oct_digits)
                if m:
                    out.append(int(m.group(0), 8) & 0xFF)
                    i += 1 + len(m.group(0))
                    continue
            out.append(nxt)
            i += 2
            continue
        out.append(ch)
        i += 1
    try:
        return out.decode("utf-8")
    except UnicodeDecodeError:
        return out.decode("latin-1", errors="replace")


def _extract_pdf_text_stdlib_fallback(raw: bytes) -> tuple[str, int, list[str]]:
    """Lightweight pure-Python PDF text extractor fallback when pypdf is unavailable."""
    chunks: list[str] = []
    stream_re = re.compile(rb"stream\r?\n(.*?)\r?\nendstream", re.DOTALL)
    literal_re = re.compile(rb"\((?:\\.|[^\\()])*\)")
    for match in stream_re.finditer(raw):
        stream_data = match.group(1)
        decoded = stream_data
        try:
            decoded = zlib.decompress(stream_data)
        except zlib.error:
            pass
        if b"Tj" not in decoded and b"TJ" not in decoded:
            continue
        line_parts: list[str] = []
        for lit in literal_re.finditer(decoded):
            text = _decode_pdf_literal(lit.group(0)[1:-1]).strip()
            if text:
                line_parts.append(text)
        if line_parts:
            chunks.append(" ".join(line_parts))
    page_count = max(1, len(re.findall(rb"/Type\s*/Page\b", raw)))
    warnings = ["pypdf_unavailable_used_fallback"]
    if not chunks:
        warnings.append("pdf_empty_or_scanned")
    return "\n".join(chunks), page_count, warnings


def _parse_pdf(raw: bytes) -> tuple[str, dict[str, Any], list[str]]:
    if not raw.lstrip().startswith(b"%PDF"):
        raise DocumentParseError("invalid_pdf", "文件不是有效的 PDF 格式。")
    warnings: list[str] = []
    try:
        import pypdf  # type: ignore[import-not-found]
    except ImportError:
        text, pages, fb_warnings = _extract_pdf_text_stdlib_fallback(raw)
        normalized = _promote_plain_text_headings(text)
        return normalized, {"pages": pages, "paragraphs": len([ln for ln in normalized.splitlines() if ln.strip()])}, fb_warnings

    try:
        reader = pypdf.PdfReader(io.BytesIO(raw))
    except Exception as exc:
        raise DocumentParseError("invalid_pdf", f"PDF 文件解析失败：{exc}") from exc

    if reader.is_encrypted:
        try:
            decrypt_res = reader.decrypt("")
            if not decrypt_res:
                raise DocumentParseError("pdf_encrypted", "PDF 文件已加密，请先解除密码保护后再上传。")
        except DocumentParseError:
            raise
        except Exception as exc:
            raise DocumentParseError("pdf_encrypted", "PDF 文件已加密，请先解除密码保护后再上传。") from exc

    total_pages = len(reader.pages)
    if total_pages > MAX_PDF_PAGES:
        warnings.append(f"pdf_truncated_pages:{MAX_PDF_PAGES}")
    page_limit = min(total_pages, MAX_PDF_PAGES)
    page_texts: list[str] = []
    for idx in range(page_limit):
        try:
            extracted = reader.pages[idx].extract_text() or ""
        except Exception:
            extracted = ""
        cleaned = extracted.replace("\r\n", "\n").replace("\r", "\n").strip()
        if cleaned:
            page_texts.append(cleaned)

    combined = "\n\n".join(page_texts).strip()
    if not combined:
        warnings.append("pdf_empty_or_scanned")
    normalized = _promote_plain_text_headings(combined)
    return normalized, {
        "pages": total_pages,
        "paragraphs": len([ln for ln in normalized.splitlines() if ln.strip()]),
    }, warnings


def _promote_plain_text_headings(text: str) -> str:
    """Convert numbered/chapter headings in plain text or PDF output to Markdown headings."""
    out: list[str] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            out.append("")
            continue
        if _ATX_HEADING_RE.match(line):
            out.append(line)
            continue
        matched = False
        if len(line) <= 72 and not line.endswith(("。", "，", ",", ";", "；")):
            for level, pattern in _TXT_HEADING_PATTERNS:
                m = pattern.match(line)
                if m:
                    heading_body = line
                    out.append(f"{'#' * level} {heading_body}")
                    matched = True
                    break
        if not matched:
            out.append(raw_line)
    return "\n".join(out)


def _extract_sections(md_text: str) -> list[dict[str, Any]]:
    """Extract hierarchical Markdown sections with exact line ranges."""
    lines = md_text.splitlines()
    headings: list[tuple[int, int, str]] = []  # (line_idx_0, level, title)
    in_fence = False

    i = 0
    while i < len(lines):
        line = lines[i]
        if _FENCE_RE.match(line):
            in_fence = not in_fence
            i += 1
            continue
        if not in_fence:
            m = _ATX_HEADING_RE.match(line)
            if m:
                headings.append((i, len(m.group(1)), _clean_heading_text(m.group(2))))
            elif (
                i + 1 < len(lines)
                and line.strip()
                and not line.lstrip().startswith(("#", "-", "*", ">", "|"))
                and re.match(r"^\s*(=+|-{3,})\s*$", lines[i + 1])
            ):
                lvl = 1 if lines[i + 1].strip().startswith("=") else 2
                headings.append((i, lvl, _clean_heading_text(line)))
                i += 2
                continue
        i += 1

    sections: list[dict[str, Any]] = []
    for idx, (line_idx, level, title) in enumerate(headings):
        end_idx = len(lines)
        for next_line, next_level, _ in headings[idx + 1 :]:
            if next_level <= level:
                end_idx = next_line
                break
        body_lines = lines[line_idx + 1 : end_idx]
        body_text = "\n".join(body_lines).strip()
        # Direct body (before first sub-heading)
        direct_end = headings[idx + 1][0] if idx + 1 < len(headings) else len(lines)
        direct_text = "\n".join(lines[line_idx + 1 : min(end_idx, direct_end)]).strip()
        preview = re.sub(r"\s+", " ", direct_text or body_text)[:180]
        sections.append(
            {
                "id": f"sec-{idx + 1}",
                "level": level,
                "title": title,
                "lineStart": line_idx + 1,
                "lineEnd": end_idx,
                "charCount": len(body_text),
                "preview": preview,
                "_body": body_text,
                "_directBody": direct_text,
            }
        )
    return sections


def _parse_acceptance_criteria(body: str) -> tuple[str, list[str]]:
    """Split body text into rich structured description and clean actionable acceptance criteria."""
    ac_items: list[str] = []
    table_ac_items: list[str] = []
    narrative_candidates: list[str] = []
    in_ac = False

    for raw_line in body.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if _AC_MARKER_RE.match(line):
            in_ac = True
            continue
        if _ATX_HEADING_RE.match(line) or _MD_TABLE_SEP_RE.match(line) or _MD_IMAGE_RE.match(line):
            in_ac = False
            continue
        if line.startswith("|") and line.endswith("|"):
            cells = [c.strip() for c in line.strip("|").split("|")]
            if len(cells) >= 2:
                k, v = cells[0], " / ".join(c for c in cells[1:] if c)
                if k and v and k not in ("名称", "字段", "项目", "说明", "备注", "备注说明") and not _TRIVIAL_CELL_RE.match(v):
                    table_ac_items.append(f"{k}：{v}"[:220])
            continue
        bullet = _BULLET_RE.match(line)
        if bullet:
            item = bullet.group(1).strip()
            if item and not _TRIVIAL_CELL_RE.match(item):
                ac_items.append(item)
            continue
        if in_ac and not _TRIVIAL_CELL_RE.match(line):
            ac_items.append(line)
        elif not _TRIVIAL_CELL_RE.match(line) and len(line) >= 6:
            narrative_candidates.append(line)

    description = body.strip()
    if not ac_items:
        if table_ac_items:
            ac_items = table_ac_items[:8]
        elif narrative_candidates:
            ac_items = [ln for ln in narrative_candidates if len(ln) <= 160][:5]
    return description, ac_items[:12]


def _extract_modules_and_requirements(
    doc_stem: str,
    md_text: str,
    sections: list[dict[str, Any]],
    *,
    requested_module_level: int | None = None,
) -> tuple[list[dict[str, Any]], int | None]:
    """Derive deterministic candidate modules and requirements from real parsed structure."""
    if not sections:
        # Flat document with no headings: extract bullet/paragraph items into a default module
        lines = [ln.strip() for ln in md_text.splitlines() if ln.strip()]
        reqs: list[dict[str, Any]] = []
        for idx, line in enumerate(lines[:30], 1):
            bullet = _BULLET_RE.match(line)
            title = (bullet.group(1) if bullet else line)[:80].strip()
            if len(title) < 3:
                continue
            reqs.append(
                {
                    "title": title,
                    "description": line,
                    "acceptanceCriteria": [line] if len(line) <= 160 else [line[:160]],
                    "priority": _detect_priority(line),
                    "sourceRef": f"第 {idx} 段",
                }
            )
        if not reqs:
            return [], None
        return (
            [
                {
                    "name": doc_stem[:48] or "默认模块",
                    "description": f"由文档《{doc_stem}》正文结构自动解析",
                    "headingLevel": 1,
                    "lineStart": 1,
                    "lineEnd": len(md_text.splitlines()),
                    "boilerplate": False,
                    "confidence": 75,
                    "requirements": reqs,
                }
            ],
            1,
        )

    # Pick module heading level:
    # Honor explicit user choice when present in document; otherwise:
    # if there is only 1 functional (non-boilerplate) H1 and >=2 H2 headings (standard SRS layout
    # such as 目的/范围/参考资料/系统设计方案 -> 5.1/5.2/...), default to H2 so real business modules
    # show immediately; if there is exactly 1 H1 and >=1 H2, also use H2; otherwise shallowest level.
    levels = sorted({int(s["level"]) for s in sections})
    if requested_module_level is not None and requested_module_level in levels:
        module_level = requested_module_level
    else:
        h1_sections = [s for s in sections if s["level"] == 1]
        h2_count = sum(1 for s in sections if s["level"] == 2)
        non_bp_h1 = [s for s in h1_sections if not _is_boilerplate_heading(str(s["title"]))]
        if (len(h1_sections) == 1 and h2_count >= 1) or (len(non_bp_h1) == 1 and h2_count >= 2):
            module_level = 2
        else:
            module_level = levels[0]

    module_sections = [s for s in sections if s["level"] == module_level]
    if not module_sections:
        module_sections = sections[:1]

    modules: list[dict[str, Any]] = []

    for mod, mod_name, module_name in _assign_unique_module_names(module_sections, sections):
        mod_start = int(mod["lineStart"])
        mod_end = int(mod["lineEnd"])
        children = [
            s
            for s in sections
            if s["level"] > module_level and mod_start < int(s["lineStart"]) <= mod_end
        ]

        reqs: list[dict[str, Any]] = []
        if children:
            # Prefer immediate child level headings as requirement items
            child_level = min(int(c["level"]) for c in children)
            for child in [c for c in children if int(c["level"]) == child_level]:
                body = str(child.get("_body") or "")
                desc, ac = _parse_acceptance_criteria(body)
                raw_title = _clean_heading_text(str(child["title"]))[:80]
                if not raw_title:
                    continue
                priority = _detect_priority(f"{raw_title}\n{body}")
                title = _strip_priority_tag(raw_title)
                reqs.append(
                    {
                        "title": title,
                        "description": desc or title,
                        "acceptanceCriteria": ac,
                        "priority": priority,
                        "sourceRef": f"{mod_name} · L{child['lineStart']}",
                    }
                )
        else:
            # No child headings under this module: split bullets or keep section as one requirement
            body = str(mod.get("_directBody") or mod.get("_body") or "")
            bullets = [
                m.group(1).strip()
                for ln in body.splitlines()
                if (m := _BULLET_RE.match(ln.strip())) is not None
            ]
            if len(bullets) >= 2:
                for b_idx, item in enumerate(bullets[:25], 1):
                    title = item.split("：", 1)[0].split(":", 1)[0].strip()[:80] or item[:80]
                    reqs.append(
                        {
                            "title": title,
                            "description": item,
                            "acceptanceCriteria": [item],
                            "priority": _detect_priority(item),
                            "sourceRef": f"{mod_name} · #{b_idx}",
                        }
                    )
            elif body.strip():
                desc, ac = _parse_acceptance_criteria(body)
                reqs.append(
                    {
                        "title": mod_name[:80],
                        "description": desc or body[:500],
                        "acceptanceCriteria": ac,
                        "priority": _detect_priority(f"{mod_name}\n{body}"),
                        "sourceRef": f"{mod_name} · L{mod_start}",
                    }
                )

        modules.append(
            {
                "name": module_name,
                "description": str(mod.get("preview") or ""),
                "headingLevel": module_level,
                "lineStart": mod_start,
                "lineEnd": mod_end,
                "boilerplate": _is_boilerplate_heading(mod_name),
                "confidence": 92 if children else 84,
                "requirements": reqs,
            }
        )

    return modules, module_level


_MODULE_NAME_SEP = " / "
_MODULE_NAME_MAX = 60  # matches the module-name cap enforced by the store


def _assign_unique_module_names(
    module_sections: list[dict[str, Any]],
    sections: list[dict[str, Any]],
) -> list[tuple[dict[str, Any], str, str]]:
    """Return (section, heading text, module name) for every module section.

    Module names are the identity of a module within a document (AI split and new-version detection
    look modules up by name), so they must stay unique. Same-named headings are common at deep levels —
    Word auto-numbering never reaches the text, so every feature has a "功能描述" — and dropping all but
    the first silently lost whole chapters (ONES WHTEST-910). Every duplicate is kept instead: the first
    occurrence keeps the bare heading (so modules of documents imported before this fix stay recognised
    when a new version is uploaded) and later ones are told apart by their parent heading path
    ("用户信息管理 / 功能描述"), widening the path while names still clash and falling back to a numeric
    suffix only when the path itself repeats.
    """
    stack: list[tuple[int, str]] = []
    ancestors_by_section: dict[int, list[str]] = {}
    for sec in sections:
        while stack and stack[-1][0] >= int(sec["level"]):
            stack.pop()
        ancestors_by_section[id(sec)] = [title for _, title in reversed(stack)]
        stack.append((int(sec["level"]), _clean_heading_text(str(sec["title"]))[:48]))

    entries: list[tuple[dict[str, Any], str, list[str]]] = []
    for mod in module_sections:
        base = _clean_heading_text(str(mod["title"]))[:48]
        if base:
            entries.append((mod, base, ancestors_by_section.get(id(mod), [])))

    # Working names: the first heading keeps its bare text, repeats start as "<nearest ancestor> / <heading>".
    names: list[str] = []
    depths: list[int] = []
    seen_bases: set[str] = set()
    for _mod, base, anc in entries:
        if base.lower() in seen_bases and anc:
            names.append(f"{anc[0]}{_MODULE_NAME_SEP}{base}"[:_MODULE_NAME_MAX])
            depths.append(1)
        else:
            names.append(base)
            depths.append(0)
        seen_bases.add(base.lower())

    # Widen the path of every clashing group until all names differ or the ancestors run out; bare
    # first occurrences never change, so module names of already imported documents stay stable.
    while True:
        groups: dict[str, list[int]] = {}
        for idx, name in enumerate(names):
            groups.setdefault(name.lower(), []).append(idx)
        clashing = [idxs for idxs in groups.values() if len(idxs) > 1]
        if not clashing:
            break
        widened = False
        for idxs in clashing:
            for idx in idxs:
                anc = entries[idx][2]
                if 1 <= depths[idx] < len(anc):
                    depths[idx] += 1
                    path = [*reversed(anc[: depths[idx]]), entries[idx][1]]
                    names[idx] = _MODULE_NAME_SEP.join(path)[:_MODULE_NAME_MAX]
                    widened = True
        if not widened:
            break

    used: dict[str, int] = {}
    named: list[tuple[dict[str, Any], str, str]] = []
    for (mod, base, _anc), name in zip(entries, names, strict=True):
        seen = used.get(name.lower(), 0)
        used[name.lower()] = seen + 1
        if seen:
            suffix = f" ({seen + 1})"
            name = f"{name[:_MODULE_NAME_MAX - len(suffix)]}{suffix}"
        named.append((mod, base, name))
    return named


def parse_document_bytes(
    filename: str,
    raw: bytes,
    *,
    module_level: int | None = None,
) -> ParsedDocument:
    """Validate and parse uploaded .docx / .pdf / .md / .txt bytes into structured text & outline."""
    safe_name = Path(str(filename or "")).name.strip()
    if not safe_name:
        raise DocumentParseError("invalid_filename", "文件名不能为空。")
    ext = Path(safe_name).suffix.lower()
    if ext not in ALLOWED_EXTENSIONS:
        raise DocumentParseError(
            "unsupported_file_type",
            f"不支持的文件类型 {ext or '(无扩展名)'}，仅支持 .docx / .pdf / .md / .txt。",
        )
    if not raw:
        raise DocumentParseError("empty_file", "上传的文件为空，请选择有效的需求文档。")
    if len(raw) > MAX_FILE_BYTES:
        raise DocumentParseError("file_too_large", "单个需求文档不能超过 20 MB。")

    warnings: list[str] = []
    extra_stats: dict[str, Any] = {}
    media_items: list[dict[str, Any]] = []

    if ext in (".md", ".markdown"):
        text = decode_text_bytes(raw)
        extra_stats["paragraphs"] = len([ln for ln in text.splitlines() if ln.strip()])
        extra_stats["tables"] = len(re.findall(r"^\|.+\|\s*$", text, re.MULTILINE))
    elif ext == ".txt":
        raw_text = decode_text_bytes(raw)
        text = _promote_plain_text_headings(raw_text)
        extra_stats["paragraphs"] = len([ln for ln in text.splitlines() if ln.strip()])
    elif ext == ".docx":
        text, extra_stats, warnings, media_items = _parse_docx(raw)
    else:  # .pdf
        text, extra_stats, warnings = _parse_pdf(raw)

    raw_sections = _extract_sections(text)
    doc_stem = Path(safe_name).stem.strip() or safe_name
    modules, active_module_level = _extract_modules_and_requirements(
        doc_stem, text, raw_sections, requested_module_level=module_level
    )

    level_counts: dict[int, int] = {}
    for sec in raw_sections:
        lvl = int(sec["level"])
        level_counts[lvl] = level_counts.get(lvl, 0) + 1
    heading_levels = [
        {"level": lvl, "count": level_counts[lvl]} for lvl in sorted(level_counts)
    ]

    # Strip internal _body/_directBody fields from public outline
    public_sections = [
        {k: v for k, v in sec.items() if not k.startswith("_")}
        for sec in raw_sections
    ]
    stats = {
        "chars": len(text),
        "lines": len(text.splitlines()),
        "headings": len(public_sections),
        "modules": len(modules),
        "requirements": sum(len(m.get("requirements") or []) for m in modules),
        "headingLevels": heading_levels,
        "activeModuleLevel": active_module_level,
        **extra_stats,
    }
    return ParsedDocument(
        filename=safe_name,
        ext=ext,
        file_size=len(raw),
        text=text,
        sections=public_sections,
        modules=modules,
        stats=stats,
        warnings=warnings,
        media=media_items,
    )
