"""WHTEST-1417：快速刷新并发拉取 composition 时同一（租户×用户×项目）只构建一次。

刷新风暴此前会让每个请求都各自执行整段同步构建，事件循环被按构建时长整段占住，
页面停留在启动加载态。现在同一键的并发请求合并成 single-flight，共享同一次构建
（shield 保证先行请求断开也不取消共享构建）。构建是内存内同步计算，留在事件循环
上执行——composition 会回填共享项目对象（get_project 回填 owner / members_count）
并写签名缓存，跨线程并发读写没有同步保护，不挪工作线程。
"""

from __future__ import annotations

import asyncio
import time
from pathlib import Path

import pytest
from wharttest_server.runtime import PlatformRuntime


async def _booted_runtime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> PlatformRuntime:
    """起一个带内核 host 的运行时：composition 构建依赖 host 与插件注册表。"""
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    monkeypatch.setenv("WHARTTEST_BUNDLED_PLUGINS_DIR", "none")
    rt = PlatformRuntime()
    await rt.start()
    return rt


@pytest.mark.asyncio
async def test_composition_async_coalesces_concurrent_builds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rt = await _booted_runtime(tmp_path, monkeypatch)

    calls = {"count": 0}
    original = rt.composition

    def counting_composition(**kwargs):
        calls["count"] += 1
        # 短暂停顿是在制造被测的并发场景（同一键的请求到达时构建仍在途），
        # 不是在等待外部任务。
        time.sleep(0.05)
        return original(**kwargs)

    monkeypatch.setattr(rt, "composition", counting_composition)

    results = await asyncio.gather(*(rt.composition_async() for _ in range(3)))
    assert calls["count"] == 1, calls
    assert all(item.etag == results[0].etag for item in results)


@pytest.mark.asyncio
async def test_composition_async_build_runs_off_event_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """构建在工作线程上执行：同步构建整段占住事件循环正是刷新风暴钉死加载态的原因。"""
    import threading

    rt = await _booted_runtime(tmp_path, monkeypatch)

    build_threads: set[int] = set()
    original = rt.composition

    def thread_recording_composition(**kwargs):
        build_threads.add(threading.get_ident())
        return original(**kwargs)

    monkeypatch.setattr(rt, "composition", thread_recording_composition)

    loop_thread_id = threading.get_ident()
    await rt.composition_async()
    assert build_threads and build_threads != {loop_thread_id}


@pytest.mark.asyncio
async def test_composition_async_shared_build_survives_caller_cancellation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """先到的请求被取消（模拟刷新把上一页请求打断），共享构建不取消，后到请求照常拿到结果。"""
    rt = await _booted_runtime(tmp_path, monkeypatch)

    calls = {"count": 0}
    original = rt.composition

    def counting_composition(**kwargs):
        calls["count"] += 1
        time.sleep(0.05)
        return original(**kwargs)

    monkeypatch.setattr(rt, "composition", counting_composition)

    first = asyncio.ensure_future(rt.composition_async())
    await asyncio.sleep(0)  # 让 first 进入构建
    first.cancel()
    try:
        await first
    except asyncio.CancelledError:
        pass
    result = await rt.composition_async()
    assert calls["count"] == 1, calls
    assert result.etag
