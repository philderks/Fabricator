"""Server management routes and blueprints."""
from functools import lru_cache, partial
from pathlib import Path
from typing import Optional
import io
import logging
import math
import os
import re
import shutil
import stat
import threading
import uuid

from flask import Blueprint, jsonify, request, send_file
from PIL import Image, ImageOps

logger = logging.getLogger(__name__)

from backend.auth.redaction import is_token_request
from backend.modrinth import pending as pending_modpack
from backend.modrinth import modmeta  # noqa: F401  (re-exported for tests)
from backend.modrinth.client import ModrinthClient
from backend.server.manager import ServerManager
from backend.server.registry import get_server_process_registry
from backend.server import storage
from backend.server import install_progress
from backend.server import importer as server_importer
from backend.server import upgrade as upgrade_service
from backend.managed import is_managed
from backend.server.installer import (
    InstallStatus,
    get_installer_for,
    supported_loaders,
)
from backend.server.java_compat import max_java_for, resolve_required_java, skip_java_enforcement
from backend.server import java_manager
from backend.server import jvm_args
from backend.server.locks import get_server_lock, try_acquire, discard_lock
from backend.utils import platform as platform_utils
from backend.utils.java import parse_java_major, parse_java_version_string
from backend.utils.routes import require_server, with_server_lock
from backend.utils.strings import bool_from_str, escape_properties_value
from backend.utils.time import iso_z_from_timestamp, iso_z_now
from backend.utils.upload import (
    UploadTooLargeError,
    env_max_bytes,
    stream_upload_to_temp,
)
from backend.utils.zip import is_within

try:
    import psutil  # type: ignore
except ImportError:  # pragma: no cover - optional dependency fallback
    psutil = None

server_bp = Blueprint('server', __name__, url_prefix='/api')

# Statuses the runtime registry can authoritatively replace. Anything else
# (pending, installing, starting, stopping, failed) is owned by a route
# handler that's currently mutating the server — _augment_with_runtime must
# leave those alone or it silently downgrades 'installing' to 'stopped'
# while the install subprocess is still running, making the UI think the
# server is ready to start while the per-server lock is still held.
#
# CROSS-BRANCH CONTRACT (CC5): this set is mirrored by
# frontend/src/utils/getEffectiveStatus.js:RUNTIME_KNOWN_STATUSES. Any change
# here requires a lockstep frontend update. The pin is enforced by
# tests/test_runtime_status_pin.py.
_RUNTIME_KNOWN_STATUSES = frozenset({'running', 'stopped'})


def cleanup_stale_statuses() -> None:
    """Reset 'installing'/'starting'/'stopping' records from a previous run.

    Called once from create_app() — must tolerate a missing or malformed
    servers.json without crashing startup.
    """
    import json as _json

    stale_states = {'installing', 'starting', 'stopping'}
    try:
        servers = storage.get_all_servers()
    except (OSError, _json.JSONDecodeError):
        return

    for server in servers:
        server_id = server.get('id')
        if not server_id:
            continue
        if (server.get('status') or '').lower() in stale_states:
            try:
                storage.update_server_status(server_id, 'stopped')
            except (OSError, _json.JSONDecodeError):
                pass


def _registry():
    """Lazy accessor for the process registry."""
    return get_server_process_registry()


@lru_cache(maxsize=8)
def _loader_meta_dir(loader: str):
    """Lazy, cached accessor for a per-loader meta staging temp dir."""
    return platform_utils.temp_directory(f'fabricator-meta-{loader}')


def _handle_remove_readonly(func, path, exc_info):
    """Retry deletions on Windows by toggling the readonly bit."""
    try:
        os.chmod(path, stat.S_IWRITE)
    except OSError:
        pass
    func(path)


def _unlink_with_retry(target: Path) -> None:
    try:
        target.unlink()
    except FileNotFoundError:
        return
    except PermissionError:
        target.chmod(stat.S_IWRITE)
        target.unlink()


def _augment_with_runtime(server: dict) -> dict:
    if not server or 'id' not in server:
        return server

    runtime = dict(_registry().get_status(server['id']) or {})
    try:
        mods_path = _registry().resolve_mods_path(server)
        runtime['mods'] = sum(1 for f in mods_path.iterdir() if f.is_file() and f.suffix == '.jar')
    except Exception:
        pass

    augmented = dict(server)
    if runtime:
        augmented['runtime'] = runtime
        runtime_status = runtime.get('status')
        persisted_status = (server.get('status') or '').lower()
        if (
            runtime_status
            and runtime_status != server.get('status')
            and persisted_status in _RUNTIME_KNOWN_STATUSES
        ):
            updated = storage.update_server_status(server['id'], runtime_status)
            if updated:
                augmented = dict(updated)
                augmented['runtime'] = runtime
    return augmented


def _directory_size(path: Path) -> int:
    """Recursively sum the size of every regular file under ``path``.

    A directory's own ``st_size`` is just the inode/block size, so to report a
    meaningful folder size we walk the tree. Symlinks are skipped (to avoid
    loops and double counting) and unreadable entries are ignored.
    """
    total = 0
    try:
        with os.scandir(path) as it:
            for entry in it:
                try:
                    if entry.is_symlink():
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        total += _directory_size(Path(entry.path))
                    else:
                        total += entry.stat(follow_symlinks=False).st_size
                except OSError:
                    continue
    except OSError:
        pass
    return total


def _serialize_file_entry(path: Path, base_path: Path | None = None) -> dict:
    stat_result = path.stat()
    relative_path = path.name
    if base_path is not None:
        try:
            relative_path = path.relative_to(base_path).as_posix()
        except ValueError:
            relative_path = path.name
    is_dir = path.is_dir()
    return {
        'name': path.name,
        'size': _directory_size(path) if is_dir else stat_result.st_size,
        'updatedAt': iso_z_from_timestamp(stat_result.st_mtime),
        'path': str(path),
        'relativePath': relative_path,
        'isDir': is_dir
    }


_SEARCH_DEFAULT_LIMIT = 200
_SEARCH_MAX_LIMIT = 500
_SEARCH_MAX_SCANNED = 200_000

# Console window served per request. The manager buffers ServerManager
# .MAX_LOG_LINES, so anything above that ceiling returns the same lines.
_LOG_DEFAULT_LIMIT = 1000
_LOG_MAX_LIMIT = ServerManager.MAX_LOG_LINES


def _serialize_search_hit(path: Path, base_path: Path) -> dict | None:
    """Directory-entry payload for a search hit.

    Deliberately not _serialize_file_entry: that computes a recursive size for
    directories, which would re-walk the tree once per matching folder. Search
    results only need enough to render a row and open the target, so folders
    report no size.
    """
    try:
        stat_result = path.stat()
        is_dir = path.is_dir()
    except OSError:
        return None

    try:
        relative_path = path.relative_to(base_path).as_posix()
    except ValueError:
        return None

    parent = path.parent.relative_to(base_path).as_posix() if path.parent != base_path else ''
    return {
        'name': path.name,
        'size': None if is_dir else stat_result.st_size,
        'updatedAt': iso_z_from_timestamp(stat_result.st_mtime),
        'path': str(path),
        'relativePath': relative_path,
        'parentPath': parent,
        'isDir': is_dir,
    }


def _ensure_child_path(base: Path, child: str) -> Path:
    candidate = (base / child).resolve()
    base_resolved = base.resolve()
    try:
        candidate.relative_to(base_resolved)
    except ValueError as exc:
        raise ValueError('Invalid path') from exc
    return candidate


# Upload cap for the file manager. Mod jars and configs are small, but this is
# also the natural place to drop a world zip or a datapack, so the default is
# generous and operators on small hosts can lower it. Enforced while the body
# is streamed, so an oversized upload never lands on disk in full.
_DEFAULT_MAX_FILE_UPLOAD_BYTES = 2 * 1024 * 1024 * 1024


def _max_file_upload_bytes() -> int:
    """Return the configured file-manager upload cap in bytes."""
    return env_max_bytes(
        'FABRICATOR_MAX_FILE_UPLOAD_BYTES', _DEFAULT_MAX_FILE_UPLOAD_BYTES
    )


# Path separators on either platform, the NTFS alternate-data-stream colon, and
# control characters. Everything else is allowed through — see
# _sanitize_entry_name for why this is deliberately narrower than
# werkzeug.secure_filename.
_UNSAFE_NAME_CHARS = re.compile(r'[/\\:\x00-\x1f\x7f]')

# Reserved on Windows with or without an extension, so CON.jar is a device too.
_WINDOWS_RESERVED_NAMES = frozenset(
    {'con', 'prn', 'aux', 'nul'}
    | {f'com{i}' for i in range(1, 10)}
    | {f'lpt{i}' for i in range(1, 10)}
)


def _sanitize_entry_name(raw: str) -> str:
    """Return ``raw`` as a safe bare file/folder name, or raise ``ValueError``.

    Deliberately *not* ``werkzeug.secure_filename``: that strips every
    character outside ``[A-Za-z0-9_.-]``, which mangles the mod jars this
    route exists to accept — ``fabric-api-0.102.0+1.21.jar`` would land as
    ``fabric-api-0.102.01.21.jar``. The world-import route can afford that
    because the name it sanitizes is only a display label; here it is the name
    on disk, so a silent rename breaks re-uploading over an older copy and
    leaves the file looking nothing like what the user downloaded.

    What actually matters for safety is that the name cannot escape its
    directory, address a Windows device, or change shape between validation
    and creation. Containment is re-checked against the resolved path by
    _ensure_child_path regardless.
    """
    name = (raw or '').strip()
    if not name:
        raise ValueError('A name is required')
    if _UNSAFE_NAME_CHARS.search(name):
        raise ValueError('Name may not contain path separators or control characters')
    if name in {'.', '..'}:
        raise ValueError('Invalid name')
    # Windows silently drops trailing dots and spaces, so "mod.jar " would be
    # validated under one name and created under another.
    if name != name.rstrip('. '):
        raise ValueError('Name may not end with a dot or a space')
    if name.split('.')[0].lower() in _WINDOWS_RESERVED_NAMES:
        raise ValueError('That name is reserved by the operating system')
    if len(name.encode('utf-8')) > 255:
        raise ValueError('Name is too long')
    return name


def _resolve_browse_dir(server: dict, relative_path: str) -> tuple[Path, Path]:
    """Return ``(base_path, target_dir)`` for a relative directory parameter.

    Both come back resolved so the caller can compare them and take
    ``relative_to`` either way. Raises ``ValueError`` for anything outside the
    install path.
    """
    base_path = _registry().resolve_install_path(server).resolve()
    target_dir = (
        _ensure_child_path(base_path, relative_path) if relative_path else base_path
    )
    return base_path, target_dir


def _resolve_delete_target(base_path: Path, relative: str) -> Path:
    """Return the literal path to delete, validated against ``base_path``.

    Unlike :func:`_ensure_child_path` this does **not** resolve the final
    component: deleting an entry that happens to be a symlink has to remove the
    link, not whatever it points at. A ``world`` symlinked onto a second disk is
    a normal setup for a big server, and rmtree-ing through the link would
    destroy the real world while the panel reported a tidy success.

    The parent chain is still resolved and contained, so the entry itself can
    never be reached from outside the install path.
    """
    candidate = base_path / relative
    # PurePath folds away "." while parsing, so `base / "."` *is* base — which
    # makes this comparison the only place the server root can be recognised.
    # It deliberately leaves ".." alone (it cannot know what a symlink resolves
    # to), so that spelling is refused outright rather than guessed at.
    if candidate == base_path:
        raise ValueError('Refusing to delete the server folder itself')
    if candidate.name in {'', '.', '..'}:
        raise ValueError('Invalid path')
    parent = candidate.parent.resolve()
    try:
        parent.relative_to(base_path)
    except ValueError as exc:
        raise ValueError('Invalid path') from exc
    return parent / candidate.name


def _get_installer(loader: str, install_path: Path):
    """Get the appropriate installer for the given loader."""
    return get_installer_for(loader, install_path)


