"""Public status page (#129): settings, the public view, and its cache.

This feeds the only unauthenticated data route in the app, so two rules hold:

* Off until the owner opts in twice: the global switch, then each server.
* :func:`public_view` is an allowlist. It names every field it publishes and
  never copies or filters a server record, so a new record field stays private
  until someone adds it there (and to the key-set test) on purpose.

The global settings live in ``status-page.json`` next to ``servers.json``, like
the JVM presets. Per-server options live on the server record.
"""
from __future__ import annotations

import base64
import json
import logging
import os
import re
import threading
import time
from pathlib import Path

from backend.managed import is_managed
from backend.server import storage
from backend.server.players.live import list_online
from backend.server.registry import get_server_process_registry
from backend.server.routes import _RUNTIME_KNOWN_STATUSES, existing_server_icon
from backend.utils.time import iso_z_now

logger = logging.getLogger(__name__)

SETTINGS_FILE = "status-page.json"
DEFAULT_TITLE = "Server status"
DEFAULT_SETTINGS = {"enabled": False, "title": ""}

SERVER_KEY = "statusPage"
DEFAULT_SERVER_OPTIONS = {
    "show": False,
    "showPlayerNames": False,
    "showResources": True,
    "address": "",
    "displayName": "",
}

MAX_TEXT_LENGTH = 100
# Hostname, IPv4 or IPv6, with an optional port. ASCII only: an international
# domain has to be entered in its punycode form.
_ADDRESS_CHARS = re.compile(r"[A-Za-z0-9._:\[\]-]*")

CACHE_SECONDS = 10
# A 64x64 RGBA PNG is at most about 16 KB; more than this is not a server icon.
MAX_ICON_BYTES = 64 * 1024

_lock = threading.Lock()
# (expiry, view); the view is None while the page is off.
_cached: tuple[float, dict | None] | None = None


# --------------------------------------------------------------------------- #
# Settings
# --------------------------------------------------------------------------- #

def _validated(changes, defaults: dict) -> dict:
    """Check a partial update against ``defaults``, whose value types are the
    schema. Returns the cleaned changes or raises ``ValueError``."""
    if not isinstance(changes, dict) or not changes:
        raise ValueError("A JSON object with at least one setting is required")
    clean = {}
    for key, value in changes.items():
        if key not in defaults:
            raise ValueError(f"Unknown setting: {key}")
        if isinstance(defaults[key], bool):
            if not isinstance(value, bool):
                raise ValueError(f"{key} must be a boolean")
        else:
            if not isinstance(value, str):
                raise ValueError(f"{key} must be a string")
            value = value.strip()
            if len(value) > MAX_TEXT_LENGTH:
                raise ValueError(f"{key} can be at most {MAX_TEXT_LENGTH} characters")
            if not value.isprintable():
                raise ValueError(f"{key} must be a single line of text")
            if key == "address" and not _ADDRESS_CHARS.fullmatch(value):
                raise ValueError("address must be a hostname or IP, optionally with :port")
        clean[key] = value
    return clean


def _settings_path() -> Path:
    return storage.SERVERS_FILE.parent / SETTINGS_FILE


def load_settings() -> dict:
    """The global settings. An unreadable file reads as switched off."""
    try:
        stored = json.loads(_settings_path().read_text(encoding="utf-8"))
        return {**DEFAULT_SETTINGS, **_validated(stored, DEFAULT_SETTINGS)}
    except FileNotFoundError:
        pass
    except (OSError, ValueError) as exc:
        logger.warning("Status page is off: could not read %s: %s", SETTINGS_FILE, exc)
    return dict(DEFAULT_SETTINGS)


def update_settings(changes) -> dict:
    """Merge ``changes`` into the global settings, atomically."""
    global _cached
    clean = _validated(changes, DEFAULT_SETTINGS)
    with _lock:
        settings = {**load_settings(), **clean}
        path = _settings_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(settings, fh, indent=2)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, path)
        except OSError:
            tmp.unlink(missing_ok=True)
            raise
        _cached = None
    return settings


def server_options(server: dict) -> dict:
    stored = server.get(SERVER_KEY)
    return {**DEFAULT_SERVER_OPTIONS, **(stored if isinstance(stored, dict) else {})}


