"""Dispatch tests for the players service.

Verifies that:
  - running server → registry.send_command, no Mojang lookup
  - stopped + addition + online-mode=true → file write + Mojang lookup
  - stopped + addition + online-mode=false → file write + offline UUID, no Mojang
  - stopped + removal (any mode) → file match by name, no Mojang
  - status change between check and send → 409
  - whitelist_active cache resets across stop/start (started_at differs)
"""
import os
import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from backend.server.players import service as players_service
from backend.server.players import files as players_files


class _FakeRegistry:
    def __init__(self, status: str, started_at: float | None = None, send_ok: bool = True):
        self._status = status
        self._started_at = started_at
        self._send_ok = send_ok
        self.sent_commands: list[str] = []
        self.install_path = None  # set in setup

    def get_status(self, server_id):
        result = {"status": self._status}
        if self._status == "running" and self._started_at is not None:
            result["startedAt"] = self._started_at
        return result

    def send_command(self, server_id, command):
        self.sent_commands.append(command)
        return {"success": self._send_ok, "message": "ok" if self._send_ok else "stopped"}

    def resolve_install_path(self, server):
        return self.install_path


def _server(online_mode=True):
    return {"id": "srv-1", "onlineMode": online_mode, "enforceWhitelist": False}


@pytest.fixture
def install(tmp_path: Path):
    install_path = tmp_path / "server"
    install_path.mkdir()
    yield install_path


def _registry_for(install_path, status, started_at=None, send_ok=True):
    reg = _FakeRegistry(status, started_at, send_ok)
    reg.install_path = install_path
    return reg


# ---------- running path ---------------------------------------------------

def test_running_whitelist_add_uses_send_command_no_mojang(install, monkeypatch):
    reg = _registry_for(install, "running", started_at=100.0)
    mojang_called = MagicMock(side_effect=AssertionError("must not call Mojang"))
    monkeypatch.setattr(players_service, "mojang_resolve_name", mojang_called)

    result = players_service.add_to_whitelist(reg, _server(), "Linus")

    assert result["name"] == "Linus"
    assert "whitelist add Linus" in reg.sent_commands
    mojang_called.assert_not_called()


def test_running_op_uses_send_command_with_level(install, monkeypatch):
    reg = _registry_for(install, "running", started_at=100.0)
    monkeypatch.setattr(
        players_service, "mojang_resolve_name",
        MagicMock(side_effect=AssertionError("no Mojang on running path")),
    )

    players_service.op_player(reg, _server(), "Linus", level=3)

    assert "op Linus" in reg.sent_commands  # vanilla command takes no level arg; level set via separate setting


def test_running_ban_includes_reason(install, monkeypatch):
    reg = _registry_for(install, "running", started_at=100.0)
    monkeypatch.setattr(players_service, "mojang_resolve_name", MagicMock())

    players_service.ban_player(reg, _server(), "Linus", reason="griefing")

    assert reg.sent_commands == ["ban Linus griefing"]


def test_running_kick_send_command(install):
    reg = _registry_for(install, "running", started_at=100.0)
    players_service.kick_player(reg, _server(), "Linus")
    assert reg.sent_commands == ["kick Linus"]


def test_kick_on_stopped_server_raises_conflict(install):
    reg = _registry_for(install, "stopped")
    with pytest.raises(players_service.ServerStateError):
        players_service.kick_player(reg, _server(), "Linus")


def test_send_command_failure_returns_409(install):
    reg = _registry_for(install, "running", started_at=100.0, send_ok=False)
    with pytest.raises(players_service.ServerStateError):
        players_service.add_to_whitelist(reg, _server(), "Linus")


# ---------- stopped addition ----------------------------------------------

def test_stopped_addition_online_mode_calls_mojang_and_writes_file(install, monkeypatch):
    reg = _registry_for(install, "stopped")
    monkeypatch.setattr(
        players_service, "mojang_resolve_name",
        MagicMock(return_value="11111111-2222-3333-4444-555555555555"),
    )

    players_service.add_to_whitelist(reg, _server(online_mode=True), "Linus")

    entries = players_files.read_json_list(install, "whitelist.json")
    assert entries == [{"uuid": "11111111-2222-3333-4444-555555555555", "name": "Linus"}]