def _build_server_properties(server: dict) -> dict:
    level_type_value = server.get('levelType', 'default') or 'default'
    if ':' not in level_type_value:
        level_type_value = f"minecraft:{level_type_value}"

    return {
        'server-port': server.get('port', 25565),
        'server-ip': server.get('serverIp', ''),
        'motd': server.get('motd', 'A Minecraft Server'),
        'bug-report-link': server.get('bugReportLink', ''),
        'max-players': server.get('maxPlayers', 20),
        'difficulty': server.get('difficulty', 'normal'),
        'gamemode': server.get('gamemode', 'survival'),
        'force-gamemode': server.get('forceGamemode', False),
        'hardcore': server.get('hardcore', False),
        'allow-flight': server.get('allowFlight', False),
        'pvp': server.get('pvp', True),
        'spawn-protection': server.get('spawnProtection', 16),
        'function-permission-level': server.get('functionPermissionLevel', 2),
        'op-permission-level': server.get('opPermissionLevel', 4),
        'player-idle-timeout': server.get('playerIdleTimeout', 0),
        'pause-when-empty-seconds': server.get('pauseWhenEmptySeconds', 60),
        'view-distance': server.get('viewDistance', 10),
        'simulation-distance': server.get('simulationDistance', 10),
        'level-name': server.get('levelName', 'world'),
        'level-type': level_type_value,
        'level-seed': server.get('seed', ''),
        'generator-settings': server.get('generatorSettings', ''),
        'max-world-size': server.get('maxWorldSize', 29_999_984),
        'generate-structures': server.get('generateStructures', True),
        'spawn-animals': server.get('spawnAnimals', True),
        'spawn-monsters': server.get('spawnMonsters', True),
        'spawn-npcs': server.get('spawnNpcs', True),
        'entity-broadcast-range-percentage': server.get('entityBroadcastRangePercentage', 100),
        'max-chained-neighbor-updates': server.get('maxChainedNeighborUpdates', 1_000_000),
        'max-tick-time': server.get('maxTickTime', 60_000),
        'network-compression-threshold': server.get('networkCompressionThreshold', 256),
        'region-file-compression': server.get('regionFileCompression', 'deflate'),
        'sync-chunk-writes': server.get('syncChunkWrites', True),
        'use-native-transport': server.get('useNativeTransport', True),
        'online-mode': server.get('onlineMode', True),
        'enforce-secure-profile': server.get('enforceSecureProfile', False),
        'hide-online-players': server.get('hideOnlinePlayers', False),
        'prevent-proxy-connections': server.get('preventProxyConnections', False),
        'log-ips': server.get('logIps', True),
        'accepts-transfers': server.get('acceptsTransfers', False),
        'enable-status': server.get('enableStatus', True),
        'status-heartbeat-interval': server.get('statusHeartbeatInterval', 0),
        'white-list': server.get('whitelist', False),
        'enforce-whitelist': server.get('enforceWhitelist', False),
        'enable-command-block': server.get('commandBlocks', True),
        'broadcast-console-to-ops': server.get('broadcastConsoleToOps', True),
        'broadcast-rcon-to-ops': server.get('broadcastRconToOps', True),
        'enable-code-of-conduct': server.get('enableCodeOfConduct', False),
        'enable-jmx-monitoring': server.get('enableJmxMonitoring', False),
        'enable-query': server.get('enableQuery', False),
        'query.port': server.get('queryPort', server.get('port', 25565)),
        'enable-rcon': server.get('enableRcon', False),
        'rcon.port': server.get('rconPort', 25575),
        'rcon.password': server.get('rconPassword', ''),
        'rate-limit': server.get('rateLimit', 0),
        'resource-pack': server.get('resourcePack', ''),
        'resource-pack-sha1': server.get('resourcePackSha1', ''),
        'resource-pack-prompt': server.get('resourcePackPrompt', ''),
        'resource-pack-id': server.get('resourcePackId', ''),
        'require-resource-pack': server.get('requireResourcePack', False),
        'initial-enabled-packs': server.get('initialEnabledPacks', 'vanilla'),
        'initial-disabled-packs': server.get('initialDisabledPacks', ''),
        'text-filtering-config': server.get('textFilteringConfig', ''),
        'text-filtering-version': server.get('textFilteringVersion', 0),
    }


def _record_fields_from_properties(props: dict) -> dict:
    """Map an existing ``server.properties`` onto record fields.

    Settings saves rewrite server.properties from the record, so an imported
    server's real values have to land in the record first or the first save
    would reset them to defaults. Derived from :func:`_build_server_properties`
    by feeding it a marker per field, so the two cannot drift apart.
    """
    marked = _build_server_properties({field: f'\0{field}' for field in _SETTINGS_PROPERTY_FIELDS})
    defaults = _build_server_properties({})
    record = {}
    for key, marker in marked.items():
        field = str(marker).removeprefix('minecraft:').removeprefix('\0')
        if key not in props or field not in _SETTINGS_PROPERTY_FIELDS:
            continue
        raw, default = props[key], defaults[key]
        if isinstance(default, bool):
            record[field] = raw.strip().lower() == 'true'
        elif isinstance(default, int):
            try:
                record[field] = int(raw)
            except ValueError:
                continue
        else:
            record[field] = raw
    return record


def _write_server_properties(server: dict) -> tuple[bool, str | None]:
    try:
        install_path = _registry().resolve_install_path(server)
    except ValueError as exc:
        return False, str(exc)

    properties = _build_server_properties(server)
    props_path = install_path / 'server.properties'
    lines = [
        '# Fabricator server properties',
        f'# Updated {iso_z_now()}',
    ]
    for key, value in properties.items():
        if isinstance(value, bool):
            value = str(value).lower()
        lines.append(f"{key}={escape_properties_value(value, keep_leading_space=key == 'motd')}")

    try:
        props_path.write_text('\n'.join(lines) + '\n', encoding='utf-8')
    except OSError as exc:
        return False, f'Failed to write server.properties: {exc}'

    return True, None


def _java_download_url(system: str, java_major: int) -> str:
    os_map = {'windows': 'windows', 'darwin': 'mac', 'linux': 'linux'}
    os_label = os_map.get(system)
    arch = platform_utils.arch_label()
    if not os_label:
        return f'https://adoptium.net/temurin/releases/?version={java_major}'
    return (
        f'https://api.adoptium.net/v3/binary/latest/{java_major}/ga'
        f'/{os_label}/{arch}/jre/hotspot/normal/eclipse'
    )


def _installer_type(system: str) -> str:
    return {'windows': 'msi', 'darwin': 'pkg', 'linux': 'tar.gz'}.get(system, 'installer')


def _linux_install_command(java_major: int) -> str:
    return f"sudo apt install openjdk-{java_major}-jre-headless"


def _build_java_recommendation(system: str, required_java: int) -> dict:
    return {
        'required_java': required_java,
        'download_url': _java_download_url(system, required_java),
        'linux_install_command': _linux_install_command(required_java),
        'installer_type': _installer_type(system),
        'arch': platform_utils.arch_label(),
    }


def _java_compat_payload(mc_version: str) -> dict:
    compat = resolve_required_java(mc_version)
    return compat.to_dict()


# --------------------------------------------------------------------------- #
# Settings write surface
# --------------------------------------------------------------------------- #
#
# PUT /servers/<id>/settings used to merge whatever JSON it was handed into the
# stored record, stripping only 'id' and 'createdAt'. That let a caller
# overwrite bookkeeping the panel maintains for itself — the installed-content
# manifest, the modpack record, the persisted status, the installer-derived
# launch spec — none of which is a "setting" and none of which any legitimate
# client sends. A client bug that POSTed a whole server object back (a common
# read-modify-write pattern) would silently corrupt the manifest.
#
# The allowlist below is the write surface. It is derived from the two places
# that define what a setting actually is, and the pin test
# tests/test_settings_allowlist.py fails RED if either drifts away from it:
#
#   * every field _build_server_properties reads off the record, and
#   * the record-level tuning the settings form owns
#     (name / memory / memoryMin / launch).

_SETTINGS_RECORD_FIELDS = frozenset({
    'name', 'memory', 'memoryMin', 'memoryUnit', 'javaPath', 'jvmArgs',
    'preStartCommand',
})

_SETTINGS_PROPERTY_FIELDS = frozenset({
    'acceptsTransfers', 'allowFlight', 'broadcastConsoleToOps',
    'broadcastRconToOps', 'bugReportLink', 'commandBlocks', 'difficulty',
    'enableCodeOfConduct', 'enableJmxMonitoring', 'enableQuery',
    'enableRcon', 'enableStatus', 'enforceSecureProfile',
    'enforceWhitelist', 'entityBroadcastRangePercentage', 'forceGamemode',
    'functionPermissionLevel', 'gamemode', 'generateStructures',
    'generatorSettings', 'hardcore', 'hideOnlinePlayers',
    'initialDisabledPacks', 'initialEnabledPacks', 'levelName', 'levelType',
    'logIps', 'maxChainedNeighborUpdates', 'maxPlayers', 'maxTickTime',
    'maxWorldSize', 'motd', 'networkCompressionThreshold', 'onlineMode',
    'opPermissionLevel', 'pauseWhenEmptySeconds', 'playerIdleTimeout',
    'port', 'preventProxyConnections', 'pvp', 'queryPort', 'rateLimit',
    'rconPassword', 'rconPort', 'regionFileCompression',
    'requireResourcePack', 'resourcePack', 'resourcePackId',
    'resourcePackPrompt', 'resourcePackSha1', 'seed', 'serverIp',
    'simulationDistance', 'spawnAnimals', 'spawnMonsters', 'spawnNpcs',
    'spawnProtection', 'statusHeartbeatInterval', 'syncChunkWrites',
    'textFilteringConfig', 'textFilteringVersion', 'useNativeTransport',
    'viewDistance', 'whitelist',
})

SETTABLE_SETTINGS_FIELDS = _SETTINGS_RECORD_FIELDS | _SETTINGS_PROPERTY_FIELDS

# Server-generated fields that GET returns and that mean nothing on write.
# Dropped silently rather than rejected so a read-modify-write client (GET the
# server, change one field, PUT it back) still works — echoing back a value the
# server itself produced is not an attempt to change anything. Everything NOT
# here and NOT settable is rejected loudly, because silently ignoring it would
# leave the caller believing a write landed when it did not.
_SETTINGS_IGNORED_ECHO_FIELDS = frozenset({
    'id', 'createdAt', 'updatedAt', 'runtime',
    'javaCompatibility', 'javaRequirement',
})

_MIN_PORT = 1
_MAX_PORT = 65535


def _coerce_port(value) -> int:
    """Return ``value`` as an in-range TCP port int, or raise ``ValueError``.

    Bools are rejected explicitly: ``int(True)`` is 1, so a JSON ``true`` would
    otherwise sail through as a valid port. Numeric strings ARE accepted and
    converted, which is what keeps the stored record's type stable — see
    :func:`_normalize_port` for why that matters.
    """
    if isinstance(value, bool):
        raise ValueError('port must be a number')
    try:
        port = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError('port must be a number') from exc
    if not _MIN_PORT <= port <= _MAX_PORT:
        raise ValueError(f'port must be between {_MIN_PORT} and {_MAX_PORT}')
    return port


def _normalize_port(data: dict) -> str | None:
    """Coerce ``data['port']`` to an int in place; return an error message or None.

    Persisting the coerced value is what makes the duplicate-port check
    trustworthy. The check compares the requested port against every stored
    record, and ``"25565" == 25565`` is False in Python — so a record that ever
    held a string port would silently accept a second server on the same port.
    Normalizing on every write (create AND settings) means the stored type can
    only ever be int.
    """
    if 'port' not in data:
        return None
    try:
        data['port'] = _coerce_port(data['port'])
    except ValueError as exc:
        return str(exc)
    return None


