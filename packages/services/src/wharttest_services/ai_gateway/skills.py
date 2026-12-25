"""Installed Skills, multi-file Skill archive/folder imports, and SkillHub marketplace integration."""

from __future__ import annotations

import io
import os
import shutil
import stat
import tempfile
import time
import zipfile
from collections.abc import Mapping
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any
from uuid import uuid4

import yaml
from wharttest_contracts import ServiceError
from wharttest_contracts.auth import resolve_default_data_directory

from ..item_scope import (
    SCOPE_FILTER_ALL,
    VALID_ITEM_SCOPES,
    ensure_item_visible,
    ensure_item_writable,
    filter_visible_items,
    is_item_visible_to,
    item_scope_fields,
    normalize_scope_filter,
    resolve_item_scope,
    resolve_scope_change,
)
from ..skill_packages import (
    MISSING_SKILL_MD_CODE,
    derive_skill_id,
    extract_skill_archive,
    finalize_staged_skill_dir,
    find_skill_markdown,
    parse_skill_package_markdown,
    read_skill_bundle_bytes_for_sync,
    read_skill_package_file,
    summarize_skill_files,
    write_skill_entries,
)
from ..skillhub import (
    BASE_URL_ENV,
    DEFAULT_BASE_URL,
    RESERVED_SKILL_IDS,
    TOKEN_ENV,
    SkillHubClient,
    require_slug,
)
from .common import _now_local_iso

# 技能分类直接对 SkillHub 命名空间：slug 前缀（test--api-automation 的 test）就是分类 id。
# 没有命名空间（历史自建技能 / 老安装记录）统一归到 other。
_SKILL_OTHER_CATEGORY = "other"
_SKILL_OTHER_LABEL = "其它"

# Skill 行审批策略（WHTEST-1300）：工具审批清单里 skill:<id> 行的策略，归一成 allow / ask / deny；
# 未知策略按需审批处理（fail-closed，与前端 normalizePolicy 同口径）。
_SKILL_POLICY_ALIASES: dict[str, str] = {
    "自动通过": "allow",
    "allow": "allow",
    "需审批": "ask",
    "ask": "ask",
    "禁止": "deny",
    "deny": "deny",
}
_SKILL_RULE_KEY_PREFIX = "skill:"
_META_RULE_KEY_PREFIX = "__meta__:"
# 基座早期按关键词猜的 5 个分类，现在一律视为"没有命名空间"的老记录。
_LEGACY_SKILL_CATEGORIES = frozenset({"generation", "review", "analysis", "report", "knowledge"})
# 命名空间清单缓存时长：列表页不该每次请求都打一次远端；失败或空结果短退避 30s 以便快速恢复。
SKILLHUB_NAMESPACE_TTL_SECONDS = 600.0
SKILLHUB_NAMESPACE_FAIL_TTL_SECONDS = 30.0

# 技能包解压上限：挡住超大包与 zip 炸弹，正常 SKILL 技能包远小于这两个阈值。
MAX_SKILL_PACKAGE_FILES = 2000
MAX_SKILL_PACKAGE_UNCOMPRESSED_BYTES = 100 * 1024 * 1024


def _replace_dir_atomically(staging: Path, target: Path) -> None:
    """使用备份目录原子替换目标目录；若重命名失败则自动回滚旧目录。"""
    backup: Path | None = None
    if target.exists():
        backup = target.parent / f".bak-{target.name}-{uuid4().hex[:8]}"
        target.rename(backup)
    try:
        staging.rename(target)
    except BaseException:
        if backup is not None and backup.exists() and not target.exists():
            backup.rename(target)
        raise
    if backup is not None and backup.exists():
        shutil.rmtree(backup, ignore_errors=True)


def _write_local_skill_dir(root: Path, sid: str, markdown_text: str) -> Path:
    """将本地 SKILL.md 写入 staging 目录并原子落盘，防止部分写入或越界路径。"""
    try:
        root.mkdir(parents=True, exist_ok=True)
        root_resolved = root.resolve()
        target = (root / sid).resolve()
    except OSError as exc:
        raise ServiceError("invalid_skill_id", f"非法的 Skill ID: {sid!r}", http_status=400) from exc
    if target == root_resolved or target.parent != root_resolved:
        raise ServiceError("invalid_skill_id", f"非法的 Skill ID: {sid!r}", http_status=400)
    try:
        staging = Path(tempfile.mkdtemp(prefix=f".staging-{sid[:40]}-", dir=root))
    except OSError as exc:
        raise ServiceError("skill_storage_error", "创建技能临时目录失败，请检查 Skill ID。", http_status=400) from exc
    try:
        (staging / "SKILL.md").write_text(markdown_text, encoding="utf-8")
        _replace_dir_atomically(staging, target)
    except OSError as exc:
        raise ServiceError("skill_storage_error", "技能文件落盘失败，请检查存储目录权限。", http_status=400) from exc
    finally:
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)
    return target / "SKILL.md"


def _mask_skillhub_token(token: str) -> str:
    """令牌掩码：只保留前 3 位与末 4 位，短令牌直接全部打码。"""
    text = (token or "").strip()
    if not text:
        return ""
    if len(text) <= 8:
        return "•" * 6
    return f"{text[:3]}••••••{text[-4:]}"


def _skillhub_tags(raw: Any) -> list[str]:
    """把 SkillHub 的 tags（当前是 {} 形式的对象，也可能是数组/字符串）归一成字符串数组。"""
    if isinstance(raw, dict):
        values: list[str] = []
        for key, value in raw.items():
            if isinstance(value, str) and value.strip():
                values.append(value.strip())
            elif key:
                values.append(str(key))
        return values
    if isinstance(raw, list | tuple):
        return [str(item).strip() for item in raw if str(item).strip()]
    if isinstance(raw, str) and raw.strip():
        return [raw.strip()]
    return []


