from __future__ import annotations

import threading

import pytest

from wharttest_plugin_sdk import HostContext, NotificationEvent, NotificationQueue


def test_notification_event_normalizes_wire_contract() -> None:
    event = NotificationEvent(
        event=" run.finished ",
        instance_key="run:r-1",
        project_id="p-1",
        actor_id="u-1",
        target_id="r-1",
        target_name="回归冒烟",
        link_query="?run=RUN-1",
        facts={
            "status": "failed",
            "passed": 3,
            "ok": True,
            "nested": {"ignored": 1},
            "Bad-Key": "dropped",
            "long": "x" * 200,
        },
    )
    wire = event.to_wire()
    assert wire == {
        "event": "run.finished",
        "instanceKey": "run:r-1",
        "projectId": "p-1",
        "actorId": "u-1",
        "targetId": "r-1",
        "targetName": "回归冒烟",
        "linkQuery": "?run=RUN-1",
        "facts": {
            "status": "failed",
            "passed": "3",
            "ok": "true",
            "long": "x" * 120,
        },
    }


@pytest.mark.parametrize(
    "kwargs",
    [
        {"event": "Run.Finished", "instance_key": "run:1"},
        {"event": "run", "instance_key": "run:1"},
        {"event": "run.finished", "instance_key": "-bad"},
        {"event": "run.finished", "instance_key": "has space"},
        {"event": "run.finished", "instance_key": "run:1", "link_query": "run.finished?x=1"},
        {"event": "run.finished", "instance_key": "run:1", "link_query": "?a b"},
        {"event": "run.finished", "instance_key": "run:1", "link_query": "?a\\b"},
        {"event": "run.finished", "instance_key": "run:1", "project_id": "p" * 65},
        {"event": "run.finished", "instance_key": "run:1", "target_name": "n" * 501},
    ],
)
def test_notification_event_rejects_invalid_contract_fields(kwargs: dict) -> None:
    with pytest.raises(ValueError):
        NotificationEvent(**kwargs)


def test_notification_event_accepts_anchor_and_rejects_too_many_facts() -> None:
    assert NotificationEvent(event="run.finished", instance_key="run:1", link_query="#run").link_query == "#run"
    facts = {f"f{i}": i for i in range(13)}
    with pytest.raises(ValueError):
        NotificationEvent(event="run.finished", instance_key="run:1", facts=facts)


def test_notification_event_from_mapping_accepts_wire_and_snake_case() -> None:
    wire = NotificationEvent.from_mapping(
        {
            "event": "run.finished",
            "instanceKey": "run:2",
            "projectId": "p-1",
            "actorId": "u-1",
            "targetId": "r-2",
            "targetName": "Name",
            "linkQuery": "#done",
            "facts": {"status": "done"},
        }
    )
    snake = NotificationEvent.from_mapping(
        {
            "event": "run.finished",
            "instance_key": "run:2",
            "project_id": "p-1",
            "actor_id": "u-1",
            "target_id": "r-2",
            "target_name": "Name",
            "link_query": "#done",
            "facts": {"status": "done"},
        }
    )
    assert wire == snake
    assert wire.project_id == "p-1"


def test_notification_queue_emit_defaults_identity_from_host() -> None:
    host = HostContext(tenant_id="t-1", project_id="p-1", user_id="u-1", user_display_name="Tester")
    queue = NotificationQueue()
    queue.emit(
        "cases.generated",
        "gen:abc",
        host=host,
        target_name="5 条用例",
        facts={"accepted": 5, "rejected": 0},
    )
    events, dropped = queue.drain()
    assert dropped == 0
    assert events == [
        {
            "event": "cases.generated",
            "instanceKey": "gen:abc",
            "projectId": "p-1",
            "actorId": "u-1",
            "targetId": "",
            "targetName": "5 条用例",
            "linkQuery": "",
            "facts": {"accepted": "5", "rejected": "0"},
        }
    ]
    assert len(queue) == 0


def test_notification_queue_bounded_drops_oldest_and_counts_dropped() -> None:
    queue = NotificationQueue(capacity=2)
    for index in range(3):
        queue.put({"event": "run.finished", "instanceKey": f"run:{index}", "targetName": f"n{index}"})
    events, dropped = queue.drain()
    assert dropped == 1
    assert [event["instanceKey"] for event in events] == ["run:1", "run:2"]
    _, dropped_again = queue.drain()
    assert dropped_again == 0


def test_notification_queue_drain_respects_limit_and_byte_budget() -> None:
    queue = NotificationQueue()
    for index in range(105):
        queue.put({"event": "run.finished", "instanceKey": f"run:{index}"})
    events, _ = queue.drain(limit=500)
    assert len(events) == 100
    assert events[0]["instanceKey"] == "run:0"
    rest, _ = queue.drain()
    assert [event["instanceKey"] for event in rest] == [f"run:{index}" for index in range(100, 105)]

    budgeted = NotificationQueue()
    for index in range(2):
        budgeted.put(
            {
                "event": "run.finished",
                "instanceKey": f"run:{index}",
                "targetName": "x" * 100,
            }
        )
    first, _ = budgeted.drain(budget_bytes=10)
    assert len(first) == 1, "the first event is always handed out"
    second, _ = budgeted.drain(budget_bytes=10)
    assert len(second) == 1


def test_notification_queue_is_thread_safe() -> None:
    queue = NotificationQueue(capacity=1000)
    errors: list[BaseException] = []

    def producer(start: int) -> None:
        try:
            for index in range(50):
                queue.put({"event": "run.finished", "instanceKey": f"run:{start}-{index}"})
        except BaseException as exc:  # pragma: no cover - surfaced through the assertion below
            errors.append(exc)

    threads = [threading.Thread(target=producer, args=(batch,)) for batch in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    assert errors == []
    events, dropped = queue.drain(limit=100)
    assert len(events) == 100
    assert dropped == 0