def _normalize_memory(data: dict, server: dict | None = None) -> str | None:
    """Validate and normalize JVM heap settings.

    ``memory`` is the maximum heap (-Xmx), while ``memoryMin`` is the
    initial/minimum heap (-Xms). Legacy records without ``memoryMin`` use
    ``memory`` for both values.
    """
    if not any(key in data for key in ('memory', 'memoryMin', 'memoryUnit')):
        return None

    server = server or {}
    memory = data.get('memory', server.get('memory', 4))
    # A legacy record's implicit min tracks whatever max is being saved, so
    # lowering memory alone does not trip the min > max check.
    memory_min = data.get('memoryMin', server.get('memoryMin', memory))
    memory_unit = str(data.get('memoryUnit', server.get('memoryUnit', 'GB'))).upper()

    if memory_unit not in ('GB', 'MB'):
        return 'Memory unit must be GB or MB'

    try:
        memory = float(memory)
        memory_min = float(memory_min)
    except (TypeError, ValueError):
        return 'Memory values must be numbers'

    # isfinite: float() accepts 'inf'/'nan', which would persist as
    # non-JSON Infinity/NaN and launch with -Xmxinf.
    if not (math.isfinite(memory) and math.isfinite(memory_min)):
        return 'Memory values must be finite numbers'

    if memory <= 0 or memory_min <= 0:
        return 'Memory values must be greater than zero'

    if memory_min > memory:
        return 'Minimum memory cannot exceed maximum memory'

    # Keep integer values as ints rather than persisting 8.0, while still
    # permitting values such as 0.5 GB.
    if 'memory' in data:
        data['memory'] = int(memory) if memory.is_integer() else memory

    if 'memoryMin' in data:
        data['memoryMin'] = (
            int(memory_min) if memory_min.is_integer() else memory_min
        )

    if 'memoryUnit' in data:
        data['memoryUnit'] = memory_unit

    return None


def _port_taken_by_other(port: int, servers: list, exclude_id=None) -> bool:
    """True when another server already holds ``port``.

    Both sides are coerced before comparing so a legacy record that stored its
    port as a string still collides correctly. A record whose port is
    unparseable is treated as not-a-conflict — it cannot bind anything anyway,
    and refusing a create because of an unrelated corrupt record would be worse.
    """
    for server in servers:
        if exclude_id is not None and server.get('id') == exclude_id:
            continue
        try:
            existing = _coerce_port(server.get('port', 25565))
        except ValueError:
            continue
        if existing == port:
            return True
    return False


def _normalize_launch_overrides(data: dict) -> str | None:
    """Validate and normalize ``javaPath`` / ``jvmArgs`` / ``preStartCommand`` in-place.

    Returns an error message, or None when the payload is fine. Both fields are
    user-owned launch tuning (#54): the JVM binary the server runs on, and extra
    flags appended after the installer's own. Validating on write is what keeps
    the launch builder's read path total — it must not raise, since the
    server-detail probe builds the command too.

    Empty values are normalized to "" / "" so clearing a field in the UI removes
    the override rather than persisting a blank that looks set.
    """
    for key in ('javaPath', 'jvmArgs'):
        if key not in data:
            continue
        try:
            if key == 'javaPath':
                data[key] = jvm_args.validate_java_path(data[key])
            else:
                # Stored as the raw string the user typed so the settings form
                # round-trips exactly; the launch builder re-splits it.
                raw = data[key]
                jvm_args.validate_jvm_args(raw)
                data[key] = raw.strip() if isinstance(raw, str) else raw
        except jvm_args.JvmArgsError as exc:
            return str(exc)
    # Shell command run before each start (#103). One line: cmd.exe and sh
    # disagree on what a newline means, so a multi-line script belongs in a file.
    if 'preStartCommand' in data:
        raw = data['preStartCommand']
        if raw is None:
            raw = ''
        if not isinstance(raw, str):
            return 'Pre-start command must be a string'
        raw = raw.strip()
        if len(raw) > 2000:
            return f'Pre-start command is too long ({len(raw)} characters, max 2000)'
        if any(ch in raw for ch in '\r\n\0'):
            return 'Pre-start command must be a single line'
        data['preStartCommand'] = raw
    return None


def _server_java_check_payload(server: dict) -> dict:
    runtime = _registry().get_java_runtime(server)
    compat = resolve_required_java(server.get('version', ''))
    detected_java = runtime.get('major_version')
    required_java = compat.required_java
    meets_requirement = (
        compat.enforceable and
        isinstance(detected_java, int) and
        detected_java >= int(required_java)
    )
    enforcement_skipped = skip_java_enforcement()
    if enforcement_skipped and compat.enforceable:
        meets_requirement = True
    return {
        'runtime': runtime,
        'compatibility': compat.to_dict(),
        'required_java': required_java,
        'detected_java': detected_java,
        'enforceable': compat.enforceable,
        'meets_requirement': bool(meets_requirement),
        'java_enforcement_skipped': enforcement_skipped,
    }


@server_bp.route('/health', methods=['GET'])
def health_check():
    return jsonify({'healthy': True})


@server_bp.route('/servers', methods=['GET'])
def get_servers():
    servers = [_augment_with_runtime(server) for server in storage.get_all_servers()]
    return jsonify(servers)


@server_bp.route('/servers/order', methods=['PUT'])
def reorder_servers():
    """Persist the switcher order; the first server is the default on open (#84)."""
    ids = (request.get_json(silent=True) or {}).get('ids')
    if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids):
        return jsonify({'error': 'ids must be a list of server ids'}), 400
    servers = storage.reorder_servers(ids)
    return jsonify([_augment_with_runtime(server) for server in servers])


@server_bp.route('/servers', methods=['POST'])
def create_server():
    # C1 managed cap-1 lock: the only legitimate create is the first-boot
    # bootstrap while the host has zero records; every later create is refused.
    if is_managed() and storage.get_all_servers():
        return jsonify({
            'error': 'Server creation is disabled in managed mode (one server per host)'
        }), 403

    data = request.get_json()

    if not data:
        return jsonify({'error': 'Request body is required'}), 400

    required_fields = ['name', 'version', 'loader', 'port', 'installPath']
    missing_fields = [field for field in required_fields if field not in data]

    if missing_fields:
        return jsonify({
            'error': f'Missing required fields: {", ".join(missing_fields)}'
        }), 400

    error = _validate_new_server(data)
    if error:
        return jsonify({'error': error}), 400

    # Schedules are only written through the /schedules routes, which validate them.
    data.pop('schedules', None)
    # Likewise the status page options, through their own route.
    data.pop('statusPage', None)
    # Only the import route may register a folder outside the server root.
    data.pop('external', None)

    try:
        data['status'] = 'pending'
        return jsonify(_create_server_record(data)), 201
    except Exception as exc:
        return jsonify({'error': str(exc)}), 500


def _validate_new_server(data: dict) -> Optional[str]:
    """Normalize the launch/port/memory fields of a new record in place."""
    # Coerce before the duplicate check so the comparison is int-vs-int, and
    # before the record is written so the stored type is always int. An
    # unparseable port is the caller's mistake — a 400, not an unhandled 500.
    data.setdefault('port', 25565)
    error = _normalize_port(data)
    if error:
        return error
    requested_port = data['port']

    if _port_taken_by_other(requested_port, storage.get_all_servers()):
        return f'Port {requested_port} is already in use by another server'

    # Same validation as the settings route — the create modal offers javaPath
    # too, and an unvalidated value here would produce a server that installs
    # fine and then refuses to start.
    error = _normalize_launch_overrides(data)
    if error:
        return error

    # Validate JVM heap settings before persisting them. ``memory`` is -Xmx
    # and ``memoryMin`` is -Xms; when memoryMin is omitted it inherits memory
    # for compatibility with existing clients.
    return _normalize_memory(data)


def _create_server_record(data: dict) -> dict:
    """Persist a validated record and attach its Java requirement."""
    compatibility = _java_compat_payload(data.get('version', ''))
    data['javaCompatibility'] = compatibility
    server = storage.create_server(data)
    java_check = _server_java_check_payload(server)
    recommendation = None
    if compatibility.get('required_java'):
        recommendation = _build_java_recommendation(
            platform_utils.platform_label(),
            int(compatibility['required_java'])
        )
    server['javaRequirement'] = {
        **java_check,
        'recommended_install': recommendation
    }
    return server


# Fields the import form may set; everything else comes from the folder.
_IMPORT_FIELDS = (
    'name', 'version', 'loader', 'port', 'memory', 'memoryMin', 'memoryUnit',
    'javaPath', 'jvmArgs',
)


@server_bp.route('/servers/import/inspect', methods=['POST'])
def inspect_import():
    data = request.get_json(silent=True) or {}
    try:
        path = server_importer.validate_folder(data.get('path'))
        return jsonify(server_importer.inspect_folder(path))
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400


@server_bp.route('/servers/import', methods=['POST'])
def import_server():
    """Register a server folder Fabricator did not create.

    ``mode`` is ``copy`` (the default: duplicate it into the server root and
    leave the original alone) or ``inplace`` (run it where it is; deleting it
    in Fabricator then keeps the folder). Copying and Modrinth linking run in
    a worker reporting through the install-progress store.
    """
    if is_managed():
        return jsonify({'error': 'Server import is disabled in managed mode'}), 403

    data = request.get_json(silent=True) or {}
    mode = data.get('mode', 'copy')
    if mode not in ('copy', 'inplace'):
        return jsonify({'error': "mode must be 'copy' or 'inplace'"}), 400
    # The launch target is re-detected here, never taken from the client: it
    # ends up on a java command line.
    try:
        source = server_importer.validate_folder(data.get('path'))
        detected = server_importer.inspect_folder(source)
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400
    if not detected['launch']:
        return jsonify({'error': 'No server jar or launch file found in that folder'}), 400

    registry = _registry()
    # Neither mode may swallow the server root: copying it would recurse into
    # its own copy, and registering it in place would put every server inside one.
    if source == registry.base_dir or source in registry.base_dir.parents:
        return jsonify({'error': 'That folder contains the Fabricator server root'}), 400
    if mode == 'inplace':
        for other in storage.get_all_servers():
            try:
                other_path = registry.resolve_install_path(other)
            except ValueError:
                continue
            if other_path == source or other_path in source.parents or source in other_path.parents:
                return jsonify({'error': f"That folder is already used by server '{other.get('name')}'"}), 400

    record = _record_fields_from_properties(server_importer.read_properties(source))
    record.update({
        'name': detected['name'],
        'version': detected['version'],
        'loader': detected['loader'],
        **({'port': detected['port']} if detected['port'] else {}),
        **{field: data[field] for field in _IMPORT_FIELDS if field in data},
        'launch': detected['launch'],
        'installPath': str(source) if mode == 'inplace' else '',
        'status': 'installing',
    })
    if mode == 'inplace':
        record['external'] = True
    missing = [field for field in ('name', 'version', 'loader') if not record.get(field)]
    if missing:
        return jsonify({'error': f'Missing required fields: {", ".join(missing)}'}), 400

    error = _validate_new_server(record)
    if error:
        return jsonify({'error': error}), 400

    server = _create_server_record(record)
    server_id = server['id']
    install_progress.clear(server_id)
    install_progress.update(server_id, phase='starting', server_id=server_id)

    def _run_import():
        worker_lock = get_server_lock(server_id)
        worker_lock.acquire()
        try:
            if mode == 'copy':
                install_progress.update(server_id, phase='copying')
                # Symlinks are followed: copying the link itself (a world kept
                # on another disk, say) would leave the copy writing into the
                # original server's files.
                shutil.copytree(
                    source, registry.resolve_install_path(server),
                    dirs_exist_ok=True, ignore_dangling_symlinks=True,
                )
            install_progress.update(server_id, phase='linking_mods')
            install_progress.update(server_id, **_link_imported_mods(server))
            storage.update_server_status(server_id, 'stopped')
            install_progress.update(server_id, phase='done')
        except Exception as exc:  # noqa: BLE001 - surfaced to the UI
            logger.exception('Import of %s failed', source)
            storage.update_server_status(server_id, 'failed')
            install_progress.update(server_id, phase='failed', error=f'Import failed: {exc}')
        finally:
            worker_lock.release()

    threading.Thread(target=_run_import, name=f'import-{server_id}', daemon=True).start()
    return jsonify({
        **server,
        'progress': {'active': True, **install_progress.get(server_id)},
    }), 202