def update_server_options(server_id: str, changes) -> dict | None:
    """Merge ``changes`` into one server's options; ``None`` if it is gone."""
    global _cached
    clean = _validated(changes, DEFAULT_SERVER_OPTIONS)
    with _lock:
        server = storage.get_server(server_id)
        if not server:
            return None
        options = {**server_options(server), **clean}
        if not storage.update_server(server_id, {SERVER_KEY: options}):
            return None
        _cached = None
    return options


# --------------------------------------------------------------------------- #
# The public view
# --------------------------------------------------------------------------- #

def _display_status(server: dict, runtime: dict) -> str:
    """Same answer as getDisplayStatus() in the frontend: in-flight states come
    from the record, and a running server still loading reads as starting."""
    persisted = str(server.get("status") or "").lower()
    if persisted and persisted not in _RUNTIME_KNOWN_STATUSES:
        return persisted
    if runtime.get("status") == "running":
        return "starting" if runtime.get("ready") is False else "running"
    return "stopped"


def _cpu_percent(runtime: dict) -> int | None:
    """Share of the whole host, the overview's default CPU figure."""
    cpu = runtime.get("cpu")
    if cpu is None:
        return None
    return min(100, round(cpu / (runtime.get("cpuCores") or 1)))


def _ram_percent(server: dict, runtime: dict) -> int | None:
    """Process memory against the configured maximum, capped like the overview."""
    rss = (runtime.get("ram") or {}).get("rssBytes")
    try:
        maximum = float(server.get("memory") or 0)
    except (TypeError, ValueError):
        return None
    if rss is None or maximum <= 0:
        return None
    unit = 1024 ** 2 if server.get("memoryUnit") == "MB" else 1024 ** 3
    return min(100, round(rss / (maximum * unit) * 100))


def _icon_data_url(server: dict) -> str | None:
    try:
        path = existing_server_icon(server)
        if path is None:
            return None
        with path.open("rb") as fh:
            data = fh.read(MAX_ICON_BYTES + 1)
    except (OSError, ValueError):
        return None
    if not data or len(data) > MAX_ICON_BYTES:
        return None
    return "data:image/png;base64," + base64.b64encode(data).decode("ascii")


def public_view(title: str, servers: list[dict]) -> dict:
    """Everything the public may see, field by field.

    SECURITY: anyone on the internet can read this. Never spread or copy a
    server record, runtime status or player entry into it. ``playerNames``,
    ``resources``, ``address`` and ``icon`` are present only when published.
    """
    registry = get_server_process_registry()
    entries = []
    for server in servers:
        options = server_options(server)
        if options["show"] is not True:
            continue
        runtime = registry.get_status(server["id"])
        status = _display_status(server, runtime)
        started_at = runtime.get("startedAt")
        entry = {
            "name": options["displayName"] or server.get("name") or "",
            "status": status,
            "uptimeSeconds": (
                max(0, int(time.time() - started_at))
                if status == "running" and started_at else None
            ),
            "playersOnline": (runtime.get("players") or {}).get("online", 0),
            "playersMax": server.get("maxPlayers", 20),
            "motd": server.get("motd", "A Minecraft Server"),
            "version": server.get("version") or "",
            "loader": server.get("loader") or "",
        }
        if options["showPlayerNames"] is True:
            entry["playerNames"] = [player["name"] for player in list_online(registry, server)]
        if options["showResources"] is True:
            entry["resources"] = {
                "cpuPercent": _cpu_percent(runtime),
                "ramPercent": _ram_percent(server, runtime),
                "tps": runtime.get("tps"),
            }
        if options["address"]:
            entry["address"] = options["address"]
        icon = _icon_data_url(server)
        if icon:
            entry["icon"] = icon
        entries.append(entry)
    return {
        "title": title or DEFAULT_TITLE,
        "servers": entries,
        "generatedAt": iso_z_now(),
    }


def public_status() -> dict | None:
    """The cached public view, or ``None`` while the page is off.

    Built under the lock, so a burst of requests costs one build per
    ``CACHE_SECONDS`` and a settings change can never be overwritten by a view
    that was built before it.
    """
    global _cached
    if is_managed():
        return None
    with _lock:
        if _cached is None or time.monotonic() >= _cached[0]:
            settings = load_settings()
            view = (
                public_view(settings["title"], storage.get_all_servers())
                if settings["enabled"] else None
            )
            _cached = (time.monotonic() + CACHE_SECONDS, view)
        return _cached[1]
