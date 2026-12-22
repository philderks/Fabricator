"""Unit tests for backend.server.players.playerdata."""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from backend.server.players.playerdata import PlayerDataError, load_player_data
from backend.utils.time import iso_z_from_timestamp
from tests.test_nbt import (
    Byte, Compound, Double, Float, Int, IntArray, List, Short, String, encode,
)

_UUID = "11111111-2222-3333-4444-555555555555"
_MTIME = 1_600_000_000

_LEGACY = {
    "DataVersion": Int(3465),
    "Health": Float(17.5),
    "foodLevel": Int(18),
    "foodSaturationLevel": Float(2.5),
    "XpLevel": Int(30),
    "playerGameType": Int(0),
    "Pos": List([Double(1.5), Double(64.0), Double(-8.25)]),
    "Dimension": String("minecraft:the_nether"),
    "SpawnX": Int(10),
    "SpawnY": Int(70),
    "SpawnZ": Int(-20),
    "SpawnDimension": String("minecraft:overworld"),
    "Attributes": List([
        Compound({"Name": String("minecraft:generic.armor"), "Base": Double(0.0)}),
        Compound({"Name": String("minecraft:generic.max_health"), "Base": Double(24.0)}),
    ]),
    "Inventory": List([
        Compound({"Slot": Byte(9), "id": String("minecraft:dirt"), "Count": Byte(64)}),
        Compound({
            "Slot": Byte(0), "id": String("minecraft:diamond_sword"), "Count": Byte(1),
            "tag": Compound({"display": Compound({"Name": String('{"text":"Slicer"}')})}),
        }),
        Compound({"Slot": Byte(100), "id": String("minecraft:iron_boots"), "Count": Byte(1)}),
        Compound({"Slot": Byte(103), "id": String("minecraft:iron_helmet"), "Count": Byte(1)}),
        Compound({"Slot": Byte(-106), "id": String("minecraft:shield"), "Count": Byte(1)}),
    ]),
    "EnderItems": List([
        Compound({"Slot": Byte(26), "id": String("minecraft:elytra"), "Count": Byte(1)}),
    ]),
}

_MODERN = {
    "DataVersion": Int(4325),
    "Health": Float(20.0),
    "playerGameType": Int(1),
    "attributes": List([
        Compound({"id": String("minecraft:max_health"), "base": Double(20.0)}),
    ]),
    "respawn": Compound({
        "pos": IntArray([5, 65, 6]), "dimension": String("minecraft:the_nether"),
    }),
    "Inventory": List([
        Compound({
            "Slot": Byte(8), "id": String("create:brass_ingot"), "count": Int(80),
            "components": Compound({
                "minecraft:custom_name": Compound({
                    "text": String("Shiny "),
                    "extra": List([Compound({"text": String("Brass")})]),
                }),
                "minecraft:damage": Int(3),
            }),
        }),
    ]),
    "equipment": Compound({
        "chest": Compound({"id": String("minecraft:elytra"), "count": Int(1)}),
        "offhand": Compound({"id": String("minecraft:torch"), "count": Int(16)}),
    }),
}

_NO_EQUIPMENT = {"head": None, "chest": None, "legs": None, "feet": None, "offhand": None}


def _write(install: Path, content, layout="playerdata", suffix=".dat", mtime=_MTIME) -> Path:
    folder = install / "world" / layout
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{_UUID}{suffix}"
    path.write_bytes(content if isinstance(content, bytes) else encode(content))
    os.utime(path, (mtime, mtime))
    return path


def _load(install: Path):
    return load_player_data(install, "world", _UUID)


def test_legacy_format(tmp_path):
    _write(tmp_path, _LEGACY)
    assert _load(tmp_path) == {
        "health": 17.5,
        "maxHealth": 24.0,
        "foodLevel": 18,
        "saturation": 2.5,
        "xpLevel": 30,
        "gameMode": "survival",
        "position": {"x": 1.5, "y": 64.0, "z": -8.25},
        "dimension": "minecraft:the_nether",
        "respawn": {
            "position": {"x": 10.0, "y": 70.0, "z": -20.0},
            "dimension": "minecraft:overworld",
        },
        "inventory": [
            {"slot": 0, "id": "minecraft:diamond_sword", "count": 1, "customName": "Slicer"},
            {"slot": 9, "id": "minecraft:dirt", "count": 64},
        ],
        "equipment": {
            **_NO_EQUIPMENT,
            "head": {"id": "minecraft:iron_helmet", "count": 1},
            "feet": {"id": "minecraft:iron_boots", "count": 1},
            "offhand": {"id": "minecraft:shield", "count": 1},
        },
        "enderChest": [{"slot": 26, "id": "minecraft:elytra", "count": 1}],
        "dataVersion": 3465,
        "savedAt": iso_z_from_timestamp(_MTIME),
    }


def test_modern_format(tmp_path):
    _write(tmp_path, _MODERN)
    data = _load(tmp_path)
    assert data["maxHealth"] == 20.0
    assert data["gameMode"] == "creative"
    assert data["respawn"] == {
        "position": {"x": 5.0, "y": 65.0, "z": 6.0},
        "dimension": "minecraft:the_nether",
    }
    assert data["inventory"] == [
        {"slot": 8, "id": "create:brass_ingot", "count": 80, "customName": "Shiny Brass"},
    ]
    assert data["equipment"] == {
        **_NO_EQUIPMENT,
        "chest": {"id": "minecraft:elytra", "count": 1},
        "offhand": {"id": "minecraft:torch", "count": 16},
    }