def _link_imported_mods(server: dict) -> dict:
    """Record every jar Modrinth recognises by hash in the content manifest.

    Best-effort: an unreachable Modrinth leaves the jars untracked, exactly
    like hand-dropped ones, rather than failing the import.
    """
    from backend.modrinth import installed as modrinth_installed

    content_path = _registry().resolve_content_path(server)
    jars = sorted(
        path for path in content_path.iterdir()
        if path.is_file() and path.name.lower().endswith(('.jar', '.jar.disabled'))
    )
    try:
        resolved = modrinth_installed.resolve_jar_files(ModrinthClient(), jars)
    except Exception as exc:  # noqa: BLE001 - see docstring
        logger.warning('Modrinth lookup for imported server failed: %s', exc)
        return {'mods_total': len(jars), 'mods_linked': 0, 'mods_link_error': str(exc)}

    now = iso_z_now()
    for filename, meta in resolved.items():
        storage.record_content_install(
            server['id'], filename, {**meta, 'pinned': False, 'installedAt': now},
        )
    return {
        'mods_total': len(jars),
        'mods_linked': len(resolved),
        'mods_unlinked': [jar.name for jar in jars if jar.name not in resolved],
    }


@server_bp.route('/servers/<server_id>', methods=['GET'])
@require_server
def get_server_details(server_id, server):
    augmented = _augment_with_runtime(server)
    # JVM heap stats are opt-in (Settings -> Display): probing runs jcmd, so
    # only the Overview asks for them, and only when the user enabled it.
    runtime = augmented.get('runtime')
    if request.args.get('heap') == '1' and runtime:
        manager = _registry().get_manager(server_id)
        heap = manager.jvm_heap_info() if manager else None
        if heap:
            runtime['ram'] = {**(runtime.get('ram') or {}), **heap}
    return jsonify(augmented)


@server_bp.route('/servers/<server_id>/java-status', methods=['GET'])
@require_server
def get_server_java_status(server_id, server):
    """Report the effective runtime and Java compatibility for one server."""
    return jsonify(_server_java_check_payload(server))


@server_bp.route('/servers/<server_id>/logs', methods=['GET'])
def get_server_logs(server_id):
    # type=int yields None on unparseable input, so fall back explicitly rather
    # than passing None through to the slice. Clamped to the manager's retained
    # window — a larger limit can't return more than is buffered anyway.
    limit = request.args.get('limit', default=_LOG_DEFAULT_LIMIT, type=int)
    if not limit or limit <= 0:
        limit = _LOG_DEFAULT_LIMIT
    limit = min(limit, _LOG_MAX_LIMIT)
    logs = _registry().get_logs(server_id, limit)
    return jsonify(logs)


@server_bp.route('/servers/<server_id>/files', methods=['GET'])
@require_server
def browse_server_files(server_id, server):
    relative_path = request.args.get('path', '').strip()

    try:
        base_path = _registry().resolve_install_path(server)
        target_path = _ensure_child_path(base_path, relative_path) if relative_path else base_path
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400

    if not target_path.exists() or not target_path.is_dir():
        return jsonify({'error': 'Directory not found'}), 404

    entries = [
        _serialize_file_entry(entry, base_path)
        for entry in target_path.iterdir()
    ]

    entries.sort(key=lambda entry: (0 if entry['isDir'] else 1, entry['name'].lower()))

    current_relative = '' if target_path == base_path else target_path.relative_to(base_path).as_posix()
    return jsonify({
        'currentPath': current_relative,
        'absolutePath': str(target_path),
        'entries': entries,
    })


@server_bp.route('/servers/<server_id>/files/search', methods=['GET'])
@require_server
def search_server_files(server_id, server):
    query = request.args.get('q', '').strip()
    scope = request.args.get('path', '').strip()
    limit = request.args.get('limit', default=_SEARCH_DEFAULT_LIMIT, type=int)
    limit = max(1, min(limit or _SEARCH_DEFAULT_LIMIT, _SEARCH_MAX_LIMIT))

    if not query:
        return jsonify({'error': 'Query parameter q is required'}), 400

    try:
        # Resolve up front: _ensure_child_path returns a resolved path, and the
        # hits are made relative to base_path, so both sides must agree.
        base_path = _registry().resolve_install_path(server).resolve()
        root_path = _ensure_child_path(base_path, scope) if scope else base_path
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400

    if not root_path.exists() or not root_path.is_dir():
        return jsonify({'error': 'Directory not found'}), 404

    needle = query.lower()
    results = []
    scanned = 0
    truncated = False

    # os.walk with followlinks=False keeps symlinked directories from turning the
    # walk into a cycle. The scan cap stops a search inside a huge world folder
    # from pinning the request thread; the client is told when it fires.
    for dir_path, dir_names, file_names in os.walk(root_path, followlinks=False):
        dir_names.sort(key=str.lower)
        file_names.sort(key=str.lower)
        for name in dir_names + file_names:
            scanned += 1
            if scanned > _SEARCH_MAX_SCANNED:
                truncated = True
                break
            if needle not in name.lower():
                continue
            entry = _serialize_search_hit(Path(dir_path) / name, base_path)
            if entry is not None:
                results.append(entry)
            # Collect one past the limit so an exact-limit result set isn't
            # mislabelled as truncated.
            if len(results) > limit:
                truncated = True
                break
        if truncated:
            break

    return jsonify({
        'query': query,
        'scope': '' if root_path == base_path else root_path.relative_to(base_path).as_posix(),
        'results': results[:limit],
        'truncated': truncated,
    })


@server_bp.route('/servers/<server_id>/files/content', methods=['GET'])
@require_server
def get_server_file_content(server_id, server):
    path_param = request.args.get('path', '').strip()
    if not path_param:
        return jsonify({'error': 'Path query parameter is required'}), 400

    try:
        base_path = _registry().resolve_install_path(server)
        target_path = _ensure_child_path(base_path, path_param)
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400

    if not target_path.exists() or not target_path.is_file():
        return jsonify({'error': 'File not found'}), 404

    try:
        with open(target_path, 'r', encoding='utf-8') as file_handle:
            content = file_handle.read()
    except UnicodeDecodeError:
        return jsonify({'error': 'File is not UTF-8 text'}), 400

    relative_path = target_path.relative_to(base_path).as_posix()
    return jsonify({'path': relative_path, 'content': content})


@server_bp.route('/servers/<server_id>/files/content', methods=['PUT'])
@require_server
@with_server_lock
def update_server_file_content(server_id, server):
    data = request.get_json() or {}
    path_param = (data.get('path') or '').strip()
    content = data.get('content')

    if not path_param:
        return jsonify({'error': 'Path is required'}), 400
    if content is None:
        return jsonify({'error': 'Content is required'}), 400

    try:
        base_path = _registry().resolve_install_path(server)
        target_path = _ensure_child_path(base_path, path_param)
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400

    if not target_path.exists() or not target_path.is_file():
        return jsonify({'error': 'File not found'}), 404

    try:
        with open(target_path, 'w', encoding='utf-8') as file_handle:
            file_handle.write(content)
    except OSError as exc:
        return jsonify({'error': f'Failed to write file: {exc}'}), 500

    return jsonify({'success': True})


@server_bp.route('/servers/<server_id>/files/upload', methods=['POST'])
@require_server
def upload_server_file(server_id, server):
    """Stream one uploaded file into a directory under the server's install path.

    The raw bytes are the request body (``fetch(url, { body: file })``) rather
    than multipart form data — the same shape as the world-import and .mrpack
    uploads, because the cap has to be applied *while* the body is written and
    multipart parsing buffers it first. The destination folder comes from
    ``?path=`` and the name from ``?filename=`` or the ``X-Filename`` header.

    One file per request: the client fans out over a multi-select, which is what
    gives it per-file progress and lets one rejected file leave the rest alone.

    Deliberately not wrapped in ``@with_server_lock``: a jar over a home upstream
    link can take minutes, and holding the per-server lock for the whole stream
    would 409 the Start the user is uploading mods in order to reach. The lock is
    taken around the commit instead — the same split the world-import route
    makes, and the only moment an install or a restore could actually collide.
    """
    dir_param = request.args.get('path', '').strip()
    overwrite = bool_from_str(request.args.get('overwrite'))

    raw_name = request.args.get('filename') or request.headers.get('X-Filename') or ''
    try:
        filename = _sanitize_entry_name(raw_name)
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400

    try:
        base_path, target_dir = _resolve_browse_dir(server, dir_param)
        target = _ensure_child_path(target_dir, filename)
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400

    if not target_dir.is_dir():
        return jsonify({'error': 'Directory not found'}), 404

    # _ensure_child_path resolves, so a symlink pointing *outside* the install
    # path was already rejected above. One pointing back inside still needs
    # stopping here: writing through it would silently rewrite a different file
    # from the one the user is looking at.
    if (target_dir / filename).is_symlink():
        return jsonify({'error': f'{filename} is a symlink'}), 409

    if target.is_dir():
        return jsonify({'error': f'{filename} is a folder'}), 409

    if target.exists() and not overwrite:
        return jsonify({
            'error': f'{filename} already exists',
            'code': 'file-exists',
            'name': filename,
        }), 409

    max_bytes = _max_file_upload_bytes()
    if request.content_length and request.content_length > max_bytes:
        return jsonify({'error': f'Upload exceeds the {max_bytes}-byte limit'}), 413

    # Staged inside the destination directory so the commit below is a rename on
    # one filesystem: atomic, and a half-written jar is never visible to the
    # loader under its real name. The leading dot keeps it out of the way if the
    # process dies between the two steps.
    staged = target_dir / f'.fabricator-upload-{uuid.uuid4().hex}.part'
    try:
        written = stream_upload_to_temp(request.stream, staged, max_bytes=max_bytes)
    except UploadTooLargeError as exc:
        return jsonify({'error': str(exc)}), 413
    except OSError as exc:
        return jsonify({'error': f'Failed to save the upload: {exc}'}), 500

    if written == 0:
        staged.unlink(missing_ok=True)
        return jsonify({'error': 'Empty upload — no file received'}), 400

    lock = try_acquire(server_id)
    if lock is None:
        staged.unlink(missing_ok=True)
        return jsonify(
            {'error': 'Another operation is in progress for this server'}
        ), 409

    try:
        os.replace(staged, target)
    except OSError as exc:
        staged.unlink(missing_ok=True)
        return jsonify({'error': f'Failed to save the upload: {exc}'}), 500
    finally:
        lock.release()

    logger.info(
        'Uploaded %s (%d bytes) into %s on server %s',
        filename, written, dir_param or '/', server_id,
    )
    return jsonify({
        'success': True,
        'entry': _serialize_file_entry(target, base_path),
    }), 201


@server_bp.route('/servers/<server_id>/files', methods=['DELETE'])
@require_server
@with_server_lock
def delete_server_files(server_id, server):
    """Delete one or more entries under the server's install path.

    Takes ``{paths: [...], recursive: bool}`` and answers with the
    ``{deleted, errors}`` shape the bulk mod delete uses, so one bad entry in a
    multi-select doesn't sink the rest. A non-empty folder needs ``recursive``;
    without it that entry comes back tagged ``code: 'not-empty'`` so the client
    can ask before someone one-clicks their world away.
    """
    data = request.get_json(silent=True) or {}
    paths = data.get('paths')
    if isinstance(paths, str):
        paths = [paths]
    if not isinstance(paths, list) or not paths:
        return jsonify({'error': 'paths must be a non-empty list'}), 400

    recursive = bool(data.get('recursive'))

    try:
        base_path = _registry().resolve_install_path(server).resolve()
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400

    deleted = []
    errors = []

    for raw_path in paths:
        relative = raw_path.strip() if isinstance(raw_path, str) else ''
        if not relative:
            errors.append({'path': raw_path, 'error': 'Path is required'})
            continue

        try:
            target = _resolve_delete_target(base_path, relative)
        except ValueError as exc:
            errors.append({'path': relative, 'error': str(exc)})
            continue

        # exists() follows symlinks, so a dangling link needs the second check
        # or it could never be cleaned up from the file manager.
        if not target.exists() and not target.is_symlink():
            errors.append({'path': relative, 'error': 'Not found'})
            continue

        try:
            if target.is_symlink() or not target.is_dir():
                _unlink_with_retry(target)
            else:
                if not recursive and any(target.iterdir()):
                    errors.append({
                        'path': relative,
                        'error': f'{target.name} is not empty',
                        'code': 'not-empty',
                    })
                    continue
                shutil.rmtree(target, onerror=_handle_remove_readonly)
        except OSError as exc:
            # A running server holds its jar and world files open on Windows;
            # report that per entry rather than failing the whole request.
            errors.append({'path': relative, 'error': f'Could not delete: {exc}'})
            continue

        deleted.append(relative)

    if deleted:
        logger.info('Deleted %d entries from server %s', len(deleted), server_id)

    return jsonify({'success': not errors, 'deleted': deleted, 'errors': errors})


