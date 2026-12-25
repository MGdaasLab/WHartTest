"""Requirement change notifications for the bundled test-cases plugin.

Requirements Management reports deleted / changed requirements through the export
`cases.notify_requirement_change@1`; the mark lands on the linked-requirement snapshot of every
case that links the requirement (`change: {state, at}`) and the page renders it (deleted = red
strikethrough, changed = yellow change mark).
"""

from __future__ import annotations

import importlib.util
import json
import re
import shutil
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
import yaml
from fastapi.testclient import TestClient
from wharttest_server.app import create_app
from wharttest_server.runtime import PlatformRuntime

pytestmark = pytest.mark.heavy

REPO_ROOT = Path(__file__).resolve().parents[1]
PLUGIN_DIR = REPO_ROOT / "bundled-plugins" / "test-cases"
BACKEND_DIR = PLUGIN_DIR / "backend"
PLUGIN_ID = "com.wharttest.test-cases"

HOST = {"tenantId": "t-1", "projectId": "p-1", "userId": "u-1", "userDisplayName": "Tester"}
V1 = {"projectVersionId": "ver-1"}
V2 = {"projectVersionId": "ver-2"}
ADMIN_EMAIL = "admin@admin.com"
ADMIN_PASSWORD = "123456"
NOTIFY = "cases/notify-requirement-change"
EXPORT = "cases.notify_requirement_change@1"

REF_A = {"id": "req-a", "code": "REQ-0001", "title": "手机号验证码登录"}
REF_B = {"id": "req-b", "code": "REQ-0002", "title": "账号锁定"}


# ---------- module loading (same isolation as test_test_cases_bundled_plugin) ----------


def _exec_module(key: str, filename: str) -> Any:
    spec = importlib.util.spec_from_file_location(key, BACKEND_DIR / filename)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[key] = mod
    spec.loader.exec_module(mod)
    return mod


@contextmanager
def _aliased(names: tuple[str, ...]) -> Iterator[None]:
    """Map the plugin's top-level import names to its own modules while a module body executes."""
    saved = {name: sys.modules.get(name) for name in names}
    try:
        for name in names:
            sys.modules[name] = sys.modules[f"_tc_reqchg_{name}"]
        yield
    finally:
        for name, mod in saved.items():
            if mod is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = mod


def _load() -> tuple[Any, Any]:
    """(worker, store) loaded by path under private names."""
    worker = sys.modules.get("_tc_reqchg_worker")
    if worker is None:
        for name in ("store", "ai_prompts", "xlsx"):
            _exec_module(f"_tc_reqchg_{name}", f"{name}.py")
        with _aliased(("xlsx",)):
            _exec_module("_tc_reqchg_exports", "exports.py")
        with _aliased(("store", "xlsx")):
            _exec_module("_tc_reqchg_imports", "imports.py")
        with _aliased(("store", "ai_prompts", "exports", "imports", "xlsx")):
            worker = _exec_module("_tc_reqchg_worker", "worker.py")
    return worker, sys.modules["_tc_reqchg_store"]


@pytest.fixture()
def rt(tmp_path: Path) -> Any:
    worker, store = _load()
    return worker.TestCasesRuntime(store.TestCasesStore(tmp_path / "data"))


def _case(rt: Any, title: str, refs: list[dict[str, str]], version: dict[str, Any] = V1) -> Any:
    res = rt.handle_invoke(
        "cases/create", {**HOST, **version, "title": title, "requirements": refs, "_host": HOST}
    )
    assert res.get("ok") is True, res
    return res["item"]


def _notify(rt: Any, deleted: Any = None, changed: Any = None) -> dict[str, Any]:
    payload: dict[str, Any] = {"_host": HOST}
    if deleted is not None:
        payload["deleted"] = deleted
    if changed is not None:
        payload["changed"] = changed
    return rt.handle_invoke(NOTIFY, payload)


