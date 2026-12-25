from __future__ import annotations

import struct
from typing import Any


def _encode_head(major: int, value: int) -> bytes:
    prefix = major << 5
    if value < 24:
        return bytes([prefix | value])
    if value <= 0xFF:
        return struct.pack(">BB", prefix | 24, value)
    if value <= 0xFFFF:
        return struct.pack(">BH", prefix | 25, value)
    if value <= 0xFFFFFFFF:
        return struct.pack(">BI", prefix | 26, value)
    return struct.pack(">BQ", prefix | 27, value)


def dumps_cbor(obj: Any) -> bytes:
    """RFC 8949 deterministic CBOR encoder (canonical map key sorting by encoded bytes)."""
    if obj is None:
        return b"\xf6"
    if obj is False:
        return b"\xf4"
    if obj is True:
        return b"\xf5"
    if isinstance(obj, int):
        if obj >= 0:
            return _encode_head(0, obj)
        return _encode_head(1, -1 - obj)
    if isinstance(obj, bytes):
        return _encode_head(2, len(obj)) + obj
    if isinstance(obj, str):
        raw = obj.encode("utf-8")
        return _encode_head(3, len(raw)) + raw
    if isinstance(obj, (list, tuple)):
        parts = [dumps_cbor(item) for item in obj]
        return _encode_head(4, len(parts)) + b"".join(parts)
    if isinstance(obj, dict):
        encoded_pairs = [(dumps_cbor(k), dumps_cbor(v)) for k, v in obj.items()]
        # RFC 8949 §4.2.1: sort keys by bytewise lexicographic order of their deterministic encoding
        encoded_pairs.sort(key=lambda pair: pair[0])
        body = b"".join(k_bytes + v_bytes for k_bytes, v_bytes in encoded_pairs)
        return _encode_head(5, len(encoded_pairs)) + body
    raise TypeError(f"Unsupported type for deterministic CBOR: {type(obj)!r}")


def _decode_head(data: bytes, offset: int) -> tuple[int, int, int]:
    if offset >= len(data):
        raise ValueError("Unexpected EOF in CBOR stream")
    initial = data[offset]
    major = initial >> 5
    addl = initial & 0x1F
    offset += 1
    if addl < 24:
        return major, addl, offset
    if addl == 24:
        if offset + 1 > len(data):
            raise ValueError("Truncated CBOR uint8")
        return major, data[offset], offset + 1
    if addl == 25:
        if offset + 2 > len(data):
            raise ValueError("Truncated CBOR uint16")
        return major, struct.unpack(">H", data[offset : offset + 2])[0], offset + 2
    if addl == 26:
        if offset + 4 > len(data):
            raise ValueError("Truncated CBOR uint32")
        return major, struct.unpack(">I", data[offset : offset + 4])[0], offset + 4
    if addl == 27:
        if offset + 8 > len(data):
            raise ValueError("Truncated CBOR uint64")
        return major, struct.unpack(">Q", data[offset : offset + 8])[0], offset + 8
    raise ValueError(f"Unsupported CBOR additional info: {addl}")


def _decode_item(data: bytes, offset: int) -> tuple[Any, int]:
    major, length, offset = _decode_head(data, offset)
    if major == 0:
        return length, offset
    if major == 1:
        return -1 - length, offset
    if major == 2:
        if offset + length > len(data):
            raise ValueError("Truncated CBOR byte string")
        return data[offset : offset + length], offset + length
    if major == 3:
        if offset + length > len(data):
            raise ValueError("Truncated CBOR text string")
        return data[offset : offset + length].decode("utf-8"), offset + length
    if major == 4:
        items = []
        for _ in range(length):
            val, offset = _decode_item(data, offset)
            items.append(val)
        return items, offset
    if major == 5:
        mapping: dict[Any, Any] = {}
        for _ in range(length):
            k, offset = _decode_item(data, offset)
            v, offset = _decode_item(data, offset)
            mapping[k] = v
        return mapping, offset
    if major == 7:
        if length == 20:
            return False, offset
        if length == 21:
            return True, offset
        if length == 22:
            return None, offset
    raise ValueError(f"Unsupported CBOR major type {major} (info {length})")


def loads_cbor(data: bytes) -> Any:
    """Decode deterministic CBOR bytes into Python objects."""
    val, offset = _decode_item(data, 0)
    if offset != len(data):
        raise ValueError(f"Trailing bytes in CBOR payload ({len(data) - offset} bytes)")
    return val
