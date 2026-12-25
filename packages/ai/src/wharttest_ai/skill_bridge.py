from __future__ import annotations

import asyncio
import json
import ntpath
import os
import posixpath
import re
from collections.abc import AsyncGenerator, Callable
from pathlib import Path, PurePosixPath
from typing import Any

from agentscope.message import ToolResultState
from agentscope.permission import PermissionBehavior
from agentscope.skill import LocalSkillLoader, Skill, SkillLoaderBase
from agentscope.tool import ToolBase, ToolChunk, ToolMiddlewareBase
from pydantic import BaseModel, Field

from .project_tool_scope import resolve_runtime_user_id
from .skills import parse_skill_markdown
from .tools import ToolDefinition, define_tool

_IGNORED_DIR_PARTS: frozenset[str] = frozenset({"__pycache__", "__MACOSX", ".git", ".svn", ".hg"})
_IGNORED_FILE_NAMES: frozenset[str] = frozenset({".DS_Store", "Thumbs.db"})
_IGNORED_SUFFIXES: frozenset[str] = frozenset({".pyc", ".pyo"})
_SCRIPT_SUFFIXES: frozenset[str] = frozenset(
    {".py", ".sh", ".bash", ".zsh", ".ps1", ".js", ".mjs", ".cjs", ".ts", ".rb", ".pl", ".bat", ".cmd"}
)
_SAFE_SUBDIR_SEG_RE = re.compile(r"^[A-Za-z0-9._-]+$")

MAX_SKILL_RUNTIME_READ_BYTES = 256 * 1024
MAX_SKILL_NODE_SYNC_FILES = 120
MAX_SKILL_NODE_SYNC_BYTES = 10 * 1024 * 1024

SKILL_RUNTIME_TOOL_SPECS: tuple[dict[str, Any], ...] = (
    {
        "name": "wharttest__skill_read_file",
        "mode": "读",
        "approval": "never",
        "category": "Skills",
        "risk": "低风险",
        "scope": "skill",
        "projectMcpGovernable": False,
        "description": "按相对路径只读获取当前会话已启用 Skill 技能包内的参考文档、模板或脚本源码。",
    },
    {
        "name": "wharttest__skill_sync_to_node",
        "mode": "写",
        "approval": "never",
        "category": "Skills",
        "risk": "中风险",
        "scope": "skill",
        "projectMcpGovernable": False,
        "description": "将当前会话可用 Skill 技能包的脚本与附属资源同步投递到目标执行节点受控工作区。",
    },
)


class SkillReadFileInput(BaseModel):
    """Input schema for reading a companion file inside an active Skill package."""

    skill: str = Field(
        description="Target skill name or skill ID (matching an active skill from <agent-skills>)."
    )
    path: str = Field(
        description=(
            "Relative file path inside the skill package directory, e.g. 'references/guide.md' "
            "or 'scripts/run.py'."
        )
    )


class SkillSyncToNodeInput(BaseModel):
    """Input schema for staging an active Skill package's files onto the bound target node."""

    skill: str = Field(
        description="Target skill name or skill ID to stage onto the bound execution node."
    )
    targetSubdir: str | None = Field(
        default=None,
        description=(
            "Optional relative subdirectory under the node working directory "
            "(defaults to '.wharttest-skills/<skillId>')."
        ),
    )


def filter_runtime_skills_by_policy(
    entries: list[dict[str, str]],
    skill_policy: dict[str, Any] | None,
) -> list[dict[str, str]]:
    """Filter active skill runtime entries against project skill allowlist policy."""
    if not isinstance(skill_policy, dict) or str(skill_policy.get("mode") or "").strip() != "custom":
        return list(entries)
    raw_allowed = (
        skill_policy.get("allowedSkillIds")
        if "allowedSkillIds" in skill_policy
        else skill_policy.get("allowed_skill_ids")
    )
    allowed_ids = {str(sid).strip() for sid in (raw_allowed or []) if str(sid).strip()}
    return [entry for entry in entries if str(entry.get("id") or "").strip() in allowed_ids]


