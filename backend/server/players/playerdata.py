"""Read-only summary of a player's saved data file (#128).

Turns the raw NBT, whose layout changed in 1.20.5, 1.21.5 and 26.1, into one
version-independent dict. Anything missing or of an unexpected type becomes
None; mods write to these files too.
"""
import json
import math
import os
import stat
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from backend.server.players import nbt
from backend.server.players.lastseen import player_file_candidates
from backend.utils.time import iso_z_from_timestamp
from backend.utils.zip import is_within

_GAME_MODES = {0: "survival", 1: "creative", 2: "adventure", 3: "spectator"}
_OVERWORLD = "minecraft:overworld"
# Numeric dimension ids, used before 1.16.
_LEGACY_DIMENSIONS = {-1: "minecraft:the_nether", 0: _OVERWORLD, 1: "minecraft:the_end"}
_MAX_HEALTH_IDS = {"max_health", "generic.max_health", "generic.maxHealth"}
# Minecraft omits the max_health attribute from the player file while it is at this default.
_DEFAULT_MAX_HEALTH = 20.0
# Equipment slot -> its Inventory slot number before 1.21.5.
_LEGACY_EQUIPMENT = {"head": 103, "chest": 102, "legs": 101, "feet": 100, "offhand": -106}


class PlayerDataError(Exception):
    """The player's data file exists but can't be read."""


def load_player_data(install_path: Path, level_name: str, uuid: str) -> Optional[Dict[str, Any]]:
    """Summarise ``uuid``'s saved data, or None when there is no data file."""
    found = read_player_file(install_path, level_name, uuid)
    return None if found is None else summarise(found[1], found[2])


def read_player_file(install_path: Path, level_name: str, uuid: str) -> Optional[Tuple[Path, bytes, float]]:
    """The selected data file with its raw bytes and mtime, or None when there is none."""
    try:
        path = _find_file(install_path, level_name, uuid)
        if path is None:
            return None
        with path.open("rb") as handle:
            mtime = os.fstat(handle.fileno()).st_mtime
            data = handle.read(nbt.MAX_BYTES + 1)
    # resolve() raises RuntimeError on a symlink loop, ValueError on a NUL byte.
    except (OSError, ValueError, RuntimeError) as exc:
        raise PlayerDataError("The saved player data could not be read") from exc
    return path, data, mtime


def summarise(data: bytes, mtime: float, editable: bool = False) -> Dict[str, Any]:
    """The summary; ``editable`` adds ``editableStats`` from the same decode."""
    try:
        raw, stats = nbt.decode_editable(data, max_health) if editable else (nbt.decode(data), None)
    except nbt.NbtError as exc:
        raise PlayerDataError("The saved player data could not be read") from exc
    limits = {name: _stack_limits(data, raw, name) for name in ("Inventory", "EnderItems")}
    summary = {**_summarise(raw, limits), "savedAt": iso_z_from_timestamp(mtime)}
    return summary if stats is None else {**summary, "editableStats": stats}


def _stack_limits(data: bytes, raw: Dict[str, Any], container: str) -> Dict[int, int]:
    # Only lists holding an explicit max_stack_size pay for the second, offset-tracking pass.
    if not any(nbt.MAX_STACK_SIZE in _dict(_dict(e).get("components")) for e in _list(raw.get(container))):
        return {}
    try:
        return nbt.stack_limits(data, container)
    except nbt.NbtError:  # the list can't be edited, so no stack can grow
        return {}


def _find_file(install_path: Path, level_name: str, uuid: str) -> Optional[Path]:
    """The newest ``.dat``, or the newest ``.dat_old`` when there is no ``.dat``."""
    world = install_path / level_name
    if not is_within(install_path, world):
        return None
    candidates = player_file_candidates(install_path, level_name, uuid)
    for suffix in (".dat", ".dat_old"):
        found = []
        for path in candidates:
            if path.suffix != suffix:
                continue
            try:
                info = path.lstat()
            except (FileNotFoundError, NotADirectoryError):
                continue
            # lstat: a symlinked file is refused, not followed.
            if stat.S_ISREG(info.st_mode) and is_within(world, path):
                found.append((info.st_mtime, path))
        if found:
            return max(found)[1]
    return None


