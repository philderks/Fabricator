"""Unit tests for nbt.move_stack (#128)."""
from __future__ import annotations

import gzip

import pytest

from backend.server.players import nbt
from tests.test_nbt import Byte, Compound, Int, List, Long, Short, String, encode


def _player(sword_slot: int) -> dict:
    sword = Compound({
        "id": String("examplemod:rune_sword"),
        "count": Int(1),
        "Slot": Byte(sword_slot),
        "components": Compound({
            "minecraft:custom_data": Compound({
                "examplemod:runes": List([
                    Compound({"kind": String("fire"), "level": Int(3)}),
                    Compound({"kind": String("frost"), "level": Int(1)}),
                ]),
                "examplemod:owner": Compound({"since": Long(2**40)}),
            }),
        }),
    })
    bread = Compound({"id": String("minecraft:bread"), "count": Int(12), "Slot": Byte(1)})
    return {
        "DataVersion": Int(4189),
        "Inventory": List([sword, bread]),
        "EnderItems": List([]),
    }


def test_moves_modern_gzip_inventory_stack_to_empty_slot():
    moved = nbt.move_stack(encode(_player(0)), "Inventory", 0, 5)

    assert gzip.decompress(moved) == encode(_player(5), compress=False)


def _stack(item_id: str, slot: int, legacy: bool, nested: bool = False) -> Compound:
    fields = {"id": String(item_id), "Slot": Byte(slot)}
    fields.update({"Count": Byte(1)} if legacy else {"count": Int(1)})
    if nested:  # an inner Slot with the same number as the swap partner must stay untouched
        inner = Compound({"id": String("minecraft:stone"), "Count": Byte(1), "Slot": Byte(26)})
        fields["tag"] = Compound({"BlockEntityTag": Compound({"Items": List([inner])})})
    return Compound(fields)


def _swap_player(container: str = "Inventory", swapped: bool = False, legacy: bool = True) -> dict:
    """Both lists hold stacks in slots 0 and 26; ``swapped`` exchanges them in ``container`` only."""
    def items(name: str) -> List:
        a, b = (26, 0) if swapped and name == container else (0, 26)
        out = [_stack("minecraft:shulker_box", a, legacy, nested=True), _stack("minecraft:bread", b, legacy)]
        if legacy and name == "Inventory":
            out += [_stack("minecraft:iron_helmet", 103, legacy), _stack("minecraft:shield", -106, legacy)]
        return List(out)
    return {
        "DataVersion": Int(1343 if legacy else 4189),
        "Inventory": items("Inventory"),
        "EnderItems": items("EnderItems"),
    }


@pytest.mark.parametrize("container", ["Inventory", "EnderItems"])
@pytest.mark.parametrize("legacy, compress", [(True, False), (False, True)])
@pytest.mark.parametrize("source, target", [(0, 26), (26, 0)])
def test_swaps_two_stacks_losslessly(container, legacy, compress, source, target):
    data = encode(_swap_player(container, legacy=legacy), compress)

    swapped = nbt.move_stack(data, container, source, target)

    raw = gzip.decompress(swapped) if compress else swapped
    assert raw == encode(_swap_player(container, swapped=True, legacy=legacy), compress=False)


def _broken(container: str, **changes) -> dict:
    """Valid player whose slot-0 stack in ``container`` has ``changes`` applied (None deletes)."""
    root = _swap_player(container)
    first = dict(root[container].value[0].value)
    for key, value in changes.items():
        if value is None:
            first.pop(key)
        else:
            first[key] = value
    root[container] = List([Compound(first), *root[container].value[1:]])
    return root


def _rejects(data: bytes, container: str, source, target) -> None:
    with pytest.raises(nbt.NbtError):
        nbt.move_stack(data, container, source, target)


@pytest.mark.parametrize("source", [103, -106])
@pytest.mark.parametrize("target", [0, 5])
def test_rejects_present_armor_and_offhand_as_source(source, target):
    _rejects(encode(_swap_player()), "Inventory", source, target)


@pytest.mark.parametrize("container, source, target", [
    ("Inventory", -1, 0), ("Inventory", 0, 36), ("Inventory", 36, 0), ("Inventory", 0, 103),
    ("Inventory", True, 26), ("Inventory", 0, False), ("Inventory", "0", 26), ("Inventory", 0, 26.0),
    ("EnderItems", 0, 27), ("EnderItems", 27, 0), ("EnderItems", -1, 0), ("EnderItems", True, 26),
])
def test_rejects_bad_slots(container, source, target):
    _rejects(encode(_swap_player()), container, source, target)


@pytest.mark.parametrize("container", ["inventory", "enderitems", "Armor", "", None])
def test_rejects_unsupported_containers(container):
    _rejects(encode(_swap_player()), container, 0, 26)


@pytest.mark.parametrize("container", ["Inventory", "EnderItems"])
@pytest.mark.parametrize("changes", [
    {"Slot": Byte(26)},  # duplicate slot
    {"Slot": Int(0)}, {"Slot": Short(0)}, {"Slot": None},
    {"id": None}, {"id": Int(1)}, {"id": String("")},
])
def test_rejects_malformed_stacks(container, changes):
    data = encode(_broken(container, **changes))
    _rejects(data, container, 0, 5)
    _rejects(data, container, 26, 0)  # the valid stack is selected, the broken one only shares the list


@pytest.mark.parametrize("data", [
    encode(_swap_player(), compress=False) + b"\x00",
    gzip.compress(encode(_swap_player(), compress=False) + b"\x00"),
    encode(_swap_player())[:-12],
    encode(_swap_player(), compress=False)[:-1],
    b"\x1f\x8bnot gzip",
    b"",
])
def test_rejects_trailing_and_corrupt_input(data):
    _rejects(data, "Inventory", 0, 26)


@pytest.mark.parametrize("container", ["Inventory", "EnderItems"])
@pytest.mark.parametrize("source, target", [(5, 0), (5, 6), (0, 0), (26, 26)])
def test_rejects_empty_source_and_same_slot(container, source, target):
    _rejects(encode(_swap_player()), container, source, target)
