"""Route permission buckets for MCP API-token access.

Keyed on ``(METHOD, url_rule.rule)`` — the Flask routing pattern, never the raw
request path — so ``<server_id>`` and friends match. Values:

  * ``"read"``   — reachable by a ``read`` OR a ``manage`` token.
  * ``"manage"`` — reachable by a ``manage`` token only.
  * ``"never"``  — reachable by NO token, either scope. Also covers the
                   ``/api/<path:_>`` catch-all, so an unknown path denies.

The companion test ``tests/test_url_map_bucket_coverage.py`` fails RED if any
``/api/`` rule in the live ``url_map`` is missing here, so a new route cannot
ship unclassified.
"""
from __future__ import annotations

# --- READ: safe for a `read` (or `manage`) token ---------------------------- #
_READ = [
    ("GET", "/api/health"),
    ("GET", "/api/servers"),
    ("GET", "/api/servers/<server_id>"),
    ("GET", "/api/servers/<server_id>/logs"),
    ("GET", "/api/servers/<server_id>/mods"),
    # Server icon (#85). Audited CLEAN: fixed filename in the stored install
    # path, no caller input reaches it, symlinks refused, body is PNG bytes.
    ("GET", "/api/servers/<server_id>/icon"),
    ("GET", "/api/servers/<server_id>/install/progress"),
    ("GET", "/api/servers/<server_id>/java-status"),
    ("GET", "/api/servers/<server_id>/metrics"),
    ("GET", "/api/metrics/system"),
    ("GET", "/api/java/status"),
    ("GET", "/api/java/installed"),
    ("GET", "/api/java/install/progress/<task_id>"),
    ("GET", "/api/loaders/<loader>/versions/game"),
    ("GET", "/api/loaders/<loader>/versions/loader"),
    ("GET", "/api/modrinth/categories"),
    ("GET", "/api/modrinth/game-versions"),
    ("GET", "/api/modrinth/loaders"),
    ("GET", "/api/modrinth/mod/<mod_id>"),
    ("GET", "/api/modrinth/mod/<mod_id>/download-url"),
    ("GET", "/api/modrinth/mod/<mod_id>/versions"),
    ("GET", "/api/modrinth/modpack/install-progress/<server_id>"),
    ("GET", "/api/modrinth/modpacks/search"),
    ("GET", "/api/modrinth/project/<project_id>"),
    ("GET", "/api/modrinth/project/<project_id>/resolve-version"),
    ("GET", "/api/modrinth/project/<project_id>/versions"),
    ("GET", "/api/modrinth/search"),
    ("GET", "/api/modrinth/version/<version_id>"),
    # Identifies the mods folder's jars against Modrinth by content hash.
    # Audited CLEAN: no caller input reaches a path (the folder comes from the
    # stored record), the upstream host is fixed, and the response is bare
    # filenames plus public catalog metadata.
    ("GET", "/api/modrinth/servers/<server_id>/resolve-installed"),
    # Same folder hashing, asking for newer releases instead (#80). Read-only.
    ("GET", "/api/modrinth/servers/<server_id>/updates"),
    # Same folder hashing, against one project's dependency chain. Read-only;
    # project_id only reaches the fixed upstream host, as in resolve-version.
    ("GET", "/api/modrinth/servers/<server_id>/project/<project_id>/missing-dependencies"),
    ("GET", "/api/servers/<server_id>/snapshots"),
    ("GET", "/api/servers/<server_id>/backup-summary"),
    ("GET", "/api/servers/<server_id>/backup-configs"),
    ("GET", "/api/backup-jobs/<job_id>"),
    ("GET", "/api/auth/status"),
]

# --- MANAGE: `manage` token only -------------------------------------------- #
_MANAGE = [
    ("POST", "/api/servers/<server_id>/start"),
    ("POST", "/api/servers/<server_id>/stop"),
    ("POST", "/api/servers/<server_id>/restart"),
    # The optional ``modpack`` body field is rejected for tokens in the route
    # (modpack installs are "never" — overrides can plant an @args_file).
    ("POST", "/api/servers/<server_id>/install"),
    ("POST", "/api/modrinth/mod/<mod_id>/install"),
    ("DELETE", "/api/servers/<server_id>/mods"),
    ("DELETE", "/api/servers/<server_id>/mods/<path:filename>"),
    # Enable/disable (#83). Audited CLEAN: filenames are confined to mods/ by
    # _ensure_child_path and only renamed .jar <-> .jar.disabled in place;
    # no new reach beyond install/delete above. Error text is path-scrubbed.
    ("PATCH", "/api/servers/<server_id>/mods"),
]