def _summarise(raw: Dict[str, Any], limits: Dict[str, Dict[int, int]]) -> Dict[str, Any]:
    slots = _items_by_slot(raw.get("Inventory"), limits["Inventory"])
    worn = _dict(raw.get("equipment"))
    ender = _items_by_slot(raw.get("EnderItems"), limits["EnderItems"])
    return {
        "health": _number(raw.get("Health")),
        "maxHealth": max_health(raw),
        "foodLevel": _int(raw.get("foodLevel")),
        "saturation": _number(raw.get("foodSaturationLevel")),
        "xpLevel": _int(raw.get("XpLevel")),
        "gameMode": _GAME_MODES.get(_int(raw.get("playerGameType"))),
        "position": _position(raw.get("Pos")),
        "dimension": _dimension(raw.get("Dimension")),
        "respawn": _respawn(raw),
        "inventory": [slots[n] for n in range(36) if n in slots],
        "equipment": {
            name: _item(worn.get(name)) or _without_slot(slots.get(legacy_slot))
            for name, legacy_slot in _LEGACY_EQUIPMENT.items()
        },
        "enderChest": [ender[n] for n in range(27) if n in ender],
        "dataVersion": _int(raw.get("DataVersion")),
    }


def _dict(value) -> dict:
    return value if isinstance(value, dict) else {}


def _list(value) -> list:
    return value if isinstance(value, list) else []


def _int(value) -> Optional[int]:
    return value if isinstance(value, int) else None


def _number(value) -> Optional[float]:
    # NaN and infinity are legal NBT but not legal JSON.
    if isinstance(value, (int, float)) and math.isfinite(value):
        return float(value)
    return None


def _position(value) -> Optional[Dict[str, float]]:
    coords = [_number(v) for v in _list(value)[:3]]
    if len(coords) < 3 or None in coords:
        return None
    return dict(zip("xyz", coords))


def _dimension(value) -> Optional[str]:
    return value if isinstance(value, str) else _LEGACY_DIMENSIONS.get(_int(value))


def _respawn(raw: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    modern = _dict(raw.get("respawn"))
    if modern:
        pos, dimension = modern.get("pos"), modern.get("dimension")
    else:
        pos = [raw.get(key) for key in ("SpawnX", "SpawnY", "SpawnZ")]
        dimension = raw.get("SpawnDimension")
    position = _position(pos)
    if position is None:
        return None
    # Minecraft itself falls back to the overworld when no dimension is stored.
    return {"position": position, "dimension": _dimension(dimension) or _OVERWORLD}


def max_health(raw: Dict[str, Any]) -> Optional[float]:
    # shortcut: base value only, apply the attribute's modifiers if modded max health matters
    for entry in _list(raw.get("attributes")) + _list(raw.get("Attributes")):
        entry = _dict(entry)
        name = entry.get("id", entry.get("Name"))
        if isinstance(name, str) and name.removeprefix("minecraft:") in _MAX_HEALTH_IDS:
            return _number(entry.get("base", entry.get("Base")))
    return _DEFAULT_MAX_HEALTH


def _items_by_slot(value, limits: Dict[int, int]) -> Dict[int, Dict[str, Any]]:
    result = {}
    for entry in _list(value):
        item = _item(entry)
        slot = _int(_dict(entry).get("Slot"))
        if item and slot is not None:
            result[slot] = {"slot": slot, **item}
            if slot in limits:  # only inside the container's range, so never on legacy equipment
                result[slot]["maxStackSize"] = limits[slot]
    return result


def _without_slot(item: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    return {k: v for k, v in item.items() if k != "slot"} if item else None


def _item(value) -> Optional[Dict[str, Any]]:
    raw = _dict(value)
    item_id = raw.get("id")
    if not isinstance(item_id, (str, int)):  # numeric before 1.8
        return None
    count = _int(raw.get("count", raw.get("Count")))
    item = {"id": str(item_id), "count": 1 if count is None else count}
    name = _custom_name(raw)
    if name:
        item["customName"] = name
    return item


def _custom_name(raw: Dict[str, Any]) -> Optional[str]:
    value = _dict(raw.get("components")).get("minecraft:custom_name")
    if value is None:
        value = _dict(_dict(raw.get("tag")).get("display")).get("Name")
    # A JSON string from 1.13 to 1.21.4, plain text or NBT otherwise.
    if isinstance(value, str) and value[:1] in ('"', "{", "["):
        try:
            value = json.loads(value)
        except (ValueError, RecursionError):
            pass
    return _plain_text(value)


def _plain_text(component) -> Optional[str]:
    """The literal text of a component and its direct children, unstyled."""
    parts: List[Any] = component if isinstance(component, list) else [component]
    if isinstance(component, dict):
        parts = [component, *_list(component.get("extra"))]
    texts = [part.get("text") if isinstance(part, dict) else part for part in parts]
    return "".join(text for text in texts if isinstance(text, str)) or None
