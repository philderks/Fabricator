"""User-facing health checks for Bedrock crossplay.

The crossplay setup spans four moving parts (Java server properties, Geyser
config, Warden signaling and a playit RakNet tunnel). When a join fails, the
useful answer is rarely "crossplay is enabled" — it is *which* of those parts
is missing. This module turns that state into a small list of checks with a
status, a plain-language explanation and, where possible, a one-click fix.

It deliberately lives in its own module: the checks only read state owned by
``service``/``config_patch``, so upstream updates never have to touch it.
"""
from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Optional

from . import config_patch, service

# Statuses, ordered by how loudly the UI should show them.
OK = "ok"
WARN = "warn"
ERROR = "error"
INFO = "info"

# The WSL Hyper-V firewall diameter that owns WSL2's mirrored networking.
# Quoted verbatim so the string can be shown to the user for manual repair.
HYPER_V_FIREWALL_ID = "{40E0AC32-46A5-438A-A0B2-2B479E8F2E90}"
NETWORK_FIX_COMMAND = (
    "Set-NetFirewallHyperVVMSetting "
    f"-Name '{HYPER_V_FIREWALL_ID}' -DefaultInboundAction Allow"
)

# WSL's NAT range. Mirrored mode additionally carries the Windows host's LAN
# address (192.168.x / 10.x), which is what makes NetherNet reachable from a
# phone on the same WLAN.
_WSL_NAT_PREFIXES = ("172.16.", "172.17.", "172.18.", "172.19.", "172.2",
                     "172.30.", "172.31.")


def _is_wsl() -> bool:
    try:
        version = Path("/proc/version").read_text(encoding="utf-8").lower()
    except OSError:
        return False
    return "microsoft" in version or "wsl" in version


