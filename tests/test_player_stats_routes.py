"""Route tests for health / hunger edits on saved player data (#128)."""
from __future__ import annotations

import gzip
import json
import struct

import pytest

from tests.test_nbt import (
    Byte, Compound, Double, Float, Int, IntArray, List, LongArray, Short, String, _payload, _string, encode,
)
from tests.test_player_inventory_routes import (
    _DROP, LAYOUTS, MTIME_NS, UUID, _fake_registry, _patch, _revision, _seed, _stack, _url, _write,
)

BASE = {
    "DataVersion": Int(4189),
    "Health": Float(20.0),
    "foodLevel": Int(20),
    "foodSaturationLevel": Float(5.0),
    "attributes": List([Compound({"id": String("minecraft:max_health"), "base": Double(40.0)})]),
    # Nested Health/foodLevel must never be touched.
    "ShoulderEntityLeft": Compound({"id": String("minecraft:parrot"), "Health": Float(6.0), "foodLevel": Int(3)}),
    "Inventory": List([_stack("minecraft:bread", 0)]),
    "EnderItems": List([]),
}


def _root(**over) -> dict:
    merged = {**BASE, **over}
    return {k: v for k, v in merged.items() if v is not _DROP}


def _max(base: float) -> dict:
    return {"attributes": List([Compound({"id": String("minecraft:max_health"), "base": Double(base)})])}


def _stats(client, server_id: str, **body):
    return client.patch(_url(server_id) + "/stats", json=body)


def _bak(dat):
    return dat.with_name(f"{UUID}.dat.fabricator.bak")


@pytest.mark.parametrize("compress,layout,start,body,expect", [
    # Both: lowering hunger below saturation clamps saturation to the new level.
    (True, LAYOUTS[1], {}, {"health": 13.5, "foodLevel": 4},
     {"Health": Float(13.5), "foodLevel": Int(4), "foodSaturationLevel": Float(4.0)}),
    (False, LAYOUTS[0], {}, {"health": 40}, {"Health": Float(40.0)}),               # exactly the saved max
    (True, LAYOUTS[0], {}, {"health": 1}, {"Health": Float(1.0)}),
    (False, LAYOUTS[1], {}, {"foodLevel": 12}, {"foodLevel": Int(12)}),             # saturation already lower
    (True, LAYOUTS[0], {"foodLevel": Int(3), "foodSaturationLevel": Float(2.5)},
     {"foodLevel": 20}, {"foodLevel": Int(20)}),                                    # raising never adds saturation
    (False, LAYOUTS[0], {"foodSaturationLevel": _DROP}, {"foodLevel": 0}, {"foodLevel": Int(0)}),  # none added
    (True, LAYOUTS[1], _max(2048.0), {"health": 1024}, {"Health": Float(1024.0)}),
    (False, LAYOUTS[0], {"attributes": _DROP, "Health": Float(15.0)}, {"health": 20},
     {"Health": Float(20.0)}),                                                      # default max 20
])
def test_stats_edit_rewrites_only_root_tags(client, tmp_servers_root, compress, layout, start, body, expect):
    dat = _seed(tmp_servers_root, "srv_stats", layout)
    original = _write(dat, encode(_root(**start), compress))
    first = _revision(client, "srv_stats")

    resp = _stats(client, "srv_stats", revision=first, **body)
    assert resp.status_code == 200
    data = dat.read_bytes()
    assert (data[:2] == b"\x1f\x8b") is compress
    assert (gzip.decompress(data) if compress else data) == encode(_root(**{**start, **expect}), compress=False)
    assert _bak(dat).read_bytes() == original
    assert dat.stat().st_mtime_ns == MTIME_NS

    got = client.get(_url("srv_stats")).get_json()
    assert resp.get_json()["inventoryRevision"] == got["inventoryRevision"] not in (None, first)
    if "health" in body:
        assert got["health"] == float(body["health"])
    if "foodLevel" in body:
        assert got["foodLevel"] == body["foodLevel"]

    after = dat.read_bytes()
    assert _stats(client, "srv_stats", revision=first, health=10).status_code == 409
    assert dat.read_bytes() == after


