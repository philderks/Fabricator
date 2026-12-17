"""Safe Minecraft server upgrades.

Jar-only server types (Vanilla, Paper, Folia, Purpur, Pufferfish) upgrade by
replacing ``server.jar`` (:func:`upgrade_server`). Modded servers (Fabric,
Quilt, Forge, NeoForge) either swap their loader build under the same
Minecraft version (:func:`upgrade_loader`) or move to a new Minecraft version
together with their mods (:func:`upgrade_modded_server`). Servers installed
from a modpack are left to the modpack version switch.

Every upgrade creates an ad-hoc full-server snapshot before stopping the
server; restoring it is the recovery path if Minecraft's world migration is
not acceptable.
"""
from __future__ import annotations

import re
import shutil
import tempfile
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Optional

from backend.backups import restore as restore_service
from backend.backups import service as backup_service
from backend.modrinth import migration
from backend.modrinth.client import ModrinthApiError, ModrinthClient
from backend.server import java_manager
from backend.server import storage as server_storage
from backend.server.installer import get_installer_for
from backend.server.java_compat import max_java_for, skip_java_enforcement
from backend.server.locks import get_server_lock
from backend.server.registry import get_server_process_registry

_SUPPORTED_LOADERS = frozenset({"vanilla", "paper", "folia", "purpur", "pufferfish"})
# Loaders whose build can be swapped under an unchanged Minecraft version (#104).
_LOADER_BUILD_LOADERS = frozenset({"fabric", "quilt", "forge", "neoforge"})

# A numbered stable release, in either naming scheme Mojang has shipped: the
# classic ``1.y`` / ``1.y.z`` era and the year-based ``26.n`` / ``26.n.p`` one.
# Anything carrying a suffix (``1.21-rc1``, ``26.2-snapshot-6``), a weekly
# snapshot name (``24w14a``), or a legacy alpha/beta name (``b1.7.3``) is
# deliberately excluded — see :func:`_release_version_key`.
_RELEASE_VERSION_RE = re.compile(r"^(\d+)\.(\d+)(?:\.(\d+))?$")
ProgressCallback = Callable[[str, Dict[str, Any]], None]


class UpgradeError(ValueError):
    """A request that cannot safely be performed as a stage-one upgrade."""


def _preserve_server_jar(install_path: Path) -> Path | None:
    """Copy the runnable jar aside before an installer touches its destination.

    Both stage-one installers download straight to ``server.jar`` and remove a
    failed target download. Keeping this small local rollback copy means a
    transient download/integrity failure never turns a working server into an
    unstartable one while the full snapshot remains the wider recovery option.
    """
    original = install_path / "server.jar"
    if not original.is_file():
        return None
    rollback = install_path / ".fabricator-server.jar.before-upgrade"
    try:
        shutil.copy2(original, rollback)
    except OSError as exc:
        raise UpgradeError(f"Could not preserve the current server.jar: {exc}") from exc
    return rollback


def _restore_server_jar(rollback: Path | None, install_path: Path) -> None:
    if rollback is None:
        return
    try:
        shutil.copy2(rollback, install_path / "server.jar")
    except OSError as exc:
        raise UpgradeError(
            f"Upgrade failed and Fabricator could not restore the previous server.jar: {exc}"
        ) from exc


def _discard_rollback_jar(rollback: Path | None) -> None:
    if rollback is None:
        return
    try:
        rollback.unlink(missing_ok=True)
    except OSError:
        pass


def _release_version_key(version: object) -> tuple[int, int, int]:
    """Convert a stable Minecraft release into a comparable tuple.

    The key is the full ``(major, minor, patch)`` triple rather than just the
    ``1.y.z`` tail, so the two naming schemes order against each other for
    free: every year-based release (``26.2`` -> ``(26, 2, 0)``) sorts above
    every ``1.x`` release (``1.21.4`` -> ``(1, 21, 4)``), which is exactly the
    real release order. An omitted patch is ``.0`` — Mojang writes ``1.21``
    and ``26.2`` for what are internally ``1.21.0`` / ``26.2.0``.

    Snapshots, release candidates, and non-release legacy version names are
    intentionally unsupported. They require semantics beyond the safe one-way
    release-to-release migration offered here.
    """
    value = str(version or "").strip()
    match = _RELEASE_VERSION_RE.fullmatch(value)
    if not match:
        raise UpgradeError(
            "Upgrades currently require numbered Minecraft releases "
            "such as 1.20.1, 1.21, or 26.3. Snapshots and pre-releases "
            "are not supported."
        )
    return int(match.group(1)), int(match.group(2)), int(match.group(3) or 0)