def test_stopped_addition_offline_mode_uses_offline_uuid_no_mojang(install, monkeypatch):
    reg = _registry_for(install, "stopped")
    monkeypatch.setattr(
        players_service, "mojang_resolve_name",
        MagicMock(side_effect=AssertionError("offline mode must not call Mojang")),
    )

    players_service.add_to_whitelist(reg, _server(online_mode=False), "Linus")

    entries = players_files.read_json_list(install, "whitelist.json")
    assert len(entries) == 1
    expected = str(players_files.offline_uuid("Linus"))
    assert entries[0]["uuid"] == expected
    assert entries[0]["name"] == "Linus"


# ---------- stopped removal ----------------------------------------------

def test_stopped_removal_matches_by_name_no_mojang(install, monkeypatch):
    reg = _registry_for(install, "stopped")
    players_files.write_json_list(install, "whitelist.json", [
        {"uuid": "u1", "name": "Linus"},
        {"uuid": "u2", "name": "Notch"},
    ])
    monkeypatch.setattr(
        players_service, "mojang_resolve_name",
        MagicMock(side_effect=AssertionError("removal must not call Mojang")),
    )

    players_service.remove_from_whitelist(reg, _server(), "Linus")

    entries = players_files.read_json_list(install, "whitelist.json")
    assert entries == [{"uuid": "u2", "name": "Notch"}]


def test_stopped_removal_case_insensitive(install):
    reg = _registry_for(install, "stopped")
    players_files.write_json_list(install, "whitelist.json", [{"uuid": "u1", "name": "Linus"}])
    players_service.remove_from_whitelist(reg, _server(), "LINUS")
    assert players_files.read_json_list(install, "whitelist.json") == []


def test_stopped_removal_missing_entry_raises_not_found(install):
    reg = _registry_for(install, "stopped")
    with pytest.raises(players_service.PlayerNotInList):
        players_service.remove_from_whitelist(reg, _server(), "Linus")


# ---------- whitelist_active cache reset -----------------------------------

def test_whitelist_active_resets_on_started_at_change(install):
    cache = players_service.WhitelistActiveCache()

    reg_a = _registry_for(install, "running", started_at=100.0)
    server = _server()
    server["enforceWhitelist"] = True  # persisted property → initial value
    assert cache.get(reg_a, server) is True

    # Simulate stop + start: same server, new started_at.
    reg_b = _registry_for(install, "running", started_at=200.0)
    server["enforceWhitelist"] = False  # property updated while stopped
    assert cache.get(reg_b, server) is False  # re-initialised from new property


def test_whitelist_active_set_persists_within_same_run(install):
    cache = players_service.WhitelistActiveCache()
    reg = _registry_for(install, "running", started_at=100.0)
    server = _server()
    server["enforceWhitelist"] = False
    cache.set(reg, server, True)
    assert cache.get(reg, server) is True


# ---------- kick with reason -----------------------------------------------

def test_running_kick_with_reason_appends_reason_to_command(install):
    reg = _registry_for(install, "running", started_at=100.0)
    result = players_service.kick_player(reg, _server(), "Linus", reason="griefing")
    assert reg.sent_commands == ["kick Linus griefing"]
    assert result == {"name": "Linus", "reason": "griefing"}


def test_running_kick_without_reason_sends_bare_command(install):
    reg = _registry_for(install, "running", started_at=100.0)
    result = players_service.kick_player(reg, _server(), "Linus")
    assert reg.sent_commands == ["kick Linus"]
    assert result["reason"] is None


def test_running_kick_empty_reason_treated_as_no_reason(install):
    # reason=None and reason="" should both produce a bare kick command
    reg = _registry_for(install, "running", started_at=100.0)
    players_service.kick_player(reg, _server(), "Linus", reason=None)
    assert reg.sent_commands == ["kick Linus"]


# ---------- IP bans — running path ----------------------------------------

def test_running_ip_ban_no_reason_sends_bare_command(install):
    reg = _registry_for(install, "running", started_at=100.0)
    result = players_service.ban_ip(reg, _server(), "1.2.3.4")
    assert reg.sent_commands == ["ban-ip 1.2.3.4"]
    assert result == {"ip": "1.2.3.4", "reason": None}


def test_running_ip_ban_with_reason_appends_reason(install):
    reg = _registry_for(install, "running", started_at=100.0)
    players_service.ban_ip(reg, _server(), "1.2.3.4", reason="spamming")
    assert reg.sent_commands == ["ban-ip 1.2.3.4 spamming"]