def _detail(rt: Any, case_id: str) -> dict[str, Any]:
    return rt.handle_invoke("cases/get", {**HOST, "id": case_id, "_host": HOST})["item"]


def _states(item: dict[str, Any]) -> list[Any]:
    return [ref.get("change", {}).get("state") for ref in item["requirements"]]


# ---------- worker / store ----------


def test_notification_marks_every_linked_case_in_every_version(rt: Any) -> None:
    """One notification marks each case that links the requirement, in every project version;
    a requirement nobody links is reported with zero cases instead of an error."""
    login = _case(rt, "输入正确验证码登录成功", [REF_A])
    locked = _case(rt, "连续输错 5 次锁定", [REF_A, REF_B])
    copied = _case(rt, "验证码过期后提示重新获取", [REF_A], version=V2)
    plain = _case(rt, "与需求无关的用例", [])

    # No projectVersionId anywhere: the mark addresses requirements, not a version to write into.
    res = _notify(rt, deleted=["req-a", "req-none"])
    assert res["ok"] is True
    assert res["changes"] == [
        {"id": "req-a", "change": "deleted", "cases": 3},
        {"id": "req-none", "change": "deleted", "cases": 0},
    ]
    for item in (login, locked, copied):
        marked = _detail(rt, item["id"])["requirements"][0]
        assert marked == {**REF_A, "change": {"state": "deleted", "at": marked["change"]["at"]}}
        assert marked["change"]["at"]
    # The sibling requirement of the two-requirement case is untouched.
    assert _detail(rt, locked["id"])["requirements"][1] == REF_B
    assert _detail(rt, plain["id"])["requirements"] == []


def test_latest_notification_wins_and_changed_refreshes_the_snapshot(rt: Any) -> None:
    """A requirement reported changed after it was reported deleted is shown as changed again;
    a change may carry the current code / title, which refresh the stored snapshot."""
    item = _case(rt, "输入正确验证码登录成功", [REF_A])
    _notify(rt, deleted=["req-a"])
    assert _states(_detail(rt, item["id"])) == ["deleted"]

    # A change without code / title keeps the last known snapshot (a missing value never blanks it).
    first = _notify(rt, changed=[{"id": "req-a"}])
    assert first["changes"] == [{"id": "req-a", "change": "changed", "cases": 1}]
    ref = _detail(rt, item["id"])["requirements"][0]
    assert (ref["code"], ref["title"], ref["change"]["state"]) == (
        "REQ-0001",
        "手机号验证码登录",
        "changed",
    )

    renamed = _notify(rt, changed=[{"id": "req-a", "code": "REQ-0009", "title": "手机号验证码登录（改）"}])
    assert renamed["changes"][0]["cases"] == 1
    ref = _detail(rt, item["id"])["requirements"][0]
    assert (ref["code"], ref["title"], ref["change"]["state"]) == (
        "REQ-0009",
        "手机号验证码登录（改）",
        "changed",
    )
    # List rows carry the mark on their requirement preview, so the page can paint it.
    row = rt.handle_invoke("cases/list", {**HOST, **V1, "_host": HOST})["items"][0]
    assert row["requirements"][0]["change"]["state"] == "changed"

    # Deleted keeps the last snapshot: nothing in that list can rewrite it.
    _notify(rt, deleted=["req-a"])
    ref = _detail(rt, item["id"])["requirements"][0]
    assert (ref["title"], ref["change"]["state"]) == ("手机号验证码登录（改）", "deleted")


def test_an_id_listed_as_deleted_and_changed_counts_as_changed(rt: Any) -> None:
    item = _case(rt, "输入正确验证码登录成功", [REF_A])
    res = _notify(rt, deleted=["req-a"], changed=[{"id": "req-a", "title": "恢复并改写后的标题"}])
    assert res["changes"] == [{"id": "req-a", "change": "changed", "cases": 1}]
    assert _detail(rt, item["id"])["requirements"][0]["title"] == "恢复并改写后的标题"


