"""The startup skew warning: one line, or silence, and never a refusal."""
from __future__ import annotations

import io

import httpx
import pytest

from fabricator_mcp.config import PanelConfig
from fabricator_mcp.version_check import (
    MINIMUM_PANEL_VERSION,
    parse_version,
    security_warning_for,
    warn_if_panel_is_old,
    warning_for,
)

_CONFIG = PanelConfig(url="http://panel.test:5000", token="fab_id_secret")


# --- parsing -----------------------------------------------------------------

@pytest.mark.parametrize(
    "value,expected",
    [
        ("1.1.0", (1, 1, 0)),
        ("v1.0.3", (1, 0, 3)),          # the panel's own tag shape
        ("V2.0.0", (2, 0, 0)),
        ("1.1.0-rc1", (1, 1, 0)),       # pre-release suffix dropped
        ("1.2.0+build7", (1, 2, 0)),
        ("  1.0.3  ", (1, 0, 3)),
        ("1.2", (1, 2)),
        ("1.2.x", (1, 2)),              # keeps the numeric prefix it understood
    ],
)
def test_versions_that_parse(value, expected):
    assert parse_version(value) == expected


@pytest.mark.parametrize(
    "value", ["unknown", "", "   ", None, 17, "abc", "dev", "a1b2c3d", "v", "-1.2"]
)
def test_values_that_are_not_versions_parse_to_none(value):
    """None means 'no version reported' — never version zero."""
    assert parse_version(value) is None


# --- the decision ------------------------------------------------------------

@pytest.mark.parametrize("older", ["1.0.3", "v1.0.3", "0.9.0", "1.0"])
def test_a_panel_below_the_marker_warns(older):
    message = warning_for(older, minimum="1.1.0")
    assert message is not None


@pytest.mark.parametrize("current", ["1.1.0", "v1.1.0", "1.1", "1.2.0", "2.0.0", "1.1.0-rc1"])
def test_a_panel_at_or_above_the_marker_is_silent(current):
    """1.1 and 1.1.0 are the same version, not an older one."""
    assert warning_for(current, minimum="1.1.0") is None


@pytest.mark.parametrize("value", ["unknown", "", None, "abc"])
def test_a_panel_that_reports_no_usable_version_is_silent(value):
    """Nothing was checked, so nothing is claimed."""
    assert warning_for(value, minimum="1.1.0") is None


def test_the_warning_names_both_versions_so_the_user_can_act():
    message = warning_for("1.0.3", minimum="1.1.0")
    assert "1.0.3" in message      # what they have
    assert "1.1.0" in message      # what is needed
    assert "Starting anyway" in message


def test_the_marker_itself_parses():
    """A marker that did not parse would silently disable the whole check."""
    assert parse_version(MINIMUM_PANEL_VERSION) is not None


# --- the startup probe -------------------------------------------------------

def _status_transport(body, status_code=200):
    def handler(_request):
        return httpx.Response(status_code, json=body)

    return httpx.MockTransport(handler)


def _run(body, status_code=200):
    stream = io.StringIO()
    transport = _status_transport(body, status_code)
    message = warn_if_panel_is_old(_CONFIG, transport=transport, stream=stream)
    return message, stream.getvalue()


def test_an_old_panel_warns_exactly_once():
    message, written = _run({"panel_version": "1.0.3"})

    assert message is not None
    assert written.count("fabricator-mcp:") == 1
    assert written.strip().count("\n") == 0     # one line, not a paragraph per call
    assert "1.0.3" in written and MINIMUM_PANEL_VERSION in written


def test_a_current_panel_writes_nothing():
    message, written = _run({"panel_version": "9.9.9"})
    assert message is None
    assert written == ""


def test_a_panel_without_the_field_writes_nothing():
    """Older panels predate panel_version; that is not a version mismatch."""
    message, written = _run({"enabled": True, "authenticated": True})
    assert message is None
    assert written == ""


def test_a_source_build_reporting_unknown_writes_nothing():
    message, written = _run({"panel_version": "unknown"})
    assert message is None
    assert written == ""


