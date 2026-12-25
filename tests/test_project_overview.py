"""项目概览接口（``/overview``）：汇总数字、按用户保存的卡片布局、校验、权限矩阵与删项目清表（``docs/PROJECT-CONFIG.md`` §11）。

全部不联网：出站一律走注入的 ``httpx.MockTransport`` 假 Git 服务端（复用 ``tests/test_project_config_contracts.py`` 的替身）。
显式内存模式；「同步在途」用 ``GatedGit`` 的闸门钉住，不靠 sleep 猜时序。
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from wharttest_contracts import ServiceError
from wharttest_contracts.manifest import OverviewMetricSpec
from wharttest_services.project_config import MemoryConfigStore
from wharttest_services.project_config.service_overview import (
    FAILING_LIMIT,
    LAYOUT_VERSIONS,
    MAX_CARD_ID,
    MAX_CHART_TITLE,
    MAX_GRID_POS,
    MAX_GRID_SPAN,
    MAX_LAYOUT_ITEMS,
)

from tests.test_project_config_contracts import (
    ADMIN_EMAIL,
    ADMIN_PWD,
    PWD,
    FakeGit,
    create_project,
    login,
    make_app,
    new_client,
    provision,
    repo_url,
    running,
    ticking_now,
)
from tests.test_project_config_delete_race import GatedGit, _service

PROJECT = "ov"
BASE = f"/api/v1/projects/{PROJECT}"
OVERVIEW = f"{BASE}/overview"
LAYOUT = f"{OVERVIEW}/layout"
REPOS = f"{BASE}/repos"
VERSIONS = f"{BASE}/versions"
NOW = "2026-11-26T10:00:00+00:00"
ITEMS = [
    {"id": "versions", "x": 0, "y": 0, "w": 2, "h": 1},
    {"id": "my.plugin.card", "x": 2, "y": 0, "w": 1, "h": 1},
]
LAYOUT_BODY = {"layout": {"items": ITEMS, "hidden": ["changes"]}}
# 没带 v 的请求按 v1（旧版 3 列画布）存：服务端只原样存取，坐标换算由前端做
V1_LAYOUT = {"v": 1, "items": ITEMS, "hidden": ["changes"]}
EMPTY_LAYOUT = {"layout": {"items": [], "hidden": []}}
EMPTY_V1 = {"v": 1, "items": [], "hidden": []}
CHARTS = [
    {
        "id": "chart-line",
        "type": "line",
        "variant": "line-smooth",
        "title": "  阅读趋势  ",
        "color": "#1677FF",
        "colors": ["#1677FF", "#10B981"],
        "chartWidth": 90,
        "chartHeight": 80,
        "smooth": True,
        "stack": False,
        "legend": False,
        "lineWidth": 3,
        "junk": "dropped",
    },
    {"id": "chart-hidden", "type": "pie", "legend": True, "ringWidth": 42},
    {
        "id": "chart-gauge",
        "type": "gauge",
        "color": "#00B42A",
        "legend": False,
        "gaugeWidth": 28,
    },
    {"id": "chart-progress", "type": "progress", "legend": True, "progressHeight": 65},
]
CHART_LAYOUT = {
    "v": 2,
    "items": [
        {"id": "versions", "x": 0, "y": 0, "w": 8, "h": 2},
        {"id": "chart-line", "x": 8, "y": 0, "w": 4, "h": 2},
    ],
    "hidden": ["chart-hidden", "chart-gauge", "chart-progress"],
    "charts": CHARTS,
}
CHART_LAYOUT_NORMALIZED = {
    **CHART_LAYOUT,
    "charts": [
        {
            "id": "chart-line",
            "type": "line",
            "variant": "line-smooth",
            "title": "阅读趋势",
            "colors": ["#1677FF", "#10B981"],
            "chartWidth": 90,
            "chartHeight": 80,
            "smooth": True,
            "stack": False,
            "legend": False,
            "lineWidth": 3,
        },
        {"id": "chart-hidden", "type": "pie", "legend": True, "ringWidth": 42},
        {
            "id": "chart-gauge",
            "type": "gauge",
            "color": "#00B42A",
            "legend": False,
            "gaugeWidth": 28,
        },
        {"id": "chart-progress", "type": "progress", "legend": True, "progressHeight": 65},
    ],
}
READS = (("get", OVERVIEW), ("get", LAYOUT))
OVERVIEW_CALLS = (*READS, ("put", LAYOUT))
CARDS = f"{OVERVIEW}/cards"
CARD_CHART = {
    "id": "chart-line",
    "type": "line",
    "variant": "line-smooth",
    "title": "  阅读趋势  ",
    "metric": "system:versions-by-status",
    "colors": ["#1677FF", "#10B981"],
    "chartWidth": 90,
    "smooth": True,
    "legend": False,
    "junk": "dropped",
}
CARD_CHART_NORMALIZED = {
    "id": "chart-line",
    "type": "line",
    "variant": "line-smooth",
    "title": "阅读趋势",
    "metric": "system:versions-by-status",
    "colors": ["#1677FF", "#10B981"],
    "chartWidth": 90,
    "smooth": True,
    "legend": False,
}


def _err(resp: httpx.Response) -> tuple[int, str]:
    return resp.status_code, str(resp.json().get("code"))


async def _call(client: httpx.AsyncClient, method: str, path: str) -> httpx.Response:
    return await getattr(client, method)(path, **({"json": EMPTY_LAYOUT} if method == "put" else {}))


async def _repo(client: httpx.AsyncClient, name: str) -> dict[str, Any]:
    resp = await client.post(REPOS, json={"url": repo_url(name)})
    assert resp.status_code == 201, resp.text
    return resp.json()


async def _version(
    client: httpx.AsyncClient, name: str, anchors: list[tuple[str, str]] | None = None
) -> dict[str, Any]:
    resp = await client.post(
        VERSIONS, json={"name": name, "anchors": [{"repoId": repo, "ref": ref} for repo, ref in anchors or []]}
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


async def _post(client: httpx.AsyncClient, version_id: str, action: str) -> None:
    resp = await client.post(f"{VERSIONS}/{version_id}/{action}")
    assert resp.status_code == 200, resp.text


# ----------------------------------------------------------------------
# 汇总
# ----------------------------------------------------------------------


async def test_summary_counts_versions_by_status_and_repos_by_sync_state() -> None:
    """版本按四个状态计数；仓库分正常 / 失败，失败清单按创建顺序最多 5 条、错误形状与仓库列表的 syncError 一致；
    最近同步时间是各仓库最后一次成功同步的最大值（失败的那次不改 syncedAt）。汇总本身不出网。"""
    fake = FakeGit()
    for name in ("ok-a", "ok-b", *(f"bad-{i}" for i in range(7))):
        fake.stub(name)
    app = make_app(fake, now=ticking_now())
    async with new_client(app) as client:
        await create_project(client, PROJECT)
        failed = [await _repo(client, f"bad-{i}") for i in range(7)]
        await _repo(client, "ok-a")
        ok_b = await _repo(client, "ok-b")
        for repo in failed:
            # 手动同步入口已挪到版本级：这里直接把「上次同步失败」写进仓库行（remote_not_found 是确定性答案，不触发冷却）
            _service(app)._store.update_repo(  # noqa: SLF001
                "t-1",
                PROJECT,
                repo["id"],
                {
                    "sync_status": "failed",
                    "sync_error_json": json.dumps({"code": "remote_not_found", "message": "远端仓库不存在"}),
                },
            )
        await _version(client, "v-active")
        locked = await _version(client, "v-locked", [(ok_b["id"], "main")])
        await _post(client, locked["id"], "lock")
        released = await _version(client, "v-released", [(ok_b["id"], "main")])
        await _post(client, released["id"], "lock")
        await _post(client, released["id"], "release")
        archived = await _version(client, "v-archived")
        await _post(client, archived["id"], "archive")

        requests_before = len(fake.requests)
        resp = await client.get(OVERVIEW)
        assert resp.status_code == 200, resp.text
        assert len(fake.requests) == requests_before, "汇总只读表，不出网"
        repos = (await client.get(REPOS)).json()["items"]
        expected_failing = [
            {"id": repo["id"], "name": repo["name"], "error": repo["syncError"]}
            for repo in repos
            if repo["syncStatus"] == "failed"
        ]
        assert len(expected_failing) == 7 > FAILING_LIMIT
        assert [item["name"] for item in expected_failing[:FAILING_LIMIT]] == [f"bad-{i}" for i in range(5)]
        assert all(item["error"] and item["error"]["code"] for item in expected_failing)
        assert resp.json() == {
            "versions": {"total": 4, "byStatus": {"active": 1, "locked": 1, "released": 1, "archived": 1}},
            "repos": {
                "total": 9,
                "ok": 2,
                "failed": 7,
                "syncing": 0,
                "lastSyncedAt": ok_b["syncedAt"],
                "failing": expected_failing[:FAILING_LIMIT],
            },
        }


async def test_summary_of_a_fresh_project_is_all_zero() -> None:
    fake = FakeGit()
    async with new_client(make_app(fake)) as client:
        await create_project(client, PROJECT)
        resp = await client.get(OVERVIEW)
        assert resp.status_code == 200, resp.text
        assert resp.json() == {
            "versions": {"total": 0, "byStatus": {"active": 0, "locked": 0, "released": 0, "archived": 0}},
            "repos": {"total": 0, "ok": 0, "failed": 0, "syncing": 0, "lastSyncedAt": None, "failing": []},
        }
        assert fake.requests == []


async def test_summary_reports_in_flight_syncs() -> None:
    """``repos.syncing`` 是进程内正在同步的登记数（仓库级与版本级同一张表）：版本同步停在出站解析里时读到 1，结束后回到 0。"""
    fake = GatedGit()
    fake.stub("slow")
    async with new_client(make_app(fake)) as client:
        await create_project(client, PROJECT)
        repo = await _repo(client, "slow")
        version = await _version(client, "v1", [(repo["id"], "main")])
        gate = fake.gate("slow")  # 此后对 slow 的每个请求都停在闸口，直到放行
        assert (await client.get(OVERVIEW)).json()["repos"]["syncing"] == 0
        sync = asyncio.create_task(client.post(f"{VERSIONS}/{version['id']}/sync"))
        await gate.parked()
        assert (await client.get(OVERVIEW)).json()["repos"]["syncing"] == 1
        gate.release()
        assert (await sync).status_code == 200
        assert (await client.get(OVERVIEW)).json()["repos"]["syncing"] == 0


# ----------------------------------------------------------------------
# 布局：保存与读取
# ----------------------------------------------------------------------


async def test_layout_round_trip_and_last_write_wins() -> None:
    """从没存过 → ``layout: null``；PUT 返回与 GET 同一形状（``{layout, updatedAt}``）；再次保存整体覆盖；
    归一化：item 只留 ``id`` / ``x`` / ``y`` / ``w`` / ``h``、布局里多余的键丢掉，缺省的 ``hidden`` 补成空数组；
    没带 ``v`` 的请求按 v1 存。"""
    fake = FakeGit()
    async with new_client(make_app(fake)) as client:
        await create_project(client, PROJECT)
        assert (await client.get(LAYOUT)).json() == {"layout": None}

        saved = await client.put(
            LAYOUT,
            json={
                "layout": {
                    "items": [
                        {"id": "versions", "x": 0, "y": 0, "w": 2, "h": 1},
                        {"id": "my.plugin.card", "x": 2, "y": 0, "w": 1, "h": 1, "junk": "dropped"},
                    ],
                    "hidden": ["changes"],
                    "extra": "ignored",
                }
            },
        )
        assert saved.status_code == 200, saved.text
        assert saved.json() == {"layout": V1_LAYOUT, "updatedAt": NOW}
        assert (await client.get(LAYOUT)).json() == saved.json()

        second = {"layout": {"items": [{"id": "x", "x": 1, "y": 2, "w": 3, "h": 4}]}}  # hidden 缺省
        resp = await client.put(LAYOUT, json=second)
        assert (resp.status_code, resp.json()) == (
            200,
            {
                "layout": {"v": 1, "items": [{"id": "x", "x": 1, "y": 2, "w": 3, "h": 4}], "hidden": []},
                "updatedAt": NOW,
            },
        ), resp.text
        assert (await client.get(LAYOUT)).json() == resp.json()

        assert (await client.put(LAYOUT, json={"layout": {}})).status_code == 200  # 空布局也是合法状态
        assert (await client.get(LAYOUT)).json() == {"layout": EMPTY_V1, "updatedAt": NOW}


async def test_layout_keeps_the_model_version_it_was_saved_with() -> None:
    """v2（12 列方形格）原样存取；旧形状 ``{id, w}`` 只属于 v1，声明 v2 却夹带旧条目时整份 400（不猜坐标口径）。"""
    fake = FakeGit()
    async with new_client(make_app(fake)) as client:
        await create_project(client, PROJECT)
        v2 = {"layout": {"v": 2, "items": [{"id": "versions", "x": 0, "y": 0, "w": 8, "h": 2}], "hidden": []}}
        resp = await client.put(LAYOUT, json=v2)
        assert resp.status_code == 200, resp.text
        assert resp.json()["layout"] == v2["layout"]
        assert (await client.get(LAYOUT)).json()["layout"] == v2["layout"]
        mixed = {"layout": {"v": 2, "items": [{"id": "versions", "w": 2}], "hidden": []}}
        assert _err(await client.put(LAYOUT, json=mixed)) == (400, "invalid_layout")
        assert LAYOUT_VERSIONS == (1, 2)


async def test_layout_refuses_legacy_writes_over_a_stored_v2_layout() -> None:
    """部署窗口里旧缓存页面按旧口径（v1 / 不带 v，含更早的 ``{id, w}``）保存：现存已是 v2 时整份拒绝
    （409 ``layout_version_conflict``），一行不写——旧页面读到的是 v2 坐标按 3 列钳制后的结果，写回来会把
    布局口径整体写坏（WHTEST-1258）。现存是 v1 / 没存过时旧口径照常保存（旧页面到新页面的迁移路径不变）。"""
    fake = FakeGit()
    async with new_client(make_app(fake)) as client:
        await create_project(client, PROJECT)
        # 没存过：旧口径请求照常保存（迁移路径）
        assert (await client.put(LAYOUT, json=LAYOUT_BODY)).status_code == 200
        # 新页面的 v2 保存照常
        v2 = {"layout": {"v": 2, "items": [{"id": "versions", "x": 8, "y": 0, "w": 4, "h": 2}], "hidden": []}}
        assert (await client.put(LAYOUT, json=v2)).status_code == 200
        # 之后旧口径的三种写回都拒绝，读回来仍是 v2 那份
        for body in (
            {"layout": {"items": ITEMS, "hidden": []}},
            {"layout": {"v": 1, "items": ITEMS, "hidden": []}},
            {"layout": {"items": [{"id": "versions", "w": 2}], "hidden": []}},
        ):
            resp = await client.put(LAYOUT, json=body)
            assert _err(resp) == (409, "layout_version_conflict"), resp.text
            assert resp.json()["message"] == "布局已按新版保存，请刷新页面后重新编辑"
        assert (await client.get(LAYOUT)).json()["layout"] == v2["layout"]
        # 新页面的 v2 覆盖照常
        assert (await client.put(LAYOUT, json={"layout": {"v": 2, "items": [], "hidden": []}})).status_code == 200
        assert (await client.get(LAYOUT)).json()["layout"] == {"v": 2, "items": [], "hidden": []}


async def test_layout_accepts_the_boundary_shapes() -> None:
    """100 项 + 120 字符的 id 刚好收；第 101 项拒。``x`` / ``y`` 到 999、``w`` / ``h`` 到 99 都收。"""
    fake = FakeGit()
    async with new_client(make_app(fake)) as client:
        await create_project(client, PROJECT)
        longest = "a" * MAX_CARD_ID
        edge = {"id": longest, "x": MAX_GRID_POS, "y": MAX_GRID_POS, "w": MAX_GRID_SPAN, "h": MAX_GRID_SPAN}
        items = [{"id": f"c-{i}", "x": i % 4, "y": i // 4, "w": (i % 3) + 1, "h": (i % 2) + 1} for i in range(MAX_LAYOUT_ITEMS - 1)]
        hidden = [f"h-{i}" for i in range(MAX_LAYOUT_ITEMS)]
        resp = await client.put(LAYOUT, json={"layout": {"items": [*items, edge, {"id": "extra", "x": 0, "y": 0, "w": 1, "h": 1}], "hidden": hidden}})
        assert _err(resp) == (400, "invalid_layout"), resp.text
        resp = await client.put(LAYOUT, json={"layout": {"items": [*items, edge], "hidden": hidden}})
        assert resp.status_code == 200, resp.text
        assert resp.json()["layout"] == {"v": 1, "items": [*items, edge], "hidden": hidden}


async def test_layout_normalizes_legacy_width_only_items_for_cached_old_pages() -> None:
    """部署窗口里旧缓存页面还按 ``{id, w}`` 保存：服务端按旧口径归一化（x = 0、按条目顺序纵向叠放、3 列 = 两行高），
    不再整份 400；混合形状里显式矩形优先，旧条目从它们的下边缘开始叠。"""
    fake = FakeGit()
    async with new_client(make_app(fake)) as client:
        await create_project(client, PROJECT)
        legacy = {"items": [{"id": "versions", "w": 2}, {"id": "changes", "w": 3}, {"id": "repos", "w": 1}], "hidden": ["x"]}
        resp = await client.put(LAYOUT, json={"layout": legacy})
        assert resp.status_code == 200, resp.text
        assert resp.json()["layout"] == {
            "v": 1,
            "items": [
                {"id": "versions", "x": 0, "y": 0, "w": 2, "h": 1},
                {"id": "changes", "x": 0, "y": 1, "w": 3, "h": 2},
                {"id": "repos", "x": 0, "y": 3, "w": 1, "h": 1},
            ],
            "hidden": ["x"],
        }
        mixed = {
            "items": [{"id": "versions", "x": 1, "y": 0, "w": 2, "h": 1}, {"id": "repos", "w": 1}],
            "hidden": [],
        }
        resp = await client.put(LAYOUT, json={"layout": mixed})
        assert resp.status_code == 200, resp.text
        assert resp.json()["layout"]["items"] == [
            {"id": "versions", "x": 1, "y": 0, "w": 2, "h": 1},
            {"id": "repos", "x": 0, "y": 1, "w": 1, "h": 1},
        ]


BAD_LAYOUTS: list[tuple[str, Any]] = [
    ("layout is null", {"layout": None}),
    ("layout is a list", {"layout": []}),
    ("layout missing", {}),
    ("items is not a list", {"layout": {"items": "x"}}),
    ("hidden is not a list", {"layout": {"items": [], "hidden": "x"}}),
    ("item is not an object", {"layout": {"items": ["a"]}}),
    ("id missing", {"layout": {"items": [{"x": 0, "y": 0, "w": 1, "h": 1}]}}),
    ("id empty", {"layout": {"items": [{"id": "", "x": 0, "y": 0, "w": 1, "h": 1}]}}),
    ("id too long", {"layout": {"items": [{"id": "a" * (MAX_CARD_ID + 1), "x": 0, "y": 0, "w": 1, "h": 1}]}}),
    ("id has a space", {"layout": {"items": [{"id": "a b", "x": 0, "y": 0, "w": 1, "h": 1}]}}),
    ("id has a slash", {"layout": {"items": [{"id": "a/b", "x": 0, "y": 0, "w": 1, "h": 1}]}}),
    ("id has a newline at the end", {"layout": {"items": [{"id": "evil\n", "x": 0, "y": 0, "w": 1, "h": 1}]}}),
    ("id is not a string", {"layout": {"items": [{"id": 1, "x": 0, "y": 0, "w": 1, "h": 1}]}}),
    ("x missing", {"layout": {"items": [{"id": "a", "y": 0, "w": 1, "h": 1}]}}),
    ("y missing", {"layout": {"items": [{"id": "a", "x": 0, "w": 1, "h": 1}]}}),
    ("w missing", {"layout": {"items": [{"id": "a", "x": 0, "y": 0, "h": 1}]}}),
    ("h missing", {"layout": {"items": [{"id": "a", "x": 0, "y": 0, "w": 1}]}}),
    ("x is negative", {"layout": {"items": [{"id": "a", "x": -1, "y": 0, "w": 1, "h": 1}]}}),
    ("y is negative", {"layout": {"items": [{"id": "a", "x": 0, "y": -1, "w": 1, "h": 1}]}}),
    ("x is over the cap", {"layout": {"items": [{"id": "a", "x": MAX_GRID_POS + 1, "y": 0, "w": 1, "h": 1}]}}),
    ("y is over the cap", {"layout": {"items": [{"id": "a", "x": 0, "y": MAX_GRID_POS + 1, "w": 1, "h": 1}]}}),
    ("w is zero", {"layout": {"items": [{"id": "a", "x": 0, "y": 0, "w": 0, "h": 1}]}}),
    ("h is zero", {"layout": {"items": [{"id": "a", "x": 0, "y": 0, "w": 1, "h": 0}]}}),
    ("w is over the cap", {"layout": {"items": [{"id": "a", "x": 0, "y": 0, "w": MAX_GRID_SPAN + 1, "h": 1}]}}),
    ("h is over the cap", {"layout": {"items": [{"id": "a", "x": 0, "y": 0, "w": 1, "h": MAX_GRID_SPAN + 1}]}}),
    ("x is a string", {"layout": {"items": [{"id": "a", "x": "0", "y": 0, "w": 1, "h": 1}]}}),
    ("y is a bool", {"layout": {"items": [{"id": "a", "x": 0, "y": True, "w": 1, "h": 1}]}}),
    ("w is a float", {"layout": {"items": [{"id": "a", "x": 0, "y": 0, "w": 1.0, "h": 1}]}}),
    ("h is null", {"layout": {"items": [{"id": "a", "x": 0, "y": 0, "w": 1, "h": None}]}}),
    ("v is zero", {"layout": {"v": 0, "items": [], "hidden": []}}),
    ("v is three", {"layout": {"v": 3, "items": [], "hidden": []}}),
    ("v is a string", {"layout": {"v": "2", "items": [], "hidden": []}}),
    ("v is a bool", {"layout": {"v": True, "items": [], "hidden": []}}),
    ("v2 with a legacy width item", {"layout": {"v": 2, "items": [{"id": "a", "w": 1}], "hidden": []}}),
    ("legacy w is zero", {"layout": {"items": [{"id": "a", "w": 0}]}}),
    ("legacy w is four", {"layout": {"items": [{"id": "a", "w": 4}]}}),
    ("legacy w is a string", {"layout": {"items": [{"id": "a", "w": "1"}]}}),
    ("legacy w is a bool", {"layout": {"items": [{"id": "a", "w": True}]}}),
    ("half a new rect is not a legacy item", {"layout": {"items": [{"id": "a", "x": 0, "w": 1}]}}),
    ("duplicate id in items", {"layout": {"items": [{"id": "evil", "x": 0, "y": 0, "w": 1, "h": 1}, {"id": "evil", "x": 1, "y": 0, "w": 1, "h": 1}]}}),
    ("duplicate id in hidden", {"layout": {"items": [], "hidden": ["evil", "evil"]}}),
    ("id both shown and hidden", {"layout": {"items": [{"id": "evil", "x": 0, "y": 0, "w": 1, "h": 1}], "hidden": ["evil"]}}),
    ("hidden id invalid", {"layout": {"items": [], "hidden": ["bad id"]}}),
    ("101 items", {"layout": {"items": [{"id": f"i{i}", "x": 0, "y": 0, "w": 1, "h": 1} for i in range(MAX_LAYOUT_ITEMS + 1)]}}),
    ("101 hidden", {"layout": {"items": [], "hidden": [f"h{i}" for i in range(MAX_LAYOUT_ITEMS + 1)]}}),
]


@pytest.mark.parametrize(("label", "body"), BAD_LAYOUTS, ids=[label for label, _ in BAD_LAYOUTS])
async def test_layout_validation_rejects_bad_payloads(label: str, body: Any) -> None:
    """任一处不合法 → 400 ``invalid_layout``：静态文案，不回显请求体；一行不写（读回来仍是没存过）。"""
    fake = FakeGit()
    async with new_client(make_app(fake)) as client:
        await create_project(client, PROJECT)
        resp = await client.put(LAYOUT, json=body)
        assert (resp.status_code, resp.json()) == (
            400,
            {"code": "invalid_layout", "message": "概览布局不合法", "detail": "invalid_layout: 概览布局不合法"},
        ), f"{label}: {resp.text}"
        assert "evil" not in resp.text
        assert (await client.get(LAYOUT)).json() == {"layout": None}


async def test_layout_round_trips_chart_styles_and_keeps_explicit_semantics() -> None:
    """v2 布局可带 ``charts``：样式按卡片 id 归一保存、多余键丢掉；省略 ``charts`` 保留现存样式，
    显式 ``charts: []`` 清空样式（卡片矩形照常整体覆盖）。"""
    fake = FakeGit()
    async with new_client(make_app(fake)) as client:
        await create_project(client, PROJECT)
        saved = await client.put(LAYOUT, json={"layout": CHART_LAYOUT})
        assert saved.status_code == 200, saved.text
        assert saved.json() == {"layout": CHART_LAYOUT_NORMALIZED, "updatedAt": NOW}
        assert (await client.get(LAYOUT)).json() == saved.json()

        moved = {
            "layout": {
                "v": 2,
                "items": [
                    {"id": "versions", "x": 4, "y": 2, "w": 8, "h": 2},
                    {"id": "chart-line", "x": 0, "y": 2, "w": 4, "h": 2},
                ],
                "hidden": ["chart-hidden"],
            }
        }
        resp = await client.put(LAYOUT, json=moved)
        assert resp.status_code == 200, resp.text
        assert resp.json()["layout"] == {**moved["layout"], "charts": CHART_LAYOUT_NORMALIZED["charts"]}

        cleared = {"layout": {**moved["layout"], "charts": []}}
        resp = await client.put(LAYOUT, json=cleared)
        assert resp.status_code == 200, resp.text
        assert resp.json()["layout"] == moved["layout"]
        assert (await client.get(LAYOUT)).json()["layout"] == moved["layout"]


BAD_CHARTS: list[tuple[str, Any]] = [
    ("charts is not a list", {"layout": {"v": 2, "items": [], "hidden": [], "charts": {}}}),
    ("chart is not an object", {"layout": {"v": 2, "items": [], "hidden": [], "charts": ["chart"]}}),
    (
        "v1 cannot have charts",
        {
            "layout": {
                "v": 1,
                "items": [{"id": "chart", "x": 0, "y": 0, "w": 1, "h": 1}],
                "hidden": [],
                "charts": [{"id": "chart", "type": "line"}],
            }
        },
    ),
    (
        "chart id is not in the layout",
        {
            "layout": {
                "v": 2,
                "items": [{"id": "versions", "x": 0, "y": 0, "w": 1, "h": 1}],
                "hidden": [],
                "charts": [{"id": "chart", "type": "line"}],
            }
        },
    ),
    (
        "chart id is invalid",
        {
            "layout": {
                "v": 2,
                "items": [{"id": "bad id", "x": 0, "y": 0, "w": 1, "h": 1}],
                "hidden": [],
                "charts": [{"id": "bad id", "type": "line"}],
            }
        },
    ),
    (
        "duplicate chart id",
        {
            "layout": {
                "v": 2,
                "items": [{"id": "chart", "x": 0, "y": 0, "w": 1, "h": 1}],
                "hidden": [],
                "charts": [{"id": "chart", "type": "line"}, {"id": "chart", "type": "pie"}],
            }
        },
    ),
    (
        "chart type is unknown",
        {
            "layout": {
                "v": 2,
                "items": [{"id": "chart", "x": 0, "y": 0, "w": 1, "h": 1}],
                "hidden": [],
                "charts": [{"id": "chart", "type": "thermometer"}],
            }
        },
    ),
    (
        "chart type is not a string",
        {
            "layout": {
                "v": 2,
                "items": [{"id": "chart", "x": 0, "y": 0, "w": 1, "h": 1}],
                "hidden": [],
                "charts": [{"id": "chart", "type": 1}],
            }
        },
    ),
    (
        "chart title is too long",
        {
            "layout": {
                "v": 2,
                "items": [{"id": "chart", "x": 0, "y": 0, "w": 1, "h": 1}],
                "hidden": [],
                "charts": [{"id": "chart", "type": "line", "title": "字" * (MAX_CHART_TITLE + 1)}],
            }
        },
    ),
    (
        "chart title is not a string",
        {
            "layout": {
                "v": 2,
                "items": [{"id": "chart", "x": 0, "y": 0, "w": 1, "h": 1}],
                "hidden": [],
                "charts": [{"id": "chart", "type": "line", "title": 1}],
            }
        },
    ),
    (
        "chart variant does not belong to its type",
        {
            "layout": {
                "v": 2,
                "items": [{"id": "chart", "x": 0, "y": 0, "w": 1, "h": 1}],
                "hidden": [],
                "charts": [{"id": "chart", "type": "line", "variant": "area-gradient"}],
            }
        },
    ),
    (
        "chart color is not hex rgb",
        {
            "layout": {
                "v": 2,
                "items": [{"id": "chart", "x": 0, "y": 0, "w": 1, "h": 1}],
                "hidden": [],
                "charts": [{"id": "chart", "type": "line", "color": "#1677ff1"}],
            }
        },
    ),
    (
        "chart colors are not a list",
        {
            "layout": {
                "v": 2,
                "items": [{"id": "chart", "x": 0, "y": 0, "w": 1, "h": 1}],
                "hidden": [],
                "charts": [{"id": "chart", "type": "line", "colors": "#1677ff"}],
            }
        },
    ),
    (
        "chart colors do not match its legend count",
        {
            "layout": {
                "v": 2,
                "items": [{"id": "chart", "x": 0, "y": 0, "w": 1, "h": 1}],
                "hidden": [],
                "charts": [{"id": "chart", "type": "line", "colors": ["#1677ff"]}],
            }
        },
    ),
    (
        "chart palette contains a non-hex color",
        {
            "layout": {
                "v": 2,
                "items": [{"id": "chart", "x": 0, "y": 0, "w": 1, "h": 1}],
                "hidden": [],
                "charts": [{"id": "chart", "type": "pie", "colors": ["#1677ff", "#10b981", "blue", "#8b5cf6"]}],
            }
        },
    ),
    (
        "chart width is below its range",
        {
            "layout": {
                "v": 2,
                "items": [{"id": "chart", "x": 0, "y": 0, "w": 1, "h": 1}],
                "hidden": [],
                "charts": [{"id": "chart", "type": "line", "chartWidth": 39}],
            }
        },
    ),
    (
        "chart flag is not a boolean",
        {
            "layout": {
                "v": 2,
                "items": [{"id": "chart", "x": 0, "y": 0, "w": 1, "h": 1}],
                "hidden": [],
                "charts": [{"id": "chart", "type": "line", "smooth": "true"}],
            }
        },
    ),
    (
        "chart metric is a float",
        {
            "layout": {
                "v": 2,
                "items": [{"id": "chart", "x": 0, "y": 0, "w": 1, "h": 1}],
                "hidden": [],
                "charts": [{"id": "chart", "type": "line", "lineWidth": 2.5}],
            }
        },
    ),
    (
        "chart metric is out of range",
        {
            "layout": {
                "v": 2,
                "items": [{"id": "chart", "x": 0, "y": 0, "w": 1, "h": 1}],
                "hidden": [],
                "charts": [{"id": "chart", "type": "column", "barWidth": 91}],
            }
        },
    ),
    (
        "chart metric is a boolean",
        {
            "layout": {
                "v": 2,
                "items": [{"id": "chart", "x": 0, "y": 0, "w": 1, "h": 1}],
                "hidden": [],
                "charts": [{"id": "chart", "type": "scatter", "pointSize": True}],
            }
        },
    ),
    (
        "chart metric is a string",
        {
            "layout": {
                "v": 2,
                "items": [{"id": "chart", "x": 0, "y": 0, "w": 1, "h": 1}],
                "hidden": [],
                "charts": [{"id": "chart", "type": "donut", "ringWidth": "38"}],
            }
        },
    ),
    (
        "gauge arc thickness is a float",
        {
            "layout": {
                "v": 2,
                "items": [{"id": "chart", "x": 0, "y": 0, "w": 1, "h": 1}],
                "hidden": [],
                "charts": [{"id": "chart", "type": "gauge", "gaugeWidth": 24.5}],
            }
        },
    ),
    (
        "progress thickness is out of range",
        {
            "layout": {
                "v": 2,
                "items": [{"id": "chart", "x": 0, "y": 0, "w": 1, "h": 1}],
                "hidden": [],
                "charts": [{"id": "chart", "type": "progress", "progressHeight": 91}],
            }
        },
    ),
    (
        "101 charts",
        {
            "layout": {
                "v": 2,
                "items": [{"id": f"c{i}", "x": 0, "y": 0, "w": 1, "h": 1} for i in range(MAX_LAYOUT_ITEMS + 1)],
                "hidden": [],
                "charts": [{"id": f"c{i}", "type": "line"} for i in range(MAX_LAYOUT_ITEMS + 1)],
            }
        },
    ),
]


@pytest.mark.parametrize(("label", "body"), BAD_CHARTS, ids=[label for label, _ in BAD_CHARTS])
async def test_layout_validation_rejects_bad_chart_payloads(label: str, body: Any) -> None:
    """图表样式任一处不合法 → 400 ``invalid_layout``：静态文案、不写库。"""
    fake = FakeGit()
    async with new_client(make_app(fake)) as client:
        await create_project(client, PROJECT)
        resp = await client.put(LAYOUT, json=body)
        assert _err(resp) == (400, "invalid_layout"), f"{label}: {resp.text}"
        assert (await client.get(LAYOUT)).json() == {"layout": None}


@pytest.mark.parametrize("body", ["nope", [], 1], ids=["string", "array", "number"])
async def test_layout_body_must_be_a_json_object(body: Any) -> None:
    """请求体不是 JSON 对象 → 400 ``invalid_body``（不建 pydantic 模型：非对象请求体不会被判成 422 并回显整包输入）。"""
    fake = FakeGit()
    async with new_client(make_app(fake)) as client:
        await create_project(client, PROJECT)
        assert _err(await client.put(LAYOUT, json=body)) == (400, "invalid_body")


async def test_layout_is_private_to_each_user_and_ignores_user_fields_in_the_body() -> None:
    """布局按认证上下文里的用户存取：用户 A 读不到用户 B 的；请求体里塞 userId / user_id 不起作用。"""
    fake = FakeGit()
    app = make_app(fake, require_auth=True)
    async with running(app), new_client(app) as admin:
        await login(admin, ADMIN_EMAIL, ADMIN_PWD)
        await create_project(admin, PROJECT)
        viewer = await provision(admin, "ov_viewer", ["project.view"], "ov-viewer@example.com")
        assert (await admin.post(f"{BASE}/members", json={"name": viewer})).status_code == 200
        mine = {"layout": {"items": [{"id": "admin-card", "x": 0, "y": 0, "w": 3, "h": 1}], "hidden": []}}
        theirs = {"layout": {"items": [{"id": "viewer-card", "x": 0, "y": 0, "w": 1, "h": 1}], "hidden": ["versions"]}}
        async with new_client(app) as member:
            await login(member, "ov-viewer@example.com", PWD)
            assert (await member.get(LAYOUT)).json() == {"layout": None}
            # 管理员带上「别人的用户标识」保存：仍存在管理员自己名下
            resp = await admin.put(LAYOUT, json={**mine, "userId": viewer, "user_id": "ov-viewer", "tenantId": "t-x"})
            assert resp.status_code == 200, resp.text
            assert (await member.get(LAYOUT)).json() == {"layout": None}, "用户 B 读不到用户 A 的布局"
            assert (await member.put(LAYOUT, json=theirs)).status_code == 200
            assert (await member.get(LAYOUT)).json()["layout"] == {"v": 1, **theirs["layout"]}
            assert (await admin.get(LAYOUT)).json()["layout"] == {"v": 1, **mine["layout"]}, "用户 A 读不到用户 B 的布局"


# ----------------------------------------------------------------------
# 项目可见性 / 归档 / 权限矩阵
# ----------------------------------------------------------------------


async def test_overview_routes_follow_project_visibility_and_archive_state() -> None:
    """项目不存在 → 404 ``project_not_found``（三条一致）；归档项目：读照常、写布局 400 ``project_archived``。"""
    fake = FakeGit()
    async with new_client(make_app(fake)) as client:
        for method, path in OVERVIEW_CALLS:
            resp = await _call(client, method, path.replace(f"/{PROJECT}/", "/no-such-project/"))
            assert _err(resp) == (404, "project_not_found"), (method, path, resp.text)
        await create_project(client, PROJECT)
        assert (await client.put(LAYOUT, json=LAYOUT_BODY)).status_code == 200
        assert (await client.post(f"{BASE}/archive")).status_code == 200
        for method, path in READS:
            resp = await _call(client, method, path)
            assert resp.status_code == 200, (path, resp.text)
        assert (await client.get(LAYOUT)).json()["layout"] == V1_LAYOUT
        assert _err(await client.put(LAYOUT, json=EMPTY_LAYOUT)) == (400, "project_archived")


async def test_overview_permission_matrix() -> None:
    """三条都只要 ``project.view``：只读用户能读汇总、能存自己的布局；非成员 404；缺 ``project.view`` 一律 403
    （权限在项目可见性之前）。"""
    fake = FakeGit()
    fake.stub("api")
    app = make_app(fake, require_auth=True)
    async with running(app), new_client(app) as admin:
        await login(admin, ADMIN_EMAIL, ADMIN_PWD)
        await create_project(admin, PROJECT)
        viewer = await provision(admin, "ov_viewer", ["project.view"], "ov-viewer@example.com")
        await provision(admin, "ov_out", ["project.view"], "ov-out@example.com")  # 非成员：只登录、不加进项目
        blind = await provision(admin, "ov_blind", ["approval.view"], "ov-blind@example.com")
        for name in (viewer, blind):
            assert (await admin.post(f"{BASE}/members", json={"name": name})).status_code == 200
        async with (
            new_client(app) as view,
            new_client(app) as out,
            new_client(app) as no_view,
        ):
            await login(view, "ov-viewer@example.com", PWD)
            await login(out, "ov-out@example.com", PWD)
            await login(no_view, "ov-blind@example.com", PWD)
            assert (await view.get(OVERVIEW)).status_code == 200
            saved = await view.put(LAYOUT, json=LAYOUT_BODY)
            assert saved.status_code == 200, saved.text
            assert (await view.get(LAYOUT)).json() == saved.json()
            for method, path in OVERVIEW_CALLS:
                resp = await _call(out, method, path)
                assert _err(resp) == (404, "project_not_found"), (method, path, resp.text)
                resp = await _call(no_view, method, path)
                assert _err(resp) == (403, "permission_denied"), (method, path, resp.text)


# ----------------------------------------------------------------------
# 卡片集合（项目级共享文档）：乐观锁 / 校验 / 权限矩阵
# ----------------------------------------------------------------------


async def test_cards_round_trip_with_optimistic_lock() -> None:
    """卡片集合按项目一行、全员共享：GET 从没存过 → `{cards: None, version: None}`；PUT 首建 rev=1（不带 version 也收）；
    之后每次保存都要带上 GET 读到的 version，被别人改过（或没带）→ 409 ``cards_version_conflict``、一行不写；
    归档项目读照常、写 400 ``project_archived``；不存在的项目 404。"""
    fake = FakeGit()
    async with new_client(make_app(fake)) as client:
        for method in ("get", "put"):
            resp = await _call(client, method, CARDS.replace(f"/{PROJECT}/", "/no-such-project/"))
            assert _err(resp) == (404, "project_not_found"), (method, resp.text)
        await create_project(client, PROJECT)
        assert (await client.get(CARDS)).json() == {"cards": None, "version": None}
        first = await client.put(CARDS, json={"cards": {"charts": [CARD_CHART]}})
        assert first.status_code == 200, first.text
        assert first.json()["cards"] == {"charts": [CARD_CHART_NORMALIZED]}, "多余键丢掉、标题去首尾空白"
        assert first.json()["version"] == 1
        assert (await client.get(CARDS)).json() == first.json()
        second = await client.put(CARDS, json={"cards": {"charts": [CARD_CHART_NORMALIZED]}, "version": 1})
        assert second.status_code == 200, second.text
        assert second.json()["version"] == 2
        # 带错 version / 不带 version：409，一行不写（读回来还是 second 那份）
        stale = await client.put(CARDS, json={"cards": {"charts": []}, "version": 0})
        assert _err(stale) == (409, "cards_version_conflict"), stale.text
        missing = await client.put(CARDS, json={"cards": {"charts": []}})
        assert _err(missing) == (409, "cards_version_conflict"), missing.text
        assert (await client.get(CARDS)).json() == second.json()
        # 归档：读照常、写 400（与其它写接口一致）
        assert (await client.post(f"{BASE}/archive")).status_code == 200
        assert (await client.get(CARDS)).status_code == 200
        assert _err(await client.put(CARDS, json={"cards": {"charts": []}, "version": 2})) == (
            400,
            "project_archived",
        )


@pytest.mark.parametrize(
    ("label", "body", "code"),
    [
        ("body not an object", [1, 2], "invalid_body"),
        ("cards missing", {}, "invalid_cards"),
        ("cards not an object", {"cards": []}, "invalid_cards"),
        ("charts not a list", {"cards": {"charts": {}}}, "invalid_cards"),
        ("duplicate ids", {"cards": {"charts": [{"id": "a", "type": "line"}, {"id": "a", "type": "pie"}]}}, "invalid_cards"),
        ("reserved base id", {"cards": {"charts": [{"id": "versions", "type": "stat"}]}}, "invalid_cards"),
        ("retired base id", {"cards": {"charts": [{"id": "changes", "type": "stat"}]}}, "invalid_cards"),
        ("unknown type", {"cards": {"charts": [{"id": "a", "type": "waterfall"}]}}, "invalid_cards"),
        ("bad metric shape", {"cards": {"charts": [{"id": "a", "type": "line", "metric": "not-a-metric"}]}}, "invalid_cards"),
        ("title too long", {"cards": {"charts": [{"id": "a", "type": "line", "title": "字" * 61}]}}, "invalid_cards"),
        ("bad color count", {"cards": {"charts": [{"id": "a", "type": "line", "colors": ["#111111"]}]}}, "invalid_cards"),
        ("version not int", {"cards": {"charts": []}, "version": "1"}, "invalid_cards"),
        ("version bool", {"cards": {"charts": []}, "version": True}, "invalid_cards"),
        ("version negative", {"cards": {"charts": []}, "version": -1}, "invalid_cards"),
    ],
)
async def test_cards_validation_rejects_bad_payloads(label: str, body: Any, code: str) -> None:
    """任一处不合法 → 400 ``invalid_cards`` / ``invalid_body``：静态文案、不回显请求体；一行不写（读回来仍是没存过）。"""
    fake = FakeGit()
    async with new_client(make_app(fake)) as client:
        await create_project(client, PROJECT)
        resp = await client.put(CARDS, json=body)
        assert _err(resp) == (400, code), f"{label}: {resp.text}"
    async with new_client(make_app(fake)) as client:
        await create_project(client, PROJECT)
        over = {"cards": {"charts": [{"id": f"c-{i}", "type": "line"} for i in range(101)]}}
        resp = await client.put(CARDS, json=over)
        assert _err(resp) == (400, "invalid_cards"), "超过 100 张图表卡整份拒绝"
        assert (await client.get(CARDS)).json() == {"cards": None, "version": None}, "校验不过一行不写"


async def test_cards_permission_matrix_follows_the_rbac_point_and_project_identity() -> None:
    """卡片集合写权限 = RBAC 点 ``project.overview.manage`` ∪ 项目内身份授予（负责人 / 成员系统角色「管理员」）：
    普通成员 403 ``permission_denied``；负责人与管理员成员、持点角色的成员都能保存（乐观锁顺次推进）；
    持点但不是成员 → 404（可见性先行，不泄露存在性）；读随项目可见，普通成员也能读；
    还没有成员名单的项目的创建人自动持有（建自己的项目即可保存）。"""
    fake = FakeGit()
    app = make_app(fake, require_auth=True)
    async with running(app), new_client(app) as admin:
        await login(admin, ADMIN_EMAIL, ADMIN_PWD)
        await create_project(admin, PROJECT)
        plain = await provision(admin, "ov_card_plain", ["project.view"], "ov-card-plain@example.com")
        owner = await provision(admin, "ov_card_owner", ["project.view"], "ov-card-owner@example.com")
        admin_member = await provision(admin, "ov_card_admin", ["project.view"], "ov-card-admin@example.com")
        granted = await provision(
            admin, "ov_card_point", ["project.view", "project.overview.manage"], "ov-card-point@example.com"
        )
        await provision(
            admin, "ov_card_out", ["project.view", "project.overview.manage"], "ov-card-out@example.com"
        )  # 持点但不是成员
        await provision(
            admin, "ov_card_creator", ["project.view", "project.create"], "ov-card-creator@example.com"
        )
        # 第一个加入的成员自动成为负责人（add_project_member 的既有口径）；其后按行上的 systemRole / owner 判定
        assert (await admin.post(f"{BASE}/members", json={"name": owner})).status_code == 200
        assert (await admin.post(f"{BASE}/members", json={"name": plain, "systemRole": "成员"})).status_code == 200
        assert (await admin.post(f"{BASE}/members", json={"name": admin_member, "systemRole": "管理员"})).status_code == 200
        assert (await admin.post(f"{BASE}/members", json={"name": granted})).status_code == 200
        async with (
            new_client(app) as plain_c,
            new_client(app) as owner_c,
            new_client(app) as admin_c,
            new_client(app) as granted_c,
            new_client(app) as out_c,
            new_client(app) as creator_c,
            new_client(app) as anon,
        ):
            await login(plain_c, "ov-card-plain@example.com", PWD)
            await login(owner_c, "ov-card-owner@example.com", PWD)
            await login(admin_c, "ov-card-admin@example.com", PWD)
            await login(granted_c, "ov-card-point@example.com", PWD)
            await login(out_c, "ov-card-out@example.com", PWD)
            await login(creator_c, "ov-card-creator@example.com", PWD)
            assert _err(await out_c.put(CARDS, json={"cards": {"charts": []}})) == (404, "project_not_found")
            assert _err(await plain_c.put(CARDS, json={"cards": {"charts": []}})) == (403, "permission_denied")
            assert (await plain_c.get(CARDS)).status_code == 200, "读随项目可见：普通成员也能读"
            first = await owner_c.put(CARDS, json={"cards": {"charts": []}})
            assert first.status_code == 200, first.text
            second = await admin_c.put(CARDS, json={"cards": {"charts": []}, "version": 1})
            assert second.status_code == 200, second.text
            third = await granted_c.put(CARDS, json={"cards": {"charts": []}, "version": 2})
            assert third.status_code == 200, third.text
            assert [resp.json()["version"] for resp in (first, second, third)] == [1, 2, 3]
            # 没有成员名单的项目负责人是创建人：建自己的项目即可保存
            made = await creator_c.post("/api/v1/projects", json={"name": "ov-made", "key": "ov-made"})
            assert made.status_code == 200, made.text
            saved = await creator_c.put("/api/v1/projects/ov-made/overview/cards", json={"cards": {"charts": []}})
            assert saved.status_code == 200, saved.text
            assert saved.json()["version"] == 1
            # 未登录一律 401（require_auth）
            assert (await anon.get(CARDS)).status_code == 401





# ----------------------------------------------------------------------
# 与项目生命周期的衔接
# ----------------------------------------------------------------------


async def test_deleting_the_project_removes_its_layouts() -> None:
    fake = FakeGit()
    app = make_app(fake)
    async with new_client(app) as client:
        await create_project(client, PROJECT)
        assert (await client.put(LAYOUT, json=LAYOUT_BODY)).status_code == 200
        assert (await client.put(CARDS, json={"cards": {"charts": [CARD_CHART]}, "version": None})).status_code == 200
        assert (await client.delete(BASE)).status_code == 200
        await create_project(client, PROJECT)  # 同名重建：另一个项目，不能继承旧项目的布局与卡片集合
        assert (await client.get(LAYOUT)).json() == {"layout": None}
        assert (await client.get(CARDS)).json() == {"cards": None, "version": None}
        identity = app.state.runtime.core.identity
        tenant = identity.current_tenant_id
        assert _service(app)._store.list_layouts(tenant, PROJECT) == []
        assert _service(app)._store.list_cards(tenant, PROJECT) == []


async def test_failed_identity_delete_restores_the_layout_too(monkeypatch: pytest.MonkeyPatch) -> None:
    """删除身份项目失败 → 刚清掉的布局与卡片集合随其它表一起原样写回（乐观锁版本号不丢）。"""
    fake = FakeGit()
    app = make_app(fake)
    async with new_client(app) as client:
        await create_project(client, PROJECT)
        saved = await client.put(LAYOUT, json=LAYOUT_BODY)
        assert saved.status_code == 200, saved.text
        cards = await client.put(CARDS, json={"cards": {"charts": [CARD_CHART]}, "version": None})
        assert cards.status_code == 200, cards.text

        def exploded(project_id: str) -> dict[str, Any]:
            raise RuntimeError("identity exploded")

        monkeypatch.setattr(app.state.runtime.core.identity, "delete_project", exploded)
        resp = await client.delete(BASE)
        assert (resp.status_code, resp.json()["code"], resp.json()["data"]) == (
            503,
            "project_delete_failed",
            {"configRestored": True},
        ), resp.text
        assert (await client.get(LAYOUT)).json() == saved.json()
        assert (await client.get(CARDS)).json() == cards.json(), "卡片集合连同乐观锁版本号一起写回"


def test_memory_reset_clears_layouts_with_the_other_tables() -> None:
    """``reset_to_clean_state`` 走 ``reset()``：内存模式的布局行与卡片集合行随其它表一起清空。"""
    store = MemoryConfigStore()
    store.put_layout(
        {
            "id": "pol-1",
            "tenant_id": "t",
            "project_id": "p",
            "user_id": "u",
            "layout_json": json.dumps(LAYOUT_BODY["layout"]),
            "created_at": NOW,
            "created_by": "u",
            "updated_at": NOW,
        }
    )
    store.put_cards(
        {
            "id": "poc-1",
            "tenant_id": "t",
            "project_id": "p",
            "cards_json": json.dumps({"charts": [CARD_CHART_NORMALIZED]}),
            "rev": 1,
            "created_at": NOW,
            "created_by": "u",
            "updated_at": NOW,
        }
    )
    store.reset()
    assert store.list_layouts("t", "p") == [] and store.get_layout("t", "p", "u") is None
    assert store.list_cards("t", "p") == [] and store.get_cards("t", "p") is None


# ----------------------------------------------------------------------
# 指标（图表卡的数据源）：目录 / 取数 / 校验（docs/前端插件契约.md §9）
# ----------------------------------------------------------------------

METRICS = f"{OVERVIEW}/metrics"
METRIC_DATA = f"{METRICS}/data"


def test_parse_metric_key_shapes() -> None:
    from wharttest_contracts import ServiceError
    from wharttest_services.project_config.service_metrics import parse_metric_key

    assert parse_metric_key("system:versions-total") == ("system", "versions-total", None)
    assert parse_metric_key("plugin:com.wharttest.test-cases:cases-total") == (
        "plugin",
        "cases-total",
        "com.wharttest.test-cases",
    )
    for bad in ("", "system:", "system:BAD", "plugin:only-two", "plugin:com.acme..:x", "other:x", "system:x" * 30):
        with pytest.raises(ServiceError) as excinfo:
            parse_metric_key(bad)
        assert excinfo.value.code == "invalid_metric"
        assert excinfo.value.http_status == 400


def test_normalize_metric_data_validates_and_truncates() -> None:
    from wharttest_contracts import ServiceError
    from wharttest_services.project_config.service_metrics import normalize_metric_data

    # number：value 必须是有限数字；total 可空；多余键剥掉
    assert normalize_metric_data("system:x", "number", {"format": "number", "value": 3, "total": None, "junk": 1}) == {
        "metric": "system:x",
        "format": "number",
        "value": 3,
        "total": None,
    }
    assert normalize_metric_data("system:x", "number", {"format": "number", "value": 1, "total": 4})["total"] == 4
    for bad in (
        None,
        {},
        {"format": "distribution", "value": 1},  # 格式与声明不符
        {"format": "number"},  # 缺 value
        {"format": "number", "value": "3"},  # 字符串不是数字
        {"format": "number", "value": True},  # bool 不是数字
        {"format": "number", "value": float("nan")},
        {"format": "number", "value": float("inf")},
        {"format": "number", "value": 1, "total": "x"},
    ):
        with pytest.raises(ServiceError) as excinfo:
            normalize_metric_data("system:x", "number", bad)
        assert excinfo.value.code == "metric_data_invalid"
        assert excinfo.value.http_status == 502

    # series：点带双语与可选序列名；超限截断到 200；缺 label / 非 list 拒收
    points = [{"label": f"L{i}", "labelEn": f"E{i}", "value": i, "series": "s", "seriesEn": "S"} for i in range(205)]
    normalized = normalize_metric_data("plugin:a:b", "series", {"format": "series", "points": points})
    assert len(normalized["points"]) == 200
    assert normalized["points"][0] == {"label": "L0", "labelEn": "E0", "value": 0, "series": "s", "seriesEn": "S"}
    single = normalize_metric_data("plugin:a:b", "series", {"format": "series", "points": [{"label": "一月", "value": 2}]})
    assert single["points"] == [{"label": "一月", "value": 2}]
    for bad in (
        {"format": "series"},  # 缺 points
        {"format": "series", "points": "x"},
        {"format": "series", "points": [{"value": 1}]},  # 缺 label
        {"format": "series", "points": [{"label": "x", "value": "1"}]},
        {"format": "series", "points": [{"label": "x", "value": 1, "series": 3}]},  # 序列名不是字符串
    ):
        with pytest.raises(ServiceError) as excinfo:
            normalize_metric_data("plugin:a:b", "series", bad)
        assert excinfo.value.code == "metric_data_invalid"

    # distribution：同一条形状规则
    dist = normalize_metric_data(
        "plugin:a:b",
        "distribution",
        {"format": "distribution", "items": [{"label": "进行中", "labelEn": "Active", "value": 4}]},
    )
    assert dist["items"] == [{"label": "进行中", "labelEn": "Active", "value": 4}]
    with pytest.raises(ServiceError):
        normalize_metric_data("plugin:a:b", "distribution", {"format": "distribution", "items": [{"label": "x"}]})


async def test_metrics_meta_lists_the_system_registry_and_no_plugin_groups() -> None:
    fake = FakeGit()
    async with new_client(make_app(fake)) as client:
        await create_project(client, PROJECT)
        resp = await client.get(METRICS)
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["plugins"] == []
        assert [metric["key"] for metric in body["system"]] == [
            "system:versions-total",
            "system:versions-by-status",
        ]
        assert {metric["format"] for metric in body["system"]} == {"number", "distribution"}


async def test_system_metric_data_counts_versions() -> None:
    """系统指标从版本表现算（不出网）：分布项恒全给且带双语标签，versionId 对系统指标无效。

    2026-12-23 起系统指标按《质量指标》收口为版本两条，仓库信息不再作为概览指标（汇总接口与
    底座「代码仓库」卡照旧呈现仓库）。
    """
    fake = FakeGit()
    fake.stub("ok-a")
    fake.stub("bad-0")
    app = make_app(fake, now=ticking_now())
    async with new_client(app) as client:
        await create_project(client, PROJECT)
        ok = await _repo(client, "ok-a")
        await _version(client, "v-active")
        locked = await _version(client, "v-locked", [(ok["id"], "main")])
        await _post(client, locked["id"], "lock")

        requests_before = len(fake.requests)
        resp = await client.get(METRIC_DATA, params={"metric": "system:versions-total", "versionId": "ver-x"})
        assert resp.status_code == 200, resp.text
        assert resp.json() == {"metric": "system:versions-total", "format": "number", "value": 2, "total": None}

        by_status = (await client.get(METRIC_DATA, params={"metric": "system:versions-by-status"})).json()
        assert by_status["format"] == "distribution"
        assert [item["value"] for item in by_status["items"]] == [1, 1, 0, 0]
        assert [item["labelEn"] for item in by_status["items"]] == ["Active", "Locked", "Released", "Archived"]
        assert len(fake.requests) == requests_before, "系统指标只读表，不出网"


async def test_metric_data_rejects_bad_shapes_and_unknown_metrics() -> None:
    fake = FakeGit()
    async with new_client(make_app(fake)) as client:
        await create_project(client, PROJECT)
        assert _err(await client.get(METRIC_DATA, params={"metric": "system:BAD KEY"})) == (400, "invalid_metric")
        assert _err(await client.get(METRIC_DATA, params={"metric": ""})) == (400, "invalid_metric")
        assert _err(
            await client.get(METRIC_DATA, params={"metric": "system:versions-total", "versionId": "ver x"})
        ) == (400, "invalid_version_id")
        assert _err(await client.get(METRIC_DATA, params={"metric": "system:nope"})) == (404, "metric_not_found")
        # 插件指标：路由层先查声明——插件不存在 / 未声明这条指标都按 metric_not_found 拒绝，不透传插件侧细节
        assert _err(await client.get(METRIC_DATA, params={"metric": "plugin:com.acme.ghost:x"})) == (
            404,
            "metric_not_found",
        )


def _plugin_metrics(*metrics: Any) -> list[Any]:
    """一个插件的 ``overview.metrics`` 清单（``_plugin_metric_groups`` / ``_plugin_metric_data`` 只读这些）。"""
    return list(metrics)


def _metric(
    metric_id: str, fmt: str = "number", denominator: tuple[str, str] | None = None
) -> OverviewMetricSpec:
    spec = {"id": metric_id, "format": fmt, "name": metric_id, "nameEn": metric_id}
    if denominator is not None:
        spec["denominator"] = {"pluginId": denominator[0], "metric": denominator[1]}
    return OverviewMetricSpec(**spec)


class _MetricRuntime:
    """够目录装配与指标取数用的运行时替身：启用插件清单（插件 id → 指标声明）、项目可用性、
    按 ``(plugin, metric)`` 应答的转发（并记下每次转发的版本参数）。"""

    def __init__(
        self,
        manifests: dict[str, list[Any]],
        *,
        blocked: set[str] | None = None,
        answers: dict[tuple[str, str], dict[str, Any]] | None = None,
    ) -> None:
        self.host = SimpleNamespace(
            entries=[
                SimpleNamespace(
                    id=plugin_id,
                    state="active",
                    manifest=SimpleNamespace(
                        id=plugin_id,
                        name="plugin",
                        overview=SimpleNamespace(name_en="", metrics=metrics),
                    ),
                )
                for plugin_id, metrics in manifests.items()
            ]
        )
        self.blocked = blocked or set()
        self.answers = answers or {}
        self.calls: list[tuple[str, str, str | None]] = []

    def resolve_plugin_id(self, plugin_id: str) -> str:
        return plugin_id

    async def check_project_plugin_access_async(
        self, plugin_id: str, *, method: str = "GET", project_id: str | None = None
    ) -> None:
        if plugin_id in self.blocked:
            raise ServiceError("plugin_denied", "denied", http_status=403)

    async def dispatch_plugin_http(
        self,
        plugin_id: str,
        method: str,
        subpath: str,
        *,
        query: dict[str, Any],
        body: Any,
        headers: dict[str, str],
        project_id: str | None = None,
        host_extra: dict[str, Any] | None = None,
    ) -> Any:
        assert (method, subpath) == ("GET", "overview/metric")
        # 路由给插件指标转发注入 _host.projectVersions（跨版本 series 的出点标签）；
        # 替身收下即可，转发次数断言只关心 (插件, 指标, 版本) 序列。
        assert host_extra is None or set(host_extra) == {"projectVersions"}
        self.calls.append((plugin_id, query["metric"], query.get("projectVersionId")))
        return self.answers[(plugin_id, query["metric"])]


def test_compose_ratio_metric_turns_two_counts_into_a_percentage() -> None:
    """跨插件比率：分子 ÷ 分母 → 「value = 百分比、total = 100」；分母为 0 回 total = null；分母不是计数 → 502。"""
    from wharttest_services.project_config.service_metrics import compose_ratio_metric

    numerator = {"metric": "plugin:a:cov", "format": "number", "value": 3, "total": None}
    assert compose_ratio_metric(numerator, {"format": "number", "value": 8, "total": None}) == {
        **numerator,
        "value": 38,  # 3 ÷ 8 = 37.5，四舍五入进位（与前端 Math.round 同口径）
        "total": 100,
    }
    assert compose_ratio_metric({**numerator, "value": 1}, {"format": "number", "value": 8, "total": None})[
        "value"
    ] == 13
    assert compose_ratio_metric({**numerator, "value": 150}, {"format": "number", "value": 100, "total": None}) == {
        **numerator,
        "value": 150,  # 计数比可以超过 100%（接口用例多于功能用例），原样给、不截断
        "total": 100,
    }
    # 分母为 0：还没有可比的数据，不给一个看起来像「测出来 0%」的 total
    assert compose_ratio_metric({**numerator, "value": 0}, {"format": "number", "value": 0, "total": None}) == {
        **numerator,
        "value": 0,
        "total": None,
    }
    for bad in (
        {"format": "number", "value": 87, "total": 100},  # 拿比率当分母没有意义
        {"format": "distribution", "items": []},
    ):
        with pytest.raises(ServiceError) as excinfo:
            compose_ratio_metric(numerator, bad)
        assert excinfo.value.code == "metric_data_invalid"
        assert excinfo.value.http_status == 502


def test_ratio_metric_is_listed_only_while_its_denominator_plugin_is_reachable() -> None:
    """清单里带 ``denominator`` 的比率指标：分母插件在本项目可用、且那条指标是不带分母的计数时才列出。"""
    from wharttest_server.project_overview_routes import _plugin_metric_groups

    base = _plugin_metrics(_metric("total"), _metric("dist", "distribution"))
    ratio = _plugin_metrics(_metric("plain"), _metric("coverage", denominator=("com.acme.base", "total")))
    only_ratio = _plugin_metrics(_metric("coverage", denominator=("com.acme.base", "total")))

    def listed(rt: _MetricRuntime) -> list[tuple[str, list[str]]]:
        groups = asyncio.run(_plugin_metric_groups(rt, PROJECT))
        return [(group["pluginId"], [m["key"] for m in group["metrics"]]) for group in groups]

    # 分母在位：比率指标照常列出
    assert listed(_MetricRuntime({"com.acme.base": base, "com.acme.ratio": ratio})) == [
        ("com.acme.base", ["plugin:com.acme.base:total", "plugin:com.acme.base:dist"]),
        ("com.acme.ratio", ["plugin:com.acme.ratio:plain", "plugin:com.acme.ratio:coverage"]),
    ]
    # 分母插件在本项目不可用：比率指标不列出（不泄露对方插件的存在性），其余指标照常
    assert listed(
        _MetricRuntime({"com.acme.base": base, "com.acme.ratio": ratio}, blocked={"com.acme.base"})
    ) == [("com.acme.ratio", ["plugin:com.acme.ratio:plain"])]
    # 分母指标不存在 / 不是计数 / 自己又带分母：比率指标同样不列出（分母插件自己的指标照常列）；
    # 整组都没有可列的指标时这一组也不出现
    for base_manifest, expected in (
        (_plugin_metrics(), []),  # 没声明那条指标
        (
            _plugin_metrics(_metric("total", "distribution")),  # 不是计数
            [("com.acme.base", ["plugin:com.acme.base:total"])],
        ),
        (  # 分母自己还有分母（指向不存在的插件）：那条指标自己也列不出来
            _plugin_metrics(_metric("total", denominator=("com.acme.other", "n"))),
            [],
        ),
    ):
        assert listed(_MetricRuntime({"com.acme.base": base_manifest, "com.acme.ratio": only_ratio})) == expected
    # 分母插件根本没启用：同样不列出
    assert listed(_MetricRuntime({"com.acme.ratio": only_ratio})) == []


async def test_ratio_metric_data_fetches_the_denominator_then_composes() -> None:
    """取数：先按同一个 versionId 取分母、再取分子，宿主合成百分比；分母取不到 404、分母不是计数 502。"""
    from wharttest_server.project_overview_routes import _plugin_metric_data

    count = {"ok": True, "format": "number", "value": 8, "total": None}
    rt = _MetricRuntime(
        {
            "com.acme.base": _plugin_metrics(_metric("total")),
            "com.acme.ratio": _plugin_metrics(_metric("coverage", denominator=("com.acme.base", "total"))),
        },
        answers={
            ("com.acme.base", "total"): count,
            # 分子自带 total 也不算数：声明了分母的指标，total 一律由宿主合成
            ("com.acme.ratio", "coverage"): {"ok": True, "format": "number", "value": 3, "total": 7},
        },
    )
    data = await _plugin_metric_data(rt, PROJECT, "com.acme.ratio", "coverage", "ver-1")
    assert data == {"metric": "plugin:com.acme.ratio:coverage", "format": "number", "value": 38, "total": 100}
    assert rt.calls == [("com.acme.base", "total", "ver-1"), ("com.acme.ratio", "coverage", "ver-1")]

    # 不带版本范围：两边都不带（全部版本）
    rt.calls.clear()
    await _plugin_metric_data(rt, PROJECT, "com.acme.ratio", "coverage", None)
    assert rt.calls == [("com.acme.base", "total", None), ("com.acme.ratio", "coverage", None)]

    # 分母为 0：回落数字卡口径
    rt.answers[("com.acme.base", "total")] = {"ok": True, "format": "number", "value": 0, "total": None}
    empty = await _plugin_metric_data(rt, PROJECT, "com.acme.ratio", "coverage", None)
    assert empty == {"metric": "plugin:com.acme.ratio:coverage", "format": "number", "value": 0, "total": None}

    # 分母插件在本项目不可用：这条指标当作不存在，一次转发都不发
    rt.blocked = {"com.acme.base"}
    rt.calls.clear()
    with pytest.raises(ServiceError) as excinfo:
        await _plugin_metric_data(rt, PROJECT, "com.acme.ratio", "coverage", None)
    assert (excinfo.value.code, excinfo.value.http_status) == ("metric_not_found", 404)
    assert rt.calls == []

    # 分母插件回的不是计数（带 total）：形状不对，502
    rt.blocked = set()
    rt.answers[("com.acme.base", "total")] = {"ok": True, "format": "number", "value": 87, "total": 100}
    with pytest.raises(ServiceError) as excinfo:
        await _plugin_metric_data(rt, PROJECT, "com.acme.ratio", "coverage", None)
    assert (excinfo.value.code, excinfo.value.http_status) == ("metric_data_invalid", 502)


async def test_metric_routes_serve_a_ratio_metric_end_to_end(monkeypatch: pytest.MonkeyPatch) -> None:
    """路由接线：目录列出比率指标，取数接口回合成后的百分比（``project.view``，与其它指标同一判定）。"""
    fake = FakeGit()
    app = make_app(fake)
    async with new_client(app) as client:
        await create_project(client, PROJECT)
        # 测试替身：把运行时的插件面（清单 / 可用性 / 转发）整体换成 _MetricRuntime 的行为
        rt = app.state.runtime
        stand_in = _MetricRuntime(
            {
                "com.acme.base": _plugin_metrics(_metric("total")),
                "com.acme.ratio": _plugin_metrics(_metric("coverage", denominator=("com.acme.base", "total"))),
            },
            answers={
                ("com.acme.base", "total"): {"ok": True, "format": "number", "value": 4, "total": None},
                ("com.acme.ratio", "coverage"): {"ok": True, "format": "number", "value": 1, "total": None},
            },
        )
        monkeypatch.setattr(rt, "host", stand_in.host)
        monkeypatch.setattr(rt, "resolve_plugin_id", stand_in.resolve_plugin_id)
        monkeypatch.setattr(rt, "check_project_plugin_access_async", stand_in.check_project_plugin_access_async)
        monkeypatch.setattr(rt, "dispatch_plugin_http", stand_in.dispatch_plugin_http)

        catalog = await client.get(METRICS)
        assert catalog.status_code == 200, catalog.text
        assert [(g["pluginId"], [m["key"] for m in g["metrics"]]) for g in catalog.json()["plugins"]] == [
            ("com.acme.base", ["plugin:com.acme.base:total"]),
            ("com.acme.ratio", ["plugin:com.acme.ratio:coverage"]),
        ]
        resp = await client.get(METRIC_DATA, params={"metric": "plugin:com.acme.ratio:coverage", "versionId": "ver-1"})
        assert resp.status_code == 200, resp.text
        assert resp.json() == {
            "metric": "plugin:com.acme.ratio:coverage",
            "format": "number",
            "value": 25,
            "total": 100,
        }
        assert stand_in.calls == [("com.acme.base", "total", "ver-1"), ("com.acme.ratio", "coverage", "ver-1")]


async def test_layout_round_trips_metric_and_stat_chart_type() -> None:
    """charts 带 ``metric``（形状校验）与 ``stat`` 类型 / ``stat-basic`` 变体原样存取；坏 key 整份 400。"""
    fake = FakeGit()
    async with new_client(make_app(fake)) as client:
        await create_project(client, PROJECT)
        body = {
            "layout": {
                "v": 2,
                "items": [
                    {"id": "versions", "x": 0, "y": 0, "w": 8, "h": 2},
                    {"id": "chart-stat", "x": 8, "y": 0, "w": 4, "h": 2},
                ],
                "hidden": ["chart-legacy"],
                "charts": [
                    {
                        "id": "chart-stat",
                        "type": "stat",
                        "variant": "stat-basic",
                        "metric": "system:versions-total",
                        "colors": ["#1677FF"],
                        "junk": "dropped",
                    },
                    {"id": "chart-legacy", "type": "pie", "colors": ["#111111", "#222222", "#333333", "#444444"]},
                ],
            }
        }
        resp = await client.put(LAYOUT, json=body)
        assert resp.status_code == 200, resp.text
        saved = resp.json()["layout"]
        assert saved["charts"][0] == {
            "id": "chart-stat",
            "type": "stat",
            "variant": "stat-basic",
            "metric": "system:versions-total",
            "colors": ["#1677FF"],
        }
        # 不带 metric 的旧样例图兼容存取
        assert saved["charts"][1] == {
            "id": "chart-legacy",
            "type": "pie",
            "colors": ["#111111", "#222222", "#333333", "#444444"],
        }
        assert (await client.get(LAYOUT)).json()["layout"]["charts"] == saved["charts"]

        for bad_metric in ("system:", "plugin:only-two", "system:BAD", "x" * 161, 42):
            bad = {
                "layout": {
                    "v": 2,
                    "items": [{"id": "chart-stat", "x": 0, "y": 0, "w": 2, "h": 2}],
                    "hidden": [],
                    "charts": [{"id": "chart-stat", "type": "line", "metric": bad_metric}],
                }
            }
            assert _err(await client.put(LAYOUT, json=bad)) == (400, "invalid_layout")
        # stat 只认 stat-basic 变体
        bad_variant = {
            "layout": {
                "v": 2,
                "items": [{"id": "chart-stat", "x": 0, "y": 0, "w": 2, "h": 2}],
                "hidden": [],
                "charts": [{"id": "chart-stat", "type": "stat", "variant": "line-basic"}],
            }
        }
        assert _err(await client.put(LAYOUT, json=bad_variant)) == (400, "invalid_layout")


async def test_metric_routes_follow_project_visibility_and_permission() -> None:
    """指标目录与取数同概览三接口：只要 ``project.view``——非成员 404、缺权限 403。"""
    fake = FakeGit()
    app = make_app(fake, require_auth=True)
    async with running(app), new_client(app) as admin:
        await login(admin, ADMIN_EMAIL, ADMIN_PWD)
        await create_project(admin, PROJECT)
        viewer = await provision(admin, "ov_view_m", ["project.view"], "ov-view-m@example.com")
        blind = await provision(admin, "ov_blind_m", ["approval.view"], "ov-blind-m@example.com")
        for name in (viewer, blind):
            assert (await admin.post(f"{BASE}/members", json={"name": name})).status_code == 200
        metric_reads = (
            ("get", METRICS, {}),
                ("get", METRIC_DATA, {"metric": "system:versions-total"}),
        )
        async with (
            new_client(app) as view,
            new_client(app) as no_view,
        ):
            await login(view, "ov-view-m@example.com", PWD)
            await login(no_view, "ov-blind-m@example.com", PWD)
            for _, path, params in metric_reads:
                assert (await view.get(path, params=params)).status_code == 200, path
                resp = await no_view.get(path, params=params)
                assert _err(resp) == (403, "permission_denied"), (path, resp.text)
        # 非成员（没加进项目）按项目不可见 404
        await provision(admin, "ov_out_m", ["project.view"], "ov-out-m@example.com")
        async with new_client(app) as out:
            await login(out, "ov-out-m@example.com", PWD)
            for _, path, params in metric_reads:
                assert (await out.get(path, params=params)).status_code == 404, path
