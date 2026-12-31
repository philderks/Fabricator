"""Route tests for inventory slot edits on saved player data (#128)."""
from __future__ import annotations

import gzip
import json
import os
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from backend.server.players.nbt import decode
from tests.test_nbt import Byte, Compound, Int, List, Short, String, _string, encode
from tests.test_players_routes import _seed_server

UUID = "abcdef11-2222-3333-4444-555555555555"
MTIME_NS = 1_600_000_000_123_456_789
LAYOUTS = [("world", "playerdata"), ("world", "players", "data")]


def _stack(item_id: str, slot: int) -> Compound:
    return Compound({"id": String(item_id), "count": Int(1), "Slot": Byte(slot)})


def _player(inventory=None, ender=None) -> bytes:
    inventory = inventory or {0: "minecraft:bread", 5: "minecraft:stone"}
    ender = ender or {0: "minecraft:diamond", 26: "minecraft:apple"}
    return encode({
        "DataVersion": Int(4189),
        "Inventory": List([_stack(i, s) for s, i in inventory.items()]),
        "EnderItems": List([_stack(i, s) for s, i in ender.items()]),
    })


def _seed(tmp_root, server_id: str, layout=LAYOUTS[0]) -> Path:
    folder = _seed_server(Path(tmp_root), server_id).joinpath(*layout)
    folder.mkdir(parents=True)
    dat = folder / f"{UUID}.dat"
    dat.write_bytes(_player())
    os.utime(dat, ns=(MTIME_NS, MTIME_NS))
    return dat


def _url(server_id: str) -> str:
    return f"/api/servers/{server_id}/players/{UUID}/data"


def _revision(client, server_id: str):
    resp = client.get(_url(server_id))
    assert resp.status_code == 200
    body = resp.get_json()
    assert "inventoryRevision" in body
    return body["inventoryRevision"]


def _patch(client, server_id: str, **body):
    return client.patch(_url(server_id) + "/inventory", json=body)


def _slots(items) -> dict:
    return {item["slot"]: item["id"] for item in items}


def _fake_registry(monkeypatch, install: Path, status: str) -> None:
    fake = MagicMock()
    fake.get_status.return_value = {"status": status}
    fake.resolve_install_path.return_value = install
    monkeypatch.setattr("backend.server.players.routes._registry", lambda: fake)
    monkeypatch.setattr("backend.server.players.routes.players_live.list_online", lambda *_: [])


@pytest.mark.parametrize("layout", LAYOUTS)
def test_move_and_swap_back_up_once_and_keep_mtime(client, tmp_servers_root, layout):
    dat = _seed(tmp_servers_root, "srv_inv", layout)
    original = dat.read_bytes()
    old = dat.with_name(f"{UUID}.dat_old")
    old.write_bytes(b"previous save")
    os.utime(old, ns=(MTIME_NS - 10**9, MTIME_NS - 10**9))

    first = _revision(client, "srv_inv")
    assert isinstance(first, str) and first

    # Move into an empty slot.
    resp = _patch(client, "srv_inv", revision=first, container="Inventory", source=0, target=3)
    assert resp.status_code == 200
    bak = dat.with_name(f"{UUID}.dat.fabricator.bak")
    assert bak.read_bytes() == original
    assert dat.stat().st_mtime_ns == MTIME_NS  # last seen must not jump to "now"
    assert old.read_bytes() == b"previous save"
    assert old.stat().st_mtime_ns == MTIME_NS - 10**9

    body = client.get(_url("srv_inv")).get_json()
    assert _slots(body["inventory"]) == {3: "minecraft:bread", 5: "minecraft:stone"}
    second = body["inventoryRevision"]
    assert isinstance(second, str) and second and second != first

    # The first revision is now stale.
    resp = _patch(client, "srv_inv", revision=first, container="EnderItems", source=0, target=26)
    assert resp.status_code == 409

    # Swap two occupied ender chest slots.
    resp = _patch(client, "srv_inv", revision=second, container="EnderItems", source=0, target=26)
    assert resp.status_code == 200
    body = client.get(_url("srv_inv")).get_json()
    assert _slots(body["enderChest"]) == {0: "minecraft:apple", 26: "minecraft:diamond"}
    assert _slots(body["inventory"]) == {3: "minecraft:bread", 5: "minecraft:stone"}
    assert dat.stat().st_mtime_ns == MTIME_NS
    assert old.read_bytes() == b"previous save"