def test_pre_1_16_numeric_dimension(tmp_path):
    _write(tmp_path, {
        "Dimension": Int(-1), "SpawnX": Int(1), "SpawnY": Int(2), "SpawnZ": Int(3),
    })
    data = _load(tmp_path)
    assert data["dimension"] == "minecraft:the_nether"
    assert data["respawn"]["dimension"] == "minecraft:overworld"


@pytest.mark.parametrize("stored, expected", [
    ('"Slicer"', "Slicer"),                         # JSON string
    ("Slicer", "Slicer"),                           # plain text
    ("[Epic] Slicer", "[Epic] Slicer"),             # plain text that only looks like JSON
    ('["Sli",{"text":"cer"}]', "Slicer"),
    ('{"translate":"item.sword"}', None),
    ("[" * 60_000, "[" * 60_000),                   # must not blow the stack
])
def test_custom_name_strings(tmp_path, stored, expected):
    _write(tmp_path, {"Inventory": List([Compound({
        "Slot": Byte(0), "id": String("minecraft:stick"), "count": Int(1),
        "components": Compound({"minecraft:custom_name": String(stored)}),
    })])})
    assert _load(tmp_path)["inventory"][0].get("customName") == expected


def test_missing_fields_are_null(tmp_path):
    _write(tmp_path, {})
    data = _load(tmp_path)
    assert data.pop("savedAt") == iso_z_from_timestamp(_MTIME)
    assert data.pop("inventory") == []
    assert data.pop("enderChest") == []
    assert data.pop("equipment") == _NO_EQUIPMENT
    assert data.pop("maxHealth") == 20.0
    assert set(data.values()) == {None}


def test_max_health_defaults_when_not_stored(tmp_path):
    # Real files only list attributes that differ from their default.
    _write(tmp_path, {"attributes": List([
        Compound({"id": String("minecraft:attack_damage"), "base": Double(1.0)}),
        Compound({"id": String("minecraft:movement_speed"), "base": Double(0.1)}),
    ])})
    assert _load(tmp_path)["maxHealth"] == 20.0


def test_unexpected_types_do_not_crash(tmp_path):
    _write(tmp_path, {
        "Health": Float(float("nan")),
        "playerGameType": List([Int(1)]),
        "Dimension": Compound({}),
        "Pos": List([Double(1.0)]),
        "respawn": Compound({"pos": String("here")}),
        "attributes": List([
            Compound({"id": List([])}), Compound({}),
            Compound({"id": String("minecraft:max_health"), "base": String("x")}),
        ]),
        "equipment": List([]),
        "Inventory": List([
            Compound({"Slot": Byte(0)}),
            Compound({"id": String("minecraft:dirt")}),
            Compound({"Slot": Byte(1), "id": Short(276), "tag": String("x")}),
        ]),
        "EnderItems": String("nope"),
    })
    data = _load(tmp_path)
    json.dumps(data, allow_nan=False)
    for key in ("health", "gameMode", "dimension", "position", "respawn", "maxHealth"):
        assert data[key] is None
    assert data["inventory"] == [{"slot": 1, "id": "276", "count": 1}]


def test_players_data_layout(tmp_path):
    _write(tmp_path, _MODERN, layout="players/data")
    assert _load(tmp_path)["dataVersion"] == 4325


def test_newest_layout_wins(tmp_path):
    _write(tmp_path, _LEGACY)
    _write(tmp_path, _MODERN, layout="players/data", mtime=_MTIME + 60)
    data = _load(tmp_path)
    assert data["dataVersion"] == 4325
    assert data["savedAt"] == iso_z_from_timestamp(_MTIME + 60)


def test_dat_is_preferred_over_a_newer_dat_old(tmp_path):
    _write(tmp_path, _LEGACY)
    _write(tmp_path, _MODERN, suffix=".dat_old", mtime=_MTIME + 60)
    assert _load(tmp_path)["dataVersion"] == 3465


def test_dat_old_is_the_fallback(tmp_path):
    _write(tmp_path, _MODERN, suffix=".dat_old")
    assert _load(tmp_path)["dataVersion"] == 4325


def test_no_file_returns_none(tmp_path):
    assert _load(tmp_path) is None


@pytest.mark.parametrize("uuid", ["", "nope", "../../etc/passwd", _UUID + "\n"])
def test_malformed_uuid_is_rejected(tmp_path, uuid):
    _write(tmp_path, _LEGACY)
    assert load_player_data(tmp_path, "world", uuid) is None


def test_symlinked_file_is_refused(tmp_path):
    path = _write(tmp_path, _LEGACY)
    target = path.rename(path.with_name("other.dat"))
    path.symlink_to(target)
    assert _load(tmp_path) is None


def test_symlinked_folder_leaving_the_world_is_refused(tmp_path):
    install = tmp_path / "install"
    _write(tmp_path, _LEGACY)
    (install / "world").mkdir(parents=True)
    (install / "world" / "playerdata").symlink_to(tmp_path / "world" / "playerdata")
    assert _load(install) is None


def test_level_name_leaving_the_install_dir_is_refused(tmp_path):
    install = tmp_path / "install"
    install.mkdir()
    _write(tmp_path, _LEGACY)
    assert load_player_data(install, "../world", _UUID) is None


def test_corrupt_file_raises_without_a_path(tmp_path):
    _write(tmp_path, b"not nbt")
    with pytest.raises(PlayerDataError) as excinfo:
        _load(tmp_path)
    assert str(tmp_path) not in str(excinfo.value)
