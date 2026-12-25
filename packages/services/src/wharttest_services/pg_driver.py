from __future__ import annotations

import base64
import hashlib
import hmac
import math
import secrets
import socket
import ssl
import struct
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

_PG_OID_BOOL = 16
_PG_OID_BYTEA = 17
_PG_OID_INT8 = 20
_PG_OID_INT2 = 21
_PG_OID_INT4 = 23
_PG_OID_OID = 26
_PG_OID_FLOAT4 = 700
_PG_OID_FLOAT8 = 701
_PG_SSL_REQUEST_CODE = 80877103

# 服务端取消查询的 SQLSTATE（query_canceled）：statement_timeout 超时与 pg_cancel_backend
# 用户取消都归此码。它不是连接 / 服务端故障——库本身健康，调用方不应据此断连并置共享读退避。
_PG_SQLSTATE_QUERY_CANCELED = "57014"


class PostgresQueryCanceledError(RuntimeError):
    """PostgreSQL 服务端取消查询（SQLSTATE 57014：statement_timeout 超时或用户主动取消）。

    仍是 RuntimeError 子类，兼容既有 ``except RuntimeError`` 处理；调用方可单独捕获它，
    把「查询被取消」与真正的 PG 故障区分开（WHTEST-1007）：取消只退避发起查询的模块自身，
    不断共享连接、不置共享读退避，避免统计超时把列表一起拖成 30 秒 total=0。
    """

    sqlstate = _PG_SQLSTATE_QUERY_CANCELED