def test_same_mtime_content_change_is_stale(client, tmp_servers_root):
    dat = _seed(tmp_servers_root, "srv_invstale")
    revision = _revision(client, "srv_invstale")

    changed = _player(inventory={0: "minecraft:bread", 6: "minecraft:stone"})
    dat.write_bytes(changed)
    os.utime(dat, ns=(MTIME_NS, MTIME_NS))

    resp = _patch(client, "srv_invstale", revision=revision, container="Inventory", source=0, target=3)
    assert resp.status_code == 409
    assert dat.read_bytes() == changed
    assert not dat.with_name(f"{UUID}.dat.fabricator.bak").exists()


@pytest.mark.parametrize("status", ["running", "starting"])
def test_live_server_is_refused(client, tmp_servers_root, monkeypatch, status):
    dat = _seed(tmp_servers_root, "srv_invlive")
    original = dat.read_bytes()
    revision = _revision(client, "srv_invlive")
    _fake_registry(monkeypatch, dat.parents[2], status)

    assert _revision(client, "srv_invlive") is None
    resp = _patch(client, "srv_invlive", revision=revision, container="Inventory", source=0, target=3)
    assert resp.status_code == 409
    assert dat.read_bytes() == original
    assert not dat.with_name(f"{UUID}.dat.fabricator.bak").exists()


def test_dat_old_only_is_read_only(client, tmp_servers_root):
    dat = _seed(tmp_servers_root, "srv_invold")
    original = dat.read_bytes()
    old = dat.rename(dat.with_name(f"{UUID}.dat_old"))

    assert _revision(client, "srv_invold") is None
    resp = _patch(client, "srv_invold", revision="anything", container="Inventory", source=0, target=3)
    assert resp.status_code in (404, 409)
    assert old.read_bytes() == original
    assert sorted(p.name for p in old.parent.iterdir()) == [f"{UUID}.dat_old"]


def test_symlinked_dat_is_refused(client, tmp_servers_root):
    dat = _seed(tmp_servers_root, "srv_invlink")
    original = dat.read_bytes()
    outside = Path(tmp_servers_root) / "outside.dat"
    dat.rename(outside)
    dat.symlink_to(outside)

    resp = _patch(client, "srv_invlink", revision="anything", container="Inventory", source=0, target=3)
    assert resp.status_code in (404, 409)
    assert outside.read_bytes() == original
    assert dat.is_symlink()
    assert not dat.with_name(f"{UUID}.dat.fabricator.bak").exists()


def test_backup_replace_failure_leaves_dat_intact(client, tmp_servers_root, monkeypatch):
    dat = _seed(tmp_servers_root, "srv_invfail")
    original = dat.read_bytes()
    revision = _revision(client, "srv_invfail")

    def boom(src, dst, *a, **kw):
        raise OSError(f"disk full: {src} -> {dst}")
    monkeypatch.setattr(os, "replace", boom)

    resp = _patch(client, "srv_invfail", revision=revision, container="Inventory", source=0, target=3)
    assert resp.status_code == 422
    assert set(resp.get_json()) == {"error"}
    text = resp.get_data(as_text=True)
    assert str(tmp_servers_root) not in text
    assert ".dat" not in text
    assert dat.read_bytes() == original
    assert dat.stat().st_mtime_ns == MTIME_NS
    assert sorted(p.name for p in dat.parent.iterdir()) == [f"{UUID}.dat"]


def test_level_name_switch_to_identical_world_is_stale(client, tmp_servers_root):
    # Same relative path and same bytes in another world: the old revision must not carry over.
    dat = _seed(tmp_servers_root, "srv_invlevel")
    original = dat.read_bytes()
    revision = _revision(client, "srv_invlevel")
    install = dat.parents[2]
    other = install / "world2" / "playerdata" / f"{UUID}.dat"
    other.parent.mkdir(parents=True)
    other.write_bytes(original)
    os.utime(other, ns=(MTIME_NS, MTIME_NS))
    (install / "server.properties").write_text("level-name=world2\n", encoding="utf-8")

    resp = _patch(client, "srv_invlevel", revision=revision, container="Inventory", source=0, target=3)
    assert resp.status_code == 409
    assert other.read_bytes() == original
    assert dat.read_bytes() == original
    assert not other.with_name(f"{UUID}.dat.fabricator.bak").exists()