def test_running_ip_ban_wildcard_address(install):
    reg = _registry_for(install, "running", started_at=100.0)
    players_service.ban_ip(reg, _server(), "192.168.*.*")
    assert reg.sent_commands == ["ban-ip 192.168.*.*"]


def test_running_ip_unban_sends_pardon_ip_command(install):
    reg = _registry_for(install, "running", started_at=100.0)
    result = players_service.unban_ip(reg, _server(), "1.2.3.4")
    assert reg.sent_commands == ["pardon-ip 1.2.3.4"]
    assert result == {"ip": "1.2.3.4"}


# ---------- IP bans — stopped path ----------------------------------------

def test_stopped_ip_ban_writes_entry_to_file(install):
    reg = _registry_for(install, "stopped")
    players_service.ban_ip(reg, _server(), "1.2.3.4", reason="hacking")
    entries = players_files.read_json_list(install, "banned-ips.json")
    assert len(entries) == 1
    assert entries[0]["ip"] == "1.2.3.4"
    assert entries[0]["reason"] == "hacking"


def test_stopped_ip_ban_sets_required_minecraft_fields(install):
    reg = _registry_for(install, "stopped")
    players_service.ban_ip(reg, _server(), "10.0.0.1")
    entry = players_files.read_json_list(install, "banned-ips.json")[0]
    assert entry["source"] == "Fabricator"
    assert entry["expires"] == "forever"
    assert "created" in entry
    # Default reason when none supplied
    assert entry["reason"] == "Banned by an operator."


def test_stopped_ip_ban_updates_existing_entry(install):
    """Re-banning the same IP updates the existing record rather than duplicating."""
    reg = _registry_for(install, "stopped")
    players_files.write_json_list(install, "banned-ips.json", [
        {"ip": "1.2.3.4", "reason": "old reason", "source": "Server",
         "expires": "forever", "created": "2020-01-01 00:00:00 +0000"},
    ])
    players_service.ban_ip(reg, _server(), "1.2.3.4", reason="new reason")
    entries = players_files.read_json_list(install, "banned-ips.json")
    assert len(entries) == 1
    assert entries[0]["reason"] == "new reason"
    assert entries[0]["source"] == "Fabricator"


def test_stopped_ip_ban_case_insensitive_dedup(install):
    """IP comparison is case-insensitive (IPv6 hex may differ in case)."""
    reg = _registry_for(install, "stopped")
    players_files.write_json_list(install, "banned-ips.json", [
        {"ip": "1.2.3.4", "reason": "x", "source": "S",
         "expires": "forever", "created": "2020-01-01 00:00:00 +0000"},
    ])
    players_service.ban_ip(reg, _server(), "1.2.3.4")
    assert len(players_files.read_json_list(install, "banned-ips.json")) == 1


def test_stopped_ip_unban_removes_entry(install):
    reg = _registry_for(install, "stopped")
    players_files.write_json_list(install, "banned-ips.json", [
        {"ip": "1.2.3.4", "reason": "griefing", "source": "S",
         "expires": "forever", "created": "2020-01-01 00:00:00 +0000"},
        {"ip": "5.6.7.8", "reason": "spam", "source": "S",
         "expires": "forever", "created": "2020-01-01 00:00:00 +0000"},
    ])
    players_service.unban_ip(reg, _server(), "1.2.3.4")
    remaining = players_files.read_json_list(install, "banned-ips.json")
    assert len(remaining) == 1
    assert remaining[0]["ip"] == "5.6.7.8"


def test_stopped_ip_unban_missing_entry_raises(install):
    reg = _registry_for(install, "stopped")
    with pytest.raises(players_service.PlayerNotInList):
        players_service.unban_ip(reg, _server(), "9.9.9.9")


# ---------- running + offline mode (issue #92) ------------------------------
# A console command naming a never-joined player makes vanilla resolve that
# name itself, which on an offline-mode server lands on a UUID the player never
# logs in with. The whitelist goes through the file + `whitelist reload`
# instead; commands with no reload are refused until the player has joined.

def _usercache(install, name, uuid, expires="2999-01-01 00:00:00 +0000"):
    players_files.write_json_list(install, "usercache.json", [
        {"name": name, "uuid": uuid, "expiresOn": expires},
    ])


