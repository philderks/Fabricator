"""Public status page (#129): the only unauthenticated data route in the app.

The key-set tests are the security boundary. If one goes red because a field was
added, that field is about to be readable by anyone on the internet.
"""
from __future__ import annotations

import base64
import importlib
import json
import threading
import time
from types import SimpleNamespace

import pytest

from backend.auth.buckets import BUCKETS
from backend.server import storage
from backend.server.registry import get_server_process_registry
from backend.statuspage import service

PUBLIC = "/api/public/status"
ADMIN = "/api/status-page"

TOP_KEYS = {"title", "servers", "generatedAt"}
BASE_KEYS = {
    "name", "status", "uptimeSeconds", "playersOnline", "playersMax", "motd",
    "version", "loader",
}
ALL_KEYS = BASE_KEYS | {"playerNames", "resources", "address", "icon"}

PLAYER_UUID = "069a79f4-44e9-4726-a5be-fca90e38aaf5"
PID = 987654
PORT = 25917


@pytest.fixture(autouse=True)
def _live_modules(monkeypatch):
    """Re-bind against what sys.modules holds NOW (test_app_factory.py purges
    every ``backend.*`` module) and start with an empty cache."""
    global service, storage, get_server_process_registry
    service = importlib.import_module("backend.statuspage.service")
    storage = service.storage
    get_server_process_registry = service.get_server_process_registry
    monkeypatch.setattr(service, "_cached", None)


def _server(name, **fields):
    return storage.create_server({
        "name": name, "version": "1.21.4", "loader": "paper", "port": PORT,
        "installPath": f"{name}-folder", "memory": 4, "maxPlayers": 30,
        "motd": "§aHello", "javaPath": "/opt/private-java", "rconPassword": "hunter2",
        **fields,
    })


def _enable(client, **changes):
    assert client.put(ADMIN, json={"enabled": True, **changes}).status_code == 200


def _show(client, server, **options):
    res = client.put(f"/api/servers/{server['id']}/status-page", json={"show": True, **options})
    assert res.status_code == 200, res.get_json()


def _run(monkeypatch, server, ready=True):
    """Make ``server`` look like it is running with one player online."""
    registry = get_server_process_registry()
    runtime = {
        "status": "running", "message": "from the log", "ready": ready, "pid": PID,
        "startedAt": time.time() - 90, "cpu": 100.0, "cpuCores": 4,
        "ram": {"rssBytes": 2 * 1024 ** 3}, "players": {"online": 1}, "tps": 19.98,
    }
    player = SimpleNamespace(
        name="Notch", uuid=PLAYER_UUID, joined_at=SimpleNamespace(isoformat=lambda: "then")
    )
    manager = SimpleNamespace(_lock=threading.Lock(), _players={"Notch": player})
    monkeypatch.setattr(
        registry, "get_status",
        lambda sid: dict(runtime) if sid == server["id"] else {"status": "stopped"},
    )
    monkeypatch.setattr(
        registry, "get_manager", lambda sid: manager if sid == server["id"] else None
    )
    storage.update_server_status(server["id"], "running")


# --------------------------------------------------------------------------- #
# Off by default
# --------------------------------------------------------------------------- #

def test_off_by_default_and_looks_like_a_missing_route(client):
    _show(client, _server("alpha"))
    res = client.get(PUBLIC)
    missing = client.get("/api/public/nothing")
    assert res.status_code == missing.status_code == 404
    assert res.get_json() == {**missing.get_json(), "path": PUBLIC}


def test_managed_mode_disables_everything(client, monkeypatch):
    server = _server("alpha")
    _enable(client)
    _show(client, server)
    assert client.get(PUBLIC).status_code == 200
    monkeypatch.setenv("FABRICATOR_MANAGED", "1")
    assert client.get(PUBLIC).status_code == 404
    assert client.get(ADMIN).status_code == 403
    assert client.put(ADMIN, json={"enabled": True}).status_code == 403
    assert client.put(
        f"/api/servers/{server['id']}/status-page", json={"show": True}
    ).status_code == 403


