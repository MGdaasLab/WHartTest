"""Trust policy, entry command validation, and defense-in-depth runtime sandbox for T1 plugin drafts.

Security invariants (WHTEST-506 / WHTEST-576 / WHTEST-577 / WHTEST-578):
- Draft validation and installation share a single fail-closed trust decision (`evaluate_draft_trust_policy`)
  so builtin IDs, non-T1/T2 tiers, non-`none` data classes, and signed-package downgrade attempts
  are rejected *before* any T1 worker process is spawned.
- AI-generated T1 drafts may only execute Python scripts or `-m` modules inside `draft_dir`
  (`resolve_draft_t1_python_target`); arbitrary OS binaries (`sh`, `bash`, `curl`) and code-injection
  flags (`-c`, `-i`) are rejected statically.
- T1 smoke tests run in an isolated Python (`-I`) subprocess with an ephemeral `HOME`/`TMPDIR`,
  POSIX resource caps (`RLIMIT_CPU`/`RLIMIT_FSIZE`/`RLIMIT_CORE`), Linux `PR_SET_NO_NEW_PRIVS`
  when available, zero live `DataStore` access, C-extension escape neutralization (`_posixsubprocess`
  `fork_exec` poisoning, `_gdbm`/`_dbm` import block, `sqlite3.connect` path confining, wrapped
  `_imp.create_dynamic`/`_imp.create_builtin`, and PEP 578 `'import'` audit-hook enforcement on
  dotted module basenames plus `trusted_native_roots` shared-object origins), and an unremovable
  PEP 578 `sys.addaudithook`.
- Drafts run in a second-stage interpreter (re-exec after `PR_SET_NO_NEW_PRIVS`) that never loads
  `_ctypes`; `ctypes` is a deny-all placeholder and any attempt to load `_ctypes` under a dotted
  or renamed alias is blocked before `dlopen` so no native function pointer type exists in memory
  (WHTEST-621 / WHTEST-645). Audit-hook path checks never call `__fspath__` twice (WHTEST-622).
  Note: this is an application-layer Python runtime sandbox for pre-install
  validation (after mandatory user approval), not a kernel container/VM boundary.
"""

from __future__ import annotations

import re
import tempfile
from collections.abc import Collection, Mapping, Sequence
from pathlib import Path
from typing import Any, Literal

from wharttest_contracts import PluginManifest
from wharttest_kernel.errors import ManifestError

_MODULE_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]*\Z")