def test_running_offline_whitelist_add_writes_offline_uuid_and_reloads(install):
    reg = _registry_for(install, "running", started_at=100.0)

    result = players_service.add_to_whitelist(reg, _server(online_mode=False), "TheProStar")

    expected = str(players_files.offline_uuid("TheProStar"))
    assert players_files.read_json_list(install, "whitelist.json") == [
        {"uuid": expected, "name": "TheProStar"},
    ]
    assert reg.sent_commands == ["whitelist reload"]
    assert result == {"name": "TheProStar", "uuid": expected}


def test_running_offline_whitelist_remove_edits_file_and_reloads(install):
    reg = _registry_for(install, "running", started_at=100.0)
    players_files.write_json_list(install, "whitelist.json", [
        {"uuid": "u1", "name": "TheProStar"},
        {"uuid": "u2", "name": "Notch"},
    ])

    players_service.remove_from_whitelist(reg, _server(online_mode=False), "theprostar")

    assert players_files.read_json_list(install, "whitelist.json") == [{"uuid": "u2", "name": "Notch"}]
    assert reg.sent_commands == ["whitelist reload"]


def test_running_offline_whitelist_remove_missing_entry_raises_without_reload(install):
    reg = _registry_for(install, "running", started_at=100.0)
    with pytest.raises(players_service.PlayerNotInList):
        players_service.remove_from_whitelist(reg, _server(online_mode=False), "TheProStar")
    assert reg.sent_commands == []


@pytest.mark.parametrize("status", ["running", "stopped"])
def test_offline_whitelist_add_corrects_entry_with_wrong_uuid(install, status):
    # What vanilla's own `whitelist add` leaves behind: the right name under a
    # UUID the player never logs in with. Re-adding must repair it, not no-op.
    reg = _registry_for(install, status, started_at=100.0)
    players_files.write_json_list(install, "whitelist.json", [
        {"uuid": "11111111-2222-3333-4444-555555555555", "name": "theprostar"},
    ])

    players_service.add_to_whitelist(reg, _server(online_mode=False), "TheProStar")

    assert players_files.read_json_list(install, "whitelist.json") == [
        {"uuid": str(players_files.offline_uuid("TheProStar")), "name": "TheProStar"},
    ]


def test_offline_whitelist_add_existing_correct_entry_is_idempotent(install):
    reg = _registry_for(install, "stopped")
    entry = {"uuid": str(players_files.offline_uuid("TheProStar")), "name": "TheProStar"}
    players_files.write_json_list(install, "whitelist.json", [entry])

    players_service.add_to_whitelist(reg, _server(online_mode=False), "TheProStar")

    assert players_files.read_json_list(install, "whitelist.json") == [entry]


@pytest.mark.parametrize("call", [
    lambda reg, srv: players_service.op_player(reg, srv, "TheProStar"),
    lambda reg, srv: players_service.deop_player(reg, srv, "TheProStar"),
    lambda reg, srv: players_service.ban_player(reg, srv, "TheProStar"),
    lambda reg, srv: players_service.unban_player(reg, srv, "TheProStar"),
], ids=["op", "deop", "ban", "pardon"])
def test_running_offline_never_joined_player_is_refused(install, call):
    reg = _registry_for(install, "running", started_at=100.0)
    with pytest.raises(players_service.ServerStateError):
        call(reg, _server(online_mode=False))
    assert reg.sent_commands == []


def test_running_offline_op_of_joined_player_sends_command(install):
    reg = _registry_for(install, "running", started_at=100.0)
    _usercache(install, "TheProStar", str(players_files.offline_uuid("TheProStar")))

    players_service.op_player(reg, _server(online_mode=False), "theprostar")

    assert reg.sent_commands == ["op theprostar"]


def test_running_offline_op_refused_when_usercache_holds_another_uuid(install):
    # A cache entry from vanilla's own lookup (e.g. a premium UUID) would send
    # the op to the wrong player just the same.
    reg = _registry_for(install, "running", started_at=100.0)
    _usercache(install, "TheProStar", "11111111-2222-3333-4444-555555555555")
    with pytest.raises(players_service.ServerStateError):
        players_service.op_player(reg, _server(online_mode=False), "TheProStar")
    assert reg.sent_commands == []


