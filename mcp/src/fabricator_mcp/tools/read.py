"""The read tools: everything that answers a question without changing anything.

These are reachable with a ``read`` token, which is the recommended default. A
read token cannot alter the server, so an instruction that arrives through a log
line (see the injection notes in the docs) has nothing to act on.
"""
from __future__ import annotations

from typing import Any

from fabricator_mcp.client import PanelClient
from fabricator_mcp.errors import (
    PanelError,
    PanelMethodNotAllowedError,
    PanelRouteNotFoundError,
    PanelTokenGateError,
)
from fabricator_mcp.projection import (
    clamp,
    drop_empty,
    merge_hash_identification,
    project_log_lines,
    project_mod_entry,
    project_server,
    project_snapshot,
    project_version_metadata,
)

DEFAULT_LOG_LIMIT = 200
DEFAULT_SEARCH_LIMIT = 10
DEFAULT_VERSION_LIMIT = 20
MAX_METADATA_VERSIONS = 100

#: Said once, on every mods listing, because it is the one thing the listing
#: cannot show you.
MODS_LISTING_NOTE = (
    "Only jars directly in the mods folder are listed. A jar inside a subfolder "
    "is not visible here and must be managed through the panel UI."
)

#: The native updates route omits jars without saying why.
UPDATES_NOTE = (
    "A jar missing from this list is not proven up to date. It may be current, "
    "pinned to a chosen version, unknown to Modrinth, or have no compatible build "
    "for this server's Minecraft version and loader."
)


def _require(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} is required")
    text = value.strip()
    if "/" in text or "\\" in text:
        raise ValueError(f"{field} must not contain a path separator")
    return text


async def list_servers(client: PanelClient) -> dict[str, Any]:
    payload = await client.get("/api/servers")
    servers = payload if isinstance(payload, list) else []
    return {"servers": [project_server(record) for record in servers]}


async def get_server(client: PanelClient, server_id: str) -> dict[str, Any]:
    server_id = _require(server_id, "server_id")
    return project_server(await client.get(f"/api/servers/{server_id}"))


async def read_server_logs(
    client: PanelClient, server_id: str, limit: int = DEFAULT_LOG_LIMIT
) -> dict[str, Any]:
    server_id = _require(server_id, "server_id")
    limit = clamp(limit, 1, 1000, DEFAULT_LOG_LIMIT)
    payload = await client.get(f"/api/servers/{server_id}/logs", params={"limit": limit})
    return project_log_lines(payload, limit)


async def list_installed_mods(
    client: PanelClient, server_id: str, identify: bool = False
) -> dict[str, Any]:
    server_id = _require(server_id, "server_id")
    payload = await client.get(f"/api/servers/{server_id}/mods")
    entries = payload if isinstance(payload, list) else []
    mods = [project_mod_entry(entry) for entry in entries]

    result: dict[str, Any] = {
        "mods": mods,
        "identified": False,
        "note": MODS_LISTING_NOTE,
    }
    if not identify:
        return result

    try:
        resolved = await client.get(
            f"/api/modrinth/servers/{server_id}/resolve-installed"
        )
    except PanelError as exc:
        # Partial success is reported, never silently dropped: the list is still
        # useful, the caller just knows identification did not happen.
        result["identificationError"] = str(exc)
        return result

    payload_map = resolved.get("resolved") if isinstance(resolved, dict) else None
    result["mods"] = merge_hash_identification(mods, payload_map)
    result["identified"] = True
    return result


async def check_resource_usage(client: PanelClient, server_id: str) -> dict[str, Any]:
    server_id = _require(server_id, "server_id")
    server = await client.get(f"/api/servers/{server_id}/metrics")
    host = await client.get("/api/metrics/system")
    server = server if isinstance(server, dict) else {}
    host = host if isinstance(host, dict) else {}
    cpu = host.get("cpu") or {}
    memory = host.get("memory") or {}
    return drop_empty({
        "server": drop_empty({
            "status": server.get("status"),
            "ram": server.get("ram"),
            "pid": server.get("pid"),
        }),
        "host": drop_empty({
            "cpuPercent": cpu.get("percent"),
            "memoryPercent": memory.get("percent"),
            "memoryTotalBytes": memory.get("totalBytes"),
            "memoryUsedBytes": memory.get("usedBytes"),
        }),
    })


