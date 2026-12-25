"""并发编辑同一个密文（MR !140 合并守护修复）。

条目整体是一列密文：键值对的编辑是「读行 → 解密 → 合并 → 加密 → 写库」，令牌的编辑是「读行 → 按此刻的行合并请求体
→ 写库」。读与合并若在互斥区外、只有写库在互斥区内，两个并发编辑都从旧的那一行各自合并，后写的把先写的整列覆盖——
先写新增的键 / 改掉的字段就静默丢了。现在整段都在同一个互斥区内：后到的编辑按先落库的结果合并，两边都生效。

闸门沿用 ``tests/test_project_config_delete_race.py`` 的 ``IoGate``，挂在服务层 ``_io`` 上、停在指定存储调用**执行完、
结果还没交回去**的那一刻（读到的已是停之前的快照）：先到的编辑停在读之后，后到的要么越过它先落库（修复前）、要么
必须等它写完（修复后）。交错顺序钉死、不靠 sleep 猜时序；内存模式、不联网。
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

import pytest

from tests.test_project_config_contracts import ORIGIN, create_project, make_app, new_client
from tests.test_project_config_delete_race import (
    BASE,
    PLAIN,
    PROJECT,
    GatedGit,
    IoGate,
    _service,
    _settled,
)
from tests.test_project_config_write_race import _blocked

SECRETS = f"{BASE}/secrets"


def _park_after_read(monkeypatch: pytest.MonkeyPatch, service: Any, name: str) -> IoGate:
    """给服务的 ``_io`` 装闸：名为 ``name`` 的存储调用第一次进来时执行完、结果还没交回去就停住，直到放行。"""
    gate = IoGate()
    original = service._io

    async def io(fn: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Any:
        result = await original(fn, *args, **kwargs)
        if getattr(fn, "__name__", "") == name:
            await gate.hold()
        return result

    monkeypatch.setattr(service, "_io", io)
    return gate


async def _create(client: Any, body: dict[str, Any]) -> dict[str, Any]:
    resp = await client.post(SECRETS, json=body)
    assert resp.status_code == 201, resp.text
    return resp.json()


async def _row(client: Any, secret_id: str) -> dict[str, Any]:
    return next(item for item in (await client.get(SECRETS)).json()["items"] if item["id"] == secret_id)


# ----------------------------------------------------------------------
# 键值对：两个编辑同时改条目
# ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("second", "expected_keys"),
    [
        ({"items": [{"key": "port", "value": "5432"}]}, ["host", "password", "port", "user"]),
        ({"removeKeys": ["password"]}, ["host", "user"]),
    ],
    ids=["add-and-add", "add-and-remove"],
)
async def test_concurrent_kv_edits_both_land(
    monkeypatch: pytest.MonkeyPatch, second: dict[str, Any], expected_keys: list[str]
) -> None:
    """两个编辑同时改同一个键值对密文（各自新增一个键 / 一个新增一个删除）：先到的停在互斥区内的读之后，后到的必须等它
    写完再按此刻的条目合并——放行后两边都 200、两边的改动都在，谁也不会把谁整列覆盖掉。"""
    fake = GatedGit()
    app = make_app(fake)
    async with new_client(app) as client:
        await create_project(client, PROJECT)
        created = await _create(
            client,
            {
                "name": "db",
                "kind": "kv",
                "items": [{"key": "host", "value": "10.0.8.7"}, {"key": "password", "value": "s3cr3t"}],
            },
        )
        path = f"{SECRETS}/{created['id']}"
        gate = _park_after_read(monkeypatch, _service(app), "get_secret_kv")
        first = asyncio.create_task(client.put(path, json={"items": [{"key": "user", "value": "alice"}]}))
        await gate.parked()

        other = asyncio.create_task(client.put(path, json=second))
        assert await _blocked(other), "后到的编辑越过了先到的：读与合并不在互斥区内"
        gate.release()

        landed, later = await _settled(first), await _settled(other)
        assert (landed.status_code, later.status_code) == (200, 200), (landed.text, later.text)
        assert sorted((await _row(client, created["id"]))["keys"]) == expected_keys
        assert (await client.get(SECRETS)).json()["total"] == 1


# ----------------------------------------------------------------------
# 令牌：两个编辑各改一个字段
# ----------------------------------------------------------------------


async def test_concurrent_token_edits_on_different_fields_both_land(monkeypatch: pytest.MonkeyPatch) -> None:
    """令牌类同一条路径：改用户名的编辑停在互斥区内的读之后，改描述的编辑要等它写完、再按此刻的行合并——请求体没带的
    字段取此刻的值，不会用旧值把先写的那次改掉的字段盖回去。"""
    fake = GatedGit()
    app = make_app(fake)
    async with new_client(app) as client:
        await create_project(client, PROJECT)
        created = await _create(client, {"name": "tok", "origin": ORIGIN, "secret": PLAIN})
        path = f"{SECRETS}/{created['id']}"
        gate = _park_after_read(monkeypatch, _service(app), "get_secret")
        first = asyncio.create_task(client.put(path, json={"username": "git"}))
        await gate.parked()

        other = asyncio.create_task(client.put(path, json={"description": "核心库"}))
        assert await _blocked(other), "后到的编辑越过了先到的：读与合并不在互斥区内"
        gate.release()

        landed, later = await _settled(first), await _settled(other)
        assert (landed.status_code, later.status_code) == (200, 200), (landed.text, later.text)
        row = await _row(client, created["id"])
        assert (row["username"], row["description"], row["decryptable"]) == ("git", "核心库", True)