_SMOKE_BOOTSTRAP_TEMPLATE = """from __future__ import annotations

import os
import runpy
import sys
import threading

DRAFT_DIR = __DRAFT_DIR__
HOME_DIR = __HOME_DIR__
TMP_DIR = __TMP_DIR__
RUNNER_DIR = __RUNNER_DIR__
TARGET_KIND = __TARGET_KIND__
TARGET_VALUE = __TARGET_VALUE__
EXTRA_ARGS = __EXTRA_ARGS__


def _apply_rlimits() -> None:
    try:
        import resource
    except ImportError:
        return
    limits = (
        (getattr(resource, "RLIMIT_CORE", None), 0),
        (getattr(resource, "RLIMIT_CPU", None), 5),
        (getattr(resource, "RLIMIT_FSIZE", None), 4 * 1024 * 1024),
    )
    for res_id, soft_cap in limits:
        if res_id is None:
            continue
        try:
            _cur_soft, cur_hard = resource.getrlimit(res_id)
            hard = soft_cap if cur_hard == resource.RLIM_INFINITY else min(cur_hard, soft_cap)
            soft = min(soft_cap, hard)
            resource.setrlimit(res_id, (soft, hard))
        except (OSError, ValueError):
            # Container hard limits may already be stricter or disallow raising/lowering.
            pass


STAGE2_FLAG = "--wharttest-sandbox-stage2"


def _apply_no_new_privs_and_reexec() -> None:
    # prctl 只能经 ctypes 调用，而 ctypes 一旦在本进程加载，其函数指针类型就能经
    # __subclasses__() / gc 被草稿重新拿到并以裸地址调用任意原生函数（WHTEST-621）。
    # 所以在这里设置 NO_NEW_PRIVS（execve 后依然生效）后立即 execv 成一个从未加载 _ctypes 的
    # 干净解释器，草稿只在第二阶段运行。
    if sys.platform != "linux":
        return
    try:
        import ctypes

        libc = ctypes.CDLL("libc.so.6")
        # PR_SET_NO_NEW_PRIVS = 38 prevents setuid/file-capability privilege escalation.
        libc.prctl(38, 1, 0, 0, 0)
    except Exception:
        pass
    if "_ctypes" not in sys.modules and "ctypes" not in sys.modules:
        return
    executable = sys.executable
    if not executable:
        raise SystemExit("T1 草稿冒烟沙箱无法定位 Python 解释器，拒绝在已加载 ctypes 的进程中运行草稿")
    os.execv(executable, [executable, "-I", "-u", os.path.abspath(__file__), STAGE2_FLAG])


def _blocked_fork_exec(*_args: object, **_kwargs: object) -> object:
    raise PermissionError("T1 草稿冒烟沙箱禁止通过 _posixsubprocess 创建子进程")


def _neutralize_c_escapes() -> None:
    try:
        import _posixsubprocess  # type: ignore[import-not-found]

        _posixsubprocess.fork_exec = _blocked_fork_exec
    except ImportError:
        pass
    for attr in (
        "fork",
        "forkpty",
        "system",
        "popen",
        "posix_spawn",
        "posix_spawnp",
        "execv",
        "execve",
        "execvp",
        "execvpe",
        "execl",
        "execle",
        "execlp",
        "execlpe",
        "spawnl",
        "spawnle",
        "spawnlp",
        "spawnlpe",
        "spawnv",
        "spawnve",
        "spawnvp",
        "spawnvpe",
    ):
        if hasattr(os, attr):
            setattr(os, attr, _blocked_fork_exec)


def _install_sandbox() -> str:
    # 第二阶段解释器从未加载 _ctypes：草稿看到的 ctypes 只是一个任何属性访问都拒绝的占位模块，
    # 内存里不存在任何 ctypes 函数指针类型可供 __subclasses__() / gc 重建原生调用（WHTEST-621）。
    # sqlite3 仍在挂审计钩子前预导入，以便统一包装 sqlite3 / dbapi2 / _sqlite3 的连接入口。
    import _imp
    import _sqlite3 as _c_sqlite3  # type: ignore[import-not-found]
    import importlib.machinery as _machinery
    import pathlib as _pathlib
    import sqlite3 as _py_sqlite3
    import sqlite3.dbapi2 as _dbapi2_sqlite3
    import types as _types

    draft_root = os.path.realpath(DRAFT_DIR)
    home_root = os.path.realpath(HOME_DIR)
    tmp_root = os.path.realpath(TMP_DIR)
    runner_root = os.path.realpath(RUNNER_DIR)

    write_roots = (home_root, tmp_root)
    untrusted_native_roots = (draft_root, home_root, tmp_root, runner_root)
    raw_read_roots = [
        draft_root,
        home_root,
        tmp_root,
        runner_root,
        os.path.join(sys.prefix, "lib"),
        os.path.join(sys.base_prefix, "lib"),
        os.path.join(sys.prefix, "Lib"),
        os.path.join(sys.base_prefix, "Lib"),
        os.path.join(sys.prefix, "DLLs"),
        os.path.join(sys.base_prefix, "DLLs"),
        *[p for p in sys.path if p],
    ]
    seen_roots: list[str] = []
    for candidate in raw_read_roots:
        if not candidate:
            continue
        real = os.path.realpath(candidate)
        if real not in seen_roots and os.path.exists(real):
            seen_roots.append(real)
    read_roots = tuple(seen_roots)

    raw_native_roots = [
        sys.prefix,
        sys.base_prefix,
        "/lib",
        "/lib64",
        "/usr/lib",
        "/usr/lib64",
        "/usr/local/lib",
        *[
            p
            for p in sys.path
            if p and not os.path.realpath(p).startswith(draft_root)
        ],
    ]
    seen_native: list[str] = []
    for candidate in raw_native_roots:
        if not candidate:
            continue
        real = os.path.realpath(candidate)
        if (
            real not in seen_native
            and os.path.exists(real)
            and not any(real == u or real.startswith(u + os.sep) for u in untrusted_native_roots)
        ):
            seen_native.append(real)
    trusted_native_roots = tuple(seen_native)

    exact_read_files = frozenset({"/dev/null", "/dev/urandom", "/dev/random", "/etc/localtime", "/etc/ld.so.cache"})
    forbidden_roots = ("/proc", "/sys")
    write_flags = (
        os.O_WRONLY
        | os.O_RDWR
        | os.O_CREAT
        | os.O_TRUNC
        | os.O_APPEND
    )
    blocked_net_events = frozenset(
        {
            "socket.connect",
            "socket.bind",
            "socket.sendto",
            "socket.sendmsg",
            "socket.getaddrinfo",
            "socket.getnameinfo",
            "socket.gethostbyname",
            "socket.gethostbyaddr",
            "urllib.Request",
            "http.client.connect",
            "http.client.send",
            "ftplib.connect",
            "smtplib.connect",
            "poplib.connect",
            "imaplib.connect",
            "nntplib.connect",
            "telnetlib.Telnet.__init__",
        }
    )
    blocked_exec_events = frozenset(
        {
            "subprocess.Popen",
            "os.system",
            "os.exec",
            "os.posix_spawn",
            "os.posix_spawnp",
            "os.fork",
            "os.forkpty",
            "os.spawn",
            "os.kill",
            "os.killpg",
            "pty.spawn",
        }
    )
    blocked_ctypes_events = frozenset(
        {
            "ctypes.dlopen",
            "ctypes.dlsym",
            "ctypes.dlsym/handle",
            "ctypes.cdata",
            "ctypes.cdata/buffer",
            "ctypes.call_function",
            "ctypes.addressof",
            "ctypes.string_at",
            "ctypes.wstring_at",
            "ctypes.set_exception",
        }
    )
    blocked_imports = frozenset(
        {"_gdbm", "_dbm", "dbm.gnu", "dbm.ndbm", "pty", "ctypes", "_ctypes", "_ctypes_test", "_sqlite3"}
    )
    # 按扩展模块名的最后一段与动态库基名判定：PyInit 符号只取最后一段，'pkg._ctypes' 也能初始化真实 _ctypes（WHTEST-645）。
    blocked_native_basenames = frozenset(
        {"_posixsubprocess", "_ctypes", "_ctypes_test", "_sqlite3", "_gdbm", "_dbm"}
    )
    ext_suffixes = tuple(
        s.lower()
        for s in {
            *getattr(_machinery, "EXTENSION_SUFFIXES", ()),
            ".so",
            ".pyd",
            ".dll",
            ".dylib",
        }
        if isinstance(s, str) and s
    )
    single_mut_events = frozenset(
        {
            "os.remove",
            "os.unlink",
            "os.rmdir",
            "os.mkdir",
            "os.chmod",
            "os.chown",
            "os.truncate",
            "shutil.rmtree",
        }
    )
    dir_read_events = frozenset({"os.listdir", "os.scandir", "os.readlink", "glob.glob"})
    realpath = os.path.realpath
    fspath = os.fspath
    sep = os.sep
    tls = threading.local()

    def _within(target: str, roots: tuple[str, ...]) -> bool:
        for root in roots:
            if target == root or target.startswith(root + sep):
                return True
        return False

    def _forbidden(target: str) -> bool:
        for bad in forbidden_roots:
            if target == bad or target.startswith(bad + "/"):
                return True
        return False

    # 路径参数的 TOCTOU（WHTEST-622）：C 层先把路径对象转换成字符串再触发审计（或反之），
    # 审计钩子若再调用一次 __fspath__，恶意对象可以两次返回不同的值。钩子因此只信任
    # 精确的 str / bytes，以及方法未被替换的标准库 pathlib 对象（其字符串缓存在 _str 槽位里，
    # 读取槽位不执行任何草稿代码，且 C 层随后的转换必然命中同一份缓存）。
    _pure_path = _pathlib.PurePath
    _pathlib_types = frozenset(
        t
        for t in (
            _pathlib.PurePath,
            _pathlib.PurePosixPath,
            _pathlib.PureWindowsPath,
            _pathlib.Path,
            getattr(_pathlib, "PosixPath", None),
            getattr(_pathlib, "WindowsPath", None),
        )
        if t is not None
    )
    _pathlib_orig = {
        name: _pure_path.__dict__.get(name) for name in ("__fspath__", "__str__", "_str")
    }
    _str_slot = _pathlib_orig["_str"]
    _orig_pathlib_str = _pathlib_orig["__str__"]
    _pathlib_trustable = all(_pathlib_orig.values()) and type(_str_slot).__name__ == "member_descriptor"

    def _mro_lookup(cls: type, name: str) -> object:
        for klass in cls.__mro__:
            if name in klass.__dict__:
                return klass.__dict__[name]
        return None

    def _safe_fspath(raw: object) -> str | None:
        raw_type = type(raw)
        if raw_type is str:
            return raw  # type: ignore[return-value]
        if raw_type is bytes:
            return os.fsdecode(raw)  # type: ignore[arg-type]
        if not _pathlib_trustable or raw_type not in _pathlib_types:
            return None
        for name, orig in _pathlib_orig.items():
            if _mro_lookup(raw_type, name) is not orig:
                return None
        try:
            text = _str_slot.__get__(raw, raw_type)  # type: ignore[union-attr]
        except AttributeError:
            _orig_pathlib_str(raw)  # type: ignore[misc]
            text = _str_slot.__get__(raw, raw_type)  # type: ignore[union-attr]
        return text if type(text) is str else None

    def _resolve_arg(raw: object) -> str | None:
        if isinstance(raw, int):
            return None
        text = _safe_fspath(raw)
        return realpath(text) if text is not None else None

    def _blocked_ctypes(*_args: object, **_kwargs: object) -> object:
        raise PermissionError("T1 草稿冒烟沙箱禁止直接通过 ctypes 加载动态库或调用原生符号")

    class _BlockedLibraryProxy:
        def __getattr__(self, _name: str) -> object:
            _blocked_ctypes()

        def __getitem__(self, _key: object) -> object:
            _blocked_ctypes()

        def __call__(self, *_args: object, **_kwargs: object) -> object:
            _blocked_ctypes()

    class _BlockedCtypesModule(_types.ModuleType):
        def __getattr__(self, name: str) -> object:
            # dunder 交给导入机制按缺失处理（例如 __path__ 缺失即「不是包」），其余一律拒绝。
            if name.startswith("__") and name.endswith("__"):
                raise AttributeError(name)
            return _blocked_ctypes()

    _ctypes_stub = _BlockedCtypesModule("ctypes", "T1 草稿冒烟沙箱中 ctypes 不可用")
    _blocked_lib_proxy = _BlockedLibraryProxy()
    for _lib_attr in ("pythonapi", "cdll", "pydll", "oledll", "windll"):
        setattr(_ctypes_stub, _lib_attr, _blocked_lib_proxy)
    sys.modules["ctypes"] = _ctypes_stub

    _orig_sqlite_connect = _c_sqlite3.connect
    _orig_sqlite_conn_cls = _c_sqlite3.Connection
    _orig_set_authorizer = _orig_sqlite_conn_cls.set_authorizer
    _SQLITE_ATTACH = getattr(_c_sqlite3, "SQLITE_ATTACH", 24)
    _SQLITE_OK = getattr(_c_sqlite3, "SQLITE_OK", 0)
    _SQLITE_DENY = getattr(_c_sqlite3, "SQLITE_DENY", 1)

    def _sqlite_authorizer(action: int, arg1: str | None, _arg2: str | None, _dbname: str | None, _src: str | None) -> int:
        if action == _SQLITE_ATTACH:
            if arg1 in (":memory:", "", None):
                return _SQLITE_OK
            if arg1.startswith("file:"):
                return _SQLITE_DENY
            resolved_att = _resolve_arg(arg1)
            if resolved_att is None or _forbidden(resolved_att) or not _within(resolved_att, write_roots):
                return _SQLITE_DENY
        return _SQLITE_OK

    def _attach_sqlite_authorizer(conn_obj: object) -> None:
        prev = getattr(tls, "installing_authorizer", False)
        tls.installing_authorizer = True
        try:
            _orig_set_authorizer(conn_obj, _sqlite_authorizer)  # type: ignore[arg-type]
        finally:
            tls.installing_authorizer = prev

    def _canonical_sqlite_target(database: object) -> str:
        # 只调用一次 __fspath__，把结果复制成精确 str 后再校验，并把这同一个字符串交给 C 层打开，
        # 校验与打开之间不再有第二次路径转换（WHTEST-622）。
        if type(database) is str or type(database) is bytes:
            fs_value: object = database
        else:
            try:
                fs_value = fspath(database)  # type: ignore[arg-type]
            except TypeError:
                raise PermissionError("T1 草稿冒烟沙箱只接受字符串或路径对象作为 SQLite 数据库路径") from None
        if isinstance(fs_value, bytes):
            text = os.fsdecode(b"".join([fs_value]))
        elif isinstance(fs_value, str):
            text = "".join([fs_value])
        else:
            raise PermissionError("T1 草稿冒烟沙箱只接受字符串或路径对象作为 SQLite 数据库路径")
        if text == ":memory:":
            return text
        if not text or text.startswith("file:"):
            raise PermissionError("T1 草稿冒烟沙箱禁止使用 SQLite URI 或匿名宿主临时库")
        target_db = realpath(text)
        if _forbidden(target_db) or not _within(target_db, write_roots):
            raise PermissionError("T1 草稿冒烟沙箱禁止在临时沙箱目录外打开 SQLite 数据库")
        return target_db

    class _SandboxedSqliteConnection(_orig_sqlite_conn_cls):  # type: ignore[valid-type,misc]
        def __init__(self, database: object, *c_args: object, **c_kwargs: object) -> None:
            if c_kwargs.get("uri"):
                raise PermissionError("T1 草稿冒烟沙箱禁止使用 SQLite URI")
            c_kwargs.pop("uri", None)
            super().__init__(_canonical_sqlite_target(database), *c_args, **c_kwargs)
            _attach_sqlite_authorizer(self)

        def set_authorizer(self, *_a: object, **_kw: object) -> None:  # type: ignore[override]
            raise PermissionError("T1 草稿冒烟沙箱禁止覆盖 SQLite 安全授权钩子")

        def enable_load_extension(self, *_a: object, **_kw: object) -> None:  # type: ignore[override]
            raise PermissionError("T1 草稿冒烟沙箱禁止加载 SQLite 动态扩展")

        def load_extension(self, *_a: object, **_kw: object) -> None:  # type: ignore[override]
            raise PermissionError("T1 草稿冒烟沙箱禁止加载 SQLite 动态扩展")

    def _sandboxed_sqlite_connect(database: object, *c_args: object, **c_kwargs: object) -> object:
        if c_kwargs.get("uri"):
            raise PermissionError("T1 草稿冒烟沙箱禁止使用 SQLite URI")
        c_kwargs.pop("uri", None)
        c_kwargs["factory"] = _SandboxedSqliteConnection
        return _orig_sqlite_connect(_canonical_sqlite_target(database), *c_args, **c_kwargs)  # type: ignore[arg-type]

    for _sq_mod in (_py_sqlite3, _dbapi2_sqlite3, _c_sqlite3):
        try:
            _sq_mod.connect = _sandboxed_sqlite_connect  # type: ignore[attr-defined]
            _sq_mod.Connection = _SandboxedSqliteConnection  # type: ignore[attr-defined,misc]
        except Exception:
            pass
    if hasattr(_py_sqlite3, "_sqlite3"):
        try:
            delattr(_py_sqlite3, "_sqlite3")
        except Exception:
            pass
    sys.modules.pop("_sqlite3", None)

    def _is_native_ext_filename(fname: str) -> bool:
        low = fname.lower()
        return low.endswith(ext_suffixes) or ".so." in low

    def _native_stem(path_str: str) -> str:
        return os.path.basename(path_str).split(".", 1)[0]

    def _validate_native_ext_origin(raw_origin: object) -> None:
        raw_text = _safe_fspath(raw_origin)
        resolved_so = realpath(raw_text) if raw_text is not None else None
        if (
            resolved_so is None
            or _forbidden(resolved_so)
            or _within(resolved_so, untrusted_native_roots)
            or not _within(resolved_so, trusted_native_roots)
        ):
            raise PermissionError("T1 草稿冒烟沙箱禁止加载草稿或未受信任目录内的动态扩展")
        if _native_stem(resolved_so) in blocked_native_basenames or (
            raw_text is not None and _native_stem(raw_text) in blocked_native_basenames
        ):
            raise PermissionError(
                f"T1 草稿冒烟沙箱禁止加载受限原生扩展文件 {os.path.basename(resolved_so)!r}"
            )

    _orig_create_builtin = getattr(_imp, "create_builtin", None)
    _orig_create_dynamic = getattr(_imp, "create_dynamic", None)

    if callable(_orig_create_builtin):
        def _sandboxed_create_builtin(spec: object) -> object:
            spec_name = str(getattr(spec, "name", "") or "")
            if (
                spec_name in blocked_imports
                or spec_name.rsplit(".", 1)[-1] in blocked_native_basenames
            ):
                raise PermissionError(f"T1 草稿冒烟沙箱禁止加载受限内置模块 {spec_name!r}")
            return _orig_create_builtin(spec)

        _imp.create_builtin = _sandboxed_create_builtin  # type: ignore[attr-defined]

    if callable(_orig_create_dynamic):
        def _sandboxed_create_dynamic(spec: object, file: object = None) -> object:
            if file is not None:
                raise PermissionError("T1 草稿冒烟沙箱禁止以自定义文件句柄调用 create_dynamic")
            spec_name = str(getattr(spec, "name", "") or "")
            if (
                spec_name in blocked_imports
                or spec_name.rsplit(".", 1)[-1] in blocked_native_basenames
            ):
                raise PermissionError(f"T1 草稿冒烟沙箱禁止加载受限原生扩展 {spec_name!r}")
            _validate_native_ext_origin(getattr(spec, "origin", None))
            return _orig_create_dynamic(spec)

        _imp.create_dynamic = _sandboxed_create_dynamic  # type: ignore[attr-defined]

    def _guard(event: str, args: tuple[object, ...]) -> None:
        if getattr(tls, "active", False):
            return
        tls.active = True
        try:
            if event in blocked_net_events:
                raise PermissionError("T1 草稿冒烟沙箱默认禁止网络访问")
            if event in blocked_exec_events:
                raise PermissionError("T1 草稿冒烟沙箱禁止子进程与原生扩展执行")
            if event in blocked_ctypes_events or event.startswith("ctypes."):
                raise PermissionError(f"T1 草稿冒烟沙箱禁止调用底层 ctypes 接口 ({event})")
            if event in ("sqlite3.enable_load_extension", "sqlite3.load_extension"):
                raise PermissionError("T1 草稿冒烟沙箱禁止加载 SQLite 动态扩展")
            if event == "sqlite3.set_authorizer":
                if not getattr(tls, "installing_authorizer", False):
                    raise PermissionError("T1 草稿冒烟沙箱禁止覆盖 SQLite 安全授权钩子")
                return
            if event == "sqlite3.connect/handle":
                if args and not isinstance(args[0], _SandboxedSqliteConnection):
                    raise PermissionError("T1 草稿冒烟沙箱禁止绕过受控 SQLite Connection 包装类")
                return
            if event == "import":
                # CPython 3.12 的 _imp.create_dynamic 只触发 ('import', (mod_name, filename, None, None, None))
                # 审计事件，不触发 '_imp.create_dynamic'（WHTEST-645）。必须在此统一拦截点分别名与动态库路径。
                mod_name = args[0] if args else None
                filename = args[1] if len(args) > 1 else None
                if isinstance(mod_name, str):
                    if (
                        mod_name in blocked_imports
                        or mod_name.rsplit(".", 1)[-1] in blocked_native_basenames
                    ):
                        raise PermissionError(f"T1 草稿冒烟沙箱禁止导入原生受限模块 {mod_name!r}")
                    if mod_name == "_posixsubprocess":
                        mod_obj = sys.modules.get("_posixsubprocess")
                        if mod_obj is None or getattr(mod_obj, "fork_exec", None) is not _blocked_fork_exec:
                            raise PermissionError("T1 草稿冒烟沙箱禁止重载 _posixsubprocess")
                is_dynamic_create_event = (
                    filename is not None
                    and len(args) >= 5
                    and args[2] is None
                    and args[3] is None
                    and args[4] is None
                )
                if (isinstance(filename, str) and filename and _is_native_ext_filename(filename)) or is_dynamic_create_event:
                    _validate_native_ext_origin(filename)
                return
            if event in ("_imp.create_builtin", "_imp.create_dynamic"):
                spec = args[0] if args else None
                spec_name = str(getattr(spec, "name", "") or "")
                spec_origin = getattr(spec, "origin", None)
                if spec_name in blocked_imports or spec_name.rsplit(".", 1)[-1] in blocked_native_basenames:
                    raise PermissionError(f"T1 草稿冒烟沙箱禁止加载受限原生扩展 {spec_name!r}")
                if event == "_imp.create_dynamic":
                    _validate_native_ext_origin(spec_origin)
                return
            if event == "sqlite3.connect":
                raw_db = args[0] if args else None
                # 包装后的入口总是传入精确 str；其他类型（自定义 __fspath__ 对象等）一律拒绝，
                # 钩子里绝不再调用 __fspath__（WHTEST-622）。
                if type(raw_db) is bytes:
                    db_str: str | None = os.fsdecode(raw_db)
                elif type(raw_db) is str:
                    db_str = raw_db
                else:
                    raise PermissionError("T1 草稿冒烟沙箱只允许经受控入口以字符串路径打开 SQLite 数据库")
                if db_str == ":memory:":
                    return
                if not db_str or db_str.startswith("file:"):
                    raise PermissionError("T1 草稿冒烟沙箱禁止使用 SQLite URI 或匿名宿主临时库")
                target_db = _resolve_arg(db_str)
                if target_db is None or _forbidden(target_db) or not _within(target_db, write_roots):
                    raise PermissionError("T1 草稿冒烟沙箱禁止在临时沙箱目录外打开 SQLite 数据库")
                return
            if event in ("os.symlink", "os.link"):
                raise PermissionError("T1 草稿冒烟沙箱禁止创建文件链接")
            if event in ("os.rename", "os.replace"):
                src = _resolve_arg(args[0]) if len(args) > 0 else None
                dst = _resolve_arg(args[1]) if len(args) > 1 else None
                if src is None or dst is None or not (_within(src, write_roots) and _within(dst, write_roots)):
                    raise PermissionError("T1 草稿冒烟沙箱禁止修改只读目录")
                return
            if event in single_mut_events:
                target = _resolve_arg(args[0]) if args else None
                if target is None or _forbidden(target) or not _within(target, write_roots):
                    raise PermissionError("T1 草稿冒烟沙箱禁止修改只读目录")
                return
            if event in dir_read_events:
                target = _resolve_arg(args[0]) if args else None
                if target is not None and (_forbidden(target) or not _within(target, read_roots)):
                    raise PermissionError("T1 草稿冒烟沙箱禁止访问工作区外目录")
                return
            if event in ("open", "io.open_code"):
                raw_path = args[0] if len(args) > 0 else None
                mode = args[1] if len(args) > 1 else None
                flags = args[2] if len(args) > 2 else 0
                is_write = event == "open" and (
                    (isinstance(mode, str) and any(c in mode for c in "wax+"))
                    or (isinstance(flags, int) and bool(flags & write_flags))
                )
                if isinstance(raw_path, int):
                    if raw_path in (0, 1, 2):
                        return
                    raise PermissionError("T1 草稿冒烟沙箱禁止直接打开任意文件描述符")
                target = _resolve_arg(raw_path)
                if target is None or _forbidden(target):
                    raise PermissionError("T1 草稿冒烟沙箱禁止读取宿主敏感路径")
                if is_write:
                    if not _within(target, write_roots):
                        raise PermissionError("T1 草稿冒烟沙箱根与草稿目录为只读")
                    return
                if target not in exact_read_files and not _within(target, read_roots):
                    raise PermissionError("T1 草稿冒烟沙箱禁止读取工作区外文件")
        finally:
            tls.active = False

    sys.addaudithook(_guard)
    return draft_root


def _main() -> None:
    if STAGE2_FLAG not in sys.argv[1:]:
        # rlimit 与 NO_NEW_PRIVS 都跨 execve 继承，第二阶段无需重复设置。
        _apply_rlimits()
        _apply_no_new_privs_and_reexec()
    if "_ctypes" in sys.modules or "ctypes" in sys.modules:
        raise SystemExit("T1 草稿冒烟沙箱拒绝在已加载 ctypes 的解释器中运行草稿")
    _neutralize_c_escapes()
    os.chdir(DRAFT_DIR)
    draft_real = os.path.realpath(DRAFT_DIR)
    if draft_real not in sys.path:
        sys.path.insert(0, draft_real)
    if TARGET_KIND != "module":
        script_dir = os.path.dirname(os.path.join(draft_real, TARGET_VALUE))
        if script_dir and (not sys.path or sys.path[0] != script_dir):
            sys.path.insert(0, script_dir)
    draft_root = _install_sandbox()
    if TARGET_KIND == "module":
        sys.argv = [TARGET_VALUE, *EXTRA_ARGS]
        runpy.run_module(TARGET_VALUE, run_name="__main__", alter_sys=True)
    else:
        script_path = os.path.join(draft_root, TARGET_VALUE)
        sys.argv = [script_path, *EXTRA_ARGS]
        runpy.run_path(script_path, run_name="__main__")


if __name__ == "__main__":
    _main()
"""


