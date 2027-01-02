"""HTTP routes for the player-management feature."""
import logging
import re
from datetime import datetime, timedelta, timezone
from functools import partial
from pathlib import Path
from typing import Optional

from flask import Blueprint, jsonify, request

from backend.auth.redaction import is_token_request
from backend.server import storage
from backend.server.players import files as players_files
from backend.server.players import inventory as players_inventory
from backend.server.players import nbt
from backend.server.players import lastseen as players_lastseen
from backend.server.players import live as players_live
from backend.server.players import playerdata as players_playerdata
from backend.server.players import service as players_service
from backend.server.players.mojang import MojangUnavailable, PlayerNotFound
from backend.server.registry import get_server_process_registry
from backend.utils.routes import require_server, with_server_lock


logger = logging.getLogger(__name__)


players_bp = Blueprint("players", __name__, url_prefix="/api")


def _registry():
    """Lazy accessor for the process registry (mirrors the same helper in
    server/routes.py — kept local to avoid importing private helpers from
    sibling modules)."""
    return get_server_process_registry()


_NAME_RE = re.compile(r"^[A-Za-z0-9_]{1,16}$")
_IP_RE = re.compile(
    r"^"
    r"(25[0-5]|2[0-4]\d|1?\d{1,2}|\*)\."
    r"(25[0-5]|2[0-4]\d|1?\d{1,2}|\*)\."
    r"(25[0-5]|2[0-4]\d|1?\d{1,2}|\*)\."
    r"(25[0-5]|2[0-4]\d|1?\d{1,2}|\*)"
    r"$"
)
_MAX_REASON_LEN = 256


_whitelist_active_cache = players_service.WhitelistActiveCache()


def _validate_name(raw: Optional[str]):
    if not isinstance(raw, str) or not _NAME_RE.match(raw):
        return None, (
            jsonify({"error": "Invalid player name (1-16 chars, [A-Za-z0-9_])"}),
            400,
        )
    return raw, None


def _validate_reason(raw):
    if raw is None or raw == "":
        return None, None
    if not isinstance(raw, str) or any(c < " " for c in raw) or len(raw) > _MAX_REASON_LEN:
        return None, (
            jsonify({"error": f"Reason must be a single line ≤ {_MAX_REASON_LEN} chars"}),
            400,
        )
    return raw, None


_MAX_BAN_DAYS = 3650


def _validate_expires(raw):
    """Optional temp-ban end: ISO-8601 with a timezone, in the future, ≤ 10 years."""
    if raw is None or raw == "":
        return None, None
    try:
        value = datetime.fromisoformat(raw.replace("Z", "+00:00")) if isinstance(raw, str) else None
    except ValueError:
        value = None
    if value is None:
        return None, (jsonify({"error": "Expiry must be an ISO-8601 date and time, e.g. 2026-12-25T10:00:00Z"}), 400)
    if value.tzinfo is None:
        return None, (jsonify({"error": "Expiry must include a timezone, e.g. 2026-12-25T10:00:00Z"}), 400)
    value = value.astimezone(timezone.utc).replace(microsecond=0)
    now = datetime.now(timezone.utc)
    if value <= now:
        return None, (jsonify({"error": "Expiry must be in the future"}), 400)
    if value > now + timedelta(days=_MAX_BAN_DAYS):
        return None, (jsonify({"error": "Expiry can be at most 10 years ahead"}), 400)
    return value, None


def _validate_ip(raw: Optional[str]):
    if not isinstance(raw, str) or not _IP_RE.match(raw):
        return None, (
            jsonify({"error": "Invalid IP address — use IPv4 or a wildcard like 192.168.*"}),
            400,
        )
    return raw, None


def _validate_level(raw):
    try:
        level = int(raw)
    except (TypeError, ValueError):
        return None, (jsonify({"error": "Level must be an integer"}), 400)
    if not 1 <= level <= 4:
        return None, (jsonify({"error": "Level must be in 1-4"}), 400)
    return level, None


# ---------- state -----------------------------------------------------

