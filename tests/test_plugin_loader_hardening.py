"""T0 loader 入口路径边界、sys.modules 归属逐出与坏 entry_point 容错回归。"""

from __future__ import annotations

import importlib.metadata
import logging
import sys
from pathlib import Path
from typing import Any

import pytest
from wharttest_contracts import Bundle, PluginManifest, Profile
from wharttest_kernel import Host, ManifestError, Plugin, PluginLoader

MANIFEST_TEMPLATE = """\
manifestVersion: 1
id: {plugin_id}
name: {plugin_id}
version: {version}
apiVersion: "1.x"
kind: module
tier: T0
distribution: binary
entry:
  python: "{entry}"
data:
  class: none
"""

_SHARED_PKG_INIT = """\
from sink import EVENTS

MARKER = {marker!r}


async def setup(ctx, config):
    EVENTS.append(MARKER)
"""


@pytest.fixture(autouse=True)
def _isolate_module_namespace() -> Any:
    """Keep plugin modules and the shared sink out of other test modules' namespace."""
    yield
    for name in list(sys.modules):
        if (
            name == "sink"
            or name == "shared_pkg"
            or name.startswith("shared_pkg.")
            or name.startswith("_wharttest_plugin_")
        ):
            sys.modules.pop(name, None)


def _write_manifest(directory: Path, plugin_id: str, entry: str, version: str = "1.0.0") -> None:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "wharttest.plugin.yaml").write_text(
        MANIFEST_TEMPLATE.format(plugin_id=plugin_id, entry=entry, version=version),
        encoding="utf-8",
    )


def _write_shared_pkg(directory: Path, marker: str, *, plugin_id: str) -> None:
    _write_manifest(directory, plugin_id, "shared_pkg:setup")
    pkg = directory / "shared_pkg"
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "__init__.py").write_text(_SHARED_PKG_INIT.format(marker=marker), encoding="utf-8")


def _write_sink(tmp_path: Path) -> None:
    (tmp_path / "sink.py").write_text("EVENTS: list[str] = []\n", encoding="utf-8")


@pytest.mark.parametrize(
    "entry",
    [
        "../outside:setup",
        "../../outside:setup",
        "/abs/path:setup",
        "a..b:setup",
        "a/b:setup",
        ":setup",
        ".hidden:setup",
        "mod.:setup",
    ],
)
def test_invalid_t0_entry_module_is_rejected(tmp_path: Path, entry: str) -> None:
    """Path traversal / absolute / malformed entry names must fail as ManifestError, not ImportError."""
    (tmp_path / "outside.py").write_text(
        "async def setup(ctx, config):\n    return None\n", encoding="utf-8"
    )
    plugin_dir = tmp_path / "plugin"
    _write_manifest(plugin_dir, "com.acme.evil", entry)

    with pytest.raises(ManifestError) as exc_info:
        PluginLoader().load_from_directory(plugin_dir)

    assert exc_info.value.code == "manifest_invalid"
    assert exc_info.value.plugin_id == "com.acme.evil"
    assert "Invalid T0 entry module" in exc_info.value.message


async def test_valid_single_file_plugin_still_loads(tmp_path: Path) -> None:
    plugin_dir = tmp_path / "plugin_ok"
    _write_manifest(plugin_dir, "com.acme.hello", "hello_plugin:HelloPlugin")
    (plugin_dir / "hello_plugin.py").write_text(
        'EVENTS: list[str] = []\n\n\n'
        "class HelloPlugin:\n"
        "    async def setup(self, ctx, config):\n"
        "        EVENTS.append('hello')\n",
        encoding="utf-8",
    )

    plugin = PluginLoader().load_from_directory(plugin_dir)

    assert plugin.manifest.id == "com.acme.hello"
    loaded = [
        module
        for name, module in list(sys.modules.items())
        if name.startswith("_wharttest_plugin_com_acme_hello")
    ]
    assert len(loaded) == 1
    await plugin.setup(None, {})
    assert loaded[0].EVENTS == ["hello"]


async def test_same_top_level_package_plugins_conflict_fail_closed_and_recover_after_evict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_sink(tmp_path)
    monkeypatch.syspath_prepend(str(tmp_path))
    plugin_a_dir = tmp_path / "plugin_a"
    plugin_b_dir = tmp_path / "plugin_b"
    _write_shared_pkg(plugin_a_dir, "A", plugin_id="com.acme.alpha")
    _write_shared_pkg(plugin_b_dir, "B", plugin_id="com.acme.beta")

    loader = PluginLoader()
    plugin_a = loader.load_from_directory(plugin_a_dir)
    module_a = sys.modules["shared_pkg"]
    assert module_a.MARKER == "A"

    # Cross-plugin top-level module collision fails closed instead of leaving A's modules masking B.
    with pytest.raises(ManifestError) as exc_info:
        loader.load_from_directory(plugin_b_dir)
    assert exc_info.value.plugin_id == "com.acme.beta"
    assert sys.modules["shared_pkg"] is module_a

    # Once A is evicted on disable/uninstall, B loads cleanly with its own shared_pkg module.
    loader.evict_plugin_modules(plugin_a_dir, plugin_a.manifest)
    plugin_b = loader.load_from_directory(plugin_b_dir)
    assert sys.modules["shared_pkg"].MARKER == "B"

    sink = sys.modules["sink"]
    await plugin_a.setup(None, {})
    await plugin_b.setup(None, {})
    assert sink.EVENTS == ["A", "B"]