def test_enabling_the_page_lists_no_server_by_itself(client):
    _server("alpha")
    _enable(client)
    assert client.get(PUBLIC).get_json()["servers"] == []


def test_creating_a_server_cannot_opt_it_in(client):
    _enable(client)
    res = client.post("/api/servers", json={
        "name": "sneaky", "version": "1.21.4", "loader": "paper", "port": PORT,
        "installPath": "sneaky", "statusPage": {"show": True},
    })
    assert res.status_code == 201
    assert client.get(PUBLIC).get_json()["servers"] == []


def test_an_unreadable_settings_file_means_off(client, tmp_servers_root):
    _enable(client)
    (tmp_servers_root / "status-page.json").write_text("{not json", encoding="utf-8")
    assert client.get(PUBLIC).status_code == 404


# --------------------------------------------------------------------------- #
# What is published
# --------------------------------------------------------------------------- #

def test_default_key_set_is_pinned(client, monkeypatch):
    server = _server("alpha")
    _run(monkeypatch, server)
    _enable(client)
    _show(client, server)
    body = client.get(PUBLIC).get_json()
    assert set(body) == TOP_KEYS
    [entry] = body["servers"]
    assert set(entry) == BASE_KEYS | {"resources"}
    assert set(entry["resources"]) == {"cpuPercent", "ramPercent", "tps"}
    assert "Notch" not in json.dumps(body)
    assert body["title"] == "Server status"
    assert 90 <= entry.pop("uptimeSeconds") < 100
    assert entry == {
        "name": "alpha", "status": "running", "playersOnline": 1, "playersMax": 30,
        "motd": "§aHello", "version": "1.21.4", "loader": "paper",
        "resources": {"cpuPercent": 25, "ramPercent": 50, "tps": 19.98},
    }


def test_everything_on_is_pinned_and_leaks_nothing(client, monkeypatch, tmp_servers_root):
    server = _server("alpha")
    install = tmp_servers_root / "servers" / "alpha-folder"
    install.mkdir()
    (install / "usercache.json").write_text(json.dumps([{"name": "Notch", "uuid": PLAYER_UUID}]))
    (install / "server-icon.png").write_bytes(b"png bytes")
    _run(monkeypatch, server)
    _enable(client, title="My servers")
    _show(client, server, showPlayerNames=True, address="play.example.com", displayName="Survival")

    res = client.get(PUBLIC)
    body = res.get_json()
    assert set(body) == TOP_KEYS
    [entry] = body["servers"]
    assert set(entry) == ALL_KEYS
    assert body["title"] == "My servers"
    assert entry["name"] == "Survival"
    assert entry["playerNames"] == ["Notch"]
    assert entry["address"] == "play.example.com"
    assert entry["icon"] == "data:image/png;base64," + base64.b64encode(b"png bytes").decode()

    text = res.get_data(as_text=True)
    for secret in (
        server["id"], "alpha", str(tmp_servers_root), str(PORT), str(PID), PLAYER_UUID,
        "private-java", "hunter2", "from the log",
    ):
        assert secret not in text, secret


def test_resources_can_be_hidden(client, monkeypatch):
    server = _server("alpha")
    _run(monkeypatch, server)
    _enable(client)
    _show(client, server, showResources=False)
    [entry] = client.get(PUBLIC).get_json()["servers"]
    assert set(entry) == BASE_KEYS


@pytest.mark.parametrize("persisted", ["installing", "stopping", "failed", "stopped"])
def test_a_server_that_is_not_running(client, persisted):
    server = _server("alpha", status=persisted)
    _enable(client)
    _show(client, server)
    [entry] = client.get(PUBLIC).get_json()["servers"]
    assert entry["status"] == persisted
    assert entry["uptimeSeconds"] is None
    assert entry["playersOnline"] == 0
    assert entry["resources"] == {"cpuPercent": None, "ramPercent": None, "tps": None}