async def check_java(
    client: PanelClient, mc_version: str | None = None, loader: str | None = None
) -> dict[str, Any]:
    # loader lets the panel apply the target loader's maximum Java major.
    params = {k: v for k, v in (("mc_version", mc_version), ("loader", loader)) if v} or None
    status = await client.get("/api/java/status", params=params)
    installed = await client.get("/api/java/installed")
    status = status if isinstance(status, dict) else {}
    installed = installed if isinstance(installed, dict) else {}
    managed = installed.get("managed") or []
    return drop_empty({
        "requiredMajor": status.get("required_java"),
        "detectedMajor": status.get("detected_major"),
        "installed": status.get("installed"),
        "meetsRequirement": status.get("meets_requirement"),
        "enforcementSkipped": status.get("java_enforcement_skipped"),
        "managedMajors": [
            entry.get("major") for entry in managed if isinstance(entry, dict)
        ],
    })


async def list_loader_game_versions(client: PanelClient, loader: str) -> dict[str, Any]:
    """List stable Minecraft versions a Fabricator loader can install."""
    loader = _require(loader, "loader").lower()
    payload = await client.get(f"/api/loaders/{loader}/versions/game")
    versions = payload if isinstance(payload, list) else []
    return {
        "loader": loader,
        "minecraftVersions": [
            projected for version in versions[:MAX_METADATA_VERSIONS]
            if (projected := project_version_metadata(version))
        ],
    }


async def list_loader_versions(
    client: PanelClient, loader: str, mc_version: str | None = None
) -> dict[str, Any]:
    """List loader builds, optionally narrowed to one Minecraft version."""
    loader = _require(loader, "loader").lower()
    version = mc_version.strip() if isinstance(mc_version, str) and mc_version.strip() else None
    payload = await client.get(
        f"/api/loaders/{loader}/versions/loader",
        params={"mc_version": version},
    )
    versions = payload if isinstance(payload, list) else []
    return drop_empty({
        "loader": loader,
        "minecraftVersion": version,
        "versions": [
            projected for item in versions[:MAX_METADATA_VERSIONS]
            if (projected := project_version_metadata(item))
        ],
    })


async def get_backup_status(client: PanelClient, server_id: str) -> dict[str, Any]:
    """Show whether this server has usable backups and when one is next scheduled."""
    server_id = _require(server_id, "server_id")
    payload = await client.get(f"/api/servers/{server_id}/backup-summary")
    payload = payload if isinstance(payload, dict) else {}
    next_run = payload.get("next_run")
    next_run = next_run if isinstance(next_run, dict) else {}
    return drop_empty({
        "totalSnapshots": payload.get("total_snapshots"),
        "totalSizeBytes": payload.get("total_size_bytes"),
        "lastSnapshot": project_snapshot(payload.get("last_snapshot")),
        "nextRun": drop_empty({
            "configId": next_run.get("config_id"),
            "configName": next_run.get("config_name"),
            "nextRunTime": next_run.get("next_run_time"),
        }),
        "configsCount": payload.get("configs_count"),
    })


async def list_snapshots(client: PanelClient, server_id: str) -> dict[str, Any]:
    """List backup snapshots for recovery inspection; restore remains panel-UI only."""
    server_id = _require(server_id, "server_id")
    payload = await client.get(f"/api/servers/{server_id}/snapshots")
    snapshots = payload if isinstance(payload, list) else []
    return {"snapshots": [project_snapshot(snapshot) for snapshot in snapshots if isinstance(snapshot, dict)]}


async def get_install_progress(client: PanelClient, server_id: str) -> dict[str, Any]:
    server_id = _require(server_id, "server_id")
    payload = await client.get(f"/api/servers/{server_id}/install/progress")
    payload = payload if isinstance(payload, dict) else {}
    return drop_empty({
        "active": payload.get("active"),
        "phase": payload.get("phase"),
        "kind": payload.get("kind"),
        "error": payload.get("error"),
        "bytesDone": payload.get("bytes_done"),
        "bytesTotal": payload.get("bytes_total"),
        "updatedAt": payload.get("updated_at"),
    })


