"""Tests for the NetherNet registration watchdog.

Geyser gives up permanently on a rejected NXS registration (playit answers 429
when it is busy). The watchdog is what turns that dead end into a retry, so the
tests pin the parts that keep it from being harmful: only the fatal line
triggers a restart, players online are never kicked, the retry budget is
finite, and a successful registration clears the slate.
"""
from __future__ import annotations

import pytest

from backend.bedrock import watchdog

SERVER = {
    "id": "srv_1",
    "bedrockCrossplay": True,
    "status": "running",
    "loader": "paper",
}

FATAL = (
    "[11:53:29] [nethernet-provider/WARN]: [Geyser-Spigot] Could not register "
    "with the external signaling service\n"
)
READY = (
    "[11:53:20] [nethernet-provider/INFO]: [Geyser-Spigot] NXS: IPv4 is "
    "available for player connections.\n"
)


class _FakeLock:
    def __init__(self) -> None:
        self.released = False

    def release(self) -> None:
        self.released = True


class _FakeRegistry:
    def __init__(self) -> None:
        self.restarts: list[str] = []
        self.lock = _FakeLock()

    def restart_server(self, server):
        self.restarts.append(str(server["id"]))
        return {"start": {"status": "running"}}


@pytest.fixture
def env(monkeypatch, tmp_path):
    """Wire the module seams to a temp log and a fake registry."""
    log = tmp_path / "latest.log"
    log.write_text("[11:52:00] [Server thread/INFO]: Done (12.0s)!\n", encoding="utf-8")

    registry = _FakeRegistry()
    state = {"status": "running", "players": {"online": 0}}
    servers = [dict(SERVER)]

    monkeypatch.setattr(watchdog, "_registry", lambda: registry)
    monkeypatch.setattr(watchdog, "_log_path", lambda server: log)
    monkeypatch.setattr(watchdog, "_server_state", lambda sid: dict(state))
    monkeypatch.setattr(watchdog, "try_acquire", lambda sid: registry.lock)
    monkeypatch.setattr(watchdog.storage, "get_all_servers", lambda: [dict(s) for s in servers])
    monkeypatch.setattr(
        watchdog.storage, "get_server",
        lambda sid: next((dict(s) for s in servers if s["id"] == sid), None),
    )
    monkeypatch.setattr(watchdog.storage, "update_server_status", lambda sid, status: None)
    # Run the restart inline instead of on a thread so the assertions are not
    # racy. Mirrors the real scheduling bookkeeping in _restart_async.
    def _inline_restart(sid, srv, track):
        with watchdog._lock:
            track.restarting = True
            track.next_attempt_at = 0.0
        watchdog._restart(sid, srv, track)

    monkeypatch.setattr(watchdog, "_restart_async", _inline_restart)
    watchdog.reset()

    return {
        "log": log,
        "registry": registry,
        "state": state,
        "servers": servers,
    }


def _append(log, text: str) -> None:
    with log.open("a", encoding="utf-8") as handle:
        handle.write(text)


def test_panel_boot_acts_on_a_failure_already_in_the_run(env):
    """latest.log is per run, so a fatal line there means NetherNet is dead now."""
    _append(env["log"], FATAL)

    watchdog.tick(now=100.0)

    assert env["registry"].restarts == []  # delay still pending
    snap = watchdog.snapshot("srv_1")
    assert snap["state"] == "retrying"
    assert snap["attempts"] == 1


def test_fatal_line_schedules_a_restart_after_the_delay(env):
    log = env["log"]
    watchdog.tick(now=100.0)  # baseline at end of file

    _append(log, FATAL)
    watchdog.tick(now=110.0)
    snap = watchdog.snapshot("srv_1")
    assert snap["state"] == "retrying"
    assert snap["attempts"] == 1
    assert "rate limited" in snap["message"] or "could not register" in snap["message"]
    assert env["registry"].restarts == []  # delay not elapsed yet

    watchdog.tick(now=110.0 + watchdog.RETRY_DELAYS[0])
    assert env["registry"].restarts == ["srv_1"]


