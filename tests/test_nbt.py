"""Unit tests for backend.server.players.nbt.

``Tag`` / ``encode`` are a tiny test-only NBT encoder; test_playerdata.py and
test_players_routes.py build their player files with it too.
"""
from __future__ import annotations

import gzip
import struct
from typing import Any, NamedTuple

import pytest

from backend.server.players import nbt
from backend.server.players.nbt import NbtError, decode


class Tag(NamedTuple):
    id: int
    value: Any


def Byte(v): return Tag(1, v)
def Short(v): return Tag(2, v)
def Int(v): return Tag(3, v)
def Long(v): return Tag(4, v)
def Float(v): return Tag(5, v)
def Double(v): return Tag(6, v)
def ByteArray(v): return Tag(7, v)
def String(v): return Tag(8, v)
def List(v): return Tag(9, v)
def Compound(v): return Tag(10, v)
def IntArray(v): return Tag(11, v)
def LongArray(v): return Tag(12, v)


def _string(text: str) -> bytes:
    """Modified UTF-8: NUL as C0 80, astral characters as surrogate pairs."""
    units = struct.unpack(f">{len(text.encode('utf-16-be')) // 2}H", text.encode("utf-16-be"))
    raw = b"".join(
        b"\xc0\x80" if u == 0 else chr(u).encode("utf-8", "surrogatepass") for u in units
    )
    return struct.pack(">H", len(raw)) + raw


def _payload(tag: Tag) -> bytes:
    kind, value = tag
    if kind <= 6:
        return struct.pack(">" + "bhiqfd"[kind - 1], value)
    if kind in (7, 11, 12):
        code = {7: "b", 11: "i", 12: "q"}[kind]
        return struct.pack(f">i{len(value)}{code}", len(value), *value)
    if kind == 8:
        return _string(value)
    if kind == 9:
        item_id = value[0].id if value else 0
        return struct.pack(">bi", item_id, len(value)) + b"".join(map(_payload, value))
    return b"".join(
        bytes([child.id]) + _string(name) + _payload(child) for name, child in value.items()
    ) + b"\x00"


def encode(root: dict, compress: bool = True) -> bytes:
    raw = b"\x0a" + _string("") + _payload(Compound(root))
    return gzip.compress(raw) if compress else raw


_ROOT_HEADER = b"\x0a\x00\x00"

_EVERY_TAG = {
    "byte": Byte(-106),
    "short": Short(-300),
    "int": Int(-70000),
    "long": Long(2**40),
    "float": Float(0.5),
    "double": Double(-1.25),
    "bytes": ByteArray([-1, 0, 1]),
    "string": String("hi"),
    "list": List([Int(1), Int(2)]),
    "compound": Compound({"a": Byte(1)}),
    "ints": IntArray([-1, 2]),
    "longs": LongArray([2**40, -2]),
    "empty": List([]),
}


@pytest.mark.parametrize("compress", [True, False])
def test_decodes_every_tag_type(compress):
    assert decode(encode(_EVERY_TAG, compress)) == {
        "byte": -106,
        "short": -300,
        "int": -70000,
        "long": 2**40,
        "float": 0.5,
        "double": -1.25,
        "bytes": [-1, 0, 1],
        "string": "hi",
        "list": [1, 2],
        "compound": {"a": 1},
        "ints": [-1, 2],
        "longs": [2**40, -2],
        "empty": [],
    }


@pytest.mark.parametrize("text", ["", "Grüße", "a\x00b", "sword 🗡 and 😀"])
def test_modified_utf8_strings(text):
    assert decode(encode({"s": String(text)})) == {"s": text}


def test_invalid_string_bytes_are_replaced():
    raw = _ROOT_HEADER + b"\x08\x00\x01s\x00\x02a\xff\x00"
    assert decode(raw) == {"s": "a�"}


def test_nested_lists_and_compounds():
    root = {"l": List([List([Compound({"x": Int(1)})]), List([])])}
    assert decode(encode(root)) == {"l": [[{"x": 1}], []]}


def test_every_truncation_raises_nbt_error():
    raw = encode(_EVERY_TAG, compress=False)
    for end in range(len(raw)):
        with pytest.raises(NbtError):
            decode(raw[:end])


@pytest.mark.parametrize("data", [
    encode(_EVERY_TAG)[:-12],               # truncated gzip
    b"\x1f\x8b" + b"garbage" * 4,           # bad gzip header
    b"\x01\x00\x00\x05",                    # root is not a compound
    _ROOT_HEADER + b"\x0d\x00\x00\x00",     # unknown tag type
])
def test_corrupt_input_raises_nbt_error(data):
    with pytest.raises(NbtError):
        decode(data)


def _nested(depth: int) -> dict:
    tag = Compound({})
    for _ in range(depth - 1):
        tag = Compound({"c": tag})
    return {"c": tag}


def test_depth_limit():
    decode(encode(_nested(nbt.MAX_DEPTH)))
    with pytest.raises(NbtError, match="nested"):
        decode(encode(_nested(nbt.MAX_DEPTH + 1)))


@pytest.mark.parametrize("field", [
    b"\x07\x00\x00\x7f\xff\xff\xff",        # byte array
    b"\x0b\x00\x00\x7f\xff\xff\xff",        # int array
    b"\x0c\x00\x00\x7f\xff\xff\xff",        # long array
    b"\x07\x00\x00\xff\xff\xff\xff",        # negative array length
    b"\x09\x00\x00\x0a\x7f\xff\xff\xff",    # list of compounds
    b"\x09\x00\x00\x00\x7f\xff\xff\xff",    # list of End tags
    b"\x08\x00\x00\xff\xff",                # string
])
def test_oversized_lengths_are_rejected(field):
    with pytest.raises(NbtError):
        decode(_ROOT_HEADER + field)


def test_value_count_limit(monkeypatch):
    # Empty compounds: one byte each on disk, a dict each in memory.
    monkeypatch.setattr(nbt, "MAX_VALUES", 100)
    data = encode({"l": List([Compound({})] * 100)})
    with pytest.raises(NbtError, match="too many"):
        decode(data)


def test_decompression_is_bounded():
    bomb = gzip.compress(b"\x00" * (nbt.MAX_BYTES * 2))
    assert len(bomb) < 100_000
    with pytest.raises(NbtError, match="too large"):
        decode(bomb)
