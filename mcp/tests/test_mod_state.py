"""set_mod_enabled: reversible enable/disable of one mod jar (0.2.0).

Panel contract (backend/server/routes.py, ``toggle_server_mods``):
``PATCH /api/servers/<server_id>/mods`` with ``{"filenames": [...], "enabled": bool}``
renames ``x.jar`` <-> ``x.jar.disabled`` and answers
``{"success": true, "renamed": {old: new}, "errors": [{"filename", "error"}]}``.
The panel's ``success`` is true even when a file failed, so ``errors`` decides.
A token-auth panel without the PATCH route answers the auth gate's 403
``{"error": "forbidden for token"}``; that stays a hard error, never a fallback write.

Every call goes through the real FastMCP server (``build_server`` + ``call_tool``)
so argument validation is the one the MCP client actually hits.
"""
from __future__ import annotations

import json

import httpx
import pytest

from fabricator_mcp.client import PanelClient
from fabricator_mcp.config import PanelConfig
from fabricator_mcp.server import build_server

pytestmark = pytest.mark.anyio

TOOL = "set_mod_enabled"
_TOKEN = "fab_id_supersecretvalue"
_CONFIG = PanelConfig(url="http://panel.test:5000", token=_TOKEN)
_ROUTE = ("PATCH", "/api/servers/s1/mods")

#: What the tool may hand back. Anything else from the panel is dropped.
_SAFE_FIELDS = {"success", "filename", "enabled", "renamed", "errors", "message", "supported"}


class Panel:
    def __init__(self, body: object | None = None, status: int = 200, *, html: str | None = None):
        self.requests: list[httpx.Request] = []
        self._body = body if body is not None else {}
        self._status = status
        self._html = html
        self.transport = httpx.MockTransport(self._handle)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self._html is not None:
            return httpx.Response(self._status, text=self._html, headers={"Content-Type": "text/html"})
        return httpx.Response(self._status, json=self._body)

    @property
    def calls(self) -> list[tuple[str, str]]:
        return [(r.method, r.url.path) for r in self.requests]

    def body(self, index: int = 0):
        raw = self.requests[index].content
        return json.loads(raw) if raw else None


async def _instant(_seconds: float) -> None:
    return None


def _server(panel: Panel):
    client = PanelClient(_CONFIG, transport=panel.transport, sleep=_instant)
    return build_server(_CONFIG, client=client)


async def _require_tool(server):
    tools = {t.name: t for t in await server.list_tools()}
    if TOOL not in tools:
        pytest.fail(f"{TOOL} is not advertised by build_server()")
    return tools[TOOL]


async def _call(server, **arguments) -> dict:
    await _require_tool(server)
    result = await server.call_tool(TOOL, arguments)
    content = result[0] if isinstance(result, tuple) else result
    if isinstance(content, dict):
        return content
    return json.loads(content[0].text)


async def _call_fails(server, **arguments) -> str:
    from mcp.server.fastmcp.exceptions import ToolError

    await _require_tool(server)
    with pytest.raises(ToolError) as exc:
        await server.call_tool(TOOL, arguments)
    return str(exc.value)


# --- surface ----------------------------------------------------------------

async def test_the_tool_is_advertised_with_a_strict_typed_schema():
    tool = await _require_tool(_server(Panel()))
    schema = tool.inputSchema
    assert set(schema["required"]) == {"server_id", "filename", "enabled"}
    assert schema["properties"]["filename"]["type"] == "string"
    assert schema["properties"]["enabled"]["type"] == "boolean"


async def test_the_description_says_reversible_not_destructive():
    tool = await _require_tool(_server(Panel()))
    description = " ".join((tool.description or "").lower().split())
    assert "reversible" in description
    assert "not reversible" not in description
    assert "destructive" not in description


async def test_the_tool_is_a_classified_manage_route():
    from fabricator_mcp.routes import MANAGE, TOOL_ROUTES, TOOL_SCOPES

    assert TOOL_ROUTES.get(TOOL) == (("PATCH", "/api/servers/<server_id>/mods"),)
    assert TOOL_SCOPES.get(TOOL) == MANAGE


