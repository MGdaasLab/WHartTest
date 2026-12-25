"""The model concurrency gate is a queue that says where each waiting turn stands.

Covers the gate itself (arrival order, reported positions, cancelled and abandoned waiters, a
newcomer never jumping a freed slot, cap changes), its two lanes (interactive turns first,
background turns behind them, with an ageing floor), a real turn reporting that it is queued,
a conversation turn running ahead of a batch job at the same model, and both stream paths
carrying the queue position to the page: the chat stream and a plugin AI job's conversation.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import wharttest_ai.runtime as ai_runtime
from httpx import ASGITransport, AsyncClient
from wharttest_ai import (
    TURN_LANE_BACKGROUND,
    TURN_LANE_INTERACTIVE,
    DefaultAgentScopeRunner,
    background_turn,
    current_turn_lane,
    enclosing_turn_lane,
    turn_lane,
)
from wharttest_ai.runtime import ModelConcurrencyLimiter
from wharttest_ai.turn_lane import running_turn
from wharttest_contracts import CreateSessionInput, RuntimeEvent, TurnInput
from wharttest_server import create_app, plugin_ai_jobs
from wharttest_services.ai_gateway import CoreAiGatewayService

NATIVE = "native-gate-queue"


async def _positions(permit: Any) -> list[int]:
    """Wait for the permit the way a turn does, keeping every position it reports."""
    seen: list[int] = []
    async for ahead in permit:
        seen.append(ahead)
    return seen


async def _park(*tasks: asyncio.Task[list[int]]) -> None:
    """Let each task join the queue and report its first position (two loop turns per task)."""
    for _ in range(2 * len(tasks) + 1):
        await asyncio.sleep(0)


async def _settled(task: asyncio.Task[list[int]]) -> list[int]:
    """A waiter's reported positions once it has been admitted — bounded, so a lost slot fails
    instead of hanging the run."""
    return await asyncio.wait_for(task, timeout=5.0)


# ---------- the gate ----------


async def test_a_free_slot_is_taken_at_once_with_nothing_to_report() -> None:
    limiter = ModelConcurrencyLimiter()
    permit = limiter.acquire_permit("m", 2)

    assert await _positions(permit) == []
    assert limiter._gate("m", 2).in_use == 1

    permit.release()
    assert limiter._gate("m", 2).in_use == 0


async def test_waiters_are_served_in_arrival_order_and_see_the_queue_move() -> None:
    limiter = ModelConcurrencyLimiter()
    gate = limiter._gate("m", 1)
    holder = limiter.acquire_permit("m", 1)
    await _positions(holder)
    first = limiter.acquire_permit("m", 1)
    second = limiter.acquire_permit("m", 1)

    t_first = asyncio.create_task(_positions(first))
    t_second = asyncio.create_task(_positions(second))
    await _park(t_first, t_second)

    assert gate.queue_length() == 2
    assert not t_first.done() and not t_second.done()
    holder.release()
    assert await _settled(t_first) == [0], "first in line reports 0 ahead and is admitted at once"
    assert not t_second.done(), "one slot, so the second waiter keeps waiting"
    first.release()
    assert await _settled(t_second) == [1, 0], "it saw one turn ahead, then none, then ran"
    second.release()
    assert gate.in_use == 0 and gate.queue_length() == 0


async def test_a_newcomer_cannot_take_the_slot_freed_for_a_waiter() -> None:
    limiter = ModelConcurrencyLimiter()
    holder = limiter.acquire_permit("m", 1)
    await _positions(holder)
    first = limiter.acquire_permit("m", 1)
    t_first = asyncio.create_task(_positions(first))
    await _park(t_first)

    holder.release()  # the slot goes to `first` before `first` itself resumes
    late = limiter.acquire_permit("m", 1)
    t_late = asyncio.create_task(_positions(late))
    await _park(t_late)

    assert not t_late.done(), "a newcomer waits behind the turn the slot was handed to"
    assert await _settled(t_first) == [0]
    first.release()
    assert await _settled(t_late) == [0]


async def test_a_cancelled_waiter_gives_its_place_to_the_next_one() -> None:
    limiter = ModelConcurrencyLimiter()
    gate = limiter._gate("m", 1)
    holder = limiter.acquire_permit("m", 1)
    await _positions(holder)
    doomed = limiter.acquire_permit("m", 1)
    follower = limiter.acquire_permit("m", 1)
    t_doomed = asyncio.create_task(_positions(doomed))
    t_follower = asyncio.create_task(_positions(follower))
    await _park(t_doomed, t_follower)

    t_doomed.cancel()
    with pytest.raises(asyncio.CancelledError):
        await _settled(t_doomed)

    assert gate.queue_length() == 1
    holder.release()
    assert await _settled(t_follower) == [1, 0], "the follower moved up as soon as the cancelled turn left"
    follower.release()
    assert gate.in_use == 0 and gate.queue_length() == 0


async def test_a_waiter_abandoned_before_admission_leaves_the_queue() -> None:
    limiter = ModelConcurrencyLimiter()
    gate = limiter._gate("m", 1)
    holder = limiter.acquire_permit("m", 1)
    await _positions(holder)
    abandoned = limiter.acquire_permit("m", 1)

    stream = abandoned.__aiter__()
    assert await stream.__anext__() == 0, "it is waiting behind the holder"
    await stream.aclose()  # the caller stopped listening

    assert gate.queue_length() == 0
    abandoned.release()  # never granted, so it must not give a slot back
    assert gate.in_use == 1
    holder.release()
    assert gate.in_use == 0


async def test_a_changed_cap_governs_new_callers_while_running_turns_finish_on_the_old_gate() -> None:
    limiter = ModelConcurrencyLimiter()
    narrow = limiter._gate("m", 1)
    old = limiter.acquire_permit("m", 1)
    await _positions(old)

    wide = limiter._gate("m", 3)
    assert wide is not narrow and wide.cap == 3
    fresh = [limiter.acquire_permit("m", 3) for _ in range(3)]
    assert [await _positions(permit) for permit in fresh] == [[], [], []]

    old.release()
    assert narrow.in_use == 0 and wide.in_use == 3
    for permit in fresh:
        permit.release()
    assert wide.in_use == 0


async def test_acquire_context_shares_the_queue_with_permits() -> None:
    limiter = ModelConcurrencyLimiter()
    permit = limiter.acquire_permit("m", 1)
    await _positions(permit)

    async def hold() -> list[int]:
        async with limiter.acquire("m", 1):
            return ["ran"]

    task = asyncio.create_task(hold())
    await _park(task)
    assert not task.done()
    permit.release()
    assert await task == ["ran"]
    assert limiter._gate("m", 1).in_use == 0


@pytest.mark.parametrize(
    ("limit", "cap"),
    [(None, 8), (True, 8), ("abc", 8), (0, 8), (3, 3), (5000, 1024)],
)
def test_cap_normalisation_is_unchanged(limit: Any, cap: int) -> None:
    async def read() -> int:
        return ModelConcurrencyLimiter()._gate("m", limit).cap

    assert asyncio.run(read()) == cap


# ---------- a real turn waiting at the gate ----------


def _text_completion() -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "id": "cmp-1",
            "object": "chat.completion",
            "created": 1,
            "model": "gate-model",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": "好的。"},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
        },
    )


def _gate_runner(handler: Any) -> DefaultAgentScopeRunner:
    """A real runner whose model is `handler` (an httpx.MockTransport handler)."""
    return DefaultAgentScopeRunner(
        ai_gateway=CoreAiGatewayService(),
        http_client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        current_user_resolver=lambda: "u-admin",
    )


def _gate_spec() -> CreateSessionInput:
    """A session on a model that admits a single turn at a time."""
    return CreateSessionInput(
        tenant_id="t-1",
        project_id="",
        preset_id="platform-assistant",
        model_profile="gate-model",
        metadata={
            "modelConfig": {
                "id": "gate-model",
                "name": "GateModel",
                "provider": "OpenAI",
                "modelId": "gate-model",
                "baseUrl": "https://mock-llm.local/v1",
                "apiKey": "sk-gate",
                "isDefault": True,
                "stream": False,
                "concurrency": 1,
            },
            "stream": False,
            "requester": "u-admin",
        },
    )


async def _drive(session: Any, prompt: str) -> list[RuntimeEvent]:
    return [evt async for evt in session.run_turn(TurnInput(prompt=prompt))]


async def test_a_turn_waiting_for_the_model_says_so_before_anything_else() -> None:
    """Two sessions of one runner, one slot: the second turn's first event is its queue position."""
    first_call_started = asyncio.Event()
    release_first = asyncio.Event()
    calls = {"n": 0}

    async def _handler(_request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            first_call_started.set()
            await release_first.wait()
        return _text_completion()

    runner = _gate_runner(_handler)
    holder = await runner.create_session(_gate_spec())
    waiter = await runner.create_session(_gate_spec())
    try:
        holder_events: list[RuntimeEvent] = []

        async def run_holder() -> None:
            holder_events.extend([evt async for evt in holder.run_turn(TurnInput(prompt="第一轮"))])

        task_holder = asyncio.create_task(run_holder())
        await asyncio.wait_for(first_call_started.wait(), timeout=10.0)

        waiter_stream = waiter.run_turn(TurnInput(prompt="第二轮"))
        # The only slot is taken: the next event can only be the report that this turn is queued.
        first = await asyncio.wait_for(waiter_stream.__anext__(), timeout=10.0)
        assert first.type == "model.queued"
        assert first.data == {"ahead": 0}

        release_first.set()
        rest = [evt async for evt in waiter_stream]
        await task_holder

        assert [evt.type for evt in holder_events].count("model.queued") == 0
        assert [evt.type for evt in rest][0] == "turn.started"
        assert "text.delta" in [evt.type for evt in rest]
        assert rest[-1].type == "turn.finished"
        assert calls["n"] == 2
    finally:
        release_first.set()
        await holder.close()
        await waiter.close()


async def test_the_lane_mark_belongs_to_the_turn_body_not_to_whoever_reads_its_events() -> None:
    """While the turn is parked between two events, whoever consumes them is not "inside the turn".

    The mark exists only while a step of the turn actually runs (that is when its tools can start
    work that should follow its lane); it is never held across a yield, where it would leak into
    the consumer's context and outlive the step it describes.
    """
    runner = _gate_runner(lambda _request: _text_completion())
    session = await runner.create_session(_gate_spec())
    try:
        events = session.run_turn(TurnInput(prompt="你好"))
        first = await asyncio.wait_for(events.__anext__(), timeout=10.0)
        assert enclosing_turn_lane() is None, "parked at its first yield: the reader is outside"
        rest: list[RuntimeEvent] = []
        async for evt in events:
            assert enclosing_turn_lane() is None, "parked between two events: still outside"
            rest.append(evt)
        assert first.type == "turn.started"
        assert rest[-1].type == "turn.finished"
        assert enclosing_turn_lane() is None
    finally:
        await session.close()


# ---------- the chat stream carries it to the page ----------


def _evt(kind: str, **data: Any) -> RuntimeEvent:
    return RuntimeEvent(type=kind, session_id=NATIVE, at="now", data=data)  # type: ignore[arg-type]


class _QueuedThenAnsweredSession:
    """A turn that waits behind two others, moves up, then answers."""

    native_session_id = NATIVE

    async def run_turn(self, _turn: TurnInput):
        yield _evt("model.queued", ahead=2)
        yield _evt("model.queued", ahead=1)
        yield _evt("turn.started", engine="agentscope", sopMode=False, prompt="hi")
        yield _evt("text.delta", delta="你好")
        yield _evt("turn.finished", status="completed", finishedReason="completed", totalTokens=10, text="done")

    async def close(self) -> None:
        return None


class _Runner:
    async def create_session(self, _spec: CreateSessionInput) -> _QueuedThenAnsweredSession:
        return _QueuedThenAnsweredSession()

    async def close_all(self) -> None:
        return None


STUB_MODEL = {
    "id": "m-gate-queue",
    "name": "Stub Gate Queue",
    "provider": "OpenAI",
    "vendor": "openai-completions",
    "modelId": "stub-model",
    "modelType": "chat",
    "baseUrl": "https://api.example.test/v1",
    "apiKey": "sk-test-gate-queue",
    "enabled": True,
    "isDefault": True,
}


async def _drain(client: AsyncClient, sid: str) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    async with client.stream(
        "POST",
        f"/api/v1/chat/sessions/{sid}/messages/stream",
        json={"content": "排队可见"},
    ) as resp:
        assert resp.status_code == 200, await resp.aread()
        async for line in resp.aiter_lines():
            if line.startswith("data:"):
                text = line[5:].strip()
                if text and text != "[DONE]":
                    events.append(json.loads(text))
    return events


async def test_chat_stream_tells_the_page_the_turn_is_queued_and_keeps_it_out_of_the_reply() -> None:
    app = create_app(require_auth=True)
    await app.state.runtime.start()
    app.state.runtime.agent_runner = _Runner()  # type: ignore[assignment]
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test", timeout=60.0) as client:
            login = await client.post(
                "/api/v1/auth/login", json={"email": "admin@admin.com", "password": "123456"}
            )
            assert login.status_code == 200, login.text
            model = await client.post("/api/v1/ai/models", json=STUB_MODEL)
            assert model.status_code == 200, model.text
            created = await client.post("/api/v1/chat/sessions", json={"title": "排队可见"})
            assert created.status_code == 200, created.text
            sid = created.json()["id"]

            events = await _drain(client, sid)

            kinds = [str(event.get("type")) for event in events]
            assert kinds[0] == "start" and kinds[-1] == "done"
            assert kinds.count("delta") == 1, "the stub turn ran (and was not replaced by an early error reply)"
            queued = [event for event in events if event.get("type") == "queued"]
            assert [(event.get("type"), event.get("ahead")) for event in queued] == [
                ("queued", 2),
                ("queued", 1),
                ("queued", None),
            ], "positions while waiting, then a null position the moment the turn is admitted"
            assert kinds.index("queued") < kinds.index("delta"), "the position arrives before any output"
            assert kinds.index("delta") - kinds.index("queued") == 3

            detail = (await client.get(f"/api/v1/chat/sessions/{sid}")).json()
            reply = detail["messages"][-1]
            assert reply["role"] == "assistant" and reply["content"] == "你好"
            assert "queued" not in json.dumps(reply, ensure_ascii=False), "queue state is never stored"
    finally:
        await app.state.runtime.stop()


# ---------- two lanes: conversations first, batch work behind them ----------


async def test_a_conversation_turn_goes_before_batch_turns_that_arrived_earlier() -> None:
    limiter = ModelConcurrencyLimiter()
    holder = limiter.acquire_permit("m", 1)
    await _positions(holder)
    batch_1 = limiter.acquire_permit("m", 1, lane=TURN_LANE_BACKGROUND)
    batch_2 = limiter.acquire_permit("m", 1, lane=TURN_LANE_BACKGROUND)
    chat = limiter.acquire_permit("m", 1)

    t_batch_1 = asyncio.create_task(_positions(batch_1))
    t_batch_2 = asyncio.create_task(_positions(batch_2))
    await _park(t_batch_1, t_batch_2)
    t_chat = asyncio.create_task(_positions(chat))
    await _park(t_chat)

    holder.release()
    assert await _settled(t_chat) == [0], "the conversation runs as soon as the model is free"
    assert not t_batch_1.done() and not t_batch_2.done()
    chat.release()
    assert await _settled(t_batch_1) == [0, 1, 0], "a batch that was first saw the conversation step in front"
    assert not t_batch_2.done()
    batch_1.release()
    assert await _settled(t_batch_2) == [1, 2, 1, 0], "batches keep their own arrival order"
    batch_2.release()
    assert limiter._gate("m", 1).in_use == 0


async def test_a_batch_turn_that_has_waited_long_enough_competes_with_new_conversations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ai_runtime, "_BACKGROUND_AGING_SECONDS", 0.05)
    limiter = ModelConcurrencyLimiter()
    holder = limiter.acquire_permit("m", 1)
    await _positions(holder)
    batch = limiter.acquire_permit("m", 1, lane=TURN_LANE_BACKGROUND)
    t_batch = asyncio.create_task(_positions(batch))
    await _park(t_batch)
    await asyncio.sleep(0.08)

    late_chat = limiter.acquire_permit("m", 1)
    t_chat = asyncio.create_task(_positions(late_chat))
    await _park(t_chat)

    holder.release()
    assert await _settled(t_batch) == [0], (
        "old enough to keep its place in front of a conversation that came later"
    )
    assert not t_chat.done(), "so the conversation that came later waits for it"
    batch.release()
    assert await _settled(t_chat) == [1, 0]
    late_chat.release()
    assert limiter._gate("m", 1).in_use == 0


