"""删除项目与并发的创建请求（密钥 / 仓库 / 版本）之间的竞态（MR !41 审查问题 3）。

创建类请求在路由上查过一次项目之后要经过若干次 ``await``（仓库 / 版本停在出站解析里，PG 模式下每次存储调用都
进工作线程）才写库。这段时间里项目可能已被 ``DELETE /api/v1/projects/{id}`` 删掉：三张表清过了、identity 里的
项目没了，创建请求醒来照样 ``insert_*``，留下 ``tenant_id + project_id`` 指向已删项目的行；项目 id 就是用户给的
key，同名重建后这些行原样出现。

这里用闸门把交错顺序钉死（不靠 sleep 猜时序）：

- ``GatedGit``：假 Git 服务端按仓库名设闸，请求停在出站解析里（专用执行器的工作线程）。
- ``IoGate``：服务层 ``_io`` 的闸门，指定的存储调用第一次进来时停住（只挂起协程，不占事件循环）。

全部内存模式、不联网；PG 模式下真实线程的交错见 ``tests/test_project_config_app_pg.py``。
带 ``anchors`` 的 ``PUT``（编辑版本）与创建同样登记、同样复查（文件末尾两条）；删除项目的原子性与降级状态见
``tests/test_project_config_delete_steps.py``，数量上限与「版本落库 ↔ 解除关联」见 ``tests/test_project_config_write_race.py``。
"""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from wharttest_contracts import ServiceError
from wharttest_services.git_refs import OutboundPolicy
from wharttest_services.project_config import CoreProjectConfigService
from wharttest_services.project_config.service_base import _Lifecycle
from wharttest_services.project_config.store import StoreUnavailable

from tests.test_project_config_contracts import (
    ORIGIN,
    FakeGit,
    create_project,
    fixed_now,
    make_app,
    new_client,
    repo_url,
)

PROJECT = "race"
OTHER = "race-other"
BASE = f"/api/v1/projects/{PROJECT}"
TABLES = ("secrets", "secret_kvs", "repos", "versions")
SEGMENTS = ("secrets", "repos", "versions")  # 有列表接口的三个路径段（两类密文共用 /secrets）
EMPTY = dict.fromkeys(TABLES, 0)
PLAIN = "plain-token-value"
T, P = "t-1", "p-1"
ACTOR = ("u-admin", "段先生")


# ---- 闸门 ----


class Gate:
    """工作线程里的闸门：``arrived`` 置位表示请求已停在闸口，``release`` 放行（之后不再拦）。"""

    def __init__(self) -> None:
        self.arrived = threading.Event()
        self._go = threading.Event()

    def hold(self) -> None:
        self.arrived.set()
        assert self._go.wait(15), "闸门 15 秒内没有放行"

    def release(self) -> None:
        self._go.set()

    async def parked(self) -> None:
        """等到请求停在闸口：在别的线程里等，不占事件循环。"""
        assert await asyncio.to_thread(self.arrived.wait, 15), "请求没有停在闸口"


class GatedGit(FakeGit):
    """假 Git 服务端 + 按仓库名的闸门：对该仓库的请求停在出站解析里，直到放行。"""

    def __init__(self) -> None:
        super().__init__()
        self.gates: dict[str, Gate] = {}

    def gate(self, name: str) -> Gate:
        self.stub(name)
        gate = Gate()
        self.gates[name] = gate
        return gate

    def __call__(self, request: httpx.Request) -> httpx.Response:
        name = next((part.removesuffix(".git") for part in request.url.path.split("/") if part.endswith(".git")), "")
        gate = self.gates.get(name)
        if gate is not None:
            gate.hold()
        return super().__call__(request)