def test_transient_update_429_does_not_restart(env):
    """Only the fatal give-up line is actionable; update warnings recover."""
    watchdog.tick(now=100.0)
    _append(
        env["log"],
        "[11:53:39] [nethernet-provider/WARN]: [Geyser-Spigot] NXS: Cannot update "
        "the signaling service: Provider request failed: 429 rate_limited. "
        "Retrying automatically.\n",
    )

    watchdog.tick(now=110.0)
    watchdog.tick(now=200.0)

    assert env["registry"].restarts == []
    assert watchdog.snapshot("srv_1")["attempts"] == 0


def test_players_online_prevent_the_restart(env):
    watchdog.tick(now=100.0)
    env["state"]["players"] = {"online": 2}
    _append(env["log"], FATAL)

    watchdog.tick(now=110.0)
    watchdog.tick(now=110.0 + watchdog.RETRY_DELAYS[0])

    assert env["registry"].restarts == []
    snap = watchdog.snapshot("srv_1")
    assert snap["state"] == "unavailable"
    assert "2 player(s)" in snap["message"]


def test_ready_line_clears_attempts(env):
    watchdog.tick(now=100.0)
    _append(env["log"], FATAL)
    watchdog.tick(now=110.0)
    assert watchdog.snapshot("srv_1")["attempts"] == 1

    _append(env["log"], READY)
    watchdog.tick(now=120.0)

    snap = watchdog.snapshot("srv_1")
    assert snap["state"] == "ok"
    assert snap["attempts"] == 0


def test_retry_budget_is_finite_and_cools_down(env):
    log = env["log"]
    watchdog.tick(now=100.0)

    now = 200.0
    for delay in watchdog.RETRY_DELAYS:
        _append(log, FATAL)
        watchdog.tick(now=now)
        now += delay
        watchdog.tick(now=now)  # executes the scheduled restart
        # A new run truncates latest.log; simulate it so the next fatal line is
        # read as fresh content rather than ignored as already-seen bytes.
        log.write_text("", encoding="utf-8")
        watchdog.tick(now=now + 1.0)

    assert env["registry"].restarts == ["srv_1"] * len(watchdog.RETRY_DELAYS)

    _append(log, FATAL)
    watchdog.tick(now=now + 5.0)

    snap = watchdog.snapshot("srv_1")
    assert snap["state"] == "unavailable"
    assert snap["attempts"] == len(watchdog.RETRY_DELAYS)
    assert "RakNet" in snap["message"]
    # Giving up is terminal for this run: no endless restart loop.
    watchdog.tick(now=now + watchdog.COOLDOWN_SECONDS + 5.0)
    assert env["registry"].restarts == ["srv_1"] * len(watchdog.RETRY_DELAYS)


def test_manual_restart_rearms_the_retry_budget(env):
    log = env["log"]
    watchdog.tick(now=100.0)
    for delay in watchdog.RETRY_DELAYS:
        _append(log, FATAL)
        watchdog.tick(now=200.0)
        watchdog.tick(now=200.0 + delay)
        log.write_text("", encoding="utf-8")
        watchdog.tick(now=201.0 + delay)

    _append(log, FATAL)
    watchdog.tick(now=1200.0)
    assert watchdog.snapshot("srv_1")["state"] == "unavailable"

    # The user restarts the server themselves: the new run starts with a clean
    # budget, so a later failure is retried again.
    log.write_text("", encoding="utf-8")
    watchdog.tick(now=5000.0)
    _append(log, FATAL)
    watchdog.tick(now=5010.0)

    snap = watchdog.snapshot("srv_1")
    assert snap["state"] == "retrying"
    assert snap["attempts"] == 1


def test_server_without_crossplay_is_ignored(env):
    env["servers"][0]["bedrockCrossplay"] = False
    watchdog.tick(now=100.0)
    _append(env["log"], FATAL)

    watchdog.tick(now=110.0)
    watchdog.tick(now=400.0)

    assert env["registry"].restarts == []
    assert watchdog.snapshot("srv_1")["state"] == "unknown"


def test_stopped_server_is_not_restarted(env):
    watchdog.tick(now=100.0)
    env["state"]["status"] = "stopped"
    _append(env["log"], FATAL)

    watchdog.tick(now=110.0)
    watchdog.tick(now=400.0)

    assert env["registry"].restarts == []