async def test_the_lane_travels_in_the_context_and_tasks_copy_it() -> None:
    assert current_turn_lane() == TURN_LANE_INTERACTIVE
    assert enclosing_turn_lane() is None

    async def lane_when_started() -> str:
        return current_turn_lane()

    outside = asyncio.create_task(lane_when_started())
    with background_turn():
        assert current_turn_lane() == TURN_LANE_BACKGROUND
        inside = asyncio.create_task(lane_when_started())
        with turn_lane("custom"):
            assert current_turn_lane() == "custom"
        assert current_turn_lane() == TURN_LANE_BACKGROUND
    assert current_turn_lane() == TURN_LANE_INTERACTIVE

    assert await outside == TURN_LANE_INTERACTIVE
    assert await inside == TURN_LANE_BACKGROUND

    with running_turn(TURN_LANE_INTERACTIVE):
        assert enclosing_turn_lane() == TURN_LANE_INTERACTIVE
        with running_turn(TURN_LANE_BACKGROUND):
            assert enclosing_turn_lane() == TURN_LANE_BACKGROUND
        assert enclosing_turn_lane() == TURN_LANE_INTERACTIVE
    assert enclosing_turn_lane() is None


async def test_a_job_takes_the_lane_of_the_conversation_it_was_started_from() -> None:
    """A page starts a job and walks off — background. A conversation's tool starts one and the
    person is still there waiting on it — it follows that conversation's lane."""
    rt = SimpleNamespace(
        host=SimpleNamespace(
            entries=[
                SimpleNamespace(
                    id="com.example.jobs",
                    manifest=SimpleNamespace(ai_jobs=SimpleNamespace(driver="server")),
                )
            ]
        )
    )
    runner = plugin_ai_jobs.PluginAiJobRunner(rt)

    def start(job_id: str) -> None:
        runner.ensure(
            plugin_id="com.example.jobs",
            job_id=job_id,
            tenant_id="t-1",
            project_id="p-1",
            project_version_id="v-1",
            owner_id="u-1",
            owner_display_name="Tester",
        )

    start("from-page")
    with running_turn(TURN_LANE_INTERACTIVE):
        start("from-conversation")
    with running_turn(TURN_LANE_BACKGROUND):
        start("from-wakeup")

    lanes = {job_id: run.lane for (_pid, job_id), run in runner._runs.items()}
    assert lanes == {
        "from-page": TURN_LANE_BACKGROUND,
        "from-conversation": TURN_LANE_INTERACTIVE,
        "from-wakeup": TURN_LANE_BACKGROUND,
    }
    for run in runner._runs.values():
        if run.task is not None:
            run.task.cancel()
    await asyncio.sleep(0)