def validate_upgrade(server: Dict[str, Any], target_version: object) -> str:
    """Validate the non-destructive prerequisites for an upgrade request."""
    loader = str(server.get("loader") or "").strip().lower()
    if loader in _LOADER_BUILD_LOADERS:
        if server.get("modpack"):
            raise UpgradeError(
                "This server was installed from a modpack. Switch to a modpack "
                "version for the new Minecraft release instead."
            )
    elif loader not in _SUPPORTED_LOADERS:
        raise UpgradeError(
            "Minecraft version upgrades are not supported for this server type."
        )

    current_version = str(server.get("version") or "").strip()
    target = str(target_version or "").strip()
    current_key = _release_version_key(current_version)
    target_key = _release_version_key(target)
    if target_key <= current_key:
        raise UpgradeError(
            f"Target Minecraft version must be newer than the current "
            f"version ({current_version}). Downgrades are not supported."
        )
    return target


def upgrade_server(
    server_id: str,
    target_version: object,
    *,
    acknowledged: Iterable[str] = (),
    progress_callback: Optional[ProgressCallback] = None,
) -> Dict[str, Any]:
    """Back up, stop, replace the server jar, then persist the new version.

    Modded servers go to :func:`upgrade_modded_server`, which also moves their
    mods; ``acknowledged`` only applies there.

    The function is synchronous so an async route can own the worker lifecycle.
    It holds the existing per-server RLock across the complete operation; the
    nested backup call is safe because the lock is re-entrant in this thread.
    """
    server = server_storage.get_server(server_id)
    if not server:
        raise UpgradeError("Server not found")
    target = validate_upgrade(server, target_version)
    if _is_modded(server):
        return upgrade_modded_server(
            server_id, target, acknowledged=acknowledged, progress_callback=progress_callback,
        )
    previous_version = str(server["version"])

    lock = get_server_lock(server_id)
    with lock:
        # Re-read after acquiring the lock so a settings edit cannot change the
        # loader/version between request validation and the destructive phase.
        server = server_storage.get_server(server_id)
        if not server:
            raise UpgradeError("Server not found")
        target = validate_upgrade(server, target)
        if _is_modded(server):  # a settings edit changed the loader meanwhile
            raise UpgradeError("The server's loader changed; start the upgrade again")
        previous_version = str(server["version"])

        registry = get_server_process_registry()
        install_path = registry.resolve_install_path(server)
        installer = get_installer_for(str(server["loader"]), install_path)
        if installer is None:  # defensive; validate_upgrade already gates it
            raise UpgradeError("No installer is available for this server")

        if progress_callback:
            progress_callback("creating_backup", {"from_version": previous_version})
        snapshot = backup_service.run_adhoc_backup(
            server_id,
            # An upgrade snapshot must capture the whole server directory. The
            # default location stays inside it, where backup service avoids
            # recursively archiving its own output.
            compress=True,
            flush=True,
            shutdown=False,
            trigger="upgrade",
        )

        if progress_callback:
            progress_callback("stopping_server", {})
        registry.stop_server(server_id)
        rollback_jar = _preserve_server_jar(install_path)

        def _installer_progress(phase: str, detail: Dict[str, Any]) -> None:
            if progress_callback:
                progress_callback(phase, detail)

        try:
            # Do not call install_with_config: it regenerates server.properties
            # and would overwrite user-edited settings. The jar-only install()
            # only replaces server.jar and refreshes the EULA.
            result = installer.install(target, progress_callback=_installer_progress)
            if not result.success:
                raise UpgradeError(result.message)

            updates: Dict[str, Any] = {"version": target, "status": "stopped"}
            if result.launch is not None:
                updates["launch"] = result.launch.to_dict()
            server_storage.update_server(server_id, updates)
        except Exception:
            _restore_server_jar(rollback_jar, install_path)
            raise
        else:
            _discard_rollback_jar(rollback_jar)

        if progress_callback:
            progress_callback("done", {"snapshot_id": snapshot.get("id")})
        return {
            "server_id": server_id,
            "from_version": previous_version,
            "to_version": target,
            "snapshot_id": snapshot.get("id"),
        }


