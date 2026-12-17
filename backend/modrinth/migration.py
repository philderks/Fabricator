"""Move a modded server's mods to a new Minecraft version.

The upgrade service (``backend/server/upgrade.py``) drives this in three
steps, so nothing on the server changes until every new jar is on disk:

1. :func:`plan_mod_migration` reads the mods folder and asks Modrinth which
   jars have a release for the target version. Read-only.
2. :func:`stage_downloads` fetches the new jars (and any new dependencies)
   into a staging directory while the server keeps running.
3. :func:`apply_mod_swap` swaps them in once the server is stopped, and
   :func:`record_manifest` updates the content manifest afterwards.
"""
from __future__ import annotations

import logging
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from backend.modrinth import installed
from backend.modrinth.client import ModrinthApiError
from backend.server import storage
from backend.utils.time import iso_z_now

logger = logging.getLogger(__name__)

# Same convention as the mods page toggle (#83): loaders only load ``*.jar``.
DISABLED_SUFFIX = ".disabled"


class MigrationError(RuntimeError):
    """A mod could not be moved to the target version."""


def _required_project_ids(version) -> list:
    return [
        dep.get("project_id") for dep in (version or {}).get("dependencies") or []
        if dep.get("dependency_type") == "required" and dep.get("project_id")
    ]


def missing_dependencies(client, versions, present, loader_facets, game_version) -> list:
    """Projects ``versions`` require that ``present`` lacks, followed all the way down.

    Each missing dependency is resolved to the build that would be installed
    for it, and that build's own requirements are walked too. Stopping at the
    first level offered B for A -> B -> C and left the server refusing to start
    over C. A dependency with no compatible build is still listed (its install
    reports why) but has nothing to walk. Returns ``[{projectId, slug, title}]``.
    """
    seen = set(present)
    queue = [pid for version in versions for pid in _required_project_ids(version)]
    missing = []
    while queue:
        pid = queue.pop(0)
        if pid in seen:
            continue
        seen.add(pid)
        missing.append(pid)
        resolved = client.resolve_project_version(
            pid, mc_version=game_version, loaders=loader_facets
        )
        if isinstance(resolved, dict):
            queue.extend(_required_project_ids(resolved.get("version")))

    if not missing:
        return []
    try:
        projects = {p.get("id"): p for p in client.get_projects(missing)}
    except ModrinthApiError:
        projects = {}  # Titles are cosmetic; ids still install.
    dependencies = []
    for pid in missing:
        project = projects.get(pid) or {}
        dependencies.append({
            "projectId": pid,
            "slug": project.get("slug"),
            "title": project.get("title") or project.get("slug") or pid,
        })
    return dependencies


def _primary_file(version: Dict[str, Any]) -> Dict[str, Any]:
    files = version.get("files") or []
    primary = [f for f in files if f.get("primary")]
    return (primary or files or [{}])[0]


@dataclass
class ModMigrationPlan:
    """What happens to each enabled jar when the server moves to ``target``."""

    target: str
    # {filename, projectId, versionId, versionNumber, url, hashes}
    updates: List[Dict[str, Any]] = field(default_factory=list)
    # Jars whose current file already supports the target (multi-version jars).
    compatible: List[str] = field(default_factory=list)
    # Known to Modrinth, but no release for the target: {filename, projectId}.
    no_build: List[Dict[str, Any]] = field(default_factory=list)
    # Not on Modrinth at all (hand-dropped, CurseForge, self-built).
    unknown: List[str] = field(default_factory=list)
    # [{projectId, slug, title}] the updated set needs and does not have.
    dependencies: List[Dict[str, Any]] = field(default_factory=list)

    @property
    def to_disable(self) -> List[str]:
        return sorted([m["filename"] for m in self.no_build] + self.unknown)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "target": self.target,
            "updates": [
                {k: m[k] for k in ("filename", "projectId", "versionNumber")}
                for m in self.updates
            ],
            "compatible": list(self.compatible),
            "noBuild": [m["filename"] for m in self.no_build],
            "unknown": list(self.unknown),
            "dependencies": list(self.dependencies),
            "toDisable": self.to_disable,
        }


