"""Moving a modded server's mods to a new Minecraft version (backend/modrinth/migration.py)."""
from __future__ import annotations

import hashlib

import pytest

from backend.modrinth import migration


def _sha1(data: bytes) -> str:
    return hashlib.sha1(data).hexdigest()


class _Client:
    """Stubbed Modrinth client: a updates, b is multi-version, c has no build, d is unknown."""

    def __init__(self, hashes, dep_build=True):
        self.h = hashes
        self.dep_build = dep_build
        self.downloads = []

    def get_latest_versions_by_hashes(self, hashes, loaders, game_versions):
        assert loaders == ["fabric"] and game_versions == ["1.21.4"]
        return {
            self.h["a"]: {
                "id": "a2", "project_id": "proj-a", "version_number": "2.0",
                "files": [{"primary": True, "url": "https://cdn/a-2.0.jar", "hashes": {"sha1": "new-a"}}],
                "dependencies": [{"project_id": "proj-dep", "dependency_type": "required"}],
            },
            self.h["b"]: {
                "id": "b1", "project_id": "proj-b", "version_number": "1.0",
                "files": [{"primary": True, "url": "https://cdn/b.jar", "hashes": {"sha1": self.h["b"]}}],
            },
        }

    def get_versions_by_hashes(self, hashes, algorithm="sha1"):
        known = {self.h[k]: {"id": f"{k}1", "project_id": f"proj-{k}"} for k in ("a", "b", "c")}
        return {h: v for h, v in known.items() if h in hashes}

    def resolve_project_version(self, pid, mc_version=None, loaders=None):
        return {"version": {"dependencies": []}}

    def get_projects(self, ids):
        return [{"id": "proj-dep", "slug": "dep", "title": "Dep Lib"}]

    def get_project_download_url(self, project_id, mc_version, loaders):
        if not self.dep_build:
            return None
        return {"url": "https://cdn/dep-1.0.jar", "hashes": {}, "version_id": "dep1", "version_number": "1.0"}

    def download_mod(self, url, target, hashes=None):
        path = target / url.rsplit("/", 1)[-1]
        path.write_bytes(url.encode())
        self.downloads.append(url)
        return path


@pytest.fixture
def mods(tmp_path):
    mods = tmp_path / "mods"
    mods.mkdir()
    hashes = {}
    for key in ("a", "b", "c", "d"):
        data = f"jar {key}".encode()
        (mods / f"{key}.jar").write_bytes(data)
        hashes[key] = _sha1(data)
    (mods / "e.jar.disabled").write_bytes(b"already off")
    return mods, hashes


def test_plan_classifies_every_enabled_jar(mods):
    mods_path, hashes = mods

    plan = migration.plan_mod_migration(_Client(hashes), mods_path, ["fabric"], "1.21.4")

    assert [u["filename"] for u in plan.updates] == ["a.jar"]
    assert plan.updates[0]["versionNumber"] == "2.0"
    assert plan.compatible == ["b.jar"]
    assert [m["filename"] for m in plan.no_build] == ["c.jar"]
    assert plan.unknown == ["d.jar"]
    assert plan.dependencies == [{"projectId": "proj-dep", "slug": "dep", "title": "Dep Lib"}]
    assert plan.to_disable == ["c.jar", "d.jar"]


def test_stage_and_swap_replace_disable_and_add(mods, tmp_path, tmp_servers_root):
    from backend.server import storage

    mods_path, hashes = mods
    client = _Client(hashes)
    plan = migration.plan_mod_migration(client, mods_path, ["fabric"], "1.21.4")
    staging = tmp_path / "staging"
    staging.mkdir()
    progress = []

    staged = migration.stage_downloads(client, plan, ["fabric"], staging, progress=lambda d, t: progress.append((d, t)))
    renamed = migration.apply_mod_swap(plan, mods_path, staged)

    assert progress == [(1, 2), (2, 2)]
    assert sorted(p.name for p in mods_path.iterdir()) == [
        "a-2.0.jar", "b.jar", "c.jar.disabled", "d.jar.disabled", "dep-1.0.jar", "e.jar.disabled",
    ]
    assert renamed == {"c.jar": "c.jar.disabled", "d.jar": "d.jar.disabled"}

    server = storage.create_server({"name": "M", "version": "1.21.1", "loader": "fabric", "port": 25570})
    storage.record_content_install(server["id"], "a.jar", {"projectId": "proj-a", "title": "Mod A", "pinned": True})
    storage.record_content_install(server["id"], "c.jar", {"projectId": "proj-c", "title": "Mod C"})
    migration.record_manifest(server["id"], plan, staged, renamed)

    manifest = storage.get_content_manifest(server["id"])
    assert "a.jar" not in manifest
    assert manifest["a-2.0.jar"]["title"] == "Mod A"
    assert manifest["a-2.0.jar"]["versionNumber"] == "2.0"
    assert manifest["a-2.0.jar"]["pinned"] is False
    assert manifest["c.jar.disabled"]["title"] == "Mod C"
    assert manifest["dep-1.0.jar"]["title"] == "Dep Lib"


def test_two_copies_of_one_jar_are_replaced_by_one_new_jar(mods, tmp_path):
    mods_path, hashes = mods
    (mods_path / "a-copy.jar").write_bytes((mods_path / "a.jar").read_bytes())
    client = _Client(hashes)
    plan = migration.plan_mod_migration(client, mods_path, ["fabric"], "1.21.4")
    staging = tmp_path / "staging"
    staging.mkdir()

    staged = migration.stage_downloads(client, plan, ["fabric"], staging)
    migration.apply_mod_swap(plan, mods_path, staged)

    names = sorted(p.name for p in mods_path.iterdir())
    assert "a.jar" not in names and "a-copy.jar" not in names
    assert names.count("a-2.0.jar") == 1


def test_a_dependency_without_a_build_fails_before_any_download(mods, tmp_path):
    mods_path, hashes = mods
    client = _Client(hashes, dep_build=False)
    plan = migration.plan_mod_migration(client, mods_path, ["fabric"], "1.21.4")

    with pytest.raises(migration.MigrationError, match="Dep Lib has no release"):
        migration.stage_downloads(client, plan, ["fabric"], tmp_path)

    assert client.downloads == []