def evaluate_draft_trust_policy(
    *,
    manifest: PluginManifest,
    plugin_id_re: re.Pattern[str],
    builtin_plugin_ids: Collection[str],
    installed_packages: Mapping[str, Any],
    market_state: Mapping[str, Any],
) -> list[str]:
    """Shared trust policy evaluated identically by draft validation and draft installation."""
    errs: list[str] = []
    if not plugin_id_re.match(manifest.id):
        errs.append(
            f"插件 id {manifest.id!r} 不合规：须为点分段小写字母/数字/连字符（如 custom.my-tool，禁止下划线）。"
        )
    if manifest.id in builtin_plugin_ids:
        errs.append(f"禁止草稿覆盖或冒用平台内置插件 ID：{manifest.id!r}。")
    if manifest.tier not in ("T1", "T2"):
        errs.append(f"AI 生成插件仅允许 tier='T1' 或 'T2'，已拒绝 tier={manifest.tier!r}。")
    if manifest.effective_data_class != "none":
        errs.append("T1/T2 插件的 data.class 必须为 'none'。")

    prev_pkg = installed_packages.get(manifest.id)
    existing_state = market_state.get(manifest.id)
    was_installed = bool(
        isinstance(existing_state, Mapping)
        and existing_state.get("installed")
        and not existing_state.get("uninstalled")
    )
    prev_signed = bool(
        prev_pkg.get("signed", False)
        if isinstance(prev_pkg, Mapping) and "signed" in prev_pkg
        else (was_installed and isinstance(existing_state, Mapping) and not bool(existing_state.get("unsigned", True)))
    )
    if prev_signed:
        errs.append(f"插件 {manifest.id!r} 当前为已签名包，禁止未签名源码草稿冒用或降级覆盖。")
    return errs


