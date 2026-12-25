from __future__ import annotations

import os
from pathlib import Path

import pytest

from wharttest_plugin_sdk import ENV_DATA_DIR, plugin_data_dir


def test_plugin_data_dir_prefers_host_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    host_dir = tmp_path / "host-provided"
    monkeypatch.setenv(ENV_DATA_DIR, str(host_dir))
    resolved = plugin_data_dir(default=tmp_path / "fallback")
    assert resolved == host_dir.resolve()
    assert resolved.is_dir()


def test_plugin_data_dir_falls_back_and_creates_subdirectories(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv(ENV_DATA_DIR, raising=False)
    fallback = tmp_path / "fallback"
    base = plugin_data_dir(default=fallback)
    assert base == fallback.resolve()
    assert base.is_dir()

    nested = plugin_data_dir("artifacts", "run-1", default=fallback)
    assert nested == (fallback / "artifacts" / "run-1").resolve()
    assert nested.is_dir()


def test_plugin_data_dir_rejects_escaping_parts(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv(ENV_DATA_DIR, raising=False)
    with pytest.raises(ValueError):
        plugin_data_dir("..", "escape", default=tmp_path / "data")
    with pytest.raises(ValueError):
        plugin_data_dir(str(tmp_path / "absolute"), default=tmp_path / "data")


def test_plugin_data_dir_can_skip_creation(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv(ENV_DATA_DIR, raising=False)
    target = plugin_data_dir(default=tmp_path / "not-yet", create=False)
    assert target == (tmp_path / "not-yet").resolve()
    assert not target.exists()
    assert os.environ.get(ENV_DATA_DIR) is None