@players_bp.route("/servers/<server_id>/players/state", methods=["GET"])
@require_server
def get_state(server_id, server):
    registry = _registry()
    install_path = registry.resolve_install_path(server)
    whitelist = players_files.read_json_list(install_path, players_service.WHITELIST_FILE)
    ops = players_files.read_json_list(install_path, players_service.OPS_FILE)
    bans = players_service.visible_bans(
        install_path, players_files.read_json_list(install_path, players_service.BANS_FILE),
    )
    ip_bans = players_files.read_json_list(install_path, players_service.BANS_IP_FILE)
    known = players_service.visible_known_players(
        install_path, server,
        players_files.read_json_list(install_path, players_service.USERCACHE_FILE),
    )
    # Attach a real "last seen" (playerdata mtime) per known player — see
    # players/lastseen.py for why usercache.json's expiresOn is not it.
    known = players_lastseen.annotate_known_players(install_path, server, known)
    return jsonify({
        "whitelist": whitelist,
        "ops": ops,
        "bans": bans,
        "ipBans": ip_bans,
        "knownPlayers": known,
        "whitelistActive": _whitelist_active_cache.get(registry, server),
        "enforceWhitelist": bool(server.get("enforceWhitelist", False)),
        "onlineMode": bool(server.get("onlineMode", True)),
    })


@players_bp.route("/servers/<server_id>/players/online", methods=["GET"])
@require_server
def get_online(server_id, server):
    return jsonify(players_live.list_online(_registry(), server))


@players_bp.route("/servers/<server_id>/players/<uuid>/data", methods=["GET"])
@require_server
def get_player_data(server_id, server, uuid):
    if not players_lastseen.is_valid_uuid(uuid):
        return jsonify({"error": "Invalid player UUID"}), 400
    uuid = uuid.lower()  # Minecraft names the files in lowercase
    registry = _registry()
    try:
        install_path = registry.resolve_install_path(server)
        level_name = players_lastseen.read_level_name(install_path, server)
        found = players_playerdata.read_player_file(install_path, level_name, uuid)
        if found is None:
            return jsonify({"error": "No saved data for this player yet"}), 404
        # Bound to the exact bytes summarised below; null while the file may not be edited.
        revision = None
        if _is_stopped(registry, server_id, server):
            revision = players_inventory.content_revision(install_path, level_name, found[0], found[1])
        data = players_playerdata.summarise(found[1], found[2], editable=revision is not None)
    except (ValueError, OSError, players_playerdata.PlayerDataError) as exc:
        # The cause can name host paths, so it goes to the log, not the client.
        logger.warning("Could not read player data on server %s: %s", server_id, exc.__cause__ or exc)
        return jsonify({"error": "The saved player data could not be read"}), 422
    return jsonify({
        **data,
        "editableStats": data.get("editableStats", []),  # what PATCH .../data/stats would accept
        "online": _is_online(registry, server, install_path, uuid),
        "inventoryRevision": revision,
    })


_CONTAINER_SLOTS = {"Inventory": 36, "EnderItems": 27}


@players_bp.route("/servers/<server_id>/players/<uuid>/data/inventory", methods=["PATCH"])
@require_server
@with_server_lock
def move_inventory_stack(server_id, server, uuid):
    return _edit_saved_data(
        server_id, server, uuid, _parse_edit,
        "Body needs revision (string), container (Inventory or EnderItems), an integer "
        "slot source inside it, and exactly one of a different slot target, remove: true "
        "or an integer count from 1 to 99",
    )


@players_bp.route("/servers/<server_id>/players/<uuid>/data/stats", methods=["PATCH"])
@require_server
@with_server_lock
def set_player_stats(server_id, server, uuid):
    return _edit_saved_data(
        server_id, server, uuid, _parse_stats,
        "Body needs revision (string) and any of health (1-1024), foodLevel (integer 0-20) and "
        "respawn ({x, z: integers ±29999984, y: integer -64-319}), nothing else",
    )