@pytest.mark.parametrize("changes", [
    {}, {"revision": _DROP, "health": 10}, {"revision": 123, "health": 10}, {"revision": None, "health": 10},
    {"health": True}, {"health": "10"}, {"health": None}, {"health": [10]},
    {"health": 0}, {"health": 0.99}, {"health": -5}, {"health": 1024.5}, {"health": 1025}, {"health": 10**400},
    {"foodLevel": True}, {"foodLevel": 5.0}, {"foodLevel": "5"}, {"foodLevel": None}, {"foodLevel": [5]},
    {"foodLevel": -1}, {"foodLevel": 21},
    {"health": 10, "extra": 1}, {"foodLevel": 5, "saturation": 3}, {"health": 10, "container": "Inventory"},
])
def test_bad_stats_shape_is_400(client, tmp_servers_root, changes):
    dat = _seed(tmp_servers_root, "srv_stats400")
    original = _write(dat, encode(_root(**_max(2048.0))))  # saved max above 1024: the cap is the hard limit
    body = {"revision": _revision(client, "srv_stats400"), **changes}

    resp = client.patch(_url("srv_stats400") + "/stats", json={k: v for k, v in body.items() if v is not _DROP})
    assert resp.status_code == 400
    assert dat.read_bytes() == original
    assert not _bak(dat).exists()


@pytest.mark.parametrize("raw", [b"not json", b"[]", b"null", b'"health": NaN', b'"health": Infinity',
                                 b'"health": -Infinity', b'"health": 1e999'])
def test_non_object_or_non_finite_body_is_400(client, tmp_servers_root, raw):
    dat = _seed(tmp_servers_root, "srv_statsraw")
    original = _write(dat, encode(_root()))
    if raw.startswith(b'"'):
        raw = b'{"revision": ' + json.dumps(_revision(client, "srv_statsraw")).encode() + b", " + raw + b"}"
    resp = client.patch(_url("srv_statsraw") + "/stats", data=raw, content_type="application/json")
    assert resp.status_code == 400
    assert dat.read_bytes() == original


def _duplicate(data: bytes, kind: int, name: str, payload: bytes) -> bytes:
    # Splice a second root tag of the same name in front of the root TAG_End.
    return data[:-1] + bytes([kind]) + _string(name) + payload + b"\x00"


@pytest.mark.parametrize("over,dup,body", [
    ({"Health": _DROP}, None, {"health": 10}),
    ({"Health": Double(20.0)}, None, {"health": 10}),
    ({"Health": Int(20)}, None, {"health": 10}),
    ({"foodLevel": _DROP}, None, {"foodLevel": 5}),
    ({"foodLevel": Byte(20)}, None, {"foodLevel": 5}),
    ({"foodLevel": Short(20)}, None, {"foodLevel": 5}),
    ({"foodLevel": Float(20.0)}, None, {"foodLevel": 5}),
    ({"foodLevel": Byte(20)}, None, {"health": 10, "foodLevel": 5}),  # one bad tag refuses the whole edit
    ({}, (5, "Health", struct.pack(">f", 9.0)), {"health": 10}),
    ({}, (3, "foodLevel", struct.pack(">i", 7)), {"foodLevel": 5}),
    ({}, None, {"health": 40.5}),                                      # above saved base max 40
    ({"attributes": _DROP}, None, {"health": 20.5}),                   # above default max 20
    (_max(float("nan")), None, {"health": 10}),                        # unusable saved max refuses health
    # No effective change: nothing to write, so no backup either.
    ({}, None, {"health": 20}),
    ({}, None, {"foodLevel": 20}),
    ({}, None, {"health": 20, "foodLevel": 20}),
    ({"Health": Float(13.3)}, None, {"health": 13.3}),                 # same float32 after rounding
    ({"Health": Float(13.3)}, None, {"health": 13.300000001}),
    # Saturation that cannot be clamped safely refuses the food edit.
    ({"foodSaturationLevel": Int(5)}, None, {"foodLevel": 4}),
    ({"foodSaturationLevel": Double(5.0)}, None, {"foodLevel": 4}),
    ({"foodSaturationLevel": Float(float("nan"))}, None, {"foodLevel": 4}),
    ({"foodSaturationLevel": Float(float("nan"))}, None, {"foodLevel": 12}),
])
def test_refused_stats_edit_is_422(client, tmp_servers_root, over, dup, body):
    dat = _seed(tmp_servers_root, "srv_stats422")
    data = encode(_root(**over), compress=False)
    original = _write(dat, _duplicate(data, *dup) if dup else data)

    resp = _stats(client, "srv_stats422", revision=_revision(client, "srv_stats422"), **body)
    assert resp.status_code == 422
    assert dat.read_bytes() == original
    assert not _bak(dat).exists()


