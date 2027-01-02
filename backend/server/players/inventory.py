"""Inventory edits (slot moves, stack removal) on a stopped server's saved player file (#128).

Only a regular ``.dat`` reached without symlinks is edited. Its exact prior
bytes go to ``<uuid>.dat.fabricator.bak`` first; both files are swapped in via
fsynced temp files in the same folder, keeping the ``.dat``'s mode and mtime
(the mtime is the player's "last seen"). The server state and the ``.dat`` are
re-verified after the backup lands, right before the ``.dat`` swap.
"""
import hashlib
import os
import stat
import tempfile
from contextlib import suppress
from pathlib import Path
from typing import Callable, Optional

from backend.server.players import playerdata

BACKUP_SUFFIX = ".fabricator.bak"
_STALE = "The player data changed since it was loaded; reload and try again"


class EditConflict(Exception):
    """The file may not be edited, or changed since the caller read it."""


def content_revision(install_path: Path, level_name: str, path: Path, data: bytes) -> Optional[str]:
    """Revision of ``data`` as read from ``path``, or None when that file may not be edited."""
    world = install_path / level_name
    if path.suffix != ".dat" or not _safe_level_name(level_name):
        return None
    try:
        parts = path.relative_to(world).parts
    except ValueError:
        return None
    # The world folder and every folder below it, then the file itself.
    if any(world.joinpath(*parts[:i]).is_symlink() for i in range(len(parts) + 1)):
        return None
    return _digest(path, data)


def _digest(path: Path, data: bytes) -> str:
    # The full selected path (install, world, layout, file), so identical bytes elsewhere never match.
    return hashlib.sha256(os.fsencode(path) + b"\0" + data).hexdigest()


def edit(install_path: Path, level_name: str, uuid: str, revision: str,
         change: Callable[[bytes], bytes],
         still_editable: Callable[[], bool]) -> Optional[str]:
    """Apply ``change`` (e.g. an ``nbt.move_stack`` partial) to the saved file's bytes.

    Returns the new revision, or None when there is no data file.
    ``still_editable`` re-confirms the same server, install, world and stopped
    state at commit. Raises EditConflict, nbt.NbtError, PlayerDataError,
    ValueError or OSError; nothing raises once the ``.dat`` has been swapped.
    """
    found = playerdata.read_player_file(install_path, level_name, uuid)
    if found is None:
        return None
    path, data, _ = found
    current = content_revision(install_path, level_name, path, data)
    if current is None:
        raise EditConflict("This player's saved data can't be edited here")
    if current != revision:
        raise EditConflict(_STALE)
    updated = change(data)
    new_revision = _digest(path, updated)
    info = path.lstat()

    def verify():
        # Same server state, same file selected, same bytes, no symlinks.
        if not still_editable():
            raise EditConflict(_STALE)
        again = playerdata.read_player_file(install_path, level_name, uuid)
        if again is None or content_revision(install_path, level_name, again[0], again[1]) != current:
            raise EditConflict(_STALE)

    temps = []
    try:
        temps.append(_temp_copy(path.parent, data, info))
        temps.append(_temp_copy(path.parent, updated, info))
        verify()  # spares the previous backup when already stale
        os.replace(temps[0], path.with_name(path.name + BACKUP_SUFFIX))
        verify()  # a save can land while the backup is published
        os.replace(temps[1], path)
    finally:
        for tmp in temps:  # a replaced temp is already gone
            with suppress(OSError):
                tmp.unlink()
    _fsync_dir(path.parent)
    return new_revision


def _safe_level_name(name: str) -> bool:
    # One plain folder name on every OS: no separators, drive colon, NUL, "." or "..".
    return bool(name) and name == name.strip(" .") and not any(c in name for c in '/\\:\0')


def _temp_copy(folder: Path, data: bytes, info: os.stat_result) -> Path:
    """A closed, fsynced temp file in ``folder`` holding ``data`` with ``info``'s mode and times."""
    fd, name = tempfile.mkstemp(dir=folder, prefix=".fabricator-", suffix=".tmp")
    tmp = Path(name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, stat.S_IMODE(info.st_mode))
        os.utime(tmp, ns=(info.st_atime_ns, info.st_mtime_ns))
    except BaseException:
        with suppress(OSError):
            tmp.unlink()
        raise
    return tmp


def _fsync_dir(folder: Path) -> None:
    # Makes the renames durable on POSIX; Windows can't open a folder for this.
    if os.name != "posix":
        return
    with suppress(OSError):
        fd = os.open(folder, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