async def _wait_until_queue_has(gate: Any, length: int) -> None:
    for _ in range(500):
        if gate.queue_length() >= length:
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"queue never reached {length}: {gate.queue_length()}")


async def test_a_conversation_turn_runs_ahead_of_a_batch_job_at_the_same_model() -> None:
    """One slot, a real turn holding it, then a batch job and — later — someone's conversation."""
    markers = ("HOLDERMARK", "JOBMARK", "CHATMARK")
    call_order: list[str] = []
    holder_started = asyncio.Event()
    release_holder = asyncio.Event()
    calls = {"n": 0}

    async def _handler(request: httpx.Request) -> httpx.Response:
        body = json.dumps(json.loads(request.content), ensure_ascii=False)
        call_order.append(next(marker for marker in markers if marker in body))
        calls["n"] += 1
        if calls["n"] == 1:
            holder_started.set()
            await release_holder.wait()
        return _text_completion()

    runner = _gate_runner(_handler)
    holder, job, chat = [await runner.create_session(_gate_spec()) for _ in range(3)]
    try:
        t_holder = asyncio.create_task(_drive(holder, "HOLDERMARK"))
        await asyncio.wait_for(holder_started.wait(), timeout=10.0)
        gate = runner._concurrency_limiter._gate("gate-model", 1)

        async def drive_job() -> list[RuntimeEvent]:
            with background_turn():
                return await _drive(job, "JOBMARK")

        t_job = asyncio.create_task(drive_job())
        await _wait_until_queue_has(gate, 1)
        t_chat = asyncio.create_task(_drive(chat, "CHATMARK"))
        await _wait_until_queue_has(gate, 2)

        release_holder.set()
        holder_events, job_events, chat_events = await asyncio.gather(t_holder, t_job, t_chat)

        # The conversation was waited for; the batch job, already queued, waited for it (and once
        # the conversation was running it was next in line again).
        assert call_order == ["HOLDERMARK", "CHATMARK", "JOBMARK"]
        assert [evt.data["ahead"] for evt in chat_events if evt.type == "model.queued"] == [0]
        assert [evt.data["ahead"] for evt in job_events if evt.type == "model.queued"] == [0, 1, 0]
        assert not [evt for evt in holder_events if evt.type == "model.queued"]
    finally:
        release_holder.set()
        for session in (holder, job, chat):
            await session.close()