class IoGate:
    """``service._io`` 的闸门：指定名字的调用第一次进来时停住，直到放行。

    内存模式下 ``_io`` 不挂起；PG 模式下它把调用交给工作线程。停的这一刻相当于「调用已交出去、尚未执行」。
    """

    def __init__(self) -> None:
        self.arrived = asyncio.Event()
        self._go = asyncio.Event()
        self._armed = True

    async def hold(self) -> None:
        if self._armed:
            self._armed = False
            self.arrived.set()
            await self._go.wait()

    def release(self) -> None:
        self._go.set()

    async def parked(self) -> None:
        await asyncio.wait_for(self.arrived.wait(), 15)


def _gate_io(monkeypatch: pytest.MonkeyPatch, service: Any, *names: str) -> IoGate:
    """给服务的 ``_io`` 装闸：``names`` 里的存储调用（按函数名）第一次进来时停住。"""
    gate = IoGate()
    original = service._io

    async def io(fn: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Any:
        if getattr(fn, "__name__", "") in names:
            await gate.hold()
        return await original(fn, *args, **kwargs)

    monkeypatch.setattr(service, "_io", io)
    return gate


# ---- 三种创建 ----


class Entity:
    """一种创建请求：路径段、请求体、它依赖的前置行，以及创建流程里「写之前」与「写」两处存储调用的名字。
    ``table`` 是它落的那张表（``list_<table>`` / ``core_project_<table>``）；两类密文共用 ``secrets`` 路径段但表不同。"""

    def __init__(
        self,
        segment: str,
        body: Callable[[dict[str, Any]], dict[str, Any]],
        needs: tuple[str, ...],
        pre: tuple[str, ...],
        insert: str,
        table: str | None = None,
    ) -> None:
        self.segment = segment
        self.body = body
        self.needs = needs  # "secret" / "repo"：先建好，请求体引用它们的 id
        self.pre = pre
        self.insert = insert
        self.table = table or segment

    async def prerequisites(self, client: Any) -> dict[str, Any]:
        ctx: dict[str, Any] = {}
        if "secret" in self.needs:
            secret = await client.post(f"{BASE}/secrets", json={"name": "tok", "origin": ORIGIN, "secret": PLAIN})
            assert secret.status_code == 201, secret.text
            ctx["secretId"] = secret.json()["id"]
        if "repo" in self.needs:
            repo = await client.post(f"{BASE}/repos", json={"url": repo_url("api")})
            assert repo.status_code == 201, repo.text
            ctx["repoId"] = repo.json()["id"]
        return ctx

    async def create(self, client: Any, ctx: dict[str, Any], *, fresh: bool = False) -> httpx.Response:
        """发一次创建请求；``fresh`` 时先补齐前置行（新项目上的对照用：旧密钥 / 仓库已随被删项目清掉）。"""
        if fresh:
            ctx = await self.prerequisites(client)
        return await client.post(f"{BASE}/{self.segment}", json=self.body(ctx))


SECRET = Entity(
    "secrets", lambda ctx: {"name": "tok", "origin": ORIGIN, "secret": PLAIN}, (), ("list_secrets",), "insert_secret"
)
# 键值对类密文：与令牌共用 /secrets 路径段，入口同样先读两张密文表（list_secrets 在前），落在 secret_kvs 表
KV = Entity(
    "secrets",
    lambda ctx: {"name": "kv", "kind": "kv", "items": [{"key": "password", "value": PLAIN}]},
    (),
    ("list_secrets",),
    "insert_secret_kv",
    table="secret_kvs",
)
REPO = Entity("repos", lambda ctx: {"url": repo_url("api")}, (), ("list_secrets", "list_repos"), "insert_repo")
# 带凭据的仓库：读表之后先判「密钥是否存在」，项目被删时这个 404 不该抢在项目前面
CREDENTIALED = Entity(
    "repos",
    lambda ctx: {"url": repo_url("api"), "secretId": ctx["secretId"]},
    ("secret",),
    ("list_secrets",),
    "insert_repo",
)
VERSION = Entity(
    "versions",
    lambda ctx: {"name": ctx.get("version", "v1"), "anchors": [{"repoId": ctx["repoId"], "ref": "main"}]},
    ("repo",),
    ("list_repos",),
    "insert_version",
)
ENTITIES = {"secret": SECRET, "kv": KV, "repo": REPO, "repo+secret": CREDENTIALED, "version": VERSION}
# 停泊点：没有出站的创建（两类密文）停不进出站解析
PARKS = {
    "secret": ("before-write", "in-write"),
    "kv": ("before-write", "in-write"),
    "repo": ("outbound", "before-write", "in-write"),
    "repo+secret": ("before-write", "in-write"),
    "version": ("outbound", "before-write", "in-write"),
}
BEFORE_WRITE = [(name, park) for name, parks in PARKS.items() for park in parks if park != "in-write"]


def _service(app: Any) -> Any:
    return app.state.runtime.core.project_config


def _rows(app: Any, project_id: str = PROJECT) -> dict[str, int]:
    """四张表里这个项目的行数（直接读 store：项目已删时接口只会回 404）。"""
    identity = app.state.runtime.core.identity
    store = _service(app)._store
    return {name: len(getattr(store, f"list_{name}")(identity.current_tenant_id, project_id)) for name in TABLES}


def _exists(app: Any, project_id: str = PROJECT) -> bool:
    try:
        app.state.runtime.core.identity.get_project(project_id)
    except ServiceError as exc:
        assert (exc.code, exc.http_status) == ("project_not_found", 404)
        return False
    return True


async def _prepare(client: Any, fake: GatedGit, spec: Entity) -> dict[str, Any]:
    """建项目与请求体依赖的前置行（都在装闸之前建好，不会停在闸口）。"""
    await create_project(client, PROJECT)
    fake.stub("api")
    return await spec.prerequisites(client)


async def _parked_create(
    monkeypatch: pytest.MonkeyPatch,
    app: Any,
    client: Any,
    fake: GatedGit,
    spec: Entity,
    park: str,
    ctx: dict[str, Any],
) -> tuple[asyncio.Task[httpx.Response], Gate | IoGate]:
    """发出一个创建请求并把它停在 ``park`` 处：``outbound`` = 出站解析里；``before-write`` = 写库之前；
    ``in-write`` = 写库调用已交出去、尚未执行。返回 ``(请求任务, 闸门)``。"""
    if park == "outbound":
        gate: Gate | IoGate = fake.gate("api")
    else:
        gate = _gate_io(monkeypatch, _service(app), *(spec.pre if park == "before-write" else (spec.insert,)))
    task = asyncio.create_task(client.post(f"{BASE}/{spec.segment}", json=spec.body(ctx)))
    await gate.parked()
    return task, gate


async def _settled(task: asyncio.Task[httpx.Response]) -> httpx.Response:
    return await asyncio.wait_for(task, 15)


async def _finishes_within(task: asyncio.Task[Any], seconds: float = 0.3) -> bool:
    """``seconds`` 内任务是否结束（只用来断言「没结束」：被挡住的任务不会自己醒）。"""
    done, _pending = await asyncio.wait({task}, timeout=seconds)
    return task in done


def _assert_gone(resp: httpx.Response) -> None:
    assert resp.status_code == 404, resp.text
    assert resp.json()["code"] == "project_not_found"


# ======================================================================
# 创建停在写库之前，项目先被删掉：创建必须撤回（404），不留孤儿行
# ======================================================================


@pytest.mark.parametrize("recreate", [False, True], ids=["deleted", "recreated"])
@pytest.mark.parametrize(("entity", "park"), BEFORE_WRITE, ids=[f"{a}-{b}" for a, b in BEFORE_WRITE])
async def test_create_parked_before_its_write_is_dropped_once_the_project_is_deleted(
    monkeypatch: pytest.MonkeyPatch, entity: str, park: str, recreate: bool
) -> None:
    fake = GatedGit()
    app = make_app(fake)
    async with new_client(app) as client:
        spec = ENTITIES[entity]
        ctx = await _prepare(client, fake, spec)
        task, gate = await _parked_create(monkeypatch, app, client, fake, spec, park, ctx)

        deleted = await client.delete(BASE)
        assert (deleted.status_code, deleted.json()) == (200, {"deleted": PROJECT, "name": PROJECT})
        if recreate:  # 同名重建：是另一个项目，不继承被删项目的任何配置
            await create_project(client, PROJECT)
        gate.release()

        _assert_gone(await _settled(task))
        assert _rows(app) == EMPTY, "创建留下了指向已删项目的孤儿行"
        assert _exists(app) is recreate
        if recreate:
            for name in SEGMENTS:
                listed = await client.get(f"{BASE}/{name}")
                assert (listed.status_code, listed.json()) == (200, {"items": [], "total": 0}), name
            # 新项目上的正常创建不受影响
            fresh = await spec.create(client, ctx, fresh=True)
            assert fresh.status_code == 201, fresh.text
            assert _rows(app)[spec.table] == 1


# ======================================================================
# 创建已经在写库里（持锁），删除随后到：创建先成功，删除再把它清掉——同样不留孤儿行
# ======================================================================


@pytest.mark.parametrize("entity", ENTITIES)
async def test_create_already_writing_finishes_first_and_the_delete_removes_its_row(
    monkeypatch: pytest.MonkeyPatch, entity: str
) -> None:
    fake = GatedGit()
    app = make_app(fake)
    async with new_client(app) as client:
        spec = ENTITIES[entity]
        ctx = await _prepare(client, fake, spec)
        task, gate = await _parked_create(monkeypatch, app, client, fake, spec, "in-write", ctx)

        deleting = asyncio.create_task(client.delete(BASE))
        assert not await _finishes_within(deleting), "删除在创建写库期间就越过了清表"
        gate.release()

        created = await _settled(task)
        assert created.status_code == 201, created.text
        assert (await _settled(deleting)).status_code == 200
        assert _rows(app) == EMPTY and not _exists(app)


# ======================================================================
# 删除已经进了清表（持锁），创建随后到：创建等到删除结束后得到 404，一行不写
# ======================================================================


@pytest.mark.parametrize("entity", ENTITIES)
async def test_create_arriving_while_the_delete_is_purging_waits_then_gets_404(
    monkeypatch: pytest.MonkeyPatch, entity: str
) -> None:
    fake = GatedGit()
    app = make_app(fake)
    async with new_client(app) as client:
        spec = ENTITIES[entity]
        ctx = await _prepare(client, fake, spec)
        purge = _gate_io(monkeypatch, _service(app), "purge_project")
        deleting = asyncio.create_task(client.delete(BASE))
        await purge.parked()

        task = asyncio.create_task(client.post(f"{BASE}/{spec.segment}", json=spec.body(ctx)))
        assert not await _finishes_within(task), "创建抢在清表之前写库，随后会被留下"
        purge.release()

        assert (await _settled(deleting)).status_code == 200
        _assert_gone(await _settled(task))
        assert _rows(app) == EMPTY and not _exists(app)


# ======================================================================
# 不该受影响的：清表失败的删除（项目保持不变）、别的项目的删除
# ======================================================================


@pytest.mark.parametrize("entity", ENTITIES)
async def test_failed_delete_leaves_a_parked_create_unharmed(monkeypatch: pytest.MonkeyPatch, entity: str) -> None:
    fake = GatedGit()
    app = make_app(fake)
    async with new_client(app) as client:
        spec = ENTITIES[entity]
        ctx = await _prepare(client, fake, spec)
        task, gate = await _parked_create(monkeypatch, app, client, fake, spec, PARKS[entity][0], ctx)

        monkeypatch.setattr(_service(app)._store, "purge_project", _down)
        failed = await client.delete(BASE)
        assert (failed.status_code, failed.json()["code"]) == (503, "project_config_unavailable")
        assert _exists(app)
        gate.release()

        created = await _settled(task)
        assert created.status_code == 201, created.text
        assert _rows(app)[spec.table] == 1 and _exists(app)


def _down(*_args: Any, **_kwargs: Any) -> None:
    raise StoreUnavailable("down")


async def test_deleting_another_project_does_not_touch_a_parked_create(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = GatedGit()
    app = make_app(fake)
    async with new_client(app) as client:
        ctx = await _prepare(client, fake, REPO)
        await create_project(client, OTHER)
        assert (
            await client.post(
                f"/api/v1/projects/{OTHER}/secrets", json={"name": "k", "origin": ORIGIN, "secret": PLAIN}
            )
        ).status_code == 201
        task, gate = await _parked_create(monkeypatch, app, client, fake, REPO, "outbound", ctx)

        assert (await client.delete(f"/api/v1/projects/{OTHER}")).status_code == 200
        gate.release()

        created = await _settled(task)
        assert created.status_code == 201, created.text
        assert _rows(app) == {"secrets": 0, "secret_kvs": 0, "repos": 1, "versions": 0} and _exists(app)
        assert _rows(app, OTHER) == EMPTY


# ======================================================================
# 写库前的复查与路由入口同一判定：停在出站解析里时项目被归档 → 400，一行不写
# ======================================================================


@pytest.mark.parametrize("entity", ["repo", "version"])
async def test_create_parked_across_an_archive_is_rejected_like_any_other_write(
    monkeypatch: pytest.MonkeyPatch, entity: str
) -> None:
    fake = GatedGit()
    app = make_app(fake)
    async with new_client(app) as client:
        spec = ENTITIES[entity]
        ctx = await _prepare(client, fake, spec)
        task, gate = await _parked_create(monkeypatch, app, client, fake, spec, "outbound", ctx)

        assert (await client.post(f"{BASE}/archive")).status_code == 200
        gate.release()

        resp = await _settled(task)
        assert (resp.status_code, resp.json()["code"]) == (400, "project_archived"), resp.text
        assert _rows(app)[spec.table] == 0 and _exists(app)


# ======================================================================
# 带锚点的 PUT（编辑版本）同样登记、同样在互斥区内复查：项目被删 / 被归档时与创建同一判定
# ======================================================================


async def _version_to_edit(client: Any, fake: GatedGit) -> dict[str, Any]:
    """项目 + 仓库 ``api`` + 锚定它的进行中版本 ``v1``；返回版本 item。"""
    await create_project(client, PROJECT)
    fake.stub("api")
    repo = await client.post(f"{BASE}/repos", json={"url": repo_url("api")})
    version = await client.post(
        f"{BASE}/versions", json={"name": "v1", "anchors": [{"repoId": repo.json()["id"], "ref": "main"}]}
    )
    assert version.status_code == 201, version.text
    return version.json()


def _edit_body(version: dict[str, Any]) -> dict[str, Any]:
    return {"note": "edited", "anchors": [{"repoId": version["anchors"][0]["repoId"], "ref": "main"}]}


async def _parked_edit(client: Any, fake: GatedGit, version: dict[str, Any]) -> tuple[asyncio.Task[Any], Gate]:
    """把「带 anchors 的 PUT」停在出站解析里；返回 ``(请求任务, 闸门)``。"""
    gate = fake.gate("api")
    task = asyncio.create_task(client.put(f"{BASE}/versions/{version['id']}", json=_edit_body(version)))
    await gate.parked()
    return task, gate


async def test_edit_parked_across_the_project_delete_is_dropped_like_a_create() -> None:
    fake = GatedGit()
    app = make_app(fake)
    async with new_client(app) as client:
        version = await _version_to_edit(client, fake)
        task, gate = await _parked_edit(client, fake, version)

        assert (await client.delete(BASE)).status_code == 200
        await create_project(client, PROJECT)  # 同名重建：是另一个项目
        gate.release()

        _assert_gone(await _settled(task))
        assert _rows(app) == EMPTY
        assert (await client.get(f"{BASE}/versions")).json() == {"items": [], "total": 0}


async def test_edit_parked_across_an_archive_is_rejected_like_any_other_write() -> None:
    fake = GatedGit()
    app = make_app(fake)
    async with new_client(app) as client:
        version = await _version_to_edit(client, fake)
        task, gate = await _parked_edit(client, fake, version)

        assert (await client.post(f"{BASE}/archive")).status_code == 200
        gate.release()

        resp = await _settled(task)
        assert (resp.status_code, resp.json()["code"]) == (400, "project_archived"), resp.text
        current = (await client.get(f"{BASE}/versions")).json()["items"][0]
        assert (current["note"], len(current["anchors"])) == ("", 1), "被拒的编辑一行不改"


# ======================================================================
# 服务层（不经过路由）：登记之后项目被删，创建同样作废
# ======================================================================


class _MemoryPersistence:
    """显式内存模式的持久化管理器替身（``bind_persistence`` 只读它的 ``dsn`` / ``memory_only``）。"""

    dsn = None
    memory_only = True


async def test_service_drops_a_parked_create_once_the_project_is_forgotten() -> None:
    fake = GatedGit()
    gate = fake.gate("api")
    service = CoreProjectConfigService(
        transport=httpx.MockTransport(fake), policy=OutboundPolicy(), now=fixed_now()
    )
    # 出站前复核要求主密钥可用：未绑定的 SecretBox 不再回落随机密钥（M2 守护修复），先绑定内存持久化管理器。
    service.bind_persistence(_MemoryPersistence())
    task = asyncio.create_task(service.create_repo(T, P, ACTOR, {"url": repo_url("api")}))
    await gate.parked()

    # 只清表、不带 forget（不是删除项目）：在途创建照常落库
    await service.purge_project(T, P)
    gate.release()
    assert (await asyncio.wait_for(task, 15))["name"] == "api"
    assert len(service._store.list_repos(T, P)) == 1

    gate = fake.gate("web")
    task = asyncio.create_task(service.create_repo(T, P, ACTOR, {"url": repo_url("web")}))
    await gate.parked()
    assert await service.purge_project(T, P, forget=lambda: "forgotten") == "forgotten"
    gate.release()
    with pytest.raises(ServiceError) as gone:
        await asyncio.wait_for(task, 15)
    assert (gone.value.code, gone.value.http_status) == ("project_not_found", 404)
    assert service._store.list_repos(T, P) == []


async def test_lifecycle_forgets_only_the_in_flight_creations_of_the_deleted_project() -> None:
    lifecycle = _Lifecycle()
    parked = lifecycle.begin(T, P)
    sibling = lifecycle.begin(T, "p-2")
    async with lifecycle.exclusive():
        lifecycle.forget(T, P)

    with pytest.raises(ServiceError) as gone:
        lifecycle.check(parked)
    assert (gone.value.code, gone.value.http_status) == ("project_not_found", 404)
    lifecycle.check(sibling)  # 别的项目的在途创建不受影响
    newcomer = lifecycle.begin(T, P)  # 删除之后登记的属于新项目
    lifecycle.check(newcomer)
    for pending in (parked, sibling, newcomer):
        lifecycle.end(pending)
    assert lifecycle._pending == {}
    lifecycle.end(parked)  # 重复注销无害
    assert lifecycle._pending == {}

    # reset（reset_to_clean_state）清空登记表：在途请求退出时注销无事可做
    stranded = lifecycle.begin(T, P)
    lifecycle.reset()
    lifecycle.end(stranded)
    lifecycle.check(lifecycle.begin(T, P))  # 清空之后重新登记的不再带着作废标记
    lifecycle.reset()