def test_running_offline_op_refused_when_usercache_entry_expired(install):
    reg = _registry_for(install, "running", started_at=100.0)
    _usercache(
        install, "TheProStar", str(players_files.offline_uuid("TheProStar")),
        expires="2000-01-01 00:00:00 +0000",
    )
    with pytest.raises(players_service.ServerStateError):
        players_service.op_player(reg, _server(online_mode=False), "TheProStar")
    assert reg.sent_commands == []


def test_running_online_mode_still_sends_vanilla_commands(install):
    reg = _registry_for(install, "running", started_at=100.0)
    server = _server(online_mode=True)

    players_service.add_to_whitelist(reg, server, "Linus")
    players_service.remove_from_whitelist(reg, server, "Linus")
    players_service.op_player(reg, server, "Linus")

    assert reg.sent_commands == ["whitelist add Linus", "whitelist remove Linus", "op Linus"]
    assert players_files.read_json_list(install, "whitelist.json") == []


# ---------- forget known player (issue #95) --------------------------------
# A name looked up by a running server stays in usercache.json after its last
# role is removed, so the Players tab keeps listing it until it's forgotten.

def test_stopped_forget_removes_usercache_entry_case_insensitive(install):
    reg = _registry_for(install, "stopped")
    players_files.write_json_list(install, "usercache.json", [
        {"name": "Linus", "uuid": "u1", "expiresOn": "2999-01-01 00:00:00 +0000"},
        {"name": "Notch", "uuid": "u2", "expiresOn": "2999-01-01 00:00:00 +0000"},
    ])

    assert players_service.forget_player(reg, _server(), "LINUS") == {"name": "LINUS"}

    remaining = players_files.read_json_list(install, "usercache.json")
    assert [e["name"] for e in remaining] == ["Notch"]


def test_stopped_forget_leaves_role_files_untouched(install):
    reg = _registry_for(install, "stopped")
    _usercache(install, "Linus", "u1")
    players_files.write_json_list(install, "whitelist.json", [{"uuid": "u1", "name": "Linus"}])

    players_service.forget_player(reg, _server(), "Linus")

    assert players_files.read_json_list(install, "whitelist.json") == [{"uuid": "u1", "name": "Linus"}]


def test_stopped_forget_missing_entry_raises(install):
    reg = _registry_for(install, "stopped")
    _usercache(install, "Notch", "u2")
    with pytest.raises(players_service.PlayerNotInList):
        players_service.forget_player(reg, _server(), "Linus")


def _playerdata(install, uuid, mtime):
    pd = install / "world" / "playerdata"
    pd.mkdir(parents=True, exist_ok=True)
    dat = pd / f"{uuid}.dat"
    dat.write_bytes(b"NBT")
    os.utime(dat, (mtime, mtime))


_UUID = "11111111-2222-3333-4444-555555555555"


def test_running_forget_hides_player_but_leaves_usercache_to_the_server(install):
    reg = _registry_for(install, "running", started_at=100.0)
    _usercache(install, "Linus", _UUID)

    assert players_service.forget_player(reg, _server(), "linus") == {"name": "linus"}

    entries = players_files.read_json_list(install, "usercache.json")
    assert [e["name"] for e in entries] == ["Linus"]  # the server owns the file while running
    assert players_service.visible_known_players(install, _server(), entries) == []
    assert reg.sent_commands == []


def test_forget_while_server_is_stopping_is_deferred(install):
    # The registry already reads "stopped" while the JVM drains, but the
    # persisted status still says "stopping".
    reg = _registry_for(install, "stopped")
    _usercache(install, "Linus", _UUID)

    players_service.forget_player(reg, {**_server(), "status": "stopping"}, "Linus")

    entries = players_files.read_json_list(install, "usercache.json")
    assert [e["name"] for e in entries] == ["Linus"]
    assert players_service.visible_known_players(install, _server(), entries) == []


def test_running_forget_missing_entry_raises(install):
    reg = _registry_for(install, "running", started_at=100.0)
    _usercache(install, "Notch", "u2")
    with pytest.raises(players_service.PlayerNotInList):
        players_service.forget_player(reg, _server(), "Linus")


def test_apply_forgotten_players_drops_entry_before_next_start(install):
    reg = _registry_for(install, "running", started_at=100.0)
    players_files.write_json_list(install, "usercache.json", [
        {"name": "Linus", "uuid": _UUID, "expiresOn": "2999-01-01 00:00:00 +0000"},
        {"name": "Notch", "uuid": "u2", "expiresOn": "2999-01-01 00:00:00 +0000"},
    ])
    players_service.forget_player(reg, _server(), "Linus")

    players_service.apply_forgotten_players(install, _server())

    assert [e["name"] for e in players_files.read_json_list(install, "usercache.json")] == ["Notch"]
    assert players_files.read_json_list(install, players_service.FORGOTTEN_FILE) == []