def _namespace_of(slug: str) -> str:
    """技能 slug 的命名空间前缀；没有 namespace-- 前缀时归到 other。"""
    prefix, separator, _ = slug.partition("--")
    return prefix if separator and prefix else _SKILL_OTHER_CATEGORY


def _skill_category_id(record: dict[str, Any]) -> str:
    """已安装记录的分类 id：命名空间 slug；老记录（历史 5 分类 / 空值）归到 other。"""
    raw = str(record.get("category") or "").strip()
    if not raw or raw in _LEGACY_SKILL_CATEGORIES:
        return _SKILL_OTHER_CATEGORY
    return raw


def _skill_category_label(category_id: str, labels: dict[str, str]) -> str:
    if category_id == _SKILL_OTHER_CATEGORY:
        return _SKILL_OTHER_LABEL
    return labels.get(category_id) or category_id


def _build_skill_categories(
    items: list[dict[str, Any]], labels: dict[str, str]
) -> list[dict[str, Any]]:
    """按分类聚合计数：all 永远排第一，其余按 count 降序（同数量按中文名排序）。"""
    counts: dict[str, int] = {}
    for item in items:
        category_id = str(item.get("category") or _SKILL_OTHER_CATEGORY)
        counts[category_id] = counts.get(category_id, 0) + 1
    ordered = sorted(
        counts.items(),
        key=lambda pair: (-pair[1], _skill_category_label(pair[0], labels)),
    )
    return [
        {"id": "all", "label": "全部", "count": len(items)},
        *[
            {"id": category_id, "label": _skill_category_label(category_id, labels), "count": count}
            for category_id, count in ordered
        ],
    ]


def _parse_skill_markdown(text: str, path: Path) -> Any:
    """SKILL.md 解析走 packages/ai 的唯一实现（延迟导入：services 不硬依赖 wharttest-ai）。"""
    from wharttest_ai import parse_skill_markdown

    return parse_skill_markdown(text, path=path)


def _extract_skill_zip(package: bytes, dest: Path) -> None:
    """安全解压技能包：只接受包内相对路径，拒绝绝对路径 / .. 穿越 / 符号链接。"""
    from . import MAX_SKILL_PACKAGE_FILES as _max_files
    from . import MAX_SKILL_PACKAGE_UNCOMPRESSED_BYTES as _max_bytes

    try:
        archive = zipfile.ZipFile(io.BytesIO(package))
    except zipfile.BadZipFile as exc:
        raise ServiceError(
            "skill_package_invalid",
            "SkillHub 返回的技能包不是有效的 zip 文件，已拒绝安装。",
            http_status=400,
        ) from exc
    total_bytes = 0
    with archive:
        infos = archive.infolist()
        if len(infos) > _max_files:
            raise ServiceError(
                "skill_package_too_large",
                f"技能包文件数超过 {_max_files} 个上限，已拒绝安装。",
                http_status=400,
            )
        for info in infos:
            pure = PurePosixPath(info.filename.replace("\\", "/"))
            if (
                not pure.parts
                or pure.is_absolute()
                or ".." in pure.parts
                or ":" in pure.parts[0]
            ):
                raise ServiceError(
                    "skill_package_unsafe",
                    f"技能包内路径不安全（{info.filename!r}），已拒绝安装。",
                    http_status=400,
                )
            if stat.S_ISLNK(info.external_attr >> 16):
                raise ServiceError(
                    "skill_package_unsafe",
                    f"技能包内包含符号链接（{info.filename!r}），已拒绝安装。",
                    http_status=400,
                )
            # SkillHub 打出来的包里常带 __pycache__/*.pyc：属于本地编译缓存，不落盘。
            if "__pycache__" in pure.parts or pure.suffix == ".pyc":
                continue
            if info.is_dir():
                continue
            if total_bytes + max(info.file_size, 0) > _max_bytes:
                raise ServiceError(
                    "skill_package_too_large",
                    "技能包解压后体积超过 100MB 上限，已拒绝安装。",
                    http_status=400,
                )
            out = dest.joinpath(*pure.parts)
            out.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(info) as src, out.open("wb") as handle:
                while True:
                    chunk = src.read(65536)
                    if not chunk:
                        break
                    total_bytes += len(chunk)
                    if total_bytes > _max_bytes:
                        raise ServiceError(
                            "skill_package_too_large",
                            "技能包解压后体积超过 100MB 上限，已拒绝安装。",
                            http_status=400,
                        )
                    handle.write(chunk)


def _find_skill_markdown(root: Path) -> Path | None:
    """在解压结果里找 SKILL.md：优先层级最浅的那个（很多技能包会多套一层目录）。"""
    candidates = [p for p in root.rglob("*") if p.is_file() and p.name.lower() == "skill.md"]
    if not candidates:
        return None
    candidates.sort(key=lambda p: (len(p.relative_to(root).parts), str(p)))
    return candidates[0]


_SKILL_NOT_FOUND_CODE = "skill_not_found"
_SKILL_NOT_FOUND_MESSAGE = "技能不存在或已卸载。"
# 按 ID 新建 / 导入时，ID 命中了当前用户看不到的记录。Skill ID 是全局唯一命名空间，占用与否本来
# 就由「同 ID 能否导入成功」体现，所以如实回「已被占用」（409），而不是「技能不存在」（404）。
_SKILL_ID_TAKEN_CODE = "skill_id_taken"


def _ensure_skill_id_available(
    existing: Mapping[str, Any] | None,
    *,
    user_id: str,
    skill_id: str,
) -> None:
    """新建 / 导入的前置：Skill ID 不能落在当前用户看不到的记录上。

    导入是「按 ID 新建」，调用方并没有引用某条已有技能。若照搬「修改已有条目」的不可见 404，会把
    「ID 被占用」说成「技能不存在或已卸载」（WHTEST-1216），用户无从得知该换一个 ID。这里只回
    「已被占用、当前账号无法覆盖」，不带归属、可见范围与内容；详情 / 开关 / 删除等按条目寻址的
    读写，以及技能市场安装，仍一律 404 不泄露存在性。
    """
    if existing is not None and not is_item_visible_to(existing, user_id=user_id):
        raise ServiceError(
            _SKILL_ID_TAKEN_CODE,
            f"Skill ID「{skill_id}」已被占用，当前账号无法覆盖，请更换 Skill ID。",
            http_status=409,
        )


