"""Flat cache storage accounting; failed deletion never makes disk usage disappear."""

import stat
from pathlib import Path

from arclet.entari import local_data


def cache_root(root: Path | None) -> Path:
    base = root if root is not None else local_data.get_cache_dir("llm_chat") / "message_images"
    base.mkdir(parents=True, exist_ok=True)
    return base.resolve()


def reconcile_blobs(root: Path, referenced: set[str]) -> int:
    """Reclaim leftovers and return actual retained bytes, including undeletable files.

    The cache owns this flat directory. Unexpected subdirectories make it unavailable
    rather than silently hiding their usage or recursively deleting foreign data.
    Symlinks are never followed, even when a damaged metadata row references one.
    """
    total = 0
    for path in root.iterdir():
        info = path.lstat()
        if not (stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode)):
            raise OSError("Unexpected message image cache storage entry")
        if stat.S_ISLNK(info.st_mode) and path.name in referenced:
            raise OSError("Invalid message image cache storage entry")
        if path.name not in referenced:
            try:
                path.unlink(missing_ok=True)
                continue
            except OSError:
                # Count retained orphan/temporary files against the physical cap.
                pass
        total += info.st_size
    return total