@server_bp.route('/servers/<server_id>/files/folder', methods=['POST'])
@require_server
@with_server_lock
def create_server_folder(server_id, server):
    """Create one folder under the server's install path.

    Upload needs somewhere to land: a fresh vanilla install has no ``mods/`` and
    often no ``config/``, so without this the file manager can't reach the
    folders people actually hand-install into.
    """
    data = request.get_json(silent=True) or {}
    dir_param = (data.get('path') or '').strip()

    try:
        name = _sanitize_entry_name(data.get('name') or '')
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400

    try:
        base_path, parent_dir = _resolve_browse_dir(server, dir_param)
        target = _ensure_child_path(parent_dir, name)
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400

    if not parent_dir.is_dir():
        return jsonify({'error': 'Directory not found'}), 404

    if target.exists() or (parent_dir / name).is_symlink():
        return jsonify({'error': f'{name} already exists', 'code': 'file-exists'}), 409

    try:
        target.mkdir()
    except OSError as exc:
        return jsonify({'error': f'Failed to create folder: {exc}'}), 500

    return jsonify({
        'success': True,
        'entry': _serialize_file_entry(target, base_path),
    }), 201


@server_bp.route('/servers/<server_id>/mods', methods=['GET'])
@require_server
def list_server_mods(server_id, server):
    try:
        mods_path = _registry().resolve_mods_path(server)
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400

    # Merge in the install manifest so each jar carries the Modrinth project it
    # came from. Without it the client can only guess identity from the
    # filename, which misses whenever the jar isn't named after its slug.
    manifest = storage.get_content_manifest(server_id)

    files = []
    for path in mods_path.iterdir():
        if not path.is_file():
            continue
        entry = _serialize_file_entry(path, mods_path)
        recorded = manifest.get(path.name)
        if recorded:
            entry['modrinth'] = recorded
        files.append(entry)

    return jsonify(sorted(files, key=lambda entry: entry['name'].lower()))


@server_bp.route('/servers/<server_id>/mods/<path:filename>', methods=['DELETE'])
@require_server
def delete_server_mod(server_id, filename, server):
    try:
        mods_path = _registry().resolve_mods_path(server)
        target = _ensure_child_path(mods_path, filename)
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400

    if not target.exists() or not target.is_file():
        return jsonify({'error': 'Mod file not found'}), 404

    _unlink_with_retry(target)
    storage.forget_content(server_id, [target.name])
    return jsonify({'success': True, 'message': f'{target.name} removed'})


@server_bp.route('/servers/<server_id>/mods', methods=['DELETE'])
@require_server
def bulk_delete_server_mods(server_id, server):
    data = request.get_json(silent=True) or {}
    filenames = data.get('filenames', [])
    if not isinstance(filenames, list) or not filenames:
        return jsonify({'error': 'filenames must be a non-empty list'}), 400

    try:
        mods_path = _registry().resolve_mods_path(server)
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400

    deleted = []
    errors = []
    # Manifest keys are bare basenames; `filenames` may arrive as relative
    # paths, so forget by the resolved target's name rather than the input.
    forget_names = []
    for filename in filenames:
        try:
            target = _ensure_child_path(mods_path, filename)
        except ValueError as exc:
            errors.append({'filename': filename, 'error': str(exc)})
            continue
        if not target.exists() or not target.is_file():
            errors.append({'filename': filename, 'error': 'File not found'})
            continue
        _unlink_with_retry(target)
        deleted.append(filename)
        forget_names.append(target.name)

    storage.forget_content(server_id, forget_names)
    return jsonify({'success': True, 'deleted': deleted, 'errors': errors})


DISABLED_SUFFIX = '.disabled'


@server_bp.route('/servers/<server_id>/mods', methods=['PATCH'])
@require_server
def toggle_server_mods(server_id, server):
    """Enable/disable jars by renaming ``x.jar`` <-> ``x.jar.disabled`` (#83).

    Every loader only picks up ``*.jar``, and it's the convention launchers
    like Prism use, so a jar disabled here stays disabled anywhere else.
    """
    data = request.get_json(silent=True) or {}
    filenames = data.get('filenames', [])
    enabled = data.get('enabled')
    if not isinstance(filenames, list) or not filenames:
        return jsonify({'error': 'filenames must be a non-empty list'}), 400
    if not isinstance(enabled, bool):
        return jsonify({'error': 'enabled must be a boolean'}), 400

    try:
        mods_path = _registry().resolve_mods_path(server)
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400

    renamed = {}
    errors = []
    for filename in filenames:
        try:
            target = _ensure_child_path(mods_path, filename)
        except ValueError as exc:
            errors.append({'filename': filename, 'error': str(exc)})
            continue
        if not target.is_file():
            errors.append({'filename': filename, 'error': 'File not found'})
            continue
        name = target.name
        is_disabled = name.lower().endswith('.jar' + DISABLED_SUFFIX)
        if not is_disabled and not name.lower().endswith('.jar'):
            errors.append({'filename': filename, 'error': 'Not a .jar file'})
            continue
        if is_disabled == (not enabled):
            continue  # Already in the requested state.
        new_name = name[:-len(DISABLED_SUFFIX)] if enabled else name + DISABLED_SUFFIX
        destination = target.with_name(new_name)
        if destination.exists():
            errors.append({'filename': filename, 'error': f'{new_name} already exists'})
            continue
        try:
            target.rename(destination)
        except OSError as exc:
            errors.append({'filename': filename, 'error': str(exc)})
            continue
        renamed[name] = new_name

    storage.rename_content(server_id, renamed)
    return jsonify({'success': True, 'renamed': renamed, 'errors': errors})


SERVER_ICON = 'server-icon.png'
ICON_MAX_BYTES = 10 * 1024 * 1024
# Checked before decoding: a small PNG can still expand to gigabytes of pixels.
ICON_MAX_PIXELS = 4096 * 4096


def _server_icon_path(server: dict) -> Path:
    return _registry().resolve_install_path(server) / SERVER_ICON


def existing_server_icon(server: dict) -> Path | None:
    """The server's icon file, or None. A symlink is refused, not followed: the
    icon is readable by tokens and on the public status page, which would
    otherwise serve whatever file the link points at."""
    path = _server_icon_path(server)
    return path if path.is_file() and not path.is_symlink() else None


@server_bp.route('/servers/<server_id>/icon', methods=['GET'])
@require_server
def get_server_icon(server_id, server):
    try:
        path = existing_server_icon(server)
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400
    if path is None:
        return jsonify({'error': 'No server icon'}), 404
    return send_file(path, mimetype='image/png', max_age=0)


@server_bp.route('/servers/<server_id>/icon', methods=['PUT'])
@require_server
def set_server_icon(server_id, server):
    """Turn any image into the 64x64 ``server-icon.png`` Minecraft shows in
    the server list (#85). The raw image is the request body. Non-square images
    are centre-cropped rather than squashed. Read at server start only.
    """
    if request.content_length and request.content_length > ICON_MAX_BYTES:
        return jsonify({'error': 'Image is larger than 10 MB'}), 413
    data = request.stream.read(ICON_MAX_BYTES + 1)
    if len(data) > ICON_MAX_BYTES:
        return jsonify({'error': 'Image is larger than 10 MB'}), 413

    try:
        with Image.open(io.BytesIO(data)) as img:
            if img.width * img.height > ICON_MAX_PIXELS:
                return jsonify({'error': 'Image dimensions are too large'}), 400
            icon = ImageOps.fit(ImageOps.exif_transpose(img).convert('RGBA'), (64, 64), Image.LANCZOS)
    except (OSError, ValueError, Image.DecompressionBombError):
        return jsonify({'error': 'Not a supported image file'}), 400

    try:
        target = _server_icon_path(server)
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400
    if not target.parent.is_dir():
        return jsonify({'error': 'Server is not installed yet'}), 409
    if target.is_symlink():
        return jsonify({'error': f'{SERVER_ICON} is a symlink'}), 409

    staged = target.with_name(f'.{SERVER_ICON}.{uuid.uuid4().hex}')
    try:
        icon.save(staged, 'PNG')
        os.replace(staged, target)
    except OSError as exc:
        staged.unlink(missing_ok=True)
        return jsonify({'error': f'Failed to save icon: {exc}'}), 500
    return jsonify({'success': True})


@server_bp.route('/servers/<server_id>/icon', methods=['DELETE'])
@require_server
def delete_server_icon(server_id, server):
    try:
        path = _server_icon_path(server)
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400
    if path.is_file() and not path.is_symlink():
        _unlink_with_retry(path)
    return jsonify({'success': True})


@server_bp.route('/servers/<server_id>/settings', methods=['PUT'])
@require_server
@with_server_lock
def update_server_settings(server_id, server):
    data = request.get_json()

    if not data:
        return jsonify({'error': 'Request body is required'}), 400

    # C2 managed reject: launch config (command / javaPath / the whole launch
    # object) is installer-owned; no legitimate settings caller sets it. Refuse
    # explicitly rather than silently strip so a managed override is loud.
    if is_managed():
        forbidden = [
            key for key in ('command', 'javaPath', 'jvmArgs', 'preStartCommand', 'launch')
            if key in data
        ]
        if forbidden:
            return jsonify({
                'error': f"Not editable in managed mode: {', '.join(forbidden)}"
            }), 400

    # Normalize the launch-tuning fields before anything is persisted: a bad
    # value here would otherwise only surface as a server that refuses to start.
    error = _normalize_launch_overrides(data)
    if error:
        return jsonify({'error': error}), 400

    error = _normalize_memory(data, server)
    if error:
        return jsonify({'error': error}), 400

    # Same coercion the create route applies, for the same reason: the stored
    # port type must stay int or the duplicate check silently stops working.
    error = _normalize_port(data)
    if error:
        return jsonify({'error': error}), 400
    if 'port' in data and _port_taken_by_other(
        data['port'], storage.get_all_servers(), exclude_id=server_id
    ):
        return jsonify({
            'error': f"Port {data['port']} is already in use by another server"
        }), 400

    # Drop the server-generated echo fields, then refuse anything left that is
    # not a setting. Rejecting rather than stripping keeps a caller from
    # believing it changed 'status' or 'modContent' when it did not.
    for field in _SETTINGS_IGNORED_ECHO_FIELDS:
        data.pop(field, None)

    unsettable = sorted(key for key in data if key not in SETTABLE_SETTINGS_FIELDS)
    if unsettable:
        return jsonify({
            'error': f"Not a server setting: {', '.join(unsettable)}",
            'unsettable_fields': unsettable,
        }), 400

    runtime_status = _registry().get_status(server_id)
    if runtime_status.get('status') == 'running':
        return jsonify({'error': 'Stop the server before changing settings'}), 409

    server = storage.update_server(server_id, data)

    if not server:
        return jsonify({'error': 'Server not found'}), 404

    success, error_message = _write_server_properties(server)
    if not success:
        return jsonify({'error': error_message}), 500

    _registry().invalidate(server_id)

    return jsonify(server)


