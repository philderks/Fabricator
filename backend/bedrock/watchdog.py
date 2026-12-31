"""Self-healing for playit's NetherNet signaling registration.

Geyser registers with playit's NXS signaling service once at startup. playit
rate limits that endpoint aggressively (HTTP 429), and Geyser's client does not
recover from a rejected registration: it logs
``Could not register with the external signaling service``, throws
``IllegalStateException: Already started`` internally and never tries again.
NetherNet therefore stays unreachable for the rest of the run, while RakNet
(plain UDP) keeps working.

A restart is the only reliable retry: the whole provider client is rebuilt.
This module tails each crossplay server's ``latest.log``, recognises that fatal
line and restarts the server a bounded number of times with a pause between
attempts so a transient rate limit heals itself. It is deliberately
conservative:

* only the *fatal* line triggers a restart — the transient
  ``Cannot update the signaling service`` warnings recover on their own
* a server with players online is never restarted (that would kick them)
* after the retry budget is spent it waits a long cooldown instead of looping
* ``FABRICATOR_BEDROCK_WATCHDOG=0`` disables the whole thing

State is in memory and mirrors into the snapshot served to the UI.
"""
from __future__ import annotations

import logging
import os
import threading
import time
from pathlib import Path
from typing import Optional

from backend.managed import is_managed
from backend.server import storage
from backend.server.locks import try_acquire
from backend.server.registry import get_server_process_registry
from backend.utils import platform as platform_utils

logger = logging.getLogger(__name__)

STATE_FLAG = "bedrockCrossplay"  # mirrors service.STATE_FLAG

# The one Geyser line that means "NetherNet is dead until the server restarts".
FATAL_MARKER = "Could not register with the external signaling service"
# Logged right after a successful registration, before any client connects.
READY_MARKER = "NXS: IPv4 is available for player connections"
RATE_LIMIT_MARKER = "429 rate_limited"

TICK_SECONDS = 10.0
# Pause before each automatic restart. Registration is cheap to retry but a
# restart kicks RakNet players, so the first retry waits a full minute.
RETRY_DELAYS = (90.0, 240.0)
# A server with players online is not restarted; re-check after this long.
COOLDOWN_SECONDS = 900.0
# latest.log is recreated on every start, so everything in it belongs to the
# current run. When the panel starts while a server is already running we scan
# the tail instead of the whole file.
BASELINE_BYTES = 256 * 1024
READ_CHUNK_BYTES = 512 * 1024

_DISABLED_ENV = "FABRICATOR_BEDROCK_WATCHDOG"


class _Track:
    """Per-server tail position and retry bookkeeping."""

    __slots__ = (
        "offset",
        "state",
        "message",
        "attempts",
        "next_attempt_at",
        "restarting",
        "expect_new_run",
    )

    def __init__(self) -> None:
        self.offset: Optional[int] = None
        self.state = "pending"
        self.message = ""
        self.attempts = 0
        self.next_attempt_at = 0.0
        self.restarting = False
        # True while we are the ones restarting; a log that restarts without
        # this flag came from the user, which re-arms the retry budget.
        self.expect_new_run = False


_tracks: dict[str, _Track] = {}
_lock = threading.Lock()
_thread: Optional[threading.Thread] = None
_stop = threading.Event()


# --------------------------------------------------------------------------- #
# Small seams (monkeypatched in tests)
# --------------------------------------------------------------------------- #

def _registry():
    return get_server_process_registry()


def _log_path(server: dict) -> Path:
    return _registry().resolve_install_path(server) / "logs" / "latest.log"


def _server_state(server_id: str) -> dict:
    try:
        return _registry().get_status(server_id)
    except Exception:  # pragma: no cover - defensive
        return {}


# --------------------------------------------------------------------------- #
# Public API
# --------------------------------------------------------------------------- #

