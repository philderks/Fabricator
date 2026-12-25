"""Mod preflight for 0.2.0: native bulk updates, missing dependencies, plugin search.

An older panel answers a route it does not have with the auth gate's exact 403
``{"error": "forbidden for token"}`` (backend/auth/__init__.py) or the unknown-endpoint
404 (backend/core/app.py). A missing-route 404, a 405 or that 403 triggers the read-only
legacy fallback; any other 403, or a resource 404 like "Server not found", does not.
"""
from __future__ import annotations

import httpx
import pytest

from fabricator_mcp._panel_routes import PANEL_READ
from fabricator_mcp.client import PanelClient
from fabricator_mcp.config import PanelConfig
from fabricator_mcp.errors import (
    PanelAuthError,
    PanelError,
    PanelNotFoundError,
    PanelScopeError,
    PanelUnavailableError,
)
from fabricator_mcp.routes import READ, TOOL_ROUTES, TOOL_SCOPES
from fabricator_mcp.server import build_server
from fabricator_mcp.tools import read as read_tools

pytestmark = pytest.mark.anyio

_TOKEN = "fab_id_supersecretvalue"
_CONFIG = PanelConfig(url="http://panel.test:5000", token=_TOKEN)

UPDATES = "/api/modrinth/servers/s1/updates"
UPDATES_RULE = ("GET", "/api/modrinth/servers/<server_id>/updates")
MISSING = "/api/modrinth/servers/s1/project/P1/missing-dependencies"
MISSING_RULE = ("GET", "/api/modrinth/servers/<server_id>/project/<project_id>/missing-dependencies")
LEGACY = {
    "/api/servers/s1": {"id": "s1", "version": "1.20.1", "loader": "fabric"},
    "/api/servers/s1/mods": [{"name": "sodium.jar"}],
    "/api/modrinth/servers/s1/resolve-installed": {
        "resolved": {"sodium.jar": {"projectId": "AANobbMI", "versionId": "old"}}
    },
    "/api/modrinth/project/AANobbMI/resolve-version": {
        "version": {"id": "new", "version_number": "0.6.0"}
    },
}


class Panel:
    """Mock panel: path -> JSON body, or path -> (status, body)."""

    def __init__(self, responses: dict[str, object] | None = None):
        self.requests: list[httpx.Request] = []
        self._responses = responses or {}
        self.transport = httpx.MockTransport(self._handle)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        body = self._responses.get(request.url.path, {})
        if isinstance(body, tuple):
            return httpx.Response(body[0], json=body[1])
        return httpx.Response(200, json=body)

    @property
    def paths(self) -> list[str]:
        return [r.url.path for r in self.requests]

    def query(self, path: str) -> dict[str, str]:
        return dict(next(r for r in self.requests if r.url.path == path).url.params)


async def _instant(_seconds: float) -> None:
    return None


def client_for(panel: Panel) -> PanelClient:
    return PanelClient(_CONFIG, transport=panel.transport, sleep=_instant)


# --- check_installed_mod_updates: native bulk route -------------------------

def _native_updates(count: int) -> dict:
    return {
        "updates": {
            f"mod{i}.jar": {
                "projectId": f"P{i}", "versionId": f"v{i}", "versionNumber": f"1.{i}",
                "path": "/srv/fabricator/servers/s1/mods",  # not a projected field
            }
            for i in range(count)
        },
        "dependencies": [
            {"projectId": "DEP", "slug": "fabric-api", "title": "Fabric API", "downloadUrl": "https://x"}
        ],
    }


async def test_updates_prefer_the_native_bulk_route_with_no_per_mod_calls():
    panel = Panel({**LEGACY, UPDATES: _native_updates(30)})
    async with client_for(panel) as client:
        result = await read_tools.check_installed_mod_updates(client, "s1")

    assert UPDATES in panel.paths
    assert not any(p.endswith("/resolve-version") for p in panel.paths)
    assert not any(p.endswith("/resolve-installed") for p in panel.paths)
    # No 25 cap on the bulk route.
    assert len(result["mods"]) == 30
    assert result["truncated"] is False


async def test_native_updates_keep_legacy_fields_and_project_safe_ones_only():
    panel = Panel({**LEGACY, UPDATES: _native_updates(1)})
    async with client_for(panel) as client:
        result = await read_tools.check_installed_mod_updates(client, "s1")

    [mod] = result["mods"]
    assert mod["projectId"] == "P0"
    assert mod["filename"] == "mod0.jar"
    assert mod["candidateVersionId"] == "v0"
    assert mod["candidateVersionNumber"] == "1.0"
    assert mod["state"] == "different-compatible-version"
    assert result["dependencies"] == [{"projectId": "DEP", "slug": "fabric-api", "title": "Fabric API"}]
    for key in ("mods", "truncated", "minecraftVersion", "loader"):
        assert key in result
    assert "/srv" not in str(result)
    assert "downloadUrl" not in str(result)