def test_a_loading_server_reads_as_starting(client, monkeypatch):
    server = _server("alpha")
    _run(monkeypatch, server, ready=False)
    _enable(client)
    _show(client, server)
    assert client.get(PUBLIC).get_json()["servers"][0]["status"] == "starting"


def test_ram_percent_honours_the_memory_unit():
    runtime = {"ram": {"rssBytes": 512 * 1024 ** 2}}
    assert service._ram_percent({"memory": 1024, "memoryUnit": "MB"}, runtime) == 50
    assert service._ram_percent({"memory": 0.25}, runtime) == 100
    assert service._ram_percent({}, runtime) is None


def test_servers_follow_the_panel_order(client):
    first, second, hidden = _server("one"), _server("two"), _server("three")
    _enable(client)
    _show(client, first)
    _show(client, second)
    client.put("/api/servers/order", json={"ids": [hidden["id"], second["id"], first["id"]]})
    service._cached = None
    assert [s["name"] for s in client.get(PUBLIC).get_json()["servers"]] == ["two", "one"]


@pytest.mark.parametrize("kind", ["missing", "symlink", "oversized"])
def test_icon_is_omitted(client, tmp_servers_root, kind):
    server = _server("alpha")
    install = tmp_servers_root / "servers" / "alpha-folder"
    install.mkdir()
    if kind == "symlink":
        secret = tmp_servers_root / "secret.txt"
        secret.write_text("do not serve")
        (install / "server-icon.png").symlink_to(secret)
    elif kind == "oversized":
        (install / "server-icon.png").write_bytes(b"x" * (service.MAX_ICON_BYTES + 1))
    _enable(client)
    _show(client, server)
    assert "icon" not in client.get(PUBLIC).get_json()["servers"][0]


# --------------------------------------------------------------------------- #
# Access and caching
# --------------------------------------------------------------------------- #

def test_auth_enabled_public_read_but_owner_only_settings(auth_app, authed_client):
    server = _server("alpha")
    _enable(authed_client)
    _show(authed_client, server)

    visitor = auth_app.test_client()
    res = visitor.get(PUBLIC)
    assert res.status_code == 200
    assert res.headers["Cache-Control"] == "public, max-age=10"
    assert "Set-Cookie" not in res.headers

    assert visitor.get(ADMIN).status_code == 401
    assert visitor.put(ADMIN, json={"enabled": False}).status_code == 401
    path = f"/api/servers/{server['id']}/status-page"
    assert visitor.put(path, json={"show": False}).status_code == 401


def test_a_response_carrying_the_owners_cookie_is_not_publicly_cacheable(authed_client):
    _enable(authed_client)
    res = authed_client.get(PUBLIC)
    assert "Set-Cookie" in res.headers
    assert res.headers["Cache-Control"] == "private, max-age=10"


def test_setup_mode_stays_locked(setup_client):
    assert setup_client.get(PUBLIC).status_code == 401


def test_all_routes_are_closed_to_tokens():
    for route in (
        ("GET", PUBLIC), ("GET", ADMIN), ("PUT", ADMIN),
        ("PUT", "/api/servers/<server_id>/status-page"),
    ):
        assert BUCKETS[route] == "never"


def test_cache_holds_until_the_ttl_or_a_settings_change(client, monkeypatch):
    server = _server("alpha")
    _enable(client)
    _show(client, server)
    first = client.get(PUBLIC).get_data()
    storage.update_server(server["id"], {"motd": "changed"})
    assert client.get(PUBLIC).get_data() == first

    _show(client, server, displayName="Renamed")
    second = client.get(PUBLIC).get_json()
    assert (second["servers"][0]["name"], second["servers"][0]["motd"]) == ("Renamed", "changed")

    client.put(ADMIN, json={"title": "New title"})
    assert client.get(PUBLIC).get_json()["title"] == "New title"

    storage.update_server(server["id"], {"motd": "later"})
    now = time.monotonic()
    monkeypatch.setattr(service.time, "monotonic", lambda: now + service.CACHE_SECONDS + 1)
    assert client.get(PUBLIC).get_json()["servers"][0]["motd"] == "later"

    client.put(ADMIN, json={"enabled": False})
    assert client.get(PUBLIC).status_code == 404