def _resolve_skill_write_scope(
    existing: dict[str, Any] | None,
    payload: Mapping[str, Any],
    *,
    user_id: str,
    can_manage: bool,
) -> tuple[str, str | None]:
    """新建 / 覆盖共用的 scope 决策。

    覆盖已有记录等同更新：先按归属判权（他人私有 → 404、公共且无管理权限 → 403），再决定 scope
    能否变更；新建时未传 scope 按调用者权限取默认值（见 item_scope.resolve_item_scope）。
    新建 / 导入路径先过 `_ensure_skill_id_available`，走到这里的 `existing` 对当前用户必然可见；
    技能市场安装（slug 由市场给定、换不了 ID）仍沿用不可见 404。
    """
    if existing is None:
        return resolve_item_scope(payload, user_id=user_id, can_manage=can_manage)
    ensure_item_writable(
        existing,
        user_id=user_id,
        can_manage=can_manage,
        not_found_code=_SKILL_NOT_FOUND_CODE,
        not_found_message=_SKILL_NOT_FOUND_MESSAGE,
    )
    return resolve_scope_change(existing, payload, user_id=user_id, can_manage=can_manage)


def _scope_payload(scope: str | None) -> dict[str, Any]:
    """导入 / 市场安装只带一个 scope 字段；未传时保持「按调用者权限取默认」语义。"""
    return {"scope": scope} if scope is not None else {}