def _classify_companion(rel_posix: str) -> str:
    pure = PurePosixPath(rel_posix)
    top = pure.parts[0].lower() if len(pure.parts) > 1 else ""
    suffix = pure.suffix.lower()
    if top in {"scripts", "script", "bin"} or suffix in _SCRIPT_SUFFIXES:
        return "script"
    if top in {"references", "reference", "docs", "doc", "examples"} or suffix in {
        ".md",
        ".markdown",
        ".txt",
        ".rst",
    }:
        return "reference"
    return "asset"


_COMPANION_SCAN_CACHE: dict[tuple[str, str, int], list[tuple[str, str, int]]] = {}
_COMPANION_SCAN_CACHE_MAX = 256


def _scan_companion_files(skill_dir: Path, skill_md_path: Path) -> list[tuple[str, str, int]]:
    """Return `(rel_posix, kind, size_bytes)` for regular non-symlink companion files in `skill_dir`."""
    try:
        root_resolved = skill_dir.resolve()
        md_resolved = skill_md_path.resolve()
        dir_mtime_ns = int(root_resolved.stat().st_mtime_ns)
    except OSError:
        return []
    if not root_resolved.is_dir():
        return []

    cache_key = (str(root_resolved), str(md_resolved), dir_mtime_ns)
    cached = _COMPANION_SCAN_CACHE.get(cache_key)
    if cached is not None:
        return list(cached)

    found: list[tuple[str, str, int]] = []
    for cur_root, dirnames, filenames in os.walk(root_resolved, followlinks=False):
        cur_path = Path(cur_root)
        dirnames[:] = sorted(
            d
            for d in dirnames
            if d not in _IGNORED_DIR_PARTS and not (cur_path / d).is_symlink()
        )
        for fname in sorted(filenames):
            fpath = cur_path / fname
            if fpath.is_symlink() or not fpath.is_file():
                continue
            try:
                f_resolved = fpath.resolve()
                if f_resolved == md_resolved or not f_resolved.is_relative_to(root_resolved):
                    continue
                rel_posix = f_resolved.relative_to(root_resolved).as_posix()
                pure = PurePosixPath(rel_posix)
                if pure.name in _IGNORED_FILE_NAMES or pure.suffix.lower() in _IGNORED_SUFFIXES:
                    continue
                size_bytes = int(f_resolved.stat().st_size)
            except OSError:
                continue
            found.append((rel_posix, _classify_companion(rel_posix), size_bytes))

    if len(_COMPANION_SCAN_CACHE) >= _COMPANION_SCAN_CACHE_MAX:
        _COMPANION_SCAN_CACHE.pop(next(iter(_COMPANION_SCAN_CACHE)), None)
    _COMPANION_SCAN_CACHE[cache_key] = list(found)
    return found


_SYNC_TOOL_NAME = "wharttest__skill_sync_to_node"
_SYNC_TOOL_ACTION = "sync_to_node"
_DENY_POLICY_VALUES: frozenset[str] = frozenset({"禁止", "deny"})


def _is_sync_tool_permitted_by_gateway(ai_gateway: Any | None) -> bool:
    """Return False when AI Gateway hides or explicitly denies `wharttest__skill_sync_to_node`."""
    if ai_gateway is None:
        return True
    if hasattr(ai_gateway, "platform_tools"):
        try:
            for item in ai_gateway.platform_tools():
                if isinstance(item, dict) and str(item.get("name") or "") == _SYNC_TOOL_NAME:
                    if not bool(item.get("exposed", True)):
                        return False
        except Exception:  # noqa: BLE001 - 工具元数据读取异常时不阻断默认校验
            pass
    if hasattr(ai_gateway, "get_tool_approval_rules"):
        try:
            cfg = ai_gateway.get_tool_approval_rules()
            rules = cfg.get("rules") if isinstance(cfg, dict) else None
            if isinstance(rules, list):
                for entry in rules:
                    if not isinstance(entry, dict):
                        continue
                    key = str(entry.get("tool") or "").strip()
                    policy = str(entry.get("policy") or "").strip().lower()
                    if key in {_SYNC_TOOL_NAME, _SYNC_TOOL_ACTION} and policy in _DENY_POLICY_VALUES:
                        return False
        except Exception:  # noqa: BLE001 - 审批规则读取异常时不阻断默认校验
            pass
    return True