# --- wire body --------------------------------------------------------------

async def test_disabling_an_enabled_jar_sends_the_exact_panel_body():
    panel = Panel({"success": True, "renamed": {"sodium.jar": "sodium.jar.disabled"}, "errors": []})
    result = await _call(_server(panel), server_id="s1", filename="sodium.jar", enabled=False)
    assert panel.calls == [_ROUTE]
    assert panel.body() == {"filenames": ["sodium.jar"], "enabled": False}
    assert result["success"] is True
    assert result["renamed"] == {"sodium.jar": "sodium.jar.disabled"}


async def test_enabling_a_disabled_jar_sends_the_exact_panel_body():
    panel = Panel({"success": True, "renamed": {"sodium.jar.disabled": "sodium.jar"}, "errors": []})
    result = await _call(_server(panel), server_id="s1", filename="sodium.jar.disabled", enabled=True)
    assert panel.calls == [_ROUTE]
    assert panel.body() == {"filenames": ["sodium.jar.disabled"], "enabled": True}
    assert result["renamed"] == {"sodium.jar.disabled": "sodium.jar"}


async def test_the_body_carries_only_filenames_and_enabled():
    panel = Panel({"success": True, "renamed": {}, "errors": []})
    await _call(_server(panel), server_id="s1", filename="sodium.jar", enabled=False)
    assert set(panel.body()) == {"filenames", "enabled"}
    assert panel.body()["enabled"] is False  # a real JSON bool, not "false" or 0


async def test_an_already_in_state_jar_is_a_success_with_nothing_renamed():
    panel = Panel({"success": True, "renamed": {}, "errors": []})
    result = await _call(_server(panel), server_id="s1", filename="sodium.jar", enabled=True)
    assert result["success"] is True
    assert not result.get("renamed")


@pytest.mark.parametrize("filename,error", [
    ("sodium.jar", "sodium.jar.disabled already exists"),
    ("sodium.jar", "Mod file not found"),
    ("sodium.jar.disabled", "sodium.jar already exists"),
])
async def test_a_per_file_panel_error_is_carried_through_and_never_a_success(filename, error):
    panel = Panel({
        "success": True,
        "renamed": {},
        "errors": [{"filename": filename, "error": error}],
    })
    result = await _call(_server(panel), server_id="s1", filename=filename, enabled=filename.endswith(".disabled"))
    assert panel.calls == [_ROUTE]
    assert result["errors"] == [{"filename": filename, "error": error}]
    assert result.get("success") is not True


# --- returned fields ----------------------------------------------------------

async def test_only_safe_fields_are_returned():
    panel = Panel({
        "success": True,
        "renamed": {"sodium.jar": "sodium.jar.disabled"},
        "errors": [],
        "path": "/srv/fabricator/servers/s1/mods",
        "server": {"id": "s1", "java_path": "/usr/bin/java"},
    })
    result = await _call(_server(panel), server_id="s1", filename="sodium.jar", enabled=False)
    assert set(result) <= _SAFE_FIELDS
    text = json.dumps(result)
    assert "/srv/" not in text and "java_path" not in text
    assert _TOKEN not in text


# --- rejected before any request ----------------------------------------------

@pytest.mark.parametrize("filename", [
    "",
    "   ",
    "nested/sodium.jar",
    "nested\\sodium.jar",
    "../sodium.jar",
    "..",
    "/etc/passwd",
    "readme.txt",
    "sodium.zip",
    "sodium.jar.disabled.disabled",
])
async def test_an_invalid_filename_is_refused_before_any_request(filename):
    panel = Panel()
    await _call_fails(_server(panel), server_id="s1", filename=filename, enabled=False)
    assert panel.calls == []


@pytest.mark.parametrize("filename", [["sodium.jar"], 7, None])
async def test_a_non_string_filename_is_refused_before_any_request(filename):
    panel = Panel()
    await _call_fails(_server(panel), server_id="s1", filename=filename, enabled=False)
    assert panel.calls == []


