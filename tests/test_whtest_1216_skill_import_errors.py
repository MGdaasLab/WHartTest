"""WHTEST-1216 回归：Skills 导入按 ID 新建，ID 被占用时报「已被占用」而不是「技能不存在」。

根因：`_commit_staged_skill_import` / `create_skill` 复用了「修改已有条目」的归属判权
（`_resolve_skill_write_scope` → `ensure_item_writable`）。Skill ID 是全局唯一命名空间，别人以私有
方式导入过同一个 ID 时，该记录对当前用户不可见，于是按 ID 新建的导入拿到了按条目寻址才该给的
404 `skill_not_found`「技能不存在或已卸载。」；前端 `describeSkillError` 又把一切 404 说成
「技能不存在或已卸载，请刷新后重试」，正好说反——用户填的 ID 不是不存在，而是被占用。

修法：按 ID 新建 / 覆盖导入（压缩包、文件夹、单文件 SKILL.md）先过 `_ensure_skill_id_available`：
ID 命中当前用户看不到的记录 → 409 `skill_id_taken`（不带归属 / 范围 / 内容）。详情、开关、删除等
按条目寻址的读写，以及技能市场安装（slug 换不了，WHTEST-1166 的设计），仍一律 404 不泄露存在性。
另：包内没有 SKILL.md 单独回 `skill_package_missing_skill_md`；包内目录名与 ID 不一致时照常按 ID
安装，并把目录名以 `sourceDirName` 带回给前端说明。
"""

from __future__ import annotations

import io
import json
import re
import tarfile
import zipfile
from pathlib import Path
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from wharttest_contracts import ServiceError
from wharttest_server import create_app
from wharttest_services.ai_gateway import CoreAiGatewayService

ADMIN = "u-admin"
ALICE = "u-alice"
BOB = "u-bob"

WORK_REPORT_MD = """---
name: 工作汇报
description: 按本周提交与版本变更生成工作汇报。
version: 1.0.0
tags: [report]
---
Read the week's commits and write the report.
"""


def _skill_md(version: str = "1.0.0", name: str = "工作汇报") -> str:
    return WORK_REPORT_MD.replace("version: 1.0.0", f"version: {version}").replace(
        "name: 工作汇报", f"name: {name}"
    )


def _new_client(app: Any) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