def loader_build_available(installer: Any, mc_version: str, build: str) -> bool:
    """Whether ``installer`` can supply loader ``build`` for ``mc_version``.

    Raises whatever the installer's version listing raises; callers decide
    whether an unreadable list is fatal.
    """
    known = {
        str(v.get("version") if isinstance(v, dict) else v).strip()
        for v in (installer.get_available_versions(mc_version) or [])
    }
    return str(build or "").strip() in known


def validate_loader_upgrade(server: Dict[str, Any], build: object) -> str:
    """Validate a request to swap the loader build of a modded server."""
    loader = str(server.get("loader") or "").strip().lower()
    if loader not in _LOADER_BUILD_LOADERS:
        raise UpgradeError(
            "Changing the loader build is only supported for Fabric, Quilt, "
            "Forge and NeoForge servers."
        )
    target = str(build or "").strip()
    if not target:
        raise UpgradeError("No loader version given")
    mc_version = str(server.get("version") or "").strip()
    # Only lists versions, so the install path is never touched.
    installer = get_installer_for(loader, Path("."))
    try:
        available = loader_build_available(installer, mc_version, target)
    except Exception as exc:  # noqa: BLE001 - network/metadata failure
        raise UpgradeError(f"Could not list {loader} versions: {exc}") from exc
    if not available:
        raise UpgradeError(
            f"{loader} {target} is not available for Minecraft {mc_version}"
        )
    return target


def upgrade_loader(
    server_id: str,
    build: object,
    *,
    progress_callback: Optional[ProgressCallback] = None,
) -> Dict[str, Any]:
    """Back up, stop, install loader ``build`` for the same Minecraft version.

    Mirrors :func:`upgrade_server`. A modpack update can pin a different
    loader build than the server runs, and its mods are compiled against that
    build (see ``_pack_loader_version`` in routes), so the pack switch alone
    is not enough (#104).
    """
    lock = get_server_lock(server_id)
    with lock:
        server = server_storage.get_server(server_id)
        if not server:
            raise UpgradeError("Server not found")
        target = validate_loader_upgrade(server, build)
        mc_version = str(server["version"])
        previous_build = server.get("loaderVersion")

        registry = get_server_process_registry()
        install_path = registry.resolve_install_path(server)
        installer = get_installer_for(str(server["loader"]), install_path)
        if installer is None:  # defensive; validate_loader_upgrade already gates it
            raise UpgradeError("No installer is available for this server")

        runtime = registry.get_java_runtime(server)
        if installer.requires_java_for_install and runtime.get("java_missing"):
            raise UpgradeError("Java is required to install this loader")
        installer.set_java_exec(runtime.get("java_exec"))

        if progress_callback:
            progress_callback("creating_backup", {"from_version": previous_build})
        snapshot = backup_service.run_adhoc_backup(
            server_id,
            compress=True,
            flush=True,
            shutdown=False,
            trigger="upgrade",
        )

        if progress_callback:
            progress_callback("stopping_server", {})
        registry.stop_server(server_id)
        rollback_jar = _preserve_server_jar(install_path)

        def _installer_progress(phase: str, detail: Dict[str, Any]) -> None:
            if progress_callback:
                progress_callback(phase, detail)

        try:
            # Not install_with_config: it would overwrite user-edited
            # server.properties. A failed install leaves the old launch record
            # in place, whose loader files the installer does not remove.
            result = installer.install(
                mc_version, target, progress_callback=_installer_progress
            )
            if not result.success:
                raise UpgradeError(result.message)

            updates: Dict[str, Any] = {"loaderVersion": target, "status": "stopped"}
            if result.launch is not None:
                updates["launch"] = result.launch.to_dict()
            server_storage.update_server(server_id, updates)
        except Exception:
            _restore_server_jar(rollback_jar, install_path)
            raise
        else:
            _discard_rollback_jar(rollback_jar)

        if progress_callback:
            progress_callback("done", {"snapshot_id": snapshot.get("id")})
        return {
            "server_id": server_id,
            "from_loader_version": previous_build,
            "to_loader_version": target,
            "snapshot_id": snapshot.get("id"),
        }