def start() -> None:
    """Start the watcher thread once. Safe to call repeatedly."""
    global _thread
    if os.environ.get(_DISABLED_ENV) == "0":
        logger.info("bedrock: NetherNet watchdog disabled by %s", _DISABLED_ENV)
        return
    if is_managed() or not platform_utils.is_linux():
        return
    with _lock:
        if _thread is not None and _thread.is_alive():
            return
        _stop.clear()
        _thread = threading.Thread(
            target=_loop, name="bedrock-nether-watchdog", daemon=True
        )
        _thread.start()


def stop() -> None:
    """Stop the watcher thread (used by tests)."""
    _stop.set()
    thread = _thread
    if thread is not None:
        thread.join(timeout=2.0)


def snapshot(server_id: str) -> dict:
    """Current NetherNet health for one server, as served to the UI."""
    with _lock:
        track = _tracks.get(str(server_id))
        if track is None:
            return {"state": "unknown", "message": "", "attempts": 0}
        return {
            "state": track.state,
            "message": track.message,
            "attempts": track.attempts,
        }


def reset() -> None:
    """Drop all tracking state (tests and explicit re-arming)."""
    with _lock:
        _tracks.clear()


# --------------------------------------------------------------------------- #
# Watcher loop
# --------------------------------------------------------------------------- #

def _loop() -> None:
    while not _stop.wait(TICK_SECONDS):
        try:
            tick()
        except Exception:  # pragma: no cover - the watcher must never die
            logger.exception("bedrock: NetherNet watchdog tick failed")


def tick(now: Optional[float] = None) -> None:
    """One pass over all crossplay servers. Exposed for tests."""
    now = time.monotonic() if now is None else now
    try:
        servers = storage.get_all_servers()
    except Exception as exc:  # pragma: no cover - defensive
        logger.debug("bedrock: watchdog could not read servers: %s", exc)
        return

    seen: set[str] = set()
    for server in servers:
        sid = str(server.get("id") or "")
        if not sid:
            continue
        if not server.get(STATE_FLAG):
            continue
        seen.add(sid)
        try:
            _poll(sid, server, now)
        except Exception:  # pragma: no cover - one bad server must not stop others
            logger.exception("bedrock: watchdog failed for %s", sid)

    with _lock:
        for sid in list(_tracks):
            if sid not in seen:
                _tracks.pop(sid, None)


def _poll(server_id: str, server: dict, now: float) -> None:
    status = _server_state(server_id)
    if status.get("status") != "running":
        return

    with _lock:
        track = _tracks.setdefault(server_id, _Track())

    if track.restarting:
        return  # the restart thread owns this track until it finishes

    chunk = _read_new(track, _log_path(server))
    if chunk:
        if FATAL_MARKER in chunk:
            _on_fatal(track, chunk, now)
        elif READY_MARKER in chunk:
            _on_ready(track)

    if not track.next_attempt_at or track.restarting:
        return
    if now < track.next_attempt_at:
        return
    _restart_async(server_id, server, track)


def _read_new(track: _Track, path: Path) -> str:
    """Return log bytes appended since the last call (decoded, best effort)."""
    try:
        size = path.stat().st_size
    except OSError:
        track.offset = None
        return ""

    if track.offset is None:
        # First sight: only look at the tail, so a panel boot does not replay
        # the whole run. latest.log is per run, so this cannot cross runs.
        track.offset = max(0, size - BASELINE_BYTES)
    elif size < track.offset:
        # Truncated/recreated => a new run started under us. Our own restarts
        # keep the budget; a restart we did not trigger (the user's) resets it.
        track.offset = 0
        if not track.expect_new_run:
            track.attempts = 0
            track.next_attempt_at = 0.0
            track.state = "pending"
        track.expect_new_run = False

    if size <= track.offset:
        return ""

    start = track.offset
    try:
        with path.open("rb") as handle:
            handle.seek(start)
            chunk = handle.read(min(size - start, READ_CHUNK_BYTES))
    except OSError:
        track.offset = None
        return ""

    track.offset = start + len(chunk)
    return chunk.decode("utf-8", "replace")