@server_bp.route('/servers/<server_id>/autostart', methods=['PUT'])
@require_server
def set_server_autostart(server_id, server):
    """Set the server's boot auto-start mode (always / never / last).

    This is a Fabricator-level preference, not a server.properties value, so it
    can be changed at any time — including while the server is running — and
    does not rewrite server.properties or invalidate the process manager.
    """
    from backend.server.autostart import VALID_MODES, normalize_mode

    data = request.get_json(silent=True) or {}
    mode = str(data.get('mode') or '').lower()
    if mode not in VALID_MODES:
        return jsonify({
            'error': f"mode must be one of {', '.join(sorted(VALID_MODES))}"
        }), 400

    updated = storage.update_server(server_id, {'autoStart': normalize_mode(mode)})
    if not updated:
        return jsonify({'error': 'Server not found'}), 404

    return jsonify({
        'success': True,
        'autoStart': mode,
        'server': _augment_with_runtime(updated),
    })


@server_bp.route('/servers/<server_id>', methods=['DELETE'])
@require_server
@with_server_lock
def delete_server_route(server_id, server):
    # Stop running process if needed
    _registry().stop_server(server_id)

    # Resolve install path to clean up files
    install_path = None
    try:
        install_path = _registry().resolve_install_path(server)
    except ValueError:
        install_path = None

    # Remove every scheduled backup for this server BEFORE we forget it,
    # then drop the per-server backups JSON file. Defensive: importing
    # the backups package lazily here avoids dragging APScheduler into
    # cold-import code paths that don't otherwise need it (e.g. the
    # PyInstaller bundle starting up without the scheduler enabled).
    try:
        from backend.backups import storage as backups_storage
        from backend.backups import scheduler as backups_scheduler

        for cfg in backups_storage.list_configs(server_id):
            cfg_id = cfg.get('id')
            if cfg_id:
                backups_scheduler.remove_job(cfg_id)
        backups_storage.delete_server_file(server_id)
    except Exception:
        # Backup cleanup is best-effort — never block server deletion.
        pass

    # Scheduled-command jobs; their records go with the server record below.
    from backend.schedules.service import remove_job as remove_schedule_job
    for schedule in server.get('schedules') or []:
        remove_schedule_job(schedule.get('id'))

    storage.delete_server(server_id)
    discard_lock(server_id)

    # Delete files on disk — unless the folder was imported in place and
    # belongs to the user.
    removal_error = None
    if install_path and install_path.exists() and not server.get('external'):
        try:
            shutil.rmtree(install_path, onerror=_handle_remove_readonly)
        except OSError as exc:
            removal_error = str(exc)

    response = {
        'success': removal_error is None,
        'message': 'Server deleted successfully' if not removal_error else 'Server removed but files could not be deleted',
    }
    if server.get('external'):
        response['message'] = 'Server removed; its folder was left on disk'
    if removal_error:
        response['error'] = removal_error
    return jsonify(response), 200 if removal_error is None else 500


def _pack_loader_version(installer, prepared, mc_version: str) -> Optional[str]:
    """The loader build the pack declares, if this installer can supply it.

    A modpack is assembled against one loader build and its mods are compiled
    against that build's internals. Installing the newest one instead is how a
    pack that works everywhere else dies on startup: "Fresh & Smooth" pins
    NeoForge 21.1.169, and on 21.1.248 Moonlight's mixin finds nothing to
    attach to and takes the server down before it boots.

    Returns None when the pack says nothing, names a different loader, or
    names a build this loader cannot offer — pinning a version that does not
    exist would turn a working install into a failed one, so an unusable pin
    is ignored rather than obeyed.
    """
    declared = str(getattr(prepared, 'loader_version', '') or '').strip()
    if not declared:
        return None

    try:
        available = upgrade_service.loader_build_available(installer, mc_version, declared)
    except Exception:  # noqa: BLE001 - a version list we cannot read is not fatal
        logger.warning('Could not list loader versions; ignoring the pack pin')
        return None

    if not available:
        logger.warning(
            'Modpack asks for loader %s but it is not available for %s; '
            'installing the default instead', declared, mc_version,
        )
        return None
    return declared


def _install_pending_modpack(
    server_id: str, install_path: Path, intent: dict, prepared,
) -> None:
    """Install the modpack requested at create time, once the loader is in.

    Runs inside the install worker, so there is no request in flight and
    nobody to prompt. Never raises: the loader install has already succeeded
    and the server is usable, so a pack that fails leaves a working server and
    a recorded error rather than turning the whole create into a failure.
    """
    label = pending_modpack.describe(intent)

    def _on_progress(stage='', current=0, total=0, detail=''):
        install_progress.update(
            server_id,
            phase='installing_modpack',
            modpack_name=label,
            modpack_stage=stage,
            modpack_current=current,
            modpack_total=total,
            modpack_detail=detail,
        )

    _on_progress(stage='starting')

    try:
        result = pending_modpack.install_prepared(
            ModrinthClient(), prepared, intent, install_path, _on_progress
        )
    except Exception as exc:  # noqa: BLE001 - a bad pack must not fail the server
        logger.exception('Modpack install failed for server %s', server_id)
        storage.update_server(server_id, {'pendingModpack': None})
        install_progress.update(server_id, modpack_error=str(exc))
        return

    storage.update_server(server_id, {
        'modpack': pending_modpack.modpack_record(result),
        'pendingModpack': None,
    })
    pending_modpack.cleanup(result)
    install_progress.update(
        server_id,
        modpack_installed=True,
        modpack_uncertain=len(result.get('uncertain_mod_files') or []),
        modpack_missing=len(result.get('missing_files') or []),
    )


@server_bp.route('/servers/<server_id>/install', methods=['POST'])
@require_server
def install_server(server_id, server):
    """Start the server installation asynchronously.

    Java guards are validated synchronously — failures return 400
    immediately without spawning a thread. On success the actual install
    (download + subprocess + persist) runs in a daemon thread that pushes
    phase + bytes-progress into ``install_progress``. The frontend polls
    ``GET /api/servers/<id>/install/progress`` until the phase becomes
    ``done`` or ``failed``.

    Note: this route does NOT use ``@with_server_lock`` — the worker
    thread itself acquires the per-server RLock via ``get_server_lock``
    (RLock is thread-bound, so the request thread can only probe it).
    """
    # Synchronous validation (fail-fast, no thread spawn).
    loader = (server.get('loader') or '').strip().lower()
    if not loader:
        return jsonify({'error': 'Server has no mod loader configured'}), 400
    mc_version = server.get('version')
    if not mc_version:
        return jsonify({'error': 'Server has no Minecraft version configured'}), 400

    try:
        install_path = _registry().resolve_install_path(server)
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400

    # A modpack asked for at create time is installed by this same worker,
    # right after the loader. It used to be a second request the browser fired
    # once it saw the loader finish, which meant closing the screen or
    # refreshing lost the pack entirely (#63). Stored on the server record so
    # it is visible to anyone debugging a half-finished create.
    body = request.get_json(silent=True)
    modpack_param = body.get('modpack') if isinstance(body, dict) else None

    # A modpack's overrides can plant files anywhere under the server root (an
    # @args_file included), which is why modpack installs are bucketed "never".
    # This route is in the manage bucket, so honouring the field for a token
    # caller would smuggle that reach in through the back door. Rejected rather
    # than ignored, before anything is persisted, so an attempt is visible
    # instead of quietly installing a bare loader. Session behaviour unchanged.
    if modpack_param is not None and is_token_request():
        return jsonify({
            'error': 'modpack is not accepted for token-authenticated requests'
        }), 400

    modpack_intent = pending_modpack.normalize_intent(modpack_param)

    installer = _get_installer(loader, install_path)
    if not installer:
        supported = supported_loaders()
        return jsonify({
            'error': (
                f'Unsupported loader: {loader}. '
                f'Supported loaders: {", ".join(supported)}.'
            )
        }), 400

    # Detect contention synchronously: the per-server RLock is owned by
    # whichever thread currently holds it. ``try_acquire`` returns None if
    # busy. We immediately release the lock so the worker thread (a
    # different thread; RLock release is thread-bound) can acquire it
    # itself in ``_run_install``. Any racing POST in the tiny gap is
    # caught by the ``install_progress.is_active`` belt-and-braces check
    # below — once the 'starting' entry exists, racing requests get 409.
    if install_progress.is_active(server_id):
        return jsonify({'error': 'Another operation is in progress for this server'}), 409
    probe = try_acquire(server_id)
    if probe is None:
        return jsonify({'error': 'Another operation is in progress for this server'}), 409
    probe.release()

    # Write the 'starting' busy marker IMMEDIATELY after probe release,
    # BEFORE the Java guards. Closes the race window where a concurrent
    # POST during the (~70-line) Java-guard block would see is_active=False
    # AND a free lock and start a second install thread. With the marker
    # in place from here on, every failure path that returns 400 below
    # MUST call ``install_progress.clear(server_id)`` so the user's retry
    # (after fixing Java) isn't blocked by a stale 'starting' entry.
    install_progress.update(
        server_id,
        phase='starting',
        server_id=server_id,
        loader=loader,
        mc_version=mc_version,
    )

    # Java guards (synchronous — fail-fast, clear marker, return 400).
    java_check = _server_java_check_payload(server)
    compat = java_check['compatibility']
    if java_check['enforceable'] and not java_check['meets_requirement']:
        required_java = int(java_check['required_java'])
        detected_java = java_check['detected_java']
        runtime = java_check['runtime']
        install_progress.clear(server_id)
        return jsonify({
            'success': False,
            'error': (
                f'Java {required_java}+ is required for Minecraft {server.get("version")} '
                f'(detected: {detected_java if detected_java is not None else "unknown"})'
            ),
            'java_missing': bool(runtime.get('java_missing', False)),
            'java_too_old': detected_java is not None,
            'required_java': required_java,
            'detected_java': detected_java,
            'server_java_target': runtime.get('java_exec'),
            'compatibility': compat,
            'recommended_install': _build_java_recommendation(
                platform_utils.platform_label(),
                required_java
            )
        }), 400

    # Second Java guard — installers that themselves invoke java need a
    # usable JDK at install time even when the MC-compat branch above
    # didn't fire (e.g. non-enforceable older MC version that we still
    # want to allow installing for the user).
    if installer.requires_java_for_install:
        runtime = java_check['runtime']
        detected_java = java_check.get('detected_java')
        java_missing = bool(runtime.get('java_missing', False))
        required_java_raw = java_check.get('required_java')
        required_java = int(required_java_raw) if required_java_raw else None
        java_too_old = (
            detected_java is not None
            and required_java is not None
            and int(detected_java) < required_java
        )
        if java_missing or java_too_old:
            install_progress.clear(server_id)
            return jsonify({
                'success': False,
                'error': (
                    f'Java is required to install this loader. '
                    f'Detected: {detected_java if detected_java is not None else "none"}.'
                ),
                'java_missing': java_missing,
                'java_too_old': java_too_old,
                'required_java': required_java,
                'detected_java': detected_java,
                'server_java_target': runtime.get('java_exec'),
                'compatibility': compat,
                'recommended_install': _build_java_recommendation(
                    platform_utils.platform_label(),
                    required_java if required_java else 21
                )
            }), 400

    # Hand the installer the same Java the runtime path will use.
    # Default no-op for Fabric/Vanilla (they don't invoke Java);
    # NeoForge subprocess reads self.java_exec to honour managed Java
    # and per-server javaPath overrides instead of falling through to
    # whatever ``java`` happens to be on PATH.
    installer.set_java_exec(java_check['runtime'].get('java_exec'))

    # At this point we're committed to running the install. The
    # 'starting' progress entry is already in place from above; we just
    # need the persistent status flip on the server record.
    storage.update_server_status(server_id, 'installing')

    if modpack_intent:
        storage.update_server(server_id, {'pendingModpack': modpack_intent})

    # The worker thread acquires + releases the per-server lock itself
    # because RLock is thread-bound (Python's RLock binds the owning
    # thread on acquire and only that thread can release). The worker
    # uses blocking acquire so that any other operation queued in the
    # tiny race window is serialized rather than racing the install.
    def _run_install():
        worker_lock = get_server_lock(server_id)
        worker_lock.acquire()
        prepared = None
        try:
            def _on_progress(phase, detail):
                install_progress.update(server_id, phase=phase, **detail)

            # Fetch the pack before the loader: it declares which loader build
            # it was assembled against, and installing a different one breaks
            # mods that were compiled against that build's internals.
            loader_version = None
            if modpack_intent:
                install_progress.update(server_id, phase='resolving_modpack')
                try:
                    prepared = pending_modpack.prepare(ModrinthClient(), modpack_intent)
                    loader_version = _pack_loader_version(
                        installer, prepared, mc_version
                    )
                    if loader_version:
                        install_progress.update(
                            server_id, loader_version=loader_version,
                        )
                except Exception as exc:  # noqa: BLE001 - fall back to a bare server
                    logger.exception('Could not prepare modpack for %s', server_id)
                    install_progress.update(server_id, modpack_error=str(exc))
                    storage.update_server(server_id, {'pendingModpack': None})

            try:
                result = installer.install_with_config(
                    mc_version=mc_version,
                    server_config=server,
                    loader_version=loader_version,
                    progress_callback=_on_progress,
                )
            except Exception as exc:
                storage.update_server_status(server_id, 'failed')
                install_progress.update(
                    server_id, phase='failed', error=f'Installation crashed: {exc}'
                )
                return

            if result.success:
                updates: dict = {'status': 'stopped'}
                if result.launch is not None:
                    updates['launch'] = result.launch.to_dict()
                # A Fabric/Quilt server.jar does not name its build, so a later
                # pack switch or loader update can only compare against this
                # (#104). Without a pack pin, the installer reports its pick.
                installed_build = loader_version or (result.details or {}).get('loader_version')
                if installed_build:
                    updates['loaderVersion'] = installed_build
                storage.update_server(server_id, updates)
                if modpack_intent and prepared is not None:
                    _install_pending_modpack(
                        server_id, install_path, modpack_intent, prepared,
                    )
                # The installer already emitted 'done' before returning;
                # this update is idempotent and ensures the entry has the
                # final status flip for the frontend.
                install_progress.update(server_id, phase='done')
            else:
                storage.update_server_status(server_id, 'failed')
                install_progress.update(
                    server_id, phase='failed', error=result.message
                )
        finally:
            if prepared is not None:
                prepared.cleanup()
            worker_lock.release()

    threading.Thread(
        target=_run_install,
        name=f"server-install-{server_id}",
        daemon=True,
    ).start()

    # Return current progress (includes the 'starting' entry we just inserted).
    return jsonify({
        'active': install_progress.is_active(server_id),
        **install_progress.get(server_id),
    }), 202