@pytest.mark.parametrize("change", ["content", "inventory", "live"])
def test_stale_or_live_is_409(client, tmp_servers_root, monkeypatch, change):
    dat = _seed(tmp_servers_root, "srv_stats409")
    _write(dat, encode(_root()))
    revision = _revision(client, "srv_stats409")
    if change == "content":  # same mtime, new bytes
        _write(dat, encode(_root(foodLevel=Int(19))))
    elif change == "inventory":
        moved = _patch(client, "srv_stats409", revision=revision, container="Inventory", source=0, target=3)
        assert moved.status_code == 200
    else:
        _fake_registry(monkeypatch, dat.parents[2], "running")
    before = dat.read_bytes()
    bak = _bak(dat).read_bytes() if _bak(dat).exists() else None

    resp = _stats(client, "srv_stats409", revision=revision, health=10, foodLevel=5)
    assert resp.status_code == 409
    assert dat.read_bytes() == before
    assert (_bak(dat).read_bytes() if _bak(dat).exists() else None) == bak


def test_stats_patch_is_never_bucket():
    from backend.auth.buckets import BUCKETS
    assert BUCKETS.get(("PATCH", "/api/servers/<server_id>/players/<uuid>/data/stats")) == "never"


# --- respawn (#128) ---------------------------------------------------------

# Lookalike respawn data nested below root must never be read or touched.
NEST = {"RootVehicle": Compound({"Entity": Compound({
    "respawn": Compound({"pos": IntArray([7, 7, 7])}), "SpawnX": Int(7), "SpawnY": Int(7), "SpawnZ": Int(7),
})})}


def _modern(x, y, z) -> dict:
    return {"respawn": Compound({"dimension": String("minecraft:the_nether"), "pos": IntArray([x, y, z]),
                                 "angle": Float(90.0), "forced": Byte(1)})}


def _legacy(x, y, z) -> dict:
    return {"SpawnX": Int(x), "SpawnY": Int(y), "SpawnZ": Int(z), "SpawnDimension": String("minecraft:the_nether"),
            "SpawnForced": Byte(1), "SpawnAngle": Float(90.0)}


START = (10, 64, -10)


@pytest.mark.parametrize("compress,layout,shape,pos,extra,expect", [
    (True, LAYOUTS[0], _modern, (29999984, -64, -29999984), {}, {}),          # inclusive editor limits
    (False, LAYOUTS[1], _legacy, (-29999984, 319, 29999984), {}, {}),
    (False, LAYOUTS[0], _modern, (0, 64, 0), {"health": 13.5}, {"Health": Float(13.5)}),
    (True, LAYOUTS[1], _legacy, (10, 65, -10), {"health": 13.5}, {"Health": Float(13.5)}),
])
def test_respawn_edit_rewrites_only_root_position(client, tmp_servers_root, compress, layout, shape, pos, extra,
                                                  expect):
    dat = _seed(tmp_servers_root, "srv_spawn", layout)
    original = _write(dat, encode(_root(**NEST, **shape(*START)), compress))
    first = _revision(client, "srv_spawn")

    resp = _stats(client, "srv_spawn", revision=first, respawn=dict(zip("xyz", pos)), **extra)
    assert resp.status_code == 200
    data = dat.read_bytes()
    assert (data[:2] == b"\x1f\x8b") is compress
    assert (gzip.decompress(data) if compress else data) == encode(
        _root(**NEST, **shape(*pos), **expect), compress=False)
    assert _bak(dat).read_bytes() == original
    assert dat.stat().st_mtime_ns == MTIME_NS
    assert resp.get_json()["inventoryRevision"] not in (None, first)