def plan_mod_migration(client, mods_path: Path, loader_facets: List[str], target: str) -> ModMigrationPlan:
    """Classify every enabled jar in ``mods_path`` for a move to ``target``.

    Two bulk requests for the whole folder: the newest release for the target
    per file hash, and (cached) which hashes Modrinth knows at all, which is
    what separates "no build for the target yet" from "not on Modrinth".
    Already-disabled jars are left out; they stay disabled either way.
    """
    plan = ModMigrationPlan(target=target)
    by_hash: Dict[str, List[str]] = {}
    jars = sorted(mods_path.iterdir()) if mods_path.is_dir() else []
    for path in jars:
        if not path.is_file() or path.suffix.lower() != ".jar":
            continue
        digest = installed.file_sha1(path)
        if digest:
            by_hash.setdefault(digest, []).append(path.name)
        else:
            plan.unknown.append(path.name)
    if not by_hash:
        return plan

    hashes = list(by_hash)
    latest = client.get_latest_versions_by_hashes(
        hashes, loaders=loader_facets, game_versions=[target]
    )
    known = installed.resolve_versions(client, hashes)

    kept_versions = []
    for digest, names in by_hash.items():
        version = latest.get(digest)
        if isinstance(version, dict):
            kept_versions.append(version)
            if any((f.get("hashes") or {}).get("sha1") == digest for f in version.get("files") or []):
                plan.compatible.extend(names)
                continue
            file = _primary_file(version)
            for name in names:
                plan.updates.append({
                    "filename": name,
                    "projectId": version.get("project_id"),
                    "versionId": version.get("id"),
                    "versionNumber": version.get("version_number"),
                    "url": file.get("url"),
                    "hashes": file.get("hashes") or {},
                })
        elif digest in known:
            for name in names:
                plan.no_build.append({"filename": name, "projectId": known[digest].get("project_id")})
        else:
            plan.unknown.extend(names)

    # Disabled jars don't count: whatever they provided is gone after the swap.
    present = {v.get("project_id") for v in kept_versions}
    plan.dependencies = missing_dependencies(client, kept_versions, present, loader_facets, target)
    return plan


def stage_downloads(
    client,
    plan: ModMigrationPlan,
    loader_facets: List[str],
    staging: Path,
    progress: Optional[Callable[[int, int], None]] = None,
) -> Dict[str, Any]:
    """Download every new jar into ``staging``; raise MigrationError on any failure.

    Returns ``{"updates": {old_filename: Path}, "dependencies": [(dep, resolved, Path)]}``.
    Runs before the server is stopped, so a failure here changes nothing.
    """
    deps = []
    for dep in plan.dependencies:
        resolved = client.get_project_download_url(
            project_id=dep["projectId"], mc_version=plan.target, loaders=loader_facets,
        )
        if not resolved:
            raise MigrationError(f"{dep['title']} has no release for Minecraft {plan.target}")
        deps.append((dep, resolved))

    total = len(plan.updates) + len(deps)
    done = 0
    staged: Dict[str, Any] = {"updates": {}, "dependencies": []}
    try:
        for item in plan.updates:
            if not item.get("url"):
                raise MigrationError(f"{item['filename']}: the new release has no download")
            staged["updates"][item["filename"]] = client.download_mod(
                item["url"], staging, hashes=item["hashes"]
            )
            done += 1
            if progress:
                progress(done, total)
        for dep, resolved in deps:
            path = client.download_mod(resolved["url"], staging, hashes=resolved["hashes"])
            staged["dependencies"].append((dep, resolved, path))
            done += 1
            if progress:
                progress(done, total)
    except ModrinthApiError as exc:
        raise MigrationError(f"Could not download the new mod versions: {exc}") from exc
    return staged


def apply_mod_swap(plan: ModMigrationPlan, mods_path: Path, staged: Dict[str, Any]) -> Dict[str, str]:
    """Disable stuck jars, replace updated ones, add dependencies. Returns the disable renames.

    Called with the server stopped and a snapshot taken; the caller restores
    the snapshot if this raises part-way.
    """
    renamed = {}
    for name in plan.to_disable:
        source = mods_path / name
        if source.is_file():
            source.rename(mods_path / (name + DISABLED_SUFFIX))
            renamed[name] = name + DISABLED_SUFFIX
    for old_name in staged["updates"]:
        (mods_path / old_name).unlink(missing_ok=True)
    # dict.fromkeys: two identical old jars share one staged file; move it once.
    for path in dict.fromkeys([*staged["updates"].values(), *(p for _, _, p in staged["dependencies"])]):
        shutil.move(str(path), str(mods_path / path.name))
    return renamed


def record_manifest(server_id: str, plan: ModMigrationPlan, staged: Dict[str, Any], renamed: Dict[str, str]) -> None:
    """Point the content manifest at the jars now on disk. Best-effort.

    Updated jars keep the title/icon of their old entry; the pin is dropped,
    because the pinned version is not the one installed any more.
    """
    try:
        manifest = storage.get_content_manifest(server_id)
        storage.rename_content(server_id, renamed)
        storage.forget_content(server_id, list(staged["updates"]))
        by_name = {m["filename"]: m for m in plan.updates}
        for old_name, path in staged["updates"].items():
            item = by_name[old_name]
            entry = {
                **(manifest.get(old_name) or {}),
                "projectId": item["projectId"],
                "versionId": item["versionId"],
                "versionNumber": item["versionNumber"],
                "installedAt": iso_z_now(),
                "pinned": False,
            }
            storage.record_content_install(server_id, path.name, entry)
        for dep, resolved, path in staged["dependencies"]:
            storage.record_content_install(server_id, path.name, {
                "projectId": dep["projectId"],
                "slug": dep.get("slug"),
                "title": dep.get("title"),
                "versionId": resolved.get("version_id"),
                "versionNumber": resolved.get("version_number"),
                "installedAt": iso_z_now(),
                "pinned": False,
            })
    except OSError as exc:
        logger.warning("Could not update the content manifest after the upgrade: %s", exc)