def test_an_unparseable_version_is_treated_as_unknown():
    message, written = _run({"panel_version": "nightly-abc123"})
    assert message is None
    assert written == ""


def test_an_unreachable_panel_does_not_warn_and_does_not_raise():
    """A probe that could not run says nothing about the panel's version."""
    def handler(request):
        raise httpx.ConnectError("connection refused", request=request)

    stream = io.StringIO()
    message = warn_if_panel_is_old(
        _CONFIG, transport=httpx.MockTransport(handler), stream=stream
    )
    assert message is None
    assert stream.getvalue() == ""


def test_a_rejected_token_does_not_warn_and_does_not_raise():
    message, written = _run({"error": "invalid token"}, status_code=401)
    assert message is None
    assert written == ""


def test_a_broken_panel_response_does_not_stop_startup():
    def handler(_request):
        return httpx.Response(200, content=b"not json at all")

    stream = io.StringIO()
    assert warn_if_panel_is_old(
        _CONFIG, transport=httpx.MockTransport(handler), stream=stream
    ) is None
    assert stream.getvalue() == ""


# --- security advisory GHSA-pj7c-m9g4-2gr6 -------------------------------------
# Affected: >= 1.2.0 and <= 1.9.0. Patched: 1.10.0.

_ADVISORY = "GHSA-pj7c-m9g4-2gr6"


@pytest.mark.parametrize(
    "affected", ["1.2.0", "v1.2.0", "1.2", "1.5.3", "1.9.0", "V1.9.0", " 1.9.0 ", "1.9.0+build7"]
)
def test_an_affected_panel_gets_the_security_warning(affected):
    message = security_warning_for(affected)
    assert message is not None
    assert _ADVISORY in message


@pytest.mark.parametrize(
    "unaffected",
    ["1.1.9", "1.1.0", "1.0.3", "0.9.0", "1.10.0", "v1.10.0", "1.10", "1.10.1", "1.11.0", "2.0.0"],
)
def test_a_panel_outside_the_affected_range_gets_no_security_warning(unaffected):
    """1.10.0 must not compare as text, where "1.10.0" < "1.9.0"."""
    assert security_warning_for(unaffected) is None


@pytest.mark.parametrize("value", ["unknown", "", "   ", None, "abc", "nightly-abc123", 19])
def test_no_usable_version_means_no_security_warning(value):
    """Nothing was checked, so no vulnerability is claimed."""
    assert security_warning_for(value) is None


def test_the_security_warning_says_what_to_do():
    message = security_warning_for("1.9.0")
    assert "1.9.0" in message                  # what they have
    assert "1.10.0" in message                 # the patched release
    lowered = message.lower()
    assert "upgrade" in lowered
    assert "revoke" in lowered and "manage" in lowered
    assert "Starting anyway" in message
    assert "\n" not in message.strip()         # one line


def test_an_affected_panel_warns_once_at_startup_and_still_starts():
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, json={"panel_version": "1.9.0"})

    stream = io.StringIO()
    message = warn_if_panel_is_old(
        _CONFIG, transport=httpx.MockTransport(handler), stream=stream
    )

    written = stream.getvalue()
    assert message is not None and _ADVISORY in message
    assert written.count(_ADVISORY) == 1
    assert written.strip().count("\n") == 0
    assert _CONFIG.token not in written
    assert len(requests) == 1                  # the existing single probe, no second call


@pytest.mark.parametrize("version", ["1.10.0", "1.1.0", "9.9.9", "unknown"])
def test_startup_writes_no_security_warning_outside_the_range(version):
    message, written = _run({"panel_version": version})
    assert message is None
    assert written == ""


def test_a_panel_below_the_skew_marker_gets_only_the_skew_warning():
    """1.0.3 predates the advisory's range; it must not be told it is affected."""
    message, written = _run({"panel_version": "1.0.3"})
    assert message is not None
    assert _ADVISORY not in written
    assert written.count("fabricator-mcp:") == 1