def _pos(**over) -> dict:
    merged = {"x": 1, "y": 70, "z": 1, **over}
    return {k: v for k, v in merged.items() if v is not _DROP}


@pytest.mark.parametrize("respawn", [
    None, [1, 70, 1], "1,70,1", {}, _pos(z=_DROP), _pos(dimension="minecraft:overworld"),
    _pos(x=1.0), _pos(y=70.0), _pos(x=True), _pos(z="1"), _pos(y=None), _pos(x=10**400),
    _pos(x=29999985), _pos(x=-29999985), _pos(z=29999985), _pos(z=-29999985), _pos(y=-65), _pos(y=320),
])
def test_bad_respawn_shape_is_400(client, tmp_servers_root, respawn):
    dat = _seed(tmp_servers_root, "srv_spawn400")
    original = _write(dat, encode(_root(**_modern(*START))))

    resp = _stats(client, "srv_spawn400", revision=_revision(client, "srv_spawn400"), respawn=respawn)
    assert resp.status_code == 400
    assert dat.read_bytes() == original
    assert not _bak(dat).exists()


@pytest.mark.parametrize("over,dup,body", [
    ({}, None, {"respawn": _pos()}),                                            # nested lookalikes only
    ({"respawn": IntArray([1, 70, 1])}, None, {"respawn": _pos()}),
    ({"respawn": Compound({"dimension": String("minecraft:overworld")})}, None, {"respawn": _pos()}),
    ({"respawn": Compound({"pos": List([Int(1), Int(2), Int(3)])})}, None, {"respawn": _pos()}),
    ({"respawn": Compound({"pos": LongArray([1, 2, 3])})}, None, {"respawn": _pos()}),
    ({"respawn": Compound({"pos": IntArray([1, 2])})}, None, {"respawn": _pos()}),
    ({"respawn": Compound({"pos": IntArray([1, 2, 3, 4])})}, None, {"respawn": _pos()}),
    ({"SpawnX": Int(1), "SpawnY": Int(2)}, None, {"respawn": _pos()}),          # incomplete legacy
    ({**_legacy(*START), "SpawnY": Double(64.0)}, None, {"respawn": _pos()}),
    ({**_modern(*START), **_legacy(*START)}, None, {"respawn": _pos()}),        # both layouts
    (_modern(*START), (10, "respawn", _payload(Compound({"pos": IntArray([1, 2, 3])}))), {"respawn": _pos()}),
    (_legacy(*START), (3, "SpawnX", struct.pack(">i", 5)), {"respawn": _pos()}),
    (_modern(*START), None, {"respawn": dict(zip("xyz", START))}),            # unchanged
    (_legacy(*START), None, {"respawn": dict(zip("xyz", START))}),
    # No partial save: one refused part refuses the whole edit.
    ({}, None, {"health": 10, "respawn": _pos()}),
    ({**_modern(*START), "Health": Double(20.0)}, None, {"health": 10, "respawn": _pos()}),
])
def test_refused_respawn_edit_is_422(client, tmp_servers_root, over, dup, body):
    dat = _seed(tmp_servers_root, "srv_spawn422")
    data = encode(_root(**NEST, **over), compress=False)
    original = _write(dat, _duplicate(data, *dup) if dup else data)

    resp = _stats(client, "srv_spawn422", revision=_revision(client, "srv_spawn422"), **body)
    assert resp.status_code == 422
    assert dat.read_bytes() == original
    assert not _bak(dat).exists()