async def search_modpacks(client: PanelClient, query: str, mc_version: str | None = None, loader: str | None = None, limit: int = DEFAULT_SEARCH_LIMIT) -> dict[str, Any]:
    """Search the catalog only; installing modpacks remains intentionally unavailable."""
    if not isinstance(query, str) or not query.strip():
        raise ValueError("query is required")
    payload = await client.get("/api/modrinth/modpacks/search", params={"query": query.strip()[:128], "mc_version": mc_version, "loader": loader, "limit": clamp(limit, 1, 50, DEFAULT_SEARCH_LIMIT)})
    hits = payload.get("hits") if isinstance(payload, dict) else []
    hits = hits if isinstance(hits, list) else []
    return {"results": [drop_empty({"projectId": h.get("project_id"), "slug": h.get("slug"), "title": h.get("title"), "description": h.get("description"), "downloads": h.get("downloads")}) for h in hits if isinstance(h, dict)]}


async def get_mod_version(client: PanelClient, version_id: str) -> dict[str, Any]:
    version_id = _require(version_id, "version_id")
    payload = await client.get(f"/api/modrinth/version/{version_id}")
    payload = payload if isinstance(payload, dict) else {}
    return drop_empty({"versionId": payload.get("id"), "projectId": payload.get("project_id"), "versionNumber": payload.get("version_number"), "gameVersions": payload.get("game_versions"), "loaders": payload.get("loaders"), "name": payload.get("name")})


async def check_mods_compatibility(client: PanelClient, project_ids: list[str], mc_version: str, loader: str | None = None) -> dict[str, Any]:
    if not isinstance(project_ids, list) or not project_ids:
        raise ValueError("project_ids is required")
    if not isinstance(mc_version, str) or not mc_version.strip():
        raise ValueError("mc_version is required")
    results = []
    for project_id in project_ids[:25]:
        project_id = _require(project_id, "project_id")
        result = await check_mod_compatibility(client, project_id, mc_version, loader)
        results.append({"projectId": project_id, **result})
    return {"minecraftVersion": mc_version.strip(), "loader": loader, "results": results, "truncated": len(project_ids) > 25}


def _project_dependencies(payload: dict[str, Any]) -> list[dict[str, Any]]:
    dependencies = payload.get("dependencies")
    if not isinstance(dependencies, list):
        # An unreadable answer must not read as "nothing missing".
        raise PanelError("The panel returned a malformed dependency list.")
    return [
        drop_empty({"projectId": d.get("projectId"), "slug": d.get("slug"), "title": d.get("title")})
        for d in dependencies
        if isinstance(d, dict)
    ]


async def check_missing_dependencies(
    client: PanelClient, server_id: str, project_id: str
) -> dict[str, Any]:
    """Required dependencies installing project_id would add that the server lacks."""
    server_id = _require(server_id, "server_id")
    project_id = _require(project_id, "project_id")
    payload = await client.get(
        f"/api/modrinth/servers/{server_id}/project/{project_id}/missing-dependencies"
    )
    if not isinstance(payload, dict):
        raise PanelError("The panel returned a malformed missing-dependencies answer.")
    return {"projectId": project_id, "dependencies": _project_dependencies(payload)}


async def check_installed_mod_updates(client: PanelClient, server_id: str) -> dict[str, Any]:
    server_id = _require(server_id, "server_id")
    try:
        payload = await client.get(f"/api/modrinth/servers/{server_id}/updates")
    except (PanelTokenGateError, PanelRouteNotFoundError, PanelMethodNotAllowedError):
        # FALLBACK: an older panel without the bulk route (token gate 403, route
        # 404, or 405). Resource 404s, scope/auth failures and outages propagate.
        return await _legacy_mod_updates(client, server_id)
    updates = payload.get("updates") if isinstance(payload, dict) else None
    if not isinstance(updates, dict):
        raise PanelError("The panel returned a malformed updates answer.")
    dependencies = _project_dependencies(payload)
    server = await client.get(f"/api/servers/{server_id}")
    server = server if isinstance(server, dict) else {}
    mods = [
        drop_empty({
            "filename": filename,
            "projectId": entry.get("projectId"),
            "candidateVersionId": entry.get("versionId"),
            "candidateVersionNumber": entry.get("versionNumber"),
            # The panel lists a jar when the latest compatible file differs from
            # the local one; that is a candidate, not a proven newer release.
            "state": "different-compatible-version",
        })
        for filename, entry in updates.items()
        if isinstance(entry, dict)
    ]
    return {
        "minecraftVersion": server.get("version"),
        "loader": server.get("loader"),
        "mods": mods,
        "dependencies": dependencies,
        "source": "panel-updates",
        "truncated": False,
        "note": UPDATES_NOTE,
    }