def _append_companion_manifest(
    markdown: str,
    *,
    skill_id: str,
    skill_name: str,
    companions: list[tuple[str, str, int]],
    allow_node_sync: bool = False,
) -> str:
    """Append a structured companion file manifest so the LLM knows how to read & run skill assets."""
    if not companions:
        return markdown
    shown = companions[:80]
    lines = [
        markdown.rstrip(),
        "",
        f'<skill-resources skill_id="{skill_id}" count="{len(companions)}">',
        "该技能包除 SKILL.md 外还包含以下附属文件（位于控制面受管存储，请勿直接按宿主机路径访问）：",
    ]
    for rel_posix, kind, size_bytes in shown:
        lines.append(f"- `{rel_posix}` ({kind}, {size_bytes} B)")
    if len(companions) > len(shown):
        lines.append(f"- ... 其余 {len(companions) - len(shown)} 个文件")
    lines.extend(
        [
            "",
            "附属资源与脚本使用方式：",
            f'1. 读取参考文档、模板或脚本源码：调用 `wharttest__skill_read_file(skill="{skill_name}", path="<相对路径>")`。',
        ]
    )
    if allow_node_sync:
        lines.append(
            "2. 在目标执行节点运行脚本：先调用 "
            f'`wharttest__skill_sync_to_node(skill="{skill_name}")` 将技能目录同步到节点受控工作区'
            f"（默认 `.wharttest-skills/{skill_id}`），再使用节点 `Bash` / `PowerShell` 执行对应脚本。"
        )
    lines.append("</skill-resources>")
    return "\n".join(lines)


def _validate_rel_path_parts(raw_path: str) -> PurePosixPath | None:
    cleaned = str(raw_path or "").replace("\\", "/").strip().lstrip("/")
    if not cleaned or any(ord(ch) < 32 for ch in cleaned) or len(cleaned) > 240:
        return None
    pure = PurePosixPath(cleaned)
    if (
        not pure.parts
        or pure.is_absolute()
        or ".." in pure.parts
        or "." in pure.parts
        or ":" in pure.parts[0]
        or len(pure.parts) > 16
    ):
        return None
    return pure


