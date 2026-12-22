"""Read-only decoder for Minecraft Java Edition NBT (big-endian).

The input is a file mods and players can influence, so every length is checked
before anything is allocated, and total size, nesting and value count are all
capped. Anything unreadable raises :class:`NbtError`.
"""
import gzip
import io
import struct
import zlib
from typing import Any, Dict

MAX_BYTES = 16 * 1024 * 1024
MAX_DEPTH = 64
# An empty compound is one byte on disk but a whole dict in memory, so the byte
# limit alone does not bound memory use.
MAX_VALUES = 1_000_000

_END, _STRING, _LIST, _COMPOUND = 0, 8, 9, 10
_SCALARS = {
    tag: struct.Struct(fmt)
    for tag, fmt in {1: ">b", 2: ">h", 3: ">i", 4: ">q", 5: ">f", 6: ">d"}.items()
}
_ARRAYS = {7: ("b", 1), 11: ("i", 4), 12: ("q", 8)}


class NbtError(Exception):
    """The data is truncated, corrupt or over a safety limit."""


def decode(data: bytes) -> Dict[str, Any]:
    """Decode gzip-compressed or raw NBT and return the root compound."""
    if data[:2] == b"\x1f\x8b":
        try:
            with gzip.GzipFile(fileobj=io.BytesIO(data)) as stream:
                data = stream.read(MAX_BYTES + 1)
        except (OSError, EOFError, zlib.error) as exc:
            raise NbtError("Corrupt gzip data") from exc
    if len(data) > MAX_BYTES:
        raise NbtError("NBT data is too large")
    reader = _Reader(data)
    if reader.scalar(1) != _COMPOUND:
        raise NbtError("Root tag is not a compound")
    reader.string()  # root name, always empty in player files
    return reader.payload(_COMPOUND, 0)


class _Reader:
    def __init__(self, data: bytes):
        self._data = data
        self._pos = 0
        self._values_left = MAX_VALUES

    def _take(self, size: int) -> bytes:
        end = self._pos + size
        if size < 0 or end > len(self._data):
            raise NbtError("Unexpected end of NBT data")
        chunk = self._data[self._pos:end]
        self._pos = end
        return chunk

    def _spend(self, count: int) -> None:
        self._values_left -= count
        if self._values_left < 0:
            raise NbtError("NBT data holds too many values")

    def scalar(self, tag: int):
        fmt = _SCALARS[tag]
        return fmt.unpack(self._take(fmt.size))[0]

    def string(self) -> str:
        raw = self._take(int.from_bytes(self._take(2), "big"))
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            pass
        # Modified UTF-8: NUL is C0 80, astral characters are surrogate pairs.
        try:
            text = raw.replace(b"\xc0\x80", b"\x00").decode("utf-8", "surrogatepass")
        except UnicodeDecodeError:
            return raw.decode("utf-8", "replace")
        return text.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace")

    def payload(self, tag: int, depth: int):
        if tag in _SCALARS:
            return self.scalar(tag)
        if tag == _STRING:
            return self.string()
        if tag in _ARRAYS:
            code, size = _ARRAYS[tag]
            count = self.scalar(3)
            raw = self._take(count * size)
            self._spend(count)
            return list(struct.unpack(f">{count}{code}", raw))
        if depth > MAX_DEPTH:
            raise NbtError("NBT data is nested too deeply")
        if tag == _LIST:
            item_tag = self.scalar(1)
            count = max(self.scalar(3), 0)  # Minecraft reads a negative length as empty
            if item_tag == _END and count:
                raise NbtError("List of End tags")
            self._spend(count)
            return [self.payload(item_tag, depth + 1) for _ in range(count)]
        if tag == _COMPOUND:
            result = {}
            while (item_tag := self.scalar(1)) != _END:
                self._spend(1)
                name = self.string()
                result[name] = self.payload(item_tag, depth + 1)
            return result
        raise NbtError("Unknown NBT tag type")