def _edit_saved_data(server_id, server, uuid, parse, usage: str):
    """Shared guarded PATCH of a stopped server's saved player file; ``parse`` maps the body to the edit or None."""
    if is_token_request():  # also bucketed "never"; kept here so a bucket slip can't open it
        return jsonify({"error": "Player data edits are not available to API tokens"}), 403
    if not players_lastseen.is_valid_uuid(uuid):
        return jsonify({"error": "Invalid player UUID"}), 400
    body = request.get_json(silent=True)
    change = parse(body)
    if change is None:
        return jsonify({"error": usage}), 400
    registry = _registry()
    if not _is_stopped(registry, server_id, server):
        return jsonify({"error": "Stop the server before editing a player's saved data"}), 409
    try:
        install_path = registry.resolve_install_path(server)
        level_name = players_lastseen.read_level_name(install_path, server)

        def still_editable() -> bool:
            # Fresh record: same server, install and world, still stopped.
            current = storage.get_server(server_id)
            return (current is not None and _is_stopped(registry, server_id, current)
                    and registry.resolve_install_path(current) == install_path
                    and players_lastseen.read_level_name(install_path, current) == level_name)

        revision = players_inventory.edit(
            install_path, level_name, uuid.lower(), body["revision"], change, still_editable,
        )
    except players_inventory.EditConflict as exc:
        return jsonify({"error": str(exc)}), 409
    except nbt.NbtError as exc:  # fixed messages that never name a path
        return jsonify({"error": str(exc)}), 422
    except (ValueError, OSError, players_playerdata.PlayerDataError) as exc:
        logger.warning("Could not edit player data on server %s: %s", server_id, exc.__cause__ or exc)
        return jsonify({"error": "The player data could not be updated"}), 422
    if revision is None:
        return jsonify({"error": "No saved data for this player yet"}), 404
    return jsonify({"inventoryRevision": revision})


_MOVE_KEYS = {"revision", "container", "source", "target"}
_REMOVE_KEYS = {"revision", "container", "source", "remove"}
_COUNT_KEYS = {"revision", "container", "source", "count"}


def _parse_edit(body):
    """The nbt edit the body asks for as ``bytes -> bytes``, or None when malformed.

    Exactly one of target (move/swap), remove: true or count (1-99); removal is never
    inferred from a missing target.
    """
    if not isinstance(body, dict):
        return None
    revision, container, source = body.get("revision"), body.get("container"), body.get("source")
    if type(revision) is not str or not revision or type(container) is not str:
        return None
    size = _CONTAINER_SLOTS.get(container)
    # type() rather than isinstance: JSON true/false arrive as bool, an int subclass.
    if size is None or type(source) is not int or not 0 <= source < size:
        return None
    if set(body) == _COUNT_KEYS:
        count = body["count"]
        if type(count) is not int or not 1 <= count <= 99:
            return None
        return partial(nbt.set_count, container=container, source=source, count=count)
    if set(body) == _REMOVE_KEYS:
        return partial(nbt.remove_stack, container=container, source=source) if body["remove"] is True else None
    target = body.get("target")
    if set(body) != _MOVE_KEYS or type(target) is not int or not 0 <= target < size or target == source:
        return None
    return partial(nbt.move_stack, container=container, source=source, target=target)


_MAX_HEALTH_CAP = 1024  # hard limit; the saved max health can only lower it
_MAX_SPAWN_XZ = 29999984


def _parse_stats(body):
    """``nbt.set_stats`` for the body's health, foodLevel and/or respawn, or None when malformed."""
    if (not isinstance(body, dict) or not set(body) <= {"revision", "health", "foodLevel", "respawn"}
            or not {"health", "foodLevel", "respawn"} & set(body)):
        return None
    revision, health, food = body.get("revision"), body.get("health"), body.get("foodLevel")
    spawn = body.get("respawn")
    if type(revision) is not str or not revision:
        return None
    # type() rejects bool; the bounded comparison rejects NaN/Infinity and huge ints without float overflow.
    if "health" in body and not (type(health) in (int, float) and 1 <= health <= _MAX_HEALTH_CAP):
        return None
    if "foodLevel" in body and not (type(food) is int and 0 <= food <= 20):
        return None
    if "respawn" in body:
        # Editor policy only: world border and build height are not checked against the world.
        if not (isinstance(spawn, dict) and set(spawn) == {"x", "y", "z"}
                and all(type(spawn[k]) is int for k in "xyz")
                and all(abs(spawn[k]) <= _MAX_SPAWN_XZ for k in "xz") and -64 <= spawn["y"] <= 319):
            return None
        spawn = (spawn["x"], spawn["y"], spawn["z"])
    return partial(nbt.set_stats, max_health=players_playerdata.max_health,
                   health=None if health is None else float(health), food_level=food, respawn=spawn)