def test_saving_acknowledges_changed_marks_and_keeps_deleted_ones(rt: Any) -> None:
    """Saving a case confirms its links: `changed` marks go, `deleted` marks stay until the
    link is removed, and neither counts as an edit of the case."""
    item = _case(rt, "两条需求各带一种标记", [REF_A, REF_B])
    # Manual cases start approved: an edit would send the case back to pending.
    assert item["status"] == "approved"
    _notify(rt, changed=[{"id": "req-a"}], deleted=["req-b"])

    unchanged = rt.handle_invoke(
        "cases/update",
        {
            **HOST,
            **V1,
            "id": item["id"],
            "title": item["title"],
            "requirements": [REF_A, REF_B],
            "_host": HOST,
        },
    )
    assert unchanged["ok"] is True, unchanged
    saved = unchanged["item"]
    assert _states(saved) == [None, "deleted"]
    # Nothing but a mark moved: no history entry, no timestamp bump, the review status is kept.
    assert saved["status"] == "approved"
    assert saved["history"] == item["history"]
    assert saved["updatedAt"] == item["updatedAt"]

    # A client cannot plant or forge a mark: the field is written by the notification only.
    forged = rt.handle_invoke(
        "cases/update",
        {
            **HOST,
            **V1,
            "id": item["id"],
            "requirements": [{**REF_A, "change": {"state": "deleted", "at": "x"}}, REF_B],
            "_host": HOST,
        },
    )
    assert forged["item"]["requirements"][0] == REF_A
    assert _states(forged["item"]) == [None, "deleted"]

    # Removing the deleted link is what clears it; that save is a real edit (history + fields).
    removed = rt.handle_invoke(
        "cases/update", {**HOST, **V1, "id": item["id"], "requirements": [REF_A], "_host": HOST}
    )
    assert removed["item"]["requirements"] == [REF_A]
    assert len(removed["item"]["history"]) == len(item["history"]) + 1
    assert removed["item"]["history"][-1]["fields"] == ["requirementIds"]

    # A real edit of other fields keeps the deleted mark on the links that stay.
    other = _case(rt, "另一条关联已删除需求的用例", [REF_B])
    _notify(rt, deleted=["req-b"])
    edited = rt.handle_invoke(
        "cases/update", {**HOST, **V1, "id": other["id"], "title": "改个标题", "_host": HOST}
    )
    assert edited["item"]["title"] == "改个标题"
    assert _states(edited["item"]) == ["deleted"]
    assert edited["item"]["status"] == "pending"


def test_an_edit_next_to_an_acknowledged_mark_lists_only_the_edit(rt: Any) -> None:
    """A full-form save that edits a title while a `changed` mark is present: the history names
    the title alone, and the mark is still cleared."""
    item = _case(rt, "原始标题", [REF_A])
    _notify(rt, changed=[{"id": "req-a"}])
    edited = rt.handle_invoke(
        "cases/update",
        {**HOST, **V1, "id": item["id"], "title": "新标题", "requirements": [REF_A], "_host": HOST},
    )
    assert edited["item"]["history"][-1]["fields"] == ["title"]
    # An approved case goes back to pending on a real edit; the note still names the title alone.
    assert edited["item"]["history"][-1]["note"].startswith("更新：标题")
    assert _states(edited["item"]) == [None]