def _on_ready(track: _Track) -> None:
    if track.state != "ok":
        logger.info("bedrock: NetherNet signaling registration is healthy again")
    track.state = "ok"
    track.message = ""
    track.attempts = 0
    track.next_attempt_at = 0.0


def _on_fatal(track: _Track, chunk: str, now: float) -> None:
    if track.state in ("retrying", "unavailable") and track.next_attempt_at:
        return  # already scheduled / waiting out the cooldown
    reason = (
        "playit.gg rate limited the NetherNet registration."
        if RATE_LIMIT_MARKER in chunk
        else "Geyser could not register with playit.gg's signaling service."
    )
    if track.attempts >= len(RETRY_DELAYS):
        track.state = "unavailable"
        track.message = (
            f"{reason} NetherNet stays offline until the server is restarted; "
            "the RakNet address keeps working."
        )
        track.next_attempt_at = 0.0
        logger.warning("bedrock: NetherNet registration failed repeatedly, giving up")
        return

    delay = RETRY_DELAYS[track.attempts]
    track.attempts += 1
    track.state = "retrying"
    track.message = (
        f"{reason} Restarting the server to retry "
        f"(attempt {track.attempts} of {len(RETRY_DELAYS)})."
    )
    track.next_attempt_at = now + delay
    logger.warning(
        "bedrock: NetherNet registration failed, restart in %.0fs (attempt %d)",
        delay,
        track.attempts,
    )


def _restart_async(server_id: str, server: dict, track: _Track) -> None:
    with _lock:
        if track.restarting:
            return
        track.restarting = True
        track.next_attempt_at = 0.0
    threading.Thread(
        target=_restart,
        args=(server_id, server, track),
        name=f"bedrock-nether-retry-{server_id}",
        daemon=True,
    ).start()


def _restart(server_id: str, server: dict, track: _Track) -> None:
    lock = try_acquire(server_id)
    if lock is None:
        # A user operation (start/stop/install) owns the server; try next tick.
        with _lock:
            track.restarting = False
            track.next_attempt_at = time.monotonic() + 30.0
        return
    try:
        current = storage.get_server(server_id) or server
        if not current.get(STATE_FLAG):
            with _lock:
                track.state = "unknown"
                track.message = ""
                track.next_attempt_at = 0.0
            return

        status = _server_state(server_id)
        if status.get("status") != "running":
            return
        online = int((status.get("players") or {}).get("online") or 0)
        if online > 0:
            # Never kick players just to retry a transport they are not using.
            with _lock:
                track.state = "unavailable"
                track.message = (
                    "NetherNet is offline because the signaling registration "
                    f"was rejected. {online} player(s) are online, so the "
                    "server will not be restarted automatically."
                )
                track.next_attempt_at = time.monotonic() + COOLDOWN_SECONDS
                track.attempts = 0
            logger.info(
                "bedrock: skipping NetherNet retry for %s, %d player(s) online",
                server_id,
                online,
            )
            return

        logger.warning(
            "bedrock: restarting %s to retry NetherNet registration", server_id
        )
        with _lock:
            track.expect_new_run = True
        result = _registry().restart_server(current)
        start_status = result.get("start", {}).get("status")
        if start_status:
            try:
                storage.update_server_status(server_id, start_status)
            except Exception:  # pragma: no cover - defensive
                pass
        with _lock:
            track.state = "pending"
    except Exception as exc:  # pragma: no cover - defensive
        logger.warning("bedrock: automatic NetherNet retry failed for %s: %s", server_id, exc)
        with _lock:
            track.state = "unavailable"
            track.message = (
                "NetherNet is offline and the automatic restart failed. "
                "Restart the server manually to retry."
            )
            track.next_attempt_at = time.monotonic() + COOLDOWN_SECONDS
    finally:
        with _lock:
            track.restarting = False
        lock.release()