async def test_same_directory_reload_picks_up_new_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_sink(tmp_path)
    monkeypatch.syspath_prepend(str(tmp_path))
    plugin_dir = tmp_path / "plugin_reload"
    _write_shared_pkg(plugin_dir, "v1", plugin_id="com.acme.reload")

    loader = PluginLoader()
    first = loader.load_from_directory(plugin_dir)
    assert sys.modules["shared_pkg"].MARKER == "v1"

    _write_shared_pkg(plugin_dir, "v2-hot", plugin_id="com.acme.reload")
    second = loader.load_from_directory(plugin_dir)

    assert sys.modules["shared_pkg"].MARKER == "v2-hot"
    sink = sys.modules["sink"]
    await first.setup(None, {})
    await second.setup(None, {})
    assert sink.EVENTS == ["v1", "v2-hot"]


class _FakeEntryPoint:
    def __init__(self, value: str, loader: Any) -> None:
        self.value = value
        self._loader = loader

    def load(self) -> Any:
        return self._loader()


def _noop_setup(ctx: Any, config: dict[str, Any]) -> None:
    return None


def test_discover_entry_points_skips_broken_entry_point(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def _boom() -> Any:
        raise ImportError("broken plugin distribution")

    good_plugin = Plugin(
        manifest=PluginManifest(id="com.acme.good", name="Good", version="1.0.0"),
        setup=_noop_setup,
    )
    fake_eps = [
        _FakeEntryPoint("broken = broken_dist:plugin", _boom),
        _FakeEntryPoint("good = good_dist:plugin", lambda: good_plugin),
        _FakeEntryPoint("junk = junk_dist:thing", object),
    ]

    def _entry_points(group: str) -> list[_FakeEntryPoint]:
        assert group == "wharttest.plugins"
        return fake_eps

    monkeypatch.setattr(importlib.metadata, "entry_points", _entry_points)
    with caplog.at_level(logging.WARNING, logger="wharttest_kernel.loader"):
        discovered = PluginLoader().discover_entry_points()

    assert list(discovered) == ["com.acme.good"]
    assert discovered["com.acme.good"] is good_plugin
    assert any("broken_dist:plugin" in record.getMessage() for record in caplog.records)


@pytest.mark.parametrize(
    "entry",
    [
        "wharttest_kernel.host:Host",
        "os.path:join",
        "missing_pkg.sub:setup",
        "hello_plugin:bad-attr",
    ],
)
def test_t0_dotted_entry_outside_plugin_dir_and_bad_attr_rejected(
    tmp_path: Path, entry: str
) -> None:
    plugin_dir = tmp_path / "plugin_outside"
    _write_manifest(plugin_dir, "com.acme.escape", entry)
    (plugin_dir / "hello_plugin.py").write_text("x = 1\n", encoding="utf-8")

    with pytest.raises(ManifestError) as exc_info:
        PluginLoader().load_from_directory(plugin_dir)
    assert exc_info.value.code == "manifest_invalid"


async def test_cross_plugin_duplicate_slot_id_raises_contribution_conflict(tmp_path: Path) -> None:
    slot_yaml = """manifestVersion: 1
id: {pid}
name: {pid}
version: 1.0.0
apiVersion: "1.x"
kind: ui
tier: T2
distribution: binary
data:
  class: none
client:
  runtime: iframe
  entry: index.html
  slots:
    - slot: page.route
      id: shared.page.id
      path: /{slug}
      contract: page.route@1
"""
    dir_a = tmp_path / "a"
    dir_b = tmp_path / "b"
    dir_a.mkdir()
    dir_b.mkdir()
    (dir_a / "wharttest.plugin.yaml").write_text(
        slot_yaml.format(pid="com.acme.slota", slug="slota"), encoding="utf-8"
    )
    (dir_a / "index.html").write_text("<div>A</div>", encoding="utf-8")
    (dir_b / "wharttest.plugin.yaml").write_text(
        slot_yaml.format(pid="com.acme.slotb", slug="slotb"), encoding="utf-8"
    )
    (dir_b / "index.html").write_text("<div>B</div>", encoding="utf-8")

    loader = PluginLoader()
    pa = loader.load_from_directory(dir_a)
    pb = loader.load_from_directory(dir_b)
    host = Host({"com.acme.slota": pa, "com.acme.slotb": pb})
    await host.load(Profile(name="dup-slot", bundles=[Bundle(id="com.acme.slota"), Bundle(id="com.acme.slotb")]))

    entries = {e.id: e for e in host.entries}
    assert entries["com.acme.slota"].state == "active"
    assert entries["com.acme.slotb"].state == "failed"
    assert "contribution_conflict" in entries["com.acme.slotb"].reason


async def test_t0_defer_unconditional_even_without_entry_and_non_attr_rejected(tmp_path: Path) -> None:
    # Missing entry + provides when not deferred -> ManifestError (never synthesizes placeholder dicts)
    no_entry_dir = tmp_path / "t0_no_entry"
    no_entry_dir.mkdir()
    (no_entry_dir / "wharttest.plugin.yaml").write_text(
        """manifestVersion: 1
id: com.acme.t0noentry
name: T0 No Entry
version: 1.0.0
apiVersion: "1.x"
kind: module
tier: T0
distribution: binary
provides:
  - demo.svc
data:
  class: none
""",
        encoding="utf-8",
    )
    loader = PluginLoader()
    with pytest.raises(ManifestError):
        loader.load_from_directory(no_entry_dir, defer_entry=False)

    # When deferred (e.g. disabled T0), even without entry.python it must stay deferred and never activate.
    deferred = loader.load_from_directory(no_entry_dir, defer_entry=True)
    assert deferred._deferred_entry is True
    host = Host({"com.acme.t0noentry": deferred})
    await host.load(Profile(name="defer", bundles=[Bundle(id="com.acme.t0noentry")]))
    entry = next(e for e in host.entries if e.id == "com.acme.t0noentry")
    assert entry.state == "failed"
    assert "demo.svc" not in host.services

    # Command-only T0 entry without python module:attr must raise ManifestError immediately
    bare_entry_dir = tmp_path / "t0_bare_entry"
    bare_entry_dir.mkdir()
    (bare_entry_dir / "wharttest.plugin.yaml").write_text(
        """manifestVersion: 1
id: com.acme.t0bare
name: T0 Bare
version: 1.0.0
apiVersion: "1.x"
kind: module
tier: T0
distribution: binary
entry:
  command: ["python", "worker.py"]
data:
  class: none
""",
        encoding="utf-8",
    )
    with pytest.raises(ManifestError):
        loader.load_from_directory(bare_entry_dir, defer_entry=True)


async def test_evict_synthetic_prefix_does_not_collide_between_hyphen_and_dot_ids(
    tmp_path: Path,
) -> None:
    loader = PluginLoader()
    dir_dot = tmp_path / "dot"
    dir_dash = tmp_path / "dash"
    _write_manifest(dir_dot, "com.acme.x", "single_mod:setup")
    _write_manifest(dir_dash, "com.acme-x", "single_mod:setup")
    for directory in (dir_dot, dir_dash):
        (directory / "single_mod.py").write_text(
            "async def setup(ctx, cfg):\n    return None\n", encoding="utf-8"
        )

    p_dot = loader.load_from_directory(dir_dot)
    p_dash = loader.load_from_directory(dir_dash)
    before = [k for k in sys.modules if k.startswith("_wharttest_plugin_com_acme_x_")]
    assert len(before) == 2

    loader.evict_plugin_modules(dir_dash, p_dash.manifest)
    after = [k for k in sys.modules if k.startswith("_wharttest_plugin_com_acme_x_")]
    assert len(after) == 1
    assert p_dot.manifest.id == "com.acme.x"


def test_discover_entry_points_isolates_callback_errors_and_instantiates_inside_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from contextlib import contextmanager

    active_scope: list[str] = []

    @contextmanager
    def _scope(key: str) -> Any:
        active_scope.append(key)
        try:
            yield
        finally:
            active_scope.pop()

    class _ClassPlugin:
        manifest = PluginManifest(id="com.acme.cls", name="Cls", version="1.0.0")

        def __init__(self) -> None:
            assert active_scope == ["cls_ep"]

        def setup(self, ctx: Any, cfg: dict[str, Any]) -> None:
            return None

    good_two = Plugin(
        manifest=PluginManifest(id="com.acme.two", name="Two", version="1.0.0"),
        setup=_noop_setup,
    )
    fake_eps = [
        _FakeEntryPoint("cls_ep = cls_dist:ClsPlugin", lambda: _ClassPlugin),
        _FakeEntryPoint("two_ep = two_dist:plugin", lambda: good_two),
    ]
    fake_eps[0].name = "cls_ep"  # type: ignore[attr-defined]
    fake_eps[1].name = "two_ep"  # type: ignore[attr-defined]

    monkeypatch.setattr(importlib.metadata, "entry_points", lambda group: fake_eps)

    def _flaky_on_loaded(ep_key: str, _plugin: Plugin) -> None:
        if ep_key == "cls_ep":
            raise RuntimeError("callback error should not abort discovery")

    discovered = PluginLoader().discover_entry_points(
        load_scope=_scope,
        on_loaded=_flaky_on_loaded,
    )
    assert set(discovered) == {"com.acme.cls", "com.acme.two"}
