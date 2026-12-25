"""Regression tests for per-case Playwright trace retention (failed-case replay).

Covers the product path end to end without a real browser:
- engine: trace started per case context, kept for failed / errored (and cancelled) cases,
  discarded for successes, dropped with a warning when over the size backstop;
- worker/store: the trace zip lands in the artifact store (application/zip + filename) and is
  served back by artifacts/get with a valid zip header — small artifacts keep the legacy
  single-frame full-base64 response, large ones page out through offset/limit chunking;
- store: the artifacts.filename column migrates in place and old rows keep working;
- frontend: runs.js renders the download button only when traceArtifactId exists and the
  zh / en i18n dictionaries stay 1:1 paired.
"""

from __future__ import annotations

import base64
import importlib.util
import re
import sys
import threading
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
PLUGIN_DIR = REPO_ROOT / "bundled-plugins" / "ui-automation"
BACKEND_DIR = PLUGIN_DIR / "backend"  # 后端 worker 与同级模块在 backend/
# 新前端是 React + antd 工程（frontend/src）；旧 ui/ 原生 JS 已随重构删除。
UI_SRC = PLUGIN_DIR / "frontend" / "src"
RUN_DETAIL_TSX = UI_SRC / "pages" / "ui-automation" / "runs" / "RunDetail.tsx"
TRACE_TS = UI_SRC / "pages" / "ui-automation" / "runs" / "detail" / "trace.ts"
I18N_TS = UI_SRC / "i18n" / "index.ts"


def _load_modules() -> dict[str, Any]:
    """Load ui-automation modules under the shared sibling cache (one instance chain per process).

    Joining the same cache key as the bundled / hardening / whart_ui_engine sibling files keeps
    one module-instance chain per process: a private chain here would leave a plain-imported
    whart_ui_engine leftover bound to it, and the whart_ui_engine sibling\'s monkeypatches
    (applied to the shared chain\'s outbound) would silently miss the engine.
    """
    cache_key = "_wharttest_ui_automation_loaded"
    cached = sys.modules.get(cache_key)
    if cached is not None:
        if "whart_ui_engine" not in cached:
            # An older sibling built the cache before whart_ui_engine existed; its worker
            # plain-imported the module, so the leftover instance stays consistent with it.
            leftover = sys.modules.get("whart_ui_engine")
            if leftover is not None:
                cached["whart_ui_engine"] = leftover
        return cached  # type: ignore[return-value]
    prev_path = list(sys.path)
    saved: dict[str, Any] = {}
    names = (
        "redact",
        "outbound",
        "outbound_proxy",
        "store",
        "browser_engine",
        "ai_prompts",
        "script_export",
        "host_context",
        "whart_ui_engine",
        "worker",
    )
    for name in names:
        if name in sys.modules:
            saved[name] = sys.modules.pop(name)
    sys.path.insert(0, str(BACKEND_DIR))
    loaded: dict[str, Any] = {}
    try:
        for name in names:
            spec = importlib.util.spec_from_file_location(name, BACKEND_DIR / f"{name}.py")
            assert spec is not None and spec.loader is not None
            mod = importlib.util.module_from_spec(spec)
            sys.modules[name] = mod
            spec.loader.exec_module(mod)
            loaded[name] = mod
    finally:
        sys.path[:] = prev_path
        for name in names:
            sys.modules.pop(name, None)
        sys.modules.update(saved)
    sys.modules[cache_key] = loaded  # type: ignore[assignment]
    return loaded


_READY_ENGINE = {
    "ready": True,
    "playwrightInstalled": True,
    "browserReady": True,
    "browserSource": "system",
    "browserPath": "/fake/chrome",
    "hint": "",
}

_FAKE_TRACE_ZIP = b"PK\x03\x04fake-trace-bytes\x1a"


class FakeTracing:
    """Records start/stop calls; stop(path=...) writes the fake trace zip to disk."""

    def __init__(self, payload: bytes = _FAKE_TRACE_ZIP) -> None:
        self.starts: list[dict[str, Any]] = []
        self.stops: list[str | None] = []
        self._payload = payload

    def start(self, **kwargs: Any) -> None:
        self.starts.append(kwargs)

    def stop(self, path: str | None = None) -> None:
        self.stops.append(path)
        if path:
            Path(path).write_bytes(self._payload)


class FakePage:
    """A page whose goto either fails (AssertionError) or passes; optional cancel hook."""

    def __init__(self, *, fail: bool = False, on_goto: Any = None) -> None:
        self.fail = fail
        self.on_goto = on_goto
        self.url = ""

    def set_default_timeout(self, _ms: int) -> None:
        return None

    def goto(self, url: str, **_kwargs: Any) -> None:
        if self.on_goto is not None:
            self.on_goto(url)
        if self.fail:
            raise AssertionError("boom: element not found")
        self.url = url


def _fake_browser_factory(bag: dict[str, Any]):
    """Build a FakeBrowser whose per-case contexts carry a FakeTracing instance."""

    class FakeContext:
        def __init__(self, page: FakePage) -> None:
            self.page = page
            self.tracing = FakeTracing()
            bag["contexts"].append(self)

        def route(self, _pattern: str, _handler: Any) -> None:
            return None

        def new_page(self) -> FakePage:
            return self.page

        def close(self) -> None:
            bag["closed"] += 1

    class FakeBrowser:
        def __init__(self) -> None:
            self._n = 0

        def new_context(self, **_kwargs: Any) -> FakeContext:
            page = FakePage(fail=bag["failures"][self._n] if self._n < len(bag["failures"]) else False)
            if bag.get("on_goto") is not None:
                page.on_goto = bag["on_goto"]
            self._n += 1
            return FakeContext(page)

        def close(self) -> None:
            return None

    return FakeBrowser