def _is_stopped(registry, server_id, server) -> bool:
    # Both the live process and the stored record must say "stopped"; missing or unknown fails closed.
    return ((registry.get_status(server_id) or {}).get("status") == "stopped"
            and server.get("status") == "stopped")


def _is_online(registry, server, install_path: Path, uuid: str) -> bool:
    # Online players are tracked by name and often have no UUID yet, so also
    # match by the name usercache.json holds for this UUID.
    usercache = players_files.read_json_list(install_path, players_service.USERCACHE_FILE)
    names = {
        str(entry.get("name")).lower()
        for entry in usercache
        if str(entry.get("uuid")).lower() == uuid
    }
    return any(
        str(player["uuid"]).lower() == uuid or player["name"].lower() in names
        for player in players_live.list_online(registry, server)
    )


# ---------- whitelist -------------------------------------------------

@players_bp.route("/servers/<server_id>/players/whitelist", methods=["POST"])
@require_server
@with_server_lock
def whitelist_add(server_id, server):
    name, err = _validate_name((request.get_json() or {}).get("name"))
    if err:
        return err
    return _execute(players_service.add_to_whitelist, _registry(), server, name)


@players_bp.route("/servers/<server_id>/players/whitelist", methods=["DELETE"])
@require_server
@with_server_lock
def whitelist_remove(server_id, server):
    name, err = _validate_name((request.get_json() or {}).get("name"))
    if err:
        return err
    return _execute(players_service.remove_from_whitelist, _registry(), server, name)


@players_bp.route("/servers/<server_id>/players/whitelist/active", methods=["PATCH"])
@require_server
@with_server_lock
def whitelist_active(server_id, server):
    data = request.get_json() or {}
    active = bool(data.get("active"))
    try:
        result = players_service.set_whitelist_active(
            _registry(), server, _whitelist_active_cache, active
        )
    except players_service.ServerStateError as exc:
        return jsonify({"error": str(exc)}), 409
    return jsonify(result)


# ---------- ops -------------------------------------------------------

@players_bp.route("/servers/<server_id>/players/ops", methods=["POST"])
@require_server
@with_server_lock
def ops_add(server_id, server):
    data = request.get_json() or {}
    name, err = _validate_name(data.get("name"))
    if err:
        return err
    level, err = _validate_level(data.get("level", 4))
    if err:
        return err
    # Vanilla 'op' doesn't accept a level — level only takes effect via
    # ops.json edits while the server is stopped. Running requests with a
    # non-default level surface an explicit 409 instead of silently dropping it.
    registry = _registry()
    if registry.get_status(server_id).get("status") == "running" and level != 4:
        return jsonify({
            "error": "Op level can only be set while the server is stopped (vanilla `op` takes no level argument).",
        }), 409
    return _execute(players_service.op_player, registry, server, name, level=level)


@players_bp.route("/servers/<server_id>/players/ops", methods=["PATCH"])
@require_server
@with_server_lock
def ops_set_level(server_id, server):
    data = request.get_json() or {}
    name, err = _validate_name(data.get("name"))
    if err:
        return err
    level, err = _validate_level(data.get("level"))
    if err:
        return err
    # Vanilla has no runtime way to change op level — Minecraft only reads
    # ops.json at start. While running we 409 so the UI can show a "stop
    # server to change level" hint instead of optimistic-updating to a value
    # that won't take effect.
    registry = _registry()
    if registry.get_status(server_id).get("status") == "running":
        return jsonify({
            "error": "Op level can only be changed while the server is stopped.",
        }), 409
    return _execute(players_service.op_player, registry, server, name, level=level)


@players_bp.route("/servers/<server_id>/players/ops", methods=["DELETE"])
@require_server
@with_server_lock
def ops_remove(server_id, server):
    name, err = _validate_name((request.get_json() or {}).get("name"))
    if err:
        return err
    return _execute(players_service.deop_player, _registry(), server, name)


# ---------- bans ------------------------------------------------------