@pytest.mark.parametrize("enabled, status", [(True, 200), (False, 404)])
def test_a_cache_hit_does_not_read_the_settings(client, monkeypatch, enabled, status):
    client.put(ADMIN, json={"enabled": enabled})
    reads = []
    real = service.load_settings
    monkeypatch.setattr(service, "load_settings", lambda: reads.append(1) or real())
    assert client.get(PUBLIC).status_code == status
    assert client.get(PUBLIC).status_code == status
    assert len(reads) == 1

    client.put(ADMIN, json={"enabled": not enabled})
    assert client.get(PUBLIC).status_code == (404 if enabled else 200)


# --------------------------------------------------------------------------- #
# Settings
# --------------------------------------------------------------------------- #

def test_global_settings_round_trip(client, tmp_servers_root):
    assert client.get(ADMIN).get_json() == {"enabled": False, "title": ""}
    assert client.put(ADMIN, json={"title": "  My page "}).get_json() == {
        "enabled": False, "title": "My page",
    }
    saved = {"enabled": True, "title": "My page"}
    assert client.put(ADMIN, json={"enabled": True}).get_json() == saved
    assert client.get(ADMIN).get_json() == saved
    assert json.loads((tmp_servers_root / "status-page.json").read_text()) == saved


def test_server_options_round_trip_while_running(client, monkeypatch):
    server = _server("alpha")
    _run(monkeypatch, server)
    path = f"/api/servers/{server['id']}/status-page"
    assert client.put(path, json={"show": True}).get_json() == {
        **service.DEFAULT_SERVER_OPTIONS, "show": True,
    }
    client.put(path, json={"address": " play.example.com:25565 "})
    assert storage.get_server(server["id"])["statusPage"] == {
        **service.DEFAULT_SERVER_OPTIONS, "show": True, "address": "play.example.com:25565",
    }
    assert client.put("/api/servers/nope/status-page", json={"show": True}).status_code == 404


@pytest.mark.parametrize("body", [
    None, [], {}, {"enabled": "yes"}, {"enabled": 1}, {"title": 5}, {"title": "x" * 101},
    {"title": "two\nlines"}, {"port": 1},
])
def test_invalid_global_settings_are_refused(client, body):
    res = client.put(ADMIN, json=body)
    assert res.status_code == 400 and res.get_json()["error"]
    assert client.get(ADMIN).get_json() == {"enabled": False, "title": ""}


@pytest.mark.parametrize("body", [
    {}, {"show": "true"}, {"showPlayerNames": 1}, {"showResources": None},
    {"address": "https://example.com"}, {"address": "a b"}, {"address": "<script>"},
    {"address": "müller.de"}, {"address": "x" * 101}, {"address": 1},
    {"displayName": "x" * 101}, {"show": True, "installPath": "/etc"},
])
def test_invalid_server_options_are_refused(client, body):
    server = _server("alpha")
    res = client.put(f"/api/servers/{server['id']}/status-page", json=body)
    assert res.status_code == 400 and res.get_json()["error"]
    assert "statusPage" not in storage.get_server(server["id"])


@pytest.mark.parametrize("address", [
    "", "play.example.com", "play.example.com:25566", "203.0.113.7", "[2001:db8::1]:25565",
])
def test_valid_addresses(client, address):
    server = _server("alpha")
    res = client.put(f"/api/servers/{server['id']}/status-page", json={"address": address})
    assert res.get_json()["address"] == address
