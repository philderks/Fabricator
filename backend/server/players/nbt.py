"""Decoder for Minecraft Java Edition NBT (big-endian), plus byte-preserving Inventory slot moves, stack removal, count edits and health/hunger edits.

The input is a file mods and players can influence, so every length is checked
before anything is allocated, and total size, nesting and value count are all
capped. Anything unreadable raises :class:`NbtError`.
"""
import gzip
import io
import math
import struct
import zlib
from typing import Any, Callable, Dict, List, NamedTuple, Optional, Tuple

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
    return _read_root(_Reader(_decompress(data)))


_LAST_SLOT = {"Inventory": 35, "EnderItems": 26}


def move_stack(data: bytes, container: str, source: int, target: int) -> bytes:
    """Move the stack in ``source`` to ``target`` of ``container``, swapping if occupied.

    Only the affected Slot bytes change; every other byte is kept as it was.
    """
    _check_slots(container, source, target)
    if source == target:
        raise NbtError("Source and target are the same slot")
    raw, stacks, _ = _locate(data, container, source)
    out = bytearray(raw)
    out[stacks[source].slot] = target
    if target in stacks:
        out[stacks[target].slot] = source
    return _repack(data, out)


def remove_stack(data: bytes, container: str, source: int) -> bytes:
    """Drop the stack in ``source`` of ``container``.

    Only that item's bytes go and the list count drops by one; every other byte is kept.
    """
    _check_slots(container, source)
    raw, stacks, count_at = _locate(data, container, source)
    stack = stacks[source]
    count = struct.pack(">i", len(stacks) - 1)
    return _repack(data, raw[:count_at] + count + raw[count_at + 4:stack.start] + raw[stack.end:])


MAX_STACK_SIZE = "minecraft:max_stack_size"
_MAX_DAMAGE = "minecraft:max_damage"
_INT = struct.Struct(">i")


def set_count(data: bytes, container: str, source: int, count: int) -> bytes:
    """Set the stack size in ``source``, rewriting only its count value in place.

    Without a valid explicit max_stack_size the count may only go down.
    """
    _check_slots(container, source)
    if type(count) is not int or not 1 <= count <= 99:
        raise NbtError("Count must be an integer from 1 to 99")
    raw, stacks, _ = _locate(data, container, source)
    stack = stacks[source]
    keys = [key for key in ("count", "Count") if key in stack.fields]
    if len(keys) != 1:
        raise NbtError("Item needs exactly one count tag")
    tag, at = stack.fields[keys[0]]
    if tag != (3 if keys[0] == "count" else 1):  # modern Int count, legacy Byte Count
        raise NbtError("Item count has an unexpected NBT type")
    width = 4 if tag == 3 else 1
    current = int.from_bytes(raw[at:at + width], "big", signed=True)
    if not 1 <= current <= 99:
        raise NbtError("Item has an invalid count")
    if count == current:
        raise NbtError("Count is unchanged")
    if count > (_limit(raw, stack) or current - 1):
        raise NbtError("Count is over this item's stack limit")
    out = bytearray(raw)
    out[at:at + width] = count.to_bytes(width, "big")
    return _repack(data, out)


_FLOAT = struct.Struct(">f")
_SPAWN_FIELDS = ("respawn", "SpawnX", "SpawnY", "SpawnZ")
_STAT_FIELDS = frozenset({"Health", "foodLevel", "foodSaturationLevel", *_SPAWN_FIELDS})

MaxHealth = Callable[[Dict[str, Any]], Optional[float]]


def set_stats(data: bytes, max_health: MaxHealth,
              health: Optional[float] = None, food_level: Optional[int] = None,
              respawn: Optional[Tuple[int, int, int]] = None) -> bytes:
    """Overwrite the root Float Health, Int foodLevel and/or respawn x, y, z in place; every other byte is kept.

    ``max_health`` reads the saved max from the decoded root. A food edit lowers a
    Float foodSaturationLevel above the new level to it and never adds one. A respawn
    edit only rewrites an existing position, never its dimension, angle or forced flag.
    """
    raw, root, reader = _read_stats(data)
    if reader._pos != len(raw):
        raise NbtError("Trailing data after NBT")
    out = bytearray(raw)
    if health is not None:
        at = _health_offset(root, reader, max_health, health)
        out[at:at + 4] = _FLOAT.pack(health)
    if food_level is not None:
        at, saturation_at = _food_offsets(raw, reader)
        out[at:at + 4] = _INT.pack(food_level)
        if saturation_at is not None and _FLOAT.unpack_from(raw, saturation_at)[0] > food_level:
            out[saturation_at:saturation_at + 4] = _FLOAT.pack(food_level)
    if respawn is not None:
        for at, value in zip(_respawn_offsets(raw, reader), respawn):
            out[at:at + 4] = _INT.pack(value)
    if out == raw:
        raise NbtError("Nothing would change")
    return _repack(data, out)