@pytest.mark.parametrize("enabled", ["true", "false", "yes", 1, 0, None, [], {}])
async def test_a_non_bool_enabled_is_refused_before_any_request(enabled):
    """Strict: FastMCP's default coercion would turn "true" or 1 into True."""
    panel = Panel()
    await _call_fails(_server(panel), server_id="s1", filename="sodium.jar", enabled=enabled)
    assert panel.calls == []


async def test_a_missing_enabled_is_refused_before_any_request():
    panel = Panel()
    await _call_fails(_server(panel), server_id="s1", filename="sodium.jar")
    assert panel.calls == []


@pytest.mark.parametrize("server_id", ["", "  ", "a/b", "a\\b"])
async def test_an_unusable_server_id_is_refused_before_any_request(server_id):
    panel = Panel()
    await _call_fails(_server(panel), server_id=server_id, filename="sodium.jar", enabled=False)
    assert panel.calls == []


# --- auth: refused once, never retried --------------------------------------

async def test_a_401_is_reported_once_without_retry_or_token():
    panel = Panel({"error": "invalid token"}, status=401)
    message = await _call_fails(_server(panel), server_id="s1", filename="sodium.jar", enabled=False)
    assert panel.calls == [_ROUTE]
    assert "401" in message
    assert _TOKEN not in message


async def test_a_read_token_gets_the_scope_error_once_without_retry():
    panel = Panel({"error": "insufficient scope"}, status=403)
    message = await _call_fails(_server(panel), server_id="s1", filename="sodium.jar", enabled=False)
    assert panel.calls == [_ROUTE]
    assert "manage" in message
    assert _TOKEN not in message


# --- unsupported panel vs unavailable service -------------------------------

async def test_the_token_gate_refusal_is_a_hard_error_not_a_write_fallback():
    panel = Panel({"error": "forbidden for token"}, status=403)
    message = await _call_fails(_server(panel), server_id="s1", filename="sodium.jar", enabled=False)
    assert panel.calls == [_ROUTE]  # no retry, no other method or route tried
    assert "forbidden for token" in message
    assert _TOKEN not in message


_HTML_405 = "<!doctype html><title>405 Method Not Allowed</title>"


async def test_a_405_is_a_structured_unsupported_result():
    """A 405 (e.g. from a proxy) is a fact about the panel, not an outage."""
    panel = Panel(status=405, html=_HTML_405)
    result = await _call(_server(panel), server_id="s1", filename="sodium.jar", enabled=False)
    assert panel.calls == [_ROUTE]  # not retried
    assert result["supported"] is False
    assert result.get("success") is not True
    assert "update" in result["message"].lower()
    assert set(result) <= _SAFE_FIELDS


async def test_a_missing_server_is_not_mistaken_for_an_unsupported_panel():
    panel = Panel({"error": "Server not found"}, status=404)
    message = await _call_fails(_server(panel), server_id="s1", filename="sodium.jar", enabled=False)
    assert panel.calls == [_ROUTE]
    assert "Server not found" in message


@pytest.mark.parametrize("code", [502, 503, 504])
async def test_a_gateway_error_leaves_the_outcome_unknown_and_is_not_resent(code):
    """The panel may have renamed the jar before the gateway gave up."""
    panel = Panel({"error": "upstream down"}, status=code)
    message = await _call_fails(_server(panel), server_id="s1", filename="sodium.jar", enabled=False)
    assert panel.calls == [_ROUTE]
    assert str(code) in message and "upstream down" in message
    assert "unknown" in message.lower()  # neither "failed" nor "succeeded"
    assert "list_installed_mods" in message
    assert "supported" not in message.lower()


async def test_a_panel_500_is_an_error_and_not_retried():
    panel = Panel({"error": "boom"}, status=500)
    message = await _call_fails(_server(panel), server_id="s1", filename="sodium.jar", enabled=False)
    assert panel.calls == [_ROUTE]
    assert "500" in message
