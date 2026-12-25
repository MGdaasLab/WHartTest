"""本地插件并发安装串行化回归（同版本重传 / 不同版本并发）。

未验签 T0 不再允许安装（见 test_local_plugin_install.py），因此本文件只保留安装事务
串行化的用例：解压 / 验签 / 换目录 / meta.json 读-改-写 / 内存状态变更必须按插件 ID
串行，否则两个请求会交错 swap 版本目录、互相覆盖 meta.json 的 versions / installRecords。
"""

from __future__ import annotations

import asyncio
import io
import json
import zipfile
from pathlib import Path

from wharttest_server.runtime import PlatformRuntime

RACE_PLUGIN_ID = "com.acme.race-probe"


def _make_zip(files: dict[str, bytes | str]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for path, content in files.items():
            raw = content.encode("utf-8") if isinstance(content, str) else content
            zf.writestr(path, raw)
    return buf.getvalue()


def _race_manifest(version: str) -> str:
    return f"""manifestVersion: 1
id: {RACE_PLUGIN_ID}
name: Race Probe
version: {version}
apiVersion: "1.x"
kind: ui
tier: T2
distribution: binary
description: 并发安装串行化探针 v{version}
permissions:
  - project.view
data:
  class: none
client:
  runtime: iframe
  entry: index.html
  sdk: "^2.0"
  slots:
    - slot: nav.item
      id: race-probe.nav
      label: Race Probe
      order: 70
      path: /race-probe
      permission: project.view
      contract: nav.item@1
"""


def _race_archive(version: str, marker: str) -> bytes:
    return _make_zip(
        {
            "package/wharttest.plugin.yaml": _race_manifest(version),
            "package/index.html": (
                f"<!doctype html><html><body><div id='probe'>{marker}</div></body></html>"
            ),
        }
    )


def _version_dirs(plugins_root: Path, plugin_id: str = RACE_PLUGIN_ID) -> list[str]:
    versions_dir = plugins_root / plugin_id / "versions"
    if not versions_dir.is_dir():
        return []
    return sorted(
        p.name for p in versions_dir.iterdir() if p.is_dir() and not p.name.startswith(".")
    )


def _transient_dirs(plugins_root: Path) -> list[str]:
    if not plugins_root.is_dir():
        return []
    return [
        str(path.relative_to(plugins_root))
        for path in plugins_root.rglob("*")
        if path.name.startswith(".rollback-") or path.name.startswith(".staging-")
    ]


def _assert_consistent_meta(plugins_root: Path, *, expected_versions: list[str]) -> None:
    meta_path = plugins_root / RACE_PLUGIN_ID / "meta.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    versions_dir = plugins_root / RACE_PLUGIN_ID / "versions"
    assert (versions_dir / str(meta["activeVersion"])).is_dir(), meta
    assert meta["activeVersion"] in expected_versions, meta
    assert sorted(meta["versions"]) == expected_versions, meta
    assert set(meta["installRecords"]) == set(expected_versions), meta
    assert _version_dirs(plugins_root) == expected_versions
    assert _transient_dirs(plugins_root) == []


async def test_concurrent_same_version_reupload_serializes(tmp_path: Path) -> None:
    plugins_root = tmp_path / "plugins"
    rt = PlatformRuntime(plugins_dir=plugins_root)

    results = await asyncio.gather(
        rt.install_offline_archive("race-probe-1.0.0-a.zip", _race_archive("1.0.0", "first")),
        rt.install_offline_archive("race-probe-1.0.0-b.zip", _race_archive("1.0.0", "second")),
    )

    assert all(r["pluginId"] == RACE_PLUGIN_ID for r in results)
    # 同版本只留一个版本目录：两个并发重传不允许交错换目录或留下备份 / 暂存残留。
    _assert_consistent_meta(plugins_root, expected_versions=["1.0.0"])
    assert len(list((plugins_root / RACE_PLUGIN_ID / "versions").iterdir())) == 1


async def test_concurrent_different_version_uploads_serialize(tmp_path: Path) -> None:
    plugins_root = tmp_path / "plugins"
    rt = PlatformRuntime(plugins_dir=plugins_root)

    tasks = [
        asyncio.ensure_future(rt.install_offline_archive("race-probe-1.0.0.zip", _race_archive("1.0.0", "v1"))),
        asyncio.ensure_future(rt.install_offline_archive("race-probe-2.0.0.zip", _race_archive("2.0.0", "v2"))),
    ]
    # 完成顺序不定：以「最后完成的那个版本」为准断言 activeVersion，不能硬编码 2.0.0。
    results: list[dict[str, object]] = []
    last_version = ""
    for future in asyncio.as_completed(tasks):
        result = await future
        results.append(result)
        last_version = str(result["version"])

    assert {r["version"] for r in results} == {"1.0.0", "2.0.0"}
    # 两个版本都落盘，activeVersion 必须等于最后完成的版本，且 meta.json 的 versions
    # 不能丢掉先落盘的那个版本（并发下原本会互相覆盖）。
    _assert_consistent_meta(plugins_root, expected_versions=["1.0.0", "2.0.0"])
    meta = json.loads(
        (plugins_root / RACE_PLUGIN_ID / "meta.json").read_text(encoding="utf-8")
    )
    assert meta["activeVersion"] == last_version