class AiGatewaySkillsMixin:
    """Local Skill CRUD, multi-file archive/folder imports, SkillHub settings, and runtime sync."""

    if TYPE_CHECKING:
        _skills: dict[str, dict[str, Any]]
        _skillhub_settings: dict[str, Any]
        _skillhub_namespaces_cache: dict[str, Any]

    # ------------------------------------------------------------------
    # 5. Skills & SkillHub
    # ------------------------------------------------------------------
    def list_skills(
        self,
        *,
        category: str | None = None,
        keyword: str | None = None,
        user_id: str = "",
        scope_filter: str = SCOPE_FILTER_ALL,
    ) -> dict[str, Any]:
        """已安装技能：分类按命名空间 slug 分组，老记录（历史 5 分类）归到 other。

        只返回当前用户可见的技能（公共 + 本人私有），分类计数也只按可见集合统计；
        ``scope_filter`` 与关键字 / 分类一样只过滤条目，不影响分类计数。
        """
        labels = self._skillhub_namespace_labels()
        storage_root: Path | None = None
        items: list[dict[str, Any]] = []
        for record in filter_visible_items(self._skills.values(), user_id=user_id):
            item = dict(record)
            item.update(item_scope_fields(record))
            category_id = _skill_category_id(item)
            item["category"] = category_id
            item["categoryLabel"] = str(item.get("categoryLabel") or "") or _skill_category_label(
                category_id, labels
            )
            if "fileCount" in record and "scriptCount" in record:
                item["fileCount"] = int(record.get("fileCount") or 0)
                item["scriptCount"] = int(record.get("scriptCount") or 0)
            else:
                if storage_root is None:
                    storage_root = self._skills_storage_root()
                summary = summarize_skill_files(storage_root, record, include_markdown=False)
                fc = summary["fileCount"] or int(item.get("fileCount") or 0)
                sc = summary["scriptCount"] or int(item.get("scriptCount") or 0)
                record["fileCount"] = fc
                record["scriptCount"] = sc
                item["fileCount"] = fc
                item["scriptCount"] = sc
            item["source"] = str(item.get("source") or "local")
            items.append(item)
        if keyword:
            kw = keyword.strip().lower()
            items = [
                s
                for s in items
                if kw in s["name"].lower()
                or kw in s["description"].lower()
                or any(kw in t.lower() for t in s["tags"])
            ]
        # categories 描述"当前可浏览的全部已安装技能"，因此先算分类再按 scope / category 过滤。
        categories = _build_skill_categories(items, labels)
        want_scope = normalize_scope_filter(scope_filter)
        if want_scope != SCOPE_FILTER_ALL:
            items = [s for s in items if s["scope"] == want_scope]
        if category and category != "all":
            items = [s for s in items if s["category"] == category]
        return {"items": items, "total": len(items), "scopeFilter": want_scope, "categories": categories}

    def create_skill(
        self,
        payload: dict[str, Any],
        *,
        user_id: str = "",
        can_manage: bool = False,
    ) -> dict[str, Any]:
        raw_id = str(payload.get("id") or "").strip()
        if raw_id:
            if raw_id in {".", ".."}:
                raise ServiceError("invalid_skill_id", f"非法的 Skill ID: {raw_id!r}", http_status=400)
            if raw_id.lower() in RESERVED_SKILL_IDS:
                raise ServiceError(
                    "invalid_skill_id",
                    "技能 ID 与系统保留路由段重名，请更换其它标识。",
                    http_status=400,
                )
            sid = require_slug(raw_id)
        else:
            sid = f"skill-{uuid4().hex[:6]}"

        existing = self._skills.get(sid)
        # 鉴权先于业务校验：ID 命中他人私有 → 409 skill_id_taken（不报「技能不存在」，WHTEST-1216）；
        # 覆盖已有记录等同更新：再按归属判权，决定 scope 是否允许变更。
        _ensure_skill_id_available(existing, user_id=user_id, skill_id=sid)
        scope, owner_user_id = _resolve_skill_write_scope(
            existing, payload, user_id=user_id, can_manage=can_manage
        )
        if existing is not None and payload.get("overwrite") is False:
            raise ServiceError(
                "skill_already_exists",
                "同名技能 ID 已存在，勾选覆盖更新后可替换该技能包。",
                http_status=409,
            )

        has_markdown = "markdown" in payload and payload.get("markdown") is not None
        raw_markdown = str(payload.get("markdown") or "") if has_markdown else ""
        if has_markdown and not raw_markdown.strip():
            raise ServiceError("invalid_skill_markdown", "SKILL.md 内容不能为空", http_status=400)

        version = str(payload.get("version") or "1.0.0").strip() or "1.0.0"
        raw_tags = payload.get("tags")
        tags = (
            [str(t).strip() for t in raw_tags if str(t).strip()]
            if isinstance(raw_tags, list)
            else []
        ) or ["自定义"]

        spec: Any | None = None
        if has_markdown:
            try:
                spec = _parse_skill_markdown(raw_markdown, Path("SKILL.md"))
            except ServiceError:
                raise
            except Exception as exc:
                raise ServiceError(
                    "invalid_skill_markdown",
                    f"SKILL.md 格式校验失败：{exc}",
                    http_status=400,
                ) from exc

        name = str(payload.get("name") or (spec.name if spec is not None else "") or "").strip()
        if not name:
            raise ServiceError("invalid_skill_name", "Skill 名称不能为空", http_status=400)

        description = (
            str(
                payload.get("description")
                or (spec.description if spec is not None else "")
                or f"{name}技能包"
            ).strip()
            or f"{name}技能包"
        )

        if has_markdown:
            skill_md_text = raw_markdown if raw_markdown.endswith("\n") else f"{raw_markdown}\n"
        else:
            frontmatter = yaml.safe_dump(
                {
                    "name": name,
                    "description": description,
                    "version": version,
                    "tags": tags,
                },
                allow_unicode=True,
                sort_keys=False,
            ).strip()
            body = str(payload.get("instructions") or description).strip()
            skill_md_text = f"---\n{frontmatter}\n---\n\n{body}\n"
            _parse_skill_markdown(skill_md_text, Path("SKILL.md"))

        raw_files = payload.get("files")
        storage_root = self._skills_storage_root()
        if isinstance(raw_files, list) and raw_files:
            entries: list[tuple[str, bytes]] = [("SKILL.md", skill_md_text.encode("utf-8"))]
            for f_item in raw_files:
                if not isinstance(f_item, dict):
                    raise ServiceError("skill_package_invalid", "附属文件条目必须为对象。", http_status=400)
                rel_p = str(f_item.get("path") or "").strip()
                if rel_p.lower() == "skill.md":
                    continue
                content_str = str(f_item.get("content") or "")
                entries.append((rel_p, content_str.encode("utf-8")))
            storage_root.mkdir(parents=True, exist_ok=True)
            staging = Path(tempfile.mkdtemp(prefix=f".staging-{sid[:40]}-", dir=str(storage_root)))
            try:
                write_skill_entries(entries, staging)
                install_dir, _ = finalize_staged_skill_dir(staging, storage_root / sid)
            finally:
                shutil.rmtree(staging, ignore_errors=True)
            stored_path = str(install_dir)
            pkg_name = f"{sid}-{version}"
        else:
            skill_md_path = _write_local_skill_dir(storage_root, sid, skill_md_text)
            stored_path = str(skill_md_path)
            pkg_name = f"{sid}-{version}.md"

        # 分类统一用命名空间 slug 口径：手工导入的 Skill 没有命名空间，归到 other。
        raw_category = str(payload.get("category") or "").strip()
        category_id = (
            raw_category
            if raw_category and raw_category not in _LEGACY_SKILL_CATEGORIES
            else _SKILL_OTHER_CATEGORY
        )
        enabled = (
            bool(payload["enabled"])
            if "enabled" in payload
            else (bool(existing.get("enabled", True)) if isinstance(existing, dict) else True)
        )
        calls = int(existing.get("calls", 0) or 0) if isinstance(existing, dict) else 0
        summary = summarize_skill_files(storage_root, {"path": stored_path})
        rec = {
            "id": sid,
            "name": name,
            "category": category_id,
            "categoryLabel": _skill_category_label(category_id, self._skillhub_namespace_labels()),
            "version": version,
            "enabled": enabled,
            "description": description,
            "tags": tags,
            "calls": calls,
            "source": "local",
            "packageName": pkg_name,
            "path": stored_path,
            "fileCount": summary["fileCount"],
            "scriptCount": summary["scriptCount"],
            "scope": scope,
            "ownerUserId": owner_user_id,
        }
        self._skills[sid] = rec
        return dict(rec)

    def _commit_staged_skill_import(
        self,
        staging: Path,
        *,
        source_hint: str,
        package_name: str,
        skill_id: str | None = None,
        category: str | None = None,
        overwrite: bool = False,
        user_id: str = "",
        can_manage: bool = False,
        scope: str | None = None,
    ) -> dict[str, Any]:
        """Validate staged skill folder/archive, check ID collision, and atomically install.

        返回导入记录，另带 `sourceDirName`（包内技能根目录名；SKILL.md 直接在包根时为空串）：
        只用于前端说明「包内目录名与 Skill ID 不一致时按 ID 安装」，不写进记录。
        """
        skill_md = find_skill_markdown(staging)
        if skill_md is None:
            raise ServiceError(MISSING_SKILL_MD_CODE, "技能包内未找到 SKILL.md。", http_status=400)
        try:
            raw_text = skill_md.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeDecodeError) as exc:
            raise ServiceError("invalid_skill_markdown", "SKILL.md 无法按 UTF-8 读取。", http_status=400) from exc
        source_dir_name = "" if skill_md.parent == staging else skill_md.parent.name

        meta = parse_skill_package_markdown(raw_text, skill_md)
        sid = derive_skill_id(skill_id, source_hint=source_hint, skill_name=meta.name)
        existing = self._skills.get(sid)
        # 鉴权先于业务校验：ID 命中当前用户看不到的技能 → 409 skill_id_taken。导入是按 ID 新建，
        # 不能沿用「修改已有条目」的不可见 404，否则会把「ID 被占用」说成「技能不存在」（WHTEST-1216）。
        _ensure_skill_id_available(existing, user_id=user_id, skill_id=sid)
        scope_value, owner_user_id = _resolve_skill_write_scope(
            existing, _scope_payload(scope), user_id=user_id, can_manage=can_manage
        )
        if existing is not None and not overwrite:
            raise ServiceError(
                "skill_already_exists",
                "同名技能 ID 已存在，勾选覆盖更新后可替换该技能包。",
                http_status=409,
            )

        storage_root = self._skills_storage_root()
        install_dir, meta = finalize_staged_skill_dir(staging, storage_root / sid)
        summary = summarize_skill_files(storage_root, {"path": str(install_dir)})

        raw_cat = str(category or meta.category or "").strip()
        if raw_cat and raw_cat not in _LEGACY_SKILL_CATEGORIES:
            category_id = raw_cat
        elif "--" in sid:
            category_id = _namespace_of(sid)
        else:
            category_id = _SKILL_OTHER_CATEGORY

        labels = self._skillhub_namespace_labels()
        tags = meta.tags or (
            list(existing.get("tags") or []) if isinstance(existing, dict) and existing.get("tags") else ["自定义"]
        )
        rec = {
            "id": sid,
            "name": meta.name,
            "category": category_id,
            "categoryLabel": _skill_category_label(category_id, labels),
            "version": meta.version,
            "enabled": bool(existing.get("enabled", True)) if isinstance(existing, dict) else True,
            "description": meta.description,
            "tags": tags,
            "calls": int(existing.get("calls", 0) or 0) if isinstance(existing, dict) else 0,
            "source": "local",
            "packageName": package_name or sid,
            "path": str(install_dir),
            "fileCount": summary["fileCount"],
            "scriptCount": summary["scriptCount"],
            "scope": scope_value,
            "ownerUserId": owner_user_id,
        }
        self._skills[sid] = rec
        return {**rec, "sourceDirName": source_dir_name}

    def import_skill_archive(
        self,
        filename: str,
        package: bytes,
        *,
        skill_id: str | None = None,
        category: str | None = None,
        overwrite: bool = False,
        user_id: str = "",
        can_manage: bool = False,
        scope: str | None = None,
    ) -> dict[str, Any]:
        """Import a multi-file skill archive (`.zip` / `.tar.gz` / `.tgz`) into local storage."""
        storage_root = self._skills_storage_root()
        storage_root.mkdir(parents=True, exist_ok=True)
        staging = Path(tempfile.mkdtemp(prefix=".import-archive-", dir=str(storage_root)))
        try:
            extract_skill_archive(filename, package, staging)
            clean_name = Path(str(filename or "").replace("\\", "/")).name
            return self._commit_staged_skill_import(
                staging,
                source_hint=clean_name,
                package_name=clean_name,
                skill_id=skill_id,
                category=category,
                overwrite=overwrite,
                user_id=user_id,
                can_manage=can_manage,
                scope=scope,
            )
        finally:
            shutil.rmtree(staging, ignore_errors=True)

    def import_skill_folder(
        self,
        entries: list[tuple[str, bytes]],
        *,
        folder_name: str = "",
        skill_id: str | None = None,
        category: str | None = None,
        overwrite: bool = False,
        user_id: str = "",
        can_manage: bool = False,
        scope: str | None = None,
    ) -> dict[str, Any]:
        """Import a multi-file skill directory uploaded from browser folder picker."""
        storage_root = self._skills_storage_root()
        storage_root.mkdir(parents=True, exist_ok=True)
        staging = Path(tempfile.mkdtemp(prefix=".import-folder-", dir=str(storage_root)))
        try:
            write_skill_entries(entries, staging)
            return self._commit_staged_skill_import(
                staging,
                source_hint=folder_name,
                package_name=folder_name,
                skill_id=skill_id,
                category=category,
                overwrite=overwrite,
                user_id=user_id,
                can_manage=can_manage,
                scope=scope,
            )
        finally:
            shutil.rmtree(staging, ignore_errors=True)

    def get_skill_detail(self, skill_id: str, *, user_id: str = "") -> dict[str, Any]:
        """Return metadata, SKILL.md content, and jailed file manifest of an installed skill."""
        rec = self._skills.get(skill_id)
        ensure_item_visible(
            rec,
            user_id=user_id,
            not_found_code=_SKILL_NOT_FOUND_CODE,
            not_found_message=_SKILL_NOT_FOUND_MESSAGE,
        )
        assert rec is not None
        labels = self._skillhub_namespace_labels()
        item = dict(rec)
        item.update(item_scope_fields(rec))
        category_id = _skill_category_id(item)
        item["category"] = category_id
        item["categoryLabel"] = str(item.get("categoryLabel") or "") or _skill_category_label(
            category_id, labels
        )
        item["source"] = str(item.get("source") or "local")
        summary = summarize_skill_files(self._skills_storage_root(), rec)
        item.update(summary)
        return item

    def read_skill_file(self, skill_id: str, rel_path: str, *, user_id: str = "") -> dict[str, Any]:
        """Read a single companion file inside an installed skill's directory."""
        rec = self._skills.get(skill_id)
        ensure_item_visible(
            rec,
            user_id=user_id,
            not_found_code=_SKILL_NOT_FOUND_CODE,
            not_found_message=_SKILL_NOT_FOUND_MESSAGE,
        )
        assert rec is not None
        return read_skill_package_file(self._skills_storage_root(), rec, rel_path)

    def read_active_skill_bundle_for_sync(
        self,
        skill_id: str,
        *,
        user_id: str = "",
    ) -> list[tuple[str, bytes]]:
        """Return `(rel_path, bytes)` entries of an enabled skill for node workspace staging."""
        rec = self._skills.get(skill_id)
        ensure_item_visible(
            rec,
            user_id=user_id,
            not_found_code=_SKILL_NOT_FOUND_CODE,
            not_found_message="技能不存在或未启用。",
        )
        assert rec is not None
        if not rec.get("enabled", True):
            raise ServiceError("skill_not_found", "技能不存在或未启用。", http_status=404)
        return read_skill_bundle_bytes_for_sync(self._skills_storage_root(), rec)

    def delete_skill(
        self, skill_id: str, *, user_id: str = "", can_manage: bool = False
    ) -> dict[str, Any]:
        rec = self._skills.get(skill_id)
        ensure_item_writable(
            rec,
            user_id=user_id,
            can_manage=can_manage,
            not_found_code=_SKILL_NOT_FOUND_CODE,
            not_found_message=f"Skill {skill_id!r} not found",
        )
        assert rec is not None
        root = self._skills_storage_root().resolve()
        raw_path = str(rec.get("path") or "").strip()
        if raw_path:
            try:
                resolved = Path(raw_path).resolve()
                if resolved.is_relative_to(root) and resolved != root:
                    rel_parts = resolved.relative_to(root).parts
                    if rel_parts:
                        target_dir = root / rel_parts[0]
                        if target_dir.exists() and target_dir.parent == root:
                            shutil.rmtree(target_dir)
            except OSError:
                pass
        del self._skills[skill_id]
        return {"deleted": skill_id, "removed": True}

    def _skill_approval_rule_entries(self) -> list[dict[str, Any]]:
        cfg = self.tool_approval_config_for()
        rules = cfg.get("rules")
        return [r for r in rules if isinstance(r, dict)] if isinstance(rules, list) else []

    @staticmethod
    def _normalize_skill_policy(raw: Any) -> str:
        text = str(raw or "").strip()
        return _SKILL_POLICY_ALIASES.get(text.lower(), "ask") if text else "ask"

    def resolve_skill_approval_policies(self) -> dict[str, str]:
        """解析工具审批清单里作用于「每个 Skill」的策略（WHTEST-1300 收口函数）。

        返回 {skill_id: "allow" | "ask" | "deny"}，只含配置了显式策略的技能：
        - 工具行策略：键 ``skill:<id>``（工具审批页 Skill 分组保存的键）。
        前缀规则（prefix:* / prefix-off:*）已随 WHTEST-1348 下线：存量规则行不再参与解析。
        运行时（本类 list_active_skills_for_runtime）与 AI 装配层都应以本函数为唯一事实源。
        """
        policies: dict[str, str] = {}
        for entry in self._skill_approval_rule_entries():
            key = str(entry.get("tool") or "").strip()
            if not key or key.startswith(_META_RULE_KEY_PREFIX):
                continue
            if key.startswith(_SKILL_RULE_KEY_PREFIX):
                sid = key[len(_SKILL_RULE_KEY_PREFIX):].strip()
                policy_raw = str(entry.get("policy") or "").strip()
                if sid and policy_raw:
                    policies[sid] = self._normalize_skill_policy(policy_raw)
        return policies

    def list_active_skills_for_runtime(self, user_id: str = "") -> list[dict[str, str]]:
        """返回已启用 Skill 的目录与 SKILL.md 路径元数据，供 AgentScope 原生 SkillLoader 按需加载。

        只返回当前用户可见的技能；不传 ``user_id``（后台 / 未知调用方）时只回公共条目（fail-closed）。
        工具审批清单里显式「禁止」的技能不进对话运行时（WHTEST-1300）：<agent-skills> 目录与
        SkillViewer 都看不到它，模型无从读取或执行——按 fail-closed 收口在本方法里。
        """
        denied_ids = {
            sid
            for sid, policy in self.resolve_skill_approval_policies().items()
            if policy == "deny"
        }
        items: list[dict[str, str]] = []
        for sid, rec in self._skills.items():
            if sid in denied_ids:
                continue
            if not isinstance(rec, dict) or not rec.get("enabled", True):
                continue
            if not is_item_visible_to(rec, user_id=user_id):
                continue
            raw_path = str(rec.get("path") or "").strip()
            if not raw_path:
                continue
            candidate = Path(raw_path)
            if candidate.is_dir():
                found = _find_skill_markdown(candidate)
                if found is None:
                    continue
                skill_path = found
            elif candidate.is_file():
                skill_path = candidate
            else:
                continue
            items.append(
                {
                    "id": sid,
                    "name": str(rec.get("name") or sid).strip(),
                    "description": str(rec.get("description") or "").strip(),
                    "dir": str(skill_path.parent),
                    "skillMdPath": str(skill_path),
                }
            )
        return items

    def record_skill_calls(self, skill_ids: list[str] | tuple[str, ...]) -> list[str]:
        """在真实大模型成功返回后累加本次注入技能的调用次数。"""
        recorded: list[str] = []
        for sid in dict.fromkeys(skill_ids):
            rec = self._skills.get(sid)
            if isinstance(rec, dict):
                rec["calls"] = int(rec.get("calls", 0) or 0) + 1
                recorded.append(sid)
        return recorded

    def toggle_skill(
        self,
        skill_id: str,
        enabled: bool,
        *,
        user_id: str = "",
        can_manage: bool = False,
    ) -> dict[str, Any]:
        sk = self._skills.get(skill_id)
        ensure_item_writable(
            sk,
            user_id=user_id,
            can_manage=can_manage,
            not_found_code=_SKILL_NOT_FOUND_CODE,
            not_found_message=f"Skill {skill_id!r} not found",
        )
        assert sk is not None
        sk["enabled"] = enabled
        return {**sk, **item_scope_fields(sk)}

    def set_skill_scope(
        self,
        skill_id: str,
        scope: str,
        *,
        user_id: str = "",
        can_manage: bool = False,
    ) -> dict[str, Any]:
        """行内切换可见范围（不走覆盖导入）：先过可见性再按归属判权，scope 能否变更由 resolve_scope_change 裁定。

        目标值必须显式且合法：置为 public 是放权操作，不接受空值 / 未知值按 public 兜底。
        """
        rec = self._skills.get(skill_id)
        ensure_item_writable(
            rec,
            user_id=user_id,
            can_manage=can_manage,
            not_found_code=_SKILL_NOT_FOUND_CODE,
            not_found_message=_SKILL_NOT_FOUND_MESSAGE,
        )
        assert rec is not None
        target = str(scope or "").strip().lower()
        if target not in VALID_ITEM_SCOPES:
            raise ServiceError("invalid_item_scope", "可见范围仅支持 public / private", http_status=400)
        new_scope, owner_user_id = resolve_scope_change(
            rec, {"scope": target}, user_id=user_id, can_manage=can_manage
        )
        rec["scope"] = new_scope
        rec["ownerUserId"] = owner_user_id
        return {**rec, **item_scope_fields(rec)}

    def list_skill_store(
        self,
        *,
        category: str | None = None,
        keyword: str | None = None,
        user_id: str = "",
    ) -> dict[str, Any]:
        """技能市场：实时读取 SkillHub 公开目录，并映射到前端既有契约字段。

        ``installed`` 只对当前用户可见的已安装记录置真，避免借市场页推断他人私有技能是否存在。
        """
        labels = self._skillhub_namespace_labels()
        mapped_items = [
            mapped
            for raw in self._skillhub().list_skills(keyword=keyword)
            if (mapped := self._map_store_record(raw, labels, user_id=user_id)) is not None
        ]
        categories = _build_skill_categories(mapped_items, labels)
        items = mapped_items
        if category and category != "all":
            items = [item for item in items if item["category"] == category]
        return {"items": items, "total": len(items), "categories": categories}

    def install_from_skill_store(
        self,
        store_skill_id: str,
        *,
        user_id: str = "",
        can_manage: bool = False,
        scope: str | None = None,
    ) -> dict[str, Any]:
        """从 SkillHub 下载技能包、解压到本地 storage 并登记为已安装技能。

        重复安装按覆盖处理：已有记录先按归属判权，再决定 scope 是否允许变更。
        """
        slug = require_slug(store_skill_id)
        existing = self._skills.get(slug)
        scope_value, owner_user_id = _resolve_skill_write_scope(
            existing, _scope_payload(scope), user_id=user_id, can_manage=can_manage
        )
        client = self._skillhub()
        detail = client.get_skill(slug)
        latest = detail.get("latestVersion") if isinstance(detail.get("latestVersion"), dict) else {}
        version = str((latest or {}).get("version") or "").strip()
        if not version:
            raise ServiceError(
                "skillhub_version_missing",
                f"SkillHub 上没有 {slug} 的可用版本，无法安装。",
                http_status=404,
            )
        package = client.download_version(slug, version)
        install_dir, spec = self._install_skill_package(slug, version, package)

        remote_skill = detail.get("skill") if isinstance(detail.get("skill"), dict) else {}
        tags = _skillhub_tags((remote_skill or {}).get("tags"))
        namespace, separator, package_name = slug.partition("--")
        if not separator:
            namespace, package_name = "", slug
        labels = self._skillhub_namespace_labels()
        category_id = namespace or _SKILL_OTHER_CATEGORY
        summary = summarize_skill_files(
            self._skills_storage_root(),
            {"path": str(install_dir)},
            include_markdown=False,
        )
        record: dict[str, Any] = {
            "id": slug,
            "namespace": namespace,
            "name": spec.name,
            "category": category_id,
            "categoryLabel": _skill_category_label(category_id, labels),
            "version": version,
            "enabled": True,
            "description": spec.description,
            "tags": tags,
            "calls": 0,
            "source": "skillhub",
            "packageName": package_name or spec.name,
            "path": str(install_dir),
            "fileCount": summary["fileCount"],
            "scriptCount": summary["scriptCount"],
            "scope": scope_value,
            "ownerUserId": owner_user_id,
        }
        self._skills[slug] = record
        return dict(record)

    def sanitize_legacy_skill_state(self) -> bool:
        """丢弃历史快照里残留的假技能种子，只保留真实安装/导入过的记录（幂等、可重复调用）。"""
        changed = False
        for skill_id in list(self._skills):
            record = self._skills.get(skill_id)
            installed_for_real = (
                isinstance(record, dict)
                and str(record.get("source") or "") in {"skillhub", "local"}
                and bool(str(record.get("path") or "").strip())
            )
            if not installed_for_real:
                del self._skills[skill_id]
                changed = True
        if hasattr(self, "_skill_store"):
            delattr(self, "_skill_store")
            changed = True
        return changed

    # ------------------------------------------------------------------
    # 5.1 SkillHub 辅助实现
    # ------------------------------------------------------------------
    def _skillhub_namespace_labels(self) -> dict[str, str]:
        """SkillHub 命名空间 slug→中文名（进程内缓存约 10 分钟）。"""
        cache = self._skillhub_namespaces_cache
        fetched_at = float(cache.get("fetchedAt") or 0.0) if isinstance(cache, dict) else 0.0
        labels = dict(cache.get("labels") or {}) if isinstance(cache, dict) else {}
        if labels and time.time() - fetched_at < SKILLHUB_NAMESPACE_TTL_SECONDS:
            return labels
        if not labels and time.time() - fetched_at < SKILLHUB_NAMESPACE_FAIL_TTL_SECONDS:
            return {}
        rows = self._skillhub().list_namespaces()
        if rows:
            labels = {row["slug"]: row["label"] for row in rows if row.get("slug")}
        self._skillhub_namespaces_cache = {"fetchedAt": time.time(), "labels": labels}
        return labels

    def _effective_skillhub_config(self) -> tuple[str, str, str]:
        """返回 (生效地址, 生效令牌, 配置来源)：平台设置优先，环境变量只作回退。"""
        stored = self._skillhub_settings
        stored_base = str(stored.get("baseUrl") or "").strip()
        stored_token = str(stored.get("token") or "").strip()
        env_base = os.environ.get(BASE_URL_ENV, "").strip()
        env_token = os.environ.get(TOKEN_ENV, "").strip()
        base_url = (stored_base or env_base or DEFAULT_BASE_URL).rstrip("/")
        token = stored_token or env_token
        if stored_base or stored_token:
            source = "settings"
        elif env_base or env_token:
            source = "env"
        else:
            source = "none"
        return base_url, token, source

    def _skillhub(self) -> SkillHubClient:
        """按当前生效配置构造 SkillHub 客户端。"""
        from . import SkillHubClient as _client_cls

        base_url, token, _ = self._effective_skillhub_config()
        return _client_cls(base_url=base_url, token=token)

    def get_skillhub_settings(self) -> dict[str, Any]:
        """SkillHub 接入配置（令牌只回显掩码，绝不返回全文）。"""
        base_url, token, source = self._effective_skillhub_config()
        return {
            "baseUrl": base_url,
            "hasToken": bool(token),
            "maskedToken": _mask_skillhub_token(token),
            "source": source,
            "updatedAt": self._skillhub_settings.get("updatedAt"),
        }

    def update_skillhub_settings(self, payload: dict[str, Any]) -> dict[str, Any]:
        """保存 SkillHub 配置：token 省略=保持不变，空串=清除；baseUrl 为空=回到默认地址。"""
        raw_base = payload.get("baseUrl")
        if raw_base is not None:
            base_url = str(raw_base).strip()
            if base_url and not base_url.startswith(("http://", "https://")):
                raise ServiceError(
                    "skillhub_config_invalid",
                    "SkillHub 地址必须是 http(s) 地址，例如 https://skillhub.mgdaas.com。",
                    http_status=400,
                )
            self._skillhub_settings["baseUrl"] = base_url.rstrip("/")
        raw_token = payload.get("token")
        # 省略或 null 都表示"不动已存令牌"；显式空串才清除。
        if raw_token is not None:
            self._skillhub_settings["token"] = str(raw_token).strip()
        self._skillhub_settings["updatedAt"] = _now_local_iso()
        # 地址或令牌变了：命名空间清单立刻失效，下次读取重新拉取。
        self._skillhub_namespaces_cache = {"fetchedAt": 0.0, "labels": {}}
        return self.get_skillhub_settings()

    def test_skillhub_settings(self, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        """用给定（或当前生效）配置探测 SkillHub：校验令牌并统计可见技能数，不落盘。"""
        from . import SkillHubClient as _client_cls

        body = payload or {}
        base = str(body.get("baseUrl") or "").strip()
        raw_token = body.get("token")
        fallback_base, fallback_token, _ = self._effective_skillhub_config()
        client = _client_cls(
            base_url=base or fallback_base,
            token=(str(raw_token).strip() if raw_token is not None else fallback_token),
        )
        try:
            user = client.get_current_user()
            skills = client.list_skills()
        except ServiceError as exc:
            if exc.code == "skillhub_unauthorized":
                raise ServiceError(
                    "skillhub_unauthorized",
                    "SkillHub 拒绝了这组凭据：令牌无效或已过期，请重新生成后重试。",
                    http_status=422,
                ) from exc
            raise
        return {
            "ok": True,
            "baseUrl": client.base_url,
            "displayName": user["displayName"],
            "email": user["email"],
            "skills": len(skills),
        }

    def _map_store_record(
        self, raw: dict[str, Any], labels: dict[str, str], *, user_id: str = ""
    ) -> dict[str, Any] | None:
        slug = str(raw.get("slug") or "").strip()
        if not slug:
            return None
        latest = raw.get("latestVersion") if isinstance(raw.get("latestVersion"), dict) else {}
        stats = raw.get("stats") if isinstance(raw.get("stats"), dict) else {}
        summary = str(raw.get("summary") or "")
        name = str(raw.get("displayName") or slug.rsplit("--", 1)[-1] or slug)
        tags = _skillhub_tags(raw.get("tags"))
        downloads = stats.get("downloads")
        category_id = _namespace_of(slug)
        namespace = slug.partition("--")[0] if "--" in slug else ""
        return {
            "id": slug,
            "name": name,
            "category": category_id,
            "categoryLabel": _skill_category_label(category_id, labels),
            "version": str((latest or {}).get("version") or ""),
            "author": namespace or "SkillHub",
            "description": summary,
            "tags": tags,
            "downloads": int(downloads) if isinstance(downloads, int | float) else 0,
            "installed": slug in self._skills
            and is_item_visible_to(self._skills[slug], user_id=user_id),
        }

    def _skills_storage_root(self) -> Path:
        """技能包落盘根目录：<WHARTTEST_STORAGE_DIR>/skills（未设置时按仓库 data/storage 推导）。"""
        return Path(resolve_default_data_directory()) / "skills"

    def _install_skill_package(self, slug: str, version: str, package: bytes) -> tuple[Path, Any]:
        """把技能包安全解压并校验到 <storage>/skills/<slug>/，返回 (最终目录, 解析出的 SKILL.md 规格)。"""
        from . import _extract_skill_zip as _extract_zip

        root = self._skills_storage_root()
        target = root / slug
        root.mkdir(parents=True, exist_ok=True)
        staging = Path(tempfile.mkdtemp(prefix=f".{slug}-", dir=str(root)))
        try:
            _extract_zip(package, staging)
            skill_md = _find_skill_markdown(staging)
            if skill_md is None:
                raise ServiceError(
                    "skill_package_invalid",
                    f"技能包 {slug}@{version} 里没有 SKILL.md，已拒绝安装。",
                    http_status=400,
                )
            try:
                spec = _parse_skill_markdown(skill_md.read_text(encoding="utf-8"), skill_md)
            except (OSError, UnicodeDecodeError, ValueError) as exc:
                raise ServiceError(
                    "skill_package_invalid",
                    f"技能包 {slug}@{version} 的 SKILL.md 无法解析：{exc}",
                    http_status=400,
                ) from exc
            _replace_dir_atomically(staging, target)
        except BaseException:
            shutil.rmtree(staging, ignore_errors=True)
            raise
        return target, spec
