"""版本差异说明（``GET|POST /versions/{id}/changeset/doc``）：状态判定、按周段缓存的多步生成、在途生成去重、过期判定、
错误码、权限与操作日志留痕、清理（docs/PROJECT-CONFIG.md §13）。纯函数的用例在 ``test_project_change_doc_plan.py``，
一次性调用本身在 ``test_chat_one_shot.py``。

全部不联网：取数走注入的假 fetcher，模型调用走注入的假 ``OneShotGenerator``（按提示词的形状应答、记下每次调用）。
创建时间逐次前进（``ticking_now``）。只有 PG 往返连一次性库。
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from wharttest_contracts import OneShotInput, OneShotOutput, RuntimeEvent, ServiceError, TurnInput
from wharttest_server import AsgiTestClient, create_app
from wharttest_server.runtime import PlatformRuntime
from wharttest_services import git_refs
from wharttest_services.git_refs import (
    Commit,
    FileChange,
    GitRemoteError,
    OutboundPolicy,
    RangeChanges,
)
from wharttest_services.persistence import CORE_SCHEMA_DDL
from wharttest_services.pg_driver import PostgresWireConnection
from wharttest_services.project_config import CoreProjectConfigService
from wharttest_services.project_config import change_doc_plan as plan
from wharttest_services.project_config.service_change_docs import MODEL_CONCURRENCY
from wharttest_services.project_config.store import MemoryConfigStore

from tests.test_project_changesets import (
    HAVE,
    WANT,
    FakeFetcher,
    _changes,
    _first,
    _frozen_base_pair,
    _ladder,
    _pair,
)
from tests.test_project_config_app_pg import KEY, _assert_no_open_sessions, _rows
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
    sha,
    ticking_now,
)
from tests.test_project_config_delete_race import _gate_io, _service
from tests.test_project_versions import (
    BASE,
    PROJECT,
    REPOS,
    VERSIONS,
    _post,
    _repo,
    _version,
    setup,
)

W48 = 1_795_435_200  # 2026-11-23（周一）12:00 UTC
W49 = 1_796_040_000  # 2026-11-30（周一）12:00 UTC
W50 = 1_796_644_800  # 2026-12-07（周一）12:00 UTC
DAY = 86_400
README = FileChange("README.md", "modified")
DOC_ACTION_GET = "GET /api/v1/projects/{project_id}/versions/{version_id}/changeset/doc"
DOC_ACTION_POST = "POST /api/v1/projects/{project_id}/versions/{version_id}/changeset/doc"
MODEL = {
    "id": "chat-main",
    "name": "Claude Sonnet 4.5",
    "modelId": "claude-sonnet-4-5",
    "baseUrl": "https://api.example.com/v1",
    "apiKey": "sk-chat",
}
_WEEK = re.compile(r"^周：(\S+?)(?:（|$)", re.MULTILINE)
_SHORT_SHA = re.compile(r"^\s*- ([0-9a-f]{7}) \|", re.MULTILINE)


def _commit(number: int, at: int, *, author: str = "Ada", email: str = "ada@example.com") -> Commit:
    """一条提交：40 位的提交号，前 7 位（短 SHA）各不相同；父提交都在范围之外（每个提交自成一步）。"""
    return Commit(
        f"{number:07x}" + "0" * 33,
        (HAVE,),
        author,
        email,
        at,
        0,
        author,
        email,
        at,
        0,
        f"feat({number}) 第 {number} 项改动",
    )


def _commits(week_start: int, *, author: str = "Ada", email: str = "ada@example.com") -> tuple[Commit, ...]:
    return (_commit(2, week_start + 60, author=author, email=email), _commit(1, week_start, author=author, email=email))


def _multi_week_fetcher() -> FakeFetcher:
    """api 一个仓库三个版本（v1 在 HAVE、v2 在 WANT、v3 在 sha("3")）：v1 → v2 有 W48 / W49 两周的提交，
    v2 → v3 有 W50 一周，v1 → v3 三周都有。"""
    fetcher = FakeFetcher()
    fetcher.stub(HAVE, WANT, _changes((_commit(4, W49 + 60), _commit(3, W49), *_commits(W48))))
    fetcher.stub(WANT, sha("3"), _changes((_commit(5, W50),)))
    fetcher.stub(HAVE, sha("3"), _changes((_commit(5, W50), _commit(4, W49 + 60), _commit(3, W49), *_commits(W48))))
    return fetcher


class FakeGenerator:
    """假的 ``OneShotGenerator``：按提示词的形状应答——周段摘要回 JSON（取提示词里最前面的短 SHA 当依据），汇总回
    Markdown。记下每次调用与并发峰值。"""

    def __init__(
        self,
        *,
        model_id: str = "gpt-x",
        model_name: str = "GPT X",
        key_error: ServiceError | None = None,
        call_error: ServiceError | None = None,
        bad_weeks: frozenset[str] = frozenset(),
        gated: bool = False,
        digest_lines: int = 1,
        truncate_weeks: frozenset[str] = frozenset(),
    ) -> None:
        self.model_id, self.model_name = model_id, model_name
        self.requests: list[OneShotInput] = []
        self.active = 0
        self.peak = 0
        self.doc_reply = "## 概览\n这次改动不大。\n\n## 功能点变动\n### 缺陷修复\n- **修复登录超时**（api）— 缩短超时。"
        self.key_error = key_error  # ``model_key()`` 抛的错
        self.call_error = call_error  # 每次调用都抛的错
        self.bad_weeks = bad_weeks  # 这些周的摘要两次都给不可解析的输出
        self.gated = gated  # 每次调用都停在闸口直到放行：把「生成在途」的窗口钉住
        self.digest_lines = digest_lines  # 周段摘要回几行（真实模型最多 24 行）
        self.truncate_weeks = truncate_weeks  # 这些周的摘要末尾多一行没写完的（模拟输出被截断）
        self.entered = asyncio.Event()  # 有调用进来了
        self.release = asyncio.Event()  # 放行

    @property
    def digests(self) -> list[OneShotInput]:
        return [request for request in self.requests if request.system_prompt == plan.DIGEST_SYSTEM]

    @property
    def reduces(self) -> list[OneShotInput]:
        return [request for request in self.requests if request.system_prompt != plan.DIGEST_SYSTEM]

    def digest_weeks(self) -> list[str]:
        return [_WEEK.search(request.prompt).group(1) for request in self.digests]

    def model_key(self) -> str:
        if self.key_error is not None:
            raise self.key_error
        return self.model_id

    async def __call__(self, request: OneShotInput) -> OneShotOutput:
        self.requests.append(request)
        self.active += 1
        self.peak = max(self.peak, self.active)
        try:
            await asyncio.sleep(0)  # 让并行的调用真的交叠
            if self.gated:
                self.entered.set()
                await self.release.wait()
            if self.call_error is not None:
                raise self.call_error
            if request.system_prompt == plan.DIGEST_SYSTEM:
                week = _WEEK.search(request.prompt).group(1)
                shas = _SHORT_SHA.findall(request.prompt)
                if self.digest_lines > 1:  # 真实规模：一个周段很多提交，模型按上限取最重要的一批
                    take = min(self.digest_lines, len(shas))
                    good = "\n".join(f"- fixed | {week} 的修复 {index} | {shas[index]}" for index in range(take))
                elif shas:
                    good = f"- fixed | {week} 的修复 | {', '.join(shas[:2])}"
                else:
                    good = "（无）"
                text = "抱歉，我不知道该怎么归纳这些提交。" if week in self.bad_weeks else good
                if week in self.truncate_weeks and shas:
                    text += f"\n- fixed | 截断的末行 | {shas[0][:4]}"  # 没写完的一行：解析得到前面的条目，但摘要不完整
            else:
                text = self.doc_reply
            return OneShotOutput(
                text=text, model_id=self.model_id, model_name=self.model_name, input_tokens=100, output_tokens=40
            )
        finally:
            self.active -= 1


class _PicklableOneShotFactory:
    """可 pickle 的 one_shot_generator 工厂替身（PG 往返夹具专用）。

    生产出口是 CoreChatService 的绑定方法，可随实例 pickle；夹具若注入 lambda，L1 快照采集
    对 vars(chat) pickle 会抛 AttributeError，被 WHTEST-1002 的落盘降级吞掉，重启用例
    因此丢数据。模块级类 + 可 pickle 的 FakeGenerator 保证快照真正落盘。
    """

    def __init__(self, generator: FakeGenerator) -> None:
        self.generator = generator

    def __call__(self, **kwargs: Any) -> FakeGenerator:
        return self.generator

def _inject(app: Any, monkeypatch: pytest.MonkeyPatch, generator: FakeGenerator) -> list[dict[str, Any]]:
    """路由用 ``rt.core.chat.one_shot_generator`` 造出口：换成返回假出口，并记下路由传给工厂的参数。"""
    wired: list[dict[str, Any]] = []

    def factory(**kwargs: Any) -> FakeGenerator:
        wired.append(kwargs)
        return generator

    monkeypatch.setattr(app.state.runtime.core.chat, "one_shot_generator", factory)
    return wired


def _doc_path(version_id: str) -> str:
    return f"{VERSIONS}/{version_id}/changeset/doc"


async def _get_doc(client: httpx.AsyncClient, version_id: str, base: str, lang: str = "zh") -> httpx.Response:
    return await client.get(_doc_path(version_id), params={"base": base, "lang": lang})


async def _post_doc(
    client: httpx.AsyncClient, version_id: str, base: str, *, lang: str = "zh", regenerate: bool = False
) -> httpx.Response:
    return await client.post(_doc_path(version_id), json={"base": base, "lang": lang, "regenerate": regenerate})


async def _generate(client: httpx.AsyncClient, version_id: str, base: str, **options: Any) -> dict[str, Any]:
    resp = await _post_doc(client, version_id, base, **options)
    assert resp.status_code == 200, resp.text
    return resp.json()


def _docs(app: Any) -> list[dict[str, Any]]:
    assert isinstance(_service(app)._store, MemoryConfigStore)
    return _service(app)._store.list_change_docs("t-1", PROJECT)


def _digests(app: Any) -> list[dict[str, Any]]:
    assert isinstance(_service(app)._store, MemoryConfigStore)
    return _service(app)._store.list_change_digests("t-1", PROJECT)


async def _logged(client: httpx.AsyncClient, path: str) -> dict[str, dict[str, Any]]:
    """这条差异说明路径上的操作日志行：traceId → 行（用响应头里的 x-trace-id 对回每一次请求）。"""
    resp = await client.get("/api/v1/security/oplogs", params={"action": "/changeset/doc"})
    assert resp.status_code == 200, resp.text
    return {row["traceId"]: row for row in resp.json()["items"] if row["path"] == path}


def _detail(row: dict[str, Any]) -> dict[str, Any]:
    return json.loads(row["detail"])


# ----------------------------------------------------------------------
# 流程：状态、生成、幂等、周段缓存
# ----------------------------------------------------------------------


async def test_doc_is_none_until_generated_then_ready_and_generation_is_idempotent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fetcher = FakeFetcher(_changes(_commits(W48)))
    fake = FakeGit()
    async with setup(fake, fetcher=fetcher, now=ticking_now()) as (client, app):
        _api, one, two, _three = await _ladder(client, fake)
        generator = FakeGenerator()
        wired = _inject(app, monkeypatch, generator)

        assert (await _get_doc(client, two["id"], one["id"])).json() == {"status": "none", "doc": None}
        assert (await client.get(_doc_path(two["id"]), params={"base": one["id"]})).json() == {
            "status": "none",
            "doc": None,
        }  # lang 缺省是 zh
        assert generator.requests == []  # GET 不调模型

        first = await _generate(client, two["id"], one["id"])
        doc = first["doc"]

        assert first["status"] == "ready"
        assert set(doc) == {"content", "lang", "model", "generatedAt", "generatedByName", "basis"}
        assert doc["content"] == generator.doc_reply
        assert (doc["lang"], doc["model"], doc["generatedByName"]) == ("zh", "GPT X", "管理员")
        assert doc["generatedAt"].startswith("2026-11-26T10:00:00")
        assert doc["basis"] == {"commits": 2, "files": 1, "chunks": 1, "truncated": False, "repos": 1}
        # 只有一段：不归纳，也不读不写周段缓存，只调一次汇总；步标题直接进了提示词
        (request,) = generator.requests
        assert generator.digests == [] and request.system_prompt == plan.doc_system("zh")
        assert "## 提交标题（新到旧）" in request.prompt
        assert "- 0000002 feat(2) 第 2 项改动" in request.prompt
        assert "- 0000001 feat(1) 第 1 项改动" in request.prompt

        # 已有未过期的文档：再生成一次直接返回，不调模型
        again = await _post_doc(client, two["id"], one["id"])
        assert again.status_code == 200 and again.json() == first
        assert len(generator.requests) == 1
        assert (await _get_doc(client, two["id"], one["id"])).json() == first

        (row,) = _docs(app)
        assert (row["id"][:4], row["base_version_id"], row["version_id"], row["lang"]) == (
            "doc-",
            one["id"],
            two["id"],
            "zh",
        )
        assert (row["model_id"], row["model_name"], row["extra_json"]) == ("gpt-x", "GPT X", "{}")
        assert (row["generated_by"], row["generated_by_name"]) == ("u-admin", "管理员")
        assert json.loads(row["basis_json"]) == doc["basis"]
        assert json.loads(row["tokens_json"]) == {"input": 100, "output": 40}
        assert len(row["fingerprint"]) == 64 and row["content"] == doc["content"]
        assert _digests(app) == []
        assert _service(app)._doc_inflight == {}  # 在途登记在生成结束后清掉，不留
        # 路由把运行时 / 网关 / 项目的模型策略 / 作用域交给出口的工厂（POST 才造；两次 POST 各造一次）
        runtime = app.state.runtime
        assert len(wired) == 2
        assert wired[0] == {
            "runner": runtime.agent_runner,
            "ai_gateway": runtime.core.ai_gateway,
            "project_policy": runtime.core.identity.get_project_policy(PROJECT),
            "tenant_id": "t-1",
            "project_id": PROJECT,
            "project_models": [],
        }


async def test_a_reused_auto_record_still_yields_a_fingerprint(monkeypatch: pytest.MonkeyPatch) -> None:
    """相邻版本、引用没变：对比详情复用「自动上一版」的记录（不取数、不写对记录）——指纹取那条记录的。"""
    fake = FakeGit()
    async with setup(fake, fetcher=FakeFetcher(), now=ticking_now()) as (client, app):
        _api, one, two, _three = await _ladder(client, fake)
        generator = FakeGenerator()
        _inject(app, monkeypatch, generator)
        advance = await client.get(f"{VERSIONS}/{two['id']}/changeset")
        assert advance.status_code == 200

        generated = await _generate(client, two["id"], one["id"])

        assert generated["status"] == "ready" and len(_docs(app)[0]["fingerprint"]) == 64
        assert _service(app)._store.list_changeset_pairs("t-1", PROJECT) == []  # 没有写对记录
        assert (await _get_doc(client, two["id"], one["id"])).json() == generated


async def test_only_missing_weekly_digests_are_generated_and_the_cache_is_shared_across_pairs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fetcher = _multi_week_fetcher()
    fake = FakeGit()
    async with setup(fake, fetcher=fetcher, now=ticking_now()) as (client, app):
        _api, one, two, three = await _ladder(client, fake)
        generator = FakeGenerator()
        _inject(app, monkeypatch, generator)

        # v1 → v2：W48 + W49 两周都要归纳，再汇总一次
        generated = await _generate(client, two["id"], one["id"])
        assert sorted(generator.digest_weeks()) == ["2026-W48", "2026-W49"]
        assert len(generator.reduces) == 1 and len(_digests(app)) == 2
        assert generated["doc"]["basis"] == {"commits": 4, "files": 1, "chunks": 2, "truncated": False, "repos": 1}

        # 换一对版本（v1 → v3）：只有新落入范围的 W50 要归纳，W48 / W49 命中缓存
        apart = await _generate(client, three["id"], one["id"])
        assert generator.digest_weeks()[2:] == ["2026-W50"] and len(generator.reduces) == 2
        assert apart["doc"]["basis"]["chunks"] == 3

        # 相邻的一对（v2 → v3）：W50 已在缓存里，一次归纳都不用
        adjacent = await _generate(client, three["id"], two["id"])
        assert len(generator.digests) == 3 and len(generator.reduces) == 3
        assert adjacent["doc"]["basis"] == {"commits": 1, "files": 1, "chunks": 1, "truncated": False, "repos": 1}

        rows = {(row["base_version_id"], row["version_id"]): row for row in _docs(app)}
        assert sorted(rows) == sorted([(one["id"], two["id"]), (one["id"], three["id"]), (two["id"], three["id"])])
        stored = {row["week"]: row for row in _digests(app)}
        assert sorted(stored) == ["2026-W48", "2026-W49", "2026-W50"]
        assert [(stored[week]["commits_count"], stored[week]["repo_url"]) for week in sorted(stored)] == [
            (2, repo_url("api")),
            (2, repo_url("api")),
            (1, repo_url("api")),
        ]
        assert json.loads(stored["2026-W48"]["digest_json"]) == {
            "points": [{"category": "fixed", "title": "2026-W48 的修复", "shas": ["0000002", "0000001"]}]
        }
        assert all(
            (row["model_id"], row["prompt_version"], row["extra_json"], row["id"][:4])
            == ("gpt-x", plan.PROMPT_VERSION, "{}", "dgt-")
            for row in stored.values()
        )
        # 汇总的提示词：三周的要点各一节
        prompt = generator.reduces[1].prompt
        assert "## 各周的要点" in prompt
        assert (
            "### api · 2026-W48（2026-11-23 ~ 2026-11-29）\n- [缺陷修复] **2026-W48 的修复**（0000002, 0000001）"
            in prompt
        )
        assert (
            "### api · 2026-W50（2026-12-07 ~ 2026-12-13）\n- [缺陷修复] **2026-W50 的修复**（0000005）" in prompt
        )



async def test_a_truncated_weekly_digest_is_used_but_not_cached(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """输出被截断的周段（行式解析能读出一部分）只给本次汇总用，不写缓存（WHTEST-721）：否则部分摘要会被之后的每对版本
    永久复用，调大模型的输出上限后 ``regenerate`` 也不再重归纳。"""
    fetcher = _multi_week_fetcher()
    fake = FakeGit()
    async with setup(fake, fetcher=fetcher, now=ticking_now()) as (client, app):
        _api, one, two, _three = await _ladder(client, fake)
        generator = FakeGenerator(truncate_weeks=frozenset({"2026-W48"}))
        _inject(app, monkeypatch, generator)

        generated = await _generate(client, two["id"], one["id"])
        assert generated["doc"]["lang"] == "zh" and len(generator.reduces) == 1
        # 被截断的 W48 不进缓存，完整的 W49 照常进
        assert [row["week"] for row in _digests(app)] == ["2026-W49"]
        assert sorted(generator.digest_weeks()) == ["2026-W48", "2026-W49"]

        # 重新生成：缓存里没有的 W48 重新归纳，W49 命中缓存
        await _generate(client, two["id"], one["id"], regenerate=True)
        assert generator.digest_weeks()[2:] == ["2026-W48"]

def _wide_week_fetcher(steps: int = 70, branches: int = 3) -> FakeFetcher:
    """真实规模的一段：280 个提交落在同一周——70 步、每步一个合并提交带进 3 条分支提交（步数 ≤ 120，不切段）；
    另在下一周放一个提交，让这份对比有两段（只有一段时不走归纳）。"""
    week = f"{0x100000 + steps:040x}"
    commits: list[Commit] = [
        Commit(week, (f"{0x100000 + steps - 1:040x}",), "Ada", "ada@example.com", W49, 0, "Ada", "ada@example.com", W49, 0, "week 49"),
    ]
    for index in range(steps):
        at = W48 + index * 600
        head = f"{0x100000 + index:040x}"
        tip_branch = f"{0x200000 + index * 10 + branches - 1:040x}"
        first_parent = f"{0x100000 + index - 1:040x}" if index else HAVE
        commits.append(
            Commit(head, (first_parent, tip_branch), "Ada", "ada@example.com", at, 0, "Ada", "ada@example.com", at, 0, f"merge {index}")
        )
        for offset in range(branches):
            branch_sha = f"{0x200000 + index * 10 + offset:040x}"
            parent = f"{0x200000 + index * 10 + offset - 1:040x}" if offset else HAVE
            commits.append(
                Commit(branch_sha, (parent,), "Ada", "ada@example.com", at - 10 * (branches - offset), 0, "Ada", "ada@example.com", at - 10 * (branches - offset), 0, f"branch {index}-{offset}")
            )
    fetcher = FakeFetcher()
    fetcher.stub(HAVE, WANT, _changes(tuple(commits)))
    return fetcher


async def test_a_real_scale_week_of_280_commits_digests_at_the_line_limit_and_is_cached(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """真实规模：一个周段 280 个提交（70 步，每步带进 3 条分支提交）→ 行式摘要按 24 条上限解析并进缓存，汇总照常生成。
    真实模型对这么大的段出 JSON 时每次都在中途截断（摘要缓存完全没生效），行式输出是那次真机测试后的口径。"""
    fetcher = _wide_week_fetcher()
    fake = FakeGit()
    async with setup(fake, fetcher=fetcher, now=ticking_now()) as (client, app):
        _api, one, two, _three = await _ladder(client, fake)
        generator = FakeGenerator(digest_lines=plan.DIGEST_POINTS)
        _inject(app, monkeypatch, generator)

        generated = await _generate(client, two["id"], one["id"])

        assert generated["status"] == "ready" and generated["doc"]["content"] == generator.doc_reply
        assert generated["doc"]["basis"] == {"commits": 281, "files": 1, "chunks": 2, "truncated": False, "repos": 1}
        (big,) = [request for request in generator.digests if len(_SHORT_SHA.findall(request.prompt)) == 280]
        assert generator.digest_weeks().count("2026-W48") == 1 and len(generator.reduces) == 1
        stored = {row["week"]: row for row in _digests(app)}
        points = json.loads(stored["2026-W48"]["digest_json"])["points"]
        assert len(points) == plan.DIGEST_POINTS == 24  # 提示词与解析都按 24 条上限
        assert all(point["category"] == "fixed" and len(point["shas"]) == 1 for point in points)
        assert [point["shas"][0] for point in points] == _SHORT_SHA.findall(big.prompt)[: plan.DIGEST_POINTS]
        assert stored["2026-W48"]["commits_count"] == 280


async def test_regenerate_reruns_only_the_summary(monkeypatch: pytest.MonkeyPatch) -> None:
    fetcher = _multi_week_fetcher()
    fake = FakeGit()
    async with setup(fake, fetcher=fetcher, now=ticking_now()) as (client, app):
        _api, one, _two, three = await _ladder(client, fake)
        generator = FakeGenerator()
        _inject(app, monkeypatch, generator)
        generated = await _generate(client, three["id"], one["id"])
        (row,) = _docs(app)

        regenerated = await _generate(client, three["id"], one["id"], regenerate=True)

        assert regenerated["status"] == "ready"
        assert regenerated["doc"]["content"] == generated["doc"]["content"]
        assert len(generator.digests) == 3 and len(generator.reduces) == 2  # 归纳没有重跑，只重跑了汇总
        (after,) = _docs(app)  # 同一对版本 × 语言还是一行：整行换掉、id 与指纹不变
        assert [after[key] for key in ("id", "fingerprint", "content")] == [
            row["id"],
            row["fingerprint"],
            row["content"],
        ]
        assert len(_digests(app)) == 3


# ----------------------------------------------------------------------
# 在途生成去重
# ----------------------------------------------------------------------


async def _ticks(times: int = 50) -> None:
    """让事件循环空转几圈：并发的请求各自走到停下的地方（内存模式下这条路径上没有真正的 IO 挂起）。"""
    for _ in range(times):
        await asyncio.sleep(0)


async def test_concurrent_generations_for_the_same_pair_share_one_run_and_one_document(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """同一对版本 × 语言：先到的在生成时，后到的（带 ``regenerate`` 也一样）等同一份结果，不再调一遍模型；
    另一种语言是另一个键，各生成各的。"""
    fetcher = FakeFetcher(_changes(_commits(W48)))
    fake = FakeGit()
    async with setup(fake, fetcher=fetcher, now=ticking_now()) as (client, app):
        _api, one, two, _three = await _ladder(client, fake)
        generator = FakeGenerator(gated=True)
        _inject(app, monkeypatch, generator)
        key = ("t-1", PROJECT, one["id"], two["id"], "zh")

        first = asyncio.create_task(_post_doc(client, two["id"], one["id"]))
        await asyncio.wait_for(generator.entered.wait(), 15)
        second = asyncio.create_task(_post_doc(client, two["id"], one["id"]))
        again = asyncio.create_task(_post_doc(client, two["id"], one["id"], regenerate=True))
        english = asyncio.create_task(_post_doc(client, two["id"], one["id"], lang="en"))
        await _ticks()
        pending = (first, second, again, english)

        assert set(_service(app)._doc_inflight) == {key, (*key[:-1], "en")}
        assert len(generator.requests) == 2  # zh 一次、en 一次：后到的两个 zh 请求在等，没有再调模型
        assert not any(task.done() for task in pending)

        generator.release.set()
        done = await asyncio.wait_for(asyncio.gather(*pending), 15)

        assert [resp.status_code for resp in done] == [200] * 4
        assert done[0].json() == done[1].json() == done[2].json()  # 同一份文档（连生成时间都一样）
        assert (done[0].json()["doc"]["lang"], done[3].json()["doc"]["lang"]) == ("zh", "en")
        assert len(generator.requests) == 2 and _service(app)._doc_inflight == {}
        assert sorted(row["lang"] for row in _docs(app)) == ["en", "zh"]


async def test_when_the_first_generation_fails_the_waiters_fail_with_the_same_code(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fetcher = FakeFetcher(_changes(_commits(W48)))
    fake = FakeGit()
    async with setup(fake, fetcher=fetcher, now=ticking_now()) as (client, app):
        _api, one, two, _three = await _ladder(client, fake)
        generator = FakeGenerator(
            gated=True,
            call_error=ServiceError("one_shot_failed", "一次性模型调用失败或没有返回内容", http_status=502),
        )
        _inject(app, monkeypatch, generator)

        first = asyncio.create_task(_post_doc(client, two["id"], one["id"]))
        await asyncio.wait_for(generator.entered.wait(), 15)
        second = asyncio.create_task(_post_doc(client, two["id"], one["id"]))
        await _ticks()
        assert len(generator.requests) == 1  # 后到的在等，没有自己再调一遍

        generator.release.set()
        done = await asyncio.wait_for(asyncio.gather(first, second), 15)

        assert [
            (resp.status_code, resp.json()["code"], resp.json()["message"]) for resp in done
        ] == [(502, "change_doc_failed", "差异说明生成失败，请重试")] * 2
        assert len(generator.requests) == 1 and _docs(app) == []
        assert _service(app)._doc_inflight == {}


async def test_a_waiter_that_gives_up_does_not_affect_the_first_generation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """后到的请求自己断了（被取消）：先到的生成不受影响，照样跑完、落库，不多调一次模型。"""
    fetcher = FakeFetcher(_changes(_commits(W48)))
    fake = FakeGit()
    async with setup(fake, fetcher=fetcher, now=ticking_now()) as (client, app):
        _api, one, two, _three = await _ladder(client, fake)
        generator = FakeGenerator(gated=True)
        _inject(app, monkeypatch, generator)
        key = ("t-1", PROJECT, one["id"], two["id"], "zh")

        first = asyncio.create_task(_post_doc(client, two["id"], one["id"]))
        await asyncio.wait_for(generator.entered.wait(), 15)
        async with new_client(app) as quitter:
            second = asyncio.create_task(_post_doc(quitter, two["id"], one["id"]))
            await _ticks()
            second.cancel()
            with pytest.raises(asyncio.CancelledError):
                await second

        await _ticks()
        assert set(_service(app)._doc_inflight) == {key}  # 在途登记还在：先到的没受影响
        assert len(generator.requests) == 1

        generator.release.set()
        resp = await asyncio.wait_for(first, 15)

        assert resp.status_code == 200 and resp.json()["status"] == "ready"
        assert len(generator.requests) == 1 and len(_docs(app)) == 1
        assert _service(app)._doc_inflight == {}


async def test_a_waiter_takes_over_when_the_first_request_is_cancelled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """先到的请求被取消、生成随它中断：后到的接手重新生成，不会跟着空等。"""
    fetcher = FakeFetcher(_changes(_commits(W48)))
    fake = FakeGit()
    async with setup(fake, fetcher=fetcher, now=ticking_now()) as (client, app):
        _api, one, two, _three = await _ladder(client, fake)
        generator = FakeGenerator(gated=True)
        _inject(app, monkeypatch, generator)
        key = ("t-1", PROJECT, one["id"], two["id"], "zh")

        async with new_client(app) as gone:
            first = asyncio.create_task(_post_doc(gone, two["id"], one["id"]))
            await asyncio.wait_for(generator.entered.wait(), 15)
            second = asyncio.create_task(_post_doc(client, two["id"], one["id"]))
            await _ticks()
            first.cancel()
            with pytest.raises(asyncio.CancelledError):
                await first

        await _ticks()
        assert set(_service(app)._doc_inflight) == {key}  # 换成了后到的登记的那一个
        assert len(generator.requests) == 2  # 后到的接手：又调了一次模型（停在同一个闸口）

        generator.release.set()
        resp = await asyncio.wait_for(second, 15)

        assert resp.status_code == 200 and resp.json()["status"] == "ready"
        assert len(_docs(app)) == 1 and _service(app)._doc_inflight == {}


async def test_a_waiter_whose_inputs_changed_meanwhile_generates_its_own(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """先到的在生成时这一对的输入变了（进行中版本又前移）：后到的等它结束后，按自己这次的输入再生成一份。"""
    fetcher = FakeFetcher(_changes(_commits(W48)))
    fake = FakeGit()
    fake.stub("api", branches={"main": HAVE})
    async with setup(fake, fetcher=fetcher, now=ticking_now()) as (client, app):
        api = await _repo(client, "api")
        one = await _version(client, "v1", [(api["id"], "main")])
        assert (await _post(client, one["id"], "lock")).status_code == 200
        fake.repos["api"].advance("main", WANT)
        two = await _version(client, "v2", [(api["id"], "main")])
        generator = FakeGenerator(gated=True)
        _inject(app, monkeypatch, generator)

        first = asyncio.create_task(_post_doc(client, two["id"], one["id"]))
        await asyncio.wait_for(generator.entered.wait(), 15)
        fake.repos["api"].advance("main", sha("3"))
        fetcher.stub(HAVE, sha("3"), _changes((_commit(3, W49), *_commits(W48))))
        assert (await _post(client, two["id"], "sync")).status_code == 200  # 目标版本前移
        second = asyncio.create_task(_post_doc(client, two["id"], one["id"]))
        await _ticks()
        assert len(generator.requests) == 1  # 后到的在等先到的

        generator.release.set()
        done = await asyncio.wait_for(asyncio.gather(first, second), 15)

        assert [resp.status_code for resp in done] == [200, 200]
        assert [resp.json()["doc"]["basis"]["commits"] for resp in done] == [2, 3]  # 各是各的输入
        assert len(generator.requests) == 4  # 先到的汇总一次；后到的按新输入归纳两周（W48 / W49）+ 汇总一次
        assert len(_docs(app)) == 1
        (row,) = _docs(app)
        assert json.loads(row["basis_json"])["commits"] == 3
        assert (await _get_doc(client, two["id"], one["id"])).json() == done[1].json()


async def test_stale_registrations_from_another_event_loop_are_dropped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """同一个应用进出多次会换事件循环：上一个循环留下的在途登记不会再有结果，不能让新请求去等它。"""
    fetcher = FakeFetcher(_changes(_commits(W48)))
    fake = FakeGit()
    async with setup(fake, fetcher=fetcher, now=ticking_now()) as (client, app):
        _api, one, two, _three = await _ladder(client, fake)
        generator = FakeGenerator()
        _inject(app, monkeypatch, generator)
        service = _service(app)
        stale = asyncio.get_running_loop().create_future()
        service._doc_inflight[("t-1", PROJECT, one["id"], two["id"], "zh")] = stale
        service._doc_loop = object()  # 上一个事件循环

        generated = await _generate(client, two["id"], one["id"])

        assert generated["status"] == "ready" and len(generator.requests) == 1
        assert stale.done() is False and service._doc_inflight == {}  # 旧登记被丢掉，没有去等它
        assert service._doc_loop is asyncio.get_running_loop()


# ----------------------------------------------------------------------
# 过期判定
# ----------------------------------------------------------------------


async def test_an_active_version_that_advances_makes_the_doc_stale_until_regenerated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """进行中版本又进了提交：文档标过期；重新生成时只有新落入的那一周要归纳 + 一次汇总。"""
    w49 = (_commit(3, W49),)
    fetcher = FakeFetcher(_changes((*w49, *_commits(W48))))
    fake = FakeGit()
    fake.stub("api", branches={"main": HAVE})
    async with setup(fake, fetcher=fetcher, now=ticking_now()) as (client, app):
        api = await _repo(client, "api")
        one = await _version(client, "v1", [(api["id"], "main")])
        assert (await _post(client, one["id"], "lock")).status_code == 200  # 起始版本锁定：它的 sha 不跟着同步走
        fake.repos["api"].advance("main", WANT)
        two = await _version(client, "v2", [(api["id"], "main")])
        generator = FakeGenerator()
        _inject(app, monkeypatch, generator)
        generated = await _generate(client, two["id"], one["id"])
        assert sorted(generator.digest_weeks()) == ["2026-W48", "2026-W49"]

        fake.repos["api"].advance("main", sha("3"))
        fetcher.stub(HAVE, sha("3"), _changes((_commit(4, W50), *w49, *_commits(W48))))
        assert (await _post(client, two["id"], "sync")).status_code == 200  # 进行中的目标版本跟着前移

        stale = (await _get_doc(client, two["id"], one["id"])).json()
        assert stale == {"status": "stale", "doc": generated["doc"]}  # 文档照带，只是标过期

        refreshed = await _generate(client, two["id"], one["id"])  # regenerate=False：过期了就重新生成
        assert refreshed["doc"]["basis"] == {"commits": 4, "files": 1, "chunks": 3, "truncated": False, "repos": 1}
        assert generator.digest_weeks()[2:] == ["2026-W50"] and len(generator.reduces) == 2
        assert (await _get_doc(client, two["id"], one["id"])).json() == refreshed
        assert len(_docs(app)) == 1


async def test_a_frozen_pair_never_goes_stale(monkeypatch: pytest.MonkeyPatch) -> None:
    """两个版本都已固化：第一层的记录不再重算（仓库改名也不重算），文档也就不会过期、不会重新生成。"""
    fetcher = FakeFetcher(_changes(_commits(W48)))
    fake = FakeGit()
    async with setup(fake, fetcher=fetcher, now=ticking_now()) as (client, app):
        api, one, two = await _frozen_base_pair(client, fake)
        generator = FakeGenerator()
        _inject(app, monkeypatch, generator)
        generated = await _generate(client, two["id"], one["id"])
        assert (await _post(client, two["id"], "lock")).status_code == 200

        renamed = await client.put(f"{REPOS}/{api['id']}", json={"name": "backend"})
        assert renamed.status_code == 200, renamed.text

        assert (await _get_doc(client, two["id"], one["id"])).json() == generated  # 不会过期
        assert (await _generate(client, two["id"], one["id"])) == generated  # 也不重新生成
        assert len(generator.requests) == 1 and len(_docs(app)) == 1


async def test_renaming_a_repository_makes_an_active_pair_stale_but_keeps_the_digests(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """仓库改名进了第一层的指纹：进行中的一对会重算 → 文档过期；周段摘要按仓库地址 + 提交寻址，原样复用。"""
    fetcher = _multi_week_fetcher()
    fake = FakeGit()
    async with setup(fake, fetcher=fetcher, now=ticking_now()) as (client, app):
        api, one, two, _three = await _ladder(client, fake)
        generator = FakeGenerator()
        _inject(app, monkeypatch, generator)
        generated = await _generate(client, two["id"], one["id"])

        assert (await client.put(f"{REPOS}/{api['id']}", json={"name": "backend"})).status_code == 200
        assert (await _get_doc(client, two["id"], one["id"])).json() == {"status": "stale", "doc": generated["doc"]}

        refreshed = await _generate(client, two["id"], one["id"])

        assert refreshed["status"] == "ready"
        assert len(generator.digests) == 2 and len(generator.reduces) == 2  # 只重跑了汇总
        assert "### backend · 2026-W48（2026-11-23 ~ 2026-11-29）" in generator.reduces[1].prompt
        assert len(_docs(app)) == 1 and len(_digests(app)) == 2


async def test_a_rolled_back_repository_walks_the_mainline_from_the_base_commit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """目标版本在该仓库上落后于起始版本（对比详情按反向范围取数）：提交清单是起始版本里有、目标版本里没有的，
    主线从起始版本的提交（这一对的 have）走——分支提交跟着合并它的那一步，不会因为提交时间更晚而自成一步。"""

    def _at(sha_: str, parents: tuple[str, ...], at: int, title: str) -> Commit:
        return Commit(sha_, parents, "Ada", "ada@example.com", at, 0, "Ada", "ada@example.com", at, 0, title)

    merge = _at(WANT, (HAVE, sha("3")), W48 + 60, "Merge branch 'x'")
    side = _at(sha("3"), (HAVE,), W48 + 7_200, "分支提交")  # 提交时间比合并它的那一步还晚
    fetcher = FakeFetcher()
    fake = FakeGit()
    fake.stub("api", branches={"main": WANT})
    fake.stub("web", branches={"main": sha("5")})
    async with setup(fake, fetcher=fetcher, now=ticking_now()) as (client, app):
        api, web = await _repo(client, "api"), await _repo(client, "web")
        one = await _version(client, "v1", [(api["id"], "main"), (web["id"], "main")])
        fake.repos["api"].advance("main", HAVE)  # api 的引用被回退
        fake.repos["web"].advance("main", sha("6"))
        two = await _version(client, "v2", [(api["id"], "main"), (web["id"], "main")])
        fetcher.stub(WANT, HAVE, git_refs.RangeReversedError())  # 起始 → 目标：反向范围
        # 调换后取到：这一对按「目标 → 起始」取，文件状态由第一层换算回「起始 → 目标」方向（added ↔ deleted）
        fetcher.stub(HAVE, WANT, _changes((merge, side), (FileChange("api.txt", "added"),)))
        fetcher.stub(sha("5"), sha("6"), _changes((_commit(9, W49),), (README,)))
        generator = FakeGenerator()
        _inject(app, monkeypatch, generator)

        generated = await _generate(client, two["id"], one["id"])

        assert generated["doc"]["basis"] == {"commits": 3, "files": 2, "chunks": 2, "truncated": False, "repos": 2}
        (api_prompt,) = [request.prompt for request in generator.digests if request.prompt.startswith("仓库：api")]
        assert api_prompt.splitlines()[3:] == [
            f"- {WANT[:7]} | 2026-11-23 12:01 | Merge branch 'x'",
            f"  - {sha('3')[:7]} | 2026-11-23 14:00 | 分支提交",  # 随上面的合并进入主线：缩进
        ]
        prompt = generator.reduces[0].prompt
        assert "回退：api 在目标版本里落后于起始版本" in prompt
        assert "- api.txt (deleted)" in prompt and "- README.md (modified)" in prompt


async def test_files_without_commits_still_get_a_document_without_any_digest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """取数只带回了文件变更：没有周段，不归纳，只汇总一次；截断标记原样进依据。"""
    fetcher = FakeFetcher(RangeChanges((), (README, FileChange("src/x.py", "added")), True))
    fake = FakeGit()
    async with setup(fake, fetcher=fetcher, now=ticking_now()) as (client, app):
        _api, two = await _pair(client, fake)
        one = await _first(client)
        generator = FakeGenerator()
        _inject(app, monkeypatch, generator)

        generated = await _generate(client, two["id"], one["id"])

        assert generated["doc"]["basis"] == {"commits": 0, "files": 2, "chunks": 0, "truncated": True, "repos": 1}
        assert generator.digests == [] and len(generator.reduces) == 1
        prompt = generator.reduces[0].prompt
        assert "注意：提交 / 文件清单被截断" in prompt
        assert "- README.md (modified)" in prompt and "- src/x.py (added)" in prompt
        assert "## 各周的要点" not in prompt and "## 提交标题" not in prompt
        assert _digests(app) == []


YEAR_ONE = -62_135_596_800  # 0001-01-01T00:00:00Z：datetime 的下界
END_OF_9999 = 253_402_300_799  # 9999-12-31T23:59:59Z：datetime 的上界


async def test_commits_whose_times_datetime_cannot_represent_still_get_a_document(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """WHTEST-713：版本对含公元 1 年前的提交（第一层允许 commitTime 低到 -8.64e12）且周段数 > 1 时，周段归纳阶段不再抛
    OverflowError（修之前是未捕获的 500）：排不出日期的提交归到 unknown 周、时间列显示 unknown，接口照常回 ready。
    一并钉住可用范围的两端（0001-01-01、9999-12-31）与超出上界的提交。"""
    commits = (
        _commit(1, YEAR_ONE - 1),  # 公元 1 年前
        _commit(2, YEAR_ONE),  # 0001-01-01 00:00
        _commit(3, W48),
        _commit(4, END_OF_9999),  # 9999 年的最后一周：伸到 datetime 之外
        _commit(5, END_OF_9999 + 1),  # 9999 年之后
    )
    fetcher = FakeFetcher(_changes(commits))
    fake = FakeGit()
    async with setup(fake, fetcher=fetcher, now=ticking_now()) as (client, app):
        _api, two = await _pair(client, fake)
        one = await _first(client)
        generator = FakeGenerator()
        _inject(app, monkeypatch, generator)

        resp = await _post_doc(client, two["id"], one["id"])

        assert resp.status_code == 200, resp.text
        assert resp.json()["status"] == "ready"
        assert resp.json()["doc"]["basis"] == {"commits": 5, "files": 1, "chunks": 4, "truncated": False, "repos": 1}
        assert sorted(generator.digest_weeks()) == ["0001-W01", "2026-W48", "9999-W52", "unknown"]
        assert len(generator.requests) == 5  # 周段摘要 ×4 + 汇总 ×1
        text = "\n".join(request.prompt for request in generator.digests)
        assert "- 0000001 | unknown | feat(1) 第 1 项改动" in text  # 公元 1 年前
        assert "- 0000005 | unknown | feat(5) 第 5 项改动" in text  # 超出 datetime 的上界
        assert "- 0000002 | 0001-01-01 00:00 | feat(2) 第 2 项改动" in text
        assert "- 0000004 | 9999-12-31 23:59 | feat(4) 第 4 项改动" in text
        assert "周：unknown\n提交（新到旧）：" in text and "周：9999-W52\n提交（新到旧）：" in text
        assert "### api · 9999-W52\n" in generator.reduces[0].prompt
        assert "### api · unknown\n" in generator.reduces[0].prompt


async def test_a_single_week_beyond_the_calendar_still_gets_a_document(monkeypatch: pytest.MonkeyPatch) -> None:
    """同类：只有一段、且这一周伸到 datetime 之外（9999 年的最后一周）——不走归纳，但步标题的小节要拼周标，同样不 500。"""
    commits = (_commit(1, END_OF_9999 - 3_600), _commit(2, END_OF_9999))
    fetcher = FakeFetcher(_changes(commits))
    fake = FakeGit()
    async with setup(fake, fetcher=fetcher, now=ticking_now()) as (client, app):
        _api, two = await _pair(client, fake)
        one = await _first(client)
        generator = FakeGenerator()
        _inject(app, monkeypatch, generator)

        resp = await _post_doc(client, two["id"], one["id"])

        assert resp.status_code == 200, resp.text
        assert resp.json()["doc"]["basis"] == {"commits": 2, "files": 1, "chunks": 1, "truncated": False, "repos": 1}
        assert generator.digests == [] and len(generator.reduces) == 1
        assert "## 提交标题（新到旧）\n\n### api · 9999-W52\n- 0000002 feat(2)" in generator.reduces[0].prompt


async def test_each_language_gets_its_own_document_from_the_same_digests(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """zh / en 各存一份；周段摘要沿用提交标题的语言，两种语言共用同一份缓存。"""
    fetcher = _multi_week_fetcher()
    fake = FakeGit()
    async with setup(fake, fetcher=fetcher, now=ticking_now()) as (client, app):
        _api, one, two, _three = await _ladder(client, fake)
        generator = FakeGenerator()
        _inject(app, monkeypatch, generator)

        chinese = await _generate(client, two["id"], one["id"])
        english = await _generate(client, two["id"], one["id"], lang="en")

        assert (chinese["doc"]["lang"], english["doc"]["lang"]) == ("zh", "en")
        assert sorted(generator.digest_weeks()) == ["2026-W48", "2026-W49"] and len(generator.digests) == 2
        assert [request.system_prompt for request in generator.reduces] == [
            plan.doc_system("zh"),
            plan.doc_system("en"),
        ]
        assert "起始版本：v1" in generator.reduces[0].prompt
        assert "Base version: v1" in generator.reduces[1].prompt
        assert (await _get_doc(client, two["id"], one["id"])).json() == chinese
        assert (await _get_doc(client, two["id"], one["id"], lang="en")).json() == english
        assert sorted(row["lang"] for row in _docs(app)) == ["en", "zh"]


async def test_unavailable_and_empty_pairs_carry_no_document(monkeypatch: pytest.MonkeyPatch) -> None:
    """变更集没取到（unavailable）与没有任何变更（empty）都不出文档；后者在 POST 是 400 ``change_doc_empty``。"""
    fake = FakeGit()
    fake.stub("api", branches={"main": HAVE})
    fetcher = FakeFetcher(GitRemoteError("remote_unreachable"))
    async with setup(fake, fetcher=fetcher, now=ticking_now()) as (client, app):
        generator = FakeGenerator()
        _inject(app, monkeypatch, generator)
        api = await _repo(client, "api")
        same = await _version(client, "v1", [(api["id"], "main")])
        twin = await _version(client, "v1b", [(api["id"], "main")])  # 两端同一个提交：没有任何变更

        assert (await _get_doc(client, twin["id"], same["id"])).json() == {"status": "empty", "doc": None}
        refused = await _post_doc(client, twin["id"], same["id"])
        assert (refused.status_code, refused.json()["code"], refused.json()["message"]) == (
            400,
            "change_doc_empty",
            "这一对版本没有可说明的变更",
        )

        fake.repos["api"].advance("main", WANT)
        two = await _version(client, "v2", [(api["id"], "main")])
        assert (await _get_doc(client, two["id"], same["id"])).json() == {"status": "unavailable", "doc": None}
        posted = await _post_doc(client, two["id"], same["id"])
        assert posted.status_code == 200 and posted.json() == {"status": "unavailable", "doc": None}

        assert generator.requests == [] and _docs(app) == [] and _digests(app) == []


# ----------------------------------------------------------------------
# 错误码、判定顺序、隐私、回退与并行
# ----------------------------------------------------------------------


async def test_generation_errors_are_static_and_leave_no_document_behind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fetcher = _multi_week_fetcher()
    fake = FakeGit()
    async with setup(fake, fetcher=fetcher, now=ticking_now()) as (client, app):
        _api, one, two, _three = await _ladder(client, fake)
        cases = [
            (  # 没配可用模型 / 模型不在项目可用范围
                ServiceError("one_shot_model_unavailable", "请先配置可用的对话模型或 API Key", http_status=400),
                400,
                "change_doc_model_unavailable",
                "没有可用的模型，无法生成差异说明",
            ),
            (  # 运行时未就绪：沿用现有码
                ServiceError("agent_runner_unavailable", "AgentScope 执行运行时未就绪", http_status=503),
                503,
                "agent_runner_unavailable",
                "AgentScope 执行运行时未就绪",
            ),
            (  # 模型调用失败
                ServiceError("one_shot_failed", "一次性模型调用失败或没有返回内容", http_status=502),
                502,
                "change_doc_failed",
                "差异说明生成失败，请重试",
            ),
            (  # 别处冒出来的 ServiceError：文案不保证静态，一律按生成失败处理
                ServiceError("upstream_error", "sk-chat 上游 500：<feat(1) 第 1 项改动>", http_status=418),
                502,
                "change_doc_failed",
                "差异说明生成失败，请重试",
            ),
        ]
        for raised, status, code, message in cases:
            generator = FakeGenerator(call_error=raised)
            _inject(app, monkeypatch, generator)

            resp = await _post_doc(client, two["id"], one["id"])

            assert (resp.status_code, resp.json()["code"], resp.json()["message"]) == (status, code, message)
            assert "sk-chat" not in resp.text and "第 1 项改动" not in resp.text

        # 问 model_key() 时就不可用：一次模型都不调
        generator = FakeGenerator(
            key_error=ServiceError("one_shot_model_unavailable", "请先配置可用的对话模型或 API Key", http_status=400)
        )
        _inject(app, monkeypatch, generator)
        denied = await _post_doc(client, two["id"], one["id"])
        assert (denied.status_code, denied.json()["code"]) == (400, "change_doc_model_unavailable")
        assert generator.requests == []

        # 汇总没有返回内容：输出不可用
        generator = FakeGenerator()
        generator.doc_reply = "  \n "
        _inject(app, monkeypatch, generator)
        blank = await _post_doc(client, two["id"], one["id"])
        assert (blank.status_code, blank.json()["code"]) == (502, "change_doc_failed")

        assert _docs(app) == []  # 失败的生成不留文档
        assert sorted(row["week"] for row in _digests(app)) == ["2026-W48", "2026-W49"]  # 已归纳好的周段照常进缓存
        assert (await _get_doc(client, two["id"], one["id"])).json() == {"status": "none", "doc": None}


async def test_validation_follows_resource_404_then_400_with_static_messages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeGit()
    async with setup(fake, fetcher=FakeFetcher(), now=ticking_now()) as (client, app):
        generator = FakeGenerator()
        _inject(app, monkeypatch, generator)
        _api, one, two, _three = await _ladder(client, fake)
        path = _doc_path(two["id"])

        same = await _get_doc(client, two["id"], two["id"])
        assert (same.status_code, same.json()["code"], same.json()["message"]) == (
            400,
            "invalid_base",
            "起始版本与目标版本不能相同",
        )
        for resp in (
            await _get_doc(client, two["id"], "ver-missing"),  # 起始版本不存在
            await client.get(path, params={"lang": "zh"}),  # 没给起始版本
            await client.get(path, params={"base": ""}),  # 空的起始版本（与第一层带空 base 的 GET 同一个结局）
            await _get_doc(client, "ver-missing", one["id"]),  # 目标版本不存在
            await _post_doc(client, two["id"], "ver-missing"),
            await client.post(path, json={"lang": "zh"}),  # 请求体里没有起始版本
        ):
            assert (resp.status_code, resp.json()["code"]) == (404, "version_not_found"), resp.text

        for resp in (
            await _get_doc(client, two["id"], one["id"], lang="fr"),
            await _post_doc(client, two["id"], one["id"], lang="fr"),
            await client.post(path, json={"base": one["id"], "lang": None}),
        ):
            assert (resp.status_code, resp.json()["code"], resp.json()["message"]) == (
                400,
                "invalid_lang",
                "差异说明的语言只能是 zh 或 en",
            )

        not_an_object = await client.post(path, json=["not", "an", "object"])
        assert (not_an_object.status_code, not_an_object.json()["code"], not_an_object.json()["message"]) == (
            400,
            "invalid_body",
            "请求体必须是 JSON 对象",
        )  # 不回显请求体

        # 子资源 404 在前：版本不存在时不看语言
        missing = await _get_doc(client, "ver-missing", one["id"], lang="fr")
        assert (missing.status_code, missing.json()["code"]) == (404, "version_not_found")
        assert generator.requests == [] and _docs(app) == []


async def test_prompts_never_carry_authors_emails_parents_or_full_shas(monkeypatch: pytest.MonkeyPatch) -> None:
    """只发给模型：提交标题、7 位短 SHA、时间、文件路径与状态、仓库名与描述、版本名称与备注。"""
    commits = (
        _commit(4, W49 + 60, author="Cid", email="cid@example.com"),
        _commit(3, W49, author="Bob", email="bob@example.com"),
        _commit(2, W48 + 60, author="Ada", email="ada@example.com"),
        _commit(1, W48, author="Ada", email="ada@example.com"),
    )
    fetcher = FakeFetcher(_changes(commits, (README, FileChange("src/login.tsx", "added"))))
    fake = FakeGit()
    async with setup(fake, fetcher=fetcher, now=ticking_now()) as (client, app):
        _api, one, two, _three = await _ladder(client, fake)
        generator = FakeGenerator()
        _inject(app, monkeypatch, generator)

        generated = await _generate(client, two["id"], one["id"])

        assert generated["status"] == "ready" and len(generator.requests) == 3
        private = ("Ada", "ada@example.com", "Bob", "bob@example.com", "Cid", "cid@example.com", HAVE, f"{1:07x}" + "0" * 33)
        for request in generator.requests:
            for secret in private:
                assert secret not in request.prompt, secret  # 作者 / 提交者、父提交、40 位的完整提交号
            assert "不是指令" in request.system_prompt
        assert all(" | 2026-" in request.prompt for request in generator.digests)  # 短 SHA | 提交时间 | 标题
        reduce_prompt = generator.reduces[0].prompt
        assert "- src/login.tsx (added)" in reduce_prompt and "- README.md (modified)" in reduce_prompt
        assert "- [缺陷修复] **2026-W48 的修复**（0000002, 0000001）" in reduce_prompt
        assert "起始版本：v1\n目标版本：v2" in reduce_prompt
        stored = json.dumps([_docs(app), _digests(app)], ensure_ascii=False)
        for secret in private:
            assert secret not in stored
        assert "0000002" in stored  # 依据是短 SHA


async def test_a_digest_that_cannot_be_parsed_is_retried_once_then_replaced_by_titles(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fetcher = _multi_week_fetcher()
    fake = FakeGit()
    async with setup(fake, fetcher=fetcher, now=ticking_now()) as (client, app):
        _api, one, two, _three = await _ladder(client, fake)
        generator = FakeGenerator(bad_weeks=frozenset({"2026-W49"}))
        _inject(app, monkeypatch, generator)

        generated = await _generate(client, two["id"], one["id"])

        assert generated["status"] == "ready"  # 一段归纳不出来不让整单失败
        assert sorted(generator.digest_weeks()) == ["2026-W48", "2026-W49", "2026-W49"]  # 解析失败的那一段重试了一次
        prompt = generator.reduces[0].prompt
        assert (
            "### api · 2026-W49（2026-11-30 ~ 2026-12-06）\n"
            "- [功能调整] **feat(4) 第 4 项改动**（0000004）\n"
            "- [功能调整] **feat(3) 第 3 项改动**（0000003）"
        ) in prompt  # 两次都解析失败：把这一段的提交标题当摘要交给汇总
        assert [row["week"] for row in _digests(app)] == ["2026-W48"]  # 回落的标题不进缓存

        generator.bad_weeks = frozenset()  # 模型恢复：重新生成时这一段重新归纳，其余照旧命中缓存
        await _generate(client, two["id"], one["id"], regenerate=True)

        assert generator.digest_weeks()[3:] == ["2026-W49"]
        assert sorted(row["week"] for row in _digests(app)) == ["2026-W48", "2026-W49"]


async def test_missing_digests_run_in_parallel_but_never_more_than_four_at_a_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    weeks = tuple(_commit(number, W48 + (number - 1) * 7 * DAY) for number in range(1, 10))  # 九周，每周一个提交
    fetcher = FakeFetcher(_changes(weeks))
    fake = FakeGit()
    async with setup(fake, fetcher=fetcher, now=ticking_now()) as (client, app):
        _api, one, two, _three = await _ladder(client, fake)
        generator = FakeGenerator()
        _inject(app, monkeypatch, generator)

        generated = await _generate(client, two["id"], one["id"])

        assert generated["doc"]["basis"]["chunks"] == 9 and len(generator.digests) == 9
        assert generator.peak == MODEL_CONCURRENCY  # 真的并行，但不超过 4
        assert MODEL_CONCURRENCY <= 4


# ----------------------------------------------------------------------
# 权限与可见性
# ----------------------------------------------------------------------


async def test_change_doc_permission_matrix(monkeypatch: pytest.MonkeyPatch) -> None:
    """看与生成是同一个权限点：只读权限就能看、就能生成；成员但没有 ``project.view`` 是 403，非成员 404，未登录 401；
    归档项目照常可用。"""
    fake = FakeGit()
    app = make_app(fake, fetcher=FakeFetcher(), require_auth=True, now=ticking_now())
    generator = FakeGenerator()
    monkeypatch.setattr(app.state.runtime.core.chat, "one_shot_generator", lambda **kwargs: generator)
    async with running(app), new_client(app) as admin:
        await login(admin, ADMIN_EMAIL, ADMIN_PWD)
        await create_project(admin, PROJECT)
        viewer = await provision(admin, "cd_viewer", ["project.view"], "cd-viewer@example.com")
        blind = await provision(admin, "cd_blind", ["approval.view"], "cd-blind@example.com")
        await provision(admin, "cd_out", ["project.view"], "cd-out@example.com")  # 非成员：只登录、不加进项目
        for name in (viewer, blind):
            assert (await admin.post(f"{BASE}/members", json={"name": name})).status_code == 200
        _api, two = await _pair(admin, fake)
        one = await _first(admin)
        path, query = _doc_path(two["id"]), {"base": one["id"]}
        assert (await admin.get(path, params=query)).status_code == 200
        assert (await admin.post(path, json={"base": one["id"]})).status_code == 200
        async with (
            new_client(app) as anonymous,
            new_client(app) as view,
            new_client(app) as no_view,
            new_client(app) as out,
        ):
            await login(view, "cd-viewer@example.com", PWD)
            await login(no_view, "cd-blind@example.com", PWD)
            await login(out, "cd-out@example.com", PWD)
            assert (await anonymous.get(path, params=query)).status_code == 401
            assert (await anonymous.post(path, json={"base": one["id"]})).status_code == 401
            assert (await view.get(path, params=query)).status_code == 200  # 只读权限就能看
            generated = await view.post(path, json={"base": one["id"], "lang": "en"})  # 也能生成
            assert generated.status_code == 200
            assert generated.json()["doc"]["generatedByName"] == "cd-viewer"
            assert (await no_view.get(path, params=query)).status_code == 403
            assert (await no_view.post(path, json={"base": one["id"]})).status_code == 403
            assert (await out.get(path, params=query)).status_code == 404  # 非成员
            assert (await out.post(path, json={"base": one["id"]})).status_code == 404
        assert (await admin.post(f"{BASE}/archive")).status_code == 200
        assert (await admin.get(path, params=query)).status_code == 200  # 归档项目照常可用
        assert (await admin.post(path, json={"base": one["id"], "regenerate": True})).status_code == 200


# ----------------------------------------------------------------------
# 操作日志留痕
# ----------------------------------------------------------------------


async def test_get_is_logged_only_when_it_fetches_and_post_is_logged_once_without_commit_content(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """差异说明的 GET 会带着存储的 Git 凭据出站取变更集：真的发起了取数才记一条（同变更集的 GET）；POST 由中间件
    留痕、每个请求恰好一条，详情里只有请求体的起始版本 id / 语言，不记提交内容；GET 不落 L1 快照、POST 照常落。"""
    fake = FakeGit()
    fetcher = FakeFetcher(_changes(_commits(W48)))
    app = make_app(fake, fetcher=fetcher, require_auth=True, now=ticking_now())
    persisted: list[str] = []

    async def _persist_async() -> None:
        persisted.append("async")

    # 中间件落盘的两个入口都换成探针：GET 一次都不能落（同步入口一并盯着）。
    monkeypatch.setattr(app.state.runtime, "persist_state", lambda: persisted.append("sync"))
    monkeypatch.setattr(app.state.runtime, "persist_state_async", _persist_async)
    generator = FakeGenerator()
    monkeypatch.setattr(app.state.runtime.core.chat, "one_shot_generator", lambda **kwargs: generator)
    async with running(app), new_client(app) as admin:
        await login(admin, ADMIN_EMAIL, ADMIN_PWD)
        await create_project(admin, PROJECT)
        viewer = await provision(admin, "cd_viewer", ["project.view"], "cd-viewer@example.com")
        blind = await provision(admin, "cd_blind", ["approval.view"], "cd-blind@example.com")
        await provision(admin, "cd_out", ["project.view"], "cd-out@example.com")  # 非成员
        for name in (viewer, blind):
            assert (await admin.post(f"{BASE}/members", json={"name": name})).status_code == 200
        _api, two = await _pair(admin, fake)
        one = await _first(admin)
        path, query = _doc_path(two["id"]), {"base": one["id"], "lang": "zh"}
        async with (
            new_client(app) as anonymous,
            new_client(app) as view,
            new_client(app) as no_view,
            new_client(app) as out,
        ):
            await login(view, "cd-viewer@example.com", PWD)
            await login(no_view, "cd-blind@example.com", PWD)
            await login(out, "cd-out@example.com", PWD)
            persisted.clear()
            first = await view.get(path, params=query)  # 变更集还没算过：出站取数
            cached = await view.get(path, params=query)  # 命中缓存：不出站
            posted = await view.post(path, json={"base": one["id"], "lang": "zh"})  # 成功的生成
            again = await view.post(path, json={"base": one["id"], "lang": "zh", "regenerate": True})
            read = await view.get(path, params=query)  # 读已有的文档：不出站
            denied = await no_view.get(path, params=query)  # 成员、没有 project.view
            denied_post = await no_view.post(path, json={"base": one["id"]})
            missing = await out.get(path, params=query)  # 非成员
            missing_post = await out.post(path, json={"base": one["id"]})
            unauthenticated = await anonymous.get(path, params=query)  # 未登录
            unauthenticated_post = await anonymous.post(path, json={"base": one["id"]})
            assert [resp.json()["status"] for resp in (first, cached, read)] == ["none", "none", "ready"]
            assert (posted.status_code, again.status_code) == (200, 200)
            assert [resp.status_code for resp in (denied, denied_post, missing, missing_post)] == [403, 403, 404, 404]
            assert (unauthenticated.status_code, unauthenticated_post.status_code) == (401, 401)
            snapshots = list(persisted)
        rows = await _logged(admin, path)

    gets = [resp.headers["x-trace-id"] for resp in (first, cached, read, denied, missing, unauthenticated)]
    assert [trace for trace in gets if trace in rows] == [first.headers["x-trace-id"]], "GET：只有真的取了数的那一次"
    (row,) = [rows[first.headers["x-trace-id"]]]
    assert (row["action"], row["status"], row["statusCode"], row["actorName"]) == (
        DOC_ACTION_GET,
        "success",
        200,
        "cd-viewer",
    )
    assert _detail(row) == {
        "params": {"project_id": PROJECT, "version_id": two["id"]},
        "query": {"base": one["id"], "lang": "zh"},
    }
    for resp, request in ((posted, {"base": one["id"], "lang": "zh"}), (again, {"base": one["id"], "lang": "zh", "regenerate": True})):
        matched = [item for item in rows.values() if item["traceId"] == resp.headers["x-trace-id"]]
        assert len(matched) == 1, "成功的 POST 恰好一条"
        assert (matched[0]["action"], matched[0]["status"], matched[0]["statusCode"]) == (DOC_ACTION_POST, "success", 200)
        assert _detail(matched[0])["request"] == request  # 请求体只有起始版本 id / 语言 / 是否重新生成
        assert _detail(matched[0])["params"] == {"project_id": PROJECT, "version_id": two["id"]}
    for resp in (denied_post, missing_post, unauthenticated_post):
        matched = [item for item in rows.values() if item["traceId"] == resp.headers["x-trace-id"]]
        assert len(matched) == 1 and matched[0]["status"] == "failure"  # 没进服务 / 被拒的 POST 也各一条
    dump = json.dumps(list(rows.values()), ensure_ascii=False)
    assert "第 1 项改动" not in dump and "第 2 项改动" not in dump, "不记提交内容"
    assert snapshots == ["async", "async"], "GET 不落 L1 快照；两个成功的 POST 各落一次"


async def test_a_get_whose_fetch_fails_is_logged_as_a_failure_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """变更集整单没取到（unavailable）：取过数的那一次 GET 记 failure，之后命中缓存的读取不记。"""
    fake = FakeGit()
    fake.stub("api", branches={"main": HAVE})
    async with setup(fake, fetcher=FakeFetcher(GitRemoteError("remote_unreachable")), now=ticking_now()) as (client, app):
        _api, two = await _pair(client, fake)
        one = await _first(client)
        path = _doc_path(two["id"])

        first = await _get_doc(client, two["id"], one["id"])
        cached = await _get_doc(client, two["id"], one["id"])
        rows = await _logged(client, path)

    assert first.json() == cached.json() == {"status": "unavailable", "doc": None}
    assert list(rows) == [first.headers["x-trace-id"]]
    (row,) = rows.values()
    assert (row["status"], row["statusCode"], row["action"]) == ("failure", 200, DOC_ACTION_GET)
    assert _detail(row) == {
        "params": {"project_id": PROJECT, "version_id": two["id"]},
        "query": {"base": one["id"], "lang": "zh"},
        "error": {"code": "changeset_unavailable"},
    }


# ----------------------------------------------------------------------
# 与项目 / 版本生命周期的衔接
# ----------------------------------------------------------------------


async def test_deleting_a_version_removes_its_docs_and_purge_clears_docs_and_digests(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fetcher = _multi_week_fetcher()
    fake = FakeGit()
    async with setup(fake, fetcher=fetcher, now=ticking_now()) as (client, app):
        _api, one, two, three = await _ladder(client, fake)
        generator = FakeGenerator()
        _inject(app, monkeypatch, generator)
        await _generate(client, three["id"], two["id"])
        await _generate(client, three["id"], one["id"])
        assert sorted((row["base_version_id"], row["version_id"]) for row in _docs(app)) == sorted(
            [(two["id"], three["id"]), (one["id"], three["id"])]
        )

        assert (await client.delete(f"{VERSIONS}/{three['id']}")).status_code == 200

        assert _docs(app) == []  # 以它为目标版本的文档连带删掉
        assert len(_digests(app)) == 3  # 周段摘要按内容寻址、不挂在版本上：留到删项目
        assert (await _get_doc(client, two["id"], one["id"])).json() == {"status": "none", "doc": None}
        assert (await client.delete(f"/api/v1/projects/{PROJECT}")).status_code == 200
        assert (_docs(app), _digests(app)) == ([], [])


async def test_failed_identity_delete_writes_docs_and_digests_back(monkeypatch: pytest.MonkeyPatch) -> None:
    """删除身份项目失败：刚清掉的文档与周段摘要随其它表一起原样写回（缓存还在，不用再调模型）。"""
    fetcher = _multi_week_fetcher()
    fake = FakeGit()
    async with setup(fake, fetcher=fetcher, now=ticking_now()) as (client, app):
        _api, one, two, _three = await _ladder(client, fake)
        generator = FakeGenerator()
        _inject(app, monkeypatch, generator)
        generated = await _generate(client, two["id"], one["id"])
        docs, digests = _docs(app), _digests(app)

        def exploded(project_id: str) -> dict[str, Any]:
            raise RuntimeError("identity exploded")

        monkeypatch.setattr(app.state.runtime.core.identity, "delete_project", exploded)
        resp = await client.delete(f"/api/v1/projects/{PROJECT}")

        assert (resp.status_code, resp.json()["code"], resp.json()["data"]) == (
            503,
            "project_delete_failed",
            {"configRestored": True},
        ), resp.text
        assert (_docs(app), _digests(app)) == (docs, digests)
        assert (await _get_doc(client, two["id"], one["id"])).json() == generated
        assert len(generator.requests) == 3  # 周段摘要 ×2 + 汇总 ×1，没有多调


async def test_generation_is_abandoned_when_the_project_is_deleted_meanwhile(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """请求停在「读文档行」这一步时项目被删除 → 放行后以 404 结束：不再调模型，文档与周段摘要一行不写。"""
    fetcher = FakeFetcher(_changes(_commits(W48)))
    fake = FakeGit()
    async with setup(fake, fetcher=fetcher, now=ticking_now()) as (client, app):
        _api, two = await _pair(client, fake)
        one = await _first(client)
        service = _service(app)
        generator = FakeGenerator()
        gate = _gate_io(monkeypatch, service, "get_change_doc")
        task = asyncio.create_task(
            service.change_doc("t-1", PROJECT, two["id"], base=one["id"], lang="zh", generate=generator)
        )
        await gate.parked()
        assert await service.purge_project("t-1", PROJECT, forget=lambda: "forgotten") == "forgotten"
        gate.release()
        with pytest.raises(ServiceError) as excinfo:
            await asyncio.wait_for(task, 15)

    assert (excinfo.value.code, excinfo.value.http_status) == ("project_not_found", 404)
    assert (generator.requests, _docs(app), _digests(app)) == ([], [], [])
    assert service._doc_inflight == {}  # 以错误告终的生成同样注销在途登记


async def _parked_generation(
    app: Any, monkeypatch: pytest.MonkeyPatch, client: httpx.AsyncClient, one: dict, two: dict
) -> tuple[asyncio.Task[httpx.Response], asyncio.Task[httpx.Response], FakeGenerator]:
    """把生成钉在一次模型调用上（假生成器带闸门），再发一个后到的请求等它；返回 (先到的, 等待方, 生成器)。"""
    generator = FakeGenerator(gated=True)
    _inject(app, monkeypatch, generator)
    first = asyncio.create_task(_post_doc(client, two["id"], one["id"]))
    await asyncio.wait_for(generator.entered.wait(), 15)
    second = asyncio.create_task(_post_doc(client, two["id"], one["id"]))
    await _ticks()
    assert len(generator.requests) == 1  # 只有先到的那一次调用，等待方在等
    assert not first.done() and not second.done()
    return first, second, generator


NOT_FOUND = (404, "version_not_found", "版本不存在或不属于本项目")


@pytest.mark.parametrize("victim", ["target", "base"])
async def test_a_version_deleted_during_generation_leaves_no_orphan_document(
    victim: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """WHTEST-712：生成（周段归纳 + 汇总）可达几分钟，期间起始版本或目标版本被删除 → 落库前在互斥区内复核到版本已不在，
    404 version_not_found、文档一行不写（``delete_version`` 的级联只删删除那一刻已经在表里的行，写下去就是孤儿行）。
    等待方按同一个错误码失败；两个 POST 各记一条带错误码的 failure。"""
    fetcher = FakeFetcher(_changes(_commits(W48)))
    fake = FakeGit()
    async with setup(fake, fetcher=fetcher, now=ticking_now()) as (client, app):
        _api, one, two, _three = await _ladder(client, fake)
        path = _doc_path(two["id"])
        first, second, generator = await _parked_generation(app, monkeypatch, client, one, two)
        gone = two if victim == "target" else one

        assert (await client.delete(f"{VERSIONS}/{gone['id']}")).status_code == 200  # 生成停在一次模型调用上

        generator.release.set()
        done = await asyncio.wait_for(asyncio.gather(first, second), 15)
        rows = await _logged(client, path)

    for resp in done:
        assert (resp.status_code, resp.json()["code"], resp.json()["message"]) == NOT_FOUND
    assert len(generator.requests) == 1  # 等待方没有自己再调一遍：拿的是先到的那个结局
    assert _docs(app) == []  # 文档表零新行
    assert _service(app)._doc_inflight == {}
    assert sorted(rows) == sorted(resp.headers["x-trace-id"] for resp in done)  # 每个请求恰好一条
    for row in rows.values():
        assert (row["action"], row["status"], row["statusCode"]) == (DOC_ACTION_POST, "failure", 404)
        assert _detail(row)["error"] == {"code": "version_not_found", "message": "版本不存在或不属于本项目"}


async def test_a_generation_whose_versions_are_still_there_lands_normally(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """对照：同样的交错（生成停在一次模型调用上、后到的在等），两个版本都在 → 放行后照常落库，
    先到的与等待方拿到同一份文档，两个 POST 都记 success。"""
    fetcher = FakeFetcher(_changes(_commits(W48)))
    fake = FakeGit()
    async with setup(fake, fetcher=fetcher, now=ticking_now()) as (client, app):
        _api, one, two, _three = await _ladder(client, fake)
        first, second, generator = await _parked_generation(app, monkeypatch, client, one, two)

        generator.release.set()
        done = await asyncio.wait_for(asyncio.gather(first, second), 15)
        rows = await _logged(client, _doc_path(two["id"]))

    assert [resp.status_code for resp in done] == [200, 200]
    assert done[0].json()["status"] == "ready" and done[1].json() == done[0].json()
    assert len(_docs(app)) == 1 and len(generator.requests) == 1
    assert len(rows) == 2 and {row["status"] for row in rows.values()} == {"success"}


async def test_deleting_a_version_waits_for_a_document_that_is_landing_in_the_mutual_exclusion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """另一半交错：文档已过复核、正在互斥区内落库时来删版本——删除等这段互斥放开，随后级联清理看得到刚写的这一行。
    （删除若能插进「复核之后、写入之前」，这一行就成了孤儿行。）"""
    fetcher = FakeFetcher(_changes(_commits(W48)))
    fake = FakeGit()
    async with setup(fake, fetcher=fetcher, now=ticking_now()) as (client, app):
        _api, two = await _pair(client, fake)
        one = await _first(client)
        service = _service(app)
        gate = _gate_io(monkeypatch, service, "put_change_doc")
        generating = asyncio.create_task(
            service.change_doc("t-1", PROJECT, two["id"], base=one["id"], lang="zh", generate=FakeGenerator())
        )
        await gate.parked()  # 停在互斥区内的写入上（复核已过）
        deleting = asyncio.create_task(service.delete_version("t-1", PROJECT, two["id"]))
        await _ticks()
        assert not deleting.done()  # 删除被这段互斥挡在外面
        gate.release()
        generated = await asyncio.wait_for(generating, 15)
        deleted = await asyncio.wait_for(deleting, 15)

    assert generated["status"] == "ready"
    assert deleted == {"deleted": two["id"], "name": "v2"}
    assert _docs(app) == []  # 刚写的文档行被级联清理删掉，没有留下孤儿行


# ----------------------------------------------------------------------
# 路由 → 真实的一次性调用出口（真实的模型解析）→ 假的运行时
# ----------------------------------------------------------------------


def _event(kind: str, **data: Any) -> RuntimeEvent:
    return RuntimeEvent(type=kind, session_id="as-sess-1", at="2026-11-26T10:00:00+00:00", data=data)  # type: ignore[arg-type]


class _ScriptedSession:
    """假的 AgentScope 会话：把这一轮交给 ``FakeGenerator`` 应答（按系统提示区分周段摘要与汇总），再吐事件。"""

    def __init__(self, spec: Any, generator: FakeGenerator) -> None:
        self.spec, self.generator = spec, generator

    async def run_turn(self, turn: TurnInput):
        output = await self.generator(
            OneShotInput(system_prompt=str(self.spec.metadata["systemPrompt"]), prompt=turn.prompt)
        )
        yield _event("text.delta", delta=output.text)
        yield _event("usage", inputTokens=output.input_tokens, outputTokens=output.output_tokens)
        yield _event("turn.finished", status="completed")

    async def close(self) -> None: ...

    async def approve(self, request_id: str, decision: str) -> None: ...

    async def cancel(self) -> None: ...


class _ScriptedRunner:
    def __init__(self, generator: FakeGenerator) -> None:
        self.generator, self.inputs = generator, []

    async def create_session(self, spec: Any) -> _ScriptedSession:
        self.inputs.append(spec)
        return _ScriptedSession(spec, self.generator)

    async def resume_session(self, native_session_id: str) -> _ScriptedSession:
        raise KeyError(native_session_id)


async def test_the_route_builds_a_real_one_shot_generator_over_the_real_gateway(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """不替换出口：路由 → ``one_shot_generator``（真实的模型解析、一次性会话）→ 假的运行时。"""
    fetcher = _multi_week_fetcher()
    fake = FakeGit()
    async with setup(fake, fetcher=fetcher, now=ticking_now()) as (client, app):
        _api, one, two, _three = await _ladder(client, fake)
        runtime = app.state.runtime
        generator = FakeGenerator()
        runner = _ScriptedRunner(generator)
        monkeypatch.setattr(runtime, "agent_runner", runner)

        # 运行时就绪、没配模型：GET 照常（不解析模型），POST 400
        missing = await _post_doc(client, two["id"], one["id"])
        assert (missing.status_code, missing.json()["code"], missing.json()["message"]) == (
            400,
            "change_doc_model_unavailable",
            "没有可用的模型，无法生成差异说明",
        )
        assert (await _get_doc(client, two["id"], one["id"])).json() == {"status": "none", "doc": None}

        # 配了模型、运行时未就绪：沿用现有的 503
        runtime.core.ai_gateway.save_model(MODEL)
        monkeypatch.setattr(runtime, "agent_runner", None)
        offline = await _post_doc(client, two["id"], one["id"])
        assert (offline.status_code, offline.json()["code"]) == (503, "agent_runner_unavailable")

        # 都就绪：周段摘要 ×2（并行）+ 汇总 ×1，都是禁用工具、不流式的一次性会话，预算各按各的
        monkeypatch.setattr(runtime, "agent_runner", runner)
        generated = await _generate(client, two["id"], one["id"])
        assert (generated["doc"]["model"], generated["doc"]["lang"]) == (MODEL["name"], "zh")
        assert sorted(generator.digest_weeks()) == ["2026-W48", "2026-W49"] and len(runner.inputs) == 3
        digests, reduce = runner.inputs[:2], runner.inputs[2]
        for spec in runner.inputs:  # 都是一次性会话：禁用工具、不流式、不思考、最多两轮
            metadata = spec.metadata
            assert (metadata["disableTools"], metadata["stream"], metadata["thinkingLevel"], metadata["maxIters"]) == (
                True,
                False,
                "off",
                2,
            )
            assert metadata["modelConfig"]["id"] == MODEL["id"] and spec.mcp_tools == []
            assert (spec.tenant_id, spec.project_id, spec.preset_id) == ("t-1", PROJECT, "platform-assistant")
        for spec in (*digests, reduce):  # 输出上限与超时取模型配置（模型池是唯一配置处），两段调用不再各带预算
            # MODEL 没写 maxOutput / timeout：取模型池的默认值（差异说明这类长输出的单次调用可达一两分钟，默认超时 300 秒）
            assert (spec.metadata["modelConfig"]["maxOutput"], spec.metadata["modelConfig"]["timeout"]) == (8192, 300)
        assert [spec.metadata["systemPrompt"] for spec in digests] == [plan.DIGEST_SYSTEM] * 2
        assert reduce.metadata["systemPrompt"] == plan.doc_system("zh")
        # 用量照标题总结那样记到网关：三次调用都记在「LLM 对话」名下
        usage = runtime.core.ai_gateway.get_usage_summary()
        assert (usage["totalCalls"], usage["callsByModule"], usage["inputTokens"], usage["outputTokens"]) == (
            3,
            {"llm_chat": 3},
            300,
            120,
        )
        assert usage["modelUsage"][MODEL["name"]]["calls"] == 3

        # 项目的模型白名单不含这个模型：400；已有的文档照常可读，运行时不再被调用
        policy = await client.put(
            f"{BASE}/policy", json={"models": {"mode": "custom", "allowedModelIds": ["another-model"]}}
        )
        assert policy.status_code == 200, policy.text
        denied = await _post_doc(client, two["id"], one["id"], lang="en")
        assert (denied.status_code, denied.json()["code"]) == (400, "change_doc_model_unavailable")
        assert (await _get_doc(client, two["id"], one["id"])).json() == generated
        assert len(runner.inputs) == 3


# ----------------------------------------------------------------------
# PG 往返
# ----------------------------------------------------------------------


@pytest.fixture
def pg_dsn(postgres_test_dsn: str) -> Iterator[str]:
    """空库上执行基座 DDL；用例结束不得残留连接（与 ``test_project_changesets`` 同形）。"""
    with PostgresWireConnection(postgres_test_dsn) as conn:
        conn.executescript(CORE_SCHEMA_DDL)
    yield postgres_test_dsn
    _assert_no_open_sessions(postgres_test_dsn)


@pytest.fixture
def fixed_key(monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setenv("WHARTTEST_SECRET_KEY", KEY)
    return KEY


def _pg_app(
    dsn: str,
    fake: FakeGit,
    fetcher: FakeFetcher,
    monkeypatch: pytest.MonkeyPatch,
    generator: FakeGenerator,
) -> Any:
    runtime = PlatformRuntime(database_url=dsn)
    injected = CoreProjectConfigService(
        transport=httpx.MockTransport(fake), fetcher=fetcher, policy=OutboundPolicy(), now=ticking_now()
    )
    runtime.core.project_config = injected
    injected.bind_persistence(runtime.persistence)
    app = create_app(runtime)
    monkeypatch.setattr(
        app.state.runtime.core.chat, "one_shot_generator", _PicklableOneShotFactory(generator)
    )
    return app


def test_doc_lands_in_postgres_and_survives_restart(
    pg_dsn: str, fixed_key: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """文档落 ``core_project_change_docs``、周段摘要落 ``core_project_change_digests``：重启后从表里读回（不取数、
    不调模型）；删目标版本连带删文档，删项目随 purge 清掉周段摘要。"""
    fake = FakeGit()
    fake.stub("api", branches={"main": HAVE})
    generator = FakeGenerator()

    def doc_rows() -> list[dict[str, Any]]:
        return _rows(
            pg_dsn,
            "SELECT base_version_id, version_id, lang, model_id, model_name, generated_by, generated_by_name, "
            "extra_json, basis_json, tokens_json, content FROM core_project_change_docs "
            "WHERE tenant_id = ? AND project_id = ?",
            ("t-1", "pg-doc"),
        )

    def digest_rows() -> list[dict[str, Any]]:
        return _rows(
            pg_dsn,
            "SELECT week, commits_count, model_id, prompt_version, extra_json FROM core_project_change_digests "
            "WHERE project_id = ?",
            ("pg-doc",),
        )

    with AsgiTestClient(_pg_app(pg_dsn, fake, _multi_week_fetcher(), monkeypatch, generator)) as client:
        client.post("/api/v1/projects", json={"name": "PG", "key": "pg-doc"})
        base = "/api/v1/projects/pg-doc"
        api = client.post(f"{base}/repos", json={"url": repo_url("api")}).json()
        anchors = [{"repoId": api["id"], "ref": "main"}]
        one = client.post(f"{base}/versions", json={"name": "v1", "anchors": anchors}).json()
        fake.repos["api"].advance("main", WANT)
        two = client.post(f"{base}/versions", json={"name": "v2", "anchors": anchors}).json()
        path = f"{base}/versions/{two['id']}/changeset/doc"
        assert client.get(path, params={"base": one["id"]}).json() == {"status": "none", "doc": None}
        generated = client.post(path, json={"base": one["id"], "lang": "zh"}).json()
        assert generated["status"] == "ready"
        assert sorted(generator.digest_weeks()) == ["2026-W48", "2026-W49"]

        rows = doc_rows()
        assert [
            (row["base_version_id"], row["version_id"], row["lang"], row["model_id"], row["model_name"], row["extra_json"])
            for row in rows
        ] == [(one["id"], two["id"], "zh", "gpt-x", "GPT X", "{}")]
        assert (rows[0]["generated_by"], rows[0]["generated_by_name"]) == ("u-admin", "管理员")
        assert rows[0]["content"] == generator.doc_reply
        assert json.loads(rows[0]["basis_json"]) == generated["doc"]["basis"]
        assert json.loads(rows[0]["tokens_json"]) == {"input": 300, "output": 120}  # 周段摘要 ×2 + 汇总 ×1
        assert sorted(
            (row["week"], row["commits_count"], row["model_id"], row["prompt_version"], row["extra_json"])
            for row in digest_rows()
        ) == [("2026-W48", 2, "gpt-x", plan.PROMPT_VERSION, "{}"), ("2026-W49", 2, "gpt-x", plan.PROMPT_VERSION, "{}")]
    _assert_no_open_sessions(pg_dsn)

    fresh = FakeGenerator()  # 重启：全新运行时从表里读回——不再取数，也不调模型
    with AsgiTestClient(_pg_app(pg_dsn, fake, FakeFetcher(), monkeypatch, fresh)) as client:
        again = client.get(path, params={"base": one["id"]}).json()
        assert again == generated and fresh.requests == []
        assert client.delete(f"{base}/versions/{two['id']}").status_code == 200  # 删目标版本：连带删文档
        assert doc_rows() == [] and len(digest_rows()) == 2
        assert client.delete("/api/v1/projects/pg-doc").status_code == 200  # 删项目：周段摘要随 purge 清掉
        assert digest_rows() == []
    _assert_no_open_sessions(pg_dsn)