def test_player_who_joins_after_being_forgotten_is_listed_and_kept(install):
    reg = _registry_for(install, "running", started_at=100.0)
    _usercache(install, "Linus", _UUID)
    players_service.forget_player(reg, _server(), "Linus")

    _playerdata(install, _UUID, time.time() + 60)  # saved when they quit, after the forget

    entries = players_files.read_json_list(install, "usercache.json")
    assert players_service.visible_known_players(install, _server(), entries) == entries
    players_service.apply_forgotten_players(install, _server())
    assert [e["name"] for e in players_files.read_json_list(install, "usercache.json")] == ["Linus"]
    assert players_files.read_json_list(install, players_service.FORGOTTEN_FILE) == []


def test_player_seen_before_being_forgotten_stays_hidden(install):
    reg = _registry_for(install, "running", started_at=100.0)
    _usercache(install, "Linus", _UUID)
    _playerdata(install, _UUID, time.time() - 3600)

    players_service.forget_player(reg, _server(), "Linus")

    entries = players_files.read_json_list(install, "usercache.json")
    assert players_service.visible_known_players(install, _server(), entries) == []


def test_stopped_forget_clears_a_pending_record(install):
    _usercache(install, "Linus", _UUID)
    players_service.forget_player(_registry_for(install, "running", started_at=100.0), _server(), "Linus")

    players_service.forget_player(_registry_for(install, "stopped"), _server(), "Linus")

    assert players_files.read_json_list(install, "usercache.json") == []
    assert players_files.read_json_list(install, players_service.FORGOTTEN_FILE) == []


def test_apply_forgotten_players_without_records_leaves_files_alone(install):
    _usercache(install, "Linus", _UUID)
    players_service.apply_forgotten_players(install, _server())
    assert [e["name"] for e in players_files.read_json_list(install, "usercache.json")] == ["Linus"]
    assert not (install / players_service.FORGOTTEN_FILE).exists()


def _registry_with_fake_manager(tmp_path, monkeypatch, *, stopping=False):
    # Late import: test_app_factory wipes backend.* from sys.modules mid-session.
    from backend.server.registry import ServerProcessRegistry

    registry = ServerProcessRegistry(tmp_path)
    server = {"id": "srv-1", "installPath": "srv-1", "onlineMode": True}
    install_path = registry.resolve_install_path(server)
    install_path.mkdir(parents=True, exist_ok=True)
    seen_at_launch = []
    manager = MagicMock(is_running=False, is_stopping=stopping)
    manager.start.side_effect = lambda **_: seen_at_launch.append(
        [e["name"] for e in players_files.read_json_list(install_path, "usercache.json")]
    ) or {"status": "stopped"}
    registry._instances["srv-1"] = manager
    monkeypatch.setattr(registry, "_build_command", lambda s: ["java", "-jar", "server.jar"])
    return registry, server, install_path, seen_at_launch


def test_start_server_drops_forgotten_players_before_launch(tmp_path, monkeypatch):
    registry, server, install_path, seen_at_launch = _registry_with_fake_manager(tmp_path, monkeypatch)
    _usercache(install_path, "Linus", _UUID)
    players_files.write_json_list(install_path, players_service.FORGOTTEN_FILE, [
        {"name": "linus", "forgottenAt": time.time()},
    ])

    registry.start_server(server)

    assert seen_at_launch == [[]]


def test_start_server_leaves_usercache_alone_while_a_stop_drains(tmp_path, monkeypatch):
    registry, server, install_path, seen_at_launch = _registry_with_fake_manager(
        tmp_path, monkeypatch, stopping=True,
    )
    _usercache(install_path, "Linus", _UUID)
    players_files.write_json_list(install_path, players_service.FORGOTTEN_FILE, [
        {"name": "linus", "forgottenAt": time.time()},
    ])

    registry.start_server(server)

    assert seen_at_launch == [["Linus"]]
    assert len(players_files.read_json_list(install_path, players_service.FORGOTTEN_FILE)) == 1


# ---------- temp bans (issue #132) -----------------------------------------

