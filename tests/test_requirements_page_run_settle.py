"""转交回合结束后的占位行收口（requirements worker ``ai/page-run-settle``）。

插件页把 AI 拆分 / 评审 / 对照分析转交给对话执行时，先登记一行「进行中」占位（带 ``handoffPending`` 与
``progress.handoffId``），再 ``host.openChat``；回合里的任务工具认领它、续租、收尾回写终态。会话在
工具认领之前就结束（AI 对话面板里停止、模型出错、没调用工具、工具在校验阶段失败）时，此前没有任何
一方会碰那一行——「AI 拆解中 / AI 审核中」要等 150 秒租期，期间同范围再次发起被拒。

平台在转交会话的回合结束时调用这里（apps/server ``chat_handoff_settle``），按转交 id 收口：
- ``split_job``：删行（与拆解工具自己收尾同口径——「AI 拆解中」的唯一事实源就是这行）；
- 其余（``review_job`` / 对照家族）：回写终态 + 可读原因，页面读到终态即收敛；
- 回合正常结束时只收没人认领的占位（被工具认领过的行归工具收口）；
- 别的转交、别的发起人的占位不受影响。
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
REQ_BACKEND_DIR = REPO_ROOT / "bundled-plugins" / "requirements" / "backend"
REF = "handoff-3f2a1c4e-5b6d-4e7f-9a0b-1c2d3e4f5a6b"
STOPPED = "对话已停止，本次任务未完成，可重新发起。"


def _runtime(tmp_path: Path) -> tuple[Any, Any]:
    plugin_path = str(REQ_BACKEND_DIR)
    if plugin_path not in sys.path:
        sys.path.insert(0, plugin_path)
    import store as store_mod  # type: ignore[import-not-found]

    mod_name = "_wharttest_requirements_worker_page_run_settle"
    worker_mod = sys.modules.get(mod_name)
    if worker_mod is None:
        spec = importlib.util.spec_from_file_location(mod_name, REQ_BACKEND_DIR / "worker.py")
        assert spec is not None and spec.loader is not None
        worker_mod = importlib.util.module_from_spec(spec)
        sys.modules[mod_name] = worker_mod
        spec.loader.exec_module(worker_mod)
    store = store_mod.RequirementsStore(tmp_path / "data")
    return worker_mod.RequirementsRuntime(store), store_mod


def _host(user: str = "u-1") -> dict[str, str]:
    return {"tenantId": "t-1", "projectId": "p-1", "userId": user, "userDisplayName": user}


def _placeholder(rt: Any, host: dict[str, str], kind: str, run_key: str, handoff_id: str, **progress: Any) -> None:
    res = rt.handle_invoke(
        "ai/page-run-save",
        {
            "_host": host,
            "kind": kind,
            "runKey": run_key,
            "progress": {"handoffId": handoff_id, "handoffPending": True, **progress},
            "acquire": True,
        },
    )
    assert res["ok"] is True and res["busy"] is False, res


def _settle(rt: Any, host: dict[str, str], **over: Any) -> dict[str, Any]:
    return rt.handle_invoke(
        "ai/page-run-settle",
        {"_host": host, "handoffId": REF, "status": "cancelled", "error": STOPPED, **over},
    )


def _runs(rt: Any, host: dict[str, str]) -> dict[tuple[str, str], dict[str, Any]]:
    res = rt.handle_invoke("ai/page-runs", {"_host": host})
    assert res["ok"] is True, res
    return {(str(run["kind"]), str(run["runKey"])): run for run in res["runs"]}


def test_stopped_turn_ends_the_placeholders_of_that_handoff(tmp_path: Path) -> None:
    rt, _store = _runtime(tmp_path)
    host = _host()
    _placeholder(rt, host, "split_job", "doc-1:ver-1:all", REF, docName="登录")
    _placeholder(rt, host, "review_job", "review:doc-2", REF, docId="doc-2", dimensionIds=["d1"])
    # 同一发起人的其它占位：别的转交、以及没有转交引用的页面在途行（评审视图的心跳行）。
    _placeholder(rt, host, "split_job", "doc-3:ver-1:all", "handoff-other")
    heartbeat = rt.handle_invoke(
        "ai/page-run-save",
        {"_host": host, "kind": "doc_review", "runKey": "doc-2", "progress": {"tasks": []}},
    )
    assert heartbeat["ok"] is True

    assert _settle(rt, host) == {"ok": True, "settled": 2}

    runs = _runs(rt, host)
    # 拆解占位删行：「AI 拆解中」徽标的唯一事实源就是这行。
    assert ("split_job", "doc-1:ver-1:all") not in runs
    # 评审占位回写终态 + 可读原因：页面轮询读到即撤「评审中」并给出横幅；既有 progress（docId）保留。
    review = runs[("review_job", "review:doc-2")]
    assert review["status"] == "cancelled"
    assert review["progress"]["error"] == STOPPED
    assert review["progress"]["handoffPending"] is False
    assert review["progress"]["docId"] == "doc-2"
    assert review["progress"]["handoffId"] == REF
    # 不相干的行原样保留。
    assert runs[("split_job", "doc-3:ver-1:all")]["status"] == "running"
    assert runs[("doc_review", "doc-2")]["status"] == "running"


def test_done_turn_only_ends_placeholders_nobody_claimed(tmp_path: Path) -> None:
    """回合正常结束：被任务工具认领过的行归工具收口，平台只收没人认领的（模型没调工具 / 工具认领前就失败）。"""
    rt, _store = _runtime(tmp_path)
    host = _host()
    _placeholder(rt, host, "split_job", "doc-1:ver-1:all", REF)
    _placeholder(rt, host, "review_job", "review:doc-2", REF, docId="doc-2")
    claimed = rt.handle_invoke(
        "ai/page-run-save",
        {
            "_host": host,
            "kind": "review_job",
            "runKey": "review:doc-2",
            "progress": {"stage": "dimensions"},
            "acquire": True,
            "adoptHandoff": True,
        },
    )
    assert claimed["created"] is True

    assert _settle(rt, host, status="failed", error="对话已结束，但没有执行本次任务，可重新发起。", unadoptedOnly=True) == {
        "ok": True,
        "settled": 1,
    }
    runs = _runs(rt, host)
    assert ("split_job", "doc-1:ver-1:all") not in runs
    review = runs[("review_job", "review:doc-2")]
    assert review["status"] == "running"  # 已被工具认领：不动
    assert "error" not in review["progress"]

    # 停止 / 出错的回合没有「谁负责」的歧义（工具已经不在跑）：这一回合的占位一律收口。
    assert _settle(rt, host) == {"ok": True, "settled": 1}
    assert _runs(rt, host)[("review_job", "review:doc-2")]["status"] == "cancelled"


def test_settle_is_scoped_to_the_handoff_owner(tmp_path: Path) -> None:
    """占位行按发起人隔离，收口也是：别的用户（哪怕同名范围）的占位不被动。"""
    rt, _store = _runtime(tmp_path)
    _placeholder(rt, _host("u-1"), "split_job", "doc-1:ver-1:all", REF)
    assert _settle(rt, _host("u-2")) == {"ok": True, "settled": 0}
    assert ("split_job", "doc-1:ver-1:all") in _runs(rt, _host("u-1"))


def test_settle_without_matching_rows_and_with_bad_input(tmp_path: Path) -> None:
    rt, _store = _runtime(tmp_path)
    host = _host()
    # 没有对应的占位（工具已收口 / 页面已删行）：空操作，不报错——回合收尾钩子每次都会调。
    assert _settle(rt, host) == {"ok": True, "settled": 0}
    bad_status = rt.handle_invoke(
        "ai/page-run-settle", {"_host": host, "handoffId": REF, "status": "running"}
    )
    assert bad_status["ok"] is False and bad_status["code"] == "invalid_request"
    missing_ref = rt.handle_invoke(
        "ai/page-run-settle", {"_host": host, "status": "cancelled"}
    )
    assert missing_ref["ok"] is False and missing_ref["code"] == "invalid_request"