@players_bp.route("/servers/<server_id>/players/bans", methods=["POST"])
@require_server
@with_server_lock
def bans_add(server_id, server):
    data = request.get_json() or {}
    name, err = _validate_name(data.get("name"))
    if err:
        return err
    reason, err = _validate_reason(data.get("reason"))
    if err:
        return err
    expires, err = _validate_expires(data.get("expires"))
    if err:
        return err
    return _execute(players_service.ban_player, _registry(), server, name, reason=reason, expires=expires)


@players_bp.route("/servers/<server_id>/players/bans", methods=["DELETE"])
@require_server
@with_server_lock
def bans_remove(server_id, server):
    name, err = _validate_name((request.get_json() or {}).get("name"))
    if err:
        return err
    return _execute(players_service.unban_player, _registry(), server, name)


# ---------- kick (running-only) --------------------------------------

@players_bp.route("/servers/<server_id>/players/kick", methods=["POST"])
@require_server
@with_server_lock
def kick(server_id, server):
    data = request.get_json() or {}
    name, err = _validate_name(data.get("name"))
    if err:
        return err
    reason, err = _validate_reason(data.get("reason"))
    if err:
        return err
    return _execute(players_service.kick_player, _registry(), server, name, reason=reason)


# ---------- IP bans ---------------------------------------------------

@players_bp.route("/servers/<server_id>/players/bans/ip", methods=["POST"])
@require_server
@with_server_lock
def ip_bans_add(server_id, server):
    data = request.get_json() or {}
    ip, err = _validate_ip(data.get("ip"))
    if err:
        return err
    reason, err = _validate_reason(data.get("reason"))
    if err:
        return err
    return _execute(players_service.ban_ip, _registry(), server, ip, reason=reason)


@players_bp.route("/servers/<server_id>/players/bans/ip", methods=["DELETE"])
@require_server
@with_server_lock
def ip_bans_remove(server_id, server):
    ip, err = _validate_ip((request.get_json() or {}).get("ip"))
    if err:
        return err
    return _execute(players_service.unban_ip, _registry(), server, ip)


# ---------- known players --------------------------------------------

@players_bp.route("/servers/<server_id>/players/known", methods=["DELETE"])
@require_server
@with_server_lock
def known_remove(server_id, server):
    name, err = _validate_name((request.get_json() or {}).get("name"))
    if err:
        return err
    return _execute(players_service.forget_player, _registry(), server, name)


# ---------- enforceWhitelist (stopped-server persisted toggle) ---------

@players_bp.route("/servers/<server_id>/players/whitelist/enforce", methods=["PATCH"])
@require_server
@with_server_lock
def whitelist_enforce(server_id, server):
    registry = _registry()
    if registry.get_status(server_id).get("status") == "running":
        return jsonify({
            "error": "Use whitelist/active to toggle the whitelist at runtime.",
        }), 409
    active = bool((request.get_json() or {}).get("active"))
    storage.update_server(server_id, {"enforceWhitelist": active})
    install_path = registry.resolve_install_path(server)
    _patch_server_property(install_path, "enforce-whitelist", active)
    return jsonify({"enforceWhitelist": active})


# ---------- helpers ---------------------------------------------------

def _patch_server_property(install_path: Path, key: str, value) -> None:
    """Update (or insert) a single key=value line in server.properties in-place."""
    str_value = str(value).lower() if isinstance(value, bool) else str(value)
    props_path = install_path / "server.properties"
    if props_path.exists():
        lines = props_path.read_text(encoding="utf-8").splitlines()
        for i, line in enumerate(lines):
            stripped = line.split("=", 1)[0].strip()
            if stripped == key:
                lines[i] = f"{key}={str_value}"
                props_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
                return
        # Key not found — append it.
        lines.append(f"{key}={str_value}")
        props_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _execute(fn, *args, **kwargs):
    try:
        return jsonify(fn(*args, **kwargs))
    except players_service.ServerStateError as exc:
        return jsonify({"error": str(exc)}), 409
    except players_service.PlayerNotInList as exc:
        return jsonify({"error": f"Player {exc} not in list"}), 404
    except PlayerNotFound as exc:
        return jsonify({"error": f"Player {exc} not found at Mojang"}), 404
    except MojangUnavailable as exc:
        return jsonify({"error": f"Could not look up player UUID — {exc}"}), 502