class _FakePlaywright:
    def __init__(self, browser: Any) -> None:
        self._browser = browser

    def __enter__(self) -> Any:
        return SimpleNamespace(chromium=SimpleNamespace(launch=lambda **_kw: self._browser))

    def __exit__(self, *_exc: Any) -> None:
        return None


def _install_fake_playwright(monkeypatch: pytest.MonkeyPatch, browser: Any) -> None:
    fake_sync_api = SimpleNamespace(sync_playwright=lambda: _FakePlaywright(browser))
    monkeypatch.setitem(sys.modules, "playwright", SimpleNamespace(sync_api=fake_sync_api))
    monkeypatch.setitem(sys.modules, "playwright.sync_api", fake_sync_api)


@contextmanager
def _fake_proxy(_allowlist: Any, _block_log: Any, _guard: Any = None) -> Any:
    yield "http://127.0.0.1:9"


def _patch_engine(monkeypatch: pytest.MonkeyPatch, bag: dict[str, Any]) -> Any:
    mods = _load_modules()
    engine = mods["browser_engine"]
    monkeypatch.setattr(engine, "probe_engine_status", lambda _data_dir=None: dict(_READY_ENGINE))
    monkeypatch.setattr(engine, "enforcing_proxy", _fake_proxy)
    _install_fake_playwright(monkeypatch, _fake_browser_factory(bag)())
    return engine


def _case(case_id: str, code: str, name: str, steps: list[dict[str, Any]]) -> dict[str, Any]:
    return {"id": case_id, "code": code, "name": name, "steps": steps}


def _goto_step(no: int, url: str = "http://127.0.0.1:8080/") -> dict[str, Any]:
    return {"id": f"s{no}", "no": no, "name": "go", "action": "goto", "value": url}


def _run(engine: Any, cases: list[dict[str, Any]], trace_saver: Any, cancel_event: Any) -> tuple[Any, list[dict[str, Any]]]:
    status, results, _p, _f, _e, _s, _msg = engine.execute_cases_playwright(
        cases,
        environment={"baseUrl": "", "timeoutMs": 2000, "headless": True},
        element_map={},
        artifact_saver=lambda _raw: "",
        cancel_event=cancel_event,
        allowed_targets=["127.0.0.0/8"],
        trace_saver=trace_saver,
    )
    return status, results


# ---------- engine: trace lifecycle ----------


def test_failed_case_keeps_trace_and_success_discards(monkeypatch: pytest.MonkeyPatch) -> None:
    """Failure stores the trace zip; the successful case stops tracing without a path."""
    bag: dict[str, Any] = {"contexts": [], "closed": 0, "failures": [True, False]}
    engine = _patch_engine(monkeypatch, bag)
    saved: list[tuple[bytes, str]] = []

    def saver(src: Path, filename: str) -> str:
        # WHTEST-1410: the engine hands over the temp zip path; the saver streams it onward.
        saved.append((src.read_bytes(), filename))
        return f"art-trace-{len(saved)}"

    _status, results = _run(
        engine,
        [_case("c1", "C1", "case one", [_goto_step(1)]), _case("c2", "C2", "case two", [_goto_step(1)])],
        saver,
        threading.Event(),
    )
    assert len(bag["contexts"]) == 2
    # Tracing started for every executed case, with the agreed capture options and case title.
    assert [ctx.tracing.starts for ctx in bag["contexts"]] == [
        [{"screenshots": True, "snapshots": True, "sources": False, "title": "case one"}],
        [{"screenshots": True, "snapshots": True, "sources": False, "title": "case two"}],
    ]
    failed_row, passed_row = results[0], results[1]
    assert failed_row["status"] == "failed" and passed_row["status"] == "passed"
    # The failed case kept its trace; the passed case reports an empty id.
    assert failed_row["traceArtifactId"] == "art-trace-1"
    assert "traceArtifactId" in passed_row and passed_row["traceArtifactId"] == ""
    assert len(saved) == 1 and saved[0][0] == _FAKE_TRACE_ZIP
    assert re.fullmatch(r"trace-C1-\d{8}-\d{6}\.zip", saved[0][1]), saved[0][1]
    # stop(path=...) for the kept trace, stop() (discard) for the passed one.
    assert bag["contexts"][0].tracing.stops[0] is not None
    assert bag["contexts"][1].tracing.stops == [None]
    # The temp trace file behind the stored artifact is cleaned up.
    assert not Path(bag["contexts"][0].tracing.stops[0]).exists()


def test_cancelled_run_keeps_partial_trace_and_skipped_cases_report_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    """Cancel mid-case still persists what was captured; never-started cases stay empty."""
    bag: dict[str, Any] = {"contexts": [], "closed": 0, "failures": [], "on_goto": None}
    engine = _patch_engine(monkeypatch, bag)
    cancel = threading.Event()
    bag["on_goto"] = lambda _url: cancel.set()
    saved: list[tuple[bytes, str]] = []
    status, results = _run(
        engine,
        [
            _case("c1", "C1", "will cancel", [_goto_step(1), _goto_step(2)]),
            _case("c2", "C2", "never started", [_goto_step(1)]),
        ],
        lambda src, filename: (saved.append((src.read_bytes(), filename)), "art-trace-cancel")[1],
        cancel,
    )
    assert status == "cancelled"
    mid_row, skipped_row = results
    assert mid_row["status"] == "skipped" and mid_row["traceArtifactId"] == "art-trace-cancel"
    assert bag["contexts"][0].tracing.stops[0] is not None
    # The second case never got a context: empty trace id, no artifact.
    assert skipped_row["traceArtifactId"] == "" and len(bag["contexts"]) == 1
    assert len(saved) == 1