# --- NEVER: no token, either scope ------------------------------------------ #
_NEVER = [
    # raw console / file read+write / boot behaviour / delete / create
    ("POST", "/api/servers/<server_id>/console"),
    ("GET", "/api/servers/<server_id>/files"),
    ("GET", "/api/servers/<server_id>/files/content"),
    ("GET", "/api/servers/<server_id>/files/search"),
    ("PUT", "/api/servers/<server_id>/files/content"),
    # File-manager writes (#73). The caller supplies both the bytes and the
    # destination, so this is strictly broader than the content PUT above —
    # planting a jar in mods/ is arbitrary code execution at next start.
    ("POST", "/api/servers/<server_id>/files/upload"),
    ("POST", "/api/servers/<server_id>/files/folder"),
    ("DELETE", "/api/servers/<server_id>/files"),
    ("PUT", "/api/servers/<server_id>/autostart"),
    ("DELETE", "/api/servers/<server_id>"),
    ("POST", "/api/servers"),
    # Import reads (and in place, runs) an arbitrary host folder.
    ("POST", "/api/servers/import"),
    ("POST", "/api/servers/import/inspect"),
    ("PUT", "/api/servers/order"),
    # Server icon (#85): writes server-icon.png into the install path.
    ("PUT", "/api/servers/<server_id>/icon"),
    ("DELETE", "/api/servers/<server_id>/icon"),
    # host-level java
    ("POST", "/api/java/install"),
    ("DELETE", "/api/java/install/<task_id>"),
    ("DELETE", "/api/java/installed/<int:major>"),
    # self-update (status included: part of the update surface)
    ("POST", "/api/system/update"),
    ("GET", "/api/system/update/status"),
    # playit (whole surface)
    ("POST", "/api/playit/start"),
    ("POST", "/api/playit/stop"),
    ("POST", "/api/playit/reset"),
    ("GET", "/api/playit/status"),
    # Bedrock crossplay (Geyser/Floodgate + playit NetherNet). Setup downloads
    # plugins, starts/stops the server and writes the Geyser config; teardown
    # deletes the tunnel. Same class as the playit surface above and the
    # settings PUT: UI-only until a dedicated MCP tool can present the
    # start/stop + file-write contract. Status/progress are bundled in so the
    # whole crossplay surface stays one bucket.
    ("GET", "/api/servers/<server_id>/bedrock"),
    ("GET", "/api/servers/<server_id>/bedrock/progress"),
    ("GET", "/api/servers/<server_id>/bedrock/diagnostics"),
    ("POST", "/api/servers/<server_id>/bedrock/diagnostics/fix"),
    ("POST", "/api/servers/<server_id>/bedrock/enable"),
    ("POST", "/api/servers/<server_id>/bedrock/disable"),
    # backups: exfil / file-overwrite / destructive (snapshot delete included)
    ("GET", "/api/servers/<server_id>/snapshots/<snapshot_id>/download"),
    ("POST", "/api/servers/<server_id>/snapshots/<snapshot_id>/restore"),
    ("DELETE", "/api/servers/<server_id>/snapshots/<snapshot_id>"),
    ("POST", "/api/servers/<server_id>/world-import"),
    ("POST", "/api/servers/<server_id>/world-import/from-server"),
    # settings (unfiltered record merge + server.properties rewrite)
    ("PUT", "/api/servers/<server_id>/settings"),
    # backup schedule / quick (caller-chosen storagePath write-location)
    ("POST", "/api/servers/<server_id>/backup-configs"),
    ("PUT", "/api/servers/<server_id>/backup-configs/<config_id>"),
    ("DELETE", "/api/servers/<server_id>/backup-configs/<config_id>"),
    ("POST", "/api/servers/<server_id>/backup-configs/<config_id>/run"),
    ("POST", "/api/servers/<server_id>/backup-quick"),
    # scheduled commands: steps are raw console commands + power actions, and
    # the list is UI-only until an MCP tool exists for it (reads included).
    ("GET", "/api/servers/<server_id>/schedules"),
    ("POST", "/api/servers/<server_id>/schedules"),
    ("PUT", "/api/servers/<server_id>/schedules/<schedule_id>"),
    ("DELETE", "/api/servers/<server_id>/schedules/<schedule_id>"),
    ("POST", "/api/servers/<server_id>/schedules/<schedule_id>/run"),
    # JVM flag presets (#108): a source for jvmArgs, which is itself NEVER
    # (settings PUT above). UI-only, reads included, like schedules.
    ("GET", "/api/jvm-presets"),
    ("PUT", "/api/jvm-presets"),
    # Status page (#129). The public read needs no token: it is public by
    # design, off by default, and built from an explicit field allowlist
    # (statuspage.service.public_view). Deciding what becomes public is the
    # owner's call, so the settings are session-only.
    ("GET", "/api/public/status"),
    ("GET", "/api/status-page"),
    ("PUT", "/api/status-page"),
    ("PUT", "/api/servers/<server_id>/status-page"),
    # full-server migration is intentionally UI-only until a dedicated MCP tool
    # can present its backup and rollback contract.
    ("POST", "/api/servers/<server_id>/upgrade"),
    # The mod check that precedes a modded upgrade; UI-only with it.
    ("GET", "/api/servers/<server_id>/upgrade/preflight"),
    # modpack install (can plant files including an @args_file)
    ("POST", "/api/modrinth/modpack/<project_id>/install"),
    # .mrpack upload surface: the caller supplies the archive outright, so the
    # install is the same file-planting reach with none of the catalog's
    # vetting. Discard is listed with them to keep the surface whole.
    ("POST", "/api/modrinth/modpack/upload"),
    ("POST", "/api/modrinth/modpack/upload/<upload_id>/install"),
    ("DELETE", "/api/modrinth/modpack/upload/<upload_id>"),
    # players reads: personal data (names, UUIDs, IP addresses, per-player
    # "last seen", saved position and inventory). No redaction makes these safe to
    # hand an assistant, and they answer no question the diagnosis use case asks.
    ("GET", "/api/servers/<server_id>/players/state"),
    ("GET", "/api/servers/<server_id>/players/online"),
    ("GET", "/api/servers/<server_id>/players/<uuid>/data"),
    # Rewrites a world save file (#128); the route refuses tokens as well.
    ("PATCH", "/api/servers/<server_id>/players/<uuid>/data/inventory"),
    ("PATCH", "/api/servers/<server_id>/players/<uuid>/data/stats"),
    # players surface (bans / kick / ops / whitelist / known players)
    ("POST", "/api/servers/<server_id>/players/bans"),
    ("DELETE", "/api/servers/<server_id>/players/bans"),
    ("POST", "/api/servers/<server_id>/players/bans/ip"),
    ("DELETE", "/api/servers/<server_id>/players/bans/ip"),
    ("POST", "/api/servers/<server_id>/players/kick"),
    ("POST", "/api/servers/<server_id>/players/ops"),
    ("PATCH", "/api/servers/<server_id>/players/ops"),
    ("DELETE", "/api/servers/<server_id>/players/ops"),
    ("POST", "/api/servers/<server_id>/players/whitelist"),
    ("DELETE", "/api/servers/<server_id>/players/whitelist"),
    ("PATCH", "/api/servers/<server_id>/players/whitelist/active"),
    ("PATCH", "/api/servers/<server_id>/players/whitelist/enforce"),
    ("DELETE", "/api/servers/<server_id>/players/known"),
    # auth mutation
    ("POST", "/api/auth/setup"),
    ("POST", "/api/auth/login"),
    ("POST", "/api/auth/change-password"),
    ("POST", "/api/auth/disable"),
    ("POST", "/api/auth/enable"),
    ("POST", "/api/auth/logout"),
    # MCP integration management — a token can never manage tokens or the switch
    ("GET", "/api/integrations/mcp"),
    ("PUT", "/api/integrations/mcp"),
    ("POST", "/api/integrations/mcp/tokens"),
    ("DELETE", "/api/integrations/mcp/tokens/<token_id>"),
    # catch-all: any unknown /api path denies for every token
    ("GET", "/api/<path:_>"),
    ("POST", "/api/<path:_>"),
    ("PUT", "/api/<path:_>"),
    ("DELETE", "/api/<path:_>"),
    ("PATCH", "/api/<path:_>"),
]

BUCKETS = {
    **{key: "read" for key in _READ},
    **{key: "manage" for key in _MANAGE},
    **{key: "never" for key in _NEVER},
}