def test_notification_input_is_validated_before_any_case_is_marked(rt: Any) -> None:
    """The whole call is checked first: one malformed entry marks nothing."""
    item = _case(rt, "输入正确验证码登录成功", [REF_A])
    for deleted, changed in (
        (None, None),
        ([], []),
        ("req-a", None),
        (None, "req-a"),
        ([{"id": "req-a"}], None),
        (None, [{"code": "REQ-0001"}]),
        ([""], None),
        (None, [{"id": "req-a"}, "junk"]),
        ([f"req-{n}" for n in range(201)], None),
        ([f"req-{n}" for n in range(100)], [{"id": f"req-{n}"} for n in range(101)]),
    ):
        res = _notify(rt, deleted, changed)
        assert (res.get("ok"), res.get("code")) == (False, "invalid_input"), (deleted, changed)
    assert _states(_detail(rt, item["id"])) == [None]

    # Repeated ids are one change (the later entry wins); oversized code / title are clipped
    # like the snapshot they replace, never rejected.
    ok = _notify(
        rt,
        ["req-a", "req-a"],
        [{"id": "req-a"}, {"id": "req-a", "code": "x" * 80, "title": "t" * 400}],
    )
    assert ok["changes"] == [{"id": "req-a", "change": "changed", "cases": 1}]
    ref = _detail(rt, item["id"])["requirements"][0]
    assert len(ref["code"]) == 64 and len(ref["title"]) == 300
    # A container is not text: it reads as "no value", so the snapshot keeps its current members.
    odd = _notify(rt, None, [{"id": "req-a", "code": {"x": 1}, "title": ["t"]}])
    assert odd["changes"][0]["change"] == "changed"
    assert _detail(rt, item["id"])["requirements"][0]["code"] == "x" * 64
    # A change reason is plain text: control characters are stripped and length clipped.
    odd_reason = _notify(rt, None, [{"id": "req-a", "reason": "改" + "\x07" + "动" * 400}])
    assert odd_reason["changes"] == [{"id": "req-a", "change": "changed", "cases": 1}]
    reason = _detail(rt, item["id"])["requirements"][0]["change"]["reason"]
    assert "\x07" not in reason and len(reason) == 300 and reason.startswith("改动")


def test_list_rows_keep_a_marked_requirement_inside_the_preview_cap(rt: Any) -> None:
    """List rows preview the first 5 linked requirements; a mark on the 6th or later must
    still reach the page, so marked refs lead the (still capped) preview."""
    many = [{"id": f"req-{n}", "code": f"REQ-000{n}", "title": f"需求 {n}"} for n in range(1, 8)]
    item = _case(rt, "关联了七条需求的用例", many)
    row = rt.handle_invoke("cases/list", {**HOST, **V1, "_host": HOST})["items"][0]
    assert [ref["id"] for ref in row["requirements"]] == [ref["id"] for ref in many[:5]]
    assert row["requirementCount"] == 7

    _notify(rt, deleted=["req-7"])
    row = rt.handle_invoke("cases/list", {**HOST, **V1, "_host": HOST})["items"][0]
    assert [ref["id"] for ref in row["requirements"]] == ["req-7", "req-1", "req-2", "req-3", "req-4"]
    assert row["requirements"][0]["change"]["state"] == "deleted"
    assert len(row["requirements"]) == 5 and row["requirementCount"] == 7
    # The detail keeps every link in its stored order.
    assert [ref["id"] for ref in _detail(rt, item["id"])["requirements"]] == [ref["id"] for ref in many]


def test_notification_is_project_scoped(rt: Any) -> None:
    mine = _case(rt, "本项目关联该需求的用例", [REF_A])
    other_host = {**HOST, "projectId": "p-2"}
    theirs = rt.handle_invoke(
        "cases/create",
        {
            **HOST,
            **V1,
            "title": "别的项目关联同一需求的用例",
            "requirements": [REF_A],
            "_host": other_host,
        },
    )["item"]

    assert _notify(rt, deleted=["req-a"])["changes"][0]["cases"] == 1
    assert _states(_detail(rt, mine["id"])) == ["deleted"]
    theirs_now = rt.handle_invoke("cases/get", {"id": theirs["id"], "_host": other_host})["item"]
    assert _states(theirs_now) == [None]

    missing_project = rt.handle_invoke(NOTIFY, {"deleted": ["req-a"]})
    assert (missing_project["ok"], missing_project["code"]) == (False, "project_required")