def _is_modded(server: Dict[str, Any]) -> bool:
    return str(server.get("loader") or "").strip().lower() in _LOADER_BUILD_LOADERS


def preferred_loader_build(installer: Any, mc_version: str) -> Optional[str]:
    """The loader build to install for ``mc_version``, or None if there is none.

    Takes the loader's own preference order (Forge recommended first, NeoForge
    stable first, Fabric and Quilt newest first), skipping pre-releases while
    a release exists: Quilt flags its betas stable, so the ``-`` suffix is the
    only reliable marker.
    """
    builds = [
        b for b in (installer.get_available_versions(mc_version) or [])
        if isinstance(b, dict) and b.get("version")
    ]
    releases = [b for b in builds if b.get("stable") and "-" not in str(b["version"])]
    pick = (releases or builds or [None])[0]
    return str(pick["version"]) if pick else None


def _target_java(server: Dict[str, Any], mc_version: str) -> Dict[str, Any]:
    """The Java a server on ``mc_version`` would launch with.

    Not ``registry.get_java_runtime``: that resolves for the server's current
    version, and Minecraft 1.20.5+ needs a newer Java than 1.20.4 did.
    """
    required = java_manager.required_java_for(mc_version)
    if server.get("javaPath"):
        # The user's override wins at launch too, so it is used as-is.
        return {"required": required, "exec": str(server["javaPath"])}
    maximum = max_java_for(mc_version, server.get("loader"))
    return {"required": required, "exec": java_manager.find_compatible_java(required, maximum)}


def _modded_context(server: Dict[str, Any], target: str) -> Dict[str, Any]:
    """Resolve the loader build, Java and mod plan for ``target``; UpgradeError if blocked."""
    loader = str(server["loader"]).strip().lower()
    registry = get_server_process_registry()
    installer = get_installer_for(loader, registry.resolve_install_path(server))
    if installer is None:  # defensive; validate_upgrade already gates it
        raise UpgradeError("No installer is available for this server")
    try:
        build = preferred_loader_build(installer, target)
    except Exception as exc:  # noqa: BLE001 - network/metadata failure
        raise UpgradeError(f"Could not list {loader} versions: {exc}") from exc
    if not build:
        raise UpgradeError(f"{loader} has no build for Minecraft {target} yet")

    java = _target_java(server, target)
    if installer.requires_java_for_install and not java["exec"] and not skip_java_enforcement():
        raise UpgradeError(
            f"Minecraft {target} needs Java {java['required']}, which is not "
            "installed. Install it first, then start the upgrade again."
        )

    try:
        mods_path = Path(registry.resolve_mods_path(server))
    except ValueError as exc:
        raise UpgradeError(str(exc)) from exc
    facets = installer.modrinth_loader_facets or [loader]
    client = ModrinthClient()
    try:
        plan = migration.plan_mod_migration(client, mods_path, facets, target)
    except ModrinthApiError as exc:
        raise UpgradeError(f"Could not check the mods on Modrinth: {exc}") from exc
    return {
        "installer": installer, "build": build, "java": java, "facets": facets,
        "mods_path": mods_path, "client": client, "plan": plan,
    }


def preflight_modded_upgrade(server: Dict[str, Any], target_version: object) -> Dict[str, Any]:
    """What a modded upgrade to ``target_version`` would do. Changes nothing."""
    target = validate_upgrade(server, target_version)
    if not _is_modded(server):
        raise UpgradeError("Only modded servers have a mod check before upgrading")
    ctx = _modded_context(server, target)
    return {
        "from_version": server.get("version"),
        "to_version": target,
        "loader_version": ctx["build"],
        "java_required": ctx["java"]["required"],
        "mods": ctx["plan"].to_dict(),
    }