def test_external_write_during_backup_publish_is_not_clobbered(client, tmp_servers_root, monkeypatch):
    dat = _seed(tmp_servers_root, "srv_invrace")
    revision = _revision(client, "srv_invrace")
    newer = _player(inventory={0: "minecraft:bread", 7: "minecraft:emerald"})
    real_replace = os.replace

    def replace_then_external_save(src, dst, *a, **kw):
        real_replace(src, dst, *a, **kw)
        if str(dst).endswith(".fabricator.bak"):  # the game (or anyone) saves right after the backup lands
            dat.write_bytes(newer)
    monkeypatch.setattr(os, "replace", replace_then_external_save)

    resp = _patch(client, "srv_invrace", revision=revision, container="Inventory", source=0, target=3)
    assert resp.status_code == 409
    assert dat.read_bytes() == newer


@pytest.mark.parametrize("stored", ["missing", "unknown", None, ""])
def test_missing_or_unknown_stored_status_fails_closed(client, tmp_servers_root, stored):
    dat = _seed(tmp_servers_root, "srv_invstatus")
    original = dat.read_bytes()
    revision = _revision(client, "srv_invstatus")
    index = Path(tmp_servers_root) / "servers.json"
    records = json.loads(index.read_text())
    for record in records:
        if record["id"] == "srv_invstatus":
            if stored == "missing":
                record.pop("status")
            else:
                record["status"] = stored
    index.write_text(json.dumps(records), encoding="utf-8")

    assert _revision(client, "srv_invstatus") is None
    resp = _patch(client, "srv_invstatus", revision=revision, container="Inventory", source=0, target=3)
    assert resp.status_code == 409
    assert dat.read_bytes() == original
    assert not dat.with_name(f"{UUID}.dat.fabricator.bak").exists()


def test_inventory_patch_is_never_bucket():
    from backend.auth.buckets import BUCKETS
    key = ("PATCH", "/api/servers/<server_id>/players/<uuid>/data/inventory")
    assert BUCKETS.get(key) == "never"


def test_player_who_never_joined_is_404(client, tmp_servers_root):
    install = _seed_server(Path(tmp_servers_root), "srv_invnever")
    resp = _patch(client, "srv_invnever", revision="anything", container="Inventory", source=0, target=3)
    assert resp.status_code == 404
    assert not (install / "world").exists()


@pytest.mark.parametrize("changes", [
    {"revision": None}, {"revision": 123}, {"revision": True},
    {"container": "inventory"}, {"container": "Armor"}, {"container": None},
    {"source": True}, {"target": False}, {"source": "0"}, {"target": 3.0}, {"source": None},
    {"source": -1}, {"target": 36}, {"container": "EnderItems", "target": 27},
])
def test_malformed_body_is_400(client, tmp_servers_root, changes):
    dat = _seed(tmp_servers_root, "srv_invbad")
    original = dat.read_bytes()
    body = {"revision": _revision(client, "srv_invbad"), "container": "Inventory", "source": 0, "target": 3}
    body.update(changes)
    body = {k: v for k, v in body.items() if v is not None}

    resp = _patch(client, "srv_invbad", **body)
    assert resp.status_code == 400
    assert dat.read_bytes() == original
    assert not dat.with_name(f"{UUID}.dat.fabricator.bak").exists()


@pytest.mark.parametrize("raw", [b"not json", b"[]", b"null"])
def test_non_object_body_is_400(client, tmp_servers_root, raw):
    dat = _seed(tmp_servers_root, "srv_invraw")
    original = dat.read_bytes()
    resp = client.patch(_url("srv_invraw") + "/inventory", data=raw, content_type="application/json")
    assert resp.status_code == 400
    assert dat.read_bytes() == original


def _nested(item_id: str, slot: int) -> Compound:
    parts = {"minecraft:lore": List([String("a"), String("b")]), "minecraft:custom_data": Compound({"x": Int(7)})}
    return Compound({**_stack(item_id, slot).value, "components": Compound(parts)})


