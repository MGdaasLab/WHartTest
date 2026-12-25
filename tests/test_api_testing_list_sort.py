"""Server-side sorting for the api-testing plugin's server-paginated list actions.

Covers the whitelisted sort keys of models/list, scenarios/list, suites/list and runs/list: both
directions, fallback to the endpoint default order for unknown/absent keys, and stable
pagination (a sort with ties returns every row exactly once across pages).
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from test_api_testing_bundled_plugin import (
    _item,
    _ok,
    _seed_api,
    at,
    runtime,
)

pytestmark = pytest.mark.heavy

_SHARED_FIXTURES = (at, runtime)


def _rows(runtime: Any, action: str, payload: dict[str, Any], **params: Any) -> list[dict[str, Any]]:
    return _ok(runtime, action, {**payload, **params, "pageSize": 200})["items"]


def _ids(runtime: Any, action: str, payload: dict[str, Any], **params: Any) -> list[str]:
    return [row["id"] for row in _rows(runtime, action, payload, **params)]


def _collect_paged(
    runtime: Any,
    action: str,
    payload: dict[str, Any],
    *,
    page_size: int,
    **params: Any,
) -> list[dict[str, Any]]:
    first = _ok(runtime, action, {**payload, **params, "page": 1, "pageSize": page_size})
    total = int(first["total"])
    items = list(first["items"])
    page = 1
    while len(items) < total:
        page += 1
        res = _ok(runtime, action, {**payload, **params, "page": page, "pageSize": page_size})
        assert res["items"], "page returned no rows before total was reached"
        items.extend(res["items"])
    return items


def _set_timestamps(runtime: Any, table: str, stamps: dict[str, str]) -> None:
    with runtime.store._session() as conn:
        for row_id, stamp in stamps.items():
            conn.execute(f"UPDATE {table} SET updated_at = ? WHERE id = ?", (stamp, row_id))


def _stamp(seconds: int) -> str:
    return f"2026-01-01T00:00:{seconds:02d}.000000Z"


def _fields(count: int) -> list[dict[str, Any]]:
    return [{"name": f"f{index}", "type": "string"} for index in range(count)]


def test_models_list_server_sort(at: SimpleNamespace, runtime: Any) -> None:
    """models/list: whitelisted keys, both directions, default fallback, cross-page stability."""
    models = [
        {"name": "Echo", "description": "zeta", "fields": _fields(1)},
        {"name": "alpha", "description": "same", "fields": _fields(2)},
        {"name": "Charlie", "description": "same", "fields": _fields(0)},
        {"name": "Bravo", "description": "Alpha", "fields": _fields(5)},
        {"name": "Delta", "description": "same", "fields": _fields(2)},
    ]
    _ok(
        runtime,
        "models/apply-import",
        {"projectVersionId": "v1", "sourceName": "seed.json", "models": models},
    )
    base = {"projectVersionId": "v1"}
    rows = _rows(runtime, "models/list", base)
    by_name = {row["name"]: row["id"] for row in rows}
    with runtime.store._session() as conn:
        stamps = {
            "Echo": _stamp(5),
            "alpha": _stamp(4),
            "Charlie": _stamp(3),
            "Bravo": _stamp(2),
            "Delta": _stamp(1),
        }
        for name, stamp in stamps.items():
            conn.execute(
                "UPDATE api_data_models SET updated_at = ? "
                "WHERE tenant_id = 't-1' AND project_id = 'p-1' AND name = ?",
                (stamp, name),
            )

    names_asc = ["alpha", "Bravo", "Charlie", "Delta", "Echo"]
    assert _ids(runtime, "models/list", base, sortBy="name", sortDir="asc") == [
        by_name[name] for name in names_asc
    ]
    assert _ids(runtime, "models/list", base, sortBy="name", sortDir="desc") == [
        by_name[name] for name in reversed(names_asc)
    ]
    assert _ids(runtime, "models/list", base, sortBy="fieldCount", sortDir="asc") == [
        by_name[name] for name in ["Charlie", "Echo", "alpha", "Delta", "Bravo"]
    ]
    assert _ids(runtime, "models/list", base, sortBy="fieldCount", sortDir="desc") == [
        by_name[name] for name in ["Bravo", "Delta", "alpha", "Echo", "Charlie"]
    ]
    assert _ids(runtime, "models/list", base, sortBy="description", sortDir="asc") == [
        by_name[name] for name in ["Bravo", "alpha", "Charlie", "Delta", "Echo"]
    ]
    assert _ids(runtime, "models/list", base, sortBy="updatedAt", sortDir="desc") == [
        by_name[name] for name in ["Echo", "alpha", "Charlie", "Bravo", "Delta"]
    ]
    assert _ids(runtime, "models/list", base, sortBy="updatedAt", sortDir="asc") == [
        by_name[name] for name in ["Delta", "Bravo", "Charlie", "alpha", "Echo"]
    ]

    # Unknown / absent sort keys fall back to the default order; a valid key defaults ascending.
    default_ids = _ids(runtime, "models/list", base)
    assert default_ids == [by_name[name] for name in names_asc]
    assert _ids(runtime, "models/list", base, sortBy="unknown", sortDir="desc") == default_ids
    assert _ids(runtime, "models/list", base, sortBy="name; DROP TABLE x", sortDir="asc") == default_ids
    assert _ids(runtime, "models/list", base, sortBy="name") == default_ids
    assert _ids(runtime, "models/list", base, sortBy="fieldCount", sortDir="bogus") == [
        by_name[name] for name in ["Charlie", "Echo", "alpha", "Delta", "Bravo"]
    ]

    # Ties on fieldCount must page without duplicates or gaps (rowid tiebreaker).
    full = _collect_paged(runtime, "models/list", base, page_size=200, sortBy="fieldCount", sortDir="desc")
    paged = _collect_paged(runtime, "models/list", base, page_size=2, sortBy="fieldCount", sortDir="desc")
    full_ids = [row["id"] for row in full]
    paged_ids = [row["id"] for row in paged]
    assert paged_ids == full_ids
    assert len(paged_ids) == len(set(paged_ids)) == 5


def test_scenarios_list_server_sort(at: SimpleNamespace, runtime: Any) -> None:
    """scenarios/list: whitelisted keys, both directions, default fallback, cross-page stability."""
    specs = [
        ("Echo", "zeta", 1),
        ("alpha", "same", 3),
        ("Charlie", "same", 1),
        ("Bravo", "Alpha", 2),
        ("Delta", "same", 4),
    ]
    created: list[dict[str, Any]] = []
    for name, description, step_count in specs:
        created.append(
            _item(
                runtime,
                "scenarios/create",
                {
                    "projectVersionId": "v1",
                    "name": name,
                    "description": description,
                    "steps": [{"type": "wait", "ms": 10} for _ in range(step_count)],
                },
            )
        )
    base = {"projectVersionId": "v1"}
    rows = _rows(runtime, "scenarios/list", base)
    by_name = {row["name"]: row["id"] for row in rows}
    _set_timestamps(
        runtime,
        "scenarios",
        {
            by_name["Echo"]: _stamp(5),
            by_name["alpha"]: _stamp(4),
            by_name["Charlie"]: _stamp(3),
            by_name["Bravo"]: _stamp(2),
            by_name["Delta"]: _stamp(1),
        },
    )

    created_ids = [row["id"] for row in created]
    assert _ids(runtime, "scenarios/list", base, sortBy="code", sortDir="asc") == created_ids
    assert _ids(runtime, "scenarios/list", base, sortBy="code", sortDir="desc") == list(
        reversed(created_ids)
    )
    names_asc = ["alpha", "Bravo", "Charlie", "Delta", "Echo"]
    assert _ids(runtime, "scenarios/list", base, sortBy="name", sortDir="asc") == [
        by_name[name] for name in names_asc
    ]
    assert _ids(runtime, "scenarios/list", base, sortBy="name", sortDir="desc") == [
        by_name[name] for name in reversed(names_asc)
    ]
    assert _ids(runtime, "scenarios/list", base, sortBy="stepCount", sortDir="asc") == [
        by_name[name] for name in ["Echo", "Charlie", "Bravo", "alpha", "Delta"]
    ]
    assert _ids(runtime, "scenarios/list", base, sortBy="stepCount", sortDir="desc") == [
        by_name[name] for name in ["Delta", "alpha", "Bravo", "Charlie", "Echo"]
    ]
    assert _ids(runtime, "scenarios/list", base, sortBy="description", sortDir="asc") == [
        by_name[name] for name in ["Bravo", "alpha", "Charlie", "Delta", "Echo"]
    ]
    assert _ids(runtime, "scenarios/list", base, sortBy="updatedAt", sortDir="desc") == [
        by_name[name] for name in ["Echo", "alpha", "Charlie", "Bravo", "Delta"]
    ]
    assert _ids(runtime, "scenarios/list", base, sortBy="updatedAt", sortDir="asc") == [
        by_name[name] for name in ["Delta", "Bravo", "Charlie", "alpha", "Echo"]
    ]

    # Default order is updated_at DESC, rowid DESC; invalid keys land on it.
    default_ids = _ids(runtime, "scenarios/list", base)
    assert default_ids == [by_name[name] for name in ["Echo", "alpha", "Charlie", "Bravo", "Delta"]]
    assert _ids(runtime, "scenarios/list", base, sortBy="notAKey", sortDir="asc") == default_ids
    assert _ids(runtime, "scenarios/list", base, sortBy="name") == [
        by_name[name] for name in names_asc
    ]

    # Ties on stepCount must page without duplicates or gaps (rowid tiebreaker).
    full = _collect_paged(runtime, "scenarios/list", base, page_size=200, sortBy="stepCount", sortDir="desc")
    paged = _collect_paged(runtime, "scenarios/list", base, page_size=2, sortBy="stepCount", sortDir="desc")
    full_ids = [row["id"] for row in full]
    paged_ids = [row["id"] for row in paged]
    assert paged_ids == full_ids
    assert len(paged_ids) == len(set(paged_ids)) == 5


def test_suites_list_server_sort(at: SimpleNamespace, runtime: Any) -> None:
    """suites/list: whitelisted keys (incl. env name / counts), fallback, cross-page stability."""
    api = _seed_api(runtime, "接口", "/echo")
    items = [
        _item(
            runtime,
            "tests/create",
            {
                "projectVersionId": "v1",
                "name": f"case-{index}",
                "apiId": api["id"],
                "request": {"method": "GET", "path": "/echo"},
            },
        )
        for index in range(3)
    ]
    scenarios = [
        _item(
            runtime,
            "scenarios/create",
            {
                "projectVersionId": "v1",
                "name": f"scn-{index}",
                "steps": [{"type": "wait", "ms": 10}],
            },
        )
        for index in range(4)
    ]
    envs = {
        name: _item(
            runtime,
            "environments/create",
            {"name": name, "baseUrl": "http://example.test"},
        )
        for name in ("Zeta env", "alpha env", "Beta env")
    }
    specs = [
        ("Echo", "Zeta env", 0, 1),
        ("alpha", "alpha env", 3, 4),
        ("Charlie", "Beta env", 1, 1),
        ("Bravo", "alpha env", 2, 2),
        ("Delta", "Zeta env", 1, 3),
    ]
    created: list[dict[str, Any]] = []
    for name, env_name, item_count, scenario_count in specs:
        created.append(
            _item(
                runtime,
                "suites/create",
                {
                    "projectVersionId": "v1",
                    "name": name,
                    "itemIds": [item["id"] for item in items[:item_count]],
                    "scenarioIds": [scenario["id"] for scenario in scenarios[:scenario_count]],
                    "environmentId": envs[env_name]["id"],
                },
            )
        )
    base = {"projectVersionId": "v1"}
    rows = _rows(runtime, "suites/list", base)
    by_name = {row["name"]: row["id"] for row in rows}
    _set_timestamps(
        runtime,
        "suites",
        {
            by_name["Echo"]: _stamp(3),
            by_name["alpha"]: _stamp(1),
            by_name["Charlie"]: _stamp(5),
            by_name["Bravo"]: _stamp(2),
            by_name["Delta"]: _stamp(4),
        },
    )

    created_ids = [row["id"] for row in created]
    assert _ids(runtime, "suites/list", base, sortBy="code", sortDir="asc") == created_ids
    assert _ids(runtime, "suites/list", base, sortBy="code", sortDir="desc") == list(
        reversed(created_ids)
    )
    names_asc = ["alpha", "Bravo", "Charlie", "Delta", "Echo"]
    assert _ids(runtime, "suites/list", base, sortBy="name", sortDir="asc") == [
        by_name[name] for name in names_asc
    ]
    assert _ids(runtime, "suites/list", base, sortBy="name", sortDir="desc") == [
        by_name[name] for name in reversed(names_asc)
    ]
    assert _ids(runtime, "suites/list", base, sortBy="environment", sortDir="asc") == [
        by_name[name] for name in ["alpha", "Bravo", "Charlie", "Echo", "Delta"]
    ]
    assert _ids(runtime, "suites/list", base, sortBy="environment", sortDir="desc") == [
        by_name[name] for name in ["Delta", "Echo", "Charlie", "Bravo", "alpha"]
    ]
    assert _ids(runtime, "suites/list", base, sortBy="itemCount", sortDir="asc") == [
        by_name[name] for name in ["Echo", "Charlie", "Delta", "Bravo", "alpha"]
    ]
    assert _ids(runtime, "suites/list", base, sortBy="itemCount", sortDir="desc") == [
        by_name[name] for name in ["alpha", "Bravo", "Delta", "Charlie", "Echo"]
    ]
    assert _ids(runtime, "suites/list", base, sortBy="scenarioCount", sortDir="desc") == [
        by_name[name] for name in ["alpha", "Delta", "Bravo", "Charlie", "Echo"]
    ]
    assert _ids(runtime, "suites/list", base, sortBy="scenarioCount", sortDir="asc") == [
        by_name[name] for name in ["Echo", "Charlie", "Bravo", "Delta", "alpha"]
    ]
    assert _ids(runtime, "suites/list", base, sortBy="updatedAt", sortDir="desc") == [
        by_name[name] for name in ["Charlie", "Delta", "Echo", "Bravo", "alpha"]
    ]
    assert _ids(runtime, "suites/list", base, sortBy="updatedAt", sortDir="asc") == [
        by_name[name] for name in ["alpha", "Bravo", "Echo", "Delta", "Charlie"]
    ]

    default_ids = _ids(runtime, "suites/list", base)
    assert default_ids == [by_name[name] for name in ["Charlie", "Delta", "Echo", "Bravo", "alpha"]]
    assert _ids(runtime, "suites/list", base, sortBy="nope", sortDir="asc") == default_ids
    assert _ids(runtime, "suites/list", base, sortBy="name") == [
        by_name[name] for name in names_asc
    ]

    # Ties on scenarioCount must page without duplicates or gaps (rowid tiebreaker).
    full = _collect_paged(runtime, "suites/list", base, page_size=200, sortBy="scenarioCount", sortDir="desc")
    paged = _collect_paged(runtime, "suites/list", base, page_size=2, sortBy="scenarioCount", sortDir="desc")
    full_ids = [row["id"] for row in full]
    paged_ids = [row["id"] for row in paged]
    assert paged_ids == full_ids
    assert len(paged_ids) == len(set(paged_ids)) == 5


def _insert_run(
    runtime: Any,
    *,
    run_id: str,
    code: str,
    name: str,
    environment_name: str,
    status: str,
    total: int,
    created_at: str,
    duration_seconds: int,
) -> None:
    started = _stamp(0)
    finished = _stamp(duration_seconds)
    with runtime.store._session() as conn:
        conn.execute(
            """
            INSERT INTO runs (id, tenant_id, project_id, project_version_id, code, name,
                environment_id, environment_name, scope_json, status, total, passed, failed,
                error, error_message, results_json, created_by, created_at, started_at, finished_at)
            VALUES (?, 't-1', 'p-1', 'v1', ?, ?, NULL, ?, '{"itemIds":[],"scenarioIds":[]}',
                ?, ?, 0, 0, 0, '', '[]', 'tester', ?, ?, ?)
            """,
            (run_id, code, name, environment_name, status, total, created_at, started, finished),
        )


def test_runs_list_server_sort(at: SimpleNamespace, runtime: Any) -> None:
    """runs/list: whitelisted keys, both directions, default fallback, cross-page stability."""
    specs = [
        ("run-1", "RUN-0001", "Echo", "Zeta", "done", 5, 5),
        ("run-2", "RUN-0002", "alpha", "alpha", "failed", 1, 1),
        ("run-3", "RUN-0003", "Charlie", "Beta", "done", 5, 3),
        ("run-4", "RUN-0004", "Bravo", "Alpha", "done", 3, 2),
        ("run-5", "RUN-0005", "Delta", "gamma", "cancelled", 1, 4),
    ]
    for index, (run_id, code, name, env_name, status, total, duration) in enumerate(specs):
        _insert_run(
            runtime,
            run_id=run_id,
            code=code,
            name=name,
            environment_name=env_name,
            status=status,
            total=total,
            created_at=_stamp(5 - index),
            duration_seconds=duration,
        )
    base = {"projectVersionId": "v1"}
    by_name = {row["name"]: row["id"] for row in _rows(runtime, "runs/list", base)}

    assert _ids(runtime, "runs/list", base, sortBy="code", sortDir="asc") == [
        f"run-{index}" for index in range(1, 6)
    ]
    assert _ids(runtime, "runs/list", base, sortBy="code", sortDir="desc") == [
        f"run-{index}" for index in range(5, 0, -1)
    ]
    names_asc = ["alpha", "Bravo", "Charlie", "Delta", "Echo"]
    assert _ids(runtime, "runs/list", base, sortBy="name", sortDir="asc") == [
        by_name[name] for name in names_asc
    ]
    assert _ids(runtime, "runs/list", base, sortBy="name", sortDir="desc") == [
        by_name[name] for name in reversed(names_asc)
    ]
    assert _ids(runtime, "runs/list", base, sortBy="environmentName", sortDir="asc") == [
        by_name[name] for name in ["alpha", "Bravo", "Charlie", "Delta", "Echo"]
    ]
    assert _ids(runtime, "runs/list", base, sortBy="environmentName", sortDir="desc") == [
        by_name[name] for name in ["Echo", "Delta", "Charlie", "Bravo", "alpha"]
    ]
    assert _ids(runtime, "runs/list", base, sortBy="total", sortDir="desc") == [
        by_name[name] for name in ["Charlie", "Echo", "Bravo", "Delta", "alpha"]
    ]
    assert _ids(runtime, "runs/list", base, sortBy="total", sortDir="asc") == [
        by_name[name] for name in ["alpha", "Delta", "Bravo", "Echo", "Charlie"]
    ]
    assert _ids(runtime, "runs/list", base, sortBy="status", sortDir="asc") == [
        by_name[name] for name in ["Delta", "Echo", "Charlie", "Bravo", "alpha"]
    ]
    assert _ids(runtime, "runs/list", base, sortBy="status", sortDir="desc") == [
        by_name[name] for name in ["alpha", "Bravo", "Charlie", "Echo", "Delta"]
    ]
    assert _ids(runtime, "runs/list", base, sortBy="durationMs", sortDir="asc") == [
        by_name[name] for name in ["alpha", "Bravo", "Charlie", "Delta", "Echo"]
    ]
    assert _ids(runtime, "runs/list", base, sortBy="durationMs", sortDir="desc") == [
        by_name[name] for name in ["Echo", "Delta", "Charlie", "Bravo", "alpha"]
    ]
    assert _ids(runtime, "runs/list", base, sortBy="createdAt", sortDir="desc") == [
        by_name[name] for name in ["Echo", "alpha", "Charlie", "Bravo", "Delta"]
    ]
    assert _ids(runtime, "runs/list", base, sortBy="createdAt", sortDir="asc") == [
        by_name[name] for name in ["Delta", "Bravo", "Charlie", "alpha", "Echo"]
    ]

    default_ids = _ids(runtime, "runs/list", base)
    assert default_ids == [by_name[name] for name in ["Echo", "alpha", "Charlie", "Bravo", "Delta"]]
    assert _ids(runtime, "runs/list", base, sortBy="bogus", sortDir="asc") == default_ids
    assert _ids(runtime, "runs/list", base, sortBy="name") == [
        by_name[name] for name in names_asc
    ]

    # Ties on total must page without duplicates or gaps (rowid tiebreaker).
    full = _collect_paged(runtime, "runs/list", base, page_size=200, sortBy="total", sortDir="desc")
    paged = _collect_paged(runtime, "runs/list", base, page_size=2, sortBy="total", sortDir="desc")
    full_ids = [row["id"] for row in full]
    paged_ids = [row["id"] for row in paged]
    assert paged_ids == full_ids
    assert len(paged_ids) == len(set(paged_ids)) == 5