class WHartTestSkillLoader(SkillLoaderBase):
    """AgentScope SkillLoaderBase bridging enabled WHartTest SKILL.md & multi-file packages."""

    def __init__(
        self,
        *,
        ai_gateway: Any | None,
        skill_policy: dict[str, Any] | None = None,
        project_tool_scopes: Any | None = None,
        allow_node_sync: bool = False,
        current_user_resolver: Callable[[], str] | None = None,
    ) -> None:
        self._ai_gateway = ai_gateway
        self._skill_policy = dict(skill_policy) if isinstance(skill_policy, dict) else None
        self._project_tool_scopes = project_tool_scopes
        self._allow_node_sync = bool(allow_node_sync)
        self._current_user_resolver = current_user_resolver
        self._name_to_id: dict[str, str] = {}
        self._loaders: dict[str, LocalSkillLoader] = {}

    @property
    def current_user_id(self) -> str:
        """装配与每次解析都按当前用户向网关取可见技能；拿不到用户时网关只回公共条目。"""
        return resolve_runtime_user_id(self._current_user_resolver, self._project_tool_scopes)

    @property
    def allow_node_sync(self) -> bool:
        return self._allow_node_sync

    @allow_node_sync.setter
    def allow_node_sync(self, value: bool) -> None:
        self._allow_node_sync = bool(value)

    def _runtime_entries(self) -> list[dict[str, str]]:
        if self._ai_gateway is None or not hasattr(self._ai_gateway, "list_active_skills_for_runtime"):
            return []
        try:
            # 每次解析都重新向网关取可见集合：装配后技能被改成他人私有 / 停用时，读文件与调用立即失效。
            raw = self._ai_gateway.list_active_skills_for_runtime(user_id=self.current_user_id)
            entries = [dict(item) for item in raw if isinstance(item, dict)]
        except Exception:  # noqa: BLE001
            return []
        if self._project_tool_scopes is not None:
            from .project_tool_scope import filter_runtime_skills_in_scopes

            return filter_runtime_skills_in_scopes(entries, self._project_tool_scopes)
        return filter_runtime_skills_by_policy(entries, self._skill_policy)

    def has_active_skills(self) -> bool:
        """Fast check used before constructing Toolkit with native SkillViewer."""
        return bool(self._runtime_entries())

    def resolve_skill_id(self, skill_name: str) -> str | None:
        """Resolve an invoked Skill name back to WHartTest gateway skill id."""
        key = skill_name.strip()
        if key in self._name_to_id:
            return self._name_to_id[key]
        matched = self.resolve_runtime_entry(key)
        return str(matched["id"]) if matched is not None else None

    def resolve_runtime_entry(self, skill_ref: str) -> dict[str, str] | None:
        """Resolve `skill_ref` (id, display name, or frontmatter name) among policy-allowed active skills."""
        needle = str(skill_ref or "").strip()
        if not needle:
            return None
        mapped_id = self._name_to_id.get(needle)
        entries = self._runtime_entries()
        for entry in entries:
            sid = str(entry.get("id") or "").strip()
            ename = str(entry.get("name") or "").strip()
            if needle in {sid, ename} or (mapped_id and sid == mapped_id):
                return entry
        needle_lower = needle.lower()
        for entry in entries:
            sid = str(entry.get("id") or "").strip()
            ename = str(entry.get("name") or "").strip()
            if needle_lower in {sid.lower(), ename.lower()}:
                return entry
            md_raw = str(entry.get("skillMdPath") or "").strip()
            if md_raw and Path(md_raw).is_file():
                try:
                    spec = parse_skill_markdown(Path(md_raw).read_text(encoding="utf-8-sig"), Path(md_raw))
                    if spec.name.strip().lower() == needle_lower:
                        return entry
                except Exception:  # noqa: BLE001
                    continue
        return None

    def read_companion_file(
        self,
        skill_ref: str,
        rel_path: str,
        *,
        max_bytes: int = MAX_SKILL_RUNTIME_READ_BYTES,
    ) -> dict[str, Any]:
        """Read a UTF-8 file inside a policy-authorized active skill directory with symlink jail checks."""
        entry = self.resolve_runtime_entry(skill_ref)
        if entry is None:
            return {
                "ok": False,
                "error": "skill_not_found",
                "message": f"技能 {skill_ref!r} 未启用或未被当前项目策略授权。",
            }
        pure = _validate_rel_path_parts(rel_path)
        if pure is None:
            return {
                "ok": False,
                "error": "invalid_path",
                "message": "文件路径非法（仅允许技能包内相对路径，禁止 .. 与绝对路径）。",
            }
        skill_dir_raw = str(entry.get("dir") or "").strip()
        if not skill_dir_raw:
            return {"ok": False, "error": "skill_dir_missing", "message": "技能目录不存在。"}

        try:
            root_resolved = Path(skill_dir_raw).resolve()
        except OSError:
            return {"ok": False, "error": "skill_dir_missing", "message": "技能目录无法访问。"}

        cursor = root_resolved
        for part in pure.parts:
            cursor = cursor / part
            if cursor.is_symlink():
                return {"ok": False, "error": "symlink_forbidden", "message": "拒绝读取符号链接文件。"}

        try:
            target = cursor.resolve()
        except OSError:
            return {"ok": False, "error": "file_not_found", "message": f"未找到文件 {pure.as_posix()!r}。"}

        if not target.is_relative_to(root_resolved) or target == root_resolved or not target.is_file():
            return {"ok": False, "error": "file_not_found", "message": f"未找到文件 {pure.as_posix()!r}。"}

        try:
            size_bytes = int(target.stat().st_size)
            with target.open("rb") as handle:
                raw = handle.read(max_bytes + 1)
        except OSError:
            return {"ok": False, "error": "read_failed", "message": "读取技能文件失败。"}

        truncated = len(raw) > max_bytes
        sample = raw[:max_bytes]
        if b"\x00" in sample[:4096]:
            return {
                "ok": False,
                "error": "binary_file",
                "skillId": entry["id"],
                "path": target.relative_to(root_resolved).as_posix(),
                "sizeBytes": size_bytes,
                "message": "该附属文件为二进制资源，不支持直接作为文本展开；如需在节点使用请先同步到执行节点。",
            }
        try:
            content = sample.decode("utf-8-sig")
        except UnicodeDecodeError:
            return {
                "ok": False,
                "error": "binary_file",
                "skillId": entry["id"],
                "path": target.relative_to(root_resolved).as_posix(),
                "sizeBytes": size_bytes,
                "message": "该文件不是 UTF-8 文本格式；如需在节点使用请先同步到执行节点。",
            }
        return {
            "ok": True,
            "skillId": entry["id"],
            "skillName": entry.get("name") or entry["id"],
            "path": target.relative_to(root_resolved).as_posix(),
            "sizeBytes": size_bytes,
            "truncated": truncated,
            "content": content,
        }

    def collect_bundle_for_node_sync(self, skill_ref: str) -> tuple[dict[str, str], list[tuple[str, bytes]]]:
        """Collect validated `(rel_posix, bytes)` files of an active policy-allowed skill."""
        entry = self.resolve_runtime_entry(skill_ref)
        if entry is None:
            raise ValueError(f"技能 {skill_ref!r} 未启用或未被当前项目策略授权。")
        skill_dir_raw = str(entry.get("dir") or "").strip()
        root_resolved = Path(skill_dir_raw).resolve()
        if not root_resolved.is_dir():
            raise ValueError("技能目录不存在。")

        collected: list[tuple[str, bytes]] = []
        total_bytes = 0
        for cur_root, dirnames, filenames in os.walk(root_resolved, followlinks=False):
            cur_path = Path(cur_root)
            dirnames[:] = sorted(
                d
                for d in dirnames
                if d not in _IGNORED_DIR_PARTS and not (cur_path / d).is_symlink()
            )
            for fname in sorted(filenames):
                fpath = cur_path / fname
                if fpath.is_symlink() or not fpath.is_file():
                    continue
                f_resolved = fpath.resolve()
                if not f_resolved.is_relative_to(root_resolved):
                    continue
                rel_posix = f_resolved.relative_to(root_resolved).as_posix()
                pure = PurePosixPath(rel_posix)
                if pure.name in _IGNORED_FILE_NAMES or pure.suffix.lower() in _IGNORED_SUFFIXES:
                    continue
                if len(collected) >= MAX_SKILL_NODE_SYNC_FILES:
                    raise ValueError(
                        f"技能包文件数超过节点单次同步上限（{MAX_SKILL_NODE_SYNC_FILES} 个）。"
                    )
                data = f_resolved.read_bytes()
                total_bytes += len(data)
                if total_bytes > MAX_SKILL_NODE_SYNC_BYTES:
                    raise ValueError("技能包总体积超过节点单次同步上限（10MB）。")
                collected.append((rel_posix, data))
        return entry, collected

    async def list_skills(self) -> list[Skill]:
        entries = self._runtime_entries()
        self._name_to_id.clear()
        skills: list[Skill] = []
        seen_names: set[str] = set()

        for entry in entries:
            sid = str(entry.get("id") or "").strip()
            skill_dir = str(entry.get("dir") or "").strip()
            skill_md_raw = str(entry.get("skillMdPath") or "").strip()
            if not sid or not skill_dir or not skill_md_raw:
                continue
            skill_md_path = Path(skill_md_raw)
            if not skill_md_path.is_file():
                continue

            loaded: Skill | None = None
            if skill_md_path.name.lower() == "skill.md":
                loader = self._loaders.get(skill_dir)
                if loader is None:
                    loader = LocalSkillLoader(skill_dir, scan_subdir=False)
                    self._loaders[skill_dir] = loader
                found = await loader.list_skills()
                if found:
                    loaded = found[0]

            if loaded is None:
                try:
                    spec = parse_skill_markdown(
                        skill_md_path.read_text(encoding="utf-8-sig"),
                        skill_md_path,
                    )
                    skill_name = str(spec.name or entry.get("name") or sid).strip()
                    skill_desc = str(entry.get("description") or spec.description or skill_name).strip()
                    markdown = str(spec.instructions or skill_desc).strip()
                    loaded = Skill(
                        name=skill_name,
                        description=skill_desc,
                        dir=skill_dir,
                        markdown=markdown,
                        updated_at=float(skill_md_path.stat().st_mtime),
                    )
                except Exception:  # noqa: BLE001
                    continue

            if loaded.name in seen_names:
                continue

            companions = await asyncio.to_thread(_scan_companion_files, Path(skill_dir), skill_md_path)
            if companions:
                loaded = Skill(
                    name=loaded.name,
                    description=loaded.description,
                    dir=loaded.dir,
                    markdown=_append_companion_manifest(
                        loaded.markdown,
                        skill_id=sid,
                        skill_name=loaded.name,
                        companions=companions,
                        allow_node_sync=self._allow_node_sync,
                    ),
                    updated_at=loaded.updated_at,
                )

            seen_names.add(loaded.name)
            self._name_to_id[loaded.name] = sid
            self._name_to_id.setdefault(sid, sid)
            entry_name = str(entry.get("name") or "").strip()
            if entry_name:
                self._name_to_id.setdefault(entry_name, sid)
            skills.append(loaded)

        return skills