async def test_native_updates_trust_the_panel_on_pinned_jars():
    """Pinned jars are left out by the panel; the tool must not re-derive them."""
    panel = Panel({**LEGACY, UPDATES: {"updates": {}, "dependencies": []}})
    async with client_for(panel) as client:
        result = await read_tools.check_installed_mod_updates(client, "s1")

    assert result["mods"] == []
    assert result["dependencies"] == []
    assert not any(p.endswith("/resolve-version") for p in panel.paths)


async def test_updates_fall_back_to_legacy_reads_on_the_token_gate_answer():
    panel = Panel({**LEGACY, UPDATES: (403, {"error": "forbidden for token"})})
    async with client_for(panel) as client:
        result = await read_tools.check_installed_mod_updates(client, "s1")

    assert panel.paths[0] == UPDATES
    assert panel.paths.count(UPDATES) == 1  # the refused route is not retried
    assert {r.method for r in panel.requests} == {"GET"}
    assert "/api/modrinth/project/AANobbMI/resolve-version" in panel.paths
    assert result["source"] == "legacy"
    [mod] = result["mods"]
    assert mod["projectId"] == "AANobbMI"
    assert mod["candidateVersionId"] == "new"
    assert mod["state"] == "different-compatible-version"
    assert result["minecraftVersion"] == "1.20.1"


async def test_updates_fall_back_to_legacy_reads_on_the_unknown_endpoint_404():
    """The JSON catch-all in backend/core/app.py, unlike "Server not found" below."""
    panel = Panel({**LEGACY, UPDATES: (404, {"error": "endpoint not found", "path": UPDATES})})
    async with client_for(panel) as client:
        result = await read_tools.check_installed_mod_updates(client, "s1")

    assert panel.paths.count(UPDATES) == 1
    assert {r.method for r in panel.requests} == {"GET"}
    assert result["source"] == "legacy"
    assert [mod["projectId"] for mod in result["mods"]] == ["AANobbMI"]


@pytest.mark.parametrize("count", [0, 1])
async def test_native_updates_note_why_a_jar_may_be_omitted(count):
    """An omitted jar, or an empty list, does not prove everything is current."""
    panel = Panel({**LEGACY, UPDATES: _native_updates(count)})
    async with client_for(panel) as client:
        result = await read_tools.check_installed_mod_updates(client, "s1")

    assert len(result["mods"]) == count
    note = result["note"].lower()
    for reason in ("current", "pinned", "unknown to modrinth", "compatible"):
        assert reason in note


async def test_native_updates_are_labelled_as_the_panel_source():
    panel = Panel({**LEGACY, UPDATES: _native_updates(1)})
    async with client_for(panel) as client:
        result = await read_tools.check_installed_mod_updates(client, "s1")
    assert result["source"] != "legacy"


@pytest.mark.parametrize("status,body,error", [
    (401, {"error": "invalid token"}, PanelAuthError),
    (403, {"error": "invalid token"}, PanelError),
    (403, {"error": "insufficient scope"}, PanelScopeError),
    (403, {}, PanelError),
])
async def test_updates_do_not_fall_back_on_any_other_auth_answer(status, body, error):
    panel = Panel({**LEGACY, UPDATES: (status, body)})
    async with client_for(panel) as client:
        with pytest.raises(error) as excinfo:
            await read_tools.check_installed_mod_updates(client, "s1")

    assert panel.paths == [UPDATES]
    assert _TOKEN not in str(excinfo.value)


async def test_updates_do_not_mask_a_missing_server_as_an_older_panel():
    panel = Panel({**LEGACY, UPDATES: (404, {"error": "Server not found"})})
    async with client_for(panel) as client:
        with pytest.raises(PanelNotFoundError) as excinfo:
            await read_tools.check_installed_mod_updates(client, "s1")

    assert panel.paths == [UPDATES]
    assert "Server not found" in str(excinfo.value)


async def test_updates_do_not_fall_back_when_the_panel_is_unavailable():
    panel = Panel({**LEGACY, UPDATES: (503, {"error": "upstream down"})})
    async with client_for(panel) as client:
        with pytest.raises(PanelUnavailableError):
            await read_tools.check_installed_mod_updates(client, "s1")

    assert set(panel.paths) == {UPDATES}  # bounded retries, never the legacy routes


@pytest.mark.parametrize("bad", ["", "a/b", "a\\b"])
async def test_updates_reject_a_bad_server_id_before_any_request(bad):
    panel = Panel()
    async with client_for(panel) as client:
        with pytest.raises(ValueError):
            await read_tools.check_installed_mod_updates(client, bad)
    assert panel.paths == []


