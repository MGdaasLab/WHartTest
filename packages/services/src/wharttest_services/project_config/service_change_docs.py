"""版本差异说明（``GET|POST /versions/{id}/changeset/doc``）的服务规则：状态判定、按周段缓存的多步生成、过期判定
（``docs/PROJECT-CONFIG.md`` §13）。

本模块是 :class:`CoreProjectConfigService` 的差异说明这一面（mixin）：公开方法与签名以门面为准，共享的内部方法
（``_io`` / ``_commit`` / ``_index``）与入口装饰器在 ``service`` / ``service_base``。切主线步、按周归段、缓存键、
目录聚合、两段提示词、指纹都是零 IO 的纯函数，在 ``change_doc_plan``。

- **底座是第一层的变更集**：判定与生成都先取 ``version_changeset(base=…)``（命中缓存或现算，404 / ``invalid_base`` 沿用）。
  变更集 ``unavailable`` → ``unavailable``；提交与文件都为空 → ``empty``（POST 是 400 ``change_doc_empty``）。
- **调模型的唯一出口是注入的 ``OneShotGenerator``**（路由 POST 才造、才传；GET 不传）：本模块不 import 任何 AI 模块、
  不手写模型循环。先问 ``model_key()`` 再决定缺了哪些周段——模型一换，周段摘要与文档自然失效。
- **按周段缓存**：周段摘要按内容寻址（``core_project_change_digests``，与比哪两个版本、用哪种语言无关），只补缺的段、
  并行调模型（并发 ≤ 4）；只有一段时不归纳，把这一段的步标题直接给汇总；汇总一次调用出 Markdown，写
  ``core_project_change_docs``（一对版本 × 语言一行）。``regenerate`` 只跳过「已有未过期的文档直接返回」这一步。
- **输出长短由提示词约束**：两段提示词各自限定输出的形状与条数（周段摘要一行一条、至多 24 条，汇总每个仓库的模块表
  至多 25 行），输出上限与超时取模型配置——调用方不另设预算，也不按用量判断截断。
- **过期**：文档指纹覆盖它的全部输入（第一层记录的指纹、各周段缓存键、文件清单、两个版本的名称与备注、回退的仓库、
  模型、提示词版本、语言）。GET 不解析当前模型，按文档行里记的模型 id 判；两个版本都固化后第一层的记录不再重算，
  文档也就不会过期。
- **提交标题是不可信文本**：发给模型的只有标题、短 SHA、时间、文件路径与状态、仓库名与描述、版本名称与备注
  （没有作者 / 提交者、``parents``、文件内容）；模型给的 SHA 只保留段内确实有的；工具在一次性调用里是禁用的。
- **文案全部静态**：一次性调用的 ``one_shot_*`` 换算成 ``change_doc_*``（``agent_runner_unavailable`` 沿用），
  ``message`` 不拼接模型返回或异常文本；细节（错误码、段数、耗时）只进日志，日志里不出现提交标题。
- **在途生成去重**：同一「租户 + 项目 + 起始版本 + 目标版本 + 语言」的并发生成只调一遍模型——先到的请求在自己的协程里
  生成，后到的等它交出来的同一份结果；先到的失败了，后到的按同一个错误码失败（登记在服务实例上，不进快照）。
- **落库前复核**：生成（周段归纳 + 汇总）可达几分钟，期间项目或版本可能已被删除。请求进服务即登记：每次调模型之前先复核
  项目还在（已删就不再调模型）。文档落库经互斥区（``_commit``）：项目被删除过 → 404 ``project_not_found``；起始版本或目标
  版本不在了 → 404 ``version_not_found``（互斥区内按此刻的版本表复核，``_require_versions``，与变更集的记录同一口径）。两种都是
  一行不写——``delete_version`` 的级联只删删除那一刻已经在表里的行，文档表对版本表又没有外键，写下去就是指向已删版本的
  孤儿行（WHTEST-712）；``delete_version`` 与这段落库同在一段互斥里。周段摘要按内容寻址、不挂版本，不需要（也不做）版本复核。
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any
from uuid import uuid4

from wharttest_contracts import OneShotGenerator, OneShotInput, OneShotOutput, ServiceError

from . import change_doc_plan as plan
from .service_base import Actor, _fail, _guarded, _Lifecycle, _Pending, _settled
from .service_changesets import _pair_by_repo
from .service_changesets import _plan as _pair_anchors
from .service_versions import _anchor_items
from .store import ConfigStore

logger = logging.getLogger("wharttest.project_config.service")

MODEL_CONCURRENCY = 4  # 周段摘要并行调模型的上限（一次生成一个信号量，不留进程级状态）

# 在途生成的键：(tenant_id, project_id, 起始版本, 版本, 语言)
_DocKey = tuple[str, str, str, str, str]

# 一次性调用的错误码 → 差异说明自己的码；``agent_runner_unavailable`` 沿用，不在表里。
_DOC_CODES = {
    "one_shot_model_unavailable": "change_doc_model_unavailable",
    "one_shot_failed": "change_doc_failed",
}


def _object(text: Any) -> dict[str, Any]:
    try:
        value = json.loads(text) if isinstance(text, str) and text else {}
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def _translated(exc: ServiceError, tenant_id: str, project_id: str) -> ServiceError:
    """一次性调用的错误换算成差异说明自己的码（文案静态）。别处冒出来的 ``ServiceError`` 也按生成失败处理：
    这条路径上的 ``message`` 会原样进操作日志，不能放行不保证静态的文案。细节只进日志。"""
    if exc.code == "agent_runner_unavailable":
        return exc
    code = _DOC_CODES.get(exc.code, "change_doc_failed")
    logger.warning(
        "差异说明的模型调用失败（tenant_id=%s, project_id=%s, code=%s）", tenant_id, project_id, exc.code
    )
    return _fail(code, http_status=502 if code == "change_doc_failed" else 400)


def _same_error(exc: ServiceError) -> ServiceError:
    """同一个错误的另一个实例（码 / 文案 / data / 状态码不变）：等待方各自抛自己的，不与先到的共享对象与回溯。"""
    return ServiceError(exc.code, exc.message, data=exc.data, http_status=exc.http_status)


class _DocModel:
    """服务层与一次性调用之间唯一的一层：把调用失败换算成 ``change_doc_*`` 码。存储层的错误不经过这里。"""

    def __init__(self, generate: OneShotGenerator, tenant_id: str, project_id: str) -> None:
        self._generate = generate
        self._scope = (tenant_id, project_id)

    def model_key(self) -> str:
        try:
            return self._generate.model_key()
        except ServiceError as exc:
            raise _translated(exc, *self._scope) from None

    async def __call__(self, request: OneShotInput) -> OneShotOutput:
        try:
            return await self._generate(request)
        except ServiceError as exc:
            raise _translated(exc, *self._scope) from None


def _view(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "content": row["content"],
        "lang": row["lang"],
        "model": row["model_name"],
        "generatedAt": row["generated_at"],
        "generatedByName": row["generated_by_name"],
        "basis": _object(row["basis_json"]),
    }


class _ChangeDocsMixin:
    """版本差异说明的一个公开方法。共享成员由门面 ``CoreProjectConfigService`` 提供（``service.py``）；下面几行只是注解。"""

    _store: ConfigStore
    _lifecycle: _Lifecycle
    _doc_inflight: dict[_DocKey, asyncio.Future[dict[str, Any]]]
    _doc_loop: asyncio.AbstractEventLoop | None

    @_guarded
    @_settled
    async def change_doc(
        self,
        tenant_id: str,
        project_id: str,
        version_id: str,
        *,
        base: str | None,
        lang: str = "zh",
        regenerate: bool = False,
        generate: OneShotGenerator | None = None,
        actor: Actor = ("", ""),
        on_fetch: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        """目标版本相对显式起始版本的差异说明（见模块说明）。``{status, doc}``：``none`` / ``ready`` / ``stale`` /
        ``empty`` / ``unavailable``。

        不传 ``generate`` 只判状态（GET）：不调模型、不解析当前模型。传了就按需生成（POST）：已有未过期的文档且
        ``regenerate=False`` → 直接返回（幂等）；否则只补缺的周段、重跑汇总，保存后返回。同一对版本 × 语言已有在途的
        生成时等它交出来的同一份结果（见 :meth:`_one_generation`）。归档项目照常可用。

        ``on_fetch`` 同 :meth:`version_changeset`：真的向 ``Outbound`` 发起取数的那一刻调用一次，路由据此留痕。
        """
        pending = self._lifecycle.begin(tenant_id, project_id)
        try:
            # 没给 / 形态不对的起始版本按空串处理：与第一层带空 ``base`` 的 GET 同一个结局（404 version_not_found）
            base_id = base if isinstance(base, str) else ""
            item = await self.version_changeset(
                tenant_id, project_id, version_id, base=base_id, on_fetch=on_fetch
            )
            if lang not in plan.LANGS:
                raise _fail("invalid_lang")
            if item["status"] != "ready":
                return {"status": "unavailable", "doc": None}
            if not item["commits"] and not item["files"]:
                if generate is None:
                    return {"status": "empty", "doc": None}
                raise _fail("change_doc_empty")
            inputs = await self._doc_input(tenant_id, project_id, item, base_id, version_id)
            stored = await self._io(
                self._store.get_change_doc, tenant_id, project_id, base_id, version_id, lang
            )
            if generate is None:
                if stored is None:
                    return {"status": "none", "doc": None}
                current = plan.doc_fingerprint(inputs, model_id=stored["model_id"], lang=lang)
                return {
                    "status": "ready" if stored["fingerprint"] == current else "stale",
                    "doc": _view(stored),
                }
            model = _DocModel(generate, tenant_id, project_id)
            model_id = model.model_key()
            fingerprint = plan.doc_fingerprint(inputs, model_id=model_id, lang=lang)
            if stored is not None and not regenerate and stored["fingerprint"] == fingerprint:
                return {"status": "ready", "doc": _view(stored)}

            async def generate() -> dict[str, Any]:
                """这一次生成（在先到的那个请求自己的协程里跑）→ 落库后的文档行。"""
                started = time.monotonic()
                content, model_name, tokens = await self._compose(
                    tenant_id, project_id, pending, inputs, model, model_id, lang
                )
                logger.info(
                    "差异说明生成完成（tenant_id=%s, project_id=%s, version_id=%s, chunks=%d, seconds=%.1f）",
                    tenant_id,
                    project_id,
                    version_id,
                    len(inputs.chunks),
                    time.monotonic() - started,
                )
                # 与删除项目、删除版本互斥：生成期间（可达几分钟）项目被删除过 → 404 project_not_found，起始版本或目标版本
                # 被删除过 → 404 version_not_found，都一行不写（不会留下指向已删项目 / 已删版本的行；复核在互斥区内按此刻的
                # 版本表做，delete_version 也进这段互斥）
                return await self._commit(
                    pending,
                    None,
                    lambda: self._io(
                        self._store.put_change_doc,
                        {
                            "id": f"doc-{uuid4().hex}",
                            "tenant_id": tenant_id,
                            "project_id": project_id,
                            "base_version_id": base_id,
                            "version_id": version_id,
                            "lang": lang,
                            "fingerprint": fingerprint,
                            "content": content,
                            "model_id": model_id,
                            "model_name": model_name,
                            "basis_json": json.dumps(inputs.basis, ensure_ascii=False),
                            "tokens_json": json.dumps(tokens),
                            "generated_by": actor[0],
                            "generated_by_name": actor[1],
                            "generated_at": self._stamp(),
                            "extra_json": "{}",
                        },
                    ),
                    guard=lambda: self._require_versions(
                        tenant_id, project_id, version_id, base_id
                    ),
                )

            row = await self._one_generation(
                (tenant_id, project_id, base_id, version_id, lang), fingerprint, generate
            )
            return {"status": "ready", "doc": _view(row)}
        finally:
            self._lifecycle.end(pending)

    async def _one_generation(
        self,
        key: _DocKey,
        fingerprint: str,
        generate: Callable[[], Awaitable[dict[str, Any]]],
    ) -> dict[str, Any]:
        """同一对版本 × 语言的在途生成去重（登记在服务实例上，不进快照）→ 落库后的文档行。

        - 没有在途的生成：本次请求就是先到的那个——在自己的协程里生成，开始之前先登记（占位先于任何 await）；
          结束时把结果交给所有等待方。
        - 已有在途的：等它交出来的那一份，不再调一遍模型（带 ``regenerate`` 也一样：那一份本来就是新生成的）。
          先到的以 ``ServiceError`` 失败 → 等待方按同一个错误码失败；先到的被取消（生成随它中断）或以别的异常失败
          → 生成没有完成，等待方接手重新生成（周段摘要有缓存，不用从头算）。
        - 等待方自己被取消（请求断了）不影响先到的：等的是 ``shield``。
        - 等到的那一份不是按我这次的输入生成的（它生成期间这一对的输入变了）→ 按我这次的输入再生成一份。
        """
        loop = asyncio.get_running_loop()
        if self._doc_loop is not loop:  # 换了事件循环：上一个循环里的登记作废（它们的 Future 不会再有结果）
            self._doc_inflight.clear()
            self._doc_loop = loop
        while (first := self._doc_inflight.get(key)) is not None:
            try:
                row = await asyncio.shield(first)
            except asyncio.CancelledError:
                task = asyncio.current_task()
                if not first.cancelled() or (task is not None and task.cancelling()):
                    raise  # 是等待方自己被取消
                continue  # 先到的请求被取消、生成随它中断：接手重新生成
            except ServiceError as exc:
                raise _same_error(exc) from None
            if row["fingerprint"] == fingerprint:
                return row
        own = loop.create_future()
        self._doc_inflight[key] = own
        try:
            row = await generate()
        except ServiceError as exc:
            own.set_exception(exc)
            own.exception()  # 没有等待方时也不留「异常从未被取回」的告警
            raise
        except BaseException:
            own.cancel()  # 生成没有完成（请求被取消 / 其它异常）：等待方接手
            raise
        else:
            own.set_result(row)
            return row
        finally:
            if self._doc_inflight.get(key) is own:
                del self._doc_inflight[key]

    async def _doc_input(
        self,
        tenant_id: str,
        project_id: str,
        item: dict[str, Any],
        base_id: str,
        version_id: str,
    ) -> plan.DocInput:
        """这一份文档的输入：变更集（刚取到）+ 此刻的版本名称 / 备注、仓库信息、第一层记录的指纹。"""
        index = await self._index(tenant_id, project_id, secrets=False)
        versions = {row["id"]: row for row in index.versions}
        target, start = versions.get(version_id), versions.get(base_id)
        if target is None or start is None:
            raise _fail("version_not_found", http_status=404)  # 取变更集之后被并发删掉
        # 顶端提交与第一层取数用的是同一份对齐（全局两遍、同一份锚点输入，见 service_changesets._pair_by_repo）：
        # 按反向范围取的仓库从起始版本的提交走主线，其余从目标版本的提交走
        rolled_back = item["reversed"]
        targets = _anchor_items(target, index.repo_by_id)
        pairs = _pair_anchors(
            target,
            index.repo_by_id,
            targets,
            _pair_by_repo(targets, _anchor_items(start, index.repo_by_id)),
        )[0]
        tips = {
            (pair["item"]["repoId"] or f"name:{pair['item']['repoName']}"): (
                pair["have"] if pair["item"] in rolled_back else pair["want"]
            )
            for pair in pairs
        }
        # 仓库名称由变更集给（见 ``plan_chunks``），这里只用到仓库行此刻的描述与地址
        repos = {
            repo_id: plan.Repo(
                id=repo_id,
                name=repo["name"],
                description=repo.get("description") or "",
                url=repo["url"],
            )
            for repo_id, repo in index.repo_by_id.items()
        }
        chunks = plan.plan_chunks(item, repos, tips)
        record = await self._io(
            self._store.get_changeset_pair, tenant_id, project_id, base_id, version_id
        )
        if record is None:
            # 没有对记录：第一层复用了「自动上一版」的记录（输入完全相同才会复用）
            auto = await self._io(self._store.get_changeset, tenant_id, project_id, version_id)
            record = auto if auto is not None and auto["baseline_version_id"] == base_id else None
        return plan.doc_input(
            item,
            base={"id": start["id"], "name": start["name"], "note": start["note"]},
            target={"id": target["id"], "name": target["name"], "note": target["note"]},
            chunks=chunks,
            changeset_fingerprint=record["fingerprint"] if record is not None else "",
        )

    async def _compose(
        self,
        tenant_id: str,
        project_id: str,
        pending: _Pending,
        inputs: plan.DocInput,
        model: _DocModel,
        model_id: str,
        lang: str,
    ) -> tuple[str, str, dict[str, int]]:
        """→ (文档正文, 模型显示名, 本次各次调用的用量合计)。"""
        sections: list[str] = []
        tokens: dict[str, int] = {"input": 0, "output": 0}
        if len(inputs.chunks) == 1:
            # 只有一段：不归纳、不读不写周段缓存，把这一段的步标题直接给汇总
            sections = [plan.direct_section(inputs.chunks[0], lang=lang)]
        elif inputs.chunks:
            sections, tokens = await self._digests(
                tenant_id, project_id, pending, inputs.chunks, model, model_id, lang
            )
        # 排队等名额 / 归纳周段期间项目可能已被删除：落库时同样是 404，这一次调用就不必再发给模型
        self._lifecycle.check(pending)
        output = await model(
            OneShotInput(
                system_prompt=plan.doc_system(lang),
                prompt=plan.doc_prompt(inputs, sections, lang=lang),
            )
        )
        tokens["input"] += output.input_tokens
        tokens["output"] += output.output_tokens
        content = plan.clean_doc(output.text)
        if not content:
            logger.warning("差异说明的汇总没有返回内容（tenant_id=%s, project_id=%s）", tenant_id, project_id)
            raise _fail("change_doc_failed", http_status=502)
        return content, output.model_name, tokens

    async def _digests(
        self,
        tenant_id: str,
        project_id: str,
        pending: _Pending,
        chunks: tuple[plan.Chunk, ...],
        model: _DocModel,
        model_id: str,
        lang: str,
    ) -> tuple[list[str], dict[str, int]]:
        """各周段的要点（汇总提示词里的小节）与归纳它们的用量：命中缓存的直接用，缺的并行归纳。"""
        limit = asyncio.Semaphore(MODEL_CONCURRENCY)
        tokens: dict[str, int] = {"input": 0, "output": 0}
        cached = {
            row["cache_key"]: row
            for row in await self._io(
                self._store.get_change_digests,
                tenant_id,
                project_id,
                [chunk.cache_key(model_id) for chunk in chunks],
            )
        }
        missing = [chunk for chunk in chunks if chunk.cache_key(model_id) not in cached]
        # return_exceptions：一段失败时先把同批的调用收齐再抛，不留「异常从未被取回」的任务（同第一层的取数）
        outcomes = await asyncio.gather(
            *(
                self._digest(tenant_id, project_id, pending, chunk, model, model_id, limit)
                for chunk in missing
            ),
            return_exceptions=True,
        )
        for outcome in outcomes:
            if isinstance(outcome, BaseException):
                raise outcome
        digests = {key: _object(row["digest_json"]) for key, row in cached.items()}
        for chunk, (digest, used) in zip(missing, outcomes, strict=True):
            digests[chunk.cache_key(model_id)] = digest
            tokens["input"] += used["input"]
            tokens["output"] += used["output"]
        budget = plan.points_budget(len(chunks))
        sections = [
            plan.digest_section(chunk, digests[chunk.cache_key(model_id)], budget, lang=lang)
            for chunk in chunks
        ]
        return sections, tokens

    async def _digest(
        self,
        tenant_id: str,
        project_id: str,
        pending: _Pending,
        chunk: plan.Chunk,
        model: _DocModel,
        model_id: str,
        limit: asyncio.Semaphore,
    ) -> tuple[dict[str, Any], dict[str, int]]:
        """归纳一个周段 → (摘要, 这次归纳的用量)。解析不出来重试一次，仍失败就把提交标题当摘要交给本次汇总、不进缓存。"""
        request = OneShotInput(
            system_prompt=plan.DIGEST_SYSTEM,
            prompt=plan.digest_prompt(chunk),
        )
        shas = [commit.short for commit in chunk.commits]
        tokens = {"input": 0, "output": 0}
        digest: dict[str, Any] | None = None
        complete = False
        async with limit:
            # 排队等名额期间项目可能已被删除：落库时同样是 404，这一次调用就不必再发给模型
            self._lifecycle.check(pending)
            for attempt in (1, 2):
                output = await model(request)
                tokens["input"] += output.input_tokens
                tokens["output"] += output.output_tokens
                try:
                    digest, complete = plan.parse_digest(output.text, shas)
                except ValueError:
                    logger.warning(
                        "周段摘要解析失败（tenant_id=%s, project_id=%s, week=%s, attempt=%d）",
                        tenant_id,
                        project_id,
                        chunk.week,
                        attempt,
                    )
                else:
                    break
        if digest is None:
            return plan.fallback_digest(chunk), tokens
        if not complete:
            # 输出被截断或夹了别的内容：这一份只给本次汇总用，不写缓存——否则部分摘要会被之后的每对版本永久复用，
            # 调大模型的输出上限后 regenerate 也不再重归纳（WHTEST-721）。
            logger.info(
                "周段摘要不完整，不写缓存（tenant_id=%s, project_id=%s, week=%s）",
                tenant_id,
                project_id,
                chunk.week,
            )
            return digest, tokens
        key = chunk.cache_key(model_id)
        # 与删除项目互斥（同文档的落库）：项目被删除过 → 404，这一段不写。这里不做版本复核：周段摘要按内容寻址
        # （仓库地址 + 周 + 段内提交 + 模型 + 提示词版本），不挂在任何版本上——生成期间版本被删，这一段对别的版本对
        # 仍然成立、照常复用，只在删项目时随 purge 清。
        await self._commit(
            pending,
            None,
            lambda: self._io(
                self._store.put_change_digest,
                {
                    "id": f"dgt-{uuid4().hex}",
                    "tenant_id": tenant_id,
                    "project_id": project_id,
                    "cache_key": key,
                    "repo_url": chunk.repo.url,
                    "week": chunk.week,
                    "commits_count": len(chunk.commits),
                    "digest_json": json.dumps(digest, ensure_ascii=False),
                    "model_id": model_id,
                    "prompt_version": plan.PROMPT_VERSION,
                    "tokens_json": json.dumps(tokens),
                    "extra_json": "{}",
                    "created_at": self._stamp(),
                },
            ),
        )
        return digest, tokens