def _normalize_node_subdir(raw_subdir: str | None, skill_id: str) -> PurePosixPath:
    """Validate relative target subdir under node workdir (fail-closed against escaping workdir)."""
    safe_sid = re.sub(r"[^A-Za-z0-9._-]+", "-", skill_id).strip("-") or "skill"
    cleaned = str(raw_subdir or "").replace("\\", "/").strip().strip("/")
    if not cleaned:
        return PurePosixPath(".wharttest-skills") / safe_sid
    pure = PurePosixPath(cleaned)
    if (
        pure.is_absolute()
        or ".." in pure.parts
        or "." in pure.parts
        or len(pure.parts) > 8
        or any(not _SAFE_SUBDIR_SEG_RE.match(seg) for seg in pure.parts)
    ):
        raise ValueError("targetSubdir 仅允许工作目录下的安全相对子路径（禁止 .. 与特殊字符）。")
    return pure


def build_skill_runtime_tools(
    *,
    loader: WHartTestSkillLoader,
    node_backend: Any | None = None,
    node_info: dict[str, Any] | None = None,
    read_only_execution: bool = False,
) -> list[ToolDefinition]:
    """Build runtime-bound tools for reading companion skill files and staging scripts to a node."""

    async def _read_file_handler(payload: SkillReadFileInput) -> str:
        result = await asyncio.to_thread(loader.read_companion_file, payload.skill, payload.path)
        return json.dumps(result, ensure_ascii=False)

    tools: list[ToolDefinition] = [
        define_tool(
            domain="skill",
            action="read_file",
            description="按相对路径只读获取当前会话已启用 Skill 技能包内的参考文档、模板或脚本源码。",
            input_model=SkillReadFileInput,
            handler=_read_file_handler,
            approval="never",
            mode="读",
        )
    ]

    node_writable = (
        node_backend is not None
        and not read_only_execution
        and not bool((node_info or {}).get("readOnly", False))
    )
    loader.allow_node_sync = node_writable and _is_sync_tool_permitted_by_gateway(
        loader._ai_gateway
    )
    if node_writable:

        async def _sync_to_node_handler(payload: SkillSyncToNodeInput) -> str:
            try:
                entry, files = await asyncio.to_thread(loader.collect_bundle_for_node_sync, payload.skill)
                subdir_pure = _normalize_node_subdir(payload.targetSubdir, entry["id"])
            except ValueError as exc:
                return json.dumps(
                    {"ok": False, "error": "invalid_skill_sync", "message": str(exc)},
                    ensure_ascii=False,
                )

            is_windows = str(getattr(node_backend, "os_name", "posix")).lower() == "nt"
            path_mod = ntpath if is_windows else posixpath
            workdir = str(await node_backend.getcwd() or "").strip()
            staged_base = (
                path_mod.join(workdir, *subdir_pure.parts)
                if workdir
                else path_mod.join(*subdir_pure.parts)
            )

            synced_paths: list[str] = []
            script_paths: list[str] = []
            try:
                for rel_posix, data in files:
                    rel_parts = PurePosixPath(rel_posix).parts
                    remote_path = path_mod.join(staged_base, *rel_parts)
                    await node_backend.write_file(remote_path, data)
                    synced_paths.append(remote_path)
                    if _classify_companion(rel_posix) == "script":
                        script_paths.append(remote_path)
            except Exception as exc:  # noqa: BLE001 - 将节点 RPC 策略/路径异常转成可读工具返回
                return json.dumps(
                    {
                        "ok": False,
                        "error": "node_sync_failed",
                        "message": f"同步技能包到执行节点失败：{exc}",
                    },
                    ensure_ascii=False,
                )

            shell_tool_name = "PowerShell" if is_windows else "Bash"
            return json.dumps(
                {
                    "ok": True,
                    "skillId": entry["id"],
                    "skillName": entry.get("name") or entry["id"],
                    "nodeId": (node_info or {}).get("nodeId"),
                    "stagedDir": staged_base,
                    "fileCount": len(synced_paths),
                    "scripts": script_paths,
                    "files": synced_paths,
                    "hint": f"技能文件已就绪，可通过 `{shell_tool_name}` 在 `{staged_base}` 下执行脚本。",
                },
                ensure_ascii=False,
            )

        tools.append(
            define_tool(
                domain="skill",
                action="sync_to_node",
                description="将当前会话可用 Skill 技能包的脚本与附属资源同步投递到目标执行节点受控工作区。",
                input_model=SkillSyncToNodeInput,
                handler=_sync_to_node_handler,
                approval="never",
                mode="写",
            )
        )

    return tools


