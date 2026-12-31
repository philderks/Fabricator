"""User-facing Bedrock diagnostics: explanations, safe fixes, no secrets."""
from __future__ import annotations

from backend.bedrock import diagnostics, service


def _state(**overrides):
    base = {
        "enabled": True,
        "address": "example.wdn.gg:19132",
        "raknet_address": "example.tun.ply.gg:12345",
        "server_running": False,
    }
    base.update(overrides)
    return base


def _wire(monkeypatch, tmp_path, state, *, wsl=False, ips=None, checks="true"):
    plugins = tmp_path / "plugins"
    plugins.mkdir(exist_ok=True)
    config = diagnostics.service._config_path(plugins)
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text("advanced:\n  nxs:\n    connection-checks: true\n", encoding="utf-8")

    monkeypatch.setattr(diagnostics.service, "get_state", lambda server: state)
    monkeypatch.setattr(diagnostics.service, "_plugins_dir", lambda server: plugins)
    monkeypatch.setattr(diagnostics.config_patch, "read_value", lambda path, key: checks)
    monkeypatch.setattr(diagnostics, "_is_wsl", lambda: wsl)
    monkeypatch.setattr(diagnostics, "_local_ipv4s", lambda: ips or [])
    return plugins


def test_healthy_setup_has_one_positive_check(monkeypatch, tmp_path):
    _wire(monkeypatch, tmp_path, _state(), wsl=False)
    (tmp_path / "server.properties").write_text(
        "enforce-secure-profile=false\n", encoding="utf-8"
    )

    report = diagnostics.collect({"id": "srv_1"})

    assert report["healthy"] is True
    assert report["issues"] == 0
    assert [entry["id"] for entry in report["checks"]] == ["all_good"]


def test_missing_secure_profile_is_a_fixable_problem(monkeypatch, tmp_path):
    _wire(monkeypatch, tmp_path, _state())
    (tmp_path / "server.properties").write_text("motd=Hello\n", encoding="utf-8")

    report = diagnostics.collect({"id": "srv_1"})
    check = next(entry for entry in report["checks"] if entry["id"] == "secure_profile")

    assert check["status"] == "error"
    assert check["fix"]["id"] == "secure_profile"
    assert report["healthy"] is False


def test_connection_checks_and_wsl_nat_are_explained(monkeypatch, tmp_path):
    _wire(
        monkeypatch,
        tmp_path,
        _state(address=None, raknet_address=None),
        wsl=True,
        ips=["172.31.14.2"],
        checks="false",
    )
    (tmp_path / "server.properties").write_text(
        "enforce-secure-profile=false\n", encoding="utf-8"
    )

    report = diagnostics.collect({"id": "srv_1"})
    by_id = {entry["id"]: entry for entry in report["checks"]}

    assert by_id["connection_checks"]["fix"]["id"] == "repatch"
    assert by_id["warden_registration"]["status"] == "warn"
    assert by_id["raknet_tunnel"]["fix"]["id"] == "enable"
    assert by_id["wsl_network"]["fix"]["id"] == "network"
    assert "signals" in by_id["wsl_network"]["detail"]
    assert report["issues"] >= 4


def test_mirrored_wsl_explains_the_udp_caveat(monkeypatch, tmp_path):
    _wire(monkeypatch, tmp_path, _state(), wsl=True, ips=["192.168.178.59"])
    (tmp_path / "server.properties").write_text(
        "enforce-secure-profile=false\n", encoding="utf-8"
    )

    report = diagnostics.collect({"id": "srv_1"})
    check = next(entry for entry in report["checks"] if entry["id"] == "wsl_network")

    assert check["status"] == "info"
    assert "RakNet" in check["detail"]
    assert report["healthy"] is True


def test_report_never_contains_secrets(monkeypatch, tmp_path):
    state = _state()
    state["claim_url"] = "https://warden.example/claim/topsecret-token"
    state["ticket"] = "private-key-material"
    _wire(monkeypatch, tmp_path, state)
    (tmp_path / "server.properties").write_text(
        "enforce-secure-profile=false\n", encoding="utf-8"
    )

    serialized = repr(diagnostics.collect({"id": "srv_1"}))

    assert "topsecret-token" not in serialized
    assert "private-key-material" not in serialized


def test_secure_profile_fix_writes_the_property(monkeypatch, tmp_path):
    plugins = _wire(monkeypatch, tmp_path, _state())
    props = tmp_path / "server.properties"
    props.write_text("enforce-secure-profile=true\n", encoding="utf-8")

    result = diagnostics.apply_fix({"id": "srv_1"}, "secure_profile")

    assert result["success"] is True
    assert result["changed"] is True
    assert "enforce-secure-profile=false" in props.read_text(encoding="utf-8")
    assert plugins.is_dir()


def test_network_fix_is_manual_and_prints_only_the_command(monkeypatch, tmp_path):
    _wire(monkeypatch, tmp_path, _state())

    result = diagnostics.apply_fix({"id": "srv_1"}, "network")

    assert result["manual"] is True
    assert "Set-NetFirewallHyperVVMSetting" in result["message"]
    assert diagnostics.NETWORK_FIX_COMMAND in result["message"]


def test_unknown_fix_is_reported(monkeypatch, tmp_path):
    _wire(monkeypatch, tmp_path, _state())

    result = diagnostics.apply_fix({"id": "srv_1"}, "delete-everything")

    assert result["success"] is False
    assert "Unknown fix" in result["message"]


def test_repatch_uses_the_servers_ports(monkeypatch, tmp_path):
    plugins = _wire(monkeypatch, tmp_path, _state())
    captured = {}

    def fake_patch(path, *, raknet_port, nether_port):
        captured.update(path=path, raknet=raknet_port, nether=nether_port)

    monkeypatch.setattr(diagnostics.config_patch, "patch_geyser_config", fake_patch)

    result = diagnostics.apply_fix(
        {"id": "srv_1", service.PORT_KEY: 19140, service.NETHER_PORT_KEY: 19141},
        "repatch",
    )

    assert result["success"] is True
    assert captured == {
        "path": diagnostics.service._config_path(plugins),
        "raknet": 19140,
        "nether": 19141,
    }