def _root(inventory, ender) -> dict:
    return {"DataVersion": Int(4189), "Inventory": List(inventory), "EnderItems": List(ender)}


def _write(dat: Path, data: bytes) -> bytes:
    dat.write_bytes(data)
    os.utime(dat, ns=(MTIME_NS, MTIME_NS))
    return data


@pytest.mark.parametrize("compress,layout", [(True, LAYOUTS[1]), (False, LAYOUTS[0])])
def test_remove_drops_exactly_one_stack(client, tmp_servers_root, compress, layout):
    dat = _seed(tmp_servers_root, "srv_invrm", layout)
    inv = [_nested("minecraft:bread", 0), _stack("minecraft:stone", 5), _nested("minecraft:torch", 9)]
    ender = [_stack("minecraft:diamond", 0), _stack("minecraft:apple", 26)]
    original = _write(dat, encode(_root(inv, ender), compress))
    first = _revision(client, "srv_invrm")

    resp = _patch(client, "srv_invrm", revision=first, container="Inventory", source=5, remove=True)
    assert resp.status_code == 200
    data = dat.read_bytes()
    assert (data[:2] == b"\x1f\x8b") is compress  # modern stays gzip, legacy stays raw
    raw = gzip.decompress(data) if compress else data
    # Exact bytes: only the chosen element gone, list length 2, slots 0/9 not reindexed, nested tags intact.
    assert raw == encode(_root([inv[0], inv[2]], ender), compress=False)
    assert dat.with_name(f"{UUID}.dat.fabricator.bak").read_bytes() == original
    assert dat.stat().st_mtime_ns == MTIME_NS

    body = client.get(_url("srv_invrm")).get_json()
    assert _slots(body["inventory"]) == {0: "minecraft:bread", 9: "minecraft:torch"}
    assert _slots(body["enderChest"]) == {0: "minecraft:diamond", 26: "minecraft:apple"}
    assert body["inventoryRevision"] not in (None, first)


def test_removing_last_stack_leaves_valid_empty_list(client, tmp_servers_root):
    dat = _seed(tmp_servers_root, "srv_invrmlast")
    inv = [_stack("minecraft:bread", 0), _stack("minecraft:stone", 5)]
    _write(dat, encode(_root(inv, [_stack("minecraft:apple", 26)])))

    resp = _patch(client, "srv_invrmlast", revision=_revision(client, "srv_invrmlast"),
                  container="EnderItems", source=26, remove=True)
    assert resp.status_code == 200
    raw = gzip.decompress(dat.read_bytes())
    empty = encode(_root(inv, []), compress=False)  # element type TAG_End, length 0
    header = b"\x09" + _string("EnderItems")
    assert raw in (empty, empty.replace(header + b"\x00", header + b"\x0a"))  # keeping compound type is valid too
    assert decode(dat.read_bytes())["EnderItems"] == []

    body = client.get(_url("srv_invrmlast")).get_json()
    assert body["enderChest"] == []
    assert _slots(body["inventory"]) == {0: "minecraft:bread", 5: "minecraft:stone"}


@pytest.mark.parametrize("extra,status", [
    ({"remove": False}, 400), ({"remove": 1}, 400), ({"remove": None}, 400),
    ({"remove": True, "target": 3}, 400), ({"remove": False, "target": 3}, 400),
    ({"remove": None, "target": 3}, 400), ({"remove": 1, "target": 3}, 400),
    ({"remove": True, "source": -1}, 400), ({"remove": True, "source": 36}, 400),
    ({"remove": True, "container": "EnderItems", "source": 27}, 400),
    ({"remove": True, "source": 1}, 422),
    ({"remove": True}, 409),
])
def test_bad_remove_is_refused(client, tmp_servers_root, extra, status):
    dat = _seed(tmp_servers_root, "srv_invrmbad")
    original = dat.read_bytes()
    body = {"revision": _revision(client, "srv_invrmbad"), "container": "Inventory", "source": 0, **extra}
    if status == 409:  # same mtime, new content: the revision is stale
        original = _write(dat, _player(inventory={0: "minecraft:bread", 6: "minecraft:stone"}))

    resp = client.patch(_url("srv_invrmbad") + "/inventory", json=body)
    assert resp.status_code == status
    assert dat.read_bytes() == original
    assert not dat.with_name(f"{UUID}.dat.fabricator.bak").exists()