async def _legacy_mod_updates(client: PanelClient, server_id: str) -> dict[str, Any]:
    server = await client.get(f"/api/servers/{server_id}")
    server = server if isinstance(server, dict) else {}
    listing = await list_installed_mods(client, server_id, identify=True)
    version, loader = server.get("version"), server.get("loader")
    results, unidentified, seen = [], [], set()
    for mod in listing.get("mods", [])[:25]:
        if not isinstance(mod, dict):
            continue
        project_id = mod.get("projectId")
        if not project_id:
            unidentified.append({"name": mod.get("name")})
            continue
        if project_id in seen:
            continue
        seen.add(project_id)
        if not version:
            continue
        compatible = await check_mod_compatibility(client, project_id, version, loader)
        target = compatible.get("versionId")
        if not compatible.get("compatible"):
            state = "no-compatible-version"
        elif target == mod.get("versionId"):
            state = "current-for-target"
        else:
            # A different compatible version is only a candidate; it may not be newer.
            state = "different-compatible-version"
        results.append(drop_empty({
            "projectId": project_id,
            "currentVersionId": mod.get("versionId"),
            "currentVersionNumber": mod.get("versionNumber"),
            "candidateVersionId": target,
            "candidateVersionNumber": compatible.get("versionNumber"),
            "state": state,
            "compatible": compatible.get("compatible"),
        }))
    return {
        "minecraftVersion": version,
        "loader": loader,
        "mods": results,
        "unidentified": unidentified,
        "identified": listing.get("identified", False),
        "source": "legacy",
        "truncated": len(listing.get("mods", [])) > 25,
    }


async def get_server_runtime_diagnostics(client: PanelClient, server_id: str) -> dict[str, Any]:
    server_id = _require(server_id, "server_id")
    java, install = await client.get(f"/api/servers/{server_id}/java-status"), await client.get(f"/api/servers/{server_id}/install/progress")
    java, install = (java if isinstance(java, dict) else {}), (install if isinstance(install, dict) else {})
    return drop_empty({"requiredMajor": java.get("required_java"), "detectedMajor": java.get("detected_java"), "meetsRequirement": java.get("meets_requirement"), "enforcementSkipped": java.get("java_enforcement_skipped"), "install": drop_empty({"active": install.get("active"), "phase": install.get("phase"), "error": install.get("error"), "updatedAt": install.get("updated_at")})})


async def list_backup_configs(client: PanelClient, server_id: str) -> dict[str, Any]:
    server_id = _require(server_id, "server_id")
    payload = await client.get(f"/api/servers/{server_id}/backup-configs")
    configs = payload if isinstance(payload, list) else []
    return {"configs": [drop_empty({"id": c.get("id"), "name": c.get("name"), "enabled": c.get("enabled"), "schedule": c.get("schedule"), "retention": c.get("retention"), "nextRunTime": c.get("next_run_time")}) for c in configs if isinstance(c, dict)]}


#: What the panel reports when it has no release marker to read — a source
#: checkout has no .fabricator_version, only a built release does.
_UNKNOWN_VERSION = "unknown"