def test_version_copy_carries_the_marks(rt: Any) -> None:
    """A version copy keeps the links, so it keeps what is true about them too."""
    _case(rt, "关联已删除需求的用例", [REF_A])
    _case(rt, "关联已变动需求的用例", [REF_B])
    _notify(rt, deleted=["req-a"], changed=[{"id": "req-b"}])

    copied = rt.handle_invoke(
        "library/clone-from-version",
        {**HOST, **V2, "fromVersionId": "ver-1", "fromVersionName": "v1.0.0", "_host": HOST},
    )
    assert copied == {"ok": True, "cases": 2}
    states = sorted(
        state
        for item in rt.handle_invoke("cases/list", {**HOST, **V2, "_host": HOST})["items"]
        for state in _states(item)
    )
    assert states == ["changed", "deleted"]


def test_change_mark_reads_cleanly_from_any_stored_shape() -> None:
    """The mark is plain JSON on the snapshot: old rows without it and corrupt members read cleanly."""
    _worker, store = _load()
    plain = {"id": "req-a", "code": "c", "title": "t"}
    assert store.load_requirement_refs(None) == []
    assert store.load_requirement_refs("not json") == []
    assert store.load_requirement_refs(json.dumps([plain])) == [plain]
    # A valid state without a timestamp is still a mark; anything else is ignored.
    marked = {**plain, "change": {"state": "deleted", "at": ""}}
    assert store.load_requirement_refs(json.dumps([marked])) == [marked]
    for corrupt in ("deleted", {"state": "unknown"}, ["changed"], None):
        assert store.load_requirement_refs(json.dumps([plain | {"change": corrupt}])) == [plain]


def test_manifest_declares_the_notification_as_a_write_export() -> None:
    manifest = yaml.safe_load((PLUGIN_DIR / "wharttest.plugin.yaml").read_text(encoding="utf-8"))
    worker, _store = _load()
    export = next(e for e in manifest["exports"] if e["name"] == EXPORT)
    assert (export["kind"], export["mode"], export["permission"], export["scope"]) == (
        "action",
        "write",
        "plugin.data.write",
        "project",
    )
    assert export["action"] == NOTIFY
    # No projectVersionId in the schema: the gateway must not demand one for this write.
    assert set(export["inputSchema"]["properties"]) == {"deleted", "changed"}
    assert manifest["entry"]["actionPermissions"][NOTIFY] == "plugin.data.write"
    assert NOTIFY in worker.WRITE_ACTIONS and NOTIFY in worker.TestCasesRuntime._HANDLERS
    assert NOTIFY in worker._VERSIONLESS_WRITES
    for key in ("title", "titleEn", "description", "descriptionEn"):
        assert export[key]


# ---------- end to end: another plugin's page calls the export through the interop gateway ----------


def _consumer_manifest(pid: str) -> str:
    """A minimal T2 page that declares the notification (what Requirements Management will do)."""
    return yaml.safe_dump(
        {
            "manifestVersion": 1,
            "id": pid,
            "name": pid,
            "version": "0.1.0",
            "apiVersion": "1.x",
            "kind": "module",
            "tier": "T2",
            "distribution": "source",
            "permissions": ["project.view"],
            "data": {"class": "none"},
            "client": {
                "runtime": "iframe",
                "entry": "ui/index.html",
                "scope": "project",
                "apiAllowlist": ["host.plugin.call", "host.plugin.listAvailable"],
                "slots": [
                    {
                        "slot": "project.page.route",
                        "id": f"{pid}.page",
                        "label": pid,
                        "contract": "project.page.route@1",
                        "path": "/req-notifier",
                        "permission": "project.view",
                    }
                ],
            },
            "optionalConsumes": [{"pluginId": PLUGIN_ID, "export": EXPORT, "mode": "write"}],
        },
        sort_keys=False,
        allow_unicode=True,
    )