def _make_zip(files: dict[str, bytes | str]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for rel_path, content in files.items():
            zf.writestr(rel_path, content.encode("utf-8") if isinstance(content, str) else content)
    return buf.getvalue()


def _make_targz(files: dict[str, bytes | str]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for rel_path, content in files.items():
            raw = content.encode("utf-8") if isinstance(content, str) else content
            info = tarfile.TarInfo(name=rel_path)
            info.size = len(raw)
            tf.addfile(info, io.BytesIO(raw))
    return buf.getvalue()


def _package(version: str = "1.0.0") -> bytes:
    return _make_zip(
        {
            "WORK_REPORT/SKILL.md": _skill_md(version),
            "WORK_REPORT/scripts/build.py": "print('report')\n",
        }
    )


def _gateway(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> CoreAiGatewayService:
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    return CoreAiGatewayService()


def _expect_error(fn: Any, *, code: str, status: int) -> ServiceError:
    with pytest.raises(ServiceError) as exc_info:
        fn()
    assert exc_info.value.code == code
    assert exc_info.value.http_status == status
    return exc_info.value


async def _login_member(admin: AsyncClient, client: AsyncClient, email: str, password: str) -> str:
    """建一个只有 project.view 的成员（可自助导入私有技能）并登录，返回其 user id。"""
    orgs = (await admin.get("/api/v1/organizations")).json()["items"]
    root_name = next((o["name"] for o in orgs if o.get("isRoot")), orgs[0]["name"])
    role_code = f"t1216-member-{email.split('@')[0]}"
    role_resp = await admin.post(
        "/api/v1/roles",
        json={
            "code": role_code,
            "name": role_code,
            "permissions": ["project.view"],
            "assignable": True,
        },
    )
    assert role_resp.status_code in (200, 201), role_resp.text
    invited = await admin.post(
        "/api/v1/users/invite",
        json={
            "email": email,
            "displayName": email.split("@")[0],
            "role": role_code,
            "orgName": root_name,
            "initialPassword": password,
        },
    )
    assert invited.status_code == 200, invited.text
    login = await client.post("/api/v1/auth/login", json={"email": email, "password": password})
    assert login.status_code == 200, login.text
    me = await client.get("/api/v1/auth/me")
    return str(me.json()["userId"])


def _skill_dirs(tmp_path: Path) -> list[str]:
    return sorted(p.name for p in (tmp_path / "storage" / "skills").iterdir())


def _import_attempts(gw: CoreAiGatewayService, actor: str, manage: bool) -> list[Any]:
    """四种「按 ID 新建」的来源，全部指向同一个已被占用的 skill id。"""
    kwargs = {"user_id": actor, "can_manage": manage, "skill_id": "work-report", "overwrite": True}
    folder_entries = [("WORK_REPORT/SKILL.md", _skill_md().encode("utf-8"))]
    return [
        lambda: gw.import_skill_archive("WORK_REPORT.zip", _package(), **kwargs),
        lambda: gw.import_skill_archive(
            "WORK_REPORT.tar.gz", _make_targz({"WORK_REPORT/SKILL.md": _skill_md()}), **kwargs
        ),
        lambda: gw.import_skill_folder(folder_entries, folder_name="WORK_REPORT", **kwargs),
        lambda: gw.create_skill(
            {"id": "work-report", "name": "工作汇报", "markdown": _skill_md(), "overwrite": True},
            user_id=actor,
            can_manage=manage,
        ),
    ]


@pytest.mark.asyncio
async def test_whtest_1216_import_skill_id_taken_by_invisible_skill_reports_conflict(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """复现缺陷场景（真实登录态）：同事私有导入过 work-report，测试者勾「覆盖同名」再导入同 ID。"""
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    app = create_app(require_auth=True)
    gateway = app.state.runtime.core.ai_gateway
    package = _package()

    async with _new_client(app) as admin, _new_client(app) as colleague, _new_client(app) as tester:
        login_admin = await admin.post(
            "/api/v1/auth/login",
            json={"email": "admin@admin.com", "password": "123456"},
        )
        assert login_admin.status_code == 200, login_admin.text
        colleague_uid = await _login_member(
            admin, colleague, "t1216-colleague@example.com", "ColleaguePass!123"
        )
        tester_uid = await _login_member(
            admin, tester, "t1216-tester@example.com", "TesterPass!123"
        )

        # 同事先把 WORK_REPORT.zip 以私有导入（普通成员的缺省可见范围就是私有）。
        first = await colleague.post(
            "/api/v1/ai/skills/import",
            data={"skillId": "work-report", "scope": "private"},
            files={"file": ("WORK_REPORT.zip", package, "application/zip")},
        )
        assert first.status_code == 200, first.text
        assert first.json()["id"] == "work-report"
        assert first.json()["scope"] == "private"
        colleague_record = dict(gateway._skills["work-report"])

        # 缺陷场景：测试者看不到同事的私有技能，勾选「覆盖同名已安装技能」+ 私有再导入同一个 ID。
        # 修复前：404 skill_not_found「技能不存在或已卸载。」；修复后：409 skill_id_taken。
        for form in (
            {"skillId": "work-report", "overwrite": "true", "scope": "private"},
            {"skillId": "work-report", "scope": "private"},
        ):
            resp = await tester.post(
                "/api/v1/ai/skills/import",
                data=form,
                files={"file": ("WORK_REPORT.zip", package, "application/zip")},
            )
            assert resp.status_code == 409, resp.text
            body = resp.json()
            assert body["code"] == "skill_id_taken"
            assert (
                body["message"]
                == "Skill ID「work-report」已被占用，当前账号无法覆盖，请更换 Skill ID。"
            )
            assert "不存在" not in body["message"]
            # 不泄露归属 / 可见范围 / 同事账号。
            assert "ownerUserId" not in resp.text
            assert colleague_uid not in resp.text
            assert "scope" not in body

        # 管理员同样看不到、也不能覆盖别人的私有技能：一样是「ID 被占用」。
        admin_resp = await admin.post(
            "/api/v1/ai/skills/import",
            data={"skillId": "work-report", "overwrite": "true", "scope": "private"},
            files={"file": ("WORK_REPORT.zip", package, "application/zip")},
        )
        assert admin_resp.status_code == 409, admin_resp.text
        assert admin_resp.json()["code"] == "skill_id_taken"

        # 另外两种导入方式（技能文件夹、单文件 SKILL.md）走同一口径。
        folder_resp = await tester.post(
            "/api/v1/ai/skills/import",
            data={
                "pathsJson": json.dumps(["WORK_REPORT/SKILL.md", "WORK_REPORT/scripts/build.py"]),
                "folderName": "WORK_REPORT",
                "skillId": "work-report",
                "overwrite": "true",
                "scope": "private",
            },
            files=[
                ("files", ("SKILL.md", _skill_md().encode("utf-8"), "text/markdown")),
                ("files", ("build.py", b"print('report')\n", "text/x-python")),
            ],
        )
        assert folder_resp.status_code == 409, folder_resp.text
        assert folder_resp.json()["code"] == "skill_id_taken"
        markdown_resp = await tester.post(
            "/api/v1/ai/skills",
            json={
                "id": "work-report",
                "name": "工作汇报",
                "markdown": _skill_md(),
                "overwrite": True,
                "scope": "private",
            },
        )
        assert markdown_resp.status_code == 409, markdown_resp.text
        assert markdown_resp.json()["code"] == "skill_id_taken"

        # 被拒绝的导入不改动同事的技能，也不留半成品目录。
        assert gateway._skills["work-report"] == colleague_record
        assert _skill_dirs(tmp_path) == ["work-report"]
        assert (tmp_path / "storage" / "skills" / "work-report" / "SKILL.md").read_text(
            encoding="utf-8"
        ) == _skill_md()

        # 按条目寻址的读取对看不到的人仍一律 404（不泄露存在性），不受导入口径影响。
        detail = await admin.get("/api/v1/ai/skills/work-report")
        assert detail.status_code == 404
        assert detail.json()["code"] == "skill_not_found"

        # 换一个 Skill ID 后导入成功：导入功能正常，记录归测试者私有。
        ok = await tester.post(
            "/api/v1/ai/skills/import",
            data={"skillId": "work-report-mine", "scope": "private"},
            files={"file": ("WORK_REPORT.zip", package, "application/zip")},
        )
        assert ok.status_code == 200, ok.text
        mine = ok.json()
        assert mine["id"] == "work-report-mine"
        assert mine["scope"] == "private"
        assert mine["ownerUserId"] == tester_uid
        assert mine["name"] == "工作汇报"
        assert (tmp_path / "storage" / "skills" / "work-report-mine" / "SKILL.md").is_file()
        assert _skill_dirs(tmp_path) == ["work-report", "work-report-mine"]

        # 本人再导入一次、勾覆盖：正常覆盖更新（同名覆盖分支）。
        again = await tester.post(
            "/api/v1/ai/skills/import",
            data={"skillId": "work-report-mine", "overwrite": "true", "scope": "private"},
            files={"file": ("WORK_REPORT.zip", _package("1.1.0"), "application/zip")},
        )
        assert again.status_code == 200, again.text
        assert again.json()["version"] == "1.1.0"
        # 不勾覆盖：同名冲突仍是 409 skill_already_exists，提示去勾「覆盖」。
        conflict = await tester.post(
            "/api/v1/ai/skills/import",
            data={"skillId": "work-report-mine", "scope": "private"},
            files={"file": ("WORK_REPORT.zip", package, "application/zip")},
        )
        assert conflict.status_code == 409, conflict.text
        assert conflict.json()["code"] == "skill_already_exists"
        assert "不存在" not in conflict.json()["message"]


@pytest.mark.asyncio
async def test_whtest_1216_missing_skill_md_and_dir_mismatch_are_reported_accurately(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """压缩包里没有 SKILL.md、ID 与目录名不一致两个分支：准确错误码 / 如实带回目录名。"""
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    app = create_app(require_auth=True)

    async with _new_client(app) as admin:
        login = await admin.post(
            "/api/v1/auth/login",
            json={"email": "admin@admin.com", "password": "123456"},
        )
        assert login.status_code == 200, login.text

        # 压缩包里没有 SKILL.md（zip / tar.gz / 文件夹）：专属错误码，而不是笼统的「包无效」。
        no_md_zip = _make_zip({"WORK_REPORT/README.md": "no skill here"})
        no_md_tgz = _make_targz({"WORK_REPORT/README.md": "no skill here"})
        for name, payload in (("WORK_REPORT.zip", no_md_zip), ("WORK_REPORT.tgz", no_md_tgz)):
            resp = await admin.post(
                "/api/v1/ai/skills/import",
                files={"file": (name, payload, "application/octet-stream")},
            )
            assert resp.status_code == 400, resp.text
            assert resp.json()["code"] == "skill_package_missing_skill_md"
            assert resp.json()["message"] == "技能包内未找到 SKILL.md。"
        folder_no_md = await admin.post(
            "/api/v1/ai/skills/import",
            data={"pathsJson": json.dumps(["WORK_REPORT/README.md"]), "folderName": "WORK_REPORT"},
            files=[("files", ("README.md", b"no skill here", "text/plain"))],
        )
        assert folder_no_md.status_code == 400, folder_no_md.text
        assert folder_no_md.json()["code"] == "skill_package_missing_skill_md"
        assert _skill_dirs(tmp_path) == []

        # ID 与目录名不一致：显式 ID 优先，包内目录按 ID 安装，并把原目录名带回。
        renamed = await admin.post(
            "/api/v1/ai/skills/import",
            data={"skillId": "weekly-report", "scope": "private"},
            files={
                "file": (
                    "WORK_REPORT.zip",
                    _make_zip({"legacy-dir-name/SKILL.md": _skill_md()}),
                    "application/zip",
                )
            },
        )
        assert renamed.status_code == 200, renamed.text
        assert renamed.json()["id"] == "weekly-report"
        assert renamed.json()["sourceDirName"] == "legacy-dir-name"
        assert (tmp_path / "storage" / "skills" / "weekly-report" / "SKILL.md").is_file()
        assert not (tmp_path / "storage" / "skills" / "legacy-dir-name").exists()
        # 记录本身不带 sourceDirName（只给导入响应做提示用）。
        assert "sourceDirName" not in app.state.runtime.core.ai_gateway._skills["weekly-report"]

        # 不填 ID：按压缩包文件名推导（目录名不参与）。
        derived = await admin.post(
            "/api/v1/ai/skills/import",
            files={
                "file": (
                    "WORK_REPORT.zip",
                    _make_zip({"totally-different/SKILL.md": _skill_md()}),
                    "application/zip",
                )
            },
        )
        assert derived.status_code == 200, derived.text
        assert derived.json()["id"] == "work_report"
        assert derived.json()["sourceDirName"] == "totally-different"

        # 推导不出 ID 的压缩包名（全中文）：回落随机 ID，目录名照样带回。
        random_id = await admin.post(
            "/api/v1/ai/skills/import",
            files={
                "file": ("工作汇报.zip", _make_zip({"SKILL.md": _skill_md()}), "application/zip")
            },
        )
        assert random_id.status_code == 200, random_id.text
        assert re.fullmatch(r"skill-[0-9a-f]{6}", random_id.json()["id"])
        assert random_id.json()["sourceDirName"] == ""


def test_whtest_1216_gateway_import_branches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """网关层分支矩阵：本人覆盖、公共技能占用、无主脏记录、三种来源，以及市场安装口径不变。"""
    gw = _gateway(tmp_path, monkeypatch)
    skills_root = tmp_path / "storage" / "skills"

    first = gw.import_skill_archive(
        "WORK_REPORT.zip", _package(), skill_id="work-report", scope="private", user_id=ALICE
    )
    assert first["id"] == "work-report"
    assert first["sourceDirName"] == "WORK_REPORT"

    # 本人再导入：不勾覆盖 → 409 skill_already_exists；勾覆盖 → 更新并保留启停与调用次数。
    dup = _expect_error(
        lambda: gw.import_skill_archive(
            "WORK_REPORT.zip", _package(), skill_id="work-report", user_id=ALICE
        ),
        code="skill_already_exists",
        status=409,
    )
    assert "不存在" not in dup.message
    gw.toggle_skill("work-report", False, user_id=ALICE)
    gw.record_skill_calls(["work-report"])
    updated = gw.import_skill_archive(
        "WORK_REPORT.zip",
        _package("2.0.0"),
        skill_id="work-report",
        overwrite=True,
        scope="private",
        user_id=ALICE,
    )
    assert (updated["version"], updated["enabled"], updated["calls"]) == ("2.0.0", False, 1)
    assert updated["ownerUserId"] == ALICE

    # 他人（含管理员）以压缩包 / tar.gz / 文件夹 / 单文件四种来源撞上同一个 ID：一律 409 skill_id_taken。
    for actor, manage in ((BOB, False), (ADMIN, True)):
        for invoke in _import_attempts(gw, actor, manage):
            taken = _expect_error(invoke, code="skill_id_taken", status=409)
            assert "不存在" not in taken.message
            assert "work-report" in taken.message
    assert gw._skills["work-report"]["version"] == "2.0.0"
    assert gw._skills["work-report"]["ownerUserId"] == ALICE
    assert sorted(p.name for p in skills_root.iterdir()) == ["work-report"]

    # 私有但没有 owner 的脏记录：对任何人不可见，同样只说「ID 被占用」。
    gw._skills["orphan-skill"] = {
        "id": "orphan-skill",
        "name": "Orphan",
        "enabled": True,
        "scope": "private",
        "path": str(skills_root / "work-report" / "SKILL.md"),
    }
    for actor in (ALICE, ADMIN):
        _expect_error(
            lambda actor=actor: gw.create_skill(
                {"id": "orphan-skill", "name": "x", "markdown": _skill_md()}, user_id=actor
            ),
            code="skill_id_taken",
            status=409,
        )

    # 公共技能占用了 ID：无管理权限者覆盖不了（403 码不变，前端据「与已安装技能同名」给准确措辞），
    # 管理员可以覆盖，范围沿用公共。
    gw.create_skill(
        {"id": "pub-report", "name": "公共汇报", "markdown": _skill_md(name="公共汇报")},
        user_id=ADMIN,
        can_manage=True,
    )
    _expect_error(
        lambda: gw.import_skill_archive(
            "pub.zip", _package(), skill_id="pub-report", overwrite=True, user_id=ALICE
        ),
        code="public_item_forbidden",
        status=403,
    )
    assert gw._skills["pub-report"]["name"] == "公共汇报"
    over = gw.import_skill_archive(
        "pub.zip",
        _package("3.0.0"),
        skill_id="pub-report",
        overwrite=True,
        user_id=ADMIN,
        can_manage=True,
    )
    assert (over["scope"], over["version"], over["ownerUserId"]) == ("public", "3.0.0", None)

    # 包里没有 SKILL.md：专属错误码（导入口径；与包结构冲突等「包无效」区分开）。
    _expect_error(
        lambda: gw.import_skill_archive(
            "noskill.zip", _make_zip({"README.md": "x"}), user_id=ALICE
        ),
        code="skill_package_missing_skill_md",
        status=400,
    )

    # 技能市场安装的 slug 由市场给定、换不了 ID：沿用既有设计（WHTEST-1166），不可见仍 404，
    # 且在任何网络请求之前就拒绝。
    monkeypatch.setattr(
        gw,
        "_skillhub",
        lambda: pytest.fail("store install must reject before contacting SkillHub"),
    )
    _expect_error(
        lambda: gw.install_from_skill_store("work-report", user_id=BOB, scope="private"),
        code="skill_not_found",
        status=404,
    )
