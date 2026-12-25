"""Environment channels the host injects into T1 plugin worker processes.

The supervisor passes a minimal allow-listed environment: only the plugin data directory,
the per-plugin seal key and the standard runtime paths. This module owns the two
WHartTest-specific names so plugins share one source of truth.
"""

from __future__ import annotations

import os
from pathlib import Path

ENV_DATA_DIR = "WHARTTEST_PLUGIN_DATA_DIR"
ENV_SEAL_KEY = "WHARTTEST_PLUGIN_SEAL_KEY"
DEFAULT_DATA_DIR_NAME = ".wharttest_plugin_data"


def plugin_data_dir(
    *parts: str,
    default: str | os.PathLike[str] | None = None,
    create: bool = True,
) -> Path:
    """Resolve the plugin's writable data directory.

    Prefers ``WHARTTEST_PLUGIN_DATA_DIR`` (the only directory the host lets a worker write
    to), falling back to *default* or ``.wharttest_plugin_data`` under the current working
    directory for local development and unit tests. Extra *parts* are joined below that root
    and may not escape it through ``..`` or absolute paths.
    """
    raw = str(os.environ.get(ENV_DATA_DIR) or "").strip()
    if raw:
        base = Path(raw)
    elif default is not None:
        base = Path(default)
    else:
        base = Path.cwd() / DEFAULT_DATA_DIR_NAME
    base = base.expanduser().resolve()

    target = base
    if parts:
        relative = Path(*parts)
        if relative.is_absolute() or any(part == ".." for part in relative.parts):
            raise ValueError("plugin_data_dir parts must stay inside the plugin data directory")
        target = (base / relative).resolve()
        try:
            target.relative_to(base)
        except ValueError as exc:
            raise ValueError("plugin_data_dir parts must stay inside the plugin data directory") from exc

    if create:
        target.mkdir(parents=True, exist_ok=True)
    return target