def test_requirement_change_notification_through_the_interop_gateway(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The real caller is the Requirements page; here a draft T2 plugin declaring the same
    consume stands in for it. The export passes the gateway's gates like any write export, with
    no projectVersionId in play."""
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = create_app(
        PlatformRuntime(
            plugins_dir=tmp_path / "plugins", bundled_plugins_dir=REPO_ROOT / "bundled-plugins"
        ),
        require_auth=True,
    )
    consumer = "custom.req-notifier"
    x = f"/api/v1/x/{PLUGIN_ID}"

    with TestClient(app) as client:
        rt = app.state.runtime
        assert (
            client.post(
                "/api/v1/auth/login", json={"email": ADMIN_EMAIL, "password": ADMIN_PASSWORD}
            ).status_code
            == 200
        )
        assert client.post(f"/api/v1/plugins/{PLUGIN_ID}/enable").status_code == 200
        project = client.post("/api/v1/projects", json={"name": "订单中台", "key": "req-notify"})
        assert project.status_code == 200, project.text
        project_id = project.json()["id"]
        assert client.post(f"/api/v1/projects/{project_id}/select").status_code == 200
        version = client.post(f"/api/v1/projects/{project_id}/versions", json={"name": "v1.0.0"})
        assert version.status_code == 201, version.text
        version_id = (version.json().get("item") or version.json())["id"]

        assert client.portal is not None
        draft = client.portal.call(
            lambda: rt.plugin_studio.write_draft_files_async(
                draft_id=None,
                files={
                    "wharttest.plugin.yaml": _consumer_manifest(consumer),
                    "ui/index.html": "<!doctype html><html><body>notifier</body></html>",
                },
                delete_files=None,
                tenant_id="t-1",
                owner_user_id="u-admin",
            )
        )
        installed = client.post(
            f"/api/v1/plugin-studio/drafts/{draft['draftId']}/install", json={"enable": True}
        )
        assert installed.status_code == 200, installed.text

        def set_policy(access: str) -> None:
            rules = {
                PLUGIN_ID: {"enabled": True, "access": "full"},
                consumer: {"enabled": True, "access": access},
            }
            resp = client.put(
                f"/api/v1/projects/{project_id}/policy",
                json={"plugins": {"mode": "all", "pluginRules": rules}},
            )
            assert resp.status_code == 200, resp.text

        set_policy("full")
        composition = client.get(f"/api/ui/composition?projectId={project_id}")
        assert composition.status_code == 200, composition.text
        slot = next(
            s for s in composition.json()["slots"]["project.page.route"] if s["id"] == f"{consumer}.page"
        )
        data = slot.get("data") or {}
        token = data.get("bridgeToken") or (data.get("client") or {}).get("bridgeToken")
        assert token
        headers = {"X-Wharttest-T2-Bridge": token}

        def create_case(title: str, requirement_id: str) -> str:
            resp = client.post(
                f"{x}/cases/create",
                json={
                    "projectVersionId": version_id,
                    "title": title,
                    "requirements": [{"id": requirement_id, "code": "", "title": ""}],
                },
            )
            assert resp.status_code == 200, resp.text
            return resp.json()["item"]["id"]

        linked = create_case("输入正确验证码登录成功", "req-a")
        create_case("与需求无关的用例", "req-b")

        def call(payload: dict[str, Any]) -> Any:
            return client.post(
                f"/api/v1/plugins/{consumer}/bridge/call",
                headers=headers,
                json={"pluginId": PLUGIN_ID, "export": EXPORT, "payload": payload},
            )

        notified = call({"deleted": ["req-a"]})
        assert notified.status_code == 200, notified.text
        assert notified.json()["changes"] == [{"id": "req-a", "change": "deleted", "cases": 1}]

        detail = client.get(f"{x}/cases/get", params={"id": linked})
        assert detail.status_code == 200, detail.text
        marked = detail.json()["item"]["requirements"][0]
        assert marked["id"] == "req-a" and marked["change"]["state"] == "deleted"

        # Schema gate: a malformed list never reaches the worker.
        bad_shape = call({"deleted": "req-a"})
        assert bad_shape.status_code == 400, bad_shape.text
        assert bad_shape.json()["code"] == "plugin_interop_invalid_payload"

        # Worker validation failures come back as 422, never as `200 + {ok: false}`.
        too_many = call({"deleted": [f"req-{n}" for n in range(201)]})
        assert too_many.status_code == 422, too_many.text
        assert too_many.json()["code"] == "plugin_interop_target_error"

        # WHTEST-1470：读写档位下线——legacy readonly 规则收敛为 full，写标记放行；
        # 未勾选（deny）仍是唯一的禁用通道。
        set_policy("readonly")
        marked = call({"changed": [{"id": "req-b"}]})
        assert marked.status_code == 200, marked.text
        listed = client.get(f"{x}/cases/list", params={"projectVersionId": version_id}).json()
        refs = [ref for item in listed["items"] for ref in item["requirements"]]
        # WHTEST-1470：写标记放行——req-b 现在带上了 changed 标记（旧口径下被 readonly 拒绝）。
        assert refs[0] == {"id": "req-a", "code": "", "title": "", "change": refs[0]["change"]}
        assert refs[1]["id"] == "req-b"
        assert refs[1]["code"] == "" and refs[1]["title"] == ""
        assert refs[1]["change"]["state"] == "changed"


def test_changed_reason_reaches_snapshots_and_tree_and_ack_clears_by_version(rt: Any) -> None:
    """The reason rides on the case snapshot and the tree node; one-click sync acknowledges the
    changed marks of its version only, keeping deleted marks and other versions untouched."""
    v1_case = _case(rt, "输入正确验证码登录成功", [REF_A], version=V1)
    v2_case = _case(rt, "另一个版本的关联用例", [REF_A], version=V2)
    _notify(rt, changed=[{"id": "req-a", "code": "REQ-0001", "title": "手机号验证码登录", "reason": "文档更新至 v2"}])
    ref = _detail(rt, v1_case["id"])["requirements"][0]
    assert ref["change"]["state"] == "changed"
    assert ref["change"]["reason"] == "文档更新至 v2"
    node = rt.handle_invoke(
        "cases/list", {**HOST, **V1, "withTree": True, "_host": HOST}
    )["tree"]["requirements"][0]
    assert (node["change"], node["changeReason"]) == ("changed", "文档更新至 v2")

    # The other version keeps its mark until it is synced there too.
    ack = rt.handle_invoke(
        "cases/ack-requirement-changes",
        {**HOST, **V1, "requirementIds": ["req-a"], "_host": HOST},
    )
    assert ack == {"ok": True, "cases": 1}
    assert "change" not in _detail(rt, v1_case["id"])["requirements"][0]
    ref_v2 = _detail(rt, v2_case["id"])["requirements"][0]
    assert (ref_v2["change"]["state"], ref_v2["change"]["reason"]) == ("changed", "文档更新至 v2")

    # A deleted mark is a fact, not a sync hint: acknowledging does not clear it.
    _notify(rt, deleted=["req-a"])
    again = rt.handle_invoke(
        "cases/ack-requirement-changes",
        {**HOST, **V2, "requirementIds": ["req-a"], "_host": HOST},
    )
    assert again == {"ok": True, "cases": 0}
    assert _detail(rt, v2_case["id"])["requirements"][0]["change"]["state"] == "deleted"

    # Validation: ids are required, bounded and require a project version like every case write.
    missing_version = rt.handle_invoke(
        "cases/ack-requirement-changes",
        {**HOST, "requirementIds": ["req-a"], "_host": HOST},
    )
    assert (missing_version["ok"], missing_version["code"]) == (False, "version_required")
    for payload in ({}, {"requirementIds": []}, {"requirementIds": ["req-a\nbad"]}, {"requirementIds": [{"id": "x"}]}):
        bad = rt.handle_invoke(
            "cases/ack-requirement-changes", {**HOST, **V1, **payload, "_host": HOST}
        )
        assert (bad["ok"], bad["code"]) == (False, "invalid_input"), payload
    too_many = rt.handle_invoke(
        "cases/ack-requirement-changes",
        {**HOST, **V1, "requirementIds": [f"req-{n}" for n in range(301)], "_host": HOST},
    )
    assert (too_many["ok"], too_many["code"]) == (False, "invalid_input")


def test_change_mark_loader_keeps_reason_and_manifest_declares_reason_field() -> None:
    _worker, store = _load()
    plain = {"id": "req-a", "code": "c", "title": "t"}
    marked = {**plain, "change": {"state": "changed", "at": "now", "reason": "内容修改"}}
    assert store.load_requirement_refs(json.dumps([marked])) == [marked]
    # Corrupt / blank reasons only drop the reason, never the mark itself.
    for bad_reason in (None, 12, ["x"], "   "):
        loaded = store.load_requirement_refs(
            json.dumps([{**plain, "change": {"state": "changed", "at": "", "reason": bad_reason}}])
        )
        assert loaded == [{**plain, "change": {"state": "changed", "at": ""}}]
    manifest = yaml.safe_load((PLUGIN_DIR / "wharttest.plugin.yaml").read_text(encoding="utf-8"))
    export = next(e for e in manifest["exports"] if e["name"] == EXPORT)
    changed_item = export["inputSchema"]["properties"]["changed"]["items"]["properties"]
    assert changed_item["reason"]["maxLength"] == 300
    assert manifest["entry"]["actionPermissions"]["cases/ack-requirement-changes"] == "plugin.data.write"


# ---------- page ----------


@pytest.mark.skip(reason="vanilla test-cases UI was replaced by React + antd; its behaviour is covered by the plugin Vitest suite")
def test_page_marks_changed_requirements_wherever_they_are_listed() -> None:
    """The drawer chips and the AI suggestion column render the mark (state class + hover text);
    the list itself no longer carries a requirement column (WHTEST-1516). The colours come from
    the shared danger / warning tokens."""
    ui = PLUGIN_DIR / "ui"
    cases_src = (ui / "cases.js").read_text(encoding="utf-8")
    css = (ui / "style.css").read_text(encoding="utf-8")

    for start, end in (
        ("function renderChips(", "function renderReqPop("),
        ("function reqChipsHtml(", "function diffFieldHtml("),
    ):
        block = cases_src[cases_src.index(start) : cases_src.index(end)]
        assert "reqChangeClass(" in block, start
        assert "reqChangeTip(" in block, start

    # The drawer sends back plain snapshots: a mark is never a form value.
    collect = cases_src[cases_src.index("function collectForm(") : cases_src.index("function fillForm(")]
    assert "reqChangeClass(" not in collect

    # Both copy tables name the mark and its hover text (parity is checked by the plugin's static check).
    node = shutil.which("node")
    assert node is not None, "node is required to execute the bundled copy table"
    proc = subprocess.run(
        [
            node,
            "-e",
            "globalThis.window = {};"
            f"require({json.dumps(str(ui / 'i18n.js'))});"
            "const c = window.TC_I18N;"
            "console.log(JSON.stringify(['zh', 'en'].map((lang) =>"
            " ['reqChangeDeleted', 'reqChangeChanged', 'reqChangeDeletedTip', 'reqChangeChangedTip']"
            ".every((key) => typeof c[lang][key] === 'string' && c[lang][key]))));",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    assert json.loads(proc.stdout.strip()) == [True, True]

    marks = css[css.index("/* 关联需求的变更标记") : css.index(".tc-req-mark")]
    for cls in ("is-req-deleted", "is-req-changed"):
        assert f".tc-chip.{cls}" in marks
    assert "line-through" in marks
    assert "var(--tc-danger-ink)" in marks and "var(--tc-warning-ink)" in marks
    assert not re.search(r"#[0-9a-fA-F]{3,8}\b", marks)
    assert ".tc-req-chip" not in css