@server_bp.route('/servers/<server_id>/upgrade', methods=['POST'])
@require_server
def upgrade_server(server_id, server):
    """Queue a Minecraft version upgrade, or a loader-build swap.

    A body with ``loader_version`` swaps the build of a modded loader under an
    unchanged Minecraft version (#104). One with ``version`` upgrades the
    Minecraft version; on a modded server that moves its mods too, and
    ``acknowledge_disabled`` lists the jars the user agreed to disable (from
    the preflight below). The worker makes a mandatory full-server snapshot
    before stopping the JVM. It shares the established install-progress
    protocol so callers can use the existing polling endpoint while the
    migration runs.
    """
    payload = request.get_json(silent=True) or {}
    if not isinstance(payload, dict):
        return jsonify({'error': 'Request body must be a JSON object'}), 400
    if payload.get('loader_version') is not None:
        kind, run = 'loader_upgrade', upgrade_service.upgrade_loader
        validate, target_key = upgrade_service.validate_loader_upgrade, 'loader_version'
        from_value = server.get('loaderVersion')
    else:
        acknowledged = payload.get('acknowledge_disabled') or []
        if not isinstance(acknowledged, list) or not all(isinstance(n, str) for n in acknowledged):
            return jsonify({'error': 'acknowledge_disabled must be a list of filenames'}), 400
        kind = 'upgrade'
        run = partial(upgrade_service.upgrade_server, acknowledged=acknowledged)
        validate, target_key = upgrade_service.validate_upgrade, 'version'
        from_value = server.get('version')
    try:
        target_version = validate(server, payload.get(target_key))
    except upgrade_service.UpgradeError as exc:
        return jsonify({'error': str(exc)}), 400

    if install_progress.is_active(server_id):
        return jsonify({'error': 'Another operation is in progress for this server'}), 409
    probe = try_acquire(server_id)
    if probe is None:
        return jsonify({'error': 'Another operation is in progress for this server'}), 409
    probe.release()

    install_progress.update(
        server_id,
        phase='starting',
        server_id=server_id,
        kind=kind,
        from_version=from_value,
        to_version=target_version,
    )

    def _run_upgrade():
        try:
            def _on_progress(phase, detail):
                install_progress.update(server_id, phase=phase, kind=kind, **detail)

            result = run(
                server_id, target_version, progress_callback=_on_progress,
            )
            install_progress.update(
                server_id, phase='done', kind=kind, **result,
            )
        except Exception as exc:  # surfaced to the polling client
            logger.exception('Server upgrade failed for %s', server_id)
            install_progress.update(
                server_id, phase='failed', kind=kind, error=str(exc),
            )

    threading.Thread(
        target=_run_upgrade,
        name=f'server-upgrade-{server_id}',
        daemon=True,
    ).start()
    return jsonify({
        'active': install_progress.is_active(server_id),
        **install_progress.get(server_id),
    }), 202


@server_bp.route('/servers/<server_id>/upgrade/preflight', methods=['GET'])
@require_server
def preflight_upgrade(server_id, server):
    """What a modded Minecraft upgrade would do to the mods. Changes nothing.

    Network-bound (two Modrinth bulk lookups plus the loader's version list),
    so the UI calls it once when the user starts the upgrade.
    """
    try:
        report = upgrade_service.preflight_modded_upgrade(server, request.args.get('version'))
    except upgrade_service.UpgradeError as exc:
        return jsonify({'error': str(exc)}), 400
    return jsonify(report)


@server_bp.route('/servers/<server_id>/install/progress', methods=['GET'])
@require_server
def get_install_progress(server_id, server):
    """Return current install progress for the server.

    ``active`` is True iff there's an entry whose phase isn't ``done`` or
    ``failed``. Frontend polls this endpoint at ~750ms intervals until
    ``active`` flips to False.
    """
    progress = install_progress.get(server_id)
    return jsonify({
        'active': install_progress.is_active(server_id),
        **progress,
    })


@server_bp.route('/servers/<server_id>/start', methods=['POST'])
@require_server
@with_server_lock
def start_server_by_id(server_id, server):
    if server.get('status') == 'pending':
        return jsonify({
            'error': 'Server not installed yet. Call /install first.'
        }), 400

    if server.get('status') == 'installing':
        return jsonify({
            'error': 'Server is currently installing. Please wait.'
        }), 400

    compat = resolve_required_java(server.get('version', ''))
    required_java_major = compat.required_java if compat.enforceable else None
    if skip_java_enforcement():
        required_java_major = None

    # A pre-start command can run for minutes; without this the UI would show
    # "stopped" and offer Start again while it works.
    marked_starting = bool(server.get('preStartCommand')) and server.get('status') == 'stopped'
    if marked_starting:
        storage.update_server_status(server_id, 'starting')

    try:
        result = _registry().start_server(
            server,
            required_java_major=required_java_major
        )
    except ValueError as exc:
        if marked_starting:
            storage.update_server_status(server_id, 'stopped')
        return jsonify({'error': str(exc)}), 400

    if result.get('stopping'):
        # The manager refused because a stop() is still draining (a start that
        # raced past the status snapshot above). Do NOT write status here — that
        # would clobber the persisted 'stopping' back to 'stopped' mid-drain.
        return jsonify({
            'error': result.get('message', 'Server is stopping. Please wait for it to fully stop.'),
            'server': _augment_with_runtime(server),
        }), 409

    status_value = result.get('status')
    success = status_value == 'running'
    updated_server = (
        storage.update_server_status(server_id, status_value)
        if status_value else server
    )

    response = {
        'success': success,
        'message': result.get('message', ''),
        'java_missing': result.get('java_missing', False),
        'java_too_old': result.get('java_too_old', False),
        'required_java': result.get('required_java', required_java_major),
        'detected_java': result.get('detected_java'),
        'server_java_target': result.get('server_java_target'),
        'compatibility': compat.to_dict(),
        'server': _augment_with_runtime(updated_server or server)
    }
    if required_java_major:
        response['recommended_install'] = _build_java_recommendation(
            platform_utils.platform_label(),
            int(required_java_major)
        )
    return jsonify(response), 200 if success else 400


@server_bp.route('/servers/<server_id>/stop', methods=['POST'])
@require_server
def stop_server_by_id(server_id, server):
    current_status = server.get('status')

    if current_status == 'stopping':
        return jsonify({
            'success': True,
            'message': 'Server is already stopping',
            'server': _augment_with_runtime(server),
        }), 200

    if current_status != 'running':
        result = _registry().stop_server(server_id)
        status_value = result.get('status', 'stopped')
        updated_server = storage.update_server_status(server_id, status_value) or server
        return jsonify({
            'success': True,
            'message': result.get('message', ''),
            'server': _augment_with_runtime(updated_server),
        }), 200

    updated_server = storage.update_server_status(server_id, 'stopping') or server

    def _stop_worker():
        try:
            result = _registry().stop_server(server_id)
            storage.update_server_status(server_id, result.get('status', 'stopped'))
        except Exception:
            # Never leave the persisted status stuck at 'stopping' — the manager
            # clears its own _stopping flag in stop()'s finally, so the JVM is
            # gone regardless; a stuck 'stopping' would otherwise mislead the UI.
            logger.exception("Stop worker for server %s failed", server_id)
            storage.update_server_status(server_id, 'stopped')

    threading.Thread(target=_stop_worker, daemon=True).start()

    return jsonify({
        'success': True,
        'message': 'Server is stopping',
        'server': _augment_with_runtime(updated_server),
    }), 200


@server_bp.route('/servers/<server_id>/restart', methods=['POST'])
@require_server
@with_server_lock
def restart_server_by_id(server_id, server):
    # Same reason as the start route: the pre-start command can run for minutes.
    marked_starting = bool(server.get('preStartCommand')) and server.get('status') in ('running', 'stopped')
    if marked_starting:
        storage.update_server_status(server_id, 'starting')

    try:
        result = _registry().restart_server(server)
    except (ValueError, RuntimeError) as exc:
        if marked_starting:
            # A failed stop half leaves the old process up; report what is true.
            storage.update_server_status(server_id, _registry().get_status(server_id).get('status', 'stopped'))
        return jsonify({'error': str(exc)}), 400

    start_status = result['start'].get('status')
    success = start_status == 'running'
    updated_server = (
        storage.update_server_status(server_id, start_status)
        if start_status else server
    )

    response = {
        'success': success,
        'message': result['start'].get('message', ''),
        'details': result,
        'server': _augment_with_runtime(updated_server or server)
    }
    return jsonify(response), 200 if success else 400