def resolve_draft_t1_python_target(
    manifest: PluginManifest,
    draft_dir: Path,
) -> tuple[Literal["script", "module"], str, list[str]]:
    """Validate that a T1 draft runs a Python script or module strictly within `draft_dir`."""
    raw_tokens = getattr(manifest.entry, "command", None) or []
    tokens = [str(token).strip() for token in raw_tokens if str(token).strip()]
    if not tokens:
        raise ManifestError(
            "T1 plugin must declare entry.command so the host can locate its worker",
            plugin_id=manifest.id,
        )
    root = draft_dir.resolve()
    program = tokens[0]
    idx = 1
    if program in ("python", "python3") or program.startswith("python3."):
        while idx < len(tokens) and tokens[idx] == "-u":
            idx += 1
        if idx >= len(tokens):
            raise ManifestError("T1 entry.command 缺少 Python 入口脚本或 -m 模块。", plugin_id=manifest.id)
        head = tokens[idx]
        if head == "-m":
            if idx + 1 >= len(tokens):
                raise ManifestError("T1 entry.command 的 -m 缺少模块名。", plugin_id=manifest.id)
            mod_name = tokens[idx + 1]
            if not _MODULE_NAME_RE.match(mod_name) or ".." in mod_name:
                raise ManifestError(f"T1 entry.command 的 -m 模块名不合法: {mod_name!r}", plugin_id=manifest.id)
            mod_parts = mod_name.split(".")
            mod_py = (root / Path(*mod_parts)).with_suffix(".py")
            pkg_init = root / Path(*mod_parts) / "__init__.py"
            found = None
            for cand in (mod_py, pkg_init):
                if cand.exists() and not cand.is_symlink() and cand.resolve().is_relative_to(root):
                    found = cand
                    break
            if found is None:
                raise ManifestError(
                    f"T1 entry.command 指定的模块在草稿目录内不存在: {mod_name!r}",
                    plugin_id=manifest.id,
                )
            return "module", mod_name, tokens[idx + 2 :]
        if head.startswith("-"):
            raise ManifestError(
                f"AI 草稿 T1 entry.command 禁止使用解释器参数 {head!r}（仅允许 -u 或 -m）。",
                plugin_id=manifest.id,
            )
        script_token = head
        extra = tokens[idx + 1 :]
    elif program.endswith(".py") and not program.startswith("-"):
        script_token = program
        extra = tokens[1:]
    else:
        raise ManifestError(
            f"AI 草稿 T1 entry.command 仅允许使用 python 运行草稿内 .py 脚本，已拒绝: {program!r}",
            plugin_id=manifest.id,
        )

    if script_token.startswith("/") or (len(script_token) >= 2 and script_token[1] == ":"):
        raise ManifestError(
            f"T1 entry.command 的脚本必须是草稿目录内的相对路径: {script_token!r}",
            plugin_id=manifest.id,
        )
    raw_candidate = root / script_token
    candidate = raw_candidate.resolve()
    if (
        not script_token.endswith(".py")
        or raw_candidate.is_symlink()
        or not candidate.is_relative_to(root)
        or not candidate.is_file()
    ):
        raise ManifestError(
            f"T1 entry.command 指定的 Python 脚本不存在或越出草稿目录: {script_token!r}",
            plugin_id=manifest.id,
        )
    rel_script = str(candidate.relative_to(root)).replace("\\", "/")
    return "script", rel_script, extra