async def check_panel(client: PanelClient) -> dict[str, Any]:
    health = await client.get("/api/health")
    status = await client.get("/api/auth/status")
    health = health if isinstance(health, dict) else {}
    status = status if isinstance(status, dict) else {}

    result = drop_empty({
        "reachable": bool(health.get("healthy")),
        "authOk": True,  # the gate let this request through
        "managed": status.get("managed"),
        "needsSetup": status.get("needs_setup"),
    })

    # Only report a version when there is one. The panel answers "unknown" from
    # a source checkout, and older panels omit the field entirely; passing
    # either through as panelVersion reads like a version that was checked, and
    # nothing was checked. Say so instead of implying otherwise.
    raw = status.get("panel_version")
    version = raw.strip() if isinstance(raw, str) else ""
    if version and version.lower() != _UNKNOWN_VERSION:
        result["panelVersion"] = version
    else:
        result["panelVersionKnown"] = False
        result["panelVersionNote"] = (
            "This panel did not report a version, so no version check was made. "
            "A panel running from a source checkout reports none; a released "
            "build does."
        )
    return result


async def search_modrinth(
    client: PanelClient,
    query: str,
    mc_version: str | None = None,
    loader: str | None = None,
    limit: int = DEFAULT_SEARCH_LIMIT,
    project_type: str = "mod",
) -> dict[str, Any]:
    if not isinstance(query, str) or not query.strip():
        raise ValueError("query is required")
    if project_type not in ("mod", "plugin"):
        raise ValueError("project_type must be 'mod' or 'plugin'")
    payload = await client.get(
        "/api/modrinth/search",
        params={
            "query": query.strip()[:128],
            "mc_version": mc_version,
            "loader": loader,
            "limit": clamp(limit, 1, 50, DEFAULT_SEARCH_LIMIT),
            "project_type": project_type,
        },
    )
    hits = payload.get("hits") if isinstance(payload, dict) else payload
    hits = hits if isinstance(hits, list) else []
    return {
        "results": [
            drop_empty({
                "projectId": hit.get("project_id"),
                "slug": hit.get("slug"),
                "title": hit.get("title"),
                "description": hit.get("description"),
                "downloads": hit.get("downloads"),
            })
            for hit in hits
            if isinstance(hit, dict)
        ]
    }


async def get_mod_info(
    client: PanelClient, project_id: str, limit: int = DEFAULT_VERSION_LIMIT
) -> dict[str, Any]:
    project_id = _require(project_id, "project_id")
    project = await client.get(f"/api/modrinth/project/{project_id}")
    versions = await client.get(f"/api/modrinth/project/{project_id}/versions")
    project = project if isinstance(project, dict) else {}
    versions = versions if isinstance(versions, list) else []
    ceiling = clamp(limit, 1, 100, DEFAULT_VERSION_LIMIT)
    return drop_empty({
        "projectId": project.get("id"),
        "slug": project.get("slug"),
        "title": project.get("title"),
        "description": project.get("description"),
        "versions": [
            drop_empty({
                "versionId": version.get("id"),
                "versionNumber": version.get("version_number"),
                "gameVersions": version.get("game_versions"),
                "loaders": version.get("loaders"),
            })
            for version in versions[:ceiling]
            if isinstance(version, dict)
        ],
    })


async def check_mod_compatibility(
    client: PanelClient,
    project_id: str,
    mc_version: str,
    loader: str | None = None,
    loaders: tuple[str, ...] | None = None,
) -> dict[str, Any]:
    """``loaders`` widens the match to several loader tags; panels without it use ``loader``."""
    project_id = _require(project_id, "project_id")
    if not isinstance(mc_version, str) or not mc_version.strip():
        raise ValueError("mc_version is required")
    try:
        payload = await client.get(
            f"/api/modrinth/project/{project_id}/resolve-version",
            params={
                "mc_version": mc_version.strip(),
                "loader": loader,
                "loaders": ",".join(loaders) if loaders else None,
            },
        )
    except PanelError as exc:
        # "No suitable version found" is a 404, and it is the answer, not a fault.
        if "no suitable version" in str(exc).lower():
            return {
                "compatible": False,
                "reason": f"Modrinth has no build of {project_id} for {mc_version}"
                + (f" on {loader}" if loader else ""),
            }
        raise
    payload = payload if isinstance(payload, dict) else {}
    version = payload.get("version") or {}
    return drop_empty({
        "compatible": True,
        "versionId": version.get("id") if isinstance(version, dict) else None,
        "versionNumber": version.get("version_number") if isinstance(version, dict) else None,
        "versionType": version.get("version_type") if isinstance(version, dict) else None,
    })