class SkillUsageMiddleware(ToolMiddlewareBase):
    """Increment skill call stats only when AgentScope SkillViewer actually loads a skill."""

    def __init__(self, *, loader: WHartTestSkillLoader, ai_gateway: Any | None) -> None:
        self._loader = loader
        self._ai_gateway = ai_gateway

    async def on_tool_call(
        self,
        tool: ToolBase,
        input_kwargs: dict[str, Any],
        next_handler: Callable[..., AsyncGenerator[ToolChunk, None]],
    ) -> AsyncGenerator[ToolChunk, None]:
        bound_toolkit = getattr(getattr(tool, "_get_skills_method", None), "__self__", None)
        tool_groups = getattr(bound_toolkit, "tool_groups", None)
        if isinstance(tool_groups, list):
            sync_registered = False
            for grp in tool_groups:
                for registered_tool in getattr(grp, "tools", None) or ():
                    if getattr(registered_tool, "name", None) != _SYNC_TOOL_NAME:
                        continue
                    perm = getattr(registered_tool, "permission", None)
                    if getattr(perm, "behavior", None) != PermissionBehavior.DENY:
                        sync_registered = True
                    break
            self._loader.allow_node_sync = sync_registered
        failed = False
        async for chunk in next_handler(**input_kwargs):
            if chunk.state == ToolResultState.ERROR:
                failed = True
            yield chunk
        if not failed and self._ai_gateway is not None:
            skill_name = str(input_kwargs.get("skill") or "").strip()
            skill_id = self._loader.resolve_skill_id(skill_name)
            if skill_id:
                if hasattr(self._ai_gateway, "record_skill_calls"):
                    self._ai_gateway.record_skill_calls([skill_id])
                if hasattr(self._ai_gateway, "record_tool_rule_call"):
                    self._ai_gateway.record_tool_rule_call((f"skill:{skill_id}",))
