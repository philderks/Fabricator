"""Plugin-aware Modrinth search route + facet-list resolve."""
from __future__ import annotations

from unittest.mock import patch


def test_search_defaults_to_mod_project_type(client, tmp_servers_root):
    with patch("backend.modrinth.routes.modrinth_client.search") as mock_search:
        mock_search.return_value = {"hits": []}
        resp = client.get("/api/modrinth/search?query=sodium&loader=fabric")
    assert resp.status_code == 200
    assert mock_search.call_args.kwargs["project_type"] == "mod"


def test_search_accepts_plugin_project_type(client, tmp_servers_root):
    with patch("backend.modrinth.routes.modrinth_client.search") as mock_search:
        mock_search.return_value = {"hits": []}
        resp = client.get(
            "/api/modrinth/search?query=essentials&loader=&project_type=plugin"
        )
    assert resp.status_code == 200
    assert mock_search.call_args.kwargs["project_type"] == "plugin"


def test_search_rejects_bogus_project_type(client, tmp_servers_root):
    """A bad project_type must fall back to 'mod', never reshape the facet."""
    with patch("backend.modrinth.routes.modrinth_client.search") as mock_search:
        mock_search.return_value = {"hits": []}
        resp = client.get(
            "/api/modrinth/search?query=x&project_type=datapack"
        )
    assert resp.status_code == 200
    assert mock_search.call_args.kwargs["project_type"] == "mod"


def test_resolve_version_accepts_loader_facet_chain(client, tmp_servers_root):
    """The dependency precheck resolves against the plugin facet chain."""
    with patch(
        "backend.modrinth.routes.modrinth_client.resolve_project_version"
    ) as mock_resolve:
        mock_resolve.return_value = {"version": {"dependencies": []}, "download_url": "u"}
        resp = client.get(
            "/api/modrinth/project/SOMEPLUGIN/resolve-version"
            "?mc_version=1.21.4&loaders=paper,spigot,bukkit"
        )
    assert resp.status_code == 200
    assert mock_resolve.call_args.kwargs["loaders"] == ["paper", "spigot", "bukkit"]


def test_resolve_version_single_loader_still_works(client, tmp_servers_root):
    with patch(
        "backend.modrinth.routes.modrinth_client.resolve_project_version"
    ) as mock_resolve:
        mock_resolve.return_value = {"version": {"dependencies": []}, "download_url": "u"}
        resp = client.get(
            "/api/modrinth/project/SOMEMOD/resolve-version?mc_version=1.21.4&loader=fabric"
        )
    assert resp.status_code == 200
    assert mock_resolve.call_args.kwargs["loader"] == "fabric"
    assert mock_resolve.call_args.kwargs["loaders"] is None


def test_version_list_accepts_comma_joined_facets(client, tmp_servers_root):
    """The version picker sends a plugin facet chain as one query value."""
    with patch(
        "backend.modrinth.routes.modrinth_client.get_project_versions"
    ) as mock_versions:
        mock_versions.return_value = [{"id": "v1"}]
        resp = client.get(
            "/api/modrinth/mod/SOMEPLUGIN/versions"
            "?loaders=paper,spigot,bukkit&game_versions=1.21.4,1.20.6"
        )
    assert resp.status_code == 200
    assert resp.get_json() == [{"id": "v1"}]
    assert mock_versions.call_args.kwargs["loaders"] == ["paper", "spigot", "bukkit"]
    assert mock_versions.call_args.kwargs["game_versions"] == ["1.21.4", "1.20.6"]


def test_project_version_list_accepts_comma_joined_loaders(client, tmp_servers_root):
    with patch(
        "backend.modrinth.routes.modrinth_client.get_project_versions"
    ) as mock_versions:
        mock_versions.return_value = []
        resp = client.get(
            "/api/modrinth/project/SOMEPLUGIN/versions?loaders=paper,spigot,bukkit"
        )
    assert resp.status_code == 200
    assert mock_versions.call_args.kwargs["loaders"] == ["paper", "spigot", "bukkit"]


def test_version_list_keeps_repeated_loaders(client, tmp_servers_root):
    with patch(
        "backend.modrinth.routes.modrinth_client.get_project_versions"
    ) as mock_versions:
        mock_versions.return_value = []
        resp = client.get(
            "/api/modrinth/mod/SOMEPLUGIN/versions?loaders=paper&loaders=bukkit"
        )
    assert resp.status_code == 200
    assert mock_versions.call_args.kwargs["loaders"] == ["paper", "bukkit"]


def test_install_uses_server_loader_facets_for_paper(client, tmp_servers_root):
    """A Paper server resolves plugins against the paper/spigot/bukkit chain."""
    from backend.server import storage

    server = storage.create_server({
        "name": "Pap",
        "version": "1.21.4",
        "loader": "paper",
        "port": 25599,
        "installPath": "srv-paper",
        "memory": 4,
    })

    with patch(
        "backend.modrinth.routes.modrinth_client.get_project_download_url"
    ) as mock_resolve, patch(
        "backend.modrinth.routes.modrinth_client.download_mod"
    ) as mock_download:
        mock_resolve.return_value = {
            "url": "https://example.invalid/plugin.jar",
            "hashes": {},
        }
        mock_download.return_value = type("P", (), {"name": "plugin.jar"})()
        resp = client.post(
            "/api/modrinth/mod/SOMEPLUGIN/install",
            json={
                "server_id": server["id"],
                "mc_version": "1.21.4",
                "loader": "paper",
            },
        )

    assert resp.status_code == 200, resp.get_json()
    assert mock_resolve.call_args.kwargs["loaders"] == ["paper", "spigot", "bukkit"]
    # Plugin jars land in plugins/, not mods/.
    target_folder = mock_download.call_args.args[1]
    assert target_folder.name == "plugins"