def decode_editable(data: bytes, max_health: MaxHealth) -> Tuple[Dict[str, Any], List[str]]:
    """``decode`` plus which of health, foodLevel and respawn ``set_stats`` accepts, from the same single pass."""
    raw, root, reader = _read_stats(data)
    if reader._pos != len(raw):
        return root, []
    checks = {
        # 1 is the lowest health an edit may set; a non-finite current value can't be shown.
        "health": lambda: math.isfinite(_FLOAT.unpack_from(raw, _health_offset(root, reader, max_health, 1.0))[0]),
        "foodLevel": lambda: _food_offsets(raw, reader),
        "respawn": lambda: _respawn_offsets(raw, reader),
    }
    return root, [name for name, check in checks.items() if _passes(check)]


def _passes(check) -> bool:
    try:
        return check() is not False
    except NbtError:
        return False


def _read_stats(data: bytes):
    raw = _decompress(data)
    reader = _Reader(raw, root_fields=_STAT_FIELDS)
    return raw, _read_root(reader), reader


def _offset(reader: "_Reader", name: str, tag: int, required: bool = True) -> Optional[int]:
    found = reader.root.get(name, [])
    if not found and not required:
        return None
    if len(found) != 1 or found[0][0] != tag:
        raise NbtError(f"Player data needs exactly one {'Float' if tag == 5 else 'Int'} {name} tag")
    return found[0][1]


def _health_offset(root: Dict[str, Any], reader: "_Reader", max_health: MaxHealth, health: float) -> int:
    limit = max_health(root)
    if limit is None or health > limit:
        raise NbtError("Health is over this player's max health")
    return _offset(reader, "Health", 5)


def _food_offsets(raw: bytes, reader: "_Reader") -> Tuple[int, Optional[int]]:
    """Offsets of the Int foodLevel and of an optional finite Float foodSaturationLevel."""
    at = _offset(reader, "foodLevel", 3)
    saturation_at = _offset(reader, "foodSaturationLevel", 5, required=False)
    if saturation_at is not None and not math.isfinite(_FLOAT.unpack_from(raw, saturation_at)[0]):
        raise NbtError("Player data has an invalid foodSaturationLevel")
    return at, saturation_at


def _respawn_offsets(raw: bytes, reader: "_Reader"):
    """Offsets of the x, y, z Ints: root respawn.pos (Int Array of 3) or root SpawnX/Y/Z, never both."""
    modern, *legacy = (reader.root.get(name, []) for name in _SPAWN_FIELDS)
    pos = reader.respawn_pos
    if (not any(legacy) and len(modern) == 1 and modern[0][0] == _COMPOUND
            and len(pos) == 1 and pos[0][0] == 11 and _INT.unpack_from(raw, pos[0][1])[0] == 3):
        return [pos[0][1] + 4 * i for i in (1, 2, 3)]  # skip the array length
    if not modern and all(len(f) == 1 and f[0][0] == 3 for f in legacy):
        return [f[0][1] for f in legacy]
    raise NbtError("Player data needs exactly one root respawn position")


def stack_limits(data: bytes, container: str) -> Dict[int, int]:
    """{slot: explicit max_stack_size} for the stacks ``set_count`` may grow."""
    raw, stacks, _ = _stacks(data, container)
    limits = {slot: _limit(raw, stack) for slot, stack in stacks.items() if 0 <= slot <= _LAST_SLOT[container]}
    return {slot: limit for slot, limit in limits.items() if limit}


def _limit(raw: bytes, stack: "_Stack"):
    """The valid explicit max_stack_size of a modern Int count, else None."""
    tag, at = stack.components.get(MAX_STACK_SIZE, (None, None))
    if (tag != 3 or _MAX_DAMAGE in stack.components or "Count" in stack.fields
            or stack.fields.get("count", (None,))[0] != 3):
        return None
    limit = _INT.unpack_from(raw, at)[0]
    return limit if 1 <= limit <= 99 else None


def _check_slots(container: str, *slots: int) -> None:
    if type(container) is not str or container not in _LAST_SLOT:
        raise NbtError("Unsupported container")
    if any(type(slot) is not int for slot in slots):  # bool is an int subclass
        raise NbtError("Slots must be integers")
    if not all(0 <= slot <= _LAST_SLOT[container] for slot in slots):
        raise NbtError("Slot is outside the container")


def _locate(data: bytes, container: str, source: int):
    raw, stacks, count_at = _stacks(data, container)
    if source not in stacks:
        raise NbtError("Source slot is empty")
    return raw, stacks, count_at