MAX = "minecraft:max_stack_size"
_DROP = object()


def _item(slot: int, count=Int(10), key="count", comps=None) -> Compound:
    # A nested count/Count inside custom_data must survive byte-for-byte.
    parts = {"minecraft:custom_data": Compound({"count": Int(42), "Count": Byte(42)}), **(comps or {})}
    tags = {"id": String("minecraft:bread"), "Slot": Byte(slot)}
    if count is not None:
        tags[key] = count
    return Compound({**tags, "components": Compound(parts)})


def _recount(stack: Compound, tag) -> Compound:
    key = "count" if "count" in stack.value else "Count"
    return Compound({k: (tag if k == key else v) for k, v in stack.value.items()})


def _by_slot(items) -> dict:
    return {item["slot"]: item for item in items}


@pytest.mark.parametrize("compress,layout", [(True, LAYOUTS[1]), (False, LAYOUTS[0])])
@pytest.mark.parametrize("container,comps,new,limit", [
    ("Inventory", {}, 4, None),                                    # no limit: reduce
    ("EnderItems", {MAX: Int(64)}, 64, 64),                        # explicit limit: increase
    ("Inventory", {MAX: Int(99)}, 99, 99),
    ("EnderItems", {MAX: Int(64), "minecraft:max_damage": Int(250)}, 1, None),  # damageable: reduce only
    ("Inventory", {MAX: Byte(64)}, 9, None),                       # invalid limit type: reduce only
])
def test_count_edit_rewrites_only_that_count(client, tmp_servers_root, compress, layout,
                                             container, comps, new, limit):
    dat = _seed(tmp_servers_root, "srv_invcount", layout)
    inv = [_item(0, comps=comps), _stack("minecraft:stone", 5)]
    ender = [_stack("minecraft:diamond", 0), _item(26, comps=comps)]
    original = _write(dat, encode(_root(inv, ender), compress))
    source, key, edited = (0, "inventory", 0) if container == "Inventory" else (26, "enderChest", 1)

    body = client.get(_url("srv_invcount")).get_json()
    first = body["inventoryRevision"]
    before = _by_slot(body[key])[source]
    assert before["count"] == 10
    assert before.get("maxStackSize") == limit and (("maxStackSize" in before) is (limit is not None))

    resp = _patch(client, "srv_invcount", revision=first, container=container, source=source, count=new)
    assert resp.status_code == 200
    data = dat.read_bytes()
    assert (data[:2] == b"\x1f\x8b") is compress
    lists = {"Inventory": list(inv), "EnderItems": list(ender)}
    lists[container][edited] = _recount(lists[container][edited], Int(new))
    assert (gzip.decompress(data) if compress else data) == encode(
        _root(lists["Inventory"], lists["EnderItems"]), compress=False)
    assert dat.with_name(f"{UUID}.dat.fabricator.bak").read_bytes() == original
    assert dat.stat().st_mtime_ns == MTIME_NS

    body = client.get(_url("srv_invcount")).get_json()
    assert _by_slot(body[key])[source]["count"] == new
    assert body["inventoryRevision"] not in (None, first)

    after = dat.read_bytes()
    resp = _patch(client, "srv_invcount", revision=first, container=container, source=source, count=2)
    assert resp.status_code == 409
    assert dat.read_bytes() == after


def test_legacy_count_byte_reduces_only(client, tmp_servers_root):
    dat = _seed(tmp_servers_root, "srv_invlegacy")
    legacy = Compound({"id": String("minecraft:bread"), "Count": Byte(10), "Slot": Byte(0),
                       "tag": Compound({"Count": Byte(42)}), "components": Compound({MAX: Int(64)})})
    original = _write(dat, encode(_root([legacy], []), compress=False))
    revision = _revision(client, "srv_invlegacy")

    resp = _patch(client, "srv_invlegacy", revision=revision, container="Inventory", source=0, count=11)
    assert resp.status_code == 422
    assert dat.read_bytes() == original
    assert not dat.with_name(f"{UUID}.dat.fabricator.bak").exists()

    resp = _patch(client, "srv_invlegacy", revision=revision, container="Inventory", source=0, count=3)
    assert resp.status_code == 200
    assert dat.read_bytes() == encode(_root([_recount(legacy, Byte(3))], []), compress=False)
    assert dat.with_name(f"{UUID}.dat.fabricator.bak").read_bytes() == original
    assert _by_slot(client.get(_url("srv_invlegacy")).get_json()["inventory"])[0]["count"] == 3