def _local_ipv4s() -> list[str]:
    """Best-effort list of local IPv4 addresses, without an external dependency."""
    try:
        output = subprocess.run(
            ["ip", "-4", "-o", "addr", "show"],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    addresses: list[str] = []
    for line in output.splitlines():
        fields = line.split()
        if len(fields) >= 4:
            addresses.append(fields[3].split("/", 1)[0])
    return addresses


def _secure_profile_ok(plugins_dir: Optional[Path]) -> Optional[bool]:
    """``True`` when chat is open, ``False`` when it blocks Floodgate.

    ``server.properties`` lives one level above ``plugins/``. A missing key
    means vanilla's default (``true``), so it is reported as a fixable problem
    even before Geyser has written the file for the first time.
    """
    if plugins_dir is None:
        return None
    path = Path(plugins_dir).parent / "server.properties"
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    for line in lines:
        key, separator, value = line.partition("=")
        if separator and key.strip() == service._SECURE_PROFILE_KEY:
            return value.strip().lower() == "false"
    return False


def _check(
    check_id: str,
    status: str,
    detail: str,
    *,
    title: Optional[str] = None,
    fix: Optional[str] = None,
    fix_label: Optional[str] = None,
) -> dict:
    entry = {
        "id": check_id,
        "status": status,
        "title": title or check_id.replace("_", " ").capitalize(),
        "detail": detail,
        "fix": None,
    }
    if fix:
        entry["fix"] = {"id": fix, "label": fix_label or "Fix"}
    return entry


def collect(server: dict) -> dict:
    """Build the diagnostics payload for one server.

    Never includes claim links, tokens or other secrets — only booleans,
    addresses and fix identifiers the UI can act on.
    """
    state = service.get_state(server)
    plugins_dir = service._plugins_dir(server)
    checks: list[dict] = []

    # ── Crossplay enabled at all? ────────────────────────────────────────────
    if not state.get("enabled"):
        checks.append(_check(
            "crossplay", WARN,
            "Bedrock crossplay is off. Turn it on to install Geyser/Floodgate "
            "and register both transports.",
            title="Crossplay",
            fix="enable", fix_label="Set up crossplay",
        ))

    # ── Bedrock chat needs secure profile off ────────────────────────────────
    secure = _secure_profile_ok(plugins_dir)
    if secure is False:
        checks.append(_check(
            "secure_profile", ERROR,
            "server.properties has enforce-secure-profile=true (or no entry "
            "yet). Bedrock players have no Mojang chat key, so their chat is "
            "dropped and joining can fail.",
            title="Bedrock chat",
            fix="secure_profile", fix_label="Turn it off",
        ))
    elif secure is None:
        checks.append(_check(
            "secure_profile", INFO,
            "server.properties is not readable yet, so the chat setting could "
            "not be checked.",
            title="Bedrock chat",
        ))

    # ── Warden panel visibility ──────────────────────────────────────────────
    config_path = service._config_path(plugins_dir) if plugins_dir is not None else None
    if config_path and config_path.exists():
        if config_patch.read_value(config_path, "advanced.nxs.connection-checks") != "true":
            checks.append(_check(
                "connection_checks", WARN,
                "NXS connection checks are off, so Warden cannot show "
                "reachability information for this server.",
                title="Warden status",
                fix="repatch", fix_label="Re-apply config",
            ))
    elif state.get("enabled"):
        checks.append(_check(
            "connection_checks", ERROR,
            "Geyser's config.yml is missing. Re-run the crossplay setup.",
            title="Warden status",
            fix="enable", fix_label="Re-run setup",
        ))

    # ── Warden signaling address ─────────────────────────────────────────────
    if state.get("enabled") and not state.get("address"):
        checks.append(_check(
            "warden_registration", WARN,
            "Warden has not published a NetherNet address yet. It appears "
            "shortly after the server starts and registers.",
            title="Warden address",
        ))

    # ── RakNet fallback tunnel ───────────────────────────────────────────────
    if state.get("enabled") and not state.get("raknet_address"):
        checks.append(_check(
            "raknet_tunnel", WARN,
            "No RakNet tunnel address. Bedrock 26.40 and older, and clients "
            "that cannot reach NetherNet directly, need this fallback.",
            title="RakNet tunnel",
            fix="enable", fix_label="Re-create tunnel",
        ))

    # ── LAN reachability of the NetherNet media port ─────────────────────────
    # Warden only signals; it never relays game traffic. Under WSL NAT the
    # media candidate is a private 172.x address, which a phone on the WLAN
    # cannot dial. Mirrored networking puts the host's LAN IP on the VM; the
    # Hyper-V firewall must allow inbound traffic for that to be reachable.
    if state.get("enabled") and _is_wsl():
        addresses = _local_ipv4s()
        has_lan_address = any(
            address.startswith(("192.168.", "10.")) for address in addresses
        )
        if not has_lan_address:
            checks.append(_check(
                "wsl_network", WARN,
                "WSL has no LAN address (NAT mode). Warden only signals — it "
                "does not relay game traffic — so a phone on your WLAN cannot "
                "reach the NetherNet port. Add networkingMode=mirrored to "
                ".wslconfig, then restart WSL.",
                title="WSL networking",
                fix="network", fix_label="Show fix instructions",
            ))
        else:
            checks.append(_check(
                "wsl_network", INFO,
                "WSL is in mirrored mode and has a LAN address. Some Windows "
                "builds still do not forward inbound UDP to WSL: if a "
                "NetherNet join stalls, use the RakNet address instead — the "
                "tunnel works from any network.",
                title="WSL networking",
            ))

    # A healthy setup still gets one positive line so the panel is not blank.
    if not checks:
        checks.append(_check(
            "all_good", OK,
            "Crossplay, chat, Warden signaling and the tunnel all look healthy.",
            title="All checks passed",
        ))

    issues = sum(1 for entry in checks if entry["status"] in (ERROR, WARN))
    return {
        "checks": checks,
        "issues": issues,
        "healthy": issues == 0,
        "server_running": state.get("server_running", False),
    }


def apply_fix(server: dict, fix_id: str) -> dict:
    """Run a safe, idempotent fix. Unknown/manual fixes are reported, not guessed."""
    plugins_dir = service._plugins_dir(server)
    if fix_id == "secure_profile":
        if plugins_dir is None:
            return {"success": False, "message": "Server files are not available."}
        changed = service.ensure_secure_profile(plugins_dir)
        return {
            "success": True,
            "changed": changed,
            "message": (
                "Bedrock chat is enabled. Restart the server to apply it."
                if changed else "Bedrock chat was already enabled."
            ),
        }

    if fix_id == "repatch":
        if plugins_dir is None:
            return {"success": False, "message": "Server files are not available."}
        config_path = service._config_path(plugins_dir)
        config_patch.patch_geyser_config(
            config_path,
            raknet_port=int(server.get(service.PORT_KEY, 19132)),
            nether_port=int(server.get(service.NETHER_PORT_KEY, 19133)),
        )
        return {
            "success": True,
            "changed": True,
            "message": "Geyser config re-applied. Restart the server to use it.",
        }

    if fix_id == "enable":
        try:
            state = service.enable(str(server.get("id") or ""), server)
        except service.BedrockError as exc:
            return {"success": False, "message": str(exc)}
        return {
            "success": True,
            "changed": True,
            "message": "Crossplay setup started.",
            "state": state,
        }

    if fix_id == "network":
        return {
            "success": False,
            "manual": True,
            "message": (
                "On Windows, run PowerShell as administrator and execute: "
                f"{NETWORK_FIX_COMMAND}. Then restart WSL with 'wsl --shutdown'."
            ),
        }

    return {"success": False, "message": f"Unknown fix: {fix_id}"}