def _restore_snapshot(snapshot_id: Optional[str], cause: Exception) -> None:
    """Put the server back as it was; raise UpgradeError if even that fails."""
    try:
        restore_service.run_restore(str(snapshot_id), mode="reset")
    except Exception as exc:  # noqa: BLE001 - surfaced with the original cause
        raise UpgradeError(
            f"The upgrade failed ({cause}) and restoring snapshot {snapshot_id} "
            f"failed too ({exc}). Restore it from the Backups page."
        ) from exc


def upgrade_modded_server(
    server_id: str,
    target_version: object,
    *,
    acknowledged: Iterable[str] = (),
    progress_callback: Optional[ProgressCallback] = None,
) -> Dict[str, Any]:
    """Move a modded server and its mods to a new Minecraft version.

    New mod jars are downloaded before anything is touched. Then: snapshot,
    stop, install the loader for ``target_version``, swap the mods, record the
    new version. Mods without a build for the target are disabled, but only
    if they are in ``acknowledged`` (the user confirmed the preflight list).
    Any failure after the stop restores the snapshot, so the server is never
    left half-upgraded.
    """
    def report(phase: str, **detail: Any) -> None:
        if progress_callback:
            progress_callback(phase, detail)

    lock = get_server_lock(server_id)
    with lock:
        server = server_storage.get_server(server_id)
        if not server:
            raise UpgradeError("Server not found")
        target = validate_upgrade(server, target_version)
        if not _is_modded(server):
            raise UpgradeError("The server's loader changed; start the upgrade again")
        previous_version = str(server["version"])

        report("checking_mods")
        ctx = _modded_context(server, target)
        plan = ctx["plan"]
        unconfirmed = sorted(set(plan.to_disable) - set(acknowledged))
        if unconfirmed:
            raise UpgradeError(
                "More mods would be disabled than you confirmed ("
                + ", ".join(unconfirmed) + "). Check the upgrade again."
            )

        registry = get_server_process_registry()
        with tempfile.TemporaryDirectory(prefix="fabricator-upgrade-") as staging:
            try:
                staged = migration.stage_downloads(
                    ctx["client"], plan, ctx["facets"], Path(staging),
                    progress=lambda done, total: report("staging_mods", done=done, total=total),
                )
            except migration.MigrationError as exc:
                raise UpgradeError(str(exc)) from exc

            report("creating_backup", from_version=previous_version)
            snapshot = backup_service.run_adhoc_backup(
                server_id, compress=True, flush=True, shutdown=False, trigger="upgrade",
            )
            report("stopping_server")
            registry.stop_server(server_id)
            installer = ctx["installer"]
            installer.set_java_exec(ctx["java"]["exec"])
            try:
                # Not install_with_config: it would overwrite server.properties.
                result = installer.install(
                    target, ctx["build"],
                    # The installer's own done/failed would end the client's
                    # polling while the mods are still being swapped.
                    progress_callback=lambda phase, detail: (
                        phase not in ("done", "failed") and report(phase, **detail)
                    ),
                )
                if not result.success:
                    raise UpgradeError(result.message)
                report("swapping_mods")
                renamed = migration.apply_mod_swap(plan, ctx["mods_path"], staged)
                updates: Dict[str, Any] = {
                    "version": target, "loaderVersion": ctx["build"], "status": "stopped",
                }
                if result.launch is not None:
                    updates["launch"] = result.launch.to_dict()
                server_storage.update_server(server_id, updates)
            except Exception as exc:
                report("restoring_snapshot", snapshot_id=snapshot.get("id"))
                _restore_snapshot(snapshot.get("id"), exc)
                raise
        migration.record_manifest(server_id, plan, staged, renamed)

    report("done", snapshot_id=snapshot.get("id"))
    return {
        "server_id": server_id,
        "from_version": previous_version,
        "to_version": target,
        "loader_version": ctx["build"],
        "disabled": sorted(renamed),
        "snapshot_id": snapshot.get("id"),
    }