@pytest.mark.parametrize("changes", [
    {"count": True}, {"count": False}, {"count": "3"}, {"count": 3.0}, {"count": None},
    {"count": [3]}, {"count": 0}, {"count": -1}, {"count": 100},
    {"count": 3, "target": 3}, {"count": 3, "remove": True}, {"count": 3, "remove": False},
    {"count": 3, "extra": 1}, {"count": 3, "source": _DROP}, {"count": 3, "source": 36},
    {"count": 3, "container": "EnderItems", "source": 27}, {"count": 3, "container": "Armor"},
])
def test_bad_count_shape_is_400(client, tmp_servers_root, changes):
    dat = _seed(tmp_servers_root, "srv_invcntbad")
    original = dat.read_bytes()
    body = {"revision": _revision(client, "srv_invcntbad"), "container": "Inventory", "source": 0, **changes}
    body = {k: v for k, v in body.items() if v is not _DROP}

    resp = client.patch(_url("srv_invcntbad") + "/inventory", json=body)
    assert resp.status_code == 400
    assert dat.read_bytes() == original
    assert not dat.with_name(f"{UUID}.dat.fabricator.bak").exists()


REFUSED = [
    _item(0),                                                     # count Int(10), no limit
    _item(1, count=None, comps={MAX: Int(64)}),                   # count missing
    Compound({**_item(2).value, "Count": Byte(10)}),              # count and Count both present
    _item(3, count=Short(10)),
    _item(4, count=String("10")),
    _item(5, count=Byte(10)),                                     # modern key, wrong type
    _item(6, count=Int(10), key="Count"),                         # legacy key, wrong type
    _item(7, comps={MAX: Int(16)}),
    _item(8, comps={MAX: Byte(64)}),
    _item(9, comps={MAX: Int(100)}),
    _item(10, comps={MAX: Int(0)}),
    _item(11, comps={MAX: Int(64), "minecraft:max_damage": Int(250)}),
    _item(12, comps={MAX: String("64")}),
]


@pytest.mark.parametrize("source,count", [
    (0, 10), (0, 11), (1, 1), (1, 2), (2, 3), (3, 3), (4, 3), (5, 3), (6, 3),
    (7, 10), (7, 17), (8, 11), (9, 11), (10, 11), (11, 11), (12, 11), (20, 1),
])
def test_refused_count_edit_is_422(client, tmp_servers_root, source, count):
    dat = _seed(tmp_servers_root, "srv_invcnt422")
    original = _write(dat, encode(_root(REFUSED, [])))

    resp = _patch(client, "srv_invcnt422", revision=_revision(client, "srv_invcnt422"),
                  container="Inventory", source=source, count=count)
    assert resp.status_code == 422
    assert dat.read_bytes() == original
    assert not dat.with_name(f"{UUID}.dat.fabricator.bak").exists()


def test_max_stack_size_only_for_valid_explicit_limit(client, tmp_servers_root):
    dat = _seed(tmp_servers_root, "srv_invcntmax")
    _write(dat, encode(_root(REFUSED, [])))
    items = _by_slot(client.get(_url("srv_invcntmax")).get_json()["inventory"])
    assert {s for s, item in items.items() if "maxStackSize" in item} == {7}
    assert items[7]["maxStackSize"] == 16


def test_malformed_uuid_is_400(client, tmp_servers_root):
    _seed_server(Path(tmp_servers_root), "srv_invuuid")
    resp = client.patch(
        "/api/servers/srv_invuuid/players/not-a-uuid/data/inventory",
        json={"revision": "x", "container": "Inventory", "source": 0, "target": 3},
    )
    assert resp.status_code == 400