def _stacks(data: bytes, container: str):
    """Decompressed bytes, {slot: _Stack} and the list count offset."""
    raw = _decompress(data)
    reader = _Reader(raw, track=container)
    root = _read_root(reader)
    if reader._pos != len(raw):
        raise NbtError("Trailing data after NBT")
    items, spans = root.get(container), reader.stacks
    if not isinstance(items, list) or spans is None or len(spans) != len(items):
        raise NbtError(f"Player data has no valid {container} list")
    stacks = {}
    for item, span in zip(items, spans):
        if item["Slot"] in stacks:
            raise NbtError(f"{container} has two items in one slot")
        stacks[item["Slot"]] = span
    return raw, stacks, reader.count_at


def _repack(data: bytes, out) -> bytes:
    # Keep the input's encoding: gzip stays gzip, legacy raw stays raw.
    if data[:2] != b"\x1f\x8b":
        return bytes(out)
    packed = gzip.compress(out)
    if len(packed) > MAX_BYTES:
        raise NbtError("NBT data is too large")
    return packed


def _decompress(data: bytes) -> bytes:
    if data[:2] == b"\x1f\x8b":
        try:
            with gzip.GzipFile(fileobj=io.BytesIO(data)) as stream:
                data = stream.read(MAX_BYTES + 1)
        except (OSError, EOFError, zlib.error) as exc:
            raise NbtError("Corrupt gzip data") from exc
    if len(data) > MAX_BYTES:
        raise NbtError("NBT data is too large")
    return data


def _read_root(reader: "_Reader") -> Dict[str, Any]:
    if reader.scalar(1) != _COMPOUND:
        raise NbtError("Root tag is not a compound")
    reader.string()  # root name, always empty in player files
    return reader.payload(_COMPOUND, 0)


class _Stack(NamedTuple):
    slot: int  # offset of the Slot byte
    start: int
    end: int
    fields: Dict[str, Tuple[int, int]]  # direct tags: name -> (tag type, payload offset)
    components: Dict[str, Tuple[int, int]]  # same, for a compound "components"


class _Reader:
    def __init__(self, data: bytes, track: str = None, root_fields: frozenset = frozenset()):
        self._data = data
        self._pos = 0
        self._values_left = MAX_VALUES
        self._track = track
        self._root_fields = root_fields
        # Each tracked item's _Stack, in list order; None until the list is seen.
        self.stacks = None
        self.count_at = None  # offset of the tracked list's 4-byte length
        # {name: [(tag type, payload offset)]} for root_fields only; two entries already mark a duplicate.
        self.root = {}
        self.respawn_pos = []  # [(tag type, payload offset)] of the root respawn compound's direct "pos", capped at 2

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

    def payload(self, tag: int, depth: int, track: bool = False):
        """``track`` marks the top-level tracked list, then its item compounds."""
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
            if track:
                self.count_at = self._pos
            count = max(self.scalar(3), 0)  # Minecraft reads a negative length as empty
            if item_tag == _END and count:
                raise NbtError("List of End tags")
            self._spend(count)
            track = track and item_tag == _COMPOUND
            return [self.payload(item_tag, depth + 1, track) for _ in range(count)]
        if tag == _COMPOUND:
            result = {}
            item = track is True
            # {name: (tag, payload offset)} of direct children only: a tracked item's, or its components'.
            fields = track if isinstance(track, dict) else {} if item else None
            slot, start, components = None, self._pos, {} if item else None
            while (item_tag := self.scalar(1)) != _END:
                self._spend(1)
                name = self.string()
                if item and name in result:
                    raise NbtError("Item has a duplicate tag")
                if item and name == "Slot":
                    if item_tag != 1:
                        raise NbtError("Item Slot is not a byte")
                    slot = self._pos
                if fields is not None:
                    fields[name] = (item_tag, self._pos)
                if depth == 0 and name in self._root_fields:  # only the root compound sits at depth 0
                    found = self.root.setdefault(name, [])
                    if len(found) < 2:
                        found.append((item_tag, self._pos))
                tracked = self._track is not None and depth == 0 and name == self._track
                if tracked:
                    if self.stacks is not None:
                        raise NbtError(f"Duplicate {name} tag")
                    self.stacks = []
                child = tracked and item_tag == _LIST
                if item and name == "components" and item_tag == _COMPOUND:
                    child = components
                if isinstance(track, list) and name == "pos" and len(track) < 2:
                    track.append((item_tag, self._pos))
                if depth == 0 and name == "respawn" and name in self._root_fields and item_tag == _COMPOUND:
                    child = self.respawn_pos
                result[name] = self.payload(item_tag, depth + 1, child)
            if item:
                item_id = result.get("id")
                if slot is None or type(item_id) is not str or not item_id:
                    raise NbtError("Item needs a byte Slot and a non-empty string id")
                self.stacks.append(_Stack(slot, start, self._pos, fields, components))
            return result
        raise NbtError("Unknown NBT tag type")