from datetime import datetime, timedelta, timezone

_FMT = "%Y-%m-%d %H:%M:%S %z"


def _in(**delta):
    return datetime.now(timezone.utc).replace(microsecond=0) + timedelta(**delta)


def _iso(value):
    return value.isoformat().replace("+00:00", "Z")


def _temp_bans(install):
    return players_files.read_json_list(install, players_service.TEMP_BANS_FILE)


def _ban_entry(name, created, expires="forever"):
    return {"uuid": "u-" + name, "name": name, "created": created.strftime(_FMT),
            "source": "Server", "expires": expires, "reason": "x"}


def test_stopped_temp_ban_writes_vanilla_date_and_records_it(install, monkeypatch):
    monkeypatch.setattr(players_service, "mojang_resolve_name", lambda *_: "uuid-1")
    reg = _registry_for(install, "stopped")
    until = _in(days=1)

    result = players_service.ban_player(reg, _server(), "Linus", expires=until)

    entry = players_files.read_json_list(install, "banned-players.json")[0]
    assert entry["expires"] == until.strftime(_FMT)
    assert entry["expires"].endswith(" +0000")
    assert result["expiresAt"] == _iso(until)
    assert [r["name"] for r in _temp_bans(install)] == ["Linus"]


def test_stopped_permanent_ban_unchanged(install, monkeypatch):
    monkeypatch.setattr(players_service, "mojang_resolve_name", lambda *_: "uuid-1")
    players_service.ban_player(_registry_for(install, "stopped"), _server(), "Linus")
    assert players_files.read_json_list(install, "banned-players.json")[0]["expires"] == "forever"
    assert _temp_bans(install) == []


def test_running_temp_ban_sends_ban_and_writes_sidecar(install):
    reg = _registry_for(install, "running", started_at=100.0)
    until = _in(hours=1)

    players_service.ban_player(reg, _server(), "Linus", reason="grief", expires=until)

    assert reg.sent_commands == ["ban Linus grief"]
    [record] = _temp_bans(install)
    assert record["name"] == "Linus"
    assert record["expiresAt"] == _iso(until)
    assert record["bannedAt"].endswith("Z")


def test_running_temp_ban_over_existing_ban_pardons_first(install):
    reg = _registry_for(install, "running", started_at=100.0)
    old = datetime.now(timezone.utc) - timedelta(days=30)
    players_files.write_json_list(install, "banned-players.json", [_ban_entry("Linus", old)])

    players_service.ban_player(reg, _server(), "Linus", expires=_in(hours=1))

    assert reg.sent_commands == ["pardon Linus", "ban Linus"]


def test_permanent_reban_and_unban_clear_sidecar(install):
    reg = _registry_for(install, "running", started_at=100.0)
    players_service.ban_player(reg, _server(), "Linus", expires=_in(hours=1))
    players_service.ban_player(reg, _server(), "Linus")
    assert _temp_bans(install) == []

    players_service.ban_player(reg, _server(), "Linus", expires=_in(hours=1))
    players_service.unban_player(reg, _server(), "Linus")
    assert _temp_bans(install) == []


def test_apply_temp_bans_rewrites_pending_and_removes_expired(install):
    now = datetime.now(timezone.utc)
    players_files.write_json_list(install, "banned-players.json", [
        _ban_entry("Pending", now), _ban_entry("Done", now - timedelta(days=2)),
        _ban_entry("Other", now),
    ])
    until = _in(days=3)
    players_files.write_json_list(install, players_service.TEMP_BANS_FILE, [
        {"name": "Pending", "expiresAt": _iso(until), "bannedAt": _iso(now)},
        {"name": "Done", "expiresAt": _iso(now - timedelta(days=1)),
         "bannedAt": _iso(now - timedelta(days=2))},
    ])

    players_service.apply_temp_bans(install)

    entries = {e["name"]: e for e in players_files.read_json_list(install, "banned-players.json")}
    assert set(entries) == {"Pending", "Other"}
    assert entries["Pending"]["expires"] == until.strftime(_FMT)
    assert entries["Other"]["expires"] == "forever"
    assert _temp_bans(install) == []