def test_updates_route_table_declares_the_native_route_and_keeps_the_fallback():
    routes = TOOL_ROUTES["check_installed_mod_updates"]
    assert UPDATES_RULE in routes
    assert ("GET", "/api/modrinth/project/<project_id>/resolve-version") in routes
    assert set(routes) <= PANEL_READ


# --- check_missing_dependencies ---------------------------------------------

async def test_missing_dependencies_hits_one_panel_route_and_projects_safe_fields():
    tool = read_tools.check_missing_dependencies
    panel = Panel({MISSING: {"dependencies": [
        {"projectId": "DEP", "slug": "fabric-api", "title": "Fabric API", "path": "/srv/x"},
        "not-a-dict",
    ]}})
    async with client_for(panel) as client:
        result = await tool(client, "s1", "P1")

    assert panel.paths == [MISSING]
    assert panel.query(MISSING) == {}
    assert result["dependencies"] == [{"projectId": "DEP", "slug": "fabric-api", "title": "Fabric API"}]
    assert "/srv" not in str(result)


async def test_missing_dependencies_empty_answer():
    tool = read_tools.check_missing_dependencies
    panel = Panel({MISSING: {"dependencies": []}})
    async with client_for(panel) as client:
        result = await tool(client, "s1", "P1")
    assert result["dependencies"] == []


@pytest.mark.parametrize("server_id,project_id", [("", "P1"), ("s1", ""), ("a/b", "P1"), ("s1", "..\\P1")])
async def test_missing_dependencies_rejects_bad_ids_before_any_request(server_id, project_id):
    tool = read_tools.check_missing_dependencies
    panel = Panel()
    async with client_for(panel) as client:
        with pytest.raises(ValueError):
            await tool(client, server_id, project_id)
    assert panel.paths == []


async def test_missing_dependencies_auth_failure_is_safe():
    tool = read_tools.check_missing_dependencies
    panel = Panel({MISSING: (401, {"error": "invalid token"})})
    async with client_for(panel) as client:
        with pytest.raises(PanelAuthError) as excinfo:
            await tool(client, "s1", "P1")
    assert panel.paths == [MISSING]
    assert _TOKEN not in str(excinfo.value)


def test_missing_dependencies_is_a_read_tool_on_a_read_route():
    assert TOOL_SCOPES.get("check_missing_dependencies") == READ
    assert TOOL_ROUTES.get("check_missing_dependencies") == (MISSING_RULE,)
    assert MISSING_RULE in PANEL_READ


async def test_missing_dependencies_is_advertised_and_wired():
    panel = Panel({MISSING: {"dependencies": []}})
    server = build_server(_CONFIG, client=client_for(panel))
    assert "check_missing_dependencies" in {t.name for t in await server.list_tools()}
    await server.call_tool("check_missing_dependencies", {"server_id": "s1", "project_id": "P1"})
    assert panel.paths == [MISSING]


# --- search_modrinth project_type -------------------------------------------

SEARCH = "/api/modrinth/search"


async def test_search_default_still_searches_mods():
    panel = Panel({SEARCH: {"hits": []}})
    async with client_for(panel) as client:
        await read_tools.search_modrinth(client, "sodium")
    assert panel.query(SEARCH).get("project_type", "mod") == "mod"


@pytest.mark.parametrize("project_type", ["plugin", "mod"])
async def test_search_sends_an_allowed_project_type(project_type):
    panel = Panel({SEARCH: {"hits": [{"project_id": "X", "title": "EssentialsX"}]}})
    async with client_for(panel) as client:
        result = await read_tools.search_modrinth(client, "essentials", project_type=project_type)
    assert panel.query(SEARCH)["project_type"] == project_type
    assert result["results"][0]["projectId"] == "X"


@pytest.mark.parametrize("bad", ["modpack", "shader", "resourcepack", "", "plugin&index=x"])
async def test_search_rejects_other_project_types_before_any_request(bad):
    panel = Panel()
    async with client_for(panel) as client:
        with pytest.raises(ValueError):
            await read_tools.search_modrinth(client, "x", project_type=bad)
    assert panel.paths == []


async def test_search_tool_exposes_optional_project_type():
    panel = Panel({SEARCH: {"hits": []}})
    server = build_server(_CONFIG, client=client_for(panel))
    tool = next(t for t in await server.list_tools() if t.name == "search_modrinth")
    assert "project_type" in tool.inputSchema["properties"]
    assert "project_type" not in tool.inputSchema.get("required", [])
    await server.call_tool("search_modrinth", {"query": "essentials", "project_type": "plugin"})
    assert panel.query(SEARCH)["project_type"] == "plugin"