@server_bp.route('/java/status', methods=['GET'])
def get_java_status():
    """Return managed Java status, system Java probe and Temurin asset metadata."""
    import re
    import subprocess

    system = platform_utils.platform_label()
    mc_version = request.args.get('mc_version', '').strip()
    required_java_param = request.args.get('required_java')
    java_path_param = request.args.get('java_path') or None

    # java_path names a binary this handler then executes (``_probe`` below), so
    # honouring it for a token caller is arbitrary process execution from a READ
    # route. Rejected rather than ignored: silently probing a different binary
    # would answer a question the caller did not ask, and a hard 400 makes an
    # attempt visible instead of quietly succeeding. Session behaviour unchanged.
    if java_path_param is not None and is_token_request():
        return jsonify({
            'error': 'java_path is not accepted for token-authenticated requests'
        }), 400

    compat = resolve_required_java(mc_version) if mc_version else None
    required_java = None
    if required_java_param:
        try:
            required_java = int(required_java_param)
        except ValueError:
            required_java = None
    if required_java is None and compat and compat.required_java is not None:
        required_java = int(compat.required_java)
    if required_java is None and mc_version:
        required_java = java_manager.required_java_for(mc_version)
    maximum = max_java_for(mc_version, request.args.get('loader'))

    def _probe(path):
        """Probe ``path -version`` — byte-same semantics as the old inline probe."""
        try:
            result = subprocess.run(
                [path, '-version'],
                capture_output=True,
                text=True,
                **platform_utils.subprocess_no_window_kwargs(),
            )
        except FileNotFoundError:
            return False, None, None
        version_output = (result.stdout or '') + (result.stderr or '')
        if result.returncode != 0:
            return False, None, None
        return (
            True,
            parse_java_version_string(version_output),
            parse_java_major(version_output),
        )

    # The flat fields mirror the binary START would use (registry
    # ``_resolve_java_exec``: explicit javaPath -> ``find_compatible_java``
    # (system-if-sufficient -> managed) -> ``'java'`` on PATH). The trailing
    # ``or 'java'`` mirrors the registry's fallback, so a present-but-too-old
    # system Java keeps being reported instead of "not installed". Without a
    # known required major there is no "effective Java" (the resolver needs a
    # major), so the probe stays the plain PATH/param probe.
    path_probe_target = java_path_param or 'java'
    java_path = path_probe_target
    if java_path_param is None and required_java is not None:
        java_path = java_manager.find_compatible_java(int(required_java), maximum) or 'java'

    installed, version, detected_major = _probe(java_path)

    recommendation = (
        _build_java_recommendation(system, int(required_java))
        if required_java is not None else None
    )
    enforcement_skipped = skip_java_enforcement()
    meets_requirement = (
        installed and
        required_java is not None and
        detected_major is not None and
        detected_major >= required_java and
        (maximum is None or detected_major <= maximum)
    )
    if (
        enforcement_skipped and
        required_java is not None and
        installed and
        isinstance(detected_major, int)
    ):
        meets_requirement = True

    # ``system_java`` stays a PATH-only (or explicit-param) probe: when the
    # flat fields follow a managed install, this block keeps telling the PATH
    # truth. Same meets_requirement formula (incl. the enforcement-skip
    # override), applied to the PATH probe.
    if java_path == path_probe_target:
        system_installed = installed
        system_major = detected_major
        system_meets = meets_requirement
    else:
        system_installed, _, system_major = _probe(path_probe_target)
        system_meets = (
            system_installed and
            required_java is not None and
            system_major is not None and
            system_major >= required_java and
            (maximum is None or system_major <= maximum)
        )
        if (
            enforcement_skipped and
            required_java is not None and
            system_installed and
            isinstance(system_major, int)
        ):
            system_meets = True

    system_java_block = {
        'path': path_probe_target,
        'version': system_major,
        'meets_requirement': bool(system_meets),
    }

    managed_block = None
    asset_block = None
    install_major = None
    asset_error = None
    if required_java is not None:
        managed_info = java_manager.managed_java_info(int(required_java))
        install_major = managed_info['major']
        managed_block = {
            'path': managed_info['path'],
            'installed': managed_info['installed'],
            'major': managed_info['major'],
            'substituted': managed_info['substituted'],
        }
        try:
            asset = java_manager.adoptium_asset_url(int(required_java))
            asset_block = {
                'download_url': asset['download_url'],
                'filename': asset['filename'],
                'size_bytes': asset['size_bytes'],
                'checksum_algorithm': asset['checksum_algorithm'],
                'install_major': asset['install_major'],
                'substituted': asset['substituted'],
            }
        except RuntimeError as exc:
            asset_error = str(exc)

    return jsonify({
        # New structured fields consumed by JavaInstallModal.vue
        'required_java': required_java,
        'install_major': install_major,
        'system_java': system_java_block,
        'managed_java': managed_block,
        'asset': asset_block,
        'asset_error': asset_error,
        'arch': platform_utils.arch_label(),
        # Legacy flat fields kept for backward compatibility
        'installed': installed,
        'version': version,
        'detected_major': detected_major,
        'java_path': java_path,
        'meets_requirement': meets_requirement,
        'java_enforcement_skipped': enforcement_skipped,
        'platform': system,
        'download_url': (
            asset_block['download_url'] if asset_block
            else (recommendation['download_url'] if recommendation else _java_download_url(system, 21))
        ),
        'linux_install_command': recommendation['linux_install_command'] if recommendation else _linux_install_command(21),
        'recommended_install': recommendation,
        'compatibility': compat.to_dict() if compat else None,
    })


@server_bp.route('/java/install', methods=['POST'])
def install_java_endpoint():
    """Kick off a managed Java install for the given major version."""
    data = request.get_json(silent=True) or {}
    major_raw = data.get('major')
    try:
        major = int(major_raw)
    except (TypeError, ValueError):
        return jsonify({'error': 'Field "major" must be an integer'}), 400
    if major < 8 or major > 99:
        return jsonify({'error': f'Unsupported Java major: {major}'}), 400

    task_id = java_manager.start_install_task(major)
    task = java_manager.get_install_task(task_id) or {}
    return jsonify({
        'task_id': task_id,
        'status': task.get('status', 'queued'),
        'requested_major': task.get('requested_major'),
        'install_major': task.get('install_major'),
        'substituted': task.get('substituted', False),
    })


@server_bp.route('/java/install/progress/<task_id>', methods=['GET'])
def get_java_install_progress(task_id):
    """Poll for progress of a managed Java install task."""
    task = java_manager.get_install_task(task_id)
    if not task:
        return jsonify({'error': 'Task not found'}), 404
    return jsonify(task)


@server_bp.route('/java/install/<task_id>', methods=['DELETE'])
def cancel_java_install(task_id):
    """Signal cancellation for an in-flight managed Java install task.

    Best-effort: a Python thread cannot be hard-killed, so the worker only
    notices the cancel between phases / between download chunks. The
    per-request HTTP timeout bounds how long a wedged socket can keep the
    worker alive after cancellation. Returns 404 for unknown task ids and
    409 when the task is already in a terminal state.
    """
    task = java_manager.get_install_task(task_id)
    if not task:
        return jsonify({'error': 'Task not found'}), 404
    cancelled = java_manager.cancel_install_task(task_id)
    if not cancelled:
        return jsonify({
            'error': 'Task is already in a terminal state',
            'status': task.get('status'),
        }), 409
    return jsonify(java_manager.get_install_task(task_id) or {})


@server_bp.route('/java/installed', methods=['GET'])
def list_installed_java():
    """List managed Java runtimes plus the system Java probe.

    Used by the Java manager in the Settings tab to render installed
    runtimes. Managed entries are removable; the system entry is informational
    only (lives outside Fabricator's data directory).

    Each managed entry carries ``used_by``: the names of the servers running on
    it or that would start on it; the UI tags the rest "Unused" (#109).
    """
    managed = java_manager.list_installed_java()
    # load_servers raises on a corrupt index rather than reading as empty: an
    # empty read would mark every runtime unused.
    # shortcut: one `java -version` per server via the start resolver; cache the
    # PATH probe if this panel gets slow with many servers.
    in_use = []
    for server in storage.load_servers():
        java = _registry().java_exec_in_use(server)
        # which + is_within's resolve() also catch a PATH java symlinked into a managed JDK.
        in_use.append((server.get('name') or server.get('id'), Path(shutil.which(java) or java)))
    for entry in managed:
        base = java_manager.managed_java_dir(entry['major'])
        entry['used_by'] = [name for name, binary in in_use if is_within(base, binary)]
    return jsonify({
        'managed': managed,
        'system': java_manager.system_java_info(),
    })


@server_bp.route('/java/installed/<int:major>', methods=['DELETE'])
def uninstall_installed_java(major):
    """Remove a managed Java runtime by major version.

    Returns 404 when no managed install exists for ``major``. Removal is safe:
    if a server later needs the removed runtime, the normal resolution flow
    re-triggers the install prompt on next start.
    """
    try:
        removed = java_manager.uninstall_java(major)
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400
    if not removed:
        return jsonify({'error': f'No managed Java {major} install found'}), 404
    return jsonify({'success': True, 'major': major})


@server_bp.route('/jvm-presets', methods=['GET'])
def get_jvm_presets():
    """Saved JVM flag presets (#108), offered on every server's settings page."""
    try:
        return jsonify({'presets': jvm_args.load_presets()})
    except (ValueError, OSError) as exc:
        return jsonify({'error': f'Could not read the saved JVM presets: {exc}'}), 500


@server_bp.route('/jvm-presets', methods=['PUT'])
def save_jvm_presets():
    """Replace the whole preset list; see ``jvm_args.save_presets``."""
    data = request.get_json(silent=True)
    presets = data.get('presets') if isinstance(data, dict) else None
    try:
        return jsonify({'presets': jvm_args.save_presets(presets)})
    except jvm_args.JvmArgsError as exc:
        return jsonify({'error': str(exc)}), 400
    except OSError as exc:
        return jsonify({'error': f'Could not save the JVM presets: {exc}'}), 500


@server_bp.route('/metrics/system', methods=['GET'])
def get_system_metrics():
    if not psutil:
        return jsonify({'error': 'System metrics are unavailable'}), 500

    cpu_percent = psutil.cpu_percent(interval=0.1)
    memory = psutil.virtual_memory()
    return jsonify({
        'cpu': {
            'percent': round(cpu_percent, 1)
        },
        'memory': {
            'percent': round(memory.percent, 1),
            'totalBytes': memory.total,
            'usedBytes': memory.used
        }
    })


@server_bp.route('/servers/<server_id>/metrics', methods=['GET'])
@require_server
def get_server_metrics(server_id, server):
    """Get performance metrics for a specific server."""
    runtime = _registry().get_status(server_id) or {}

    metrics = {
        'status': runtime.get('status', 'stopped'),
        'ram': runtime.get('ram'),
        'cpu': runtime.get('cpu'),
        'tps': runtime.get('tps'),
        'tpsSupported': runtime.get('tpsSupported'),
        'pid': runtime.get('pid'),
    }

    return jsonify(metrics)


def _validated_loader(loader):
    """Return the normalised loader name, or None when it is not a known loader.

    Called BEFORE anything builds a path out of ``loader``: the metadata staging
    directory is named after this value and created with ``mkdir(parents=True)``,
    and creating a directory from an unvalidated request path segment is wrong
    regardless of who asked. Validated against the same LOADER_REGISTRY that
    ``get_installer_for`` resolves against, so the two can never disagree.
    """
    normalised = (loader or '').strip().lower()
    if normalised not in supported_loaders():
        return None
    return normalised


@server_bp.route('/loaders/<loader>/versions/game', methods=['GET'])
def get_loader_game_versions(loader):
    """Return Minecraft versions supported by ``loader``."""
    normalised = _validated_loader(loader)
    if normalised is None:
        return jsonify({'error': f'Unknown loader: {loader}'}), 404
    installer = _get_installer(normalised, _loader_meta_dir(normalised))
    if installer is None:
        return jsonify({'error': f'Unknown loader: {loader}'}), 404
    return jsonify(installer.get_minecraft_versions())


@server_bp.route('/loaders/<loader>/versions/loader', methods=['GET'])
def get_loader_loader_versions(loader):
    """Return loader-specific versions for ``loader``.

    Some loaders (e.g. Vanilla) do not have a separate loader version; those
    return an empty list.
    """
    normalised = _validated_loader(loader)
    if normalised is None:
        return jsonify({'error': f'Unknown loader: {loader}'}), 404
    installer = _get_installer(normalised, _loader_meta_dir(normalised))
    if installer is None:
        return jsonify({'error': f'Unknown loader: {loader}'}), 404
    mc_version = request.args.get('mc_version')
    return jsonify(installer.get_available_versions(mc_version))


@server_bp.route('/servers/<server_id>/console', methods=['POST'])
@require_server
def send_console_command(server_id, server):
    data = request.get_json() or {}
    command = (data.get('command') or '').strip()

    if not command:
        return jsonify({'error': 'Command is required'}), 400

    result = _registry().send_command(server_id, command)
    status_code = 200 if result.get('success') else 400
    return jsonify(result), status_code