# --- editableStats on GET (#128) --------------------------------------------

def _dup_pos_respawn() -> tuple:
    # Modern respawn compound holding two direct "pos" IntArrays (type 11).
    inner = _payload(_modern(*START)["respawn"])
    extra = bytes([11]) + _string("pos") + struct.pack(">4i", 3, 1, 2, 3)
    return 10, "respawn", inner[:-1] + extra + b"\x00"


ALL = {"health", "foodLevel", "respawn"}


@pytest.mark.parametrize("over,dup,expect", [
    (_modern(*START), None, ALL),
    (_legacy(*START), None, ALL),
    ({}, None, {"health", "foodLevel"}),                                        # nested lookalikes only
    ({"foodSaturationLevel": _DROP}, None, {"health", "foodLevel"}),            # saturation optional
    ({"attributes": _DROP}, None, {"health", "foodLevel"}),                     # default max 20
    # Mixed or ambiguous respawn layouts.
    ({**_modern(*START), **_legacy(*START)}, None, {"health", "foodLevel"}),
    ({**_modern(*START), "SpawnX": Int(1)}, None, {"health", "foodLevel"}),
    ({"SpawnX": Int(1), "SpawnY": Int(2)}, None, {"health", "foodLevel"}),
    ({**_legacy(*START), "SpawnY": Double(64.0)}, None, {"health", "foodLevel"}),
    ({}, _dup_pos_respawn(), {"health", "foodLevel"}),                          # duplicate direct pos
    (_modern(*START), (10, "respawn", _payload(Compound({"pos": IntArray([1, 2, 3])}))), {"health", "foodLevel"}),
    # Health.
    ({"Health": Double(20.0)}, None, {"foodLevel"}),
    ({"Health": _DROP}, None, {"foodLevel"}),
    ({}, (5, "Health", struct.pack(">f", 9.0)), {"foodLevel"}),
    (_max(float("nan")), None, {"foodLevel"}),
    (_max(0.5), None, {"foodLevel"}),
    # Food / saturation.
    ({"foodLevel": Byte(20)}, None, {"health"}),
    ({}, (3, "foodLevel", struct.pack(">i", 7)), {"health"}),
    ({"foodSaturationLevel": Int(5)}, None, {"health"}),
    ({"foodSaturationLevel": Double(5.0)}, None, {"health"}),
    ({"foodSaturationLevel": Float(float("nan"))}, None, {"health"}),
    ({"foodSaturationLevel": Float(float("inf"))}, None, {"health"}),
])
def test_get_lists_editable_stats(client, tmp_servers_root, over, dup, expect):
    dat = _seed(tmp_servers_root, "srv_editable")
    data = encode(_root(**NEST, **over), compress=False)
    _write(dat, _duplicate(data, *dup) if dup else data)

    body = client.get(_url("srv_editable")).get_json()
    assert body["inventoryRevision"] is not None
    assert isinstance(body["editableStats"], list)
    assert set(body["editableStats"]) == expect
    assert len(body["editableStats"]) == len(expect)


def test_duplicate_direct_pos_patch_is_422(client, tmp_servers_root):
    dat = _seed(tmp_servers_root, "srv_duppos")
    original = _write(dat, _duplicate(encode(_root(), compress=False), *_dup_pos_respawn()))

    resp = _stats(client, "srv_duppos", revision=_revision(client, "srv_duppos"), respawn=_pos())
    assert resp.status_code == 422
    assert dat.read_bytes() == original
    assert not _bak(dat).exists()


def test_running_server_lists_no_editable_stats(client, tmp_servers_root, monkeypatch):
    dat = _seed(tmp_servers_root, "srv_editlive")
    _write(dat, encode(_root(**_modern(*START))))
    _fake_registry(monkeypatch, dat.parents[2], "running")

    body = client.get(_url("srv_editlive")).get_json()
    assert body["inventoryRevision"] is None
    assert body["editableStats"] == []