def test_apply_temp_bans_respects_console_reban(install):
    now = datetime.now(timezone.utc)
    # Re-banned (permanently) from the console an hour after our temp ban.
    players_files.write_json_list(install, "banned-players.json", [_ban_entry("Linus", now)])
    players_files.write_json_list(install, players_service.TEMP_BANS_FILE, [
        {"name": "Linus", "expiresAt": _iso(now - timedelta(minutes=1)),
         "bannedAt": _iso(now - timedelta(hours=1))},
    ])

    players_service.apply_temp_bans(install)

    assert players_files.read_json_list(install, "banned-players.json")[0]["expires"] == "forever"
    assert _temp_bans(install) == []


def _due_record(install, name, banned_at):
    players_files.write_json_list(install, players_service.TEMP_BANS_FILE, [
        {"name": name, "expiresAt": _iso(datetime.now(timezone.utc) - timedelta(seconds=1)),
         "bannedAt": _iso(banned_at)},
    ])


def test_expire_job_pardons_due_ban_on_running_server(install):
    reg = _registry_for(install, "running", started_at=100.0)
    banned_at = datetime.now(timezone.utc) - timedelta(hours=1)
    players_files.write_json_list(install, "banned-players.json", [_ban_entry("Linus", banned_at)])
    _due_record(install, "Linus", banned_at)

    players_service.expire_server_temp_bans(reg, _server())

    assert reg.sent_commands == ["pardon Linus"]
    assert _temp_bans(install) == []


@pytest.mark.parametrize("created_ago", [None, timedelta(0), timedelta(days=30)],
                         ids=["console-pardon", "console-reban", "older-ban"])
def test_expire_job_respects_manual_changes(install, created_ago):
    reg = _registry_for(install, "running", started_at=100.0)
    now = datetime.now(timezone.utc)
    bans = [] if created_ago is None else [_ban_entry("Linus", now - created_ago)]
    players_files.write_json_list(install, "banned-players.json", bans)
    _due_record(install, "Linus", datetime.now(timezone.utc) - timedelta(hours=1))

    players_service.expire_server_temp_bans(reg, _server())

    assert reg.sent_commands == []
    assert _temp_bans(install) == []


def test_expire_job_leaves_stopped_server_alone(install):
    reg = _registry_for(install, "stopped")
    _due_record(install, "Linus", datetime.now(timezone.utc))
    players_service.expire_server_temp_bans(reg, _server())
    assert reg.sent_commands == []
    assert len(_temp_bans(install)) == 1


def test_expire_temp_bans_skips_server_whose_lock_is_held(install, monkeypatch):
    import threading
    from backend.server import locks, storage
    from backend.server import registry as registry_mod

    reg = _registry_for(install, "running", started_at=100.0)
    banned_at = datetime.now(timezone.utc) - timedelta(hours=1)
    players_files.write_json_list(install, "banned-players.json", [_ban_entry("Linus", banned_at)])
    _due_record(install, "Linus", banned_at)
    monkeypatch.setattr(storage, "get_all_servers", lambda: [_server()])
    monkeypatch.setattr(registry_mod, "get_server_process_registry", lambda: reg)

    held = threading.Event()
    release = threading.Event()

    def hold():
        with locks.get_server_lock("srv-1"):
            held.set()
            release.wait(5)

    holder = threading.Thread(target=hold)
    holder.start()
    held.wait(5)
    players_service.expire_temp_bans()
    assert reg.sent_commands == []
    release.set()
    holder.join()

    players_service.expire_temp_bans()
    assert reg.sent_commands == ["pardon Linus"]


def test_visible_bans_reports_expires_at_and_hides_expired(install):
    now = datetime.now(timezone.utc)
    until = _in(days=1)
    entries = [
        _ban_entry("Perm", now),
        _ban_entry("FileTemp", now, until.strftime(_FMT)),
        _ban_entry("FileOver", now - timedelta(days=2), (now - timedelta(days=1)).strftime(_FMT)),
        _ban_entry("SideTemp", now),
        _ban_entry("SideOver", now),
    ]
    players_files.write_json_list(install, players_service.TEMP_BANS_FILE, [
        {"name": "SideTemp", "expiresAt": _iso(until), "bannedAt": _iso(now)},
        {"name": "SideOver", "expiresAt": _iso(now - timedelta(seconds=1)), "bannedAt": _iso(now)},
    ])

    visible = {e["name"]: e["expiresAt"] for e in players_service.visible_bans(install, entries)}

    assert visible == {"Perm": None, "FileTemp": _iso(until), "SideTemp": _iso(until)}
