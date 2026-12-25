from __future__ import annotations

import enum
import sys
import types


def ensure_ssl_available() -> None:
    """Provide fallback stubs for stdlib `ssl` and `ctypes` if `_ssl.pyd` / `_ctypes.pyd`
    fail to load when running `.venv/Scripts/python.exe` inside a restricted Windows sandbox.
    When running outside the sandbox (or with the base interpreter), the native stdlib
    modules load normally and this function is a no-op.
    """
    if "ctypes" not in sys.modules:
        try:
            import ctypes  # noqa: F401
        except ImportError:
            c_stub = types.ModuleType("ctypes")

            class _CData:
                value: object = 0

                def __init__(self, *args: object, **kwargs: object) -> None:
                    pass

            class Structure(_CData):
                pass

            class Union(_CData):
                pass

            class Array(_CData):
                pass

            class _DummyLib:
                def __getattr__(self, _name: str) -> _DummyLib:
                    return _DummyLib()

                def __call__(self, *args: object, **kwargs: object) -> int:
                    return 0

            for name in (
                "c_char",
                "c_char_p",
                "c_int",
                "c_long",
                "c_ulong",
                "c_uint",
                "c_short",
                "c_ushort",
                "c_void_p",
                "c_wchar",
                "c_wchar_p",
                "c_size_t",
                "c_ssize_t",
                "c_bool",
                "py_object",
            ):
                setattr(c_stub, name, _CData)
            c_stub.Structure = Structure  # type: ignore[attr-defined]
            c_stub.Union = Union  # type: ignore[attr-defined]
            c_stub.Array = Array  # type: ignore[attr-defined]
            c_stub.POINTER = lambda x: x  # type: ignore[attr-defined]
            c_stub.pointer = lambda x: x  # type: ignore[attr-defined]
            c_stub.byref = lambda x: x  # type: ignore[attr-defined]
            c_stub.sizeof = lambda x: 8  # type: ignore[attr-defined]
            c_stub.WINFUNCTYPE = lambda *a, **kw: (lambda *fa, **fkw: (lambda *ca, **ckw: 0))  # type: ignore[attr-defined]
            c_stub.CFUNCTYPE = lambda *a, **kw: (lambda *fa, **fkw: (lambda *ca, **ckw: 0))  # type: ignore[attr-defined]
            c_stub.windll = _DummyLib()  # type: ignore[attr-defined]
            c_stub.cdll = _DummyLib()  # type: ignore[attr-defined]
            c_stub.PyDLL = lambda *a, **kw: _DummyLib()  # type: ignore[attr-defined]
            sys.modules["ctypes"] = c_stub

            wintypes_stub = types.ModuleType("ctypes.wintypes")
            for wname in ("DWORD", "HANDLE", "BOOL", "LPCWSTR", "LPWSTR", "WORD", "ULONG", "LPVOID"):
                setattr(wintypes_stub, wname, _CData)
            sys.modules["ctypes.wintypes"] = wintypes_stub

    if "ssl" not in sys.modules:
        try:
            import ssl  # noqa: F401
        except ImportError:
            import asyncio  # noqa: F401

            stub = types.ModuleType("ssl")
            stub.CERT_NONE = 0  # type: ignore[attr-defined]
            stub.CERT_OPTIONAL = 1  # type: ignore[attr-defined]
            stub.CERT_REQUIRED = 2  # type: ignore[attr-defined]
            stub.PROTOCOL_TLS = 2  # type: ignore[attr-defined]
            stub.PROTOCOL_SSLv23 = 2  # type: ignore[attr-defined]
            stub.PROTOCOL_TLS_CLIENT = 16  # type: ignore[attr-defined]
            stub.PROTOCOL_TLS_SERVER = 17  # type: ignore[attr-defined]
            stub.OP_NO_SSLv2 = 0x1000000  # type: ignore[attr-defined]
            stub.OP_NO_SSLv3 = 0x2000000  # type: ignore[attr-defined]
            stub.OP_NO_COMPRESSION = 0x20000  # type: ignore[attr-defined]
            stub.HAS_SNI = False  # type: ignore[attr-defined]
            stub.OPENSSL_VERSION = "OpenSSL-Stub (HTTP-only)"  # type: ignore[attr-defined]

            class SSLError(OSError):
                pass

            class SSLWantReadError(SSLError):
                pass

            class SSLWantWriteError(SSLError):
                pass

            class SSLSyscallError(SSLError):
                pass

            class SSLZeroReturnError(SSLError):
                pass

            class SSLEOFError(SSLError):
                pass

            class CertificateError(SSLError):
                pass

            class Purpose(enum.Enum):
                SERVER_AUTH = "1.3.6.1.5.5.7.3.1"
                CLIENT_AUTH = "1.3.6.1.5.5.7.3.2"

            class SSLContext:
                def __init__(self, protocol: int = 2) -> None:
                    self.protocol = protocol
                    self.verify_mode = 0
                    self.check_hostname = False
                    self.options = 0
                    self.post_handshake_auth = None

                def __getattr__(self, _name: str) -> object:
                    return None

                def load_cert_chain(self, *args: object, **kwargs: object) -> None:
                    pass

                def load_verify_locations(self, *args: object, **kwargs: object) -> None:
                    pass

                def set_ciphers(self, *args: object, **kwargs: object) -> None:
                    pass

                def set_alpn_protocols(self, *args: object, **kwargs: object) -> None:
                    pass

            class SSLSocket:
                pass

            class SSLObject:
                pass

            class MemoryBIO:
                pass

            def create_default_context(*args: object, **kwargs: object) -> SSLContext:
                return SSLContext()

            stub.SSLError = SSLError  # type: ignore[attr-defined]
            stub.SSLWantReadError = SSLWantReadError  # type: ignore[attr-defined]
            stub.SSLWantWriteError = SSLWantWriteError  # type: ignore[attr-defined]
            stub.SSLSyscallError = SSLSyscallError  # type: ignore[attr-defined]
            stub.SSLZeroReturnError = SSLZeroReturnError  # type: ignore[attr-defined]
            stub.SSLEOFError = SSLEOFError  # type: ignore[attr-defined]
            stub.CertificateError = CertificateError  # type: ignore[attr-defined]
            stub.SSLCertVerificationError = CertificateError  # type: ignore[attr-defined]
            stub.Purpose = Purpose  # type: ignore[attr-defined]
            stub.SSLContext = SSLContext  # type: ignore[attr-defined]
            stub.SSLSocket = SSLSocket  # type: ignore[attr-defined]
            stub.SSLObject = SSLObject  # type: ignore[attr-defined]
            stub.MemoryBIO = MemoryBIO  # type: ignore[attr-defined]
            stub.create_default_context = create_default_context  # type: ignore[attr-defined]
            stub._create_default_https_context = create_default_context  # type: ignore[attr-defined]
            stub._create_unverified_context = create_default_context  # type: ignore[attr-defined]
            sys.modules["ssl"] = stub