class PostgresWireConnection:
    """Pure-Python PostgreSQL v3.0 Wire Protocol client (supports PostgreSQL 16 SCRAM-SHA-256,
    MD5, Cleartext, Trust auth, optional TLS SSLRequest, type-OID decoding, and explicit transactions).
    """

    def __init__(self, dsn: str, timeout: float = 10.0) -> None:
        parts = urlsplit(dsn)
        query = parse_qs(parts.query, keep_blank_values=True)
        self.host = parts.hostname or "127.0.0.1"
        self.port = parts.port or 5432
        self.user = unquote(parts.username or "wharttest")
        self.password = unquote(parts.password or "wharttest")
        self.database = unquote((parts.path or "/wharttest").lstrip("/")) or "wharttest"
        self.timeout = timeout
        self._sslmode = (query.get("sslmode", ["disable"])[0] or "disable").strip().lower()
        self._sslrootcert = (query.get("sslrootcert", [""])[0] or "").strip() or None
        self._in_transaction = False
        self._sock: socket.socket | None = None
        self._connect_and_authenticate()

    def __enter__(self) -> PostgresWireConnection:
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        if self._in_transaction:
            self.rollback()
        self.close()

    def close(self) -> None:
        if self._sock is not None:
            try:
                # Terminate message ('X')
                self._sock.sendall(b"X\x00\x00\x00\x04")
            except OSError:
                pass
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None

    def _recv_exact(self, n: int) -> bytes:
        assert self._sock is not None
        buf = bytearray()
        while len(buf) < n:
            chunk = self._sock.recv(n - len(buf))
            if not chunk:
                raise ConnectionError("PostgreSQL connection closed unexpectedly")
            buf.extend(chunk)
        return bytes(buf)

    def _read_message(self) -> tuple[str, bytes]:
        hdr = self._recv_exact(5)
        msg_type = chr(hdr[0])
        (length,) = struct.unpack("!I", hdr[1:5])
        payload = self._recv_exact(length - 4) if length > 4 else b""
        return msg_type, payload

    def _send_startup(self) -> None:
        assert self._sock is not None
        params = (
            f"user\x00{self.user}\x00"
            f"database\x00{self.database}\x00"
            "client_encoding\x00UTF8\x00"
            "application_name\x00wharttest3\x00\x00"
        ).encode()
        pkt = struct.pack("!II", len(params) + 8, 196608) + params
        self._sock.sendall(pkt)

    def _send_password_msg(self, payload: bytes) -> None:
        assert self._sock is not None
        pkt = b"p" + struct.pack("!I", len(payload) + 4) + payload
        self._sock.sendall(pkt)

    def _handle_scram_sha256(self) -> None:
        client_nonce = base64.b64encode(secrets.token_bytes(18)).decode("ascii")
        client_first_bare = f"n=,r={client_nonce}"
        gs2_header = "n,,"
        client_first_msg = (gs2_header + client_first_bare).encode("utf-8")

        mech = b"SCRAM-SHA-256\x00"
        sasl_initial = mech + struct.pack("!I", len(client_first_msg)) + client_first_msg
        self._send_password_msg(sasl_initial)

        msg_type, payload = self._read_message()
        if msg_type == "E":
            raise RuntimeError(f"PostgreSQL SASL error: {self._parse_error(payload)}")
        if msg_type != "R":
            raise RuntimeError(f"Unexpected message during SCRAM: {msg_type}")
        (auth_code,) = struct.unpack("!I", payload[:4])
        if auth_code != 11:  # AuthenticationSASLContinue
            raise RuntimeError(f"Expected SASLContinue (11), got {auth_code}")

        server_first_str = payload[4:].decode("utf-8")
        parts: dict[str, str] = {}
        for item in server_first_str.split(","):
            k, _, v = item.partition("=")
            parts[k] = v
        server_nonce = parts["r"]
        salt = base64.b64decode(parts["s"])
        iterations = int(parts["i"])
        if not server_nonce.startswith(client_nonce):
            raise RuntimeError("Invalid server nonce in SCRAM-SHA-256")

        salted_password = self._pbkdf2_hmac_sha256(
            self.password.encode("utf-8"),
            salt,
            iterations,
        )
        client_key = hmac.new(salted_password, b"Client Key", hashlib.sha256).digest()
        stored_key = hashlib.sha256(client_key).digest()
        channel_binding = base64.b64encode(gs2_header.encode("utf-8")).decode("ascii")
        client_final_without_proof = f"c={channel_binding},r={server_nonce}"
        auth_message = f"{client_first_bare},{server_first_str},{client_final_without_proof}".encode()
        client_signature = hmac.new(stored_key, auth_message, hashlib.sha256).digest()
        client_proof = bytes(a ^ b for a, b in zip(client_key, client_signature, strict=True))
        proof_b64 = base64.b64encode(client_proof).decode("ascii")
        client_final_msg = f"{client_final_without_proof},p={proof_b64}".encode()
        self._send_password_msg(client_final_msg)

        msg_type, payload = self._read_message()
        if msg_type == "E":
            raise RuntimeError(f"PostgreSQL SCRAM final error: {self._parse_error(payload)}")
        if msg_type == "R":
            (auth_code,) = struct.unpack("!I", payload[:4])
            if auth_code == 12:  # AuthenticationSASLFinal
                msg_type, payload = self._read_message()
            if msg_type == "R":
                (auth_code,) = struct.unpack("!I", payload[:4])
                if auth_code != 0:
                    raise RuntimeError(f"Expected AuthOk (0), got {auth_code}")

    def _negotiate_tls_if_needed(self) -> None:
        assert self._sock is not None
        if self._sslmode not in {"prefer", "require", "verify-ca", "verify-full"}:
            return
        self._sock.sendall(struct.pack("!II", 8, _PG_SSL_REQUEST_CODE))
        resp = self._recv_exact(1)
        if resp == b"S":
            ctx = ssl.create_default_context(cafile=self._sslrootcert)
            if self._sslmode in {"prefer", "require"} and not self._sslrootcert:
                ctx.check_hostname = False
                ctx.verify_mode = ssl.CERT_NONE
            elif self._sslmode == "verify-ca":
                ctx.check_hostname = False
            server_hostname = self.host if ctx.check_hostname else None
            self._sock = ctx.wrap_socket(self._sock, server_hostname=server_hostname)
        elif self._sslmode in {"require", "verify-ca", "verify-full"}:
            self.close()
            raise ConnectionError(f"PostgreSQL server rejected TLS negotiation (sslmode={self._sslmode})")

    def _connect_and_authenticate(self) -> None:
        self._sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
        self._negotiate_tls_if_needed()
        self._send_startup()

        while True:
            msg_type, payload = self._read_message()
            if msg_type == "E":
                raise RuntimeError(f"PostgreSQL startup error: {self._parse_error(payload)}")
            if msg_type == "R":
                (auth_code,) = struct.unpack("!I", payload[:4])
                if auth_code == 0:
                    continue
                if auth_code == 3:
                    # Cleartext password
                    self._send_password_msg(self.password.encode("utf-8") + b"\x00")
                elif auth_code == 5:
                    # MD5 password
                    salt = payload[4:8]
                    inner = hashlib.md5(self.password.encode("utf-8") + self.user.encode("utf-8")).hexdigest().encode("ascii")
                    outer = "md5" + hashlib.md5(inner + salt).hexdigest()
                    self._send_password_msg(outer.encode("ascii") + b"\x00")
                elif auth_code == 10:
                    # SASL (SCRAM-SHA-256)
                    self._handle_scram_sha256()
                else:
                    raise RuntimeError(f"Unsupported PostgreSQL auth method: {auth_code}")
            elif msg_type == "Z":
                # ReadyForQuery
                break

    @staticmethod
    def _pbkdf2_hmac_sha256(password: bytes, salt: bytes, iterations: int) -> bytes:
        if hasattr(hashlib, "pbkdf2_hmac"):
            return hashlib.pbkdf2_hmac("sha256", password, salt, iterations)
        base_prf = hmac.new(password, digestmod=hashlib.sha256)
        u_ctx = base_prf.copy()
        u_ctx.update(salt + b"\x00\x00\x00\x01")
        u_bytes = u_ctx.digest()
        result = int.from_bytes(u_bytes, "big")
        for _ in range(iterations - 1):
            u_ctx = base_prf.copy()
            u_ctx.update(u_bytes)
            u_bytes = u_ctx.digest()
            result ^= int.from_bytes(u_bytes, "big")
        return result.to_bytes(32, "big")

    @staticmethod
    def _parse_error_fields(payload: bytes) -> dict[str, str]:
        """按字段码解析 ErrorResponse（S/V 严重级、C SQLSTATE、M 消息等），保留 SQLSTATE 供分类。"""
        fields: dict[str, str] = {}
        for part in payload.split(b"\x00"):
            if len(part) > 1:
                fields[chr(part[0])] = part[1:].decode("utf-8", errors="replace")
        return fields

    @classmethod
    def _parse_error(cls, payload: bytes) -> str:
        return " | ".join(cls._parse_error_fields(payload).values())

    @staticmethod
    def _format_param(val: Any) -> str:
        if val is None:
            return "NULL"
        if isinstance(val, bool):
            return "TRUE" if val else "FALSE"
        if isinstance(val, float) and (math.isnan(val) or math.isinf(val)):
            return f"'{val}'::float8"
        if isinstance(val, (int, float)):
            return str(val)
        if isinstance(val, (bytes, bytearray)):
            hex_str = bytes(val).hex()
            return f"decode('{hex_str}', 'hex')"
        raw_text = str(val)
        if "\x00" in raw_text:
            raise ValueError("PostgreSQL text parameter cannot contain NUL (\\x00) byte")
        text = raw_text.replace("'", "''")
        return f"'{text}'"

    @staticmethod
    def _decode_column_value(raw_val: bytes, type_oid: int) -> Any:
        if type_oid == _PG_OID_BYTEA:
            if raw_val.startswith(b"\\x"):
                try:
                    return bytes.fromhex(raw_val[2:].decode("ascii"))
                except ValueError:
                    return raw_val
            return raw_val
        text_val = raw_val.decode("utf-8", errors="replace")
        if type_oid in (_PG_OID_INT2, _PG_OID_INT4, _PG_OID_INT8, _PG_OID_OID):
            return int(text_val)
        if type_oid in (_PG_OID_FLOAT4, _PG_OID_FLOAT8):
            return float(text_val)
        if type_oid == _PG_OID_BOOL:
            return text_val.lower() in ("t", "true", "1")
        return text_val

    def _bind_sql(self, sql: str, params: tuple[Any, ...] | list[Any]) -> str:
        if not params:
            return sql
        parts = sql.split("?")
        if len(parts) - 1 != len(params):
            raise ValueError(f"SQL placeholder count ({len(parts) - 1}) != params ({len(params)})")
        out: list[str] = []
        for idx, param in enumerate(params):
            out.append(parts[idx])
            out.append(self._format_param(param))
        out.append(parts[-1])
        return "".join(out)

    def execute(self, sql: str, params: tuple[Any, ...] | list[Any] = ()) -> list[dict[str, Any]]:
        assert self._sock is not None
        bound_sql = self._bind_sql(sql, params)
        if "\x00" in bound_sql:
            raise ValueError("PostgreSQL SQL command cannot contain NUL (\\x00) byte")
        sql_bytes = bound_sql.encode("utf-8") + b"\x00"
        pkt = b"Q" + struct.pack("!I", len(sql_bytes) + 4) + sql_bytes
        self._sock.sendall(pkt)

        columns: list[tuple[str, int]] = []
        rows: list[dict[str, Any]] = []
        error_msg: str | None = None
        error_fields: dict[str, str] = {}

        while True:
            msg_type, payload = self._read_message()
            if msg_type == "T":
                # RowDescription: name\0 + table_oid(4) + col_attr(2) + type_oid(4) + size(2) + mod(4) + fmt(2)
                (num_fields,) = struct.unpack("!H", payload[:2])
                pos = 2
                columns = []
                for _ in range(num_fields):
                    end = payload.index(b"\x00", pos)
                    col_name = payload[pos:end].decode("utf-8")
                    (type_oid,) = struct.unpack("!I", payload[end + 7 : end + 11])
                    columns.append((col_name, type_oid))
                    pos = end + 1 + 18
            elif msg_type == "D":
                # DataRow
                (num_cols,) = struct.unpack("!H", payload[:2])
                pos = 2
                row_dict: dict[str, Any] = {}
                for i in range(num_cols):
                    (col_len,) = struct.unpack("!i", payload[pos : pos + 4])
                    pos += 4
                    col_name, type_oid = columns[i] if i < len(columns) else (f"col_{i}", 0)
                    if col_len == -1:
                        row_dict[col_name] = None
                    else:
                        raw_val = payload[pos : pos + col_len]
                        pos += col_len
                        row_dict[col_name] = self._decode_column_value(raw_val, type_oid)
                rows.append(row_dict)
            elif msg_type == "E":
                error_fields = self._parse_error_fields(payload)
                error_msg = " | ".join(error_fields.values())
            elif msg_type == "Z":
                break

        if error_msg is not None:
            if error_fields.get("C") == _PG_SQLSTATE_QUERY_CANCELED:
                # statement_timeout / 用户取消：抛可区分的类型，调用方据此只退避自身而非断共享读
                raise PostgresQueryCanceledError(
                    f"PostgreSQL query canceled (SQLSTATE {_PG_SQLSTATE_QUERY_CANCELED}): {error_msg}"
                )
            raise RuntimeError(f"PostgreSQL query error: {error_msg}")
        return rows

    def executescript(self, ddl: str) -> None:
        self.execute(ddl)

    def begin(self) -> None:
        if not self._in_transaction:
            self.execute("BEGIN")
            self._in_transaction = True

    def commit(self) -> None:
        if self._in_transaction:
            self.execute("COMMIT")
            self._in_transaction = False

    def rollback(self) -> None:
        if self._in_transaction:
            try:
                self.execute("ROLLBACK")
            except (OSError, ConnectionError, RuntimeError):
                pass
            finally:
                self._in_transaction = False

    @contextmanager
    def transaction(self) -> Iterator[None]:
        self.begin()
        try:
            yield
        except BaseException:
            self.rollback()
            raise
        self.commit()