def prepare_t1_smoke_sandbox(
    *,
    python_executable: str,
    draft_dir: Path,
    target_kind: Literal["script", "module"],
    target_value: str,
    extra_args: Sequence[str],
) -> tuple[tempfile.TemporaryDirectory[str], list[str], Path]:
    """Create ephemeral home/tmp/runner directories and return sandboxed Python argv."""
    temp_dir = tempfile.TemporaryDirectory(prefix="wharttest-t1-smoke-")
    isolated_root = Path(temp_dir.name).resolve()
    isolated_root.chmod(0o700)
    home_dir = isolated_root / "home"
    tmp_dir = isolated_root / "tmp"
    runner_dir = isolated_root / "runner"
    home_dir.mkdir(mode=0o700)
    tmp_dir.mkdir(mode=0o700)
    runner_dir.mkdir(mode=0o700)

    bootstrap_code = (
        _SMOKE_BOOTSTRAP_TEMPLATE.replace("__DRAFT_DIR__", repr(str(draft_dir.resolve())))
        .replace("__HOME_DIR__", repr(str(home_dir)))
        .replace("__TMP_DIR__", repr(str(tmp_dir)))
        .replace("__RUNNER_DIR__", repr(str(runner_dir)))
        .replace("__TARGET_KIND__", repr(target_kind))
        .replace("__TARGET_VALUE__", repr(target_value))
        .replace("__EXTRA_ARGS__", repr(list(extra_args)))
    )
    bootstrap_path = runner_dir / "_smoke_bootstrap.py"
    bootstrap_path.write_text(bootstrap_code, encoding="utf-8")
    bootstrap_path.chmod(0o400)
    runner_dir.chmod(0o500)

    argv = [python_executable, "-I", "-u", str(bootstrap_path)]
    return temp_dir, argv, isolated_root