def test_oversized_trace_dropped_with_warning(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """A trace over the per-case backstop is dropped with a swept warning, no artifact."""
    bag: dict[str, Any] = {"contexts": [], "closed": 0, "failures": [True]}
    engine = _patch_engine(monkeypatch, bag)
    # 20MiB 口径由用户裁决 2026-12-13 放宽到 500MiB：分块取回解决了单帧取回限制，
    # 上限只作为存储兜底；丢弃 + warning 行为保持不变（这里用 monkeypatch 构造超限）。
    assert engine.MAX_TRACE_BYTES == 500 * 1024 * 1024
    monkeypatch.setattr(engine, "MAX_TRACE_BYTES", 8)
    saved: list[tuple[bytes, str]] = []
    _status, results = _run(
        engine,
        [_case("c1", "C1", "case one", [_goto_step(1)])],
        lambda src, filename: (saved.append((src.read_bytes(), filename)), "should-not-save")[1],
        threading.Event(),
    )
    assert results[0]["traceArtifactId"] == "" and saved == []
    err = capsys.readouterr().err
    assert "C1" in err and "已丢弃" in err
    # The engine still closed the context after giving up on the trace.
    assert bag["closed"] == 1


def test_trace_start_failure_never_breaks_the_case(monkeypatch: pytest.MonkeyPatch) -> None:
    """A context whose tracing.start explodes runs the case as before, with no trace id."""
    mods = _load_modules()
    engine = mods["browser_engine"]
    monkeypatch.setattr(engine, "probe_engine_status", lambda _data_dir=None: dict(_READY_ENGINE))
    monkeypatch.setattr(engine, "enforcing_proxy", _fake_proxy)

    class BrokenTracing:
        def start(self, **_kwargs: Any) -> None:
            raise RuntimeError("tracing unavailable")

        def stop(self, _path: str | None = None) -> None:
            raise RuntimeError("tracing unavailable")

    class Ctx:
        tracing = BrokenTracing()

        def route(self, _p: str, _h: Any) -> None:
            return None

        def new_page(self) -> Any:
            return FakePage()

        def close(self) -> None:
            return None

    class Browser:
        def new_context(self, **_kw: Any) -> Ctx:
            return Ctx()

        def close(self) -> None:
            return None

    _install_fake_playwright(monkeypatch, Browser())
    _status, results = _run(
        engine,
        [_case("c1", "C1", "case one", [_goto_step(1)])],
        lambda _src, _filename: "should-not-save",
        threading.Event(),
    )
    assert results[0]["status"] == "passed" and results[0]["traceArtifactId"] == ""


# ---------- worker + store: artifact roundtrip ----------


RUN_NODE = {"nodeId": "node-1", "name": "CI 测试机", "status": "online"}


def test_trace_zip_artifact_is_stored_and_served_as_zip(tmp_path: Path) -> None:
    """切片E 节点化后 trace 通道只剩产物库：入库的 trace zip 经 artifacts/get 原样回传真实 zip。

    （本地 playwright 执行线程已随节点化移除——引擎侧 trace 生成 / 大小预算在 browser_engine
    的引擎单测覆盖；这里钉 artifacts/get 的 zip 回传与归属口径。）
    """
    mods = _load_modules()
    store_mod, worker_mod = mods["store"], mods["worker"]
    rt = worker_mod.UiAutomationRuntime(store_mod.UiAutomationStore(tmp_path / "ua-trace"))
    host = {"tenantId": "t-1", "projectId": "p-ui", "userId": "u-1", "userDisplayName": "Alice"}
    run = rt.store.create_run(
        "t-1", "p-ui", "v-1",
        name="trace run", environment=None, node=None, case_ids=["c1"], suite_ids=[], total=1,
        headless=True, actor="u-1",
    )
    trace_id = rt.store.save_artifact(
        "t-1", "p-ui", _FAKE_TRACE_ZIP, run_id=run["id"], mime_type="application/zip", filename="trace-UIC-0001-20260101-000000.zip"
    )
    assert trace_id

    art = rt.handle_invoke("artifacts/get", {"_host": host, "artifactId": trace_id})
    assert art["ok"] is True, art
    assert art["mimeType"] == "application/zip"
    assert re.fullmatch(r"trace-UIC-\d+-\d{8}-\d{6}\.zip", art["filename"]), art["filename"]
    raw = base64.b64decode(art["dataBase64"])
    assert raw == _FAKE_TRACE_ZIP
    # zip 头合法（PK\x03\x04 local-file-header magic）。
    assert raw[:4] == b"PK\x03\x04"
    # Cross-project access stays denied like every other artifact.
    denied = rt.handle_invoke("artifacts/get", {"_host": {**host, "projectId": "p-other"}, "artifactId": trace_id})
    assert denied["ok"] is False and denied["code"] == "not_found"
    # The trace file lives under the run's artifact directory (cleaned up with the run).
    store = store_mod.UiAutomationStore(tmp_path / "ua-trace")
    with store._conn() as conn:
        art_row = conn.execute("SELECT run_id, mime_type, filename FROM artifacts WHERE id = ?", (trace_id,)).fetchone()
    assert art_row["run_id"] == run["id"] and art_row["mime_type"] == "application/zip"
    assert art_row["filename"] == art["filename"]


def test_artifacts_filename_column_migrates_and_roundtrips(tmp_path: Path) -> None:
    """A pre-trace database gains the filename column in place; old rows keep working."""
    mods = _load_modules()
    store_mod = mods["store"]
    import sqlite3

    data_dir = tmp_path / "ua-mig"
    data_dir.mkdir()
    conn = sqlite3.connect(str(data_dir / "ui_automation.sqlite3"))
    conn.execute(
        "CREATE TABLE artifacts (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, project_id TEXT NOT NULL, "
        "run_id TEXT NOT NULL DEFAULT '', mime_type TEXT NOT NULL DEFAULT 'image/jpeg', rel_path TEXT NOT NULL, "
        "size_bytes INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL)"
    )
    conn.execute(
        "INSERT INTO artifacts VALUES ('art-old', 't-1', 'p-ui', 'run-1', 'image/jpeg', 't/p/run-1/art-old.jpg', 3, '')"
    )
    conn.commit()
    conn.close()

    store = store_mod.UiAutomationStore(data_dir)
    with store._conn() as conn:
        old = conn.execute("SELECT filename, storage FROM artifacts WHERE id = 'art-old'").fetchone()
    assert old is not None and old["filename"] == ""
    # storage 列原地补齐：旧行全部按「文件产物」兼容读（历史实现本就 rel_path 落盘）。
    assert old["storage"] == store_mod.ARTIFACT_STORAGE_FILE

    zip_id = store.save_artifact(
        "t-1",
        "p-ui",
        _FAKE_TRACE_ZIP,
        run_id="run-2",
        mime_type="application/zip",
        filename="trace-UIC-0001-20260101-000000.zip",
        max_bytes=550 * 1024,
    )
    art = store.get_artifact("t-1", "p-ui", zip_id)
    assert art["filename"] == "trace-UIC-0001-20260101-000000.zip"
    assert art["mimeType"] == "application/zip" and art["bytes"] == _FAKE_TRACE_ZIP
    assert (store.artifacts_dir / "t-1" / "p-ui" / "run-2" / f"{zip_id}.zip").is_file()
    with store._conn() as conn:
        registered = conn.execute("SELECT storage FROM artifacts WHERE id = ?", (zip_id,)).fetchone()
    assert registered is not None and registered["storage"] == store_mod.ARTIFACT_STORAGE_FILE
    # Screenshots keep their budget and extension; a too-big save stays refused with "".
    shot_id = store.save_artifact("t-1", "p-ui", b"\xff\xd8\xff\xe0", mime_type="image/png")
    assert store.get_artifact("t-1", "p-ui", shot_id)["filename"] == ""
    assert store.save_artifact("t-1", "p-ui", b"x" * (550 * 1024 + 1)) == ""


# ---------- worker: chunked artifacts/get (large trace retrieval) ----------


def test_artifacts_get_small_artifact_keeps_single_frame_response(tmp_path: Path) -> None:
    """Without chunk params a <=640KB artifact keeps the legacy full-base64 response untouched."""
    mods = _load_modules()
    store_mod, worker_mod = mods["store"], mods["worker"]
    rt = worker_mod.UiAutomationRuntime(store_mod.UiAutomationStore(tmp_path / "ua-chunk-small"))
    host = {"tenantId": "t-1", "projectId": "p-ui", "userId": "u-1", "userDisplayName": "Alice"}
    art_id = rt.store.save_artifact(
        "t-1", "p-ui", _FAKE_TRACE_ZIP, run_id="run-1", mime_type="application/zip", filename="trace-small.zip"
    )
    art = rt.handle_invoke("artifacts/get", {"_host": host, "artifactId": art_id})
    assert art["ok"] is True, art
    # 旧路径零影响：结构逐键一致，一次给全。
    assert set(art.keys()) == {"ok", "id", "mimeType", "sizeBytes", "filename", "dataBase64"}
    assert base64.b64decode(art["dataBase64"]) == _FAKE_TRACE_ZIP
    assert art["mimeType"] == "application/zip" and art["filename"] == "trace-small.zip"
    assert art["sizeBytes"] == len(_FAKE_TRACE_ZIP)
    # 带 offset 的小产物也按统一分块语义读。
    page = rt.handle_invoke("artifacts/get", {"_host": host, "artifactId": art_id, "offset": 0, "limit": 4})
    assert page["ok"] is True and base64.b64decode(page["contentBase64"]) == _FAKE_TRACE_ZIP[:4]
    assert page["done"] is False and page["total"] == len(_FAKE_TRACE_ZIP)


def test_artifacts_get_large_artifact_probe_then_chunked_roundtrip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """3MB 量级 zip 全链路：save（trace 预算）→ 探针只回元信息 → 分块循环还原与原字节一致。"""
    mods = _load_modules()
    store_mod, worker_mod, engine = mods["store"], mods["worker"], mods["browser_engine"]
    monkeypatch.setattr(engine, "probe_engine_status", lambda _data_dir=None: dict(_READY_ENGINE))
    monkeypatch.setattr(engine, "enforcing_proxy", _fake_proxy)
    payload = b"PK\x03\x04" + bytes(range(256)) * 12288  # zip magic + 3 MiB 量级确定性内容
    rt = worker_mod.UiAutomationRuntime(store_mod.UiAutomationStore(tmp_path / "ua-chunk-large"))
    host = {"tenantId": "t-1", "projectId": "p-ui", "userId": "u-1", "userDisplayName": "Alice"}
    art_id = rt.store.save_artifact(
        "t-1",
        "p-ui",
        payload,
        run_id="run-2",
        mime_type="application/zip",
        filename="trace-UIC-0002-20260101-000000.zip",
        max_bytes=engine.MAX_TRACE_BYTES,
    )
    assert art_id
    head = rt.handle_invoke("artifacts/get", {"_host": host, "artifactId": art_id})
    assert head["ok"] is True, head
    # 探针响应不带 base64（单帧装不下），只回元信息供调用方循环分块。
    assert "dataBase64" not in head and head["chunked"] is True
    assert head["sizeBytes"] == len(payload) and head["filename"].endswith(".zip")
    chunks: list[bytes] = []
    offset = 0
    while offset < len(payload):
        page = rt.handle_invoke("artifacts/get", {"_host": host, "artifactId": art_id, "offset": offset})
        assert page["ok"] is True, page
        piece = base64.b64decode(page["contentBase64"])
        assert page["offset"] == offset and page["total"] == len(payload)
        assert len(piece) <= worker_mod.CHUNK_MAX_BYTES
        assert page["done"] is (offset + len(piece) >= len(payload))
        chunks.append(piece)
        offset += len(piece)
    # 6 × 512KB 整片 + 1 尾片：多片拼接与原字节逐字节一致。
    assert len(chunks) == 7 and len(chunks[-1]) == len(payload) - 6 * worker_mod.CHUNK_DEFAULT_BYTES
    assert b"".join(chunks) == payload
    assert chunks[0].startswith(b"PK\x03\x04")


def test_artifacts_get_chunk_limit_defaults_and_caps(tmp_path: Path) -> None:
    """limit 缺省 512KB；超上限值钳到 640KB（防单帧超限）；非法值退化为单片推进。"""
    mods = _load_modules()
    store_mod, worker_mod, engine = mods["store"], mods["worker"], mods["browser_engine"]
    payload = b"PK\x03\x04" + b"\xa5" * (2 * 1024 * 1024)
    rt = worker_mod.UiAutomationRuntime(store_mod.UiAutomationStore(tmp_path / "ua-chunk-cap"))
    host = {"tenantId": "t-1", "projectId": "p-ui", "userId": "u-1", "userDisplayName": "Alice"}
    art_id = rt.store.save_artifact(
        "t-1",
        "p-ui",
        payload,
        run_id="run-3",
        mime_type="application/zip",
        filename="trace-cap.zip",
        max_bytes=engine.MAX_TRACE_BYTES,
    )
    assert art_id
    default_page = rt.handle_invoke("artifacts/get", {"_host": host, "artifactId": art_id, "offset": 0})
    assert len(base64.b64decode(default_page["contentBase64"])) == worker_mod.CHUNK_DEFAULT_BYTES
    huge = rt.handle_invoke(
        "artifacts/get", {"_host": host, "artifactId": art_id, "offset": 0, "limit": 10 * 1024 * 1024}
    )
    assert len(base64.b64decode(huge["contentBase64"])) == worker_mod.CHUNK_MAX_BYTES
    tiny = rt.handle_invoke("artifacts/get", {"_host": host, "artifactId": art_id, "offset": 0, "limit": 0})
    assert len(base64.b64decode(tiny["contentBase64"])) == 1 and tiny["done"] is False


def test_artifacts_get_offset_out_of_range_reports_readable_error(tmp_path: Path) -> None:
    """offset 越界 / 负数 / 非整数都返回可读的 invalid_input 错误，不静默吞掉。"""
    mods = _load_modules()
    store_mod, worker_mod = mods["store"], mods["worker"]
    rt = worker_mod.UiAutomationRuntime(store_mod.UiAutomationStore(tmp_path / "ua-chunk-bad"))
    host = {"tenantId": "t-1", "projectId": "p-ui", "userId": "u-1", "userDisplayName": "Alice"}
    art_id = rt.store.save_artifact(
        "t-1", "p-ui", _FAKE_TRACE_ZIP, run_id="run-4", mime_type="application/zip", filename="trace-bad.zip"
    )
    for bad in (len(_FAKE_TRACE_ZIP), 10**9, -1):
        res = rt.handle_invoke("artifacts/get", {"_host": host, "artifactId": art_id, "offset": bad})
        assert res["ok"] is False and res["code"] == "invalid_input", res
        assert "偏移" in res["message"] and "越界" in res["message"]
        assert str(len(_FAKE_TRACE_ZIP)) in res["message"]
    res = rt.handle_invoke("artifacts/get", {"_host": host, "artifactId": art_id, "offset": "abc"})
    assert res["ok"] is False and res["code"] == "invalid_input" and "偏移" in res["message"]


# ---------- frontend source contract ----------


def test_runs_ui_trace_button_gating_download_and_i18n_pairing() -> None:
    """RunDetail renders the download only for traceArtifactId and both dictionaries pair 1:1."""
    detail = RUN_DETAIL_TSX.read_text(encoding="utf-8")
    trace_ts = TRACE_TS.read_text(encoding="utf-8")
    # The buttons (and their hint line) render only when traceArtifactId exists.
    assert detail.count("traceId ?") == 3
    assert "const traceId = c.traceArtifactId || '';" in detail
    # The trace actions sit before the diag button in the case head; AI diagnose is hidden
    # for whart-ui runs (React 版里按 isWhartUi 条件渲染)。
    assert detail.index("copy.runReplayTrace") < detail.index("copy.runDownloadTrace")
    assert detail.index("copy.runDownloadTrace") < detail.index("copy.runDiagnose")
    # The click goes through artifacts/get with a zip filename fallback, then host.download.
    assert "projectRead<TraceArtifactHead>('artifacts/get', { artifactId })" in trace_ts
    assert "'trace-' + artifactId + '.zip'" in trace_ts
    assert "copy.runTraceHint" in detail
    # 大 trace 分块下载：探针拿 size → 循环分片（limit 与 worker CHUNK_DEFAULT_BYTES 对齐）→
    # 每片 base64 还原字节拼接 → 重编 base64 交给 host.download。
    assert "export const TRACE_CHUNK_BYTES = 512 * 1024" in trace_ts
    assert "offset, limit: TRACE_CHUNK_BYTES" in trace_ts
    assert "res.contentBase64" in trace_ts and "res.done" in trace_ts
    assert "atob(" in trace_ts and "btoa(" in trace_ts
    # 宿主 host.download 单次 20 MiB 契约：超限 trace 不空跑循环，直接可读提示（zh/en 成对）。
    assert "export const TRACE_DOWNLOAD_MAX_BYTES = 20 * 1024 * 1024" in trace_ts
    assert "copy.runTraceTooLarge" in detail

    i18n = I18N_TS.read_text(encoding="utf-8")
    zh, en = i18n.split("const en: Copy = {", 1)
    for key in ("runDownloadTrace", "runTraceHint", "runTraceTooLarge"):
        assert re.search(rf"\b{key}:", zh) and re.search(rf"\b{key}:", en), key
    assert "下载 Trace" in zh and "Download trace" in en
    assert "npx playwright show-trace" in zh and "npx playwright show-trace" in en
    assert "https://trace.playwright.dev" in zh and "https://trace.playwright.dev" in en
    assert "下载 Trace" not in en


def test_runs_ui_replay_copy_link_and_bridge_token() -> None:
    """在线回放入口：无 iframe（沙箱禁 SW 是确定性的），只拼可复制的回放地址。"""
    detail = RUN_DETAIL_TSX.read_text(encoding="utf-8")
    trace_ts = TRACE_TS.read_text(encoding="utf-8")
    # 回放按钮与下载按钮并列，且同样只在 traceArtifactId 非空时渲染。
    assert "onOpenReplay(traceId)" in detail
    # 彻底无 iframe：沙箱禁 SW + 不透明 origin 带不上 Cookie，内嵌 viewer 必空白。
    assert "<iframe" not in detail and "ua-trace-frame" not in detail
    # 地址组装：viewer-prepare → viewer index.html?trace=<zip URL>（逐层编码）。
    assert "projectRead<{ viewerBase?: string; traceUrl?: string }>('trace/viewer-prepare', { artifactId })" in detail
    assert "buildTraceReplayUrl(origin, String(prep?.viewerBase || ''), String(prep?.traceUrl || ''))" in detail
    assert "return `${origin}${viewerBase}index.html?trace=${encodeURIComponent(zipUrl)}`;" in trace_ts
    assert "const zipUrl = `${origin}${traceUrl}`;" in trace_ts
    # WHTEST-1412：回放地址不再携带任何凭据——T2 桥令牌不进 URL（浏览器历史 / 访问日志 /
    # 剪贴板留痕面），新标签页与宿主同源，zip 直接走用户会话 Cookie。整个前端
    # （含 SDK 桥 public/bridge.js）都不再把令牌拼进 URL。
    all_frontend = "\n".join(
        path.read_text(encoding="utf-8")
        for path in sorted(UI_SRC.rglob("*")) + sorted((PLUGIN_DIR / "frontend" / "public").rglob("*"))
        if path.is_file()
    )
    assert "?bridge=" not in all_frontend
    assert "getBridgeToken" not in all_frontend
    # 复制地址（clipboard 失败回退 execCommand 的 textarea 兜底）。
    assert "navigator.clipboard.writeText" in trace_ts and "execCommand('copy')" in trace_ts
    assert "copy.runReplayCopy" in detail and "copy.runReplayCopied" in detail
    assert "copy.runReplayHint" in detail and "copy.runReplayUrlLabel" in detail
    assert "copy.runCloseReplay" in detail
    # 清单侧权限登记：worker 动作与 actionPermissions 不漂移（只读，project.view）。
    manifest = (PLUGIN_DIR / "wharttest.plugin.yaml").read_text(encoding="utf-8")
    assert "trace/viewer-prepare: project.view" in manifest
    i18n = I18N_TS.read_text(encoding="utf-8")
    zh, en = i18n.split("const en: Copy = {", 1)
    for key in (
        "runReplayTrace",
        "runReplayTitle",
        "runCloseReplay",
        "runReplayCopy",
        "runReplayCopied",
        "runReplayHint",
        "runReplayUrlLabel",
    ):
        assert re.search(rf"\b{key}:", zh) and re.search(rf"\b{key}:", en), key
    assert "在线回放" in zh and "Open trace viewer" in en
    assert "复制地址" in zh and "Copy URL" in en
    assert "已复制" in zh and "Copied" in en
    assert "关闭回放" in zh and "Close viewer" in en
    assert "在线回放" not in en and "复制地址" not in en


# ---------- worker: trace/viewer-prepare (在线回放) ----------


def _fake_viewer_source(tmp_path: Path) -> Path:
    source = tmp_path / "pw-driver-traceViewer"
    (source / "assets").mkdir(parents=True)
    (source / "index.html").write_text("<html>viewer</html>", encoding="utf-8")
    (source / "sw.bundle.js").write_text("//sw", encoding="utf-8")
    (source / "assets" / "app.js").write_text("//app", encoding="utf-8")
    return source


def test_trace_viewer_prepare_copies_assets_and_returns_relative_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """viewer-prepare：幂等复制 viewer 静态资源，只回相对路径（不含主机名）。"""
    mods = _load_modules()
    store_mod, worker_mod = mods["store"], mods["worker"]
    rt = worker_mod.UiAutomationRuntime(store_mod.UiAutomationStore(tmp_path / "ua-viewer"))
    host = {"tenantId": "t-1", "projectId": "p-ui", "userId": "u-1", "userDisplayName": "Alice"}
    art_id = rt.store.save_artifact(
        "t-1", "p-ui", _FAKE_TRACE_ZIP, run_id="run-1", mime_type="application/zip", filename="trace-UIC-0001-20260101-000000.zip"
    )
    source = _fake_viewer_source(tmp_path)
    monkeypatch.setattr(worker_mod, "trace_viewer_source", lambda: source)
    res = rt.handle_invoke("trace/viewer-prepare", {"_host": host, "artifactId": art_id})
    assert res["ok"] is True, res
    assert res["viewerBase"] == f"/api/v1/plugin-trace/{worker_mod.PLUGIN_ID}/viewer/"
    assert res["traceUrl"] == f"/api/v1/plugin-trace/{worker_mod.PLUGIN_ID}/artifact/{art_id}.zip"
    assert res["filename"] == "trace-UIC-0001-20260101-000000.zip"
    target = tmp_path / "ua-viewer" / worker_mod.TRACE_VIEWER_DIRNAME
    assert (target / "index.html").is_file() and (target / "assets" / "app.js").is_file()
    # 幂等：源内容原地变化（文件数不变）时再次调用不重复拷贝，已就绪的 viewer 不被打扰。
    (source / "index.html").write_text("<html>changed</html>", encoding="utf-8")
    res2 = rt.handle_invoke("trace/viewer-prepare", {"_host": host, "artifactId": art_id})
    assert res2["ok"] is True, res2
    assert (target / "index.html").read_text(encoding="utf-8") == "<html>viewer</html>"


def test_trace_viewer_prepare_gating_and_fail_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """只放行登记的 trace zip：截图/缺失/跨项目一律拒绝，驱动包缺 viewer 报可读错误。"""
    mods = _load_modules()
    store_mod, worker_mod = mods["store"], mods["worker"]
    rt = worker_mod.UiAutomationRuntime(store_mod.UiAutomationStore(tmp_path / "ua-vp-gate"))
    host = {"tenantId": "t-1", "projectId": "p-ui", "userId": "u-1", "userDisplayName": "Alice"}
    monkeypatch.setattr(worker_mod, "trace_viewer_source", lambda: _fake_viewer_source(tmp_path))
    # 截图（image/png）不是 trace：invalid_input。
    shot_id = rt.store.save_artifact("t-1", "p-ui", b"\x89PNG\r\n", run_id="run-1", mime_type="image/png")
    res = rt.handle_invoke("trace/viewer-prepare", {"_host": host, "artifactId": shot_id})
    assert res["ok"] is False and res["code"] == "invalid_input", res
    # 未登记 / 跨项目 id：与 artifacts/get 同口径 not_found，不泄露存在性。
    missing = rt.handle_invoke("trace/viewer-prepare", {"_host": host, "artifactId": "art-nope"})
    assert missing["ok"] is False and missing["code"] == "not_found"
    other_art = rt.store.save_artifact(
        "t-1", "p-other", _FAKE_TRACE_ZIP, run_id="run-9", mime_type="application/zip", filename="trace-other.zip"
    )
    other = rt.handle_invoke("trace/viewer-prepare", {"_host": host, "artifactId": other_art})
    assert other["ok"] is False and other["code"] == "not_found"
    # 本机 playwright 驱动包没有 viewer 静态资源：可读错误，不落盘。
    art_id = rt.store.save_artifact(
        "t-1", "p-ui", _FAKE_TRACE_ZIP, run_id="run-2", mime_type="application/zip", filename="trace-x.zip"
    )
    monkeypatch.setattr(worker_mod, "trace_viewer_source", lambda: None)
    failed = rt.handle_invoke("trace/viewer-prepare", {"_host": host, "artifactId": art_id})
    assert failed["ok"] is False and failed["code"] == "viewer_unavailable", failed
    assert not (tmp_path / "ua-vp-gate" / worker_mod.TRACE_VIEWER_DIRNAME).exists()


def test_sweep_secrets_covers_trace_warning(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """Environment secret values never appear in the oversize warning (sweep_secrets 口径)。"""
    bag: dict[str, Any] = {"contexts": [], "closed": 0, "failures": [True]}
    engine = _patch_engine(monkeypatch, bag)
    monkeypatch.setattr(engine, "MAX_TRACE_BYTES", 4)
    secret = "SuperSecret99!"
    _returned = engine.execute_cases_playwright(
        [_case("c1", "C1", "case one", [_goto_step(1)])],
        environment={"baseUrl": "", "timeoutMs": 2000, "headless": True, "variables": [{"key": "ADMIN_PASSWORD", "value": secret}]},
        element_map={},
        artifact_saver=lambda _raw: "",
        cancel_event=threading.Event(),
        allowed_targets=["127.0.0.0/8"],
        trace_saver=lambda _src, _filename: "should-not-save",
    )
    results = _returned[1]
    assert results[0]["traceArtifactId"] == ""
    err = capsys.readouterr().err
    assert "已丢弃" in err and secret not in err


# ---------- WHTEST-1410 / WHTEST-1412 回归：trace 流式落盘与分片取回、回放地址无凭据 ----------


def test_whattest_1410_trace_save_streams_without_full_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """引擎侧 trace 保存不再把 zip 整读进内存：stat 兜底 + 把临时文件路径交给 saver。

    回归钉法：全程禁用 ``Path.read_bytes``（旧实现正是靠它整读），保存链路仍要走通且
    入库内容与原始 trace 逐字节一致。
    """
    bag: dict[str, Any] = {"contexts": [], "closed": 0, "failures": [True]}
    engine = _patch_engine(monkeypatch, bag)

    real_read_bytes = Path.read_bytes

    def _no_full_read(self: Path) -> bytes:
        raise AssertionError("trace save must not read the whole zip into memory")

    monkeypatch.setattr(Path, "read_bytes", _no_full_read)
    saved: list[tuple[bytes, str]] = []

    def saver(src: Path, filename: str) -> str:
        # 引擎交来的是落盘临时文件；下游按块流式读取（这里用 open+read 模拟，不用 read_bytes）。
        with src.open("rb") as fh:
            saved.append((fh.read(), filename))
        return "art-trace-streamed"

    _status, results = _run(
        engine,
        [_case("c1", "C1", "case one", [_goto_step(1)])],
        saver,
        threading.Event(),
    )
    assert results[0]["status"] == "failed" and results[0]["traceArtifactId"] == "art-trace-streamed"
    assert len(saved) == 1 and saved[0][0] == _FAKE_TRACE_ZIP
    assert re.fullmatch(r"trace-C1-\d{8}-\d{6}\.zip", saved[0][1]), saved[0][1]
    # 引擎仍按上限丢弃超限 trace（stat 口径），此时也不发生整读。
    monkeypatch.setattr(engine, "MAX_TRACE_BYTES", 4)
    _status2, results2 = _run(
        engine,
        [_case("c2", "C2", "oversize", [_goto_step(1)])],
        saver,
        threading.Event(),
    )
    assert results2[0]["traceArtifactId"] == "" and len(saved) == 1
    monkeypatch.undo()
    assert Path.read_bytes is real_read_bytes


def test_whattest_1410_store_streams_artifact_file_and_refuses_oversize(tmp_path: Path) -> None:
    """save_artifact_from_file：按块流式入库、逐字节一致；超限 / 空文件整笔拒绝不落盘。"""
    mods = _load_modules()
    store_mod, engine = mods["store"], mods["browser_engine"]
    store = store_mod.UiAutomationStore(tmp_path / "ua-stream")
    payload = b"PK\x03\x04" + bytes(range(256)) * 12288  # 3 MiB 量级确定性内容
    src = tmp_path / "engine-trace.zip"
    src.write_bytes(payload)
    art_id = store.save_artifact_from_file(
        "t-1",
        "p-ui",
        src,
        run_id="run-1",
        mime_type="application/zip",
        filename="trace-UIC-0001-20260101-000000.zip",
        max_bytes=engine.MAX_TRACE_BYTES,
    )
    assert art_id
    art = store.get_artifact("t-1", "p-ui", art_id)
    assert art["bytes"] == payload and art["sizeBytes"] == len(payload)
    assert art["mimeType"] == "application/zip" and art["filename"].endswith(".zip")
    # 分片读与原字节一致（seek 只取所需区间）。
    assert store.get_artifact_slice("t-1", "p-ui", art_id, 0, 4)["bytes"] == payload[:4]
    assert store.get_artifact_slice("t-1", "p-ui", art_id, 1024, 7)["bytes"] == payload[1024:1031]
    meta = store.get_artifact_meta("t-1", "p-ui", art_id)
    assert meta["sizeBytes"] == len(payload) and "bytes" not in meta

    # 超限：整笔拒绝（""），目标目录无半截文件、无登记行。
    big = tmp_path / "too-big.zip"
    big.write_bytes(b"x" * (1024 * 1024))
    assert store.save_artifact_from_file(
        "t-1", "p-ui", big, run_id="run-2", mime_type="application/zip", max_bytes=1024
    ) == ""
    empty = tmp_path / "empty.zip"
    empty.write_bytes(b"")
    assert store.save_artifact_from_file(
        "t-1", "p-ui", empty, run_id="run-2", mime_type="application/zip"
    ) == ""
    leftovers = list((store.artifacts_dir / "t-1" / "p-ui" / "run-2").glob("*")) if (
        store.artifacts_dir / "t-1" / "p-ui" / "run-2"
    ).is_dir() else []
    assert leftovers == []
    with store._conn() as conn:
        rows = conn.execute("SELECT COUNT(*) AS n FROM artifacts WHERE run_id = 'run-2'").fetchone()
    assert rows is not None and rows["n"] == 0


def test_whattest_1410_chunked_fetch_reads_only_requested_slice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """artifacts/get 分片路径不再整文件读入内存：探针与分片全程禁 read_bytes 仍可取回。"""
    mods = _load_modules()
    store_mod, worker_mod = mods["store"], mods["worker"]
    rt = worker_mod.UiAutomationRuntime(store_mod.UiAutomationStore(tmp_path / "ua-slice-only"))
    host = {"tenantId": "t-1", "projectId": "p-ui", "userId": "u-1", "userDisplayName": "Alice"}
    payload = b"PK\x03\x04" + b"\xa5" * (2 * 1024 * 1024)
    art_id = rt.store.save_artifact(
        "t-1",
        "p-ui",
        payload,
        run_id="run-9",
        mime_type="application/zip",
        filename="trace-slice.zip",
        max_bytes=512 * 1024 * 1024,  # trace 级预算（> 640KB 才会走分片口径）
    )

    def _no_full_read(self: Path) -> bytes:
        raise AssertionError("chunked fetch must not read the whole artifact into memory")

    monkeypatch.setattr(Path, "read_bytes", _no_full_read)
    head = rt.handle_invoke("artifacts/get", {"_host": host, "artifactId": art_id})
    assert head["ok"] is True and head["chunked"] is True and "dataBase64" not in head
    assert head["sizeBytes"] == len(payload)
    page = rt.handle_invoke("artifacts/get", {"_host": host, "artifactId": art_id, "offset": 5, "limit": 9})
    assert page["ok"] is True
    assert base64.b64decode(page["contentBase64"]) == payload[5:14]
    assert page["done"] is False and page["total"] == len(payload)
    tail = rt.handle_invoke(
        "artifacts/get", {"_host": host, "artifactId": art_id, "offset": len(payload) - 3}
    )
    assert base64.b64decode(tail["contentBase64"]) == payload[-3:]
    assert tail["done"] is True


def test_whattest_1412_replay_url_carries_no_bridge_token() -> None:
    """回放地址不带任何凭据：桥令牌既不进 URL，也不再被本插件 UI 引用。"""
    trace_ts = TRACE_TS.read_text(encoding="utf-8")
    # zip 地址裸拼（无查询参数）；整条回放链路不再出现 ?bridge= 与 getBridgeToken 引用。
    assert "const zipUrl = `${origin}${traceUrl}`;" in trace_ts
    assert "?bridge=" not in trace_ts and "getBridgeToken" not in trace_ts
    # 新前端（React 源码 + SDK 桥）全局不再有令牌拼 URL 的旁路（WHTEST-1412 安全口径落地）。
    all_frontend = "\n".join(
        path.read_text(encoding="utf-8")
        for path in sorted(UI_SRC.rglob("*")) + sorted((PLUGIN_DIR / "frontend" / "public").rglob("*"))
        if path.is_file()
    )
    assert "?bridge=" not in all_frontend and "getBridgeToken" not in all_frontend
